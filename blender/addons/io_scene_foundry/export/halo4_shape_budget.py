"""Keep Halo 4 model GR2 inputs within Tool's shape-name table capacity."""
from collections import defaultdict
from contextlib import contextmanager
from copy import copy

import numpy as np

from ..exceptions import ExportCancelled
from .export_info import MeshType


# Halo 4 Tool emits two shape-name rows per input render mesh.
MAX_RENDER_MESHES = 4096
MAX_MESH_VERTICES = 65535
VERTEX_CHANNELS = ('positions', 'normals', 'bone_weights', 'bone_indices',
                   'lighting_texcoords', 'vertex_ids', 'tension', 'pca_mask')
LAYER_CHANNELS = ('texcoords', 'vertex_colors')


def _layout(array):
    return None if array is None else (array.dtype.str, array.shape[1:])


def _key(node):
    mesh = node.mesh
    return (
        node.region, node.permutation, node.ob.parent_type, node.ob.parent_bone,
        tuple(tuple(row) for row in node.matrix_world),
        tuple(tuple(row) for row in node.matrix_local),
        repr(sorted(node.props.items())), node.negative_scaling,
        bool(mesh.vertex_weighted), tuple(node.bone_bindings) if mesh.vertex_weighted else (),
        tuple(mesh.materials),
        tuple(_layout(getattr(mesh, name)) for name in VERTEX_CHANNELS),
        tuple(tuple(_layout(layer) for layer in getattr(mesh, name)) for name in LAYER_CHANNELS),
        tuple(sorted((name, _layout(prop.array)) for name, prop in mesh.face_properties.items())),
    )


def _merge(first, second):
    """Append prepared triangles, keeping their vertex buffers and material ranges."""
    merged = copy(first)
    for name in VERTEX_CHANNELS:
        left, right = getattr(first, name), getattr(second, name)
        if left is not None:
            if name == 'vertex_ids':
                # These are per-mesh face/corner IDs. Keep the two ranges disjoint.
                right = right.copy()
                right[:, 0] += np.floor(left[:, 0].max()) + 1
            setattr(merged, name, np.concatenate((left, right)))
    for name in LAYER_CHANNELS:
        setattr(merged, name, [np.concatenate((a, b)) for a, b in zip(getattr(first, name), getattr(second, name))])
    merged.indices = np.concatenate((first.indices, second.indices + first.num_vertices))
    merged.num_vertices = first.num_vertices + second.num_vertices
    merged.num_indices = first.num_indices + second.num_indices
    triangles = first.num_indices // 3
    merged.groups = [*first.groups, *((material, index, (start + triangles, count))
                                     for material, index, (start, count) in second.groups)]
    merged.face_properties = {}
    for name, prop in first.face_properties.items():
        merged.face_properties[name] = copy(prop)
        merged.face_properties[name].array = np.concatenate((prop.array, second.face_properties[name].array))
    return merged


@contextmanager
def fit_shape_name_budget(export):
    """Pack compatible reconstructed surfaces only when the model needs it."""
    scene = export.virtual_scene
    groups = defaultdict(list)
    render_meshes = 0
    parent_objects = set(scene.object_parent_dict.values())
    for group_name, nodes in export.model_groups.items():
        for node in nodes:
            if node.tag_type != 'render' or node.mesh is None:
                continue
            render_meshes += 1
            ob = node.ob
            # Keep instanced, deforming, and independently parented nodes separate.
            if (node.props.get('bungie_mesh_type') != MeshType.default.value
                    or ob in parent_objects or ob.ob in parent_objects or node.for_pca
                    or ob.data.shape_keys is not None or len(node.mesh.siblings) != 1
                    or node.mesh.proxies or 'foundry_source_shape_name' not in ob.ob):
                continue
            groups[(group_name, scene.object_parent_dict.get(ob), _key(node))].append(node)
    excess = render_meshes - MAX_RENDER_MESHES
    if excess <= 0:
        yield
        return

    pairs = []
    for (group_name, _, _), nodes in groups.items():
        nodes.sort(key=lambda node: (node.mesh.num_vertices, node.name))
        for first, second in zip(nodes[::2], nodes[1::2]):
            vertices = first.mesh.num_vertices + second.mesh.num_vertices
            if vertices <= MAX_MESH_VERTICES:
                pairs.append((vertices, group_name, first, second))
    if len(pairs) < excess:
        raise ExportCancelled(f'Halo 4 Tool supports {MAX_RENDER_MESHES:,} render meshes per model. '
                              f'This export has {render_meshes:,} and only {len(pairs):,} compatible pairs. '
                              'Combine compatible render meshes or reduce the render scope.')

    pairs.sort(key=lambda pair: (pair[0], pair[1], pair[2].name, pair[3].name))
    dropped = set()
    original_meshes = []
    try:
        for _, _, first, second in pairs[:excess]:
            original_meshes.append((first, first.mesh, first.granny_vertex_data))
            first.mesh = _merge(first.mesh, second.mesh)
            first.rebuild_granny_mesh(scene)
            dropped.add(second)
        original_groups = export.model_groups.copy()
        for group_name, nodes in export.model_groups.items():
            export.model_groups[group_name] = [node for node in nodes if node not in dropped]
        print(f'--- Packed {excess:,} compatible render meshes to fit the Halo 4 shape-name table')
        try:
            yield
        finally:
            export.model_groups = original_groups
    finally:
        for node, mesh, granny_vertices in original_meshes:
            node.mesh = mesh
            node.granny_vertex_data = granny_vertices
