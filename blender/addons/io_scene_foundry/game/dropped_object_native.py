"""Exact-build drop capture, reset monitoring and private object literals.

The only creation call intercepted is the primary object_new inside cheat drop.
Object literals are bound in the owning request's transient syntax, never in a
shared debug global or saved scenario. All callbacks run on engine threads.
"""
import struct

from .dropped_object_data import CAPTURE_PROFILES, NATIVE_HISTORIES, TICK_PROFILES
from .reach_remote_patch import _Code

RING = 0x1000
BINDING = 0x1120
CALLBACK = 0x400
WALK = 0x500
UPDATE = 0x900
CONTEXT = 0x1160


def _absolute(c, opcode, address, tail=b''):
    c.emit(opcode + struct.pack('<I', address) + tail)


def capture_code(profile, base, memory):
    bits, site, native, pool, first, last = profile
    ring = memory + RING
    c = _Code(memory)
    if bits == 64:
        c.emit(bytes.fromhex('48 83 ec 38 8b 01 89 44 24 20'))
        c.rip(b'\xe8', base + native)
        c.emit(bytes.fromhex('44 8b 5c 24 20'))
        c.rip(b'\xff\x05', ring + 260)
        c.rip(b'\x8b\x15', ring + 256)
        c.rip(b'\x4c\x8d\x15', ring)
        c.emit(bytes.fromhex('45 89 1c d2 41 89 44 d2 04 ff c2 83 e2 1f'))
        c.rip(b'\x89\x15', ring + 256)
        c.rip(b'\xff\x05', ring + 260)
        c.emit(bytes.fromhex('48 83 c4 38 c3'))
    else:
        c.emit(bytes.fromhex('ff 74 24 04'))
        c.rip(b'\xe8', base + native)
        c.emit(bytes.fromhex('83 c4 04 8b 54 24 04 8b 12 51'))
        _absolute(c, b'\xff\x05', ring + 260)
        _absolute(c, b'\x8b\x0d', ring + 256)
        _absolute(c, b'\x89\x14\xcd', ring)
        _absolute(c, b'\x89\x04\xcd', ring + 4)
        c.emit(bytes.fromhex('41 83 e1 1f'))
        _absolute(c, b'\x89\x0d', ring + 256)
        _absolute(c, b'\xff\x05', ring + 260)
        c.emit(bytes.fromhex('59 c3'))
    return c.finish()


def binding_code(profile, base, memory):
    bits, site, native, pool, first, last = profile
    box = memory + BINDING
    c = _Code(memory + CALLBACK)
    if bits == 64:
        # ECX root syntax datum; RDX correlated completion mailbox.
        c.emit(bytes.fromhex('48 83 ec 28'))
        c.rip(b'\x48\x8b\x05', box)
        c.emit(bytes.fromhex('48 85 c0'))
        c.jump(b'\x0f\x84', 'done')
        c.emit(bytes.fromhex('48 3b 02'))
        c.jump(b'\x0f\x85', 'done')
        c.rip(b'\x8b\x05', box + 20)
        c.emit(b'\x83\xf8\xff')
        c.jump(b'\x0f\x84', 'epoch_ok')
        c.rip(b'\x3b\x05', memory + CONTEXT + 12)
        c.jump(b'\x0f\x85', 'done')
        c.label('epoch_ok')
        c.rip(b'\x48\xc7\x05', box, struct.pack('<I', 0))
        c.rip(b'\xc7\x05', box + 12, struct.pack('<I', 256))
        c.rip(b'\xe8', memory + WALK)
        c.label('done')
        c.emit(bytes.fromhex('48 83 c4 28 c3'))
    else:
        # cdecl(root syntax datum, correlated completion mailbox).
        c.emit(bytes.fromhex('8b 54 24 08'))
        _absolute(c, b'\xa1', box)
        _absolute(c, b'\x0b\x05', box + 4)
        c.jump(b'\x0f\x84', 'done')
        _absolute(c, b'\xa1', box)
        c.emit(bytes.fromhex('3b 02'))
        c.jump(b'\x0f\x85', 'done')
        _absolute(c, b'\xa1', box + 4)
        c.emit(bytes.fromhex('3b 42 04'))
        c.jump(b'\x0f\x85', 'done')
        _absolute(c, b'\xa1', box + 20)
        c.emit(b'\x83\xf8\xff')
        c.jump(b'\x0f\x84', 'epoch_ok')
        _absolute(c, b'\x3b\x05', memory + CONTEXT + 12)
        c.jump(b'\x0f\x85', 'done')
        c.label('epoch_ok')
        for at, value in ((box, 0), (box + 4, 0), (box + 12, 256)):
            _absolute(c, b'\xc7\x05', at, struct.pack('<I', value))
        c.emit(bytes.fromhex('ff 74 24 04'))
        c.rip(b'\xe8', memory + WALK)
        c.emit(bytes.fromhex('83 c4 04'))
        c.label('done')
        c.emit(b'\xc3')
    return c.finish()


