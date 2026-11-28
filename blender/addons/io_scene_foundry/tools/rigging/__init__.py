

from collections import defaultdict
from math import atan2, cos, radians, sin, tau
from typing import cast
import bpy
from mathutils import Euler, Matrix, Vector
from ...constants import WU_SCALAR
from ... import utils
from .face import build_face_controls, face_fk_collection_name, face_fk_source
from .shapes import *

bone_x = 0, (1 / WU_SCALAR), 0
bone_x_negative = 0, -(1 / WU_SCALAR), 0
bone_y = -(1 / WU_SCALAR), 0, 0
bone_y_negative = (1 / WU_SCALAR), 0, 0

pedestal_name, aim_pitch_name, aim_yaw_name = 'pedestal', 'aim_pitch', 'aim_yaw'
aim_control_name = 'CTRL_aim'
head_control_name = 'CTRL_head'
look_control_name = 'CTRL_look'
gun_control_name = 'CTRL_gun'
gun_bone_name = 'b_gun'
fk_ik_switch_bone_name = "FK_IK_Switch"
fk_ik_slider_bone_name = "FK_IK"
settings_control_name = 'CTRL_settings'
fk_control_shape_name = "fk_control_shape"

head_look_shape_name = 'head_look_shape'
eye_look_shape_name = 'eye_look_shape'
pelvis_shape_name = 'pelvis_shape'
torso_shape_name = 'torso_shape'
settings_shape_name = 'settings_shape'

free_deform_collection_name = "Free Deform Bones"
controlled_deform_collection_name = "Controlled Deform Bones"
helper_deform_collection_name = "Helper Deform Bones"
face_deform_collection_name = "Face Deform Bones"
pedestal_collection_name = "Pedestal Bones"
aim_collection_name = "Aim Bones"
fk_collection_name = "FK"
ik_collection_name = "IK"
settings_control_collection_name = "Settings Control"
misc_control_collection_name = "Other"
legacy_deform_collection_names = ("Deform Bones", "Deform", "Pedestal & Aim Bones")
foundry_bone_collection_names = (
    free_deform_collection_name,
    controlled_deform_collection_name,
    helper_deform_collection_name,
    face_deform_collection_name,
    pedestal_collection_name,
    aim_collection_name,
    fk_collection_name,
    face_fk_collection_name,
    ik_collection_name,
    settings_control_collection_name,
    misc_control_collection_name,
    *legacy_deform_collection_names,
)

head_track_constraint_name = 'Foundry Head Track'
neck_assist_constraint_name = 'Foundry Neck Assist Track'
eye_track_constraint_name = 'Foundry Eye Track'
root_child_of_constraint_name = 'Foundry Root Child Of'
look_child_of_constraint_name = 'Foundry Look Child Of'
foundry_armature_constraint_name = 'Foundry Armature'
gun_copy_transforms_constraint_name = 'Foundry Gun Copy Transforms'
ik_constraint_name = 'Foundry IK'
ik_child_of_constraint_name = 'Foundry IK Child Of'
ik_copy_location_constraint_name = 'Foundry IK Copy Location'
ik_copy_rotation_constraint_name = 'Foundry IK Copy Rotation'
finger_curl_constraint_name = 'Foundry Finger Curl'
foot_roll_toe_counter_constraint_name = 'Foundry Foot Roll Toe Counter'
legacy_foot_roll_constraint_name = 'Foundry Foot Roll'
legacy_head_follow_root_prop_name = "Head track ignores root"
legacy_look_follow_root_prop_name = "Look track ignores root"
legacy_look_follow_head_prop_name = "Look ignores head"
head_follow_root_prop_name = "Head track follows root"
look_follow_root_prop_name = "Look follows root"
look_follow_head_prop_name = "Look follows head"
head_track_prop_name = "Head Track"
eye_track_prop_name = "Eye Track"
gun_control_prop_name = "gun_control"
hands_ignore_gun_prop_name = "Hands ignore gun"
legacy_hands_follow_gun_prop_name = "Hands follow gun"
legacy_pole_target_follow_ik_prop_name = "Pole Target Follow IK"

reach_fp_ik_fix_render_models = frozenset({
    r"objects\characters\spartans\fp\fp.render_model",
    r"objects\characters\elite\fp\fp.render_model",
})


def needs_reach_fp_ik_fix(tag_path: str) -> bool:
    return str(tag_path).replace("/", "\\").lower() in reach_fp_ik_fix_render_models

hock_bone_suffixes = ("horselink", "hock", "cannon", "cannon_bone")
hoof_bone_suffixes = ("foot", "hoof")

# Bone that should be connected
bone_links = (
    *((upper, lower, hock, hoof) for upper, lower in (("thigh", "calf"), ("thigh", "shin"), ("upper_leg", "lower_leg"))
      for hock in hock_bone_suffixes for hoof in hoof_bone_suffixes),
    ("upperarm", "forearm", "hand"),
    ("upperarm", "forearm", "wriste"),
    ("thigh", "calf", "foot"),
    ("thigh", "shin", "toe_hinge", "toe"),
    ("upper_leg", "lower_leg", "tarsus"),
    ("low", "mid", "tip"),
    ("neck", "head"),
    ("neck0", "neck1", "head"),
    ("neck1", "neck2", "neck3", "neck4", "head"),
    ("neck1", "neck2", "neck3", "head"),
    ("neck1", "neck2", "head"),
    ("neck1", "head"),
    # ("spine", "spine1"),
    ("index1", "index2", "index3"),
    ("thumb1", "thumb2", "thumb3"),
    ("pinky1", "pinky2", "pinky3"),
    ("ring1", "ring2", "ring3"),
    ("middle1", "middle2", "middle3"),
    ("finger1", "finger2", "finger3"),
    ("thigh", "shin", "hinge", "toe", "toe_atr_u"),
)

bones_to_add_fk = (
    "pelvis",
    "spine",
    "spine0",
    "spine1",
    "spine2",
    "spine3",
    "chest",
)

finger_ik_chain_bone_suffixes = (
    "index1",
    "index2",
    "index3",
    "index_low",
    "index_mid",
    "index_tip",
    "thumb1",
    "thumb2",
    "thumb3",
    "thumb_low",
    "thumb_mid",
    "thumb_tip",
    "pinky1",
    "pinky2",
    "pinky3",
    "pinky_low",
    "pinky_mid",
    "pinky_tip",
    "ring1",
    "ring2",
    "ring3",
    "ring_low",
    "ring_mid",
    "ring_tip",
    "middle1",
    "middle2",
    "middle3",
    "middle_low",
    "middle_mid",
    "middle_tip",
    "finger1",
    "finger2",
    "finger3",
    "finger_low",
    "finger_mid",
    "finger_tip",
)
finger_ik_endpoint_bone_suffixes = ("index3", "thumb3", "pinky3", "ring3", "middle3", "finger3", "index_tip", "thumb_tip", "pinky_tip", "ring_tip", "middle_tip", "finger_tip")
hand_ik_source_bone_suffixes = ("hand", "wriste")
ik_endpoint_bone_suffixes = (*hoof_bone_suffixes, "tarsus", *hand_ik_source_bone_suffixes, "toe_atr_u", *finger_ik_endpoint_bone_suffixes)
generate_new_finger_ik_controls = False
generate_new_foot_roll_controls = True

head_bone_name = '_head'
eyes_bone_name = '_eye'

start_link_bones = defaultdict(list)
start_link_bones_keys = tuple()

def reset_start_link_bones():
    global start_link_bones
    global start_link_bones_keys
    start_link_bones = defaultdict(list)
    for b in bone_links:
        start_link_bones[b[0]].append(b[1:])

    start_link_bones_keys = tuple(start_link_bones.keys())
    
reset_start_link_bones()

key_deform_bones = (
    "pelvis",
)

# Also connect sequential bones indicated by a number at the end of their name e.g. pinky1, pinky2
# Any deform bones controlled by an FK bone are hidden by default
# Final bone in the chain gets IK added

# Bones which play a minor role in deformation, to go in their own collection and hidden by default
helper_bones = (
    "fixup",
    "helper",
    "twist",
)

special_bones = (
    "pedestal",
    "aim_pitch",
    "aim_yaw",
)

