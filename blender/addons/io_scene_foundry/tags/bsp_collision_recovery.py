"""Recover isolated collision triangles backed by the compiled BSP."""

from collections import Counter, defaultdict

import bmesh
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.geometry import tessellate_polygon
from mathutils.kdtree import KDTree

from .. import face_attributes


NON_SOLID_MODES = {'render_only', 'shadow_only', 'lightmap_only', 'sphere_collision_only'}


def _sides(points):
    return zip(points, (*points[1:], points[0]))


def compiled_open_edges(source):
    incidence = Counter()
    two_sided = set()
    for surface, polygon in zip(source.surfaces, source.polygons):
        if len(polygon) < 3 or surface.invalid or surface.invisible:
            continue
        edges = {tuple(sorted((a, b))) for a, b in _sides(polygon) if a != b}
        incidence.update(edges)
        if surface.two_sided:
            two_sided.update(edges)
    return [edge for edge, count in incidence.items() if count == 1 and edge not in two_sided]


def _source_boundaries(source, scale, rotation):
    positions = {}
    segments = []
    for edge in compiled_open_edges(source):
        for index in edge:
            if index not in positions:
                positions[index] = rotation @ (Vector(source.vertices[index]) * scale)
        a, b = edge
        if positions[a] != positions[b]:
            segments.append((positions[a], positions[b]))
    return segments


def _boundary_overlap(a, b, first, last, tolerance):
    delta = b - a
    length = delta.length
    if not length:
        return None
    axis = delta / length
    start, end = (first - a).dot(axis), (last - a).dot(axis)
    low, high = max(0., min(start, end)), min(length, max(start, end))
    if high - low <= min(tolerance, length * 0.25):
        return None
    if all((first.lerp(last, (t - start) / (end - start)) - (a + axis * t)).length <= tolerance
           for t in (low, high)):
        return low, high
    return None


def _overlaps_source_boundary(corners, source_edges, tolerance):
    return any(_boundary_overlap(a, b, first, last, tolerance) is not None
               for a, b in _sides(corners) for first, last in source_edges)


def _collision_face_masks(mesh):
    collision = np.ones(len(mesh.polygons), dtype=bool)
    two_sided = np.zeros(len(mesh.polygons), dtype=bool)
    for prop in mesh.nwo.face_props:
        if prop.type == 'face_mode' and prop.face_mode in NON_SOLID_MODES:
            collision &= ~face_attributes.mask(mesh, prop)
        elif prop.type == 'face_sides' and prop.two_sided:
            two_sided |= face_attributes.mask(mesh, prop)
    return collision, two_sided


def _collision_topology(objects):
    vertices, faces = [], []
    vertex_indices = {}
    incidence = Counter()
    winding = {}
    two_sided_edges = set()
    for ob in objects:
        mesh = ob.data
        collision_faces, two_sided = _collision_face_masks(mesh)
        remap = []
        matrix = ob.matrix_world
        for vertex in mesh.vertices:
            point = tuple(matrix @ vertex.co)
            index = vertex_indices.setdefault(point, len(vertices))
            if index == len(vertices):
                vertices.append(point)
            remap.append(index)
        for face in mesh.polygons:
            if not collision_faces[face.index]:
                continue
            corners = tuple(remap[i] for i in face.vertices)
            if len(set(corners)) < 3:
                continue
            faces.append(corners)
            for a, b in _sides(corners):
                if a == b:
                    continue
                edge = (a, b) if a < b else (b, a)
                incidence[edge] += 1
                winding[edge] = (a, b)
                if two_sided[face.index]:
                    two_sided_edges.add(edge)
    boundaries = {winding[edge] for edge, count in incidence.items() if count == 1
                  and edge not in two_sided_edges}
    return vertices, faces, boundaries


def _separated_at_vertex(vertices, vertex, first, second):
    # Prove that the two triangles touch only at the shared corner by finding
    # an axis along which their remaining corners lie on opposite sides.
    for axis, origin in enumerate(vertices[vertex]):
        a = [vertices[v][axis] for v in first if v != vertex]
        b = [vertices[v][axis] for v in second if v != vertex]
        if max(a) < origin < min(b) or max(b) < origin < min(a):
            return True
    return False


