"""Water physics volumes: convex, flow-aligned boxes under a water surface.

Halo pushes objects with water physics volumes: closed convex meshes that Foundry exports from a
Water Surface mesh whose Water Type is Physics.  This builds them from a water mesh:

* the mesh's flow comes from its UV0 (the water tool's Flow Axis; river meshes flow along +U),
* the water is cut into lengths along that flow (and into separate pieces where branches share a
  length), and each piece gets one box: long sides along the piece's flow, its sides pushed into the
  banks, its top on the water surface (sloped with the water on drops, so it never pokes above the
  water downstream) and its bottom sunk below the terrain under it, so nothing falls through a gap,
* neighbouring boxes overlap, more on bends so the outer bank has no gap,
* each box's current follows its flow: Reach's flow direction angle (0 = the scene's forward axis,
  counter-clockwise around up; Foundry's own importer uses the same rule) and velocity, and H3/ODST's
  current vector in game axes (X = scene forward, Y = up x forward) with its angle (the current's
  downhill tilt), as in Bungie's own volumes.

plan() is plain numpy (testable); build_volumes() does the Blender side.
"""

import math

import numpy as np

SOURCE_KEY = "hwt_physics_source"        # on a volume: the name of the water it was made from
VOLUME_ID_KEY = "hwt_physics_source_id"  # on a volume: the water's id (survives renaming the water)
WATER_ID_KEY = "hwt_water_id"            # on a water surface: its id
MARK_ATTR = "hwt_physics"       # FACE int attribute on the water mesh: 1 = flowing, 2 = still, 3 = no physics
PHYSICS_MESH_TYPE = "_connected_geometry_mesh_type_water_surface"


# ----------------------------------------------------------------------------
# planning (numpy only)
# ----------------------------------------------------------------------------

class Settings:
    length = 0.0           # box length along the flow; 0 = automatic (about twice the water's width)
    bank = 2.0             # how far the sides reach past the water's edge into the banks
    overlap = 1.0          # extra length at each end (bends add more)
    top = 0.01             # top of the box above the water surface
    bed = 1.0              # bottom of the box below the lowest terrain under it
    depth = 10.0           # bottom below the water where no terrain is found
    slope_min = math.radians(5.0)   # steeper water than this tilts the H3 current down the slope
    max_gap = 0.5          # split a box where its top would sit higher than this above the water
    max_lines = 4          # sloped faces the top may use (a convex top can only bend downward)
    current = True         # unmarked faces flow (False: still water)
    max_volumes = 16       # hard cap per water mesh (Bungie's Valhalla river uses 14)
    max_turn = math.radians(30.0)   # a merged volume's pieces may flow this far apart at most
    max_false = 0.1        # at most this share of a volume's footprint may be land below its top
    piece = 1.0            # starting pieces are about this many local widths long (then merged)
    roof_tol = 0.05        # the roof uses as few sloped faces as fit within this of the water's profile
    max_low = 0.01         # share of a footprint that may be over much lower (or no-physics) water

    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


def _components(tri_idx, tris):
    """Split triangles (indices into tris [T,3] vertex ids) into connected pieces."""
    parent = {}

    def find(a):
        while parent.setdefault(a, a) != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a
    for t in tri_idx:
        a, b, c = (int(v) for v in tris[t])
        ra, rb, rc = find(a), find(b), find(c)
        parent[rb] = ra
        parent[find(rc)] = find(ra)
    groups = {}
    for t in tri_idx:
        groups.setdefault(find(int(tris[t][0])), []).append(int(t))
    return list(groups.values())


def _flow_dirs(world_tri, uv_tri, axis):
    e = np.stack([world_tri[:, 1] - world_tri[:, 0], world_tri[:, 2] - world_tri[:, 0]], axis=2)
    t = np.stack([uv_tri[:, 1] - uv_tri[:, 0], uv_tri[:, 2] - uv_tri[:, 0]], axis=2)
    det = t[:, 0, 0] * t[:, 1, 1] - t[:, 0, 1] * t[:, 1, 0]
    ok = np.abs(det) > 1e-12
    inv = np.zeros_like(t)
    inv[ok, 0, 0] = t[ok, 1, 1] / det[ok]
    inv[ok, 0, 1] = -t[ok, 0, 1] / det[ok]
    inv[ok, 1, 0] = -t[ok, 1, 0] / det[ok]
    inv[ok, 1, 1] = t[ok, 0, 0] / det[ok]
    j = np.einsum("nij,njk->nik", e, inv)           # dP/du, dP/dv per triangle (world)
    col = 1 if axis in ("+V", "-V") else 0
    sign = -1.0 if axis.startswith("-") else 1.0
    return j[:, :, col] * sign, ok                    # world displacement per unit of the flow coordinate


