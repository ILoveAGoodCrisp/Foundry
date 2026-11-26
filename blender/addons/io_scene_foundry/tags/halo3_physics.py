"""Recover editable convex geometry from Tool's reduced collision core."""
from math import atan2, copysign, isclose, isfinite, sqrt


def _dot(a, b):
    return sum(x*y for x, y in zip(a, b))


def _cross(a, b):
    return (a[1]*b[2]-a[2]*b[1], a[2]*b[0]-a[0]*b[2], a[0]*b[1]-a[1]*b[0])


def _core_volume(points, planes):
    """Measure the convex core independently of Tool's small-shape fallback."""
    origin = tuple(sum(p[i] for p in points)/len(points) for i in range(3))
    tolerance = max(abs(v) for p in points for v in p) * 2e-6 + 1e-10
    volume, seen = 0., set()
    for normal, distance in planes:
        if len(normal) != 3 or not all(isfinite(v) for v in (*normal, distance)):
            raise ValueError('Invalid Halo 3 convex physics plane')
        indices = tuple(i for i, p in enumerate(points) if abs(_dot(normal, p)+distance) < tolerance)
        if len(indices) < 3 or indices in seen:
            continue
        seen.add(indices)
        face = [tuple(points[j][i]-origin[i] for i in range(3)) for j in indices]
        center = tuple(sum(p[i] for p in face)/len(face) for i in range(3))
        u = tuple(face[0][i]-center[i] for i in range(3))
        v = _cross(normal, u)
        length = sqrt(_dot(v, v))
        if length == 0:
            continue
        v = tuple(x*sqrt(_dot(u, u))/length for x in v)
        face.sort(key=lambda p: atan2(_dot(p, v)-_dot(center, v), _dot(p, u)-_dot(center, u)))
        volume += sum(abs(_dot(face[0], _cross(face[i], face[i+1])))/6 for i in range(1, len(face)-1))
    if volume <= 0:
        raise ValueError('Cannot measure Halo 3 convex physics core')
    return volume


def authoring_vertices(points, radius, center, *, volume=None, planes=(), inertia=None):
    """Undo Tool's per-coordinate radius reduction, in unscaled tag units.

    Tool moves each coordinate toward the bounding-box center by the radius,
    clamping at the center. This is an axis offset, not a uniform scale or an
    offset along face normals. Clamped coordinates have lost their original
    value; leaving them at the center reproduces the same compiled core.
    """
    points = [tuple(point) for point in points]
    center = tuple(center)
    if (len(center) != 3 or not isfinite(radius) or radius < 0
            or any(not isfinite(v) for v in center)
            or any(len(point) != 3 or any(not isfinite(v) for v in point) for point in points)
            or len(set(points)) < 4):
        raise ValueError('Invalid Halo 3 convex physics geometry')
    if any(not min(p[i] for p in points) <= center[i] <= max(p[i] for p in points)
           for i in range(3)):
        raise ValueError('Halo 3 convex physics center is outside its bounds')
    if inertia is not None:
        if (len(inertia) != 3 or any(len(row) != 3 for row in inertia)
                or any(not isfinite(value) for row in inertia for value in row)):
            raise ValueError('Invalid convex physics inertia')
        # Reach and Halo 4 store the rounded hull's mass properties after
        # reduction. The unreduced small-shape fallback uses a box whose
        # half extents are clamped to the radius, then padded by that radius.
        # This also applies to a non-box core.
        half = [max((max(p[i] for p in points) - min(p[i] for p in points)) * .5, radius) + radius
                for i in range(3)]
        diagonal = [(half[(i + 1) % 3] ** 2 + half[(i + 2) % 3] ** 2) / 3 for i in range(3)]
        if all(isclose(inertia[i][j], diagonal[i] if i == j else 0., rel_tol=1e-4, abs_tol=1e-9)
               for i in range(3) for j in range(3)):
            return points
    elif planes:
        if volume is None or not isfinite(volume) or volume < 0:
            raise ValueError('Invalid Halo 3 convex physics volume')
        # If reduction would collapse a thin hull, Tool can retain the input
        # core and use a larger fallback volume/inertia. Expanding that core
        # would preserve its outline but change those physical properties.
        core_volume = _core_volume(points, planes)
        if volume > core_volume * 1.0001 + 1e-12:
            return points
    return [tuple(value if value == center[i] else value + copysign(radius, value - center[i])
                  for i, value in enumerate(point)) for point in points]
