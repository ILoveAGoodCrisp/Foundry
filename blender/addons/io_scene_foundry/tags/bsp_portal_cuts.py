"""Undo the splits Tool's portal clipping leaves in imported structure and water.

Tool clips structure and water triangles against every cluster portal, so an
imported BSP carries a line of extra vertices along each portal plane, with
fans of triangles hanging off it. Water is also stored per cluster, so one
authored water surface imports as several objects meeting along the portals.

The clip does not change the surfaces: each cut vertex lies on a straight
original edge, or inside an original face, and its corner data is interpolated
from the original corners. Tool clips along the whole portal plane, past the
stored portal outline, so any vertex on a portal plane is a candidate.

A candidate is removed in one of two ways, and only when the result keeps the
surface, its UVs and its normals within the clearances below:

* Merge: the faces on each side of the vertex form flat sheets with the same
  face data whose corner data fits one linear map. The sheets are merged and
  re-triangulated, and the vertex is dropped from the straight edge it split.
* Collapse: Tool re-triangulated the original triangles around the cut, so
  no single map fits. Collapsing the vertex onto the right end of the edge it
  split rebuilds those triangles; the result is measured before it is kept.

Tool clips the exported geometry along the same portals again.
"""
import math

import bmesh
import numpy as np
from mathutils import Matrix, Vector

from .. import utils
from .collision_outline import _authored_face_layers, _save_corner_normals, _write_corner_data


# World units: a cut vertex to its portal plane, and to the edge it split.
PLANE_CLEARANCE = .001
# World units: how far a merged or collapsed surface may move.
FLAT_CLEARANCE = .00025
# Corner values other than normals, per component.
UV_CLEARANCE = 1e-4
# Degrees. Shading renormalizes interpolated normals, so only direction matters.
# Tool's own normal at a cut can sit just over half a degree off the edge.
NORMAL_CLEARANCE = .75

STRUCTURE = '_connected_geometry_mesh_type_structure'
WATER = '_connected_geometry_mesh_type_water_surface'
WATER_SETTINGS = ('water_type', 'water_volume_depth', 'water_volume_direction', 'water_volume_angle',
                  'water_volume_flow_direction', 'water_volume_flow_velocity',
                  'water_volume_fog_color', 'water_volume_fog_murkiness')

# Barycentric points at which a collapse is compared with the faces it replaces.
_SAMPLE_WEIGHTS = np.array(((1 / 3, 1 / 3, 1 / 3), (.6, .2, .2), (.2, .6, .2), (.2, .2, .6),
                            (.45, .45, .1), (.45, .1, .45), (.1, .45, .45)))


def _portal_plane(points, margin):
    """Return (normal, distance) for a flat portal fragment, or None."""
    if len(points) < 3:
        return None
    normal = Vector()
    for index, point in enumerate(points):
        normal += point.cross(points[(index + 1) % len(points)])
    if normal.length <= 1e-12:
        return None
    normal.normalize()
    # Fan triangulations of nearly collinear fragments give a poor normal.
    # Every portal point must lie on the plane they define.
    distance = sum(normal.dot(point) for point in points) / len(points)
    if any(abs(normal.dot(point) - distance) > margin for point in points):
        return None
    return normal, distance


def _on_portal(co, plane, tolerance):
    """Whether a point lies on a portal plane, anywhere along it."""
    normal, distance = plane
    return abs(normal.dot(co) - distance) <= tolerance


def _portal_points(portals, scale, rotation):
    return [[rotation @ (Vector(point) * scale) for point in portal.vertices] for portal in portals]


def _local_planes(points, matrix, tolerance):
    """Distinct portal planes in a mesh's local space."""
    planes = []
    for fragment in points:
        plane = _portal_plane([matrix @ point for point in fragment], tolerance)
        if plane is None:
            continue
        normal, distance = plane
        if not any(abs(normal.dot(known)) >= 1 - 1e-6
                   and abs(distance - normal.dot(known) * known_distance) <= tolerance
                   for known, known_distance in planes):
            planes.append(plane)
    return planes


