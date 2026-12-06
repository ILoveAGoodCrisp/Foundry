"""Vectorized decorator placement coordinates, separate from generated caches.

Reach rotates a render-model instance's offset, adds it to the authored point,
then applies the scenario decorator frame. The offset is not multiplied by the
placement scale. Editing that displayed position needs the inverse operations.
"""
from dataclasses import dataclass
from pathlib import Path,PureWindowsPath
import importlib
import struct

import numpy as np

from .scenario_ai import block,value
from .scenario_decorator_edits import tag_path

WIRE=np.dtype([('position','<f4',3),('info','u1',4),('rotation','<f4',4),
               ('scale','<f4'),('tint','<f4',3),('origin','<f4',3),
               ('normal','<f4',3),('cache','<i2',4)])


@dataclass(frozen=True)
class BrushSettings:
    flags:int=8
    scale:tuple=(1.,1.)
    tilt:tuple=(0.,0.)
    wind:tuple=(0.,0.)
    colors:tuple=((1.,1.,1.),)*3
    ground:tuple=(0.,0.)
    hover:tuple=(0.,0.)
    distance:float=0.
    weight:float=1.

    @classmethod
    def read(cls,raw):
        if len(raw)<100:return cls()
        floats=struct.unpack_from('<22f',raw,12)
        return cls(struct.unpack_from('<I',raw,8)[0],floats[:2],floats[2:4],floats[4:6],
                   (floats[6:9],floats[9:12],floats[12:15]),floats[15:17],floats[17:19],floats[19],floats[20])


@dataclass(frozen=True)
class Type:
    name:str
    offset:tuple=(0.,0.,0.)
    scale:float=1.
    basis:tuple=(1.,0.,0.,0.,1.,0.,0.,0.,1.)
    valid:bool=True
    brush:BrushSettings=BrushSettings()


def asset_signature(root,path):
    """Pose metadata on disk must match the resident engine dependency."""
    root=Path(root);asset=root/tag_path(path)
    def stamp(file):
        try:info=file.stat();return str(file),info.st_size,info.st_mtime_ns
        except OSError:return str(file),None,None
    api=importlib.import_module('blam_tags');files=[stamp(asset)]
    try:
        tag=api.TagFile.read(asset);source=tag.root();reference=source.field('render model') or source.field('Base')
        raw=reference.value if reference else None
        if raw:
            name=PureWindowsPath(raw[1])
            if name.is_absolute() or name.drive or name.root or '..' in name.parts:raise ValueError('Invalid decorator render-model path.')
            files.append(stamp(root/(name.as_posix()+'.render_model')))
    except (OSError,RuntimeError,ValueError):pass  # Preserve already-resident shipped tags.
    return tuple(files)


def read_types(root,path,*,dependencies=None):
    """Read dependencies through project junctions without opening them to save."""
    api=importlib.import_module('blam_tags');root=Path(root)
    tag=api.TagFile.read(root/tag_path(path));source=tag.root()
    reference=source.field('render model') or source.field('Base')
    raw=reference.value if reference else None
    instances={}
    if raw:
        model=PureWindowsPath(raw[1])
        if model.is_absolute() or model.drive or model.root or '..' in model.parts:
            raise ValueError('The decorator render model must use a project-relative reference.')
        model_path=root/(model.as_posix()+'.render_model')
        if dependencies is not None:dependencies.append(model_path)
        model=api.TagFile.read(model_path)
        for row in block(model.root(),'instance placements'):
            # The decorator index addresses its own name table, not the
            # render model's placement order. Sapien resolves the name too.
            name=str(value(row,'name'))
            instances.setdefault(name,[]).append(bytes(row.raw))
    names=block(source,'render model instance names');result=[]
    for i,row in enumerate(block(source,'decorator types')):
        settings=BrushSettings.read(bytes(row.raw))
        index=int(value(row,'mesh'));name=str(value(names[index],'name')) if 0<=index<len(names) else str(i)
        matches=instances.get(name,()) if 0<=index<len(names) else ()
        if len(matches)==1:
            data=matches[0];scale=struct.unpack_from('<f',data,8)[0]
            basis=struct.unpack_from('<9f',data,12);offset=struct.unpack_from('<3f',data,48)
            valid=bool(np.isfinite((*offset,scale,*basis)).all() and scale>0)
            result.append(Type(name or str(i),offset,scale,basis,valid,settings))
        else:result.append(Type(name or str(i),valid=False,brush=settings))
    return tuple(result)


