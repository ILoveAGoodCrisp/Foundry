import re
from contextlib import contextmanager
from time import perf_counter

import bpy

from ... import utils
from ...tools.rigging import (
    HaloRig,
    aim_control_name,
    eye_track_constraint_name,
    eye_track_prop_name,
    finger_curl_constraint_name,
    fk_collection_name,
    fk_control_name,
    foundry_armature_constraint_name,
    foot_roll_target_bone_name,
    gun_control_name,
    gun_control_prop_name,
    gun_copy_transforms_constraint_name,
    choose_eye_bone_names,
    compact_arm_pole_position,
    find_deform_pose_bone_name_by_suffix,
    find_deform_pose_bone_names_by_suffix,
    get_head_driver_bone_name,
    head_control_name,
    head_track_constraint_name,
    head_track_prop_name,
    ik_blend_property_name,
    ik_collection_name,
    ik_child_of_constraint_name,
    ik_constraint_name,
    ik_copy_location_constraint_name,
    ik_copy_rotation_constraint_name,
    is_control_bone_name,
    is_finger_ik_chain_source_name,
    is_finger_ik_source_name,
    is_halo1_first_person_armature,
    is_hand_ik_source_name,
    is_hoof_ik_endpoint,
    look_control_name,
    look_child_of_constraint_name,
    misc_control_collection_name,
    neck_assist_constraint_name,
    remove_empty_bone_collection,
    root_child_of_constraint_name,
    settings_control_collection_name,
    settings_control_name,
)
from .face import face_fk_additive, face_fk_collection_name, face_fk_constraint
from bpy_extras import anim_utils
from math import atan2, ceil, floor, pi
from mathutils import Euler, Matrix, Vector
from mathutils.geometry import intersect_line_line


def scene_control_scale():
    return 0.03048 if utils.get_scene_props().scale == 'blender' else 1.0


def armature_has_fk_ik_control_rig(arm: bpy.types.Object):
    return any(bone.name.startswith(("FK_", "IK_", "PT_")) for bone in arm.data.bones)


def armature_has_control_rig(arm: bpy.types.Object):
    return armature_has_fk_ik_control_rig(arm) or bool(arm.nwo.control_aim and arm.pose.bones.get(arm.nwo.control_aim))


control_rig_constraint_names = (
    head_track_constraint_name,
    neck_assist_constraint_name,
    eye_track_constraint_name,
    face_fk_constraint,
    root_child_of_constraint_name,
    look_child_of_constraint_name,
    foundry_armature_constraint_name,
    gun_copy_transforms_constraint_name,
    ik_constraint_name,
    ik_child_of_constraint_name,
    ik_copy_location_constraint_name,
    ik_copy_rotation_constraint_name,
)


def generated_control_bone_names(arm: bpy.types.Object) -> set[str]:
    return {bone.name for bone in arm.data.bones if is_control_bone_name(bone.name)}


def clear_control_rig_constraints(arm: bpy.types.Object, control_bone_names: set[str]):
    for pbone in arm.pose.bones:
        for con in reversed(pbone.constraints):
            con_name = con.name
            subtarget = getattr(con, "subtarget", "")
            target = getattr(con, "target", None)
            name_matches = any(con_name == name or con_name.startswith(f"{name}.") for name in control_rig_constraint_names)
            target_matches_removed_control = target == arm and subtarget in control_bone_names
            if con.type == 'ARMATURE':
                target_matches_removed_control = any(
                    target.target == arm and target.subtarget in control_bone_names
                    for target in con.targets
                )
            owner_is_removed_control = pbone.name in control_bone_names

            if name_matches or target_matches_removed_control or owner_is_removed_control:
                pbone.constraints.remove(con)


def control_bone_remove_order(arm: bpy.types.Object, control_bone_names: set[str]) -> list[str]:
    depths = {}
    for bone in arm.data.bones:
        if bone.name not in control_bone_names:
            continue

        depth = 0
        parent = bone.parent
        while parent is not None:
            depth += 1
            parent = parent.parent
        depths[bone.name] = depth

    return [name for name, _ in sorted(depths.items(), key=lambda item: item[1], reverse=True)]


def remove_control_bone_collections(armature_data: bpy.types.Armature):
    for name in (fk_collection_name, face_fk_collection_name, ik_collection_name, settings_control_collection_name, misc_control_collection_name):
        remove_empty_bone_collection(armature_data, name)


def set_control_rig_inverted(context, arm: bpy.types.Object, inverted: bool):
    from .enhancements import shape_snapshot, restore_custom_controls
    saved = shape_snapshot(arm)
    any_pose_bones = any(b.name for b in arm.pose.bones if b.name.endswith(("_pitch", "_yaw")))
    rig = HaloRig(context, scale=scene_control_scale(), has_pose_bones=any_pose_bones)
    rig.rig_ob = arm
    rig.rig_data = arm.data
    rig.rig_pose = arm.pose

    aim_control_name = arm.nwo.control_aim
    aim_control = utils.get_pose_bone(arm, aim_control_name)

    if aim_control is not None:
        rig.build_and_apply_control_shapes(
            aim_control=aim_control,
            aim_control_only=True,
            reverse_control=inverted,
            constraints_only=True,
        )

    if armature_has_fk_ik_control_rig(arm):
        rig.build_fk_ik_rig(
            reverse_controls=inverted,
            constraints_only=True,
        )
    restore_custom_controls(arm, saved)


@contextmanager
def control_rig_bake_state(context, arm: bpy.types.Object):
    """Isolate action evaluation and restore the user's animation/UI state."""
    animation_data = arm.animation_data_create()
    original_action = animation_data.action
    original_slot = animation_data.action_slot
    original_identifier = animation_data.last_slot_identifier
    original_blend = animation_data.action_blend_type
    original_influence = animation_data.action_influence
    original_nla = animation_data.use_nla
    original_pose_position = arm.data.pose_position
    original_frame = context.scene.frame_current
    original_subframe = context.scene.frame_subframe
    original_mode = context.mode
    original_active = context.view_layer.objects.active
    selected_objects = list(context.selected_objects)
    selected_bones = {pb.name: pb.select for pb in arm.pose.bones}
    pose_basis = {pb.name: pb.matrix_basis.copy() for pb in arm.pose.bones}
    pose_properties = {pb.name:{key:pb[key] for key in pb.keys() if isinstance(pb[key],(bool,int,float))}
                       for pb in arm.pose.bones if is_control_bone_name(pb.name)}
    try:
        utils.set_object_mode(context)
        utils.deselect_all_objects()
        arm.select_set(True)
        utils.set_active_object(arm)
        animation_data.use_nla = False
        animation_data.action_blend_type = 'REPLACE'
        animation_data.action_influence = 1.0
        arm.data.pose_position = 'POSE'
        yield
    finally:
        utils.set_object_mode(context)
        animation_data.action = original_action
        if original_action is not None:
            animation_data.action_slot = original_slot
        animation_data.last_slot_identifier = original_identifier
        animation_data.action_blend_type = original_blend
        animation_data.action_influence = original_influence
        animation_data.use_nla = original_nla
        arm.data.pose_position = original_pose_position
        for pb in arm.pose.bones:
            pb.select = selected_bones.get(pb.name, False)
            if pb.name in pose_basis:
                pb.matrix_basis = pose_basis[pb.name]
            for key,value in pose_properties.get(pb.name,{}).items():
                if key in pb: pb[key] = value
        context.scene.frame_set(original_frame, subframe=original_subframe)
        utils.deselect_all_objects()
        for ob in selected_objects:
            ob.select_set(True)
        context.view_layer.objects.active = original_active
        utils.restore_mode(original_mode)


def control_rig_slot_users():
    """Collect OBJECT slot bindings without Blender's global slot-user cache.

    In Blender 5.2, ActionSlot.users() crashes if any armature has no pose
    yet, including unlinked armatures left by cinematic imports. Read the
    assignments directly and only inspect pose constraints when a pose exists.
    """
    users = {}

    def record(owner, action, handle):
        if action is not None and handle:
            users.setdefault((action, handle), set()).add(owner)

    def visit_strips(owner, strips):
        for strip in strips:
            record(owner, strip.action, strip.action_slot_handle)
            if strip.type == 'META':
                visit_strips(owner, strip.strips)

    for ob in bpy.data.objects:
        animation_data = ob.animation_data
        if animation_data is not None:
            record(ob, animation_data.action, animation_data.action_slot_handle)
            record(ob, animation_data.action_tweak_storage, animation_data.action_slot_handle_tweak_storage)
            for track in animation_data.nla_tracks:
                visit_strips(ob, track.strips)

        for constraint in ob.constraints:
            if constraint.type == 'ACTION':
                record(ob, constraint.action, constraint.action_slot_handle)
        if ob.pose is not None:
            for bone in ob.pose.bones:
                for constraint in bone.constraints:
                    if constraint.type == 'ACTION':
                        record(ob, constraint.action, constraint.action_slot_handle)

    return users


def control_rig_action_bakes(arm: bpy.types.Object, actions):
    """Resolve armature slots and keyed ranges without assigning or editing actions.

    Slot ID type alone is insufficient: meshes and other rigs also use OBJECT.
    Prefer explicit assignments, then the rig's slot identifier, and only use
    an unassigned legacy slot when its pose paths unambiguously fit this rig.
    Resolve the whole batch up front so the previous bake cannot choose a slot.
    """
    slot_users = control_rig_slot_users()
    owners = {}
    for scene in bpy.data.scenes:
        for animation in scene.nwo.animations:
            for track in animation.action_tracks:
                if track.action and track.object and not track.is_shape_key_action:
                    owners.setdefault(track.action, set()).add(track.object)

    animation_data = arm.animation_data
    identifier = animation_data.last_slot_identifier if animation_data else ''
    bakes = []
    for action in dict.fromkeys(action for action in actions if action is not None):
        candidates = []
        for slot in action.slots:
            if slot.target_id_type != 'OBJECT':
                continue
            channelbag = anim_utils.action_get_channelbag_for_slot(action, slot)
            if channelbag is None:
                continue
            curves = [fc for fc in channelbag.fcurves if fc.keyframe_points or fc.sampled_points]
            pose_paths = {fc.data_path for fc in curves if fc.data_path.startswith('pose.bones[')}
            if not pose_paths:
                continue
            try:
                for path in pose_paths:
                    arm.path_resolve(path)
            except (ValueError, KeyError):
                continue

            users = slot_users.get((action, slot.handle), set())
            assigned = arm in users
            action_owners = owners.get(action, set())
            if not assigned and ((users and arm not in users) or (action_owners and arm not in action_owners)):
                continue
            named_object = bpy.data.objects.get(slot.identifier[2:])
            if not assigned and named_object is not None and named_object != arm:
                continue

            # Let Blender read the endpoints instead of copying every key into
            # Python. Large imported graphs can contain millions of keys.
            ranges = [fc.range() for fc in curves]
            priority = (
                bool(animation_data and animation_data.action == action and animation_data.action_slot == slot),
                assigned,
                slot.identifier == identifier,
                slot.identifier == f'OB{arm.name}',
            )
            candidates.append((priority, slot, floor(min(r[0] for r in ranges)), ceil(max(r[1] for r in ranges))))

        if candidates:
            best_priority = max(candidate[0] for candidate in candidates)
            best = [candidate for candidate in candidates if candidate[0] == best_priority]
            # Multiple compatible slots without an explicit binding are ambiguous.
            if len(best) == 1:
                _priority, slot, start, end = best[0]
                bakes.append((action, slot, start, end))
    return bakes