def _small_boundary_loops(boundaries, vertices):
    outgoing = defaultdict(set)
    degree = Counter()
    for a, b in boundaries:
        outgoing[a].add(b)
        degree[a] += 1
        degree[b] += 1

    loops = []
    loops_by_vertex = defaultdict(list)
    for a, b in sorted(boundaries):
        if b <= a:
            continue
        for c in sorted(outgoing.get(b, ())):
            if c <= a:
                continue
            if (c, a) in boundaries:
                loop = (a, c, b)
                loops.append(loop)
                for vertex in loop:
                    loops_by_vertex[vertex].append(loop)
            elif degree[a] == degree[b] == degree[c] == 2:
                for d in outgoing.get(c, ()):
                    if d > a and d not in (b, c) and degree[d] == 2 and (d, a) in boundaries:
                        yield a, d, c, b

    for loop in loops:
        if any(degree[v] != 2 * len(loops_by_vertex[v]) for v in loop):
            continue
        if all(_separated_at_vertex(vertices, v, loop, other)
               for v in loop for other in loops_by_vertex[v] if other != loop):
            yield loop



def _junction_positions(vertices, boundaries, tolerance):
    junctions = {}
    for loop in _small_boundary_loops(boundaries, vertices):
        if len(loop) != 3:
            continue
        points = [np.asarray(vertices[i]) for i in loop]
        i, j = max(((0, 1), (1, 2), (2, 0)),
                   key=lambda pair: np.linalg.norm(points[pair[1]] - points[pair[0]]))
        first, last, middle = points[i], points[j], points[3 - i - j]
        edge = last - first
        length = float(np.linalg.norm(edge))
        if length <= 2 * tolerance:
            continue
        fraction = float((middle - first) @ edge) / length**2
        if not tolerance < fraction * length < length - tolerance:
            continue
        if np.linalg.norm(middle - first - fraction * edge) <= tolerance:
            junctions[tuple(sorted((vertices[loop[i]], vertices[loop[j]])))] = tuple(middle)
    return junctions


def _split_junction_faces(ob, junctions, tolerance, *, replace_slivers=False):
    """Split the long face along its tessellation, keeping all corner data."""
    from .collision_outline import _save_corner_normals, _write_corner_data

    mesh = ob.data
    matrix = ob.matrix_world
    positions = [tuple(matrix @ vert.co) for vert in mesh.vertices]
    position_index = {point: index for index, point in enumerate(positions)}
    endpoints = {tuple(sorted((a, b))): junctions[key]
                 for edge in mesh.edges
                 for a, b in (edge.vertices,)
                 if (key := tuple(sorted((positions[a], positions[b])))) in junctions}
    if not endpoints:
        return 0

    candidates = defaultdict(list)
    slivers = {}
    collision, two_sided = _collision_face_masks(mesh)
    mesh.calc_loop_triangles()
    for triangle in mesh.loop_triangles:
        if not collision[triangle.polygon_index] or two_sided[triangle.polygon_index]:
            continue
        i, j, k = triangle.vertices
        for a, b, opposite in ((i, j, k), (j, k, i), (k, i, j)):
            key = tuple(sorted((a, b)))
            point = endpoints.get(key)
            if point is None:
                continue
            if replace_slivers and positions[opposite] == point:
                slivers[key] = triangle.polygon_index
            else:
                candidates[triangle.polygon_index].append((a, b, opposite, point))

    bm = bmesh.new()
    repaired = 0
    try:
        bm.from_mesh(mesh)
        bm.verts.ensure_lookup_table()
        bm.faces.ensure_lookup_table()
        verts = list(bm.verts)
        faces = list(bm.faces)
        inverse = matrix.inverted_safe()
        normal_attribute = _save_corner_normals(bm, mesh)

        for index, cuts in candidates.items():
            if len(cuts) != 1:
                continue
            a, b, opposite, point = cuts[0]
            sliver_index = slivers.get(tuple(sorted((a, b))))
            a, b, opposite = verts[a], verts[b], verts[opposite]
            face = faces[index]
            if not all(item.is_valid for item in (a, b, opposite, face)):
                continue
            edge = bm.edges.get((a, b))
            if edge is None or face not in edge.link_faces:
                continue
            if replace_slivers:
                if sliver_index is None or not faces[sliver_index].is_valid or not edge.is_contiguous:
                    continue
                sliver = faces[sliver_index]
                if len(edge.link_faces) != 2 or sliver not in edge.link_faces:
                    continue
            elif not edge.is_boundary:
                continue
            neighbor_index = position_index.get(point)
            existing = verts[neighbor_index] if neighbor_index is not None else None
            if existing is not None and (not existing.is_valid or existing in face.verts
                                         or bm.edges.get((existing, opposite)) is not None):
                continue
            position = existing.co.copy() if existing is not None else inverse @ Vector(point)
            if tuple(matrix @ position) != point:
                continue
            delta = b.co - a.co
            fraction = (position - a.co).dot(delta) / delta.length_squared
            if not 0 < fraction < 1:
                continue
            # Both output triangles must have a usable altitude at the split.
            # This also prevents adding another degenerate ear during export.
            if any((position - end.co).cross(opposite.co - end.co).length
                   <= tolerance * (opposite.co - end.co).length for end in (a, b)):
                continue
            if replace_slivers:
                bm.faces.remove(sliver)
            _, inserted = bmesh.utils.edge_split(edge, a, fraction)
            inserted.co = position
            bmesh.utils.face_split(face, inserted, opposite)
            if existing is not None:
                bmesh.ops.pointmerge(bm, verts=[existing, inserted], merge_co=position)
            repaired += 1

        if repaired:
            _write_corner_data(bm, mesh, normal_attribute)
    finally:
        bm.free()
    return repaired


