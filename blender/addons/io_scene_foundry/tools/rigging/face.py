"""FK controls for facial joints on imported Halo skeletons."""

import re

import bpy
from bpy_extras import anim_utils
from mathutils import Matrix, Vector

from ... import utils
from ...coordinate_system import CoordinateSystem

face_fk_collection_name = "Face Controls"
face_fk_source = "foundry_face_fk_source"
face_fk_additive = "foundry_face_fk_additive"
face_fk_constraint = "Foundry Face FK"

face_parts = {
    'brow', 'eyebrow', 'eyelid', 'lid', 'cheek', 'cheekbone', 'chin',
    'jaw', 'mandible', 'mouth', 'lip', 'nose', 'nostril', 'tongue',
}
face_name_aliases = {'eybrow': 'eyebrow', 'eylid': 'eyelid', 'jawbone': 'jaw'}
face_sides = {'l': 'L', 'left': 'L', 'r': 'R', 'right': 'R'}


def face_control_name(name: str) -> str | None:
    name = utils.remove_node_prefix(name).lower().removeprefix('f_')
    parts = re.split(r'[ _.\-]+', name)
    stems = (part.rstrip('0123456789') for part in parts)
    keys = {face_name_aliases.get(stem, stem) for stem in stems}
    if not face_parts.intersection(keys) or {'null', 'end', 'nub'}.intersection(keys):
        return None

    side = next((face_sides[part] for part in parts if part in face_sides), '')
    parts = [face_name_aliases.get(part, part) for part in parts if part not in face_sides]
    name = 'FK_' + '_'.join(parts)
    return f'{name}.{side}' if side else name


def animated_face_sources(arm, source_names):
    from .create_rig import control_rig_action_bakes

    transforms = ('location', 'rotation_euler', 'rotation_quaternion', 'rotation_axis_angle', 'scale')
    paths = {arm.pose.bones[name].path_from_id(prop): name for name in source_names for prop in transforms}
    animated = set()
    if arm.animation_data is not None:
        animated.update(paths[curve.data_path] for curve in arm.animation_data.drivers if curve.data_path in paths)
    for action, slot, *_ in control_rig_action_bakes(arm, bpy.data.actions):
        bag = anim_utils.action_get_channelbag_for_slot(action, slot)
        animated.update(paths[curve.data_path] for curve in bag.fcurves if curve.data_path in paths)
    return animated


def build_face_controls(arm, forward, *, reverse, add_missing, preserve_animation):
    from . import clear_named_constraints, copy_edit_bone_transform, find_deform_data_bone_by_suffix

    head = find_deform_data_bone_by_suffix(arm.data, 'head')
    if head is None:
        return {}

    head_name = head.name
    candidates = {bone.name: name for bone in head.children_recursive
                  if bone.use_deform and (name := face_control_name(bone.name)) is not None}
    controls = {source: bone.name for bone in arm.data.bones
                if (source := bone.get(face_fk_source)) in candidates}
    missing = candidates.keys() - controls.keys()
    if add_missing and missing:
        # An older rig can already have face animation on the game bones.
        # Keep those channels live and let the new FK controls add offsets.
        additive = animated_face_sources(arm, missing) if preserve_animation else set()
        additive.update(name for name in missing if arm.pose.bones[name].constraints
                        or not arm.pose.bones[name].matrix_basis.is_identity)
        created = {}
        bpy.ops.object.mode_set(mode='EDIT', toggle=False)
        try:
            edit_bones = arm.data.edit_bones
            for source_name, control_name in candidates.items():
                if source_name not in missing:
                    continue
                source = edit_bones[source_name]
                control = edit_bones.new(control_name)
                copy_edit_bone_transform(control, source)
                # The original parent is the evaluated frame in either rig direction.
                # This also follows jaw chains and the head tracking constraint.
                control.parent = source.parent
                control.inherit_scale = source.inherit_scale
                control.use_inherit_rotation = source.use_inherit_rotation
                control.use_local_location = source.use_local_location
                control.use_deform = False
                control[face_fk_source] = source_name
                if source_name in additive:
                    control[face_fk_additive] = True
                created[source_name] = control.name
        finally:
            bpy.ops.object.mode_set(mode='OBJECT', toggle=False)
        for source_name, control_name in created.items():
            arm.pose.bones[control_name].rotation_mode = arm.pose.bones[source_name].rotation_mode
        controls.update(created)

    for source_name, control_name in controls.items():
        source, control = arm.pose.bones[source_name], arm.pose.bones[control_name]
        for bone in (source, control):
            clear_named_constraints(bone, face_fk_constraint, 'COPY_TRANSFORMS')

        additive = control.bone.get(face_fk_additive, False)
        if reverse and additive:
            continue
        owner, target = (control, source) if reverse else (source, control)
        constraint = owner.constraints.new('COPY_TRANSFORMS')
        constraint.name = face_fk_constraint
        constraint.target = arm
        constraint.subtarget = target.name
        constraint.owner_space = 'LOCAL'
        constraint.target_space = 'LOCAL_OWNER_ORIENT'
        constraint.mix_mode = 'AFTER_FULL' if additive else 'REPLACE'

    if controls:
        apply_face_control_shapes(arm, arm.data.bones[head_name], forward, controls)
    return controls


def apply_face_control_shapes(arm, head, scene_forward, controls):
    from . import apply_control_shape, control_shape_mesh_bounds, get_or_create_shape

    front = CoordinateSystem(forward=scene_forward).direction((1, 0, 0))
    up = Vector((0, 0, 1))
    face_frame = Matrix((front.cross(up), front, up)).transposed().to_4x4()
    shape = get_or_create_shape('foundry_face_fk_shape',
                                ((-1, 0, 0), (0, 0, 1), (1, 0, 0), (0, 0, -1)),
                                ((0, 1), (1, 2), (2, 3), (3, 0)))
    frames = {}
    for source_name, control_name in controls.items():
        frame = face_frame.copy()
        frame.translation = arm.data.bones[source_name].head_local
        frames[control_name] = (source_name, frame, False)
    bounds = control_shape_mesh_bounds(arm, frames)
    extent = max((frame.translation - head.head_local).length for _, frame, _ in frames.values())
    radius = max(extent * .025, head.length * .025)

    for name, (_, frame, _) in frames.items():
        bone = arm.pose.bones[name]
        rest = bone.bone.matrix_local
        rotation = (rest.to_3x3().inverted() @ face_frame.to_3x3()).to_euler()
        center = Vector((0, 0, 0))
        if name in bounds:
            low, high = bounds[name]
            center = (low + high) * 0.5
            center.y = high.y
        elif 'eyelid' in name or 'lid_' in name:
            # Some upper and lower lids share an eye pivot on a meshless rig.
            if '_upper' in name:
                center.z += radius
            elif '_lower' in name:
                center.z -= radius
        center.y += 2 * radius
        translation = rest.inverted() @ (frame @ center)
        apply_control_shape(bone, shape, radius, 'THEME03', rotation, translation)
        bone.custom_shape_wire_width = 2.0

