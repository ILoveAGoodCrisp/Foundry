"""Reach acoustic geometry and generated transition sample bindings.

Sectors are vertical polygon prisms. Reach tests them in tag order, before
looking up a collision BSP leaf. Transition samples sit half a half-height
above the authored centre (Sapien 4426e0), not at the rectangle's centre.
"""
from functools import lru_cache
from math import isclose, isfinite
from pathlib import Path
import struct

from . import scenario_clusters as clusters, scenario_sectors as sectors

SECTORS = 'acoustic sectors'
TRANSITIONS = 'acoustic transitions'
BLOCKS = (SECTORS, TRANSITIONS)
PALETTE = 'acoustics palette'
VECTORS = ('center', 'forward', 'up')
SCALARS = ('half width', 'half height', 'sample point offset 0', 'sample point offset 1')
INVALID = [-1, -1, -1]


def preset_names(root):
    return tuple(row.field('name').value for row in clusters.block(root, PALETTE))


def preset_slots(source_names, target_names):
    # Reach matches the compact sound resource by string ID. An absent name
    # resolves to the unassigned slot in the scenario's loaded palette.
    return {-1: -1, **{index: target_names.index(name) if name in target_names else -1
                       for index, name in enumerate(source_names)}}


def snapshot(document):
    return snapshot_rows(document.tag.root())


def snapshot_rows(root):
    result = {b: [] for b in BLOCKS}
    for block in BLOCKS:
        for i, source in enumerate(clusters.block(root, block)):
            row = dict(key=f'{block}:{i}', native=i, folder=source.field('editor folder').value)
            if block == SECTORS:
                row['points'] = [list(p.field('position').value.to_array()) for p in clusters.block(source, 'points')]
                for name in ('top plane', 'bottom plane'):
                    p = source.field(name).value
                    row[name] = [p.i, p.j, p.k, p.d]
                for name in ('height', 'sink'): row[name] = source.field(name).value
            else:
                for name in VECTORS: row[name] = list(source.field(name).value.to_array())
                for name in SCALARS: row[name] = source.field(name).value
                for side in range(2):
                    loc = source.field(f'location {side}').as_struct()
                    ref = loc.field('cluster reference').as_struct()
                    row[f'location {side}'] = [loc.field('sector index').value,
                        ref.field('bsp index').value, (ref.field('cluster index').value & 255) if ref.field('cluster index').value != -1 else -1]
            result[block].append(row)
    return result


def finite(values):
    try: values = struct.unpack(f'<{len(values)}f', struct.pack(f'<{len(values)}f', *values))
    except (OverflowError, struct.error) as exc: raise ValueError('Acoustic geometry exceeds the engine range') from exc
    if not all(map(isfinite, values)): raise ValueError('Acoustic geometry must be finite')


def validate_shape(block, row):
    if block == SECTORS:
        shape = sectors.TriggerSector(-1, 'Acoustic sector', (0,0,0), (1,0,0), (0,0,1),
                                      tuple(map(tuple, row['points'])), row['height'], row['sink'])
        sectors.validate(shape)
        finite([v for p in row['points'] for v in p] + row['top plane'] + row['bottom plane'])
        if row['height'] < 0 or row['sink'] < 0: raise ValueError('Acoustic sector height and depth cannot be negative')
        if max(p[2] for p in row['points']) + row['height'] <= min(p[2] for p in row['points']) - row['sink']:
            raise ValueError('An acoustic sector needs a positive total height')
    else:
        finite([v for name in VECTORS for v in row[name]] + [row[n] for n in SCALARS])
        if any(row[n] <= 0 for n in SCALARS[:2]) or any(row[n] < 0 for n in SCALARS[2:]):
            raise ValueError('Transition dimensions must be positive; sample offsets cannot be negative')
        f, u = row['forward'], row['up']
        # Stock transitions retain a little direction-length drift from Sapien.
        tolerance = .01 if row.get('native',-1)>=0 else 1e-4
        if (any(abs(sum(v*v for v in axis)-1) > tolerance for axis in (f,u)) or
                abs(sum(a*b for a,b in zip(f,u))) > 1e-4):
            raise ValueError('Acoustic transition axes must be perpendicular unit vectors')


