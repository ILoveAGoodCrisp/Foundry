"""Publish Reach outline hints without regenerating pathfinding."""
from contextlib import ExitStack
from dataclasses import dataclass
import struct

from . import sapien_ai_tree as tree, sapien_sync_native as native
from .sapien_authoring import Memory, root_layout
from .sapien_edit_status import PendingEdit
from .sapien_objective_tree import Layout
from .sapien_reference_frames import FramePublication, read_table
from .sapien_staging import Arena
from ..tags import scenario_well_hints as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument


GROUP = 'user_hint_block'
FAMILIES = {
    'WELL': ('well hints',),
    'GIANT': ('giant hints', 'giant sector hints'),
    'FLOOD': ('flood hints', 'flood sector hints'),
    tags.COOKIE: (tags.COOKIE_ROWS,),
}
LABELS = {'WELL': 'wells', 'GIANT': 'giant sectors', 'FLOOD': 'Flood sectors', tags.COOKIE: 'cookie cutters'}
POINTS = ('points',)
WELL_TYPES = tags.options(tags.POINT_TYPES)
POINT_DATA = struct.Struct('<3fhh2f')
EXTENTS = struct.Struct('<2f')
FRAME_OFFSET = 12


@dataclass(frozen=True)
class Block:
    name: str
    offset: int
    definition: str
    stride: int
    limit: int


@dataclass
class Capture:
    block: Block
    header: int
    old: bytes
    missing: tuple
    nodes: list


def authored(rows, table, bsp_count):
    """Normalize authored values without retaining frame slots or opaque native fields."""
    result = {kind: [] for kind in FAMILIES}
    for shape in rows:
        kind = shape['kind']
        settings = b''
        if kind == 'WELL':
            settings = struct.pack('<I', int(shape['bidirectional']))
        elif kind == tags.COOKIE:
            settings = EXTENTS.pack(*tags.cookie_extents(shape))
        if len(shape['points']) > (1000 if kind == 'WELL' else 32):
            raise ValueError('Too many points for this outline hint.')
        points = []
        for point in shape['points']:
            tags.validate_point(point, bsp_count)
            raw = POINT_DATA.pack(*point['position'], -1, point['bsp'], *point['normal'])
            if kind == 'WELL':
                raw = struct.pack('<h2x', WELL_TYPES.index(point['type'])) + raw
            points.append((raw, tags.point_frame(point, table)))
        result[kind].append((settings, tuple(points)))
    for kind, values in result.items():
        if len(values) > (tags.COOKIE_LIMIT if kind == tags.COOKIE else 1000):
            raise ValueError('Too many outline hints of this type.')
    return {kind: tuple(values) for kind, values in result.items()}


def snapshot_values(kind, nodes, table):
    result = []
    for node in nodes:
        settings = b''
        frame_offset = FRAME_OFFSET
        if kind == 'WELL':
            settings = struct.pack('<I', struct.unpack_from('<I', node.raw)[0] & 1)
            frame_offset += 4
        elif kind == tags.COOKIE:
            settings = bytes(node.raw[12:])
        points = []
        for point in node.children[POINTS]:
            raw = bytearray(point.raw)
            slot, = struct.unpack_from('<h', raw, frame_offset)
            if slot != -1 and (not 0 <= slot < len(table) or table[slot] is None):
                raise PendingEdit('A Sapien outline point has an unknown reference frame.')
            struct.pack_into('<h', raw, frame_offset, -1)
            if kind == 'WELL':
                raw[2:4] = bytes(2)
            points.append((bytes(raw), None if slot == -1 else table[slot]))
        result.append((settings, tuple(points)))
    return tuple(result)


