"""Recover connected portal volumes from decoded BSP leaf cluster boundaries.

Compiled portal outlines are visibility bounds, not necessarily sealed authoring
polygons. The collision tree and its leaf cluster table retain the actual cuts.
Solid-only branches may inherit their neighbour's cluster: this extends cuts
through walls without changing the classification of any original empty space.
"""
from collections import Counter, defaultdict
from dataclasses import replace
from functools import lru_cache
import math

import numpy as np

from .bsp_collision_tree import unpack_collision_node
from .portal_reconstruction import _area as _projected_area, _clip_2d, _hull, _subtract_convex, reconstruct_portals


def _clip(poly, plane, front):
    distances = [float(np.dot(p, plane[:3]) - plane[3]) for p in poly]
    if not front:
        distances = [-d for d in distances]
    if min(distances) >= -1e-8:
        return poly
    if max(distances) < -1e-8:
        return []
    result = []
    for a, b, da, db in zip(poly, poly[1:] + poly[:1], distances, distances[1:] + distances[:1]):
        if da >= -1e-8:
            result.append(a)
        if da < 0 < db or db < 0 < da:
            result.append(a + (b - a) * (da / (da - db)))
    return result


def _area(poly):
    if len(poly) < 3:
        return 0.0
    origin = poly[0]
    return float(np.linalg.norm(sum((np.cross(a - origin, b - origin)
                 for a, b in zip(poly, poly[1:] + poly[:1])), np.zeros(3)))) / 2


def _cluster_tree(data, *, inherit_solid=True):
    """Collapse uniform-cluster branches, preserving every non-solid leaf."""
    planes, nodes, supers, clusters = (data[k] for k in ('planes', 'nodes', 'supernodes', 'clusters'))
    active = set()

    def combine(plane, back, front):
        if back == front or inherit_solid and front is None:
            return back
        if inherit_solid and back is None:
            return front
        return plane, back, front

    @lru_cache(None)
    def node(index, super_mode=False):
        index &= 0xffffffff
        if index == 0xffffffff:
            return None
        if index & 0x80000000:
            leaf = index & 0x7fffffff
            if leaf >= len(clusters) or clusters[leaf] < 0:
                raise ValueError('Portal BSP has an invalid leaf cluster')
            return clusters[leaf]
        key = index, super_mode
        if key in active:
            raise ValueError('Portal BSP contains a node cycle')
        active.add(key)
        try:
            if super_mode and not index & 0x40000000:
                if index >= len(supers):
                    raise ValueError('Portal BSP has an invalid supernode')
                return supernode(index, 0)
            index &= 0x3fffffff
            if index >= len(nodes):
                raise ValueError('Portal BSP has an invalid node')
            plane, back, front = nodes[index]
            if not 0 <= plane < len(planes):
                raise ValueError('Portal BSP has an invalid plane')
            return combine(plane, node(back), node(front))
        finally:
            active.remove(key)

    @lru_cache(None)
    def supernode(index, slot):
        values, children, dimensions = supers[index]
        if slot >= 15:
            child = children[slot - 15]
            return None if child == 0 else node(child, True)
        axis = (dimensions >> (slot * 2)) & 3
        if axis > 2:
            raise ValueError('Portal BSP has an invalid supernode axis')
        plane = [0.0, 0.0, 0.0, values[slot]]
        plane[axis] = 1.0
        return combine(tuple(plane), supernode(index, slot * 2 + 1),
                       supernode(index, slot * 2 + 2))

    try:
        return node(0, bool(supers))
    finally:
        node.cache_clear()
        supernode.cache_clear()


