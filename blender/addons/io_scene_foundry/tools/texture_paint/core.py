"""Blend-map paint math. Pure numpy, no bpy, so it can be unit tested.

Sapien structure-painter behaviour (measured from Sapien output, Nov 2026):

    Painting material k with opacity p (integer percent) computes
        t = floor(p * 255 / 100)
    and then, per pixel, each click does:
        channel k        = min(255, channel k + t)        (builds up)
        every other one  = min(channel, 255 - new channel k)

Measured: single clicks reproduce Sapien byte for byte, and the user confirmed
that repeated clicks keep adding.  NOT yet measured (every test dot started
with channel k = 0): the exact build-up curve on the 2nd+ click, and how the
other channels are reduced when more than one of them is non-zero.  The
additive / cap form above is the simplest rule consistent with everything
seen so far.

One stroke (press -> drag -> release) counts as ONE click per texel: within a
stroke each texel receives the strongest t that touched it, applied once
against the state from before the stroke.  So dab spacing never changes the
result, and dragging back and forth inside one stroke does not stack.

Values are written as raw bytes (no normalisation); the shader later
normalises the active channels so they sum to 1.

Generalisation for custom / soft brushes: the brush value v (0..1) at a texel
scales the opacity, giving t = floor(p * v * 255 / 100).  With a hard circle
(v = 1 inside) this is exactly Sapien's behaviour.

Pixel buffers here are uint8 [H, W, 4] in *Blender* row order (row 0 =
bottom), so that texel = uv * size with no flipping.
"""

import math

import numpy as np

CHANNEL_NAMES = ("Red", "Green", "Blue", "Alpha")


# ----------------------------------------------------------------------------
# the Sapien rule
# ----------------------------------------------------------------------------

def strength_to_target(opacity_percent, brush_value):
    """opacity_percent: number 0..100. brush_value: float array 0..1 -> uint8 t."""
    v = np.asarray(brush_value, dtype=np.float64)
    # multiply before dividing so e.g. 60*255/100 is exactly 153.0
    t = np.floor((float(opacity_percent) * 255.0 * v) / 100.0 + 1e-7)
    return np.clip(t, 0, 255).astype(np.uint8)


def apply_paint(buf, rows, cols, t, channel, base=None):
    """Apply one click of the Sapien rule to buf[rows][:, cols].

    rows, cols: 1-D int index arrays (may wrap). t: uint8 [len(rows), len(cols)].
    base:       values to build on (the pre-stroke snapshot); defaults to buf.
    Texels where t == 0 are left alone.
    """
    ix = np.ix_(rows, cols)
    src = (buf if base is None else base)[ix].astype(np.int16)
    tk = t.astype(np.int16)
    new_k = np.minimum(255, src[..., channel] + tk)
    out = np.minimum(src, (255 - new_k)[..., None])
    out[..., channel] = new_k
    hit = (tk > 0)[..., None]
    out = np.where(hit, out, buf[ix].astype(np.int16))
    buf[ix] = out.astype(np.uint8)


# ----------------------------------------------------------------------------
# brush shapes, evaluated in "brush space": unit square [-1, 1]^2, +y up
# ----------------------------------------------------------------------------

FALLOFF_TYPES = ("CONSTANT", "SMOOTH", "SPHERE", "ROOT", "SHARP", "LINEAR", "INVSQUARE", "CUSTOM")


def falloff(r, kind="CONSTANT", hardness=0.0, lut=None):
    """Brush strength (0..1) at normalised distance r from the centre (1 = rim).

    hardness: fraction of the radius that stays at full strength before the
    falloff starts.  kind: one of FALLOFF_TYPES.  lut: samples of a custom
    curve over s = 0 (rim) .. 1 (centre), used when kind == "CUSTOM".
    Nothing paints outside r = 1.
    """
    r = np.asarray(r, dtype=np.float64)
    inside = r <= 1.0
    h = min(max(float(hardness), 0.0), 1.0)
    if kind == "CONSTANT" or h >= 0.999:
        return inside.astype(np.float64)
    x = np.clip((r - h) / (1.0 - h), 0.0, 1.0)  # 0 at falloff start, 1 at rim
    s = 1.0 - x                                  # 1 at falloff start, 0 at rim
    if kind == "SMOOTH":
        f = s * s * (3.0 - 2.0 * s)
    elif kind == "SPHERE":
        f = np.sqrt(np.clip(1.0 - x * x, 0.0, 1.0))
    elif kind == "ROOT":
        f = np.sqrt(s)
    elif kind == "SHARP":
        f = s * s
    elif kind == "LINEAR":
        f = s
    elif kind == "INVSQUARE":
        f = s * (2.0 - s)
    elif kind == "CUSTOM" and lut is not None and len(lut) > 1:
        f = np.clip(np.interp(s, np.linspace(0.0, 1.0, len(lut)), lut), 0.0, 1.0)
    else:
        f = s * s * (3.0 - 2.0 * s)
    return np.where(inside, f, 0.0)


def circle_value(bx, by, hardness=1.0, kind="CONSTANT", lut=None):
    """Round brush. kind CONSTANT is Sapien's hard-edged disc."""
    return falloff(np.sqrt(bx * bx + by * by), kind, hardness, lut)


