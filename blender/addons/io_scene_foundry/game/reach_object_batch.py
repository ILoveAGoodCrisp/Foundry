"""Bounded Reach root-pose exchanges on the existing engine-thread transport.

The session worker owns both mailboxes. FMP1 consumes/acknowledges the request;
its timeout retirement also protects the batch payload from late execution.
Rows are independent, not transactional. No live engine pointer leaves Halo.
"""
from dataclasses import dataclass
import math
import struct
from typing import TYPE_CHECKING

from ..mantini import mantini_spatial_native as spatial

if TYPE_CHECKING:
    from .dropped_object_sync import Pose

CODE, MAILBOX, ALLOCATION = 0x7000, 0x8000, 0xa000
MAX_OBJECTS, HEADER, STRIDE = 32, 0x100, 0x80
SIZE = HEADER + MAX_OBJECTS * STRIDE
# Header: epoch/count. Rows: handle/tag/flags/status at +0; input pose +0x10;
# output tag/parent/identifier +0x38; output position/forward/up/scale +0x48.
NONE = 0xffffffff
PENDING, OK, MISSING, WRONG_TAG, ATTACHED, INVALID, REJECTED, INVALID_POSE = range(8)
ERRORS = {
    MISSING: 'The linked object no longer exists',
    WRONG_TAG: 'The runtime object tag changed; sync was not applied',
    ATTACHED: 'Sync the parent of an attached or seated object',
    INVALID: 'The engine rejected invalid object transform inputs',
    REJECTED: 'The engine could not apply this object transform',
    INVALID_POSE: 'The game returned an invalid object pose',
}


def available(session):
    return (session.protocol.game == 'reach'
            and getattr(getattr(session, 'process', None), 'reach_object_batch_version', 0) == 1)


def position(values):
    values = tuple(values)
    if len(values) != 3 or any(not math.isfinite(v) or abs(v) > 32768 for v in values):
        raise ValueError('Reach object coordinates must be finite and between -32,768 and +32,768 game units')
    return values


@dataclass(frozen=True)
class Request:
    handle: int
    tag: int = NONE  # Wildcard is permitted only for inspection, never mutation.
    pose: 'Pose | None' = None

    def validate(self):
        if type(self.handle) is not int or not 0 <= self.handle < NONE:
            raise ValueError('Invalid salted object handle')
        if type(self.tag) is not int or not 0 <= self.tag <= NONE:
            raise ValueError('Invalid object tag datum')
        if self.pose is not None:
            if self.tag == NONE:
                raise ValueError('Inspect the object tag before applying its transform')
            self.pose.validate()
            position(self.pose.position)


@dataclass(frozen=True)
class Result:
    handle: int
    status: int
    tag: int
    parent: int
    identifier: bytes
    pose: 'Pose | None' = None

    def require_pose(self):
        if self.status != OK:
            raise ValueError(ERRORS.get(self.status, 'Invalid object batch result'))
        return self.pose


def exchange(session, client, deadline, requests, context):
    """Run only on the serialized session worker; return one result per row."""
    from .dropped_object_sync import Pose
    requests = tuple(requests)
    if not available(session):
        raise ValueError('Relaunch Reach TagTest through Foundry to enable batched object sync')
    process = spatial.require(session)
    if not 1 <= len(requests) <= MAX_OBJECTS:
        raise ValueError(f'An object batch requires 1 to {MAX_OBJECTS} objects')
    if len({r.handle for r in requests}) != len(requests):
        raise ValueError('An object may appear only once in a batch')
    if process.model_context() != context:
        raise ValueError('The loaded map changed before object sync')
    before = spatial.map_snapshot(session)
    data = bytearray(SIZE)
    struct.pack_into('<II', data, 0, context[3], len(requests))
    for i, request in enumerate(requests):
        request.validate()
        offset = HEADER + i * STRIDE
        struct.pack_into('<IIII', data, offset, request.handle, request.tag, int(request.pose is not None), PENDING)
        if request.pose is not None:
            p = request.pose
            struct.pack_into('<10f', data, offset + 0x10, *p.position, *p.forward, *p.up, p.scale)
    # _request performs deadline/map checks again before arming FMP1. A failure
    # after sending retires that transport, so this payload cannot be reused.
    process.write(process.reach_object_batch_mailbox, bytes(data))
    spatial._request(session, client, deadline, 23, (0, 0, 0), (1, 0, 0), expected=before)
    if process.model_context() != context:
        raise ValueError('The loaded map changed during object sync')
    data = process.read(process.reach_object_batch_mailbox, SIZE)
    results = []
    for i, request in enumerate(requests):
        offset = HEADER + i * STRIDE
        status = struct.unpack_from('<I', data, offset + 12)[0]
        if status not in ERRORS and status != OK:
            raise RuntimeError('The engine returned an incomplete object batch')
        tag, parent = struct.unpack_from('<II', data, offset + 0x38)
        pose = None
        if status == OK:
            values = struct.unpack_from('<10f', data, offset + 0x48)
            pose = Pose(values[:3], values[3:6], values[6:9], values[9])
            try: pose.validate()
            except ValueError:
                status, pose = INVALID_POSE, None
        results.append(Result(request.handle, status, tag, parent, data[offset+0x40:offset+0x48], pose))
    return tuple(results)