def repair_structure_junctions(objects, source, scale, rotation):
    """Conform newly introduced T-junctions using their existing vertices."""
    vertices, _, boundaries = _collision_topology(objects)
    tolerance = 0.00001 * scale
    junctions = _junction_positions(vertices, boundaries, tolerance)
    if not junctions:
        return 0

    source_edges = _source_boundaries(source, scale, rotation)
    if source_edges:
        junctions = {edge: middle for edge, middle in junctions.items()
                     if not _overlaps_source_boundary(
                         tuple(map(Vector, (*edge, middle))), source_edges, 0.00025 * scale)}
    if not junctions:
        return 0
    return sum(_split_junction_faces(ob, junctions, tolerance) for ob in objects)


def orient_structure_quad_triangles(ob, source, scale, rotation):
    """Stabilize the first corner of narrow quads backed by stock vertices."""
    from .collision_outline import _save_corner_normals, _write_corner_data

    mesh = ob.data
    tolerance = 0.00025 * scale
    solid, two_sided = _collision_face_masks(mesh)
    if not any(len(face.vertices) == 4 for face in mesh.polygons):
        return 0
    mesh.calc_loop_triangles()
    candidates = defaultdict(list)
    changed = set()
    for triangle in mesh.loop_triangles:
        index = triangle.polygon_index
        if len(mesh.polygons[index].vertices) != 4 or not (solid[index] and not two_sided[index]):
            continue
        corners = tuple(triangle.vertices)
        points = [mesh.vertices[vertex].co for vertex in corners]
        lengths = [(a - b).length for a, b in _sides(points)]
        longest = max(lengths)
        shortest = min(lengths)
        area = (points[1] - points[0]).cross(points[2] - points[0]).length
        if shortest and shortest < longest * 0.01 and 0 < area <= tolerance * longest:
            # Tool's plane calculation can round a pair of normalized edges
            # to parallel. Rotating indices improves the angle at its first
            # corner while keeping the diagonal, winding and UVs.
            sine = [area / (lengths[i - 1] * lengths[i]) for i in range(3)]
            if sine[0] < 0.0001 and max(sine) > max(0.002, sine[0] * 16):
                # Keep the original relative order of the two remaining corners.
                start = next(i for i in (1, 2) if sine[i] > max(0.002, sine[0] * 16))
                corners = corners[start:] + corners[:start]
                changed.add(index)
        candidates[index].append(corners)
    if not changed or not source.vertices:
        return 0

    stock = KDTree(len(source.vertices))
    for index, point in enumerate(source.vertices):
        stock.insert(rotation @ (Vector(point) * scale), index)
    stock.balance()
    matrix = ob.matrix_world
    supported = []
    for index in sorted(changed):
        matches = [stock.find(matrix @ mesh.vertices[vertex].co) for vertex in mesh.polygons[index].vertices]
        if all(distance <= tolerance for _, _, distance in matches) and len({i for _, i, _ in matches}) == 4:
            supported.append(index)
    if not supported:
        return 0

    bm = bmesh.new()
    count = 0
    try:
        bm.from_mesh(mesh)
        bm.verts.ensure_lookup_table()
        bm.faces.ensure_lookup_table()
        verts = list(bm.verts)
        faces = list(bm.faces)
        normal_attribute = _save_corner_normals(bm, mesh)
        for index in supported:
            face = faces[index]
            if any(not edge.is_manifold or not edge.is_contiguous for edge in face.edges):
                continue
            triangles = [tuple(verts[vertex] for vertex in corners) for corners in candidates[index]]
            diagonal = tuple(set(triangles[0]).intersection(triangles[1]))
            if bm.edges.get(diagonal) is not None:
                continue
            corners = {loop.vert: loop for loop in face.loops}
            for triangle in triangles:
                new = bm.faces.new(triangle, face)
                for loop in new.loops:
                    loop.copy_from(corners[loop.vert])
            bm.faces.remove(face)
            count += 1
        if count:
            _write_corner_data(bm, mesh, normal_attribute)
    finally:
        bm.free()
    return count