class HaloRig:
    def __init__(self, context=bpy.context, scale=None, forward=None, has_pose_bones=False, set_scene_rig_props=False):
        self.context = context
        self.scene_nwo = utils.get_scene_props()
        shape_scale = (1 / 0.03048) if self.scene_nwo.scale == 'max' else 1
        self.scale = shape_scale if scale is None else scale
        self.shape_scale = shape_scale
        self.scale_matrix = Matrix.Scale(self.scale, 4)
        self.forward = self.scene_nwo.forward_direction if forward is None else forward
        self.has_pose_bones = has_pose_bones
        self.set_scene_rig_props = set_scene_rig_props
        self.rig_data: bpy.types.Armature = None
        self.rig_ob: bpy.types.Object = None
        self.rig_pose: bpy.types.Pose = None
        
        self.pedestal: bpy.types.PoseBone = None
        self.pitch: bpy.types.PoseBone = None
        self.yaw: bpy.types.PoseBone = None
        self.aim_control: bpy.types.PoseBone = None
        
        self.fk_bones: list[bpy.types.PoseBone] = []
        self.ik_bones: list[bpy.types.PoseBone] = []
        
        self.bones_with_fk_controllers = set()
    
    def build_and_apply_control_shapes(self, pedestal=None, pitch=None, yaw=None, aim_control=None, aim_control_only=False, reverse_control=False, reach_fp_fix=False, constraints_only=False, *, shapes_only=False):
        if pedestal is None:
            pedestal = utils.get_pose_bone(self.rig_ob, pedestal_name)
        elif isinstance(pedestal, str):
            pedestal = self.rig_ob.pose.bones.get(pedestal)
        shape_scale, pedestal_translation = root_control_shape_transform(self.rig_ob, pedestal, reach_fp_fix, fallback_scale=self.shape_scale)
        if not aim_control_only:
            if pedestal is not None and (not shapes_only or pedestal.custom_shape is None):
                shape_ob = bpy.data.objects.get(pedestal_shape_name)
                if shape_ob is None:
                    shape_data = bpy.data.meshes.new(pedestal_shape_name)
                    verts = [Vector(co) for co in pedestal_shape_vert_coords]
                    shape_data.from_pydata(vertices=verts, edges=pedestal_shape_edges, faces=[])
                    shape_ob = bpy.data.objects.new(pedestal_shape_name, shape_data)
                    
                    shape_ob.nwo.export_this = False
                
                pedestal.color.palette = 'THEME04'
                pedestal.custom_shape = shape_ob
                pedestal.custom_shape_scale_xyz = Vector((1, 1, 1)) * shape_scale
                pedestal.custom_shape_translation = pedestal_translation
                pedestal.custom_shape_transform = None
                pedestal.use_custom_shape_bone_size = False
                
                pedestal.custom_shape_rotation_euler = Vector((
                    radians(-90) if reach_fp_fix else 0.0,
                    0.0,
                    0.0,
                ))
                
                # if wireframe:
                #     self.rig_data.bones[pedestal.name].show_wire = True
        
        if self.has_pose_bones:
            if not aim_control:
                aim_control: bpy.types.PoseBone = utils.get_pose_bone(self.rig_ob, aim_control_name)
            elif isinstance(aim_control, str):
                aim_control = self.rig_ob.pose.bones.get(aim_control)

            if aim_control is None:
                aim_control: bpy.types.PoseBone = utils.get_pose_bone(self.rig_ob, aim_control_name)

            if not pitch:
                pitch: bpy.types.PoseBone = utils.get_pose_bone(self.rig_ob, aim_pitch_name)
            elif isinstance(pitch, str):
                pitch = self.rig_ob.pose.bones.get(pitch)

            if pitch is None:
                pitch: bpy.types.PoseBone = utils.get_pose_bone(self.rig_ob, aim_pitch_name)

            if not yaw:
                yaw: bpy.types.PoseBone = utils.get_pose_bone(self.rig_ob, aim_yaw_name)
            elif isinstance(yaw, str):
                yaw = self.rig_ob.pose.bones.get(yaw)

            if yaw is None:
                yaw: bpy.types.PoseBone = utils.get_pose_bone(self.rig_ob, aim_yaw_name)

            if not (pedestal or pitch or yaw or aim_control):
                return

            if not shapes_only and not aim_control_only and not constraints_only and pedestal is not None and aim_control is not None:
                pedestal_name_for_sync = pedestal.name
                aim_control_name_for_sync = aim_control.name
                pitch_name_for_sync = pitch.name if pitch is not None else None
                yaw_name_for_sync = yaw.name if yaw is not None else None
                bpy.ops.object.mode_set(mode='EDIT', toggle=False)
                pedestal_edit = self.rig_data.edit_bones.get(pedestal_name_for_sync)
                aim_control_edit = self.rig_data.edit_bones.get(aim_control_name_for_sync)
                if pedestal_edit is not None and aim_control_edit is not None:
                    match_edit_bone_length(aim_control_edit, pedestal_edit)
                    aim_control_edit.use_connect = False
                    aim_control_edit.use_deform = False
                bpy.ops.object.mode_set(mode='OBJECT', toggle=False)
                self.rig_pose = self.rig_ob.pose
                pedestal = self.rig_pose.bones.get(pedestal_name_for_sync)
                aim_control = self.rig_pose.bones.get(aim_control_name_for_sync)
                pitch = self.rig_pose.bones.get(pitch_name_for_sync) if pitch_name_for_sync else None
                yaw = self.rig_pose.bones.get(yaw_name_for_sync) if yaw_name_for_sync else None

            if shapes_only:
                aim_control, pitch, yaw = (
                    bone if bone is not None and bone.custom_shape is None else None
                    for bone in (aim_control, pitch, yaw)
                )

            if not constraints_only and (aim_control is not None or pitch is not None or yaw is not None):
                shape_ob = bpy.data.objects.get(aim_shape_name)
                if shape_ob is None:
                    shape_data = bpy.data.meshes.new(aim_shape_name)
                    verts = [Vector(co) for co in aim_shape_vert_coords]
                    shape_data.from_pydata(vertices=verts, edges=aim_shape_edges, faces=[])
                    shape_ob = bpy.data.objects.new(aim_shape_name, shape_data)
                    shape_ob.nwo.export_this = False

                if aim_control is not None:
                    aim_control.color.palette = 'THEME04'
                    aim_control.custom_shape = shape_ob
                    aim_control.custom_shape_scale_xyz = Vector((1, 1, 1)) * shape_scale
                    aim_control.use_custom_shape_bone_size = False

                    aim_control.custom_shape_rotation_euler = Vector((
                        0.0,
                        0.0,
                        radians(90) if reach_fp_fix else 0.0,
                    ))

                    # if wireframe:
                    #     self.rig_data.bones[aim_control.name].show_wire = True

                if pitch is not None:
                    pitch.color.palette = 'THEME04'
                    pitch.custom_shape = shape_ob
                    pitch.custom_shape_scale_xyz = Vector((0.2, 0.2, 0.2)) * shape_scale
                    pitch.use_custom_shape_bone_size = False
                    pitch.custom_shape_rotation_euler = Vector((
                        0.0 if reach_fp_fix else radians(90),
                        0.0,
                        0.0,
                    ))

                    # if wireframe:
                    #     self.rig_data.bones[pitch.name].show_wire = True

                if yaw is not None:
                    yaw.color.palette = 'THEME04'
                    yaw.custom_shape = shape_ob
                    yaw.custom_shape_scale_xyz = Vector((0.2, 0.2, 0.2)) * shape_scale
                    yaw.use_custom_shape_bone_size = False

                    yaw.custom_shape_rotation_euler = Vector((
                        radians(90) if reach_fp_fix else 0.0,
                        0.0,
                        0.0,
                    ))

                    # if wireframe:
                    #     self.rig_data.bones[yaw.name].show_wire = True

            if not shapes_only and aim_control is not None and pitch is not None and yaw is not None:
                        
                # def add_aim_control_driver(c, invert):
                #     result = c.driver_add('influence')
                #     driver = result.driver
                #     driver.type = 'SCRIPTED'
                #     var = driver.variables.new()
                #     var.name = "var"
                #     var.type = 'SINGLE_PROP'
                #     var.targets[0].id = self.rig_ob
                #     var.targets[0].data_path = '["_invert_control_aim"]'
                #     driver.expression = var.name if invert else f"not {var.name}"
                    
                if reach_fp_fix:
                    pitch_con_bone = yaw
                    yaw_con_bone = pitch
                else:
                    pitch_con_bone = pitch
                    yaw_con_bone = yaw
                
                if aim_control:
                    utils.clear_constraints(aim_control)
                if yaw:
                    utils.clear_constraints(yaw)
                if pitch:
                    utils.clear_constraints(pitch)
                
                self.rig_ob.nwo.control_aim = aim_control.name
                
                con = aim_control.constraints.new('LIMIT_SCALE')
                con.use_min_x = True
                con.use_min_y = True
                con.use_min_z = True
                con.use_max_x = True
                con.use_max_y = True
                con.use_max_z = True
                con.min_x = 1
                con.min_y = 1
                con.min_z = 1
                con.max_x = 1
                con.max_y = 1
                con.max_z = 1
                con.use_transform_limit = True
                con.owner_space = 'LOCAL'
                
                con = aim_control.constraints.new('LIMIT_LOCATION')
                con.use_min_x = True
                con.use_min_y = True
                con.use_min_z = True
                con.use_max_x = True
                con.use_max_y = True
                con.use_max_z = True
                con.use_transform_limit = True
                con.owner_space = 'LOCAL'
                
                con = aim_control.constraints.new('LIMIT_ROTATION')
                con.min_x = 0
                con.max_x = 0
                con.use_limit_x = True
                con.use_limit_y = True
                if reach_fp_fix:
                    con.min_x = radians(-90)
                    con.max_x = radians(90)
                else:
                    con.min_y = radians(-90)
                    con.max_y = radians(90)
                con.euler_order = 'YXZ'
                con.use_transform_limit = True
                con.owner_space = 'LOCAL'
                
                # When invert True
                if reverse_control:
                    self.rig_ob.nwo.invert_control_aim = True
                    con = aim_control.constraints.new('COPY_ROTATION')
                    con.target = self.rig_ob
                    con.subtarget = pitch_con_bone.name
                    con.use_x = False
                    con.use_z = False
                    con.target_space = 'LOCAL_OWNER_ORIENT'
                    con.owner_space = 'LOCAL'
                    
                    con = aim_control.constraints.new('COPY_ROTATION')
                    con.target = self.rig_ob
                    con.subtarget = yaw_con_bone.name
                    con.use_x = False
                    con.use_y = False
                    con.target_space = 'LOCAL_OWNER_ORIENT'
                    con.owner_space = 'LOCAL'
                
                # When invert false
                else:
                    self.rig_ob.nwo.invert_control_aim = False
                    con = pitch_con_bone.constraints.new('COPY_ROTATION')
                    con.target = self.rig_ob
                    con.subtarget = aim_control.name
                    con.use_x = False
                    con.use_z = False
                    con.target_space = 'LOCAL_OWNER_ORIENT'
                    con.owner_space = 'LOCAL'
                    
                    con = yaw_con_bone.constraints.new('COPY_ROTATION')
                    con.target = self.rig_ob
                    con.subtarget = aim_control.name
                    con.use_x = False
                    con.use_y = False
                    con.target_space = 'LOCAL_OWNER_ORIENT'
                    con.owner_space = 'LOCAL'
                    
                    # constraint to handle gimbal lock scenario where X becomes our yaw
                    con = yaw_con_bone.constraints.new('TRANSFORM')
                    con.target = self.rig_ob
                    con.subtarget = aim_control.name
                    con.map_from = 'ROTATION'
                    con.from_min_x_rot = radians(-90)
                    con.from_max_x_rot = radians(90)
                    con.map_to = 'ROTATION'
                    con.map_to_z_from = 'X'
                    con.to_min_z_rot = radians(-90)
                    con.to_max_z_rot = radians(90)
                    con.target_space = 'LOCAL_OWNER_ORIENT'
                    con.owner_space = 'LOCAL'
    
    def build_bones(self, pedestal=None, pitch=None, yaw=None, set_control=True):
        bone_tail = globals()[f"bone_{self.forward.replace('-', '_negative')}"]
        bpy.ops.object.mode_set(mode='EDIT', toggle=False)
        if pedestal is None:
            for b in self.rig_data.edit_bones:
                if utils.remove_node_prefix(b.name).lower() == pedestal_name:
                    pedestal = b
                    break
            else:
                pedestal = self.rig_data.edit_bones.new(pedestal_name)
                pedestal.tail = bone_tail
                pedestal.transform(self.scale_matrix)
        else:
            pedestal = self.rig_data.edit_bones.get(pedestal)
            
        if self.set_scene_rig_props and self.has_pose_bones and not self.scene_nwo.node_usage_pedestal:
            self.scene_nwo.node_usage_pedestal = pedestal_name
        
        if self.has_pose_bones:
            if pitch is None:
                for b in self.rig_data.edit_bones:
                    if utils.remove_node_prefix(b.name).lower() == aim_pitch_name:
                        pitch = b
                        break
                else:
                    pitch = self.rig_data.edit_bones.new(aim_pitch_name)
                    pitch.parent = pedestal
                    pitch.tail = bone_tail
                    pitch.transform(self.scale_matrix)
            else:
                pitch = self.rig_data.edit_bones.get(pitch)
            
            if yaw is None:
                for b in self.rig_data.edit_bones:
                    if utils.remove_node_prefix(b.name).lower() == aim_yaw_name:
                        yaw = b
                        break
                else:
                    yaw = self.rig_data.edit_bones.new(aim_yaw_name)
                    yaw.parent = pedestal
                    yaw.tail = bone_tail
                    yaw.transform(self.scale_matrix)
            else:
                yaw = self.rig_data.edit_bones.get(yaw)
                
            if self.set_scene_rig_props:
                if not self.scene_nwo.node_usage_pose_blend_pitch:
                    self.scene_nwo.node_usage_pose_blend_pitch = aim_pitch_name
                if not self.scene_nwo.node_usage_pose_blend_yaw:
                    self.scene_nwo.node_usage_pose_blend_yaw = aim_yaw_name
                    
            aim_control = self.rig_data.edit_bones.new(aim_control_name)
            aim_control.use_deform = False
            aim_control.parent = pedestal
            aim_control.use_connect = False
            aim_control.tail = bone_tail
            aim_control.transform(self.scale_matrix)
            if pedestal is not None:
                match_edit_bone_length(aim_control, pedestal)

        bpy.ops.object.mode_set(mode='OBJECT', toggle=False)
                
    def make_parent(self, child_bone_name):
        bpy.ops.object.mode_set(mode='EDIT', toggle=False)
        pedestal = self.rig_data.edit_bones.get(pedestal_name)
        child_bone = self.rig_data.edit_bones.get(child_bone_name)
        child_bone.parent = pedestal
        bpy.ops.object.mode_set(mode='OBJECT', toggle=False)
    
    def build_armature(self):
        self.rig_data = bpy.data.armatures.new('Armature')
        self.rig_ob = bpy.data.objects.new('Armature', self.rig_data)
        self.context.scene.collection.objects.link(self.rig_ob)
        self.context.view_layer.objects.active = self.rig_ob
        self.rig_ob.select_set(True)
        if self.set_scene_rig_props and not self.scene_nwo.main_armature:
            self.scene_nwo.main_armature = self.rig_ob
            
    def generate_bone_collections(self):
        """Sorts bones into bone collections"""
        unparent_legacy_bone_collection_groups(self.rig_data)
        halo_free = ensure_top_level_bone_collection(self.rig_data, free_deform_collection_name)
        halo_controlled = ensure_top_level_bone_collection(self.rig_data, controlled_deform_collection_name)
        halo_helpers = ensure_top_level_bone_collection(self.rig_data, helper_deform_collection_name)
        halo_face = ensure_top_level_bone_collection(self.rig_data, face_deform_collection_name)
        pedestal_collection = ensure_top_level_bone_collection(self.rig_data, pedestal_collection_name)
        aim_collection = ensure_top_level_bone_collection(self.rig_data, aim_collection_name)
        fk_collection = ensure_top_level_bone_collection(self.rig_data, fk_collection_name)
        ik_collection = ensure_top_level_bone_collection(self.rig_data, ik_collection_name)
        settings_collection = ensure_top_level_bone_collection(self.rig_data, settings_control_collection_name)
        ctrl_collection = ensure_top_level_bone_collection(self.rig_data, misc_control_collection_name)

        clear_foundry_bone_collection_assignments(self.rig_data)
        face_bone_names = face_deform_bone_names(self.rig_data)
        face_collection = None
        
        for bone in self.rig_data.bones:
            no_digit_name = bone.name.strip("0123456789")
            if bone.use_deform:
                if bone_name_matches_suffix(no_digit_name, pedestal_name):
                    pedestal_collection.assign(bone)
                elif bone_name_matches_suffix(no_digit_name, aim_pitch_name) or bone_name_matches_suffix(no_digit_name, aim_yaw_name):
                    aim_collection.assign(bone)
                elif bone.name in face_bone_names:
                    halo_face.assign(bone)
                elif no_digit_name.endswith(helper_bones):
                    halo_helpers.assign(bone)
                elif bone.name in self.bones_with_fk_controllers:
                    halo_controlled.assign(bone)
                else:
                    halo_free.assign(bone)
            else:
                if bone.name == settings_control_name or bone.name.startswith(f"{settings_control_name}."):
                    settings_collection.assign(bone)
                elif bone.get(face_fk_source):
                    if face_collection is None:
                        face_collection = ensure_top_level_bone_collection(self.rig_data, face_fk_collection_name)
                    face_collection.assign(bone)
                elif no_digit_name.startswith("FK_"):
                    fk_collection.assign(bone)
                elif no_digit_name.startswith(("IK_", "PT_")):
                    ik_collection.assign(bone)
                else:
                    ctrl_collection.assign(bone)

        for name in legacy_deform_collection_names:
            remove_empty_bone_collection(self.rig_data, name)

        # ctrl_collection.is_visible = False

        if any(not bone.use_deform for bone in self.rig_data.bones):
            halo_controlled.is_visible = False
            halo_free.is_visible = True
            halo_helpers.is_visible = False
            halo_face.is_visible = False
            settings_collection.is_visible = False
            # pedestal_collection.is_visible = True
            # aim_collection.is_visible = True

    def apply_halo_bone_shape(self):
        """Applies a custom shape to every halo bone that is not the pedestal or an aim bone"""
        shape = bpy.data.objects.get(deform_shape_name)
        if shape is None:
            shape_mesh = bpy.data.meshes.new("halo_deform_bone_shape")
            utils.mesh_to_cube(shape_mesh)
            shape = bpy.data.objects.new("halo_deform_bone_shape", shape_mesh)

            shape_mesh = bpy.data.meshes.new(deform_shape_name)
            shape_mesh.from_pydata(
                vertices=[Vector(co) for co in deform_shape_vert_coords],
                edges=deform_shape_edges,
                faces=[],
            )
            shape = bpy.data.objects.new(deform_shape_name, shape_mesh)
            shape.nwo.export_this = False

        min_size, max_size = stable_armature_rest_aabb(self.rig_ob)
        shape_scale = abs((max_size - min_size).length)
        deform_bone_names = {
            bone.name
            for bone in self.rig_data.bones
            if bone.use_deform and (not bone.name.endswith(special_bones) and not bone.name.startswith(("FK_", "IK_", "CTRL_")))
        }
        deform_bounds = vertex_group_bounds_by_deform_bone(self.rig_ob, self.rig_pose, deform_bone_names)

        for pbone in self.rig_pose.bones:
            bone = self.rig_data.bones.get(pbone.name)
            if bone is None or not bone.use_deform or bone.name not in deform_bone_names:
                continue

            if pbone.custom_shape is None or is_foundry_deform_custom_shape(pbone.custom_shape):
                fallback_scale, fallback_translation = fallback_deform_shape_transform(pbone, shape_scale)
                pbone.custom_shape = shape
                pbone.use_custom_shape_bone_size = False
                pbone.custom_shape_rotation_euler = Vector((0.0, 0.0, 0.0))
                bounds = deform_bounds.get(bone.name)
                if bounds is None:
                    pbone.custom_shape_scale_xyz = fallback_scale
                    pbone.custom_shape_translation = fallback_translation
                else:
                    pbone.custom_shape_scale_xyz, pbone.custom_shape_translation = deform_shape_transform_from_bounds(
                        bounds,
                        pbone.length,
                        fallback_scale,
                        fallback_translation,
                    )
                bone.show_wire = True

    def build_extra_control_bones(self, deform_fk_mapping: dict[str, str], constraints_only=False, reverse_control=False):
        head_deform_name = find_deform_pose_bone_name_by_suffix(self.rig_ob, "head")
        eye_bone_names = choose_eye_bone_names(find_deform_pose_bone_names_by_suffix(self.rig_ob, "eye"))
        gun_pose_bone_name = find_pose_bone_name_by_node_names(self.rig_ob, (gun_bone_name, "gun"))
        head_driver_name = get_head_driver_bone_name(self.rig_ob, head_deform_name, deform_fk_mapping)

        if not constraints_only:
            bpy.ops.object.mode_set(mode='EDIT', toggle=False)
            edit_bones = self.rig_data.edit_bones
            root = edit_bones[0] if len(edit_bones) else None
            head_control = None
            head_height_source = None
            look_control = None
            gun_control = None

            if root is not None and head_driver_name:
                head_source = edit_bones.get(head_driver_name)
                if head_source is not None:
                    head_height_source = head_source
                    head_control = ensure_control_bone(edit_bones, head_control_name)
                    place_front_control_bone(
                        head_control,
                        root,
                        head_source,
                        self.scale,
                        None,
                    )

            if root is not None and len(eye_bone_names) >= 2:
                head_control = head_control or edit_bones.get(head_control_name)
                if head_control is not None:
                    eye_sources = [edit_bones.get(name) for name in eye_bone_names[:2]]
                    eye_sources = [bone for bone in eye_sources if bone is not None]
                    if len(eye_sources) >= 2:
                        look_control = ensure_control_bone(edit_bones, look_control_name)
                        height_source = head_height_source or head_control
                        place_front_control_bone(
                            look_control,
                            root,
                            height_source,
                            self.scale,
                            None,
                            max(sum(bone.length for bone in eye_sources) / len(eye_sources), head_control.length),
                        )

            if root is not None and gun_pose_bone_name:
                gun_bone = edit_bones.get(gun_pose_bone_name)
                if gun_bone is not None:
                    gun_control = ensure_control_bone(edit_bones, gun_control_name)
                    copy_edit_bone_transform(gun_control, gun_bone)
                    gun_control.parent = root
                    gun_control.use_connect = False
                    gun_control.use_deform = False

            if root is not None and (head_control is not None or look_control is not None or gun_control is not None):
                ensure_settings_control_bone(edit_bones, root, self.scale)

            bpy.ops.object.mode_set(mode='OBJECT', toggle=False)
            self.rig_pose = self.rig_ob.pose
        elif any(self.rig_pose.bones.get(name) is not None for name in (look_control_name, head_control_name, gun_control_name)):
            bpy.ops.object.mode_set(mode='EDIT', toggle=False)
            edit_bones = self.rig_data.edit_bones
            root = edit_bones[0] if len(edit_bones) else None
            any_extra_control = self.rig_pose.bones.get(gun_control_name) is not None
            head_control = edit_bones.get(head_control_name)
            look_control = edit_bones.get(look_control_name)
            head_source = edit_bones.get(head_driver_name) if head_driver_name else None
            head_height_source = head_source
            if root is not None and head_control is not None and head_source is not None:
                place_front_control_bone(
                    head_control,
                    root,
                    head_source,
                    self.scale,
                    None,
                )
                any_extra_control = True

            if root is not None and look_control is not None:
                eye_sources = [edit_bones.get(name) for name in eye_bone_names[:2]]
                eye_sources = [bone for bone in eye_sources if bone is not None]
                height_source = head_height_source or head_control
                if len(eye_sources) >= 2 and height_source is not None:
                    place_front_control_bone(
                        look_control,
                        root,
                        height_source,
                        self.scale,
                        None,
                        max(sum(bone.length for bone in eye_sources) / len(eye_sources), height_source.length),
                    )
                else:
                    look_control.parent = None
                    look_control.use_connect = False
                    look_control.use_deform = False
                any_extra_control = True

            for control_bone in (head_control, look_control):
                if control_bone is not None:
                    control_bone.parent = None
                    control_bone.use_connect = False
                    control_bone.use_deform = False
                    any_extra_control = True

            if root is not None and any_extra_control:
                ensure_settings_control_bone(edit_bones, root, self.scale)

            if root is not None and gun_pose_bone_name:
                gun_bone = edit_bones.get(gun_pose_bone_name)
                gun_control = edit_bones.get(gun_control_name)
                if gun_bone is not None and gun_control is not None:
                    copy_edit_bone_transform(gun_control, gun_bone)
                    gun_control.parent = root
                    gun_control.use_connect = False
                    gun_control.use_deform = False

            bpy.ops.object.mode_set(mode='OBJECT', toggle=False)
            self.rig_pose = self.rig_ob.pose

        root_control = self.rig_pose.bones[0] if len(self.rig_pose.bones) else None
        min_size, max_size = stable_armature_rest_aabb(self.rig_ob)
        control_shape_scale = abs((max_size - min_size).length) * 0.1
        if control_shape_scale <= 0:
            control_shape_scale = 1.0

        head_control = self.rig_pose.bones.get(head_control_name)
        if head_control is not None:
            head_shape = get_or_create_shape(head_look_shape_name, head_look_shape_vert_coords, head_look_shape_edges)
            apply_control_shape(head_control, head_shape, control_shape_scale, 'THEME04')

        look_control = self.rig_pose.bones.get(look_control_name)
        if look_control is not None:
            eye_shape = get_or_create_shape(eye_look_shape_name, eye_look_shape_vert_coords, eye_look_shape_edges)
            apply_control_shape(look_control, eye_shape, control_shape_scale * 0.4, 'THEME04')

        settings_control = self.rig_pose.bones.get(settings_control_name)
        if settings_control is not None:
            apply_settings_control_shape(settings_control, get_or_create_shape(settings_shape_name, settings_shape_vert_coords, settings_shape_edges))
            ensure_look_control_props(
                settings_control,
                has_head_control=head_control is not None,
                has_look_control=look_control is not None,
                has_eye_controls=look_control is not None and len(eye_bone_names) >= 2,
            )

        if head_control is not None:
            head_targets = []
            if reverse_control and head_driver_name:
                head_targets.append(armature_target_spec(head_driver_name))
            elif settings_control is not None and root_control is not None:
                head_targets.append(armature_target_spec(
                    root_control.name,
                    head_follow_root_prop_name,
                    f"Whether {head_control.name} follows the root bone",
                ))
            set_foundry_armature_constraint_targets(
                head_control,
                self.rig_ob,
                head_targets,
                use_current_location=reverse_control,
            )

        if look_control is not None:
            look_targets = []
            if reverse_control:
                target_eye_names = [name for name in eye_bone_names[:2] if self.rig_pose.bones.get(name) is not None]
                if target_eye_names:
                    target_weight = 1.0 / len(target_eye_names)
                    look_targets.extend(armature_target_spec(name, weight=target_weight) for name in target_eye_names)
                elif head_control is not None:
                    look_targets.append(armature_target_spec(head_control_name))
                elif head_driver_name:
                    look_targets.append(armature_target_spec(head_driver_name))
            elif settings_control is not None:
                if root_control is not None:
                    look_targets.append(armature_target_spec(
                        root_control.name,
                        look_follow_root_prop_name,
                        f"Whether {look_control.name} follows the root bone",
                    ))
                if head_control is not None:
                    look_targets.append(armature_target_spec(
                        head_control_name,
                        look_follow_head_prop_name,
                        f"Whether {look_control.name} follows {head_control_name}",
                    ))
            set_foundry_armature_constraint_targets(
                look_control,
                self.rig_ob,
                look_targets,
                use_current_location=reverse_control,
            )

        gun_control = self.rig_pose.bones.get(gun_control_name)
        if gun_control is not None:
            gun_shape = get_or_create_shape(pole_vector_shape_name, pole_vector_shape_vert_coords, pole_vector_shape_edges)
            apply_control_shape(gun_control, gun_shape, control_shape_scale, 'THEME04', use_bone_size=False)
            if settings_control is not None:
                ensure_gun_control_props(settings_control)
        elif settings_control is not None:
            remove_settings_prop(settings_control, hands_ignore_gun_prop_name)
            remove_settings_prop(settings_control, legacy_hands_follow_gun_prop_name)

        if head_driver_name and head_control is not None:
            head_driver = self.rig_pose.bones.get(head_driver_name)
            if head_driver is not None:
                clear_matching_constraints(
                    head_driver,
                    head_track_constraint_name,
                    'DAMPED_TRACK',
                    self.rig_ob,
                    head_control_name,
                )
                if not reverse_control:
                    con = cast(bpy.types.Constraint, head_driver.constraints.new('DAMPED_TRACK'))
                    con.name = head_track_constraint_name
                    con.target = self.rig_ob
                    con.subtarget = head_control_name
                    con.track_axis = 'TRACK_Z'
                    con.influence = 0.0
                    if settings_control is not None:
                        add_settings_control_prop_driver(con, self.rig_ob, head_track_prop_name)
                clear_neck_assist_constraints(head_driver)
                if not reverse_control and head_driver.name == head_deform_name:
                    self.bones_with_fk_controllers.add(head_driver.name)

        if len(eye_bone_names) >= 2 and look_control is not None:
            for eye_name in eye_bone_names[:2]:
                eye_bone = self.rig_pose.bones.get(eye_name)
                if eye_bone is None:
                    continue

                clear_matching_constraints(
                    eye_bone,
                    eye_track_constraint_name,
                    'DAMPED_TRACK',
                    self.rig_ob,
                    look_control_name,
                )
                if not reverse_control:
                    con = cast(bpy.types.Constraint, eye_bone.constraints.new('DAMPED_TRACK'))
                    con.name = eye_track_constraint_name
                    con.target = self.rig_ob
                    con.subtarget = look_control_name
                    con.track_axis = 'TRACK_X'
                    con.influence = 0.0
                    if settings_control is not None:
                        add_settings_control_prop_driver(con, self.rig_ob, eye_track_prop_name)
                    self.bones_with_fk_controllers.add(eye_name)

        if gun_pose_bone_name and gun_control is not None:
            gun_bone = self.rig_pose.bones.get(gun_pose_bone_name)
            root_bone = self.rig_pose.bones[0] if len(self.rig_pose.bones) else None
            if gun_bone is not None:
                clear_matching_constraints(
                    gun_bone,
                    gun_copy_transforms_constraint_name,
                    'COPY_TRANSFORMS',
                    self.rig_ob,
                    gun_control_name,
                )
                if gun_bone != root_bone:
                    con = cast(bpy.types.Constraint, gun_bone.constraints.new('COPY_TRANSFORMS'))
                    con.name = gun_copy_transforms_constraint_name
                    con.target = self.rig_ob
                    con.subtarget = gun_control_name
                    con.target_space = 'WORLD'
                    con.owner_space = 'WORLD'
                    con.influence = 0.0
                    if settings_control is not None:
                        add_settings_control_prop_driver(con, self.rig_ob, gun_control_prop_name)
                    self.bones_with_fk_controllers.add(gun_pose_bone_name)
        
    def build_fk_ik_rig(self, reverse_controls=False, constraints_only=False, reach_fp_ik_fix=False, *, hoof_upgrades=(), upgrade_face=False):
        """Generates an FK/IK skeleton for the halo rig"""
        face_controls = build_face_controls(
            self.rig_ob, self.forward, reverse=reverse_controls,
            add_missing=not constraints_only or upgrade_face, preserve_animation=upgrade_face,
        )
        self.rig_pose = self.rig_ob.pose
        self.bones_with_fk_controllers.update(face_controls)
        
        deform_fk_mapping = {}
        fk_ik_mapping = {}
        fk_bone_names = []
        ik_bone_names = []
        fk_bones_for_ik = []
        settings_bone_name = None
        foot_contacts = foot_roll_contacts(self.rig_ob)
        
        processed_bones = set()
        
        def deform_bone_from_fk_name(name):
            if name.startswith("FK_"):
                name = name[3:]
            
            if name.endswith(".R"):
                name = f"r_{utils.dot_partition(name)}"
            elif name.endswith(".L"):
                name = f"l_{utils.dot_partition(name)}"
            
            pbone = utils.get_pose_bone(self.rig_ob, name)
            
            return pbone
        
        if constraints_only:
            ik_target_specs = []
            existing_head_fk_names = []

            for bone in self.rig_pose.bones:
                if is_fk_control_bone(bone.name) and not bone.bone.get(face_fk_source):
                    fk_bone_names.append(bone.name)
                    if bone_name_matches_suffix(bone.name[3:], "head"):
                        existing_head_fk_names.append(bone.name)
                    dbone = deform_bone_from_fk_name(bone.name)
                    if dbone is not None and dbone.name not in face_controls:
                        deform_fk_mapping[dbone.name] = bone.name
                    if is_ik_endpoint_fk_name(bone.name):
                        ik_name = bone.name.replace("FK_", "IK_", 1)
                        pt_name = ik_name.replace("IK_", "PT_", 1)
                        if is_finger_ik_source_name(bone.name) and not generate_new_finger_ik_controls and self.rig_pose.bones.get(ik_name) is None:
                            continue
                        ik_target_specs.append((bone.name, ik_name, pt_name))

            if ik_target_specs or existing_head_fk_names:
                bpy.ops.object.mode_set(mode='EDIT', toggle=False)
                edit_bones = self.rig_data.edit_bones
                root = edit_bones[0] if len(edit_bones) else None
                for fk_head_name in existing_head_fk_names:
                    fk_head = edit_bones.get(fk_head_name)
                    if fk_head is not None:
                        point_bone_tail_global_up(fk_head)

                if ik_target_specs:
                    for name in hoof_upgrades:
                        source = edit_bones[name].parent
                        foot = edit_bones[deform_fk_mapping[name]]
                        hock = edit_bones.new(fk_control_name(source.name))
                        hock.head, hock.tail, hock.parent = source.head, foot.head, foot.parent
                        align_edit_bone_roll_to_source(hock, source)
                        hock.use_deform = False
                        # The old calf and hoof frames are also animation frames.
                        # Insert the new link without rewriting either of them.
                        foot.use_connect = False
                        foot.parent = hock
                        deform_fk_mapping[source.name] = hock.name
                        fk_bone_names.append(hock.name)

                    remove_legacy_fk_ik_slider_bones(edit_bones)
                    if root is not None:
                        settings_bone = ensure_settings_control_bone(edit_bones, root, self.scale)
                        settings_bone_name = settings_bone.name
                    for fkb_name, ik_name, pt_name in ik_target_specs:
                        fkb = edit_bones.get(fkb_name)
                        if fkb is None or fkb.parent is None or fkb.parent.parent is None:
                            continue

                        ik_target = edit_bones.get(ik_name)
                        if ik_target is None:
                            ik_target = edit_bones.new(ik_name)
                            copy_edit_bone_transform(ik_target, fkb)

                        ik_target.parent = None
                        ik_target.use_connect = False
                        ik_target.use_deform = False

                        if is_finger_ik_source_name(fkb_name):
                            copy_finger_ik_edit_bone_transform(ik_target, fkb)
                            fk_ik_mapping[fkb_name] = ik_name, None, 0.0
                            ik_bone_names.append(ik_name)
                            continue

                        pole_target = edit_bones.get(pt_name)
                        if pole_target is None:
                            pole_target = edit_bones.new(pt_name)

                        pole_target.parent = None
                        pole_target.use_connect = False
                        pole_target.use_deform = False

                        place_limb_pole(pole_target, fkb, root, reach_fp_ik_fix)

                        fk_ik_mapping[fkb_name] = ik_name, pt_name, 0.0
                        ik_bone_names.append(ik_name)
                        ik_bone_names.append(pt_name)

                    ik_bone_names.extend(ensure_foot_roll_control_bones(
                        edit_bones,
                        deform_fk_mapping,
                        create_missing=generate_new_foot_roll_controls,
                        contacts=foot_contacts,
                    ))

                align_x_mirror_control_bone_rolls(edit_bones, (*fk_bone_names, *ik_bone_names))
                update_ik_pole_angles(edit_bones, fk_ik_mapping)

                bpy.ops.object.mode_set(mode='OBJECT', toggle=False)
                self.rig_pose = self.rig_ob.pose
        else:
            bone_chains = []
            
            def get_chain(b: bpy.types.PoseBone, i: int):
                matched_chains = [links for k, links in start_link_bones.items() if b.name.endswith(k)]
                if not matched_chains:
                    return

                start_index = i
                candidates = []
                for link_tuples in matched_chains:
                    for link_chain in link_tuples:
                        chain_iter = iter(link_chain)
                        chain = [b.name]
                        next_link = next(chain_iter, None)
                        allowed_bones = set(b.children_recursive)
                        search_index = start_index

                        while next_link and search_index < len(self.rig_pose.bones):
                            next_bone = self.rig_pose.bones[search_index]
                            if next_bone.name.endswith(next_link) and next_bone in allowed_bones:
                                chain.append(next_bone.name)
                                next_link = next(chain_iter, None)
                                allowed_bones = set(next_bone.children_recursive)
                                if not next_link:
                                    break
                            search_index += 1

                        if len(chain) > 1:
                            candidates.append((next_link is None, len(chain), chain))

                if candidates:
                    complete_candidates = [candidate for candidate in candidates if candidate[0]]
                    best_candidates = complete_candidates or candidates
                    _, _, chain = max(best_candidates, key=lambda candidate: candidate[1])
                    bone_chains.append(chain)
                    processed_bones.update(chain[1:])

                reset_start_link_bones()
            
            # def get_chain_digit(b: bpy.types.PoseBone, i: int):
            #     current_bone_chain = []
            #     current_bone_chain.append(b.name)
            #     allowed_bones = set(b.children_recursive)
            #     next_expected = b.name[:-1] + str(int(b.name[-1]) + 1)
            #     while i < len(self.rig_pose.bones):
            #         next_bone = self.rig_pose.bones[i]
            #         if next_bone.name == next_expected and next_bone in allowed_bones:
            #             current_bone_chain.append(next_bone.name)
            #             processed_bones.add(next_bone.name)
            #             allowed_bones = set(next_bone.children_recursive)
            #             next_expected = next_bone.name[:-1] + str(int(next_bone.name[-1]) + 1)
                        
            #         i += 1
                    
            #     if len(current_bone_chain) > 1:
            #         bone_chains.append(current_bone_chain)
            
            for idx, bone in enumerate(self.rig_pose.bones):
                if bone.name in processed_bones:
                    continue
                if bone.name.endswith(start_link_bones_keys):
                    get_chain(bone, idx + 1)
                # elif bone.name[-1] == "1":
                #     get_chain_digit(bone, idx + 1) # NOTE Moving to pre-defined chains only
                    
            bpy.ops.object.mode_set(mode='EDIT', toggle=False)
            
            root = self.rig_data.edit_bones[0]
            for chain in bone_chains:
                previous_fk_bone = None
                for idx, bone_name in enumerate(chain):
                    edit_bone = self.rig_data.edit_bones[bone_name]
                    next_edit_bone = None
                    next_bone_idx = idx + 1
                    if next_bone_idx < len(chain):
                        next_edit_bone = self.rig_data.edit_bones[chain[next_bone_idx]]
                    
                    fk_bone = self.rig_data.edit_bones.new(fk_control_name(bone_name))
                        
                    fk_bone.head = edit_bone.head

                    if next_edit_bone is None:
                        children = edit_bone.children
                        if is_hand_ik_source_name(bone_name):
                            # A first-person weapon can be parented to the hand.
                            # Its origin must not determine the palm's direction.
                            children = [child for child in children if is_finger_ik_chain_source_name(child.name)]

                        if children:
                            avg = Vector((0.0, 0.0, 0.0))
                            for child in children:
                                avg += child.head
                            fk_bone.tail = avg / len(children)

                        elif is_hand_ik_source_name(bone_name) or is_hoof_ik_endpoint(edit_bone):
                            fk_bone.tail = edit_bone.tail
                        else:
                            fk_bone.tail = predict_tail_from_previous(previous_fk_bone, edit_bone)
                            if fk_bone.length > previous_fk_bone.length:
                                fk_bone.length = previous_fk_bone.length
                    else:
                        fk_bone.tail = next_edit_bone.head

                    if bone_name_matches_suffix(edit_bone.name, "head"):
                        point_bone_tail_global_up(fk_bone, edit_bone.length)

                    align_edit_bone_roll_to_source(fk_bone, edit_bone)

                    if previous_fk_bone is None:
                        fk_bone.parent = edit_bone.parent
                    else:
                        fk_bone.parent = previous_fk_bone
                        # Preserve translation freedom in the source chain.
                        fk_bone.use_connect = edit_bone.use_connect and not is_hoof_ik_endpoint(edit_bone)
                        
                    deform_fk_mapping[edit_bone.name] = fk_bone.name
                    fk_bone_names.append(fk_bone.name)
                    if is_ik_endpoint_fk_name(fk_bone.name) and (generate_new_finger_ik_controls or not is_finger_ik_source_name(fk_bone.name)):
                        fk_bones_for_ik.append(fk_bone)
                    previous_fk_bone = fk_bone

            torso_fk_bone_names = {}
            for edit_bone in list(self.rig_data.edit_bones):
                if edit_bone.name in deform_fk_mapping or not is_torso_deform_bone_name(edit_bone.name):
                    continue

                torso_fk_name = fk_control_name(edit_bone.name)
                if self.rig_data.edit_bones.get(torso_fk_name) is not None:
                    continue

                fk_bone = self.rig_data.edit_bones.new(torso_fk_name)
                fk_bone.matrix = edit_bone.matrix.copy()
                fk_bone.length = max(edit_bone.length, 0.01)
                align_edit_bone_roll_to_source(fk_bone, edit_bone)
                fk_bone.use_connect = False

                deform_fk_mapping[edit_bone.name] = fk_bone.name
                fk_bone_names.append(fk_bone.name)
                torso_fk_bone_names[edit_bone.name] = fk_bone.name

            for deform_name, fk_bone_name in torso_fk_bone_names.items():
                edit_bone = self.rig_data.edit_bones.get(deform_name)
                fk_bone = self.rig_data.edit_bones.get(fk_bone_name)
                if edit_bone is None or fk_bone is None:
                    continue

                parent_fk_name = deform_fk_mapping.get(edit_bone.parent.name) if edit_bone.parent is not None else None
                parent_fk = self.rig_data.edit_bones.get(parent_fk_name) if parent_fk_name is not None else None
                fk_bone.parent = parent_fk or edit_bone.parent

            if not fk_bone_names and not face_controls:
                bpy.ops.object.mode_set(mode='OBJECT', toggle=False)
                self.rig_pose = self.rig_ob.pose
                self.build_extra_control_bones(deform_fk_mapping, constraints_only, reverse_controls)
                return
                    
            # IK
            if fk_bones_for_ik:
                settings_bone = ensure_settings_control_bone(self.rig_data.edit_bones, root, self.scale)
                settings_bone_name = settings_bone.name

            for fkb in fk_bones_for_ik:
                if fkb.parent is None or fkb.parent.parent is None:
                    continue
                ikb = self.rig_data.edit_bones.new(fkb.name.replace("FK_", "IK_"))
                ikb: bpy.types.EditBone
                copy_edit_bone_transform(ikb, fkb)
                ikb.parent = None

                if is_finger_ik_source_name(fkb.name):
                    copy_finger_ik_edit_bone_transform(ikb, fkb)
                    fk_ik_mapping[fkb.name] = ikb.name, None, 0.0
                    ik_bone_names.append(ikb.name)
                    continue

                pole_target = self.rig_data.edit_bones.new(ikb.name.replace("IK_", "PT_"))
                place_limb_pole(pole_target, fkb, root, reach_fp_ik_fix)
                pole_target.parent = None
                
                fk_ik_mapping[fkb.name] = ikb.name, pole_target.name, 0.0
                
                ik_bone_names.append(ikb.name)
                ik_bone_names.append(pole_target.name)

            ik_bone_names.extend(ensure_foot_roll_control_bones(
                self.rig_data.edit_bones,
                deform_fk_mapping,
                create_missing=generate_new_foot_roll_controls,
                contacts=foot_contacts,
            ))

            align_x_mirror_control_bone_rolls(self.rig_data.edit_bones, (*fk_bone_names, *ik_bone_names))
            update_ik_pole_angles(self.rig_data.edit_bones, fk_ik_mapping)

            bpy.ops.object.mode_set(mode='OBJECT', toggle=False)
            
            for b in self.rig_data.bones:
                if b.name in fk_bone_names or b.name in ik_bone_names or b.name == settings_bone_name:
                    b.use_deform = False
                
        if reverse_controls:
            self.rig_ob.nwo.invert_control_rig = True
        else:
            self.rig_ob.nwo.invert_control_rig = False

        min_size, max_size = stable_armature_rest_aabb(self.rig_ob)
        shape_scale = abs((max_size - min_size).length) * 0.1
        ik_shape = bpy.data.objects.get(ik_shape_name)
        if ik_shape is None:
            ik_shape_data = bpy.data.meshes.new(ik_shape_name)
            ik_shape_data.from_pydata(
                vertices=[Vector(co) for co in ik_shape_vert_coords],
                edges=ik_shape_edges,
                faces=[],
            )
            ik_shape = bpy.data.objects.new(ik_shape_name, ik_shape_data)
            ik_shape.nwo.export_this = False

        pole_shape = bpy.data.objects.get(pole_vector_shape_name)
        if pole_shape is None:
            pole_shape_data = bpy.data.meshes.new(pole_vector_shape_name)
            pole_shape_data.from_pydata(
                vertices=[Vector(co) for co in pole_vector_shape_vert_coords],
                edges=pole_vector_shape_edges,
                faces=[],
            )
            pole_shape = bpy.data.objects.new(pole_vector_shape_name, pole_shape_data)
            pole_shape.nwo.export_this = False

        fk_shape = get_or_create_fk_control_shape()
        fk_to_deform_mapping = {fk_name: deform_name for deform_name, fk_name in deform_fk_mapping.items()}
                
        for db_name, fkb_name in deform_fk_mapping.items():
            fkb = self.rig_pose.bones[fkb_name]
            db = self.rig_pose.bones[db_name]
            self.bones_with_fk_controllers.add(db_name)
            clear_copy_transforms(fkb)
            clear_copy_transforms(db)
            if reverse_controls:
                con = cast(bpy.types.Constraint, fkb.constraints.new('COPY_TRANSFORMS'))
                con.target = self.rig_ob
                con.subtarget = db_name
            else:
                con = cast(bpy.types.Constraint, db.constraints.new('COPY_TRANSFORMS'))
                con.target = self.rig_ob
                con.subtarget = fkb_name
                
            con.target_space = 'LOCAL_OWNER_ORIENT'
            con.owner_space = 'LOCAL'

        self.build_extra_control_bones(deform_fk_mapping, constraints_only, reverse_controls)

        apply_fk_control_shapes(self.rig_pose, fk_bone_names, fk_shape)
        apply_torso_control_shapes(self.rig_pose, deform_fk_mapping, shape_scale)

        settings_pb = self.rig_pose.bones.get(settings_control_name)
        if settings_pb is not None:
            apply_settings_control_shape(settings_pb, get_or_create_shape(settings_shape_name, settings_shape_vert_coords, settings_shape_edges))
            ensure_ik_control_props(settings_pb, fk_ik_mapping, self.rig_pose)

        root_control = self.rig_pose.bones[0] if len(self.rig_pose.bones) else None
        gun_control = self.rig_pose.bones.get(gun_control_name)
        hand_gun_description = f"Whether hand controls ignore {gun_control_name}"
            
        for fkb_name, (ikb_name, pt_name, angle) in fk_ik_mapping.items():
            fkb = self.rig_pose.bones[fkb_name]
            ikb = self.rig_pose.bones[ikb_name]
            ptb = self.rig_pose.bones.get(pt_name) if pt_name is not None else None
            foot_rollb = self.rig_pose.bones.get(foot_roll_control_bone_name(fkb_name)) if is_foot_roll_source_name(fkb_name) else None
            foot_roll_target = self.rig_pose.bones.get(foot_roll_target_bone_name(fkb_name)) if foot_rollb else None
            ik_target_name = foot_roll_target.name if foot_roll_target is not None else ikb_name
            
            fkb.color.palette = 'THEME07'
            ikb.color.palette = 'THEME01'
            if ptb is not None:
                ptb.color.palette = 'THEME01'

            is_finger_ik = is_finger_ik_source_name(fkb_name)
            if is_finger_ik:
                configure_finger_ik_limits(fkb)
                setup_finger_curl_constraints(fkb, self.rig_ob, settings_pb, not reverse_controls)

            source_deform_name = fk_to_deform_mapping.get(fkb_name)
            source_deform = self.rig_pose.bones.get(source_deform_name) if source_deform_name is not None else None
            ikb.custom_shape = ik_shape
            ikb.custom_shape_wire_width = 2.5
            ikb.custom_shape_rotation_euler = ik_shape_rotation_for_source(ikb, source_deform or fkb)

            if foot_rollb is not None:
                configure_foot_roll(self.rig_ob, fkb_name)

            if ptb is not None:
                ptb.custom_shape = pole_shape
                ptb.custom_shape_translation = Vector((0.0, 0.0, 0.0))
                ptb.custom_shape_rotation_euler = Vector((0.0, 0.0, 0.0))

            clear_ik_inversion_constraints(ikb, self.rig_ob)
            ik_target_specs = []
            pole_target_specs = []
            if reverse_controls:
                if source_deform_name is not None:
                    add_ik_inversion_constraints(ikb, self.rig_ob, source_deform_name)
                if ptb is not None:
                    pole_target_specs.append(armature_target_spec(ikb_name))
            elif settings_pb is not None:
                if is_finger_ik:
                    hand_target_name = finger_ik_hand_follow_target_name(fkb_name, self.rig_pose)
                    if hand_target_name is not None:
                        ik_target_specs.append(armature_target_spec(
                            hand_target_name,
                            finger_ik_hand_follow_property_name(fkb_name),
                            f"Whether {ikb_name} follows {hand_target_name}",
                        ))
                else:
                    prop_name = ik_root_ignore_property_name(fkb_name)
                    if root_control is not None:
                        ik_target_specs.append(armature_target_spec(
                            root_control.name,
                            prop_name,
                            "Whether the limb IK controls ignore the root bone",
                            invert=True,
                        ))

                    if ptb is not None:
                        pole_target_specs.append(armature_target_spec(
                            ikb_name,
                            pole_target_follow_ik_property_name(fkb_name),
                            f"Whether {pt_name} follows {ikb_name}",
                        ))
                        if root_control is not None:
                            pole_target_specs.append(armature_target_spec(
                                root_control.name,
                                prop_name,
                                "Whether the limb IK controls ignore the root bone",
                                invert=True,
                            ))

                    if gun_control is not None and is_hand_ik_source_name(fkb_name):
                        ik_target_specs.append(armature_target_spec(
                            gun_control_name,
                            hands_ignore_gun_prop_name,
                            hand_gun_description,
                            invert=True,
                        ))

            set_foundry_armature_constraint_targets(ikb, self.rig_ob, ik_target_specs)
            if ptb is not None:
                set_foundry_armature_constraint_targets(
                    ptb,
                    self.rig_ob,
                    pole_target_specs,
                    use_current_location=reverse_controls,
                )
            
            clear_matching_constraints(
                fkb,
                ik_constraint_name,
                'IK',
                self.rig_ob,
                ikb_name,
            )
            if not reverse_controls:
                con = cast(bpy.types.Constraint, fkb.constraints.new('IK'))
                con.name = ik_constraint_name
                con.target = self.rig_ob
                con.subtarget = ik_target_name
                con.chain_count = fk_ik_chain_count(fkb)
                con.use_tail = is_finger_ik
                if is_foot_roll_source_name(fkb_name):
                    # An unreachable foot target must stop at the leg's reach,
                    # even if an existing rig has nonzero bone IK stretch.
                    con.use_stretch = False

                if ptb is not None:
                    con.pole_target = self.rig_ob
                    con.pole_subtarget = pt_name
                    con.pole_angle = angle
                con.influence = 0.0
                if settings_pb is not None:
                    add_ik_control_prop_driver(con, self.rig_ob, ik_blend_property_name(fkb_name))

            # Attach a disconnected hoof to the cannon bone, including when the
            # target is beyond the leg's reach.
            clear_matching_constraints(fkb, ik_copy_location_constraint_name, 'COPY_LOCATION', self.rig_ob)
            if not reverse_controls and is_hoof_ik_endpoint(fkb):
                con = cast(bpy.types.Constraint, fkb.constraints.new('COPY_LOCATION'))
                con.name = ik_copy_location_constraint_name
                con.target, con.subtarget = self.rig_ob, fkb.parent.name
                con.head_tail = 1.0
                con.target_space = con.owner_space = 'POSE'
                con.influence = 0.0
                if settings_pb is not None:
                    add_ik_control_prop_driver(con, self.rig_ob, ik_blend_property_name(fkb_name))

            clear_matching_constraints(
                fkb,
                ik_copy_rotation_constraint_name,
                'COPY_ROTATION',
                self.rig_ob,
                ikb_name,
            )
            if not reverse_controls and not is_finger_ik:
                con = cast(bpy.types.Constraint, fkb.constraints.new('COPY_ROTATION'))
                con.name = ik_copy_rotation_constraint_name
                con.target = self.rig_ob
                con.subtarget = ik_target_name
                con.influence = 0.0
                if settings_pb is not None:
                    add_ik_control_prop_driver(con, self.rig_ob, ik_blend_property_name(fkb_name))

        fit_control_shapes_to_mesh(self.rig_ob, deform_fk_mapping, fk_ik_mapping)
        from .enhancements import configure_animator_controls, record_generated_rest
        configure_animator_controls(self.rig_ob, fk_to_deform_mapping, inverted=reverse_controls)
        record_generated_rest(self.rig_ob)

