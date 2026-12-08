"""Bake Halo 1 instances into the sealing surfaces of a structure JMS."""

from collections import Counter, defaultdict
from dataclasses import replace
from itertools import product
from math import frexp, ldexp
from struct import pack, unpack

import bmesh
import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.kdtree import KDTree
from mathutils.geometry import closest_point_on_tri, tessellate_polygon

from .. import utils
from ..exceptions import ExportCancelled
from ..foundry_output import _raise_if_cancel_requested
from .jms_format import Vertex


_SOURCE_FACE = 'foundry_halo1_source_face'
_WELD_DISTANCE = 0.1  # Halo 1 Tool uses JMS units.
_SEAM_TOLERANCE = 0.001  # Only absorb coordinate roundoff at an authored seam.
# Tool rechecks triangle shape after converting JMS positions to tag units.
_MIN_STITCH_ALTITUDE = 1.1 * _WELD_DISTANCE
_HELPER_MATERIALS = {'+portal', '+exactportal', '+unused', '+weatherpoly', '+sound'}


def _material_flags(name):
    return name[len(name.rstrip('%#!@*$^-&.')):]


def _seals_bsp(name):
    base = name.casefold().rstrip('%#!@*$^-&.')
    flags = name[len(base):]
    return base not in _HELPER_MATERIALS and not set(flags).intersection('%#!*$-.')


def _tool_point(point):
    # Match the JMS writer's decimal precision and Tool's single-precision input.
    return unpack('<3f', pack('<3f', *(float('%.10g' % component) for component in point)))


def _location(point):
    return '(' + ', '.join(f'{component:.8g}' for component in point) + ') JMS'


def _inspect_surface(faces, label):
    if not faces:
        raise ExportCancelled(f'{label}: no sealing faces')
    edges = defaultdict(lambda: [0, 0])
    origin = Vector(faces[0][1][0])
    volume = 0.0
    for _, (a, b, c) in faces:
        if not (Vector(b) - Vector(a)).cross(Vector(c) - Vector(a)).length_squared:
            raise ExportCancelled(f'{label}: collapsed triangle at {_location(a)}')
        volume += (Vector(a) - origin).dot((Vector(b) - origin).cross(Vector(c) - origin))
        for start, end in ((a, b), (b, c), (c, a)):
            forward = start < end
            use = edges[(start, end) if forward else (end, start)]
            use[0] += 1
            use[1] += 1 if forward else -1
    boundary = []
    for (start, end), (count, direction) in edges.items():
        if count == 1:
            boundary.append((start, end) if direction > 0 else (end, start))
        elif count != 2 or direction:
            issue = 'non-manifold' if count != 2 else 'inconsistently wound'
            raise ExportCancelled(f'{label}: {issue} edge from {_location(start)} to {_location(end)}')
    return boundary, volume


def _check_shell(faces, label):
    boundary, volume = _inspect_surface(faces, label)
    if boundary:
        start, end = boundary[0]
        raise ExportCancelled(f'{label}: open edge from {_location(start)} to {_location(end)}')
    if not volume:
        raise ExportCancelled(f'{label}: surfaces must enclose a volume')
    return volume


def _unpaired_edges(faces):
    edges = Counter((a, b) for _, tri in faces for a, b in zip(tri, (*tri[1:], tri[0])))
    return {(a, b) for a, b in edges if edges[a, b] > edges[b, a]}


def _join_structure_seams(shell):
    # Imported BSP pieces can disagree slightly at shared corners. Work only
    # on exposed edges and let the closed-shell check validate the result.
    shell = [(i, tri) for i, tri in shell if len(set(tri)) == 3]
    counts = Counter(p for _, tri in shell for p in tri)
    match_edges = False
    while True:
        tolerance = 4 * _WELD_DISTANCE if match_edges else _WELD_DISTANCE / 2
        edges = _unpaired_edges(shell)
        if not edges:
            break
        starts = defaultdict(set)
        ends = defaultdict(set)
        for a, b in edges:
            starts[a].add(b)
            ends[b].add(a)
        points = sorted({p for edge in edges for p in edge}, key=lambda p: (-counts[p], p))
        tree = KDTree(len(points))
        for i, point in enumerate(points):
            tree.insert(point, i)
        tree.balance()
        moved = {}
        for rank, point in enumerate(points):
            if point in moved:
                continue
            for _, index, distance in tree.find_range(point, tolerance):
                other = points[index]
                if index <= rank or other in moved:
                    continue
                if match_edges:
                    # Wider splits must have a matching edge running back to
                    # the same corner, with only a small relative discrepancy.
                    shared = (starts[other] & ends[point]) | (starts[point] & ends[other])
                    if not any(distance < (Vector(end) - Vector(point)).length * 0.02 for end in shared):
                        continue
                moved[other] = point
        # Joining one pair exposes a shared endpoint for the next pair along
        # the seam. Rebuild adjacency until no more opposed edges match.
        # Each successful pass removes at least one distinct corner.
        if match_edges and not moved:
            break
        match_edges = True
        if not moved:
            continue
        shell = [(i, tuple(moved.get(p, p) for p in tri)) for i, tri in shell]
        shell = [(i, tri) for i, tri in shell if len(set(tri)) == 3]
    return shell


def _boundary_loops(boundary, label):
    next_point = dict(boundary)
    if len(next_point) != len(boundary) or set(next_point) != set(next_point.values()):
        raise ExportCancelled(f'{label}: open edges must form separate, unbranched boundary loops')
    loops = []
    while next_point:
        first = next(iter(next_point))
        loop = [first]
        point = next_point.pop(first)
        while point != first:
            loop.append(point)
            point = next_point.pop(point)
        loops.append(loop)
    return loops


def _project_onto_edge(point, start, end):
    direction = Vector(end) - Vector(start)
    if not direction.length_squared:
        return None
    offset = Vector(point) - Vector(start)
    fraction = offset.dot(direction) / direction.length_squared
    if 0 < fraction < 1 and (offset - fraction * direction).length <= _SEAM_TOLERANCE:
        return _tool_point(Vector(start) + fraction * direction)
    return None


def _align_loops(structure, patch):
    """Walk coincident contours and record subdivisions on both operands."""
    shell_splits = defaultdict(list)
    patch_splits = defaultdict(list)
    seam = structure[0]
    patch_points = {patch[0]: seam}
    structure = [*structure, seam]
    patch = [*patch, patch[0]]
    i = j = 0
    while i + 1 < len(structure) and j + 1 < len(patch):
        a, b = structure[i + 1], patch[j + 1]
        if (Vector(a) - Vector(b)).length <= _SEAM_TOLERANCE:
            patch_points[b] = seam = a
            i += 1
            j += 1
        elif _project_onto_edge(a, seam, b) is not None:
            patch_splits[(patch[j], b)].append(a)
            seam = a
            i += 1
        elif _project_onto_edge(b, seam, a) is not None:
            point = _project_onto_edge(b, structure[i], a)
            if point is None:
                return None
            shell_splits[(structure[i], a)].append(point)
            patch_points[b] = seam = point
            j += 1
        else:
            return None
    if i == len(structure) - 1 and j == len(patch) - 1:
        return shell_splits, patch_splits, patch_points
    return None


