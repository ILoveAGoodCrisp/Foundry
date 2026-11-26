"""Verified Reach objective lifecycle preserving actors and surviving task state."""
from .reach_remote_patch import _Code


def navigation_replan(base,memory,offset):
    """Release old scenario firing reservations before their rows are replaced."""
    c=_Code(memory+offset)
    c.emit(bytes.fromhex('53 56 57 48 83 ec 40 65 48 8b 04 25 58 00 00 00'))
    c.rip(b'\x8b\x15',base+0x3f472a8)
    c.emit(bytes.fromhex('48 8b 04 d0 48 8b 90 18 04 00 00 48 8d 4c 24 20'));c.call(base+0x1eefd0)
    c.label('actor');c.emit(bytes.fromhex('48 8d 4c 24 20'));c.call(base+0x1ef020)
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','done')
    c.emit(bytes.fromhex('8b 90 20 06 00 00 c1 ea 10 81 fa cc 40 00 00'));c.jump(b'\x0f\x84','actor')
    c.emit(bytes.fromhex('8b 74 24 28 8b ce ba ff ff ff ff'));c.call(base+0x2b6160)
    for rva in (0x37c220,0x334850,0x27fc70):c.emit(bytes.fromhex('8b ce'));c.call(base+rva)
    c.emit(bytes.fromhex('8b ce 33 d2'));c.call(base+0x37e2e0)
    c.jump(b'\xe9','actor')
    c.label('done');c.emit(bytes.fromhex('b8 01 00 00 00 48 83 c4 40 5f 5e 5b c3'))
    return c.finish()


def lifecycle(base,memory,offset,data,snapshot):
    c=_Code(memory+offset)
    c.emit(bytes.fromhex('53 56 57 41 54 41 55 41 56 41 57 48 83 ec 40'))
    # Seven pushes, shadow space + iterator scratch. R12 TLS, R13 mailbox.
    c.emit(bytes.fromhex('8b f1 65 48 8b 04 25 58 00 00 00'))
    c.rip(b'\x8b\x15',base+0x3f472a8);c.emit(bytes.fromhex('4c 8b 24 d0'))
    c.rip(b'\x4c\x8d\x2d',memory+data)
    c.emit(bytes.fromhex('85 f6'));c.jump(b'\x0f\x85','after')
    # Detach squads assigned to retired targets while the old links exist.
    c.emit(bytes.fromhex('49 8b 8c 24 48 04 00 00 48 8d 54 24 20 48 87 ca'));c.call(base+0x1eefd0)
    c.label('squad');c.emit(bytes.fromhex('48 8d 4c 24 20'));c.call(base+0x1ef020)
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','snapshot')
    c.emit(bytes.fromhex('48 89 c7 33 db'))
    c.label('retired');c.emit(bytes.fromhex('41 3b 5d 0c'));c.jump(b'\x0f\x83','squad')
    c.emit(bytes.fromhex('41 8b 84 9d 10 c9 00 00 8b d0 c1 ea 10 81 fa ff ff 00 00'));c.jump(b'\x0f\x85','pair')
    c.emit(bytes.fromhex('66 39 87 94 00 00 00'));c.jump(b'\x0f\x84','detach')
    c.emit(bytes.fromhex('66 39 87 98 00 00 00'));c.jump(b'\x0f\x84','detach');c.jump(b'\xe9','retired_next')
    c.label('pair');c.emit(bytes.fromhex('39 87 94 00 00 00'));c.jump(b'\x0f\x84','detach')
    c.emit(bytes.fromhex('39 87 98 00 00 00'));c.jump(b'\x0f\x84','detach')
    c.label('retired_next');c.emit(bytes.fromhex('ff c3'));c.jump(b'\xe9','retired')
    c.label('detach');c.emit(bytes.fromhex('0f b7 4c 24 28 ba ff ff ff ff 41 b8 ff ff ff ff 45 33 c9'));c.call(base+0x249ab0)
    c.jump(b'\xe9','squad')
    c.label('snapshot');c.emit(bytes.fromhex('49 8b b4 24 f8 03 00 00'))
    c.rip(b'\x48\x8d\x3d',memory+snapshot)
    c.emit(bytes.fromhex('b9 c0 5d 00 00 f3 48 a5'));c.jump(b'\xe9','ok')  # 192000 bytes
    c.label('after');c.emit(bytes.fromhex('49 8b 9c 24 f0 03 00 00 41 8b 75 00'))
    c.label('allocate');c.emit(bytes.fromhex('41 3b 75 04'));c.jump(b'\x0f\x83','bases')
    c.emit(bytes.fromhex('48 89 d9'));c.call(base+0x1f02c0)
    c.emit(bytes.fromhex('0f b7 d0 48 89 d9'));c.call(base+0x1efff0)
    c.emit(bytes.fromhex('c7 40 04 ff ff ff ff 48 c7 40 08 00 00 00 00 c7 40 10 00 00 00 00 c7 40 14 00 00 01 00 ff c6'))
    c.jump(b'\xe9','allocate')
    c.label('bases');c.emit(bytes.fromhex('33 f6'))
    c.label('base_row');c.emit(bytes.fromhex('41 3b 75 04'));c.jump(b'\x0f\x83','tasks_start')
    c.emit(bytes.fromhex('48 89 d9 8b d6'));c.call(base+0x1efff0)
    c.emit(bytes.fromhex('41 0f b7 94 75 10 00 00 00 66 89 50 02 ff c6'));c.jump(b'\xe9','base_row')
    c.label('tasks_start');c.rip(b'\x4c\x8d\x35',memory+data+0x110);c.emit(bytes.fromhex('45 33 ff'))
    c.label('task');c.emit(bytes.fromhex('45 3b 7d 08'));c.jump(b'\x0f\x83','hierarchy')
    c.emit(bytes.fromhex('41 8b 0e 41 8b 56 04'));c.call(base+0x24ab30)
    c.emit(bytes.fromhex('41 8b 46 08 83 f8 ff'));c.jump(b'\x0f\x84','next')
    c.emit(bytes.fromhex('48 63 f0 48 6b f6 3c'))
    c.rip(b'\x48\x8d\x05',memory+snapshot);c.emit(bytes.fromhex('48 03 f0 41 8b 7e 0c 48 6b ff 3c 49 03 bc 24 f8 03 00 00 b9 07 00 00 00 f3 48 a5 8b 06 89 07'))
    c.label('next');c.emit(bytes.fromhex('41 8b 0e 41 8b 56 04'));c.call(base+0x245f00)
    c.emit(bytes.fromhex('49 83 c6 10 41 ff c7'));c.jump(b'\xe9','task')
    # The validated authoring tree supplies all links/priority. Sapien's
    # startup hierarchy builder would reconnect retired root slots.
    c.label('hierarchy')
    c.label('ok');c.emit(bytes.fromhex('b8 01 00 00 00 48 83 c4 40 41 5f 41 5e 41 5d 41 5c 5f 5e 5b c3'))
    return c.finish()