def image_value(brush, bx, by):
    """Bilinear sample of a float brush mask (Blender row order, row 0 = bottom)."""
    bh, bw = brush.shape
    inside = (bx >= -1.0) & (bx <= 1.0) & (by >= -1.0) & (by <= 1.0)
    fx = (bx + 1.0) * 0.5 * bw - 0.5
    fy = (by + 1.0) * 0.5 * bh - 0.5
    x0 = np.floor(fx).astype(np.int64)
    y0 = np.floor(fy).astype(np.int64)
    ax = fx - x0
    ay = fy - y0
    x0c = np.clip(x0, 0, bw - 1)
    x1c = np.clip(x0 + 1, 0, bw - 1)
    y0c = np.clip(y0, 0, bh - 1)
    y1c = np.clip(y0 + 1, 0, bh - 1)
    v = (brush[y0c, x0c] * (1 - ax) * (1 - ay) + brush[y0c, x1c] * ax * (1 - ay)
         + brush[y1c, x0c] * (1 - ax) * ay + brush[y1c, x1c] * ax * ay)
    return np.where(inside, v, 0.0)


def brush_mask_from_rgba(rgba, channel_mode="AUTO", invert=False):
    """rgba: float [H, W, 4] 0..1 -> float32 [H, W] brush mask."""
    lum = rgba[..., 0] * 0.2126 + rgba[..., 1] * 0.7152 + rgba[..., 2] * 0.0722
    alpha = rgba[..., 3]
    if channel_mode == "AUTO":
        channel_mode = "ALPHA" if float(alpha.min()) < 0.999 else "LUMINANCE"
    if channel_mode == "ALPHA":
        m = alpha
    else:
        m = lum
    if invert:
        m = 1.0 - m
    return np.ascontiguousarray(np.clip(m, 0.0, 1.0), dtype=np.float32)


# ----------------------------------------------------------------------------
# dab footprint in texel space
# ----------------------------------------------------------------------------

def rotation(angle):
    c, s = math.cos(angle), math.sin(angle)
    return np.array([[c, -s], [s, c]])


def footprint(shape, center, tex_to_brush, value_fn):
    """Brush footprint -> (ys, xs, values) in unwrapped texel indices, or None."""
    h, w = shape[:2]
    m = np.asarray(tex_to_brush, dtype=np.float64)
    try:
        inv = np.linalg.inv(m)
    except np.linalg.LinAlgError:
        return None
    # extent of the brush square [-1,1]^2 in texel space
    ex = abs(inv[0, 0]) + abs(inv[0, 1])
    ey = abs(inv[1, 0]) + abs(inv[1, 1])
    if not (np.isfinite(ex) and np.isfinite(ey)):
        return None
    ex = min(ex, w / 2.0)
    ey = min(ey, h / 2.0)
    cx, cy = center
    x0 = int(math.floor(cx - ex))
    x1 = int(math.ceil(cx + ex))
    y0 = int(math.floor(cy - ey))
    y1 = int(math.ceil(cy + ey))
    if x1 <= x0 or y1 <= y0:
        return None
    xs = np.arange(x0, x1)
    ys = np.arange(y0, y1)
    dx = (xs + 0.5 - cx)[None, :]
    dy = (ys + 0.5 - cy)[:, None]
    bx = m[0, 0] * dx + m[0, 1] * dy
    by = m[1, 0] * dx + m[1, 1] * dy
    return ys, xs, value_fn(bx, by)


def _box_valid(a, r, axis):
    """Moving average of width 2r+1 along axis, 'valid' part only (shrinks by 2r)."""
    n = 2 * r + 1
    c = np.cumsum(a, axis=axis)
    zero = np.zeros_like(np.take(c, [0], axis=axis))
    c = np.concatenate([zero, c], axis=axis)
    hi = np.take(c, np.arange(n, c.shape[axis]), axis=axis)
    lo = np.take(c, np.arange(0, c.shape[axis] - n), axis=axis)
    return (hi - lo) / n


def blur_dab(buf, center, tex_to_brush, value_fn, strength_percent, channel, blur_radius, all_channels=False,
             chans=None):
    """Blur the texels under the brush.

    Each texel moves toward its blurred value by brush value * strength.  The blur
    is three box passes (close to a Gaussian) of radius `blur_radius` texels, using
    real neighbours from outside the brush (wrapping around the texture).
    Only `channel` is touched unless all_channels is True (or `chans` lists the
    channels).  Returns touched rows.
    """
    fp = footprint(buf.shape, center, tex_to_brush, value_fn)
    if fp is None:
        return None
    ys, xs, v = fp
    a = np.clip(v * (float(strength_percent) / 100.0), 0.0, 1.0)
    if not (a > 0).any():
        return None
    h, w = buf.shape[:2]
    r = max(1, int(round(blur_radius)))
    mg = 3 * r
    ysm = np.arange(ys[0] - mg, ys[-1] + 1 + mg)
    xsm = np.arange(xs[0] - mg, xs[-1] + 1 + mg)
    if chans is None:
        chans = [0, 1, 2, 3] if all_channels else [int(channel)]
    chans = list(chans)
    big = buf[np.ix_(ysm % h, xsm % w)][..., chans].astype(np.float64)
    for _ in range(3):
        big = _box_valid(big, r, 0)
        big = _box_valid(big, r, 1)
    ix = np.ix_(ys % h, xs % w)
    block = buf[ix]
    old = block[..., chans].astype(np.float64)
    new = old + (big - old) * a[..., None]
    block[..., chans] = np.clip(np.round(new), 0, 255).astype(np.uint8)
    buf[ix] = block
    return ys % h


