"""Guarded engine collision queries, serialized with object-sync requests."""
import math
import struct

from . import dropped_object_pose as poses, reach_model


def require(session):
    if session.protocol.game=='halo1':
        from .halo1_objects import require as h1_require
        return h1_require(session)
    process=poses.require(session)
    if getattr(process,'_dropped_pose_version',0)<4 or not getattr(process,'_dropped_pose_collision',False):
        raise ValueError('Relaunch TagTest through the updated Foundry to enable engine collision snapping')
    return process


def cast(session,client,deadline,context,origin,vector,*,ignore=0xffffffff):
    if (len(origin)!=3 or len(vector)!=3 or any(not math.isfinite(v) or abs(v)>100000 for v in (*origin,*vector))
            or not 1e-12<sum(v*v for v in vector)<=10000**2
            or type(ignore) is not int or not 0<=ignore<=0xffffffff):
        raise ValueError('Invalid engine collision ray')
    process=require(session)
    connection=session.info().connections
    def check():
        if (session.info().state!='connected' or session.info().connections!=connection
                or process.model_context()!=context):
            raise ConnectionError('The map or connection changed during collision snapping')
    check()
    if session.protocol.game=='halo1':
        from . import halo1_objects as objects
        objects.exchange(session,client,deadline,(connection,context),8,identity=ignore,ray=(origin,vector))
        hit=struct.unpack('<I',process.read(process.h1_objects+72,4))[0]
        t=struct.unpack('<f',process.read(process.h1_objects+0x718,4))[0]
    else:
        target=reach_model.DroppedObject('',(0xffffffff,ignore),context,connection)
        result=poses._exchange(session,client,deadline,target,4,ray=(origin,vector))
        hit=struct.unpack_from('<I',result,0x7c)[0]
        t=struct.unpack_from('<f',result,0x50)[0]
    check()
    if hit not in (0,1):raise poses.PoseError('Invalid engine collision result')
    if not hit:return None
    if not math.isfinite(t) or not 0<=t<=1:raise poses.PoseError('Invalid engine collision distance')
    return tuple(float(o+v*t) for o,v in zip(origin,vector))
