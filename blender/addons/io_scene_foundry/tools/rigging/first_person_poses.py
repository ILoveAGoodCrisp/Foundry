"""Editable ready-pose presets for Foundry's first-person control rigs."""

from math import radians
from pathlib import Path, PureWindowsPath

import bpy
from mathutils import Euler, Matrix, Vector

from ... import import_transform, utils
from . import (
    finger_ik_chain_bend_axis, gun_control_name, gun_control_prop_name, is_foot_ik_source_name,
    is_hand_ik_source_name, settings_control_name,
)
from . import create_rig as rig
from .enhancements import finger_chains


POSE_ITEMS = (
    ('PISTOL', 'Pistol', 'Extend both hands for a compact two-handed pistol pose'),
    ('RIFLE', 'Rifle', 'Bring the weapon in and support it with the forward hand'),
    ('MISSILE', 'Missile Launcher', 'Shoulder the launcher with a forward support hand'),
    ('ONE_HANDED', 'One-Handed', 'Hold the weapon in the right hand with the left hand free'),
    ('DUAL_WIELD', 'Dual Wield', 'Hold independent grips on either side of the first-person view'),
    ('ENERGY_SWORD', 'Energy Sword', 'Tilt the blade up and raise the free hand'),
    ('HEAVY_CARRY', 'Heavy Carry', 'Brace a heavy weapon low with a wider support grip'),
    ('UNARMED', 'Unarmed', 'Raise both hands with a relaxed grip'),
    ('LOWERED_READY', 'Lowered Ready', 'Lower the last armed pose while keeping its weapon grips'),
)

ARMED_POSES = tuple(item for item in POSE_ITEMS if item[0] not in {'UNARMED', 'LOWERED_READY'})
BASE_POSES = (('LAST', 'Last Armed Pose', 'Use the most recent armed pose on this rig or start from Rifle'), *ARMED_POSES)
LAST_ARMED_POSE = 'foundry_fp_last_armed_pose'

# Weapon origins in Halo +X forward, +Y left, in metres on a nominal FP rig.
# These are authored starting points informed by the different idle silhouettes.
WEAPON_ORIGINS = {
    'halo1': ((.48, -.07, -.20), (.23, -.13, -.24), (-.08, -.21, -.12)),
    'halo2': ((.53, -.12, -.17), (.20, -.11, -.24), (-.09, -.20, -.10)),
    'halo3': ((.66, -.13, -.13), (.25, -.12, -.22), (.03, -.21, -.12)),
    'halo3odst': ((.52, -.12, -.17), (.25, -.12, -.22), (.03, -.21, -.12)),
    'reach': ((.68, -.12, -.16), (.24, -.12, -.23), (.46, -.22, -.20)),
    'halo4': ((.69, -.13, -.16), (.25, -.12, -.23), (.47, -.22, -.18)),
    'halo2a': ((.72, -.15, -.17), (.24, -.12, -.24), (.47, -.22, -.18)),
}

# Palm angles use the deform wrist axes of the two FP skeleton families.
WRIST_ANGLES = {
    'PISTOL': ((-42, -8, -29), (2, -5, 10), (8, -123, 85), (5, 5, -85)),
    'RIFLE': ((-73, -7, -66), (2, -4, 16), (0, -85, 51), (2, 8, -82)),
    'MISSILE': ((35, -12, -9), (2, -12, 8), (22, 132, 108), (6, -5, -81)),
    'ONE_HANDED': ((-18, -15, -22), (2, -5, 10), (5, -104, 78), (5, 5, -85)),
    'DUAL_WIELD': ((-2, -5, -10), (2, -5, 10), (-5, 5, 85), (5, 5, -85)),
    'ENERGY_SWORD': ((54, -40, -24), (-4, -6, 8), (12, -109, 80), (10, 4, -78)),
    'HEAVY_CARRY': ((-70, -6, -57), (4, -3, 15), (0, -79, 49), (3, 8, -80)),
    'UNARMED': ((-28, -10, -24), (25, -10, 24), (12, -104, 76), (20, 8, -84)),
}

FINGER_CURLS = {
    'PISTOL': (55, 60), 'RIFLE': (42, 55), 'MISSILE': (61, 64), 'ONE_HANDED': (16, 60),
    'DUAL_WIELD': (59, 60), 'ENERGY_SWORD': (18, 66), 'HEAVY_CARRY': (60, 66), 'UNARMED': (34, 36),
}
FREE_HANDS = {'ONE_HANDED': {'L'}, 'ENERGY_SWORD': {'L'}, 'UNARMED': {'L', 'R'}}
DUAL_LEFT_GRIP = (-.09, .045, -.025)



