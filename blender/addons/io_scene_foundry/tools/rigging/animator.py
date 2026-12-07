"""Animator-facing operations for generated Foundry control rigs."""
import json
from math import radians

import bpy
from mathutils import Matrix, Vector

from ... import utils
from . import create_rig as rig
from . import (settings_control_name, foot_roll_control_bone_name, foot_roll_target_bone_name,
               foot_roll_heel_bone_name, foot_roll_pivot_bone_name, is_control_bone_name,
               ik_blend_property_name, is_foot_ik_source_name, is_hand_ik_source_name,
               head_track_prop_name, eye_track_prop_name, gun_control_prop_name,
               head_control_name, look_control_name, gun_control_name, ik_constraint_name)
from .face_animation import NWO_OT_ApplyFacePose
from .first_person_offhand import NWO_OT_RemoveFirstPersonOffhand, NWO_OT_SetFirstPersonOffhand
from .first_person_poses import NWO_MT_FirstPersonPose, NWO_OT_ApplyFirstPersonPose, first_person_pose_available
from .enhancements import (SPACE_NAMES, space_property, side_suffix,
                           hand_properties, finger_chains, finger_label, shape_snapshot, restore_custom_controls)


def available(context):
    arm = context.object
    return bool(arm and arm.type=='ARMATURE' and arm.pose.bones.get(settings_control_name)
                and not arm.nwo.invert_control_rig
                and not (arm.animation_data and arm.animation_data.use_tweak_mode))


_limb_items = []
def limb_items(self, context):
    global _limb_items
    arm = context.object if context else None
    _limb_items = [(prop,prop.removeprefix('IK '),'') for prop,*_ in rig.ik_target_bake_contexts(arm)] if arm and arm.type=='ARMATURE' else []
    return _limb_items


_foot_items = []
def foot_items(self, context):
    global _foot_items
    arm = context.object if context else None
    _foot_items = [(prop, prop.removeprefix('IK '), '')
                   for prop, fk, *_ in rig.ik_target_bake_contexts(arm)
                   if arm.pose.bones.get(foot_roll_control_bone_name(fk.name))] if arm and arm.type == 'ARMATURE' else []
    return _foot_items


def active_foot(context):
    choices = foot_items(None, context)
    active = active_limb(context)
    return active if any(prop == active for prop, *_ in choices) else choices[0][0] if choices else ''


def limb_context(arm, prop):
    return next((row for row in rig.ik_target_bake_contexts(arm) if row[0]==prop),None)


def active_limb(context):
    rows = rig.ik_target_bake_contexts(context.object)
    active = context.active_pose_bone
    if active:
        ancestry = {active.name,*(pb.name for pb in active.parent_recursive)}
        for row in rows:
            if ancestry.intersection({row[1].name,row[2].name,row[3].name}) or active in row[4]:
                return row[0]
    return rows[0][0] if rows else ''


def key_transform(pb, frame):
    rig.keyframe_pose_bone_transform(pb,frame)
    for key in ('Bank','Heel Swivel','Toe Swivel','Toe Bend'):
        if key in pb:
            pb.keyframe_insert(data_path=f'["{key}"]',frame=frame)


def key_switch_boundary(context, arm, prop, bones, frame):
    """Keep the preceding mode when a switch creates a new settings curve."""
    settings = arm.pose.bones[settings_control_name]
    matrix = {pb.name:pb.matrix_basis.copy() for pb in bones if pb}
    value = settings[prop]
    context.scene.frame_set(frame-1)
    for pb in bones:
        if pb: key_transform(pb,frame-1)
    rig.keyframe_settings_prop(settings,prop,frame-1)
    context.scene.frame_set(frame)
    for pb in bones:
        if pb: pb.matrix_basis = matrix[pb.name]
    settings[prop] = value
    arm.update_tag()
    context.view_layer.update()


class NWO_OT_ControlLimb(bpy.types.Operator):
    bl_idname = 'nwo.control_limb'
    bl_label = 'Limb Animation Tools'
    bl_description = 'Match controls, switch and key, or convert an animation range between FK and IK'
    bl_options = {'REGISTER','UNDO'}
    limb: bpy.props.EnumProperty(name='Limb',items=limb_items)
    operation: bpy.props.EnumProperty(name='Operation',items=[('MATCH','Match','Align inactive controls without changing the IK blend'),
        ('SWITCH','Switch & Key','Preserve the pose and key the switch'),('BAKE','Bake Range','Preserve motion over a frame range')],default='SWITCH')
    direction: bpy.props.EnumProperty(name='Direction',items=[('FK_TO_IK','FK to IK',''),('IK_TO_FK','IK to FK','')])
    frame_start: bpy.props.IntProperty(name='Start')
    frame_end: bpy.props.IntProperty(name='End')
    boundaries: bpy.props.BoolProperty(name='Preserve Outside Range',default=True)
    @classmethod
    def poll(cls,context): return available(context)
    def invoke(self,context,event):
        self.limb = active_limb(context)
        if not self.limb:
            self.report({'WARNING'},'No supported limb controls')
            return {'CANCELLED'}
        self.direction = 'FK_TO_IK' if context.object.pose.bones[settings_control_name][self.limb]<.5 else 'IK_TO_FK'
        self.frame_start,self.frame_end=context.scene.frame_start,context.scene.frame_end
        return context.window_manager.invoke_props_dialog(self,width=380)
    def draw(self,context):
        col=self.layout.column()
        for name in ('limb','operation','direction'): col.prop(self,name)
        if self.operation=='BAKE':
            row=col.row(); row.prop(self,'frame_start'); row.prop(self,'frame_end')
            col.prop(self,'boundaries')
    def execute(self,context):
        row=limb_context(context.object,self.limb)
        if row is None: return {'CANCELLED'}
        if self.operation=='SWITCH':
            key_switch_boundary(context,context.object,self.limb,[*row[4],row[2],row[3]],context.scene.frame_current)
        return bpy.ops.nwo.bake_ik_control(prop_name=self.limb,direction=self.direction,
            do_bake=self.operation=='BAKE',match_only=self.operation=='MATCH',key_current=self.operation=='SWITCH',
            frame_start=self.frame_start,frame_end=self.frame_end,
            key_before_start=self.boundaries,key_after_end=self.boundaries)


