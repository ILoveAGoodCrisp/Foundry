"""Rebuild scenario cluster records using the verified Sapien centroid mapping.

Reach's 499200 postprocess selects the nearest old centroid independently for
each compiled cluster, retaining the first row on ties. Invalid/empty bounds
inherit BSP acoustics and have no atmosphere/camera/weather override.
"""
from copy import deepcopy
from math import isfinite
import struct

from .backend import TagDocument, read_only_tags
from . import scenario_clusters as tags

MAX_FLOAT = struct.unpack('<f', bytes.fromhex('ffff7f7f'))[0]


def f32(value):
    try: return struct.unpack('<f',struct.pack('<f',value))[0]
    except OverflowError: return float('inf')


def valid(point):
    return len(point)==3 and all(isfinite(v) and abs(v)<1e30 for v in point)


def mapping(before, after):
    result=[]
    for center in after:
        best, distance = -1, MAX_FLOAT
        if valid(center):
            for i, old in enumerate(before):
                if not valid(old): continue
                x,y,z=(f32(a-b) for a,b in zip(old,center))
                d=f32(f32(f32(x*x)+f32(y*y))+f32(z*z))
                if d<distance:best,distance=i,d
        result.append(best)
    return result


def bsp_read_path(root, bsp):
    from .scenario_structure_inspection import dependency_path
    path = dependency_path(root, bsp)
    if path.suffix.lower() != '.scenario_structure_bsp':
        raise ValueError('Choose a project-relative structure BSP tag')
    return path


def compiled(root, bsp, stamp=''):
    path = bsp_read_path(root, bsp)
    actual=tags.fingerprint(path)
    if stamp and actual!=stamp:raise ValueError('The compiled BSP changed; reload Cluster Data')
    # Compiled structure can be shared through a read-only project junction.
    with read_only_tags(),TagDocument(path,tags_root=path.parent,game='reach',must_exist=True) as doc:
        result=geometry(doc)
    if bsp_read_path(root, bsp) != path or tags.fingerprint(path)!=actual:
        raise ValueError('The compiled BSP changed while reconciling clusters')
    return dict(result,stamp=actual)


def geometry(document):
    root = document.tag.root()
    centers = []
    for row in tags.block(root, 'clusters'):
        axes = [tags.read_value(row, 'bounds ' + axis) for axis in 'xyz']
        good = all(isfinite(a.lower) and isfinite(a.upper) and -1e30 < a.lower <= a.upper < 1e30 for a in axes)
        centers.append([f32(f32(a.lower + a.upper) * .5) for a in axes] if good else [MAX_FLOAT] * 3)
    return dict(checksum=tags.read_value(root, 'import info checksum'), centroids=centers)


class AmbiguousAssignments(ValueError):
    pass


def mapped_fields(fields, count, indices):
    result = {}
    for field, values in fields.items():
        if len(values) == count:
            result[field] = [values[i] if i >= 0 else -1 for i in indices]
        elif values and len(set(values)) == 1:
            # Shipped records can contain older centroid counts. A uniform
            # assignment has the same result for every valid source cluster.
            result[field] = [values[0] if i >= 0 else -1 for i in indices]
        else:
            raise AmbiguousAssignments('The old cluster assignment blocks disagree and contain different settings.')
    return result


def reconcile(record, geometry):
    indices = mapping(record['centroids'], geometry['centroids'])
    result = deepcopy(record)
    result.update(geometry, reconciled=True)
    result['fields'] = mapped_fields(record['fields'], len(record['centroids']), indices)
    return result, indices


def verify(root, bsp, record):
    geometry=compiled(root,bsp,record['stamp'])
    if (record['checksum']!=geometry['checksum'] or record['centroids']!=geometry['centroids']):
        raise ValueError('Reconciled cluster metadata differs from the compiled BSP; reconcile it again')
    return geometry