def plan(verts, tris, uv, axis="+U", st=None, labels=None, ground=None, report=None):
    """verts [V,3] world, tris [T,3] vertex ids, uv [T,3,2] UV0 per corner (or None), axis the
    flowing water's direction in UV0: '+U'/'-U'/'+V'/'-V'.
    labels [T]: per-triangle marks, 0 = unmarked (follows st.current), 1 = flow, 2 = still.
    ground(xy [N,2], z_start [N]) -> terrain z [N] (nan = none): lets merging see land a volume
    would cover below its top.  report: list that receives notes.

    Few volumes: the water is cut into small pieces (about a width long), then neighbouring pieces
    are merged greedily, always the merge that adds the least box, as long as the merged volume
    still fits the water (its pieces flow within max_turn of each other, its top stays within
    max_gap of the water, little land sits below its top); then, while there are more than
    max_volumes, the least-bad merges are forced.  Flowing and still water never share a volume.

    -> list of boxes: dict(origin [2], dir [2] (flow, unit), side [2], s0, s1, t0, t1 (extent along
    dir / side from origin), lines [K,2] (top z = min over lines of slope * s + intercept), current
    (bool), pitch (radians, downhill tilt along the flow), pts [K,3] (the water vertices it covers))."""
    st = st or Settings()
    report = report if report is not None else []
    verts = np.asarray(verts, dtype=np.float64)
    tris = np.asarray(tris, dtype=np.int64)
    if len(tris) == 0:
        return []
    world_tri = verts[tris]
    e1 = world_tri[:, 1, :2] - world_tri[:, 0, :2]
    e2 = world_tri[:, 2, :2] - world_tri[:, 0, :2]
    area = 0.5 * np.abs(e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0])
    labels = np.zeros(len(tris), dtype=np.int64) if labels is None else np.asarray(labels, dtype=np.int64)
    flowing = (labels == 1) | ((labels == 0) & bool(st.current))
    use = labels != 3                                   # 3 = marked "no physics"
    has_uv = uv is not None and axis not in (None, "NONE")
    if has_uv:
        uv = np.asarray(uv, dtype=np.float64)
        flow, ok = _flow_dirs(world_tri, uv, axis)
        speed = np.linalg.norm(flow[:, :2], axis=1)
        good = ok & (speed > 1e-9)
        scale = float(np.median(speed[good])) if good.any() else 1.0
        col = 1 if axis in ("+V", "-V") else 0
        sign = -1.0 if axis.startswith("-") else 1.0
        along = uv.mean(axis=1)[:, col] * sign * scale    # world distance along the flow
    else:
        if flowing.any():
            report.append("no UV0 to read the flow from: all still water")
        flowing[:] = False
        xy = verts[np.unique(tris)][:, :2]
        c = xy - xy.mean(0)
        w, vecs = np.linalg.eigh(c.T @ c)
        main = vecs[:, int(np.argmax(w))]
        flow = np.tile(np.array([main[0], main[1], 0.0]), (len(tris), 1))
        along = world_tri.mean(axis=1)[:, :2] @ main

    # starting length: a guess at the width (2 x area / perimeter); pieces then adapt locally
    e = np.sort(np.concatenate([tris[:, [0, 1]], tris[:, [1, 2]], tris[:, [2, 0]]]), axis=1)
    uniq, counts = np.unique(e, axis=0, return_counts=True)
    border = uniq[counts == 1]
    perim = float(np.linalg.norm(verts[border[:, 0], :2] - verts[border[:, 1], :2], axis=1).sum())
    width = 2.0 * float(area.sum()) / max(perim, 1e-9)
    fixed = float(st.length) > 0.0
    st.auto = not fixed
    length = float(st.length) if fixed else max(2.0 * width, 1e-3)

    pieces = []
    for mode in (True, False):
        sel_mask = (flowing == mode) & use
        if not sel_mask.any():
            continue
        pieces += _cut(verts, tris, along, length, flow, area, not mode, st, np.nonzero(sel_mask)[0])
    if not pieces:
        return []
    grid = _Grid(verts, tris, use, ground, st) if ground is not None else None
    boxes = _merge(verts, tris, flow, area, pieces, st, grid if not fixed else None, report, natural=not fixed)
    _extend_ends(boxes, st)
    if grid is not None:
        stuck = sum(0 if _fix_overhang(b, grid, st) else 1 for b in boxes)
        if stuck:
            report.append("%d volume(s) still reach over lower water (raise Max Volumes for a closer fit)" % stuck)
    return boxes


def _cut(verts, tris, along, length, flow, area, still, st, subset):
    bins = np.floor((along[subset] - along.min()) / length).astype(np.int64)
    boxes = []
    for b in np.unique(bins):
        sel = subset[bins == b]
        for comp in _components(sel, tris):
            _fit_split(verts, tris, np.asarray(comp, dtype=np.int64), flow, area, still, st, boxes, 0)
    return boxes


def _fit_split(verts, tris, comp, flow, area, still, st, out, depth):
    """Fit a box; cut it into shorter pieces when it's long for its width (automatic length), or
    where its top would sit too high above the water (a drop inside it)."""
    box = _fit(verts, tris, comp, flow, area, still, st)
    if box is None:
        return
    span = box["s1"] - box["s0"]
    local_w = float(area[comp].sum()) / max(span, 1e-9)       # the piece's own width (bends don't inflate it)
    target = max(float(getattr(st, "piece", 1.0)), 0.25) * local_w
    if getattr(st, "auto", False) and span > 1.25 * target and depth < 10 and len(comp) >= 4:
        k = int(math.ceil(span / target))
        cs = (verts[tris[comp]].mean(axis=1)[:, :2] - box["origin"]) @ box["dir"]
        edges = np.linspace(box["s0"], box["s1"], k + 1)
        idx = np.clip(np.searchsorted(edges, cs, side="right") - 1, 0, k - 1)
        if len(np.unique(idx)) > 1:
            for j in np.unique(idx):
                for sub in _components(comp[idx == j], tris):
                    _fit_split(verts, tris, np.asarray(sub, dtype=np.int64), flow, area, still, st, out, depth + 1)
            return
    if box["gap"] > st.max_gap and depth < 14 and len(comp) >= 2:
        # cut at the worst spot; a triangle goes upstream if any corner is upstream of the cut, so
        # the high water that props the roof up ends up on one side only
        vs = (verts[tris[comp]][:, :, :2] - box["origin"]) @ box["dir"]
        cut = box["gap_s"]
        lo_side = vs.min(axis=1) <= cut
        hi_side = vs.max(axis=1) > cut
        a, b = comp[lo_side], comp[~lo_side]
        if not len(a) or not len(b):
            a, b = comp[~hi_side], comp[hi_side]
        if len(a) and len(b):
            for part in (a, b):
                for sub in _components(part, tris):
                    _fit_split(verts, tris, np.asarray(sub, dtype=np.int64), flow, area, still, st, out, depth + 1)
            return
    box["tris"] = comp
    box["still"] = still
    out.append(box)


