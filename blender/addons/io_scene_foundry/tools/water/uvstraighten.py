"""Straighten river UVs: V runs along the flow, U across it. numpy only.

Method (for one connected patch of faces):
1. The two ends of the river are the ends of the patch's longest geodesic path.
2. Two harmonic fields are solved on the mesh with cotangent weights:
     phi  = 0 at one end, 1 at the other, free along the banks
            -> its iso-lines cut straight across the river (flow potential)
     psi  = -1 on one bank, +1 on the other, free at the ends
            -> its iso-lines run along the river (stream lines)
   Together they map the river conformally onto a rectangle, so it can't fold.
3. phi is re-scaled to true distance along the centre line and psi to the true
   local half-width, so texture scale stays close to uniform.
4. The flow axis (+U by default, like Bungie's Valhalla river) points downstream:
   from the higher end of the water surface to the lower, or, if the river is
   flat, toward the end that joins lower water elsewhere in the mesh.
"""

import heapq
import math

import numpy as np


def _edges(tris):
    e = np.concatenate([tris[:, [0, 1]], tris[:, [1, 2]], tris[:, [2, 0]]])
    e.sort(axis=1)
    uniq, inv, counts = np.unique(e, axis=0, return_inverse=True, return_counts=True)
    return uniq, inv.ravel(), counts


def _cotan_weights(p, tris, uniq, inv):
    """Symmetric cotangent weights per unique edge, clamped positive."""
    w = np.zeros(len(uniq))
    for k, (a, b, c) in enumerate(((0, 1, 2), (1, 2, 0), (2, 0, 1))):
        # edge (a,b) is opposite corner c
        pa, pb, pc = p[tris[:, a]], p[tris[:, b]], p[tris[:, c]]
        u, v = pa - pc, pb - pc
        cross = np.linalg.norm(np.cross(u, v), axis=1)
        cot = (u * v).sum(axis=1) / np.maximum(cross, 1e-12)
        np.add.at(w, inv[k * len(tris):(k + 1) * len(tris)], 0.5 * cot)
    floor = max(1e-3 * float(np.median(np.abs(w))) if len(w) else 1e-3, 1e-6)
    return np.maximum(w, floor)


def _laplace_solve(n, ei, ej, w, fixed, values, iters=20000, tol=1e-10):
    """Solve the cotan Laplace equation with Dirichlet values at `fixed` (bool[n]). CG, Jacobi preconditioned."""
    x = np.where(fixed, values, 0.0).astype(np.float64)
    free = ~fixed
    deg = np.zeros(n)
    np.add.at(deg, ei, w)
    np.add.at(deg, ej, w)

    def apply(z):  # (L z) restricted to the free set, with fixed entries zero
        out = deg * z
        np.subtract.at(out, ei, w * z[ej])
        np.subtract.at(out, ej, w * z[ei])
        out[fixed] = 0.0
        return out

    xf = np.where(fixed, x, 0.0)
    b = -apply_fixed(n, ei, ej, w, xf, fixed)
    z0 = np.zeros(n)
    r = b - apply(z0)
    r[fixed] = 0.0
    mdiag = np.where(free, 1.0 / np.maximum(deg, 1e-12), 0.0)
    zr = mdiag * r
    pdir = zr.copy()
    rz = (r * zr).sum()
    sol = z0
    bnorm = math.sqrt((b * b).sum()) or 1.0
    for _ in range(iters):
        ap = apply(pdir)
        denom = (pdir * ap).sum()
        if abs(denom) < 1e-30:
            break
        alpha = rz / denom
        sol = sol + alpha * pdir
        r = r - alpha * ap
        if math.sqrt((r * r).sum()) / bnorm < tol:
            break
        zr = mdiag * r
        rz_new = (r * zr).sum()
        pdir = zr + (rz_new / rz) * pdir
        rz = rz_new
    return np.where(fixed, x, sol)


def apply_fixed(n, ei, ej, w, xf, fixed):
    """Contribution of the fixed values to the free rows: (L xf) on free rows."""
    out = np.zeros(n)
    # row i gets -w * x_j for each neighbour j that is fixed
    np.subtract.at(out, ei, w * xf[ej] * fixed[ej])
    np.subtract.at(out, ej, w * xf[ei] * fixed[ei])
    out[fixed] = 0.0
    return out


