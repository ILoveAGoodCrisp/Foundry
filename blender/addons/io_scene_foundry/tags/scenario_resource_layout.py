"""Prepare and publish Reach's split scenario resource layout."""
from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory, gettempdir
from uuid import uuid4

from . import scenario_acoustics as acoustics, scenario_clusters as clusters, scenario_neuticles as neuticles
from . import scenario_lights as lights
from . import scenario_decorator_edits as decorators
from . import scenario_cutscene_resource_merge as cutscenes
from . import scenario_lighting_resource_merge as lighting
from . import scenario_object_resource_merge as object_merge
from . import scenario_performance_resource_merge as performances
from . import scenario_trigger_resource_merge as triggers
from .scenario_environment_references import FIELDS as ENVIRONMENT_SELECTORS
from .backend import group_names, read_only_tags
from .scenario import ScenarioDocument
from .scenario_objects import object_identifier
from .scenario_resources import LEGACY_SOUND_CLUSTERS, _fingerprint, _references
from .scenario_save_history import FilePayload, current, read_bytes, revision
from .scenario_structure_inspection import dependency_path
from .scenario_structure_publish import reference_fields


RESOURCES = 'scenario resources'
SPLIT = 'new split resources'
KEEP_PATHS = "don't reset split resource paths"
# Keep the placement signature stable as support for these resource kinds expands.
OBJECT_LINK_GROUPS = frozenset({'*cen', '*ipd', '*ehi', '*qip', '*eap', '*igh', 'dgr*', '*fsc', '*sce', '*rea'})
LEGACY_OBJECT_LINK_GROUPS = frozenset({'*cen', '*ipd', '*ehi', '*qip', '*eap', 'dgr*'})

CLUSTER_FIELDS = ((clusters.SPLIT, clusters.MAIN),
                  *((clusters.palette_field(palette, True), palette)
                    for _, palette in clusters.ASSIGNMENTS.values()))

# Keep each category's placements and indexed palette rows together.
MERGE_CATEGORIES = {
    'COMMENTS': ('/**/', (('comments', 'comments'),)),
    'DECALS': ('dec*', (('palette', 'decal palette'), ('decals', 'decals'))),
    'DECORATORS': (decorators.RESOURCE_GROUP, (('decorators', 'decorators'),)),
    'CUTSCENES': (cutscenes.GROUP, cutscenes.FIELDS),
    'PERFORMANCES': (performances.GROUP, performances.FIELDS),
    'TRIGGERS': (triggers.GROUP, triggers.FIELDS),
    'DUMPLINGS': ('dmp*', (('atmosphere dumplings', 'atmosphere dumplings'),
                         ('weather dumplings', 'weather dumplings'))),
    'CLUSTERS': ('clu*', CLUSTER_FIELDS),
    **lighting.CATEGORIES,
}


@dataclass(frozen=True)
class Package:
    source: Path
    root: Path
    baseline: str
    action: str
    dependencies: tuple[tuple[Path, Path, str], ...]
    links: tuple[tuple[tuple[int, int, str], Path], ...]
    assets: tuple[tuple[Path, FilePayload], ...]
    merged: tuple[tuple[str, int, int, bool], ...] = ()
    candidate: bytes | None = None
    foreign_bsps: tuple[str, ...] = ()
    object_blocks: tuple[str, ...] = ()
    unlinked_sources: tuple[Path, ...] = ()
    archived_sound_clusters: tuple[tuple[Path, int], ...] = ()
    archived_performance_points: tuple[tuple[Path, int], ...] = ()
    source_updates: tuple[tuple[Path, bytes, str], ...] = ()
    preserve_main_placements: bool = False

    @property
    def touched(self):
        return self.source, *(path for path, _ in self.assets), *(path for path, _, _ in self.source_updates)


@lru_cache(maxsize=4)
def categories(definitions):
    schema = json.loads((definitions / 'scenario.json').read_text(encoding='utf-8'))
    fields = schema['structs']['scenario_split_resources_block_struct']['fields']
    extensions = group_names(str(definitions / '_meta.json'))
    return tuple((field['name'].rstrip('*^'), group, extensions[group])
                 for field in fields if field['type'] == 'tag_reference'
                 for group in field['definition']['allowed'])


def references(document):
    """Keep the authored row and field addresses, including duplicate paths."""
    for i, resource in enumerate(document.block(document.tag.root(), RESOURCES)):
        for j, split in enumerate(document.block(resource, SPLIT)):
            for field, group, _ in categories(document.definitions / document.definitions_profile):
                if reference := document.reference(split, field):
                    yield (i, j, field), group, reference.RelativePathWithExtension


def object_layout(document):
    """Links that determine the namespace of placements loaded by Sapien."""
    return object_layouts(document)[0]