def clear_ik_inversion_constraints(ikb: bpy.types.PoseBone, rig_ob: bpy.types.Object):
    clear_matching_constraints(ikb, ik_child_of_constraint_name, 'CHILD_OF', rig_ob)
    clear_matching_constraints(ikb, ik_copy_location_constraint_name, 'COPY_LOCATION', rig_ob)
    clear_matching_constraints(ikb, ik_copy_rotation_constraint_name, 'COPY_ROTATION', rig_ob)

def add_ik_inversion_constraints(ikb: bpy.types.PoseBone, rig_ob: bpy.types.Object, source_deform_name: str):
    con = cast(bpy.types.Constraint, ikb.constraints.new('COPY_LOCATION'))
    con.name = ik_copy_location_constraint_name
    con.target = rig_ob
    con.subtarget = source_deform_name
    con.use_x = True
    con.use_y = True
    con.use_z = True
    con.invert_x = False
    con.invert_y = False
    con.invert_z = False
    con.use_offset = False
    con.target_space = 'WORLD'
    con.owner_space = 'WORLD'
    con.influence = 1.0

    con = cast(bpy.types.Constraint, ikb.constraints.new('COPY_ROTATION'))
    con.name = ik_copy_rotation_constraint_name
    con.target = rig_ob
    con.subtarget = source_deform_name
    con.use_x = True
    con.use_y = True
    con.use_z = True
    con.invert_x = False
    con.invert_y = False
    con.invert_z = False
    con.mix_mode = 'REPLACE'
    con.target_space = 'LOCAL_OWNER_ORIENT'
    con.owner_space = 'LOCAL'
    con.influence = 1.0