def _match_loop(patch, structure_loops, available, tree, lookup, label):
    candidates = {}
    for start, point in enumerate(patch):
        for _, index, _ in tree.find_range(point, _SEAM_TOLERANCE):
            loop, anchor = lookup[index]
            if loop in available:
                candidates.setdefault(loop, (start, anchor))
    match = None
    for loop, (start, anchor) in candidates.items():
        contour = structure_loops[loop]
        # A shared authored corner is enough to walk the entire contour.
        structure = contour[anchor:] + contour[:anchor]
        rotated = patch[start:] + patch[:start]
        # Exported faces must traverse the shared contour in opposite directions.
        for flip_patch, ordered in ((True, rotated), (False, [rotated[0], *reversed(rotated[1:])])):
            aligned = _align_loops(structure, ordered)
            if aligned is not None:
                if match is not None:
                    raise ExportCancelled(f'{label}: boundary loop matches more than one BSP seam')
                match = loop, flip_patch, aligned
                break
    if match is None:
        raise ExportCancelled(f'{label}: open edge at {_location(patch[0])} has no matching BSP boundary loop')
    return match


def _split_faces(faces, splits, label, moved=None, reverse=False):
    for source, original in faces:
        if reverse:
            original = original[::-1]
        triangle = tuple(moved.get(point, point) for point in original) if moved else original
        if len(set(triangle)) != 3:
            raise ExportCancelled(f'{label}: aligning the boundary collapsed a face at {_location(triangle[0])}')
        pieces = [triangle]
        for side, (start, end) in enumerate(zip(original, (*original[1:], original[0]))):
            cut = splits.get((start, end))
            if cut is None:
                cut = tuple(reversed(splits.get((end, start), ())))
            if not cut:
                continue
            a, b = triangle[side], triangle[(side + 1) % 3]
            # Keep the boundary segment intact and fan each new edge to the
            # opposite corner. Other sides can then be split independently.
            for index, piece in enumerate(pieces):
                if a in piece and b in piece:
                    opposite = next(point for point in piece if point != a and point != b)
                    rim = (a, *cut, b)
                    pieces[index:index + 1] = [(u, v, opposite) for u, v in zip(rim, rim[1:])]
                    break
        yield from ((source, piece) for piece in pieces)


def _stitch_open_instances(shell, boundary, open_instances, bsp_label):
    if not boundary:
        label, _, patch_boundary = open_instances[0]
        raise ExportCancelled(
            f'{label}: open edge at {_location(patch_boundary[0][0])} has no matching BSP boundary loop')
    structure_loops = _boundary_loops(boundary, f'{bsp_label}, structure')
    lookup = [(loop, corner) for loop, points in enumerate(structure_loops) for corner in range(len(points))]
    tree = KDTree(len(lookup))
    for index, (loop, corner) in enumerate(lookup):
        tree.insert(structure_loops[loop][corner], index)
    tree.balance()
    available = set(range(len(structure_loops)))
    shell_splits = {}
    patches = []
    patch_sources = []
    flipped = set()
    for label, faces, boundary in open_instances:
        _raise_if_cancel_requested()
        splits = {}
        moved = {}
        orientations = set()
        for patch in _boundary_loops(boundary, label):
            loop, reverse, (structure_edges, patch_edges, patch_points) = _match_loop(
                patch, structure_loops, available, tree, lookup, label)
            available.remove(loop)
            orientations.add(reverse)
            shell_splits.update(structure_edges)
            splits.update(patch_edges)
            moved.update(patch_points)
        if len(orientations) != 1:
            raise ExportCancelled(f'{label}: boundary loops require conflicting face winding')
        reverse = orientations.pop()
        if reverse:
            flipped.update(source for source, _ in faces)
        patches.extend(_split_faces(faces, splits, label, moved, reverse))
        patch_sources.extend(faces)
    label = f'{bsp_label}, stitched shell'
    stitched = [*_split_faces(shell, shell_splits, label), *patches]
    volume = _check_shell(stitched, label)
    _check_tool_weld(stitched, shell, patch_sources, label)
    return stitched, flipped, volume


def _mesh_from_faces(mesh, faces, reverse):
    points = {}
    polygons = []
    for _, triangle in faces:
        winding = triangle[::-1] if reverse else triangle
        polygons.append(tuple(points.setdefault(point, len(points)) for point in winding))
    mesh.from_pydata(list(points), [], polygons)
    source = mesh.attributes.new(_SOURCE_FACE, 'INT', 'FACE')
    source.data.foreach_set('value', [index + 1 for index, _ in faces])


def _triangle_shape(a, b, c):
    ab, ac = b - a, c - a
    normal = ab.cross(ac)
    longest = max(ab.length, ac.length, (c - b).length)
    return normal, normal.length / longest if longest else 0.0


def _retriangulate_slivers(bm, source):
    for face in list(bm.faces):
        if not face.is_valid:
            continue
        normal, altitude = _triangle_shape(*(vertex.co for vertex in face.verts))
        if altitude >= _MIN_STITCH_ALTITUDE or not normal.length_squared:
            continue

        source_index = face[source]
        for loop in face.loops:
            edge = loop.edge
            if not edge.is_manifold or not edge.is_contiguous:
                continue
            neighbor = next(other for other in edge.link_faces if other != face)
            if neighbor[source] != source_index:
                continue
            a, b, c = loop.vert, loop.link_loop_next.vert, loop.link_loop_prev.vert
            d = next(vertex for vertex in neighbor.verts if vertex not in (a, b))
            if bm.edges.get((c, d)) is not None:
                continue
            if abs((d.co - a.co).dot(normal.normalized())) > _SEAM_TOLERANCE:
                continue

            first, first_altitude = _triangle_shape(a.co, d.co, c.co)
            second, second_altitude = _triangle_shape(d.co, b.co, c.co)
            # Both triangles must retain the original winding, which keeps the
            # new diagonal inside the quad and preserves the exact boundary.
            if first.dot(normal) <= 0 or second.dot(normal) <= 0:
                continue
            if min(first_altitude, second_altitude) < _MIN_STITCH_ALTITUDE:
                continue
            rotated = bmesh.ops.rotate_edges(bm, edges=[edge], use_ccw=False)['edges']
            if rotated:
                for triangle in rotated[0].link_faces:
                    triangle[source] = source_index
                break


def _face_shape(face, moved, position):
    return _triangle_shape(*(position if vertex == moved else vertex.co for vertex in face.verts))


def _can_move_vertex(vertex, position, faces):
    for face in faces:
        normal, altitude = _triangle_shape(*(corner.co for corner in face.verts))
        new_normal, new_altitude = _face_shape(face, vertex, position)
        if normal.dot(new_normal) <= 0 or new_altitude < min(altitude, _MIN_STITCH_ALTITUDE) - _SEAM_TOLERANCE:
            return False
    return True


