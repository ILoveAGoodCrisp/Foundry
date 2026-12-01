"""Engine-thread collision, exact XYZ points and object poses for verified TagTest.

Uses the Foundry-owned connection, never remote threads or camera movement.
The single-use mailbox is only accessed by the session worker; an uncertain
completion retires it until relaunch so a late command cannot see new inputs.
"""
from dataclasses import dataclass
import math
import struct
import time

from . import mantini_native
from .mantini_spatial import xyz

CODE = 0x3000
CODE_SIZE = 0x2000
MAILBOX = CODE + CODE_SIZE
PREFIX = 'FMP1'
SIZE = 0x400
HIT, MISS, CREATED, MAP_CHANGED, NO_SET, FULL = range(1, 7)
OBJECT, APPLIED, NO_OBJECT, ATTACHED = range(7, 11)
POSE_FAILED = 11
NO_MARKER, WRONG_PARENT = 12, 13
AMBIGUOUS_OBJECT = 14


@dataclass(frozen=True)
class PointCommand:
    point_set: str
    name: str
    position: tuple
    yaw: float
    pitch: float

    def validate(self):
        for name in (self.point_set, self.name):
            if not isinstance(name, str) or not name or len(name) > 31 or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_' for c in name):
                raise ValueError('Invalid private Mantini point name')
        if not self.point_set.startswith('fm_'): raise ValueError('XYZ creation is restricted to Foundry preview point sets')
        xyz(self.position)
        if any(not math.isfinite(v) or abs(v) > 100000 for v in (self.yaw, self.pitch)): raise ValueError('Invalid point facing')


@dataclass(frozen=True)
class CollisionHit:
    position: tuple
    kind: int
    object_handle: int | None


@dataclass(frozen=True)
class FloorSector:
    position: tuple
    reference_frame: int
    bsp: int
    sector: int
    kind: int
    surface: int
    instance: int
    normal: tuple
    cluster: int


def collision_hit(result):
    """Verified Reach x64 collision_result: kind +0, object datum +0x40.

    The engine's assertions at RVA 0x41c599 require a null object datum for
    every result type except 4. Keep the salt; a slot index is not identity.
    """
    kind = struct.unpack_from('<I', result, 0xa0)[0]
    handle = struct.unpack_from('<I', result, 0xe0)[0]
    if kind not in range(1, 5): raise ValueError('Invalid engine collision result')
    return CollisionHit(xyz(struct.unpack_from('<3f', result, 0x80)), kind,
                        handle if kind == 4 and handle != 0xffffffff else None)


def require(session):
    process = session.process
    if not getattr(process, 'mantini_spatial_mailbox', None) or not mantini_native.supported(process.image):
        raise ValueError('Engine picking and XYZ points need the supported Reach TagTest launched with this version of Foundry; relaunch the tool')
    if getattr(process, '_mantini_spatial_uncertain', False):
        raise ValueError('An earlier 3D request did not finish reliably; relaunch TagTest before using engine picking or XYZ points')
    return process


def map_snapshot(session, scenario=''):
    from .mantini_live import loaded_map
    from .mantini_spatial import scenario_key
    require(session)
    found = loaded_map(session)
    if not found.name: raise ValueError('Load a scenario in TagTest before using engine coordinates')
    if scenario and found.name != scenario_key(scenario): raise ValueError('The loaded game map does not match this screenshot or point profile')
    return found


