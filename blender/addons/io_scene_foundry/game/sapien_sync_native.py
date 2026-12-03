"""Bounded compare-and-write transactions on Reach Sapien's update thread.

No disk writes or cached pointers across map loads. Scenario blocks are staged
off-tree before their guarded commit; tag resources use the native loader.
The trusted planner supplies guards before values; every byte is checked before
any value is written. A timed-out mailbox is retired, never reused or replayed.
"""
import struct
import time

from .reach_remote_patch import _Code
from .sapien_editor import SHA256
from . import sapien_flock_native, sapien_light_native, sapien_sky_native
from .sapien_edit_status import PendingEdit, Phase, ReloadRequired, UnsupportedEdit

BOX = 0x1000
ROWS = 64
STRIDE = 144
MAX_ROWS = 16384
# Keep large guarded navigation swaps separate from callbacks and scratch.
# Derive all following pages from the row capacity so increasing the bounded
# exchange can never overwrite the pose request or executable pages.
POSE = (BOX + ROWS + MAX_ROWS * STRIDE + 0xfff) & ~0xfff
STRUCTURE = POSE + 0x1000
STRUCTURE_CODE_SIZE = 0x2000
OPERATIONS = STRUCTURE + STRUCTURE_CODE_SIZE
SCRATCH = OPERATIONS + 0x1000
VERSION = 73
REFRESH_ACTIVE_ZONE = 58
ACTIVE_CEILING_DESIGN = 64
# Keep the three small helpers in the tail of the executable allocation.
CLIMB_QUERY = OPERATIONS - 0x700
CLIMB_MASK = OPERATIONS - 0x600
PATROLS = OPERATIONS - 0x400
LIFECYCLE = SCRATCH + 0x1000
PLACEMENTS = LIFECYCLE + 0x1000
# Each replacement has a retirement and a creation record. A whole-scene
# Reach edit can exceed 128 replacements even with one scenery category.
MAX_PLACEMENTS = 4096
DEVICES = LIFECYCLE + 0x400
DEVICE_QUERY = LIFECYCLE + 0x800
DEVICE_RECORDS = PLACEMENTS + MAX_PLACEMENTS * 40
ATTACHMENT_QUERY = LIFECYCLE + 0xc00
ATTACHMENT_DATA = DEVICE_RECORDS + 128 * 16
MAX_ATTACHMENT_PREVIEWS = 32
CUES = (ATTACHMENT_DATA + MAX_ATTACHMENT_PREVIEWS * 80 + 0xfff) & ~0xfff
CUE_QUERY = CUES + 0x400
CUE_LIFECYCLE = CUES + 0x800
CUE_DATA = CUES + 0x1000
AI_SLOTS = CUE_DATA + 0x3000
AI_POOL_QUERY = AI_SLOTS + 0x400
AI_SLOT_DATA = AI_SLOTS + 0x1000
OBJECTIVE_STATE = AI_SLOT_DATA + 0x1000
NAVIGATION_REPLAN = OBJECTIVE_STATE + 0x800
OBJECTIVE_DATA = OBJECTIVE_STATE + 0x1000
OBJECTIVE_SNAPSHOT = OBJECTIVE_DATA + 0x10000
HINT_STATE = OBJECTIVE_SNAPSHOT + 0x30000
HINT_DATA = HINT_STATE + 0x1000
NAVIGATION = HINT_DATA + 0x1000
DECAL_RETIRE = NAVIGATION + 0x1000
DECAL_WATCH = DECAL_RETIRE + 0x4000
DECAL_EPOCHS = DECAL_WATCH + 0x1000
DECAL_CANDIDATE = DECAL_EPOCHS + 0x80
DECAL_LOOKUP = DECAL_WATCH + 0x100
DECAL_COLLISION = DECAL_WATCH + 0x200
DECAL_SCENARIO = DECAL_WATCH + 0x300
DECAL_NOOP = DECAL_WATCH + 0x400
DECAL_SOURCE = DECAL_WATCH + 0x500
DECAL_REQUEST = DECAL_EPOCHS + 0x100
DECAL_COLLECTOR = DECAL_EPOCHS + 0xe00
DECORATOR_NATIVE = DECAL_EPOCHS + 0x1000
DECORATOR_WATCH = DECORATOR_NATIVE + 0x800
DECORATOR_EPOCHS = DECORATOR_NATIVE + 0x1000
PLAYER_CONTROL = DECORATOR_EPOCHS + 0x1000
PLAYER_DATA = PLAYER_CONTROL + 0x1000
SCRIPT_CONTROL = PLAYER_DATA + 0x1000
SCRIPT_DATA = SCRIPT_CONTROL + 0x1000
SCRIPT_TIMER = SCRIPT_CONTROL + 0x400
SCRIPT_REQUEST = SCRIPT_DATA + 0xd00
SCRIPT_WINDOW = SCRIPT_CONTROL + 0x500
SCRIPT_AI_RESET = SCRIPT_CONTROL + 0x600
SCRIPT_PRESERVE_AI = SCRIPT_DATA + 0xc00
SCRIPT_WNDPROC = SCRIPT_DATA + 0xe00
DECORATOR_FLOOR = SCRIPT_DATA + 0x1000
DECORATOR_FLOOR_STRIDE = 0x50
MAX_DECORATOR_FLOOR_RAYS = 512
FLOCK_RUNTIME = DECORATOR_FLOOR + 0x1000
WORLD_COLLISION = FLOCK_RUNTIME + 0x600
FLOCK_ROUTE_CODE = FLOCK_RUNTIME + 0xa00
FLOCK_DATA = FLOCK_RUNTIME + 0x1000
FLOCK_QUERY_BYTES = sapien_flock_native.HEADER_SIZE + sapien_flock_native.EDIT_LIMIT * sapien_flock_native.ROW_SIZE
FLOCK_ROUTE_DATA = FLOCK_DATA + ((FLOCK_QUERY_BYTES + 0xfff) & ~0xfff)
MAX_FLOCK_ROUTES = MAX_ROWS
LIGHT_CODE = FLOCK_ROUTE_DATA + ((8 + MAX_FLOCK_ROUTES * 16 + 0xfff) & ~0xfff)
LIGHT_DATA = LIGHT_CODE + 0x1000
REFERENCE_FRAME_CODE = LIGHT_DATA + 0x2000
REFERENCE_FRAME_APPEND = REFERENCE_FRAME_CODE + 0x800
REFERENCE_FRAME_DATA = REFERENCE_FRAME_CODE + 0x1000
REFERENCE_FRAME_REQUEST = REFERENCE_FRAME_DATA + 0xb00
COVER_QUERY = REFERENCE_FRAME_DATA + 0x1000
COVER_DATA = COVER_QUERY + 0x1000
SKY_CODE = COVER_DATA + 0x1000
SKY_REKEY = SKY_CODE + 0x200
SKY_LOOKUP = SKY_CODE + 0x800
SKY_REQUEST = SKY_CODE + 0x1000
NAME_EXPORT_CODE = SKY_REQUEST + 0x1000
NAME_EXPORT_REQUEST = NAME_EXPORT_CODE + 0x1000
EXCHANGE_SIZE = NAME_EXPORT_REQUEST + 0x1000


class HintReferenceChanged(ValueError):
    """A rejected transaction left both runtime state and authored rows intact."""


class DataChanged(ValueError):
    """A byte guard rejected the transaction before any operation ran."""
    phase = Phase.CONFLICT


def pack_guards(guards, *, size=64):
    """Preserve exact byte coverage while coalescing overlapping/adjacent guards.

    Nested tag walks frequently guard a block header and its containing row.
    Combining those constraints reduces transfer rows without weakening the
    engine-thread compare-before-write transaction or reading across gaps.
    """
    result=[];start=None;data=bytearray()
    def flush():
        result.extend((start+i,bytes(data[i:i+size])) for i in range(0,len(data),size))
    for address,raw in sorted((address,bytes(raw)) for address,raw in guards):
        if not raw:raise ValueError('Empty Sapien authoring guard')
        if start is None:
            start=address;data.extend(raw);continue
        end=start+len(data)
        if address>end:
            flush();start=address;data=bytearray(raw);continue
        offset=address-start;overlap=min(len(raw),len(data)-offset)
        if data[offset:offset+overlap]!=raw[:overlap]:
            raise ValueError('Sapien authoring guards disagree; resample the edited data before retrying')
        data.extend(raw[overlap:])
    if start is not None:flush()
    return result


def patrol_callback(base, memory):
    """Retire actor route indices before a swap, rebuild only patrol state after.

    Verified squad_patrol.cpp: pool TLS 440, actor pool TLS 418; patrol
    initialization 295ce0, squad-release notification 297620. Actors and their
    units survive. The planner preserves disabled patrol flags by identity.
    """
    c = _Code(memory + PATROLS)
    c.emit(bytes.fromhex('53 56 57 48 83 ec 50 85 c9')); c.jump(b'\x0f\x85', 'after')
    c.call(base + 0x42dd80)
    c.emit(bytes.fromhex('48 8d b0 b0 03 00 00 33 ff'))
    c.label('patrol'); c.emit(bytes.fromhex('3b 3e')); c.jump(b'\x0f\x8d', 'actors')
    c.emit(bytes.fromhex('48 8b ce 8b d7 41 b8 2c 00 00 00')); c.call(base + 0x3cd700)
    c.emit(bytes.fromhex('48 8d 58 04 c7 44 24 40 00 00 00 00'))
    c.label('member'); c.emit(bytes.fromhex('8b 54 24 40 3b 13')); c.jump(b'\x0f\x8d', 'next_patrol')
    c.emit(bytes.fromhex('48 8b cb 41 b8 04 00 00 00')); c.call(base + 0x3cd700)
    c.emit(bytes.fromhex('0f bf 08 85 c9')); c.jump(b'\x0f\x88', 'next_member')
    c.call(base + 0x297620)
    c.label('next_member'); c.emit(bytes.fromhex('ff 44 24 40')); c.jump(b'\xe9', 'member')
    c.label('next_patrol'); c.emit(bytes.fromhex('ff c7')); c.jump(b'\xe9', 'patrol')
    c.label('actors'); c.emit(bytes.fromhex('65 48 8b 04 25 58 00 00 00'))
    c.rip(b'\x8b\x15', base + 0x3f472a8)
    c.emit(bytes.fromhex('48 8b 04 d0 48 8b 90 18 04 00 00 48 8d 4c 24 20')); c.call(base + 0x1eefd0)
    c.label('actor'); c.emit(bytes.fromhex('48 8d 4c 24 20')); c.call(base + 0x1ef020)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'done')
    c.emit(bytes.fromhex('c7 80 80 03 00 00 ff ff ff ff 66 c7 80 84 03 00 00 ff ff'))
    c.jump(b'\xe9', 'actor')
    c.label('after'); c.call(base + 0x295ce0)
    c.emit(bytes.fromhex('65 48 8b 04 25 58 00 00 00'))
    c.rip(b'\x8b\x15', base + 0x3f472a8)
    c.emit(bytes.fromhex('48 8b 04 d0 48 8b 90 40 04 00 00 48 8d 4c 24 20')); c.call(base + 0x1eefd0)
    c.label('flags'); c.emit(bytes.fromhex('48 8d 4c 24 20')); c.call(base + 0x1ef020)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'done')
    c.emit(bytes.fromhex('0f b7 4c 24 28'))
    c.rip(b'\x8b\x15', memory + SCRATCH + 0x800)
    c.emit(bytes.fromhex('0f a3 ca 0f 92 c2 0f b6 d2 66 89 50 02')); c.jump(b'\xe9', 'flags')
    c.label('done'); c.emit(bytes.fromhex('48 83 c4 50 5f 5e 5b c3'))
    return c.finish()


def attachment_query_callback(base, memory):
    """Resolve a scenario ID, then read its engine-composed world transform.

    The preview is derived data only. No placement or object bytes are written.
    Output: real_matrix4x3, object scale, salted handle, parent handle (64 bytes).
    """
    c = _Code(memory + ATTACHMENT_QUERY)
    c.emit(bytes.fromhex('53 56 48 83 ec 28 48 8b da'))
    # R8=1 selects a full salted runtime handle instead of a scenario ID.
    # Both modes share the nullable lookup and engine-composed world getter.
    c.emit(bytes.fromhex('41 83 f8 01'));c.jump(b'\x0f\x84','handle')
    c.call(base + 0x1073950);c.jump(b'\xe9','resolved')
    c.label('handle');c.emit(bytes.fromhex('8b c1'))
    c.label('resolved')
    c.emit(bytes.fromhex('83 f8 ff')); c.jump(b'\x0f\x84', 'bad')
    c.emit(bytes.fromhex('8b f0 8b c8 ba ff ff ff ff')); c.call(base + 0x108e870)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'bad')
    c.emit(bytes.fromhex('8b 88 80 00 00 00 89 4b 34 89 73 38 8b 48 14 89 4b 3c'))
    c.emit(bytes.fromhex('8b ce 48 8b d3')); c.call(base + 0x1082a30)
    c.emit(bytes.fromhex('b8 01 00 00 00')); c.jump(b'\xe9', 'done')
    c.label('bad'); c.emit(bytes.fromhex('33 c0'))
    c.label('done'); c.emit(bytes.fromhex('48 83 c4 28 5e 5b c3'))
    return c.finish()


