"""Bake Halo 1 instances into the sealing surfaces of a structure JMS."""

from collections import Counter, defaultdict
from dataclasses import replace
from itertools import product
from math import atan2, dist, frexp, ldexp, tau
from struct import pack, unpack

import bmesh
import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.kdtree import KDTree
from mathutils.geometry import closest_point_on_tri, delaunay_2d_cdt, normal as polygon_normal, tessellate_polygon

from .. import utils
from ..exceptions import ExportCancelled
from ..foundry_output import _raise_if_cancel_requested


# Enable detailed H1 geometry repair messages during export.
VERBOSE_EXPORT_FIXUP = False
# Change only internal diagonals when Tool is likely to combine more collision faces.
OPTIMIZE_INSTANCE_CUT_SURFACES = True


def log_export_fixup(message):
    if VERBOSE_EXPORT_FIXUP:
        utils.print_step(message)


_SOURCE_FACE = 'foundry_halo1_source_face'
_WELD_DISTANCE = 0.1  # Halo 1 Tool uses JMS units.
_SEAM_TOLERANCE = 0.001  # Only absorb coordinate roundoff at an authored seam.
_DISSOLVE_TOLERANCE = 5e-5  # JMS position roundoff at generated seam points.
# Tool rechecks triangle shape after converting JMS positions to tag units.
_MIN_STITCH_ALTITUDE = 1.1 * _WELD_DISTANCE
_LONG_CUT_EDGE = 800.0  # JMS, eight world units.
_MIN_CUT_ASPECT = 16.0  # Long edge length relative to the triangle's minimum height.
_MIN_FAN_EDGES = 6
_HELPER_MATERIALS = {'+portal', '+exactportal', '+unused', '+weatherpoly', '+sound'}


def _material_flags(name):
    return name[len(name.rstrip('%#!@*$^-&.')):]


def _seals_bsp(name):
    base = name.casefold().rstrip('%#!@*$^-&.')
    flags = name[len(base):]
    return base not in _HELPER_MATERIALS and not set(flags).intersection('%#!*$-.')


def _can_seal_when_breakable(name):
    flags = _material_flags(name)
    return '-' in flags and _seals_bsp(name[:-len(flags)] + flags.replace('-', ''))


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


def _breakable_boundary_faces(faces, candidates):
    # Tool can seal on a one-sided breakable face. Include such a patch in
    # the Boolean only when its entire perimeter closes existing edges.
    # An interior breakable sheet keeps its original role and material flags.
    if not faces or not candidates:
        return []
    open_edges = _unpaired_edges(faces)
    if not open_edges:
        return []
    by_edge = defaultdict(list)
    for index, (_, tri) in enumerate(candidates):
        for a, b in zip(tri, (*tri[1:], tri[0])):
            by_edge[a, b].append(index)
    seeds = sorted({i for a, b in open_edges for i in by_edge[b, a]})
    visited = set()
    additional = []
    for seed in seeds:
        if seed in visited:
            continue
        component = set()
        pending = [seed]
        ambiguous = False
        while pending:
            index = pending.pop()
            if index in component:
                continue
            component.add(index)
            _, tri = candidates[index]
            for a, b in zip(tri, (*tri[1:], tri[0])):
                opposite = by_edge[b, a]
                if len(by_edge[a, b]) != 1 or len(opposite) > 1:
                    ambiguous = True
                elif opposite:
                    pending.extend(opposite)
        visited.update(component)
        patch = [candidates[i] for i in sorted(component)]
        boundary = {(b, a) for a, b in _unpaired_edges(patch)}
        if not ambiguous and boundary and boundary <= open_edges:
            additional.extend(patch)
            open_edges.difference_update(boundary)
    return additional


def _join_structure_seams(shell, *, edge_tolerance=4 * _WELD_DISTANCE):
    # Imported BSP pieces can disagree slightly at shared corners. Work only
    # on exposed edges and let the closed-shell check validate the result.
    shell = [(i, tri) for i, tri in shell if len(set(tri)) == 3]
    counts = Counter(p for _, tri in shell for p in tri)
    match_edges = False
    while True:
        tolerance = edge_tolerance if match_edges else _WELD_DISTANCE / 2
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


def _pair_offset_seams(surface, label, tolerance):
    # Two separately transformed rims may have no shared seed vertex.
    # Match whole opposing edges, never just nearby points. Require a
    # unique partner at both ends and validate the complete result.
    edges = sorted(_unpaired_edges(surface))
    if not edges:
        return surface
    tree = KDTree(len(edges))
    for i, (a, _) in enumerate(edges):
        tree.insert(a, i)
    tree.balance()
    partners = {}
    for a, b in edges:
        for _, index, gap in tree.find_range(b, tolerance):
            c, d = edges[index]
            limit = min(tolerance, 0.04 * min(dist(a, b), dist(c, d)))
            if gap > limit or dist(a, d) > limit:
                continue
            for p, q in ((a, d), (b, c)):
                if partners.setdefault(p, q) != q:
                    return surface
    return _join_paired_points(surface, label, partners)


def _join_paired_points(surface, label, partners, *, retire=()):
    if not partners:
        return surface
    # Keep source IDs and corner order so the JMS writer copies the UVs
    # from each side independently, including at material boundaries.
    moved = {p: _tool_point((Vector(p) + Vector(q)) * 0.5) for p, q in partners.items() if p != q}
    if not moved:
        return surface
    joined = []
    for i, tri in surface:
        updated = tuple(moved.get(p, p) for p in tri)
        if len(set(updated)) < 3:
            if i not in retire:
                return surface
            continue
        if updated != tri:
            before = polygon_normal(*map(Vector, tri))
            after = polygon_normal(*map(Vector, updated))
            if before.dot(after) <= 0:
                return surface
        joined.append((i, updated))
    try:
        _check_shell(joined, label)
    except ExportCancelled:
        return surface
    distance = max(dist(p, q) for p, q in moved.items())
    log_export_fixup(f'{label}: paired {len(moved) // 2} seam corners, maximum movement {distance:.6g} JMS')
    return joined


def _close_sliver_pairs(surface, label):
    # Two needle triangles sharing their short edge can turn into a fold
    # when Tool projects them onto a plane. Only combine their tips when
    # both are within weld distance of the midpoint.
    candidates = defaultdict(list)
    for index, tri in surface:
        if _triangle_shape(*map(Vector, tri))[1] >= 5 * _SEAM_TOLERANCE:
            continue
        a, b = min(zip(tri, (*tri[1:], tri[0])), key=lambda edge: dist(*edge))
        if dist(a, b) <= 2 * _WELD_DISTANCE:
            tip = next(p for p in tri if p != a and p != b)
            direction = Vector(tip) - (Vector(a) + Vector(b)) * 0.5
            candidates[tuple(sorted((a, b)))].append((index, direction.normalized()))
    partners = {}
    retire = set()
    for (a, b), tips in candidates.items():
        if (len(tips) == 2 and tips[0][1].dot(tips[1][1]) < -0.99999
                and a not in partners and b not in partners):
            partners[a], partners[b] = b, a
            retire.update(index for index, _ in tips)
    if not retire or _unpaired_edges(surface) or _branching_surface_edges(surface):
        return surface
    return _join_paired_points(surface, label, partners, retire=retire)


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
        aligned = tuple(moved.get(point, point) for point in original) if moved else original
        if len(set(aligned)) != len(original):
            raise ExportCancelled(f'{label}: aligning the boundary collapsed a face at {_location(aligned[0])}')
        rim = []
        for side, (start, end) in enumerate(zip(original, (*original[1:], original[0]))):
            rim.append(aligned[side])
            cut = splits.get((start, end))
            if cut is None:
                cut = reversed(splits.get((end, start), ()))
            rim.extend(cut)
        if len(rim) == len(original):
            if aligned != original:
                normal = polygon_normal(list(map(Vector, original)))
                if polygon_normal(list(map(Vector, aligned))).dot(normal) <= 0:
                    raise ExportCancelled(f'{label}: aligning the boundary collapsed a face at {_location(rim[0])}')
            yield source, aligned
            continue
        normal = polygon_normal(list(map(Vector, original)))
        pieces = _triangulate_seam(rim, normal)
        if pieces is None:
            raise ExportCancelled(f'{label}: could not triangulate the shared boundary at {_location(rim[0])}')
        yield from ((source, piece) for piece in pieces)


def _triangulate_seam(rim, normal):
    # Constrain the complete rim, including collinear points. Use the solver's
    # indices only, so it cannot round, merge or introduce geometry vertices.
    drop = max(range(3), key=lambda axis: abs(normal[axis]))
    axes = [(drop + i) % 3 for i in (1, 2)]
    points = [Vector(tuple(point[axis] - rim[0][axis] for axis in axes)) for point in rim]
    boundary = list(range(len(rim)))
    if normal[drop] < 0:
        boundary.reverse()
    _, _, cells, originals, _, _ = delaunay_2d_cdt(points, [], [boundary], 1, 1e-7)
    if len(originals) != len(rim) or any(len(indices) != 1 for indices in originals):
        return None
    if len(cells) != len(rim) - 2 or any(len(cell) != 3 for cell in cells):
        return None
    edges = Counter(zip(rim, (*rim[1:], rim[0])))
    pieces = []
    for cell in cells:
        tri = tuple(rim[originals[i][0]] for i in cell)
        if normal[drop] < 0:
            tri = tri[::-1]
        direction, _ = _triangle_shape(*map(Vector, tri))
        if direction.dot(normal) <= 0:
            return None
        for a, b in zip(tri, (*tri[1:], tri[0])):
            if edges[a, b]:
                edges[a, b] -= 1
            else:
                edges[b, a] += 1
        pieces.append(tri)
    return pieces if not any(edges.values()) else None


def _edge_projection(point, start, direction, length):
    offset = tuple(p - a for p, a in zip(point, start))
    along = sum(x * d for x, d in zip(offset, direction)) / length
    perpendicular = dist(offset, tuple(d * along / length for d in direction))
    return along, perpendicular


