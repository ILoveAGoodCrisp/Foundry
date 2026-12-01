"""Reach local atmosphere/weather outlines and conservative culling bounds."""
from copy import deepcopy
from math import isclose, isfinite
import struct

from . import scenario_clusters as clusters, scenario_sectors as sectors

BLOCKS = {'atmosphere dumplings': ('Atmosphere', 'atmosphere', 'atmosphere'),
          'weather dumplings': ('Weather', 'weather', 'weather palette')}
RINGS = ('inner points', 'outer points')
SCALARS = ('height', 'sink', 'inner value', 'outer value')


def snapshot(document):
    result = {}
    for block in BLOCKS:
        entries = []
        for i, row in enumerate(clusters.block(document.tag.root(), block)):
            shape = row.field('dumpling').as_struct()
            item = dict(key=f'{block}:{i}', native=i)
            item.update({name: shape.field(name).value for name in SCALARS})
            for name in RINGS:
                item[name] = [dict(position=list(r.field('position').value.to_array()),
                                   normal=[getattr(r.field('normal').value,a) for a in ('yaw','pitch')]) for r in clusters.block(shape,name)]
            item['center'] = list(shape.field('center point').value.to_array())
            item['radius_squared'] = shape.field('trivial cull radius squared').value
            entries.append(item)
        result[block] = entries
    return result


def ring(points, label):
    values = tuple(tuple(p['position']) for p in points)
    shape = sectors.TriggerSector(-1,label,(0,0,0),(1,0,0),(0,0,1),values,1,0)
    sectors.validate(shape)
    sign = 1 if sectors.signed_area(values) > 0 else -1
    if any(sign*sectors.cross(a,b,c) < -1e-6 for a,b,c in zip(values,values[1:]+values[:1],values[2:]+values[:2])):
        raise ValueError(f'{label}: use a convex boundary')
    return values,sign


def validate_shape(row):
    for name in SCALARS:
        value = row[name]
        if not isinstance(value,(int,float)) or not isfinite(value) or not 0 <= value <= (1 if 'value' in name else 1e12):
            raise ValueError(f'Invalid environment volume {name}')
    inner,_ = ring(row['inner points'],'Inner boundary')
    outer,sign = ring(row['outer points'],'Outer boundary')
    if row['height'] + row['sink'] + max(p[2] for p in (*inner,*outer)) - min(p[2] for p in (*inner,*outer)) <= 1e-6:
        raise ValueError('An environment volume needs a positive total height')
    if any(sign*sectors.cross(a,b,p) < -1e-5 for a,b in zip(outer,outer[1:]+outer[:1]) for p in inner):
        raise ValueError('Keep the inner boundary inside the outer boundary')
    values = (*row['center'],row['radius_squared'],*(v for name in RINGS for p in row[name] for v in (*p['position'],*p['normal'])))
    try: rounded=struct.unpack(f'<{len(values)}f',struct.pack(f'<{len(values)}f',*values))
    except (OverflowError,struct.error) as exc:raise ValueError('Environment volume coordinates exceed the engine range') from exc
    if not all(map(isfinite,rounded)) or row['radius_squared'] < 0:
        raise ValueError('Environment volume coordinates and bounds must be finite')


def validate(model):
    volumes = model.get('volumes')
    if volumes is None:return
    if volumes.keys()!=BLOCKS.keys():raise ValueError('Invalid environment volume categories')
    keys=set()
    for block,rows in volumes.items():
        if len(rows)>100:raise ValueError('The environment volume block is full (100 volumes)')
        if len(rows)!=len(model['references'][block]):raise ValueError('Environment volume assignments differ from their outlines')
        for row in rows:
            if not row['key'] or row['key'] in keys:raise ValueError('Duplicate environment volume identity; use Duplicate Volume')
            keys.add(row['key']);validate_shape(row)


def rebuild_bounds(row):
    points=[p['position'] for name in RINGS for p in row[name]]
    lo=[min(p[i] for p in points) for i in range(3)]
    hi=[max(p[i] for p in points) for i in range(3)]
    lo[2]-=row['sink'];hi[2]+=row['height']
    row['center']=[(a+b)*.5 for a,b in zip(lo,hi)]
    # Round outwards; a loose sphere is safe, an undersized sphere can pop.
    row['radius_squared']=sum(((b-a)*.5)**2 for a,b in zip(lo,hi))*1.00001+1e-6
    validate_shape(row)
    return row


def same_geometry(a,b):
    if any(len(a[n])!=len(b[n]) for n in RINGS):return False
    av=[a[n] for n in SCALARS]+[v for n in RINGS for p in a[n] for v in p['position']]
    bv=[b[n] for n in SCALARS]+[v for n in RINGS for p in b[n] for v in p['position']]
    return all(isclose(x,y,rel_tol=5e-7,abs_tol=1e-5) for x,y in zip(av,bv))


def authored(rows):
    return [{k:v for k,v in row.items() if k not in {'key','native'}} for row in rows]


def stage(document,before,after):
    """Rebuild only changed blocks, preserving normals and padding on saved rows."""
    from .scenario_resources import _copy_struct
    count=0
    old=document.api.TagFile.read_from_bytes(document.tag.write_to_bytes())
    for block,rows in after['volumes'].items():
        if authored(rows)==authored(before['volumes'][block]):
            if after['references'][block]!=before['references'][block]:
                target=clusters.block(document.tag.root(),block);field=BLOCKS[block][1]
                for i,ref in enumerate(after['references'][block]):target[i].field(field).set(ref[field])
                count+=1
            continue
        source=clusters.block(old.root(),block)
        target=clusters.block(document.tag.root(),block);target.clear()
        for i,item in enumerate(rows):
            at=target.add();index=item.get('native',-1)
            if 0<=index<len(source):_copy_struct(source[index],target[at])
            shape=target[at].field('dumpling').as_struct()
            for name in SCALARS:shape.field(name).set(item[name])
            for name in RINGS:
                points=clusters.block(shape,name);points.clear()
                for p in item[name]:
                    row=points[points.add()]
                    for field in ('position','normal'):
                        f=row.field(field);f.set(type(f.value)(*p[field]))
            f=shape.field('center point');f.set(type(f.value)(*item['center']))
            shape.field('trivial cull radius squared').set(item['radius_squared'])
            field=BLOCKS[block][1];target[at].field(field).set(after['references'][block][i][field])
        count+=1
    return count