def walk_code(profile, base, memory):
    bits, site, native, pool, first, last = profile
    box = memory + BINDING
    c = _Code(memory + WALK)
    if bits == 64:
        c.emit(bytes.fromhex('53 48 83 ec 20 8b d1'))
        c.rip(b'\x83\x3d', box + 12, b'\x00')
        c.jump(b'\x0f\x84', 'bad')
        c.rip(b'\xff\x0d', box + 12)
        c.rip(b'\x4c\x8b\x15', base + pool)
        c.emit(bytes.fromhex('4d 85 d2'))
        c.jump(b'\x0f\x84', 'bad')
        c.emit(bytes.fromhex('41 80 7a 29 00'))
        c.jump(b'\x0f\x84', 'bad')
        c.emit(bytes.fromhex('4d 8b 5a 48 4d 85 db'))
        c.jump(b'\x0f\x84', 'bad')
        c.emit(bytes.fromhex('0f b7 c2 41 3b 42 38'))
        c.jump(b'\x0f\x83', 'bad')
        c.emit(bytes.fromhex('41 0f af 42 24 49 03 c3 41 89 d1 41 c1 e9 10 66 44 39 08'))
        c.jump(b'\x0f\x85', 'bad')
        c.emit(bytes.fromhex('8b 58 08 f6 40 06 01'))
        c.jump(b'\x0f\x84', 'children')
        c.emit(bytes.fromhex('f6 40 06 02'))
        c.jump(b'\x0f\x85', 'done')
        c.emit(bytes.fromhex('0f b7 50 04 83 fa') + bytes([first]))
        c.jump(b'\x0f\x82', 'done')
        c.emit(b'\x83\xfa' + bytes([last]))
        c.jump(b'\x0f\x87', 'done')
        c.emit(bytes.fromhex('83 78 10 ff'))
        c.jump(b'\x0f\x85', 'done')
        c.emit(bytes.fromhex('66 89 50 02'))
        c.rip(b'\x8b\x15', box + 8)
        c.emit(bytes.fromhex('89 50 10'))
        c.rip(b'\xff\x05', box + 16)
        c.jump(b'\xe9', 'done')
        c.label('children')
        c.emit(bytes.fromhex('8b 48 10'))
        c.label('loop')
        c.emit(bytes.fromhex('83 f9 ff'))
        c.jump(b'\x0f\x84', 'done')
        c.rip(b'\xe8', memory + WALK)
        c.emit(bytes.fromhex('8b c8'))
        c.jump(b'\xe9', 'loop')
        c.label('done')
        c.emit(bytes.fromhex('8b c3 48 83 c4 20 5b c3'))
        c.label('bad')
        c.emit(bytes.fromhex('b8 ff ff ff ff 48 83 c4 20 5b c3'))
    else:
        c.emit(bytes.fromhex('53 56 57 8b 54 24 10'))
        _absolute(c, b'\x83\x3d', box + 12, b'\x00')
        c.jump(b'\x0f\x84', 'bad')
        _absolute(c, b'\xff\x0d', box + 12)
        _absolute(c, b'\x8b\x0d', base + pool)
        c.emit(bytes.fromhex('85 c9'))
        c.jump(b'\x0f\x84', 'bad')
        c.emit(bytes.fromhex('80 79 29 00'))
        c.jump(b'\x0f\x84', 'bad')
        c.emit(bytes.fromhex('0f b7 c2 3b 41 38'))
        c.jump(b'\x0f\x83', 'bad')
        c.emit(bytes.fromhex('0f af 41 24 8b 59 44 85 db'))
        c.jump(b'\x0f\x84', 'bad')
        c.emit(bytes.fromhex('01 c8 01 d8 89 d3 c1 eb 10 66 39 18'))
        c.jump(b'\x0f\x85', 'bad')
        c.emit(bytes.fromhex('89 c6 8b 7e 08 f6 46 06 01'))
        c.jump(b'\x0f\x84', 'children')
        c.emit(bytes.fromhex('f6 46 06 02'))
        c.jump(b'\x0f\x85', 'done')
        c.emit(bytes.fromhex('0f b7 56 04 83 fa') + bytes([first]))
        c.jump(b'\x0f\x82', 'done')
        c.emit(b'\x83\xfa' + bytes([last]))
        c.jump(b'\x0f\x87', 'done')
        c.emit(bytes.fromhex('83 7e 10 ff'))
        c.jump(b'\x0f\x85', 'done')
        c.emit(bytes.fromhex('66 89 56 02'))
        _absolute(c, b'\xa1', box + 8)
        c.emit(bytes.fromhex('89 46 10'))
        _absolute(c, b'\xff\x05', box + 16)
        c.jump(b'\xe9', 'done')
        c.label('children')
        c.emit(bytes.fromhex('8b 46 10'))
        c.label('loop')
        c.emit(bytes.fromhex('83 f8 ff'))
        c.jump(b'\x0f\x84', 'done')
        c.emit(b'\x50')
        c.rip(b'\xe8', memory + WALK)
        c.emit(bytes.fromhex('83 c4 04'))
        c.jump(b'\xe9', 'loop')
        c.label('done')
        c.emit(bytes.fromhex('8b c7 5f 5e 5b c3'))
        c.label('bad')
        c.emit(bytes.fromhex('b8 ff ff ff ff 5f 5e 5b c3'))
    return c.finish()