def assign_control_rig_bake_action(arm: bpy.types.Object, action, slot):
    """Evaluate each clip from rest, including channels it does not key.

    Assigning an action does not clear the preceding action's unkeyed channels.
    Target correction must use the same starting pose as the initial FK bake.
    """
    for pb in arm.pose.bones:
        pb.matrix_basis = Matrix.Identity(4)
    utils.reset_control_rig_props(arm)
    arm.animation_data.action = action
    arm.animation_data.action_slot = slot


def bake_control_rig_actions(context, arm: bpy.types.Object, actions, *, bakes=None, skip_bone_names=()):
    if bakes is None:
        bakes = control_rig_action_bakes(arm, actions)
    if not bakes or not armature_has_control_rig(arm):
        return 0

    baked_count = 0
    with control_rig_bake_state(context, arm):
        # Connected FK bones cannot retain location keys from translated deform
        # joints (for example the engineer's retracting neck).
        disconnected_controls = []
        for pb in arm.pose.bones:
            if not pb.name.startswith("FK_") or not pb.bone.use_connect:
                continue
            for con in pb.constraints:
                if con.type == 'COPY_TRANSFORMS' and con.target == arm:
                    source = arm.data.bones.get(con.subtarget)
                    if source is not None and not source.use_connect:
                        disconnected_controls.append(pb.name)
                        break
        if disconnected_controls:
            bpy.ops.object.mode_set(mode='EDIT', toggle=False)
            for name in disconnected_controls:
                arm.data.edit_bones[name].use_connect = False
            bpy.ops.object.mode_set(mode='OBJECT', toggle=False)

        control_bone_names = {pb.name for pb in arm.pose.bones if is_control_bone_name(pb.name)
                              and pb.bone.get('foundry_foot_roll') != 'mechanism'
                              and not pb.bone.get('foundry_mechanism')
                              and not pb.bone.get(face_fk_additive)
                              and pb.name not in skip_bone_names}
        for pb in arm.pose.bones:
            pb.select = pb.name in control_bone_names

        arm.select_set(False)
        options = anim_utils.BakeOptions(
            only_selected=True,
            do_pose=True,
            do_object=False,
            do_visual_keying=True,
            do_constraint_clear=False,
            do_parents_clear=False,
            do_clean=False,
            do_location=True,
            do_rotation=True,
            do_scale=True,
            do_bbone=False,
            do_custom_props=False,
        )
        for action, slot, start, end in bakes:
            print(f"Baking action: {action.name}", flush=True)

            assign_control_rig_bake_action(arm, action, slot)
            anim_utils.bake_action(arm, action=action, frames=range(start, end + 1), bake_options=options)
            baked_count += 1

    return baked_count


def bake_imported_actions_to_control_rig(context, arm: bpy.types.Object, actions):
    print(f"Preparing imported control rig bake: {arm.name}", flush=True)
    bakes = control_rig_action_bakes(arm, actions)
    if not bakes or not armature_has_control_rig(arm):
        return 0

    actions = [action for action, _slot, _start, _end in bakes]
    with control_rig_bake_state(context, arm):
        for action, slot, _start, _end in bakes:
            remove_control_rig_settings_fcurves(action, arm, slot)

        utils.reset_control_rig_props(arm)

        baked_count = 0
        # These targets are rebuilt from FK after the rig is restored. Leave
        # head/eye controls in the first bake: they can affect other FK sources
        # during IK correction, before the head/eye pass mutes tracking.
        rebuilt_targets = set()
        if arm.pose.bones.get(settings_control_name) is not None:
            rebuilt_targets = {bone.name for _prop, _fk, ik, pole, _chain in ik_target_bake_contexts(arm)
                               for bone in (ik, pole)}
        set_control_rig_inverted(context, arm, True)
        utils.reset_control_rig_props(arm)
        context.view_layer.update()
        try:
            baked_count = bake_control_rig_actions(context, arm, actions, bakes=bakes, skip_bone_names=rebuilt_targets)
        finally:
            print(f"Restoring control rig constraints: {arm.name}", flush=True)
            set_control_rig_inverted(context, arm, False)
            utils.reset_control_rig_props(arm)
            context.view_layer.update()

        if baked_count:
            correct_baked_control_target_actions(context, arm, actions, bakes=bakes)

    return baked_count


def remove_pose_bone_transform_fcurves(action: bpy.types.Action, arm: bpy.types.Object, bone_name: str):
    fcurves = utils.get_fcurves(action, arm)
    if not fcurves:
        return

    data_paths = set(pose_bone_transform_paths(bone_name))
    for fcurve in list(fcurves):
        if fcurve.data_path in data_paths:
            fcurves.remove(fcurve)


def set_pose_bone_transform_interpolation(action: bpy.types.Action, arm: bpy.types.Object, bone_name: str, interpolation: str):
    fcurves = utils.get_fcurves(action, arm)
    if not fcurves:
        return

    data_paths = set(pose_bone_transform_paths(bone_name))
    for fcurve in fcurves:
        if fcurve.data_path not in data_paths:
            continue

        for keyframe_point in fcurve.keyframe_points:
            keyframe_point.interpolation = interpolation
        fcurve.update()


def average_pose_bone_heads(pose_bones: list[bpy.types.PoseBone]) -> Vector:
    total = Vector((0.0, 0.0, 0.0))
    for pbone in pose_bones:
        total += pbone.head.copy()

    return total / max(len(pose_bones), 1)


def average_pose_bone_axis(pose_bones: list[bpy.types.PoseBone], axis_index: int) -> Vector:
    total = Vector((0.0, 0.0, 0.0))
    for pbone in pose_bones:
        axis = pbone.matrix.to_3x3().col[axis_index].copy()
        if axis.length > 1e-6:
            total += axis.normalized()

    if total.length < 1e-6:
        return Vector((0.0, -1.0, 0.0))

    return total.normalized()


def control_target_rest_distance(control_bone: bpy.types.PoseBone, source_bones: list[bpy.types.PoseBone]) -> float:
    if not source_bones:
        return max(control_bone.bone.length, 0.01)

    control_head = control_bone.bone.head_local.copy()
    source_head = Vector((0.0, 0.0, 0.0))
    for source in source_bones:
        source_head += source.bone.head_local.copy()
    source_head /= len(source_bones)

    return max((control_head - source_head).length, control_bone.bone.length, 0.01)


def control_target_pose_position(source_bones: list[bpy.types.PoseBone], axis_index: int, distance: float) -> Vector:
    return average_pose_bone_heads(source_bones) + average_pose_bone_axis(source_bones, axis_index) * distance


def head_look_target_bake_contexts(arm: bpy.types.Object) -> list[tuple[bpy.types.PoseBone, list[bpy.types.PoseBone], int, float]]:
    contexts = []

    head_control = arm.pose.bones.get(head_control_name)
    if head_control is not None:
        head_deform_name = find_deform_pose_bone_name_by_suffix(arm, "head")
        head_driver_name = get_head_driver_bone_name(arm, head_deform_name, {})
        head_driver = arm.pose.bones.get(head_driver_name) if head_driver_name else None
        if head_driver is not None:
            contexts.append((
                head_control,
                [head_driver],
                2,
                control_target_rest_distance(head_control, [head_driver]),
            ))

    look_control = arm.pose.bones.get(look_control_name)
    if look_control is not None:
        eye_names = choose_eye_bone_names(find_deform_pose_bone_names_by_suffix(arm, "eye"))
        eye_bones = [arm.pose.bones[name] for name in eye_names[:2] if arm.pose.bones.get(name) is not None]
        if eye_bones:
            contexts.append((
                look_control,
                eye_bones,
                0,
                control_target_rest_distance(look_control, eye_bones),
            ))

    return contexts


def mute_constraints_by_name(arm: bpy.types.Object, constraint_names: tuple[str, ...]) -> list[tuple[bpy.types.Constraint, bool]]:
    muted_constraints = []
    for pbone in arm.pose.bones:
        for con in pbone.constraints:
            if any(con.name == name or con.name.startswith(f"{name}.") for name in constraint_names):
                muted_constraints.append((con, con.mute))
                con.mute = True

    return muted_constraints


def correct_baked_control_target_actions(context, arm: bpy.types.Object, actions, *, bakes=None):
    actions = list(actions)
    if bakes is None:
        bakes = control_rig_action_bakes(arm, actions)
    return (
        correct_baked_ik_target_actions(context, arm, actions, bakes=bakes)
        + correct_baked_head_look_target_actions(context, arm, actions, bakes=bakes)
    )


class _ControlTargetKeyframes:
    """Collect transforms while sampling, then write each curve in one batch.

    Inserting keys on every bone at every frame repeatedly searches curves,
    reallocates key arrays and tags the action during dependency evaluation.
    The target curves have already been removed, so they can be created once
    after the clip has been sampled. Keep visual-matrix evaluation unchanged.
    """

    def __init__(self, bones):
        self.channels = []
        for bone in dict.fromkeys(bones):
            rotation = ('rotation_quaternion' if bone.rotation_mode == 'QUATERNION' else
                        'rotation_axis_angle' if bone.rotation_mode == 'AXIS_ANGLE' else 'rotation_euler')
            for prop in ('location', rotation, 'scale'):
                self.channels.append((bone, prop, [[] for _ in getattr(bone, prop)]))

    def capture(self, frame):
        for bone, prop, channels in self.channels:
            for values, value in zip(channels, getattr(bone, prop)):
                values.extend((frame, value))

    def write(self, action, slot):
        curves = anim_utils.action_ensure_channelbag_for_slot(action, slot).fcurves
        linear = bpy.types.Keyframe.bl_rna.properties['interpolation'].enum_items['LINEAR'].value
        for bone, prop, channels in self.channels:
            for index, values in enumerate(channels):
                curve = curves.new(bone.path_from_id(prop), index=index, group_name=bone.name)
                count = len(values) // 2
                curve.keyframe_points.add(count)
                curve.keyframe_points.foreach_set('co', values)
                curve.keyframe_points.foreach_set('interpolation', [linear] * count)
                curve.update()
        action.update_tag()


def _control_target_bake_frames(label, action, index, count, start, end):
    frames = range(start, end + 1)
    print(f"Correcting {label} [{index}/{count}]: {action.name} ({len(frames)} frames)", flush=True)
    last_progress = perf_counter()
    for frame in frames:
        yield frame
        now = perf_counter()
        if now - last_progress >= 2.0:
            print(f"  {label}: frame {frame - start + 1}/{len(frames)}", flush=True)
            last_progress = now


class _ControlTargetMatrices:
    """Cache the fixed target topology; evaluate dependent targets in order."""

    def __init__(self, arm, bones):
        self.arm = arm
        bones = list(bones)
        names = {bone.name for bone in bones}
        self.individual_updates = False
        for bone in bones:
            if any(parent.name in names for parent in bone.parent_recursive):
                self.individual_updates = True
            for con in bone.constraints:
                if con.type == 'ARMATURE':
                    self.individual_updates |= any(target.target == arm and target.subtarget in names for target in con.targets)
                else:
                    self.individual_updates |= getattr(con, 'target', None) == arm and getattr(con, 'subtarget', '') in names

        # Include every potential link, even one whose weight is currently zero,
        # since animated settings can enable it on a later frame. Driven local
        # transforms also need evaluation before their channels are recorded.
        paths = {path for name in names for path in pose_bone_transform_paths(name)}
        if arm.animation_data is not None:
            self.individual_updates |= any(curve.data_path in paths for curve in arm.animation_data.drivers)

    def apply(self, context, targets, *, update=True):
        for bone, matrix in targets:
            set_pose_bone_visual_matrix(context, self.arm, bone, matrix, update=self.individual_updates)
        if targets and not self.individual_updates and update:
            context.view_layer.update()


