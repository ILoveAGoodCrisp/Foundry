"""Bounded, read-only character/vehicle snapshots on the owning engine thread."""
import struct

MAX_OBJECTS, STRIDE, MAGIC = 512, 64, 0x31535452
CODE, BOX = 0xa000, 0xb000
ALLOCATION = 0x16000
H1_CODE, H1_BOX, H1_ALLOCATION = 0x110000, 0x111000, 0x11c000


def offsets(game):
    return (H1_CODE,H1_BOX) if game=='halo1' else (CODE,BOX)


def profile(process):
    from .dropped_object_pose import PROFILES, Profile
    from .halo1_remote_patch import SHA256
    digest=process.image.build.sha256
    if digest==SHA256:
        return Profile(0,0,0,0,0,position=0x18,root_scale=0x6c,parent=0xd8,tag=0,bits=32,
                       object_pool=0x5159c60)
    if digest=='cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8':
        return Profile(0,0,0xd54f20,0,0,position=0x44,root_scale=0x80,parent=0x14,tag=0,
                       iterator_init=0xd49c10,iterator_next=0xd49ca0,identifier=0x88)
    return PROFILES.get(digest)


def code(p,base,memory,game,ai=None):
    from .halo2_remote_patch import _X86
    from .reach_remote_patch import _Code
    from . import runtime_ai
    offset,box=offsets(game);box+=memory
    c=(_X86 if p.bits==32 else _Code)(memory+offset)
    def absolute(op,address,tail=b''):
        if p.bits==32:c.absolute(op,address,tail)
        else:c.rip(op,address,tail)
    def integer(address,value):absolute(b'\xc7\x05',address,struct.pack('<I',value))
    def load(reg,value):c.emit(bytes([reg])+struct.pack('<I',value))
    if p.bits==64:
        c.emit(bytes.fromhex('53 56 57 55 48 83 ec 28'))
        absolute(b'\x48\x8d\x1d',box)
        absolute(b'\x48\x8d\x3d',box+0x100)
        c.emit(bytes.fromhex('31 f6 31 ed'))
        integer(box,0);integer(box+4,0)
        if ai:runtime_ai.emit_pool(c,base,box,ai,p.bits)
        # Use the iterator's actual header type mask. Spawned objects need
        # not have a valid authored identifier/type byte (notably players).
        c.label('class')
        c.emit(bytes.fromhex('b8 01 00 00 00 89 e9 d3 e0 89 c2 48 8d 4b 40 45 33 c0 45 33 c9 c7 44 24 20 ff ff ff ff'))
        c.call(base+p.iterator_init)
        integer(box+0x60,65536)
        c.label('next')
        c.emit(bytes.fromhex('ff 4b 60'));c.jump(b'\x0f\x84','overflow')
        c.emit(bytes.fromhex('48 8d 4b 40'))
        c.call(base+p.iterator_next)
        c.emit(bytes.fromhex('84 c0'));c.jump(b'\x0f\x84','next_class')
        c.emit(bytes.fromhex('48 8b 43 40 89 ea'))
        c.emit(b'\x81\xfe'+struct.pack('<I',MAX_OBJECTS));c.jump(b'\x0f\x83','overflow')
        c.emit(bytes.fromhex('8b 4b 58 89 0f'))  # Full salted handle from iterator.
        emit_row(c,p,False)
        if ai:runtime_ai.emit_unit(c,box,ai,p.bits)
        c.emit(bytes.fromhex('ff c6 48 83 c7 40'));c.jump(b'\xe9','next')
        c.label('next_class');c.emit(bytes.fromhex('ff c5 83 fd 02'));c.jump(b'\x0f\x82','class')
        c.jump(b'\xe9','done')
        c.label('overflow');integer(box+4,1)
        c.label('done');c.emit(bytes.fromhex('89 33 b8 01 00 00 00 48 83 c4 28 5d 5f 5e 5b c3'))
    else:
        c.emit(bytes.fromhex('9c 60'))
        integer(box,0);integer(box+4,0)
        if ai:runtime_ai.emit_pool(c,base,box,ai,p.bits)
        absolute(b'\x8b\x2d',base+p.object_pool)
        c.emit(bytes.fromhex('85 ed'));c.jump(b'\x0f\x84','done')
        if game=='halo1':
            c.emit(bytes.fromhex('66 83 7d 20 00'));c.jump(b'\x0f\x8e','done')
            c.emit(bytes.fromhex('66 83 7d 22 0c'));c.jump(b'\x0f\x82','overflow')
        else:
            c.emit(bytes.fromhex('80 7d 29 00'));c.jump(b'\x0f\x84','done')
            c.emit(bytes.fromhex('83 7d 24 0c'));c.jump(b'\x0f\x85','overflow')
            c.emit(bytes.fromhex('81 7d 38 00 80 00 00'));c.jump(b'\x0f\x87','overflow')
        load(0xbf,box+0x100);c.emit(bytes.fromhex('31 f6'))
        c.label('next')
        if game=='halo1':
            c.emit(bytes.fromhex('0f b7 45 20 39 c6'));c.jump(b'\x0f\x83','done')
            c.emit(bytes.fromhex('0f b7 45 22 0f af c6 03 45 34 03 c5'))
        else:
            c.emit(bytes.fromhex('3b 75 38'));c.jump(b'\x0f\x83','done')
            c.emit(bytes.fromhex('6b c6 0c 03 45 44 03 c5'))
        c.emit(bytes.fromhex('0f b7 18 85 db'));c.jump(b'\x0f\x84','skip')
        c.emit(bytes.fromhex('0f b6 50 03 83 fa 01'));c.jump(b'\x0f\x87','skip')
        absolute(b'\x89\x15',box+0x60)
        c.emit(bytes.fromhex('c1 e3 10 0b de'))
        if game=='halo1':
            c.emit(bytes.fromhex('ff 70 08'));absolute(b'\xff\x35',base+0x5159cc0)
            c.call(base+0x3c7bd0)
            c.emit(bytes.fromhex('83 c4 08'))
        else:
            c.emit(bytes.fromhex('6a ff 53'));c.call(base+p.lookup)
            c.emit(bytes.fromhex('83 c4 08 85 c0'));c.jump(b'\x0f\x84','skip')
        absolute(b'\x8b\x15',box+0x60)
        absolute(b'\x81\x3d',box,struct.pack('<I',MAX_OBJECTS));c.jump(b'\x0f\x83','overflow')
        c.emit(bytes.fromhex('89 1f'));emit_row(c,p,game=='halo1')
        if ai:runtime_ai.emit_unit(c,box,ai,p.bits)
        absolute(b'\xff\x05',box);c.emit(bytes.fromhex('83 c7 40'))
        c.label('skip');c.emit(b'\x46');c.jump(b'\xe9','next')
        c.label('overflow');integer(box+4,1)
        c.label('done');c.emit(bytes.fromhex('61 9d b8 01 00 00 00 c3'))
    return c.finish()


