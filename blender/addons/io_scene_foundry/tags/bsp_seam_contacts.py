"""Condition narrow contacts between Reach structure and its stock seam."""
from collections import defaultdict

import bmesh
import numpy as np
from mathutils import Vector
from mathutils.kdtree import KDTree

from .. import face_attributes, utils


TOOL_EDGE_CLEARANCE = .001
SEAM_JUNCTION_CLEARANCE = .00115
MIN_CONTACT_ALTITUDE = .0006


def _edge(a, b):
    return (a, b) if a < b else (b, a)


def _surface_edges(source):
    uses = defaultdict(list)
    for surface, polygon in zip(source.surfaces, source.polygons):
        if len(polygon) < 3 or surface.invalid or surface.invisible:
            continue
        for a, b in zip(polygon, (*polygon[1:], polygon[0])):
            if a != b:
                uses[_edge(a, b)].append((surface, polygon))
    return uses


def _narrow_contacts(source, materials):
    # Use the compiled outline so the choice survives a different triangulation
    # of either the seam or its adjoining structure.
    positions = np.asarray(source.vertices, dtype=np.float64)
    uses = _surface_edges(source)

    def ordinary(surface):
        return (not (surface.two_sided or surface.breakable or surface.ladder or surface.slip_surface)
                and 0 <= surface.material_index < len(materials))

    def is_seam(surface):
        return ordinary(surface) and materials[surface.material_index].is_seam

    def boundary(edge):
        sides = uses.get(edge, ())
        return (len(sides) == 2 and all(ordinary(surface) for surface, _ in sides)
                and sum(is_seam(surface) for surface, _ in sides) == 1)

    def height(fixed, moved, anchor):
        axis = positions[anchor] - positions[fixed]
        offset = positions[moved] - positions[fixed]
        length = np.linalg.norm(axis)
        if not length:
            return 0., 0., 0., offset
        fraction = (offset @ axis) / (length * length)
        normal = offset - fraction * axis
        return length, fraction, np.linalg.norm(normal), normal

    precision = set()
    offsets = defaultdict(list)
    for edge, owners in uses.items():
        length = np.linalg.norm(positions[edge[1]] - positions[edge[0]])
        if not 0.003 < length <= 0.016 or not boundary(edge):
            continue
        seam, outline = next(row for row in owners if is_seam(row[0]))
        solid, face = next(row for row in owners if not is_seam(row[0]))
        for fixed, moved in (edge, edge[::-1]):
            for anchor in outline:
                if anchor in edge:
                    continue
                span, fraction, width, normal = height(fixed, moved, anchor)
                if span < 20 * length or not (0 < fraction < .05 and MIN_CONTACT_ALTITUDE < width < TOOL_EDGE_CLEARANCE):
                    continue

                # A short contact at the end of a seam quad can be mistaken
                # for a T-junction on the quad's long shared edge.
                same_side = uses.get(_edge(fixed, anchor), ())
                if len(same_side) == 2 and all(is_seam(s) for s, _ in same_side):
                    offsets[moved].append(normal * ((SEAM_JUNCTION_CLEARANCE - width) / width))

                # A pair of consecutive short contacts on a long seam cut
                # needs consistent position processing in all nearby meshes.
                if span < 50 * length:
                    continue
                other_side = uses.get(_edge(moved, anchor), ())
                if len(other_side) != 2 or not all(is_seam(s) and s.plane_index == seam.plane_index
                                                   for s, _ in other_side):
                    continue
                neighbour = next(p for s, p in other_side if s.index != seam.index)
                if len(neighbour) != 3:
                    continue
                tip = next(v for v in neighbour if v not in (moved, anchor))
                width_other = np.linalg.norm(positions[tip] - positions[moved])
                if length < width_other <= span * .04 and boundary(_edge(tip, moved)):
                    precision.update((fixed, moved, anchor, tip))

            if len(face) != 3:
                continue
            anchor = next(v for v in face if v not in edge)
            span, fraction, width, normal = height(fixed, moved, anchor)
            if span < 20 * length or not (-.05 < fraction < 0 and MIN_CONTACT_ALTITUDE < width < TOOL_EDGE_CLEARANCE):
                continue
            across = uses.get(_edge(moved, anchor), ())
            if len(across) != 2:
                continue
            neighbour, patch = next(row for row in across if row[0].index != solid.index)
            # A thin physical triangle and the adjacent polygon have
            # distinct materials on the same compiled plane.
            if (len(patch) > 3 and ordinary(neighbour) and not is_seam(neighbour)
                    and neighbour.material_index != solid.material_index
                    and neighbour.plane_index == solid.plane_index
                    and neighbour.negated == solid.negated):
                offsets[moved].append(normal * ((TOOL_EDGE_CLEARANCE - width) / width))

    return precision, {i: moves[0] for i, moves in offsets.items() if len(moves) == 1 and i not in precision}


def _contact_vertices(objects, source, contacts, scale, rotation):
    if not contacts:
        return {}
    tree = KDTree(len(contacts))
    for index in contacts:
        tree.insert(rotation @ (Vector(source.vertices[index]) * scale), index)
    tree.balance()
    matches = {}
    for ob in objects:
        matrix = ob.matrix_world
        for v in ob.data.vertices:
            point = matrix @ v.co
            hits = tree.find_range(point, .00025 * scale)
            if len(hits) == 1:
                matches[ob, v.index] = hits[0][1]
    return matches


