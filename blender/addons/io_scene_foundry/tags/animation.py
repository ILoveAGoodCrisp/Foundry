from __future__ import annotations
from ..animation_events import (CUSTOM_OBJECT_FUNCTION, EVENT_TYPE_OBJECT_FUNCTION,
                                EVENT_TYPE_WRINKLE_MAP, OBJECT_FUNCTION_ITEMS,
                                add_cinematic_animation_event, set_animation_enum)

from contextlib import ExitStack, nullcontext
from dataclasses import replace
from enum import Enum, IntEnum
from math import degrees
from pathlib import Path
import math
import json
import struct
from typing import cast
import bpy
from blam_tags import TagFunctionEditor
from mathutils import Euler, Matrix, Quaternion, Vector

from ..tags.frame_event_list import AnimationEvent
from ..tags.field_view import NativeTagStruct as _NativeStruct
from ..tags.animation_graph import (
    AnimationGraphImportMetadata,
    AnimationGraphNode,
    AnimationGraphTag,
    AnimationImportSettings,
)
from ..tags.animation_names import (
    DIRECTIONS as directions,
    REGIONS as regions,
    compiled_animation_name_key,
    animation_rename_map,
    convert_animation_name_for_project,
    normalized_animation_graph_path,
)
from .animation_compression import import_animation_compression
from .cinematic_import import cinematic_animation_shots

from ..tags.animation_resource import (
    AnimationCodecType,
    AnimationData,
    AnimationResourceBoundsError,
    BinaryReader,
    CurveCodec,
    DefaultAnimationNode,
    FrameChannels,
    FrameInfoType,
    RevisedCurveCodec,
    MovementData,
    apply_movement_data,
    append_final_frame,
)
from ..tags.source_tag_resource import read_model_animation_graph_resources
from .animation_authoring import (
    SingularAnimationReference, authoring_pose, recover_reference, read_authoring_resource, source_metadata,
)
from ..tags.render_model_blender import RenderModelTag
from .. import import_transform
from ..legacy.jma import Node
from .. import utils
from ..constants import IK_INFLUENCE_ROUNDING_TOLERANCE

tolerance = 1e-6
INT16_NORMALIZED_MAX = 0x7FFF
UNCOMPRESSED_EVENT_TRACK_VERSION = 0xFF

EVENT_TYPE_FRAME = "_connected_geometry_animation_event_type_frame"
EVENT_TYPE_IMPORT = "_connected_geometry_animation_event_type_import"
EVENT_TYPE_IK_ACTIVE = "_connected_geometry_animation_event_type_ik_active"
EVENT_TYPE_IK_PASSIVE = "_connected_geometry_animation_event_type_ik_passive"

BLEND_SCREEN_CONNECTION_LINEAR_SEGMENT = 0
BLEND_SCREEN_CONNECTION_DELAUNAY_TRIANGLE = 1
BLEND_SCREEN_CONNECTION_SAMPLE_SPHERE_TRIANGLE = 2
BLEND_SCREEN_HEADER_SIZE = 12
POSE_OVERLAY_DEBUG_FORCE_AIM_TURN_WRAP = False
DEBUG_PRINT_BASE_ANIMATION_CANDIDATES = False
DEBUG_BASE_ANIMATION_CANDIDATE_LIMIT = 8
DEBUG_PRINT_APPLIED_BASE_ANIMATION = False
DEBUG_PRINT_ORIGINAL_REFERENCE_POSE_SOURCE = False
FORCE_OVERLAY_STATIC_CHANNELS_TO_BASE_FRAME = True
APPLY_POSITION_OFFSET_TO_OVERLAYS_AND_REPLACEMENTS = True
APPLY_OBJECT_SPACE_PARENT_CORRECTION_TO_FULL_ANIMATION = False
PRESERVE_OVERLAY_OBJECT_SPACE_PARENT_FRAME = True
PRESERVE_REPLACEMENT_OBJECT_SPACE_PARENT_FRAME = True
POSE_OVERLAY_REST_BASE_NAMES = {"any:look", "any:aim_spine"}
NATIVE_MOVEMENT_KINDS = {
    'None': FrameInfoType.NONE,
    'DxDy': FrameInfoType.DX_DY,
    'DxDyDyaw': FrameInfoType.DX_DY_DYAW,
    'DxDyDzDyaw': FrameInfoType.DX_DY_DZ_DYAW,
    'DxDyDzDangleAxis': FrameInfoType.DX_DY_DZ_DANGLE_AXIS,
    'XyzAbsolute': FrameInfoType.XYZ_ABSOLUTE,
}
# Object-space parent nodes are metadata generated from frame 0 by Tool.
# Set APPLY_OBJECT_SPACE_PARENT_CORRECTION_TO_FULL_ANIMATION to False to use
# frame-0-only preservation instead of baking the correction across playback.


RESOURCE_SECTION_ORDER = (
    "static_node_flags",
    "animated_node_flags",
    "movement_data",
    "pill_offset_data",
    "default_data",
    "uncompressed_data",
    "compressed_data",
    "blend_screen_data",
    "object_space_offset_data",
    "ik_chain_event_data",
    "ik_chain_control_data",
    "ik_chain_proxy_data",
    "ik_chain_pole_vector_data",
    "uncompressed_object_space_data",
    "fik_anchor_data",
    "uncompressed_object_space_node_flags",
    "compressed_event_curve",
    "shared_static_data_size",
)

def round_event_influence_value(value: float) -> float:
    value = max(0.0, min(1.0, float(value)))
    if value <= IK_INFLUENCE_ROUNDING_TOLERANCE:
        return 0.0
    if 1.0 - value <= IK_INFLUENCE_ROUNDING_TOLERANCE:
        return 1.0
    return round(value, 6)

FINAL_FRAME_MOVEMENT_STATES = (
    "move",
    "jog",
    "run",
    "walk",
    "turn",
    "locomote",
)

FINAL_FRAME_SOFT_TRANSITIONS = (
    "juke",
    "enter",
    "exit",
    "ping",
    "open",
    "close",
    "brace",
    "jump",
    "land",
    "put_away",
    "ready",
    "ejection",
)

FINAL_FRAME_LOOPERS = (
    "idle",
    "melee",
    "go_berserk",
    "evade",
    "airborne",
    "dive",
    "evade",
    "grip",
    "fire_",
    "point",
    "shakefist",
    "smash",
    "surprise",
    "taunt",
    "throw_grenade",
    "warn",
    "advance",
)

# Final-frame reconstruction also treats some one-shot states as loopers.
# Preview repeats only sustained states and known locomotion cycles.
PREVIEW_LOOP_STATES = frozenset((*FINAL_FRAME_MOVEMENT_STATES, 'idle'))
PREVIEW_ONE_SHOT_TOKENS = frozenset((
    'begin', 'dead', 'death', 'dive', 'ejection', 'end', 'enter', 'evade', 'exit',
    'juke', 'jump', 'land', 'point', 'start', 'stop', 'transition',
))

POSITION_OFFSET_STATE = "position_offset"

WRINKLE_FACE_REGION_MAP = [
    "upper_brow",
    "center_brow",
    "left_squint",
    "right_squint",
    "left_smile",
    "right_smile",
    "left_sneer",
    "right_sneer",
]

IK_TARGET_USAGE_MAP = [
    "none",
    "world",
    "self",
    "parent",
    "primary_weapon",
    "secondary_weapon",
    "assassination",
]

COMPOSITE_BLEND_AXIS_NAMES = {
    "movement_angles",
    "movement_speed",
    "turn_rate",
    "turn_angle",
    "vertical",
    "horizontal",
    "aim_pitch",
    "aim_yaw",
    "aim_yaw_from_start",
}

COMPOSITE_BLEND_AXIS_ALIASES = {
    "throw_pitch": "aim_pitch",
    "throw_yaw": "aim_yaw",
}

class AnimationType(IntEnum):
    NONE = 0
    BASE = 1
    OVERLAY = 2
    REPLACEMENT = 3


class _PreviewFrames(Enum):
    CLIP = 'clip'
    BASE_WITH_ENDPOINT = 'base_with_endpoint'
    LAYER_BASE = 'layer_base'
    LOOPING_BASE = 'looping_base'
    
class Compression(Enum):
    medium_compression = 0
    rough_compression = 1
    uncompressed = 2
    old_codec = 3
    reach_medium_compression = 4
    reach_rough_compression = 5

class LegacyCompression(Enum):
    best_score = 0
    best_compression = 1
    best_accuracy = 2
    best_fullframe = 3
    best_small_keyframe = 4
    best_large_keyframe = 5

    def to_reach(self) -> Compression:
        # Conversion policy: codec families have no exact Reach equivalent.
        return {
            'Medium': Compression.medium_compression,
            'Rough': Compression.rough_compression,
            'Uncompressed': Compression.uncompressed,
        }[import_animation_compression(self.value, 'halo2')]

class Animation:
    def __init__(self):
        self.name = ""
        self.index = -1
        self.parent_animation: Animation = None
        self.next_animation: Animation = None
        self.frame_count = 0
        self.animation_type = AnimationType.NONE
        self.frame_info_type = FrameInfoType.NONE
        self.compression = Compression.medium_compression
        self.resource_group = -1
        self.resource_group_member = -1
        self.element: _NativeStruct | None = None
        self.shared_element: _NativeStruct | None = None
        self.state_types = set()
        self.world_relative = False
        self.contains_pca_data = False
        self.pca_group = ""
        self.composite_index = -1
        self.is_pose_overlay = False
        self.translate_and_scale_root_only = False

    @property
    def has_preview_frames(self) -> bool:
        return self.composite_index < 0 and self.frame_count > 0
        
    def from_element(self, element: _NativeStruct,
                     shared_element: _NativeStruct, corinth: bool, game: str):
        self.name = utils.AnimationName(element.Fields[0].GetStringData(), game=game)
        self.index = element.ElementIndex
        self.frame_count = shared_element.SelectField("frame count").Data
        if game == 'halo1':
            self.animation_type = AnimationType(shared_element.SelectField("type").Value + 1)
            self.frame_info_type = FrameInfoType(shared_element.SelectField("frame info type").Value)
            self.compression = Compression.old_codec
            self.element = element
            self.shared_element = shared_element
            flags = shared_element.SelectField("flags")
            self.world_relative = flags.TestBit("world relative")
            return
        # Some graphs in later projects retain the Halo 2 animation layout.
        if game == 'halo2' or (game != 'halo1' and
                              shared_element.SelectField('animation type') is None and
                              shared_element.SelectField('type') is not None):
            self.animation_type = AnimationType(shared_element.SelectField("type").Value + 1)
            self.frame_info_type = FrameInfoType(shared_element.SelectField("frame info type").Value)
            self.compression = LegacyCompression(
                shared_element.SelectField('desired compression').Value).to_reach()
            self.element = element
            self.shared_element = shared_element
            playback_flags = element.SelectField("playback flags")
            self.translate_and_scale_root_only = playback_flags.TestBit(
                "translate and scale root only") if playback_flags is not None else False
            internal_flags = shared_element.SelectField("internal flags")
            self.world_relative = (internal_flags.TestBit("world relative")
                                   if internal_flags is not None else False)
            object_space = shared_element.SelectField("object-space parent nodes")
            self.is_pose_overlay = (self.animation_type == AnimationType.OVERLAY and
                                    object_space is not None and object_space.Elements.Count > 0)
            return
        animation_type_value = shared_element.SelectField("animation type").Value
        # H3/ODST tags use zero-based base/overlay/replacement values.
        self.animation_type = AnimationType(
            animation_type_value + 1 if game in {'halo3', 'halo3odst'} else animation_type_value)
        self.frame_info_type = FrameInfoType(shared_element.SelectField("frame info type").Value)
        compression_value = shared_element.SelectField("desired compression").Value
        self.compression = (LegacyCompression(compression_value).to_reach()
                            if game in {'halo3', 'halo3odst'}
                            else Compression(compression_value))
        self.resource_group = shared_element.SelectField("resource_group").Data
        self.resource_group_member = shared_element.SelectField("resource_group_member").Data
        self.element = element
        self.shared_element = shared_element

        user_flags = element.SelectField("user flags")
        self.translate_and_scale_root_only = (
            user_flags.TestBit("translate and scale root only")
            if user_flags is not None
            else False
        )
        
        internal_flags = shared_element.SelectField("internal flags")
        self.world_relative = internal_flags.TestBit("world relative")
        
        parent_nodes = shared_element.SelectField("object-space parent nodes")
        offset_nodes = shared_element.SelectField("object space offset nodes")
        blend_screen = element.SelectField("blend screen")
        self.is_pose_overlay = self.animation_type == AnimationType.OVERLAY and (
            parent_nodes is not None and parent_nodes.Elements.Count > 0
            or offset_nodes is not None and offset_nodes.Elements.Count > 0
            or blend_screen is not None and blend_screen.Value >= 0)
        
        if corinth:
            composite = element.SelectField("composite")
            if composite is not None:
                self.composite_index = composite.Value
            if internal_flags.TestBit("contains pca data"):
                self.contains_pca_data = True
                pca_group = element.SelectField("pca group name")
                if pca_group is not None:
                    self.pca_group = pca_group.GetStringData()
        
    def __repr__(self):
        return self.name
        
