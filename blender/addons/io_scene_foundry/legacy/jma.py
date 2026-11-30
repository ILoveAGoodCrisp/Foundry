import math
from pathlib import Path
from typing import cast
from mathutils import Euler, Matrix, Quaternion, Vector
import bpy

from . import gen_lines, sint
from .. import import_transform, utils

e90 = Euler((0, 0, math.radians(-90)))

class Node:
    def __init__(self, name: str, parent_index=-1, child_index=-1, sibling_index=-1):
        self.name = name
        self.parent_index = parent_index
        self.child_index = child_index
        self.sibling_index = sibling_index
        self.parent: Node = None
        self.fc_loc_x: bpy.types.FCurve
        self.fc_loc_y: bpy.types.FCurve
        self.fc_loc_z: bpy.types.FCurve
        self.fc_rot_w: bpy.types.FCurve
        self.fc_rot_x: bpy.types.FCurve
        self.fc_rot_y: bpy.types.FCurve
        self.fc_rot_z: bpy.types.FCurve
        self.fc_sca_x: bpy.types.FCurve
        self.fc_sca_y: bpy.types.FCurve
        self.fc_sca_z: bpy.types.FCurve
        self.pose_bone: bpy.types.PoseBone = None
        no_prefix = utils.remove_node_prefix(name)
        scene_nwo = utils.get_scene_props()
        if no_prefix:
            self.aim_bone = no_prefix in ("aim_pitch", "aim_yaw", scene_nwo.node_usage_pose_blend_pitch, scene_nwo.node_usage_pose_blend_yaw)
        else:
            self.aim_bone = False
            
def assign_parents_from_child_sibling(nodes: list[Node], index=0, parent_index=-1):
    if index == -1:
        return

    node = nodes[index]
    node.parent_index = parent_index

    # First child
    assign_parents_from_child_sibling(nodes, node.child_index, index)

    # Then next sibling
    assign_parents_from_child_sibling(nodes, node.sibling_index, parent_index)

