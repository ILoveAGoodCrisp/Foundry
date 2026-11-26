"""Author point-set layouts and references in a guarded native transaction."""
from contextlib import ExitStack
from copy import copy, deepcopy
import struct

from .sapien_objective_tree import Layout, PendingEdit
from . import sapien_ai_tree as tree, sapien_sync_native as native
from .sapien_navigation import floor_sector
from ..tags import scenario_script_points as tags
from .sapien_reference_frames import FramePublication
from .sapien_staging import Arena
from ..tags.backend import read_only_tags
from ..tags.scenario_floor_points import SurfaceLookup
from ..tags.scenario_ai import block
from ..tags.scenario_performance_points import POINTS, SET


class Staging(tree.Staging):
    def operations(self, operations, deadline):
        o = self.owner
        result = []
        for start in range(0, len(operations), 64):
            result.extend(native.exchange(o.session, o.expected, [(o.root+0x460, o.process.read(o.root+0x460, 12))], [],
                                          deadline, operations=operations[start:start+64]))
        return result


def reference_guards(owner, before, after, mapping=None, writes=None):
    # Point literals are (set << 16) | point; 0xffff selects the whole set.
    # Remap surviving literals in the same guarded transaction as the layout swap.
    p = owner.process
    address = p.base+0x4770ce0
    pointer = p.read(address, 8)
    pool = struct.unpack('<Q', pointer)[0]
    header = p.read(pool, 0x58)
    count = struct.unpack_from('<I', header, 0x44)[0]
    data = struct.unpack_from('<Q', header, 0x50)[0]
    if struct.unpack_from('<Q', header, 0x20)[0] != 24 or not header[0x31] or count > 65536 or data < 0x10000:
        raise PendingEdit('Unexpected Sapien script table layout.')
    guards = [(address, pointer), (pool+0x44, header[0x44:0x48]), (pool+0x50, header[0x50:0x58])]
    removing = tags.removes_targets(before, after) if mapping is None else any(k != v for k,v in mapping.items())
    if removing:
        from .sapien_authoring import root_layout
        at, stride = root_layout()['globals']
        globals, more = owner.block(owner.root+at, stride, 65536); guards.extend(more)
        for where in globals:
            kind = p.read(where+32, 2)
            if struct.unpack('<h', kind)[0] == 30:
                raise PendingEdit('Point-reference globals can retain removed targets. Set removal is unavailable while this scenario declares them.')
            guards.append((where+32, kind))
    payload = p.read(data, count*24) if count else b''
    for index in range(count):
        raw = payload[index*24:(index+1)*24]
        salt = struct.unpack_from('<H', raw)[0]
        kind, flags = struct.unpack_from('<HH', raw, 4)
        if salt and kind == 30 and flags & 1:
            if flags & (4 | 16):
                if removing: raise PendingEdit('Point-reference variables can retain removed targets. Update their scripts before removing sets.')
                continue
            value = struct.unpack_from('<I', raw, 16)[0]
            try:
                target = tags.remapped_reference(before, mapping, value) if mapping is not None else value
            except ValueError as exc:
                raise PendingEdit(f'A live script still uses this target: {exc}') from exc
            if mapping is None and not tags.reference_preserved(before, after, value):
                raise PendingEdit('A live script references a point set being removed or replaced. Finish the command or update and compile its scripts separately first.')
            guards.append((data+index*24, raw))
            if target != value and writes is not None:
                writes.append((data+index*24+16, raw[16:20], struct.pack('<I',target)))
    return guards


