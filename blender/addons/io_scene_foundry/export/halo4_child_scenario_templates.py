"""Seed local child scenarios before applying Blender authoring."""
from contextlib import ExitStack
from pathlib import Path

from ..exceptions import ExportCancelled
from ..tags.backend import read_only_tags
from ..tags.halo4_zone_set_templates import _keys, _match_slots
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_resources import _commit_files
from ..tools.scenario.targets import child_target
from .halo3_scenario import BAKED_REFERENCES, COMPILED_BLOCKS
from .halo3_unsplit import unsplit_scenario


_GEOMETRY = {
    'structure bsps': ('structure bsp', 'sbsp'),
    'structure designs': ('structure design', 'sddt'),
}
_BSP_INDICES = {'origin bsp index', 'source bsp', 'bsp', 'bsp index', 'editor bound to bsp'}
_BSP_MASKS = {'active on bsps', 'cloned bsp flags', 'bsp zone flags', 'manual bsp flags'}
_ZONE_INDICES = {'begin zone set', 'commit zone set', 'zone set'}
_RUNTIME_INDICES = {'cluster index', 'cluster decorator set index', 'runtime bsp index', 'pvs index', 'audibility index'}
_RUNTIME_MASKS = {'runtime bsp zone flags', 'sruntime tructure design zone flags',
                  'runtime designer zone flags', 'can attach to bsp flags'}
_COMPILED_REFERENCES = BAKED_REFERENCES | {
    'local structure design', 'structure lighting_info', 'structure seams',
    'local structure seams', 'streaming_reference_tag',
}


def _child_references(document):
    return document.block(document.tag.root(), 'child scenarios')


def _slots(document, table):
    if table == 'zone sets':
        return _keys(document, table, 'name')
    return _keys(document, table, _GEOMETRY[table][0])


def _remap_mask(mask, mapping):
    return sum(1 << new for old, new in mapping.items() if mask & (1 << old))


def _child_slots(document, parent, inherited, references):
    """Keep a child's own slot order, otherwise use its parent's slot map."""
    mappings = dict(inherited)
    for table, (name, group) in _GEOMETRY.items():
        source = _slots(document, table)
        if not source:
            continue
        targets = _slots(parent, table)
        matches = _match_slots(source, targets, geometry=True)
        for old, new in matches.items():
            references[(group, str(Path(source[old]).with_suffix('')))] = str(Path(targets[new]).with_suffix(''))
        rows = document.block(document.tag.root(), table)
        for index in reversed(range(len(source))):
            if index not in matches:
                rows.delete(index)
        mappings[table] = {old: new for new, old in enumerate(sorted(matches))}
    zones = _slots(document, 'zone sets')
    if zones:
        mappings['zone sets'] = {i: i for i in range(len(zones))}
    return mappings


def _rewrite_child(document, mappings, references):
    """Rebind persisted references and indexes without copying compiler data."""
    api = document.api
    targets = {(api.parse_group_tag(group), key.casefold()): value for (group, key), value in references.items()}
    compiled_references = _COMPILED_REFERENCES
    if document.game == 'halo2a':
        compiled_references = compiled_references | {'structure metadata', 'bsp specific cubemap'}
    layouts = {}

    def visit(row):
        key = row.name, row.size
        if key not in layouts:
            layouts[key] = [
                (field.clean_name, field.type_name) for field in row.fields()
                if field.clean_name and (field.type_name in {'block', 'array', 'struct', 'tag reference'}
                    or field.clean_name.lower() in _BSP_INDICES | _BSP_MASKS | _ZONE_INDICES
                    | _RUNTIME_INDICES | _RUNTIME_MASKS | {'structure design zone flags'})
            ]
        for name, kind in layouts[key]:
            field = row.field(name)
            if kind in {'block', 'array'}:
                for item in (field.as_block() if kind == 'block' else field.as_array()) or ():
                    visit(item)
            elif kind == 'struct':
                child = field.as_struct()
                if child is not None:
                    visit(child)
            elif kind == 'tag reference':
                if name in compiled_references:
                    field.set(None)
                elif field.value and field.value[1]:
                    group, path = field.value
                    target = targets.get((group, path.replace('/', '\\').casefold()))
                    if target is not None:
                        field.set((group, target))
            else:
                value = field.value
                if not isinstance(value, int):
                    continue
                name = name.lower()
                if name in _RUNTIME_INDICES or (name == 'bsp index' and row.name == 'global_decorator_placement_block'):
                    field.set(-1)
                elif name in _RUNTIME_MASKS:
                    field.set(0)
                elif name in _BSP_INDICES:
                    field.set(mappings['structure bsps'].get(value, -1))
                elif name in _BSP_MASKS:
                    field.set(_remap_mask(value, mappings['structure bsps']))
                elif name == 'structure design zone flags':
                    field.set(_remap_mask(value, mappings['structure designs']))
                elif name in _ZONE_INDICES:
                    field.set(mappings['zone sets'].get(value, -1))

    root = document.tag.root()
    for name in COMPILED_BLOCKS | {'scenario cluster data', 'scenario trigger volumes mopp code'}:
        field = root.field(name)
        if field is None:
            continue
        if field.type_name == 'block':
            field.as_block().clear()
        elif field.type_name == 'tag reference':
            field.set(None)
    for row in document.block(root, 'zone sets'):
        fog = row.field('planar fog visibility')
        if fog is not None:
            fog.as_block().clear()
    visit(document.tag.root())


