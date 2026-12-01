"""Generated controls used by the animator tools. All evaluation uses native drivers."""
from math import radians

import bpy
from mathutils import Matrix, Vector

from . import (
    settings_control_name, ensure_settings_float_prop, ik_blend_property_name,
    foot_roll_control_bone_name, foot_roll_heel_bone_name, foot_roll_pivot_bone_name,
    foot_roll_target_bone_name, find_foot_roll_toe_pose_bone, finger_ik_chain_pose_bones,
    is_finger_ik_chain_source_name, finger_ik_chain_bend_axis, finger_ik_hinge_axis,
    finger_ik_hinge_limits, foundry_armature_constraint_name, ik_constraint_name,
)

RIG_VERSION = 8
SPACE_NAMES = ('Existing Follow', 'World', 'Body', 'Weapon', 'Object')
SPACE_CONSTRAINT = 'Foundry Hand Space'
SHAPE_FIELDS = ('custom_shape', 'custom_shape_scale_xyz', 'custom_shape_translation',
                'custom_shape_rotation_euler', 'custom_shape_wire_width', 'use_custom_shape_bone_size')


def side_suffix(name):
    return '_l' if name.endswith('.L') else '_r' if name.endswith('.R') else ''


def space_property(name):
    return 'Hand space' + side_suffix(name)


def twist_property(name):
    return ik_blend_property_name(name).replace('IK ', 'Pole twist ', 1)


def prop_path(bone, name):
    return bone.path_from_id(f'["{bpy.utils.escape_identifier(name)}"]')


def native_driver(owner, path, expression, inputs, index=None):
    try:
        owner.driver_remove(path) if index is None else owner.driver_remove(path, index)
    except (TypeError, ValueError, RuntimeError):
        pass
    curve = owner.driver_add(path) if index is None else owner.driver_add(path, index)
    drv = curve.driver
    drv.type = 'SCRIPTED'
    for name, target, data_path in inputs:
        var = drv.variables.new()
        var.name, var.type = name, 'SINGLE_PROP'
        var.targets[0].id, var.targets[0].data_path = target, data_path
    drv.expression = expression
    return curve


def angle_property(bone, name, description, limit=180):
    ensure_settings_float_prop(bone, name, description, min_value=-radians(limit),
        max_value=radians(limit), soft_min=-radians(limit), soft_max=radians(limit))
    bone.id_properties_ui(name).update(subtype='ANGLE', default=0.)


def mechanism(bone):
    bone.use_deform = False
    bone['foundry_mechanism'] = True


def finger_chains(arm):
    fingers = [pb for pb in arm.pose.bones
               if pb.name.startswith('FK_') and is_finger_ik_chain_source_name(pb.name)]
    endpoints = set(fingers).difference(pb.parent for pb in fingers)
    # Shorter chains may end before the tip joint.
    return [[bone for bone in finger_ik_chain_pose_bones(pb) if bone.name.startswith('FK_')]
            for pb in fingers if pb in endpoints]


def finger_label(chain):
    name = chain[0].name.lower()
    for token in ('thumb', 'index', 'middle', 'ring', 'pinky', 'finger'):
        if token in name:
            return token
    return 'finger'


def hand_properties(arm, side):
    suffix = '_l' if side == 'L' else '_r'
    settings = arm.pose.bones.get(settings_control_name)
    return [key for key in settings.keys() if key.startswith(('Grip ', 'Spread ', 'Thumb opposition'))
            and key.endswith(suffix)] if settings else []


def _grip_bend_axis(chain, deform_bones, fk_to_deform):
    if len(chain) != 2:
        return finger_ik_chain_bend_axis(chain)

    # A generated FK tip can be collinear with the preceding bone. The
    # deform bones' rest orientations preserve the original bend.
    root, tip = (deform_bones.get(fk_to_deform.get(pb.name, '')) for pb in chain)
    if root is None or tip is None:
        return None
    direction = (tip.head_local - root.head_local).normalized()
    local_direction = root.matrix_local.to_3x3().transposed() @ direction
    tip_direction = tip.matrix_local.to_3x3() @ local_direction
    bend = direction.cross(tip_direction)
    return bend.normalized() if bend.length >= 1e-4 else None