def _cut_snap_distance(point):
    # Boolean intersections of export-space float32 planes can land a few
    # representable steps from an existing cutter corner.
    exponent = frexp(max(map(abs, point)))[1]
    return max(_SEAM_TOLERANCE, ldexp(8.0, exponent - 24))


def _cut_snap_anchors(bm, generated, cutter_points):
    fixed = [vertex for vertex in bm.verts if vertex not in generated]
    if not fixed:
        return set()
    tree = KDTree(len(fixed))
    for i, vertex in enumerate(fixed):
        tree.insert(vertex.co, i)
    tree.balance()
    anchors = set()
    for vertex in generated:
        hits = tree.find_range(vertex.co, _WELD_DISTANCE)
        if len(hits) > 1:
            return None
        if not hits:
            continue
        point, index, distance = hits[0]
        if distance > _cut_snap_distance(point) or _tool_point(point) not in cutter_points:
            return None
        anchors.add(fixed[index])
    return anchors


def _move_distance(origins, position):
    return max((origin - position).length for origin in origins)


def _collapse_cut_edges(bm, generated, anchors, source, cutter_faces):
    changed = False
    edges = sorted((edge for edge in bm.edges if edge.calc_length() < _WELD_DISTANCE
                    and any(vertex in generated for vertex in edge.verts)), key=lambda edge: edge.calc_length())
    for edge in edges:
        if not edge.is_valid or not edge.is_manifold or not edge.is_contiguous:
            continue
        a, b = edge.verts
        anchored = a in anchors or b in anchors
        if not anchored and (a not in generated or b not in generated):
            continue
        first, second = edge.link_faces
        if not anchored and (first[source] in cutter_faces) == (second[source] in cutter_faces):
            continue
        neighbors = [{link.other_vert(vertex) for link in vertex.link_edges} for vertex in (a, b)]
        shared = {vertex for face in edge.link_faces for vertex in face.verts if vertex not in (a, b)}
        if neighbors[0] & neighbors[1] != shared:
            continue
        removed = set(edge.link_faces)
        for move, keep in ((a, b), (b, a)):
            if move not in generated:
                continue
            distance = _move_distance(generated[move], keep.co)
            if distance >= _WELD_DISTANCE or (keep in anchors and distance > _cut_snap_distance(keep.co)):
                continue
            if not _can_move_vertex(move, keep.co, set(move.link_faces) - removed):
                continue
            origins = generated.pop(move)
            if keep in generated:
                generated[keep] += origins
            bmesh.ops.weld_verts(bm, targetmap={move: keep})
            changed = True
            break
    return changed


def _cut_vertex_planes(vertex, source):
    normals = {}
    for face in vertex.link_faces:
        normal, _ = _triangle_shape(*(corner.co for corner in face.verts))
        index = face[source]
        if index not in normals or normal.length_squared > normals[index].length_squared:
            normals[index] = normal
    return [normal.normalized() for normal in normals.values() if normal.length_squared]


def _widen_cut_slivers(bm, generated, source):
    changed = False
    minimum = _MIN_STITCH_ALTITUDE + 4 * _SEAM_TOLERANCE
    max_shift = _WELD_DISTANCE - _SEAM_TOLERANCE
    for face in bm.faces:
        a, b, c = (vertex.co for vertex in face.verts)
        normal, altitude = _triangle_shape(a, b, c)
        if altitude >= _MIN_STITCH_ALTITUDE or not normal.length_squared:
            continue
        longest = max((b - a).length, (c - b).length, (a - c).length)
        candidates = []
        for loop in face.loops:
            vertex = loop.vert
            if vertex not in generated:
                continue
            edge = loop.link_loop_prev.vert.co - loop.link_loop_next.vert.co
            # Increase area in the source plane by widening the altitude to
            # the opposite edge. The whole vertex fan follows the same corner.
            plane = normal.normalized()
            push = plane.cross(edge).normalized()
            shift = (minimum - altitude) * (longest / edge.length)
            supports = _cut_vertex_planes(vertex, source)
            directions = [push]
            # Prefer sliding along the intersection of the cutter and the
            # structure planes. Pushing across that seam can tilt a flat floor.
            for support in supports:
                tangent = plane.cross(support)
                if tangent.length_squared > 1e-8:
                    directions.append(tangent.normalized())
            for direction in directions:
                gain = direction.dot(push)
                if not gain:
                    continue
                signed_shift = max(-max_shift, min(max_shift, shift / gain))
                position = Vector(_tool_point(vertex.co + signed_shift * direction))
                distance = _move_distance(generated[vertex], position)
                if distance < _WELD_DISTANCE:
                    offset = position - vertex.co
                    plane_error = max(abs(offset.dot(support)) for support in supports)
                    candidates.append((plane_error, distance, vertex, position))
        for _, _, vertex, position in sorted(candidates, key=lambda item: item[:2]):
            if _face_shape(face, vertex, position)[1] < _MIN_STITCH_ALTITUDE:
                continue
            if not _can_move_vertex(vertex, position, vertex.link_faces):
                continue
            vertex.co = position
            changed = True
            break
    return changed


def _simplify_cut_seams(bm, source, cutter_faces, protected, triangles):
    # Remove redundant intersections on straight cut segments. Keep authored
    # corners and material transitions even when the segment is collinear.
    for vertex in list(bm.verts):
        if not vertex.is_valid or tuple(vertex.co) in protected:
            continue
        seam = []
        for edge in vertex.link_edges:
            if edge.is_contiguous and len({face[source] in cutter_faces for face in edge.link_faces}) == 2:
                seam.append(edge)
        if len(seam) != 2:
            continue
        materials = {(face[source] in cutter_faces, triangles[face[source] - 1].material)
                     for face in vertex.link_faces}
        if len(materials) > 2:
            continue
        start, end = (edge.other_vert(vertex).co for edge in seam)
        direction = end - start
        if not direction.length_squared:
            continue
        fraction = (vertex.co - start).dot(direction) / direction.length_squared
        if not 0 < fraction < 1 or (start + direction * fraction - vertex.co).length > 0.005:
            continue
        for edge in sorted(seam, key=lambda e: e.calc_length()):
            keep = edge.other_vert(vertex)
            common = {e.other_vert(vertex) for e in vertex.link_edges} & {e.other_vert(keep) for e in keep.link_edges}
            if len(common) != 2:
                continue
            if not _can_move_vertex(vertex, keep.co, set(vertex.link_faces) - set(edge.link_faces)):
                continue
            bmesh.ops.weld_verts(bm, targetmap={vertex: keep})
            break