def orient_compiled_seam_corners(world, source, materials, scale, rotation):
    """Start thin stock seam triangles at a better-conditioned corner."""
    from .collision_outline import _save_corner_normals, _write_corner_data

    seams = [ob for ob in world if ob.data.nwo.mesh_type.endswith('_seam')]
    if not seams:
        return 0

    uses = _surface_edges(source)
    positions = np.asarray(source.vertices, dtype=np.float64)
    candidates = {}
    for surface, polygon in zip(source.surfaces, source.polygons):
        if (len(polygon) != 3 or surface.invalid or surface.invisible or surface.two_sided
                or not 0 <= surface.material_index < len(materials)
                or not materials[surface.material_index].is_seam):
            continue
        a, b, c = positions[list(polygon)]
        lengths = np.linalg.norm((b - a, c - b, a - c), axis=1)
        if lengths.min() <= TOOL_EDGE_CLEARANCE:
            continue
        area = np.linalg.norm(np.cross(b - a, c - a))
        if not 0 < area < lengths.max() * TOOL_EDGE_CLEARANCE:
            continue
        sine = area / (lengths * np.roll(lengths, 1))
        best = sine.max()
        starts = {i for i, value in zip(polygon, sine) if value < .01 and best >= 16 * value}
        if not starts:
            continue

        neighbours = []
        for a, b in zip(polygon, (*polygon[1:], polygon[0])):
            owners = uses[_edge(a, b)]
            if len(owners) != 2:
                break
            other = next(s for s, _ in owners if s.index != surface.index)
            if (other.two_sided or other.breakable or other.ladder or other.slip_surface
                    or not 0 <= other.material_index < len(materials)):
                break
            neighbours.append(other)
        if len(neighbours) != 3:
            continue
        partners = [s for s in neighbours if materials[s.material_index].is_seam]
        if (len(partners) != 1 or partners[0].plane_index != surface.plane_index
                or partners[0].negated != surface.negated):
            continue
        candidates[frozenset(polygon)] = (starts, polygon[int(sine.argmax())])

    contacts = {vertex for corners in candidates for vertex in corners}
    matched = _contact_vertices(seams, source, contacts, scale, rotation)
    count = 0
    for ob in seams:
        mesh = ob.data
        if mesh.users > 1:
            continue
        rotations = {}
        for face in mesh.polygons:
            if len(face.vertices) != 3:
                continue
            corners = tuple(matched.get((ob, v)) for v in face.vertices)
            candidate = candidates.get(frozenset(corners))
            if candidate is not None and corners[0] in candidate[0]:
                rotations[face.index] = corners.index(candidate[1])
        if not rotations:
            continue

        bm = bmesh.new()
        try:
            bm.from_mesh(mesh)
            bm.faces.ensure_lookup_table()
            bm.faces.index_update()
            original = {i: bm.faces[i] for i in rotations}
            normal_attribute = _save_corner_normals(bm, mesh)
            # Retain the face order, winding and every corner's data. The
            # duplicated face only holds the source loop data during replacement.
            for index, shift in rotations.items():
                face = original[index]
                vertices = list(face.verts)
                duplicate = bmesh.ops.duplicate(bm, geom=[*vertices, *face.edges, face])
                template = duplicate['face_map'][face]
                loops = {duplicate['vert_map'][loop.vert]: loop for loop in template.loops}
                bm.faces.remove(face)
                rotated = bm.faces.new(vertices[shift:] + vertices[:shift], template)
                rotated.index = index
                for loop in rotated.loops:
                    loop.copy_from(loops[loop.vert])
                bmesh.ops.delete(bm, geom=list(template.verts), context='VERTS')
            bm.faces.sort(key=lambda face: face.index)
            _write_corner_data(bm, mesh, normal_attribute)
            count += len(rotations)
        finally:
            bm.free()
    return count


def guard_compiled_seam_contacts(world, source, materials, scale, rotation, *, separated_collision):
    """Restore narrow stock seam contacts during the default Reach import."""
    precision, offsets = _narrow_contacts(source, materials)
    matched = _contact_vertices(world, source, precision | offsets.keys(), scale, rotation)
    if not matched:
        return 0, 0

    # Only move a corner if all its imported copies are coincident and it
    # belongs to both the seam and physical structure.
    copies = defaultdict(list)
    precise_contacts = defaultdict(set)
    for (ob, vertex), index in matched.items():
        if index in offsets:
            copies[index].append((ob, vertex))
        elif separated_collision:
            precise_contacts[ob].add(vertex)
    moved = 0
    for index, vertices in copies.items():
        if len({ob.data.nwo.mesh_type for ob, _ in vertices}) != 2 or any(ob.data.users > 1 for ob, _ in vertices):
            continue
        if len({tuple(ob.matrix_world @ ob.data.vertices[vertex].co) for ob, vertex in vertices}) != 1:
            continue
        delta = rotation @ (Vector(offsets[index]) * scale)
        for ob, vertex in vertices:
            ob.data.vertices[vertex].co += ob.matrix_world.to_3x3().inverted_safe() @ delta
            ob.data.update()
        moved += 1

    guarded = 0
    for ob, nearby in precise_contacts.items():
        mesh = ob.data
        mask = np.asarray([bool(nearby.intersection(face.vertices)) for face in mesh.polygons], dtype=bool)
        for prop in mesh.nwo.face_props:
            if prop.type == 'precise_position':
                mask &= ~face_attributes.mask(mesh, prop)
        if mask.any():
            utils.add_face_prop(mesh, 'precise_position', mask).precise_position = False
            utils.calc_face_prop_counts(mesh)
            guarded += int(mask.sum())
    return moved, guarded