def has_duplicate_structure_slivers(mesh, tolerance):
    """Find physical quads whose tessellations duplicate a very thin triangle."""
    solid, two_sided = _collision_face_masks(mesh)
    mesh.calc_loop_triangles()
    seen = set()
    for triangle in mesh.loop_triangles:
        face = mesh.polygons[triangle.polygon_index]
        if len(face.vertices) != 4 or not (solid[face.index] and not two_sided[face.index]):
            continue
        a, b, c = (mesh.vertices[index].co for index in triangle.vertices)
        length = max((a - b).length, (b - c).length, (c - a).length)
        if not length or (b - a).cross(c - a).length > length * min(tolerance, length * 0.0002):
            continue
        key = (face.material_index, tuple(sorted((tuple(a), tuple(b), tuple(c)))))
        if key in seen:
            return True
        seen.add(key)
    return False


def _collapse_sliver_tip(bm, edge, matrix, vertices, stock, tolerance):
    # Both near-coincident points are clipping vertices. Keep stock corners
    # and verify that collapsing the edge preserves the manifold vertex link.
    a, b = edge.verts
    points = matrix @ a.co, matrix @ b.co
    if any(vertices.find(point)[2] <= tolerance for point in points):
        return False
    pair = tuple(edge.link_faces)
    if any(len(face.verts) != 3 or face.material_index != pair[0].material_index for face in pair):
        return False
    links = [{side.other_vert(vertex) for side in vertex.link_edges} for vertex in (a, b)]
    opposite = {vertex for face in pair for vertex in face.verts if vertex not in edge.verts}
    if links[0] & links[1] != opposite:
        return False
    if stock.find_nearest(points[1])[3] < stock.find_nearest(points[0])[3]:
        a, b = b, a
    for face in b.link_faces:
        if face in pair:
            continue
        if bm.faces.get([a if vertex == b else vertex for vertex in face.verts]) is not None:
            return False
        previous = next(loop for loop in face.loops if loop.vert == b)
        first, last = previous.link_loop_prev.vert.co, previous.link_loop_next.vert.co
        if (a.co - first).cross(last - first).dot((b.co - first).cross(last - first)) <= 0:
            return False
    bmesh.ops.weld_verts(bm, targetmap={b: a})
    return True


def _split_sliver_at_shading_boundary(bm, face, other, edge, width, corner_normals):
    if corner_normals is None or len(other.verts) != 3 or other.material_index != face.material_index:
        return False
    edge_loop = next(loop for loop in face.loops if loop.edge == edge)
    a, b, c = edge_loop.vert, edge_loop.link_loop_next.vert, edge_loop.link_loop_prev.vert
    d = next(vertex for vertex in other.verts if vertex not in edge.verts)
    face_corners, other_corners = ({loop.vert: loop for loop in polygon.loops} for polygon in (face, other))
    if all((face_corners[v][corner_normals] - other_corners[v][corner_normals]).length <= 0.0087
           for v in (a, b)):
        return False

    # Place the new corner slightly to one side of the projected tip. A cut
    # through the tip would introduce a sub-millimetre edge that Tool can weld.
    delta = b.co - a.co
    length = delta.length
    projection = (c.co - a.co).dot(delta) / delta.length_squared
    patches = ((face, face_corners, ((c, a), (b, c))),
               (other, other_corners, ((d, b), (a, d))))

    def stable_triangle(point, first, last, normal):
        u, v = first.co - point, last.co - point
        return min(u.length, v.length) > width and u.cross(v).dot(normal) > 0.002 * u.length * v.length

    for fraction in (projection + 8 * width / length, projection - 8 * width / length):
        if not 0 < fraction < 1:
            continue
        point = a.co.lerp(b.co, fraction)
        if (all(stable_triangle(point, first, last, polygon.normal)
                for polygon, _, triangles in patches for first, last in triangles)
                and all(vertex.co != point for vertex in bm.verts)):
            break
    else:
        return False

    inserted = bm.verts.new(point)
    uv_layers = list(bm.loops.layers.uv.values())
    color_layers = [*bm.loops.layers.color.values(), *bm.loops.layers.float_color.values()]
    for polygon, corners, triangles in patches:
        for first, last in triangles:
            new = bm.faces.new((inserted, first, last), polygon)
            for loop in new.loops:
                original = corners.get(loop.vert)
                if original is not None:
                    loop.copy_from(original)
                    continue
                loop.copy_from_face_interp(polygon, False)
                for layer in uv_layers:
                    loop[layer].uv = corners[a][layer].uv.lerp(corners[b][layer].uv, fraction)
                for layer in color_layers:
                    loop[layer] = tuple(x + (y - x) * fraction for x, y in zip(corners[a][layer], corners[b][layer]))
                loop[corner_normals] = corners[a][corner_normals].lerp(
                    corners[b][corner_normals], fraction).normalized()
    bm.faces.remove(face)
    bm.faces.remove(other)
    bm.edges.remove(edge)
    return True