class _IKTargetUpdate:
    """Only evaluate IK edits immediately when the pole sample can depend on them."""

    def __init__(self, arm, contexts, pole_matrices):
        ik_names = {item[2].name for item in contexts}
        sources = set()
        self.always = pole_matrices.individual_updates
        self.follow_links = []

        def source(bone):
            if bone is not None:
                sources.add(bone)
                sources.update(bone.parent_recursive)

        for _prop, fk, _ik, pole, chain in contexts:
            source(fk)
            for bone in chain:
                source(bone)
            source(pole.parent)
            for con in pole.constraints:
                # Unknown/external dependencies retain the evaluated path.
                if con.type != 'ARMATURE':
                    self.always = True
                    continue
                for target in con.targets:
                    if target.target != arm:
                        self.always = True
                    elif target.subtarget in ik_names:
                        self.follow_links.append((con, target))
                    else:
                        source(arm.pose.bones.get(target.subtarget))

        self.always |= any(bone.name in ik_names for bone in sources)
        self.source_constraints = tuple(con for bone in sources for con in bone.constraints)
        # A solver on another bone can also move a source bone's ancestors.
        self.source_constraints += tuple(con for bone in arm.pose.bones for con in bone.constraints
                                         if con.type in {'IK', 'SPLINE_IK'})
        source_paths = {path for bone in sources for path in pose_bone_transform_paths(bone.name)}
        for owner in (arm, arm.data):
            if owner.animation_data is None:
                continue
            for curve in owner.animation_data.drivers:
                self.always |= owner == arm and curve.data_path in source_paths
                driver = curve.driver
                self.always |= driver.use_self or (driver.type == 'SCRIPTED' and not driver.is_simple_expression)
                for variable in driver.variables:
                    for target in variable.targets:
                        self.always |= (target.id not in (arm, arm.data)
                                        or target.bone_target in ik_names
                                        or any(name in target.data_path for name in ik_names))

    def required(self):
        # Constraint influences and follow weights can change with each clip
        # and frame, so cache their links, never their current enabled state.
        return (self.always
                or any(not con.mute and con.influence != 0.0 for con in self.source_constraints)
                or any(not con.mute and con.influence != 0.0 and target.weight != 0.0
                       for con, target in self.follow_links))


def ik_target_bake_contexts(arm: bpy.types.Object) -> list[tuple[str, bpy.types.PoseBone, bpy.types.PoseBone, bpy.types.PoseBone, list[bpy.types.PoseBone]]]:
    contexts = []
    for fkb in arm.pose.bones:
        if not fkb.name.startswith("FK_"):
            continue

        ikb = arm.pose.bones.get(fkb.name.replace("FK_", "IK_", 1))
        ptb = arm.pose.bones.get(fkb.name.replace("FK_", "PT_", 1))
        if ikb is None or ptb is None:
            continue

        chain = fk_chain_for_end_bone(fkb)
        if len(chain) < 2:
            continue

        contexts.append((ik_blend_property_name(fkb.name), fkb, ikb, ptb, chain))

    return contexts


def remove_control_rig_settings_fcurves(action: bpy.types.Action, arm: bpy.types.Object, slot=None):
    fcurves = utils.get_fcurves(action, slot if slot is not None else arm)
    if not fcurves:
        return 0, 0

    data_path_prefix = f'pose.bones["{settings_control_name}"]["'
    removed_keyframes = 0
    removed_curves = 0
    for fcurve in list(fcurves):
        if fcurve.data_path.startswith(data_path_prefix):
            removed_keyframes += len(fcurve.keyframe_points)
            fcurves.remove(fcurve)
            removed_curves += 1

    return removed_keyframes, removed_curves


def remove_settings_prop_fcurve(action: bpy.types.Action, arm: bpy.types.Object, prop_name: str):
    fcurves = utils.get_fcurves(action, arm)
    if not fcurves:
        return

    data_path = settings_prop_data_path(prop_name)
    for fcurve in list(fcurves):
        if fcurve.data_path == data_path:
            fcurves.remove(fcurve)


def _clear_control_target_curves(action, slot, paths):
    """Remove the target channels in one scan of the resolved armature slot."""
    bag = anim_utils.action_get_channelbag_for_slot(action, slot)
    if bag is not None:
        for curve in list(bag.fcurves):
            if curve.data_path in paths:
                bag.fcurves.remove(curve)


def correct_baked_ik_target_actions(context, arm: bpy.types.Object, actions, *, bakes=None):
    settings_bone = arm.pose.bones.get(settings_control_name)
    contexts = ik_target_bake_contexts(arm)
    if settings_bone is None or not contexts:
        return 0

    if arm.animation_data is None:
        return 0

    if bakes is None:
        bakes = control_rig_action_bakes(arm, actions)
    if not bakes:
        return 0

    prop_names = [prop_name for prop_name, _fkb, _ikb, _ptb, _chain in contexts]
    target_paths = {path for _prop, _fk, ik, pole, _chain in contexts
                    for bone in (ik, pole) for path in pose_bone_transform_paths(bone.name)}
    target_paths.update(settings_prop_data_path(name) for name in prop_names)
    ik_matrices = _ControlTargetMatrices(arm, (item[2] for item in contexts))
    pole_matrices = _ControlTargetMatrices(arm, (item[3] for item in contexts))
    ik_update = _IKTargetUpdate(arm, contexts, pole_matrices)
    corrected_count = 0
    correction_start = perf_counter()

    with control_rig_bake_state(context, arm):
        try:
            for index, (action, slot, start, end) in enumerate(bakes, 1):
                assign_control_rig_bake_action(arm, action, slot)

                _clear_control_target_curves(action, slot, target_paths)

                keys = _ControlTargetKeyframes(bone for _prop, _fk, ik, pole, _chain in contexts for bone in (ik, pole))
                for prop_name in prop_names:
                    settings_bone[prop_name] = 0.0
                for frame in _control_target_bake_frames('IK and pole targets', action, index, len(bakes), start, end):
                    # frame_set already evaluates the dependency graph. The IK
                    # blend curves were removed, so these values stay at zero.
                    context.scene.frame_set(frame)

                    targets = []
                    for _prop_name, fkb, ikb, _ptb, _chain in contexts:
                        targets.append((ikb, ik_snap_target_matrix(fkb, ikb)))
                    ik_matrices.apply(context, targets, update=ik_update.required())

                    # Active IK following, constrained sources and drivers keep
                    # the evaluated path before the pole position is sampled.
                    targets = []
                    for _prop_name, fkb, _ikb, ptb, chain in contexts:
                        pole_position = pose_pole_position_for_ik_context(arm, fkb, ptb, chain)
                        matrix = ptb.matrix.copy()
                        matrix.translation = pole_position
                        targets.append((ptb, matrix))
                    # matrix assignment already sets the local transform
                    # channels being recorded. frame_set evaluates the next
                    # sample; only dependent/driven targets need an update now.
                    pole_matrices.apply(context, targets, update=False)
                    keys.capture(frame)

                keys.write(action, slot)
                for prop_name in prop_names:
                    settings_bone[prop_name] = 0.0

                corrected_count += 1
        finally:
            for prop_name in prop_names:
                settings_bone[prop_name] = 0.0

    print(f"Corrected IK and pole targets for {corrected_count} actions in {perf_counter() - correction_start:.1f}s", flush=True)
    return corrected_count


def correct_baked_head_look_target_actions(context, arm: bpy.types.Object, actions, *, bakes=None):
    contexts = head_look_target_bake_contexts(arm)
    if not contexts:
        return 0

    if arm.animation_data is None:
        return 0

    if bakes is None:
        bakes = control_rig_action_bakes(arm, actions)
    if not bakes:
        return 0

    muted_constraints = []
    target_paths = {path for control, _sources, _axis, _distance in contexts
                    for path in pose_bone_transform_paths(control.name)}
    target_matrices = _ControlTargetMatrices(arm, (item[0] for item in contexts))
    corrected_count = 0
    correction_start = perf_counter()

    with control_rig_bake_state(context, arm):
        try:
            muted_constraints = mute_constraints_by_name(arm, (head_track_constraint_name, eye_track_constraint_name))
            for index, (action, slot, start, end) in enumerate(bakes, 1):
                assign_control_rig_bake_action(arm, action, slot)

                _clear_control_target_curves(action, slot, target_paths)

                keys = _ControlTargetKeyframes(control for control, _sources, _axis, _distance in contexts)
                for frame in _control_target_bake_frames('head and eye targets', action, index, len(bakes), start, end):
                    context.scene.frame_set(frame)
                    targets = []
                    for control_bone, source_bones, axis_index, distance in contexts:
                        target_position = control_target_pose_position(source_bones, axis_index, distance)
                        matrix = control_bone.bone.matrix_local.copy()
                        matrix.translation = target_position
                        targets.append((control_bone, matrix))
                    target_matrices.apply(context, targets, update=False)
                    keys.capture(frame)

                keys.write(action, slot)

                corrected_count += 1
        finally:
            for con, muted in muted_constraints:
                con.mute = muted

    print(f"Corrected head and eye targets for {corrected_count} actions in {perf_counter() - correction_start:.1f}s", flush=True)
    return corrected_count


def pole_target_bake_contexts(arm: bpy.types.Object) -> list[tuple[bpy.types.PoseBone, bpy.types.PoseBone, list[bpy.types.PoseBone]]]:
    contexts = []
    for fkb in arm.pose.bones:
        if not fkb.name.startswith("FK_"):
            continue

        ptb = arm.pose.bones.get(fkb.name.replace("FK_", "PT_", 1))
        if ptb is None:
            continue

        chain = fk_chain_for_end_bone(fkb)
        if len(chain) < 2:
            continue

        contexts.append((fkb, ptb, chain))

    return contexts


def correct_baked_pole_target_actions(context, arm: bpy.types.Object, actions):
    contexts = pole_target_bake_contexts(arm)
    if not contexts:
        return 0

    if arm.animation_data is None:
        return 0

    bakes = control_rig_action_bakes(arm, actions)
    if not bakes:
        return 0

    corrected_count = 0

    with control_rig_bake_state(context, arm):
        for action, slot, start, end in bakes:
            assign_control_rig_bake_action(arm, action, slot)

            for _fkb, ptb, _chain in contexts:
                remove_pose_bone_transform_fcurves(action, arm, ptb.name)

            for frame in range(floor(start), ceil(end) + 1):
                context.scene.frame_set(frame)
                context.view_layer.update()
                for fkb, ptb, chain in contexts:
                    matrix = ptb.bone.matrix_local.copy()
                    matrix.translation = pose_pole_position_for_ik_context(arm, fkb, ptb, chain)
                    set_pose_bone_visual_matrix(context, arm, ptb, matrix)
                    keyframe_pose_bone_transform(ptb, frame)

            for _fkb, ptb, _chain in contexts:
                set_pose_bone_transform_interpolation(action, arm, ptb.name, 'LINEAR')

            corrected_count += 1

    return corrected_count


class NWO_OT_BakeToControl(bpy.types.Operator):
    bl_idname = "nwo.bake_to_control"
    bl_label = "Bake Deform to Control Bones"
    bl_description = "Bakes the position of control, FK, and IK bones"
    bl_options = {"UNDO"}
    
    all_actions: bpy.props.BoolProperty(
        name="All Actions",
        description="Bake all actions compatible with the selected armature to its control rig"
    )
    
    @classmethod
    def poll(cls, context):
        return (context.object and context.object.type == 'ARMATURE'
                and armature_has_control_rig(context.object)
                and not (context.object.animation_data and context.object.animation_data.use_tweak_mode))
    
    def execute(self, context):
        arm = context.object
        if self.all_actions:
            actions = bpy.data.actions
        else:
            actions = [arm.animation_data.action] if arm.animation_data else []

        actions = [action for action, _slot, _start, _end in control_rig_action_bakes(arm, actions)]
            
        if not actions or actions[0] is None:
            self.report({'WARNING'}, "No compatible armature actions to bake")
            return {'CANCELLED'}
        with control_rig_bake_state(context, arm):
            was_inverted = arm.nwo.invert_control_rig
            baked_count = bake_control_rig_actions(context, arm, actions)
            set_control_rig_inverted(context, arm, False)
            if was_inverted and baked_count:
                correct_baked_control_target_actions(context, arm, actions)
        self.report({'INFO'}, f"Baked {baked_count} actions to {arm.name}")
        
        return {'FINISHED'}
    
    def invoke(self, context, _):
        return context.window_manager.invoke_props_dialog(self)
    
    def draw(self, context):
        self.layout.prop(self, "all_actions")