def update_code(profile, tick_profile, base, memory):
    """Track map disposal/reinitialization and rewinds without script queries."""
    bits = profile[0]
    index, offset, tick_offset = tick_profile
    context = memory + CONTEXT
    c = _Code(memory + UPDATE)
    if bits == 64:
        c.emit(bytes.fromhex('65 48 8b 04 25 58 00 00 00'))
        if index is None:
            c.emit(bytes.fromhex('48 8b 00'))  # Optimized Play builds use TLS index zero.
        else:
            c.rip(b'\x8b\x0d', base + index)
            c.emit(bytes.fromhex('48 8b 04 c8'))
        c.emit(bytes.fromhex('48 8b 80') + struct.pack('<I', offset))
        c.emit(bytes.fromhex('33 d2 48 85 c0'))
        c.jump(b'\x0f\x84', 'check')
        c.emit(bytes.fromhex('80 38 00'))
        c.jump(b'\x0f\x85', 'active')
        c.emit(bytes.fromhex('33 c0'))
        c.jump(b'\xe9', 'check')
        c.label('active')
        c.emit(b'\x8b\x50' + bytes([tick_offset]))
        c.label('check')
        c.rip(b'\x48\x3b\x05', context)
        c.jump(b'\x0f\x85', 'changed')
        c.rip(b'\x3b\x15', context + 8)
        c.jump(b'\x0f\x83', 'store')
        c.label('changed')
        c.rip(b'\xff\x05', context + 12)
        c.label('store')
        c.rip(b'\x48\x89\x05', context)
        c.rip(b'\x89\x15', context + 8)
    else:
        _absolute(c, b'\xa1', base + offset)
        c.emit(bytes.fromhex('33 d2 85 c0'))
        c.jump(b'\x0f\x84', 'check')
        c.emit(bytes.fromhex('80 38 00'))
        c.jump(b'\x0f\x85', 'active')
        c.emit(bytes.fromhex('33 c0'))
        c.jump(b'\xe9', 'check')
        c.label('active')
        c.emit(b'\x8b\x50' + bytes([tick_offset]))
        c.label('check')
        _absolute(c, b'\x3b\x05', context)
        c.jump(b'\x0f\x85', 'changed')
        _absolute(c, b'\x3b\x15', context + 8)
        c.jump(b'\x0f\x83', 'store')
        c.label('changed')
        _absolute(c, b'\xff\x05', context + 12)
        c.label('store')
        _absolute(c, b'\xa3', context)
        _absolute(c, b'\x89\x15', context + 8)
    c.emit(b'\xc3')
    return c.finish()