def _hand_chains(arm):
    hands = {}
    for prop, fk, ik, pole, chain in rig.ik_target_bake_contexts(arm):
        if not is_hand_ik_source_name(fk.name) or len(chain) != 3:
            continue
        if fk.name.endswith(('.L', '.R')):
            side = fk.name[-1]
        else:
            # Halo CE generates names such as FK_l wriste.
            prefix = fk.name[3:].replace(' ', '_').split('_', 1)[0]
            side = prefix.upper()
        if side in {'L', 'R'}:
            hands[side] = prop, fk, ik, pole, chain
    return hands


def first_person_pose_available(arm):
    if arm is None or arm.type != 'ARMATURE' or arm.mode not in {'OBJECT', 'POSE'}:
        return False
    if (arm.data.pose_position != 'POSE' or arm.nwo.invert_control_rig
            or arm.pose.bones.get(settings_control_name) is None):
        return False
    if arm.animation_data is not None and arm.animation_data.use_tweak_mode:
        return False
    from ..first_person_weapon import _character_name

    path = PureWindowsPath(arm.nwo.node_order_source.casefold())
    is_fp = (_character_name(arm) or {'fp', 'first_person', 'fp_arms'}.intersection((*path.parts, path.stem)))
    if not is_fp and utils.get_pose_bone(arm, 'camera_control') is not None:
        is_fp = not any(bone.name.startswith('IK_') and is_foot_ik_source_name(bone.name)
                        for bone in arm.pose.bones)
    return bool(is_fp and {'L', 'R'}.issubset(_hand_chains(arm)))


def _pose_profile(preset, game):
    pistol, rifle, missile = WEAPON_ORIGINS[game]
    pistol_shoulders = ((pistol[0] - .43, .25, -.25), (pistol[0] - .60, -.26, -.24))
    right_pistol_grip = (-.09, -.045, -.025)
    if preset == 'PISTOL':
        return pistol, 2, pistol_shoulders, ((-.05, .055, -.105), right_pistol_grip)
    if preset == 'ONE_HANDED':
        return pistol, 2, pistol_shoulders, ((.27, .29, -.37), right_pistol_grip)
    if preset == 'RIFLE':
        return rifle, -1, ((.09, .26, -.32), (-.26, -.13, -.17)), ((.30, .065, .02), (-.09, -.06, -.01))
    if preset == 'MISSILE':
        modern = game in {'reach', 'halo4', 'halo2a'}
        shoulders = ((.24, .17, -.37), (.06, -.27, -.23)) if modern else ((.15, .17, -.37), (-.13, -.27, -.23))
        grips = ((.18, .10, .02), (-.10, -.055, -.04)) if modern else ((.62, .085, -.09), (.24, -.045, -.115))
        return missile, -4, shoulders, grips
    if preset == 'DUAL_WIELD':
        reach = pistol[0] - .05
        shoulders = ((reach - .57, .26, -.24), (reach - .57, -.26, -.24))
        return (reach, -.23, pistol[2] - .035), 2, shoulders, (DUAL_LEFT_GRIP, right_pistol_grip)
    if preset == 'ENERGY_SWORD':
        return (.55, -.29, -.22), -37, ((.09, .28, -.27), (-.04, -.26, -.26)), (
            (.49, .27, -.15), (-.09, -.045, .005))
    if preset == 'HEAVY_CARRY':
        return (.18, -.17, -.33), 4, ((.09, .30, -.38), (-.23, -.22, -.26)), (
            (.36, .11, .025), (-.10, -.055, .005))
    return (0, 0, 0), 0, ((-.13, .26, -.29), (-.13, -.26, -.29)), ((.35, .21, -.23), (.39, -.22, -.21))


def _rig_game(arm):
    from ..first_person_weapon import SOURCE_OBJECT

    if source := arm.get(SOURCE_OBJECT):
        if project := utils.project_for_file(Path(source)):
            return project.game
    return utils.get_game(use_external=False)


def _pose_game(arm):
    game = _rig_game(arm)
    return game if game in WEAPON_ORIGINS else 'reach'


def _wrist_angles(preset, game):
    angles = WRIST_ANGLES[preset]
    return angles[2:] if game in {'halo4', 'halo2a'} else angles[:2]


def _arm_lengths(hands):
    return {side: sum((end.bone.head_local - start.bone.head_local).length
                      for start, end in zip(row[4], row[4][1:]))
            for side, row in hands.items()}