def dab(buf, center, tex_to_brush, value_fn, opacity_percent, channel, stroke=None):
    """Stamp one dab.

    center:        (x, y) texel coordinate of the brush centre (float; texel
                   centres sit at i + 0.5).
    tex_to_brush:  2x2 matrix mapping a texel offset to brush space (unit
                   square).  Encodes size, rotation and view projection.
    value_fn:      f(bx, by) -> brush value 0..1.
    stroke:        (snapshot, tmax) from History.stroke_buffers(); makes the
                   whole stroke act as a single click.  None = this dab is a click.
    Returns (row_min, row_max) touched (unwrapped are folded into range), or None.
    """
    fp = footprint(buf.shape, center, tex_to_brush, value_fn)
    if fp is None:
        return None
    ys, xs, v = fp
    h, w = buf.shape[:2]
    t = strength_to_target(opacity_percent, v)
    if not t.any():
        return None
    rows, cols = ys % h, xs % w  # textures repeat, so wrap around the image
    if stroke is None:
        apply_paint(buf, rows, cols, t, channel)
    else:
        snap, tmax = stroke
        ix = np.ix_(rows, cols)
        t = np.maximum(tmax[ix], t)
        tmax[ix] = t
        apply_paint(buf, rows, cols, t, channel, base=snap)
    return rows


# ----------------------------------------------------------------------------
# face fill
# ----------------------------------------------------------------------------

def _raster_mask(polys):
    """Texels whose centres fall inside any polygon (unwrapped texel coords).

    Returns (x0, y0, mask) with mask[y - y0, x - x0], or None if empty.
    Polygons are fanned from their centre, so convex and star-shaped faces work.
    """
    allp = np.concatenate([np.asarray(p, dtype=np.float64) for p in polys if len(p) >= 3])
    x0 = int(math.floor(allp[:, 0].min()))
    y0 = int(math.floor(allp[:, 1].min()))
    x1 = int(math.ceil(allp[:, 0].max()))
    y1 = int(math.ceil(allp[:, 1].max()))
    mask = np.zeros((max(y1 - y0, 1), max(x1 - x0, 1)), dtype=bool)
    eps = 1e-6
    for poly in polys:
        poly = np.asarray(poly, dtype=np.float64)
        if len(poly) < 3:
            continue
        c = poly.mean(axis=0)
        for i in range(len(poly)):
            a, b = poly[i], poly[(i + 1) % len(poly)]
            d = (a[0] - c[0]) * (b[1] - c[1]) - (b[0] - c[0]) * (a[1] - c[1])
            if abs(d) < 1e-12:
                continue
            tx0 = int(math.floor(min(a[0], b[0], c[0]))) - x0
            tx1 = int(math.ceil(max(a[0], b[0], c[0]))) - x0
            ty0 = int(math.floor(min(a[1], b[1], c[1]))) - y0
            ty1 = int(math.ceil(max(a[1], b[1], c[1]))) - y0
            px = (np.arange(tx0, tx1) + x0 + 0.5)[None, :]
            py = (np.arange(ty0, ty1) + y0 + 0.5)[:, None]
            wa = ((b[0] - px) * (c[1] - py) - (c[0] - px) * (b[1] - py)) / d
            wb = ((c[0] - px) * (a[1] - py) - (a[0] - px) * (c[1] - py)) / d
            inside = (wa >= -eps) & (wb >= -eps) & (wa + wb <= 1.0 + eps)
            mask[ty0:ty1, tx0:tx1] |= inside
    if not mask.any():
        return None
    return x0, y0, mask


def _dist_to_segments(px, py, segs):
    """Distance from points to the nearest segment. segs: [M, 4] (ax, ay, bx, by)."""
    dmin = np.full(px.shape, np.inf)
    for i in range(0, len(segs), 64):
        sg = segs[i:i + 64]
        ax, ay = sg[:, 0][:, None], sg[:, 1][:, None]
        ex, ey = (sg[:, 2] - sg[:, 0])[:, None], (sg[:, 3] - sg[:, 1])[:, None]
        ll = ex * ex + ey * ey
        ll[ll == 0] = 1e-12
        qx, qy = px[None, :] - ax, py[None, :] - ay
        t = np.clip((qx * ex + qy * ey) / ll, 0.0, 1.0)
        dx, dy = qx - t * ex, qy - t * ey
        dmin = np.minimum(dmin, np.sqrt(dx * dx + dy * dy).min(axis=0))
    return dmin


def border_distance(x0, y0, mask, segs, budget=3e7):
    """Per-texel distance (texels) to the selection border, for texels in mask.

    Exact when cheap; otherwise computed on a coarser grid and interpolated
    (distance fields are smooth, so the error is at most about one grid step).
    """
    ys, xs = np.nonzero(mask)
    px = xs + x0 + 0.5
    py = ys + y0 + 0.5
    if len(segs) == 0:
        return np.full(px.shape, np.inf)
    if px.size * len(segs) <= budget:
        return _dist_to_segments(px.astype(np.float64), py.astype(np.float64), segs)
    h, w = mask.shape
    step = int(math.ceil(math.sqrt(h * w * len(segs) / budget)))
    gx = np.arange(0, w + step, step, dtype=np.float64)
    gy = np.arange(0, h + step, step, dtype=np.float64)
    GX, GY = np.meshgrid(gx + x0 + 0.5, gy + y0 + 0.5)
    G = _dist_to_segments(GX.ravel(), GY.ravel(), segs).reshape(GY.shape)
    fx, fy = xs / step, ys / step
    ix, iy = np.minimum(fx.astype(int), len(gx) - 2), np.minimum(fy.astype(int), len(gy) - 2)
    ax, ay = fx - ix, fy - iy
    return (G[iy, ix] * (1 - ax) * (1 - ay) + G[iy, ix + 1] * ax * (1 - ay)
            + G[iy + 1, ix] * (1 - ax) * ay + G[iy + 1, ix + 1] * ax * ay)