def switch_hand_space(context, arm, side, space, target=None, target_bone='', key=True):
    hand=next((arm.pose.bones.get(name) for name in ('IK_hand.'+side,'IK_wriste.'+side) if arm.pose.bones.get(name)),None)
    if hand is None: raise ValueError('This rig has no hand IK on that side')
    if space=='Weapon' and not arm.pose.bones.get('CTRL_gun'):
        raise ValueError('This rig has no weapon control')
    if space=='Object' and (target is None or target==arm):
        raise ValueError('Choose another object; use Body or Weapon for this rig')
    if target_bone and (target is None or target.type!='ARMATURE' or target.pose.bones.get(target_bone) is None):
        raise ValueError('The chosen target bone does not exist')
    prop=space_property(hand.name)
    settings=arm.pose.bones[settings_control_name]
    frame=context.scene.frame_current
    if prop not in settings: raise ValueError('Update the control rig first')
    matrix=hand.matrix.copy()
    if key: key_switch_boundary(context,arm,prop,[hand],frame)
    if space=='Object':
        helper=arm.pose.bones[f'CTRL_MCH_object_{hand.name[3:]}']
        con=helper.constraints['Foundry Space Target']
        con.target,con.subtarget=target,target_bone
    settings[prop]=SPACE_NAMES.index(space)
    arm.update_tag()
    context.view_layer.update()
    rig.set_pose_bone_visual_matrix(context,arm,hand,matrix)
    if key:
        key_transform(hand,frame)
        rig.keyframe_settings_prop(settings,prop,frame)
        rig.set_settings_prop_key_interpolation(arm,prop,[frame-1,frame])


class NWO_OT_HandSpace(bpy.types.Operator):
    bl_idname='nwo.hand_space'
    bl_label='Switch Hand IK Attachment'
    bl_description='Change the hand IK attachment while preserving its pose; enable Hand IK to drive the hand'
    bl_options={'REGISTER','UNDO'}
    side: bpy.props.EnumProperty(name='Hand',items=[('L','Left',''),('R','Right','')])
    space: bpy.props.EnumProperty(name='Follow',items=[(s,s,'') for s in SPACE_NAMES],default='World')
    target_object: bpy.props.StringProperty(name='Object')
    target_bone: bpy.props.StringProperty(name='Bone')
    insert_keys: bpy.props.BoolProperty(name='Key Switch',default=True)
    @classmethod
    def poll(cls,context): return available(context)
    def invoke(self,context,event): return context.window_manager.invoke_props_dialog(self,width=360)
    def draw(self,context):
        self.layout.prop(self,'side'); self.layout.prop(self,'space')
        if self.space=='Object':
            self.layout.prop_search(self,'target_object',bpy.data,'objects')
            target=bpy.data.objects.get(self.target_object)
            if target and target.type=='ARMATURE': self.layout.prop_search(self,'target_bone',target.data,'bones')
        self.layout.prop(self,'insert_keys')
    def execute(self,context):
        try: switch_hand_space(context,context.object,self.side,self.space,bpy.data.objects.get(self.target_object),self.target_bone,self.insert_keys)
        except ValueError as error:
            self.report({'WARNING'},str(error)); return {'CANCELLED'}
        return {'FINISHED'}