def _request(session, client, deadline, operation, position, vector, *, point=None, expected=None, index=-1, handle=0xffffffff, up=(0, 0, 1), marker='', parent=0xffffffff, ai=0xffffffff, actor_state=None, details=False, pick_objects=False, identifier=None, include_scale=False):
    process = require(session)
    before = map_snapshot(session)
    if expected is not None and before != expected: raise ValueError('The game map changed; reopen the picker')
    token = getattr(process, '_mantini_spatial_token', 0) + 1
    if token >= 0x7fffffff: raise ValueError('3D request IDs exhausted; relaunch TagTest')
    process._mantini_spatial_token = token
    data = bytearray(SIZE)
    struct.pack_into('<IIII', data, 0, token, 0, 0, operation)
    struct.pack_into('<I4xQ', data, 0x10, before.datum, before.address)
    struct.pack_into('<6f', data, 0x20, *xyz(position), *vector)
    if pick_objects:
        if operation != 1 or getattr(process, 'mantini_pose_version', 0) < 10:
            raise ValueError('Relaunch Reach TagTest through Foundry to enable live object picking')
        struct.pack_into('<I', data, 0x3c, 1)
    struct.pack_into('<iI', data, 0x180, index, handle)
    struct.pack_into('<3f', data, 0x1b4, *up)
    struct.pack_into('<I', data, 0x1c0, parent)
    struct.pack_into('<I', data, 0x1d0, ai)
    if identifier is not None:
        if operation != 22:
            raise ValueError('An object identifier requires a UID lookup request')
        data[0x2d0:0x2d8] = identifier.pack()
    if actor_state is not None:
        from .mantini_actor_state import PAYLOAD, PAYLOAD_SIZE
        if operation not in (14, 16, 17, 18, 19) or len(actor_state) > PAYLOAD_SIZE: raise ValueError('Invalid actor-state request')
        data[PAYLOAD:PAYLOAD+len(actor_state)] = actor_state
    if marker:
        from ..game.reach_model import quote
        quote(marker)
        if len(marker.encode('ascii')) > 255: raise ValueError('Marker name is too long')
        data[0x200:0x200+len(marker)] = marker.encode('ascii')
    if point is not None:
        point.validate()
        struct.pack_into('<2f', data, 0x38, point.yaw, point.pitch)
        data[0x40:0x40+len(point.point_set)] = point.point_set.encode('ascii')
        data[0x60:0x60+len(point.name)] = point.name.encode('ascii')
        struct.pack_into('<3f', data, 0x140, position[0], position[1], position[2]+.1)
    if operation == 25:
        struct.pack_into('<3f', data, 0x140, *xyz(position))
        struct.pack_into('<hhi', data, 0x16c, -1, -1, -1)
    # The collision result contains an inline, initially empty scratch buffer.
    struct.pack_into('<h', data, 0xc8, -1)
    remaining = deadline-time.monotonic()
    if remaining <= 0: raise TimeoutError('3D request expired before it was sent')
    process.write(process.mantini_spatial_mailbox, bytes(data))
    command = PREFIX + ''.join(chr(65+((token >> shift) & 15)) for shift in range(28, -1, -4)) + ':'
    try:
        reply = client.request(command, remaining)
        result = process.read(process.mantini_spatial_mailbox, SIZE)
        if reply.type_id != 8 or reply.value != token or struct.unpack_from('<I', result, 4)[0] != token:
            raise RuntimeError('The engine did not acknowledge this 3D request')
    except Exception:
        process._mantini_spatial_uncertain = True
        raise
    if map_snapshot(session) != before: raise ValueError('The game map changed during 3D placement; reopen the picker')
    status = struct.unpack_from('<I', result, 8)[0]
    if status == MAP_CHANGED: raise ValueError('The game map changed before 3D placement; reopen the picker')
    if status == NO_SET: raise ValueError('The private point set is absent; create the preview again')
    if status == FULL: raise ValueError('The game cannot allocate another Mantini point; reload the map')
    if status == NO_OBJECT: raise ValueError('The reference or preview object no longer exists')
    if status == ATTACHED: raise ValueError('Use an unseated, unattached reference object or its parent vehicle')
    if status == POSE_FAILED: raise ValueError('The engine could not apply this object orientation')
    if status == NO_MARKER: raise ValueError(f'Object marker is absent: {marker or "root"}')
    if status == WRONG_PARENT: raise ValueError('Preview attachment changed; release following and place it again')
    if status == AMBIGUOUS_OBJECT: raise ValueError('More than one live object has this scenario identifier; sync was not applied')
    if operation == 23:
        if status != APPLIED: raise RuntimeError('Object batch request failed')
        return None
    if operation == 24:
        if status != OBJECT: raise RuntimeError('Runtime object snapshot failed')
        return None
    if operation == 25:
        if status not in (HIT, MISS):
            raise RuntimeError('Floor sector query failed')
        hit = _floor_hit(result) if status == HIT else None
        if details:
            kind = struct.unpack_from('<I', result, 0xa0)[0]
            contact = xyz(struct.unpack_from('<3f', result, 0xa8)) if kind in range(1, 5) else None
            if hit is not None and contact is None:
                raise ValueError('TagTest returned a floor sector without its world collision.')
            return contact, hit
        return hit
    if operation == 22:
        if status != OBJECT: raise RuntimeError('Scenario UID lookup failed')
        handle = struct.unpack_from('<I', result, 0x184)[0]
        return None if handle == 0xffffffff else (handle, struct.unpack_from('<I', result, 0x1cc)[0])
    if operation in (13, 14, 15, 16, 17, 18, 19):
        if status == MISS: return None
        if status != OBJECT: raise RuntimeError('Actor-state request failed')
        from .mantini_actor_state import Inventory, Animation, PAYLOAD
        if operation == 13: return Inventory.decode(result[PAYLOAD:])
        if operation == 15: return Animation.decode(result[PAYLOAD:])
        if operation in (14, 19): return struct.unpack_from('<I', result, 0x2a4)[0]
        return True
    if operation in (10, 11, 12):
        if status == MISS: return {} if operation == 10 else False
        if status != OBJECT: raise RuntimeError('Performance recovery request failed')
        if operation != 10: return True
        count = struct.unpack_from('<h', result, 0x21a)[0]
        if not 0 <= count <= 16: raise RuntimeError('Invalid performance cast size')
        return {struct.unpack_from('<I', result, 0x300+i*4)[0]: struct.unpack_from('<h', result, 0x220+i*12)[0]
                for i in range(count) if struct.unpack_from('<I', result, 0x300+i*4)[0] != 0xffffffff}
    if operation in (2, 3):
        if status != CREATED: raise RuntimeError('XYZ point creation failed')
        return struct.unpack_from('<i', result, 0x180)[0]
    if operation in (4, 5, 6, 7, 8, 9, 20, 21):
        if status != (APPLIED if operation in (5, 7, 20, 21) else OBJECT): raise RuntimeError('Object pose request failed')
        if operation in (5, 7, 20, 21): return None
        if operation == 8: return struct.unpack_from('<I', result, 0x1c4)[0]
        if operation == 9: return struct.unpack_from('<I', result, 0x1cc)[0]
        if operation == 6:
            return tuple(struct.unpack_from('<13f', result, offset) for offset in (0x338, 0x380))
        values = struct.unpack_from('<9f', result, 0x190)
        pose = tuple(xyz(values[i:i+3]) for i in (0, 3, 6))
        return (*pose, struct.unpack_from('<f', result, 0x1d4)[0]) if include_scale else pose
    if status == MISS: return None
    if status != HIT: raise RuntimeError('Engine collision query failed')
    if details: return collision_hit(result)
    return xyz(struct.unpack_from('<3f', result, 0x80))


def create_point(session, client, deadline, point):
    point.validate()
    # This probe supplies optional floor pathfinding metadata, never the XYZ.
    return _request(session, client, deadline, 2, point.position, (0, 0, -1000), point=point)


def _floor_hit(result):
    frame, bsp = struct.unpack_from('<hh', result, 0x16c)
    packed_bsp, sector = struct.unpack_from('<hh', result, 0x178)
    if bsp != packed_bsp or sector < 0:
        return None
    # The surface index is local to the structure BSP or the hit instance.
    kind = struct.unpack_from('<i', result, 0xa0)[0]
    surface = struct.unpack_from('<i', result, 0xf4)[0]
    instance = struct.unpack_from('<i', result, 0xdc)[0] if kind == 3 else -1
    normal = struct.unpack_from('<3f', result, 0xcc)
    location_bsp, cluster, other_bsp, other_cluster = struct.unpack_from('<4B', result, 0xb4)
    cluster = cluster if (location_bsp, cluster) == (other_bsp, other_cluster) and location_bsp == bsp else -1
    return FloorSector(xyz(struct.unpack_from('<3f', result, 0x160)), frame, bsp, sector,
                       kind, surface, instance, normal, cluster)