def performance_references(owner, mapping):
    """Patch point indices in the same exchange that publishes their new layout."""
    if all(key == target for key, target in mapping.items()):
        return [], [], {}
    from .sapien_authoring import root_layout

    layout = owner.layout
    offset, stride = root_layout()['thespian']
    addresses, guards = owner.block(owner.root + offset, stride, 256)
    root_def = 'scenario_performances_block_struct'
    set_offset = next(at for name, at, _, _ in layout.fields(root_def) if name == SET)
    writes, headers = [], {}

    def visit(address, definition, old_set, new_set):
        for name, at, size, spec in layout.fields(definition):
            if spec['type'] == 'block' and name != 'tasks':
                child = layout.child(spec)
                rows, more = owner.block(address + at, layout.schema['structs'][child]['size'],
                                         layout.schema['blocks'][spec['definition']]['max_count'])
                guards.extend(more)
                for row in rows:
                    visit(row, child, old_set, new_set)
            elif name.casefold() in POINTS and spec['type'].endswith('block_index'):
                raw = owner.process.read(address + at, size)
                old = struct.unpack('<h', raw)[0]
                if old < 0:
                    continue
                key = old_set << 16 | old
                target = mapping.get(key, key)
                if target is None or target >> 16 != new_set:
                    raise PendingEdit('A live performance uses a removed point. Reassign it in Halo Mission Editing first.')
                guards.append((address + at, raw))
                if target & 0xffff != old:
                    writes.append((address + at, raw, struct.pack('<h', target & 0xffff)))

    for address in addresses:
        raw = owner.process.read(address + set_offset, 2)
        guards.append((address + set_offset, raw))
        old_set = struct.unpack('<h', raw)[0]
        if old_set < 0:
            continue
        key = old_set << 16 | 0xffff
        target = mapping.get(key, key)
        if target is None:
            raise PendingEdit('A live performance uses a removed point set. Reassign it in Halo Mission Editing first.')
        new_set = target >> 16
        visit(address, root_def, old_set, new_set)
        if old_set != new_set:
            changed = struct.pack('<h', new_set)
            writes.append((address + set_offset, raw, changed))
            headers[address] = (set_offset, raw, changed)
    return guards, writes, headers


