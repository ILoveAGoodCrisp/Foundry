"""Restore the missing JMM pose formatter in verified H4/2AMP TagTest builds.

Their capture loop contains a MergeBomb instead of formatting its decomposed
pose. Preserve the engine's capture, origin, sampling and file lifecycle; only
restore Reach's eight-float serialization (world translation * 100, XYZW, scale).
Installed in a fresh suspended process, never written to the executable file.
"""
import struct

from .reach_remote_patch import _Code

CODE_OFFSET = 0x6000
UNWIND_OFFSET = 0x6800
FORMAT_OFFSET = 0x6900
FORMAT = b'%f\t%f\t%f\n%f\t%f\t%f\t%f\n%f\n\0'
# SHA-256 -> (replacement start, resume, native flags, native snprintf, original)
PROFILES = {
    'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6':
        (0xf7eaa2, 0xf7eabe, 0x21e4018, 0x73870,
         '8b0570552601a8017412488d0d55e0e100e8a8590fff8b055a552601'),
    'dfb6c46be223bb13bc7daaf294c2063bf240c8200d7c4f59d6f9e7a67a204a47':
        (0xf7c1f2, 0xf7c20e, 0x21e5018, 0x72220,
         '8b05208e2601a8017412488d0d05fce100e8086c0fff8b050a8e2601'),
}


def supported(image):
    return image.build.sha256 in PROFILES


def formatter(profile, base, memory):
    site, resume, flags, snprintf, _ = profile
    c = _Code(memory + CODE_OFFSET)
    # Reuse the original capture frame and shadow space. This thunk has chained
    # unwind metadata referring to that native frame, and no new stack frame.
    c.rip(bytes.fromhex('f3 0f 10 0d'), memory + FORMAT_OFFSET + 0x40)  # 100.0
    for offset, argument in ((-0x7c, 0x20), (-0x78, 0x28), (-0x90, 0x30),
                             (-0x8c, 0x38), (-0x88, 0x40), (-0x84, 0x48), (-0x74, 0x50)):
        c.emit(bytes.fromhex('f3 0f 10 85') + struct.pack('<i', offset))
        if argument < 0x30:
            c.emit(bytes.fromhex('f3 0f 59 c1'))
        c.emit(bytes.fromhex('f3 0f 5a c0 f2 0f 11 44 24') + bytes([argument]))
    c.emit(bytes.fromhex('f3 0f 10 45 80 f3 0f 59 c1 f3 0f 5a d8 66 49 0f 7e d9'))
    c.emit(bytes.fromhex('48 8d 4d 90 ba 80 00 00 00'))
    c.rip(bytes.fromhex('4c 8d 05'), memory + FORMAT_OFFSET)
    c.call(base + snprintf)
    c.rip(bytes.fromhex('8b 05'), base + flags)
    c.rip(b'\xe9', base + resume)
    return c.finish()


def install(process, memory, *, unwind_slot):
    profile = PROFILES[process.image.build.sha256]
    site, resume, _, _, original = profile
    original = bytes.fromhex(original)
    if len(original) != resume - site or process.read(process.base + site, len(original)) != original:
        raise ValueError('Animation capture formatter differs from the verified build')
    code = formatter(profile, process.base, memory)
    if len(code) > 0x1000:
        raise ValueError('Animation capture formatter exceeds its code page')
    process.write(memory + CODE_OFFSET, code)
    process.write(memory + FORMAT_OFFSET, FORMAT)
    process.write(memory + FORMAT_OFFSET + 0x40, struct.pack('<f', 100.0))
    relative = memory - process.base
    process.write(memory + 0x1100 + 12 * unwind_slot, struct.pack('<III',
        relative + CODE_OFFSET, relative + CODE_OFFSET + len(code), relative + UNWIND_OFFSET))
    process.write(memory + UNWIND_OFFSET,
        bytes.fromhex('21 00 00 00') + process.image.runtime_function(site))
    process.protect(memory + CODE_OFFSET, 0x1000, 0x20)
    process.check(process.k.FlushInstructionCache(process.h, memory + CODE_OFFSET, 0x1000))
    replacement = b'\xe9' + struct.pack('<i', memory + CODE_OFFSET - process.base - site - 5)
    process.patch(process.base + site, original, replacement.ljust(len(original), b'\x90'))
    process.animation_capture_supported = True