def plant_foot(context, arm, prop, start, end, blend, contact='ANKLE', lock_rotation=True):
    row=limb_context(arm,prop)
    if row is None or arm.pose.bones.get(foot_roll_target_bone_name(row[1].name)) is None:
        raise ValueError('Choose a foot with roll controls')
    if end<start: raise ValueError('End must be on or after Start')
    _,fk,ik,pole,chain=row
    settings=arm.pose.bones[settings_control_name]
    roll=arm.pose.bones[foot_roll_control_bone_name(fk.name)]
    target=arm.pose.bones[foot_roll_target_bone_name(fk.name)]
    point=Vector((0,0,0))
    if contact!='ANKLE':
        pivot=arm.data.bones[foot_roll_heel_bone_name(fk.name) if contact=='HEEL' else foot_roll_pivot_bone_name(fk.name)]
        point=fk.bone.matrix_local.inverted_safe() @ pivot.head_local
    original_frame=context.scene.frame_current
    frames=range(start-blend,end+blend+1)
    samples={}
    # Sample every frame before inserting any keys; newly inserted curves must
    # never change the source motion used by later frames in the same bake.
    for frame in range(start-blend-1,end+blend+2):
        context.scene.frame_set(frame); context.view_layer.update()
        samples[frame]={'world':arm.matrix_world @ fk.matrix,'arm':arm.matrix_world.copy(),
            'offset':ik.matrix.inverted_safe() @ target.matrix,'ik':ik.matrix_basis.copy(),
            'pole':pole.matrix_basis.copy() if pole else None,'blend':settings[prop],
            'pole_world':arm.matrix_world @ rig.pose_pole_position_for_ik_context(arm,fk,pole,chain) if pole else None}
    anchor=samples[start]['world'].copy()
    anchor_point=anchor @ point
    try:
        for frame in (start-blend-1,end+blend+1):
            context.scene.frame_set(frame)
            ik.matrix_basis=samples[frame]['ik']
            if pole: pole.matrix_basis=samples[frame]['pole']
            settings[prop]=samples[frame]['blend']
            key_transform(ik,frame)
            if pole: key_transform(pole,frame)
            rig.keyframe_settings_prop(settings,prop,frame)
        for frame in frames:
            context.scene.frame_set(frame)
            sample=samples[frame]
            weight=min(1.,(frame-(start-blend))/blend if blend else 1.,((end+blend)-frame)/blend if blend else 1.)
            weight=weight*weight*(3-2*weight)
            source=sample['world']
            planted=anchor.copy() if lock_rotation else source.copy()
            planted.translation += anchor_point-planted @ point
            desired=source.lerp(planted,weight)
            settings[prop]=1.
            arm.update_tag(); context.view_layer.update()
            rig.set_pose_bone_visual_matrix(context,arm,ik,sample['arm'].inverted_safe() @ desired @ sample['offset'].inverted_safe())
            if pole:
                rig.set_pose_bone_visual_matrix_translation(context,arm,pole,sample['arm'].inverted_safe() @ sample['pole_world'])
            key_transform(ik,frame)
            if pole: key_transform(pole,frame)
            rig.keyframe_settings_prop(settings,prop,frame)
        rig.set_settings_prop_key_interpolation(arm,prop,list(frames)+[start-blend-1,end+blend+1])
    finally:
        context.scene.frame_set(original_frame)
        context.view_layer.update()


class NWO_OT_PlantFoot(bpy.types.Operator):
    bl_idname='nwo.plant_foot'
    bl_label='Plant Foot over Range'
    bl_description='Bake a stationary foot contact, with optional entry and release frames'
    bl_options={'REGISTER','UNDO'}
    limb: bpy.props.EnumProperty(name='Foot',items=foot_items)
    frame_start: bpy.props.IntProperty(name='Contact Start')
    frame_end: bpy.props.IntProperty(name='Contact End')
    blend_frames: bpy.props.IntProperty(name='Entry / Release Frames',default=3,min=0,max=120)
    contact: bpy.props.EnumProperty(name='Contact Point',items=[('ANKLE','Whole Foot',''),('HEEL','Heel',''),('TOE','Toe','')])
    lock_rotation: bpy.props.BoolProperty(name='Keep Foot Orientation',default=True)
    @classmethod
    def poll(cls,context): return available(context)
    def invoke(self,context,event):
        self.limb=active_foot(context)
        if not self.limb:
            self.report({'WARNING'},'This rig has no foot roll controls'); return {'CANCELLED'}
        self.frame_start=context.scene.frame_current
        self.frame_end=max(self.frame_start,context.scene.frame_end)
        return context.window_manager.invoke_props_dialog(self,width=380)
    def draw(self,context):
        for name in ('limb','frame_start','frame_end','blend_frames','contact','lock_rotation'): self.layout.prop(self,name)
    def execute(self,context):
        try: plant_foot(context,context.object,self.limb,self.frame_start,self.frame_end,self.blend_frames,self.contact,self.lock_rotation)
        except ValueError as error:
            self.report({'WARNING'},str(error)); return {'CANCELLED'}
        return {'FINISHED'}


def animator_bones(arm):
    return [pb for pb in arm.pose.bones if is_control_bone_name(pb.name)
            and pb.bone.get('foundry_foot_roll')!='mechanism' and not pb.bone.get('foundry_mechanism')
            and pb.name!=settings_control_name]


def associated_settings(arm, names):
    """Settings belonging to the selected limbs, rather than every setting on a side."""
    settings=arm.pose.bones[settings_control_name]
    result=set()
    for prop,fk,ik,pole,chain in rig.ik_target_bake_contexts(arm):
        members={pb.name for pb in chain}|{ik.name,foot_roll_control_bone_name(fk.name)}
        if pole: members.add(pole.name)
        members.update(pb.name for pb in fk.children_recursive if pb.name.startswith('FK_'))
        if not members.intersection(names): continue
        result.update(key for key in settings.keys() if key==prop or key.startswith(prop+' '))
        result.add(prop.replace('IK ','Pole twist ',1))
        if any(token in fk.name for token in ('hand','wriste')):
            result.add(space_property(fk.name))
            result.update(hand_properties(arm,fk.name[-1]))
    return result


def pose_mirror_reflection(arm):
    """Find the rest symmetry plane from paired limb roots in armature space."""
    for stem in ('upperarm', 'thigh', 'upper_leg', 'clavicle', 'hand', 'foot'):
        left, right = (arm.data.bones.get('FK_'+stem+'.'+side) for side in ('L', 'R'))
        if left is None or right is None:
            continue
        normal = left.head_local - right.head_local
        if normal.length < 1e-6:
            continue
        normal.normalize()
        center = (left.head_local + right.head_local) * .5
        reflection = Matrix.Identity(4)
        for row in range(3):
            for col in range(3):
                reflection[row][col] -= 2 * normal[row] * normal[col]
        reflection.translation = 2 * normal * normal.dot(center)
        return reflection
    return Matrix.Diagonal((-1.,1.,1.,1.))