def _shared_seam_splits(boundary):
    # Match overlapping, opposed segments even when both sides subdivide
    # the same line differently. Only exposed edges can propose a split.
    endpoints = defaultdict(set)
    for edge in boundary:
        for point in edge:
            endpoints[point].add(edge)
    points = sorted(endpoints)
    tree = KDTree(len(points))
    for i, point in enumerate(points):
        tree.insert(point, i)
    tree.balance()
    radius = _WELD_DISTANCE / 4
    splits = defaultdict(set)
    aliases = defaultdict(set)
    lengths = {edge: dist(*edge) for edge in boundary if edge[0] != edge[1]}
    for edge in sorted(lengths, key=lambda edge: (-lengths[edge], edge)):
        a, b = edge
        length = lengths[edge]
        direction = tuple(y - x for x, y in zip(a, b))
        midpoint = tuple((x + y) / 2 for x, y in zip(a, b))
        nearby = tree.find_range(midpoint, length / 2 + radius)
        candidates = {other for _, i, _ in nearby for other in endpoints[points[i]]
                      if other in lengths and (lengths[other], other) < (length, edge)}
        for other in candidates:
            c, d = other
            # Match at JMS float precision. The geometric tests run in double
            # precision so that projecting a long edge adds no extra roundoff.
            _, exponent = frexp(max(abs(x) for point in (*edge, *other) for x in point))
            tolerance = min(radius, max(_SEAM_TOLERANCE, ldexp(1.0, exponent - 23)))
            front, front_error = _edge_projection(c, a, direction, length)
            back, back_error = _edge_projection(d, a, direction, length)
            if min(front, length) - max(back, 0) <= tolerance or max(front_error, back_error) > tolerance:
                continue
            other_direction = tuple(y - x for x, y in zip(c, d))
            start, start_error = _edge_projection(a, c, other_direction, lengths[other])
            end, end_error = _edge_projection(b, c, other_direction, lengths[other])
            for base, base_length, points_on_edge in (
                    (edge, length, ((c, front, front_error), (d, back, back_error))),
                    (other, lengths[other], ((a, start, start_error), (b, end, end_error)))):
                for point, along, error in points_on_edge:
                    if error > tolerance or along < -tolerance or along > base_length + tolerance:
                        continue
                    if tolerance < along < base_length - tolerance:
                        splits[base].add(point)
                        continue
                    corner = base[int(along > base_length / 2)]
                    if point != corner and dist(point, corner) <= tolerance:
                        aliases[point].add(corner)
                        aliases[corner].add(point)

    moved = {}
    while aliases:
        pending = {min(aliases)}
        group = set()
        while pending:
            point = pending.pop()
            group.add(point)
            pending.update(aliases.pop(point) - group)
        # Accept only a cluster supported at the same location, never a chain
        # of individually close vertices across a thin feature.
        anchor = min(group)
        if len(group) == 2 or all(dist(anchor, point) <= _SEAM_TOLERANCE for point in group):
            moved.update((point, anchor) for point in group if point != anchor)
    ordered = {}
    for edge, additions in splits.items():
        a, b = (moved.get(point, point) for point in edge)
        unique = {moved.get(point, point) for point in additions} - {a, b}
        if unique and a != b:
            direction = tuple(y - x for x, y in zip(a, b))
            ordered[edge] = sorted(unique, key=lambda p: sum((x - y) * d for x, y, d in zip(p, a, direction)))
    return ordered, moved


def _split_boundary_junctions(faces, label, protected=()):
    boundary = _unpaired_edges(faces)
    if len(boundary) < 2:
        return faces
    splits, moved = _shared_seam_splits(boundary)
    if not splits and not moved:
        return faces
    if any(point in protected for point in moved):
        return faces
    try:
        stitched = list(_split_faces(faces, splits, label, moved))
    except ExportCancelled:
        return faces
    remaining = _unpaired_edges(stitched)
    if (sum(dist(*edge) for edge in remaining) >= sum(dist(*edge) for edge in boundary)
            or len(_branching_surface_edges(stitched)) > len(_branching_surface_edges(faces))):
        return faces
    return stitched


def _close_instance_seams(placement, label):
    split = _split_boundary_junctions(placement, label)
    if not _unpaired_edges(split):
        return placement, split

    # An instance can have an open slit between opposed authored edges that
    # Tool would weld together. Keep genuinely open rims for BSP stitching.
    joined = _join_structure_seams(placement, edge_tolerance=_WELD_DISTANCE)
    joined = _pair_offset_seams(joined, label, 2 * _WELD_DISTANCE)
    if joined == placement:
        return placement, split
    original = dict(placement)
    if any(dist(p, q) > _WELD_DISTANCE for i, tri in joined for p, q in zip(original[i], tri)):
        return placement, split
    closed = _split_boundary_junctions(joined, label)
    try:
        _check_shell(closed, label)
    except ExportCancelled:
        return placement, split
    return joined, closed


def _stitch_open_instances(shell, boundary, open_instances, bsp_label):
    label = f'{bsp_label}, stitched shell'
    patch_sources = [face for _, faces, _ in open_instances for face in faces]
    stitched = _split_boundary_junctions([*shell, *patch_sources], label)
    try:
        volume = _check_shell(stitched, label)
        _check_tool_weld(stitched, shell, patch_sources, label)
    except ExportCancelled:
        pass
    else:
        # A patch may span several contours, or two patches can share a
        # seam where their rims meet the structure at the same vertex.
        owners = {i: patch for patch, (_, faces, _) in enumerate(open_instances, 1) for i, _ in faces}
        links = defaultdict(set)
        by_edge = {}
        for source, triangle in stitched:
            owner = owners.get(source, 0)
            for a, b in zip(triangle, (*triangle[1:], triangle[0])):
                other = by_edge.setdefault((min(a, b), max(a, b)), owner)
                if other != owner:
                    links[other].add(owner)
                    links[owner].add(other)
        attached = set()
        pending = {0}
        while pending:
            owner = pending.pop()
            attached.add(owner)
            pending.update(links[owner] - attached)
        if len(attached) == len(open_instances) + 1 and volume < 0:
            return stitched, set(), volume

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
            if c == d or bm.edges.get((c, d)) is not None:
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


def _absorb_slivers(bm, source, *, same_source=False):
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
            if same_source and face[source] != neighbor[source]:
                continue
            a, b, c = loop.vert, loop.link_loop_next.vert, loop.link_loop_prev.vert
            d = next(v for v in neighbor.verts if v not in (a, b))
            if c == d or bm.edges.get((c, d)) is not None:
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


def _weld_short_edges(bm, protected=None, *, existing=()):
    # Only collapse connected corners, never bridge nearby disconnected surfaces.
    targets = {}
    keep = set()
    for edge in bm.edges:
        a, b = edge.verts
        if max(map(abs, a.co - b.co)) >= _WELD_DISTANCE:
            continue
        # A short edge can bridge two sides of a previously accepted cut.
        # Collapsing it would stack unrelated faces on the same edge.
        # Fresh Boolean fragments can require several simultaneous welds
        # to restore manifold topology. Validate those as a complete shell.
        if protected is not None or (tuple(a.co) in existing and tuple(b.co) in existing):
            removed = set(edge.link_faces)
            if not edge.is_contiguous:
                continue
            shared = {e.other_vert(a) for e in a.link_edges} & {e.other_vert(b) for e in b.link_edges}
            if shared != {v for f in removed for v in f.verts if v not in (a, b)}:
                continue
        if protected is not None:
            fixed_a, fixed_b = tuple(a.co) in protected, tuple(b.co) in protected
            if fixed_a and fixed_b:
                continue
            if fixed_b:
                a, b = b, a
            if not _can_move_vertex(b, a.co, set(b.link_faces) - removed):
                continue
        if a in targets or b in targets:
            continue
        if b in keep:
            if protected is not None:
                continue
            a, b = b, a
        if b not in keep:
            targets[b] = a
            keep.add(a)
    if targets:
        bmesh.ops.weld_verts(bm, targetmap=targets)


def _triangulate_cut_polygons(bm, label):
    # A Boolean can return a folded polygon that looks watertight even after
    # triangulation. Test the new faces against their own polygon before any
    # seam repair changes them, so the caller can retry the cut.
    normals = {face: face.normal.copy() for face in bm.faces if len(face.verts) > 3}
    parts = bmesh.ops.triangulate(bm, faces=list(normals), quad_method='BEAUTY', ngon_method='BEAUTY')
    for face, polygon in parts['face_map'].items():
        if face.normal.dot(normals[polygon]) < -0.99999:
            raise ExportCancelled(f'{label}: cut folds over itself at {_location(face.verts[0].co)}')


def _mesh_faces(mesh, label, allowed_sources, shell, solid, *, repair=False, triangles=None, protect_input=False):
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        source = bm.faces.layers.int.get(_SOURCE_FACE)
        if source is None:
            raise ExportCancelled(f'{label}: Boolean lost its source face data')
        cutter_points = {point for _, triangle in solid for point in triangle}
        protected = cutter_points | {point for _, triangle in shell for point in triangle}
        if any(edge.is_boundary for edge in bm.edges):
            # Conform the cut polygons before triangulating their interiors.
            # The source face ID carries the original JMS corner attributes.
            polygons = [(face[source] - 1, tuple(_tool_point(v.co) for v in face.verts)) for face in bm.faces]
            conformed = _split_boundary_junctions(polygons, label, protected)
            if conformed is not polygons:
                mesh.clear_geometry()
                _mesh_from_faces(mesh, conformed, reverse=False)
                bm.clear()
                bm.from_mesh(mesh)
                source = bm.faces.layers.int.get(_SOURCE_FACE)
        # Cut polygons can have several nearly collinear boundary vertices.
        # Beauty triangulation can avoid slivers without moving the boundary.
        _triangulate_cut_polygons(bm, label)
        if repair:
            if protect_input:
                # Boolean split points can round to distinct coordinates
                # on opposite sides of the same seam. Only snap generated
                # points and validate the resulting shell before accepting.
                fixed = [v for v in bm.verts if tuple(v.co) in protected]
                targets = bmesh.ops.find_doubles(bm, verts=list(bm.verts), keep_verts=fixed,
                                                  dist=_SEAM_TOLERANCE)['targetmap']
                if targets:
                    bmesh.ops.weld_verts(bm, targetmap=targets)
            _weld_short_edges(bm, protected if protect_input else None, existing=protected)
            _simplify_cut_seams(bm, source, {i + 1 for i, _ in solid}, protected, triangles)
            _absorb_slivers(bm, source, same_source=protect_input)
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
    # JMS 8200 writes only UV0, but the editable result needs every map.
    def interpolate(values):
        return tuple(sum(weight * coord for weight, coord in zip(weights, axis)) for axis in zip(*values))

    uvs = tuple(interpolate(layer) for layer in zip(*(v.uvs for v in source_vertices)))
    colors = [v.color for v in source_vertices]
    color = interpolate(colors) if all(colors) else None
    return replace(source_vertices[0], position=position, normal=tuple(normal), uvs=uvs, color=color)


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