def _dijkstra(n, adj, src):
    d = np.full(n, np.inf)
    d[src] = 0.0
    h = [(0.0, src)]
    while h:
        du, u = heapq.heappop(h)
        if du > d[u]:
            continue
        for v, l in adj[u]:
            nd = du + l
            if nd < d[v]:
                d[v] = nd
                heapq.heappush(h, (nd, v))
    return d


def _boundary_loops(uniq, counts):
    """Ordered boundary loops (lists of vertex indices) from boundary edges."""
    bnd = uniq[counts == 1]
    nbr = {}
    for a, b in bnd:
        nbr.setdefault(int(a), []).append(int(b))
        nbr.setdefault(int(b), []).append(int(a))
    seen = set()
    loops = []
    for start in nbr:
        if start in seen:
            continue
        loop = [start]
        seen.add(start)
        prev, cur = None, start
        while True:
            nxt = [v for v in nbr[cur] if v != prev and v not in seen]
            if not nxt:
                break
            prev, cur = cur, nxt[0]
            loop.append(cur)
            seen.add(cur)
        loops.append(loop)
    return loops


def _end_segment(p, loop, i0, dist, width):
    """Boundary vertices forming the river end around loop[i0].

    Walks the boundary both ways from the end point while it runs across the
    river; stops where it turns to run along the flow (a bank).  Square ends
    give the whole short side, round ends stop where the bank starts.
    Returns None if the end is a point (caller falls back to a distance rule).
    """
    m = len(loop)
    near = (dist >= 1.0 * width) & (dist <= 2.0 * width)
    far = (dist > 2.0 * width) & (dist <= 3.0 * width)
    if not near.any() or not far.any():
        return None
    flow = p[far].mean(0) - p[near].mean(0)
    fl = np.linalg.norm(flow)
    if fl < 1e-9:
        return None
    flow /= fl
    seg = [loop[i0]]
    look = 0.3 * width  # judge direction over this much boundary (jagged cuts)
    for step in (1, -1):
        k = i0
        walked = 0.0
        for _ in range(m):
            # chord from here to the boundary point `look` further on
            j, arc = k, 0.0
            while arc < look:
                j2 = (j + step) % m
                arc += float(np.linalg.norm(p[loop[j2]] - p[loop[j]]))
                j = j2
                if j == k:
                    break
            t = p[loop[j]] - p[loop[k]]
            ln = float(np.linalg.norm(t))
            if ln > 1e-12 and abs(float(t @ flow)) / ln > 0.75:
                break
            nxt = (k + step) % m
            walked += float(np.linalg.norm(p[loop[nxt]] - p[loop[k]]))
            if walked > 3.0 * width:
                return None
            seg.append(loop[nxt])
            k = nxt
    seg = list(dict.fromkeys(seg))
    return seg if len(seg) >= 3 else None