def _absorb_slivers(bm, source):
    # When a cut runs along a triangle edge, the strip between the two can
    # be thinner than Tool can store. Split the adjacent face at the middle
    # corner, carrying its source interpolation across just that strip.
    for _ in range(12):
        changed = False
        for face in list(bm.faces):
            if not face.is_valid:
                continue
            _, altitude = _triangle_shape(*(v.co for v in face.verts))
            if altitude >= _MIN_STITCH_ALTITUDE:
                continue
            loop = max(face.loops, key=lambda item: item.edge.calc_length())
            edge = loop.edge
            if not edge.is_manifold or not edge.is_contiguous:
                continue
            neighbor = next(other for other in edge.link_faces if other != face)
            a, b, c = loop.vert, loop.link_loop_next.vert, loop.link_loop_prev.vert
            d = next(v for v in neighbor.verts if v not in (a, b))
            if bm.edges.get((c, d)) is not None:
                continue
            reference, old_height = _triangle_shape(b.co, a.co, d.co)
            first, h1 = _triangle_shape(a.co, d.co, c.co)
            second, h2 = _triangle_shape(d.co, b.co, c.co)
            if first.dot(reference) <= 0 or second.dot(reference) <= 0:
                continue
            if min(h1, h2) <= min(altitude, old_height):
                continue
            index = neighbor[source]
            rotated = bmesh.ops.rotate_edges(bm, edges=[edge], use_ccw=False)['edges']
            if rotated:
                for triangle in rotated[0].link_faces:
                    triangle[source] = index
                changed = True
        if not changed:
            break


def _collapse_flat_slivers(bm, source, triangles, protected):
    # Tool projects nearly coplanar points onto BSP planes. A thin wedge
    # can pass the altitude check and still flatten during that projection.
    # Close its short edge only when both adjacent fans stay well formed.
    for face in list(bm.faces):
        if not face.is_valid:
            continue
        normal, height = _triangle_shape(*(v.co for v in face.verts))
        if height >= 2 * _WELD_DISTANCE:
            continue
        short = min(face.edges, key=lambda e: e.calc_length())
        length = short.calc_length()
        if not short.is_contiguous or length > 4 * _WELD_DISTANCE:
            continue
        # Even across a crease, a short edge can shrink below the weld
        # distance when Tool projects its endpoints onto different planes.
        if length >= 2 * _WELD_DISTANCE:
            long = max(face.edges, key=lambda e: e.calc_length())
            if not long.is_contiguous:
                continue
            other = next(f for f in long.link_faces if f != face)
            if triangles[face[source] - 1].material != triangles[other[source] - 1].material:
                continue
            adjacent, _ = _triangle_shape(*(v.co for v in other.verts))
            if normal.normalized().dot(adjacent.normalized()) < 0.99999:
                continue
        a, b = short.verts
        if tuple(a.co) in protected and tuple(b.co) in protected:
            continue
        if len({e.other_vert(a) for e in a.link_edges} & {e.other_vert(b) for e in b.link_edges}) != 2:
            continue
        choices = []
        for drop, keep in ((a, b), (b, a)):
            fan = set(drop.link_faces) - set(short.link_faces)
            if not _can_move_vertex(drop, keep.co, fan):
                continue
            normals = (_triangle_shape(*(v.co for v in f.verts))[0].normalized() for f in fan)
            error = max((abs(n.dot(keep.co - drop.co)) for n in normals), default=0)
            if error <= 2 * _WELD_DISTANCE:
                choices.append((error, drop, keep))
        if choices:
            _, drop, keep = min(choices, key=lambda choice: choice[0])
            bmesh.ops.weld_verts(bm, targetmap={drop: keep})


def _weld_short_edges(bm):
    # Only collapse connected corners, never bridge nearby disconnected surfaces.
    targets = {}
    keep = set()
    for edge in bm.edges:
        a, b = edge.verts
        if max(map(abs, a.co - b.co)) >= _WELD_DISTANCE:
            continue
        if a in targets or b in targets:
            continue
        if b in keep:
            a, b = b, a
        if b not in keep:
            targets[b] = a
            keep.add(a)
    if targets:
        bmesh.ops.weld_verts(bm, targetmap=targets)


def _mesh_faces(mesh, label, allowed_sources, shell, solid, *, repair=False, triangles=None):
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        source = bm.faces.layers.int.get(_SOURCE_FACE)
        if source is None:
            raise ExportCancelled(f'{label}: Boolean lost its source face data')
        # Cut polygons can have several nearly collinear boundary vertices.
        # Beauty triangulation can avoid slivers without moving the boundary.
        bmesh.ops.triangulate(bm, faces=list(bm.faces), quad_method='BEAUTY', ngon_method='BEAUTY')
        cutter_points = {point for _, triangle in solid for point in triangle}
        protected = cutter_points | {point for _, triangle in shell for point in triangle}
        if repair:
            _weld_short_edges(bm)
            _simplify_cut_seams(bm, source, {i + 1 for i, _ in solid}, protected, triangles)
            _absorb_slivers(bm, source)
        _retriangulate_slivers(bm, source)
        changed = False
        generated = {vertex: (vertex.co.copy(),) for vertex in bm.verts if _tool_point(vertex.co) not in protected}
        # Keep real clearances to input geometry for the Tool weld check.
        if generated and (anchors := _cut_snap_anchors(bm, generated, cutter_points)) is not None:
            changed = _collapse_cut_edges(bm, generated, anchors, source, {index + 1 for index, _ in solid})
            if changed:
                _retriangulate_slivers(bm, source)
            changed |= _widen_cut_slivers(bm, generated, source)
        if repair:
            _collapse_flat_slivers(bm, source, triangles, protected)
        if repair or changed:
            bm.to_mesh(mesh)
            mesh.update()
        points = {vertex: _tool_point(vertex.co) for vertex in bm.verts}
        faces = [(face[source] - 1, tuple(points[vertex] for vertex in reversed(face.verts[:])))
                 for face in bm.faces]
    finally:
        bm.free()
    if any(index not in allowed_sources for index, _ in faces):
        raise ExportCancelled(f'{label}: Boolean generated a face without a source material')
    return faces


def _check_tool_weld(faces, shell, solid, label):
    original_triangles = {(i, frozenset(points)) for i, points in (*shell, *solid)}
    original_points = {point for _, triangle in shell for point in triangle}
    points = list(dict.fromkeys(point for _, tri in faces for point in tri))
    tree = KDTree(len(points))
    for index, point in enumerate(points):
        tree.insert(point, index)
    tree.balance()
    for index, point in enumerate(points):
        if point in original_points:
            continue
        for _, other, _ in tree.find_range(point, _WELD_DISTANCE):
            if index != other:
                raise ExportCancelled(
                    f'{label}: Tool could weld {_location(point)} to {_location(points[other])}')

    for source, triangle in faces:
        if (source, frozenset(triangle)) in original_triangles:
            continue
        a = triangle[0]
        _, altitude = _triangle_shape(*(Vector(point) for point in triangle))
        if altitude < _MIN_STITCH_ALTITUDE:
            raise ExportCancelled(
                f'{label}: Tool could drop a stitched triangle with altitude {altitude:.5g} at {_location(a)}')