def validate(model):
    value = model.get('acoustics')
    if value is None: return
    if set(value) != set(BLOCKS): raise ValueError('Invalid acoustic geometry categories')
    keys = set()
    for block, rows in value.items():
        if len(rows) > 300: raise ValueError('The acoustic block is full (300 objects)')
        if len(rows) != len(model['references'][block]): raise ValueError('Acoustic geometry and assignments differ')
        for row in rows:
            if not row['key'] or row['key'] in keys: raise ValueError('Duplicate acoustic identity; use Duplicate Acoustic Object')
            keys.add(row['key']); validate_shape(block, row)
            if not -32768 <= row['folder'] <= 32767: raise ValueError('Invalid acoustic editor folder')
            if block == TRANSITIONS:
                for side in range(2):
                    sector, bsp, cluster = row[f'location {side}']
                    if not -1 <= sector < len(value[SECTORS]) or not -1 <= bsp < 32 or not -1 <= cluster < 255:
                        raise ValueError('Invalid acoustic sample location')
                    if (sector >= 0 and (bsp != -1 or cluster != -1)) or ((bsp == -1) != (cluster == -1)):
                        raise ValueError('An acoustic sample must bind to a sector or a BSP cluster')


def rebuild_planes(row):
    row['top plane'] = [0.,0.,1.,max(p[2] for p in row['points']) + row['height']]
    row['bottom plane'] = [0.,0.,1.,min(p[2] for p in row['points']) - row['sink']]
    validate_shape(SECTORS, row)
    return row


def same_geometry(block, a, b):
    if block == SECTORS:
        if len(a['points']) != len(b['points']): return False
        values = lambda r: [v for p in r['points'] for v in p] + [r['height'],r['sink']]
    else:
        def values(r):
            axes = [[v / sum(x*x for x in r[n])**.5 for v in r[n]] for n in ('forward','up')]
            return r['center'] + [v for axis in axes for v in axis] + [r[n] for n in SCALARS]
    return all(isclose(x,y,rel_tol=5e-7,abs_tol=1e-5) for x,y in zip(values(a),values(b)))


def sample_points(row):
    return [[c+f*sign*row[f'sample point offset {side}']+u*row['half height']*.5
             for c,f,u in zip(row['center'],row['forward'],row['up'])] for side,sign in ((0,1),(1,-1))]


def contains(row, point):
    for name, sign in (('top plane',1),('bottom plane',-1)):
        plane = row[name]
        if sign*(sum(a*b for a,b in zip(point,plane))-plane[3]) > 1e-6: return False
    x,y = point[:2]; inside = False; points = row['points']
    for a,b in zip(points,points[1:]+points[:1]):
        if abs(sectors.cross(a,b,point)) <= 1e-7 and min(a[0],b[0])-1e-7 <= x <= max(a[0],b[0])+1e-7 and min(a[1],b[1])-1e-7 <= y <= max(a[1],b[1])+1e-7:
            return True
        if (a[1]>y) != (b[1]>y) and x < a[0]+(y-a[1])*(b[0]-a[0])/(b[1]-a[1]): inside = not inside
    return inside


def point_cluster(tree, point):
    """Walk the original collision tree, retaining solid leaves as unbound."""
    if not tree or not tree['clusters']: raise ValueError('The BSP has no acoustic cluster lookup tree')
    index = 0; super_mode = bool(tree['supernodes']); visited = set()
    while True:
        index &= 0xffffffff
        if index == 0xffffffff: return -1
        if index & 0x80000000:
            leaf = index & 0x7fffffff
            if leaf >= len(tree['clusters']): raise ValueError('Invalid acoustic BSP leaf')
            return tree['clusters'][leaf]
        key = index, super_mode
        if key in visited: raise ValueError('Acoustic BSP tree contains a cycle')
        visited.add(key)
        if super_mode and not index & 0x40000000:
            if index >= len(tree['supernodes']): raise ValueError('Invalid acoustic BSP supernode')
            values, children, dimensions = tree['supernodes'][index]
            slot = 0
            while slot < 15:
                axis = dimensions >> (slot*2) & 3
                if axis > 2: raise ValueError('Invalid acoustic BSP axis')
                slot = slot*2 + (2 if point[axis] >= values[slot] else 1)
            index = children[slot-15]
            if index == 0: return -1
        else:
            index &= 0x3fffffff
            if index >= len(tree['nodes']): raise ValueError('Invalid acoustic BSP node')
            plane, back, front = tree['nodes'][index]; p = tree['planes'][plane]
            index = front if sum(a*b for a,b in zip(point,p))-p[3] >= 0 else back
            super_mode = False


@lru_cache(16)
def collision(root, bsp, stamp):
    from .backend import TagDocument, read_only_tags
    from .bsp_collision_tree import portal_collision_tree
    from .scenario_cluster_reconcile import bsp_read_path
    path = bsp_read_path(root, bsp)
    with read_only_tags(), TagDocument(path, tags_root=path.parent, game='reach', must_exist=True) as document:
        tree = portal_collision_tree(document)
    if bsp_read_path(root, bsp) != path or clusters.fingerprint(path) != stamp:
        raise ValueError('The BSP changed during acoustic lookup; reload Cluster Data')
    return tree