def fill_islands(buf, islands, opacity_percent, channel, kind="CONSTANT", hardness=0.0, lut=None,
                 width_mode="RELATIVE", width=16.0, value=None):
    """Fill selection islands with one click; falloff runs in from each island's border.

    value None: the Sapien rule on `channel` (a blend map layer).  value 0-255: move `channel`
    toward that value instead, by the fill strength (a Halo 2 base map's alpha level).

    islands: list of (polygons, border_segments). polygons: [N, 2] texel-coordinate
             arrays of the island's faces; border_segments: [M, 4] array of the
             island's border edges (edges not shared with another selected face).
    width_mode RELATIVE: the falloff spans from the border to the island's
             innermost point (hardness keeps a full-strength core).
    width_mode FIXED:    the falloff spans `width` texels in from the border.
    Returns the touched rows, or None.
    """
    h, w = buf.shape[:2]
    tmax = np.zeros((h, w), dtype=np.uint8)
    for polys, segs in islands:
        polys = [p for p in polys if len(p) >= 3]
        if not polys:
            continue
        r = _raster_mask(polys)
        if r is None:
            continue
        x0, y0, mask = r
        ys, xs = np.nonzero(mask)
        if kind == "CONSTANT":
            v = np.ones(ys.shape)
        else:
            d = border_distance(x0, y0, mask, np.asarray(segs, dtype=np.float64).reshape(-1, 4))
            if width_mode == "FIXED":
                rr = 1.0 - np.clip(d / max(float(width), 1e-6), 0.0, 1.0)
                v = falloff(rr, kind, 0.0, lut)
            else:
                dmax = float(d[np.isfinite(d)].max()) if np.isfinite(d).any() else 0.0
                rr = np.zeros_like(d) if dmax <= 0 else 1.0 - np.clip(d / dmax, 0.0, 1.0)
                v = falloff(rr, kind, hardness, lut)
        t = strength_to_target(opacity_percent, v)
        gy = (ys + y0) % h
        gx = (xs + x0) % w
        np.maximum.at(tmax, (gy, gx), t)
    rows = np.nonzero(tmax.any(axis=1))[0]
    if rows.size == 0:
        return None
    cols = np.nonzero(tmax.any(axis=0))[0]
    if value is None:
        apply_paint(buf, rows, cols, tmax[np.ix_(rows, cols)], channel)
    else:
        move_toward(buf, rows, cols, tmax[np.ix_(rows, cols)], channel, value)
    return rows


def move_toward(buf, rows, cols, t, channel, value):
    """Move one channel of buf[rows][:, cols] toward `value` (0-255) by t/255 (uint8 array);
    texels where t == 0 are left alone."""
    ix = np.ix_(rows, cols)
    block = buf[ix]
    old = block[..., channel].astype(np.float64)
    a = t.astype(np.float64) / 255.0
    new = np.clip(np.round(old + (float(value) - old) * a), 0, 255).astype(np.uint8)
    block[..., channel] = np.where(t > 0, new, block[..., channel])
    buf[ix] = block


# ----------------------------------------------------------------------------
# undo / redo
# ----------------------------------------------------------------------------

class History:
    """Per-image stroke history. Snapshot at stroke start, crop at stroke end."""

    def __init__(self, limit=64):
        self.undo = []
        self.redo = []
        self.limit = limit
        self._snap = None
        self._tmax = None
        self._rows = None

    @property
    def in_stroke(self):
        return self._snap is not None

    def begin(self, buf):
        self._snap = buf.copy()
        self._tmax = np.zeros(buf.shape[:2], dtype=np.uint8)
        self._rows = np.zeros(buf.shape[0], dtype=bool)

    def stroke_buffers(self):
        return self._snap, self._tmax

    def touch(self, rows):
        if self._rows is not None and rows is not None:
            self._rows[rows] = True

    def end(self, buf):
        if self._snap is None:
            return False
        r = np.nonzero(self._rows)[0]
        snap = self._snap
        self._snap = None
        self._tmax = None
        self._rows = None
        if r.size == 0:
            return False
        r0, r1 = int(r[0]), int(r[-1]) + 1
        before = snap[r0:r1]
        after = buf[r0:r1]
        changed_cols = np.nonzero((before != after).any(axis=(0, 2)))[0]
        if changed_cols.size == 0:
            return False
        c0, c1 = int(changed_cols[0]), int(changed_cols[-1]) + 1
        self.undo.append((r0, r1, c0, c1, before[:, c0:c1].copy(), after[:, c0:c1].copy()))
        if len(self.undo) > self.limit:
            self.undo.pop(0)
        self.redo.clear()
        return True

    def attach(self, aux):
        """Add side arrays to the newest entry, undone/redone with it: a list of
        (array, r0, r1, c0, c1, before, after) crops (e.g. the record of manual strokes)."""
        if self.undo and aux:
            e = self.undo[-1]
            self.undo[-1] = e[:6] + (list(e[6]) + list(aux) if len(e) > 6 else list(aux),)

    @staticmethod
    def _aux(e, idx):
        for a in (e[6] if len(e) > 6 else ()):
            arr, r0, r1, c0, c1 = a[:5]
            arr[r0:r1, c0:c1] = a[idx]

    def step_undo(self, buf):
        if not self.undo:
            return None
        e = self.undo.pop()
        r0, r1, c0, c1, before, _after = e[:6]
        buf[r0:r1, c0:c1] = before
        self._aux(e, 5)
        self.redo.append(e)
        return r0, r1

    def step_redo(self, buf):
        if not self.redo:
            return None
        e = self.redo.pop()
        r0, r1, c0, c1, _before, after = e[:6]
        buf[r0:r1, c0:c1] = after
        self._aux(e, 6)
        self.undo.append(e)
        return r0, r1


