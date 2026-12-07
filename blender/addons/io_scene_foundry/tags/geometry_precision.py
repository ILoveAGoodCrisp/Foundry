"""Infer which imported faces need more accurate vertex positions on export."""
from math import isfinite

import numpy as np
from mathutils.kdtree import KDTree

from .. import face_attributes, utils


# Match the short-edge scale used by the compiled BSP sliver repair.
PRECISE_VERTEX_DISTANCE = 0.001  # Halo world units


def nearby_vertex_faces(mesh_placements, units_per_world):
    """Find faces with a corner near a distinct position in the supplied geometry."""
    distance = PRECISE_VERTEX_DISTANCE * units_per_world
    if distance <= 0:
        return {}

    positions = set()
    meshes = []
    for mesh, matrix in mesh_placements:
        used = {loop.vertex_index for loop in mesh.loops}
        points = {}
        for index in used:
            position = mesh.vertices[index].co
            point = tuple(matrix @ position if matrix is not None else position)
            if all(isfinite(value) for value in point):
                points[index] = point
        positions.update(points.values())
        meshes.append((mesh, points))

    # UV and normal splits may share exactly the same position. Index each
    # position once so the second nearest hit is a different position.
    if len(positions) < 2:
        return {}
    tree = KDTree(len(positions))
    for index, position in enumerate(positions):
        tree.insert(position, index)
    tree.balance()
    nearby = {position for position in positions if tree.find_n(position, 2)[1][2] <= distance}
    if not nearby:
        return {}

    masks = {}
    for mesh, points in meshes:
        close_vertices = {index for index, position in points.items() if position in nearby}
        if not close_vertices:
            continue
        if mesh not in masks:
            masks[mesh] = np.zeros(len(mesh.polygons), dtype=bool)
        mask = masks[mesh]
        for face in mesh.polygons:
            if close_vertices.intersection(face.vertices):
                mask[face.index] = True
    return masks


def mark_precise_faces(mesh, mask):
    """Apply the inferred setting only where no explicit choice exists."""
    for prop in mesh.nwo.face_props:
        if prop.type == 'precise_position':
            mask &= ~face_attributes.mask(mesh, prop)
    if mask.any():
        utils.add_face_prop(mesh, 'precise_position', mask).precise_position = True
        utils.calc_face_prop_counts(mesh)


def mark_local_mesh_precise(mesh, units_per_world):
    """Check a model or shared instance definition in its own coordinate space."""
    mask = nearby_vertex_faces(((mesh, None),), units_per_world).get(mesh)
    if mask is not None:
        mark_precise_faces(mesh, mask)
