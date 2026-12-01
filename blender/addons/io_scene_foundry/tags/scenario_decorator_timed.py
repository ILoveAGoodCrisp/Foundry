"""Ordered Reach brush updates collected during one Blender undo operation."""
from collections import deque
from dataclasses import dataclass, replace
from math import cos, isfinite, sin, trunc

import numpy as np

from .scenario_brush import MAX_STROKE
from .scenario_decorator_brush import DEPTH_SCALE, AirbrushClock, DistanceGrid, brush_distance
from . import scenario_decorator_points as points


COMMANDS = frozenset({'TINT', 'AIR_ERASE', 'SCALE', 'SCALE_ADD', 'SCALE_SUBTRACT', 'NORMAL', 'LOCAL_ROTATION'})
ROTATE = frozenset({'NORMAL', 'LOCAL_ROTATION'})
SCALE = frozenset({'SCALE', 'SCALE_ADD', 'SCALE_SUBTRACT'})
MAX_AFFECTED_PER_UPDATE = 1000


@dataclass(frozen=True)
class Stamp:
    position: tuple
    normal: tuple
    count: int
    reverse: bool


class TimedStroke:
    """Queue clocked hits with the pointer and Shift state that earned them."""

    def __init__(self, operation, strength):
        self.clock = AirbrushClock(strength if operation == 'AIR_ERASE' else float(strength > 0))
        self.pixel = None
        self.reverse = False
        self.requests = deque()
        self.pending_count = 0
        self.samples = []
        self.applied_count = 0

    @property
    def full(self):
        return self.applied_count >= MAX_STROKE

    def start(self, now, pixel, reverse):
        self.pixel, self.reverse = pixel, reverse
        self.clock.start(now, inside=pixel is not None)
        self.advance(now)

    def advance(self, now):
        self.clock.advance(now, inside=self.pixel is not None and not self.full)
        count = min(self.clock.take(), self.clock.MAX_ATTEMPTS - self.pending_count,
                    MAX_STROKE - self.applied_count - self.pending_count)
        if count and self.pixel is not None:
            if self.requests and self.requests[-1][:2] == (self.pixel, self.reverse):
                pixel, reverse, previous = self.requests.pop()
                self.requests.append((pixel, reverse, previous + count))
            else:
                self.requests.append((self.pixel, self.reverse, count))
            self.pending_count += count

    def move(self, now, pixel, reverse):
        # Drain elapsed updates at the previous location and direction, even
        # if GPU readback has yet to supply depth for the initial click.
        self.advance(now)
        self.pixel, self.reverse = pixel, reverse

    def stop(self, now):
        self.advance(now)
        self.clock.stop()

    def take(self):
        requests = tuple(self.requests)
        self.requests.clear()
        self.pending_count = 0
        return requests

    def add(self, position, normal, reverse, count):
        position, normal = tuple(position), tuple(normal)
        if self.samples and self.samples[-1].position == position and self.samples[-1].normal == normal and self.samples[-1].reverse == reverse:
            previous = self.samples[-1]
            self.samples[-1] = replace(previous, count=previous.count + count)
        else:
            self.samples.append(Stamp(position, normal, count, reverse))
        self.applied_count += count


def hit_rows(index, candidates, stamp, radius, shape, limit, active):
    nearby = index.nearby(stamp.position)
    reachable = active[candidates[nearby]]
    rows = candidates[nearby[reachable]]
    distance = brush_distance(index.positions[nearby[reachable]] - stamp.position, stamp.normal, shape)
    inside = np.flatnonzero(distance < radius)
    if len(inside) > limit:
        # Reach walks each source block in row order, with a shared cap across
        # sets. Partitioning is sufficient because output retains row order.
        inside = inside[np.argpartition(rows[inside], limit - 1)[:limit]]
    return rows[inside], distance[inside]


def turn_update(data, rows, axis, angle, *, local):
    q = data['rotation'][rows].astype(np.float64)
    scalar, vector = cos(angle * .5), np.array(axis) * sin(angle * .5)
    axis_cross = np.cross(q[:, :3], vector)
    result = np.column_stack((scalar * q[:, :3] + q[:, 3, None] * vector + (axis_cross if local else -axis_cross),
                              scalar * q[:, 3] - q[:, :3] @ vector))
    lengths = np.linalg.norm(result, axis=1)
    if not np.isfinite(lengths).all() or np.any(lengths < 1e-6):
        raise ValueError('Repair invalid decorator orientations before turning them.')
    data['rotation'][rows] = result / lengths[:, None]


