"""MCC H1 TagTest: engine-thread HaloScript and camera mailboxes.

Only the hash-verified suspended child is patched. Script completion follows
the full salted thread datum, including sleep, before native thread disposal.
The native console and map scripts retain their original evaluation path.
"""
import struct
from dataclasses import dataclass

SHA256 = 'fc9e2b6193c6f6d9ff988278b0d39a983747f3fdbdeca7cafadd28f1f0c53e73'


@dataclass(frozen=True)
class Profile:
    game: str = 'halo1'
    tool: str = 'tag_test'
    update_call: int = 0x2104b2
    update: int = 0x1c9bc0


PROFILES = {SHA256: Profile()}
# Offsets from process.state. Input and reply are separate: Python never
# overwrites a pending native request. Command ownership is transferred last.
COMMAND, TEXT, CAMERA, REPLY = 0x20, 0x100, 0x600, 0x800
SYNTAX, THREADS, RUNTIME = 0x4e44178, 0x4e44614, 0x4e4461c
SCENARIO, SCENARIO_DATUM = 0x52b4e90, 0x856960


def bootstrap(base, memory, objects=0):
    from .halo2_remote_patch import _X86
    s, box = memory + 0x1000, memory + 0x1800
    c = _X86(memory)
    c.emit(bytes.fromhex('9c 60 fc'))
    c.absolute(b'\xff\x05', s + 0x4c)
    # Publish map identity/epoch on the engine thread, even while disconnected.
    for rva, offset in ((SCENARIO, 0x40), (SCENARIO_DATUM, 0x44)):
        c.absolute(b'\xa1', base + rva)
        c.absolute(b'\x3b\x05', s + offset)
        c.jump(b'\x0f\x84', f'same{offset}')
        c.absolute(b'\xa3', s + offset)
        c.absolute(b'\xff\x05', s + 0x48)
        c.absolute(b'\x83\x3d', box + 8, b'\x01')
        c.jump(b'\x0f\x85', f'same{offset}')
        c.integer(box + 8, 4)
        c.label(f'same{offset}')
    c.integer(s + 0x900, 0)
    c.absolute(b'\x83\x3d', s + 0x40, b'\x00')
    c.jump(b'\x0f\x84', 'map_done')
    c.absolute(b'\xa1', s + 0x44)
    c.emit(b'\x83\xf8\xff')
    c.jump(b'\x0f\x84', 'map_done')
    c.emit(b'\x50')
    c.call(base + 0x4adf60)  # tag_get_name: fixed 256-byte tag-instance name.
    c.emit(b'\x83\xc4\x04\x89\xc6')
    c.emit(b'\xbf' + struct.pack('<I', s + 0x900))
    c.emit(bytes.fromhex('b9 40 00 00 00 f3 a5'))
    c.label('map_done')
    # A checkpoint/restart can retain the scenario pointer and tag datum.
    # Treat time rewinds and game-time allocation changes as a new map epoch.
    c.absolute(b'\xa1', base + 0xb676b0)
    c.absolute(b'\x3b\x05', s + 0x54)
    c.jump(b'\x0f\x84', 'clock_same')
    c.absolute(b'\xa3', s + 0x54)
    c.absolute(b'\xff\x05', s + 0x48)
    c.integer(s + 0x50, 0)
    c.label('clock_same')
    c.emit(b'\x85\xc0')
    c.jump(b'\x0f\x84', 'clock_done')
    c.emit(b'\x8b\x40\x0c')
    c.absolute(b'\x3b\x05', s + 0x50)
    c.jump(b'\x0f\x83', 'clock_forward')
    c.absolute(b'\xff\x05', s + 0x48)
    c.label('clock_forward')
    c.absolute(b'\xa3', s + 0x50)
    c.label('clock_done')
    c.absolute(b'\xff\x05', s + 0x4c)
    if objects:
        c.call(objects)
    c.absolute(b'\xa1', s)
    c.absolute(b'\x3b\x05', s + 4)
    c.jump(b'\x0f\x84', 'enabled')
    c.absolute(b'\xa3', s + 4)
    c.integer(s + COMMAND, 0)
    c.integer(s + CAMERA, 0)
    c.integer(box + 8, 0)
    c.label('enabled')
    c.absolute(b'\xf7\x05', s, struct.pack('<I', 0x80000000))
    c.jump(b'\x0f\x84', 'done')
    # No compiler/evaluator calls before the runtime has initialized.
    c.absolute(b'\xa1', base + RUNTIME)
    c.emit(b'\x85\xc0')
    c.jump(b'\x0f\x84', 'done')
    c.emit(b'\x80\x38\x00')
    c.jump(b'\x0f\x84', 'done')
    c.absolute(b'\x83\x3d', s + CAMERA, b'\x01')
    c.jump(b'\x0f\x85', 'script')
    c.absolute(b'\x83\x3d', s + 0x40, b'\x00')
    c.jump(b'\x0f\x84', 'camera_done')
    c.push(s + CAMERA + 4)
    c.call(base + 0x101890)  # Validated native ten-float text setter; no HS allocation.
    c.emit(b'\x83\xc4\x04')
    c.label('camera_done')
    c.integer(s + CAMERA, 0)
    c.label('script')
    c.absolute(b'\x83\x3d', s + COMMAND, b'\x01')
    c.jump(b'\x0f\x85', 'done')
    c.integer(s + COMMAND, 2)
    c.integer(box + 24, 1)
    c.integer(box + 8, 1)
    c.push(s + TEXT)
    c.call(base + 0x1ab4e0)
    c.emit(b'\x83\xc4\x04')
    c.absolute(b'\x83\x3d', box + 24, b'\x01')
    c.jump(b'\x0f\x85', 'accepted')
    c.emit(b'\x84\xc0')
    c.jump(b'\x0f\x84', 'compile_error')
    c.integer(box + 8, 4)
    c.jump(b'\xe9', 'accepted')
    c.label('compile_error')
    c.integer(box + 8, 3)
    c.label('accepted')
    c.integer(box + 24, 0)
    c.integer(s + COMMAND, 0)
    c.label('done')
    c.emit(bytes.fromhex('61 9d'))
    c.rip(b'\xe9', base + Profile().update)
    return c.finish()