def _corner(position, source_vertices, source_points, normal_sign):
    # Evaluate the original corner attributes on the source triangle. Per-corner
    # data stays independent even where the Boolean shares the collision vertex.
    a, b, c = (Vector(point) for point in source_points)
    ab, ac, ap = b - a, c - a, Vector(position) - a
    cross = ab.cross(ac)
    v = ap.cross(ac).dot(cross) / cross.length_squared
    w = ab.cross(ap).dot(cross) / cross.length_squared
    weights = (1 - v - w, v, w)
    normal = sum((Vector(vertex.normal) * weight for vertex, weight in zip(source_vertices, weights)),
                 Vector((0, 0, 0))).normalized() * normal_sign
    # JMS 8200 stores one UV layer and a single implied BSP root.
    uvs = tuple(vertex.uvs[0] if vertex.uvs else (0, 0) for vertex in source_vertices)
    uv = tuple(sum(weight * coord for weight, coord in zip(weights, axis)) for axis in zip(*uvs))
    return Vertex(position, tuple(normal), source_vertices[0].influences, (uv,))


def _has_evaluated_volume(room, context) -> bool | None:
    """Return None if the solver produces an open surface."""
    context.view_layer.update()
    evaluated = room.evaluated_get(context.evaluated_depsgraph_get())
    mesh = evaluated.to_mesh()
    bm = bmesh.new()
    try:
        if not mesh or not mesh.polygons:
            return False
        bm.from_mesh(mesh)
        if any(not edge.is_manifold for edge in bm.edges):
            return None
        return bm.calc_volume() > _SEAM_TOLERANCE ** 3
    finally:
        bm.free()
        evaluated.to_mesh_clear()


def _nested_cutters(solids, room, prop_mesh, boolean, context):
    if len(solids) < 2:
        return set()
    bounds = []
    for _, faces, _, _ in solids:
        points = [point for _, triangle in faces for point in triangle]
        bounds.append(tuple((min(axis), max(axis)) for axis in zip(*points)))

    original = room.data
    test_mesh = None
    nested = set()
    try:
        for index, (_, faces, reverse, volume) in enumerate(solids):
            # Check plausible containers with the Boolean. Bounds alone can
            # include playable space in the notch of a concave cutter.
            containers = [i for i, (_, _, _, other_volume) in enumerate(solids)
                          if (other_volume, -i) > (volume, -index)
                          and all(outer_min <= inner_min and inner_max <= outer_max
                                  for (outer_min, outer_max), (inner_min, inner_max)
                                  in zip(bounds[i], bounds[index]))]
            if not containers:
                continue
            _raise_if_cancel_requested()
            if test_mesh is None:
                test_mesh = bpy.data.meshes.new('Halo 1 instance containment')
            test_mesh.clear_geometry()
            _mesh_from_faces(test_mesh, faces, reverse)
            room.data = test_mesh
            for i in containers:
                _, container_faces, container_reverse, _ = solids[i]
                prop_mesh.clear_geometry()
                _mesh_from_faces(prop_mesh, container_faces, container_reverse)
                if _has_evaluated_volume(room, context) is False:
                    # Retain the outside-BSP diagnostic for cutters with no
                    # volume inside the original playable shell.
                    room.data = original
                    prop_mesh.clear_geometry()
                    _mesh_from_faces(prop_mesh, faces, reverse)
                    boolean.operation = 'INTERSECT'
                    if _has_evaluated_volume(room, context):
                        nested.add(index)
                    boolean.operation = 'DIFFERENCE'
                    break
    finally:
        room.data = original
        boolean.operation = 'DIFFERENCE'
        if test_mesh is not None:
            bpy.data.meshes.remove(test_mesh)
    return nested


def _cut_attempts(repair):
    # Always try the authored placement first. On a repaired shell, retry
    # failed cuts on either side of coincident planes at bounded JMS offsets.
    yield (0, 0, 0)
    if repair:
        for size in (0.05, 0.2):
            for signs in product((-1, 1), repeat=3):
                yield tuple(size * sign for sign in signs)


def _contact_solid(solid, reverse, tree):
    # Close sub-weld air gaps between opposing planes before the Boolean.
    # Otherwise Tool may clip the two nearly coincident surfaces away.
    offsets = defaultdict(list)
    for _, tri in solid:
        a, b, c = map(Vector, tri)
        normal = (b - a).cross(c - a).normalized()
        if reverse:
            normal.negate()
        if not any(normal.dot(other) < -0.99999
                   for p in ((a + b + c) / 3, a, b, c)
                   for _, other, _, _ in tree.find_nearest_range(p, 0.025)):
            continue
        for point in tri:
            if not any(normal.dot(other) > 0.99999 for other in offsets[point]):
                offsets[point].append(normal)
    moved = {p: _tool_point(Vector(p) + sum(normals, Vector()) * 0.15) for p, normals in offsets.items()}
    return [(i, tuple(moved.get(p, p) for p in tri)) for i, tri in solid]


def _unfold_faces(solid, triangles, label):
    # An imported concave polygon can be triangulated across its own recess.
    # Refill only folded, single-material planar disks with the same perimeter.
    points = dict(solid)
    normals = {i: _triangle_shape(*map(Vector, tri))[0].normalized() for i, tri in solid}
    edges = {(a, b): i for i, tri in solid for a, b in zip(tri, (*tri[1:], tri[0]))}
    folded = {i for (a, b), i in edges.items() if normals[i].dot(normals[edges[b, a]]) < -0.99999}
    removed = set()
    replacements = []
    while folded:
        seed = min(folded)
        normal = normals[seed]
        origin = Vector(points[seed][0])
        patch = set()
        pending = {seed}
        while pending:
            i = pending.pop()
            patch.add(i)
            tri = points[i]
            for a, b in zip(tri, (*tri[1:], tri[0])):
                j = edges[b, a]
                if j in patch or triangles[j].material != triangles[seed].material:
                    continue
                if abs(normals[j].dot(normal)) > 0.99999 and all(
                        abs((Vector(p) - origin).dot(normal)) < 0.01 for p in points[j]):
                    pending.add(j)
        folded.difference_update(patch)
        if patch & removed or not any(normals[i].dot(normal) < 0 for i in patch):
            continue
        boundary = [(a, b) for tri in (points[i] for i in sorted(patch))
                    for a, b in zip(tri, (*tri[1:], tri[0])) if edges[b, a] not in patch]
        if len(dict(boundary)) != len(boundary):
            continue
        loops = _boundary_loops(boundary, label)
        if len(loops) != 1 or len(loops[0]) != len(patch) + 2:
            continue
        rim = loops[0]
        vectors = [Vector(p) for p in rim]
        new = []
        for corners in tessellate_polygon([vectors]):
            a, b, c = (vectors[k] for k in corners)
            direction = (b - a).cross(c - a)
            center = (a + b + c) / 3
            # Interpolate from the nearest correctly facing source triangle.
            def distance(i):
                nearest = closest_point_on_tri(center, *map(Vector, points[i]))
                return (nearest - center).length_squared, i
            source = min((i for i in patch if normals[i].dot(direction) > 0), key=distance, default=None)
            if source is None:
                break
            new.append((source, tuple(rim[k] for k in corners)))
        if len(new) == len(patch) and _unpaired_edges(new) == set(boundary):
            removed.update(patch)
            replacements.extend(new)
    if removed:
        utils.print_step(f'{label}: retriangulated {len(removed)} faces in folded planar patches')
    return [(i, tri) for i, tri in solid if i not in removed] + replacements