def normalized(rows, *, copy=True):
    """Return authored fields, optionally sharing storage for uncached rows."""
    data=np.frombuffer(rows,dtype=WIRE)
    cached=(data['info'][:,3]&2)!=0
    if not cached.any():
        return data.copy() if copy else data
    data=data.copy()
    data['position'][cached]=data['origin'][cached]
    data['scale'][cached]=data['normal'][cached,0]
    data['info'][:,3]&=253
    return data


def frame(group):
    values=np.frombuffer(group,dtype='<f4',count=12,offset=80).astype(np.float64)
    return values[:3],values[3:].reshape(3,3).T


def rotate(quaternions,vectors):
    q=np.asarray(quaternions,dtype=np.float64);v=np.asarray(vectors,dtype=np.float64)
    cross=2*np.cross(q[...,:3],v)
    return v+q[...,3,None]*cross+np.cross(q[...,:3],cross)


def offsets(types,kinds):
    # Preserve invalid shipped rows at their authored anchor. New/changed rows
    # are rejected by authoring validation rather than silently reassigned.
    table=np.zeros((256,3),dtype=np.float64)
    for i,t in enumerate(types[:256]):
        if t.valid:table[i]=t.offset
    return table[np.asarray(kinds,dtype=np.uint8)]


def positions(data,group,types):
    origin,basis=frame(group)
    local=data['position'].astype(np.float64)+rotate(data['rotation'],offsets(types,data['info'][:,0]))
    return origin+local@basis.T


def display_positions(data,group,types):
    world=positions(data,group,types);invalid=~np.isfinite(world).all(axis=1)
    if invalid.any():
        origin,basis=frame(group)
        fallback=origin+data['position'][invalid].astype(np.float64)@basis.T
        fallback[~np.isfinite(fallback).all(axis=1)]=0.
        world[invalid]=fallback
    return world


def authored_positions(world,rotations,kinds,group,types):
    origin,basis=frame(group)
    if not np.isfinite(basis).all() or abs(np.linalg.det(basis))<1e-10:
        raise ValueError('The decorator reference frame is singular. Restore an invertible frame before moving points.')
    return (np.asarray(world,dtype=np.float64)-origin)@np.linalg.inv(basis).T-rotate(rotations,offsets(types,kinds))


