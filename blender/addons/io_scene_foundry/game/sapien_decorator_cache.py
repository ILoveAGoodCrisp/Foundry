"""Detached Reach decorator sources and per-BSP render-cache ownership.

This layer handles native storage only. Authoring validation, stable point IDs,
dependency loading and projection acceptance belong to the Blender-owned model.
"""
from concurrent.futures import CancelledError
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import PureWindowsPath
from math import isfinite
import struct

from .sapien_authoring import TABLE
from .sapien_clusters import tag_address
from .sapien_objective_tree import PendingEdit
from . import sapien_sync_native as native, sapien_decal_native as geometry, sapien_decorator_native as decorator


LIGHT_BATCH_INSTANCES = 1024
MAX_REVIEW_PLACEMENTS = 32


class StreamingChanged(PendingEdit):
    """An edit can be tried again once Sapien has settled its BSPs."""


@dataclass(frozen=True)
class Set:
    path: str
    datum: int
    rows: bytes
    address: int = 0


def cloned_scope(indices, masks):
    """Include every BSP that can share a rendered placement with this scope."""
    scope = sum(1 << index for index in indices)
    valid = (1 << len(masks)) - 1
    groups = tuple(((mask | (1 << index)) & valid) for index, mask in enumerate(masks))
    while True:
        expanded = scope
        for group in groups:
            if scope & group:
                expanded |= group
        if expanded == scope:
            return frozenset(index for index in range(len(masks)) if scope & (1 << index))
        scope = expanded


def reference(owner,raw,guards):
    group,token,length,datum=struct.unpack('<4I',raw)
    if not length:return '',datum
    if group!=0x64637472 or not 0<length<256:raise PendingEdit('Unexpected decorator-set reference.')
    p=owner.process;at=p.base+TABLE+(token>>28)*8
    page=p.read(at,8);guards.append((at,page))
    address=(struct.unpack('<Q',page)[0]+token*4)&0xffffffffffffffff
    if not 0x10000<=address<0x7fffffffffff-length-1:raise PendingEdit('Invalid decorator-set name address.')
    name=p.read(address,length+1);guards.append((address,name))
    if name[-1]:raise PendingEdit('Unterminated decorator-set name.')
    path=PureWindowsPath(name[:-1].decode('ascii')).as_posix()+'.decorator_set'
    if datum!=0xffffffff:
        loaded=PureWindowsPath(p.dropped_tag_name(datum)).as_posix()+'.decorator_set'
        if loaded.casefold()!=path.casefold():raise PendingEdit('The loaded decorator set differs from its scenario reference.')
    return path,datum


class Source:
    def __init__(self,owner,*,previous=None):
        self.owner=owner;self.guards=[];p=owner.process
        self.scenario=p.read(owner.root,2136);self.guards.append((owner.root,self.scenario))
        self.header=self.scenario[0x758:0x764]
        groups,guards=owner.block(owner.root+0x758,152,1);self.guards.extend(guards)
        self.group_address=self.palette_address=0
        self.group=bytes(152);self.palette=b'';self.sets=()
        if not groups:return
        self.group_address=groups[0]
        self.group=p.read(self.group_address,152);self.guards.append((self.group_address,self.group))
        self.palette_address,count,guards=owner.block_data(self.group_address+0x80,36,8);self.guards.extend(guards)
        self.palette=p.read(self.palette_address,count*36) if count else b''
        if self.palette:self.guards.append((self.palette_address,self.palette))
        addresses,guards=owner.block(self.group_address+0x8c,28,48);self.guards.extend(guards)
        sets=[]
        previous_sets = previous.sets if previous is not None else ()
        for index,address in enumerate(addresses):
            raw=p.read(address,28);self.guards.append((address,raw))
            path,datum=reference(owner,raw[:16],self.guards)
            at,count,guards=owner.block_data(address+16,80,262144);self.guards.extend(guards)
            old = previous_sets[index] if index < len(previous_sets) else None
            size = count * 80
            # The publication guard still compares these bytes in Sapien. A
            # borrowed snapshot is never evidence that the engine kept them.
            if old is not None and (path, datum, at, size) == (old.path, old.datum, old.address, len(old.rows)):
                item = old
            else:
                item = Set(path, datum, p.read(at, size) if count else b'', at)
            if item.rows:
                self.guards.append((at, item.rows))
            sets.append(item)
        self.sets=tuple(sets)

    def acknowledge_brush(self, brush, palette):
        """Check the scalar write and retain the placement bytes guarded at commit."""
        process = self.owner.process
        group = brush + self.group[len(brush):]
        if (process.read(self.owner.root + 0x758, len(self.header)) != self.header
                or process.read(self.group_address, len(group)) != group
                or (palette and process.read(self.palette_address, len(palette)) != palette)):
            raise PendingEdit('Sapien did not retain the decorator brush options or palettes.')
        self.owner.check()
        updates = {self.group_address: group}
        if palette:
            updates[self.palette_address] = palette
        self.guards = [(address, updates.get(address, raw)) for address, raw in self.guards]
        self.group, self.palette = group, palette