def control_rig_build_in_rest_position(method):
    def wrapped(self, *args, **kwargs):
        arm = getattr(self, "rig_ob", None)
        if arm is None or arm.type != 'ARMATURE':
            return method(self, *args, **kwargs)

        original_pose_position = arm.data.pose_position
        arm.data.pose_position = 'REST'
        try:
            bpy.context.view_layer.update()
        except RuntimeError:
            pass

        try:
            return method(self, *args, **kwargs)
        finally:
            if arm.name in bpy.data.objects:
                arm.data.pose_position = original_pose_position
                try:
                    bpy.context.view_layer.update()
                except RuntimeError:
                    pass

    return wrapped

HaloRig.build_and_apply_control_shapes = control_rig_build_in_rest_position(HaloRig.build_and_apply_control_shapes)
HaloRig.build_fk_ik_rig = control_rig_build_in_rest_position(HaloRig.build_fk_ik_rig)
HaloRig.apply_halo_bone_shape = control_rig_build_in_rest_position(HaloRig.apply_halo_bone_shape)

def ensure_imported_control_shapes(armature: bpy.types.Object, pedestal: bpy.types.PoseBone | None = None, *, reach_fp_fix: bool | None = None):
    """Fill in missing pedestal and aim shapes without editing the rig."""
    if armature.pose is None:
        return
    if pedestal is None:
        pedestal = armature.pose.bones.get(armature.nwo.biped_controller_bone)
        if pedestal is not None:
            reach_fp_fix = False
        else:
            pedestal = utils.get_pose_bone(armature, pedestal_name)
    aim_control = armature.pose.bones.get(armature.nwo.control_aim)
    if aim_control is None:
        aim_control = utils.get_pose_bone(armature, aim_control_name)
    pitch = utils.get_pose_bone(armature, aim_pitch_name)
    yaw = utils.get_pose_bone(armature, aim_yaw_name)
    if not any(bone is not None and bone.custom_shape is None for bone in (pedestal, aim_control, pitch, yaw)):
        return

    if reach_fp_fix is None:
        reach_fp_fix = needs_reach_fp_ik_fix(armature.nwo.node_order_source)
    rig = HaloRig(has_pose_bones=True)
    rig.rig_ob = armature
    rig.build_and_apply_control_shapes(pedestal=pedestal, pitch=pitch, yaw=yaw, aim_control=aim_control,
                                       reach_fp_fix=reach_fp_fix, shapes_only=True)

def fk_ik_chain_count(fkb: bpy.types.PoseBone):
    if is_hoof_ik_endpoint(fkb):
        return 3
    if is_finger_ik_source_name(fkb.name):
        return max(len(finger_ik_chain_pose_bones(fkb)) - 1, 0)

    count = 0
    while fkb.parent is not None:
        parent = fkb.parent
        if parent.name.startswith("FK_"):
            count += 1
            fkb = parent
        else:
            break
        
    return count

def configure_finger_ik_limits(fkb: bpy.types.PoseBone):
    chain_bones = finger_ik_chain_pose_bones(fkb)

    for bone in chain_bones:
        for axis_name in ("x", "y", "z"):
            setattr(bone, f"lock_ik_{axis_name}", axis_name == "y")
            setattr(bone, f"use_ik_limit_{axis_name}", False)

def setup_finger_curl_constraints(
    fkb: bpy.types.PoseBone,
    rig_ob: bpy.types.Object,
    settings_bone: bpy.types.PoseBone | None,
    enabled: bool,
):
    chain_bones = finger_ik_chain_pose_bones(fkb)
    if len(chain_bones) < 2:
        return

    prop_name = finger_curl_property_name(fkb.name)
    bend_axis = finger_ik_chain_bend_axis(chain_bones)
    if settings_bone is not None:
        ensure_settings_float_prop(settings_bone, prop_name, f"How much rotations cascade through {finger_ik_control_property_name(fkb.name)}")

    for previous_bone, current_bone in zip(chain_bones, chain_bones[1:]):
        clear_named_constraints(current_bone, finger_curl_constraint_name, 'COPY_ROTATION')
        if not enabled or settings_bone is None:
            continue

        hinge_axis = finger_ik_hinge_axis(previous_bone, bend_axis)
        con = cast(bpy.types.Constraint, current_bone.constraints.new('COPY_ROTATION'))
        con.name = finger_curl_constraint_name
        con.target = rig_ob
        con.subtarget = previous_bone.name
        con.target_space = 'LOCAL_OWNER_ORIENT'
        con.owner_space = 'LOCAL'
        con.mix_mode = 'ADD'
        con.use_x = hinge_axis == "x"
        con.use_y = hinge_axis == "y"
        con.use_z = hinge_axis == "z"
        con.influence = 0.0
        add_settings_control_prop_driver(con, rig_ob, prop_name)

def clear_named_constraints(pbone: bpy.types.PoseBone, constraint_name: str, constraint_type: str):
    for con in reversed(pbone.constraints):
        name_matches = con.name == constraint_name or con.name.startswith(f"{constraint_name}.")
        if con.type == constraint_type and name_matches:
            pbone.constraints.remove(con)

def finger_ik_chain_pose_bones(fkb: bpy.types.PoseBone) -> list[bpy.types.PoseBone]:
    chain_bones = []
    current = fkb
    while current is not None and is_finger_ik_chain_source_name(current.name):
        chain_bones.append(current)
        current = current.parent

    chain_bones.reverse()
    return chain_bones

def finger_ik_chain_bend_axis(chain_bones: list[bpy.types.PoseBone]) -> Vector | None:
    if len(chain_bones) < 3:
        return None

    for root_bone, mid_bone, end_bone in zip(chain_bones, chain_bones[1:], chain_bones[2:]):
        root_to_mid = mid_bone.bone.head_local - root_bone.bone.head_local
        mid_to_end = end_bone.bone.head_local - mid_bone.bone.head_local
        bend_axis = root_to_mid.cross(mid_to_end)
        if bend_axis.length >= 1e-6:
            bend_axis.normalize()
            return bend_axis

    return None

