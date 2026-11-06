"""Read-only world rays on the existing engine-thread object bridges.

Profiles are restricted to the same SHA-256-verified TagTest builds as object
sync. Classic queries include BSPs and (where supported) instanced collision.
H4/H2AMP use PhysicsRayCast with the engine's line-of-sight filter and native
ignore-object list, matching their installed visibility query wrappers.
"""
from dataclasses import dataclass
import struct


@dataclass(frozen=True)
class Profile:
    ray: int
    bits: int
    flags: int = 0
    fraction: int = 4
    ignores: int = 2
    initialize: int = 0
    add_ignore: int = 0
    filter_flags: int = 0


H1 = Profile(0x41ee60,32,0x23,0x14,1)
PROFILES = {
    'fc9e2b6193c6f6d9ff988278b0d39a983747f3fdbdeca7cafadd28f1f0c53e73': H1,
    'd0b71186d3948c48ddd02e2ccb88fa13e77e25a3d8f7fa60922f23a2a0073e36': Profile(0x103440,32,0x1800005),
    'c29f416780aec399c2412f708c32ccc10e6d6dae90a39400702e9ed9830ce35a': Profile(0x139ac0,32,0x1800005),
    '59a78f2c96034d7ceb5d710505b2b36813aa141fc81a083e3f952973dbce4602': Profile(0x6529d0,64,0x1809),
    '354ec94158aecce3e9d0f6463023ad5fa6d2afe49b390e6067ebc17465c63c2d': Profile(0x6a3af0,64,0x1809),
    'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6':
        Profile(0x4e7e30,64,initialize=0x4e50f0,add_ignore=0x4e5a60,filter_flags=0x512cd40),
    'dfb6c46be223bb13bc7daaf294c2063bf240c8200d7c4f59d6f9e7a67a204a47':
        Profile(0x4e47c0,64,initialize=0x4e1a80,add_ignore=0x4e23f0,filter_flags=0x3790a20),
}


def emit(c,p,base,origin,vector,ignore,scratch,hit,fraction):
    """Leave a hit boolean and fraction; preserve every nonvolatile register.

    Classic ABI: flags, point, vector, ignore[, ignore2], collision_result.
    H1 stores t at +0x14; H2/H3/ODST at +4. H4's input is initialized exactly
    like the visibility wrapper at 0x17bf10 (H2AMP 0x177530): layer 26,
    filter flags +4, start +0xc, end +0x18, native ignore list +0x24.
    """
    result = scratch+0x200 if p.initialize else scratch
    # The Havok input/collector is private to this one serialized request.
    c.emit(b'\x48\xb8'+struct.pack('<Q',scratch) if p.bits==64 else b'\xb8'+struct.pack('<I',scratch))
    c.emit(bytes.fromhex('0f 57 c0'))
    for offset in range(0,0x300 if p.initialize else 0x100,16):
        c.emit(b'\x0f\x11\x80'+struct.pack('<I',offset))
    if p.bits==32:
        c.push(result)
        if p.ignores==2:c.push(0xffffffff)
        c.absolute(b'\xff\x35',ignore)
        c.push(vector);c.push(origin);c.push(p.flags)
        c.call(base+p.ray)
        c.emit(b'\x83\xc4'+bytes([4*(4+p.ignores)]))
        c.absolute(b'\xa2',hit)  # AL is native bool.
        c.absolute(b'\xa1',result+p.fraction)
        c.absolute(b'\xa3',fraction)
    else:
        if p.initialize:
            # The native output constructor initializes its surface reference
            # to NONE before PhysicsRayCast fills the rest of the result.
            c.rip(b'\x66\xc7\x05',result+0x38,b'\xff\xff')
            c.rip(b'\x48\x8d\x0d',scratch+0x24)
            c.call(base+p.initialize)
            c.rip(b'\xc7\x05',scratch,struct.pack('<I',26))
            c.rip(b'\x48\x8b\x05',base+p.filter_flags)
            c.rip(b'\x48\x89\x05',scratch+4)
            for i in range(3):
                c.rip(b'\xf3\x0f\x10\x05',origin+i*4)
                c.rip(b'\xf3\x0f\x11\x05',scratch+0xc+i*4)
                c.rip(b'\xf3\x0f\x58\x05',vector+i*4)
                c.rip(b'\xf3\x0f\x11\x05',scratch+0x18+i*4)
            c.rip(b'\x48\x8d\x0d',scratch+0x24)
            c.rip(b'\x8b\x15',ignore)
            c.call(base+p.add_ignore)
            c.rip(b'\x48\x8d\x0d',scratch)
            c.rip(b'\x48\x8d\x15',result)
        else:
            c.emit(b'\x48\xb9'+struct.pack('<Q',p.flags))
            c.rip(b'\x48\x8d\x15',origin)
            c.rip(b'\x4c\x8d\x05',vector)
            c.rip(b'\x44\x8b\x0d',ignore)
            c.emit(bytes.fromhex('c7 44 24 20 ff ff ff ff'))
            c.rip(b'\x48\x8d\x05',result)
            c.emit(bytes.fromhex('48 89 44 24 28'))
        c.call(base+p.ray)
        c.rip(b'\x88\x05',hit)
        c.rip(b'\x8b\x05',result+p.fraction)
        c.rip(b'\x89\x05',fraction)


def verify(process,p):
    for rva in (p.ray,p.initialize,p.add_ignore):
        if not rva:continue
        offset=process.image.offset(rva)
        if process.read(process.base+rva,16)!=process.image.data[offset:offset+16]:
            raise ValueError('Engine collision code differs from the verified build')