def _cut_attempts(repair, imported_collision):
    # Each solver can fail on different coplanar intersections. Try both
    # at the authored placement before considering the seam repair offsets.
    primary, alternate = ('MANIFOLD', 'EXACT') if repair else ('EXACT', 'MANIFOLD')
    zero = (0, 0, 0)
    yield primary, zero, repair, False
    yield alternate, zero, repair, False
    if imported_collision:
        if not repair:
            yield 'MANIFOLD', zero, True, False
        # A tag's collision topology can be closed by index and still have
        # coincident component boundaries in space.
        yield 'EXACT', zero, True, True
    if repair and not imported_collision:
        for size in (0.05, 0.2):
            for signs in product((-1, 1), repeat=3):
                yield 'MANIFOLD', tuple(size * sign for sign in signs), True, False


def _separate_interior_solid(shell, solid):
    # A completely interior, disconnected solid needs no intersections.
    # Reuse its triangles as the new inner boundary. The bounds check also
    # rules out a cutter that encloses an existing component of the shell.
    points = {p for _, tri in solid for p in tri}
    margin = 2 * _WELD_DISTANCE
    bounds = [(min(axis) - margin, max(axis) + margin) for axis in zip(*points)]
    room = [tri for _, tri in shell]
    if any(all(lo <= v <= hi for v, (lo, hi) in zip(p, bounds)) for tri in room for p in tri):
        return False
    tree = _surface_tree(room, epsilon=0)
    if tree.overlap(_surface_tree([tri for _, tri in solid], epsilon=margin)):
        return False
    ray = Vector((0.83, 0.37, 0.41)).normalized()
    for point in points:
        if tree.find_nearest(point, margin)[0] is not None:
            return False
        _, normal, _, _ = tree.ray_cast(point, ray)
        if normal is None or normal.dot(ray) >= 0:
            return False
    return True


def _contact_solid(solid, reverse, tree):
    # Close sub-weld air gaps between opposing planes before the Boolean.
    # Otherwise Tool may clip the two nearly coincident surfaces away.
    offsets = defaultdict(list)
    planes = defaultdict(list)
    # Only align flat-ended extrusions. On a stepped profile, snapping one
    # ledge independently can fold its adjoining bevel into the support.
    axes = {k for k in range(3) if len({p[k] for _, tri in solid for p in tri}) <= 2}
    for _, tri in solid:
        a, b, c = map(Vector, tri)
        normal = (b - a).cross(c - a).normalized()
        if reverse:
            normal.negate()
        contacts = [(q, other) for p in ((a + b + c) / 3, a, b, c)
                    for q, other, _, _ in tree.find_nearest_range(p, 0.025)
                    if normal.dot(other) < -0.99999]
        if not contacts:
            continue
        # An axis-aligned contact can share the supporting coordinate
        # exactly. Pushing it through the floor instead creates a narrow
        # lip that Tool can flatten, leaving an open edge along the cut.
        axis = max(range(3), key=lambda k: abs(normal[k]))
        if axis in axes and abs(normal[axis]) >= 0.9999999:
            for q, other in contacts:
                if (normal.dot(other) <= -0.999999
                        and all(abs(q[axis] - p[axis]) <= 0.025 for p in tri)):
                    for point in tri:
                        planes[point, axis].append(q[axis])
        for point in tri:
            if not any(normal.dot(other) > 0.99999 for other in offsets[point]):
                offsets[point].append(normal)
    moved = {p: Vector(p) + sum(normals, Vector()) * 0.15 for p, normals in offsets.items()}
    for (point, axis), values in planes.items():
        if max(values) - min(values) < 5 * _SEAM_TOLERANCE:
            moved[point][axis] = sorted(values)[len(values) // 2]
    moved = {p: _tool_point(q) for p, q in moved.items()}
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
        log_export_fixup(f'{label}: retriangulated {len(removed)} faces in folded planar patches')
    return [(i, tri) for i, tri in solid if i not in removed] + replacements


def _subtract_instances(shell, solids, allowed_sources, context, faces, repair, volume, triangles, imported_collision):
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
        sources = shell
        for index, (label, solid, reverse, cutter_volume) in enumerate(solids):
            _raise_if_cancel_requested()
            indices = {source for source, _ in solid}
            allowed_sources.update(indices)
            if index in nested:
                continue
            if imported_collision and not repair and cutter_volume < volume and _separate_interior_solid(sources, solid):
                sources = [*sources, *((i, tri[::-1] if reverse else tri) for i, tri in solid)]
                volume -= cutter_volume
                if room_mesh == original_mesh:
                    room_mesh = bpy.data.meshes.new('Halo 1 BSP stitch')
                    meshes.add(room_mesh)
                    room.data = room_mesh
                else:
                    room_mesh.clear_geometry()
                _mesh_from_faces(room_mesh, sources, reverse=True)
                continue
            originals = solid
            if repair and not imported_collision:
                originals = _contact_solid(solid, reverse, _surface_tree([tri for _, tri in sources]))
                _check_shell(originals, label)
                solid = _unfold_faces(originals, triangles, label)
                cutter_volume = abs(_check_shell(solid, label))
            prop_mesh.clear_geometry()
            _mesh_from_faces(prop_mesh, solid, reverse)
            failure = None
            for solver, offset, repair_cut, use_self in _cut_attempts(repair, imported_collision):
                _raise_if_cancel_requested()
                boolean.solver = solver
                boolean.use_self = use_self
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
                                        repair=repair_cut, triangles=triangles, protect_input=imported_collision)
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
                    log_export_fixup(f'{label}: adjusted cut by {offset} JMS to avoid a degenerate seam')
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
            # Adjacent fragments traverse their shared edge in opposite
            # directions. Use the same arithmetic so the new corners match.
            if start < end:
                intersection = polygon[i - 1].lerp(point, start / (start - end))
            else:
                intersection = point.lerp(polygon[i - 1], end / (end - start))
            front.append(intersection)
            back.append(intersection)
        if end >= -_SEAM_TOLERANCE:
            front.append(point)
        if end <= _SEAM_TOLERANCE:
            back.append(point)
    return front, back


def _triangulate_rim(rim, normal):
    # Blender can omit collinear corners when filling a polygon. Require
    # every directed boundary edge so adjacent patches remain stitched.
    boundary = Counter(zip(rim, (*rim[1:], rim[0])))
    result = []
    for cell in tessellate_polygon([[Vector(p) for p in rim]]):
        tri = tuple(rim[k] for k in cell)
        direction, height = _triangle_shape(*map(Vector, tri))
        if direction.dot(normal) <= 0 or height < _MIN_STITCH_ALTITUDE:
            return None
        for a, b in zip(tri, (*tri[1:], tri[0])):
            if boundary[a, b]:
                boundary[a, b] -= 1
            else:
                boundary[b, a] += 1
        result.append(tri)
    if not any(boundary.values()) and len(result) == len(rim) - 2:
        return result
    return None


def _merge_clip_fragments(polygons, source):
    # Plane clipping partitions a source triangle even where both sides are
    # visible. Cancel those internal edges before triangulating. Leave holes,
    # branching outlines and ambiguous joins to the original convex pieces.
    edges = set()
    for polygon in polygons:
        rim = [_tool_point(p) for p in polygon]
        for a, b in zip(rim, (*rim[1:], rim[0])):
            if a == b:
                continue
            if (b, a) in edges:
                edges.remove((b, a))
            elif (a, b) in edges:
                return None
            else:
                edges.add((a, b))
    following = dict(edges)
    if len(following) != len(edges) or not following:
        return None
    rim = [min(following)]
    while rim[-1] in following:
        rim.append(following.pop(rim[-1]))
    if following or rim.pop() != rim[0] or len(rim) < 3:
        return None
    # Interior clipping planes often leave extra corners on a straight cut.
    # Keep source edges intact until both neighboring triangles can be checked.
    source_edges = list(zip(source, (*source[1:], source[0])))
    for point in rim.copy():
        if len(rim) <= 3:
            break
        if any(Vector(point) == a or _project_onto_edge(point, a, b) is not None for a, b in source_edges):
            continue
        i = rim.index(point)
        if _project_onto_edge(point, rim[i - 1], rim[(i + 1) % len(rim)]) is not None:
            rim.pop(i)
    return _triangulate_rim(rim, _triangle_shape(*source)[0])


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
        pieces = []
        omitted_piece = False
        for polygon in visible:
            a, *rest = tuple(_tool_point(point) for point in polygon)
            for b, c in zip(rest, rest[1:]):
                _, height = _triangle_shape(Vector(a), Vector(b), Vector(c))
                if not height:
                    omitted_piece = True
                    continue
                if render_flags is not None and (height < _WELD_DISTANCE or any(
                        max(map(abs, Vector(p) - Vector(q))) < _WELD_DISTANCE
                        for p, q in ((a, b), (b, c), (c, a)))):
                    omitted_piece = True
                    continue
                pieces.append((a, b, c))
        if len(visible) > 1 and not omitted_piece:
            # A merge must cover the same accepted geometry, including any
            # omissions made by the minimum-size check above.
            merged = _merge_clip_fragments(visible, points)
            if merged and len(merged) < len(pieces):
                pieces = merged
        clipped.extend((index, triangle) for triangle in pieces)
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


def _normalize_authored_surface(surface, faces, collapsed):
    selected = []
    for index, tri in _merge_roundoff_edges(surface):
        a, b, c = map(Vector, tri)
        if not (b - a).cross(c - a).length_squared:
            collapsed.add(index)
            continue
        faces[index] = index, tri
        selected.append(faces[index])
    return selected


def _remove_duplicate_surfaces(faces, triangles, vertices, materials):
    seen = defaultdict(list)
    unique = []
    for index, tri in faces:
        start = tri.index(min(tri))
        winding = tri[start:] + tri[:start]
        source = triangles[index]
        attributes = ()
        if '@' not in _material_flags(materials[source.material].name):
            attributes = tuple(
                (vertices[i].normal, vertices[i].uvs, vertices[i].influences, vertices[i].color)
                for i in source.vertices[start:] + source.vertices[:start])
        key = winding, source.material, source.region
        if attributes not in seen[key]:
            unique.append((index, tri))
            seen[key].append(attributes)
    return unique


