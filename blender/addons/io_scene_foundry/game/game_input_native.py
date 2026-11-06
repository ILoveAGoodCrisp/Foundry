"""Virtual keyboard/mouse, consumed before native input abstraction.

Inactive by default. Only hash-verified, suspended Foundry launches are patched.
Packets use a seqlock, press counters and cumulative mouse motion. The engine
owns key duration/edges and consumes each mouse delta once. Focus, context and
heartbeat guards disarm permanently until an explicit new Play request.
"""
import struct
from .halo1_remote_patch import SHA256,SCENARIO,SCENARIO_DATUM
from .game_input_profiles import PROFILES

SUPPORTED_GAMES=frozenset({'halo1',*(p['game'] for p in PROFILES.values())})

KEY_COUNT=113
BUTTON_COUNT=8
DEVICE_COUNT=128
PAYLOAD=0x40
PACKET=struct.Struct('<I128s128s3i')
CONTROLLER_OFFSET=PACKET.size
CONTROLLER_PACKET=struct.Struct('<I16s')
FRAME_SIZE=PACKET.size+CONTROLLER_PACKET.size
SAVED_PAD=0xb00
STAGING,ACCEPTED=0x200,0x400
PRESSES,COUNTERS=0x600,0x700
MOUSE,LAST_CLOCK,APPLIED,LAST_SEQUENCE,UPDATES=0x900,0x90c,0x910,0x914,0x918
BUSY=0x91c
MANAGED=4
LAST_GAME_TICK=0x920
GAME_TIME=0xb676b0
SEQUENCE=28
ACTIVE,EXPIRED,CONTEXT_CHANGED,FOCUS_LOST=1,2,3,4
WATCHDOG_MS=250
SITES=(0x210491,0x20febc,0x20e30a)
INPUT_UPDATE=0x1c56c0
KEYS,MOUSE_AXES,MOUSE_FRAMES,MOUSE_TIME=0x4e49458,0x4e49888,0x4e49894,0x4e4989c
BLOCKED,DEVICE_MASK,DEVICE_TYPE=0x4e49442,0x4e498e8,0x4e49444
TICK_COUNT,FOREGROUND=0x6261c8,0x626434
# Native key enum -> Windows virtual-key code, validated with the executable.
KEY_TABLE=bytes.fromhex('1b707172737475767778797a7b2c9113c031323334353637383930bdbb080951574552545955494f50dbdddc144153444647484a4b4cbade0da05a584356424e4dbcbebfa1a25ba420a55c5da3262825272d24212e2322906f6a606162636465666768696d6b6c6e000000000000000000')


def supported(image):return getattr(getattr(image,'build',None),'sha256',None) in {SHA256,*PROFILES}


def pad_aux_instruction(p):
    if p['game'] in {'halo3','halo3odst'}:
        return b'\x4c\x8d\x25'+struct.pack('<i',p['pad_aux']-p['pad_aux_site']-7)
    return b'\x4d\x8d\xa4\x24'+struct.pack('<I',p['pad_aux'])


