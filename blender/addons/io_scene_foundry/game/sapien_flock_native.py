"""Read the selected Reach flock's native boid chain on the update thread."""
from .reach_remote_patch import _Code


LIMIT = 128
# Reach initializes its big-battle boid pool with 0x400 slots at 0x29042e.
EDIT_LIMIT = 1024
HEADER_SIZE = 24
ROW_SIZE = 24
UNWIND = bytes.fromhex('01 0f 08 00 0f 52 0b f0 09 e0 07 d0 05 c0 03 70 02 60 01 30')
ROUTE_UNWIND = bytes.fromhex('01 06 03 00 06 42 02 60 01 30 00 00')


def query(base, address, output):
    """ECX is a scenario string ID. EDX selects positions, identity, or routes.

    Native lookup resolves the runtime flock datum by name. Its first boid
    handle is at +0xac. Creature objects and big-battle boids have different
    storage but both chains retain the salted owning flock datum.
    """
    c = _Code(address)
    c.emit(bytes.fromhex('53 56 57 41 54 41 55 41 56 41 57 48 83 ec 30'))
    c.emit(bytes.fromhex('89 54 24 24'))
    c.rip(b'\x4c\x8d\x25', output)
    c.emit(bytes.fromhex('41 c7 04 24 ff ff ff ff 31 c0 49 89 44 24 04 41 89 44 24 0c 49 89 44 24 10'))
    # The native lookup only runs when the game has initialized its AI pools.
    c.emit(bytes.fromhex('65 48 8b 04 25 58 00 00 00'))
    c.rip(b'\x8b\x15', base+0x3f472a8)
    c.emit(bytes.fromhex('48 8b 34 d0 48 85 f6')); c.jump(b'\x0f\x84', 'done')
    c.emit(bytes.fromhex('48 8b 86 e8 03 00 00 48 85 c0')); c.jump(b'\x0f\x84', 'done')
    c.emit(bytes.fromhex('80 78 01 00')); c.jump(b'\x0f\x84', 'done')
    c.call(base+0x28da90)
    c.emit(bytes.fromhex('83 f8 ff')); c.jump(b'\x0f\x84', 'done')
    c.emit(bytes.fromhex('41 89 c5 8b d0 48 8b 8e 30 04 00 00')); c.call(base+0x1f07b0)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'invalid')
    c.emit(bytes.fromhex('45 89 2c 24 49 89 44 24 10 0f b7 50 02 41 89 54 24 08 8b 98 ac 00 00 00'))
    c.emit(bytes.fromhex('83 7c 24 24 01')); c.jump(b'\x0f\x84', 'done')
    c.emit(bytes.fromhex('83 fb ff')); c.jump(b'\x0f\x84', 'done')
    c.emit(bytes.fromhex('41 be ff ff ff ff f6 c2 01')); c.jump(b'\x0f\x84', 'loop_init')
    c.emit(bytes.fromhex('44 0f b7 b0 b4 00 00 00 41 83 fe 20')); c.jump(b'\x0f\x83', 'invalid')
    c.label('loop_init')
    c.emit(bytes.fromhex('49 8d 7c 24')+bytes((HEADER_SIZE,))+bytes.fromhex('41 bf')+LIMIT.to_bytes(4, 'little'))
    c.emit(bytes.fromhex('83 7c 24 24 02')); c.jump(b'\x0f\x85', 'loop')
    c.emit(bytes.fromhex('41 bf')+EDIT_LIMIT.to_bytes(4, 'little'))
    c.label('loop')
    c.emit(bytes.fromhex('83 fb ff')); c.jump(b'\x0f\x84', 'done')
    c.emit(bytes.fromhex('45 85 ff')); c.jump(b'\x0f\x84', 'truncated')
    c.emit(bytes.fromhex('41 ff cf 41 83 fe ff')); c.jump(b'\x0f\x85', 'big')
    # Normal boids are creature objects with a native object-data extension.
    c.emit(bytes.fromhex('8b cb ba 00 08 00 00')); c.call(base+0x108e870)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'invalid')
    c.emit(bytes.fromhex('83 b8 bc 01 00 00 01')); c.jump(b'\x0f\x85', 'invalid')
    c.emit(bytes.fromhex('48 89 44 24 28 48 8d 90 c0 01 00 00 8b cb')); c.call(base+0x1082fe0)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'invalid')
    c.emit(bytes.fromhex('44 39 28')); c.jump(b'\x0f\x85', 'invalid')
    c.emit(bytes.fromhex('8b 50 08 89 54 24 20 48 89 47 10'))
    c.emit(bytes.fromhex('83 7c 24 24 02')); c.jump(b'\x0f\x85', 'creature_position')
    # Route inspection uses the position lane for the checked creature object
    # address, while the extension pointer at +16 still identifies the boid.
    c.emit(bytes.fromhex('48 8b 44 24 28 48 89 47 04'))
    c.jump(b'\xe9', 'route_record')
    c.label('creature_position')
    c.emit(bytes.fromhex('48 8b 44 24 28 48 83 c0 44'))
    c.jump(b'\xe9', 'record')
    c.label('big')
    # Big-battle boids reference a slot in the flock's fixed instance array.
    c.emit(bytes.fromhex('48 8b 8e 38 04 00 00 48 85 c9')); c.jump(b'\x0f\x84', 'invalid')
    c.emit(bytes.fromhex('80 79 31 00')); c.jump(b'\x0f\x84', 'invalid')
    c.emit(bytes.fromhex('8b d3')); c.call(base+0x1f07b0)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'invalid')
    c.emit(bytes.fromhex('44 39 68 0c')); c.jump(b'\x0f\x85', 'invalid')
    c.emit(bytes.fromhex('8b 50 14 89 54 24 20 48 8d 48 0c 48 89 4f 10'))
    c.emit(bytes.fromhex('83 7c 24 24 02')); c.jump(b'\x0f\x84', 'route_record')
    c.emit(bytes.fromhex('0f bf 50 10 85 d2')); c.jump(b'\x0f\x88', 'invalid')
    c.emit(bytes.fromhex('48 8b 86 b8 0a 00 00 48 85 c0')); c.jump(b'\x0f\x84', 'invalid')
    c.emit(bytes.fromhex('41 6b ce 2c 3b 54 08 0c')); c.jump(b'\x0f\x83', 'invalid')
    c.emit(bytes.fromhex('41 8b ce')); c.call(base+0x112de60)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'invalid')
    c.label('record')
    c.emit(bytes.fromhex('48 8b 08 48 89 4f 04 8b 48 08 89 4f 0c'))
    c.label('route_record')
    c.emit(bytes.fromhex('89 1f 48 83 c7')+bytes((ROW_SIZE,))+bytes.fromhex('41 ff 44 24 04 8b 5c 24 20'))
    c.jump(b'\xe9', 'loop')
    c.label('truncated'); c.emit(bytes.fromhex('41 c7 44 24 0c 01 00 00 00')); c.jump(b'\xe9', 'done')
    c.label('invalid'); c.emit(bytes.fromhex('41 c7 44 24 0c 02 00 00 00'))
    c.label('done')
    c.emit(bytes.fromhex('b8 01 00 00 00 48 83 c4 30 41 5f 41 5e 41 5d 41 5c 5f 5e 5b c3'))
    return c.finish()


def assign_routes(base, address, data):
    """Apply verified flock destinations after authored headers and lanes publish."""
    c = _Code(address)
    c.emit(bytes.fromhex('53 56 48 83 ec 28'))
    c.rip(b'\x48\x8d\x1d', data)
    c.emit(bytes.fromhex('8b 33 48 83 c3 08'))
    c.call(base+0x463dd0)
    c.label('next')
    c.emit(bytes.fromhex('85 f6')); c.jump(b'\x0f\x84', 'done')
    # struct { uint64 boid; uint32 flock; int16 destination; uint16 pad; }
    c.emit(bytes.fromhex('48 8b 13 8b 4b 08 44 0f bf 43 0c'))
    c.call(base+0x28a350)
    c.emit(bytes.fromhex('48 83 c3 10 ff ce')); c.jump(b'\xe9', 'next')
    c.label('done')
    c.call(base+0x463ec0)
    c.emit(bytes.fromhex('48 83 c4 28 5e 5b c3'))
    return c.finish()