def apply_timed(cat, stamps, metadata, radius, sets, operation, *, strength, shape, feather,
                tint=(1., 1., 1.), angle_snap=0., clamp_scale=False):
    """Apply the verified Reach update formulas while preserving unrelated rows."""
    if (operation not in COMMANDS or shape not in DEPTH_SCALE or not isfinite(radius) or radius <= 0
            or not 0 <= strength <= 1 or not 0 <= feather <= 1 or not isfinite(angle_snap) or angle_snap < 0
            or any(not 0 <= component <= 1 for component in tint)):
        raise ValueError('Invalid timed decorator brush settings.')
    if not strength or not stamps:
        return cat
    if any(stamp.count < 1 for stamp in stamps) or sum(stamp.count for stamp in stamps) > MAX_STROKE:
        raise ValueError('The decorator stroke exceeds its update limit.')
    rate = max(.1, strength)
    field = 'tint' if operation == 'TINT' else 'scale' if operation in SCALE else 'rotation'
    remaining = [stamp.count if operation == 'AIR_ERASE' else MAX_AFFECTED_PER_UPDATE for stamp in stamps]
    extent = radius * max(1., DEPTH_SCALE[shape])
    centers = np.asarray([stamp.position for stamp in stamps])
    low, high = centers.min(axis=0) - extent, centers.max(axis=0) + extent
    from .scenario_decorator_edits import point

    result = []
    for row in cat.sets:
        if row.uid not in sets or not row.rows or not any(remaining):
            result.append(row)
            continue
        types = metadata[row.uid]
        data = points.normalized(row.rows)
        original = data[field].copy() if operation != 'AIR_ERASE' else None
        world = points.display_positions(data, cat.group, types)
        candidates = np.flatnonzero(((world >= low) & (world <= high)).all(axis=1))
        if not len(candidates):
            result.append(row)
            continue
        index = DistanceGrid(world[candidates], extent)
        active = (data['info'][:, 3] & 1) == 0
        changed = np.zeros(len(data), dtype=bool)
        bounds = tuple((max(.001, entry.brush.scale[0]), min(2., entry.brush.scale[1])) for entry in types)
        for i, stamp in enumerate(stamps):
            if not remaining[i]:
                continue
            hit, distance = hit_rows(index, candidates, stamp, radius, shape, remaining[i], active)
            if not len(hit):
                continue
            remaining[i] -= len(hit)
            changed[hit] = True
            if operation == 'AIR_ERASE':
                active[hit] = False
                continue
            weight = np.ones(len(hit)) if feather == 0 else np.minimum(1., (1 - distance / radius) / feather)
            if operation == 'TINT':
                blend = 1 - (1 - rate * weight) ** stamp.count
                color = data['tint'][hit]
                data['tint'][hit] = color + (np.array(tint) - color) * blend[:, None]
            elif operation in SCALE:
                lower, upper = .001, 2.
                if clamp_scale:
                    kinds = data['info'][hit, 0]
                    resolved = [bounds[kind] if kind < len(bounds) and types[kind].valid else (.001, 2.) for kind in kinds]
                    lower, upper = np.asarray(resolved).T
                    if np.any(lower > upper):
                        raise ValueError('A decorator type has scale limits outside Reach’s brush range.')
                if operation == 'SCALE':
                    core = 1 + .1 * rate
                    if stamp.reverse:
                        core = 1 / core
                    factor = 1 + (core - 1) * weight
                    values = np.clip(data['scale'][hit] * factor, lower, upper)
                    data['scale'][hit] = np.clip(values * factor ** (stamp.count - 1), lower, upper)
                else:
                    delta = .1 * rate * weight
                    if stamp.reverse or operation == 'SCALE_SUBTRACT':
                        delta = -delta
                    values = np.clip(data['scale'][hit] + delta, lower, upper)
                    data['scale'][hit] = np.clip(values + delta * (stamp.count - 1), lower, upper)
            else:
                turn = .3 * rate * (-1 if stamp.reverse else 1)
                if angle_snap:
                    turn = trunc(turn / angle_snap) * angle_snap
                if turn:
                    local = operation == 'LOCAL_ROTATION'
                    turn_update(data, hit, (0., 0., 1.) if local else stamp.normal, turn * stamp.count, local=local)

        if operation == 'AIR_ERASE':
            keep = ~changed
            result.append(replace(row, rows=np.frombuffer(row.rows, dtype=points.WIRE)[keep].tobytes(),
                                  ids=np.frombuffer(row.ids, dtype='<u4')[keep].tobytes()) if changed.any() else row)
            continue
        different = data[field] != original
        changed &= different if different.ndim == 1 else different.any(axis=1)
        indices = np.flatnonzero(changed)
        if not len(indices):
            result.append(row)
            continue
        positions = None
        if operation in ROTATE:
            kinds = data['info'][indices, 0]
            if any(kind >= len(types) or not types[kind].valid for kind in kinds):
                raise ValueError('Repair invalid decorator types before rotating their placements.')
            positions = points.authored_positions(world[indices], data['rotation'][indices], kinds, cat.group, types)
        raw = bytearray(row.rows)
        for offset, index in enumerate(indices):
            start = index * 80
            options = {field: data[field][index]}
            if positions is not None:
                options['position'] = positions[offset]
                options['original_point'] = data['origin'][index] + positions[offset] - data['position'][index]
            raw[start:start + 80] = point(row.rows[start:start + 80], **options)
        result.append(replace(row, rows=bytes(raw)))
    return replace(cat, sets=tuple(result))