# ============================================================================
# Water: value painting and global-shape generation
# ============================================================================

def dab_value(buf, center, tex_to_brush, value_fn, opacity_percent, channel, value_percent, stroke=None):
    """Paint one channel toward a target value (independent channels, like a mask).

    Each texel moves toward `value_percent` by a = brush value * opacity.  With a
    stroke (snapshot, amax) the whole stroke counts once per texel: the strongest
    a that touched a texel is applied against the pre-stroke value, so dragging
    over the same spot inside one stroke does not stack; new strokes build up.
    """
    fp = footprint(buf.shape, center, tex_to_brush, value_fn)
    if fp is None:
        return None
    ys, xs, v = fp
    a = np.clip(np.round(v * (float(opacity_percent) / 100.0) * 255.0), 0, 255).astype(np.uint8)
    if not a.any():
        return None
    h, w = buf.shape[:2]
    rows, cols = ys % h, xs % w
    ix = np.ix_(rows, cols)
    target = float(value_percent) / 100.0 * 255.0
    if stroke is None:
        base = buf[ix][..., channel].astype(np.float64)
        amax = a
    else:
        snap, tmax = stroke
        amax = np.maximum(tmax[ix], a)
        tmax[ix] = amax
        base = snap[ix][..., channel].astype(np.float64)
    af = amax.astype(np.float64) / 255.0
    new = np.clip(np.round(base + (target - base) * af), 0, 255).astype(np.uint8)
    block = buf[ix]
    block[..., channel] = np.where(amax > 0, new, block[..., channel])
    buf[ix] = block
    return rows