def evaluate_code(base, memory):
    from .halo2_remote_patch import _X86
    box = memory + 0x1800
    c = _X86(memory + 0x400)
    c.emit(bytes.fromhex('55 8b ec 53 56 57'))
    c.absolute(b'\x83\x3d', box + 24, b'\x01')
    c.jump(b'\x0f\x85', 'native')
    c.integer(box + 24, 0)
    c.emit(b'\x8b\x45\x08')
    c.absolute(b'\xa3', box + 20)

    def node(argument):
        c.emit(argument)
        c.absolute(b'\xff\x35', base + SYNTAX)
        c.call(base + 0x3c3240)
        c.emit(b'\x83\xc4\x08')

    node(b'\xff\x75\x0c')
    # H1 console wraps expressions in inspect (23). Preserve the child type
    # while using begin (0) to return its value rather than just printing it.
    c.emit(bytes.fromhex('f6 40 06 01'))
    c.jump(b'\x0f\x85', 'type')
    c.emit(bytes.fromhex('66 83 78 02 17'))
    c.jump(b'\x0f\x85', 'type')
    c.emit(b'\x89\xc6')
    node(b'\xff\x70\x10')
    c.emit(b'\x89\xc7')
    node(b'\xff\x70\x08')
    c.emit(bytes.fromhex('0f b7 40 04 66 c7 46 02 00 00 66 89 46 04 66 c7 47 02 00 00'))
    c.jump(b'\xe9', 'typed')
    c.label('type')
    c.emit(b'\x0f\xb7\x40\x04')
    c.label('typed')
    c.absolute(b'\xa3', box + 12)
    c.emit(bytes.fromhex('ff 75 14 ff 75 10 ff 75 0c ff 75 08'))
    c.call(base + 0x1b6a60)
    c.emit(b'\x83\xc4\x10')
    c.emit(b'\xff\x75\x08')
    c.absolute(b'\xff\x35', base + THREADS)
    c.call(base + 0x3c3240)
    c.emit(bytes.fromhex('83 c4 08 f6 40 03 01'))
    c.jump(b'\x0f\x85', 'done')
    _complete(c, box)
    c.label('done')
    c.emit(bytes.fromhex('5f 5e 5b 5d c3'))
    c.label('native')
    c.emit(bytes.fromhex('5f 5e 5b 5d'))
    c.rip(b'\xe9', base + 0x1b6a60)
    return c.finish()


