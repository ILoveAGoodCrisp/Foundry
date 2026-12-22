from ..exceptions import ExportCancelled
from ..constraint_frames import constraint_child, constraint_parent
from ..animation_events import CUSTOM_OBJECT_FUNCTION, object_function_identifier
from ..lightmap_regions import capture_lightmap_region
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from enum import Enum
from math import degrees
import os
from pathlib import Path, PureWindowsPath
import random
from subprocess import CalledProcessError
from types import SimpleNamespace
import xml.etree.ElementTree as ET
import bmesh
import bpy
from bpy_extras.anim_utils import action_get_channelbag_for_slot
from mathutils import Euler, Matrix, Vector
import numpy as np
import time

from ..tags.globals import GlobalsTag
from ..tags.backend import read_only_tags
from ..game.camera_fov import read_cinematic_film_aperture

from ..tags.frame_event_list import dump_frame_animation_events
from ..tags.animation_graph import AnimationGraphTag, VehicleSuspensionUpdate
from ..tags.animation_compression import export_animation_compression

from ..tags.shader import MaterialMetadataTag, ShaderMetadataTag

from ..tags.decorator_set import DecoratorSetTag

from ..game.patches import ToolPatcher

from ..tags.prefab import ScenarioStructureBspMetadataTag
from ..tags.prefab_sync import PREFAB_GAMES

from ..tags.object_blender import ObjectTag

from ..tags.cinematic_root import CinematicTag
from ..tags.scenario import ScenarioDocument, ScenarioMetadataTag

from .cinematic import QUA, Actor, CinematicScene, set_actor_animation_compression

from ..props.scene import NWO_Animation_ListItems

from ..tools.scenario.lightmap import run_lightmapper

from ..tools.light_exporter import export_lights
from ..tools.decorator_exporter import export_decorators, gather_decorators
from .mesh_instances import EvaluatedMeshInstances, is_decorator_geometry
from .pca_mesh import bind_cinematic_pca_meshes, without_pca_skinning
from .lighting_policy import instance_lighting_policy
from ..tools.decal_exporter import export_decals
from ..tools.scenario.markers import export_scenario_markers, export_camera_points
from ..tools.scenario.objects import export_scenario_objects
from ..game_instance import game_instance_guid, unique_game_instance_name
from ..tools.airprobe_exporter import export_airprobes

# from ..tools.scenario.zone_sets import write_zone_sets_to_scenario

from ..tags.particle import ParticleEmitterCustomPointsTag

from ..tags.render_model import RenderModelMetadataTag
from ..tags.model_blender import ModelTag
from .import_sidecar import SidecarImport
from .build_sidecar import Sidecar, get_cinematic_scenes
from .skeleton_validation import ReusedSkeletonChecker
from .export_info import AdditionalCompression, BoundarySurfaceType, ExportInfo, FaceDrawDistance, FaceMode, FaceSides, FaceType, LightmapType, MeshObbVolumeType, PoopCollisionType, PoopInstanceImposterPolicy, PoopInstancePathfindingPolicy, MeshTessellationDensity, MeshType, ObjectType
from ..props.mesh import NWO_MeshPropertiesGroup
from ..props.object import NWO_ObjectPropertiesGroup
from ..auto_bsp import AutoBSPAssigner
from .virtual_geometry import AnimatedBone, VectorEvent, VirtualAnimation, VirtualNode, VirtualScene, is_rendered
from ..granny import Granny
from ..granny_export import (ExportBackend, ExportDataError, backend_for_export, backend_for_scene,
    build_export_file, write_minimal_file, write_rust_file)
from .. import foundry_output, utils
from ..game_capabilities import instance_proxy_types
from ..coordinate_system import CoordinateSystem
from ..constants import GENERAL_OBJECTS, IK_INFLUENCE_ROUNDING_TOLERANCE, VALID_MESHES, VALID_OBJECTS, WATER_SURFACE_FACE_PROPS, WU_SCALAR, export_face_mode, face_prop_game_supported
from ..tools.asset_types import AssetType, supports_material_export

MAXIMUM_CINEMATIC_SHOTS = 64
MAXIMUM_CINEMATIC_SCENES = 32

class ObjectCopy(Enum):
    NONE = 0
    SEAM = 1
    INSTANCE = 2
    WATER_PHYSICS = 3
    PHYSICS = 4

class ExportTagType(Enum):
    RENDER = 0
    COLLISION = 1
    PHYSICS = 2
    MARKERS = 3
    SKELETON = 4
    ANIMATION = 5
    SKY = 6
    DECORATOR = 7
    STRUCTURE = 8
    STRUCTURE_DESIGN = 9
        