def reconstruct_portal_volumes(records, data, *, preserve_indices=(), recover_all=True):
    """Recover cluster cuts, including isolated visibility footprints.

    Return mesh records for the original connections, with convex polygons
    in ``polygons``. Preserve flagged footprints inside ordinary connections.
    Missing metadata retains the existing conservative reconstruction.
    """
    preserved = set(preserve_indices)

    def fallback(pieces):
        return reconstruct_portals(pieces, preserve_indices=preserved)[0]

    if not data or not data.get('clusters') or any(r.plane_index < 0 or r.back_cluster < 0 or r.front_cluster < 0 for r in records):
        return fallback(records)
    selected = set()
    if recover_all:
        # A single stored portal can be a visibility bound over several cuts,
        # including gaps whose two sides belong to the same cluster. Recover
        # ordinary isolated cuts too; touching another portal is not evidence
        # that a visibility footprint needs reconstruction. Flagged footprints
        # retain their extent unless an ordinary cut can own the connection.
        selected.update(r.plane_index for r in records if not any(
            getattr(r, flag) for flag in ('one_way', 'no_way', 'ai_deafening', 'blocks_sounds', 'is_door')))
    for i, a in enumerate(records):
        for b in records[:i]:
            if a.plane_index != b.plane_index and any(
                    sum((x - y) ** 2 for x, y in zip(p, q)) < .0025 ** 2
                    for p in a.vertices for q in b.vertices):
                selected.update((a.plane_index, b.plane_index))
    # Recovering an entire cluster cut can subsume a preserved footprint on
    # that plane. Keep those cuts as native fragments, including their contacts.
    selected.difference_update(r.plane_index for r in records if r.index in preserved)
    if not selected:
        return fallback(records)

    owners = {}
    overlays = {}
    flags = ('one_way', 'no_way', 'ai_deafening', 'blocks_sounds', 'is_door')
    groups = {}
    for record in records:
        if record.plane_index not in selected:
            continue
        key = record.plane_index, frozenset((record.back_cluster, record.front_cluster))
        groups.setdefault(key, []).append(record)
    for key, group in groups.items():
        ordinary = [r for r in group if not any(getattr(r, name) for name in flags)]
        if ordinary:
            owners[key] = ordinary[0]
            # Compilation can split a connection around several instances.
            # Keep each flagged footprint, regardless of source record order.
            overlays[key] = [r for r in group if r not in ordinary]
        else:
            first = group[0]
            if any(any(getattr(first, name) != getattr(r, name) for name in flags)
                   or r.one_way and first.back_cluster != r.back_cluster for r in group[1:]):
                return fallback(records)
            owners[key] = first

    tree = _cluster_tree(data)
    planes = np.asarray(data['planes'], dtype=np.float64)
    bounds = data['bounds']
    recovered = {r.index: [] for r in owners.values()}
    for group in overlays.values():
        recovered.update((r.index, []) for r in group)
    for plane_index in sorted(selected):
        if not 0 <= plane_index < len(planes):
            raise ValueError('Portal plane is outside the collision plane table')
        length = np.linalg.norm(planes[plane_index, :3])
        if not math.isfinite(length) or length < .5:
            raise ValueError('Portal has an invalid cutting plane')
        plane = planes[plane_index] / length
        normal = plane[:3]
        center = np.array([sum(b) / 2 for b in bounds])
        center += normal * (plane[3] - np.dot(center, normal))
        u = np.cross(normal, (0, 0, 1) if abs(normal[2]) < .9 else (1, 0, 0))
        u /= np.linalg.norm(u)
        v = np.cross(normal, u)
        radius = math.sqrt(sum((b - a) ** 2 for a, b in bounds))
        poly = [center + u*x*radius + v*y*radius for x, y in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
        for axis, (low, high) in enumerate(bounds):
            constraint = np.zeros(4)
            constraint[axis] = 1
            constraint[3] = low
            poly = _clip(poly, constraint, True) if poly else []
            constraint[3] = high
            poly = _clip(poly, constraint, False) if poly else []

        def partition(branch, polygon, side):
            if len(polygon) < 3:
                return []
            if not isinstance(branch, tuple):
                return [(polygon, branch)]
            key, back, front = branch
            other = planes[key] if isinstance(key, int) else np.asarray(key)
            distances = [float(np.dot(p, other[:3]) - other[3]) for p in polygon]
            if max(abs(d) for d in distances) < 1e-7:
                return partition(front if np.dot(other[:3], normal)*side > 0 else back, polygon, side)
            return (partition(back, _clip(polygon, other, False), side)
                    + partition(front, _clip(polygon, other, True), side))

        for back_poly, back in partition(tree, poly, -1):
            for polygon, front in partition(tree, back_poly, 1):
                if back == front or back is None or front is None or _area(polygon) <= 1e-7:
                    continue
                connection = plane_index, frozenset((back, front))
                record = owners.get(connection)
                if record is None:
                    continue
                remaining = [polygon]
                for overlay in overlays.get(connection, ()):
                    footprint = [np.asarray(p) for p in overlay.vertices]
                    winding = sum((np.cross(a-footprint[0], b-footprint[0])
                                   for a, b in zip(footprint, footprint[1:]+footprint[:1])), np.zeros(3))
                    constraints = []
                    for a, b in zip(footprint, footprint[1:]+footprint[:1]):
                        inward = np.cross(normal, b-a)
                        if np.dot(winding, normal) < 0:
                            inward = -inward
                        length = np.linalg.norm(inward)
                        if length < 1e-8:
                            continue
                        inward /= length
                        constraint = np.append(inward, np.dot(inward, a))
                        if min(np.dot(p, inward)-constraint[3] for p in footprint) < -1e-4:
                            return fallback(records)
                        constraints.append(constraint)
                    outside = []
                    for piece in remaining:
                        inside = piece
                        for constraint in constraints:
                            if not inside:
                                break
                            part = _clip(inside, constraint, False)
                            if _area(part) > 1e-7:
                                outside.append(part)
                            inside = _clip(inside, constraint, True)
                        if _area(inside) > 1e-7:
                            recovered[overlay.index].append(inside)
                    remaining = outside
                recovered[record.index].extend(remaining)

    if any(not polygons for polygons in recovered.values()):
        return fallback(records)
    result = fallback([r for r in records if r.plane_index not in selected])
    output_records = list(owners.values()) + [r for group in overlays.values() for r in group]
    for record in output_records:
        vertices, faces = [], []
        original = np.asarray(record.vertices)
        winding = sum((np.cross(a-original[0], b-original[0])
                       for a, b in zip(original, np.roll(original, -1, axis=0))), np.zeros(3))
        reverse = np.dot(winding, planes[record.plane_index, :3]) < 0
        for polygon in recovered[record.index]:
            if reverse:
                polygon = list(reversed(polygon))
            faces.append(tuple(range(len(vertices), len(vertices) + len(polygon))))
            vertices.extend(tuple(map(float, p)) for p in polygon)
        result.append(replace(record, vertices=tuple(vertices), polygons=tuple(faces)))
    return sorted(result, key=lambda r: r.index)


def _portal_fragments(records, origin, axes):
    fragments = []
    for record in records:
        xy = (np.asarray(record.vertices) - origin) @ axes.T
        for polygon in record.polygons or (range(len(xy)),):
            outline = [tuple(xy[i]) for i in polygon]
            hull = _hull(outline)
            if len(hull) < 3 or abs(_projected_area(hull) - _projected_area(outline)) > 1e-7:
                return []
            fragments.append(hull)
    return fragments


def _differences_are_supported(source, target, origin, axes, normal, is_solid, clusters=()):
    pieces = list(source)
    work = 0
    for polygon in target:
        work += len(pieces)
        if work > 8192:
            return False
        pieces = [part for piece in pieces for part in _subtract_convex(piece, polygon)]
    significant = []
    for piece in pieces:
        points = np.asarray(piece)
        perimeter = np.linalg.norm(points - np.roll(points, 1, axis=0), axis=1).sum()
        area = _projected_area(piece)
        if area > .00025 * perimeter:
            significant.append((points, area))
    # Local extensions can overlap the two original regions. A larger change
    # must stay in solid so a small aperture cannot cut an entire cluster.
    if sum(area for _, area in significant) > sum(_projected_area(polygon) for polygon in target):
        clusters = ()
    return all(is_solid.contains_prism(origin + points @ axes, normal, allowed_clusters=clusters)
               for points, _ in significant)


def _portal_fragment_intersection(first, second):
    """Intersect two convex fragments projected onto the cutting plane."""
    for a, b in zip(second, second[1:] + second[:1]):
        x, y = np.subtract(b, a)
        outward = (y, -x)
        first = _clip_2d(first, outward, np.dot(outward, a))
        if len(first) < 3:
            return []
    return first


def _portal_fragments_overlap(first, second):
    return _projected_area(_portal_fragment_intersection(first, second)) > 1e-7


def keep_supported_portal_volumes(stock, recovered, planes, is_solid, *, ceiling_indices=()):
    """Keep complete leaf-derived cuts anchored to their compiled footprints.

    Reach stores clipped visibility outlines. Leaf-derived cuts can extend
    through solid on one side or discard coverage assigned to a different
    connection. Preserve the flags and direction of the original records.
    """
    def group_cuts(records):
        groups = {}
        for record in records:
            clusters = (record.back_cluster, record.front_cluster)
            if not record.one_way:
                clusters = tuple(sorted(clusters))
            flags = frozenset(flag for flag in _FOLD_FLAGS if getattr(record, flag))
            groups.setdefault((record.plane_index, clusters, flags), []).append(record)
        return groups

    original, proposed = group_cuts(stock), group_cuts(recovered)
    changed_planes = {record.plane_index for record in recovered if record.polygons}
    ceiling_planes = {r.plane_index for r in stock if r.index in ceiling_indices}
    flags_by_plane = defaultdict(set)
    for plane_index, _, flags in original:
        flags_by_plane[plane_index].update(flags)
    keep_native = {key[0] for key in proposed.keys() - original.keys()}
    for key, records in original.items():
        plane_index, clusters, flags = key
        if plane_index not in changed_planes or plane_index in keep_native:
            continue
        replacements = proposed.get(key)
        if (not replacements or any(len(record.vertices) < 3 for record in records)
                or not 0 <= plane_index < len(planes)):
            keep_native.add(plane_index)
            continue
        if not any(record.polygons for record in replacements):
            continue
        normal = np.array(planes[plane_index][:3], dtype=np.float64)
        length = np.linalg.norm(normal)
        if not math.isfinite(length) or length < .5:
            keep_native.add(plane_index)
            continue
        normal /= length
        u = np.cross(normal, (0, 0, 1) if abs(normal[2]) < .9 else (1, 0, 0))
        u /= np.linalg.norm(u)
        axes = np.asarray((u, np.cross(normal, u)))
        origin = np.array(records[0].vertices[0], dtype=np.float64)
        origin += normal * (planes[plane_index][3] / length - normal @ origin)
        old = _portal_fragments(records, origin, axes)
        new = _portal_fragments(replacements, origin, axes)
        plane_flags = flags_by_plane[plane_index]
        if plane_index not in ceiling_planes and old and new:
            if not flags and plane_flags <= {'no_way'}:
                # A no-way overlay can cover part of the compiled ordinary
                # hull. Recovery assigns that portion to the flagged record.
                if ((plane_index, clusters, frozenset({'no_way'})) in original
                        or all(any(_portal_fragments_overlap(outline, part) for part in new) for outline in old)):
                    continue
            if plane_flags == {'no_way'} and flags:
                # Keep every no-way footprint with the same owner and pair
                # of clusters. A flagged cut can also own the whole pair.
                by_index = {r.index: r for r in replacements}
                if all(r.index in by_index and any(
                        _portal_fragments_overlap(outline, fragment)
                        for fragment in _portal_fragments((by_index[r.index],), origin, axes))
                        for r, outline in zip(records, old)):
                    continue
            if (plane_flags == flags == {'blocks_sounds'} and len(records) > 1
                    and all(any(_portal_fragments_overlap(outline, part) for part in new) for outline in old)):
                # Fragments of the same bidirectional acoustic cut can rejoin
                # when the leaf cut meets every compiled fragment.
                continue
            if plane_flags == {'one_way'} and len(records) == len(replacements) == 1:
                # Directional footprints can grow into the wall, but must
                # retain nearly all of the opening and stay close to its size.
                old_area = sum(map(_projected_area, old))
                new_area = sum(map(_projected_area, new))
                overlap = sum(_projected_area(_portal_fragment_intersection(outline, part))
                              for outline in old for part in new)
                if overlap >= .95 * old_area and new_area <= 1.75 * old_area:
                    continue
        if (not old or not new
                or not hasattr(is_solid, 'contains_prism')
                or not _differences_are_supported(old, new, origin, axes, normal, is_solid)
                or not _differences_are_supported(new, old, origin, axes, normal, is_solid,
                                                  () if flags else clusters)):
            # Records on one plane can be consolidated as a group by recovery.
            # Restore the compiled cut together, including any flagged pieces.
            keep_native.add(plane_index)

    if not keep_native:
        return recovered
    records = [r for r in recovered if r.plane_index not in keep_native]
    records.extend(r for r in stock if r.plane_index in keep_native)
    return sorted(records, key=lambda r: r.index)


_FOLD_CONTACT = .0025
_FOLD_BOUNDARY = .00025
_MAX_APERTURE_FACES = 128
_FOLD_FLAGS = ('one_way', 'no_way', 'ai_deafening', 'blocks_sounds', 'is_door')


def stabilize_recovered_portal(mesh, plane, scale):
    """Retessellate fragile leaf fragments using their shared planar outline."""
    from mathutils import Vector
    from mathutils.geometry import delaunay_2d_cdt

    if not mesh.polygons or not math.isfinite(scale) or scale <= 0:
        return False
    mesh.calc_loop_triangles()
    points = np.asarray([tuple(v.co) for v in mesh.vertices], dtype=np.float64) / scale
    if not mesh.loop_triangles or not np.isfinite(points).all():
        return False
    triangles = points[np.asarray([tuple(triangle.vertices) for triangle in mesh.loop_triangles])]
    vectors = triangles - np.roll(triangles, 1, axis=1)
    lengths = np.linalg.norm(vectors, axis=2)
    double_areas = np.linalg.norm(np.cross(vectors[:, 0], vectors[:, 1]), axis=1)
    minimum_edge = .001
    if not (np.any(lengths < minimum_edge) or np.any(double_areas < .00025 * lengths.max(axis=1))):
        return False

    plane = np.asarray(plane, dtype=np.float64)
    length = np.linalg.norm(plane[:3])
    if not np.isfinite(plane).all() or length < .5:
        return False
    normal = plane[:3] / length
    distance = plane[3] / length
    if np.max(np.abs(points @ normal - distance)) > .00025:
        return False
    u = np.cross(normal, (0, 0, 1) if abs(normal[2]) < .9 else (1, 0, 0))
    u /= np.linalg.norm(u)
    axes = np.asarray((u, np.cross(normal, u)))
    origin = points[0] + normal * (distance - points[0] @ normal)
    projected = (points - origin) @ axes.T
    polygons = [tuple(face.vertices) for face in mesh.polygons]
    loop = projected[list(polygons[0])]
    clockwise = np.sum(loop[:, 0] * np.roll(loop[:, 1], -1)
                       - loop[:, 1] * np.roll(loop[:, 0], -1)) < 0
    if clockwise:
        polygons = [face[::-1] for face in polygons]

    # Resolve the union first. Leaf clipping may leave duplicate points or
    # T-junctions. The boundary of the union discards those internal seams.
    coords, _, faces, _, _, _ = delaunay_2d_cdt(list(map(Vector, projected)), [], polygons, 2, 1e-6, False)
    uses = Counter(tuple(sorted((a, b))) for face in faces for a, b in zip(face, face[1:] + face[:1]))
    edges = [edge for edge, count in uses.items() if count == 1]
    if not edges:
        return False
    projected_outline = np.asarray(coords)
    rim = projected_outline[np.asarray(edges)]
    neighbors = defaultdict(set)
    for a, b in edges:
        neighbors[a].add(b)
        neighbors[b].add(a)
    # Keep actual corners and portal junctions. A nearly straight edge can
    # have several subdivisions left by the leaf partition, and keeping those
    # constraints forces the triangulator to produce long, unstable slivers.
    for index in sorted(neighbors):
        if len(neighbors[index]) != 2:
            continue
        a, b = sorted(neighbors[index])
        if b in neighbors[a]:
            continue
        start, end = projected_outline[[a, b]]
        segment = end - start
        length2 = segment @ segment
        if length2 <= 1e-12:
            continue
        relative = projected_outline[index] - start
        along = (relative @ segment) / length2
        if 0 < along < 1 and np.linalg.norm(relative - along * segment) <= .00025:
            neighbors[a].remove(index)
            neighbors[b].remove(index)
            neighbors[a].add(b)
            neighbors[b].add(a)
            neighbors[index].clear()
    indices = sorted(index for index, adjacent in neighbors.items() if adjacent)
    remap = {index: i for i, index in enumerate(indices)}
    coords2, _, tessellation, _, _, _ = delaunay_2d_cdt(
        [coords[i] for i in indices], [(remap[a], remap[b]) for a in indices for b in sorted(neighbors[a]) if a < b],
        [], 0, minimum_edge * 1.05, False)
    first, second = rim[:, 0], rim[:, 1]
    spans = second[:, 1] - first[:, 1]
    slopes = np.divide(second[:, 0] - first[:, 0], spans, out=np.zeros(len(spans)), where=spans != 0)
    new_points = np.asarray(coords2)

    def inside(point):
        x, y = point
        intersects = (first[:, 1] > y) != (second[:, 1] > y)
        return np.count_nonzero(intersects & (x < first[:, 0] + (y - first[:, 1]) * slopes)) % 2

    kept = [face for face in tessellation if inside(new_points[face].mean(axis=0))]
    if not kept or len(kept) >= len(triangles):
        return False
    candidate = new_points[np.asarray(kept)]
    candidate_edges = candidate - np.roll(candidate, 1, axis=1)
    longest = np.linalg.norm(candidate_edges, axis=2).max(axis=1)
    a, b = candidate_edges[:, 0], candidate_edges[:, 1]
    twice_area = np.abs(a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0])
    if np.any(twice_area < .00025 * longest):
        return False
    old_area = sum(_projected_area([tuple(coords[i]) for i in face]) for face in faces)
    new_area = sum(_projected_area([tuple(new_points[i]) for i in face]) for face in kept)
    rim_length = np.linalg.norm(first - second, axis=1).sum()
    if abs(old_area - new_area) > min(.001 * old_area, .00025 * rim_length):
        return False

    material_index = mesh.polygons[0].material_index
    used = sorted({i for face in kept for i in face})
    remap = {index: i for i, index in enumerate(used)}
    faces = [tuple(remap[i] for i in (face[::-1] if clockwise else face)) for face in kept]
    mesh.clear_geometry()
    mesh.from_pydata((origin + new_points[used] @ axes) * scale, [], faces)
    for face in mesh.polygons:
        face.material_index = material_index
    mesh.update()
    return True