def apply(o, edit, baseline, deadline):
    from .sapien_script_points import frame_slot
    if not hasattr(o, 'layout'):
        o.layout = Layout()
        o.staging = object.__new__(Staging)
        o.staging.owner, o.staging.strings = o, {'': 0}
    doc = copy(o.document)
    doc._tag = doc.api.TagFile.read_from_bytes(o.documents[baseline.revision, baseline.frames])
    try:
        desired = tags.stage(doc, edit, remap_performances=False).catalog
        frame_plan = FramePublication(o, desired.frames, may_add=set(desired.frames[len(baseline.frames):]),
                                      known=o.frame_table)
    except (OSError, ValueError) as exc: raise PendingEdit(str(exc)) from exc
    frame_slots = frame_plan.slots
    guards = list(o.guards)
    groups, more = o.block(o.root+0x460, 132, 1); guards.extend(more)
    header = groups[0] if groups else o.root+0x460
    addresses, more = o.block(groups[0], 56, 200) if groups else ([], [])
    guards.extend(more)
    current = [tree.read(o, address, 'cs_point_set_block', guards) for address in addresses]
    if len(current) != len(o.current_catalog.sets):
        raise native.DataChanged('Sapien point sets changed outside Blender. Reopen Live View.')
    for key, raw in o.raw.items():
        actual = o.process.read(o.addresses[key], 64)
        if (actual[:32], actual[36:52], actual[56:64]) != (raw[:32], raw[36:52], raw[56:64]):
            raise native.DataChanged('A script point changed in Sapien. Reopen Live View from Blender.')
    reference_writes = []
    mapping = tags.remapping(o.current_catalog, desired)
    guards.extend(reference_guards(o, o.current_catalog.sets, desired.sets, mapping, reference_writes))
    extra_guards, point_writes, performance_headers = performance_references(o, mapping)
    guards.extend(extra_guards)
    reference_writes.extend(point_writes)
    writer = getattr(o.session, 'sapien_authoring_state', {}).get('performances')
    if writer is not None and performance_headers:
        writer.check_rows()
    prepared = {}
    with read_only_tags(), ExitStack() as stack:
        lookup = SurfaceLookup(doc, stack)
        for key, point in desired.points.items():
            origin = tags.source_key(o.current_catalog, desired, key)
            previous = o.current_catalog.points.get(origin)
            same = previous is not None
            if same and (previous.pose.position, previous.pose.bsp, previous.reference) == (point.pose.position, point.pose.bsp, point.reference):
                binding = struct.unpack_from('<hh', o.process.read(o.addresses[origin], 64), 52)
            elif point.restriction:
                raise PendingEdit(point.restriction)
            elif point.reference >= 0:
                binding = (-1, -1)
            else:
                binding = (-1, -1)
                hit = floor_sector(o.session, (*point.pose.position[:2], point.pose.position[2]+.2), .55, deadline, o.expected)
                if lookup.check(hit, point.pose.bsp) and hit.bsp == point.pose.bsp: binding = (hit.bsp, hit.sector)
            prepared[key] = (point.pose, binding)
    nodes = []
    for si, row in enumerate(tags.rows(doc)):
        model = desired.sets[si]
        sid = tags.identities(desired)[si][0]
        old_si = next((i for i,(uid,_) in enumerate(tags.identities(o.current_catalog)) if uid == sid), -1)
        old = o.current_catalog.sets[old_si] if old_si >= 0 else None
        if old == model:
            node = deepcopy(current[old_si])
        else:
            node = tree.from_tag(o.layout, row, 'cs_point_set_block')
        struct.pack_into('<h', node.raw, 46, frame_slot(model.frame, frame_slots))
        points = []
        for pi, point_row in enumerate(block(row, 'points')):
            key = f'{si}:{pi}'
            p = desired.points[key]
            origin = tags.source_key(o.current_catalog, desired, key)
            prior = o.current_catalog.points.get(origin)
            same = prior and prior.name == p.name
            oi, op = map(int, origin.split(':')) if origin else (-1,-1)
            point = deepcopy(current[oi].children[('points',)][op]) if same else tree.from_tag(o.layout, point_row, 'cs_point_block_struct')
            if not p.restriction:
                struct.pack_into('<3fhhhh2f', point.raw, 36, *p.pose.position, frame_slot(p.reference, frame_slots),
                                 p.pose.bsp, *prepared[key][1], *p.pose.facing)
            points.append(point)
        node.children[('points',)] = points
        nodes.append(node)
    if not groups:
        if not nodes:
            o.accepted = edit; o.current_catalog = desired
            return ''
        group = tree.from_tag(o.layout, block(doc.tag.root(), tags.DATA)[0], 'cs_script_data_block')
        group.children[('point sets',)] = nodes
        nodes = [group]
    guards = list(dict(guards).items())
    if len(guards)+len(reference_writes)+2 > native.MAX_ROWS: raise PendingEdit('Script points exceed the live transaction limit.')
    old_header = o.process.read(header, 12)
    stride, limit = (56, 200) if groups else (132, 1)
    arena = Arena(o, capacity=1)
    try:
        staged = arena.allocate(len(nodes), stride, old_header[8:], deadline, limit=limit)
        o.staging.fill([(staged.slot, nodes)], deadline)
        writes = [(header, old_header, staged.header), *reference_writes]
        with frame_plan.stage(deadline):
            if frame_plan.write:
                writes.append(frame_plan.write)
            native.exchange(o.session, o.expected, [*guards, *arena.guards, *frame_plan.guards], writes, deadline,
                            frame_append=frame_plan.append)
            frame_plan.published = True
            arena.published(staged, old_header)
    finally:
        arena.close(deadline)
    try:
        o.check()
        if writer is not None:
            for index, address in enumerate(writer.addresses):
                if address in performance_headers:
                    at, old, new = performance_headers[address]
                    row = writer.raw[index]
                    writer.raw[index] = row[:at] + new + row[at+len(old):]
        o.capture(desired)
    except Exception:
        o.process.sapien_sync_uncertain = True
        raise
    o.current_catalog, o.prepared, o.accepted = desired, prepared, edit
    return 'Script point sets updated in Sapien. Surviving script references are preserved.'