class NWO_OT_BakeIKControl(bpy.types.Operator):
    bl_idname = "nwo.bake_ik_control"
    bl_label = "Snap Bones"
    bl_description = "Toggle IK/FK and snap the affected bones so the pose is preserved"
    bl_options = {"UNDO", "REGISTER"}

    prop_name: bpy.props.StringProperty(options={'HIDDEN'})
    direction: bpy.props.EnumProperty(
        options={'HIDDEN'},
        items=[
            ('TOGGLE', "Toggle", "Choose FK to IK or IK to FK from the current IK slider value"),
            ('FK_TO_IK', "FK to IK", "Snap IK controls to the current FK pose and enable IK"),
            ('IK_TO_FK', "IK to FK", "Snap FK controls to the current IK pose and disable IK"),
        ],
        default='TOGGLE',
    )
    do_bake: bpy.props.BoolProperty(name="Bake", default=False)
    key_current: bpy.props.BoolProperty(name="Insert Keys", default=False)
    match_only: bpy.props.BoolProperty(name="Match Only", default=False)
    frame_start: bpy.props.IntProperty(name="Start Frame")
    frame_end: bpy.props.IntProperty(name="End Frame")
    key_before_start: bpy.props.BoolProperty(
        name="Key Before Start",
        description="Insert keys one frame before the bake range to preserve the previous mode",
        default=False,
    )
    key_after_end: bpy.props.BoolProperty(
        name="Key After End",
        description="Insert keys one frame after the bake range to preserve the following mode",
        default=False,
    )

    @classmethod
    def description(cls, context, properties):
        direction = cls.resolve_direction_from_context(context, properties)
        prop_name = getattr(properties, "prop_name", "")
        arm = context.object if context is not None else None
        is_ik_prop = bool(
            arm is not None
            and getattr(arm, "type", None) == 'ARMATURE'
            and prop_name
            and fk_bones_from_ik_prop(arm, prop_name)
        )
        if not is_ik_prop and prop_name:
            if direction == 'FK_TO_IK':
                return "Enable this pose control and preserve the affected bones"
            elif direction == 'IK_TO_FK':
                return "Disable this pose control and preserve the affected bones"
            return "Toggle this pose control and preserve the affected bones"

        if direction == 'FK_TO_IK':
            return "Snap IK controls to the current FK pose and enable IK"
        elif direction == 'IK_TO_FK':
            return "Snap FK controls to the current IK pose and disable IK"
        return cls.bl_description

    @classmethod
    def poll(cls, context):
        arm = context.object
        return bool(arm and arm.type == 'ARMATURE' and arm.mode in {'OBJECT', 'POSE'}
                    and arm.pose.bones.get(settings_control_name))

    @classmethod
    def resolve_direction_from_context(cls, context, properties):
        direction = getattr(properties, "direction", "TOGGLE")
        if direction != 'TOGGLE':
            return direction

        return cls.resolve_auto_direction_from_context(context, getattr(properties, "prop_name", ""))

    @classmethod
    def resolve_auto_direction_from_context(cls, context, prop_name: str):
        arm = context.object
        settings_bone = arm.pose.bones.get(settings_control_name) if arm is not None and arm.type == 'ARMATURE' else None
        if settings_bone is None or prop_name not in settings_bone:
            return 'FK_TO_IK'

        try:
            return 'FK_TO_IK' if float(settings_bone[prop_name]) < 1.0 else 'IK_TO_FK'
        except (TypeError, ValueError):
            return 'FK_TO_IK'

    def invoke(self, context, _event):
        if not self.properties.is_property_set("frame_start"):
            self.frame_start = context.scene.frame_start
        if not self.properties.is_property_set("frame_end"):
            self.frame_end = context.scene.frame_end
        self.direction = self.resolve_direction_from_context(context, self)
        return self.execute(context)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "do_bake")
        if self.do_bake:
            time_row = layout.row(align=True)
            time_row.prop(self, "frame_start")
            time_row.prop(self, "frame_end")
            key_row = layout.row(align=True)
            key_row.prop(self, "key_before_start")
            key_row.prop(self, "key_after_end")

        snap_context = self._snap_context(context)
        if snap_context is None:
            return

        layout.separator()
        layout.label(text="Snapped bones:" if snap_context["type"] == "IK" else "Preserved bones:")
        col = layout.column(align=True)
        if snap_context["type"] == "IK":
            for _fkb, ikb, ptb, chain in snap_context["contexts"]:
                for source_name, target_name in ik_snap_display_rows(snap_context["direction"], chain, ikb, ptb):
                    col.label(text=f"          {source_name} -> {target_name}")
        else:
            for pbone in snap_context["bones"]:
                col.label(text=f"          {pbone.name}")

    def execute(self, context):
        snap_context = self._snap_context(context, report=True)
        if snap_context is None:
            return {'CANCELLED'}

        arm = snap_context["arm"]
        settings_bone = snap_context["settings_bone"]
        direction = snap_context["direction"]
        if self.do_bake and self.frame_end < self.frame_start:
            self.report({'WARNING'}, "End frame must be greater than or equal to start frame")
            return {'CANCELLED'}

        original_frame = context.scene.frame_current
        original_subframe = context.scene.frame_subframe

        try:
            if self.do_bake:
                affected_bones = snap_context_affected_bones(snap_context)
                frames = list(range(self.frame_start, self.frame_end + 1))
                samples = {}
                for frame in frames:
                    context.scene.frame_set(frame)
                    samples[frame] = self._sample_pose(context, snap_context)
                    if samples[frame] is None:
                        return {'CANCELLED'}
                ensure_armature_action(arm)
                if self.key_before_start:
                    key_ik_state(context, settings_bone, self.prop_name, affected_bones, self.frame_start - 1)
                if self.key_after_end:
                    key_ik_state(context, settings_bone, self.prop_name, affected_bones, self.frame_end + 1)

                for frame in frames:
                    context.scene.frame_set(frame)
                    snap_control_context_frame(context, snap_context, frame, keyframe=True, sample=samples[frame])

                set_settings_prop_key_interpolation(arm, self.prop_name, frames)
                self.report({'INFO'}, f"Baked {'on' if direction == 'FK_TO_IK' else 'off'} for {self.prop_name}")
            else:
                sample = self._sample_pose(context, snap_context)
                if sample is None:
                    return {'CANCELLED'}
                old_value = settings_bone[self.prop_name]
                insert_keys = self.key_current or context.scene.tool_settings.use_keyframe_insert_auto
                key_frame = original_frame + original_subframe
                if not snap_control_context_frame(context, snap_context, key_frame, keyframe=insert_keys,
                                                  sample=sample, verify=not self.match_only):
                    self.report({'WARNING'}, f"Cannot snap {self.prop_name} without changing the pose")
                    return {'CANCELLED'}
                if self.match_only:
                    settings_bone[self.prop_name] = old_value
                    arm.update_tag()
                    if insert_keys:
                        keyframe_settings_prop(settings_bone, self.prop_name, key_frame)
                self.report({'INFO'}, f"Snapped {self.prop_name} {'on' if direction == 'FK_TO_IK' else 'off'}")
        finally:
            if self.do_bake:
                context.scene.frame_set(original_frame, subframe=original_subframe)
            else:
                context.view_layer.update()

        return {'FINISHED'}

    def _sample_pose(self, context, snap_context):
        context.view_layer.update()
        if snap_context["type"] == "IK":
            sample = sample_ik_contexts(snap_context["arm"], snap_context["settings_bone"],
                                        self.prop_name, snap_context["contexts"])
            sample["matrices"].update((bone.name, bone.matrix.copy()) for bone in snap_context["driven_bones"])
            return sample

        sample = sample_generic_control(snap_context)
        if sample is None:
            if self.prop_name == eye_track_prop_name:
                self.report({'WARNING'}, "Cannot snap Eye Track because the eyes cannot aim at one target in this pose")
            else:
                self.report({'WARNING'}, f"Cannot snap {self.prop_name} without changing the pose")
        return sample

    def _snap_context(self, context, report=False):
        ik_context = self._ik_context(context)
        if ik_context is not None:
            return ik_context

        generic_context = self._generic_context(context)
        if generic_context is not None:
            return generic_context

        if report:
            self.report({'WARNING'}, f"Failed to find driven controls for {self.prop_name}")

    def _ik_context(self, context):
        arm = context.object
        settings_bone = arm.pose.bones.get(settings_control_name)
        if settings_bone is None or self.prop_name not in settings_bone:
            return None

        contexts = []
        for fkb in fk_bones_from_ik_prop(arm, self.prop_name):
            ikb = arm.pose.bones.get(fkb.name.replace("FK_", "IK_", 1))
            ptb = arm.pose.bones.get(fkb.name.replace("FK_", "PT_", 1))
            if ikb is None:
                continue

            chain = fk_chain_for_end_bone(fkb)
            if not chain:
                continue
            contexts.append((fkb, ikb, ptb, chain))

        if not contexts:
            return None

        chain_names = {bone.name for _, _, _, chain in contexts for bone in chain}
        driven_bones = [bone for bone in settings_prop_affected_pose_bones(arm, self.prop_name)
                        if bone.name not in chain_names]
        return {
            "type": "IK",
            "arm": arm,
            "settings_bone": settings_bone,
            "prop_name": self.prop_name,
            "contexts": contexts,
            "driven_bones": driven_bones,
            "direction": self.resolve_direction_from_context(context, self),
        }

    def _generic_context(self, context):
        arm = context.object
        settings_bone = arm.pose.bones.get(settings_control_name)
        if settings_bone is None or self.prop_name not in settings_bone:
            return None

        bones = settings_prop_affected_pose_bones(arm, self.prop_name)
        if not bones:
            return None

        direction = self.resolve_direction_from_context(context, self)
        target = None
        axis = None
        followers = []
        if direction == 'FK_TO_IK':
            if self.prop_name == gun_control_prop_name:
                target = arm.pose.bones.get(gun_control_name)
                if target is not None:
                    followers = [bone for bone in arm.pose.bones
                                 if bone.name.startswith("IK_") and is_hand_ik_source_name(bone.name)]
            elif self.prop_name == head_track_prop_name:
                target = arm.pose.bones.get(head_control_name)
                axis = 2
                look = arm.pose.bones.get(look_control_name)
                if target is not None and look is not None:
                    followers = [look]
            elif self.prop_name == eye_track_prop_name:
                target = arm.pose.bones.get(look_control_name)
                axis = 0

        return {
            "type": "GENERIC",
            "arm": arm,
            "settings_bone": settings_bone,
            "prop_name": self.prop_name,
            "bones": bones,
            "direction": direction,
            "target": target,
            "track_axis": axis,
            "followers": followers,
        }

def ensure_armature_action(arm: bpy.types.Object):
    if arm.animation_data is None:
        arm.animation_data_create()
    if arm.animation_data.action is None:
        arm.animation_data.action = bpy.data.actions.new(f"ACT-{arm.name}")