class _Grid:
    """Terrain heights and the water over a regular grid around the water, so merging can check
    quickly what a volume would hold below its top: dry land, much lower water (past a drop), or
    water marked no-physics."""

    def __init__(self, verts, tris, use, ground, st, max_cells=400):
        pad = st.bank + st.overlap + 2.0
        lo = verts[:, :2].min(0) - pad
        hi = verts[:, :2].max(0) + pad
        h = max(float((hi - lo).max()) / max_cells, 1e-3)
        nx = int(math.ceil((hi[0] - lo[0]) / h)) + 1
        ny = int(math.ceil((hi[1] - lo[1]) / h)) + 1
        X, Y = np.meshgrid(lo[0] + np.arange(nx) * h, lo[1] + np.arange(ny) * h)
        xy = np.stack([X.ravel(), Y.ravel()], axis=1)
        start = float(verts[:, 2].max()) + max(1.0, st.max_gap) + st.top
        self.ground = np.asarray(ground(xy, np.full(len(xy), start)), dtype=np.float64).reshape(ny, nx)
        self.lo, self.h, self.nx, self.ny = lo, h, nx, ny
        self.water = np.full((ny, nx), -np.inf)
        self.nophys = np.zeros((ny, nx), dtype=bool)
        for t in range(len(tris)):
            self._raster(verts[tris[t]], lo, h, nx, ny, nophys=not use[t])
        self.cell = h * h

    def _raster(self, tri, lo, h, nx, ny, nophys=False):
        p = tri[:, :2]
        i0 = max(int(math.floor((p[:, 0].min() - lo[0]) / h)), 0)
        i1 = min(int(math.ceil((p[:, 0].max() - lo[0]) / h)), nx - 1)
        j0 = max(int(math.floor((p[:, 1].min() - lo[1]) / h)), 0)
        j1 = min(int(math.ceil((p[:, 1].max() - lo[1]) / h)), ny - 1)
        if i1 < i0 or j1 < j0:
            return
        X, Y = np.meshgrid(lo[0] + np.arange(i0, i1 + 1) * h, lo[1] + np.arange(j0, j1 + 1) * h)
        a, b, c = p
        d = (b[1] - c[1]) * (a[0] - c[0]) + (c[0] - b[0]) * (a[1] - c[1])
        if abs(d) < 1e-12:
            return
        w0 = ((b[1] - c[1]) * (X - c[0]) + (c[0] - b[0]) * (Y - c[1])) / d
        w1 = ((c[1] - a[1]) * (X - c[0]) + (a[0] - c[0]) * (Y - c[1])) / d
        w2 = 1.0 - w0 - w1
        inside = (w0 >= -1e-9) & (w1 >= -1e-9) & (w2 >= -1e-9)
        z = w0 * tri[0, 2] + w1 * tri[1, 2] + w2 * tri[2, 2]
        sub = self.water[j0:j1 + 1, i0:i1 + 1]
        sub[inside] = np.maximum(sub[inside], z[inside])
        if nophys:
            self.nophys[j0:j1 + 1, i0:i1 + 1] |= inside

    def cells(self, box, st):
        """Grid cells under the box: dict(S, T (box coords), top, low (bad: much lower or no-physics
        water; z = the height the roof must stay under), dry (land below the top), inside)."""
        c = corners(box)
        i0 = max(int(math.floor((c[:, 0].min() - self.lo[0]) / self.h)), 0)
        i1 = min(int(math.ceil((c[:, 0].max() - self.lo[0]) / self.h)), self.nx - 1)
        j0 = max(int(math.floor((c[:, 1].min() - self.lo[1]) / self.h)), 0)
        j1 = min(int(math.ceil((c[:, 1].max() - self.lo[1]) / self.h)), self.ny - 1)
        if i1 < i0 or j1 < j0:
            return None
        X, Y = np.meshgrid(self.lo[0] + np.arange(i0, i1 + 1) * self.h, self.lo[1] + np.arange(j0, j1 + 1) * self.h)
        rx, ry = X - box["origin"][0], Y - box["origin"][1]
        S = rx * box["dir"][0] + ry * box["dir"][1]
        T = rx * box["side"][0] + ry * box["side"][1]
        inside = (S >= box["s0"]) & (S <= box["s1"]) & (T >= box["t0"]) & (T <= box["t1"])
        ln = box["lines"]
        top = np.min(ln[:, 0][None, None, :] * S[..., None] + ln[:, 1][None, None, :], axis=2)
        g = self.ground[j0:j1 + 1, i0:i1 + 1]
        w = self.water[j0:j1 + 1, i0:i1 + 1]
        np_ = self.nophys[j0:j1 + 1, i0:i1 + 1]
        wet = np.isfinite(w)
        low = inside & ((wet & (w < top - st.max_gap - st.top)) | np_)
        dry = inside & ~wet & np.isfinite(g) & (g < top - st.top - 0.05)
        # height the roof would have to come down to for each bad cell
        limit = np.where(np_, w - 0.05, np.where(wet, w + st.top, g + st.top))
        return dict(S=S, T=T, top=top, low=low, dry=dry, inside=inside, limit=limit)

    def false_share(self, box, st):
        """-> (share of the footprint that is land below the top, share over much lower or
        no-physics water)."""
        c = self.cells(box, st)
        if c is None or not c["inside"].any():
            return 0.0, 0.0
        n = float(c["inside"].sum())
        return float(c["dry"].sum()) / n, float(c["low"].sum()) / n


