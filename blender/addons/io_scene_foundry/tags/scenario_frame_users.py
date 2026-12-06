"""Find Reach placement dependencies without changing their stored frame indices."""
from dataclasses import dataclass
from functools import lru_cache
import json

from . import scenario_reference_frames as frames
from .scenario_markers import field_name, scenario_schema


@dataclass(frozen=True)
class Field:
    name: str
    kind: str
    definition: str = ''
    children: tuple = ()


@dataclass(frozen=True)
class Use:
    slot: int
    path: tuple
    names: tuple = ()
    resource: str = ''

    @property
    def label(self):
        names = dict(self.names)
        parts = []
        for i, member in enumerate(self.path):
            if isinstance(member, int):
                suffix = f'“{names[i]}”' if names.get(i) else f'[{member}]'
                parts[-1] += f' {suffix}'
            else:
                parts.append(member)
        return ' / '.join(parts)

    @property
    def script_point(self):
        if self.resource or self.path[:3] != ('scripting data', 0, 'point sets'):
            return '', ''
        names = dict(self.names)
        return names.get(3, ''), names.get(5, '') if self.path[4:5] == ('points',) else ''

    @property
    def objective_task(self):
        path = self.path
        if (self.resource or len(path) != 9
                or path[::2] != ('ai objectives', 'tasks', 'direction', 'points', 'reference frame0')
                or path[5] != 0):
            return '', ''
        names = dict(self.names)
        return names.get(1, ''), names.get(3, '')

    @property
    def squad_spawn(self):
        path = self.path
        if self.resource or len(path) != 5 or path[0] != 'squads' or path[4] != 'reference frame':
            return '', '', ''
        kind = {'spawn points': 'SPAWN', 'spawn formations': 'FORMATION'}.get(path[2])
        names = dict(self.names)
        if kind and names.get(1) and names.get(3):
            return names[1], names[3], kind
        return '', '', ''


@dataclass(frozen=True)
class FrameUses:
    slot: int
    node: str
    axes: str
    uses: tuple
    moving_surface: bool = False


def fields(schema):
    """Compile just the branches that can contain a reference-frame selector."""
    @lru_cache(maxsize=None)
    def visit(definition):
        result = []
        for spec in schema['structs'][definition]['fields']:
            kind = spec['type']
            child = spec.get('definition', '')
            name = field_name(spec.get('name'))
            if kind == 'short_block_index' and child == 'ai_reference_frame_block':
                result.append(Field(name, 'selector'))
            elif kind in {'block', 'struct'}:
                if kind == 'block':
                    child = schema['blocks'][child]['struct']
                if nested := visit(child):
                    result.append(Field(name, kind, child, nested))
        return tuple(result)

    root = schema['blocks'][schema['block']]['struct']
    return root, visit(root)


@lru_cache(maxsize=1)
def scenario_fields():
    return fields(scenario_schema('reach'))


@lru_cache(maxsize=32)
def resource_fields(path):
    return fields(json.loads(path.read_text(encoding='utf-8')))[1]


def changed_anchors(before, after):
    result = {}
    for key, old in before.items():
        if old.identifier.type not in frames.ANCHOR_TYPES:
            continue
        new = after.get(key)
        if new is None or old.definition.replace('\\', '/').casefold() != new.definition.replace('\\', '/').casefold():
            result[old.identifier.key] = old, new
    return result


def matching_frames(table, changes):
    return {i: frame for i, frame in enumerate(table) if frame.object_id.key in changes}


def collect(document, slots, references, definition):
    from .scenario_attachment_markers import Catalog
    from .scenario_floor_points import has_moving_surface

    if not slots:
        return ()
    names = ()
    if definition:
        try:
            names = Catalog(document).get(definition)['node_names']
        except (OSError, RuntimeError, ValueError):
            pass
    by_slot = {slot: [] for slot in slots}
    for use in references:
        by_slot[use.slot].append(use)
    result = []
    for slot, frame in slots.items():
        node = f'Node {frame.node}'
        if 0 <= frame.node < len(names) and names[frame.node]:
            node = names[frame.node]
        try:
            axes = ''.join('XYZ'[i] for i in frame.projection)
        except ValueError:
            axes = 'Unknown axes'
        result.append(FrameUses(slot, node, axes, tuple(by_slot[slot]), has_moving_surface(document, frame)))
    return tuple(result)


def tag_name(row):
    for name in ('name', 'Name', 'point name'):
        field = row.field(name)
        if field is not None and isinstance(field.value, str) and field.value:
            return field.value
    return ''