def device_query_callback(base, memory):
    """Read a reserved editor group slot, including not-yet-authored slots.

    Reach Sapien reserves indices 0..127 on map initialization (1144440).
    Private per-device groups follow them. Refuse any private/invalid slot.
    """
    c = _Code(memory + DEVICE_QUERY)
    c.emit(bytes.fromhex('53 56 48 83 ec 28 48 8b da 8b f1 81 fe 80 00 00 00'))
    c.jump(b'\x0f\x83', 'bad')
    c.emit(bytes.fromhex('65 48 8b 04 25 58 00 00 00'))
    c.rip(b'\x8b\x0d', base + 0x3f472a8)
    c.emit(bytes.fromhex('48 8b 0c c8 48 8b 89 d0 0a 00 00 48 85 c9'))
    c.jump(b'\x0f\x84', 'bad')
    c.emit(bytes.fromhex('48 83 79 20 10')); c.jump(b'\x0f\x85', 'bad')
    c.emit(bytes.fromhex('81 79 44 80 00 00 00')); c.jump(b'\x0f\x82', 'bad')
    c.emit(bytes.fromhex('48 89 4c 24 20 8b d6')); c.call(base + 0x1efb40)
    c.emit(bytes.fromhex('83 f8 ff')); c.jump(b'\x0f\x84', 'bad')
    c.emit(bytes.fromhex('89 43 08 8b d0 48 8b 4c 24 20')); c.call(base + 0x1efe40)
    c.emit(bytes.fromhex('83 78 0c ff')); c.jump(b'\x0f\x85', 'bad')
    c.emit(bytes.fromhex('48 89 03 b8 01 00 00 00')); c.jump(b'\xe9', 'done')
    c.label('bad'); c.emit(bytes.fromhex('33 c0'))
    c.label('done'); c.emit(bytes.fromhex('48 83 c4 28 5e 5b c3'))
    return c.finish()


def devices_callback(base, memory):
    """Apply only changed authored defaults after the guarded tag swap."""
    c = _Code(memory + DEVICES)
    c.emit(bytes.fromhex('53 56 57 48 83 ec 20'))
    c.rip(b'\x48\x8d\x1d', memory + DEVICE_RECORDS)
    c.rip(b'\x8b\x35', memory + BOX + 56)
    c.label('next'); c.emit(bytes.fromhex('85 f6')); c.jump(b'\x0f\x84', 'done')
    c.emit(bytes.fromhex('8b 0b')); c.call(base + 0x1141e30)
    c.emit(bytes.fromhex('8b f8 f6 43 0c 01')); c.jump(b'\x0f\x84', 'flags')
    c.emit(bytes.fromhex('8b cf f3 0f 10 4b 04')); c.call(base + 0x1141fa0)
    c.label('flags'); c.emit(bytes.fromhex('f6 43 0c 02')); c.jump(b'\x0f\x84', 'advance')
    c.emit(bytes.fromhex('8b cf 8b 53 08 83 e2 01')); c.call(base + 0x1141d20)
    c.label('advance'); c.emit(bytes.fromhex('48 83 c3 10 ff ce')); c.jump(b'\xe9', 'next')
    c.label('done'); c.emit(bytes.fromhex('48 83 c4 20 5f 5e 5b c3'))
    return c.finish()


def lifecycle_callback(base, memory):
    """Delete against the old tree, instantiate against the committed tree.

    Slots never move during a live session. Resolve salted handles by native
    scenario identifier on the update thread, including after undo/redo.
    Records are identifier[8], index, flags, placement*, palette*, result[2].
    """
    c = _Code(memory + LIFECYCLE)
    c.emit(bytes.fromhex('53 56 57 48 83 ec 30 8b f9'))
    c.rip(b'\x48\x8d\x1d', memory + PLACEMENTS)
    c.rip(b'\x8b\x35', memory + BOX + 48)
    c.call(base + 0x463dd0)
    c.label('next'); c.emit(bytes.fromhex('85 f6')); c.jump(b'\x0f\x84', 'done')
    c.emit(bytes.fromhex('85 ff')); c.jump(b'\x0f\x85', 'create')
    c.emit(bytes.fromhex('f6 43 0c 01')); c.jump(b'\x0f\x84', 'advance')
    c.emit(bytes.fromhex('48 8b cb')); c.call(base + 0x1073950)
    c.emit(bytes.fromhex('89 43 20 83 f8 ff')); c.jump(b'\x0f\x84', 'advance')
    c.emit(bytes.fromhex('8b c8')); c.call(base + 0x107e900)
    c.jump(b'\xe9', 'advance')
    c.label('create'); c.emit(bytes.fromhex('f6 43 0c 02')); c.jump(b'\x0f\x84', 'advance')
    c.emit(bytes.fromhex('0f b6 4b 06 8b 53 08 4c 8b 43 10 4c 8b 4b 18 c6 44 24 20 00 c7 44 24 28 ff ff ff ff'))
    c.call(base + 0x10868c0)
    c.emit(bytes.fromhex('89 43 24'))
    c.label('advance'); c.emit(bytes.fromhex('48 83 c3 28 ff ce')); c.jump(b'\xe9', 'next')
    c.label('done'); c.call(base + 0x463ec0)
    c.emit(bytes.fromhex('48 83 c4 30 5f 5e 5b c3'))
    return c.finish()


def navigation_callback(base, memory):
    """Recompute task area connectivity after the guarded zone/tree swap.

    Verified Reach Sapien tag_block_get_element (3cd700), 36-byte
    objectives, 132-byte tasks and area-reference connectivity (244930).
    Runs on the update thread before it can use a partially updated graph.
    """
    c = _Code(memory + NAVIGATION)
    c.emit(bytes.fromhex('53 56 57 41 54 41 55 48 83 ec 20'))
    c.rip(b'\x48\x8b\x1d', memory + BOX + 16)
    c.emit(bytes.fromhex('48 81 c3 34 07 00 00 33 f6'))
    c.label('objective')
    c.emit(bytes.fromhex('3b 33')); c.jump(b'\x0f\x8d', 'done')
    c.emit(bytes.fromhex('48 8b cb 48 63 d6 41 b8 24 00 00 00')); c.call(base + 0x3cd700)
    c.emit(bytes.fromhex('4c 8d 60 18 33 ff'))
    c.label('task')
    c.emit(bytes.fromhex('41 3b 3c 24')); c.jump(b'\x0f\x8d', 'next_objective')
    c.emit(bytes.fromhex('49 8b cc 48 63 d7 41 b8 84 00 00 00')); c.call(base + 0x3cd700)
    c.emit(bytes.fromhex('4c 8b e8 83 78 6c 00')); c.jump(b'\x0f\x84', 'valid')
    c.emit(bytes.fromhex('48 8d 48 6c 33 d2 41 b8 1c 00 00 00')); c.call(base + 0x3cd700)
    c.emit(bytes.fromhex('48 8b c8 41 8b 55 6c')); c.call(base + 0x244930)
    c.label('valid'); c.emit(bytes.fromhex('66 41 83 4d 3a 01 8b ce 8b d7'));c.call(base+0x245f00)
    c.emit(bytes.fromhex('ff c7')); c.jump(b'\xe9', 'task')
    c.label('next_objective'); c.emit(bytes.fromhex('ff c6')); c.jump(b'\xe9', 'objective')
    c.label('done'); c.emit(bytes.fromhex('48 83 c4 20 41 5d 41 5c 5f 5e 5b c3'))
    return c.finish()


def model_context(process):
    """Retry a torn read while Sapien finishes loading tag-name tables.

    This only retries read-only discovery, never an authoring transaction. A
    successfully read new map/epoch still fails the caller's identity guard.
    """
    for attempt in range(4):
        try: return process.model_context()
        except ValueError as exc:
            if attempt==3 or str(exc) not in {'Map changed while reading','Map name changed while reading','Map names are loading'}:
                raise
            time.sleep(.01)


def require_ready(process):
    if getattr(process, 'sapien_sync_uncertain', False):
        raise ReloadRequired('Relaunch Sapien Live View to recover its authoring connection.')
    if (getattr(process, 'sapien_sync_version', 0) != VERSION
            or not getattr(process, 'sapien_sync_box', 0)):
        raise UnsupportedEdit('Relaunch Sapien Live View to enable authoring sync')


def check_context(session, expected):
    generation, scenario = expected
    with session.current_connection(generation):
        if model_context(session.process) != scenario:
            raise ReloadRequired('The loaded Sapien map changed. Reopen Live View to keep editing.')


def climb_query_callback(base, memory):
    """Read-only Reach hoist ledge trace (1ff130 -> 24df00).

    Arguments: upper floor point/frame, packed sector, outward unit vector
    with trace distance at +12, result buffer. Uses the same NONE destination
    as Sapien's generator. No temporary generator globals or allocations.
    """
    c = _Code(memory + CLIMB_QUERY)
    c.emit(bytes.fromhex('48 83 ec 38 4c 89 4c 24 28 f3 41 0f 10 40 0c f3 0f 11 44 24 20 4d 8b c8'))
    c.rip(b'\x44\x8b\x05', base + 0x2158e04)
    c.call(base + 0x24df00)
    c.emit(bytes.fromhex('0f b6 c0 48 83 c4 38 c3'))
    return c.finish()


def climb_mask_callback(base, memory):
    """Reach's authored hoist-height mask, from loaded AI globals (1ff130)."""
    c = _Code(memory + CLIMB_MASK)
    c.emit(bytes.fromhex('53 56 48 83 ec 28 48 8b d9 33 f6 85 d2'))
    c.jump(b'\x0f\x84', 'auto')
    c.emit(bytes.fromhex('8d 4a ff b8 01 00 00 00 d3 e0')); c.jump(b'\xe9', 'done')
    c.label('auto'); c.call(base + 0x430220)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'nearest')
    c.emit(bytes.fromhex('8b 90 ec 03 00 00 83 fa ff')); c.jump(b'\x0f\x84', 'nearest')
    c.emit(bytes.fromhex('b9 6c 67 69 61')); c.call(base + 0x3d00f0)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'nearest')
    c.emit(bytes.fromhex('83 38 00')); c.jump(b'\x0f\x8e', 'nearest')
    c.emit(bytes.fromhex('48 8b c8 33 d2 41 b8 b0 01 00 00')); c.call(base + 0x3cd700)
    c.emit(bytes.fromhex('f3 0f 10 03'))
    for index in range(3):
        c.emit(b'\x0f\x2f\x80' + struct.pack('<I', 0x78+index*8)); c.jump(b'\x0f\x82', f'next{index}')
        c.emit(b'\x0f\x2f\x80' + struct.pack('<I', 0x7c+index*8)); c.jump(b'\x0f\x87', f'next{index}')
        c.emit(bytes([0x83, 0xce, 1 << index])); c.label(f'next{index}')
    c.emit(bytes.fromhex('8b c6 85 f6')); c.jump(b'\x0f\x85', 'done')
    c.label('nearest'); c.emit(bytes.fromhex('f3 0f 10 03 ba 07 00 00 00')); c.call(base + 0x202540)
    c.emit(bytes.fromhex('66 83 f8 ff')); c.jump(b'\x0f\x84', 'none')
    c.emit(bytes.fromhex('0f b6 c8 b8 01 00 00 00 d3 e0')); c.jump(b'\xe9', 'done')
    c.label('none'); c.emit(bytes.fromhex('33 c0'))
    c.label('done'); c.emit(bytes.fromhex('48 83 c4 28 5e 5b c3'))
    return c.finish()


def bsp_watch(base,memory,offset,epochs,original,displaced,index):
    """Count every native BSP decal rebuild, including script-driven switches.

    Hold a busy count while public geometry is being rebuilt, and publish its
    generation only after the builder returns. Private candidates are excluded.
    Preserve the native arguments, return value and nonvolatile registers.
    """
    c=_Code(memory+offset)
    c.emit(bytes.fromhex('53 56 48 83 ec 28')+index+bytes.fromhex('33 f6'))
    c.rip(b'\x48\x83\x3d',memory+DECAL_CANDIDATE,b'\x00');c.jump(b'\x0f\x85','call')
    c.emit(bytes.fromhex('83 fb 10'));c.jump(b'\x0f\x83','call')
    c.emit(bytes.fromhex('be 01 00 00 00'))
    c.rip(b'\x4c\x8d\x15',memory+epochs+64)
    c.emit(bytes.fromhex('f0 41 ff 04 9a'))
    c.label('call');c.jump(b'\xe8','original')
    c.emit(bytes.fromhex('85 f6'));c.jump(b'\x0f\x84','done')
    c.rip(b'\x4c\x8d\x15',memory+epochs)
    c.emit(bytes.fromhex('f0 41 ff 04 9a f0 41 ff 4c 9a 40'))
    c.label('done');c.emit(bytes.fromhex('48 83 c4 28 5e 5b c3'))
    c.label('original');c.emit(displaced)
    c.rip(b'\xe9',base+original+len(displaced))
    return c.finish()


def decal_watch(base,memory):
    return bsp_watch(base,memory,DECAL_WATCH,DECAL_EPOCHS,0x4f9250,bytes.fromhex('48 89 5c 24 10'),bytes.fromhex('8b d9'))


