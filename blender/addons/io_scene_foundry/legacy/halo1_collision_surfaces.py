"""Choose diagonals on flat H1 instance cuts without removing render vertices."""

from collections import defaultdict
from dataclasses import replace
from math import dist

from mathutils import Vector

from ..foundry_output import _raise_if_cancel_requested


# Re-score complete coplanar patches. Avoid quadratic searches on a whole BSP floor.
_MAX_PATCH_TRIANGLES = 192
_MAX_SURFACE_EDGES = 8


def _edge_key(a, b):
    return (a, b) if a < b else (b, a)


def _edges(tri):
    a, b, c = tri
    return ((a, b), (b, c), (c, a))


def _neighbors(faces):
    pending = {}
    for i, tri in enumerate(faces):
        for a, b in _edges(tri):
            other = pending.pop((b, a), None)
            if other is None:
                pending[a, b] = i
            else:
                yield a, b, i, other


def _turn(a, b, c):
    return (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])


def _surface_count(faces, xy):
    # Like Reach's reduce_collision_geometry, try longer shared edges first.
    # Stock CE tests cap polygons at eight edges and allow much shallower
    # turns than Reach's five degrees. Discount nearly straight corners.
    def convex(a, b, c):
        x, y, z = xy[a], xy[b], xy[c]
        return _turn(x, y, z) > 0.1 * max(dist(x, y), dist(y, z))

    parent = list(range(len(faces)))
    polygons = faces.copy()
    count = len(faces)
    for a, b, i, j in sorted(_neighbors(faces), key=lambda edge: -dist(edge[0], edge[1])):
        while parent[i] != i:
            i = parent[i]
        while parent[j] != j:
            j = parent[j]
        left, right = polygons[i], polygons[j]
        if i == j or len(left) + len(right) - 2 > _MAX_SURFACE_EDGES:
            continue
        k, m = left.index(a), right.index(b)
        if not (convex(left[k-1], a, right[(m+2) % len(right)]) and
                convex(right[m-1], b, left[(k+2) % len(left)])):
            continue
        # Splice the two boundary loops, discarding just the shared edge.
        left = left[k:] + left[:k]
        right = right[m:] + right[:m]
        polygons[i] = left[1:] + (a,) + right[2:]
        parent[j] = i
        count -= 1
    return count


def _compatible(a, b, c, d, x, y):
    # On a convex planar quad the maximum change in a linearly interpolated
    # attribute is at the crossing of the two diagonals. Test every UV map,
    # including lighting, and keep sharp normals and color gradients intact.
    if not (a.influences == b.influences == c.influences == d.influences and
            a.region == b.region == c.region == d.region and
            len(a.uvs) == len(b.uvs) == len(c.uvs) == len(d.uvs)):
        return False

    # Use the actual corners for interpolation, before rounding them for Tool.
    pa, pb, pc, pd = ((v.position[x], v.position[y]) for v in (a, b, c, d))
    total = _turn(pa, pb, pc) + _turn(pb, pa, pd)
    if total <= 0:
        return False
    t = _turn(pc, pa, pd) / total
    u = _turn(pa, pb, pc) / total
    if not (0 < t < 1 and 0 < u < 1):
        return False

    def matches(first, second, third, fourth, *, uv=False):
        if not len(first) == len(second) == len(third) == len(fourth):
            return False
        for p, q, r, s in zip(first, second, third, fourth):
            tolerance = 1e-6
            if uv:
                # Allow float32 roundoff on tiled UVs, bounded even at extreme scales.
                tolerance = min(5e-5, max(tolerance, max(abs(p), abs(q), abs(r), abs(s)) * 2**-23))
            if abs((p + t * (q - p)) - (r + u * (s - r))) > tolerance:
                return False
        return True

    if not matches(a.position, b.position, c.position, d.position):
        return False
    if not matches(a.normal, b.normal, c.normal, d.normal):
        return False
    if not (a.color == b.color == c.color == d.color):
        if not all((a.color, b.color, c.color, d.color)) or not matches(a.color, b.color, c.color, d.color):
            return False
    return all(matches(*layer, uv=True) for layer in zip(a.uvs, b.uvs, c.uvs, d.uvs))