def _marker_offsets(arm, gun, wrists):
    """Capture markers in their bone space before moving the current pose."""
    offsets = {'weapon': {}, 'L': {}, 'R': {}}
    inverse = arm.matrix_world.inverted_safe()
    for ob in arm.children:
        if ob.type != 'EMPTY' or ob.parent_type != 'BONE' or not ob.nwo.marker_model_group:
            continue
        parent = arm.pose.bones.get(ob.parent_bone)
        if parent is None:
            continue
        name = '_'.join(ob.nwo.marker_model_group.casefold().replace('_', ' ').split())
        ancestors = parent.parent_recursive
        owner, bone = next(((side, wrist) for side, wrist in wrists.items()
                           if wrist == parent or wrist in ancestors), (None, None))
        if gun is not None and (parent == gun or gun in ancestors):
            owner, bone = 'weapon', gun
        if bone is not None and name not in offsets[owner]:
            offsets[owner][name] = bone.matrix.inverted_safe() @ inverse @ ob.matrix_world
    return offsets


def _wrist_target(weapon, markers, character, side, position, angles, scale, *, weapon_side=None):
    rest = Euler(tuple(radians(value) for value in angles), 'XYZ').to_matrix().to_4x4()
    rest.translation = Vector(position) * scale
    desired = weapon @ rest
    if markers is None:
        return desired
    palm_name = 'left_hand' if side == 'L' else 'right_hand'
    grip_name = 'right_hand' if weapon_side == 'R' else palm_name
    names = (f'{grip_name}_{character}_fp', f'{grip_name}_cyborg',
             f'{grip_name}_{character}', grip_name)
    target = next((markers['weapon'][name] for name in names if name in markers['weapon']), None)
    palm = markers[side].get(palm_name)
    if target is None:
        return desired
    if palm is None:
        # Without a palm marker the preset supplies wrist position and roll.
        # The left marker is still a useful anchor on older FP arm models.
        if grip_name == 'left_hand':
            desired.translation = (weapon @ target).translation - (weapon.to_3x3() @ Vector((.02, -.04, .025))) * scale
        return desired
    marker = weapon @ target
    aligned = marker @ palm.inverted_safe()
    # Generic or third-person grips can aim the wrist in a different direction.
    # Keep their contact position but use the preset's wrist roll in that case.
    angle = desired.to_quaternion().rotation_difference(aligned.to_quaternion()).angle
    if min(angle, abs(angle - radians(360))) <= radians(65):
        return Matrix.LocRotScale(aligned.translation, aligned.to_quaternion(), Vector((1., 1., 1.)))
    desired.translation = marker.translation - desired.to_3x3() @ palm.translation
    return desired


def _deform_wrist(arm, control):
    return next((bone for bone in arm.pose.bones if bone.bone.use_deform
                 and any(con.type == 'COPY_TRANSFORMS' and con.target == arm and con.subtarget == control.name
                         for con in bone.constraints)), control)


def _finger_curl(preset, side, name):
    left, right = FINGER_CURLS[preset]
    value = {'L': left, 'R': right}.get(side, (left + right) / 2)
    if 'thumb' in name:
        return value * .45
    if 'index' in name and (preset == 'DUAL_WIELD' or (side == 'R' and preset != 'UNARMED')):
        return 25
    return value


def _apply_legacy_grip(wrists, preset, bones):
    # CE's space-separated finger names have FK controls without Grip sliders.
    for side, wrist in wrists.items():
        toward_palm = wrist.bone.matrix_local.to_3x3() @ Vector((0, -1 if side == 'L' else 1, 0))
        for finger in wrist.children:
            name = finger.name.lower()
            is_digit = any(digit in name for digit in ('index', 'middle', 'ring', 'pinky', 'thumb'))
            if not name.startswith('fk_') or not is_digit:
                continue
            chain = [finger, *(child for child in finger.children_recursive if child.name.startswith('FK_'))]
            if len(chain) < 2:
                continue
            direction = chain[1].bone.head_local - finger.bone.head_local
            bend = finger_ik_chain_bend_axis(chain)
            if bend is None:
                bend = direction.cross(toward_palm)
            if bend.length_squared < 1e-12:
                continue
            if bend.cross(direction).dot(toward_palm) < 0:
                bend.negate()
            curl = _finger_curl(preset, side, name)
            for bone, weight in zip(chain, (.58, .85, .52)):
                axis = bone.bone.matrix_local.to_3x3().inverted_safe() @ bend
                bone.matrix_basis = Matrix.Rotation(radians(curl * weight), 4, axis)
                bones.add(bone)