def configure_animator_controls(arm, fk_to_deform, inverted=False):
    settings = arm.pose.bones.get(settings_control_name)
    if settings is None:
        return
    hands = [pb.name for pb in arm.pose.bones if pb.name in {'IK_hand.L', 'IK_hand.R', 'IK_wriste.L', 'IK_wriste.R'}]
    chains = [[b.name for b in chain] for chain in finger_chains(arm)]
    # Helper bones never receive imported keys or appear in the picker.
    bpy.ops.object.mode_set(mode='EDIT')
    for hand in hands:
        for space in SPACE_NAMES[1:]:
            name = f'CTRL_MCH_{space.lower()}_{hand[3:]}'
            bone = arm.data.edit_bones.get(name) or arm.data.edit_bones.new(name)
            bone.matrix = Matrix.Identity(4)
            bone.length = max(arm.data.edit_bones[hand].length * .1, .001)
            mechanism(bone)
    for chain in chains:
        # Grip rotations are copied in local space. Give the helpers the hand's
        # motion without parenting them to the fingers they drive.
        parent = arm.data.edit_bones[chain[0]].parent
        for name in chain:
            helper = arm.data.edit_bones.get('CTRL_MCH_grip_'+name[3:]) or arm.data.edit_bones.new('CTRL_MCH_grip_'+name[3:])
            helper.matrix = arm.data.edit_bones[name].matrix.copy()
            helper.length = arm.data.edit_bones[name].length
            helper.parent = parent
            helper.use_connect = False
            mechanism(helper)
    bpy.ops.object.mode_set(mode='OBJECT')
    for pb in arm.pose.bones:
        if pb.bone.get('foundry_mechanism'):
            pb.bone.hide = pb.bone.hide_select = True
            pb.rotation_mode = 'XYZ'
    for hand in hands:
        configure_hand_spaces(arm, hand, inverted)
    for names in chains:
        chain = [arm.pose.bones[name] for name in names]
        label = finger_label(chain)
        suffix = side_suffix(names[0])
        curl, spread, oppose = f'Grip {label}{suffix}', f'Spread {label}{suffix}', 'Thumb opposition'+suffix
        angle_property(settings, curl, f'Additive curl for the {label} finger', 120)
        angle_property(settings, spread, f'Spread the {label} finger', 45)
        if label == 'thumb':
            angle_property(settings, oppose, 'Rotate the thumb across the palm', 90)
        bend = _grip_bend_axis(chain, arm.data.bones, fk_to_deform)
        for index, pb in enumerate(chain):
            helper = arm.pose.bones['CTRL_MCH_grip_'+pb.name[3:]]
            axis = finger_ik_hinge_axis(pb, bend)
            limits = finger_ik_hinge_limits(pb, bend, axis)
            sign = 1 if limits[1] >= abs(limits[0]) else -1
            for channel in range(3):
                native_driver(helper, 'rotation_euler', '0', [], channel)
            native_driver(helper, 'rotation_euler', f'curl*{sign}', [('curl',arm,prop_path(settings,curl))], 0 if axis == 'x' else 2)
            if index == 0:
                native_driver(helper, 'rotation_euler', 'spread', [('spread',arm,prop_path(settings,spread))], 2 if axis == 'x' else 0)
                if label == 'thumb':
                    native_driver(helper, 'rotation_euler', 'opposition', [('opposition',arm,prop_path(settings,oppose))], 1)
            con = pb.constraints.get('Foundry Grip') or pb.constraints.new('COPY_ROTATION')
            con.name = 'Foundry Grip'
            con.target, con.subtarget = arm, helper.name
            con.target_space = con.owner_space = 'LOCAL'
            con.mix_mode = 'ADD'
            con.mute = inverted
    for pb in arm.pose.bones:
        bend = pb.constraints.get('Foundry Toe Bend')
        if bend is not None:
            bend.mute = inverted
        con = pb.constraints.get(ik_constraint_name)
        if con is None or not con.pole_subtarget:
            continue
        name = twist_property(pb.name)
        angle_property(settings, name, 'Twist the knee or elbow around the limb')
        # The builder has just recreated the constraint with its calibrated angle.
        base = con.pole_angle
        native_driver(con, 'pole_angle', f'{base:.12g}+twist', [('twist',arm,prop_path(settings,name))])
    arm['foundry_control_rig_version'] = RIG_VERSION
    arm.update_tag()