def straighten(points, tris, tile=10.0, flip=False, min_aspect=2.5, axis="U", context_points=None,
               max_stretch=4.0, across_unit=False):
    """points [N,3] world positions, tris [M,3] -> (uv [N,2] or None, info dict).

    axis:            "U" = flow runs along +U (Bungie's layout), "V" = along +V
    context_points:  other water vertices, used to tell downstream on a flat river
    max_stretch:     give up (return None) if texture scale varies more than this
                     between the 10th and 90th percentile faces
    across_unit:     axis "V" only: U runs 0-1 from bank to bank (0.5 in the middle)
                     instead of tile-sized, for Halo 4's UV edge / refraction fades

    The patch must be one connected piece. Returns None (with info["reason"])
    if it doesn't look like a river or would stretch too much.
    """
    p_all = np.asarray(points, dtype=np.float64)
    tris_all = np.asarray(tris, dtype=np.int64)
    info = {}
    if len(tris_all) == 0:
        info["reason"] = "no faces"
        return None, info
    # work only on vertices the triangles use
    used, tris = np.unique(tris_all, return_inverse=True)
    tris = tris.reshape(-1, 3)
    p = p_all[used]
    n = len(p)
    if n < 4 or len(tris) < 2:
        info["reason"] = "too few faces"
        return None, info
    uniq, inv, counts = _edges(tris)
    ei, ej = uniq[:, 0], uniq[:, 1]
    elen = np.linalg.norm(p[ei] - p[ej], axis=1)
    adj = [[] for _ in range(n)]
    for a, b, l in zip(ei.tolist(), ej.tolist(), elen.tolist()):
        adj[a].append((b, l))
        adj[b].append((a, l))

    # river ends = ends of the longest geodesic path
    d0 = _dijkstra(n, adj, int(np.argmin(p[:, 0] + p[:, 1])))
    if not np.isfinite(d0).all():
        info["reason"] = "faces are not all connected"
        return None, info
    a_end = int(np.argmax(d0))
    da = _dijkstra(n, adj, a_end)
    b_end = int(np.argmax(da))
    db = _dijkstra(n, adj, b_end)
    length = float(da[b_end])
    area = float(0.5 * np.linalg.norm(np.cross(p[tris[:, 1]] - p[tris[:, 0]],
                                               p[tris[:, 2]] - p[tris[:, 0]]), axis=1).sum())
    width = area / max(length, 1e-9)
    info.update(length=length, width=width)
    if length < min_aspect * width:
        info["reason"] = "not river-shaped (%.1f long x %.1f wide)" % (length, width)
        return None, info

    loops = _boundary_loops(uniq, counts)
    if not loops:
        info["reason"] = "patch has no boundary (closed surface)"
        return None, info
    in_loop = {}
    for li, lp in enumerate(loops):
        for v in lp:
            in_loop[v] = li
    # the outer bank loop is the one holding the river ends (or the longest)
    outer = in_loop.get(a_end, max(range(len(loops)), key=lambda i: len(loops[i])))
    loop = loops[outer]
    lidx = {v: i for i, v in enumerate(loop)}
    ia = lidx.get(a_end, int(np.argmin(da[loop])))
    ib = lidx.get(b_end, int(np.argmax(da[loop])))
    m = len(loop)
    fwd = [loop[(ia + k) % m] for k in range(((ib - ia) % m) + 1)]
    back = [loop[(ia - k) % m] for k in range(((ia - ib) % m) + 1)]
    r_end = 0.6 * width
    end_a = _end_segment(p, loop, ia, da, width)
    end_b = _end_segment(p, loop, ib, db, width)
    if end_a is None:
        end_a = [v for v in loop if da[v] <= r_end]
    if end_b is None:
        end_b = [v for v in loop if db[v] <= r_end]
    ends = set(end_a) | set(end_b)
    # corners (end vertices next to a bank vertex) belong to the banks too
    pos = {v: i for i, v in enumerate(loop)}
    inner = {v for v in ends
             if loop[(pos[v] + 1) % m] in ends and loop[(pos[v] - 1) % m] in ends}
    bank1 = [v for v in fwd if v not in inner]
    bank2 = [v for v in back if v not in inner]
    # fwd and back both contain the two end points; a corner end point goes
    # only to the bank it actually borders
    both = set(bank1) & set(bank2)
    if both:
        bank1 = [v for v in bank1 if v not in both]
        bank2 = [v for v in bank2 if v not in both]
        for v in both:
            nxt = loop[(pos[v] + 1) % m] if v == loop[ia] else loop[(pos[v] - 1) % m]
            (bank1 if nxt not in ends else bank2).append(v)
    if len(bank1) < 2 or len(bank2) < 2 or not end_a or not end_b:
        info["reason"] = "couldn't find two banks and two ends"
        return None, info

    w = _cotan_weights(p, tris, uniq, inv)

    fixed = np.zeros(n, dtype=bool)
    vals = np.zeros(n)
    fixed[end_a] = True
    fixed[end_b] = True
    vals[end_b] = 1.0
    phi = _laplace_solve(n, ei, ej, w, fixed, vals)

    fixed[:] = False
    vals[:] = 0.0
    fixed[bank1] = True
    vals[bank1] = -1.0
    fixed[bank2] = True
    vals[bank2] = 1.0
    psi = _laplace_solve(n, ei, ej, w, fixed, vals)

    # re-scale: phi -> distance along the centre line, psi -> half-width
    bins = int(np.clip(length / max(width * 0.5, 1e-6), 8, 400))
    edges_ = np.linspace(0.0, 1.0, bins + 1)
    idx = np.clip(np.searchsorted(edges_, phi, side="right") - 1, 0, bins - 1)
    cpts, cphi, widths = [], [], []
    for k in range(bins):
        sel = idx == k
        if not sel.any():
            continue
        wgt = np.clip(1.0 - np.abs(psi[sel]), 0.05, 1.0)
        cpts.append((p[sel] * wgt[:, None]).sum(0) / wgt.sum())
        cphi.append(float(phi[sel].mean()))
        s1 = sel & (psi < -0.98)
        s2 = sel & (psi > 0.98)
        widths.append(float(np.linalg.norm(p[s1].mean(0) - p[s2].mean(0)))
                      if s1.any() and s2.any() else np.nan)
    cpts = np.array(cpts)
    cphi = np.array(cphi)
    order = np.argsort(cphi)
    cpts, cphi = cpts[order], cphi[order]
    widths = np.array(widths)[order]
    seg = np.linalg.norm(np.diff(cpts, axis=0), axis=1)
    arc = np.concatenate([[0.0], np.cumsum(seg)])
    # stretch the centre-line arc to the full phi range (bins sit inside 0..1)
    span = (cphi[-1] - cphi[0]) or 1.0
    total = arc[-1] / span
    phi_k = np.concatenate([[0.0], cphi, [1.0]])
    arc_k = np.concatenate([[arc[0] - cphi[0] * total], arc, [arc[-1] + (1.0 - cphi[-1]) * total]])
    v = np.interp(phi, phi_k, arc_k)
    good = np.isfinite(widths)
    if good.any():
        wv = np.interp(phi, cphi[good], widths[good])
    else:
        wv = np.full(n, width)
    u = psi * wv * 0.5

    # downstream = from the higher end of the water surface toward the lower
    lo, hi = phi < 0.15, phi > 0.85
    reverse = False
    if lo.any() and hi.any():
        dz = p[hi, 2].mean() - p[lo, 2].mean()
        if abs(dz) > 1e-3 * max(width, 1e-6):
            reverse = dz > 0
            info["downstream"] = "surface slope"
        elif context_points is not None and len(context_points):
            # flat river: which end has lower water nearby (a lake, basin or falls)?
            cp = np.asarray(context_points, dtype=np.float64)
            reach = 3.0 * width

            def low_near(mask):
                c = p[mask].mean(0)
                near = np.linalg.norm(cp[:, :2] - c[:2], axis=1) < reach
                return cp[near, 2].min() if near.any() else np.inf

            za, zb = low_near(lo), low_near(hi)
            if np.isfinite(za) and np.isfinite(zb) and abs(za - zb) > 1e-3:
                reverse = za < zb
                info["downstream"] = "lower water nearby"
    if reverse:
        v = v.max() - v
        u = -u
    if flip:
        v = v.max() - v
        u = -u
    # keep the UVs un-mirrored relative to the (upward-facing) faces
    t1, t2 = (np.stack([u, v], 1)[tris[:, k]] for k in (1, 2))
    t0 = np.stack([u, v], 1)[tris[:, 0]]
    det = (t1 - t0)[:, 0] * (t2 - t0)[:, 1] - (t1 - t0)[:, 1] * (t2 - t0)[:, 0]
    nz = np.cross(p[tris[:, 1]] - p[tris[:, 0]], p[tris[:, 2]] - p[tris[:, 0]])[:, 2]
    if (np.sign(det) * np.sign(nz)).sum() < 0:
        u = -u

    if across_unit and axis == "V":
        uv = np.stack([u / np.maximum(wv, 1e-9) + 0.5, v / max(tile, 1e-9)], axis=1)
    else:
        uv = np.stack([u, v], axis=1) / max(tile, 1e-9)
    uv = _unfold(p, tris, uv, ei, ej)
    info.update(quality(p, tris, uv))
    stretch = info["v_scale_p90"] / max(info["v_scale_p10"], 1e-12)
    if not (across_unit and axis == "V"):   # bank-to-bank X follows the river's width on purpose
        stretch = max(stretch, info["u_scale_p90"] / max(info["u_scale_p10"], 1e-12))
    info["stretch"] = stretch
    if stretch > max_stretch:
        info["reason"] = ("too much stretching (%.0fx); it may be a river joined to a lake or basin, "
                          "so mark just the river faces in Edit Mode" % stretch)
        return None, info
    if axis == "U":  # flow along +U, bank to bank along V (a 90 degree turn, not a mirror)
        uv = np.stack([uv[:, 1], -uv[:, 0]], axis=1)
        for a in ("scale", "scale_p10", "scale_p90"):
            info["u_" + a], info["v_" + a] = info["v_" + a], info["u_" + a]
    out = np.zeros((len(p_all), 2))
    out[used] = uv
    return out, info