def handler_code(base, memory, update, epoch):
    """Windows x64: no arguments; return the enclosing FMP1 status in EAX."""
    from .reach_remote_patch import _Code
    c = _Code(memory + CODE)
    # Preserve row pointer/count across native calls; 32-byte shadow + locals.
    c.emit(bytes.fromhex('53 56 57 48 83 ec 30'))
    c.rip(b'\x48\x8d\x1d', memory + MAILBOX)
    c.call(update)  # Refresh reset/rewind epoch on the engine thread.
    c.rip(b'\x8b\x05', epoch)
    c.emit(bytes.fromhex('3b 03'))
    c.jump(b'\x0f\x85', 'map_changed')
    c.emit(bytes.fromhex('8b 7b 04 8d 47 ff 83 f8 1f'))
    c.jump(b'\x0f\x87', 'map_changed')  # Reject zero, negative and oversized counts.
    c.emit(bytes.fromhex('48 8d b3 00 01 00 00'))
    c.label('row')
    # Reject unsupported flags before any engine operation.
    c.emit(bytes.fromhex('83 7e 08 01'))
    c.jump(b'\x0f\x87', 'invalid')
    c.emit(bytes.fromhex('8b 0e ba ff ff ff ff'))
    c.call(base + 0xd54f20)  # Salt-aware nullable lookup, all object types.
    c.emit(bytes.fromhex('48 85 c0'))
    c.jump(b'\x0f\x84', 'missing')
    c.emit(bytes.fromhex('8b 10 89 56 38 8b 48 14 89 4e 3c 48 8b 88 88 00 00 00 48 89 4e 40'))
    c.emit(bytes.fromhex('83 7e 04 ff'))
    c.jump(b'\x0f\x84', 'tag_ok')
    c.emit(bytes.fromhex('3b 56 04'))
    c.jump(b'\x0f\x85', 'wrong_tag')
    c.label('tag_ok')
    c.emit(bytes.fromhex('83 78 14 ff'))
    c.jump(b'\x0f\x85', 'attached')
    c.emit(bytes.fromhex('83 7e 08 00'))
    c.jump(b'\x0f\x84', 'read')
    c.emit(bytes.fromhex('83 7e 04 ff'))
    c.jump(b'\x0f\x84', 'invalid')
    # IEEE positive float bit patterns sort as unsigned ints. Absolute-value
    # bounds also reject NaNs/infinities before any setter can partially apply.
    for offset, limit in [(i, 32768.) for i in (0x10, 0x14, 0x18)] + [(i, 1.001) for i in range(0x1c, 0x34, 4)]:
        c.emit(b'\x8b\x46' + bytes([offset]) + bytes.fromhex('25 ff ff ff 7f 3d') + struct.pack('<f', limit))
        c.jump(b'\x0f\x87', 'invalid')
    c.emit(bytes.fromhex('8b 46 34 85 c0'))
    c.jump(b'\x0f\x8e', 'invalid')
    c.emit(b'\x3d' + struct.pack('<f', 100000.))
    c.jump(b'\x0f\x87', 'invalid')
    # Unit axes and perpendicularity, using only volatile SSE registers.
    for left, right, unit in ((0x1c, 0x1c, True), (0x28, 0x28, True), (0x1c, 0x28, False)):
        for i in range(3):
            c.emit(b'\xf3\x0f\x10' + bytes([0x46 if i == 0 else 0x4e, left+i*4]))
            c.emit(b'\xf3\x0f\x59' + bytes([0x46 if i == 0 else 0x4e, right+i*4]))
            if i: c.emit(bytes.fromhex('f3 0f 58 c1'))
        if unit:
            c.emit(bytes.fromhex('b8 00 00 80 3f 66 0f 6e c8 f3 0f 5c c1'))
        c.emit(bytes.fromhex('66 0f 7e c0 25 ff ff ff 7f 3d') + struct.pack('<f', .00101))
        c.jump(b'\x0f\x87', 'invalid')
    # These are random_seed_allow/disallow, not a physics lock. Native setters
    # perform their own simulation/Havok synchronization on this engine thread.
    c.call(base + 0x1b6700)
    c.emit(bytes.fromhex('8b 0e 48 8d 56 10 4c 8d 46 1c 4c 8d 4e 28'))
    c.call(base + 0xd52600)
    c.emit(bytes.fromhex('88 44 24 20 84 c0'))
    c.jump(b'\x0f\x84', 'leave')
    c.emit(bytes.fromhex('8b 0e f3 0f 10 4e 34 45 33 c0'))
    c.call(base + 0xda67a0)  # object_set_scale(handle, XMM1 scale, R8W ticks=0), recursive.
    c.label('leave')
    c.call(base + 0x1b67f0)
    c.emit(bytes.fromhex('80 7c 24 20 00'))
    c.jump(b'\x0f\x84', 'rejected')
    # Native mutations may invalidate/reallocate an object; reacquire by salt.
    c.emit(bytes.fromhex('8b 0e ba ff ff ff ff'))
    c.call(base + 0xd54f20)
    c.emit(bytes.fromhex('48 85 c0'))
    c.jump(b'\x0f\x84', 'missing')
    c.label('read')
    for source, dest in ((0x44, 0x48), (0x50, 0x54), (0x5c, 0x60)):
        c.emit(b'\xf2\x0f\x10\x40' + bytes([source]))
        c.emit(b'\xf2\x0f\x11\x46' + bytes([dest]))
        c.emit(b'\x8b\x50' + bytes([source+8]) + b'\x89\x56' + bytes([dest+8]))
    c.emit(bytes.fromhex('8b 90 80 00 00 00 89 56 6c'))
    for label, status in (('ok', OK), ('missing', MISSING), ('wrong_tag', WRONG_TAG), ('attached', ATTACHED),
                          ('invalid', INVALID), ('rejected', REJECTED)):
        c.label(label)
        c.emit(b'\xc7\x46\x0c' + struct.pack('<I', status))
        c.jump(b'\xe9', 'next')
    c.label('next')
    c.emit(bytes.fromhex('48 81 c6 80 00 00 00 ff cf'))
    c.jump(b'\x0f\x85', 'row')
    c.emit(b'\xb8' + struct.pack('<I', spatial.APPLIED))
    c.jump(b'\xe9', 'done')
    c.label('map_changed')
    c.emit(b'\xb8' + struct.pack('<I', spatial.MAP_CHANGED))
    c.label('done')
    c.emit(bytes.fromhex('48 83 c4 30 5f 5e 5b c3'))
    return c.finish()