def _fix_overhang(box, grid, st):
    """Pull a volume back where it hangs over much lower water, land below the water, or
    no-physics water: trim its extended ends back toward its own water, then bend its roof down
    over what's left past its own water (like Bungie's drop volumes), then trim its sides.
    -> True when nothing bad is left under it."""
    pts = box["pts"]
    rel = pts[:, :2] - box["origin"]
    ps, pt = rel @ box["dir"], rel @ box["side"]
    own = (float(ps.min()), float(ps.max()), float(pt.min()), float(pt.max()))
    margin = grid.h

    def bad(c, with_dry=True):
        return (c["low"] | c["dry"]) if with_dry else c["low"]

    for _ in range(2):
        c = grid.cells(box, st)
        if c is None:
            return True
        b = bad(c)
        if not b.any():
            return True
        S, T = c["S"][b], c["T"][b]
        # 1) ends: past the volume's own water, pull the end back
        down = S > own[1]
        if down.any():
            box["s1"] = max(own[1], float(S[down].min()) - margin)
        up = S < own[0]
        if up.any():
            box["s0"] = min(own[0], float(S[up].max()) + margin)
    c = grid.cells(box, st)
    if c is None:
        return True
    b = bad(c)
    if b.any():
        # 2) the roof: a sloped face over each end that stays on/above all of the volume's own water
        #    but comes down under the bad cells
        S, lim = c["S"][b], c["limit"][b]
        zs = pts[:, 2]
        new = []
        for sel, sign in ((S > (own[0] + own[1]) * 0.5, -1.0), (S <= (own[0] + own[1]) * 0.5, 1.0)):
            if not sel.any():
                continue
            best = None
            for m in sign * np.geomspace(1e-3, 50.0, 160):
                cc = float(np.max(zs + st.top - m * ps))      # lowest line still over the own water
                if np.all(m * S[sel] + cc <= lim[sel] + 1e-6):
                    best = (m, cc)
                    break
            if best is not None:
                new.append(best)
        if new:
            box["lines"] = np.vstack([box["lines"], np.array(new)])
    c = grid.cells(box, st)
    b = bad(c) if c is not None else None
    if b is not None and b.any():
        # 3) sides: lower water or low land beside the volume, pull that side in (not past its own water)
        T = c["T"][b]
        left, right = T > own[3], T < own[2]
        if left.any():
            box["t1"] = max(own[3], float(T[left].min()) - margin)
        if right.any():
            box["t0"] = min(own[2], float(T[right].max()) + margin)
        c = grid.cells(box, st)
    return c is None or not bad(c, with_dry=False).any()


def _merge(verts, tris, flow, area, pieces, st, grid, report, natural=True):
    """Greedy merging of neighbouring pieces into as few volumes as the quality limits allow,
    then forced down to max_volumes."""
    groups = {i: dict(box=b, members=[i]) for i, b in enumerate(pieces)}
    owner = {}
    for i, b in enumerate(pieces):
        for v in np.unique(tris[b["tris"]]):
            owner.setdefault(int(v), set()).add(i)
    nbr = {i: set() for i in groups}
    for ps in owner.values():
        for a in ps:
            nbr[a] |= ps - {a}

    def footprint(b):
        return (b["s1"] - b["s0"]) * (b["t1"] - b["t0"])

    def union(i, j):
        gi, gj = groups[i], groups[j]
        if gi["box"]["still"] != gj["box"]["still"]:
            return None
        comp = np.concatenate([pieces[m]["tris"] for m in gi["members"] + gj["members"]])
        box = _fit(verts, tris, comp, flow, area, gi["box"]["still"], st)
        if box is None:
            return None
        box["tris"], box["still"] = comp, gi["box"]["still"]
        turn = 0.0
        if not box["still"]:
            for m in gi["members"] + gj["members"]:
                d = pieces[m]["dir"]
                turn = max(turn, math.acos(float(np.clip(np.dot(d, box["dir"]), -1.0, 1.0))))
        dry, low = grid.false_share(box, st) if grid is not None else (0.0, 0.0)
        bad = max(turn / max(st.max_turn, 1e-6), box["gap"] / max(st.max_gap, 1e-6),
                  dry / max(st.max_false, 1e-6), low / max(st.max_low, 1e-6))
        waste = footprint(box) - footprint(gi["box"]) - footprint(gj["box"])
        return dict(box=box, bad=bad, waste=waste)

    cache = {}

    def candidate(i, j):
        key = (min(i, j), max(i, j))
        if key not in cache:
            cache[key] = union(*key)
        return cache[key]

    def step(forced):
        best, best_key = None, None
        for i in groups:
            for j in nbr[i]:
                if j <= i or j not in groups:
                    continue
                c = candidate(i, j)
                if c is None or (not forced and c["bad"] > 1.0):
                    continue
                score = (c["bad"], c["waste"]) if forced else (c["waste"], c["bad"])
                if best is None or score < best:
                    best, best_key = score, (i, j)
        if best_key is None:
            return False
        i, j = best_key
        c = cache[best_key]
        groups[i] = dict(box=c["box"], members=groups[i]["members"] + groups[j]["members"])
        del groups[j]
        nbr[i] = (nbr[i] | nbr[j]) - {i, j}
        for k in nbr[j]:
            if k in nbr:
                nbr[k].discard(j)
                if k != i:
                    nbr[k].add(i)
        del nbr[j]
        for key in [k for k in cache if i in k or j in k]:
            del cache[key]
        return True

    while natural and step(False):
        pass
    natural = len(groups)
    forced = 0
    while len(groups) > max(1, int(st.max_volumes)) and step(True):
        forced += 1
    if forced:
        report.append("%d volumes would follow the water closely; merged down to %d (raise Max Volumes "
                      "for a closer fit)" % (natural, len(groups)))
    if len(groups) > int(st.max_volumes):
        report.append("%d separate pieces of water: %d volumes (more than Max Volumes)" % (len(groups), len(groups)))
    return [g["box"] for g in groups.values()]


