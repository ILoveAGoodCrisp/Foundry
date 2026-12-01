"""Exact source adjacency and bounded, simultaneous H1 portal-plane repair.

This is import-time geometry, not cached data for later export. Nearby source
corners are deliberately not welded: a thin cluster can be narrower than the
ordinary portal reconstruction tolerance.
"""
from collections import Counter, defaultdict
from dataclasses import replace

import numpy as np


def portal_boundary_graph(records):
    """Return exact corner owners and exact undirected edge owners."""
    corners, edges = defaultdict(set), defaultdict(set)
    for record in records:
        points = [tuple(p) for p in record.vertices]
        if not points or not np.all(np.isfinite(points)):
            continue
        for point in points:
            corners[point].add(record.index)
        for face in record.polygons or (tuple(range(len(points))),):
            for a, b in zip(face, (*face[1:], face[0])):
                if points[a] != points[b]:
                    edges[tuple(sorted((points[a], points[b])))].add(record.index)
    return dict(corners), dict(edges)


def shallow_portal_network(records, planes):
    """Protect connected source cuts incident to distinct near-parallel planes."""
    planes = np.asarray(planes, dtype=np.float64)
    if planes.ndim != 2 or planes.shape[1] != 4:
        return set()
    lookup = {r.index: r for r in records}
    _, edges = portal_boundary_graph(records)
    neighbors = defaultdict(set)
    selected = set()
    for owners in edges.values():
        for a in owners:
            neighbors[a].update(owners - {a})
            pa = lookup[a].plane_index
            if not 0 <= pa < len(planes):
                continue
            for b in owners:
                pb = lookup[b].plane_index
                if not 0 <= pb < len(planes) or pa == pb:
                    continue
                normals = planes[[pa, pb], :3]
                lengths = np.linalg.norm(normals, axis=1)
                if not np.all(np.isfinite(normals)) or min(lengths) < 1e-12:
                    continue
                dot = abs(normals[0] @ normals[1] / np.prod(lengths))
                if .99985 < dot < 1 - 1e-12:
                    selected.update((a, b))
    pending = list(selected)
    while pending:
        for other in neighbors[pending.pop()] - selected:
            selected.add(other)
            pending.append(other)
    return selected


