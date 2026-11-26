"""Read a triangulated PCA pose without changing evaluated shape-key data."""
from contextlib import contextmanager
import bmesh
import bpy
import numpy as np

from ..exceptions import ExportCancelled
from ..tags.pca_mapping import CORNER_ID, source_mesh_index


@contextmanager
def without_pca_skinning(objects):
    modifiers = {modifier for ob in objects for modifier in ob.modifiers
                 if modifier.type == 'ARMATURE' and modifier.show_viewport}
    try:
        for modifier in modifiers:
            modifier.show_viewport = False
        yield
    finally:
        for modifier in modifiers:
            modifier.show_viewport = True


def bind_cinematic_pca_meshes(render_model, objects):
    """Use the vertex keys of the actor's referenced render tag for PCA matching."""
    reference = render_model.tag_path.RelativePathWithExtension
    mapped = [(ob, source_mesh_index(ob.data, reference)) for ob in objects]
    if not any(index is not None for _, index in mapped):
        return
    geometry = render_model.tag.root().field('render geometry').as_struct()
    meshes = render_model.block(geometry, 'meshes')
    names = {render_model.value(row, 'key'): render_model.value(row, 'name')
             for row in render_model.block(geometry, 'shapeNames')}
    keys_by_index = {}
    for ob, index in mapped:
        if index is None:
            continue
        if index not in keys_by_index:
            if not 0 <= index < len(meshes):
                raise ExportCancelled(f'PCA mesh [{ob.name}] no longer matches its referenced render model')
            mesh = meshes[index]
            if not mesh.field('mesh flags').get_flag('mesh is PCA'):
                raise ExportCancelled(
                    f'PCA mesh [{ob.name}] requires a render model compiled with facial PCA enabled')
            rows = render_model.block(mesh, 'vertex keys')
            keys_by_index[index] = np.asarray([(render_model.value(row, 'key1'), render_model.value(row, 'key2'))
                                               for row in rows], dtype=np.int32)
        keys = keys_by_index[index]
        if not len(keys):
            raise ExportCancelled(f'PCA mesh [{ob.name}] has no vertex keys in its referenced render model')
        shape_keys = set(keys[:, 1])
        if len(shape_keys) == 1:
            ob.name = names.get(next(iter(shape_keys))) or ob.name
        else:
            from ..tags.source_shapes_blender import SHAPE_KEY, SHAPE_NAME
            shape = ob.ob.get(SHAPE_KEY)
            if shape not in shape_keys:
                raise ExportCancelled(f'PCA mesh [{ob.name}] combines multiple source shapes. Import it with source shapes separated')
            ob.name = names.get(shape) or ob.ob.get(SHAPE_NAME, ob.name)
            keys = keys.copy()
            keys[keys[:, 1] != shape, 0] = -1
        ob.pca_source_keys = keys[:, 0]


def cinematic_pca_vertex_ids(mesh, source_keys):
    corner_ids = mesh.attributes.get(CORNER_ID)
    if corner_ids is None or corner_ids.domain != 'CORNER':
        raise ExportCancelled(f'PCA mesh [{mesh.name}] is missing its source corner mapping. Reimport the actor render mesh')
    ids = np.empty(len(mesh.loops), dtype=np.int32)
    corner_ids.data.foreach_get('value', ids)
    mapped = (ids > 0) & (ids <= len(source_keys))
    packed = np.full(len(ids), -1, dtype=np.int32)
    packed[mapped] = source_keys[ids[mapped] - 1]
    # Tool counts every matched key. Emit each source key once even where
    # the same authored vertex occurs on several exported triangle corners.
    first = np.unique(packed, return_index=True)[1]
    unique = np.full(len(ids), -1, dtype=np.int32)
    unique[first] = packed[first]
    return np.column_stack((unique >> 8, unique & 0xFF)).astype(np.float32)


@contextmanager
def pca_sample_mesh(ob, depsgraph, quad_method, ngon_method, *, reference_positions=None, reference_indices=None):
    evaluated = ob.evaluated_get(depsgraph)
    mesh = evaluated.to_mesh(preserve_all_data_layers=True, depsgraph=depsgraph)
    triangulated = None
    try:
        if reference_positions is not None and len(mesh.vertices) != len(reference_positions):
            raise ValueError(f'PCA mesh {ob.name!r} changes vertex count between its reference mesh and animation')
        if any(p.loop_total != 3 for p in mesh.polygons):
            bm = bmesh.new()
            try:
                bm.from_mesh(mesh)
                # Beauty/shortest-diagonal triangulation is pose-dependent.
                # Choose diagonals in the same coordinates as the reference
                # mesh, then restore this frame before calculating normals.
                if reference_positions is not None:
                    animated_positions = [v.co.copy() for v in bm.verts]
                    for vertex, position in zip(bm.verts, reference_positions):
                        vertex.co = position
                    bm.normal_update()
                bmesh.ops.triangulate(bm, faces=bm.faces, quad_method=quad_method, ngon_method=ngon_method)
                if reference_positions is not None:
                    for vertex, position in zip(bm.verts, animated_positions):
                        vertex.co = position
                    bm.normal_update()
                # Writing back into the evaluated mesh also writes its shape-key
                # layers. Blender then accumulates those changes on later poses.
                # A fresh mesh has no shape-key datablock to modify.
                triangulated = bpy.data.meshes.new('Foundry PCA sample')
                bm.to_mesh(triangulated)
                mesh = triangulated
            finally:
                bm.free()
        if reference_indices is not None:
            indices = [loop.vertex_index for loop in mesh.loops]
            if len(indices) != len(reference_indices) or any(a != b for a, b in zip(indices, reference_indices)):
                raise ValueError(
                    f'PCA mesh {ob.name!r} changes triangle topology or corner order during animation. '
                    'Apply topology-changing modifiers in the reference pose before exporting PCA.')
        yield mesh
    finally:
        if triangulated is not None:
            bpy.data.meshes.remove(triangulated)
        evaluated.to_mesh_clear()