def object_layouts(document):
    links = [(group, path_key(path)) for _, group, path in references(document) if group in OBJECT_LINK_GROUPS]
    def digest(groups):
        selected = [link for link in links if link[0] in groups]
        return revision(json.dumps(selected, separators=(',', ':')).encode())
    legacy = frozenset((digest(LEGACY_OBJECT_LINK_GROUPS), digest(LEGACY_OBJECT_LINK_GROUPS | {'*sce'})))
    return '2:' + digest(OBJECT_LINK_GROUPS), legacy


def linked_object_resource(document, category):
    group, specs = object_merge.GROUPS[category]
    extension = group_names(str(document.definitions / document.definitions_profile / '_meta.json'))[group]
    matches = [(reference, layer) for reference, layer in _references(document, existing_only=False)
               if reference.Extension == extension]
    if not matches:
        return None
    if len(matches) != 1 or matches[0][1]:
        raise ValueError(f'This scenario partitions its {specs[0][1]} resource. Consolidate it before live editing.')
    path = dependency_path(document.tags_root, matches[0][0].RelativePathWithExtension)
    tag, _ = read_tag(document, path, group)
    return tag


def future_row(document):
    rows = document.block(document.tag.root(), RESOURCES)
    slots = [(i, j) for i, row in enumerate(rows) for j in range(len(document.block(row, SPLIT)))]
    if len(slots) > 1:
        raise ValueError('This scenario has several empty split resource rows. Resolve the layout before splitting.')
    return slots[0] if slots else (0, 0)


def stage_input(document, private_scenario):
    # The category generator takes the main scenario as its source. Detach
    # other resource rows from this copy so all its outputs are private.
    document.block(document.tag.root(), RESOURCES).clear()
    document.tag.write_atomic(private_scenario)


def path_key(path):
    return str(PureWindowsPath(path)).casefold()


def split_targets(document, private_scenario, slot):
    folder = private_scenario.parent / 'resources'
    i, j = slot
    return tuple(((i, j, name), group, folder / f'{private_scenario.stem}.{extension}')
                 for name, group, extension in categories(document.definitions / document.definitions_profile))


def read_tag(document, source, group):
    data = read_bytes(source)
    tag = document.api.TagFile.read_from_bytes(data)
    if tag.group_tag != group:
        raise ValueError(f'{source.name} has the wrong Reach resource tag type.')
    return tag, data


def rewrite(document, tag, destinations, private_scope):
    extensions = group_names(str(document.definitions / document.definitions_profile / '_meta.json'))
    changed = False
    for field in reference_fields(tag.root(), {}):
        ref = field.value
        if not ref or not ref[1]:
            continue
        code, name = ref
        relative = PureWindowsPath(name)
        if relative.anchor or '..' in relative.parts:
            raise ValueError(f'A split resource contains an invalid reference to {name}.')
        extension = extensions.get(document.api.format_group_tag(code))
        destination = destinations.get(path_key(f'{relative}.{extension}'))
        if destination is not None:
            mapped = str(destination.relative_to(document.tags_root).with_suffix(''))
            if mapped != name:
                field.set((code, mapped))
                changed = True
        elif private_scope is not None and document.tags_root.joinpath(*relative.parts).is_relative_to(private_scope):
            raise ValueError(f'A split resource still depends on an unpublished build file {name}.')
    return changed


def prepare(path, root, action, *, generate=None, merge_category=None, preserve_main_placements=False):
    """Freeze the exact reviewed file list against a saved scenario revision."""
    if path.resolve() != path or not path.is_relative_to(root):
        raise ValueError('Use a local scenario tag in the active Reach project.')
    baseline = revision(read_bytes(path))
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        present = tuple(references(document))
        if action == 'MERGE':
            return prepare_merge(document, baseline, present, merge_category,
                                 preserve_main_placements=preserve_main_placements)
        if action == 'SPLIT' and present:
            raise ValueError('This scenario is already split. Use Prepare Resource Copy to copy its current layout.')
        if action in {'RELOCATE', 'CONSOLIDATE'} and not present:
            raise ValueError('This scenario has no split resources.')
        if action in {'SPLIT', 'CONSOLIDATE'}:
            if generate is None:
                raise ValueError('This resource operation requires the Reach Sapien generator.')
            return generate(document, baseline, action)
        if action != 'RELOCATE':
            raise ValueError('Unknown scenario resource layout operation.')
        return freeze(document, baseline, action,
                      ((address, group, relative, dependency_path(root, relative))
                       for address, group, relative in present))


def merge_source(document, present, category, *, optional=False):
    group, _ = (object_merge.GROUPS if category in object_merge.GROUPS else MERGE_CATEGORIES)[category]
    matches = [(address, relative) for address, kind, relative in present if kind == group]
    if optional and not matches:
        return None
    if len(matches) != 1:
        raise ValueError(f'Merging requires one linked {category.lower()} resource.')
    address, relative = matches[0]
    root = document.tags_root
    reference = root.joinpath(*PureWindowsPath(relative).parts)
    path = dependency_path(root, relative)
    resource, data = read_tag(document, path, group)
    return address, resource.root(), (reference, path, revision(data))