def mirror_pose(context, arm, direction='SWAP', selected=False, key=False):
    reflection=pose_mirror_reflection(arm)
    bones=[pb for pb in animator_bones(arm) if not selected or pb.select]
    targets={}
    bases={}
    roll_values={}
    for pb in bones:
        side=pb.name[-2:]
        if direction=='L_TO_R' and side!='.L' or direction=='R_TO_L' and side!='.R': continue
        name=pb.name[:-2]+('.R' if side=='.L' else '.L') if side in {'.L','.R'} else pb.name
        other=arm.pose.bones.get(name)
        if other is None: continue
        if pb.bone.get('foundry_foot_roll')=='control':
            roll_values[name]=(pb.rotation_euler.z,{k:pb[k]*(-1 if k in {'Bank','Heel Swivel','Toe Swivel'} else 1)
                for k in ('Bank','Heel Swivel','Toe Swivel','Toe Bend') if k in pb})
        elif pb.name.startswith('FK_'):
            # Mirror authored joint channels, not their solved IK/grip result.
            # Transferring world deltas between asymmetric rest skeletons moves
            # child joints away from their parents and stretches the skin.
            axes = (other.bone.matrix_local.to_3x3().inverted_safe()
                    @ reflection.to_3x3() @ pb.bone.matrix_local.to_3x3()).to_4x4()
            bases[name] = axes @ pb.matrix_basis @ axes.inverted_safe()
        else:
            targets[name]=reflection @ (pb.matrix @ pb.bone.matrix_local.inverted_safe()) @ reflection @ other.bone.matrix_local
    settings=arm.pose.bones[settings_control_name]
    allowed=associated_settings(arm,{pb.name for pb in bones}) if selected else set(settings.keys())
    original={k:settings[k] for k in allowed if k in settings}
    affected_sides={side_suffix(name) for name in targets.keys()|bases.keys()|roll_values.keys()}
    for name,value in original.items():
        suffix=name[-2:]
        if suffix not in {'_l','_r'}: continue
        opposite='_r' if suffix=='_l' else '_l'
        if opposite not in affected_sides: continue
        if direction=='L_TO_R' and suffix!='_l' or direction=='R_TO_L' and suffix!='_r': continue
        dest=name[:-2]+opposite
        if dest in settings:
            settings[dest]=(-value if name.startswith(('Pole twist ','Spread ','Thumb opposition')) else value)
            if key: rig.keyframe_settings_prop(settings,dest,context.scene.frame_current)
    arm.update_tag(); context.view_layer.update()
    for name, basis in bases.items():
        arm.pose.bones[name].matrix_basis = basis
    arm.update_tag(); context.view_layer.update()
    for name,(angle,values) in roll_values.items():
        pb=arm.pose.bones[name]; pb.rotation_euler.z=angle
        for k,v in values.items(): pb[k]=v
    arm.update_tag(); context.view_layer.update()
    # Follow constraints are dependencies too: hands follow the weapon, and
    # poles can follow hands despite having no bone parent.
    for name in sorted(targets,key=lambda n:(0 if n.startswith('CTRL_') else 1 if n.startswith('IK_') else 2,
                                            len(arm.pose.bones[n].parent_recursive))):
        rig.set_pose_bone_visual_matrix(context,arm,arm.pose.bones[name],targets[name])
    if key:
        for name in targets.keys()|bases.keys()|roll_values.keys(): key_transform(arm.pose.bones[name],context.scene.frame_current)
    context.view_layer.update()


class NWO_OT_ControlPose(bpy.types.Operator):
    bl_idname='nwo.control_pose'
    bl_label='Control Pose'
    bl_options={'REGISTER','UNDO'}
    operation: bpy.props.EnumProperty(name='Action',items=[('RESET','Reset Selected',''),('SWAP','Mirror Pose',''),
        ('L_TO_R','Copy Left to Right',''),('R_TO_L','Copy Right to Left','')])
    selected_only: bpy.props.BoolProperty(name='Selected Controls Only',default=False)
    insert_keys: bpy.props.BoolProperty(name='Insert Keys',default=False)
    @classmethod
    def poll(cls,context): return available(context)
    def execute(self,context):
        arm=context.object
        key=self.insert_keys or context.scene.tool_settings.use_keyframe_insert_auto
        if self.operation=='RESET':
            bones=[pb for pb in animator_bones(arm) if pb.select]
            names={pb.name for pb in bones}
            settings=arm.pose.bones[settings_control_name]
            sliders={name for name in associated_settings(arm,names) if name.startswith('Pole twist ')}
            for chain in finger_chains(arm):
                side=chain[0].name[-1]
                hand_names={'FK_hand.'+side,'IK_hand.'+side,'FK_wriste.'+side,'IK_wriste.'+side}
                if names.intersection(hand_names|{pb.name for pb in chain}):
                    label=finger_label(chain)
                    sliders.update((f'Grip {label}_{side.lower()}',f'Spread {label}_{side.lower()}'))
                    if label=='thumb': sliders.add('Thumb opposition_'+side.lower())
            for name in sliders:
                if name in settings:
                    settings[name]=0.
                    if key: rig.keyframe_settings_prop(settings,name,context.scene.frame_current)
            for pb in bones:
                pb.matrix_basis=Matrix.Identity(4)
                for name in ('Bank','Heel Swivel','Toe Swivel','Toe Bend'):
                    if name in pb: pb[name]=0.
                if key: key_transform(pb,context.scene.frame_current)
            if not bones:
                self.report({'WARNING'},'Select the controls to reset'); return {'CANCELLED'}
            arm.update_tag(); context.view_layer.update()
        else: mirror_pose(context,arm,self.operation,self.selected_only,key)
        return {'FINISHED'}