def install(process, memory):
    from .dropped_object_native import CONTEXT
    if not spatial.mantini_native.supported(process.image):
        raise ValueError('Unsupported Reach object batch build')
    for rva in (0xd54f20, 0xd52600, 0xd52920, 0xda67a0, 0x1b6700, 0x1b67f0):
        offset = process.image.offset(rva)
        if process.read(process.base+rva, 16) != process.image.data[offset:offset+16]:
            raise ValueError('Object batch callees differ from the verified Reach build')
    code = handler_code(process.base, memory, process._object_update_callback, process._model_memory+CONTEXT+12)
    if len(code) > 0x1000: raise ValueError('Object batch callback exceeds its allocation')
    process.write(memory+CODE, code)
    # Prologue: push RBX/RSI/RDI, sub RSP,48. Unwind info lives outside payload.
    process.write(memory+MAILBOX+0x1800, bytes.fromhex('01 07 04 00 07 52 03 70 02 60 01 30'))
    rel = memory-process.base
    process.reach_object_batch_unwind = (rel+CODE, rel+CODE+len(code), rel+MAILBOX+0x1800)
    process.protect(memory+CODE, 0x1000, 0x20)
    process.check(process.k.FlushInstructionCache(process.h, memory+CODE, 0x1000))
    process.reach_object_batch_code = memory+CODE
    process.reach_object_batch_mailbox = memory+MAILBOX
    process.reach_object_batch_version = 1