def prepare_object_merge(document, scenario, present, category, selected, *, preserve_main_placements=False):
    sources = {category: selected}
    dependencies = [selected[2]]
    light_labels = None
    light_links = category == 'LIGHTS' and any(index >= 0 for _, index in
                                               object_merge.light_group_references(document, selected[1]))
    if category == 'DEVICES' or light_links:
        other = 'DEVICES' if category == 'LIGHTS' else 'LIGHTS'
        related = merge_source(document, present, other, optional=True)
        if related is not None:
            dependencies.append(related[2])
            placement_source, group_source = (selected, related) if category == 'LIGHTS' else (related, selected)
            light_labels = object_merge.light_group_labels(document, placement_source[1], group_source[1])
            primary = document.block(scenario, 'device groups')
            if any(i >= len(primary) or primary[i].field('name').value.casefold() != label
                   for i, label in light_labels.items() if i >= 0):
                # Both links must change together. Reach addresses the device
                # resource by its numeric slots even for main-tag light rows.
                sources = {'DEVICES': group_source, 'LIGHTS': placement_source}

    merged = {}
    blocks = []
    for kind, (_, resource, _) in sources.items():
        fields = object_merge.GROUPS[kind][1]
        object_blocks = tuple(name for _, block, palette, _ in fields for name in (block, palette))
        if kind == 'SOUND':
            dependencies.extend(sound_palette_dependencies(document, resource, present))
        before_emitters = neuticles.catalog(document) if kind == 'EFFECTS' else None
        previous_refs = merged_tag_references(document, scenario, object_blocks)
        previous_placements = placement_tag_paths(document, scenario, fields) if kind != 'LIGHTS' else {}
        groups = (object_merge.light_group_slots(document, scenario, light_labels)
                  if kind == 'LIGHTS' and light_labels is not None else None)
        keep_main = preserve_main_placements and kind in object_merge.PRESERVE_MAIN_PLACEMENTS
        for name, (previous, before), (count, fingerprint) in object_merge.merge(
                document, resource, kind, light_groups=groups, preserve_main_placements=keep_main):
            original = merged[name][:2] if name in merged else (previous, before)
            merged[name] = (*original, count, fingerprint)
        required = {name for key, name in placement_tag_paths(document, scenario, fields).items()
                    if key not in previous_placements or previous_placements[key] != name}
        if '' in required:
            raise ValueError('A new or changed split placement has an empty palette reference.')
        dependencies.extend(merged_tag_dependencies(document, scenario, object_blocks,
                                                   {path_key(name) for name in previous_refs} - required))
        if before_emitters is not None:
            dependencies.extend(emitter_dependencies(document, before_emitters))
        if kind != 'LIGHTS':
            blocks.extend(block for _, block, _, _ in fields)
    review = [(name, previous, count, fingerprint != before)
              for name, (previous, before, count, fingerprint) in merged.items()]
    payloads = [(name, metrics[3]) for name, metrics in merged.items()]
    return review, payloads, dependencies, tuple(blocks), {part[0] for part in sources.values()}


