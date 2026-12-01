"""Restore the omitted H4/2AMP Backspace check in director_update.

Only Foundry's hash-verified suspended launches receive this hook, including
Sapien and Play. Use native key frames and camera cycling on the engine thread.
The native debug director still handles controller input and its camera modes.
"""
from dataclasses import dataclass
import struct

from .reach_remote_patch import _Code


@dataclass(frozen=True)
class Profile:
    site: int
    update: int
    key_frames: int
    cycle: int
    tls_index: int
    director_tls: int
    input_blocked: int


PROFILES = {
    'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6': Profile(  # H4 TagTest
        0x21bda1, 0x21e710, 0xcdfb0, 0x21c140, 0x662d918, 0x520, 0x4517c74),
    '21f1d17be5a50ed8c3b3ad4cca8bf549efc59531a8c5083a48047e503deb49ce': Profile(  # H4 Sapien
        0x539601, 0x53bf70, 0x46ad50, 0x5399a0, 0x6b64d08, 0x5a0, 0x4a4bb94),
    'b796a1249004ad1c1a7b1e482a4a92c57f4c6e342e1d769dbb25f69ebc6709a8': Profile(  # H4 TagPlay
        0x1c3656, 0x1c657c, 0xa8030, 0x1c55fc, 0, 0x170, 0x4339674),
    'f305674c1ba7417818f23d31c6161ca38e643aa3401b9f98fd6a1ff92656081a': Profile(  # H4 Sapien Play
        0x4e21e2, 0x4e5158, 0x42bb38, 0x4e4190, 0, 0x178, 0x45b82a4),
    'dfb6c46be223bb13bc7daaf294c2063bf240c8200d7c4f59d6f9e7a67a204a47': Profile(  # 2AMP TagTest
        0x217a11, 0x21a380, 0xcad00, 0x217db0, 0x4c9b478, 0x520, 0x2b467b4),
    'fffdf8f38293e9ea0bd7de09764f12e81ffba387e5e60b48be62b79b613160a8': Profile(  # 2AMP Sapien
        0x537ba1, 0x53a510, 0x4691d0, 0x537f40, 0x51d56c8, 0x5a0, 0x307d5f4),
    'cbacb4f6c5e91948f3eeb16b1422931470221eb16de4670a8f8578015bbb465b': Profile(  # 2AMP TagPlay
        0x1c106e, 0x1c3f94, 0xa5ca8, 0x1c3014, 0, 0x170, 0x29a1264),
    'a6696dea73b42c606c77eed5d73f60b4030eea1bcdce41bce4364543dd95b772': Profile(  # 2AMP Sapien Play
        0x4e0362, 0x4e32d8, 0x429b1c, 0x4e2310, 0, 0x178, 0x2c20c24),
}

CODE_OFFSET = 0x2000
BODY_OFFSET = CODE_OFFSET + 0x20
UNWIND_OFFSET = 0x11b0
UNWIND = bytes.fromhex('01 04 01 00 04 62 00 00')  # sub rsp, 0x38


def supported(image):
    return image.build.sha256 in PROFILES


def callback(p, base, memory):
    c = _Code(memory + CODE_OFFSET)
    c.rip(b'\x80\x3d', memory + 0x1008, b'\x01')
    c.jump(b'\x0f\x84', 'body')
    # Before registration (or on failure), remain a leaf and tail-call native.
    c.rip(b'\xe9', base + p.update)
    c.emit(b'\x90' * (BODY_OFFSET - CODE_OFFSET - len(c.data)))
    c.label('body')
    c.emit(bytes.fromhex('48 83 ec 38 89 4c 24 20'))
    c.call(base + p.update)  # Original active-user update always runs first.
    c.emit(b'\xb9\x1d\0\0\0')  # Engine key enum: Backspace.
    c.call(base + p.key_frames)
    c.emit(b'\x3c\x01')  # First frame only; respect native input suppression.
    c.jump(b'\x0f\x85', 'return')
    c.emit(bytes.fromhex('65 48 8b 04 25 58 00 00 00'))
    if p.tls_index:
        c.rip(b'\x8b\x15', base + p.tls_index)
        c.emit(bytes.fromhex('48 8b 04 d0'))
    else:
        c.emit(bytes.fromhex('48 8b 00'))
    c.emit(b'\x48\x8b\x80' + struct.pack('<I', p.director_tls))
    c.emit(bytes.fromhex('48 85 c0'))
    c.jump(b'\x0f\x84', 'return')
    c.emit(bytes.fromhex('8b 4c 24 20 48 69 c9 d0 01 00 00 48 03 c8 48 8b 01 ff 10'))
    c.emit(b'\x83\xf8\x05')  # Like Reach, leave Sapien's editor director alone.
    c.jump(b'\x0f\x84', 'return')
    # The existing debug-director update also reads Backspace. Consume this
    # frame before cycling, so it cannot cycle again later in the same update.
    # The engine clears this flag on its next input update (also used by Tab).
    c.rip(b'\xc6\x05', base + p.input_blocked, b'\x01')
    c.emit(bytes.fromhex('8b 4c 24 20'))
    c.call(base + p.cycle)
    c.label('return')
    c.emit(bytes.fromhex('48 83 c4 38 c3'))
    return c.finish()


def install(process, memory, *, unwind_slot):
    p = PROFILES[process.image.build.sha256]
    original = b'\xe8' + struct.pack('<i', p.update - p.site - 5)
    if process.read(process.base + p.site, 5) != original:
        raise ValueError('Debug-camera update call differs from the verified build')
    code = callback(p, process.base, memory)
    if len(code) > 0x1000:
        raise ValueError('Debug-camera callback exceeds its code region')
    process.write(memory + CODE_OFFSET, code)
    relative = memory - process.base
    process.write(memory + 0x1100 + 12 * unwind_slot, struct.pack(
        '<III', relative + BODY_OFFSET, relative + CODE_OFFSET + len(code), relative + UNWIND_OFFSET))
    process.write(memory + UNWIND_OFFSET, UNWIND)
    process.protect(memory + CODE_OFFSET, 0x1000, 0x20)
    process.check(process.k.FlushInstructionCache(process.h, memory + CODE_OFFSET, 0x1000))
    replacement = b'\xe8' + struct.pack('<i', memory + CODE_OFFSET - process.base - p.site - 5)
    process.patch(process.base + p.site, original, replacement)
