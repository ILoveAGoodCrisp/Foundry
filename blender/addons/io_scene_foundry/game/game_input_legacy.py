"""H2 retail/beta virtual-key input on the native main update thread."""
import struct
from . import game_input_native as n
from .game_input_modern import FULL_MAP,GAME_TIME
from .dropped_object_data import TICK_PROFILES
from .dropped_object_native import CONTEXT
from .scenario_live import MAP_PROFILES

TRANSLATION=0x2c00
SAVED_DEVICES=0xa80
FOCUS_FILTER=0xe00


def focus_filter(p,base,memory):
    """Bypass H2's additional focus gate only during our guarded update."""
    from .halo2_remote_patch import _X86
    c=_X86(memory+FOCUS_FILTER);s=memory+0x1000
    c.emit(b'\x9c')
    for offset in (0,n.BUSY,n.APPLIED):
        c.absolute(b'\x83\x3d',s+offset,b'\x01');c.jump(b'\x0f\x85','native')
    c.emit(bytes.fromhex('9d 31 c0 c3'))
    c.label('native');c.emit(b'\x9d');c.rip(b'\xe9',base+p['focus_test'])
    return c.finish()


def code(p,base,memory,remote_state,model_memory):
    from .halo2_remote_patch import _X86
    c=_X86(memory);s=memory+0x1000
    def zero(target,size):
        c.emit(b'\x31\xc0\xbf'+struct.pack('<I',target)+b'\xb9'+struct.pack('<I',size//4)+b'\xf3\xab')
    def copy(source,target,size):
        c.emit(b'\xbe'+struct.pack('<I',source)+b'\xbf'+struct.pack('<I',target)+b'\xb9'+struct.pack('<I',size//4)+b'\xf3\xa5')
    def refresh():
        c.push(0);c.push(base+p['bindings']);c.call(base+p['refresh_bindings']);c.emit(bytes.fromhex('83 c4 08'))
    # Apply before input abstraction builds its cached action state. The later
    # player-input update consumes that cache rather than polling these arrays.
    c.emit(bytes.fromhex('9c 60 fc 83 ec 10 0f 11 04 24'))
    c.integer(s+n.BUSY,1);c.absolute(b'\x83\x3d',s,b'\x01');c.jump(b'\x0f\x85','release')
    world=MAP_PROFILES[p['digest']]
    for address,offset in ((remote_state,12),(base+world.loaded,FULL_MAP),
                           (base+world.datum,20),(model_memory+CONTEXT+12,24)):
        c.absolute(b'\xa1',address);c.absolute(b'\x3b\x05',s+offset);c.jump(b'\x0f\x85','context')
    _,clock,tick=TICK_PROFILES[p['digest']]
    c.absolute(b'\xa1',base+clock);c.absolute(b'\x3b\x05',s+GAME_TIME);c.jump(b'\x0f\x85','context')
    c.emit(b'\x85\xc0');c.jump(b'\x0f\x84','context')
    c.emit(b'\x80\x38\0');c.jump(b'\x0f\x84','context')
    c.emit(b'\x8b\x40'+bytes([tick]));c.absolute(b'\x3b\x05',s+n.LAST_GAME_TICK)
    c.jump(b'\x0f\x82','context');c.absolute(b'\xa3',s+n.LAST_GAME_TICK)
    c.absolute(b'\xff\x15',base+p['foreground']);c.absolute(b'\x3b\x05',s+8);c.jump(b'\x0f\x85','focus')
    c.absolute(b'\x8b\x1d',s+n.SEQUENCE);c.emit(b'\xf6\xc3\x01');c.jump(b'\x0f\x85','packet_done')
    c.absolute(b'\x3b\x1d',s+n.LAST_SEQUENCE);c.jump(b'\x0f\x84','packet_done')
    copy(s+n.PAYLOAD,s+n.STAGING,n.FRAME_SIZE)
    c.absolute(b'\x3b\x1d',s+n.SEQUENCE);c.jump(b'\x0f\x85','packet_done')
    copy(s+n.STAGING,s+n.ACCEPTED,n.FRAME_SIZE);c.absolute(b'\x89\x1d',s+n.LAST_SEQUENCE)
    c.label('packet_done');c.absolute(b'\xff\x15',base+p['tick_count'])
    c.emit(b'\x8b\xe8');c.absolute(b'\x2b\x05',s+n.ACCEPTED)
    c.emit(b'\x3d'+struct.pack('<I',n.WATCHDOG_MS));c.jump(b'\x0f\x87','expired')
    c.emit(b'\x8b\xc5');c.absolute(b'\x2b\x05',s+n.LAST_CLOCK);c.absolute(b'\x89\x2d',s+n.LAST_CLOCK)
    c.emit(bytes.fromhex('bd 64 00 00 00 3b c5 0f 46 e8'))
    c.absolute(b'\x83\x3d',s+n.APPLIED,b'\0');c.jump(b'\x0f\x85','routing_saved')
    for source,offset in ((p['device_type'],4),(p['control_mode'],8)):
        c.absolute(b'\xa1',base+source);c.absolute(b'\xa3',s+SAVED_DEVICES+offset)
    c.label('routing_saved')
    # H2 polls all Windows virtual keys, including background OS state. Replace
    # the complete device arrays, rather than allowing unforwarded keys through.
    zero(base+p['keys'],256);zero(base+p['key_times'],512)
    # Keep the MCC device source coherent with the classic frame/time arrays
    # while Blender owns input, including consumers outside player bindings.
    zero(base+p['device_type'],0x130)
    c.emit(b'\x31\xdb\xbf'+struct.pack('<I',s+n.COUNTERS))
    c.label('key_loop')
    c.absolute(b'\x8a\x83',s+n.ACCEPTED+4+n.DEVICE_COUNT)
    c.absolute(b'\x3a\x83',s+n.PRESSES);c.absolute(b'\x88\x83',s+n.PRESSES)
    c.jump(b'\x0f\x85','held')
    c.absolute(b'\x80\xbb',s+n.ACCEPTED+4,b'\0');c.jump(b'\x0f\x85','held')
    c.emit(bytes.fromhex('31 c0 89 07'));c.jump(b'\xe9','key_ready')
    c.label('held')
    c.emit(bytes.fromhex('0f b6 47 02 40 b9 ff 00 00 00 3b c1 0f 47 c1 88 47 02'))
    c.emit(bytes.fromhex('0f b7 07 03 c5 b9 ff ff 00 00 3b c1 0f 47 c1 66 89 07 c6 47 03 00'))
    c.label('key_ready');c.absolute(b'\x0f\xb6\x83',memory+TRANSLATION)
    c.emit(b'\x83\xfb'+bytes([n.KEY_COUNT]));c.jump(b'\x0f\x83','mouse_button')
    c.emit(b'\x85\xc0');c.jump(b'\x0f\x84','advance')
    c.emit(b'\x8a\x57\x02');c.absolute(b'\x88\x90',base+p['keys'])
    c.emit(b'\x66\x8b\x17');c.absolute(b'\x66\x89\x94\x00',base+p['key_times'])
    c.emit(bytes.fromhex('80 7f 02 00 0f 95 c2'));c.absolute(b'\x88\x90',base+p['device_type']+4)
    c.jump(b'\xe9','advance')
    c.label('mouse_button')
    c.emit(b'\x8a\x57\x02');c.absolute(b'\x88\x90',base+p['mouse']+12)
    c.emit(b'\x66\x8b\x17');c.absolute(b'\x66\x89\x94\x00',base+p['mouse']+20)
    c.label('advance');c.emit(b'\x43\x83\xc7\x04\x83\xfb'+bytes([n.KEY_COUNT+n.BUTTON_COUNT]))
    c.jump(b'\x0f\x82','key_loop')
    # Windows' generic modifier VKs are separate from their left/right variants.
    for generic,left,right in ((0x10,0xa0,0xa1),(0x11,0xa2,0xa3),(0x12,0xa4,0xa5)):
        for width,source in ((1,p['keys']),(2,p['key_times'])):
            op=b'\x0f\xb6' if width==1 else b'\x0f\xb7'
            c.absolute(op+b'\x05',base+source+left*width);c.absolute(op+b'\x0d',base+source+right*width)
            c.emit(bytes.fromhex('3b c1 0f 42 c1'))
            c.absolute(b'\xa2' if width==1 else b'\x66\xa3',base+source+generic*width)
        c.absolute(b'\xa0',base+p['keys']+generic);c.emit(bytes.fromhex('84 c0 0f 95 c0'))
        c.absolute(b'\xa2',base+p['device_type']+4+generic)
    for i in range(3):
        c.absolute(b'\xa1',s+n.ACCEPTED+4+2*n.DEVICE_COUNT+i*4)
        c.absolute(b'\x2b\x05',s+n.MOUSE+i*4);c.absolute(b'\x01\x05',s+n.MOUSE+i*4)
        if i:c.emit(b'\xf7\xd8') # H2 uses Windows Y-down / positive wheel-up axes.
        c.emit(bytes.fromhex('66 0f 6e c0 0f 5b c0'));c.absolute(b'\xf3\x0f\x11\x05',base+p['mouse']+i*4)
        c.absolute(b'\xf3\x0f\x11\x05',base+p['device_type']+(0x104,0x108,0x114)[i])
    c.emit(bytes.fromhex('31 c0'))
    for i in range(n.BUTTON_COUNT):
        c.absolute(b'\x80\x3d',s+n.COUNTERS+(n.KEY_COUNT+i)*4+2,b'\0')
        c.jump(b'\x0f\x84',f'button_{i}');c.emit(b'\x0d'+struct.pack('<I',1<<i));c.label(f'button_{i}')
    c.absolute(b'\xa3',base+p['device_type']+0x11c)
    c.absolute(b'\xc6\x05',base+p['blocked'],b'\0')
    c.absolute(b'\xa1',s+n.ACCEPTED+n.CONTROLLER_OFFSET);c.emit(bytes.fromhex('83 e0 01 83 f0 01'))
    c.absolute(b'\xa3',base+p['device_type'])
    c.emit(bytes.fromhex('83 f0 01'));c.absolute(b'\x3b\x05',base+p['control_mode']);c.jump(b'\x0f\x84','keyboard_mode')
    c.absolute(b'\xa3',base+p['control_mode']);refresh()
    c.label('keyboard_mode')
    c.integer(s+n.APPLIED,1);c.absolute(b'\xff\x05',s+n.UPDATES);c.jump(b'\xe9','done')
    for label,status in (('expired',n.EXPIRED),('context',n.CONTEXT_CHANGED),('focus',n.FOCUS_LOST)):
        c.label(label);c.integer(s,status);c.jump(b'\xe9','release')
    c.label('release');c.absolute(b'\x83\x3d',s+n.APPLIED,b'\0');c.jump(b'\x0f\x84','idle')
    zero(base+p['keys'],256);zero(base+p['key_times'],512);zero(base+p['mouse'],36)
    zero(base+p['device_type'],0x130)
    for i in range(4):zero(base+p['device_flags']+4+i*0x40,0x3c)
    zero(s+n.SAVED_PAD,0x3c)
    zero(s+n.COUNTERS,(n.KEY_COUNT+n.BUTTON_COUNT)*4);c.integer(s+n.APPLIED,0)
    c.absolute(b'\xa1',s+SAVED_DEVICES+4);c.absolute(b'\xa3',base+p['device_type'])
    c.absolute(b'\xa1',s+SAVED_DEVICES+8);c.absolute(b'\x3b\x05',base+p['control_mode'])
    c.jump(b'\x0f\x84','idle');c.absolute(b'\xa3',base+p['control_mode']);refresh()
    c.label('idle');c.absolute(b'\x83\x3d',s+n.MANAGED,b'\x01');c.jump(b'\x0f\x85','done')
    for i in range(4):zero(base+p['device_flags']+4+i*0x40,0x3c)
    c.label('done')
    # H2 gives connected gamepads priority over its keyboard user. Temporarily
    # select the keyboard route while native player bindings consume this frame;
    # restore hardware presence before returning to the rest of the engine.
    c.absolute(b'\x83\x3d',s+n.APPLIED,b'\0');c.jump(b'\x0f\x84','native_update')
    for i in range(4):
        c.absolute(b'\xa0',base+p['device_flags']+i*0x40)
        c.absolute(b'\xa2',s+SAVED_DEVICES+i)
        c.absolute(b'\xc6\x05',base+p['device_flags']+i*0x40,b'\0')
    from .game_input_pad_native import legacy
    legacy(c,p,base,s,copy,zero)
    c.label('native_update')
    c.call(base+p['update'])
    c.absolute(b'\x83\x3d',s+n.APPLIED,b'\0');c.jump(b'\x0f\x84','returned')
    for i in range(4):
        c.absolute(b'\xa0',s+SAVED_DEVICES+i)
        c.absolute(b'\xa2',base+p['device_flags']+i*0x40)
    c.label('returned');c.integer(s+n.BUSY,0)
    c.emit(bytes.fromhex('0f 10 04 24 83 c4 10 61 9d c3'))
    return c.finish()
