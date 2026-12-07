"""Editable legacy movement controls, independent of exported skeleton nodes."""
import math
import bpy
from mathutils import Matrix, Vector, Quaternion

from .. import import_transform, utils

GAMES = {'halo1', 'halo2', 'halo3', 'halo3odst'}


def controller_bone(armature):
    armature = getattr(armature, 'ob', armature)
    name = armature.nwo.biped_controller_bone
    return armature.pose.bones.get(name) if name else None


def ensure_controller(armature, *, add_shape=True):
    from ..tools.rigging import ensure_imported_control_shapes

    existing = controller_bone(armature)
    if existing is not None:
        if add_shape:
            ensure_imported_control_shapes(armature, existing)
        return existing.name
    utils.set_object_mode(bpy.context)
    utils.set_active_object(armature)
    armature.select_set(True)
    bpy.ops.object.mode_set(mode='EDIT')
    try:
        bones = armature.data.edit_bones
        roots = [bone for bone in bones if bone.parent is None]
        controller = bones.new('pedestal')
        controller.tail = (0, max(import_transform.scale_factor(), .001), 0)
        controller.matrix = import_transform.rotation_matrix()
        controller.use_deform = True
        name = controller.name
        for bone in roots:
            matrix = bone.matrix.copy()
            bone.parent = controller
            bone.use_connect = False
            bone.matrix = matrix
    finally:
        bpy.ops.object.mode_set(mode='OBJECT')
    armature.nwo.biped_controller_bone = name
    pedestal = armature.pose.bones[name]
    pedestal.rotation_mode = 'QUATERNION'
    if add_shape:
        ensure_imported_control_shapes(armature, pedestal)
    return name


class NWO_OT_AddBipedController(bpy.types.Operator):
    bl_idname = 'nwo.add_biped_controller'
    bl_label = 'Add Biped Controller'
    bl_description = 'Generate and assign a pedestal movement control with a custom shape'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        nwo = context.scene.nwo
        armature = nwo.main_armature
        if (armature is None or armature.type != 'ARMATURE' or not armature.is_editable
                or not armature.data.is_editable or armature.hide_select
                or armature.name not in context.view_layer.objects
                or not armature.visible_get(view_layer=context.view_layer)):
            cls.poll_message_set('Assign a visible, editable armature in Model Skeleton')
            return False
        project = utils.get_project(nwo.scene_project)
        if project is None or project.game not in GAMES:
            return False
        controller = controller_bone(armature)
        if controller is not None and controller.custom_shape is not None:
            cls.poll_message_set('The assigned Biped Controller already has a custom shape')
            return False
        return True

    def execute(self, context):
        armature = context.scene.nwo.main_armature
        view_layer = context.view_layer
        active = view_layer.objects.active
        selected = armature.select_get(view_layer=view_layer)
        mode = context.mode
        try:
            ensure_controller(armature)
        finally:
            view_layer.objects.active = active
            armature.select_set(selected, view_layer=view_layer)
            if context.mode != mode:
                utils.restore_mode(mode)
        return {'FINISHED'}


def movement_matrices(movement, frame_count, *, current_heading=True, fixed_axes=False):
    """One initial identity followed by the native movement deltas, in cm."""
    from ..tags.animation_resource import FrameInfoType
    absolute = movement.frame_info_type == FrameInfoType.XYZ_ABSOLUTE
    position = Vector((0, 0, 0))
    rotation = Quaternion((1, 0, 0, 0))
    result = [Matrix.Identity(4)]
    for translation, delta in zip(movement.translations, movement.rotations):
        next_rotation = rotation if absolute else (rotation @ delta).normalized()
        if absolute:
            position = translation.copy()
        else:
            position += translation if fixed_axes else (next_rotation if current_heading else rotation) @ translation
        rotation = next_rotation
        result.append(Matrix.LocRotScale(position, rotation, Vector((1, 1, 1))))
    return [result[min(index, len(result)-1)].copy() for index in range(frame_count)]


