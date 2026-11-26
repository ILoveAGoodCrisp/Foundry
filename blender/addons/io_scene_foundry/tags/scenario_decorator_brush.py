"""Bounded, deterministic decorator strokes over actual engine surfaces."""
from concurrent.futures import CancelledError
from dataclasses import replace
from math import floor,isfinite,pi,atan2,acos,cos,sin
from random import Random
from itertools import product
import struct

import numpy as np

from . import scenario_brush as surface,scenario_decorator_points as points


class AirbrushClock:
    """Convert Reach's attempt accumulator to elapsed time at a 60 Hz reference rate."""

    MAX_ATTEMPTS = 16

    def __init__(self, strength):
        if not isfinite(strength) or not 0 <= strength <= 1:
            raise ValueError('Use a paint rate between zero and one.')
        self.attempts_per_second = 60 * max(.1, strength) if strength else 0
        self.credit = 0.
        self.previous = None

    def start(self, now, *, inside):
        self.previous = now
        self.credit = float(bool(self.attempts_per_second and inside))

    def advance(self, now, *, inside):
        if self.previous is None:
            return
        if inside:
            # A stall cannot accumulate a large burst or push release past a
            # single coherent surface read. Keep partial attempt credit.
            elapsed = max(0., min(.25, now - self.previous))
            self.credit = min(self.MAX_ATTEMPTS, self.credit + elapsed * self.attempts_per_second)
        self.previous = now

    def stop(self):
        self.previous = None

    def take(self):
        count = floor(self.credit + 1e-8)
        self.credit = max(0., self.credit - count)
        return count


class DistanceGrid:
    """Vectorized occupied-cell index; no placement-by-stroke Cartesian product."""
    NEIGHBORS = tuple(product((-1, 0, 1), repeat=3))

    def __init__(self,positions,radius):
        self.radius=radius;self.added={}
        self.positions=np.asarray(positions,dtype=np.float64).reshape(-1,3)
        finite=np.flatnonzero(np.isfinite(self.positions).all(axis=1))
        cells=np.floor(self.positions[finite]/radius).astype(np.int64)
        order=np.lexsort((cells[:,2],cells[:,1],cells[:,0]))
        cells=cells[order];self.order=finite[order]
        boundaries=np.r_[0,np.flatnonzero(np.any(cells[1:]!=cells[:-1],axis=1))+1,len(cells)] if len(cells) else ()
        self.ranges={tuple(cells[a]):(a,b) for a,b in zip(boundaries[:-1],boundaries[1:])}

    def nearby_cells(self, position):
        x, y, z = (floor(v / self.radius) for v in position)
        return ((x + dx, y + dy, z + dz) for dx, dy, dz in self.NEIGHBORS)

    def nearby(self, position):
        cells = (self.ranges[key] for key in self.nearby_cells(position) if key in self.ranges)
        rows = [self.order[start:end] for start, end in cells]
        return np.concatenate(rows) if rows else self.order[:0]

    def clear(self, position, distance=None, *, normal=(0., 0., 1.), shape='SPHERE'):
        distance = self.radius if distance is None else distance
        p = np.asarray(position)
        for key in self.nearby_cells(position):
            a, b = self.ranges.get(key, (0, 0))
            existing = self.positions[self.order[a:b]]
            added = self.added.get(key, ())
            if len(existing) and np.any(brush_distance(existing - p, normal, shape) < distance):return False
            if added and np.any(brush_distance(np.asarray(added) - p, normal, shape) < distance):return False
        return True

    def add(self,position):
        cell=tuple(floor(v/self.radius) for v in position)
        self.added.setdefault(cell,[]).append(tuple(position))


def _settings(settings):
    values=(*settings.scale,*settings.tilt,*settings.wind,*settings.ground,*settings.hover,
            *(v for color in settings.colors for v in color),settings.distance,settings.weight)
    if not all(isfinite(v) for v in values) or settings.scale[0]<0 or settings.scale[1]<settings.scale[0] or settings.distance<0 or settings.weight<0:
        raise ValueError('The decorator type has invalid brush ranges. Correct its decorator_set tag first.')
    for pair in (settings.tilt,settings.wind,settings.hover):
        if pair[0]>pair[1]:raise ValueError('The decorator type has reversed brush ranges.')
    if any(not 0<=v<=1 for v in (*settings.wind,*(v for c in settings.colors for v in c))):
        raise ValueError('Decorator brush colors and wind must be between zero and one.')