def install(process):
    from . import dropped_object_pose
    digest = process.image.build.sha256
    tick_profile = TICK_PROFILES.get(digest)
    if tick_profile is None:
        return
    profile = CAPTURE_PROFILES.get(digest)
    bits = process.image.bits
    base = process.base
    start = (base + process.image.size + 0xffff) & ~0xffff
    memory = None
    from . import runtime_object_native
    size = runtime_object_native.ALLOCATION if runtime_object_native.profile(process) else 0x2000
    for address in range(start, start + 0x4000000, 0x10000):
        memory = process.k.VirtualAllocEx(process.h, address, size, 0x3000, 4)
        if memory:
            break
    if not memory or bits == 32 and memory + size > 1 << 32:
        raise OSError('Cannot allocate dropped-object tracking')
    functions = ([(0, capture_code(profile, base, memory), 0x38),
                  (CALLBACK, binding_code(profile, base, memory), 0x28),
                  (WALK, walk_code(profile, base, memory), 0)] if profile else [])
    records = []
    for index, (offset, code, stack) in enumerate(functions):
        if len(code) > (CALLBACK if offset == 0 else WALK - CALLBACK if offset == CALLBACK else UPDATE - WALK):
            raise ValueError('Dropped-object callback exceeds its code region')
        process.write(memory + offset, code)
        if bits == 64:
            unwind = memory + 0x1200 + index * 0x10
            data = (bytes([1, 4, 1, 0, 4, ((stack // 8 - 1) << 4) | 2, 0, 0])
                    if stack else bytes.fromhex('01 05 02 00 05 32 01 30'))
            process.write(unwind, data)
            records.append((memory + offset - base, memory + offset + len(code) - base, unwind - base))
    process.write(memory + RING, b'\xff' * 256 + bytes(8))
    process._model_memory = memory
    if profile:
        process._object_binding_callback = memory + CALLBACK
    process._object_unwind_records = records
    runtime_object_native.install(process,memory)
    process.write(memory + UPDATE, update_code((bits,), tick_profile, base, memory))
    process._object_update_callback = memory + UPDATE
    dropped_object_pose.install(process, memory)
    process.protect(memory, 0x1000, 0x20)
    process.check(process.k.FlushInstructionCache(process.h, memory, 0x1000))
    if profile:
        site, native = profile[1:3]
        process.patch(base + site, b'\xe8' + struct.pack('<i', native - site - 5),
                      b'\xe8' + struct.pack('<i', memory - base - site - 5))


def history(process):
    native = NATIVE_HISTORIES.get(process.image.build.sha256)
    if native is not None:
        address = process.base + native[0]
        if not getattr(process, '_model_history_checked', False):
            for rva, original in native[1]:
                if process.read(process.base + rva, len(bytes.fromhex(original))) != bytes.fromhex(original):
                    raise RuntimeError('Dropped-object history differs from the verified build')
            process._model_history_checked = True
        size, version = 260, None
    else:
        memory = getattr(process, '_model_memory', None)
        if memory is None:
            raise RuntimeError('Dropped-object tracking is unavailable for this tool build')
        address, size, version = memory + RING, 264, memory + RING + 260
    previous = process.read(address, size)
    for _ in range(4):
        current = process.read(address, size)
        if current == previous and (version is None or not struct.unpack_from('<I', current, 260)[0] & 1):
            cursor = struct.unpack_from('<I', current, 256)[0]
            if cursor >= 32:
                raise RuntimeError('Invalid dropped-object history')
            return tuple(struct.iter_unpack('<II', current[:256])), cursor
        previous = current
    raise RuntimeError('Dropped-object history is changing; try again')


def arm_binding(process, request_id, datum, epoch=None):
    memory = getattr(process, '_model_memory', None)
    if memory is None or not 0 <= datum < 0xffffffff:
        raise ValueError('Invalid dropped-object binding')
    process.write(memory + BINDING, struct.pack('<QIIII', request_id, datum, 0, 0,
                                              0xffffffff if epoch is None else epoch))


def clear_binding(process):
    memory = getattr(process, '_model_memory', None)
    if memory is not None:
        process.write(memory + BINDING, bytes(8))
