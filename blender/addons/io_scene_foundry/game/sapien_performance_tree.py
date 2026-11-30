"""Translate authored Thespian records into detached Reach Sapien tag blocks."""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import PureWindowsPath
import struct

from . import sapien_sync_native as native
from .object_transform import key
from .sapien_objective_tree import Layout, PendingEdit
from .sapien_palettes import AI_CATEGORIES, tag_path
from ..tags.scenario_ai import block, value
from ..tags.scenario_performance_points import POINTS, SET
from ..tags import scenario_performance_scenery as scenery


@dataclass(frozen=True)
class Row:
    raw: bytes
    strings: tuple
    children: tuple
    assets: tuple
    selectors: tuple
    reference_ids: tuple = ()
    retired: bool = False
    scenery_identity: str | None = None
    explicit_scenery_target: bool = False


# Only these fields are external indices. Actor selectors inside a line are
# local to the performance and have already been repaired by the editor.
PALETTES = {'Actor type': 'character', 'Weapon type': 'weapon', 'Vehicle type': 'vehicle'}
LINE_BLOCK = 32
LINE_WAIT = slice(8, 12)
POINT_ACTION_BLOCK = 28
ANIMATION_BLOCK = 40
SYNC_ACTION_BLOCK = 52
SCENERY_ACTION_BLOCK = 64
DIALOGUE_BLOCK = 76
SOUND_BLOCK = 88
LIVE_LINE_ACTIONS = {'Point interaction': (POINT_ACTION_BLOCK, 16), 'Animations': (ANIMATION_BLOCK, 28),
                     'Sync Actions': (SYNC_ACTION_BLOCK, 24), 'Scenery Sync Actions': (SCENERY_ACTION_BLOCK, 32),
                     'Dialog lines': (DIALOGUE_BLOCK, 8), 'Sounds': (SOUND_BLOCK, 24)}
LIVE_LINE_ACTION_OFFSETS = frozenset(offset for offset, _ in LIVE_LINE_ACTIONS.values())
PARTICIPANT_BLOCKS = {SYNC_ACTION_BLOCK: 12, SCENERY_ACTION_BLOCK: 20}
PARTICIPANT_DEFINITION = 'scenario_performance_line_sync_action_actor_block'


def capture(document, editor=None, point_table=None, objective_table=None):
    layout = Layout()
    root = document.tag.root()
    palettes = {kind: tuple(document.reference(row, 'reference' if kind == 'character' else 'name')
                            for row in block(root, f'{kind} palette')) for kind in PALETTES.values()}
    groups = block(root, 'scripting data')
    sets = tuple(block(groups[0], 'point sets')) if len(groups) else ()
    objectives = tuple(block(root, 'ai objectives'))
    folders = tuple(block(root, 'editor folders'))
    scenery_targets = None

    def named(rows, index):
        if not 0 <= index < len(rows):
            return None
        return value(rows[index], 'name')

    def convert(row, point_set, path):
        nonlocal scenery_targets
        strings, assets, children, selectors, reference_ids = [], [], [], [], []
        explicit_scenery = getattr(editor, 'scenery_refs', {}).get(path) if row.name == scenery.STRUCT else None
        scenery_identity = explicit_scenery
        if scenery_identity is None and row.name == scenery.STRUCT and (target := value(row, scenery.FIELD)):
            if scenery_targets is None:
                scenery_targets = scenery.by_name(document)
            scenery_identity = scenery_targets.get(target.casefold())
        assignment = objective_table is not None and row.name == 'scenario_performance_task_block_struct'
        ref = editor.task_refs.ref(editor, path) if assignment else None
        target_names = objective_table.name(ref) if ref is not None else None
        retired = ref is not None and target_names is None
        raw = row.raw if not retired else struct.pack('<hh', -1, -1)
        for name, offset, size, spec in layout.fields(row.name):
            if not size or not name:
                continue
            kind = spec['type']
            field = row.field(name)
            if kind == 'string_id':
                strings.append((offset, field.value or ''))
            elif kind == 'block':
                children.append((offset, spec['definition'], tuple(convert(r, point_set, (*path, name, i))
                                                                   for i, r in enumerate(field.as_block()))))
            elif kind == 'tag_reference':
                reference = document.reference(row, name)
                assets.append((offset, reference.RelativePathWithExtension if reference else ''))
            elif assignment and name in {'objective', 'task'}:
                if target_names and (name == 'objective' or target_names[1] is not None):
                    selectors.append((offset, 'ai objectives' if name == 'objective' else 'task',
                                      target_names[0] if name == 'objective' else target_names))
                    reference_ids.append((offset, ref[0] if name == 'objective' else ref))
            elif (point_table is not None and kind.endswith('block_index') and (name == SET or name.casefold() in POINTS)
                  and (field.value >= 0 or (*path, name) in editor.point_refs.edits)):
                identity = editor.point_refs.ref(editor, path, name)
                target = point_table.name(identity)
                if identity is not None:
                    reference_ids.append((offset, identity))
                if name == SET:
                    selectors.append((offset, 'point set', target[0] if target else None))
                else:
                    selectors.append((offset, 'point', target or (None, None)))
            elif kind.endswith('block_index') and field.value >= 0:
                index = field.value
                if name in PALETTES and 'custom' not in kind:
                    kind = PALETTES[name]
                    palette = palettes[kind]
                    reference = palette[index] if index < len(palette) else None
                    selectors.append((offset, kind, reference.RelativePathWithExtension if reference else None))
                elif name.casefold() in POINTS:
                    points = block(sets[point_set], 'points') if 0 <= point_set < len(sets) else ()
                    selectors.append((offset, 'point', (named(sets, point_set), named(points, index))))
                elif name == SET:
                    selectors.append((offset, 'point set', named(sets, index)))
                elif name == 'editor folder':
                    # Folder strings need not be unique. Keep the index and
                    # verify the exact name at the intended slot.
                    selectors.append((offset, 'editor folders', (index, named(folders, index))))
                elif name == 'objective':
                    selectors.append((offset, 'ai objectives', named(objectives, index)))
                elif name == 'task' and row.name == 'scenario_performance_task_block_struct':
                    objective = value(row, 'objective')
                    tasks = block(objectives[objective], 'tasks') if 0 <= objective < len(objectives) else ()
                    selectors.append((offset, 'task', (named(objectives, objective), named(tasks, index))))
        return Row(raw, tuple(strings), tuple(children), tuple(assets), tuple(selectors), tuple(reference_ids),
                   retired, scenery_identity, explicit_scenery is not None)

    return tuple(convert(row, value(row, SET), ('thespian', i)) for i, row in enumerate(block(root, 'thespian')))