def decorator_watch(base,memory):
    # The decorator builder receives its BSP index in DX, after the tag datum.
    return bsp_watch(base,memory,DECORATOR_WATCH,DECORATOR_EPOCHS,0x4963d0,bytes.fromhex('40 55 53 57 41 54'),bytes.fromhex('0f b7 da'))


def decal_lookup(base,memory):
    """Redirect only the cache builder's root lookup, not collision queries.

    Changing the public tag token violates structures.cpp's collision-context
    identity guard. This leaf lookup leaves global_structure_bsp_get unchanged.
    """
    c=_Code(memory+DECAL_LOOKUP)
    c.rip(b'\x48\x83\x3d',memory+DECAL_CANDIDATE,b'\x00');c.jump(b'\x0f\x84','original')
    c.emit(bytes.fromhex('81 f9 72 6e 63 73'));c.jump(b'\x0f\x85','bsp')
    c.rip(b'\x48\x8b\x05',memory+DECAL_CANDIDATE+24)
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','original')
    c.rip(b'\x3b\x15',memory+DECAL_CANDIDATE+32);c.jump(b'\x0f\x85','original')
    c.emit(b'\xc3')
    c.label('bsp')
    c.emit(bytes.fromhex('81 f9 70 73 62 73'));c.jump(b'\x0f\x85','original')
    c.rip(b'\x48\x8b\x05',memory+DECAL_CANDIDATE)
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','original')
    c.rip(b'\x3b\x15',memory+DECAL_CANDIDATE+8);c.jump(b'\x0f\x85','original')
    c.emit(b'\xc3')
    c.label('original');c.rip(b'\xe9',base+0x3d00f0)
    return c.finish()


def structure_callback(base, memory):
    """Verified tag resource APIs and detached scenario block staging.

    Records: opcode, result, four uint64 arguments. Allocation/copy failures
    leave the visible scenario untouched. The planner owns staging cleanup.
    """
    c = _Code(memory + STRUCTURE)
    c.emit(bytes.fromhex('53 56 48 83 ec 28'))
    c.rip(b'\x48\x8d\x1d', memory + OPERATIONS)
    c.rip(b'\x8b\x35', memory + BOX + 40)
    c.emit(bytes.fromhex('83 fe 40')); c.jump(b'\x0f\x87', 'bad')
    c.label('next')
    c.emit(bytes.fromhex('85 f6')); c.jump(b'\x0f\x84', 'ok')
    c.emit(bytes.fromhex('8b 03 48 8b 4b 08 48 8b 53 10 4c 8b 43 18 4c 8b 4b 20'))
    for op, name in ((56, 'wetness_texture'), (57, 'wetness_sample'), (REFRESH_ACTIVE_ZONE, 'refresh_active_zone'),
                     (ACTIVE_CEILING_DESIGN, 'active_ceiling_design'), (1, 'resize'), (2, 'clone'), (3, 'copy'), (4, 'string'), (5, 'areas'), (6, 'floor'), (7, 'position'),
                     (8, 'load_tag'), (9, 'reference'), (10, 'loaded_tag'), (11, 'device_query'), (12, 'attachment_query'),
                     (14, 'jump_clearance'), (15, 'climb_query'), (16, 'climb_mask'), (17, 'player_pool'),
                     (18, 'activate_zone'), (19, 'active_bsps'), (20, 'active_designers'), (21, 'patrol_pool'),
                     (22, 'spline_lengths'), (23, 'spline_intersections'), (24, 'volume_counts'), (25, 'volume_area'), (26, 'cue_ground'), (27, 'cue_query'),
                     (sapien_sky_native.REPLACE, 'replace_skies'), (sapien_sky_native.LOOKUP, 'lookup_sky'),
                     (sapien_sky_native.REKEY, 'rekey_skies'),
                     (28, 'decal_find'), (29, 'decal_create'), (30, 'decal_destroy'), (31, 'decal_retire'), (32, 'decal_bake'), (33,'copy_struct'), (34,'init_struct'), (35,'decal_candidate'), (36,'decal_source'), (37,'dispose_struct'), (38,'decorator_candidate'), (39,'world_collision'), (40,'player_control'), (41,'script_control'), (42,'decorator_floor'), (43,'flock_query'), (44,'flock_location'), (45,'flock_retire'), (46,'flock_absent'), (47,'publish_lights'), (48,'light_lookup'), (49,'performance_stop'), (50,'reference_frame_node'), (51,'world_location'), (52,'cover_query'), (53,'named_location'), (54,'object_below_reset'), (55,'spawn_influence')):
        c.emit(b'\x83\xf8' + bytes([op])); c.jump(b'\x0f\x84', name)
    c.jump(b'\xe9', 'bad')
    for name, rva in (('resize', 0x3ce100), ('clone', 0x3c7d40), ('copy', 0x3c7c00), ('copy_struct',0x3ccd10), ('init_struct',0x3d8060)):
        c.label(name); c.call(base + rva)
        c.emit(bytes.fromhex('0f b6 c0 89 43 04 85 c0')); c.jump(b'\x0f\x84', 'bad')
        c.jump(b'\xe9', 'advance')
    c.label('string'); c.call(base + 0x44d230)
    c.emit(bytes.fromhex('89 43 04 83 f8 ff')); c.jump(b'\x0f\x84', 'bad')
    c.jump(b'\xe9', 'advance')
    c.label('areas'); c.call(base + 0x244930)
    c.emit(bytes.fromhex('c7 43 04 01 00 00 00'))
    c.jump(b'\xe9', 'advance')
    # The planner guards the exact live salted instance and pool allocation.
    c.label('performance_stop'); c.call(base + 0x258ee0)
    c.emit(bytes.fromhex('c7 43 04 01 00 00 00')); c.jump(b'\xe9', 'advance')
    # Same verified world-point/vector/reference-frame/collision-result ABI
    # as Reach TagTest 1390e50. Result packs BSP and pathfinding sector.
    for name, address in (('floor',base+0x24fea0), ('world_collision',memory+WORLD_COLLISION),
                          ('player_control',memory+PLAYER_CONTROL), ('script_control',memory+SCRIPT_CONTROL),
                          ('decorator_floor',memory+DECORATOR_FLOOR), ('flock_query',memory+FLOCK_RUNTIME),
                          ('publish_lights',memory+LIGHT_CODE), ('light_lookup',base+0x10a1880),
                          ('reference_frame_node',memory+REFERENCE_FRAME_CODE), ('world_location',base+0x42f320),
                          ('cover_query',memory+COVER_QUERY), ('named_location',base+0x442990),
                          ('object_below_reset',base+0x5e8620), ('spawn_influence',base+0x828ed0),
                          ('lookup_sky', memory+SKY_LOOKUP), ('wetness_texture', base+0x52d970)):
        c.label(name);c.call(address);c.jump(b'\xe9','result')
    for name, address in (('replace_skies', memory + SKY_CODE), ('rekey_skies', memory + SKY_REKEY)):
        c.label(name); c.call(address)
        c.emit(bytes.fromhex('89 43 04 83 f8 01')); c.jump(b'\x0f\x85', 'done')
        c.jump(b'\xe9', 'advance')
    # Match Sapien's source attachment and loaded-cluster eligibility tests.
    # Result is the packed BSP/cluster in AX and eligibility in bit 16.
    c.label('flock_location');c.call(base+0x2ebec0)
    c.emit(bytes.fromhex('0f b7 c0 3c 10'));c.jump(b'\x0f\x83','result')
    c.emit(bytes.fromhex('3d 00 ff 00 00'));c.jump(b'\x0f\x83','result')
    c.emit(bytes.fromhex('66 89 44 24 20 65 48 8b 04 25 58 00 00 00'))
    c.rip(b'\x8b\x15',base+0x3f472a8)
    c.emit(bytes.fromhex('48 8b 0c d0 48 85 c9'));c.jump(b'\x0f\x84','flock_inactive')
    c.emit(bytes.fromhex('48 8b 89 a0 05 00 00 48 85 c9'));c.jump(b'\x0f\x84','flock_inactive')
    c.emit(bytes.fromhex('80 79 01 00'));c.jump(b'\x0f\x84','flock_inactive')
    c.emit(bytes.fromhex('83 79 04 00'));c.jump(b'\x0f\x84','flock_inactive')
    c.emit(bytes.fromhex('48 8d 4c 24 20'));c.call(base+0x4c22a0)
    c.emit(bytes.fromhex('0f b6 c0 c1 e0 10'));c.jump(b'\xe9','flock_location_result')
    c.label('flock_inactive');c.emit(bytes.fromhex('31 c0'))
    c.label('flock_location_result');c.emit(bytes.fromhex('0f b7 4c 24 20 0b c1'));c.jump(b'\xe9','result')
    # The transaction has already checked the salted datum and scenario row.
    # This is the native flock_delete cleanup with its immediate-delete flag.
    c.label('flock_retire')
    c.emit(bytes.fromhex('31 d2')); c.call(base+0x28d600)
    c.emit(bytes.fromhex('b8 01 00 00 00')); c.jump(b'\xe9', 'result')
    # Confirm previously inactive flocks before any retire operations, so a
    # script that just created one cannot race a structural edit.
    c.label('flock_absent'); c.emit(bytes.fromhex('ba 01 00 00 00')); c.call(memory+FLOCK_RUNTIME)
    c.rip(b'\x83\x3d',memory+FLOCK_DATA,b'\xff')
    c.jump(b'\x0f\x85', 'flock_conflict'); c.jump(b'\xe9', 'result')
    # Salt-checked object lookup, also used by the authored-object callback.
    c.label('position'); c.emit(bytes.fromhex('ba ff ff ff ff')); c.call(base + 0x108e870)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'no_position')
    c.emit(bytes.fromhex('48 8b 53 10 48 8b 48 44 48 89 0a 8b 48 4c 89 4a 08 c7 43 04 01 00 00 00'))
    c.jump(b'\xe9', 'advance')
    c.label('no_position'); c.emit(bytes.fromhex('c7 43 04 00 00 00 00'))
    c.jump(b'\xe9', 'advance')
    # scenario_load_tag(group, name): tag_load(flags=0x80), then register
    # resident resources, exactly as Sapien's cheat-drop loader does.
    # Failure is a returned NONE datum, not a partially committed edit.
    c.label('load_tag'); c.call(base + 0x434ff0);c.jump(b'\xe9','result')
    # Evaluate one vertex with the native atlas sampler and zero interpolation.
    # Arguments are the bitmap reference, a zero-index triangle, and the vertex offset.
    c.label('wetness_sample')
    c.emit(bytes.fromhex('48 89 4c 24 20 45 89 c1 49 89 d0 0f 57 c0 0f 57 c9'))
    c.call(base + 0x529f40)
    c.emit(bytes.fromhex('66 0f 7e c0')); c.jump(b'\xe9', 'result')
    # tag_reference_set on an allocator-initialized detached palette row.
    # The native string pool owns its encoded name; never use Python memory.
    c.label('reference'); c.call(base + 0x3d6630)
    c.emit(bytes.fromhex('48 8b 43 08 8b 53 20 89 50 0c c7 43 04 01 00 00 00'))
    c.jump(b'\xe9', 'advance')
    c.label('loaded_tag'); c.emit(bytes.fromhex('45 33 c0')); c.call(base + 0x3c7f50)
    c.jump(b'\xe9','result')
    c.label('device_query'); c.call(memory + DEVICE_QUERY)
    c.jump(b'\xe9', 'result')
    c.label('attachment_query'); c.call(memory + ATTACHMENT_QUERY)
    c.jump(b'\xe9', 'result')
    c.label('cue_query'); c.call(memory + CUE_QUERY)
    c.jump(b'\xe9','result')
    # Sapien's decal picker: locate(row), create(tag datum, detached row),
    # destroy(salted handle). New geometry is staged before retiring the old
    # instance; a collision/allocation failure leaves the authored blocks intact.
    c.label('decal_find'); c.call(base + 0x4fdcf0); c.jump(b'\xe9', 'result')
    c.label('decal_create'); c.call(base + 0x463dd0)
    c.emit(bytes.fromhex('48 8b 4b 08 48 8b 53 10')); c.call(base + 0x4fd7f0)
    c.emit(bytes.fromhex('89 43 04')); c.call(base + 0x463ec0); c.jump(b'\xe9', 'advance')
    c.label('decal_destroy'); c.call(base + 0x4fc1c0)
    c.emit(bytes.fromhex('c7 43 04 01 00 00 00')); c.jump(b'\xe9', 'advance')
    # Retire a guarded bounded handle vector in the same engine frame as a
    # large placement swap. Keep the outer operation count in our local slot;
    # native calls may overwrite every volatile register and shadow-space byte.
    c.label('decal_retire')
    c.emit(bytes.fromhex('48 81 fa 00 10 00 00')); c.jump(b'\x0f\x87','bad')
    c.rip(b'\x4c\x8d\x05',memory+DECAL_RETIRE)
    c.emit(bytes.fromhex('4c 39 c1')); c.jump(b'\x0f\x85','bad')
    c.emit(bytes.fromhex('89 74 24 20 8b f2'))
    c.label('decal_retire_next')
    c.emit(bytes.fromhex('85 f6')); c.jump(b'\x0f\x84','decal_retired')
    c.emit(bytes.fromhex('48 8b 43 08 8b 08 48 83 43 08 04')); c.call(base+0x4fc1c0)
    c.emit(bytes.fromhex('ff ce')); c.jump(b'\xe9','decal_retire_next')
    c.label('decal_retired'); c.emit(bytes.fromhex('8b 74 24 20 c7 43 04 01 00 00 00'))
    c.jump(b'\xe9','advance')
    # Explicit verified cache build. The caller owns source/cache staging and
    # must validate the resident BSP before requesting this destructive API.
    # Match the resource and RNG scopes used during the native zone switch.
    c.label('decal_bake')
    c.emit(bytes.fromhex('48 83 f9 10'));c.jump(b'\x0f\x83','bad')
    c.call(base+0x5daa00);c.emit(bytes.fromhex('89 44 24 20'))
    c.call(base+0x463dd0)
    c.emit(bytes.fromhex('8b 4b 08'));c.call(base+0x4f9250)
    c.emit(bytes.fromhex('0f b6 c0 89 43 04'));c.call(base+0x463ec0)
    c.emit(bytes.fromhex('48 8d 4c 24 20'));c.call(base+0x5daf90)
    c.jump(b'\xe9','advance')
    # Candidate pointer, salted BSP datum and BSP index. The isolated lookup
    # override is cleared before returning, on both success and build failure.
    # The public tag token and loaded collision context never change.
    c.label('decal_candidate')
    c.emit(bytes.fromhex('49 83 f8 10'));c.jump(b'\x0f\x83','bad')
    c.emit(bytes.fromhex('48 81 f9 00 00 01 00'));c.jump(b'\x0f\x82','bad')
    c.rip(b'\x48\x83\x3d',memory+DECAL_CANDIDATE,b'\x00');c.jump(b'\x0f\x85','bad')
    c.call(base+0x42dd80)
    c.emit(bytes.fromhex('48 8b c8 8b 53 18'));c.call(base+0x42e140)
    c.emit(bytes.fromhex('83 f8 ff'));c.jump(b'\x0f\x84','bad')
    c.emit(bytes.fromhex('3b 43 10'));c.jump(b'\x0f\x85','bad')
    c.call(base+0x5daa00);c.emit(bytes.fromhex('89 44 24 20'))
    c.call(base+0x463dd0)
    c.emit(bytes.fromhex('33 c0'))
    for at in (16,24,32):c.rip(b'\x48\x89\x05',memory+DECAL_CANDIDATE+at)
    c.emit(bytes.fromhex('48 8b 43 08'));c.rip(b'\x48\x89\x05',memory+DECAL_CANDIDATE)
    c.emit(bytes.fromhex('8b 43 10'));c.rip(b'\x89\x05',memory+DECAL_CANDIDATE+8)
    c.emit(bytes.fromhex('8b 4b 18'));c.call(base+0x4f9250)
    c.emit(bytes.fromhex('0f b6 c0 89 43 04 33 c0'));c.rip(b'\x48\x89\x05',memory+DECAL_CANDIDATE)
    c.call(base+0x463ec0)
    c.emit(bytes.fromhex('48 8d 4c 24 20'));c.call(base+0x5daf90)
    c.jump(b'\xe9','advance')
    c.label('decal_source');c.call(memory+DECAL_SOURCE);c.jump(b'\xe9','result')
    c.label('decorator_candidate');c.call(memory+DECORATOR_NATIVE);c.jump(b'\xe9','result')
    c.label('dispose_struct')
    c.call(base+0x5daa00);c.emit(bytes.fromhex('89 44 24 20'))
    c.emit(bytes.fromhex('48 8b 4b 08 48 8b 53 10 4c 8b 43 18 4c 8b 4b 20'))
    c.call(base+0x3d7780)
    c.emit(bytes.fromhex('48 8d 4c 24 20'));c.call(base+0x5daf90)
    c.emit(bytes.fromhex('c7 43 04 01 00 00 00'));c.jump(b'\xe9','advance')
    # Read-only ballistic/collision test for both ends of a jump rail. Returns
    # the six allowed jump-height classes using the loaded AI globals.
    c.label('jump_clearance'); c.call(base + 0x2073a0)
    c.jump(b'\xe9', 'result')
    c.label('climb_query'); c.call(memory + CLIMB_QUERY)
    c.jump(b'\xe9', 'result')
    c.label('climb_mask'); c.call(memory + CLIMB_MASK)
    c.jump(b'\xe9', 'result')
    # Read-only player-pool address. Verified player_set_profile (4a6820,
    # 4a5fe0): TLS 588, selected starting-profile index at player datum +1b0.
    # Returning the pointer's address lets the planner guard map/pool changes.
    c.label('player_pool')
    c.emit(bytes.fromhex('65 48 8b 04 25 58 00 00 00'))
    c.rip(b'\x8b\x15', base + 0x3f472a8)
    c.emit(bytes.fromhex('48 8b 04 d0 48 05 88 05 00 00 48 89 01 48 8b 00 48 89 41 08 c7 43 04 01 00 00 00'))
    c.jump(b'\xe9', 'advance')
    # Sapien's native zone switch also refreshes seams/PVS/fog/audibility.
    # Explicit user activation only; never run from a membership checkbox.
    c.label('activate_zone')
    # Match the native zone-state editor (4336d0): respect required/forbidden
    # designer zones. Sapien otherwise loads every designer zone by default.
    c.rip(b'\xc6\x05', base + 0x466d549, b'\x01')
    c.call(base + 0x434d90)
    c.emit(bytes.fromhex('0f b6 c0 89 43 04'))
    c.jump(b'\xe9', 'advance')
    c.label('active_bsps'); c.call(base + 0x4bb590);c.jump(b'\xe9','result')
    c.label('active_designers'); c.call(base + 0x4bb430);c.jump(b'\xe9','result')
    # Reach resolves a 32-byte design row to its shared or local reference.
    c.label('active_ceiling_design'); c.call(base + 0x42e630)
    c.emit(bytes.fromhex('48 2b 43 18')); c.jump(b'\xe9', 'result')
    # Audibility needs the BSP context established inside activation. Reuse
    # the current slot without imposing the designer restrictions of Activate.
    c.label('refresh_active_zone')
    c.rip(b'\x3b\x0d', base + 0x217ebc0); c.jump(b'\x0f\x85', 'bad')
    c.call(base + 0x434d90)
    c.emit(bytes.fromhex('0f b6 c0')); c.jump(b'\xe9', 'result')
    c.label('patrol_pool');c.call(memory+AI_POOL_QUERY);c.jump(b'\xe9','result')
    # Verified ai_hint.cpp postprocessors. The planner passes detached hint
    # blocks only; no visible block is changed before the guarded commit.
    for name, rva in (('spline_lengths', 0x204af0), ('spline_intersections', 0x203f00),
                      ('volume_counts', 0x201020), ('volume_area', 0x201120), ('cue_ground', 0x251190)):
        c.label(name); c.call(base + rva)
        c.emit(bytes.fromhex('c7 43 04 01 00 00 00')); c.jump(b'\xe9', 'advance')
    c.label('result'); c.emit(bytes.fromhex('89 43 04'))
    c.label('advance'); c.emit(bytes.fromhex('48 83 c3 28 ff ce')); c.jump(b'\xe9', 'next')
    c.label('ok'); c.emit(bytes.fromhex('33 c0 ff c0')); c.jump(b'\xe9', 'done')
    c.label('flock_conflict'); c.emit(bytes.fromhex('b8 03 00 00 00')); c.jump(b'\xe9', 'done')
    c.label('bad'); c.emit(bytes.fromhex('b8 09 00 00 00'))
    c.label('done'); c.emit(bytes.fromhex('48 83 c4 28 5e 5b c3'))
    return c.finish()


