"""Select unnamed capture origins in the exact, verified tool builds.

The native named-origin setter resolves a name to one salted object datum.
After clearing that setting while capture is inactive, set the same datum slot
directly. The engine retains its normal per-frame origin subtraction.
"""
from dataclasses import dataclass
import struct


@dataclass(frozen=True)
class Profile:
    object: int
    flag: int
    name: int
    recording: int
    setter: int
    instructions: str


PROFILES = {
    'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8':
        Profile(0x2168088, 0x216808c, 0x5b8bd70, 0x5b8bd74, 0xe3a5bd,
                '448935c4da3201448935c1da3201'),
    'c3c9521c7f5ee6669807072e97f5298a26b84de84153c11605baff9958fc1718':
        Profile(0x24df368, 0x24df36c, 0x63a3680, 0x63a3684, 0x1197c6d,
                '448935f4763401448935f1763401'),
    '450dffe824dde4c9866e4448491b8b41d82995dc93159260a4def07d059e732e':
        Profile(0x16a4770, 0x16a476c, 0x5549e40, 0x5549e48, 0x924131,
                '44893d3806d80044893d2d06d800'),
    '1fda21569b38c189ec88124c1a682dcced8fbee11acfd4d2605f46663b26175b':
        Profile(0x19082ec, 0x19082f0, 0x5838d28, 0x5838d2c, 0xbeb5d9,
                '44893d0ccdd10044893d09cdd100'),
    'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6':
        Profile(0x25dc8b0, 0x25dc8b4, 0x6628a44, 0x6628a48, 0xf7f069,
                '892d41d86501892d3fd86501'),
    'dfb6c46be223bb13bc7daaf294c2063bf240c8200d7c4f59d6f9e7a67a204a47':
        Profile(0x25deb38, 0x25deb3c, 0x4c96544, 0x4c96548, 0xf7c7b9,
                '892d79236601892d77236601'),
}


def profile(process):
    digest = getattr(getattr(getattr(process, 'image', None), 'build', None), 'sha256', '')
    spec = PROFILES.get(digest)
    if spec is None:
        raise ValueError('Object capture origins require a verified Foundry-connected tool build')
    code = bytes.fromhex(spec.instructions)
    if process.read(process.base + spec.setter, len(code)) != code:
        raise ValueError('Capture origin code differs from the verified build')
    return spec


def require_idle(process):
    spec = profile(process)
    if process.read(process.base + spec.recording, 1) != b'\0':
        raise ValueError('Stop the in-game animation recording before changing its origin')
    return spec


def set_object(process, datum):
    if type(datum) is not int or not 0 <= datum < 0xffffffff:
        raise ValueError('The capture origin must be an existing object')
    spec = require_idle(process)
    for offset, expected in ((spec.object, b'\xff' * 4), (spec.flag, b'\xff' * 4),
                             (spec.name, b'\0' * 4)):
        if process.read(process.base + offset, 4) != expected:
            raise ValueError('Clear the previous named capture origin before selecting an object')
    value = struct.pack('<I', datum)
    process.write(process.base + spec.object, value)
    if process.read(process.base + spec.object, 4) != value:
        raise RuntimeError('The game did not retain the selected capture origin')