def _fit(verts, tris, comp, flow, area, still, st):
    w = area[comp][:, None]
    f = (flow[comp, :2] * w).sum(0)
    fl = np.linalg.norm(f)
    current = (not still) and fl > 1e-9
    if fl > 1e-9:
        d = f / fl
    else:
        xy = verts[np.unique(tris[comp])][:, :2]
        c = xy - xy.mean(0)
        ev, vecs = np.linalg.eigh(c.T @ c)
        d = vecs[:, int(np.argmax(ev))]
    side = np.array([-d[1], d[0]])
    pts = verts[np.unique(tris[comp])]
    origin = pts[:, :2].mean(0)
    rel = pts[:, :2] - origin
    s = rel @ d
    t = rel @ side
    if s.max() - s.min() < 1e-6 and t.max() - t.min() < 1e-6:
        return None
    # top: the lowest convex roof over the water along the flow: its upper concave envelope, kept to
    # a few sloped faces (each face's line lies on or above every water vertex)
    z = pts[:, 2]
    lines = _roof(s, z, st.max_lines, getattr(st, "roof_tol", 0.05))
    roof = np.min(lines[:, 0][None, :] * s[:, None] + lines[:, 1][None, :], axis=1)
    gaps = roof - z
    k = int(np.argmax(gaps))
    first, last = float(s.min()), float(s.max())
    zf = float(np.min(lines[:, 0] * first + lines[:, 1]))
    zl = float(np.min(lines[:, 0] * last + lines[:, 1]))
    pitch = math.atan2(zf - zl, max(last - first, 1e-9))   # positive: the water drops along the flow
    lines = lines + np.array([0.0, st.top])
    return dict(origin=origin, dir=d, side=side, s0=first, s1=last,
                t0=float(t.min()) - st.bank, t1=float(t.max()) + st.bank,
                lines=lines, current=bool(current), pitch=pitch, pts=pts, zmin=float(z.min()),
                gap=float(gaps[k]), gap_s=float(s[k]))


def _roof(s, z, max_lines, tol=0.05):
    """-> lines [K,2] (slope, intercept): a roof over the (s, z) points made of as few supporting
    lines of their upper concave hull as stay within tol of the hull (at most max_lines); the min
    over them covers every point.  Flat water gets one line (a plain 8-vertex box)."""
    order = np.lexsort((-z, s))
    ss, zz = s[order], z[order]
    keep = np.concatenate([[True], np.diff(ss) > 1e-9])   # highest point per s
    ss, zz = ss[keep], zz[keep]
    if len(ss) == 1:
        return np.array([[0.0, float(zz[0])]])
    hull = []
    for p in zip(ss, zz):
        while len(hull) >= 2:
            (x1, y1), (x2, y2) = hull[-2], hull[-1]
            if (x2 - x1) * (p[1] - y1) - (y2 - y1) * (p[0] - x1) >= 0:   # not a right turn: drop the middle
                hull.pop()
            else:
                break
        hull.append(p)
    segs = []
    for (x1, y1), (x2, y2) in zip(hull[:-1], hull[1:]):
        m = (y2 - y1) / (x2 - x1)
        segs.append((x2 - x1, m, y1 - m * x1))
    cand = np.array([(m, c) for _l, m, c in segs], dtype=np.float64)
    hx = np.array([p[0] for p in hull])
    hz = np.array([p[1] for p in hull])
    # drop lines one at a time, always the one whose loss raises the roof least, while the roof
    # stays within tol of the hull; keep dropping past tol only to get down to max_lines
    keep_idx = list(range(len(cand)))
    vals = cand[:, 0][None, :] * hx[:, None] + cand[:, 1][None, :]      # [hull points, lines]
    while len(keep_idx) > 1:
        best = None
        for k in range(len(keep_idx)):
            rest = keep_idx[:k] + keep_idx[k + 1:]
            ex = float(np.max(vals[:, rest].min(axis=1) - hz))
            if best is None or ex < best[0]:
                best = (ex, k)
        if best[0] > tol and len(keep_idx) <= int(max_lines):
            break
        keep_idx.pop(best[1])
    return cand[keep_idx]


def _extend_ends(boxes, st):
    """Overlap each box with its neighbours upstream / downstream; on a bend the outer bank needs
    more, so add half the width times tan(half the turn)."""
    for i, b in enumerate(boxes):
        width = b["t1"] - b["t0"]
        ext = {0: st.overlap, 1: st.overlap}
        for j, o in enumerate(boxes):
            if j == i:
                continue
            rel = o["origin"] - b["origin"]
            dist = float(np.linalg.norm(rel))
            reach = (b["s1"] - b["s0"] + o["s1"] - o["s0"]) * 0.6 + 0.25 * width
            if dist > reach or dist < 1e-9 or abs(float(np.dot(rel / dist, b["dir"]))) < 0.5:
                continue   # not the next piece up or down the stream
            turn = math.acos(float(np.clip(np.dot(b["dir"], o["dir"]), -1.0, 1.0)))
            extra = 0.5 * width * math.tan(min(turn, math.radians(70.0)) * 0.5)
            end = 1 if np.dot(rel, b["dir"]) > 0 else 0
            ext[end] = max(ext[end], st.overlap + extra)
        b["s0"] -= ext[0]
        b["s1"] += ext[1]


def corners(box):
    """The box's 4 footprint corners (world xy) in order s0t0, s1t0, s1t1, s0t1."""
    o, d, n = box["origin"], box["dir"], box["side"]
    return np.array([o + d * s + n * t for s, t in
                     ((box["s0"], box["t0"]), (box["s1"], box["t0"]), (box["s1"], box["t1"]), (box["s0"], box["t1"]))])


def top_z(box, s):
    ln = box["lines"]
    return float(np.min(ln[:, 0] * s + ln[:, 1]))


def top_profile(box):
    """-> [(s, z)] corners of the roof along the box, from s0 to s1."""
    ln = box["lines"]
    s0, s1 = box["s0"], box["s1"]
    xs = {s0, s1}
    for i in range(len(ln)):
        for j in range(i + 1, len(ln)):
            dm = ln[i, 0] - ln[j, 0]
            if abs(dm) < 1e-12:
                continue
            x = (ln[j, 1] - ln[i, 1]) / dm
            if s0 < x < s1 and abs(top_z(box, x) - (ln[i, 0] * x + ln[i, 1])) < 1e-6:
                xs.add(float(x))   # a corner of the roof (both lines are the lowest here)
    xs = sorted(xs)
    out = []
    for x in xs:
        if out and x - out[-1][0] < 1e-4:
            continue
        out.append((x, top_z(box, x)))
    return out


