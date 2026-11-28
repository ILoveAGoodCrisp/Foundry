"""Read-only loaded scenario lookup for hash-verified H2+ tool processes.

Follow the native scenario/tag-name getters; never use launch arguments,
queued map names, HaloScript string replies, or a command connection.
"""
from dataclasses import dataclass
import struct

from mantini_core.mantini_spatial import scenario_key


@dataclass(frozen=True)
class MapProfile:
    loaded: int
    datum: int
    names: int
    salted: bool
    checks: tuple
    game: str = 'reach'
    style: str = 'reach'
    secondary: int = 0
    owner: int = 0


MAP_PROFILES = {
    'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8': MapProfile(
        0x3D85130, 0x1E04BF8, 0x3F45C20, True,
        ((0x87A24, '48833d04d7cf0300'), (0x8A334, '8b0dbea8d701'), (0xEE3B6, '488b0d6378e503'))),
    'c3c9521c7f5ee6669807072e97f5298a26b84de84153c11605baff9958fc1718': MapProfile(
        0x466D510, 0x217EBB8, 0x4597A00, True,
        ((0x42DEB4, '48833d54f6230400'), (0x4307C4, '8b0deee3d401'), (0x3D0386, '488b0d73761c04'))),
    '450dffe824dde4c9866e4448491b8b41d82995dc93159260a4def07d059e732e': MapProfile(
        0x1897E30, 0x14C6E14, 0x4DAA9C8, False,
        ((0x14B6BF, '48833d69c7740100'), (0x3FD64, '8b0daa704801'), (0x76966, '488b1d5b40d304'))),
    '1fda21569b38c189ec88124c1a682dcced8fbee11acfd4d2605f46663b26175b': MapProfile(
        0x1E59F88, 0x172BCA4, 0x5099548, False,
        ((0x3A9FA7, '48833dd9ffaa0100'), (0x337CAC, '8b0df23f3f01'), (0x2F2B1A, '488b1d276ada04'))),
}

