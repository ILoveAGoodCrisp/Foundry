"""Reset only the script VM from cached, already-compiled Reach scenario data."""
from .reach_remote_patch import _Code


def ai_reset_callback(base,address,flag):
    c=_Code(address)
    c.rip(b'\x83\x3d',flag,b'\x01');c.jump(b'\x0f\x85','ordinary')
    c.emit(b'\xc3')
    c.label('ordinary');c.rip(b'\xe9',base+0x21a9a0)
    return c.finish()


def callback(base, address):
    # Action 1 resizes a detached tag_data. Action 0 mirrors 490a20's script
    # reset, but calls 490dd0 with force_compile=0 and diagnostic_output=0.
    # Existing compiled syntax is rebound/validated; no HSC source is compiled.
    c = _Code(address)
    c.emit(bytes.fromhex('53 48 83 ec 20 83 f9 02'));c.jump(b'\x0f\x84','window')
    c.emit(bytes.fromhex('83 f9 01'));c.jump(b'\x0f\x85','restore')
    c.emit(bytes.fromhex('48 8b ca 49 8b d0'));c.call(base+0x3cee90)
    c.emit(bytes.fromhex('0f b6 c0'));c.jump(b'\xe9','done')
    c.label('window')
    c.emit(bytes.fromhex('49 8b d9 48 8b ca ba fc ff ff ff'))
    c.rip(b'\xff\x15',base+0x17d1008)
    c.emit(bytes.fromhex('48 89 03 48 85 c0 0f 95 c0 0f b6 c0'));c.jump(b'\xe9','done')
    c.label('restore')
    c.call(base+0x45de60)
    c.rip(b'\x48\xc7\x05',base+0x4770cd0,bytes(4))
    c.rip(b'\xc7\x05',base+0x4770cd8,bytes(4))
    c.call(base+0x490880)
    c.call(base+0x45dec0)
    c.call(base+0x5b0170)
    c.emit(bytes.fromhex('31 c9 31 d2 45 31 c0'));c.call(base+0x490dd0)
    c.emit(bytes.fromhex('0f b6 d8'))
    c.call(base+0x5b0240)
    c.call(base+0x45e480)
    c.rip(b'\x48\xc7\x05',base+0x4770cd0,bytes(4))
    c.rip(b'\xc7\x05',base+0x4770cd8,bytes(4))
    c.emit(bytes.fromhex('8b c3'))
    c.label('done');c.emit(bytes.fromhex('48 83 c4 20 5b c3'))
    return c.finish()


def timer_callback(base, address, control, data):
    """Guarded private UI command, outside the in-flight engine update."""
    c=_Code(address)
    c.emit(bytes.fromhex('48 83 ec 28 b8 00 00 00 00'))
    c.rip(b'\x87\x05',data)
    c.emit(bytes.fromhex('83 f8 01'));c.jump(b'\x0f\x85','done')
    c.call(base+0x42dd80)
    c.rip(b'\x48\x3b\x05',data+8);c.jump(b'\x0f\x85','changed')
    c.emit(bytes.fromhex('31 c9'));c.call(control)
    c.rip(b'\x89\x05',data+4);c.jump(b'\xe9','ack')
    c.label('changed');c.rip(b'\xc7\x05',data+4,b'\x02\x00\x00\x00')
    c.label('ack');c.rip(b'\xc7\x05',data+16,b'\x01\x00\x00\x00')
    c.label('done');c.emit(bytes.fromhex('48 83 c4 28 c3'))
    return c.finish()


def window_callback(address, timer, data, original):
    """One private command; every ordinary message reaches the native WndProc."""
    c=_Code(address)
    c.emit(bytes.fromhex('81 fa b1 84 00 00'));c.jump(b'\x0f\x85','original')
    c.emit(bytes.fromhex('48 83 ec 28'));c.call(timer)
    c.rip(b'\x8b\x05',data+4)
    c.emit(bytes.fromhex('48 83 c4 28 c3'))
    c.label('original');c.rip(b'\xff\x25',original)
    return c.finish()