def sample_points(box, spacing=2.0, n_min=5, n_max=40):
    """World xy points spread over the box footprint, about `spacing` apart (for finding the
    terrain under it; dense enough not to miss a deep spot)."""
    ns = int(np.clip(math.ceil((box["s1"] - box["s0"]) / spacing) + 1, n_min, n_max))
    nt = int(np.clip(math.ceil((box["t1"] - box["t0"]) / spacing) + 1, n_min, n_max))
    ss = np.linspace(box["s0"], box["s1"], ns)
    tt = np.linspace(box["t0"], box["t1"], nt)
    S, T = np.meshgrid(ss, tt, indexing="ij")
    xy = box["origin"] + S.reshape(-1, 1) * box["dir"] + T.reshape(-1, 1) * box["side"]
    return xy, S.reshape(-1)


def set_bottom(box, ground, st):
    """ground: terrain heights under the footprint (nan = nothing found)."""
    g = np.asarray(ground, dtype=np.float64)
    g = g[np.isfinite(g)]
    low = min(float(g.min()) if g.size else box["zmin"] - st.depth, box["zmin"])
    box["bottom"] = low - st.bed
    box["ground_hits"] = int(g.size)
    return box


def box_mesh(box):
    """-> (verts world, faces) of the convex volume: vertical sides, flat bottom, a roof following the
    water along the flow (flat, or bending down over drops)."""
    o, d, n = box["origin"], box["dir"], box["side"]
    t0, t1, bottom = box["t0"], box["t1"], box["bottom"]
    prof = top_profile(box)
    lift = 0.05 * max(1.0, abs(bottom))

    def at(s_, t_, z_):
        p = o + d * s_ + n * t_
        return (float(p[0]), float(p[1]), float(z_))
    s0, s1 = prof[0][0], prof[-1][0]
    v = [at(s0, t0, bottom), at(s1, t0, bottom), at(s1, t1, bottom), at(s0, t1, bottom)]
    top0, top1 = [], []
    for s_, z_ in prof:
        z_ = max(z_, bottom + lift)
        top0.append(len(v)); v.append(at(s_, t0, z_))
        top1.append(len(v)); v.append(at(s_, t1, z_))
    faces = [(0, 3, 2, 1)]                                        # bottom
    for k in range(len(prof) - 1):                                # roof
        faces.append((top0[k], top0[k + 1], top1[k + 1], top1[k]))
    faces.append(tuple([0, 1] + top0[::-1]))                      # right side (t0)
    faces.append(tuple([2, 3] + top1))                            # left side (t1)
    faces.append((3, 0, top0[0], top1[0]))                        # upstream end
    faces.append((1, 2, top1[-1], top0[-1]))                      # downstream end
    return np.array(v, dtype=np.float64), faces


def is_convex(v, faces, tol=1e-6):
    v = np.asarray(v, dtype=np.float64)
    centre = v.mean(0)
    for f in faces:
        p = v[list(f)]
        n = np.cross(p[1] - p[0], p[2] - p[0])
        ln = np.linalg.norm(n)
        if ln < 1e-12:
            return False
        n /= ln
        if np.dot(centre - p[0], n) > 0:   # normals must point outwards
            n = -n
        if np.any((v - p[0]) @ n > tol * max(1.0, np.abs(v).max())):
            return False
    return True


# ----------------------------------------------------------------------------
# currents (Foundry's conventions)
# ----------------------------------------------------------------------------

FORWARD = {"x": (1.0, 0.0), "x-": (-1.0, 0.0), "y": (0.0, 1.0), "y-": (0.0, -1.0)}


def forward_axes(forward):
    f = np.array(FORWARD.get(str(forward), (1.0, 0.0)))
    left = np.array([-f[1], f[0]])      # up x forward
    return f, left


def reach_flow_angle(d, forward):
    """Foundry's water_volume_flow_direction: angle from the scene's forward axis, counter-clockwise
    around up (as Foundry's importer computes it)."""
    f, _left = forward_axes(forward)
    return math.atan2(f[0] * d[1] - f[1] * d[0], float(np.dot(f, d)))


def h3_current(d, pitch, forward, slope_min):
    """H3/ODST current: unit vector in game axes (X forward, Y left, Z up) and its angle.  Water that
    drops faster than slope_min tilts the current down the slope, as Bungie's volumes do."""
    f, left = forward_axes(forward)
    tilt = pitch if pitch > slope_min else 0.0
    h = math.cos(tilt)
    vec = (float(np.dot(d, f)) * h, float(np.dot(d, left)) * h, -math.sin(tilt))
    return vec, tilt


# ----------------------------------------------------------------------------
# Blender side
# ----------------------------------------------------------------------------

def is_physics_volume(o):
    try:
        if o.get(SOURCE_KEY):
            return True
        return o.type == "MESH" and str(o.nwo.water_type) == "PHYSICS" and \
            "water_surface" in str(o.nwo.mesh_type).lower()
    except Exception:  # noqa: BLE001
        return False


def water_mesh_data(context, obj):
    """World verts, triangles and UV0 corners of an object's evaluated mesh (UV0 = first UV map)."""
    dg = context.evaluated_depsgraph_get()
    oe = obj.evaluated_get(dg)
    me = oe.to_mesh()
    try:
        me.calc_loop_triangles()
        nv, nt = len(me.vertices), len(me.loop_triangles)
        co = np.empty(nv * 3)
        me.vertices.foreach_get("co", co)
        mw = np.array(obj.matrix_world)
        co = co.reshape(-1, 3) @ mw[:3, :3].T + mw[:3, 3]
        tv = np.empty(nt * 3, dtype=np.int64)
        me.loop_triangles.foreach_get("vertices", tv)
        tl = np.empty(nt * 3, dtype=np.int64)
        me.loop_triangles.foreach_get("loops", tl)
        labels = np.zeros(nt, dtype=np.int64)
        att = me.attributes.get(MARK_ATTR)
        if att is not None and att.domain == "FACE" and len(me.polygons):
            vals = np.zeros(len(me.polygons), dtype=np.int64)
            att.data.foreach_get("value", vals)
            poly = np.empty(nt, dtype=np.int64)
            me.loop_triangles.foreach_get("polygon_index", poly)
            labels = vals[poly]
        uvl = me.uv_layers[0] if len(me.uv_layers) else None
        if uvl is not None:
            uvs = np.empty(len(me.loops) * 2)
            uvl.uv.foreach_get("vector", uvs)
            uv = uvs.reshape(-1, 2)[tl].reshape(-1, 3, 2)
        else:
            uv = None
        return co, tv.reshape(-1, 3), uv, labels
    finally:
        oe.to_mesh_clear()