def rendered_counts(owner, document, active):
    """Count the instances in each loaded BSP's native decorator render cache."""
    process = owner.process
    addresses, _ = owner.block(owner.root + 0x50, 172, 16)
    refs = document.block(document.tag.root(), 'structure bsps')
    if len(addresses) != len(refs):
        raise PendingEdit('The decorator review loaded an unexpected BSP table.')
    result = {}
    for index, (address, row) in enumerate(zip(addresses, refs, strict=True)):
        if not active & (1 << index):
            continue
        path = document.reference(row, 'structure bsp').RelativePathWithExtension
        datum = struct.unpack_from('<I', process.read(address, 16), 12)[0]
        root, _ = tag_address(owner, datum, path)
        clusters, _ = owner.block(root + 0x138, 140, 255)
        total = 0
        for cluster in clusters:
            pointer, count, _ = owner.block_data(cluster + 0x50, 60, 65536)
            data = process.read(pointer, 60 * count) if count else b''
            for row in range(count):
                entries = struct.unpack_from('<h', data, row * 60)[0]
                if entries < 0:
                    raise PendingEdit('A rebuilt BSP has an invalid decorator render cache.')
                total += entries
        result[index] = total
    owner.check()
    return result


@dataclass(frozen=True)
class SourceBinding:
    path: str
    authored: bytes
    bsps: bytes


@dataclass(frozen=True)
class LostPlacement:
    set_index: int
    row: int
    path: str
    position: tuple[float, float, float] | None = field(compare=False)


@dataclass(frozen=True)
class SourceLoss:
    count: int
    placements: tuple[LostPlacement, ...] = ()


def source_bindings(owner):
    """Read one primary BSP per source row without retaining render caches."""
    import numpy as np

    from ..tags.scenario_decorator_edits import authored_buffer
    from ..tags.scenario_decorator_points import WIRE

    source = Source(owner)
    bindings = []
    for item in source.sets:
        cached = np.frombuffer(item.rows, dtype=WIRE)['cache']
        bsp = cached[:, 0]
        valid = (bsp >= 0) & (bsp < 16) & (cached[:, 2] >= 0) & (cached[:, 3] >= 0)
        bindings.append(SourceBinding(item.path, sha256(authored_buffer(item.rows)).digest(),
                                      np.where(valid, bsp, 255).astype(np.uint8).tobytes()))
    owner.check()
    return source, (source.group[80:128], tuple(bindings))