def floor_sector(session, client, deadline, origin, distance, *, expected):
    if getattr(session.process, 'mantini_pose_version', 0) < 12:
        raise ValueError('Relaunch Reach TagTest through Foundry to query firing-point sectors')
    return _request(session, client, deadline, 25, origin, (0, 0, -distance), expected=expected)


def floor_trace(session, client, deadline, origin, vector, *, expected):
    if getattr(session.process, 'mantini_pose_version', 0) < 12:
        raise ValueError('Relaunch Reach TagTest through Foundry to query firing-point sectors')
    contact, hit = _request(session, client, deadline, 25, origin, vector, expected=expected, details=True)
    return contact, hit if hit is not None and hit.reference_frame == -1 else None


def update_point(session, client, deadline, point, index):
    require_pose(session)
    point.validate()
    if type(index) is not int or not 0 <= index < 32768: raise ValueError('Invalid private point index')
    return _request(session, client, deadline, 3, point.position, (0, 0, -1000), point=point, index=index)


def object_pose(session, client, deadline, handle, *, orientation=None, include_scale=False):
    """Read a salted object's root pose, or orient an owned preview in place."""
    require_pose(session)
    if include_scale:
        require_transform_readback(session)
    if type(handle) is not int or not 0 <= handle < 0xffffffff: raise ValueError('Reference object is absent')
    forward, up = orientation if orientation is not None else ((1, 0, 0), (0, 0, 1))
    forward, up = xyz(forward), xyz(up)
    if (abs(sum(v*v for v in forward)-1) > .001 or abs(sum(v*v for v in up)-1) > .001
            or abs(sum(a*b for a, b in zip(forward, up))) > .001):
        raise ValueError('Object orientation must be an orthonormal basis')
    return _request(session, client, deadline, 5 if orientation is not None else 4,
                    (0, 0, 0), forward, handle=handle, up=up, include_scale=include_scale)


def require_pose(session):
    process = require(session)
    if getattr(process, 'mantini_pose_version', 0) < 1:
        raise ValueError('Roll and object-relative points need a TagTest launched with this version of Foundry; relaunch the tool')


def require_object_identifier(session):
    require_pose(session)
    if getattr(session.process, 'mantini_pose_version', 0) < 11:
        raise ValueError('Relaunch Reach TagTest through Foundry to enable unnamed object UID sync')


def require_transform_readback(session):
    require_pose(session)
    if getattr(session.process, 'mantini_pose_version', 0) < 11:
        raise ValueError('Relaunch Reach TagTest through Foundry to enable linked marker transform readback')


def object_by_identifier(session, client, deadline, identifier):
    """Resolve an authored identifier to one current salted handle and tag datum."""
    require_object_identifier(session)
    identifier.pack()
    return _request(session, client, deadline, 22, (0, 0, 0), (1, 0, 0), identifier=identifier)


def move_object(session, client, deadline, handle, position, orientation):
    """Set an unattached object's full world pose through the game-thread setter."""
    require_pose(session)
    if getattr(session.process, 'mantini_pose_version', 0) < 9:
        raise ValueError('Object transform sync needs Reach TagTest relaunched through the updated Foundry')
    if type(handle) is not int or not 0 <= handle < 0xffffffff:
        raise ValueError('The scenario object is absent')
    forward, up = map(xyz, orientation)
    if (any(abs(sum(v*v for v in axis)-1) > .001 for axis in (forward, up))
            or abs(sum(a*b for a, b in zip(forward, up))) > .001):
        raise ValueError('Object orientation must be orthonormal')
    position = xyz(position)
    if any(abs(v) > 32768 for v in position):
        raise ValueError('Reach object coordinates must be between -32,768 and +32,768 game units')
    return _request(session, client, deadline, 21, position, forward, handle=handle, up=up)


def require_frames(session):
    require_pose(session)
    if getattr(session.process, 'mantini_pose_version', 0) < 2:
        raise ValueError('Markers and continuous following need TagTest relaunched through the updated Foundry')


def object_frame(session, client, deadline, handle, marker=''):
    """Return the marker world matrix and its animated parent-node world matrix."""
    require_frames(session)
    if type(handle) is not int or not 0 <= handle < 0xffffffff: raise ValueError('Reference object is absent')
    return _request(session, client, deadline, 6, (0,0,0), (1,0,0), handle=handle, marker=marker)


def object_parent(session, client, deadline, handle):
    require_frames(session)
    if type(handle) is not int or not 0 <= handle < 0xffffffff: raise ValueError('Reference object is absent')
    return _request(session, client, deadline, 8, (0,0,0), (1,0,0), handle=handle)


def object_model(session, client, deadline, handle):
    require_frames(session)
    if getattr(session.process, 'mantini_pose_version', 0) < 3:
        raise ValueError('Live marker browsing needs TagTest relaunched through the updated Foundry')
    if type(handle) is not int or not 0 <= handle < 0xffffffff: raise ValueError('Reference object is absent')
    return _request(session, client, deadline, 9, (0,0,0), (1,0,0), handle=handle)


def place_attached(session, client, deadline, handle, parent, position, orientation, *, owned_slot=-1):
    require_frames(session)
    if any(type(h) is not int or not 0 <= h < 0xffffffff for h in (handle, parent)):
        raise ValueError('Reference or preview object is absent')
    if type(owned_slot) is not int or not -1 <= owned_slot < 32: raise ValueError('Invalid preview attachment slot')
    forward, up = orientation
    if any(abs(sum(v*v for v in axis)-1) > .001 for axis in (forward, up)) or abs(sum(a*b for a,b in zip(forward,up))) > .001:
        raise ValueError('Attachment orientation must be orthonormal')
    return _request(session, client, deadline, 7, xyz(position), xyz(forward), handle=handle, parent=parent, up=xyz(up), index=owned_slot)