def prepare_merge(document, baseline, present, category, *, preserve_main_placements=False):
    if category not in MERGE_CATEGORIES and category not in object_merge.GROUPS:
        raise ValueError('Choose a resource category to merge.')
    if preserve_main_placements and category not in object_merge.PRESERVE_MAIN_PLACEMENTS:
        raise ValueError('This resource category has no main-only object placement option.')
    selected = merge_source(document, present, category)
    address, resource, dependency = selected
    path = dependency[1]
    root = document.tags_root
    tag = document.tag
    scenario = tag.root()
    merged = []
    payloads = []
    dependencies = [dependency]
    removed = {address}
    blocks = ()
    foreign_bsps = ()
    archived_performance_points = ()
    if category in object_merge.GROUPS:
        merged, payloads, dependencies, blocks, removed = prepare_object_merge(
            document, scenario, present, category, selected, preserve_main_placements=preserve_main_placements)
    elif category == 'CUTSCENES':
        fields = {'editor folders', *(local for local, _ in cutscenes.FIELDS)}
        if {field.clean_name for field in resource.fields() if field.clean_name} != fields:
            raise ValueError(f'{path.name} has an incompatible Reach cutscene layout.')
        before = {path_key(relative) for relative in cutscenes.cinematic_paths(document, scenario) if relative}
        for name, (previous, prior), (count, fingerprint) in cutscenes.merge(document, resource, dependencies):
            if prior != fingerprint or name in dict(cutscenes.FIELDS).values():
                merged.append((name, previous, count, fingerprint != prior))
            payloads.append((name, fingerprint))
        dependencies.extend(merged_cutscene_dependencies(document, scenario, before))
    elif category == 'PERFORMANCES':
        ref_blocks = (performances.BLOCK, performances.CHARACTERS, 'weapon palette', 'vehicle palette')
        before = {path_key(name) for name in merged_tag_references(document, scenario, ref_blocks)}
        metrics, archived = performances.merge(document, resource, dependencies)
        for name, (previous, prior), (count, fingerprint) in metrics:
            if prior != fingerprint or name in dict(performances.FIELDS).values():
                merged.append((name, previous, count, fingerprint != prior))
            payloads.append((name, fingerprint))
        dependencies.extend(merged_tag_dependencies(document, scenario, ref_blocks, before))
        if archived:
            archived_performance_points = ((dependency[0], archived),)
    elif category == 'TRIGGERS':
        for name, (previous, prior), (count, fingerprint) in triggers.merge(document, resource, dependencies):
            if prior != fingerprint or name in dict(triggers.FIELDS).values():
                merged.append((name, previous, count, fingerprint != prior))
            payloads.append((name, fingerprint))
    elif category in lighting.CATEGORIES:
        fields = dict(lighting.CATEGORIES[category][1]).values()
        existing = {path_key(name) for name in merged_tag_references(document, scenario, fields)}
        for name, (previous, prior), (count, fingerprint) in lighting.merge(document, resource, category, dependencies):
            if prior != fingerprint or name in fields:
                merged.append((name, previous, count, fingerprint != prior))
            payloads.append((name, fingerprint))
        dependencies.extend(merged_tag_dependencies(document, scenario, fields, existing))
    else:
        fields = MERGE_CATEGORIES[category][1]
        expected = {name for name, _ in fields}
        if {field.clean_name for field in resource.fields() if field.clean_name} != expected:
            raise ValueError(f'This version of {path.name} has a different resource layout.')
        if category == 'DECORATORS':
            dependencies.extend(merged_decorator_dependencies(document, resource))
        for source, target in fields:
            incoming, existing = resource.field(source), scenario.field(target)
            if existing is None or incoming.type_name != 'block' or existing.type_name != 'block':
                raise ValueError(f'{path.name} has an incompatible {target} block.')
            before = _fingerprint(existing)
            previous_count = decorator_count(existing) if category == 'DECORATORS' else len(existing.as_block())
            if target == clusters.MAIN:
                foreign_bsps = copy_scenario_clusters(document, incoming.as_block(), existing.as_block())
                fingerprint = _fingerprint(existing)
            else:
                fingerprint = _fingerprint(incoming)
                if fingerprint != before:
                    existing.as_block().copy_from(incoming.as_block())
            incoming_count = decorator_count(existing) if category == 'DECORATORS' else len(existing.as_block())
            merged.append((target, previous_count, incoming_count, fingerprint != before))
            payloads.append((target, fingerprint))

    if category == 'DECALS':
        dependencies.extend(merged_decal_dependencies(document, scenario))
    elif category == 'CLUSTERS':
        dependencies.extend(merged_cluster_dependencies(document, scenario, present))
    elif category == 'DUMPLINGS':
        for block, operand, palette in (('atmosphere dumplings', 'atmosphere', 'atmosphere'),
                                         ('weather dumplings', 'weather', 'weather palette')):
            limit = len(document.block(scenario, palette))
            if any(not -1 <= row.field(operand).value < limit for row in document.block(scenario, block)):
                raise ValueError(f'The split {block} refer to a missing scenario palette entry.')

    rows = document.block(scenario, RESOURCES)
    for i, j, link in sorted(removed):
        document.block(rows[i], SPLIT)[j].field(link).set(None)
    retained = {address[0] for address, _, _ in present if address not in removed}
    for i in {address[0] for address in removed} - retained:
        document.block(rows[i], SPLIT).clear()
        rows[i].field('flags').set_flag(KEEP_PATHS, False)

    candidate = tag.write_to_bytes()
    verified = document.api.TagFile.read_from_bytes(candidate).root()
    if any(_fingerprint(verified.field(name)) != stamp for name, stamp in payloads):
        raise ValueError(f'{path.name} did not round-trip into the standalone blocks.')
    sources = tuple(root.joinpath(*PureWindowsPath(relative).parts)
                    for address, _, relative in present if address in removed)
    archived = legacy_sound_records(resource, dependency[0]) if category == 'SOUND' else ()
    source_updates = tuple((file, data, stamp)
                           for file, (data, stamp) in sorted(getattr(document, '_scenario_source_updates', {}).items()))
    package = Package(document.system_path, root, baseline, 'MERGE', tuple(dependencies),
                      (), (), tuple(merged), candidate, foreign_bsps, blocks,
                      unlinked_sources=sources, archived_sound_clusters=archived,
                      archived_performance_points=archived_performance_points, source_updates=source_updates,
                      preserve_main_placements=preserve_main_placements)
    verify(package)
    return package