def recover_portal_overlays(records, planes, units_per_world):
    """Recover an ordinary cut and its contained no-way portal together.

    Reach groups portal triangles by cutting plane and material. When two
    independent connections share a plane and one contains a no-way overlay,
    even a small change to one outline can split the plane during compilation
    and merge the clusters on the original cut. For an isolated pair,
    project both stock outlines onto the stored plane when the ordinary
    outline straddles it and the overlay is displaced to one side.
    """
    by_plane = defaultdict(list)
    for record in records:
        by_plane[record.plane_index].append(record)

    recovered = {}
    for index, group in by_plane.items():
        if not 2 <= len(group) <= 3 or not 0 <= index < len(planes):
            continue
        ordinary = [r for r in group if not any(getattr(r, flag) for flag in _FOLD_FLAGS)]
        if len(ordinary) != len(group) - 1:
            continue
        overlay, = (r for r in group if r not in ordinary)
        if not overlay.no_way or any(getattr(overlay, flag) for flag in _FOLD_FLAGS if flag != 'no_way'):
            continue
        pair = {overlay.back_cluster, overlay.front_cluster}
        if len(pair) != 2 or min(pair) < 0:
            continue
        hosts = [r for r in ordinary if {r.back_cluster, r.front_cluster} == pair]
        if len(hosts) != 1:
            continue
        host, = hosts
        others = [r for r in ordinary if r is not host]
        if others:
            separate = {others[0].back_cluster, others[0].front_cluster}
            if len(separate) != 2 or min(separate) < 0 or pair & separate:
                continue

        plane = np.asarray(planes[index], dtype=np.float64)
        length = np.linalg.norm(plane[:3])
        if not np.isfinite(plane).all() or length < .5:
            continue
        normal = plane[:3] / length
        cuts = (host, overlay, *others)
        points = [np.asarray(record.vertices, dtype=np.float64) for record in cuts]
        if any(len(p) < 3 or not np.isfinite(p).all() for p in points):
            continue
        offsets = [(p @ plane[:3] - plane[3]) / length for p in points]
        tolerance = _FOLD_CONTACT if others else _FOLD_BOUNDARY
        if any(np.max(abs(offset)) > tolerance for offset in offsets):
            continue
        u = np.cross(normal, (0, 0, 1) if abs(normal[2]) < .9 else (1, 0, 0))
        u /= np.linalg.norm(u)
        axes = np.asarray((u, np.cross(normal, u)))
        origin = points[0][0]
        outer, footprint, *independent = [list(map(tuple, (p - origin) @ axes.T)) for p in points]
        hull = _hull(outer)
        if len(hull) < 3 or len(_hull(footprint)) < 3:
            continue
        outer_points = np.asarray(outer)
        perimeter = np.linalg.norm(np.roll(outer_points, -1, axis=0) - outer_points, axis=1).sum()
        if _projected_area(hull) - _projected_area(outer) > _FOLD_BOUNDARY * perimeter:
            continue
        # The overlay must be strictly inside the ordinary portal. A flagged
        # fragment along its boundary may instead be part of a larger cut.
        boundary = np.asarray(hull)
        edges = np.roll(boundary, -1, axis=0) - boundary
        offset = np.asarray(footprint)[None, :, :] - boundary[:, None, :]
        signed = edges[:, 0, None] * offset[:, :, 1] - edges[:, 1, None] * offset[:, :, 0]
        if np.any(signed <= _FOLD_CONTACT * np.linalg.norm(edges, axis=1)[:, None]):
            continue
        if independent:
            # This recovery relies on retaining the compiled vertices. A
            # scene-scale conversion can round an otherwise unchanged cut
            # onto a different plane at export.
            vertices = np.concatenate(points)
            native = (vertices * 100).astype(np.float32)
            scene = (vertices * units_per_world).astype(np.float32).astype(np.float64)
            restored = (scene * (100 / units_per_world)).astype(np.float32)
            if not np.array_equal(native, restored):
                continue
            independent_hull = _hull(independent[0])
            if len(independent_hull) < 3:
                continue
            remaining = sum(_projected_area(piece) for piece in _subtract_convex(independent_hull, hull))
            if _projected_area(independent_hull) - remaining <= 1e-7:
                recovered.update((record.index, record) for record in cuts)
            continue

        # Require displacement greater than float32 rounding of the stored
        # points and plane distance before correcting an isolated pair.
        resolution = [np.spacing(abs(p).astype(np.float32)) @ abs(normal)
                      + np.spacing(np.float32(abs(plane[3]))) / length for p in points]
        host_offsets, overlay_offsets = offsets
        host_error, overlay_error = resolution
        if not ((host_offsets < -host_error).any() and (host_offsets > host_error).any()
                and ((overlay_offsets < -overlay_error).all() or (overlay_offsets > overlay_error).all())):
            continue
        for record, p, offset in zip(cuts, points, offsets):
            projected = p - np.outer(offset, normal)
            recovered[record.index] = replace(record, vertices=tuple(map(tuple, projected)))
    return recovered