def cover_query_callback(base, memory):
    """Check twenty directional sector traces around a detached firing row."""
    c = _Code(memory + COVER_QUERY)
    # Save the private row pointer and the probe's three output pointers.
    c.emit(bytes.fromhex('48 83 ec 48 48 89 4c 24 38 48 89 54 24 20 4c 89 44 24 28 4c 89 4c 24 30'))
    c.emit(bytes.fromhex('48 83 c1 18'))
    c.call(base + 0x2e5a10)  # Validate the packed BSP/sector in this engine frame.
    c.emit(bytes.fromhex('84 c0'))
    c.jump(b'\x0f\x84', 'missing')
    c.emit(bytes.fromhex('48 8b 4c 24 38 8b 51 18 41 b8 14 00 00 00'))
    c.rip(b'\xf3\x0f\x10\x1d', base + 0x17dd1a4)  # FLT_MAX, collect every cover contact.
    c.call(base + 0x23c5d0)
    c.emit(bytes.fromhex('0f b7 c0'))
    c.jump(b'\xe9', 'done')
    c.label('missing')
    c.emit(bytes.fromhex('b8 ff ff ff ff'))
    c.label('done')
    c.emit(bytes.fromhex('48 83 c4 48 c3'))
    return c.finish()


def world_collision_callback(base,memory):
    """Read-only vector test, optional editor object mask and a salted ignore.

    The 16-byte point output is unused by this query. Its following fields hold
    ignore (+16) and include-objects (+20); raw collision data supplies world
    position even when the navigation frame would be relative to an object.
    """
    c=_Code(memory+WORLD_COLLISION)
    c.emit(bytes.fromhex('53 56 57 41 54 48 83 ec 48 48 8b d9 48 8b f2 49 8b f8 4d 8b e1'))
    c.call(base+0x463dd0)
    c.rip(b'\x48\x8b\x0d',base+0x47591c0)
    c.emit(bytes.fromhex('83 7f 14 00'));c.jump(b'\x0f\x84','flags')
    # Same all-types, both-face editor mask verified by Reach TagTest picking.
    c.emit(b'\x48\xb9'+struct.pack('<Q',0x00007fff00001809))
    c.label('flags')
    c.emit(bytes.fromhex('48 8b d3 4c 8b c6 44 8b 4f 10 c7 44 24 20 ff ff ff ff 4c 89 64 24 28 c7 44 24 30 ff ff ff ff'))
    c.call(base+0x454b60);c.emit(bytes.fromhex('88 44 24 38'))
    c.call(base+0x463ec0);c.emit(bytes.fromhex('0f b6 44 24 38 85 c0'));c.jump(b'\x0f\x85','done')
    c.emit(bytes.fromhex('41 c7 04 24 00 00 00 00'))
    c.label('done');c.emit(bytes.fromhex('48 83 c4 48 41 5c 5f 5e 5b c3'))
    return c.finish()


def decorator_floor_callback(base, memory):
    """Batch the editor picker used by Reach's native Raise and Drop commands.

    Each private row has world origin at +0, direction at +16, hit byte
    at +28 and the editor collision result at +32. No placement data is written.
    """
    c = _Code(memory + DECORATOR_FLOOR)
    c.emit(bytes.fromhex('53 56 57 48 83 ec 30 48 8b d9 8b f2 8b fe 48 85 c9'))
    c.jump(b'\x0f\x84', 'invalid')
    c.emit(bytes.fromhex('85 f6'));c.jump(b'\x0f\x84', 'invalid')
    c.emit(b'\x81\xfe' + struct.pack('<I', MAX_DECORATOR_FLOOR_RAYS));c.jump(b'\x0f\x87', 'invalid')
    c.call(base + 0x463dd0)
    c.label('next')
    c.emit(bytes.fromhex('48 8b cb 48 8d 53 10 45 33 c0 41 b9 ff ff ff ff 48 8d 43 20 48 89 44 24 20'))
    c.call(base + 0xe3280)
    c.emit(bytes.fromhex('88 43 1c 48 83 c3') + bytes([DECORATOR_FLOOR_STRIDE]) + bytes.fromhex('ff ce'))
    c.jump(b'\x0f\x85', 'next')
    c.call(base + 0x463ec0)
    c.emit(b'\x8b\xc7');c.jump(b'\xe9', 'done')
    c.label('invalid');c.emit(b'\x33\xc0')
    c.label('done');c.emit(bytes.fromhex('48 83 c4 30 5f 5e 5b c3'))
    return c.finish()


