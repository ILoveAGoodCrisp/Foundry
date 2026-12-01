"""Editable precision defaults for compiled-native H3/ODST/Reach BSP geometry."""
from collections import Counter, defaultdict
import numpy as np
from mathutils import Vector

from .. import utils, face_attributes


MAX_STRIP_WIDTH = .05  # world units; about 15 cm
MIN_STRIP_ASPECT = 32


def _strip_dimensions(mesh, faces, units_per_world):
    edges = Counter(tuple(sorted((a, b))) for i in faces
                    for a, b in zip(mesh.polygons[i].vertices,
                                    (*mesh.polygons[i].vertices[1:], mesh.polygons[i].vertices[0])))
    if any(count > 2 for count in edges.values()):
        return None
    boundary = [edge for edge, count in edges.items() if count == 1]
    neighbours = defaultdict(list)
    for a, b in boundary:
        neighbours[a].append(b)
        neighbours[b].append(a)
    if len(neighbours) < 4 or any(len(values) != 2 for values in neighbours.values()):
        return None
    loop = [min(neighbours)]
    previous, current = None, loop[0]
    while True:
        following = next(v for v in neighbours[current] if v != previous)
        if following == loop[0]:
            break
        if following in loop:
            return None
        loop.append(following)
        previous, current = current, following
    if len(loop) != len(neighbours):  # holes or disconnected outlines
        return None
    points = np.asarray([mesh.vertices[i].co[:] for i in loop], dtype=np.float64) / units_per_world
    if not np.isfinite(points).all():
        return None
    epsilon = max(float(np.max(np.abs(points))) * (2.0 ** -23) * 4, 1e-9)
    # Compiled clipping may insert collinear points on the four outside edges.
    while len(points) > 4:
        a, b = np.roll(points, 1, axis=0), np.roll(points, -1, axis=0)
        delta = b-a
        squared = np.einsum('ij,ij->i', delta, delta)
        fraction = np.divide(np.einsum('ij,ij->i', points-a, delta), squared,
                             out=np.full(len(points), -1.), where=squared > 0)
        redundant = ((fraction > 0) & (fraction < 1)
                     & (np.linalg.norm(points-a-fraction[:, None]*delta, axis=1) <= epsilon))
        if not redundant.any() or len(points)-int(redundant.sum()) < 4:
            return None
        points = points[~redundant]
    if len(points) != 4:
        return None
    directions = np.roll(points, -1, axis=0)-points
    lengths = np.linalg.norm(directions, axis=1)
    if np.any(lengths <= epsilon):
        return None
    unit = directions/lengths[:, None]
    parallel = np.cos(np.radians(.5))
    if unit[0] @ unit[2] > -parallel or unit[1] @ unit[3] > -parallel:
        return None
    if any(abs(unit[i] @ unit[(i+1) % 4]) > np.sin(np.radians(.5)) for i in range(4)):
        return None
    width, length = float(min(lengths)), float(max(lengths))
    if width > MAX_STRIP_WIDTH or length < width*MIN_STRIP_ASPECT or epsilon > width*.01:
        return None
    normal = np.cross(unit[0], unit[1])
    normal /= np.linalg.norm(normal)
    all_vertices = {v for i in faces for v in mesh.polygons[i].vertices}
    positions = np.asarray([mesh.vertices[i].co[:] for i in all_vertices], dtype=np.float64) / units_per_world
    if not np.isfinite(positions).all():
        return None
    if np.max(np.abs((positions-points[0]) @ normal)) > max(epsilon*2, width*1e-4):
        return None
    return width, length


