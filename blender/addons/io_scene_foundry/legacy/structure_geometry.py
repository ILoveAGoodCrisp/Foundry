"""Small, bounded fixes for H1 structure collision in final JMS coordinates."""
from collections import defaultdict
from dataclasses import replace

import numpy as np


def _polygon_normal(points):
    origin = points[0]
    normal = (points[1] - origin).cross(points[2] - origin)
    for i in range(2, len(points) - 1):
        normal += (points[i] - origin).cross(points[i + 1] - origin)
    return normal


def _crossed_quad_rims(indices, vertices):
    a, b, c, d = (vertices[i] for i in indices)
    normal = (b - a).cross(c - a)
    scale = max((b - a).length, (c - a).length, (d - a).length)
    if not normal.length_squared or abs((d - a).dot(normal.normalized())) > scale * 1e-6:
        return ()

    def straddles(start, end, left, right):
        edge = end - start
        return edge.cross(left - start).dot(normal) * edge.cross(right - start).dot(normal) < 0

    if straddles(a, b, c, d) and straddles(c, d, a, b):
        return (frozenset(indices[1:3]), frozenset((indices[3], indices[0])))
    if straddles(b, c, d, a) and straddles(d, a, b, c):
        return (frozenset(indices[:2]), frozenset(indices[2:]))
    return ()


def halo1_crossed_strip_positions(mesh):
    """Untwist matching crossed top and bottom quads at a shared end cap."""
    faces = [tuple(face.vertices) for face in mesh.polygons]
    quads = [(i, face) for i, face in enumerate(faces) if len(face) == 4]
    if not quads:
        return {}
    vertices = [vertex.co.copy() for vertex in mesh.vertices]
    crossed = {index: rims for index, face in quads if (rims := _crossed_quad_rims(face, vertices))}
    if not crossed:
        return {}

    edge_faces = defaultdict(list)
    vertex_faces = defaultdict(set)
    for index, face in enumerate(faces):
        for vertex, successor in zip(face, (*face[1:], face[0])):
            vertex_faces[vertex].add(index)
            edge_faces[frozenset((vertex, successor))].append(index)

    candidates = defaultdict(dict)
    for index, rims in crossed.items():
        for rim in rims:
            for cap_index in edge_faces[rim]:
                cap = faces[cap_index]
                if cap_index == index or len(edge_faces[rim]) != 2 or len(cap) != 4 or cap_index in crossed:
                    continue
                start = next(i for i in range(4) if frozenset((cap[i], cap[(i + 1) % 4])) == rim)
                a, b, c, d = (cap[(start + i) % 4] for i in range(4))
                far_rim = frozenset((c, d))
                linked = edge_faces[far_rim]
                if len(linked) != 2:
                    continue
                other = next(i for i in linked if i != cap_index)
                if far_rim not in crossed.get(other, ()):
                    continue
                offset = vertices[d] - vertices[a]
                if not offset.length_squared or (vertices[c] - vertices[b] - offset).length > offset.length * 1e-6:
                    continue
                candidates[index][cap_index] = (other, {a: vertices[b], b: vertices[a],
                                                        c: vertices[d], d: vertices[c]})

    repaired = {}
    for index, options in candidates.items():
        if len(options) != 1:
            continue
        cap, (other, swaps) = next(iter(options.items()))
        if (index >= other or len(candidates[other]) != 1
                or cap not in candidates[other] or swaps.keys() & repaired.keys()):
            continue
        affected = set().union(*(vertex_faces[i] for i in swaps))
        # A lone bow-tie has no unambiguous corner pairing. Require both
        # matching sides to uncross and all neighbouring faces to keep winding.
        trial = {i: swaps.get(i, vertices[i]) for j in affected for i in faces[j]}
        strip = {index, cap, other}
        for j in affected:
            face = faces[j]
            new = _polygon_normal([trial[i] for i in face])
            if (len(face) > 4 or not new.length_squared or (len(face) == 4 and _crossed_quad_rims(face, trial))
                    or (j not in strip and new.dot(_polygon_normal([vertices[i] for i in face])) <= 0)):
                break
        else:
            repaired.update(swaps)
    return repaired


