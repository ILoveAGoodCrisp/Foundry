"""Build the author hierarchy required by H3/ODST ASS model compilation."""
from copy import deepcopy

from mathutils import Matrix, Quaternion, Vector

from ..exceptions import ExportCancelled
from .ass_format import Instance, Transform


def model_hierarchy(asset, bone_count):
    """Keep canonical tag bones beneath a common, discarded export origin.

    Input records start with the scene wrapper, followed by the skeleton.
    ASS requires source bone prefixes even when the tag uses unprefixed names.
    Rigid model instances must inherit from a compiled bone, not the origin.
    """
    for bone in asset.instances[1:bone_count + 1]:
        bone.name = 'b_' + bone.name

    # Every render mesh and marker must remain in the selected actor's scope.
    for instance in asset.instances:
        if instance.parent >= 0:
            instance.parent += 1
        instance.bones = tuple(b + 1 if b >= 0 else b for b in instance.bones)
    asset.instances[0].name = 'Scene Root'
    asset.instances.insert(1, Instance(-1, 'b_root', 0, 0, 0, Transform(), Transform()))

    world = {}
    for index in asset.instance_order():
        instance = asset.instances[index]
        value = instance.local
        matrix = Matrix.LocRotScale(Vector(value.translation),
                                   Quaternion((value.rotation[3], *value.rotation[:3])),
                                   Vector(value.scale))
        world[index] = world[instance.parent] @ matrix if instance.parent >= 0 else matrix

    rigid_geometries = {}
    for index, instance in enumerate(asset.instances):
        if not instance.name.startswith('%') or instance.geometry < 0:
            continue
        if len(instance.bones) != 1 or not 2 <= instance.bones[0] < bone_count + 2:
            raise ExportCancelled(f'{instance.name}: ASS model instances must be bound to exactly one bone')
        parent = instance.bones[0]
        local = world[parent].inverted() @ world[index]
        location, rotation, scale = local.decompose()
        instance.parent = parent
        instance.local = Transform((rotation.x, rotation.y, rotation.z, rotation.w),
                                   tuple(location), tuple(scale))
        # Keep a shared skinned mesh intact if an ordinary mesh also uses it.
        # Rigid instances can share a separate unskinned geometry definition.
        geometry_index = rigid_geometries.get(instance.geometry)
        if geometry_index is None:
            geometry = deepcopy(asset.geometries[instance.geometry])
            for vertex in geometry.vertices:
                vertex.influences = ()
            geometry.node_indices = []
            geometry_index = len(asset.geometries)
            rigid_geometries[instance.geometry] = geometry_index
            asset.geometries.append(geometry)
        instance.geometry = geometry_index
        instance.bones = ()