def repair_structure_slivers(objects, source, scale, rotation):
    """Reconnect slivers on a closed stock shell before Tool can drop them."""
    from .bsp_import_geometry import retriangulate_render_slivers
    from .collision_outline import _save_corner_normals, _write_corner_data

    if compiled_open_edges(source):
        return 0
    original = [rotation @ (Vector(point) * scale) for point in source.vertices]
    polygons = [polygon for surface, polygon in zip(source.surfaces, source.polygons)
                if len(polygon) >= 3 and not (surface.invalid or surface.invisible or surface.two_sided
                                             or surface.ladder or surface.slip_surface or surface.breakable)]
    if not polygons:
        return 0
    stock = BVHTree.FromPolygons(original, polygons)
    vertices = KDTree(len(original))
    for index, point in enumerate(original):
        vertices.insert(point, index)
    vertices.balance()
    width = 0.001 * scale
    tolerance = 0.00025 * scale
    repaired = 0
    for ob in objects:
        mesh = ob.data
        solid, two_sided = _collision_face_masks(mesh)
        precise = np.zeros(len(mesh.polygons), dtype=bool)
        for prop in mesh.nwo.face_props:
            if prop.type == 'precise_position' and prop.precise_position:
                precise |= face_attributes.mask(mesh, prop)
        eligible = solid & ~two_sided
        matrix = ob.matrix_world
        bm = bmesh.new()
        collapsed = 0
        split = 0
        junctions = {}
        try:
            bm.from_mesh(mesh)
            normal_attribute = _save_corner_normals(bm, mesh)
            corner_normals = bm.loops.layers.float_vector.get(normal_attribute) if normal_attribute else None
            for face in list(bm.faces):
                if not face.is_valid or len(face.verts) != 3 or not (eligible[face.index] and precise[face.index]):
                    continue
                shortest, _, longest = sorted(face.edges, key=lambda edge: edge.calc_length())
                length = longest.calc_length()
                if length <= width or 2 * face.calc_area() / length > min(width, length * 0.0001):
                    continue
                if any(len(edge.link_faces) != 2 or not edge.is_contiguous for edge in face.edges):
                    continue
                neighbours = {other for edge in face.edges for other in edge.link_faces}
                if not all(other.index >= 0 and eligible[other.index] for other in neighbours):
                    continue
                a, b = longest.verts
                tip = next(vertex for vertex in face.verts if vertex not in longest.verts)
                first, last, middle = (matrix @ vertex.co for vertex in (a, b, tip))
                samples = (first, last, middle, first.lerp(last, 0.5), (first + last + middle) / 3)
                if not all(stock.find_nearest(point, tolerance)[0] is not None for point in samples):
                    continue
                short_length = shortest.calc_length()
                if short_length <= width:
                    # A separation inside the stock-matching tolerance is too
                    # small to distinguish from ordinary position round-off.
                    if short_length > tolerance:
                        anchor = next(vertex for vertex in face.verts if vertex not in shortest.verts)
                        if vertices.find(matrix @ anchor.co)[2] <= tolerance:
                            collapsed += _collapse_sliver_tip(bm, shortest, matrix, vertices, stock, width)
                    continue
                across = next(other for other in longest.link_faces if other != face)
                # At a hard shading boundary, preserve the original triangles'
                # corners and improve Tool's edge angle with a conforming split.
                if (precise[across.index] and 2 * face.calc_area() <= tolerance * length
                        and all(vertices.find(point)[2] <= tolerance for point in (first, last, middle))
                        and _split_sliver_at_shading_boundary(bm, face, across, longest, width, corner_normals)):
                    split += 1
                    continue
                # At a crease the collinear corner belongs on the long edge
                # across the thin triangle. Retain that neighbour's corner data.
                if abs(face.normal.dot(across.normal)) < 0.25:
                    junctions[tuple(sorted((tuple(first), tuple(last))))] = tuple(middle)
            if collapsed or split:
                _write_corner_data(bm, mesh, normal_attribute)
        finally:
            bm.free()
        stitched = _split_junction_faces(ob, junctions, 0.00001 * scale, replace_slivers=True) if junctions else 0
        if stitched:
            retriangulate_render_slivers(mesh, tolerance, relative_tolerance=0.0002)
        repaired += collapsed + split + stitched
    return repaired


def has_dangling_collision_chains(objects):
    """Detect one-sided chains ending on overlapping physical surfaces."""
    _, faces, boundaries = _collision_topology(objects)
    degree = Counter(index for edge in boundaries for index in edge)
    ends = {index for index, count in degree.items() if count == 1}
    if not ends:
        return False
    uses = Counter(tuple(sorted((a, b))) for face in faces for a, b in _sides(face)
                   if a != b and (a in ends or b in ends))
    nonmanifold = {index for edge, count in uses.items() if count > 2 for index in edge}
    return ends <= nonmanifold