def finger_ik_hinge_axis(pbone: bpy.types.PoseBone, bend_axis: Vector | None) -> str:
    if bend_axis is None:
        return "x"

    x_axis = bone_local_axis(pbone.bone, Vector((1.0, 0.0, 0.0)))
    z_axis = bone_local_axis(pbone.bone, Vector((0.0, 0.0, 1.0)))
    return "x" if abs(bend_axis.dot(x_axis)) >= abs(bend_axis.dot(z_axis)) else "z"

def finger_ik_hinge_limits(
    pbone: bpy.types.PoseBone,
    bend_axis: Vector | None,
    hinge_axis: str,
) -> tuple[float, float]:
    if bend_axis is None:
        return radians(-120.0), radians(120.0)

    local_axis = Vector((1.0, 0.0, 0.0)) if hinge_axis == "x" else Vector((0.0, 0.0, 1.0))
    hinge_vector = bone_local_axis(pbone.bone, local_axis)
    if bend_axis.dot(hinge_vector) >= 0.0:
        return radians(-10.0), radians(120.0)

    return radians(-120.0), radians(10.0)

def add_settings_control_prop_driver(driver_owner, rig_ob: bpy.types.Object, prop_name: str, multiplier=1.0, invert=False, data_path="influence"):
    try:
        driver_owner.driver_remove(data_path)
    except (TypeError, ValueError, RuntimeError):
        pass

    driver = driver_owner.driver_add(data_path).driver
    driver.type = 'SCRIPTED'

    control_var = driver.variables.new()
    control_var.name = "control_value"
    control_var.type = 'SINGLE_PROP'
    control_target = control_var.targets[0]
    control_target.id = rig_ob
    control_target.data_path = f'pose.bones["{settings_control_name}"]["{prop_name}"]'

    if invert:
        driver.expression = f"min(max(1 - control_value, 0.0), 1.0) * {multiplier:.6f}"
    else:
        driver.expression = f"min(max(control_value, 0.0), 1.0) * {multiplier:.6f}"

def add_ik_control_prop_driver(con: bpy.types.Constraint, rig_ob: bpy.types.Object, prop_name: str):
    add_settings_control_prop_driver(con, rig_ob, prop_name)

def armature_target_spec(subtarget: str, prop_name: str | None = None, description: str = "", invert=False, weight=1.0):
    return subtarget, prop_name, description, invert, weight

def set_foundry_armature_constraint_targets(
    pbone: bpy.types.PoseBone,
    rig_ob: bpy.types.Object,
    target_specs: list[tuple[str, str | None, str, bool, float]],
    use_current_location=False,
):
    clear_foundry_armature_constraints(pbone, rig_ob, {spec[0] for spec in target_specs})
    if not target_specs:
        return

    settings_bone = rig_ob.pose.bones.get(settings_control_name)
    con = cast(bpy.types.Constraint, pbone.constraints.new('ARMATURE'))
    con.name = foundry_armature_constraint_name
    con.influence = 1.0
    con.use_deform_preserve_volume = True
    con.use_current_location = use_current_location

    for subtarget, prop_name, description, invert, weight in target_specs:
        target = con.targets.new()
        target.target = rig_ob
        target.subtarget = subtarget
        target.weight = weight if prop_name is None or invert else 0.0
        if prop_name is not None and settings_bone is not None:
            # The control setup owns the property's default. Do not overwrite
            # it when installing the driver (some follow controls default on).
            if prop_name not in settings_bone:
                ensure_settings_bool_prop(settings_bone, prop_name, description)
            add_settings_control_prop_driver(target, rig_ob, prop_name, multiplier=weight, invert=invert, data_path="weight")

def clear_foundry_armature_constraints(
    pbone: bpy.types.PoseBone,
    rig_ob: bpy.types.Object,
    generated_subtargets: set[str],
):
    for con in reversed(pbone.constraints):
        name_matches = (
            con.name == foundry_armature_constraint_name
            or con.name.startswith(f"{foundry_armature_constraint_name}.")
            or con.name == root_child_of_constraint_name
            or con.name.startswith(f"{root_child_of_constraint_name}.")
            or con.name == look_child_of_constraint_name
            or con.name.startswith(f"{look_child_of_constraint_name}.")
        )
        target_matches = (
            con.type == 'CHILD_OF'
            and getattr(con, "target", None) == rig_ob
            and getattr(con, "subtarget", "") in generated_subtargets
        )
        if name_matches or target_matches:
            pbone.constraints.remove(con)

def add_root_child_of_constraint(pbone: bpy.types.PoseBone, rig_ob: bpy.types.Object, root_name: str, prop_name: str):
    settings_bone = rig_ob.pose.bones.get(settings_control_name)
    if settings_bone is not None:
        ensure_settings_bool_prop(
            settings_bone,
            prop_name,
            f"Whether {pbone.name} follows the root bone",
        )

    set_foundry_armature_constraint_targets(
        pbone,
        rig_ob,
        [
            armature_target_spec(
                root_name,
                prop_name,
                f"Whether {pbone.name} follows the root bone",
            ),
        ],
    )

def get_bone_collection(armature_data: bpy.types.Armature, name: str):
    collections_all = getattr(armature_data, "collections_all", None)
    if collections_all is not None:
        return collections_all.get(name)

    return armature_data.collections.get(name)

def ensure_top_level_bone_collection(armature_data: bpy.types.Armature, name: str):
    collection = get_bone_collection(armature_data, name)
    if collection is None:
        collection = armature_data.collections.new(name)
    else:
        collection.parent = None

    return collection

def unparent_legacy_bone_collection_groups(armature_data: bpy.types.Armature):
    for name in ("Deform Bones", "Deform"):
        collection = get_bone_collection(armature_data, name)
        if collection is None:
            continue

        for child in tuple(collection.children):
            child.parent = None

def clear_foundry_bone_collection_assignments(armature_data: bpy.types.Armature):
    collections = tuple(
        collection
        for collection in (get_bone_collection(armature_data, name) for name in foundry_bone_collection_names)
        if collection is not None
    )
    if not collections:
        return

    for bone in armature_data.bones:
        for collection in collections:
            collection.unassign(bone)

def remove_empty_bone_collection(armature_data: bpy.types.Armature, name: str):
    collection = get_bone_collection(armature_data, name)
    if collection is None or len(collection.children) or len(collection.bones):
        return

    collection.parent = None
    armature_data.collections.remove(collection)

def face_deform_bone_names(armature_data: bpy.types.Armature) -> set[str]:
    head_bone = find_deform_data_bone_by_suffix(armature_data, "head")
    if head_bone is None:
        return set()

    names = set()
    collect_deform_descendant_bone_names(head_bone, names)
    return names

def find_deform_data_bone_by_suffix(armature_data: bpy.types.Armature, suffix: str) -> bpy.types.Bone | None:
    for bone in armature_data.bones:
        if bone.use_deform and bone_name_matches_suffix(bone.name, suffix):
            return bone

def collect_deform_descendant_bone_names(bone: bpy.types.Bone, names: set[str]):
    for child in bone.children:
        if child.use_deform:
            names.add(child.name)
        collect_deform_descendant_bone_names(child, names)

def vertex_group_bounds_by_deform_bone(arm: bpy.types.Object, rig_pose: bpy.types.Pose, bone_names: set[str]) -> dict[str, tuple[Vector, Vector]]:
    frames = {
        name: (name, rig_pose.bones[name].bone.matrix_local, False)
        for name in bone_names if name in rig_pose.bones
    }
    return control_shape_mesh_bounds(arm, frames)

def visible_rig_meshes(arm: bpy.types.Object):
    """Only visible render geometry belonging to this rig contributes to shapes."""
    shape_objects = {pbone.custom_shape for pbone in arm.pose.bones if pbone.custom_shape is not None}
    for ob in bpy.context.view_layer.objects:
        if ob.type != 'MESH' or ob in shape_objects or not ob.visible_get():
            continue
        mesh_types = {
            getattr(getattr(owner, 'nwo', None), 'mesh_type', '')
            for owner in (ob, ob.data)
        }
        if mesh_types - {'', '_connected_geometry_mesh_type_default'}:
            continue
        deformers = {mod.object for mod in ob.modifiers if mod.type == 'ARMATURE' and mod.object is not None}
        if arm in deformers or (not deformers and (ob.parent == arm or ob.find_armature() == arm)):
            yield ob

def rig_mesh_vertices(arm: bpy.types.Object):
    """Yield evaluated rest geometry in armature object space; release temporary meshes."""
    depsgraph = bpy.context.evaluated_depsgraph_get()
    armature_inv = arm.matrix_world.inverted_safe()
    for ob in visible_rig_meshes(arm):
        evaluated = ob.evaluated_get(depsgraph)
        mesh = evaluated.to_mesh(preserve_all_data_layers=True, depsgraph=depsgraph)
        if mesh is None:
            continue
        try:
            yield ob, mesh.vertices, armature_inv @ evaluated.matrix_world
        finally:
            evaluated.to_mesh_clear()

def control_shape_mesh_bounds(arm: bpy.types.Object, frames: dict[str, tuple[str, Matrix, bool]], *, fit_pelvis=False) -> dict[str, tuple[Vector, Vector]]:
    """Measure weighted/rigid geometry directly in each control's rotated shape frame."""
    if not frames:
        return {}
    bone_targets = defaultdict(set)
    nearby_pelvis_targets = defaultdict(set)
    pelvis_bands = {}
    inverses = {}
    for name, (source_name, matrix, include_children) in frames.items():
        source = arm.data.bones.get(source_name)
        if source is None:
            continue
        inverses[name] = matrix.inverted_safe()
        bone_targets[source_name].add(name)
        if fit_pelvis and bone_name_matches_suffix(source_name, "pelvis"):
            # Some meshes weight only the seat to the pelvis. Include the lower
            # spine and upper legs around the hip joint, without following the limbs.
            neighbors = [
                child for child in source.children if child.use_deform
                and (is_spine_deform_bone_name(child.name)
                     or bone_name_matches_suffix(child.name, "thigh")
                     or bone_name_matches_suffix(child.name, "upper_leg"))
            ]
            half_height = max(((child.head_local - source.head_local).length for child in neighbors), default=0.0)
            if half_height > 1e-8:
                pelvis_bands[name] = source.head_local.z, half_height
                for child in neighbors:
                    nearby_pelvis_targets[child.name].add(name)
        if include_children:
            for child in source.children_recursive:
                if child.use_deform and (not is_hand_ik_source_name(source_name)
                        or is_finger_ik_chain_source_name(child.name)
                        or bone_name_matches_suffix(child.name, 'handguard')):
                    bone_targets[child.name].add(name)

    bone_names = {bone.name for bone in arm.data.bones if bone.use_deform} | set(bone_targets)
    lookup = deform_bone_vertex_group_lookup(bone_names)
    bounds = {}
    for ob, vertices, mesh_to_armature in rig_mesh_vertices(arm):
        group_bones = {
            group.index: deform_bone_name_from_vertex_group(group.name, bone_names, lookup)
            for group in ob.vertex_groups
        }
        rigid_bone = ob.parent_bone if ob.parent == arm and ob.parent_type == 'BONE' else None
        for vert in vertices:
            weights = [
                (group_bones[weight.group], weight.weight)
                for weight in vert.groups
                if group_bones.get(weight.group) is not None and weight.weight > 0.001
            ]
            if weights:
                # Include blended boundaries, but reject tiny stray influences on distant parts.
                threshold = max(weight for _, weight in weights) * 0.25
                influencing_bones = [bone_name for bone_name, weight in weights if weight >= threshold]
            elif rigid_bone is not None:
                influencing_bones = (rigid_bone,)
            else:
                continue

            targets = set()
            nearby = set()
            for bone_name in influencing_bones:
                targets.update(bone_targets.get(bone_name, ()))
                nearby.update(nearby_pelvis_targets.get(bone_name, ()))
            if not targets and not nearby:
                continue

            co = mesh_to_armature @ vert.co
            for name in nearby:
                height, half_height = pelvis_bands[name]
                if abs(co.z - height) <= half_height:
                    targets.add(name)
            for name in targets:
                update_bounds(bounds, name, inverses[name] @ co)
    return bounds

def deform_bone_vertex_group_lookup(bone_names: set[str]) -> dict[str, str]:
    aliases = defaultdict(set)
    for bone_name in bone_names:
        for alias in deform_bone_vertex_group_aliases(bone_name):
            aliases[alias].add(bone_name)

    return {
        alias: next(iter(matches))
        for alias, matches in aliases.items()
        if len(matches) == 1
    }

def deform_bone_vertex_group_aliases(name: str) -> set[str]:
    aliases = {name, name.casefold()}
    stripped = utils.remove_node_prefix(name)
    aliases.add(stripped)
    aliases.add(stripped.casefold())
    normalized = normalized_bone_name(name)
    aliases.add(normalized)
    aliases.add(normalized.casefold())
    return {alias for alias in aliases if alias}

def deform_bone_name_from_vertex_group(group_name: str, bone_names: set[str], lookup: dict[str, str]) -> str | None:
    if group_name in bone_names:
        return group_name

    for alias in deform_bone_vertex_group_aliases(group_name):
        bone_name = lookup.get(alias)
        if bone_name is not None:
            return bone_name

def update_bounds(bounds: dict[str, tuple[Vector, Vector]], bone_name: str, co: Vector):
    existing = bounds.get(bone_name)
    if existing is None:
        bounds[bone_name] = co.copy(), co.copy()
        return

    min_co, max_co = existing
    min_co.x = min(min_co.x, co.x)
    min_co.y = min(min_co.y, co.y)
    min_co.z = min(min_co.z, co.z)
    max_co.x = max(max_co.x, co.x)
    max_co.y = max(max_co.y, co.y)
    max_co.z = max(max_co.z, co.z)

def fallback_deform_shape_transform(pbone: bpy.types.PoseBone, rig_shape_scale: float) -> tuple[Vector, Vector]:
    bone_length = max(pbone.length, 0.01)
    cube_half_size = max(bone_length * 0.12, rig_shape_scale * 0.005, 0.005)
    return Vector.Fill(3, cube_half_size), Vector((0.0, 0.0, 0.0))

def deform_shape_transform_from_bounds(bounds: tuple[Vector, Vector], bone_length: float, fallback_scale: Vector, fallback_translation: Vector) -> tuple[Vector, Vector]:
    min_co, max_co = bounds
    dimensions = max_co - min_co
    if max(dimensions.x, dimensions.y, dimensions.z) < 1e-6:
        return fallback_scale, fallback_translation

    half_extents = dimensions * 0.55
    largest_extent = max(half_extents.x, half_extents.y, half_extents.z)
    min_half_extent = max(largest_extent * 0.08, bone_length * 0.025, 0.005)
    half_extents.x = max(half_extents.x, min_half_extent)
    half_extents.y = max(half_extents.y, min_half_extent)
    half_extents.z = max(half_extents.z, min_half_extent)

    return half_extents, (min_co + max_co) * 0.5

def is_foundry_deform_custom_shape(shape: bpy.types.Object) -> bool:
    names = {shape.name}
    if shape.data is not None:
        names.add(shape.data.name)

    for name in names:
        if name == deform_shape_name or name.startswith(f"{deform_shape_name}."):
            return True
        if name == "halo_deform_bone_shape" or name.startswith("halo_deform_bone_shape."):
            return True

    return False

def stable_armature_rest_aabb(arm: bpy.types.Object) -> tuple[Vector, Vector]:
    """Local visible-mesh bounds, with a rest-skeleton fallback for meshless rigs.

    Custom shapes use armature object units. Export/game-unit conversions and the
    object's world scale must not be applied again to these dimensions.
    """
    bounds = {}
    for _, vertices, matrix in rig_mesh_vertices(arm):
        for vert in vertices:
            update_bounds(bounds, 'rig', matrix @ vert.co)
    if 'rig' in bounds:
        return bounds['rig']

    coords = []
    for bone in arm.data.bones:
        if is_control_bone_name(bone.name) or not bone.use_deform:
            continue

        coords.append(bone.head_local)
        coords.append(bone.tail_local)

    if not coords:
        return Vector((0.0, 0.0, 0.0)), Vector((1.0, 1.0, 1.0))

    min_co = Vector((
        min(co.x for co in coords),
        min(co.y for co in coords),
        min(co.z for co in coords),
    ))
    max_co = Vector((
        max(co.x for co in coords),
        max(co.y for co in coords),
        max(co.z for co in coords),
    ))
    return min_co, max_co


def predict_tail_from_previous(previous_fk_bone, current_edit_bone):
    if previous_fk_bone is None:
        return current_edit_bone.tail.copy()

    direction = previous_fk_bone.tail - previous_fk_bone.head
    prev_len = direction.length

    if prev_len < 1e-6:
        return current_edit_bone.tail.copy()

    direction.normalize()

    return current_edit_bone.head + direction

def point_bone_tail_global_up(edit_bone: bpy.types.EditBone, length: float | None = None):
    length = edit_bone.length if length is None else length
    edit_bone.tail = edit_bone.head + Vector((0.0, 0.0, max(length, 0.01)))
    edit_bone.roll = 0.0

def align_edit_bone_roll_to_source(target_bone: bpy.types.EditBone, source_bone: bpy.types.EditBone):
    target_y = target_bone.y_axis.copy()
    if target_y.length < 1e-6:
        target_bone.roll = source_bone.roll
        return

    target_y.normalize()
    source_axis = source_bone.z_axis.copy()
    roll_axis = source_axis - target_y * source_axis.dot(target_y)

    if roll_axis.length < 1e-6:
        source_axis = source_bone.x_axis.copy()
        roll_axis = source_axis - target_y * source_axis.dot(target_y)

    if roll_axis.length < 1e-6:
        target_bone.roll = source_bone.roll
        return

    roll_axis.normalize()
    target_bone.align_roll(roll_axis)