# Exact installed Tag Test/Sapien/Play builds, including both H2 kits.
MAP_PROFILES.update({
    'd0b71186d3948c48ddd02e2ccb88fa13e77e25a3d8f7fa60922f23a2a0073e36': MapProfile(
        0xb0c2d4, 0xa41180, 0xb5fbf4, True,
        ((0x119c6, '833dd4c2f00000'), (0x10bb0, 'a18011e400'), (0x60856, 'ff35f4fbf500')),
        game='halo2', style='halo2'),
    '9bc9bf6e325b84ba055f744b34c0e1104b0bb34de5d3ad9afe381af0c6549cfe': MapProfile(
        0xcf2ae4, 0xb1b0c8, 0xcc20ec, True,
        ((0x1bec16, '833de42a0f0100'), (0x1bdde0, 'a1c8b0f100'), (0x168ef6, 'ff35ec200c01')),
        game='halo2', style='halo2'),
    'c29f416780aec399c2412f708c32ccc10e6d6dae90a39400702e9ed9830ce35a': MapProfile(
        0xb85d24, 0xabe478, 0xbd803c, True,
        ((0x19ad6, '833d245df80000'), (0x18850, 'a178e4eb00'), (0x72e66, 'ff353c80fd00')),
        game='halo2', style='halo2'),
    'ada90269ad2952e9c05b1b58ff731fd6674fffff24368f27c64a37a27d5386da': MapProfile(
        0xc263ac, 0xa52718, 0xbf706c, True,
        ((0x1e0ab6, '833dac63020100'), (0x812cc, 'a11827e500'), (0x192c56, 'ff356c70ff00')),
        game='halo2', style='halo2'),
    '59a78f2c96034d7ceb5d710505b2b36813aa141fc81a083e3f952973dbce4602': MapProfile(
        0x2f1abc0, 0x159fcc4, 0x3154220, True,
        ((0x2d3a0d, '48833dab71c40200'), (0x2d4e74, '8b0d4aae2c01'), (0x3311c6, '488b0d5330e202')),
        game='halo3', style='legacy'),
    'd1a233d039551520225dbe3a2d97fa3d676c52a4b706094a2a677577b26cd8d1': MapProfile(
        0x3758000, 0x1338238, 0x36b34b8, True,
        ((0x3dbfbd, '48833d3bc0370300'), (0xa845b, '8b0dd7fd2801'), (0x399306, '488b0daba13103')),
        game='halo3', style='legacy'),
    '0830110923897f72853585db3970d367f85a01aecc7f79be430a864aedbe6896': MapProfile(
        0x2e98800, 0x1577804, 0x30a7d98, False,
        ((0x2c09fd, '48833dfb7dbd0200'), (0x2c1f04, '8b0dfa582b01'), (0x318550, '488b0541f8d802')),
        game='halo3', style='legacy'),
    '631e357ed37ca4c5b3aec450679646749619a9aa3ce04d8570abf15e7929cf1d': MapProfile(
        0x3602f30, 0x130cc48, 0x355e880, False,
        ((0x3bd74d, '48833ddb57240300'), (0xa48db, '8b0d67832601'), (0x37bdb0, '488b05c92a1e03')),
        game='halo3', style='legacy'),
    '354ec94158aecce3e9d0f6463023ad5fa6d2afe49b390e6067ebc17465c63c2d': MapProfile(
        0x3020f38, 0x166caa8, 0x325e550, True,
        ((0x2f505d, '48833dd3bed20200'), (0x2f6504, '8b0d9e653701'), (0x353c66, '488b0de3a8f002')),
        game='halo3odst', style='legacy'),
    'ecc54b409fd2c35c32d76598b8bdf7119150f2ebac559242daf884fe527d8f1c': MapProfile(
        0x308d888, 0x14073b8, 0x2fe81d8, True,
        ((0x427fad, '48833dd358c60200'), (0xb496b, '8b0d472a3501'), (0x3e4f86, '488b0d4b32c002')),
        game='halo3odst', style='legacy'),
    '939d481ef50f3f85e561f99007abba877cca13bcc9dbcf53004d34d28a0dc521': MapProfile(
        0x2f9c510, 0x16414e4, 0x31afa68, False,
        ((0x2de06d, '48833d9be4cb0200'), (0x2df5a4, '8b0d3a1f3601'), (0x336f20, '488b05418be702')),
        game='halo3odst', style='legacy'),
    'c05d0d6958ec69e93b3c04f65160ec97a2ae45c72481f4e4d515796f3293cb35': MapProfile(
        0x2f333c0, 0x13de178, 0x2e8dd70, False,
        ((0x4082bd, '48833dfbb0b20200'), (0xb058b, '8b0de7db3201'), (0x3c6c60, '488b050971ac02')),
        game='halo3odst', style='legacy'),
    'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6': MapProfile(
        0x428f4a0, 0x21e5854, 0x45b9390, True,
        ((0x9d43e, '488b055b201f04'), (0xa2080, '833dcd371402ff'), (0xa2054, '488b0d85d51e04'), (0xe6fac, '488b0ddd234d04'), (0xe6f4b, '488b0d46244d04')),
        game='halo4', style='corinth', secondary=0x45b9398, owner=0x428f5e0),
    '21f1d17be5a50ed8c3b3ad4cca8bf549efc59531a8c5083a48047e503deb49ce': MapProfile(
        0x49001d8, 0x24c4b0c, 0x47c20e8, True,
        ((0x46023e, '488b0593ff4904'), (0x464e20, '833de5fc0502ff'), (0x464df4, '488b0d25b54904'), (0x41569c, '488b0d45ca3a04'), (0x41563b, '488b0daeca3a04')),
        game='halo4', style='corinth', secondary=0x47c20f0, owner=0x4900320),
    'b796a1249004ad1c1a7b1e482a4a92c57f4c6e342e1d769dbb25f69ebc6709a8': MapProfile(
        0x6053880, 0x1e3b550, 0x2223490, False,
        ((0x7c783, '488b05f670fd05'), (0x7b187, '8b05c303dc01'), (0x7b164, '488b05fd86fd05'), (0xb4d2d, '488b1d5ce71602'), (0xb4ca2, '488b3defe71602')),
        game='halo4', style='corinth', secondary=0x2223498, owner=0x6053868),
    'f305674c1ba7417818f23d31c6161ca38e643aa3401b9f98fd6a1ff92656081a': MapProfile(
        0x6439860, 0x20fde30, 0x24f3b30, False,
        ((0x434076, '488b05e3570006'), (0x432abf, '8b056bb3cc01'), (0x432a9c, '488b05ad6d0006'), (0x3e69dd, '488b1d4cd11002'), (0x3e6952, '488b3ddfd11002')),
        game='halo4', style='corinth', secondary=0x24f3b38, owner=0x6439850),
    'dfb6c46be223bb13bc7daaf294c2063bf240c8200d7c4f59d6f9e7a67a204a47': MapProfile(
        0x28bdfc8, 0x21e6844, 0x2c1c9f0, True,
        ((0x9a16e, '488b05533e8202'), (0x9edb0, '833d8d7a1402ff'), (0x9ed84, '488b0d85f38102'), (0xe261c, '488b0dcda3b302'), (0xe25bb, '488b0d36a4b302')),
        game='halo2a', style='corinth', secondary=0x2c1c9f8, owner=0x28be110),
    'fffdf8f38293e9ea0bd7de09764f12e81ffba387e5e60b48be62b79b613160a8': MapProfile(
        0x2f31c38, 0x24c8b6c, 0x2df3b38, True,
        ((0x45e6be, '488b057335ad02'), (0x4632a0, '833dc5580602ff'), (0x463274, '488b0d05ebac02'), (0x413adc, '488b0d55009e02'), (0x413a7b, '488b0dbe009e02')),
        game='halo2a', style='corinth', secondary=0x2df3b40, owner=0x2f31d80),
    'cbacb4f6c5e91948f3eeb16b1422931470221eb16de4670a8f8578015bbb465b': MapProfile(
        0x46fb080, 0x1e41770, 0x222a110, False,
        ((0x7a513, '488b05660b6804'), (0x78f17, '8b055388dc01'), (0x78ef4, '488b056d216804'), (0xb283d, '488b1dcc781702'), (0xb27b2, '488b3d5f791702')),
        game='halo2a', style='corinth', secondary=0x222a118, owner=0x46fb068),
    'a6696dea73b42c606c77eed5d73f60b4030eea1bcdce41bce4364543dd95b772': MapProfile(
        0x4ae1dc8, 0x2104df0, 0x24fb550, False,
        ((0x432042, '488b057ffd6a04'), (0x430a8b, '8b055f43cd01'), (0x430a68, '488b0549136b04'), (0x3e4a31, '488b1d186b1102'), (0x3e49a6, '488b3dab6b1102')),
        game='halo2a', style='corinth', secondary=0x24fb558, owner=0x4ae1db8),
})