def lost_source_bindings(owner, saved, deficits, tags_root, *, single_bsp=None):
    """Locate missing source rows in the same authored placement list."""
    import numpy as np

    from ..tags.scenario_decorator_points import normalized, positions, read_types

    tracked = {bsp for bsp, count in deficits.items() if 0 < count <= MAX_REVIEW_PLACEMENTS}
    if single_bsp is not None:
        bsp, previous_count, _ = single_bsp
        # Primary ownership can omit cloned placements. A single loaded BSP
        # with matching source and render totals supports the identity check.
        if sum(row.bsps.count(bytes((bsp,))) for row in saved[1]) == previous_count:
            tracked.add(bsp)
        else:
            single_bsp = None
    if not tracked:
        return {}
    source, (frame, current) = source_bindings(owner)
    if frame != saved[0] or len(current) != len(saved[1]):
        return {}
    lost = {bsp: [] for bsp in tracked}
    removed = dict.fromkeys(tracked, 0)
    added = dict.fromkeys(tracked, 0)
    for index, (old, new) in enumerate(zip(saved[1], current, strict=True)):
        if (old.path, old.authored, len(old.bsps)) != (new.path, new.authored, len(new.bsps)):
            return {}
        before, after = (np.frombuffer(row.bsps, dtype=np.uint8) for row in (old, new))
        changed = np.flatnonzero(before != after)
        for bsp in tracked:
            rows = changed[before[changed] == bsp]
            removed[bsp] += len(rows)
            added[bsp] += int(np.count_nonzero(after[changed] == bsp))
            remaining = MAX_REVIEW_PLACEMENTS - len(lost[bsp])
            lost[bsp].extend((index, int(row)) for row in rows[:remaining])

    result = {}
    types = {}
    for bsp in sorted(tracked):
        count = removed[bsp]
        if not count:
            continue
        reconciled = False
        if single_bsp is not None:
            scoped_bsp, previous_count, current_count = single_bsp
            reconciled = bsp == scoped_bsp and previous_count - count + added[bsp] == current_count
        if not reconciled and (added[bsp] or count != deficits.get(bsp)):
            continue
        points = []
        for index, row in lost[bsp]:
            item = source.sets[index]
            position = None
            try:
                if item.path not in types:
                    types[item.path] = read_types(tags_root, item.path)
                pose = normalized(item.rows[row * 80:(row + 1) * 80])
                kind = int(pose['info'][0, 0])
                models = types[item.path]
                if kind < len(models) and models[kind].valid:
                    world = positions(pose, source.group, models)[0]
                    if np.isfinite(world).all():
                        position = tuple(map(float, world))
            except (OSError, RuntimeError, ValueError):
                # The source slot is known even if its display pose cannot be decoded.
                pass
            points.append(LostPlacement(index, row, item.path, position))
        result[bsp] = SourceLoss(count, tuple(points))
    return result


def lighting_batches(clusters, limit):
    """Group whole render subparts, retaining their cluster and source order."""
    batch = []
    cost = 0
    for cluster, parts in enumerate(clusters):
        for index, instances in enumerate(parts):
            if instances < 0:
                raise PendingEdit('The decorator builder returned an invalid instance count.')
            cost_of_part = max(instances, 1)
            if batch and cost + cost_of_part > limit:
                yield batch
                batch = []
                cost = 0
            if batch and batch[-1][0] == cluster:
                batch[-1] = cluster, batch[-1][1], index + 1
            else:
                batch.append((cluster, index, index + 1))
            cost += cost_of_part
    if batch:
        yield batch