def _subtract_instances(shell, solids, allowed_sources, context, faces, repair, volume, triangles):
    meshes = set()
    objects = []
    try:
        room_mesh = bpy.data.meshes.new('Halo 1 BSP stitch')
        meshes.add(room_mesh)
        _mesh_from_faces(room_mesh, shell, reverse=True)
        original_mesh = room_mesh
        prop_mesh = bpy.data.meshes.new('Halo 1 instance solid')
        meshes.add(prop_mesh)
        for name, data in (('Halo 1 BSP stitch', room_mesh), ('Halo 1 instance solid', prop_mesh)):
            obj = bpy.data.objects.new(name, data)
            objects.append(obj)
            context.scene.collection.objects.link(obj)
        room, prop = objects
        boolean = room.modifiers.new('Stitch instanced geometry', 'BOOLEAN')
        boolean.operation = 'DIFFERENCE'
        boolean.solver = 'EXACT'
        boolean.object = prop
        nested = _nested_cutters(solids, room, prop_mesh, boolean, context)
        if repair:
            # Exact can discard entire connected rooms on nearly coincident
            # imported seams. The joined inputs are now closed manifolds.
            boolean.solver = 'MANIFOLD'
        sources = shell
        for index, (label, solid, reverse, cutter_volume) in enumerate(solids):
            _raise_if_cancel_requested()
            indices = {source for source, _ in solid}
            allowed_sources.update(indices)
            if index in nested:
                continue
            originals = solid
            if repair:
                originals = _contact_solid(solid, reverse, _surface_tree([tri for _, tri in sources]))
                _check_shell(originals, label)
                solid = _unfold_faces(originals, triangles, label)
                cutter_volume = abs(_check_shell(solid, label))
            prop_mesh.clear_geometry()
            _mesh_from_faces(prop_mesh, solid, reverse)
            failure = None
            for offset in _cut_attempts(repair):
                _raise_if_cancel_requested()
                prop.location = offset
                context.view_layer.update()
                depsgraph = context.evaluated_depsgraph_get()
                result = bpy.data.meshes.new_from_object(room.evaluated_get(depsgraph),
                                                         preserve_all_data_layers=True, depsgraph=depsgraph)
                meshes.add(result)
                shifted = solid if not any(offset) else [
                    (i, tuple(_tool_point(Vector(p) + prop.location) for p in tri)) for i, tri in solid]
                try:
                    baked = _mesh_faces(result, label, allowed_sources, sources, shifted,
                                        repair=repair, triangles=triangles)
                    new_volume = -_check_shell(baked, f'{label}, stitched shell')
                    tolerance = volume * 1e-5
                    if new_volume > volume + tolerance:
                        raise ExportCancelled(f'{label}: subtraction increased the playable volume')
                    if new_volume <= 0 or volume - new_volume > cutter_volume + tolerance:
                        raise ExportCancelled(f'{label}: Boolean removed more volume than the cutter encloses')
                    _check_tool_weld(baked, sources, shifted, label)
                except ExportCancelled as exc:
                    failure = failure or exc
                    meshes.remove(result)
                    bpy.data.meshes.remove(result)
                    continue
                if any(offset):
                    if not any(i in indices for i, _ in baked):
                        raise failure
                    utils.print_step(f'{label}: adjusted cut by {offset} JMS to avoid a degenerate seam')
                break
            else:
                raise failure
            if not any(index in indices for index, _ in baked):
                # A cutter can have a volume in the original room that earlier
                # cuts have already removed. Keep the current shell in that case.
                if room_mesh != original_mesh:
                    boolean.operation = 'INTERSECT'
                    try:
                        if _has_evaluated_volume(room, context) is False:
                            room.data = original_mesh
                            if _has_evaluated_volume(room, context):
                                meshes.remove(result)
                                bpy.data.meshes.remove(result)
                                continue
                    finally:
                        room.data = room_mesh
                        boolean.operation = 'DIFFERENCE'
                raise ExportCancelled(f'{label}: the solid contributes no surface to this BSP')
            volume = new_volume
            for source, triangle in originals:
                if any(offset):
                    triangle = tuple(_tool_point(Vector(p) + prop.location) for p in triangle)
                faces[source] = source, triangle
            room.data = result
            if room_mesh != original_mesh:
                meshes.remove(room_mesh)
                bpy.data.meshes.remove(room_mesh)
            room_mesh = result
            sources = baked
    finally:
        bpy.data.batch_remove(objects)
        bpy.data.batch_remove(meshes)
    return sources


def _surface_tree(triangles, *, epsilon=_SEAM_TOLERANCE):
    points = {}
    polygons = [tuple(points.setdefault(point, len(points)) for point in triangle)
                for triangle in triangles]
    return BVHTree.FromPolygons(list(points), polygons, all_triangles=True, epsilon=epsilon)


def _split_at_plane(polygon, normal, offset):
    distances = [normal.dot(point) - offset for point in polygon]
    if min(distances) >= -_SEAM_TOLERANCE or max(distances) <= _SEAM_TOLERANCE:
        return (polygon,)

    front, back = [], []
    for i, point in enumerate(polygon):
        start, end = distances[i - 1], distances[i]
        if min(start, end) < -_SEAM_TOLERANCE and max(start, end) > _SEAM_TOLERANCE:
            intersection = polygon[i - 1].lerp(point, start / (start - end))
            front.append(intersection)
            back.append(intersection)
        if end >= -_SEAM_TOLERANCE:
            front.append(point)
        if end <= _SEAM_TOLERANCE:
            back.append(point)
    return front, back