def snap_context_affected_bones(snap_context, *, partial=False) -> list[bpy.types.PoseBone]:
    if snap_context["type"] == "IK":
        affected = []
        for _fkb, ikb, ptb, chain in snap_context["contexts"]:
            affected.extend(ik_affected_bones(snap_context["direction"], chain, ikb, ptb, partial=partial))
        return unique_pose_bones([*affected, *snap_context["driven_bones"]])

    return unique_pose_bones([*snap_context["bones"], snap_context["target"], *snap_context["followers"]])

def unique_pose_bones(bones) -> list[bpy.types.PoseBone]:
    unique = []
    seen = set()
    for bone in bones:
        if bone is None or bone.name in seen:
            continue
        unique.append(bone)
        seen.add(bone.name)

    return unique

def ik_snap_display_rows(direction: str, chain: list[bpy.types.PoseBone], ikb: bpy.types.PoseBone, ptb: bpy.types.PoseBone | None) -> list[tuple[str, str]]:
    if direction == 'FK_TO_IK':
        rows = [(chain[-1].name, ikb.name)] if chain else []
        if ptb is None:
            return rows
        if len(chain) > 1:
            rows.append((chain[-2].name, ptb.name))
        else:
            rows.append((chain[-1].name if chain else ikb.name, ptb.name))
        return rows

    return [(ikb.name, pbone.name) for pbone in chain]

def ik_affected_bones(direction: str, chain: list[bpy.types.PoseBone], ikb: bpy.types.PoseBone, ptb: bpy.types.PoseBone | None, *, partial=False) -> list[bpy.types.PoseBone]:
    targets = [bone for bone in (ikb, ptb) if bone is not None]
    if partial:
        return [*chain, *targets]
    return targets if direction == 'FK_TO_IK' else list(chain)

def key_ik_state(
    context: bpy.types.Context,
    settings_bone: bpy.types.PoseBone,
    prop_name: str,
    affected_bones: list[bpy.types.PoseBone],
    frame: int,
):
    context.scene.frame_set(frame)
    context.view_layer.update()
    keyframe_settings_prop(settings_bone, prop_name, frame)
    for pbone in affected_bones:
        keyframe_pose_bone_transform(pbone, frame)

def snap_control_context_frame(context, snap_context, frame: float, *, keyframe, sample, verify=False):
    arm = snap_context["arm"]
    settings = snap_context["settings_bone"]
    prop_name = snap_context["prop_name"]
    visual_matrices = sample["matrices"]
    is_ik = snap_context["type"] == "IK"
    affected = snap_context_affected_bones(snap_context, partial=is_ik and 0.0 < sample["blend"] < 1.0)
    if verify:
        old_value = settings[prop_name]
        basis_matrices = [(bone, bone.matrix_basis.copy()) for bone in affected]

    if is_ik:
        snap_ik_contexts_frame(context, settings, arm, prop_name, snap_context["direction"],
                               snap_context["contexts"], frame, sample=sample)
        for bone in snap_context["driven_bones"]:
            matrix = visual_matrices[bone.name]
            if not snap_matrix_matches(bone, matrix):
                set_pose_bone_visual_matrix(context, arm, bone, matrix)
                # The foot's toe bend is additive and uses the same IK blend.
                if bone.constraints.get("Foundry Toe Bend") is not None:
                    compensate_additive_pose_rotation(context, bone)
    else:
        snap_generic_control_frame(context, snap_context, sample)

    if verify and any(
        not snap_matrix_matches(arm.pose.bones[name], expected)
        for name, expected in visual_matrices.items()
    ):
        for bone, basis in basis_matrices:
            bone.matrix_basis = basis
        settings[prop_name] = old_value
        settings.id_data.update_tag()
        return False

    if keyframe:
        for bone in affected:
            keyframe_pose_bone_transform(bone, frame)
        keyframe_settings_prop(settings, prop_name, frame)
    return True


def snap_matrix_matches(bone, expected):
    current = bone.matrix
    tolerance = 2e-4  # Allow for Blender's native IK solver residual.
    if (current.translation - expected.translation).length > tolerance * max(1.0, bone.bone.length):
        return False
    return all(
        (current.col[axis] - expected.col[axis]).length <= tolerance * max(1.0, expected.col[axis].length)
        for axis in range(3)
    )


def sample_ik_contexts(arm, settings_bone, prop_name, contexts):
    blend = float(settings_bone[prop_name])
    return {
        'blend': blend,
        'matrices': {pb.name:pb.matrix.copy() for _fk,_ik,_pole,chain in contexts for pb in chain},
        # Fully active IK controls already describe the displayed solution.
        # Re-solving their pole from the limb can change a twisted solution.
        'targets': [(ik.matrix.copy() if blend >= 1. else ik_snap_target_matrix(fk, ik),
                     (pole.matrix.translation.copy() if blend >= 1. else pose_pole_position_for_ik_context(arm, fk, pole, chain))
                     if pole is not None and len(chain) > 1 else None) for fk, ik, pole, chain in contexts],
    }

def snap_ik_contexts_frame(
    context: bpy.types.Context,
    settings_bone: bpy.types.PoseBone,
    arm: bpy.types.Object,
    prop_name: str | None,
    direction: str,
    contexts: list[tuple[bpy.types.PoseBone, bpy.types.PoseBone, bpy.types.PoseBone | None, list[bpy.types.PoseBone]]],
    frame: float,
    keyframe=False,
    sample=None,
):
    if not prop_name:
        return

    context.view_layer.update()
    sample = sample or sample_ik_contexts(arm,settings_bone,prop_name,contexts)
    set_settings_control_prop_value(settings_bone, prop_name, False)
    context.view_layer.update()
    partial = 0.0 < sample['blend'] < 1.0
    if direction == 'IK_TO_FK' or partial:
        for _fk, _ik, _pole, chain in contexts:
            restore_pose_bone_matrices(context, chain, sample['matrices'])

    if direction == 'FK_TO_IK' or partial:
        for (_fk, ik, pole, _chain), (matrix, position) in zip(contexts, sample['targets']):
            set_pose_bone_visual_matrix(context, arm, ik, matrix)
            if pole is not None and position is not None:
                set_pose_bone_visual_matrix_translation(context, arm, pole, position)

    if direction == 'FK_TO_IK':
        set_settings_control_prop_value(settings_bone, prop_name, True)
        context.view_layer.update()

    if keyframe:
        for _fk, ik, pole, chain in contexts:
            for bone in ik_affected_bones(direction, chain, ik, pole, partial=partial):
                keyframe_pose_bone_transform(bone, frame)
        keyframe_settings_prop(settings_bone, prop_name, frame)


def ik_snap_target_matrix(fkb: bpy.types.PoseBone, ikb: bpy.types.PoseBone) -> Matrix:
    roll_target = ikb.id_data.pose.bones.get(foot_roll_target_bone_name(fkb.name))
    if roll_target is not None:
        # Place the foot control so its rolled ankle, rather than its unrolled
        # origin, matches the FK foot. This also preserves nonzero roll on snaps.
        roll_offset = ikb.matrix.inverted_safe() @ roll_target.matrix
        return fkb.matrix @ roll_offset.inverted_safe()
    if is_finger_ik_source_name(fkb.name):
        matrix = ikb.matrix.copy()
        matrix.translation = fkb.tail.copy()
        return matrix

    return fkb.matrix.copy()

def restore_pose_bone_matrices(
    context: bpy.types.Context,
    bones: list[bpy.types.PoseBone],
    matrices: dict[str, Matrix],
):
    for pbone in bones:
        matrix = matrices.get(pbone.name)
        if matrix is None:
            continue
        pbone.matrix = matrix
        context.view_layer.update()
        if is_finger_ik_chain_source_name(pbone.name):
            compensate_additive_pose_rotation(context, pbone)

def snap_tracking_position(target, sources, axis_index):
    rays = [(bone.head.copy(), bone.matrix.to_3x3().col[axis_index].normalized()) for bone in sources]

    def aligns(position):
        for origin, axis in rays:
            offset = position - origin
            if offset.dot(axis) <= 0.0 or offset.normalized().cross(axis).length > 1e-5:
                return False
        return True

    if aligns(target.head):
        return target.head.copy()

    origin, axis = rays[0]
    position = origin + axis * control_target_rest_distance(target, sources)
    if len(rays) == 2:
        other_origin, other_axis = rays[1]
        intersection = intersect_line_line(origin, origin + axis, other_origin, other_origin + other_axis)
        if intersection is not None:
            position = (intersection[0] + intersection[1]) * 0.5

    return position if aligns(position) else None


def sample_generic_control(snap_context):
    bones = snap_context["bones"]
    matrices = {bone.name: bone.matrix.copy() for bone in (*bones, *snap_context["followers"])}
    target = snap_context["target"]
    target_matrix = None
    if target is not None:
        axis = snap_context["track_axis"]
        if axis is None:
            target_matrix = matrices[bones[0].name].copy()
        else:
            position = snap_tracking_position(target, bones, axis)
            if position is None:
                return None
            target_matrix = target.matrix.copy()
            target_matrix.translation = position

    return {"matrices": matrices, "target_matrix": target_matrix}


def snap_generic_control_frame(context, snap_context, sample):
    arm = snap_context["arm"]
    settings_bone = snap_context["settings_bone"]
    prop_name = snap_context["prop_name"]
    enabled = snap_context["direction"] == 'FK_TO_IK'
    target = snap_context["target"]
    matrices = sample["matrices"]

    # Match copy and tracking targets before enabling their constraints.
    set_settings_control_prop_value(settings_bone, prop_name, enabled and target is None)
    context.view_layer.update()
    for bone in snap_context["bones"]:
        set_pose_bone_visual_matrix(context, arm, bone, matrices[bone.name])
        if bone.constraints.get(finger_curl_constraint_name) is not None:
            compensate_additive_pose_rotation(context, bone)
    if target is not None:
        set_pose_bone_visual_matrix(context, arm, target, sample["target_matrix"])
        for bone in snap_context["followers"]:
            set_pose_bone_visual_matrix(context, arm, bone, matrices[bone.name])
        set_settings_control_prop_value(settings_bone, prop_name, True)
        context.view_layer.update()


def compensate_additive_pose_rotation(context, bone):
    # Subtract the angles added in local space from the basis assigned to match the pose.
    parent = bone.parent
    parent_matrices = dict(parent_matrix=parent.matrix, parent_matrix_local=parent.bone.matrix_local) if parent else {}
    basis = bone.matrix_basis
    evaluated = bone.bone.convert_local_to_pose(bone.matrix, bone.bone.matrix_local, invert=True,
                                                **parent_matrices)
    order = bone.rotation_mode if bone.rotation_mode not in {'QUATERNION', 'AXIS_ANGLE'} else 'XYZ'
    desired_angles = basis.to_euler(order)
    evaluated_angles = evaluated.to_euler(order, desired_angles)
    corrected = Euler(tuple(2 * desired - actual for desired, actual in zip(desired_angles, evaluated_angles)), order)
    bone.matrix_basis = Matrix.LocRotScale(basis.to_translation(), corrected, basis.to_scale())
    context.view_layer.update()


def set_settings_control_prop_value(settings_bone: bpy.types.PoseBone, prop_name: str, enabled: bool):
    if settings_prop_uses_bool(settings_bone, prop_name):
        settings_bone[prop_name] = bool(enabled)
    else:
        settings_bone[prop_name] = 1.0 if enabled else 0.0
    settings_bone.id_data.update_tag()

