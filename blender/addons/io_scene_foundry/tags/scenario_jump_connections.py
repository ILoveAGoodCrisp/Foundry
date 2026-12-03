"""Directed Reach jump and hoist connections over existing navigation sectors.

Split both rails at sector boundaries. The caller supplies verified floor hits
and Reach's ballistic clearance mask; this does not regenerate BSP navigation.
Unrelated hint indices remain stable. Retired slots are unlinked and reused
so a live edit cannot retarget a seam, door or an actor's unrelated hint index.
"""
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
from math import isfinite
import struct

from .scenario_ai import block, value
from .scenario_resources import _fingerprint

FIELDS = ('sectors', 'vertices', 'pathfinding hints')
CONTROL_BITS = {'magic lift': 1, 'vehicle only': 8, 'railing': 16, 'vault': 32, 'down': 64}


@dataclass(frozen=True)
class Connection:
    source: int
    target: int
    points: tuple
    mask: int
    controls: int = 0


def settings(hint, clearance):
    """Reach 1ff760: authored controls and forced height use different bits."""
    from .scenario_jump_hints import options
    controls = sum(CONTROL_BITS[name] for name in hint.controls)
    if controls & 0x29: return controls, 63  # Authored lift/vehicle/vault override.
    height = options('global_ai_jump_height_enum').index(hint.height)
    if height:
        return controls | 128, (255 << min(height-1, 5)) & 255
    return controls, clearance & 63


def revision(document):
    return sha256(_fingerprint(document.tag.root().field('ai pathfinding data'))).hexdigest()


def lerp(a, b, t):
    return tuple(x + (y-x)*t for x, y in zip(a, b))


def spans(data, hint):
    """Cut rails at every crossed sector edge, including narrow sectors."""
    vertices = [tuple(value(r, 'point').to_array()) for r in block(data, 'vertices')]
    cuts = {0., 1.}
    for offset in (0, 2):
        a, b = hint.points[offset:offset+2]
        dx, dy = b[0]-a[0], b[1]-a[1]
        if dx*dx+dy*dy < 1e-10:
            raise ValueError('Jump takeoff and landing edges must have horizontal width.')
        for link in block(data, 'links'):
            indices = struct.unpack_from('<HH', link.raw)
            if any(i >= len(vertices) for i in indices):
                raise ValueError('Navigation contains an invalid vertex reference.')
            c, d = (vertices[i] for i in indices)
            ex, ey = d[0]-c[0], d[1]-c[1]
            determinant = dx*ey-dy*ex
            if abs(determinant) < 1e-10: continue
            x, y = c[0]-a[0], c[1]-a[1]
            t, u = (x*ey-y*ex)/determinant, (x*dy-y*dx)/determinant
            if 0 < t < 1 and -.00001 <= u <= 1.00001: cuts.add(t)
    ordered = sorted(cuts)
    return [(a, b) for a, b in zip(ordered, ordered[1:]) if b-a > 1e-5]


def projected(hint, interval, hits):
    result = []
    for offset, hit in zip((0, 2), hits):
        normal = hit.normal
        if abs(normal[2]) < .2: raise ValueError('Jump rails require walkable floor surfaces.')
        for t in interval:
            p = lerp(*hint.points[offset:offset+2], t)
            z = hit.position[2] - sum(normal[i]*(p[i]-hit.position[i]) for i in (0, 1))/normal[2]
            result.append((p[0], p[1], z))
    if not all(isfinite(v) for p in result for v in p): raise ValueError('Invalid jump floor projection.')
    return tuple(result)


def vertex_indices(row):
    kind = struct.unpack_from('<h', row)[0]
    if kind == 8:  # A giant rail link stores its target sector before the endpoint vertex.
        return struct.unpack_from('<H', row, 6)
    if kind == 5: return struct.unpack_from('<3H', row, 6)
    return struct.unpack_from('<4H', row, 4) if 1 <= kind <= 6 else ()