def cluster_bindings(model):
    # Opening a BSP records a validation stamp. Only these authored fields
    # affect the BSP/cluster lookup or the acoustic preset it returns.
    return {path: (record['checksum'], record['centroids'], record['default'], record['fields']['acoustics'])
            for path, record in model['clusters'].items()}


def rebuild(model, root, before=None):
    """Resolve against the Blender draft; never use stale loaded sector rows."""
    if 'acoustics' not in model: return
    if before and (model['acoustics'] == before.get('acoustics') and
                   model['references'][SECTORS] == before['references'][SECTORS] and
                   model.get('acoustic_bsps') == before.get('acoustic_bsps') and
                   cluster_bindings(model) == cluster_bindings(before)): return
    from . import scenario_cluster_reconcile as reconcile
    bindings = {}
    def locate(point):
        for i,row in enumerate(model['acoustics'][SECTORS]):
            if contains(row,point): return model['references'][SECTORS][i]['acoustics'], [i,-1,-1]
        for i,bsp in enumerate(model.get('acoustic_bsps',())):
            if not bsp: continue
            if bsp not in bindings:
                stamp = clusters.fingerprint(Path(root)/bsp)
                tree = collision(str(root),bsp,stamp)
                record = model['clusters'].get(bsp)
                if record is None: raise ValueError('Load cluster metadata before binding acoustic transitions')
                geometry = reconcile.compiled(Path(root),bsp,stamp)
                mapping = (list(range(len(geometry['centroids']))) if record['checksum']==geometry['checksum'] and len(record['centroids'])==len(geometry['centroids'])
                           else reconcile.mapping(record['centroids'],geometry['centroids']))
                bindings[bsp] = tree,record,mapping
            tree,record,mapping = bindings[bsp]
            cluster = point_cluster(tree,point)
            if cluster < 0: continue
            if cluster >= len(mapping): raise ValueError('Acoustic cluster is outside the compiled cluster table')
            at = mapping[cluster]
            index = record['fields']['acoustics'][at] if at >= 0 and at < len(record['fields']['acoustics']) else -1
            return (record['default'] if index == -1 else index), [-1,i,cluster]
        return -1, list(INVALID)
    try:
        for i,row in enumerate(model['acoustics'][TRANSITIONS]):
            for side,point in enumerate(sample_points(row)):
                value, location = locate(point)
                model['references'][TRANSITIONS][i][f'sample {side}'] = value
                row[f'location {side}'] = location
    except (OSError,RuntimeError,TypeError) as exc:
        raise ValueError(f'Cannot resolve acoustic samples: {exc}') from exc
    validate(model)


def authored(rows):
    return [{k:v for k,v in row.items() if k not in {'key','native'}} for row in rows]


def stage(document, before, after):
    from .scenario_resources import _copy_struct
    old = document.api.TagFile.read_from_bytes(document.tag.write_to_bytes()); count = 0
    for block,rows in after['acoustics'].items():
        if authored(rows)==authored(before['acoustics'][block]) and after['references'][block]==before['references'][block]: continue
        source = clusters.block(old.root(),block)
        target = clusters.block(document.tag.root(),block); target.clear()
        for i,item in enumerate(rows):
            row = target[target.add()]; index = item.get('native',-1)
            if 0 <= index < len(source): _copy_struct(source[index],row)
            row.field('editor folder').set(item['folder'])
            if block == SECTORS:
                points = clusters.block(row,'points'); points.clear()
                for position in item['points']:
                    f = points[points.add()].field('position'); f.set(type(f.value)(*position))
                for name in ('top plane','bottom plane'):
                    f = row.field(name); f.set(type(f.value)(*item[name]))
                for name in ('height','sink'): row.field(name).set(item[name])
            else:
                for name in VECTORS:
                    f = row.field(name); f.set(type(f.value)(*item[name]))
                for name in SCALARS: row.field(name).set(item[name])
                for side in range(2):
                    loc = row.field(f'location {side}').as_struct(); sector,bsp,cluster = item[f'location {side}']
                    loc.field('sector index').set(sector); ref = loc.field('cluster reference').as_struct()
                    ref.field('bsp index').set(bsp); ref.field('cluster index').set(cluster if cluster < 128 else cluster-256)
            for name,index in after['references'][block][i].items(): row.field(name).set(index)
        count += 1
    return count
