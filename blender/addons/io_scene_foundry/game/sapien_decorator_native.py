"""Verified private Reach decorator-cache build; no public root substitution.

The caller owns cloned scenario source, BSP geometry and cluster child blocks.
Returning one means the builder ran, not that every source instance rendered:
the planner must inspect generated buffers before any visible publication.
"""
from .reach_remote_patch import _Code

COMPLETE, GEOMETRY, LIGHT = range(3)


def candidate(base,memory,offset,active,request):
    c=_Code(memory+offset)
    c.emit(bytes.fromhex('53 48 83 ec 30 48 8b d9'))
    c.rip(b'\x48\x8d\x05',memory+request)
    c.emit(bytes.fromhex('48 3b c8'));c.jump(b'\x0f\x85','bad')
    c.emit(bytes.fromhex('83 7b 0c 10'));c.jump(b'\x0f\x83','bad')
    c.emit(bytes.fromhex('83 7b 24 02'));c.jump(b'\x0f\x87','bad')
    c.rip(b'\x48\x83\x3d',memory+active,b'\x00');c.jump(b'\x0f\x85','bad')
    for at in (0,16,24):
        c.emit(bytes.fromhex('48 81 7b')+bytes([at])+bytes.fromhex('00 00 01 00'))
        c.jump(b'\x0f\x82','bad')
    c.call(base+0x42dd80)
    c.emit(bytes.fromhex('48 3b 43 18'));c.jump(b'\x0f\x84','bad')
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
    for at in (8,16,24,32,0):
        c.emit(bytes.fromhex('48 8b 43')+bytes([at]))
        c.rip(b'\x48\x89\x05',memory+active+at)
    # Match the small native scoped editor-build setting used by 498E20.
    c.emit(bytes.fromhex('48 8d 4c 24 24'));c.call(base+0x6b7880)
    c.emit(bytes.fromhex('83 7b 24 02'));c.jump(b'\x0f\x84','light')
    c.emit(bytes.fromhex('8b 4b 08 8b 53 0c 4c 8b 43 18'))
    c.call(base+0x4963d0)
    c.emit(bytes.fromhex('83 7b 24 01'));c.jump(b'\x0f\x84','release')
    # The geometry builder leaves packed lighting channels unlit and clears
    # cluster flag 4. Run the editor's separate lighting pass on the private
    # resource, before publishing any source/header to the visible renderer.
    # Native caller B1A87F: BSP datum, scenario pointer, BSP index.
    c.label('light')
    c.emit(bytes.fromhex('8b 4b 08 48 8b 53 18 44 8b 43 0c'))
    c.call(base+0xb1c6f0)
    # Lighting may cull/compact instances. Match B1A88C: sort each private
    # cluster by model and rebuild its model-start-index ranges afterwards.
    c.emit(bytes.fromhex('8b 4b 08'));c.call(base+0xb1c9e0)
    c.label('release')
    c.emit(bytes.fromhex('33 c0'));c.rip(b'\x48\x89\x05',memory+active)
    c.emit(bytes.fromhex('48 8d 4c 24 24'));c.call(base+0x6b7900)
    c.call(base+0x463ec0)
    c.emit(bytes.fromhex('48 8d 4c 24 20'));c.call(base+0x5daf90)
    c.emit(bytes.fromhex('b8 01 00 00 00'));c.jump(b'\xe9','done')
    c.label('bad');c.emit(bytes.fromhex('33 c0'))
    c.label('done');c.emit(bytes.fromhex('48 83 c4 30 5b c3'))
    return c.finish()