def enclosed_portal_network(records, planes, is_solid, *, excluded=()):
    """Protect source junctions belonging to an enclosed, subdivided cut.

    Compiled portals are fragments of authored cutting surfaces. Expanding each
    fragment independently can separate its junctions from adjoining cuts. Find
    parallel vertical cuts whose complete outer borders are enclosed by the
    native wall, then preserve their exact edge-connected network. A lone cut
    is insufficient evidence to bypass ordinary wall recovery. This selects records
    only: it neither merges cluster pairs nor welds nearby source coordinates.
    Self-portals make a component ambiguous and leave it on the ordinary path.
    """
    if not hasattr(is_solid, 'contains_prism'):
        return set()
    planes = np.asarray(planes, dtype=np.float64)
    if planes.ndim != 2 or planes.shape[1] != 4:
        return set()
    excluded = set(excluded)
    grouped = defaultdict(list)
    for record in records:
        points = np.asarray(record.vertices, dtype=np.float64)
        index = record.plane_index
        if (record.polygons or len(points) < 3 or not np.all(np.isfinite(points))
                or not 0 <= index < len(planes)):
            continue
        normal = planes[index, :3]
        if (not np.all(np.isfinite(planes[index])) or np.count_nonzero(normal) != 1
                or normal[2] != 0 or np.min(np.ptp(points, axis=0)) > 1e-8):
            continue
        flags = tuple(getattr(record, name, False) for name in
                      ('one_way', 'no_way', 'ai_deafening', 'blocks_sounds', 'is_door'))
        grouped[(index, flags)].append(record)

    def area(points):
        return np.cross(points-points[0], np.roll(points, -1, axis=0)-points[0]).sum(axis=0)

    seeds = set()
    cut_neighbors = defaultdict(set)
    for group in grouped.values():
        if len(group) < 2:
            continue
        # Exact keys preserve distinct thin cuts. Subdivide only edges with an
        # existing point on their line; the source records themselves stay intact.
        coordinates = sorted({tuple(p) for r in group for p in r.vertices})
        lookup = {point: i for i, point in enumerate(coordinates)}
        points = np.asarray(coordinates)
        faces = []
        for record in group:
            face = [lookup[tuple(p)] for p in record.vertices]
            boundary = []
            for a, b in zip(face, face[1:]+face[:1]):
                boundary.append(a)
                edge = points[b]-points[a]
                length = np.linalg.norm(edge)
                if length <= 1e-8:
                    continue
                fractions = (points-points[a]) @ edge/(length*length)
                distances = np.linalg.norm(points-(points[a]+fractions[:, None]*edge), axis=1)
                split = [i for i in range(len(points)) if i not in face
                         and 1e-7/length < fractions[i] < 1-1e-7/length and distances[i] < 1e-7]
                boundary.extend(sorted(split, key=lambda i: fractions[i]))
            faces.append(boundary)
        owners = defaultdict(set)
        for i, face in enumerate(faces):
            for a, b in zip(face, face[1:]+face[:1]):
                owners[tuple(sorted((a, b)))].add(i)
        pending = set(range(len(group)))
        while pending:
            first = min(pending)
            pending.remove(first)
            component, queue = {first}, [first]
            while queue:
                face = faces[queue.pop()]
                for a, b in zip(face, face[1:]+face[:1]):
                    for other in owners[tuple(sorted((a, b)))] & pending:
                        pending.remove(other)
                        component.add(other)
                        queue.append(other)
            if (len(component) < 2 or any(group[i].index in excluded for i in component)
                    or len({(group[i].front_cluster, group[i].back_cluster) for i in component}) != len(component)):
                continue
            uses = Counter(tuple(sorted((a, b))) for i in component
                           for a, b in zip(faces[i], faces[i][1:]+faces[i][:1]))
            adjacency = defaultdict(list)
            for (a, b), count in uses.items():
                if count == 1:
                    adjacency[a].append(b)
                    adjacency[b].append(a)
            if not adjacency or max(uses.values()) > 2 or any(len(v) != 2 for v in adjacency.values()):
                continue
            start = min(adjacency)
            order, previous, current = [start], None, start
            while True:
                nxt = next(i for i in adjacency[current] if i != previous)
                if nxt in order:
                    break
                order.append(nxt)
                previous, current = current, nxt
            if nxt != start or len(order) != len(adjacency):
                continue  # Multiple loops, holes and malformed borders are unsafe.
            outline = points[order]
            areas = [area(np.asarray(group[i].vertices)) for i in component]
            if any(a @ areas[0] <= 0 for a in areas):
                continue
            original_area = sum(np.linalg.norm(a) for a in areas)
            winding = area(outline)
            if abs(np.linalg.norm(winding)-original_area) > max(original_area*1e-5, 1e-8):
                continue
            if winding @ areas[0] < 0:
                outline = outline[::-1]
                winding = -winding
            winding /= np.linalg.norm(winding)
            # A robust interior kernel excludes folded/complex outlines and
            # numerically tiny lobes at either supported authoring scale.
            valid = True
            for scale in (100., 3.048):
                rounded = (outline*scale).astype(np.float32).astype(float)/scale
                center = rounded.mean(axis=0)
                edges = np.roll(rounded, -1, axis=0)-rounded
                cross = np.cross(edges, center-rounded) @ winding
                longest = np.maximum(np.linalg.norm(edges, axis=1), np.maximum(
                    np.linalg.norm(rounded-center, axis=1), np.linalg.norm(np.roll(rounded, -1, axis=0)-center, axis=1)))
                if np.min(cross) <= .0005 or np.min(cross/longest) <= .0005:
                    valid = False
                    break
            if not valid:
                continue
            for a, b in zip(outline, np.roll(outline, -1, axis=0)):
                outward = np.cross(b-a, winding)
                outward /= np.linalg.norm(outward)
                ribbon = np.asarray((a+outward*.001, b+outward*.001,
                                     b+outward*.002, a+outward*.002))
                if not is_solid.contains_prism(ribbon, winding, .00002):
                    valid = False
                    break
            if valid:
                members = {group[i].index for i in component}
                seeds.update(members)
                for member in members:
                    cut_neighbors[member].update(members-{member})
    # Include adjoining perpendicular cuts: preserving just one fragment can
    # still let its neighbour pull away from their common junction.
    lookup = {r.index: r for r in records}
    _, edges = portal_boundary_graph(records)
    neighbors = cut_neighbors
    for owners in edges.values():
        for owner in owners:
            neighbors[owner].update(owners-{owner})
    certified_seeds = set(seeds)
    selected = set()
    while seeds:
        first = min(seeds)
        component, queue = {first}, [first]
        while queue:
            for other in neighbors[queue.pop()]-component:
                component.add(other)
                queue.append(other)
        seeds.difference_update(component)
        cut_planes = {lookup[i].plane_index for i in component & certified_seeds}
        if len(cut_planes) < 2:
            continue
        normals = planes[sorted(cut_planes), :3]
        normals = normals/np.linalg.norm(normals, axis=1)[:, None]
        if np.any(np.abs(normals @ normals[0]) < 1-1e-12):
            continue
        if any(min(lookup[i].front_cluster, lookup[i].back_cluster) < 0
               or lookup[i].front_cluster == lookup[i].back_cluster for i in component):
            continue
        selected.update(component)
    return selected