def _section_interval(points, plane, axis, *, boundary_only=False):
    if not np.isfinite(points).all():
        return None
    distances = points @ plane[:3] - plane[3]
    if boundary_only and distances.min() < -_FOLD_BOUNDARY and distances.max() > _FOLD_BOUNDARY:
        return None
    tolerance = _FOLD_BOUNDARY if boundary_only else _FOLD_CONTACT
    positions = list(points[np.abs(distances) <= tolerance] @ axis)
    for a, b, da, db in zip(points, np.roll(points, -1, axis=0), distances, np.roll(distances, -1)):
        if da < 0 < db or db < 0 < da:
            positions.append(float((a + (b-a)*da/(da-db)) @ axis))
    return (min(positions), max(positions)) if len(positions) >= 2 else None


def _portal_folds(records, planes):
    connections = defaultdict(list)
    for record in records:
        pair = sorted((record.back_cluster, record.front_cluster))
        if pair[0] >= 0 and pair[0] != pair[1]:
            connections[tuple(pair)].append(record)
    for group in connections.values():
        if (len(group) != 2 or any(any(getattr(r, f) for f in _FOLD_FLAGS) for r in group)
                or any(not 0 <= r.plane_index < len(planes) or len(r.vertices) < 3 for r in group)):
            continue
        first, second = group
        a, b = planes[[first.plane_index, second.plane_index]]
        lengths = np.linalg.norm((a[:3], b[:3]), axis=1)
        if not np.isfinite((a, b)).all() or min(lengths) < .5:
            continue
        a, b = a / lengths[0], b / lengths[1]
        if abs(a[:3] @ b[:3]) > 1e-4:
            continue
        axis = np.cross(a[:3], b[:3])
        x = _section_interval(np.asarray(first.vertices), b, axis, boundary_only=True)
        y = _section_interval(np.asarray(second.vertices), a, axis, boundary_only=True)
        # A complete shared join constrains the two cuts to the same fold.
        if (x and y and min(x[1], y[1])-max(x[0], y[0]) > _FOLD_CONTACT
                and max(abs(x[0]-y[0]), abs(x[1]-y[1])) <= _FOLD_CONTACT):
            yield (first, a), (second, b)


def _has_third_portal_contact(record, plane, stock, planes, companion):
    points = np.asarray(record.vertices)
    owners = {record.index, companion.index}
    for other in stock:
        if (other.index in owners
                or not 0 <= other.plane_index < len(planes) or len(other.vertices) < 3):
            continue
        other_plane = planes[other.plane_index]
        length = np.linalg.norm(other_plane[:3])
        if not np.isfinite(other_plane).all() or length < .5:
            continue
        other_plane = other_plane / length
        axis = np.cross(plane[:3], other_plane[:3])
        length = np.linalg.norm(axis)
        if length < 1e-4:
            continue
        axis /= length
        x = _section_interval(points, other_plane, axis)
        y = _section_interval(np.asarray(other.vertices), plane, axis)
        if x and y and min(x[1], y[1])-max(x[0], y[0]) > _FOLD_CONTACT:
            return True
    return False


def _partition_aperture(node, polygon, planes, normal, side, budget):
    if len(polygon) < 3:
        return
    budget[0] -= 1
    if budget[0] < 0:
        raise ValueError('Portal aperture partition is too large')
    if not isinstance(node, tuple):
        yield polygon, node
        return
    key, back, front = node
    plane = planes[key] if isinstance(key, int) else np.asarray(key)
    distances = np.asarray(polygon) @ plane[:3] - plane[3]
    if np.max(np.abs(distances)) < 1e-7:
        child = front if plane[:3] @ normal * side > 0 else back
        yield from _partition_aperture(child, polygon, planes, normal, side, budget)
        return
    yield from _partition_aperture(back, _clip(polygon, plane, False), planes, normal, side, budget)
    yield from _partition_aperture(front, _clip(polygon, plane, True), planes, normal, side, budget)


