"""Perspective projection and viewport crop for a differently sized game window."""
import math


def projection(x_scale, view_size, frame_size, offset=(0.0, 0.0)):
    vw, vh = view_size
    fw, fh = frame_size
    ox, oy = offset
    if not all(map(math.isfinite, (x_scale, ox, oy))) or x_scale <= 0 or min(vw, vh, fw, fh) <= 0:
        raise ValueError('Live Game View needs a valid perspective projection')
    view_aspect, frame_aspect = vw / vh, fw / fh
    u = min(1.0, view_aspect / frame_aspect)
    v = min(1.0, frame_aspect / view_aspect)
    # Camera view can be panned or use lens shift. Capture enough around the
    # optical axis, then crop to Blender's off-centre projection.
    margin = max(1.0, u * (1 + abs(ox)), v * (1 + abs(oy)))
    u /= margin
    v /= margin
    hfov = 2 * math.atan(1 / (x_scale * u))
    if not math.radians(1) <= hfov <= math.radians(150):
        raise ValueError('Narrow the viewport field of view or match the TagTest window aspect')
    return hfov, ((1-u+u*ox)/2, (1-v-v*oy)/2, (1+u+u*ox)/2, (1+v-v*oy)/2)