class NWO_OT_FootSetup(bpy.types.Operator):
    bl_idname='nwo.foot_contact_setup'
    bl_label='Foot Contact Setup'
    bl_description='Inspect the heel and toe pivots, or adjust the fitted contact positions'
    bl_options={'REGISTER','UNDO'}
    limb: bpy.props.EnumProperty(name='Foot',items=foot_items)
    heel: bpy.props.FloatProperty(name='Heel Position',subtype='DISTANCE')
    toe: bpy.props.FloatProperty(name='Toe Position',subtype='DISTANCE')
    floor: bpy.props.FloatProperty(name='Sole Height',subtype='DISTANCE')
    automatic: bpy.props.BoolProperty(name='Refit from Mesh',default=False)
    show_pivots: bpy.props.BoolProperty(name='Show Contact Pivots',default=False)
    @classmethod
    def poll(cls,context): return available(context)
    def invoke(self,context,event):
        if not self.properties.is_property_set('limb'): self.limb=active_foot(context)
        row=limb_context(context.object,self.limb)
        heel=context.object.pose.bones.get(foot_roll_heel_bone_name(row[1].name)) if row else None
        if heel is None:
            self.report({'WARNING'},'Select a foot roll control'); return {'CANCELLED'}
        self.heel,self.toe,self.floor=(heel.bone[k] for k in ('foundry_sole_heel','foundry_sole_toe','foundry_sole_floor'))
        return context.window_manager.invoke_props_dialog(self,width=360)
    def draw(self,context):
        self.layout.label(text=self.limb)
        self.layout.prop(self,'automatic')
        col=self.layout.column(); col.enabled=not self.automatic
        for name in ('heel','toe','floor'): col.prop(self,name)
        self.layout.prop(self,'show_pivots')
    def execute(self,context):
        arm=context.object; row=limb_context(arm,self.limb)
        if not row: return {'CANCELLED'}
        fk_name=row[1].name
        control=arm.data.bones.get(foot_roll_control_bone_name(fk_name))
        if control is None: return {'CANCELLED'}
        if not self.automatic and self.toe<=self.heel:
            self.report({'WARNING'},'Toe must be forward of the heel'); return {'CANCELLED'}
        if self.automatic:
            if 'foundry_custom_contacts' in control: del control['foundry_custom_contacts']
        else: control['foundry_custom_contacts']=[self.heel,self.toe,self.floor]
        mode=context.mode
        utils.set_object_mode(context)
        builder=rig.HaloRig(context,scale=rig.scene_control_scale())
        builder.rig_ob,builder.rig_data,builder.rig_pose=arm,arm.data,arm.pose
        saved=shape_snapshot(arm)
        builder.build_fk_ik_rig(constraints_only=True)
        restore_custom_controls(arm,saved)
        for name in (foot_roll_heel_bone_name(fk_name),foot_roll_pivot_bone_name(fk_name)):
            arm.data.bones[name].hide=not self.show_pivots
        utils.restore_mode(mode)
        return {'FINISHED'}


_grip_items=[]
def grip_items(self,context):
    global _grip_items
    saved=json.loads(context.object.get('foundry_grip_poses','{}')) if context and context.object else {}
    _grip_items=[('OPEN','Open',''),('FIST','Fist',''),('POINT','Point',''),('WEAPON','Weapon Grip','')]
    _grip_items += [('SAVED:'+name,name,'Saved hand pose') for name in saved]
    return _grip_items


def capture_grip(arm, side):
    suffix='.'+side
    names={pb.name for chain in finger_chains(arm) for pb in chain if pb.name.endswith(suffix)}
    settings=arm.pose.bones[settings_control_name]
    return {'side':side,'bones':{n:[v for row in arm.pose.bones[n].matrix_basis for v in row] for n in names},
            'settings':{name:settings[name] for name in hand_properties(arm,side)}}


def apply_grip(context,arm,side,preset,key=False):
    settings=arm.pose.bones[settings_control_name]
    if not hand_properties(arm,side): raise ValueError('No supported fingers on this hand; update the rig first')
    bones={pb.name for chain in finger_chains(arm) for pb in chain if pb.name.endswith('.'+side)}
    if preset.startswith('SAVED:'):
        saved=json.loads(arm.get('foundry_grip_poses','{}')).get(preset[6:])
        if not saved: raise ValueError('Saved grip no longer exists')
        if 'hands' in saved:
            saved = saved['hands'][side]
        for name,values in saved['bones'].items():
            dest=name[:-2]+'.'+side
            if dest in arm.pose.bones:
                matrix=Matrix([values[i:i+4] for i in range(0,16,4)])
                if saved['side']!=side:
                    reflect=Matrix.Diagonal((-1.,1.,1.,1.))
                    source=arm.data.bones.get(name)
                    target=arm.data.bones[dest]
                    axes=(target.matrix_local.to_3x3().inverted() @ reflect.to_3x3()
                          @ source.matrix_local.to_3x3()).to_4x4() if source else reflect
                    matrix=axes @ matrix @ axes.inverted()
                arm.pose.bones[dest].matrix_basis=matrix
        for name,value in saved['settings'].items():
            dest=name[:-2]+('_l' if side=='L' else '_r')
            if dest in settings:
                settings[dest]=-value if saved['side']!=side and name.startswith(('Spread ','Thumb opposition')) else value
    else:
        for name in bones: arm.pose.bones[name].matrix_basis=Matrix.Identity(4)
        for name in hand_properties(arm,side):
            value=0.
            if name.startswith('Grip '):
                value={'OPEN':0.,'FIST':85.,'POINT':80.,'WEAPON':55.}[preset]
                if preset=='POINT' and 'index' in name: value=0.
                if 'thumb' in name: value*=.45
            elif name.startswith('Thumb opposition') and preset!='OPEN': value=30. if side=='L' else -30.
            settings[name]=radians(value)
    if key:
        for name in bones: key_transform(arm.pose.bones[name],context.scene.frame_current)
        for name in hand_properties(arm,side): rig.keyframe_settings_prop(settings,name,context.scene.frame_current)
    arm.update_tag(); context.view_layer.update()