def portal_snap_aperture_guard(stock_by_object, data):
    """Detect when snapping a convex outline removes a known stock opening."""
    planes = np.asarray(data['planes'], dtype=np.float64)

    @lru_cache(maxsize=1)
    def cluster_tree():
        try:
            return _cluster_tree(data, inherit_solid=False)
        except (ValueError, RecursionError):
            return None

    def loses_aperture(ob, before, after):
        record = stock_by_object.get(ob)
        if (record is None or not 0 <= record.plane_index < len(planes)
                or min(record.back_cluster, record.front_cluster) < 0
                or record.back_cluster == record.front_cluster):
            return False
        plane = planes[record.plane_index]
        length = np.linalg.norm(plane[:3])
        if not np.isfinite(plane).all() or length < .5:
            return False
        normal = plane[:3] / length
        distance = plane[3] / length
        if np.abs(before @ normal - distance).max() > .001:
            return False
        origin = before[0] + normal * (distance - before[0] @ normal)
        axis = np.cross(normal, (0, 0, 1) if abs(normal[2]) < .9 else (1, 0, 0))
        axis /= np.linalg.norm(axis)
        axes = np.asarray((axis, np.cross(normal, axis)))
        old, new = ((outline - origin) @ axes.T for outline in (before, after))
        edge = np.roll(old, -1, axis=0) - old
        inward = np.column_stack((-edge[:, 1], edge[:, 0]))
        inward[(inward * (old.mean(axis=0) - old)).sum(axis=1) < 0] *= -1
        movement = new - old
        # A single corner may need to move to meet the rebuilt wall. Protect
        # the aperture when both ends pull a boundary edge inward past Tool's
        # edge clearance, leaving a strip exposed along the full edge.
        clearance = .001 * np.linalg.norm(edge, axis=1)
        start = (inward * movement).sum(axis=1)
        end = (inward * np.roll(movement, -1, axis=0)).sum(axis=1)
        if not np.any((start > clearance) & (end > clearance)):
            return False

        stock = _portal_fragments((record,), origin, axes)
        old, new = list(map(tuple, old)), list(map(tuple, new))
        old_hull, new_hull = _hull(old), _hull(new)
        if (len(stock) != 1 or min(len(old_hull), len(new_hull)) < 3
                or abs(_projected_area(old_hull) - _projected_area(old)) > 1e-7
                or abs(_projected_area(new_hull) - _projected_area(new)) > 1e-7):
            return False

        # Check loss only where the old outline covered the stock portal.
        overlap, outline = old_hull, stock[0]
        for a, b in zip(outline, outline[1:] + outline[:1]):
            edge = np.asarray(b) - a
            outward = np.asarray((edge[1], -edge[0]))
            overlap = _clip_2d(overlap, outward, outward @ a)
        offset = .00025 * normal
        clusters = {record.back_cluster, record.front_cluster}
        budget = [16384]
        for part in _subtract_convex(overlap, new_hull):
            points = np.asarray(part)
            margin = .00025 * np.linalg.norm(points - np.roll(points, 1, axis=0), axis=1).sum()
            if _projected_area(part) <= margin:
                continue
            tree = cluster_tree()
            if tree is None:
                return False
            points = origin + points @ axes
            aperture = 0.
            try:
                for piece, back in _partition_aperture(tree, list(points - offset), planes, normal, -1, budget):
                    if back not in clusters:
                        continue
                    other_side = [point + 2 * offset for point in piece]
                    for polygon, front in _partition_aperture(tree, other_side, planes, normal, 1, budget):
                        if front != back and front in clusters:
                            aperture += _area(polygon)
                            if aperture > margin:
                                return True
            except (ValueError, RecursionError):
                return False
        return False

    return loses_aperture


def _compact_aperture(parts):
    """Merge adjacent convex leaf slices when their union is convex."""
    pieces = {i: part for i, part in enumerate(parts) if len(part) >= 3}
    for _ in range(20):
        corners = defaultdict(list)
        for i, part in pieces.items():
            for point in part:
                corners[tuple(round(v, 6) for v in point)].append(i)
        neighbors = defaultdict(set)
        for indices in corners.values():
            for offset, i in enumerate(indices):
                neighbors[i].update(indices[offset+1:])
        count = len(pieces)
        for a, group in neighbors.items():
            if a not in pieces:
                continue
            for b in sorted(group):
                if b not in pieces:
                    continue
                first, second = pieces[a], pieces[b]
                merged = _hull(first + second)
                if abs(_projected_area(merged) - _projected_area(first) - _projected_area(second)) <= 1e-8:
                    pieces[a] = merged
                    del pieces[b]
        if len(pieces) == count:
            break
    return pieces.values()


def _clip_fold_aperture(record, plane, tree, planes):
    normal = plane[:3]
    points = np.array(record.vertices, dtype=np.float64)
    points -= np.outer(points @ normal - plane[3], normal)
    origin = points[0]
    u = np.cross(normal, (0, 0, 1) if abs(normal[2]) < .9 else (1, 0, 0))
    u /= np.linalg.norm(u)
    axes = np.asarray((u, np.cross(normal, u)))
    outline_area = _area(list(points))
    perimeter = np.linalg.norm(points - np.roll(points, 1, axis=0), axis=1).sum()
    tolerance = _FOLD_BOUNDARY * perimeter
    expected = {record.back_cluster, record.front_cluster}
    budget = [65536]
    parts = []
    air_area = solid_area = other_area = 0.
    for back_poly, back in _partition_aperture(tree, list(points), planes, normal, -1, budget):
        for polygon, front in _partition_aperture(tree, back_poly, planes, normal, 1, budget):
            area = _area(polygon)
            if {back, front} == expected:
                if area > 1e-7:
                    parts.append(_hull(list(map(tuple, (np.asarray(polygon)-origin) @ axes.T))))
                air_area += area
            elif back is None and front is None:
                solid_area += area
            else:
                other_area += area
    # Keep all of the stock air aperture and retain its outer envelope.
    if (not parts or not tolerance < solid_area < air_area or other_area > tolerance
            or abs(air_area + solid_area + other_area - outline_area) > tolerance):
        return None
    envelope = _hull([p for part in parts for p in part])
    if abs(_projected_area(envelope) - outline_area) > tolerance:
        return None
    compact = _compact_aperture(parts)
    # Dense tessellations can destabilize Tool's region generation even
    # when they cover the same aperture. Bound the replacement's complexity.
    if len(compact) > _MAX_APERTURE_FACES or abs(sum(map(_projected_area, compact)) - air_area) > tolerance:
        return None
    winding = np.cross(points-origin, np.roll(points, -1, axis=0)-origin).sum(axis=0)
    vertices, faces = [], []
    for part in compact:
        faces.append(tuple(range(len(vertices), len(vertices)+len(part))))
        xyz = origin + np.asarray(part) @ axes
        if winding @ normal < 0:
            xyz = xyz[::-1]
        vertices.extend(tuple(map(float, p)) for p in xyz)
    return replace(record, vertices=tuple(vertices), polygons=tuple(faces))


def recover_folded_portal_apertures(stock, records, data, preserved):
    """Recover the solid overlap on one side of an isolated Reach portal fold."""
    if not data or not data.get('clusters'):
        return {}
    planes = np.asarray(data['planes'], dtype=np.float64)
    native = {r.index: r for r in records if r.index not in preserved and not r.polygons}
    plane_counts = Counter(r.plane_index for r in stock)
    tree = None
    result = {}
    for fold in _portal_folds(stock, planes):
        candidates = []
        for i, (record, plane) in enumerate(fold):
            if (native.get(record.index) != record or plane_counts[record.plane_index] != 1
                    or _has_third_portal_contact(record, plane, stock, planes, fold[1-i][0])):
                continue
            if tree is None:
                tree = _cluster_tree(data, inherit_solid=False)
            aperture = _clip_fold_aperture(record, plane, tree, planes)
            if aperture is not None:
                candidates.append(aperture)
        # Keep the companion cut intact as an anchor for the shared join.
        if len(candidates) == 1:
            aperture = candidates[0]
            result[aperture.index] = aperture
    return result


_JUNCTION_OVERLAP = .03


