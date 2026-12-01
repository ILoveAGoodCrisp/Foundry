"""Verified, process-only MCC appearance hooks for the other editing kits.

Each hook extends the native local-profile builder, so the appearance is also
used after map changes/respawns. Whole-image hashes and every overwritten byte
are checked before launch. Offsets below are file offsets (.text RVA = +C00).
No executable, source tag, or MCC profile is written on disk.
"""
from dataclasses import dataclass
import hashlib
from pathlib import Path
import struct


@dataclass(frozen=True)
class Build:
    game: str
    tool: str
    hook: int
    original: bytes
    padding: int
    capacity: int
    register: int


BUILDS = {
    '59a78f2c96034d7ceb5d710505b2b36813aa141fc81a083e3f952973dbce4602':
        Build('halo3', 'tag_test', 0x979e75, bytes.fromhex('488b5c2470'), 0xf3cd90, 112, 12),
    '0830110923897f72853585db3970d367f85a01aecc7f79be430a864aedbe6896':
        Build('halo3', 'tag_play', 0x97b6c9, bytes.fromhex('488b5c2470'), 0xf46780, 128, 13),
    '354ec94158aecce3e9d0f6463023ad5fa6d2afe49b390e6067ebc17465c63c2d':
        Build('halo3odst', 'tag_test', 0x9de849, bytes.fromhex('498d4c2416'), 0xfe0bec, 20, 12),
    '939d481ef50f3f85e561f99007abba877cca13bcc9dbcf53004d34d28a0dc521':
        Build('halo3odst', 'tag_play', 0x9dc7e6, bytes.fromhex('488b5c2470'), 0xfecd80, 128, 13),
    'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6':
        Build('halo4', 'tag_test', 0x9511f4, bytes.fromhex('488b4c2450'), 0x1862f80, 128, 12),
    'b796a1249004ad1c1a7b1e482a4a92c57f4c6e342e1d769dbb25f69ebc6709a8':
        Build('halo4', 'tag_play', 0x83325e, bytes.fromhex('488b4df84833cc'), 0x1452f80, 128, 7),
    'dfb6c46be223bb13bc7daaf294c2063bf240c8200d7c4f59d6f9e7a67a204a47':
        Build('halo2a', 'tag_test', 0x94e9d4, bytes.fromhex('488b4c2450'), 0x1862180, 128, 12),
    'cbacb4f6c5e91948f3eeb16b1422931470221eb16de4670a8f8578015bbb465b':
        Build('halo2a', 'tag_play', 0x8223c6, bytes.fromhex('488b4df84833cc'), 0x1454380, 128, 7),
}
CE = 'fc9e2b6193c6f6d9ff988278b0d39a983747f3fdbdeca7cafadd28f1f0c53e73'
H2 = {
    'd0b71186d3948c48ddd02e2ccb88fa13e77e25a3d8f7fa60922f23a2a0073e36': (0x6aa2e-0xc00, 0x34de0-0xc00, 0x7a5380),
    'c29f416780aec399c2412f708c32ccc10e6d6dae90a39400702e9ed9830ce35a': (0x7dc1e-0xc00, 0x48f70-0xc00, 0x812380),
}


def _branch(opcode, source, target):
    return opcode + struct.pack('<i', target-source-5)


def _memory_op(opcode, register, offset, value, width=1):
    # No RIP-relative operands, stack changes, or volatile register clobbers.
    prefix = b'\x66' if width == 2 else b''
    if register >= 8:
        prefix += b'\x41'
    base = register & 7
    modrm = 0x40 | base
    address = bytes((modrm, 0x24, offset)) if base == 4 else bytes((modrm, offset))
    return prefix + bytes((opcode,)) + address + value