def placement_tag_paths(document, scenario, fields):
    result = {}
    for _, block, palette, _ in fields:
        rows = document.block(scenario, palette)
        for index, row in enumerate(document.block(scenario, block)):
            slot = row.field('type').value
            if slot == -1:
                continue
            reference = document.reference(rows[slot], 'name') if 0 <= slot < len(rows) else None
            identity = index if block == lights.PLACEMENTS else object_identifier(row)
            result[block, identity] = path_key(reference.RelativePathWithExtension) if reference else ''
    return result


def emitter_dependencies(document, before):
    after = neuticles.catalog(document)
    old = {row.uid: row for row in before.rows}
    old_palette = {entry.uid: entry.path for entry in before.palette}
    palette = {entry.uid: entry.path for entry in after.palette}
    required = {path_key(path) for uid, path in palette.items() if path and old_palette.get(uid) != path}
    required.update(path_key(palette[row.palette]) for row in after.rows
                    if row != old.get(row.uid) and palette.get(row.palette))
    kept = {path_key(path) for path in old_palette.values() if path} - required
    yield from merged_tag_dependencies(document, document.tag.root(), (neuticles.PALETTE,), kept)


def sound_palette_dependencies(document, source, present):
    """Keep acoustic indices valid in both the standalone tag and loaded clusters."""
    used = {row.field(field).value for block in acoustics.BLOCKS
            for row in document.block(source, block) for field in ENVIRONMENT_SELECTORS[block]}
    if not used - {-1}:
        return
    linked = [relative for _, group, relative in present if group == 'clu*']
    if not linked:
        return
    if len(linked) != 1:
        raise ValueError('The cluster palette is split across several resources. Merge Cluster Data before Sound Scenery.')
    relative, = linked
    path = dependency_path(document.tags_root, relative)
    tag, data = read_tag(document, path, 'clu*')
    names = acoustics.preset_names(source)
    main = acoustics.preset_slots(names, acoustics.preset_names(document.tag.root()))
    loaded = acoustics.preset_slots(names, acoustics.preset_names(tag.root()))
    if any(main.get(index) != loaded.get(index) for index in used):
        raise ValueError('The linked cluster and main scenario palettes assign different acoustic slots. Merge Cluster Data before Sound Scenery.')
    yield document.tags_root.joinpath(*PureWindowsPath(relative).parts), path, revision(data)


def copy_scenario_clusters(document, incoming, target):
    known = {}
    for row in document.block(document.tag.root(), 'structure bsps'):
        ref = document.reference(row, 'structure bsp')
        if ref is None:
            raise ValueError('The scenario includes an unbound structure BSP slot.')
        key = clusters.key(ref.RelativePath)
        if key in known:
            raise ValueError(f'{ref.ShortName} occupies multiple structure BSP slots.')
        known[key] = ref.ShortName

    selected = set()
    foreign = {}
    for index, row in enumerate(incoming):
        ref = document.reference(row, 'bsp')
        key = clusters.key(ref.RelativePath) if ref is not None else ''
        if key not in known:
            foreign[index] = ref.ShortName if ref is not None else '(Unbound BSP)'
            continue
        if key in selected:
            raise ValueError(f'The cluster resource contains multiple records for {known[key]}.')
        selected.add(key)
    missing = known.keys() - selected
    if missing:
        names = ', '.join(known[key] for key in sorted(missing))
        raise ValueError(f'The cluster resource has no record for {names}.')
    target.copy_from(incoming)
    for index in reversed(foreign):
        target.delete(index)
    return tuple(foreign.values())


def merged_cluster_dependencies(document, scenario, present):
    limits = {name: len(document.block(scenario, name)) for _, name in CLUSTER_FIELDS[1:]}
    if any(count > 128 for count in limits.values()):
        raise ValueError('Reach supports up to 128 presets per environment palette.')
    for row in document.block(scenario, clusters.MAIN):
        bsp = document.reference(row, 'bsp').ShortName
        for field, (_, palette) in clusters.FIELDS.items():
            values = (row.field(field).value,) if field == clusters.DEFAULT_ACOUSTICS else (
                entry.field('type').value for entry in document.block(row, field))
            if any(not -1 <= value < limits[palette] for value in values):
                raise ValueError(f'{bsp} references a missing {palette} entry.')

    sources = [(scenario, ENVIRONMENT_SELECTORS, limits)]
    for group, blocks in (('dmp*', ('atmosphere dumplings', 'weather dumplings')),
                          ('*sce', ('acoustic sectors', 'acoustic transitions'))):
        relatives = [relative for _, kind, relative in present if kind == group]
        if len(relatives) > 1:
            raise ValueError('The scenario partitions an environment dependency across multiple resources.')
        if relatives:
            relative = relatives[0]
            path = dependency_path(document.tags_root, relative)
            tag, data = read_tag(document, path, group)
            root = tag.root()
            local_limits = limits
            if group == '*sce' and (count := len(document.block(root, 'acoustics palette'))):
                local_limits = {**limits, 'acoustics palette': count}
            sources.append((root, {name: ENVIRONMENT_SELECTORS[name] for name in blocks}, local_limits))
            yield document.tags_root.joinpath(*PureWindowsPath(relative).parts), path, revision(data)

    for source, fields, source_limits in sources:
        for name, selectors in fields.items():
            for row in document.block(source, name):
                for field, palette in selectors.items():
                    if not -1 <= row.field(field).value < source_limits[palette]:
                        raise ValueError(f'A {name} selector refers to a missing {palette} entry.')

    yield from merged_tag_dependencies(document, scenario, limits)