def _remove_covered_collision_faces(faces, triangles, materials, *, trim_faces=()):
    # A compiler surface can be imported as collision-only fragments while
    # part of that surface is already covered by mapped render triangles.
    # Only subtract coplanar coverage with identical collision semantics.
    from ..tags.halo2_geometry import _surface_coverage

    def identity(i):
        triangle = triangles[i]
        material = materials[triangle.material]
        flags = _material_flags(material.name)
        base = material.name.removesuffix(flags) if flags else material.name
        return base, flags.replace('@', ''), material.definition, triangle.region

    collision = [(i, tri) for i, tri in faces if '@' in _material_flags(materials[triangles[i].material].name)]
    if not collision:
        return faces
    keys = {identity(i) for i, _ in collision}
    visible = defaultdict(list)
    for i, tri in faces:
        key = identity(i)
        if key in keys and '@' not in _material_flags(materials[triangles[i].material].name):
            visible[key].append(tri)
    replacements = {}
    trees = {key: _surface_tree(candidates) for key, candidates in visible.items()}
    for i, tri in collision:
        key = identity(i)
        tree = trees.get(key)
        if tree is None:
            continue
        possible = visible[key]
        a, b, c = vectors = tuple(map(Vector, tri))
        normal = (b - a).cross(c - a).normalized()
        if not normal.length_squared:
            continue
        center = (a + b + c) / 3
        radius = max((p - center).length for p in vectors) + _SEAM_TOLERANCE
        candidates = []
        anchors = set(tri)
        for _, other_normal, index, _ in tree.find_nearest_range(center, radius):
            if normal.dot(other_normal) < 0.999999:
                continue
            other = possible[index]
            if all(abs(normal.dot(Vector(p) - a)) <= _SEAM_TOLERANCE for p in other):
                candidates.append((index, [tuple(x / 100 for x in p) for p in other]))
                anchors.update(other)
        if not candidates:
            continue
        points = [tuple(x / 100 for x in p) for p in tri]
        plane = (*normal, normal.dot(a) / 100)
        if i not in trim_faces:
            matches, remainder = _surface_coverage(points, plane, candidates)
            if matches and not remainder:
                replacements[i] = ()
            continue

        # Clipping only the hidden triangle preserves the rendered triangles
        # and their independent UVs. Keep every positive-area remainder.
        matches, remainder = _surface_coverage(points, plane, candidates, tolerance=0)
        if not matches:
            continue
        pieces = []
        for polygon in remainder:
            rim = []
            for p in polygon:
                point = _tool_point(tuple(x * 100 for x in p))
                if point not in anchors:
                    near = [v for v in anchors if (Vector(v) - Vector(point)).length <= _SEAM_TOLERANCE]
                    if len(near) == 1:
                        point = near[0]
                if not rim or rim[-1] != point:
                    rim.append(point)
            if len(rim) > 1 and rim[0] == rim[-1]:
                rim.pop()
            patch = _triangulate_rim(rim, normal) if len(rim) >= 3 and len(set(rim)) == len(rim) else None
            if patch is None:
                break
            pieces.extend((i, piece) for piece in patch)
        else:
            replacements[i] = pieces
    return [piece for i, tri in faces for piece in replacements.get(i, ((i, tri),))]


def _branching_surface_edges(faces):
    by_edge = defaultdict(list)
    for index, tri in faces:
        for a, b in zip(tri, (*tri[1:], tri[0])):
            by_edge[min(a, b), max(a, b)].append(index)
    return [uses for uses in by_edge.values() if len(uses) > 2]


def _reconnect_flat_junctions(faces):
    # A zero-width connector is equivalent to subdividing its neighbour's
    # long edge. Do that explicitly so Tool can keep both short boundary edges.
    incident = defaultdict(list)
    for index, (_, tri) in enumerate(faces):
        for a, b in zip(tri, (*tri[1:], tri[0])):
            incident[a, b].append(index)
    removed = set()
    replacements = []
    for index, (_, tri) in enumerate(faces):
        if index in removed:
            continue
        a, b = max(zip(tri, (*tri[1:], tri[0])), key=lambda edge: (Vector(edge[0]) - Vector(edge[1])).length_squared)
        c = next(p for p in tri if p not in (a, b))
        if _project_onto_edge(c, a, b) is None:
            continue
        if any(len(incident[end, start]) != 1 or len(incident[start, end]) != 1
               for start, end in zip(tri, (*tri[1:], tri[0]))):
            continue
        neighbour = incident[b, a][0]
        if neighbour in removed:
            continue
        source, other = faces[neighbour]
        d = next(p for p in other if p not in (a, b))
        if d == c or (c, d) in incident or (d, c) in incident:
            continue
        normal, _ = _triangle_shape(*map(Vector, other))
        pieces = [(source, (b, c, d)), (source, (c, a, d))]
        for _, piece in pieces:
            direction, altitude = _triangle_shape(*map(Vector, piece))
            if direction.dot(normal) <= 0 or altitude < _MIN_STITCH_ALTITUDE:
                break
        else:
            removed.update((index, neighbour))
            replacements.extend(pieces)
    if not removed:
        return faces
    return [face for i, face in enumerate(faces) if i not in removed] + replacements


def _discard_zero_area_faces(faces, triangles, materials):
    result = []
    for index, tri in faces:
        normal, altitude = _triangle_shape(*map(Vector, tri))
        if not normal.length_squared:
            continue
        flags = _material_flags(materials[triangles[index].material].name)
        if '@' in flags:
            # The collision clipping code can emit a connector whose width
            # is below half a float32 step at its position. The closed-shell
            # check still has to account for its entire boundary after removal.
            _, exponent = frexp(max(abs(axis) for point in tri for axis in point))
            if altitude < min(_SEAM_TOLERANCE, ldexp(1.0, exponent - 25)):
                continue
        result.append((index, tri))
    return result


def _repair_imported_surface(surface, label, triangles, vertices, points, source_faces, retired, materials):
    original = {index for index, _ in surface}
    surface = _merge_roundoff_edges(surface)
    surface = [(index, tri) for index, tri in surface if len(set(tri)) == 3]
    if not surface:
        return surface
    surface = _remove_duplicate_surfaces(surface, triangles, vertices, materials)
    surface = _remove_covered_collision_faces(surface, triangles, materials)
    for index, tri in surface:
        source_faces[index] = index, tri
    repaired = _discard_zero_area_faces(_reconnect_flat_junctions(surface), triangles, materials)
    repaired = _split_boundary_junctions(repaired, label)
    branches = _branching_surface_edges(repaired)
    if branches:
        # Try only faces on an oversubscribed edge. Reject a repair that
        # trades the overlaid edge for a new hole in the collision shell.
        affected = {i for uses in branches for i in uses}
        trimmed = _remove_covered_collision_faces(surface, triangles, materials, trim_faces=affected)
        if trimmed != surface:
            trimmed = _discard_zero_area_faces(_reconnect_flat_junctions(trimmed), triangles, materials)
            trimmed = _split_boundary_junctions(trimmed, label)
            if (len(_branching_surface_edges(trimmed)) < len(branches)
                    and len(_unpaired_edges(trimmed)) <= len(_unpaired_edges(repaired))):
                repaired = trimmed
                log_export_fixup(f'{label}: trimmed overlapping collision faces')
    retired.update(original - {index for index, _ in repaired})
    if repaired == surface:
        return repaired

    # Give a split triangle its own source corners before the Boolean. Tool
    # receives the same UV field, including independent values on each seam.
    output = []
    for index, tri in repaired:
        source = triangles[index]
        source_points = source_faces[index][1]
        if tri == source_points:
            output.append((index, tri))
            continue
        original_corners = [vertices[v] for v in source.vertices]
        corner_indices = []
        for point in tri:
            if point in source_points:
                corner_indices.append(source.vertices[source_points.index(point)])
            else:
                corner_indices.append(len(vertices))
                vertices.append(_corner(point, original_corners, source_points, 1))
                points.append(point)
        retired.add(index)
        output.append((len(triangles), tri))
        source_faces.append(output[-1])
        triangles.append(replace(source, vertices=tuple(corner_indices)))
    return output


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
        log_export_fixup(f'Inset {len(moved)} collision sheet corners to avoid coplanar BSP overlap')
    return [(i, tuple(moved.get(p, p) for p in tri)) for i, tri in sheets]


def _inset_exported_collision_sheets(triangles, vertices, materials):
    # The final tessellation can change which corners of a player-clip
    # sheet overlap the sealing faces. Keep the render and sealing vertices
    # intact and give displaced sheet corners their own export vertices.
    sheet_materials = {i for i, mat in enumerate(materials) if '*' in _material_flags(mat.name)}
    if not sheet_materials:
        return
    sealing_materials = {i for i, mat in enumerate(materials) if _seals_bsp(mat.name)}
    points = [_tool_point(v.position) for v in vertices]
    sheets, shell = [], []
    for i, tri in enumerate(triangles):
        if tri.material in sheet_materials:
            sheets.append((i, tuple(points[v] for v in tri.vertices)))
        elif tri.material in sealing_materials:
            shell.append((i, tuple(points[v] for v in tri.vertices)))
    cleared = _inset_collision_sheets(shell, sheets)
    if cleared != sheets:
        # A moved corner can be shared by sheets in different planes. Check
        # for contact with the final shell again after the first adjustment.
        cleared = _inset_collision_sheets(shell, cleared)
    for (i, before), (_, after) in zip(sheets, cleared):
        if before == after:
            continue
        tri = triangles[i]
        corners = []
        for v, p, q in zip(tri.vertices, before, after):
            if p != q:
                vertices.append(replace(vertices[v], position=q))
                v = len(vertices) - 1
            corners.append(v)
        triangles[i] = replace(tri, vertices=tuple(corners))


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


def _matching_corner(a, b):
    uv_a = a.uvs[0] if a.uvs else (0, 0)
    uv_b = b.uvs[0] if b.uvs else (0, 0)
    return ((Vector(a.normal) - Vector(b.normal)).length <= 0.001
            and (Vector(uv_a) - Vector(uv_b)).length <= 1e-5)


def _fan_matches_interpolation(corners, vertices, basis_ids, points, normal, *, normal_tolerance=0.001,
                               all_uvs=False):
    # Evaluate the original affine UV and normal fields in double precision.
    # Normalizing the interpolated normal here would hide changes in its
    # magnitude, which affect the shading after retriangulation.
    origin, b, c = (points[i] for i in basis_ids)
    drop = max(range(3), key=lambda axis: abs(normal[axis]))
    x, y = (axis for axis in range(3) if axis != drop)
    bx, by = b[x] - origin[x], b[y] - origin[y]
    cx, cy = c[x] - origin[x], c[y] - origin[y]
    determinant = bx * cy - by * cx
    if not determinant:
        return False
    basis = [vertices[i] for i in basis_ids]
    uvs = [v.uvs[0] if v.uvs else (0, 0) for v in basis]
    normals = [v.normal for v in basis]
    layers = len(basis[0].uvs)
    if all_uvs and any(len(vertices[i].uvs) != layers for i in corners.values()):
        return False
    for point, index in corners.items():
        offset = tuple(p - o for p, o in zip(point, origin))
        if abs(sum(n * d for n, d in zip(normal, offset))) > _SEAM_TOLERANCE:
            return False
        if index in basis_ids:
            continue
        s = (offset[x] * cy - offset[y] * cx) / determinant
        t = (bx * offset[y] - by * offset[x]) / determinant
        vertex = vertices[index]
        uv = vertex.uvs[0] if vertex.uvs else (0, 0)
        fields = [(uv, uvs, 1e-5), (vertex.normal, normals, normal_tolerance)]
        if all_uvs:
            fields.extend((vertex.uvs[layer], [v.uvs[layer] for v in basis], 1e-5) for layer in range(1, layers))
        for actual, field, tolerance in fields:
            for value, (first, second, third) in zip(actual, zip(*field)):
                if abs(value - (first + s * (second - first) + t * (third - first))) > tolerance:
                    return False
    return True