def align_x_mirror_control_bone_rolls(edit_bones, bone_names):
    seen = set()
    for name in bone_names:
        bone = edit_bones.get(name)
        if bone is not None and bone.get('foundry_foot_roll'):
            # Roll axes are defined by the sole, with the same sign on both feet.
            continue
        if name in seen or not name.startswith(("FK_", "IK_")) or not name.endswith(".L"):
            continue

        mirror_name = f"{name[:-2]}.R"
        seen.add(name)
        seen.add(mirror_name)

        source_bone = edit_bones.get(name)
        mirror_bone = edit_bones.get(mirror_name)
        if source_bone is None or mirror_bone is None:
            continue

        align_edit_bone_roll_to_x_mirror(mirror_bone, source_bone)

    for name in bone_names:
        bone = edit_bones.get(name)
        if bone is not None and bone.get('foundry_foot_roll') == 'mechanism' and '_roll_target' in name:
            source = edit_bones.get(name.replace('_roll_target', ''))
            if source is not None:
                copy_edit_bone_transform(bone, source)

def align_edit_bone_roll_to_x_mirror(target_bone: bpy.types.EditBone, source_bone: bpy.types.EditBone):
    target_y = target_bone.y_axis.copy()
    if target_y.length < 1e-6:
        target_bone.roll = -source_bone.roll
        return

    target_y.normalize()
    for roll_axis in (x_mirrored_vector(source_bone.z_axis), -x_mirrored_vector(source_bone.x_axis)):
        roll_axis -= target_y * roll_axis.dot(target_y)
        if roll_axis.length < 1e-6:
            continue

        roll_axis.normalize()
        target_bone.align_roll(roll_axis)
        return

    target_bone.roll = -source_bone.roll

def x_mirrored_vector(vector: Vector) -> Vector:
    return Vector((-vector.x, vector.y, vector.z))

def calculate_pole_position(root_bone: bpy.types.EditBone, mid_bone: bpy.types.EditBone, end_bone: bpy.types.EditBone, distance_scale=1.25, *, behind=False):
    a = root_bone.head.copy()
    b = mid_bone.head.copy()
    c = end_bone.head.copy()

    ac = c - a
    if ac.length < 1e-6:
        return b.copy()

    ac_dir = ac.normalized()
    projection = a + ac_dir * ((b - a).dot(ac_dir))
    pole_dir = b - projection

    # Straight chains do not define a bend plane, so fall back to the joint axes.
    if pole_dir.length < 1e-6:
        pole_dir = mid_bone.x_axis.copy()
        if pole_dir.length < 1e-6:
            pole_dir = mid_bone.z_axis.copy()
        if pole_dir.length < 1e-6:
            pole_dir = Vector((0.0, 0.0, 1.0))

    pole_dir.normalize()
    dist = max((b - a).length, (c - b).length) * distance_scale
    return projection - pole_dir * dist if behind else b + pole_dir * dist

def calculate_lateral_pole_position(rig_root: bpy.types.EditBone, root_bone: bpy.types.EditBone, mid_bone: bpy.types.EditBone, end_bone: bpy.types.EditBone, distance_scale=1.25):
    chain_axis = end_bone.head - root_bone.head
    pole_dir = root_bone.head - rig_root.head

    if chain_axis.length >= 1e-6:
        chain_axis.normalize()
        pole_dir -= chain_axis * pole_dir.dot(chain_axis)

    if pole_dir.length < 1e-6:
        return calculate_pole_position(root_bone, mid_bone, end_bone, distance_scale)

    pole_dir.normalize()
    dist = max((mid_bone.head - root_bone.head).length, (end_bone.head - mid_bone.head).length) * distance_scale
    return mid_bone.head + pole_dir * dist

def _limb_pole_bones(end: bpy.types.EditBone):
    mid = end.parent.parent if is_hoof_ik_endpoint(end) else end.parent
    return mid.parent, mid

def place_limb_pole(pole: bpy.types.EditBone, end: bpy.types.EditBone, rig_root: bpy.types.EditBone, reach_fp_ik_fix: bool):
    root, mid = _limb_pole_bones(end)
    if rig_root is not None and reach_fp_ik_fix and "_hand." in end.name:
        pole.head = calculate_lateral_pole_position(rig_root, root, mid, end)
    else:
        pole.head = calculate_pole_position(root, mid, end, behind=is_hoof_ik_endpoint(end))
    pole.tail = pole.head + mid.y_axis.normalized() * max(mid.length * 0.35, 0.01)

def update_ik_pole_angles(edit_bones, fk_ik_mapping):
    # Mirroring control rolls can rotate a limb's local axes by 180 degrees.
    # Calibrate after that adjustment on both new builds and updates, or the
    # right elbow/knee can flip even though the IK target has not moved.
    for fk_name, (ik_name, pole_name, _) in fk_ik_mapping.items():
        if pole_name is None:
            continue
        end = edit_bones[fk_name]
        root, _ = _limb_pole_bones(end)
        angle = calculate_pole_angle(root, end, edit_bones[pole_name].head)
        fk_ik_mapping[fk_name] = ik_name, pole_name, angle


def calculate_pole_angle(root_bone: bpy.types.EditBone, end_bone: bpy.types.EditBone, pole_position: Vector, use_tail=False) -> float:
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
    reference_axis = root_bone.x_axis.normalized()

    return -atan2(
        root_axis.dot(reference_axis.cross(projected_pole_axis)),
        reference_axis.dot(projected_pole_axis),
    )

def is_descendant(bone: bpy.types.PoseBone, ancestor: bpy.types.PoseBone) -> bool:
    parent = bone.parent
    while parent:
        if parent == ancestor:
            return True
        parent = parent.parent
    return False

def clear_copy_transforms(pbone):
    for con in reversed(pbone.constraints):
        if con.type == 'COPY_TRANSFORMS':
            pbone.constraints.remove(con)

def get_or_create_shape(shape_name, vert_coords, edges):
    shape = bpy.data.objects.get(shape_name)
    if shape is None:
        shape_data = bpy.data.meshes.new(shape_name)
        shape_data.from_pydata(
            vertices=[Vector(co) for co in vert_coords],
            edges=edges,
            faces=[],
        )
        shape = bpy.data.objects.new(shape_name, shape_data)
        shape.nwo.export_this = False

    return shape

def get_or_create_fk_control_shape():
    shape = bpy.data.objects.get(fk_control_shape_name)
    if shape is None:
        verts, edges = fk_control_shape_data()
        shape_data = bpy.data.meshes.new(fk_control_shape_name)
        shape_data.from_pydata(verts, edges, [])
        shape = bpy.data.objects.new(fk_control_shape_name, shape_data)
        shape.nwo.export_this = False

    return shape

def fk_control_shape_data(segments=32, radius=0.45):
    verts = []
    edges = []

    # for plane in ("xy", "xz", "yz"):
    for plane in ("xz",):
        start = len(verts)
        for idx in range(segments):
            angle = tau * idx / segments
            a = cos(angle) * radius
            b = sin(angle) * radius
            if plane == "xy":
                verts.append((a, b, 0.0))
            elif plane == "xz":
                verts.append((a, 0.0, b))
            else:
                verts.append((0.0, a, b))

        for idx in range(segments):
            edges.append([start + idx, start + ((idx + 1) % segments)])

    return verts, edges

def apply_fk_control_shapes(rig_pose: bpy.types.Pose, fk_bone_names: list[str], shape: bpy.types.Object):
    for name in dict.fromkeys(fk_bone_names):
        if not is_fk_control_bone(name):
            continue

        pbone = rig_pose.bones.get(name)
        if pbone is None:
            continue

        pbone.color.palette = 'THEME07'
        pbone.custom_shape = shape
        pbone.custom_shape_wire_width = 2.0
        source_name = name[3:] if name.startswith("FK_") else name
        shape_scale = 2.2 if is_hand_ik_source_name(source_name) else 1.0
        pbone.custom_shape_scale_xyz = Vector.Fill(3, shape_scale)
        pbone.custom_shape_translation = Vector((0.0, pbone.length * 0.5, 0.0))
        pbone.custom_shape_rotation_euler = Vector((0.0, 0.0, 0.0))
        pbone.use_custom_shape_bone_size = True

def apply_torso_control_shapes(rig_pose: bpy.types.Pose, deform_fk_mapping: dict[str, str], shape_scale: float):
    pelvis_shape = None
    torso_shape = None
    if shape_scale <= 0:
        shape_scale = 1.0

    pelvis_shape_rotation = Vector((radians(90), 0, radians(180)))
    spine_shape_rotation = Vector((radians(90), radians(90), 0))

    for deform_name, fk_name in deform_fk_mapping.items():
        pbone = rig_pose.bones.get(fk_name)
        if pbone is None:
            continue

        if bone_name_matches_suffix(deform_name, "pelvis"):
            if pelvis_shape is None:
                pelvis_shape = get_or_create_shape(pelvis_shape_name, pelvis_shape_vert_coords, pelvis_shape_edges)

            apply_control_shape(pbone, pelvis_shape, shape_scale * 2.0, 'THEME07', pelvis_shape_rotation)
        elif is_spine_deform_bone_name(deform_name):
            if torso_shape is None:
                torso_shape = get_or_create_shape(torso_shape_name, torso_shape_vert_coords, torso_shape_edges)

            apply_control_shape(pbone, torso_shape, shape_scale * 1.5, 'THEME07', spine_shape_rotation)

def apply_settings_control_shape(pbone: bpy.types.PoseBone, shape: bpy.types.Object):
    pbone.color.palette = 'THEME01'
    pbone.custom_shape = shape
    pbone.custom_shape_scale_xyz = Vector.Fill(3, 1.0)
    pbone.custom_shape_rotation_euler = Vector((0.0, 0.0, radians(90)))
    pbone.use_custom_shape_bone_size = True

def apply_control_shape(pbone: bpy.types.PoseBone, shape: bpy.types.Object, scale: float, palette='THEME04', rotation=Vector((0.0, 0.0, 0.0)), translation= Vector((0.0, 0.0, 0.0)), use_bone_size=False):
    pbone.color.palette = palette
    pbone.custom_shape = shape
    pbone.custom_shape_scale_xyz = Vector.Fill(3, scale)
    pbone.custom_shape_translation = translation
    pbone.custom_shape_rotation_euler = rotation
    pbone.use_custom_shape_bone_size = use_bone_size

def fit_shape_to_bounds(pbone: bpy.types.PoseBone, bounds: tuple[Vector, Vector], *, floor=False, padding=1.1):
    """Fit a shared shape without editing its mesh or multiplying by bone length.

    Bounds are measured in the shape's rotated axes. Translation, however, is
    expressed in bone axes, so rotate the fitted center back into that frame.
    """
    coords = [vert.co for vert in pbone.custom_shape.data.vertices]
    native_min = Vector(tuple(min(co[i] for co in coords) for i in range(3)))
    native_max = Vector(tuple(max(co[i] for co in coords) for i in range(3)))
    native_size = native_max - native_min
    native_center = (native_min + native_max) * 0.5
    minimum, maximum = bounds
    size = maximum - minimum
    min_size = max(size) * 0.05
    scale = Vector((1.0, 1.0, 1.0))
    for i in range(3):
        if native_size[i] > max(native_size) * 1e-5:
            scale[i] = max(size[i], min_size) * padding / native_size[i]
    center = (minimum + maximum) * 0.5
    if floor:
        center.z = minimum.z - max(size.x, size.y) * 0.025
    translation = center - Vector(tuple(native_center[i] * scale[i] for i in range(3)))
    pbone.custom_shape_scale_xyz = scale
    pbone.custom_shape_translation = Euler(pbone.custom_shape_rotation_euler).to_matrix() @ translation
    pbone.use_custom_shape_bone_size = False
    pbone.custom_shape_transform = None

def root_control_shape_transform(arm: bpy.types.Object, pedestal: bpy.types.PoseBone | None = None, reach_fp_fix=False, *, fallback_scale=1.0) -> tuple[float, Vector]:
    """Derive a shared footprint-based multiplier for pedestal and aim shapes.

    The pedestal template's circular portion has unit radius; its arrow extends
    beyond that circle. Size the circle to 1.5 times the largest mesh half-extent
    in its display plane, rather than fitting the arrow or using character height.
    """
    rotation = Euler((radians(-90) if reach_fp_fix else 0.0, 0.0, 0.0)).to_matrix()
    frame = (pedestal.bone.matrix_local if pedestal is not None else Matrix.Identity(4)) @ rotation.to_4x4()
    inverse = frame.inverted_safe()
    bounds = {}
    for _, vertices, matrix in rig_mesh_vertices(arm):
        for vert in vertices:
            update_bounds(bounds, 'root', inverse @ matrix @ vert.co)
    if 'root' not in bounds:
        for bone in arm.data.bones:
            # Root and aim tails describe controls, not the character's footprint.
            # A newly created rig has only these bones and must stay at its origin.
            if bone.use_deform and not is_control_bone_name(bone.name) and utils.remove_node_prefix(bone.name).lower() not in special_bones:
                update_bounds(bounds, 'root', inverse @ bone.head_local)
                update_bounds(bounds, 'root', inverse @ bone.tail_local)
    if 'root' not in bounds:
        return fallback_scale, Vector((0.0, 0.0, 0.0))

    minimum, maximum = bounds['root']
    size = maximum - minimum
    radius = max(size.x, size.y) * 0.5
    if radius <= 1e-8:
        radius = max(size.length, pedestal.bone.length if pedestal is not None else 1.0) * 0.5
    center = (minimum + maximum) * 0.5
    center.z = minimum.z - radius * 0.05
    return radius * 1.5, rotation @ center

def fit_control_shapes_to_mesh(arm: bpy.types.Object, deform_fk_mapping: dict[str, str], fk_ik_mapping: dict):
    frames = {}
    floor_controls = set()
    pole_sources = {}
    for source_name, fk_name in deform_fk_mapping.items():
        include_children = is_hand_ik_source_name(fk_name) or is_foot_ik_source_name(fk_name)
        names = [fk_name]
        if fk_name in fk_ik_mapping:
            ik_name, pole_name, _ = fk_ik_mapping[fk_name]
            names.append(ik_name)
            if is_foot_ik_source_name(ik_name):
                floor_controls.add(ik_name)
            if pole_name is not None:
                pole_sources[pole_name] = ik_name
        for name in names:
            pbone = arm.pose.bones.get(name)
            if pbone is None or pbone.custom_shape is None:
                continue
            frame = pbone.bone.matrix_local @ Euler(pbone.custom_shape_rotation_euler).to_matrix().to_4x4()
            frames[name] = source_name, frame, include_children

    bounds = control_shape_mesh_bounds(arm, frames, fit_pelvis=True)
    rig_min, rig_max = stable_armature_rest_aabb(arm)
    rig_size = (rig_max - rig_min).length
    for name, (source_name, _, _) in frames.items():
        pbone = arm.pose.bones[name]
        shape_bounds = bounds.get(name)
        if shape_bounds is None or max(shape_bounds[1] - shape_bounds[0]) <= 1e-8:
            # Meshless/unweighted endpoints still get a useful, unit-independent shape.
            length = max(arm.data.bones[source_name].length, rig_size * 0.015)
            shape_bounds = Vector((-0.4, -0.2, -0.4)) * length, Vector((0.4, 0.8, 0.4)) * length
        fit_shape_to_bounds(pbone, shape_bounds, floor=name in floor_controls)

    for name, source_name in pole_sources.items():
        pbone = arm.pose.bones.get(name)
        if pbone is None or pbone.custom_shape is None or source_name not in frames:
            continue
        endpoint_bounds = bounds.get(source_name)
        if endpoint_bounds is not None and max(endpoint_bounds[1] - endpoint_bounds[0]) > 1e-8:
            radius = max(endpoint_bounds[1] - endpoint_bounds[0]) * 0.16
        else:
            source = arm.data.bones[frames[source_name][0]]
            radius = max(source.length * 0.12, rig_size * 0.005)
        pbone.custom_shape_scale_xyz = Vector.Fill(3, radius)
        pbone.custom_shape_translation = Vector((0.0, 0.0, 0.0))
        pbone.use_custom_shape_bone_size = False
        pbone.custom_shape_transform = None

def ik_shape_rotation_for_source(ik_bone: bpy.types.PoseBone, source_bone: bpy.types.PoseBone) -> Vector:
    if is_foot_ik_source_name(ik_bone.name):
        return flat_foot_ik_shape_rotation(ik_bone.bone, source_bone.bone)

    roll = roll_angle_between_bone_planes(ik_bone.bone, source_bone.bone)
    return Vector((0.0, roll, 0.0))

def is_ik_endpoint_fk_name(name: str) -> bool:
    if not is_fk_control_bone(name):
        return False

    source_name = name[3:]
    return any(bone_name_matches_suffix(source_name, suffix) for suffix in ik_endpoint_bone_suffixes)

def flat_foot_ik_shape_rotation(ik_bone: bpy.types.Bone, source_bone: bpy.types.Bone) -> Vector:
    up = Vector((0.0, 0.0, 1.0))
    forward = projected_axis(bone_local_axis(source_bone, Vector((0.0, 1.0, 0.0))), up)
    if forward is None:
        forward = projected_axis(bone_local_axis(ik_bone, Vector((0.0, 1.0, 0.0))), up)
    if forward is None:
        forward = Vector((0.0, 1.0, 0.0))

    forward.normalize()
    side = forward.cross(up)
    if side.length < 1e-6:
        side = Vector((1.0, 0.0, 0.0))
    side.normalize()
    forward = up.cross(side)
    forward.normalize()

    desired_shape_orientation = Matrix((side, forward, up)).transposed()
    shape_rotation = ik_bone.matrix_local.to_3x3().inverted_safe() @ desired_shape_orientation
    return Vector(shape_rotation.to_euler())