def merged_tag_references(document, scenario, blocks):
    extensions = group_names(str(document.definitions / document.definitions_profile / '_meta.json'))
    layouts = {}
    dependencies = set()
    for block in blocks:
        for row in document.block(scenario, block):
            for field in reference_fields(row, layouts):
                if not (ref := field.value) or not ref[1]:
                    continue
                code, name = ref
                extension = extensions.get(document.api.format_group_tag(code))
                if not extension:
                    raise ValueError(f'Unknown Reach tag type for {name}.')
                dependencies.add(f'{name}.{extension}')
    return frozenset(dependencies)


def merged_tag_dependencies(document, scenario, blocks, preserved=()):
    for relative in sorted(merged_tag_references(document, scenario, blocks)):
        path = dependency_path(document.tags_root, relative)
        try:
            stamp = revision(read_bytes(path))
        except FileNotFoundError as exc:
            if path_key(relative) in preserved:
                continue  # Keep existing unresolved stock reference slots.
            raise ValueError(f'The split resource depends on missing {path.name}.') from exc
        yield document.tags_root.joinpath(*PureWindowsPath(relative).parts), path, stamp


def merged_decal_dependencies(document, scenario):
    palette = document.block(scenario, 'decal palette')
    placements = document.block(scenario, 'decals')
    bsp_count = min(16, len(document.block(scenario, 'structure bsps')))
    if len(palette) > 128 or len(placements) > 65536:
        raise ValueError('Reach supports 128 decal palette entries and 65,536 placements.')
    used = set()
    for row in placements:
        index = row.field('decal palette index').value
        if not 0 <= index < len(palette):
            raise ValueError('The split decals refer to a missing palette entry.')
        if (row.field('manual bsp flags').value & 0xffff) >> bsp_count:
            raise ValueError('The split decals refer to a BSP outside this scenario.')
        used.add(index)
    checked = set()
    for index in sorted(used):
        reference = document.reference(palette[index], 'reference')
        if reference is None or reference.Extension != 'decal_system':
            raise ValueError(f'Split decal palette entry {index + 1} has no decal system tag.')
        relative = reference.RelativePathWithExtension
        lexical = document.tags_root.joinpath(*PureWindowsPath(relative).parts)
        if lexical in checked:
            continue
        checked.add(lexical)
        source = dependency_path(document.tags_root, relative)
        try:
            stamp = revision(read_bytes(source))
        except FileNotFoundError as exc:
            raise ValueError(f'The split decals depend on missing {reference.ShortNameWithExtension}.') from exc
        yield lexical, source, stamp


def merged_decorator_dependencies(document, resource):
    if len(document.block(resource, 'decorators')) > 1:
        raise ValueError('Reach supports one decorator source group per scenario.')
    current = decorators.catalog(document)
    incoming = decorators.catalog(document, source=resource)
    if len(incoming.sets) > 48 or len(incoming.palette) > 8:
        raise ValueError('Reach supports 48 decorator sets and 8 brush palettes.')
    selections = (incoming.current_set, incoming.current_palette, *(key for row in incoming.palette for key in row.sets))
    if any(key.startswith('#index:') for key in selections):
        raise ValueError('The decorator resource has an invalid current set or brush palette selection.')
    previous = {(path_key(s.path), s.signature, s.surface_signature) for s in current.sets if s.path}
    checked = {}
    for source in incoming.sets:
        if len(source.rows) % decorators.STRIDE or len(source.rows) > decorators.STRIDE * 262144:
            raise ValueError('The decorator resource contains an invalid placement buffer.')
        if not source.path and not source.rows:
            continue
        relative = decorators.tag_path(source.path)
        path = dependency_path(document.tags_root, relative)
        unchanged = (path_key(source.path), source.signature, source.surface_signature) in previous
        try:
            asset, data = read_tag(document, path, 'dctr')
        except FileNotFoundError:
            if unchanged:
                continue  # Preserve existing unresolved stock slots.
            raise ValueError(f'Missing decorator set: {relative}') from None
        checked[relative] = (document.tags_root / relative, path, revision(data))
        if unchanged:
            continue
        root = asset.root()
        type_count = len(document.block(root, 'decorator types'))
        if source.rows and max(source.rows[12::decorators.STRIDE]) >= type_count:
            raise ValueError(f'{path.name} has a placement with a missing decorator type.')
        binding = root.field('render model') or root.field('Base')
        model = document.reference(root, binding.clean_name) if binding is not None else None
        if model is not None:
            relative_model = model.RelativePathWithExtension
            model_path = dependency_path(document.tags_root, relative_model)
            try:
                _, data = read_tag(document, model_path, 'mode')
            except FileNotFoundError:
                raise ValueError(f'Missing decorator render model: {relative_model}') from None
            lexical = document.tags_root.joinpath(*PureWindowsPath(relative_model).parts)
            checked[relative_model] = (lexical, model_path, revision(data))
    yield from checked.values()