def release_attachment(session, client, deadline, handle):
    if getattr(session.process, 'mantini_pose_version', 0) < 7: return
    if type(handle) is not int or not 0 <= handle < 0xffffffff: raise ValueError('Invalid preview handle')
    return _request(session, client, deadline, 20, (0,0,0), (1,0,0), handle=handle)


def performance_actors(session, client, deadline, instance):
    """Read object -> role assignments from one salted, still-live performance."""
    require_frames(session)
    if getattr(session.process, 'mantini_pose_version', 0) < 4:
        raise ValueError('Performance recovery needs TagTest relaunched through the updated Foundry')
    return _request(session, client, deadline, 10, (0,0,0), (1,0,0), parent=instance & 0xffffffff)


def stop_performance(session, client, deadline, instance):
    """Stop exactly the owned salted instance, doing nothing if it has ended."""
    require_frames(session)
    if getattr(session.process, 'mantini_pose_version', 0) < 4:
        raise ValueError('Performance instance controls need TagTest relaunched through the updated Foundry')
    return _request(session, client, deadline, 12, (0,0,0), (1,0,0), parent=instance & 0xffffffff)


def restore_performance_actor(session, client, deadline, instance, handle, ai, role):
    """Recast only if the engine offers the actor its original role in this instance."""
    require_frames(session)
    if getattr(session.process, 'mantini_pose_version', 0) < 4:
        raise ValueError('Performance recovery needs TagTest relaunched through the updated Foundry')
    if not 0 <= role < 32768: raise ValueError('Invalid performance role')
    if ai & 0xe0000000 != 0x60000000: return False
    return _request(session, client, deadline, 11, (0,0,0), (1,0,0),
                    handle=handle, ai=ai, parent=instance & 0xffffffff, index=role)


def collision(session, origin, direction, *, distance=1000, expected=None, timeout=5, details=False, pick_objects=False):
    require(session)
    origin, direction = xyz(origin), xyz(direction)
    length = math.sqrt(sum(v*v for v in direction))
    if length < 1e-8 or not math.isfinite(distance) or not 0 < distance <= 10000:
        raise ValueError('Choose a ray distance between 0 and 10000 game units')
    vector = tuple(v/length*distance for v in direction)
    return session._submit_operation(lambda client, deadline: _request(session, client, deadline, 1, origin, vector, expected=expected, details=details, pick_objects=pick_objects), timeout)