class NWO_OT_GripPose(bpy.types.Operator):
    bl_idname='nwo.grip_pose'
    bl_label='Hand Poses'
    bl_options={'REGISTER','UNDO'}
    side: bpy.props.EnumProperty(name='Hand', items=[
        ('L', 'Left', ''), ('R', 'Right', ''), ('BOTH', 'Both', 'Apply or save the pose for both hands'),
    ])
    operation: bpy.props.EnumProperty(name='Action',items=[('APPLY','Apply',''),('SAVE','Save Current',''),('DELETE','Delete Saved','')])
    preset: bpy.props.EnumProperty(name='Pose',items=grip_items)
    pose_name: bpy.props.StringProperty(name='Name',default='My Grip')
    insert_keys: bpy.props.BoolProperty(name='Insert Keys',default=True)
    @classmethod
    def poll(cls,context): return available(context)
    def invoke(self,context,event): return context.window_manager.invoke_props_dialog(self,width=360)
    def draw(self,context):
        self.layout.prop(self,'side'); self.layout.prop(self,'operation')
        self.layout.prop(self,'pose_name' if self.operation=='SAVE' else 'preset')
        if self.operation=='APPLY': self.layout.prop(self,'insert_keys')
    def execute(self,context):
        arm=context.object
        saved=json.loads(arm.get('foundry_grip_poses','{}'))
        both = self.side == 'BOTH'
        sides = ('L', 'R') if both else (self.side,)
        if both and self.operation != 'DELETE' and not all(hand_properties(arm, side) for side in sides):
            self.report({'WARNING'}, 'Both hands need supported finger controls')
            return {'CANCELLED'}
        if self.operation=='SAVE':
            name = self.pose_name.strip()
            if not name: return {'CANCELLED'}
            if both:
                saved[name] = {'hands': {side: capture_grip(arm, side) for side in sides}}
            else:
                saved[name] = capture_grip(arm, self.side)
            arm['foundry_grip_poses']=json.dumps(saved)
        elif self.operation=='DELETE':
            if not self.preset.startswith('SAVED:'):
                self.report({'WARNING'},'Choose a saved pose'); return {'CANCELLED'}
            saved.pop(self.preset[6:],None); arm['foundry_grip_poses']=json.dumps(saved)
        else:
            try:
                for side in sides:
                    apply_grip(context, arm, side, self.preset, self.insert_keys)
            except ValueError as error:
                self.report({'WARNING'},str(error)); return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_TogglePoseControls(bpy.types.Operator):
    bl_idname = 'nwo.toggle_pose_controls'
    bl_label = 'Activate Control Rig'
    bl_description = 'Switch each IK blend or tracking control in the chosen scope'
    bl_options = {'REGISTER', 'UNDO'}

    scope: bpy.props.EnumProperty(name='Scope', items=[
        ('ALL', 'All', 'Toggle all IK blends and head and eye tracking'),
        ('IK', 'IK only', 'Toggle all IK blends'),
        ('HAND', 'Hand IK only', 'Toggle hand IK blends'),
        ('FOOT', 'Foot IK only', 'Toggle foot IK blends'),
    ], default='ALL')
    snap: bpy.props.BoolProperty(name='Snap', description='Snap the affected bones to preserve the pose', default=True)
    keyframe: bpy.props.BoolProperty(name='Keyframe', description='Key the new values and any snapped bones at the current frame', default=False)

    @classmethod
    def poll(cls, context):
        return rig.NWO_OT_BakeIKControl.poll(context)

    def invoke(self, context, _event):
        return context.window_manager.invoke_props_dialog(self, confirm_text='Toggle')

    def draw(self, context):
        self.layout.prop(self, 'scope')
        self.layout.prop(self, 'snap')
        self.layout.prop(self, 'keyframe')

    def execute(self, context):
        arm = context.object
        bones = arm.pose.bones
        settings = bones[settings_control_name]
        source_matches = {'HAND': is_hand_ik_source_name, 'FOOT': is_foot_ik_source_name}.get(self.scope)
        props = dict.fromkeys(
            ik_blend_property_name(bone.name) for bone in bones
            if bone.name.startswith('FK_') and 'IK_' + bone.name[3:] in bones
            and (source_matches is None or source_matches(bone.name))
        )
        if self.scope == 'ALL':
            props.update(dict.fromkeys((head_track_prop_name, eye_track_prop_name)))
        directions = {
            prop: rig.NWO_OT_BakeIKControl.resolve_auto_direction_from_context(context, prop)
            for prop in props if prop in settings
        }
        if not directions:
            self.report({'WARNING'}, 'No pose controls match this scope')
            return {'CANCELLED'}

        frame = context.scene.frame_current + context.scene.frame_subframe
        if self.snap:
            if not self.snap_controls(context, arm, settings, directions, frame):
                return {'CANCELLED'}
        else:
            for prop, direction in directions.items():
                rig.set_settings_control_prop_value(settings, prop, direction == 'FK_TO_IK')
        if self.keyframe:
            for prop in directions:
                rig.keyframe_settings_prop(settings, prop, frame)
        context.view_layer.update()
        return {'FINISHED'}

    def snap_controls(self, context, arm, settings, directions, frame):
        context.view_layer.update()
        snaps = []
        original_transforms = {}
        # Sample the original pose before a snap can move another control's target.
        for prop, direction in directions.items():
            snap_context = rig.NWO_OT_BakeIKControl.snap_context(arm, prop, direction)
            sample = rig.sample_snap_control(snap_context) if snap_context is not None else None
            if sample is None:
                self.report({'WARNING'}, f'Cannot snap {prop} without changing the pose')
                return False
            snaps.append((snap_context, sample))
            partial = 0.0 < sample.get('blend', 0.0) < 1.0
            for bone in rig.snap_context_affected_bones(snap_context, partial=partial):
                if bone not in original_transforms:
                    original_transforms[bone] = (
                        bone.location.copy(), bone.scale.copy(), bone.rotation_euler.copy(),
                        bone.rotation_quaternion.copy(), tuple(bone.rotation_axis_angle),
                    )

        original_values = {prop: settings[prop] for prop in directions}
        completed = False
        try:
            for snap_context, sample in snaps:
                if not rig.snap_control_context_frame(context, snap_context, frame, keyframe=False,
                                                      sample=sample, verify=True):
                    prop = snap_context['prop_name']
                    self.report({'WARNING'}, f'Cannot snap {prop} without changing the pose')
                    return False
            completed = True
        finally:
            if not completed:
                # Roll back earlier snaps if any control cannot preserve its pose.
                for prop, value in original_values.items():
                    settings[prop] = value
                for bone, transform in original_transforms.items():
                    (bone.location, bone.scale, bone.rotation_euler,
                     bone.rotation_quaternion, bone.rotation_axis_angle) = transform
                arm.update_tag()
                context.view_layer.update()

        if self.keyframe:
            for bone in original_transforms:
                rig.keyframe_pose_bone_transform(bone, frame)
        return True