def has_overlapping_collision_faces(objects):
    """Find overlapping one-sided faces around a four-way collision edge."""
    uses = defaultdict(list)
    for ob in objects:
        mesh = ob.data
        physical, two_sided = _collision_face_masks(mesh)
        helpers = np.zeros(len(mesh.polygons), dtype=bool)
        for prop in mesh.nwo.face_props:
            if prop.type == 'face_mode' and prop.face_mode == 'collision_only':
                helpers |= face_attributes.mask(mesh, prop)
        matrix = ob.matrix_world
        normal_matrix = matrix.to_3x3().inverted_safe().transposed()
        points = [tuple(matrix @ vertex.co) for vertex in mesh.vertices]
        for face in mesh.polygons:
            if not physical[face.index] or two_sided[face.index]:
                continue
            normal = normal_matrix @ face.normal
            helper = bool(helpers[face.index])
            material = mesh.materials[face.material_index] if face.material_index < len(mesh.materials) else None
            corners = tuple(points[v] for v in face.vertices)
            for a, b in _sides(corners):
                if a < b:
                    uses[a, b].append((normal, helper, material, corners))
                elif b < a:
                    uses[b, a].append((-normal, helper, material, corners))

    for (a, b), faces in uses.items():
        if len(faces) < 4:
            continue
        # Two faces entering the same side of the edge occupy the same
        # collision sheet. A four-way edge alone can be a real intersection.
        direction = Vector(b) - Vector(a)
        inward = [(normal.cross(direction).normalized(), helper, material, corners)
                  for normal, helper, material, corners in faces]
        for i, (first, first_helper, first_material, first_corners) in enumerate(inward):
            for second, second_helper, second_material, second_corners in inward[:i]:
                if first.dot(second) <= .999999:
                    continue
                if first_helper != second_helper:
                    return True
                # A trim triangle can duplicate part of a quad with a different
                # collision material. Shared corners prove coverage on a convex quad.
                if (first_material is not None and second_material is not None
                        and first_material != second_material):
                    triangle, quad = sorted((first_corners, second_corners), key=len)
                    if len(triangle) == 3 and len(quad) == 4 and all(vertex in quad for vertex in triangle):
                        edges = [Vector(end) - Vector(start) for start, end in _sides(quad)]
                        turns = [edge.cross(next_edge) for edge, next_edge in _sides(edges)]
                        if all(turn.dot(turns[0]) > 0. for turn in turns):
                            return True
    return False


def is_closed_structure(ob):
    _, faces, boundaries = _collision_topology([ob])
    return bool(faces) and not boundaries


def matches_stock_boundaries(objects, source, scale, rotation):
    """Check that the collision contains exactly the compiled BSP's open boundary."""
    vertices, faces, edges = _collision_topology(objects)
    if not faces:
        return False
    actual = {tuple(sorted((vertices[a], vertices[b]))) for a, b in edges}
    expected = {tuple(sorted((tuple(a), tuple(b)))) for a, b in _source_boundaries(source, scale, rotation)}
    return actual == expected


def orient_compiled_collision_triangles(mesh, scale):
    """Give narrow native triangles a better-conditioned first corner."""
    if mesh.has_custom_normals or any(attr.domain == 'CORNER' and attr.name not in {'.corner_vert', '.corner_edge'}
                                      for attr in mesh.attributes):
        return 0

    solid, two_sided = _collision_face_masks(mesh)
    tolerance = 0.00025 * scale
    choices = []
    for face in mesh.polygons:
        if len(face.vertices) != 3 or not (solid[face.index] and not two_sided[face.index]):
            continue
        a, b, c = (mesh.vertices[i].co for i in face.vertices)
        lengths = ((a-b).length, (b-c).length, (c-a).length)
        area = (b-a).cross(c-a).length
        if not min(lengths) or not 0 < area <= tolerance * max(lengths):
            continue
        sine = [area / (lengths[i-1] * lengths[i]) for i in range(3)]
        start = max(range(3), key=sine.__getitem__)
        # Near-parallel long edges can round to parallel in Tool. A cyclic
        # permutation of the corners preserves the whole collision surface.
        if start and sine[0] < 0.0001 and sine[start] > max(0.00025, 16 * sine[0]):
            choices.append((face.loop_start, start))

    if not choices:
        return 0

    vertices = np.empty(len(mesh.loops), dtype=np.int32)
    edges = np.empty_like(vertices)
    mesh.loops.foreach_get('vertex_index', vertices)
    mesh.loops.foreach_get('edge_index', edges)
    for offset, start in choices:
        ring = slice(offset, offset+3)
        vertices[ring] = np.roll(vertices[ring], -start)
        edges[ring] = np.roll(edges[ring], -start)
    mesh.loops.foreach_set('vertex_index', vertices)
    mesh.loops.foreach_set('edge_index', edges)
    mesh.update(calc_edges=True)
    return len(choices)


