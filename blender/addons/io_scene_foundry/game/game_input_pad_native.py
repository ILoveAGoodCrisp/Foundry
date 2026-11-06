"""Emit controller forwarding through each build's stock gamepad conversion."""
import struct
from . import game_input_native as n


def h1(c,base,s,copy,zero):
    pad=base+n.DEVICE_MASK+4;raw=s+n.ACCEPTED+n.CONTROLLER_OFFSET
    zero(pad,4*0x48)
    c.absolute(b'\x83\x3d',raw,b'\x01');c.jump(b'\x0f\x85','pad_keyboard')
    copy(s+n.SAVED_PAD,pad,0x48)
    c.push(pad);c.push(raw+4);c.emit(b'\x55');c.push(0)
    c.call(base+0x1c64e0);c.emit(bytes.fromhex('83 c4 10'))
    copy(pad,s+n.SAVED_PAD,0x48);c.integer(base+n.DEVICE_TYPE,0);c.jump(b'\xe9','pad_done')
    c.label('pad_keyboard');zero(s+n.SAVED_PAD,0x48);c.integer(base+n.DEVICE_TYPE,1)
    c.label('pad_done')


def modern(c,p,base,s,copy,zero,put,ptr):
    pad=base+p['device_mask']+4;raw=s+n.ACCEPTED+n.CONTROLLER_OFFSET
    zero(pad,4*0x3c)
    c.rip(b'\x83\x3d',raw,b'\x01');c.jump(b'\x0f\x85','pad_keyboard')
    copy(s+n.SAVED_PAD,pad,0x3c)
    ptr(b'\x48\xb8',base+p['pad_aux']);c.emit(bytes.fromhex('48 89 44 24 20 31 c9 8b d5'))
    c.rip(b'\x4c\x8d\x05',raw+4);ptr(b'\x49\xb9',pad);c.call(base+p['pad_converter'])
    copy(pad,s+n.SAVED_PAD,0x3c);put(base+p['device_type'],0);c.jump(b'\xe9','pad_done')
    c.label('pad_keyboard');zero(s+n.SAVED_PAD,0x3c);put(base+p['device_type'],1)
    c.label('pad_done')


def legacy(c,p,base,s,copy,zero):
    pad=base+p['device_flags']+4;raw=s+n.ACCEPTED+n.CONTROLLER_OFFSET
    for i in range(4):zero(pad+i*0x40,0x3c)
    c.absolute(b'\x83\x3d',raw,b'\x01');c.jump(b'\x0f\x85','pad_keyboard')
    c.absolute(b'\x8b\x0d',base+p['pad_object']);c.emit(bytes.fromhex('85 c9'))
    c.jump(b'\x0f\x84','pad_unavailable')
    # H2's XInput device caches a standard XINPUT_STATE at +0x0c, with its
    # result at +8. Borrow that source only while the stock conversion reads it,
    # then restore it. Never reinterpret another DirectInput/MCC device layout.
    c.emit(bytes.fromhex('8b 01 81 78 10')+struct.pack('<I',base+p['pad_getter']))
    c.jump(b'\x0f\x85','pad_unavailable');c.emit(bytes.fromhex('8b d9'))
    copy(s+n.SAVED_PAD,pad,0x3c)
    copy(raw+4,base+p['device_type']+0x120,16)
    c.absolute(b'\xc6\x05',base+p['device_flags'],b'\x01')
    c.emit(bytes.fromhex('8d 73 08 bf')+struct.pack('<I',s+0xb60)+bytes.fromhex('b9 05 00 00 00 f3 a5 31 c0 89 43 08'))
    c.absolute(b'\xa1',s+n.SEQUENCE);c.emit(bytes.fromhex('89 43 0c'))
    for offset,source,width in ((0x10,0,2),(0x12,4,2),(0x14,6,4),(0x18,10,4)):
        c.absolute(b'\x66\xa1' if width==2 else b'\xa1',raw+4+source)
        c.emit((b'\x66' if width==2 else b'')+b'\x89\x43'+bytes([offset]))
    c.emit(b'\x55');c.call(base+p['pad_converter']);c.emit(bytes.fromhex('83 c4 04'))
    c.emit(b'\xbe'+struct.pack('<I',s+0xb60)+bytes.fromhex('8d 7b 08 b9 05 00 00 00 f3 a5'))
    copy(pad,s+n.SAVED_PAD,0x3c);c.jump(b'\xe9','pad_done')
    c.label('pad_unavailable');c.integer(s,6)
    c.label('pad_keyboard');zero(s+n.SAVED_PAD,0x3c)
    c.label('pad_done')
