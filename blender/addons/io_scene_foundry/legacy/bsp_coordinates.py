"""Stable local coordinates for Precise H3/ODST structure and portals.

Tool's plane fitting depends on the interchange coordinate representation.
Binary scaling of fully Precise geometry, compensated in its geometry offset,
avoids changing scene nodes, descendants, corner data or world-space geometry.
"""
from collections import defaultdict
from copy import copy
from dataclasses import replace


COORDINATE_FACTOR = 8


def _precise(material):
    for entry in material.lighting:
        if entry.startswith('BM_FLAGS '):
            flags = entry.split()[1]
            return len(flags) > 13 and flags[13] == '1'
    return False


def normalize_bsp_coordinates(asset, candidates, game):
    """Normalize selected, unskinned, fully Precise geometry exactly once.

    The exporter supplies only ordinary structure and portal instances. Mixed
    or cleared Precise choices retain their original coordinate representation;
    changing their scale could change Tool's non-Precise optimization behavior.
    Geometry also used by an unselected instance is copied before adjustment.
    """
    if game not in {'halo3', 'halo3odst'}:
        return 0
    requested = {id(instance) for instance in candidates}
    users = defaultdict(list)
    for instance in asset.instances:
        if instance.geometry >= 0:
            users[instance.geometry].append(instance)
    precise = {index for index, material in enumerate(asset.materials) if _precise(material)}
    normalized = 0
    for index, instances in users.items():
        selected = [instance for instance in instances if id(instance) in requested]
        if not selected:
            continue
        geometry = asset.geometries[index]
        if (geometry.kind != 'MESH' or geometry.xref_path or geometry.node_indices
                or not geometry.vertices or not geometry.triangles
                or any(vertex.influences for vertex in geometry.vertices)
                or any(triangle.material not in precise for triangle in geometry.triangles)):
            continue
        if len(selected) != len(instances):
            geometry = copy(geometry)
            index = len(asset.geometries)
            asset.geometries.append(geometry)
            for instance in selected:
                instance.geometry = index
        # Replace vertices rather than mutating records potentially shared by
        # another definition. All other vertex fields remain exactly the same.
        geometry.vertices = [replace(vertex, position=tuple(value / COORDINATE_FACTOR
                            for value in vertex.position)) for vertex in geometry.vertices]
        for instance in selected:
            instance.pivot = replace(instance.pivot, scale=tuple(
                value * COORDINATE_FACTOR for value in instance.pivot.scale))
        normalized += 1
    return normalized
