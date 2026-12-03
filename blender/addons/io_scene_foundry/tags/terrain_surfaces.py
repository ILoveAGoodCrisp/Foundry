"""Saved Reach terrain materials and the painted faces in BSP world space."""
from pathlib import Path

import numpy as np

from .backend import read_only_tags
from .prefab import ReachGeometryDocument
from .scenario_volumes import fingerprint


def material_slots(document):
    slots = {}
    for index, row in enumerate(document.block(document.tag.root(), 'materials')):
        ref = document.reference(row, 'render method')
        if ref and ref.Extension.lower() == 'shader_terrain':
            slots[index] = Path(ref.RelativePathWithExtension).as_posix()
    return slots


def material_faces(mesh, slots):
    indices = np.asarray(mesh['indices'], dtype=np.int32).reshape(-1)
    ranges = []
    for part in mesh['parts']:
        if part['material_index'] in slots and part['index_count']:
            start, count = part['index_start'], part['index_count']
            if start < 0 or count < 0 or start + count > len(indices) or count % 3:
                raise ValueError('A terrain material has an invalid triangle range in this BSP.')
            ranges.append(indices[start:start + count])
    if not ranges:
        return None
    faces = np.concatenate(ranges).reshape(-1, 3)
    a, b, c = faces.T
    faces = faces[(a != b) & (a != c) & (b != c)]
    if not len(faces):
        return None
    verts, remap = np.unique(faces.reshape(-1), return_inverse=True)
    positions = np.asarray(mesh['positions'], dtype=np.float32).reshape(-1, 3)
    uvs = np.asarray(mesh['texcoords'], dtype=np.float32).reshape(-1, 2)
    if verts[0] < 0 or verts[-1] >= min(len(uvs), len(positions)):
        raise ValueError('A terrain face is missing its position or primary UV coordinates.')
    positions, uvs = positions[verts], uvs[verts]
    if not np.isfinite(positions).all() or not np.isfinite(uvs).all():
        raise ValueError('A saved terrain face has invalid positions or UV coordinates.')
    uvs[:, 1] = 1. - uvs[:, 1]
    return positions, uvs, remap.astype(np.int32).reshape(-1, 3)


def read_surface(root, relative, shader, expected_stamp):
    root = Path(root).resolve()
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or path.suffix.lower() != '.scenario_structure_bsp':
        raise ValueError('Choose a BSP in this project.')
    if fingerprint(path) != expected_stamp:
        raise ValueError('The saved BSP changed. Reload Cluster Data before painting.')
    positions, uvs, faces = [], [], []
    vertex_count = 0
    with read_only_tags(), ReachGeometryDocument(path, root) as doc:
        slots = {i for i, material in material_slots(doc).items() if Path(material) == Path(shader)}
        if not slots:
            raise ValueError('The chosen terrain material is missing from this BSP.')
        meshes = doc.decode_render_meshes()
        definitions = [int(doc.value(row, 'mesh index')) for row in doc._instance_definition_block()]
        placements = {i: [None] for i in set(doc.cluster_mesh_indices()) if i >= 0}
        for instance in doc.instances():
            if not 0 <= instance.definition_index < len(definitions):
                raise ValueError('A BSP instance refers to a missing mesh definition.')
            placements.setdefault(definitions[instance.definition_index], []).append(instance)
        for index, instances in placements.items():
            if not 0 <= index < len(meshes):
                raise ValueError('A BSP placement refers to a missing render mesh.')
            part = material_faces(meshes[index], slots)
            if part is None:
                continue
            vertices, texcoords, triangles = part
            for instance in instances:
                points, winding = vertices, triangles
                if instance is not None:
                    axes = np.asarray((instance.forward, instance.left, instance.up), dtype=np.float32) * instance.scale
                    points = vertices @ axes + np.asarray(instance.position, dtype=np.float32)
                    if not np.isfinite(points).all():
                        raise ValueError('A terrain instance has an invalid world transform.')
                    if np.linalg.det(axes) < 0:
                        winding = triangles[:, ::-1]
                positions.append(points)
                uvs.append(texcoords)
                faces.append(winding + vertex_count)
                vertex_count += len(points)
    if fingerprint(path) != expected_stamp:
        raise ValueError('The BSP changed while loading the paint surface. Reload Cluster Data.')
    if not faces:
        raise ValueError('This material has no placed terrain faces in the selected BSP.')
    return np.concatenate(positions), np.concatenate(uvs), np.concatenate(faces)
