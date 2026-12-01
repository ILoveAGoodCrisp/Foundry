"""Scale Reach's default monospace debug font in an owned launch, in memory only.

The simple-font size calculation and the animation debugger's character-grid
context have separate paths. Scale both, leaving packaged UI fonts alone.
Leaf helpers live in verified, mapped .text alignment padding;
neither helper calls engine code or changes the stack/nonvolatile save layout.
"""
import math
from pathlib import Path
import struct

from .reach_runtime_patches import identify_build


# SHA-256 -> (simple-font final size calculation, grid setup, padding), file offsets.
# All four inspected standalone builds map .text at file offset + 0xC00.
PROFILES = {
    'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8':
        (0x7E5334, 0x7E556C, 0x15662B0),
    '864d71309736b9e60c065178dcf3f65a3911e313b3990778ae2a89cddbb3b57d':
        (0x7B8FA4, 0x7B91DC, 0x1349B20),
    '450dffe824dde4c9866e4448491b8b41d82995dc93159260a4def07d059e732e':
        (0x496C40, 0x496595, 0xED2770),
    '571afb472d766168201f8fdff24b4cc289dfc4de892fd3e8a16fc48c5e1b3467':
        (0x46BA9C, 0x46B3F1, 0xD64E20),
}


def patch_records(path, game, tool, scale=1.0, *, data=None):
    """Return checked (file offset, replacement, original) launch patches.

    At 1.0 no image inspection/patch is needed, including for unknown builds.
    Sapien and other games are deliberately outside this setting's scope.
    """
    scale = float(scale)
    if not math.isfinite(scale) or not 1.0 <= scale <= 4.0:
        raise ValueError('Reach Debug Font Scale must be between 1.0 and 4.0')
    if scale == 1.0 or game != 'reach' or tool not in {'tag_test', 'tag_play'}:
        return []
    if data is None:
        data = Path(path).read_bytes()
    build = identify_build(data)
    profile = PROFILES.get(build.sha256)
    if profile is None:
        raise ValueError('No verified Reach debug font patch for this tool; set Debug Font Scale to 1.0')
    size, grid, padding = profile
    calculate = bytes.fromhex('f30f59c60f28742420')
    setup = bytes.fromhex('0f28c10f28f1488bd9')
    sites = ((size, calculate), (grid, setup), (padding, bytes(68)))
    for offset, original in sites:
        if data[offset:offset + len(original)] != original:
            raise ValueError('Reach debug font instructions differ from the verified build')

    def relative(opcode, source, target):
        return opcode + struct.pack('<i', target - source - len(opcode) - 4)

    # Multiply the final size returned to both layout and glyph drawing. The
    # object's +0x44 scale also feeds native font-cache metrics; changing that
    # default would compound scaling. Preserve all native size factors here.
    code = bytearray(b'\xf3\x0f\x59\xc6')  # displaced mulss xmm0, xmm6
    code += relative(b'\xf3\x0f\x59\x05', padding + len(code), padding + 64)
    # CALL added an 8-byte return address: native [rsp+0x20] is now +0x28.
    code += b'\x0f\x28\x74\x24\x28\xc3'
    code += b'\x90' * (32 - len(code))
    # Grid: scale the incoming size once, before the native code calculates
    # glyph spacing, row/column counts and animation graph coordinates.
    code += b'\x0f\x28\xc1'  # movaps xmm0, xmm1
    code += relative(b'\xf3\x0f\x59\x05', padding + len(code), padding + 64)
    code += b'\x0f\x28\xf0\x48\x8b\xd9\xc3'  # xmm6=xmm0; rbx=rcx; ret
    code += b'\x90' * (64 - len(code))
    code += struct.pack('<f', scale)
    return [
        (padding, bytes(code), bytes(68)),
        (size, relative(b'\xe8', size, padding) + b'\x90' * 4, calculate),
        (grid, relative(b'\xe8', grid, padding + 32) + b'\x90' * 4, setup),
    ]