def is_foot_ik_source_name(name: str) -> bool:
    if name.startswith(("FK_", "IK_", "PT_")):
        name = name[3:]

    return any(bone_name_matches_suffix(name, suffix) for suffix in (*hoof_bone_suffixes, "tarsus", "toe_atr_u"))

def is_hand_ik_source_name(name: str) -> bool:
    if name.startswith(("FK_", "IK_", "PT_")):
        name = name[3:]

    return any(bone_name_matches_suffix(name, suffix) for suffix in hand_ik_source_bone_suffixes)

def is_foot_roll_source_name(name: str) -> bool:
    if name.startswith(("FK_", "IK_", "PT_")):
        name = name[3:]
    elif name.startswith("CTRL_"):
        name = name[5:]

    return any(bone_name_matches_suffix(name, suffix) for suffix in (*hoof_bone_suffixes, "tarsus"))

def is_hoof_ik_endpoint(bone: bpy.types.Bone | bpy.types.EditBone | bpy.types.PoseBone) -> bool:
    hock = bone.parent
    return (is_foot_roll_source_name(bone.name) and hock is not None
            and any(bone_name_matches_suffix(hock.name.removeprefix("FK_"), suffix) for suffix in hock_bone_suffixes)
            and hock.parent is not None and hock.parent.parent is not None)

def is_finger_ik_source_name(name: str) -> bool:
    if name.startswith(("FK_", "IK_", "PT_")):
        name = name[3:]

    return any(bone_name_matches_suffix(name, suffix) for suffix in finger_ik_endpoint_bone_suffixes)

def is_finger_ik_chain_source_name(name: str) -> bool:
    if name.startswith(("FK_", "IK_", "PT_")):
        name = name[3:]

    return any(bone_name_matches_suffix(name, suffix) for suffix in finger_ik_chain_bone_suffixes)

def roll_angle_between_bone_planes(owner_bone: bpy.types.Bone, source_bone: bpy.types.Bone) -> float:
    owner_y = bone_local_axis(owner_bone, Vector((0.0, 1.0, 0.0)))
    owner_z = bone_local_axis(owner_bone, Vector((0.0, 0.0, 1.0)))
    source_z = bone_local_axis(source_bone, Vector((0.0, 0.0, 1.0)))
    target_z = projected_axis(source_z, owner_y)

    if target_z is None:
        source_x = bone_local_axis(source_bone, Vector((1.0, 0.0, 0.0)))
        target_z = projected_axis(source_x, owner_y)

    current_z = projected_axis(owner_z, owner_y)
    if current_z is None or target_z is None:
        return 0.0

    return atan2(current_z.cross(target_z).dot(owner_y), current_z.dot(target_z))

def bone_local_axis(bone: bpy.types.Bone, axis: Vector) -> Vector:
    result = bone.matrix_local.to_3x3() @ axis
    if result.length < 1e-6:
        return axis.copy()

    result.normalize()
    return result

def projected_axis(axis: Vector, normal: Vector) -> Vector | None:
    projected = axis - normal * axis.dot(normal)
    if projected.length < 1e-6:
        return None

    projected.normalize()
    return projected

def clear_neck_assist_constraints(head_driver: bpy.types.PoseBone):
    if not is_fk_control_bone(head_driver.name):
        return

    neck_bone = head_driver.parent
    while neck_bone is not None and is_neck_control_bone_name(neck_bone.name):
        for con in reversed(neck_bone.constraints):
            if con.name == neck_assist_constraint_name or con.name.startswith(f"{neck_assist_constraint_name}."):
                neck_bone.constraints.remove(con)
        neck_bone = neck_bone.parent

def ensure_control_bone(edit_bones, name: str) -> bpy.types.EditBone:
    bone = edit_bones.get(name)
    if bone is None:
        bone = edit_bones.new(name)

    bone.use_deform = False
    bone.use_connect = False
    return bone

def copy_edit_bone_transform(target: bpy.types.EditBone, source: bpy.types.EditBone):
    target.head = source.head.copy()
    target.tail = source.tail.copy()
    target.roll = source.roll

def copy_finger_ik_edit_bone_transform(target: bpy.types.EditBone, source: bpy.types.EditBone):
    direction = source.y_axis.copy()
    if direction.length < 1e-6:
        direction = source.tail - source.head
    if direction.length < 1e-6:
        direction = Vector((0.0, 1.0, 0.0))
    direction.normalize()

    target.head = source.tail.copy()
    target.tail = target.head + direction * max(source.length * 0.5, 0.01)
    target.roll = source.roll

def foot_roll_contacts(arm: bpy.types.Object):
    """Fit a sole profile in a level, toe-facing frame, independent of bone axes."""
    frames = {}
    sources = {}
    tips = {}
    up = Vector((0, 0, 1))
    for bone in arm.data.bones:
        if not bone.use_deform or not is_foot_roll_source_name(bone.name):
            continue
        toe = find_foot_roll_toe_edit_bone(bone)
        hoof = is_hoof_ik_endpoint(bone)
        if toe is None and not hoof:
            continue
        tip = toe.head_local if toe is not None else bone.tail_local
        forward = projected_axis(tip - bone.head_local, up)
        if forward is None and hoof:
            # If the hoof's rest axis is vertical, use the knee-to-hock plane.
            forward = projected_axis(bone.parent.parent.head_local - bone.parent.head_local, up)
        if forward is None:
            continue
        tips[bone.name] = tip
        side = forward.cross(up)
        frame = Matrix((side, forward, up)).transposed().to_4x4()
        frame.translation = bone.head_local
        frames[bone.name] = frame
        sources[bone.name] = {bone.name, *(child.name for child in bone.children_recursive if child.use_deform)}

    points = {name: [] for name in frames}
    inverses = {name: frame.inverted_safe() for name, frame in frames.items()}
    bone_names = {bone.name for bone in arm.data.bones if bone.use_deform}
    lookup = deform_bone_vertex_group_lookup(bone_names)
    for ob, vertices, matrix in rig_mesh_vertices(arm) if frames else ():
        groups = {g.index: deform_bone_name_from_vertex_group(g.name, bone_names, lookup) for g in ob.vertex_groups}
        for vertex in vertices:
            for name, names in sources.items():
                weight = sum(g.weight for g in vertex.groups if groups.get(g.group) in names)
                rigid = ob.parent == arm and ob.parent_type == 'BONE' and ob.parent_bone in names
                if weight >= .5 or rigid:
                    points[name].append(inverses[name] @ matrix @ vertex.co)

    contacts = {}
    for name, frame in frames.items():
        bone = arm.data.bones[name]
        tip = tips[name]
        length = (tip - bone.head_local).length
        coords = points[name]
        if coords:
            # The lower convex hull follows rounded boot soles without floating
            # above the floor when the contact moves off the flat heel/toe patch.
            profile = []
            for point in sorted({(float(v.y), float(v.z)) for v in coords}):
                while len(profile) > 1:
                    a, b = profile[-2:]
                    if (b[0]-a[0])*(point[1]-a[1]) - (b[1]-a[1])*(point[0]-a[0]) > 0:
                        break
                    profile.pop()
                profile.append(point)
            floor = min(v.z for v in coords)
            heel_y, toe_y = min(v.y for v in coords), max(v.y for v in coords)
            width = max(v.x for v in coords) - min(v.x for v in coords)
        else:
            # Skeleton-only rigs have no sole to measure; the toe joint supplies
            # a useful fallback until geometry is imported and the rig rebuilt.
            floor = -abs((inverses[name] @ tip).z)
            heel_y, toe_y, width = -length * .4, length * 1.35, length * .7
            profile = [(heel_y, floor), (toe_y, floor)]
        # A convex hull keeps the banking support calculation small while
        # retaining the actual contact extrema of the weighted boot geometry.
        hull_points = coords
        if coords:
            import bmesh
            mesh = bmesh.new()
            try:
                for co in {tuple(v) for v in coords}:
                    mesh.verts.new(co)
                result = bmesh.ops.convex_hull(mesh, input=list(mesh.verts), use_existing_faces=False)
                hull_points = [v.co.copy() for v in result['geom'] if isinstance(v,bmesh.types.BMVert)] or coords
            except (RuntimeError, ValueError):
                hull_points = coords
            finally:
                mesh.free()
        control = arm.data.bones.get(foot_roll_control_bone_name(name))
        if control is None:
            # Deform names use l_/r_; generated control names use .L/.R.
            for pb in arm.pose.bones:
                if any(c.type=='COPY_TRANSFORMS' and c.target==arm and c.subtarget==pb.name for c in arm.pose.bones[name].constraints):
                    control = arm.data.bones.get(foot_roll_control_bone_name(pb.name))
                    break
        if control is not None and control.get('foundry_custom_contacts'):
            heel_y, toe_y, floor = control['foundry_custom_contacts']
        contacts[name] = frame, heel_y, toe_y, floor, width, profile, hull_points
    return contacts


def ensure_foot_roll_control_bones(edit_bones, deform_fk_mapping: dict[str, str], create_missing=True, contacts=None):
    foot_roll_names = []
    for deform_name, fk_name in deform_fk_mapping.items():
        if not is_foot_roll_source_name(fk_name):
            continue

        control_name = foot_roll_control_bone_name(fk_name)
        if not create_missing and edit_bones.get(control_name) is None:
            continue

        foot_bone = edit_bones.get(deform_name)
        ik_bone = edit_bones.get(fk_name.replace("FK_", "IK_", 1))
        contact = (contacts or {}).get(deform_name)
        if foot_bone is None or ik_bone is None or contact is None:
            continue
        if find_foot_roll_toe_edit_bone(foot_bone) is None and not is_hoof_ik_endpoint(edit_bones[fk_name]):
            continue
        frame, heel_y, toe_y, floor, width, profile, points = contact
        forward, hinge = frame.to_3x3().col[1], -frame.to_3x3().col[0]
        length = max((toe_y - heel_y) * .3, foot_bone.length * .1)
        ik_bone.parent = None
        heel = ensure_control_bone(edit_bones, foot_roll_heel_bone_name(fk_name))
        pivot_bone = ensure_control_bone(edit_bones, foot_roll_pivot_bone_name(fk_name))
        control_bone = ensure_control_bone(edit_bones, control_name)
        for bone, y in ((heel, heel_y), (pivot_bone, toe_y), (control_bone, (heel_y + toe_y) * .5)):
            bone.head = frame @ Vector((0, y, floor))
            bone.tail = bone.head + forward * length
            bone.align_roll(hinge)
            bone['foundry_foot_roll'] = 'control' if bone == control_bone else 'mechanism'
        heel.parent = ik_bone
        pivot_bone.parent = heel
        control_bone.parent = ik_bone
        control_bone['foundry_foot_width'] = width
        control_bone['foundry_foot_length'] = toe_y - heel_y
        heel['foundry_sole_profile'] = [component for point in profile for component in point]
        heel['foundry_sole_floor'] = floor
        heel['foundry_sole_heel'] = heel_y
        heel['foundry_sole_toe'] = toe_y
        heel['foundry_sole_points'] = [component for point in points for component in point]
        target = ensure_control_bone(edit_bones, foot_roll_target_bone_name(fk_name))
        copy_edit_bone_transform(target, ik_bone)
        target.parent = pivot_bone
        target['foundry_foot_roll'] = 'mechanism'
        foot_roll_names.extend((heel.name, pivot_bone.name, control_bone.name, target.name))

    return foot_roll_names


def configure_foot_roll(arm, fk_name):
    control = arm.pose.bones[foot_roll_control_bone_name(fk_name)]
    heel = arm.pose.bones[foot_roll_heel_bone_name(fk_name)]
    toe = arm.pose.bones[foot_roll_pivot_bone_name(fk_name)]
    target = arm.pose.bones[foot_roll_target_bone_name(fk_name)]
    control.rotation_mode = 'XYZ'
    control.lock_location = control.lock_scale = (True, True, True)
    control.lock_rotation = (True, True, False)
    control.color.palette = 'THEME09'
    control.custom_shape = get_or_create_shape('foot_roll_shape',
        [(sin(a), cos(a), 0) for a in [radians(-65 + i * 130 / 24) for i in range(25)]]
        + [(-.65, .55, 0), (-1.05, .55, 0), (.65, .55, 0), (1.05, .55, 0)],
        [(i, i+1) for i in range(24)] + [(0,25),(0,26),(24,27),(24,28)])
    control.use_custom_shape_bone_size = False
    length = control.bone['foundry_foot_length']
    control.custom_shape_scale_xyz = (length * .65,) * 3
    left = control.name.endswith('.L') or control.name.startswith('IK_l_')
    control.custom_shape_translation = (length * .7, 0, control.bone['foundry_foot_width'] * (.8 if left else -.8))
    control.custom_shape_rotation_euler = (0, 0, -radians(90))
    control.custom_shape_wire_width = 2.5

    def driver(bone, path, index, expression, inputs=()):
        try:
            if index is None:
                bone.driver_remove(path)
            else:
                bone.driver_remove(path, index)
        except (TypeError, ValueError, RuntimeError):
            pass
        drv = (bone.driver_add(path) if index is None else bone.driver_add(path, index)).driver
        drv.type = 'SCRIPTED'
        var = drv.variables.new()
        var.name, var.type = 'roll', 'SINGLE_PROP'
        var.targets[0].id = arm
        var.targets[0].data_path = control.path_from_id('rotation_euler') + '[2]'
        for i, input_path in enumerate(inputs):
            var = drv.variables.new()
            var.name, var.type = f'v{i}', 'SINGLE_PROP'
            var.targets[0].id = arm
            var.targets[0].data_path = heel.path_from_id() + input_path
        drv.expression = expression

    for bone in (heel, toe, target):
        bone.rotation_mode = 'XYZ'
        bone.bone.hide = bone.bone.hide_select = True
        bone.custom_shape = None
        for con in list(bone.constraints):
            if con.name.startswith('Foundry '):
                bone.constraints.remove(con)
    # Remove the previous toe-counter system: this roll moves the whole sole.
    for bone in arm.pose.bones:
        for con in list(bone.constraints):
            if con.name.startswith((foot_roll_toe_counter_constraint_name, legacy_foot_roll_constraint_name)) and getattr(con, 'subtarget', '') == control.name:
                bone.constraints.remove(con)
    driver(heel, 'rotation_euler', 2, 'min(roll, 0)')
    driver(toe, 'rotation_euler', 2, 'max(roll, 0)')
    profile = list(heel.bone['foundry_sole_profile'])
    floor = heel.bone['foundry_sole_floor']
    heel_y, toe_y = heel.bone['foundry_sole_heel'], heel.bone['foundry_sole_toe']
    for key in list(heel.keys()):
        if key.startswith('sole_height_'):
            heel.driver_remove(f'["{key}"]')
            del heel[key]
    heights = []
    def height(expression, inputs=()):
        key = f'sole_height_{len(heights)}'
        heel[key] = 0.0
        path = f'["{key}"]'
        driver(heel, path, None, expression, inputs)
        heights.append(path)
        return path
    paths = [height(f'({z-floor:.9g})*cos(roll)-({y:.9g})*sin(roll)')
             for y, z in zip(profile[::2], profile[1::2])]
    # Blender limits expressions to 256 characters. Small reduction drivers
    # keep even detailed soles in the safe, built-in expression evaluator.
    while len(paths) > 24:
        paths = [height('min(' + ','.join(f'v{i}' for i in range(len(chunk))) + ')' if len(chunk) > 1 else 'v0', chunk)
                 for chunk in (paths[i:i+24] for i in range(0, len(paths), 24))]
    minimum = ','.join(f'v{i}' for i in range(len(paths)))
    minimum = f'min({minimum})' if len(paths) > 1 else 'v0'
    driver(heel, 'location', 0,
           f'-({minimum})-({toe_y:.9g} if roll>0 else {heel_y:.9g})*sin(roll)', paths)
    from .enhancements import configure_foot_extras
    configure_foot_extras(arm, fk_name)


def find_foot_roll_toe_edit_bone(foot_bone: bpy.types.EditBone | None) -> bpy.types.EditBone | None:
    if foot_bone is None:
        return None

    for child in foot_bone.children:
        if bone_name_matches_suffix(child.name, "toe"):
            return child

    for child in foot_bone.children:
        if "toe" in normalized_bone_name(child.name):
            return child

    return None


def find_foot_roll_toe_pose_bone(foot_bone: bpy.types.PoseBone | None) -> bpy.types.PoseBone | None:
    if foot_bone is None:
        return None

    for child in foot_bone.children:
        if bone_name_matches_suffix(child.name, "toe"):
            return child

    for child in foot_bone.children:
        if "toe" in normalized_bone_name(child.name):
            return child

    return None





def match_edit_bone_length(target: bpy.types.EditBone, source: bpy.types.EditBone):
    target.length = max(source.length, 0.01)

def ensure_settings_control_bone(edit_bones, root: bpy.types.EditBone, scale: float) -> bpy.types.EditBone:
    bone = ensure_control_bone(edit_bones, settings_control_name)
    bone.matrix = root.matrix.copy()
    bone.length = max(root.length, 0.01)
    offset = Vector((0.0, (-2 / 0.03048) * scale, 0.0))
    bone.head += offset
    bone.tail += offset
    bone.parent = root
    bone.use_connect = False
    bone.use_deform = False
    return bone

