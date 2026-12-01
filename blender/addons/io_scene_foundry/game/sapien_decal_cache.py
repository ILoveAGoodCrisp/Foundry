"""Own detached decal caches until a guarded source/geometry publication.

Temporary roots and cluster copies use scalar storage. Their borrowed collision
and scenario children are never destroyed. Generated geometry and source blocks
have separate ownership and are released explicitly, including after rejection.
"""
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from copy import copy
import struct

from . import sapien_sync_native as native, sapien_decal_native as code
from .sapien_authoring import root_layout
from .sapien_objective_tree import PendingEdit
from .sapien_clusters import tag_address
from .sapien_decals import packed


def projection_keys(owner, root, compiled):
    """Describe each loaded projection independently of its allocated offsets."""
    refs, _ = owner.block(root + 0x334, 28, 65536)
    if not refs:
        return
    data = owner.process.read(refs[0], len(refs) * 28)
    for address, row in compiled:
        first, count = struct.unpack_from('<HH', row, 24)
        if not count or first + count > len(refs) or row[4:12] == b'\xff' * 8:
            continue
        parts = (data[i * 28:(i + 1) * 28] for i in range(first, first + count))
        # The first decal reference, index start and vertex start change when
        # a decal is baked alone. Keep counts, definition and sprite bounds.
        key = row[:24], tuple(part[2:4] + part[6:10] + part[12:] for part in parts)
        yield address, key


@dataclass(frozen=True)
class ProjectionMatch:
    uid: str
    address: int
    raw: bytes
    bsps: frozenset[int]


def match_projections(owner, baked, missing, deadline, *, active_bsps=0xffff, staging_owner=None):
    """Match detached fingerprints. Pass None to audit all unclaimed projections."""
    if missing is not None and not missing:
        return ()
    rows = {row.uid: row for row in owner.model.rows}
    requested = None
    if missing is not None:
        requested = defaultdict(set)
        for uid, bsp in missing:
            requested[uid].add(bsp)
    owners = {address for entries in baked.rows.values() for _, address, _ in entries}
    confirmed = []
    for index, (root, compiled, sources, possible) in baked.inventory.items():
        if not sources or (requested is not None and not sources.intersection(requested)):
            continue
        compiled_rows = dict(compiled)
        owned_sources = {uid for uid, entries in baked.rows.items()
                         if any(address in compiled_rows for _, address, _ in entries)}
        needed = sources - owned_sources
        if requested is not None:
            needed.intersection_update(requested)
        if not needed:
            continue
        available = dict(projection_keys(owner, root, compiled))
        counts = Counter(available.values())
        unmatched = {}
        for address, key in available.items():
            if address in owners or counts[key] != 1:
                continue
            locations = {bsp for bsp, cluster in zip(key[0][4:12:2], key[0][5:12:2])
                         if cluster < 255 and active_bsps & (1 << bsp)}
            if locations:
                unmatched[key] = address, locations
        if not unmatched:
            continue
        datums = {owner.loaded.get(baked.original_paths.get(rows[uid].palette)) for uid in needed}
        datums.intersection_update(struct.unpack_from('<I', key[0])[0] for key in unmatched)
        if not datums:
            continue
        matched = defaultdict(set)
        unavailable = set()
        # Any plausible source of an unmatched set can make its identity
        # ambiguous, including a source outside the saved placement review.
        for row in owner.model.rows:
            if row.uid not in possible or row.uid in owned_sources:
                continue
            path = baked.original_paths.get(row.palette)
            datum = owner.loaded.get(path)
            if datum not in datums or datum in unavailable:
                continue
            desired = replace(owner.model, rows=(row,))
            if staging_owner is None:
                batch = Batch(owner, desired)
            else:
                batch = Batch(staging_owner, desired, secondary=True)
            try:
                batch.prepare(deadline, indices=(index,))
                candidate = batch.candidates[0]['root'].address
                addresses, _ = owner.block(candidate + 0x328, 28, 65536)
                if len(addresses) != 1:
                    continue
                projection = owner.process.read(addresses[0], 28)
                for _, key in projection_keys(owner, candidate, [(addresses[0], projection)]):
                    if key in unmatched:
                        matched[key].add(row.uid)
            except PendingEdit:
                if getattr(owner.process, 'sapien_sync_uncertain', False):
                    raise
                unavailable.add(datum)
            finally:
                batch.close(deadline)
        for key, uids in matched.items():
            if len(uids) == 1 and struct.unpack_from('<I', key[0])[0] not in unavailable:
                uid = next(iter(uids))
                address, locations = unmatched[key]
                if requested is not None:
                    locations = locations & requested.get(uid, set())
                if locations:
                    confirmed.append(ProjectionMatch(uid, address, compiled_rows[address], frozenset(locations)))
    if owner.generation() != owner.generations:
        raise PendingEdit('The BSP decal cache changed during placement verification. Run the review again.')
    return confirmed