def build(data, connections, kind=1, owned=None):
    if kind not in (1, 5): raise ValueError('Unsupported authored navigation connection.')
    sectors = [bytearray(r.raw) for r in block(data, 'sectors')]
    vertices = [bytearray(r.raw) for r in block(data, 'vertices')]
    hints = [bytearray(r.raw) for r in block(data, 'pathfinding hints')]
    free = [i for i, row in enumerate(hints) if struct.unpack_from('<h', row)[0] == kind and (owned is None or i in owned)]
    removed = set(free)

    def skip(index):
        seen = set()
        while index in removed:
            if index in seen: raise ValueError('Navigation contains a cyclic jump hint chain.')
            seen.add(index)
            index = struct.unpack_from('<h', hints[index], 2)[0]
        if index < -1 or index >= len(hints): raise ValueError('Navigation contains an invalid hint chain.')
        return index

    heads = [skip(struct.unpack_from('<h', row, 2)[0]) for row in sectors]
    nexts = [skip(struct.unpack_from('<h', row, 2)[0]) for row in hints]
    # Authored jump/hoist links are sector adjacency, not physical edges. Refuse
    # an unfamiliar graph rather than silently breaking a compiled reference.
    for row in block(data, 'links'):
        if struct.unpack_from('<h', row.raw, 6)[0] in removed:
            raise ValueError('This navigation graph binds an authored hint directly to a polygon edge.')
    if kind == 1 and len(block(data, 'jump seams')):
        raise ValueError('Cross-BSP jump seams require a navigation rebuild.')
    mesh_vertices = {v for row in block(data, 'links') for v in struct.unpack_from('<HH', row.raw)}
    other_vertices = {v for i, row in enumerate(hints) if i not in removed for v in vertex_indices(row)}
    pools = {i: vertex_indices(hints[i]) for i in free}
    used = Counter(v for pool in pools.values() for v in pool)
    for row, head in zip(sectors, heads): struct.pack_into('<h', row, 2, head)
    for i, row in enumerate(hints):
        struct.pack_into('<h', row, 2, -1 if i in removed else nexts[i])
        if i in removed:
            if kind == 1: struct.pack_into('<HH', row, 12, 0, 0xffff)
            else:
                struct.pack_into('<h', row, 4, -1)
                struct.pack_into('<H', row, 12, 0)
    for ordinal, connection in enumerate(connections):
        source, target = connection.source, connection.target
        width = 3 if kind == 5 else 4
        if not (0 <= source < len(sectors) and 0 <= target < len(sectors) and 0 < connection.mask <= (7 if kind == 5 else 255)
                and 0 <= connection.controls < 256 and len(connection.points) == width
                and all(len(p) == 3 and all(isfinite(v) for v in p) for p in connection.points)):
            raise ValueError('Invalid generated navigation connection.')
        index = free[ordinal] if ordinal < len(free) else len(hints)
        if index >= 32767: raise ValueError('Navigation has reached its hint limit.')
        pool = pools.get(index, ())
        if not pool or any(v >= len(vertices) or used[v] != 1 or v in mesh_vertices or v in other_vertices for v in pool):
            pool = tuple(range(len(vertices), len(vertices)+width))
            if pool[-1] >= 65535: raise ValueError('Navigation has reached its vertex limit.')
            vertices.extend(bytearray(12) for _ in pool)
        for v, point in zip(pool, connection.points): vertices[v][:] = struct.pack('<3f', *point)
        head = struct.unpack_from('<h', sectors[source], 2)[0]
        # Reach's climb generator (1ff130) emits type 5: target sector,
        # lower floor vertex, ledge vertex, outward direction vertex, mask.
        row = bytearray(struct.pack('<hh4HBBHhh', 1, head, *pool, connection.controls, connection.mask, target, -1, -1)
                        if kind == 1 else struct.pack('<hhh3HH6x', 5, head, target, *pool, connection.mask))
        if index == len(hints): hints.append(row)
        else: hints[index] = row
        struct.pack_into('<h', sectors[source], 2, index)
    return dict(zip(FIELDS, (tuple(map(bytes, rows)) for rows in (sectors, vertices, hints))))


def apply(document, prepared):
    expected, compiled = prepared
    if revision(document) != expected: raise ValueError('Navigation changed since hint connections were checked. Sync the hints again.')
    apply_rows(document, compiled)


def apply_rows(document, compiled):
    groups = block(document.tag.root(), 'ai pathfinding data')
    for bsp, changes in compiled.items():
        for name, values in changes.items():
            rows = block(groups[bsp], name)
            while len(rows) < len(values): rows.add()
            while len(rows) > len(values): rows.delete(len(rows)-1)
            for row, raw in zip(rows, values):
                if row.raw == raw: continue
                if name == 'sectors':
                    row.field('hint index').set(struct.unpack_from('<h', raw, 2)[0])
                elif name == 'vertices':
                    from .scenario_navigation import set_position
                    set_position(row, 'point', struct.unpack('<3f', raw))
                else:
                    from .scenario_jump_hints import options
                    kind, next_hint, *payload = struct.unpack('<hh4i', raw)
                    row.field('hint type').set(options('hint_type_enum')[kind])
                    row.field('Next hint index').set(next_hint)
                    for i, number in enumerate(payload): row.field(f'hint data {i}').set(number)
    from .scenario_pathfinding import invalidate_task_connectivity
    invalidate_task_connectivity(document.tag.root())
