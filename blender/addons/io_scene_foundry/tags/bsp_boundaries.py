"""Repair native BSP boundaries before restoring separate cluster objects."""
import bmesh
import bpy
import numpy as np

from .. import utils


OWNER = '.foundry_import_cluster'


def repair_separate_clusters(objects, repair):
    """Run the merged repair once, retaining each original object's faces.

    Native clusters share a coordinate basis. Join copies so that topology
    repair can see neighbouring clusters, then transfer the repaired faces
    back to the original objects. Ownership is import working data only.
    Original objects, transforms, parents and collections remain untouched.
    """
    if not objects:
        return
    if len(objects) == 1:
        repair(objects[0])
        return
    if any(ob.matrix_world != objects[0].matrix_world for ob in objects):
        raise ValueError('Native BSP clusters must share a coordinate basis')
    meshes, names, pieces = [], [], []
    try:
        copies = []
        for owner, ob in enumerate(objects, 1):
            clone = ob.copy()
            names.append(clone.name)
            clone.data = ob.data.copy()
            meshes.append(clone.data)
            if clone.data.attributes.get(OWNER) is not None:
                raise ValueError('Unexpected native BSP working ownership data')
            attr = clone.data.attributes.new(OWNER, 'INT', 'FACE')
            attr.data.foreach_set('value', np.full(len(clone.data.polygons), owner, dtype=np.int32))
            copies.append(clone)
        working = utils.join_objects(copies, cleanup_geometry=False, preserve_special_faces=True)
        repair(working)
        attr = working.data.attributes.get(OWNER)
        if attr is None:
            raise ValueError('BSP boundary repair lost cluster ownership')
        identities = np.empty(len(working.data.polygons), dtype=np.int32)
        attr.data.foreach_get('value', identities)
        if np.any((identities < 1) | (identities > len(objects))):
            raise ValueError('BSP boundary repair produced an unowned face')
        for owner, ob in enumerate(objects, 1):
            mesh = working.data.copy()
            pieces.append(mesh)
            bm = bmesh.new()
            normals = mesh.has_custom_normals
            try:
                bm.from_mesh(mesh)
                if normals:
                    utils.save_loop_normals(bm, mesh)
                bm.faces.ensure_lookup_table()
                bmesh.ops.delete(bm, geom=[face for i, face in enumerate(bm.faces)
                                         if identities[i] != owner], context='FACES')
                bmesh.ops.delete(bm, geom=[v for v in bm.verts if not v.link_faces], context='VERTS')
                bm.to_mesh(mesh)
            finally:
                bm.free()
            if normals:
                utils.apply_loop_normals(mesh)
            mesh.attributes.remove(mesh.attributes[OWNER])
            utils.calc_face_prop_counts(mesh)
        # Commit only after every repaired piece and ownership check succeeds.
        old_meshes = {ob.data for ob in objects}
        for ob, mesh in zip(objects, pieces):
            mesh.name = ob.data.name + '_stitched'
            ob.data = mesh
        for mesh in old_meshes:
            if mesh.users == 0:
                bpy.data.meshes.remove(mesh)
    finally:
        for name in names:
            ob = bpy.data.objects.get(name)
            if ob is not None:
                bpy.data.objects.remove(ob, do_unlink=True)
        for mesh in [*meshes, *pieces]:
            if mesh.users == 0:
                bpy.data.meshes.remove(mesh)
