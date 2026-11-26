"""Reference-safe Reach mission markers and comments, independent of Blender."""
from dataclasses import dataclass, replace, asdict
from hashlib import sha256
import json
import struct

from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_ai import block, value
from .scenario_resources import _fingerprint
from .scenario_navigation import f32, vector, set_position
from .scenario_script_points import valid_name
from .scenario_markers import block_definition, enum_options
from . import scenario_script_point_sources as sources
from .scenario_mission_signatures import POSITIONS

BLOCKS = {'FLAG':'cutscene flags', 'CAMERA':'cutscene camera points', 'COMMENT':'comments'}
TYPES = {'FLAG':14, 'CAMERA':15}
HS_TYPES = {'FLAG':'cutscene_flag', 'CAMERA':'cutscene_camera_point'}


@dataclass(frozen=True)
class Row:
    uid: str
    kind: str
    name: str
    position: tuple
    rotation: tuple
    folder: int = -1
    camera_type: int = 0
    flags: int = 0
    comment: str = ''
    comment_type: int = 0


@dataclass(frozen=True)
class Catalog:
    revision: str
    rows: tuple


@dataclass(frozen=True)
class Edit:
    revision: str
    before: tuple
    after: tuple


@dataclass(frozen=True)
class Saved:
    catalog: Catalog
    count: int
    source_files: tuple = ()


def encode(rows): return json.dumps([asdict(r) for r in rows])


def decode(data):
    return tuple(Row(**dict(r,position=tuple(r['position']),rotation=tuple(r['rotation']))) for r in json.loads(data))


def of_kind(rows, kind): return tuple(r for r in rows if r.kind == kind)


def values(rows): return tuple(replace(r,uid='') for r in rows)


def catalog(document, identities=None):
    root=document.tag.root()
    revision=sha256(b''.join(_fingerprint(root.field(n)) for n in BLOCKS.values())).hexdigest()
    result=[]
    for kind,name in BLOCKS.items():
        ids=of_kind(identities or (),kind)
        for i,row in enumerate(block(root,name)):
            pos=tuple(value(row,'position').to_array())
            if kind=='COMMENT':
                result.append(Row(ids[i].uid if i<len(ids) else f'{kind}:{i}',kind,value(row,'name'),pos,(0.,0.,0.),
                                  comment=value(row,'comment'),comment_type=row.field('type').options().current))
                continue
            rot=value(row,'facing' if kind=='FLAG' else 'orientation')
            rotation=(rot.yaw,rot.pitch,0. if kind=='FLAG' else rot.roll)
            options = (value(row,'editor folder'),0,0) if kind=='FLAG' else (-1,row.field('type').options().current,struct.unpack_from('<H',row.raw)[0])
            result.append(Row(ids[i].uid if i<len(ids) else f'{kind}:{i}',kind,value(row,'name'),pos,rotation,*options))
    return Catalog(revision,tuple(result))


def read(path,root):
    with read_only_tags(),ScenarioDocument(path,tags_root=root,game='reach',must_exist=True) as doc:return catalog(doc)


def validate(edit,before):
    if edit.revision!=before.revision or values(edit.before)!=values(before.rows):
        raise ValueError('Mission markers changed on disk. Reload them before saving.')
    if len({r.uid for r in edit.after})!=len(edit.after) or any(not r.uid or r.kind not in BLOCKS for r in edit.after):
        raise ValueError('Mission marker identities must be unique.')
    old={r.uid:r for r in edit.before}
    for kind,name in BLOCKS.items():
        rows=of_kind(edit.after,kind)
        if len(rows)>block_definition('reach',name)['max_count']:raise ValueError(f'Too many {name}.')
        if kind!='COMMENT' and len({r.name.casefold() for r in rows})!=len(rows):raise ValueError(f'{name.title()} names must be unique.')
        for r in rows:
            previous=old.get(r.uid)
            if previous and previous.kind!=r.kind:raise ValueError('A mission marker cannot change type.')
            if kind=='COMMENT':
                if not isinstance(r.name,str) or '\0' in r.name or len(r.name.encode('utf8'))>31:
                    raise ValueError('Comment names must fit in 31 UTF-8 bytes without null characters.')
                if not isinstance(r.comment,str) or '\0' in r.comment or len(r.comment.encode('utf8'))>255:
                    raise ValueError('Comment text must fit in 255 UTF-8 bytes without null characters.')
                if not 0<=r.comment_type<len(enum_options('reach','comments','type')):
                    raise ValueError('Invalid comment type.')
                if any(r.rotation):raise ValueError('Scenario comments store position only.')
            elif previous is None or previous.name!=r.name:valid_name(r.name)
            vector(r.position)
            if len(r.rotation)!=3:raise ValueError('Use a finite yaw, pitch and roll.')
            for angle in r.rotation:f32(angle)
            if kind=='FLAG' and abs(r.rotation[2])>1e-5:raise ValueError('Cutscene flags support facing and elevation, without roll.')
            if not -1<=r.folder<=32767:raise ValueError('Invalid editor folder.')
            if kind=='CAMERA':
                if not 0<=r.camera_type<len(enum_options('reach',name,'type')):raise ValueError('Invalid camera point type.')
                if not 0<=r.flags<=65535:raise ValueError('Invalid camera flags.')
                if (r.flags ^ (previous.flags if previous else 0)) & ~1:raise ValueError('Unknown camera flags must be preserved.')