def _bevelled_join_ends(first, second, axis):
    (_, a, points), (_, b, other_points) = first, second
    x = _section_interval(points, b, axis, boundary_only=True)
    y = _section_interval(other_points, a, axis, boundary_only=True)
    if (x is None or y is None or min(x[1], y[1]) - max(x[0], y[0]) < .25
            or max(abs(u-v) for u, v in zip(x, y)) > _JUNCTION_OVERLAP):
        return
    for end, sign in ((0, -1), (1, 1)):
        if abs(x[end] - y[end]) < .001:
            continue
        # A clipped corner continues past one end of the matched edge.
        for vertices, plane, span in ((points, b, x), (other_points, a, y)):
            along = (vertices @ axis - span[end]) * sign
            across = np.abs(vertices @ plane[:3] - plane[3])
            if np.any((.001 < along) & (along < _JUNCTION_OVERLAP)
                      & (_FOLD_CONTACT < across) & (across < _JUNCTION_OVERLAP / 2)):
                yield sign
                break


def _extend_bevelled_join(cut, other_plane, axis, sign, is_solid):
    record, plane, vertices = cut
    normal = plane[:3]
    on_join = vertices[np.abs(vertices @ other_plane[:3] - other_plane[3]) < _FOLD_CONTACT]
    if not len(on_join):
        return None
    anchor = on_join[np.argmax(on_join @ axis * sign)]
    across = other_plane[:3] - normal * (normal @ other_plane[:3])
    across /= np.linalg.norm(across)
    if (vertices.mean(axis=0) - anchor) @ across > 0:
        across = -across
    # Growing the whole outline can produce extra cuts. Extend only the
    # corner at the clipped end, on the original plane.
    extra = anchor + _JUNCTION_OVERLAP * (across + .5 * sign * axis)
    axes = np.asarray((axis, np.cross(normal, axis)))
    origin = vertices[0]
    native = _portal_fragments((record,), origin, axes)
    if not native:
        return None
    outline = _hull(native[0] + [tuple((extra - origin) @ axes.T)])
    area = _projected_area(native[0])
    if not 1e-7 < _projected_area(outline) - area < .05 * area:
        return None
    clusters = (record.front_cluster, record.back_cluster)
    for part in _subtract_convex(outline, native[0]):
        if (_projected_area(part) > 1e-7 and not is_solid.contains_prism(
                origin + np.asarray(part) @ axes, normal, allowed_clusters=clusters)):
            return None
    winding = np.cross(vertices-origin, np.roll(vertices, -1, axis=0)-origin).sum(axis=0)
    if winding @ normal < 0:
        outline.reverse()
    return replace(record, vertices=tuple(map(tuple, origin + np.asarray(outline) @ axes)))


def recover_bevelled_portal_junctions(stock, records, planes, is_solid, preserved):
    """Restore local overlap at clipped joins of Reach no-way portal cuts."""
    if not hasattr(is_solid, 'contains_prism'):
        return {}
    available = {r.index for r in records if not r.polygons} - set(preserved)
    plane_counts = Counter(r.plane_index for r in stock)
    groups = defaultdict(list)
    for record in stock:
        if (record.index not in available or not record.no_way
                or any(getattr(record, flag) for flag in _FOLD_FLAGS if flag != 'no_way')
                or plane_counts[record.plane_index] != 1 or not 0 <= record.plane_index < len(planes)
                or not 4 <= len(record.vertices) <= 16):
            continue
        pair = tuple(sorted((record.back_cluster, record.front_cluster)))
        if pair[0] < 0 or pair[0] == pair[1]:
            continue
        plane = np.asarray(planes[record.plane_index], dtype=np.float64)
        vertices = np.asarray(record.vertices, dtype=np.float64)
        length = np.linalg.norm(plane[:3])
        if (length < .5 or not np.isfinite(plane).all() or not np.isfinite(vertices).all()
                or np.max(np.abs(vertices @ plane[:3] - plane[3])) > _FOLD_BOUNDARY * length):
            continue
        groups[pair].append((record, plane / length, vertices))

    candidates = []
    for group in groups.values():
        for i, first in enumerate(group):
            for second in group[:i]:
                a, b = first[1], second[1]
                if not .9 < abs(a[:3] @ b[:3]) < .995:
                    continue
                axis = np.cross(a[:3], b[:3])
                axis /= np.linalg.norm(axis)
                candidates.extend((first, second, axis, sign)
                                  for sign in _bevelled_join_ends(first, second, axis))

    counts = Counter(cut[0].index for pair in candidates for cut in pair[:2])
    result = {}
    for first, second, axis, sign in candidates:
        if counts[first[0].index] != 1 or counts[second[0].index] != 1:
            continue
        a = _extend_bevelled_join(first, second[1], axis, sign, is_solid)
        b = _extend_bevelled_join(second, first[1], axis, sign, is_solid)
        if a is not None and b is not None:
            result.update(((a.index, a), (b.index, b)))
    return result


def _portal_pairs_share_join(first, second):
    first_cuts, a, _ = first
    second_cuts, b, _ = second
    axis = np.cross(a[:3], b[:3])
    length = np.linalg.norm(axis)
    if length < .01:
        return False
    axis /= length

    def shares_edge(cut, other):
        left = _section_interval(np.asarray(cut.vertices), b, axis)
        right = _section_interval(np.asarray(other.vertices), a, axis)
        return (left is not None and right is not None
                and min(left[1], right[1]) - max(left[0], right[0]) > _FOLD_CONTACT)

    return any(all(shares_edge(cut, other) for cut, other in zip(first_cuts, order))
               for order in (second_cuts, tuple(reversed(second_cuts))))


def recover_coplanar_portal_slivers(stock, records, planes, is_solid, preserved):
    """Rejoin a small overlapping no-way footprint to its coplanar cut."""
    if not hasattr(is_solid, 'contains_prism'):
        return {}
    available = {r.index for r in records if not r.polygons} - set(preserved)
    groups = defaultdict(list)
    for record in stock:
        groups[record.plane_index].append(record)

    primary, companions = [], []
    for index, group in groups.items():
        if len(group) != 2 or not 0 <= index < len(planes):
            continue
        first, second = group
        clusters = {first.front_cluster, first.back_cluster}
        if (len(clusters) != 2 or min(clusters) < 0
                or clusters != {second.front_cluster, second.back_cluster}
                or any(r.index not in available or not r.no_way or len(r.vertices) < 3
                       or r.one_way or r.ai_deafening or r.blocks_sounds or r.is_door for r in group)):
            continue
        plane = np.asarray(planes[index], dtype=np.float64)
        length = np.linalg.norm(plane[:3])
        if length < .5 or not np.isfinite(plane).all():
            continue
        normal = plane[:3] / length
        vertices = np.asarray(first.vertices)
        points = np.vstack((vertices, second.vertices))
        if (not np.isfinite(points).all()
                or np.max(np.abs(points @ normal - plane[3] / length)) > _FOLD_BOUNDARY):
            continue
        origin = vertices[0] + normal * (plane[3] / length - normal @ vertices[0])
        u = np.cross(normal, (0, 0, 1) if abs(normal[2]) < .9 else (1, 0, 0))
        u /= np.linalg.norm(u)
        axes = np.asarray((u, np.cross(normal, u)))
        native = _portal_fragments(group, origin, axes)
        if len(native) != 2:
            continue
        small, large = sorted(map(_projected_area, native))
        outline = _hull(native[0] + native[1])
        missing = [outline]
        for fragment in native:
            missing = [part for piece in missing for part in _subtract_convex(piece, fragment)]
        added = sum(map(_projected_area, missing))
        overlap = small + large + added - _projected_area(outline)
        if 1e-6 < small < .01 * large and 1e-5 < added < min(.005 * large, 2 * small) and overlap >= .25 * small:
            candidates = primary
        elif 1e-7 < added < 64 * _FOLD_BOUNDARY ** 2:
            candidates = companions
        else:
            continue
        if any(_projected_area(part) > 1e-7 and not is_solid.contains_prism(
                origin + np.asarray(part) @ axes, normal, allowed_clusters=clusters) for part in missing):
            continue
        winding = np.cross(vertices-origin, np.roll(vertices, -1, axis=0)-origin).sum(axis=0)
        if winding @ normal < 0:
            outline.reverse()
        merged = replace(first, vertices=tuple(map(tuple, origin + np.asarray(outline) @ axes)))
        candidates.append((group, plane / length, merged))

    # Rebuild both sides of a folded join together. Consolidating only the
    # sliver side can leave the compiler cutting incompatible leaf regions.
    joins = [(sliver, side) for sliver in primary for side in companions
             if {sliver[2].front_cluster, sliver[2].back_cluster} == {side[2].front_cluster, side[2].back_cluster}
             and _portal_pairs_share_join(sliver, side)]
    counts = Counter(merged.index for pair in joins for _, _, merged in pair)
    result = {}
    for sliver, side in joins:
        if counts[sliver[2].index] == counts[side[2].index] == 1:
            for group, _, merged in (sliver, side):
                result[merged.index] = merged
                result[group[1].index] = None
    return result