def _maps_texture(bm, layer):
    """Whether a UV map varies across any face.

    A map with one value per face maps no texture. Reach stores water paint
    coordinates for a whole section, so the world part of a cluster with water
    carries a placeholder map of zeros that clusters without water lack; after
    the cluster merge it changes value at their portals. Such a map does not
    decide whether a cut can go. Every corner keeps its imported value.
    """
    for face in bm.faces:
        first = face.loops[0][layer].uv
        if any((loop[layer].uv - first).length_squared > 0 for loop in face.loops):
            return True
    return False


def _corner_layers(bm):
    """Corner data a removed corner must be reproduced from: (numeric, exact)."""
    numeric, exact = [], []
    layers = bm.loops.layers
    for layer in layers.uv.values():
        if _maps_texture(bm, layer):
            numeric.append((layer, lambda loop, layer=layer: tuple(loop[layer].uv)))
    for group in (layers.float_color, layers.color, layers.float_vector):
        for layer in group.values():
            numeric.append((layer, lambda loop, layer=layer: tuple(loop[layer])))
    for layer in layers.float.values():
        numeric.append((layer, lambda loop, layer=layer: (loop[layer],)))
    for group in (layers.int, layers.bool, layers.string):
        exact.extend(group.values())
    return numeric, exact


def _edge_layers(bm):
    edges = bm.edges.layers
    return [layer for group in (edges.int, edges.float, edges.bool) for layer in group.values()]