def repair_shared_portal_boundaries(records, planes, selected, *,
                                    structure_vertices=(), is_solid=None,
                                    maximum_motion=.00002):
    """Solve each exact source corner once for all incident native planes.

    Truncate ill-conditioned directions instead of chasing the distant exact
    intersection of almost parallel planes. Exact structure contacts are pinned.
    Reject an entire connected component if its rounded correction can reverse
    a face or leave its original adjacent cluster volumes. Flags, plane IDs and
    source ordering are unchanged. Uncertifiable geometry is retained verbatim.
    """
    if (not selected or not np.isfinite(maximum_motion) or maximum_motion <= 0
            or not hasattr(is_solid, 'contains_prism')):
        return list(records)
    planes = np.asarray(planes, dtype=np.float64)
    if planes.ndim != 2 or planes.shape[1] != 4:
        return list(records)
    corners, _ = portal_boundary_graph(records)
    lookup = {r.index: r for r in records}
    pins = {tuple(p) for p in structure_vertices}
    proposals = {}
    for point, owners in corners.items():
        if not owners <= selected or point in pins:
            continue
        indices = sorted({lookup[i].plane_index for i in owners})
        if not indices or min(indices) < 0 or max(indices) >= len(planes):
            continue
        constraints = planes[indices]
        if not np.all(np.isfinite(constraints)):
            continue
        normals = constraints[:, :3]
        lengths = np.linalg.norm(normals, axis=1)
        if min(lengths) < 1e-12:
            continue
        normals = normals / lengths[:, None]
        distances = constraints[:, 3] / lengths
        original = np.asarray(point)
        residual = distances - normals @ original
        if np.max(np.abs(residual)) > maximum_motion:
            continue
        delta = np.linalg.lstsq(normals, residual, rcond=.001)[0]
        candidate = (original + delta).astype(np.float32).astype(np.float64)
        if (np.linalg.norm(candidate-original) > maximum_motion
                or np.max(np.abs(normals @ candidate-distances)) >= np.max(np.abs(residual))):
            continue
        proposals[point] = tuple(candidate)
    if not proposals:
        return list(records)
    # Components include corner-only contacts; either every incident portal
    # accepts its shared correction or every occurrence keeps the source point.
    neighbors = defaultdict(set)
    for point in proposals:
        for owner in corners[point]:
            neighbors[owner].update(corners[point] - {owner})
    rejected = set()
    for record in records:
        if record.index not in selected:
            continue
        before = np.asarray(record.vertices, dtype=np.float64)
        after = np.asarray([proposals.get(tuple(p), tuple(p)) for p in before])
        if np.array_equal(before, after):
            continue
        normal = planes[record.plane_index, :3]
        normal = normal / np.linalg.norm(normal)
        valid = True
        for face in record.polygons or (tuple(range(len(before))),):
            old, new = before[list(face)], after[list(face)]
            area = lambda p: np.cross(p-p.mean(axis=0), np.roll(p, -1, axis=0)-p.mean(axis=0)).sum(axis=0)
            if (area(old) @ area(new) <= 0
                    or np.min(np.linalg.norm(new-np.roll(new, -1, axis=0), axis=1)) <= 1e-10
                    or not is_solid.contains_prism(new, normal, maximum_motion,
                        allowed_clusters=(record.front_cluster, record.back_cluster))):
                valid = False
                break
            # A plane can remain inside its two cluster volumes while pulling
            # an edge out of the surrounding wall. Preserve complete enclosed
            # edge ribbons, not only coincident structure vertex contacts.
            for a, b in zip(range(len(old)), (*range(1, len(old)), 0)):
                if np.array_equal(old[[a, b]], new[[a, b]]):
                    continue
                enclosed = []
                for outline in (old, new):
                    p, q = outline[a], outline[b]
                    inward = np.cross(normal, q-p)
                    length = np.linalg.norm(inward)
                    if length <= 1e-16:
                        enclosed.append(False)
                        continue
                    inward *= .0001/length
                    ribbon = np.asarray((p-inward, q-inward, q+inward, p+inward))
                    enclosed.append(is_solid.contains_prism(ribbon, normal, .0001))
                if enclosed[0] and not enclosed[1]:
                    valid = False
                    break
            if not valid:
                break
        if not valid:
            rejected.add(record.index)
    pending = list(rejected)
    while pending:
        for other in neighbors[pending.pop()] - rejected:
            rejected.add(other)
            pending.append(other)
    accepted = {p: q for p, q in proposals.items() if not corners[p] & rejected}
    return [replace(r, vertices=tuple(accepted.get(tuple(p), tuple(p)) for p in r.vertices))
            if r.index in selected else r for r in records]