def code(base,memory,remote_state):
    from .halo2_remote_patch import _X86
    c=_X86(memory);s=memory+0x1000
    def imm(op,value):c.emit(bytes([op])+struct.pack('<I',value))
    def copy(source,target,size):
        imm(0xbe,source);imm(0xbf,target);imm(0xb9,size//4);c.emit(b'\xf3\xa5')
    def zero(target,size):
        c.emit(b'\x31\xc0');imm(0xbf,target);imm(0xb9,size//4);c.emit(b'\xf3\xab')
    c.call(base+INPUT_UPDATE)
    c.emit(bytes.fromhex('9c 60 fc 83 ec 10 0f 11 04 24'))
    c.integer(s+BUSY,1)
    c.absolute(b'\x83\x3d',s,b'\x01');c.jump(b'\x0f\x85','release')
    for address,offset in ((remote_state,12),(base+SCENARIO,16),
                           (base+SCENARIO_DATUM,20),(remote_state+0x48,24)):
        c.absolute(b'\xa1',address);c.absolute(b'\x3b\x05',s+offset)
        c.jump(b'\x0f\x85','context')
    # Detect same-map checkpoint rewinds before the later script update has
    # published its new epoch, including changes to the game-time allocation.
    c.absolute(b'\xa1',base+GAME_TIME);c.absolute(b'\x3b\x05',remote_state+0x54)
    c.jump(b'\x0f\x85','context')
    c.emit(b'\x85\xc0');c.jump(b'\x0f\x84','context')
    c.emit(b'\x8b\x40\x0c');c.absolute(b'\x3b\x05',s+LAST_GAME_TICK)
    c.jump(b'\x0f\x82','context');c.absolute(b'\xa3',s+LAST_GAME_TICK)
    c.absolute(b'\xff\x15',base+FOREGROUND)
    c.absolute(b'\x3b\x05',s+8);c.jump(b'\x0f\x85','focus')
    c.absolute(b'\x8b\x1d',s+SEQUENCE)
    c.emit(b'\xf6\xc3\x01');c.jump(b'\x0f\x85','packet_done')
    c.absolute(b'\x3b\x1d',s+LAST_SEQUENCE);c.jump(b'\x0f\x84','packet_done')
    copy(s+PAYLOAD,s+STAGING,FRAME_SIZE)
    c.absolute(b'\x3b\x1d',s+SEQUENCE);c.jump(b'\x0f\x85','packet_done')
    copy(s+STAGING,s+ACCEPTED,FRAME_SIZE)
    c.absolute(b'\x89\x1d',s+LAST_SEQUENCE)
    c.label('packet_done')
    c.absolute(b'\xff\x15',base+TICK_COUNT)
    c.emit(b'\x8b\xe8');c.absolute(b'\x2b\x05',s+ACCEPTED)
    c.emit(b'\x3d'+struct.pack('<I',WATCHDOG_MS));c.jump(b'\x0f\x87','expired')
    c.emit(b'\x8b\xc5');c.absolute(b'\x2b\x05',s+LAST_CLOCK)
    c.absolute(b'\x89\x2d',s+LAST_CLOCK)
    c.emit(bytes.fromhex('bd 64 00 00 00 3b c5 0f 46 e8')) # dt=min(now-last,100)
    c.emit(b'\x31\xdb');imm(0xbf,s+COUNTERS)
    c.label('key_loop')
    # A press that was released before this engine tick still gets one frame.
    c.absolute(b'\x8a\x83',s+ACCEPTED+4+DEVICE_COUNT)
    c.absolute(b'\x3a\x83',s+PRESSES)
    c.absolute(b'\x88\x83',s+PRESSES)
    c.jump(b'\x0f\x85','held')
    c.absolute(b'\x80\xbb',s+ACCEPTED+4,b'\x00');c.jump(b'\x0f\x85','held')
    c.emit(bytes.fromhex('31 c0 89 07'));c.jump(b'\xe9','key_ready')
    c.label('held')
    c.emit(bytes.fromhex('0f b6 47 02 40 b9 ff 00 00 00 3b c1 0f 47 c1 88 47 02'))
    c.emit(bytes.fromhex('0f b7 07 03 c5 b9 ff ff 00 00 3b c1 0f 47 c1 66 89 07 c6 47 03 00'))
    c.label('key_ready')
    c.emit(b'\x83\xfb'+bytes([KEY_COUNT]));c.jump(b'\x0f\x83','mouse_button')
    c.emit(b'\x8b\x07');c.absolute(b'\x89\x04\x9d',base+KEYS)
    c.jump(b'\xe9','advance')
    c.label('mouse_button')
    c.emit(b'\x8a\x47\x02');c.absolute(b'\x88\x83',base+MOUSE_FRAMES-KEY_COUNT)
    c.emit(b'\x66\x8b\x07');c.absolute(b'\x66\x89\x84\x1b',base+MOUSE_TIME-KEY_COUNT*2)
    c.label('advance')
    c.emit(b'\x43\x83\xc7\x04\x83\xfb'+bytes([KEY_COUNT+BUTTON_COUNT]))
    c.jump(b'\x0f\x82','key_loop')
    for i in range(3):
        c.absolute(b'\xa1',s+ACCEPTED+4+2*DEVICE_COUNT+i*4)
        c.absolute(b'\x2b\x05',s+MOUSE+i*4)
        c.absolute(b'\x01\x05',s+MOUSE+i*4)
        c.emit(bytes.fromhex('66 0f 6e c0 0f 5b c0'))
        c.absolute(b'\xf3\x0f\x11\x05',base+MOUSE_AXES+i*4)
    c.absolute(b'\xc6\x05',base+BLOCKED,b'\x00')
    c.absolute(b'\x83\x0d',base+DEVICE_MASK,b'\x01')
    from .game_input_pad_native import h1
    h1(c,base,s,copy,zero)
    c.integer(s+APPLIED,1)
    c.absolute(b'\xff\x05',s+UPDATES);c.jump(b'\xe9','done')
    for label,status in (('expired',EXPIRED),('context',CONTEXT_CHANGED),('focus',FOCUS_LOST)):
        c.label(label);c.integer(s,status);c.jump(b'\xe9','release')
    c.label('release')
    c.absolute(b'\x83\x3d',s+APPLIED,b'\x00');c.jump(b'\x0f\x84','idle')
    zero(base+KEYS,KEY_COUNT*4);zero(base+MOUSE_AXES,12+BUTTON_COUNT*3)
    zero(s+COUNTERS,(KEY_COUNT+BUTTON_COUNT)*4)
    zero(base+DEVICE_MASK+4,4*0x48);zero(s+SAVED_PAD,0x48)
    c.absolute(b'\x83\x25',base+DEVICE_MASK,b'\xfe');c.integer(base+DEVICE_TYPE,0)
    c.integer(s+APPLIED,0)
    c.label('idle');c.absolute(b'\x83\x3d',s+MANAGED,b'\x01');c.jump(b'\x0f\x85','done')
    zero(base+DEVICE_MASK+4,4*0x48);c.absolute(b'\x83\x25',base+DEVICE_MASK,b'\xf0')
    c.label('done');c.integer(s+BUSY,0);c.emit(bytes.fromhex('0f 10 04 24 83 c4 10 61 9d c3'))
    return c.finish()


def install(process):
    if not supported(process.image):return
    if process.image.build.sha256!=SHA256:return install_other(process)
    originals=[b'\xe8'+struct.pack('<i',INPUT_UPDATE-site-5) for site in SITES]
    for site,original in zip(SITES,originals):
        if process.read(process.base+site,5)!=original:raise ValueError('H1 input update differs from the verified build')
    if process.image.data[process.image.offset(0x684c10):process.image.offset(0x684c10)+KEY_COUNT]!=KEY_TABLE:
        raise ValueError('H1 keyboard map differs from the verified build')
    offset=process.image.offset(0x1c64e0)
    if process.read(process.base+0x1c64e0,16)!=process.image.data[offset:offset+16]:
        raise ValueError('H1 gamepad conversion differs from the verified build')
    memory=process.k.VirtualAllocEx(process.h,None,0x2000,0x3000,4)
    if not memory:raise OSError('Cannot allocate the Game View input bridge')
    native=code(process.base,memory,process.state)
    if len(native)>0x1000:raise ValueError('Game View input bridge exceeds its code page')
    process.write(memory,native);process.protect(memory,0x1000,0x20)
    process.check(process.k.FlushInstructionCache(process.h,memory,0x1000))
    for site,original in zip(SITES,originals):
        process.patch(process.base+site,original,b'\xe8'+struct.pack('<i',memory-process.base-site-5))
    process.game_input=memory+0x1000
    process.game_input_version=2


def install_other(process):
    import ctypes as C
    from . import game_input_modern as modern,game_input_legacy as legacy
    p=PROFILES[process.image.build.sha256];base=process.base
    originals=[b'\xe8'+struct.pack('<i',p['update']-site-5) for site in p['sites']]
    for site,original in zip(p['sites'],originals):
        if process.read(base+site,5)!=original:raise ValueError('Input update differs from the verified build')
    if p['bits']==32:
        focus_original=b'\xe8'+struct.pack('<i',p['focus_test']-p['focus_site']-5)
        if process.read(base+p['focus_site'],5)!=focus_original:raise ValueError('Input focus check differs from the verified build')
    if p['table_rva'] and process.read(base+p['table_rva'],p['key_count'])!=p['key_table']:
        raise ValueError('Keyboard map differs from the verified build')
    if p['converter']:
        offset=process.image.offset(p['converter'])
        if process.read(base+p['converter'],16)!=process.image.data[offset:offset+16]:
            raise ValueError('Native mouse conversion differs from the verified build')
    for name in ('pad_converter','pad_getter'):
        if name not in p:continue
        offset=process.image.offset(p[name])
        if process.read(base+p[name],16)!=process.image.data[offset:offset+16]:
            raise ValueError('Native gamepad conversion differs from the verified build')
    if p['bits']==64:
        expected=pad_aux_instruction(p)
        if process.read(base+p['pad_aux_site'],len(expected))!=expected:
            raise ValueError('Native gamepad settings differ from the verified build')
    if not getattr(process,'_model_memory',None):raise ValueError('The game input reset monitor is unavailable')
    start=(base+process.image.size+0xffff)&~0xffff;memory=None
    for address in range(start,start+0x4000000,0x10000):
        memory=process.k.VirtualAllocEx(process.h,address,0x3000,0x3000,4)
        if memory:break
    if not memory or p['bits']==32 and memory+0x3000>=1<<32:raise OSError('Cannot allocate the Game View input bridge')
    if p['bits']==64:
        rtl=C.cast(C.WinDLL('ntdll').RtlAddFunctionTable,C.c_void_p).value
        if process.read(rtl,32)!=C.string_at(rtl,32):raise OSError('System DLL mapping differs in child process')
        native=modern.code(p,base,memory,process.state,process._model_memory,rtl)
        meta=memory+modern.RUNTIME
        process.write(meta+0x20,struct.pack('<III',memory-base,memory+len(native)-base,meta+0x40-base))
        process.write(meta+0x40,modern.UNWIND)
    else:
        native=legacy.code(p,base,memory,process.state,process._model_memory)
        if len(native)>legacy.FOCUS_FILTER:raise ValueError('Game View input bridge overlaps its focus filter')
        process.write(memory+legacy.FOCUS_FILTER,legacy.focus_filter(p,base,memory))
        process.write(memory+legacy.TRANSLATION,KEY_TABLE+bytes((0,2,1,3,4,5,6,7)))
    if len(native)>0x1000:raise ValueError('Game View input bridge exceeds its code page')
    process.write(memory,native);process.protect(memory,0x1000,0x20)
    process.check(process.k.FlushInstructionCache(process.h,memory,0x1000))
    for site,original in zip(p['sites'],originals):
        process.patch(base+site,original,b'\xe8'+struct.pack('<i',memory-base-site-5))
    if p['bits']==32:
        process.patch(base+p['focus_site'],focus_original,b'\xe8'+struct.pack('<i',memory+legacy.FOCUS_FILTER-base-p['focus_site']-5))
    process.game_input=memory+0x1000
    process.game_input_version=2
    process.game_input_key_table=p['key_table'];process.game_input_profile=p