def _dissolve_mesh_cuts(mesh, planes, scale):
    """Remove the cut vertices of one mesh that can go unnoticed. Return the count."""
    tolerance = PLANE_CLEARANCE * scale
    flat_tolerance = FLAT_CLEARANCE * scale
    normal_cosine = math.cos(math.radians(NORMAL_CLEARANCE))
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        normal_attribute = _save_corner_normals(bm, mesh)
        numeric, exact = _corner_layers(bm)
        face_layers = _authored_face_layers(bm)
        edge_layers = _edge_layers(bm)

        def face_key(face):
            return (face.material_index, face.smooth, *(face[layer] for layer in face_layers))

        def edge_key(edge):
            return (edge.smooth, edge.seam, *(edge[layer] for layer in edge_layers))

        def fits(layer, expected, actual):
            """Compare corner values: normals by direction, others per component."""
            expected = np.atleast_2d(np.asarray(expected, dtype=np.float64))
            actual = np.atleast_2d(np.asarray(actual, dtype=np.float64))
            if layer.name == normal_attribute:
                lengths = np.linalg.norm(expected, axis=1) * np.linalg.norm(actual, axis=1)
                if np.any(lengths <= 0):
                    return False
                return bool(np.all((expected * actual).sum(axis=1) / lengths >= normal_cosine))
            return bool(np.abs(expected - actual).max() <= UV_CLEARANCE)

        def straight(vert, a, b):
            """Whether a vertex lies inside the straight segment between two others."""
            da, db = a.co - vert.co, b.co - vert.co
            if da.length <= 0 or db.length <= 0 or da.dot(db) >= 0:
                return False
            return da.cross(db).length / (da - db).length <= tolerance

        def straight_pairs(vert, edges):
            """Pairs of edges through a vertex that continue one straight edge."""
            for index, first in enumerate(edges):
                for second in edges[index + 1:]:
                    if straight(vert, first.other_vert(vert), second.other_vert(vert)):
                        yield first, second

        # Merge: flat sheets around the vertex whose data fits one map.

        def coplanar(a, b, edge):
            """Whether two faces sharing an edge lie in one plane.

            Compiled cut corners are rounded, so a sliver piece of a clipped
            triangle can tilt by tenths of a degree. Measure the distance its
            corners sit off the larger face's plane instead of the angle.
            """
            if a.normal.dot(b.normal) <= 0:
                return False
            large, small = (a, b) if a.calc_area() >= b.calc_area() else (b, a)
            origin = edge.verts[0].co
            return all(abs(large.normal.dot(vert.co - origin)) <= flat_tolerance
                       for vert in small.verts if vert not in edge.verts)

        def soft(edge):
            """Whether the two faces of an edge may become one face."""
            if len(edge.link_faces) != 2 or not edge.smooth or edge.seam:
                return False
            # Sharp and freestyle edge marks are authored boundaries.
            if any(edge[layer] for layer in edge_layers if isinstance(edge[layer], bool)):
                return False
            a, b = edge.link_faces
            if face_key(a) != face_key(b) or not coplanar(a, b, edge):
                return False
            # Corners at the shared vertices must agree, otherwise the edge is a data seam.
            for vert in edge.verts:
                la = next(loop for loop in a.loops if loop.vert == vert)
                lb = next(loop for loop in b.loops if loop.vert == vert)
                if any(la[layer] != lb[layer] for layer in exact):
                    return False
                if not all(fits(layer, read(la), read(lb)) for layer, read in numeric):
                    return False
            return True

        def affine(faces, skip=None):
            """Whether every corner value of a flat sheet fits one affine map.

            Normals of *skip* are left out: that vertex goes, and its normal
            is checked against the edge it lies on instead.
            """
            loops = [loop for face in faces for loop in face.loops]
            normal = faces[0].normal
            tangent = normal.orthogonal().normalized()
            bitangent = normal.cross(tangent)
            origin = loops[0].vert.co

            def fit(layer, read, used):
                if len({loop.vert for loop in used}) <= 3:
                    return True
                design = np.array([((loop.vert.co - origin).dot(tangent),
                                    (loop.vert.co - origin).dot(bitangent), 1.) for loop in used])
                design[:, :2] /= np.abs(design[:, :2]).max() or 1.
                values = np.array([read(loop) for loop in used], dtype=np.float64)
                coefficients, *_ = np.linalg.lstsq(design, values, rcond=None)
                return fits(layer, design @ coefficients, values)

            kept = [loop for loop in loops if loop.vert != skip]
            if not all(fit(layer, read, kept if layer.name == normal_attribute else loops)
                       for layer, read in numeric):
                return False
            return all(len({loop[layer] for loop in loops}) <= 1 for layer in exact)

        def sheets(vert, split=()):
            """Group the faces around a vertex into flat, data-continuous sheets.

            Edges in *split* separate sheets even where they are soft.
            Return the sheets and the edges between them.
            """
            parent = {face: face for face in vert.link_faces}

            def root(face):
                while parent[face] != face:
                    parent[face] = parent[parent[face]]
                    face = parent[face]
                return face

            hard = []
            for edge in vert.link_edges:
                if edge not in split and soft(edge):
                    a, b = edge.link_faces
                    parent[root(a)] = root(b)
                else:
                    hard.append(edge)
            groups = {}
            for face in vert.link_faces:
                groups.setdefault(root(face), []).append(face)
            return list(groups.values()), hard

        def on_edge_normal(vert, a, b, faces):
            """Whether a vertex's normal in a sheet is the edge's interpolated normal."""
            if normal_attribute is None:
                return True
            layer = bm.loops.layers.float_vector[normal_attribute]
            ends = {}
            for face in faces:
                for loop in face.loops:
                    if loop.vert in (a, b) and vert in (loop.link_loop_next.vert, loop.link_loop_prev.vert):
                        ends[loop.vert] = Vector(loop[layer])
            if len(ends) != 2:
                return False
            expected = ends[a].lerp(ends[b], (vert.co - a.co).length / (b.co - a.co).length)
            return all(fits(layer, expected, Vector(loop[layer]))
                       for loop in vert.link_loops if loop.face in faces)

        def mergeable(groups, hard):
            """Return the sheets to merge if the vertex can go, otherwise None."""
            if len(hard) not in (0, 2) or len(groups) > 2:
                return None
            if len(hard) == 2:
                vert = next(v for v in hard[0].verts if v in hard[1].verts)
                a, b = hard[0].other_vert(vert), hard[1].other_vert(vert)
                if not straight(vert, a, b) or edge_key(hard[0]) != edge_key(hard[1]):
                    return None
                # A smooth fan with the vertex never fits one linear normal map
                # exactly, as normals are renormalized after interpolation.
                # Without it, the normal there comes from the edge a-b; compare
                # with that, and require the remaining corners to fit one map.
                if all(affine(faces, skip=vert) and on_edge_normal(vert, a, b, faces) for faces in groups):
                    return groups
                return None
            if len(groups) == 1 and affine(groups[0]):
                return groups
            return None

        def merge_plan(vert):
            """The sheets whose merge removes the vertex, or None."""
            edges, faces = list(vert.link_edges), vert.link_faces
            if not faces or any(len(edge.link_faces) > 2 for edge in edges):
                return None
            # A single fan: closed around the vertex or open between two borders.
            borders = sum(1 for edge in edges if len(edge.link_faces) == 1)
            if (borders, len(edges) - len(faces)) not in ((0, 0), (2, 1)):
                return None
            groups, hard = sheets(vert)
            if not hard and len(groups) == 1:
                # Inside one flat sheet, a cut vertex still lies on the original
                # edge it split. Rebuild the triangles on either side of that edge
                # separately: their corner data fits exactly, unlike the data of
                # a whole smooth-shaded fan, which only fits one map approximately.
                for pair in straight_pairs(vert, edges):
                    found = mergeable(*sheets(vert, pair))
                    if found is not None:
                        return found
            return mergeable(groups, hard)

        def merge(vert, groups):
            """Merge each sheet into one face and drop the vertex. Return the new faces."""
            made = []
            for faces in groups:
                if len(faces) > 1:
                    region = bmesh.ops.dissolve_faces(bm, faces=faces, use_verts=False)['region']
                    for face in region:
                        face.normal_update()
                    made.extend(region)
                else:
                    made.extend(faces)
            if vert.is_valid:
                if len(vert.link_edges) == 2:
                    # Join the two straight edges only. vert_dissolve would also
                    # join the faces on either side, which need not be coplanar.
                    bmesh.utils.vert_collapse_edge(vert, vert.link_edges[0])
                elif not vert.link_edges:
                    bm.verts.remove(vert)
            return [face for face in made if face.is_valid]

        # Collapse: rebuild the original triangles around the edge the vertex split.

        def collapse_plan(vert, target, line):
            """The faces removed and kept when a vertex collapses onto target.

            Each kept face's corner at the vertex takes target's corner data
            from the removed face on its side of the split edge. Return None
            unless this is a valid edge collapse of an interior triangle fan.
            """
            faces = list(vert.link_faces)
            removed = [face for face in faces if target in face.verts]
            if len(removed) != 2:
                return None
            opposite = {next(x for x in face.verts if x not in (vert, target)) for face in removed}
            around = {edge.other_vert(vert) for edge in vert.link_edges}
            # Link condition: the collapse must not fold a face onto another.
            if around & {edge.other_vert(target) for edge in target.link_edges} != opposite:
                return None
            a, b = line
            direction = b.co - a.co
            reference = sum((face.normal for face in faces), Vector())

            def side(face):
                return (face.calc_center_median() - a.co).cross(direction).dot(reference) > 0

            # A sliver made of the split edge's own three points fills a
            # T-junction Tool left on the other side. It has no area and no
            # side, so it is neither measured nor a source; the weld drops it.
            covered = [face for face in removed if set(face.verts) != {vert, a, b}]
            sources = {side(face): next(loop for loop in face.loops if loop.vert == target) for face in covered}
            kept = [face for face in faces if face not in removed]
            if len(sources) != len(covered) or any(side(face) not in sources for face in kept):
                return None
            return covered, [(face, sources[side(face)]) for face in kept]

        def collapse_fits(vert, target, removed, kept):
            """Whether a collapse keeps position, UVs and normals within the clearances."""

            def corner(point, loop):
                return np.array(point), [np.asarray(read(loop), np.float64) for _, read in numeric]

            def area(corners):
                return np.linalg.norm(np.cross(corners[1][0] - corners[0][0], corners[2][0] - corners[0][0])) / 2

            old = [[corner(loop.vert.co, loop) for loop in face.loops]
                   for face in removed + [face for face, _ in kept]]
            new = []
            for face, source in kept:
                corners = [corner(target.co, source) if loop.vert == vert else corner(loop.vert.co, loop)
                           for loop in face.loops]
                normal = np.cross(corners[1][0] - corners[0][0], corners[2][0] - corners[0][0])
                if normal @ np.array(face.normal) <= 0:
                    return False
                new.append((corners, normal / np.linalg.norm(normal)))
            # The kept faces must cover exactly the area of the fan, unfolded.
            old_area = sum(area(corners) for corners in old)
            if abs(old_area - sum(area(corners) for corners, _ in new)) > max(old_area * 1e-5, flat_tolerance ** 2):
                return False
            for corners in old:
                points = _SAMPLE_WEIGHTS @ np.array([point for point, _ in corners])
                for weights, point in zip(_SAMPLE_WEIGHTS, points):
                    for other, normal in new:
                        origin = other[0][0]
                        if abs((point - origin) @ normal) > flat_tolerance:
                            continue
                        edges = np.array([other[1][0] - origin, other[2][0] - origin]).T
                        local, *_ = np.linalg.lstsq(edges, point - origin, rcond=None)
                        found = np.array((1 - local.sum(), *local))
                        if found.min() >= -1e-6:
                            break
                    else:
                        return False
                    for index, (layer, _) in enumerate(numeric):
                        before = weights @ np.array([values[index] for _, values in corners])
                        after = found @ np.array([values[index] for _, values in other])
                        if not fits(layer, after, before):
                            return False
            return True

        def collapse(vert):
            """Collapse a vertex onto an end of the edge it split. Return whether it went."""
            edges, faces = list(vert.link_edges), list(vert.link_faces)
            if (len(edges) != len(faces) or any(len(face.verts) != 3 for face in faces)
                    or any(len(edge.link_faces) != 2 for edge in edges)
                    or len({face_key(face) for face in faces}) != 1):
                return False
            for first, second in straight_pairs(vert, edges):
                a, b = first.other_vert(vert), second.other_vert(vert)
                for target in (a, b):
                    plan = collapse_plan(vert, target, (a, b))
                    if plan is None or not collapse_fits(vert, target, *plan):
                        continue
                    for face, source in plan[1]:
                        next(loop for loop in face.loops if loop.vert == vert).copy_from(source)
                    bmesh.ops.weld_verts(bm, targetmap={vert: target})
                    for face in target.link_faces:
                        face.normal_update()
                    return True
            return False

        def sweep(candidates):
            """Try every candidate until a pass removes none.

            Return the remaining candidates, how many went, and the merged
            faces that still need triangulating.
            """
            removed, made = 0, []
            while True:
                remaining = []
                for vert in candidates:
                    if not vert.is_valid:
                        continue
                    groups = merge_plan(vert)
                    if groups is not None:
                        made.extend(merge(vert, groups))
                    else:
                        collapse(vert)
                    if vert.is_valid:
                        remaining.append(vert)
                    else:
                        removed += 1
                if len(remaining) == len(candidates):
                    return remaining, removed, made
                candidates = remaining

        candidates = [vert for vert in bm.verts if any(_on_portal(vert.co, plane, tolerance) for plane in planes)]
        removed = 0
        # A removal can make a neighbour removable. Collapses need triangle fans,
        # so triangulate merged faces between rounds and sweep again.
        while candidates:
            candidates, count, made = sweep(candidates)
            removed += count
            ngons = [face for face in set(made) if face.is_valid and len(face.verts) > 3]
            if ngons:
                bmesh.ops.triangulate(bm, faces=ngons, quad_method='BEAUTY', ngon_method='BEAUTY')
            if not count or not ngons:
                break
        if removed:
            _write_corner_data(bm, mesh, normal_attribute)
        return removed
    finally:
        bm.free()