class JMA:
    def __init__(self):
        self.name = ""
        self.version = 16395
        self.node_checksum = 0
        self.frame_count = 0
        self.fps = 30
        self.actor_count = 1
        self.actor_names = ["unnamedActor"]
        self.node_count = 0
        self.nodes: list[Node] = []
        self.transforms: list[dict[Node: Matrix]] = []
        self.overlay = False
        self.controller_transforms = []
        self.extension = ''
        
    def from_file(self, filepath: Path | str):
        self.extension = Path(filepath).suffix.lower()
        self.overlay = Path(filepath).suffix.lower() == '.jmo'
        self.name = Path(filepath).with_suffix("").name
        lines = gen_lines(filepath)
        get = lambda: next(lines)
            
        self.version = int(get())
        h1 = self.version < 16394
        if h1:
            self.frame_count = sint(get())
            self.fps = sint(get())
            self.actor_count = sint(get())
            self.actor_names = get().split()
            self.node_count = sint(get())
            self.node_checksum = sint(get())
        else:
            self.node_checksum = sint(get())
            self.frame_count = sint(get())
            self.fps = sint(get())
            self.actor_count = sint(get())
            self.actor_names = get().split()
            self.node_count = sint(get())
        
        if h1:
            for _ in range(self.node_count):
                self.nodes.append(Node(get(), child_index=sint(get()), sibling_index=sint(get())))
            
            assign_parents_from_child_sibling(self.nodes)
                
        else:
            for _ in range(self.node_count):
                self.nodes.append(Node(get(), parent_index=sint(get())))
            
        for node in self.nodes:
            if node.parent_index > -1:
                node.parent = self.nodes[node.parent_index]
            
        for _ in range(self.frame_count):
            frame_data = {}
            for node in self.nodes:
                loc = Vector(tuple(map(float, get().split())))
                rot = tuple(map(float, get().split()))
                quat = Quaternion((rot[3], rot[0], rot[1], rot[2]))
                if h1:
                    quat.invert()
                scale = float(get())
                frame_data[node] = Matrix.LocRotScale(loc, quat, Vector.Fill(3, scale))
                
            self.transforms.append(frame_data)
        if self.version >= 16395:
            enabled = next(lines, '0')
            if sint(enabled):
                for _ in range(self.frame_count):
                    loc = Vector(tuple(map(float, get().split())))
                    rot = tuple(map(float, get().split()))
                    scale = float(get())
                    self.controller_transforms.append(Matrix.LocRotScale(
                        loc, Quaternion((rot[3], *rot[:3])), Vector.Fill(3, scale)))
            
        node_dict = {}
        for node in self.nodes:
            node_dict[node] = node.parent_index + 1
                
        self.nodes.sort(key=lambda x: node_dict[x])
        
        # Make all matrices parent relative
        if not h1:
            for frame_data in self.transforms:
                for node in reversed(self.nodes):
                    if node.parent is None:
                        continue
                    frame_data[node] = frame_data[node.parent].inverted_safe() @ frame_data[node]


    def to_armature_action(self, armature: bpy.types.Object, action: bpy.types.Action=None, *,
                           add_biped_controller=None):
        from .biped_controller import GAMES, controller_bone, ensure_controller, source_controller

        project = utils.get_project()
        legacy = project is not None and project.game in GAMES
        if add_biped_controller is None:
            add_biped_controller = legacy or bool(self.controller_transforms)
        use_controller = add_biped_controller or (legacy and controller_bone(armature) is not None)
        controller_transforms = self.controller_transforms if use_controller else []
        if use_controller and not controller_transforms:
            root = next((node for node in self.nodes if node.parent is None), None)
            if root is not None:
                controller_transforms = source_controller([frame[root] for frame in self.transforms], self.extension)
        if controller_transforms:
            name = ensure_controller(armature)
            controller = Node(name)
            rest = armature.data.bones[name].matrix_local.copy()
            roots = [node for node in self.nodes if node.parent is None]
            for frame, motion in zip(self.transforms, controller_transforms):
                frame[controller] = motion @ rest
                for node in roots:
                    frame[node] = frame[controller].inverted_safe() @ frame[node]
            for node in roots:
                node.parent = controller
            self.nodes.append(controller)
        else:
            from ..tools.rigging import ensure_imported_control_shapes
            ensure_imported_control_shapes(armature)
        if action is None:
            action = bpy.data.actions.new(name=self.name)

        if armature.animation_data is None:
            armature.animation_data_create()

        slot = action.slots.new('OBJECT', armature.name)
        armature.animation_data.last_slot_identifier = slot.identifier
        armature.animation_data.action = action

        fcurves = utils.get_fcurves(action, slot)
        fcurves.clear()

        armature_bone_names = {utils.remove_node_prefix(bone.name): bone for bone in armature.pose.bones}

        valid_nodes = []

        for node in self.nodes:
            node.pose_bone = armature_bone_names.get(utils.remove_node_prefix(node.name))
            if node.pose_bone is None:
                continue
            node.fc_loc_x = fcurves.new(data_path=f'pose.bones["{node.pose_bone.name}"].location', index=0)
            node.fc_loc_y = fcurves.new(data_path=f'pose.bones["{node.pose_bone.name}"].location', index=1)
            node.fc_loc_z = fcurves.new(data_path=f'pose.bones["{node.pose_bone.name}"].location', index=2)
            node.fc_rot_w = fcurves.new(data_path=f'pose.bones["{node.pose_bone.name}"].rotation_quaternion', index=0)
            node.fc_rot_x = fcurves.new(data_path=f'pose.bones["{node.pose_bone.name}"].rotation_quaternion', index=1)
            node.fc_rot_y = fcurves.new(data_path=f'pose.bones["{node.pose_bone.name}"].rotation_quaternion', index=2)
            node.fc_rot_z = fcurves.new(data_path=f'pose.bones["{node.pose_bone.name}"].rotation_quaternion', index=3)
            node.fc_sca_x = fcurves.new(data_path=f'pose.bones["{node.pose_bone.name}"].scale', index=0)
            node.fc_sca_y = fcurves.new(data_path=f'pose.bones["{node.pose_bone.name}"].scale', index=1)
            node.fc_sca_z = fcurves.new(data_path=f'pose.bones["{node.pose_bone.name}"].scale', index=2)
            valid_nodes.append(node)

        bone_dict = {}
        bones_ordered = [node.pose_bone for node in valid_nodes]
        for bone in bones_ordered:
            if bone.parent and bone.parent in valid_nodes:
                bone_dict[bone] = bone_dict[bone.parent] + 1
            else:
                bone_dict[bone] = 0

        bones_ordered.sort(key=lambda x: bone_dict[x])

        bone_base_matrices = {}
        for bone in bones_ordered:
            if legacy or controller_transforms:
                rest = bone.bone.matrix_local
                bone_base_matrices[bone] = (bone.parent.bone.matrix_local.inverted_safe() @ rest
                                             if bone.parent else rest.copy())
                continue
            if bone.parent:
                bone_base_matrices[bone] = bone.parent.matrix.inverted_safe() @ bone.matrix
            else:
                bone_base_matrices[bone] = bone.matrix

        source_basis = import_transform.source_bone_basis(armature.pose.bones)
        for idx, nodes_transforms in enumerate(self.transforms):
            frame_idx = idx + 1
            for node in valid_nodes:
                node: Node
                matrix = nodes_transforms[node]
                if node.pose_bone in source_basis:
                    parent_basis, bone_basis = source_basis[node.pose_bone]
                    matrix = parent_basis @ matrix @ bone_basis
                # get diff between base and jma transform
                transform_matrix = bone_base_matrices[node.pose_bone].inverted_safe() @ matrix
                loc, rot, sca = transform_matrix.decompose()

                node.fc_loc_x.keyframe_points.insert(frame_idx, loc.x, options={'FAST', 'NEEDED'})
                node.fc_loc_y.keyframe_points.insert(frame_idx, loc.y, options={'FAST', 'NEEDED'})
                node.fc_loc_z.keyframe_points.insert(frame_idx, loc.z, options={'FAST', 'NEEDED'})

                if self.overlay and node.aim_bone:
                    # Always include exact keyframes for aim bones on overlays
                    node.fc_rot_w.keyframe_points.insert(frame_idx, rot.w, options={'FAST'})
                    node.fc_rot_x.keyframe_points.insert(frame_idx, rot.x, options={'FAST'})
                    node.fc_rot_y.keyframe_points.insert(frame_idx, rot.y, options={'FAST'})
                    node.fc_rot_z.keyframe_points.insert(frame_idx, rot.z, options={'FAST'})
                else:
                    node.fc_rot_w.keyframe_points.insert(frame_idx, rot.w, options={'FAST', 'NEEDED'})
                    node.fc_rot_x.keyframe_points.insert(frame_idx, rot.x, options={'FAST', 'NEEDED'})
                    node.fc_rot_y.keyframe_points.insert(frame_idx, rot.y, options={'FAST', 'NEEDED'})
                    node.fc_rot_z.keyframe_points.insert(frame_idx, rot.z, options={'FAST', 'NEEDED'})

                node.fc_sca_x.keyframe_points.insert(frame_idx, sca.x, options={'FAST', 'NEEDED'})
                node.fc_sca_y.keyframe_points.insert(frame_idx, sca.y, options={'FAST', 'NEEDED'})
                node.fc_sca_z.keyframe_points.insert(frame_idx, sca.z, options={'FAST', 'NEEDED'})

        return action