def handler_code(base, memory, batch=0, runtime=0):
    from ..game.reach_remote_patch import _Code
    c = _Code(memory + CODE)
    c.emit(bytes.fromhex('53 48 83 ec 40'))  # RBX and 64 bytes of aligned shadow/local space.
    c.emit(b'\x81\x39' + PREFIX.encode('ascii'))
    c.jump(b'\x0f\x85', 'ordinary')
    c.emit(bytes.fromhex('80 79 0c 3a'))
    c.jump(b'\x0f\x85', 'reject')
    c.emit(bytes.fromhex('80 79 0d 00'))
    c.jump(b'\x0f\x85', 'reject')
    c.emit(bytes.fromhex('45 33 c0 41 b9 04 00 00 00'))
    c.label('digit')
    c.emit(bytes.fromhex('42 0f b6 04 09 83 e8 41 83 f8 0f'))
    c.jump(b'\x0f\x87', 'reject')
    c.emit(bytes.fromhex('41 c1 e0 04 41 09 c0 41 ff c1 41 83 f9 0c'))
    c.jump(b'\x0f\x82', 'digit')
    c.emit(bytes.fromhex('45 85 c0'))
    c.jump(b'\x0f\x8e', 'reject')
    c.rip(b'\x48\x8d\x1d', memory + MAILBOX)
    c.emit(bytes.fromhex('44 3b 03'))
    c.jump(b'\x0f\x85', 'reject')
    c.emit(bytes.fromhex('44 89 44 24 38 c7 03 00 00 00 00'))  # Consume before executing.
    c.rip(b'\x48\x8b\x05', base + 0x3d85130)
    c.emit(bytes.fromhex('48 85 c0'))
    c.jump(b'\x0f\x84', 'map_changed')
    c.emit(bytes.fromhex('48 3b 43 18'))
    c.jump(b'\x0f\x85', 'map_changed')
    c.rip(b'\x8b\x05', base + 0x1e04bf8)
    c.emit(bytes.fromhex('3b 43 10'))
    c.jump(b'\x0f\x85', 'map_changed')
    if runtime:
        c.emit(bytes.fromhex('83 7b 0c 18'));c.jump(b'\x0f\x85','not_runtime')
        c.call(runtime);c.emit(bytes.fromhex('b8 07 00 00 00'));c.jump(b'\xe9','publish')
        c.label('not_runtime')
    if batch:
        c.emit(bytes.fromhex('83 7b 0c 17'))
        c.jump(b'\x0f\x85', 'not_batch')
        c.call(batch)
        c.jump(b'\xe9', 'publish')
        c.label('not_batch')
    c.emit(bytes.fromhex('83 7b 0c 16'))
    c.jump(b'\x0f\x84', 'object_identifier')
    c.emit(bytes.fromhex('83 7b 0c 19'))
    c.jump(b'\x0f\x84', 'floor_sector')
    c.emit(bytes.fromhex('83 7b 0c 02'))
    c.jump(b'\x0f\x84', 'point')
    c.emit(bytes.fromhex('83 7b 0c 03'))
    c.jump(b'\x0f\x84', 'point')
    c.emit(bytes.fromhex('83 7b 0c 04'))
    c.jump(b'\x0f\x84', 'object')
    c.emit(bytes.fromhex('83 7b 0c 05'))
    c.jump(b'\x0f\x84', 'object')
    for operation in (6, 7, 8, 9, 21):
        c.emit(b'\x83\x7b\x0c' + bytes([operation])); c.jump(b'\x0f\x84', 'object')
    for operation in (10, 11, 12):
        c.emit(b'\x83\x7b\x0c' + bytes([operation])); c.jump(b'\x0f\x84', 'performance')
    for operation in (13, 14, 15, 16, 17, 18, 19):
        c.emit(b'\x83\x7b\x0c' + bytes([operation])); c.jump(b'\x0f\x84', 'actor_state')
    c.emit(bytes.fromhex('83 7b 0c 14')); c.jump(b'\x0f\x84', 'attachment_release')
    c.emit(bytes.fromhex('83 7b 0c 01'))
    c.jump(b'\x0f\x85', 'map_changed')
    # Match the console's random_seed_allow/disallow scope for engine queries.
    # This permits deterministic RNG access; it is not a physics lock.
    c.call(base + 0x1b6700)
    # collision_test_vector(flags, origin, vector, NONE, NONE, result, NONE).
    c.rip(b'\x48\x8b\x0d', base + 0x4518708)
    # Editor picking includes non-pathfindable objects such as bipeds. Reach's
    # all-object-types mask is 0x7ffe (initializer RVA 0x17d20). Bit zero enables
    # the object query (required by the assertion at 0x41c375). Include world
    # structure, instances and both face directions without gameplay filters.
    c.emit(bytes.fromhex('83 7b 3c 00'))
    c.jump(b'\x0f\x84', 'collision_flags')
    c.emit(b'\x48\xb9' + struct.pack('<Q', 0x00007fff00001809))
    c.label('collision_flags')
    c.emit(bytes.fromhex('48 8d 53 20 4c 8d 43 2c 41 b9 ff ff ff ff c7 44 24 20 ff ff ff ff'))
    c.emit(bytes.fromhex('48 8d 83 a0 00 00 00 48 89 44 24 28 c7 44 24 30 ff ff ff ff'))
    c.call(base + 0x41b920)
    c.emit(bytes.fromhex('88 43 7c'))
    c.call(base + 0x1b67f0)
    c.emit(bytes.fromhex('8a 43 7c'))
    c.emit(bytes.fromhex('84 c0'))
    c.jump(b'\x0f\x84', 'miss')
    c.emit(bytes.fromhex('f3 0f 6f 83 a8 00 00 00 f3 0f 7f 83 80 00 00 00'))
    c.emit(bytes.fromhex('b8 01 00 00 00'))
    c.jump(b'\xe9', 'publish')
    c.label('floor_sector')
    # Read the same floor, reference frame and sector used by native XYZ points.
    c.emit(bytes.fromhex('48 8d 8b 40 01 00 00 48 8d 53 2c 4c 8d 83 60 01 00 00 4c 8d 8b a0 00 00 00'))
    c.call(base + 0x1390e50)
    c.emit(bytes.fromhex('89 83 78 01 00 00 85 c0'))
    c.jump(b'\x0f\x88', 'miss')
    c.emit(bytes.fromhex('b8 01 00 00 00'))
    c.jump(b'\xe9', 'publish')
    c.label('point')
    c.emit(bytes.fromhex('48 8d 4b 40'))
    c.call(base + 0x1278ca0)  # Find existing private point set.
    c.emit(bytes.fromhex('0f bf c8 83 f9 ff'))
    c.jump(b'\x0f\x84', 'no_set')
    c.call(base + 0x1284800)
    c.emit(bytes.fromhex('48 8d 48 20 48 89 8b 98 00 00 00'))
    c.emit(bytes.fromhex('83 7b 0c 03'))
    c.jump(b'\x0f\x84', 'update')
    c.call(base + 0xeae10)  # Native block append, preserving scenario indices.
    c.emit(bytes.fromhex('83 f8 ff'))
    c.jump(b'\x0f\x84', 'full')
    c.emit(bytes.fromhex('89 83 80 01 00 00'))
    c.jump(b'\xe9', 'element')
    c.label('update')
    c.emit(bytes.fromhex('8b 83 80 01 00 00 3b 01'))
    c.jump(b'\x0f\x83', 'no_set')  # Unsigned comparison also rejects negative indices.
    c.label('element')
    c.emit(bytes.fromhex('48 63 d0 48 8b 8b 98 00 00 00 41 b8 40 00 00 00'))
    c.call(base + 0xeb730)
    c.emit(bytes.fromhex('48 89 83 98 00 00 00 48 8b c8 48 8d 53 60 41 b8 20 00 00 00'))
    c.call(base + 0x5dfd0)
    c.emit(bytes.fromhex('48 8d 4b 60'))
    c.call(base + 0x3d8630)
    c.emit(bytes.fromhex('48 8b 93 98 00 00 00 89 42 20 48 8d 4b 20'))
    c.call(base + 0x8e670)  # Active structure BSP containing the exact position.
    c.emit(bytes.fromhex('44 0f bf c8 48 8b 8b 98 00 00 00 48 83 c1 24 48 8d 53 20 41 b8 ff ff ff ff'))
    c.call(base + 0x1267bb0)  # World point + NONE reference frame + BSP.
    c.emit(bytes.fromhex('48 8b 93 98 00 00 00 c7 42 34 ff ff ff ff f2 0f 10 43 38 f2 0f 11 42 38'))
    # Derive floor sector without overwriting the supplied world position.
    c.emit(bytes.fromhex('48 8d 8b 40 01 00 00 48 8d 53 2c 4c 8d 83 60 01 00 00 4c 8d 8b a0 00 00 00'))
    c.call(base + 0x1390e50)
    c.emit(bytes.fromhex('48 8b 93 98 00 00 00 66 83 bb 6c 01 00 00 ff'))
    c.jump(b'\x0f\x85', 'created')  # Moving-object reference frames cannot describe this world point.
    c.emit(bytes.fromhex('0f b7 8b 6e 01 00 00 66 3b 4a 32'))
    c.jump(b'\x0f\x85', 'created')
    c.emit(bytes.fromhex('89 42 34'))
    c.label('created')
    c.emit(bytes.fromhex('b8 03 00 00 00'))
    c.jump(b'\xe9', 'publish')
    c.label('object_identifier')
    # Verified Reach object iterator: 32 bytes, object pointer +0, salted datum
    # +0x18. Initialization matches d3163c..d3166a; no remote thread is created.
    c.emit(bytes.fromhex('48 8d 8b e0 02 00 00 33 d2 45 33 c0 45 33 c9 c7 44 24 20 ff ff ff ff'))
    c.call(base + 0xd49c10)
    c.emit(bytes.fromhex('c7 83 84 01 00 00 ff ff ff ff c7 83 d8 02 00 00 00 00 01 00'))
    c.label('identifier_next')
    c.emit(bytes.fromhex('48 8d 8b e0 02 00 00'))
    c.call(base + 0xd49ca0)
    c.emit(bytes.fromhex('84 c0')); c.jump(b'\x0f\x84', 'object_read')
    c.emit(bytes.fromhex('ff 8b d8 02 00 00')); c.jump(b'\x0f\x84', 'ambiguous_object')
    # Runtime identifier is at object+0x88 (d3170f); engine equality compares
    # UID, type and source, plus origin BSP for source=structure.
    c.emit(bytes.fromhex('48 8b 83 e0 02 00 00 48 8d 88 88 00 00 00 48 8d 93 d0 02 00 00'))
    c.call(base + 0xd3b700)
    c.emit(bytes.fromhex('84 c0')); c.jump(b'\x0f\x84', 'identifier_next')
    c.emit(bytes.fromhex('83 bb 84 01 00 00 ff')); c.jump(b'\x0f\x85', 'ambiguous_object')
    c.emit(bytes.fromhex('8b 83 f8 02 00 00 89 83 84 01 00 00 48 8b 83 e0 02 00 00 8b 00 89 83 cc 01 00 00'))
    c.jump(b'\xe9', 'identifier_next')
    c.label('object')
    c.emit(bytes.fromhex('8b 8b 84 01 00 00 ba ff ff ff ff'))
    c.call(base + 0xd54f20)  # Salt-checked, nullable object lookup.
    c.emit(bytes.fromhex('48 85 c0'))
    c.jump(b'\x0f\x84', 'no_object')
    c.emit(bytes.fromhex('83 7b 0c 09'))
    c.jump(b'\x0f\x85', 'object_pose')
    # Matches d3b12f..d3b143: object definition -> object model reference.
    c.emit(bytes.fromhex('8b 10 b9 65 6a 62 6f'))
    c.call(base + 0xee120)
    c.emit(bytes.fromhex('8b 40 70 89 83 cc 01 00 00'))
    c.jump(b'\xe9', 'object_read')
    c.label('object_pose')
    c.emit(bytes.fromhex('8b 50 14 89 93 c4 01 00 00 83 7b 0c 08'))
    c.jump(b'\x0f\x84', 'object_read')
    c.emit(bytes.fromhex('83 7b 0c 06'))
    c.jump(b'\x0f\x84', 'marker')
    c.emit(bytes.fromhex('83 7b 0c 07'))
    c.jump(b'\x0f\x84', 'attached_pose')
    c.emit(bytes.fromhex('83 78 14 ff'))
    c.jump(b'\x0f\x85', 'attached')  # Root pose is local when attached/seated.
    # Copy position, forward and up without exposing a live object pointer.
    for source, target in ((0x44, 0x190), (0x50, 0x19c), (0x5c, 0x1a8)):
        c.emit(b'\xf2\x0f\x10\x40' + bytes([source]))
        c.emit(b'\xf2\x0f\x11\x83' + struct.pack('<I', target))
        c.emit(b'\x8b\x50' + bytes([source+8]))
        c.emit(b'\x89\x93' + struct.pack('<I', target+8))
    # Object root scale, not a cached animated-node matrix. Read alongside the
    # root pose so marker readback stays coherent while the game is paused.
    c.emit(bytes.fromhex('8b 90 80 00 00 00 89 93 d4 01 00 00'))
    c.emit(bytes.fromhex('83 7b 0c 04'))
    c.jump(b'\x0f\x84', 'object_read')
    c.jump(b'\xe9', 'set_pose')
    c.label('attached_pose')
    c.emit(bytes.fromhex('3b 93 c0 01 00 00'))
    c.jump(b'\x0f\x85', 'wrong_parent')
    c.label('set_pose')
    # Validate root-position bounds before the setter: its failure path can
    # still change orientation. IEEE absolute bits also reject NaN/infinity.
    c.emit(bytes.fromhex('83 7b 0c 15'))
    c.jump(b'\x0f\x85', 'position_valid')
    for offset in (0x20, 0x24, 0x28):
        c.emit(b'\x8b\x43' + bytes([offset]) + bytes.fromhex('25 ff ff ff 7f 3d') + struct.pack('<f', 32768.))
        c.jump(b'\x0f\x87', 'pose_failed')
    c.label('position_valid')
    # Match random_seed_allow/disallow in the main-thread console evaluator
    # (35a16d / 35a374). The setter owns simulation/physics synchronization.
    c.call(base + 0x1b6700)
    c.emit(bytes.fromhex('8b 8b 84 01 00 00 33 d2 4c 8d 43 2c 4c 8d 8b b4 01 00 00'))
    c.emit(bytes.fromhex('83 7b 0c 07'))
    c.jump(b'\x0f\x84', 'pose_position')
    c.emit(bytes.fromhex('83 7b 0c 15'))
    c.jump(b'\x0f\x85', 'pose_call')
    c.label('pose_position')
    c.emit(bytes.fromhex('48 8d 53 20'))
    c.label('pose_call')
    # This engine setter preserves the full basis. The scripting teleport
    # wrapper deliberately flattens biped pitch/roll before calling this path.
    c.call(base + 0xd52600)
    c.emit(bytes.fromhex('88 44 24 30'))
    c.call(base + 0x1b67f0)
    c.emit(bytes.fromhex('80 7c 24 30 00'))
    c.jump(b'\x0f\x84', 'pose_failed')
    from .mantini_action_state import register_attachment
    register_attachment(c, memory)
    c.emit(b'\xb8' + struct.pack('<I', APPLIED)); c.jump(b'\xe9', 'publish')
    c.label('marker')
    c.emit(bytes.fromhex('48 8d 8b 00 02 00 00'))
    c.call(base + 0x3d8630)
    c.emit(bytes.fromhex('8b d0 8b 8b 84 01 00 00 4c 8d 83 00 03 00 00 41 b9 01 00 00 00'))
    c.call(base + 0xd47970)
    c.emit(bytes.fromhex('66 85 c0'))
    c.jump(b'\x0f\x84', 'no_marker')
    c.emit(bytes.fromhex('8b 8b 84 01 00 00 48 8d 93 c8 01 00 00'))
    c.call(base + 0xd47a20)  # World node matrices and count.
    c.emit(bytes.fromhex('48 85 c0'))
    c.jump(b'\x0f\x84', 'no_marker')
    c.emit(bytes.fromhex('0f b7 93 00 03 00 00 3b 93 c8 01 00 00'))
    c.jump(b'\x0f\x83', 'no_marker')
    c.emit(bytes.fromhex('6b d2 34 48 03 c2'))
    for offset in (0, 16, 32):
        c.emit(b'\x0f\x10\x40' + bytes([offset]))
        c.emit(b'\x0f\x11\x83' + struct.pack('<I', 0x380+offset))
    c.emit(bytes.fromhex('8b 40 30 89 83 b0 03 00 00'))
    c.jump(b'\xe9', 'object_read')
    c.label('performance')
    # TLS performance array + salted nullable lookup. The ordinary console
    # casting command asserts on expired instance IDs instead of rejecting them.
    c.emit(bytes.fromhex('65 48 8b 04 25 58 00 00 00'))
    c.rip(b'\x8b\x0d', base + 0x5b8e298)
    c.emit(bytes.fromhex('48 8b 04 c8 48 89 44 24 20 48 8b 88 50 0a 00 00 48 85 c9'))
    c.jump(b'\x0f\x84', 'miss')
    c.emit(bytes.fromhex('80 79 31 00')); c.jump(b'\x0f\x84', 'miss')
    c.emit(bytes.fromhex('8b 93 c0 01 00 00 0f b7 c2 3b 41 2c')); c.jump(b'\x0f\x83', 'miss')
    c.emit(bytes.fromhex('c1 ea 10 85 d2')); c.jump(b'\x0f\x84', 'miss')
    c.emit(bytes.fromhex('8b 93 c0 01 00 00'))
    c.call(base + 0x84790)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'miss')
    c.emit(bytes.fromhex('83 7b 0c 0c')); c.jump(b'\x0f\x84', 'performance_stop')
    c.emit(bytes.fromhex('66 83 78 1a 10')); c.jump(b'\x0f\x87', 'miss')
    c.emit(bytes.fromhex('83 7b 0c 0b')); c.jump(b'\x0f\x84', 'performance_restore')
    for offset in range(0, 0xe0, 16):
        c.emit(b'\x0f\x10\x80' + struct.pack('<I', offset))
        c.emit(b'\x0f\x11\x83' + struct.pack('<I', 0x200+offset))
    c.emit(bytes.fromhex('c7 44 24 28 00 00 00 00'))
    c.label('performance_actor')
    c.emit(bytes.fromhex('8b 44 24 28 0f b7 93 1a 02 00 00 3b c2')); c.jump(b'\x0f\x83', 'object_read')
    c.emit(bytes.fromhex('c7 84 83 00 03 00 00 ff ff ff ff 6b c0 0c 8b 94 03 1c 02 00 00'))
    c.emit(bytes.fromhex('48 8b 44 24 20 48 8b 88 90 0a 00 00'))
    c.call(base + 0x84790)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'performance_next')
    c.emit(bytes.fromhex('8b 50 1c 8b 44 24 28 89 94 83 00 03 00 00'))
    c.label('performance_next')
    c.emit(bytes.fromhex('ff 44 24 28')); c.jump(b'\xe9', 'performance_actor')
    c.label('performance_restore')
    # Validate the replacement AI's unit, then ask the engine which role it
    # would receive. Never put a recovered actor in a different role.
    c.emit(bytes.fromhex('8b 8b d0 01 00 00')); c.call(base + 0x12980a0)
    c.emit(bytes.fromhex('89 44 24 30 8b d0 48 8b 44 24 20 48 8b 88 90 0a 00 00'))
    c.call(base + 0x84790)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'miss')
    c.emit(bytes.fromhex('8b 40 1c 3b 83 84 01 00 00')); c.jump(b'\x0f\x85', 'miss')
    c.emit(bytes.fromhex('8b 8b c0 01 00 00 8b 54 24 30 4c 8d 44 24 28'))
    c.call(base + 0x1288d20)
    c.emit(bytes.fromhex('84 c0')); c.jump(b'\x0f\x84', 'miss')
    c.emit(bytes.fromhex('0f bf 44 24 28 3b 83 80 01 00 00')); c.jump(b'\x0f\x85', 'miss')
    c.emit(bytes.fromhex('8b 8b c0 01 00 00 8b 54 24 30'))
    c.call(base + 0x1289170)
    c.emit(bytes.fromhex('84 c0')); c.jump(b'\x0f\x84', 'miss')
    c.jump(b'\xe9', 'object_read')
    c.label('performance_stop')
    c.emit(bytes.fromhex('8b 8b c0 01 00 00')); c.call(base + 0x128b750)
    c.jump(b'\xe9', 'object_read')
    from .mantini_actor_state import emit
    emit(c, base, memory)
    for label, status in (('miss', MISS), ('map_changed', MAP_CHANGED), ('no_set', NO_SET), ('full', FULL),
                          ('object_read', OBJECT), ('no_object', NO_OBJECT), ('attached', ATTACHED), ('pose_failed', POSE_FAILED),
                          ('no_marker', NO_MARKER), ('wrong_parent', WRONG_PARENT), ('ambiguous_object', AMBIGUOUS_OBJECT)):
        c.label(label); c.emit(b'\xb8' + struct.pack('<I', status)); c.jump(b'\xe9', 'publish')
    c.label('publish')
    c.emit(bytes.fromhex('89 43 08 8b 4c 24 38 89 4b 04'))
    c.jump(b'\xe9', 'reply')
    c.label('reject')
    c.emit(bytes.fromhex('33 c9'))
    c.label('reply')
    c.emit(bytes.fromhex('ba 08 00 00 00'))
    c.call(base + 0xace5c0)
    c.emit(bytes.fromhex('b0 01 48 83 c4 40 5b c3'))
    c.label('ordinary')
    c.emit(bytes.fromhex('48 83 c4 40 5b'))
    c.emit(b'\xe9' + struct.pack('<i', base + 0x14009b0 - (c.address+len(c.data)+5)))
    return c.finish()