@dataclass(frozen=True)
class LoadedMap:
    name: str = ''
    datum: int = 0xFFFFFFFF
    address: int = 0


def check_bytes(profile, code, base):
    """Account for loader relocation of H2's absolute x86 operands."""
    expected = bytearray.fromhex(code)
    if profile.style == 'halo2':
        offset = 1 if expected[0] == 0xA1 else 2
        address = struct.unpack_from('<I', expected, offset)[0] + base - 0x400000
        struct.pack_into('<I', expected, offset, address)
    return bytes(expected)


def loaded_map(session, *, tag_datum=None):
    process = session.process
    profile = MAP_PROFILES.get(process.image.build.sha256)
    if profile is None or profile.game != session.protocol.game:
        raise ValueError('Automatic map detection is unavailable for this tool build')
    base = process.base
    if getattr(process, '_scenario_map_profile', None) != profile:
        for rva, code in profile.checks:
            expected = check_bytes(profile, code, base)
            if process.read(base + rva, len(expected)) != expected:
                raise ValueError('Map lookup differs from the verified tool build')
        process._scenario_map_profile = profile

    pointer_format = '<I' if profile.style == 'halo2' else '<Q'
    pointer_size = struct.calcsize(pointer_format)
    limit = 0xFFFFFFFF if pointer_size == 4 else 0x00007FFFFFFFFFFF

    def read(address, size):
        if not 0x10000 <= address <= limit - size:
            raise ValueError('Map data is not ready')
        data = process.read(address, size)
        if len(data) != size:
            raise ValueError('Map data could not be read completely')
        return data

    def pointer(address):
        return struct.unpack(pointer_format, read(address, pointer_size))[0]

    def integer(address):
        return struct.unpack('<I', read(address, 4))[0]

    def state():
        loaded = pointer(base + profile.loaded)
        datum = integer(base + profile.datum)
        table = pointer(base + profile.names)
        secondary = owner = tag = 0
        if profile.style == 'corinth':
            secondary = pointer(base + profile.secondary)
            owner = pointer(base + profile.owner)
            if loaded and owner:
                tag = pointer(owner + 0x10)
                # Match scenario_get_name: the owner's source tag takes
                # precedence; the global datum is its documented fallback.
                if tag:
                    source = integer(tag)
                    if source != 0xFFFFFFFF:
                        datum = source
        return loaded, datum, table, secondary, owner, tag

    initial = address, datum, array, secondary, _, _ = state()
    if tag_datum is not None:
        datum = tag_datum
    if not address or datum == 0xFFFFFFFF:
        if state() != initial:
            raise ValueError('Map is changing')
        return LoadedMap()

    # Keep every structure used by the lookup so a concurrent map load/tag
    # reload cannot produce a mixture of old and new metadata.
    observed = []

    def snapshot(address, size):
        data = read(address, size)
        observed.append((address, data))
        return data

    index = datum & 0xFFFF
    if profile.style == 'corinth':
        high_header = snapshot(secondary, 0x58)
        high_count = struct.unpack_from('<i', high_header, 0x48)[0]
        if not 0 <= high_count <= 0x7FFF:
            raise ValueError('Map name tables are loading')
        if index >= 0x7FFF - high_count:
            array, index = secondary, 0x7FFE - index

    if profile.style == 'halo2':
        header = snapshot(array, 0x48)
        stride = struct.unpack_from('<i', header, 0x24)[0]
        count = struct.unpack_from('<i', header, 0x38)[0]
        offset = struct.unpack_from('<i', header, 0x44)[0]
        data, valid = array + offset if offset else 0, header[0x29]
    elif profile.style == 'legacy':
        header = snapshot(array, 0x50)
        stride = struct.unpack_from('<i', header, 0x24)[0]
        count = struct.unpack_from('<i', header, 0x3C)[0]
        data, valid = struct.unpack_from('<Q', header, 0x48)[0], header[0x29]
    else:
        header = snapshot(array, 0x58)
        stride = struct.unpack_from('<Q', header, 0x20)[0]
        count = struct.unpack_from('<i', header, 0x44)[0]
        data, valid = struct.unpack_from('<Q', header, 0x50)[0], header[0x31]
    row_size = pointer_size * 2
    if (not valid or not 0 <= index < count <= 65536 or not row_size <= stride <= 4096
            or not 0x10000 <= data <= limit):
        raise ValueError('Map names are loading')
    row = snapshot(data + stride * index, row_size)
    if profile.salted and struct.unpack_from('<H', row)[0] != datum >> 16:
        raise ValueError('Map name changed while reading')
    name_address = struct.unpack_from(pointer_format, row, pointer_size)[0]
    raw = bytearray()
    while len(raw) < 256:
        cursor = name_address + len(raw)
        chunk = read(cursor, min(32, 256 - len(raw), 4096 - (cursor & 4095)))
        part = chunk.split(b'\0', 1)[0]
        observed.append((cursor, chunk[:len(part) + 1]))
        raw.extend(part)
        if b'\0' in chunk:
            break
    else:
        raise ValueError('Loaded map name is too long')
    name = scenario_key(raw.decode('ascii'))
    if not name or any(ord(c) < 32 for c in name):
        raise ValueError('Loaded map name is invalid')
    if state() != initial or any(read(location, len(value)) != value for location, value in observed):
        raise ValueError('Map changed while reading')
    return LoadedMap(name, datum, address)