def pose_control_bones(arm, prop_name):
    bones = arm.pose.bones
    control_name = {
        head_track_prop_name: head_control_name,
        eye_track_prop_name: look_control_name,
        gun_control_prop_name: gun_control_name,
    }.get(prop_name)
    if control_name and control_name in bones:
        return [bones[control_name]]

    ik_targets = [bones.get('IK_' + fk.name[3:]) for fk in rig.fk_bones_from_ik_prop(arm, prop_name)]
    ik_targets = [bone for bone in ik_targets if bone is not None]
    if ik_targets:
        return ik_targets

    targets = []
    for bone in rig.settings_prop_affected_pose_bones(arm, prop_name):
        if prop_name.startswith('Pole twist '):
            ik = bone.constraints.get(ik_constraint_name)
            if ik is not None and ik.type == 'IK' and ik.pole_target == arm:
                bone = bones.get(ik.pole_subtarget) or bone
        elif bone.name.startswith('CTRL_MCH_grip_'):
            # Grip drivers rotate hidden helpers which are copied by the FK fingers.
            bone = bones.get('FK_' + bone.name.removeprefix('CTRL_MCH_grip_'))
        if bone is not None and not bone.bone.get('foundry_mechanism'):
            targets.append(bone)
    return targets or [bones[settings_control_name]]


class NWO_OT_SelectPoseControlBones(bpy.types.Operator):
    bl_idname = 'nwo.select_pose_control_bones'
    bl_label = 'Select Pose Control Bones'
    bl_description = 'Select the bones associated with this pose control'
    bl_options = {'INTERNAL', 'UNDO'}

    prop_name: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    bone_name: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        arm = context.object
        return bool(arm and arm.type == 'ARMATURE' and arm.mode in {'OBJECT', 'POSE'}
                    and settings_control_name in arm.pose.bones)

    @classmethod
    def description(cls, context, properties):
        return f'Select {properties.bone_name}' if properties.bone_name else cls.bl_description

    def execute(self, context):
        arm = context.object
        if self.bone_name:
            bone = arm.pose.bones.get(self.bone_name)
            if bone is None:
                return {'CANCELLED'}
            targets = [bone]
        else:
            if self.prop_name not in arm.pose.bones[settings_control_name]:
                return {'CANCELLED'}
            targets = pose_control_bones(arm, self.prop_name)

        if arm.mode != 'POSE' and 'FINISHED' not in bpy.ops.object.mode_set(mode='POSE'):
            return {'CANCELLED'}

        for bone in targets:
            bone.hide = False
            collections = bone.bone.collections
            if collections and not any(collection.is_visible_effectively for collection in collections):
                collection = collections[0]
                if arm.data.collections.is_solo_active:
                    collection.is_solo = True
                else:
                    while collection is not None:
                        collection.is_visible = True
                        collection = collection.parent

        selected = set(targets)
        for bone in arm.pose.bones:
            bone.select = bone in selected
        arm.data.bones.active = targets[0].bone
        return {'FINISHED'}


def draw_pose_control_select(layout, *, prop_name='', bone_name=''):
    op = layout.operator('nwo.select_pose_control_bones', text='', icon='RESTRICT_SELECT_OFF')
    op.prop_name = prop_name
    op.bone_name = bone_name


class NWO_MT_ControlRigLimb(bpy.types.Menu):
    bl_label = 'IK / FK'

    def draw(self, context):
        layout = self.layout
        layout.operator_context = 'INVOKE_DEFAULT'
        for mode, label in (('MATCH', 'Match Controls'), ('SWITCH', 'Switch & Key'), ('BAKE', 'Bake Range')):
            layout.operator('nwo.control_limb', text=label).operation = mode