def sampled_controller(armature, object_world, reference, export_rotation):
    """Express object motion and the optional bone delta in Halo's basis."""
    bone = controller_bone(armature)
    delta = bone.matrix @ bone.bone.matrix_local.inverted_safe() if bone else Matrix.Identity(4)
    return export_rotation @ reference.inverted_safe() @ object_world @ delta @ export_rotation.inverted_safe()


def controller_channels(matrix, movement):
    """Unselected movement components remain in the skeletal root pose."""
    position = matrix.translation.copy()
    rotation = matrix.to_quaternion()
    if movement in {'xy', 'xyyaw'}:
        position.z = 0
    if movement == 'xy':
        rotation = Quaternion((1, 0, 0, 0))
    elif movement in {'xyyaw', 'xyzyaw'}:
        rotation = Quaternion((0, 0, 1), math.atan2(matrix[1][0], matrix[0][0]))
    return Matrix.LocRotScale(position, rotation, Vector((1, 1, 1)))


def curved_xy(matrices):
    if len(matrices) < 3:
        return False
    start = matrices[0].translation
    end = matrices[-1].translation - start
    length = math.hypot(end.x, end.y)
    if length < 1e-7:
        return any((matrix.translation-start).xy.length > 1e-5 for matrix in matrices[1:-1])
    return any(abs(end.x*(matrix.translation.y-start.y)-end.y*(matrix.translation.x-start.x))/length > 1e-5
               for matrix in matrices[1:-1])


def source_controller(roots, extension):
    """Recover the controller implied by sources without a separate track."""
    if not roots:
        return []
    first = roots[0].translation
    direction = roots[-1].translation-first
    direction.z = 0
    if direction.length > 1e-8:
        direction.normalize()
    heading = 0.
    result = []
    previous = roots[0].to_quaternion()
    for matrix in roots:
        position = matrix.translation-first
        rotation = Quaternion((1, 0, 0, 0))
        if extension == '.jma':
            position = direction*position.dot(direction)
        elif extension in {'.jmt', '.jmz'}:
            current = matrix.to_quaternion()
            relative = (current @ previous.inverted()).to_matrix()
            heading += math.atan2(relative[1][0], relative[0][0])
            previous = current
            rotation = Quaternion((0, 0, 1), heading)
            if extension == '.jmt':
                position.z = 0
        elif extension == '.jmv':
            rotation = matrix.to_quaternion() @ roots[0].to_quaternion().inverted()
        else:
            position = Vector((0, 0, 0))
        result.append(Matrix.LocRotScale(position, rotation, Vector((1, 1, 1))))
    return result


def descendant_of(ob, ancestor):
    parent = ob.parent
    while parent is not None:
        if parent is ancestor:
            return True
        parent = parent.parent
    return False


def exported_parent(armature, name, exported_names):
    """Resolve a bone attachment through controls omitted by the exporter."""
    bone = armature.data.bones.get(name)
    while bone is not None:
        if bone.name in exported_names:
            return bone.name
        bone = bone.parent
    return None


def model_matrix(ob, armature, cache=None):
    """Use rest hierarchy channels, without cancelling animated world matrices."""
    cache = {} if cache is None else cache
    if ob in cache:
        return cache[ob]
    if ob is armature:
        return Matrix.Identity(4)
    parent = ob.parent
    if not descendant_of(ob, armature):
        return ob.matrix_world.copy()
    if any(constraint.influence and not constraint.mute for constraint in ob.constraints):
        return armature.matrix_world.inverted_safe() @ ob.matrix_world
    matrix = model_matrix(parent, armature, cache)
    if ob.parent_type == 'BONE' and parent.type == 'ARMATURE':
        bone = parent.data.bones.get(ob.parent_bone)
        if bone:
            matrix = matrix @ bone.matrix_local
            if not bone.use_relative_parent:
                matrix = matrix @ Matrix.Translation((0, bone.length, 0))
    matrix = matrix @ ob.matrix_parent_inverse @ ob.matrix_basis
    cache[ob] = matrix
    return matrix