def _complete(c, box):
    c.emit(b'\x8b\x40\x10')
    c.absolute(b'\xa3', box + 16)
    c.integer(box + 8, 2)  # Publish last; only engine thread writes the result.


def completion_code(base, memory):
    from .halo2_remote_patch import _X86
    box = memory + 0x1800
    c = _X86(memory + 0x800)
    c.emit(bytes.fromhex('55 8b ec'))
    c.absolute(b'\x83\x3d', box + 8, b'\x01')
    c.jump(b'\x0f\x85', 'native')
    c.emit(b'\x8b\x45\x08')
    c.absolute(b'\x3b\x05', box + 20)
    c.jump(b'\x0f\x85', 'native')
    c.emit(b'\x50')
    c.absolute(b'\xff\x35', base + THREADS)
    c.call(base + 0x3c3240)
    c.emit(bytes.fromhex('83 c4 08 f6 40 03 40'))
    c.jump(b'\x0f\x85', 'aborted')
    _complete(c, box)
    c.jump(b'\xe9', 'native')
    c.label('aborted')
    c.integer(box + 8, 4)
    c.label('native')
    c.emit(b'\x5d')
    c.rip(b'\xe9', base + 0x1bb5c0)
    return c.finish()


def install(process, memory):
    base = process.base
    from . import halo1_object_native
    halo1_object_native.install(process, memory)
    for offset, body in ((0, bootstrap(base, memory, memory + halo1_object_native.CODE)), (0x400, evaluate_code(base, memory)),
                         (0x800, completion_code(base, memory))):
        if len(body) >= 0x400:
            raise ValueError('H1 HaloScript hook exceeds its code region')
        process.write(memory + offset, body)
    process.write(memory + 0x1000, struct.pack('<III', 0x80000001, 0x80000001, 1))
    process.protect(memory, 0x1000, 0x20)
    process.check(process.k.FlushInstructionCache(process.h, memory, 0x1000))
    for site, target, offset in ((0x2104b2, 0x1c9bc0, 0), (0x1b9d88, 0x1b6a60, 0x400),
                                 (0x1bbd1a, 0x1bb5c0, 0x800)):
        process.patch(base + site, b'\xe8' + struct.pack('<i', target - site - 5),
                      b'\xe8' + struct.pack('<i', memory + offset - base - site - 5))


def model_context(process):
    """Coherent engine-thread snapshot, never a walk of changing tag memory."""
    for _ in range(4):
        before = process.read(process.state + 0x40, 16)
        address, datum, epoch, sequence = struct.unpack('<4I', before)
        if sequence & 1:
            continue
        name = process.read(process.state + 0x900, 256).split(b'\0', 1)[0]
        if before != process.read(process.state + 0x40, 16):
            continue
        if not name or not address or datum == 0xffffffff:
            raise RuntimeError('No scenario is loaded')
        return name.decode('ascii').lower().replace('/', '\\'), datum, address, epoch
    raise RuntimeError('Halo 1 is changing maps')
