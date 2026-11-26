"""Reach route-cache refresh, preserving actors, actions and running scripts.

Verified Sapien build: actor pool TLS418, command-script pool TLS458; command
script spline selector +1e8. Cover navigation data (330e90) uses mode +24 and
spline/control-point selector +3c. These are derived choices, not authored data.
37c220 releases actor path steps; it never touches unit animation/physics state.
"""
from .reach_remote_patch import _Code


def refresh(base,memory,offset,data):
    c=_Code(memory+offset)
    c.emit(bytes.fromhex('53 56 57 41 54 41 55 41 56 41 57 48 83 ec 60 8b f1'))
    c.emit(bytes.fromhex('65 48 8b 04 25 58 00 00 00'))
    c.rip(b'\x8b\x15',base+0x3f472a8);c.emit(bytes.fromhex('4c 8b 24 d0'))
    c.rip(b'\x4c\x8d\x2d',memory+data)
    c.emit(bytes.fromhex('85 f6'));c.jump(b'\x0f\x85','after')
    # Preflight every transient selector before modifying any path or row.
    c.emit(bytes.fromhex('41 83 7d 00 ff'));c.jump(b'\x0f\x84','paths')
    c.emit(bytes.fromhex('49 8b 94 24 58 04 00 00 48 8d 4c 24 20'));c.call(base+0x1eefd0)
    c.label('check_script');c.emit(bytes.fromhex('48 8d 4c 24 20'));c.call(base+0x1ef020)
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','paths')
    c.emit(bytes.fromhex('8b 80 e8 01 00 00 83 f8 ff'));c.jump(b'\x0f\x84','check_script')
    c.emit(bytes.fromhex('41 3b 45 00'));c.jump(b'\x0f\x83','invalid')
    c.jump(b'\xe9','check_script')
    c.label('paths');c.emit(bytes.fromhex('49 8b 94 24 18 04 00 00 48 8d 4c 24 20'));c.call(base+0x1eefd0)
    c.label('path');c.emit(bytes.fromhex('48 8d 4c 24 20'));c.call(base+0x1ef020)
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','ok')
    c.emit(bytes.fromhex('8b 4c 24 28'));c.call(base+0x37c220)
    c.jump(b'\xe9','path')
    c.label('after');c.call(base+0x463dd0)
    c.emit(bytes.fromhex('41 83 7d 00 ff'));c.jump(b'\x0f\x84','actors')
    c.emit(bytes.fromhex('49 8b 94 24 58 04 00 00 48 8d 4c 24 20'));c.call(base+0x1eefd0)
    c.label('script');c.emit(bytes.fromhex('48 8d 4c 24 20'));c.call(base+0x1ef020)
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','actors')
    c.emit(bytes.fromhex('8b 90 e8 01 00 00 83 fa ff'));c.jump(b'\x0f\x84','script')
    c.emit(bytes.fromhex('41 8b 54 95 08 89 90 e8 01 00 00'));c.jump(b'\xe9','script')
    c.label('actors');c.emit(bytes.fromhex('49 8b 94 24 18 04 00 00 48 8d 4c 24 20'));c.call(base+0x1eefd0)
    c.label('actor');c.emit(bytes.fromhex('48 8d 4c 24 20'));c.call(base+0x1ef020)
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','finished')
    c.emit(bytes.fromhex('8b 74 24 28 48 8d 4c 24 40 8b d6'));c.call(base+0x35ff70)
    c.label('behaviour');c.emit(bytes.fromhex('48 8d 4c 24 40'));c.call(base+0x35ffb0)
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','request')
    c.emit(bytes.fromhex('8b 5c 24 40 49 8b 8c 24 88 04 00 00 8b d3'));c.call(base+0x1efe40)
    c.emit(bytes.fromhex('48 8b c8'));c.call(base+0x330e90)
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','behaviour')
    # NONE suppresses stale flight/volume/intersection lookups even when the
    # native evaluator defers this behaviour until its next normal update.
    c.emit(bytes.fromhex('66 c7 40 24 00 00 c7 40 3c ff ff ff ff'))
    c.emit(bytes.fromhex('8b ce 8b d3 41 b8 ff ff ff ff'));c.call(base+0x332cd0)
    c.jump(b'\xe9','behaviour')
    c.label('request');c.emit(bytes.fromhex('8b ce'));c.call(base+0x27fc70)
    c.emit(bytes.fromhex('8b ce 33 d2'));c.call(base+0x37e2e0)
    c.jump(b'\xe9','actor')
    c.label('finished');c.call(base+0x463ec0)
    c.label('ok');c.emit(bytes.fromhex('b8 01 00 00 00'));c.jump(b'\xe9','done')
    c.label('invalid');c.emit(bytes.fromhex('b8 0b 00 00 00'))
    c.label('done');c.emit(bytes.fromhex('48 83 c4 60 41 5f 41 5e 41 5d 41 5c 5f 5e 5b c3'))
    return c.finish()