def initialize_children(parent_path, template_path, tags_root, *, game='halo4'):
    """Commit missing local children and the rebuilt parent links together."""
    pending = {}
    owners = {}
    references = {}
    active = set()
    tags_root = Path(tags_root).resolve()
    with read_only_tags(), ExitStack() as stack:
        def open_tag(path):
            return stack.enter_context(ScenarioDocument(path, tags_root=tags_root, game=game, must_exist=True))

        parent = open_tag(parent_path)
        template = open_tag(template_path)
        if not len(_child_references(template)):
            return 0
        active.add(template.system_path)
        owners[parent.system_path] = template.system_path
        references[('scnr', str(Path(template.path).with_suffix('')))] = str(Path(parent.path).with_suffix(''))

        def collect(owner):
            for row in _child_references(owner):
                child = owner.reference(row, 'tag')
                if child is None:
                    continue
                source = Path(child.Filename).resolve()
                target = child_target(parent.system_path, child.ShortName, parent.game).resolve()
                if not source.is_relative_to(tags_root) or not target.is_relative_to(parent.system_path.parent):
                    raise ExportCancelled('Child scenario templates and outputs must be inside their tags folders')
                if source == target or source in active:
                    raise ExportCancelled(f'{source.name}: export child scenario templates to a separate asset folder without cyclic references')
                if target in owners:
                    if owners[target] != source:
                        raise ExportCancelled(f'{target.name}: multiple template children resolve to the same local tag')
                    continue
                owners[target] = source
                references[('scnr', str(Path(child.RelativePath)))] = str(target.relative_to(tags_root).with_suffix(''))
                if target.is_file():
                    continue
                document = open_tag(source)
                pending[target] = document
                active.add(source)
                collect(document)
                active.remove(source)

        collect(template)
        mappings = {}
        for table, (name, group) in _GEOMETRY.items():
            source, targets = _slots(template, table), _slots(parent, table)
            matches = _match_slots(source, targets, geometry=True)
            mappings[table] = matches
            for old, new in matches.items():
                references[(group, str(Path(source[old]).with_suffix('')))] = str(Path(targets[new]).with_suffix(''))
        mappings['zone sets'] = _match_slots(_slots(template, 'zone sets'), _slots(parent, 'zone sets'), geometry=False)
        if owners.keys() & owners.values():
            raise ExportCancelled('Choose a destination folder separate from the scenario templates')

        files = []
        for destination, document in pending.items():
            unsplit_scenario(document, fresh=True)
            remaps = dict(references)
            child_mappings = _child_slots(document, parent, mappings, remaps)
            _rewrite_child(document, child_mappings, remaps)
            files.append((destination, document.tag.write_to_bytes()))

        rows = _child_references(parent)
        rows.copy_from(_child_references(template))
        for row in rows:
            child = parent.reference(row, 'tag')
            if child is not None:
                target = child_target(parent.system_path, child.ShortName, parent.game)
                parent.set_reference(row, 'tag', target)
        files.append((parent.system_path, parent.tag.write_to_bytes()))
    _commit_files(files)
    return len(pending)
