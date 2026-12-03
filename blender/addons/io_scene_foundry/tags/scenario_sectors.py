"""Reach's world-space polygon trigger volumes and their authored limits."""
from dataclasses import dataclass, replace
from math import isclose, isfinite, pi
import struct

from .scenario_trigger_anchors import Anchor
from .scenario_volume_templates import Template


@dataclass(frozen=True)
class TriggerSector:
    index: int
    name: str
    position: tuple
    forward: tuple
    up: tuple
    points: tuple
    height: float
    z_sink: float
    anchor: Anchor | None = None
    template: Template | None = None
    folder: tuple | None = None


def read(document, row, index):
    return TriggerSector(index, document.value(row, 'name'),
        *(tuple(document.value(row, name).to_array()) for name in ('position', 'forward', 'up')),
        tuple(tuple(document.value(p, 'position').to_array()) for p in document.block(row, 'sector points')),
        document.value(row, 'extents').z, document.value(row, 'z sink'))


def bounds(sector):
    """Native sectors use a single horizontal floor and ceiling for the ring."""
    return min(p[2] for p in sector.points) - sector.z_sink, max(p[2] for p in sector.points) + sector.height


def cross(a, b, c):
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def signed_area(points):
    origin = points[0]
    return sum(cross(origin, a, b) for a, b in zip(points[1:-1], points[2:])) * 0.5


def counterclockwise(sector):
    """Reach's collision builder requires CCW points viewed from above."""
    # Keep the first point as the anchor when reversing a user-drawn outline.
    points = tuple(struct.unpack('<3f', struct.pack('<3f', *p)) for p in sector.points)
    return (replace(sector, points=sector.points[:1] + sector.points[:0:-1])
            if signed_area(points) < 0 else sector)


def validate(sector):
    points = sector.points
    if not 3 <= len(points) <= 32:
        raise ValueError(f'{sector.name}: a sector needs 3–32 outline points.')
    values = (*sector.position, *sector.forward, *sector.up, sector.height, sector.z_sink,
              *(n for point in points for n in point))
    try:
        rounded = struct.unpack(f'<{len(values)}f', struct.pack(f'<{len(values)}f', *values))
    except (OverflowError, struct.error) as exc:
        raise ValueError(f'{sector.name}: sector coordinates exceed the supported range.') from exc
    if not all(map(isfinite, rounded)):
        raise ValueError(f'{sector.name}: sector coordinates must be finite.')
    # Validate the positions the engine will receive, including precision loss
    # when a small outline sits a long way from the origin.
    points = tuple(rounded[i:i + 3] for i in range(11, len(rounded), 3))
    height, sink = rounded[9:11]
    if height < 0 or sink < 0 or max(p[2] for p in points) + height - min(p[2] for p in points) + sink <= 1e-6:
        raise ValueError(f'{sector.name}: the sector needs a positive total height and non-negative height and sink.')
    if abs(signed_area(points)) <= 1e-7:
        raise ValueError(f'{sector.name}: the sector outline has no horizontal area.')
    edges = list(zip(points, points[1:] + points[:1]))
    for i, (a, b) in enumerate(edges):
        if (b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2 < 1e-10:
            raise ValueError(f'{sector.name}: consecutive points must have different horizontal positions.')
        for j, (c, d) in enumerate(edges):
            if j <= i or j == i + 1 or (i == 0 and j == len(edges) - 1):
                continue
            # Inclusive intersection also rejects a repeated non-adjacent vertex.
            if (max(a[0], b[0]) + 1e-7 < min(c[0], d[0]) or max(c[0], d[0]) + 1e-7 < min(a[0], b[0])
                    or max(a[1], b[1]) + 1e-7 < min(c[1], d[1]) or max(c[1], d[1]) + 1e-7 < min(a[1], b[1])):
                continue
            if cross(a, b, c) * cross(a, b, d) <= 0 and cross(c, d, a) * cross(c, d, b) <= 0:
                raise ValueError(f'{sector.name}: the sector outline crosses or touches itself.')


def changed(a, b):
    if len(a.points) != len(b.points):
        return True
    av = (*a.position, *a.forward, *a.up, a.height, a.z_sink, *(v for p in a.points for v in p))
    bv = (*b.position, *b.forward, *b.up, b.height, b.z_sink, *(v for p in b.points for v in p))
    return any(not isclose(x, y, rel_tol=5e-7, abs_tol=1e-5) for x, y in zip(av, bv))


def patch(document, row, sector):
    for name in ('position', 'forward', 'up'):
        field = document.required_field(row, name)
        field.set(type(field.value)(*getattr(sector, name)))
    field = document.required_field(row, 'extents')
    field.set(type(field.value)(field.value.x, field.value.y, sector.height))
    document.required_field(row, 'z sink').set(sector.z_sink)
    points = document.block(row, 'sector points')
    if len(points) == len(sector.points):
        # Surface normals are editor snapping metadata, not the prism walls.
        # Keep them when adjusting an existing ring.
        for target, position in zip(points, sector.points):
            field = document.required_field(target, 'position')
            field.set(type(field.value)(*position))
    else:
        originals = {tuple(document.value(p, 'position').to_array()): points.snapshot(i)
                     for i, p in enumerate(points)}
        points.clear()
        for position in sector.points:
            index = points.paste(len(points), originals[position]) if position in originals else points.add()
            target = points[index]
            field = document.required_field(target, 'position')
            field.set(type(field.value)(*position))
            if position not in originals:
                normal = document.required_field(target, 'normal')
                normal.set(type(normal.value)(0, pi * .5))
    # These are generated from the outline. Never retain old collision planes.
    document.block(row, 'runtime triangles').clear()
    lower, upper = bounds(sector)
    for axis, dimension in zip('xyz', range(3)):
        lo = lower if axis == 'z' else min(p[dimension] for p in sector.points)
        hi = upper if axis == 'z' else max(p[dimension] for p in sector.points)
        document.required_field(row, f'runtime sector bounds {axis}0').set(lo)
        document.required_field(row, f'runtime sector bounds {axis}1').set(hi)
