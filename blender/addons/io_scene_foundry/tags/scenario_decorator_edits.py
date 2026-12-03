"""Packed Reach decorator authoring, preserving native source/cache metadata.

Point IDs belong to the Blender document and never replace engine-generated
BSP/cluster indices. Complete 80-byte rows remain packed; reading a large map
does not create hundreds of thousands of Python placement objects.
"""
from dataclasses import dataclass,replace
from functools import cached_property,lru_cache
from hashlib import sha256
from math import isfinite
from pathlib import Path,PureWindowsPath
import base64
import json
import importlib
import struct
import zlib

from .scenario_ai import block,value
from .scenario_resources import _fingerprint,_copy_struct,_references

STRIDE=80
IDENTITY=struct.pack('<12f',0,0,0,1,0,0,0,1,0,0,0,1)
RESOURCE_GROUP = 'dc*s'
LINKED = 'Merge the linked Decorators resource before editing its different source data.'


def ids(count):return b''.join(struct.pack('<I',i+1) for i in range(count))


@lru_cache(maxsize=8)
def keys(data):return tuple(v for v, in struct.iter_unpack('<I',data))


@lru_cache(maxsize=8)
def valid_ids(data):
    if len(data)%4:return False
    if len(data)>=4096:
        try:
            import numpy as np
        except ModuleNotFoundError:pass
        else:
            values=np.frombuffer(data,dtype='<u4')
            if values.min()==0 or values.max()>=0x80000000:return False
            return bool(np.all(values[1:]>values[:-1]) or np.unique(values).size==values.size)
    values=keys(data)
    return all(0<v<0x80000000 for v in values) and len(set(values))==len(values)


def authored(raw):
    """491E20 stores the pre-frame origin/scale under its generated flag."""
    result=bytearray(raw[:48])
    if raw[15]&2:
        result[:12]=raw[48:60];result[32:36]=raw[60:64]
    result[15]&=~2
    return bytes(result)


def authored_buffer(rows):
    if len(rows)>=80*1024:
        try:
            import numpy as np
        except ModuleNotFoundError:pass
        else:
            wire=np.frombuffer(rows,dtype=np.uint8).reshape(-1,80)
            data=wire[:,:48].copy();cached=(wire[:,15]&2)!=0
            data[cached,:12]=wire[cached,48:60];data[cached,32:36]=wire[cached,60:64]
            data[:,15]&=253
            return data.tobytes()
    return b''.join(authored(rows[at:at+80]) for at in range(0,len(rows),80))


def same_source(a, b):
    return a[48:72] == b[48:72] and authored(a) == authored(b)