def smoothstep(e0, e1, x):
    if e1 <= e0:
        return (np.asarray(x) >= e1).astype(np.float64)
    t = np.clip((np.asarray(x, dtype=np.float64) - e0) / (e1 - e0), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def raster_triangles(tri_uv, w, h):
    """Rasterize triangles given in texel coordinates.

    tri_uv: [N, 3, 2] texel-space corners (x right, y up; Blender row order).
    Returns (ys, xs, tri_index, bary[M, 3]) for every texel centre inside a
    triangle (indices wrap around the texture).  Later triangles win overlaps.
    """
    out_y, out_x, out_t, out_b = [], [], [], []
    eps = 1e-7
    for i, (a, b, c) in enumerate(np.asarray(tri_uv, dtype=np.float64)):
        d = (b[0] - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (b[1] - a[1])
        if abs(d) < 1e-12:
            continue
        x0 = int(math.floor(min(a[0], b[0], c[0])))
        x1 = int(math.ceil(max(a[0], b[0], c[0])))
        y0 = int(math.floor(min(a[1], b[1], c[1])))
        y1 = int(math.ceil(max(a[1], b[1], c[1])))
        if x1 <= x0 or y1 <= y0:
            continue
        px, py = np.meshgrid(np.arange(x0, x1) + 0.5, np.arange(y0, y1) + 0.5)
        wb = ((px - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (py - a[1])) / d
        wc = ((b[0] - a[0]) * (py - a[1]) - (px - a[0]) * (b[1] - a[1])) / d
        wa = 1.0 - wb - wc
        inside = (wa >= -eps) & (wb >= -eps) & (wc >= -eps)
        if not inside.any():
            continue
        out_x.append((np.floor(px[inside]).astype(np.int64)) % w)
        out_y.append((np.floor(py[inside]).astype(np.int64)) % h)
        out_t.append(np.full(int(inside.sum()), i, dtype=np.int64))
        out_b.append(np.stack([wa[inside], wb[inside], wc[inside]], axis=1))
    if not out_x:
        e = np.zeros(0, dtype=np.int64)
        return e, e, e, np.zeros((0, 3))
    return (np.concatenate(out_y), np.concatenate(out_x), np.concatenate(out_t), np.concatenate(out_b))


def dilate(img, mask, iterations=8, fill=None, return_mask=False):
    """Grow covered texels outward so filtering at face edges doesn't pull in junk.

    img: float [H, W, C]; mask: bool [H, W] of valid texels.  Uncovered texels
    take the average of covered 4-neighbours, repeated `iterations` times; the
    rest are filled with `fill` (default: the average of everything covered).
    """
    img = img.copy()
    m = mask.copy()
    for _ in range(iterations):
        if m.all():
            break
        acc = np.zeros_like(img)
        cnt = np.zeros(m.shape)
        for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            mm = np.roll(m, (dy, dx), axis=(0, 1))
            acc += np.roll(img, (dy, dx), axis=(0, 1)) * mm[..., None]
            cnt += mm
        grow = (~m) & (cnt > 0)
        img[grow] = acc[grow] / cnt[grow][:, None]
        m = m | grow
    if not m.all() and m.any():
        img[~m] = img[m].mean(axis=0) if fill is None else fill
    return (img, m) if return_mask else img


def blur_image(img, radius):
    """Separable ~Gaussian blur (3 box passes) of a float [H, W, C] image, wrapping."""
    r = int(round(radius))
    if r < 1:
        return img
    out = img
    for axis in (0, 1):
        for _ in range(3):
            pad = [(0, 0)] * out.ndim
            pad[axis] = (r, r)
            out = _box_valid(np.pad(out, pad, mode="wrap"), r, axis)
    return out


def value_noise(x, y, scale, seed=0, octaves=3):
    """Smooth 2-D value noise in 0..1 at world positions (x, y)."""
    def hash2(ix, iy):
        n = (ix * 374761393 + iy * 668265263 + seed * 1442695041) & 0xFFFFFFFF
        n = (n ^ (n >> 13)) * 1274126177 & 0xFFFFFFFF
        return ((n ^ (n >> 16)) & 0xFFFF) / 65535.0
    total = np.zeros(np.shape(x))
    amp, norm, s = 1.0, 0.0, max(float(scale), 1e-6)
    for _ in range(octaves):
        fx, fy = np.asarray(x) / s, np.asarray(y) / s
        ix, iy = np.floor(fx).astype(np.int64), np.floor(fy).astype(np.int64)
        tx, ty = fx - ix, fy - iy
        tx, ty = tx * tx * (3 - 2 * tx), ty * ty * (3 - 2 * ty)
        v00, v10 = hash2(ix, iy), hash2(ix + 1, iy)
        v01, v11 = hash2(ix, iy + 1), hash2(ix + 1, iy + 1)
        total += amp * ((v00 * (1 - tx) + v10 * tx) * (1 - ty) + (v01 * (1 - tx) + v11 * tx) * ty)
        norm += amp
        amp *= 0.5
        s *= 0.5
    return total / norm


def water_channels(depth, near, impact, noise, p, downstream=None):
    """Global shape RGBA (0..1 floats) from per-texel measurements.

    depth:  water depth below the surface (scene units; 0 at/inside the bank)
    near:   distance to the nearest interacting geometry (scene units)
    impact: 0..1, how directly the flow runs into that geometry (0 if no flow)
    noise:  0..1 breakup noise
    p:      dict of parameters (see keys below)
    downstream: optional distance down the river from its start (scene units; inf = unknown), for the
            displacement / choppiness start multipliers
    R displacement, G choppiness, B foam, A opacity.
    """
    depth = np.maximum(np.asarray(depth, dtype=np.float64), 0.0)
    near = np.maximum(np.asarray(near, dtype=np.float64), 0.0)
    # 1 right at an obstacle / bank, fading to 0 at foam_width
    prox = 1.0 - smoothstep(0.0, max(p["foam_width"], 1e-6), near)
    calm = 1.0 - smoothstep(0.0, max(p["calm_width"], 1e-6), near)

    def start_boost(key):
        m = float(p.get(key, 0.0))
        if downstream is None or m <= 0.0:
            return 0.0
        d = np.asarray(downstream, dtype=np.float64)
        fade = 1.0 - smoothstep(0.0, max(float(p.get(key + "_length", 20.0)), 1e-6), np.where(np.isfinite(d), d, 1e30))
        return m * fade

    # start multiplier: pushes the strength toward full at the river's start, fading downstream
    strength = p["disp_strength"]
    strength = strength + (1.0 - strength) * start_boost("disp_start")
    disp = strength * smoothstep(0.0, p["disp_full_depth"], depth)
    disp = disp * (1.0 - p["disp_calm"] * calm)

    chop = p["chop_base"] + p["chop_boost"] * np.maximum(prox, impact * p["flow_influence"])
    b = start_boost("chop_start")
    chop = chop + (1.0 - np.clip(chop, 0.0, 1.0)) * b

    foam = np.maximum(prox, impact * p["flow_influence"]) * p["foam_opacity"]
    if p["foam_breakup"] > 0:
        foam = foam * (1.0 - p["foam_breakup"] + p["foam_breakup"] * smoothstep(0.25, 0.75, noise))
    shallow = 1.0 - smoothstep(0.0, max(p["foam_shallow_depth"], 1e-6), depth)
    foam = np.maximum(foam, shallow * p["foam_opacity"] * p["foam_shallow"])
    foam = foam * p.get("foam_strength", 1.0)

    # opacity (bankalpha): overall level, faded toward the banks / shallows by shore_fade
    deep = smoothstep(0.0, max(p["opacity_full_depth"], 1e-6), depth)
    alpha = p["opacity"] * (1.0 - p["opacity_shore_fade"] * (1.0 - deep))

    # foam fades out with the bankalpha: 0 = not at all, 1 = foam x bankalpha
    k = float(np.clip(p.get("foam_bank_fade", 0.0), 0.0, 1.0))
    if k > 0.0:
        foam = foam * (1.0 - k * (1.0 - np.clip(alpha, 0.0, 1.0)))

    return np.clip(np.stack([disp, chop, foam, alpha], axis=-1), 0.0, 1.0)


# ============================================================================
# Colour painting (Blender texture-paint blend modes) and smear
# ============================================================================

# Blender's brush blend modes, in Blender's own order and with its identifiers.
BLEND_MODES = [
    ("MIX", "Mix", "Paint the colour over the texture"),
    None,
    ("DARKEN", "Darken", "Keep whichever is darker"),
    ("MUL", "Multiply", "Multiply"),
    ("COLORBURN", "Color Burn", "Darken by increasing contrast"),
    ("LINEARBURN", "Linear Burn", "Darken by decreasing brightness"),
    None,
    ("LIGHTEN", "Lighten", "Keep whichever is lighter"),
    ("SCREEN", "Screen", "Screen"),
    ("COLORDODGE", "Color Dodge", "Lighten by decreasing contrast"),
    ("ADD", "Add", "Add"),
    None,
    ("OVERLAY", "Overlay", "Overlay"),
    ("SOFTLIGHT", "Soft Light", "Soft light"),
    ("HARDLIGHT", "Hard Light", "Hard light"),
    ("VIVIDLIGHT", "Vivid Light", "Vivid light"),
    ("LINEARLIGHT", "Linear Light", "Linear light"),
    ("PINLIGHT", "Pin Light", "Pin light"),
    None,
    ("DIFFERENCE", "Difference", "Difference"),
    ("EXCLUSION", "Exclusion", "Exclusion"),
    ("SUB", "Subtract", "Subtract"),
    None,
    ("HUE", "Hue", "Take the brush's hue"),
    ("SATURATION", "Saturation", "Take the brush's saturation"),
    ("COLOR", "Color", "Take the brush's hue and saturation"),
    ("LUMINOSITY", "Value", "Take the brush's value (brightness)"),
    None,
    ("ERASE_ALPHA", "Erase Alpha", "Lower the texture's alpha"),
    ("ADD_ALPHA", "Add Alpha", "Raise the texture's alpha"),
]


def _rgb_to_hsv(c):
    r, g, b = c[..., 0], c[..., 1], c[..., 2]
    mx = np.max(c[..., :3], axis=-1)
    mn = np.min(c[..., :3], axis=-1)
    d = mx - mn
    s = np.where(mx > 1e-12, d / np.maximum(mx, 1e-12), 0.0)
    safe = np.maximum(d, 1e-12)
    h = np.where(mx == r, ((g - b) / safe) % 6.0,
                 np.where(mx == g, (b - r) / safe + 2.0, (r - g) / safe + 4.0)) / 6.0
    h = np.where(d > 1e-12, h, 0.0)
    return h, s, mx


def _hsv_to_rgb(h, s, v):
    h6 = (h % 1.0) * 6.0
    i = np.floor(h6).astype(int) % 6
    f = h6 - np.floor(h6)
    p, q, t = v * (1 - s), v * (1 - s * f), v * (1 - s * (1 - f))
    choices = [(v, t, p), (q, v, p), (p, v, t), (p, q, v), (t, p, v), (v, p, q)]
    out = np.zeros(h.shape + (3,))
    for k, (r, g, b) in enumerate(choices):
        m = i == k
        out[m] = np.stack([np.broadcast_to(r, h.shape)[m], np.broadcast_to(g, h.shape)[m],
                           np.broadcast_to(b, h.shape)[m]], axis=-1)
    return out


def blend_rgb(a, b, mode):
    """Blender blend of base a [...,3] with brush colour b [...,3] (both 0..1) -> [...,3]."""
    if mode == "MIX":
        return np.broadcast_to(b, a.shape).astype(np.float64)
    if mode == "DARKEN":
        return np.minimum(a, b)
    if mode == "LIGHTEN":
        return np.maximum(a, b)
    if mode == "MUL":
        return a * b
    if mode == "SCREEN":
        return 1.0 - (1.0 - a) * (1.0 - b)
    if mode == "ADD":
        return np.minimum(a + b, 1.0)
    if mode == "SUB":
        return np.maximum(a - b, 0.0)
    if mode == "COLORBURN":
        bb = np.broadcast_to(b, a.shape)
        return np.where(bb <= 0.0, 0.0, 1.0 - np.minimum(1.0, (1.0 - a) / np.maximum(bb, 1e-12)))
    if mode == "LINEARBURN":
        return np.maximum(a + b - 1.0, 0.0)
    if mode == "COLORDODGE":
        bb = np.broadcast_to(b, a.shape)
        return np.where(bb >= 1.0, 1.0, np.minimum(1.0, a / np.maximum(1.0 - bb, 1e-12)))
    if mode == "OVERLAY":
        return np.where(a > 0.5, 1.0 - 2.0 * (1.0 - a) * (1.0 - b), 2.0 * a * b)
    if mode == "HARDLIGHT":
        return np.where(np.broadcast_to(b, a.shape) > 0.5, 1.0 - 2.0 * (1.0 - a) * (1.0 - b), 2.0 * a * b)
    if mode == "SOFTLIGHT":
        screen = 1.0 - (1.0 - a) * (1.0 - b)
        return (1.0 - a) * a * b + a * screen
    if mode == "VIVIDLIGHT":
        bb = np.broadcast_to(b, a.shape)
        hi = np.minimum(a / np.maximum(2.0 * (1.0 - bb), 1e-12), 1.0)
        lo = np.maximum(1.0 - (1.0 - a) / np.maximum(2.0 * bb, 1e-12), 0.0)
        out = np.where(bb > 0.5, hi, lo)
        out = np.where(bb >= 1.0, np.where(a <= 0.0, 0.5, 1.0), out)
        return np.where(bb <= 0.0, np.where(a >= 1.0, 0.5, 0.0), out)
    if mode == "LINEARLIGHT":
        return np.clip(a + 2.0 * b - 1.0, 0.0, 1.0)
    if mode == "PINLIGHT":
        bb = np.broadcast_to(b, a.shape)
        return np.where(bb > 0.5, np.maximum(a, 2.0 * (bb - 0.5)), np.minimum(a, 2.0 * bb))
    if mode == "DIFFERENCE":
        return np.abs(a - b)
    if mode == "EXCLUSION":
        return np.clip(a + b - 2.0 * a * b, 0.0, 1.0)
    if mode in {"HUE", "SATURATION", "COLOR", "LUMINOSITY"}:
        h1, s1, v1 = _rgb_to_hsv(a)
        h2, s2, v2 = _rgb_to_hsv(np.broadcast_to(b, a.shape))
        if mode == "HUE":
            return np.where((s1 > 1e-6)[..., None], _hsv_to_rgb(h2, s1, v1), a)
        if mode == "SATURATION":
            return np.where((s1 > 1e-6)[..., None], _hsv_to_rgb(h1, s2, v1), a)
        if mode == "COLOR":
            return _hsv_to_rgb(h2, s2, v1)
        return _hsv_to_rgb(h1, s1, v2)
    return np.broadcast_to(b, a.shape).astype(np.float64)


def blend_rgba(base, color, fac, mode, lock_alpha=False):
    """One Blender brush blend: base [...,4] uint8, color 3 floats 0..1, fac [...] 0..1 -> [...,4] uint8.

    Mix composites the colour over the texture like Blender (painting on transparent
    texels makes them opaque) unless lock_alpha; the other colour modes keep alpha;
    Erase / Add Alpha change only alpha.
    """
    a = base.astype(np.float64) / 255.0
    rgb, al = a[..., :3], a[..., 3]
    col = np.asarray(color, dtype=np.float64)[:3]
    t = np.clip(fac, 0.0, 1.0)
    if mode == "ERASE_ALPHA":
        out_rgb, out_a = rgb, np.maximum(al - t, 0.0)
    elif mode == "ADD_ALPHA":
        out_rgb, out_a = rgb, np.minimum(al + t, 1.0)
    elif mode == "MIX" and not lock_alpha:
        out_a = (1.0 - t) * al + t
        w = (1.0 - t) * al
        out_rgb = (w[..., None] * rgb + t[..., None] * col) / np.maximum(out_a, 1e-12)[..., None]
        out_rgb = np.where((out_a > 1e-12)[..., None], out_rgb, rgb)
    else:
        out_rgb = rgb + (blend_rgb(rgb, col, mode) - rgb) * t[..., None]
        out_a = al
    out = np.concatenate([out_rgb, out_a[..., None]], axis=-1)
    return np.clip(np.round(out * 255.0), 0, 255).astype(np.uint8)


def dab_color(buf, center, tex_to_brush, value_fn, strength_percent, color, mode, stroke=None,
              lock_alpha=False):
    """Paint one colour dab with a Blender blend mode.

    Without accumulation (stroke given) the strongest brush value that reached a
    texel during the stroke is blended once against the texel's pre-stroke value,
    like Blender's texture paint; with stroke=None each dab blends on what's there.
    """
    fp = footprint(buf.shape, center, tex_to_brush, value_fn)
    if fp is None:
        return None
    ys, xs, v = fp
    a = np.clip(np.round(v * (float(strength_percent) / 100.0) * 255.0), 0, 255).astype(np.uint8)
    if not a.any():
        return None
    h, w = buf.shape[:2]
    rows, cols = ys % h, xs % w
    ix = np.ix_(rows, cols)
    if stroke is None:
        base, amax = buf[ix], a
    else:
        snap, tmax = stroke
        amax = np.maximum(tmax[ix], a)
        tmax[ix] = amax
        base = snap[ix]
    new = blend_rgba(base, color, amax.astype(np.float64) / 255.0, mode, lock_alpha)
    block = buf[ix]
    hit = amax > 0
    block[hit] = new[hit]
    buf[ix] = block
    return rows


def sample_bilinear(buf, x, y, chans):
    """Bilinear sample of buf (wrapping) at texel coords x, y (centres at i + 0.5) -> [..., len(chans)]."""
    h, w = buf.shape[:2]
    fx, fy = x - 0.5, y - 0.5
    x0, y0 = np.floor(fx).astype(np.int64), np.floor(fy).astype(np.int64)
    tx, ty = (fx - x0)[..., None], (fy - y0)[..., None]
    x0w, x1w, y0w, y1w = x0 % w, (x0 + 1) % w, y0 % h, (y0 + 1) % h
    c = buf[..., chans].astype(np.float64)
    top = c[y0w, x0w] * (1 - tx) + c[y0w, x1w] * tx
    bot = c[y1w, x0w] * (1 - tx) + c[y1w, x1w] * tx
    return top * (1 - ty) + bot * ty


def smear_dab(buf, center, tex_to_brush, value_fn, strength_percent, delta, chans):
    """Blender-style smear: drag the texture along the stroke.

    Each texel under the brush moves toward the texel `delta` behind it (the
    stroke's movement since the last dab, in texels) by brush value * strength.
    Reads a copy, so a dab never smears its own output.  Returns touched rows.
    """
    fp = footprint(buf.shape, center, tex_to_brush, value_fn)
    if fp is None:
        return None
    ys, xs, v = fp
    a = np.clip(v * (float(strength_percent) / 100.0), 0.0, 1.0)
    if not (a > 0).any():
        return None
    h, w = buf.shape[:2]
    gx = (xs + 0.5)[None, :] - float(delta[0])
    gy = (ys + 0.5)[:, None] - float(delta[1])
    gx, gy = np.broadcast_to(gx, a.shape), np.broadcast_to(gy, a.shape)
    src = sample_bilinear(buf.copy(), gx, gy, chans)
    ix = np.ix_(ys % h, xs % w)
    block = buf[ix]
    old = block[..., chans].astype(np.float64)
    new = old + (src - old) * a[..., None]
    block[..., chans] = np.clip(np.round(new), 0, 255).astype(np.uint8)
    buf[ix] = block
    return ys % h