class AnimationTag(AnimationGraphTag):
    tag_ext = 'model_animation_graph'

    def __init__(self, path='', *, tag_must_exist=True, always_save=False,
                 hide_prints=False, raise_on_error=True):
        super().__init__(path, tag_must_exist=tag_must_exist,
                         always_save=always_save, hide_prints=hide_prints,
                         raise_on_error=raise_on_error)
        self.context = bpy.context
        if self.valid:
            self._native_root = _NativeStruct(self, self.tag.root())
            self._read_fields()

    def _read_fields(self):
        if self.game == 'halo1':
            self.block_animations = self._native_root.SelectField("Block:animations")
            self.block_modes = None
            self.block_blend_screens = None
        elif self._definitions_field_name() == 'resources':
            self.block_animations = self._native_root.SelectField(
                "Struct:resources[0]/Block:animations")
            self.block_modes = self._native_root.SelectField("Struct:content[0]/Block:modes")
            self.block_blend_screens = self._native_root.SelectField(
                'Struct:resources[0]/Block:blend screens')
        else:
            definitions = self._definitions_field_name()
            self.block_animations = self._native_root.SelectField(
                f"Struct:{definitions}[0]/Block:animations")
            self.block_modes = self._native_root.SelectField("Struct:content[0]/Block:modes")
            self.block_blend_screens = self._native_root.SelectField(
                f'Struct:{definitions}[0]/Block:NEW blend screens')
        
        
    def get_animation_names(self, filter="") -> list[str]:
        """Returns a list of all animation names"""
        if filter:
            return [element.Fields[0].GetStringData() for element in self.block_animations.Elements if filter in element.Fields[0].GetStringData()]
        else:
            return [element.Fields[0].GetStringData() for element in self.block_animations.Elements]
        
    def get_animations(self) -> list[Animation]:
        """Returns a list of all animations"""
        def make_animation(element):
            shared_animation_element = self._get_shared_animation_element(element)
            if shared_animation_element is not None:
                anim = Animation()
                anim.from_element(element, shared_animation_element, self.corinth, self.game)
                return anim
        
        animations = []
        
        for element in self.block_animations.Elements:        
            anim = make_animation(element)
            if anim is not None:
                animations.append(anim)
                
        return animations
        
    def _get_shared_animation_element(
            self, animation_element: _NativeStruct) -> _NativeStruct | None:
        if animation_element.SelectField('frame count') is not None:
            return animation_element
        shared_block = animation_element.SelectField("Block:shared animation data")
        if shared_block is not None and shared_block.Elements.Count:
            return shared_block.Elements[0]
        
        graph_reference = animation_element.SelectField("Struct:shared animation reference[0]/Reference:graph reference")
        reference_index_field = animation_element.SelectField(
            "Struct:shared animation reference[0]/ShortInteger:shared animation index")
        if reference_index_field is None:
            return None
        reference_index = int(reference_index_field.Value)

        if reference_index < 0 or reference_index >= self.block_animations.Elements.Count:
            return None

        if graph_reference is not None:
            ref_path = graph_reference.Path
            if ref_path is not None and ref_path.RelativePathWithExtension != self.tag_path.RelativePathWithExtension:
                return None

        reference_element = self.block_animations.Elements[reference_index]
        shared_block = reference_element.SelectField("Block:shared animation data")
        if shared_block is not None and shared_block.Elements.Count:
            return shared_block.Elements[0]

    def _resolve_render_model_path(self, render_model: str | Path | None, armature=None, *, preview=False) -> Path | None:
        candidates = []
        seen = set()

        def add_candidate(candidate):
            if not candidate:
                return
            candidate_text = str(candidate).strip()
            if not candidate_text or candidate_text in seen:
                return
            seen.add(candidate_text)
            candidates.append(candidate)

        def add_armature_node_order_source(armature_object):
            if armature_object is None:
                return
            armature_nwo = getattr(armature_object, "nwo", None)
            add_candidate(getattr(armature_nwo, "node_order_source", "") if armature_nwo is not None else "")

        add_candidate(render_model)
        if not preview:
            add_armature_node_order_source(bpy.data.objects.get("Armature"))
        add_armature_node_order_source(armature)
        if not preview:
            add_candidate(utils.get_asset_render_model(full=True))
        for candidate in candidates:
            path = Path(candidate)
            if not path.is_absolute():
                path = Path(utils.get_tags_path(), utils.relative_path(path))
            if path.exists():
                return path

        return None

    def _model_skeleton_fallback(self, metadata, model):
        """Supply missing graph nodes on a detached, read-only decoding copy."""
        if metadata.nodes:
            return metadata
        model_nodes = model.nodes()
        if not model_nodes:
            raise ValueError('Animation graph and its model both have no skeleton nodes')
        nodes = tuple(AnimationGraphNode(node.name, node.parent_index) for node in model_nodes)
        # The native decoder reads its own skeleton, independently of metadata.
        # Keep this copy alive for decoding without modifying the source tag.
        with AnimationGraphTag(path=self.tag_path) as graph:
            graph.read_only = True
            block = graph.block(graph._definitions(),
                                'nodes' if self.game == 'halo1' else 'skeleton nodes')
            parent_field = 'parent node' if self.game == 'halo1' else 'parent node index'
            for node in nodes:
                element = block[block.add()]
                graph.required_field(element, 'name').set(node.name)
                graph.required_field(element, parent_field).set(node.parent_index)
            self._skeleton_decode_source = graph.tag
        utils.print_bullet(f'Animation graph has no nodes; using {len(nodes)} model nodes')
        return replace(metadata, nodes=nodes)

    def _build_default_animation_nodes(
        self,
        metadata: AnimationGraphImportMetadata,
        model: RenderModelTag | None = None,
        additional_models=(),
        *,
        recover_missing=False,
    ):
        graph_node_names = [node.name for node in metadata.nodes]
        identity_translation = Vector((0.0, 0.0, 0.0))
        identity_rotation = Quaternion((1.0, 0.0, 0.0, 0.0))

        # H1 records the first skeleton node with parent index zero. Treat any
        # self-parent as a root so root motion receives the scene-forward transform.
        parent_indices = [
            node.parent_index
            if 0 <= node.parent_index < len(graph_node_names) and node.parent_index != index
            else -1
            for index, node in enumerate(metadata.nodes)
        ]
            
        graph_nodes = {}
        stripped_graph_nodes = {}
        render_nodes = {}
        stripped_render_nodes = {}
        indexed_graph_nodes = []
        graph_name_mismatches = []
        
        if metadata.additional_nodes:
            world_graph_nodes = []
            world_graph_names = []

            for index, record in enumerate(metadata.additional_nodes):
                name = record.name
                translation = Vector(record.translation) * 100.0
                i, j, k, w = record.rotation
                rotation = Quaternion((w, i, j, k))
                scale = record.scale

                node_data = (translation, rotation, scale)

                world_graph_nodes.append(node_data)
                world_graph_names.append(name)

                if index < len(graph_node_names):
                    expected_name = graph_node_names[index]
                    if name and name != expected_name and utils.remove_node_prefix(name) != utils.remove_node_prefix(expected_name):
                        graph_name_mismatches.append((expected_name, name))

            def world_to_local(child, parent):
                c_t, c_r, c_s = child
                p_t, p_r, p_s = parent

                p_r_inv = p_r.inverted()

                local_t = p_r_inv @ ((c_t - p_t) / p_s)
                local_r = p_r_inv @ c_r
                local_s = c_s / p_s

                return local_t, local_r, local_s

            for index, node in enumerate(world_graph_nodes):
                name = world_graph_names[index]

                if self.corinth:
                    parent_index = parent_indices[index] if index < len(parent_indices) else -1

                    if parent_index == -1 or parent_index >= len(world_graph_nodes):
                        local_node = node
                    else:
                        parent_node = world_graph_nodes[parent_index]
                        local_node = world_to_local(node, parent_node)

                else:
                    local_node = node

                indexed_graph_nodes.append(local_node)

                if name:
                    graph_nodes[name] = local_node
                    stripped_graph_nodes.setdefault(utils.remove_node_prefix(name), local_node)
                
        for default_model in ([model] if model is not None else []) + list(additional_models):
            for record in default_model.nodes():
                name = record.name
                translation = Vector(record.translation) * 100
                quaternion = Quaternion((record.rotation[3], *record.rotation[:3]))
                render_nodes[name] = (translation, quaternion, 1.0)
                stripped_render_nodes.setdefault(utils.remove_node_prefix(name), (translation, quaternion, 1.0))

        defaults: list[DefaultAnimationNode] = []
        overlay_defaults: list[DefaultAnimationNode] = []
        nodes: list[Node] = []
        graph_fallback_nodes = []
        missing_nodes = []

        for index, name in enumerate(graph_node_names):
            parent_index = parent_indices[index]
            node_data = None
            if model is not None:
                node_data = render_nodes.get(name)
                if node_data is None:
                    node_data = stripped_render_nodes.get(utils.remove_node_prefix(name))
            if node_data is None and index < len(indexed_graph_nodes):
                node_data = indexed_graph_nodes[index]
            if node_data is None:
                node_data = graph_nodes.get(name)
            if node_data is None:
                node_data = stripped_graph_nodes.get(utils.remove_node_prefix(name))
            if node_data is None:
                if utils.remove_node_prefix(name) != 'camera_control':
                    missing_nodes.append(index)
                translation = identity_translation.copy()
                quaternion = identity_rotation.copy()
                scale = 1.0
            else:
                if model is not None and (name not in render_nodes and utils.remove_node_prefix(name) not in stripped_render_nodes):
                    graph_fallback_nodes.append(name)
                translation, quaternion, scale = node_data

            overlay_node_data = indexed_graph_nodes[index] if index < len(indexed_graph_nodes) else None
            if overlay_node_data is None:
                overlay_node_data = graph_nodes.get(name)
            if overlay_node_data is None:
                overlay_node_data = stripped_graph_nodes.get(utils.remove_node_prefix(name))

            if overlay_node_data is None:
                overlay_translation = translation.copy()
                overlay_quaternion = quaternion.copy()
                overlay_scale = scale
            else:
                overlay_translation, overlay_quaternion, overlay_scale = overlay_node_data

            defaults.append(DefaultAnimationNode(name, parent_index, translation.copy(), quaternion.copy(), scale))
            overlay_defaults.append(
                DefaultAnimationNode(
                    name,
                    parent_index,
                    overlay_translation.copy(),
                    overlay_quaternion.copy(),
                    overlay_scale,
                )
            )
            nodes.append(Node(name, parent_index))

        for node in nodes:
            if node.parent_index > -1:
                node.parent = nodes[node.parent_index]

        # if model is not None and graph_fallback_nodes:
        #     utils.print_warning(f"Animation import could not match {len(graph_fallback_nodes)} graph nodes to render model defaults. Falling back to additional node data for those nodes.")
        if graph_name_mismatches:
            utils.print_warning(f"Animation import found {len(graph_name_mismatches)} additional node data entries whose names do not match the skeleton node at the same index. Using index order for graph defaults.")
        if missing_nodes and recover_missing:
            reference = self._graph_skeleton_reference(defaults)
            if reference is not None:
                for index in missing_nodes:
                    node = defaults[index]
                    tx, ty, tz, qx, qy, qz, qw, scale = reference[index]
                    node.translation = Vector((tx, ty, tz)) * 100.0
                    node.rotation = Quaternion((qw, qx, qy, qz))
                    node.scale = scale
                    overlay_defaults[index] = replace(node)
                missing_nodes.clear()
        if missing_nodes:
            source = "render model or additional node data" if model is not None else "additional node data"
            utils.print_warning(f"Animation import could not match {len(missing_nodes)} graph nodes to {source} defaults. Missing nodes will use identity transforms.")

        return defaults, nodes, overlay_defaults

    def _graph_skeleton_reference(self, defaults: list[DefaultAnimationNode]):
        animations = [animation for animation in self.get_animations()
                      if animation.frame_count > 0 and animation.composite_index < 0
                      and animation.animation_type in (AnimationType.BASE, AnimationType.NONE)]
        animations.sort(key=lambda animation: (animation.name.state != 'idle',
                                               animation.name.mode not in {'stand', 'combat'}))
        decode = self.tag.animation_pose_classic if self.game == 'halo1' else self.tag.animation_pose
        native_defaults = [self._native_default_tuple(node) for node in defaults]
        for animation in animations:
            try:
                frames = decode(animation.index, native_defaults)['frames']
            except (ValueError, struct.error):
                continue
            if frames and len(frames[0]) == len(defaults):
                utils.print_bullet(f'Using the first frame of {animation.name.data_name} for missing skeleton transforms')
                return frames[0]

    def build_graph_skeleton(self, armature: bpy.types.Object, metadata: AnimationGraphImportMetadata):
        skeleton = self._build_default_animation_nodes(metadata, recover_missing=True)
        defaults, nodes, _ = skeleton
        local_matrices = {
            node: import_transform.armature_bone_matrix(
                Matrix.LocRotScale(
                    default.translation,
                    default.rotation.inverted() if self.game == 'halo1' else default.rotation,
                    Vector.Fill(3, default.scale)),
                root=node.parent is None)
            for node, default in zip(nodes, defaults)
        }
        world_cache = {}
        bpy.ops.object.mode_set(mode='EDIT')
        try:
            edit_bones = [armature.data.edit_bones.new(node.name) for node in nodes]
            length = 5 * import_transform.scale_factor()
            for bone, node in zip(edit_bones, nodes):
                if node.parent is not None:
                    bone.parent = edit_bones[node.parent_index]
                bone.length = length
                bone.matrix = self._node_world_matrix(node, local_matrices, world_cache)
        finally:
            bpy.ops.object.mode_set(mode='OBJECT')
        return skeleton

    def _serialized_tag_bytes(self):
        cache = getattr(self, "_native_serialized_tag_bytes", None)
        if cache is not None:
            return cache

        with open(self.system_path, "rb") as handle:
            cache = handle.read()

        self._native_serialized_tag_bytes = cache
        return cache

    def _load_source_animation_resource_groups(self):
        cache = getattr(self, "_native_source_resource_groups", None)
        if cache is not None:
            return cache

        cache = read_model_animation_graph_resources(self._serialized_tag_bytes())
        self._native_source_resource_groups = cache
        return cache

    def _get_source_animation_resource_member(self, group_index, member_index):
        groups = self._load_source_animation_resource_groups()
        if group_index < 0 or group_index >= len(groups):
            raise ValueError(f"Animation resource group index {group_index} is out of range")

        members = groups[group_index]
        if member_index < 0 or member_index >= len(members):
            raise ValueError(f"Animation resource group member index {member_index} is out of range")

        return members[member_index]

    def _scene_event_action(self):
        scene = getattr(self.scene_nwo, "id_data", None)
        if scene is None:
            return None
        animation_data = getattr(scene, "animation_data", None)
        if animation_data is None:
            return None
        return animation_data.action

    def _animation_event_action(self, blender_animation):
        for track in blender_animation.action_tracks:
            action = track.action
            if action is not None:
                return action
        return None

    def _remove_animation_events(self, blender_animation, predicate):
        for index in range(len(blender_animation.animation_events) - 1, -1, -1):
            event = blender_animation.animation_events[index]
            if predicate(event):
                blender_animation.animation_events.remove(index)

    def _new_tag_event(self, blender_animation, event_type, name, start_frame, frame_count):
        blender_event = blender_animation.animation_events.add()
        set_animation_enum(blender_event, 'event_type', event_type)
        blender_event.event_id = AnimationEvent().unique_id
        blender_event.frame_frame = blender_animation.frame_start + start_frame
        if frame_count > 1:
            set_animation_enum(blender_event, 'multi_frame', 'range')
            blender_event.frame_range = blender_animation.frame_start + start_frame + frame_count - 1
        return blender_event

    def _blend_screen_for_animation(self, tag_animation: Animation):
        cache = getattr(self, "_blend_screen_animation_map", None)
        if cache is None:
            cache = {}
            for element in self.block_blend_screens.Elements:
                animation_field = element.SelectField("Struct:animation[0]/ShortBlockIndex:animation")
                if animation_field is None:
                    continue
                animation_index = animation_field.Value
                if animation_index > -1:
                    cache[animation_index] = element
            self._blend_screen_animation_map = cache

        return cache.get(tag_animation.index)

    def _blend_screen_connection_type(self, tag_animation: Animation):
        blend_screen_data, _ = self._read_animation_resource_section_data(tag_animation, "blend_screen_data")

        if not blend_screen_data:
            return None

        return blend_screen_data[0]

    def _pose_overlay_blend_screen_vertices(self, tag_animation: Animation) -> list[tuple[float, float]]:
        blend_screen_data, _ = self._read_animation_resource_section_data(tag_animation, "blend_screen_data")
        if not blend_screen_data:
            return []

        if len(blend_screen_data) < BLEND_SCREEN_HEADER_SIZE:
            utils.print_warning(
                f"Animation {tag_animation.name.tag_name} has blend screen data smaller than the header"
            )
            return []

        vertex_count = blend_screen_data[1]
        connection_offset = struct.unpack_from("<I", blend_screen_data, 8)[0]
        available_vertex_bytes = len(blend_screen_data) - BLEND_SCREEN_HEADER_SIZE
        if connection_offset > BLEND_SCREEN_HEADER_SIZE:
            available_vertex_bytes = min(available_vertex_bytes, connection_offset - BLEND_SCREEN_HEADER_SIZE)

        available_vertex_count = max(available_vertex_bytes // 8, 0)
        sample_count = min(vertex_count, available_vertex_count)
        if sample_count < vertex_count:
            utils.print_warning(
                f"Animation {tag_animation.name.tag_name} blend screen stores {vertex_count} vertices "
                f"but only {sample_count} fit before the connection data"
            )

        vertices: list[tuple[float, float]] = []
        for vertex_index in range(sample_count):
            yaw, pitch = struct.unpack_from(
                "<ff",
                blend_screen_data,
                BLEND_SCREEN_HEADER_SIZE + (vertex_index * 8),
            )
            if not math.isfinite(yaw) or not math.isfinite(pitch) or abs(yaw) > math.tau * 4 or abs(pitch) > math.tau * 4:
                utils.print_warning(
                    f"Animation {tag_animation.name.tag_name} has invalid blend screen vertex {vertex_index}: "
                    f"yaw={yaw}, pitch={pitch}"
                )
                return []
            vertices.append((yaw, pitch))

        return vertices

    def _pose_overlay_debug_forced_wrap_type(self, tag_animation: Animation) -> str | None:
        if not POSE_OVERLAY_DEBUG_FORCE_AIM_TURN_WRAP:
            return None

        state = tag_animation.name.state
        if "aim_turn_right" in state:
            return "Wrapped Right"
        if "aim_turn_left" in state:
            return "Wrapped Left"
        return None

    def _pose_overlay_wrap_type_from_yaw(self, yaw: float) -> str | None:
        if yaw > math.pi:
            return "Wrapped Left"
        if yaw < -math.pi:
            return "Wrapped Right"
        return None

    def _angle_delta(self, target: float, source: float) -> float:
        delta = target - source
        return math.atan2(math.sin(delta), math.cos(delta))

    def _circular_mean(self, values: list[float]) -> float:
        if not values:
            return 0.0
        x = sum(math.cos(value) for value in values)
        y = sum(math.sin(value) for value in values)
        if abs(x) <= tolerance and abs(y) <= tolerance:
            return 0.0
        return math.atan2(y, x)

    def _pose_overlay_control_vertex(
        self,
        animation_data,
        frame_index: int,
        pitch_node_index: int,
        yaw_node_index: int,
    ) -> tuple[float, float]:
        root_rotation = animation_data.rotations[0][frame_index].copy()
        root_rotation.normalize()
        pitch_rotation = root_rotation @ animation_data.rotations[pitch_node_index][frame_index]
        yaw_rotation = root_rotation @ animation_data.rotations[yaw_node_index][frame_index]
        pitch_euler = pitch_rotation.to_euler("XYZ")
        yaw_euler = yaw_rotation.to_euler("XYZ")
        return yaw_euler.z, -pitch_euler.y

    def _apply_pose_overlay_blend_screen_control_basis(self, tag_animation: Animation, animation_data,
                                                      reference: FrameChannels | None = None) -> None:
        if not tag_animation.is_pose_overlay:
            return

        vertices = self._pose_overlay_blend_screen_vertices(tag_animation)
        if not vertices:
            return

        node_usages = self._native_node_usages
        pitch_node_index = node_usages.get("pose blend pitch")
        yaw_node_index = node_usages.get("pose blend yaw")
        if pitch_node_index is None or yaw_node_index is None:
            return

        for node_index, usage_name in ((pitch_node_index, "pose blend pitch"), (yaw_node_index, "pose blend yaw")):
            if node_index < 0 or node_index >= animation_data.node_count:
                utils.print_warning(
                    f"Animation {tag_animation.name.tag_name} {usage_name} node index {node_index} is out of range"
                )
                return

        sample_start = 1 if reference is None else 0
        sample_count = min(len(vertices), max(animation_data.frame_count - sample_start, 0))
        if sample_count < len(vertices):
            utils.print_warning(
                f"Animation {tag_animation.name.tag_name} has {len(vertices)} blend screen vertices "
                f"but only {sample_count} imported pose frames"
            )

        if sample_count < 1:
            return

        yaw_deltas = []
        for sample_index in range(sample_count):
            frame_index = sample_index + sample_start
            target_yaw, _target_pitch = vertices[sample_index]
            source_yaw, _source_pitch = self._pose_overlay_control_vertex(
                animation_data,
                frame_index,
                pitch_node_index,
                yaw_node_index,
            )
            yaw_deltas.append(self._angle_delta(target_yaw, source_yaw))

        yaw_offset = self._circular_mean(yaw_deltas)

        yaw_offset_rotation = Euler((0.0, 0.0, yaw_offset), "XYZ").to_quaternion()

        if abs(yaw_offset) > 1e-4:
            root_rotation = (reference.rotations[0] if reference is not None else
                             animation_data.rotations[0][0]).normalized()
            yaw_rotation = (reference.rotations[yaw_node_index] if reference is not None else
                            animation_data.rotations[yaw_node_index][0])
            root_inverse = root_rotation.inverted()
            yaw_world_rotation = root_rotation @ yaw_rotation
            yaw_rotation = root_inverse @ (yaw_offset_rotation @ yaw_world_rotation)
            yaw_rotation.normalize()
            if reference is None:
                animation_data.rotations[yaw_node_index][0] = yaw_rotation
            else:
                reference.rotations[yaw_node_index] = yaw_rotation

        for sample_index in range(sample_count):
            frame_index = sample_index + sample_start
            target_yaw, target_pitch = vertices[sample_index]
            root_rotation = animation_data.rotations[0][frame_index].copy()
            root_rotation.normalize()
            root_inverse = root_rotation.inverted()

            desired_pitch_rotation = Euler((0.0, -target_pitch, 0.0), "XYZ").to_quaternion()
            desired_yaw_rotation = Euler((0.0, 0.0, target_yaw), "XYZ").to_quaternion()
            pitch_rotation = root_inverse @ desired_pitch_rotation
            yaw_rotation = root_inverse @ desired_yaw_rotation
            pitch_rotation.normalize()
            yaw_rotation.normalize()
            animation_data.rotations[pitch_node_index][frame_index] = pitch_rotation
            animation_data.rotations[yaw_node_index][frame_index] = yaw_rotation
        if reference is not None:
            animation_data.rotation_flags[pitch_node_index] = True
            animation_data.rotation_flags[yaw_node_index] = True

        max_yaw_residual = 0.0
        max_pitch_residual = 0.0
        for sample_index in range(sample_count):
            source_yaw, source_pitch = self._pose_overlay_control_vertex(
                animation_data,
                sample_index + sample_start,
                pitch_node_index,
                yaw_node_index,
            )
            target_yaw, target_pitch = vertices[sample_index]
            max_yaw_residual = max(max_yaw_residual, abs(self._angle_delta(target_yaw, source_yaw)))
            max_pitch_residual = max(max_pitch_residual, abs(self._angle_delta(target_pitch, source_pitch)))

        # if abs(yaw_offset) > 1e-4:
        #     print(
        #         f"Pose overlay [{tag_animation.name.tag_name}] blend-screen aim basis offset: "
        #         f"yaw={degrees(yaw_offset):.3f}; "
        #         f"max residual yaw={degrees(max_yaw_residual):.3f} pitch={degrees(max_pitch_residual):.3f}"
        #     )

    def _find_animation_node_by_usage(self, nodes: list[Node], usage_name: str):
        if not usage_name:
            return None

        stripped_name = utils.remove_node_prefix(usage_name)
        for node in nodes:
            if node.name == usage_name or utils.remove_node_prefix(node.name) == stripped_name:
                return node

        return None

    def _node_world_matrix(self, node: Node, frame_transforms: dict, world_cache: dict):
        cached = world_cache.get(node)
        if cached is not None:
            return cached

        matrix = frame_transforms.get(node)
        if matrix is None:
            matrix = Matrix.Identity(4)

        if node.parent is not None:
            world_matrix = self._node_world_matrix(node.parent, frame_transforms, world_cache) @ matrix
        else:
            world_matrix = matrix.copy()

        world_cache[node] = world_matrix
        return world_matrix

    def _infer_wrap_events(self, tag_animation: Animation, blender_animation, armature: bpy.types.Object, nodes: list[Node], transforms: dict, node_usages: dict):
        if not tag_animation.is_pose_overlay:
            return 0

        # 3D overlays do not require wrapped import events to represent backwards facing aim directions.
        if self._blend_screen_connection_type(tag_animation) == BLEND_SCREEN_CONNECTION_SAMPLE_SPHERE_TRIANGLE:
            return 0

        added = 0
        wrapped_frames = set()
        forced_wrap_type = self._pose_overlay_debug_forced_wrap_type(tag_animation)
        for sample_index, (yaw, _pitch) in enumerate(self._pose_overlay_blend_screen_vertices(tag_animation)):
            wrap_type = forced_wrap_type or self._pose_overlay_wrap_type_from_yaw(yaw)
            if not wrap_type:
                continue

            frame_index = blender_animation.frame_start + sample_index + 1
            blender_event = self._new_tag_event(
                blender_animation,
                EVENT_TYPE_IMPORT,
                "wrap",
                frame_index - blender_animation.frame_start,
                1,
            )
            blender_event.import_name = wrap_type
            wrapped_frames.add(frame_index)
            added += 1

        pedestal_node_index = node_usages.get("pedestal")
        yaw_node_index = node_usages.get("pose blend yaw")

        if pedestal_node_index is None or yaw_node_index is None:
            return added
        
        pedestal_node = nodes[pedestal_node_index]
        yaw_node = nodes[yaw_node_index]

        first_frame = blender_animation.frame_start
        reset = True

        for frame_index in sorted(transforms):
            if frame_index == first_frame:
                continue
            if frame_index in wrapped_frames:
                continue

            frame_transforms = transforms[frame_index]
            world_cache = {}
            pedestal_world = self._node_world_matrix(pedestal_node, frame_transforms, world_cache)
            target_world = self._node_world_matrix(yaw_node, frame_transforms, world_cache)
            relative = pedestal_world.inverted_safe() @ target_world

            euler = relative.to_euler('XYZ')
            raw_yaw = degrees(euler.z)

            if abs(raw_yaw) > 90 + 1e-3:
                if reset:
                    current_name = "Wrapped Left" if raw_yaw > 0.0 else "Wrapped Right"
                    reset = False
                    
                blender_event = self._new_tag_event(
                    blender_animation,
                    EVENT_TYPE_IMPORT,
                    "wrap",
                    frame_index - blender_animation.frame_start,
                    1,
                )
                blender_event.import_name = current_name
                added += 1
            else:
                reset = True

        return added

    def _imported_animation_frame_offset(self, tag_animation: Animation):
        return 1 if tag_animation.animation_type in {AnimationType.OVERLAY, AnimationType.REPLACEMENT} else 0

    def _imported_animation_frame_count(self, tag_animation: Animation):
        return tag_animation.frame_count + self._imported_animation_frame_offset(tag_animation)

    def _event_values_for_range(self, values, start_frame, frame_count):
        if not values:
            return []

        sample_count = max(int(frame_count), 1)
        if len(values) <= sample_count:
            return [float(values[min(index, len(values) - 1)]) for index in range(sample_count)]

        last_index = len(values) - 1
        result = []
        for frame_offset in range(sample_count):
            index = start_frame + frame_offset
            if index <= 0:
                index = 0
            elif index > last_index:
                index = last_index
            result.append(float(values[index]))

        return result

    def _event_influence_values_for_range(self, values, default_value, start_frame, frame_count):
        event_values = self._event_values_for_range(values, start_frame, frame_count)
        if not event_values:
            event_values = [default_value for _ in range(max(int(frame_count), 1))]

        return [round_event_influence_value(value) for value in event_values]

    def _event_influence_property_name(self, event_type: str, ik_chain: str = "", wrinkle_map_face_region: str = "", object_function_name: str = "") -> str:
        if event_type in {EVENT_TYPE_IK_ACTIVE, EVENT_TYPE_IK_PASSIVE}:
            if not ik_chain:
                return ""
            return f"{ik_chain} IK Influence"

        if event_type == EVENT_TYPE_WRINKLE_MAP:
            return f"{wrinkle_map_face_region} Influence" if wrinkle_map_face_region else "Wrinkle Map Influence"

        if event_type == EVENT_TYPE_OBJECT_FUNCTION:
            return f"{object_function_name} Influence" if object_function_name else "Function Influence"

        return ""

    def _root_pose_bone(self, armature: bpy.types.Object) -> bpy.types.PoseBone | None:
        if armature is None or armature.type != "ARMATURE":
            return None

        root = utils.rig_root_deform_bone(armature)
        if isinstance(root, bpy.types.Bone):
            pose_bone = armature.pose.bones.get(root.name)
            if pose_bone is not None:
                return pose_bone

        for pose_bone in armature.pose.bones:
            if pose_bone.parent is None:
                return pose_bone

        return None

    def _ensure_event_influence_property(self, pose_bone: bpy.types.PoseBone, property_name: str, value: float) -> None:
        pose_bone[property_name] = round_event_influence_value(value)
        pose_bone.id_properties_ui(property_name).update(
            min=0.0,
            max=1.0,
            soft_min=0.0,
            soft_max=1.0,
            description="Animated influence imported from the animation graph",
        )

    def _apply_event_influence_to_pose_bone(
        self,
        blender_animation,
        armature: bpy.types.Object,
        pose_bone: bpy.types.PoseBone,
        property_name: str,
        default_value,
        values,
        start_frame: int,
        frame_count: int,
    ) -> None:
        if pose_bone is None or armature is None or armature.type != "ARMATURE" or not property_name:
            return

        event_values = self._event_influence_values_for_range(values, default_value, start_frame, frame_count)
        if not event_values:
            return

        first_value = event_values[0]
        if all(abs(value - first_value) <= tolerance for value in event_values[1:]):
            return

        self._ensure_event_influence_property(pose_bone, property_name, first_value)

        animation_data = armature.animation_data
        action = animation_data.action if animation_data is not None else None
        slot_identifier = animation_data.last_slot_identifier if animation_data is not None else None
        if action is None or not slot_identifier:
            return

        fcurves = utils.get_fcurves(action, slot_identifier)
        if fcurves is None:
            return

        data_path = pose_bone.path_from_id(f'["{bpy.utils.escape_identifier(property_name)}"]')
        fcurve = fcurves.find(data_path)
        if fcurve is not None:
            fcurves.remove(fcurve)

        fcurve = fcurves.new(data_path=data_path)
        key_options = {'FAST'}
        for frame_offset, value in enumerate(event_values):
            frame = blender_animation.frame_start + start_frame + frame_offset
            keyframe = fcurve.keyframe_points.insert(frame, value, options=key_options)
            keyframe.interpolation = "LINEAR"
        fcurve.update()

    def _resource_section_slice(self, animation_data, boundaries, section_name):
        if not animation_data or not boundaries or section_name not in RESOURCE_SECTION_ORDER:
            return b""

        offset = 0
        sequential_slice = b""
        for current_name in RESOURCE_SECTION_ORDER:
            size = int(boundaries.get(current_name, 0))
            if current_name == section_name:
                end = offset + size
                if size > 0 and 0 <= offset < end <= len(animation_data):
                    sequential_slice = animation_data[offset:end]
                break
            offset += max(size, 0)

        positive_values = [max(int(boundaries.get(name, 0)), 0) for name in RESOURCE_SECTION_ORDER if name in boundaries]
        total_size = sum(positive_values)
        is_non_decreasing = all(next_value >= current_value for current_value, next_value in zip(positive_values, positive_values[1:]))
        looks_like_sizes = bool(sequential_slice) and (
            total_size == len(animation_data)
            or (0 < total_size <= len(animation_data) and not is_non_decreasing)
        )
        if looks_like_sizes:
            return sequential_slice

        section_index = RESOURCE_SECTION_ORDER.index(section_name)
        end = int(boundaries.get(section_name, -1))
        if end >= 0:
            start = 0
            for previous_name in reversed(RESOURCE_SECTION_ORDER[:section_index]):
                if previous_name in boundaries:
                    start = int(boundaries[previous_name])
                    break
            if 0 <= start < end <= len(animation_data):
                return animation_data[start:end]

        if sequential_slice:
            return sequential_slice

        return b""

    def _curve_tangent_component(self, tangent_component, p1, p2):
        tangent = tangent_component / 7.0
        return abs(tangent) * (tangent * 0.300000011920929) + (p2 - p1)

    def _curve_position_scalar(self, time, tangent_1, tangent_2, p1, p2):
        term_1 = (2.0 * (time ** 3.0)) - (3.0 * (time ** 2.0)) + 1.0
        term_2 = (time ** 3.0) - (2.0 * (time ** 2.0)) + time
        term_3 = (3.0 * (time ** 2.0)) - (2.0 * (time ** 3.0))
        term_4 = (time ** 3.0) - (time ** 2.0)
        return (term_1 * p1) + (term_2 * tangent_1) + (term_3 * p2) + (term_4 * tangent_2)

    def _read_scalar_event_curve_track(self, reader, frame_count, key_count, flags, offset, scale):
        values = []
        p1 = 0.0
        p2 = 0.0
        tangent_byte = 0
        current_keyframe = 0
        keyframe_index = 0
        next_keyframe = 0
        keyframes = []

        if (flags & 1) == 0:
            keyframes = [0]
            total = 0
            for _ in range(key_count):
                total += reader.read_u8()
                keyframes.append(total)

        for frame_index in range(frame_count):
            if flags & 1:
                normalized_value = reader.read_s16() / float(0x7FFF)
            else:
                if keyframes and keyframe_index < len(keyframes) and keyframes[keyframe_index] == frame_index and frame_index < frame_count - 1:
                    p1 = reader.read_s16() / float(0x7FFF)
                    tangent_byte = reader.read_u8()
                    p2 = reader.read_s16() / float(0x7FFF)
                    current_keyframe = keyframes[keyframe_index]
                    next_keyframe = keyframes[keyframe_index + 1] if keyframe_index + 1 < len(keyframes) else current_keyframe
                    keyframe_index += 1
                    reader.skip(-2)

                if next_keyframe <= current_keyframe:
                    normalized_value = p2
                else:
                    tangent_1 = self._curve_tangent_component((tangent_byte >> 4) - 7, p1, p2)
                    tangent_2 = self._curve_tangent_component((tangent_byte & 15) - 7, p1, p2)
                    normalized_value = self._curve_position_scalar(
                        (frame_index - current_keyframe) / float(next_keyframe - current_keyframe),
                        tangent_1,
                        tangent_2,
                        p1,
                        p2,
                    )

            values.append(float((normalized_value * scale) + offset))

        return values

    @staticmethod
    def _read_uncompressed_event_track(data, track, sample_format):
        """Decode the 0xff event section, whose tracks contain float samples."""
        reader = BinaryReader(data)
        reader.read_u8()  # Uncompressed section marker.
        tracks = reader.read_u8()
        reader.read_u16()
        metadata = reader.read_u32()
        offsets = reader.read_u32()
        samples_start = offsets + tracks * 4
        if not 12 <= metadata <= metadata + tracks * 2 <= offsets <= samples_start <= len(data):
            raise AnimationResourceBoundsError('Invalid uncompressed animation event section tables')
        if not 0 <= track < tracks:
            raise AnimationResourceBoundsError('Uncompressed animation event track index is out of range')

        frame_count = struct.unpack_from('<H', data, metadata + track * 2)[0]
        record_offsets = struct.unpack_from(f'<{tracks}I', data, offsets)
        start = record_offsets[track]
        limit = min((offset for offset in record_offsets if offset > start), default=len(data))
        limit = min(limit, len(data))
        end = start + frame_count * struct.calcsize(sample_format)
        if not samples_start <= start <= end <= limit:
            raise AnimationResourceBoundsError('Uncompressed animation event samples are truncated')
        samples = list(struct.iter_unpack(sample_format, memoryview(data)[start:end]))
        if any(not math.isfinite(value) for sample in samples for value in sample):
            raise AnimationResourceBoundsError('Uncompressed animation event samples are non-finite')
        return samples

    def _decode_embedded_scalar_event_curve(self, curve_data, data_index, expected_frame_count=0):
        if not curve_data or data_index is None or data_index < 0 or len(curve_data) < 20:
            return None

        reader = BinaryReader(curve_data)
        version = reader.read_u8()
        curve_count = reader.read_u8()
        reader.read_u16()
        metadata_offset = reader.read_u32()
        record_offsets_offset = reader.read_u32()

        if curve_count <= 0:
            curve_count = version
        if curve_count <= 0 or data_index >= curve_count:
            return None

        metadata_entry_offset = metadata_offset + (data_index * 4)
        record_offset_entry = record_offsets_offset + (data_index * 4)
        if metadata_entry_offset + 2 > len(curve_data) or record_offset_entry + 4 > len(curve_data):
            return None

        reader.seek(metadata_entry_offset)
        metadata_frame_count = reader.read_u16()
        reader.seek(record_offset_entry)
        record_offset = reader.read_u32()

        if expected_frame_count:
            frame_count = expected_frame_count
        elif metadata_frame_count > 0:
            frame_count = metadata_frame_count
        elif metadata_frame_count >= 0:
            frame_count = metadata_frame_count + 1
        else:
            frame_count = 0

        if frame_count <= 0 or record_offset < 0 or record_offset + 16 > len(curve_data):
            return None

        reader.seek(record_offset)
        reader.read_u16()
        key_count = reader.read_u16()
        flags = reader.read_u8()
        reader.read_u8()
        reader.read_u16()
        offset = reader.read_f32()
        scale = reader.read_f32()

        return self._read_scalar_event_curve_track(reader, frame_count, key_count, flags, offset, scale)

    def _decode_scalar_event_curve(self, tag_animation: Animation, data_index, expected_frame_count=0):
        if data_index is None or data_index < 0:
            return None

        if tag_animation.resource_group < 0 or tag_animation.resource_group_member < 0:
            return None

        animation_data = None
        boundaries = {}
        frame_count = int(expected_frame_count or 0)

        source_member = self._get_source_animation_resource_member(tag_animation.resource_group, tag_animation.resource_group_member)

        if source_member is not None:
            animation_data = source_member.animation_data
            frame_count = source_member.frame_count or frame_count
            boundaries = getattr(source_member, "section_boundaries", {}) or {}

        curve_data = self._resource_section_slice(animation_data, boundaries, "compressed_event_curve")
        if not curve_data:
            return None

        embedded_values = self._decode_embedded_scalar_event_curve(curve_data, data_index, expected_frame_count)
        if embedded_values:
            return embedded_values

        if frame_count <= 0:
            return None

        codec_type = curve_data[0]
        if codec_type == int(AnimationCodecType.CURVE):
            codec = CurveCodec(frame_count)
        elif codec_type == int(AnimationCodecType.REVISED_CURVE):
            codec = RevisedCurveCodec(frame_count)
        else:
            return None

        codec.read(BinaryReader(curve_data))

        if 0 <= data_index < len(codec.scales):
            values = codec.scales[data_index]
            if values:
                return [float(value) for value in values]

        if 0 <= data_index < len(codec.translations):
            values = codec.translations[data_index]
            if values:
                return [float(value.x) for value in values]

        return None

    def _read_animation_resource_section_data(self, tag_animation: Animation, section_name):
        if section_name not in RESOURCE_SECTION_ORDER:
            return b"", 0

        if tag_animation.resource_group < 0 or tag_animation.resource_group_member < 0:
            return b"", 0

        frame_count = 0
        animation_data = None
        boundaries = {}

        source_member = self._get_source_animation_resource_member(tag_animation.resource_group, tag_animation.resource_group_member)

        if source_member is not None:
            animation_data = source_member.animation_data
            frame_count = source_member.frame_count or frame_count
            boundaries = getattr(source_member, "section_boundaries", {}) or {}

        return self._resource_section_slice(animation_data, boundaries, section_name), frame_count

    def _decode_embedded_curve_section_info(self, curve_data):
        if not curve_data or len(curve_data) < 20:
            return None

        reader = BinaryReader(curve_data)
        version = reader.read_u8()
        track_count = reader.read_u8()
        reader.read_u16()
        metadata_offset = reader.read_u32()
        record_offsets_offset = reader.read_u32()

        if track_count <= 0:
            track_count = version

        if track_count <= 0:
            return None

        metadata_size = max(record_offsets_offset - metadata_offset, 0)
        available_metadata_entries = metadata_size // 2
        if available_metadata_entries <= 0:
            return None

        track_count = min(track_count, available_metadata_entries)
        if record_offsets_offset + (track_count * 4) > len(curve_data):
            return None

        frame_counts = []
        record_offsets = []
        for track_index in range(track_count):
            reader.seek(metadata_offset + (track_index * 2))
            frame_counts.append(reader.read_u16())
            reader.seek(record_offsets_offset + (track_index * 4))
            record_offsets.append(reader.read_u32())

        return {
            "frame_counts": frame_counts,
            "record_offsets": record_offsets,
            "track_count": track_count,
        }

    @staticmethod
    def _read_embedded_curve_keys(reader, codec, key_count, flags):
        if flags & 1:
            return []
        keyframes = codec._read_curve_keyframe_data(key_count, reader)
        if (len(keyframes) < 2 or keyframes[-1] < codec.frame_count - 1
                or any(left >= right for left, right in zip(keyframes, keyframes[1:]))):
            raise AnimationResourceBoundsError('Animation curve keys do not cover the requested frames')
        return keyframes

    def _decode_embedded_rotation_curve_track(self, curve_data, data_index, expected_frame_count=0):
        if data_index is None or data_index < 0:
            return None

        info = self._decode_embedded_curve_section_info(curve_data)
        if info is None or data_index >= info["track_count"]:
            return None

        metadata_frame_count = info["frame_counts"][data_index]
        record_offset = info["record_offsets"][data_index]
        frame_count = expected_frame_count or metadata_frame_count or 0
        if frame_count <= 0 or record_offset < 0 or record_offset + 8 > len(curve_data):
            return None

        reader = BinaryReader(curve_data)
        codec = CurveCodec(frame_count)
        reader.seek(record_offset)
        reader.read_u16()
        key_count = reader.read_u16()
        flags = reader.read_u8()
        reader.read_u8()
        reader.read_s16()
        keyframes = self._read_embedded_curve_keys(reader, codec, key_count, flags)
        return [value.copy() for value in codec._read_curve_rotations(reader, keyframes, flags)]

    def _decode_embedded_translation_curve_track(self, curve_data, data_index, expected_frame_count=0, apply_scale_100=True):
        if data_index is None or data_index < 0:
            return None

        info = self._decode_embedded_curve_section_info(curve_data)
        if info is None or data_index >= info["track_count"]:
            return None

        metadata_frame_count = info["frame_counts"][data_index]
        record_offset = info["record_offsets"][data_index]
        frame_count = expected_frame_count or metadata_frame_count or 0
        if frame_count <= 0 or record_offset < 0 or record_offset + 24 > len(curve_data):
            return None

        reader = BinaryReader(curve_data)
        codec = CurveCodec(frame_count)
        reader.seek(record_offset)
        reader.read_u16()
        key_count = reader.read_u16()
        flags = reader.read_u8()
        reader.read_u8()
        reader.read_u16()
        offset_x = reader.read_f32()
        offset_y = reader.read_f32()
        offset_z = reader.read_f32()
        scale = reader.read_f32()
        keyframes = self._read_embedded_curve_keys(reader, codec, key_count, flags)
        return [
            value.copy()
            for value in codec._read_curve_translations(
                reader,
                keyframes,
                flags,
                offset_x,
                offset_y,
                offset_z,
                scale,
                apply_scale_100,
            )
        ]

    def _decode_embedded_scale_curve_track(self, curve_data, data_index, expected_frame_count=0):
        if data_index is None or data_index < 0:
            return None

        info = self._decode_embedded_curve_section_info(curve_data)
        if info is None or data_index >= info["track_count"]:
            return None

        metadata_frame_count = info["frame_counts"][data_index]
        record_offset = info["record_offsets"][data_index]
        frame_count = expected_frame_count or metadata_frame_count or 0
        if frame_count <= 0 or record_offset < 0 or record_offset + 16 > len(curve_data):
            return None

        reader = BinaryReader(curve_data)
        codec = CurveCodec(frame_count)
        reader.seek(record_offset)
        reader.read_u16()
        key_count = reader.read_u16()
        flags = reader.read_u8()
        reader.read_u8()
        reader.read_u16()
        offset = reader.read_f32()
        scale = reader.read_f32()
        keyframes = self._read_embedded_curve_keys(reader, codec, key_count, flags)
        return [float(value) for value in codec._read_curve_scales(reader, keyframes, flags, offset, scale)]

    def _decode_ik_weight_curve(self, tag_animation, data_index, expected_frame_count=0):
        if data_index is None or data_index < 0:
            return None

        curve_data, _ = self._read_animation_resource_section_data(tag_animation, "ik_chain_control_data")
        if not curve_data:
            return None

        if curve_data[0] == UNCOMPRESSED_EVENT_TRACK_VERSION:
            return [value for (value,) in self._read_uncompressed_event_track(curve_data, data_index, '<f')]
        return self._decode_embedded_scale_curve_track(curve_data, data_index, expected_frame_count)

    def _decode_ik_effector_transform(self, tag_animation, data_index, expected_frame_count=0):
        if data_index is None or data_index < 0:
            return None

        curve_data, _ = self._read_animation_resource_section_data(tag_animation, "ik_chain_event_data")
        if not curve_data:
            return None

        if curve_data[0] == UNCOMPRESSED_EVENT_TRACK_VERSION:
            samples = self._read_uncompressed_event_track(curve_data, data_index, '<8f')
            return [(Vector((x, y, z)) * 100.0, Quaternion((qw, qx, qy, qz)).normalized(), scale)
                    for qx, qy, qz, qw, x, y, z, scale in samples]

        rotations = self._decode_embedded_rotation_curve_track(curve_data, data_index, expected_frame_count)
        translations = self._decode_embedded_translation_curve_track(curve_data, data_index + 1, expected_frame_count)
        scales = self._decode_embedded_scale_curve_track(curve_data, data_index + 2, expected_frame_count)
        if rotations is None and translations is None and scales is None:
            return None

        sample_count = max(
            len(rotations or ()),
            len(translations or ()),
            len(scales or ()),
            max(int(expected_frame_count), 0),
        )
        if sample_count <= 0:
            return None

        if rotations is None:
            rotations = [Quaternion((1.0, 0.0, 0.0, 0.0)) for _ in range(sample_count)]
        if translations is None:
            translations = [Vector((0.0, 0.0, 0.0)) for _ in range(sample_count)]
        if scales is None:
            scales = [1.0 for _ in range(sample_count)]

        transforms = []
        for sample_index in range(sample_count):
            rotation = rotations[min(sample_index, len(rotations) - 1)].copy()
            translation = translations[min(sample_index, len(translations) - 1)].copy()
            scale = float(scales[min(sample_index, len(scales) - 1)])
            transforms.append((translation, rotation, scale))
        return transforms

    def _decode_ik_pole_point(self, tag_animation, data_index, expected_frame_count=0):
        if data_index is None or data_index < 0:
            return None

        curve_data, _ = self._read_animation_resource_section_data(tag_animation, "ik_chain_pole_vector_data")
        if not curve_data:
            return None

        if curve_data[0] == UNCOMPRESSED_EVENT_TRACK_VERSION:
            translations = [Vector(value) * 100.0 for value in
                            self._read_uncompressed_event_track(curve_data, data_index, '<3f')]
        else:
            translations = self._decode_embedded_translation_curve_track(curve_data, data_index, expected_frame_count)
        if translations is None:
            return None

        identity = Quaternion((1.0, 0.0, 0.0, 0.0))
        return [(translation.copy(), identity.copy(), 1.0) for translation in translations]

    def _ik_chain_target_bone_name(self, ik_chain_name: str, target_kind: str):
        return f"{ik_chain_name}_{target_kind}_target"

    def _find_ik_chain_target_bone(
        self,
        armature: bpy.types.Object,
        ik_chain_name: str,
        target_kind: str,
        create_if_missing: bool = False,
    ):
        if armature is None or armature.type != "ARMATURE" or armature.pose is None:
            return None

        bone_name = self._ik_chain_target_bone_name(ik_chain_name, target_kind)
        pose_bone = armature.pose.bones.get(bone_name)
        if pose_bone is None and create_if_missing:
            self._ensure_ik_chain_target_bones(armature, [(ik_chain_name, target_kind)])
            pose_bone = armature.pose.bones.get(bone_name)

        return pose_bone

    def _find_ik_proxy_marker_bone(self, armature: bpy.types.Object, ik_chain_name: str, pole=False, create_if_missing: bool = False):
        return self._find_ik_chain_target_bone(armature, ik_chain_name, "pole" if pole else "proxy", create_if_missing=create_if_missing)

    def _set_ik_pole_vector_bone(self, blender_event, bone_name: str):
        pole_bone_name = bone_name or ""
        if hasattr(blender_event, "ik_pole_vector_bone"):
            blender_event.ik_pole_vector_bone = pole_bone_name
            return

        blender_event["ik_pole_vector_bone"] = pole_bone_name

    def _find_ik_chain_definition(self, ik_chain_name: str):
        for chain in self.scene_nwo.ik_chains:
            if chain.name == ik_chain_name:
                return chain
        return None

    def _find_pose_bone_by_name(self, armature: bpy.types.Object, bone_name: str):
        if not bone_name:
            return None

        pose_bone = armature.pose.bones.get(bone_name)
        if pose_bone is not None:
            return pose_bone

        stripped_name = utils.remove_node_prefix(bone_name)
        for candidate in armature.pose.bones:
            if utils.remove_node_prefix(candidate.name) == stripped_name:
                return candidate

        return None

    def _matrix_from_transform_sample(self, location: Vector, rotation: Quaternion, scale: float):
        return Matrix.LocRotScale(location, rotation, Vector.Fill(3, float(scale)))

    def _matrix_to_transform_sample(self, matrix: Matrix):
        location, rotation, scale = matrix.decompose()
        scale_value = (scale.x + scale.y + scale.z) / 3.0
        return location.copy(), rotation.copy(), float(scale_value)

    def _relative_ik_sample_matrix(self, sample):
        location, rotation, scale = sample
        scene_location = location.copy() * import_transform.scale_factor(self.scene_nwo)
        return self._matrix_from_transform_sample(scene_location, rotation, scale)

    def _object_space_ik_sample_matrix(self, sample):
        matrix = self._matrix_from_transform_sample(*sample)
        return import_transform.armature_bone_matrix(matrix, self.scene_nwo, root=True)

    def _rotation_angle_delta(self, first: Quaternion, second: Quaternion):
        a = first.copy()
        b = second.copy()
        if a.magnitude <= tolerance:
            a = Quaternion((1.0, 0.0, 0.0, 0.0))
        else:
            a.normalize()
        if b.magnitude <= tolerance:
            b = Quaternion((1.0, 0.0, 0.0, 0.0))
        else:
            b.normalize()
        return a.rotation_difference(b).angle

    def _pose_bone_matches_transform_samples(
        self,
        blender_animation,
        pose_bone: bpy.types.PoseBone,
        fcurve_map,
        start_frame: int,
        samples,
        location_tolerance: float,
        rotation_tolerance: float,
        scale_tolerance: float,
    ):
        if not samples:
            return False

        for sample_index, (sample_location, sample_rotation, sample_scale) in enumerate(samples):
            frame = blender_animation.frame_start + start_frame + sample_index
            matrix_cache = {}
            bone_matrix = self._sample_pose_bone_matrix_from_action(
                pose_bone,
                frame,
                fcurve_map,
                matrix_cache,
            )
            bone_location, bone_rotation, bone_scale = bone_matrix.decompose()
            bone_scale_value = (bone_scale.x + bone_scale.y + bone_scale.z) / 3.0

            if (bone_location - sample_location).length > location_tolerance:
                return False
            if self._rotation_angle_delta(bone_rotation, sample_rotation) > rotation_tolerance:
                return False
            if abs(float(bone_scale_value) - float(sample_scale)) > scale_tolerance:
                return False

        return True

    def _find_bone_matching_transform_samples(
        self,
        blender_animation,
        armature: bpy.types.Object,
        event,
        start_frame: int,
        samples,
        sample_start_index: int = 0,
    ):
        if not samples or armature is None or armature.type != "ARMATURE" or armature.pose is None:
            return None

        sample_start_index = max(int(sample_start_index), 0)
        if sample_start_index >= len(samples):
            return None
        if sample_start_index:
            samples = samples[sample_start_index:]
            start_frame += sample_start_index

        animation_data = armature.animation_data
        action = animation_data.action if animation_data is not None else None
        slot_identifier = animation_data.last_slot_identifier if animation_data is not None else None
        if action is None:
            return None

        fcurve_map = self._action_pose_fcurve_map(action, slot_identifier)
        if not fcurve_map:
            return None

        # Use a slightly wider tolerance so tiny reconstruction noise doesn't force
        # unnecessary proxy target animation.
        location_tolerance = max(utils.blender_scale(5.0e-3), tolerance * 10.0)
        rotation_tolerance = 3.5e-2
        scale_tolerance = 7.5e-3

        chain = self._find_ik_chain_definition(event.get("ik_chain", ""))
        preferred_names = []
        if chain is not None:
            preferred_names.extend([
                getattr(chain, "effector_node", ""),
                getattr(chain, "start_node", ""),
            ])

        preferred_bone_names = set()
        for preferred in preferred_names:
            preferred_bone = self._find_pose_bone_by_name(armature, preferred)
            if preferred_bone is not None:
                preferred_bone_names.add(preferred_bone.name)

        matches = []
        for pose_bone in armature.pose.bones:
            bone_name = pose_bone.name
            if bone_name.endswith("_proxy_target") or bone_name.endswith("_pole_target"):
                continue

            data_bone = armature.data.bones.get(bone_name)
            is_deform = bool(data_bone is not None and data_bone.use_deform)
            if not is_deform and bone_name not in preferred_bone_names:
                continue

            if self._pose_bone_matches_transform_samples(
                blender_animation,
                pose_bone,
                fcurve_map,
                start_frame,
                samples,
                location_tolerance,
                rotation_tolerance,
                scale_tolerance,
            ):
                matches.append(pose_bone.name)

        if not matches:
            return None

        if len(matches) == 1:
            return matches[0]

        for preferred in preferred_names:
            preferred_bone = self._find_pose_bone_by_name(armature, preferred)
            if preferred_bone is not None and preferred_bone.name in matches:
                return preferred_bone.name

        return None

    def _object_space_samples_to_local_samples(self, armature: bpy.types.Object, samples):
        parent_inverse = armature.matrix_world.inverted_safe()
        local_samples = []
        for sample in samples:
            world_matrix = self._object_space_ik_sample_matrix(sample)
            local_matrix = parent_inverse @ world_matrix
            local_samples.append(self._matrix_to_transform_sample(local_matrix))

        return local_samples
    
    def _evaluate_fcurve(self, fcurve, frame: float, default):
        if fcurve is None:
            return default
        return fcurve.evaluate(frame)

    def _action_pose_fcurve_map(self, action: bpy.types.Action, slot_identifier: str | None):
        fcurve_map = {}
        if action is None:
            return fcurve_map

        fcurves = utils.get_fcurves(action, slot_identifier)
        if not fcurves:
            return fcurve_map

        for fcurve in fcurves:
            fcurve_map[(fcurve.data_path, fcurve.array_index)] = fcurve

        return fcurve_map

    def _sample_pose_bone_basis_from_action(
        self,
        pose_bone: bpy.types.PoseBone,
        frame: float,
        fcurve_map,
    ):
        bone_name = pose_bone.name

        loc_defaults = pose_bone.location
        rot_defaults = pose_bone.rotation_quaternion
        scale_defaults = pose_bone.scale

        loc_path = f'pose.bones["{bone_name}"].location'
        rot_path = f'pose.bones["{bone_name}"].rotation_quaternion'
        scale_path = f'pose.bones["{bone_name}"].scale'

        location = Vector((
            self._evaluate_fcurve(fcurve_map.get((loc_path, 0)), frame, loc_defaults.x),
            self._evaluate_fcurve(fcurve_map.get((loc_path, 1)), frame, loc_defaults.y),
            self._evaluate_fcurve(fcurve_map.get((loc_path, 2)), frame, loc_defaults.z),
        ))

        rotation = Quaternion((
            self._evaluate_fcurve(fcurve_map.get((rot_path, 0)), frame, rot_defaults.w),
            self._evaluate_fcurve(fcurve_map.get((rot_path, 1)), frame, rot_defaults.x),
            self._evaluate_fcurve(fcurve_map.get((rot_path, 2)), frame, rot_defaults.y),
            self._evaluate_fcurve(fcurve_map.get((rot_path, 3)), frame, rot_defaults.z),
        ))
        if rotation.magnitude <= tolerance:
            rotation = Quaternion((1.0, 0.0, 0.0, 0.0))
        else:
            rotation.normalize()

        scale = Vector((
            self._evaluate_fcurve(fcurve_map.get((scale_path, 0)), frame, scale_defaults.x),
            self._evaluate_fcurve(fcurve_map.get((scale_path, 1)), frame, scale_defaults.y),
            self._evaluate_fcurve(fcurve_map.get((scale_path, 2)), frame, scale_defaults.z),
        ))

        return Matrix.LocRotScale(location, rotation, scale)

    def _sample_pose_bone_matrix_from_action(
        self,
        pose_bone: bpy.types.PoseBone,
        frame: float,
        fcurve_map,
        matrix_cache,
    ):
        cached = matrix_cache.get(pose_bone.name)
        if cached is not None:
            return cached

        basis_matrix = self._sample_pose_bone_basis_from_action(pose_bone, frame, fcurve_map)
        bone_rest_matrix = pose_bone.bone.matrix_local

        if pose_bone.parent is None:
            pose_matrix = bone_rest_matrix @ basis_matrix
        else:
            parent_pose_matrix = self._sample_pose_bone_matrix_from_action(
                pose_bone.parent,
                frame,
                fcurve_map,
                matrix_cache,
            )
            local_rest_matrix = pose_bone.parent.bone.matrix_local.inverted_safe() @ bone_rest_matrix
            pose_matrix = parent_pose_matrix @ local_rest_matrix @ basis_matrix

        matrix_cache[pose_bone.name] = pose_matrix
        return pose_matrix

    def _reconstruct_ik_proxy_target_samples(
        self,
        blender_animation,
        armature: bpy.types.Object,
        event,
        proxy_space_samples,
        start_frame: int,
        synthesize_leading_base_sample: bool = False,
        use_identity_overlay_reference: bool = False,
    ):
        chain = self._find_ik_chain_definition(event.get("ik_chain", ""))
        if chain is None:
            utils.print_warning(f"Could not reconstruct IK proxy target for [{event.get('name', 'unknown')}]: chain [{event.get('ik_chain', '')}] is missing")
            return None, False

        effector_bone = self._find_pose_bone_by_name(armature, getattr(chain, "effector_node", ""))
        if effector_bone is None:
            utils.print_warning(f"Could not reconstruct IK proxy target for [{event.get('name', 'unknown')}]: effector bone [{getattr(chain, 'effector_node', '')}] is missing")
            return None, False

        animation_data = armature.animation_data
        action = animation_data.action if animation_data is not None else None
        slot_identifier = animation_data.last_slot_identifier if animation_data is not None else None

        if action is None:
            utils.print_warning(f"Could not reconstruct IK proxy target for [{event.get('name', 'unknown')}]: armature has no active action")
            return None, False

        fcurve_map = self._action_pose_fcurve_map(action, slot_identifier)
        armature_world_inverse = armature.matrix_world.inverted_safe()
        reconstructed_samples = []
        prepended_base_sample = False

        for sample_index, sample in enumerate(proxy_space_samples):
            frame = blender_animation.frame_start + start_frame + sample_index
            matrix_cache = {}

            effector_pose_matrix = self._sample_pose_bone_matrix_from_action(
                effector_bone,
                frame,
                fcurve_map,
                matrix_cache,
            )
            effector_world = armature.matrix_world @ effector_pose_matrix

            proxy_space_matrix = self._relative_ik_sample_matrix(sample)
            proxy_world = effector_world @ proxy_space_matrix.inverted_safe()
            proxy_local = armature_world_inverse @ proxy_world
            reconstructed_samples.append(self._matrix_to_transform_sample(proxy_local))

        if synthesize_leading_base_sample and reconstructed_samples and start_frame > 0:
            base_frame = blender_animation.frame_start
            first_overlay_frame = blender_animation.frame_start + start_frame
            if first_overlay_frame > base_frame:
                base_cache = {}
                effector_base_pose = self._sample_pose_bone_matrix_from_action(
                    effector_bone,
                    base_frame,
                    fcurve_map,
                    base_cache,
                )
                # Tool stores overlay IK as proxy-space effector deltas from the
                # frame-0 proxy/effector reference. Make the imported proxy share
                # the effector's frame-0 pose so re-exporting preserves those
                # decoded deltas instead of inventing a shifted reference.
                if use_identity_overlay_reference:
                    base_proxy_local_matrix = effector_base_pose.copy()
                else:
                    overlay_cache = {}
                    effector_first_overlay_pose = self._sample_pose_bone_matrix_from_action(
                        effector_bone,
                        first_overlay_frame,
                        fcurve_map,
                        overlay_cache,
                    )

                    effector_base_world = armature.matrix_world @ effector_base_pose
                    effector_first_overlay_world = armature.matrix_world @ effector_first_overlay_pose
                    effector_delta = effector_first_overlay_world.translation - effector_base_world.translation

                    first_proxy_local_matrix = self._matrix_from_transform_sample(*reconstructed_samples[0])
                    first_proxy_world_matrix = armature.matrix_world @ first_proxy_local_matrix
                    base_proxy_world_matrix = first_proxy_world_matrix.copy()
                    base_proxy_world_matrix.translation = base_proxy_world_matrix.translation - effector_delta
                    base_proxy_local_matrix = armature_world_inverse @ base_proxy_world_matrix
                reconstructed_samples.insert(0, self._matrix_to_transform_sample(base_proxy_local_matrix))
                prepended_base_sample = True

        return reconstructed_samples, prepended_base_sample

    def _create_object_action_track(self, blender_animation, obj: bpy.types.Object, action_name: str):
        action = bpy.data.actions.new(action_name)
        slot = action.slots.new("OBJECT", obj.name)
        action.use_frame_range = True
        action.frame_start = 1.0
        action.frame_end = float(blender_animation.frame_end)

        obj.animation_data_create()
        obj.animation_data.last_slot_identifier = slot.identifier
        obj.animation_data.action = action

        track = blender_animation.action_tracks.add()
        track.object = obj
        track.action = action

        return action, slot

    def _apply_object_transform_samples(self, blender_animation, obj: bpy.types.Object, action_name: str, start_frame: int, samples):
        if not samples:
            return None

        action, slot = self._create_object_action_track(blender_animation, obj, action_name)
        fcurves = utils.get_fcurves(action, slot)
        if fcurves:
            fcurves.clear()

        loc_x = fcurves.new(data_path='location', index=0)
        loc_y = fcurves.new(data_path='location', index=1)
        loc_z = fcurves.new(data_path='location', index=2)
        rot_w = fcurves.new(data_path='rotation_quaternion', index=0)
        rot_x = fcurves.new(data_path='rotation_quaternion', index=1)
        rot_y = fcurves.new(data_path='rotation_quaternion', index=2)
        rot_z = fcurves.new(data_path='rotation_quaternion', index=3)
        sca_x = fcurves.new(data_path='scale', index=0)
        sca_y = fcurves.new(data_path='scale', index=1)
        sca_z = fcurves.new(data_path='scale', index=2)

        key_options = {'FAST'}

        for frame_offset, (location, rotation, scale) in enumerate(samples):
            obj.location = location
            obj.rotation_quaternion = rotation
            obj.scale = Vector.Fill(3, scale)
            frame = blender_animation.frame_start + start_frame + frame_offset
            obj.keyframe_insert(data_path="location", frame=frame)
            obj.keyframe_insert(data_path="rotation_quaternion", frame=frame)
            obj.keyframe_insert(data_path="scale", frame=frame)

            loc_x.keyframe_points.insert(frame, location.x, options=key_options)
            loc_y.keyframe_points.insert(frame, location.y, options=key_options)
            loc_z.keyframe_points.insert(frame, location.z, options=key_options)
            rot_w.keyframe_points.insert(frame, rotation.w, options=key_options)
            rot_x.keyframe_points.insert(frame, rotation.x, options=key_options)
            rot_y.keyframe_points.insert(frame, rotation.y, options=key_options)
            rot_z.keyframe_points.insert(frame, rotation.z, options=key_options)
            sca_x.keyframe_points.insert(frame, scale, options=key_options)
            sca_y.keyframe_points.insert(frame, scale, options=key_options)
            sca_z.keyframe_points.insert(frame, scale, options=key_options)

        if fcurves:
            for fcurve in fcurves:
                for keyframe in fcurve.keyframe_points:
                    keyframe.interpolation = "LINEAR"

        return action

    def _apply_pose_bone_transform_samples(
        self,
        blender_animation,
        armature: bpy.types.Object,
        pose_bone: bpy.types.PoseBone,
        start_frame: int,
        samples,
    ):
        if not samples or armature is None or armature.type != "ARMATURE" or pose_bone is None:
            return None

        animation_data = armature.animation_data
        action = animation_data.action if animation_data is not None else None
        if action is None:
            return None

        slot_identifier = animation_data.last_slot_identifier if animation_data is not None else None
        if not slot_identifier and action.slots:
            slot_identifier = action.slots[0].identifier
            if animation_data is not None:
                animation_data.last_slot_identifier = slot_identifier

        fcurves = utils.get_fcurves(action, slot_identifier)
        if fcurves is None:
            return None

        bone_name = pose_bone.name
        loc_path = f'pose.bones["{bone_name}"].location'
        rot_path = f'pose.bones["{bone_name}"].rotation_quaternion'
        scale_path = f'pose.bones["{bone_name}"].scale'

        def ensure_fcurve(data_path: str, index: int):
            curve = fcurves.find(data_path=data_path, index=index)
            if curve is None:
                curve = fcurves.new(data_path=data_path, index=index)
            return curve

        loc_x = ensure_fcurve(loc_path, 0)
        loc_y = ensure_fcurve(loc_path, 1)
        loc_z = ensure_fcurve(loc_path, 2)
        rot_w = ensure_fcurve(rot_path, 0)
        rot_x = ensure_fcurve(rot_path, 1)
        rot_y = ensure_fcurve(rot_path, 2)
        rot_z = ensure_fcurve(rot_path, 3)
        sca_x = ensure_fcurve(scale_path, 0)
        sca_y = ensure_fcurve(scale_path, 1)
        sca_z = ensure_fcurve(scale_path, 2)

        fcurve_map = self._action_pose_fcurve_map(action, slot_identifier)
        key_options = {"FAST"}
        rest_matrix = pose_bone.bone.matrix_local
        rest_inverse = rest_matrix.inverted_safe()
        local_rest_inverse = None
        if pose_bone.parent is not None:
            local_rest_matrix = pose_bone.parent.bone.matrix_local.inverted_safe() @ rest_matrix
            local_rest_inverse = local_rest_matrix.inverted_safe()

        for frame_offset, sample in enumerate(samples):
            frame = blender_animation.frame_start + start_frame + frame_offset
            sample_pose_matrix = self._matrix_from_transform_sample(*sample)
            if pose_bone.parent is None:
                basis_matrix = rest_inverse @ sample_pose_matrix
            else:
                matrix_cache = {}
                parent_pose_matrix = self._sample_pose_bone_matrix_from_action(
                    pose_bone.parent,
                    frame,
                    fcurve_map,
                    matrix_cache,
                )
                basis_matrix = local_rest_inverse @ parent_pose_matrix.inverted_safe() @ sample_pose_matrix

            location, rotation, scale = basis_matrix.decompose()
            if rotation.magnitude <= tolerance:
                rotation = Quaternion((1.0, 0.0, 0.0, 0.0))
            else:
                rotation.normalize()

            loc_x.keyframe_points.insert(frame, location.x, options=key_options)
            loc_y.keyframe_points.insert(frame, location.y, options=key_options)
            loc_z.keyframe_points.insert(frame, location.z, options=key_options)
            rot_w.keyframe_points.insert(frame, rotation.w, options=key_options)
            rot_x.keyframe_points.insert(frame, rotation.x, options=key_options)
            rot_y.keyframe_points.insert(frame, rotation.y, options=key_options)
            rot_z.keyframe_points.insert(frame, rotation.z, options=key_options)
            sca_x.keyframe_points.insert(frame, scale.x, options=key_options)
            sca_y.keyframe_points.insert(frame, scale.y, options=key_options)
            sca_z.keyframe_points.insert(frame, scale.z, options=key_options)

        for fcurve in (loc_x, loc_y, loc_z, rot_w, rot_x, rot_y, rot_z, sca_x, sca_y, sca_z):
            for keyframe in fcurve.keyframe_points:
                keyframe.interpolation = "LINEAR"

        return action

    def _import_ik_event_controls(self, tag_animation, blender_animation, blender_event, event, armature: bpy.types.Object, imported_actions: list):
        imported_start_frame = event["start_frame"] + self._imported_animation_frame_offset(tag_animation)
        effector_samples = event.get("ik_effector_transforms") or []
        if effector_samples:
            reconstructed_proxy_marker_samples, prepended_base_sample = self._reconstruct_ik_proxy_target_samples(
                blender_animation,
                armature,
                event,
                effector_samples,
                imported_start_frame,
                synthesize_leading_base_sample=tag_animation.animation_type in {AnimationType.OVERLAY, AnimationType.REPLACEMENT},
                use_identity_overlay_reference=tag_animation.animation_type == AnimationType.OVERLAY,
            )
            proxy_action_start_frame = imported_start_frame - 1 if prepended_base_sample else imported_start_frame
            proxy_marker_samples = reconstructed_proxy_marker_samples
            if not proxy_marker_samples:
                utils.print_warning(f"Falling back to raw IK proxy samples for [{event['name']}]")
                proxy_marker_samples = [
                    self._matrix_to_transform_sample(self._relative_ik_sample_matrix(sample))
                    for sample in effector_samples
                ]
                proxy_action_start_frame = imported_start_frame
            matching_sample_start_index = 0
            if (
                prepended_base_sample
                and tag_animation.animation_type == AnimationType.OVERLAY
                and len(proxy_marker_samples) > 1
            ):
                matching_sample_start_index = 1

            matching_bone_name = self._find_bone_matching_transform_samples(
                blender_animation,
                armature,
                event,
                proxy_action_start_frame,
                proxy_marker_samples,
                sample_start_index=matching_sample_start_index,
            )

            if matching_bone_name:
                chain = self._find_ik_chain_definition(event.get("ik_chain", ""))
                effector_bone_name = None
                if chain is not None:
                    effector_pose_bone = self._find_pose_bone_by_name(armature, getattr(chain, "effector_node", ""))
                    if effector_pose_bone is not None:
                        effector_bone_name = effector_pose_bone.name

                if effector_bone_name is not None and matching_bone_name == effector_bone_name:
                    blender_event.ik_target_marker = None
                    blender_event.ik_target_marker_bone = ""
                else:
                    blender_event.ik_target_marker = armature
                    blender_event.ik_target_marker_bone = matching_bone_name
            else:
                proxy_target_bone = self._find_ik_proxy_marker_bone(
                    armature,
                    event["ik_chain"],
                    create_if_missing=True,
                )
                if proxy_target_bone is None:
                    utils.print_warning(f"Could not find IK proxy target bone for [{event['name']}] chain [{event['ik_chain']}]")
                    blender_event.ik_target_marker = None
                    blender_event.ik_target_marker_bone = ""
                    proxy_target_bone = None
                else:
                    blender_event.ik_target_marker = armature
                    blender_event.ik_target_marker_bone = proxy_target_bone.name

                if proxy_target_bone is None:
                    proxy_marker_samples = []

            if blender_event.ik_target_marker_bone and blender_event.ik_target_marker_bone.endswith("_proxy_target"):
                self._apply_pose_bone_transform_samples(
                    blender_animation,
                    armature,
                    armature.pose.bones.get(blender_event.ik_target_marker_bone),
                    proxy_action_start_frame,
                    proxy_marker_samples,
                )

        pole_samples = event.get("ik_pole_transforms") or []
        if pole_samples:
            pole_target_bone = self._find_ik_proxy_marker_bone(
                armature,
                event["ik_chain"],
                pole=True,
                create_if_missing=True,
            )
            if pole_target_bone is None:
                utils.print_warning(f"Could not find IK pole target bone for [{event['name']}] chain [{event['ik_chain']}]")
            else:
                blender_event.ik_pole_vector = armature
                self._set_ik_pole_vector_bone(blender_event, pole_target_bone.name)
                pole_target_samples = self._object_space_samples_to_local_samples(armature, pole_samples)
                self._apply_pose_bone_transform_samples(
                    blender_animation,
                    armature,
                    pole_target_bone,
                    imported_start_frame,
                    pole_target_samples,
                )

        influence_values = event.get("values")
        blender_event.event_value = self._event_influence_values_for_range(
            influence_values,
            event["default_value"],
            imported_start_frame,
            event["frame_count"],
        )[0]
        self._apply_event_influence_to_pose_bone(
            blender_animation,
            armature,
            self._root_pose_bone(armature),
            self._event_influence_property_name(event["event_type"], ik_chain=event["ik_chain"]),
            event["default_value"],
            influence_values,
            imported_start_frame,
            event["frame_count"],
        )

    def _collect_regular_animation_events(self, tag_animation: Animation, *, scalar_events=True, ik_events=True,
                                          ik_chain_names=None, ik_target_usages=None):
        valid_ik_chain_names = ik_chain_names
        if valid_ik_chain_names is None:
            valid_ik_chain_names = {chain.name for chain in self.scene_nwo.ik_chains
                                    if chain.start_node and chain.effector_node}
        scalar_curve_cache = {}
        ik_weight_curve_cache = {}
        ik_effector_curve_cache = {}
        ik_pole_curve_cache = {}

        def curve_values(cache, decoder, description, data_index, frame_count):
            if data_index < 0:
                return None
            key = data_index, max(int(frame_count), 0)
            if key not in cache:
                try:
                    cache[key] = decoder(tag_animation, *key)
                except AnimationResourceBoundsError as error:
                    utils.print_warning(
                        f'{self.path}: {tag_animation.name.tag_name}: {description} '
                        f'curve {data_index} is unavailable: {error}')
                    cache[key] = None
            return cache[key]

        tag_events = []

        # Reach graphs can store function slots as standalone mapping curves.
        function_events = tag_animation.shared_element.SelectField('animation object functions')
        for element in function_events.Elements if scalar_events and function_events is not None else ():
            slot = element.SelectField('name').GetStringData().removeprefix('animation_object_function_')
            name = f'animation_event_function_{slot}'
            start = element.SelectField('start frame').Data
            frame_count = max(1, element.SelectField('frame count').Data)
            data = element.SelectField('function curve/function/data').Data
            mapping = TagFunctionEditor(data) if data else None
            values = None
            if mapping is not None:
                span = max(1, frame_count - 1)
                values = [mapping.evaluate(frame / span, 0.0) for frame in range(frame_count)]
            tag_events.append({
                'event_type': EVENT_TYPE_OBJECT_FUNCTION,
                'name': name,
                'start_frame': start,
                'frame_count': frame_count,
                'default_value': values[0] if values else 0.0,
                'values': values,
                'object_function_name': name,
            })

        extended_events = tag_animation.shared_element.SelectField("extended data events")
        for element in extended_events.Elements if scalar_events and extended_events is not None else ():
            function_name = element.SelectField("name").GetStringData()
            frame_count = element.SelectField("frame count").Data
            data_index = element.SelectField("data index").Data
            tag_events.append(
                {
                    "event_type": EVENT_TYPE_OBJECT_FUNCTION,
                    "name": function_name,
                    "start_frame": element.SelectField("start frame").Data,
                    "frame_count": frame_count,
                    "default_value": element.SelectField("default value").Data,
                    "values": curve_values(scalar_curve_cache, self._decode_scalar_event_curve,
                                           "scalar event", data_index, frame_count),
                    "object_function_name": function_name,
                }
            )
            
        ik_chain_events = tag_animation.shared_element.SelectField("ik chain events")
        for element in ik_chain_events.Elements if ik_events and ik_chain_events is not None else ():
            chain_name = element.SelectField("chain name").GetStringData()
            if chain_name not in valid_ik_chain_names:
                continue
            event_type = EVENT_TYPE_IK_PASSIVE if element.SelectField("event type").Value == 1 else EVENT_TYPE_IK_ACTIVE
            usage = element.SelectField("chain usage").Value
            if not 0 <= usage < len(IK_TARGET_USAGE_MAP):
                continue
            usage_name = IK_TARGET_USAGE_MAP[usage]
            if ik_target_usages is not None and usage_name not in ik_target_usages:
                continue
            data_index = element.SelectField("effector weight data index").Data
            effector_transform_index = element.SelectField("effector transform data index").Data
            pole_point_index = element.SelectField("pole point data index").Data
            frame_count = tag_animation.frame_count
            
            tag_events.append(
                {
                    "event_type": event_type,
                    "name": chain_name,
                    "start_frame": 0,
                    "frame_count": frame_count,
                    "default_value": 1,
                    "values": curve_values(ik_weight_curve_cache, self._decode_ik_weight_curve,
                                           "IK weight", data_index, frame_count),
                    "ik_chain": chain_name,
                    "ik_target_usage": usage_name,
                    "ik_game_marker_name": element.SelectField("proxy marker").GetStringData(),
                    "ik_effector_transforms": curve_values(ik_effector_curve_cache, self._decode_ik_effector_transform,
                                                           "IK effector", effector_transform_index, frame_count),
                    "ik_pole_transforms": curve_values(ik_pole_curve_cache, self._decode_ik_pole_point,
                                                       "IK pole", pole_point_index, frame_count),
                }
            )
            
            
        wrinkle_events = tag_animation.shared_element.SelectField("facial wrinkle events")
        for element in wrinkle_events.Elements if scalar_events and wrinkle_events is not None else ():
            wrinkle_name = element.SelectField("wrinkle name").GetStringData()
            region_name = WRINKLE_FACE_REGION_MAP[element.SelectField("region").Value]
            frame_count = element.SelectField("frame count").Data
            data_index = element.SelectField("wrinkle data index").Data
            tag_events.append(
                {
                    "event_type": EVENT_TYPE_WRINKLE_MAP,
                    "name": wrinkle_name,
                    "start_frame": element.SelectField("start frame").Data,
                    "frame_count": frame_count,
                    "default_value": element.SelectField("default value").Data,
                    "values": curve_values(scalar_curve_cache, self._decode_scalar_event_curve,
                                           "scalar event", data_index, frame_count),
                    "wrinkle_map_face_region": utils.formalise_string(region_name),
                }
            )

        tag_events.sort(key=lambda event: (event["start_frame"], event["name"]))
        return tag_events

    def cinematic_events_to_blender(self, actor, identifier, active_shots, shot_frames, scene_end):
        animations = self.get_animations()
        clips = cinematic_animation_shots(enumerate(clip.name.tag_name for clip in animations),
                                         identifier, active_shots)
        function_names = {item[0] for item in OBJECT_FUNCTION_ITEMS if item[0] != CUSTOM_OBJECT_FUNCTION}
        fcurves = None
        count = 0
        for shot, index in sorted(clips.items()):
            clip = animations[index]
            shot_start = shot_frames[shot - 1]
            shot_end = shot_frames[shot] if shot < len(shot_frames) else scene_end + 1
            length = shot_end - shot_start
            for data in self._collect_regular_animation_events(clip, ik_events=False):
                start = data['start_frame']
                frame_count = max(1, data['frame_count'])
                offset = self._imported_animation_frame_offset(clip)
                first = max(0, start + offset)
                end = min(length, start + offset + frame_count)
                if first >= end:
                    continue
                values = self._event_influence_values_for_range(
                    data['values'], data['default_value'], start, frame_count)
                values = values[first - start - offset:end - start - offset]

                event = add_cinematic_animation_event(actor, shot, values[0])
                event.event_type = data['event_type']
                event.use_frame_range = first != 0 or end != length
                event.frame_start = first
                event.frame_end = end - 1
                if event.event_type == EVENT_TYPE_WRINKLE_MAP:
                    event.wrinkle_map_face_region = data['wrinkle_map_face_region']
                else:
                    name = data['object_function_name']
                    event.object_function_name = name if name in function_names else CUSTOM_OBJECT_FUNCTION
                    if event.object_function_name == CUSTOM_OBJECT_FUNCTION:
                        event.object_function_custom_name = name
                count += 1

                if all(value == values[0] for value in values[1:]):
                    continue
                if fcurves is None:
                    ad = actor.animation_data_create()
                    if ad.action is None:
                        action = bpy.data.actions.new(f'{actor.name} Animation Events')
                        slot = action.slots.new('OBJECT', actor.name)
                        ad.action = action
                        ad.action_slot = slot
                    fcurves = utils.get_fcurves(ad.action, ad.action_slot)
                path = actor.nwo.path_from_id(f'["{event.name}"]')
                curve = fcurves.new(data_path=path)
                for frame, value in enumerate(values, shot_start + first):
                    key = curve.keyframe_points.insert(frame, value, options={'FAST'})
                    key.interpolation = 'LINEAR'
                curve.update()
        if count and actor.nwo.active_cinematic_animation_event_index < 0:
            actor.nwo.active_cinematic_animation_event_index = 0
        return count

    def _apply_regular_animation_events(self, tag_animation: Animation, blender_animation, armature: bpy.types.Object, imported_actions: list, *, scalar_events=True):
        tag_events = self._collect_regular_animation_events(tag_animation, scalar_events=scalar_events)
        if not tag_events:
            return 0

        # self._clear_event_value_fcurves(blender_animation)
        # self._remove_animation_events(blender_animation, lambda event: getattr(event, "event_type", "") != EVENT_TYPE_FRAME)

        imported_frame_offset = self._imported_animation_frame_offset(tag_animation)
        for event in tag_events:
            imported_start_frame = event["start_frame"] + imported_frame_offset
            blender_event = self._new_tag_event(
                blender_animation,
                event["event_type"],
                event["name"],
                imported_start_frame,
                event["frame_count"],
            )

            if event["event_type"] == EVENT_TYPE_OBJECT_FUNCTION and event["object_function_name"]:
                name = event["object_function_name"]
                choices = blender_event.bl_rna.properties['object_function_name'].enum_items
                if name != CUSTOM_OBJECT_FUNCTION and name in choices:
                    blender_event.object_function_name = name
                else:
                    blender_event.object_function_name = CUSTOM_OBJECT_FUNCTION
                    blender_event.object_function_custom_name = name
                blender_event.event_value = self._event_influence_values_for_range(
                    event["values"],
                    event["default_value"],
                    imported_start_frame,
                    event["frame_count"],
                )[0]
                self._apply_event_influence_to_pose_bone(
                    blender_animation,
                    armature,
                    self._root_pose_bone(armature),
                    self._event_influence_property_name(event["event_type"], object_function_name=event["object_function_name"]),
                    event["default_value"],
                    event["values"],
                    imported_start_frame,
                    event["frame_count"],
                )
            elif event["event_type"] in {EVENT_TYPE_IK_ACTIVE, EVENT_TYPE_IK_PASSIVE}:
                if event["ik_chain"]:
                    blender_event.ik_chain = event["ik_chain"]
                if event["ik_target_usage"]:
                    blender_event.ik_target_usage = event["ik_target_usage"]
                blender_event.ik_game_marker_name = event["ik_game_marker_name"]
                blender_event.event_value = self._event_influence_values_for_range(
                    event["values"],
                    event["default_value"],
                    imported_start_frame,
                    event["frame_count"],
                )[0]
                self._import_ik_event_controls(tag_animation, blender_animation, blender_event, event, armature, imported_actions)
            elif event["event_type"] == EVENT_TYPE_WRINKLE_MAP:
                if event["wrinkle_map_face_region"]:
                    blender_event.wrinkle_map_face_region = event["wrinkle_map_face_region"]
                blender_event.event_value = self._event_influence_values_for_range(
                    event["values"],
                    event["default_value"],
                    imported_start_frame,
                    event["frame_count"],
                )[0]
                self._apply_event_influence_to_pose_bone(
                    blender_animation,
                    armature,
                    self._root_pose_bone(armature),
                    self._event_influence_property_name(event["event_type"], wrinkle_map_face_region=event["wrinkle_map_face_region"]),
                    event["default_value"],
                    event["values"],
                    imported_start_frame,
                    event["frame_count"],
                )

        return len(tag_events)

    def _base_state_candidates(self, base_name: utils.AnimationName, animation_type: AnimationType) -> tuple[str, ...]:
        candidates = []
        used = set()

        def add(state: str):
            if not state or state in used:
                return
            candidates.append(state)
            used.add(state)

        def add_family(state: str):
            state = state.strip("_")
            if not state:
                return
            add(state)
            if state.endswith("_fast") or state.endswith("_slow"):
                add(state.rsplit("_", 1)[0])
            else:
                add(f"{state}_fast")
                add(f"{state}_slow")

        if animation_type in (AnimationType.OVERLAY, AnimationType.REPLACEMENT):
            state = base_name.state
            if state.startswith(("aim_airborne", "look_airborne")):
                add("airborne")
                return tuple(candidates)

            tokens = state.split("_")
            motion_tokens = {"move", "walk", "run", "jog", "locomote", "turn"}
            direction_tokens = {"front", "right", "left", "back"}

            for index, token in enumerate(tokens):
                if token not in direction_tokens:
                    continue

                for start_index in range(index - 1, -1, -1):
                    if tokens[start_index] not in motion_tokens:
                        continue

                    add_family("_".join(tokens[start_index:index + 1]))
                    if tokens[start_index] == "locomote" and start_index + 1 < index:
                        add_family("_".join(tokens[start_index + 1:index + 1]))

            for prefix in ("aim_", "look_", "acc_", "steer_"):
                if state.startswith(prefix):
                    stripped_state = state[len(prefix):]
                    add_family(stripped_state)
                    for suffix in ("_up", "_down", "_left", "_right"):
                        if stripped_state.endswith(suffix):
                            add_family(stripped_state.removesuffix(suffix))

        add("idle")
        return tuple(candidates)

    def _matching_base_actions(self, actions: dict, state: str):
        state_key = state.replace(" ", "_").lower()
        matches = []
        used_indices = set()

        def add_match(animation):
            if animation is None:
                return
            index = getattr(animation, "index", None)
            if index in used_indices:
                return
            used_indices.add(index)
            matches.append(animation)

        add_match(actions.get(state))
        for key, animation in actions.items():
            if animation is None:
                continue

            key_name = utils.AnimationName(key)
            key_state = key_name.state if key_name.valid else key
            key_state = key_state.replace(" ", "_").lower()
            key_token = key.replace(":", " ").replace(" ", "_").lower()
            if key_state != state_key and not key_token.startswith(f"{state_key}_var"):
                continue

            add_match(animation)

        return matches

    def _animation_identity_key(self, animation):
        index = getattr(animation, "index", None)
        return ("index", index) if index is not None else ("object", id(animation))

    def _graph_animation_paths(self, graph: dict, target_animation: Animation) -> list[str]:
        paths: list[str] = []
        target_key = self._animation_identity_key(target_animation)

        def add_path(path_tokens, animation):
            if animation is not None and self._animation_identity_key(animation) == target_key:
                paths.append(":".join(path_tokens))

        def walk(path_tokens, node):
            if not isinstance(node, dict):
                return

            for state, animation in node.get("actions", {}).items():
                add_path(path_tokens + [state], animation)

            for state, animation in node.get("overlay_animations", {}).items():
                add_path(path_tokens + [state], animation)

            for state, destinations in node.get("transitions", {}).items():
                for destination, animation in destinations.items():
                    add_path(path_tokens + [state, destination], animation)

            for damage_state, direction_map in node.get("death_and_damage", {}).items():
                for direction, region_map in direction_map.items():
                    for region, animation in region_map.items():
                        add_path(path_tokens + [damage_state, direction, region], animation)

            for key, subnode in node.items():
                if key in ("actions", "overlay_animations", "transitions", "death_and_damage"):
                    continue
                walk(path_tokens + [key], subnode)

        walk([], graph)
        return paths

    def _graph_animation_rename_map(self, graph: dict) -> dict[str, set[str]]:
        rename_map = getattr(self, "_cached_graph_animation_rename_map", None)
        graph_id = getattr(self, "_cached_graph_animation_rename_graph_id", None)
        if rename_map is None or graph_id != id(graph):
            rename_map = animation_rename_map(graph)
            self._cached_graph_animation_rename_map = rename_map
            self._cached_graph_animation_rename_graph_id = id(graph)
        return rename_map

    def _graph_animation_rename_paths(self, graph: dict, tag_animation: Animation) -> set[str]:
        tag_name = getattr(tag_animation, "name", None)
        if tag_name is None:
            return set()
        return self._graph_animation_rename_map(graph).get(tag_name.tag_name, set())

    def _graph_animation_path_groups(self, graph: dict, tag_animation: Animation) -> tuple[list[str], list[str]]:
        primary_paths = []
        rename_paths = []
        known_rename_paths = self._graph_animation_rename_paths(graph, tag_animation)

        for path in self._graph_animation_paths(graph, tag_animation):
            if normalized_animation_graph_path(path) in known_rename_paths:
                rename_paths.append(path)
            else:
                primary_paths.append(path)

        return primary_paths, rename_paths

    def _ordered_base_candidate_names(
        self,
        graph_paths: list[str],
        canonical_name: str,
        canonical_state: str,
        include_canonical_name: bool,
    ) -> list[str]:
        ordered_paths = []
        used_paths = set()

        def add_path(path: str):
            if path and path not in used_paths:
                ordered_paths.append(path)
                used_paths.add(path)

        if canonical_state:
            for path in graph_paths:
                path_name = utils.AnimationName(path)
                if path_name.valid and not path_name.custom and path_name.state == canonical_state:
                    add_path(path)

        if include_canonical_name:
            add_path(canonical_name)

        for path in graph_paths:
            add_path(path)

        return ordered_paths

    def _base_animation_candidate_name_groups(self, graph: dict, tag_animation: Animation) -> list[list[str]]:
        tag_name = getattr(tag_animation, "name", None)
        canonical_name = ""
        canonical_state = ""
        if tag_name is not None and getattr(tag_name, "valid", False) and not getattr(tag_name, "custom", False):
            canonical_name = tag_name.tag_name
            canonical_state = tag_name.state

        primary_paths, rename_paths = self._graph_animation_path_groups(graph, tag_animation)
        groups = []

        if canonical_name:
            groups.append([canonical_name])
            scoped_names = []
            for path in primary_paths + rename_paths:
                path_name = utils.AnimationName(path)
                if not path_name.valid or path_name.custom:
                    continue
                scoped_name = ":".join((
                    path_name.mode, path_name.weapon_class,
                    path_name.weapon_type, path_name.set, canonical_state,
                ))
                if scoped_name not in scoped_names:
                    scoped_names.append(scoped_name)
            if scoped_names:
                groups.append(scoped_names)

        primary_names = self._ordered_base_candidate_names(
            primary_paths,
            canonical_name,
            canonical_state,
            include_canonical_name=False,
        )
        if primary_names:
            groups.append(primary_names)

        rename_names = self._ordered_base_candidate_names(
            rename_paths,
            canonical_name,
            canonical_state,
            include_canonical_name=False,
        )
        if rename_names:
            groups.append(rename_names)

        return groups

    def _base_animation_candidate_names(self, graph: dict, tag_animation: Animation) -> list[str]:
        return [name for group in self._base_animation_candidate_name_groups(graph, tag_animation) for name in group]

    def _position_offset_overlay(self, graph: dict, tag_animation: Animation) -> Animation | None:
        """Find an offset in the animation's own scope before considering aliases."""
        target_key = self._animation_identity_key(tag_animation)
        primary_paths, rename_paths = self._graph_animation_path_groups(graph, tag_animation)
        tag_name = getattr(tag_animation, "name", None)
        canonical_name = (
            tag_name.tag_name
            if tag_name is not None and tag_name.valid and not tag_name.custom
            else None
        )

        for path in ([canonical_name] if canonical_name else []) + primary_paths + rename_paths:
            path_name = utils.AnimationName(path)
            if not path_name.valid or path_name.custom:
                continue

            branch = graph
            for token in (path_name.mode, path_name.weapon_class, path_name.weapon_type, path_name.set):
                branch = branch.get(token)
                if not isinstance(branch, dict):
                    break
            else:
                overlays = branch.get("overlay_animations", {})
                for state, animation in overlays.items():
                    state_key = state.replace(" ", "_").lower()
                    if state_key != POSITION_OFFSET_STATE or animation is None:
                        continue
                    if self._animation_identity_key(animation) == target_key:
                        return None
                    if animation.animation_type == AnimationType.OVERLAY and animation.frame_count > 0:
                        return animation
                # An existing canonical scope with no offset means no offset.
                # Searching aliases here can apply a missile/vehicle adjustment
                # to an otherwise correctly selected rifle idle base.
                if path == canonical_name:
                    return None

        return None

    def _base_frame_with_position_offset(
        self,
        tag_animation: Animation,
        base_frame: FrameChannels,
        defaults: list[DefaultAnimationNode],
        overlay_defaults: list[DefaultAnimationNode],
        graph: dict,
        shared_static_codec,
        resource_cache: dict,
        animation_cache: dict,
        all_tag_animations: list[Animation],
        final_frame_stack: set,
    ) -> FrameChannels:
        if (
            not APPLY_POSITION_OFFSET_TO_OVERLAYS_AND_REPLACEMENTS
            or tag_animation.animation_type not in (AnimationType.OVERLAY, AnimationType.REPLACEMENT)
        ):
            return base_frame

        position_offset = self._position_offset_overlay(graph, tag_animation)
        if position_offset is None:
            return base_frame

        position_offset_data = self._build_animation(
            position_offset,
            defaults,
            overlay_defaults,
            graph,
            shared_static_codec,
            resource_cache,
            animation_cache,
            all_tag_animations,
            final_frame_stack,
        )
        if position_offset_data.frame_count < 2:
            return base_frame

        # Imported overlays contain their generated base at frame 0 and their
        # first actual sample at frame 1. Transfer only that frame-to-frame delta;
        # the stored static/reference channels are not themselves an offset.
        reference_frame = self._animation_data_frame_channels(position_offset_data, 0)
        offset_frame = self._animation_data_frame_channels(position_offset_data, 1)
        result = FrameChannels(
            [translation.copy() for translation in base_frame.translations],
            [rotation.copy() for rotation in base_frame.rotations],
            base_frame.scales[:],
        )

        for node_index in range(min(len(result.rotations), position_offset_data.node_count)):
            translation_delta = offset_frame.translations[node_index] - reference_frame.translations[node_index]
            if translation_delta.length_squared > tolerance * tolerance:
                result.translations[node_index] += translation_delta

            reference_rotation = reference_frame.rotations[node_index]
            offset_rotation = offset_frame.rotations[node_index].copy()
            if reference_rotation.dot(offset_rotation) < 0.0:
                offset_rotation.negate()
            rotation_delta = reference_rotation.rotation_difference(offset_rotation)
            if abs(rotation_delta.angle) > tolerance:
                result.rotations[node_index] = (result.rotations[node_index] @ rotation_delta).normalized()

            reference_scale = reference_frame.scales[node_index]
            if abs(reference_scale) > tolerance:
                scale_ratio = offset_frame.scales[node_index] / reference_scale
                if abs(scale_ratio - 1.0) > tolerance:
                    result.scales[node_index] *= scale_ratio

        return result

    def _get_base_animation_candidates(self, graph: dict, names, animation_type: AnimationType = AnimationType.NONE):
        if isinstance(names, str):
            names = (names,)

        def branch_groups(level: dict, token: str, depth: int):
            nested_keys = [key for key, value in level.items() if isinstance(value, dict)]
            groups = []
            used = set()

            def add(key):
                if key in used or key not in level or not isinstance(level[key], dict):
                    return
                groups.append([key])
                used.add(key)

            if depth == 0:
                add(token)
                if token != "any" and token not in level:
                    add("any")
            elif depth == 1:
                if token == "any":
                    add("rifle")
                    add("any")
                    for key in nested_keys:
                        add(key)
                else:
                    add(token)
                    add("any")
            elif token == "any":
                add("any")
                for key in nested_keys:
                    add(key)
            else:
                add(token)
                add("any")

            return groups

        def walk_tree(level, remaining_tokens, state: str, depth=0):
            if not isinstance(level, dict):
                return []
            if not remaining_tokens:
                actions = level.get("actions")
                if actions:
                    return self._matching_base_actions(actions, state)
                results = []
                for branch in level.values():
                    results.extend(walk_tree(branch, [], state, depth + 1))
                return results

            token = remaining_tokens[0]
            next_tokens = remaining_tokens[1:]
            matches = []
            for group in branch_groups(level, token, depth):
                for branch_key in group:
                    matches.extend(walk_tree(level[branch_key], next_tokens, state, depth + 1))

            return matches

        candidates = []
        used_indices = set()
        for name in names:
            base_name = utils.AnimationName(name)
            if not base_name.valid or base_name.custom:
                continue

            scope = (base_name.mode, base_name.weapon_class, base_name.weapon_type, base_name.set)
            for state in self._base_state_candidates(base_name, animation_type):
                results = walk_tree(graph, scope, state)
                for result in results:
                    index = getattr(result, "index", None)
                    key = index if index is not None else id(result)
                    if key in used_indices:
                        continue
                    used_indices.add(key)
                    candidates.append(result)

        return candidates

    def _resolve_tag_animation_candidate(self, candidate, all_tag_animations) -> Animation | None:
        index = getattr(candidate, "index", None)
        if index is None:
            return None

        if 0 <= index < len(all_tag_animations):
            animation = all_tag_animations[index]
            if getattr(animation, "index", None) == index:
                return animation

        for animation in all_tag_animations:
            if getattr(animation, "index", None) == index:
                return animation

        return candidate if isinstance(candidate, Animation) else None

    def _animation_from_name(self, name: str, all_tag_animations) -> Animation | None:
        name = (name or "").replace(" ", ":")
        if not name:
            return None

        data_name = name.replace(":", " ")
        for animation in all_tag_animations:
            if animation.name.tag_name == name or animation.name.data_name == data_name:
                return animation

        return None

    def _composite_timing_source_animation(self, animation: Animation, all_tag_animations) -> Animation | None:
        composites_block = self._native_root.SelectField("Struct:definitions[0]/Block:composites")
        if composites_block.Elements.Count == 0:
            return animation

        seen_indices = set()
        while animation is not None and animation.composite_index > -1:
            index = getattr(animation, "index", None)
            if index in seen_indices:
                break
            seen_indices.add(index)

            if animation.composite_index >= composites_block.Elements.Count:
                break

            composite = composites_block.Elements[animation.composite_index]
            timing_source_index = composite.SelectField("timingAnimIndex").Data
            if timing_source_index < 0 or timing_source_index == len(all_tag_animations):
                return animation
            
            return all_tag_animations[timing_source_index]

        return animation

    def _composite_blend_axis_name(self, axis_name: str, animation_name: str) -> str:
        source_name = (axis_name or "").strip().replace(" ", "_").lower()
        if not source_name:
            return ""

        blender_name = COMPOSITE_BLEND_AXIS_ALIASES.get(source_name, source_name)
        if blender_name in COMPOSITE_BLEND_AXIS_NAMES:
            return blender_name

        utils.print_warning(
            f"Animation composite [{animation_name}] has unsupported blend axis [{axis_name}]. Skipping this axis."
        )
        return ""

    def _resolved_base_candidates(self, candidates, all_tag_animations) -> list[Animation]:
        animations: list[Animation] = []
        used_indices = set()
        for candidate in candidates:
            animation = self._resolve_tag_animation_candidate(candidate, all_tag_animations)
            if self.corinth and animation and animation.composite_index > -1:
                animation = self._composite_timing_source_animation(animation, all_tag_animations)
            if animation is None or animation.animation_type not in (AnimationType.NONE, AnimationType.BASE):
                continue
            index = getattr(animation, "index", None)
            key = index if index is not None else id(animation)
            if key in used_indices:
                continue
            used_indices.add(key)
            animations.append(animation)

        return animations

    def _debug_base_animation_candidate_label(self, animation) -> str:
        if animation is None:
            return "<none>"

        index = getattr(animation, "index", None)
        name = getattr(animation, "name", "")
        if hasattr(name, "data_name"):
            name = name.data_name
        elif hasattr(name, "tag_name"):
            name = name.tag_name
        else:
            name = str(name)

        animation_type = getattr(animation, "animation_type", None)
        if isinstance(animation_type, AnimationType):
            type_name = animation_type.name.lower()
        else:
            try:
                type_name = AnimationType(animation_type).name.lower()
            except Exception:
                type_name = str(animation_type)

        composite_index = getattr(animation, "composite_index", -1)
        composite = f", composite={composite_index}" if composite_index is not None and composite_index > -1 else ""
        return f"{index}: {name} [{type_name}{composite}]"

    def _debug_print_base_animation_candidates(
        self,
        tag_animation: Animation,
        base_candidate_names,
        base_candidates,
        resolved_candidates: list[Animation],
        skipped_reason: str = "",
    ) -> None:
        if not DEBUG_PRINT_BASE_ANIMATION_CANDIDATES:
            return
        if tag_animation.animation_type not in (AnimationType.OVERLAY, AnimationType.REPLACEMENT):
            return

        animation_type = tag_animation.animation_type.name.lower()
        utils.print_step(f"Base animation candidates for {animation_type} [{tag_animation.name.data_name}]")
        utils.print_info(
            "graph paths: "
            + (", ".join(base_candidate_names[:DEBUG_BASE_ANIMATION_CANDIDATE_LIMIT]) if base_candidate_names else "<none>")
        )
        if skipped_reason:
            utils.print_info(f"lookup skipped: {skipped_reason}")
            return

        for name in base_candidate_names[:DEBUG_BASE_ANIMATION_CANDIDATE_LIMIT]:
            base_name = utils.AnimationName(name)
            attempted_states = self._base_state_candidates(base_name, tag_animation.animation_type) if base_name.valid else ()
            utils.print_info(f"states tried for {name}: {', '.join(attempted_states) if attempted_states else '<none>'}")

        def print_candidates(label: str, candidates) -> None:
            if not candidates:
                utils.print_info(f"{label}: <none>")
                return

            visible_count = min(len(candidates), DEBUG_BASE_ANIMATION_CANDIDATE_LIMIT)
            utils.print_info(f"{label} top {visible_count} of {len(candidates)}:")
            for index, candidate in enumerate(candidates[:DEBUG_BASE_ANIMATION_CANDIDATE_LIMIT], start=1):
                utils.print_info(f"{index}. {self._debug_base_animation_candidate_label(candidate)}")

        print_candidates("raw", base_candidates)
        print_candidates("resolved", resolved_candidates)

    def _debug_print_applied_base_animation(
        self,
        tag_animation: Animation,
        base_tag_animation: Animation | None,
        base_animation_data,
        base_frame: FrameChannels,
        object_space_parent_targets: list,
        applied_object_space_parent_targets: list,
        reference_object_space_parent_targets: list,
    ) -> None:
        if not DEBUG_PRINT_APPLIED_BASE_ANIMATION:
            return
        if tag_animation.animation_type not in (AnimationType.OVERLAY, AnimationType.REPLACEMENT):
            return

        animation_type = tag_animation.animation_type.name.lower()
        utils.print_step(f"Applied base frame for {animation_type} [{tag_animation.name.data_name}]")
        if base_tag_animation is None:
            utils.print_info("base source: default frame")
        else:
            utils.print_info(f"base source: {self._debug_base_animation_candidate_label(base_tag_animation)}")
            utils.print_info(
                f"base resource: group={base_tag_animation.resource_group}, "
                f"member={base_tag_animation.resource_group_member}, "
                f"tag frames={base_tag_animation.frame_count}, "
                f"built frames={getattr(base_animation_data, 'frame_count', '<none>')}"
            )

        utils.print_info(f"base frame node count: {len(base_frame.rotations)}")
        utils.print_info(
            "object-space parent node adjustment: "
            f"{'enabled' if self._adjust_object_space_parent_nodes(tag_animation) else 'disabled'}, "
            f"tag targets={len(object_space_parent_targets)}, "
            f"applied targets={len(applied_object_space_parent_targets)}, "
            f"reference targets={len(reference_object_space_parent_targets)}"
        )

    def _debug_print_original_reference_pose_source(self, tag_animation, selected_base_animation, base_animation):
        if not DEBUG_PRINT_ORIGINAL_REFERENCE_POSE_SOURCE:
            return
        if tag_animation.animation_type not in (AnimationType.OVERLAY, AnimationType.REPLACEMENT):
            return

        utils.print_step(
            f"Original reference pose source for {tag_animation.animation_type.name.lower()} "
            f"[{tag_animation.name.tag_name}]")
        utils.print_info(
            f"graph: {self.path}; animation={tag_animation.index}; "
            f"resource={tag_animation.resource_group}/{tag_animation.resource_group_member}")
        reconstruction = getattr(self, '_imported_authoring_metadata', {}).get(
            tag_animation.index, {}).get('reconstruction', {})
        sources = reconstruction.get('reference_component_sources')
        labels = {
            'retained_reference': 'retained original object-space reference',
            'parent_reference': 'object-space parent reference',
            'derived_original_reference': 'original reference derived from child anchors',
            'static_or_model_default': 'static animation channels or model defaults',
            'fallback_animation': 'fallback animation first frame',
            'provisional_model_default': 'provisional model defaults',
            'offset_fit': 'reference fitted to object-space offsets',
            'unresolved': 'unresolved original reference',
        }
        if sources is not None:
            counts = {}
            for node_sources in sources:
                for component, source in enumerate(node_sources):
                    counts.setdefault(source, [0, 0, 0])[component] += 1
            for source, (rotations, translations, scales) in sorted(counts.items()):
                utils.print_info(
                    f"{labels.get(source, source)}: "
                    f"rotation={rotations}, translation={translations}, scale={scales} node components")
            utils.print_info(
                f"original reference fully identified before fitting: "
                f"{reconstruction.get('original_reference_complete', False)}; "
                f"unidentified components before fallback: "
                f"{reconstruction.get('unresolved_reference_components', 0)}")
        else:
            utils.print_info(
                "reference supplied by native leading-frame composition "
                "(component provenance unavailable)")
        if selected_base_animation is not None and getattr(base_animation, 'frame_count', 0):
            utils.print_info(
                f"fallback/default basis: first frame of [{selected_base_animation.name.tag_name}], "
                f"animation={selected_base_animation.index}, "
                f"resource={selected_base_animation.resource_group}/{selected_base_animation.resource_group_member}")
        else:
            utils.print_info("fallback/default basis: model default pose")

    def _normalized_int16_quaternion_component(self, value) -> float:
        return max(-1.0, min(1.0, float(int(value)) / INT16_NORMALIZED_MAX))

    def _object_space_parent_rotation(self, element: _NativeStruct) -> Quaternion:
        orientation = self._object_space_parent_orientation_path(element)
        x = self._normalized_int16_quaternion_component(element.SelectField(f"{orientation}/rotation x").Data)
        y = self._normalized_int16_quaternion_component(element.SelectField(f"{orientation}/rotation y").Data)
        z = self._normalized_int16_quaternion_component(element.SelectField(f"{orientation}/rotation z").Data)
        w = self._normalized_int16_quaternion_component(element.SelectField(f"{orientation}/rotation w").Data)
        rotation = Quaternion((w, x, y, z))
        if rotation.magnitude <= tolerance:
            return Quaternion((1.0, 0.0, 0.0, 0.0))
        rotation.normalize()
        return rotation

    def _object_space_parent_orientation_path(self, element: _NativeStruct) -> str:
        # Halo 2, Halo 3, and ODST use "orientation" for this quantized transform.
        if element.SelectField("parent orientation") is not None:
            return "Struct:parent orientation[0]"
        return "Struct:orientation[0]"

    def _object_space_parent_orientation_transform(
            self, element: _NativeStruct) -> tuple[Vector, Quaternion, float]:
        orientation = self._object_space_parent_orientation_path(element)
        translation = Vector(element.SelectField(
            f"{orientation}/default translation").Data) * 100.0
        rotation = self._object_space_parent_rotation(element)
        scale = element.SelectField(f"{orientation}/default scale").Data
        return translation, rotation, scale

    def _object_space_parent_component_flags(
            self, element: _NativeStruct) -> tuple[bool, bool, bool, bool]:
        flags = element.SelectField("flags")
        if flags is None:
            flags = element.SelectField("component flags")
        if flags is None:
            return True, True, True, False
        return (
            flags.TestBit("translation"),
            flags.TestBit("rotation"),
            flags.TestBit("scale"),
            flags.TestBit("motion root"),
        )

    def _object_space_parent_transform_targets(self, tag_animation: Animation) -> list[tuple[int, Vector, Quaternion, float, bool, bool, bool, bool]]:
        targets: list[tuple[int, Vector, Quaternion, float, bool, bool, bool, bool]] = []
        parent_nodes = tag_animation.shared_element.SelectField("object-space parent nodes")
        if parent_nodes is None:
            return targets

        for element in parent_nodes.Elements:
            node_index = int(element.Fields[0].Value)
            if node_index >= 0:
                translation, rotation, scale = self._object_space_parent_orientation_transform(element)
                use_translation, use_rotation, use_scale, motion_root = self._object_space_parent_component_flags(element)
                targets.append((node_index, translation, rotation, scale, use_translation, use_rotation, use_scale, motion_root))

        return targets

    def _adjust_object_space_parent_nodes(self, tag_animation: Animation) -> bool:
        return (
            APPLY_OBJECT_SPACE_PARENT_CORRECTION_TO_FULL_ANIMATION
            and tag_animation.animation_type in (AnimationType.OVERLAY, AnimationType.REPLACEMENT)
        )

    def _preserve_object_space_parent_reference_frame(self, tag_animation: Animation) -> bool:
        if APPLY_OBJECT_SPACE_PARENT_CORRECTION_TO_FULL_ANIMATION:
            return False
        if tag_animation.animation_type == AnimationType.OVERLAY:
            return (
                tag_animation.is_pose_overlay
                and PRESERVE_OVERLAY_OBJECT_SPACE_PARENT_FRAME
            )
        return (
            tag_animation.animation_type == AnimationType.REPLACEMENT
            and PRESERVE_REPLACEMENT_OBJECT_SPACE_PARENT_FRAME
        )

    def _frame_object_space_matrices(
        self,
        frame,
        default_nodes: list[DefaultAnimationNode],
    ) -> list[Matrix]:
        matrices: list[Matrix | None] = [None] * len(default_nodes)
        visiting: set[int] = set()

        def resolve(node_index: int) -> Matrix:
            matrix = matrices[node_index]
            if matrix is not None:
                return matrix
            if node_index in visiting:
                raise ValueError(f"Cycle found while resolving object-space matrix for node [{default_nodes[node_index].name}]")

            visiting.add(node_index)
            local_matrix = Matrix.LocRotScale(
                frame.translations[node_index],
                frame.rotations[node_index],
                Vector.Fill(3, frame.scales[node_index]),
            )
            parent_index = default_nodes[node_index].parent_index
            if 0 <= parent_index < len(default_nodes):
                matrix = resolve(parent_index) @ local_matrix
            else:
                matrix = local_matrix
            visiting.remove(node_index)
            matrices[node_index] = matrix
            return matrix

        for node_index in range(len(default_nodes)):
            resolve(node_index)

        return [matrix for matrix in matrices if matrix is not None]

    def _object_space_parent_target_index(
        self,
        node_index: int,
        default_nodes: list[DefaultAnimationNode],
    ) -> int:
        if node_index < 0 or node_index >= len(default_nodes):
            raise ValueError(f"Object-space parent node index {node_index} is out of range")

        parent_index = default_nodes[node_index].parent_index
        if parent_index >= len(default_nodes):
            raise ValueError(f"Object-space parent node [{default_nodes[node_index].name}] has no valid parent frame")

        return node_index if parent_index < 0 else parent_index

    def _object_space_node_depth(
        self,
        target_index: int,
        default_nodes: list[DefaultAnimationNode],
    ) -> int:
        if target_index < 0 or target_index >= len(default_nodes):
            raise ValueError(f"Object-space target node index {target_index} is out of range")

        depth = 0
        seen: set[int] = set()
        while 0 <= target_index < len(default_nodes):
            if target_index in seen:
                raise ValueError(f"Cycle found while resolving object-space target depth for node [{default_nodes[target_index].name}]")
            seen.add(target_index)
            depth += 1
            target_index = default_nodes[target_index].parent_index
        return depth

    def _object_space_base_correction_targets(
        self,
        tag_animation: Animation,
        default_nodes: list[DefaultAnimationNode],
    ) -> list[tuple[int, Matrix, bool, bool, bool]]:
        targets: list[tuple[int, Matrix, bool, bool, bool]] = []
        for node_index, translation, rotation, scale, use_translation, use_rotation, use_scale, _motion_root in self._object_space_parent_transform_targets(tag_animation):
            target_index = self._object_space_parent_target_index(node_index, default_nodes)
            target_matrix = Matrix.LocRotScale(translation, rotation, Vector.Fill(3, scale))
            targets.append((target_index, target_matrix, use_translation, use_rotation, use_scale))

        return sorted(
            targets,
            key=lambda target: self._object_space_node_depth(target[0], default_nodes),
        )

    def _object_space_descendant_indices(
        self,
        target_index: int,
        default_nodes: list[DefaultAnimationNode],
    ) -> list[int]:
        descendants = []
        for node_index in range(len(default_nodes)):
            current_index = node_index
            seen: set[int] = set()
            while 0 <= current_index < len(default_nodes):
                if current_index in seen:
                    raise ValueError(f"Cycle found while resolving object-space descendants for node [{default_nodes[node_index].name}]")
                seen.add(current_index)
                if current_index == target_index:
                    descendants.append(node_index)
                    break
                current_index = default_nodes[current_index].parent_index

        return sorted(
            descendants,
            key=lambda node_index: self._object_space_node_depth(node_index, default_nodes),
        )

    def _animation_data_frame_channels(self, animation_data, frame_index: int) -> FrameChannels:
        return FrameChannels(
            [animation_data.translations[node_index][frame_index].copy() for node_index in range(animation_data.node_count)],
            [animation_data.rotations[node_index][frame_index].copy() for node_index in range(animation_data.node_count)],
            [animation_data.scales[node_index][frame_index] for node_index in range(animation_data.node_count)],
        )

    def _write_animation_data_frame_channels(
        self,
        animation_data,
        frame_index: int,
        frame: FrameChannels,
        node_indices: list[int],
    ) -> None:
        for node_index in node_indices:
            animation_data.translations[node_index][frame_index] = frame.translations[node_index]
            animation_data.rotations[node_index][frame_index] = frame.rotations[node_index]
            animation_data.scales[node_index][frame_index] = frame.scales[node_index]

    def _object_space_component_target_matrix(
        self,
        current_matrix: Matrix,
        target_matrix: Matrix,
        use_translation: bool,
        use_rotation: bool,
        use_scale: bool,
    ) -> Matrix:
        current_translation, current_rotation, current_scale = current_matrix.decompose()
        target_translation, target_rotation, target_scale = target_matrix.decompose()
        current_rotation.normalize()
        target_rotation.normalize()
        return Matrix.LocRotScale(
            target_translation if use_translation else current_translation,
            target_rotation if use_rotation else current_rotation,
            target_scale if use_scale else current_scale,
        )

    def _apply_object_space_delta_to_frame(
        self,
        frame: FrameChannels,
        default_nodes: list[DefaultAnimationNode],
        node_indices: list[int],
        delta_matrix: Matrix,
    ) -> None:
        object_space_matrices = self._frame_object_space_matrices(frame, default_nodes)
        for node_index in node_indices:
            object_space_matrices[node_index] = delta_matrix @ object_space_matrices[node_index]

        for node_index in node_indices:
            parent_index = default_nodes[node_index].parent_index
            if 0 <= parent_index < len(default_nodes):
                local_matrix = object_space_matrices[parent_index].inverted_safe() @ object_space_matrices[node_index]
            else:
                local_matrix = object_space_matrices[node_index]

            local_translation, local_rotation, local_scale = local_matrix.decompose()
            local_rotation.normalize()
            frame.translations[node_index] = local_translation
            frame.rotations[node_index] = local_rotation
            frame.scales[node_index] = (local_scale.x + local_scale.y + local_scale.z) / 3.0

    def _apply_object_space_base_corrections(
        self,
        tag_animation: Animation,
        animation_data,
        base_frame: FrameChannels,
        default_nodes: list[DefaultAnimationNode],
    ) -> None:
        reference_frame = FrameChannels(
            [translation.copy() for translation in base_frame.translations],
            [rotation.copy() for rotation in base_frame.rotations],
            base_frame.scales[:],
        )

        for target_index, target_matrix, use_translation, use_rotation, use_scale in self._object_space_base_correction_targets(tag_animation, default_nodes):
            object_space_matrices = self._frame_object_space_matrices(reference_frame, default_nodes)
            current_target_matrix = object_space_matrices[target_index]
            component_target_matrix = self._object_space_component_target_matrix(
                current_target_matrix,
                target_matrix,
                use_translation,
                use_rotation,
                use_scale,
            )
            delta_matrix = component_target_matrix @ current_target_matrix.inverted_safe()
            node_indices = self._object_space_descendant_indices(target_index, default_nodes)

            self._apply_object_space_delta_to_frame(
                reference_frame,
                default_nodes,
                node_indices,
                delta_matrix,
            )

            for frame_index in range(animation_data.frame_count):
                frame = self._animation_data_frame_channels(animation_data, frame_index)
                self._apply_object_space_delta_to_frame(
                    frame,
                    default_nodes,
                    node_indices,
                    delta_matrix,
                )
                self._write_animation_data_frame_channels(animation_data, frame_index, frame, node_indices)

    def _apply_object_space_reference_frame_corrections(
        self,
        tag_animation: Animation,
        animation_data,
        default_nodes: list[DefaultAnimationNode],
    ) -> None:
        if animation_data.frame_count < 1:
            return

        reference_frame = self._animation_data_frame_channels(animation_data, 0)
        touched_node_indices: set[int] = set()

        # Tool regenerates object-space parent metadata from frame 0.
        # Keep the playback samples local, but make that one reference frame
        # reproduce the original stored object-space parent components.
        for target_index, target_matrix, use_translation, use_rotation, use_scale in self._object_space_base_correction_targets(tag_animation, default_nodes):
            object_space_matrices = self._frame_object_space_matrices(reference_frame, default_nodes)
            current_target_matrix = object_space_matrices[target_index]
            component_target_matrix = self._object_space_component_target_matrix(
                current_target_matrix,
                target_matrix,
                use_translation,
                use_rotation,
                use_scale,
            )
            delta_matrix = component_target_matrix @ current_target_matrix.inverted_safe()
            node_indices = self._object_space_descendant_indices(target_index, default_nodes)

            self._apply_object_space_delta_to_frame(
                reference_frame,
                default_nodes,
                node_indices,
                delta_matrix,
            )
            touched_node_indices.update(node_indices)

        if touched_node_indices:
            self._write_animation_data_frame_channels(animation_data, 0, reference_frame, sorted(touched_node_indices))

    def _seek_best_matching_base_animation(self, animation: Animation, name: utils.AnimationName, all_tag_animations, allow_self=False):
        def find_for_mode(mode: str):
            animations = {}
            for next_animation in all_tag_animations:
                if not allow_self and next_animation.index == animation.index:
                    continue
                if next_animation.animation_type not in (AnimationType.NONE, AnimationType.BASE):
                    continue
                next_name = next_animation.name
                if next_name.mode != mode:
                    continue
                if next_name.state != name.state:
                    continue
                if next_name.type != utils.AnimationStateType.ACTION:
                    continue
                matches = 0
                matches += (int(name.weapon_class == next_name.weapon_class) * 100)
                matches += (int(name.weapon_type == next_name.weapon_type) * 10)
                matches += int(name.set == next_name.set)
                animations[next_animation] = matches

            if not animations:
                return None

            priority_animations = sorted(animations, key=animations.get, reverse=True)
            return priority_animations[0]

        return find_for_mode(name.mode) or find_for_mode("any")

    def _is_vehicle_animation_mode(self, mode: str) -> bool:
        mode = (mode or "").strip()
        return len(mode) > 2 and mode[-2] == "_" and mode[-1] != "_"

    def _grounding_scope_name(self, tag_animation: Animation, graph: dict | None = None) -> utils.AnimationName | None:
        rename_paths = []
        if graph:
            primary_paths, rename_paths = self._graph_animation_path_groups(graph, tag_animation)
            for path in primary_paths:
                path_name = utils.AnimationName(path)
                if path_name.valid and not path_name.custom and not self._is_vehicle_animation_mode(path_name.mode):
                    return path_name

        name = getattr(tag_animation, "name", None)
        if name is not None and getattr(name, "valid", False) and not getattr(name, "custom", False) and not self._is_vehicle_animation_mode(name.mode):
            return name

        for path in rename_paths:
            path_name = utils.AnimationName(path)
            if path_name.valid and not path_name.custom and not self._is_vehicle_animation_mode(path_name.mode):
                return path_name

        return None

    def _grounding_mode_key(self, tag_animation: Animation, graph: dict | None = None) -> str | None:
        scope_name = self._grounding_scope_name(tag_animation, graph)
        if scope_name is None:
            return None

        mode = (scope_name.mode or "").strip()
        return mode or None

    def _pelvis_offset_node_index(self, defaults: list[DefaultAnimationNode], node_usages: dict | None) -> int | None:
        node_usages = node_usages or {}
        root_indices = {0}
        pedestal_index = node_usages.get("pedestal")
        if pedestal_index is not None:
            root_indices.add(pedestal_index)

        pelvis_index = node_usages.get("pelvis")
        if pelvis_index is not None and 0 < pelvis_index < len(defaults):
            node_index = pelvis_index
            while defaults[node_index].parent_index not in {-1, *root_indices}:
                parent_index = defaults[node_index].parent_index
                if parent_index < 0 or parent_index >= len(defaults):
                    break
                node_index = parent_index
            return node_index

        root_children = [idx for idx, node in enumerate(defaults) if node.parent_index in root_indices]
        return root_children[0] if len(root_children) == 1 else None

    def _best_grounding_idle_animation(self, animation: Animation, graph: dict, all_tag_animations) -> Animation | None:
        scope_name = self._grounding_scope_name(animation, graph)
        if scope_name is None:
            return None

        for candidate_names in self._base_animation_candidate_name_groups(graph, animation):
            candidates = self._get_base_animation_candidates(graph, candidate_names, AnimationType.NONE)
            for candidate in self._resolved_base_candidates(candidates, all_tag_animations):
                candidate_scope = self._grounding_scope_name(candidate, graph)
                if candidate_scope is not None and candidate_scope.mode in {scope_name.mode, "any"}:
                    return candidate

        idle_name = scope_name.copy()
        idle_name.state = "idle"
        idle_name.destination_mode = ""
        idle_name.destination_state = ""
        idle_name.direction = ""
        idle_name.region = ""
        return self._seek_best_matching_base_animation(animation, idle_name, all_tag_animations, allow_self=True)

    def _soft_transition_final_frame_source(self, animation: Animation, name: utils.AnimationName, all_tag_animations):
        next_animation = None
        ignore_root = False
        ignore_pose = False

        if name.mode == "bunker":
            if name.state == "open":
                idle_name = name.copy()
                idle_name.state = "idle"
                if name.set.endswith("_closed"):
                    idle_name.set = name.set.replace("_closed", "_open")
                    next_animation = self._seek_best_matching_base_animation(animation, idle_name, all_tag_animations)
            elif name.state == "close":
                idle_name = name.copy()
                idle_name.state = "idle"
                if name.set.endswith("_open"):
                    idle_name.set = name.set.replace("_open", "_closed")
                    next_animation = self._seek_best_matching_base_animation(animation, idle_name, all_tag_animations)
            elif name.state == "enter":
                idle_name = name.copy()
                idle_name.state = "idle"
                next_animation = self._seek_best_matching_base_animation(animation, idle_name, all_tag_animations)
            elif name.state == "exit":
                idle_name = name.copy()
                idle_name.state = "idle"
                idle_name.mode = "combat"
                next_animation = self._seek_best_matching_base_animation(animation, idle_name, all_tag_animations)

        elif name.state.startswith("juke_anticipation_"):
            juke_name = name.copy()
            juke_name.state = name.state.replace("_anticipation", "")
            next_animation = self._seek_best_matching_base_animation(animation, juke_name, all_tag_animations)
            ignore_root = True

        elif name.state.startswith("juke_"):
            juke_direction = name.state.replace("juke_", "")
            juke_name = name.copy()
            juke_name.state = f"locomote_run_{juke_direction}"
            next_animation = self._seek_best_matching_base_animation(animation, juke_name, all_tag_animations)
            if next_animation is None:
                juke_name.state = f"move_{juke_direction}"
                next_animation = self._seek_best_matching_base_animation(animation, juke_name, all_tag_animations)
            ignore_root = True

        elif name.state.endswith("_ping"):
            idle_name = name.copy()
            idle_name.state = "idle"
            next_animation = self._seek_best_matching_base_animation(animation, idle_name, all_tag_animations)
            ignore_root = True

        elif name.state.startswith("enter"):
            idle_name = name.copy()
            idle_name.state = "idle"
            next_animation = self._seek_best_matching_base_animation(animation, idle_name, all_tag_animations)
            if next_animation is None and "_b_" in idle_name.mode:
                boarding_name = idle_name.copy()
                boarding_name.mode = idle_name.mode.replace("_b_", "_")
                next_animation = self._seek_best_matching_base_animation(animation, boarding_name, all_tag_animations)

        # elif "ejection" in name.state:
        #     next_animation = animation
        #     ignore_root = True

        # elif name.state == "exit":
        #     return next_animation, ignore_root
        #     idle_name = name.copy()
        #     if name.mode.endswith(("_b", "_d", "_p")) or "_p_" in name.mode:
        #         return next_animation, ignore_root
        #     idle_name.state = "idle"
        #     idle_name.mode = "combat"
        #     next_animation = self._seek_best_matching_base_animation(animation, idle_name, all_tag_animations)
        #     ignore_root = True

        # elif name.state.endswith("exit_patrol"):
        #     idle_name = name.copy()
        #     idle_name.state = "idle"
        #     idle_name.mode = "patrol"
        #     next_animation = self._seek_best_matching_base_animation(animation, idle_name, all_tag_animations)

        elif "put_away" in name.state:
            ready_name = name.copy()
            ready_name.state = "ready"
            next_animation = self._seek_best_matching_base_animation(animation, ready_name, all_tag_animations)
            ignore_root = True

        elif "ready" in name.state:
            put_away_name = name.copy()
            put_away_name.state = "put_away"
            next_animation = self._seek_best_matching_base_animation(animation, put_away_name, all_tag_animations)
            ignore_root = True

        else:
            return next_animation, ignore_root
            # idle_name = name.copy()
            # idle_name.state = "idle"
            # idle_name.mode = "combat"
            # next_animation = self._seek_best_matching_base_animation(animation, idle_name, all_tag_animations)
            # ignore_root = True

        if ignore_pose:
            return None, ignore_root

        return next_animation, ignore_root

    def _base_final_frame_source(self, animation: Animation, all_tag_animations):
        name = animation.name
        if name.type == utils.AnimationStateType.TRANSITION:
            dest_name = name.copy()
            dest_name.mode = name.destination_mode
            dest_name.state = name.destination_state
            return self._seek_best_matching_base_animation(animation, dest_name, all_tag_animations), True

        if any(transition in name.state for transition in FINAL_FRAME_SOFT_TRANSITIONS):
            return self._soft_transition_final_frame_source(animation, name, all_tag_animations)

        looper = name.state.startswith(FINAL_FRAME_LOOPERS)
        movement = name.state.startswith(FINAL_FRAME_MOVEMENT_STATES)
        if looper or movement:
            return animation, True

        return None, False

    def _base_final_frame_pose(
        self,
        tag_animation: Animation,
        animation_data,
        defaults,
        overlay_defaults,
        graph,
        shared_static_codec,
        resource_cache,
        animation_cache,
        all_tag_animations,
        final_frame_stack,
    ):
        source_animation, ignore_root = self._base_final_frame_source(tag_animation, all_tag_animations)
        if source_animation is None:
            return None, False
        if source_animation.index == tag_animation.index:
            return animation_data.first_frame(), ignore_root
        if source_animation.index in final_frame_stack:
            return None, False

        source_data = self._build_animation(
            source_animation,
            defaults,
            overlay_defaults,
            graph,
            shared_static_codec,
            resource_cache,
            animation_cache,
            all_tag_animations,
            final_frame_stack,
        )
        if source_data.frame_count < 1:
            return None, False

        return source_data.first_frame(), ignore_root

    def _movement_data_from_second_frame(self, movement_data: MovementData, frame_count: int) -> MovementData:
        if frame_count < 1 or not movement_data.translations or not movement_data.rotations:
            return MovementData(movement_data.frame_info_type, [], [])

        sample_count = min(
            max(frame_count - 1, 0),
            len(movement_data.translations),
            len(movement_data.rotations),
        )
        return MovementData(
            frame_info_type=movement_data.frame_info_type,
            translations=[
                Vector((0.0, 0.0, 0.0)),
                *(translation.copy() for translation in movement_data.translations[:sample_count]),
            ],
            rotations=[
                Quaternion((1.0, 0.0, 0.0, 0.0)),
                *(rotation.copy() for rotation in movement_data.rotations[:sample_count]),
            ],
        )


    @staticmethod
    def _native_default_tuple(node: DefaultAnimationNode) -> tuple[float, ...]:
        rotation = node.rotation
        translation = node.translation / 100.0
        return (
            translation.x,
            translation.y,
            translation.z,
            rotation.x,
            rotation.y,
            rotation.z,
            rotation.w,
            node.scale,
        )

    def _native_frame_tuples(self, frame: FrameChannels) -> list[tuple[float, ...]]:
        result = []
        for translation, source_rotation, scale in zip(
                frame.translations, frame.rotations, frame.scales):
            rotation = source_rotation.copy()
            if self.game == 'halo1':
                rotation.invert()
            translation = translation / 100.0
            result.append((
                translation.x,
                translation.y,
                translation.z,
                rotation.x,
                rotation.y,
                rotation.z,
                rotation.w,
                scale,
            ))
        return result

    def _native_frame_channels(self, transforms) -> FrameChannels:
        translations = []
        rotations = []
        scales = []
        for transform in transforms:
            tx, ty, tz, qx, qy, qz, qw, scale = transform
            translations.append(Vector((tx, ty, tz)) * 100.0)
            rotation = Quaternion((qw, qx, qy, qz))
            if self.game == 'halo1':
                rotation.invert()
            rotations.append(rotation)
            scales.append(scale)
        return FrameChannels(translations, rotations, scales)

    def _prepend_native_leading_frame(self, animation_data: AnimationData, native_pose: dict) -> None:
        transforms = native_pose.get('leading_frame') or ()
        if len(transforms) != animation_data.node_count:
            return
        frame = self._native_frame_channels(transforms)
        for node_index in range(animation_data.node_count):
            animation_data.translations[node_index].insert(0, frame.translations[node_index])
            animation_data.rotations[node_index].insert(0, frame.rotations[node_index])
            animation_data.scales[node_index].insert(0, frame.scales[node_index])
        animation_data.frame_count += 1

    def _best_overlay_base_animation(
        self,
        tag_animation: Animation,
        graph: dict,
        all_tag_animations: list[Animation],
    ) -> Animation | None:
        if tag_animation.name.tag_name.lower() in POSE_OVERLAY_REST_BASE_NAMES:
            return None

        candidate_name_groups = self._base_animation_candidate_name_groups(graph, tag_animation)
        candidate_names = [name for group in candidate_name_groups for name in group]
        raw_candidates = []
        resolved_candidates = []
        for names in candidate_name_groups:
            raw_candidates = self._get_base_animation_candidates(
                graph, names, tag_animation.animation_type)
            resolved_candidates = self._resolved_base_candidates(
                raw_candidates, all_tag_animations)
            if resolved_candidates:
                break

        # Classic graphs such as Halo 1 have no mode/state graph block. Names
        # still carry enough scope information to select the closest action;
        # this also covers later tags with incomplete graph entries.
        if not resolved_candidates and tag_animation.name.valid and not tag_animation.name.custom:
            for state in self._base_state_candidates(
                    tag_animation.name, tag_animation.animation_type):
                base_name = tag_animation.name.copy()
                base_name.state = state
                base_name.destination_mode = ""
                base_name.destination_state = ""
                base_name.direction = ""
                base_name.region = ""
                candidate = self._seek_best_matching_base_animation(
                    tag_animation, base_name, all_tag_animations)
                if candidate is not None:
                    resolved_candidates = [candidate]
                    break

        self._debug_print_base_animation_candidates(
            tag_animation,
            candidate_names,
            raw_candidates,
            resolved_candidates,
            "pose overlay uses rest base" if tag_animation.name.tag_name.lower() in POSE_OVERLAY_REST_BASE_NAMES else "",
        )
        return resolved_candidates[0] if resolved_candidates else None

    def _animation_data_from_native_pose(self, pose: dict) -> AnimationData:
        frames = pose['frames']
        frame_count = len(frames)
        node_count = len(frames[0]) if frames else 0
        translations: list[list[Vector]] = [[] for _ in range(node_count)]
        rotations: list[list[Quaternion]] = [[] for _ in range(node_count)]
        scales: list[list[float]] = [[] for _ in range(node_count)]
        for frame in frames:
            if len(frame) != node_count:
                raise ValueError('blam-tags returned inconsistent animation frame sizes')
            for node_index, transform in enumerate(frame):
                tx, ty, tz, qx, qy, qz, qw, scale = transform
                translations[node_index].append(Vector((tx, ty, tz)) * 100.0)
                rotation = Quaternion((qw, qx, qy, qz))
                if self.game == 'halo1':
                    rotation.invert()
                rotations[node_index].append(rotation)
                scales[node_index].append(scale)
        flags = pose.get('animated_node_flags')
        if flags is not None and (len(flags) != node_count or any(len(row) != 3 for row in flags)):
            raise ValueError('Animation channel masks do not match the decoded nodes')
        return AnimationData(
            frame_count,
            translations,
            rotations,
            scales,
            [bool(row[1]) for row in flags] if flags is not None else [True] * node_count,
            [bool(row[0]) for row in flags] if flags is not None else [True] * node_count,
            [bool(row[2]) for row in flags] if flags is not None else [True] * node_count,
        )

    def _authoring_decode_tag(self):
        """Disable runtime parent correction on a detached decoding copy only.

        The bundled native decoder applies full parent corrections to playback.
        Tool needs authoring channels and a separate reference frame instead.
        Clear every local shared record so aliases take the same decoding path.
        """
        cached = getattr(self, '_authoring_decode_source', None)
        if cached is not None:
            return cached
        source = getattr(self, '_skeleton_decode_source', None) or self.tag
        if self.game == 'halo2':
            # Classic tags need their schema when reopening a detached copy.
            from tempfile import TemporaryDirectory
            with TemporaryDirectory(prefix='foundry_animation_') as directory:
                path = Path(directory, 'animation.model_animation_graph')
                source.write_atomic(path)
                cloned = type(source).read_classic(path, self.definitions / self.definitions_profile / 'model_animation_graph.json')
        else:
            cloned = type(source).read_from_bytes(source.write_to_bytes())
        root = cloned.root()
        for prefix in ('definitions', 'resources'):
            field = root.field_path(f'{prefix}/animations')
            if field is None:
                continue
            for animation in field.as_block():
                shared = animation.field('shared animation data')
                records = shared.as_block() if shared is not None else (animation,)
                for record in records:
                    parents = record.field('object-space parent nodes')
                    if parents is not None:
                        parents.as_block().clear()
        self._authoring_decode_source = cloned
        return cloned

    def _static_authoring_reference(self, tag_animation, defaults):
        """Ask the native overlay composer for static channels, even on replacements.

        Change only detached decoding metadata, restore it even on failure, and
        discard playback from this probe (replacement values are not deltas).
        This also handles H4 shared-static codecs without duplicating decoding.
        """
        tag = self._authoring_decode_tag()
        if tag_animation.animation_type == AnimationType.OVERLAY:
            return tag.animation_pose(tag_animation.index, defaults)['leading_frame']
        root = tag.root()
        animations = root.field_path('definitions/animations')
        if animations is None:
            animations = root.field_path('resources/animations')
        animation = animations.as_block()[tag_animation.index]
        shared = animation.field('shared animation data')
        record = shared.as_block()[0] if shared is not None else animation
        kind = record.field('animation type')
        if kind is None:
            kind = record.field('type')
        previous = kind.value
        try:
            kind.set(1)  # base=0, overlay=1, replacement=2
            return tag.animation_pose(tag_animation.index, defaults)['leading_frame']
        finally:
            kind.set(previous)

    def _reconstruct_authoring_pose(self, tag_animation, native_pose, defaults, resource, recovery=None, fallback=None):
        parents = [node.parent_index for node in defaults]
        references = {}
        parent_records = []
        for node, translation, rotation, scale, use_t, use_r, use_s, motion_root in self._object_space_parent_transform_targets(tag_animation):
            transform = (*[v / 100.0 for v in translation], rotation.x, rotation.y, rotation.z, rotation.w, scale)
            references[node] = transform
            parent_records.append({'node': node, 'orientation': transform,
                                   'translation': use_t, 'rotation': use_r, 'scale': use_s,
                                   'motion_root': motion_root})
        pose, diagnostics = authoring_pose(native_pose, parents, resource, references,
                                            tag_animation.animation_type == AnimationType.OVERLAY,
                                            *(recovery or (None, None, None)))
        diagnostics['fallback_animation'] = fallback
        metadata = source_metadata(resource, diagnostics)
        metadata['object_space_parents'] = parent_records
        metadata['node_names'] = [node.name for node in defaults]
        self._imported_authoring_metadata[tag_animation.index] = metadata
        if (diagnostics.get('offset_translation_error', 0) > .001
                or diagnostics.get('offset_rotation_error_degrees', 0) > .1):
            utils.print_warning(
                f'Animation [{tag_animation.name.tag_name}] authoring reference could not fully reproduce '
                f'its object-space offsets (position error {diagnostics["offset_translation_error"]:.6f}, '
                f'rotation error {diagnostics["offset_rotation_error_degrees"]:.3f} degrees). '
                'The source channel masks and reconstruction diagnostics have been retained.')
        return pose

    def _halo1_animation_channel_flags(self, index: int, node_count: int) -> list[list[bool]]:
        fields = self.tag.root().field('animations').as_block()[index].fields()
        # CE stores two 32-bit words per component, with the same name on each word.
        masks = []
        for name in ('node rotation flag data', 'node transform flag data', 'node scale flag data'):
            low, high = (int(field.value) & 0xffffffff for field in fields if field.name == name)
            masks.append(low | (high << 32))
        return [[bool(mask & (1 << node)) for mask in masks] for node in range(node_count)]

    def _halo1_animation_movement(self, index: int) -> MovementData | None:
        """Frame-info floats follow the tag byte order, not the compressed pose.

        CE tags can retain a little-endian compressed stream inside a big-endian
        tag. The bundled native decoder uses that stream's order for movement
        too, so read the independent frame-info blob with the tag's order here.
        """
        from blam_tags import Endian

        element = self.tag.root().field('animations').as_block()[index]
        kind = FrameInfoType(element.field('frame info type').options().current)
        components = {FrameInfoType.DX_DY: 2, FrameInfoType.DX_DY_DYAW: 3,
                      FrameInfoType.DX_DY_DZ_DYAW: 4}.get(kind)
        if kind == FrameInfoType.NONE:
            return None
        if components is None:
            raise ValueError(f'Unsupported Halo 1 movement type: {kind.name}')
        data = element.field('frame info').value
        stride = components * 4
        count = min(len(data) // stride, max(1, element.field('frame count').value))
        if not count:
            return None
        fmt = ('>' if self.tag.endian == Endian.Be else '<') + 'f' * components
        translations, rotations = [], []
        for frame in range(count):
            values = struct.unpack_from(fmt, data, frame * stride)
            dz = values[2] if kind == FrameInfoType.DX_DY_DZ_DYAW else 0.0
            translations.append(Vector((values[0], values[1], dz)) * 100.0)
            rotations.append(Euler((0.0, 0.0, values[-1])).to_quaternion()
                             if components > 2 else Quaternion((1.0, 0.0, 0.0, 0.0)))
        return MovementData(kind, translations, rotations)

    def _native_animation_movement(
        self, pose: dict[str, object],
    ) -> MovementData | None:
        raw_records = pose.get('movement')
        if raw_records is None or raw_records == []:
            return None
        if not isinstance(raw_records, list):
            raise TypeError(
                f'{self.path}: blam-tags returned malformed animation movement data')
        records = cast(
            list[tuple[float, float, float, float, float, float, float]],
            raw_records)
        kind_name = str(pose.get('movement_kind', ''))
        frame_info_type = NATIVE_MOVEMENT_KINDS.get(kind_name)
        if frame_info_type is None or frame_info_type == FrameInfoType.NONE:
            raise ValueError(
                f'{self.path}: blam-tags returned movement records with '
                f'unsupported kind {kind_name!r}')
        return MovementData(
            frame_info_type,
            [Vector((record[0], record[1], record[2])) * 100.0
             for record in records],
            [Quaternion((record[6], record[3], record[4], record[5]))
             for record in records],
        )

    def _build_animation(self, tag_animation: Animation, defaults, overlay_defaults, graph, shared_static_codec, resource_cache, animation_cache, all_tag_animations, final_frame_stack=None, *,
                         preview_frames=None, restore_replacement_reference=False):
        index = tag_animation.index
        if index in animation_cache:
            return animation_cache[index]
        pose_method = 'animation_pose_classic' if self.game == 'halo1' else 'animation_pose'
        decode_tag = getattr(self, '_skeleton_decode_source', None) or self.tag
        animation_pose = getattr(decode_tag, pose_method, None)
        if animation_pose is None:
            raise RuntimeError(
                'The loaded blam-tags binding predates native animation decoding. '
                'Restart Blender after updating Foundry so it loads the bundled wheel.'
            )
        pose_defaults = [self._native_default_tuple(node) for node in defaults]
        runtime_replacement = preview_frames is not None and index == getattr(self, '_preview_correction_index', None)
        resource = None
        if self.game in {'reach', 'halo4', 'halo2a'}:
            resource = resource_cache.get(index)
            if index not in resource_cache:
                resource = read_authoring_resource(self.tag, tag_animation.resource_group,
                                                   tag_animation.resource_group_member, len(defaults))
                resource_cache[index] = resource
        recovery = None
        singular_reference = False
        if (not runtime_replacement and resource is not None
                and tag_animation.animation_type in (AnimationType.OVERLAY, AnimationType.REPLACEMENT)):
            references = {}
            for node, translation, rotation, scale, *_ in self._object_space_parent_transform_targets(tag_animation):
                references[node] = (*[v / 100.0 for v in translation], rotation.x, rotation.y, rotation.z, rotation.w, scale)
            try:
                recovery = recover_reference(
                    pose_defaults, self._static_authoring_reference(tag_animation, pose_defaults),
                    [node.parent_index for node in defaults], resource, references)
            except SingularAnimationReference as error:
                utils.print_warning(f'{tag_animation.name.tag_name}: {error}. Importing the runtime pose.')
                singular_reference = True
        selected_base_animation = None
        base_animation = None
        if (not singular_reference
                and tag_animation.animation_type in (AnimationType.OVERLAY, AnimationType.REPLACEMENT)
                and (recovery is None or not recovery[1].all())):
            selected_base_animation = self._best_overlay_base_animation(
                tag_animation, graph, all_tag_animations)
            if selected_base_animation is not None:
                base_animation = self._build_animation(
                    selected_base_animation,
                    defaults,
                    overlay_defaults,
                    graph,
                    shared_static_codec,
                    resource_cache,
                    animation_cache,
                    all_tag_animations,
                    final_frame_stack,
                )
                if base_animation.frame_count:
                    pose_defaults = self._native_frame_tuples(base_animation.first_frame())
        if recovery is not None:
            # Borrow only unknown components; recovered source values always win.
            reference, known, sources = recovery
            for c, (lo, hi) in enumerate(((3, 7), (0, 3), (7, 8))):
                for node in range(len(defaults)):
                    if not known[node, c]:
                        reference[node, lo:hi] = pose_defaults[node][lo:hi]
                        sources[node, c] = 'fallback_animation' if base_animation is not None else 'provisional_model_default'
        if not hasattr(self, '_imported_authoring_metadata'):
            self._imported_authoring_metadata = {}
        legacy_replacement = (self.game in {'halo2', 'halo3', 'halo3odst'}
                              and tag_animation.animation_type == AnimationType.REPLACEMENT)
        if runtime_replacement or singular_reference:
            # Keep the object-space parent records on the copy used for playback.
            # The native decoder evaluates them in the graph's own convention.
            native_pose = animation_pose(index, pose_defaults)
            if resource is not None:
                native_pose['animated_node_flags'] = resource.animated.tolist()
        elif legacy_replacement:
            from ..legacy.halo2_replacement import (
                ReplacementReferenceConflict, read_channels, reference_pose, authoring_pose as legacy_authoring_pose,
            )
            flags = read_channels(decode_tag, index, len(defaults))
            corrections = [(node, (*[v / 100.0 for v in translation], rotation.x, rotation.y, rotation.z, rotation.w, scale))
                           for node, translation, rotation, scale, *_ in self._object_space_parent_transform_targets(tag_animation)]
            native_pose = (self._authoring_decode_tag().animation_pose(index, pose_defaults)
                           if corrections else animation_pose(index, pose_defaults))
            editable_reference = True
            if preview_frames is None or restore_replacement_reference:
                # Without a moving base, use the authored parent reference
                # for the inactive channels of the standalone replacement.
                try:
                    native_pose = legacy_authoring_pose(
                        native_pose, flags, [node.parent_index for node in defaults], corrections)
                except ReplacementReferenceConflict as error:
                    utils.print_warning(f'{tag_animation.name.tag_name}: {error}. Importing the runtime pose.')
                    native_pose = animation_pose(index, pose_defaults)
                    editable_reference = False
            if preview_frames is None and editable_reference:
                native_pose, adjusted = reference_pose(native_pose, flags)
                self._imported_authoring_metadata[index] = {
                    'version': 1, 'game': self.game, 'animation_type': 'replacement',
                    'animated_node_flags': flags, 'node_names': [node.name for node in defaults],
                    'reference_adjustments': adjusted,
                }
            # Keep the source-format mask even when importing an editable
            # action or converting the clip to a Reach-style skeleton.
            native_pose['animated_node_flags'] = flags
        elif resource is not None and tag_animation.animation_type in (AnimationType.OVERLAY, AnimationType.REPLACEMENT):
            native_pose = self._authoring_decode_tag().animation_pose(index, pose_defaults)
            try:
                native_pose = self._reconstruct_authoring_pose(
                    tag_animation, native_pose, defaults, resource, recovery,
                    selected_base_animation.name.tag_name if selected_base_animation else None)
            except SingularAnimationReference as error:
                utils.print_warning(f'{tag_animation.name.tag_name}: {error}. Importing the runtime pose.')
                native_pose = animation_pose(index, pose_defaults)
                native_pose['animated_node_flags'] = resource.animated.tolist()
        else:
            native_pose = animation_pose(index, pose_defaults)
            if resource is not None:
                native_pose['animated_node_flags'] = resource.animated.tolist()
                self._imported_authoring_metadata[index] = source_metadata(resource, {})
                self._imported_authoring_metadata[index]['node_names'] = [node.name for node in defaults]
        if self.game == 'halo1' and tag_animation.animation_type == AnimationType.OVERLAY:
            from ..legacy.writers import halo1_overlay_pose
            native_pose = halo1_overlay_pose(native_pose)
        elif self.game == 'halo1' and tag_animation.animation_type == AnimationType.REPLACEMENT:
            native_pose['animated_node_flags'] = self._halo1_animation_channel_flags(index, len(defaults))
        animation_data = self._animation_data_from_native_pose(native_pose)
        if tag_animation.animation_type in (AnimationType.NONE, AnimationType.BASE):
            movement = None
            if not getattr(self, '_no_root_movement', False):
                movement = (self._halo1_animation_movement(index) if self.game == 'halo1'
                            else self._native_animation_movement(native_pose))
            layer_base = preview_frames in (_PreviewFrames.LAYER_BASE, _PreviewFrames.LOOPING_BASE)
            if layer_base:
                self._preview_base_period = animation_data.frame_count
            include_endpoint = preview_frames in (None, _PreviewFrames.BASE_WITH_ENDPOINT)
            if preview_frames == _PreviewFrames.LOOPING_BASE and movement and movement.translations:
                # Evaluate the last movement delta using the pose at the start
                # of the next cycle. This endpoint is used only for stride.
                append_final_frame(animation_data, animation_data.first_frame())
            elif include_endpoint:
                append_final_frame(animation_data)
            if movement is not None:
                if (include_endpoint and self.game in {'halo3', 'halo3odst'}
                        and getattr(self, '_biped_controller_node', None) is None
                        and movement.frame_info_type == FrameInfoType.DX_DY
                        and movement.translations and animation_data.frame_count > 1
                        and animation_data.node_count):
                    # Tool derives XY motion from the source endpoints. Its
                    # discarded final frame returns to the initial in-place XY;
                    # copying the last retained residual would skew extraction.
                    # Movement accumulation below adds the actual displacement.
                    root_translations = animation_data.translations[0]
                    root_translations[-1].x = root_translations[0].x
                    root_translations[-1].y = root_translations[0].y
                if getattr(self, '_biped_controller_node', None) is not None:
                    from ..legacy.biped_controller import movement_matrices
                    self._biped_controller_frames[id(animation_data)] = movement_matrices(
                        movement, animation_data.frame_count,
                        current_heading=self.game in {'halo2', 'halo3', 'halo3odst'},
                        fixed_axes=self.game == 'halo1')
                if getattr(self, '_reach_pedestal_node', None) is not None:
                    self._reach_unmoved_roots[id(animation_data)] = [
                        Matrix.LocRotScale(translation, rotation, Vector.Fill(3, scale))
                        for translation, rotation, scale in zip(
                            animation_data.translations[0], animation_data.rotations[0], animation_data.scales[0])
                    ]
                if layer_base and self._biped_controller_node is None and animation_data.node_count:
                    self._preview_base_roots = [
                        Matrix.LocRotScale(translation, rotation, Vector.Fill(3, scale))
                        for translation, rotation, scale in zip(
                            animation_data.translations[0], animation_data.rotations[0], animation_data.scales[0])
                    ]
                apply_movement_data(
                    animation_data,
                    self._movement_data_from_second_frame(
                        movement, animation_data.frame_count),
                    # H1 Tool stores differences in the authored trajectory's
                    # fixed axes. Rotating these deltas again changes turns.
                    # Yaw still accumulates independently for root orientation.
                    rotate_translation_deltas=self.game != 'halo1',
                    # H2/H3/ODST Tool express translation deltas in the heading
                    # after this step's yaw, rather than the previous heading.
                    translation_uses_current_rotation=self.game in {'halo2', 'halo3', 'halo3odst'},
                    yaw_uses_relative_pose=(self.game in {'halo3', 'halo3odst'}
                                            and getattr(self, '_biped_controller_node', None) is None),
                )
        elif self.game == 'halo1' and tag_animation.animation_type == AnimationType.REPLACEMENT:
            # H1 JMR keeps the first authored frame and drops the last one.
            # A leading reference (as used by JMO) would shift playback and
            # discard the source clip's final frame instead.
            if preview_frames is None:
                append_final_frame(animation_data)
        elif preview_frames is not None:
            if tag_animation.animation_type == AnimationType.OVERLAY and animation_data.frame_count:
                reference = native_pose.get('leading_frame') or pose_defaults
                if len(reference) != animation_data.node_count:
                    raise ValueError('The overlay reference does not match the decoded skeleton')
                self._preview_overlay_reference = self._native_frame_channels(reference)
                if tag_animation.is_pose_overlay:
                    self._apply_pose_overlay_blend_screen_control_basis(
                        tag_animation, animation_data, self._preview_overlay_reference)
        elif tag_animation.animation_type in (AnimationType.OVERLAY, AnimationType.REPLACEMENT):
            self._prepend_native_leading_frame(animation_data, native_pose)
            self._debug_print_original_reference_pose_source(
                tag_animation, selected_base_animation, base_animation)
            base_frame = animation_data.first_frame()
            self._debug_print_applied_base_animation(
                tag_animation,
                selected_base_animation,
                base_animation,
                base_frame,
                self._object_space_parent_transform_targets(tag_animation),
                [],
                [],
            )
            if tag_animation.is_pose_overlay:
                self._apply_pose_overlay_blend_screen_control_basis(tag_animation, animation_data)
        animation_cache[index] = animation_data
        return animation_data

    def _animation_transforms(self, tag_animation, defaults, overlay_defaults, nodes, graph, shared_static_codec,
                              resource_cache, animation_cache, all_tag_animations, *, preview_frames=None,
                              restore_replacement_reference=False):
        animation_data = self._build_animation(
            tag_animation, defaults, overlay_defaults, graph, shared_static_codec, resource_cache,
            animation_cache, all_tag_animations, preview_frames=preview_frames,
            restore_replacement_reference=restore_replacement_reference)
        converter = getattr(self, '_legacy_converter', None)
        frames = converter.frames(tag_animation, animation_data) if converter else animation_data.frame_matrices()
        pedestal_node = getattr(self, '_reach_pedestal_node', None)
        transition_offset = None
        state = tag_animation.name.state.lower()
        exiting = 'exit' in state or 'ejection' in state
        entering = 'enter' in state
        if pedestal_node is not None and frames and (entering or exiting):
            # Exit/ejection from the root to the final pelvis offset; enter from the
            # initial pelvis offset back to the root. Keep all other bone motion
            # on the pelvis, including rotation and deviations from this line.
            endpoint = frames[0 if entering else -1][0]
            endpoint = import_transform.armature_bone_matrix(endpoint, root=True)
            pelvis_rest = import_transform.armature_bone_matrix(
                Matrix.Translation(defaults[0].translation), root=True)
            transition_offset = endpoint.translation - pelvis_rest.translation
            # Parameterize the straight pedestal path by pelvis distance traveled,
            # so pauses and bursts of movement happen on the same frames. Source
            # space has the same distance ratios after the import rotation/scale.
            distances = [0.0]
            for previous, current in zip(frames, frames[1:]):
                distances.append(distances[-1] + (current[0].translation - previous[0].translation).length)
            total_distance = distances[-1]
            transition_progress = ([distance / total_distance for distance in distances]
                                   if total_distance > 1e-8 else
                                   [index / max(len(frames) - 1, 1) for index in range(len(frames))])
        transforms = {}
        for frame_index, frame_matrices in enumerate(frames, start=1):
            frame_transforms = {}
            for node, matrix in zip(nodes, frame_matrices):
                matrix = import_transform.armature_bone_matrix(matrix, root=node.parent is None)
                frame_transforms[node] = matrix
            controller_node = getattr(self, '_biped_controller_node', None)
            if controller_node is not None:
                controller_frames = self._biped_controller_frames.get(id(animation_data))
                controller = (controller_frames[frame_index-1] if controller_frames
                              else Matrix.Identity(4))
                controller = import_transform.armature_bone_matrix(controller, root=True)
                for node in nodes:
                    if node.parent is None:
                        frame_transforms[node] = controller.inverted_safe() @ frame_transforms[node]
                frame_transforms[controller_node] = controller
            if pedestal_node is not None:
                from ..tools.animation.legacy_import import split_root_movement
                root = nodes[0]
                if transition_offset is not None:
                    progress = transition_progress[frame_index - 1]
                    weight = 1.0 - progress if entering else progress
                    pedestal = Matrix.Translation(transition_offset * weight) @ self._reach_pedestal_rest
                    frame_transforms[root] = pedestal.inverted_safe() @ frame_transforms[root]
                    frame_transforms[pedestal_node] = pedestal
                else:
                    unmoved_roots = self._reach_unmoved_roots.get(id(animation_data))
                    unmoved = (import_transform.armature_bone_matrix(unmoved_roots[frame_index - 1], root=True)
                               if unmoved_roots else frame_transforms[root])
                    frame_transforms[pedestal_node], frame_transforms[root] = split_root_movement(
                        frame_transforms[root], unmoved, self._reach_pedestal_rest)
            transforms[frame_index] = frame_transforms
        return transforms

    @staticmethod
    def _preview_base_loops(name: utils.AnimationName) -> bool:
        if name.type != utils.AnimationStateType.ACTION:
            return False
        state = name.state.casefold().replace('-', '_')
        tokens = state.split('_')
        return (state == 'airborne' or tokens[0] in PREVIEW_LOOP_STATES) and not any(
            token in PREVIEW_ONE_SHOT_TOKENS for token in tokens)

    def _bake_layer_replacement_corrections(self, pose, targets, base_motion, correction_nodes):
        # Resolve each corrected boundary against the already-composed parent.
        # Only the recorded components move into object space; other channels
        # still follow the base pose through the normal hierarchy.
        cache = {}
        for node, translate, rotate, scale in correction_nodes:
            parent = self._node_world_matrix(node.parent, pose, cache)
            corrected = parent.inverted_safe() @ base_motion @ targets[node]
            pose[node] = self._object_space_component_target_matrix(pose[node], corrected, translate, rotate, scale)

    def _legacy_preview_correction_channels(self, records, nodes, layer_data):
        # Halo 2 through ODST store an object-space reference on the parent. The sampler
        # applies it only to the animated components of each immediate child.
        references = {}
        for index, translation, rotation, scale, use_t, use_r, use_s, _ in records:
            if 0 <= index < len(nodes):
                reference = Matrix.LocRotScale(translation, rotation, Vector.Fill(3, scale))
                # The sampled pelvis already has the controller's scene
                # rotation removed. Express the reference in that same space.
                reference = import_transform.armature_bone_matrix(reference, root=self._biped_controller_node is None)
                references[nodes[index]] = reference, (use_t, use_r, use_s)
        corrections = {}
        for child, animated_t, animated_r, animated_s in zip(
                nodes, layer_data.translation_flags, layer_data.rotation_flags, layer_data.scale_flags):
            if child.parent not in references:
                continue
            reference, (use_t, use_r, use_s) = references[child.parent]
            components = use_t and animated_t, use_r and animated_r, use_s and animated_s
            if any(components):
                corrections[child] = reference, components
        return corrections

    def _apply_legacy_preview_corrections(self, pose, base_pose, corrections):
        cache = {}
        for child, (reference, (use_t, use_r, use_s)) in corrections.items():
            parent = self._node_world_matrix(child.parent, base_pose, cache)
            offset_t, offset_r, offset_s = (parent.inverted_safe() @ reference).decompose()
            translation, rotation, scale = pose[child].decompose()
            pose[child] = Matrix.LocRotScale(
                offset_t + translation if use_t else translation,
                offset_r @ rotation if use_r else rotation,
                Vector(a * b for a, b in zip(offset_s, scale)) if use_s else scale,
            )

    def _preview_overlay_reference_pose(self, nodes, first_layer_pose):
        source = self._preview_overlay_reference
        controller = self._biped_controller_node
        pose = {}
        for i, node in enumerate(nodes):
            matrix = Matrix.LocRotScale(source.translations[i], source.rotations[i],
                                        Vector.Fill(3, source.scales[i]))
            matrix = import_transform.armature_bone_matrix(matrix, root=node.parent is None)
            if controller is not None and node.parent is None:
                matrix = first_layer_pose[controller].inverted_safe() @ matrix
            pose[node] = matrix
        return pose

    def _apply_preview_object_space_offsets(self, pose, base_pose, offsets, sample, root_motion=None):
        base_cache = {}
        pose_cache = {}
        for node, samples in offsets:
            translation, rotation = samples[sample]
            base_matrix = self._node_world_matrix(node, base_pose, base_cache)
            if root_motion is not None:
                base_matrix = root_motion.inverted_safe() @ base_matrix
            loc, rot, sca = base_matrix.decompose()
            target = Matrix.LocRotScale(loc + translation, (rot @ rotation).normalized(), sca)
            if root_motion is not None:
                target = root_motion @ target
            if node.parent is not None:
                parent = self._node_world_matrix(node.parent, pose, pose_cache)
                pose[node] = parent.inverted_safe() @ target
            else:
                pose[node] = target
            pose_cache[node] = target

    def _compose_preview_layers(self, layer, layer_data, base, nodes, *, overlay, loop_base,
                                correction_nodes=(), legacy_corrections=None, object_space_offsets=()):
        period = self._preview_base_period
        if period < 1:
            raise ValueError('The base animation has no decoded frames to preview')

        controller = self._biped_controller_node
        motion_node = controller or nodes[0]
        cycle_motion = (base[period + 1][motion_node] @ base[1][motion_node].inverted_safe()
                        if period + 1 in base else Matrix.Identity(4))
        unmoved_roots = [import_transform.armature_bone_matrix(root, root=True)
                         for root in self._preview_base_roots]
        channels = [(node, translate, rotate, scale) for node, translate, rotate, scale in zip(
            nodes, layer_data.translation_flags, layer_data.rotation_flags, layer_data.scale_flags)
            if translate or rotate or scale]
        first_layer_pose = layer[1]
        correction_frames = {}
        if correction_nodes:
            for frame, pose in layer.items():
                cache = {}
                correction_frames[frame] = {node: self._node_world_matrix(node, pose, cache)
                                            for node, *_ in correction_nodes}
        reference = {}
        if overlay:
            reference = {node: matrix.decompose() for node, matrix in
                         self._preview_overlay_reference_pose(nodes, first_layer_pose).items()}

        layer_end = len(layer)
        # Finish a full cycle for looping bases. Hold a one-shot base while the layer finishes.
        frame_end = ((layer_end + period - 1) // period) * period if loop_base else max(period, layer_end)
        # The next cycle's first pose supplies the return key outside playback.
        return_frame = frame_end + 1 if loop_base and not overlay else None
        first_channels = ({node: first_layer_pose[node].decompose() for node, *_ in channels}
                          if return_frame is not None else {})
        transforms = {}
        motion = Matrix.Identity(4)
        for frame in range(1, (return_frame or frame_end) + 1):
            base_frame = (frame - 1) % period + 1 if loop_base else min(frame, period)
            if base_frame == 1 and frame > 1 and loop_base:
                motion = motion @ cycle_motion

            pose = base[base_frame].copy()
            root_motion = (pose[motion_node] @ unmoved_roots[base_frame - 1].inverted_safe()
                           if unmoved_roots else None)
            layer_pose = layer.get(frame, first_layer_pose)
            blend = 0.0
            if return_frame is not None and layer_end < frame < return_frame:
                layer_pose = layer[layer_end]
                blend = (frame - layer_end) / (return_frame - layer_end)
            for node, translate, rotate, scale in channels:
                layer_loc, layer_rot, layer_scale = layer_pose[node].decompose()
                if blend:
                    first_loc, first_rot, first_scale = first_channels[node]
                    layer_loc = layer_loc.lerp(first_loc, blend)
                    layer_rot = layer_rot.slerp(first_rot, blend)
                    layer_scale = layer_scale.lerp(first_scale, blend)

                if root_motion is not None and node is motion_node:
                    unmoved = unmoved_roots[base_frame - 1]
                    loc, rot, sca = unmoved.decompose()
                else:
                    loc, rot, sca = pose[node].decompose()
                if overlay:
                    ref_loc, ref_rot, ref_scale = reference[node]
                    if translate:
                        loc += layer_loc - ref_loc
                    if rotate:
                        rot = (rot @ ref_rot.inverted() @ layer_rot).normalized()
                    if scale:
                        sca = Vector(value * sample / ref if abs(ref) > tolerance else value
                                     for value, sample, ref in zip(sca, layer_scale, ref_scale))
                else:
                    loc = layer_loc if translate else loc
                    rot = layer_rot if rotate else rot
                    sca = layer_scale if scale else sca
                matrix = Matrix.LocRotScale(loc, rot, sca)
                pose[node] = root_motion @ matrix if root_motion is not None and node is motion_node else matrix
            if object_space_offsets:
                sample = frame - 1 if frame <= layer_end else 0
                self._apply_preview_object_space_offsets(
                    pose, base[base_frame], object_space_offsets, sample, root_motion)
            if correction_nodes:
                targets = correction_frames.get(frame, correction_frames[1])
                if blend:
                    targets = {node: target.lerp(correction_frames[1][node], blend)
                               for node, target in correction_frames[layer_end].items()}
                self._bake_layer_replacement_corrections(
                    pose, targets, root_motion if root_motion is not None else Matrix.Identity(4), correction_nodes)
            if legacy_corrections:
                correction_base = base[base_frame]
                if unmoved_roots:
                    correction_base = correction_base | {motion_node: unmoved_roots[base_frame - 1]}
                self._apply_legacy_preview_corrections(pose, correction_base, legacy_corrections)
            if loop_base and frame > period:
                pose[motion_node] = motion @ pose[motion_node]
            transforms[frame] = pose
        return transforms, frame_end

    def _preview_clip(self, animations, name):
        name_key = compiled_animation_name_key(name, self.game)
        matches = [animation for animation in animations
                   if compiled_animation_name_key(animation.name.tag_name, self.game) == name_key]
        if len(matches) != 1:
            raise ValueError(f'Choose a unique animation from the graph: {name}')
        animation = matches[0]
        if not animation.has_preview_frames:
            raise ValueError(f'{name} has no standalone clip to preview')
        return animation
        
    def _add_animation_settings(
        self,
        tag_animation: Animation,
        blender_animation,
        settings: AnimationImportSettings,
    ):
        blender_animation.author_type = 'BLENDER'
        blender_animation.weight = settings.weight
        blender_animation.loop_frame_index = settings.loop_frame_index
        for name in (
            'disable_interpolation_in', 'disable_interpolation_out',
            'disable_mode_ik', 'disable_weapon_ik', 'disable_weapon_aim',
            'disable_look_screen', 'disable_transition_adjustment',
            'force_weapon_ik_on', 'enable_animated_source_interpolation',
            'disable_ik_sets', 'disable_ik_chains',
            'translate_and_scale_root_only',
            'enable_blend_out_on_replacement_anims',
            'override_player_input_with_motion',
            'disable_subframe_interp_on_loop',
            'override_blend_in_time', 'override_blend_out_time',
            'pca_group_name',
        ):
            setattr(blender_animation, name, getattr(settings, name))
        
        match tag_animation.compression:
            case Compression.medium_compression | Compression.reach_medium_compression:
                blender_animation.compression = "Medium"
            case Compression.rough_compression | Compression.reach_rough_compression:
                blender_animation.compression = "Rough"
            case Compression.uncompressed:
                blender_animation.compression = "Uncompressed"
        
    def _set_imported_animation_type(self, tag_animation, blender_animation, node_names, target_game):
        nodes_count = len(node_names)
        match tag_animation.animation_type:
            case AnimationType.NONE | AnimationType.BASE:
                if tag_animation.world_relative:
                    set_animation_enum(blender_animation, 'animation_type', 'world')
                else:
                    set_animation_enum(blender_animation, 'animation_type', 'base')
                match tag_animation.frame_info_type:
                    case FrameInfoType.NONE:
                        set_animation_enum(blender_animation, 'animation_movement_data', 'none')
                    case FrameInfoType.DX_DY:
                        set_animation_enum(blender_animation, 'animation_movement_data', 'xy')
                    case FrameInfoType.DX_DY_DYAW:
                        set_animation_enum(blender_animation, 'animation_movement_data', 'xyyaw')
                    case FrameInfoType.DX_DY_DZ_DYAW:
                        set_animation_enum(blender_animation, 'animation_movement_data', 'xyzyaw')
                    case _:
                        set_animation_enum(blender_animation, 'animation_movement_data', 'full')

            case AnimationType.OVERLAY:
                set_animation_enum(blender_animation, 'animation_type', 'overlay')
                blender_animation.pose_overlay = tag_animation.is_pose_overlay
                offset_nodes = tag_animation.shared_element.SelectField("object space offset nodes")
                if offset_nodes is not None:
                    for node_element in offset_nodes.Elements:
                        n_index = node_element.Fields[0].Value
                        if n_index < 0 or n_index >= nodes_count:
                            continue
                        a_node = blender_animation.animation_nodes.add()
                        a_node.name = node_names[n_index]
                        a_node.node_type = "object_space_offset_node"
                        blender_animation.active_animation_node_index = len(blender_animation.animation_nodes) - 1

            case AnimationType.REPLACEMENT:
                set_animation_enum(blender_animation, 'animation_type', 'replacement')
                replacement_node_indices = set()
                correction_nodes = tag_animation.shared_element.SelectField("object-space parent nodes")
                if self.game in {'halo2', 'halo3', 'halo3odst'} and not self._reach_conversion:
                    set_animation_enum(blender_animation, 'animation_space',
                                       'local' if correction_nodes is not None and correction_nodes.Elements.Count else 'object')
                elif self.game == 'reach' and target_game in {'', 'reach'} and not self._legacy_conversion:
                    set_animation_enum(blender_animation, 'animation_space',
                                       'local' if self.replacement_corrections_match_automatic(tag_animation.index) else 'object')
                for node_element in correction_nodes.Elements if correction_nodes is not None else ():
                    n_index = node_element.Fields[0].Value
                    if n_index < 0 or n_index >= nodes_count or n_index in replacement_node_indices:
                        continue
                    replacement_node_indices.add(n_index)
                    a_node = blender_animation.animation_nodes.add()
                    a_node.name = node_names[n_index]
                    a_node.node_type = "replacement_correction_node"
                    blender_animation.active_animation_node_index = len(blender_animation.animation_nodes) - 1

                offset_node_indices = set()
                offset_nodes = tag_animation.shared_element.SelectField("object space offset nodes")
                if offset_nodes is not None:
                    for node_element in offset_nodes.Elements:
                        n_index = node_element.Fields[0].Value
                        if n_index < 0 or n_index >= nodes_count or n_index in offset_node_indices:
                            continue
                        offset_node_indices.add(n_index)
                        a_node = blender_animation.animation_nodes.add()
                        a_node.name = node_names[n_index]
                        a_node.node_type = "object_space_offset_node"
                        blender_animation.active_animation_node_index = len(blender_animation.animation_nodes) - 1

        fik_anchor_nodes = tag_animation.shared_element.SelectField("forward-invert kinetic anchor nodes")
        if fik_anchor_nodes is not None:
            for node_element in fik_anchor_nodes.Elements:
                n_index = node_element.Fields[0].Value
                if n_index < 0 or n_index >= nodes_count:
                    continue
                a_node = blender_animation.animation_nodes.add()
                a_node.name = node_names[n_index]
                a_node.node_type = "fik_anchor_node"
                blender_animation.active_animation_node_index = len(blender_animation.animation_nodes) - 1


    def to_camera(self, collection: bpy.types.Collection, animation_filter: str) -> bpy.types.Object | None:
        from .camera_track import camera_correction_matrix

        metadata = self.import_metadata()
        if not metadata.nodes:
            utils.print_warning(f'{self.path}: animation graph has no skeleton nodes')
            return None
        self._native_node_usages = metadata.node_usages
        defaults, _, overlay_defaults = self._build_default_animation_nodes(metadata, recover_missing=True)
        root_index = next((index for index, node in enumerate(defaults) if node.parent_index < 0), None)
        if root_index is None:
            utils.print_warning(f'{self.path}: animation graph has no root node')
            return None

        animations = self.get_animations()
        graph = self.to_dict(animations)
        resource_cache = {}
        animation_cache = {}
        animation_filter = animation_filter.replace(' ', ':').casefold()
        scene_rotation = import_transform.rotation_matrix(self.scene_nwo).to_quaternion()
        scene_scale = import_transform.scale_factor(self.scene_nwo)
        camera_rotation = camera_correction_matrix.to_quaternion()
        camera = None
        for animation in animations:
            if (animation.frame_count < 1 or animation.composite_index >= 0
                    or animation_filter not in animation.name.tag_name.casefold()):
                continue
            name = animation.name.data_name
            try:
                data = self._build_animation(
                    animation, defaults, overlay_defaults, graph, None, resource_cache, animation_cache, animations)
            except (ValueError, struct.error) as error:
                utils.print_warning(f'{self.path}: skipping camera animation {name!r}: {error}')
                continue
            if not data.frame_count or root_index >= data.node_count:
                continue
            if camera is None:
                camera_name = f'{self.tag_path.ShortName}_camera'
                camera_data = bpy.data.cameras.new(camera_name)
                camera_data.display_size = 50 * scene_scale
                camera_data.clip_end = 1000
                camera = bpy.data.objects.new(camera_name, camera_data)
                camera.rotation_mode = 'QUATERNION'
                collection.objects.link(camera)
                camera.animation_data_create()

            utils.print_step(name)
            action = bpy.data.actions.new(name)
            slot = action.slots.new('OBJECT', camera.name)
            action.use_fake_user = True
            action.use_frame_range = True
            action.frame_start = 1
            action.frame_end = data.frame_count
            fcurves = utils.get_fcurves(action, slot)
            curves = [fcurves.new(data_path=path, index=index)
                      for path, size in (('location', 3), ('rotation_quaternion', 4))
                      for index in range(size)]
            previous_rotation = None
            for frame, (translation, rotation) in enumerate(
                    zip(data.translations[root_index], data.rotations[root_index]), start=1):
                location = scene_rotation @ (translation * scene_scale)
                rotation = (scene_rotation @ rotation @ camera_rotation).normalized()
                if previous_rotation is not None:
                    rotation.make_compatible(previous_rotation)
                previous_rotation = rotation
                for curve, value in zip(curves, (*location, *rotation)):
                    point = curve.keyframe_points.insert(frame, value, options={'FAST'})
                    point.interpolation = 'LINEAR'
            for curve in curves:
                curve.update()

            entry = self.scene_nwo.animations.add()
            entry.name = name
            entry.frame_start = 1
            entry.frame_end = data.frame_count
            track = entry.action_tracks.add()
            track.object = camera
            track.action = action
            camera.animation_data.action = action
            camera.animation_data.action_slot = slot

        return camera

    def _inherited_preview_base(self, base_graph, base, animations, model, nodes, reference, frame_mode):
        metadata = base_graph.import_metadata()
        if not metadata.nodes and model is not None:
            metadata = base_graph._model_skeleton_fallback(metadata, model)
        defaults, base_nodes, overlay_defaults = base_graph._build_default_animation_nodes(metadata, model)
        base_graph.nodes_count = len(base_nodes)
        base_graph._no_root_movement = self._no_root_movement
        base_graph._biped_controller_node = self._biped_controller_node
        base_graph._biped_controller_frames = {}
        base_graph._preview_base_roots = []
        frames = base_graph._animation_transforms(
            base, defaults, overlay_defaults, base_nodes, base_graph.to_dict(animations), None, {}, {},
            animations, preview_frames=frame_mode,
        )
        self._preview_base_period = base_graph._preview_base_period
        self._preview_base_roots = base_graph._preview_base_roots

        def node_key(node):
            return utils.remove_node_prefix(node.name).casefold()

        by_name = {node.name.casefold(): node for node in base_nodes}
        matches = {node: by_name[node.name.casefold()] for node in nodes if node.name.casefold() in by_name}
        unclaimed = set(base_nodes) - set(matches.values())
        for node in nodes:
            if node not in matches:
                candidates = [source for source in unclaimed if node_key(source) == node_key(node)]
                if len(candidates) == 1:
                    matches[node] = candidates[0]
                    unclaimed.remove(candidates[0])
        if not base_nodes or not nodes or matches.get(nodes[0]) is not base_nodes[0]:
            raise ValueError('The base and layer graphs do not share an animation root')

        # Keep base-only bones when an inherited overlay uses a reduced skeleton.
        targets = {source: node for node, source in matches.items()}
        extras = []
        for source in base_nodes:
            if source not in targets:
                target = Node(source.name)
                targets[source] = target
                matches[target] = source
                extras.append(target)
        indices = {node: index for index, node in enumerate((*nodes, *extras))}
        for node in extras:
            node.parent = targets.get(matches[node].parent)
            node.parent_index = indices.get(node.parent, -1)

        remapped = {}
        for frame, pose in frames.items():
            base_world = {}
            target_world = {}

            def world(node):
                if node not in target_world:
                    if node in matches:
                        target_world[node] = base_graph._node_world_matrix(matches[node], pose, base_world)
                    else:
                        target_world[node] = world(node.parent) @ reference[node] if node.parent else reference[node]
                return target_world[node]

            remapped[frame] = {
                node: world(node.parent).inverted_safe() @ world(node) if node.parent else world(node)
                for node in indices
            }
            if self._biped_controller_node is not None:
                remapped[frame][self._biped_controller_node] = pose[self._biped_controller_node]
        return remapped, extras

    def to_blender(
        self,
        render_model: str,
        armature,
        filter: str,
        import_pca=False,
        scale_animations_to_skeleton=False,
        metadata: AnimationGraphImportMetadata | None = None,
        convert_to_reach=False,
        convert_to_legacy=False,
        legacy_blend_screens=None,
        legacy_circular_aiming=None,
        blend_screen_choices=None,
        convert_animation_names=False,
        target_game: str = '',
        additional_render_models=(),
        cinematic=False,
        *,
        graph_skeleton=None,
        add_biped_controller=False,
        preview_name: str | None = None,
        preview_base_name: str = '',
        preview_base_graph: AnimationTag | None = None,
        preview_include_reference: bool = False,
        preview_skip_final_base_frame: bool = False,
        preview_bake_replacement_corrections: bool = True,
        preview_apply_object_space_offsets: bool = True,
        no_root_movement: bool = False,
    ):
        preview = preview_name is not None
        preview_base = None
        preview_frames = None
        preview_corrections = ()
        self._preview_correction_index = None
        legacy_parent_corrections = self.game in {'halo2', 'halo3', 'halo3odst'}
        if metadata is None:
            raise ValueError('Native animation graph metadata is required')
        self._skeleton_decode_source = None
        render_model_path = (self._resolve_render_model_path(render_model, armature, preview=preview)
                             if graph_skeleton is None else None)
        if not metadata.nodes and self.block_animations.Elements.Count:
            if render_model_path is None:
                raise ValueError('Animation graph has no skeleton nodes and no model tag was found')
            with RenderModelTag(path=render_model_path) as model:
                metadata = self._model_skeleton_fallback(metadata, model)
        self._native_node_usages = metadata.node_usages
        self._imported_authoring_metadata = {}
        self.scale_animations_to_skeleton = scale_animations_to_skeleton
        self._no_root_movement = no_root_movement
        self._reach_conversion = convert_to_reach
        self._legacy_conversion = convert_to_legacy
        self._legacy_converter = None
        self.legacy_frame_maps = {}
        self.reach_duplicate_frames = {}
        self._reach_pedestal_node = None
        self._reach_unmoved_roots = {}
        self._biped_controller_node = None
        self._biped_controller_frames = {}
        reach_bones = None
        if not preview and convert_to_reach:
            from ..tools.animation.legacy_import import prepare_reach_skeleton
            reach_bones = prepare_reach_skeleton(armature)
            if metadata.nodes and metadata.nodes[0].name != reach_bones['pedestal']:
                self._reach_pedestal_node = Node(reach_bones['pedestal'])
                self._reach_pedestal_rest = armature.data.bones[reach_bones['pedestal']].matrix_local.copy()
        elif (self.game in {'halo1', 'halo2', 'halo3', 'halo3odst'}
              and not convert_to_legacy and (preview or target_game in {'', self.game} or add_biped_controller)):
            from ..legacy.biped_controller import controller_bone, ensure_controller
            controller = controller_bone(armature)
            if add_biped_controller and not preview:
                self._biped_controller_node = Node(ensure_controller(armature))
            elif controller is not None:
                self._biped_controller_node = Node(controller.name)
        if not preview and armature is not None and self._biped_controller_node is None:
            from ..tools.rigging import ensure_imported_control_shapes
            ensure_imported_control_shapes(armature)
        actions = []
        animations = []
        if self.block_animations.Elements.Count < 1:
            return print("No animations found in graph")

        pca_animations = {}
        node_names = [node.name for node in metadata.nodes]
        node_usages = metadata.node_usages
        
        model_context = nullcontext(None)
        if render_model_path is not None:
            model_context = RenderModelTag(path=render_model_path)
        elif render_model:
            utils.print_warning(f"Render model [{render_model}] was not found. Falling back to animation graph additional node data for native defaults.")

        with ExitStack() as stack:
            model = stack.enter_context(model_context)
            additional_models = [stack.enter_context(RenderModelTag(path=path))
                                 for path in additional_render_models]
            if graph_skeleton is None:
                graph_skeleton = self._build_default_animation_nodes(
                    metadata, model, additional_models, recover_missing=model is None and not preview)
            defaults, native_nodes, overlay_defaults = graph_skeleton
            shared_static_codec = None
            native_resource_cache = {}
            native_animation_cache = {}
            grounding_source_animation_cache = {}
            nodes_count = len(node_names)
            
            self.nodes_count = nodes_count

            if not preview and armature.animation_data is None:
                armature.animation_data_create()
                
            tag_animations = self.get_animations()
            selected_animations = tag_animations
            if preview:
                selected = self._preview_clip(tag_animations, preview_name)
                selected_animations = [selected]
                if (preview_bake_replacement_corrections and self.game != 'halo1'
                        and selected.animation_type == AnimationType.REPLACEMENT):
                    preview_corrections = self._object_space_parent_transform_targets(selected)
                    if preview_corrections and not legacy_parent_corrections:
                        self._preview_correction_index = selected.index
                preview_frames = _PreviewFrames.CLIP
                if selected.animation_type in (AnimationType.NONE, AnimationType.BASE):
                    if not preview_skip_final_base_frame:
                        preview_frames = _PreviewFrames.BASE_WITH_ENDPOINT
                elif preview_base_name.strip():
                    base_animations = preview_base_graph.get_animations() if preview_base_graph is not None else tag_animations
                    preview_base = self._preview_clip(base_animations, preview_base_name)
                    if preview_base.animation_type not in (AnimationType.NONE, AnimationType.BASE):
                        raise ValueError(f'Choose a base animation for the preview: {preview_base_name}')
                elif preview_include_reference:
                    # Pose sources use the same leading reference as imported actions.
                    preview_frames = None
            # Decode using source graph paths when converting back: H1 hyphens
            # and mode names must not interfere with Reach base-pose matching.
            defer_name_conversion = convert_to_legacy or target_game == 'halo1'
            self._convert_animation_names = convert_animation_names and not defer_name_conversion
            self._animation_name_target_game = target_game
            if convert_animation_names and not defer_name_conversion:
                for tag_animation in tag_animations:
                    tag_animation.source_name = tag_animation.name
                    converted_name = convert_animation_name_for_project(
                        tag_animation.name.tag_name, self.game, target_game)
                    tag_animation.name = utils.AnimationName(converted_name)
            graph = self.to_dict(tag_animations)
            self._convert_animation_names = convert_animation_names
            if convert_to_legacy:
                from ..tools.animation.reach_import import LegacyAnimationConverter
                self._legacy_converter = LegacyAnimationConverter(
                    self, native_nodes, tag_animations,
                    lambda animation: self._build_animation(
                        animation, defaults, overlay_defaults, graph, shared_static_codec,
                        native_resource_cache, native_animation_cache, tag_animations),
                )
            self._cached_graph_animation_rename_map = animation_rename_map(graph)
            self._cached_graph_animation_rename_graph_id = id(graph)
            grounding_offset_cache = {}

            for tag_animation in selected_animations:
                source_name = getattr(tag_animation, 'source_name', tag_animation.name)
                animation_name = tag_animation.name.data_name
                if convert_animation_names and defer_name_conversion:
                    animation_name = convert_animation_name_for_project(animation_name, self.game, target_game)
                if not preview and not (filter in tag_animation.name.tag_name or
                        filter.replace(" ", ":") in tag_animation.name.tag_name or
                        filter in source_name.tag_name or
                        filter.replace(" ", ":") in source_name.tag_name or
                        filter in animation_name.replace(' ', ':')):
                    continue
                
                overlay = tag_animation.animation_type == AnimationType.OVERLAY
                replacement = tag_animation.animation_type == AnimationType.REPLACEMENT
                imported_frame_count = self._imported_animation_frame_count(tag_animation)

                if tag_animation.frame_count < 1:
                    continue

                utils.print_step(animation_name)
                blender_animation = None
                if not preview:
                    blender_animation = self.scene_nwo.animations.add()
                    blender_animation.name = animation_name
                    if overlay and blend_screen_choices:
                        blender_animation.blend_screen = blend_screen_choices.get(source_name.tag_name, '')
                    blender_animation.frame_start = 1
                    blender_animation.frame_end = imported_frame_count
                    if overlay:
                        blender_animation.pose_overlay_source = 'pose' if tag_animation.is_pose_overlay else 'time'
                    animations.append(blender_animation.name)

                    if tag_animation.composite_index > -1:
                        set_animation_enum(blender_animation, 'animation_type', 'composite')
                        blender_animation.overlay = overlay
                        self._import_composite(blender_animation, tag_animation.composite_index, tag_animations)
                        continue

                    if tag_animation.contains_pca_data:
                        pca_animations[source_name.tag_name] = animation_name

                    self._set_imported_animation_type(tag_animation, blender_animation, node_names, target_game)

                try:
                    transforms = self._animation_transforms(
                        tag_animation, defaults, overlay_defaults, native_nodes, graph, shared_static_codec,
                        native_resource_cache, native_animation_cache, tag_animations, preview_frames=preview_frames,
                        restore_replacement_reference=(legacy_parent_corrections and bool(preview_corrections)
                                                       and preview_base is None))
                except (ValueError, struct.error) as error:
                    if preview:
                        raise
                    self.scene_nwo.animations.remove(len(self.scene_nwo.animations) - 1)
                    animations.pop()
                    pca_animations.pop(source_name.tag_name, None)
                    utils.print_warning(f'{self.path}: skipping animation {animation_name!r}: {error}')
                    continue
                if preview and not transforms:
                    raise ValueError(f'{animation_name} has no decoded frames to preview')
                frame_end = max(transforms, default=imported_frame_count)
                object_space_offsets = []
                if preview and overlay and preview_apply_object_space_offsets and not preview_include_reference:
                    resource = native_resource_cache.get(tag_animation.index)
                    if resource is not None:
                        for index in sorted(resource.offsets,
                                            key=lambda i: self._object_space_node_depth(i, defaults)):
                            samples = []
                            # These tracks supply position and rotation deltas.
                            # The stored scale slot is zero in stock Reach tracks.
                            for x, y, z, qx, qy, qz, qw, _ in resource.offsets[index]:
                                matrix = import_transform.armature_bone_matrix(
                                    Matrix.Translation(Vector((x, y, z)) * 100.0), root=True)
                                samples.append((matrix.translation, Quaternion((qw, qx, qy, qz)).normalized()))
                            object_space_offsets.append((native_nodes[index], samples))
                extra_base_nodes = []
                if preview_base is not None:
                    layer_data = native_animation_cache[tag_animation.index]
                    legacy_corrections = None
                    if preview_corrections and legacy_parent_corrections:
                        legacy_corrections = self._legacy_preview_correction_channels(
                            preview_corrections, native_nodes, layer_data)
                    self._preview_base_roots = []
                    loop_base = self._preview_base_loops(preview_base.name)
                    needs_cycle_endpoint = loop_base and (replacement or frame_end > preview_base.frame_count)
                    base_frames = _PreviewFrames.LOOPING_BASE if needs_cycle_endpoint else _PreviewFrames.LAYER_BASE
                    if preview_base_graph is None:
                        base_transforms = self._animation_transforms(
                            preview_base, defaults, overlay_defaults, native_nodes, graph, shared_static_codec,
                            native_resource_cache, {}, tag_animations, preview_frames=base_frames)
                    else:
                        reference = (self._preview_overlay_reference_pose(native_nodes, transforms[1])
                                     if overlay else transforms[1])
                        base_transforms, extra_base_nodes = self._inherited_preview_base(
                            preview_base_graph, preview_base, base_animations, model,
                            native_nodes, reference, base_frames,
                        )
                    correction_nodes = []
                    for index, _, _, _, translate, rotate, scale, _ in sorted(
                            preview_corrections if not legacy_parent_corrections else (),
                            key=lambda record: self._object_space_node_depth(record[0], defaults)):
                        if native_nodes[index].parent is not None and (translate or rotate or scale):
                            correction_nodes.append((native_nodes[index], translate, rotate, scale))
                    transforms, frame_end = self._compose_preview_layers(
                        transforms, layer_data, base_transforms, native_nodes,
                        overlay=overlay, loop_base=loop_base, correction_nodes=correction_nodes,
                        legacy_corrections=legacy_corrections, object_space_offsets=object_space_offsets)
                elif object_space_offsets:
                    reference = self._preview_overlay_reference_pose(native_nodes, transforms[1])
                    for frame, pose in transforms.items():
                        self._apply_preview_object_space_offsets(pose, reference, object_space_offsets, frame - 1)
                source_authoring = self._imported_authoring_metadata.get(tag_animation.index)
                if blender_animation is not None and source_authoring is not None:
                    blender_animation.source_authoring_data = json.dumps(source_authoring, separators=(',', ':'))
                converted_screen = (self._legacy_converter is not None
                                    and tag_animation.index in self._legacy_converter.frame_maps)
                if not preview and not converted_screen:
                    frame_end = max(imported_frame_count, frame_end)
                if blender_animation is not None:
                    blender_animation.frame_end = frame_end
                pose_overlay = overlay and tag_animation.is_pose_overlay and not converted_screen
                if converted_screen and blender_animation is not None:
                    blender_animation.pose_overlay = False
                    blender_animation.pose_overlay_source = 'time'
                    self.legacy_frame_maps[animation_name] = self._legacy_converter.frame_maps[tag_animation.index]

                scale_animations_to_skeleton = (
                    getattr(self, "scale_animations_to_skeleton", False)
                    or tag_animation.translate_and_scale_root_only
                )
                grounding_context = None
                if scale_animations_to_skeleton:
                    mode_key = self._grounding_mode_key(tag_animation, graph)
                    if mode_key is not None:
                        idle_transforms = None
                        source_idle_transforms = None
                        idle_animation = self._best_grounding_idle_animation(tag_animation, graph, tag_animations)
                        if idle_animation is not None:
                            if idle_animation.index == tag_animation.index:
                                idle_transforms = transforms
                            else:
                                idle_transforms = self._animation_transforms(idle_animation, defaults, overlay_defaults, native_nodes, graph, shared_static_codec, native_resource_cache, native_animation_cache, tag_animations)
                            source_idle_transforms = self._animation_transforms(idle_animation, overlay_defaults, overlay_defaults, native_nodes, graph, shared_static_codec, native_resource_cache, grounding_source_animation_cache, tag_animations)
                        grounding_context = {
                            "mode_key": mode_key,
                            "cache": grounding_offset_cache,
                            "idle_transforms": idle_transforms,
                            "source_idle_transforms": source_idle_transforms,
                            "node_usages": node_usages,
                        }

                action = bpy.data.actions.new(animation_name)
                try:
                    slot = action.slots.new("OBJECT", armature.name)
                    if blender_animation is not None:
                        armature.animation_data.last_slot_identifier = slot.identifier
                        armature.animation_data.action = action
                        track = blender_animation.action_tracks.add()
                        track.object = armature
                        track.action = action
                    action.use_frame_range = True
                    output_nodes = [*native_nodes, *extra_base_nodes]
                    if controller := self._reach_pedestal_node or self._biped_controller_node:
                        output_nodes.append(controller)
                    self._to_armature_action(
                        transforms,
                        armature,
                        action,
                        output_nodes,
                        overlay_defaults,
                        defaults if model is not None else None,
                        {},
                        set(),
                        pose_overlay,
                        scale_animations_to_skeleton,
                        node_usages,
                        grounding_context,
                        native_animation_cache.get(tag_animation.index),
                        preview_slot=slot if preview else None,
                    )
                except Exception:
                    if preview:
                        bpy.data.actions.remove(action)
                    raise
                actions.append(action)
                action.frame_end = frame_end
                if blender_animation is None:
                    action.frame_start = 1
                    continue
                preserved_curves = ({curve.as_pointer() for curve in utils.get_fcurves(action, armature) or ()}
                                    if converted_screen else set())
                self._apply_regular_animation_events(tag_animation, blender_animation, armature, actions,
                                                     scalar_events=not cinematic)
                if converted_screen:
                    from ..tools.animation.reach_import import resample_screen_event_curves
                    resample_screen_event_curves(blender_animation,
                        self._legacy_converter.frame_samples[tag_animation.index], preserved_curves)
                if not converted_screen:
                    self._infer_wrap_events(tag_animation, blender_animation, armature, native_nodes, transforms, node_usages)
                settings = metadata.settings.get(source_name.tag_name)
                if settings is None:
                    raise ValueError(
                        f'Missing native settings for animation '
                        f'{source_name.tag_name!r}')
                self._add_animation_settings(tag_animation, blender_animation, settings)
                if reach_bones:
                    armature.animation_data.action = action
                    armature.animation_data.action_slot = slot
                    source_names = {utils.remove_node_prefix(name).lower() for name in node_names}
                    for name in ('aim_yaw', 'aim_pitch'):
                        if name not in source_names:
                            bone = armature.pose.bones[reach_bones[name]]
                            bone.matrix_basis = Matrix.Identity(4)
                            bone.keyframe_insert(data_path='rotation_quaternion', frame=1)
                if reach_bones and legacy_blend_screens:
                    record = legacy_blend_screens.get(source_name.tag_name)
                    if record is not None:
                        from ..tools.animation.legacy_import import convert_blend_screen
                        self.reach_duplicate_frames[blender_animation.name] = convert_blend_screen(
                            armature, blender_animation, action, slot, record, reach_bones,
                            circular_aiming=legacy_circular_aiming)

        if self.corinth and import_pca:
            pca_groups = {}
            pca_path = None
            if pca_animations and self.path_exists(metadata.pca.path):
                # A short group can compile fewer shapes than requested.
                # Prefer the graph clip's group over offsets inferred from
                # the authored group sizes.
                pca_groups = metadata.pca.groups | {
                    name: metadata.settings[name].pca_group_name
                    for name in pca_animations if metadata.settings[name].pca_group_name
                }
                pca_path = metadata.pca.path
                    
            return actions, animations, pca_animations, pca_groups, pca_path
        
        return actions, animations
    
    @staticmethod
    def _match_animation_nodes_to_pose_bones(nodes, pose_bones):
        """Match exact names first so distinct legacy prefixes remain distinct."""
        pose_bones = list(pose_bones)
        exact_bones = {bone.name.casefold(): bone for bone in pose_bones}
        normalized_bones = {}
        for bone in pose_bones:
            key = utils.remove_node_prefix(bone.name).casefold()
            normalized_bones.setdefault(key, []).append(bone)

        claimed_bones = set()
        for node in nodes:
            pose_bone = exact_bones.get(node.name.casefold())
            if pose_bone is None or id(pose_bone) in claimed_bones:
                candidates = [bone for bone in normalized_bones.get(
                    utils.remove_node_prefix(node.name).casefold(), ())
                    if id(bone) not in claimed_bones]
                pose_bone = candidates[0] if len(candidates) == 1 else None
            node.pose_bone = pose_bone
            if pose_bone is not None:
                claimed_bones.add(id(pose_bone))

    def _to_armature_action(
        self,
        transforms,
        armature: bpy.types.Object,
        action: bpy.types.Action,
        nodes: list[Node],
        source_defaults: list[DefaultAnimationNode],
        target_defaults: list[DefaultAnimationNode] | None,
        base_transforms: dict,
        nodes_with_animations,
        pose_overlay=False,
        scale_animations_to_skeleton=False,
        node_usages: dict | None = None,
        grounding_context: dict | None = None,
        animation_data: AnimationData | None = None,
        *,
        preview_slot: bpy.types.ActionSlot | None = None,
    ):
        slot = preview_slot if preview_slot is not None else armature.animation_data.last_slot_identifier
        fcurves = utils.get_fcurves(action, slot)
        fcurves.clear()
        
        self._match_animation_nodes_to_pose_bones(nodes, armature.pose.bones)
        legacy_conversion = getattr(self, '_legacy_conversion', False)
        if legacy_conversion:
            from ..tools.animation.reach_import import retarget_frame_parents
            transforms = {frame: retarget_frame_parents(pose, nodes) for frame, pose in transforms.items()}
            if grounding_context is not None:
                grounding_context = dict(grounding_context)
                for key in ('idle_transforms', 'source_idle_transforms'):
                    if grounding_context.get(key):
                        grounding_context[key] = {frame: retarget_frame_parents(pose, nodes)
                                                 for frame, pose in grounding_context[key].items()}
        mapped_parents = {node: node.parent for node in nodes}
        if legacy_conversion:
            bone_nodes = {node.pose_bone.name: node for node in nodes if node.pose_bone is not None}
            mapped_parents = {node: bone_nodes.get(node.pose_bone.parent.name)
                              if node.pose_bone is not None and node.pose_bone.parent else None
                              for node in nodes}
        valid_nodes = []

        for node in nodes:
            if node.pose_bone is None:
                continue
            valid_nodes.append(node)
        if preview_slot is not None and not valid_nodes:
            raise ValueError('The armature has no bones matching the animation graph')
            
        bone_dict = {}
        bones_ordered = [node.pose_bone for node in valid_nodes]
        for bone in bones_ordered:
            if bone.parent:
                parent = bone_dict.get(bone.parent)
                if parent is None:
                    bone_dict[bone] = 0
                else:
                    bone_dict[bone] = parent + 1
            else:
                bone_dict[bone] = 0
                
        bones_ordered.sort(key=lambda x: bone_dict[x])
        
        bone_base_matrices = {}
        for bone in bones_ordered:
            if (preview_slot is not None or legacy_conversion or getattr(self, '_reach_conversion', False)
                    or getattr(self, '_reach_pedestal_node', None) is not None
                    or getattr(self, '_biped_controller_node', None) is not None):
                rest = bone.bone.matrix_local
                bone_base_matrices[bone] = (bone.parent.bone.matrix_local.inverted_safe() @ rest
                                            if bone.parent else rest.copy())
            elif bone.parent:
                bone_base_matrices[bone] = bone.parent.matrix.inverted_safe() @ bone.matrix
            else:
                bone_base_matrices[bone] = bone.matrix

        source_basis = import_transform.source_bone_basis(armature.pose.bones)
        if source_basis:
            # Express each decoded matrix in the corrected bone and parent axes.
            rebased_nodes = {node: source_basis[node.pose_bone] for node in valid_nodes
                             if node.pose_bone in source_basis}

            def rebase_frames(frames):
                result = {}
                for frame, pose in frames.items():
                    result[frame] = pose | {
                        node: parent_basis @ pose[node] @ bone_basis
                        for node, (parent_basis, bone_basis) in rebased_nodes.items() if node in pose
                    }
                return result

            transforms = rebase_frames(transforms)
            if base_transforms:
                base_transforms = rebase_frames(base_transforms)

        node_indices = {node: index for index, node in enumerate(nodes)}
        node_usages = node_usages or {}
        root_motion_node_indices = {0}
        reach_pedestal = getattr(self, '_reach_pedestal_node', None)
        if reach_pedestal in node_indices:
            root_motion_node_indices.add(node_indices[reach_pedestal])
        controller = getattr(self, '_biped_controller_node', None)
        if controller in node_indices:
            root_motion_node_indices.add(node_indices[controller])
        pedestal_index = node_usages.get("pedestal")
        if pedestal_index is not None:
            root_motion_node_indices.add(pedestal_index)
        if legacy_conversion:
            root_motion_node_indices.update(node_indices[node] for node in valid_nodes
                                            if mapped_parents[node] is None)

        root_translation_scale_node_indices = set(root_motion_node_indices)
        for node in nodes:
            node_index = node_indices.get(node)
            if node_index is not None and node.parent_index in root_motion_node_indices:
                root_translation_scale_node_indices.add(node_index)

        base_repeats = 0
        identity_scale = Vector((1.0, 1.0, 1.0))
        valid_node_set = set(valid_nodes)
        root_translation_scale_nodes = {
            node for node in valid_nodes if node_indices.get(node) in root_translation_scale_node_indices
        }

        def apply_root_only_translation_scale(node: Node, loc: Vector, sca: Vector) -> tuple[Vector, Vector]:
            if not scale_animations_to_skeleton or node in root_translation_scale_nodes:
                return loc, sca

            return Vector((0.0, 0.0, 0.0)), identity_scale.copy()

        def final_local_matrix(node: Node, frame_transforms: dict, scale_animation=True) -> Matrix | None:
            node_transform = frame_transforms.get(node)
            if node_transform is None:
                return None
            if not scale_animation:
                return node_transform

            bind_inv = bone_base_matrices[node.pose_bone].inverted_safe()
            loc, rot, sca = (bind_inv @ node_transform).decompose()
            loc, sca = apply_root_only_translation_scale(node, loc, sca)
            return bone_base_matrices[node.pose_bone] @ Matrix.LocRotScale(loc, rot, sca)

        def frame_world_matrices(frame_transforms: dict, scale_animation=True) -> dict:
            local_cache = {}
            world_cache = {}

            def node_world_matrix(node: Node):
                cached = world_cache.get(node)
                if cached is not None:
                    return cached

                local_matrix = local_cache.get(node)
                if local_matrix is None:
                    local_matrix = final_local_matrix(node, frame_transforms, scale_animation)
                    local_cache[node] = local_matrix
                if local_matrix is None:
                    return None

                parent = mapped_parents[node]
                parent_matrix = node_world_matrix(parent) if parent in valid_node_set else None
                world_matrix = parent_matrix @ local_matrix if parent_matrix is not None else local_matrix
                world_cache[node] = world_matrix
                return world_matrix

            for world_node in valid_nodes:
                node_world_matrix(world_node)

            return world_cache

        def foot_ground_height(frame_transforms: dict, foot_nodes: list[Node], scale_animation=True) -> float | None:
            world_matrices = frame_world_matrices(frame_transforms, scale_animation)
            foot_heights = [world_matrices[foot].translation.z for foot in foot_nodes if foot in world_matrices]
            return min(foot_heights) if foot_heights else None

        grounding_node = None
        grounding_offset = 0.0
        if grounding_context is not None:
            grounding_node_index = self._pelvis_offset_node_index(source_defaults, grounding_context.get("node_usages"))
            if grounding_node_index is not None and 0 <= grounding_node_index < len(nodes):
                candidate_node = nodes[grounding_node_index]
                if candidate_node in valid_node_set:
                    grounding_node = candidate_node

            mode_key = grounding_context.get("mode_key")
            offset_cache = grounding_context.get("cache")
            if grounding_node is not None and mode_key and offset_cache is not None:
                if mode_key not in offset_cache:
                    offset = 0.0
                    idle_transforms = grounding_context.get("idle_transforms")
                    foot_nodes = []
                    for usage in ("left foot", "right foot"):
                        foot_index = node_usages.get(usage)
                        if foot_index is not None and 0 <= foot_index < len(nodes) and nodes[foot_index] in valid_node_set:
                            foot_nodes.append(nodes[foot_index])

                    source_idle_transforms = grounding_context.get("source_idle_transforms")
                    if idle_transforms and foot_nodes:
                        first_frame_index = min(idle_transforms)
                        target_height = foot_ground_height(idle_transforms[first_frame_index], foot_nodes, scale_animation=True)
                        source_height = None
                        if source_idle_transforms and first_frame_index in source_idle_transforms:
                            source_height = foot_ground_height(source_idle_transforms[first_frame_index], foot_nodes, scale_animation=False)
                        if target_height is not None:
                            offset = (source_height if source_height is not None else 0.0) - target_height

                    offset_cache[mode_key] = offset if math.isfinite(offset) else 0.0

                grounding_offset = offset_cache.get(mode_key, 0.0)
                if not math.isfinite(grounding_offset):
                    grounding_offset = 0.0
        
        # Decide which bones need curves from the final local channels, after
        # composition, retargeting, root scaling and grounding. Parent motion
        # alone does not change these channels.
        bone_samples = {node: [] for node in valid_nodes}
        for frame_idx, nodes_transforms in transforms.items():
            for node in valid_nodes:
                bind_inv = bone_base_matrices[node.pose_bone].inverted_safe()
                transform_matrix = bind_inv @ nodes_transforms[node]
                base_matrix = Matrix.Identity(4)
                if base_transforms:
                    base_frame_idx = frame_idx - (len(base_transforms) * base_repeats)
                    if base_frame_idx > len(base_transforms):
                        base_repeats += 1
                        base_frame_idx = frame_idx - (len(base_transforms) * base_repeats)
                    base_nodes_transforms = base_transforms[base_frame_idx]
                    if base_nodes_transforms is not None:
                        if node not in nodes_with_animations:
                            base_matrix = base_nodes_transforms[node]

                            delta_base = bind_inv @ base_matrix

                            transform_matrix = delta_base @ transform_matrix

                loc, rot, sca = transform_matrix.decompose()
                loc, sca = apply_root_only_translation_scale(node, loc, sca)
                if node is grounding_node and abs(grounding_offset) > tolerance:
                    local_matrix = bone_base_matrices[node.pose_bone] @ Matrix.LocRotScale(loc, rot, sca)
                    parent_world_matrix = Matrix.Identity(4)
                    if mapped_parents[node] in valid_node_set:
                        parent_world_matrix = frame_world_matrices(nodes_transforms).get(mapped_parents[node], parent_world_matrix)
                    local_offset_matrix = parent_world_matrix.inverted_safe() @ Matrix.Translation(Vector((0.0, 0.0, grounding_offset))) @ parent_world_matrix
                    loc, rot, sca = (bind_inv @ (local_offset_matrix @ local_matrix)).decompose()

                samples = bone_samples[node]
                if preview_slot is not None and samples:
                    rot.make_compatible(Quaternion(samples[-1][1][3:7]))
                samples.append((frame_idx, (*loc, *rot, *sca)))

        for node in valid_nodes:
            samples = bone_samples.pop(node)
            node_index = node_indices[node]
            animated_channels = None
            if animation_data is not None and node_index < animation_data.node_count:
                animated_channels = (animation_data.translation_flags[node_index],
                                     animation_data.rotation_flags[node_index],
                                     animation_data.scale_flags[node_index])
            self._write_animation_bone_curves(fcurves, node, samples, animated_channels,
                                              key_rest=preview_slot is not None)

    @classmethod
    def _write_animation_bone_curves(cls, fcurves, node, samples, animated_channels=None, *, key_rest=False):
        if not samples:
            return

        def is_rest(values):
            # Matrix decomposition can leave roundoff at the identity pose.
            # Both quaternion signs represent the same rest orientation.
            return (all(abs(value) <= tolerance for value in values[:3])
                    and abs(abs(values[3]) - 1.0) <= tolerance
                    and all(abs(value) <= tolerance for value in values[4:7])
                    and all(abs(value - 1.0) <= tolerance for value in values[7:]))

        first = samples[0][1]
        # Static masks describe the codec, not necessarily the composed pose.
        # Check that final channels are actually constant before trusting them;
        # leading reference frames and parent corrections can introduce motion.
        static = (animated_channels is not None and not any(animated_channels)
                  and all(values == first for _, values in samples[1:]))
        # Do not erase small authored motion just because every sample falls
        # inside the identity roundoff tolerance. Only a fixed local pose (or
        # the equivalent quaternion sign) can be omitted.
        opposite_rotation = tuple(-value for value in first[3:7])
        if is_rest(first) and (static or all(
                values[:3] == first[:3] and values[7:] == first[7:]
                and values[3:7] in (first[3:7], opposite_rotation)
                for _, values in samples[1:])):
            if not key_rest:
                node.pose_bone.matrix_basis = Matrix.Identity(4)
                return
            static = True
        if static:
            samples = samples[:1]

        bone_path = node.pose_bone.path_from_id()
        for channel, start, axes in (('location', 0, 'xyz'),
                                     ('rotation_quaternion', 3, 'wxyz'),
                                     ('scale', 7, 'xyz')):
            attribute = {'location': 'loc', 'rotation_quaternion': 'rot', 'scale': 'sca'}[channel]
            for index, axis in enumerate(axes):
                curve = fcurves.new(data_path=f'{bone_path}.{channel}', index=index)
                setattr(node, f'fc_{attribute}_{axis}', curve)
                for frame, values in samples:
                    curve.keyframe_points.insert(frame, values[start + index], options={'FAST'})
                curve.update()
                cls._reduce_animation_curve(curve)

    @staticmethod
    def _reduce_animation_curve(curve):
        """Remove only keys whose entire interpolated curve is redundant.

        Work on scalar curves so all four quaternion components keep exactly
        the same paths. No endpoint-only rotation tests or error budget apply.
        Bezier segments with curvature are retained.
        """
        points = curve.keyframe_points
        if len(points) < 2 or curve.modifiers:
            return
        keys = [dict(index=index, co=tuple(point.co), left=tuple(point.handle_left),
                     right=tuple(point.handle_right), interpolation=point.interpolation)
                for index, point in enumerate(points)]

        def straight(start, end):
            interpolation = start['interpolation']
            if interpolation == 'LINEAR':
                return True
            ax, ay = start['co']
            bx, by = end['co']
            if interpolation == 'CONSTANT':
                return ay == by
            if interpolation != 'BEZIER':
                return False
            right, left = start['right'], end['left']
            # Out-of-range handles can trigger Blender's handle correction.
            if not ax <= right[0] <= left[0] <= bx:
                return False
            return all((y - ay) * (bx - ax) == (by - ay) * (x - ax)
                       for x, y in (right, left))

        for start, end in zip(keys, keys[1:]):
            start['straight'] = straight(start, end)
        keys[-1]['straight'] = False

        # A constant channel still needs one key on an animated bone so it
        # cannot inherit a value from another action. Check handles as well as
        # poses: equal key values alone can conceal Bezier overshoot.
        if (curve.extrapolation == 'CONSTANT'
                and all(key['co'][1] == keys[0]['co'][1] for key in keys)
                and all(key['straight'] for key in keys[:-1])):
            for index in range(len(points) - 1, 0, -1):
                points.remove(points[index], fast=True)
            curve.update()
            return

        kept = []
        removed = set()
        for key in keys:
            kept.append(key)
            while len(kept) >= 3:
                a, b, c = kept[-3:]
                ax, ay = a['co']
                bx, by = b['co']
                cx, cy = c['co']
                if (not a['straight'] or not b['straight']
                        or (by - ay) * (cx - bx) != (cy - by) * (bx - ax)):
                    break
                removed.add(b['index'])
                kept.pop(-2)
                a['interpolation'] = 'LINEAR'

        if not removed:
            return
        # Deleting a key otherwise recomputes automatic handles on adjoining
        # curved segments. Freeze the original handles to preserve those too.
        for key in kept:
            point = points[key['index']]
            point.handle_left_type = 'FREE'
            point.handle_right_type = 'FREE'
            point.handle_left = key['left']
            point.handle_right = key['right']
            point.interpolation = key['interpolation']
        for index in sorted(removed, reverse=True):
            points.remove(points[index], fast=True)
        curve.update()

    def _get_base_pose(self, animation_nodes, nodes, node_base_matrices: dict):
        for idx, (an, node) in enumerate(zip(animation_nodes, nodes)):
            translation = Vector((an.Translation.X, an.Translation.Y, an.Translation.Z)) * 100
            rotation = Quaternion((an.Rotation.W, an.Rotation.V.X, an.Rotation.V.Y, an.Rotation.V.Z))
            scale = an.Scale
            matrix = Matrix.LocRotScale(translation, rotation, Vector.Fill(3, scale))
            node_base_matrices[node] = matrix

    def _add_transforms(self, animation_nodes, nodes, frame, overlay: bool, node_base_matrices: dict, transforms: dict):
        frame_data = {}
        nodes_with_animations = set()
        for idx, (an, node) in enumerate(zip(animation_nodes, nodes)):
            translation = Vector((an.Translation.X, an.Translation.Y, an.Translation.Z)) * 100
            rotation = Quaternion((an.Rotation.W, an.Rotation.V.X, an.Rotation.V.Y, an.Rotation.V.Z))
            scale = an.Scale
            
            if any((an.Translation.X, an.Translation.Y, an.Translation.Z, an.Rotation.W, an.Rotation.V.X, an.Rotation.V.Y, an.Rotation.V.Z)) or scale != 1.0:
                nodes_with_animations.add(node)
                
            base_matrix = cast(Matrix, node_base_matrices[node])
            overlay_keyed = False
            translation_keyed = False
            rotation_keyed = False
            base_translation, base_rotation, base_scale = base_matrix.decompose()
            if translation.magnitude < tolerance:
                translation = base_translation
            else:
                overlay_keyed = True
                translation_keyed = True
                
            rot_is_zero = all(abs(c) < tolerance for c in (an.Rotation.V.X, an.Rotation.V.Y, an.Rotation.V.Z))
                
            if rot_is_zero:
                rotation = base_rotation
            else:
                overlay_keyed = True
                rotation_keyed = True

            if overlay:
                if overlay_keyed:
                    overlay_translation = (translation + base_translation) if translation_keyed else base_translation
                    overlay_rotation = base_rotation.rotate(rotation) if rotation_keyed else base_rotation
                    matrix = Matrix.LocRotScale(overlay_translation, overlay_rotation, Vector.Fill(3, scale))
                else:
                    matrix = base_matrix
            else:
                matrix = Matrix.LocRotScale(translation, rotation, Vector.Fill(3, scale))
                
            frame_data[node] = matrix
        
        transforms[frame] = frame_data
        
        return nodes_with_animations
                    
    def _add_base_transforms(self, animation_nodes, nodes, frame, node_base_matrices: dict, base_transforms: dict):
        frame_data = {}
        for idx, (an, node) in enumerate(zip(animation_nodes, nodes)):
            translation = Vector((an.Translation.X, an.Translation.Y, an.Translation.Z)) * 100
            rotation = Quaternion((an.Rotation.W, an.Rotation.V.X, an.Rotation.V.Y, an.Rotation.V.Z))
            scale = an.Scale
            base_matrix = cast(Matrix, node_base_matrices[node])
            base_translation, base_rotation, base_scale = base_matrix.decompose()
            if translation.magnitude < tolerance:
                translation = base_translation
            if rotation.magnitude < tolerance:
                rotation = base_rotation

            matrix = Matrix.LocRotScale(translation, rotation, Vector.Fill(3, scale))
                
            frame_data[node] = matrix
        
        base_transforms[frame] = frame_data
        
    def _import_composite(self, blender_animation, composite_index: int, tag_animations):
        composites_block = self._native_root.SelectField("Struct:definitions[0]/Block:composites")
        if composites_block.Elements.Count == 0 or composite_index >= composites_block.Elements.Count:
            return
        
        composite = composites_block.Elements[composite_index]
        axes_block = composite.SelectField("Block:axes")
        if axes_block is None or axes_block.Elements.Count == 0:
            return
        
        anims_block = composite.SelectField("Block:anims")
        adjust_names = ("none", "on_start", "on_loop", "continuous")
        
        def _leaf_value_from_tag(axis, raw_value: float) -> float:
            axis_min, axis_max = axis.animation_source_bounds
            return axis_min + (raw_value * (axis_max - axis_min))
        
        blender_animation.timing_source = tag_animations[composite.SelectField("timingAnimIndex").Data].name.data_name
        
        imported_axes = []
        imported_axis_indices = {}
        for axis_index, axis in enumerate(axes_block.Elements):
            axis_name = self._composite_blend_axis_name(axis.SelectField("name").GetStringData(), blender_animation.name)
            if not axis_name:
                continue
            
            blender_axis = blender_animation.blend_axis.add()
            blender_axis.name = axis_name
            blender_axis.relationship = "PARENT" if axis_index == 0 else "CHILD"
            
            animation_bounds = axis.SelectField("animation bounds").Data
            blender_axis.animation_source_bounds_manual = True
            blender_axis.animation_source_bounds = (animation_bounds.lower, animation_bounds.upper)
            
            input_bounds = axis.SelectField("input bounds").Data
            blender_axis.runtime_source_bounds_manual = True
            blender_axis.runtime_source_bounds = (input_bounds.lower, input_bounds.upper)
            
            blender_axis.animation_source_limit = axis.SelectField("blend limit").Data
            
            flags = axis.SelectField("flags")
            blender_axis.runtime_source_clamped = flags.TestBit("clamped")
            
            adjustment_index = axis.SelectField("update").Data
            if 0 <= adjustment_index < len(adjust_names):
                blender_axis.adjusted = adjust_names[adjustment_index]
            
            dead_zones = axis.SelectField("Block:dead zones")
            for dead_zone_index, dead_zone in enumerate(dead_zones.Elements):
                blender_dead_zone = blender_axis.dead_zones.add()
                blender_dead_zone.name = f"dead_zone{dead_zone_index}"
                bounds = dead_zone.SelectField("bounds").Data
                blender_dead_zone.bounds = (bounds.lower * 360, bounds.upper * 360)
                blender_dead_zone.rate = dead_zone.SelectField("rate").Data * 360
            
            imported_axis_indices[axis_index] = len(imported_axes)
            imported_axes.append(blender_axis)
        
        if not imported_axes:
            return
        
        blender_animation.blend_axis_active_index = 0
        leaf_parent = imported_axes[-1]
        
        if anims_block is None:
            return
        
        for anim_element in anims_block.Elements:
            animation_name = tag_animations[anim_element.SelectField("animIndex").Data].name.data_name
            if not animation_name:
                continue
            
            blender_leaf = leaf_parent.leaves.add()
            blender_leaf.animation = animation_name
            values_block = anim_element.SelectField("Block:values")
            
            for value_index, value_element in enumerate(values_block.Elements):
                if value_index > 9:
                    break
                imported_axis_index = imported_axis_indices.get(value_index)
                if imported_axis_index is None or imported_axis_index > 9:
                    continue
                imported_axis = imported_axes[imported_axis_index]
                raw_value = value_element.SelectField("value").Data
                raw_value = _leaf_value_from_tag(imported_axis, raw_value)
                setattr(blender_leaf, f"manual_blend_axis_{imported_axis_index}", True)
                setattr(blender_leaf, f"blend_axis_{imported_axis_index}", raw_value)
        
        if leaf_parent.leaves:
            leaf_parent.leaves_active_index = 0
        
            
    def get_play_text(self, animation, loop: bool, unit: bool, game_object: str = "(player_get 0)") -> str:
        hs_func = "custom_animation_loop" if loop else "custom_animation"
        return f"{hs_func} {game_object} {self.tag_path.RelativePath} {animation.name.replace(' ', ':')} FALSE"
    
    def resource_info(self):
        resource_group = self._native_root.SelectField("tag resource groups")
        for element in resource_group.Elements:
            resource = element.SelectField("tag_resource")
            group = element.SelectField("group_members")
            print(group)
            
    def _ensure_ik_chain_target_bones(
        self,
        armature: bpy.types.Object,
        target_helpers: list[tuple[str, str]],
    ) -> None:
        if armature is None or armature.type != "ARMATURE" or not target_helpers:
            return

        unique_helpers = []
        seen_helpers = set()
        for helper in target_helpers:
            if helper in seen_helpers:
                continue
            seen_helpers.add(helper)
            unique_helpers.append(helper)

        missing_helpers = []
        for ik_chain_name, target_kind in unique_helpers:
            bone_name = self._ik_chain_target_bone_name(ik_chain_name, target_kind)
            existing = armature.data.bones.get(bone_name)
            if existing is None:
                missing_helpers.append((ik_chain_name, target_kind, bone_name))
            else:
                existing.use_deform = False

        if not missing_helpers:
            return

        previous_active = utils.get_active_object()
        previous_mode = self.context.mode

        try:
            utils.set_object_mode(self.context)
            utils.set_active_object(armature)

            if not bpy.ops.object.mode_set.poll():
                return

            bpy.ops.object.mode_set(mode='EDIT', toggle=False)
            edit_bones = armature.data.edit_bones
            root_bone = edit_bones[0]

            for _, _, bone_name in missing_helpers:
                if edit_bones.get(bone_name) is not None:
                    continue

                helper_bone = edit_bones.new(bone_name)
                helper_bone.head = root_bone.head
                helper_bone.tail = root_bone.tail
                helper_bone.roll = root_bone.roll
                helper_bone.use_deform = False
                helper_bone.parent = edit_bones[0]

            bpy.ops.object.mode_set(mode='OBJECT', toggle=False)
            for _, _, bone_name in missing_helpers:
                created_bone = armature.data.bones.get(bone_name)
                if created_bone is not None:
                    created_bone.use_deform = False
        finally:
            if self.context.mode != "OBJECT":
                utils.set_object_mode(self.context)

            if previous_active is not None and previous_active.name in bpy.data.objects:
                utils.set_active_object(previous_active)

            if previous_active is not None and previous_mode != "OBJECT":
                utils.restore_mode(previous_mode)
            
    def _animation_from_index(self, index, state_type="") -> Animation:
        element = self.block_animations.Elements[index]
        shared_animation_element = self._get_shared_animation_element(element)
        if shared_animation_element is not None:
            animation = Animation()
            animation.from_element(element, shared_animation_element, self.corinth, self.game)
            if state_type:
                animation.state_types.add(state_type)
            return animation
        
    def to_dict(self, tag_animations: list) -> dict:
        """Build the mode/state lookup used by the native resource decoder."""
        if self.game == 'halo1':
            return {}
        animations_by_index = {animation.index: animation for animation in tag_animations}
        graph: dict[str, dict] = {}

        def converted_label(value) -> str:
            label = str(value)
            if not getattr(self, '_convert_animation_names', False):
                return label
            return convert_animation_name_for_project(
                label, self.game, self._animation_name_target_game)

        def add_entry(target: dict, label: str, element, state_type: str) -> None:
            index = self._animation_path_index(element)
            animation = animations_by_index.get(index)
            if animation is None:
                return
            animation.state_types.add(state_type)
            target[converted_label(label)] = animation

        content = self.required_field(self.tag.root(), 'content').as_struct()
        if content is None:
            raise TypeError(f'{self.path}: content is not a structure')
        for mode in self.block(content, 'modes'):
            mode_graph = graph.setdefault(converted_label(self.value(mode, 'label')), {})
            for weapon_class in self.block(mode, 'weapon class'):
                class_graph = mode_graph.setdefault(
                    converted_label(self.value(weapon_class, 'label')), {})
                for weapon_type in self.block(weapon_class, 'weapon type'):
                    type_graph = class_graph.setdefault(
                        converted_label(self.value(weapon_type, 'label')), {})
                    sets_field = weapon_type.field('sets')
                    sets = None if sets_field is None else sets_field.as_block()
                    set_records = ((weapon_type, type_graph),) if sets is None else tuple(
                        (animation_set, type_graph.setdefault(
                            converted_label(self.value(animation_set, 'label')), {}))
                        for animation_set in sets)
                    for animation_set, set_graph in set_records:
                        actions: dict[str, Animation] = set_graph.setdefault('actions', {})
                        overlays: dict[str, Animation] = set_graph.setdefault(
                            'overlay_animations', {})
                        overlay_name = ('overlays' if self.game in {'halo2', 'halo3', 'halo3odst'}
                                        else 'overlay animations')
                        for block_name, target, state_type in (
                                ('actions', actions, 'action'),
                                (overlay_name, overlays, 'overlay')):
                            for entry in self.block(animation_set, block_name):
                                add_entry(target, str(self.value(entry, 'label')),
                                          entry, state_type)

                        damage_graph: dict[str, dict] = set_graph.setdefault(
                            'death_and_damage', {})
                        for damage in self.block(animation_set, 'death and damage'):
                            direction_graph = damage_graph.setdefault(
                                converted_label(self.value(damage, 'label')), {})
                            for direction_index, direction in enumerate(
                                    self.block(damage, 'directions')):
                                if direction_index >= len(directions):
                                    continue
                                region_graph = direction_graph.setdefault(
                                    directions[direction_index], {})
                                for region_index, region in enumerate(
                                        self.block(direction, 'regions')):
                                    if region_index < len(regions):
                                        add_entry(region_graph, regions[region_index], region,
                                                  'death and damage')

                        transition_graph: dict[str, dict] = set_graph.setdefault(
                            'transitions', {})
                        for transition in self.block(animation_set, 'transitions'):
                            source_field = ('full name' if self.game in {'halo2', 'halo3', 'halo3odst'}
                                            else 'state name')
                            destinations = transition_graph.setdefault(
                                converted_label(self.value(transition, source_field)), {})
                            for destination in self.block(transition, 'destinations'):
                                if self.game in {'halo2', 'halo3', 'halo3odst'}:
                                    mode_name = converted_label(self.value(destination, 'full name'))
                                    state_name = converted_label(self.value(destination, 'mode'))
                                else:
                                    mode_name = converted_label(self.value(destination, 'mode name'))
                                    state_name = converted_label(self.value(destination, 'state name'))
                                add_entry(destinations, f'2:{mode_name}:{state_name}',
                                          destination, 'transition')
        return graph
    
    def find_animation(self, graph: dict, tokens: list | str, categories: list[str] | None = None):
        '''Finds animations given tokens'''
        if isinstance(tokens, str):
            if ":2:" in tokens:
                p1, p2 = tokens.split(":2:")
                tokens = p1.replace(" ", ":").split(":") + [p2]
            else:
                tokens = tokens.replace(" ", ":").split(":")

        *path_tokens, state_token = tokens

        def walk_tree(level, remaining_tokens, depth=0):
            if not remaining_tokens:
                if any(isinstance(v, dict) for v in level.values()) and not all(
                    k in ("actions", "overlay_animations", "death_and_damage", "transitions") for k in level.keys()
                ):
                    results = []
                    for sublevel in level.values():
                        if isinstance(sublevel, dict):
                            results += walk_tree(sublevel, [], depth + 1)
                    return results

                results = []
                search_categories = categories or ("actions", "overlay_animations", "death_and_damage", "transitions")

                for category in search_categories:
                    cat_data = level.get(category)
                    if not cat_data:
                        continue

                    if category in ("actions", "overlay_animations"):
                        anim = cat_data.get(state_token)
                        if anim:
                            results.append(anim)

                    elif category == "death_and_damage":
                        damage_group = cat_data.get(state_token)
                        if damage_group:
                            for direction in damage_group.values():
                                for animation in direction.values():
                                    results.append(animation)

                    elif category == "transitions":
                        trans_group = cat_data.get(state_token)
                        if trans_group:
                            results.extend(trans_group.values())

                return results

            token = remaining_tokens[0]
            next_tokens = remaining_tokens[1:]

            exact_matches = []
            fallback_matches = []

            if token == "any":
                fallback_matches = [v for v in level.values() if isinstance(v, dict)]
            else:
                if token in level:
                    exact_matches.append(level[token])
                if "any" in level:
                    fallback_matches.append(level["any"])

            results = []
            for branch in exact_matches:
                results += walk_tree(branch, next_tokens, depth + 1)

            if not results:
                for branch in fallback_matches:
                    results += walk_tree(branch, next_tokens, depth + 1)

            return results


        return walk_tree(graph, path_tokens)

    def test_find_animation(self, tokens: list | str, categories=[], graph_dict={}):
        if not graph_dict:
            tag_animations = self.get_animations()
            graph_dict = self.to_dict(tag_animations)
        print("")
        for animation in self.find_animation(graph_dict, tokens):
            print(animation.name, sorted(list(animation.state_types)))
        print("+++++++++++++++++++++++++++++++")