def merged_cutscene_dependencies(document, scenario, preserved):
    groups = group_names(str(document.definitions / document.definitions_profile / '_meta.json'))
    for reference, path, stamp in merged_tag_dependencies(document, scenario, ('cinematics',), preserved):
        yield reference, path, stamp
        if path_key(reference.relative_to(document.tags_root)) in preserved:
            continue
        tag, data = read_tag(document, path, 'cine')
        if revision(data) != stamp:
            raise ValueError(f'{path.name} changed while preparing the cutscene merge.')
        for field in reference_fields(tag.root(), {}):
            if not (target := field.value) or not target[1]:
                continue
            group = document.api.format_group_tag(target[0])
            if group not in groups:
                raise ValueError(f'{path.name} has an unsupported tag dependency.')
            relative = f'{target[1]}.{groups[group]}'
            lexical = document.tags_root.joinpath(*PureWindowsPath(relative).parts)
            dependency = dependency_path(document.tags_root, relative)
            try:
                _, data = read_tag(document, dependency, group)
            except FileNotFoundError:
                raise ValueError(f'{path.name} depends on missing {dependency.name}.') from None
            yield lexical, dependency, revision(data)


def decorator_count(field):
    return sum(len(row.field('placements').as_block()) for group in field.as_block()
               for row in group.field('sets').as_block())


def generated(document, baseline, private_scenario, action):
    folder = private_scenario.parent
    # The consolidation check compares by category, independent of how many
    # split rows the authored layout has or where those resources are stored.
    targets = split_targets(document, private_scenario, future_row(document) if action == 'SPLIT' else (0, 0))
    for _, _, path in targets:
        if path.resolve() != path or not path.is_file():
            raise ValueError(f'Sapien did not generate the expected local resource {path.name}.')
    if action == 'CONSOLIDATE':
        return consolidate(document, baseline, targets, private_scenario)
    return freeze(document, baseline, action,
                  ((address, group, str(path.relative_to(document.tags_root)), path)
                   for address, group, path in targets), private_scope=folder,
                  private_scenario=private_scenario)


def consolidate(document, baseline, targets, private_scenario):
    root, source = document.tags_root, document.system_path
    generated = {name: path for (_, _, name), _, path in targets}
    present = tuple(references(document))
    remapped = {path_key(private_scenario.relative_to(root)): source}
    for (_, _, name), _, relative in present:
        remapped[path_key(generated[name].relative_to(root))] = root.joinpath(*PureWindowsPath(relative).parts)
    checked, divergent, archived_sound, archived_performances = [], [], [], []
    for (_, _, name), group, relative in present:
        path = dependency_path(root, relative)
        original, data = read_tag(document, path, group)
        reproduction, _ = read_tag(document, generated[name], group)
        lexical = root.joinpath(*PureWindowsPath(relative).parts)
        if group == '*sce':
            archived_sound.extend(legacy_sound_records(original.root(), lexical))
        rewrite(document, reproduction, remapped, private_scenario.parent)
        if group == performances.GROUP:
            count = performances.legacy_point_count(document, original.root())
            if count:
                archived_performances.append((lexical, count))
            # Reach reads script points from the scenario and translates the
            # compact character and folder indices of linked performances.
            scenario = document.tag.root()
            equivalent = (performances.matches(document, original, scenario)
                          and performances.matches(document, reproduction, scenario))
        elif group in {lighting.SKY_GROUP, lighting.CUBE_GROUP, lighting.LIGHTING_GROUP}:
            scenario = document.tag.root()
            equivalent = (lighting.matches(document, scenario, original.root(), group)
                          and lighting.matches(document, scenario, reproduction.root(), group))
        else:
            equivalent = comparable_resource(original) == comparable_resource(reproduction)
        if not equivalent:
            divergent.append(path.name)
        checked.append((lexical, path, revision(data)))
    if divergent:
        names = ', '.join(divergent[:3])
        remaining = f' and {len(divergent) - 3} more' if len(divergent) > 3 else ''
        raise ValueError(f'The scenario cannot reproduce {names}{remaining}. Its resource links must be kept to preserve that data.')
    package = Package(source, root, baseline, 'CONSOLIDATE', tuple(checked), (), (),
                      archived_sound_clusters=tuple(archived_sound),
                      archived_performance_points=tuple(archived_performances))
    verify(package)
    return package


def legacy_sound_records(root, path):
    field = root.field(LEGACY_SOUND_CLUSTERS)
    count = len(field.as_block()) if field is not None else 0
    return ((path, count),) if count else ()