def stabilize_halo1_collision_slivers(asset, *, minimum_altitude=0.1):
    """Keep near-collinear sky shell triangles from opening the collision BSP.

    H1 Tool drops exceptionally thin triangles while building collision. Their
    three edges are then reported as open. Move the middle corner just enough
    to survive that reduction, together with all coincident JMS vertices so
    neighbouring render/collision faces retain their shared boundary. Units
    here are JMS units (100 per tag world unit).
    """
    if asset.version != 8200:
        return 0

    coincident = defaultdict(list)
    for index, vertex in enumerate(asset.vertices):
        coincident[tuple(vertex.position)].append(index)

    incident = defaultdict(set)
    for triangle_index, triangle in enumerate(asset.triangles):
        for vertex_index in triangle.vertices:
            incident[tuple(asset.vertices[vertex_index].position)].add(triangle_index)

    corrected = 0
    for triangle in asset.triangles:
        material = asset.materials[triangle.material].name.casefold()
        if not material.startswith(('+sky', '+seamsealer')):
            continue
        points = np.asarray([asset.vertices[i].position for i in triangle.vertices], dtype=np.float64)
        lengths = np.linalg.norm(np.roll(points, -1, axis=0) - points, axis=1)
        longest = int(np.argmax(lengths))
        if lengths[longest] < 100:
            continue
        a, b, c = points[longest], points[(longest + 1) % 3], points[(longest + 2) % 3]
        direction = b - a
        fraction = float(np.dot(c - a, direction) / np.dot(direction, direction))
        if not 0.05 < fraction < 0.95:
            continue
        offset = c - (a + fraction * direction)
        altitude = float(np.linalg.norm(offset))
        if not 1e-8 < altitude < 0.01:
            continue

        key = tuple(asset.vertices[triangle.vertices[(longest + 2) % 3]].position)
        affected = incident[key]
        # Moving a vertex belonging to a portal or another helper can alter
        # that helper's plane. Leave such intersections for manual repair.
        if any(asset.materials[asset.triangles[i].material].name.casefold().startswith(
                ('+portal', '+exactportal', '+unused', '+weatherpoly')) for i in affected):
            continue
        displacement = offset * ((minimum_altitude - altitude) / altitude)
        if np.linalg.norm(displacement) > minimum_altitude:
            continue
        originals = {i: asset.vertices[i] for i in coincident[key]}
        before = {}
        for i in affected:
            tri = asset.triangles[i]
            p = np.asarray([asset.vertices[v].position for v in tri.vertices], dtype=np.float64)
            before[i] = np.cross(p[1] - p[0], p[2] - p[0])
        for index, vertex in originals.items():
            asset.vertices[index] = replace(vertex, position=tuple(np.asarray(vertex.position) + displacement))
        # Reject a correction that folds a neighbouring surface or collapses
        # a previously well-formed triangle.
        valid = True
        for i, old_normal in before.items():
            tri = asset.triangles[i]
            p = np.asarray([asset.vertices[v].position for v in tri.vertices], dtype=np.float64)
            new_normal = np.cross(p[1] - p[0], p[2] - p[0])
            if np.dot(old_normal, new_normal) <= 0 or (
                    np.linalg.norm(old_normal) > 1 and
                    np.linalg.norm(new_normal) < 0.5 * np.linalg.norm(old_normal)):
                valid = False
                break
        if valid:
            corrected += 1
            new_key = tuple(asset.vertices[next(iter(originals))].position)
            coincident[new_key] = coincident.pop(key)
            incident[new_key] = incident.pop(key)
        else:
            for index, vertex in originals.items():
                asset.vertices[index] = vertex
    return corrected