def _folded(p, tris, uv):
    t0, t1, t2 = uv[tris[:, 0]], uv[tris[:, 1]], uv[tris[:, 2]]
    det = (t1 - t0)[:, 0] * (t2 - t0)[:, 1] - (t1 - t0)[:, 1] * (t2 - t0)[:, 0]
    nz = np.cross(p[tris[:, 1]] - p[tris[:, 0]], p[tris[:, 2]] - p[tris[:, 0]])[:, 2]
    return (np.sign(det) * np.sign(nz)) <= 0


def _unfold(p, tris, uv, ei, ej, rounds=30):
    """Relax the corners of any flipped triangles toward their neighbours' average."""
    n = len(uv)
    deg = np.zeros(n)
    np.add.at(deg, ei, 1.0)
    np.add.at(deg, ej, 1.0)
    for _ in range(rounds):
        bad = _folded(p, tris, uv)
        if not bad.any():
            break
        verts = np.zeros(n, dtype=bool)
        verts[tris[bad].ravel()] = True
        acc = np.zeros_like(uv)
        np.add.at(acc, ei, uv[ej])
        np.add.at(acc, ej, uv[ei])
        avg = acc / np.maximum(deg, 1)[:, None]
        uv = np.where(verts[:, None], 0.5 * uv + 0.5 * avg, uv)
    return uv