def confirm_projections(owner, baked, missing, deadline, *, active_bsps=0xffff):
    return {(match.uid, bsp) for match in match_projections(owner, baked, missing, deadline, active_bsps=active_bsps)
            for bsp in match.bsps}


@dataclass
class Allocation:
    slot: int
    address: int
    header: bytes
    old: bytes | None = None


class Batch:
    def __init__(self,owner,desired,*,secondary=False):
        self.owner=owner;self.process=owner.process;self.desired=desired
        self.memory=self.process.sapien_sync_callback
        # A one-row audit may run while the full detached cache is alive.
        # Its allocation headers must never overwrite those of that cache.
        self.allocation_base=self.memory+native.SCRATCH+(0x400 if secondary else 0x100)
        self.allocation_limit=8 if secondary else 40
        self.allocations=[];self.candidates=[];self.guards=list(owner.guards)
        self.generations=self.process.read(self.memory+native.DECAL_EPOCHS,128)
        if any(self.generations[64:]):raise PendingEdit('Waiting for the current BSP decal rebuild to finish.')
        self.guards.extend(((self.memory+native.DECAL_EPOCHS,self.generations[:64]),(self.memory+native.DECAL_EPOCHS+64,self.generations[64:])))
        self.closed=self.published=False
        self.palette=self.placements=None

    def operations(self,jobs,deadline):return self.owner.staging.operations(jobs,deadline)

    def allocate(self,size,deadline,*,definition=None,stride=40,old=None):
        if len(self.allocations)>=self.allocation_limit:raise PendingEdit('Too many detached decal allocations.')
        at=self.allocation_base+len(self.allocations)*16
        if definition is None:
            definition=self.process.read(self.owner.root+root_layout()['decals'][0]+8,4)
        self.process.write(at,bytes(8)+definition)
        allocation=Allocation(at,0,bytes(8)+definition,old)
        self.allocations.append(allocation)
        count=(size+stride-1)//stride
        self.operations([(1,at,count,0,0)],deadline)
        addresses,guards=self.owner.block(at,stride,65536)
        allocation.address=addresses[0] if addresses else 0
        allocation.header=self.process.read(at,12)
        self.guards.extend(guards)
        return allocation

    def blob(self,data,deadline,**options):
        allocation=self.allocate(len(data),deadline,**options)
        if data:self.process.write(allocation.address,data+bytes((-len(data))%40))
        return allocation

    def prepare(self,deadline,*,indices=None):
        o=self.owner;p=self.process
        try:
            scenario=p.read(o.root,2136)
            indices_by_key={entry.uid:i for i,entry in enumerate(self.desired.palette)}
            at=root_layout()['decals'][0]
            self.placements=self.blob(b''.join(packed(row,indices_by_key) for row in self.desired.rows),deadline,old=scenario[at:at+12])
            palette_header=scenario[0x368:0x374]
            if self.desired.palette!=o.model.palette:
                self.palette=self.allocate(len(self.desired.palette)*16,deadline,definition=palette_header[8:],stride=16,old=palette_header)
                palette_header=self.palette.header
                paths=b'';jobs=[]
                for i,entry in enumerate(self.desired.palette):
                    if not entry.path:continue
                    encoded=entry.path.replace('/','\\').removesuffix('.decal_system').encode('ascii')+b'\0'
                    jobs.append((i,entry, len(paths)));paths+=encoded
                names=self.blob(paths,deadline)
                self.operations([(9,self.palette.address+i*16,o.document.api.parse_group_tag('decs'),names.address+offset,o.loaded[entry.path])
                                 for i,entry,offset in jobs],deadline)
            shadow=bytearray(scenario)
            shadow[at:at+12]=self.placements.header;shadow[0x368:0x374]=palette_header
            self.scenario=self.blob(bytes(shadow),deadline)
            refs,guards=o.block(o.root+0x50,172,32);self.guards.extend(guards)
            active=self.operations([(19,0,0,0,0)],deadline)[0]
            selected=set(indices) if indices is not None else set(range(min(16,len(refs))))
            for bi,(reference,path) in enumerate(zip(refs,self.desired.bsps)):
                if bi not in selected:continue
                raw=p.read(reference,16);datum=struct.unpack_from('<I',raw,12)[0]
                if datum==0xffffffff:
                    if active&(1<<bi):raise PendingEdit('An active decal BSP is not resident.')
                    continue
                try:bsp,guards=tag_address(o,datum,path)
                except PendingEdit:
                    if active&(1<<bi):raise
                    continue
                self.guards.extend([(reference,raw),*guards])
                if any(c['bsp']==bsp for c in self.candidates):
                    raise PendingEdit('Two decal BSP references share a loaded root. Reload Live View before rebuilding them.')
                self.prepare_bsp(bi,datum,bsp,deadline)
            if not self.candidates:raise PendingEdit('No resident BSP is ready for decal cache generation.')
        except Exception:
            self.close(deadline)
            raise
        return self

    def prepare_bsp(self,index,datum,bsp,deadline):
        o=self.owner;p=self.process;original=p.read(bsp,1328)
        addresses,guards=o.block(bsp+0x138,140,256);self.guards.extend(guards)
        source=p.read(addresses[0],len(addresses)*140) if addresses else b''
        clusters=self.blob(source,deadline)
        shadow=bytearray(original)
        for at in (0x1d0,0x328,0x334):shadow[at:at+8]=bytes(8)
        shadow[0x138:0x144]=struct.pack('<I',len(addresses))+clusters.header[4:8]+original[0x140:0x144]
        shadow[0x340:0x3e8]=bytes(168)
        root=self.blob(bytes(shadow),deadline)
        epoch=self.memory+native.DECAL_EPOCHS+index*4
        generation=self.generations[index*4:index*4+4]
        candidate=dict(index=index,datum=datum,bsp=bsp,original=original,source=source,
                       addresses=addresses,clusters=clusters,root=root,initialized=False,epoch=(epoch,generation))
        self.candidates.append(candidate)
        for at,size in ((0x1d0,12),(0x328,12),(0x334,12),(0x340,168)):
            self.guards.extend((bsp+at+i,original[at+i:at+min(size,i+64)]) for i in range(0,size,64))
        self.guards.append((epoch,generation))
        pair=self.memory+native.SCRATCH+0x380
        p.write(pair,struct.pack('<2Q',root.address+0x340,168))
        self.operations([(34,p.base+code.GEOMETRY,pair,1,0)],deadline)
        candidate['initialized']=True
        descriptor=struct.pack('<QIIQQI4x',root.address,datum,index,bsp,self.scenario.address,o.expected[1][1])
        request=self.memory+native.DECAL_REQUEST;p.write(request,descriptor)
        # Streaming can invalidate a collision context between worker requests.
        # Check the loaded identities and cache generation again on the engine
        # thread immediately before the private builder dereferences them.
        result=native.exchange(o.session,o.expected,native.pack_guards(self.guards),[],deadline,operations=[(36,request,0,0,0)])
        if result!=[1]:
            reason=struct.unpack('<I',p.read(request+36,4))[0]
            if reason==2:raise PendingEdit('This decal cache exceeds Reach’s limit of 512 systems per cluster or 6,144 per BSP. Spread the placements across more clusters; existing geometry was retained.')
            raise PendingEdit('Sapien could not build a detached decal cache. Existing geometry was retained.')

    def validate(self,required,deadline):
        from .sapien_decal_baked import Baked
        owner=copy(self.owner);owner.model=self.desired
        owner.generations=self.generations[:64]
        projected=Baked(owner,roots={c['index']:c['root'].address for c in self.candidates},audit=bool(required))
        mapped={uid for uid,entries in projected.rows.items() if all(kind=='set' for kind,_,_ in entries)}
        missing=(set(required)&projected.sources)-mapped
        if missing:
            requested = {(uid, bsp) for uid in missing for bsp in range(min(16, len(self.desired.bsps)))}
            matches = match_projections(owner, projected, requested, deadline, staging_owner=self.owner)
            missing.difference_update(match.uid for match in matches)
            for match in matches:
                projected.rows.setdefault(match.uid, []).append(('set', match.address, match.raw))
                self.guards.append((match.address, match.raw))
        if missing:
            raise PendingEdit(f'{len(missing)} decal placement(s) could not be projected or identified in the rebuilt cache. Existing geometry was retained.')
        self.guards.extend(projected.headers)
        return projected

    def changes(self):
        writes=[];p=self.process
        def add(at,old,new):
            if old==new:return
            writes.extend((at+i,old[i:i+64],new[i:i+64]) for i in range(0,len(old),64))
        for candidate in self.candidates:
            root=candidate['root'].address;bsp=candidate['bsp'];old=candidate['original']
            for at,size in ((0x1d0,12),(0x328,12),(0x334,12),(0x340,168)):
                add(bsp+at,old[at:at+size],p.read(root+at,size))
            for i,at in enumerate(candidate['addresses']):
                add(at+0x20,candidate['source'][i*140+0x20:i*140+0x24],p.read(candidate['clusters'].address+i*140+0x20,4))
            at,raw=candidate['epoch'];add(at,raw,struct.pack('<I',(struct.unpack('<I',raw)[0]+1)&0xffffffff))
        for allocation,name in ((self.placements,'decals'),(self.palette,'decal palette')):
            if allocation is not None:add(self.owner.root+root_layout()[name][0],allocation.old,allocation.header)
        return self.guards,writes

    def published_generation(self):
        result=bytearray(self.generations[:64])
        for candidate in self.candidates:
            index=candidate['index'];value=struct.unpack_from('<I',result,index*4)[0]
            struct.pack_into('<I',result,index*4,(value+1)&0xffffffff)
        return bytes(result)

    def close(self,deadline):
        if self.closed or getattr(self.process,'sapien_sync_uncertain',False):return
        self.closed=True;p=self.process
        try:
            for candidate in self.candidates:
                root=candidate['root'].address
                if candidate['initialized']:
                    if self.published:p.write(root+0x340,candidate['original'][0x340:0x3e8])
                    self.operations([(37,p.base+code.GEOMETRY,root+0x340,1,0)],deadline)
                for at in (0x1d0,0x328,0x334):
                    if self.published:p.write(root+at,candidate['original'][at:at+12])
                    self.operations([(1,root+at,0,0,0)],deadline)
            for allocation in self.allocations:
                if self.published and allocation.old is not None:p.write(allocation.slot,allocation.old)
                self.operations([(1,allocation.slot,0,0,0)],deadline)
        except Exception:
            # Do not retry cleanup after an ambiguous ownership transfer.
            p.sapien_sync_uncertain=True
            raise
