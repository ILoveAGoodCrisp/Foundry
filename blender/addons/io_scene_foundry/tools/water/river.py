"""River mesh from a curve: geometry generation and manual-edit transfer (no bpy).

The curve's control points carry the per-point settings:
    radius  -> width multiplier (Alt+S scales it, like any curve)
    tilt    -> extra offset above the terrain, in scene units

The generated mesh is a grid: rows across the river, `across` faces wide, one
flat water height per row.  UV0 runs along +U in the flow direction (Bungie's
river layout) with no seams; separate splines become separate pieces.
"""

import math

import numpy as np

SAMPLES_PER_SEGMENT = 32


# ----------------------------------------------------------------------------
# curve sampling
# ----------------------------------------------------------------------------

def _bezier(p0, h0, h1, p1, t):
    t = t[:, None]
    mt = 1.0 - t
    return mt ** 3 * p0 + 3.0 * mt * mt * t * h0 + 3.0 * mt * t * t * h1 + t ** 3 * p1


def _ease(t, mode):
    if mode == "EASE":
        return t * t * (3.0 - 2.0 * t)
    return t


def sample_spline(sp, per_segment=SAMPLES_PER_SEGMENT):
    """Dense samples of one spline -> dict(pos [M,3], param [M], radius [M], tilt [M]).

    sp: dict with "type" ("BEZIER" or anything else = straight segments), "co" [n,3],
    "hl"/"hr" [n,3] (Bezier handles), "radius" [n], "tilt" [n], "cyclic", "interp".
    param = segment index + t, so it sticks to the control points.
    """
    co = np.asarray(sp["co"], dtype=np.float64)
    n = len(co)
    rad = np.asarray(sp["radius"], dtype=np.float64)
    tilt = np.asarray(sp["tilt"], dtype=np.float64)
    nseg = n if sp.get("cyclic") and n > 2 else n - 1
    if nseg < 1:
        return None
    t = np.linspace(0.0, 1.0, per_segment, endpoint=False)
    pos, par, rr, tt = [], [], [], []
    bez = sp.get("type") == "BEZIER"
    for i in range(nseg):
        j = (i + 1) % n
        if bez:
            pos.append(_bezier(co[i], np.asarray(sp["hr"][i]), np.asarray(sp["hl"][j]), co[j], t))
        else:
            pos.append(co[i] + (co[j] - co[i]) * t[:, None])
        e = _ease(t, sp.get("interp", "LINEAR"))
        rr.append(rad[i] + (rad[j] - rad[i]) * e)
        tt.append(tilt[i] + (tilt[j] - tilt[i]) * e)
        par.append(i + t)
    last = nseg % n
    pos.append(co[last][None])
    rr.append(rad[last:last + 1])
    tt.append(tilt[last:last + 1])
    par.append(np.array([float(nseg)]))
    return dict(pos=np.concatenate(pos), param=np.concatenate(par),
                radius=np.concatenate(rr), tilt=np.concatenate(tt))


def _smooth(a, window):
    """Moving average along axis 0 with a box of `window` rows each side (edges renormalised)."""
    if window < 1 or len(a) < 3:
        return a
    k = np.ones(2 * window + 1)
    if a.ndim == 1:
        num = np.convolve(a, k, mode="same")
        den = np.convolve(np.ones(len(a)), k, mode="same")
        return num / den
    return np.stack([_smooth(a[:, c], window) for c in range(a.shape[1])], axis=1)


# ----------------------------------------------------------------------------
# building
# ----------------------------------------------------------------------------

class Params:
    """Plain settings holder (filled from the curve's river settings)."""

    width = 10.0            # base width; times point radius
    offset = 0.3            # base offset above terrain; plus point tilt
    height_mode = "LOWEST"  # LOWEST / CENTRE / CURVE
    downhill = True         # surface never rises in the flow direction
    smooth = 5.0            # height smoothing distance (0 = off)
    reverse = False         # flow toward the curve's start
    spacing = 2.0           # distance between rows
    across = 8              # faces across the river
    uv_tile = 10.0          # scene units per UV0 tile
    probe = 10.0            # rays start this far above the curve
    axis = "U"              # UV0 flow axis: "U" (+X) or "V" (+Y, Halo 4)
    across_unit = False     # axis "V": X runs 0-1 from bank to bank (Halo 4 edge fades)

    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