def settings_prop_uses_bool(settings_bone: bpy.types.PoseBone, prop_name: str) -> bool:
    if prop_name in settings_bone and isinstance(settings_bone[prop_name], bool):
        return True

    lower_name = prop_name.lower()
    return (
        "follows " in lower_name
        or "follow " in lower_name
        or "ignores " in lower_name
        or "ignore " in lower_name
        or "root_ignore" in lower_name
    )

def snap_ik_control_frame(
    context: bpy.types.Context,
    settings_bone: bpy.types.PoseBone,
    prop_name: str,
    direction: str,
    chain: list[bpy.types.PoseBone],
    fkb: bpy.types.PoseBone,
    ikb: bpy.types.PoseBone,
    ptb: bpy.types.PoseBone,
    frame: int,
    keyframe=False,
):
    context.scene.frame_set(frame)
    if direction == 'FK_TO_IK':
        set_settings_control_prop_value(settings_bone, prop_name, False)
        context.view_layer.update()

        arm = settings_bone.id_data
        ik_matrix = ik_snap_target_matrix(fkb, ikb)
        pole_position = pose_pole_position_for_ik_context(arm, fkb, ptb, chain) if len(chain) > 1 else fkb.head.copy()

        set_pose_bone_visual_matrix(context, arm, ikb, ik_matrix)
        set_pose_bone_visual_matrix_translation(context, arm, ptb, pole_position)
        context.view_layer.update()
        set_settings_control_prop_value(settings_bone, prop_name, True)
        context.view_layer.update()

        if keyframe:
            keyframe_pose_bone_transform(ikb, frame)
            keyframe_pose_bone_transform(ptb, frame)
            keyframe_settings_prop(settings_bone, prop_name, frame)
        return

    set_settings_control_prop_value(settings_bone, prop_name, True)
    context.view_layer.update()
    visual_matrices = {pbone.name: pbone.matrix.copy() for pbone in chain}

    set_settings_control_prop_value(settings_bone, prop_name, False)
    context.view_layer.update()
    restore_pose_bone_matrices(context, chain, visual_matrices)

    if keyframe:
        for pbone in chain:
            keyframe_pose_bone_transform(pbone, frame)
        keyframe_settings_prop(settings_bone, prop_name, frame)

class NWO_OT_KeyframeControlRigSettings(bpy.types.Operator):
    bl_idname = "nwo.keyframe_control_rig_settings"
    bl_label = "Keyframe Non-Zero Pose Controls"
    bl_description = "Adds keyframes at the current frame for all non-zero CTRL_settings pose control properties"
    bl_options = {"UNDO"}

    @classmethod
    def poll(cls, context):
        arm = context.object
        return bool(arm and arm.type == 'ARMATURE' and arm.pose.bones.get(settings_control_name))

    def execute(self, context):
        arm = context.object
        settings_bone = context.object.pose.bones.get(settings_control_name)
        frame = context.scene.frame_current
        keyed_count = 0

        for prop_name in sorted(key for key in settings_bone.keys()):
            try:
                value = float(settings_bone[prop_name])
            except (TypeError, ValueError):
                continue

            if abs(value) <= 1e-6 and not settings_prop_has_fcurve(arm, prop_name):
                continue

            keyframe_settings_prop(settings_bone, prop_name, frame)
            keyed_count += 1

        if keyed_count == 0:
            self.report({'INFO'}, f"No non-zero {settings_control_name} properties to key")
            return {'CANCELLED'}

        self.report({'INFO'}, f"Keyframed {keyed_count} {settings_control_name} propert{'y' if keyed_count == 1 else 'ies'}")
        return {'FINISHED'}

def settings_prop_has_fcurve(arm: bpy.types.Object, prop_name: str) -> bool:
    if arm.animation_data is None or arm.animation_data.action is None:
        return False

    fcurves = utils.get_fcurves(arm.animation_data.action, arm)
    if not fcurves:
        return False

    data_path = settings_prop_data_path(prop_name)
    return any(fcurve.data_path == data_path for fcurve in fcurves)

POSE_BONE_DATA_PATH_RE = re.compile(r'pose\.bones\["((?:[^"\\]|\\.)+)"\]')

def control_rig_bone_category(bone_name: str) -> str | None:
    if bone_name.startswith("IK_"):
        return 'IK'
    if bone_name.startswith("PT_"):
        return 'PT'
    if bone_name.startswith("FK_"):
        return 'FK'
    if is_control_bone_name(bone_name):
        return 'OTHER'

    return None


def remove_control_rig_transform_fcurves(
    action: bpy.types.Action,
    arm: bpy.types.Object,
    categories: set[str],
    bone_names: set[str] | None = None,
) -> tuple[int, int]:
    fcurves = utils.get_fcurves(action, arm)
    if not fcurves:
        return 0, 0

    removed_keyframes = 0
    removed_curves = 0
    for fcurve in list(fcurves):
        match = POSE_BONE_DATA_PATH_RE.match(fcurve.data_path)
        if match is None:
            continue

        bone_name = bpy.utils.unescape_identifier(match.group(1))
        if bone_names is not None and bone_name not in bone_names:
            continue
        if control_rig_bone_category(bone_name) not in categories:
            continue
        if fcurve.data_path not in pose_bone_transform_paths(bone_name):
            continue

        removed_keyframes += len(fcurve.keyframe_points)
        fcurves.remove(fcurve)
        removed_curves += 1

    return removed_keyframes, removed_curves


class NWO_OT_ClearControlRigKeyframes(bpy.types.Operator):
    bl_idname = "nwo.clear_control_rig_keyframes"
    bl_label = "Clear Control Rig Keyframes for Current Animation"
    bl_description = "Removes selected control-bone transform keyframes from the active armature's current animation"
    bl_options = {"UNDO"}

    clear_ik: bpy.props.BoolProperty(
        name="IK Controls",
        description="Clear transform keyframes from IK control bones",
        default=True,
    )
    clear_pt: bpy.props.BoolProperty(
        name="PT Controls",
        description="Clear transform keyframes from pole-target control bones",
        default=True,
    )
    clear_fk: bpy.props.BoolProperty(
        name="FK Controls",
        description="Clear transform keyframes from FK control bones",
        default=True,
    )
    clear_other: bpy.props.BoolProperty(
        name="Other Controls",
        description="Clear transform keyframes from other CTRL_ control bones",
        default=True,
    )
    selected_only: bpy.props.BoolProperty(
        name="Selected Bones Only",
        description="Only clear transform keyframes from selected bones of the enabled control types",
        default=False,
    )

    @classmethod
    def poll(cls, context):
        arm = context.object
        return bool(
            arm
            and arm.type == 'ARMATURE'
            and arm.animation_data
            and arm.animation_data.action
        )

    def invoke(self, context, _event):
        return context.window_manager.invoke_props_dialog(self, width=360)

    def draw(self, context):
        layout = self.layout
        layout.label(text="Control types to clear:")
        col = layout.column(align=True)
        col.prop(self, "clear_ik")
        col.prop(self, "clear_pt")
        col.prop(self, "clear_fk")
        col.prop(self, "clear_other")
        layout.separator()
        layout.prop(self, "selected_only")
        layout.separator()
        layout.label(text=f'Current animation: {context.object.animation_data.action.name}', icon='ACTION')

    def execute(self, context):
        arm = context.object
        action = arm.animation_data.action
        categories = {
            category
            for enabled, category in (
                (self.clear_ik, 'IK'),
                (self.clear_pt, 'PT'),
                (self.clear_fk, 'FK'),
                (self.clear_other, 'OTHER'),
            )
            if enabled
        }
        if not categories:
            self.report({'WARNING'}, "Select at least one control type")
            return {'CANCELLED'}

        bone_names = None
        if self.selected_only:
            bone_names = {bone.name for bone in context.selected_pose_bones or []}
            if not bone_names:
                self.report({'WARNING'}, "Select at least one control bone in Pose Mode")
                return {'CANCELLED'}

        removed_keyframes, removed_curves = remove_control_rig_transform_fcurves(action, arm, categories, bone_names)
        if removed_curves == 0:
            self.report({'INFO'}, f'No selected control rig keyframes found in "{action.name}"')
            return {'CANCELLED'}

        self.report(
            {'INFO'},
            f'Cleared {removed_keyframes} keyframes from {removed_curves} control rig curves in "{action.name}"',
        )
        return {'FINISHED'}


class NWO_OT_ClearPoseControlKeyframes(bpy.types.Operator):
    bl_idname = "nwo.clear_pose_control_keyframes"
    bl_label = "Clear Pose Controls Keyframes"
    bl_description = "Removes all CTRL_settings property keyframes from the active armature's current animation"
    bl_options = {"UNDO"}

    @classmethod
    def poll(cls, context):
        arm = context.object
        return bool(arm and arm.type == 'ARMATURE' and arm.animation_data and arm.animation_data.action)

    def execute(self, context):
        arm = context.object
        action = arm.animation_data.action
        removed_keyframes, removed_curves = remove_control_rig_settings_fcurves(action, arm)
        if removed_curves == 0:
            self.report({'INFO'}, f'No pose control keyframes found in "{action.name}"')
            return {'CANCELLED'}

        self.report(
            {'INFO'},
            f'Cleared {removed_keyframes} keyframes from {removed_curves} pose control curves in "{action.name}"',
        )
        return {'FINISHED'}

def fk_bones_from_ik_prop(arm: bpy.types.Object, prop_name: str) -> list[bpy.types.PoseBone]:
    bones = []
    for pbone in arm.pose.bones:
        if pbone.name.startswith("FK_") and ik_blend_property_name(pbone.name) == prop_name:
            bones.append(pbone)

    return bones

def fk_bone_from_ik_prop(arm: bpy.types.Object, prop_name: str) -> bpy.types.PoseBone | None:
    bones = fk_bones_from_ik_prop(arm, prop_name)
    return bones[0] if bones else None

def settings_prop_affected_pose_bones(arm: bpy.types.Object, prop_name: str) -> list[bpy.types.PoseBone]:
    animation_data = arm.animation_data
    if animation_data is None:
        return []

    prop_path = settings_prop_data_path(prop_name)
    affected_names = []
    for fcurve in animation_data.drivers:
        driver = fcurve.driver
        if not any(
            target.id == arm and target.data_path == prop_path
            for var in driver.variables
            for target in var.targets
        ):
            continue

        match = POSE_BONE_DATA_PATH_RE.search(fcurve.data_path)
        if match is not None:
            affected_names.append(bpy.utils.unescape_identifier(match.group(1)))

    return [
        arm.pose.bones[name]
        for name in dict.fromkeys(affected_names)
        if arm.pose.bones.get(name) is not None
    ]

def fk_chain_for_end_bone(fkb: bpy.types.PoseBone) -> list[bpy.types.PoseBone]:
    chain = []
    pbone = fkb
    while pbone is not None and pbone.name.startswith("FK_"):
        if is_finger_ik_source_name(fkb.name) and not is_finger_ik_chain_source_name(pbone.name):
            break
        chain.append(pbone)
        if len(chain) == 4 and is_hoof_ik_endpoint(fkb):
            break
        pbone = pbone.parent

    chain.reverse()
    return chain

def ik_bake_frames(context, arm: bpy.types.Object, action: bpy.types.Action | None, source_bones: list[bpy.types.PoseBone], prop_name: str) -> list[int]:
    if action is None:
        return [context.scene.frame_current]

    fcurves = utils.get_fcurves(action, arm)
    if not fcurves:
        return [context.scene.frame_current]

    source_paths = set()
    for pbone in source_bones:
        source_paths.update(pose_bone_transform_paths(pbone.name))
    source_paths.add(settings_prop_data_path(prop_name))

    frames = fcurve_keyframes(fcurve for fcurve in fcurves if fcurve.data_path in source_paths)
    if not frames:
        frames = fcurve_keyframes(fcurves)
    if not frames:
        return [context.scene.frame_current]

    start = floor(min(frames))
    end = ceil(max(frames))
    if end < start:
        return [context.scene.frame_current]

    return list(range(start, end + 1))