def configure_hand_spaces(arm, hand_name, inverted=False):
    settings, hand = arm.pose.bones[settings_control_name], arm.pose.bones[hand_name]
    prop = space_property(hand_name)
    if prop not in settings:
        settings[prop] = 0
    settings.id_properties_ui(prop).update(min=0,max=4,default=0,
        description='Attachment space: Existing Follow, World, Body, Weapon, Object. Use Switch Space to preserve the pose')
    inputs = [('space',arm,prop_path(settings,prop))]
    legacy = hand.constraints.get(foundry_armature_constraint_name)
    if legacy is not None:
        native_driver(legacy, 'influence', '1 if space==0 else 0', inputs)
    con = hand.constraints.get(SPACE_CONSTRAINT) or hand.constraints.new('ARMATURE')
    con.name = SPACE_CONSTRAINT
    con.mute = inverted
    while con.targets:
        con.targets.remove(con.targets[-1])
    con.use_deform_preserve_volume = True
    root = next((pb for pb in arm.pose.bones if pb.parent is None and pb.bone.use_deform), None)
    for index, space in enumerate(SPACE_NAMES[1:], 1):
        helper = arm.pose.bones[f'CTRL_MCH_{space.lower()}_{hand_name[3:]}']
        follow = helper.constraints.get('Foundry Space Target') or helper.constraints.new('COPY_TRANSFORMS')
        follow.name = 'Foundry Space Target'
        follow.target_space = follow.owner_space = 'WORLD'
        if space == 'World':
            anchor = follow.target
            if anchor is None:
                anchor = bpy.data.objects.new(arm.name+' world space', None)
                bpy.context.scene.collection.objects.link(anchor)
                anchor['foundry_space_anchor'] = True
                anchor.hide_render = True
                anchor.hide_set(True)
                anchor.nwo.export_this = False
                follow.target = anchor
        elif space in {'Body','Weapon'}:
            follow.target = arm
            follow.subtarget = ('CTRL_gun' if space == 'Weapon' and arm.pose.bones.get('CTRL_gun') else root.name if root else '')
        target = con.targets.new()
        target.target, target.subtarget = arm, helper.name
        native_driver(target, 'weight', f'1 if space=={index} else 0', inputs)


def configure_foot_extras(arm, fk_name):
    """Use a 3D support hull so banking and swivelling retain sole contact."""
    control = arm.pose.bones[foot_roll_control_bone_name(fk_name)]
    heel = arm.pose.bones[foot_roll_heel_bone_name(fk_name)]
    toe = arm.pose.bones[foot_roll_pivot_bone_name(fk_name)]
    settings = arm.pose.bones[settings_control_name]
    for name in ('Bank', 'Heel Swivel', 'Toe Swivel'):
        angle_property(control, name, name+' while Foot IK is enabled', 60 if name == 'Bank' else 90)
    inputs = [('roll',arm,control.path_from_id('rotation_euler')+'[2]'),
              ('bank',arm,prop_path(control,'Bank')), ('heel',arm,prop_path(control,'Heel Swivel')),
              ('toe',arm,prop_path(control,'Toe Swivel'))]
    native_driver(heel,'rotation_euler','bank',inputs,1)
    native_driver(heel,'rotation_euler','heel',inputs,0)
    native_driver(toe,'rotation_euler','toe',inputs,0)
    for key in list(heel.keys()):
        if key.startswith(('sole_height_', 'sole_coeff_')):
            heel.driver_remove(f'["{key}"]')
            del heel[key]
    def coefficient(name, expression, extra=()):
        name = 'sole_coeff_'+name
        heel[name] = 0.
        native_driver(heel,f'["{name}"]',expression,[*inputs,*extra])
        return (name.removeprefix('sole_coeff_'),arm,prop_path(heel,name))
    h0 = coefficient('h0','cos(min(roll,0))*cos(bank)')
    h1 = coefficient('h1','cos(min(roll,0))*sin(bank)*sin(heel)-sin(min(roll,0))*cos(heel)')
    h2 = coefficient('h2','cos(min(roll,0))*sin(bank)*cos(heel)+sin(min(roll,0))*sin(heel)')
    coeffs = [coefficient('c0','h0*cos(max(roll,0))+h1*sin(max(roll,0))',(h0,h1)),
              coefficient('c1','(-h0*sin(max(roll,0))+h1*cos(max(roll,0)))*cos(toe)+h2*sin(toe)',(h0,h1,h2)),
              coefficient('c2','(h0*sin(max(roll,0))-h1*cos(max(roll,0)))*sin(toe)+h2*cos(toe)',(h0,h1,h2))]
    floor, hy, ty = (heel.bone[key] for key in ('foundry_sole_floor','foundry_sole_heel','foundry_sole_toe'))
    points = list(heel.bone.get('foundry_sole_points', []))
    if not points:
        profile = list(heel.bone['foundry_sole_profile'])
        width = control.bone['foundry_foot_width']*.5
        points = [v for y,z in zip(profile[::2],profile[1::2]) for x in (-width,width) for v in (x,y,z)]
    paths = []
    def height(expression, variables):
        key = f'sole_height_{len(paths)}'
        heel[key] = 0.
        native_driver(heel,f'["{key}"]',expression,variables)
        item = (f'v{len(paths)}',arm,prop_path(heel,key))
        paths.append(item)
        return item
    level = [height(f'({z-floor:.9g})*c0+({y-hy:.9g})*c1-({x:.9g})*c2', coeffs)
             for x,y,z in zip(points[::3],points[1::3],points[2::3])]
    while len(level) > 20:
        level = [height('min('+','.join(v[0] for v in chunk)+')' if len(chunk)>1 else chunk[0][0],chunk)
                 for chunk in (level[i:i+20] for i in range(0,len(level),20))]
    minimum = 'min('+','.join(v[0] for v in level)+')' if len(level)>1 else level[0][0]
    native_driver(heel,'location',f'-({minimum})-({ty-hy:.9g})*(h1-c1)',[*level,h1,coeffs[1]],0)
    # Toe bend is additive to the original deform toe's local pose. It does not
    # replace the animator's FK channels or act when Foot IK is off.
    fk = arm.pose.bones[fk_name]
    source = next((pb for pb in arm.pose.bones if pb.bone.use_deform and any(
        c.type=='COPY_TRANSFORMS' and c.target==arm and c.subtarget==fk_name for c in pb.constraints)), None)
    source_toe = find_foot_roll_toe_pose_bone(source)
    toe_fk = next((arm.pose.bones.get(c.subtarget) for c in source_toe.constraints
                   if c.type=='COPY_TRANSFORMS' and c.target==arm),None) if source_toe else None
    toe_fk = toe_fk or source_toe
    if toe_fk is not None:
        angle_property(control, 'Toe Bend', 'Bend the toe while Foot IK is enabled', 90)
        con = toe_fk.constraints.get('Foundry Toe Bend') or toe_fk.constraints.new('TRANSFORM')
        con.name, con.target, con.subtarget = 'Foundry Toe Bend', arm, control.name
        con.target_space = con.owner_space = 'LOCAL'
        con.map_from = con.map_to = 'ROTATION'
        con.from_min_z_rot, con.from_max_z_rot = 0., 1.
        con.map_to_x_from = con.map_to_y_from = con.map_to_z_from = 'Z'
        con.mix_mode_rot = 'ADD'
        con.use_motion_extrapolate = False
        # Constant output on all source values, driven by the dedicated property.
        axis = max(range(3),key=lambda i: abs(toe_fk.bone.matrix_local.to_3x3().col[i].dot(control.bone.matrix_local.to_3x3().col[2])))
        sign = 1 if toe_fk.bone.matrix_local.to_3x3().col[axis].dot(control.bone.matrix_local.to_3x3().col[2])>0 else -1
        for bound in ('min','max'):
            native_driver(con,f'to_{bound}_{"xyz"[axis]}_rot',f'bend*{sign}', [('bend',arm,prop_path(control,'Toe Bend'))])
        native_driver(con,'influence','blend',[('blend',arm,prop_path(settings,ik_blend_property_name(fk_name)))])