def build(splines, p, terrain=None):
    """-> dict(verts [V,3], faces [F,4], uv [V,2], param [V,2], spline [V], theta [V],
    dims [(rows, cols)], notes, misses, folds).  All positions in world space.

    terrain(xy [K,2], z_start [K]) -> z [K] (nan where nothing was hit), or None.
    """
    verts, faces, uvs, params, sidx, thetas, dims, notes = [], [], [], [], [], [], [], []
    misses = folds = 0
    base = 0
    across = max(1, int(p.across))
    cols = across + 1
    cfrac = np.linspace(-1.0, 1.0, cols)
    for si, sp in enumerate(splines):
        d = sample_spline(sp)
        if d is None:
            notes.append("spline %d has fewer than 2 points, skipped" % si)
            continue
        xy = d["pos"][:, :2]
        seg = np.linalg.norm(np.diff(xy, axis=0), axis=1)
        arc = np.concatenate([[0.0], np.cumsum(seg)])
        length = float(arc[-1])
        if length < 1e-6:
            notes.append("spline %d has no length, skipped" % si)
            continue
        rows = max(2, int(math.ceil(length / max(p.spacing, 1e-3))) + 1)
        s = np.linspace(0.0, length, rows)

        def at(v):
            return np.interp(s, arc, v)
        centre = np.stack([at(d["pos"][:, k]) for k in range(3)], axis=1)
        par = at(d["param"])
        width = np.maximum(at(d["radius"]) * p.width, 1e-3)
        offset = at(d["tilt"]) + p.offset

        # horizontal tangent, smoothed over about half the width to keep tight bends from crossing
        tan = np.gradient(centre[:, :2], s, axis=0)
        win = int(round(0.5 * float(np.mean(width)) / max(length / (rows - 1), 1e-6)))
        tan = _smooth(tan, min(win, rows // 3))
        tl = np.linalg.norm(tan, axis=1, keepdims=True)
        tan = np.where(tl > 1e-9, tan / np.maximum(tl, 1e-9), np.array([1.0, 0.0]))
        nrm = np.stack([-tan[:, 1], tan[:, 0]], axis=1)  # left of the curve direction
        theta = np.arctan2(tan[:, 1], tan[:, 0])

        grid_xy = centre[:, None, :2] + nrm[:, None, :] * (cfrac[None, :, None] * width[:, None, None] * 0.5)

        # water height per row
        z = centre[:, 2].copy()
        if p.height_mode != "CURVE" and terrain is not None:
            if p.height_mode == "CENTRE":
                probe_c = np.array([0.0])
            else:
                probe_c = np.linspace(-0.6, 0.6, 7)
            pts = centre[:, None, :2] + nrm[:, None, :] * (probe_c[None, :, None] * width[:, None, None] * 0.5)
            zs = terrain(pts.reshape(-1, 2), np.repeat(centre[:, 2] + p.probe, len(probe_c)))
            zs = np.asarray(zs, dtype=np.float64).reshape(rows, len(probe_c))
            hit = np.isfinite(zs)
            ground = np.where(hit, zs, np.inf).min(axis=1)
            miss = ~hit.any(axis=1)
            misses += int(miss.sum())
            if miss.all():
                z = centre[:, 2].copy()
            elif miss.any():  # rows with no terrain below: bridge from the rows either side
                z = np.interp(s, s[~miss], ground[~miss])
            else:
                z = ground
        z = z + offset
        if p.smooth > 0:
            z = _smooth(z, int(round(p.smooth / max(length / (rows - 1), 1e-6))))
        if p.downhill:
            z = np.minimum.accumulate(z[::-1])[::-1] if p.reverse else np.minimum.accumulate(z)

        g = np.concatenate([grid_xy, np.repeat(z[:, None, None], cols, axis=1)], axis=2)
        verts.append(g.reshape(-1, 3))

        # UV0: +U downstream, V across (left of the flow = +V), no seams; axis "V" turns that
        # 90 degrees (+V downstream, left of the flow = -U)
        down = (length - s) if p.reverse else s
        sign = -1.0 if p.reverse else 1.0
        across_d = cfrac[None, :] * width[:, None] * 0.5 * sign
        tile = max(p.uv_tile, 1e-6)
        along = np.repeat((down / tile)[:, None], cols, axis=1)
        if p.axis == "V":
            a = (np.broadcast_to(cfrac[None, :] * 0.5 * sign, across_d.shape) if p.across_unit
                 else across_d / tile)
            u, v = 0.5 - a, along
        else:
            u, v = along, across_d / tile + 0.5
        uvs.append(np.stack([u, v], axis=2).reshape(-1, 2))

        params.append(np.stack([np.repeat(par, cols), np.tile(cfrac, rows)], axis=1))
        sidx.append(np.full(rows * cols, si, dtype=np.int64))
        thetas.append(np.repeat(theta, cols))
        r, c = np.meshgrid(np.arange(rows - 1), np.arange(across), indexing="ij")
        a = base + r * cols + c
        q = np.stack([a, a + cols, a + cols + 1, a + 1], axis=-1).reshape(-1, 4)
        faces.append(q)
        # faces that turned over (inner bank of a bend tighter than half the width)
        gv = g.reshape(-1, 3)
        qq = q - base
        e1 = gv[qq[:, 2], :2] - gv[qq[:, 0], :2]
        e2 = gv[qq[:, 3], :2] - gv[qq[:, 1], :2]
        folds += int(((e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0]) <= 0).sum())
        dims.append((rows, cols))
        base += rows * cols
    if not verts:
        return None
    return dict(verts=np.concatenate(verts), faces=np.concatenate(faces), uv=np.concatenate(uvs),
                param=np.concatenate(params), spline=np.concatenate(sidx), theta=np.concatenate(thetas),
                dims=dims, notes=notes, misses=misses, folds=folds)


# ----------------------------------------------------------------------------
# keeping manual edits
# ----------------------------------------------------------------------------

def frame_deltas(delta, theta):
    """World deltas [V,3] -> (along, across, up) components in each vertex's row frame."""
    c, s = np.cos(theta), np.sin(theta)
    return np.stack([delta[:, 0] * c + delta[:, 1] * s, -delta[:, 0] * s + delta[:, 1] * c, delta[:, 2]], axis=1)


def unframe_deltas(comp, theta):
    c, s = np.cos(theta), np.sin(theta)
    return np.stack([comp[:, 0] * c - comp[:, 1] * s, comp[:, 0] * s + comp[:, 1] * c, comp[:, 2]], axis=1)


def transfer_edits(old, new):
    """Carry manual vertex moves from the previous build onto a new one.

    old: dict(param [V,2], spline [V], dims [(rows, cols)], comp [V,3] frame deltas)
    new: dict(param [V,2], spline [V], theta [V])
    Returns world deltas [V_new,3].  Edits stay attached to their spot between the
    same control points and across the river; parts of the new river outside the
    old one get none.
    """
    out = np.zeros((len(new["param"]), 3))
    start = 0
    for si, (rows, cols) in enumerate(old["dims"]):
        n = rows * cols
        comp = old["comp"][start:start + n].reshape(rows, cols, 3)
        prow = old["param"][start:start + n:cols, 0]
        start += n
        if not np.abs(comp).max() > 1e-7:
            continue
        sel = np.nonzero(new["spline"] == si)[0]
        if not len(sel):
            continue
        pp = new["param"][sel, 0]
        cc = new["param"][sel, 1]
        inside = (pp >= prow[0] - 1e-9) & (pp <= prow[-1] + 1e-9)
        r = np.clip(np.searchsorted(prow, pp, side="right") - 1, 0, rows - 2)
        span = np.maximum(prow[r + 1] - prow[r], 1e-12)
        fr = np.clip((pp - prow[r]) / span, 0.0, 1.0)
        x = (np.clip(cc, -1.0, 1.0) + 1.0) * 0.5 * (cols - 1)
        j = np.clip(np.floor(x).astype(int), 0, cols - 2)
        fc = np.clip(x - j, 0.0, 1.0)
        val = (comp[r, j] * ((1 - fr) * (1 - fc))[:, None] + comp[r + 1, j] * (fr * (1 - fc))[:, None]
               + comp[r, j + 1] * ((1 - fr) * fc)[:, None] + comp[r + 1, j + 1] * (fr * fc)[:, None])
        val[~inside] = 0.0
        out[sel] = unframe_deltas(val, new["theta"][sel])
    return out