def place_front_control_bone(
    control_bone: bpy.types.EditBone,
    root: bpy.types.EditBone,
    height_source: bpy.types.EditBone,
    scale: float,
    parent: bpy.types.EditBone | None,
    length_source: bpy.types.EditBone | float | None = None,
) -> bpy.types.EditBone:
    if hasattr(length_source, "length"):
        source_length = length_source.length
    elif isinstance(length_source, (int, float)):
        source_length = length_source
    else:
        source_length = height_source.length

    offset = Vector((0.0, (-2 / 0.03048) * scale, 0.0))
    control_bone.head = height_source.head + offset
    # Front-facing target shapes are flat in the bone's local XY plane, so avoid
    # inheriting root roll here; some rigs tip the head/look targets sideways.
    point_bone_tail_global_up(control_bone, max(source_length * 0.35, 0.01))

    control_bone.parent = parent
    control_bone.use_connect = False
    control_bone.use_deform = False
    return control_bone

def remove_legacy_fk_ik_slider_bones(edit_bones):
    for legacy_name in (fk_ik_slider_bone_name, fk_ik_switch_bone_name):
        for name in [bone.name for bone in edit_bones if bone.name == legacy_name or bone.name.startswith(f"{legacy_name}.")]:
            bone = edit_bones.get(name)
            if bone is not None:
                edit_bones.remove(bone)

def ensure_ik_control_props(
    settings_bone: bpy.types.PoseBone,
    fk_ik_mapping: dict[str, tuple[str, str | None, float]],
    rig_pose: bpy.types.Pose | None = None,
):
    remove_settings_prop(settings_bone, legacy_pole_target_follow_ik_prop_name)
    remove_legacy_foot_roll_props(settings_bone)

    for fkb_name, (_, pt_name, _) in fk_ik_mapping.items():
        if is_finger_ik_source_name(fkb_name):
            remove_settings_prop(settings_bone, ik_control_property_name(fkb_name))
            remove_settings_prop(settings_bone, legacy_finger_ik_hand_follow_property_name(fkb_name))
            remove_settings_prop(settings_bone, f"{ik_control_property_name(fkb_name)} follows root")
            remove_settings_prop(settings_bone, f"{ik_control_property_name(fkb_name)} ignore root")
            remove_settings_prop(settings_bone, f"{ik_control_property_name(fkb_name)} PT follows IK")

        prop_name = ik_blend_property_name(fkb_name)
        ensure_settings_float_prop(settings_bone, prop_name, f"IK influence for {fkb_name}")
        pole_prop_name = pole_target_follow_ik_property_name(fkb_name)
        if pt_name is not None:
            ensure_settings_bool_prop(
                settings_bone,
                pole_prop_name,
                f"Whether {pt_name} follows {fkb_name.replace('FK_', 'IK_', 1)}",
            )

        root_prop_name = ik_root_ignore_property_name(fkb_name)
        hand_prop_name = finger_ik_hand_follow_property_name(fkb_name)
        if is_finger_ik_source_name(fkb_name):
            ensure_settings_float_prop(
                settings_bone,
                finger_curl_property_name(fkb_name),
                f"How much rotations cascade through {finger_ik_control_property_name(fkb_name)}",
            )
            remove_settings_prop(settings_bone, root_prop_name)
            hand_target_name = finger_ik_hand_follow_target_name(fkb_name, rig_pose)
            if hand_target_name is not None:
                ensure_settings_bool_prop(
                    settings_bone,
                    hand_prop_name,
                    f"Whether {fkb_name.replace('FK_', 'IK_', 1)} follows {hand_target_name}",
                )
            else:
                remove_settings_prop(settings_bone, hand_prop_name)
        else:
            remove_settings_prop(settings_bone, hand_prop_name)
            ensure_settings_bool_prop(
                settings_bone,
                root_prop_name,
                "Whether the limb IK controls ignore the root bone",
            )

def ensure_look_control_props(
    settings_bone: bpy.types.PoseBone,
    has_head_control: bool,
    has_look_control: bool,
    has_eye_controls: bool,
):
    remove_settings_prop(settings_bone, legacy_head_follow_root_prop_name)
    remove_settings_prop(settings_bone, legacy_look_follow_root_prop_name)
    remove_settings_prop(settings_bone, legacy_look_follow_head_prop_name)

    if has_head_control:
        ensure_settings_float_prop(
            settings_bone,
            head_track_prop_name,
            f"How much the head tracks {head_control_name}",
        )
        ensure_settings_bool_prop(
            settings_bone,
            head_follow_root_prop_name,
            f"Whether {head_control_name} follows the root bone",
            default=True,
        )
    else:
        remove_settings_prop(settings_bone, head_track_prop_name)
        remove_settings_prop(settings_bone, head_follow_root_prop_name)

    if has_look_control:
        ensure_settings_bool_prop(
            settings_bone,
            look_follow_root_prop_name,
            f"Whether {look_control_name} follows the root bone",
            default=True,
        )
    else:
        remove_settings_prop(settings_bone, look_follow_root_prop_name)

    if has_look_control and has_head_control:
        ensure_settings_bool_prop(
            settings_bone,
            look_follow_head_prop_name,
            f"Whether {look_control_name} follows {head_control_name}",
        )
    else:
        remove_settings_prop(settings_bone, look_follow_head_prop_name)

    if has_eye_controls:
        ensure_settings_float_prop(
            settings_bone,
            eye_track_prop_name,
            f"How much the eyes track {look_control_name}",
        )
    else:
        remove_settings_prop(settings_bone, eye_track_prop_name)

def ensure_gun_control_props(settings_bone: bpy.types.PoseBone):
    remove_settings_prop(settings_bone, legacy_hands_follow_gun_prop_name)
    ensure_settings_float_prop(
        settings_bone,
        gun_control_prop_name,
        f"How much {gun_bone_name} copies {gun_control_name}",
    )
    ensure_settings_bool_prop(
        settings_bone,
        hands_ignore_gun_prop_name,
        f"Whether hand controls ignore {gun_control_name}",
    )

def ik_root_ignore_property_name(fkb_name: str) -> str:
    return f"{ik_blend_property_name(fkb_name)} ignore root"

def ik_blend_property_name(fkb_name: str) -> str:
    if is_finger_ik_source_name(fkb_name):
        return finger_ik_control_property_name(fkb_name)

    return ik_control_property_name(fkb_name)

def finger_ik_control_property_name(fkb_name: str) -> str:
    side = ""
    if fkb_name.endswith(".L"):
        side = "_l"
    elif fkb_name.endswith(".R"):
        side = "_r"

    return f"IK fingers{side}"

def foot_roll_control_bone_name(fkb_name: str) -> str:
    name = fkb_name[3:] if fkb_name.startswith("FK_") else fkb_name
    side = ""
    if name.endswith(".L") or name.endswith(".R"):
        side = name[-2:]
        name = name[:-2]

    name = "".join(ch if ch.isalnum() else "_" for ch in name.lower()).strip("_")
    return f"IK_{name}_roll{side}"

def foot_roll_pivot_bone_name(fkb_name: str) -> str:
    name = foot_roll_control_bone_name(fkb_name)
    side = ""
    if name.endswith(".L") or name.endswith(".R"):
        side = name[-2:]
        name = name[:-2]

    return f"{name}_pivot{side}"

def foot_roll_heel_bone_name(fkb_name: str) -> str:
    return foot_roll_pivot_bone_name(fkb_name).replace('_pivot', '_heel')

def foot_roll_target_bone_name(fkb_name: str) -> str:
    return foot_roll_pivot_bone_name(fkb_name).replace('_pivot', '_target')

def finger_ik_hand_follow_property_name(fkb_name: str) -> str:
    return f"{finger_ik_control_property_name(fkb_name)} follows IK hand"

def finger_curl_property_name(fkb_name: str) -> str:
    side = ""
    if fkb_name.endswith(".L"):
        side = "_l"
    elif fkb_name.endswith(".R"):
        side = "_r"

    return f"Finger curl{side}"

def legacy_finger_ik_hand_follow_property_name(fkb_name: str) -> str:
    return f"{ik_control_property_name(fkb_name)} follows IK hand"

def finger_ik_hand_follow_target_name(
    fkb_name: str,
    rig_pose: bpy.types.Pose | None = None,
) -> str | None:
    side = ""
    if fkb_name.endswith(".L"):
        side = ".L"
    elif fkb_name.endswith(".R"):
        side = ".R"

    target_name = f"IK_hand{side}"
    if rig_pose is not None and rig_pose.bones.get(target_name) is None:
        return None

    return target_name

def pole_target_follow_ik_property_name(fkb_name: str) -> str:
    return f"{ik_blend_property_name(fkb_name)} PT follows IK"

def remove_settings_prop(settings_bone: bpy.types.PoseBone, prop_name: str):
    if prop_name in settings_bone:
        del settings_bone[prop_name]

def remove_legacy_foot_roll_props(settings_bone: bpy.types.PoseBone):
    for prop_name in [key for key in settings_bone.keys() if str(key).lower().startswith("foot roll ")]:
        remove_settings_prop(settings_bone, prop_name)

def ensure_settings_float_prop(
    settings_bone: bpy.types.PoseBone,
    prop_name: str,
    description: str,
    default=0.0,
    min_value=0.0,
    max_value=1.0,
    soft_min=0.0,
    soft_max=1.0,
):
    if prop_name not in settings_bone:
        settings_bone[prop_name] = default

    settings_bone.id_properties_ui(prop_name).update(
        min=min_value,
        max=max_value,
        soft_min=soft_min,
        soft_max=soft_max,
        description=description,
    )

def ensure_settings_bool_prop(settings_bone: bpy.types.PoseBone, prop_name: str, description: str, default=False):
    if prop_name not in settings_bone:
        settings_bone[prop_name] = default
    elif not isinstance(settings_bone[prop_name], bool):
        try:
            settings_bone[prop_name] = float(settings_bone[prop_name]) >= 0.5
        except (TypeError, ValueError):
            settings_bone[prop_name] = bool(settings_bone[prop_name])

    settings_bone.id_properties_ui(prop_name).update(
        description=description,
        default=default,
    )

def ik_control_property_name(fkb_name: str) -> str:
    name = fkb_name[3:] if fkb_name.startswith("FK_") else fkb_name
    name = name.replace(".L", "_l").replace(".R", "_r")
    name = "".join(ch if ch.isalnum() else "_" for ch in name.lower()).strip("_")
    while "__" in name:
        name = name.replace("__", "_")

    return f"IK {name}"

def is_torso_deform_bone_name(name: str) -> bool:
    if is_control_bone_name(name):
        return False

    return any(bone_name_matches_suffix(name, suffix) for suffix in bones_to_add_fk)

def is_spine_deform_bone_name(name: str) -> bool:
    return any(bone_name_matches_suffix(name, suffix) for suffix in ("spine", "spine1", "spine2", "spine3", "chest"))

def place_target_control_bone(
    control_bone: bpy.types.EditBone,
    source_bone: bpy.types.EditBone,
    parent: bpy.types.EditBone,
    direction: Vector | None = None,
    offset=0.0,
):
    direction = bone_direction(source_bone, direction)

    direction.normalize()
    length = max(source_bone.length * 0.35, 0.01)
    control_bone.head = source_bone.tail.copy() + direction * offset
    control_bone.tail = control_bone.head + direction * length
    control_bone.roll = source_bone.roll
    control_bone.parent = parent
    control_bone.use_connect = False
    control_bone.use_deform = False

def place_average_target_control_bone(
    control_bone: bpy.types.EditBone,
    source_bones: list[bpy.types.EditBone],
    parent: bpy.types.EditBone,
    direction: Vector | None = None,
    offset=0.0,
):
    head = Vector((0.0, 0.0, 0.0))
    average_direction = Vector((0.0, 0.0, 0.0))
    length = 0.0

    for bone in source_bones:
        head += bone.tail
        average_direction += bone_direction(bone)
        length += bone.length

    head /= len(source_bones)
    direction = direction.copy() if direction is not None else average_direction
    if direction.length < 1e-6:
        direction = bone_direction(source_bones[0])

    direction.normalize()
    length = max((length / len(source_bones)) * 0.35, 0.01)
    control_bone.head = head + direction * offset
    control_bone.tail = control_bone.head + direction * length
    control_bone.parent = parent
    control_bone.use_connect = False
    control_bone.use_deform = False

def bone_direction(bone: bpy.types.EditBone, fallback: Vector | None = None) -> Vector:
    direction = fallback.copy() if fallback is not None else bone.y_axis.copy()
    if direction.length < 1e-6:
        direction = bone.y_axis.copy()
    if direction.length < 1e-6:
        direction = bone.tail - bone.head
    if direction.length < 1e-6:
        direction = Vector((0.0, 1.0, 0.0))

    return direction

def control_forward_direction(forward: str) -> Vector:
    direction = Vector(globals()[f"bone_{forward.replace('-', '_negative')}"])
    if direction.length < 1e-6:
        return Vector((0.0, 1.0, 0.0))

    return direction.normalized()

def clear_matching_constraints(
    pbone: bpy.types.PoseBone,
    constraint_name: str,
    constraint_type: str,
    target: bpy.types.Object | None = None,
    subtarget: str | None = None,
):
    for con in reversed(pbone.constraints):
        name_matches = con.name == constraint_name or con.name.startswith(f"{constraint_name}.")
        target_matches = target is None or getattr(con, "target", None) == target
        subtarget_matches = subtarget is None or getattr(con, "subtarget", None) == subtarget
        if name_matches or (con.type == constraint_type and target_matches and subtarget_matches):
            con.driver_remove('influence')
            pbone.constraints.remove(con)

def get_head_driver_bone_name(arm: bpy.types.Object, head_deform_name: str | None, deform_fk_mapping: dict[str, str]) -> str | None:
    if head_deform_name:
        fk_name = deform_fk_mapping.get(head_deform_name)
        if fk_name and arm.pose.bones.get(fk_name):
            return fk_name

    fk_name = find_fk_pose_bone_name_by_suffix(arm, "head")
    if fk_name:
        return fk_name

    return head_deform_name

def find_fk_pose_bone_name_by_suffix(arm: bpy.types.Object, suffix: str) -> str | None:
    for pbone in arm.pose.bones:
        if pbone.name.startswith("FK_") and bone_name_matches_suffix(pbone.name[3:], suffix):
            return pbone.name

def find_deform_pose_bone_name_by_suffix(arm: bpy.types.Object, suffix: str) -> str | None:
    names = find_deform_pose_bone_names_by_suffix(arm, suffix)
    if names:
        return names[0]

def find_deform_pose_bone_names_by_suffix(arm: bpy.types.Object, suffix: str) -> list[str]:
    names = []
    for pbone in arm.pose.bones:
        bone = arm.data.bones.get(pbone.name)
        if bone is None or not bone.use_deform or is_control_bone_name(pbone.name):
            continue
        if bone_name_matches_suffix(pbone.name, suffix):
            names.append(pbone.name)

    return names

def choose_eye_bone_names(eye_bone_names: list[str]) -> list[str]:
    if len(eye_bone_names) <= 2:
        return eye_bone_names

    lateral_eye_bones = [name for name in eye_bone_names if is_lateral_bone_name(name)]
    if len(lateral_eye_bones) >= 2:
        return lateral_eye_bones[:2]

    return eye_bone_names[:2]

def find_pose_bone_name_by_node_names(arm: bpy.types.Object, node_names: tuple[str, ...]) -> str | None:
    lower_names = tuple(name.lower() for name in node_names)
    for pbone in arm.pose.bones:
        if pbone.name.lower() in lower_names:
            return pbone.name

    normalized_names = tuple(normalized_bone_name(name) for name in node_names)
    for pbone in arm.pose.bones:
        if normalized_bone_name(pbone.name) in normalized_names:
            return pbone.name

def bone_name_matches_suffix(name: str, suffix: str) -> bool:
    base_name = normalized_bone_name(name)
    suffix = suffix.lower()
    return (
        base_name == suffix or
        base_name.endswith(f"_{suffix}") or
        base_name.endswith(f" {suffix}") or
        base_name.endswith(f".{suffix}")
    )

def normalized_bone_name(name: str) -> str:
    name = utils.remove_node_prefix(name).lower()
    if name.endswith((".l", ".r")):
        name = name[:-2]

    return name

def is_lateral_bone_name(name: str) -> bool:
    name = normalized_bone_name(name)
    return name.startswith(("l_", "r_", "left_", "right_")) or name.endswith(("_l", "_r"))

def is_neck_control_bone_name(name: str) -> bool:
    if is_fk_control_bone(name):
        name = name[3:]

    name = normalized_bone_name(name)
    return name == "neck" or name.startswith("neck") or name.endswith("neck") or "_neck" in name

def is_control_bone_name(name: str) -> bool:
    return name.startswith(("FK_", "IK_", "PT_", "CTRL_"))

def fk_control_name(source_name: str) -> str:
    name = utils.remove_node_prefix(source_name)
    if name.startswith(("l_", "r_")) and len(name) > 2:
        return f"FK_{name[2:]}.{name[0].upper()}"
    return f"FK_{name}"


def is_fk_control_bone(name: str) -> bool:
    legacy_slider = name == fk_ik_slider_bone_name or name.startswith(f"{fk_ik_slider_bone_name}.")
    legacy_switch = name == fk_ik_switch_bone_name or name.startswith(f"{fk_ik_switch_bone_name}.")
    return name.startswith("FK_") and not (legacy_slider or legacy_switch)