def identities(rows):
    groups = {kind: [] for kind in FAMILIES}
    keys = set()
    for row in rows:
        point_ids = tuple(point['id'] for point in row['points'])
        if row['id'] in keys or len(set(point_ids)) != len(point_ids):
            raise ValueError('The outline draft contains duplicate hint or point identities. Reload the hints.')
        keys.add(row['id'])
        groups[row['kind']].append((row['id'], point_ids))
    return {kind: tuple(values) for kind, values in groups.items()}


def replacement(kind, block, point_block, values, slots, previous, before_ids, after_ids):
    prior = {key: (node, dict(zip(point_ids, node.children[POINTS], strict=True)))
             for (key, point_ids), node in zip(before_ids, previous, strict=True)}
    nodes = []
    for (settings, points), (key, point_ids) in zip(values, after_ids, strict=True):
        old_shape, old_points = prior.get(key, (None, {}))
        raw = bytearray(old_shape.raw) if old_shape else bytearray(block.stride)
        if kind == 'WELL':
            flags, = struct.unpack_from('<I', raw)
            struct.pack_into('<I', raw, 0, (flags & ~1) | struct.unpack('<I', settings)[0])
        elif kind == tags.COOKIE:
            raw[12:] = settings
        children = []
        for (point_raw, frame), pid in zip(points, point_ids, strict=True):
            payload = bytearray(point_raw)
            frame_offset = FRAME_OFFSET
            if kind == 'WELL':
                frame_offset += 4
                if old_point := old_points.get(pid):
                    payload[2:4] = old_point.raw[2:4]
            if frame is not None:
                struct.pack_into('<h', payload, frame_offset, slots[frame])
            children.append(tree.Node(point_block.definition, payload))
        nodes.append(tree.Node(block.definition, raw, {POINTS: children}))
    return nodes


