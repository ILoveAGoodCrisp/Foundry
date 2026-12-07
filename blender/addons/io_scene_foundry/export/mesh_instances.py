"""Collect evaluated Geometry Nodes meshes and their placements for export."""
from collections import defaultdict
from itertools import product
from types import SimpleNamespace

import bpy
import numpy as np

from .. import utils


def is_decorator_geometry(instance, preview_sources=None):
    """Placement carriers and their previews belong to the decorator exporter."""
    objects = [instance.object.original]
    if instance.is_instance and instance.parent is not None:
        objects.append(instance.parent.original)
    if any(utils.is_decorator_cloud(ob) for ob in objects):
        return True
    if preview_sources is None:
        preview_sources = utils.decorator_preview_sources()
    return bool(preview_sources.intersection(objects))


def _has_geometry_nodes(ob):
    return any(mod.type == 'NODES' and mod.show_viewport and mod.node_group for mod in ob.modifiers)


class EvaluatedMeshInstances:
    def __init__(self, temporary_meshes):
        self.temporary_meshes = temporary_meshes
        self.meshes = {}
        self.placements = defaultdict(int)

    def prepare_proxy(self, proxy, instance):
        evaluated = instance.object
        if evaluated.type != 'MESH':
            return proxy.type != 'POINTCLOUD'

        if proxy.type != 'POINTCLOUD' and evaluated.data == proxy.eval_ob.data:
            # A node graph can output a mesh, instances, or both. Keep any
            # surface on the carrier and let the depsgraph supply the copies.
            if (not evaluated.data.polygons and _has_geometry_nodes(evaluated)
                    and evaluated.evaluated_geometry().instance_references()):
                return False
            if (not instance.is_instance or instance.parent is None or not _has_geometry_nodes(instance.parent)
                    or getattr(proxy.data, 'shape_keys', None) is not None):
                return True

        if not evaluated.data.polygons:
            return False

        # A synthetic dupli object is transient. Its instance_object points to
        # the evaluated carrier, which can have an entirely different mesh.
        # Snapshot each mesh once while instance.object still points to it.
        key = (proxy.ob, evaluated.data)
        snapshot = self.meshes.get(key)
        if snapshot is None:
            snapshot = self.meshes[key] = self._snapshot(proxy.ob, evaluated)

        proxy.data, proxy.mesh_bounds, proxy.material_slots = snapshot
        proxy.type = 'MESH'
        proxy.eval_ob = None
        proxy.modifiers = ()
        if instance.is_instance:
            # Tool resolves sibling meshes by name, so each placement needs a
            # distinct name even when all placements use the same mesh data.
            source = proxy.name
            while True:
                self.placements[source] += 1
                name = f'{source} instance {self.placements[source]}'
                if name not in bpy.data.objects:
                    proxy.name = name
                    break
        return True

    def _snapshot(self, source, evaluated):
        mesh = evaluated.data.copy()
        self.temporary_meshes.add(mesh)
        if source.type == 'POINTCLOUD':
            # Clouds store face settings separately from their generated mesh.
            for name in tuple(mesh.nwo.keys()):
                del mesh.nwo[name]
            for name, value in source.data.nwo.items():
                if name != 'face_props':
                    mesh.nwo[name] = value
            for prop in source.data.nwo.face_props:
                utils.face_attributes.copy(source.data, prop, mesh)
        elif 'nwo' in source.data:
            # Keep the authored definitions of the face attributes carried
            # through evaluation, without reassigning their polygon masks.
            if 'nwo' in mesh:
                del mesh['nwo']
            mesh['nwo'] = source.data['nwo']

        vertices = np.empty((len(mesh.vertices), 3), dtype=np.float32)
        mesh.vertices.foreach_get('co', vertices.ravel())
        bounds = tuple(product(*zip(vertices.min(axis=0), vertices.max(axis=0))))
        materials = tuple(SimpleNamespace(material=slot.material.original if slot.material else None)
                          for slot in evaluated.material_slots)
        return mesh, bounds, materials