_PORTAL_CORNER_OVERLAP = .012


def _supported_corner_overlap(outline, expanded, origin, axes, normal, tree, planes, clusters, is_solid):
    # Prove the added wedge contains part of the aperture omitted from the
    # visibility hull. Everything else in the wedge must be solid.
    aperture = 0.
    budget = [16384]
    for part in _subtract_convex(expanded, outline):
        if _projected_area(part) < 1e-9:
            continue
        points = origin + np.asarray(part) @ axes
        if not is_solid.contains_prism(points, normal, allowed_clusters=clusters):
            return 0.
        for piece, back in _partition_aperture(tree, list(points), planes, normal, -1, budget):
            for polygon, front in _partition_aperture(tree, piece, planes, normal, 1, budget):
                area = _area(polygon)
                if {back, front} == clusters:
                    aperture += area
                elif (back is not None or front is not None) and area > 1e-8:
                    return 0.
    return aperture


def _recover_sloped_portal_border(points, plane, tree, planes, clusters, is_solid):
    """Extend one clipped edge of a shallow portal across its stock opening."""
    normal = plane[:3]
    points = points - np.outer(points @ normal - plane[3], normal)
    center = points.mean(axis=0)
    u = np.cross(normal, (0., 0., 1.))
    u /= np.linalg.norm(u)
    axes = np.asarray((u, np.cross(normal, u)))
    outline = list(map(tuple, (points - center) @ axes.T))
    hull = _hull(outline)
    area = _projected_area(hull)
    if not .5 < area < 12 or abs(area - _projected_area(outline)) > 1e-7:
        return None

    best, best_aperture = None, .00025
    offset = .00025 * normal
    budget = [16384]
    for i, (a, b) in enumerate(zip(points, np.roll(points, -1, axis=0))):
        outward = np.cross(normal, b - a)
        length = np.linalg.norm(outward)
        if length < .1:
            continue
        outward /= length
        if outward @ (center - a) > 0:
            outward *= -1
        extended = points.copy()
        extended[[i, (i + 1) % len(points)]] += .004 * outward
        candidate = list(map(tuple, (extended - center) @ axes.T))
        expanded = _hull(candidate)
        added = _projected_area(expanded) - area
        if (not 0 < added < .01 * area
                or abs(_projected_area(expanded) - _projected_area(candidate)) > 1e-7
                or _subtract_convex(hull, expanded)):
            continue

        # A clipped ramp lip can leave a thin strip of the actual opening
        # beyond the stored contour. Verify both sides against the native BSP.
        # The remainder of the extension must stay in the wall or its two
        # adjacent clusters, and a solid-only extension changes nothing here.
        aperture = 0.
        for part in _subtract_convex(expanded, hull):
            polygon = center + np.asarray(part) @ axes
            if not is_solid.contains_prism(polygon, normal, allowed_clusters=clusters):
                aperture = 0.
                break
            for piece, back in _partition_aperture(tree, list(polygon - offset), planes, normal, -1, budget):
                if back not in clusters:
                    continue
                other = [point + 2 * offset for point in piece]
                for fragment, front in _partition_aperture(tree, other, planes, normal, 1, budget):
                    if front in clusters and front != back:
                        aperture += _area(fragment)
        if aperture > best_aperture and aperture > .25 * added:
            best, best_aperture = extended, aperture
    return best


def recover_clipped_portal_corners(stock, records, data, is_solid, preserved):
    """Restore narrowly clipped boundaries of ordinary Reach portals."""
    if not data.get('clusters') or not hasattr(is_solid, 'contains_prism'):
        return {}
    available = {r.index for r in records if not r.polygons} - set(preserved)
    plane_counts = Counter(r.plane_index for r in stock)
    planes = np.asarray(data['planes'], dtype=np.float64)
    tree = None
    result = {}
    for record in stock:
        index = record.plane_index
        if (record.index not in available or not 6 <= len(record.vertices) <= 14
                or plane_counts[index] != 1 or not 0 <= index < len(planes)
                or any(getattr(record, flag) for flag in _FOLD_FLAGS)):
            continue
        clusters = {record.back_cluster, record.front_cluster}
        if len(clusters) != 2 or min(clusters) < 0:
            continue
        plane = planes[index]
        length = np.linalg.norm(plane[:3])
        points = np.asarray(record.vertices, dtype=np.float64)
        if (not np.isfinite(plane).all() or length < .5 or not np.isfinite(points).all()
                or np.max(np.abs(points @ plane[:3] - plane[3])) > _FOLD_BOUNDARY * length):
            continue

        slope = abs(plane[2]) / length
        if .8 < slope < .999:
            if tree is None:
                tree = _cluster_tree(data, inherit_solid=False)
            extended = _recover_sloped_portal_border(points, plane / length, tree, planes, clusters, is_solid)
            if extended is not None:
                result[record.index] = replace(record, vertices=tuple(map(tuple, extended)))
            continue
        if slope > .01:
            continue

        normal = plane[:3] / length
        origin = points[0] + normal * (plane[3] / length - normal @ points[0])
        u = np.cross(normal, (0., 0., 1.))
        u /= np.linalg.norm(u)
        axes = np.asarray((u, np.cross(normal, u)))
        fragments = _portal_fragments((record,), origin, axes)
        if not fragments:
            continue
        outline = fragments[0]
        area = _projected_area(outline)
        if not .5 < area < 12:
            continue
        edges = np.roll(points, -1, axis=0) - points
        lengths = np.linalg.norm(edges, axis=1)
        down = np.asarray((0., 0., -1.)) + normal * normal[2]
        best, best_aperture = None, 1e-5
        # The bottom of a near-vertical edge can stop just short of the
        # bevel that spans the adjacent floor. Test only that corner.
        for i in np.flatnonzero((lengths > 1) & (abs(edges[:, 2]) > .999 * lengths)):
            lower = (i+1) % len(points) if edges[i, 2] < 0 else i
            step = 1 if edges[i, 2] < 0 else -1
            adjacent = points[(lower + step) % len(points)] - points[lower]
            if not -.25 < adjacent[2] < -.02 or np.linalg.norm(adjacent[:2]) < .25:
                continue
            extra = points[lower] + _PORTAL_CORNER_OVERLAP * down
            expanded = _hull(outline + [tuple((extra - origin) @ axes.T)])
            if not 1e-4 < _projected_area(expanded) - area < .01 * area:
                continue
            if tree is None:
                tree = _cluster_tree(data, inherit_solid=False)
            aperture = _supported_corner_overlap(outline, expanded, origin, axes, normal, tree,
                                                 planes, clusters, is_solid)
            if aperture > best_aperture:
                best, best_aperture = expanded, aperture
        if best is not None:
            winding = np.cross(points-origin, np.roll(points, -1, axis=0)-origin).sum(axis=0)
            if winding @ normal < 0:
                best.reverse()
            result[record.index] = replace(record, vertices=tuple(map(tuple, origin + np.asarray(best) @ axes)))
    return result


# The compiler clips a joining wall slightly below the saved ceiling plane.
# Reestablish the shared height before Tool fits either cut.
_CEILING_JOIN_TOLERANCE = .00035


