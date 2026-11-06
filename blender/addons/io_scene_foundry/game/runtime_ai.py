"""Read-only, salt-checked actor affiliation for the verified TagTest builds.

Unit/actor links are sampled on the engine thread. Subsequent actor and native
scenario reads are checked for reuse/change; an uncertain link stays unresolved.
"""
from dataclasses import dataclass
import struct

NONE = 0xffffffff
INPUTS, INPUT_STRIDE = 0x8100, 16


@dataclass(frozen=True)
class Profile:
    unit_actor: int
    actor_pool: int
    unit: int
    squad: int
    tls: int = 0
    style: str = 'modern'
    squads: int = 0
    squad_size: int = 0
    addresses: int = 0
    paged: bool = False
    checks: tuple = ()
    actor_subgroup: int = 0
    actor_origin: int = 0
    scenario_root: int = 0


PROFILES = {
    'fc9e2b6193c6f6d9ff988278b0d39a983747f3fdbdeca7cafadd28f1f0c53e73':
        Profile(0x1c0,0x9a2500,0x10,0x2e,style='halo1',squads=0x42c,squad_size=0xb0,
                checks=((0xc97c4,6),(0xcdd2d,24))),
    'd0b71186d3948c48ddd02e2ccb88fa13e77e25a3d8f7fa60922f23a2a0073e36':
        Profile(0x130,0x19636a4,0x18,0x30,style='halo2',squads=0x218,squad_size=0x78,
                checks=((0x65514f,6),(0x62c146,4))),
    'c29f416780aec399c2412f708c32ccc10e6d6dae90a39400702e9ed9830ce35a':
        Profile(0x130,0x173541c,0x18,0x30,style='halo2',squads=0x218,squad_size=0x78,
                checks=((0x77173f,6),(0x74492b,6))),
    '59a78f2c96034d7ceb5d710505b2b36813aa141fc81a083e3f952973dbce4602':
        Profile(0x168,0x1d70,0x14,0x30,tls=0x41b8830,style='legacy',squads=0x384,squad_size=0x40,addresses=0x3348110,
                checks=((0xd2491d,6),(0xd1f72a,29),(0xce5bd9,20)),actor_subgroup=0x38),
    '354ec94158aecce3e9d0f6463023ad5fa6d2afe49b390e6067ebc17465c63c2d':
        Profile(0x160,0x1dd0,0x14,0x30,tls=0x4298398,style='legacy',squads=0x3b8,squad_size=0x6c,addresses=0x345a1b0,
                checks=((0xdb9d2d,6),(0xdb4a4a,29),(0xd74605,35)),actor_subgroup=0x34),
    'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8':
        Profile(0x1bc,0xa90,0x1c,0x3c,tls=0x5b8e298,squads=0x398,squad_size=0x6c,addresses=0x5bde180,paged=True,
                checks=((0x12a325d,6),(0x129d959,29),(0x12da58f,30)),actor_subgroup=0x44,actor_origin=0x40),
    'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6':
        Profile(0x484,0x4d0,0xc,0x20,tls=0x662d918,squads=0x3f0,squad_size=0x6c,addresses=0x6651560,paged=True,
                checks=((0x151057d,6),(0x4618b6,31),(0x15b8459,41),(0x9c39e,7)),
                actor_subgroup=0x7c,actor_origin=0x24,scenario_root=0x428f498),
    'dfb6c46be223bb13bc7daaf294c2063bf240c8200d7c4f59d6f9e7a67a204a47':
        Profile(0x484,0x4d0,0xc,0x20,tls=0x4c9b478,squads=0x3f0,squad_size=0x6c,addresses=0x4cbf060,paged=True,
                checks=((0x150f88d,6),(0x475696,31),(0x15b7769,41),(0x990ce,7)),
                actor_subgroup=0x7c,actor_origin=0x24,scenario_root=0x28bdfc0),
}


@dataclass(frozen=True)
class Membership:
    actor: int
    squad: int  # Current native squad index; H1 uses an encounter-local index.
    squad_name: str
    subgroup: int = -1
    encounter: int = -1
    encounter_name: str = ''
    authored: bool = True


def profile(process):
    return PROFILES.get(process.image.build.sha256)


def pool_layout(p):
    # ready, element count, stride, data pointer/relative-offset, header size
    return {'halo1':(0x24,0x2e,0x22,0x34,0x38),
            'halo2':(0x29,0x38,0x24,0x44,0x48),
            'legacy':(0x29,0x3c,0x24,0x48,0x50),
            'modern':(0x31,0x44,0x20,0x50,0x58)}[p.style]