def rejoin_portal_split_water(objects, portals, scale, rotation):
    """Join water objects that portals split apart. Return the objects and joins.

    Each cluster's water becomes its own object on import. Pieces are joined
    only where their open edges meet on a portal plane and their water
    settings match, so separate water bodies stay separate. The caller's
    exact weld then reconnects the shared portal edge.
    """
    water = [ob for ob in objects if ob.type == 'MESH' and ob.data.nwo.mesh_type == WATER and ob.data.polygons]
    if len(water) < 2 or not portals:
        return objects, 0
    tolerance = PLANE_CLEARANCE * scale
    planes = _local_planes(_portal_points(portals, scale, rotation), Matrix.Identity(4), tolerance)

    def settings(ob):
        return (tuple(map(tuple, ob.matrix_world)), tuple(
            tuple(value) if hasattr(value, '__len__') else value
            for value in (getattr(ob.nwo, name) for name in WATER_SETTINGS)))

    def seam_corners(ob):
        """World positions, on a grid, of open-edge corners on a portal plane."""
        corners = set()
        bm = bmesh.new()
        try:
            bm.from_mesh(ob.data)
            for edge in bm.edges:
                if len(edge.link_faces) != 1:
                    continue
                for vert in edge.verts:
                    co = ob.matrix_world @ vert.co
                    if any(_on_portal(co, plane, tolerance) for plane in planes):
                        corners.add(tuple(round(value / tolerance) for value in co))
        finally:
            bm.free()
        return corners

    corners = {ob: seam_corners(ob) for ob in water}
    parent = {ob: ob for ob in water}

    def root(ob):
        while parent[ob] != ob:
            parent[ob] = parent[parent[ob]]
            ob = parent[ob]
        return ob

    for index, first in enumerate(water):
        for second in water[index + 1:]:
            # One shared corner is a touch; a shared portal edge has two.
            if settings(first) == settings(second) and len(corners[first] & corners[second]) >= 2:
                parent[root(first)] = root(second)
    groups = {}
    for ob in water:
        groups.setdefault(root(ob), []).append(ob)
    merged = set()
    joins = 0
    for group in groups.values():
        if len(group) < 2:
            continue
        group.sort(key=lambda ob: len(ob.data.polygons), reverse=True)
        merged.update(id(ob) for ob in group[1:])
        utils.join_objects(group, cleanup_geometry=False, preserve_special_faces=True)
        if group[0].data.materials and group[0].data.materials[0] is not None:
            # Match the importer's naming of a cluster's water object.
            group[0].name = group[0].data.materials[0].name
        joins += len(group) - 1
    return [ob for ob in objects if id(ob) not in merged], joins


def dissolve_portal_cuts(objects, portals, scale, rotation):
    """Remove portal clip vertices from structure and water. Return the count."""
    tolerance = PLANE_CLEARANCE * scale
    points = _portal_points(portals, scale, rotation)
    meshes = {}
    for ob in objects:
        if ob.type == 'MESH' and ob.data.nwo.mesh_type in {STRUCTURE, WATER}:
            meshes.setdefault(ob.data, ob.matrix_world.inverted())
    removed = 0
    for mesh, matrix in meshes.items():
        if not mesh.polygons:
            continue
        planes = _local_planes(points, matrix, tolerance)
        if planes:
            removed += _dissolve_mesh_cuts(mesh, planes, scale)
    return removed
