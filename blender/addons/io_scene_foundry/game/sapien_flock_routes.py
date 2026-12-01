"""Preserve Reach boid targets when Blender changes destination membership."""
import struct

from .sapien_flocks import RESPECT_KILL_VOLUMES, ambient_kill_policy_changed, inspect
from .sapien_objective_tree import PendingEdit


def kill_policy_write(process, address, respect, guards, writes):
    # Reach's ambient spawn path sets this exemption when the scenario's
    # Respect Kill Volumes flag is clear. Keep all other creature flags.
    where = address + 0x1b8
    raw = process.read(where, 8)
    old, kind = struct.unpack('<H2xI', raw)
    if kind != 1:
        raise PendingEdit('A flock creature changed during the edit. Retry Flock Changes.')
    guards.extend(((where, raw[:2]), (where+4, raw[4:])))
    new = old & ~0x1000 if respect else old | 0x1000
    if old != new:
        writes.append((where, raw[:2], struct.pack('<H', new)))


def route_settings(point):
    return point.uid, point.kind, point.volume, point.penetration


def changed(before, after):
    return tuple(map(route_settings, before)) != tuple(map(route_settings, after))


def sources_shifted(before, after):
    return tuple(p.uid for p in before) != tuple(p.uid for p in after[:len(before)])


def destination_lanes(p, active, before, after, guards, writes):
    old_indices = {point.uid: i for i, point in enumerate(before)}
    lane_base = active.address + 0xc
    lane_count = max(len(before), len(after))
    old_lanes = [p.read(lane_base+16*i, 16) for i in range(lane_count)]
    new_lanes = []
    for point in after:
        index = old_indices.get(point.uid)
        if index is None:
            new_lanes.append(struct.pack('<I3f', 0, *point.position))
        else:
            lane = old_lanes[index]
            new_lanes.append(lane if before[index].position == point.position else lane[:4]+struct.pack('<3f', *point.position))
    enabled = [i for i, lane in enumerate(new_lanes) if not lane[0] & 1]
    new_lanes.extend(bytes(16) for _ in range(lane_count-len(new_lanes)))
    for i, (old, new) in enumerate(zip(old_lanes, new_lanes)):
        where = lane_base+16*i
        guards.append((where, old))
        if old != new:
            writes.append((where, old, new))
    return enabled


def source_masks(p, active, before, after, moved, guards, writes):
    next_index = {point.uid: i for i, point in enumerate(after)}
    remap = tuple(next_index.get(point.uid, -1) for point in before)
    # Reach uses adjacent bitsets for eligible sources and sources already
    # used in the one-creature-per-source cycle. Both follow marker identity.
    where = active.address+0xba
    raw = p.read(where, 4)
    eligible, used = struct.unpack('<2H', raw)
    rebuilt = [sum(1 << index for i, index in enumerate(remap) if index >= 0 and mask & (1 << i))
               for mask in (eligible, used)]
    rebuilt[0] |= sum(1 << i for i in moved)
    updated = struct.pack('<2H', *rebuilt)
    guards.append((where, raw))
    if updated != raw:
        writes.append((where, raw, updated))
    return remap


def plan(writer, name_id, active, original, desired, moved, deadline):
    p = writer.process
    observed = inspect(writer, name_id, deadline, include_routes=True)
    if (observed.handle, observed.address, observed.truncated) != (active.handle, active.address, False):
        raise PendingEdit('Sapien’s active boid list changed or exceeded the live edit limit. Try the edit again.')
    guards, writes, assignments = [], [], []
    source_remap = None
    if sources_shifted(original.sources, desired.sources):
        source_remap = source_masks(p, active, original.sources, desired.sources, moved, guards, writes)
    before, after = original.destinations, desired.destinations
    reroute = changed(before, after)
    kill_policy = ambient_kill_policy_changed(original, desired)
    respect = RESPECT_KILL_VOLUMES in desired.flags
    if kill_policy and (observed.flags & 1 or len(observed.creatures) != len(observed.bodies)):
        raise PendingEdit('Sapien no longer has the expected ambient flock. Retry Flock Changes.')
    if reroute:
        enabled = destination_lanes(p, active, before, after, guards, writes)
        new_indices = {point.uid: i for i, point in enumerate(after)}

    # Guard the links as well as their targets. The update thread must still
    # see the complete same chain before any destination index can change.
    chain = (*[handle for handle, _ in observed.bodies], 0xffffffff)
    guards.append((active.address+0xac, struct.pack('<I', chain[0])))
    for index, ((handle, body), successor) in enumerate(zip(observed.bodies, chain[1:])):
        raw = p.read(body, 16)
        owner, = struct.unpack_from('<I', raw)
        following, = struct.unpack_from('<I', raw, 8)
        if owner != active.handle or following != successor:
            raise PendingEdit('Sapien’s boid targets changed while the edit was prepared. Try the edit again.')
        guards.extend(((body, raw[:4]), (body+8, raw[8:12])))
        if observed.flags & 1:
            guards.append((body-12, struct.pack('<H', handle >> 16)))
        if kill_policy:
            if struct.unpack_from('<I', raw, 4)[0] != handle:
                raise PendingEdit('A flock creature changed during the edit. Retry Flock Changes.')
            guards.append((body+4, raw[4:8]))
            kill_policy_write(p, observed.creatures[index], respect, guards, writes)
        if source_remap is not None:
            source, = struct.unpack_from('<b', raw, 14)
            if not -1 <= source < len(source_remap):
                raise PendingEdit('Sapien returned an unknown source for a running boid. Try the edit again.')
            if source >= 0 and source_remap[source] != source:
                writes.append((body+14, raw[14:15], struct.pack('<b', source_remap[source])))
            else:
                guards.append((body+14, raw[14:15]))
        if not reroute:
            continue
        target, = struct.unpack_from('<b', raw, 15)
        if not -1 <= target < len(before):
            raise PendingEdit('Sapien returned an unknown destination for a running boid. Try the edit again.')
        guards.append((body+15, raw[15:16]))
        replacement = new_indices.get(before[target].uid) if target >= 0 else None
        if replacement is not None and route_settings(before[target]) == route_settings(after[replacement]):
            if replacement != target:
                writes.append((body+15, raw[15:16], struct.pack('<b', replacement)))
        elif replacement is not None:
            assignments.append((body, active.handle, replacement))
        elif enabled:
            assignments.append((body, active.handle, enabled[(handle & 0xffff) % len(enabled)]))
        elif target != -1:
            assignments.append((body, active.handle, -1))
    return guards, writes, assignments