def mappings(before,after):
    result={}
    for kind in TYPES:
        desired={r.uid:i for i,r in enumerate(of_kind(after,kind))}
        result[kind]={i:desired.get(r.uid) for i,r in enumerate(of_kind(before,kind))}
    return result


def remap(data,mapping,label):
    # These HS types store signed short block indices in a 32-bit datum field.
    index=data & 0xffff
    if index==0xffff:return data
    target=mapping.get(index,index)
    if target is None:raise ValueError(f'A script references {label}. Update and compile its scripts separately before deleting it.')
    return (data & 0xffff0000) | target


def script_index_updates(document, maps, names, *, types=TYPES, hs_types=HS_TYPES):
    root=document.tag.root()
    updates=[]
    for kind,kind_map in maps.items():
        changed_indices=any(k!=v for k,v in kind_map.items())
        if not changed_indices:continue
        renumber=any(v is not None and k!=v for k,v in kind_map.items())
        if any(value(r,'type')==hs_types[kind] for r in block(root,'globals')):
            raise ValueError(f'{hs_types[kind]} globals can retain indices. Update and compile their scripts before deleting entries.')
        labels=names[kind]
        indirect=False
        for row in block(root,'hs syntax datums'):
            if value(row,'type')!=types[kind] or not value(row,'flags') & 1:continue
            if value(row,'flags') & (4|16):
                indirect=True
                continue
            data=value(row,'data')&0xffffffff;index=data&0xffff
            target=remap(data,kind_map,labels[index] if index<len(labels) else hs_types[kind])
            if target!=data:
                updates.append((row.field('data'),target if target<0x80000000 else target-0x100000000))
        # Removing an unreferenced tail entry does not change an existing
        # parameter value. Compacting surviving indices can invalidate one.
        if renumber and indirect:raise ValueError(f'{hs_types[kind]} variables can retain indices. Update and compile their scripts separately.')
    return updates


def stage(document,edit):
    if edit is None:return None
    before=catalog(document,edit.before);validate(edit,before)
    if edit.before==edit.after:return Saved(before,0)
    maps=mappings(edit.before,edit.after)
    updates=script_index_updates(document,maps,{kind:tuple(r.name for r in of_kind(edit.before,kind)) for kind in TYPES})
    files=()
    for kind,name in BLOCKS.items():
        old=of_kind(edit.before,kind);desired=of_kind(edit.after,kind);by_id={r.uid:r for r in desired}
        renames={r.name.casefold():by_id[r.uid].name if r.uid in by_id else None for r in old if r.uid not in by_id or by_id[r.uid].name!=r.name}
        updated=(sources.stage_renames(document,renames,reference_type=HS_TYPES[kind],positions=POSITIONS[HS_TYPES[kind]])
                 if kind in HS_TYPES else ())
        if updated:files=updated
        rows=block(document.tag.root(),name)
        snapshots={r.uid:rows.snapshot(i) for i,r in enumerate(old)}
        rows.clear()
        for r in desired:
            row=rows[rows.paste(len(rows),snapshots[r.uid]) if r.uid in snapshots else rows.add()]
            row.field('name').set(r.name)
            set_position(row,'position',r.position)
            if kind=='COMMENT':
                row.field('type').set(r.comment_type)
                row.field('comment').set(r.comment)
                continue
            field=row.field('facing' if kind=='FLAG' else 'orientation')
            field.set(type(field.value)(*(r.rotation[:2] if kind=='FLAG' else r.rotation)))
            if kind=='FLAG':row.field('editor folder').set(r.folder)
            else:
                row.field('type').set(r.camera_type)
                row.field('flags').set_flag('edit as relative',bool(r.flags&1))
    for field,target in updates:
        field.set(target)
    old_by_id={r.uid:r for r in edit.before}
    count=sum(old_by_id.get(r.uid)!=r for r in edit.after)+len(old_by_id.keys()-{r.uid for r in edit.after})
    return Saved(catalog(document,edit.after),count,files)