class Terrain:
    """Downward rays against the meshes under the water (not water, not other volumes)."""

    def __init__(self, context, waters, collection=None, pad=50.0):
        from mathutils.bvhtree import BVHTree
        from . import water
        self.bvh = None
        lo = np.min([water._world_bounds(o)[0] for o in waters], axis=0) - pad
        hi = np.max([water._world_bounds(o)[1] for o in waters], axis=0) + pad
        names = {o.name for o in waters}
        objs = list(collection.all_objects) if collection is not None else \
            [o for o in context.view_layer.objects if o.visible_get()]
        dg = context.evaluated_depsgraph_get()
        verts, tris, off = [], [], 0
        for o in objs:
            if o.type != "MESH" or o.name in names or is_physics_volume(o) or water.is_water_object(o):
                continue
            mt = water._mesh_type(o)
            if any(k in mt for k in water._SKIP_MESH_TYPES):
                continue
            olo, ohi = water._world_bounds(o)
            if np.any(ohi[:2] < lo[:2]) or np.any(olo[:2] > hi[:2]):
                continue
            oe = o.evaluated_get(dg)
            me = oe.to_mesh()
            try:
                me.calc_loop_triangles()
                nv, nt = len(me.vertices), len(me.loop_triangles)
                if not nt:
                    continue
                co = np.empty(nv * 3)
                me.vertices.foreach_get("co", co)
                mw = np.array(o.matrix_world)
                co = co.reshape(-1, 3) @ mw[:3, :3].T + mw[:3, 3]
                tv = np.empty(nt * 3, dtype=np.int64)
                me.loop_triangles.foreach_get("vertices", tv)
                verts.append(co)
                tris.append(tv.reshape(-1, 3) + off)
                off += nv
            finally:
                oe.to_mesh_clear()
        self.count = len(verts)
        if verts:
            self.bvh = BVHTree.FromPolygons(np.concatenate(verts).tolist(), np.concatenate(tris).tolist(),
                                            all_triangles=True)

    def heights(self, xy, z_start):
        """First surface below each point, starting at z_start (so bridges above are skipped)."""
        from mathutils import Vector
        out = np.full(len(xy), np.nan)
        if self.bvh is None:
            return out
        down = Vector((0.0, 0.0, -1.0))
        for i in range(len(xy)):
            hit = self.bvh.ray_cast(Vector((float(xy[i, 0]), float(xy[i, 1]), float(z_start[i]))), down)
            if hit[0] is not None:
                out[i] = hit[0].z
        return out


def _scene_forward(context):
    try:
        return str(context.scene.nwo.forward_direction)
    except Exception:  # noqa: BLE001
        return "y"


def _direction_material():
    """Foundry's 'WaterDirection' material (what its importer gives water physics), if available."""
    import bpy
    m = bpy.data.materials.get("WaterDirection")
    if m is not None:
        return m
    from ..texture_paint import prefs
    u = prefs._foundry_utils()
    res = getattr(u, "MATERIAL_RESOURCES", None) if u is not None else None
    if not res:
        return None
    import os
    path = os.path.join(str(res), "shared_nodes.blend")
    if not os.path.isfile(path):
        return None
    try:
        with bpy.data.libraries.load(path, link=False) as (_src, dst):
            dst.materials = ["WaterDirection"]
        return bpy.data.materials.get("WaterDirection")
    except Exception:  # noqa: BLE001
        return None


TYPE_WARNING = "Change Water Type to Surface for automatic physics generation"


def blocks_generation(o):
    """Water whose Foundry Water Type is Both or Physics already acts as physics itself, so volumes
    aren't generated for it."""
    try:
        return str(o.nwo.water_type) in {"BOTH", "PHYSICS"}
    except Exception:  # noqa: BLE001
        return False


def physics_collection(context, water_obj):
    """The collection the volumes go in: '<water>_physics', made next to the water if it's missing."""
    import bpy
    name = "%s_physics" % water_obj.name
    coll = bpy.data.collections.get(name)
    if coll is None:
        coll = bpy.data.collections.new(name)
    scene_root = context.scene.collection
    linked = coll in scene_root.children_recursive
    if not linked:
        parents = [c for c in water_obj.users_collection if c is not coll]
        parent = parents[0] if parents else scene_root
        if parent is not scene_root and parent not in scene_root.children_recursive:
            parent = scene_root
        parent.children.link(coll)
    return coll


def _objects_with_id(uid):
    import bpy
    return [o for o in bpy.data.objects if o.get(WATER_ID_KEY) == uid] if uid else []


def all_volumes():
    """Every generated physics volume in the file, and how many objects carry each water id:
    one pass over the file's objects, for volumes_of."""
    import bpy
    vols, ids = [], {}
    for o in bpy.data.objects:
        if o.get(SOURCE_KEY):
            vols.append(o)
        uid = o.get(WATER_ID_KEY)
        if uid:
            ids[uid] = ids.get(uid, 0) + 1
    return vols, ids


def _belongs(vol, water, uid, shared):
    vid = vol.get(VOLUME_ID_KEY)
    if vid:
        # a duplicated water shares its original's id until it generates its own volumes
        return vid == uid and (not shared or vol.get(SOURCE_KEY) == water.name)
    return vol.get(SOURCE_KEY) == water.name        # volumes from before ids were stored


