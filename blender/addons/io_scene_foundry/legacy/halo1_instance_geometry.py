"""Bake Halo 1 instances into the sealing surfaces of a structure JMS."""

from collections import defaultdict
from dataclasses import replace
from struct import pack, unpack

import bmesh
import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.kdtree import KDTree

from ..exceptions import ExportCancelled
from ..foundry_output import _raise_if_cancel_requested
from .jms_format import Vertex


_SOURCE_FACE = 'foundry_halo1_source_face'
_WELD_DISTANCE = 0.1  # Halo 1 Tool uses JMS units.
_SEAM_TOLERANCE = 0.001  # Only absorb coordinate roundoff at an authored seam.
_HELPER_MATERIALS = {'+portal', '+exactportal', '+unused', '+weatherpoly', '+sound'}


def _seals_bsp(name):
    name = name.casefold()
    base = name.rstrip('%#!@*$^-&.')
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
        if altitude >= _WELD_DISTANCE or not normal.length_squared:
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
            if min(first_altitude, second_altitude) < _WELD_DISTANCE:
                continue
            rotated = bmesh.ops.rotate_edges(bm, edges=[edge], use_ccw=False)['edges']
            if rotated:
                for triangle in rotated[0].link_faces:
                    triangle[source] = source_index
                break


def _mesh_faces(mesh, label, allowed_sources):
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        source = bm.faces.layers.int.get(_SOURCE_FACE)
        if source is None:
            raise ExportCancelled(f'{label}: Boolean lost its source face data')
        # Cut polygons can have several nearly collinear boundary vertices.
        # Beauty triangulation can avoid slivers without moving the boundary.
        bmesh.ops.triangulate(bm, faces=list(bm.faces), quad_method='BEAUTY', ngon_method='BEAUTY')
        _retriangulate_slivers(bm, source)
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
        if altitude < _WELD_DISTANCE:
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


def _subtract_instances(shell, solids, allowed_sources, context):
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
        for index, (label, solid, reverse, _) in enumerate(solids):
            _raise_if_cancel_requested()
            indices = {source for source, _ in solid}
            allowed_sources.update(indices)
            if index in nested:
                continue
            prop_mesh.clear_geometry()
            _mesh_from_faces(prop_mesh, solid, reverse)
            context.view_layer.update()
            depsgraph = context.evaluated_depsgraph_get()
            result = bpy.data.meshes.new_from_object(room.evaluated_get(depsgraph),
                                                     preserve_all_data_layers=True, depsgraph=depsgraph)
            meshes.add(result)
            baked = _mesh_faces(result, label, allowed_sources)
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
            _check_shell(baked, f'{label}, stitched shell')
            _check_tool_weld(baked, sources, solid, label)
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


def _surface_tree(triangles):
    points = {}
    polygons = [tuple(points.setdefault(point, len(points)) for point in triangle)
                for triangle in triangles]
    return BVHTree.FromPolygons(list(points), polygons, all_triangles=True, epsilon=_SEAM_TOLERANCE)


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


def _clip_proxy_faces(faces, proxy_faces, shell, label):
    """Clip detached collision and render surfaces to the playable side of the BSP."""
    if not shell:
        raise ExportCancelled(f'{label}: instance collision proxies require sealing structure surfaces')

    shell_triangles = [triangle for _, triangle in shell]
    shell_tree = _surface_tree(shell_triangles)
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

        for polygon in polygons:
            center = sum(polygon, Vector((0, 0, 0))) / len(polygon)
            if shell_tree.find_nearest(center, max(_SEAM_TOLERANCE, inset - _SEAM_TOLERANCE))[0] is not None:
                continue
            # The shell winds into the playable space. The first intersection
            # of a ray from an interior point must face back toward the ray.
            _, normal, _, _ = shell_tree.ray_cast(center, ray)
            if normal is None or normal.dot(ray) >= 0:
                continue

            a, *rest = tuple(_tool_point(point) for point in polygon)
            for b, c in zip(rest, rest[1:]):
                if (Vector(b) - Vector(a)).cross(Vector(c) - Vector(a)).length_squared:
                    clipped.append((index, (a, b, c)))
    return clipped


def bake_instances(asset, placements, context, *, proxy_faces=None):
    """Stitch sealing instances and add detached render and collision surfaces."""
    bsp_label = f'BSP [{asset.name}]'
    triangles = asset.triangles
    vertices = list(asset.vertices)
    sealing = [_seals_bsp(material.name) for material in asset.materials]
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

    open_instances = []
    solids = []
    flipped_instances = set()
    for name, indices in placements:
        _raise_if_cancel_requested()
        label = f'{bsp_label}, instanced geometry [{name}]'
        placement = [faces[index] for index in indices]
        boundary, volume = _inspect_surface(placement, label)
        if boundary:
            open_instances.append((label, placement, boundary))
        else:
            if not volume:
                raise ExportCancelled(f'{label}: surfaces must enclose a volume')
            solids.append((label, placement, volume < 0, abs(volume)))
            if volume < 0:
                flipped_instances.update(indices)

    if open_instances:
        boundary, _ = _inspect_surface(shell, f'{bsp_label}, structure')
        shell, flipped, volume = _stitch_open_instances(shell, boundary, open_instances, bsp_label)
        flipped_instances.update(flipped)
    elif placements:
        volume = _check_shell(shell, f'{bsp_label}, structure')
    if placements and volume > 0:
        raise ExportCancelled(f'{bsp_label}: Structure faces must point into the playable volume')

    allowed_sources = {index for index, _ in shell}
    baked = _subtract_instances(shell, solids, allowed_sources, context) if solids else shell
    if proxy_faces:
        clipped = _clip_proxy_faces(faces, proxy_faces, baked, bsp_label)
        baked = [*baked, *clipped]
        allowed_sources.update(proxy_faces)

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
                        vertices[vertex_index] = replace(vertices[vertex_index], position=position)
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
        for result in replacement_faces.get(index, () if index in allowed_sources else (triangle,)):
            indices = tuple(remap.setdefault(vertex, len(remap)) for vertex in result.vertices)
            output.append(replace(result, vertices=indices))
    asset.vertices = [vertices[index] for index in remap]
    asset.triangles = output