def quality(p, tris, uv):
    """Distortion stats: world units per UV unit along u and v, axis angle, folded faces."""
    e1, e2 = p[tris[:, 1]] - p[tris[:, 0]], p[tris[:, 2]] - p[tris[:, 0]]
    t1, t2 = uv[tris[:, 1]] - uv[tris[:, 0]], uv[tris[:, 2]] - uv[tris[:, 0]]
    det = t1[:, 0] * t2[:, 1] - t1[:, 1] * t2[:, 0]
    ok = np.abs(det) > 1e-14
    inv = np.zeros((len(tris), 2, 2))
    inv[ok, 0, 0] = t2[ok, 1] / det[ok]
    inv[ok, 0, 1] = -t2[ok, 0] / det[ok]
    inv[ok, 1, 0] = -t1[ok, 1] / det[ok]
    inv[ok, 1, 1] = t1[ok, 0] / det[ok]
    j = np.einsum("nij,njk->nik", np.stack([e1, e2], 2), inv)
    su = np.linalg.norm(j[:, :, 0], axis=1)[ok]
    sv = np.linalg.norm(j[:, :, 1], axis=1)[ok]
    cosang = (j[ok, :, 0] * j[ok, :, 1]).sum(1) / np.maximum(su * sv, 1e-12)
    ang = np.degrees(np.arccos(np.clip(cosang, -1, 1)))
    nz = np.cross(e1, e2)[:, 2]
    folded = int(((np.sign(det) * np.sign(nz)) < 0).sum())
    return dict(u_scale=float(np.median(su)), v_scale=float(np.median(sv)),
                u_scale_p90=float(np.percentile(su, 90)), u_scale_p10=float(np.percentile(su, 10)),
                v_scale_p90=float(np.percentile(sv, 90)), v_scale_p10=float(np.percentile(sv, 10)),
                angle=float(np.median(ang)), angle_p10=float(np.percentile(ang, 10)),
                angle_p90=float(np.percentile(ang, 90)), folded=folded)