class NWO_MT_ControlRigPose(bpy.types.Menu):
    bl_label = 'Pose Tools'

    def draw(self, context):
        layout = self.layout
        layout.operator_context = 'INVOKE_DEFAULT'
        layout.menu('NWO_MT_ControlRigLimb')
        layout.separator()
        for mode, label in (('RESET', 'Reset Selected'), ('SWAP', 'Mirror Pose'),
                            ('L_TO_R', 'Copy Left to Right'), ('R_TO_L', 'Copy Right to Left')):
            layout.operator('nwo.control_pose', text=label).operation = mode
        layout.separator()
        layout.operator('nwo.plant_foot', text='Plant Foot…')
        layout.operator('nwo.grip_pose', text='Hand Poses…')
        layout.operator('nwo.foot_contact_setup', text='Foot Contact Setup…')
        if first_person_pose_available(context.object):
            layout.menu('NWO_MT_FirstPersonPose', icon='POSE_HLT')


def draw_animator_tools(layout, arm):
    """Expose frequent pose actions directly in the dedicated sidebar."""
    layout.operator_context = 'INVOKE_DEFAULT'
    row = layout.row(align=True)
    row.operator('nwo.control_pose', text='Reset Selected').operation = 'RESET'
    row.operator('nwo.control_pose', text='Mirror Pose').operation = 'SWAP'
    row = layout.row(align=True)
    row.operator('nwo.control_pose', text='Left → Right').operation = 'L_TO_R'
    row.operator('nwo.control_pose', text='Right → Left').operation = 'R_TO_L'
    keyframes = layout.column(align=True)
    keyframes.operator('nwo.keyframe_control_rig_settings', text='Key Pose Controls', icon='KEY_HLT')
    keyframes.operator('nwo.clear_pose_control_keyframes', text='Clear Pose Control Keys')
    keyframes.operator('nwo.clear_control_rig_keyframes', text='Clear Control Rig Keys…')
    if first_person_pose_available(arm):
        layout.menu('NWO_MT_FirstPersonPose', icon='POSE_HLT')


def draw_pose_section(layout, name, label):
    """Use the same scene-backed expansion state as the surrounding Foundry UI."""
    state = bpy.context.scene.nwo
    prop = f'rig_pose_{name}_expanded'
    expanded = getattr(state, prop)
    section = layout.column(align=True)
    header = section.row(align=True)
    header.alignment = 'LEFT'
    header.use_property_split = header.use_property_decorate = False
    header.prop(state, prop, text=label, emboss=False,
                icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT')
    return section.column(align=True) if expanded else None


def draw_hand_attachment(layout, arm, side):
    hand = next((arm.pose.bones.get(name) for name in ('IK_hand.'+side, 'IK_wriste.'+side)
                 if arm.pose.bones.get(name)), None)
    if hand is None:
        return
    settings = arm.pose.bones[settings_control_name]
    value = int(settings.get(space_property(hand.name), 0))
    row = layout.row(align=True)
    row.label(text='IK: '+SPACE_NAMES[max(0, min(value, 4))])
    row.operator('nwo.hand_space', text='Attach…').side = side
    draw_pose_control_select(row, bone_name=hand.name)


def draw_foot_controls(layout, arm):
    settings = arm.pose.bones[settings_control_name]
    controls_by_side = {'L': [], 'R': []}
    for prop, fk, *_ in rig.ik_target_bake_contexts(arm):
        control = arm.pose.bones.get(foot_roll_control_bone_name(fk.name))
        if control is None:
            continue
        for side in controls_by_side:
            if fk.name.endswith('.'+side) or control.name.startswith(f'IK_{side.lower()}_'):
                controls_by_side[side].append((control, prop))
                break
    for side, label in (('L', 'Left Foot'), ('R', 'Right Foot')):
        controls = controls_by_side[side]
        if not controls:
            continue
        body = draw_pose_section(layout, 'foot_'+side.lower(), label)
        if body is None:
            continue
        for control, prop in controls:
            if prop in settings:
                row = body.row(align=True)
                row.prop(settings, f'["{prop}"]', text='Foot IK', slider=True)
                draw_pose_control_select(row, prop_name=prop)
            for name in ('Roll', 'Bank', 'Heel Swivel', 'Toe Swivel', 'Toe Bend'):
                if name != 'Roll' and name not in control:
                    continue
                row = body.row(align=True)
                value = row.row(align=True)
                value.enabled = settings.get(prop, 0.) > 0
                if name == 'Roll':
                    value.prop(control, 'rotation_euler', index=2, text=name)
                else:
                    value.prop(control, f'["{name}"]', text=name)
                draw_pose_control_select(row, bone_name=control.name)
            row = body.row(align=True)
            row.operator('nwo.foot_contact_setup', text='Contact Setup…').limb = prop
            draw_pose_control_select(row, bone_name=control.name)


classes=(NWO_OT_ControlLimb,NWO_OT_HandSpace,NWO_OT_PlantFoot,
         NWO_OT_ControlPose,NWO_OT_FootSetup,NWO_OT_GripPose,NWO_OT_ApplyFirstPersonPose,
         NWO_OT_SetFirstPersonOffhand,NWO_OT_RemoveFirstPersonOffhand,NWO_OT_SelectPoseControlBones,
         NWO_OT_ApplyFacePose,NWO_OT_TogglePoseControls,
         NWO_MT_ControlRigLimb,NWO_MT_ControlRigPose,NWO_MT_FirstPersonPose)