def emit_row(c,p,h1):
    c.emit(bytes.fromhex('89 57 0c'))
    for source,dest in ((p.tag,4),(p.parent,8)):
        c.emit(b'\x8b\x88'+struct.pack('<I',source)+b'\x89\x4f'+bytes([dest]))
    sources=(*range(0x18,0x24,4),*range(0x30,0x48,4),p.root_scale) if h1 else (*range(p.position,p.position+36,4),p.root_scale)
    for i,source in enumerate(sources):
        c.emit(b'\x8b\x88'+struct.pack('<I',source)+b'\x89\x4f'+bytes([16+i*4]))
    if h1:
        c.emit(bytes.fromhex('8b 88 c4 00 00 00 89 4f 38 c7 47 3c 00 00 00 00'))
    else:
        for i in (0,4):
            c.emit(b'\x8b\x88'+struct.pack('<I',p.identifier+i)+b'\x89\x4f'+bytes([56+i]))


def install(process,memory):
    from . import runtime_ai
    p=profile(process)
    if p is None:return
    game=process.image.profile.game
    offset,box=offsets(game)
    for rva in (p.iterator_init,p.iterator_next,p.lookup):
        if rva and process.read(process.base+rva,16)!=process.image.data[process.image.offset(rva):process.image.offset(rva)+16]:
            raise ValueError('Runtime object lookup differs from the verified executable')
    ai=runtime_ai.profile(process)
    if ai:
        for rva,size in ai.checks:
            if process.read(process.base+rva,size)!=process.image.data[process.image.offset(rva):process.image.offset(rva)+size]:
                raise ValueError('Runtime AI data access differs from the verified executable')
    body=code(p,process.base,memory,game,ai)
    if len(body)>0x1000:raise ValueError('Runtime snapshot exceeds its code region')
    process.write(memory+offset,body)
    process.write(memory+box+12,struct.pack('<I',MAGIC))
    if p.bits==64:
        unwind=memory+box+0x20
        process.write(unwind,bytes.fromhex('01 08 05 00 08 42 04 50 03 70 02 60 01 30 00 00'))
        process._object_unwind_records.append((memory+offset-process.base,memory+offset+len(body)-process.base,unwind-process.base))
    process.protect(memory+offset,0x1000,0x20)
    process.check(process.k.FlushInstructionCache(process.h,memory+offset,0x1000))
    process.runtime_snapshot_code=memory+offset
    process.runtime_snapshot_box=memory+box
    process.runtime_snapshot_version=2 if ai else 1