class ExportScene:
    '''Scene to hold all the export objects'''
    def __init__(self, context: bpy.types.Context, sidecar_path_full, sidecar_path, asset_type, asset_name, asset_path, corinth, export_settings, scene_settings, start_scene, *, export_backend=None):
        self.context = context
        self.legacy_export = utils.uses_legacy_export(scene_settings.scene_project)
        try:
            self.export_backend = backend_for_export(self.legacy_export, export_settings, export_backend)
        except (ExportDataError, ValueError) as error:
            raise ExportCancelled(str(error)) from error
        project = utils.get_project(scene_settings.scene_project)
        self.project_game = project.game if project else ('corinth' if corinth else 'reach')
        self.asset_type = AssetType[asset_type.upper()]
        self.is_prefab_donor = self.project_game in PREFAB_GAMES and self.asset_type == AssetType.PREFAB
        self.supports_bsp = self.asset_type.supports_bsp
        self.asset_name = asset_name
        self.asset_path = asset_path
        self.asset_path_relative = utils.relative_path(asset_path)
        self.sidecar_path = sidecar_path
        self.corinth = corinth
        self.tags_dir = Path(utils.get_tags_path())
        self.data_dir = Path(utils.get_data_path())

        self.default_region = self.asset_name if self.is_prefab_donor else self._set_names(scene_settings.regions_table)[0]
        self.default_permutation = self._set_names(scene_settings.permutations_table)[0]
        
        self.models_export_dir = Path(asset_path, "export", "models")
        self.animations_export_dir = Path(asset_path, "export", "animations")
        self.cinematics_export_dir = Path(self.asset_path, "export", "cinematics")
        
        self.reg_name = 'BSP' if self.asset_type.supports_bsp else 'region'
        self.perm_name = 'layer' if self.asset_type.supports_bsp else 'permutation'

        self.game_version = 'corinth' if corinth else 'reach'
        self.export_settings = export_settings
        self.scene_settings = scene_settings
        # Existing tags and explicit templates own their decorator settings,
        # including empty type lists and cleared texture references.
        self.initialize_decorator_defaults = (
            self.project_game in {'reach', 'halo4', 'halo2a'} and self.asset_type == AssetType.DECORATOR_SET
            and not scene_settings.template_decorator_set.strip()
            and not Path(self.tags_dir, self.asset_path_relative,
                         self.asset_name + '.decorator_set').exists())
        
        self.limit_perms_to_selection = not export_settings.export_all_permutations and self.asset_type in {AssetType.MODEL, AssetType.SKY, AssetType.SCENARIO, AssetType.PREFAB, AssetType.MULTI_MODEL, AssetType.MULTI_PREFAB}
        self.limit_bsps_to_selection = not export_settings.lightmap_all_bsps and self.asset_type == AssetType.SCENARIO
        
        self.project_root = Path(project.project_path)
        
        os.chdir(self.project_root)
        self.granny = Granny(Path(self.project_root, "granny2_x64.dll"), self.corinth) if self.export_backend.uses_native else None
        
        self.forward = scene_settings.forward_direction
        convention = CoordinateSystem.from_scene(scene_settings)
        self.from_halo_scale = convention.from_halo_scale
        self.to_halo_scale = convention.to_halo_scale
        self.to_maya_scale = self.to_halo_scale / 10 if self.corinth else self.to_halo_scale
        self.halo_transform_scale = convention.to_world_scale
        self.mirror = export_settings.granny_mirror
        self.has_animations = False
        self.setup_scenario = False
        
        self.is_model = self.asset_type in {AssetType.MODEL, AssetType.SKY, AssetType.ANIMATION, AssetType.MULTI_MODEL}
        self.export_tag_types = self._get_export_tag_types()
        self.created_material_shader_paths = set()
        
        self.pre_title_printed = False
        self.post_title_printed = False
        gr2_debug = utils.has_gr2_viewer()
        self.granny_textures = gr2_debug and export_settings.granny_textures
        self.granny_open = gr2_debug and export_settings.granny_open
        self.granny_animations_mesh = gr2_debug and export_settings.granny_animations_mesh
        
        self.node_usage_set = False
        
        self.atten_scalar = 1 if corinth else 100
        self.unit_factor = convention.meters_per_unit
        
        self.rotation_correction = convention.to_halo_rotation
        
        self.validate_mesh_types = self.asset_type in {
            AssetType.MODEL, AssetType.SCENARIO, AssetType.PREFAB,
            AssetType.MULTI_MODEL, AssetType.MULTI_PREFAB,
        }
        self.validate_marker_types = self.validate_mesh_types or self.asset_type in {AssetType.SKY, AssetType.PARTICLE_MODEL}
        self.collection_armature = (self.project_game in {'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'}
                                    and self.asset_type == AssetType.MULTI_MODEL)
        self.uses_main_armature = self.collection_armature or self.asset_type in {AssetType.MODEL, AssetType.SKY, AssetType.ANIMATION, AssetType.SINGLE_ANIMATION}
        
        self.dump_frame_events = self.asset_type in {AssetType.ANIMATION, AssetType.MODEL, AssetType.SINGLE_ANIMATION} and scene_settings.is_child_asset
        
        # self.is_child_asset = scene_settings.is_child_asset
        # self.parent_asset_path = None
        # self.parent_asset_path_relative = None
        # self.parent_asset_name = None
        # parent_sidecar = None
        # if self.is_child_asset and scene_settings.parent_asset.strip():
        #     parent_relative = Path(scene_settings.parent_asset)
        #     parent = Path(self.data_dir, parent_relative)
        #     parent_sidecar = Path(parent, f"{parent.name}.sidecar.xml")
        #     if parent_sidecar.exists():
        #         self.parent_asset_path = parent
        #         self.parent_asset_path_relative = parent_relative
        #         self.parent_asset_name = parent_relative.name
                
        self.sidecar = (None if self.legacy_export
                        else Sidecar(sidecar_path_full, sidecar_path, asset_path, asset_name, self.asset_type, scene_settings, corinth, context, self.tags_dir))
        self.lods = set() if self.sidecar is None else self.sidecar.lods
        self.animation_composites = [] if self.sidecar is None else self.sidecar.animation_composites
        self.reach_world_animations = set() if self.sidecar is None else self.sidecar.reach_world_animations
        self.pose_overlays = set() if self.sidecar is None else self.sidecar.pose_overlays
        
        self.has_frame_events = False
        
        self.cinematic_scenes = []
        self.cinematic_actors_all = set()
        
        self.current_shot_only = export_settings.current_scene_only and export_settings.current_shot_only
        self.selected_cinematic_objects_only = export_settings.current_scene_only and export_settings.selected_cinematic_objects_only
        
        self.start_scene = start_scene
        
        self.has_no_virtual_scene = True
        self.selected_bsps = [export_settings.lightmap_specific_bsp] if self.limit_bsps_to_selection else []
        self.selected_actors = []
        self.cinematic_scene = None
        self.cinematic_actors = []
        self.cinematic_actor_export_names = {}
        self.used_cinematic_actor_export_names = set()
        self.active_animation = ""
        self.suspension_animations = {}
        
    def _get_export_tag_types(self):
        tag_types = set()
        match self.asset_type:
            case AssetType.MODEL | AssetType.MULTI_MODEL:
                if self.export_settings.export_render:
                    tag_types.add('render')
                if self.export_settings.export_collision:
                    tag_types.add('collision')
                if self.export_settings.export_physics:
                    tag_types.add('physics')
                if self.export_settings.export_markers:
                    tag_types.add('markers')
                if self.export_settings.export_skeleton:
                    tag_types.add('skeleton')
                tag_types.add('animation')
            case AssetType.ANIMATION:
                tag_types.add('render')
                tag_types.add('animation')
                tag_types.add('skeleton')
            case AssetType.SCENARIO:
                if self.export_settings.export_structure:
                    tag_types.add('structure')
                    if self.project_game in {'reach', 'halo4'}:
                        tag_types.add('shared')
                if self.export_settings.export_design:
                    tag_types.add('design')
            case AssetType.PREFAB | AssetType.MULTI_PREFAB:
                if self.is_prefab_donor or self.export_settings.export_structure:
                    tag_types.add('structure')
            case AssetType.SKY:
                tag_types.add('render')
                tag_types.add('markers')
                tag_types.add('skeleton')
            case AssetType.DECORATOR_SET | AssetType.PARTICLE_MODEL:
                tag_types.add('render')
                
        return tag_types

    def _cinematic_actor_library_suffix(self, ob: bpy.types.Object) -> str:
        library = ob.library
        if library is None and ob.data is not None:
            library = ob.data.library

        if library is None or not library.filepath:
            return ""

        return utils.clean_text(Path(bpy.path.abspath(library.filepath)).stem, replace_spaces=True, empty_string_allowed=True)

    def _cinematic_actor_sort_key(self, ob: bpy.types.Object):
        library = ob.library
        library_path = ""
        if library is not None and library.filepath:
            library_path = bpy.path.abspath(library.filepath).lower()

        return (library is not None, library_path, ob.name.lower())

    def _unique_cinematic_actor_name(self, base_name: str) -> str:
        base_name = utils.clean_text(base_name, replace_spaces=True)
        if base_name not in self.used_cinematic_actor_export_names:
            self.used_cinematic_actor_export_names.add(base_name)
            return base_name

        counter = 1
        while True:
            candidate = f"{base_name}_{counter}"
            if candidate not in self.used_cinematic_actor_export_names:
                self.used_cinematic_actor_export_names.add(candidate)
                return candidate

            counter += 1

    def _assign_cinematic_actor_export_names(self, actors: list[bpy.types.Object]):
        new_actors = [ob for ob in actors if ob not in self.cinematic_actor_export_names]
        for ob in sorted(new_actors, key=self._cinematic_actor_sort_key):
            base_name = utils.clean_text(ob.name, replace_spaces=True)
            candidate_name = base_name
            if candidate_name in self.used_cinematic_actor_export_names:
                library_suffix = self._cinematic_actor_library_suffix(ob)
                if library_suffix:
                    candidate_name = f"{base_name}_{library_suffix}"

            self.cinematic_actor_export_names[ob] = self._unique_cinematic_actor_name(candidate_name)

    def _cinematic_actor_export_name(self, ob: bpy.types.Object) -> str:
        if ob not in self.cinematic_actor_export_names:
            self._assign_cinematic_actor_export_names([ob])

        return self.cinematic_actor_export_names[ob]

    def _set_names(self, table):
        entries = utils.scenario_set_entries(table) if self.supports_bsp else table
        return [entry.name for entry in entries] or ['default']
    
    def new_scene(self, scene_id: str, cinematic_scene_settings=None):
        self.depsgraph: bpy.types.Depsgraph = None
        self.virtual_scene: VirtualScene = None
        self.no_parent_objects = []
        self.objects_with_children = set()
        self.regions = [self.default_region] if self.is_prefab_donor else self._set_names(self.scene_settings.regions_table)
        self.regions_set = frozenset(self.regions)
        self.permutations = self._set_names(self.scene_settings.permutations_table)
        self.permutations_set = frozenset(self.permutations)
        self.global_materials = set()
        self.physics_materials = {}
        self.global_materials_list = []
        self.processed_meshes = {}
        self.processed_poop_meshes = set()
        self.selected_permutations = {self.export_settings.export_specific_perm} if self.limit_perms_to_selection else set()
        self.selected_bsps = {self.export_settings.lightmap_specific_bsp} if self.limit_bsps_to_selection else set()
        self.warnings = []
        self.exported_animations = []
        self.lights = {}
        self.airprobes = {}
        self.temp_objects = set()
        self.temp_meshes = set()
        self.sky_lights = []
        self.sky_render = None
        self.sun = None
        self.armature_poses = {}
        self.legacy_object_transforms = {}
        self.legacy_armature_modifiers = []
        self.ob_halo_data = {}
        # self.disabled_collections = set()
        self.current_frame = self.context.scene.frame_current
        self.current_subframe = self.context.scene.frame_subframe
        self.current_animation = None
        self.control_rig_settings = {}
        # self.action_map = {}
        self.current_mode = self.context.mode
        self.data_remap = {}
        self.selected_actors = set()
        self.main_armature = None
        self.support_armatures = []
        self.cinematic_actors = []
        self.cinematic_scene = None
        if self.asset_type == AssetType.CINEMATIC:
            # scene specific
            self.cinematic_scene = CinematicScene(self.asset_path_relative, f"{self.asset_name}_{scene_id}", self.context.scene, cinematic_scene_settings, self.scene_settings)
            self.cinematic_scenes.append(self.cinematic_scene)
                
        self.active_animation = ""
        self.suspension_animations = {}
        self.anims_for_tag_info = set()
        self.any_collision_proxies = False
        self.poop_obs = defaultdict(list)
        self.lightmap_regions = {}
        self.scene_collection_name = self.context.scene.collection.name
        self.external_animations = {}
        self.local_views = set()
        self.decorators = []
        self.decorator_placements = None
        self.decals = []
        self.scenario_markers = []
        self.hidden_objects = {}
        self.disabled_collections = []
        self.marker_instancers = []
        self.used_game_object_names = set()
        self.pretend_object_instances = {}
        self.pca_objects = defaultdict(list)
        self.shape_key_unmutes = []
        self.render_regions_perms = defaultdict(set) # region is key, perm is set
        self.collision_physics_regions_perms = defaultdict(set)
        self.collection_view_layers_to_restore = {}
        self.auto_bsp_assigner = None
        self.object_scope = None

    def ready_scene(self, collection_view_layer=None, *, object_scope=None):
        if self.asset_type in {AssetType.MODEL, AssetType.ANIMATION}:
            rigs = {track.object for animation in self.scene_settings.animations for track in animation.action_tracks
                    if track.action is not None and not track.is_shape_key_action
                    and track.object is not None and track.object.type == 'ARMATURE'}
            for rig in rigs:
                settings = rig.pose.bones.get('CTRL_settings')
                if settings is not None and settings.keys():
                    self.control_rig_settings[rig] = settings.id_properties_ensure().to_dict()

        self.object_scope = (utils.export_object_scope(self.context, self.scene_settings)
                             if object_scope is None else object_scope)
        # Annoying but need to loop all instancers and set them to not instance if they are intended as markers
        preview_sources = utils.decorator_preview_sources()
        self.marker_instancers = [ob for ob in bpy.data.objects if ob.type == 'EMPTY' and ob.instance_type == 'COLLECTION'
                                 and ob.nwo.marker_instance and ob not in preview_sources]
        for ob in self.marker_instancers:
            ob.instance_type = 'NONE'
        
        self.local_views = utils.exit_local_view(self.context)
        self.context.view_layer.update()
        utils.set_object_mode(self.context)
        if self.asset_type in {AssetType.MODEL, AssetType.ANIMATION}:
            animation_index = self.scene_settings.active_animation_index
            if animation_index > -1:
                self.current_animation = self.scene_settings.animations[animation_index]

        if collection_view_layer is not None:
            view_layer = self.context.view_layer
            # Excluding a parent also changes its descendants' layer state.
            # Capture the whole tree before isolation and restore parents first.
            def remember_exclusion(layer):
                self.collection_view_layers_to_restore.setdefault(layer, layer.exclude)
                for child in layer.children:
                    remember_exclusion(child)
            remember_exclusion(view_layer.layer_collection)
            for coll_view_layer in view_layer.layer_collection.children:
                if coll_view_layer != collection_view_layer and not coll_view_layer.exclude:
                    coll_view_layer.exclude = True
                    
            self.context.view_layer.update()

        # collections with Disable in Viewports (the monitor icon) still export; excluded ones (the view layer
        # checkbox) and hidden ones (the eye) are left as they are: excluded stays out, hidden already exports
        self.disabled_collections = utils.enable_viewport_disabled_collections(self.context.scene)
        if self.disabled_collections:
            self.context.view_layer.update()

        for ob in self.context.view_layer.objects:
            hidden, viewport_hidden = ob.hide_get(), ob.hide_viewport
            if hidden or viewport_hidden:
                self.hidden_objects[ob] = hidden, viewport_hidden
                if hidden:
                    ob.hide_set(False)
                if viewport_hidden:
                    ob.hide_viewport = False
            
            # if self.asset_type.supports_animations:
            #     if ob.type == 'MESH':
            #         for kb in ob.data.shape_keys.key_blocks:
            #             if not kb.mute:
            #                 self.shape_key_unmutes.append(kb)
            #                 kb.mute = True
        
    def get_initial_export_objects(self):
        self.temp_objects = set()
        self.collection_map = utils.create_parent_mapping(self.context)
        collection_map = self.collection_map
        object_scope = self.object_scope
        scene_objects = set(self.context.scene.objects) if self.uses_main_armature else set()
        saved_rig = self.scene_settings.main_armature if self.uses_main_armature else None
        missing_rig = (saved_rig if not self.collection_armature and saved_rig not in scene_objects
                       else None)
        main_armature = None
        if self.collection_armature or (self.uses_main_armature and (object_scope is not None or missing_rig)):
            rigs = [ob for ob in self.context.view_layer.objects
                    if ob.type == 'ARMATURE' and ob.nwo.export_this
                    and (object_scope is None and missing_rig is None
                         or not utils.ignore_for_export_fast(ob, collection_map, ob, object_scope))]
            if self.collection_armature and len(rigs) > 1:
                raise ExportCancelled('Each Crates collection must contain at most one armature')
            if rigs:
                if saved_rig in rigs:
                    main_armature = saved_rig
                else:
                    active = self.context.view_layer.objects.active
                    main_armature = active if active in rigs else rigs[0]
        elif self.uses_main_armature:
            main_armature = utils.get_rig(self.context)
            if self.scene_settings.main_armature != main_armature:
                self.scene_settings.main_armature = main_armature
            if main_armature is None:
                main_armature = utils.get_rig_prioritize_active(self.context)

        support_armatures = []
        self.export_objects = []

        if (main_armature and not self.any_node_usage_override()
                and self.project_game not in {'halo1', 'halo2', 'halo3', 'halo3odst'}):
            auto_node_usage_names = {"pedestal", "aim_pitch", "aim_yaw"}
            node_usage_bones = {}
            for bone in main_armature.data.bones:
                node_usage_name = utils.remove_node_prefix(bone.name).lower()
                if node_usage_name in auto_node_usage_names:
                    node_usage_bones.setdefault(node_usage_name, bone.name)

            if auto_node_usage_names <= node_usage_bones.keys():
                self.scene_settings.node_usage_pedestal = node_usage_bones["pedestal"]
                self.scene_settings.node_usage_pose_blend_pitch = node_usage_bones["aim_pitch"]
                self.scene_settings.node_usage_pose_blend_yaw = node_usage_bones["aim_yaw"]
                    
        if main_armature:
            if self.legacy_export:
                self.legacy_object_transforms.setdefault(main_armature, main_armature.matrix_basis.copy())
            for ob in bpy.data.objects:
                if ob.type == 'ARMATURE':
                    self.armature_poses[ob.data] = ob.data.pose_position
                    ob.data.pose_position = 'REST'
                    if ob is main_armature:
                        continue
                    if utils.ultimate_armature_parent(ob) is main_armature:
                        support_armatures.append(ob)

            if self.legacy_export:
                # JMS writes bind-pose vertices and skin weights separately.
                # Even a resting armature introduces float matrix roundoff.
                for ob in self.context.view_layer.objects:
                    for modifier in ob.modifiers:
                        if (modifier.type == 'ARMATURE' and modifier.object is not None
                                and modifier.object.data in self.armature_poses and modifier.show_viewport):
                            self.legacy_armature_modifiers.append(modifier)
                            modifier.show_viewport = False
                        
            self.context.view_layer.update()
        
        # Gather while ready_scene's visibility and collection scope are active.
        # Tag processing runs after restore_scene, when that scope is gone.
        if self.asset_type == AssetType.SCENARIO and self.scene_settings.decorators_from_blender:
            self.decorator_placements = gather_decorators(self.context, object_scope=object_scope)

        self.depsgraph = self.context.evaluated_depsgraph_get()
        ignore_for_export_fast = utils.ignore_for_export_fast
        
        valid_objects = GENERAL_OBJECTS
        if self.uses_main_armature or self.asset_type == AssetType.CINEMATIC:
            valid_objects = GENERAL_OBJECTS | {'ARMATURE'}
            
        proxy_export_objects = []
        mesh_instances = EvaluatedMeshInstances(self.temp_meshes)
        preview_sources = utils.decorator_preview_sources()
        for inst in self.depsgraph.object_instances:
            obj = inst.object
            original = obj.original
            nwo = original.nwo
            parent = original
            
            if inst.is_instance:
                obj = inst.instance_object
                original = obj.original
                nwo = original.nwo
                parent = inst.parent.original if inst.parent is not None else original
            elif original.is_instancer and original.instance_collection and original.instance_collection.all_objects and not nwo.marker_instance:
                continue
            
            # Decorator clouds author placements through their dedicated exporter.
            if is_decorator_geometry(inst, preview_sources):
                continue
            if nwo.proxy_type:
                continue
            if ignore_for_export_fast(original, collection_map, parent, object_scope):
                continue
            if (inst.is_instance and parent.type == 'POINTCLOUD'
                    and ignore_for_export_fast(parent, collection_map, parent)):
                continue
             
            collection = collection_map.get(parent.nwo.export_collection)
            
            proxy = utils.ExportObject()
            proxy.name = original.name
            proxy.type = original.type
            proxy.nwo = nwo
            proxy.data = original.data
            proxy.ob = original
            # A generated placement is selected and replaced through its carrier.
            proxy.placement_owner = parent
            proxy.parent = original.parent
            proxy.parent_type = "" if proxy.parent is None else original.parent_type
            proxy.parent_bone = "" if proxy.parent is None else original.parent_bone
            proxy.matrix_world = inst.matrix_world.copy()
            if self.legacy_export and self.is_model and main_armature is not None:
                # Model bind data belongs to the asset, independently of the
                # frame at which an animated rig is placed in the scene.
                from ..legacy.biped_controller import model_matrix, descendant_of
                if not inst.is_instance:
                    proxy.matrix_world = model_matrix(original, main_armature)
                elif descendant_of(original, main_armature):
                    proxy.matrix_world = main_armature.matrix_world.inverted_safe() @ proxy.matrix_world
            proxy.material_slots = original.material_slots
            proxy.vertex_groups = original.vertex_groups
            proxy.eval_ob = obj
            proxy.empty_display_type = original.empty_display_type
            proxy.pose = original.pose
            proxy.empty_display_size = original.empty_display_size
            proxy.modifiers = tuple(obj.modifiers)

            if not mesh_instances.prepare_proxy(proxy, inst):
                continue
            
            nwo.collection_region = ""
            nwo.collection_permutation = ""
            if collection is not None:
                if collection.region:
                    nwo.collection_region = collection.region
                    proxy.collection_region = collection.region
                if collection.permutation:
                    nwo.collection_permutation = collection.permutation
            
            if proxy.type == 'ARMATURE':
                # Easier to just use the actual object for armatures
                proxy = obj.original
                if proxy == main_armature:
                    self.main_armature = proxy
                elif proxy in support_armatures:
                    self.support_armatures.append(proxy)
                    continue
                elif self.asset_type != AssetType.CINEMATIC:
                    continue
                    
            proxy_export_objects.append(proxy)
        
        animation_asset = self.asset_type in {AssetType.ANIMATION, AssetType.SINGLE_ANIMATION}
        if self.uses_main_armature:
            geometry = () if animation_asset and not self.granny_animations_mesh else {
                proxy.ob for proxy in proxy_export_objects if proxy.type in GENERAL_OBJECTS}
            self._validate_scene_rig(scene_objects, missing_rig, geometry)
            if missing_rig is not None:
                fallback = (f'Using armature [{self.main_armature.name}].' if self.main_armature is not None
                            else 'Exporting without a scene armature.')
                utils.print_warning(f'Scene rig [{missing_rig.name}] is outside the current scene. {fallback}')
                if object_scope is None and self.main_armature is not None:
                    self.scene_settings.main_armature = self.main_armature

        if animation_asset and not self.granny_animations_mesh:
            if object_scope is not None and self.main_armature is None:
                raise ExportCancelled("No animation armature matches the scene's export filters")
            if self.main_armature is not None:
                self.export_objects = [self.main_armature, self.make_default_render()]
        elif self.asset_type == AssetType.CINEMATIC:
            self.export_objects = [ob for ob in proxy_export_objects if ob.type == "ARMATURE"]
            self._assign_cinematic_actor_export_names(self.export_objects)
            if (self.corinth and self.export_settings.cinematic_scope != 'CAMERA'
                    and self.export_settings.export_mode != 'TAGS'):
                actors = set(self.export_objects)
                for ob in proxy_export_objects:
                    if ob.type != 'MESH' or not ob.data.shape_keys or not ob.nwo.export_this:
                        continue
                    if len(ob.data.shape_keys.key_blocks) <= 1:
                        continue
                    actor = utils.ultimate_armature_parent(ob.ob)
                    if actor not in actors or (self.selected_cinematic_objects_only and not actor.select_get()):
                        continue
                    ob.matrix_world = actor.matrix_world.inverted_safe() @ ob.matrix_world
                    if ob.parent != actor:
                        ob.parent_type = 'OBJECT'
                        ob.parent_bone = ''
                    ob.parent = actor
                    self.export_objects.append(ob)
        else:    
            self.export_objects = [ob for ob in proxy_export_objects if ob.nwo.export_this and ob.type in valid_objects]

        if self.asset_type == AssetType.SKY and self.project_game in {'halo3', 'halo3odst', 'reach'}:
            shader = r'objects\levels\shared\shaders\invisible.shader'
            if not (self.tags_dir / shader).is_file():
                raise ExportCancelled(f'Sky export requires the invisible shader: {shader}')
            # Tool requires render geometry even for a sky containing only lights.
            # Put this first so it also carries Reach's sky-light properties.
            self.sky_render = self.make_default_render('sky_export_triangle')
            if self.limit_perms_to_selection:
                self.sky_render.nwo.collection_permutation = self.export_settings.export_specific_perm
            self.export_objects.insert(0, self.sky_render)

        self._initialize_virtual_scene()

    def _validate_scene_rig(self, scene_objects, missing_rig, geometry):
        dependencies = set()
        disabled_for_export = set(self.legacy_armature_modifiers)
        for ob in geometry:
            # Blender can retain the bone name even after the parent pointer is lost.
            parent = ob.parent
            if parent is None and ob.parent_bone:
                dependencies.add(f'{ob.name}: missing armature for bone [{ob.parent_bone}]')
            elif parent is not None and parent.type == 'ARMATURE' and parent not in scene_objects:
                bone = f', bone [{ob.parent_bone}]' if ob.parent_bone else ''
                dependencies.add(f'{ob.name}: parent armature [{parent.name}]{bone} is outside the scene')

            for modifier in ob.modifiers:
                if modifier.type != 'ARMATURE' or not (modifier.show_viewport or modifier in disabled_for_export):
                    continue
                rig = modifier.object
                if rig is not None and rig not in scene_objects:
                    dependencies.add(f'{ob.name}: modifier [{modifier.name}] uses armature [{rig.name}] outside the scene')
                elif (rig is None and (missing_rig is not None or self.main_armature is None)
                      and (modifier.use_bone_envelopes or (modifier.use_vertex_groups and ob.vertex_groups))
                      and ob.find_armature() is None):
                    dependencies.add(f'{ob.name}: Armature modifier [{modifier.name}] has no target')

        if self.export_settings.export_mode != 'TAGS':
            if (self.asset_type in {AssetType.ANIMATION, AssetType.SINGLE_ANIMATION}
                    and self.main_armature is None and not self.granny_animations_mesh):
                dependencies.add('Animation export requires a scene armature')
            if self.asset_type in {AssetType.MODEL, AssetType.ANIMATION}:
                self._find_missing_animation_rigs(scene_objects, dependencies)

        if dependencies:
            if missing_rig is not None and not missing_rig.is_missing:
                repair = (f'Scene rig [{missing_rig.name}] is outside the current scene. '
                          'Use Relink Scene Rig under Model Skeleton, then check the listed bindings.')
            else:
                repair = 'Restore the original armature to the scene and repair the listed bindings.'
            raise ExportCancelled(repair + '\n' + '\n'.join(sorted(dependencies)))

    def _find_missing_animation_rigs(self, scene_objects, dependencies):
        scope = self.export_settings.export_animations
        if scope == 'NONE':
            return
        animations = (self.current_animation,) if scope == 'ACTIVE' else self.scene_settings.animations
        for animation in animations:
            if (animation is None or not animation.export_this or animation.external
                    or animation.animation_type == 'composite'):
                continue
            for track in animation.action_tracks:
                action = track.action
                if action is None or track.is_shape_key_action:
                    continue
                rig = track.object
                if rig is not None:
                    if rig.type == 'ARMATURE' and rig not in scene_objects:
                        dependencies.add(f'{animation.name}: action [{action.name}] uses armature [{rig.name}] outside the scene')
                    continue
                for slot in action.slots:
                    bag = action_get_channelbag_for_slot(action, slot)
                    if bag is not None and any(curve.data_path.startswith('pose.bones[') for curve in bag.fcurves):
                        dependencies.add(f'{animation.name}: skeletal action [{action.name}] has no target')
                        break

    def _initialize_virtual_scene(self):
        self.virtual_scene = VirtualScene(self.asset_type, self.depsgraph, self.corinth, self.tags_dir, self.granny, self.export_settings, utils.time_step(), self.rotation_correction, self.granny_textures, utils.get_project(self.scene_settings.scene_project), self.to_halo_scale, self.unit_factor, self.atten_scalar, self.context, self.halo_transform_scale, self.scene_settings, export_backend=self.export_backend)
        if self.collection_armature:
            self.virtual_scene.has_main_skeleton = True
        self.has_no_virtual_scene = False

    def _proxy_export_object(self, source, matrix_world):
        proxy = utils.ExportObject()
        proxy.data = source.data
        proxy.material_slots = source.material_slots
        proxy.nwo = source.nwo
        proxy.type = source.type
        proxy.ob = source
        proxy.name = source.name
        proxy.eval_ob = source.evaluated_get(self.depsgraph)
        proxy.matrix_world = matrix_world
        return proxy

    def _baked_collision_proxy(self, ob, source, templates, region, permutation):
        if source not in templates:
            # Proxies normally live outside the view layer. Link a temporary
            # object so modifiers can be evaluated without editing the proxy.
            evaluation_object = source.copy()
            self.temp_objects.add(evaluation_object)
            self.context.scene.collection.objects.link(evaluation_object)
            evaluation_object.hide_viewport = False
            self.context.view_layer.update()
            # Tag writing still needs the material slots after the temporary
            # evaluation object has been removed.
            template = self._proxy_export_object(source, Matrix.Identity(4))
            template.eval_ob = evaluation_object.evaluated_get(self.depsgraph)
            template.modifiers = tuple(template.eval_ob.modifiers)
            props = {'bungie_object_type': ObjectType.mesh.value, 'foundry_halo1_instance': True,
                     'foundry_halo1_proxy_geometry': 'collision',
                     'foundry_halo1_instance_face_mode': FaceMode.collision_only.value}
            mesh_props = {}
            self._setup_mesh_level_props(template, region, mesh_props, MeshType.default.value, props)
            props.update(mesh_props)
            templates[source] = template, props

        template, props = templates[source]
        proxy = template.copy()
        proxy.name = f'{ob.name} collision proxy'
        proxy.placement_owner = ob.placement_owner
        proxy.matrix_world = ob.matrix_world
        self.ob_halo_data[proxy] = (props.copy(), region, permutation, tuple())
        return proxy

    def create_instance_proxies(self, ob: bpy.types.Object, ob_halo_data: dict, region: str, permutation: str):
        self.processed_poop_meshes.add(ob.data)
        data_nwo = ob.data.nwo
        supported_types = instance_proxy_types(self.project_game, native=True)
        original_proxy_physics_list = ([proxy for i in range(200)
                                        if (proxy := getattr(data_nwo, f"proxy_physics{i}")) is not None]
                                       if 'physics' in supported_types else [])
        original_proxy_collision = data_nwo.proxy_collision if 'collision' in supported_types else None
        original_proxy_cookie_cutter = data_nwo.proxy_cookie_cutter if 'cookie_cutter' in supported_types else None
        
        has_coll = original_proxy_collision is not None
        has_phys = bool(original_proxy_physics_list)
        has_cookie = original_proxy_cookie_cutter is not None
        
        proxies = []
        
        new_default_coll = None
        
        if has_coll:
            
            proxy_collision = self._proxy_export_object(original_proxy_collision, Matrix.Identity(4))
            
            coll_props = {}
            coll_props["bungie_object_type"] = ObjectType.mesh.value
                    
            mesh_props = self.processed_meshes.get(proxy_collision.data)
            if mesh_props is None:
                mesh_props = {}
                self._setup_mesh_level_props(proxy_collision, "default", mesh_props, MeshType.poop_collision.value, coll_props)
                # Collision proxies must not be breakable, else tool will crash
                if mesh_props.get("bungie_face_mode") == FaceMode.breakable.value:
                    mesh_props["bungie_face_mode"] = FaceMode.normal.value
                self.processed_meshes[proxy_collision.data] = mesh_props
                
            if self.corinth:
                new_default_coll = PoopCollisionType.none.value
                if has_phys and proxy_collision.nwo.poop_collision_type == "default":
                    mesh_props["bungie_mesh_poop_collision_type"] = PoopCollisionType.bullet_collision.value
                else:
                    mesh_props["bungie_mesh_poop_collision_type"] = PoopCollisionType[proxy_collision.nwo.poop_collision_type].value
            
            coll_props.update(mesh_props)
            ob_halo_data[proxy_collision] = (coll_props, region, permutation, tuple())
            proxies.append(proxy_collision)
            self.any_collision_proxies = True
            
        if has_phys:
            for idx, original_proxy_physics in enumerate(original_proxy_physics_list):
                
                proxy_physics = utils.ExportObject()
                proxy_physics.data = original_proxy_physics.data
                proxy_physics.material_slots = original_proxy_physics.material_slots
                proxy_physics.nwo = original_proxy_physics.nwo
                proxy_physics.type = original_proxy_physics.type
                proxy_physics.ob = original_proxy_physics
                proxy_physics.name = original_proxy_physics.name
                proxy_physics.eval_ob = original_proxy_physics.evaluated_get(self.depsgraph)
                proxy_physics.matrix_world = Matrix.Identity(4)
                
                phys_props = {}
                phys_props["bungie_object_type"] = ObjectType.mesh.value
                        
                mesh_props = self.processed_meshes.get(proxy_physics.data)
                if mesh_props is None:
                    mesh_props = {}
                    self._setup_mesh_level_props(proxy_physics, "default", mesh_props, MeshType.poop_collision.value if self.corinth else MeshType.poop_physics.value, phys_props)
                    self.processed_meshes[proxy_physics.data] = mesh_props
                    
                if self.corinth:
                    mesh_props["bungie_mesh_poop_collision_type"] = PoopCollisionType.play_collision.value
                    if not has_coll:
                        new_default_coll = PoopCollisionType.bullet_collision.value
                
                phys_props.update(mesh_props)
                ob_halo_data[proxy_physics] = (phys_props, region, permutation, tuple())
                proxies.append(proxy_physics)
            
        if has_cookie:
            
            proxy_cookie_cutter = utils.ExportObject()
            proxy_cookie_cutter.data = original_proxy_cookie_cutter.data
            proxy_cookie_cutter.material_slots = original_proxy_cookie_cutter.material_slots
            proxy_cookie_cutter.nwo = original_proxy_cookie_cutter.nwo
            proxy_cookie_cutter.type = original_proxy_cookie_cutter.type
            proxy_cookie_cutter.ob = original_proxy_cookie_cutter
            proxy_cookie_cutter.name = original_proxy_cookie_cutter.name
            proxy_cookie_cutter.eval_ob = original_proxy_cookie_cutter.evaluated_get(self.depsgraph)
            proxy_cookie_cutter.matrix_world = Matrix.Identity(4)
            
            cookie_props = {}
            cookie_props["bungie_object_type"] = ObjectType.mesh.value
            mesh_props = self.processed_meshes.get(proxy_cookie_cutter.data)
            if mesh_props is None:
                mesh_props = {}
                self._setup_mesh_level_props(proxy_cookie_cutter, "default", mesh_props, MeshType.cookie_cutter.value, cookie_props)
                self.processed_meshes[proxy_cookie_cutter.data] = mesh_props
            
            cookie_props.update(mesh_props)
            ob_halo_data[proxy_cookie_cutter] = (cookie_props, region, permutation, tuple())
            proxies.append(proxy_cookie_cutter)
        
        return ob_halo_data, proxies, has_coll, new_default_coll
    
    def map_halo_properties(self):
        process = "--- Mapping Halo Properties"
        num_export_objects = len(self.export_objects)
        # use_action_map = self.asset_type in {AssetType.MODEL, AssetType.ANIMATION}
        object_parent_dict = {}
        support_armatures = {ob for ob in self.support_armatures if ob is not None}
        self.objects_with_children = {ob.parent for ob in bpy.data.objects if ob.parent}
        self.auto_bsp_assigner = AutoBSPAssigner(
            self.context,
            self.scene_settings,
            self.export_settings.export_structure,
            self.collection_map,
            self.export_objects,
            self.depsgraph,
            self.warnings,
        )

        def set_parent(obj: utils.ExportObject, parent, has_parent: bool, is_armature: bool):
            # Write object as if it has no parent if it is a poop. This solves an issue where instancing fails in Reach
            if self.asset_type == AssetType.CINEMATIC and not is_armature:
                object_parent_dict[obj] = parent
            elif self.is_model and (not is_armature and (has_parent or self.main_armature)):
                if parent in support_armatures or not has_parent:
                    object_parent_dict[obj] = self.main_armature
                else:
                    object_parent_dict[obj] = parent
            else:
                self.no_parent_objects.append(obj)

        baked_collision_templates = {}
        with utils.Spinner():
            utils.update_job_count(process, "", 0, num_export_objects)
            for idx, ob in enumerate(self.export_objects):
                # if use_action_map:
                #     if ob.animation_data is not None:
                #         self.action_map[ob] = (ob.matrix_basis.copy(), ob.animation_data.action)
                #     if ob.type == 'MESH' and ob.data.shape_keys and ob.data.shape_keys.animation_data:
                #         self.action_map[ob.data.shape_keys] = (ob.matrix_basis.copy(), ob.data.shape_keys.animation_data.action)
                ob: bpy.types.Object
                if ob.type == 'ARMATURE' and self.asset_type in {AssetType.MODEL, AssetType.ANIMATION, AssetType.CINEMATIC}:
                    if self.asset_type == AssetType.CINEMATIC:
                        object_path = None
                        if self.project_game in {'halo1', 'halo2'}:
                            from .classic_cinematic import classic_actor_object_path
                            object_path = classic_actor_object_path(self, ob)
                        warning = utils.actor_validation(ob) if object_path is None else None
                        if warning is None:
                            actor_name = self._cinematic_actor_export_name(ob)
                            self.cinematic_actors.append(Actor(ob, self.cinematic_scene.name, self.asset_path_relative,
                                                               export_name=actor_name, object_path=object_path))
                            if self.cinematic_actors[-1].scenario_only:
                                continue
                        else:
                            self.warnings.append(warning)
                            continue
                if ob.type == 'LIGHT':
                    if (self.legacy_export and self.project_game in {'halo1', 'halo2'}
                            and ob.data.type != 'AREA'
                            and not (self.asset_type == AssetType.SKY and ob.data.type == 'SUN')):
                        continue
                    if ob.data.energy < 0:
                        self.warnings.append(f"Light {ob.name} has power less than zero. Ignoring")
                        continue
                    if ob.data.type == 'AREA':
                        if not face_prop_game_supported('face_mode', self.project_game, 'lightmap_only'):
                            self.warnings.append(f"Area light [{ob.name}] requires lightmap-only faces. Skipping")
                            continue
                        emissive_ob = utils.area_light_to_emissive(ob, self.corinth)
                        
                        new_export_ob = utils.ExportObject()
                        new_export_ob.data = emissive_ob.data
                        new_export_ob.material_slots = emissive_ob.material_slots
                        new_export_ob.nwo = emissive_ob.nwo
                        new_export_ob.type = emissive_ob.type
                        new_export_ob.ob = emissive_ob
                        new_export_ob.name = ob.name
                        new_export_ob.eval_ob = emissive_ob.evaluated_get(self.depsgraph)
                        new_export_ob.matrix_world = emissive_ob.matrix_world
                        new_export_ob.collection_region = ob.collection_region
                        self.temp_objects.add(emissive_ob)
                        self.temp_meshes.add(emissive_ob.data)
                        ob = new_export_ob
                    else:
                        if not self.corinth and self.asset_type == AssetType.SKY:
                            self.sky_lights.append(ob)
                            continue

                result = self.get_halo_props(ob)
                if result is None:
                    continue
                props, region, permutation, mesh_props, copy, is_pca, copy_only = result

                if ob is self.sky_render:
                    mesh_props['material_override'] = r'objects\levels\shared\shaders\invisible.shader'
                    mesh_props['bungie_face_mode'] = FaceMode.render_only.value
                
                is_armature = ob.type == 'ARMATURE'
                
                if is_armature:
                    if self.asset_type == AssetType.CINEMATIC and self.selected_cinematic_objects_only and ob.select_get():
                        self.selected_actors.add(ob)
                
                parent = ob.parent
                has_parent = parent is not None
                proxies = tuple()
                mesh_type = mesh_props.get("bungie_mesh_type")

                if props.get('foundry_halo1_instance'):
                    collision = ob.data.nwo.proxy_collision
                    if collision is not None:
                        proxy = self._baked_collision_proxy(ob, collision, baked_collision_templates, region, permutation)
                        set_parent(proxy, parent, has_parent, False)
                        props['foundry_halo1_proxy_geometry'] = 'render'
                    if collision is not None or ob.nwo.poop_render_only:
                        props['foundry_halo1_instance_face_mode'] = FaceMode.render_only.value
                elif self.supports_bsp and mesh_type == MeshType.poop.value and ob.data not in self.processed_poop_meshes:
                    self.ob_halo_data, proxies, has_collision_proxy, new_default_coll = self.create_instance_proxies(ob, self.ob_halo_data, region, permutation)
                    # ASS's @ child replaces the instance collision itself.
                    # Forcing ! onto its render faces also marks +seamsealer
                    # faces render-only, leaving holes in Tool's instance BSP.
                    if has_collision_proxy and not self.legacy_export:
                        current_face_mode = mesh_props.get("bungie_face_mode")
                        if not current_face_mode or current_face_mode not in {FaceMode.render_only.value, FaceMode.lightmap_only.value, FaceMode.shadow_only.value}:
                            mesh_props["bungie_face_mode"] = FaceMode.render_only.value
                            
                    if self.corinth and new_default_coll is not None:
                        mesh_props["bungie_mesh_poop_collision_type"] = new_default_coll
                
                props.update(mesh_props)
                
                if is_pca:
                    ob.for_pca = True
                    ob.pca_animations = []
                    
                    match self.export_settings.export_animations:
                        case 'ACTIVE':
                            if self.current_animation and self.current_animation.export_this:
                                for track in self.current_animation.action_tracks:
                                    if ob.ob == track.object:
                                        ob.pca_animations.append(self.current_animation)
                                        self.pca_objects[self.current_animation].append(ob)
                                        break
                        case 'ALL':
                            for animation in self.scene_settings.animations:
                                if animation.export_this:
                                    for track in animation.action_tracks:
                                        if ob.ob == track.object:
                                            ob.pca_animations.append(animation)
                                            self.pca_objects[animation].append(ob)
                                            break
                            
                    
                if copy is not None:
                    copy_props = props.copy()
                    copy_ob = ob.copy()
                    copy_region = region
                    # for coll in ob.users_collection:
                    #     coll.objects.link(copy_ob)
                    match copy:
                        case ObjectCopy.SEAM:
                            copy_ob.invert_topology = True
                            back_ui = ob.nwo.seam_back
                            if (not back_ui or back_ui == region or back_ui not in self.regions_set):
                                self.warnings.append(f"{ob.name} has bad back facing bsp reference. Removing Seam from export")
                                continue
                            
                            copy_region = back_ui
                            copy_props["bungie_mesh_seam_associated_bsp"] = copy_region
                            
                        case ObjectCopy.INSTANCE:
                            copy_ob.data = copy_ob.data.copy()
                            copy_mesh_props = mesh_props.copy()
                            self._setup_poop_props(copy_ob, ob.nwo, ob.data.nwo, copy_props, copy_mesh_props)
                            copy_props.update(copy_mesh_props)
                            copy_props["bungie_mesh_type"] = MeshType.poop.value
                            if copy_props.get("bungie_face_type") == FaceType.sky.value:
                                copy_props.pop("bungie_face_type")
                            self.temp_meshes.add(copy_ob.data)
                            
                        case ObjectCopy.WATER_PHYSICS:
                            # The surface's mesh/material properties must not
                            # become properties of the generated physics volume.
                            for key in mesh_props:
                                copy_props.pop(key, None)
                            if copy_ob.eval_ob is not None:
                                copy_ob.data = bpy.data.meshes.new_from_object(
                                    copy_ob.eval_ob,
                                    preserve_all_data_layers=True,
                                    depsgraph=self.depsgraph,
                                )
                                copy_ob.eval_ob = None
                                copy_ob.modifiers = tuple()
                            else:
                                copy_ob.data = copy_ob.data.copy()
                            copy_props["bungie_mesh_type"] = MeshType.water_physics_volume.value
                            copy_props["foundry_simplify"] = 1
                            self._setup_water_physics_props(copy_ob.nwo, copy_props)
                            self.temp_meshes.add(copy_ob.data)
                            
                        case ObjectCopy.PHYSICS:
                            copy_ob.data = ob.data.copy()
                            self.temp_meshes.add(copy_ob.data)
                            origin = self._set_primitive_props(copy_ob, copy_ob.nwo.mesh_primitive_type, copy_props)
                            copy_ob.matrix_world = copy_ob.matrix_world @ Matrix.Translation(origin)
                            loc, rot, sca = copy_ob.matrix_world.decompose()
                            scale = list(sca)
                            scale.append(1)
                            copy_ob.transform = Matrix.Diagonal(scale) @ Matrix.Translation(-origin)
                            # copy_ob.data.transform() # this just corrects the mesh appearance if debugging the gr2
                            copy_ob.matrix_world = Matrix.LocRotScale(loc, rot, (1, 1, 1))
                            copy_ob.eval_ob = copy_ob.ob.evaluated_get(self.depsgraph)
                            # copy_ob.name = f"{ob.name}_{name}"
                            copy_only = True
                    
                    self.ob_halo_data[copy_ob] = [copy_props, copy_region, permutation, proxies]
                    set_parent(copy_ob, parent, has_parent, is_armature)
                
                if not copy_only:
                    set_parent(ob, parent, has_parent, is_armature)
                    self.ob_halo_data[ob] = [props, region, permutation, proxies]
                    
                utils.update_job_count(process, "", idx, num_export_objects)
            utils.update_job_count(process, "", num_export_objects, num_export_objects)
        
        for export_ob, region in self.pretend_object_instances.items():
            if not export_ob.nwo.marker_uses_regions:
                for region in (r for r in self.regions if r != "shared"):
                    for permutation in self.permutations:
                        new_export_ob = export_ob.copy()
                        v = self.ob_halo_data[export_ob].copy()
                        v[1] = region
                        v[2] = permutation
                        self.ob_halo_data[new_export_ob] = v
                        set_parent(
                            new_export_ob,
                            export_ob.parent,
                            export_ob.parent is not None,
                            export_ob.type == 'ARMATURE',
                        )
                    
            else:
                is_exclude = export_ob.nwo.marker_permutation_type == "exclude"
                marker_permutations = export_ob.nwo.marker_permutations
                for permutation in self.permutations:
                    if is_exclude:
                        if permutation in marker_permutations:
                            continue
                    else:
                        if permutation not in marker_permutations:
                            continue

                    new_export_ob = export_ob.copy()
                    v = self.ob_halo_data[export_ob].copy()
                    v[1] = region
                    v[2] = permutation
                    self.render_regions_perms[region].add(permutation)
                    self.ob_halo_data[new_export_ob] = v
                    set_parent(
                        new_export_ob,
                        export_ob.parent,
                        export_ob.parent is not None,
                        export_ob.type == 'ARMATURE',
                    )
                    
            self.ob_halo_data.pop(export_ob)
            if export_ob in self.no_parent_objects:
                self.no_parent_objects.remove(export_ob)
            else:
                object_parent_dict.pop(export_ob)

        if self.current_animation:
            utils.clear_animation(self.current_animation)
            
        self.global_materials_list = list(self.global_materials - {'default'})
        self.global_materials_list.insert(0, 'default')
        self.export_info = ExportInfo(self.regions if self.asset_type.supports_regions else None, self.global_materials_list if self.asset_type.supports_global_materials else None).create_info()
        self.virtual_scene.regions = {region: idx for (idx, region) in enumerate(self.regions)}
        self.virtual_scene.regions_set = self.regions_set
        self.virtual_scene.global_materials = {gm: idx for (idx, gm) in enumerate(self.global_materials_list)}
        self.virtual_scene.global_materials_set = set(self.global_materials_list)
        self.virtual_scene.object_parent_dict = object_parent_dict
        self.virtual_scene.object_halo_data = self.ob_halo_data
        self.virtual_scene.export_tag_types = self.export_tag_types
        self.virtual_scene.support_armatures = self.support_armatures
        self.virtual_scene.selected_bsps = self.selected_bsps
        self.virtual_scene.selected_permutations = self.selected_permutations
        self.virtual_scene.limit_bsps = self.limit_bsps_to_selection
        self.virtual_scene.limit_permutations = self.limit_perms_to_selection
        self.virtual_scene.actors = {actor.ob: actor for actor in self.cinematic_actors}
        self.virtual_scene.selected_cinematic_objects_only = self.selected_cinematic_objects_only
        self.virtual_scene.selected_actors = self.selected_actors
        self.virtual_scene.cinematic_scope = self.export_settings.cinematic_scope
        self.virtual_scene.poop_obs = self.poop_obs
        self.context.view_layer.update()
        
        if self.cinematic_actors:
            self.cinematic_scene.actors = self.cinematic_actors
            self.cinematic_actors_all.update(self.cinematic_actors)

    def _get_object_type(self, ob) -> ObjectType:
        if ob.type in VALID_MESHES:
            return ObjectType.mesh
        elif ob.type == 'EMPTY' and ob.empty_display_type != "IMAGE":
            if ob.nwo.marker_type in {'_connected_geometry_marker_type_decal', '_connected_geometry_marker_type_decorator',
                                      '_connected_geometry_marker_type_player_start', '_connected_geometry_marker_type_cutscene_flag',
                                      '_connected_geometry_marker_type_scenario_object', '_connected_geometry_marker_type_cubemap'}:
                return ObjectType.marker
            if ob in self.objects_with_children:
                return ObjectType.frame
            else:
                return ObjectType.marker
        elif ob.type == 'ARMATURE':
            return ObjectType.frame
        elif ob.type == 'LIGHT':
            return ObjectType.light
                
        return ObjectType.none
            
    def get_halo_props(self, ob: bpy.types.Object):
        nwo = ob.nwo
        asset_type = self.asset_type
        game_version = self.game_version

        supports_regions = asset_type.supports_regions
        supports_perms = asset_type.supports_permutations
        supports_bsp = asset_type.supports_bsp

        default_region = self.default_region
        default_perm = self.default_permutation

        regions_set = self.regions_set
        permutations_set = self.permutations_set
        permutations = self.permutations

        reg_name  = self.reg_name
        perm_name = self.perm_name

        warnings_append = self.warnings.append

        if utils.is_decorator_cloud(getattr(ob, 'ob', ob)):
            return

        object_type = self._get_object_type(ob)
        if object_type == ObjectType.none:
            return

        is_mesh = (object_type == ObjectType.mesh)
        is_marker = (object_type == ObjectType.marker)
        instanced_object = (is_mesh and nwo.mesh_type == '_connected_geometry_mesh_type_object_instance' and self.asset_type in {AssetType.MODEL, AssetType.MULTI_MODEL})

        props = {"bungie_object_type": object_type.value}
        mesh_props = {}
        copy = None
        is_pca = False
        skip = False

        tmp_region = region = default_region
        tmp_perm = permutation = default_perm
        
        if (supports_regions or supports_bsp) and not self.is_prefab_donor:
            # Collection instances share NWO properties but have their own export region.
            collection_region = ob.collection_region if isinstance(ob, utils.ExportObject) else nwo.collection_region
            tmp_region = collection_region or nwo.region_name
                
        if self.asset_type.supports_permutations:
            if ob.nwo.collection_permutation:
                tmp_perm = ob.nwo.collection_permutation
            else:
                tmp_perm = ob.nwo.permutation_name

        if object_type == ObjectType.light:
            self.lights[ob] = tmp_region
            return

        if self.auto_bsp_assigner.uses_auto_assignment(ob):
            tmp_region = self.auto_bsp_assigner.region_for_object(ob)
            if tmp_region is None:
                return

        if instanced_object:
            if nwo.marker_uses_regions:
                if tmp_region in regions_set:
                    region = tmp_region
                else:
                    warnings_append(
                        f"Object [{ob.name}] has {reg_name} [{tmp_region}] which is not present in the "
                        f"{reg_name}s table. Setting {reg_name} to: {default_region}"
                    )

                marker_perm_names = {item.name for item in nwo.marker_permutations}
                if nwo.marker_permutation_type == 'include':
                    if marker_perm_names:
                        chosen = next((p for p in marker_perm_names if p in permutations_set), None)
                        if chosen:
                            permutation = chosen
                        for p in marker_perm_names:
                            if p not in permutations_set:
                                warnings_append(
                                    f"Object [{ob.name}] has {perm_name} [{p}] in its include list which is not present "
                                    f"in the {perm_name}s table. Ignoring {perm_name}"
                                )
                else:  # exclude
                    for p in permutations:
                        if p not in marker_perm_names:
                            permutation = p
                            break

        elif is_marker and supports_regions and nwo.marker_uses_regions:
            if tmp_region in regions_set:
                region = tmp_region
            else:
                warnings_append(
                    f"Object [{ob.name}] has {reg_name} [{tmp_region}] which is not present in the "
                    f"{reg_name}s table. Setting {reg_name} to: {default_region}"
                )
        else:
            if (is_mesh or supports_bsp):
                if tmp_region in regions_set:
                    region = tmp_region
                else:
                    warnings_append(
                        f"Object [{ob.name}] has {reg_name} [{tmp_region}] which is not present in the "
                        f"{reg_name}s table. Setting {reg_name} to: {default_region}"
                    )

            if supports_perms:
                if tmp_perm in permutations_set:
                    permutation = tmp_perm
                else:
                    warnings_append(
                        f"Object [{ob.name}] has {perm_name} [{tmp_perm}] which is not present in the "
                        f"{perm_name}s table. Setting {perm_name} to: {default_perm}"
                    )
            elif nwo.marker_uses_regions and nwo.marker_permutation_type == 'include' and nwo.marker_permutations:
                marker_perm_names = {item.name for item in nwo.marker_permutations}
                invalid = marker_perm_names.difference(permutations_set)
                for p in invalid:
                    warnings_append(
                        f"Object [{ob.name}] has {perm_name} [{p}] in its include list which is not present "
                        f"in the {perm_name}s table. Ignoring {perm_name}"
                    )

        asset_name_lower = asset_type.name.lower()

        if is_mesh:
            if self.validate_mesh_types:
                mesh_type = nwo.mesh_type or '_connected_geometry_mesh_type_default'
                if not utils.type_valid(mesh_type, asset_name_lower, game_version):
                    warnings_append(f"{ob.name} has invalid mesh type [{mesh_type}] for asset [{asset_type}]. Skipped")
                    return
            copy, skip = self._setup_mesh_properties(ob, nwo, supports_bsp, props, region, permutation, mesh_props)
            if skip and not copy:
                return
            if ob.type == 'MESH' and ob.data.shape_keys and asset_type in {AssetType.MODEL, AssetType.SKY, AssetType.ANIMATION, AssetType.CINEMATIC, AssetType.SINGLE_ANIMATION}:
                is_pca = True

        elif is_marker:
            if self.validate_marker_types:
                marker_type = nwo.marker_type or '_connected_geometry_marker_type_model'
                if not utils.type_valid(marker_type, asset_name_lower, game_version):
                    warnings_append(f"{ob.name} has invalid marker type [{marker_type}] for asset [{asset_type}]. Skipped")
                    return
            if self._setup_marker_properties(ob, nwo, props, region) is None:
                return

        return props, region, permutation, mesh_props, copy, is_pca, skip
    
    def _setup_mesh_properties(self, ob: bpy.types.Object, nwo: NWO_ObjectPropertiesGroup, supports_bsp: bool, props: dict, region: str, permutation: str, mesh_props: dict):
        warnings_append = self.warnings.append
        mesh_type = ob.data.nwo.mesh_type
        mesh = ob.data
        data_nwo: NWO_MeshPropertiesGroup = mesh.nwo
        copy = None
        skip = False
        force_collision_only = False
        
        match self.asset_type:
            case AssetType.MODEL | AssetType.MULTI_MODEL:
                match mesh_type:
                    case "_connected_geometry_mesh_type_physics":
                        self.collision_physics_regions_perms[region].add(permutation)
                        if self.project_game == 'reach':
                            from .physics_materials import collect_material
                            mat = collect_material(self.physics_materials, nwo)
                        else:
                            mat = ob.nwo.global_material.strip().replace(' ', "_")
                        if mat:
                            self.global_materials.add(mat)
                            props["bungie_face_global_material"] = mat
                        
                        if nwo.mesh_primitive_type != '_connected_geometry_primitive_type_none':
                            copy = ObjectCopy.PHYSICS
                        elif self.corinth and nwo.mopp_physics and nwo.rigid_body_type == 'HAVOK':
                            props["bungie_mesh_primitive_type"] = "_connected_geometry_primitive_type_mopp"
                            # props["bungie_havok_isshape"] = 1
                    case '_connected_geometry_mesh_type_object_instance':
                        self._setup_instanced_object_props(nwo, props, region)
                        # Corinth does not support object instances
                        if self.corinth:
                            mesh_type = '_connected_geometry_mesh_type_default'
                            self.pretend_object_instances[ob] = region
                            
                    case 'connected_geometry_mesh_type_collision':
                        self.collision_physics_regions_perms[region].add(permutation)
                    case '_connected_geometry_mesh_type_default':
                        self.render_regions_perms[region].add(permutation)
                    
            case AssetType.SCENARIO:
                named_seams = (self.project_game in {'halo3', 'halo3odst'} and any(
                    material is not None and material.name.casefold().startswith('+seam:')
                    for material in mesh.materials))
                if (named_seams and mesh_type in {
                        '_connected_geometry_mesh_type_default',
                        '_connected_geometry_mesh_type_structure'}
                        and all(material is not None and material.name.casefold().startswith('+seam:')
                                for material in mesh.materials)):
                    mesh_type = '_connected_geometry_mesh_type_seam'
                # Foundry stores instances as the default mesh type, so switch them back to poops and structure to default
                match mesh_type:
                    case '_connected_geometry_mesh_type_default' | '_connected_geometry_mesh_type_poop' if self.project_game == 'halo1':
                        props['foundry_halo1_instance'] = True
                        mesh_type = '_connected_geometry_mesh_type_default'
                    case '_connected_geometry_mesh_type_default':
                        mesh_type = '_connected_geometry_mesh_type_poop'
                    case '_connected_geometry_mesh_type_collision':
                        if self.project_game == 'halo1':
                            mesh_type = '_connected_geometry_mesh_type_default'
                            force_collision_only = True
                        elif self.corinth:
                            mesh_type = '_connected_geometry_mesh_type_poop_collision'
                        else:
                            mesh_type = '_connected_geometry_mesh_type_poop'
                            force_collision_only = True
                    case '_connected_geometry_mesh_type_structure':
                        mesh_type = '_connected_geometry_mesh_type_default'
                        seam_material = next((material for material in mesh.materials
                            if material is not None and (material.name == '+seam' or
                                material.name.casefold().startswith('+seam:'))), None)
                        if seam_material is not None:
                            props["bungie_mesh_seam_associated_bsp"] = region
                            if len(mesh.materials) == 1:
                                mesh_type = '_connected_geometry_mesh_type_seam'
                    case '_connected_geometry_mesh_type_weather_polyhedron':
                        if not self.legacy_export:
                            warnings_append(f'{ob.name}: weather polyhedra require Halo 1, Halo 2, Halo 3 or ODST legacy export. Skipping mesh')
                            return None, True
                        # Classic Tool builds these from +weatherpoly faces,
                        # rather than a connected-geometry mesh type.
                        props['foundry_weather_polyhedron'] = True
                        mesh_type = '_connected_geometry_mesh_type_default'

                if self.legacy_export:
                    if (self.project_game in {'halo3', 'halo3odst'}
                            and mesh_type == '_connected_geometry_mesh_type_planar_fog_volume'):
                        warnings_append(f'{ob.name}: Halo 3 and ODST do not support fog sheets. Use atmosphere fog in Sapien. Skipping mesh')
                        return None, True
                    if mesh_type in {
                        '_connected_geometry_mesh_type_poop_rain_blocker',
                        '_connected_geometry_mesh_type_poop_vertical_rain_sheet',
                    }:
                        warnings_append(f'{ob.name}: rain geometry is only supported by Reach. Skipping mesh')
                        return None, True
                    if (self.project_game in {'halo1', 'halo2'}
                            and mesh_type == '_connected_geometry_mesh_type_boundary_surface'):
                        warnings_append(f'{ob.name}: boundary surfaces are not supported by {self.project_game}. Skipping mesh')
                        return None, True
                    if self.project_game == 'halo1' and mesh_type in {
                        '_connected_geometry_mesh_type_seam',
                        '_connected_geometry_mesh_type_water_surface',
                        '_connected_geometry_mesh_type_lightmap_region',
                        '_connected_geometry_mesh_type_cookie_cutter',
                    }:
                        warnings_append(f'{ob.name}: this scenario mesh type is not supported by Halo 1. Skipping mesh')
                        return None, True
                        
                match mesh_type:
                    case '_connected_geometry_mesh_type_poop':
                        self._setup_poop_props(ob, nwo, data_nwo, props, mesh_props)
                    case '_connected_geometry_mesh_type_poop_collision':
                        if self.corinth:
                            self._setup_poop_props(ob, nwo, data_nwo, props, mesh_props)
                    case '_connected_geometry_mesh_type_seam':
                        if props.get("bungie_mesh_seam_associated_bsp") is None:
                            props["bungie_mesh_seam_associated_bsp"] = region
                            if not nwo.seam_back_manual and not named_seams:
                                copy = ObjectCopy.SEAM
                            
                    case "_connected_geometry_mesh_type_portal":
                        if self.project_game in {'halo2', 'halo3', 'halo3odst'}:
                            props["foundry_portal_group_index"] = nwo.portal_group_index
                        props["bungie_mesh_portal_type"] = nwo.portal_type
                        if nwo.portal_ai_deafening:
                            props["bungie_mesh_portal_ai_deafening"] = 1
                        if nwo.portal_blocks_sounds:
                            props["bungie_mesh_portal_blocks_sound"] = 1
                        if nwo.portal_is_door:
                            props["bungie_mesh_portal_is_door"] = 1
                            
                    case "_connected_geometry_mesh_type_water_surface":
                        # H2 uses one BSP water definition and +media geometry;
                        # saved H3+ surface/physics choices do not apply to it.
                        match 'SURFACE' if self.project_game == 'halo2' else nwo.water_type:
                            case 'BOTH':
                                copy = ObjectCopy.WATER_PHYSICS
                            case 'PHYSICS':
                                # Keep physics separate even when this is the
                                # first object using a shared water mesh.
                                copy = ObjectCopy.WATER_PHYSICS
                                skip = True
                                
                    case "_connected_geometry_mesh_type_poop_vertical_rain_sheet" | "_connected_geometry_mesh_type_poop_rain_blocker":
                        mesh_props["bungie_face_mode"] = FaceMode.render_only.value
                        
                    case "_connected_geometry_mesh_type_planar_fog_volume":
                        if not self.legacy_export:
                            props["bungie_mesh_fog_appearance_tag"] = utils.relative_path(nwo.fog_appearance_tag)
                            props["bungie_mesh_fog_volume_depth"] = nwo.fog_volume_depth
                        
                    case "_connected_geometry_mesh_type_lightmap_region": # Never written to granny
                        if self.project_game in {'halo3', 'halo3odst'}:
                            ob.lightmap_region_triangles = capture_lightmap_region(ob)
                        self.lightmap_regions[ob] = region
                        return copy, True
                        
                    case "_connected_geometry_mesh_type_boundary_surface":
                        match data_nwo.boundary_surface_type:
                            case 'SOFT_CEILING':
                                props["bungie_mesh_boundary_surface_type"] = BoundarySurfaceType.soft_ceiling.value
                            case 'SOFT_KILL':
                                props["bungie_mesh_boundary_surface_type"] = BoundarySurfaceType.soft_kill.value
                            case 'SLIP_SURFACE':
                                props["bungie_mesh_boundary_surface_type"] = BoundarySurfaceType.slip_surface.value
                            case _:
                                return copy, True
                            
                        props["bungie_mesh_boundary_surface_name"] = utils.dot_partition(ob.name)
                        
                    case "_connected_geometry_mesh_type_obb_volume":
                        match data_nwo.obb_volume_type:
                            case 'LIGHTMAP_EXCLUSION':
                                props["bungie_mesh_obb_type"] = MeshObbVolumeType.lightmapexclusionvolume.value
                            case 'STREAMING_VOLUME':
                                props["bungie_mesh_obb_type"] = MeshObbVolumeType.streamingvolume.value
                            case _:
                                return copy, True
                            
                    case "_connected_geometry_mesh_type_default":
                        if self.corinth:
                            mesh_props["bungie_face_type"] = FaceType.sky.value
                            if nwo.proxy_instance:
                                copy = ObjectCopy.INSTANCE

            case AssetType.DECORATOR_SET:
                mesh_type = '_connected_geometry_mesh_type_decorator'
                lod = decorator_int(ob)
                self.lods.add(lod)
                props["bungie_mesh_decorator_lod"] = lod
                    
            case AssetType.PREFAB | AssetType.MULTI_PREFAB:
                if self.is_prefab_donor:
                    # Like a scenario, pre-Corinth collision-only objects are
                    # instances with collision faces, not standalone proxies.
                    force_collision_only = mesh_type == '_connected_geometry_mesh_type_collision'
                    mesh_type = '_connected_geometry_mesh_type_poop'
                elif mesh_type == '_connected_geometry_mesh_type_collision':
                    mesh_type = '_connected_geometry_mesh_type_poop_collision'
                else:
                    mesh_type = '_connected_geometry_mesh_type_poop'
                self._setup_poop_props(ob, nwo, data_nwo, props, mesh_props)
                
            case _:
                mesh_type = '_connected_geometry_mesh_type_default'


        if mesh_type == '_connected_geometry_mesh_type_structure':
            mesh_type = '_connected_geometry_mesh_type_default'
        
        tmp_mesh_props = self.processed_meshes.get(ob.data)
        if tmp_mesh_props is None:
            self._setup_mesh_level_props(ob, region, mesh_props, MeshType[mesh_type[30:]].value, props)
            self.processed_meshes[ob.data] = mesh_props
        else:
            mesh_props.update(tmp_mesh_props)

        if force_collision_only and mesh_props.get("bungie_face_mode") != FaceMode.sphere_collision_only.value:
            mesh_props["bungie_face_mode"] = FaceMode.collision_only.value

        return copy, skip
    
    def _setup_water_physics_props(self, nwo: NWO_ObjectPropertiesGroup, props: dict):
        if self.project_game in {'halo3', 'halo3odst'}:
            props['foundry_water_direction'] = tuple(nwo.water_volume_direction)
            props['foundry_water_angle'] = nwo.water_volume_angle
        props["bungie_mesh_water_volume_depth"] = nwo.water_volume_depth * WU_SCALAR
        props["bungie_mesh_water_volume_flow_direction"] = degrees(nwo.water_volume_flow_direction)
        props["bungie_mesh_water_volume_flow_velocity"] = nwo.water_volume_flow_velocity
        props["bungie_mesh_water_volume_fog_murkiness"] = nwo.water_volume_fog_murkiness
        if self.corinth:
            props["bungie_mesh_water_volume_fog_color"] = utils.color_rgba(nwo.water_volume_fog_color)
        else:
            props["bungie_mesh_water_volume_fog_color"] = utils.color_argb(nwo.water_volume_fog_color)
    
    def _setup_instanced_object_props(self, nwo: NWO_ObjectPropertiesGroup, props: dict, region: str):
        props["bungie_marker_all_regions"] = int(not nwo.marker_uses_regions)
        if nwo.marker_uses_regions:
            props["bungie_marker_region"] = region
            m_perms = nwo.marker_permutations
            if m_perms:
                m_perm_set = set()
                for perm in m_perms:
                    m_perm_set.add(perm.name)
                m_perm_json_value = f'''#({', '.join('"' + p + '"' for p in m_perm_set)})'''
                if nwo.marker_permutation_type == "exclude":
                    props["bungie_marker_exclude_from_permutations"] = m_perm_json_value
                else:
                    props["bungie_marker_include_in_permutations"] = m_perm_json_value
    
    def _setup_poop_props(self, ob: bpy.types.Object, nwo: NWO_ObjectPropertiesGroup, data_nwo: NWO_MeshPropertiesGroup, props: dict, mesh_props: dict):
        if data_nwo.mesh_type == '_connected_geometry_mesh_type_collision':
            props["bungie_mesh_poop_pathfinding"] = PoopInstancePathfindingPolicy[nwo.poop_pathfinding].value
            if self.corinth:
                props["bungie_mesh_poop_collision_type"] = PoopCollisionType[nwo.poop_collision_type].value
            else:
                self.poop_obs[ob.data].append(False)
            return

        props["bungie_mesh_poop_lighting"] = instance_lighting_policy(
            ob, nwo.poop_lighting, game=self.project_game, legacy_export=self.legacy_export,
            world_unit_scale=self.halo_transform_scale)
        props["bungie_mesh_poop_pathfinding"] = PoopInstancePathfindingPolicy[nwo.poop_pathfinding].value
        if self.corinth:
            props["bungie_mesh_poop_collision_type"] = PoopCollisionType[nwo.poop_collision_type].value
        if self.project_game in {'halo3', 'halo3odst'}:
            props["bungie_mesh_poop_fade_pixels_start"] = nwo.poop_fade_pixels_start
            props["bungie_mesh_poop_fade_pixels_end"] = nwo.poop_fade_pixels_end
        if not self.legacy_export:
            if self.export_settings.force_imposter_policy_never:
                props["bungie_mesh_poop_imposter_policy"] = PoopInstanceImposterPolicy.never.value
                # props["bungie_mesh_poop_imposter_transition_distance"] = 999999
            else:
                imposter_policy = PoopInstanceImposterPolicy[nwo.poop_imposter_policy]
                props["bungie_mesh_poop_imposter_policy"] = imposter_policy.value
                if imposter_policy != PoopInstanceImposterPolicy.never:
                    if not nwo.poop_imposter_transition_distance_auto:
                        props["bungie_mesh_poop_imposter_transition_distance"] = nwo.poop_imposter_transition_distance * WU_SCALAR
                    if self.corinth:
                        props["bungie_mesh_poop_imposter_brightness"] = nwo.poop_imposter_brightness

        poop_render_only = False
        if nwo.poop_render_only:
            if self.corinth:
                props["bungie_mesh_poop_collision_type"] = PoopCollisionType.none.value
            else:
                poop_render_only = True
                props["bungie_mesh_poop_is_render_only"] = 1
                
        if not self.corinth:
            self.poop_obs[ob.data].append(poop_render_only)
                
        if nwo.poop_chops_portals:
            props["bungie_mesh_poop_chops_portals"] = 1
        if nwo.poop_does_not_block_aoe:
            props["bungie_mesh_poop_does_not_block_aoe"] = 1
        if nwo.poop_excluded_from_lightprobe:
            props["bungie_mesh_poop_excluded_from_lightprobes"] = 1
            
        if nwo.poop_decal_spacing:
            props["bungie_mesh_poop_decal_spacing"] = 1 
        # if data_nwo.precise_position:
        #     props["bungie_mesh_poop_precise_geometry"] = 1

        if self.corinth:
            props["bungie_mesh_poop_lightmap_resolution_scale"] = nwo.poop_lightmap_resolution_scale
            props["bungie_mesh_poop_streamingpriority"] = nwo.poop_streaming_priority
            props["bungie_mesh_poop_cinema_only"] = int(nwo.poop_cinematic_properties == '_connected_geometry_poop_cinema_only')
            props["bungie_mesh_poop_exclude_from_cinema"] = int(nwo.poop_cinematic_properties == '_connected_geometry_poop_cinema_exclude')
            if nwo.poop_remove_from_shadow_geometry:
                props["bungie_mesh_poop_remove_from_shadow_geometry"] = 1
            if nwo.poop_disallow_lighting_samples:
                props["bungie_mesh_poop_disallow_object_lighting_samples"] = 1
        
    def _marker_region_permutations(self):
        if not hasattr(self, '_marker_permutation_context'):
            from .marker_scopes import region_permutations
            destination = self.tags_dir / self.asset_path_relative / (self.asset_name + '.render_model')
            self._marker_permutation_context = region_permutations(
                self.tags_dir, self.scene_settings.template_render_model, destination)
        return self._marker_permutation_context

    def _setup_marker_properties(self, ob: bpy.types.Object, nwo: NWO_ObjectPropertiesGroup, props: dict, region: str):
        marker_type = nwo.marker_type
        props["bungie_marker_type"] = marker_type
        props["bungie_marker_model_group"] = nwo.marker_model_group
        if self.is_model:
            props["bungie_marker_all_regions"] = int(not nwo.marker_uses_regions)
            if nwo.marker_uses_regions:
                props["bungie_marker_region"] = region
                m_perms = nwo.marker_permutations
                mode, names = nwo.marker_permutation_type, {p.name for p in m_perms}
                if (self.project_game == 'reach' and self.asset_type in {AssetType.MODEL, AssetType.SKY}
                        and mode == 'exclude'):
                    from .marker_scopes import effective_scope
                    mode, names = effective_scope(mode, names, self._marker_region_permutations().get(region))
                if names:
                    m_perm_json_value = f'''#({', '.join('"' + p + '"' for p in sorted(names))})'''
                    if mode == "exclude":
                        props["bungie_marker_exclude_from_permutations"] = m_perm_json_value
                    else:
                        props["bungie_marker_include_in_permutations"] = m_perm_json_value
                        
            if marker_type == "_connected_geometry_marker_type_hint":
                if self.corinth:
                    scale = ob.matrix_world.to_scale()
                    max_abs_scale = max(abs(scale.x), abs(scale.y), abs(scale.z))
                    props["bungie_marker_hint_length"] = ob.empty_display_size * 2 * max_abs_scale * self.to_maya_scale

                        
            elif marker_type == "_connected_geometry_marker_type_pathfinding_sphere":
                props["bungie_mesh_primitive_sphere_radius"] = self.get_marker_sphere_size(ob)
                props["bungie_marker_pathfinding_sphere_vehicle_only"] = int(nwo.marker_pathfinding_sphere_vehicle)
                props["bungie_marker_pathfinding_sphere_remains_when_open"] = int(nwo.pathfinding_sphere_remains_when_open)
                props["bungie_marker_pathfinding_sphere_with_sectors"] = int(nwo.pathfinding_sphere_with_sectors)
                
            elif marker_type == "_connected_geometry_marker_type_physics_constraint":
                props["bungie_marker_type"] = nwo.physics_constraint_type
                parent, parent_bone = constraint_parent(nwo)
                if parent is not None:
                    props["bungie_physics_constraint_parent"] = (
                        parent_bone if parent.type == "ARMATURE" else parent.parent_bone
                    )
                child, child_bone = constraint_child(nwo)
                # Reach Tool writes node B = -1 when the child attribute is absent.
                # Only omit it for a deliberate external binding.
                if nwo.physics_constraint_child_is_world:
                    if not props.get("bungie_physics_constraint_parent") and (parent is None or not self.corinth):
                        raise ExportCancelled(f'{ob.name}: a world constraint requires a parent bone')
                else:
                    if child is not None and (child.type != "ARMATURE" or child_bone):
                        props["bungie_physics_constraint_child"] = (
                            child_bone if child.type == "ARMATURE" else child.parent_bone
                        )
                    if not props.get("bungie_physics_constraint_child") and not self.legacy_export and not self.corinth:
                        raise ExportCancelled(f'{ob.name}: choose a physics constraint child bone or World / External')
                props["bungie_physics_constraint_use_limits"] = int(
                    nwo.physics_constraint_uses_limits
                )
                if nwo.physics_constraint_uses_limits:
                    if nwo.physics_constraint_type == "_connected_geometry_marker_type_physics_hinge_constraint":
                        props["bungie_physics_constraint_hinge_min"] = degrees(nwo.hinge_constraint_minimum)
                        props["bungie_physics_constraint_hinge_max"] = degrees(nwo.hinge_constraint_maximum)
                    else:
                        if self.legacy_export:
                            props["bungie_physics_constraint_cone_min"] = degrees(nwo.cone_angle_minimum)
                        props["bungie_physics_constraint_cone_angle"] = degrees(nwo.cone_angle)
                        props["bungie_physics_constraint_plane_min"] = degrees(nwo.plane_constraint_minimum)
                        props["bungie_physics_constraint_plane_max"] = degrees(nwo.plane_constraint_maximum)
                        props["bungie_physics_constraint_twist_start"] = degrees(nwo.twist_constraint_start)
                        props["bungie_physics_constraint_twist_end"] = degrees(nwo.twist_constraint_end)
                
            elif marker_type == "_connected_geometry_marker_type_target":
                props["bungie_mesh_primitive_sphere_radius"] = self.get_marker_sphere_size(ob)
                
            elif marker_type == "_connected_geometry_marker_type_effects":
                props["bungie_marker_type"] = "_connected_geometry_marker_type_model"
                if not nwo.marker_model_group.startswith("fx_"):
                    ob.name = "fx_" + ob.name
                    
            elif marker_type == "_connected_geometry_marker_type_garbage":
                if not self.corinth:
                    props["bungie_marker_type"] = "_connected_geometry_marker_type_model"
                props["bungie_marker_velocity"] = utils.vector(nwo.marker_velocity)
        
        elif self.asset_type in {AssetType.SCENARIO, AssetType.PREFAB, AssetType.MULTI_PREFAB}:
            if marker_type in {'_connected_geometry_marker_type_scenario_object', '_connected_geometry_marker_type_cubemap'}:
                return
            if marker_type == '_connected_geometry_marker_type_decal':
                self.decals.append(ob)
                return
            if marker_type == '_connected_geometry_marker_type_decorator':
                self.decorators.append(ob)
                return
            if marker_type in {'_connected_geometry_marker_type_player_start', '_connected_geometry_marker_type_cutscene_flag'}:
                self.scenario_markers.append(ob)
                return
            if marker_type == "_connected_geometry_marker_type_game_instance":
                if (self.project_game in PREFAB_GAMES
                        and nwo.marker_game_instance_tag_name.strip().lower().endswith('.prefab')):
                    if self.is_prefab_donor:
                        raise ExportCancelled(f'{ob.name}: nested prefabs are unsupported')
                    # Applied to compiled structure in postprocess_tags, never as an ASS/GR2 object.
                    return
                ob.name = unique_game_instance_name(ob.name, self.used_game_object_names)
                props["bungie_object_ID"] = game_instance_guid(ob.name)
                tag_name = nwo.marker_game_instance_tag_name.lower()
                props["bungie_marker_game_instance_tag_name"] = tag_name
                
                if Path(tag_name.strip()).suffix in {'.decal', '.decal_system', '.decorator_set', '.detail_object_collection'}:
                    self.warnings.append(f'{ob.name}: use a Decal or Decorator marker for {tag_name}')
                    return
                
                if self.corinth and tag_name.endswith(
                    ".prefab"
                ):
                    props["bungie_marker_type"] = "_connected_geometry_marker_type_prefab"
                    if nwo.prefab_pathfinding != "no_override":
                        props["bungie_mesh_poop_pathfinding"] = nwo.prefab_pathfinding
                    if int(nwo.prefab_lightmap_res) > 0:
                        props["bungie_mesh_poop_lightmap_resolution_scale"] = nwo.prefab_lightmap_res
                    if nwo.prefab_lighting != "no_override":
                        props["bungie_mesh_poop_lighting"] = nwo.prefab_lighting
                    if nwo.prefab_imposter_policy != "no_override":
                        props["bungie_mesh_poop_imposter_policy"] = nwo.prefab_imposter_policy
                        if nwo.prefab_imposter_policy != "never":
                            if nwo.prefab_imposter_brightness > 0:
                                props["bungie_mesh_poop_imposter_brightness"] = nwo.prefab_imposter_brightness
                            if not nwo.prefab_imposter_transition_distance_auto:
                                props["bungie_mesh_poop_imposter_transition_distance"] = nwo.prefab_imposter_transition_distance * WU_SCALAR
                                
                    if nwo.prefab_streaming_priority != "no_override":
                        props["bungie_mesh_poop_streamingpriority"] = nwo.prefab_streaming_priority
                    
                    if nwo.prefab_cinematic_properties == '_connected_geometry_poop_cinema_only':
                        props["bungie_mesh_poop_cinema_only"] = 1
                    elif nwo.prefab_cinematic_properties == '_connected_geometry_poop_cinema_exclude':
                        props["bungie_mesh_poop_exclude_from_cinema"] = 1
                        
                    if nwo.prefab_render_only:
                        props["bungie_mesh_poop_is_render_only"] = 1
                    if nwo.prefab_does_not_block_aoe:
                        props["bungie_mesh_poop_does_not_block_aoe"] = 1
                    if nwo.prefab_excluded_from_lightprobe:
                        props["bungie_mesh_poop_excluded_from_lightprobes"] = 1
                    if nwo.prefab_decal_spacing:
                        props["bungie_mesh_poop_decal_spacing"] = 1
                    if nwo.prefab_remove_from_shadow_geometry:
                        props["bungie_mesh_poop_remove_from_shadow_geometry"] = 1
                    if nwo.prefab_disallow_lighting_samples:
                        props["bungie_mesh_poop_disallow_object_lighting_samples"] = 1       
                        
                elif (
                    self.corinth
                    and tag_name.endswith(
                        ".cheap_light"
                    )
                ):
                    props["bungie_marker_type"] = "_connected_geometry_marker_type_cheap_light"
                elif (
                    self.corinth
                    and tag_name.endswith(".light")
                ):
                    props["bungie_marker_type"] = "_connected_geometry_marker_type_light"
                elif (
                    self.corinth
                    and tag_name.endswith(".leaf")
                ):
                    props["bungie_marker_type"] = "_connected_geometry_marker_type_falling_leaf"
                else:
                    props["bungie_marker_game_instance_variant_name"] = nwo.marker_game_instance_tag_variant_name
                    if self.corinth:
                        props["bungie_marker_always_run_scripts"] = int(nwo.marker_always_run_scripts)
            
            elif (marker_type == "_connected_geometry_marker_type_airprobe"
                  and self.asset_type == AssetType.SCENARIO and utils.supports_game_feature('airprobes')):
                self.airprobes[ob] = ob.name
                return
                
            elif marker_type == "_connected_geometry_marker_type_envfx":
                props["bungie_marker_looping_effect"] = nwo.marker_looping_effect
                
            elif marker_type == "_connected_geometry_marker_type_lightCone":
                props["bungie_marker_light_tag"] = nwo.marker_light_cone_tag
                color = nwo.marker_light_cone_color
                props["bungie_marker_light_color"] = utils.color_3p(color)
                props["bungie_marker_light_cone_width"] = nwo.marker_light_cone_width
                props["bungie_marker_light_cone_length"] = nwo.marker_light_cone_length
                props["bungie_marker_light_color_alpha"] = color[3]
                props["bungie_marker_light_cone_intensity"] = nwo.marker_light_cone_intensity
                props["bungie_marker_light_cone_curve"] = nwo.marker_light_cone_curve
                
        return True
    
    def _setup_mesh_level_props(self, ob: bpy.types.Object, region: str, mesh_props: dict, mesh_type_value: int, props: dict):
        mesh = ob.data
        data_nwo: NWO_MeshPropertiesGroup = mesh.nwo
        water_surface = mesh_type_value == MeshType.water_surface.value
        bsp_collision = (self.asset_type.supports_bsp
                         and data_nwo.mesh_type == '_connected_geometry_mesh_type_collision')
        face_props = []
        is_mesh = ob.type == 'MESH'
        region_face_level = False
        precise_face_level = False
        precise_face_prop = False
        precise = (self.project_game != 'halo1' and self.asset_type in {AssetType.MODEL, AssetType.MULTI_MODEL}
                   and self.export_settings.auto_precise)
        skip_mesh_face_props = False
        face_count = 0
        mesh_prop_counts = {}
        face_sides_props = []
        face_sides_props_full = []
        
        materials_with_props = [mat for mat in mesh.materials if mat is not None and mat.nwo.material_props and mat.nwo.material_props_allowed]
        
        if len(materials_with_props) == len(mesh.materials) == 1:
            # only one material with a prop, easy to handle
            mat_props = materials_with_props[0].nwo.material_props
            face_props.extend(mat_props)
            for p in mat_props:
                if p.type in ('face_sides', 'transparent'):
                    face_sides_props_full.append(p)
        elif materials_with_props:
            skip_mesh_face_props = True
            precise_face_level = (any(prop.type == 'precise_position' for prop in data_nwo.face_props)
                                  or any(prop.type == 'precise_position' for mat in materials_with_props
                                         for prop in mat.nwo.material_props))
        
        if is_mesh and mesh.nwo.face_props:
            if utils.face_attributes.has_legacy(mesh):
                if not mesh.is_editable:
                    source = bpy.path.basename(mesh.library.filepath) if mesh.library else 'its source file'
                    raise ExportCancelled(f'Mesh [{mesh.name}] uses legacy face attributes and is linked from {source}. '
                                          f'Open {source} and use Convert Legacy Attributes, then export again')
                try:
                    utils.face_attributes.convert(mesh)
                except ValueError as error:
                    raise ExportCancelled(f'Mesh [{mesh.name}]: could not convert face attributes: {error}') from error
                # Temporary export copies and modifiers must see the new channels
                # immediately, including copies made during property mapping.
                self.context.view_layer.update()
            mesh_prop_counts = {prop.as_pointer(): utils.face_attributes.count(mesh, prop)
                                for prop in mesh.nwo.face_props}
            face_count = len(mesh.polygons)
            if not skip_mesh_face_props:
                face_props.extend(data_nwo.face_props)
        
        for prop in face_props:
            if water_surface and prop.type not in WATER_SURFACE_FACE_PROPS:
                continue
            mode = export_face_mode(prop, self.project_game)
            if not face_prop_game_supported(prop.type, self.project_game, mode):
                continue
            if bsp_collision and prop.type == 'face_mode' and prop.face_mode not in {'collision_only', 'sphere_collision_only'}:
                continue
            if prop.type in ('face_sides', 'transparent'):
                face_sides_props.append(prop)
            elif prop.type == 'global_material' and self.asset_type.supports_global_materials:
                mat = prop.global_material.strip().replace(' ', "_")
                if mat:
                    self.global_materials.add(mat)
            if is_mesh and mesh_prop_counts.get(prop.as_pointer(), prop.face_count) != face_count:
                if prop.type == 'region' and prop.region != region:
                    region_face_level = True
                elif prop.type == 'precise_position':
                    precise_face_level = True
                continue
            # If the face count matches the total faces on the mesh
            # material props complicate things, skip 
            
            match prop.type:
                        
                case 'face_mode':
                    face_mode = FaceMode[mode]
                    
                    if self.corinth:
                        if face_mode == FaceMode.breakable:
                            face_mode = FaceMode.normal
                        elif mesh.nwo.mesh_type == '_connected_geometry_mesh_type_default' and utils.test_face_prop_all(mesh, 'Collision Only'):
                            mesh_type_value = MeshType.poop_collision.value
                        elif face_mode == FaceMode.lightmap_only:
                            mesh_props["bungie_mesh_poop_collision_type"] = PoopCollisionType.none.value
                            mesh_props["material_override"] = r'levels\shared\shaders\simple\invis.material'
                            
                        if mesh_type_value == MeshType.poop.value:
                            if face_mode == FaceMode.collision_only or face_mode == FaceMode.sphere_collision_only:
                                mesh_type_value = MeshType.poop_collision.value
                            
                    mesh_props["bungie_face_mode"] = face_mode.value
                case 'face_sides':
                    face_sides_props_full.append(prop)
                case 'transparent':
                    face_sides_props_full.append(prop)
                case 'region':
                    region = prop.region
                    if region not in self.regions_set:
                        self.warnings.append(f"Object [{ob.name}] has {self.reg_name} [{region}] on a face property index which is not present in the {self.reg_name}s table. Setting {self.reg_name} to: {self.default_region}")
                        region = self.default_region
                    
                case 'draw_distance':
                    mesh_props["bungie_face_draw_distance"] = FaceDrawDistance[prop.draw_distance].value
                    
                case 'global_material':
                    if self.asset_type.supports_global_materials and prop.global_material.strip():
                        mat = prop.global_material.strip().replace(' ', "_")
                        if mat:
                            if self.corinth and mesh_type_value in {MeshType.poop.value, MeshType.poop_collision.value}:
                                mesh_props["bungie_mesh_global_material"] = mat
                                mesh_props["bungie_mesh_poop_collision_override_global_material"] = 1
                            else:
                                mesh_props["bungie_face_global_material"] = mat
                case 'ladder':
                    mesh_props["bungie_ladder"] = int(prop.ladder)
                case 'slip_surface':
                    mesh_props["bungie_slip_surface"] = int(prop.slip_surface)
                case 'decal_offset':
                    mesh_props["bungie_decal_offset"] = int(prop.decal_offset)
                case 'no_shadow':
                    mesh_props["bungie_no_shadow"] = int(prop.no_shadow)
                case 'precise_position':
                    precise_face_prop = True
                    precise = prop.precise_position
                
                case 'uncompressed':
                    mesh_props["bungie_mesh_use_uncompressed_verts"] = int(prop.uncompressed)
                case 'additional_compression':
                    mesh_props["bungie_mesh_additional_compression"] = AdditionalCompression[prop.additional_compression].value
                    
                case 'no_lightmap':
                    mesh_props["bungie_no_lightmap"] = int(prop.no_lightmap)
                    
                case 'no_pvs':
                    mesh_props["bungie_invisible_to_pvs"] = int(prop.no_pvs)
                    
                case 'mesh_tessellation_density':
                    mesh_props["bungie_mesh_tessellation_density"] = MeshTessellationDensity[prop.mesh_tessellation_density].value
                
                case 'lightmap_resolution_scale':
                    mesh_props["bungie_lightmap_resolution_scale"] = (prop.lightmap_resolution_scale_legacy
                        if self.legacy_export else int(prop.lightmap_resolution_scale))
                case 'lightmap_ignore_default_resolution_scale':
                    mesh_props["bungie_lightmap_ignore_default_resolution_scale"] = int(prop.lightmap_ignore_default_resolution_scale)
                case 'lightmap_photon_fidelity':
                    mesh_props['foundry_lightmap_photon_fidelity'] = prop.lightmap_photon_fidelity
                case 'lightmap_chart_group':
                    mesh_props["bungie_lightmap_chart_group"] = prop.lightmap_chart_group
                case 'lightmap_type':
                    mesh_props["bungie_lightmap_type"] = LightmapType[prop.lightmap_type].value
                case 'lightmap_additive_transparency':
                    mesh_props["bungie_lightmap_additive_transparency"] = utils.color_3p_int(prop.lightmap_additive_transparency)
                case 'lightmap_transparency_override':
                    mesh_props["bungie_lightmap_transparency_override"] = int(prop.lightmap_transparency_override)
                case 'lightmap_analytical_bounce_modifier':
                    mesh_props["bungie_lightmap_analytical_bounce_modifier"] = prop.lightmap_analytical_bounce_modifier
                case 'lightmap_general_bounce_modifier':
                    mesh_props["bungie_lightmap_general_bounce_modifier"] = prop.lightmap_general_bounce_modifier
                case 'lightmap_translucency_tint_color':
                    mesh_props["bungie_lightmap_translucency_tint_color"] = utils.color_3p_int(prop.lightmap_translucency_tint_color)
                case 'lightmap_lighting_from_both_sides':
                    mesh_props["bungie_lightmap_lighting_from_both_sides"] = int(prop.lightmap_lighting_from_both_sides)
                case 'emissive':
                    if self.project_game == 'halo2':
                        # Resolve material defaults and face scale overrides together.
                        mesh_props['foundry_lighting_emissive_half_life'] = prop.material_lighting_emissive_half_life * self.to_halo_scale
                        continue
                    if self.project_game in {'halo3', 'halo3odst'}:
                        mesh_props.update(utils.legacy_emissive_export_properties(prop, self.project_game, self.to_halo_scale))
                        continue
                    if prop.material_lighting_emissive_power <= 0:
                        mesh_props["bungie_lighting_emissive_power"] = 0.0
                    else:
                        color, power = utils.get_light_final_color_and_intensity(prop.material_lighting_emissive_color, prop.material_lighting_emissive_power, True, True)
                        falloff, cutoff = utils.emissive_export_attenuation(prop, power, self.project_game)
                        mesh_props["bungie_lighting_emissive_power"] = power
                        mesh_props["bungie_lighting_emissive_color"] = color
                        mesh_props["bungie_lighting_emissive_per_unit"] = int(prop.material_lighting_emissive_per_unit)
                        mesh_props["bungie_lighting_emissive_quality"] = prop.material_lighting_emissive_quality
                        mesh_props["bungie_lighting_use_shader_gel"] = int(prop.material_lighting_use_shader_gel)
                        mesh_props["bungie_lighting_bounce_ratio"] = prop.material_lighting_bounce_ratio
                        mesh_props["bungie_lighting_attenuation_enabled"] = 1
                        mesh_props["bungie_lighting_attenuation_cutoff"] = cutoff * self.atten_scalar * WU_SCALAR
                        mesh_props["bungie_lighting_attenuation_falloff"] = falloff * self.atten_scalar * WU_SCALAR
                        mesh_props["bungie_lighting_emissive_focus"] = 1 - degrees(prop.material_lighting_emissive_focus) / 180
        
        if face_sides_props_full and len(face_sides_props) == len(face_sides_props_full):
            side_value = "one_sided"
            transparent_value = ""
            
            for prop in face_sides_props_full:
                if prop.type == 'face_sides':
                    if prop.two_sided:
                        if self.corinth:
                            side_value = prop.face_sides_type
                        else:
                            side_value = "two_sided"
                elif prop.transparent:
                    transparent_value = "_transparent"
                    
                    
            mesh_props["bungie_face_sides"] = FaceSides[f"{side_value}{transparent_value}"].value
        
        if mesh.materials:
            sky_materials = []
            sky_indices = set()
            seamsealer_materials = []
            seam_materials = []
            materials_count = len(mesh.materials)
            for material in mesh.materials:
                if material is not None:
                    if material.name.startswith("+sky"):
                        sky_materials.append(material)
                        if len(material.name) > 4 and material.name[4].isdigit():
                            sky_index = utils.get_sky_perm(material)
                            sky_indices.add(sky_index)
                        elif self.project_game == 'reach':
                            sky_indices.add(None)
                    elif material.name.startswith("+seamsealer"):
                        seamsealer_materials.append(material)
                    elif material.name.startswith("+seam"):
                        seam_materials.append(material)
                    
            if materials_count == len(sky_materials):
                mesh_props["bungie_face_type"] = FaceType.sky.value
                if len(sky_indices) == 1 and None not in sky_indices:
                    mesh_props["bungie_sky_permutation_index"] = next(iter(sky_indices))
                    
            elif materials_count == len(seamsealer_materials):
                mesh_props["bungie_face_type"] = FaceType.seam_sealer.value
            elif materials_count == len(seam_materials):
                mesh_props["bungie_mesh_type"] = MeshType.seam.value
 
                        
        if self.asset_type.supports_regions and not region_face_level:
            mesh_props["bungie_face_region"] = region
            
        if not precise_face_level:
            if precise or precise_face_prop:
                mesh_props["bungie_precise_position"] = int(precise)
                
        mesh_props["bungie_mesh_type"] = mesh_type_value
         
    def set_template_node_order(self):
        nodes = []
        if self.asset_type not in {AssetType.MODEL, AssetType.ANIMATION, AssetType.CINEMATIC, AssetType.SINGLE_ANIMATION}:
            return
        from ..tags.imported_templates import native_node_order_source
        node_order_source = native_node_order_source(self.scene_settings, self.main_armature, self.project_game)
        if self.asset_type == AssetType.MODEL:
            if self.scene_settings.template_model_animation_graph and Path(self.tags_dir, utils.relative_path(self.scene_settings.template_model_animation_graph)).exists():
                with AnimationGraphTag(path=self.scene_settings.template_model_animation_graph) as animation:
                    nodes = animation.get_nodes()
            elif self.scene_settings.template_render_model and Path(self.tags_dir, utils.relative_path(self.scene_settings.template_render_model)).exists():
                with RenderModelMetadataTag(path=self.scene_settings.template_render_model) as render_model:
                    nodes = render_model.get_nodes()
            elif node_order_source and Path(self.tags_dir, utils.relative_path(node_order_source)).is_file():
                with RenderModelMetadataTag(path=node_order_source) as render_model:
                    nodes = render_model.get_nodes()
                
        elif self.asset_type == AssetType.CINEMATIC:
            pca_meshes = defaultdict(list)
            for ob in self.ob_halo_data:
                if getattr(ob, 'for_pca', False):
                    pca_meshes[ob.parent].append(ob)
            for actor in self.cinematic_actors:
                if not actor.original_tag.strip():
                    actor.node_order = {bone.name: index for index, bone in enumerate(
                        bone for bone in actor.ob.data.bones
                        if bone.use_deform and bone.name != actor.ob.nwo.biped_controller_bone)}
                    continue
                path = Path(self.tags_dir, utils.relative_path(actor.original_tag))
                if path.exists() and path.is_file() and path.is_absolute():
                    with ObjectTag(path=path) as cinematic_object:
                        if self.project_game == 'halo1':
                            render_path, _, _, _ = cinematic_object.get_halo1_model_paths()
                            if not render_path or not Path(render_path).is_file():
                                self.warnings.append(f'{path} has no valid render model')
                                continue
                            with RenderModelMetadataTag(path=render_path) as render_model:
                                actor.render_model = render_model.tag_path.RelativePathWithExtension
                                actor.node_order = {v: i for i, v in enumerate(render_model.get_nodes())}
                            continue
                        model_path = cinematic_object.get_model_tag_path()
                        if model_path is None:
                            continue
                        if not Path(self.tags_dir, model_path).exists():
                            self.warnings.append(f"{model_path} does not exist in tag: {path}")
                            continue
                        with ModelTag(path=model_path) as model:
                            render_path = model.reference_render_model.Path
                            if render_path is None:
                                self.warnings.append(f"{model_path} has no render model")
                                continue
                            if not Path(render_path.Filename).exists():
                                self.warnings.append(f"{render_path.RelativePathWithExtension} does not exist")
                                continue
                            with RenderModelMetadataTag(path=render_path.RelativePathWithExtension) as render_model:
                                actor.render_model = render_model.tag_path.RelativePath
                                cin_nodes = render_model.get_nodes()
                                if cin_nodes:
                                    actor.node_order = {v: i for i, v in enumerate(cin_nodes)}
                                if pca_meshes.get(actor.ob):
                                    bind_cinematic_pca_meshes(render_model, pca_meshes[actor.ob])
                else:
                    self.warnings.append(f"Tag path for cinematic actor [{actor.name}] cannot be found: {path}")
                        
        elif (self.asset_type == AssetType.ANIMATION and self.project_game == 'reach'
              and self.scene_settings.asset_animation_type == 'first_person'):
            # Reach samples pose overlays using the input graph's usage indices
            # before remapping them. The weapon render model omits the arm nodes.
            graph_path = self.tags_dir / self.asset_path_relative / f'{self.asset_name}.model_animation_graph'
            if not graph_path.is_file() and self.scene_settings.template_model_animation_graph:
                graph_path = self.tags_dir / utils.relative_path(self.scene_settings.template_model_animation_graph)
            if graph_path.is_file():
                with AnimationGraphTag(path=graph_path) as animation:
                    nodes = animation.get_nodes()

        if (not nodes and self.asset_type in {AssetType.SKY, AssetType.ANIMATION} and node_order_source
                and Path(self.tags_dir, utils.relative_path(node_order_source)).is_file()):
            with RenderModelMetadataTag(path=node_order_source) as render_model:
                nodes = render_model.get_nodes()
                    
        if nodes:
            self.virtual_scene.template_node_order = {v: i for i, v in enumerate(nodes)}
                    
                    
    @contextmanager
    def cinematic_pca_reference_pose(self):
        if self.asset_type != AssetType.CINEMATIC or not self.corinth:
            yield
            return

        meshes = [ob for ob in self.ob_halo_data if getattr(ob, 'for_pca', False)]
        keys = {key for ob in meshes
                for key in ob.data.shape_keys.key_blocks[1:] if not key.mute}
        poses = {ob.parent.data: ob.parent.data.pose_position for ob in meshes}
        # The actor's render model defines the neutral mesh. The current
        # timeline frame can already have both skin and shape-key deformation.
        try:
            with without_pca_skinning(ob.ob for ob in meshes):
                for key in keys:
                    key.mute = True
                for armature in poses:
                    armature.pose_position = 'REST'
                if meshes:
                    self.context.view_layer.update()
                yield
        finally:
            for key in keys:
                key.mute = False
            for armature, pose in poses.items():
                armature.pose_position = pose
            if meshes:
                self.context.view_layer.update()

    @property
    def material_export_enabled(self):
        return (self.export_settings.material_export != 'NONE' and self.export_settings.export_mode != 'GRANNY'
                and supports_material_export(self.scene_settings)
                and not self.export_tag_types.isdisjoint({'render', 'structure', 'shared'}))

    def begin_scene_processing(self, message, start, end):
        # Reserve the second half for material builds before mapping reports its final count.
        mapped = (start + end) / 2 if self.material_export_enabled else end
        foundry_output.operation_stage(message, start, mapped)
        return mapped

    def export_materials(self, start, end):
        if not self.material_export_enabled:
            return

        from ..tools.shader_builder import build_shader, validate_material_for_shader_build, shader_build_target

        mode = self.export_settings.material_export
        folder = Path(self.asset_path_relative, 'materials' if self.corinth else 'shaders')
        materials = set()
        for ob, (props, region, permutation, _) in self.ob_halo_data.items():
            if (ob.type not in VALID_MESHES or not is_rendered(props) or 'material_override' in props
                    or (self.limit_perms_to_selection and permutation not in self.selected_permutations)
                    or (self.limit_bsps_to_selection and region not in self.selected_bsps)):
                continue
            source = ob.eval_ob if ob.eval_ob is not None else ob
            materials.update(slot.material.original for slot in source.material_slots if slot.material is not None)

        if self.corinth and self.asset_type in {AssetType.MODEL, AssetType.SKY}:
            for perm in self.scene_settings.permutations_table:
                if self.limit_perms_to_selection and perm.name not in self.selected_permutations:
                    continue
                for clone in perm.clones:
                    if clone.enabled:
                        for override in clone.material_overrides:
                            if override.enabled and override.source_material and override.destination_material:
                                materials.update((override.source_material, override.destination_material))

        # Count each destination once, keeping duplicate materials as fallbacks if a build fails.
        targets = []
        pending = set()
        for material in sorted(materials, key=lambda mat: mat.name_full):
            if material.library is not None or not material.nwo.RenderMaterial or not utils.get_shader_name(material):
                continue
            foundry_output._raise_if_cancel_requested()
            try:
                validate_material_for_shader_build(material, self.project_game)
                target = shader_build_target(material, self.corinth, self.project_game, folder, True,
                                             preserve_tag_type=True)
                path = (self.tags_dir / target[0]).resolve()
                if mode != 'CREATE_ONLY' or not path.is_file():
                    pending.add(path)
                targets.append((material, target, path))
            except (RuntimeError, ValueError, OSError, CalledProcessError) as error:
                utils.print_warning(f'Skipping material {material.name}: {error}')

        process = "--- Building Materials and Bitmaps"
        total = len(pending)
        if total:
            foundry_output.operation_stage("Building materials and bitmaps", start, end)
        update_bitmaps = {'UPDATE_SHADERS': False, 'UPDATE_SHADERS_AND_BITMAPS': True}.get(mode)
        bitmap_cache = {} if update_bitmaps else None
        written = set()
        for material, target, path in targets:
            foundry_output._raise_if_cancel_requested()
            try:
                exists = path.is_file()
                if path in written or (exists and mode == 'CREATE_ONLY'):
                    # An unassigned material can already have a tag at its default destination.
                    relative = utils.clean_tag_path(str(target[0]))
                    if material.nwo.shader_path != relative:
                        material.nwo.prev_shader_path = relative
                        material.nwo.shader_path = relative
                    continue
                if path in pending:
                    # Let the next count or diagnostic replace the live line.
                    utils.update_job_count(process, "\r", total - len(pending), total)
                    pending.remove(path)
                with utils.tool_diagnostics_only():
                    result = build_shader(material, self.corinth, linked_to_blender=True, target=target,
                                          update_bitmaps=update_bitmaps, bitmap_cache=bitmap_cache)
                if result == {'FINISHED'}:
                    written.add(path)
                    if not exists:
                        self.created_material_shader_paths.add(path)
            except (RuntimeError, ValueError, OSError, CalledProcessError) as error:
                utils.print_warning(f'Skipping material {material.name}: {error}')
        if total:
            utils.update_job_count(process, "", total, total)

    def can_update_material_shader(self, path):
        mode = self.export_settings.material_export
        return mode in {'UPDATE_SHADERS', 'UPDATE_SHADERS_AND_BITMAPS'} or (
            mode == 'CREATE_ONLY' and (self.tags_dir / path).resolve() in self.created_material_shader_paths)

    def create_virtual_tree(self):
        '''Creates a tree of object relations'''
        process = "--- Building Models"
        num_no_parents = len(self.no_parent_objects)
        
        if self.sky_lights:
            for ob in self.ob_halo_data.keys():
                if ob.type == 'MESH':
                    props = self.ob_halo_data[ob][0]
                    self.ob_halo_data[ob][0] = self._setup_skylights(props)
                    break
        
        with self.cinematic_pca_reference_pose(), utils.Spinner():
            utils.update_job_count(process, "", 0, num_no_parents)
            for idx, ob in enumerate(self.no_parent_objects):
                self.virtual_scene.add_model(ob)
                utils.update_job_count(process, "", idx, num_no_parents)
            utils.update_job_count(process, "", num_no_parents, num_no_parents)

        if self.corinth and 'physics' in self.export_tag_types:
            self.virtual_scene.build_corinth_physics_subshapes()

        if self.asset_type == AssetType.SCENARIO or self.is_prefab_donor:
            obs = self.virtual_scene.add_automatic_structure(self.default_region, self.default_permutation, 1 if self.scene_settings.scale == 'blender' else 1 / 0.03048)
            for ob in obs:
                self.temp_objects.add(ob)
                self.temp_meshes.add(ob.data)
            
    def sample_shots(self, *, reuse_animations=False):
        process = "--- Sampling Cinematic Shots"
        self.virtual_scene.reuse_cinematic_animations = reuse_animations
        yaw, pitch, roll = self.cinematic_scene.anchor_ypr
        clip_anchor = Euler((roll, -pitch, yaw), 'XYZ').to_matrix().to_4x4()
        clip_anchor.translation = self.cinematic_scene.anchor_location
        self.virtual_scene.cinematic_clip_anchor = clip_anchor
        # Clipping depends on the posed, deformed bounds of render meshes.
        use_clip_bounds = (self.project_game not in {'halo1', 'halo2'} and self.virtual_scene.cinematic_scope != 'OBJECT'
                           and any(ob.type == 'CAMERA' and ob.nwo.cinematic_auto_clip
                                   for ob in self.context.scene.objects))
        armature_mods = utils.mute_armature_mods() if self.export_settings.faster_animation_export and not use_clip_bounds else None
        pca_skinning = ExitStack()
        for armature in self.armature_poses.keys():
            armature.pose_position = 'POSE'
        try:
            if self.corinth and not reuse_animations and self.virtual_scene.cinematic_scope != 'CAMERA':
                pca_skinning.enter_context(without_pca_skinning(
                    node.ob.ob for node in self.virtual_scene.nodes.values() if node.for_pca and node.mesh))
            # Frame
            scene = self.context.scene
            frame_start = scene.frame_start
            frame_end = scene.frame_end
            # marker check is exclusive as we don't care about markers on the first frame
            markers = [m for m in scene.timeline_markers if m.camera is not None and m.frame > scene.frame_start and m.frame <= scene.frame_end]
            markers.sort(key=lambda m: m.frame)
            maximum_shots = 32 if self.project_game in {'halo3', 'halo3odst'} else MAXIMUM_CINEMATIC_SHOTS
            shot_count = min(len(markers) + 1, maximum_shots)
            if len(markers) + 1 > maximum_shots:
                self.warnings.append(f"Maximum shot count of {maximum_shots} exceeded (You have {len(markers) + 1} shots). Shots have been limited")
                
            globals_path = Path(utils.get_tags_path(), "globals\\globals.globals")
            film_aperture = read_cinematic_film_aperture(
                self.project_game, globals_path, GlobalsTag, utils.print_warning)
            
            shot_frame_start = frame_start
            fallback_camera = None
            # Shot indices here are zero-based. A marker on the scene's first
            # frame assigns its initial camera; only later cuts add a shot.
            current_shot = sum(marker.frame <= self.current_frame for marker in markers)
            single_shot_only = self.current_shot_only
            with utils.Spinner():
                if single_shot_only:
                    utils.update_job_count(process, "", 0, 1)
                else:
                    utils.update_job_count(process, "0", 0, shot_count)
                    
                for i in range(shot_count):
                    if len(markers) > i:
                        shot_frame_end = markers[i].frame - 1
                    else:
                        shot_frame_end = frame_end
                        
                    scene.frame_set(max(shot_frame_start, shot_frame_end - 1))
                    
                    camera = scene.camera
                    
                    if camera is None or camera.type != 'CAMERA':
                        if fallback_camera is None:
                            for ob in self.context.view_layer.objects:
                                if ob.type == 'CAMERA':
                                    fallback_camera = ob
                                    break
                            else:
                                self.warnings.append("Scene has no camera, created camera from current viewport position")
                                region_3d = None
                                for area in self.context.window.screen.areas:
                                    if area.type == 'VIEW_3D':
                                        for space in area.spaces:
                                            if space.type == 'VIEW_3D':
                                                region_3d = space.region_3d
                                                break
                                    if region_3d:
                                        break

                                cam_data = bpy.data.cameras.new("Camera")
                                fallback_camera = bpy.data.objects.new(cam_data.name, cam_data)
                                self.context.scene.collection.objects.link(fallback_camera)
                                
                                # self.temp_objects.add(fallback_camera)

                                if region_3d:
                                    fallback_camera.matrix_world = region_3d.view_matrix.inverted()
                                    if region_3d.view_perspective == 'CAMERA':
                                        cam_data.type = 'PERSP'
                                
                            
                        camera = fallback_camera
                    fallback_camera = camera
                    
                    exclude = camera.nwo.actors_type == 'exclude'
                    camera_actors = {item.actor: item for item in camera.nwo.actors if item.actor is not None}
                    if exclude:
                        if camera_actors:
                            shot_actors = [a for a in self.cinematic_actors if a.ob not in camera_actors]
                        else:
                            shot_actors = self.cinematic_actors
                    else:
                        if camera_actors:
                            shot_actors = [a for a in self.cinematic_actors if a.ob in camera_actors]
                        else:
                            shot_actors = []
                            
                    for act in shot_actors:
                        act.shots_active.append(i)
                        
                        if exclude:
                            if camera.nwo.use_lightmap:
                                act.shots_lightmap.append(i)
                            if camera.nwo.use_high_res:
                                act.shots_high_res.append(i)
                        else:
                            cam_act = camera_actors.get(act.ob)
                            if cam_act is None:
                                continue
                            match cam_act.lightmap_shadow:
                                case 'DEFAULT':
                                    if camera.nwo.use_lightmap:
                                        act.shots_lightmap.append(i)
                                case 'ON':
                                    act.shots_lightmap.append(i)
                            match cam_act.high_res:
                                case 'DEFAULT':
                                    if camera.nwo.use_high_res:
                                        act.shots_high_res.append(i)
                                case 'ON':
                                    act.shots_high_res.append(i)
                    
                    in_scope = not self.current_shot_only or i == current_shot

                    self.virtual_scene.add_shot(shot_frame_start, shot_frame_end, shot_actors, camera, i, in_scope, film_aperture)
                    
                    shot_frame_start = shot_frame_end + 1
                    if not single_shot_only:
                        utils.update_job_count(process, "", i, shot_count)
                
                if single_shot_only:
                    utils.update_job_count(process, "", 1, 1)
                else:
                    utils.update_job_count(process, "", shot_count, shot_count)
                if self.sidecar is not None:
                    self.sidecar.cinematic_scenes.append(self.cinematic_scene)
                self.cinematic_scene.shots = self.virtual_scene.shots
        finally:
            pca_skinning.close()
            if armature_mods is not None:
                utils.unmute_armature_mods(armature_mods)
            
    def restore_control_rig_settings(self):
        for rig, values in self.control_rig_settings.items():
            settings = rig.pose.bones.get('CTRL_settings')
            if settings is None:
                continue
            current = settings.id_properties_ensure().to_dict()
            if current != values:
                for name, value in values.items():
                    if name not in current or current[name] != value:
                        settings[name] = value
                rig.update_tag()

    @contextmanager
    def sampled_animation_tracks(self, animation):
        try:
            for track in animation.action_tracks:
                if track.object and track.action:
                    slot_id = ""
                    if track.action.slots:
                        if track.action.slots.active:
                            slot_id = track.action.slots.active.identifier
                        else:
                            slot_id = track.action.slots[0].identifier

                    if track.is_shape_key_action:
                        if track.object.type == 'MESH' and track.object.data.shape_keys and track.object.data.shape_keys.animation_data:
                            track.object.data.shape_keys.animation_data.last_slot_identifier = slot_id
                            track.object.data.shape_keys.animation_data.action = track.action
                    else:
                        if track.object.animation_data:
                            track.object.animation_data.last_slot_identifier = slot_id
                            track.object.animation_data.action = track.action
                        if track.object.data and track.object.data.animation_data:
                            track.object.data.animation_data.last_slot_identifier = slot_id
                            track.object.data.animation_data.action = track.action
            utils.restore_animation_pose(animation, self.context)
            if animation == self.current_animation:
                # Edits made since the last animation switch live on the rig.
                self.restore_control_rig_settings()
            yield
        finally:
            utils.clear_animation(animation)

    def sample_animations(self, single_animation=False):
        if self.asset_type not in {AssetType.MODEL, AssetType.ANIMATION, AssetType.SINGLE_ANIMATION} or not self.virtual_scene.skeleton_node:
            return
        single_name = Path(bpy.data.filepath).stem if single_animation else ''
        if single_animation and self.project_game == 'halo1' and len(single_name) >= 32:
            self.warnings.append(f"{single_name}: Halo 1 animation names must be shorter than 32 characters. Skipping animation")
            return

        if self.shape_key_unmutes:
            for kb in self.shape_key_unmutes:
                kb.mute = False
            
        animation_names = set()
        valid_animations = []
        if not single_animation:
            for idx, animation in enumerate(self.scene_settings.animations):
                if animation.export_this:
                    if self.legacy_export and animation.name in self.skipped_legacy_animations:
                        continue
                    if self.project_game == 'halo1' and len(animation.name) >= 32:
                        self.warnings.append(f"{animation.name}: Halo 1 animation names must be shorter than 32 characters. Skipping animation")
                        continue
                    if animation.name in animation_names:
                        self.warnings.append(f"Duplicate animation name found: {animation.name} [index {idx}]. Skipping animation")
                    elif animation.animation_type == 'composite':
                        self.animation_composites.append(animation)
                    elif animation.external:
                        if len(animation.gr2_path.strip()) > 2:
                            rel_path = utils.relative_path(animation.gr2_path)
                            if rel_path != animation.gr2_path:
                                animation.gr2_path = rel_path
                            path = Path(self.data_dir, rel_path)
                            if path.exists():
                                self.external_animations[animation] = Path(rel_path)
                                if animation.author_type == 'BLENDER':
                                    self.anims_for_tag_info.add(animation)
                                self.has_animations = True
                            else:
                                self.warnings.append(f"{animation.name} has invalid GR2 path: {str(path)}")
                        else:
                            self.warnings.append(f"{animation.name} has no GR2 path")
                    else:
                        animation_names.add(animation.name)
                        valid_animations.append(animation)
                
            if not valid_animations:
                return
            process = "--- Sampling Animations"
            num_animations = len(valid_animations)

            composite_animation_names = set()

            def add_composite_animation_name(name):
                if not name:
                    return

                for candidate in (name, name.replace(":", " "), name.replace(" ", ":")):
                    key = candidate.strip().lower()
                    if key:
                        composite_animation_names.add(key)

            def gather_composite_animation_names(parent):
                for leaf in getattr(parent, "leaves", []):
                    add_composite_animation_name(leaf.animation)

                for group in getattr(parent, "groups", []):
                    gather_composite_animation_names(group)

                for phase_set in getattr(parent, "phase_sets", []):
                    gather_composite_animation_names(phase_set)

            for composite in self.animation_composites:
                for blend_axis in composite.blend_axis:
                    gather_composite_animation_names(blend_axis)

            def is_composite_animation_source(animation):
                names = (
                    animation.name,
                    animation.name.replace(":", " "),
                    animation.name.replace(" ", ":"),
                )
                return any(name.strip().lower() in composite_animation_names for name in names if name)
            
        for armature in self.armature_poses.keys():
            armature.pose_position = 'POSE'
            
        armature_mods = utils.mute_armature_mods() if self.export_settings.faster_animation_export else None
        # self.context.view_layer.update()
        self.has_animations = True
        
        try:
            if single_animation:
                print("--- Sampling Animation", end="")
                with utils.Spinner():
                    controls, vector_events = self.create_event_objects(self.scene_settings)
                    shape_key_objects = [ob for l in self.pca_objects.values() for ob in l]
                    self.virtual_scene.add_animation(self.scene_settings, controls=controls, shape_key_objects=shape_key_objects, vector_events=vector_events)
                print(" ", end="")

            elif self.export_settings.export_animations == 'ALL':
                with utils.Spinner():
                    utils.update_job_count(process, "", 0, num_animations)
                    for idx, animation in enumerate(valid_animations):
                        shape_key_objects = [ob for anim, l in self.pca_objects.items() if anim == animation for ob in l]
                        with self.sampled_animation_tracks(animation):
                            controls, vector_events = self.create_event_objects(animation)
                            self.virtual_scene.add_animation(animation, controls=controls, shape_key_objects=shape_key_objects, vector_events=vector_events)
                        self.exported_animations.append(animation)
                        utils.update_job_count(process, "", idx, num_animations)
                    utils.update_job_count(process, "", num_animations, num_animations)
            else:
                active_only = self.export_settings.export_animations == 'ACTIVE'
                for animation in valid_animations:
                    sample_active_animation = active_only and animation == self.current_animation
                    sample_composite_source = not sample_active_animation and is_composite_animation_source(animation)
                    if sample_active_animation or sample_composite_source:
                        if sample_active_animation:
                            self.active_animation = animation.name.strip().lower()
                        shape_key_objects = [ob for anim, l in self.pca_objects.items() if anim == animation for ob in l]
                        with self.sampled_animation_tracks(animation):
                            if sample_active_animation:
                                print("--- Sampling Active Animation ", end="")
                                with utils.Spinner():
                                    controls, vector_events = self.create_event_objects(animation)
                                    self.virtual_scene.add_animation(animation, controls=controls, shape_key_objects=shape_key_objects, vector_events=vector_events)
                                print(" ", end="")
                            else:
                                controls, vector_events = self.create_event_objects(animation)
                                self.virtual_scene.add_animation(animation, controls=controls, shape_key_objects=shape_key_objects, vector_events=vector_events)
                    else:
                        self.virtual_scene.add_animation(animation, sample=False)
                        utils.clear_animation(animation)

                    self.exported_animations.append(animation)
        finally:
            if armature_mods is not None:
                utils.unmute_armature_mods(armature_mods)

    def _round_event_influence_value(self, value: float) -> float:
        value = max(0.0, min(1.0, float(value)))
        if value <= IK_INFLUENCE_ROUNDING_TOLERANCE:
            return 0.0
        if 1.0 - value <= IK_INFLUENCE_ROUNDING_TOLERANCE:
            return 1.0
        return round(value, 6)

    def _event_influence_property_name(self, event) -> str:
        event_type = getattr(event, "event_type", "")
        if event_type.startswith('_connected_geometry_animation_event_type_ik'):
            ik_chain = getattr(event, "ik_chain", "")
            if not ik_chain or ik_chain == "none":
                return ""
            return f"{ik_chain} IK Influence"

        if event_type == '_connected_geometry_animation_event_type_wrinkle_map':
            region_name = getattr(event, "wrinkle_map_face_region", "").strip()
            return f"{region_name} Influence" if region_name else "Wrinkle Map Influence"

        if event_type == '_connected_geometry_animation_event_type_object_function':
            function_name = object_function_identifier(event)
            return f"{function_name} Influence" if function_name else "Function Influence"

        return ""

    def _event_influence_pose_bone(self):
        skeleton_object = getattr(self.virtual_scene, "skeleton_object", None)
        if skeleton_object is None or skeleton_object.type != 'ARMATURE':
            return None, None

        root_bone = getattr(self.virtual_scene, "root_bone", None)
        if root_bone is not None:
            return skeleton_object, root_bone

        for pose_bone in skeleton_object.pose.bones:
            if pose_bone.parent is None:
                return skeleton_object, pose_bone

        return skeleton_object, None

    def _action_slot_identifier(self, action: bpy.types.Action) -> str:
        slots = getattr(action, "slots", None)
        if not slots:
            return ""

        active_slot = getattr(slots, "active", None)
        if active_slot:
            return active_slot.identifier

        return slots[0].identifier

    def _animation_action_for_object(self, animation, ob: bpy.types.Object):
        if ob is None:
            return None, ""

        for track in getattr(animation, "action_tracks", []):
            if track.object == ob and track.action is not None and not track.is_shape_key_action:
                animation_data = ob.animation_data
                if animation_data is not None and animation_data.action == track.action:
                    slot_identifier = getattr(animation_data, "last_slot_identifier", "")
                    if slot_identifier:
                        return track.action, slot_identifier
                return track.action, self._action_slot_identifier(track.action)

        animation_data = ob.animation_data
        if animation_data is not None and animation_data.action is not None:
            slot_identifier = getattr(animation_data, "last_slot_identifier", "") or self._action_slot_identifier(animation_data.action)
            return animation_data.action, slot_identifier

        return None, ""

    def _event_influence_is_keyed(self, animation, armature: bpy.types.Object, pose_bone: bpy.types.PoseBone, property_name: str) -> bool:
        if armature is None or pose_bone is None or not property_name or property_name not in pose_bone:
            return False

        action, slot_identifier = self._animation_action_for_object(animation, armature)
        if action is None or not slot_identifier:
            return False

        fcurves = utils.get_fcurves(action, slot_identifier)
        if fcurves is None:
            return False

        data_path = pose_bone.path_from_id(f'["{bpy.utils.escape_identifier(property_name)}"]')
        fcurve = fcurves.find(data_path)
        return fcurve is not None and bool(fcurve.keyframe_points)

    def _event_influence_value(self, animation, event) -> float:
        property_name = self._event_influence_property_name(event)
        armature, pose_bone = self._event_influence_pose_bone()
        if self._event_influence_is_keyed(animation, armature, pose_bone, property_name):
            return self._round_event_influence_value(pose_bone[property_name])
        return self._round_event_influence_value(event.event_value)

    def _event_influence_source(self, animation, event):
        property_name = self._event_influence_property_name(event)
        armature, pose_bone = self._event_influence_pose_bone()
        if self._event_influence_is_keyed(animation, armature, pose_bone, property_name):
            return armature, pose_bone, property_name

        return armature, pose_bone, ""
            
    def create_event_objects(self, animation):
        name = animation.name
        event_ob_props = {}
        vector_events = []
        
        for event in reversed(animation.animation_events):
            event: NWO_Animation_ListItems
            props = {}
            event_type = event.event_type
            if event_type == '_connected_geometry_animation_event_type_frame':
                self.has_frame_events = True
                if self.scene_settings.frame_events_from_blender:
                    continue
            elif event_type.startswith('_connected_geometry_animation_event_type_ik') and event.ik_chain == 'none':
                self.warnings.append(f"Animation event [{event.name}] has no ik chain defined. Skipping")
                continue
            elif event_type == '_connected_geometry_animation_event_type_object_function':
                func_name = object_function_identifier(event).strip()
                if not func_name:
                    self.warnings.append(f'{name}: skipped event {event.name!r} with no object function name')
                    continue
            event_name = 'event_export_node_' + event_type[41:] + '_' + str(event.event_id)
            ob = bpy.data.objects.new(event_name, None)
            event_ob_props[ob] = props
            props["bungie_object_type"] = ObjectType.animation_event.value
            props["bungie_animation_event_id"] = abs(event.event_id)
            props["bungie_animation_event_type"] = event_type
            props["bungie_animation_event_start"] = 0
            props["bungie_animation_event_end"] = utils.game_frame(animation.frame_end - animation.frame_start)
            
            match event_type:
                case '_connected_geometry_animation_event_type_frame':
                    frame = event.frame_frame - animation.frame_start + 1
                    props["bungie_animation_event_frame_frame"] = utils.game_frame(frame)
                    props["bungie_animation_event_frame_name"] = event.frame_name
                    if event.multi_frame == "range" and event.frame_range > frame:
                        for i in range(event.frame_range - frame):
                            copy_ob = ob.copy()
                            copy_props = props.copy()
                            copy_id = abs(event.event_id) + i
                            copy_props["bungie_animation_event_id"] = copy_id
                            copy_props["bungie_animation_event_frame_frame"] = utils.game_frame(event.frame_frame + i)
                            copy_ob.name = f'event_export_node_frame_{str(copy_id)}'
                            event_ob_props[copy_ob] = copy_props
                            
                case '_connected_geometry_animation_event_type_wrinkle_map':
                    source_object, source_bone, source_property = self._event_influence_source(animation, event)
                    wrinkle_effect = self._event_influence_value(animation, event)
                    props["bungie_animation_event_wrinkle_map_face_region"] = event.wrinkle_map_face_region
                    props["bungie_animation_event_wrinkle_map_effect"] = wrinkle_effect
                    vector_events.append(
                        VectorEvent(
                            ob.name,
                            event,
                            "bungie_animation_event_wrinkle_map_effect",
                            True,
                            source_object=source_object,
                            source_bone_name=source_bone.name if source_bone is not None else "",
                            source_property=source_property,
                        )
                    )
                    
                case '_connected_geometry_animation_event_type_object_function':
                    single_frame = False
                    if self.project_game == 'halo4' and event.object_function_name == CUSTOM_OBJECT_FUNCTION:
                        last_frame = event.frame_range if event.multi_frame == 'range' else event.frame_frame
                        start = utils.game_frame(event.frame_frame - animation.frame_start)
                        end = utils.game_frame(last_frame - animation.frame_start)
                        props["bungie_animation_event_start"] = start
                        props["bungie_animation_event_end"] = end
                        single_frame = start == end
                    if not self.corinth and func_name not in {f'animation_event_function_{slot}' for slot in 'abcd'}:
                        self.warnings.append(f"Function {func_name} on animation {animation.name} is unsupported. Using function D.")
                        func_name = 'animation_event_function_d'
                    source_object, source_bone, source_property = self._event_influence_source(animation, event)
                    function_effect = self._event_influence_value(animation, event)
                    props["bungie_animation_event_object_function_name"] = func_name
                    props["bungie_animation_event_object_function_effect"] = function_effect
                    # Tool cannot encode a one-sample curve. The event model
                    # already holds its constant influence.
                    if not single_frame:
                        vector_events.append(VectorEvent(
                            ob.name,
                            event,
                            "bungie_animation_event_object_function_effect",
                            True,
                            source_object=source_object,
                            source_bone_name=source_bone.name if source_bone is not None else "",
                            source_property=source_property,
                        ))
                    
                case '_connected_geometry_animation_event_type_import':
                    props["bungie_animation_event_import_name"] = event.import_name
                    props["bungie_animation_event_import_frame"] = utils.game_frame(event.frame_frame) - utils.game_frame(animation.frame_start) + 1
                    
                case '_connected_geometry_animation_event_type_ik_active' | '_connected_geometry_animation_event_type_ik_passive':
                    if not event.ik_game_marker_name:
                        self.warnings.append(f"Animation event [{event.name}] has no ik target marker defined. Skipping")
                        continue
                    props["bungie_animation_event_ik_chain"] = event.ik_chain
                    props["bungie_animation_event_ik_target_marker"] = event.ik_game_marker_name
                    props["bungie_animation_event_ik_target_usage"] = event.ik_target_usage
                    
                    proxy_target = bpy.data.objects.new(f'proxy_target_export_node_{event.ik_target_usage}', None)
                    proxy_target.nwo.is_frame = True
                    self.temp_objects.add(proxy_target)
                    proxy_target.parent = self.virtual_scene.skeleton_object
                    proxy_target_props = {}
                    rnd = random.Random()
                    rnd.seed(proxy_target.name)
                    proxy_target_id = rnd.randint(0, 2147483647)
                    props["bungie_animation_event_ik_proxy_target_id"] = proxy_target_id
                    proxy_target_props["bungie_object_animates"] = 1
                    proxy_target_props["bungie_object_type"] = ObjectType.animation_control.value
                    proxy_target_props["bungie_animation_control_id"] = proxy_target_id
                    proxy_target_props["bungie_animation_control_type"] = '_connected_geometry_animation_control_type_target_proxy'
                    proxy_target_props["bungie_animation_control_proxy_target_usage"] = props["bungie_animation_event_ik_target_usage"]
                    proxy_target_props["bungie_animation_control_proxy_target_marker"] = props["bungie_animation_event_ik_target_marker"]
                    
                    actual_chain = self.scene_settings.ik_chains
                    current_chain = None
                    for chain in actual_chain:
                        if chain.name == event.ik_chain:
                            current_chain = chain
                            break
                    influence_source_object, influence_source_bone, influence_source_property = self._event_influence_source(animation, event)
                    ik_influence = self._event_influence_value(animation, event)
                    
                    if current_chain:
                        proxy_target.parent = self.virtual_scene.skeleton_object
                        proxy_target.parent_type = 'BONE'
                        proxy_target.parent_bone = self.virtual_scene.root_bone.name
                        constraint = proxy_target.constraints.new('COPY_TRANSFORMS')
                        target = event.ik_target_marker
                        if target is None or not utils.pointer_ob_valid(target):
                            constraint.target = self.virtual_scene.skeleton_object
                            constraint.subtarget = current_chain.effector_node
                        else:
                            constraint.target = target
                            if target.type == 'ARMATURE' and event.ik_target_marker_bone:
                                target_bone = target.data.bones.get(event.ik_target_marker_bone)
                                if target_bone is not None:
                                    constraint.subtarget = target_bone.name
                        
                        event_ob_props[proxy_target] = proxy_target_props
                        
                        effector = bpy.data.objects.new(f'ik_effector_export_node_{event.ik_chain}_{event.event_type[41:]}', None)
                        self.temp_objects.add(effector)
                        effector.parent = self.virtual_scene.skeleton_object
                        effector.parent_type = "BONE"
                        effector.parent_bone = self.virtual_scene.root_bone.name
                        constraint = effector.constraints.new('COPY_TRANSFORMS')
                        constraint.target = self.virtual_scene.skeleton_object
                        constraint.subtarget = current_chain.effector_node
                                
                        vector_events.append(
                            VectorEvent(
                                effector.name,
                                event,
                                "bungie_animation_control_ik_effect",
                                source_object=influence_source_object,
                                source_bone_name=influence_source_bone.name if influence_source_bone is not None else "",
                                source_property=influence_source_property,
                            )
                        )
                        pole_target = None
                        if utils.pointer_ob_valid(event.ik_pole_vector):
                            pole_target = bpy.data.objects.new(f'ik_pole_vector_export_node_{event.ik_chain}_{event.event_type[41:]}', None)
                            pole_target.nwo.is_frame = True
                            self.temp_objects.add(pole_target)
                            pole_target.parent = self.virtual_scene.skeleton_object
                            pole_target.parent_type = "BONE"
                            pole_target.parent_bone = self.virtual_scene.root_bone.name
                            constraint = pole_target.constraints.new('COPY_TRANSFORMS')
                            ptarget = event.ik_pole_vector
                            constraint.target = ptarget
                            if ptarget.type == 'ARMATURE' and event.ik_pole_vector_bone:
                                pole_bone = ptarget.data.bones.get(event.ik_pole_vector_bone)
                                if pole_bone is not None:
                                    constraint.subtarget = pole_bone.name
                    
                    # effector.matrix_world = event.ik_target_marker.matrix_world
                        
                    effector_props = {}
                    rnd = random.Random()
                    rnd.seed(effector.name)
                    effector_id = rnd.randint(0, 2147483647)
                    props["bungie_animation_event_ik_effector_id"] = effector_id
                    effector_props["bungie_object_type"] = ObjectType.animation_control.value
                    effector_props["bungie_object_animates"] = 1
                    effector_props["bungie_animation_control_id"] = effector_id
                    effector_props["bungie_animation_control_type"] = '_connected_geometry_animation_control_type_ik_effector'
                    effector_props["bungie_animation_control_ik_chain"] = event.ik_chain
                    effector_props["bungie_animation_control_ik_effect"] = ik_influence
                    # effector.parent_type = proxy_target.parent_type
                    # effector.parent_bone = proxy_target.parent_bone
                    # effector.matrix_local = proxy_target.matrix_local
                    
                    event_ob_props[effector] = effector_props
                    
                    rnd = random.Random()
                    rnd.seed(ob.name + '117')
                    pole_vector_id = rnd.randint(0, 2147483647)
                    props["bungie_animation_event_ik_pole_vector_id"] = pole_vector_id
                    if pole_target is not None:
                        pole_target_props = {}
                        pole_target_props["bungie_object_type"] = ObjectType.animation_control.value
                        pole_target_props["bungie_object_animates"] = 1
                        pole_target_props["bungie_animation_control_id"] = pole_vector_id
                        pole_target_props["bungie_animation_control_type"] = '_connected_geometry_animation_control_type_ik_pole_vector'
                        pole_target_props["bungie_animation_control_ik_chain"] = event.ik_chain
                        event_ob_props[pole_target] = pole_target_props
        
        controls = []
        
        for ob, props in event_ob_props.items():
            self.temp_objects.add(ob)
            self.context.scene.collection.objects.link(ob)
            if ob.parent:
                # bone_parent = self.virtual_scene.root_bone
                node = self.virtual_scene.add(ob, props, animation_owner=name, parent_matrix=ob.parent.matrix_world)
                # if ob.parent_type == 'BONE':
                #     pbone = self.virtual_scene.skeleton_model.skeleton.pbones.get(ob.parent_bone)
                #     if pbone is not None:
                #         bone_parent = pbone
                        
                self.virtual_scene.skeleton_model.skeleton.append_animation_control(ob, node, self.virtual_scene)
                controls.append(AnimatedBone(ob.parent, ob))
            else:
                self.virtual_scene.add_model_for_animation(ob, props, animation_owner=name)
                
        return controls, vector_events
                    
            
    def report_warnings(self):
        if not (self.virtual_scene.warnings or self.warnings):
            return
        
        print("\n\nExport Warnings")
        print("-----------------------------------------------------------------------")
        
        if self.warnings:
            print("\n--- Export Settings and Objects")
            for warning in self.warnings:
                utils.print_warning(warning)
                
        if self.virtual_scene.warnings:
            print("\n--- Animation & Geometry")
            for warning in self.virtual_scene.warnings:
                utils.print_warning(warning)     
    
    def export_files(self, single_animation=False):
        if single_animation:
            self._export_single_animation()
        else:
            child_animation = self.scene_settings.is_child_asset and self.asset_type == AssetType.ANIMATION
            self._create_export_groups()
            if not child_animation:
                if self.project_game == 'halo4' and self.asset_type == AssetType.MODEL:
                    from .halo4_shape_budget import fit_shape_name_budget
                    with fit_shape_name_budget(self):
                        self._export_models()
                else:
                    self._export_models()
            if self.asset_type == AssetType.CINEMATIC:
                self._export_shots()
            else:
                self._export_animations()
            
    def _export_shots(self):
        
        if self.virtual_scene.shots:
            match self.export_settings.cinematic_scope:
                case 'BOTH':
                    print("\n\nExporting Cinematic Animations & Cameras")
                case 'CAMERA':
                    print("\n\nExporting Cinematic Cameras Only")
                case 'OBJECT':
                    print("\n\nExporting Cinematic Animations Only")
            print("-----------------------------------------------------------------------\n")
            self.cinematic_scene.shots = self.virtual_scene.shots
            for shot in self.virtual_scene.shots:
                for actor, animation in shot.actor_animation.items():
                    self.cinematic_scene.actor_animations[actor.actor].append(animation)
                    granny_path = Path(self.asset_path, "export", "cinematics", f"{animation.name}.gr2")
                    granny_path_relative = str(Path(self.asset_path_relative, "export", "cinematics", f"{animation.name}.gr2"))
                    animation.gr2_path = granny_path_relative
                    if shot.in_scope and actor.in_scope:
                        job = f"--- {animation.name}"
                        utils.update_job(job, 0)
                        nodes = [self.virtual_scene.nodes[actor.ob], *animation.pca_nodes]
                        nodes_dict = {node.ob: node for node in nodes}
                        for name, props in animation.event_models.items():
                            event_object = bpy.data.objects.new(name, None)
                            self.temp_objects.add(event_object)
                            self.context.scene.collection.objects.link(event_object)
                            node = self.virtual_scene.add_model_for_animation(event_object, props, animation.name)
                            nodes_dict[event_object] = node
                        self._export_granny_file(granny_path, nodes_dict, animation)
                        utils.update_job(job, 1)

            shot_count = 1 if self.current_shot_only else len(self.virtual_scene.shots)
            print(f'--- Built cinematic camera data for {shot_count} shot{"s" if shot_count != 1 else ""}')
                
    def validate_cinematic_tags(self):
        for scene in self.cinematic_scenes:
            writer = QUA(self.asset_path_relative, scene.name, scene.shots, scene.actors,
                         self.corinth, scene.scene, preserve_unexported_shots=self.current_shot_only,
                         camera_only=self.export_settings.cinematic_scope == 'CAMERA')
            writer.validate_prepared(write_cameras=self.export_settings.cinematic_scope != 'OBJECT')

    def _write_qua(self, cin_scene):
        # if self.is_child_asset:
        #     writer = QUA(self.parent_asset_path_relative, self.cinematic_scene.name, self.virtual_scene.shots, self.cinematic_actors, self.corinth, False)
        # else:
        writer = QUA(self.asset_path_relative, cin_scene.name, cin_scene.shots, cin_scene.actors, self.corinth, cin_scene.scene,
                     preserve_unexported_shots=self.current_shot_only,
                     camera_only=self.export_settings.cinematic_scope == 'CAMERA')
        # scene specific
        cin_scene_settings = cin_scene.scene_settings or self.scene_settings.cinematic_scenes[0]
        writer.write_to_tag(cin_scene_settings, cin_scene.scene)
        self.warnings.extend(writer.warnings)
        for warning in writer.warnings:
            utils.print_warning(warning)
                
    def _export_animations(self):
        if self.virtual_scene.skeleton_node and self.virtual_scene.animations:
            exported_something = False
            export = self.export_settings.export_animations != 'NONE'
            active_only = export and self.export_settings.export_animations == 'ACTIVE'
            if export:
                print("\n\nExporting Active Animation" if active_only else "\n\nExporting Animations")
                print("-----------------------------------------------------------------------\n")
            for animation in self.virtual_scene.animations:
                granny_path = self._get_export_path(animation.name, True)
                self.sidecar.add_animation_file_data(granny_path, bpy.data.filepath, animation.name, animation.compression, animation.animation_type, animation.movement, animation.space, animation.pose_overlay, animation.is_pca)
                if export and (not active_only or (self.current_animation is not None and animation.anim == self.current_animation)):
                    if animation.suspension:
                        self.suspension_animations[animation.name.replace(" ", ":")] = animation
                        print(f"--- {animation.name} -> with computed suspension depth of: Extension = {animation.suspension_extension_depth} || Compression = {animation.suspension_compression_depth}")
                    else:
                        print(f"--- {animation.name}")
                        
                    if animation.anim.author_type == 'BLENDER':
                        self.anims_for_tag_info.add(animation.anim)
                        
                    nodes = self.animation_groups.get(animation.name, [])
                    nodes.extend(animation.nodes)
                    nodes_dict = {node.ob: node for node in nodes + [self.virtual_scene.skeleton_node]}
                    self._export_granny_file(granny_path, nodes_dict, animation)
                    dump_frame_animation_events(animation.anim.animation_events, Path(granny_path).with_suffix(".json"))
                    
                    exported_something = True
                
            if export and not exported_something:
                print("--- No animations to export")
            
        if self.external_animations:
            print("\n\nNoting External Animations")
            print("-----------------------------------------------------------------------\n")
        for animation, granny_path in self.external_animations.items():
            if animation.blend_path.strip():
                blend_path = Path(animation.blend_path)
            else:
                blend_path = Path(granny_path.parent.parent.parent, "animations", granny_path.with_suffix("").name).with_suffix(".blend")
            print(f"--- {granny_path.with_suffix('').name}")
            compression = export_animation_compression(
                animation.compression, self.scene_settings.forced_animation_compression,
                self.project_game)
            self.sidecar.add_animation_file_data(granny_path, blend_path, animation.name, compression, animation.animation_type, animation.animation_movement_data, animation.animation_space, animation.pose_overlay, animation.has_pca)

        self.sidecar.composite_blend_axis_values.update(self.virtual_scene.composite_blend_axis_values)
                
    def _export_single_animation(self):
        if self.virtual_scene.skeleton_node and self.virtual_scene.animations:
            print("\n\nExporting Animation")
            print("-----------------------------------------------------------------------\n")
            animation = self.virtual_scene.animations[0]
            name = Path(bpy.data.filepath).with_suffix("").name
            parent = Path(bpy.data.filepath).parent.parent
            granny_path = Path(parent, "export", "animations", name).with_suffix(".gr2")
            
            nodes = animation.nodes
            nodes_dict = {node.ob: node for node in nodes + [self.virtual_scene.skeleton_node]}
            self._export_granny_file(granny_path, nodes_dict, animation)
            dump_frame_animation_events(animation.anim.animation_events, granny_path.with_suffix(".json"))
            print(f"--- Saved gr2 to {granny_path}")
            

    def _create_export_groups(self):
        self.animation_groups = defaultdict(list)
        self.model_groups = defaultdict(list)
        for node in self.virtual_scene.nodes.values():
            if node.for_animation:
                self.animation_groups[node.group].append(node)
            else:
                self.model_groups[node.group].append(node)
        if self.asset_type == AssetType.PARTICLE_MODEL and self.project_game in {'reach', 'halo4', 'halo2a'}:
            # Tool builds one particle variant per GR2 input.
            from ..particle_variants import export_groups
            nodes = [node for group in self.model_groups.values() for node in group]
            self.model_groups.clear()
            for name, geometry in export_groups(self.scene_settings, nodes):
                for node in geometry:
                    node.permutation = name
                self.model_groups[name] = geometry
    
    def _export_models(self):
        if not self.model_groups or (self.asset_type == AssetType.CINEMATIC and self.export_settings.cinematic_scope == 'CAMERA'): return
        exported_something = False
        reused_skeleton_checker = None
        print("\n\nExporting Geometry")
        print("-----------------------------------------------------------------------\n")
        if self.asset_type == AssetType.CINEMATIC:
            for actor in self.cinematic_actors:
                job = f"--- {actor.name}"
                utils.update_job(job, 0)
                nodes = [self.virtual_scene.nodes.get(actor.ob)]
                nodes_dict = {node.ob: node for node in nodes}
                granny_path = Path(self.models_export_dir, f"{actor.name}_skeleton.gr2")
                self._export_granny_file(granny_path, nodes_dict)
                utils.update_job(job, 1)
                exported_something = True
                self.sidecar.create_actor_sidecar(actor, bpy.data.filepath)
        else:
            for name, nodes in self.model_groups.items():
                granny_path = self._get_export_path(name)
                perm = nodes[0].permutation
                region = nodes[0].region
                tag_type = nodes[0].tag_type
                self.sidecar.add_file_data(tag_type, perm, region, granny_path, bpy.data.filepath)
                in_permutation_selection = self.asset_type not in {AssetType.MODEL, AssetType.SCENARIO, AssetType.SKY, AssetType.PREFAB, AssetType.MULTI_MODEL, AssetType.MULTI_PREFAB} or not self.limit_perms_to_selection or perm in self.selected_permutations or tag_type in {'markers', 'skeleton'}
                in_bsp_selection = self.asset_type != AssetType.SCENARIO or not self.limit_bsps_to_selection or region in self.selected_bsps or tag_type == 'shared'
                if in_permutation_selection and in_bsp_selection and tag_type in self.export_tag_types:
                    job = f"--- {name}"
                    utils.update_job(job, 0)
                    if self.virtual_scene.skeleton_node:
                        nodes_dict = {node.ob: node for node in nodes + [self.virtual_scene.skeleton_node]}
                    else:
                        nodes_dict = {node.ob: node for node in nodes}
                    self._export_granny_file(granny_path, nodes_dict)
                    utils.update_job(job, 1)
                    exported_something = True
                elif (self.asset_type in {AssetType.MODEL, AssetType.SKY, AssetType.ANIMATION}
                      and self.virtual_scene.skeleton_model):
                    if reused_skeleton_checker is None:
                        bones = [dict(name=bone.name, parent=bone.parent_index, props=bone.props)
                                 for bone in self.virtual_scene.skeleton_model.skeleton.bones]
                        reused_skeleton_checker = ReusedSkeletonChecker(
                            bones, self.project_root / 'granny2_x64.dll')
                    warning = reused_skeleton_checker.check(granny_path, tag_type, perm)
                    if warning:
                        self.warnings.append(warning)
                        utils.print_warning(warning)
        
        if not exported_something:
            print("--- No geometry to export")
        
    def build_granny_export_data(self, filepath: Path, virtual_objects: dict[str: VirtualNode], animation: VirtualAnimation = None):
        return build_export_file(self.virtual_scene, virtual_objects, animation=animation, export_info=self.export_info,
            file_name=bpy.data.filepath or str(filepath), art_tool_version=bpy.app.version,
            exporter_version=utils.get_version(), scale=self.from_halo_scale)

    def _export_granny_file(self, filepath: Path, virtual_objects: dict[str: VirtualNode], animation: VirtualAnimation = None):
        if animation is not None and animation.is_pca and self.corinth:
            from .pca import ensure_pcatool
            try:
                ensure_pcatool(self.project_root)
            except OSError as error:
                raise ExportCancelled(f'Could not install the blend shape solver: {error}') from error
        if backend_for_scene(self) in (ExportBackend.PYTHON, ExportBackend.RUST):
            try:
                self.granny_export_data = self.build_granny_export_data(filepath, virtual_objects, animation)
                writer = write_rust_file if backend_for_scene(self) is ExportBackend.RUST else write_minimal_file
                writer(self.granny_export_data, filepath)
            except (ExportDataError, OSError) as error:
                raise ExportCancelled(f'Could not write GR2 file {filepath}: {error}') from error
            if self.granny_open and animation is None and filepath.exists():
                os.startfile(Path(utils.get_prefs().granny_viewer_path.strip("""'\" """)).with_suffix('.exe'), arguments=str(filepath))
            return
        self.granny.new(filepath, self.forward, self.from_halo_scale)
        self.granny.from_tree(self.virtual_scene, virtual_objects, animation)
        
        animation_export = animation is not None
        
        if not animation_export:
            if self.granny_textures:
                self.granny.write_textures()
            self.granny.write_materials()
            self.granny.write_vertex_data()
            self.granny.write_tri_topologies()
            self.granny.write_meshes(animation)
        elif animation_export and animation.is_pca:
            self.granny.write_vertex_data()
            self.granny.write_tri_topologies()
            self.granny.write_meshes(animation)
            
        if animation_export:
            self.granny.write_skeletons(export_info=self.export_info, vector_tracks=animation.vector_tracks)
            self.granny.write_track_groups(animation.granny_animation, animation.granny_track_group, vector_tracks=animation.vector_tracks)
            self.granny.write_animations(animation.granny_animation)
        else:
            self.granny.write_skeletons(export_info=self.export_info)
        
        self.granny.write_models()
        self.granny.transform()
        self.granny.save()
        
        if self.granny_open and not animation_export and filepath.exists():
            os.startfile(Path(utils.get_prefs().granny_viewer_path.strip("""'\" """)).with_suffix(".exe"), arguments=str(filepath))
            
    def _get_export_path(self, name: str, animation=False):
        """Gets the path to save a particular file to"""
        if animation:
            return Path(self.animations_export_dir, f"{name}.gr2")
        else:
            return Path(self.models_export_dir, f"{self.asset_name}_{name}.gr2")
        
    def write_sidecar(self):
        if self.sidecar is None:
            raise ExportCancelled("Legacy exports do not use sidecars")
        print("\n\nWriting Sidecar")
        print("-----------------------------------------------------------------------\n")
        self.sidecar.has_armature = bool(self.virtual_scene.skeleton_node)
        self.sidecar.regions = self.regions
        self.sidecar.global_materials = self.global_materials_list
        self.sidecar.physics_materials = self.physics_materials
        if (self.project_game == 'reach' and self.is_model
                and self.sidecar.file_data.get('physics') and self.sidecar.file_data.get('markers')):
            from .reach_physics_constraints import world_constraints
            self.sidecar.world_constraints = list(world_constraints(self.virtual_scene))
        self.sidecar.structure = [region for region in self.regions if region in self.virtual_scene.structure]
        self.sidecar.design = self.virtual_scene.design
        scoped_reach = self.project_game == 'reach' and self.limit_bsps_to_selection
        if scoped_reach:
            # Reach Tool compiles every region listed in the sidecar.
            self.sidecar.structure = [region for region in self.sidecar.structure if region in self.selected_bsps]
            self.sidecar.design = [region for region in self.sidecar.design if region in self.selected_bsps]
        
        # for child_asset in self.scene_settings.child_assets:
        #     if child_asset.enabled:
        #         full_path = Path(self.data_dir, child_asset.asset_path, f"{Path(child_asset.asset_path).name}.sidecar.xml")
        #         if full_path.exists():
        #             print(f"--- Adding data from {full_path}")
        #             self.sidecar.child_sidecar_paths.append(full_path)
        #         else:
        #             utils.print_warning(f"--- Child asset path does not exist in project data directory: {child_asset}")
                    
        if self.corinth and self.asset_type in {AssetType.MODEL, AssetType.SKY}:
            clones = {}
            for perm in self.scene_settings.permutations_table:
                tmp_clone_names = set()
                if perm.clones and perm.name in self.permutations_set:
                    tmp_clones = []
                    for clone in perm.clones:
                        if not clone.enabled or clone.name in tmp_clone_names:
                            continue
                        
                        tmp_clone_names.add(clone.name)
                        tmp_clones.append(clone)
                        
                    clones[perm.name] = tmp_clones
                    
            if clones:
                self.sidecar.write_clone(clones)
        
        # if self.asset_type == AssetType.MODEL and self.scene_settings.output_biped and self.has_animations: TODO uncomment once implemented in UI
        #     self.sidecar.write_verification()

        # self.sidecar.get_child_elements()
        # A single cinematic scene does not describe the other scenes' files.
        cleanup = self.asset_type != AssetType.CINEMATIC or (
            not self.export_settings.current_scene_only
            and self.export_settings.cinematic_scope != 'CAMERA')
        self.sidecar.build(cleanup=cleanup and not scoped_reach)
        self.warnings.extend(self.sidecar.animation_alias_warnings)
                    
        print(f"--- Saved to: {self.sidecar.sidecar_path}")
        
    def restore_scene(self, *, restore_animation=True):
        refresh_view_layer = self.asset_type != AssetType.CINEMATIC

        for ob, data in self.data_remap.items():
            ob.data = data
        
        for kb in self.shape_key_unmutes:
            kb.mute = False
            
        bpy.data.batch_remove(self.temp_objects)
        
        bpy.data.batch_remove(self.temp_meshes)
        
        for armature, pose in self.armature_poses.items():
            armature.pose_position = pose
        for modifier in self.legacy_armature_modifiers:
            modifier.show_viewport = True
        for armature, matrix in self.legacy_object_transforms.items():
            armature.matrix_basis = matrix
        
        if self.collection_view_layers_to_restore:
            for coll_view_layer, excluded in self.collection_view_layers_to_restore.items():
                if coll_view_layer.exclude != excluded:
                    coll_view_layer.exclude = excluded
            self.collection_view_layers_to_restore.clear()
            if refresh_view_layer:
                self.context.view_layer.update()
            
        for ob, (hidden, viewport_hidden) in self.hidden_objects.items():
            if hidden:
                ob.hide_set(True)
            if viewport_hidden:
                ob.hide_viewport = True
        utils.restore_viewport_disabled_collections(getattr(self, "disabled_collections", ()))
        self.disabled_collections = []

        if restore_animation and self.asset_type in {AssetType.MODEL, AssetType.ANIMATION} and self.scene_settings.animations and self.scene_settings.active_animation_index > -1:
            self.scene_settings.active_animation_index = self.scene_settings.active_animation_index
            
        if self.asset_type == AssetType.CINEMATIC:
            self.context.scene.frame_current = self.current_frame
        else:
            self.context.scene.frame_set(self.current_frame, subframe=self.current_subframe)
        self.restore_control_rig_settings()
                
        utils.restore_mode(self.current_mode)
        
        utils.set_local_view(self.context, self.local_views)
        
        for ob in self.marker_instancers:
            ob.instance_type = 'COLLECTION'
            
        if refresh_view_layer:
            self.context.view_layer.update()
        
    def preprocess_tags(self):
        """Tag edits to run before Tool import is called."""
        self.node_usage_set = (not self.legacy_export
                               and self.asset_type != AssetType.CINEMATIC
                               and self.has_animations
                               and self.any_node_usage_override())
        
        local_animation = (self.asset_type != AssetType.MODEL
                           or self.scene_settings.copy_referenced_tags
                           or 'model_animation_graph' in self._model_template_components())
        if local_animation and (self.node_usage_set or self.scene_settings.ik_chains or
                self.exported_animations or self.scene_settings.parent_animation_graph):
            has_skeleton = self.virtual_scene.skeleton_model is not None and self.virtual_scene.skeleton_model.skeleton is not None
            
            if self.scene_settings.template_model_animation_graph:
                    
                    relative_template_path = utils.relative_path(self.scene_settings.template_model_animation_graph)
                    expected_asset_path = Path(self.tags_dir, self.asset_path_relative, f'{self.asset_name}.model_animation_graph')
                    if not expected_asset_path.exists():
                        asset_folder = expected_asset_path.parent
                        if not asset_folder.exists():
                            asset_folder.mkdir(parents=True, exist_ok=True)
                        full_path = Path(self.tags_dir, relative_template_path)
                        if full_path.exists():
                            utils.copy_file(full_path, expected_asset_path)
                            print(f'--- Loaded model_animation_graph tag template')
            
            if self.scene_settings.parent_animation_graph:
                self.print_pre("--- Setting parent animation graph")
                with AnimationGraphTag(tag_must_exist=False) as animation:
                    animation.set_parent_graph(self.scene_settings.parent_animation_graph)

            if self.node_usage_set and has_skeleton:
                self.print_pre("--- Setting node usages")
                usage_names = (
                    ('pedestal', 'pedestal'), ('physics_control', 'physics control'),
                    ('camera_control', 'camera control'), ('origin_marker', 'origin marker'),
                    ('left_clavicle', 'left clavicle'), ('left_upperarm', 'left upperarm'),
                    ('pose_blend_pitch', 'pose blend pitch'), ('pose_blend_yaw', 'pose blend yaw'),
                    ('pelvis', 'pelvis'), ('left_foot', 'left foot'),
                    ('right_foot', 'right foot'), ('damage_root_gut', 'damage root gut'),
                    ('damage_root_chest', 'damage root chest'), ('damage_root_head', 'damage root head'),
                    ('damage_root_left_shoulder', 'damage root left shoulder'),
                    ('damage_root_left_arm', 'damage root left arm'),
                    ('damage_root_left_leg', 'damage root left leg'),
                    ('damage_root_left_foot', 'damage root left foot'),
                    ('damage_root_right_shoulder', 'damage root right shoulder'),
                    ('damage_root_right_arm', 'damage root right arm'),
                    ('damage_root_right_leg', 'damage root right leg'),
                    ('damage_root_right_foot', 'damage root right foot'),
                )
                if self.corinth:
                    usage_names += (('left_hand', 'left hand'), ('right_hand', 'right hand'),
                                    ('weapon_ik', 'weapon ik'))
                usages_by_node = defaultdict(list)
                for attribute, usage_name in usage_names:
                    node_name = getattr(self.scene_settings, f'node_usage_{attribute}')
                    if node_name:
                        usages_by_node[node_name].append(usage_name)
                bone_names = [bone.name for bone in self.virtual_scene.skeleton_model.skeleton.animated_bones]
                with AnimationGraphTag(tag_must_exist=False) as animation:
                    animation.set_node_usages(bone_names, dict(usages_by_node))
                    animation.set_data_driven()

            if self.scene_settings.ik_chains and has_skeleton:
                self.print_pre("--- Writing IK chains")
                bone_names = [bone.name for bone in self.virtual_scene.skeleton_model.skeleton.animated_bones]
                with AnimationGraphTag(tag_must_exist=False) as animation:
                    animation.set_ik_chains(bone_names, self.scene_settings.ik_chains)
                    animation.set_data_driven()

            if self.exported_animations:
                if self.virtual_scene and self.virtual_scene.animations:
                    self.print_pre(f"--- Setting animation compression for {len(self.exported_animations)} animations")
                    with AnimationGraphTag(tag_must_exist=False) as animation:
                        animation.set_compression(
                            self.exported_animations,
                            self.scene_settings.forced_animation_compression,
                        )

        if self.asset_type == AssetType.SCENARIO:
            scenario_path = Path(self.tags_dir, utils.relative_path(self.asset_path), f"{self.asset_name}.scenario")
            if not scenario_path.exists():
                self.setup_scenario = True
                    
        if self.setup_scenario:
            # Tool has not run yet on a first export. Create the scenario at
            # this export's target rather than requiring an existing tag.
            with ScenarioMetadataTag(path=scenario_path, tag_must_exist=False) as scenario:
                self.print_pre(f"--- Setting up new scenario of type {self.scene_settings.scenario_type}")
                copied_profiles = False
                if self.project_game in {'halo4', 'halo2a'}:
                    from .halo3_scenario import find_scenario_template
                    template_path = find_scenario_template(self)
                    if template_path is not None:
                        with read_only_tags(), ScenarioMetadataTag(path=template_path) as template:
                            copied_profiles = scenario.initialize_template_starting_profiles(template)
                if copied_profiles:
                    scenario.create_default_starting_location()
                else:
                    scenario.create_default_profile()
                if self.scene_settings.scenario_type != 'solo':
                    scenario.set_scenario_type(self.scene_settings.scenario_type)
                
        if self.asset_type == AssetType.PARTICLE_MODEL and self.scene_settings.particle_uses_custom_points:
            self.print_pre("--- Adding particle emitter custom points")
            emitter_path = Path(self.asset_path, self.asset_name).with_suffix(".particle_emitter_custom_points")
            if not emitter_path.exists():
                with ParticleEmitterCustomPointsTag(path=emitter_path, tag_must_exist=False):
                    pass

    def any_node_usage_override(self):
        return (self.scene_settings.node_usage_physics_control
                or self.scene_settings.node_usage_camera_control
                or self.scene_settings.node_usage_origin_marker
                or self.scene_settings.node_usage_left_clavicle
                or self.scene_settings.node_usage_left_upperarm
                or self.scene_settings.node_usage_pose_blend_pitch
                or self.scene_settings.node_usage_pose_blend_yaw
                or self.scene_settings.node_usage_pedestal
                or self.scene_settings.node_usage_pelvis
                or self.scene_settings.node_usage_left_foot
                or self.scene_settings.node_usage_right_foot
                or self.scene_settings.node_usage_damage_root_gut
                or self.scene_settings.node_usage_damage_root_chest
                or self.scene_settings.node_usage_damage_root_head
                or self.scene_settings.node_usage_damage_root_left_shoulder
                or self.scene_settings.node_usage_damage_root_left_arm
                or self.scene_settings.node_usage_damage_root_left_leg
                or self.scene_settings.node_usage_damage_root_left_foot
                or self.scene_settings.node_usage_damage_root_right_shoulder
                or self.scene_settings.node_usage_damage_root_right_arm
                or self.scene_settings.node_usage_damage_root_right_leg
                or self.scene_settings.node_usage_damage_root_right_foot
                or self.scene_settings.node_usage_left_hand
                or self.scene_settings.node_usage_right_hand
                or self.scene_settings.node_usage_weapon_ik
                )
    
    def _memory_tool_patches(self):
        tool_path = Path(self.project_root, utils.get_tool_type()).with_suffix(".exe")
        return ToolPatcher(tool_path).import_patches(
            self.project_game,
            plane_builder=self.asset_type in {AssetType.SCENARIO, AssetType.PREFAB},
            node_order=self.asset_type.supports_animations,
        )

    def export_single_animation_events(self, sidecar_path):
        sidecar = ET.parse(Path(self.data_dir, sidecar_path))
        output = sidecar.find(".//OutputTag[@Type='model_animation_graph']")
        if output is None or not output.text or not output.text.strip():
            raise ExportCancelled("Parent sidecar has no animation graph output for frame events")

        graph_path = Path(output.text.strip()).with_suffix(".model_animation_graph")
        name = Path(bpy.data.filepath).stem.replace(":", " ")
        animation = SimpleNamespace(
            animation_events=self.scene_settings.animation_events,
            frame_start=self.context.scene.frame_start,
        )
        self.print_post("--- Adding Single Animation Frame Events")
        with AnimationGraphTag(path=graph_path) as graph:
            graph.clear_forced_compression()
            graph.events_from_blender({name: animation})

    def apply_sidecar_graph_compression(self, sidecar_path):
        sidecar = ET.parse(Path(self.data_dir, sidecar_path))
        actors_by_graph = {
            Path(self.tags_dir, actor.graph).with_suffix('.model_animation_graph'): actor
            for scene in self.cinematic_scenes for actor in scene.actor_animations
        }
        for output in sidecar.findall(".//OutputTag[@Type='model_animation_graph']"):
            if output.text and output.text.strip():
                graph_path = Path(self.tags_dir, output.text.strip()).with_suffix('.model_animation_graph')
                if graph_path.is_file():
                    with AnimationGraphTag(graph_path) as graph:
                        actor = actors_by_graph.get(graph_path)
                        if actor is None:
                            graph.clear_forced_compression()
                        else:
                            set_actor_animation_compression(graph, actor)

    def setup_sidecar_overlay_groups(self, sidecar_path):
        if (self.project_game not in {'reach', 'halo4', 'halo2a'}
                or not self.scene_settings.setup_overlay_groups):
            return
        import json
        from ..tags.animation_overlay_groups import load_state, save_state, ownership
        overrides = None
        if self.scene_settings.overlay_group_overrides:
            overrides = json.loads(Path(bpy.path.abspath(
                self.scene_settings.overlay_group_overrides)).read_text(encoding='utf-8'))
        sidecar = ET.parse(Path(self.data_dir, sidecar_path))
        paths = {output.text.strip() for output in sidecar.findall(
            ".//OutputTag[@Type='model_animation_graph']") if output.text and output.text.strip()}
        for output_path in sorted(paths):
            graph_path = Path(output_path).with_suffix('.model_animation_graph')
            if not Path(self.tags_dir, graph_path).is_file():
                continue
            with AnimationGraphTag(graph_path) as graph:
                # Use the graph's project-relative identity, including for a
                # child animation importing its parent's sidecar.
                state_path = Path(self.data_dir, graph.path).with_suffix('.overlay_groups.generated.json')
                try:
                    previous = load_state(state_path, graph.path, graph.game)
                except (ValueError, OSError) as error:
                    previous = {}
                    self.warnings.append(f'{graph.path}: overlay ownership unavailable; preserving existing groups ({error})')
                plan = graph.setup_overlay_groups(self.pose_overlays,
                    profile=self.scene_settings.overlay_group_profile,
                    previous=previous, overrides=overrides)
                records = ownership(graph.tag, plan)
                identity, game = graph.path, graph.game
                self.warnings.extend(f'{graph.path}: {warning}' for warning in plan.warnings)
            # Never claim ownership until the native document has saved.
            try:
                save_state(state_path, identity, game, records)
            except OSError as error:
                self.warnings.append(f'{identity}: could not save overlay ownership; future exports will preserve these groups ({error})')
            self.print_post(f'--- Overlay groups: {identity}: {len(plan.messages)} changes, {len(plan.warnings)} notices')

    def setup_sidecar_replacement_corrections(self, sidecar_path):
        if self.project_game != 'reach':
            return
        from ..tags.replacement_correction import sidecar_requests, load_state, save_state
        from ..granny_import.reader import GrannyReader
        from ..granny_import.native import NativeDecompressor
        sidecar = ET.parse(Path(self.data_dir, sidecar_path))
        graphs = sidecar_requests(sidecar, self.data_dir)
        reader = GrannyReader(decompress=NativeDecompressor(Path(self.project_root, 'granny2_x64.dll')))
        for graph_path, requested in graphs.items():
            if not Path(self.tags_dir, graph_path).is_file():
                continue
            with AnimationGraphTag(graph_path) as graph:
                state_path = Path(self.data_dir, graph.path).with_suffix('.replacement_nodes.generated.json')
                try:
                    previous = load_state(state_path, graph.path)
                except (ValueError, OSError) as error:
                    previous = {}
                    self.warnings.append(f'{graph.path}: replacement ownership unavailable; preserving Object corrections ({error})')
                if not previous and not any(space == 'local' for space, _ in requested.values()):
                    continue
                try:
                    update = graph.setup_replacement_corrections(requested, previous, reader.read_skeletons)
                except (ValueError, OSError) as error:
                    raise ExportCancelled(f'{graph.path}: cannot calculate replacement corrections: {error}') from error
                identity = graph.path
            # A failed graph save must never claim ownership of new records.
            try:
                save_state(state_path, identity, update.owned)
            except OSError as error:
                self.warnings.append(f'{identity}: could not save replacement ownership; future Object exports will preserve these records ({error})')
            if update.changed:
                self.print_post(f'--- Replacement corrections: {identity}: {len(update.changed)} animations updated')

    def validate_sidecar_animation_aliases(self, sidecar_path):
        for warning in self.sidecar.validate_existing_animation_aliases(Path(self.data_dir, sidecar_path)):
            if warning not in self.warnings:
                self.warnings.append(warning)

    def tool_import_simple(self, sidecar_path):
        self.validate_sidecar_animation_aliases(sidecar_path)
        self.apply_sidecar_graph_compression(sidecar_path)
        import_failed, error = utils.run_tool_sidecar(
            [
                "import",
                sidecar_path,
            ],
            self.export_settings.event_level,
            tool_patches=self._memory_tool_patches(),
        )
        
        if import_failed:
            print("")
            utils.print_box("ERROR EXPLANATION")
            print("")
            if error:
                print(error)
                print("")
                print("+" * len(error))
            else:
                dev_message = "Tool failed but the developer hasn't seen this error before. Please share it with him so it can be documented!"
                print(dev_message)
                print("")
                print("+" * len(dev_message))
            raise ExportCancelled("Export failed due to Tool assertion. See above")
        self.apply_sidecar_graph_compression(sidecar_path)
        self.setup_sidecar_replacement_corrections(sidecar_path)
        self.setup_sidecar_overlay_groups(sidecar_path)
    
    def invoke_tool_import(self):
        if self.export_settings.export_mode == 'TAGS':
            self.validate_sidecar_animation_aliases(self.sidecar_path)
            if self.asset_type == AssetType.MULTI_PREFAB:
                self.sidecar.ensure_prefab_lighting_output()
        if self.has_no_virtual_scene:
            structure = [name for name in self.regions if name.lower() != "shared"]
            design = []
        else:
            structure = self.virtual_scene.structure
            design = self.virtual_scene.design
            
        # if self.is_child_asset:
        #     sidecar_importer = SidecarImport(self.parent_asset_path, self.parents_asset_name, self.asset_type, self.sidecar.parent_sidecar_relative, self.scene_settings, self.export_settings, self.selected_bsps, self.corinth, structure, self.tags_dir, self.selected_actors, self.cinematic_scene, self.active_animation)
        # else:
        
        # Check for missing render regions
        may_need_empty_region_perms = self.corinth and self.is_model
        if may_need_empty_region_perms:

            collision_regions = set(self.collision_physics_regions_perms.keys())
            render_regions = set(self.render_regions_perms.keys())

            empty_region_names = collision_regions - render_regions

            empty_region_perms = {region: set(self.collision_physics_regions_perms[region])for region in empty_region_names}
        
        sidecar_importer = SidecarImport(self.asset_path, self.asset_name, self.asset_type, self.sidecar_path, self.scene_settings, self.export_settings, self.selected_bsps, self.corinth, structure, self.tags_dir, self.selected_actors, self.cinematic_scene, self.active_animation, structure, design, self.has_no_virtual_scene)
        if self.corinth and self.asset_type in {AssetType.SCENARIO, AssetType.PREFAB, AssetType.MULTI_PREFAB}:
            sidecar_importer.save_lighting_infos()
        sidecar_importer.setup_templates(self._model_template_components()
                                         if self.asset_type == AssetType.MODEL else ())
        decorator_path = None
        zero_weight_count = 0
        if self.project_game == 'reach' and self.asset_type == AssetType.DECORATOR_SET:
            decorator_path = Path(self.tags_dir, self.asset_path_relative, self.asset_name + '.decorator_set')
            if decorator_path.is_file():
                with DecoratorSetTag(path=decorator_path, tag_must_exist=True) as decorator_set:
                    zero_weight_count = decorator_set.all_zero_placement_weight_count()
        physics_materials = None
        physics_mass = None
        if self.project_game == 'reach' and self.asset_type in {AssetType.MODEL, AssetType.MULTI_MODEL}:
            from .physics_materials import PhysicsMaterials
            physics_materials = PhysicsMaterials(
                Path(self.tags_dir, self.asset_path_relative, self.asset_name).with_suffix('.physics_model'),
                self.tags_dir, Path(self.data_dir, self.sidecar_path))
            if 'physics_model' in self._model_template_components():
                from .reach_physics_mass import ReachPhysicsMass
                template = self.scene_settings.template_physics_model
                physics_mass = ReachPhysicsMass(
                    Path(self.tags_dir, self.asset_path_relative, self.asset_name).with_suffix('.physics_model'),
                    self.tags_dir, Path(self.tags_dir, utils.relative_path(template)) if template else None)
        self.apply_sidecar_graph_compression(self.sidecar_path)
        
        memory_tool_patches = self._memory_tool_patches()

        reports = {}
        if (self.project_game == 'reach' and self.asset_type == AssetType.SCENARIO
                and not self.export_settings.import_suppress_errors):
            from ..legacy.wrl import import_updated_reports, report_paths, report_snapshot

            try:
                sidecar_xml = ET.parse(self.data_dir / self.sidecar_path)
            except (ET.ParseError, OSError):
                pass  # Let Tool report the invalid or missing sidecar.
            else:
                report_tags = {'scenario_structure_bsp', 'structure_design', 'structure_seams'}
                stems = {PureWindowsPath(tag.text.strip()).name for tag in sidecar_xml.iter('OutputTag')
                         if tag.get('Type') in report_tags and tag.text and tag.text.strip()}
                reports = report_snapshot(report_paths(self.project_root / 'import_errors', *sorted(stems)))
        
        tool_failed = False
        try:
            if may_need_empty_region_perms:
                # Only needed for H4+ since Reach is chill with coll/phys only region permutations
                sidecar_importer.run(empty_region_perms, tool_patches=memory_tool_patches)
            else:
                sidecar_importer.run(tool_patches=memory_tool_patches)
        except Exception:
            tool_failed = True
            raise
        finally:
            sidecar_importer.restore_lighting_infos()
            if reports and (tool_failed or sidecar_importer.import_failed or self.export_settings.import_wrl):
                import_updated_reports(reports, self.start_scene, self.rotation_correction,
                                       self.to_halo_scale, mirror=self.mirror)
            
        animation_asset = self.asset_type == AssetType.ANIMATION
        cinematic_asset = self.asset_type == AssetType.CINEMATIC
        if animation_asset or cinematic_asset or (self.asset_type == AssetType.MODEL and self.sidecar.no_top_level_tag):
            sidecar_importer.cull_unused_tags(animation_asset)
        elif self.asset_type == AssetType.SCENARIO and self.export_settings.force_imposter_policy_never:
            sidecar_importer.cull_imposter_defs()
            
        if sidecar_importer.import_failed:
            print("")
            utils.print_box("ERROR EXPLANATION")
            print("")
            if sidecar_importer.error:
                print(sidecar_importer.error)
                print("")
                print("+" * len(sidecar_importer.error))
            else:
                dev_message = "Tool failed but the developer hasn't seen this error before. Please share it with him so it can be documented!"
                print(dev_message)
                print("")
                print("+" * len(dev_message))
            raise ExportCancelled("Export failed due to Tool assertion. See above")

        if physics_materials is not None:
            physics_materials.apply()
            from .reach_physics_constraints import apply_world_constraints
            apply_world_constraints(physics_materials.path, self.tags_dir, Path(self.data_dir, self.sidecar_path))
        if physics_mass is not None:
            physics_mass.apply()
        if decorator_path is not None and decorator_path.is_file():
            with DecoratorSetTag(path=decorator_path, tag_must_exist=True) as decorator_set:
                decorator_set.refresh_placement_thresholds(zero_weight_count)
        self.apply_sidecar_graph_compression(self.sidecar_path)

        self.setup_sidecar_replacement_corrections(self.sidecar_path)
        self.setup_sidecar_overlay_groups(self.sidecar_path)

        if (self.asset_type == AssetType.SCENARIO
                and self.project_game in {'halo3', 'halo3odst'}
                and not self.export_settings.preserve_non_asset_bsps):
            scenario_path = Path(self.tags_dir, self.asset_path_relative,
                                 self.asset_name).with_suffix('.scenario')
            bsp_paths = [Path(self.asset_path_relative, bsp).with_suffix('.scenario_structure_bsp')
                         for bsp in structure]
            with ScenarioDocument(scenario_path, tags_root=self.tags_dir,
                                  game=self.project_game, must_exist=True) as scenario:
                removed = scenario.retain_structure_bsps(bsp_paths)
            if removed:
                self.print_post(f"--- Removed {removed} structure BSP references outside this asset export")
            
            
    def print_pre(self, txt):
        if not self.pre_title_printed:
            print("\n\nTags Pre-Process")
            print("-----------------------------------------------------------------------\n")
            self.pre_title_printed = True
            
        print(txt)
        
    def print_post(self, txt):
        if not self.post_title_printed:
            print("\n\nTags Post-Process")
            print("-----------------------------------------------------------------------\n")
            self.post_title_printed = True
            
        print(txt)
            
    def update_scenario_skies(self):
        if self.asset_type != AssetType.SCENARIO or not self.scene_settings.skies_authored_from_blender:
            return
        scenario_path = Path(self.tags_dir, self.asset_path_relative, self.asset_name).with_suffix('.scenario')
        from ..tools.set_sky_permutation_index import write_asset_sky_paths
        message = write_asset_sky_paths(self.scene_settings, scenario_path, self.tags_dir, self.project_game)
        self.print_post(f'--- {message}')

    def export_scenario_decals(self):
        if self.asset_type == AssetType.SCENARIO and self.scene_settings.decals_from_blender:
            game = utils.get_project(self.scene_settings.scene_project).game
            self.print_post(f"--- Writing {len(self.decals)} decal placements")
            export_decals(self.decals,
                          scenario_path=Path(self.asset_path_relative, self.asset_name).with_suffix('.scenario'),
                          tags_root=self.tags_dir, game=game, new_scenario=self.setup_scenario)

    def export_scenario_marker_tags(self):
        if self.asset_type != AssetType.SCENARIO:
            return
        game = utils.get_project(self.scene_settings.scene_project).game
        existing_scenario = (game in {'halo3', 'halo3odst', 'halo2a'} and not self.setup_scenario)
        existing_reach_scenario = game == 'reach' and not self.setup_scenario
        export_scenario_objects(context=self.context, object_scope=self.object_scope,
                                scenario_path=Path(self.asset_path_relative, self.asset_name).with_suffix('.scenario'),
                                tags_root=self.tags_dir, game=game, new_scenario=self.setup_scenario)
        export_scenario_markers(self.scenario_markers,
                                scenario_path=Path(self.asset_path_relative, self.asset_name).with_suffix('.scenario'),
                                tags_root=self.tags_dir, game=game,
                                clear_player_starts=self.scene_settings.player_starts_from_blender,
                                clear_cutscene_flags=self.scene_settings.cutscene_flags_from_blender,
                                preserve_player_starts=((game == 'halo2a' and existing_scenario)
                                    or getattr(self, 'halo3_scenario_preservation', None) is not None
                                    or existing_reach_scenario),
                                preserve_imported_flags=(existing_scenario and game != 'halo2a') or existing_reach_scenario)
        if self.scene_settings.camera_points_from_blender:
            export_camera_points(context=self.context, object_scope=self.object_scope,
                                 scenario_path=Path(self.asset_path_relative, self.asset_name).with_suffix('.scenario'),
                                 tags_root=self.tags_dir, game=game)
        if self.scene_settings.cubemap_points_from_blender:
            from ..tools.scenario.cubemaps import export_markers
            export_markers(context=self.context, object_scope=self.object_scope,
                           scenario_path=Path(self.asset_path_relative, self.asset_name).with_suffix('.scenario'),
                           tags_root=self.tags_dir, game=game)
        if self.scene_settings.decorators_from_blender:
            export_decorators(self.corinth, self.decorator_placements, context=self.context,
                              scenario_path=Path(self.asset_path_relative, self.asset_name).with_suffix('.scenario'),
                              tags_root=self.tags_dir, game=game, new_scenario=self.setup_scenario)

    def write_vehicle_suspension(self, path=''):
        if not self.suspension_animations:
            return
        self.print_post(f"--- Writing vehicle suspension data for {len(self.suspension_animations)} suspension animation{'s' if len(self.suspension_animations) > 1 else ''}")
        updates = {
            label: VehicleSuspensionUpdate(
                marker_name=value.suspension_marker.nwo.marker_model_group,
                extension_depth=value.suspension_extension_depth,
                compression_depth=value.suspension_compression_depth,
                destroyed_region_name=value.suspension_destroyed_region_name,
                destroyed_extension_depth=value.suspension_destroyed_extension_depth,
                destroyed_compression_depth=value.suspension_destroyed_compression_depth,
            )
            for label, value in self.suspension_animations.items()
        }
        with AnimationGraphTag(path) as animation:
            missing = animation.update_vehicle_suspension(updates)
        for name in sorted(missing):
            warning = f"{name}: no matching vehicle suspension entry in the compiled animation graph"
            if self.project_game == 'halo1':
                warning += ". Bind the animation to its physics mass point in the graph"
            utils.print_warning(warning)

    def postprocess_tags(self):
        """Tag edits to run after Tool import is called."""
        child_template = None
        if self.asset_type == AssetType.SCENARIO and self.setup_scenario and self.project_game in {'halo4', 'halo2a'}:
            from .halo3_scenario import find_scenario_template
            child_template = find_scenario_template(self)
        if child_template is None:
            self.export_scenario_decals()
            self.export_scenario_marker_tags()
        # if not self.is_child_asset:
        self._setup_model_overrides()
        
        # Set FP weapon
        if self.asset_type == AssetType.MODEL and self.scene_settings.output_weapon and self.scene_settings.use_as_fp_render_model:
            expected_weapon_path = utils.get_asset_tag("weapon", True)
            render_path = utils.get_asset_tag("render_model", True)
            if Path(expected_weapon_path).exists() and Path(render_path).exists():
                self.print_post(f"--- Setting first person render model for weapon to {utils.relative_path(render_path)}")
                with ObjectTag(path=expected_weapon_path) as weapon:
                    weapon.set_fp_weapon_render_model(render_path)
        
        if self.has_animations and self.reach_world_animations:
            self.print_post(f"--- Setting up {len(self.reach_world_animations)} world relative animation{'s' if len(self.reach_world_animations) > 1 else ''}")
            with AnimationGraphTag() as animation:
                animation.set_world_animations(self.reach_world_animations)

        if not self.legacy_export and self.has_animations and self.suspension_animations:
            self.write_vehicle_suspension()

        if self.has_animations and self.anims_for_tag_info:
            with AnimationGraphTag() as animation:
                animation.set_animation_settings(self.anims_for_tag_info)

        # Legacy imports already write inline events from their export animation data.
        if self.has_animations and not self.legacy_export and self.scene_settings.frame_events_from_blender:
            self.print_post("--- Adding Frame Events")
            with AnimationGraphTag() as animation:
                animation.events_from_blender()

        # Overlay setup runs immediately after each successful Tool import,
        # including single/child-animation imports which bypass postprocess_tags.
                    
        if self.asset_type == AssetType.SCENARIO:
            self.update_scenario_skies()
            create_debug_zone_set = (self.export_settings.create_debug_zone_set
                                     and self.project_game not in {'halo1', 'halo2'})
            preservation = (getattr(self, 'halo3_scenario_preservation', None)
                            or getattr(self, 'reach_scenario_preservation', None))
            fresh_preserved = preservation is not None and preservation.fresh
            if self.setup_scenario or create_debug_zone_set or fresh_preserved:
                lm_value = 6 if self.corinth else 3
                with ScenarioMetadataTag() as scenario:
                    if self.setup_scenario and self.project_game not in {'halo1', 'halo2'}:
                        for bsp in getattr(getattr(self, 'virtual_scene', None), 'structure', ()):
                            res = scenario.set_bsp_lightmap_res(bsp, lm_value, 0)
                            self.print_post(f"--- Setting scenario lightmap resolution to {res}")
                    if self.setup_scenario or fresh_preserved:
                        from .halo3_scenario import find_scenario_template
                        template_path = preservation.template if fresh_preserved else find_scenario_template(self)
                        if template_path is not None:
                            self.print_pre(f"--- Initializing scenario from {self.scene_settings.template_scenario}")
                            with read_only_tags(), ScenarioMetadataTag(path=template_path) as template_scenario:
                                if not fresh_preserved:
                                    scenario.copy_template_data(template_scenario)
                                if self.setup_scenario and self.project_game in {'halo4', 'halo2a'}:
                                    scenario.initialize_template_header(template_scenario)
                                    from ..tags.halo4_zone_set_templates import initialize_zone_sets
                                    count = initialize_zone_sets(scenario, template_scenario)
                                    if count:
                                        self.print_post(f"--- Initialized {count} zone sets from the scenario template")
                                if self.setup_scenario and self.project_game == 'halo4':
                                    from .halo4_cluster_templates import initialize_cluster_environment
                                    try:
                                        count = initialize_cluster_environment(scenario, template_scenario)
                                    except (ExportCancelled, OSError) as error:
                                        utils.print_warning(f"Could not copy template cluster environments: {error}")
                                    else:
                                        if count:
                                            self.print_post(f"--- Initialized cluster environments for {count} BSPs from the scenario template")
                                scenario.copy_template_globals(template_scenario, localize_inherited=fresh_preserved)

                    if create_debug_zone_set:
                        self.print_post("--- Adding debug zone set")
                        scenario.write_foundry_zone_set()

                    if (self.setup_scenario or fresh_preserved) and self.scene_settings.scenario_add_globals:
                        scenario.ensure_global_tags()

            if child_template is not None:
                from .halo4_child_scenario_templates import initialize_children
                parent_path = Path(self.tags_dir, self.asset_path_relative, f'{self.asset_name}.scenario')
                try:
                    count = initialize_children(parent_path, child_template, self.tags_dir, game=self.project_game)
                except (ExportCancelled, OSError) as error:
                    utils.print_warning(f"Could not copy child scenarios from the template: {error}")
                else:
                    if count:
                        self.print_post(f"--- Initialized {count} child scenarios from the scenario template")
                self.export_scenario_decals()
                self.export_scenario_marker_tags()
                if self.project_game == 'halo4':
                    from ..tags.halo4_ordnance_templates import initialize_ordnance
                    from ..tags.halo4_trigger_volume_templates import initialize_trigger_volumes
                    with read_only_tags():
                        template = ScenarioMetadataTag(path=child_template)
                    with template, ScenarioMetadataTag(path=parent_path) as scenario:
                        count = initialize_trigger_volumes(scenario, template)
                        if count:
                            self.print_post(f"--- Initialized {count} trigger volumes from the scenario template")
                        count = initialize_ordnance(scenario, template)
                        if count:
                            self.print_post(f"--- Initialized {count} ordnance drop sets from the scenario template")
            elif self.project_game == 'halo4' and not self.setup_scenario and self.export_settings.export_structure:
                from .halo4_cluster_templates import refresh_cluster_environment
                try:
                    with ScenarioMetadataTag() as scenario:
                        refresh_cluster_environment(scenario)
                except ExportCancelled as error:
                    utils.print_warning(f"Could not refresh Halo 4 cluster environments: {error}")

            if self.project_game == 'reach':
                with ScenarioMetadataTag() as scenario:
                    added = scenario.ensure_environment_object_palettes()
                    if added:
                        self.print_post(f"--- Added {added} environment object palette references")

            if self.export_settings.allow_proxy_decals and not self.corinth and self.any_collision_proxies:
                self.print_post(f"--- Fixing Up collision proxy surface mapping")
                with ScenarioMetadataTag() as scenario:
                    for bsp_path in scenario.get_bsp_paths():
                        with ScenarioStructureBspMetadataTag(path=utils.relative_path(bsp_path)) as bsp:
                            bsp.fix_collision_render_surface_mapping()

        light_asset = (self.project_game not in {'halo1', 'halo2'}
                       and self.export_settings.update_lighting_info
                       and (self.asset_type in {AssetType.SCENARIO, AssetType.PREFAB}
                            or (self.corinth and self.asset_type in {AssetType.MODEL, AssetType.SKY})))
        if light_asset:
            time.sleep(0.1) # fix an issue where light tag can't yet be written to
            bsps = [bsp for bsp in self.regions if bsp.lower() != "shared"]
            if self.lights or (not self.corinth and self.lightmap_regions):
                self.print_post(f"--- Writing lighting data from {len(self.lights)} light{'s' if len(self.lights) > 1 else ''}")
            export_lights(self.asset_path_relative, self.asset_name, self.lights, bsps, self.lightmap_regions,
                          mirror=self.mirror and self.project_game in {'halo3', 'halo3odst'})

        if (self.asset_type == AssetType.SCENARIO and self.scene_settings.airprobes_from_blender
                and utils.supports_game_feature('airprobes')):
            self.print_post(f"--- Writing {len(self.airprobes)} airprobe{'s' if len(self.airprobes) != 1 else ''}")
            export_airprobes(self.airprobes)
                
        # H4 and H2AMP skies use scenery tags for their structure lighting.
        if self.corinth and self.asset_type == AssetType.SKY:
            expected_scenery_path = utils.get_asset_tag("scenery", True)
            lighting_info = utils.get_asset_tag("scenario_structure_lighting_info", True)
            if expected_scenery_path and lighting_info:
                with ObjectTag(path=expected_scenery_path) as scenery:
                    scenery.set_structure_lighting(lighting_info)
                    self.print_post(f"--- Setting sky scenery lighting info to {scenery.reference_from_path(lighting_info).RelativePathWithExtension}")
                    
        if (self.asset_type == AssetType.DECORATOR_SET and self.project_game != 'halo2'
                and (self.project_game not in {'reach', 'halo4', 'halo2a'} or self.initialize_decorator_defaults)):
            with DecoratorSetTag() as decorator_set:
                added_default = decorator_set.ensure_default_type()
                if added_default is None:
                    utils.print_warning("Decorator set has not render model instances. Ensure your export contained geometry")
                elif added_default:
                    self.print_post(f"--- Adding default decorator set type")
                    if self.project_game == 'reach':
                        decorator_set.refresh_placement_thresholds()
                
                albedo_bitmap = None
                render_model_path = decorator_set.get_first_valid_render_model()
                no_texture = decorator_set.reference_texture.Path is None
                use_mesh_shader = False
                if render_model_path is not None:
                    with RenderModelMetadataTag(path=render_model_path) as render_model:
                        render_method = render_model.first_render_method()
                    if (render_method is not None
                            and render_method.ShortName not in {
                                'invalid', 'missing', 'deprecated', '_invalid'}):
                        if self.corinth:
                            with MaterialMetadataTag(path=render_method) as shader:
                                albedo_bitmap = shader.get_albedo_bitmap()
                        else:
                            with ShaderMetadataTag(path=render_method) as shader:
                                albedo_bitmap = shader.get_albedo_bitmap()
                                if no_texture:
                                    use_mesh_shader = shader.is_opaque()
                                            
                if albedo_bitmap is not None:
                    self.print_post(f"--- Setting decorator set texture to: {albedo_bitmap.RelativePathWithExtension}")
                    decorator_set.reference_texture.Path = albedo_bitmap
                    decorator_set.tag_has_changes = True
                    
                    if use_mesh_shader:
                        self.print_post(f"--- Setting decorator set render shader to solid mesh")
                        decorator_set.set_render_shader(2)
                    
                if decorator_set.reference_texture.Path is None:
                    utils.print_warning("Decorator set has no texture set in the tag. Please ensure the appropriate bitmap tag is set in the tag")
                    
        if self.asset_type == AssetType.CINEMATIC:
            
            cinematic_path = Path(self.asset_path_relative, self.asset_name)
            with CinematicTag(path=cinematic_path) as cinematic:
                term = "Created" if cinematic.tag_is_new else "Updated"
                self.print_post(f"--- {term} cinematic tag: {cinematic.tag_path.RelativePathWithExtension}")
                scenario_path = Path(self.tags_dir, self.scene_settings.cinematic_scenario)
                if self.scene_settings.cinematic_scenario.strip() and scenario_path.exists() and scenario_path.is_file():
                    # if self.is_child_asset:
                    #     cinematic.create(self.parent_asset_name, self.cinematic_scene, cinematic_scenes)
                    # else:
                    cinematic.create(self.asset_name, self.cinematic_scenes, Path(self.scene_settings.cinematic_scenario), self.scene_settings.cinematic_zone_set if self.scene_settings.cinematic_zone_set.strip() else "cinematic", self.scene_settings,
                                     preserve_unexported_scenes=self.export_settings.current_scene_only)
                    self.print_post(f"--- Linked cinematic to scenario: {self.scene_settings.cinematic_scenario}")
                    if self.scene_settings.cinematic_zone_set:
                        self.print_post(f"--- Linked to zone set: {self.scene_settings.cinematic_zone_set}")
                            
                    self.print_post(f"--- {term} cutscene flags for cinematic anchors")
                else:
                    cinematic.create(self.asset_name, self.cinematic_scenes, scene_nwo=self.scene_settings,
                                     preserve_unexported_scenes=self.export_settings.current_scene_only)
                    self.print_post(f"--- {term} cinematic tag")
                    if self.scene_settings.cinematic_scenario.strip():
                        utils.print_warning(f"Cinematic Scenario does not exist: {self.scene_settings.cinematic_scenario}")
            
            if self.export_settings.cinematic_scope != 'OBJECT':
                for cin_scene in self.cinematic_scenes:
                    if self.export_settings.current_scene_only and cin_scene.scene != self.start_scene:
                        continue
                    self.print_post(f"--- Writing cinematic scene: {cin_scene.name}")
                    self._write_qua(cin_scene)

            for actor in {a.original_tag: a for a in self.cinematic_actors_all}.values(): # dict just ensures we don't process tags twice
                actor.validate()
            self.print_post(f"--- Validated {len(self.cinematic_actors_all)} cinematic object tag{'s' if len(self.cinematic_actors_all) != 1 else ''}")
        
        # Publish the BSP and its rollback snapshot last. A failed earlier tag
        # edit can still trigger the scenario preservation context's rollback.
        if self.asset_type == AssetType.SCENARIO and self.project_game in PREFAB_GAMES:
            from ..tools.prefab_exporter import export_prefabs

            def warn_prefab(message):
                self.warnings.append(message)
                # Legacy exports print new warnings after writing tags.
                if not self.legacy_export:
                    utils.print_warning(message)

            counts = export_prefabs(
                scenario=Path(self.tags_dir, self.asset_path_relative, self.asset_name + '.scenario'),
                regions=self.selected_bsps if self.limit_bsps_to_selection else None,
                rebuilt=getattr(self, 'compiled_prefab_bsps', ()), warn=warn_prefab)
            if counts:
                self.print_post(f'--- Exported {sum(counts.values())} prefab instances in {len(counts)} BSPs')

    def _model_template_components(self):
        """Components Tool will rebuild, including child-asset content and tags-only imports."""
        sidecar = ET.parse(Path(self.data_dir, self.sidecar_path))
        components = set()
        for content in sidecar.iter('ContentObject'):
            if content.find('ContentNetwork') is None:
                continue
            tag_type = content.get('Type')
            if self.corinth:
                render = (self.export_settings.export_render or self.export_settings.export_markers
                          or self.export_settings.export_skeleton)
                enabled = {
                    'render_model': render,
                    'markers': render,
                    'skeleton': render,
                    'collision_model': self.export_settings.export_collision,
                    'physics_model': self.export_settings.export_physics,
                    'model_animation_graph': self.export_settings.export_animations != 'NONE',
                }
                if not enabled.get(tag_type, False):
                    continue
            if tag_type in {'markers', 'skeleton'}:
                tag_type = 'render_model'
            if tag_type in {'render_model', 'collision_model', 'physics_model', 'model_animation_graph'}:
                components.add(tag_type)
        return components

    def _setup_model_overrides(self):
        model_override = self.asset_type == AssetType.MODEL and any((
            self.scene_settings.template_render_model,
            self.scene_settings.template_collision_model,
            self.scene_settings.template_physics_model,
            self.scene_settings.template_model_animation_graph
            ))
        if model_override:
            local_components = ({'render_model', 'collision_model', 'physics_model', 'model_animation_graph'}
                                if self.scene_settings.copy_referenced_tags
                                else self._model_template_components())
            with ModelTag() as model:
                self.print_post(f"--- Writing model tag paths to {model.tag_path.RelativePathWithExtension}")
                model.set_model_overrides(self.scene_settings.template_render_model,
                                          self.scene_settings.template_collision_model,
                                          self.scene_settings.template_model_animation_graph,
                                          self.scene_settings.template_physics_model,
                                          local_components=local_components)
                
    def generate_imposter(self):
        if (not self.export_settings.generate_imposter
                or self.asset_type not in {AssetType.MODEL, AssetType.SKY}
                or self.project_game not in {'reach', 'halo4', 'halo2a'}):
            return

        from ..game.object_imposter import source_for
        from ..game.reach_model import object_types
        from ..tools.object_imposter import ObjectImposterRun

        kinds = ('scenery',) if self.asset_type == AssetType.SKY else (
            kind for kind in object_types(self.project_game)
            if getattr(self.scene_settings, 'output_' + kind, False))
        paths = [Path(self.tags_dir, self.asset_path_relative, self.asset_name).with_suffix('.' + kind)
                 for kind in kinds]
        if not paths:
            raise ExportCancelled('Enable an object output tag type to generate an imposter model')

        print("\n\nGenerating Imposter Model")
        print("-----------------------------------------------------------------------\n")
        try:
            path = next((path for path in paths if path.is_file()), paths[0])
            source = source_for(self.tags_dir, path, self.project_game)
            run = ObjectImposterRun(source)
            try:
                run.wait()
            except KeyboardInterrupt:
                run.cancel()
                raise
        except (OSError, ValueError, RuntimeError) as error:
            raise ExportCancelled(f'Object imposter generation failed: {error}') from error

    def lightmap(self):
        if self.export_settings.lightmap_structure and (self.asset_type == AssetType.SCENARIO or (self.corinth and self.is_model)):
            with ScenarioMetadataTag() as scenario:
                valid_bsps = scenario.get_bsp_names()
                bsps = [b for b in valid_bsps if b in self.virtual_scene.structure]
                if not self.export_settings.lightmap_all_bsps and self.export_settings.lightmap_specific_bsp not in bsps:
                    return utils.print_warning(f"Skipping Lightmap. Specified BSP [{self.export_settings.lightmap_specific_bsp}] does not exist in the scenario tag: {scenario.tag_path.RelativePathWithExtension}")
            
            run_lightmapper(
                self.corinth,
                str(Path(self.asset_path_relative, self.asset_name)),
                self.export_settings.lightmap_quality,
                self.export_settings.lightmap_quality_h4,
                self.export_settings.lightmap_all_bsps,
                self.export_settings.lightmap_specific_bsp,
                self.export_settings.lightmap_region.name if utils.pointer_ob_valid(self.export_settings.lightmap_region) else "",
                self.is_model and self.corinth,
                self.export_settings.lightmap_threads,
                bsps)
    
    def get_marker_sphere_size(self, ob):
        scale = ob.matrix_world.to_scale()
        max_abs_scale = max(abs(scale.x), abs(scale.y), abs(scale.z))
        return ob.empty_display_size * max_abs_scale * self.to_maya_scale
    
    def _set_primitive_props(self, ob, prim_type, props):
        """Measure evaluated bounds without moving the source mesh or origin.

        Return the local shape origin for the temporary export proxy. JMS boxes
        are centred. H2 capsules start at the lower sphere centre; H3 capsules
        and GR2 primitives use the bottom of their bounds.
        """
        evaluated = ob.eval_ob if ob.eval_ob is not None else ob.ob
        corners = [Vector(corner) for corner in evaluated.bound_box]
        lower = Vector(tuple(min(c[i] for c in corners) for i in range(3)))
        upper = Vector(tuple(max(c[i] for c in corners) for i in range(3)))
        origin = (lower + upper) * .5
        scale = ob.matrix_world.to_scale()
        dimensions = Vector(tuple((upper[i] - lower[i]) * abs(scale[i]) * self.to_maya_scale
                                  for i in range(3)))
        props["bungie_mesh_primitive_type"] = prim_type
        match prim_type:
            case '_connected_geometry_primitive_type_sphere':
                props["bungie_mesh_primitive_sphere_radius"] = max(dimensions) * .5
            case '_connected_geometry_primitive_type_pill':
                origin.z = lower.z
                radius = max(dimensions.x, dimensions.y) * .5
                if self.legacy_export and self.project_game not in {'halo3', 'halo3odst'} and abs(scale.z) > 0:
                    origin.z += radius / (abs(scale.z) * self.to_maya_scale)
                props["bungie_mesh_primitive_pill_radius"] = radius
                props["bungie_mesh_primitive_pill_height"] = dimensions.z
            case '_connected_geometry_primitive_type_box':
                if not self.legacy_export:
                    origin.z = lower.z
                props["bungie_mesh_primitive_box_width"] = dimensions.x
                props["bungie_mesh_primitive_box_length"] = dimensions.y
                props["bungie_mesh_primitive_box_height"] = dimensions.z
        return origin
    
    def _setup_skylights(self, props):
        if not self.sky_lights: return props
        lightGen_colors = []
        lightGen_directions = []
        lightGen_solid_angles = []
        
        self.sky_lights.sort(key=utils.skylight_sort_key)
        
        self.sun = self.sky_lights[-1]

        for ob in self.sky_lights:
            down = Vector((0, 0, 1))
            mat = utils.halo_transforms(ob)
            down.rotate(mat.to_quaternion())
            lightGen_colors.extend(ob.data.color[:])
            lightGen_directions.extend(down.to_tuple())
            lightGen_solid_angles.append(ob.data.energy)
            
        props['lightGen_colors'] = " ".join(map(utils.jstr, lightGen_colors))
        props['lightGen_directions'] = " ".join(map(utils.jstr, lightGen_directions))
        props['lightGen_solid_angles'] = " ".join(map(utils.jstr, lightGen_solid_angles))
        props['lightGen_samples'] = len(self.sky_lights) - 1
        
        props['sun_size'] = self.scene_settings.sun_size
        props['sun_intensity'] = self.sun.data.energy * 2
        props['sun_color'] = self.sun.data.color[:]
            
        props['uber_light_sun'] = not self.scene_settings.sun_as_vmf_light
        props['sun_bounce_ratio'] = self.scene_settings.sun_bounce_scale
        props['sky_light_bounce_ratio'] = self.scene_settings.skylight_bounce_scale
        
        return props
    
    def make_default_render(self, name="default_render"):
        mesh = bpy.data.meshes.new(name)
        mesh.from_pydata(vertices=[(1, 0, 0), (0, 1, 0), (0, 0, 1)], edges=[], faces=[[0, 1, 2]])
        real_ob = bpy.data.objects.new(mesh.name, mesh)
        self.temp_objects.add(real_ob)
        ob = utils.ExportObject()
        ob.ob = real_ob
        ob.eval_ob = real_ob.evaluated_get(self.depsgraph)
        ob.data = mesh
        ob.material_slots = real_ob.material_slots
        ob.name = real_ob.name
        ob.matrix_world = Matrix.Identity(4)
        ob.type = 'MESH'
        ob.nwo = real_ob.nwo
        ob.collection_region = self.default_region
        ob.nwo.collection_permutation = self.default_permutation
        ob.parent = self.main_armature
        ob.parent_type = 'OBJECT'
        self.temp_meshes.add(ob.data)
        return ob
    
def decorator_int(ob):
    match ob.nwo.decorator_lod:
        case "high":
            return 1
        case "medium":
            return 2
        case "low":
            return 3
        case _:
            return 4

def any_render_materials(mesh: bpy.types.Mesh):
    for mat in mesh.materials:
        if mat is None:
            continue
        
        if mat.nwo.RenderMaterial:
            return True
    
    return False