def _planar_sliver_patch(patch, triangles, vertices, points, altitude, normal_tolerance):
    reference = max(patch, key=lambda i: altitude[i][1])
    normal = altitude[reference][0].normalized()
    basis = triangles[reference].vertices
    corners = {}
    faces = []
    for i in patch:
        if altitude[i][0].dot(normal) <= 0:
            return None
        face = triangles[i]
        tri = tuple(points[v] for v in face.vertices)
        faces.append((i, tri))
        for point, index in zip(tri, face.vertices):
            previous = vertices[corners.setdefault(point, index)]
            vertex = vertices[index]
            if (previous.influences != vertex.influences or previous.color != vertex.color
                    or previous.region != vertex.region or not _matching_corner(previous, vertex)
                    or len(previous.uvs) != len(vertex.uvs)
                    or any(dist(a, b) > 1e-5 for a, b in zip(previous.uvs[1:], vertex.uvs[1:]))):
                return None
    if not _fan_matches_interpolation(corners, vertices, basis, points, normal,
                                      normal_tolerance=normal_tolerance, all_uvs=True):
        return None
    boundary = _unpaired_edges(faces)
    if len(boundary) != len(patch) + 2:
        return None
    try:
        rings = _boundary_loops(sorted(boundary), 'Planar collision patch')
    except ExportCancelled:
        return None
    if len(rings) != 1:
        return None
    return rings[0], corners, normal


def _best_sliver_triangulation(rim, normal):
    # Constrained Delaunay's angle criterion can leave an unnecessarily low
    # altitude on long, narrow patches. Check fans with the same outline too.
    cells = _triangulate_seam(rim, normal)
    if not cells:
        return None
    minimum = 1.5 * _WELD_DISTANCE
    best = None
    alternatives = [cells]
    for k in range(len(rim)):
        ordered = rim[k:] + rim[:k]
        alternatives.append([(ordered[0], a, b) for a, b in zip(ordered[1:-1], ordered[2:])])
    for candidate in alternatives:
        shapes = [_triangle_shape(*map(Vector, tri)) for tri in candidate]
        low = min(height for _, height in shapes)
        if low >= minimum and all(direction.dot(normal) > 0 for direction, _ in shapes):
            best, minimum = candidate, low
    return best


def repair_halo1_planar_slivers(triangles, vertices, materials, *, exclude=()):
    """Change diagonals in thin collision patches without moving a vertex."""
    points = [_tool_point(vertex.position) for vertex in vertices]
    incidence = defaultdict(set)
    altitude = {}

    def edges(face):
        a, b, c = (points[v] for v in face.vertices)
        return ((min(a, b), max(a, b)), (min(b, c), max(b, c)), (min(c, a), max(c, a)))

    for i, face in enumerate(triangles):
        name = materials[face.material].name
        flags = _material_flags(name)
        if i in exclude or (not _seals_bsp(name) and not ('%' in flags and not set(flags).intersection('!*$'))):
            continue
        altitude[i] = _triangle_shape(*(Vector(points[v]) for v in face.vertices))
        for edge in edges(face):
            incidence[edge].add(i)

    def neighbors(i):
        face = triangles[i]
        return {j for edge in edges(face) if len(incidence[edge]) == 2 for j in incidence[edge]
                if j != i and (triangles[j].material, triangles[j].region) == (face.material, face.region)}

    count = 0
    for i in altitude:
        if not 0 < altitude[i][1] < 1.5 * _WELD_DISTANCE:
            continue
        _raise_if_cancel_requested()
        pairs = {tuple(sorted((i, j))) for j in neighbors(i)}
        triples = {tuple(sorted((*pair, k))) for pair in pairs for j in pair for k in neighbors(j) if k not in pair}
        # Two-sided sheets can have smooth vertex normals across otherwise
        # planar triangles. Retain their authored corners and bound the change
        # to the interior interpolation when Tool would drop a thin triangle.
        flags = _material_flags(materials[triangles[i].material].name)
        normal_tolerance = 0.03 if '%' in flags and altitude[i][1] < 0.015 else 0.003
        for patch in sorted(pairs) + sorted(triples):
            planar = _planar_sliver_patch(patch, triangles, vertices, points, altitude, normal_tolerance)
            if planar is None:
                continue
            rim, corners, normal = planar
            cells = _best_sliver_triangulation(rim, normal)
            if cells is None:
                continue
            pieces = [replace(triangles[j], vertices=tuple(corners[p] for p in tri)) for j, tri in zip(patch, cells)]
            replacement_edges = Counter(edge for piece in pieces for edge in edges(piece))
            if any(uses == 2 and incidence[edge].difference(patch) for edge, uses in replacement_edges.items()):
                continue
            for j in patch:
                for edge in edges(triangles[j]):
                    incidence[edge].discard(j)
            for j, piece, tri in zip(patch, pieces, cells):
                triangles[j] = piece
                altitude[j] = _triangle_shape(*map(Vector, tri))
                for edge in edges(piece):
                    incidence[edge].add(j)
            count += 1
            break
    return count


def repair_halo1_touching_edges(triangles, vertices, materials, *, exclude=()):
    """Give one of two edge-touching solid sectors a different subdivision."""
    points = [_tool_point(vertex.position) for vertex in vertices]
    eligible = [i for i, face in enumerate(triangles)
                if i not in exclude and _seals_bsp(materials[face.material].name)]
    distinct = sorted({points[v] for i in eligible for v in triangles[i].vertices})
    if not distinct:
        return 0
    tree = KDTree(len(distinct))
    for i, point in enumerate(distinct):
        tree.insert(point, i)
    tree.balance()
    # Account for Tool's weld when finding contacts. These groups are only
    # used for the search. Authored endpoint positions are left as they are.
    groups = {}
    for point in distinct:
        if point not in groups:
            for _, index, _ in tree.find_range(point, _WELD_DISTANCE):
                groups.setdefault(distinct[index], point)
    incidence = defaultdict(list)
    for i in eligible:
        ids = triangles[i].vertices
        keys = tuple(groups[points[v]] for v in ids)
        if len(set(keys)) != 3:
            continue
        for side, (a, b) in enumerate(zip(keys, (*keys[1:], keys[0]))):
            incidence[min(a, b), max(a, b)].append((i, side, a < b))

    changed = set()
    count = 0
    for (start, end), uses in incidence.items():
        if len(uses) != 4 or any(i in changed for i, _, _ in uses):
            continue
        axis = Vector(end) - Vector(start)
        if axis.length <= 4 * _WELD_DISTANCE:
            continue
        axis.normalize()
        rays = []
        for index, side, forward in uses:
            ids = triangles[index].vertices
            radial = Vector(points[ids[(side + 2) % 3]]) - Vector(start)
            radial -= axis * radial.dot(axis)
            if radial.length <= _WELD_DISTANCE:
                break
            rays.append((index, side, forward, radial.normalized()))
        else:
            basis = rays[0][3]
            cross = axis.cross(basis)
            ordered = sorted((atan2(radial.dot(cross), radial.dot(basis)), index, side, forward)
                             for index, side, forward, radial in rays)
            sectors = list(zip(ordered, ordered[1:] + [ordered[0]]))
            # Rays must alternate between the starting and ending faces of
            # a solid sector. Overlapping coplanar faces need separate repair.
            if any(a[3] == b[3] or (b[0] - a[0]) % tau < 0.001 for a, b in sectors):
                continue
            for first, second in sectors:
                if first[3]:
                    continue
                pair = [(index, triangles[index].vertices[side:] + triangles[index].vertices[:side])
                        for _, index, side, _ in (first, second)]
                (i, (a, b, _)), (j, (d, e, _)) = pair
                if max(dist(points[a], points[e]), dist(points[b], points[d])) > _SEAM_TOLERANCE:
                    continue
                mid = tuple((x + y) * 0.5 for x, y in zip(vertices[a].position, vertices[b].position))
                if tree.find_range(mid, _WELD_DISTANCE):
                    continue
                if any(min(_triangle_shape(*map(Vector, (points[u], mid, points[w])))[1],
                           _triangle_shape(*map(Vector, (mid, points[v], points[w])))[1]) < _MIN_STITCH_ALTITUDE
                       for _, (u, v, w) in pair):
                    continue
                for index, ids in pair:
                    u, v, w = ids
                    face = triangles[index]
                    split = _corner(mid, [vertices[k] for k in ids], [points[k] for k in ids], 1)
                    corner = len(vertices)
                    vertices.append(split)
                    triangles[index] = replace(face, vertices=(u, corner, w))
                    triangles.append(replace(face, vertices=(corner, v, w)))
                changed.update((i, j))
                count += 1
                break
    return count


def _edge_corner(first, second, position, fraction):
    normal = tuple(Vector(first.normal).lerp(Vector(second.normal), fraction).normalized())

    def interpolate(a, b):
        return tuple(x + fraction * (y - x) for x, y in zip(a, b))

    uvs = tuple(interpolate(a, b) for a, b in zip(first.uvs, second.uvs))
    color = interpolate(first.color, second.color) if first.color and second.color else None
    return replace(first, position=position, normal=normal, uvs=uvs, color=color)