def walk(row):
    yield row
    for _, _, children in row.children:
        for child in children:
            yield from walk(child)


def reference_structure_digest(tree, *, include_assignments=True, include_waits=True, include_line_actions=True):
    """Compare authored trees across point and task index compaction."""
    digest = sha256()

    def visit(node, root=False, line=False):
        raw = bytearray(node.raw)
        if root:
            raw[44:76] = bytes(32)  # Placement pose already compares separately.
        if line and not include_waits:
            raw[LINE_WAIT] = bytes(4)
        references = []
        identities = dict(node.reference_ids)
        for offset, kind, target in node.selectors:
            if offset in identities:
                target = identities[offset]
                raw[offset:offset + 2] = b'\0\0'
            references.append((offset, kind, target))
        for offset, _, _ in node.children:
            raw[offset:offset + 12] = bytes(12)
        for offset, _ in node.strings:
            raw[offset:offset + 4] = bytes(4)
        for offset, _ in node.assets:
            raw[offset:offset + 16] = bytes(16)
        digest.update(raw)
        digest.update(repr((node.strings, node.assets, references, node.scenery_identity)).encode())
        for offset, _, children in node.children:
            if not include_assignments and root and offset == 84:
                continue
            if not include_line_actions and line and offset in LIVE_LINE_ACTION_OFFSETS:
                continue
            children = tuple(child for child in children if not child.retired)
            digest.update(struct.pack('<II', offset, len(children)))
            for child in children:
                visit(child, line=root and offset == LINE_BLOCK)

    visit(tree, root=True)
    return digest.digest()


class Bindings:
    def __init__(self, owner, palette):
        self.owner, self.palette = owner, palette
        self.layout = owner.layout
        self.guards, self.tables = [], {}

    def field(self, definition, name):
        return next((offset, size, spec) for key_, offset, size, spec in self.layout.fields(definition) if key_ == name)

    def rows(self, address, definition, block_name):
        offset, _, spec = self.field(definition, block_name)
        info = self.layout.schema['blocks'][spec['definition']]
        child = info['struct']
        size = self.layout.schema['structs'][child]['size']
        rows, guards = self.owner.block(address + offset, size, info['max_count'])
        self.guards.extend(guards)
        return rows, child

    def table(self, kind, parent=None):
        tag = kind, parent
        if tag in self.tables:
            return self.tables[tag]
        schema = self.layout.schema
        root = schema['blocks'][schema['block']]['struct']
        address = self.owner.root
        if kind in ('point set', 'point'):
            data, definition = self.rows(address, root, 'scripting data')
            if len(data) != 1:
                raise PendingEdit('The performance references missing script point sets.')
            addresses, definition = self.rows(data[0], definition, 'point sets')
            if kind == 'point':
                sets = self.table('point set')
                index = self.index(sets, parent, 'point set')
                addresses, definition = self.rows(addresses[index], definition, 'points')
        elif kind == 'task':
            objectives, definition = self.rows(address, root, 'ai objectives')
            index = self.index(self.table('ai objectives'), parent, 'objective')
            addresses, definition = self.rows(objectives[index], definition, 'tasks')
        else:
            addresses, definition = self.rows(address, root, kind)
        offset, size, spec = self.field(definition, 'name')
        data = [(address + offset, self.owner.process.read(address + offset, size)) for address in addresses]
        self.guards.extend(data)
        values = tuple(raw if spec['type'] == 'string_id' else raw.split(b'\0', 1)[0].decode('utf-8')
                       for _, raw in data)
        self.tables[tag] = values
        return values

    def index(self, values, target, label):
        if target is None:
            raise PendingEdit(f'The performance has an unresolved {label} reference.')
        if values and isinstance(values[0], bytes):
            target = struct.pack('<I', self.owner.staging.strings[target])
        if values.count(target) != 1:
            raise PendingEdit(f'The performance’s {label} is missing or ambiguous in Sapien.')
        return values.index(target)

    def resolve(self, kind, target):
        if kind in AI_CATEGORIES:
            if not target:
                raise PendingEdit('The performance has an unresolved actor palette reference.')
            return self.palette.indices[AI_CATEGORIES[kind]][key(tag_path(target))]
        if kind in ('point', 'task'):
            parent, child = target
            return self.index(self.table(kind, parent), child, kind)
        if kind == 'editor folders':
            index, name = target
            values = self.table(kind)
            if not name or index >= len(values) or values[index] != name:
                raise PendingEdit('The performance references an editor folder that changed in Sapien.')
            return index
        return self.index(self.table(kind), target, 'objective' if kind == 'ai objectives' else kind)