def object_callback(base, memory):
    """Resolve authored ID on the engine thread; never cache a runtime pointer.

    Verified Reach Sapien: object pool TLS 0xa48, 24-byte headers, identifier
    0x88, nullable lookup 0x108e870, native pose 0x108bf50 and scale 0x114a9a0.
    """
    c = _Code(memory + 0x800)
    c.emit(bytes.fromhex('53 48 83 ec 30'))
    c.rip(b'\x48\x8d\x1d', memory + POSE)
    c.emit(bytes.fromhex('c7 43 3c ff ff ff ff 65 48 8b 04 25 58 00 00 00'))
    c.rip(b'\x8b\x0d', base + 0x3f472a8)
    c.emit(bytes.fromhex('48 8b 04 c8 48 8b 80 48 0a 00 00 48 85 c0'))
    c.jump(b'\x0f\x84', 'missing')
    c.emit(bytes.fromhex('80 78 31 00')); c.jump(b'\x0f\x84', 'missing')
    c.emit(bytes.fromhex('48 83 78 20 18')); c.jump(b'\x0f\x85', 'missing')
    c.emit(bytes.fromhex('8b 48 44 81 f9 00 00 01 00')); c.jump(b'\x0f\x87', 'missing')
    c.emit(bytes.fromhex('4c 8b 40 50 33 d2'))
    c.label('next')
    c.emit(bytes.fromhex('3b d1')); c.jump(b'\x0f\x83', 'found')
    c.emit(bytes.fromhex('41 0f b7 00 85 c0')); c.jump(b'\x0f\x84', 'skip')
    c.emit(bytes.fromhex('4d 8b 48 10 4d 85 c9')); c.jump(b'\x0f\x84', 'skip')
    c.emit(bytes.fromhex('45 8b 91 88 00 00 00 44 3b 13')); c.jump(b'\x0f\x85', 'skip')
    c.emit(bytes.fromhex('45 0f b7 91 8e 00 00 00 66 44 3b 53 06')); c.jump(b'\x0f\x85', 'skip')
    c.emit(bytes.fromhex('80 7b 07 00')); c.jump(b'\x0f\x85', 'id_ok')
    c.emit(bytes.fromhex('45 0f b7 91 8c 00 00 00 66 44 3b 53 04')); c.jump(b'\x0f\x85', 'skip')
    c.label('id_ok')
    c.emit(bytes.fromhex('83 7b 3c ff')); c.jump(b'\x0f\x85', 'ambiguous')
    c.emit(bytes.fromhex('c1 e0 10 0b c2 89 43 3c'))
    c.label('skip'); c.emit(bytes.fromhex('49 83 c0 18 ff c2')); c.jump(b'\xe9', 'next')
    c.label('found')
    c.emit(bytes.fromhex('8b 4b 3c 83 f9 ff')); c.jump(b'\x0f\x84', 'missing')
    c.emit(bytes.fromhex('ba ff ff ff ff')); c.call(base + 0x108e870)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'missing')
    c.emit(bytes.fromhex('8b 10 3b 53 08')); c.jump(b'\x0f\x85', 'missing')
    c.emit(bytes.fromhex('83 78 14 ff')); c.jump(b'\x0f\x85', 'attached')
    c.emit(bytes.fromhex('83 7b 38 00')); c.jump(b'\x0f\x84', 'read')
    c.call(base + 0x463dd0)  # Match the native console's RNG scope.
    c.emit(bytes.fromhex('8b 4b 3c 48 8d 53 0c 4c 8d 43 18 4c 8d 4b 24'))
    c.call(base + 0x108bf50)
    c.emit(bytes.fromhex('88 44 24 28 84 c0')); c.jump(b'\x0f\x84', 'restore_rng')
    c.emit(bytes.fromhex('8b 4b 3c f3 0f 10 4b 30 45 33 c0')); c.call(base + 0x114a9a0)
    c.label('restore_rng'); c.call(base + 0x463ec0)
    c.emit(bytes.fromhex('80 7c 24 28 00')); c.jump(b'\x0f\x84', 'failed')
    c.emit(bytes.fromhex('8b 4b 3c ba ff ff ff ff')); c.call(base + 0x108e870)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'missing')
    c.label('read')
    for source, target in [(0x44 + i * 4, 0x40 + i * 4) for i in range(9)] + [(0x80, 0x64)]:
        c.emit(b'\x8b\x90' + struct.pack('<I', source) + b'\x89\x53' + bytes([target]))
    for name, status in (('ok', 1), ('missing', 5), ('attached', 6), ('ambiguous', 7), ('failed', 8)):
        c.label(name); c.emit(b'\xb8' + struct.pack('<I', status)); c.jump(b'\xe9', 'done')
    c.label('done'); c.emit(bytes.fromhex('48 83 c4 30 5b c3'))
    return c.finish()


def callback(base, memory, control, epoch):
    c = _Code(memory)
    c.emit(bytes.fromhex('48 83 ec 28'))
    c.rip(b'\x4c\x8d\x05', memory + BOX)  # R8 mailbox; reload after native calls.
    c.emit(bytes.fromhex('41 8b 00 85 c0'))
    c.jump(b'\x0f\x84', 'return')
    c.emit(bytes.fromhex('41 3b 40 04'))
    c.jump(b'\x0f\x84', 'return')
    # Native tag loading can pump editor messages. A nested update must not
    # replay the in-flight allocation/load before its acknowledgement.
    c.emit(bytes.fromhex('41 83 78 34 00')); c.jump(b'\x0f\x85', 'return')
    c.emit(bytes.fromhex('41 c7 40 34 01 00 00 00'))
    for opcode, address, compare in (
        (b'\x48\x8b\x05', base + 0x466d510, '49 3b 40 10'),
        (b'\x8b\x05', base + 0x217ebb8, '41 3b 40 18'),
        (b'\x8b\x05', epoch, '41 3b 40 1c'),
        (b'\x8b\x05', control, '41 3b 40 20'),
    ):
        c.rip(opcode, address); c.emit(bytes.fromhex(compare)); c.jump(b'\x0f\x85', 'stale')
    c.emit(bytes.fromhex('41 8b 50 0c 85 d2')); c.jump(b'\x0f\x84', 'bad')
    c.emit(b'\x81\xfa' + struct.pack('<I', MAX_ROWS)); c.jump(b'\x0f\x87', 'bad')
    c.emit(bytes.fromhex('41 81 78 30') + struct.pack('<I', MAX_PLACEMENTS)); c.jump(b'\x0f\x87', 'bad')
    c.emit(bytes.fromhex('41 81 78 38 80 00 00 00')); c.jump(b'\x0f\x87', 'bad')
    c.emit(bytes.fromhex('4d 8d 48 40'))
    c.label('check_row')
    c.emit(bytes.fromhex('4d 8b 11 49 81 fa 00 00 01 00')); c.jump(b'\x0f\x82', 'bad')
    c.emit(bytes.fromhex('41 8b 49 08 85 c9')); c.jump(b'\x0f\x84', 'bad')
    c.jump(b'\x0f\x88','bulk')
    c.emit(bytes.fromhex('83 f9 40')); c.jump(b'\x0f\x87', 'bad')
    c.emit(bytes.fromhex('45 33 db'))
    c.label('check_byte')
    c.emit(bytes.fromhex('43 8a 04 1a 43 3a 44 19 10')); c.jump(b'\x0f\x85', 'conflict')
    c.emit(bytes.fromhex('41 ff c3 44 3b d9')); c.jump(b'\x0f\x82', 'check_byte')
    c.jump(b'\xe9','checked')
    c.label('bulk')
    # Long read-only guards compare against a private, pinned snapshot. Never
    # accept the flag on a write row. All comparisons still precede every op.
    c.emit(bytes.fromhex('81 e1 ff ff ff 7f 85 c9'));c.jump(b'\x0f\x84','bad')
    c.emit(bytes.fromhex('81 f9 00 00 00 01'));c.jump(b'\x0f\x87','bad')
    c.emit(bytes.fromhex('41 83 79 0c 00'));c.jump(b'\x0f\x85','bad')
    c.emit(bytes.fromhex('4d 8b 59 10 49 81 fb 00 00 01 00'));c.jump(b'\x0f\x82','bad')
    c.label('bulk_words');c.emit(bytes.fromhex('83 f9 08'));c.jump(b'\x0f\x82','bulk_tail')
    c.emit(bytes.fromhex('49 8b 02 49 3b 03'));c.jump(b'\x0f\x85','conflict')
    c.emit(bytes.fromhex('49 83 c2 08 49 83 c3 08 83 e9 08'));c.jump(b'\xe9','bulk_words')
    c.label('bulk_tail');c.emit(bytes.fromhex('85 c9'));c.jump(b'\x0f\x84','checked')
    c.label('bulk_byte');c.emit(bytes.fromhex('41 8a 02 41 3a 03'));c.jump(b'\x0f\x85','conflict')
    c.emit(bytes.fromhex('49 ff c2 49 ff c3 ff c9'));c.jump(b'\x0f\x85','bulk_byte')
    c.label('checked')
    c.emit(b'\x49\x81\xc1' + struct.pack('<I', STRIDE))
    c.emit(bytes.fromhex('ff ca')); c.jump(b'\x0f\x85', 'check_row')
    c.emit(bytes.fromhex('41 83 78 28 00')); c.jump(b'\x0f\x84', 'object')
    c.call(memory + STRUCTURE)
    c.rip(b'\x4c\x8d\x05', memory + BOX)
    c.emit(bytes.fromhex('83 f8 01')); c.jump(b'\x0f\x85', 'publish')
    c.label('object')
    c.emit(bytes.fromhex('41 83 78 24 00')); c.jump(b'\x0f\x84', 'write')
    c.call(memory + 0x800)
    c.rip(b'\x4c\x8d\x05', memory + BOX)
    c.emit(bytes.fromhex('83 f8 01')); c.jump(b'\x0f\x85', 'publish')
    c.label('write')
    c.emit(bytes.fromhex('41 f7 40 2c 00 10 00 00'));c.jump(b'\x0f\x84','hint_before_done')
    c.emit(bytes.fromhex('33 c9'));c.call(memory+HINT_STATE)
    c.rip(b'\x4c\x8d\x05',memory+BOX)
    c.emit(bytes.fromhex('83 f8 01'));c.jump(b'\x0f\x85','publish')
    c.label('hint_before_done')
    c.emit(bytes.fromhex('41 f6 40 2c 10')); c.jump(b'\x0f\x84', 'ai_before')
    c.emit(bytes.fromhex('33 c9')); c.call(memory + LIFECYCLE)
    c.rip(b'\x4c\x8d\x05', memory + BOX)
    c.label('ai_before')
    c.emit(bytes.fromhex('41 f7 40 2c 00 04 00 00'));c.jump(b'\x0f\x84','objective_before_done')
    c.emit(bytes.fromhex('33 c9'));c.call(memory+OBJECTIVE_STATE)
    c.rip(b'\x4c\x8d\x05',memory+BOX)
    c.label('objective_before_done')
    c.emit(bytes.fromhex('41 f7 40 2c 00 02 00 00'));c.jump(b'\x0f\x84','ai_reset_before')
    c.emit(bytes.fromhex('33 c9'));c.call(memory+AI_SLOTS)
    c.rip(b'\x4c\x8d\x05',memory+BOX)
    c.label('ai_reset_before')
    # Explicit legacy rebuild requests retain the reset path. Live authoring
    # writers use targeted lifecycle/cache updates instead.
    c.emit(bytes.fromhex('41 f6 40 2c 02')); c.jump(b'\x0f\x84', 'write_values')
    c.call(base + 0x463dd0)
    c.call(base + 0x21a9a0)
    c.call(base + 0x463ec0)
    c.rip(b'\x4c\x8d\x05', memory + BOX)
    c.label('write_values')
    c.emit(bytes.fromhex('41 f7 40 2c 00 08 00 00'));c.jump(b'\x0f\x84','navigation_before_done')
    c.call(memory+NAVIGATION_REPLAN)
    c.rip(b'\x4c\x8d\x05',memory+BOX)
    c.label('navigation_before_done')
    c.emit(bytes.fromhex('41 f6 40 2c 80')); c.jump(b'\x0f\x84', 'patrol_before_done')
    c.emit(bytes.fromhex('33 c9')); c.call(memory + PATROLS)
    c.rip(b'\x4c\x8d\x05', memory + BOX)
    c.label('patrol_before_done')
    c.emit(bytes.fromhex('41 8b 50 0c 4d 8d 48 40'))
    c.label('write_row')
    c.emit(bytes.fromhex('41 83 79 0c 00')); c.jump(b'\x0f\x84', 'next_row')
    c.emit(bytes.fromhex('4d 8b 11 41 8b 49 08 45 33 db'))
    c.label('write_byte')
    c.emit(bytes.fromhex('43 8a 44 19 50 43 88 04 1a 41 ff c3 44 3b d9'))
    c.jump(b'\x0f\x82', 'write_byte')
    c.label('next_row')
    c.emit(b'\x49\x81\xc1' + struct.pack('<I', STRIDE))
    c.emit(bytes.fromhex('ff ca')); c.jump(b'\x0f\x85', 'write_row')
    c.emit(bytes.fromhex('41 f7 40 2c 00 40 00 00')); c.jump(b'\x0f\x84', 'frames_done')
    c.emit(bytes.fromhex('49 8b 48 10'))
    c.rip(b'\x8b\x15', memory + REFERENCE_FRAME_REQUEST)
    c.rip(b'\x44\x8b\x05', memory + REFERENCE_FRAME_REQUEST + 4)
    c.call(memory + REFERENCE_FRAME_APPEND)
    c.rip(b'\x4c\x8d\x05', memory + BOX)
    c.label('frames_done')
    c.emit(bytes.fromhex('41 f7 40 2c 00 20 00 00')); c.jump(b'\x0f\x84', 'flock_routes_done')
    c.call(memory+FLOCK_ROUTE_CODE)
    c.rip(b'\x4c\x8d\x05', memory+BOX)
    c.label('flock_routes_done')
    c.emit(bytes.fromhex('41 f7 40 2c 00 10 00 00'));c.jump(b'\x0f\x84','hint_after_done')
    c.emit(bytes.fromhex('b9 01 00 00 00'));c.call(memory+HINT_STATE)
    c.rip(b'\x4c\x8d\x05',memory+BOX)
    c.label('hint_after_done')
    c.emit(bytes.fromhex('41 f7 40 2c 00 01 00 00'));c.jump(b'\x0f\x84','cues_done')
    c.call(memory+CUES)
    c.rip(b'\x4c\x8d\x05',memory+BOX)
    c.emit(bytes.fromhex('83 f8 01'));c.jump(b'\x0f\x85','publish')
    c.label('cues_done')
    c.emit(bytes.fromhex('41 83 78 38 00')); c.jump(b'\x0f\x84', 'placements_after')
    c.call(memory + DEVICES)
    c.rip(b'\x4c\x8d\x05', memory + BOX)
    c.label('placements_after')
    c.emit(bytes.fromhex('41 f6 40 2c 10')); c.jump(b'\x0f\x84', 'ai_after')
    c.emit(bytes.fromhex('b9 01 00 00 00')); c.call(memory + LIFECYCLE)
    c.rip(b'\x4c\x8d\x05', memory + BOX)
    c.label('ai_after')
    c.emit(bytes.fromhex('41 f7 40 2c 00 04 00 00'));c.jump(b'\x0f\x84','objective_after_done')
    c.emit(bytes.fromhex('b9 01 00 00 00'));c.call(memory+OBJECTIVE_STATE)
    c.rip(b'\x4c\x8d\x05',memory+BOX)
    c.label('objective_after_done')
    c.emit(bytes.fromhex('41 f7 40 2c 00 02 00 00'));c.jump(b'\x0f\x84','ai_reset_after')
    c.emit(bytes.fromhex('b9 01 00 00 00'));c.call(memory+AI_SLOTS)
    c.rip(b'\x4c\x8d\x05',memory+BOX)
    c.label('ai_reset_after')
    c.emit(bytes.fromhex('41 f6 40 2c 01')); c.jump(b'\x0f\x84', 'navigation')
    c.call(base + 0x463dd0)
    c.call(base + 0x21a9a0)  # Sapien objective/task block-change notifications.
    c.call(base + 0x463ec0)
    c.rip(b'\x4c\x8d\x05', memory + BOX)
    c.label('navigation')
    c.emit(bytes.fromhex('41 f6 40 2c 80')); c.jump(b'\x0f\x84', 'patrol_after_done')
    c.emit(bytes.fromhex('b9 01 00 00 00')); c.call(memory + PATROLS)
    c.rip(b'\x4c\x8d\x05', memory + BOX)
    c.label('patrol_after_done')
    c.emit(bytes.fromhex('41 f6 40 2c 04')); c.jump(b'\x0f\x84', 'triggers')
    c.call(memory + NAVIGATION)
    c.rip(b'\x4c\x8d\x05', memory + BOX)
    c.label('triggers')
    # Reach Sapien scenario_trigger_volumes postprocess(datum, false):
    # triangulate sectors, rebuild named kill/safe/zone-switch tables and MOPP.
    # Runs after all trigger/reference writes, before the engine resumes.
    c.emit(bytes.fromhex('41 f6 40 2c 08')); c.jump(b'\x0f\x84', 'zone_set')
    c.emit(bytes.fromhex('41 8b 48 18 33 d2')); c.call(base + 0x447280)
    c.rip(b'\x4c\x8d\x05', memory + BOX)
    c.label('zone_set')
    # Sapien's designer editor (1cf090) rebuilds the zone-resource catalog
    # before switching masks. New designer slots otherwise hit the native
    # visited-designer-zones assertion during activation.
    c.emit(bytes.fromhex('41 f6 40 2c 40')); c.jump(b'\x0f\x84', 'activate_set')
    c.call(base + 0x434280)
    c.rip(b'\x4c\x8d\x05', memory + BOX)
    c.label('activate_set')
    c.emit(bytes.fromhex('41 f6 40 2c 20')); c.jump(b'\x0f\x84', 'ok')
    c.rip(b'\xc6\x05', base + 0x466d549, b'\x01')
    c.emit(bytes.fromhex('41 8b 48 3c')); c.call(base + 0x434d90)
    c.rip(b'\x4c\x8d\x05', memory + BOX)
    for name, status in (('ok', 1), ('stale', 2), ('conflict', 3), ('bad', 4)):
        c.label(name); c.emit(b'\xb8' + struct.pack('<I', status)); c.jump(b'\xe9', 'publish')
    c.label('publish')
    c.emit(bytes.fromhex('41 c7 40 34 00 00 00 00'))
    c.emit(bytes.fromhex('41 89 40 08 41 8b 00 41 89 40 04'))
    c.label('return'); c.emit(bytes.fromhex('48 83 c4 28 c3'))
    return c.finish()