def _long_cut_fans(triangles, vertices, materials, points, cut_points):
    """Find long shared edges between flat faces, including both sides of UV seams."""
    uses = defaultdict(list)
    shapes = {}
    for i, face in enumerate(triangles):
        ids = face.vertices
        if not any(points[k] in cut_points for k in ids):
            continue
        for u, v in zip(ids, ids[1:] + ids[:1]):
            a, b = points[u], points[v]
            if (a in cut_points or b in cut_points) and dist(a, b) >= _LONG_CUT_EDGE:
                uses[min(a, b), max(a, b)].append((i, u, v))
        name = materials[face.material].name
        if not name.startswith('+') and _seals_bsp(name) and '@' not in _material_flags(name):
            normal, height = _triangle_shape(*(Vector(points[k]) for k in ids))
            shapes[i] = normal.normalized(), height

    def can_split(u, v):
        a, b = vertices[u], vertices[v]
        return (a.region == b.region and a.influences == b.influences
                and len(a.uvs) == len(b.uvs) and all(len(x) == len(y) for x, y in zip(a.uvs, b.uvs))
                and len(a.color or ()) == len(b.color or ()) and a.normal == b.normal)

    # Count only internal spokes of thin triangles. A broad triangle can share
    # one of these with the fan, so both faces must receive the same samples.
    candidates = {}
    for edge, sides in uses.items():
        if len(sides) != 2:
            continue
        (i, u, v), (j, x, y) = sides
        first, second = triangles[i], triangles[j]
        if (i not in shapes or j not in shapes or i == j
                or first.material != second.material or first.region != second.region
                or shapes[i][0].dot(shapes[j][0]) < .999999
                or min(shapes[i][1], shapes[j][1]) * _MIN_CUT_ASPECT > dist(*edge)
                or vertices[u].position != vertices[y].position or vertices[v].position != vertices[x].position
                or not can_split(u, v) or not can_split(x, y)):
            continue
        start, end = (u, v) if points[u] == edge[0] else (v, u)
        candidates[edge] = i, j, vertices[start].position, vertices[end].position

    degree = Counter(p for edge in candidates for p in edge)
    for (a, b), (i, j, start, end) in candidates.items():
        if max(degree[a], degree[b]) >= _MIN_FAN_EDGES:
            yield (a, b), ((i, shapes[i][0]), (j, shapes[j][0])), start, end


def _subdivide_long_cut_edges(triangles, vertices, materials, cut_points):
    """Give long, thin fans on flat cuts extra lighting samples near both ends."""
    points = [_tool_point(v.position) for v in vertices]
    # A midpoint still spreads a shadowed corner's direction across half
    # the edge. Localize it without uniformly tessellating the whole face.
    fractions = (1 / 16, 15 / 16)
    samples = {}
    sides = {}
    for edge, faces, start, end in _long_cut_fans(triangles, vertices, materials, points, cut_points):
        sides[edge] = faces
        samples[edge] = [tuple(s + t * (e - s) for s, e in zip(start, end)) for t in fractions]
    if not samples:
        return 0

    # Check Tool's weld radius against both existing and proposed points.
    tree = KDTree(len(vertices) + 2 * len(samples))
    for k, p in enumerate(points):
        tree.insert(p, k)
    for pair in samples.values():
        for p in pair:
            tree.insert(_tool_point(p), len(vertices))
    tree.balance()

    def plan(i, normal):
        ids = triangles[i].vertices
        rim = []
        extra = []
        for u, v in zip(ids, ids[1:] + ids[:1]):
            a, b = points[u], points[v]
            rim.append(a)
            pair = splits.get((a, b), ()) if a < b else reversed(splits.get((b, a), ()))
            for p, t in zip(pair, fractions):
                rim.append(_tool_point(p))
                extra.append((u, v, p, t))
        cells = _triangulate_seam(rim, normal)
        if cells and all(_triangle_shape(*map(Vector, c))[1] >= _MIN_STITCH_ALTITUDE for c in cells):
            return cells, extra

    # Commit each shared edge only if both sides still triangulate safely,
    # including any earlier splits on the other edges of the same triangle.
    splits = {}
    plans = {}
    for edge in sorted(samples):
        pair = samples[edge]
        if any(len(tree.find_range(_tool_point(p), _WELD_DISTANCE)) != 1 for p in pair):
            continue
        (i, first), (j, second) = sides[edge]
        splits[edge] = pair
        left, right = plan(i, first), plan(j, second)
        if left and right:
            plans[i], plans[j] = left, right
        else:
            del splits[edge]

    output = []
    for i, face in enumerate(triangles):
        if i not in plans:
            output.append(face)
            continue
        cells, extra = plans[i]
        corners = {points[k]: k for k in face.vertices}
        for u, v, p, t in extra:
            corners[_tool_point(p)] = len(vertices)
            vertices.append(_edge_corner(vertices[u], vertices[v], p, t))
        output.extend(replace(face, vertices=tuple(corners[p] for p in tri)) for tri in cells)
    triangles[:] = output
    return len(splits)


def _subdivide_thin_steps(triangles, vertices, materials):
    # Tool can project a shallow step onto its two adjoining planes and
    # discard the riser. Give both sides the same subdivision when that
    # happens. Keep the actual step, its material and its UVs in the JMS.
    points = [_tool_point(v.position) for v in vertices]
    edges = defaultdict(list)
    normals = {}
    candidates = []
    for i, face in enumerate(triangles):
        if not _seals_bsp(materials[face.material].name):
            continue
        ids = face.vertices
        normal, height = _triangle_shape(*(Vector(points[v]) for v in ids))
        normals[i] = normal.normalized()
        for k in range(3):
            u, v, w = ids[k:] + ids[:k]
            edges[points[u], points[v]].append((i, u, v, w))
        if 0 < height <= 1.5 * _WELD_DISTANCE:
            sides = sorted((ids[k:] + ids[:k] for k in range(3)),
                           key=lambda side: dist(points[side[0]], points[side[1]]), reverse=True)
            candidates.append((i, sides))

    changed = set()
    folds = steps = 0
    for i, ((a, b, c), (d, e, _), (f, g, _)) in candidates:
        opposite = edges[points[b], points[a]]
        adjacent = edges[points[e], points[d]]
        if len(opposite) != 1 or len(adjacent) != 1:
            continue
        j, u, v, w = opposite[0]
        k = adjacent[0][0]
        if changed.intersection((i, j, k)):
            continue
        start, end, tip = (Vector(points[t]) for t in (a, b, c))
        direction = end - start
        fraction = (tip - start).dot(direction) / direction.length_squared
        if min(fraction, 1 - fraction) * direction.length < 2 * _WELD_DISTANCE:
            continue
        delta = tip - start.lerp(end, fraction)
        position = tuple(x + fraction * (y - x) for x, y in zip(vertices[a].position, vertices[b].position))
        if normals[i].dot(normals[j]) < -0.9999:
            # A backwards sliver inside its neighbour double-covers the
            # stair landing. Put the tip on their shared edge and split
            # the covering face there, retaining both surrounding UV fans.
            third = edges[points[g], points[f]]
            if (len(third) != 1 or normals[i].dot(normals[k]) >= -0.9999
                    or normals[i].dot(normals[third[0][0]]) >= -0.9999):
                continue
            nearest = closest_point_on_tri(tip, start, end, Vector(points[w]))
            if (nearest - tip).length > _WELD_DISTANCE:
                continue
            fan = {entry[0] for edge, uses in edges.items() if points[c] in edge for entry in uses} - {i}
            if changed.intersection(fan) or _tool_point(position) in points:
                continue
            valid = True
            for index in fan:
                coords = [Vector(position if points[t] == points[c] else points[t]) for t in triangles[index].vertices]
                direction_after, height = _triangle_shape(*coords)
                if direction_after.dot(normals[index]) <= 0 or height < _MIN_STITCH_ALTITUDE:
                    valid = False
                    break
            if not valid or any(_triangle_shape(Vector(points[t]), Vector(position), Vector(points[w]))[1]
                                < 0.5 * _WELD_DISTANCE for t in (a, b)):
                continue
            for t in {t for index in fan for t in triangles[index].vertices if points[t] == points[c]}:
                vertices[t] = replace(vertices[t], position=position)
            corner = len(vertices)
            vertices.append(_edge_corner(vertices[u], vertices[v], position, 1 - fraction))
            triangles[i] = replace(triangles[j], vertices=(corner, v, w))
            triangles[j] = replace(triangles[j], vertices=(u, corner, w))
            changed.update(fan | {i, j})
            folds += 1
            continue
        if normals[j].dot(normals[k]) < 0.99999 or abs(delta.normalized().dot(normals[j])) < 0.999:
            continue
        for index, x, y, z, t in ((i, a, b, c, fraction), (j, u, v, w, 1 - fraction)):
            face = triangles[index]
            corner = len(vertices)
            vertices.append(_edge_corner(vertices[x], vertices[y], position, t))
            triangles[index] = replace(face, vertices=(x, corner, z))
            triangles.append(replace(face, vertices=(corner, y, z)))
            changed.add(index)
        steps += 1
    if folds:
        log_export_fixup(f'Repaired {folds} folded collision slivers')
    return steps


def _framed_breakable_panels(triangles, materials, points, edges):
    # A detached pane can meet a solid frame along one part of its rim
    # and a different two-sided breakable material along the rest. H1
    # requires separate breakable groups for the two materials. Never
    # promote a patch that might be needed to seal a hole in the room.
    sheets = defaultdict(list)
    for i, face in enumerate(triangles):
        flags = _material_flags(materials[face.material].name)
        if '%' in flags and '-' in flags and '!' not in flags:
            for u, v in zip(face.vertices, (*face.vertices[1:], face.vertices[0])):
                sheets[tuple(sorted((points[u], points[v])))].append(i)
    if not sheets:
        return
    pending = {i for (solid, _, _), uses in edges.items() if not solid for i in uses}
    while pending:
        stack = [pending.pop()]
        component = []
        frame, glass = [], []
        valid = True
        while stack:
            i = stack.pop()
            component.append(i)
            face = triangles[i]
            for u, v in zip(face.vertices, (*face.vertices[1:], face.vertices[0])):
                a, b = sorted((points[u], points[v]))
                key = False, a, b
                uses = edges[key]
                if len(uses) == 2:
                    other = uses[0] if uses[1] == i else uses[1]
                    if triangles[other].material != face.material:
                        valid = False
                    if other in pending:
                        pending.remove(other)
                        stack.append(other)
                elif len(uses) != 1:
                    valid = False
                elif len(edges.get((True, a, b), ())) == 2:
                    frame.append(key)
                elif (True, a, b) not in edges and len(sheets.get((a, b), ())) == 1:
                    glass.append(key)
                else:
                    valid = False
        if valid and frame and glass:
            yield component, frame, glass