class Tree:
    def __init__(self,owner,arena,source,sets,palette,group,deadline,*,present=True):
        self.owner=owner;self.arena=arena;self.source=source;p=owner.process
        self.present=present
        if len(sets)>48 or len(palette)%36 or len(palette)>8*36 or len(group)!=152:
            raise ValueError('Invalid decorator source layout')
        for item in sets:
            if len(item.rows)%80 or len(item.rows)>262144*80:raise ValueError('Invalid decorator placement buffer')
        self.root=arena.allocate(1,152,source.header[8:],deadline,limit=1)
        defaults=p.read(self.root.address,152)
        after=bytearray(group)
        if not struct.unpack_from('<I',source.header)[0] and after[80:128]==bytes(48):
            # Empty native groups have zero vectors; use the editor's identity
            # frame so new authored points do not collapse to the origin.
            after[80:128]=struct.pack('<12f',0,0,0,1,0,0,0,1,0,0,0,1)
        for at in (0x80,0x8c):after[at:at+12]=bytes(8)+defaults[at+8:at+12]
        self.placement_count=sum(len(s.rows)//80 for s in sets)
        struct.pack_into('<I',after,72,self.placement_count)
        arena.write(self.root.address,bytes(after))
        self.sets=arena.allocate(len(sets),28,defaults[0x94:0x98],deadline,limit=48)
        template=self.sets
        if not sets:template=arena.allocate(1,28,defaults[0x94:0x98],deadline,limit=48)
        self.scalar_definition=p.read(template.address+24,4)
        requests=[(len(palette)//36,36,defaults[0x88:0x8c],8)]
        requests.extend((len(item.rows)//80,80,p.read(self.sets.address+i*28+24,4),262144) for i,item in enumerate(sets))
        self.palette,*self.points=arena.allocate_many(requests,deadline)
        if palette:arena.write(self.palette.address,palette)
        names=bytearray();jobs=[]
        for i,item in enumerate(sets):
            row=self.sets.address+i*28
            if item.path:
                path=PureWindowsPath(item.path)
                if path.is_absolute() or path.drive or '..' in path.parts or path.suffix.casefold()!='.decorator_set':
                    raise ValueError('Use a project-relative decorator_set reference')
                encoded=str(path.with_suffix('')).encode('ascii')+b'\0'
                if len(encoded)>256:raise ValueError('Decorator-set path is too long')
                jobs.append((row,len(names),item.datum));names.extend(encoded)
            elif item.rows:raise PendingEdit('Choose a decorator set before adding its points.')
            points=self.points[i]
            if item.rows:arena.write(points.address,item.rows)
            arena.link(row+16,points)
        if jobs:
            storage=arena.blob(bytes(names),self.scalar_definition,deadline)
            owner.staging.operations([(9,row,0x64637472,storage.address+offset,datum) for row,offset,datum in jobs],deadline)
        arena.link(self.root.address+0x80,self.palette)
        arena.link(self.root.address+0x8c,self.sets)
        scenario=bytearray(source.scenario);scenario[0x758:0x764]=self.root.header
        self.scenario=arena.blob(bytes(scenario),self.scalar_definition,deadline)

    def changes(self):return [(self.owner.root+0x758,self.source.header,self.root.header if self.present else bytes(8)+self.source.header[8:])]

    def published(self):
        if self.present:self.arena.published(self.root,self.source.header)
        else:self.arena.retire(self.source.header)


class BSP:
    def __init__(self,owner,arena,tree,index,datum,path,generations):
        self.owner=owner;self.arena=arena;self.tree=tree;self.index=index;self.datum=datum
        self.closed=self.published=self.initialized=False
        self.bsp,self.guards=tag_address(owner,datum,path)
        at=owner.process.sapien_sync_callback+native.DECORATOR_EPOCHS
        # Use the same idle epoch snapshot throughout staging and publication.
        # A new stream rejects the whole candidate before its native build.
        self.generations=generations
        self.guards.append((at,generations+bytes(64)))

    def prepare(self,deadline,*,check_cancel=None):
        o=self.owner;p=o.process;a=self.arena
        self.original=p.read(self.bsp,1328);self.guards.append((self.bsp,self.original))
        self.addresses,guards=o.block(self.bsp+0x138,140,255);self.guards.extend(guards)
        self.cluster_raw=p.read(self.addresses[0],len(self.addresses)*140) if self.addresses else b''
        if self.cluster_raw:self.guards.append((self.addresses[0],self.cluster_raw))
        clusters=bytearray(self.cluster_raw)
        for i in range(len(self.addresses)):clusters[i*140+0x50:i*140+0x58]=bytes(8)
        root=bytearray(self.original)
        root[0x274:0x27c]=bytes(8);root[0x280:0x328]=bytes(168)
        # Root and cluster storage can be allocated together; their native block
        # definitions are scalar-only and neither follows borrowed children.
        self.clusters,self.root=a.blobs((bytes(clusters),bytes(root)),self.tree.scalar_definition,deadline)
        root[0x138:0x144]=struct.pack('<I',len(self.addresses))+self.clusters.header[4:8]+self.original[0x140:0x144]
        a.write(self.root.address,bytes(root))
        pair=a.blob(struct.pack('<2Q',self.root.address+0x280,168),self.tree.scalar_definition,deadline)
        split = self.tree.placement_count > LIGHT_BATCH_INSTANCES
        if check_cancel is not None:check_cancel()
        self.build(deadline, decorator.GEOMETRY if split else decorator.COMPLETE,
                   initializer=pair.address, check_cancel=check_cancel)
        if split:
            self.light_batches(deadline,check_cancel=check_cancel)
        self.validate()
        return self

    def build(self, deadline, phase, *, initializer=None, check_cancel=None):
        o=self.owner;p=o.process;a=self.arena
        request=p.sapien_sync_callback+native.DECAL_REQUEST
        data=struct.pack('<QIIQQII',self.root.address,self.datum,self.index,self.bsp,self.tree.scenario.address,
                         o.expected[1][1],phase)
        a.write(request,data)
        # The builder receives detached sources. Their original point bytes
        # are compared at the final publication, once for every candidate.
        # Keep the live root and borrowed BSP inputs guarded during each build.
        guards=[(o.root,self.tree.source.scenario),*self.guards,*a.guards,(request,data)]
        operations=[(38,request,0,0,0)]
        if initializer is not None:
            operations.insert(0,(34,p.base+geometry.GEOMETRY,initializer,1,0))
        try:
            result = native.exchange(o.session, o.expected, guards, [], deadline,
                                     operations=operations, before_submit=check_cancel)
        except (native.DataChanged, PendingEdit, CancelledError):
            # Guard rejection precedes both operations. The zeroed resource
            # bytes also stay uninitialized if preparation cannot allocate
            # the comparison snapshot or hits the deadline before submission.
            raise
        except Exception:
            # A later opcode/transport failure may follow successful init.
            # Retain the private allocations rather than guess ownership.
            p.sapien_sync_uncertain=True
            raise
        if initializer is not None:
            self.initialized=True
        if result!=[1]*len(operations):
            raise StreamingChanged('The decorator BSP changed before its private build.')

    def light_batches(self, deadline, *, check_cancel=None):
        o=self.owner;p=o.process
        address=self.clusters.address
        full=p.read(address,len(self.addresses)*140) if self.addresses else b''
        counts=[]
        for index in range(len(self.addresses)):
            pointer,count,_=o.block_data(address+index*140+0x50,60,65536)
            data=p.read(pointer,count*60) if count else b''
            counts.append(tuple(struct.unpack_from('<h',data,row*60)[0] for row in range(count)))
        batches=tuple(lighting_batches(counts,LIGHT_BATCH_INSTANCES))
        if len(batches)<=1:
            if check_cancel is not None:check_cancel()
            self.build(deadline, decorator.LIGHT, check_cancel=check_cancel)
            return

        # Each callback lights and sorts only the exposed whole subparts. The
        # private cluster array keeps its original indices for lighting probes.
        empty=bytearray(full)
        lit=bytearray(full)
        for index in range(len(self.addresses)):
            base=index*140
            struct.pack_into('<I',empty,base+0x50,0)
            lit[base+0x24]|=0x10

        try:
            for windows in batches:
                if check_cancel is not None:check_cancel()
                scoped=bytearray(empty)
                for index,start,stop in windows:
                    base=index*140
                    token=struct.unpack_from('<I',full,base+0x54)[0]
                    shifted=token+start*60//4
                    if shifted >> 28 != token >> 28:
                        raise PendingEdit('A decorator subpart window crosses its native allocation page.')
                    struct.pack_into('<2I',scoped,base+0x50,stop-start,shifted)
                    scoped[base+0x24]&=~0x10
                self.arena.write(address,bytes(scoped))
                self.build(deadline, decorator.LIGHT, check_cancel=check_cancel)
        except Exception:
            # Cleanup disposes every subpart, including windows already lit.
            if not getattr(p,'sapien_sync_uncertain',False):
                self.arena.write(address,full)
            raise
        self.arena.write(address,bytes(lit))

    def validate(self):
        o=self.owner;p=o.process
        references,guards=o.block(self.root.address+0x274,16,48)
        total=0
        for i in range(len(self.addresses)):
            at,count,guards=o.block_data(self.clusters.address+i*140+0x50,60,65536)
            raw=p.read(at,count*60) if count else b''
            for j in range(count):
                record=raw[j*60:(j+1)*60];instances=struct.unpack_from('<h',record)[0]
                numbers=struct.unpack_from('<10f',record,8)
                if instances<0 or record[2]>=len(references) or not all(isfinite(v) for v in numbers):
                    raise PendingEdit('The decorator cache exceeded a native buffer or produced invalid geometry. Existing rendering was retained.')
                ranges,n,more=o.block_data(at+j*60+48,2,32767)
                previous=0
                for index, in struct.iter_unpack('<H',p.read(ranges,n*2) if n else b''):
                    if not previous<=index<=instances:
                        raise PendingEdit('Decorator model ranges do not match their lit instance buffer. Existing rendering was retained.')
                    previous=index
                total+=instances
        if total and p.read(self.root.address+0x280+148,4)==b'\xff'*4:
            raise PendingEdit('The decorator renderer could not allocate its geometry resource. Existing rendering was retained.')
        self.count=total
        return total

    def changes(self):
        p=self.owner.process;writes=[]
        def add(at,old,new):
            if old!=new:writes.extend((at+i,old[i:i+64],new[i:i+64]) for i in range(0,len(old),64))
        for at,size in ((0x274,12),(0x280,168)):
            add(self.bsp+at,self.original[at:at+size],p.read(self.root.address+at,size))
        for i,at in enumerate(self.addresses):
            add(at+0x50,self.cluster_raw[i*140+0x50:i*140+0x5c],p.read(self.clusters.address+i*140+0x50,12))
            old=self.cluster_raw[i*140+0x24:i*140+0x26]
            new=p.read(self.clusters.address+i*140+0x24,2)
            if (int.from_bytes(old,'little')^int.from_bytes(new,'little'))&~0x10:
                raise PendingEdit('The decorator builder changed unrelated cluster flags. Existing geometry was retained.')
            add(at+0x24,old,new)
        at=self.owner.process.sapien_sync_callback+native.DECORATOR_EPOCHS+self.index*4
        old=self.generations[self.index*4:self.index*4+4]
        add(at,old,struct.pack('<I',(struct.unpack('<I',old)[0]+1)&0xffffffff))
        return writes

    def close(self,deadline):
        if self.closed or getattr(self.owner.process,'sapien_sync_uncertain',False):return
        self.closed=True;p=self.owner.process
        if not hasattr(self,'root'):return
        try:
            jobs=[]
            if self.initialized:
                if self.published:self.arena.write(self.root.address+0x280,self.original[0x280:0x328])
                jobs.append((37,p.base+geometry.GEOMETRY,self.root.address+0x280,1,0))
            if self.published:self.arena.write(self.root.address+0x274,self.original[0x274:0x280])
            jobs.append((1,self.root.address+0x274,0,0,0))
            for i in range(len(self.addresses)):
                at=self.clusters.address+i*140+0x50
                if self.published:self.arena.write(at,self.cluster_raw[i*140+0x50:i*140+0x5c])
                jobs.append((1,at,0,0,0))
            self.owner.staging.operations(jobs,deadline)
        except Exception:
            p.sapien_sync_uncertain=True
            raise