def source_portal_adjacency_disagreements(records, tree, radius=.001):
    """Diagnose native leaf transitions absent from the recorded portal graph.

    Trace a short line through each portal centre, splitting analytically at
    native BSP planes. This can resolve a thin leaf missed by fixed samples.
    Results are evidence for review, not permission to remove a source cluster.
    Only the centre rays are covered; an empty result is not a global proof.
    """
    if not tree or not np.isfinite(radius) or radius <= 0:
        return []
    planes = np.asarray(tree.get('planes', ()), dtype=np.float64)
    nodes, clusters = tree.get('nodes', ()), tree.get('clusters', ())
    if planes.ndim != 2 or planes.shape[1] != 4:
        return []
    connections = {tuple(sorted((r.front_cluster, r.back_cluster))) for r in records}
    disagreements = []
    for record in records:
        if not 0 <= record.plane_index < len(planes) or len(record.vertices) < 3:
            continue
        origin = np.asarray(record.vertices, dtype=np.float64).mean(axis=0)
        normal = planes[record.plane_index, :3]
        length = np.linalg.norm(normal)
        if not np.all(np.isfinite(origin)) or not np.isfinite(length) or length < 1e-12:
            continue
        direction = normal / length
        pending = [(0, -radius, radius)]
        intervals = []
        visits = 0
        while pending:
            visits += 1
            if visits > max(2*len(nodes)+1, 1):
                intervals = []
                break
            node, low, high = pending.pop()
            node &= 0xffffffff
            if node == 0xffffffff:
                intervals.append((low, high, -1))
            elif node & 0x80000000:
                leaf = node & 0x7fffffff
                intervals.append((low, high, clusters[leaf] if leaf < len(clusters) else -1))
            elif node < len(nodes):
                plane, back, front = nodes[node]
                if not 0 <= plane < len(planes) or not np.all(np.isfinite(planes[plane])):
                    intervals = []
                    break
                slope = planes[plane, :3] @ direction
                offset = planes[plane, :3] @ origin-planes[plane, 3]
                if abs(slope) < 1e-15:
                    pending.append((front if offset >= 0 else back, low, high))
                    continue
                crossing = -offset/slope
                if low < crossing < high:
                    first, second = (back, front) if slope > 0 else (front, back)
                    pending.extend(((first, low, crossing), (second, crossing, high)))
                else:
                    child = front if offset+slope*((low+high)*.5) >= 0 else back
                    pending.append((child, low, high))
            else:
                intervals = []
                break
        intervals.sort()
        for left, right in zip(intervals, intervals[1:]):
            a, b = left[2], right[2]
            if (a < 0 or b < 0 or a == b or abs(left[1]-right[0]) > 1e-12
                    or tuple(sorted((a, b))) in connections):
                continue
            disagreements.append(dict(portal=record.index, clusters=[int(a), int(b)],
                point=(origin+direction*left[1]).tolist(),
                intervals=[list(left[:2]), list(right[:2])]))
    return disagreements