def _writes(appearance, register, *, flags=True, writes=None):
    code = bytearray()
    if flags and appearance.flags_mask:
        base = register & 7
        prefix = b'\x41' if register >= 8 else b''
        address = bytes((0x20 | base, 0x24)) if base == 4 else bytes((0x20 | base,))
        # AND [register],~mask; OR [register],value. R13 needs disp8=0.
        if base == 5:
            address = b'\x65\0'
        code += prefix + b'\x80' + address + bytes((255 ^ appearance.flags_mask,))
        if appearance.flags_value:
            address = bytes((0x08 | base, 0x24)) if base == 4 else bytes((0x08 | base,))
            if base == 5:
                address = b'\x4d\0'
            code += prefix + b'\x80' + address + bytes((appearance.flags_value,))
    values = dict(appearance.writes if writes is None else writes)
    while values:
        offset = min(values)
        width = next((n for n in (4, 2) if all(offset+i in values for i in range(n))), 1)
        raw = bytes(values.pop(offset+i) for i in range(width))
        code += _memory_op(0xc6 if width == 1 else 0xc7, register, offset, raw, width)
    return bytes(code)


def _odst_test(appearance, build):
    # This image has only 20 unused text bytes. Override scalar loads in place,
    # then write its four character/helmet selections in a 19-byte leaf helper.
    records = []
    for offset, at, original in (
        (1, 0x9df353, '0fb683c4020000'), (2, 0x9df35f, '0fb683c8020000'),
        (3, 0x9df36b, '0fb683cc020000'), (4, 0x9df377, '8b83d0020000'),
    ):
        if offset in appearance.writes:
            old = bytes.fromhex(original)
            records.append((at-0xc00, (b'\xb8'+struct.pack('<I', appearance.writes[offset])).ljust(len(old), b'\x90'), old))
    records.append((0x9df34b-0xc00, bytes((0xb0, appearance.flags_value & 1)), b'\x24\x01'))
    armor = {k:v for k,v in appearance.writes.items() if 0x0e <= k < 0x16}
    code = build.original + _writes(appearance, build.register, flags=False, writes=armor)
    return code, records


def patch_records(path, game, tool, appearance, *, data=None):
    for offset, value in appearance.writes.items():
        if type(offset) is not int or not 0 <= offset < 64 or type(value) is not int or not 0 <= value < 256:
            raise ValueError('Invalid MCC player appearance')
    if not 0 <= appearance.flags_mask <= 3 or appearance.flags_value & ~appearance.flags_mask:
        raise ValueError('Invalid MCC player appearance flags')
    data = Path(path).read_bytes() if data is None else data
    digest = hashlib.sha256(data).hexdigest()
    if game == 'halo1' and tool == 'tag_test' and digest == CE:
        # The default profile's colour is a short at +11A. EAX is overwritten
        # immediately afterwards; push imm8/pop eax preserves the native stack.
        index = appearance.writes.get(0)
        records = [] if index is None else [(0x467a37-0xc00, bytes((0x6a,index,0x58)), bytes.fromhex('83c8ff'))]
    elif game == 'halo2' and tool == 'tag_test' and digest in H2:
        hook, original_target, padding = H2[digest]
        # Standalone game-options creation clears each local appearance here;
        # the external MCC user-profile getter is not used by TagTest. Forward
        # the output argument to the native initializer, then set its choices.
        code = bytes.fromhex('ff742404')
        code += _branch(b'\xe8', padding+len(code), original_target)
        code += bytes.fromhex('83c4048b4c2404')
        code += _writes(appearance, 1, flags=False) + b'\xc3'
        records = [(padding, code.ljust(128,b'\0'), bytes(128)),
                   (hook, _branch(b'\xe8',hook,padding), _branch(b'\xe8',hook,original_target))]
    else:
        build = BUILDS.get(digest)
        if build is None or (build.game, build.tool) != (game, tool):
            raise ValueError('MCC launch appearance is unavailable for this editing-kit build')
        extra = []
        if game == 'halo3odst' and tool == 'tag_test':
            code, extra = _odst_test(appearance, build)
        else:
            code = _writes(appearance, build.register) + build.original
        code += _branch(b'\xe9', build.padding+len(code), build.hook+len(build.original))
        if len(code) > build.capacity:
            raise ValueError('MCC appearance exceeds its verified helper storage')
        records = [(build.padding,code.ljust(build.capacity,b'\0'),bytes(build.capacity)),
                   (build.hook,_branch(b'\xe9',build.hook,build.padding).ljust(len(build.original),b'\x90'),build.original), *extra]
    for offset, replacement, original in records:
        if len(replacement) != len(original) or data[offset:offset+len(original)] != original:
            raise ValueError('MCC profile instructions differ from the verified build')
    return records