def tag_uses(row, plan, wanted, path=(), ancestors=(), *, describe=False):
    for item in plan:
        field = row.field(item.name)
        if field is None:
            continue
        at = (*path, item.name)
        if item.kind == 'selector':
            if field.value in wanted:
                names = tuple((i, tag_name(record)) for i, record in ancestors) if describe else ()
                yield Use(field.value, at, names)
        elif item.kind == 'struct':
            yield from tag_uses(field.as_struct(), item.children, wanted, at, ancestors, describe=describe)
        else:
            for i, child in enumerate(field.as_block()):
                parents = (*ancestors, (len(at), child)) if describe else ()
                yield from tag_uses(child, item.children, wanted, (*at, i), parents, describe=describe)


def tag_references(document, wanted, *, linked_documents=None, check_inputs=None, describe=False):
    from dataclasses import replace
    from .backend import TagDocument, read_only_tags
    from .scenario_resources import _references
    from .scenario_save_history import read_bytes, revision

    if not wanted:
        return
    yield from tag_uses(document.tag.root(), scenario_fields()[1], wanted, describe=describe)
    paths = {ref.RelativePathWithExtension for ref, _ in _references(document, existing_only=False)}
    for row in document.block(document.tag.root(), 'scenario resources'):
        for source in document.block(row, 'ai resources'):
            if ref := document.reference(source, 'reference'):
                paths.add(ref.RelativePathWithExtension)
    for path in sorted(paths):
        file = document.tags_root / path.replace('\\', '/')
        schema = document.definitions / document.definitions_profile / (file.suffix[1:] + '.json')
        if not schema.is_file() or not (plan := resource_fields(schema)):
            continue
        resolved = file.resolve()
        staged = (linked_documents or {}).get(resolved) or (linked_documents or {}).get(file)
        if staged is not None:
            for use in tag_uses(staged.tag.root(), plan, wanted, describe=describe):
                yield replace(use, resource=file.name)
            continue
        with read_only_tags(), TagDocument(file, tags_root=document.tags_root, game='reach', must_exist=True) as resource:
            if check_inputs is not None:
                raw = read_bytes(resolved)
                resource._tag = resource.api.TagFile.read_from_bytes(raw)
                check_inputs.append((file, resolved, revision(raw)))
            for use in tag_uses(resource.tag.root(), plan, wanted, describe=describe):
                yield replace(use, resource=file.name)


def saved_users(document, wanted, *, linked_documents=None, check_inputs=None):
    for use in tag_references(document, wanted, linked_documents=linked_documents, check_inputs=check_inputs):
        yield use.slot, f'{use.resource} / {use.label}' if use.resource else use.label


def inspect_saved(document, identifier):
    slots = matching_frames(frames.catalog(document), {identifier.key})
    if not slots:
        return ()
    anchor = frames.placement_anchors(document, {identifier.key}).get(identifier.key)
    return collect(document, slots, tag_references(document, slots, describe=True), anchor[2] if anchor else '')


class AnchorInUse(ValueError):
    def __init__(self, reason, identifier):
        super().__init__(reason)
        self.identifier = identifier


def check_anchors(document, slots, changes, users):
    from .scenario_attachment_markers import Catalog
    from .scenario_floor_points import has_moving_surface

    catalog = getattr(document, '_attachment_catalog', None) or Catalog(document)
    checked = {}
    for index, label in users:
        if index in checked:
            continue
        frame = slots[index]
        old, new = changes[frame.object_id.key]
        if new is None:
            raise AnchorInUse(f'{old.name!r} anchors {label} through reference frame {index}. Detach or retarget it before deleting the object.', old.identifier)
        previous_model, new_model = catalog.get(old.definition), catalog.get(new.definition)
        previous, replacement = previous_model['node_names'], new_model['node_names']
        node = previous[frame.node] if 0 <= frame.node < len(previous) else ''
        if (not node or previous.count(node) != 1 or replacement.count(node) != 1
                or replacement.index(node) != frame.node):
            raise AnchorInUse(f'{old.name!r} needs model node {node or frame.node!r} at index {frame.node} for {label}. Detach or retarget it before replacing the tag.', old.identifier)
        checked[index] = previous_model['model'].casefold() == new_model['model'].casefold()

    for index, frame in slots.items():
        if checked.get(index) or not has_moving_surface(document, frame):
            continue
        old, new = changes[frame.object_id.key]
        if new is not None:
            previous_model, new_model = catalog.get(old.definition), catalog.get(new.definition)
            if previous_model['model'].casefold() == new_model['model'].casefold():
                continue
        raise AnchorInUse(f'{old.name!r} anchors generated navigation through reference frame {index}. Rebuild navigation without that moving surface before changing the anchor.', old.identifier)


def check_saved(document, changes, *, linked_documents=None, check_inputs=None):
    if not changes:
        return
    slots = matching_frames(frames.catalog(document), changes)
    if slots:
        check_anchors(document, slots, changes, saved_users(document, slots, linked_documents=linked_documents,
                                                           check_inputs=check_inputs))