def install(process, memory):
    if not mantini_native.supported(process.image): raise ValueError('Unsupported native spatial build')
    # The full executable hash is verified before allocation; also reject modified callees.
    for rva, size in ((0x41b920, 16), (0x1390e50, 16), (0x1278ca0, 16), (0x1284800, 16),
                      (0xeae10, 16), (0xeb730, 16), (0x8e670, 16), (0x1267bb0, 25),
                      (0xd54f20, 16), (0xd52600, 16), (0xd52920, 16), (0x1b6700, 16), (0x1b67f0, 16),
                      (0xd49c10, 16), (0xd49ca0, 16), (0xd3b700, 16), (0xd3170f, 12),
                      (0xd47970, 16), (0xd3b0e0, 16), (0xd47a20, 16), (0xee120, 16),
                      (0x84790, 16), (0x12980a0, 16), (0x1288d20, 16), (0x1289170, 16), (0x128b750, 16),
                      (0xdf3f40, 16), (0xd78c90, 16), (0xd771b0, 16), (0xe23500, 16),
                      (0xdfb9c0, 16), (0xdfc190, 16), (0xdfc3d8, 16), (0xdee760, 16),
                      (0xe12c60, 16), (0xd49690, 16), (0xe12770, 16), (0xe032d0, 16), (0xd511e0, 16),
                      (0xda5620, 16), (0xda56a0, 16), (0xe23e80, 16), (0xddf6d0, 16), (0xddf940, 16),
                      (0xd66c70, 16), (0xd66f90, 16), (0xee14c, 7), (0x680aa5, 7), (0xe23c80, 8), (0xe23cb9, 8),
                      (0xdf1670, 16), (0xdf186e, 63), (0xdf1e67, 50), (0xdf106b, 14),
                      (0xdf9240, 16), (0xdf9520, 16), (0xdfaf30, 16), (0xd8b5ad, 17), (0xbd7b0, 16), (0xd561c0, 16),
                      (0xd80fe0, 14), (0xd81018, 7), (0xdfbc40, 16), (0xdfbd21, 10), (0xe2379c, 7),
                      (0xe64710, 16), (0xe677a0, 16), (0xd7e9b0, 16), (0xd8b840, 16),
                      (0xbd1f0, 16), (0xd44d50, 16), (0xe658c0, 16), (0xdfa230, 16),
                      (0xd78cca, 7), (0xd771be, 6), (0xe23518, 14), (0xdf3ff8, 9), (0xdf4012, 9),
                      (0xdfb9f0, 12), (0xdfc3d8, 6), (0xdfc430, 8), (0xdee786, 8), (0x4a0690, 5)):
        offset = process.image.offset(rva)
        if process.read(process.base+rva, size) != process.image.data[offset:offset+size]:
            raise ValueError('Native collision/point code differs from the verified build')
    from .mantini_action_state import attachment_guard, PARENT_CHECK
    code = handler_code(process.base, memory, getattr(process, 'reach_object_batch_code', 0),
                        getattr(process,'runtime_snapshot_code',0))
    guard_at = CODE + ((len(code)+15) & ~15)
    guard = attachment_guard(process.base, memory+guard_at, memory)
    if guard_at+len(guard) > CODE+CODE_SIZE: raise ValueError('Spatial callback exceeds its allocation')
    process.write(memory+CODE, code)
    process.write(memory+guard_at, guard)
    relative = memory-process.base
    process.write(memory+0x1130, struct.pack('<III', relative+CODE, relative+CODE+len(code), relative+0x11b0))
    process.write(memory+0x11b0, bytes.fromhex('01 05 02 00 05 72 01 30'))
    process.write(memory+0x113c, struct.pack('<III', relative+guard_at, relative+guard_at+len(guard), relative+0x11c0))
    process.write(memory+0x11c0, b'\x21\x00\x00\x00' + process.image.runtime_function(PARENT_CHECK))
    process.protect(memory+CODE, CODE_SIZE, 0x20)
    process.check(process.k.FlushInstructionCache(process.h, memory+CODE, CODE_SIZE))
    process.patch(process.base+PARENT_CHECK, bytes.fromhex('83 78 14 ff 75 04 b0 01 eb 07'),
                  b'\xe9'+struct.pack('<i', memory+guard_at-process.base-PARENT_CHECK-5)+b'\x90'*5)
    process.mantini_spatial_mailbox = memory+MAILBOX
    process.mantini_pose_version = 12
