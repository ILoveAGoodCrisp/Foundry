"""Retain compiled decal geometry and mask only Blender-edited projections.

Reach's preplaced renderer visits each set's four BSP/cluster locations before
submitting its geometry (4FDFE0). NONE in all four entries suppresses that set.
Keeping its original rows and vertex buffers makes Undo lossless, including
shipped decals which no longer project against today's collision geometry.
"""
from collections import defaultdict
from copy import copy
from itertools import product
import math
import struct

from .sapien_authoring import root_layout
from .sapien_clusters import tag_address
from .sapien_edit_status import RebuildRequired
from ..tags import scenario_decals as tags


def origins(row):
    x,y,z,w = row.rotation
    normal = (2*(x*z+y*w),2*(y*z-x*w),1-2*(x*x+y*y))
    return row.position, tuple(v+.1*n for v,n in zip(row.position,normal))


class SourceMatcher:
    """Bind complete BSP source poses, retaining identical-row multiplicity.

    The projection's centre may differ substantially from the authored origin.
    Source clustering lifts that origin by 0.1 along local Z (4F9DB0). A small
    spatial index avoids quadratic matching on maps with many identical tags.
    """
    tolerance = .0025

    def __init__(self,rows,palette):
        self.index = defaultdict(list)
        indices = {entry.uid:i for i,entry in enumerate(palette)}
        for row in rows:
            index = indices.get(row.palette)
            if index is None: continue
            signature = index,row.bsps,row.rotation,row.scale
            for origin in origins(row):
                if all(math.isfinite(v) for v in origin):
                    self.index[signature,self.cell(origin)].append(row)

    def cell(self,p): return tuple(math.floor(v/self.tolerance) for v in p)

    def match(self,raw,used,possible=None):
        index,mask,*values = struct.unpack('<hH4f3f2f',raw)
        q,p,scale = tuple(values[:4]),tuple(values[4:7]),tuple(values[7:])
        if not all(math.isfinite(v) for v in p): return None
        signature = index,mask,q,scale
        cell = self.cell(p); found = {}
        for delta in product((-1,0,1),repeat=3):
            key = signature,tuple(v+d for v,d in zip(cell,delta))
            for row in self.index.get(key,()):
                if possible is None and row.uid in used:
                    continue
                if any(sum((a-b)**2 for a,b in zip(origin,p))<self.tolerance**2 for origin in origins(row)):
                    if possible is not None:
                        possible.add(row.uid)
                    if row.uid not in used:
                        found.setdefault(row.uid,row)
        # Identical wire poses have no observable distinction. Preserve their
        # stable source order; reject genuinely different nearby poses.
        if len({(r.position,r.rotation,r.scale,r.bsps,r.palette) for r in found.values()}) != 1: return None
        return next(iter(found))


def overlap_order(runtime, candidates, palette, count):
    """The bake emits successful sets in the BSP source-placement order.

    Use that order only when every overlapping source has a compiled set;
    otherwise an old projection failure makes the missing identity ambiguous.
    """
    if len(candidates) != count: return None
    seen = set(); ordered = []
    def same_origin(row,p):
        x,y,z,w=row.rotation
        normal=(2*(x*z+y*w),2*(y*z-x*w),1-2*(x*x+y*y))
        # Verified 4F9DB0 copies the authored pose and lifts its origin by
        # 0.1 along local Z before assigning the BSP source's cluster.
        lifted=tuple(v+.1*n for v,n in zip(row.position,normal))
        return any(sum((a-b)**2 for a,b in zip(origin,p)) < .0025**2 for origin in (row.position,lifted))
    for at, raw in runtime:
        index, mask, *numbers = struct.unpack('<hH4f3f2f',raw)
        q,p,scale = tuple(numbers[:4]),tuple(numbers[4:7]),tuple(numbers[7:])
        # The compiled set stores the hit point. Match the source's exact
        # orientation, scale and recognized origin convention, not proximity
        # alone. A second matching source makes the identity ambiguous again.
        matches = [r for r in candidates if r.palette == palette.get(index) and r.bsps == mask
                   and r.rotation == q and r.scale == scale
                   and same_origin(r,p)]
        if len(matches) > 1: return None
        if matches:
            row = matches[0]
            if row.uid in seen: return None
            seen.add(row.uid); ordered.append((row.uid,at,raw))
    return ordered if len(seen)==len(candidates) else None


