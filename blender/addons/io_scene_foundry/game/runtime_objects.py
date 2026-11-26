"""Read-only runtime objects. Full salted handles belong to one connection/map."""
from dataclasses import dataclass,replace
import struct
from pathlib import Path
import time

from . import runtime_object_native as native
from .dropped_object_sync import Pose
from . import runtime_ai


@dataclass(frozen=True)
class Object:
    handle: int
    tag: int
    parent: int
    kind: str
    definition: str
    pose: Pose
    identifier: bytes
    ai: runtime_ai.Membership | None = None


@dataclass(frozen=True)
class Snapshot:
    binding: tuple
    objects: tuple
    truncated: bool = False
    ai_supported: bool = False
    ai_catalog: object = None
    ai_detail: str = ''


def supported(session):
    return getattr(getattr(session, 'process', None), 'runtime_snapshot_version', 0) in (1, 2)


def binding(session):
    if session.info().state!='connected':raise ConnectionError('Wait for TagTest to connect')
    if not supported(session):
        raise ValueError('Relaunch TagTest through Foundry to enable runtime tracking')
    return session.info().connections,session.process.model_context()


def ai_catalog(session,expected):
    cache=getattr(session,'_runtime_ai_catalog',None)
    if cache is not None and cache[0]==expected:
        if cache[1] is not None or time.monotonic()<cache[3]:return cache[1:3]
    try:
        from ..tags.scenario_ai import read
        tags=Path(session.project_path)/'tags'
        source=str(expected[1][0]).replace('\\','/')
        if not source.endswith('.scenario'):source+='.scenario'
        catalog=read(tags,source,session.protocol.game)
        value=(catalog,'')
    except Exception as exc:value=(None,f'AI groups unavailable: {exc}')
    session._runtime_ai_catalog=(expected,*value,time.monotonic()+5)
    return value


def snapshot(session):
    expected=binding(session)
    def run(client,deadline):
        process=session.process
        if binding(session)!=expected:raise ConnectionError('The runtime connection changed')
        names={}
        if session.protocol.game=='halo1':
            from . import halo1_objects
            halo1_objects.exchange(session,client,deadline,expected,10)
            tags=halo1_objects._read(process,process.h1_objects,expected,deadline)
            current=halo1_objects.snapshot(session)
            if current is not None and any(obj.identity==current.selected for obj in tags.objects):
                tags=replace(tags,selected=current.selected)
            session.h1_object_snapshot=tags
            names={t.datum:t.path for t in tags.tags}
        elif session.protocol.game=='reach':
            from ..mantini import mantini_spatial_native as spatial
            spatial._request(session,client,deadline,24,(0,0,0),(1,0,0))
        else:
            from . import dropped_object_pose,reach_model
            target=reach_model.DroppedObject('',(0xffffffff,0xffffffff),expected[1],expected[0])
            dropped_object_pose._exchange(session,client,deadline,target,5)
        count,overflow,_,magic=struct.unpack('<4I',process.read(process.runtime_snapshot_box,16))
        if magic!=native.MAGIC or count>native.MAX_OBJECTS or overflow>1:
            raise RuntimeError('Invalid runtime object snapshot')
        rows=process.read(process.runtime_snapshot_box+0x100,count*native.STRIDE)
        ai_supported=getattr(process,'runtime_snapshot_version',0)>=2
        affiliations={}
        catalog=None;ai_detail=''
        if ai_supported:
            pool=struct.unpack('<Q',process.read(process.runtime_snapshot_box+0x10,8))[0]
            inputs=process.read(process.runtime_snapshot_box+runtime_ai.INPUTS,count*runtime_ai.INPUT_STRIDE)
            affiliations=runtime_ai.read(process,expected,rows,inputs,pool)
            if affiliations:catalog,ai_detail=ai_catalog(session,expected)
        cache=getattr(session,'_runtime_tag_names',None)
        if cache is None or cache[0]!=expected:
            cache=(expected,{})
            session._runtime_tag_names=cache
        result=[];seen=set()
        for offset in range(0,len(rows),native.STRIDE):
            handle,tag,parent,kind=struct.unpack_from('<4I',rows,offset)
            if handle==0xffffffff or handle in seen or kind>1:raise RuntimeError('Invalid runtime object identity')
            seen.add(handle)
            definition=names.get(tag) or cache[1].get((tag,kind))
            if not definition:
                if session.protocol.game=='halo1':continue
                definition=process.dropped_tag_name(tag)+('.biped' if kind==0 else '.vehicle')
                cache[1][tag,kind]=definition
            values=struct.unpack_from('<10f',rows,offset+16)
            scale=1. if values[9]==0 and session.protocol.game=='halo1' else values[9]
            pose=Pose(values[:3],values[3:6],values[6:9],scale)
            try:pose.validate()
            except ValueError:continue
            result.append(Object(handle,tag,parent,'CHARACTER' if kind==0 else 'VEHICLE',definition,
                                 pose,rows[offset+56:offset+64],affiliations.get(handle)))
        if binding(session)!=expected:raise ConnectionError('The runtime map or connection changed')
        return Snapshot(expected,tuple(result),bool(overflow),ai_supported,catalog,ai_detail)
    return session._submit_operation(run,timeout=10)