def _apply_grip(arm, settings, wrists, preset, bones, props):
    chains = finger_chains(arm)
    if not chains:
        _apply_legacy_grip(wrists, preset, bones)
        return
    for chain in chains:
        for bone in chain:
            if bone not in bones:
                bone.matrix_basis = Matrix.Identity(4)
                bones.add(bone)
    for prop in settings.keys():
        if not prop.startswith(('Grip ', 'Spread ', 'Thumb opposition')):
            continue
        side = {'_l': 'L', '_r': 'R'}.get(prop[-2:], '')
        value = 0
        if prop.startswith('Grip '):
            value = _finger_curl(preset, side, prop)
        elif prop.startswith('Thumb opposition'):
            opposition = 9 if side in FREE_HANDS.get(preset, ()) else 26
            value = {'L': opposition, 'R': -opposition}.get(side, 0)
        settings[prop] = radians(value)
        props.add(prop)


def _weapon_matrix(basis, origin, pitch, scale, lowered, *, roll=0, yaw=0):
    position = Vector(origin)
    if lowered:
        position += Vector((-.025, 0, -.075))
        pitch += 15
    rotation = Euler((radians(roll), radians(pitch), radians(yaw)), 'XYZ')
    matrix = basis @ rotation.to_matrix().to_4x4()
    matrix.translation = basis @ (position * scale)
    return matrix


def apply_first_person_pose(context, arm, preset, key=False, *, lowered=False):
    from ..animation.preview_weapon_ik import _solve_grip
    from ..first_person_weapon import _character_name, first_person_weapon_mount
    from .first_person_offhand import offhand_gun_offset

    hands = _hand_chains(arm)
    settings = arm.pose.bones[settings_control_name]
    game = _pose_game(arm)
    origin, pitch, shoulders, grips = _pose_profile(preset, game)
    weapon_bone = first_person_weapon_mount(arm)
    uses_gun = weapon_bone is not None and utils.remove_node_prefix(weapon_bone.name).casefold() == 'gun'
    weapon_control = arm.pose.bones.get(gun_control_name) if uses_gun else None
    wrists = {side: _deform_wrist(arm, row[1]) for side, row in hands.items()}
    context.view_layer.update()
    markers = _marker_offsets(arm, weapon_bone, wrists)
    character = _character_name(arm).casefold() or 'spartan'
    offhand_mount = offhand_gun_offset(arm, wrists['L']) if preset == 'DUAL_WIELD' else None

    root = next((bone for bone in hands['R'][1].parent_recursive[::-1] if bone.bone.use_deform), None)
    basis = import_transform.rotation_matrix(context.scene.nwo)
    if root is not None:
        basis = root.matrix @ root.bone.matrix_local.inverted_safe() @ basis
    lengths = _arm_lengths(hands)
    scale = sum(lengths.values()) / 1.30
    roll, yaw = (-17, 8) if preset == 'ENERGY_SWORD' else (0, 0)
    weapon = _weapon_matrix(basis, origin, pitch, scale, lowered, roll=roll, yaw=yaw)
    offhand = None
    if preset == 'DUAL_WIELD':
        offhand_origin = (origin[0] - .025, -origin[1], origin[2] - .015)
        offhand = _weapon_matrix(basis, offhand_origin, pitch, scale, lowered)

    bones = {bone for row in hands.values() for bone in row[4]}
    props = {row[0] for row in hands.values()} | {name for name in settings.keys() if name.startswith('IK fingers')}
    props.intersection_update(settings.keys())
    for prop in props:
        settings[prop] = 0.
    for bone in bones:
        bone.matrix_basis = Matrix.Identity(4)
    _apply_grip(arm, settings, wrists, preset, bones, props)
    if preset != 'UNARMED' and weapon_control is not None and gun_control_prop_name in settings:
        settings[gun_control_prop_name] = 1.
        props.add(gun_control_prop_name)
        bones.add(weapon_control)
        rig.set_pose_bone_visual_matrix(context, arm, weapon_control, weapon)
    arm.update_tag()
    context.view_layer.update()

    angles = _wrist_angles(preset, game)
    for index, side in enumerate(('L', 'R')):
        _, wrist, ik, pole, chain = hands[side]
        deform = wrists[side]
        if side in FREE_HANDS.get(preset, ()):
            free_position = Vector(grips[index])
            if lowered:
                free_position.z -= .075
            target = _wrist_target(basis, None, character, side, free_position, angles[index], scale)
        elif side == 'L' and offhand is not None:
            if offhand_mount is not None:
                target = offhand @ offhand_mount.inverted_safe()
            else:
                target = _wrist_target(offhand, None, character, side, grips[index], angles[index], scale)
        else:
            target = _wrist_target(weapon, markers, character, side, grips[index], angles[index], scale)
        # The FK control has a different local basis from the deform wrist.
        target = target @ deform.bone.matrix_local.inverted_safe() @ wrist.bone.matrix_local
        shoulder = basis @ (Vector(shoulders[index]) * scale)
        offset = target.translation - shoulder
        maximum_reach = lengths[side] * .95
        if offset.length > maximum_reach:
            shoulder += offset.normalized() * (offset.length - maximum_reach)
        rig.set_pose_bone_visual_matrix_translation(context, arm, chain[0], shoulder)
        outward = .26 if side == 'L' else -.28
        elbow = shoulder + basis.to_3x3() @ (Vector((.16, outward, -.29)) * scale)
        solved = _solve_grip(chain, target, elbow, 1.)
        rig.restore_pose_bone_matrices(context, chain, solved)
        rig.set_pose_bone_visual_matrix(context, arm, ik, rig.ik_snap_target_matrix(wrist, ik))
        position = rig.pose_pole_position_for_ik_context(arm, wrist, pole, chain)
        rig.set_pose_bone_visual_matrix_translation(context, arm, pole, position)
        bones.update((ik, pole))

    if preset != 'UNARMED' and weapon_bone is not None and weapon_control not in bones:
        rig.set_pose_bone_visual_matrix(context, arm, weapon_bone, weapon)
        bones.add(weapon_bone)
    if key:
        frame = context.scene.frame_current + context.scene.frame_subframe
        for bone in sorted(bones, key=lambda bone: bone.name):
            rig.keyframe_pose_bone_transform(bone, frame)
        for prop in sorted(props):
            rig.keyframe_settings_prop(settings, prop, frame)
    context.view_layer.update()