class Baked:
    def __init__(self, owner, *, roots=None, audit=False):
        self.owner = owner
        self.original = owner.model
        self.original_paths = {p.uid: p.path for p in self.original.palette}
        self.rows = {}; self.headers = []; self.masked = set(); self.sources = set()
        self.inventory = {} if audit else None
        self.resolved = set()
        self.capture(roots)

    def capture(self, roots=None):
        o = self.owner; p = o.process
        offset, stride = root_layout()['structure bsps']
        addresses, guards = o.block(o.root+offset, stride, 32)
        self.headers.extend(guards)
        originals = defaultdict(list)
        for row in self.original.rows:
            path = self.original_paths.get(row.palette)
            if path in o.loaded: originals[o.loaded[path]].append(row)
        consumed = defaultdict(set)
        matcher = SourceMatcher(self.original.rows,self.original.palette)
        for bi, (path, address) in enumerate(zip(self.original.bsps, addresses)):
            if roots is not None and bi not in roots: continue
            ref = p.read(address, 16); datum = struct.unpack_from('<I', ref, 12)[0]
            if datum == 0xffffffff: continue
            root, more = tag_address(o, datum, path)
            if roots is not None: root = roots[bi]
            sets, headers = o.block(root+0x328, 28, 65536)
            self.headers.extend([(address, ref), *more, *headers])
            payload = p.read(sets[0],len(sets)*28) if sets else b''
            compiled = [(at,payload[i*28:(i+1)*28]) for i,at in enumerate(sets)]
            sources, headers = o.block(root+0x1d0,40,65536)
            self.headers.extend(headers)
            source_data = p.read(sources[0],len(sources)*40) if sources else b''
            runtime = [(at,source_data[i*40:(i+1)*40]) for i,at in enumerate(sources)]
            used = set()
            possible = set() if self.inventory is not None else None
            for _,raw in runtime:
                uid = matcher.match(raw,used,possible)
                if uid is not None: used.add(uid)
            self.sources.update(used)
            if self.inventory is not None:
                self.inventory[bi] = root, compiled, used, possible
            clusters, headers = o.block(root+0x138,140,256)
            self.headers.extend(headers)
            cluster_data = p.read(clusters[0],len(clusters)*140) if clusters else b''
            groups = defaultdict(list)
            for at,raw in compiled:
                if raw[4] == bi: groups[raw[5]].append((at,raw))
            mapped = set()
            for ci,at in enumerate(clusters):
                bounds = cluster_data[ci*140+0x20:ci*140+0x24]
                first,count = struct.unpack('<hH',bounds)
                group = groups[ci]
                if not count or count!=len(group) or first<0 or first+count>len(runtime): continue
                trial = set(consumed[bi]); ordered = []
                for source,raw in runtime[first:first+count]:
                    uid = matcher.match(raw,trial)
                    if uid is None: break
                    trial.add(uid); ordered.append((uid,source,raw))
                if len(ordered)!=count: continue
                # Every source in this cluster projected, so bake order gives
                # exact identities even for displaced centres and overlaps.
                self.headers.append((at+0x20,bounds))
                for (uid,source,source_raw),(target,raw) in zip(ordered,group):
                    self.rows.setdefault(uid,[]).append(('set',target,raw))
                    self.headers.append((source,source_raw)); mapped.add(target)
                consumed[bi] = trial
            overlaps = {}
            for at,raw in compiled:
                if at in mapped: continue
                tag = struct.unpack_from('<I', raw)[0]
                position = struct.unpack_from('<3f', raw, 12)
                if raw[4:12] == b'\xff'*8: continue
                candidates = [r for r in originals.get(tag, ()) if r.uid not in consumed[bi]
                              and (not r.bsps or r.bsps & (1 << bi))
                              and sum((a-b)**2 for a,b in zip(r.position, position)) < .0025**2]
                if not candidates: continue
                # The compiled set has no orientation/scale identity. Do not
                # arbitrarily select a differently oriented overlapping row.
                signatures = {(r.rotation, r.scale) for r in candidates}
                if len(signatures) > 1:
                    for r in candidates: self.rows.setdefault(r.uid, []).append(('ambiguous', at, raw))
                    key = tuple(sorted(r.uid for r in candidates))
                    group = overlaps.setdefault(key, (candidates,[])); group[1].append((at,raw))
                    continue
                row = min(candidates, key=lambda r: sum((a-b)**2 for a,b in zip(r.position, position)))
                consumed[bi].add(row.uid); self.rows.setdefault(row.uid, []).append(('set', at, raw))
            if overlaps:
                palette = {i:entry.uid for i,entry in enumerate(self.original.palette)}
                for candidates, compiled in overlaps.values():
                    ordered = overlap_order(runtime,candidates,palette,len(compiled))
                    if ordered is None: continue
                    positions = {at for at,raw in compiled}
                    for (uid,source,source_raw),(at,raw) in zip(ordered,compiled):
                        self.rows[uid] = [entry for entry in self.rows[uid] if entry[1] not in positions]
                        self.rows[uid].append(('set',at,raw)); self.headers.append((source,source_raw))

    def resolve(self, owner, uids, deadline):
        """Find the original baked geometry of sources touched by an edit."""
        pending = self.sources.intersection(uids) - self.resolved
        if not pending or not self.inventory:
            return
        from .sapien_decal_cache import match_projections

        # Earlier small edits can change the live source rows while the
        # original compiled geometry remains resident until a BSP rebuild.
        original = copy(owner)
        original.model = self.original
        requested = {(uid, bsp) for uid in pending for bsp in range(min(16, len(self.original.bsps)))}
        for match in match_projections(original, self, requested, deadline):
            self.rows.setdefault(match.uid, []).append(('set', match.address, match.raw))
        self.resolved.update(pending)

    def unchanged(self, row, palette):
        if not hasattr(self,'original_rows'): self.original_rows = {r.uid:r for r in self.original.rows}
        original = self.original_rows.get(row.uid)
        return bool(original and row.position == original.position and row.rotation == original.rotation
                    and row.scale == original.scale and row.bsps == original.bsps
                    and palette.get(row.palette) == self.original_paths.get(original.palette))

    def plan(self, desired):
        palette = {r.uid: r.path for r in desired.palette}; rows = {r.uid: r for r in desired.rows}
        masked = {uid for uid in self.rows if uid not in rows or not self.unchanged(rows[uid], palette)}
        writes = []; guards = list(self.headers)
        for uid, entries in self.rows.items():
            for kind, at, raw in entries:
                if kind == 'ambiguous':
                    if uid in masked:
                        raise RebuildRequired('Rebuild the decal cache before editing overlapping baked decals with different rotations.')
                    continue
                before = b'\xff'*8 if uid in self.masked else raw[4:12]
                after = b'\xff'*8 if uid in masked else raw[4:12]
                guards.extend(((at, raw[:4]), (at+4, before), (at+12, raw[12:])))
                if before != after: writes.append((at+4, before, after))
        return guards, writes, masked

    def reusable(self, row, palette):
        # Restoring an unchanged source also restores its original absence:
        # shipped maps contain stale/unprojectable placements, and placements
        # in unloaded BSPs have no compiled set in the current renderer. Undo
        # must not turn their restoration into a new failed projection.
        return self.unchanged(row,palette) and all(e[0]=='set' for e in self.rows.get(row.uid,()))
