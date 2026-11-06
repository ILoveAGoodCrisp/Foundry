"""H3/ODST/Reach/H4/H2AMP input callbacks on the native engine thread."""
import struct
from . import game_input_native as n
from .dropped_object_native import CONTEXT
from .dropped_object_data import TICK_PROFILES
from .scenario_live import MAP_PROFILES

FULL_MAP,GAME_TIME=0x20,0x28
RAW_MOUSE,SAVED_MOUSE=0xa00,0xa40
RUNTIME=0x2000
UNWIND=bytes.fromhex('01 10 09 00 10 62 0c f0 0a e0 08 d0 06 c0 04 70 03 60 02 50 01 30 00 00')


def code(p,base,memory,remote_state,model_memory,rtl):
    from .reach_remote_patch import _Code
    s=memory+0x1000;meta=memory+RUNTIME
    c=_Code(memory)
    def put(at,value):c.rip(b'\xc7\x05',at,struct.pack('<I',value))
    def ptr(op,value):c.emit(op+struct.pack('<Q',value))
    def copy(source,target,size):
        ptr(b'\x48\xbe',source);ptr(b'\x48\xbf',target)
        c.emit(b'\xb9'+struct.pack('<I',size//4)+b'\xf3\xa5')
    def zero(target,size):
        c.emit(b'\x31\xc0');ptr(b'\x48\xbf',target)
        c.emit(b'\xb9'+struct.pack('<I',size//4)+b'\xf3\xab')
    # Eight nonvolatile pushes plus a 0x38 allocation, with Windows shadow space.
    c.emit(bytes.fromhex('53 55 56 57 41 54 41 55 41 56 41 57 48 83 ec 38'))
    c.call(base+p['update'])
    c.emit(bytes.fromhex('0f 11 44 24 28 fc'))
    c.rip(b'\x83\x3d',meta,b'\x01');c.jump(b'\x0f\x84','registered')
    c.rip(b'\x48\x8d\x0d',meta+0x20);c.emit(b'\xba\x01\0\0\0')
    ptr(b'\x49\xb8',base);ptr(b'\x48\xb8',rtl);c.emit(b'\xff\xd0')
    c.emit(b'\x84\xc0');c.jump(b'\x0f\x84','registration_failed')
    put(meta,1)
    c.label('registered');put(s+n.BUSY,1)
    c.rip(b'\x83\x3d',s,b'\x01');c.jump(b'\x0f\x85','release')
    c.rip(b'\x8b\x05',remote_state);c.rip(b'\x3b\x05',s+12);c.jump(b'\x0f\x85','context')
    world=MAP_PROFILES[p['digest']]
    c.rip(b'\x48\x8b\x05',base+world.loaded)
    c.rip(b'\x48\x3b\x05',s+FULL_MAP);c.jump(b'\x0f\x85','context')
    c.rip(b'\x8b\x0d',base+world.datum)
    if world.owner:
        c.rip(b'\x48\x8b\x05',base+world.owner);c.emit(b'\x48\x85\xc0');c.jump(b'\x0f\x84','datum')
        c.emit(bytes.fromhex('48 8b 40 10 48 85 c0'));c.jump(b'\x0f\x84','datum')
        c.emit(bytes.fromhex('8b 10 83 fa ff 0f 45 ca'))
    c.label('datum');c.rip(b'\x3b\x0d',s+20);c.jump(b'\x0f\x85','context')
    c.rip(b'\x8b\x05',model_memory+CONTEXT+12)
    c.rip(b'\x3b\x05',s+24);c.jump(b'\x0f\x85','context')
    index,slot,tick=TICK_PROFILES[p['digest']]
    c.emit(bytes.fromhex('65 48 8b 04 25 58 00 00 00 48 85 c0'));c.jump(b'\x0f\x84','context')
    c.rip(b'\x8b\x0d',base+index)
    c.emit(bytes.fromhex('81 f9 00 10 00 00'));c.jump(b'\x0f\x83','context')
    c.emit(bytes.fromhex('48 8b 04 c8 48 85 c0'));c.jump(b'\x0f\x84','context')
    c.emit(b'\x48\x8b\x80'+struct.pack('<I',slot))
    c.rip(b'\x48\x3b\x05',s+GAME_TIME);c.jump(b'\x0f\x85','context')
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','context')
    c.emit(b'\x80\x38\x00');c.jump(b'\x0f\x84','context')
    c.emit(b'\x8b\x40'+bytes([tick]));c.rip(b'\x3b\x05',s+n.LAST_GAME_TICK)
    c.jump(b'\x0f\x82','context');c.rip(b'\x89\x05',s+n.LAST_GAME_TICK)
    c.rip(b'\xff\x15',base+p['foreground']);c.rip(b'\x3b\x05',s+8);c.jump(b'\x0f\x85','focus')
    c.rip(b'\x8b\x1d',s+n.SEQUENCE);c.emit(b'\xf6\xc3\x01');c.jump(b'\x0f\x85','packet_done')
    c.rip(b'\x3b\x1d',s+n.LAST_SEQUENCE);c.jump(b'\x0f\x84','packet_done')
    copy(s+n.PAYLOAD,s+n.STAGING,n.FRAME_SIZE)
    c.rip(b'\x3b\x1d',s+n.SEQUENCE);c.jump(b'\x0f\x85','packet_done')
    copy(s+n.STAGING,s+n.ACCEPTED,n.FRAME_SIZE);c.rip(b'\x89\x1d',s+n.LAST_SEQUENCE)
    c.label('packet_done');c.rip(b'\xff\x15',base+p['tick_count'])
    c.emit(b'\x8b\xe8');c.rip(b'\x2b\x05',s+n.ACCEPTED)
    c.emit(b'\x3d'+struct.pack('<I',n.WATCHDOG_MS));c.jump(b'\x0f\x87','expired')
    c.emit(b'\x8b\xc5');c.rip(b'\x2b\x05',s+n.LAST_CLOCK);c.rip(b'\x89\x2d',s+n.LAST_CLOCK)
    c.emit(bytes.fromhex('bd 64 00 00 00 3b c5 0f 46 e8 31 db'))
    ptr(b'\x49\xbf',s);ptr(b'\x49\xbe',base+p['keys']);ptr(b'\x48\xbf',s+n.COUNTERS)
    c.label('key_loop')
    for op,offset in ((b'\x41\x8a\x84\x1f',n.ACCEPTED+4+n.DEVICE_COUNT),
                      (b'\x41\x3a\x84\x1f',n.PRESSES),(b'\x41\x88\x84\x1f',n.PRESSES)):
        c.emit(op+struct.pack('<I',offset))
    c.jump(b'\x0f\x85','held')
    c.emit(b'\x41\x80\xbc\x1f'+struct.pack('<I',n.ACCEPTED+4)+b'\0');c.jump(b'\x0f\x85','held')
    c.emit(bytes.fromhex('31 c0 89 07'));c.jump(b'\xe9','key_ready')
    c.label('held')
    c.emit(bytes.fromhex('0f b6 47 02 ff c0 b9 ff 00 00 00 3b c1 0f 47 c1 88 47 02'))
    c.emit(bytes.fromhex('0f b7 07 03 c5 b9 ff ff 00 00 3b c1 0f 47 c1 66 89 07 c6 47 03 00'))
    c.label('key_ready');c.emit(b'\x83\xfb'+bytes([p['key_count']]))
    c.jump(b'\x0f\x83','advance');c.emit(bytes.fromhex('8b 07 41 89 04 9e'))
    c.label('advance');c.emit(bytes.fromhex('ff c3 48 83 c7 04 83 fb')+bytes([n.KEY_COUNT+n.BUTTON_COUNT]))
    c.jump(b'\x0f\x82','key_loop')
    # Restore our previous native mouse counters; the original focus-loss path
    # has just cleared its own buffer. Let the game's converter handle axes,
    # wheel direction, native button order and directional mouse bindings.
    copy(s+SAVED_MOUSE,base+p['mouse'],0x30)
    for i in range(3):
        c.rip(b'\x8b\x05',s+n.ACCEPTED+4+2*n.DEVICE_COUNT+i*4)
        c.rip(b'\x2b\x05',s+n.MOUSE+i*4);c.rip(b'\x01\x05',s+n.MOUSE+i*4)
        if i==1:c.emit(b'\xf7\xd8')
        elif i==2:c.emit(b'\x6b\xc0\x88') # Native DI wheel units: +120 for wheel up.
        c.rip(b'\x89\x05',s+RAW_MOUSE+i*4)
    for i in range(n.BUTTON_COUNT):
        c.rip(b'\x80\x3d',s+n.COUNTERS+(n.KEY_COUNT+i)*4+2,b'\0')
        c.emit(bytes.fromhex('0f 95 c0 c0 e0 07'));c.rip(b'\x88\x05',s+RAW_MOUSE+12+i)
    put(s+RAW_MOUSE+0x30,0)
    c.rip(b'\x48\x8d\x0d',s+RAW_MOUSE);c.rip(b'\x48\x8d\x15',base+p['mouse'])
    c.emit(b'\x44\x8b\xc5');c.rip(b'\x4c\x8d\x0d',s+RAW_MOUSE+0x30)
    c.call(base+p['converter']);copy(base+p['mouse'],s+SAVED_MOUSE,0x30)
    c.rip(b'\xc6\x05',base+p['blocked'],b'\0')
    c.rip(b'\x83\x25',base+p['device_mask'],b'\xf0')
    c.rip(b'\x83\x0d',base+p['device_mask'],b'\x01')
    from .game_input_pad_native import modern
    modern(c,p,base,s,copy,zero,put,ptr)
    put(s+n.APPLIED,1);c.rip(b'\xff\x05',s+n.UPDATES);c.jump(b'\xe9','done')
    for label,status in (('expired',n.EXPIRED),('context',n.CONTEXT_CHANGED),('focus',n.FOCUS_LOST)):
        c.label(label);put(s,status);c.jump(b'\xe9','release')
    c.label('registration_failed');put(s,5);c.jump(b'\xe9','done')
    c.label('release');c.rip(b'\x83\x3d',s+n.APPLIED,b'\0');c.jump(b'\x0f\x84','idle')
    zero(base+p['keys'],p['key_count']*4);zero(base+p['mouse'],0x30)
    zero(s+n.COUNTERS,(n.KEY_COUNT+n.BUTTON_COUNT)*4)
    zero(base+p['device_mask']+4,4*0x3c);zero(s+n.SAVED_PAD,0x3c)
    c.rip(b'\x83\x25',base+p['device_mask'],b'\xfe');put(base+p['device_type'],0);put(s+n.APPLIED,0)
    c.label('idle');c.rip(b'\x83\x3d',s+n.MANAGED,b'\x01');c.jump(b'\x0f\x85','done')
    zero(base+p['device_mask']+4,4*0x3c);c.rip(b'\x83\x25',base+p['device_mask'],b'\xf0')
    c.label('done');put(s+n.BUSY,0)
    c.emit(bytes.fromhex('0f 10 44 24 28 48 83 c4 38 41 5f 41 5e 41 5d 41 5c 5f 5e 5d 5b c3'))
    return c.finish()
