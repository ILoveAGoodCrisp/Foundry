"""Names and identities shared by the GR2 and direct game instance exporters."""
from random import Random
from struct import unpack, unpack_from
from uuid import UUID


def unique_game_instance_name(name, used_names):
    candidate = name[:32]
    counter = 1
    while candidate in used_names:
        suffix = f'_{counter}'
        candidate = name[:32 - len(suffix)] + suffix
        counter += 1
    used_names.add(candidate)
    return candidate


def game_instance_guid(name):
    return str(UUID(int=Random(name).getrandbits(128)))


def game_instance_tag_id(name):
    """Tool uses Jenkins lookup3 with a seed of -1 on the ASCII GR2 GUID."""
    mask = 0xffffffff

    def rotate(value, amount):
        return ((value << amount) | (value >> (32 - amount))) & mask

    data = game_instance_guid(name).encode('ascii')
    a = b = c = 0xdeadbeef + len(data) - 1
    for offset in range(0, len(data) - 12, 12):
        x, y, z = unpack_from('<3I', data, offset)
        a, b, c = (a + x) & mask, (b + y) & mask, (c + z) & mask
        for shift in (4, 6, 8, 16, 19, 4):
            a = ((a - c) & mask) ^ rotate(c, shift)
            c = (c + b) & mask
            a, b, c = b, c, a

    x, y, z = unpack('<3I', data[-12:])
    a, b, c = (a + x) & mask, (b + y) & mask, (c + z) & mask
    for shift in (14, 11, 25, 16, 4, 14, 24):
        c = ((c ^ b) - rotate(b, shift)) & mask
        a, b, c = b, c, a
    return b if b < 0x80000000 else b - 0x100000000