def _multiply(a,b):
    a,b=np.asarray(a),np.asarray(b);v=a[3]*b[:3]+b[3]*a[:3]+np.cross(a[:3],b[:3])
    return (*v,a[3]*b[3]-a[:3]@b[:3])


def _slerp(a,b,strength):
    a,b=np.asarray(a),np.asarray(b);dot=float(a@b)
    if dot<0:b=-b;dot=-dot
    if dot>.9995:
        result=a+(b-a)*strength;return result/np.linalg.norm(result)
    angle=acos(max(-1.,min(1.,dot)))
    return (a*sin((1-strength)*angle)+b*sin(strength*angle))/sin(angle)


def paint(cat,samples,metadata,weights,*,seed=0,minimum_distance=True,kinds=None,shape='SPHERE',cancel=None):
    """Calculate added rows without touching Blender or allocating point IDs.

    `weights` contains semantic set IDs. Native indices are never stored in a
    Blender point identity. Dependencies and input ranges are checked up front.
    """
    from .scenario_decorator_reapply import apply_types

    if shape not in DEPTH_SCALE:raise ValueError('Use a valid decorator brush shape.')
    if len(samples)>surface.MAX_STROKE:raise ValueError('The decorator stroke exceeds its bounded sample limit.')
    chosen=[(s,float(weights.get(s.uid,0))) for s in cat.sets if weights.get(s.uid,0)>0]
    if not chosen or not all(isfinite(weight) for s,weight in chosen):raise ValueError('Choose a decorator set or a brush palette with positive weights.')
    tables={};random=Random(seed);candidates={s.uid:[] for s,w in chosen}
    basis=points.frame(cat.group)[1]
    if not np.isfinite(basis).all() or abs(np.linalg.det(basis))<1e-10:raise ValueError('Restore an invertible decorator reference frame before painting.')
    for s,weight in chosen:
        entries=metadata[s.uid];forced=kinds.get(s.uid) if kinds else None
        valid=[(i,t) for i,t in enumerate(entries) if t.valid and (i==forced if forced is not None else t.brush.weight>0)]
        if not valid:raise ValueError('The brush palette contains a set without valid, positively weighted decorator types.')
        for i,t in valid:
            if i>255:raise ValueError('Decorator type indices must fit an unsigned byte.')
            _settings(t.brush)
        tables[s.uid]=valid
    for sample in samples:
        if cancel is not None and cancel.is_set():raise CancelledError()
        if not all(isfinite(v) for v in (*sample.position,*sample.normal)):raise ValueError('Invalid decorator surface sample.')
        if not isfinite(sample.scale) or sample.scale<=0:raise ValueError('Use a positive bounded decorator brush scale.')
        eligible=[];eligible_weights=[]
        for s,weight in chosen:
            types=[(i,t) for i,t in tables[s.uid] if not t.brush.flags&1 or sample.normal[2]>.5]
            if types:eligible.append((s,types));eligible_weights.append(weight)
        if not eligible:continue
        s,types=random.choices(eligible,weights=eligible_weights,k=1)[0]
        forced=kinds.get(s.uid) if kinds else None
        kind,entry=random.choices(types,weights=[1. if forced is not None else t.brush.weight for i,t in types],k=1)[0]
        candidates[s.uid].append((sample,kind,entry.brush.distance))

    draws=np.random.default_rng(seed);result={}
    for s,_ in chosen:
        if cancel is not None and cancel.is_set():raise CancelledError()
        batch=candidates[s.uid]
        if not batch:continue
        stamps,type_indices,distances=zip(*batch);entries=metadata[s.uid]
        contacts=np.asarray([sample.position for sample in stamps],dtype=np.float64)
        normals=np.asarray([sample.normal for sample in stamps],dtype=np.float64)
        lengths=np.linalg.norm(normals,axis=1,keepdims=True)
        if np.any(lengths<1e-6):raise ValueError('Invalid decorator surface normal.')
        normals/=lengths
        multipliers=np.asarray([sample.scale for sample in stamps])
        rows=np.zeros(len(batch),dtype=points.WIRE)
        rows['info'][:,0]=type_indices;rows['normal']=normals;rows['cache']=-1
        # Use zero as the temporary origin to get a world-space hover offset.
        # Only the final positions and contact anchors go through the tag frame.
        apply_types(rows,entries,63,np.eye(3),draws,scale_multiplier=multipliers)
        if np.any(~np.isfinite(rows['scale']) | (rows['scale']>=1e6)):
            raise ValueError('Use a positive bounded decorator brush scale.')
        world=contacts+rows['position']
        grids={}
        radii={distance for distance in distances if distance>0} if minimum_distance else ()
        if radii:
            existing=points.normalized(s.rows)
            peers=points.display_positions(existing[(existing['info'][:,3]&1)==0],cat.group,entries)
            grids={distance:DistanceGrid(peers,distance*max(1.,DEPTH_SCALE[shape])) for distance in radii}
        keep=[];placed=set()
        for i,distance in enumerate(distances):
            if cancel is not None and cancel.is_set():raise CancelledError()
            # Several candidates may resolve to the same captured pixel.
            identity=struct.pack('<3f',*world[i])
            if identity in placed:continue
            grid=grids.get(distance)
            if grid is not None and not grid.clear(contacts[i],distance,normal=normals[i],shape=shape):continue
            keep.append(i);placed.add(identity)
            for other in grids.values():other.add(world[i])
        if not keep:continue
        accepted=rows[keep];rotation=accepted['rotation'];types=accepted['info'][:,0]
        accepted['position']=points.authored_positions(world[keep],rotation,types,cat.group,entries)
        accepted['origin']=points.authored_positions(contacts[keep],rotation,types,cat.group,entries)
        result[s.uid]=accepted.tobytes()
    return result


