"""Piecewise-linear terrain paint UVs and editable clamped sides for Reach samplers."""
import math

import numpy as np


def fixed_axis_texels(coordinate, size, mode, point_filter):
    """Base-level source texels around one fixed Reach texture coordinate."""
    if size < 1 or not math.isfinite(coordinate) or mode not in range(6):
        raise ValueError('Invalid blend-map dimensions, UV coordinate or sampler mode.')
    if mode in {4, 5}:
        coordinate = abs(coordinate)
    position = coordinate * size
    if point_filter:
        indices = (math.floor(position),)
    else:
        centre = position - .5
        indices = (math.floor(centre), math.ceil(centre))
    result = []
    for index in indices:
        if mode == 0:
            index %= size
        elif mode == 2:
            index %= 2 * size
            index = min(index, 2 * size - 1 - index)
        elif mode in {1, 4}:
            index = min(max(index, 0), size - 1)
        elif not 0 <= index < size:
            continue
        if index not in result:
            result.append(index)
    if not result:
        raise ValueError('The fixed UV samples only the border color. There are no source texels to paint.')
    return result


def requires_projection(coordinates, address, starts=None):
    """Input is in Blender UV space after applying the Reach UV transform."""
    needed = False
    for axis, mode in enumerate(address):
        if mode == 0:
            continue
        values = coordinates[..., axis]
        if ((values >= 0.) & (values <= 1.)).all():
            if mode in {1, 4}:
                for limit in (0., 1.):
                    on_edge = values == limit
                    if on_edge.any():
                        faces = np.logical_and.reduceat(on_edge, starts) if starts is not None else on_edge.all(axis=-1)
                        if faces.any():
                            needed = True
            continue
        if mode not in {1, 2, 3, 4, 5}:
            raise ValueError('This blend map uses an unknown sampler address mode.')
        needed = True
    return needed


def interior_planes(lo, hi, mode):
    if mode == 2:
        return range(math.floor(lo) + 1, math.ceil(hi))
    planes = (0., 1.) if mode in {1, 3} else (-1., 0., 1.) if mode in {4, 5} else ()
    return [p for p in planes if lo < p < hi]


def split_polygon(polygon, axis, plane):
    # Interpolate both position and UV on the same edge. Vertices exactly
    # on the boundary belong to each adjacent polygon, with no extra copies.
    lower, upper = [], []
    previous = polygon[-1]
    for vertex in polygon:
        a, b = previous[axis], vertex[axis]
        if (a < plane < b) or (b < plane < a):
            crossing = previous + (vertex - previous) * ((plane - a) / (b - a))
            crossing[axis] = plane
            lower.append(crossing)
            upper.append(crossing)
        if b <= plane:
            lower.append(vertex)
        if b >= plane:
            upper.append(vertex)
        previous = vertex
    return lower, upper


def addressed_triangles(points, coordinates, selected, address):
    """Keep every face for depth, splitting only painted triangles at sampler boundaries."""
    vertices = np.concatenate((points, coordinates), axis=2)
    vertices[:, :, 4] = 1. - vertices[:, :, 4]  # Reach addresses V from the top.
    cut = np.zeros(len(vertices), dtype=bool)
    for axis, mode in enumerate(address):
        values = vertices[:, :, 3 + axis]
        lo, hi = values.min(axis=1), values.max(axis=1)
        if mode == 2:
            cut |= np.floor(lo) + 1 < hi
        elif mode in {1, 3, 4, 5}:
            for p in ((0., 1.) if mode in {1, 3} else (-1., 0., 1.)):
                cut |= (lo < p) & (p < hi)
    cut &= selected
    fragments = []
    max_extra = 250_000
    for triangle in vertices[cut]:
        polygons = [triangle.astype(np.float64)]
        for axis, mode in enumerate(address):
            column = 3 + axis
            strips = []
            for polygon in polygons:
                values = [v[column] for v in polygon]
                if mode == 2 and max(values) - min(values) > max_extra + 1:
                    raise ValueError('The mirrored UVs would create too many paint faces. Paint this channel in the Image Editor.')
                planes = interior_planes(min(values), max(values), mode)
                if len(planes) + len(strips) + len(fragments) > max_extra:
                    raise ValueError('The mirrored UVs would create too many paint faces. Paint this channel in the Image Editor.')
                for plane in planes:
                    part, polygon = split_polygon(polygon, column, plane)
                    strips.append(part)
                strips.append(polygon)
            polygons = strips
        for polygon in polygons:
            fragments.extend((polygon[0], polygon[i], polygon[i + 1]) for i in range(1, len(polygon) - 1))
    enabled = selected[~cut].copy()
    result = vertices[~cut]
    if fragments:
        result = np.concatenate((result, np.asarray(fragments, np.float32)))
        enabled = np.concatenate((enabled, np.ones(len(fragments), dtype=bool)))
    uvs = result[:, :, 3:]
    clamped = {}
    for axis, mode in enumerate(address):
        values = uvs[:, :, axis]
        if mode == 2:
            values[:] = 1. - np.abs(np.remainder(values, 2.) - 1.)
        elif mode in {4, 5}:
            np.abs(values, out=values)
        if mode in {3, 5}:
            # Every fragment is wholly inside or wholly outside the source.
            centers = values.mean(axis=1)
            enabled &= (centers >= 0.) & (centers <= 1.)
        if mode in {1, 4}:
            low, high = ('LEFT', 'RIGHT') if axis == 0 else ('TOP', 'BOTTOM')
            # A face coincident with the boundary also maps onto one texture line.
            clamped[low], clamped[high] = values.max(axis=1) <= 0., values.min(axis=1) >= 1.
        if mode in {1, 3, 4, 5}:
            np.clip(values, 0., 1., out=values)
    if not enabled.any():
        raise ValueError('All selected terrain faces sample the border color outside the blend map.')
    edges = tuple(side for side, outside in clamped.items() if np.any(outside & enabled))
    for outside in clamped.values():
        enabled &= ~outside
    uvs[:, :, 1] = 1. - uvs[:, :, 1]
    return result[:, :, :3], uvs, enabled, edges