def actors(process,p,pool):
    ready,count_at,stride_at,data_at,size=pool_layout(p)
    header=process.read(pool,size)
    if not header[ready]:return None
    if p.style=='halo1':
        count=struct.unpack_from('<H',header,count_at)[0]
        stride=struct.unpack_from('<H',header,stride_at)[0]
    else:
        count=struct.unpack_from('<i',header,count_at)[0]
        stride=struct.unpack_from('<Q' if p.style=='modern' else '<I',header,stride_at)[0]
    if p.style in {'halo1','halo2'}:
        relative=struct.unpack_from('<i',header,data_at)[0]
        data=pool+relative if relative else 0
    else:data=struct.unpack_from('<Q',header,data_at)[0]
    if not 0<=count<=4096 or not max(p.squad+4,p.unit+4,p.actor_subgroup+2,p.actor_origin+4)<=stride<=0x10000 or data<0x10000:
        return None
    return header,count,stride,data


def scenario_address(process,p,expected):
    if p.scenario_root:return struct.unpack('<Q',process.read(process.base+p.scenario_root,8))[0]
    return expected[1][2]


def actor_key(meta,p):
    fields=[meta[:2],meta[p.unit:p.unit+4],meta[p.squad:p.squad+(2 if p.style=='halo1' else 4)]]
    if p.style=='halo1':fields.append(meta[0x28:0x2c])
    if p.actor_subgroup:fields.append(meta[p.actor_subgroup:p.actor_subgroup+2])
    if p.actor_origin:fields.append(meta[p.actor_origin:p.actor_origin+4])
    return fields


def name(process,p,block,index,stride):
    try:return definition_name(process,p,block,index,stride)
    except (OSError,UnicodeError,struct.error):return None


def definition_name(process,p,block,index,stride):
    header=process.read(block,12)
    count=struct.unpack_from('<I',header)[0]
    token=struct.unpack_from('<I',header,4)[0]
    if not 0<=index<count<=4096 or token in (0,NONE):return None
    if p.addresses:
        slot=token>>28 if p.paged else 0
        base=struct.unpack('<Q',process.read(process.base+p.addresses+slot*8,8))[0]
        # Zero is a valid compression base in TagTest, not an unloaded table.
        data=(base+token*4)&0xffffffffffffffff
    else:data=token
    raw=process.read(data+index*stride,32)
    if header!=process.read(block,12):return None
    text=raw.split(b'\0',1)[0].decode('utf-8')
    if any(ord(c)<32 for c in text):return None
    return text,data+index*stride