def _optimize_patch(indices, triangles, vertices, points, normal, cuts, incidence, min_altitude):
    # Orient the dominant-axis projection so all turns inside a triangle are positive.
    axis = max(range(3), key=lambda k: abs(normal[k]))
    x, y = (axis + 1) % 3, (axis + 2) % 3
    if normal[axis] < 0:
        x, y = y, x
    faces = [tuple(points[k] for k in triangles[i].vertices) for i in indices]
    xy = {p: (p[x], p[y]) for tri in faces for p in tri}
    corners = [dict(zip(face, triangles[i].vertices)) for i, face in zip(indices, faces)]

    def flips(current, ids, near=None):
        for a, b, i, j in _neighbors(current):
            if near and i not in near and j not in near:
                continue
            c = current[i][current[i].index(a)-1]
            d = current[j][current[j].index(b)-1]
            if not cuts.intersection((a, b, c, d)) or _edge_key(c, d) in incidence:
                continue
            # The patch can reach both sides of a branched edge by another path.
            if len(incidence.get(_edge_key(a, b), ())) > 2:
                continue
            # Never cross a split in any of the original corner attributes.
            if any(vertices[ids[i][p]] != vertices[ids[j][p]] for p in (a, b)):
                continue
            area1 = _turn(xy[c], xy[a], xy[d])
            area2 = _turn(xy[c], xy[d], xy[b])
            if min(area1, area2) <= 0:
                continue
            old1 = _turn(xy[a], xy[b], xy[c])
            old2 = _turn(xy[b], xy[a], xy[d])
            if min(old1, old2) <= 0:
                continue
            ac, ad, bc, bd = dist(a, c), dist(a, d), dist(b, c), dist(b, d)
            diagonal, previous = dist(c, d), dist(a, b)
            height = min(area1 / max(diagonal, ac, ad), area2 / max(diagonal, bc, bd))
            old_height = min(old1 / max(previous, ac, bc), old2 / max(previous, ad, bd))
            # Reject Tool slivers and avoid making already thin cuts thinner.
            if height < min_altitude or height < min(0.02 * diagonal, old_height):
                continue
            va, vb, vc, vd = ids[i][a], ids[j][b], ids[i][c], ids[j][d]
            if not _compatible(vertices[va], vertices[vb], vertices[vc], vertices[vd], x, y):
                continue
            trial, trial_ids = current.copy(), ids.copy()
            trial[i], trial[j] = (c, a, d), (c, d, b)
            trial_ids[i], trial_ids[j] = {c: vc, a: va, d: vd}, {c: vc, d: vd, b: vb}
            yield trial, trial_ids, (i, j), height

    initial = score = _surface_count(faces, xy)
    while score > 1:
        _raise_if_cancel_requested()
        best = (score, 0)
        for trial, ids, pair, height in flips(faces, corners):
            count = _surface_count(trial, xy)
            if count < score and (count, -height) < best:
                best, replacement = (count, -height), (trial, ids)
            elif count == score:
                # A neutral flip can expose a better diagonal next door.
                for other, other_ids, _, second in flips(trial, ids, pair):
                    key = _surface_count(other, xy), -min(height, second)
                    if key[0] < score and key < best:
                        best, replacement = key, (other, other_ids)
        if best[0] == score:
            break
        faces, corners = replacement
        score = best[0]

    if score < initial:
        for i, face, ids in zip(indices, faces, corners):
            tri = tuple(ids[p] for p in face)
            if tri != triangles[i].vertices:
                triangles[i] = replace(triangles[i], vertices=tri)
                # Reserve new diagonals against reuse by a different patch.
                for a, b in _edges(face):
                    incidence.setdefault(_edge_key(a, b), [])
    return initial - score


def optimize_cut_surfaces(triangles, vertices, points, sealing, cuts, min_altitude):
    """Try local edge flips only on coplanar, same-material sealing patches."""
    incidence = defaultdict(list)
    normals = {}
    candidates = []
    for i, face in enumerate(triangles):
        tri = tuple(points[k] for k in face.vertices)
        for a, b in _edges(tri):
            incidence[_edge_key(a, b)].append(i)
        if sealing[face.material]:
            a, b, c = map(Vector, tri)
            normals[i] = (b - a).cross(c - a).normalized()
            if cuts.intersection(tri):
                candidates.append(i)

    visited = set()
    saved = 0
    for seed in candidates:
        if seed in visited:
            continue
        normal = normals[seed]
        neighbors = [seed]
        visited.add(seed)
        for i in neighbors:
            face = triangles[i]
            for a, b in _edges(tuple(points[k] for k in face.vertices)):
                uses = incidence[_edge_key(a, b)]
                if len(uses) != 2:
                    continue
                j = uses[0] if uses[1] == i else uses[1]
                if (j not in visited and triangles[j].material == face.material and triangles[j].region == face.region
                        and normal.dot(normals[j]) > 0.9999999):
                    visited.add(j)
                    neighbors.append(j)
        if 3 <= len(neighbors) <= _MAX_PATCH_TRIANGLES:
            saved += _optimize_patch(sorted(neighbors), triangles, vertices, points, normal, cuts,
                                     incidence, min_altitude)
    return saved