def _subdivide_near_contacts(triangles, vertices, materials):
    """Keep distinct edges distinct when Tool rounds both endpoints together."""
    points = [_tool_point(v.position) for v in vertices]
    edges = defaultdict(list)
    for i, face in enumerate(triangles):
        name = materials[face.material].name
        solid = _seals_bsp(name)
        if not solid and not _can_seal_when_breakable(name):
            continue
        for u, v in zip(face.vertices, (*face.vertices[1:], face.vertices[0])):
            a, b = sorted((points[u], points[v]))
            edges[solid, a, b].append(i)

    # Tool can match diagonal offsets larger than the radial weld distance
    # when each individual coordinate is within tolerance. Group for lookup
    # only. Never snap the two surfaces onto each other.
    coords = sorted({p for _, a, b in edges for p in (a, b)})
    tree = KDTree(len(coords))
    for i, p in enumerate(coords):
        tree.insert(p, i)
    tree.balance()
    group = {}
    for p in coords:
        if p in group:
            continue
        for _, i, _ in tree.find_range(p, 3 ** 0.5 * _WELD_DISTANCE):
            q = coords[i]
            if max(abs(x - y) for x, y in zip(p, q)) < _WELD_DISTANCE:
                group.setdefault(q, p)
    contacts = defaultdict(list)
    for key in edges:
        _, a, b = key
        contacts[tuple(sorted((group[a], group[b])))].append(key)

    splits = []
    for keys in contacts.values():
        if len(keys) != 2:
            continue
        # Keep the sealing edge intact where a breakable sheet touches it.
        keep, split = sorted(keys, key=lambda key: not key[0])
        solid, a, b = split
        if not keep[0] or len(edges[keep]) != 2 or len(edges[split]) != (2 if solid else 1):
            continue
        _, c, d = keep
        if group[c] != group[a]:
            c, d = d, c
        if any(abs(x - y) >= _WELD_DISTANCE for p, q in ((a, c), (b, d)) for x, y in zip(p, q)):
            continue
        splits.append(split)

    panels = list(_framed_breakable_panels(triangles, materials, points, edges))
    for _, _, glass in panels:
        splits.extend(glass)
    children = defaultdict(list)
    divided = set()
    for split in splits:
        _, a, b = split
        # A triangle can participate along multiple edges. Find its current
        # child and split both sides together, preserving each side's UV seam.
        sides = []
        for parent in edges[split]:
            for i in (parent, *children[parent]):
                ids = triangles[i].vertices
                for k in range(3):
                    u, v, w = ids[k:] + ids[:k]
                    if {points[u], points[v]} == {a, b}:
                        sides.append((parent, i, u, v, w))
        if len(sides) != len(edges[split]):
            continue
        # A midpoint can make an existing narrow triangle too thin. Try
        # either third along the same edge before leaving it unchanged.
        for fraction in (0.5, 1 / 3, 2 / 3):
            point = Vector(a).lerp(Vector(b), fraction)
            if tree.find_range(point, 1.5 * _WELD_DISTANCE):
                continue
            if all(_triangle_shape(Vector(points[t]), point, Vector(points[w]))[1] >= _MIN_STITCH_ALTITUDE
                   for _, _, u, v, w in sides for t in (u, v)):
                break
        else:
            continue
        position = tuple(x + fraction * (y - x) for x, y in zip(a, b))
        for parent, i, u, v, w in sides:
            face = triangles[i]
            corner = len(vertices)
            first, second = (vertices[u], vertices[v]) if points[u] == a else (vertices[v], vertices[u])
            vertices.append(_edge_corner(first, second, position, fraction))
            points.append(_tool_point(position))
            triangles[i] = replace(face, vertices=(u, corner, w))
            children[parent].append(len(triangles))
            triangles.append(replace(face, vertices=(corner, v, w)))
        divided.add(split)

    two_sided = {}
    for component, frame, glass in panels:
        if not divided.issuperset(frame + glass):
            continue
        source = triangles[component[0]].material
        if source not in two_sided:
            material = materials[source]
            flags = _material_flags(material.name)
            name = material.name.removesuffix(flags) + '%' + flags
            two_sided[source] = len(materials)
            materials.append(replace(material, name=name))
        for parent in component:
            for i in (parent, *children[parent]):
                triangles[i] = replace(triangles[i], material=two_sided[source])
    if two_sided:
        log_export_fixup('Exported framed breakable panes as separate two-sided breakable surfaces')
    return len(divided)


def _seam_interpolation_matches(vertices, rim, corners, normal, samples):
    # Use the entire new seam as the base of a well-conditioned triangle.
    # Check the original (unrounded) corners, including every copy of the
    # midpoint. Each side may have its own UV islands and shading.
    drop = max(range(3), key=lambda k: abs(normal[k]))
    x, y = (k for k in range(3) if k != drop)
    a, b = (vertices[corners[p]] for p in (rim[0], rim[-1]))
    dx, dy = b.position[x] - a.position[x], b.position[y] - a.position[y]

    def area(v):
        return dx * (v.position[y] - a.position[y]) - dy * (v.position[x] - a.position[x])

    c = max((vertices[corners[p]] for p in rim[1:-1]), key=lambda v: abs(area(v)))
    determinant = area(c)
    if not determinant:
        return False
    cx, cy = c.position[x] - a.position[x], c.position[y] - a.position[y]
    length = dist(a.position, b.position)
    direction = tuple(q - p for p, q in zip(a.position, b.position))
    for index in samples.union(corners.values()):
        v = vertices[index]
        if (v.region != a.region or v.influences != a.influences or v.color != a.color
                or len(v.uvs) != len(a.uvs)):
            return False
        if index in samples:
            along, error = _edge_projection(v.position, a.position, direction, length)
            if not 0 < along < length or error > _DISSOLVE_TOLERANCE:
                return False
            s, t = along / length, 0.0
        else:
            s = ((v.position[x] - a.position[x]) * cy - (v.position[y] - a.position[y]) * cx) / determinant
            t = area(v) / determinant
            depth = a.position[drop] + s * direction[drop] + t * (c.position[drop] - a.position[drop])
            if abs(v.position[drop] - depth) > _DISSOLVE_TOLERANCE:
                return False
        # Normals must interpolate without renormalization. Permit only
        # bounded float32 roundoff on positions and tiled UV coordinates.
        for p, q, r, value in zip(a.normal, b.normal, c.normal, v.normal):
            if abs(value - (p + s * (q - p) + t * (r - p))) > 1e-6:
                return False
        for layer in zip(a.uvs, b.uvs, c.uvs, v.uvs):
            if len(set(map(len, layer))) != 1:
                return False
            for p, q, r, value in zip(*layer):
                tolerance = min(5e-5, max(1e-6, max(abs(p), abs(q), abs(r), abs(value)) * 2**-23))
                if abs(value - (p + s * (q - p) + t * (r - p))) > tolerance:
                    return False
    return True


def _flat_fan(center, fan, vertices, points, history):
    # Only an open chain whose missing boundary is a straight seam qualifies.
    following = {}
    corners = {}
    samples = set()
    reference = None
    area = 0.0
    for face in fan:
        ids = face.vertices
        tri = tuple(points[i] for i in ids)
        k = tri.index(center)
        a, b = tri[(k + 1) % 3], tri[(k + 2) % 3]
        if a in following or len(set(tri)) != 3:
            return
        following[a] = b
        samples.add(ids[k])
        for p, i in zip(tri, ids):
            previous = corners.setdefault(p, i)
            if p != center and vertices[previous] != vertices[i]:
                return
        normal, _ = _triangle_shape(*map(Vector, tri))
        if normal.length_squared > area:
            area = normal.length_squared
            reference = face
    if not area or len(following) < 2 or len(set(following.values())) != len(following):
        return
    starts = following.keys() - set(following.values())
    if len(starts) != 1:
        return
    rim = [next(iter(starts))]
    while rim[-1] in following:
        rim.append(following.pop(rim[-1]))
    if following:
        return
    start, end = rim[0], rim[-1]
    length = dist(start, end)
    along, error = _edge_projection(center, start, tuple(b - a for a, b in zip(start, end)), length)
    if not 0 < along < length or error > _DISSOLVE_TOLERANCE:
        return
    # Recheck earlier removals against the new, longer edge. Otherwise UV
    # roundoff can accumulate as successive midpoints disappear.
    samples.update(history.get((start, center), ()))
    samples.update(history.get((center, end), ()))
    coords = [points[i] for i in reference.vertices]
    normal, _ = _triangle_shape(*map(Vector, coords))
    normal.normalize()
    if not _seam_interpolation_matches(vertices, rim, corners, normal, samples):
        return

    cells = _triangulate_rim(rim, normal)
    if cells:
        replacement = [replace(reference, vertices=tuple(corners[p] for p in tri)) for tri in cells]
        return (start, end), replacement, samples


def _dissolve_cut_vertices(triangles, vertices, protected, *, candidates=None, sealing=None):
    # Work on the final JMS corners, after interpolation. All incident faces
    # must agree to remove a point, including the far side of a material seam.
    points = [_tool_point(v.position) for v in vertices]
    incident = defaultdict(set)
    for i, face in enumerate(triangles):
        for v in face.vertices:
            incident[points[v]].add(i)
    history = {}
    removed = 0
    if candidates is None:
        candidates = incident.keys()
    for step, center in enumerate(sorted(candidates - protected)):
        if step % 512 == 0:
            _raise_if_cancel_requested()
        ids = sorted(incident.get(center, ()))
        if len(ids) < 4 or (sealing is not None and any(not sealing[triangles[i].material] for i in ids)):
            continue
        # Two sides of a manifold seam must form a single ring at the midpoint.
        if len({points[v] for i in ids for v in triangles[i].vertices}) != len(ids) + 1:
            continue
        groups = defaultdict(list)
        for i in ids:
            face = triangles[i]
            coords = [points[v] for v in face.vertices]
            normal, _ = _triangle_shape(*map(Vector, coords))
            normal.normalize()
            for plane, fan in groups[face.material, face.region]:
                if normal.dot(plane) > 0.999999:
                    fan.append(face)
                    break
            else:
                groups[face.material, face.region].append((normal, [face]))
        fans = [fan for group in groups.values() for _, fan in group]
        if len(fans) != 2:
            continue
        first = _flat_fan(center, fans[0], vertices, points, history)
        if not first:
            continue
        seam, replacement, samples = first
        second = _flat_fan(center, fans[1], vertices, points, history)
        if not second or second[0] != seam[::-1]:
            continue
        replacement.extend(second[1])

        # A new diagonal must not already belong to another part of the mesh.
        rim = {frozenset(points[v] for v in triangles[i].vertices if points[v] != center) for i in ids}
        edges = [(points[a], points[b]) for face in replacement
                 for a, b in zip(face.vertices, (*face.vertices[1:], face.vertices[0]))]
        if any(incident[a] & incident[b] for a, b in edges if frozenset((a, b)) not in rim):
            continue
        history[seam] = samples
        history[seam[::-1]] = second[2]
        for i in ids:
            for v in triangles[i].vertices:
                incident[points[v]].discard(i)
            triangles[i] = None
        for i, face in zip(ids, replacement):
            triangles[i] = face
            for v in face.vertices:
                incident[points[v]].add(i)
        removed += len(ids) - len(replacement)
    if removed:
        log_export_fixup(f'Removed {removed} redundant triangles along instance cuts')
    return [face for face in triangles if face is not None]