def read(process,expected,rows,inputs,pool):
    """Return only stable actor links; missing/deleted/reused actors are ordinary."""
    p=profile(process)
    if p is None or not pool:return {}
    try:layout=actors(process,p,pool)
    except OSError:return {}
    if layout is None:return {}
    header,count,stride,data=layout
    size=max(p.unit+4,p.squad+4,p.actor_subgroup+2,p.actor_origin+4)
    names={};result={}
    cached=getattr(process,'_runtime_ai_origins',None)
    origins=dict(cached[1]) if cached is not None and cached[0]==expected else {}
    try:scenario=scenario_address(process,p,expected)
    except OSError:return {}
    if scenario<0x10000:return {}
    for i in range(len(rows)//64):
        handle=struct.unpack_from('<I',rows,i*64)[0]
        actor=struct.unpack_from('<I',inputs,i*INPUT_STRIDE)[0]
        if actor==NONE or not actor>>16 or actor&0xffff>=count:continue
        address=data+(actor&0xffff)*stride
        try:
            meta=process.read(address,size)
            if actor_key(meta,p)!=actor_key(process.read(address,size),p):continue
        except OSError:continue
        if struct.unpack_from('<H',meta)[0]!=actor>>16:continue
        if struct.unpack_from('<I',meta,p.unit)[0]!=handle:continue
        result[handle]=Membership(actor,-1,'',authored=False)
        if p.style=='halo1':
            encounter_datum=struct.unpack_from('<I',meta,0x28)[0]
            if encounter_datum==NONE:continue
            encounter=encounter_datum&0xffff
            squad=struct.unpack_from('<h',meta,p.squad)[0]
            key=(encounter,squad)
            if key not in names:
                eg=name(process,p,scenario+p.squads,encounter,p.squad_size)
                sg=name(process,p,eg[1]+0x80,squad,0xe8) if eg is not None else None
                names[key]=(eg[0],sg[0]) if eg is not None and sg is not None else None
            value=names[key]
            if value is not None:result[handle]=Membership(actor,squad,value[1],encounter=encounter,encounter_name=value[0])
        else:
            datum=struct.unpack_from('<I',meta,p.squad)[0]
            if datum==NONE:continue
            squad=datum&0xffff
            result[handle]=Membership(actor,squad,'',authored=False)
            if squad not in names:names[squad]=name(process,p,scenario+p.squads,squad,p.squad_size)
            value=names[squad]
            if value is None:continue
            # Read the actor's own placement record. The unit's predicted
            # network fields are not populated for local AI in TagTest.
            group=struct.unpack_from('<h',meta,p.actor_subgroup)[0] if p.actor_subgroup else -1
            if p.actor_origin and struct.unpack_from('<i',meta,p.actor_origin)[0]!=squad:group=-1
            elif p.actor_subgroup and not p.actor_origin:
                # H3/ODST can retain the old placement subgroup on migration.
                # Once a transfer is observed, keep only the current squad.
                born=origins.setdefault((actor,handle),squad)
                if born!=squad:group=-1
            result[handle]=Membership(actor,squad,value[0],group)
    try:
        if header!=process.read(pool,len(header)):return {}
        if scenario!=scenario_address(process,p,expected):return {}
    except OSError:return {}
    process._runtime_ai_origins=(expected,origins)
    return result


def resolve(catalog,membership):
    """Use native definition names and indices, never unit names or positions."""
    if membership is None or not membership.authored:return None
    groups=catalog.groups
    native_name=lambda group:str(group.metadata.get('native_name',group.name)).casefold()
    matches=[g for g in groups if g.kind=='SQUAD' and native_name(g)==membership.squad_name.casefold()]
    if catalog.game=='halo1':
        encounters=[g for g in groups if g.kind=='ENCOUNTER' and native_name(g)==membership.encounter_name.casefold()]
        if len(encounters)!=1:return None
        prefix=encounters[0].path
        matches=[g for g in matches if g.source==encounters[0].source and g.path[:len(prefix)]==prefix
                 and g.metadata.get('squad_index')==membership.squad]
    # Duplicate names across child scenarios do not establish an identity.
    if len(matches)!=1:return None
    squad=matches[0]
    kind='FIRETEAM' if catalog.game=='halo3' else 'CELL'
    field='fireteam_index' if kind=='FIRETEAM' else 'cell_index'
    children=[g for g in groups if g.parent==squad.id and g.kind==kind
              and g.metadata.get(field)==membership.subgroup]
    return children[0] if len(children)==1 else squad


def emit_pool(c,base,box,p,bits):
    if bits==32:
        c.absolute(b'\xa1',base+p.actor_pool)
        c.absolute(b'\xa3',box+0x10)
    else:
        c.emit(bytes.fromhex('65 48 8b 04 25 58 00 00 00'))
        c.rip(b'\x8b\x0d',base+p.tls)
        c.emit(bytes.fromhex('48 8b 04 c8 48 8b 80')+struct.pack('<I',p.actor_pool))
        c.rip(b'\x48\x89\x05',box+0x10)


def emit_unit(c,box,p,bits):
    # RAX/EAX is still the unit pointer. RDX/EDX is scratch after the pose row.
    # Keep the existing 64-byte object ABI; affiliation inputs use a parallel table.
    if bits==64:
        c.emit(bytes.fromhex('89 f2 c1 e2 04'))
        c.rip(b'\x4c\x8d\x05',box+INPUTS)
        c.emit(bytes.fromhex('49 01 d0'))
        store=lambda offset:c.emit(b'\x41\x89\x50'+bytes([offset]))
    else:
        c.absolute(b'\x8b\x15',box)
        c.emit(bytes.fromhex('c1 e2 04 81 c2')+struct.pack('<I',box+INPUTS))
        c.emit(bytes.fromhex('89 d1'))
        store=lambda offset:c.emit(b'\x89\x51'+bytes([offset]))
    # The remaining words are reserved. Actor placement is read from its own
    # validated datum; predicted network-unit state is not local AI metadata.
    for i,offset in enumerate((p.unit_actor,0,0,0)):
        if offset:c.emit(b'\x8b\x90'+struct.pack('<I',offset))
        else:c.emit(b'\xba'+struct.pack('<I',NONE))
        store(i*4)