def retain_structure_render(mesh):
    """Leave the rendered surface when compiled collision is imported separately."""
    from .. import utils
    from .collision_outline import _save_corner_normals, _write_corner_data

    face_modes = [prop for prop in mesh.nwo.face_props if prop.type == 'face_mode']
    remove = np.zeros(len(mesh.polygons), dtype=bool)
    for prop in face_modes:
        if prop.face_mode in {'collision_only', 'sphere_collision_only'}:
            remove |= face_attributes.mask(mesh, prop)
    if remove.any():
        bm = bmesh.new()
        try:
            bm.from_mesh(mesh)
            corner_normals = _save_corner_normals(bm, mesh)
            bmesh.ops.delete(bm, geom=[face for face in bm.faces if remove[face.index]], context='FACES')
            _write_corner_data(bm, mesh, corner_normals)
        finally:
            bm.free()
    for index in range(len(mesh.nwo.face_props) - 1, -1, -1):
        prop = mesh.nwo.face_props[index]
        if prop.type == 'face_mode' and prop.face_mode not in {'shadow_only', 'lightmap_only'}:
            face_attributes.delete(mesh, index)
    if mesh.polygons:
        render_only, _ = _collision_face_masks(mesh)
        if render_only.any():
            utils.add_face_prop(mesh, 'face_mode', render_only).face_mode = 'render_only'


def _recover_stock_diagonals(objects, vertices, faces, loops, source, stock_vertices, tolerance):
    # An almost collinear opening may sit across two original faces. Restore
    # both faces when the compiled diagonal differs from the imported diagonal.
    gaps = []
    for loop in loops:
        if len(loop) != 3:
            continue
        a, b, c = (Vector(vertices[index]) for index in loop)
        longest = max((a - b).length, (b - c).length, (c - a).length)
        if 0 < longest <= 400 * tolerance and (b - a).cross(c - a).length <= longest * tolerance:
            gaps.append(loop)
    if not gaps or compiled_open_edges(source):
        return

    gap_edges = {edge for loop in gaps for edge in _sides(loop)}
    imported_indices = {point: index for index, point in enumerate(vertices)}
    donors = defaultdict(list)
    for ob in objects:
        mesh = ob.data
        if mesh.nwo.mesh_type != '_connected_geometry_mesh_type_structure':
            continue
        solid, two_sided = _collision_face_masks(mesh)
        for prop in mesh.nwo.face_props:
            if prop.type == 'face_mode' and prop.face_mode == 'collision_only':
                solid &= ~face_attributes.mask(mesh, prop)
        matrix = ob.matrix_world
        points = [imported_indices[tuple(matrix @ vertex.co)] for vertex in mesh.vertices]
        for face in mesh.polygons:
            if len(face.vertices) != 3 or not (solid[face.index] and not two_sided[face.index]):
                continue
            corners = tuple(points[index] for index in face.vertices)
            for a, b in _sides(corners):
                if (b, a) in gap_edges:
                    donors[b, a].append((mesh, face.index, corners))
    if not donors:
        return

    original_indices = KDTree(len(stock_vertices))
    for index, point in enumerate(stock_vertices):
        original_indices.insert(point, index)
    original_indices.balance()
    current_edges = Counter(tuple(sorted(edge)) for face in faces for edge in _sides(face))
    native_edges = Counter()
    native_triangles = defaultdict(list)
    for surface, polygon in zip(source.surfaces, source.polygons):
        if len(polygon) < 3 or surface.invalid or surface.invisible:
            continue
        native_edges.update(tuple(sorted(edge)) for edge in _sides(polygon))
        if len(polygon) == 3 and not (surface.two_sided or surface.ladder or surface.slip_surface or surface.breakable):
            native_triangles[frozenset(polygon)].append((polygon, surface))

    def rim(triangles):
        edges = Counter(edge for triangle in triangles for edge in _sides(triangle))
        return edges - Counter({(b, a): count for (a, b), count in edges.items()})

    claimed = set()
    for loop in gaps:
        candidates = []
        for a, b in _sides(loop):
            if len(donors[a, b]) != 1:
                continue
            mesh, index, donor = donors[a, b][0]
            corners = sorted(set(loop) | set(donor))
            if len(corners) != 4 or current_edges[tuple(sorted((a, b)))] != 1:
                continue
            if any(current_edges[tuple(sorted(edge))] != 2 for edge in _sides(donor) if edge != (b, a)):
                continue
            matches = [original_indices.find_range(Vector(vertices[corner]), tolerance) for corner in corners]
            if any(len(hits) != 1 for hits in matches):
                continue
            from_stock = {hits[0][1]: corner for corner, hits in zip(corners, matches)}
            if len(from_stock) != 4:
                continue
            to_stock = {corner: original for original, corner in from_stock.items()}
            if native_edges[tuple(sorted((to_stock[a], to_stock[b])))]:
                continue
            new_diagonal = tuple(corner for corner in corners if corner not in (a, b))
            if current_edges[new_diagonal]:
                continue
            stock_diagonal = tuple(sorted(to_stock[corner] for corner in new_diagonal))
            if native_edges[stock_diagonal] != 2:
                continue
            pair = [native_triangles[frozenset((*stock_diagonal, to_stock[end]))] for end in (a, b)]
            if any(len(choices) != 1 for choices in pair):
                continue
            (first, first_surface), (second, second_surface) = [choices[0] for choices in pair]
            if first_surface.material_index != second_surface.material_index:
                continue
            replacement = [tuple(from_stock[point] for point in tri) for tri in (first, second)]
            if rim(replacement) != rim((loop, donor)):
                continue
            triangles = tuple(tuple(Vector(vertices[point]) for point in tri) for tri in replacement)
            candidates.append((triangles, first_surface, (mesh, index)))
        if len(candidates) == 1 and candidates[0][2] not in claimed:
            claimed.add(candidates[0][2])
            yield loop, candidates[0]