def changed_points(before, after):
    """Return authored edits and additions in the new set's row order."""
    count = len(after.ids) // 4
    if before is None or not before.ids:
        return range(count)
    if after.ids.startswith(before.ids) and after.rows.startswith(before.rows):
        return range(len(before.ids) // 4, count)
    if before.ids.startswith(after.ids) and before.rows.startswith(after.rows):
        return ()
    if count >= 1024:
        try:
            import numpy as np
        except ModuleNotFoundError:
            pass
        else:
            if before.ids == after.ids:
                # Most point-property strokes touch only a handful of rows.
                # Inspect their authored fields and ignore the final cache indices.
                wire = np.dtype([('placement', 'V72'), ('cache', 'V8')])
                old = np.frombuffer(before.rows, dtype=wire)['placement']
                new = np.frombuffer(after.rows, dtype=wire)['placement']
                candidates = np.flatnonzero(old != new)
                if len(candidates) <= 128:
                    return [i for i in candidates if not same_source(
                        before.rows[i*STRIDE:(i+1)*STRIDE], after.rows[i*STRIDE:(i+1)*STRIDE])]
            old_pose = np.frombuffer(authored_buffer(before.rows), dtype=np.uint8).reshape(-1, 48)
            new_pose = np.frombuffer(authored_buffer(after.rows), dtype=np.uint8).reshape(-1, 48)
            old_surface = np.frombuffer(before.rows, dtype=np.uint8).reshape(-1, STRIDE)[:, 48:72]
            new_surface = np.frombuffer(after.rows, dtype=np.uint8).reshape(-1, STRIDE)[:, 48:72]
            if before.ids == after.ids:
                return np.flatnonzero((old_pose != new_pose).any(axis=1) | (old_surface != new_surface).any(axis=1))

            old_ids = np.frombuffer(before.ids, dtype='<u4')
            new_ids = np.frombuffer(after.ids, dtype='<u4')
            order = np.argsort(old_ids)
            indices = np.searchsorted(old_ids, new_ids, sorter=order)
            sources = order[np.minimum(indices, len(old_ids) - 1)]
            retained = np.flatnonzero((indices < len(old_ids)) & (old_ids[sources] == new_ids))
            sources = sources[retained]
            changed = np.ones(count, dtype=bool)
            changed[retained] = ((old_pose[sources] != new_pose[retained]).any(axis=1)
                                 | (old_surface[sources] != new_surface[retained]).any(axis=1))
            return np.flatnonzero(changed)

    changed = []
    sources = range(count) if before.ids == after.ids else (before.positions.get(uid) for uid in after.key_list)
    for index, source in enumerate(sources):
        if source is None or not same_source(after.rows[index*STRIDE:(index+1)*STRIDE],
                                             before.rows[source*STRIDE:(source+1)*STRIDE]):
            changed.append(index)
    return changed


def point(raw=None,*,position=None,rotation=None,scale=None,tint=None,kind=None,motion=None,ground=None,bsp=-1,
          original_point=None,original_normal=None):
    old=raw or bytes(80);result=bytearray(old)
    result[:48]=authored(old)
    fields=((0,'3f',position),(16,'4f',rotation),(32,'f',None if scale is None else (scale,)),(36,'3f',tint))
    if raw is None:
        struct.pack_into('<4f',result,16,0,0,0,1);struct.pack_into('<f',result,32,1.)
        struct.pack_into('<3f',result,36,1.,1.,1.)
    for at,fmt,data in fields:
        if data is not None:struct.pack_into('<'+fmt,result,at,*data)
    for at,data in ((12,kind),(13,motion),(14,ground)):
        if data is not None:
            if not isinstance(data,int) or not 0<=data<=255:raise ValueError('Decorator type, motion and ground tint must fit an unsigned byte.')
            result[at]=data
    if original_point is not None:
        struct.pack_into('<3f',result,48,*original_point)
    elif raw is None or position is not None:
        result[48:60]=result[:12]
    if original_normal is not None:
        struct.pack_into('<3f',result,60,*original_normal)
    elif raw is None:
        struct.pack_into('<3f',result,60,0.,0.,1.)
    struct.pack_into('<4h',result,72,bsp,-1,-1,-1)
    return bytes(result)


@dataclass(frozen=True)
class Set:
    uid: str
    path: str
    rows: bytes=b''
    ids: bytes=b''

    @cached_property
    def key_list(self):return keys(self.ids)

    @cached_property
    def ids_valid(self):
        return valid_ids(self.ids)

    @cached_property
    def positions(self):return {key:i for i,key in enumerate(self.key_list)}

    @cached_property
    def signature(self):
        return sha256(authored_buffer(self.rows)).digest()

    @cached_property
    def surface_signature(self):
        if len(self.rows)>=80*1024:
            try:
                import numpy as np
            except ModuleNotFoundError:pass
            else:
                return sha256(np.frombuffer(self.rows,dtype=np.uint8).reshape(-1,80)[:,48:72].tobytes()).digest()
        digest=sha256()
        for at in range(0,len(self.rows),80):digest.update(self.rows[at+48:at+72])
        return digest.digest()


@dataclass(frozen=True)
class Palette:
    uid: str
    name: str
    sets: tuple=('',)*8
    weights: tuple=(0,)*8


@dataclass(frozen=True)
class Catalog:
    revision: str
    sets: tuple=()
    palette: tuple=()
    group: bytes=bytes(80)+IDENTITY
    current_set: str=''
    current_palette: str=''
    bsps: tuple=()
    present: bool=True


@dataclass(frozen=True)
class Edit:
    before: Catalog
    after: Catalog


@dataclass(frozen=True)
class Saved:
    catalog: Catalog
    count: int
    resource: tuple[Path, str] | None = None


def packed(data):return base64.b64encode(zlib.compress(data,1)).decode('ascii')
def unpacked(data,limit):
    stream=zlib.decompressobj();result=stream.decompress(base64.b64decode(data,validate=True),limit+1)
    if len(result)>limit or not stream.eof or stream.unused_data or stream.unconsumed_tail:
        raise ValueError('Invalid or oversized packed decorator data.')
    return result


def encode(cat):
    return json.dumps(dict(revision=cat.revision,sets=[dict(uid=s.uid,path=s.path,rows=packed(s.rows),ids=packed(s.ids)) for s in cat.sets],
        palette=[dict(uid=p.uid,name=p.name,sets=p.sets,weights=p.weights) for p in cat.palette],group=packed(cat.group),
        current_set=cat.current_set,current_palette=cat.current_palette,bsps=cat.bsps,present=cat.present),separators=(',',':'))


def decode(text):
    data=json.loads(text)
    return Catalog(data['revision'],tuple(Set(s['uid'],s['path'],unpacked(s['rows'],262144*80),unpacked(s['ids'],262144*4)) for s in data['sets']),
        tuple(Palette(p['uid'],p['name'],tuple(p['sets']),tuple(p['weights'])) for p in data['palette']),unpacked(data['group'],128),
        data['current_set'],data['current_palette'],tuple(data['bsps']),data['present'])


def selected(entries,index):return entries[index].uid if 0<=index<len(entries) else '' if index==-1 else '#index:'+str(index)
def ordinal(entries,key):return next((i for i,e in enumerate(entries) if e.uid==key),int(key[7:]) if key.startswith('#index:') else -1)


def catalog(doc,identities=None, *, source=None):
    root=doc.tag.root();source=root if source is None else source
    groups=block(source,'decorators')
    revision=sha256(_fingerprint(source.field('decorators'))+_fingerprint(root.field('structure bsps'))).hexdigest()
    bsps=tuple(ref.RelativePathWithExtension if (ref:=doc.reference(row,'structure bsp')) else '' for row in block(root,'structure bsps'))
    if not groups:return Catalog(revision,bsps=bsps,present=False)
    group=groups[0];sets=[];palette=[]
    for i,row in enumerate(block(group,'sets')):
        raw=b''.join(bytes(p.raw) for p in block(row,'placements'))
        previous=identities.sets[i] if identities and i<len(identities.sets) else None
        point_ids=previous.ids if previous and len(previous.ids)==len(raw)//20 else ids(len(raw)//80)
        ref=doc.reference(row,'decorator set')
        sets.append(Set(previous.uid if previous else f'set:{i}',ref.RelativePathWithExtension.replace('\\','/') if ref else '',raw,point_ids))
    for i,row in enumerate(block(group,'palette')):
        previous=identities.palette[i] if identities and i<len(identities.palette) else None
        palette.append(Palette(previous.uid if previous else f'palette:{i}',str(value(row,'name')),
            tuple(selected(sets,int(value(row,'decorator set '+str(j)))) for j in range(8)),
            tuple(int(value(row,'decorator weight '+str(j))) for j in range(8))))
    raw=bytes(group.raw)[:128]
    return Catalog(revision,tuple(sets),tuple(palette),raw,selected(sets,struct.unpack_from('<i',raw,40)[0]),
                   selected(palette,struct.unpack_from('<i',raw,36)[0]),bsps)


def _settings(cat):
    if not cat.present:return (),b'','','',False
    group=bytearray(cat.group);group[36:44]=bytes(8);group[72:80]=bytes(8)
    return cat.palette,bytes(group),cat.current_set,cat.current_palette,cat.present


def values(cat):
    sets = tuple((s.uid,s.path,s.ids,s.signature,s.surface_signature) for s in cat.sets) if cat.present else ()
    return (sets, *_settings(cat))


def same_values(left, right):
    """Compare authored state without hashing identical clouds or newly added IDs."""
    if left is right:return True
    if _settings(left)!=_settings(right):return False
    if not left.present:return True
    if len(left.sets)!=len(right.sets):return False
    for a,b in zip(left.sets,right.sets):
        if a is b:continue
        if (a.uid,a.path,a.ids)!=(b.uid,b.path,b.ids):return False
        if a.rows!=b.rows and (a.signature!=b.signature or a.surface_signature!=b.surface_signature):return False
    return True


def render_values(cat):
    """Brush choices and palette weights do not invalidate compiled geometry."""
    return cat.present,cat.group[80:128],tuple((s.path,s.signature) for s in cat.sets)


def linked_source(doc):
    from .scenario_resource_layout import read_tag
    from .scenario_structure_inspection import dependency_path

    refs = [(ref, layer) for ref, layer in _references(doc, existing_only=False)
            if ref.Extension == 'scenario_decorators_resource']
    if len(refs) != 1 or refs[0][1]:
        return None
    path = dependency_path(doc.tags_root, refs[0][0].RelativePathWithExtension)
    tag, data = read_tag(doc, path, RESOURCE_GROUP)
    return tag, (path, sha256(data).hexdigest())


def tag_path(name):
    path=PureWindowsPath(name)
    if not name or path.is_absolute() or path.drive or path.root or '..' in path.parts or ':' in name or '\0' in name or path.suffix.casefold()!='.decorator_set':
        raise ValueError('Choose a project-relative decorator_set tag.')
    return path.as_posix()


def validate(edit,actual,root=None):
    if edit.before.revision!=actual.revision or not same_values(edit.before,actual):
        raise ValueError('Decorator sources changed outside Blender. Reload Set Dressing.')
    after=edit.after
    if after.bsps!=actual.bsps:raise ValueError('Decorator BSP references changed. Reload Set Dressing.')
    if len(after.sets)>48 or len(after.palette)>8 or len(after.group)!=128:raise ValueError('Reach supports 48 decorator sets and 8 brush palettes.')
    if not after.present and (after.sets or after.palette):raise ValueError('Remove decorator points and brush palettes before removing their source group.')
    for at in (24,28,48,52,56,60,64,68,*range(80,128,4)):
        if after.group[at:at+4]!=actual.group[at:at+4]:
            v=struct.unpack_from('<f',after.group,at)[0]
            if not isfinite(v) or abs(v)>=1e8:raise ValueError('Decorator brush and frame values must be finite.')
    for entries in (after.sets,after.palette):
        if any(not e.uid for e in entries) or len({e.uid for e in entries})!=len(entries):raise ValueError('Duplicate decorator identity.')
    if {e.uid for e in after.sets}&{e.uid for e in after.palette}:raise ValueError('Sets and brush palettes need different identities.')
    previous={s.uid:s for s in actual.sets};known={s.uid for s in after.sets}
    old_palettes={p.uid:p for p in actual.palette}
    for entries,key,label in ((after.sets,after.current_set,'set'),(after.palette,after.current_palette,'brush palette')):
        if key and key not in {e.uid for e in entries}:
            if not key.startswith('#index:'):
                raise ValueError('Clear the selected decorator '+label+' before removing it.')
            if 0<=int(key[7:])<len(entries):
                raise ValueError('Repair the invalid current decorator '+label+' before adding entries.')
    for p in after.palette:
        old=old_palettes.get(p.uid)
        for i,key in enumerate(p.sets):
            if key.startswith('#index:') and 0<=int(key[7:])<len(after.sets):
                raise ValueError('Repair this brush palette’s invalid set reference before adding sets.')
        if old==p:continue
        if len(p.sets)!=8 or len(p.weights)!=8 or any(not isinstance(w,int) or not 0<=w<=32767 for w in p.weights):
            raise ValueError('Brush palettes use eight nonnegative signed-short weights.')
        if not p.name or '\0' in p.name or len(p.name.encode('utf8'))>127:raise ValueError('Give the brush palette a name of at most 127 UTF-8 bytes.')
        if any(key and key not in known and not (old and i<len(old.sets) and key==old.sets[i]) for i,key in enumerate(p.sets)):
            raise ValueError('Replace or clear missing decorator sets in this brush palette.')
    if any(key in previous and key not in known for p in after.palette for key in p.sets):raise ValueError('A brush palette still uses a removed decorator set.')
    for s in after.sets:
        if len(s.rows)%80 or len(s.rows)>262144*80 or len(s.ids)!=len(s.rows)//20:raise ValueError('Invalid packed decorator points or point IDs.')
        old=previous.get(s.uid)
        same_ids=old is not None and old.ids==s.ids
        if not (old.ids_valid if same_ids else s.ids_valid):raise ValueError('Decorator point IDs must be unique positive Blender integers.')
        if old and old.path==s.path and old.rows==s.rows and old.ids==s.ids:continue
        if old is None and any((s.path,s.rows,s.ids)==(p.path,p.rows,p.ids) for p in actual.sets):
            # Duplicating shipped source data is lossless even when legacy
            # transforms cannot be newly authored through the editor.
            continue
        changed_path=old is None or old.path!=s.path
        if changed_path:
            name=tag_path(s.path)
            if root is not None and not (Path(root)/name).is_file():raise ValueError('Missing decorator set: '+name)
        count=None
        indices=range(len(s.ids)//4) if changed_path else changed_points(old,s)
        for i in indices:
            row=s.rows[i*80:(i+1)*80]
            name=tag_path(s.path)
            normalized=authored(row)
            numbers=struct.unpack_from('<3f',normalized)+struct.unpack_from('<8f',normalized,16)+struct.unpack_from('<6f',row,48)
            if not all(isfinite(v) and abs(v)<1e8 for v in numbers):raise ValueError('Decorator transforms and tint must be finite.')
            q=struct.unpack_from('<4f',row,16);scale=struct.unpack_from('<f',authored(row),32)[0]
            if abs(sum(v*v for v in q)-1)>1e-4 or scale<=1e-6:raise ValueError('Use normalized decorator rotations and a positive uniform scale.')
            if any(not 0<=v<=1 for v in struct.unpack_from('<3f',row,36)):raise ValueError('Decorator tint must be between zero and one.')
            if root is not None and count is None:
                # Read project-relative dependencies through their intentional
                # junctions. No dependency is a writable scenario document.
                api=importlib.import_module('blam_tags')
                asset=api.TagFile.read(Path(root)/name)
                group=asset.group_tag if isinstance(asset.group_tag,str) else api.format_group_tag(asset.group_tag)
                if group.rstrip()!='dctr':raise ValueError('The selected file is not a decorator set.')
                count=len(block(asset.root(),'decorator types'))
            if count is not None and row[12]>=count:raise ValueError('Choose an existing type from this decorator set.')


def _patch_scalars(row,before,after,base=0):
    """Patch authored scalar bytes through typed fields, retaining unknown bits."""
    for field in row.fields():
        at=base+field.offset;size=field.wire_width;kind=field.type_name
        if kind=='struct':_patch_scalars(field.as_struct(),before,after,at);continue
        if not size or at+size>len(after) or before[at:at+size]==after[at:at+size]:continue
        data=after[at:at+size]
        if kind in {'byte flags','word flags','long flags'}:
            mask=int.from_bytes(data,'little');old=int.from_bytes(before[at:at+size],'little')
            names=field.options().names
            if (mask^old)>>len(names):raise ValueError('Preserve unknown decorator option bits.')
            for i,name in enumerate(names):field.set_flag(name,bool(mask&(1<<i)))
        elif kind in {'real','angle'}:field.set(struct.unpack('<f',data)[0])
        elif kind in {'real vector 3d','real point 3d','real rgb color'}:field.set(type(field.value)(*struct.unpack('<3f',data)))
        elif size in (1,2,4):field.set(int.from_bytes(data,'little',signed=True))
        else:raise ValueError('Unsupported decorator scalar change: '+field.clean_name)


def _write_point(row,data,templates):
    data=point(data,bsp=struct.unpack_from('<h',data,72)[0])
    flags=row.field('flags');mask=data[15];known=(1<<len(flags.options().names))-1
    unknown=mask&~known
    if unknown:
        source=templates.get(unknown)
        if source is None:raise ValueError('Unknown decorator flags require a preserved source row.')
        flags.copy_value_from(source)
    for i,name in enumerate(flags.options().names):flags.set_flag(name,bool(mask&(1<<i)))
    for name,at,n in (('position',0,3),('rotation',16,4),('tint color',36,3),('original point',48,3),('original normal',60,3)):
        field=row.field(name);field.set(type(field.value)(*struct.unpack_from('<'+'f'*n,data,at)))
    for name,at in (('type index',12),('motion scale',13),('ground tint',14)):
        v=data[at];row.field(name).set(v if v<128 else v-256)
    row.field('scale').set(struct.unpack_from('<f',data,32)[0])
    row.field('bsp index').set(struct.unpack_from('<i',data,72)[0])
    row.field('cluster index').set(struct.unpack_from('<h',data,76)[0])
    row.field('cluster decorator set index').set(struct.unpack_from('<h',data,78)[0])


def change_count(before,after):
    old={s.uid:s for s in before.sets};result=int(before.palette!=after.palette)
    for item in after.sets:
        source=old.get(item.uid)
        if source is None:result+=len(item.rows)//80+1;continue
        result+=int(source.path!=item.path)
        result+=len(changed_points(source,item))
        if source.ids==item.ids:continue
        target=set(item.key_list);result+=len(source.positions.keys()-target)
        result+=int(len(item.rows)==len(source.rows) and target==source.positions.keys())
    surviving={e.uid for e in after.sets}
    result+=sum(len(s.rows)//80+1 for s in before.sets if s.uid not in surviving)
    result+=int(not same_values(replace(before,sets=after.sets,palette=after.palette),after))
    return result


def reconcile_points(target,source,before,after):
    """Keep native opaque row data without appending a snapshot for every survivor.

    Normal brush deletes preserve survivor order. A single moved row uses a
    native move, while other permutations use swaps. IDs are Blender-only.
    """
    if not after.ids:target.clear();return
    if before is None:
        for _ in after.key_list:target.add()
        return
    if before.ids==after.ids:target.copy_from(source);return
    wanted=set(after.key_list)
    order=[key for key in before.key_list if key in wanted]
    if not order:
        target.clear()
        for _ in after.key_list:target.add()
        return
    target.copy_from(source)
    removed=[i for i,key in enumerate(before.key_list) if key not in wanted]
    for i in reversed(removed):target.delete(i)
    locations={key:i for i,key in enumerate(order)}
    for key in after.key_list:
        if key not in locations:locations[key]=len(order);order.append(key);target.add()
    desired=after.key_list
    first=next((i for i,(old,new) in enumerate(zip(order,desired)) if old!=new),None)
    if first is None:return
    last=next(i for i in range(len(order)-1,first-1,-1) if order[i]!=desired[i])
    if order[last]==desired[first] and tuple(order[first:last])==desired[first+1:last+1]:
        target.move_element(last,first)
        return
    if order[first]==desired[last] and tuple(order[first+1:last+1])==desired[first:last]:
        target.move_element(first,last)
        return
    for i in range(first,last+1):
        key=desired[i]
        j=locations[key]
        if i!=j:
            target.swap(i,j);other=order[i];order[i],order[j]=key,other
            locations[key],locations[other]=i,j


def stage(doc,edit,baseline=None):
    if edit is None:return None
    actual=baseline or catalog(doc,edit.before);validate(edit,actual,doc.tags_root)
    if same_values(actual,edit.after):return Saved(actual,0)
    after=edit.after;groups=block(doc.tag.root(),'decorators')
    linked = linked_source(doc)
    resource = scratch = None
    if linked is not None:
        source, resource = linked
        stored = catalog(doc, actual, source=source.root())
        if stored.present and not same_values(stored,actual):
            raise ValueError(LINKED)
        if not resource[0].is_relative_to(doc.tags_root):
            raise ValueError('Prepare a Resource Copy or merge the linked Decorators resource before saving to another tag folder.')
        if stored.present:
            scratch = source
    if not after.present:
        groups.clear();doc.tag_has_changes=True
        return Saved(catalog(doc,after),change_count(edit.before,after),resource)
    # With the same set order, leave existing native rows and references alone.
    # Matching split resources still supply the source rows for the paired save.
    reuse_sets = (scratch is None and bool(groups)
                  and tuple(s.uid for s in edit.before.sets) == tuple(s.uid for s in after.sets))
    if scratch is None:
        scratch=doc.api.TagFile.read_from_bytes(doc.tag.write_to_bytes())
    original=block(scratch.root(),'decorators')
    source_group=original[0] if original else None
    source_sets=block(source_group,'sets') if source_group else ()
    source_palette=block(source_group,'palette') if source_group else ()
    old={s.uid:i for i,s in enumerate(edit.before.sets)}
    # Exact duplicated sets can be copied in native code, including all source
    # metadata. Avoid millions of scalar writes for an unchanged large cloud.
    duplicates={(s.path,s.rows,s.ids):i for i,s in enumerate(edit.before.sets)}
    templates={}
    for i,s in enumerate(edit.before.sets):
        for j,mask in enumerate(s.rows[15::80]):
            unknown=mask&~3
            if unknown and unknown not in templates:templates[unknown]=block(source_sets[i],'placements')[j].field('flags')
    if not groups:groups.add()
    group=groups[0];target=block(group,'sets')
    if not reuse_sets:target.clear()
    for i,s in enumerate(after.sets):
        source_index=old.get(s.uid)
        if source_index is None:source_index=duplicates.get((s.path,s.rows,s.ids))
        source=source_sets[source_index] if source_index is not None else None
        old_model=edit.before.sets[source_index] if source_index is not None else None
        if reuse_sets:
            if s == old_model:continue
            row=target[i]
        else:
            row=target[target.add()]
            if source is not None:_copy_struct(source,row,exclude=('placements',))
        if old_model is None or old_model.path!=s.path:
            row.field('decorator set').set((doc.api.parse_group_tag('dctr'),str(PureWindowsPath(tag_path(s.path)).with_suffix(''))))
        points=block(row,'placements')
        if not reuse_sets or old_model.ids!=s.ids:
            original_points=block(source,'placements') if source is not None else ()
            reconcile_points(points,original_points,old_model,s)
        for index in changed_points(old_model,s):
            _write_point(points[int(index)],s.rows[index*80:(index+1)*80],templates)
    palettes=block(group,'palette');palettes.clear();old_palette={p.uid:i for i,p in enumerate(edit.before.palette)}
    for p in after.palette:
        row=palettes[palettes.add()]
        if p.uid in old_palette:_copy_struct(source_palette[old_palette[p.uid]],row)
        row.field('name').set(p.name)
        for i,(key,weight) in enumerate(zip(p.sets,p.weights)):
            row.field('decorator set '+str(i)).set(ordinal(after.sets,key))
            row.field('decorator weight '+str(i)).set(weight)
    params=bytearray(after.group)
    struct.pack_into('<2i',params,36,ordinal(after.palette,after.current_palette),ordinal(after.sets,after.current_set))
    struct.pack_into('<I',params,72,sum(len(s.rows)//80 for s in after.sets))
    _patch_scalars(group,bytes(group.raw)[:128],bytes(params))
    doc.tag_has_changes=True
    return Saved(catalog(doc,after),change_count(edit.before,after),resource)