def apply_paint(cat, additions_by_set, allocate):
    """Allocate stable identities after the stroke has completed successfully."""
    sets=[];selected={}
    for s in cat.sets:
        additions=additions_by_set.get(s.uid)
        if additions:
            ids=allocate(s,len(additions)//points.WIRE.itemsize);selected[s.uid]=np.frombuffer(ids,dtype='<u4').tolist()
            s=replace(s,rows=s.rows+additions,ids=s.ids+ids)
        sets.append(s)
    return replace(cat,sets=tuple(sets),present=True),selected


SHAPES=('FLAT','SPHERE','TALL','FLOATING')
DEPTH_SCALE={'FLAT':.2,'SPHERE':1.,'TALL':5.,'FLOATING':1.}


def footprint(center,normal,radius,shape,feather=0.):
    """Bounded outer/inner wire cages for the same ellipsoid as brush_distance."""
    center=np.asarray(center,dtype=np.float64);normal=np.asarray(normal,dtype=np.float64)
    if (center.shape!=(3,) or normal.shape!=(3,) or not np.isfinite(center).all() or not np.isfinite(normal).all()
            or np.linalg.norm(normal)<1e-6 or shape not in DEPTH_SCALE or not isfinite(radius) or radius<=0
            or not isfinite(feather) or not 0<=feather<=1):
        raise ValueError('Use a finite decorator brush footprint with positive radius.')
    normal=normal/np.linalg.norm(normal);tangent=np.cross(normal,(0.,0.,1.))
    tangent=np.array((1.,0.,0.)) if np.linalg.norm(tangent)<1e-6 else tangent/np.linalg.norm(tangent)
    bitangent=np.cross(normal,tangent);depth=normal*DEPTH_SCALE[shape]
    angles=np.linspace(0,2*np.pi,49);circle=np.stack((np.cos(angles),np.sin(angles)),axis=-1)
    def cage(size):
        lines=[]
        for a,b in ((tangent,bitangent),(tangent,depth),(bitangent,depth)):
            ring=center+size*(circle[:,0,None]*a+circle[:,1,None]*b)
            lines.extend(ring[np.stack((np.arange(48),np.arange(1,49)),axis=-1)].reshape(-1,3))
        return tuple(tuple(map(float,p)) for p in lines)
    return cage(radius),cage(radius*(1-feather)) if 0<feather<1 else ()


def brush_distance(delta,normal,shape):
    """Reach FE1B0: scale the normal axis, retain both tangent axes.

    Floating and ordinary spheres share their footprint. Floating paint skips
    surface projection; its placement candidates live in the brush volume.
    """
    if shape not in DEPTH_SCALE:raise ValueError('Unknown decorator brush shape.')
    delta=np.asarray(delta,dtype=np.float64);normal=np.asarray(normal,dtype=np.float64)
    length=np.linalg.norm(normal)
    if normal.shape!=(3,) or not np.isfinite(normal).all() or length<1e-6:
        raise ValueError('Use a finite nonzero decorator brush normal.')
    normal=normal/length
    depth=np.sum(delta*normal,axis=-1);squared=np.sum(delta*delta,axis=-1)
    return np.sqrt(np.maximum(0.,squared+depth*depth*(DEPTH_SCALE[shape]**-2-1)))


def influences(world,samples,radius,*,shape='FLAT',feather=0.):
    if shape not in DEPTH_SCALE or not isfinite(feather) or not 0<=feather<=1:
        raise ValueError('Use a valid decorator shape and feather between zero and one.')
    if len(samples)>surface.MAX_STROKE:raise ValueError('The decorator stroke exceeds its bounded sample limit.')
    extent=radius*max(1.,DEPTH_SCALE[shape]);grid=surface.Eraser(samples,extent)
    if not samples:return {}
    positions=np.asarray([s.position for s in samples]);lo=positions.min(axis=0)-extent;hi=positions.max(axis=0)+extent
    candidates=np.flatnonzero(((world>=lo)&(world<=hi)).all(axis=1));result={}
    for i in candidates:
        cell=grid.cell(world[i]);nearest=None;distance=radius+1.
        for delta in product((-1,0,1),repeat=3):
            for sample in grid.cells.get(tuple(v+d for v,d in zip(cell,delta)),()):
                d=float(brush_distance(world[i]-sample.position,sample.normal,shape))
                if d<=radius and d<distance:nearest,distance=sample,d
        if nearest is not None:
            # The native saved feather percent is the inner/outer-radius
            # ratio, not the UI's soft-edge width (FCA80 and F97E0).
            weight=1. if feather==0 else min(1.,max(0.,(1-distance/radius)/feather))
            if weight>0:result[int(i)]=(nearest,weight)
    return result


def affected(world,samples,radius,*,shape='FLAT'):
    return {i:sample for i,(sample,weight) in influences(world,samples,radius,shape=shape).items()}


def precise_delete(cat,sample,metadata,sets,*,shape='FLAT'):
    """FAD10 picks one nearest source within a fixed 0.2-unit shaped distance."""
    nearest=None;best=.2
    for s in cat.sets:
        if s.uid not in sets:continue
        world=points.display_positions(points.normalized(s.rows),cat.group,metadata[s.uid])
        if not len(world):continue
        distances=brush_distance(world-sample.position,sample.normal,shape)
        indices=np.flatnonzero(np.isfinite(distances)&(distances<best))
        if len(indices):
            index=int(indices[np.argmin(distances[indices])]);best=float(distances[index]);nearest=s.uid,index
    if nearest is None:return cat
    uid,index=nearest;out=[]
    for s in cat.sets:
        if s.uid==uid:s=replace(s,rows=s.rows[:index*80]+s.rows[(index+1)*80:],ids=s.ids[:index*4]+s.ids[(index+1)*4:])
        out.append(s)
    return replace(cat,sets=tuple(out))


def scope_rows(cat,samples,metadata,radius,sets,*,shape,entire_scope=False,selected=None,cancel=None):
    """Stable row union for commands that change each touched point once."""
    if shape not in DEPTH_SCALE or not isfinite(radius) or radius <= 0:
        raise ValueError('Use a valid decorator shape and positive brush radius.')
    if len(samples) > surface.MAX_STROKE:
        raise ValueError('The decorator stroke exceeds its bounded sample limit.')
    if entire_scope:radius=THIN_SCOPE_RADIUS
    remaining=None
    if selected is None:
        if not samples:return
        extent=radius*max(1.,DEPTH_SCALE[shape])
        centers=np.asarray([sample.position for sample in samples])
        low,high=centers.min(axis=0)-extent,centers.max(axis=0)+extent
        if sum(len(row.rows)//points.WIRE.itemsize for row in cat.sets if row.uid in sets)>THIN_HIT_LIMIT:
            remaining=[THIN_HIT_LIMIT]*len(samples)
    for row in cat.sets:
        if cancel is not None and cancel.is_set():raise CancelledError()
        if row.uid not in sets or not row.rows:continue
        data=points.normalized(row.rows)
        active=(data['info'][:,3]&1)==0
        if selected is not None:
            hit=np.array(sorted(row.positions[key] for key in selected.get(row.uid,()) if key in row.positions),dtype=np.intp)
            hit=hit[active[hit]]
        else:
            world=points.positions(data,cat.group,metadata[row.uid])
            candidates=np.flatnonzero(active&((world>=low)&(world<=high)).all(axis=1))
            if not len(candidates):continue
            index=DistanceGrid(world[candidates],extent)
            seen=np.zeros(len(data),dtype=bool)
            unchecked=len(candidates)
            for i,sample in enumerate(samples):
                if cancel is not None and cancel.is_set():raise CancelledError()
                if remaining is None and not unchecked:break
                if remaining is not None and not remaining[i]:continue
                near=candidates[index.nearby(sample.position)]
                if remaining is None:near=near[~seen[near]]
                indices=near[brush_distance(world[near]-sample.position,sample.normal,shape)<radius]
                if remaining is not None:
                    indices.sort();indices=indices[:remaining[i]];remaining[i]-=len(indices)
                unchecked-=np.count_nonzero(~seen[indices]);seen[indices]=True
            hit=np.flatnonzero(seen)
        if len(hit):yield row,data,hit


def projection_plan(cat,samples,metadata,radius,sets,operation,distance,*,shape='FLAT',entire_scope=False,selected=None,cancel=None):
    if operation not in {'DROP','RAISE'} or not isfinite(distance) or abs(distance)>5000:
        raise ValueError('Use a valid floor operation and a bounded search offset.')
    if selected is not None and distance<.001:
        raise ValueError('Use a positive search distance for selected decorators.')
    if selected is None and shape=='FLOATING':
        raise ValueError('Use a surface brush shape for floor projection.')
    targets=[];rays=[]
    if selected is None:
        # FA9E0 adds the signed stored offset to the source point. The two
        # brush dispatch entries then cast exactly ten units up or down.
        lift=distance;vector=(0.,0.,10. if operation=='RAISE' else -10.)
    else:
        # Selected Edit Mode tools retain their configurable search distance.
        lift=distance if operation=='RAISE' else .001
        vector=(0.,0.,-distance)
    for row,data,indices in scope_rows(cat,samples,metadata,radius,sets,shape=shape,
                                       entire_scope=entire_scope,selected=selected,cancel=cancel):
        entries=metadata[row.uid];valid=np.zeros(256,dtype=bool)
        valid[:len(entries[:256])]=[entry.valid for entry in entries[:256]]
        indices=indices[valid[data['info'][indices,0]]]
        world=points.positions(data[indices],cat.group,entries)
        finite=np.isfinite(world).all(axis=1)
        for index,(x,y,z) in zip(indices[finite].tolist(),world[finite].tolist()):
            if cancel is not None and cancel.is_set():raise CancelledError()
            targets.append((row.uid,index,(x,y,z)));rays.append(((x,y,z+lift),vector))
    return tuple(targets),tuple(rays)


def projected(cat,targets,hits,metadata,operation,*,flags=63,seed=0,global_up=False,cancel=None):
    if operation not in {'DROP','RAISE'} or flags&~63:raise ValueError('Invalid decorator projection settings.')
    if len(targets)!=len(hits):raise ValueError('Incomplete decorator floor query.')
    from .scenario_decorator_reapply import apply_types

    random=np.random.default_rng(seed);seen=set();contacts={}
    source={s.uid:s for s in cat.sets}
    for (uid,index,_),hit in zip(targets,hits):
        if cancel is not None and cancel.is_set():raise CancelledError()
        if (uid,index) in seen:raise ValueError('Duplicate decorator floor-query identity.')
        seen.add((uid,index));s=source.get(uid)
        if s is None or not 0<=index<len(s.rows)//80:raise ValueError('The decorator floor-query target changed.')
        if hit is not None:contacts.setdefault(uid,[]).append((index,hit))
    if not contacts:return cat
    basis=points.frame(cat.group)[1]
    if not np.isfinite(basis).all() or abs(np.linalg.det(basis)) < 1e-10:
        raise ValueError('Restore an invertible decorator reference frame before projecting.')
    inverse_frame=np.linalg.inv(basis)
    result=[]
    for row in cat.sets:
        if cancel is not None and cancel.is_set():raise CancelledError()
        if row.uid in contacts:
            entries=metadata[row.uid]
            usable=[(index,hit) for index,hit in contacts[row.uid]
                    if (kind:=row.rows[index*80+12])<len(entries) and entries[kind].valid]
            if usable:
                indices=np.array([index for index,_ in usable],dtype=np.intp)
                update=points.normalized(row.rows)[indices]
                update['origin']=0.;update['position']=0.
                update['normal']=[hit.normal for _,hit in usable]
                apply_types(update,entries,flags,inverse_frame,random,global_up=global_up,cancel=cancel)
                anchor=points.authored_positions([hit.position for _,hit in usable],update['rotation'],
                                                 update['info'][:,0],cat.group,entries)
                update['origin']=anchor;update['position']+=anchor
                update['cache']=-1
                packed=np.frombuffer(row.rows,dtype=points.WIRE).copy();packed[indices]=update
                row=replace(row,rows=packed.tobytes())
        result.append(row)
    return replace(cat,sets=tuple(result))


def erase(cat,samples,metadata,radius,sets,*,shape='FLAT',feather=0.,strength=1.,seed=0):
    """Prefilter by stroke bounds, then query a spatial index on the stroke."""
    if not isfinite(strength) or not 0<=strength<=1:raise ValueError('Use an erase strength between zero and one.')
    if strength==0:return cat
    out=[];random=Random(seed)
    if not samples:return cat
    for s in cat.sets:
        if s.uid not in sets:out.append(s);continue
        data=points.normalized(s.rows);world=points.display_positions(data,cat.group,metadata[s.uid])
        hits=influences(world,samples,radius,shape=shape,feather=feather);keep=np.ones(len(world),dtype=bool)
        # Erase follows the captured surface plane. Decorator orientation is
        # deliberately irrelevant (billboards and hanging meshes vary).
        for i,(_,weight) in hits.items():keep[i]=random.random()>=strength*weight
        out.append(replace(s,rows=np.frombuffer(s.rows,dtype=points.WIRE)[keep].tobytes(),ids=np.frombuffer(s.ids,dtype='<u4')[keep].tobytes()) if not keep.all() else s)
    return replace(cat,sets=tuple(out))


THIN_SCOPE_RADIUS = 100_000.
THIN_HIT_LIMIT = 262_144


def thin(cat, samples, metadata, radius, sets, *, shape='FLAT', entire_scope=False, cancel=None):
    """Remove touched rows closer to a surviving peer than their type allows."""
    if shape not in DEPTH_SCALE or not isfinite(radius) or radius <= 0:
        raise ValueError('Use a valid decorator shape and positive thin radius.')
    if len(samples) > surface.MAX_STROKE:
        raise ValueError('The decorator stroke exceeds its bounded sample limit.')
    if not samples:
        return cat
    if entire_scope:
        radius = THIN_SCOPE_RADIUS
    ratio = DEPTH_SCALE[shape]
    extent = radius * max(1., ratio)
    centers = np.asarray([sample.position for sample in samples])
    low, high = centers.min(axis=0) - extent, centers.max(axis=0) + extent
    # The native cap cannot be reached in a smaller scope. In that case
    # already-checked rows can be skipped without changing any set's budget.
    source_count = sum(len(row.rows) // points.WIRE.itemsize for row in cat.sets if row.uid in sets)
    remaining = [THIN_HIT_LIMIT] * len(samples) if source_count > THIN_HIT_LIMIT else None
    result = []
    for row in cat.sets:
        if cancel is not None and cancel.is_set():
            raise CancelledError()
        if row.uid not in sets or not row.rows or (remaining is not None and not any(remaining)):
            result.append(row)
            continue
        types = metadata[row.uid]
        data = points.normalized(row.rows)
        world = points.positions(data, cat.group, types)
        active = np.isfinite(world).all(axis=1) & ((data['info'][:, 3] & 1) == 0)
        candidates = np.flatnonzero(active & ((world >= low) & (world <= high)).all(axis=1))
        if not len(candidates):
            result.append(row)
            continue
        spacing = np.zeros(256)
        for kind, entry in enumerate(types[:256]):
            distance = entry.brush.distance
            if entry.valid and isfinite(distance) and distance > 0:
                spacing[kind] = distance
        minimum = spacing[data['info'][:, 0]]
        checked = minimum == 0
        unchecked = np.count_nonzero(~checked[candidates])
        if remaining is None and not unchecked:
            result.append(row)
            continue
        index = DistanceGrid(world[candidates], extent)
        removed = np.zeros(len(data), dtype=bool)
        peers = None
        for i, sample in enumerate(samples):
            if cancel is not None and cancel.is_set():
                raise CancelledError()
            if remaining is None and not unchecked:
                break
            if remaining is not None and not remaining[i]:
                continue
            nearby = candidates[index.nearby(sample.position)]
            nearby = nearby[~checked[nearby] if remaining is None else active[nearby]]
            hit = nearby[brush_distance(world[nearby] - sample.position, sample.normal, shape) < radius]
            # FC410 walks each set in authored row order. A removed row stops
            # counting immediately, including for other rows in this stamp.
            hit.sort()
            if remaining is None:
                targets = hit
            else:
                hit = hit[:remaining[i]]
                remaining[i] -= len(hit)
                targets = hit[~checked[hit]]
            if not len(targets):
                continue
            if peers is None:
                spacing_limit = minimum[candidates].max()
                margin = spacing_limit * max(1., ratio)
                peer_rows = np.flatnonzero(active & ((world >= low - margin) & (world <= high + margin)).all(axis=1))
                # Peer distance is shaped around world up, independent of the
                # surface normal that determines the cursor footprint.
                metric = world[peer_rows].copy()
                metric[:, 2] /= ratio
                peers = DistanceGrid(metric, spacing_limit)
            for target in targets:
                if cancel is not None and cancel.is_set():
                    raise CancelledError()
                center = world[target].copy()
                center[2] /= ratio
                around = peers.nearby(center)
                adjacent = peer_rows[around]
                other = active[adjacent] & (adjacent != target)
                delta = peers.positions[around[other]] - center
                if np.any(np.sum(delta * delta, axis=1) < minimum[target] ** 2):
                    active[target] = False
                    removed[target] = True
            # A surviving row will never gain a new neighbor in this stroke.
            checked[targets] = True
            unchecked -= len(targets)
        if removed.any():
            keep = ~removed
            row = replace(row, rows=np.frombuffer(row.rows, dtype=points.WIRE)[keep].tobytes(),
                          ids=np.frombuffer(row.ids, dtype='<u4')[keep].tobytes())
        result.append(row)
    return replace(cat, sets=tuple(result))


def adjust(cat,samples,metadata,radius,sets,operation,*,factor=1.,tint=(1.,1.,1.),motion=0.,ground=0.,strength=1.,seed=0,
           shape='FLAT',feather=0.,scale_delta=.1,angle=pi/12,angle_snap=0.,clamp_scale=False):
    """Property brushes retain stable IDs and exact bytes outside the stroke."""
    if operation == 'THIN':
        return thin(cat, samples, metadata, radius, sets, shape=shape)
    if operation not in {'SCALE','SCALE_ADD','SCALE_SUBTRACT','LOCAL_ROTATION','COMB','TINT','MOTION','GROUND','NORMAL','RANDOM_ROTATION'}:
        raise ValueError('Unknown decorator adjustment brush.')
    if (not all(isfinite(v) for v in (factor,*tint,motion,ground,strength,scale_delta,angle,angle_snap)) or factor<=0
            or scale_delta<0 or angle_snap<0 or not 0<=strength<=1 or any(not 0<=v<=1 for v in (*tint,motion,ground))):
        raise ValueError('Use positive scale and bounded decorator color, motion, ground tint and strength.')
    if strength==0:return cat
    random=Random(seed);out=[];directions={}
    if operation=='COMB':
        for i,sample in enumerate(samples):
            delta=np.asarray(samples[min(i+1,len(samples)-1)].position)-samples[max(0,i-1)].position
            normal=np.asarray(sample.normal);delta=delta-normal*(delta@normal)
            length=np.linalg.norm(delta)
            if length>1e-6:directions[id(sample)]=delta/length
        if not directions:raise ValueError('Drag across the surface to give the comb a direction.')
    from .scenario_decorator_edits import point
    for s in cat.sets:
        if s.uid not in sets:out.append(s);continue
        normalized=points.normalized(s.rows);world=points.display_positions(normalized,cat.group,metadata[s.uid])
        hits=influences(world,samples,radius,shape=shape,feather=feather)
        if not hits:out.append(s);continue
        raw=bytearray(s.rows)
        for index,(sample,weight) in hits.items():
            amount=strength*weight
            data=normalized[index];kind=int(data['info'][0])
            if kind>=len(metadata[s.uid]) or not metadata[s.uid][kind].valid:
                raise ValueError('This stroke includes an invalid legacy decorator type. Repair that type before adjusting it.')
            options={}
            if operation in {'SCALE','SCALE_ADD','SCALE_SUBTRACT'}:
                current=float(data['scale'])
                scale=current*(1+(factor-1)*amount) if operation=='SCALE' else current+scale_delta*amount*(1 if operation=='SCALE_ADD' else -1)
                if clamp_scale:
                    _settings(metadata[s.uid][kind].brush)
                    lower,upper=metadata[s.uid][kind].brush.scale
                    scale=max(lower,min(upper,scale))
                options['scale']=max(1e-5,scale)
            elif operation=='TINT':options['tint']=tuple(float(a)+(b-float(a))*amount for a,b in zip(data['tint'],tint))
            elif operation in {'MOTION','GROUND'}:
                slot=1 if operation=='MOTION' else 2;target=motion if operation=='MOTION' else ground
                options['motion' if slot==1 else 'ground']=round(float(data['info'][slot])+(target*255-float(data['info'][slot]))*amount)
            else:
                q=tuple(map(float,data['rotation']))
                if operation in {'RANDOM_ROTATION','LOCAL_ROTATION'}:
                    turn=random.uniform(-pi,pi) if operation=='RANDOM_ROTATION' else angle
                    if angle_snap:turn=round(turn/angle_snap)*angle_snap
                    turn*=amount;rotation=_multiply(q,(0.,0.,sin(turn/2),cos(turn/2)))
                elif operation=='COMB':
                    direction=directions.get(id(sample))
                    if direction is None:continue
                    normal=np.asarray(sample.normal)
                    # F9EF0 combs the projected local Z axis; upright
                    # instances fall back to local Y. Keep their tilt.
                    forward=points.rotate((q,),((0.,0.,1.),))[0]
                    forward=forward-normal*(forward@normal)
                    if np.linalg.norm(forward)<1e-6:
                        forward=points.rotate((q,),((0.,1.,0.),))[0];forward-=normal*(forward@normal)
                    forward/=np.linalg.norm(forward)
                    turn=atan2(float(normal@np.cross(forward,direction)),float(forward@direction))
                    if angle_snap:turn=round(turn/angle_snap)*angle_snap
                    delta=(*tuple(normal*sin(turn/2)),cos(turn/2))
                    rotation=_slerp(q,_multiply(delta,q),amount)
                else:
                    normal=points.rotate((q,),((0.,0.,1.),))[0]
                    alignment=surface.surface_rotation(normal);inverse=(*(-v for v in alignment[:3]),alignment[3])
                    twist=_multiply(inverse,q);roll=2*atan2(twist[2],twist[3])
                    target=surface.surface_rotation(sample.normal,roll)
                    rotation=_slerp(q,target,amount)
                # Changing orientation must retain the displayed instance pivot,
                # even when the render-model instance has a nonzero offset.
                options['rotation']=rotation
                options['position']=points.authored_positions((world[index],),(rotation,),(kind,),cat.group,metadata[s.uid])[0]
                options['original_point']=data['origin']+options['position']-data['position']
            raw[index*80:(index+1)*80]=point(s.rows[index*80:(index+1)*80],**options)
        out.append(replace(s,rows=bytes(raw)))
    return replace(cat,sets=tuple(out))
