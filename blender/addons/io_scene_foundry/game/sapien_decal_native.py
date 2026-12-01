"""Detached Reach decal source/cache builders; no public BSP-root replacement."""
from .reach_remote_patch import _Code

SORT_BSP = 0x47b4ae0
GEOMETRY = 0x22898d0
GEOMETRY_SIZE = 168
GEOMETRY_BLOCKS = (4,16,28,40,52,76,88,100,112,124,136,156)


def collision_context(base,memory,offset,active):
    c=_Code(memory+offset)
    c.rip(b'\x48\x8b\x05',memory+active)
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','original')
    c.emit(bytes.fromhex('48 39 c2'));c.jump(b'\x0f\x85','original')
    c.rip(b'\x48\x8b\x05',memory+active+16)
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','original')
    c.emit(bytes.fromhex('48 8b d0'))
    c.label('original');c.rip(b'\xe9',base+0x44e030)
    return c.finish()


def scenario_root(base,memory,offset,active):
    c=_Code(memory+offset)
    c.rip(b'\x48\x83\x3d',memory+active,b'\x00');c.jump(b'\x0f\x84','original')
    c.rip(b'\x48\x8b\x05',memory+active+24)
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','original')
    c.emit(b'\xc3')
    c.label('original');c.rip(b'\xe9',base+0x42dd80)
    return c.finish()


def source_candidate(base,memory,offset,active,request,collector):
    """Descriptor: cloned BSP Q, datum I, BSP index I, original BSP Q,
    cloned scenario Q and scenario datum I. The caller guards its allocated
    roots, descriptors, salted tags and current map before this callback.
    """
    c=_Code(memory+offset)
    c.emit(bytes.fromhex('53 56 48 83 ec 38 48 8b d9'))
    c.rip(b'\x48\x8d\x05',memory+request)
    c.emit(bytes.fromhex('48 3b c8'));c.jump(b'\x0f\x85','bad')
    c.emit(bytes.fromhex('83 7b 0c 10'));c.jump(b'\x0f\x83','bad')
    c.rip(b'\x48\x83\x3d',memory+active,b'\x00');c.jump(b'\x0f\x85','bad')
    for at in (0,16,24):
        c.emit(bytes.fromhex('48 81 7b')+bytes([at])+bytes.fromhex('00 00 01 00'))
        c.jump(b'\x0f\x82','bad')
    c.call(base+0x42dd80);c.emit(bytes.fromhex('48 8b f0 48 3b 43 18'));c.jump(b'\x0f\x84','bad')
    c.emit(bytes.fromhex('48 8b c8 8b 53 0c'));c.call(base+0x42e140)
    c.emit(bytes.fromhex('83 f8 ff'));c.jump(b'\x0f\x84','bad')
    c.emit(bytes.fromhex('3b 43 08'));c.jump(b'\x0f\x85','bad')
    c.emit(bytes.fromhex('8b d0 b9 70 73 62 73'));c.call(base+0x3d00f0)
    c.emit(bytes.fromhex('48 3b 43 10'));c.jump(b'\x0f\x85','bad')
    c.emit(bytes.fromhex('48 3b 03'));c.jump(b'\x0f\x84','bad')
    c.rip(b'\x8b\x05',base+0x217ebb8)
    c.emit(bytes.fromhex('3b 43 20'));c.jump(b'\x0f\x85','bad')
    c.call(base+0x5daa00);c.emit(bytes.fromhex('89 44 24 20'))
    c.call(base+0x463dd0)
    c.rip(b'\x48\x8b\x05',base+SORT_BSP);c.emit(bytes.fromhex('48 89 44 24 28'))
    for at in (8,16,24,32,0):
        c.emit(bytes.fromhex('48 8b 43')+bytes([at]))
        c.rip(b'\x48\x89\x05',memory+active+at)
    c.emit(bytes.fromhex('8b 4b 20 8b 53 0c'))
    c.rip(b'\x4c\x8d\x05',memory+collector)
    c.call(base+0x4f9db0)
    # Native generation silently drops systems beyond its fixed per-cluster
    # and per-BSP buffers. Reject the detached source before touching those
    # buffers, rather than publishing an incomplete brush stroke.
    c.emit(bytes.fromhex('33 f6 c7 44 24 30 00 00 00 00'))
    c.label('cluster')
    c.emit(bytes.fromhex('48 8b 03 8b 88 38 01 00 00 81 f9 00 01 00 00'))
    c.jump(b'\x0f\x87','capacity')
    c.emit(bytes.fromhex('39 4c 24 30'));c.jump(b'\x0f\x83','build')
    c.emit(bytes.fromhex('48 8d 88 38 01 00 00 8b 54 24 30 41 b8 8c 00 00 00'))
    c.call(base+0x3cd700)
    c.emit(bytes.fromhex('0f b7 40 22 3d 00 02 00 00'));c.jump(b'\x0f\x87','capacity')
    c.emit(bytes.fromhex('03 f0 81 fe 00 18 00 00'));c.jump(b'\x0f\x87','capacity')
    c.emit(bytes.fromhex('ff 44 24 30'));c.jump(b'\xe9','cluster')
    c.label('build')
    c.emit(bytes.fromhex('8b 4b 0c'));c.call(base+0x4f9250)
    c.emit(bytes.fromhex('0f b6 f0'));c.jump(b'\xe9','cleanup')
    c.label('capacity');c.emit(bytes.fromhex('c7 43 24 02 00 00 00 33 f6'))
    c.label('cleanup');c.emit(bytes.fromhex('48 8b 44 24 28'))
    c.rip(b'\x48\x89\x05',base+SORT_BSP)
    c.emit(bytes.fromhex('33 c0'));c.rip(b'\x48\x89\x05',memory+active)
    c.call(base+0x463ec0)
    c.emit(bytes.fromhex('48 8d 4c 24 20'));c.call(base+0x5daf90)
    c.emit(bytes.fromhex('8b c6'));c.jump(b'\xe9','done')
    c.label('bad');c.emit(bytes.fromhex('33 c0'))
    c.label('done');c.emit(bytes.fromhex('48 83 c4 38 5e 5b c3'))
    return c.finish()