def recover_structure_triangles(objects, source, scale, rotation):
    """Yield replacement triangles, their stock surface, and an optional displaced face.

    Fill closed loops of three or four edges with coherent winding and stock
    coverage across the opening. Triangular loops can share a corner when they
    are disjoint elsewhere. Ignore sheets, already covered junctions and
    edges also open in the compiled collision.
    """
    vertices, faces, boundaries = _collision_topology(objects)
    loops = list(_small_boundary_loops(boundaries, vertices))
    if not loops:
        return

    current = BVHTree.FromPolygons(vertices, faces)
    tolerance = 0.00025 * scale
    stock_vertices = [rotation @ (Vector(coord) * scale) for coord in source.vertices]
    recovered = set()
    for loop, patch in _recover_stock_diagonals(objects, vertices, faces, loops, source, stock_vertices, tolerance):
        recovered.add(loop)
        yield patch

    gaps = []
    for loop in loops:
        if loop in recovered:
            continue
        corners = tuple(Vector(vertices[i]) for i in loop)
        triangles = (corners,)
        if len(corners) == 4:
            triangles = tuple(tuple(corners[i] for i in tri) for tri in tessellate_polygon([corners]))
        if len(triangles) != len(corners) - 2:
            continue
        centers = tuple((a + b + c) / 3 for a, b, c in triangles)
        normals = tuple((b - a).cross(c - a).normalized() for a, b, c in triangles)
        distances = tuple(current.find_nearest(center)[3] for center in centers)
        if (all(normal.dot(normals[0]) > 0.999 for normal in normals)
                and all(distance is not None and distance > 0.00005 * scale for distance in distances)):
            gaps.append((corners, triangles, centers, normals[0]))
    if not gaps:
        return

    valid = [(surface, polygon) for surface, polygon in zip(source.surfaces, source.polygons)
             if len(polygon) >= 3 and not surface.invalid]
    eligible = [(surface, polygon) for surface, polygon in valid
                if not (surface.two_sided or surface.invisible or surface.ladder
                        or surface.slip_surface or surface.breakable)
                and 0 <= surface.plane_index < len(source.planes)]
    if not eligible:
        return
    stock = BVHTree.FromPolygons(stock_vertices, [polygon for _, polygon in eligible])
    source_edges = [(stock_vertices[a], stock_vertices[b]) for a, b in compiled_open_edges(source)]

    for corners, triangles, centers, normal in gaps:
        if _overlaps_source_boundary(corners, source_edges, tolerance):
            continue
        witnesses = (*corners, *centers,
                     *(a.lerp(b, 0.5) for triangle in triangles for a, b in _sides(triangle)))
        matches = []
        for index in sorted({hit[2] for hit in stock.find_nearest_range(centers[0], tolerance)}):
            surface, polygon = eligible[index]
            stock_normal = rotation @ Vector(source.planes[surface.plane_index][:3])
            if surface.negated:
                stock_normal.negate()
            if normal.dot(stock_normal) < 0.95:
                continue
            outline = [stock_vertices[i] for i in polygon]
            face = BVHTree.FromPolygons(outline, [tuple(range(len(outline)))])
            distances = [face.find_nearest(point)[3] for point in witnesses]
            if any(distance is None or distance > tolerance for distance in distances):
                continue
            matches.append(surface)
        if len(matches) == 1:
            yield triangles, matches[0], None