def thin_strip_faces(mesh, units_per_world=100):
    """Find narrow rectangular physical render patches, without moving them.

    Native surface ownership keeps neighbouring coplanar steps/walls out of a strip.
    Unknown ownership, special surfaces, nonmanifold patches and ambiguous
    outlines stay on the ordinary import-default path. These dimensions are
    a compatibility guard, not an inference of an authored Precise flag.
    """
    result = np.zeros(len(mesh.polygons), dtype=bool)
    provenance = mesh.attributes.get('.foundry_collision_plane')
    ownership = mesh.attributes.get('.foundry_collision_surface')
    if provenance is None or ownership is None or units_per_world <= 0:
        return result
    planes = np.empty(len(mesh.polygons), dtype=np.int32)
    provenance.data.foreach_get('value', planes)
    surfaces = np.empty(len(mesh.polygons), dtype=np.int32)
    ownership.data.foreach_get('value', surfaces)
    eligible = (planes >= 0) & (surfaces >= 0)
    for prop in mesh.nwo.face_props:
        if (prop.type == 'face_mode' and prop.face_mode not in {'normal', 'render_only'}
                or prop.type == 'face_sides' and prop.two_sided):
            eligible &= ~face_attributes.mask(mesh, prop)
    parent = list(range(len(mesh.polygons)))
    def root(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index
    edges = defaultdict(list)
    for face in mesh.polygons:
        if not eligible[face.index]:
            continue
        material = mesh.materials[face.material_index] if mesh.materials else None
        if material is not None and material.name.startswith('+'):
            continue
        key = (int(surfaces[face.index]), int(planes[face.index]), face.material_index, face.use_smooth)
        for a, b in zip(face.vertices, (*face.vertices[1:], face.vertices[0])):
            edges[key, min(a, b), max(a, b)].append(face.index)
    for values in edges.values():
        if len(values) == 2:
            a, b = map(root, values)
            parent[b] = a
    patches = defaultdict(list)
    active = {face for values in edges.values() for face in values}
    for index in active:
        patches[root(index)].append(index)
    for faces in patches.values():
        if _strip_dimensions(mesh, faces, units_per_world) is not None:
            result[faces] = True
    return result


def guard_compiled_thin_strips(mesh, units_per_world=100):
    """Keep ordinary processing on guarded strips; explicit choices win."""
    mask = thin_strip_faces(mesh, units_per_world)
    for prop in mesh.nwo.face_props:
        if prop.type == 'precise_position':
            mask &= ~face_attributes.mask(mesh, prop)
    if mask.any():
        utils.add_face_prop(mesh, 'precise_position', mask).precise_position = False
        utils.calc_face_prop_counts(mesh)
    return int(mask.sum())


def guard_narrow_seam_contacts(structure, seams, units_per_world):
    """Use Tool's ordinary position processing at narrow, closed seam contacts."""
    from .bsp_collision_recovery import _collision_face_masks

    if not structure or not seams:
        return 0

    def solid_faces(ob):
        mesh = ob.data
        physical, two_sided = _collision_face_masks(mesh)
        points = [tuple(ob.matrix_world @ vertex.co) for vertex in mesh.vertices]
        return {face.index: tuple(points[i] for i in face.vertices) for face in mesh.polygons
                if physical[face.index] and not two_sided[face.index]}

    def edges(points):
        return [tuple(sorted((a, b))) for a, b in zip(points, (*points[1:], points[0])) if a != b]

    def narrow(points, limit):
        if len(points) != 3:
            return False
        a, b, c = map(Vector, points)
        length = max((a - b).length, (b - c).length, (c - a).length)
        return length > 0 and (b - a).cross(c - a).length / length <= min(limit, length * 0.01)

    seam_faces = [points for ob in seams for points in solid_faces(ob).values()]
    uses = defaultdict(list)
    for index, points in enumerate(seam_faces):
        for edge in edges(points):
            uses[edge].append(index)

    width = 0.001 * units_per_world

    def length(edge):
        return (Vector(edge[0]) - Vector(edge[1])).length

    def contact_pairs(index, sides):
        # Two narrow seam triangles can meet the world along consecutive short
        # edges while their longer sides are covered by the rest of the seam.
        short, *long_sides = sorted(sides, key=length)
        longest = length(long_sides[-1])
        if len(uses[short]) != 1 or length(short) > longest * 0.01:
            return
        a, b, c = map(Vector, seam_faces[index])
        normal = (b - a).cross(c - a).normalized()
        for shared in long_sides:
            if len(uses[shared]) != 2:
                continue
            other = next(face for face in uses[shared] if face != index)
            neighbour = seam_faces[other]
            if len(neighbour) != 3 or any(abs((Vector(p) - a).dot(normal)) > width for p in neighbour):
                continue
            neighbour_sides = edges(neighbour)
            other_short = min(neighbour_sides, key=length)
            if other_short == shared or len(uses[other_short]) != 1 or length(other_short) > longest * 0.04:
                continue
            corners = set(short) | set(other_short)
            if len(corners) != 3 or len(set(seam_faces[index]) | set(neighbour)) != 4:
                continue
            supported = (set(sides) | set(neighbour_sides)) - {short, other_short}
            if len(supported) == 3 and all(len(uses[side]) == 2 for side in supported):
                yield {short, other_short}, corners, supported

    patches = []
    for index, points in enumerate(seam_faces):
        if not narrow(points, width):
            continue
        sides = edges(points)
        if len(sides) != 3:
            continue
        patches.extend(contact_pairs(index, sides))
        internal = [side for side in sides if len(uses[side]) != 1]
        if len(internal) != 1 or len(uses[internal[0]]) != 2:
            continue
        other = next(neighbour for neighbour in uses[internal[0]] if neighbour != index)
        neighbour = seam_faces[other]
        if not narrow(neighbour, width * 2):
            continue
        outline = {side for side in (*sides, *edges(neighbour)) if len(uses[side]) == 1}
        corners = set(points) | set(neighbour)
        if len(outline) == 3 and len(corners) == 4:
            patches.append((outline, corners, ()))
    if not patches:
        return 0

    outline_edges = {side for outline, _, supported in patches for side in (*outline, *supported)}
    outline_points = {point for edge in outline_edges for point in edge}
    world_faces = {ob: solid_faces(ob) for ob in structure}
    contacts = Counter(side for faces in world_faces.values() for points in faces.values()
                       if len(outline_points.intersection(points)) >= 2
                       for side in edges(points) if side in outline_edges)
    guarded_points = {point for outline, corners, supported in patches
                      if all(contacts[side] == 1 for side in outline) and not any(contacts[side] for side in supported)
                      for point in corners}
    if not guarded_points:
        return 0

    guarded = 0
    for ob, faces in world_faces.items():
        mesh = ob.data
        mask = np.zeros(len(mesh.polygons), dtype=bool)
        for index, points in faces.items():
            mask[index] = bool(guarded_points.intersection(points))
        for prop in mesh.nwo.face_props:
            if prop.type == 'precise_position':
                mask &= ~face_attributes.mask(mesh, prop)
        if mask.any():
            utils.add_face_prop(mesh, 'precise_position', mask).precise_position = False
            utils.calc_face_prop_counts(mesh)
            guarded += int(mask.sum())
    return guarded


def mark_compiled_world_precise(objects, game, units_per_world=100):
    """Set the editable default only on uncovered world and portal faces.

    The compiled BSP does not retain the source material's Precise flag.
    Vertex proximity is not a substitute: compiled splits and intersections
    also produce close positions. Preserve explicit face choices, including the
    standard-processing choice made by the import-time strip guard.
    The caller supplies world/portal objects, excluding instance definitions.
    Portals need the same default as the structure they meet; their optimizer
    otherwise moves boundaries away from the preserved world geometry.
    """
    if game not in {'halo3', 'halo3odst', 'reach'}:
        return
    meshes = {ob.data for ob in objects if ob.type == 'MESH' and ob.data.nwo.mesh_type in {
        '_connected_geometry_mesh_type_structure', '_connected_geometry_mesh_type_collision',
        '_connected_geometry_mesh_type_portal'}}
    for mesh in meshes:
        uncovered = np.ones(len(mesh.polygons), dtype=bool)
        for prop in mesh.nwo.face_props:
            if prop.type == 'precise_position':
                uncovered &= ~face_attributes.mask(mesh, prop)
        if game == 'reach' and mesh.nwo.mesh_type == '_connected_geometry_mesh_type_structure':
            sky_slots = {i for i, mat in enumerate(mesh.materials) if mat is not None and mat.name.startswith('+sky')}
            if sky_slots:
                from .bsp_collision_recovery import _collision_face_masks

                # Keep Tool's ordinary plane fitting on large sky closures.
                # Precise clipping of these surfaces can destabilize Reach's
                # plane solver. Small sky contacts retain the usual default.
                solid, _ = _collision_face_masks(mesh)
                minimum_area = 100 * units_per_world ** 2
                for face in mesh.polygons:
                    if face.material_index in sky_slots and face.area > minimum_area and solid[face.index]:
                        uncovered[face.index] = False
        if uncovered.any():
            utils.add_face_prop(mesh, 'precise_position', uncovered).precise_position = True
            utils.calc_face_prop_counts(mesh)