def cached_rows(before,after,physical,*,same_frame=True):
    """Retain engine-derived bindings for unchanged semantic points.

    Disk caches can predate the loaded zone set. Reusing them would discard the
    engine's BSP ownership even for a brush setting or one nearby point edit.
    """
    if not same_frame:
        data=normalized(after.rows);data['cache']=-1
        return data.tobytes()
    if before is None or before.path!=after.path or len(physical)!=len(before.rows):return after.rows
    if before.ids==after.ids and before.signature==after.signature and before.surface_signature==after.surface_signature:return physical
    # Brush additions and their inverse usually leave the entire retained
    # prefix byte-identical. Keep its engine bindings without sorting IDs or
    # normalizing the point buffers. Other edits still use the stable-ID path.
    if (len(after.ids) > len(before.ids)
            and after.ids.startswith(before.ids) and after.rows.startswith(before.rows)):
        return physical + after.rows[len(before.rows):]
    if (len(after.ids) < len(before.ids)
            and before.ids.startswith(after.ids) and before.rows.startswith(after.rows)):
        return physical[:len(after.rows)]
    previous=np.frombuffer(physical,dtype=WIRE)
    result=np.frombuffer(after.rows,dtype=WIRE).copy()
    old_ids=np.frombuffer(before.ids,dtype='<u4');new_ids=np.frombuffer(after.ids,dtype='<u4')
    order=np.argsort(old_ids);where=np.searchsorted(old_ids[order],new_ids)
    known=where<len(old_ids)
    if len(old_ids):known&=old_ids[order[np.minimum(where,len(old_ids)-1)]]==new_ids
    else:known[:]=False
    destinations=np.flatnonzero(known);sources=order[where[known]]
    old=normalized(before.rows)[sources];new=normalized(after.rows)[destinations]
    a=old.view(np.uint8).reshape(-1,80)[:,:48]
    b=new.view(np.uint8).reshape(-1,80)[:,:48]
    unchanged=(a==b).all(axis=1)
    result[destinations[unchanged]]=previous[sources[unchanged]]
    old_support=old.view(np.uint8).reshape(-1,80)[:,48:72]
    new_support=new.view(np.uint8).reshape(-1,80)[:,48:72]
    support=unchanged&(old_support!=new_support).any(axis=1)
    if support.any():
        edits=destinations[support]
        generated=(result['info'][edits,3]&2)!=0
        # Generated rows reserve the original point and normal.x for restoring
        # their pre-frame pose. Only the surviving normal components are free.
        result['origin'][edits[~generated]]=new['origin'][support][~generated]
        result['normal'][edits[~generated]]=new['normal'][support][~generated]
        result['normal'][edits[generated],1:]=new['normal'][support][generated,1:]
    # Colour, wind, ground tint and scale changes retain the original surface
    # ownership. A moved/rotated point or changed type is located again.
    bound=(a[:,:13]==b[:,:13]).all(axis=1)&(a[:,16:32]==b[:,16:32]).all(axis=1)
    changed=~unchanged
    result['cache'][destinations[changed]]=-1
    keep=destinations[changed&bound]
    result['cache'][keep,0]=previous['cache'][sources[changed&bound],0]
    return result.tobytes()


def changed_bsps(before,after,physical):
    """Find the known owners of stationary edits and order-preserving erases.

    An insertion, move, retype, reordering or uncertain owner requires the
    full rebuild. The native renderer groups surviving points in source order.
    """
    if (before.present!=after.present or before.group[80:128]!=after.group[80:128]
            or tuple((s.uid,s.path) for s in before.sets)!=tuple((s.uid,s.path) for s in after.sets)
            or len(physical)!=len(before.sets)):return None
    result=set()
    for old,new,loaded in zip(before.sets,after.sets,physical):
        if len(loaded)!=len(old.rows):return None
        if old.ids==new.ids and old.signature==new.signature:continue
        if old.ids != new.ids and len(new.ids) >= len(old.ids):
            return None
        owners=np.frombuffer(loaded,dtype=WIRE)['cache'][:,0]
        if (len(new.ids) < len(old.ids)
                and old.ids.startswith(new.ids) and old.rows.startswith(new.rows)):
            removed = owners[len(new.ids) // 4:]
            if np.any((removed < 0) | (removed >= len(after.bsps))):
                return None
            result.update(map(int,np.unique(removed)))
            continue
        a=normalized(old.rows).view(np.uint8).reshape(-1,80)[:,:48]
        b=normalized(new.rows).view(np.uint8).reshape(-1,80)[:,:48]
        touched=np.zeros(len(a),dtype=bool)
        if old.ids!=new.ids:
            previous=np.frombuffer(old.ids,dtype='<u4')
            remaining=np.frombuffer(new.ids,dtype='<u4')
            order=np.argsort(previous)
            indices=np.searchsorted(previous[order],remaining)
            if np.any(indices>=len(previous)):return None
            retained=order[indices]
            if np.any(previous[retained]!=remaining) or np.any(np.diff(retained)<=0):return None
            touched[:]=True
            touched[retained]=False
            a=a[retained]
        else:
            retained=slice(None)
        dirty=(a!=b).any(axis=1)
        if (np.any(a[dirty,:13]!=b[dirty,:13]) or np.any(a[dirty,15:32]!=b[dirty,15:32])):return None
        touched[retained]=dirty
        owners=owners[touched]
        if np.any((owners<0)|(owners>=len(after.bsps))):return None
        result.update(map(int,np.unique(owners)))
    return frozenset(result)