def pose_bone_transform_paths(bone_name: str) -> tuple[str, ...]:
    prefix = f'pose.bones["{bpy.utils.escape_identifier(bone_name)}"].'
    return (
        f"{prefix}location",
        f"{prefix}rotation_euler",
        f"{prefix}rotation_quaternion",
        f"{prefix}rotation_axis_angle",
        f"{prefix}scale",
    )

def settings_prop_data_path(prop_name: str) -> str:
    return f'pose.bones["{settings_control_name}"]["{bpy.utils.escape_identifier(prop_name)}"]'

def fcurve_keyframes(fcurves) -> set[float]:
    frames = set()
    for fcurve in fcurves:
        for keyframe_point in fcurve.keyframe_points:
            frames.add(keyframe_point.co[0])

    return frames

def calculate_pose_pole_position(root_bone: bpy.types.PoseBone, mid_bone: bpy.types.PoseBone, end_bone: bpy.types.PoseBone, pole_target: bpy.types.PoseBone | None = None, distance_scale=1.25) -> Vector:
    a = root_bone.head.copy()
    b = mid_bone.head.copy()
    c = end_bone.head.copy()

    ac = c - a
    if ac.length < 1e-6:
        return b.copy()

    ac_dir = ac.normalized()
    projection = a + ac_dir * ((b - a).dot(ac_dir))
    pole_dir = b - projection

    # Within a nearly straight limb, retain the previous projected bend side.
    # Reusing that direction exactly also makes repeated snaps idempotent.
    threshold = max((b-a).length, (c-b).length) * .005
    if pole_dir.length < threshold and pole_target is not None:
        previous = pole_target.matrix.translation - b
        previous -= ac_dir * previous.dot(ac_dir)
        if previous.length > 1e-6:
            pole_dir = previous.normalized()

    if pole_dir.length < 1e-6:
        pole_dir = mid_bone.matrix.to_3x3().col[0].copy()

    if pole_dir.length < 1e-6:
        pole_dir = Vector((0.0, 0.0, 1.0))

    pole_dir.normalize()
    dist = max((b - a).length, (c - b).length) * distance_scale
    return b + pole_dir * dist

def pose_pole_position_for_ik_context(arm: bpy.types.Object | None, fkb: bpy.types.PoseBone, pole_target: bpy.types.PoseBone | None, chain: list[bpy.types.PoseBone], distance_scale=1.25) -> Vector:
    if len(chain) < 2:
        return fkb.head.copy()

    mid = chain[1] if len(chain) == 4 and is_hoof_ik_endpoint(fkb) else chain[-2]
    pole_position = calculate_pose_pole_position(chain[0], mid, fkb, pole_target, distance_scale)
    # Match the solver's calibrated angle in the current pose, including roll
    # around straight rest chains.
    con = pose_ik_constraint(fkb)
    if con is not None:
        pole_position = compensate_pose_pole_position_for_ik_angle(chain[0], fkb, pole_position, con.pole_angle)
    if is_hand_ik_source_name(fkb.name) and is_halo1_first_person_armature(arm):
        pole_position = compact_arm_pole_position(chain[0].head, mid.head, fkb.head, pole_position)
    return pole_position

def pose_ik_constraint(pbone: bpy.types.PoseBone) -> bpy.types.Constraint | None:
    fallback = None
    for con in pbone.constraints:
        if con.type != 'IK':
            continue
        if con.name == ik_constraint_name or con.name.startswith(f"{ik_constraint_name}."):
            return con
        if fallback is None:
            fallback = con

    return fallback

def compensate_pose_pole_position_for_ik_angle(root_bone: bpy.types.PoseBone, end_bone: bpy.types.PoseBone, pole_position: Vector, pole_angle: float) -> Vector:
    chain_axis = end_bone.head - root_bone.head
    if chain_axis.length < 1e-6:
        return pole_position

    pole_offset = pole_position - root_bone.head
    if pole_offset.length < 1e-6:
        return pole_position

    # Construct the pole plane from the requested angle around the root bone.
    # Rotating the old pole by an angle around the chain is only approximate
    # when the upper limb and chain axes differ, and causes visible snap drift.
    root_axis = root_bone.tail - root_bone.head
    if root_axis.length > 1e-6 and abs(root_axis.normalized().dot(chain_axis.normalized())) > 1e-5:
        root_axis.normalize()
        axis = chain_axis.normalized()
        reference = root_bone.matrix.to_3x3().col[0].normalized()
        projected = Matrix.Rotation(-pole_angle, 3, root_axis) @ reference
        if root_axis.dot(axis) < 0:
            projected.negate()
        radial = projected - axis * projected.dot(axis)
        distance = (pole_offset - axis * pole_offset.dot(axis)).length
        if radial.length > 1e-6 and distance > 1e-6:
            return root_bone.head + axis * pole_offset.dot(axis) + radial.normalized() * distance

    current_angle = calculate_pose_pole_angle(root_bone, end_bone, pole_position)
    angle = angle_delta(current_angle, pole_angle)
    if abs(angle) < 1e-6:
        return pole_position

    axis = chain_axis.normalized()
    candidate = root_bone.head + (Matrix.Rotation(angle, 4, axis) @ pole_offset)
    alternate = root_bone.head + (Matrix.Rotation(-angle, 4, axis) @ pole_offset)
    if angle_distance(calculate_pose_pole_angle(root_bone, end_bone, alternate), pole_angle) < angle_distance(calculate_pose_pole_angle(root_bone, end_bone, candidate), pole_angle):
        return alternate

    return candidate

def calculate_pose_pole_angle(root_bone: bpy.types.PoseBone, end_bone: bpy.types.PoseBone, pole_position: Vector, use_tail=False) -> float:
    root_axis = root_bone.tail - root_bone.head
    chain_end = end_bone.tail if use_tail else end_bone.head
    chain_axis = chain_end - root_bone.head
    pole_axis = pole_position - root_bone.head

    if root_axis.length < 1e-6 or chain_axis.length < 1e-6 or pole_axis.length < 1e-6:
        return 0.0

    pole_normal = chain_axis.cross(pole_axis)
    if pole_normal.length < 1e-6:
        return 0.0

    projected_pole_axis = pole_normal.cross(root_axis)
    if projected_pole_axis.length < 1e-6:
        return 0.0

    root_axis.normalize()
    projected_pole_axis.normalize()
    reference_axis = root_bone.matrix.to_3x3().col[0].normalized()

    return -atan2(
        root_axis.dot(reference_axis.cross(projected_pole_axis)),
        reference_axis.dot(projected_pole_axis),
    )

def angle_delta(angle: float, target: float) -> float:
    return (angle - target + pi) % (2.0 * pi) - pi

def angle_distance(angle: float, target: float) -> float:
    return abs(angle_delta(angle, target))

def active_armature_constraint_follow_targets(arm: bpy.types.Object | None, pbone: bpy.types.PoseBone) -> list[bpy.types.PoseBone]:
    if arm is None:
        return []

    targets = []
    for con in pbone.constraints:
        if con.type != 'ARMATURE' or con.mute or abs(con.influence) < 1e-6:
            continue

        for target in con.targets:
            if target.target != arm or abs(target.weight) < 1e-6:
                continue

            target_bone = arm.pose.bones.get(target.subtarget)
            if target_bone is not None:
                targets.append(target_bone)

    return targets

def compensate_matrix_for_active_armature_follow_targets(arm: bpy.types.Object | None, pbone: bpy.types.PoseBone, matrix: Matrix) -> Matrix:
    if not active_armature_constraint_follow_targets(arm, pbone):
        return matrix.copy()

    # Armature targets are blended, not applied in sequence. Recover the
    # evaluated follow transform so root + weapon (or root + IK) is undone once.
    parent = pbone.parent
    parent_matrices = dict(parent_matrix=parent.matrix, parent_matrix_local=parent.bone.matrix_local) if parent else {}
    unconstrained = pbone.bone.convert_local_to_pose(pbone.matrix_basis, pbone.bone.matrix_local, **parent_matrices)
    follow = pbone.matrix @ unconstrained.inverted_safe()
    return follow.inverted_safe() @ matrix

def set_pose_bone_visual_matrix(context: bpy.types.Context, arm: bpy.types.Object | None, pbone: bpy.types.PoseBone, matrix: Matrix, *, update=True):
    matrix = compensate_matrix_for_active_armature_follow_targets(arm, pbone, matrix)
    pbone.matrix = matrix

    if update:
        context.view_layer.update()

def set_pose_bone_visual_matrix_translation(context: bpy.types.Context, arm: bpy.types.Object | None, pbone: bpy.types.PoseBone, translation: Vector):
    matrix = pbone.matrix.copy()
    matrix.translation = translation
    set_pose_bone_visual_matrix(context, arm, pbone, matrix)

def set_pose_bone_matrix_translation(pbone: bpy.types.PoseBone, translation: Vector):
    matrix = pbone.matrix.copy()
    matrix.translation = translation
    pbone.matrix = matrix

def keyframe_pose_bone_transform(pbone: bpy.types.PoseBone, frame: float):
    pbone.keyframe_insert(data_path="location", frame=frame)
    if pbone.rotation_mode == 'QUATERNION':
        pbone.keyframe_insert(data_path="rotation_quaternion", frame=frame)
    elif pbone.rotation_mode == 'AXIS_ANGLE':
        pbone.keyframe_insert(data_path="rotation_axis_angle", frame=frame)
    else:
        pbone.keyframe_insert(data_path="rotation_euler", frame=frame)
    pbone.keyframe_insert(data_path="scale", frame=frame)

def keyframe_settings_prop(settings_bone: bpy.types.PoseBone, prop_name: str, frame: float):
    settings_bone.keyframe_insert(data_path=f'["{prop_name}"]', frame=frame)

def set_settings_prop_key_interpolation(arm: bpy.types.Object, prop_name: str, frames: list[int]):
    if arm.animation_data is None or arm.animation_data.action is None:
        return

    fcurves = utils.get_fcurves(arm.animation_data.action, arm)
    if not fcurves:
        return

    data_path = settings_prop_data_path(prop_name)
    frame_set = set(frames)
    for fcurve in fcurves:
        if fcurve.data_path != data_path:
            continue

        for keyframe_point in fcurve.keyframe_points:
            if round(keyframe_point.co[0]) in frame_set:
                keyframe_point.interpolation = 'CONSTANT'
        fcurve.update()
        break

def legacy_hoof_upgrades(arm: bpy.types.Object):
    candidates = {}
    for foot in arm.pose.bones:
        if not foot.bone.use_deform or not is_hoof_ik_endpoint(foot):
            continue
        hock = foot.parent
        control = arm.pose.bones.get(fk_control_name(foot.name))
        if (control is not None and control.parent is not None
                and control.parent.name == fk_control_name(hock.parent.name)
                and arm.pose.bones.get(fk_control_name(hock.name)) is None):
            candidates[hock.name] = foot.name
    if not candidates:
        return (), ()

    # Deform hocks on old rigs could be animated directly. Replacing those
    # deform transforms with FK controls would hide existing animation.
    posed = {name for name in candidates
             if arm.pose.bones[name].constraints or not arm.pose.bones[name].matrix_basis.is_identity}
    paths = {path: name for name in candidates for path in pose_bone_transform_paths(name)}
    if arm.animation_data is not None:
        posed.update(paths[fc.data_path] for fc in arm.animation_data.drivers if fc.data_path in paths)
    for action, slot, *_ in control_rig_action_bakes(arm, bpy.data.actions):
        bag = anim_utils.action_get_channelbag_for_slot(action, slot)
        posed.update(paths[fc.data_path] for fc in bag.fcurves if fc.data_path in paths)
    return tuple(foot for name, foot in candidates.items() if name not in posed), tuple(sorted(posed))