def portal_ceiling_levels(records, planes):
    """Find horizontal portal fans that cap adjacent lower clusters."""
    horizontal = defaultdict(list)
    walls = []
    for record in records:
        i = record.plane_index
        if (not 0 <= i < len(planes) or len(record.vertices) < 3
                or any(getattr(record, flag) for flag in _FOLD_FLAGS)
                or min(record.back_cluster, record.front_cluster) < 0
                or record.back_cluster == record.front_cluster):
            continue
        plane = np.asarray(planes[i], dtype=np.float64)
        if not np.isfinite(plane).all():
            continue
        length = np.linalg.norm(plane[:3])
        if length < .5:
            continue
        if abs(plane[2]) > .999999 * length and np.linalg.norm(plane[:2]) < 1e-6 * length:
            horizontal[i].append(record)
        elif abs(plane[2]) < .01 * length:
            walls.append(record)

    assignments = defaultdict(list)
    for i, group in horizontal.items():
        if len(group) < 3:
            continue
        pairs = [{r.front_cluster, r.back_cluster} for r in group]
        common = set.intersection(*pairs)
        if len(common) != 1:
            continue
        lower = {next(iter(pair - common)) for pair in pairs}
        if len(lower) != len(group):
            continue
        plane = planes[i]
        height = plane[3] / plane[2]
        vertices = [np.asarray(r.vertices, dtype=np.float64) for r in group]
        if (any(not np.isfinite(p).all() or np.max(abs(p[:, 2] - height)) > _CEILING_JOIN_TOLERANCE
                for p in vertices) or sum(_area(list(p)) for p in vertices) < 100):
            continue
        bounds = {next(iter(pair - common)): (p[:, :2].min(axis=0), p[:, :2].max(axis=0))
                  for pair, p in zip(pairs, vertices)}
        contacts = []
        for record in walls:
            if not {record.back_cluster, record.front_cluster} <= lower:
                continue
            points = np.asarray(record.vertices, dtype=np.float64)
            if not np.isfinite(points).all() or abs(points[:, 2].max() - height) > _CEILING_JOIN_TOLERANCE:
                continue
            a, b = bounds[record.back_cluster], bounds[record.front_cluster]
            minimum = np.maximum(a[0], b[0]) - .005
            maximum = np.minimum(a[1], b[1]) + .005
            near = points[abs(points[:, 2] - height) <= _CEILING_JOIN_TOLERANCE, :2]
            if np.any(np.all((near >= minimum) & (near <= maximum), axis=1)):
                contacts.append(record)
        if len(contacts) < 2:
            continue
        for record in group:
            assignments[record.index].append((height, True))
        for record in contacts:
            assignments[record.index].append((height, False))
    return {index: levels[0] for index, levels in assignments.items() if len(levels) == 1}


def align_portal_ceiling(mesh, height, whole_cut, scale):
    """Weld the portal heights in native mesh axes after contact snapping."""
    target = height * scale
    tolerance = _CEILING_JOIN_TOLERANCE * scale
    for vertex in mesh.vertices:
        if whole_cut or abs(vertex.co.z - target) <= tolerance:
            vertex.co.z = target
    mesh.update()


def _trim_same_cluster_side(record, plane, tree, planes):
    normal = plane[:3]
    points = np.asarray(record.vertices, dtype=np.float64)
    origin = points[0] + normal * (plane[3] - normal @ points[0])
    u = np.cross(normal, (0., 0., 1.))
    u /= np.linalg.norm(u)
    axes = np.asarray((u, np.cross(normal, u)))
    native = _portal_fragments((record,), origin, axes)
    if not native:
        return None
    area = _projected_area(native[0])
    polygon = list(origin + ((points-origin) @ axes.T) @ axes)
    clusters = {record.back_cluster, record.front_cluster}
    kept, removed = 0., 0.
    pieces = []
    interior = set()
    budget = [16384]
    for section, back in _partition_aperture(tree, polygon, planes, normal, -1, budget):
        for part, front in _partition_aperture(tree, section, planes, normal, 1, budget):
            size = _area(part)
            if size < 1e-9:
                continue
            if {back, front} == clusters:
                pieces.append(_hull(list(map(tuple, (np.asarray(part)-origin) @ axes.T))))
                kept += size
            elif back == front and back in clusters:
                interior.add(back)
                removed += size
            else:
                return None
    if (len(interior) != 1 or not .25 * area < removed < .78 * area
            or abs(kept + removed - area) > 1e-7 * area):
        return None
    compact = list(_compact_aperture(pieces))
    if not compact or len(compact) > 8:
        return None
    envelope = _hull([p for part in compact for p in part])
    if _projected_area(envelope) - kept < 1e-6:
        compact = [envelope]
    if abs(sum(map(_projected_area, compact)) - kept) > 1e-7 * area:
        return None
    winding = np.cross(points-origin, np.roll(points, -1, axis=0)-origin).sum(axis=0)
    vertices, faces = [], []
    for part in compact:
        xyz = origin + np.asarray(part) @ axes
        if winding @ normal < 0:
            xyz = xyz[::-1]
        faces.append(tuple(range(len(vertices), len(vertices) + len(xyz))))
        vertices.extend(map(tuple, xyz))
    return replace(record, vertices=tuple(vertices), polygons=tuple(faces)), next(iter(interior))


def recover_opposing_portal_sides(stock, records, data, preserved):
    """Recover the apertures of a matched pair of opposing no-way cuts."""
    if not data.get('clusters'):
        return {}
    editable = {r.index for r in records if not r.polygons} - set(preserved)
    counts = Counter(r.plane_index for r in stock)
    planes = np.asarray(data['planes'], dtype=np.float64)
    groups = defaultdict(list)
    for record in stock:
        index = record.plane_index
        if (record.index not in editable or len(record.vertices) != 4 or not record.no_way
                or any(getattr(record, flag) for flag in _FOLD_FLAGS if flag != 'no_way')
                or counts[index] != 1 or not 0 <= index < len(planes)):
            continue
        pair = tuple(sorted((record.back_cluster, record.front_cluster)))
        if pair[0] < 0 or pair[0] == pair[1]:
            continue
        plane = planes[index]
        points = np.asarray(record.vertices, dtype=np.float64)
        length = np.linalg.norm(plane[:3])
        if (not np.isfinite(plane).all() or length < .5 or abs(plane[2]) > .01 * length
                or not np.isfinite(points).all()
                or np.max(abs(points @ plane[:3] - plane[3])) > _FOLD_BOUNDARY * length):
            continue
        groups[pair].append((record, plane / length, points))

    pairs = []
    for group in groups.values():
        for i, a in enumerate(group):
            for b in group[:i]:
                normal = a[1][:3]
                if normal @ b[1][:3] > -.99999:
                    continue
                offset = (b[2].mean(axis=0) - a[2].mean(axis=0)) @ normal
                if not .1 < abs(offset) < 20:
                    continue
                # The two outlines must describe the same cross-section.
                # Do not trim unequal or offset returns independently.
                differences = (a[2] + offset * normal)[:, None, :] - b[2][None, :, :]
                distances = np.linalg.norm(differences, axis=2)
                if max(distances.min(axis=0).max(), distances.min(axis=1).max()) < .001:
                    pairs.append((a, b))
    if not pairs:
        return {}

    counts = Counter(cut[0].index for pair in pairs for cut in pair)
    tree = _cluster_tree(data, inherit_solid=False)
    result = {}
    for a, b in pairs:
        if counts[a[0].index] != 1 or counts[b[0].index] != 1:
            continue
        left = _trim_same_cluster_side(a[0], a[1], tree, planes)
        right = _trim_same_cluster_side(b[0], b[1], tree, planes)
        if left is not None and right is not None and left[1] == right[1]:
            result[left[0].index] = left[0]
            result[right[0].index] = right[0]
    return result


# The reconstruction consumes normalized tree data for any supported game.
reconstruct_reach_portals = reconstruct_portal_volumes