class NWO_OT_ApplyFirstPersonPose(bpy.types.Operator):
    bl_idname = 'nwo.apply_first_person_pose'
    bl_label = 'First-Person Pose'
    bl_description = 'Apply an editable ready pose to the first-person arms and weapon'
    bl_options = {'REGISTER', 'UNDO'}

    preset: bpy.props.EnumProperty(name='Pose', items=POSE_ITEMS)
    base_pose: bpy.props.EnumProperty(name='Lower From', items=BASE_POSES, default='LAST')
    insert_keys: bpy.props.BoolProperty(name='Insert Keys', default=False)

    def draw(self, context):
        self.layout.prop(self, 'preset')
        if self.preset == 'LOWERED_READY':
            self.layout.prop(self, 'base_pose')
        self.layout.prop(self, 'insert_keys')

    @classmethod
    def poll(cls, context):
        return first_person_pose_available(context.object)

    def execute(self, context):
        from .first_person_offhand import get_offhand_weapon

        arm = context.object
        key = self.insert_keys or context.scene.tool_settings.use_keyframe_insert_auto
        lowered = self.preset == 'LOWERED_READY'
        preset = self.preset
        if lowered:
            preset = self.base_pose if self.base_pose != 'LAST' else arm.get(LAST_ARMED_POSE, 'RIFLE')
            if preset not in {item[0] for item in ARMED_POSES}:
                preset = 'RIFLE'
        apply_first_person_pose(context, arm, preset, key, lowered=lowered)
        if preset != 'UNARMED':
            arm[LAST_ARMED_POSE] = preset
        if preset == 'DUAL_WIELD' and get_offhand_weapon(arm) is None:
            self.report({'INFO'}, 'Use Add Off-Hand Weapon to fit a second weapon to this pose')
        return {'FINISHED'}


class NWO_MT_FirstPersonPose(bpy.types.Menu):
    bl_label = 'First-Person Pose'

    def draw(self, context):
        from .first_person_offhand import get_offhand_weapon

        layout = self.layout
        layout.operator_enum('nwo.apply_first_person_pose', 'preset')
        layout.separator()
        layout.operator_context = 'INVOKE_DEFAULT'
        if get_offhand_weapon(context.object) is None:
            layout.operator('nwo.set_first_person_offhand', text='Add Off-Hand Weapon', icon='ADD')
        else:
            layout.operator('nwo.set_first_person_offhand', text='Change Off-Hand Weapon', icon='FILE_REFRESH')
            layout.operator('nwo.remove_first_person_offhand', icon='X')