class NWO_OT_BuildControlRig(bpy.types.Operator):
    bl_idname = "nwo.build_control_rig"
    bl_label = "Build Control Rig"
    bl_description = "Generates body and facial FK controls and limb IK controls for this armature"
    bl_options = {"UNDO"}
    
    @classmethod
    def poll(cls, context):
        return context.object and context.object.type == 'ARMATURE'
    
    apply_deform_bone_shape: bpy.props.BoolProperty(
        name="Apply Deform Bone Shape",
        description="Applies a custom bone shape to deform bones before applying the control rig",
        default=True,
    )

    preserve_custom_controls: bpy.props.BoolProperty(
        name="Preserve Custom Controls", default=True,
        description="Keep existing control shapes, colours, poses and edited rest transforms when updating",
    )
    
    def execute(self, context):
        arm = context.object
        from .enhancements import shape_snapshot, restore_custom_controls, RIG_VERSION
        saved = shape_snapshot(arm) if self.preserve_custom_controls else {}
        previous_version = int(arm.get('foundry_control_rig_version',0))
        any_pose_bones = any(b.name for b in arm.pose.bones if b.name.endswith(("_pitch", "_yaw")))
        rig = HaloRig(context, scale=scene_control_scale(), has_pose_bones=any_pose_bones)
        rig.rig_ob = arm
        rig.rig_data = arm.data
        rig.rig_pose = arm.pose

        aim_control = None
        if any_pose_bones:
            aim_control = utils.get_pose_bone(arm, arm.nwo.control_aim) if arm.nwo.control_aim else None
            if aim_control is None:
                aim_control = utils.get_pose_bone(arm, aim_control_name)
            if aim_control is None:
                rig.build_bones()
                rig.rig_pose = arm.pose

        rig.build_and_apply_control_shapes(
            aim_control=aim_control,
            reverse_control=arm.nwo.invert_control_aim,
            constraints_only=False,
        )
        
        if self.apply_deform_bone_shape:
            rig.apply_halo_bone_shape()

        update_existing_rig = armature_has_fk_ik_control_rig(arm)
        hoof_upgrades, posed_hocks = legacy_hoof_upgrades(arm) if update_existing_rig else ((), ())
        rig.build_fk_ik_rig(
            reverse_controls=arm.nwo.invert_control_rig,
            constraints_only=update_existing_rig,
            hoof_upgrades=hoof_upgrades,
            upgrade_face=True,
        )
        rig.generate_bone_collections()
        if utils.get_game(use_external=False) in {'halo1', 'halo2', 'halo3', 'halo3odst'}:
            from ..animation.generate_blend_screen_poses import ensure_legacy_aim_control
            ensure_legacy_aim_control(arm)
        if saved:
            restore_custom_controls(arm,saved)
        arm['foundry_last_rig_update'] = f"Version {previous_version} to {RIG_VERSION}; custom controls {'preserved' if saved else 'regenerated'}"
        if posed_hocks:
            self.report({'WARNING'}, "Kept existing leg rig for posed or animated hocks: " + ', '.join(posed_hocks))
        self.report({'INFO'}, "Updated Control Rig" if update_existing_rig else "Built Control Rig")
        return {'FINISHED'}
    
    def invoke(self, context, _):
        return context.window_manager.invoke_props_dialog(self)
    
    def draw(self, context):
        from .enhancements import RIG_VERSION
        if armature_has_control_rig(context.object):
            version = int(context.object.get('foundry_control_rig_version',0))
            self.layout.label(text=f"Control rig version {version} → {RIG_VERSION}")
            self.layout.label(text="Adds facial FK controls for supported joints.")
            self.layout.prop(self,"preserve_custom_controls")
        self.layout.prop(self, "apply_deform_bone_shape")


class NWO_OT_ClearControlRig(bpy.types.Operator):
    bl_idname = "nwo.clear_control_rig"
    bl_label = "Clear Control Rig"
    bl_description = "Removes generated FK, IK, and control bones from this armature"
    bl_options = {"UNDO"}

    @classmethod
    def poll(cls, context):
        arm = context.object
        return bool(arm and arm.type == 'ARMATURE' and generated_control_bone_names(arm))

    def execute(self, context):
        arm = context.object
        control_bone_names = generated_control_bone_names(arm)
        if not control_bone_names:
            self.report({'INFO'}, "No control rig bones found")
            return {'CANCELLED'}

        original_mode = context.mode
        utils.set_object_mode(context)
        utils.set_active_object(arm)
        anchors = {con.target for pb in arm.pose.bones if pb.name.startswith('CTRL_MCH_world_')
                   for con in pb.constraints if con.type == 'COPY_TRANSFORMS' and con.target
                   and con.target.get('foundry_space_anchor')}

        try:
            clear_control_rig_constraints(arm, control_bone_names)
            remove_order = control_bone_remove_order(arm, control_bone_names)

            bpy.ops.object.mode_set(mode='EDIT', toggle=False)
            edit_bones = arm.data.edit_bones
            removed_count = 0
            for name in remove_order:
                bone = edit_bones.get(name)
                if bone is None:
                    continue

                edit_bones.remove(bone)
                removed_count += 1

            bpy.ops.object.mode_set(mode='OBJECT', toggle=False)
            arm.nwo.invert_control_rig = False
            if arm.nwo.control_aim in control_bone_names:
                arm.nwo.control_aim = ""
                arm.nwo.invert_control_aim = False

            rig = HaloRig(context, scale=scene_control_scale())
            rig.rig_ob = arm
            rig.rig_data = arm.data
            rig.rig_pose = arm.pose
            rig.generate_bone_collections()
            remove_control_bone_collections(arm.data)
            # Remove only generated anchors no longer referenced by another rig.
            for anchor in anchors:
                if anchor.users == len(anchor.users_collection):
                    bpy.data.objects.remove(anchor, do_unlink=True)
            for name in ('foundry_control_rig_version', 'foundry_rig_report', 'foundry_last_rig_update'):
                if name in arm: del arm[name]

        finally:
            utils.restore_mode(original_mode)

        self.report({'INFO'}, f"Cleared {removed_count} control rig bones")
        return {'FINISHED'}

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)
    
class NWO_OT_InvertControlRig(bpy.types.Operator):
    bl_idname = "nwo.invert_control_rig"
    bl_label = "Invert Control Rig"
    bl_description = "Inverts the constraint relationship between the control (FK & IK) rig and deform bones"
    bl_options = {"UNDO"}
    
    @classmethod
    def poll(cls, context):
        return context.object and context.object.type == 'ARMATURE'
    
    def execute(self, context):
        arm = context.object
        from .enhancements import shape_snapshot, restore_custom_controls
        saved = shape_snapshot(arm)
        any_pose_bones = any(b.name for b in arm.pose.bones if b.name.endswith(("_pitch", "_yaw")))
        rig = HaloRig(context, scale=scene_control_scale(), has_pose_bones=any_pose_bones)
        rig.rig_ob = arm
        rig.rig_data = arm.data
        rig.rig_pose = arm.pose
        
        rig.build_fk_ik_rig(
            reverse_controls=(not arm.nwo.invert_control_rig),
            constraints_only=True,
        )
        restore_custom_controls(arm, saved)
        self.report({'INFO'}, f"Inverted Control Rig - {'Deform bones in control' if arm.nwo.invert_control_rig else 'Control bones in control'}")
        return {'FINISHED'}

class NWO_OT_InvertAimControl(bpy.types.Operator):
    bl_idname = "nwo.invert_aim_control"
    bl_label = "Invert Aim Control"
    bl_description = "Inverts the constraint relationship between the Aim Control and aim pitch / aim yaw bones. Allows the aim pitch and aim yaw bones to control the aim control bone"
    bl_options = {"UNDO"}
    
    @classmethod
    def poll(cls, context):
        return context.object and context.object.type == 'ARMATURE' and context.object.nwo.control_aim.strip()
    
    def execute(self, context):
        arm = context.object
        aim_control_name = context.object.nwo.control_aim
        aim_control = utils.get_pose_bone(arm, aim_control_name)
        if aim_control is None:
            self.report({'WARNING'}, f"Failed to find aim control bone named {aim_control_name}")
            return {'CANCELLED'}
        
        rig = HaloRig(context, has_pose_bones=True)
        rig.rig_ob = arm
        rig.rig_data = arm.data
        rig.rig_pose = arm.pose
        rig.build_and_apply_control_shapes(
            aim_control=aim_control,
            aim_control_only=True,
            reverse_control=(not arm.nwo.invert_control_aim),
            constraints_only=True,
        )
        self.report({'INFO'}, f"Aim pitch & yaw now control {aim_control_name}" if arm.nwo.invert_control_aim else f"{aim_control_name} controls aim pitch & yaw")
        return {'FINISHED'}

class NWO_OT_AddRig(bpy.types.Operator):
    bl_idname = "nwo.add_rig"
    bl_label = "Add Halo Rig"
    bl_description = ""
    bl_options = {"REGISTER", "UNDO"}
    
    has_pose_bones: bpy.props.BoolProperty(default=True)
    # wireframe: bpy.props.BoolProperty(name="Wireframe Control Shapes", description="Makes the control shapes wireframe rather than solid", default=True)

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    def execute(self, context):
        add_rig(context, self.has_pose_bones)
        return {"FINISHED"}
    
    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'has_pose_bones', text='Add Aim Bones')
        # layout.prop(self, 'wireframe')
    
class NWO_OT_SelectArmature(bpy.types.Operator):
    bl_label = "Select Armature"
    bl_idname = "nwo.select_armature"
    bl_options = {'UNDO', 'REGISTER'}
    bl_description = "Sets the main scene armature as the active object, optionallu creating one if no armature exists"
    
    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'
    
    has_pose_bones: bpy.props.BoolProperty(default=True)
    # wireframe: bpy.props.BoolProperty(name="Wireframe Control Shapes", description="Makes the control shapes wireframe rather than solid")
    create_arm: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        if self.create_arm:
            add_rig(context, self.has_pose_bones)
            return {'FINISHED'}
        
        objects = context.view_layer.objects
        scene = context.scene
        scene_nwo = utils.get_scene_props()
        if scene_nwo.main_armature:
            arm = scene_nwo.main_armature
        else:
            rigs = [ob for ob in objects if ob.type == 'ARMATURE']
            if not rigs:
                # self.report({'WARNING'}, "No Armature in Scene")
                self.create_arm = True
                return context.window_manager.invoke_props_dialog(self)
            elif len(rigs) > 1:
                self.report({'WARNING'}, "Multiple Armatures found. Please validate rig under Foundry Tools > Rig Tools")
            arm = rigs[0]
        utils.deselect_all_objects()
        arm.hide_set(False)
        arm.hide_select = False
        arm.select_set(True)
        utils.set_active_object(arm)
        self.report({'INFO'}, F"Selected {arm.name}")

        return {'FINISHED'}
    
    def draw(self, context):
        layout = self.layout
        layout.label(text='No Armature in Scene. Press OK to create one')
        layout.prop(self, 'has_pose_bones', text='With Aim Bones')
        
def add_rig(context, has_pose_bones):
    scene_nwo = utils.get_scene_props()
    scale = 1
    rig = HaloRig(context, forward=scene_nwo.forward_direction, has_pose_bones=has_pose_bones, set_scene_rig_props=True)
    rig.build_armature()
    rig.build_bones()
    rig.build_and_apply_control_shapes()