def blend_into(points, tris, fixed, fixed_uv, old_uv):
    """Seamless UVs for one connected piece where only some vertices were straightened.

    fixed [N] bool: vertices whose UVs come from straightening (fixed_uv [N,2]).
    The other vertices keep their old layout (old_uv [N,2], one UV per vertex),
    first fitted to the straightened part with a rotation/scale/offset where the
    two meet, then nudged by a smooth (harmonic) correction so they join exactly.
    Returns uv [N,2] (rows for vertices not in `tris` are zero) and an info dict.
    """
    p_all = np.asarray(points, dtype=np.float64)
    used, t = np.unique(np.asarray(tris, dtype=np.int64), return_inverse=True)
    t = t.reshape(-1, 3)
    p = p_all[used]
    f = np.asarray(fixed, dtype=bool)[used]
    fu = np.asarray(fixed_uv, dtype=np.float64)[used]
    ou = np.asarray(old_uv, dtype=np.float64)[used]
    n = len(p)
    info = {"fitted": False}
    out = np.zeros((len(p_all), 2))
    free = ~f
    if not free.any():
        out[used] = fu
        return out, info
    uniq, inv, _counts = _edges(t)
    ei, ej = uniq[:, 0], uniq[:, 1]
    # the old layout must face the same way as the straightened one (no mirroring
    # across the join), otherwise the unmarked part would fold over
    def _sarea(uv, tt):
        e1 = uv[tt[:, 1]] - uv[tt[:, 0]]
        e2 = uv[tt[:, 2]] - uv[tt[:, 0]]
        return e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0]
    tf = f[t].all(1)
    if tf.any() and (~tf).any():
        if np.sign(np.median(_sarea(fu, t[tf]))) != np.sign(np.median(_sarea(ou, t[~tf]))):
            ou = ou * np.array([1.0, -1.0])
            info["mirrored"] = True
    # each unmarked region gets its own fit to the straightened vertices it touches
    ff = free[ei] & free[ej]
    comp = _components(n, ei[ff], ej[ff])
    aligned = ou.copy()
    fits = []
    for c in np.unique(comp[free]):
        region = free & (comp == c)
        junction = np.zeros(n, dtype=bool)
        junction[ei[f[ei] & region[ej]]] = True
        junction[ej[f[ej] & region[ei]]] = True
        if junction.sum() >= 2:
            zo = ou[junction, 0] + 1j * ou[junction, 1]
            zn = fu[junction, 0] + 1j * fu[junction, 1]
            mo, mn = zo.mean(), zn.mean()
            denom = (np.abs(zo - mo) ** 2).sum()
            a_ = ((zn - mn) * np.conj(zo - mo)).sum() / denom if denom > 1e-18 else 1.0
            if not np.isfinite(a_) or abs(a_) < 1e-9:
                a_ = 1.0
            sel = region | junction  # the junction needs the same fit for the correction below
            z = a_ * (ou[sel, 0] + 1j * ou[sel, 1]) + (mn - a_ * mo)
            aligned[sel] = np.stack([z.real, z.imag], axis=1)
            fits.append(a_)
        elif junction.any():
            sel = region | junction
            aligned[sel] = ou[sel] + (fu[junction] - ou[junction]).mean(0)
    if fits:
        a_ = fits[0]
        info.update(fitted=True, scale=float(abs(a_)), rotation=float(np.degrees(np.angle(a_))),
                    regions=len(fits))
    w = _cotan_weights(p, t, uniq, inv)
    res = aligned.copy()
    for k in range(2):
        d = _laplace_solve(n, ei, ej, w, f, fu[:, k] - aligned[:, k])
        res[:, k] = aligned[:, k] + d
    res[f] = fu[f]
    res = _unfold(p, t, res, ei, ej)
    out[used] = res
    info.update(quality(p, t, res))
    return out, info


def _components(n, ei, ej):
    """Connected-component label per vertex for the graph given by edges ei-ej."""
    parent = np.arange(n)

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for a, b in zip(ei.tolist(), ej.tolist()):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb
    return np.array([find(i) for i in range(n)])
