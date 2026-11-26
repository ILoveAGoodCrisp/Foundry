"""Verified Reach Sapien per-squad lifecycle, without ai_initialize_for_new_map.

2a1bf0 initializes one appended squad, using the first unused pool slot.
269df0 is ai_erase's implementation; its encoded selector limits retirement.
2a4fa0 rebuilds group links, without resetting actors, tasks, patrols or cues.
"""
from .reach_remote_patch import _Code


def pool_query(base, memory, offset):
    """Bounded explicit queries for verified runtime pools and ceiling state."""
    c=_Code(memory+offset)
    c.emit(bytes.fromhex('41 b8 40 04 00 00 81 fa 48 04 00 00 44 0f 44 c2 81 fa 50 04 00 00 44 0f 44 c2'))
    for value in (0x3f0,0x3f8,0x408,0x418,0x458,0x5b8,0x7b0,0xa90):
        c.emit(b'\x81\xfa'+value.to_bytes(4,'little')+bytes.fromhex('44 0f 44 c2'))
    c.emit(bytes.fromhex('65 48 8b 04 25 58 00 00 00'))
    c.rip(b'\x8b\x15',base+0x3f472a8)
    c.emit(bytes.fromhex('48 8b 04 d0 4a 8b 04 00 48 89 01 b8 01 00 00 00 c3'))
    return c.finish()


def lifecycle(base, memory, offset, data):
    c=_Code(memory+offset)
    # Five nonvolatile pushes plus 32-byte shadow space; native calls aligned.
    c.emit(bytes.fromhex('53 56 57 41 54 41 55 48 83 ec 20'))
    c.rip(b'\x48\x8d\x1d',memory+data)
    c.emit(bytes.fromhex('85 c9'));c.jump(b'\x0f\x85','after')
    c.emit(bytes.fromhex('33 f6'))
    c.label('erase')
    c.emit(bytes.fromhex('3b 73 10'));c.jump(b'\x0f\x83','ok')
    c.emit(bytes.fromhex('8b 4c b3 14 81 c9 00 00 00 20'));c.call(base+0x269df0)
    c.emit(bytes.fromhex('ff c6'));c.jump(b'\xe9','erase')
    c.label('after')
    c.call(base+0x42dd80);c.emit(bytes.fromhex('49 89 c4'))  # R12 scenario
    c.emit(bytes.fromhex('8b 33 8b 7b 04'))
    c.emit(bytes.fromhex('65 48 8b 04 25 58 00 00 00'))
    c.rip(b'\x8b\x15',base+0x3f472a8)
    c.emit(bytes.fromhex('48 8b 04 d0 4c 8b a8 50 04 00 00'))  # R13 group pool
    c.label('groups')
    c.emit(bytes.fromhex('3b f7'));c.jump(b'\x0f\x83','squads_start')
    c.emit(bytes.fromhex('4c 89 e9'));c.call(base+0x1f02c0)
    c.emit(bytes.fromhex('0f b7 d0 4c 89 e9'));c.call(base+0x1efff0)
    # Match squads_initialize_for_new_map's group initialization exactly.
    c.emit(bytes.fromhex('48 c7 40 04 ff ff ff ff c7 40 0c ff ff ff ff c7 40 18 ff ff 00 00'))
    c.emit(bytes.fromhex('66 c7 40 15 00 00 c7 40 1c ff ff ff ff 66 c7 40 02 00 00'))
    c.emit(bytes.fromhex('ff c6'));c.jump(b'\xe9','groups')
    c.label('squads_start');c.emit(bytes.fromhex('8b 73 08 8b 7b 0c'))
    c.label('squads')
    c.emit(bytes.fromhex('3b f7'));c.jump(b'\x0f\x83','links')
    # Tag blocks use encoded allocation tokens, not raw native pointers.
    c.emit(bytes.fromhex('49 8d 8c 24 98 03 00 00 8b d6 41 b8 6c 00 00 00'))
    c.call(base+0x3cd700);c.emit(bytes.fromhex('48 89 c1'))
    c.call(base+0x2a1bf0)
    c.emit(bytes.fromhex('ff c6'));c.jump(b'\xe9','squads')
    c.label('links');c.call(base+0x2a4fa0)
    c.label('ok');c.emit(bytes.fromhex('b8 01 00 00 00 48 83 c4 20 41 5d 41 5c 5f 5e 5b c3'))
    return c.finish()