def install(process):
    if process.image.build.sha256 != SHA256:
        return
    start = (process.base + process.image.size + 0xffff) & ~0xffff
    for address in range(start, start + 0x4000000, 0x10000):
        memory = process.k.VirtualAllocEx(process.h, address, EXCHANGE_SIZE, 0x3000, 4)
        if memory:
            break
    else:
        raise OSError('Cannot allocate Sapien authoring exchange')
    from .dropped_object_native import CONTEXT
    code = callback(process.base, memory, process.state, process._model_memory + CONTEXT + 12)
    pose = object_callback(process.base, memory)
    if len(code) > 0x800 or len(pose) > 0x800:
        raise ValueError('Sapien authoring callback exceeds its allocation')
    process.write(memory, code)
    process.write(memory + 0x800, pose)
    structure = structure_callback(process.base, memory)
    navigation = navigation_callback(process.base, memory)
    if len(structure) > CLIMB_QUERY-STRUCTURE or len(navigation) > 0x1000:
        raise ValueError('Sapien navigation callback exceeds its allocation')
    process.write(memory + STRUCTURE, structure)
    patrols = patrol_callback(process.base, memory)
    if len(patrols) > 0x400:raise ValueError('Sapien patrol callback exceeds its allocation')
    process.write(memory + PATROLS, patrols)
    process.write(memory + NAVIGATION, navigation)
    records = list(getattr(process, '_object_unwind_records', ()))
    for offset, body, info in ((0, code, '01 04 01 00 04 42 00 00'),
                                (0x800, pose, '01 05 02 00 05 52 01 30')):
        unwind = memory + SCRATCH + 0xf00 + offset // 0x80
        process.write(unwind, bytes.fromhex(info))
        records.append((memory + offset - process.base, memory + offset + len(body) - process.base, unwind - process.base))
    process._object_unwind_records = records
    unwind = memory + SCRATCH + 0xf20
    process.write(unwind, bytes.fromhex('01 06 03 00 06 42 02 60 01 30 00 00'))
    records.append((memory + STRUCTURE - process.base, memory + STRUCTURE + len(structure) - process.base, unwind - process.base))
    body=world_collision_callback(process.base,memory)
    if len(body)>FLOCK_ROUTE_CODE-WORLD_COLLISION:raise ValueError('Sapien world collision callback exceeds its allocation')
    process.write(memory+WORLD_COLLISION,body);unwind=memory+SCRATCH+0xf40
    process.write(unwind,bytes.fromhex('01 09 05 00 09 82 05 c0 03 70 02 60 01 30 00 00'))
    records.append((memory+WORLD_COLLISION-process.base,memory+WORLD_COLLISION+len(body)-process.base,unwind-process.base))
    unwind = memory + SCRATCH + 0xf30
    process.write(unwind, bytes.fromhex('01 0b 06 00 0b 32 07 d0 05 c0 03 70 02 60 01 30'))
    records.append((memory + NAVIGATION - process.base, memory + NAVIGATION + len(navigation) - process.base, unwind - process.base))
    unwind = memory + SCRATCH + 0xfb0
    process.write(unwind, bytes.fromhex('01 07 04 00 07 92 03 70 02 60 01 30'))
    records.append((memory + PATROLS - process.base, memory + PATROLS + len(patrols) - process.base, unwind - process.base))
    lifecycle = lifecycle_callback(process.base, memory)
    if len(lifecycle) > 0x400: raise ValueError('Sapien lifecycle callback exceeds its allocation')
    process.write(memory + LIFECYCLE, lifecycle)
    unwind = memory + SCRATCH + 0xf50
    process.write(unwind, bytes.fromhex('01 07 04 00 07 52 03 70 02 60 01 30'))
    records.append((memory + LIFECYCLE - process.base, memory + LIFECYCLE + len(lifecycle) - process.base, unwind - process.base))
    for offset, body, info, at in (
            (DEVICES, devices_callback(process.base, memory), '01 07 04 00 07 32 03 70 02 60 01 30', 0xf60),
            (DEVICE_QUERY, device_query_callback(process.base, memory), '01 06 03 00 06 42 02 60 01 30 00 00', 0xf70),
            (ATTACHMENT_QUERY, attachment_query_callback(process.base, memory), '01 06 03 00 06 42 02 60 01 30 00 00', 0xf80),
            (CLIMB_QUERY, climb_query_callback(process.base, memory), '01 04 01 00 04 62 00 00', 0xf90),
            (CLIMB_MASK, climb_mask_callback(process.base, memory), '01 06 03 00 06 42 02 60 01 30 00 00', 0xfa0)):
        capacity = CLIMB_MASK - CLIMB_QUERY if offset == CLIMB_QUERY else 0x200
        if len(body) > capacity: raise ValueError('Sapien query callback exceeds its allocation')
        process.write(memory + offset, body)
        unwind = memory + SCRATCH + at
        process.write(unwind, bytes.fromhex(info))
        records.append((memory + offset - process.base, memory + offset + len(body) - process.base, unwind - process.base))
    process.protect(memory + LIFECYCLE, 0x1000, 0x20)
    from . import sapien_cue_native
    for offset,body,info,at in (
            (CUES,sapien_cue_native.commit(process.base,memory,CUES,CUE_QUERY,CUE_DATA,CUE_LIFECYCLE),'01 07 04 00 07 32 03 70 02 60 01 30',0xfc0),
            (CUE_QUERY,sapien_cue_native.query(process.base,memory,CUE_QUERY),'01 0b 06 00 0b b2 07 d0 05 c0 03 70 02 60 01 30',0xfd0),
            (CUE_LIFECYCLE,sapien_cue_native.lifecycle(process.base,memory,CUE_LIFECYCLE,CUE_QUERY,CUE_DATA),'01 05 02 00 05 52 01 30',0xfe0)):
        if len(body)>0x400:raise ValueError('Sapien cue callback exceeds its allocation')
        process.write(memory+offset,body);unwind=memory+SCRATCH+at;process.write(unwind,bytes.fromhex(info))
        records.append((memory+offset-process.base,memory+offset+len(body)-process.base,unwind-process.base))
    process.protect(memory+CUES,0x1000,0x20)
    from . import sapien_ai_native
    body=sapien_ai_native.lifecycle(process.base,memory,AI_SLOTS,AI_SLOT_DATA)
    if len(body)>0x400:raise ValueError('Sapien AI lifecycle exceeds its allocation')
    process.write(memory+AI_SLOTS,body)
    process.write(memory+AI_POOL_QUERY,sapien_ai_native.pool_query(process.base,memory,AI_POOL_QUERY))
    unwind=memory+SCRATCH+0xff0
    process.write(unwind,bytes.fromhex('01 0b 06 00 0b 32 07 d0 05 c0 03 70 02 60 01 30'))
    records.append((memory+AI_SLOTS-process.base,memory+AI_SLOTS+len(body)-process.base,unwind-process.base))
    process.protect(memory+AI_SLOTS,0x1000,0x20)
    process.check(process.k.FlushInstructionCache(process.h,memory+AI_SLOTS,0x1000))
    from . import sapien_objective_native
    body=sapien_objective_native.lifecycle(process.base,memory,OBJECTIVE_STATE,OBJECTIVE_DATA,OBJECTIVE_SNAPSHOT)
    if len(body)>0x800:raise ValueError('Objective state callback exceeds its allocation')
    process.write(memory+OBJECTIVE_STATE,body)
    replan=sapien_objective_native.navigation_replan(process.base,memory,NAVIGATION_REPLAN)
    if len(replan)>0x800:raise ValueError('Navigation replanning exceeds its allocation')
    process.write(memory+NAVIGATION_REPLAN,replan)
    unwind=memory+OBJECTIVE_DATA+0xff00
    process.write(unwind,bytes.fromhex('01 0f 08 00 0f 72 0b f0 09 e0 07 d0 05 c0 03 70 02 60 01 30'))
    records.append((memory+OBJECTIVE_STATE-process.base,memory+OBJECTIVE_STATE+len(body)-process.base,unwind-process.base))
    unwind+=0x20;process.write(unwind,bytes.fromhex('01 07 04 00 07 72 03 70 02 60 01 30'))
    records.append((memory+NAVIGATION_REPLAN-process.base,memory+NAVIGATION_REPLAN+len(replan)-process.base,unwind-process.base))
    process.protect(memory+OBJECTIVE_STATE,0x1000,0x20)
    process.check(process.k.FlushInstructionCache(process.h,memory+OBJECTIVE_STATE,0x1000))
    from . import sapien_hint_native
    body=sapien_hint_native.refresh(process.base,memory,HINT_STATE,HINT_DATA)
    if len(body)>0x1000:raise ValueError('Hint refresh exceeds its allocation')
    process.write(memory+HINT_STATE,body)
    unwind=memory+HINT_DATA+0xf00
    process.write(unwind,bytes.fromhex('01 0f 08 00 0f b2 0b f0 09 e0 07 d0 05 c0 03 70 02 60 01 30'))
    records.append((memory+HINT_STATE-process.base,memory+HINT_STATE+len(body)-process.base,unwind-process.base))
    process.protect(memory+HINT_STATE,0x1000,0x20)
    process.check(process.k.FlushInstructionCache(process.h,memory+HINT_STATE,0x1000))
    process.check(process.k.FlushInstructionCache(process.h,memory+CUES,0x1000))
    process.check(process.k.FlushInstructionCache(process.h, memory + LIFECYCLE, 0x1000))
    process.protect(memory, 0x1000, 0x20)
    process.protect(memory + STRUCTURE, STRUCTURE_CODE_SIZE, 0x20)
    process.protect(memory + NAVIGATION, 0x1000, 0x20)
    process.check(process.k.FlushInstructionCache(process.h, memory, 0x1000))
    process.check(process.k.FlushInstructionCache(process.h, memory + STRUCTURE, STRUCTURE_CODE_SIZE))
    process.check(process.k.FlushInstructionCache(process.h, memory + NAVIGATION, 0x1000))
    watch=decal_watch(process.base,memory)
    if len(watch)>0x100:raise ValueError('Sapien decal generation watch exceeds its allocation')
    process.write(memory+DECAL_WATCH,watch)
    unwind=memory+DECAL_EPOCHS+0xf20
    process.write(unwind,bytes.fromhex('01 06 03 00 06 42 02 60 01 30 00 00'))
    records.append((memory+DECAL_WATCH-process.base,memory+DECAL_WATCH+len(watch)-10-process.base,unwind-process.base))
    process.protect(memory+DECAL_WATCH,0x1000,0x20)
    process.check(process.k.FlushInstructionCache(process.h,memory+DECAL_WATCH,0x1000))
    site=process.base+0x4f9250
    process.patch(site,bytes.fromhex('48 89 5c 24 10'),b'\xe9'+struct.pack('<i',memory+DECAL_WATCH-site-5))
    lookup=decal_lookup(process.base,memory)
    if len(lookup)>0x100:raise ValueError('Sapien decal lookup exceeds its allocation')
    writable=process.protect(memory+DECAL_LOOKUP,len(lookup),0x40)
    try:process.write(memory+DECAL_LOOKUP,lookup)
    finally:process.protect(memory+DECAL_LOOKUP,len(lookup),writable)
    process.check(process.k.FlushInstructionCache(process.h,memory+DECAL_LOOKUP,len(lookup)))
    site=process.base+0x4f92ba
    process.patch(site,b'\xe8'+struct.pack('<i',process.base+0x3d00f0-site-5),b'\xe8'+struct.pack('<i',memory+DECAL_LOOKUP-site-5))
    from . import sapien_decal_native as decals
    extra=((DECAL_COLLISION,decals.collision_context(process.base,memory,DECAL_COLLISION,DECAL_CANDIDATE),0x100),
           (DECAL_SCENARIO,decals.scenario_root(process.base,memory,DECAL_SCENARIO,DECAL_CANDIDATE),0x100),
           (DECAL_NOOP,b'\xc3',0x100),
           (DECAL_SOURCE,decals.source_candidate(process.base,memory,DECAL_SOURCE,DECAL_CANDIDATE,DECAL_REQUEST,DECAL_COLLECTOR),0xb00))
    writable=process.protect(memory+DECAL_WATCH,0x1000,0x40)
    try:
        for at,body,limit in extra:
            if len(body)>limit:raise ValueError('Sapien detached decal helper exceeds its allocation')
            process.write(memory+at,body)
    finally:process.protect(memory+DECAL_WATCH,0x1000,writable)
    process.check(process.k.FlushInstructionCache(process.h,memory+DECAL_WATCH,0x1000))
    body=extra[-1][1];unwind=memory+DECAL_EPOCHS+0xf00
    process.write(unwind,bytes.fromhex('01 06 03 00 06 62 02 60 01 30 00 00'))
    records.append((memory+DECAL_SOURCE-process.base,memory+DECAL_SOURCE+len(body)-process.base,unwind-process.base))
    process.write(memory+DECAL_COLLECTOR,struct.pack('<Q',memory+DECAL_COLLECTOR+0x20))
    process.write(memory+DECAL_COLLECTOR+0x30,struct.pack('<Q',memory+DECAL_NOOP))
    for rva,original,target in ((0x4f9e0d,0x3d00f0,DECAL_LOOKUP),(0x4f9e2b,0x3d00f0,DECAL_LOOKUP),
                                (0x4f9fd6,0x44e030,DECAL_COLLISION),(0x4fb786,0x44e030,DECAL_COLLISION),
                                (0x4fb7df,0x44e030,DECAL_COLLISION),(0x4f94f6,0x42dd80,DECAL_SCENARIO),
                                (0x496429,0x3d00f0,DECAL_LOOKUP),(0x496a9b,0x44e030,DECAL_COLLISION),
                                (0x496b4c,0x44e030,DECAL_COLLISION),(0xb1c71a,0x3d00f0,DECAL_LOOKUP),
                                (0xb1c9f0,0x3d00f0,DECAL_LOOKUP)):
        site=process.base+rva
        process.patch(site,b'\xe8'+struct.pack('<i',original-rva-5),b'\xe8'+struct.pack('<i',memory+target-site-5))
    from . import sapien_decorator_native as decorators
    body=decorators.candidate(process.base,memory,DECORATOR_NATIVE,DECAL_CANDIDATE,DECAL_REQUEST)
    if len(body)>0x800:raise ValueError('Sapien decorator builder exceeds its allocation')
    process.write(memory+DECORATOR_NATIVE,body)
    watch=decorator_watch(process.base,memory)
    if len(watch)>0x800:raise ValueError('Sapien decorator watch exceeds its allocation')
    process.write(memory+DECORATOR_WATCH,watch)
    process.protect(memory+DECORATOR_NATIVE,0x1000,0x20)
    process.check(process.k.FlushInstructionCache(process.h,memory+DECORATOR_NATIVE,0x1000))
    unwind=memory+DECAL_EPOCHS+0xf40
    process.write(unwind,bytes.fromhex('01 05 02 00 05 52 01 30'))
    records.append((memory+DECORATOR_NATIVE-process.base,memory+DECORATOR_NATIVE+len(body)-process.base,unwind-process.base))
    unwind+=0x20
    process.write(unwind,bytes.fromhex('01 06 03 00 06 42 02 60 01 30 00 00'))
    records.append((memory+DECORATOR_WATCH-process.base,memory+DECORATOR_WATCH+len(watch)-11-process.base,unwind-process.base))
    site=process.base+0x4963d0
    process.patch(site,bytes.fromhex('40 55 53 57 41 54'),b'\xe9'+struct.pack('<i',memory+DECORATOR_WATCH-site-5)+b'\x90')
    process.sapien_sync_callback, process.sapien_sync_box = memory, memory + BOX
    from . import sapien_play
    body=sapien_play.callback(process.base,memory+PLAYER_CONTROL)
    if len(body)>0x1000:raise ValueError('Sapien player callback exceeds its allocation')
    process.write(memory+PLAYER_CONTROL,body)
    unwind=memory+DECORATOR_EPOCHS+0xf00
    process.write(unwind,bytes.fromhex('01 05 02 00 05 92 01 30'))
    records.append((memory+PLAYER_CONTROL-process.base,memory+PLAYER_CONTROL+len(body)-process.base,unwind-process.base))
    process.protect(memory+PLAYER_CONTROL,0x1000,0x20)
    process.check(process.k.FlushInstructionCache(process.h,memory+PLAYER_CONTROL,0x1000))
    from . import sapien_script_native
    body=sapien_script_native.callback(process.base,memory+SCRIPT_CONTROL)
    process.write(memory+SCRIPT_CONTROL,body)
    unwind=memory+SCRIPT_DATA+0xf00
    process.write(unwind,bytes.fromhex('01 05 02 00 05 32 01 30'))
    records.append((memory+SCRIPT_CONTROL-process.base,memory+SCRIPT_CONTROL+len(body)-process.base,unwind-process.base))
    body=sapien_script_native.timer_callback(process.base,memory+SCRIPT_TIMER,memory+SCRIPT_CONTROL,memory+SCRIPT_REQUEST)
    process.write(memory+SCRIPT_TIMER,body)
    unwind+=0x20;process.write(unwind,bytes.fromhex('01 04 01 00 04 42 00 00'))
    records.append((memory+SCRIPT_TIMER-process.base,memory+SCRIPT_TIMER+len(body)-process.base,unwind-process.base))
    body=sapien_script_native.window_callback(memory+SCRIPT_WINDOW,memory+SCRIPT_TIMER,memory+SCRIPT_REQUEST,memory+SCRIPT_WNDPROC)
    process.write(memory+SCRIPT_WINDOW,body)
    # The ordinary-message branch is a leaf tail-call. The private command's
    # sub rsp,28 follows its 12-byte dispatch prefix.
    unwind+=0x20;process.write(unwind,bytes.fromhex('01 10 01 00 10 42 00 00'))
    records.append((memory+SCRIPT_WINDOW-process.base,memory+SCRIPT_WINDOW+len(body)-process.base,unwind-process.base))
    body=sapien_script_native.ai_reset_callback(process.base,memory+SCRIPT_AI_RESET,memory+SCRIPT_PRESERVE_AI)
    process.write(memory+SCRIPT_AI_RESET,body)
    # Leaf callback: either return or tail-call the unmodified AI reset.
    unwind+=0x20;process.write(unwind,bytes.fromhex('01 00 00 00'))
    records.append((memory+SCRIPT_AI_RESET-process.base,memory+SCRIPT_AI_RESET+len(body)-process.base,unwind-process.base))
    process.protect(memory+SCRIPT_CONTROL,0x1000,0x20)
    process.check(process.k.FlushInstructionCache(process.h,memory+SCRIPT_CONTROL,0x1000))
    body=decorator_floor_callback(process.base,memory)
    if len(body)>0x200:raise ValueError('Sapien decorator floor callback exceeds its allocation')
    process.write(memory+DECORATOR_FLOOR,body)
    unwind=memory+DECORATOR_FLOOR+0x200
    process.write(unwind,bytes.fromhex('01 07 04 00 07 52 03 70 02 60 01 30'))
    records.append((memory+DECORATOR_FLOOR-process.base,memory+DECORATOR_FLOOR+len(body)-process.base,unwind-process.base))
    process.protect(memory+DECORATOR_FLOOR,0x1000,0x20)
    process.check(process.k.FlushInstructionCache(process.h,memory+DECORATOR_FLOOR,0x1000))
    body = sapien_flock_native.query(process.base, memory+FLOCK_RUNTIME, memory+FLOCK_DATA)
    if len(body) > 0x500:raise ValueError('Sapien flock query exceeds its allocation')
    process.write(memory+FLOCK_RUNTIME, body)
    unwind = memory+FLOCK_RUNTIME+0x500
    process.write(unwind, sapien_flock_native.UNWIND)
    records.append((memory+FLOCK_RUNTIME-process.base,memory+FLOCK_RUNTIME+len(body)-process.base,unwind-process.base))
    body = sapien_flock_native.assign_routes(process.base, memory+FLOCK_ROUTE_CODE, memory+FLOCK_ROUTE_DATA)
    unwind = memory+FLOCK_ROUTE_CODE+0x300
    if len(body) > 0x300:raise ValueError('Sapien flock route callback exceeds its allocation')
    process.write(memory+FLOCK_ROUTE_CODE, body)
    process.write(unwind, sapien_flock_native.ROUTE_UNWIND)
    records.append((memory+FLOCK_ROUTE_CODE-process.base,memory+FLOCK_ROUTE_CODE+len(body)-process.base,unwind-process.base))
    process.protect(memory+FLOCK_RUNTIME,0x1000,0x20)
    process.check(process.k.FlushInstructionCache(process.h,memory+FLOCK_RUNTIME,0x1000))
    start = memory + LIGHT_CODE
    body = sapien_light_native.publish(process.base,start,memory+LIGHT_DATA)
    unwind = start + 0x800
    if len(body) >= 0x800: raise ValueError('Sapien light callback exceeds its allocation')
    process.write(start,body)
    process.write(unwind,sapien_light_native.UNWIND)
    records.append((start-process.base,start+len(body)-process.base,unwind-process.base))
    process.protect(start,0x1000,0x20)
    process.check(process.k.FlushInstructionCache(process.h,start,0x1000))
    from . import sapien_reference_frames
    for offset, factory in ((REFERENCE_FRAME_CODE, sapien_reference_frames.node_callback),
                            (REFERENCE_FRAME_APPEND, sapien_reference_frames.append_callback)):
        start = memory + offset
        body = factory(process.base, start)
        unwind = start + 0x400
        if len(body) >= 0x400: raise ValueError('Sapien reference-frame callback exceeds its allocation')
        process.write(start, body)
        process.write(unwind, sapien_reference_frames.UNWIND)
        records.append((start-process.base, start+len(body)-process.base, unwind-process.base))
    process.protect(memory + REFERENCE_FRAME_CODE, 0x1000, 0x20)
    process.check(process.k.FlushInstructionCache(process.h, memory + REFERENCE_FRAME_CODE, 0x1000))
    start = memory + COVER_QUERY
    body = cover_query_callback(process.base, memory)
    unwind = start + 0x400
    if len(body) >= 0x400:
        raise ValueError('Sapien cover query exceeds its allocation')
    process.write(start, body)
    process.write(unwind, bytes.fromhex('01 04 01 00 04 82 00 00'))
    records.append((start-process.base, start+len(body)-process.base, unwind-process.base))
    process.protect(start, 0x1000, 0x20)
    process.check(process.k.FlushInstructionCache(process.h, start, 0x1000))
    sky_start, sky_lookup = memory + SKY_CODE, memory + SKY_LOOKUP
    sky_rekey = memory + SKY_REKEY
    for address, body, info, limit in (
        (sky_start, sapien_sky_native.replace_callback(process.base, sky_start, sky_lookup),
         sapien_sky_native.REPLACE_UNWIND, sky_rekey),
        (sky_rekey, sapien_sky_native.rekey_callback(process.base, sky_rekey, sky_lookup),
         sapien_sky_native.REKEY_UNWIND, sky_start + 0x400),
        (sky_lookup, sapien_sky_native.lookup_callback(process.base, sky_lookup),
         sapien_sky_native.LOOKUP_UNWIND, sky_lookup + 0x400),
    ):
        unwind = address + 0x400
        if address + len(body) > limit:
            raise ValueError('Sapien sky callback exceeds its allocation')
        process.write(address, body)
        process.write(unwind, info)
        records.append((address-process.base, address+len(body)-process.base, unwind-process.base))
    process.protect(sky_start, 0x1000, 0x20)
    process.check(process.k.FlushInstructionCache(process.h, sky_start, 0x1000))
    from . import sapien_name_export_native
    sapien_name_export_native.install(process, memory + NAME_EXPORT_CODE, memory + NAME_EXPORT_REQUEST,
                                       memory + SCRIPT_WINDOW, records)
    # Both native Compile's menu handler and its VM reset invoke ai_initialize.
    # Skip only those calls during our explicit live compile/recovery transaction.
    # Ordinary Sapien behavior remains intact when the flag is clear.
    for site in (0x14b4c1,0x45de64):
        process.patch(process.base+site,b'\xe8'+struct.pack('<i',0x21a9a0-site-5),
                      b'\xe8'+struct.pack('<i',memory+SCRIPT_AI_RESET-process.base-site-5))
    process.sapien_sync_version = VERSION


