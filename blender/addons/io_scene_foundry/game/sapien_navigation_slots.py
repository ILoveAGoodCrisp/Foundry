"""Keep live zone/area indices stable; point ranges remain contiguous per area."""
from copy import deepcopy
import struct
from .sapien_objective_tree import PendingEdit


def arrange(owner,nodes,ids):
    physical=deepcopy(owner.live_ids);result=deepcopy(owner.nodes)
    for z in physical:z['active']=False;z['active_areas']=[];z['points']=[]
    for node,entry in zip(nodes,ids):
        zi=next((i for i,z in enumerate(physical) if z['key']==entry['key']),-1)
        if zi<0:
            zi=len(physical);physical.append(dict(key=entry['key'],areas=[],points=[]));result.append(None)
        target=physical[zi];target['active']=True;target['active_areas']=entry['areas'][:]
        old=result[zi];areas=deepcopy(old.children[('areas',)]) if old else []
        for key,area in zip(entry['areas'],node.children[('areas',)]):
            if key not in target['areas']:target['areas'].append(key);areas.append(area)
            else:areas[target['areas'].index(key)]=area
        for key,area in zip(target['areas'],areas):
            if key not in target['active_areas']:
                area.raw[:32]=bytes(32);area.children[('points',)]=[]
        rows=[]
        previous=owner.live_ids[zi]['points'] if zi<len(owner.live_ids) else []
        order={key:i for i,key in enumerate(previous)}
        for i,(key,point) in enumerate(zip(entry['points'],node.children[('firing positions',)])):
            ai=struct.unpack_from('<h',point.raw,20)[0]
            physical_area=target['areas'].index(entry['areas'][ai]) if 0<=ai<len(entry['areas']) else -1
            struct.pack_into('<h',point.raw,20,physical_area)
            rows.append((physical_area,order.get(key,len(order)+i),key,point))
        rows.sort(key=lambda r:r[:2]);target['points']=[r[2] for r in rows]
        node.children[('areas',)]=areas;node.children[('firing positions',)]=[r[3] for r in rows]
        result[zi]=node
    if len(physical)>128 or any(len(z['areas'])>128 for z in physical):
        raise PendingEdit('Live zone/area slots are full; save and reload Live View')
    for z,node in zip(physical,result):
        if not z.get('active',False):
            node.raw[:32]=bytes(32);node.children[('firing positions',)]=[]
            for area in node.children[('areas',)]:area.raw[:32]=bytes(32);area.children[('points',)]=[]
        owner.metrics(node)
    return result,physical