def _clip_proxy_faces(faces, proxy_faces, shell, label, *, render_flags=None):
    """Clip detached collision and render surfaces to the playable side of the BSP."""
    if not shell:
        raise ExportCancelled(f'{label}: instance collision proxies require sealing structure surfaces')

    shell_triangles = [triangle for _, triangle in shell]
    # A nonzero BVH epsilon also gives ray casts a radius. At large JMS
    # coordinates those swept hits can report the wrong side of the wall.
    # Keep the intersection tolerance on the detached mesh only.
    shell_tree = _surface_tree(shell_triangles, epsilon=0.0)
    proxy_indices = list(proxy_faces)
    proxy_tree = _surface_tree([faces[index][1] for index in proxy_indices])
    overlaps = defaultdict(list)
    for face_index, shell_index in proxy_tree.overlap(shell_tree):
        overlaps[face_index].append(shell_index)

    ray = Vector((0.83, 0.37, 0.41)).normalized()
    clipped = []
    for face_index, index in enumerate(proxy_indices):
        _raise_if_cancel_requested()
        points = [Vector(point) for point in faces[index][1]]
        # Detached colliders end just inside the shell to stay out of Tool's
        # weld distance. The structure itself still provides the floor/wall.
        inset = 1.1 * _WELD_DISTANCE if proxy_faces[index] else 0.0
        polygons = [points]
        planes = set()
        for shell_index in sorted(overlaps[face_index]):
            a, b, c = (Vector(point) for point in shell_triangles[shell_index])
            normal = (b - a).cross(c - a).normalized()
            if not normal.length_squared:
                continue
            offset = normal.dot(a) + inset
            key = tuple(round(component, 6) for component in normal), round(offset, 4)
            if key in planes:
                continue
            planes.add(key)
            polygons = [part for polygon in polygons for part in _split_at_plane(polygon, normal, offset)]

        visible = []
        for polygon in polygons:
            center = sum(polygon, Vector((0, 0, 0))) / len(polygon)
            nearest, inward, _, _ = shell_tree.find_nearest(center, max(_SEAM_TOLERANCE, inset - _SEAM_TOLERANCE))
            if nearest is not None:
                if render_flags is None:
                    continue
                # Keep flush overlays and two-sided detail. A single-sided
                # back cap lying against the wall faces entirely into solid.
                normal = _triangle_shape(*points)[0].normalized()
                if ('%' not in render_flags[index] and normal.dot(inward) < -0.99999
                        and all(shell_tree.find_nearest(p, _SEAM_TOLERANCE)[0] is not None for p in polygon)):
                    continue
                visible.append(polygon)
                continue
            # The shell winds into the playable space. The first intersection
            # of a ray from an interior point must face back toward the ray.
            _, normal, _, _ = shell_tree.ray_cast(center, ray)
            if normal is None or normal.dot(ray) >= 0:
                continue
            visible.append(polygon)

        if render_flags is not None and len(visible) == len(polygons):
            clipped.append(faces[index])
            continue
        for polygon in visible:
            a, *rest = tuple(_tool_point(point) for point in polygon)
            for b, c in zip(rest, rest[1:]):
                _, height = _triangle_shape(Vector(a), Vector(b), Vector(c))
                if not height:
                    continue
                if render_flags is not None and (height < _WELD_DISTANCE or any(
                        max(map(abs, Vector(p) - Vector(q))) < _WELD_DISTANCE
                        for p, q in ((a, b), (b, c), (c, a)))):
                    continue
                clipped.append((index, (a, b, c)))
    return clipped


def _merge_roundoff_edges(faces):
    # A collapsed bevel can retain tiny, doubled triangles after conversion
    # to JMS. Match only connected corners so nearby separate solids stay apart.
    links = defaultdict(set)
    for _, tri in faces:
        for a, b in zip(tri, (*tri[1:], tri[0])):
            if a != b and (Vector(a) - Vector(b)).length <= _SEAM_TOLERANCE:
                links[a].add(b)
                links[b].add(a)
    if not links:
        return faces
    counts = Counter(p for _, tri in faces for p in tri)
    moved = {}
    while links:
        pending = {next(iter(links))}
        group = set()
        while pending:
            point = pending.pop()
            group.add(point)
            pending.update(links.pop(point) - group)
        target = min(group, key=lambda p: (-counts[p], p))
        if all((Vector(p) - Vector(target)).length <= _SEAM_TOLERANCE for p in group):
            moved.update(dict.fromkeys(group, target))
    return [(i, tuple(moved.get(p, p) for p in tri)) for i, tri in faces]


def _intersecting_parts(faces):
    # Manifold assumes that a single operand does not intersect itself.
    # Cut overlapping disconnected solids separately so their union is removed.
    by_point = defaultdict(list)
    for i, (_, tri) in enumerate(faces):
        for p in tri:
            by_point[p].append(i)
    component = {}
    parts = []
    for i in range(len(faces)):
        if i in component:
            continue
        pending = [i]
        part = []
        while pending:
            j = pending.pop()
            if j in component:
                continue
            component[j] = len(parts)
            part.append(j)
            for p in faces[j][1]:
                pending.extend(by_point.pop(p, ()))
        parts.append([faces[j] for j in sorted(part)])
    if len(parts) > 1:
        tree = _surface_tree([tri for _, tri in faces])
        if any(component[i] != component[j] for i, j in tree.overlap(tree)):
            return parts
    return [faces]


def _overlap_in_plane(first, second, normal):
    # A shared boundary is fine. Require positive overlap on every separating axis.
    origin = first[0]
    for polygon in (first, second):
        for i, point in enumerate(polygon):
            axis = normal.cross(point - polygon[i - 1]).normalized()
            a = [axis.dot(p - origin) for p in first]
            b = [axis.dot(p - origin) for p in second]
            if min(max(a), max(b)) - max(min(a), min(b)) < _SEAM_TOLERANCE:
                return False
    return True


def _inset_collision_sheets(shell, sheets):
    # Tool rejects overlapping coplanar collision, including invisible
    # blockers. Move affected corners toward the playable side just beyond
    # the plane tolerance. Adjacent sheet triangles share the displacement.
    if not sheets or not shell:
        return sheets
    plane_distance = 2.5 * _WELD_DISTANCE
    tree = _surface_tree([tri for _, tri in shell])
    offsets = defaultdict(list)
    for _, tri in sheets:
        points = list(map(Vector, tri))
        normal = _triangle_shape(*points)[0].normalized()
        center = sum(points, Vector()) / 3
        radius = max((p - center).length for p in points) + plane_distance
        for _, inward, j, _ in tree.find_nearest_range(center, radius):
            if abs(normal.dot(inward)) < 0.999:
                continue
            wall = list(map(Vector, shell[j][1]))
            if any(abs(normal.dot(p - points[0])) > plane_distance for p in wall):
                continue
            if not _overlap_in_plane(points, wall, normal):
                continue
            for point in tri:
                if not any(abs(inward.dot(n)) > 0.999 for n in offsets[point]):
                    offsets[point].append(inward)
    inset = plane_distance + _WELD_DISTANCE
    moved = {p: _tool_point(Vector(p) + sum(normals, Vector()) * inset) for p, normals in offsets.items()}
    if moved:
        utils.print_step(f'Inset {len(moved)} collision sheet corners to avoid coplanar BSP overlap')
    return [(i, tuple(moved.get(p, p) for p in tri)) for i, tri in sheets]


def _align_detached_edges(shell, detached):
    # A collision sheet meeting a wall just past its corner can overlap the
    # wall after Tool projects both onto one plane. Require a corresponding
    # structure edge at both ends before adjusting the sheet.
    if not detached or not shell:
        return {}
    edges = {(a, b) for _, tri in shell for a, b in zip(tri, (*tri[1:], tri[0]))}
    points = sorted({a for a, _ in edges})
    tree = KDTree(len(points))
    for i, point in enumerate(points):
        tree.insert(point, i)
    tree.balance()
    nearest = {p: tree.find(p) for _, tri in detached for p in tri}
    moved = {}
    for _, tri in detached:
        for a, b in zip(tri, (*tri[1:], tri[0])):
            _, i, da = nearest[a]
            _, j, db = nearest[b]
            if max(da, db) > min(4 * _WELD_DISTANCE, (Vector(a) - Vector(b)).length * 0.02):
                continue
            if (points[i], points[j]) in edges:
                moved[a], moved[b] = points[i], points[j]
    return moved