def comparable_resource(tag):
    if tag.group_tag == '*sce':
        # The supported Reach loader ignores these records. Compare only
        # active data; the original sound file remains an unchanged archive.
        legacy = tag.root().field(LEGACY_SOUND_CLUSTERS)
        if legacy is not None and len(legacy.as_block()):
            legacy.as_block().clear()
    mopp = tag.root().field('scenario trigger volumes mopp code') if tag.group_tag == 'trg*' else None
    if mopp is not None:
        # Reach serializes two process addresses in each baked trigger MOPP.
        # Compare all of the actual geometry checksum and collision bytecode.
        for entry in mopp.as_block():
            codes = entry.field('mopp code')
            if codes is None:
                continue
            for code in codes.as_block():
                for name in ('field pointer skip', 'm_data pointer'):
                    pointer = code.field(name)
                    if pointer is not None:
                        pointer.set(0)
    data = tag.write_to_bytes()
    if data[60:68] == b'MALB!gat' and data[76:84] == b'yalb\x02\x00\x00\x00':
        # The native generator assigns a fresh header CRC and file GUID. The
        # remaining envelope and every serialized chunk must match byte for byte.
        return data[:56] + data[60:92] + data[108:]
    return data


def freeze(document, baseline, action, files, *, private_scope=None, private_scenario=None):
    source, root = document.system_path, document.tags_root
    folder = source.parent / ('foundry_resources_' + uuid4().hex[:12])
    destinations, inputs, dependencies, links, assets = {}, {}, {}, [], []
    for address, group, relative, path in files:
        key = path_key(relative)
        if key not in inputs:
            filename = f'{source.stem}.{path.suffix[1:]}' if private_scope else path.name
            destination = folder / filename
            if destination in destinations.values():
                destination = folder / f'{len(inputs):03}' / filename
            destinations[key] = destination
            inputs[key] = relative, path, group
        elif inputs[key][1:] != (path, group):
            raise ValueError(f'The split layout has inconsistent references to {relative}.')
        links.append((address, destinations[key]))
    if private_scenario is not None:
        destinations[path_key(private_scenario.relative_to(root))] = source
    storage = gettempdir()
    with TemporaryDirectory(prefix='foundry_resource_layout_', dir=storage) as scratch:
        for key, (relative, path, group) in inputs.items():
            tag, data = read_tag(document, path, group)
            if private_scope is None:
                dependencies[key] = (root.joinpath(*PureWindowsPath(relative).parts), path, revision(data))
            if rewrite(document, tag, destinations, private_scope):
                data = tag.write_to_bytes()
            payload = destinations[key]
            temporary = Path(scratch) / payload.relative_to(folder)
            temporary.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_bytes(data)
            assets.append((payload, FilePayload.capture(temporary, storage)))
    package = Package(source, root, baseline, action, tuple(dependencies.values()), tuple(links), tuple(assets))
    verify(package)
    return package


def verify(package):
    if package.source.resolve() != package.source or not package.source.is_relative_to(package.root):
        raise ValueError('The scenario no longer belongs to the active project. Prepare the layout again.')
    if revision(read_bytes(package.source)) != package.baseline:
        raise ValueError('The scenario changed after preparing the resources. Prepare the layout again.')
    for reference, path, stamp in package.dependencies:
        if reference.resolve() != path or revision(read_bytes(path)) != stamp:
            raise ValueError(f'{path.name} changed after preparing the resources. Prepare the layout again.')
    for path, _ in package.assets:
        if path.resolve() != path or not path.is_relative_to(package.source.parent):
            raise ValueError(f'The resource destination {path.name} no longer belongs to the scenario folder.')


def stage(document, package, authored):
    if (document.system_path, document.tags_root) != (package.source, package.root):
        raise ValueError('The resource layout belongs to a different scenario or project.')
    verify(package)
    if document.tag.write_to_bytes() != authored:
        raise ValueError('Save the pending scenario edits, then prepare the resource layout again.')
    if package.action == 'MERGE':
        document._tag = document.api.TagFile.read_from_bytes(package.candidate)
        return ()
    rows = document.block(document.tag.root(), RESOURCES)
    if package.action == 'CONSOLIDATE':
        for row in rows:
            split = document.block(row, SPLIT)
            if len(split):
                split.clear()
                row.field('flags').set_flag(KEEP_PATHS, False)
        return ()
    for (i, j, name), destination in package.links:
        if not len(rows):
            rows.add()
        split = document.block(rows[i], SPLIT)
        if not len(split):
            split.add()
        document.set_reference(split[j], name, destination)
        rows[i].field('flags').set_flag(KEEP_PATHS, True)
    return package.assets


def restoring(document):
    scope = current()
    if scope is None or document.system_path not in scope.reads:
        return False
    disk = document.api.TagFile.read(document.system_path).root()
    return _fingerprint(disk.field(RESOURCES)) != _fingerprint(document.tag.root().field(RESOURCES))
