"""Suggest sparse chart seams from manifold face adjacency."""

from collections import defaultdict
from math import cos, radians

import numpy as np


INHERIT = -1
EXCLUDED = -2
MAX_GROUP = 31

# Require more evidence for an exposed fold than for a recessed corner.
RECESSED_COSINE = cos(radians(55))
EXPOSED_COSINE = cos(radians(75))
MIN_AREA_PER_EDGE_LENGTH_SQUARED = 0.12


def shared_edges(vertices, faces, corners, next_corners):
    """Return opposite-winding pairs of edges with exactly two incident faces."""
    start, end = vertices[corners], vertices[next_corners]
    lower, upper = np.minimum(start, end), np.maximum(start, end)
    order = np.lexsort((upper, lower))
    lower, upper = lower[order], upper[order]
    repeats = (lower[:-1] == lower[1:]) & (upper[:-1] == upper[1:])
    isolated_pair = repeats & ~np.r_[False, repeats[:-1]] & ~np.r_[repeats[1:], False]
    left, right = order[:-1][isolated_pair], order[1:][isolated_pair]
    valid = (start[left] == end[right]) & (start[left] != end[left]) & (faces[left] != faces[right])
    return left[valid], right[valid]


def suggest_groups(groups, areas, normals, edge_faces, edge_vectors):
    """Return suggested face values and the indices of newly cut edges.

    Inherited faces start in group zero. Authored groups anchor existing
    boundaries. Coherent areas are contracted before choosing any new cut.
    """
    result = np.zeros(len(groups), dtype=np.int8)
    if len(edge_faces) == 0:
        return result, np.empty(0, dtype=np.intp)

    first, second = edge_faces.T
    unassigned = groups == INHERIT
    automatic = unassigned[first] & unassigned[second]
    authored_boundaries = (
        (unassigned[first] & (groups[second] >= 0))
        | (unassigned[second] & (groups[first] >= 0))
    )
    sharp = np.zeros(len(edge_faces), dtype=bool)
    edges = np.flatnonzero(automatic)
    a, b = normals[first[edges]], normals[second[edges]]
    dot = np.einsum('ij,ij->i', a, b)
    recessed = np.einsum('ij,ij->i', np.cross(a, b), edge_vectors[edges]) < 0
    # Near-opposite normals often indicate folded-back or overlapping faces.
    sharp[edges] = (dot > -0.985) & (dot <= np.where(recessed, RECESSED_COSINE, EXPOSED_COSINE))
    candidates = np.flatnonzero(sharp)
    if not candidates.size:
        return result, candidates

    parent = list(range(len(groups)))
    size = [1] * len(groups)

    def find(face):
        while parent[face] != face:
            parent[face] = parent[parent[face]]
            face = parent[face]
        return face

    def join(a, b):
        a, b = find(a), find(b)
        if a == b:
            return
        if size[a] < size[b]:
            a, b = b, a
        parent[b] = a
        size[a] += size[b]

    for a, b in edge_faces[automatic & ~sharp].tolist():
        join(a, b)

    components = np.fromiter((find(i) for i in range(len(groups))), dtype=np.intp, count=len(groups))
    area_by_component = np.bincount(components, weights=areas, minlength=len(groups))
    boundary_lengths = defaultdict(float)
    for edge, length in zip(candidates, np.linalg.norm(edge_vectors[candidates], axis=1)):
        a, b = sorted((components[first[edge]], components[second[edge]]))
        if a != b:
            boundary_lengths[a, b] += length
    for (a, b), length in boundary_lengths.items():
        if min(area_by_component[a], area_by_component[b]) < MIN_AREA_PER_EDGE_LENGTH_SQUARED * length**2:
            join(a, b)

    components = np.fromiter((find(i) for i in range(len(groups))), dtype=np.intp, count=len(groups))
    area_by_component = np.bincount(components, weights=areas, minlength=len(groups))
    reserved = defaultdict(set)
    for a, b in edge_faces[authored_boundaries].tolist():
        if unassigned[b]:
            a, b = b, a
        reserved[components[a]].add(groups[b])
    neighbours = defaultdict(set)
    for a, b in components[edge_faces[candidates]].tolist():
        if a != b:
            neighbours[a].add(b)
            neighbours[b].add(a)

    # A group can be reused wherever there is no boundary with the same group.
    component_groups = np.zeros(len(groups), dtype=np.int8)
    coloured = {region for region in neighbours if 0 in reserved[region]}
    for region in sorted(neighbours.keys() - coloured, key=lambda r: (-area_by_component[r], r)):
        used = reserved[region] | {component_groups[other] for other in neighbours[region] & coloured}
        component_groups[region] = next((group for group in range(MAX_GROUP + 1) if group not in used), 0)
        coloured.add(region)

    result[unassigned] = component_groups[components[unassigned]]
    new_cuts = candidates[result[first[candidates]] != result[second[candidates]]]
    return result, new_cuts