def bake_instances(asset, placements, context, *, proxy_faces=None):
    """Stitch sealing instances and add detached render and collision surfaces."""
    bsp_label = f'BSP [{asset.name}]'
    triangles = asset.triangles
    vertices = list(asset.vertices)
    sealing = [_seals_bsp(material.name) for material in asset.materials]
    flags = [_material_flags(material.name) for material in asset.materials]
    render_faces = {i: flags[triangles[i].material] for _, indices in placements for i in indices
                    if '!' in flags[triangles[i].material]}
    # Keep render-only and other non-sealing faces in the JMS outside the stitch.
    placements = [(name, [index for index in indices if sealing[triangles[index].material]])
                  for name, indices in placements]
    placements = [(name, indices) for name, indices in placements if indices]
    if not placements and not proxy_faces:
        return
    points = [_tool_point(vertex.position) for vertex in vertices]
    faces = [(index, tuple(points[vertex] for vertex in triangle.vertices))
             for index, triangle in enumerate(triangles)]
    instance_indices = {index for _, indices in placements for index in indices}
    shell = [face for face in faces if face[0] not in instance_indices and sealing[triangles[face[0]].material]]
    allowed_sources = {index for index, _ in shell}

    open_instances = []
    solids = []
    flipped_instances = set()
    collapsed = set()
    for name, indices in placements:
        _raise_if_cancel_requested()
        label = f'{bsp_label}, instanced geometry [{name}]'
        # A zero-length edge can disappear at JMS precision. Its triangle
        # contributes no area. Still validate the entire remaining boundary.
        placement = []
        for index, tri in _merge_roundoff_edges([faces[i] for i in indices]):
            if len(set(tri)) < 3:
                collapsed.add(index)
            else:
                faces[index] = index, tri
                placement.append(faces[index])
        boundary, volume = _inspect_surface(placement, label)
        if boundary:
            open_instances.append((label, placement, boundary))
        else:
            if not volume:
                raise ExportCancelled(f'{label}: surfaces must enclose a volume')
            parts = _intersecting_parts(placement)
            if len(parts) > 1:
                utils.print_step(f'{label}: cutting {len(parts)} overlapping solid components separately')
            for part in parts:
                part_volume = volume if part is placement else _check_shell(part, label)
                if (part_volume < 0) != (volume < 0):
                    raise ExportCancelled(f'{label}: overlapping solids have conflicting winding')
                solids.append((label, part, volume < 0, abs(part_volume)))
            if volume < 0:
                flipped_instances.update(indices)

    if collapsed:
        utils.print_step(f'{bsp_label}: removed {len(collapsed)} collapsed instance triangles for export')
    # Imported instances can have the same precision problems as a split
    # structure, even when the room itself already has a closed boundary.
    repair = bool(collapsed)
    if open_instances:
        boundary, _ = _inspect_surface(shell, f'{bsp_label}, structure')
        shell, flipped, volume = _stitch_open_instances(shell, boundary, open_instances, bsp_label)
        allowed_sources.update(index for index, _ in shell)
        flipped_instances.update(flipped)
    elif placements:
        joined = _join_structure_seams(shell)
        if joined != shell:
            repair = True
            utils.print_step(f'{bsp_label}: joined split structure seams and removed '
                             f'{len(shell) - len(joined)} collapsed triangles for export')
        shell = joined
        for index, triangle in shell:
            faces[index] = index, triangle
        volume = _check_shell(shell, f'{bsp_label}, structure')
    if placements and volume > 0:
        raise ExportCancelled(f'{bsp_label}: Structure faces must point into the playable volume')

    baked = _subtract_instances(shell, solids, allowed_sources, context, faces, repair, -volume, triangles) if solids else shell
    detached = [(i, tri) for i, tri in faces if i not in allowed_sources and not (proxy_faces and i in proxy_faces)
                and '*' in flags[triangles[i].material]]
    moved = _align_detached_edges(baked, detached)
    aligned_sheets = [(i, tuple(moved.get(p, p) for p in tri)) for i, tri in detached]
    aligned_sheets = _inset_collision_sheets(baked, aligned_sheets)
    render = []
    if repair and render_faces:
        render = _clip_proxy_faces(faces, dict.fromkeys(render_faces, False), baked, bsp_label,
                                   render_flags=render_faces)
        allowed_sources.update(render_faces)
    if proxy_faces:
        clipped = _clip_proxy_faces(faces, proxy_faces, baked, bsp_label)
        baked = [*baked, *clipped]
        allowed_sources.update(proxy_faces)
    baked.extend(render)

    for index, aligned in aligned_sheets:
        tri = faces[index][1]
        if any((Vector(a) - Vector(b)).length < _SEAM_TOLERANCE
               for a, b in zip(aligned, (*aligned[1:], aligned[0]))):
            collapsed.add(index)
        elif aligned != tri:
            faces[index] = index, aligned
            baked.append(faces[index])
            allowed_sources.add(index)

    # Use one serialized position for every seam point, including when the
    # solver's float32 corner matches a higher-precision authored JMS corner.
    positions = {}
    for index in sorted(allowed_sources):
        for vertex in triangles[index].vertices:
            positions.setdefault(points[vertex], vertices[vertex].position)

    replacement_faces = defaultdict(list)
    corner_indices = {}
    for index, triangle_points in baked:
        source = triangles[index]
        source_vertices = [vertices[vertex] for vertex in source.vertices]
        source_points = faces[index][1]
        normal_sign = -1 if index in flipped_instances else 1
        indices = []
        for point in triangle_points:
            key = index, point
            if key not in corner_indices:
                position = positions.get(point, point)
                if normal_sign == 1 and point in source_points:
                    vertex_index = source.vertices[source_points.index(point)]
                    if vertices[vertex_index].position != position:
                        vertices.append(replace(vertices[vertex_index], position=position))
                        vertex_index = len(vertices) - 1
                else:
                    vertex_index = len(vertices)
                    vertex = _corner(point, source_vertices, source_points, normal_sign)
                    vertices.append(replace(vertex, position=position))
                corner_indices[key] = vertex_index
            indices.append(corner_indices[key])
        replacement_faces[index].append(replace(source, vertices=tuple(indices)))

    remap = {}
    output = []
    for index, triangle in enumerate(triangles):
        if index in collapsed:
            continue
        for result in replacement_faces.get(index, () if index in allowed_sources else (triangle,)):
            indices = tuple(remap.setdefault(vertex, len(remap)) for vertex in result.vertices)
            output.append(replace(result, vertices=indices))
    asset.vertices = [vertices[index] for index in remap]
    asset.triangles = output