def exchange(session, expected, guards, writes, deadline, *, pose=None, operations=(), reset_ai=False, reset_ai_before=False,
             refresh_navigation=False, refresh_triggers=False, placements=(), devices=(), activate_zone=None, refresh_designers=False, patrol_mask=None, cue_updates=(), ai_slots=None, objective_state=None, navigation_replan=False, hint_refresh=None, flock_routes=(), frame_append=None, before_submit=None):
    process = session.process
    if not getattr(session, 'live_view', False) or process.image.build.sha256 != SHA256:
        raise ValueError('Authoring sync requires Foundry-owned Reach Sapien')
    require_ready(process)
    check_context(session, expected)
    from .sapien_guards import Plan
    plan=Plan(process,guards,writes)
    rows=plan.rows
    data = bytearray(ROWS + len(rows) * STRIDE)
    token = getattr(process, 'sapien_sync_token', 0) + 1
    if token >= 0x7fffffff:
        raise ValueError('Relaunch Sapien to renew its authoring exchange')
    process.sapien_sync_token = token
    _, (_, datum, root, epoch) = expected
    control = process.read(process.state, 4)
    struct.pack_into('<4IQII', data, 0, 0, 0, 0, len(rows), root, datum, epoch)
    data[32:36] = control
    struct.pack_into('<I', data, 36, int(pose is not None))
    if len(operations) > 64: raise ValueError('Too many Sapien staging operations')
    if len(placements) > MAX_PLACEMENTS: raise ValueError('Too many object lifecycle changes in one transaction')
    if len(cue_updates)>256 or any(not 0<=i<256 or kind not in (0,1,2) or mode not in (0,1,2) or not 0<=actual<256 or flags not in (0,1) for i,kind,mode,actual,flags in cue_updates):raise ValueError('Invalid cue refresh transaction')
    if cue_updates and (reset_ai or reset_ai_before):raise ValueError('Cue refresh cannot be combined with an AI reset')
    if hint_refresh is not None:
        spline_count,spline_map=hint_refresh
        if (reset_ai or reset_ai_before or len(spline_map)>256
                or spline_count is None and spline_map
                or spline_count is not None and (not 0<=spline_count<=256 or any(not -1<=i<spline_count for i in spline_map))):
            raise ValueError('Invalid non-disruptive hint refresh transaction')
    if objective_state is not None:
        old,bases,task_rows,retired=objective_state
        if (reset_ai or reset_ai_before or not 0<=old<=len(bases)<=64 or len(task_rows)>3200 or len(retired)>3264
                or any(not 0<=b<=3200 for b in bases)
                or any(not 0<=oi<old or not (0<=ti<100 or ti==0xffff) for oi,ti in retired)
                or any(not 0<=oi<len(bases) or not 0<=ti<100 or not -1<=src<3200 or not 0<=dst<3200 for oi,ti,src,dst in task_rows)):
            raise ValueError('Invalid objective runtime transaction')
    if ai_slots is not None:
        og,ng,os,ns,erased=ai_slots
        if (reset_ai or reset_ai_before or not 0<=og<=ng<=130 or not 0<=os<=ns<=256
                or len(erased)>256 or len(set(erased))!=len(erased) or any(not 0<=i<os for i in erased)):
            raise ValueError('Invalid stable AI slot transaction')
    if len(devices) > 128 or any(not 0 <= index < 128 or mask & ~3 for index, value, flags, mask in devices):
        raise ValueError('Invalid device-group transaction')
    if (len(flock_routes)>MAX_FLOCK_ROUTES or any(not 0x10000<=at<0x7fffffffffc0
            or not 0<=handle<0xffffffff or not -1<=destination<10 for at,handle,destination in flock_routes)):
        raise ValueError('Invalid flock route transaction')
    if frame_append is not None:
        from ..tags.scenario_reference_frames import MAX_FRAMES
        start, stop = frame_append
        if not 0 <= start < stop <= MAX_FRAMES:
            raise ValueError('Invalid reference-frame append range')
    struct.pack_into('<I', data, 56, len(devices))
    struct.pack_into('<III', data, 40, len(operations), int(reset_ai) | (int(reset_ai_before) << 1) | (int(refresh_navigation) << 2) | (int(refresh_triggers) << 3) | (bool(placements) << 4) | ((activate_zone is not None) << 5) | (int(refresh_designers) << 6) | ((patrol_mask is not None) << 7) | (bool(cue_updates)<<8) | ((ai_slots is not None)<<9) | ((objective_state is not None)<<10) | (bool(navigation_replan)<<11) | ((hint_refresh is not None)<<12) | (bool(flock_routes)<<13) | ((frame_append is not None)<<14), len(placements))
    if activate_zone is not None:
        if not 0 <= activate_zone < 48:raise ValueError('Invalid zone set activation index')
        struct.pack_into('<I', data, 60, activate_zone)
    submitted = False
    try:
        if time.monotonic() >= deadline:
            raise PendingEdit('Sapien took too long to prepare the edit. Retry it in Live View.')
        plan.allocate()
        plan.encode(data, ROWS, STRIDE)
        if frame_append is not None:
            process.write(process.sapien_sync_callback + REFERENCE_FRAME_REQUEST, struct.pack('<2I', *frame_append))
        if hint_refresh is not None:
            process.write(process.sapien_sync_callback+HINT_DATA,
                struct.pack('<2I',0xffffffff if spline_count is None else len(spline_map),spline_count or 0)
                +b''.join(struct.pack('<i',i) for i in spline_map))
        if flock_routes:
            process.write(process.sapien_sync_callback+FLOCK_ROUTE_DATA, struct.pack('<II',len(flock_routes),0)
                          +b''.join(struct.pack('<QIh2x',*route) for route in flock_routes))
        if objective_state is not None:
            payload=bytearray(0xc910+len(retired)*4)
            struct.pack_into('<4I',payload,0,old,len(bases),len(task_rows),len(retired))
            for i,b in enumerate(bases):struct.pack_into('<H',payload,16+i*2,b)
            for i,row in enumerate(task_rows):struct.pack_into('<IIiI',payload,0x110+i*16,*row)
            for i,(oi,ti) in enumerate(retired):struct.pack_into('<HH',payload,0xc910+i*4,oi,ti)
            process.write(process.sapien_sync_callback+OBJECTIVE_DATA,bytes(payload))
        if ai_slots is not None:
            process.write(process.sapien_sync_callback+AI_SLOT_DATA,
                          struct.pack('<5I',og,ng,os,ns,len(erased))+b''.join(struct.pack('<I',i) for i in erased))
        if cue_updates:
            process.write(process.sapien_sync_callback+CUE_DATA,struct.pack('<4I',len(cue_updates),0,0,0)+b''.join(struct.pack('<6I',i,kind,mode,datum,actual,flags) for i,kind,mode,actual,flags in cue_updates))
        if patrol_mask is not None:
            if not 0 <= patrol_mask < 65536:raise ValueError('Invalid disabled patrol mask')
            process.write(process.sapien_sync_callback + SCRATCH + 0x800, struct.pack('<I', patrol_mask))
        if operations:
            process.write(process.sapien_sync_callback + OPERATIONS,
                          b''.join(struct.pack('<II4Q', op, 0, *args) for op, *args in operations))
        if pose is not None:
            if len(pose) != 60: raise ValueError('Invalid Sapien object pose request')
            process.write(process.sapien_sync_callback + POSE, pose)
        if placements:
            process.write(process.sapien_sync_callback + PLACEMENTS,
                          b''.join(struct.pack('<8sIIQQII', identity, index, flags, row, palette, 0xffffffff, 0xffffffff)
                                   for identity, index, flags, row, palette in placements))
        if devices:
            process.write(process.sapien_sync_callback + DEVICE_RECORDS,
                          b''.join(struct.pack('<IfII', *row) for row in devices))
        process.write(process.sapien_sync_box, bytes(data))
        with session.current_connection(expected[0]):
            if before_submit is not None:
                before_submit()
            if time.monotonic() >= deadline:
                raise PendingEdit('Sapien took too long to prepare the edit. Retry it in Live View.')
            # The callback ignores a zero request. From the first attempt to
            # publish the token, the engine may own our buffers until it replies.
            submitted = True
            process.write(process.sapien_sync_box, struct.pack('<I', token))
        while time.monotonic() < deadline:
            request, ack, status = struct.unpack('<III', process.read(process.sapien_sync_box, 12))
            if request == ack == token:
                break
            time.sleep(.002)
        else: raise TimeoutError('Sapien did not acknowledge the authoring update')
    except Exception:
        if submitted:
            process.sapien_sync_uncertain = True
        raise
    finally:
        plan.close()
    if status != 1:
        if cue_updates and status==9:process.sapien_sync_uncertain=True
        if status == 13:
            process.sapien_sync_uncertain = True
        if status==11:raise HintReferenceChanged('A running command script has an unexpected spline reference; reload Live View')
        if status==3:raise DataChanged('Sapien authoring data changed; reload Live View from Blender')
        if status == 2:
            with session.current_connection(expected[0]):
                raise ReloadRequired('Sapien changed maps or restarted its editing session before applying the edit. Reopen Live View.')
        if (status == 9 and not cue_updates and operations
                and all(op == 2 or (op == 1 and count > 0) for op, _, count, _, _ in operations)):
            raise PendingEdit('Sapien could not allocate the staged editor update. Retry the change in Live View.')
        raise ValueError({4: 'Sapien rejected an invalid authoring transaction',
                          5: 'This placement has no active object in Sapien',
                          6: 'Attached objects cannot be moved independently',
                          7: 'Multiple runtime objects have this scenario ID',
                          8: 'Sapien could not move the object; reload Live View',
                          9: 'Sapien could not allocate the staged editor update; reload Live View',
                          11: 'A running command script has an unexpected spline reference; reload Live View',
                          12: 'Sapien could not create the replacement sky. The previous sky was restored.',
                          13: 'Sapien could not restore a sky instance. Reload Live View.',
                          14: 'A removed sky slot still has an active scenery instance in Sapien.'}.get(status, 'Unknown authoring result'))
    try:
        if operations:
            result = process.read(process.sapien_sync_callback + OPERATIONS, len(operations) * 40)
            return [struct.unpack_from('<I', result, i * 40 + 4)[0] for i in range(len(operations))]
        if placements:
            result = process.read(process.sapien_sync_callback + PLACEMENTS, len(placements)*40)
            return [struct.unpack_from('<II', result, i*40+32) for i in range(len(placements))]
        if pose is not None:
            return struct.unpack('<I10f', process.read(process.sapien_sync_callback + POSE + 60, 44))
    except Exception:
        process.sapien_sync_uncertain=True
        raise