def volumes_of(water, scan=None):
    """The generated physics volumes made from this water surface (scan: an all_volumes() result)."""
    vols, ids = scan if scan is not None else all_volumes()
    uid = water.get(WATER_ID_KEY)
    shared = ids.get(uid, 0) > 1 if uid else False
    return [v for v in vols if _belongs(v, water, uid, shared)]


def volume_source(vol):
    """The water surface a generated volume was made from (found even after the water is renamed), or None."""
    import bpy
    if vol is None or not vol.get(SOURCE_KEY):
        return None
    name = vol.get(SOURCE_KEY)
    cands = _objects_with_id(vol.get(VOLUME_ID_KEY))
    if cands:
        return next((o for o in cands if o.name == name), cands[0])
    return bpy.data.objects.get(name)


def _claim_id(water):
    """Give the water an id of its own (new, or after it was duplicated) for its volumes."""
    import uuid
    uid = water.get(WATER_ID_KEY)
    if not uid or len(_objects_with_id(uid)) > 1:
        uid = uuid.uuid4().hex
        water[WATER_ID_KEY] = uid
    return uid


def remove_volumes(water):
    import bpy
    n = 0
    for o in volumes_of(water):
        me = o.data
        bpy.data.objects.remove(o)
        if me is not None and me.users == 0:
            bpy.data.meshes.remove(me)
        n += 1
    return n


def build_volumes(context, water_obj, s, axis=None):
    """Make (or remake) the physics volumes for one water object. -> (count, notes)."""
    import bpy
    if blocks_generation(water_obj):
        return 0, ["%s: %s" % (water_obj.name, TYPE_WARNING)]
    st = Settings(length=s.phys_length, bank=s.phys_bank, overlap=s.phys_overlap, top=s.phys_top,
                  bed=s.phys_bed, depth=s.phys_depth, slope_min=s.phys_slope_min,
                  max_gap=getattr(s, "phys_max_gap", 0.5), current=bool(s.phys_current),
                  max_volumes=int(getattr(s, "phys_max_volumes", 16)),
                  max_turn=float(getattr(s, "phys_max_turn", math.radians(30.0))),
                  max_false=float(getattr(s, "phys_max_false", 0.1)))
    notes = []
    verts, tris, uv, labels = water_mesh_data(context, water_obj)
    if len(tris) == 0:
        return 0, ["%s has no faces" % water_obj.name]
    axis = axis or "+U"
    terrain = Terrain(context, [water_obj], s.interaction_collection)
    report = []
    boxes = plan(verts, tris, uv, axis, st, labels=labels,
                 ground=terrain.heights if terrain.bvh is not None else None, report=report)
    notes += ["%s: %s" % (water_obj.name, r) for r in report]
    if not boxes:
        return 0, notes + ["%s: nothing to build" % water_obj.name]
    misses = 0
    for b in boxes:
        xy, ss = sample_points(b)
        g = terrain.heights(xy, np.array([top_z(b, x) for x in ss]) + 0.01)
        set_bottom(b, g, st)
        misses += int(b["ground_hits"] == 0)

    removed = remove_volumes(water_obj)
    uid = _claim_id(water_obj)
    forward = _scene_forward(context)
    mat = _direction_material()
    cols = [physics_collection(context, water_obj)]
    made = []
    for i, b in enumerate(boxes):
        v, faces = box_mesh(b)
        centre = np.array([b["origin"][0], b["origin"][1], b["bottom"]])
        ang = math.atan2(b["dir"][1], b["dir"][0])
        rot = np.array([[math.cos(ang), math.sin(ang), 0.0], [-math.sin(ang), math.cos(ang), 0.0], [0, 0, 1.0]])
        local = (v - centre) @ rot.T
        name = "%s_water_physics%02d" % (water_obj.name, i)
        me = bpy.data.meshes.new(name)
        me.from_pydata(local.tolist(), [], faces)
        me.update()
        if mat is not None:
            me.materials.append(mat)
        ob = bpy.data.objects.new(name, me)
        ob.location = tuple(centre)
        ob.rotation_euler = (0.0, 0.0, ang)
        for c in cols:
            c.objects.link(ob)
        ob[SOURCE_KEY] = water_obj.name
        ob[VOLUME_ID_KEY] = uid
        ob.display_type = "WIRE" if s.phys_wire else "SOLID"
        _set_foundry(ob, b, s, forward, notes)
        made.append(ob)
    parts = ["%s: %d physics volume(s)" % (water_obj.name, len(made))]
    if removed:
        parts.append("replaced %d" % removed)
    if terrain.count == 0:
        parts.append("no terrain found: bottoms are %.2g below the water" % st.depth)
    elif misses:
        parts.append("%d had no terrain below (bottom %.2g under the water)" % (misses, st.depth))
    notes.insert(0, ", ".join(parts))
    return len(made), notes


def _set_foundry(ob, b, s, forward, notes):
    try:
        try:
            ob.nwo.mesh_type = PHYSICS_MESH_TYPE
        except Exception:  # noqa: BLE001
            ob.data.nwo.mesh_type = PHYSICS_MESH_TYPE
        ob.nwo.water_type = "PHYSICS"
        current = b["current"]
        ob.nwo.water_volume_flow_direction = reach_flow_angle(b["dir"], forward) if current else 0.0
        ob.nwo.water_volume_flow_velocity = float(s.phys_velocity) if current else 0.0
        if current:
            vec, tilt = h3_current(b["dir"], b["pitch"] if s.phys_slope_current else 0.0, forward, s.phys_slope_min)
        else:
            vec, tilt = (0.0, 0.0, 0.0), 0.0
        ob.nwo.water_volume_direction = vec
        ob.nwo.water_volume_angle = tilt
    except Exception as ex:  # noqa: BLE001
        if not any("Foundry" in n for n in notes):
            notes.append("Foundry settings not set (%s): is Foundry enabled?" % ex)