def row_strings(owner, row):
    if row.scenery_identity is not None:
        placements = getattr(owner.session, 'sapien_authoring_state', {}).get('placements')
        if placements is not None and (row.explicit_scenery_target or row.scenery_identity in placements.slots):
            point = placements.model.get(row.scenery_identity)
            if point is None or not point.unique_name:
                raise PendingEdit('The scenery action’s named placement is missing in Sapien.')
            return tuple((offset, point.name if offset == 0 else text) for offset, text in row.strings)
    return row.strings


def verify_names(owner, records, deadline):
    names = {text for row in records for _, text in row_strings(owner, row)}
    for row in records:
        for _, kind, value_ in row.selectors:
            if kind in ('ai objectives', 'task'):
                names.update(t for t in (value_ if kind == 'task' else (value_,)) if t)
    owner.staging.intern(sorted(names), deadline)


def scalar_values(owner, row, bindings):
    raw = bytearray(row.raw)
    for offset, string in row_strings(owner, row):
        struct.pack_into('<I', raw, offset, owner.staging.strings[string])
    for offset, kind, target in row.selectors:
        struct.pack_into('<h', raw, offset, bindings.resolve(kind, target))
    return raw


def resolve_row(owner, row, bindings):
    children = tuple((offset, name, tuple(resolve_row(owner, child, bindings) for child in rows))
                     for offset, name, rows in row.children)
    return Row(bytes(scalar_values(owner, row, bindings)), (), children, row.assets, ())


def stage_reference(owner, address, reference, deadline):
    reference = tag_path(reference)
    path = PureWindowsPath(reference)
    group_name = next(group for group, extension in owner.dependencies.groups.items() if extension == path.suffix[1:])
    group = owner.document.api.parse_group_tag(group_name)
    datum = owner.sound_datums[reference]
    scratch = owner.process.sapien_sync_callback + native.SCRATCH + 0x800
    owner.process.write(scratch, str(path.with_suffix('')).encode('ascii') + b'\0')
    owner.staging.operations([(9, address, group, scratch, datum)], deadline)
    actual_group, _, _, actual_datum = struct.unpack('<4I', owner.process.read(address, 16))
    if (actual_group, actual_datum) != (group, datum):
        raise PendingEdit(f'Sapien could not prepare the performance sound reference {reference}.')


def fill_row(owner, address, row, arena, bindings, deadline):
    process, layout = owner.process, owner.layout
    raw = scalar_values(owner, row, bindings)
    defaults = process.read(address, len(raw))
    for offset, _, _ in row.children:
        raw[offset:offset+12] = defaults[offset:offset+12]
    # Every tag reference starts with native defaults. Its datum and name
    # token are allocated by the editor, never copied from serialized bytes.
    for offset, _ in row.assets:
        raw[offset:offset+16] = defaults[offset:offset+16]
    arena.write(address, bytes(raw))
    for offset, reference in row.assets:
        if reference:
            stage_reference(owner, address + offset, reference, deadline)
    for offset, name, children in row.children:
        if not children:
            continue
        schema = layout.schema['blocks'][name]
        stride = layout.schema['structs'][schema['struct']]['size']
        yield address+offset, children, stride, defaults[offset+8:offset+12], schema['max_count']


def fill_rows(owner, pending, arena, bindings, deadline):
    """Batch native allocations by depth, linking only complete payloads."""
    transfers = []
    while pending:
        jobs = [job for address, row in pending for job in fill_row(owner, address, row, arena, bindings, deadline)]
        blocks = arena.allocate_many(((len(rows), stride, definition, limit)
                                      for _, rows, stride, definition, limit in jobs), deadline)
        pending = []
        for (header, rows, stride, _, _), allocation in zip(jobs, blocks):
            pending.extend((allocation.address+i*stride, row) for i, row in enumerate(rows))
            transfers.append((header, allocation))
    for header, allocation in reversed(transfers):
        arena.link(header, allocation)


def fill(owner, address, row, arena, bindings, deadline):
    fill_rows(owner, [(address, row)], arena, bindings, deadline)