def shape_snapshot(arm):
    result = {}
    for pb in arm.pose.bones:
        if not pb.name.startswith(('FK_','IK_','PT_','CTRL_')) or pb.bone.get('foundry_mechanism'):
            continue
        values = {name: (getattr(pb,name).copy() if hasattr(getattr(pb,name),'copy') and not isinstance(getattr(pb,name),bpy.types.ID) else getattr(pb,name)) for name in SHAPE_FIELDS}
        values['palette'] = pb.color.palette
        values['colors'] = {name:getattr(pb.color.custom,name).copy() for name in ('normal','select','active')}
        values['matrix'] = pb.bone.matrix_local.copy()
        values['length'] = pb.bone.length
        values['basis'] = pb.matrix_basis.copy()
        result[pb.name] = values
    return result


def restore_custom_controls(arm, saved):
    # Rest transforms are restored only when they differ from the last generated
    # baseline. Earlier rigs without a baseline retain their existing controls.
    rest = []
    for name, values in saved.items():
        pb = arm.pose.bones.get(name)
        if pb is None:
            continue
        baseline = pb.bone.get('foundry_generated_rest')
        matrix = values['matrix']
        if not pb.bone.get('foundry_foot_roll') and (baseline is None or max(abs(matrix[r][c]-baseline[r*4+c]) for r in range(4) for c in range(4))>1e-6):
            rest.append((name,matrix,values['length']))
        for field in SHAPE_FIELDS:
            setattr(pb,field,values[field])
        pb.color.palette = values['palette']
        for field,value in values['colors'].items(): setattr(pb.color.custom,field,value)
        pb.matrix_basis = values['basis']
    if rest:
        bpy.ops.object.mode_set(mode='EDIT')
        for name,matrix,length in rest:
            arm.data.edit_bones[name].matrix = matrix
            arm.data.edit_bones[name].length = length
        bpy.ops.object.mode_set(mode='OBJECT')


def record_generated_rest(arm):
    for bone in arm.data.bones:
        if bone.name.startswith(('FK_','IK_','PT_','CTRL_')) and 'foundry_generated_rest' not in bone:
            bone['foundry_generated_rest'] = [v for row in bone.matrix_local for v in row]