class OutlineHints(Memory):
    def __init__(self, session, objectives):
        super().__init__(session)
        self.objectives = objectives
        self.layout = Layout()
        self.document = objectives.document
        self.staging = object.__new__(tree.Staging)
        self.staging.owner, self.staging.strings = self, {'': 0}
        offset, stride = root_layout()[tags.HINTS]
        self.group = Block(tags.HINTS, offset, GROUP, stride, 1)
        self.paths = {kind: self.path(names) for kind, names in FAMILIES.items()}
        self.points = {kind: self.block_field(path[-1].definition, 'points') for kind, path in self.paths.items()}
        self.verify_layout()
        self.bsp_count = len(self.document.block(self.document.tag.root(), 'structure bsps'))
        self.root_seen = bool(len(self.document.block(self.document.tag.root(), tags.HINTS)))
        self.loaded_frames = tags.frames.catalog(self.document)
        rows = tags.catalog(self.document)
        self.current = authored(rows, self.loaded_frames, self.bsp_count)
        self.ids = identities(rows)
        self.baselines = {kind: {value} for kind, value in self.current.items()}
        self.bound = set()
        self.accepted = None

    def block_field(self, definition, wanted):
        for name, offset, _, spec in self.layout.fields(definition):
            if name == wanted and spec['type'] == 'block':
                block = self.layout.schema['blocks'][spec['definition']]
                child = block['struct']
                return Block(name, offset, child, self.layout.schema['structs'][child]['size'], block['max_count'])
        raise PendingEdit(f'The Reach {wanted} block could not be verified.')

    def path(self, names):
        path = [self.group]
        for name in names:
            path.append(self.block_field(path[-1].definition, name))
        return tuple(path)

    def verify_layout(self):
        def fields(block):
            return [(name, at, size) for name, at, size, spec in self.layout.fields(block.definition)
                    if size and spec['type'] != 'pad']

        base = [('point', 0, 12), ('reference frame', 12, 2), ('structure bsp', 14, 2), ('normal', 16, 8)]
        for kind, path in self.paths.items():
            shape = [('points', 0, 12)]
            point = base
            if kind == 'WELL':
                shape = [('flags', 0, 4), ('points', 4, 12)]
                point = [('type', 0, 2), *((name, at + 4, size) for name, at, size in base)]
            elif kind == tags.COOKIE:
                shape += [('z height', 12, 4), ('z sink', 16, 4)]
            if fields(path[-1]) != shape or fields(self.points[kind]) != point:
                raise PendingEdit('The Reach outline hint layout could not be verified.')

    def snapshot(self, kinds):
        self.check()
        table, _, guards = read_table(self)
        captures, observed = {}, {}
        for kind in kinds:
            address = self.root
            path = self.paths[kind]
            for index, block in enumerate(path):
                header = address + block.offset
                rows, checks = self.block(header, block.stride, block.limit)
                guards.extend(checks)
                remaining = path[index + 1:]
                if not remaining or not rows:
                    nodes = [tree.read(self, row, block.definition, guards) for row in rows]
                    captures[kind] = Capture(block, header, checks[0][1], remaining, nodes)
                    observed[kind] = snapshot_values(kind, nodes, table)
                    break
                address = rows[0]
        return captures, observed, guards

    def check_baseline(self, baseline, kinds):
        unknown = {kind for kind in kinds if baseline[kind] not in self.baselines[kind]}
        if not unknown:
            return
        with read_only_tags():
            doc = ScenarioDocument(self.document.system_path, tags_root=self.document.tags_root, game='reach', must_exist=True)
        saved = authored(tags.catalog(doc), tags.frames.catalog(doc), self.bsp_count)
        if any(saved[kind] != baseline[kind] for kind in unknown):
            raise PendingEdit('The Blender outline draft differs from the saved scenario. Reload the hints.')
        self.document = doc
        for kind in unknown:
            self.baselines[kind].add(baseline[kind])

    def apply(self, edit, deadline):
        self.check()
        native.require_ready(self.process)
        before, after, table, enabled = edit
        baseline = authored(before, table, self.bsp_count)
        desired = authored(after, table, self.bsp_count)
        self.check_baseline(baseline, enabled)
        old_ids, new_ids = identities(before), identities(after)
        prior_ids = {kind: old_ids[kind] if kind not in self.bound and baseline[kind] == self.current[kind] else self.ids[kind]
                     for kind in enabled}
        changed = tuple(kind for kind in enabled
                        if (desired[kind], new_ids[kind]) != (self.current[kind], prior_ids[kind]))
        if changed:
            captures, observed, guards = self.snapshot(changed)
            self.check_parents(captures)
            for kind in changed:
                if observed[kind] != self.current[kind]:
                    raise PendingEdit(f'{LABELS[kind].capitalize()} changed in Sapien. Reload Live View before publishing Blender edits.')
            definitions = tuple(dict.fromkeys(frame for kind in changed for _, points in desired[kind]
                                               for _, frame in points if frame is not None))
            # A frame can receive its disk slot before the worker sees it.
            may_add = set(definitions).difference(self.loaded_frames)
            publication = FramePublication(self, definitions, may_add=may_add) if definitions else None
            slots = dict(zip(definitions, publication.slots, strict=True)) if publication else {}
            updates = {kind: replacement(kind, self.paths[kind][-1], self.points[kind], desired[kind], slots,
                                         captures[kind].nodes, prior_ids[kind], new_ids[kind]) for kind in changed}
            self.publish(captures, updates, guards, publication, deadline)
            self.root_seen = True
        for kind in enabled:
            self.current[kind], self.ids[kind] = desired[kind], new_ids[kind]
        self.bound.update(enabled)
        self.accepted = edit
        return 'Outline hints synced. Rebuild AI Navigation to apply route changes.' if changed else ''

    def check_parents(self, captures):
        state = self.session.sapien_authoring_state
        jumps = state.get('jumps')
        air = state.get('air_hints')
        if any(cap.missing and cap.block == self.group for cap in captures.values()):
            if self.root_seen or any(getattr(writer, 'group', None) for writer in (jumps, air)):
                raise PendingEdit('The AI user hint group changed in Sapien. Reload Live View.')
        giant = captures.get('GIANT')
        if giant and giant.missing and jumps and jumps.rails:
            raise PendingEdit('The giant rail group changed in Sapien. Reload Live View.')

    def empty_parent(self, block):
        children = {path: [] for path, _, _, spec in tree.fields(self.layout, block.definition) if spec['type'] == 'block'}
        return tree.Node(block.definition, bytearray(block.stride), children)

    def detached(self, jobs, capture, updates):
        if not capture.missing:
            jobs[capture.header] = capture, updates
            return
        if capture.header not in jobs:
            jobs[capture.header] = capture, [self.empty_parent(capture.block)]
        parent = jobs[capture.header][1][0]
        for block in capture.missing[:-1]:
            children = parent.children[(block.name,)]
            if not children:
                children.append(self.empty_parent(block))
            parent = children[0]
        parent.children[(capture.missing[-1].name,)] = updates

    def inline(self, kind, capture, updates):
        if capture.missing or [len(node.children[POINTS]) for node in capture.nodes] != [len(node.children[POINTS]) for node in updates]:
            return None
        writes = []
        for previous, updated in zip(capture.nodes, updates, strict=True):
            # Tag-block headers belong to their current slots, even on reordering.
            offset, end = (0, 4) if kind == 'WELL' else (12, capture.block.stride)
            old, new = bytes(previous.raw[offset:end]), bytes(updated.raw[offset:end])
            if old != new:
                writes.append((previous.address + offset, old, new))
            for point, target in zip(previous.children[POINTS], updated.children[POINTS], strict=True):
                if point.raw != target.raw:
                    writes.append((point.address, bytes(point.raw), bytes(target.raw)))
        return writes

    def publish(self, captures, updates, guards, publication, deadline):
        with ExitStack() as stack:
            if publication:
                stack.enter_context(publication.stage(deadline))
                guards.extend(publication.guards)
            guards = native.pack_guards(guards)
            frame_write = publication.write if publication else None
            inline_limit = native.MAX_ROWS - len(guards) - bool(frame_write) - 3 * len(captures)
            writes, jobs = [], {}
            for kind, nodes in updates.items():
                capture = captures[kind]
                inline = self.inline(kind, capture, nodes)
                if inline is None or len(writes) + len(inline) > inline_limit:
                    self.detached(jobs, capture, nodes)
                else:
                    writes.extend(inline)
            if jobs:
                arena = Arena(self, capacity=len(jobs))
                stack.callback(arena.close, deadline)
                staged = arena.allocate_many(((len(rows), cap.block.stride, cap.old[8:], cap.block.limit)
                                               for cap, rows in jobs.values()), deadline)
                self.staging.fill([(item.slot, rows) for item, (_, rows) in zip(staged, jobs.values(), strict=True)], deadline)
                guards.extend(arena.guards)
                writes.extend((cap.header, cap.old, item.header) for item, (cap, _) in zip(staged, jobs.values(), strict=True))
            if frame_write:
                writes.append(frame_write)
            native.exchange(self.session, self.expected, guards, writes, deadline,
                            frame_append=publication.append if publication else None)
            if publication:
                publication.published = True
            if jobs:
                for item, (cap, _) in zip(staged, jobs.values(), strict=True):
                    arena.published(item, cap.old)
        self.rebind(captures)

    def rebind(self, captures):
        try:
            created_root = any(cap.missing and cap.block == self.group for cap in captures.values())
            giant = captures.get('GIANT')
            state = self.session.sapien_authoring_state
            if jumps := state.get('jumps'):
                if created_root:
                    jumps.capture()
                elif giant and giant.missing:
                    jumps.capture_rails()
            if created_root and (air := state.get('air_hints')):
                if not air.group:
                    air.guards = []
                air.capture()
        except Exception:
            self.process.sapien_sync_uncertain = True
            raise