def _deduplicate_two_sided_faces(output, materials, vertices):
    # A matching two-sided face already provides collision in both directions.
    # Keep distinct UVs and shading even when two faces share all three points.
    groups = defaultdict(list)
    omitted = set()
    for index, face in enumerate(output):
        material = materials[face.material]
        flags = _material_flags(material.name)
        if '%' not in flags or set(flags).intersection('!*$-.'):
            continue
        corners = {vertices[i].position: vertices[i] for i in face.vertices}
        if len(corners) != 3:
            continue
        key = (material.name[:-len(flags)], flags.replace('@', ''), material.definition,
               face.region, frozenset(corners))
        groups[key].append((index, corners, '@' in flags))
    for group in groups.values():
        visible = []
        collider = None
        for index, corners, collision_only in group:
            if collision_only:
                if collider is None:
                    collider = index
                else:
                    omitted.add(index)
                continue
            positions = list(corners)
            normal, _ = _triangle_shape(*map(Vector, positions))
            for other, other_normal in visible:
                sign = 1 if normal.dot(other_normal) > 0 else -1
                if all(corner.uvs == other[p].uvs and corner.color == other[p].color
                       and corner.influences == other[p].influences
                       and (Vector(corner.normal) - sign * Vector(other[p].normal)).length <= 1e-4
                       for p, corner in corners.items()):
                    omitted.add(index)
                    break
            else:
                visible.append((corners, normal))
        if visible and collider is not None:
            omitted.add(collider)
    return [face for index, face in enumerate(output) if index not in omitted]


def bake_instances(asset, placements, context, *, proxy_faces=None, imported_collision=False, cut_mode='BALANCED'):
    """Stitch sealing instances and add detached render and collision surfaces."""
    bsp_label = f'BSP [{asset.name}]'
    triangles = list(asset.triangles)
    vertices = list(asset.vertices)
    sealing = [_seals_bsp(material.name) for material in asset.materials]
    flags = [_material_flags(material.name) for material in asset.materials]
    breakable = [_can_seal_when_breakable(material.name) for material in asset.materials]
    render_faces = {i: flags[triangles[i].material] for _, indices in placements for i in indices
                    if '!' in flags[triangles[i].material]}
    # Keep render-only and other non-sealing faces in the JMS outside the stitch.
    placements = [(name, list(indices)) for name, indices in placements]
    all_instance_indices = {index for _, indices in placements for index in indices}
    breakable_instances = {
        name: [i for i in indices if breakable[triangles[i].material]]
        for name, indices in placements
    } if imported_collision else {}
    placements = [(name, [index for index in indices if sealing[triangles[index].material]])
                  for name, indices in placements]
    placements = [(name, indices) for name, indices in placements if indices]
    if not placements and not proxy_faces and not imported_collision:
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
    retired = set()
    joined_instances = False
    if imported_collision:
        shell.extend(_breakable_boundary_faces(
            shell, [face for face in faces if face[0] not in all_instance_indices
                    and breakable[triangles[face[0]].material]]))
        shell = _repair_imported_surface(shell, f'{bsp_label}, structure', triangles, vertices, points, faces, retired,
                                         asset.materials)
        allowed_sources.update(index for index, _ in shell)
    else:
        shell = _normalize_authored_surface(shell, faces, collapsed)
    for name, indices in placements:
        _raise_if_cancel_requested()
        label = f'{bsp_label}, instanced geometry [{name}]'
        # A zero-length edge can disappear at JMS precision. Its triangle
        # contributes no area. Still validate the entire remaining boundary.
        placement = [faces[i] for i in indices]
        if imported_collision:
            placement.extend(_breakable_boundary_faces(
                placement, [faces[i] for i in breakable_instances.get(name, ())]))
            placement = _repair_imported_surface(placement, label, triangles, vertices, points, faces, retired,
                                                  asset.materials)
        else:
            normalized = _normalize_authored_surface(placement, faces, collapsed)
            joined, placement = _close_instance_seams(normalized, label)
            if joined is not normalized:
                joined_instances = True
                collapsed.update({i for i, _ in normalized} - {i for i, _ in joined})
                for index, tri in joined:
                    faces[index] = index, tri
        boundary, volume = _inspect_surface(placement, label)
        if boundary:
            open_instances.append((label, placement, boundary))
        else:
            if not volume:
                raise ExportCancelled(f'{label}: surfaces must enclose a volume')
            parts = _intersecting_parts(placement)
            if len(parts) > 1:
                log_export_fixup(f'{label}: cutting {len(parts)} overlapping solid components separately')
            for part in parts:
                part_volume = volume if part is placement else _check_shell(part, label)
                if (part_volume < 0) != (volume < 0):
                    raise ExportCancelled(f'{label}: overlapping solids have conflicting winding')
                solids.append((label, part, volume < 0, abs(part_volume)))
            if volume < 0:
                flipped_instances.update(i for i, _ in placement)

    if retired:
        log_export_fixup(f'{bsp_label}: repaired {len(retired)} imported faces during export')
        allowed_sources.update(retired)
    if collapsed:
        log_export_fixup(f'{bsp_label}: removed {len(collapsed)} collapsed triangles for export')
    # Imported instances can have the same precision problems as a split
    # structure, even when the room itself already has a closed boundary.
    repair = bool(collapsed) or joined_instances
    if open_instances:
        if imported_collision:
            shell = _join_structure_seams(shell)
            for index, tri in shell:
                faces[index] = index, tri
        shell = _split_boundary_junctions(shell, f'{bsp_label}, structure')
        boundary, _ = _inspect_surface(shell, f'{bsp_label}, structure')
        shell, flipped, volume = _stitch_open_instances(shell, boundary, open_instances, bsp_label)
        allowed_sources.update(index for index, _ in shell)
        flipped_instances.update(flipped)
    elif placements:
        joined = _join_structure_seams(shell)
        joined = _pair_offset_seams(joined, bsp_label, 4 * _WELD_DISTANCE)
        joined = _close_sliver_pairs(joined, bsp_label)
        for index, triangle in joined:
            faces[index] = index, triangle
        joined = _split_boundary_junctions(joined, f'{bsp_label}, structure')
        if joined != shell:
            repair = True
            log_export_fixup(f'{bsp_label}: joined split structure seams for export')
        shell = joined
        volume = _check_shell(shell, f'{bsp_label}, structure')
    if placements and volume > 0:
        raise ExportCancelled(f'{bsp_label}: Structure faces must point into the playable volume')

    baked = shell
    if solids:
        larger_first = sorted(solids, key=lambda solid: solid[3], reverse=True) if imported_collision else solids
        if larger_first == solids:
            baked = _subtract_instances(shell, solids, allowed_sources, context, faces, repair, -volume, triangles,
                                        imported_collision)
        else:
            original_faces = faces.copy()
            original_sources = allowed_sources.copy()
            try:
                baked = _subtract_instances(shell, solids, allowed_sources, context, faces, repair, -volume, triangles,
                                            imported_collision)
            except ExportCancelled as first_error:
                # A different cut order can avoid intermediate slivers where
                # cutters overlap. Retry from the original shell and corners.
                log_export_fixup(f'{bsp_label}: retrying instance cuts from largest to smallest')
                faces[:] = original_faces
                allowed_sources = original_sources
                try:
                    baked = _subtract_instances(shell, larger_first, allowed_sources, context, faces, repair, -volume,
                                                triangles, imported_collision)
                except ExportCancelled as retry_error:
                    raise first_error from retry_error
    detached = [(i, tri) for i, tri in faces if i not in allowed_sources and not (proxy_faces and i in proxy_faces)
                and '*' in flags[triangles[i].material]]
    moved = _align_detached_edges(baked, detached)
    aligned_sheets = [(i, tuple(moved.get(p, p) for p in tri)) for i, tri in detached]
    render = []
    if (repair or imported_collision) and render_faces:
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
    cut_points = set()
    for index, triangle_points in baked:
        source = triangles[index]
        source_vertices = [vertices[vertex] for vertex in source.vertices]
        source_points = faces[index][1]
        normal_sign = -1 if index in flipped_instances else 1
        indices = []
        for point in triangle_points:
            key = index, point
            if key not in corner_indices:
                if sealing[source.material] and point not in positions:
                    cut_points.add(point)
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

    output = [result for index, triangle in enumerate(triangles) if index not in collapsed and index not in retired
              for result in replacement_faces.get(index, () if index in allowed_sources else (triangle,))]
    if imported_collision:
        output = _deduplicate_two_sided_faces(output, asset.materials, vertices)
    if OPTIMIZE_INSTANCE_CUT_SURFACES and cut_points:
        from .halo1_collision_surfaces import optimize_cut_surfaces
        tool_points = points + [_tool_point(v.position) for v in vertices[len(points):]]
        saved = optimize_cut_surfaces(output, vertices, tool_points, sealing, cut_points, _MIN_STITCH_ALTITUDE)
        if saved:
            log_export_fixup(f'{bsp_label}: estimated collision surfaces saved by changing cut diagonals: {saved}')
    repaired = repair_halo1_planar_slivers(output, vertices, asset.materials)
    if repaired:
        log_export_fixup(f'{bsp_label}: retriangulated {repaired} thin collision patches')
    contacts = repair_halo1_touching_edges(output, vertices, asset.materials)
    _inset_exported_collision_sheets(output, vertices, asset.materials)
    # Keep the original wall tessellation for the player-clip overlap tests.
    if cut_points and cut_mode in {'COLLISION', 'BALANCED'}:
        protected = set(points)
        protected.update(p for _, tri in faces for p in tri)
        output = _dissolve_cut_vertices(output, vertices, protected, candidates=cut_points, sealing=sealing)
    contacts += _subdivide_near_contacts(output, vertices, asset.materials)
    if contacts:
        log_export_fixup(f'{bsp_label}: subdivided {contacts} edge-only collision contacts')
    steps = _subdivide_thin_steps(output, vertices, asset.materials)
    if steps:
        log_export_fixup(f'{bsp_label}: subdivided {steps} thin steps for Tool plane projection')
    # Sample the final cut edges after any redundant seam points have been removed.
    if cut_points and cut_mode in {'LIGHTMAP', 'BALANCED'}:
        splits = _subdivide_long_cut_edges(output, vertices, asset.materials, cut_points)
        if splits:
            log_export_fixup(f'{bsp_label}: subdivided {splits} long cut edges for lighting')
    remap = {}
    asset.triangles = [replace(t, vertices=tuple(remap.setdefault(v, len(remap)) for v in t.vertices))
                       for t in output]
    asset.vertices = [vertices[index] for index in remap]
