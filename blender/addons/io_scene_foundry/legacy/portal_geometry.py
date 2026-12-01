"""Stabilize H1 portal planes in final JMS coordinates, before serialization."""
from dataclasses import replace
from collections import defaultdict

import numpy as np


def planarize_halo1_portals(asset, tolerance=0.025, *, portal_groups=None):
    """Project compiler-roundoff onto one best-fit plane per connected portal.

    JMS units are 100 per tag world unit. Do this after export transforms:
    projecting in Blender first reintroduces float32 error during conversion.
    Do not flatten deliberately non-planar geometry or move structure vertices.
    """
    if asset.version != 8200:
        return 0
    if portal_groups is not None:
        return _planarize_portal_groups(asset, portal_groups, tolerance)
    parents = {}
    protected = set()

    def root(index):
        parents.setdefault(index, index)
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    for triangle in asset.triangles:
        name = asset.materials[triangle.material].name.lower()
        if not name.startswith(('+portal', '+exactportal')):
            protected.update(triangle.vertices)
            continue
        a, b, c = triangle.vertices
        parents[root(b)] = root(a)
        parents[root(c)] = root(a)
    groups = {}
    for index in parents:
        groups.setdefault(root(index), []).append(index)
    corrected = 0
    for indices in groups.values():
        if len(indices) < 4 or protected.intersection(indices):
            continue
        points = np.array([asset.vertices[i].position for i in indices], dtype=np.float64)
        if not np.all(np.isfinite(points)):
            continue
        center = points.mean(axis=0)
        _, singular, axes = np.linalg.svd(points-center, full_matrices=False)
        if singular[1] <= 1e-10:
            continue
        normal = axes[-1]
        distances = (points-center) @ normal
        error = float(np.max(np.abs(distances)))
        if error <= 1e-10 or error > tolerance:
            continue
        projected = points - np.outer(distances, normal)
        for index, position in zip(indices, projected):
            asset.vertices[index] = replace(asset.vertices[index], position=tuple(position))
        corrected += 1
    return corrected


def _planarize_portal_groups(asset, portal_groups, tolerance):
    """Fit evaluated portal patches without losing smoothing-split adjacency.

    Groups are transient triangle ranges supplied by the exporter, never saved
    source-tag geometry. Exact position copies share one solution across all
    incident patches. Structure contacts and uncorrectable patches pin their
    corners. All checks include Tool's float32 coordinate conversion.
    """
    positions = np.asarray([v.position for v in asset.vertices], dtype=np.float64)
    portal_faces = {i for i, t in enumerate(asset.triangles)
                    if asset.materials[t.material].name.lower().startswith(('+portal', '+exactportal'))}
    pinned = {tuple(positions[i]) for f, t in enumerate(asset.triangles)
              if f not in portal_faces for i in t.vertices}
    patches = []
    for group in portal_groups:
        faces = sorted(set(group) & portal_faces)
        # Normal/UV copies have different JMS indices, but identical positions.
        edges = defaultdict(list)
        neighbors = defaultdict(set)
        for face in faces:
            keys = [tuple(positions[i]) for i in asset.triangles[face].vertices]
            for a, b in zip(keys, (*keys[1:], keys[0])):
                if a != b:
                    edges[tuple(sorted((a, b)))].append(face)
        for owners in edges.values():
            for face in owners:
                neighbors[face].update(owners)
        pending = set(faces)
        while pending:
            component = {min(pending)}
            todo = list(component)
            pending.difference_update(component)
            while todo:
                added = neighbors[todo.pop()] & pending
                pending.difference_update(added)
                component.update(added)
                todo.extend(added)
            indices = sorted({i for f in component for i in asset.triangles[f].vertices})
            keys = list(dict.fromkeys(tuple(positions[i]) for i in indices))
            points = np.asarray(keys)
            if len(points) < 4 or not np.all(np.isfinite(points)):
                pinned.update(keys)
                continue
            center = points.mean(axis=0)
            _, singular, axes = np.linalg.svd(points-center, full_matrices=False)
            normal = axes[-1]
            error = np.max(np.abs((points-center) @ normal))
            # A genuinely folded authored object must not become one plane.
            roundoff = max(float(np.max(np.abs(np.spacing(points.astype(np.float32))))) * 8, 1e-8)
            if singular[1] <= 1e-10 or error > min(tolerance, roundoff):
                pinned.update(keys)
                continue
            patches.append((indices, sorted(component), keys, normal, normal @ center))
    owners = defaultdict(set)
    copies = defaultdict(set)
    for patch, (indices, _, keys, _, _) in enumerate(patches):
        for key in keys:
            owners[key].add(patch)
        for index in indices:
            copies[tuple(positions[index])].add(index)
    projected = positions.copy()
    for key, incident in owners.items():
        if key in pinned:
            continue
        normals = np.asarray([patches[p][3] for p in sorted(incident)])
        distances = np.asarray([patches[p][4] for p in sorted(incident)])
        point = np.asarray(key)
        delta = np.linalg.lstsq(normals, distances-normals @ point, rcond=.001)[0]
        if np.linalg.norm(delta) <= tolerance:
            projected[list(copies[key])] = point+delta
    rejected = set()
    for patch, (indices, faces, keys, normal, distance) in enumerate(patches):
        # Test serialized coordinate precision, rather than accepting only a
        # smaller double-precision residual that vanishes when Tool reads JMS.
        triangles = np.asarray([asset.triangles[f].vertices for f in faces])
        old = positions[triangles].astype(np.float32)/np.float32(100)
        new = projected[triangles].astype(np.float32)/np.float32(100)
        old_cross = np.cross(old[:, 1]-old[:, 0], old[:, 2]-old[:, 0]).astype(np.float64)
        new_cross = np.cross(new[:, 1]-new[:, 0], new[:, 2]-new[:, 0]).astype(np.float64)
        old_lengths = np.linalg.norm(old_cross, axis=1)
        new_lengths = np.linalg.norm(new_cross, axis=1)
        if (np.any(new_lengths <= np.maximum(old_lengths*1e-6, 1e-16))
                or np.any(np.sum(old_cross*new_cross, axis=1) <= 0)):
            rejected.add(patch)
            continue
        old_error = np.linalg.norm(np.cross(old_cross/old_lengths[:, None], normal), axis=1).max()
        new_error = np.linalg.norm(np.cross(new_cross/new_lengths[:, None], normal), axis=1).max()
        if new_error > old_error + 1e-10:
            rejected.add(patch)
    # Commit connected patches atomically. Rejecting one side cannot tear a
    # shared boundary while the other side keeps its proposed displacement.
    neighbors = defaultdict(set)
    for incident in owners.values():
        for patch in incident:
            neighbors[patch].update(incident)
    pending = list(rejected)
    while pending:
        for other in neighbors[pending.pop()] - rejected:
            rejected.add(other)
            pending.append(other)
    corrected = 0
    for patch, (indices, _, _, _, _) in enumerate(patches):
        if patch in rejected or np.array_equal(projected[indices], positions[indices]):
            continue
        for index in indices:
            asset.vertices[index] = replace(asset.vertices[index], position=tuple(projected[index]))
        corrected += 1
    return corrected
