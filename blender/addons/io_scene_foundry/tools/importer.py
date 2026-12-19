from ..animation_events import set_animation_enum
from ..bitmap_color_space import DATA, set_bitmap_color_space
from ..file_browser import MAX_FILTER_LENGTH, tag_file_filter


from collections import defaultdict
from enum import Enum
from math import radians
import json
import os
from pathlib import Path, PureWindowsPath
import re
from tempfile import TemporaryDirectory
import time
import traceback
import zlib
from uuid import uuid4
import bmesh
import bpy
import bpy.props
from mathutils import Color, Quaternion, Vector, Matrix, Euler

import numpy as np

from ..tags import connected_geometry
from .. import import_transform
from ..mcc_customization import (customization_signature, interface_settings, player_character,
                                 read_settings)
from ..tags.player_customization import resolve_player_customization

from ..tags.cinematic import CinematicCameraDocument
from ..tags.cinematic_scene import NativeCinematicSceneTag
from ..tags.cinematic_root import NativeCinematicTag
from ..tags.cinematic_import import cinematic_animation_shots, apply_cinematic_actor_settings
from ..tags.cinematic_lighting import place_cinematic_dynamic_lights
from ..tags.animation_graph import AnimationGraphTag

from ..tags.decorator_set import DecoratorSetTag
from ..tags.decal_system import DecalSystemCorinthTag, DecalSystemTag

from ..tags.polyart import PolyArtTag

from ..tags.structure_lighting import ScenarioStructureLightingInfoTag

from ..tags.structure_design_blender import StructureDesignTag

from ..tags.globals import FPARMS, GlobalsTag
from ..game.camera_fov import read_cinematic_film_aperture

from ..tags.backend import ImportInfoSource, TagDocument, read_only_tags
from ..tags.prefab import PrefabTag
from ..tags.prefab_sync import PREFAB_GAMES, import_snapshot, resolve_wrapper
from ..tags.scenario import ScenarioMetadataTag
from ..tags.sky_blender import SkyTag

from .animation.generate_frames import FrameGenerator

from ..legacy.biped_controller import ensure_controller
from ..legacy.jma import JMA
from ..legacy.import_info import add_shader_path, bsp_game_object_paths, bsp_shader_paths
from ..ui.panel.cinematic import bake_vis_to_keyframes

from ..tags.object import ObjectDocument, circular_aiming_for_graph
from ..tags.ai import AI_TAG_EXTENSIONS, AIUnitDocument
from ..tags.object_blender import ObjectTag
from ..tags.particle_model import ParticleModelTag
from ..tags.scenario_structure_bsp import ScenarioStructureBspTag
from ..tags.animation import AnimationTag
from ..tags.animation_names import convert_animation_name_for_project, LEGACY_GAMES, REACH_PLUS_GAMES
from ..tags.pca_blender import PCAAnimationTag
from ..tags.render_model_blender import RenderModelTag
from ..tags.physics_blender import PhysicsTag
from ..tags.model import ChildObject, ModelDocument, RenderModelOverrideType
from ..tags.model_blender import ModelTag
from ..tools.mesh_to_marker import convert_to_marker
from ..tags.bitmap import bitmap_to_image, clear_path_cache
from ..tags.detail_mip_fade import import_mips
from ..tags.camera_track import CameraTrackTag
from ..tags.collision_blender import CollisionTag
from ..tools.clear_duplicate_materials import clear_duplicate_materials
from ..tools.first_person_weapon import first_person_weapon_paths, record_first_person_weapon
from ..tools.property_apply import apply_props_material, apply_props_material_data, apply_prefix_bulk
from ..tools.rigging import HaloRig, aim_pitch_name, aim_yaw_name, ensure_imported_control_shapes, pedestal_name
from ..tools.rigging.create_rig import bake_imported_actions_to_control_rig
from ..tools.shader_finder import find_shaders
from ..tools.shader_reader import tag_to_nodes
from ..constants import (
    DECORATOR_PREVIEW_MATERIAL_KEY,
    FORCED_SHADER_PERMUTATION,
    IDENTITY_MATRIX,
    IMPORT_TEMPLATE_DEFAULT,
    IMPORT_TEMPLATE_EVERYTHING,
    IMPORT_TEMPLATE_ITEMS,
    IMPORT_TEMPLATE_REIMPORT,
    IMPORT_TEMPLATE_VIEWING,
    OBJECT_TAG_EXTS,
    VALID_MESHES,
    WU_SCALAR,
    face_prop_game_supported,
)
from ..tags.connected_material import GameFunctionType, game_functions
from ..tags.function_driver import (CHANGE_COLOR_PROPERTIES,
                                    OBJECT_FUNCTIONS_PROPERTY, VARIANT_DEFAULT_PROPERTY,
                                    bind_property_driver, evaluate_scalar_expression, object_function_expression,
                                    passthrough_clamp, refresh_driver_dependencies)
from .. import utils, foundry_output
from ..coordinate_system import CoordinateSystem
from .model_to_instance import ModelInstance
from ..game_capabilities import instance_proxy_types
from .import_mesh import make_mesh_editable
from functools import partial, wraps

IMPORT_DIALOG_WIDTH = 600
BIPED_CONTROLLER_NAME = "Add Biped Controller"
BIPED_CONTROLLER_DESCRIPTION = "Add a controller bone for editing root motion in Halo CE through Halo 3: ODST"
UNIT_TAG_EXTENSIONS = ('.biped', '.vehicle', '.giant')

def _hand_marker_names(marker_names, side):
    """Recognize spaced and underscored hand names, including species suffixes."""
    return tuple(name for name in marker_names
                 if name.lower().replace('_', ' ').split()[:2] == [side, 'hand'])


def set_imported_face_prop_colors(starting_meshes):
    """Apply the Add menu's color sequence after import joins and consolidation."""
    for mesh in bpy.data.meshes:
        if mesh in starting_meshes:
            continue
        for index, prop in enumerate(mesh.nwo.face_props, start=1):
            prop.color = utils.random_color(index)


def make_imported_meshes_editable(starting_meshes):
    """Process each new mesh once, including proxies and collection instances."""
    for mesh in bpy.data.meshes:
        if mesh not in starting_meshes:
            make_mesh_editable(mesh)


def _matching_marker_name(preferred, fallback, marker_names):
    """Use the tag marker, then the expected marker or a matching hand variant."""
    marker_names = tuple(marker_names)
    if preferred and preferred in marker_names:
        return preferred
    if fallback in marker_names:
        return fallback
    words = (fallback or '').lower().replace('_', ' ').split()
    if words[:2] in (['right', 'hand'], ['left', 'hand']):
        return next(iter(_hand_marker_names(marker_names, words[0])), fallback)
    return fallback


def _selected_weapon_parent(context):
    selected = [ob for ob in context.selected_objects if ob.type == 'ARMATURE']
    return context.object if context.object in selected else next(iter(selected), None)


def _attachment_markers(objects):
    """Keep the first visible marker in each group, falling back to hidden ones."""
    markers = {}
    for ob in objects:
        if ob.type != 'EMPTY' or not ob.nwo.marker_model_group:
            continue
        name = ob.nwo.marker_model_group
        current = markers.get(name)
        if current is None or (not current.visible_get() and ob.visible_get()):
            markers[name] = ob
    return markers


def _first_attachment_marker_name(candidates, markers):
    matching = [name for name in candidates if name and name in markers]
    if hasattr(markers, 'get'):
        return next((name for name in matching if markers[name].visible_get()), next(iter(matching), ''))
    return next(iter(matching), '')


def _armature_attachment_markers(armature):
    objects = []
    for ob in armature.children_recursive:
        if ob.type != 'EMPTY' or not ob.nwo.marker_model_group:
            continue
        parent = ob.parent
        while parent is not None and parent.type != 'ARMATURE':
            parent = parent.parent
        if parent == armature:
            objects.append(ob)
    return _attachment_markers(objects)


def _weapon_attachment_markers(game, parent_names, gun_names, hand='', gun='', stow='', secondary=False, *, left_hand=False):
    """Resolve tag names first, then try the marker conventions of every game."""
    legacy = game in {'halo1', 'halo2', 'halo3', 'halo3odst'}
    if secondary and game != 'halo1':
        parent_candidates = (stow, 'weapon_back', 'weapon_thigh', 'weapon_hip', 'weapon_stow')
        gun_candidates = ('weapon_stow_anchor', 'weapon_stow')
    else:
        defaults = ('right hand', 'right_hand', 'primary_weapon') if game == 'halo1' else (
            ('right_hand', 'primary_weapon', 'right hand') if legacy else
            ('primary_weapon', 'right_hand', 'right hand'))
        hand_side = 'left' if left_hand or (hand or '').lower().replace('_', ' ').split()[:2] == ['left', 'hand'] else 'right'
        if hand_side == 'left':
            defaults = ('left hand', 'left_hand') if game == 'halo1' else ('left_hand', 'left hand')
            if game != 'halo1':
                defaults = (*defaults, 'secondary_weapon') if legacy else ('secondary_weapon', *defaults)
        parent_candidates = (hand, *defaults, *_hand_marker_names(parent_names, hand_side))
        gun_side = 'left' if (gun or '').lower().replace('_', ' ').split()[:2] == ['left', 'hand'] else 'right'
        gun_candidates = () if game == 'halo1' else (
            gun, f'{gun_side}_hand', f'{gun_side} hand', 'primary_weapon', *_hand_marker_names(gun_names, gun_side))
    parent = _first_attachment_marker_name(parent_candidates, parent_names)
    child = _first_attachment_marker_name(gun_candidates, gun_names)
    return parent, child


_vehicle_seat_enum_cache = {}


def _vehicle_import_path(operator):
    path = Path(operator.filepath) if operator.filepath else None
    if path is not None and path.suffix.lower() == '.vehicle':
        return path
    for file in operator.files:
        path = Path(operator.directory) / file.name
        if path.suffix.lower() == '.vehicle':
            return path
    return None


def _vehicle_seat_variant(vehicle, model, variant):
    variant = variant.lower() if variant and variant != 'all_variants' else ''
    if variant:
        return variant
    return vehicle.get_default_variant() or next(iter(model.get_model_variants()), '')


def _vehicle_child_seats(vehicle, child):
    if child.child_object is None:
        return []
    try:
        with ObjectDocument(child.child_object.Filename, tags_root=vehicle.tags_root,
                            game=vehicle.game, must_exist=True) as document:
            return document.get_vehicle_seats()
    except (ValueError, TypeError, RuntimeError, OSError):
        return []


def _vehicle_seat_choices(vehicle, variant, include_children):
    choices = [(str(index), label or f'Seat {index + 1}', marker)
               for index, (label, marker) in enumerate(vehicle.get_vehicle_seats())]
    if not include_children or vehicle.game == 'halo1':
        return choices
    model_path = vehicle.get_model_tag_path_full()
    if not model_path:
        return choices
    try:
        with ModelDocument(model_path, tags_root=vehicle.tags_root, game=vehicle.game, must_exist=True) as model:
            variant = _vehicle_seat_variant(vehicle, model, variant)
            for child_index, child in enumerate(model.get_variant_children(variant)):
                for seat_index, (label, marker) in enumerate(_vehicle_child_seats(vehicle, child)):
                    name = child.child_object.ShortName
                    choices.append((f'child:{child_index}:{seat_index}',
                                    f"{label or f'Seat {seat_index + 1}'} ({name})", marker))
    except (ValueError, TypeError, RuntimeError, OSError):
        pass
    return choices


def vehicle_seat_items(operator, context):
    path = _vehicle_import_path(operator)
    empty = [('none', 'No Seats', 'The vehicle tag has no available seats', 0)]
    if path is None or not path.is_file():
        return empty
    variant = getattr(operator, 'tag_variant', '')
    include_children = getattr(operator, 'import_variant_children', False)
    key = (str(path.resolve()), path.stat().st_mtime_ns, variant, include_children)
    if key not in _vehicle_seat_enum_cache:
        items = empty
        for project in utils.get_prefs().projects:
            root = Path(project.tags_directory).resolve()
            try:
                path.resolve().relative_to(root)
            except ValueError:
                continue
            try:
                with ObjectDocument(path.resolve(), tags_root=root, game=project.game, must_exist=True) as vehicle:
                    choices = _vehicle_seat_choices(vehicle, variant, include_children)
                    items = [(identifier, label,
                              f'Marker: {marker}' if marker else 'This seat has no attachment marker', index)
                             for index, (identifier, label, marker) in enumerate(choices)] or empty
            except (ValueError, TypeError, RuntimeError, OSError):
                pass
            break
        # Keep enum strings alive for Blender's dynamic enum properties.
        _vehicle_seat_enum_cache[key] = items
    return _vehicle_seat_enum_cache[key]


def draw_vehicle_seat_options(operator, layout, context=None):
    context = context or bpy.context
    if _selected_weapon_parent(context) is None or _vehicle_import_path(operator) is None:
        return
    box = import_options_box(layout, "Vehicle Seat")
    box.prop(operator, "attach_selected_biped_to_vehicle")
    row = box.row()
    row.enabled = operator.attach_selected_biped_to_vehicle
    row.prop(operator, "vehicle_seat")


def draw_weapon_attachment_options(operator, layout, context=None):
    context = context or bpy.context
    if _selected_weapon_parent(context) is None:
        return
    box = import_options_box(layout, "Weapon Attachment")
    box.prop(operator, "attach_weapon_to_selected_armature")
    row = box.row()
    row.enabled = operator.attach_weapon_to_selected_armature
    project = render_lod_source_project(operator)
    if project is not None and project.game != 'halo1':
        row.prop(operator, "weapon_secondary")


legacy_model_formats = '.jms', '.ass'
IMPORT_SHADER_EXTENSIONS = utils.shader_exts + (
    '.shader_model', '.shader_environment', '.shader_transparent_chicago',
    '.shader_transparent_chicago_extended', '.shader_transparent_generic',
    '.shader_transparent_glass', '.shader_transparent_meter',
    '.shader_transparent_plasma', '.shader_transparent_water',
)
# Group related shader classes to fit Blender's combined filter length limit.
IMPORT_SHADER_FILTER = (
    '*.material;*.shader;*.shader_black;*.shader_cor*;*.shader_cus*;*.shader_d*;'
    '*.shader_env*;*.shader_f*;*.shader_g*;*.shader_h*;*.shader_m*;*.shader_s*;'
    '*.shader_terr*;*.shader_tr*;*.shader_water'
)
legacy_animation_formats = '.jmm', '.jma', '.jmt', '.jmz', '.jmv', '.jmw', '.jmo', '.jmr', '.jmrx'
legacy_poop_prefixes = '%', '+', '-', '?', '!', '>', '*', '&', '^', '<', '|',
legacy_frame_prefixes = "frame_", "frame ", "bip_", "bip ", "b_", "b "
DECORATOR_INSTANCER_GROUP = "Instanced Decorators"
DECORATOR_INSTANCER_VERSION = 3
_REACH_DECORATOR_PREVIEW_VERSION = 1  # Resolve instance names in each render model.
DECORATOR_ATTR_NORMAL = "normal"
DECORATOR_ATTR_INFO = "decorator_info"
DECORATOR_ATTR_SCALE = "decorator_scale"
DECORATOR_ATTR_TINT = "decorator_tint"

IMPORT_TEMPLATE_VALUES = {
    IMPORT_TEMPLATE_EVERYTHING: {
        "tag_render": True,
        "tag_markers": True,
        "tag_collision": True,
        "tag_physics": True,
        "tag_animation": True,
        "tag_import_lights": True,
        "tag_import_attachments": True,
        "build_blender_materials": True,
        "setup_as_asset": True,
        "from_vert_normals": False,
        "import_variant_children": True,
        "import_biped_weapon": True,
        "tag_bsp_import_geometry": True,
        "tag_bsp_skip_structure_merge": False,
        "tag_bsp_merge_render_collision": True,
        "tag_bsp_render_only": False,
        "tag_import_design": True,
        "tag_scenario_import_objects": True,
        "tag_scenario_import_markers": True,
        "tag_scenario_import_decals": True,
        "tag_scenario_import_decorators": True,
    },
    IMPORT_TEMPLATE_REIMPORT: {
        "tag_render": True,
        "tag_markers": True,
        "tag_collision": True,
        "tag_physics": True,
        "tag_animation": True,
        "tag_import_lights": True,
        "tag_import_attachments": False,
        "build_blender_materials": False,
        "setup_as_asset": True,
        "from_vert_normals": False,
        "import_variant_children": True,
        "import_biped_weapon": False,
        "tag_bsp_import_geometry": True,
        "tag_bsp_skip_structure_merge": False,
        "tag_bsp_merge_render_collision": True,
        "tag_bsp_render_only": False,
        "tag_import_design": True,
        "tag_scenario_import_objects": False,
        "tag_scenario_import_markers": False,
        "tag_scenario_import_decals": False,
        "tag_scenario_import_decorators": False,
    },
    IMPORT_TEMPLATE_VIEWING: {
        "tag_render": True,
        "tag_markers": True,
        "tag_collision": False,
        "tag_physics": False,
        "tag_animation": False,
        "tag_import_lights": True,
        "tag_import_attachments": True,
        "build_blender_materials": True,
        "setup_as_asset": False,
        "from_vert_normals": False,
        "import_variant_children": True,
        "import_biped_weapon": False,
        "tag_bsp_import_geometry": True,
        "tag_bsp_skip_structure_merge": False,
        "tag_bsp_merge_render_collision": True,
        "tag_bsp_render_only": True,
        "tag_import_design": False,
        "tag_scenario_import_objects": True,
        "tag_scenario_import_markers": True,
        "tag_scenario_import_decals": True,
        "tag_scenario_import_decorators": True,
    },
}

MODEL_IMPORT_TYPES = {
    "model",
    "biped",
    "crate",
    "creature",
    "device_control",
    "device_dispenser",
    "effect_scenery",
    "equipment",
    "giant",
    "device_machine",
    "projectile",
    "scenery",
    "spawner",
    "sound_scenery",
    "device_terminal",
    "vehicle",
    "weapon",
}

TEMPLATED_IMPORT_TYPES = MODEL_IMPORT_TYPES | {
    "render_model",
    "gbxmodel",
    "sky",
    "scenario",
    "scenario_structure_bsp",
    "prefab",
}

TEMPLATED_IMPORT_SCOPES = {
    "model",
    "object",
    "render_model",
    "sky",
    "scenario",
    "scenario_structure_bsp",
    "prefab",
}

def apply_import_template(operator, template):
    values = IMPORT_TEMPLATE_VALUES.get(template)
    if values is None:
        return

    for prop_name, value in values.items():
        if hasattr(operator, prop_name):
            setattr(operator, prop_name, value)

def configure_dropped_object_marker(marker, scene_nwo, tag_path):
    """Choose the placement type using the destination game's export support."""
    if scene_nwo.asset_type != 'scenario':
        return
    from ..legacy.references import ASS_GAMES, ass_game_object_extensions
    from ..tags.scenario_objects import object_types, object_fields

    game = utils.get_game(scene_nwo.scene_project, use_external=False)
    extension = Path(tag_path).suffix.casefold()
    block = next((block for block, _, tag_type, _ in object_types(game)
                  if extension == '.' + tag_type), None)
    if block is None:
        return
    preference = getattr(utils.get_prefs(), 'default_dragged_object_type', 'game_object')
    unsupported = game == 'halo1' or (game in ASS_GAMES and extension not in ass_game_object_extensions(game))
    if preference != 'scenario_object' and not unsupported:
        return

    marker.nwo.marker_type = '_connected_geometry_marker_type_scenario_object'
    marker.nwo.scenario_object_type = block
    marker.nwo['scenario_object_native_axes'] = True
    marker.empty_display_type = 'ARROWS'
    for field in object_fields(game, block):
        if field.path[-1] == 'variant name':
            setattr(marker.nwo, field.property_name(), marker.nwo.marker_game_instance_tag_variant_name)


def import_template_update(self, context):
    apply_import_template(self, self.import_template)

def import_template_applies(operator):
    import_type = getattr(operator, "import_type", "")
    if import_type:
        return import_type in TEMPLATED_IMPORT_TYPES

    scope = getattr(operator, "scope", "")
    if not scope:
        return True

    return any(item in scope for item in TEMPLATED_IMPORT_SCOPES)

def set_default_import_template(operator):
    if not import_template_applies(operator):
        return

    template = getattr(utils.get_prefs(), "default_import_template", IMPORT_TEMPLATE_DEFAULT)
    if template != IMPORT_TEMPLATE_DEFAULT and template not in IMPORT_TEMPLATE_VALUES:
        template = IMPORT_TEMPLATE_DEFAULT
    operator.import_template = template
    apply_import_template(operator, template)


def configure_asset_wizard_import(operator):
    """Start from normal defaults, regardless of saved importer preferences."""
    convert_materials = operator.build_materials_for_project
    convert_animations = operator.convert_animations
    keep = {'filepath', 'directory', 'files', 'scope', 'source_tags_directory',
            'source_data_directory', 'source_project_id', 'build_materials_for_project', 'convert_animations'}
    properties = bpy.ops.nwo.import_from_drop.get_rna_type().properties
    for name in NWO_Import.__annotations__:
        if name in keep or name not in properties:
            continue
        prop = properties[name]
        if prop.type in {'BOOLEAN', 'INT', 'FLOAT', 'STRING'} and not getattr(prop, 'is_array', False):
            setattr(operator, name, prop.default)
        elif prop.type == 'ENUM' and prop.enum_items and prop.default in prop.enum_items:
            setattr(operator, name, prop.default)
    for name, value in IMPORT_OPERATOR_ENUM_DEFAULTS.items():
        if name in properties:
            setattr(operator, name, value)
    operator.import_template = IMPORT_TEMPLATE_DEFAULT
    operator.tag_collision = True
    operator.tag_physics = True
    operator.tag_animation = True
    operator.graph_import_animations = True
    operator.build_materials_for_project = convert_materials
    operator.convert_animations = convert_animations

def draw_import_template(operator, layout):
    row = layout.row()
    row.prop(operator, 'import_template', text='Import Preset')
    preset = operator.import_template
    values = IMPORT_TEMPLATE_VALUES.get(preset, {})
    changed = any(getattr(operator, name) != value for name, value in values.items()
                  if hasattr(operator, name))
    if changed:
        row.label(text='Custom')


def draw_import_summary(operator, layout):
    from ..ui.workflow import draw_text
    filepath = getattr(operator, 'filepath', '')
    path = Path(filepath).resolve() if filepath else None
    source = utils.project_for_file(path) if path else None
    if source is None and path:
        source = utils.project_for_file(path, data=True)
    destination = utils.get_project(use_external=False)
    source_name = source.name if source else ('External source folders' if getattr(operator, 'source_tags_directory', '') else 'Choose source files')
    draw_text(layout, f"Source: {source_name}", icon='IMPORT', width=IMPORT_DIALOG_WIDTH)
    draw_text(layout, f"Destination project: {destination.name if destination else 'Select a project'}",
              width=IMPORT_DIALOG_WIDTH)
    if filepath:
        draw_text(layout, f"File: {filepath}", width=IMPORT_DIALOG_WIDTH)


def import_options_box(layout, title=""):
    column = layout.box().column(align=True)
    column.use_property_split = False
    column.use_property_decorate = False
    if title:
        column.label(text=title)
    return column


def import_options_columns(layout, two_columns=True):
    if not two_columns:
        return layout, layout
    sections = layout.split(factor=0.5)
    return sections.column(), sections.column()


def draw_import_mesh_options(operator, layout):
    import_type = getattr(operator, 'import_type', '')
    if import_type not in {'bitmap', 'camera_track', 'model_animation_graph', 'model_animations',
                           'jmm', 'jma', 'jmt', 'jmz', 'jmv', 'jmw', 'jmo', 'jmr', 'jmrx'}:
        layout.prop(operator, "make_meshes_editable")
    if import_type not in {'gr2', 'sidecar', 'jms', 'ass', 'model_animation_graph', 'model_animations',
                           'jmm', 'jma', 'jmt', 'jmz', 'jmv', 'jmw', 'jmo', 'jmr', 'jmrx'}:
        layout.prop(operator, "use_import_info")


def draw_animation_conversions(operator, layout, enabled=None):
    if enabled is None:
        enabled = operator.graph_import_animations
    row = layout.row()
    row.enabled = enabled
    row.prop(operator, "convert_animations")


def draw_animation_graph_import_options(operator, layout, corinth):
    box = import_options_box(layout)
    box.prop(operator, "tag_animation")
    col = box.column(align=True)
    col.enabled = operator.tag_animation
    col.prop(operator, "tag_animation_filter", text="Filter")
    col.prop(operator, "graph_import_animations")
    draw_animation_conversions(operator, col, operator.tag_animation and operator.graph_import_animations)
    row = col.row()
    row.enabled = operator.tag_animation and operator.graph_import_animations
    row.prop(operator, "graph_bake_to_control_rig")
    row = col.row()
    row.enabled = operator.tag_animation and operator.graph_import_animations
    row.prop(operator, "graph_scale_animations_to_skeleton")
    if corinth:
        row = col.row()
        row.enabled = operator.tag_animation and operator.graph_import_animations
        row.prop(operator, "graph_import_pca_data")
    col.prop(operator, "graph_generate_renames")
    col.prop(operator, "graph_import_events")
    col.prop(operator, "graph_import_ik_chains")

def draw_biped_controller_option(operator, layout):
    project = utils.get_project()
    if project is not None and project.game in LEGACY_GAMES:
        layout.prop(operator, "add_biped_controller")


def draw_graph_import_options(operator, layout, corinth):
    animation_column, graph_column = import_options_columns(
        layout, two_columns=not operator.graph_import_as_camera)
    animation = import_options_box(animation_column, "Animations")
    animation.prop(operator, "graph_import_as_camera")
    animation.prop(operator, "tag_animation_filter", text="Filter")
    if operator.graph_import_as_camera:
        return

    animation.prop(operator, "graph_import_animations")
    controller = animation.row()
    controller.enabled = operator.graph_import_animations
    draw_biped_controller_option(operator, controller)
    draw_animation_conversions(operator, animation)
    row = animation.row()
    row.enabled = operator.graph_import_animations
    row.prop(operator, "graph_bake_to_control_rig")
    row = animation.row()
    row.enabled = operator.graph_import_animations
    row.prop(operator, "graph_scale_animations_to_skeleton")
    if corinth:
        row = animation.row()
        row.enabled = operator.graph_import_animations
        row.prop(operator, "graph_import_pca_data")
    graph = import_options_box(graph_column, "Graph Data")
    draw_import_mesh_options(operator, graph)
    graph.prop(operator, "graph_generate_renames")
    graph.prop(operator, "graph_import_events")
    graph.prop(operator, "graph_import_ik_chains")

def mcc_customization_supported(operator):
    project = render_lod_source_project(operator)
    if project is None:
        return False
    paths = [getattr(operator, 'filepath', '')]
    directory = getattr(operator, 'directory', '')
    paths.extend(str(Path(directory) / file.name) for file in getattr(operator, 'files', ()))
    return any(player_character(path, project.game) for path in paths if path)


def draw_model_source_options(operator, layout, corinth, show_model_override, show_variant, show_state=True, show_permutation=False):
    show_mcc = mcc_customization_supported(operator)
    if not show_model_override and not show_variant and not show_permutation and not show_mcc:
        return

    box = import_options_box(layout, "Selection")
    use_mcc = show_mcc and getattr(operator, 'use_mcc_customization', False)
    if show_mcc:
        box.prop(operator, 'use_mcc_customization')
    selection = box.column()
    selection.enabled = not use_mcc
    if show_model_override and corinth:
        selection.prop(operator, "tag_model_override_type")
    if show_permutation:
        selection.prop(operator, "tag_permutation")
    if show_variant:
        selection.prop(operator, "tag_variant")
        if show_state and getattr(operator, "tag_variant", "") != "all_variants":
            selection.prop(operator, "tag_state")
            if getattr(operator, "tag_markers", False):
                selection.prop(operator, "import_variant_children")

def render_lod_source_project(operator):
    # The tag dialog establishes a source-project override before drawing.
    # In the file browser, resolve the selection without changing that context.
    project = utils.get_project()
    filepath = getattr(operator, 'filepath', '')
    if filepath:
        path = Path(filepath).resolve()
        try:
            source_root = getattr(operator, 'source_tags_directory', '')
            if source_root:
                return utils.external_project_from_tag(path, bpy.path.abspath(source_root),
                    bpy.path.abspath(operator.source_data_directory) if operator.source_data_directory else None)
            project = utils.project_for_file(path) or project
        except (OSError, ValueError, RuntimeError):
            return None
    return project


def draw_halo2_lod(operator, layout):
    project = render_lod_source_project(operator)
    if project is not None and project.game in {'halo1', 'halo2'}:
        layout.prop(operator, "render_lod", text="Halo 1 LOD" if project.game == 'halo1' else "Halo 2 LOD")


def draw_material_project_option(operator, layout):
    if hasattr(operator, "use_mips"):
        row = layout.row()
        row.enabled = operator.build_blender_materials
        row.prop(operator, "use_mips")
    if not hasattr(operator, "build_materials_for_project"):
        return
    project = utils.get_project(use_external=False)
    if project is None:
        return
    row = layout.row()
    row.enabled = operator.build_blender_materials
    row.prop(operator, "build_materials_for_project")


def draw_material_import_options(operator, layout):
    box = import_options_box(layout, "Blender Viewing")
    box.prop(operator, "build_blender_materials")
    draw_material_project_option(operator, box)
    box.prop(operator, "always_extract_bitmaps")


def draw_model_tag_import_sections(operator, layout, corinth, show_template=True, show_source=True, has_variants=True, has_permutations=False, show_fp_arms=True, show_biped_weapon=True, show_material_options=True, show_weapon_attachment=True, show_vehicle_seat=True, two_columns=False, show_mesh_options=False):
    if show_template:
        draw_import_template(operator, layout)

    if show_source:
        draw_model_source_options(operator, layout, corinth, has_variants, has_variants,
                                  show_permutation=has_permutations)

    if show_weapon_attachment:
        draw_weapon_attachment_options(operator, layout)
    if show_vehicle_seat:
        draw_vehicle_seat_options(operator, layout)

    model_column, viewing_column = import_options_columns(layout, two_columns)

    core_box = import_options_box(model_column, "Core Model")
    core_box.prop(operator, "tag_render")
    draw_halo2_lod(operator, core_box)
    core_box.prop(operator, "tag_markers")
    if show_mesh_options:
        draw_import_mesh_options(operator, core_box)

    rig_box = import_options_box(model_column, "Rigging")
    rig_box.prop(operator, "reuse_armature")
    rig_box.prop(operator, "build_control_rig")
    draw_biped_controller_option(operator, rig_box)

    reimport_box = import_options_box(model_column, "Game Reimport")
    reimport_box.prop(operator, "setup_as_asset", text="Set Up Scene as Export Asset")
    reimport_box.prop(operator, "tag_collision")
    reimport_box.prop(operator, "tag_physics")
    # reimport_box.prop(operator, "from_vert_normals")

    draw_animation_graph_import_options(operator, viewing_column, corinth)

    view_box = import_options_box(viewing_column, "Blender Viewing")
    if corinth:
        view_box.prop(operator, "tag_import_lights")
    view_box.prop(operator, "tag_import_attachments")
    if f".{operator.import_type}" in UNIT_TAG_EXTENSIONS:
        view_box.prop(operator, "import_reference_camera_tracks")
    if show_fp_arms:
        view_box.prop(operator, "import_fp_arms", text="FP Arms" if two_columns else "FP Arms (Weapon Only)")
    if show_biped_weapon:
        view_box.prop(operator, "import_biped_weapon")
    if show_biped_weapon and getattr(operator, "import_biped_weapon", False):
        view_box.prop(operator, "biped_weapon_source")
    if show_material_options:
        view_box.prop(operator, "build_blender_materials")
        draw_material_project_option(operator, view_box)
        view_box.prop(operator, "always_extract_bitmaps")

def draw_scenario_import_sections(operator, layout, corinth, show_template=True, show_zone_set=False, show_sky=False, show_scenario_content=False, show_setup_as_asset=True, show_mesh_options=False):
    project = render_lod_source_project(operator)
    game = project.game if project is not None else None
    classic = game in {'halo1', 'halo2'}
    corinth = project.corinth if project is not None else corinth
    if show_template:
        draw_import_template(operator, layout)

    if show_zone_set:
        source_box = import_options_box(layout, "Selection")
        source_box.prop(operator, "tag_bsp" if classic else "tag_zone_set")

    core_column, viewing_column = import_options_columns(layout)
    core_box = import_options_box(core_column, "Core")
    core_box.prop(operator, "tag_bsp_import_geometry")
    if game == 'halo1':
        merge_row = core_box.row()
        merge_row.enabled = operator.tag_bsp_import_geometry and not operator.tag_bsp_render_only
        merge_row.prop(operator, "tag_bsp_merge_render_collision")
    if not classic:
        core_box.prop(operator, "tag_import_lights")
    if show_mesh_options:
        draw_import_mesh_options(operator, core_box)

    reimport_box = import_options_box(core_column, "Game Reimport")
    if show_setup_as_asset:
        setup_as_asset_row = reimport_box.row()
        setup_as_asset_row.enabled = not getattr(operator, "force_no_setup_as_asset", False)
        setup_as_asset_row.prop(operator, "setup_as_asset", text="Set Up Scene as Export Asset")
    reimport_col = reimport_box.column(align=True)
    reimport_col.enabled = not operator.tag_bsp_render_only
    reimport_col.prop(operator, "tag_bsp_skip_structure_merge")
    if not classic:
        reimport_col.prop(operator, "tag_import_design")

    view_box = import_options_box(viewing_column, "Blender Viewing")
    view_box.prop(operator, "tag_bsp_render_only")
    if show_sky:
        view_box.prop(operator, "tag_sky")
    if show_scenario_content:
        view_box.prop(operator, "tag_scenario_import_objects")
        view_box.prop(operator, "tag_scenario_import_markers")
        view_box.prop(operator, "tag_scenario_import_ai_points")
        view_box.prop(operator, "tag_scenario_import_decals")
        view_box.prop(operator, "tag_scenario_import_decorators",
                      text="Import Detail Objects" if game == 'halo1' else "Import Decorators")
        if game != 'halo1':
            row = view_box.row()
            row.enabled = operator.tag_scenario_import_decorators
            row.prop(operator, "decorator_lod", text="LOD")
    view_box.prop(operator, "build_blender_materials")
    draw_material_project_option(operator, view_box)
    view_box.prop(operator, "always_extract_bitmaps")


def reach_fp_arm_render_models(game, tags_directory):
    if game != 'reach' or not tags_directory:
        return set()

    tags_root = Path(tags_directory).resolve()
    paths = {tags_root / 'objects' / 'characters' / character / 'fp' / 'fp.render_model'
             for character in ('spartans', 'elite')}
    with GlobalsTag(path=tags_root / 'globals' / 'globals.globals',
                    raise_on_error=False, hide_prints=True) as globals_tag:
        if globals_tag.valid:
            for index in (0, 1):
                try:
                    references = globals_tag.get_fp_arms_references(index)
                except (TypeError, ValueError):
                    continue
                if references:
                    paths.add(Path(references[0].Filename).resolve())
    return paths


def draw_render_model_import_sections(operator, layout):
    draw_import_template(operator, layout)
    if operator.has_variants:
        selection = import_options_box(layout, "Selection")
        selection.prop(operator, "tag_variant")
    core_column, viewing_column = import_options_columns(layout)
    core = import_options_box(core_column, "Core Model")
    core.prop(operator, "tag_render")
    draw_halo2_lod(operator, core)
    core.prop(operator, "tag_markers")
    draw_import_mesh_options(operator, core)
    rig = import_options_box(core_column if operator.import_type == 'sky' else viewing_column, "Rigging")
    rig.prop(operator, "reuse_armature")
    rig.prop(operator, "build_control_rig")
    draw_biped_controller_option(operator, rig)
    if getattr(operator, 'has_reach_fp_arms', False):
        row = rig.row()
        row.enabled = not operator.reuse_armature
        row.prop(operator, "align_reach_fp_arms")
        if operator.align_reach_fp_arms and not operator.reuse_armature:
            rig.label(text="Leave off for game reimport", icon='INFO')
    if operator.import_type == 'sky':
        animations = import_options_box(viewing_column, "Animations")
        animations.prop(operator, "tag_animation")
        reimport = import_options_box(viewing_column, "Game Reimport")
        reimport.prop(operator, "setup_as_asset", text="Set Up Scene as Export Asset")
    draw_material_import_options(operator, viewing_column)


def draw_cinematic_import_sections(operator, layout, corinth):
    selection = import_options_box(layout, "Selection")
    selection.prop(operator, "tag_cinematic_scene")
    zone_set = selection.row()
    zone_set.enabled = operator.tag_cinematic_import_scenario
    zone_set.prop(operator, "tag_zone_set")
    core_column, viewing_column = import_options_columns(layout)
    core = import_options_box(core_column, "Core")
    core.prop(operator, "tag_cinematic_import_scenario")
    core.prop(operator, "tag_cinematic_import_actors")
    draw_import_mesh_options(operator, core)
    animations = import_options_box(core_column, "Animations")
    draw_animation_conversions(operator, animations, operator.tag_cinematic_import_actors)
    if corinth:
        animations.prop(operator, "graph_import_pca_data")
    rig = import_options_box(core_column, "Rigging")
    rig.prop(operator, "build_control_rig")
    reimport = import_options_box(core_column, "Game Reimport")
    reimport.prop(operator, "setup_as_asset", text="Set Up Scene as Export Asset")
    content = import_options_box(viewing_column, "Scene Content")
    content.prop(operator, "tag_import_lights")
    sh_lighting = content.row()
    sh_lighting.enabled = operator.tag_import_lights and operator.tag_cinematic_import_actors
    sh_lighting.prop(operator, "tag_import_sh_lighting")
    content.prop(operator, "tag_sky")
    content.prop(operator, "tag_scenario_import_objects")
    content.prop(operator, "tag_scenario_import_markers")
    content.prop(operator, "tag_scenario_import_ai_points")
    content.prop(operator, "tag_scenario_import_decals")
    content.prop(operator, "tag_scenario_import_decorators")
    view = import_options_box(viewing_column, "Blender Viewing")
    view.prop(operator, "tag_import_attachments")
    view.prop(operator, "build_blender_materials")
    draw_material_project_option(operator, view)
    view.prop(operator, "always_extract_bitmaps")

def _set_vector_point_attribute(mesh, name, values):
    attribute = mesh.attributes.new(name, 'FLOAT_VECTOR', 'POINT')
    attribute.data.foreach_set('vector', np.ascontiguousarray(values, dtype=np.float32).reshape(-1))


def _set_color_point_attribute(mesh, name, values):
    attribute = mesh.attributes.new(name, 'FLOAT_COLOR', 'POINT')
    attribute.data.foreach_set('color', np.ascontiguousarray(values, dtype=np.float32).reshape(-1))


def _decorator_up_vectors(rotations):
    x, y, z, w = (rotations[:, index] for index in range(4))
    up = np.empty((len(rotations), 3), dtype=np.float32)
    up[:, 0] = 2.0 * (x * z + w * y)
    up[:, 1] = 2.0 * (y * z - w * x)
    up[:, 2] = 1.0 - 2.0 * (x * x + y * y)
    lengths = np.linalg.norm(up, axis=1)
    valid = lengths > 0.000001
    up[valid] /= lengths[valid, None]
    up[~valid] = (0.0, 0.0, 1.0)
    return up


def _decorator_rotation_values(rotations, up):
    x, y, z, w = (rotations[:, index] for index in range(4))
    original_x = np.empty((len(rotations), 3), dtype=np.float32)
    original_x[:, 0] = 1.0 - 2.0 * (y * y + z * z)
    original_x[:, 1] = 2.0 * (x * y + z * w)
    original_x[:, 2] = 2.0 * (x * z - y * w)

    align = np.empty((len(rotations), 4), dtype=np.float32)
    align[:, 0] = 1.0 + up[:, 2]
    align[:, 1] = -up[:, 1]
    align[:, 2] = up[:, 0]
    align[:, 3] = 0.0
    align[align[:, 0] < 0.000001] = (0.0, 1.0, 0.0, 0.0)
    align /= np.linalg.norm(align, axis=1)[:, None]

    aw, ax, ay, az = (align[:, index] for index in range(4))
    base_x = np.empty_like(up)
    base_x[:, 0] = 1.0 - 2.0 * (ay * ay + az * az)
    base_x[:, 1] = 2.0 * (ax * ay + az * aw)
    base_x[:, 2] = 2.0 * (ax * az - ay * aw)
    cross = np.cross(base_x, original_x)
    sin = np.einsum('ij,ij->i', up, cross)
    cos = np.einsum('ij,ij->i', base_x, original_x)
    return np.mod(np.arctan2(sin, cos), 2.0 * np.pi) / (2.0 * np.pi)


def _decorator_records_to_clouds(placements, path, name, types, collection, bvh=None, bsp_names=()):
    detail_objects = path.lower().endswith('.detail_object_collection')
    grouped = defaultdict(list)
    for placement in placements:
        decorator_type = types.get(placement.type_index)
        if decorator_type is None:
            continue
        position = Vector(tuple(value * 100 for value in placement.position))
        if bvh and not utils.test_point_bvh(bvh, position):
            continue
        grouped[(placement.type_index, placement.bsp_index if bsp_names else -1,
                 placement.sprite_index if detail_objects else -1)].append(placement)

    clouds = []
    placement_count = 0
    for (type_index, bsp_index, sprite_index), records in grouped.items():
        decorator_type = types[type_index]
        placement_count += len(records)
        cloud_name = f'{name}_{decorator_type.decorator_type_name}_decorator_cloud'
        if detail_objects:
            cloud_name = f'{name}_{decorator_type.decorator_type_name}_sprite_{sprite_index}_detail_cloud'
        positions = np.asarray([record.position for record in records], dtype=np.float32) * (100.0 * import_transform.scale_factor())
        rotations = np.asarray([record.rotation for record in records], dtype=np.float32)
        lengths = np.linalg.norm(rotations, axis=1)
        valid = lengths > 0.000001
        rotations[valid] /= lengths[valid, None]
        rotations[~valid] = (0, 0, 0, 1)
        points = bpy.data.pointclouds.new(cloud_name)
        points.resize(len(records))
        points.attributes['position'].data.foreach_set('vector', positions.reshape(-1))
        radius = points.attributes.new('radius', 'FLOAT', 'POINT')
        radius.data.foreach_set('value', np.full(len(records), 0.5 * import_transform.scale_factor(), dtype=np.float32))
        up = _decorator_up_vectors(rotations)
        _set_vector_point_attribute(points, DECORATOR_ATTR_NORMAL, up)
        info = np.ones((len(records), 4), dtype=np.float32)
        info[:, 0] = _decorator_rotation_values(rotations, up)
        info[:, 1] = np.asarray([record.ground_tint for record in records], dtype=np.float32) / 255.0
        info[:, 2] = np.asarray([record.motion_scale for record in records], dtype=np.float32) / 255.0
        _set_color_point_attribute(points, DECORATOR_ATTR_INFO, info)
        scale = np.ones((len(records), 4), dtype=np.float32)
        scale[:, :3] = np.asarray([record.scale for record in records], dtype=np.float32)[:, None]
        _set_color_point_attribute(points, DECORATOR_ATTR_SCALE, scale)
        tint = np.ones((len(records), 4), dtype=np.float32)
        tint[:, :3] = np.asarray([record.tint for record in records], dtype=np.float32) ** 2.2
        _set_color_point_attribute(points, DECORATOR_ATTR_TINT, tint)
        _set_color_point_attribute(points, 'decorator_source', [(getattr(record, 'bsp_index', -1), getattr(record, 'sprite_index', 0),
            getattr(record, 'permutation_index', 0), getattr(record, 'cluster_index', -1)) for record in records])
        points.update_tag()

        ob = bpy.data.objects.new(name=cloud_name, object_data=points)
        ob.matrix_world = import_transform.rotation_matrix()
        ob.nwo.marker_decorator_tag_name = path
        ob.nwo.marker_game_instance_tag_variant_name = decorator_type.decorator_type_name
        ob.nwo.decorator_type_index = type_index
        if detail_objects:
            ob.nwo.detail_object_sprite_index = sprite_index
        if 0 <= bsp_index < len(bsp_names):
            ob.nwo.region_name = bsp_names[bsp_index]
        collection.objects.link(ob)
        clouds.append(ob)
    return clouds, placement_count


def _decorator_cloud_marker_data(cloud: bpy.types.Object):
    tag_path = cloud.nwo.marker_decorator_tag_name
    variant = cloud.nwo.marker_game_instance_tag_variant_name
    return tag_path, variant

def _modifier_input_identifier(node_group: bpy.types.NodeTree, socket_name: str):
    search_name = socket_name.casefold()
    if hasattr(node_group, "interface"):
        for item in node_group.interface.items_tree:
            if getattr(item, "item_type", None) != 'SOCKET':
                continue
            if getattr(item, "in_out", None) != 'INPUT':
                continue
            if getattr(item, "name", "").casefold() == search_name:
                return getattr(item, "identifier", None)
    
    for socket in getattr(node_group, "inputs", []):
        if socket.name.casefold() == search_name:
            return socket.identifier
    
    return None

def _modifier_property_input(mod: bpy.types.NodesModifier, identifier: str):
    properties = getattr(mod, "properties", None)
    inputs = getattr(properties, "inputs", None) if properties is not None else None
    if inputs is not None:
        modifier_input = getattr(inputs, identifier, None)
        if modifier_input is not None:
            return modifier_input
    
    view_layer = getattr(bpy.context, "view_layer", None)
    if view_layer is not None:
        view_layer.update()
        properties = getattr(mod, "properties", None)
        inputs = getattr(properties, "inputs", None) if properties is not None else None
        if inputs is None:
            return None
        modifier_input = getattr(inputs, identifier, None)
        if modifier_input is not None:
            return modifier_input
    
    try:
        return inputs[identifier]
    except (KeyError, TypeError):
        return None

def _set_modifier_input(mod: bpy.types.NodesModifier, node_group: bpy.types.NodeTree, socket_name: str, value):
    identifier = _modifier_input_identifier(node_group, socket_name)
    if identifier is None:
        return False
    
    modifier_input = _modifier_property_input(mod, identifier)
    if modifier_input is None:
        return False
    modifier_input.value = value
    mod.id_data.update_tag()
    return True

def _set_modifier_attribute_input(mod: bpy.types.NodesModifier, node_group: bpy.types.NodeTree, socket_name: str, attribute_name: str):
    identifier = _modifier_input_identifier(node_group, socket_name)
    if identifier is None:
        return False
    
    use_attribute_key = f"{identifier}_use_attribute"
    attribute_name_key = f"{identifier}_attribute_name"
    
    modifier_input = _modifier_property_input(mod, identifier)
    if modifier_input is None:
        return False
    if hasattr(modifier_input, "type"):
        modifier_input.type = "ATTRIBUTE"
    modifier_input.attribute_name = attribute_name
    mod.id_data.update_tag()
    return True

def _decorator_instancer_group():
    name = DECORATOR_INSTANCER_GROUP
    group = utils.add_node_from_resources("geometry_nodes", name)
    if group is None or group.get('nwo_decorator_version', 0) >= DECORATOR_INSTANCER_VERSION:
        return group
    for candidate in bpy.data.node_groups:
        if ((candidate.name == name or candidate.name.startswith(f"{name}."))
                and candidate.get('nwo_decorator_version', 0) >= DECORATOR_INSTANCER_VERSION):
            return candidate

    # Load beside an older group in saved files so its modifiers can be upgraded individually.
    resource = Path(utils.MATERIAL_RESOURCES, "geometry_nodes.blend")
    if resource.is_file():
        link = group.library is None and utils.get_prefs().link_resource_nodes
        with bpy.data.libraries.load(str(resource), link=link) as (source, destination):
            if name in source.node_groups:
                destination.node_groups = [name]
        if destination.node_groups:
            updated = destination.node_groups[0]
            if updated is not None and updated.get('nwo_decorator_version', 0) >= DECORATOR_INSTANCER_VERSION:
                return updated


def add_decorator_cloud_instancer(cloud: bpy.types.Object, game_object_collection: bpy.types.Collection,
                                  *, surface: bpy.types.Object | None = None):
    mod = next((mod for mod in cloud.modifiers if mod.type == 'NODES' and mod.node_group is not None
                and mod.node_group.get('nwo_decorator_version', 0) >= 2), None)
    if mod is not None and mod.node_group.get('nwo_decorator_version', 0) >= DECORATOR_INSTANCER_VERSION:
        group = mod.node_group
    else:
        group = _decorator_instancer_group()
    identifier = _modifier_input_identifier(group, "Object") if group is not None else None
    if identifier is None:
        return None

    new_modifier = mod is None
    if new_modifier:
        mod = cloud.modifiers.new(DECORATOR_INSTANCER_GROUP, 'NODES')
        mod.node_group = group
        _set_modifier_input(mod, group, "Instance On", "Points")
        _set_modifier_input(mod, group, "Input Type", "Data-Block")
        _set_modifier_input(mod, group, "Instance Type", "Object")
        # Native points render with a radius. Keep the surface only for legacy mesh clouds.
        _set_modifier_input(mod, group, "Keep Surface", cloud.type == 'MESH')
        _set_modifier_input(mod, group, "Align Rotation", True)
        _set_modifier_attribute_input(mod, group, "Scale", DECORATOR_ATTR_SCALE)
    elif mod.node_group != group:
        # Stable socket identifiers preserve the existing values and attribute bindings.
        mod.node_group = group

    if surface is not None:
        _set_modifier_input(mod, group, "Surface", surface)
        layers = surface.data.uv_layers
        uv = next((layer for layer in layers if layer.active_render), layers.active)
        if uv is not None:
            _set_modifier_input(mod, group, "UV Map", uv.name)

    object_input = _modifier_property_input(mod, identifier)
    if object_input is None:
        if new_modifier:
            cloud.modifiers.remove(mod)
        return None

    source = object_input.value
    # Duplicated clouds can share their source. Only edit a private source.
    if (source is None or source.type != 'EMPTY' or source.instance_type != 'COLLECTION'
            or source.users != 1 or source.users_collection or source.library is not None):
        source = bpy.data.objects.new(f"{cloud.name}_instance_source", None)
        source.empty_display_size = 0.01
        source.instance_type = 'COLLECTION'
        object_input.value = source

    tag_path, variant = _decorator_cloud_marker_data(cloud)
    source.instance_collection = game_object_collection
    source.nwo.marker_type = '_connected_geometry_marker_type_decorator'
    source.nwo.marker_game_instance_tag_name = tag_path
    source.nwo.marker_game_instance_tag_variant_name = variant
    source.nwo.detail_object_sprite_index = cloud.nwo.detail_object_sprite_index
    source.nwo.marker_instance = True
    source.nwo.export_this = True
    cloud.update_tag()
    return mod


def _apply_scenario_node_orientations(armature: bpy.types.Object, pose, nodes, *, preserve_rotation_mode=False) -> int:
    if armature is None or armature.type != 'ARMATURE' or pose is None:
        return 0
    # The engine ignores saved poses whose skeleton no longer matches the model.
    if pose.node_count != len(nodes):
        utils.print_warning(f'{armature.name}: scenario pose has {pose.node_count} nodes, model has {len(nodes)}; ignoring pose')
        return 0
    missing = [node.name for node in nodes if node.name not in armature.pose.bones]
    if missing:
        raise ValueError(f'{armature.name}: scenario pose bones are missing: {", ".join(missing)}')

    targets = {}
    matrices = []
    for index, node in enumerate(nodes):
        rotation = pose.rotations[index] or node.rotation
        translation = pose.translations[index] or node.translation
        orientation = Quaternion((rotation[3], *rotation[:3]))
        if orientation.magnitude <= 1e-6:
            orientation = Quaternion((1.0, 0.0, 0.0, 0.0))
        else:
            orientation.normalize()
        local = Matrix.LocRotScale(Vector(translation) * 100, orientation, Vector.Fill(3, 1))
        local = import_transform.armature_bone_matrix(local, root=node.parent_index < 0)
        if node.parent_index >= index:
            raise ValueError(f'{armature.name}: scenario pose model nodes are not in parent-first order')
        matrix = matrices[node.parent_index] @ local if node.parent_index >= 0 else local
        matrices.append(matrix)
        targets[node.name] = matrix

    # Blender orders bones by hierarchy, not the tag's node indices. Resolve
    # names and convert absolute targets through the actual Blender rest pose.
    for node in nodes:
        bone = armature.pose.bones[node.name]
        parent_args = {}
        if bone.parent is not None:
            parent_args = dict(parent_matrix=targets.get(bone.parent.name, bone.parent.matrix),
                               parent_matrix_local=bone.parent.bone.matrix_local)
        if not preserve_rotation_mode:
            bone.rotation_mode = 'QUATERNION'
        bone.matrix_basis = bone.bone.convert_local_to_pose(
            targets[node.name], bone.bone.matrix_local, invert=True, **parent_args)
    return len(nodes)

variant_items = []
last_used_variant = ""

permutation_items = []

decorator_type_items = []
last_used_decorator_type = ""

sky_items = []
cinematic_scene_items = []
BIPED_WEAPON_SOURCE_BIPED_TAG = "biped_tag_weapons"
biped_weapon_source_item_cache = {}

zone_set_items = {"blah": "blah"}
bsp_items = []

ammo_names = "primary_ammunition", "airstrike_launch_count", "secondary_ammunition"
tether_name = "tether_distance"

checked_asset_once = False

def biped_weapon_source_items(_self, _context):
    tags_dir = utils.get_tags_path()
    cache_key = os.path.normcase(os.path.abspath(tags_dir)) if tags_dir else None
    if cache_key in biped_weapon_source_item_cache:
        return biped_weapon_source_item_cache[cache_key]
    items = [
        (BIPED_WEAPON_SOURCE_BIPED_TAG, "Default", "Import the actor variant's weapon when available, otherwise the biped's weapons"),
    ]
    weapon_paths = set()

    if tags_dir:
        tags_root = Path(tags_dir)
        for directory, _, filenames in os.walk(tags_root):
            for filename in filenames:
                if Path(filename).suffix.lower() != '.weapon':
                    continue
                path = (Path(directory) / filename).relative_to(tags_root)
                with ObjectTag(path=path, tag_must_exist=True, raise_on_error=False, hide_prints=True) as weapon:
                    if not weapon.valid:
                        continue
                    model_path = weapon.get_model_tag_path_full()
                    model_extension = '.gbxmodel' if weapon.game == 'halo1' else '.model'
                    if not model_path or Path(model_path).suffix.lower() != model_extension or not Path(model_path).is_file():
                        continue
                weapon_paths.add(str(path))

    # A flat enum lets Blender wrap long menus into columns instead of measuring
    # the full folder headings and collapsing the menu to a scrolling column.
    for path in sorted(weapon_paths, key=lambda p: (Path(p).stem.casefold(), p.casefold(), p)):
        items.append((path, Path(path).stem, path))

    biped_weapon_source_item_cache[cache_key] = items
    return items

IMPORT_OPERATOR_ENUM_DEFAULTS = {
    "extracted_bitmap_format": "tiff",
    "biped_weapon_source": BIPED_WEAPON_SOURCE_BIPED_TAG,
    "tag_state": "default",
    "tag_model_override_type": "none",
    "decorator_lod": "1",
    "render_lod": "HIGHEST",
    "import_fp_arms": "NONE",
    "legacy_type": "auto",
}

RENDER_LOD_ITEMS = [
    ("HIGHEST", "Highest", "Import only the highest available level of detail for each region permutation"),
    ("ALL", "All", "Import every available level of detail"),
    ("L1", "L1", "Import the super-low detail geometry"),
    ("L2", "L2", "Import the low detail geometry"),
    ("L3", "L3", "Import the medium detail geometry"),
    ("L4", "L4", "Import the high detail geometry"),
    ("L5", "L5", "Import the default super-high detail geometry"),
    ("L6", "L6", "Import the cinematic geometry"),
]

HALO1_RENDER_LOD_ITEMS = [
    ("HIGHEST", "Highest", "Import only the highest available level of detail for each region permutation"),
    ("ALL", "All", "Import every available level of detail"),
    ("L1", "Super Low", "Import the super-low detail geometry"),
    ("L2", "Low", "Import the low detail geometry"),
    ("L3", "Medium", "Import the medium detail geometry"),
    ("L4", "High", "Import the high detail geometry"),
    ("L5", "Super High", "Import the super-high detail geometry"),
]


def render_lod_items(operator, _context):
    project = render_lod_source_project(operator)
    return HALO1_RENDER_LOD_ITEMS if project is not None and project.game == 'halo1' else RENDER_LOD_ITEMS


def ensure_import_operator_enum_defaults(keywords):
    for prop_name, default in IMPORT_OPERATOR_ENUM_DEFAULTS.items():
        if keywords.get(prop_name) == "":
            keywords[prop_name] = default


FP_ARMS_ITEMS = (
    ('NONE', "None", "Don't import first person arms", 0),
    ('SPARTAN', "Spartan", "Import Spartan first person arms", 1),
    ('ELITE', "Elite", "Import Elite first person arms", 2),
)
H1_FP_ARMS_ITEMS = (
    FP_ARMS_ITEMS[0], ('SPARTAN', "Cyborg", "Import Cyborg first person hands", 1),
)
ODST_FP_ARMS_ITEMS = (
    FP_ARMS_ITEMS[0],
    ('SPARTAN', "ODST", "Import ODST first person arms", 1),
    ('ELITE', "Dare", "Import ONI operative first person arms", 2),
)


def fp_arms_items(operator, context):
    project = render_lod_source_project(operator)
    game = project.game if project is not None else None
    if game == 'halo1':
        return H1_FP_ARMS_ITEMS
    if game == 'halo3odst':
        return ODST_FP_ARMS_ITEMS
    return FP_ARMS_ITEMS

### Steps for adding a new file type ###
########################################
# 1. Add the name of the file extension to formats
# 2. Add this to a file handler's bl_file_extensions (keep each string below 512 bytes)
# 3. Add NWO_Import.invoke condition for type and add to the filter glob
# 4. Add elif for type to NWOImporter.group_filetypes
# 5. Add import function to NWOImporter
# 6. Add an if with conditions for handling this import under NWO_Import.execute
# 7. Update scope variable to importer calls in other python files where appropriate

formats = "sidecar", "gr2", "jms", "jma", "wrl", "bitmap", "camera_track", "model", "render_model", "collision_model", "physics_model", "sky", "scenario", "scenario_structure_bsp", "scenario_structure_lighting_info", "particle_model", "object", "animation", "prefab", "structure_design", "polyart_asset", "decorator_set", "cinematic"

xref_tag_types = (
    ".crate",
    ".scenery",
    ".device_machine"
)

object_tag_types = (
    ".biped",
    ".crate",
    ".creature",
    ".device_control",
    ".device_dispenser",
    ".effect_scenery",
    ".equipment",
    ".giant",
    ".device_machine",
    ".projectile",
    ".scenery",
    ".spawner",
    ".sound_scenery",
    ".device_terminal",
    ".vehicle",
    ".weapon",
)

filetype_suffixes = (
    ("sidecar", (".sidecar.xml", "sidecar.xml")),
    ("gr2", (".gr2",)),
    ("jms", legacy_model_formats),
    ("jma", legacy_animation_formats),
    ("wrl", (".wrl",)),
    ("bitmap", (".bitmap",)),
    ("camera_track", (".camera_track",)),
    ("render_model", (".render_model", ".gbxmodel")),
    ("collision_model", (".collision_model", ".model_collision_geometry")),
    ("physics_model", (".physics_model", ".physics")),
    ("model", (".model",)),
    ("sky", (".sky",)),
    ("scenario", (".scenario",)),
    ("scenario_structure_bsp", (".scenario_structure_bsp",)),
    ("scenario_structure_lighting_info", (".scenario_structure_lighting_info",)),
    ("particle_model", (".particle_model",)),
    ("object", object_tag_types + AI_TAG_EXTENSIONS),
    ("animation", (".model_animation_graph", ".model_animations")),
    ("prefab", (".prefab",)),
    ("structure_design", (".structure_design",)),
    ("polyart_asset", (".polyart_asset",)),
    ("decorator_set", (".decorator_set",)),
    ("cinematic", (".cinematic",)),
)

tag_files_cache = set()
tag_files_by_name_cache = {}
objects_cache = {}

deferred_ops = []

def select_project_for_tag_drop(operator):
    """Adopt a registered tag's project before preparing an unassigned scene."""
    if utils.get_project(use_external=False) is not None:
        return
    suffix = Path(operator.filepath).suffix.lower()
    tag_suffixes = {extension for kind, extensions in filetype_suffixes
                    if kind not in {'sidecar', 'gr2', 'jms', 'jma', 'wrl'}
                    for extension in extensions}
    if suffix not in tag_suffixes and suffix not in IMPORT_SHADER_EXTENSIONS:
        return
    project = utils.project_for_file(operator.filepath)
    if project is None:
        return
    utils.set_scene_project(utils.get_scene_props(), project)
    if hasattr(operator, 'build_materials_for_project'):
        operator.build_materials_for_project = False
    if hasattr(operator, 'convert_animations'):
        operator.convert_animations = False

def asset_tag_paths(tag_root: str | Path, *paths: str) -> dict[str, str]:
    """Keep the tag references used for import, independent of extracted sources."""
    root = Path(tag_root)
    return {
        Path(path).suffix: str(Path(path).relative_to(root))
        for path in paths if path
    }

def set_asset(tag_ext: str, ob: bpy.types.Object=None, is_sky=False,
              tag_paths: dict[str, str] | None = None, tag_root: str | Path | None = None):
    scene_nwo = utils.get_scene_props()
    project = utils.get_project()
    halo1 = project is not None and project.game == 'halo1'
    is_model = tag_ext == ".model" or (halo1 and tag_ext == ".gbxmodel")
    if is_sky or is_model or tag_ext in object_tag_types:
        tags_dir = utils.get_tags_path()
        scene_nwo.asset_type = 'sky' if is_sky else 'model'
        if ob is None or ob.type != 'ARMATURE':
            name = ob.name if ob is not None else 'imported tag'
            return utils.print_warning(f"Tried to setup {name} as an asset but it is not an armature")
        render_extension = '.gbxmodel' if halo1 else '.render_model'
        render_path = (tag_paths.get(render_extension, '') if tag_paths is not None
                       else ob.nwo.node_order_source)
        if not render_path.strip():
            return utils.print_warning(f"Tried to setup {ob.name} as an asset but it has no render model tag path")
        if tag_paths is not None and not halo1:
            ob.nwo.node_order_source = render_path
        
        path = Path(render_path).with_suffix("")
        paths = tag_paths or {}
        tag_directory = Path(tag_root) if tag_root is not None else Path(tags_dir)
        def existing_tag(extension: str) -> str:
            relative = (paths.get(extension, '') if tag_paths is not None
                        else str(path.with_suffix(extension)))
            return relative if (tag_directory / relative).exists() else ''
    
        scene_nwo.main_armature = ob
        if is_sky and project is not None and project.game in {'halo1', 'halo2'}:
            scene_nwo.template_sky = paths.get('.sky', '')
        elif is_sky and project is not None and project.game in {'halo3', 'halo3odst', 'reach'}:
            # Only the imported scenery tag is a template; a render/model tag
            # may have an unrelated scenery sibling with the same basename.
            scenery = paths.get('.scenery', '') if tag_ext == '.scenery' else ''
            scene_nwo.template_scenery = (
                scenery if scenery and (tag_directory / scenery).is_file() else '')
        if not is_sky and not is_model:
            def enable_output_tag(tag_type: str):
                relative = existing_tag(tag_type) if tag_paths is None else paths.get(tag_type, '')
                if relative and (tag_directory / relative).exists():
                    tag_type_no_period = tag_type[1:]
                    setattr(scene_nwo, f"output_{tag_type_no_period}", True)
                    setattr(scene_nwo, f"template_{tag_type_no_period}", relative)
                    
            for tag_type in object_tag_types:
                enable_output_tag(tag_type)
                
        if halo1:
            scene_nwo.template_model = ""
            scene_nwo.template_render_model = render_path
            scene_nwo.template_collision_model = ""
            scene_nwo.template_model_animation_graph = ""
            collision_extension = ".model_collision_geometry"
            animation_extension = ".model_animations"
            physics_extension = ".physics"
        else:
            scene_nwo.template_model = (existing_tag('.model') if is_sky and project is not None and project.game == 'halo2' else
                                        paths.get('.model', str(path.with_suffix('.model'))))
            scene_nwo.template_render_model = render_path
            collision_extension = ".collision_model"
            animation_extension = ".model_animation_graph"
            physics_extension = ".physics_model"

        scene_nwo.template_collision_model = existing_tag(collision_extension)
        scene_nwo.template_model_animation_graph = existing_tag(animation_extension)
        if scene_nwo.template_model_animation_graph:
            with AnimationGraphTag(path=tag_directory / scene_nwo.template_model_animation_graph) as animation:
                skeleton_node_names = animation.get_nodes()
                for usage_name, node_index in animation.node_usages().items():
                    usage = usage_name.replace(" ", "_")
                    if 0 <= node_index < len(skeleton_node_names):
                        node = skeleton_node_names[node_index]
                        setattr(scene_nwo, f"node_usage_{usage}", node)
                    
        scene_nwo.template_physics_model = existing_tag(physics_extension)

    else:
        match tag_ext:
            case '.scenario' | '.scenario_structure_bsp':
                scene_nwo.asset_type = 'scenario'
            case '.prefab':
                scene_nwo.asset_type = 'prefab'
            case '.particle_model':
                scene_nwo.asset_type = 'particle_model'
                if tag_paths is not None:
                    scene_nwo.template_particle_model = tag_paths.get('.particle_model', '')
            case '.polyart_asset':
                scene_nwo.asset_type = 'polyart'
            case '.decorator_set':
                scene_nwo.asset_type = 'decorator_set'
                if project is not None and project.game in {'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'} and tag_paths is not None:
                    scene_nwo.template_decorator_set = tag_paths.get('.decorator_set', '')
            case '.camera_track':
                scene_nwo.asset_type = 'camera_track_set'
            case '.cinematic':
                scene_nwo.asset_type = 'cinematic'

    if project and tag_paths:
        from ..tags.imported_templates import remember_templates
        remember_templates(scene_nwo, project, tag_root or project.tags_directory, tag_paths)


def resolve_ai_import(file, tags_root, game):
    path = Path(file).resolve()
    root = Path(tags_root).resolve()
    if not path.is_relative_to(root):
        root = utils.source_tags_root(path, root)
        if root is None:
            raise ValueError('Choose the source tags folder before importing this AI tag')
    with AIUnitDocument(path, tags_root=root, game=game, must_exist=True) as document:
        return document.resolve_import()


def set_shader_permutation_property(ob, value=None):
    if ob is None:
        return
    if value is not None or FORCED_SHADER_PERMUTATION not in ob:
        ob[FORCED_SHADER_PERMUTATION] = int(value) if value is not None else 0
    ob.id_properties_ui(FORCED_SHADER_PERMUTATION).update(
        min=-1, max=32767, soft_min=0,
        description="Zero-based bitmap permutation; negative values preview the first bitmap")


def function_property_default(source, name):
    function = game_functions.get(name)
    default = function.default_value if function is not None else 0.0
    return source.get(VARIANT_DEFAULT_PROPERTY, default) if name == 'variant' else default


def add_function(scene: bpy.types.Scene, name: str, rename: str, ob: bpy.types.Object, armature: bpy.types.Object=None) -> bool:
    if name in {'', 'none', 'one', 'zero'}:
        return False
    if name in CHANGE_COLOR_PROPERTIES:
        # H3/Reach shader metadata also lists change colors as dependencies.
        # They are color arrays, not the scalar game functions below. Preserve
        # authored colors and repair meshes previously overwritten with 0.0.
        owner = armature if armature is not None else ob
        value = owner.get(rename)
        if value is None or not hasattr(value, '__len__') or len(value) not in {3, 4}:
            value = ob.get(name)
        if value is None or not hasattr(value, '__len__') or len(value) not in {3, 4}:
            value = (1.0, 1.0, 1.0, 1.0)
        value = tuple(float(component) for component in value)
        owner[rename] = value
        owner.id_properties_ui(rename).update(subtype='COLOR', min=0, max=1)
        ob[name] = value
        ob.id_properties_ui(name).update(subtype='COLOR', min=0, max=1)
        if owner != ob:
            bind_property_driver(ob, owner, name, rename)
        else:
            ob.update_tag(refresh={'DATA'})
        return False

    func = game_functions.get(name)
    if func is not None and func.function_type == GameFunctionType.CONSTANT:
        return False
    owner = armature if armature is not None else ob
    ammo = name.startswith(ammo_names)
    tether = name.startswith(tether_name)
    if ammo or tether:
        control = 'Tether Distance' if tether else 'Ammo'
        if control not in owner:
            owner[control] = 0
            owner.id_properties_ui(control).update(min=0)
        if ob.type == 'ARMATURE':
            return False
        ob[name] = 0.0
        ob.id_properties_ui(name).update(min=0, max=1, subtype='FACTOR')
        refresh_driver_dependencies(ob, owner)
        digit_driver = ob.driver_add(f'["{bpy.utils.escape_identifier(name)}"]').driver
        digit_driver.type = 'SCRIPTED'
        while digit_driver.variables:
            digit_driver.variables.remove(digit_driver.variables[0])
        digit = digit_driver.variables.new()
        digit.name = 'var'
        digit.type = 'SINGLE_PROP'
        digit.targets[0].id = owner
        digit.targets[0].data_path = f'["{control}"]'
        place = {'ones': 1, 'tens': 10, 'hundreds': 100}.get(name.rpartition('_')[2])
        if place is not None:
            # The game exposes decimal digits in tenths, independent of how
            # many frames a particular shader's bitmap contains.
            digit_driver.expression = f'(floor(var/{place})-10*floor(var/{place*10}))/10'
        elif tether or name.startswith('airstrike_launch_count'):
            digit_driver.expression = 'max(var,0)'
        else:
            if 'ammo_capacity' not in owner.nwo:
                owner.nwo['ammo_capacity'] = 1
            capacity = digit_driver.variables.new()
            capacity.name = 'capacity'
            capacity.type = 'SINGLE_PROP'
            capacity.targets[0].id = owner
            capacity.targets[0].data_path = 'nwo["ammo_capacity"]'
            digit_driver.expression = 'min(max(var/max(capacity,1),0),1)'
        refresh_driver_dependencies(ob, owner)
        return False
    
    if name == FORCED_SHADER_PERMUTATION:
        set_shader_permutation_property(owner)
        if owner != ob:
            set_shader_permutation_property(ob, owner[name])
            bind_property_driver(ob, owner, name)
        return False

    from_scene = func is not None and func.attribute_type == 'VIEW_LAYER'
    source = scene if from_scene else owner
    key = name if from_scene else rename
    if key not in source:
        default = function_property_default(source, name)
        source[key] = default if isinstance(default, bool) else float(default)
        if not isinstance(default, bool):
            source.id_properties_ui(key).update(min=0, max=1, subtype='FACTOR')
    if source != ob:
        ob[name] = source[key]
        bind_property_driver(ob, source, name, key)
    else:
        refresh_driver_dependencies(ob)

    return isinstance(source[key], bool)


def store_variant_default(armature, objects, model, selection):
    value = model.get_variant_value(selection)
    if armature is not None:
        armature[VARIANT_DEFAULT_PROPERTY] = value
    else:
        for ob in objects:
            if ob.type == 'MESH':
                ob[VARIANT_DEFAULT_PROPERTY] = value


def builtin_function_aliases(scene, functions):
    """Find exported functions that only forward a built-in control."""
    fps = scene.render.fps / scene.render.fps_base
    aliases = {}
    for name, function in functions.items():
        if name.startswith(ammo_names + (tether_name,)) or name in game_functions:
            continue
        try:
            expression, inputs, _ = object_function_expression(function, fps)
        except (ValueError, NotImplementedError):
            continue
        if len(inputs) != 1:
            continue
        variable, source = next(iter(inputs.items()))
        builtin = game_functions.get(source)
        if builtin is None or builtin.function_type == GameFunctionType.CONSTANT or source in functions:
            continue
        clamp = passthrough_clamp(expression, variable)
        if clamp is not None:
            aliases[name] = (source, clamp)
    return aliases


def function_driver_source(scene, ob, owner, name):
    function = game_functions.get(name)
    if function is not None and function.attribute_type == 'VIEW_LAYER':
        return scene
    return ob if name.startswith(ammo_names + (tether_name,)) else owner


def add_object_functions(scene, ob, armature, functions, required, aliases=None):
    """Initialize editable tag controls and bind their consumers."""
    owner = armature if armature is not None else ob
    aliases = aliases or {}
    authored = required & functions.keys()
    editable = {name for name in authored - aliases.keys() if not name.startswith(ammo_names + (tether_name,))}
    initial_values = {}
    resolving = set()

    def initial_value(name):
        function = game_functions.get(name)
        source = scene if function is not None and function.attribute_type == 'VIEW_LAYER' else owner
        if name in source:
            return source[name]
        if name in initial_values:
            return initial_values[name]
        fallback = function_property_default(source, name)
        if name not in functions or name in resolving or name.startswith(ammo_names + (tether_name,)):
            return fallback

        resolving.add(name)
        try:
            fps = scene.render.fps / scene.render.fps_base
            expression, dependencies, default = object_function_expression(functions[name], fps)
            if default is None:
                variables = {token: initial_value(channel) for token, channel in dependencies.items()}
                default = evaluate_scalar_expression(expression, {'frame': 0, **variables})
        except (ValueError, NotImplementedError) as exc:
            utils.print_warning(f'{owner.name}: could not read the default for object function {name!r} ({exc})')
            default = None
        finally:
            resolving.remove(name)
        initial_values[name] = fallback if default is None else default
        return initial_values[name]

    # Sample the authored mapping once so preview controls start at the tag's
    # default and can subsequently be edited or keyframed on the rig.
    for name in sorted(editable):
        if name not in owner:
            owner[name] = float(initial_value(name))
            owner.id_properties_ui(name).update(min=0, max=1, subtype='FACTOR')
    for name in sorted(required):
        alias = aliases.get(name)
        if alias is None:
            add_function(scene, name, name, ob, armature)
            continue
        source, clamp = alias
        target = function_driver_source(scene, ob, owner, source)
        if ob != owner or target != scene:
            add_function(scene, source, source, ob, armature)
        if ob != owner:
            ob[name] = float(target[source])
            ob.id_properties_ui(name).update(min=0, max=1, subtype='FACTOR')
            bind_property_driver(ob, target, name, source, clamp=clamp)
    for target in dict.fromkeys((owner, ob)):
        tag_controls = editable if target == owner else editable | (authored & aliases.keys())
        if tag_controls:
            names = set(target.get(OBJECT_FUNCTIONS_PROPERTY, '').split(',')) - {''}
            target[OBJECT_FUNCTIONS_PROPERTY] = ','.join(sorted(names | tag_controls))


def bind_sequence_drivers(scene, ob, slot_index, armature, aliases):
    """Bind every sequence texture, including copied and reused materials."""
    import ast
    from ..tags.bitmap_sequence_preview import sequence_driver_curves

    def sequence_trees(material):
        tree = material.node_tree
        if tree is None:
            return
        yield None, tree
        for node in tree.nodes:
            if node.type == 'GROUP' and node.node_tree and node.node_tree.get('foundry_source_instance'):
                yield node, node.node_tree

    material = ob.material_slots[slot_index].material
    owner = armature if armature is not None else ob
    if any(var.targets[0].id_type != 'NODETREE' and var.targets[0].id is not None
           and var.targets[0].id not in {owner, ob, scene}
           for _, tree in sequence_trees(material) for curve in sequence_driver_curves(tree)
           for var in curve.driver.variables):
        material = material.copy()
        if ob.data.users > 1:
            ob.data = ob.data.copy()
        ob.material_slots[slot_index].material = material
    for group, tree in sequence_trees(material):
        curves = sequence_driver_curves(tree)
        if not curves:
            continue
        if group is not None and tree.users > 1:
            # Source-built H4/H2A shaders keep samplers in an inner group.
            tree = group.node_tree = tree.copy()
            curves = sequence_driver_curves(tree)
        # Keep GPU image caches separate as well as the frame drivers.
        for node in tree.nodes:
            if (node.type in {'TEX_IMAGE', 'TEX_ENVIRONMENT'} and node.image is not None
                    and node.image.source == 'SEQUENCE' and node.image.users > 1):
                node.image = node.image.copy()
        for curve in curves:
            for var in curve.driver.variables:
                if var.targets[0].id_type == 'NODETREE':
                    var.targets[0].id = tree
                    continue
                name = ast.literal_eval(var.targets[0].data_path[1:-1])
                if name in aliases:
                    target = ob
                else:
                    add_function(scene, name, name, ob, armature)
                    target = function_driver_source(scene, ob, owner, name)
                refresh_driver_dependencies(target)
                var.targets[0].id_type = 'SCENE' if target == scene else 'OBJECT'
                var.targets[0].id = target
        refresh_driver_dependencies(tree)
    return material
        

class State(Enum):
    all_states = -1
    default = 0
    minor = 1
    medium = 2
    major = 3
    destroyed = 4

state_items = [
    ("all_states", "All Damage States", "Includes all damage stages"),
    ("default", "Default", "State before any damage has been taken"),
    ("minor", "Minor", "Minor Damage"),
    ("medium", "Medium", "Medium Damage"),
    ("major", "Major", "Major Damage"),
    ("destroyed", "Destroyed", "Object's destroyed state"),
]

class XREF:
    def __init__(self, object_name: str, xref_path: str, xref_name: str):
        self.preferred_type = ".crate"
        self.preferred_dir = None
        if object_name.lower().startswith("?"):
            self.preferred_type = ".device_machine"
        if xref_path:
            source_path = PureWindowsPath(xref_path.replace('/', '\\'))
            relative = utils.relative_content_path(source_path, utils.get_tags_path(), utils.get_data_path())
            if relative is not None:
                relative_parts = list(relative.parts[:-1])
                if relative_parts and relative_parts[-1].casefold() in {'render', 'collision', 'physics'}:
                    relative_parts.pop()
                if not any(part in {'.', '..'} for part in relative_parts):
                    self.preferred_dir = Path(utils.get_tags_path(), *relative_parts)
        
        self.name = xref_name or PureWindowsPath(xref_path.replace('/', '\\')).stem


class NWO_OT_ConvertScene(bpy.types.Operator):
    bl_label = "Convert Toolset Scene"
    bl_idname = "nwo.convert_scene"
    bl_description = "Convert an io_scene_halo JMS/ASS scene to Foundry export properties"
    bl_options = {'REGISTER', 'UNDO'}

    selected_only: bpy.props.BoolProperty(
        name="Selected Only", description="Convert only selected objects")
    include_disabled_collections: bpy.props.BoolProperty(
        name="Include Disabled Collections", default=True,
        description="Include objects in collections excluded from the current view layer or disabled in the viewport; Selected Only still limits conversion to selected objects")
    keep_halo: bpy.props.BoolProperty(
        name="Keep Halo", default=False,
        description="Set the Foundry scene to Halo scale and +X forward without scaling or rotating the scene")
    apply_special_materials: bpy.props.BoolProperty(
        name="Apply Foundry Special Materials", default=True,
        description="Replace source helper materials with Foundry's standard portal, sky, seam, seam-sealer and other special materials")
    jms_type: bpy.props.EnumProperty(
        name="Scene Type", default='auto',
        items=[('auto', "Auto", "Use the current asset type"),
               ('model', "Model", ""), ('scenario', "Scenario", "")])
    top_level_bsps: bpy.props.BoolProperty(
        name="Use Top-Level Collections as BSPs",
        description="Use each direct child of Scene Collection as a BSP named after that collection, including hidden and empty collections; collection assignments apply even with Selected Only enabled. When disabled, assign converted objects to the default Foundry BSP",
        default=False)

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and utils.current_project_valid()

    def invoke(self, context, event):
        self.jms_type = 'scenario' if utils.get_scene_props().asset_type in {'scenario', 'prefab'} else 'model'
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        scene_nwo = utils.get_scene_props()
        if context.scene.nwo.toolset_scene_converted:
            warning = self.layout.box()
            warning.alert = True
            warning.label(text="This scene has already been converted", icon='ERROR')
            warning.label(text="Running again may apply conversion twice")
        self.layout.prop(self, 'selected_only')
        self.layout.prop(self, 'include_disabled_collections')
        self.layout.label(text="Source: Halo Scale, +X Forward")
        scale = 'Blender Scale' if not self.keep_halo and scene_nwo.scale == 'blender' else 'Halo Scale'
        forward = '+X' if self.keep_halo else {'x': '+X', 'x-': '-X', 'y': '+Y', 'y-': '-Y'}[scene_nwo.forward_direction]
        self.layout.label(text=f"Scene: {scale}, {forward} Forward")
        self.layout.prop(self, 'keep_halo')
        self.layout.prop(self, 'apply_special_materials')
        self.layout.prop(self, 'jms_type', expand=True)
        if self.jms_type == 'scenario' or (self.jms_type == 'auto' and
                utils.get_scene_props().asset_type in {'scenario', 'prefab'}):
            self.layout.prop(self, 'top_level_bsps')

    def execute(self, context):
        if not hasattr(bpy.types.Material, 'ass_jms') or not hasattr(bpy.types.Mesh, 'ass_jms'):
            self.report({'WARNING'}, "Enable the Halo Blender Toolset (io_scene_halo) before converting")
            return {'CANCELLED'}
        from ..legacy.scene_converter import HaloSceneConverter
        objects = list(context.selected_objects if self.selected_only else context.scene.objects)
        if not self.include_disabled_collections:
            enabled_objects = set()

            def collect_enabled(layer):
                if layer.exclude or layer.collection.hide_viewport:
                    return
                enabled_objects.update(layer.collection.objects)
                for child in layer.children:
                    collect_enabled(child)

            collect_enabled(context.view_layer.layer_collection)
            objects = [ob for ob in objects if ob in enabled_objects]
        if any(ob.library or (ob.data and ob.data.library) for ob in objects):
            self.report({'WARNING'}, "Make linked objects and their data local before converting")
            return {'CANCELLED'}
        is_model = self.jms_type == 'model' or (self.jms_type == 'auto' and
                    utils.get_scene_props().asset_type not in {'scenario', 'prefab'})
        if self.keep_halo:
            context.scene.nwo.scale = 'max'
            context.scene.nwo.forward_direction = 'x'
        converter = HaloSceneConverter(NWOImporter(context, existing_scene=True), is_model,
                                       top_level_bsps=self.top_level_bsps,
                                       apply_special_materials=self.apply_special_materials)
        converted = converter.convert(objects, convert_scale=not self.keep_halo,
                                      convert_forward=not self.keep_halo)
        context.scene.nwo.toolset_scene_converted = True
        if converter.warnings:
            for warning in sorted(converter.warnings):
                utils.print_warning(warning)
            self.report({'WARNING'}, f"Converted {converted} objects; see output for unsupported source properties")
        else:
            self.report({'INFO'}, f"Converted {converted} objects to Foundry")
        return {'FINISHED'}


class NWO_Import(bpy.types.Operator):
    bl_label = "Foundry Import"
    bl_idname = "nwo.foundry_import"
    bl_description = "Imports a variety of filetypes and sets them up for Foundry. Currently supports: JMA, JMS, ASS, WRL diagnostics, bitmap tags, camera_track tags, model tags (collision & skeleton only)"
    
    @classmethod
    def poll(cls, context):
        return context.scene is not None and not utils.get_scene_props().export_in_progress
    
    filter_glob: bpy.props.StringProperty(
        default="",
        options={"HIDDEN", "SKIP_SAVE"},
    )

    hide_props_region: bpy.props.BoolProperty(default=True, options={'HIDDEN', 'SKIP_SAVE'})
    show_import_options: bpy.props.BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})
    cancel_on_failure: bpy.props.BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})

    directory: bpy.props.StringProperty(subtype='DIR_PATH', options={'SKIP_SAVE', 'HIDDEN'})
    files: bpy.props.CollectionProperty(type=bpy.types.OperatorFileListElement, options={'SKIP_SAVE', 'HIDDEN'})
    
    filepath: bpy.props.StringProperty(
        name='Filepath',
        subtype='FILE_PATH',
        options={"HIDDEN"},
    )

    source_tags_directory: bpy.props.StringProperty(
        name='Source Tags Folder', subtype='DIR_PATH', options={'SKIP_SAVE'},
        description='Optional root for an unregistered tag set with a custom folder name')
    source_data_directory: bpy.props.StringProperty(
        name='Source Data Folder', subtype='DIR_PATH', options={'SKIP_SAVE'},
        description='Optional companion data folder for bitmap extraction and source assets')
    source_project_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    import_template: bpy.props.EnumProperty(
        name="Template",
        description="Preset for common import goals",
        items=IMPORT_TEMPLATE_ITEMS,
        options={'SKIP_SAVE'},
        default=IMPORT_TEMPLATE_DEFAULT,
        update=import_template_update,
    )
    
    # find_shader_paths: bpy.props.BoolProperty(
    #     name="Find Shader Paths",
    #     description="Searches the tags folder after import and tries to find shader/material tags which match the name of importer materials",
    #     default=True,
    # )
    use_mips: bpy.props.BoolProperty(
        name="Use MIPs",
        description="Use authored bitmap MIP levels for material previews. Disable to use only the original texture samples",
        default=True,
    )

    build_blender_materials: bpy.props.BoolProperty(
        name="Generate Materials",
        description="Builds Blender material nodes for materials based off their shader/material tags (if found)",
        default=True,
    )

    build_materials_for_project: bpy.props.BoolProperty(
        name="Build Materials for Current Project",
        description="Convert materials to the current project's game. Unsupported effects use an approximate surface",
        default=False,
    )
    
    import_images_to_blender: bpy.props.BoolProperty(
        name="Import to Blend",
        description="Imports images into the blender after extracting bitmaps from the game",
        default=True,
    )
    images_fake_user: bpy.props.BoolProperty(
        name="Set Fake User",
        description="Sets the fake user property on imported images",
        default=True,
    )
    extracted_bitmap_format: bpy.props.EnumProperty(
        name="Image Format",
        description="Sets format to save the extracted bitmap as",
        items=[
            ("tiff", "TIFF", ""),
            ("png", "PNG", ""),
            ("jped", "JPEG", ""),
            ("bmp", "BMP", ""),
        ]
    )
    
    camera_track_animation_scale: bpy.props.FloatProperty(
        name='Animation Scale',
        default=1,
        min=1,
    )

    import_reference_camera_tracks: bpy.props.BoolProperty(
        name="Import Reference Camera Tracks",
        description="Import the camera tracks referenced by the unit and its seats as Blender cameras",
        options={'SKIP_SAVE'},
    )
    
    legacy_okay : bpy.props.BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    
    scope: bpy.props.StringProperty(
        name="Scope",
        options={"HIDDEN", "SKIP_SAVE"}
    )
    
    reuse_armature: bpy.props.BoolProperty(
        name="Reuse Scene Armature",
        description="Will reuse the main blend scene armature for this model instead of importing a new one",
        default=False,
    )
    align_reach_fp_arms: bpy.props.BoolProperty(
        name="Align FP Arms for Animation",
        description="Aligns the Reach first-person arm skeleton and meshes for animation authoring. "
                    "Leave off when preparing the arms for reimport into Reach to preserve the original rest pose",
        default=False,
        options={'SKIP_SAVE'},
    )
    tag_render: bpy.props.BoolProperty(
        name="Import Render Geometry",
        default=True,
    )
    render_lod: bpy.props.EnumProperty(
        name="LOD",
        description="Level of detail to import from Halo 1 or Halo 2 models",
        items=render_lod_items,
        default=0,
        options={'SKIP_SAVE'},
    )
    tag_markers: bpy.props.BoolProperty(
        name="Import Markers",
        default=True,
    )
    tag_collision: bpy.props.BoolProperty(
        name="Import Collision",
        default=False,
    )
    tag_physics: bpy.props.BoolProperty(
        name="Import Physics",
        default=False,
    )
    tag_animation: bpy.props.BoolProperty(
        name="Import Animation Graph",
        description="Imports animations, renames, and animation events. This importer is work in progress and additional functionaility is still to be added",
        options={'SKIP_SAVE'},
        default=False,
    )
    
    tag_variant: bpy.props.StringProperty(
        name="Variant",
        options={'SKIP_SAVE'},
        description="Optional field to declare a variant to import. If this field is left blank, all variants will be imported (except if this is for a cinematic, in which case the first variant will be used)"
    )

    use_mcc_customization: bpy.props.BoolProperty(
        name="Use MCC Customisation", default=False, options={'SKIP_SAVE'},
        description="Override the variant with this game's armour and colours from the most recently saved MCC profile",
    )

    tag_permutation: bpy.props.StringProperty(
        name="Permutation",
        options={'SKIP_SAVE'},
        description="Optional Halo 1 model permutation to import. Leave blank to import all permutations",
    )
    
    import_variant_children: bpy.props.BoolProperty(
        name="Import Variant Child Objects",
        description="Imports the child objects associated with this model variant",
        options={'SKIP_SAVE'},
    )
    
    import_biped_weapon: bpy.props.BoolProperty(
        name="Import Biped Weapons",
        description="Imports all the biped's weapons if it has any",
    )

    attach_selected_biped_to_vehicle: bpy.props.BoolProperty(
        name="Attach Selected Biped",
        description="Constrain the selected armature to a vehicle seat and position the vehicle to preserve the biped's current transform",
        default=True,
    )

    vehicle_seat: bpy.props.EnumProperty(
        name="Seat",
        description="Vehicle seat whose marker the selected biped follows",
        items=vehicle_seat_items,
    )

    attach_weapon_to_selected_armature: bpy.props.BoolProperty(
        name="Attach to Selected Biped",
        description="Attach imported weapons to the selected armature using its original object tag",
        default=True,
    )

    weapon_secondary: bpy.props.BoolProperty(
        name="Secondary Weapon",
        description="Stow the weapon on the biped using the weapon tag's unit stow anchor (unsupported in Halo 1)",
        default=False,
    )

    biped_weapon_source: bpy.props.EnumProperty(
        name="Biped Weapon",
        description="Weapon source to import when importing biped weapons",
        items=biped_weapon_source_items,
    )
    
    tag_state: bpy.props.EnumProperty(
        name="Model State",
        description="The damage state to import. Only valid when a variant is set",
        default=1,
        items=state_items,
    )
    
    tag_model_override_type: bpy.props.EnumProperty(
        name="Model Override",
        description="The render model type to read from the model override block",
        items=[
            ('none', "None", ""),
            ('campaign', "Campaign", ""),
            ('multiplayer', "Multiplayer", ""),
            ('firefight', "Firefight", ""),
            ('mainmenu', "Main Menu", ""),
        ]
    )
    
    tag_import_attachments: bpy.props.BoolProperty(
        name="Attachments",
        description="Import object tag attachments. Currently supports lights and cheap lights"
    )
    
    setup_as_asset: bpy.props.BoolProperty(
        name="Setup as Asset",
        default=False,
        description="Updates the scene asset settings so that this object can be immediately reimported into the game"
    )
    
    tag_zone_set: bpy.props.StringProperty(
        name="Zone Set",
        options={'SKIP_SAVE'},
        description="Limits imported BSPs to this zone set. Leave blank to infer the zone set for a cinematic, or import all BSPs for a scenario"
    )
    
    tag_bsp: bpy.props.StringProperty(
        name="BSP",
        options={'SKIP_SAVE'},
        description="Halo 1 or Halo 2 BSP name to import. Leave blank to import all BSPs",
    )

    tag_bsp_render_only: bpy.props.BoolProperty(
        name="Render Geometry Only",
        description="Skips importing bsp data like collision and portals. Use this if you aren't importing the BSP back into the game"
    )
    
    tag_bsp_import_geometry: bpy.props.BoolProperty(
        name="Import BSP Geometry",
        description="Imports the all geometry data within bsp tags",
        default=True,
    )

    tag_bsp_skip_structure_merge: bpy.props.BoolProperty(
        name="Skip Structure Merge",
        description="Keeps imported BSP clusters as separate objects instead of joining them into one structure mesh",
        default=False,
    )

    tag_bsp_merge_render_collision: bpy.props.BoolProperty(
        name="Merge Render and Collision",
        description="Reconstructs shared render and collision surfaces for Halo 1 BSPs. Disable to keep the original geometry separate, with its lighting and surface data",
        default=True,
    )
    
    tag_import_design: bpy.props.BoolProperty(
        name="Import Structure Design",
        description="Imports geometry from scenario structure design tags. Ignored if render only is set",
        default=True,
    )
    
    tag_sky: bpy.props.StringProperty(
        name="Sky",
        description="Enter the tag relative path to the sky to import with this Scenario",
    )
    
    tag_cinematic_import_scenario: bpy.props.BoolProperty(
        name="Import Scenario",
        default=True,
    )
    
    tag_cinematic_import_actors: bpy.props.BoolProperty(
        name="Import Actors",
        default=True,
    )
    
    tag_cinematic_scene: bpy.props.StringProperty(
        name="Scene",
        options={'SKIP_SAVE'},
        description="Select a specific cinematic scene to import, or all (default)",
    )
    
    tag_scenario_import_ai_points: bpy.props.BoolProperty(
        name="Import AI Spawn References", default=False,
        description="Import AI starting points and formation anchors into their native squad/group hierarchy; reference import only",
    )

    tag_scenario_import_markers: bpy.props.BoolProperty(
        name="Import Metadata", default=False,
        description="Import scenario Player Starting points, Cutscene Camera Points, Cutscene Flags, and Airprobes",
    )

    tag_scenario_import_objects: bpy.props.BoolProperty(
        name="Import Scenario Objects",
        description="Imports scenario objects with editable scenario placement settings",
        default=False,
    )
    
    tag_scenario_import_decals: bpy.props.BoolProperty(
        name="Import Scenario Decals",
        description="Imports scenario decal placements and previews",
        default=False,
    )
    
    tag_scenario_import_decorators: bpy.props.BoolProperty(
        name="Import Scenario Decorators",
        description="Imports scenario decorators. These won't export by default unless you enable the option in the asset editor panel to control decorators from Blender",
        default=False,
    )
    
    decorator_single_lod: bpy.props.BoolProperty(
        name="Only single LOD",
        description="Import only a single level of detail for this decorator"
    )
    
    decorator_lod: bpy.props.EnumProperty(
        name="Decorator LOD",
        description="Level of detail for imported decorators",
        items=[
            ("1", "Highest", ""),
            ("2", "Medium", ""),
            ("3", "Low", ""),
            ("4", "Lowest", ""),
        ]
    )
    
    decorator_type: bpy.props.StringProperty(
        name="Decorator Type",
        options={'SKIP_SAVE'},
        description="Optional field to declare a decorator type to import. If this field is left blank, all types will be imported"
    )
    
    tag_import_lights: bpy.props.BoolProperty(
        name="Import Lights",
        description="Imports the all lights found in scenario_structure_lighting_info tags",
        default=True,
    )

    tag_import_sh_lighting: bpy.props.BoolProperty(
        name="Import SH Lighting",
        description="Imports cinematic spherical harmonic and diffuse probe lighting. Does not affect dynamic or analytical lights",
        default=True,
    )
    
    tag_animation_filter: bpy.props.StringProperty(
        name="Animation Filter",
        options={'SKIP_SAVE'},
        description="Filter for the animations to import. Animations that don't contain the specified strings (space or colon delimited) will be skipped"
    )
    
    graph_import_as_camera: bpy.props.BoolProperty(
        name="Import as Camera",
        description="Animate a camera from the root bone of each imported animation",
        options={'SKIP_SAVE'},
    )
    graph_import_animations: bpy.props.BoolProperty(
        name="Import Animations",
        default=True,
        description="Imports animations from the graph"
    )
    graph_bake_to_control_rig: bpy.props.BoolProperty(
        name="Bake to Control Rig",
        default=True,
        description="Bakes imported animations to an existing or newly built control rig",
    )
    graph_scale_animations_to_skeleton: bpy.props.BoolProperty(
        name="Root Translation / Scale Only",
        default=False,
        description="Applies translation and scale to root/pedestal bones and their direct children; tagged animations always use this, and the option applies it globally with idle-based foot height correction"
    )
    graph_import_pca_data: bpy.props.BoolProperty(
        name="Import PCA Data",
        default=True,
        description="Imports animations with their PCA (face animation) data"
    )
    graph_generate_renames: bpy.props.BoolProperty(
        name="Generate Animation Renames and Copies",
        default=True,
        description="Reads graph paths to add complete hierarchy copies and individual animation renames"
    )
    graph_import_events: bpy.props.BoolProperty(
        name="Import Animation Events",
        default=True,
        description="Imports frame events from the graph tag and frame event list"
    )
    graph_import_ik_chains: bpy.props.BoolProperty(
        name="Import IK Chains",
        default=True,
        description="Sets up the IK chains graph tag block in blender"
    )
    
    import_fp_arms: bpy.props.EnumProperty(
        name="FP Arms",
        description="Imports the First person arms along with the weapon and joins the skeletons",
        items=fp_arms_items,
        default=0,
    )
    
    legacy_type: bpy.props.EnumProperty(
        name="JMS/ASS Type",
        description="Whether the importer should try to import a JMS/ASS file as a model, or bsp. Auto will determine this based on current asset type and contents of the JMS/ASS file",
        items=[
            ("auto", "Auto", ""),
            ("model", "Model", ""),
            ("bsp", "BSP", ""),
        ]
    )
    
    always_extract_bitmaps: bpy.props.BoolProperty(
        name="Always Extract Bitmaps",
        description="By default existing tiff files will be used for shaders. Checking this option means the bitmaps will always be re-extracted regardless if they exist or not",
        options=set(),
    )
    
    import_as_instanced_collection: bpy.props.BoolProperty(
        name="Import as Game Marker",
        description="Imports the object as a game marker with an instanced collection",
        default=True
    )
    
    from_vert_normals: bpy.props.BoolProperty(
        name="Store Model Vertex Normals",
        description="Stores a models vertex normals so that it can be reimported in game with the exact same vertex order. This is done automatically for PCA meshes, this option just applies the same to everything. Any edits to meshes with this setting will probably break normals on export"
    )
    
    place_at_mouse: bpy.props.BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    mouse_x: bpy.props.FloatProperty(options={"HIDDEN", "SKIP_SAVE"})
    mouse_y: bpy.props.FloatProperty(options={"HIDDEN", "SKIP_SAVE"})
    
    convert_to_instance: bpy.props.BoolProperty(
        name="Convert to Instance Geometry",
        description="Converts a model to instanced geometry",
    )
    
    generate_frames: bpy.props.BoolProperty(
        name="Generate Missing Frames",
        description="Generates frames where possible for JMA imported animations. This is needed because base animations are missing a final frame, and replacement animations their first frame, which would have been present in their source file. If the missing frames have already been corrected, disable this option",
    )
    
    build_control_rig: bpy.props.BoolProperty(
        name="Build Control Rig",
        description="Builds an FK & IK control rig for imported models",
        default=False,
    )

    convert_animations: bpy.props.BoolProperty(
        name="Convert Animations for Project",
        description="Convert animation names, turn poses, aim/look overlays, and Halo 4 / H2AMP locomote composites to the current project game",
        default=True,
    )

    use_import_info: bpy.props.BoolProperty(
        name="Use Import Info",
        description="Uses embedded JMS, ASS, JMA, or Reach+ GR2 source data when available; falls back to compiled tag data if a source cannot be imported",
        default=True,
    )

    make_meshes_editable: bpy.props.BoolProperty(
        name="Import Fixup",
        description="Merges coincident vertices and replaces custom normals with sharp and smooth edges. Shading may differ from the imported normals",
        default=False,
    )

    gr2_convert_scale: bpy.props.BoolProperty(
        name="Convert GR2 Scale",
        description="Convert GR2 source units and apply Foundry's scene scale multiplier. Disable to preserve original source dimensions without either scale conversion. Axis conversion is always applied",
        default=True,
    )
    
    add_biped_controller: bpy.props.BoolProperty(
        name=BIPED_CONTROLLER_NAME,
        description=BIPED_CONTROLLER_DESCRIPTION,
        options={'SKIP_SAVE'},
    )

    def execute(self, context):
        if self.show_import_options:
            if not self.filepath and not self.files:
                self.report({'WARNING'}, 'No files to import')
                return {'CANCELLED'}
            filepath = self.filepath or str(Path(self.directory, self.files[0].name))
            controller_option = {}
            if self.properties.is_property_set("add_biped_controller"):
                controller_option["add_biped_controller"] = self.add_biped_controller
            result = bpy.ops.nwo.import_from_drop(
                'INVOKE_DEFAULT',
                filepath=filepath,
                directory=self.directory,
                files=[{'name': file.name} for file in self.files],
                scope=self.scope,
                source_tags_directory=self.source_tags_directory,
                source_data_directory=self.source_data_directory,
                source_project_id=self.source_project_id,
                from_file_browser=True,
                **controller_option,
            )
            return {'CANCELLED'} if 'CANCELLED' in result else {'FINISHED'}

        self._output_started = False
        self._output_outcome = 'failed'
        try:
            return self._execute_import(context)
        finally:
            if self._output_started:
                foundry_output.operation_event('end', state=self._output_outcome)

    def _execute_import(self, context):
        global deferred_ops
        deferred_ops = []
        scene_nwo = utils.get_scene_props()
        scene_nwo_export = utils.get_export_props()
        failed = False
        filepaths = [self.directory + f.name for f in self.files]
        if self.filepath and self.filepath not in filepaths:
            filepaths.append(self.filepath)
            
        if not filepaths:
            self.report({"WARNING"}, "No files to import")
            return {'CANCELLED'}

        self.place_at_mouse = (self.place_at_mouse and scene_nwo.asset_type == 'scenario'
                               and Path(filepaths[0]).suffix.lower() in OBJECT_TAG_EXTS | {'.prefab', '.decorator_set'})
        
        start = time.perf_counter()
        imported_objects = []
        imported_actions = []
        armature = None
        selected_weapon_parent = _selected_weapon_parent(context) if self.attach_weapon_to_selected_armature else None
        selected_vehicle_biped = _selected_weapon_parent(context) if self.attach_selected_biped_to_vehicle else None
        context.view_layer.update()
        selected_vehicle_biped_matrix = selected_vehicle_biped.matrix_world.copy() if selected_vehicle_biped is not None else None
        starting_materials = set(bpy.data.materials)
        starting_meshes = set(bpy.data.meshes)
        for_cinematic = scene_nwo.asset_type == 'cinematic'
        self.anchor = None
        self.nothing_imported = False
        self.user_cancelled = False
        utils.set_object_mode(context)
        global last_used_variant
        last_used_variant = self.tag_variant
        if self.tag_variant == "all_variants":
            self.tag_variant = ""
        if self.tag_permutation == "all_permutations":
            self.tag_permutation = ""
        if self.tag_zone_set in {"all_zone_sets", "automatic_zone_set"}:
            self.tag_zone_set = ""
        if self.decorator_type == "all_types":
            self.decorator_type = ""
        if self.tag_sky == "none":
            self.tag_sky = ""
        if self.tag_cinematic_scene == "all":
            self.tag_cinematic_scene = ""
            
        if self.always_extract_bitmaps:
            clear_path_cache()
            
        set_animation_index = scene_nwo.asset_type in {'model', 'animation'}
        scene_collection_map = defaultdict(set)
        scene_datas = []
        cinematic_dynamic_lights = defaultdict(list)

        with import_mips(self.use_mips), TemporaryDirectory(prefix="foundry_import_info_") as import_info_directory, utils.ExportManager():
            utils.clear_output()
            foundry_output.operation_event('begin', operation='Import')
            self._output_started = True

            if not self.place_at_mouse and scene_nwo_export.show_output:
                utils.show_output()  # open Foundry Output so users can see progress
            cancel_monitor = foundry_output.CancelMonitor()
            try:
                cancel_monitor.start()
                utils.print_section("FOUNDRY IMPORTER")
                
                # Read tags using their source kit without changing the scene project.
                # Only checking the last file for speed (last file is always self.filepath if there was one).
                # If another file is a tag, too bad, we won't try to identify its source project
                utils.set_import_context_from_filepath(
                    Path(filepaths[-1]),
                    bpy.path.abspath(self.source_tags_directory) if self.source_tags_directory else None,
                    bpy.path.abspath(self.source_data_directory) if self.source_data_directory else None,
                    self.source_project_id or None)

                scope_list = []
                if self.scope:
                    scope_list = self.scope.split(',')
                    
                importer = NWOImporter(context, filepaths, scope_list)
                if self.properties.is_property_set("add_biped_controller"):
                    importer.add_biped_controller = self.add_biped_controller
                if self.use_mcc_customization:
                    importer.configure_mcc_customization()
                if importer.for_cinematic:
                    self.tag_bsp_render_only = True
                    self.tag_collision = False
                    self.tag_physics = False
                    self.tag_import_design = False
                importer.gr2_convert_scale = self.gr2_convert_scale
                importer.build_materials_for_project = self.build_materials_for_project
                importer.render_lod = self.render_lod
                if self.use_import_info:
                    importer.configure_import_info(Path(import_info_directory))
                    importer.add_import_info_sources(filepaths)
                importer.graph_bake_to_control_rig = self.graph_bake_to_control_rig
                importer.convert_animations = self.convert_animations
                switch_blender_scene = None
                
                mouse_matrix = utils.matrix_from_mouse(self.mouse_x, self.mouse_y) if self.place_at_mouse else None
                
                imported_animations = []
                current_animations = set(scene_nwo.animations[:])

                deferred_types = {'bitmap', 'camera_track'}
                imports_files = bool(importer.extensions - deferred_types) or self.place_at_mouse
                imports_later = bool(importer.extensions & deferred_types)
                files_end = 0.04
                if imports_files:
                    files_end = 0.62 if imports_later else 0.80
                    if not self.build_blender_materials:
                        files_end += 0.10
                    foundry_output.operation_stage('Importing files', 0.04, files_end)
                materials_end = (0.80 if imports_files else 0.08) if imports_later else 0.94

                if 'sidecar' in importer.extensions:
                    objects, actions = importer.import_sidecar_files(
                        importer.sorted_filepaths['sidecar'],
                        tag_armature=utils.get_rig_prioritize_active(context) if self.reuse_armature else None,
                        setup_as_asset=self.setup_as_asset)
                    imported_objects.extend(objects)
                    imported_actions.extend(actions)

                if 'gr2' in importer.extensions:
                    objects, actions = importer.import_gr2_files(
                        importer.sorted_filepaths['gr2'],
                        tag_armature=utils.get_rig_prioritize_active(context) if self.reuse_armature else None)
                    imported_objects.extend(objects)
                    imported_actions.extend(actions)
                
                if self.place_at_mouse and not self.convert_to_instance:
                    tag_path = filepaths[0]
                    marker = bpy.data.objects.new(name=Path(tag_path).with_suffix("").name, object_data=None)
                    marker.nwo.marker_type = '_connected_geometry_marker_type_game_instance'
                    marker.nwo.marker_game_instance_tag_name = utils.relative_path(tag_path)
                    if 'decorator_set' in importer.extensions:
                        marker.nwo.marker_game_instance_tag_variant_name = self.decorator_type
                    else:
                        marker.nwo.marker_game_instance_tag_variant_name = self.tag_variant
                        if importer.mcc_interface is not None and player_character(tag_path, importer.game):
                            marker.nwo.marker_game_instance_tag_variant_name = ''
                            marker['foundry_mcc_customization'] = json.dumps(importer.mcc_interface, sort_keys=True)
                    configure_dropped_object_marker(marker, scene_nwo, tag_path)
                    
                    marker.matrix_world = mouse_matrix
                
                
                if 'jms' in importer.extensions:
                    imported_objects.extend(importer.import_jms_files(importer.sorted_filepaths["jms"], self.legacy_type))

                if 'wrl' in importer.extensions:
                    importer.import_wrl_files(importer.sorted_filepaths["wrl"])


                            
                if 'jma' in importer.extensions:
                    jma_files = importer.sorted_filepaths["jma"]
                    arm = None
                    arm = utils.get_rig_prioritize_active(context)
                        
                    if arm is None:
                        utils.print_warning("No armature in scene, cannot import JMA files")
                    else:
                        if importer.needs_scaling:
                            utils.transform_scene(context, (1 / importer.scale_factor), importer.to_x_rot, scene_nwo.forward_direction, 'x', objects=[arm], actions=[])
                        imported_animations = importer.import_jma_files(jma_files, arm)
                        if imported_animations:
                            imported_actions.extend(imported_animations)
                            
                        if importer.needs_scaling:
                            utils.transform_scene(context, importer.scale_factor, importer.from_x_rot, 'x', scene_nwo.forward_direction, objects=[arm], actions=imported_animations)
                            
                        if imported_animations and set_animation_index:
                            scene_nwo.active_animation_index = len(scene_nwo.animations) - 1
                        
                if 'model' in importer.extensions:
                    importer.tag_render = self.tag_render
                    importer.tag_markers = self.tag_markers
                    importer.tag_collision = self.tag_collision
                    importer.tag_physics = self.tag_physics
                    importer.tag_animation = self.tag_animation
                    importer.tag_variant = self.tag_variant.lower()
                    importer.tag_permutation = self.tag_permutation.lower()
                    importer.tag_state = State[self.tag_state].value
                    importer.tag_model_override_type = RenderModelOverrideType(self.tag_model_override_type) if self.tag_model_override_type != 'none' else None
                    importer.tag_animation_filter = self.tag_animation_filter
                    importer.graph_import_animations = self.graph_import_animations
                    importer.graph_import_pca_data = self.graph_import_pca_data
                    importer.graph_generate_renames = self.graph_generate_renames
                    importer.graph_import_events = self.graph_import_events
                    importer.graph_scale_animations_to_skeleton = self.graph_scale_animations_to_skeleton
                    importer.graph_import_ik_chains = self.graph_import_ik_chains
                    importer.import_variant_children = self.import_variant_children
                    importer.setup_as_asset = self.setup_as_asset
                    importer.tag_import_lights = self.tag_import_lights
                    importer.build_control_rig = self.build_control_rig
                    model_files = importer.sorted_filepaths["model"]
                    existing_armature = None
                    if self.reuse_armature:
                        existing_armature = utils.get_rig_prioritize_active(context)
                        if existing_armature is not None:
                            arm_pose = existing_armature.data.pose_position
                            existing_armature.data.pose_position = 'REST'
                            context.view_layer.update()
                            
                    imported_model_objects, imported_animations = importer.import_models(model_files, existing_armature)
                        
                    if existing_armature is not None:
                        existing_armature.data.pose_position = arm_pose
                    
                    if imported_animations and set_animation_index:
                        scene_nwo.active_animation_index = len(scene_nwo.animations) - 1
                        
                    imported_objects.extend(imported_model_objects)
                    
                    
                elif 'object' in importer.extensions:
                    if self.place_at_mouse:
                        if self.convert_to_instance:
                            object_files = [importer.sorted_filepaths["object"][0]]
                            model_objects, variant = importer.import_object(object_files, None, for_instance_conversion=True)
                            if model_objects:
                                converter = ModelInstance(object_files[0], variant, importer.target_game)
                                converter.from_objects(model_objects)
                                to_instance_objects = converter.to_instance(context.collection if context.collection else context.scene.collection)
                                imported_objects.extend(to_instance_objects)
                                converter.clean_up()
                                
                                if converter.instance is not None:
                                    converter.instance.matrix_world = mouse_matrix @ Matrix.Rotation(importer.from_x_rot, 4, 'Z')
                                
                        else:
                            key = marker.nwo.marker_game_instance_tag_name, marker.nwo.marker_game_instance_tag_variant_name
                            game_object_collection = importer.get_cached_game_object_collection(*key, customization=importer.mcc_signature)
                            imported_object_objects = []
                            if game_object_collection is None:
                                game_object_collection = importer.import_object(marker, None)
                                if game_object_collection is not None:
                                    merged_collection = merge_collection(game_object_collection)
                                    imported_object_objects = game_object_collection.all_objects
                                    context.scene.collection.children.unlink(game_object_collection)
                                    game_object_collection = importer.cache_game_object_collection(merged_collection, *key, customization=importer.mcc_signature)
                            if game_object_collection is not None:
                                marker.instance_type = 'COLLECTION'
                                marker.instance_collection = game_object_collection
                                marker.nwo.marker_instance = True
                                imported_objects.append(marker)
                                context.collection.objects.link(marker)
                                marker.select_set(True)
                                context.view_layer.objects.active = marker
                        
                    else:
                        importer.tag_model_override_type = RenderModelOverrideType(self.tag_model_override_type) if self.tag_model_override_type != 'none' else None
                        importer.tag_render = self.tag_render
                        importer.tag_markers = self.tag_markers
                        importer.tag_collision = self.tag_collision
                        importer.tag_physics = self.tag_physics
                        importer.tag_animation = self.tag_animation
                        importer.tag_variant = self.tag_variant.lower()
                        importer.tag_permutation = self.tag_permutation.lower()
                        importer.tag_state = State[self.tag_state].value
                        importer.tag_animation_filter = self.tag_animation_filter
                        importer.graph_import_animations = self.graph_import_animations
                        importer.graph_import_pca_data = self.graph_import_pca_data
                        importer.graph_generate_renames = self.graph_generate_renames
                        importer.graph_import_events = self.graph_import_events
                        importer.graph_scale_animations_to_skeleton = self.graph_scale_animations_to_skeleton
                        importer.graph_import_ik_chains = self.graph_import_ik_chains
                        importer.import_variant_children = self.import_variant_children
                        importer.vehicle_biped_armature = selected_vehicle_biped
                        importer.vehicle_biped_matrix = selected_vehicle_biped_matrix
                        importer.vehicle_seat = self.vehicle_seat
                        importer.weapon_parent_armature = selected_weapon_parent
                        importer.weapon_secondary = self.weapon_secondary
                        importer.import_biped_weapon = self.import_biped_weapon
                        importer.biped_weapon_source = self.biped_weapon_source
                        importer.setup_as_asset = self.setup_as_asset
                        importer.import_fp_arms = FPARMS[self.import_fp_arms]
                        # importer.from_vert_normals = self.from_vert_normals
                        importer.tag_import_lights = self.tag_import_lights
                        importer.build_control_rig = self.build_control_rig
                        importer.tag_import_attachments = self.tag_import_attachments
                        importer.import_reference_camera_tracks = self.import_reference_camera_tracks
                        object_files = importer.sorted_filepaths["object"]
                        existing_armature = None
                        if self.reuse_armature:
                            existing_armature = utils.get_rig_prioritize_active(context)
                            if existing_armature is not None:
                                arm_pose = existing_armature.data.pose_position
                                existing_armature.data.pose_position = 'REST'
                                context.view_layer.update()
                        
                        imported_object_objects, imported_animations = importer.import_object(object_files, existing_armature)
                            
                        if existing_armature is not None:
                            existing_armature.data.pose_position = arm_pose
                            
                        imported_objects.extend(imported_object_objects)
                        
                        if imported_animations and set_animation_index:
                            scene_nwo.active_animation_index = len(scene_nwo.animations) - 1
                    
                elif 'render_model' in importer.extensions:
                    importer.tag_render = self.tag_render
                    importer.tag_markers = self.tag_markers
                    # importer.from_vert_normals = self.from_vert_normals
                    importer.build_control_rig = self.build_control_rig
                    render_model_files = importer.sorted_filepaths["render_model"]
                    existing_armature = None
                    if self.reuse_armature:
                        existing_armature = utils.get_rig_prioritize_active(context)
                    
                    fp_arm_models = set()
                    if self.align_reach_fp_arms and not self.reuse_armature:
                        fp_arm_models = reach_fp_arm_render_models(importer.game, importer.tags_dir)
                    imported_render_objects = []
                    for file in render_model_files:
                        path = Path(file)
                        print(f'Importing Render Model Tag: {path.stem} ')
                        render_model_objects, armature = importer.import_render_model(
                            file, context.scene.collection, existing_armature, set(), skip_print=True,
                            align_reach_fp_arms=bool(fp_arm_models and path.resolve() in fp_arm_models))
                        imported_render_objects.extend(render_model_objects)
                        
                    imported_objects.extend(imported_render_objects)
                    if self.setup_as_asset and imported_render_objects:
                        from ..tags.imported_templates import remember_component
                        remember_component(scene_nwo, "render_model", render_model_files)

                elif {'collision_model', 'physics_model'}.intersection(importer.extensions):
                    # Capture the selection before importing a fallback skeleton.
                    selected_armature = next((ob for ob in context.selected_objects
                                              if ob == context.object and ob.type == 'ARMATURE'), None)
                    if selected_armature is None:
                        selected_armature = next((ob for ob in context.selected_objects
                                                  if ob.type == 'ARMATURE'), None)
                    for kind in ('collision_model', 'physics_model'):
                        for file in importer.sorted_filepaths.get(kind, ()):
                            utils.print_section(f'Importing {kind.replace("_", " ").title()} Tag: {Path(file).name}')
                            imported_objects.extend(importer.import_standalone_model_geometry(
                                file, kind, selected_armature))
                        if self.setup_as_asset:
                            from ..tags.imported_templates import remember_component
                            remember_component(scene_nwo, kind, importer.sorted_filepaths.get(kind, ()))

                elif 'sky' in importer.extensions:
                    importer.tag_render = self.tag_render
                    importer.tag_markers = self.tag_markers
                    importer.tag_animation = self.tag_animation
                    importer.tag_animation_filter = self.tag_animation_filter
                    importer.graph_import_animations = self.graph_import_animations
                    importer.graph_import_pca_data = self.graph_import_pca_data
                    importer.graph_generate_renames = self.graph_generate_renames
                    importer.graph_import_events = self.graph_import_events
                    importer.graph_scale_animations_to_skeleton = self.graph_scale_animations_to_skeleton
                    importer.graph_import_ik_chains = self.graph_import_ik_chains
                    importer.setup_as_asset = self.setup_as_asset
                    importer.build_control_rig = self.build_control_rig
                    existing_armature = utils.get_rig_prioritize_active(context) if self.reuse_armature else None
                    sky_objects, sky_animations = importer.import_skies(
                        importer.sorted_filepaths["sky"], existing_armature)
                    imported_objects.extend(sky_objects)
                    if sky_animations and set_animation_index:
                        scene_nwo.active_animation_index = len(scene_nwo.animations) - 1
                    
                elif 'animation' in importer.extensions and self.graph_import_as_camera:
                    cameras = []
                    for file in importer.sorted_filepaths['animation']:
                        with utils.TagImportMover(importer.tags_dir, file) as mover:
                            with AnimationTag(path=mover.tag_path) as graph:
                                camera = graph.to_camera(importer.scene_collection, self.tag_animation_filter)
                        if camera is None:
                            warning = f'{Path(file).name}: no matching root animation could be imported'
                            utils.print_warning(warning)
                            self.report({'WARNING'}, warning)
                        else:
                            cameras.append(camera)
                    if cameras:
                        if self.setup_as_asset:
                            from ..tags.imported_templates import remember_component
                            remember_component(scene_nwo, "model_animation_graph", importer.sorted_filepaths["animation"])
                        imported_objects.extend(cameras)
                        context.scene.camera = cameras[-1]
                        context.scene.render.fps = 30
                        context.scene.render.fps_base = 1
                        utils.deselect_all_objects()
                        context.scene.camera.select_set(True)
                        utils.set_active_object(context.scene.camera)
                        if set_animation_index:
                            scene_nwo.active_animation_index = len(scene_nwo.animations) - 1

                elif 'animation' in importer.extensions:
                    importer.tag_animation_filter = self.tag_animation_filter
                    importer.graph_import_animations = self.graph_import_animations
                    importer.graph_import_pca_data = self.graph_import_pca_data
                    importer.graph_generate_renames = self.graph_generate_renames
                    importer.graph_import_events = self.graph_import_events
                    importer.graph_scale_animations_to_skeleton = self.graph_scale_animations_to_skeleton
                    importer.graph_import_ik_chains = self.graph_import_ik_chains
                    animation_files = importer.sorted_filepaths['animation']
                    imported_animations = []
                    existing_armature = utils.get_rig_prioritize_active(context)
                    for file in animation_files:
                        graph_name = Path(file).name
                        print(f'Importing Animation Tag: {graph_name}')
                        graph_armature = existing_armature
                        graph_skeleton = None
                        full_render_path = None
                        if graph_armature is None:
                            graph_armature, graph_skeleton = importer.create_animation_graph_armature(file)
                            if graph_armature is None:
                                warning = f'{graph_name}: no skeleton nodes available to create an armature'
                            else:
                                imported_objects.append(graph_armature)
                                warning = (f'{graph_name}: no armature found. Created an approximate armature '
                                           'from the animation graph. Use the original model armature for an exact match.')
                            utils.print_warning(warning)
                            self.report({'WARNING'}, warning)
                            if graph_armature is None:
                                continue
                        else:
                            render_model = (graph_armature.nwo.node_order_source.strip()
                                            or utils.get_asset_render_model())
                            if render_model:
                                full_render_path = Path(utils.get_tags_path(), utils.relative_path(render_model))

                        arm_pose = graph_armature.data.pose_position
                        graph_armature.data.pose_position = 'REST'
                        try:
                            context.view_layer.update()
                            imported_animations.extend(importer.import_animation_graph(
                                file, graph_armature, full_render_path, graph_skeleton=graph_skeleton))
                        finally:
                            graph_armature.data.pose_position = arm_pose

                    if imported_animations and self.setup_as_asset:
                        from ..tags.imported_templates import remember_component
                        remember_component(scene_nwo, "model_animation_graph", animation_files)
                    if imported_animations and set_animation_index:
                        scene_nwo.active_animation_index = len(scene_nwo.animations) - 1

                if 'scenario' in importer.extensions:
                    importer.tag_zone_set = self.tag_zone_set
                    importer.tag_bsp = self.tag_bsp if self.tag_bsp != 'all_bsps' else ''
                    importer.tag_bsp_render_only = self.tag_bsp_render_only
                    importer.tag_bsp_import_geometry = self.tag_bsp_import_geometry
                    importer.tag_bsp_skip_structure_merge = self.tag_bsp_skip_structure_merge
                    importer.tag_bsp_merge_render_collision = self.tag_bsp_merge_render_collision
                    importer.tag_import_lights = self.tag_import_lights
                    importer.tag_import_design = self.tag_import_design
                    importer.tag_scenario_import_objects = self.tag_scenario_import_objects
                    importer.tag_scenario_import_markers = self.tag_scenario_import_markers
                    importer.tag_scenario_import_ai_points = self.tag_scenario_import_ai_points
                    importer.tag_scenario_import_decals = self.tag_scenario_import_decals
                    importer.tag_scenario_import_decorators = self.tag_scenario_import_decorators
                    importer.decorator_lod = int(self.decorator_lod)
                    importer.setup_as_asset = self.setup_as_asset
                    importer.tag_sky = self.tag_sky
                    scenario_files = importer.sorted_filepaths["scenario"]
                    imported_scenario_objects = importer.import_scenarios(scenario_files, self.build_blender_materials, self.always_extract_bitmaps)
                        
                    imported_objects.extend(imported_scenario_objects)
                    
                    if for_cinematic:
                        if not scene_nwo.cinematic_scenario and scenario_files:
                            scene_nwo.cinematic_scenario = scenario_files[0]
                            if self.tag_zone_set:
                                scene_nwo.cinematic_zone_set = self.tag_zone_set
                        self.link_anchor(context, imported_scenario_objects)
                    
                elif 'scenario_structure_bsp' in importer.extensions:
                    importer.tag_bsp_render_only = self.tag_bsp_render_only
                    importer.tag_bsp_import_geometry = self.tag_bsp_import_geometry
                    importer.tag_bsp_skip_structure_merge = self.tag_bsp_skip_structure_merge
                    importer.tag_bsp_merge_render_collision = self.tag_bsp_merge_render_collision
                    importer.tag_import_lights = self.tag_import_lights
                    importer.setup_as_asset = self.setup_as_asset
                    bsp_files = importer.sorted_filepaths["scenario_structure_bsp"]
                    imported_bsp_objects = []
                    for bsp in bsp_files:
                        bsp_objects, _ = importer.import_bsp(bsp)
                        imported_bsp_objects.extend(bsp_objects)
                        set_asset(Path(bsp).suffix)
                        
                    imported_objects.extend(imported_bsp_objects)
                    
                    if for_cinematic:
                        self.link_anchor(context, imported_bsp_objects)    
                        
                elif 'scenario_structure_lighting_info' in importer.extensions:
                    info_files = importer.sorted_filepaths["scenario_structure_lighting_info"]
                    imported_info_objects = []
                    for info in info_files:
                        info_objects, info_collection, _ = importer.import_scenario_structure_lighting_info(info)
                        imported_info_objects.extend(info_objects)
                        
                    imported_objects.extend(imported_info_objects)
                    
                elif 'structure_design' in importer.extensions:
                    importer.setup_as_asset = self.setup_as_asset
                    
                    design_files = importer.sorted_filepaths["structure_design"]
                    imported_design_objects = []
                    for design in design_files:
                        design_objects = importer.import_structure_design(design)
                        imported_design_objects.extend(design_objects)
                        
                    imported_objects.extend(imported_design_objects)
                        
                elif 'prefab' in importer.extensions:
                    importer.tag_bsp_render_only = self.tag_bsp_render_only
                    importer.tag_bsp_import_geometry = self.tag_bsp_import_geometry
                    importer.tag_bsp_skip_structure_merge = self.tag_bsp_skip_structure_merge
                    importer.tag_bsp_merge_render_collision = self.tag_bsp_merge_render_collision
                    importer.tag_import_lights = self.tag_import_lights
                    importer.setup_as_asset = self.setup_as_asset
                    if self.place_at_mouse:
                        key = marker.nwo.marker_game_instance_tag_name
                        game_object_collection = importer.get_cached_game_object_collection(key)
                        imported_object_objects = []
                        if game_object_collection is None:
                            game_object_collection = importer.import_prefab(marker)
                            merged_collection = merge_collection(game_object_collection, suffix="Prefab") 
                            imported_object_objects = game_object_collection.all_objects
                            context.scene.collection.children.unlink(game_object_collection)
                            game_object_collection = importer.cache_game_object_collection(merged_collection, key)
                            # bpy.data.collections.link(game_object_collection)
                            
                        marker.instance_type = 'COLLECTION'
                        marker.instance_collection = game_object_collection
                        marker.nwo.marker_instance = True
                        imported_objects.append(marker)
                        context.collection.objects.link(marker)
                        
                        marker.select_set(True)
                        context.view_layer.objects.active = marker
                    else:
                        imported_prefab_objects = []
                        prefab_files = importer.sorted_filepaths["prefab"]
                        for file in prefab_files:
                            imported_prefab_objects.extend(importer.import_prefab(file))
                            
                        imported_objects.extend(imported_prefab_objects)
                        
                if 'polyart_asset' in importer.extensions:
                    importer.setup_as_asset = self.setup_as_asset
                    polyart_files = importer.sorted_filepaths["polyart_asset"]
                    imported_polyart_objects = []
                    for file in polyart_files:
                        imported_polyart_objects.extend(importer.import_polyart(file))
                        
                    imported_objects.extend(imported_polyart_objects)
                    
                if 'decorator_set' in importer.extensions:
                    importer.setup_as_asset = self.setup_as_asset
                    if self.place_at_mouse:
                        key = marker.nwo.marker_game_instance_tag_name, marker.nwo.marker_game_instance_tag_variant_name
                        lod = int(self.decorator_lod)
                        materials = self.build_blender_materials if importer.game == 'reach' else None
                        game_object_collection = importer.get_cached_game_object_collection(
                            *key, decorator_lod=lod, decorator_materials=materials)
                        imported_object_objects = []
                        if game_object_collection is None:
                            game_object_collection = importer.import_decorator_set(marker, self.build_blender_materials, self.always_extract_bitmaps, self.decorator_type.lower() if self.decorator_type.strip() else None, lod, True)
                            merged_collection = merge_collection(game_object_collection, suffix="Decorator") 
                            imported_object_objects = game_object_collection.all_objects
                            context.scene.collection.children.unlink(game_object_collection)
                            game_object_collection = importer.cache_game_object_collection(
                                merged_collection, *key, decorator_lod=lod, decorator_materials=materials)
                            # bpy.data.collections.link(game_object_collection)
                        elif materials and self.always_extract_bitmaps:
                            importer.refresh_decorator_preview_bitmap(key[0])
                            
                        marker.instance_type = 'COLLECTION'
                        marker.instance_collection = game_object_collection
                        marker.nwo.marker_instance = True
                        imported_objects.append(marker)
                        context.collection.objects.link(marker)
                        
                        marker.select_set(True)
                        context.view_layer.objects.active = marker
                    else:
                        decorator_files = importer.sorted_filepaths["decorator_set"]
                        imported_decorator_objects = []
                        lod = int(self.decorator_lod) if self.decorator_single_lod else 0
                        for file in decorator_files:
                            imported_decorator_objects.extend(importer.import_decorator_set(file, self.build_blender_materials, self.always_extract_bitmaps, self.decorator_type.lower() if self.decorator_type.strip() else None, lod))
                        
                        imported_objects.extend(imported_decorator_objects)
                    
                if 'particle_model' in importer.extensions:
                    particle_model_files = importer.sorted_filepaths["particle_model"]
                    imported_particle_model_objects = []
                    for file in particle_model_files:
                        particle_objects = importer.import_particle_model(file)
                        imported_particle_model_objects.extend(particle_objects)
                        
                    imported_objects.extend(imported_particle_model_objects)
                    
                # for ob in importer.to_cursor_objects:
                #     ob.matrix_world = context.scene.cursor.matrix
                do_vis_bake = False
                
                if 'cinematic' in importer.extensions:
                    # Only the cinematic root configures the asset. Actors,
                    # attachments and the environment are nested imports.
                    importer.setup_as_asset = False
                    scenario_collection = None
                    cinematic_files = importer.sorted_filepaths["cinematic"]
                    imported_cinematic_objects = []
                    imported_cinematic_actions = []
                    importer.tag_cinematic_import_scenario = self.tag_cinematic_import_scenario
                    importer.tag_cinematic_scene = self.tag_cinematic_scene
                    importer.build_control_rig = self.build_control_rig
                    importer.tag_model_override_type = RenderModelOverrideType.campaign
                    importer.graph_import_pca_data = self.graph_import_pca_data
                    importer.tag_import_attachments = self.tag_import_attachments
                    anchor_objects = {}
                    imported_cinematic_scenario_objects = []
                    
                    globals_path = Path(utils.get_tags_path(), "globals\\globals.globals")
                    project = utils.get_project()
                    film_aperture = read_cinematic_film_aperture(
                        project.game, globals_path, GlobalsTag, utils.print_warning)
                    
                    importer.tag_render = True
                    importer.tag_markers = True
                    importer.graph_scale_animations_to_skeleton = self.graph_scale_animations_to_skeleton
                    importer.tag_state = State["default"].value
                    importer.import_variant_children = True
                    importer.graph_import_animations = True
                    
                    for file in cinematic_files:
                        file_scene_datas, scenario, zone_set = importer.import_cinematic(
                            file, film_aperture, zone_set=self.tag_zone_set,
                            setup_as_asset=self.setup_as_asset)
                        scene_datas.extend(file_scene_datas)
                        
                        if scenario:
                            scene_nwo.cinematic_scenario = scenario
                            scene_nwo.cinematic_zone_set = zone_set

                        if scenario and self.tag_cinematic_import_scenario:
                            importer.tag_zone_set = zone_set
                            importer.tag_bsp_import_geometry = True
                            importer.tag_bsp_skip_structure_merge = self.tag_bsp_skip_structure_merge
                            importer.tag_bsp_merge_render_collision = self.tag_bsp_merge_render_collision
                            importer.tag_bsp_render_only = True
                            importer.tag_import_lights = self.tag_import_lights
                            importer.tag_scenario_import_objects = self.tag_scenario_import_objects
                            importer.tag_scenario_import_markers = self.tag_scenario_import_markers
                            importer.tag_scenario_import_ai_points = self.tag_scenario_import_ai_points
                            importer.tag_scenario_import_decals = self.tag_scenario_import_decals
                            importer.tag_scenario_import_decorators = self.tag_scenario_import_decorators
                            importer.tag_sky = self.tag_sky
                            imported_cinematic_scenario_objects, scenario_collection = importer.import_scenarios([scenario], self.build_blender_materials, self.always_extract_bitmaps, return_collection=True, merge_sky_to_scenario_collection=True, bsp_mask=importer.cinematic_bsp_mask)
                            
                            imported_cinematic_objects.extend(imported_cinematic_scenario_objects)
                            
                        first_scene = True
                        for sdata in file_scene_datas:
                            if first_scene:
                                # if scenario_collection is not None:
                                #     scene_collection_map[sdata.blender_scene].add(scenario_collection)
                                # if sdata.blender_scene:
                                #     context.window.scene = sdata.blender_scene
                                switch_blender_scene = sdata.blender_scene
                            
                            context.window.scene = sdata.blender_scene
                            camera_collection = bpy.data.collections.new(sdata.name)
                            context.scene.collection.children.link(camera_collection)
                            scene_imported_objects = []
                            scene_imported_actions = []
                            cinematic_camera_objects = sdata.camera_objects + sdata.extra_camera_objects
                            for ob in cinematic_camera_objects:
                                camera_collection.objects.link(ob)
                                
                            # scene_collection_map[sdata.blender_scene].add(camera_collection)
                                
                            imported_cinematic_objects.extend(cinematic_camera_objects)
                            imported_cinematic_actions.extend(sdata.actions)
                            scene_imported_objects.extend(cinematic_camera_objects)
                            scene_imported_actions.extend(sdata.actions)
                            
                            camera_light_mask = {cam: set() for cam in sdata.camera_objects}
                            light_objects_all = []
                            light_objects_corinth = []
                            cinematic_objects_collection = bpy.data.collections.new(f"objects_{sdata.name}")
                            context.scene.collection.children.link(cinematic_objects_collection)
                            # scene_collection_map[sdata.blender_scene].add(cinematic_objects_collection)
                            object_lighting_collection = bpy.data.collections.new(f"object_lighting_{sdata.name}")
                            context.scene.collection.children.link(object_lighting_collection)
                            # scene_collection_map[sdata.blender_scene].add(object_lighting_collection)

                            def setup_light(light_ob, camera_shot, receiver_collection, lighting_shot=None):
                                object_lighting_coll.objects.link(light_ob)
                                probe_camera = light_ob.get('foundry_cinematic_camera')
                                if probe_camera is not None:
                                    camera_light_mask[probe_camera].add(light_ob)
                                elif lighting_shot is None:
                                    camera_light_mask[camera_shot].add(light_ob)
                                else:
                                    from ..tags.cinematic_sh import assignment_shots
                                    for index in assignment_shots(lighting_shot, cin_object.cinematic_lighting,
                                                                  cin_object.cameras):
                                        camera_light_mask[cin_object.cameras[index]].add(light_ob)
                                light_objects_all.append(light_ob)
                                imported_cinematic_objects.append(light_ob)
                                scene_imported_objects.append(light_ob)
                                if receiver_collection is not None:
                                    light_ob.light_linking.receiver_collection = receiver_collection
                            
                            if self.tag_cinematic_import_actors:
                                camera_actor_mask = {cam: set() for cam in sdata.camera_objects}
                                camera_actor_shadows = {cam: {} for cam in sdata.camera_objects}
                                camera_actor_high_res = {cam: {} for cam in sdata.camera_objects}
                                do_vis_bake = True
                                all_actors = set()
                                actor_event_links = []
                                for cin_object in sdata.object_animations:
                                    importer.tag_variant = cin_object.variant
                                    if cin_object.object_path:
                                        imported_cinematic_object_objects, armature, render_path, model_collection = importer.import_object([cin_object.object_path], None, return_cin_stuff=True, parent_collection=cinematic_objects_collection)
                                    else:
                                        # Scenario-owned effect objects need a selectable actor
                                        # for event links, but have no model or animation graph.
                                        armature = bpy.data.objects.new(cin_object.name, bpy.data.armatures.new(cin_object.name))
                                        model_collection = bpy.data.collections.new(cin_object.name)
                                        cinematic_objects_collection.children.link(model_collection)
                                        model_collection.objects.link(armature)
                                        imported_cinematic_object_objects, render_path = [armature], None
                                        armature.nwo.cinematic_objectless = True
                                        if cin_object.graph_path:
                                            importer.import_cinematic_graph_skeleton(cin_object.graph_path, armature)
                                    imported_cinematic_objects.extend(imported_cinematic_object_objects)
                                    scene_imported_objects.extend(imported_cinematic_object_objects)
                                    cin_object.armature = armature
                                    if armature is None:
                                        utils.print_warning(f'{cin_object.name}: object has no imported armature; skipping cinematic animation')
                                        continue
                                    armature.name = cin_object.name
                                    armature.nwo.cinematic_variant = cin_object.variant
                                    for prop, value in cin_object.settings.items():
                                        setattr(armature.nwo, prop, value)
                                    if 'preload_textures' in cin_object.settings:
                                        armature.nwo[CinematicCameraDocument.ACTOR_PRELOAD_BASELINE] = armature.nwo.preload_textures
                                    if cin_object.high_res_shots is not None:
                                        armature.nwo[CinematicCameraDocument.ACTOR_HIGH_RES_BASELINE] = {
                                            str(shot): 'ON' if shot in cin_object.high_res_shots else 'OFF'
                                            for shot in cin_object.cameras
                                        }
                                    from ..tags.cinematic_lighting_profile import store_imported_assignments
                                    authored_lighting = store_imported_assignments(
                                        armature, sdata.blender_scene, cin_object.cinematic_lighting or ())

                                    for event_index in cin_object.events:
                                        actor_event_links.append((event_index, armature))

                                    model_collection.name = cin_object.name
                                    animation_start = len(scene_nwo.animations)
                                    cin_actions = []
                                    if cin_object.graph_path:
                                        previous_filter = importer.tag_animation_filter
                                        importer.tag_animation_filter = f'{cin_object.identifier}_'
                                        try:
                                            cin_actions = importer.import_animation_graph(cin_object.graph_path, armature, render_path,
                                                                                          cinematic=True)
                                        finally:
                                            importer.tag_animation_filter = previous_filter
                                    # Shared graphs contain clips for several actors. Keep stable
                                    # collection indices and match this actor's identifier exactly.
                                    cin_object.animations = cinematic_animation_shots(
                                        ((i, scene_nwo.animations[i].name)
                                         for i in range(animation_start, len(scene_nwo.animations))),
                                        cin_object.identifier, cin_object.cameras)
                                    if cin_object.graph_path and not cin_object.animations:
                                        utils.print_warning(f'{cin_object.name}: no clips match identifier {cin_object.identifier!r}')
                                    imported_cinematic_actions.extend(cin_actions)
                                    scene_imported_actions.extend(cin_actions)
                                    attached_objects = importer.import_cinematic_attachments(
                                        cin_object, armature, imported_cinematic_object_objects, model_collection)
                                    attachment_actors = {ob for ob in attached_objects if ob.type == 'ARMATURE'}
                                    imported_cinematic_objects.extend(attached_objects)
                                    scene_imported_objects.extend(attached_objects)
                                    all_actors.add(armature)
                                    all_actors.update(attachment_actors)
                                    for shot_index, cam in cin_object.cameras.items():
                                        camera_actor_mask[cam].add(armature)
                                        camera_actor_mask[cam].update(attachment_actors)
                                        if cin_object.shadow_shots is not None:
                                            camera_actor_shadows[cam][armature] = shot_index in cin_object.shadow_shots
                                        if cin_object.high_res_shots is not None:
                                            camera_actor_high_res[cam][armature] = shot_index in cin_object.high_res_shots
                                        
                                    # Lighting
                                    if not self.tag_import_lights or cin_object.cinematic_lighting is None:
                                        continue
                                    
                                    utils.print_bullet(f"Adding cinematic lighting for {cin_object.name}")
                                    if cin_object.object_path and any(a.dynamic_lights for a in cin_object.cinematic_lighting):
                                        with ObjectTag(path=cin_object.object_path) as object_tag:
                                            armature['foundry_cinematic_bounding_offset'] = tuple(
                                                object_tag.value(object_tag.object_struct(), 'bounding offset').to_array())
                                    markers = {m.name: m for m in imported_cinematic_object_objects if m.type == 'EMPTY'}
                                    object_lighting_coll = bpy.data.collections.new(f"{armature.name}_lighting")
                                    object_lighting_coll['foundry_authored_lighting'] = True
                                    object_lighting_collection.children.link(object_lighting_coll)
                                    
                                    for assignment_index, lighting_shot in enumerate(cin_object.cinematic_lighting):
                                        marker = markers.get(lighting_shot.marker)
                                        if marker is None and lighting_shot.marker:
                                            marker = next((m for m in markers.values()
                                                           if m.nwo.marker_model_group == lighting_shot.marker), None)
                                        camera = cin_object.cameras.get(lighting_shot.shot_index)
                                        if camera is None:
                                            continue
                                        rig = None
                                        try:
                                            from ..tags.cinematic_sh import assignment_shots
                                            active_cameras = tuple(cin_object.cameras[i] for i in assignment_shots(
                                                lighting_shot, cin_object.cinematic_lighting, cin_object.cameras))
                                            rig, preview_lights = lighting_shot.create_preview(
                                                armature, marker, camera, object_lighting_coll, active_cameras,
                                                import_sh=self.tag_import_sh_lighting)
                                        except (ValueError, ArithmeticError) as error:
                                            utils.print_warning(f'{lighting_shot.template}: cannot preview cinematic lighting: {error}')
                                        else:
                                            if rig is not None:
                                                authored_lighting[assignment_index].preview_rig = rig
                                                imported_cinematic_objects.append(rig)
                                                scene_imported_objects.append(rig)
                                            for light_ob in preview_lights:
                                                setup_light(light_ob, camera, model_collection, lighting_shot)
                                        for idx, vmf_light in enumerate(lighting_shot.vmf_lights):
                                            c = cin_object.cameras.get(lighting_shot.shot_index)
                                            if c is None:
                                                continue
                                            light_name = f"{armature.name}_light_2_shot_{lighting_shot.shot_index + 1}" if idx == 1 else f"{armature.name}_light_1_shot_{lighting_shot.shot_index + 1}"
                                            setup_light(vmf_light.to_blender(armature, marker, light_name), c, model_collection, lighting_shot)
                                            
                                        for idx, dynamic_light in enumerate(lighting_shot.dynamic_lights):
                                            c = cin_object.cameras.get(lighting_shot.shot_index)
                                            if c is None:
                                                continue
                                            light_name = f"{armature.name}_dynamic_light_{lighting_shot.marker}_shot_{lighting_shot.shot_index + 1}" if (lighting_shot.marker and dynamic_light.use_marker) else f"{armature.name}_dynamic_light_shot_{lighting_shot.shot_index + 1}"
                                            l_ob = dynamic_light.to_blender(armature, marker, light_name, c)
                                            if rig is not None:
                                                l_ob['foundry_cinematic_rig'] = rig
                                            setup_light(l_ob, c, None, lighting_shot)
                                            shot_start = sdata.shot_frames[lighting_shot.shot_index]
                                            cinematic_dynamic_lights[sdata.blender_scene, shot_start].append(
                                                (dynamic_light, l_ob, armature, marker, c))
                                
                                for cam, actors in camera_actor_mask.items():
                                    apply_cinematic_actor_settings(cam, actors, all_actors,
                                                                   camera_actor_shadows[cam], camera_actor_high_res[cam])
                            
                            if self.tag_import_lights:
                                do_vis_bake = True
                                
                                for lighting_info in sdata.lighting_infos:
                                    light_objects, light_collection, camera_lights = importer.import_scenario_structure_lighting_info(lighting_info, cinematic_cameras=sdata.camera_objects)
                                    for cam, lights in camera_lights.items():
                                        camera_light_mask[cam].update(lights)
                                    light_objects_all.extend(light_objects)
                                    light_objects_corinth.extend(light_objects)
                                    # scene_collection_map[sdata.blender_scene].add(light_collection)
                                    imported_cinematic_objects.extend(light_objects)
                                    scene_imported_objects.extend(light_objects)
                                    
                                for cam, lights in camera_light_mask.items():
                                    cam_lights = cam.nwo.cinematic_lights
                                    if len(lights) >= len(light_objects_all):
                                        exclude_lights = set(light_objects_all).difference(lights)
                                        cam.nwo.cinematic_lights_type = 'exclude'
                                        for l in exclude_lights:
                                            cam_lights.add().light = l
                                    else:
                                        cam.nwo.cinematic_lights_type = 'include'
                                        for l in lights:
                                            cam_lights.add().light = l

                            anchor_position = Vector.Fill(3, 0)
                            anchor_facing = Vector.Fill(3, 0)
                            if scenario:
                                with ScenarioMetadataTag(path=scenario) as scenario_tag:
                                    source_anchor = scenario_tag.cutscene_anchor(sdata.anchor_name)
                                    if source_anchor is not None:
                                        anchor_position = Vector(source_anchor[0])
                                        anchor_facing = Vector(source_anchor[1])
                            anchor = bpy.data.objects.new(name=sdata.anchor_name, object_data=None)
                            anchor.nwo.is_frame = True
                            anchor.nwo.export_this = False
                            anchor.empty_display_size = (1 / 0.03048) * import_transform.scale_factor()
                            anchor.matrix_world = import_transform.cinematic_anchor_matrix(anchor_position, anchor_facing)
                            context.scene.collection.objects.link(anchor)
                            sdata.blender_scene.nwo.cinematic_anchor = anchor
                            imported_cinematic_objects.append(anchor)
                            scene_imported_objects.append(anchor)

                            if imported_cinematic_scenario_objects:
                                scenario_instance_empty = bpy.data.objects.new(scenario_collection.name, object_data=None)
                                context.scene.collection.objects.link(scenario_instance_empty)
                                # scene_collection_map[sdata.blender_scene].add(scenario_instance_empty)
                                scenario_instance_empty.instance_type = 'COLLECTION'
                                scenario_instance_empty.instance_collection = scenario_collection
                                imported_cinematic_objects.append(scenario_instance_empty)
                                scene_imported_objects.append(scenario_instance_empty)
                                
                                anchor_objects[anchor] = imported_cinematic_scenario_objects
                                scenario_instance_empty.parent = anchor
                                scenario_instance_empty.parent_type = 'OBJECT'
                                scenario_instance_empty.matrix_parent_inverse = Matrix.Identity(4)
                                scenario_instance_empty.matrix_local = Matrix.Identity(4)
                            
                            for ob in light_objects_corinth:
                                ob.parent = anchor
                                ob.parent_type = 'OBJECT'

                            if self.tag_cinematic_import_actors:
                                cinematic_events = sdata.blender_scene.nwo.cinematic_events
                                for event_index, actor in actor_event_links:
                                    if event_index < len(cinematic_events):
                                        e = cinematic_events[event_index]
                                        if e.type == 'EFFECT':
                                            e.marker = actor
                                        else:
                                            e.actor = actor
                                if project.game == 'reach':
                                    NativeCinematicSceneTag.bind_imported_timeline_actors(sdata.blender_scene.nwo)
                                if project.game in {'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'}:
                                    actors_by_name = {obj.name: obj.armature for obj in sdata.object_animations
                                                      if obj.armature is not None}
                                    for camera in sdata.camera_objects:
                                        for plane in camera.nwo.clip_planes:
                                            for subject in plane.subjects:
                                                if (actor := actors_by_name.get(subject.actor_name)) is not None:
                                                    subject.actor = actor

                            # scene_collection_map[sdata.blender_scene].add(anchor)
                            first_scene = False
                            
                    imported_objects.extend(imported_cinematic_objects)

                    # for anchor, scen_objects in anchor_objects.items():
                    #     for ob in scen_objects:
                    #         if not ob.parent:
                    #             ob.parent = anchor
                    #             ob.parent_type = 'OBJECT'

                if importer.pca_info:
                    print(f"Importing PCA Animations from {len(importer.pca_info)} tag{'' if len(importer.pca_info) == 1 else 's'}")
                    shape_key_actions = {}
                    for info in importer.pca_info:
                        with PCAAnimationTag(path=info.pca_path) as pca:
                            shape_key_actions.update(pca.to_blender(info.pca_animations, info.pca_groups, info.objects))
                            
                    for (action, slot), shape_keys in shape_key_actions.items():
                        
                        fcurves = utils.get_fcurves(action, slot)
                        existing_paths = {fcu.data_path for fcu in fcurves}

                        for kb in shape_keys.key_blocks:
                            if kb.name == "Basis":
                                continue

                            data_path = f'key_blocks["{kb.name}"].value'

                            if data_path not in existing_paths:
                                fcu = fcurves.new(data_path=data_path)
                                kp = fcu.keyframe_points.insert(frame=1, value=0.0, options={'FAST'})
                                kp.interpolation = 'LINEAR'
                
                if scene_datas and self.tag_cinematic_import_actors:
                    print("--- Creating NLA tracks for cinematic")
                    for sdata in scene_datas:
                        add_scene_data_to_nla(sdata, scene_nwo)
                
                foundry_output.operation_stage('Setting up materials', files_end, materials_end)
                setup_materials(context, importer, starting_materials, imported_objects, self.build_blender_materials, self.always_extract_bitmaps, importer.emissive_meshes)

                camera_start = materials_end
                if 'bitmap' in importer.extensions:
                    bitmap_files = importer.sorted_filepaths["bitmap"]
                    if not bitmap_files:
                        self.nothing_imported = True
                    else:
                        bitmap_end = 0.94
                        if 'camera_track' in importer.extensions:
                            bitmap_end = materials_end + 0.8 * (bitmap_end - materials_end)
                        extract_end = bitmap_end
                        if self.import_images_to_blender:
                            extract_end = materials_end + 0.8 * (bitmap_end - materials_end)
                        foundry_output.operation_stage('Extracting bitmaps', materials_end, extract_end)
                        extracted_bitmaps = importer.extract_bitmaps(bitmap_files, self.extracted_bitmap_format)
                        if self.import_images_to_blender:
                            foundry_output.operation_stage('Loading bitmaps', extract_end, bitmap_end)
                            importer.load_bitmaps(extracted_bitmaps, self.images_fake_user)
                        camera_start = bitmap_end
                                    
                        self.report({'INFO'}, f"Extracted {'and imported' if self.import_images_to_blender else ''} {len(bitmap_files)} bitmaps")
                        
                if 'camera_track' in importer.extensions:
                    foundry_output.operation_stage('Importing camera tracks', camera_start, 0.94)
                    camera_track_files = importer.sorted_filepaths["camera_track"]
                    cameras, actions = importer.import_camera_tracks(camera_track_files, self.camera_track_animation_scale)
                    
                    if scene_nwo.animations:
                        scene_nwo.active_animation_index = len(scene_nwo.animations) - 1
                        
                foundry_output.operation_stage('Finalizing import', 0.94, 0.99)
                if self.generate_frames and imported_animations and 'jma' in importer.extensions:
                    generator = FrameGenerator(a for a in scene_nwo.animations if a not in current_animations)
                    generator.generate()

                importer.bake_imported_control_rig_actions()
                if self.tag_cinematic_import_actors:
                    for sdata in scene_datas:
                        importer.import_cinematic_animation_events(sdata)
                place_cinematic_dynamic_lights(context, cinematic_dynamic_lights)
                    
                # if importer.deferred_parenting:
                #     for ob, parent in importer.deferred_parenting.items():
                #         if ob.name in bpy.data.objects and parent.name in bpy.data.objects:
                #             ob.parent = parent
                
                # for bscene, v in scene_collection_map.items():
                #     for ob_or_collection in v:
                #         if isinstance(ob_or_collection, bpy.types.Object):
                #             utils.unlink(ob_or_collection)
                #             bscene.collection.objects.link(ob_or_collection)
                #         else:
                #             context.scene.collection.children.unlink(ob_or_collection)
                #             bscene.collection.children.link(ob_or_collection)
                
                if do_vis_bake:
                    for sdata in scene_datas:
                        context.window.scene = sdata.blender_scene
                        context.view_layer.update()
                        utils.print_step(f"Baking object visibility to keyframes for {sdata.blender_scene.name}")
                        bake_vis_to_keyframes(context)

                if switch_blender_scene is not None and context.window.scene != switch_blender_scene:
                    context.window.scene = switch_blender_scene
                    
                apply_prefix_bulk(imported_objects)
                
                for op in deferred_ops:
                    op()

                if self.make_meshes_editable:
                    make_imported_meshes_editable(starting_meshes)
                set_imported_face_prop_colors(starting_meshes)
                    
                # # Clamp lights
                # utils.print_tag("Clamping Lights")
                # lights = {l.data for l in imported_objects if l.type == 'LIGHT' and l.data.type != 'SUN' and l.data.nwo.light_far_attenuation_end > 0.0 and l.data.energy > 30}
                # for l in lights:
                #     l.energy = max(min(l.energy, utils.calc_max_intensity(l.nwo.light_far_attenuation_end, 0.05)), 30)
                #     # l.nwo.light_far_attenuation_end = 0
                        
                if cancel_monitor.stop():
                    raise KeyboardInterrupt
            except KeyboardInterrupt:
                cancel_monitor.stop()
                utils.print_warning("\nIMPORT CANCELLED BY USER")
                self.user_cancelled = True
                failed = True
            except Exception as e:
                cancel_monitor.stop()
                failed = True
                if isinstance(e, (RuntimeError, ValueError)):
                    utils.print_warning(str(e))
                    self.report({'WARNING'}, str(e))
                else:
                    utils.print_error("\n\nException hit. Please include in report\n")
                    traceback.print_exc()
                    print("FOUNDRY VERSION: ", utils.get_version_string())
                    utils.print_warning(
                        "Import failed spectacularly. Please let the developer know: https://github.com/ILoveAGoodCrisp/Foundry/issues\n"
                    )
                    utils.print_error(
                        "\n!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!\n"
                    )
                    failed = True

            finally:
                cancel_monitor.close()

        
        end = time.perf_counter()
        if self.user_cancelled:
            self.report({'WARNING'}, "Import cancelled by user")
        elif failed:
            utils.print_error("IMPORT FAILED")
            self.report({'WARNING'}, "Import failed")
        elif self.nothing_imported:
            print("No Folders/Filepaths supplied")
            self.report({'WARNING'}, "Nothing imported. No filepaths/folders supplied")
        else:
            print(
                "\n-----------------------------------------------------------------------"
            )
            print(f"Import Completed in {utils.human_time(end - start)}")
            if importer.mcc_warnings:
                suffix = f' ({len(importer.mcc_warnings)} warnings; see Foundry Output)' if len(importer.mcc_warnings) > 1 else ''
                self.report({'WARNING'}, 'MCC customisation: ' + importer.mcc_warnings[0] + suffix)

            print(
                "-----------------------------------------------------------------------\n"
            )
        
        if failed and bpy.ops.ed.undo_push.poll():
            bpy.ops.ed.undo_push()
            if bpy.ops.ed.undo.poll():
                bpy.ops.ed.undo()
        
        clear_cache()
        utils.clear_external_project()
        if self.user_cancelled:
            self._output_outcome = 'cancelled'
        elif not failed and not self.nothing_imported:
            self._output_outcome = 'success'
        if self.cancel_on_failure and (failed or self.nothing_imported):return {'CANCELLED'}
        return {'FINISHED'}
    
    def link_anchor(self, context, objects):
        scene_nwo = utils.get_scene_props()
        if self.anchor is None:
            if scene_nwo.cinematic_anchor is None:
                self.anchor = bpy.data.objects.new(name="Anchor", object_data=None)
                context.scene.collection.objects.link(self.anchor)
                scene_nwo.cinematic_anchor = self.anchor
            else:
                self.anchor = scene_nwo.cinematic_anchor
        for ob in objects:
            if not ob.parent:
                ob.parent = self.anchor
                ob.parent_type = 'OBJECT'
    
    def invoke(self, context, event):
        self.show_import_options = True
        self.hide_props_region = True

        scopes = set(self.scope.split(',')) if self.scope else set()
        if 'bitmap' in scopes:
            self.directory = utils.get_tags_path()
        elif 'camera_track' in scopes:
            cameras_dir = Path(utils.get_tags_path(), 'camera')
            if cameras_dir.exists():
                self.directory = str(cameras_dir)
            else:
                self.directory = utils.get_tags_path()
        else:
            self.directory = ''
            self.filepath = ''
            
        self.filename = ''
        if not scopes:
            self.filter_glob = "*"
        else:
            extensions = (extension for kind, suffixes in filetype_suffixes if kind in scopes
                          for extension in suffixes if extension.startswith('.'))
            self.filter_glob = tag_file_filter(*extensions)
            if 'sidecar' in scopes and self.filter_glob != '*':
                self.filter_glob += ';sidecar.xml'
            if scopes.intersection({'jms', 'jma'}):
                self.legacy_okay = True
            if len(self.filter_glob) > MAX_FILTER_LENGTH:
                self.filter_glob = '*'
            
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}
    
    def draw(self, context):
        # Import options are shown after file selection by NWO_OT_ImportFromDrop.
        pass
            
class JMSMaterialSlot:
    @classmethod
    def from_material(cls, material, game, scale=1):
        """Read toolset properties without renaming or editing the source material."""
        props = material.ass_jms
        source_name = props.name_override.strip() or re.sub(r'\.\d{3}$', '', material.name)
        result = cls.from_name(source_name)
        for target, source in (
            ('two_sided', 'two_sided'), ('transparent_one_sided', 'transparent_1_sided'),
            ('transparent_two_sided', 'transparent_2_sided'), ('render_only', 'render_only'),
            ('collision_only', 'collision_only'), ('sphere_collision_only', 'sphere_collision_only'),
            ('fog_plane', 'fog_plane'), ('ladder', 'ladder'), ('breakable', 'breakable'),
            ('ai_deafening', 'ai_deafening'), ('no_shadow', 'no_shadow'), ('shadow_only', 'shadow_only'),
            ('lightmap_only', 'lightmap_only'), ('precise', 'precise'), ('portal_one_way', 'portal_1_way'),
            ('portal_door', 'portal_door'), ('portal_vis_blocker', 'portal_vis_blocker'),
            ('ignored_by_lightmaps', 'ignored_by_lightmaps'), ('blocks_sound', 'blocks_sound'),
            ('decal_offset', 'decal_offset'), ('water_surface', 'water_surface'), ('slip_surface', 'slip_surface'),
        ):
            setattr(result, target, getattr(result, target) or getattr(props, source))
        result.portal_exact = game == 'halo1' and (
            props.portal_exact or result.name.startswith('+exactportal'))
        # A period is an H1 exact-portal / H2 shadow-only suffix, but Blender
        # also appends .001 to duplicate material names.
        symbol_name = re.sub(r'\.\d{3}$', '', result.material.name).rstrip()
        if symbol_name.endswith('.'):
            if game == 'halo1':
                result.portal_exact = True
            elif game == 'halo2':
                result.shadow_only = True
        jms_resolution = game == 'halo2' and props.lightmap_resolution_scale > 0
        resolution = props.lightmap_resolution_scale if jms_resolution else props.lightmap_res
        if jms_resolution or resolution != 1:
            result.lightmap_resolution_scale_legacy = resolution
            result.lightmap_resolution_scale = utils.clamp(int(resolution * 3), 1, 7)
        result.ignore_default_resolution = props.ignore_default_res_scale
        result.lightmap_photon_fidelity = getattr(props, 'photon_fidelity', 1)
        result.lightmap_additive_transparency = tuple(props.additive_transparency) if any(props.additive_transparency) else None
        result.lightmap_translucency_tint_color = tuple(props.two_sided_transparent_tint) if any(props.two_sided_transparent_tint) else None
        result.lightmap_transparency_override = props.override_lightmap_transparency
        if game == 'halo2' and props.lightmap_power_scale > 0:
            result.emissive_power_scale = props.lightmap_power_scale
        result.emissive_power = props.power
        result.emissive_color = tuple(props.color)
        result.emissive_quality = props.quality
        result.emissive_per_unit = props.power_per_unit_area
        result.emissive_shader_gel = props.use_shader_gel
        result.emissive_focus = radians(180 * (1 - min(props.emissive_focus, 1)))
        result.emissive_attenuation = props.attenuation_enabled
        result.emissive_attenuation_mode = 'ENABLED' if props.attenuation_enabled else 'DISABLED'
        result.emissive_attenuation_falloff = props.falloff_distance * scale
        result.emissive_attenuation_cutoff = props.cutoff_distance * scale
        result.emissive_frustum = bool(getattr(props, 'is_bm', False))
        result.emissive_frustum_blend = getattr(props, 'frustum_blend', 0.0)
        result.emissive_frustum_falloff = radians(getattr(props, 'frustum_falloff', 25.0))
        result.emissive_frustum_cutoff = radians(getattr(props, 'frustum_cutoff', 45.0))
        result.emissive_half_life = (props.lightmap_half_life * scale
                                     if game == 'halo2' and props.lightmap_half_life > 0 else None)
        result.mesh_type = 'portal' if result.portal_exact else result._mesh_type_from_special_name()
        return result

    @classmethod
    def from_name(cls, name):
        """Read file material flags without creating Blender materials."""
        from types import SimpleNamespace
        result = cls.__new__(cls)
        result.material = SimpleNamespace(name=name)
        result.name = name
        result._material_props_from_name()
        result.emissive_power = None
        result.emissive_color, result.emissive_quality = (1, 1, 1), 1.0
        result.emissive_per_unit, result.emissive_shader_gel = False, False
        result.emissive_focus = radians(180)
        result.emissive_attenuation_mode = 'AUTO'
        result.emissive_attenuation_falloff = result.emissive_attenuation_cutoff = 0.0
        result.emissive_bounce_ratio = 1.0
        result.emissive_frustum = False
        result.emissive_frustum_blend = 0.0
        result.emissive_frustum_falloff = radians(25)
        result.emissive_frustum_cutoff = radians(45)
        result.material.name = re.sub(r'\b(?:lm|lp|hl|ds|pf|lt|to|at|ro):\S+', '', name,
                                      flags=re.IGNORECASE).strip()
        result.mesh_type = result._mesh_type_from_special_name()
        return result

        
    def _mesh_type_from_special_name(self):
        name = self.material.name
        if name.startswith('+weather'):
            return 'weather_polyhedron'
        elif name.startswith(('+portal', '+exactportal')) or self.portal_one_way or self.portal_vis_blocker:
            return 'portal'
        elif name.startswith('+seam') and not name.startswith('+seams'):
            return 'seam'
        elif name.startswith('+soft_ceiling'):
            return 'soft_ceiling'
        elif name.startswith('+soft_kill'):
            return 'soft_kill'
        elif name.startswith('+slip_surface'):
            return 'slip_surface'
        elif self.fog_plane:
            return 'fog'
        elif self.water_surface:
            return 'water_surface'
        
        return 'default'
            
        
    def _material_props_from_name(self):
        name = self.material.name
        shader = re.sub(r'\b(?:lm|lp|hl|ds|pf|lt|to|at|ro):\S+', '', name,
                        flags=re.IGNORECASE).strip()
        # Tool reads trailing material symbols. Interior punctuation is part
        # of the shader name, including Max's stock "Material #3451" names.
        symbols = "%#?!@*$^-&=.;)><|~({]}['"
        # Max may separate trailing symbols with spaces (Delta Halo uses
        # "ocean_shore%! ( lm:0.001"). Preserve the whole group so render-only
        # surfaces do not accidentally become solid BSP collision.
        flags = shader[len(shader.rstrip(symbols + ' \t')):]
        self.two_sided = '%' in flags
        self.transparent_one_sided = '#' in flags
        self.transparent_two_sided = '?' in flags
        self.render_only = '!' in flags
        self.collision_only = '@' in flags
        self.sphere_collision_only = '*' in flags
        self.fog_plane = '$' in flags
        self.ladder = '^' in flags
        self.breakable = '-' in flags
        self.ai_deafening = '&' in flags
        self.no_shadow = '=' in flags
        self.lightmap_only = ';' in flags
        self.shadow_only = False
        self.precise = ')' in flags
        self.portal_exact = name.startswith('+exactportal')
        self.portal_one_way = '<' in flags
        self.portal_door = '|' in flags
        self.portal_vis_blocker = '~' in flags
        self.ignored_by_lightmaps = '{' in flags
        self.blocks_sound = '}' in flags
        self.decal_offset = '[' in flags
        self.water_surface = "'" in flags or shader.startswith("'")
        self.slip_surface = ']' in flags
        
        self.emissive_power_scale = None
        self.emissive_half_life = None

        # lighting props
        self.lightmap_resolution_scale = None
        self.lightmap_resolution_scale_legacy = None
        self.lightmap_translucency_tint_color = None
        self.lightmap_additive_transparency = None
        self.lightmap_transparency_override = None
        self.lightmap_photon_fidelity = 1
        
        parts = name.split()
        if len(parts) > 1 and (parts[0].lower().startswith(utils.legacy_lightmap_prefixes) or parts[-1].lower().startswith(utils.legacy_lightmap_prefixes)):
            pattern = r'(' + '|'.join(utils.legacy_lightmap_prefixes) + r')((?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)'
            matches = re.findall(pattern, name, flags=re.IGNORECASE)
            for match_groups in matches:
                if len(match_groups) <= 1:
                    continue
                match match_groups[0].lower():
                    case 'lp:':
                        self.emissive_power_scale = float(match_groups[1])
                    case 'hl:':
                        self.emissive_half_life = float(match_groups[1])
                    case 'lm:':
                        value = float(match_groups[1])
                        self.lightmap_resolution_scale_legacy = value
                        self.lightmap_resolution_scale = utils.clamp(int(value * 3), 1, 7)
        
    def __eq__(self, __value: 'JMSMaterialSlot') -> bool:
        if not isinstance(__value, self.__class__):
            return False
        if self.two_sided != __value.two_sided:
            return False
        if self.transparent_one_sided != __value.transparent_one_sided:
            return False
        if self.transparent_two_sided != __value.transparent_two_sided:
            return False
        if self.render_only != __value.render_only:
            return False
        if self.collision_only != __value.collision_only:
            return False
        if self.sphere_collision_only != __value.sphere_collision_only:
            return False
        if self.fog_plane != __value.fog_plane:
            return False
        if self.ladder != __value.ladder:
            return False
        if self.breakable != __value.breakable:
            return False
        if self.ai_deafening != __value.ai_deafening:
            return False
        if self.no_shadow != __value.no_shadow:
            return False
        if self.shadow_only != __value.shadow_only:
            return False
        if self.lightmap_only != __value.lightmap_only:
            return False
        if self.precise != __value.precise:
            return False
        if self.portal_one_way != __value.portal_one_way:
            return False
        if self.portal_door != __value.portal_door:
            return False
        if self.portal_vis_blocker != __value.portal_vis_blocker:
            return False
        if self.ignored_by_lightmaps != __value.ignored_by_lightmaps:
            return False
        if self.blocks_sound != __value.blocks_sound:
            return False
        if self.decal_offset != __value.decal_offset:
            return False
        if self.water_surface != __value.water_surface:
            return False
        if self.slip_surface != __value.slip_surface:
            return False
        
        if self.lightmap_resolution_scale != __value.lightmap_resolution_scale: return False
        if self.lightmap_resolution_scale_legacy != __value.lightmap_resolution_scale_legacy: return False
        if self.lightmap_translucency_tint_color != __value.lightmap_translucency_tint_color: return False
        if self.lightmap_additive_transparency != __value.lightmap_additive_transparency: return False
        if self.lightmap_transparency_override != __value.lightmap_transparency_override: return False
        
        if getattr(self, 'emissive_power_scale', None) != getattr(__value, 'emissive_power_scale', None): return False
        if self.emissive_half_life != __value.emissive_half_life: return False
        if self.emissive_power != __value.emissive_power: return False
        if self.emissive_color != __value.emissive_color: return False
        if self.emissive_quality != __value.emissive_quality: return False
        if self.emissive_per_unit != __value.emissive_per_unit: return False
        if self.emissive_shader_gel != __value.emissive_shader_gel: return False
        if self.emissive_focus != __value.emissive_focus: return False
        if self.emissive_attenuation_mode != __value.emissive_attenuation_mode: return False
        if self.emissive_attenuation_falloff != __value.emissive_attenuation_falloff: return False
        if self.emissive_attenuation_cutoff != __value.emissive_attenuation_cutoff: return False
        if self.emissive_frustum != __value.emissive_frustum: return False
        if self.emissive_frustum_blend != __value.emissive_frustum_blend: return False
        if self.emissive_frustum_falloff != __value.emissive_frustum_falloff: return False
        if self.emissive_frustum_cutoff != __value.emissive_frustum_cutoff: return False
        
        return True

class PCAInfo:
    def __init__(self):
        self.start_frame = 1
        self.objects = []
        self.pca_animations = {}
        self.pca_groups = {}
        self.pca_path = None

def _game_object_import(import_method):
    @wraps(import_method)
    def wrapped(self, *args, **kwargs):
        source = args[0] if args else kwargs.get('paths', kwargs.get('file'))
        if isinstance(source, bpy.types.Object):
            # Includes nested child models and compiled, GR2, and JMS sources.
            with utils.suspend_scene_set_registration():
                return import_method(self, *args, **kwargs)
        return import_method(self, *args, **kwargs)
    return wrapped


def _model_tag_import(import_method):
    @wraps(import_method)
    def wrapped(self, *args, **kwargs):
        if not (self.setup_as_asset or self.for_cinematic) and utils.set_type_from_asset(self.scene_nwo) == 'SCENARIO':
            # Source model sets do not define the destination's BSPs or layers.
            with utils.suspend_scene_set_registration():
                return import_method(self, *args, **kwargs)
        return import_method(self, *args, **kwargs)
    return wrapped


class NWOImporter:
    @property
    def tag_bsp_import_havok(self):
        """Serialized structure collision follows the Render Geometry Only switch."""
        return self.corinth and not self.tag_bsp_render_only and not self.for_cinematic

    def __init__(self, context, filepaths=None, scope=None, existing_scene=False):
        self.scene_nwo = utils.get_scene_props()
        self.scene_nwo_export = utils.get_export_props()
        source_project = utils.get_project(self.scene_nwo.scene_project)
        self.game = source_project.game if source_project is not None else 'reach'
        target_project = utils.get_project(self.scene_nwo.scene_project, use_external=False)
        self.target_game = target_project.game if target_project is not None else self.game
        self.build_materials_for_project = False
        self.filepaths = list(filepaths) if filepaths else []
        self.context = context
        self.scene = context.scene
        self.scene_collection = self.scene.collection
        self.tags_dir = source_project.tags_directory if source_project is not None else ''
        self.tags_path = Path(self.tags_dir)
        self.mesh_objects = []
        self.marker_objects = []
        self.extensions = set()
        self.existing_scene = existing_scene
        self.apply_materials = utils.get_prefs().apply_materials
        self.prefix_setting = utils.get_prefs().apply_prefix
        self.corinth = utils.is_corinth(context)
        self.tag_render = False
        self.render_lod = 'HIGHEST'
        self.tag_markers = False
        self.tag_collision = False
        self.tag_physics = False
        self.graph_scale_animations_to_skeleton = False
        self.tag_animation = False
        self.convert_animations = True
        self.graph_import_animations = False
        self.graph_bake_to_control_rig = True
        self.graph_import_pca_data = False
        self.graph_generate_renames = False
        self.graph_import_events = False
        self.graph_import_ik_chains = False
        self.import_fp_arms = FPARMS.NONE
        self.add_biped_controller = None
        # self.to_cursor_objects = set()
        self.tag_variant = ""
        self.mcc_interface = None
        self.mcc_signature = ''
        self.mcc_warnings = []
        self.tag_permutation = ""
        self.halo1_permutation_index = 0
        self.tag_state = -1
        self.tag_zone_set = ""
        self.tag_bsp = ""
        self.tag_bsp_render_only = False
        self.tag_bsp_import_geometry = False
        self.tag_bsp_skip_structure_merge = False
        self.tag_bsp_merge_render_collision = True
        self.tag_import_lights = False
        self.tag_import_design = False
        self.tag_scenario_import_objects = False
        self.tag_scenario_import_markers = False
        self.tag_scenario_import_ai_points = False
        self.tag_scenario_import_decals = False
        self.tag_scenario_import_decorators = False
        self.decorator_lod = 0
        self.tag_animation_filter = ""
        self.import_variant_children = False
        self.import_reference_camera_tracks = False
        self.vehicle_biped_armature = None
        self.vehicle_biped_matrix = None
        self.vehicle_seat = '0'
        self.weapon_parent_armature = None
        self.weapon_secondary = False
        self.weapon_left_hand = False
        self.import_biped_weapon = False
        self.biped_weapon_source = BIPED_WEAPON_SOURCE_BIPED_TAG
        self.import_biped_weapon_non_export = True
        self.setup_as_asset = False
        self.tag_sky = ""
        self.for_cinematic = self.scene_nwo.asset_type == "cinematic"
        self.obs_for_props = {}
        self.attachments = []
        self.fp_arms_imported = False
        self.deferred_parenting = {}
        self.game_object_collection_cache = None
        self._refreshed_decorator_bitmaps: set[Path] = set()
        self.region_names = {entry.name for entry in self.scene_nwo.regions_table}
        self.permutation_names = {entry.name for entry in self.scene_nwo.permutations_table}
        if self.filepaths:
            self.sorted_filepaths = self.group_filetypes(scope)
        else:
            self.sorted_filepaths = []
        self.for_cinematic = self.for_cinematic or 'cinematic' in self.extensions
        
        convention = CoordinateSystem.from_scene(self.scene_nwo)
        self.scale_factor = convention.from_halo_scale
        self.to_x_rot = convention.to_halo_rotation
        self.from_x_rot = convention.from_halo_rotation
        self.needs_scaling = self.scale_factor != 1 or self.to_x_rot
        self.from_vert_normals = False
        
        self.emissive_meshes = set()
        
        self.pca_info = []
        
        self.tag_cinematic_import_scenario = False
        self.tag_cinematic_import_actors = False
        self.tag_cinematic_scene = ""
        self.build_control_rig = False
        self.tag_import_attachments = False
        self.control_rig_action_batches = []
        
        self.tag_model_override_type = None
        self.use_import_info = False
        self.gr2_convert_scale = True
        self.import_info_output_root = None
        self.import_info_source_cache = {}
        self.import_info_source_kinds = {}
        self.import_info_source_index = 0
        
        clear_cache()
        
    def group_filetypes(self, scope):
        if scope:
            filetype_dict = {ext: {} for ext in scope}
        else:
            filetype_dict = {ext: {} for ext in formats}
        expanded_paths = []
        for path in self.filepaths:
            if os.path.isdir(path):
                for root, _, files in os.walk(path):
                    expanded_paths.extend(os.path.join(root, file) for file in files)
            else:
                expanded_paths.append(path)

        self.filepaths = expanded_paths
        valid_exts = set(filetype_dict)

        for path in expanded_paths:
            path_lower = path.lower()
            for filetype, suffixes in filetype_suffixes:
                if filetype == 'sidecar' and not (Path(path).name.lower() == 'sidecar.xml' or path_lower.endswith('.sidecar.xml')):
                    continue
                if filetype in valid_exts and path_lower.endswith(suffixes):
                    self.extensions.add(filetype)
                    filetype_dict[filetype][path] = None
                    break
            
        # First stored as dict then converted to list. Avoids duplicate files
        for k, v in filetype_dict.items():
            filetype_dict[k] = list(v)
                
        return filetype_dict

    @staticmethod
    def _import_info_output_path(root: Path, source: ImportInfoSource, index: int) -> Path:
        relative = utils.relative_content_path(source.path, utils.get_tags_path(), utils.get_data_path())
        parts = [
            part for part in (relative or PureWindowsPath(source.path)).parts
            if part not in {'\\', '/', '.', '..'} and ':' not in part
        ]
        data_index = next(
            (i for i, part in enumerate(parts) if part.casefold() == 'data'), None)
        relative_parts = list(relative.parts) if relative is not None else parts[data_index + 1:] if data_index is not None else parts[-1:]
        if not relative_parts:
            relative_parts = [f"source_{index}{source.suffix}"]
        return root.joinpath(*relative_parts)

    def configure_import_info(self, output_root: Path):
        self.use_import_info = True
        self.import_info_output_root = output_root

    def import_info_sources_for_tag(self, tag_path) -> list[str]:
        # Embedded model sources can contain multiple LODs and omit cinematic
        # geometry. Use compiled geometry when a specific LOD is requested.
        if (self.game in {'halo1', 'halo2'} and self.render_lod != 'ALL'
                and Path(tag_path).suffix.lower() in {'.render_model', '.model', '.gbxmodel'}):
            return []
        if not self.use_import_info or self.import_info_output_root is None:
            return []
        key = os.path.normcase(os.path.abspath(tag_path))
        cached = self.import_info_source_cache.get(key)
        if cached is not None:
            return cached
        self.import_info_source_cache[key] = []
        if Path(tag_path).name.lower() == 'sidecar.xml' or Path(tag_path).name.lower().endswith('.sidecar.xml') or Path(tag_path).suffix.lower() in legacy_model_formats + legacy_animation_formats + ('.wrl', '.gr2'):
            return []
        try:
            with utils.TagImportMover(self.tags_dir, tag_path) as mover:
                with TagDocument(
                    mover.tag_path,
                    tags_root=self.tags_dir,
                    game=self.game,
                    must_exist=True,
                ) as document:
                    sources = document.import_info_sources()
        except Exception as exc:
            utils.print_warning(f"Could not read import info from {tag_path}: {exc}")
            return []

        tag_output = self.import_info_output_root / f"tag_{self.import_info_source_index:04d}"
        self.import_info_source_index += 1
        extracted = []
        extraction_failed = False
        for source_index, source in enumerate(sources):
            if source.suffix == '.gr2' and self.game not in REACH_PLUS_GAMES:
                continue
            try:
                output_path = self._import_info_output_path(tag_output, source, source_index)
                output_path.parent.mkdir(parents=True, exist_ok=True)
                if output_path.exists():
                    output_path = output_path.with_name(
                        f"{output_path.stem}_{source_index}{output_path.suffix}")
                output_path.write_bytes(source.decompressed_data())
            except (OSError, ValueError, zlib.error) as exc:
                utils.print_warning(
                    f"Could not extract import-info source {source.path}: {exc}")
                extraction_failed = True
                continue
            extracted.append(str(output_path))

        if extraction_failed:
            utils.print_warning(
                f"Falling back to compiled tag data for {Path(tag_path).name}")
            return []

        self.import_info_source_cache[key] = extracted
        for path in extracted:
            self.import_info_source_kinds[os.path.normcase(os.path.abspath(path))] = Path(tag_path).suffix[1:].lower()
        if extracted:
            utils.print_tag(
                f"Using {len(extracted)} import-info source file"
                f"{'' if len(extracted) == 1 else 's'} from {Path(tag_path).name}")
        return extracted

    def add_import_info_sources(self, tag_paths):
        """Substitute import-info sources for selected compiled tags."""
        replacements = set()
        extracted = []
        for tag_path in tag_paths:
            tag_sources = self.import_info_sources_for_tag(tag_path)
            # Keep GR2 sources attached to the tag: its component toggles,
            # skeleton, variants and animation metadata still govern the import.
            if any(Path(path).suffix.lower() == '.gr2' for path in tag_sources):
                continue
            if tag_sources:
                replacements.add(os.path.normcase(os.path.abspath(tag_path)))
                extracted.extend(tag_sources)

        if not extracted:
            return

        for filetype, paths in self.sorted_filepaths.items():
            self.sorted_filepaths[filetype] = [
                path for path in paths
                if os.path.normcase(os.path.abspath(path)) not in replacements
            ]

        for path in extracted:
            suffix = Path(path).suffix.lower()
            filetype = 'jms' if suffix in legacy_model_formats else 'jma'
            self.sorted_filepaths.setdefault(filetype, []).append(path)
            self.extensions.add(filetype)
        
    # Utility functions

    def gr2_sources_for_tag(self, tag_path):
        if self.game not in REACH_PLUS_GAMES:
            return []
        return [path for path in self.import_info_sources_for_tag(tag_path)
                if Path(path).suffix.lower() == '.gr2']

    def try_import_gr2_sources(self, tag_path, **kwargs):
        paths = self.gr2_sources_for_tag(tag_path)
        if not paths:
            return None
        objects_before = set(bpy.data.objects)
        collections_before = set(bpy.data.collections)
        meshes_before = set(bpy.data.meshes)
        armatures_before = set(bpy.data.armatures)
        lights_before = set(bpy.data.lights)
        materials_before = set(bpy.data.materials)
        images_before = set(bpy.data.images)
        try:
            objects, _ = self.import_gr2_files(paths, import_animations=False, convert_scale=True, **kwargs)
            if not objects:
                raise ValueError('The embedded GR2 contains no supported objects')
            self.emissive_meshes.update(ob.data for ob in objects if ob.type == 'MESH'
                                        and any(prop.type == 'emissive' for prop in ob.data.nwo.face_props))
            return objects
        except (OSError, ValueError, RuntimeError, TypeError, AttributeError) as exc:
            for ob in set(bpy.data.objects) - objects_before:
                if ob in self.mesh_objects:
                    self.mesh_objects.remove(ob)
                if ob in self.marker_objects:
                    self.marker_objects.remove(ob)
                bpy.data.objects.remove(ob, do_unlink=True)
            for collection in set(bpy.data.collections) - collections_before:
                bpy.data.collections.remove(collection)
            for blocks, previous in ((bpy.data.meshes, meshes_before),
                                     (bpy.data.armatures, armatures_before),
                                     (bpy.data.lights, lights_before),
                                     (bpy.data.materials, materials_before)):
                for block in set(blocks) - previous:
                    if block.users == 0:
                        blocks.remove(block)
            for image in set(bpy.data.images) - images_before:
                bpy.data.images.remove(image)
            utils.print_warning(f'Could not import GR2 source for {Path(tag_path).name}: {exc}. Using compiled tag data')
            return None

    def import_gr2_files(self, paths, *, tag_armature=None, parent_collection=None,
                         import_animations=True, animation_name=None, animation_metadata=None, convert_scale=None, **kwargs):
        kwargs['render_only'] = kwargs.get('render_only', False) or self.for_cinematic
        if convert_scale is not None:
            from copy import copy
            self = copy(self)
            self.gr2_convert_scale = convert_scale
        from ..granny.importer import GR2Importer, animation_action, canonical_name, read_gr2
        objects, actions = [], []
        for path in paths:
            file_armatures = []
            data = read_gr2(self, path, animations=import_animations)
            if data.get('textures') or (data['models'] and (data['meshes'] or any(
                    skeleton['name'].casefold() != 'bungieexportinfo' and skeleton['bones']
                    for skeleton in data['skeletons'].values()))):
                adapter = GR2Importer(self, path, data, parent_collection=parent_collection,
                                      tag_armature=tag_armature, **kwargs)
                objects.extend(adapter.build())
                file_armatures = adapter.armatures
                tag_armature = adapter.armature or tag_armature
            if import_animations and data['animations']:
                armature = tag_armature or utils.get_rig_prioritize_active(self.context)
                if armature is None:
                    raise ValueError('A GR2 animation requires an armature')
                for source in data['animations']:
                    targets = file_armatures or [armature]
                    if len(targets) > 1:
                        names = {canonical_name(track['name']) for group in source['groups'] for track in group['tracks']}
                        targets = [rig for rig in targets if names.intersection(
                            {canonical_name(bone.name) for bone in rig.data.bones}
                            | {canonical_name(rig.get('gr2_object_root', '')), canonical_name(rig.name)})]
                        if not targets:
                            raise ValueError('GR2 animation has no tracks matching the imported armatures')
                    name = animation_name if animation_name and len(data['animations']) == 1 else source['name'] or Path(path).stem
                    metadata = animation_metadata or {}
                    frame_start = max(0, int(metadata.get('StartFrame', 1)))
                    animation = None
                    for rig in targets:
                        action, count = animation_action(self, source, rig, name, frame_start)
                        actions.append(action)
                        if animation is None:
                            animation = self.scene_nwo.animations.add()
                            animation.name = name
                            animation.frame_start = frame_start
                        animation.frame_end = round(frame_start + (count - 1) * source['dt'] * self.scene.render.fps / self.scene.render.fps_base)
                        track = animation.action_tracks.add()
                        track.object, track.action = rig, action
                    if metadata:
                        from ..granny.sidecar import animation_settings
                        for field, value in animation_settings(metadata).items():
                            try:
                                setattr(animation, field, value)
                            except (TypeError, ValueError):
                                utils.print_warning(f'Could not apply sidecar animation setting {field}={value!r}')
        return objects, actions

    def import_sidecar_files(self, paths, *, tag_armature=None, setup_as_asset=True):
        from ..granny.importer import import_sidecar
        objects, actions = [], []
        for path in paths:
            imported_objects, imported_actions = import_sidecar(
                self, path, tag_armature=tag_armature, setup_as_asset=setup_as_asset)
            objects.extend(imported_objects)
            actions.extend(imported_actions)
        return objects, actions

    def replace_gr2_animation_sources(self, file, armature, actions, animations):
        """Keep graph settings/events while replacing compiled motion with GR2."""
        from copy import copy
        self = copy(self)
        self.gr2_convert_scale = True
        from ..granny.importer import animation_action, read_gr2
        paths = self.gr2_sources_for_tag(file)
        if not paths or not self.graph_import_animations:
            return actions
        names = {item.name if hasattr(item, 'action_tracks') else item for item in animations}
        by_name = {item.name.replace(':', ' ').casefold(): item
                   for item in self.scene_nwo.animations if item.name in names}
        replacements = {}
        for path in paths:
            try:
                data = read_gr2(self, path, animations=True)
                for source in data['animations']:
                    name = source['name'] or Path(path).stem
                    if self.convert_animations:
                        name = convert_animation_name_for_project(name, self.game, self.target_game)
                    animation = by_name.get(name.replace(':', ' ').casefold())
                    if animation is None:
                        continue
                    action, count = animation_action(self, source, armature, animation.name)
                    for track in animation.action_tracks:
                        if track.object == armature:
                            replacements[track.action] = action
                            track.action = action
                    animation.frame_end = round(1 + (count - 1) * source['dt'] * self.scene.render.fps / self.scene.render.fps_base)
            except (OSError, ValueError, RuntimeError, TypeError, AttributeError) as exc:
                utils.print_warning(f'Could not import GR2 animation source {Path(path).name}: {exc}. Keeping compiled animation')
        return [replacements.get(action, action) for action in actions]

    def _scene_game_object_collections(self):
        from ..scene_conversion import collect_collections
        return collect_collections(self.scene)

    def _ensure_game_object_collection_cache(self):
        if self.game_object_collection_cache is not None:
            return self.game_object_collection_cache

        self.game_object_collection_cache = {
            (collection.nwo.game_object_path, collection.nwo.game_object_variant,
             collection.get('foundry_object_permutations', ''),
             collection.get('foundry_mcc_customization', ''),
             collection.get('foundry_decorator_lod'),
             collection.get('foundry_decorator_materials')): collection
            for collection in self._scene_game_object_collections()
            if collection.nwo.game_object_path
            and collection.get('foundry_source_tags_root') == str(self.tags_path.resolve())
            and collection.get('foundry_source_game') == self.game
            and (self.game != 'reach' or collection.get('foundry_decorator_lod') is None
                 or collection.get('foundry_decorator_preview_version') == _REACH_DECORATOR_PREVIEW_VERSION)
        }
        return self.game_object_collection_cache

    def get_cached_game_object_collection(self, tag_path: str, variant: str="", *, permutations=(), customization='',
                                          decorator_lod=None, decorator_materials=None):
        selection = json.dumps(sorted(permutations)) if permutations else ''
        key = tag_path, variant, selection, customization, decorator_lod, decorator_materials
        return self._ensure_game_object_collection_cache().get(key)

    def cache_game_object_collection(self, collection: bpy.types.Collection, tag_path: str, variant: str="", *,
                                     permutations=(), customization='', decorator_lod=None, decorator_materials=None):
        collection.nwo.game_object_path = tag_path
        collection.nwo.game_object_variant = variant
        # A relative tag path can exist in several kits. Never reuse a preview
        # from the destination kit (or an older collection of unknown origin).
        collection['foundry_source_tags_root'] = str(self.tags_path.resolve())
        collection['foundry_source_game'] = self.game
        selection = json.dumps(sorted(permutations)) if permutations else ''
        collection['foundry_object_permutations'] = selection
        collection['foundry_mcc_customization'] = customization
        if decorator_lod is not None:
            collection['foundry_decorator_lod'] = decorator_lod
            if self.game == 'reach':
                collection['foundry_decorator_preview_version'] = _REACH_DECORATOR_PREVIEW_VERSION
        if decorator_materials is not None:
            collection['foundry_decorator_materials'] = decorator_materials
        key = tag_path, variant, selection, customization, decorator_lod, decorator_materials
        self._ensure_game_object_collection_cache()[key] = collection
        return collection

    def configure_mcc_customization(self):
        source, settings = read_settings()
        self.mcc_interface = interface_settings(settings, self.game)
        self.mcc_signature = customization_signature(self.mcc_interface)
        utils.print_tag(f'MCC customisation: {source}')

    def should_add_biped_controller(self, file, *, first_person=False, source_object=None):
        if self.game not in LEGACY_GAMES:
            return False
        if self.add_biped_controller is not None:
            return self.add_biped_controller
        return default_biped_controller_for_import(file, first_person=first_person, source_object=source_object)

    def register_control_rig_actions(self, armature: bpy.types.Object, actions):
        if armature is not None and actions:
            self.control_rig_action_batches.append((armature, list(actions)))
            self._generate_legacy_screen_controls(armature, actions)

    def _generate_legacy_screen_controls(self, armature, actions):
        if self.target_game not in LEGACY_GAMES:
            return 0
        from .animation.generate_blend_screen_poses import (
            ensure_legacy_aim_control, generate_imported_screen_controls)
        if self.build_control_rig:
            ensure_legacy_aim_control(armature, add_biped_controller=False)
        if not armature.nwo.control_aim:
            return 0
        actions = set(actions)
        animations = [animation for animation in self.scene_nwo.animations
                      if any(track.object == armature and track.action in actions
                             for track in animation.action_tracks)]
        return generate_imported_screen_controls(armature, animations, self.scene_nwo)

    def _create_fp_game_camera(self, collection: bpy.types.Collection, armature: bpy.types.Object, camera_control_bone: bpy.types.PoseBone, fov: float = None):
        if fov is None:
            fov = 78.0

        camera_name = "FP Game Camera"
        camera_data = bpy.data.cameras.new(camera_name)
        camera_data.lens_unit = 'FOV'
        camera_data.sensor_fit = 'HORIZONTAL'
        camera_data.angle = radians(fov)
        camera_data.display_size = 50 * import_transform.scale_factor(self.scene_nwo)
        camera_data.clip_end = 1000

        camera = bpy.data.objects.new(camera_name, camera_data)
        camera.nwo.export_this = False
        collection.objects.link(camera)

        right = Vector((0.0, -1.0, 0.0))
        up = Vector((0.0, 0.0, 1.0))
        back = Vector((-1.0, 0.0, 0.0))
        matrix = Matrix((
            (right.x, up.x, back.x, 0.0),
            (right.y, up.y, back.y, 0.0),
            (right.z, up.z, back.z, 0.0),
            (0.0, 0.0, 0.0, 1.0),
        ))
        camera.matrix_world = import_transform.object_matrix(matrix, self.scene_nwo)
        
        if armature and camera_control_bone:
            con = camera.constraints.new('COPY_LOCATION')
            con.target = armature
            con.subtarget = camera_control_bone.name
            
            # con = camera.constraints.new('COPY_ROTATION')
            # con.target = armature
            # con.subtarget = camera_control_bone.name
            # con.target_space = 'LOCAL_OWNER_ORIENT'
            # con.owner_space = 'LOCAL'

        self.context.scene.camera = camera
        return camera

    def bake_imported_control_rig_actions(self):
        if not self.graph_bake_to_control_rig:
            return 0

        baked_count = 0
        for armature, actions in self.control_rig_action_batches:
            if armature.name not in bpy.data.objects:
                continue

            baked_count += bake_imported_actions_to_control_rig(self.context, armature, actions)
            self._generate_legacy_screen_controls(armature, actions)

        if baked_count:
            utils.print_bullet(f"Baked {baked_count} imported animations to control rig FK bones")

        return baked_count

    def _should_cache_object_import(self, existing_armature, pose, make_non_export, for_instance_conversion, return_cin_stuff):
        return (
            return_cin_stuff
            and existing_armature is None
            and pose is None
            and not make_non_export
            and not for_instance_conversion
            and not self.tag_import_attachments
            and not getattr(self.import_fp_arms, "value", False)
        )

    def _get_object_import_cache_key(self, file: str, variant: str):
        return (
            str(file).lower(),
            variant,
            self.tag_permutation,
            self.tag_render,
            self.tag_markers,
            self.tag_state,
            self.import_variant_children,
            self.tag_import_attachments,
            self.build_control_rig,
            bool(self.tag_import_lights and self.corinth),
            getattr(self.import_fp_arms, "value", None),
        )

    def get_cached_object_import(self, cache_key, parent_collection: bpy.types.Collection):
        cache_entry = objects_cache.get(cache_key)
        if cache_entry is None:
            return None

        imported_objects, armature, render, model_collection, object_map = duplicate_cached_collection(
            cache_entry["collection"],
            cache_entry["render"],
            parent_collection,
            copy_object_data=cache_entry.get("copy_object_data", False),
        )
        for template_object, functions in cache_entry.get("prop_object_map", {}).items():
            new_object = object_map.get(template_object)
            if new_object is not None:
                self.obs_for_props[new_object] = functions

        return imported_objects, armature, render, model_collection

    def cache_object_import(self, cache_key, collection: bpy.types.Collection, render: str, copy_object_data=False):
        if cache_key in objects_cache:
            return objects_cache[cache_key]

        template_collection, object_map = clone_collection_hierarchy(
            collection,
            copy_object_data=copy_object_data,
            collection_name=f"{collection.name}_cache",
        )
        cache_entry = {
            "collection": template_collection,
            "render": render,
            "copy_object_data": copy_object_data,
            "prop_object_map": {
                object_map[source_object]: self.obs_for_props[source_object]
                for source_object in collection.all_objects
                if source_object in self.obs_for_props and source_object in object_map
            },
        }
        objects_cache[cache_key] = cache_entry
        return cache_entry

    def _ensure_region_entry(self, region: str, set_type: utils.SetType | None = None):
        if not region:
            return
        if not utils.scene_set_registration_enabled():
            return region

        entry = self.scene_nwo.regions_table.get(region, 0)
        if not entry:
            entry = self.scene_nwo.regions_table.add()
            entry.old = region
            entry.name = region
        if set_type is not None:
            entry.set_type = set_type.name
        self.region_names.add(region)
        return entry.name

    def _ensure_permutation_entry(self, permutation: str, set_type: utils.SetType | None = None):
        if not permutation:
            return
        if not utils.scene_set_registration_enabled():
            return permutation

        entry = self.scene_nwo.permutations_table.get(permutation, 0)
        if not entry:
            entry = self.scene_nwo.permutations_table.add()
            entry.old = permutation
            entry.name = permutation
        if set_type is not None:
            entry.set_type = set_type.name
        self.permutation_names.add(permutation)
        return entry.name

    def set_region(self, ob, region):
        self._ensure_region_entry(region)
        ob.nwo.region_name = region

    def set_permutation(self, ob, permutation):
        self._ensure_permutation_entry(permutation)
        ob.nwo.permutation_name = permutation

    def _ensure_tag_files_cache(self):
        global tag_files_cache
        global tag_files_by_name_cache
        if tag_files_by_name_cache:
            return tag_files_by_name_cache

        if not tag_files_cache:
            for root, _, files in os.walk(self.tags_dir):
                for file in files:
                    tag_files_cache.add(Path(root, file).with_suffix(""))

        tag_files_by_name_cache = {}
        for path_no_ext in tag_files_cache:
            tag_files_by_name_cache.setdefault(path_no_ext.name, []).append(path_no_ext)

        return tag_files_by_name_cache

    def _resolve_xref_tag_path(self, xref: 'XREF', allowed_types=None):
        tag_path = ""
        fallback_tag_path = ""
        if xref.preferred_dir is not None:
            asset_dir = (xref.preferred_dir if xref.preferred_dir.name.casefold() == xref.name.casefold()
                         else xref.preferred_dir / xref.name)
            candidates = (asset_dir / xref.name, xref.preferred_dir / xref.name)
            fallback_tag_path = utils.relative_path(
                candidates[0].with_name(xref.name + xref.preferred_type))
            for base in candidates:
                for extension in (allowed_types or (xref.preferred_type, *xref_tag_types)):
                    path = base.with_name(xref.name + extension)
                    if path.is_file():
                        return utils.relative_path(path), fallback_tag_path

        tag_files_by_name = self._ensure_tag_files_cache()
        for path_no_ext in tag_files_by_name.get(xref.name, ()):
            path = path_no_ext.with_suffix(xref.preferred_type)
            if path.exists():
                tag_path = utils.relative_path(path)
                break

            for xtype in (allowed_types or xref_tag_types):
                path = path_no_ext.with_suffix(xtype)
                if path.exists():
                    tag_path = utils.relative_path(path)
                    break

            if tag_path:
                break

        return tag_path, fallback_tag_path

    def _set_color_id_property(self, ob: bpy.types.Object, name: str, value):
        ob[name] = value
        ob.id_properties_ui(name).update(subtype="COLOR", min=0, max=1)
        ob.update_tag(refresh={'DATA'})


    def _apply_change_color_properties(self, ob: bpy.types.Object, change_colors):
        if change_colors is None:
            return

        for name, value in zip(("Primary Color", "Secondary Color", "Tertiary Color", "Quaternary Color"), change_colors):
            self._set_color_id_property(ob, name, value)

    def _add_id_prop_driver(self, ob: bpy.types.Object, armature: bpy.types.Object, prop: str):
        bind_property_driver(ob, armature, prop)

    def _apply_jms_material_props(self, mesh: bpy.types.Mesh, nwo, jms_mat: 'JMSMaterialSlot', indices=None, apply_object_props=True):
        game = getattr(self, 'game', None)
        supports = lambda prop_type, face_mode=None: not game or face_prop_game_supported(prop_type, game, face_mode)

        if (jms_mat.two_sided or jms_mat.transparent_two_sided) and supports('face_sides'):
            utils.add_face_prop(mesh, "face_sides", indices)

        if (jms_mat.transparent_one_sided or jms_mat.transparent_two_sided) and supports('transparent'):
            utils.add_face_prop(mesh, "transparent", indices)
        if jms_mat.render_only and not mesh.nwo.proxy_collision and supports('face_mode', 'render_only'):
            utils.add_face_prop(mesh, "face_mode", indices).face_mode = 'render_only'
        if jms_mat.collision_only and supports('face_mode', 'collision_only'):
            utils.add_face_prop(mesh, "face_mode", indices).face_mode = 'collision_only'
        # Prefer the supported collision-only mode when both source flags are set.
        if jms_mat.sphere_collision_only and not jms_mat.collision_only and supports('face_mode', 'sphere_collision_only'):
            utils.add_face_prop(mesh, "face_mode", indices).face_mode = 'sphere_collision_only'

        if jms_mat.ladder and supports('ladder'):
            utils.add_face_prop(mesh, "ladder", indices)
        if jms_mat.breakable and supports('face_mode', 'breakable'):
            utils.add_face_prop(mesh, "face_mode", indices).face_mode = 'breakable'

        if apply_object_props:
            nwo.portal_exact = jms_mat.portal_exact
            nwo.portal_ai_deafening = jms_mat.ai_deafening

        if jms_mat.no_shadow and supports('no_shadow'):
            utils.add_face_prop(mesh, "no_shadow", indices)

        if jms_mat.lightmap_only and supports('face_mode', 'lightmap_only'):
            utils.add_face_prop(mesh, "face_mode", indices).face_mode = 'lightmap_only'
        if jms_mat.shadow_only and supports('face_mode', 'shadow_only'):
            utils.add_face_prop(mesh, "face_mode", indices).face_mode = 'shadow_only'
        if jms_mat.precise and supports('precise_position'):
            utils.add_face_prop(mesh, "precise_position", indices)

        if apply_object_props:
            if jms_mat.portal_one_way:
                nwo.portal_type = '_connected_geometry_portal_type_one_way'
            nwo.portal_is_door = jms_mat.portal_door
            if jms_mat.portal_vis_blocker:
                nwo.portal_type = '_connected_geometry_portal_type_no_way'
            nwo.portal_blocks_sounds = jms_mat.blocks_sound

        if jms_mat.ignored_by_lightmaps and supports('no_lightmap'):
            utils.add_face_prop(mesh, "no_lightmap", indices)

        if jms_mat.decal_offset and supports('decal_offset'):
            utils.add_face_prop(mesh, "decal_offset", indices)

        if jms_mat.slip_surface and supports('slip_surface'):
            utils.add_face_prop(mesh, "slip_surface", indices)

        # Legacy games store a multiplier (default 1); Reach stores a size-class
        # enum (default 3). Preserve both interpretations on the same face prop.
        legacy_resolution = getattr(jms_mat, 'lightmap_resolution_scale_legacy', None)
        if legacy_resolution is not None and legacy_resolution != 1 and supports('lightmap_resolution_scale'):
            prop = utils.add_face_prop(mesh, "lightmap_resolution_scale", indices)
            prop.lightmap_resolution_scale_legacy = legacy_resolution
            prop.lightmap_resolution_scale = str(jms_mat.lightmap_resolution_scale)
        if jms_mat.lightmap_additive_transparency and supports('lightmap_additive_transparency'):
            utils.add_face_prop(mesh, "lightmap_additive_transparency", indices).lightmap_additive_transparency = jms_mat.lightmap_additive_transparency
        if jms_mat.lightmap_translucency_tint_color and supports('lightmap_translucency_tint_color'):
            utils.add_face_prop(mesh, "lightmap_translucency_tint_color", indices).lightmap_translucency_tint_color = jms_mat.lightmap_translucency_tint_color
        if jms_mat.lightmap_transparency_override and supports('lightmap_transparency_override'):
            utils.add_face_prop(mesh, "lightmap_transparency_override", indices)
        if jms_mat.lightmap_photon_fidelity != 1 and supports('lightmap_photon_fidelity'):
            utils.add_face_prop(mesh, 'lightmap_photon_fidelity', indices).lightmap_photon_fidelity = jms_mat.lightmap_photon_fidelity

        if (self.game == 'halo2' and supports('emissive') and
                (getattr(jms_mat, 'emissive_power_scale', None) is not None
                 or getattr(jms_mat, 'emissive_half_life', None) is not None)):
            prop = utils.add_face_prop(mesh, "emissive", indices)
            if jms_mat.emissive_power_scale is not None:
                prop.material_lighting_emissive_power_scale = jms_mat.emissive_power_scale
            if jms_mat.emissive_half_life is not None:
                prop.material_lighting_emissive_half_life = jms_mat.emissive_half_life
            prop.material_lighting_attenuation_falloff = 0.0
            prop.material_lighting_attenuation_cutoff = 0.0
        elif self.game != 'halo2' and jms_mat.emissive_power is not None and supports('emissive'):
            prop = utils.add_face_prop(mesh, "emissive", indices)
            prop.material_lighting_emissive_power = jms_mat.emissive_power
            prop.material_lighting_emissive_basic = getattr(jms_mat, 'emissive_basic', True)
            prop.material_lighting_emissive_color = jms_mat.emissive_color
            prop.material_lighting_emissive_quality = jms_mat.emissive_quality
            prop.material_lighting_emissive_per_unit = jms_mat.emissive_per_unit
            prop.material_lighting_use_shader_gel = jms_mat.emissive_shader_gel
            prop.material_lighting_emissive_focus = jms_mat.emissive_focus
            prop.material_lighting_bounce_ratio = getattr(jms_mat, 'emissive_bounce_ratio', 0.0)
            prop.material_lighting_attenuation_mode = getattr(jms_mat, 'emissive_attenuation_mode', 'AUTO')
            prop.material_lighting_emissive_frustum = getattr(jms_mat, 'emissive_frustum', False)
            prop.material_lighting_frustum_blend = getattr(jms_mat, 'emissive_frustum_blend', 0.0)
            prop.material_lighting_frustum_falloff = getattr(jms_mat, 'emissive_frustum_falloff', radians(25))
            prop.material_lighting_frustum_cutoff = getattr(jms_mat, 'emissive_frustum_cutoff', radians(45))
            prop.material_lighting_attenuation_falloff = 0.0 if self.game == 'halo1' else jms_mat.emissive_attenuation_falloff
            prop.material_lighting_attenuation_cutoff = 0.0 if self.game == 'halo1' else jms_mat.emissive_attenuation_cutoff
        
    # Camera track import
    def import_camera_tracks(self, paths, animation_scale):
        cameras = []
        actions = []
        # Keep the first camera explicitly: a newly linked object may not yet
        # appear in the view layer while this synchronous batch is importing.
        camera = utils.get_camera_track_camera(self.context)
        for file in paths:
            camera, action = self.import_camera_track(file, animation_scale, camera=camera)
            if action is not None:
                cameras.append(camera)
                actions.append(action)
        
        return cameras, actions
            
    def import_camera_track(self, file, animation_scale, *, camera=None, reference_collection=None):
        with utils.TagImportMover(self.tags_dir, file) as mover:
            with CameraTrackTag(path=mover.tag_path, tag_must_exist=True) as camera_track:
                camera, action = camera_track.to_blender_animation(
                    self.context, animation_scale, camera=camera, reference_collection=reference_collection)
                if action and reference_collection is None:
                    from ..tags.imported_templates import remember_templates
                    remember_templates(action, utils.get_project(), self.tags_dir,
                                       {".camera_track": utils.relative_path(file)})
            
        return camera, action

    def import_unit_camera_tracks(self, unit, tag_root, collection):
        cameras = []
        for reference in unit.get_unit_camera_tracks():
            file = Path(tag_root, reference.RelativePathWithExtension)
            try:
                camera, action = self.import_camera_track(file, 1, reference_collection=collection)
            except (OSError, ValueError, RuntimeError, unit.api.TagReadError) as error:
                utils.print_warning(f"Could not import camera track {reference.RelativePathWithExtension}: {error}")
                continue
            if action is not None:
                cameras.append(camera)
        return cameras
    
    # Model Import

    @_model_tag_import
    def import_skies(self, paths, existing_armature, parent_collection=None, make_non_export=False, *, sky_collection=None):
        imported_objects = []
        imported_animations = []
        scene_collection = parent_collection or self.scene_collection
        for file in paths:
            utils.print_section(f'Importing Sky Tag: {Path(file).name}')
            with utils.TagImportMover(self.tags_dir, file) as mover:
                with SkyTag(path=mover.tag_path, raise_on_error=False) as sky:
                    if not sky.valid:
                        continue
                    source_tag_root = mover.potential_source_tag_dir if mover.needs_to_move else self.tags_dir
                    render = sky.get_model_path(source_tag_root)
                    animation = sky.get_animation_path(source_tag_root)
                    model_collection = sky_collection
                    if model_collection is None:
                        model_collection = bpy.data.collections.new(sky.tag_path.ShortName)
                        scene_collection.children.link(model_collection)
                    if make_non_export:
                        model_collection.nwo.type = 'exclude'
                    sky_lights = sky.lights_to_blender(model_collection)
                    for ob in sky_lights:
                        ob.visible_shadow = False
                    imported_objects.extend(sky_lights)
                    if not render or not Path(render).is_file():
                        utils.print_warning(f'Sky tag [{Path(file).name}] has no valid model reference')
                        continue
                    render_objects, armature = self.import_render_model(
                        render, model_collection, existing_armature, set())
                    for ob in render_objects:
                        ob.visible_shadow = False
                    imported_objects.extend(render_objects)

                    if animation and self.tag_animation and armature is not None and Path(animation).is_file():
                        print('Importing Animations')
                        imported_animations.extend(self.import_animation_graph(animation, armature, render))

                    if self.setup_as_asset:
                        set_asset(Path(render).suffix, armature, is_sky=True,
                                  tag_paths=asset_tag_paths(source_tag_root, render, animation,
                                                            str(Path(source_tag_root, sky.tag_path.RelativePathWithExtension))),
                                  tag_root=source_tag_root)

        return imported_objects, imported_animations
    
    def _available_model_component(self, path):
        if path and not Path(self.tags_dir, path).is_file():
            utils.print_warning(f'Model component is missing: {path}')
            return ''
        return path

    @_model_tag_import
    def import_models(self, paths, existing_armature):
        imported_objects = []
        imported_animations = []
        for file in paths:
            selection = self.tag_variant or self.tag_permutation
            if selection:
                print(f'Importing Model Tag: {Path(file).with_suffix("").name} [{selection}] ')
            else:
                print(f'Importing Model Tag: {Path(file).with_suffix("").name} ')
            with utils.TagImportMover(self.tags_dir, file) as mover:
                with ModelTag(path=mover.tag_path, raise_on_error=False) as model:
                    if not model.valid: continue
                    if mover.needs_to_move:
                        source_tag_root = mover.potential_source_tag_dir
                    else:
                        source_tag_root = self.tags_dir
                        
                    render, collision, animation, physics = model.get_model_paths(optional_tag_root=source_tag_root, override_type=self.tag_model_override_type)
                    
                    allowed_region_permutations = (model.get_halo1_region_permutations(self.tag_permutation) if model.game == 'halo1'
                                                   else model.get_variant_regions_and_permutations(self.tag_variant, self.tag_state))
                    selection = self.tag_variant or self.tag_permutation
                    if selection:
                        model_collection = bpy.data.collections.new(f"{model.tag_path.ShortName} [{selection}]")
                    else:
                        model_collection = bpy.data.collections.new(model.tag_path.ShortName)
                    self.scene_collection.children.link(model_collection)
                    armature = existing_armature
                    add_controller = self.should_add_biped_controller(
                        file, first_person=is_first_person_path(animation))
                    if render := self._available_model_component(render):
                        render_objects, armature = self.import_render_model(render, model_collection, existing_armature, allowed_region_permutations,
                            allowed_instance_names=model.get_variant_instance_names(self.tag_variant, self.tag_state),
                            unused_instance_names=model.get_unused_instance_names(render),
                            add_biped_controller=add_controller)
                        store_variant_default(armature, render_objects, model, selection)
                        imported_objects.extend(render_objects)
                    if self.tag_collision and self._available_model_component(collision):
                        imported_objects.extend(self.import_collision_model(collision, armature, model_collection, allowed_region_permutations))
                    if self.tag_physics and self._available_model_component(physics):
                        imported_objects.extend(self.import_physics_model(physics, armature, model_collection, allowed_region_permutations))
                    if self.tag_animation and self._available_model_component(animation):
                        print("Importing Animations")
                        imported_animations.extend(self.import_animation_graph(
                            animation, armature, render, add_biped_controller=add_controller))
                        
                    if self.tag_import_lights and self.corinth:
                        path = model.get_lighting_info()
                        if path is not None:
                            lighting_info_path = Path(path.Filename)
                            if lighting_info_path.exists():
                                with ScenarioStructureLightingInfoTag(path=str(lighting_info_path)) as info:
                                    light_objects = info.to_blender(model_collection)
                                    if light_objects:
                                        print(f"Imported {len(light_objects)} lights from {info.tag_path.RelativePathWithExtension}")
                                        imported_objects.extend(light_objects)
                                        for ob in light_objects:
                                            ob.parent = armature
                        
                    if self.setup_as_asset:
                        paths = asset_tag_paths(source_tag_root, render, collision, animation, physics)
                        paths['.model'] = model.tag_path.RelativePathWithExtension
                        set_asset(Path(file).suffix, armature, model.is_sky(),
                                  tag_paths=paths, tag_root=source_tag_root)
        
        return imported_objects, imported_animations

    def build_imported_control_rig(self, armature: bpy.types.Object):
        if not self.build_control_rig or armature is None or armature.type != 'ARMATURE':
            return

        if any(bone.name.startswith(("FK_", "IK_", "PT_", "CTRL_")) for bone in armature.data.bones):
            if self.target_game in LEGACY_GAMES:
                from .animation.generate_blend_screen_poses import ensure_legacy_aim_control
                ensure_legacy_aim_control(armature, add_biped_controller=False)
            return

        pedestal = None
        pitch = None
        yaw = None
        uses_pedestal = False
        for bone in armature.data.bones:
            node_name = utils.remove_node_prefix(bone.name).lower()
            if node_name == pedestal_name and pedestal is None:
                pedestal = bone.name
                uses_pedestal = True
            elif node_name == aim_pitch_name and pitch is None:
                pitch = bone.name
            elif node_name == aim_yaw_name and yaw is None:
                yaw = bone.name

        uses_aim_bones = pitch is not None or yaw is not None

        utils.deselect_all_objects()
        armature.select_set(True)
        utils.set_active_object(armature)
        if armature.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT', toggle=False)

        rig = HaloRig(
            self.context,
            import_transform.scale_factor(),
            self.scene_nwo.forward_direction,
            uses_aim_bones,
            False,
        )
        rig.rig_ob = armature
        rig.rig_data = armature.data
        rig.rig_pose = armature.pose
        rig.build_bones(pedestal=pedestal, pitch=pitch, yaw=yaw)
        if uses_pedestal or uses_aim_bones:
            rig.build_and_apply_control_shapes(reverse_control=False)
        rig.apply_halo_bone_shape()
        rig.build_fk_ik_rig(reverse_controls=False)
        rig.generate_bone_collections()
        if self.target_game in LEGACY_GAMES:
            from .animation.generate_blend_screen_poses import ensure_legacy_aim_control
            ensure_legacy_aim_control(armature, add_biped_controller=False)

    def _align_reach_fp_arms(self, armature, objects):
        # Reach's arms bind facing Halo +Y, while the weapon and its animation
        # graph face +X. Keep the arm geometry and its skeleton in the same space.
        base = utils.get_pose_bone(armature, 'base')
        side = import_transform.direction((0, 1, 0), self.scene_nwo)
        if base is None or base.bone.matrix_local.to_3x3().col[0].dot(side) < 0.999:
            return

        angle = radians(-90)
        rotation = import_transform.axis_rotation(angle)
        self.context.view_layer.update()
        world_rotation = armature.matrix_world @ rotation @ armature.matrix_world.inverted_safe()
        placements = {ob: world_rotation @ ob.matrix_world for ob in objects}

        # Apply the rotation to the edit matrices so their rolls survive Blender's join.
        # The pedestal and aim bones also need a quarter turn about their own forward axis.
        basis = Matrix.Rotation(angle, 4, 'X')
        if armature.data.users > 1:
            armature.data = armature.data.copy()
        utils.deselect_all_objects()
        utils.set_active_object(armature)
        armature.select_set(True)
        bpy.ops.object.mode_set(mode='EDIT', toggle=False)
        for bone in armature.data.edit_bones:
            matrix = rotation @ bone.matrix
            name = utils.remove_node_prefix(bone.name).lower()
            if name in {pedestal_name, aim_pitch_name, aim_yaw_name} and bone.y_axis.z > 0.999:
                matrix = matrix @ basis
                bone[import_transform.SOURCE_BONE_X_ROTATION] = angle
            bone.matrix = matrix
        bpy.ops.object.mode_set(mode='OBJECT', toggle=False)
        for bone in armature.pose.bones:
            if import_transform.SOURCE_BONE_X_ROTATION in bone.bone:
                bone.custom_shape = None
        return placements

    def _merge_fp_armatures(self, armature, fp_armature, fp_objects, graph_nodes, *, reach_arms=False):
        fp_placements = self._align_reach_fp_arms(fp_armature, fp_objects) if reach_arms else None

        # Shared roots (for example pedestal) must remain a single bone so the
        # animation graph and mesh vertex groups agree after Blender's join.
        utils.deselect_all_objects()
        armature.select_set(True)
        utils.set_active_object(armature)
        bpy.ops.object.mode_set(mode='EDIT', toggle=False)
        shared_names = {utils.remove_node_prefix(bone.name) for bone in fp_armature.data.bones}
        weapon_gun_bind = None
        for bone in list(armature.data.edit_bones):
            if utils.remove_node_prefix(bone.name) in shared_names:
                if utils.remove_node_prefix(bone.name) == 'gun':
                    # Custom arms can include a gun node with a different rest
                    # pose. The weapon mesh is bound to the weapon's transform.
                    weapon_gun_bind = bone.matrix.copy(), bone.length
                armature.data.edit_bones.remove(bone)
        bpy.ops.object.mode_set(mode='OBJECT', toggle=False)
        fp_armature.select_set(True)
        bpy.ops.object.join()

        bpy.ops.object.mode_set(mode='EDIT', toggle=False)
        bones = {utils.remove_node_prefix(bone.name): bone for bone in armature.data.edit_bones}
        if weapon_gun_bind is not None:
            bones['gun'].matrix, bones['gun'].length = weapon_gun_bind
        # Tool adds camera_control to FP graphs without adding it to either
        # render model. Its default local transform is identity.
        for node in graph_nodes:
            name = utils.remove_node_prefix(node.name)
            if name == 'camera_control' and name not in bones:
                bone = armature.data.edit_bones.new(node.name)
                bone.tail = (0, import_transform.scale_factor(self.scene_nwo), 0)
                if 0 <= node.parent_index < len(graph_nodes):
                    parent = bones.get(utils.remove_node_prefix(graph_nodes[node.parent_index].name))
                    if parent is not None:
                        bone.matrix = parent.matrix.copy()
                bones[name] = bone
        for index, node in enumerate(graph_nodes):
            bone = bones.get(utils.remove_node_prefix(node.name))
            if bone is None:
                continue
            if 0 <= node.parent_index < len(graph_nodes) and node.parent_index != index:
                parent = bones.get(utils.remove_node_prefix(graph_nodes[node.parent_index].name))
                if parent is not None and parent != bone:
                    bone.parent = parent
            else:
                bone.parent = None
        bpy.ops.object.mode_set(mode='OBJECT', toggle=False)

        if fp_placements is not None:
            self.context.view_layer.update()
        for ob in fp_objects:
            world = fp_placements[ob] if fp_placements is not None else ob.matrix_world.copy()
            ob.parent = armature
            ob.matrix_world = world
            if ob.type == 'MESH':
                for modifier in ob.modifiers:
                    if modifier.type == 'ARMATURE':
                        modifier.object = armature

    def _import_fp_arms(self, armature, render, animation, scene_collection, source_tag_root,
                        weapon_collection, *, add_biped_controller=False):
        globals_path = Path(source_tag_root) / "globals" / "globals.globals"
        if not globals_path.is_file():
            utils.print_warning(f"Couldn't find globals tag [{globals_path}], cannot import FP arms")
            return [], None, None
        with utils.TagImportMover(self.tags_dir, globals_path) as mover:
            with GlobalsTag(path=mover.tag_path) as globals:
                fp_camera_fov = globals.get_camera_fov()
                result = globals.get_fp_arms_path(self.import_fp_arms)
        if result is None:
            utils.print_warning("Failed to get FP arms reference for the selected character")
            return [], None, None
        fp_arms_path, tp_unit_path, allowed_fp_region_permutations = result
        if not Path(fp_arms_path).is_file():
            utils.print_warning(f"FP arms tag does not exist: {fp_arms_path}")
            return [], None, None
        fp_collection = bpy.data.collections.new(f"FP Arms - {self.import_fp_arms.name.title()}")
        scene_collection.children.link(fp_collection)
        # Compiled arms preserve the globals representation's permutations.
        # Embedded JMS sources can use different region/permutation names.
        with utils.TagImportMover(self.tags_dir, fp_arms_path) as mover:
            with RenderModelTag(path=mover.tag_path) as render_model:
                fp_objects, fp_armature = render_model.to_blend_objects(
                    fp_collection, True, self.tag_markers, scene_collection, None,
                    allowed_fp_region_permutations, no_io=True,
                    build_control_rig=False, selected_lod=self.render_lod)
                reach_arms = render_model.game == 'reach'
        if fp_armature is None:
            utils.print_warning("FP arms tag has no skeleton")
            return fp_objects, None, None
        fp_objects.remove(fp_armature)
        fp_arm_name = fp_armature.name
        fp_arm_props = {name: getattr(fp_armature.nwo, name) for name in (
            "control_aim", "invert_control_aim", "invert_control_rig", "node_order_source")}
        graph_nodes = []
        if animation:
            with utils.TagImportMover(self.tags_dir, animation) as mover:
                with AnimationGraphTag(path=mover.tag_path) as graph:
                    graph_nodes = graph.nodes()
        arm_names = fp_armature.data.bones.keys()
        weapon_names = armature.data.bones.keys()
        self._merge_fp_armatures(armature, fp_armature, fp_objects, graph_nodes, reach_arms=reach_arms)
        record_first_person_weapon(armature, self.import_fp_arms, weapon_collection, render, arm_names, weapon_names)
        armature.name = fp_arm_name
        utils.unlink(armature)
        fp_collection.objects.link(armature)
        if add_biped_controller:
            ensure_controller(armature, add_shape=False)
        for name, value in fp_arm_props.items():
            setattr(armature.nwo, name, value)
        change_colors = None
        if tp_unit_path and Path(tp_unit_path).is_file():
            with ObjectTag(path=tp_unit_path) as unit:
                change_colors = unit.get_change_colors()
        self.build_imported_control_rig(armature)
        ensure_imported_control_shapes(armature)
        self._create_fp_game_camera(fp_collection, armature, utils.get_pose_bone(armature, "camera_control"), fp_camera_fov)
        return fp_objects, fp_arms_path, change_colors

    @_game_object_import
    @_model_tag_import
    def import_object(self, paths, existing_armature, pose=None, make_non_export=False, for_instance_conversion=False, return_cin_stuff=False, blender_scene=None, parent_collection=None, *, region_permutations=(), defer_variant_child_parenting=True, sky_collection=None) -> tuple[list[bpy.types.Object], list] | bpy.types.Collection:
        imported_objects = []
        imported_animations = []
        armature = None
        model_collection = None
        if parent_collection is not None:
            scene_collection = parent_collection
        elif blender_scene is None:
            scene_collection = self.scene_collection
        else:
            scene_collection = blender_scene.collection
            
        is_game_object = isinstance(paths, bpy.types.Object)
        if is_game_object:
            paths = [paths]
            self.tag_render = True
            self.tag_markers = True
            self.tag_state = 0
            self.import_variant_children = True
            
        elif for_instance_conversion:
            if self.target_game == 'halo1' and self.scene_nwo.asset_type == 'scenario':
                utils.normalize_scenario_mesh_types(self.scene_nwo, self.target_game)
            self.tag_render = True
            self.tag_collision = True
            self.tag_physics = 'physics' in instance_proxy_types(self.target_game)
            self.tag_state = 0
            self.import_variant_children = True
            
        for file in paths:
            imported_file_objects = []
            fp_default_models = ()
            mcc_appearance = None
            ai_import = None
            if is_game_object:
                game_object = file
                file = str(Path(utils.get_tags_path(), game_object.nwo.marker_game_instance_tag_name))
                if not Path(file).is_file():
                    utils.print_warning(f"Game object tag does not exist: {game_object.nwo.marker_game_instance_tag_name}")
                    continue

            source_file = file
            if Path(file).suffix.lower() in AI_TAG_EXTENSIONS:
                try:
                    ai_import = resolve_ai_import(file, self.tags_dir, self.game)
                except (ValueError, FileNotFoundError) as error:
                    utils.print_warning(f"Cannot import AI tag {Path(file).name}: {error}")
                    continue
                if ai_import.actor_variant is not None:
                    utils.print_tag(f"Actor variant: {ai_import.actor_variant.RelativePathWithExtension}")
                file = ai_import.unit.Filename
            
            # cache_key = file, self.tag_variant
            # cached = objects_cache.get(cache_key)
            # need_to_cache = cached is None
            
            # if not need_to_cache and not self.tag_animation:
            #     print()
            #     if self.tag_variant:
            #         utils.print_tag(f'Using Cached Object Tag: {Path(file).name} [{self.tag_variant}]')
            #     else:
            #         utils.print_tag(f'Using Cached Object Tag: {Path(file).name} ')
            #     imported_file_objects, armature, render, model_collection = duplicate_cached_import(*cached, scene_collection)
            #     imported_objects.extend(imported_file_objects)
            #     continue
            
            selection = self.tag_variant or self.tag_permutation
            if self.mcc_interface is not None and player_character(file, self.game):
                selection = 'MCC Customisation'
            if selection:
                utils.print_section(f'Importing Object Tag: {Path(file).name} [{selection}]')
            else:
                utils.print_section(f'Importing Object Tag: {Path(file).name} ')
                
            with utils.TagImportMover(self.tags_dir, file) as mover:
                with ObjectTag(path=mover.tag_path, raise_on_error=False) as obj:
                    if not obj.valid:
                        continue
                    if is_game_object:
                        if game_object.nwo.marker_game_instance_tag_variant_name.strip():
                            self.tag_variant = game_object.nwo.marker_game_instance_tag_variant_name
                        elif obj.get_default_variant():
                            self.tag_variant = obj.get_default_variant()
                        else:
                            self.tag_variant = ""
                            
                    if for_instance_conversion or return_cin_stuff:
                        if not self.tag_variant:
                            if obj.get_default_variant():
                                self.tag_variant = obj.get_default_variant()
                            
                    model_path = obj.get_model_tag_path_full()
                    if not model_path or not Path(model_path).exists():
                        if is_game_object:
                            utils.print_warning(f"No model tag for game object {obj.tag_path.RelativePathWithExtension}")
                        continue
                    weapon_parent = (self.weapon_parent_armature if obj.tag_path.Extension == 'weapon'
                                     and not is_game_object and not for_instance_conversion and not return_cin_stuff else None)
                    vehicle_biped = (self.vehicle_biped_armature if obj.tag_path.Extension == 'vehicle'
                                     and not is_game_object and not for_instance_conversion and not return_cin_stuff else None)
                    mcc_character = (player_character(file, obj.game)
                                     if self.mcc_interface is not None else None)
                    change_colors = obj.get_change_colors('' if mcc_character else self.tag_variant)
                    if ai_import is not None:
                        change_colors = ai_import.override_change_colors(change_colors)
                    magazine_size = obj.get_magazine_size(find_weapon=True)
                    has_ammo = magazine_size > 0
                    if has_ammo:
                        print(f"--- Weapon has magazine size: {magazine_size}")
                    uses_tether = obj.get_uses_tether(find_weapon=True)
                    functions = obj.read_object_functions()
                    
                    prop_names = []
                    with utils.TagImportMover(self.tags_dir, model_path) as model_mover:
                        with ModelTag(path=model_mover.tag_path, raise_on_error=False) as model:
                            if not model.valid: continue
                            if model_mover.needs_to_move:
                                source_tag_root = mover.potential_source_tag_dir
                            else:
                                source_tag_root = self.tags_dir
                                
                            if obj.game == 'halo1':
                                render, collision, animation, physics = obj.get_halo1_model_paths(source_tag_root)
                            else:
                                render, collision, animation, physics = model.get_model_paths(
                                    optional_tag_root=source_tag_root,
                                    override_type=RenderModelOverrideType.multiplayer if mcc_character else self.tag_model_override_type)

                            if mcc_character:
                                mcc_appearance = resolve_player_customization(
                                    source_tag_root, obj.game, mcc_character, self.mcc_interface, render,
                                    base_colors=change_colors)
                                change_colors = mcc_appearance.colors
                                for warning in mcc_appearance.warnings:
                                    utils.print_warning(warning)
                                    if warning not in self.mcc_warnings:
                                        self.mcc_warnings.append(warning)
                            
                            temp_variant = (obj.get_default_variant() or next(iter(model.get_model_variants()), '')
                                            if mcc_appearance is not None else self.tag_variant)
                            if vehicle_biped is not None and self.import_variant_children:
                                temp_variant = _vehicle_seat_variant(obj, model, temp_variant)

                            if not temp_variant and (for_instance_conversion or is_game_object or self.scene_nwo.asset_type == 'cinematic'):
                                if model.get_model_variants():
                                    temp_variant = model.get_model_variants()[0]

                            cache_key = None
                            if mcc_appearance is None and not region_permutations and self._should_cache_object_import(existing_armature, pose, make_non_export, for_instance_conversion, return_cin_stuff):
                                cache_key = self._get_object_import_cache_key(source_file, temp_variant)
                                cached = self.get_cached_object_import(cache_key, scene_collection)
                                if cached is not None:
                                    imported_file_objects, armature, render, model_collection = cached
                                    imported_objects.extend(imported_file_objects)
                                    continue
                            
                            if obj.game == 'halo1':
                                allowed_region_permutations = (
                                    model.get_halo1_numbered_permutations(self.halo1_permutation_index)
                                    if self.halo1_permutation_index else model.get_halo1_region_permutations(self.tag_permutation))
                            else:
                                allowed_region_permutations = model.get_variant_regions_and_permutations(temp_variant, self.tag_state)
                            if mcc_appearance is not None and mcc_appearance.permutations:
                                allowed_region_permutations = mcc_appearance.permutations
                            elif region_permutations:
                                overrides = dict(region_permutations)
                                if not allowed_region_permutations:
                                    allowed_region_permutations = {(region, permutation)
                                        for region, choices in model.render_regions().items() for permutation in choices}
                                allowed_region_permutations = {(r, p) for r, p in allowed_region_permutations if r not in overrides}
                                allowed_region_permutations.update(overrides.items())
                            selection = 'MCC Customisation' if mcc_appearance is not None else temp_variant or self.tag_permutation
                            model_collection = sky_collection
                            if model_collection is None:
                                name = f"{model.tag_path.ShortName} [{selection}]" if selection else model.tag_path.ShortName
                                model_collection = bpy.data.collections.new(name)
                                scene_collection.children.link(model_collection)
                            
                            if make_non_export:
                                model_collection.nwo.type = 'exclude'
                                
                            uses_fp_arms = not (is_game_object or for_instance_conversion) and self.import_fp_arms.value and obj.tag_path.Extension == "weapon"
                            if uses_fp_arms:
                                fp_model, fp_graph = first_person_weapon_paths(obj, self.import_fp_arms)
                                if fp_model:
                                    render, animation = fp_model, fp_graph
                                    allowed_region_permutations = set()
                                    # Third-person collision and physics use another skeleton.
                                    collision = physics = ''
                                    if not animation:
                                        utils.print_warning("Weapon has no first-person animation graph for the selected character")
                                else:
                                    utils.print_warning("Weapon has no first-person model for the selected character")
                                    uses_fp_arms = False
                                
                            add_controller = self.should_add_biped_controller(file, first_person=uses_fp_arms)
                            if render := self._available_model_component(render):
                                render_objects, armature = self.import_render_model(render, model_collection, None if weapon_parent is not None or vehicle_biped is not None else existing_armature, allowed_region_permutations, allow_control_rig=(not uses_fp_arms and not pose),
                                    allowed_instance_names=(mcc_appearance.instance_names if mcc_appearance is not None else
                                        None if uses_fp_arms else model.get_variant_instance_names(temp_variant, self.tag_state)),
                                    unused_instance_names=None if uses_fp_arms else model.get_unused_instance_names(render),
                                    add_biped_controller=add_controller and not uses_fp_arms)
                                store_variant_default(armature, render_objects, model,
                                                      temp_variant if mcc_appearance is not None else selection)
                                if mcc_appearance is not None and mcc_appearance.material_overrides:
                                    from .mcc_materials import apply_material_overrides
                                    apply_material_overrides(render_objects, mcc_appearance.material_overrides)
                                if armature is not None and mcc_appearance is not None:
                                    armature['foundry_mcc_customization'] = json.dumps(self.mcc_interface, sort_keys=True)
                                    armature['foundry_object_permutations'] = json.dumps(sorted(mcc_appearance.permutations))
                                if obj.game == 'halo1':
                                    set_shader_permutation_property(
                                        armature, ai_import.forced_shader_permutation if ai_import is not None else 0)
                                
                                if pose:
                                    print(f"--- Posing {obj.tag_path.ShortName}")
                                    self.context.view_layer.update()
                                    with utils.TagImportMover(self.tags_dir, render) as pose_mover:
                                        with RenderModelTag(path=pose_mover.tag_path) as pose_model:
                                            _apply_scenario_node_orientations(armature, pose, pose_model.nodes())
                                    self.context.view_layer.update()
                                
                                if self.tag_import_attachments:
                                    attachments = obj.attachments_to_blender(armature, [m for m in render_objects if m.type == 'EMPTY'], model_collection)
                                    for attachment in attachments:
                                        attachment.object_functions = functions
                                    self.attachments.extend(attachments)
                                    imported_file_objects.extend([ao for a in attachments for ao in a.objects])
                                
                                if uses_fp_arms and armature is not None:
                                    fp_objects, fp_arms_path, fp_change_colors = self._import_fp_arms(
                                        armature, render, animation, scene_collection, source_tag_root, model_collection,
                                        add_biped_controller=add_controller)
                                    render_objects.extend(fp_objects)
                                    if fp_change_colors is not None:
                                        change_colors = fp_change_colors
                                    if fp_arms_path:
                                        fp_default_models = (fp_arms_path,)
                                        self.fp_arms_imported = True
                                    else:
                                        if add_controller:
                                            ensure_controller(armature)
                                        self.build_imported_control_rig(armature)

                                imported_file_objects.extend(render_objects)
                                
                                has_change_colors = change_colors is not None
                                
                                if has_change_colors:
                                    prop_names.extend(("Primary Color", "Secondary Color", "Tertiary Color", "Quaternary Color"))
                                
                                for ob in render_objects:
                                    if ob.type != 'EMPTY':
                                        if has_change_colors:
                                            self._apply_change_color_properties(ob, change_colors)

                                        if ob.type in {'ARMATURE', 'MESH'}:
                                            self.obs_for_props[ob] = functions
                                    
                                    if not is_game_object:    
                                        if ob.type == 'ARMATURE':
                                            # self.to_cursor_objects.add(ob)
                                            ob.nwo.cinematic_object = obj.tag_path.RelativePathWithExtension
                                            ob["foundry_source_object_tag"] = str(Path(file).resolve())
                                            if obj.game == 'halo1':
                                                if self.halo1_permutation_index:
                                                    ob.nwo.cinematic_permutation_index = self.halo1_permutation_index
                                                    ob.nwo.property_unset('cinematic_permutation')
                                                else:
                                                    ob.nwo.cinematic_permutation = (
                                                        '' if self.tag_permutation == 'all_permutations' else self.tag_permutation)
                                            elif temp_variant == self.tag_variant:
                                                ob.nwo.cinematic_variant = temp_variant
                                                
                                            if has_ammo:
                                                ob["Ammo"] = magazine_size
                                                ob.nwo['ammo_capacity'] = magazine_size
                                                ob.id_properties_ui("Ammo").update(min=0, max=int('9' * len(str(magazine_size))))
                                            if uses_tether:
                                                ob["Tether Distance"] = 0
                                                ob.id_properties_ui("Tether Distance").update(min=0, max=999)
                                                
                                        elif ob.type == 'MESH':
                                            for prop in prop_names:
                                                self._add_id_prop_driver(ob, armature, prop)
                                                                                
                            if not is_game_object and self.tag_collision and self._available_model_component(collision):
                                imported_file_objects.extend(self.import_collision_model(collision, armature, model_collection, allowed_region_permutations))
                            if not is_game_object and self.tag_physics and self._available_model_component(physics):
                                imported_file_objects.extend(self.import_physics_model(physics, armature, model_collection, allowed_region_permutations))
                            if not is_game_object and self.tag_animation and self._available_model_component(animation):
                                print("Importing Animation Graph")
                                imported_animations.extend(self.import_animation_graph(
                                    animation, armature, render, additional_render_models=fp_default_models,
                                    source_object=file, add_biped_controller=add_controller))
                                
                            if self.tag_import_lights and self.corinth:
                                path = model.get_lighting_info()
                                if path is not None:
                                    lighting_info_path = Path(path.Filename)
                                    if lighting_info_path.exists():
                                        with ScenarioStructureLightingInfoTag(path=str(lighting_info_path)) as info:
                                            light_objects = info.to_blender(model_collection)
                                            if light_objects:
                                                print(f"Imported {len(light_objects)} lights from {info.tag_path.RelativePathWithExtension}")
                                                imported_file_objects.extend(light_objects)
                                                for ob in light_objects:
                                                    ob.parent = armature
                                
                            vehicle_child_objects = {}
                            if self.import_variant_children and temp_variant and mcc_appearance is None:
                                child_collection = bpy.data.collections.new(name=f"{model.tag_path.ShortName}_child_objects")
                                model_collection.children.link(child_collection)
                                child_objects = model.get_variant_children(temp_variant)
                                if child_objects:
                                    utils.print_bullet("Importing Child Objects")
                                    for child_index, child in enumerate(child_objects):
                                        if child.child_object is None:
                                            continue
                                        utils.print_step(f"--- {child.child_object.ShortNameWithExtension}")
                                        imported_child = self.import_child_object(
                                            child, armature, {ob: ob.nwo.marker_model_group for ob in render_objects if ob.type == 'EMPTY'},
                                            child_collection, is_game_object,
                                            defer_parenting=defer_variant_child_parenting and vehicle_biped is None)
                                        imported_file_objects.extend(imported_child)
                                        if vehicle_biped is not None:
                                            vehicle_child_objects[child_index] = (_vehicle_child_seats(obj, child), imported_child)
                                    self.context.view_layer.update()

                            if mcc_appearance is not None and obj.game == 'halo3':
                                gear_selection = {r: p for r, p in mcc_appearance.extra_permutations if r == 'chest_flair'}
                                if gear_selection and gear_selection.get('chest_flair') not in {'', 'empty'}:
                                    gear = next((child for child in model.get_variant_children('default')
                                                 if child.parent_marker == 'backpack'), None)
                                    if gear is not None:
                                        child_collection = bpy.data.collections.new(name=f'{model.tag_path.ShortName}_mcc_gear')
                                        model_collection.children.link(child_collection)
                                        imported_file_objects.extend(self.import_child_object(
                                            gear, armature, {ob: ob.nwo.marker_model_group for ob in render_objects if ob.type == 'EMPTY'},
                                            child_collection, is_game_object, region_permutations=gear_selection.items(),
                                            change_color_override=change_colors))
                                    else:
                                        utils.print_warning('MCC backpack geometry is unavailable in this model tag')
                                    
                            if self.import_biped_weapon and obj.tag_path.Extension == "biped":
                                weapon_paths = []
                                if self.biped_weapon_source and self.biped_weapon_source != BIPED_WEAPON_SOURCE_BIPED_TAG:
                                    weapon_paths.append(self.biped_weapon_source)
                                elif ai_import is not None and ai_import.weapon is not None:
                                    weapon_paths.append(ai_import.weapon)
                                else:
                                    weapon_paths.extend(obj.get_unit_weapons())

                                if weapon_paths:
                                    weapon_collection = bpy.data.collections.new(name=f"{model.tag_path.ShortName}_weapon")
                                    model_collection.children.link(weapon_collection)
                                    for weapon in weapon_paths:
                                        weapon_name = Path(weapon.RelativePathWithExtension).name if hasattr(weapon, "RelativePathWithExtension") else PureWindowsPath(weapon).name
                                        utils.print_section(f"Importing Weapon: {weapon_name}")
                                        child = ChildObject(child_variant_name="")
                                        parent_marker, child_marker = obj.get_weapon_markers()
                                        markers = {ob: ob.nwo.marker_model_group for ob in render_objects if ob.type == 'EMPTY'}
                                        default_parent_marker = ('right hand' if obj.game == 'halo1' else
                                                                 'right_hand' if obj.game in {'halo2', 'halo3', 'halo3odst'} else
                                                                 'primary_weapon')
                                        child.parent_marker = _matching_marker_name(parent_marker, default_parent_marker, markers.values())
                                        child.child_marker = child_marker
                                        default_child_marker = '' if obj.game == 'halo1' else 'right_hand'
                                        child.child_object = weapon
                                        imported_file_objects.extend(self.import_child_object(
                                            child,
                                            armature,
                                            markers,
                                            weapon_collection,
                                            is_game_object,
                                            make_armature_non_export=self.import_biped_weapon_non_export and self.scene_nwo.asset_type != 'cinematic',
                                            export_attach_point=not (self.import_biped_weapon_non_export and self.scene_nwo.asset_type != 'cinematic'),
                                            fallback_child_marker=default_child_marker,
                                        ))
                                    self.context.view_layer.update()
                                    
                            if vehicle_biped is not None and render and armature is not None:
                                placement = self.attach_biped_to_vehicle_seat(obj, armature, vehicle_biped, render_objects, vehicle_child_objects)
                                if placement:
                                    imported_file_objects.append(placement)

                            if weapon_parent is not None and armature is not None:
                                attach = self.attach_weapon_to_biped(obj, armature, weapon_parent, render_objects, model_collection)
                                imported_file_objects.append(attach)

                            if (self.import_reference_camera_tracks and obj.system_path.suffix.lower() in UNIT_TAG_EXTENSIONS
                                    and not (is_game_object or for_instance_conversion or return_cin_stuff)):
                                unit_tag_root = mover.potential_source_tag_dir if mover.needs_to_move else self.tags_dir
                                imported_file_objects.extend(self.import_unit_camera_tracks(obj, unit_tag_root, model_collection))

                            if not is_game_object and self.setup_as_asset:
                                paths = asset_tag_paths(source_tag_root, render, collision, animation, physics)
                                paths['.model'] = model.tag_path.RelativePathWithExtension
                                paths[Path(file).suffix] = obj.tag_path.RelativePathWithExtension
                                set_asset(Path(file).suffix, armature, model.is_sky(),
                                          tag_paths=paths, tag_root=source_tag_root)
                            if ai_import is not None and not (is_game_object or for_instance_conversion or return_cin_stuff):
                                from ..tags.imported_templates import remember_ai_templates
                                remember_ai_templates(self.scene_nwo, utils.get_project(), source_file, ai_import)
                                
                            # if need_to_cache:
                            #     objects_cache[cache_key] = imported_file_objects, render, model_collection.name

                            if cache_key is not None and render and imported_file_objects:
                                self.cache_object_import(cache_key, model_collection, render, copy_object_data=True)
                                
                            imported_objects.extend(imported_file_objects)

        if is_game_object:
            return model_collection
        elif for_instance_conversion:
            return imported_objects, self.tag_variant
        elif return_cin_stuff:
            return imported_objects, armature, render, model_collection
        elif return_cin_stuff:
            return imported_objects, armature, render, model_collection
        else:
            return imported_objects, imported_animations
    
    def attach_biped_to_vehicle_seat(self, vehicle, armature, biped, render_objects, child_objects=None):
        seats = vehicle.get_vehicle_seats()
        try:
            if self.vehicle_seat.startswith('child:'):
                _, child_index, seat_id = self.vehicle_seat.split(':')
                if not self.import_variant_children or int(child_index) not in (child_objects or {}):
                    utils.print_warning("Selected child seat is not imported; biped attachment skipped")
                    return False
                seats, render_objects = child_objects[int(child_index)]
                seat_index = int(seat_id)
            else:
                seat_index = int(self.vehicle_seat)
        except (TypeError, ValueError):
            utils.print_warning("No vehicle seat selected; biped attachment skipped")
            return False
        if not 0 <= seat_index < len(seats):
            utils.print_warning("Selected vehicle seat is unavailable; biped attachment skipped")
            return False
        label, marker_name = seats[seat_index]
        marker = _attachment_markers(render_objects).get(marker_name)
        if marker is None:
            utils.print_warning(f"Vehicle seat [{label}] has no matching marker [{marker_name}]; biped attachment skipped")
            return False
        self.context.view_layer.update()
        biped_world = self.vehicle_biped_matrix if self.vehicle_biped_matrix is not None else biped.matrix_world.copy()
        # Move the vehicle by the inverse seat transform; the biped stays put.
        try:
            seat_inverse = marker.matrix_world.inverted()
        except ValueError:
            utils.print_warning(f"Vehicle seat [{label}] has a singular transform; biped attachment skipped")
            return False
        vehicle_world = biped_world @ seat_inverse @ armature.matrix_world
        # An inverse parent matrix retains shear from rotated, scaled seats.
        # Assigning matrix_world directly would decompose it and move the biped.
        placement = bpy.data.objects.new(f"{armature.name}_seat_offset", None)
        armature.users_collection[0].objects.link(placement)
        placement.nwo.export_this = False
        armature.parent = placement
        armature.matrix_parent_inverse = vehicle_world
        armature.matrix_basis = Matrix.Identity(4)
        self.context.view_layer.update()
        previous = biped.constraints.get("Foundry Vehicle Seat")
        if previous is not None:
            biped.constraints.remove(previous)
        constraint = biped.constraints.new(type='COPY_TRANSFORMS')
        constraint.name = "Foundry Vehicle Seat"
        constraint.target = marker
        constraint.owner_space = 'WORLD'
        constraint.target_space = 'WORLD'
        self.context.view_layer.update()
        return placement

    def selected_biped_weapon_markers(self, armature):
        """Read the biped in its own source kit, independently of the weapon kit."""
        saved_path = armature.get("foundry_source_object_tag", "")
        tag_path = saved_path or armature.nwo.cinematic_object
        if not tag_path:
            return '', '', ''
        projects = list(utils.get_prefs().projects)
        scene_project = utils.get_project(self.scene_nwo.scene_project, use_external=False)
        if scene_project in projects:
            projects.remove(scene_project)
            projects.insert(0, scene_project)
        for project in projects:
            root = Path(project.tags_directory).resolve()
            path = (root / tag_path).resolve()
            try:
                path.relative_to(root)
            except ValueError:
                continue
            if not path.is_file():
                continue
            try:
                with ObjectDocument(path, tags_root=root, game=project.game, must_exist=True) as biped:
                    hand, gun = biped.get_weapon_markers(left_hand=self.weapon_left_hand)
                    return biped.game, hand, gun
            except (ValueError, TypeError, RuntimeError, OSError):
                continue
        return '', '', ''

    def attach_weapon_to_biped(self, weapon, armature, biped, render_objects, collection):
        game, hand, gun = self.selected_biped_weapon_markers(biped)
        if not game:
            project = utils.get_project(self.scene_nwo.scene_project, use_external=False)
            game = project.game if project is not None else weapon.game
        # H1 has no backpack support, including when a newer weapon is imported.
        secondary = self.weapon_secondary and game != 'halo1' and weapon.game != 'halo1'
        parent_markers = _armature_attachment_markers(biped)
        gun_markers = _attachment_markers(render_objects)
        parent_name, gun_name = _weapon_attachment_markers(
            game, parent_markers, gun_markers, hand, gun,
            weapon.get_weapon_stow_anchor() if secondary else '', secondary, left_hand=self.weapon_left_hand)
        self.context.view_layer.update()
        attach = bpy.data.objects.new(f"{armature.name}_attach", None)
        collection.objects.link(attach)
        attach.nwo.export_this = False
        attach.parent = biped
        # The grip/stow marker defines the weapon's offset from the biped marker.
        attach.matrix_world = (gun_markers[gun_name].matrix_world.copy() if gun_name
                               else armature.matrix_world.copy())
        world = armature.matrix_world.copy()
        armature.parent = attach
        armature.matrix_world = world
        if parent_name:
            constraint = attach.constraints.new(type='COPY_TRANSFORMS')
            constraint.target = parent_markers[parent_name]
        else:
            attach.matrix_world = biped.matrix_world.copy()
            utils.print_warning(f"No matching {'stow' if secondary else 'hand'} marker on {biped.name}; attached at the biped origin")
        return attach

    def import_cinematic_attachments(self, cin_object, armature, actor_objects, collection):
        if not self.tag_import_attachments:
            return []
        imported = []
        markers = {m: m.nwo.marker_model_group for m in actor_objects if m.type == 'EMPTY'}
        for attachment in cin_object.attachments:
            if attachment.invisible:
                continue
            if attachment.object_type is None or not Path(attachment.object_type.Filename).is_file():
                utils.print_warning(f'{cin_object.name}: missing attachment {attachment.name}')
                continue
            child = ChildObject(child_object=attachment.object_type,
                child_variant_name='', parent_marker=attachment.parent_marker,
                child_marker=attachment.child_marker)
            objects = self.import_child_object(child, armature, markers, collection, False,
                defer_parenting=False)
            attached_set = set(objects)
            for ob in objects:
                if ob.parent not in attached_set:
                    world = ob.matrix_world.copy()
                    ob.parent = armature
                    ob.matrix_world = world
                if ob.type == 'ARMATURE':
                    ob.name = attachment.name
            imported.extend(objects)
        return imported

    def import_child_object(self, child_object: ChildObject, parent_armature: bpy.types.Object, markers: dict[bpy.types.Object: str], child_collection, is_game_object, make_armature_non_export=True, export_attach_point=False, fallback_child_marker=None, defer_parenting=True, *, region_permutations=(), change_color_override=None):
        imported_objects = []
        armature = None
        if child_object.child_object is None:
            return imported_objects

        def _copy_marker_transform(target: bpy.types.Object, marker: bpy.types.Object):
            target.constraints.clear()
            # Keep attachments in the owning rig's hierarchy so selecting both
            # rigs does not apply object transforms twice through the constraint.
            target.parent = parent_armature
            target.parent_type = 'OBJECT'
            target.matrix_world = marker.matrix_world.copy()
            constraint = target.constraints.new(type='COPY_TRANSFORMS')
            constraint.target = marker
            return constraint
        
        def defer_copy_marker_transform(target: bpy.types.Object, marker: bpy.types.Object):
            deferred_ops.append(partial(_copy_marker_transform, target, marker))
        
        # cache_key = child_object.child_object, child_object.child_variant_name
        # cached = objects_cache.get(cache_key)
        # need_to_cache = cached is None
        # if not need_to_cache:
        #     imported_file_objects, armature, render, model_collection = duplicate_cached_import(*cached, child_collection)
        #     imported_objects.extend(imported_file_objects)
        #     return imported_objects
        
        with ObjectTag(path=child_object.child_object, tag_must_exist=True, raise_on_error=False) as obj:
            if not obj.valid:
                return imported_objects
            model_path = obj.get_model_tag_path_full()
            if not model_path or not Path(model_path).exists():
                return imported_objects
            change_colors = change_color_override if change_color_override is not None else obj.get_change_colors(self.tag_variant)
            has_change_colors = change_colors is not None
            magazine_size = obj.get_magazine_size(find_weapon=True)
            has_ammo = magazine_size > 0
            if has_ammo:
                print(f"--- Weapon has magazine size: {magazine_size}")
            uses_tether = obj.get_uses_tether(find_weapon=True)
            functions = obj.read_object_functions()
            
            default_variant = obj.get_default_variant()
            prop_names = []
            with ModelTag(path=model_path, raise_on_error=False) as model:
                if not model.valid: return

                if obj.game == 'halo1':
                    render, collision, animation, physics = obj.get_halo1_model_paths()
                else:
                    render, collision, animation, physics = model.get_model_paths(override_type=self.tag_model_override_type)
                temp_variant = child_object.child_variant_name

                if not temp_variant:
                    if default_variant:
                        temp_variant = default_variant
                    elif model.get_model_variants():
                        temp_variant = model.get_model_variants()[0]

                allowed_region_permutations = (model.get_halo1_region_permutations(temp_variant) if obj.game == 'halo1'
                                               else model.get_variant_regions_and_permutations(temp_variant, self.tag_state))
                if region_permutations:
                    overrides = dict(region_permutations)
                    allowed_region_permutations = {(region, overrides.get(region, '')) for region in model.render_regions()}
                if temp_variant:
                    model_collection = bpy.data.collections.new(f"{model.tag_path.ShortName} [{temp_variant}]")
                else:
                    model_collection = bpy.data.collections.new(model.tag_path.ShortName)
                child_collection.children.link(model_collection)

                if has_change_colors:
                    prop_names.extend(("Primary Color", "Secondary Color", "Tertiary Color", "Quaternary Color"))
                
                if render:
                    render_objects, armature = self.import_render_model(render, model_collection, None, allowed_region_permutations,
                        allowed_instance_names=model.get_variant_instance_names(temp_variant, self.tag_state),
                        unused_instance_names=model.get_unused_instance_names(render))
                    store_variant_default(armature, render_objects, model, temp_variant)
                    imported_objects.extend(render_objects)
                    for ob in render_objects:
                        if ob.type != 'EMPTY':
                            if has_change_colors:
                                self._apply_change_color_properties(ob, change_colors)

                            if ob.type in {'ARMATURE', 'MESH'}:
                                self.obs_for_props[ob] = functions
                                
                        if ob.type == 'ARMATURE':
                            if make_armature_non_export:
                                ob.nwo.export_this = False
                            ob.nwo.cinematic_object = obj.tag_path.RelativePathWithExtension
                            if temp_variant == self.tag_variant:
                                ob.nwo.cinematic_variant = temp_variant
                                
                            if has_ammo:
                                ob["Ammo"] = magazine_size
                                ob.nwo['ammo_capacity'] = magazine_size
                                ob.id_properties_ui("Ammo").update(min=0, max=int('9' * len(str(magazine_size))))
                            if uses_tether:
                                ob["Tether Distance"] = 0
                                ob.id_properties_ui("Tether Distance").update(min=0, max=999)
                                
                        elif ob.type == 'MESH':
                            for prop in prop_names:
                                self._add_id_prop_driver(ob, armature, prop)
                                    
                    if not is_game_object and collision and self.tag_collision:
                        imported_objects.extend(self.import_collision_model(collision, armature, model_collection, allowed_region_permutations))
                    if not is_game_object and physics and self.tag_physics:
                        imported_objects.extend(self.import_physics_model(physics, armature, model_collection, allowed_region_permutations))
                        
                    if self.tag_import_lights and self.corinth:
                        path = model.get_lighting_info()
                        if path is not None:
                            lighting_info_path = Path(path.Filename)
                            if lighting_info_path.exists():
                                with ScenarioStructureLightingInfoTag(path=str(lighting_info_path)) as info:
                                    light_objects = info.to_blender(model_collection)
                                    if light_objects:
                                        print(f"Imported {len(light_objects)} lights from {info.tag_path.RelativePathWithExtension}")
                                        imported_objects.extend(light_objects)
                                        for ob in light_objects:
                                            ob.parent = armature
                        
                    marker_children = []
                        
                    child_markers = {ob: ob.nwo.marker_model_group for ob in render_objects if ob.type == 'EMPTY'}
                    child_marker = child_object.child_marker
                    if fallback_child_marker is not None:
                        child_marker = _matching_marker_name(child_marker, fallback_child_marker, child_markers.values())
                    if child_marker:
                        for marker_ob, group_name in child_markers.items():
                            if group_name == child_marker:
                                marker_children.append(marker_ob)
                                
                    marker_children.sort(key=lambda ob: not ob.visible_get())
                    if marker_children:
                        attach_point = marker_children[0].copy()
                        attach_point.name = f"{obj.tag_path.ShortName}_attach"
                        attach_point_matrix = attach_point.matrix_world.copy()
                        attach_point.parent = None
                        attach_point.matrix_world = attach_point_matrix
                        attach_point.nwo.export_this = export_attach_point
                        child_collection.objects.link(attach_point)
                        imported_objects.append(attach_point)
                        arm_matrix = armature.matrix_world.copy()
                        armature.parent = attach_point
                        armature.matrix_world = arm_matrix
                        
                    marker_parents = []
                    
                    if child_object.parent_marker:
                        for marker_ob, group_name in markers.items():
                            if group_name == child_object.parent_marker:
                                marker_parents.append(marker_ob)

                    marker_parents.sort(key=lambda ob: not ob.visible_get())
                    if marker_parents:
                        if marker_children:
                            _copy_marker_transform(attach_point, marker_parents[0])
                        elif defer_parenting:
                            defer_copy_marker_transform(armature, marker_parents[0])
                        else:
                            _copy_marker_transform(armature, marker_parents[0])
                    else:
                        if marker_children:
                            attach_point.parent = parent_armature
                            attach_point.matrix_world = parent_armature.matrix_world
                        else:
                            armature.parent = parent_armature
                            
                    # if need_to_cache:
                    #     objects_cache[cache_key] = imported_objects, render, model_collection.name
 
        return imported_objects
            
    @_model_tag_import
    def import_render_model(self, file, model_collection, existing_armature, allowed_region_permutations,
                            skip_print=False, allow_control_rig=True, *, allowed_instance_names=None,
                            unused_instance_names=None, align_reach_fp_arms=False, add_biped_controller=None):
        if add_biped_controller is None:
            add_biped_controller = self.should_add_biped_controller(file)
        align_reach_fp_arms = align_reach_fp_arms and self.game == 'reach' and existing_armature is None
        before = set(bpy.data.objects)
        objects, armature = self._import_render_model(
            file, model_collection, existing_armature, allowed_region_permutations,
            skip_print, allow_control_rig and not align_reach_fp_arms, allowed_instance_names=allowed_instance_names,
            add_biped_controller=add_biped_controller)
        if align_reach_fp_arms and armature is not None:
            imported_parts = set(objects) - before - {armature}
            placements = self._align_reach_fp_arms(
                armature, (ob for ob in imported_parts if ob.parent not in imported_parts))
            if placements:
                self.context.view_layer.update()
                for ob, matrix in placements.items():
                    ob.matrix_world = matrix
            if allow_control_rig:
                self.build_imported_control_rig(armature)
            ensure_imported_control_shapes(armature)
        if self.game == 'reach' and unused_instance_names:
            from ..tags.instance_activity import disable_unused_instances
            count = disable_unused_instances(
                (ob for ob in objects if ob not in before), unused_instance_names, allowed_instance_names)
            if count:
                utils.print_bullet(f'Kept {count} unused instance(s) editable with Export disabled')
        return objects, armature

    def _import_render_model(self, file, model_collection, existing_armature, allowed_region_permutations,
                             skip_print=False, allow_control_rig=True, *, allowed_instance_names=None,
                             add_biped_controller=False):
        # Attachments and biped weapons need model markers even when
        # standalone marker import is disabled.
        mcc_gear = self.game == 'halo3' and self.mcc_interface is not None and self.mcc_interface.get('BackpackIndex', 'CustomizationItem_None') != 'CustomizationItem_None'
        import_markers = self.tag_markers or self.tag_import_attachments or self.import_biped_weapon or self.weapon_parent_armature is not None or self.vehicle_biped_armature is not None or mcc_gear
        if not skip_print:
            utils.print_tag("Importing Render Model")
        if self.gr2_sources_for_tag(file) and self.tag_render:
            collection = bpy.data.collections.new(Path(file).stem + '_render')
            model_collection.children.link(collection)
            with utils.TagImportMover(self.tags_dir, file) as mover:
                with RenderModelTag(path=mover.tag_path) as render_model:
                    tag_objects, armature = render_model.to_blend_objects(
                        collection, False, import_markers, model_collection,
                        existing_armature, allowed_region_permutations,
                        build_control_rig=self.build_control_rig and allow_control_rig,
                        add_biped_controller=add_biped_controller)
                    shader_paths = {}
                    for record in render_model.render_materials():
                        reference = record.render_method
                        add_shader_path(shader_paths, reference, self.game, include_aliases=True)
                    source_objects = self.try_import_gr2_sources(
                        file, tag_armature=armature, parent_collection=collection,
                        geometry_only=True,
                        allowed_region_permutations=render_model._resolve_region_permutations(allowed_region_permutations),
                        shader_paths=shader_paths)
                    if source_objects is None:
                        # The skeleton-only pass leaves compiled geometry unloaded.
                        render_model._native_render_materials = render_model.render_materials()
                        render_model._native_render_meshes = render_model.render_meshes()
                        source_objects = render_model._create_render_geometry(
                            allowed_region_permutations, self.from_vert_normals, selected_lod=self.render_lod,
                            allowed_instance_names=allowed_instance_names)
                    tag_objects.extend(render_model.skylights_to_blender(collection))
                    if self.build_control_rig and allow_control_rig:
                        render_model._apply_control_rig_deform_shapes_after_geometry()
                    sky_data = render_model.sky_data()
                    if sky_data.is_sky or sky_data.lights:
                        for ob in tag_objects + source_objects:
                            ob.visible_shadow = False
            return tag_objects + source_objects, armature
        source_files = [
            path for path in self.import_info_sources_for_tag(file)
            if Path(path).suffix.lower() in legacy_model_formats
        ]
        use_tag_skeleton = source_files and self.game in {'halo2', 'halo3', 'halo3odst'}
        if use_tag_skeleton:
            collection = bpy.data.collections.new(Path(file).stem + '_render')
            model_collection.children.link(collection)
            with utils.TagImportMover(self.tags_dir, file) as mover:
                with RenderModelTag(path=mover.tag_path) as render_model:
                    tag_objects, armature = render_model.to_blend_objects(
                        collection, False, import_markers, model_collection,
                        existing_armature, allowed_region_permutations,
                        build_control_rig=self.build_control_rig and allow_control_rig,
                        add_biped_controller=add_biped_controller)
                    tag_objects.extend(render_model.skylights_to_blender(collection))
                    shader_paths = {}
                    for record in render_model.render_materials():
                        reference = record.render_method
                        add_shader_path(shader_paths, reference, self.game, include_aliases=True)
                    from ..legacy.jms_importer import TagBoneMappingError
                    from ..legacy.import_info import model_instance_scopes
                    instance_scopes = model_instance_scopes(
                        render_model._native_instance_placements, render_model._native_regions)
                    try:
                        source_objects = self.import_jms_files(
                            source_files, 'model', tag_armature=armature,
                            parent_collection=collection, geometry_only=True,
                            allowed_region_permutations=render_model._resolve_region_permutations(
                                allowed_region_permutations), shader_paths=shader_paths,
                            validate_tag_bones=True, model_instance_scopes=instance_scopes,
                            allowed_instance_names=allowed_instance_names)
                    except TagBoneMappingError as error:
                        # All source skeletons are checked before creating any
                        # source geometry, so this fallback cannot leave partial
                        # source meshes, LOD collections, or bone metadata.
                        utils.print_warning(f'{Path(file).name}: using compiled render geometry '
                            '(embedded source bones could not be matched uniquely)')
                        render_model._native_render_materials = render_model.render_materials()
                        render_model._native_render_meshes = render_model.render_meshes()
                        source_objects = render_model._create_render_geometry(
                            allowed_region_permutations, self.from_vert_normals,
                            selected_lod=self.render_lod, allowed_instance_names=allowed_instance_names)
                    if self.build_control_rig and allow_control_rig:
                        render_model._apply_control_rig_deform_shapes_after_geometry()
                    sky_data = render_model.sky_data()
                    if sky_data.is_sky or sky_data.lights:
                        for ob in tag_objects + source_objects:
                            ob.visible_shadow = False
            return tag_objects + source_objects, armature
        if source_files:
            objects = self.import_jms_files(source_files, 'model', parent_collection=model_collection,
                                            add_biped_controller=add_biped_controller)
            armature = next((ob for ob in objects if ob.type == 'ARMATURE'), existing_armature)
            if armature is not None and self.game != 'halo1':
                armature.nwo.node_order_source = utils.relative_path(file)
            with utils.TagImportMover(self.tags_dir, file) as mover:
                with RenderModelTag(path=mover.tag_path) as render_model:
                    sky_data = render_model.sky_data()
                    if sky_data.is_sky or sky_data.lights:
                        for ob in objects:
                            ob.visible_shadow = False
            return objects, armature
        render_model_objects = []
        armature = None
        collection = bpy.data.collections.new(str(Path(file).with_suffix("").name) + "_render")
        model_collection.children.link(collection)
        with utils.TagImportMover(self.tags_dir, file) as mover:
            with RenderModelTag(path=mover.tag_path) as render_model:
                render_model_objects, armature = render_model.to_blend_objects(collection, self.tag_render, import_markers, model_collection, existing_armature, allowed_region_permutations, self.from_vert_normals, build_control_rig=self.build_control_rig and allow_control_rig, selected_lod=self.render_lod,
                    allowed_instance_names=allowed_instance_names, add_biped_controller=add_biped_controller)
                render_model_objects.extend(render_model.skylights_to_blender(collection))
                sky_data = render_model.sky_data()
                if sky_data.is_sky or sky_data.lights:
                    for ob in render_model_objects:
                        ob.visible_shadow = False
            
        return render_model_objects, armature
    
    @_model_tag_import
    def import_standalone_model_geometry(self, file, kind, armature=None):
        model_collection = bpy.data.collections.new(Path(file).stem)
        self.scene_collection.children.link(model_collection)
        objects = []
        if armature is None:
            path = Path(file)
            extensions = ('.gbxmodel', '.model') if self.game == 'halo1' else ('.render_model',)
            candidates = sorted((candidate for candidate in path.parent.iterdir()
                                 if candidate.is_file() and candidate.suffix.lower() in extensions),
                                key=lambda candidate: (candidate.stem.casefold() != path.stem.casefold(),
                                                       extensions.index(candidate.suffix.lower()),
                                                       candidate.name.casefold()))
            if candidates:
                if not hasattr(self, '_standalone_model_armatures'):
                    self._standalone_model_armatures = {}
                render_path = candidates[0].resolve()
                armature = self._standalone_model_armatures.get(render_path)
                if armature is None:
                    with utils.TagImportMover(self.tags_dir, render_path) as mover:
                        with RenderModelTag(path=mover.tag_path) as render_model:
                            skeleton_objects, armature = render_model.to_blend_objects(
                                model_collection, False, False, model_collection,
                                build_control_rig=False,
                                add_biped_controller=self.should_add_biped_controller(render_path))
                            objects.extend(skeleton_objects)
                    self._standalone_model_armatures[render_path] = armature
        import_geometry = self.import_collision_model if kind == 'collision_model' else self.import_physics_model
        objects.extend(import_geometry(file, armature, model_collection, set()))
        return objects

    def import_collision_model(self, file, armature, model_collection,allowed_region_permutations):
        if self.for_cinematic:
            return []
        print("Importing Collision Model")
        gr2_objects = self.try_import_gr2_sources(
            file, tag_armature=armature, parent_collection=model_collection,
            geometry_only=True, allowed_region_permutations=allowed_region_permutations,
            default_mesh_type='_connected_geometry_mesh_type_collision')
        if gr2_objects is not None:
            return gr2_objects
        source_files = [
            path for path in self.import_info_sources_for_tag(file)
            if Path(path).suffix.lower() in legacy_model_formats
        ]
        if source_files and armature is not None:
            collection = bpy.data.collections.new(Path(file).stem + '_collision')
            collection.hide_render = True
            model_collection.children.link(collection)
            return self.import_jms_files(source_files, 'model',
                                         tag_armature=armature,
                                         parent_collection=collection,
                                         allowed_region_permutations=allowed_region_permutations)
        collision_model_objects = []
        collection = bpy.data.collections.new(str(Path(file).with_suffix("").name) + "_collision")
        collection.hide_render = True
        model_collection.children.link(collection)
        with utils.TagImportMover(self.tags_dir, file) as mover:
            with CollisionTag(path=mover.tag_path) as collision_model:
                collision_model_objects = collision_model.to_blend_objects(collection, armature, allowed_region_permutations)
            
        return collision_model_objects
    
    def import_physics_model(self, file, armature, model_collection, allowed_region_permutations):
        if self.for_cinematic:
            return []
        print("Importing Physics Model")
        gr2_objects = self.try_import_gr2_sources(
            file, tag_armature=armature, parent_collection=model_collection,
            geometry_only=True, allowed_region_permutations=allowed_region_permutations,
            default_mesh_type='_connected_geometry_mesh_type_physics')
        if gr2_objects is not None:
            return gr2_objects
        source_files = [
            path for path in self.import_info_sources_for_tag(file)
            if Path(path).suffix.lower() in legacy_model_formats
        ]
        if source_files and armature is not None:
            collection = bpy.data.collections.new(Path(file).stem + '_physics')
            collection.hide_render = True
            model_collection.children.link(collection)
            return self.import_jms_files(source_files, 'model',
                                         tag_armature=armature,
                                         parent_collection=collection,
                                         allowed_region_permutations=allowed_region_permutations)
        physics_model_objects = []
        collection = bpy.data.collections.new(str(Path(file).with_suffix("").name) + "_physics")
        collection.hide_render = True
        model_collection.children.link(collection)
        with utils.TagImportMover(self.tags_dir, file) as mover:
            with PhysicsTag(path=mover.tag_path) as physics_model:
                physics_model_objects = physics_model.to_blend_objects(collection, armature, allowed_region_permutations)
            
        return physics_model_objects
    
    def import_cinematic_animation_events(self, scene_data):
        if self.game not in REACH_PLUS_GAMES or self.target_game not in REACH_PLUS_GAMES:
            return
        for actor in scene_data.object_animations:
            if actor.armature is None or not actor.graph_path or not actor.cameras:
                continue
            with utils.TagImportMover(self.tags_dir, actor.graph_path) as mover:
                with AnimationTag(path=mover.tag_path) as graph:
                    graph.cinematic_events_to_blender(actor.armature, actor.identifier, actor.cameras,
                                                      scene_data.shot_frames, scene_data.blender_scene.frame_end)

    def create_animation_graph_armature(self, file):
        with utils.TagImportMover(self.tags_dir, file) as mover:
            with AnimationTag(path=mover.tag_path) as graph:
                metadata = graph.import_metadata()
                if not metadata.nodes:
                    return None, None
                name = Path(file).stem
                armature = bpy.data.objects.new(name, bpy.data.armatures.new(name))
                self.scene_collection.objects.link(armature)
                utils.deselect_all_objects()
                armature.select_set(True)
                utils.set_active_object(armature)
                return armature, graph.build_graph_skeleton(armature, metadata)

    def import_animation_graph(self, file, armature, render, return_animations=False, additional_render_models=(),
                               source_object=None, *, cinematic=False, graph_skeleton=None, add_biped_controller=None):
        if armature is None:
            utils.print_warning(f'Skipping animation graph {file}: a render-model armature is required')
            return ([], []) if return_animations else []
        if add_biped_controller is None:
            first_person, owner = animation_controller_context(self.scene_nwo, armature)
            add_biped_controller = self.should_add_biped_controller(
                file, first_person=first_person, source_object=source_object or owner)
        source_files = [
            path for path in self.import_info_sources_for_tag(file)
            if Path(path).suffix.lower() in legacy_animation_formats
        ]
        convert_locomotes = (self.convert_animations and self.target_game in {'halo4', 'halo2a'}
                             and self.game in LEGACY_GAMES | {'reach'})
        convert_style = self.convert_animations and (
            self.game in LEGACY_GAMES and self.target_game in REACH_PLUS_GAMES
            or self.game in REACH_PLUS_GAMES and self.target_game in LEGACY_GAMES
            or convert_locomotes)
        # Style conversion needs the graph's blend-screen coordinates, even when
        # an import-info JMA is available for this graph.
        if source_files and not convert_style:
            blend_screen_choices = {}
            compression_choices = {}
            if self.game in LEGACY_GAMES:
                with utils.TagImportMover(self.tags_dir, file) as mover:
                    with AnimationGraphTag(path=mover.tag_path) as graph:
                        blend_screen_choices = graph.blend_screens_to_blender()
                        graph.compression_to_blender()
                        compression_choices = graph.animation_compressions()
            imported_animation_start = len(self.scene_nwo.animations)
            actions = self.import_jma_files(source_files, armature, add_biped_controller=add_biped_controller)
            animations = list(self.scene_nwo.animations[imported_animation_start:])
            choices_by_name = {
                name.replace(':', ' ').casefold(): screen
                for name, screen in blend_screen_choices.items()
            }
            for animation in animations:
                compression = compression_choices.get(animation.name.replace(':', ' ').casefold())
                if compression is not None:
                    animation.compression = compression
                if animation.animation_type == 'overlay':
                    animation.blend_screen = choices_by_name.get(
                        animation.name.replace(':', ' ').casefold(), '')
            self._generate_legacy_screen_controls(armature, actions)
            return (actions, animations) if return_animations else actions
        actions = []
        animations = []
        legacy_frame_maps = {}
        reach_duplicate_frames = {}
        imported_animation_start = len(self.scene_nwo.animations)
        filter = self.tag_animation_filter.replace(" ", ":")
        self.context.scene.render.fps = 30
        self.context.scene.render.fps_base = 1
        with utils.TagImportMover(self.tags_dir, file) as mover:
            graph_metadata = None
            blend_screen_choices = {}
            with AnimationGraphTag(path=mover.tag_path) as graph:
                graph.compression_to_blender()
                graph_metadata = graph.import_metadata()
                convert_to_reach = (self.convert_animations and graph.game in LEGACY_GAMES
                                    and self.target_game in REACH_PLUS_GAMES)
                convert_to_legacy = (self.convert_animations and graph.game in REACH_PLUS_GAMES
                                     and self.target_game in LEGACY_GAMES)
                legacy_blend_screens = graph.blend_screens() if convert_to_reach else {}
                circular_aiming = None
                owner = source_object or (armature.get('foundry_source_object_tag') if armature else None)
                if convert_to_reach and owner:
                    source_tag_root = mover.potential_source_tag_dir if mover.needs_to_move else self.tags_dir
                    try:
                        circular_aiming = circular_aiming_for_graph(
                            owner, file, tags_root=source_tag_root, game=graph.game)
                    except Exception as error:
                        utils.print_warning(f'Could not read source aiming metadata: {error}')
                if graph.game in LEGACY_GAMES:
                    blend_screen_choices = graph.blend_screens_to_blender()
                if self.graph_import_ik_chains:
                    if armature == self.scene_nwo.main_armature or self.scene_nwo.main_armature is None:
                        self.scene_nwo.main_armature = armature
                        utils.print_bullet("Importing IK Chains")
                        count = graph.ik_chains_to_blender(armature)
                        utils.print_bullet(f"Added / Updated {count} IK Chains")
            with AnimationTag(path=mover.tag_path) as graph:
                utils.print_section(f"Importing Animation Graph: {graph.tag_path.ShortNameWithExtension}")
                if self.graph_import_animations:
                    utils.print_bullet("Importing Animations")
                    if self.corinth and self.graph_import_pca_data:
                        result = graph.to_blender(
                            render,
                            armature,
                            filter,
                            import_pca=True,
                            scale_animations_to_skeleton=self.graph_scale_animations_to_skeleton,
                            metadata=graph_metadata,
                            additional_render_models=additional_render_models,
                            convert_to_reach=convert_to_reach,
                            convert_to_legacy=convert_to_legacy,
                            legacy_blend_screens=legacy_blend_screens,
                            legacy_circular_aiming=circular_aiming,
                            blend_screen_choices=blend_screen_choices,
                            convert_animation_names=self.convert_animations,
                            target_game=self.target_game,
                            cinematic=cinematic,
                            graph_skeleton=graph_skeleton,
                            add_biped_controller=add_biped_controller,
                        )
                        if result is not None:
                            actions, animations, pca_animations, pca_groups, pca_path = result
                            if pca_animations and pca_groups and pca_path is not None:
                                pca_info = PCAInfo()
                                pca_info.objects = [ob for ob in armature.children if ob.type == 'MESH']
                                pca_info.pca_animations = pca_animations
                                pca_info.pca_groups = pca_groups
                                pca_info.pca_path = pca_path
                                self.pca_info.append(pca_info)
                    else:
                        result = graph.to_blender(
                            render,
                            armature,
                            filter,
                            import_pca=False,
                            scale_animations_to_skeleton=self.graph_scale_animations_to_skeleton,
                            metadata=graph_metadata,
                            additional_render_models=additional_render_models,
                            convert_to_reach=convert_to_reach,
                            convert_to_legacy=convert_to_legacy,
                            legacy_blend_screens=legacy_blend_screens,
                            legacy_circular_aiming=circular_aiming,
                            blend_screen_choices=blend_screen_choices,
                            convert_animation_names=self.convert_animations,
                            target_game=self.target_game,
                            cinematic=cinematic,
                            graph_skeleton=graph_skeleton,
                            add_biped_controller=add_biped_controller,
                        )
                        if result is not None:
                            actions, animations = result
                    if convert_to_legacy:
                        legacy_frame_maps = graph.legacy_frame_maps
                    if convert_to_reach:
                        reach_duplicate_frames = graph.reach_duplicate_frames

            if not convert_style and not self.graph_import_pca_data and not self.graph_scale_animations_to_skeleton:
                actions = self.replace_gr2_animation_sources(file, armature, actions, animations)

            if self.graph_generate_renames:
                utils.print_bullet("Generating Animation Renames and Copies")
                with AnimationGraphTag(path=mover.tag_path) as graph:
                    graph.generate_renames(
                        filter, self.convert_animations, self.target_game)
            if self.graph_import_events:
                utils.print_bullet("Importing Frame Events")
                imported_animations = self.scene_nwo.animations[imported_animation_start:]
                with AnimationGraphTag(path=mover.tag_path) as graph:
                    count = graph.events_to_blender(
                        imported_animations, self.convert_animations,
                        self.target_game)
                utils.print_bullet(f"Imported {count} frame events")

        if convert_to_legacy and self.graph_import_animations:
            from .animation.reach_import import remap_legacy_screen_events
            remap_legacy_screen_events(self.scene_nwo.animations[imported_animation_start:], legacy_frame_maps)

        if convert_to_reach and self.graph_import_animations:
            from .animation.legacy_import import (
                combine_reach_acc_overlays, strip_reach_blend_screen_duplicates,
            )
            strip_reach_blend_screen_duplicates(
                armature, self.scene_nwo.animations[imported_animation_start:],
                reach_duplicate_frames,
            )
            combined = combine_reach_acc_overlays(
                self.scene_nwo, armature,
                self.scene_nwo.animations[imported_animation_start:],
            )
            if combined:
                animations = [item.name for item in self.scene_nwo.animations[imported_animation_start:]]
                actions = list(dict.fromkeys(track.action
                               for item in self.scene_nwo.animations[imported_animation_start:]
                               for track in item.action_tracks if track.action is not None))
                utils.print_bullet(f'Combined {len(combined)} acceleration overlays')

        if (convert_to_reach or convert_locomotes) and self.graph_import_animations:
            from .animation.legacy_import import generate_reach_aim_look_overlays
            from .animation.legacy_turns import convert_reach_turn_poses
            converted_turns = None
            if convert_to_reach:
                utils.print_bullet("Converting Turn Poses")
                converted_turns = convert_reach_turn_poses(
                    self.scene_nwo, armature,
                    self.scene_nwo.animations[imported_animation_start:],
                )
                utils.print_bullet(f"Converted {len(converted_turns)} turn poses")
            utils.print_bullet("Generating Aim / Look Overlays")
            generated = generate_reach_aim_look_overlays(
                self.scene_nwo, armature,
                self.scene_nwo.animations[imported_animation_start:],
                turns_with_aim_pose=converted_turns,
                prefer_move=convert_locomotes,
            )
            for animation in generated:
                animations.append(animation.name)
                actions.extend(track.action for track in animation.action_tracks
                               if track.action is not None)
            utils.print_bullet(f"Generated {len(generated)} aim/look overlays")

        if convert_locomotes and self.graph_import_animations:
            from .animation.locomote_import import convert_locomotion
            utils.print_bullet("Generating Locomote Composites")
            generated = convert_locomotion(self.scene_nwo, armature, imported_animation_start)
            animations = [animation.name for animation in self.scene_nwo.animations[imported_animation_start:]]
            actions = list(dict.fromkeys(track.action
                           for animation in self.scene_nwo.animations[imported_animation_start:]
                           for track in animation.action_tracks if track.action is not None))
            utils.print_bullet(f"Generated {len(generated)} locomotion animations / composites")

        self.register_control_rig_actions(armature, actions)

        if return_animations:
            return actions, animations
        
        return actions
    
    def _scenario_objects_to_blender(self, scenario, parent_collection=None, bvh=None, bsp_indices=None):
        from .scenario.objects import read_scenario_objects, apply_object_properties, object_import_matrix
        from .scenario.object_collections import ObjectCollections
        from ..tags.scenario_objects import object_types
        records = read_scenario_objects(scenario)
        authored = {(point.block, point.name): point for point, _, _ in records}
        named = {index: (point, parent) for point, parent, index in records if point.unique_name}
        object_name_count, _, placements = scenario.object_placements()
        objects = []
        child_objects = {}
        skeleton_poses = []

        hierarchy = None
        named_objects = [None] * object_name_count
        for block_name, *_ in object_types(scenario.game):
            block_placements = [placement for placement in placements
                                if placement.block_name == block_name]
            if not block_placements:
                continue
            print(f"Creating Scenario {block_name.capitalize()} Objects")
            for placement in block_placements:
                if placement.definition is None:
                    continue
                if bsp_indices is not None and placement.bsps:
                    if not placement.bsps.intersection(bsp_indices):
                        continue
                elif bvh:
                    point = Vector(tuple(value * 100 for value in placement.position))
                    if not utils.test_point_bvh(bvh, point):
                        continue

                point = authored[(block_name, placement.name)]
                ob = bpy.data.objects.new(name=point.name, object_data=None)
                ob.empty_display_type = "ARROWS"
                apply_object_properties(ob.nwo, point, scenario.game)
                ob.matrix_world = object_import_matrix(point, placement.parent_index, named, scenario.game)

                if 0 <= placement.name_index < len(named_objects):
                    named_objects[placement.name_index] = ob
                if placement.parent_index >= 0:
                    child_objects[ob] = placement.parent_index
                if hierarchy is None:
                    hierarchy = ObjectCollections(bpy.context.scene, parent=parent_collection, source=scenario.path, tags_root=scenario.tags_root,
                                                  blocks=(point.block for point, _, _ in records))
                hierarchy.place(ob, block_name, point.editor_folder)
                if placement.not_automatically:
                    ob.hide_set(True)
                    ob.hide_render = True
                objects.append(ob)
                skeleton_poses.append(placement.node_orientations)

        for ob, parent_index in child_objects.items():
            if 0 <= parent_index < len(named_objects):
                parent = named_objects[parent_index]
                if parent is not None:
                    world = ob.matrix_world.copy()
                    ob.parent = parent
                    ob.matrix_world = world

        return objects, skeleton_poses

    def _scenario_decals_to_blender(self, scenario, parent_collection=None, bvh=None, bsp_indices=None,
                                   projection_bvh=None, partial_bsp_import=False):
        placements = scenario.decal_placements()
        if not placements:
            return []
        print("Creating Scenario Decals")
        collection = bpy.data.collections.new(name=f"{scenario.tag_path.ShortName}_decals")
        if parent_collection is None:
            bpy.context.scene.collection.children.link(collection)
        else:
            parent_collection.children.link(collection)

        material_cache = {}
        preview_cache = {}
        objects = []
        for placement in placements:
            if placement.definition is None:
                continue
            has_bsp_filter = bsp_indices is not None and placement.bsps
            if has_bsp_filter:
                if not placement.bsps.intersection(bsp_indices):
                    continue
            position = Vector(tuple(value * 100 for value in placement.position))
            if not has_bsp_filter and bvh and not utils.test_point_bvh(bvh, position):
                continue

            if scenario.game == 'halo1':
                from ..tags.shader_converter import ShaderTag
                from ..tags.halo1_decals import read_preview, create_preview
                key = placement.definition.replace('/', '\\').casefold()
                if key not in preview_cache:
                    with ShaderTag(path=placement.definition) as decal:
                        preview = read_preview(decal)
                        material = next((mat for mat in bpy.data.materials
                                         if mat.get('halo1_decal_preview_material')
                                         and mat.nwo.shader_path.replace('/', '\\').casefold() == key
                                         and mat.get('halo1_decal_bitmap_index') == preview.bitmap_index), None)
                        if material is None:
                            material = bpy.data.materials.new(placement.name)
                            material.nwo.shader_path = placement.definition
                            material['halo1_decal_preview_material'] = True
                            material['halo1_decal_bitmap_index'] = preview.bitmap_index
                            decal.to_nodes(material, decal_bitmap_index=preview.bitmap_index)
                    preview_cache[key] = preview
                    material_cache[key] = material
                control, ob = create_preview(placement, preview_cache[key], material_cache[key],
                                             collection, scenario.path, projection_bvh, tags_root=scenario.tags_root)
                control.nwo.marker_type = '_connected_geometry_marker_type_decal'
                control.nwo.marker_decal_tag_name = placement.definition
                ob.nwo.export_this = False
                # Partial BSP imports should not accumulate decals from other
                # areas. Preserve unfitted controls for complete scenario imports.
                if partial_bsp_import and projection_bvh is not None and not ob['halo1_decal_surface_fitted']:
                    mesh = ob.data
                    bpy.data.objects.remove(ob, do_unlink=True)
                    bpy.data.objects.remove(control, do_unlink=True)
                    bpy.data.meshes.remove(mesh)
                    continue
                objects.extend((control, ob))
                continue

            material = material_cache.get(placement.definition)
            if placement.definition not in material_cache:
                material = None
                if scenario.game in {'halo1', 'halo2'}:
                    from ..tags.shader_converter import ShaderTag
                    decal_name = Path(placement.definition).stem
                    material = bpy.data.materials.get(decal_name)
                    if material is None:
                        material = bpy.data.materials.new(decal_name)
                        material.nwo.shader_path = placement.definition
                        with ShaderTag(path=placement.definition) as decal:
                            decal.to_nodes(material)
                else:
                    tag_type = DecalSystemCorinthTag if scenario.corinth else DecalSystemTag
                    with tag_type(path=placement.definition) as decal:
                        for element in decal._native_root.SelectField("Block:decals").Elements:
                            decal_name = f'{decal.tag_path.ShortName}_{element.SelectField("StringId:decal name").GetStringData()}'
                            material = bpy.data.materials.get(decal_name)
                            if material is None:
                                decal.reread_fields(element.ElementIndex)
                                material = bpy.data.materials.new(decal_name)
                                decal.to_nodes(material)
                material_cache[placement.definition] = material

            scale_x, scale_y = (value * 100 for value in placement.scale)
            mesh = bpy.data.meshes.new(placement.name)
            mesh.from_pydata((
                (-scale_x / 2, -scale_y / 2, 0),
                (scale_x / 2, -scale_y / 2, 0),
                (scale_x / 2, scale_y / 2, 0),
                (-scale_x / 2, scale_y / 2, 0),
            ), [], ((0, 1, 2, 3),))
            # Decal samplers (including ODST dependent sampling and H2's
            # bitmap shader) use UV coordinates, not generated bounds.
            uv_layer = mesh.uv_layers.new(name='UVMap')
            for loop, uv in zip(uv_layer.data, ((0., 0.), (1., 0.), (1., 1.), (0., 1.))):
                loop.uv = uv
            mesh.transform(import_transform.mesh_matrix())
            ob = bpy.data.objects.new(name=placement.name, object_data=mesh)
            rotation = utils.ijkw_to_wxyz(placement.rotation)
            matrix = Matrix.LocRotScale(position, rotation, Vector.Fill(3, 1))
            normal = matrix.to_3x3() @ Vector((0, 0, 1))
            matrix.translation += normal.normalized() * 0.1
            ob.matrix_world = import_transform.object_matrix(matrix)
            if material is not None:
                mesh.materials.append(material)
            collection.objects.link(ob)
            control = bpy.data.objects.new(f'{placement.name} placement', None)
            control.empty_display_type = 'ARROWS'
            control.nwo.marker_type = '_connected_geometry_marker_type_decal'
            control.nwo.marker_decal_tag_name = placement.definition
            control.nwo.decal_force_planar = bool(placement.flags & 1)
            control.nwo.decal_cull_angle = placement.cull_angle
            control.matrix_world = import_transform.object_matrix(Matrix.LocRotScale(position, rotation,
                Vector((placement.scale[0], placement.scale[1], 1.)) if scenario.game not in {'halo1', 'halo2'} else Vector.Fill(3, 1.)))
            collection.objects.link(control)
            preview_matrix = ob.matrix_world.copy()
            ob.parent = control
            ob.matrix_world = preview_matrix
            ob.nwo.export_this = False
            objects.extend((control, ob))
        return objects

    def _scenario_decorators_to_blender(self, scenario, parent_collection=None, bvh=None):
        start_time = time.perf_counter()
        if scenario.game == 'halo1':
            from ..tags.halo1_detail_objects import read_detail_objects
            from ..tags.scenario import ScenarioDecoratorPlacement
            records = read_detail_objects(scenario)
            objects = []
            grouped = defaultdict(list)
            for record in records:
                tint = (((record.color >> 11) & 31) / 31, ((record.color >> 5) & 63) / 63, (record.color & 31) / 31)
                grouped[record.definition].append(ScenarioDecoratorPlacement(record.position, (0., 0., 0., 1.), 1.,
                    record.type_index, 255, 255, tint, bsp_index=record.bsp_index, sprite_index=record.sprite_index))
            collection = bpy.data.collections.new(f'{scenario.tag_path.ShortName}_detail_objects')
            (parent_collection or bpy.context.scene.collection).children.link(collection)
            for path, placements in grouped.items():
                with DecoratorSetTag(path=path) as definition:
                    types = {item.decorator_type_index: item for item in definition.get_decorator_types()}
                clouds, _ = _decorator_records_to_clouds(placements, path, Path(path).stem, types, collection, bvh,
                    bsp_names=[Path(bsp).stem for bsp in scenario.get_bsp_paths()])
                objects.extend(clouds)
            return objects
        decorator_sets = scenario.decorator_sets()
        if not decorator_sets:
            return []
        print("Creating Scenario Decorators")
        collection = bpy.data.collections.new(name=f"{scenario.tag_path.ShortName}_decorators")
        if parent_collection is None:
            bpy.context.scene.collection.children.link(collection)
        else:
            parent_collection.children.link(collection)

        objects = []
        placement_count = 0
        for record in decorator_sets:
            with DecoratorSetTag(path=record.definition) as decorator_set:
                types = {item.decorator_type_index: item
                         for item in decorator_set.get_decorator_types()}
            print(f"  Processing {record.definition} - {len(record.placements)} placed in scenario")
            clouds, accepted = _decorator_records_to_clouds(
                record.placements, record.definition, record.name, types, collection, bvh)
            objects.extend(clouds)
            placement_count += accepted

        elapsed = time.perf_counter() - start_time
        if placement_count != len(objects):
            print(f"Finished creating {placement_count} decorator placements in {len(objects)} cloud objects in {elapsed:.3f}s total")
        else:
            print(f"Finished creating {len(objects)} decorators in {elapsed:.3f}s total")
        return objects
    
    def import_scenario_sky(self, tag_path, parent):
        """Import one scenario sky into an export-excluded collection."""
        path = Path(self.tags_dir, tag_path)
        print(f"Importing Sky - {path.stem}")
        self.tag_render = True
        collection = bpy.data.collections.new(path.stem)
        parent.children.link(collection)
        try:
            import_tag = self.import_skies if path.suffix.lower() == '.sky' else self.import_object
            objects, _ = import_tag([str(path)], None, sky_collection=collection, make_non_export=True)
            if not objects:
                remove_collection_hierarchy(collection)
                return [], None
            collection['foundry_scenario_sky_path'] = utils.relative_path(path)
            for member in (*collection.children_recursive, *collection.all_objects):
                member['foundry_scenario_sky_member'] = True
        except Exception:
            remove_collection_hierarchy(collection)
            raise

        factor = 1 / 0.03048 if self.scene_nwo.scale == 'max' else 1
        if self.context.screen:
            for area in self.context.screen.areas:
                if area.type == 'VIEW_3D':
                    for space in area.spaces:
                        if space.type == 'VIEW_3D' and space.clip_end < 100_000 * factor:
                            space.clip_start = factor
                            space.clip_end = 100_000 * factor
        return objects, collection

    def import_scenarios(self, paths, build_blender_materials, always_extract_bitmaps, return_collection=False, merge_sky_to_scenario_collection=False, bsp_mask=None):
        self._refreshed_decorator_bitmaps.clear()
        imported_objects = []
        scene_nwo = utils.get_scene_props()
        scene_skies = scene_nwo.scenario_skies
        for file in paths:
            if self.tag_zone_set:
                utils.print_section(f'Importing Scenario Tag: {Path(file).with_suffix("").name} with Zone Set {self.tag_zone_set}')
            else:
                utils.print_section(f'Importing Scenario Tag: {Path(file).with_suffix("").name}')
            structure_collision = []
            with utils.TagImportMover(self.tags_dir, file) as mover:
                with ScenarioMetadataTag(path=mover.tag_path, raise_on_error=False) as scenario:
                    if not scenario.valid: continue
                    scene_skies.clear()
                    scene_nwo.skies_authored_from_blender = True
                    for sky_path in scenario.get_sky_references():
                        scene_skies.add().path = sky_path
                    bsps = scenario.bsp_paths_by_index(self.tag_zone_set, bsp_mask=bsp_mask)
                    if scenario.game in {'halo1', 'halo2'} and self.tag_bsp:
                        bsps = {index: path for index, path in bsps.items()
                                if Path(path).stem.casefold() == self.tag_bsp.casefold()}
                        if not bsps:
                            raise ValueError(f"BSP '{self.tag_bsp}' was not found in {file}")
                    all_bsps = scenario.bsp_paths_by_index(include_missing=scenario.game == 'reach')
                    bsp_sky_indices = scenario.get_sky_indices()
                    bsp_indices = set(bsps)
                    
                    match scenario.read_scenario_type():
                        case 0:
                            if scenario.survival_mode():
                                self.tag_model_override_type = RenderModelOverrideType.firefight
                            else:
                                self.tag_model_override_type = RenderModelOverrideType.campaign
                        case 1:
                            self.tag_model_override_type = RenderModelOverrideType.multiplayer
                        case 2:
                            self.tag_model_override_type = RenderModelOverrideType.mainmenu
                    
                    do_raycasting = len(bsps) != len(all_bsps) and (self.tag_scenario_import_decals or self.tag_scenario_import_decorators or self.tag_scenario_import_objects or self.tag_scenario_import_markers)
                    scenario_name = f"scenario_{scenario.tag_path.ShortName}"
                    scenario_collection = bpy.data.collections.get(scenario_name)
                    if scenario_collection is None:
                        scenario_collection = bpy.data.collections.new(scenario_name)
                        self.scene_collection.children.link(scenario_collection)
                    decal_projection_objects = []
                    for index, bsp in bsps.items():
                        info = None if self.corinth else scenario.get_info(index)
                        bsp_objects, bvh = self.import_bsp(bsp, scenario_collection, info, do_raycasting,
                                                           bsp_sky_indices[index])
                        imported_objects.extend(bsp_objects)
                        decal_projection_objects.extend(bsp_objects)
                        if bvh:
                            structure_collision.append(bvh)
                    decal_projection = None
                    if scenario.game == 'halo1' and self.tag_scenario_import_decals:
                        from ..tags.halo1_decals import projection_bvh
                        decal_projection = projection_bvh(decal_projection_objects)
                    
                    if self.tag_import_design and not self.tag_bsp_render_only:
                        designs = scenario.get_design_assignments(self.tag_zone_set, bsp_mask=bsp_mask)
                        for design, design_bsp in designs:
                            design_objects = self.import_structure_design(design, scenario_collection, bsp_name=design_bsp)
                            imported_objects.extend(design_objects)
                            
                    if self.tag_sky:
                        sky_objects, collection = self.import_scenario_sky(
                            self.tag_sky, scenario_collection if merge_sky_to_scenario_collection else self.scene_collection)
                        imported_objects.extend(sky_objects)
                        for slot in scene_skies:
                            if Path(slot.path) == Path(self.tag_sky):
                                slot.imported_collection = collection
                                            
                    def import_scenario_data(child_scenario, child_collection):
                        first_object = len(imported_objects)
                        if self.tag_scenario_import_ai_points and child_scenario is scenario:
                            from ..tags.scenario_ai import read as read_ai
                            from .scenario.ai import import_catalog
                            catalog = read_ai(self.tags_dir, scenario.path, scenario.game)
                            imported_objects.extend(import_catalog(self.context, catalog, child_collection))
                        if self.tag_scenario_import_objects:
                            game_objects, skeleton_poses = self._scenario_objects_to_blender(
                                child_scenario, child_collection, structure_collision, bsp_indices)
                            if game_objects:
                                print("Importing Game Object Geometry")
                                imported_objects.extend(game_objects)
                                for ob, skeleton_pose in zip(game_objects, skeleton_poses):
                                    if not (Path(self.tags_dir) / ob.nwo.marker_game_instance_tag_name).is_file():
                                        utils.print_warning(f'{ob.name}: object tag is missing; retaining its scenario placement without a preview')
                                        continue
                                    has_skeleton_pose = bool(skeleton_pose)

                                    if has_skeleton_pose:
                                        game_object_collection = None
                                    else:
                                        key = ob.nwo.marker_game_instance_tag_name, ob.nwo.marker_game_instance_tag_variant_name
                                        game_object_collection = self.get_cached_game_object_collection(*key)
                                    
                                    if game_object_collection is None:
                                        if ob.nwo.marker_game_instance_tag_name.endswith(".prefab"):
                                            game_object_collection = self.import_prefab(ob)
                                        else:
                                            game_object_collection = self.import_object(ob, None, skeleton_pose)
                                        if game_object_collection is None:
                                            continue
                                        
                                        merged_collection = merge_collection(game_object_collection, keep_pose=has_skeleton_pose)
                                        imported_objects.extend(game_object_collection.all_objects)
                                        self.scene_collection.children.unlink(game_object_collection)
                                        # bpy.data.collections.link(game_object_collection)
                                        game_object_collection = merged_collection
                                        if not has_skeleton_pose:
                                            game_object_collection = self.cache_game_object_collection(game_object_collection, *key)
                                        
                                    ob.instance_type = 'COLLECTION'
                                    ob.instance_collection = game_object_collection
                                    ob.nwo.marker_instance = True
                                    
                        if self.tag_scenario_import_markers:
                            from .scenario.markers import markers_to_blender, camera_points_to_blender, airprobes_to_blender
                            imported_objects.extend(markers_to_blender(child_scenario, child_collection, structure_collision, bsp_indices))
                            imported_objects.extend(camera_points_to_blender(child_scenario, child_collection))
                            imported_objects.extend(airprobes_to_blender(child_scenario, child_collection))
                            from .scenario.cubemaps import to_blender as import_cubemap_points
                            imported_objects.extend(import_cubemap_points(child_scenario, self.context.scene, child_collection))

                        if self.tag_scenario_import_decals:
                            imported_objects.extend(self._scenario_decals_to_blender(
                                child_scenario,
                                child_collection, structure_collision, bsp_indices,
                                decal_projection, partial_bsp_import=do_raycasting))
                            
                        if self.tag_scenario_import_decorators:
                            decorator_objects = self._scenario_decorators_to_blender(
                                child_scenario,
                                child_collection, structure_collision)
                            if decorator_objects:
                                print("Importing Decorator Set Geometry")
                                imported_objects.extend(decorator_objects)
                                for ob in decorator_objects:
                                    is_decorator_cloud = utils.is_decorator_cloud(ob)
                                    if is_decorator_cloud:
                                        tag_path, variant = _decorator_cloud_marker_data(ob)
                                    else:
                                        tag_path = ob.nwo.marker_game_instance_tag_name
                                        variant = ob.nwo.marker_game_instance_tag_variant_name
                                    
                                    sprite_index = ob.nwo.detail_object_sprite_index if child_scenario.game == 'halo1' else None
                                    key = tag_path, variant if sprite_index is None else f'{variant}:sprite:{sprite_index}'
                                    lod = self.decorator_lod if sprite_index is None else None
                                    materials = build_blender_materials if child_scenario.game == 'reach' else None
                                    game_object_collection = self.get_cached_game_object_collection(
                                        *key, decorator_lod=lod, decorator_materials=materials)
                                    
                                    if game_object_collection is None:
                                        game_object_collection = self.import_decorator_set(ob, build_blender_materials, always_extract_bitmaps, single_type=variant, lod=self.decorator_lod, only_single_type=True, sprite_index=sprite_index)
                                        merged_collection = merge_collection(game_object_collection, suffix="Decorator")
                                        imported_objects.extend(game_object_collection.all_objects)
                                        self.scene_collection.children.unlink(game_object_collection)
                                        # bpy.data.collections.link(game_object_collection)
                                        game_object_collection = self.cache_game_object_collection(
                                            merged_collection, *key, decorator_lod=lod, decorator_materials=materials)
                                    elif materials and always_extract_bitmaps:
                                        self.refresh_decorator_preview_bitmap(tag_path)
                                    
                                    if is_decorator_cloud:
                                        add_decorator_cloud_instancer(ob, game_object_collection)
                                        continue
                                        
                                    ob.instance_type = 'COLLECTION'
                                    ob.instance_collection = game_object_collection
                                    ob.nwo.marker_instance = True
                                            
                        if child_scenario is not scenario:
                            for ob in imported_objects[first_object:]:
                                ob.nwo.scenario_child_scenario = child_scenario.tag_path.ShortName

                    import_content = (
                        self.tag_scenario_import_objects
                        or self.tag_scenario_import_markers
                        or self.tag_scenario_import_ai_points
                        or self.tag_scenario_import_decals
                        or self.tag_scenario_import_decorators
                    )
                    if import_content:
                        import_scenario_data(scenario, scenario_collection)
                        if scenario.game == 'reach':
                            from ..scenario_authoring_scope import record_reach_authoring_import
                            from ..tags.scenario_objects import authoring_property, object_types

                            omitted = [Path(path).stem for index, path in all_bsps.items() if index not in bsps]
                            coverage = {}
                            if self.tag_scenario_import_objects:
                                coverage.update((authoring_property(block), omitted)
                                                for block, *_ in object_types(scenario.game))
                            if self.tag_scenario_import_markers:
                                coverage.update(dict(player_starts_from_blender=omitted, cutscene_flags_from_blender=omitted))
                            if self.tag_scenario_import_decals:
                                coverage['decals_from_blender'] = omitted
                            if self.tag_scenario_import_decorators:
                                # Decorators are filtered only when a collision BVH was used.
                                coverage['decorators_from_blender'] = omitted if structure_collision else []
                            record_reach_authoring_import(scene_nwo, Path(file).resolve(), coverage)
                    
                    if self.corinth:
                        for child_path in scenario.child_scenario_paths():
                            print(f"--- Importing data from child scenario: {child_path.ShortName}")
                            child_coll = bpy.data.collections.new(child_path.ShortName)
                            scenario_collection.children.link(child_coll)
                            if import_content:
                                with ScenarioMetadataTag(path=child_path) as child_scenario:
                                    import_scenario_data(child_scenario, child_coll)

                            if not child_coll.all_objects:
                                bpy.data.collections.remove(child_coll)

                    if self.setup_as_asset:
                        set_asset(Path(file).suffix)
                        if scenario.game in {'halo1', 'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'}:
                            scene_nwo.template_scenario = scenario.tag_path.RelativePathWithExtension
                            from ..tags.imported_templates import remember_templates
                            remember_templates(scene_nwo, utils.get_project(), self.tags_dir,
                                               {".scenario": scene_nwo.template_scenario})
                            scene_nwo.scenario_type = ('solo', 'multiplayer', 'main menu')[scenario.read_scenario_type()]
                        if scenario.game in {'halo1', 'halo2'}:
                            setattr(scene_nwo, f'{scenario.game}_scenario_sources', json.dumps([
                                dict(index=index, path=str(Path(path).relative_to(Path(self.tags_dir))),
                                     region=Path(path).stem, imported=index in bsps)
                                for index, path in all_bsps.items()]))
                            scene_nwo.player_starts_from_blender = self.tag_scenario_import_markers
                        self.scene_nwo_export.create_debug_zone_set = False
                        if scenario.game in {'halo1', 'halo2', 'halo3', 'halo3odst', 'reach'}:
                            self.scene_nwo_export.preserve_non_asset_bsps = set(bsps) != set(all_bsps)
                        # scenario.zone_sets_to_blender(self.tag_zone_set)
        
        if return_collection:
            return imported_objects, scenario_collection
        else:
            return imported_objects
    
    def import_bsp(self, file, scenario_collection=None, info_path=None, always_get_structure_collision=False, sky_index=-1):
        if self.for_cinematic:
            self.tag_bsp_render_only = True
        bsp_name = Path(file).with_suffix("").name
        bvh = None
        utils.print_tag(f"Importing BSP {bsp_name}")
        original, prefabs = None, ()
        if self.tag_bsp_import_geometry and self.game in PREFAB_GAMES and not self.for_cinematic:
            try:
                original, prefabs = import_snapshot(file, self.tags_dir, self.game, utils.get_data_path())
            except (OSError, ValueError, KeyError) as exc:
                utils.print_warning(f'Could not restore prefab markers for {bsp_name}: {exc}')

        def restore_markers(objects, game_objects, collection):
            if prefabs:
                markers = ScenarioStructureBspTag.create_prefab_markers(collection, bsp_name, prefabs)
                objects.extend(markers)
                game_objects.extend(markers)
            self._import_bsp_game_objects(objects, game_objects)

        if self.tag_bsp_import_geometry:
            gr2_objects = self.try_import_gr2_sources(
                file, parent_collection=scenario_collection,
                default_mesh_type='_connected_geometry_mesh_type_structure', render_only=self.tag_bsp_render_only)
            if gr2_objects is not None:
                collection = gr2_objects[0].users_collection[0]
                collection.nwo.type = 'region'
                collection.nwo.region = utils.add_region(bsp_name, utils.SetType.SCENARIO)
                for ob in gr2_objects:
                    if ob.type == 'MESH':
                        ob.nwo.region_name = collection.nwo.region
                game_objects = [ob for ob in gr2_objects if ob.type == 'EMPTY'
                                and ob.nwo.marker_type == '_connected_geometry_marker_type_game_instance']
                restore_markers(gr2_objects, game_objects, collection)
                # Embedded sources already carry authored collision and proxies.
                # Adding compiled Havok would overlay a second collision body.
                if self.tag_import_lights or always_get_structure_collision:
                    with utils.TagImportMover(self.tags_dir, file) as mover:
                        with ScenarioStructureBspTag(path=mover.tag_path) as bsp:
                            extras, _, bvh = bsp.to_blend_objects(
                                collection, self.tag_bsp_render_only, info_path,
                                import_geometry=False, import_lights=self.tag_import_lights,
                                always_get_structure_collision=always_get_structure_collision,
                                sky_index=sky_index, import_havok=False)
                            gr2_objects.extend(extras)
                return gr2_objects, bvh
        source_files = [
            path for path in self.import_info_sources_for_tag(file)
            if Path(path).suffix.lower() in legacy_model_formats
        ]
        if source_files:
            shader_paths = {}
            game_object_paths = ()
            fog_planes = ()
            if self.game in {'halo2', 'halo3', 'halo3odst'}:
                with utils.TagImportMover(self.tags_dir, file) as mover:
                    with ScenarioStructureBspTag(path=mover.tag_path) as bsp:
                        shader_paths = bsp_shader_paths(bsp, include_aliases=True)
                        game_object_paths = bsp_game_object_paths(bsp)
                        if self.game == 'halo2':
                            fog_planes = tuple((plane.i, plane.j, plane.k, plane.d)
                                               for row in bsp.block(bsp.tag.root(), 'fog planes')
                                               if (plane := bsp.value(row, 'plane')) is not None)
            bsp_objects = self.import_jms_files(source_files, 'bsp', parent_collection=scenario_collection,
                                               shader_paths=shader_paths, render_only=self.tag_bsp_render_only,
                                               game_object_paths=game_object_paths, fog_planes=fog_planes)
            game_objects = [ob for ob in bsp_objects if ob.type == 'EMPTY'
                            and ob.nwo.marker_type == '_connected_geometry_marker_type_game_instance']
            collection = scenario_collection or self.scene_collection
            if prefabs:
                collection = next((c for ob in bsp_objects for c in ob.users_collection
                                   if c.nwo.type == 'region' and c.nwo.region == bsp_name), collection)
            restore_markers(bsp_objects, game_objects, collection)
            if always_get_structure_collision:
                with utils.TagImportMover(self.tags_dir, file) as mover:
                    with ScenarioStructureBspTag(path=mover.tag_path) as bsp:
                        bvh = bsp.scenario_import_bvh(sky_index)
            return bsp_objects, bvh
        with utils.TagImportMover(self.tags_dir, file) as mover:
            with ScenarioStructureBspTag(path=mover.tag_path, raise_on_error=False, hide_prints=True) as bsp:
                if not bsp.valid:
                    utils.print_warning(f'Could not import BSP {file}: {bsp.error}')
                    return [], None
                collection = bpy.data.collections.get(bsp_name)
                if collection is None or collection.nwo.type != 'region':
                    collection = bpy.data.collections.new(bsp_name)
                    parent = self.scene_collection if scenario_collection is None else scenario_collection
                    parent.children.link(collection)
                if original is not None:
                    bsp.use_prefab_baseline(original)
                bsp_objects, game_objects, bvh = bsp.to_blend_objects(
                    collection, self.tag_bsp_render_only, info_path, self.tag_bsp_import_geometry,
                    self.tag_import_lights, always_get_structure_collision, sky_index,
                    self.tag_bsp_import_havok, self.tag_bsp_skip_structure_merge,
                    merge_render_collision=self.tag_bsp_merge_render_collision)
                
                meshes = {ob.data for ob in bsp_objects if ob.type == 'MESH'}
                self.emissive_meshes.update({me for me in meshes if any(p.type == 'emissive' for p in me.nwo.face_props)})
                
                restore_markers(bsp_objects, game_objects, collection)
                # seams = bsp.get_seams(bsp_name, seams)
        
        bsp_name = utils.add_region(bsp_name, utils.SetType.SCENARIO)
        collection.name = bsp_name
        collection.nwo.type = "region"
        collection.nwo.region = bsp_name
        
        return bsp_objects, bvh

    def _import_bsp_game_objects(self, bsp_objects, game_objects):
        if not game_objects:
            return
        print("Importing Game Object Geometry")
        for ob in game_objects:
            tag_path = ob.nwo.marker_game_instance_tag_name
            if not tag_path:
                continue
            key = tag_path, ob.nwo.marker_game_instance_tag_variant_name
            game_object_collection = self.get_cached_game_object_collection(*key)
            if game_object_collection is None:
                suffix = "Marker"
                if tag_path.endswith(".prefab"):
                    game_object_collection = self.import_prefab(ob)
                    suffix = "Prefab"
                else:
                    game_object_collection = self.import_object(ob, None)
                if game_object_collection is None:
                    continue
                merged_collection = merge_collection(game_object_collection, suffix=suffix)
                bsp_objects.extend(game_object_collection.all_objects)
                self.scene_collection.children.unlink(game_object_collection)
                game_object_collection = self.cache_game_object_collection(merged_collection, *key)
            ob.instance_type = 'COLLECTION'
            ob.instance_collection = game_object_collection
            ob.nwo.marker_instance = True
    
    def import_scenario_structure_lighting_info(self, file, parent_collection=None, cinematic_cameras=[]):
        info_name = Path(file).with_suffix("").name
        print(f"\nImporting Structure Structure Lighting Info {info_name}")
        info_objects = []
        coll_name = f"{info_name}_lighting_info"
        collection = bpy.data.collections.new(coll_name)
        if parent_collection is None:
            self.scene_collection.children.link(collection)
        else:
            collection.children.link(parent_collection)
            
        camera_lights = None

        with utils.TagImportMover(self.tags_dir, file) as mover:
            with ScenarioStructureLightingInfoTag(path=mover.tag_path) as info:
                info_objects = info.to_blender(collection, cinematic_cameras)
                camera_lights = info.camera_lights
        
        return info_objects, collection, camera_lights
    
    def import_structure_design(self, file, scenario_collection=None, *, bsp_name=None):
        design_name = Path(file).with_suffix("").name
        print(f"\nImporting Structure Design {design_name}")
        region_name = utils.add_region(bsp_name or design_name, utils.SetType.SCENARIO)

        def assign_region(objects):
            for ob in objects:
                self.set_region(ob, region_name)
                if not ob.nwo.permutation_name:
                    self.set_permutation(ob, 'default')
                for collection in ob.users_collection:
                    collection.hide_render = True
                    collection.nwo.type = 'region'
                    collection.nwo.region = region_name
            return objects

        gr2_objects = self.try_import_gr2_sources(
            file, parent_collection=scenario_collection,
            default_mesh_type='_connected_geometry_mesh_type_structure')
        if gr2_objects is not None:
            collection = gr2_objects[0].users_collection[0]
            collection.hide_render = True
            collection.nwo.type = 'region'
            collection.nwo.region = region_name
            return assign_region(gr2_objects)
        source_files = [
            path for path in self.import_info_sources_for_tag(file)
            if Path(path).suffix.lower() in legacy_model_formats
        ]
        if source_files:
            return assign_region(self.import_jms_files(source_files, 'bsp', parent_collection=scenario_collection))
        design_objects = []
        collection = bpy.data.collections.get(design_name)
        if collection is None:
            collection = bpy.data.collections.new(design_name)
            if scenario_collection is None:
                self.scene_collection.children.link(collection)
            else:
                scenario_collection.children.link(collection)
        collection.hide_render = True
        with utils.TagImportMover(self.tags_dir, file) as mover:
            with StructureDesignTag(path=mover.tag_path) as design:
                design_objects = design.to_blender(collection)
        
        collection.name = design_name
        collection.nwo.type = "region"
        collection.nwo.region = region_name
        
        return assign_region(design_objects)
    
    @_game_object_import
    def import_prefab(self, file, bsp_collection=None):
        imported_objects = []
        is_game_object = isinstance(file, bpy.types.Object)
        
        if is_game_object:
            game_object = file
            file = str(Path(utils.get_tags_path(), game_object.nwo.marker_game_instance_tag_name))
            
        prefab_name = Path(file).with_suffix("").name
        print(f"Importing Prefab {prefab_name}")
        donor = self.game in PREFAB_GAMES
        if donor:
            # H2 needs the Foundry wrapper reader, not the classic tag parser.
            bsp_ref = resolve_wrapper(file, self.tags_dir)
        else:
            with PrefabTag(path=file) as prefab:
                bsp_ref = prefab.bsp_path()
                if bsp_ref is None:
                    return None if is_game_object else []
        
        collection = bpy.data.collections.new(prefab_name)
        if bsp_collection is None:
            self.scene_collection.children.link(collection)
        else:
            bsp_collection.children.link(collection)
            
        # ASS and GR2 sources include the temporary sealing box. Only the
        # compiled instance definitions and placements belong to the prefab.
        gr2_objects = None
        if not donor and self.tag_bsp_import_geometry:
            gr2_objects = self.try_import_gr2_sources(
                bsp_ref, parent_collection=collection,
                default_mesh_type='_connected_geometry_mesh_type_structure', render_only=self.tag_bsp_render_only)
        if gr2_objects is not None:
            if self.tag_import_lights:
                with ScenarioStructureBspTag(path=bsp_ref) as bsp:
                    extras, _, _ = bsp.to_blend_objects(
                        collection, self.tag_bsp_render_only, import_geometry=False,
                        import_lights=self.tag_import_lights, import_havok=False)
                    gr2_objects.extend(extras)
            if self.setup_as_asset and not is_game_object:
                set_asset(Path(file).suffix)
            return collection if is_game_object else gr2_objects

        source_files = [] if donor else [
            path for path in self.import_info_sources_for_tag(bsp_ref)
            if Path(path).suffix.lower() in legacy_model_formats
        ]
        if source_files:
            objects = self.import_jms_files(source_files, 'bsp')
            bpy.data.collections.remove(collection)
            if is_game_object:
                return objects[0].users_collection[0] if objects else None
            return objects
            
        with ScenarioStructureBspTag(path=bsp_ref) as bsp:
            bsp_objects, _, _ = bsp.to_blend_objects(
                collection, self.tag_bsp_render_only or (donor and is_game_object),
                import_geometry=self.tag_bsp_import_geometry or (donor and is_game_object),
                import_lights=self.tag_import_lights, import_havok=self.tag_bsp_import_havok,
                skip_structure_merge=self.tag_bsp_skip_structure_merge, for_prefab=True)
            imported_objects.extend(bsp_objects)
            meshes = {ob.data for ob in bsp_objects if ob.type == 'MESH'}
            self.emissive_meshes.update({me for me in meshes if any(p.type == 'emissive' for p in me.nwo.face_props)})

        if is_game_object:
            return collection
        else:
            if self.setup_as_asset:
                set_asset(Path(file).suffix)
            return imported_objects

    def import_polyart(self, file):
        filename = Path(file).with_suffix("").name
        print(f"Importing Polyart: {filename}")
        main_collection = bpy.data.collections.get("polyart")
        if main_collection is None:
            main_collection = bpy.data.collections.new("polyart")
            self.scene_collection.children.link(main_collection)
            
        collection = bpy.data.collections.new(f"{filename}_polyart")
        collection.nwo.type = "region"
        regions = utils.get_scene_props().regions_table
        new_region = regions.get(filename) is None
        collection.nwo.region = utils.add_region(filename)
        main_collection.children.link(collection)
        
        with utils.TagImportMover(self.tags_dir, file) as mover:
            with PolyArtTag(path=mover.tag_path) as polyart:
                objects = polyart.to_blender(collection)
            if self.setup_as_asset:
                set_asset('.polyart_asset')
                region = regions.get(collection.nwo.region)
                if new_region and region is not None:
                    region.template_polyart_asset = mover.tag_path
                    from ..tags.imported_templates import remember_templates
                    remember_templates(region, utils.get_project(), self.tags_dir,
                                       {".polyart_asset": mover.tag_path})
            return objects
    
    def import_particle_model(self, file):
        filename = Path(file).with_suffix("").name
        print(f"Importing Particle Model: {filename}")
        with utils.TagImportMover(self.tags_dir, file) as mover:
            particle_model_objects = self.try_import_gr2_sources(file)
            if particle_model_objects is None:
                source_files = [
                    path for path in self.import_info_sources_for_tag(file)
                    if Path(path).suffix.lower() in legacy_model_formats
                ]
                if source_files:
                    particle_model_objects = self.import_jms_files(source_files, 'model')
                else:
                    collection = bpy.data.collections.new(f"{filename}_particle")
                    self.scene_collection.children.link(collection)
                    with ParticleModelTag(path=mover.tag_path) as particle_model:
                        particle_model_objects = particle_model.to_blend_objects(collection, filename)
            if self.game in {'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'}:
                from ..particle_variants import register_variants
                register_variants(utils.get_scene_props(), particle_model_objects)
            if self.setup_as_asset:
                set_asset('.particle_model', tag_paths={'.particle_model': mover.tag_path})

        return particle_model_objects
    
    def refresh_decorator_preview_bitmap(self, path):
        with read_only_tags(), DecoratorSetTag(path=path) as decorator:
            decorator.refresh_preview_bitmap(self._refreshed_decorator_bitmaps)

    @_game_object_import
    def import_decorator_set(self, file, build_materials, extract_bitmaps, single_type=None, lod=0, only_single_type=False, sprite_index=None):
        print("Importing Decorator Set")
        
        is_game_object = isinstance(file, bpy.types.Object)
        is_cloud = is_game_object and utils.is_decorator_cloud(file)
        decorator_objects = []
        
        if is_game_object:
            game_object = file
            tag_path = game_object.nwo.marker_game_instance_tag_name
            file = str(Path(utils.get_tags_path(), tag_path))
            if only_single_type is not None:
                global last_used_decorator_type
                last_used_decorator_type = single_type

        halo2_asset = self.game == 'halo2' and self.setup_as_asset and not is_game_object
        legacy_asset = self.game in {'halo2', 'halo3', 'halo3odst'} and self.setup_as_asset and not is_game_object
        source_objects = self.try_import_gr2_sources(file) if not legacy_asset and not only_single_type and not single_type and lod == 0 else None
        if source_objects is None and not legacy_asset and not is_cloud:
            source_files = [path for path in self.import_info_sources_for_tag(file)
                            if Path(path).suffix.lower() in legacy_model_formats]
            if source_files:
                source_objects = self.import_jms_files(source_files, 'model')
        if source_objects is not None:
            if is_game_object:
                return source_objects[0].users_collection[0] if source_objects else None
            if self.setup_as_asset:
                with utils.TagImportMover(self.tags_dir, file) as mover:
                    set_asset('.decorator_set', tag_paths={'.decorator_set': mover.tag_path})
            return source_objects
            
        collection = bpy.data.collections.new(str(Path(file).with_suffix("").name))
        self.scene_collection.children.link(collection)
        with utils.TagImportMover(self.tags_dir, file) as mover:
            with DecoratorSetTag(path=mover.tag_path) as decorator:
                if is_cloud and single_type:
                    type_name = single_type.strip().casefold()
                    matching_type = next((item for item in decorator.get_decorator_types()
                                          if item.decorator_type_name.casefold() == type_name), None)
                    if matching_type is None:
                        raise ValueError(f'Decorator type "{single_type}" is not in {tag_path}')
                    single_type = matching_type.decorator_type_name
                if self.game == 'reach' and build_materials and extract_bitmaps:
                    decorator.refresh_preview_bitmap(self._refreshed_decorator_bitmaps)
                    extract_bitmaps = False
                decorator_objects = decorator.to_blender(collection, build_materials, extract_bitmaps, single_type, lod, only_single_type, sprite_index=sprite_index, as_asset=halo2_asset)
            if self.setup_as_asset and not is_game_object:
                set_asset('.decorator_set', tag_paths={'.decorator_set': mover.tag_path})

        if is_game_object:
            return collection
        return decorator_objects
    
    def import_cinematic_graph_skeleton(self, graph_path, armature):
        """Recover animation-only actors even when the cinematic has a null object reference."""
        from mathutils import Quaternion
        with AnimationGraphTag(path=graph_path) as graph:
            nodes = graph.nodes()
            defaults = {record.name: record for record in graph.additional_nodes()}
            world_defaults = graph.game == 'halo2a'
        utils.set_active_object(armature)
        bpy.ops.object.mode_set(mode='EDIT')
        try:
            bones = []
            for index, record in enumerate(nodes):
                bone = armature.data.edit_bones.new(record.name)
                bone.length = 5 * import_transform.scale_factor()
                value = defaults.get(record.name)
                local = Matrix.Identity(4) if value is None else Matrix.LocRotScale(
                    Vector(value.translation) * 100,
                    Quaternion((value.rotation[3], *value.rotation[:3])), Vector.Fill(3, value.scale))
                matrix = import_transform.armature_bone_matrix(local, root=world_defaults or record.parent_index < 0)
                if record.parent_index >= 0:
                    bone.parent = bones[record.parent_index]
                    if not world_defaults or value is None:
                        matrix = bone.parent.matrix @ matrix
                bone.matrix = matrix
                bones.append(bone)
        finally:
            bpy.ops.object.mode_set(mode='OBJECT')

    def import_cinematic(self, file, film_aperture: float, *, zone_set='', setup_as_asset=None):
        if setup_as_asset is None:
            setup_as_asset = self.setup_as_asset
        self.for_cinematic = True
        self.tag_bsp_render_only = True
        self.tag_collision = False
        self.tag_physics = False
        filename = Path(file).with_suffix("").name
        utils.print_section(f"Importing Cinematic: {filename}")
        with utils.TagImportMover(self.tags_dir, file) as mover:
            with NativeCinematicTag(path=mover.tag_path) as cinematic:
                scene_datas, scenario_path, zone_set = cinematic.to_blender(film_aperture, self.tag_cinematic_import_scenario, specific_scene=self.tag_cinematic_scene, zone_set=zone_set)
                self.cinematic_bsp_mask = cinematic.scenario_bsp_mask
                
        if setup_as_asset:
            from ..cinematic_setup import remove_unused_cinematic_placeholder
            remove_unused_cinematic_placeholder(
                utils.get_scene_props(), {data.blender_scene for data in scene_datas})
            set_asset(Path(file).suffix)
            from ..tags.imported_templates import remember_templates
            remember_templates(utils.get_scene_props(), utils.get_project(), self.tags_dir,
                               {".cinematic": utils.relative_path(file)})

        return scene_datas, scenario_path, zone_set
        
    # Bitmap Import
    def extract_bitmaps(self, bitmap_files, image_format):
        print("\nExtracting Bitmaps")
        print(
            "-----------------------------------------------------------------------\n"
        )
        extracted_bitmaps = {}
        job = "Progress"
        bitmap_count = len(bitmap_files)
        for idx, fp in enumerate(bitmap_files):
            utils.update_progress(job, idx / bitmap_count)
            # bitmap_name = utils.dot_partition(os.path.basename(fp))
            # if 'lp_array' in bitmap_name or 'global_render_texture' in bitmap_name: continue
            with utils.TagImportMover(self.tags_dir, fp) as mover:
                info = bitmap_to_image(mover.tag_path, True)
                if info.image:
                    extracted_bitmaps[info.image_path] = info.for_normal
        utils.update_progress(job, 1)
        print(f"\nExtracted {len(extracted_bitmaps)} bitmaps")
        
        return extracted_bitmaps
    
    def load_bitmaps(self, image_paths, fake_user):
        print("\nLoading Bitmaps")
        print(
            "-----------------------------------------------------------------------\n"
        )
        images = []
        job = "Progress"
        image_paths_count = len(image_paths)
        for idx, (path, is_non_color) in enumerate(image_paths.items()):
            utils.update_progress(job, idx / image_paths_count)
            if Path(path).exists():
                image = bpy.data.images.load(filepath=path, check_existing=True)
                images.append(image)
                image.use_fake_user = fake_user
                image.nwo.filepath = utils.relative_path(path)
                if is_non_color:
                    set_bitmap_color_space(image, DATA)
                else:
                    image.alpha_mode = 'CHANNEL_PACKED'
            else:
                utils.print_warning(f"Failed to extract bitmap: {path}")
            
        utils.update_progress(job, 1)
        
        return images


# JMS/ASS importer
######################################################################

    def import_wrl_files(self, wrl_files):
        from ..legacy.wrl import import_errors

        rotation = utils.blender_halo_rotation_diff(self.scene_nwo.forward_direction)
        scale = 1 / import_transform.scale_factor(self.scene_nwo)
        for path in wrl_files:
            import_errors(Path(path), self.context.scene, rotation, scale)

    def import_jms_files(self, jms_files, legacy_type, *, tag_armature=None,
                         parent_collection=None, geometry_only=False, allowed_region_permutations=(), shader_paths=None,
                         render_only=False, validate_tag_bones=False, game_object_paths=(),
                         model_instance_scopes=None, allowed_instance_names=None, add_biped_controller=None,
                         fog_planes=()):
        """Import JMS and ASS natively, with conversion inside each adapter."""
        from ..legacy.jms_importer import JMSImporter, import_jms
        from ..legacy.ass_importer import ASSImporter, import_ass
        objects = []
        prepared = []
        for path in reversed(jms_files):
            reader = import_ass if Path(path).suffix.lower() == '.ass' else import_jms
            reference_options = dict(game_object_paths=game_object_paths,
                                     model_instance_scopes=model_instance_scopes,
                                     allowed_instance_names=allowed_instance_names,
                                     fog_planes=fog_planes) if reader is import_ass else {}
            import_info_kind = self.import_info_source_kinds.get(os.path.normcase(os.path.abspath(path)), '')
            if validate_tag_bones and tag_armature is not None:
                adapter = ASSImporter if Path(path).suffix.lower() == '.ass' else JMSImporter
                source = adapter(self, path, legacy_type, tag_armature=tag_armature,
                    parent_collection=parent_collection, geometry_only=geometry_only,
                    allowed_region_permutations=allowed_region_permutations, shader_paths=shader_paths,
                    import_info_kind=import_info_kind, render_only=render_only or self.for_cinematic, **reference_options)
                source.node_matrices()
                source.build_armature()
                prepared.append(source)
            elif tag_armature is not None:
                objects.extend(reader(self, path, legacy_type,
                                      tag_armature=tag_armature,
                                      parent_collection=parent_collection,
                                      geometry_only=geometry_only,
                                      allowed_region_permutations=allowed_region_permutations, shader_paths=shader_paths,
                                      import_info_kind=import_info_kind, render_only=render_only or self.for_cinematic, **reference_options))
            else:
                add_controller = (self.should_add_biped_controller(path) if add_biped_controller is None
                                  else add_biped_controller)
                objects.extend(reader(self, path, legacy_type, parent_collection=parent_collection,
                                      allowed_region_permutations=allowed_region_permutations, shader_paths=shader_paths,
                                      import_info_kind=import_info_kind, render_only=render_only or self.for_cinematic,
                                      add_biped_controller=add_controller, **reference_options))
        for source in prepared:
            objects.extend(source.build())
        self.emissive_meshes.update(ob.data for ob in objects if ob.type == 'MESH'
                                    and any(prop.type == 'emissive' for prop in ob.data.nwo.face_props))
        return objects


    def set_poop_policies(self, ob, *, fade_name=None):
        # ASS geometry copies share a template object. Instance policy must
        # come from this name, rather than inherited flags on the first copy.
        for name in ('poop_lighting', 'poop_pathfinding', 'poop_render_only', 'poop_chops_portals',
                     'poop_does_not_block_aoe', 'poop_excluded_from_lightprobe', 'poop_decal_spacing'):
            ob.nwo.property_unset(name)
        if self.game in {'halo3', 'halo3odst'}:
            from ..legacy.instance_fade import instance_pixel_fade
            ob.nwo.poop_fade_pixels_start, ob.nwo.poop_fade_pixels_end = instance_pixel_fade(
                ob.name if fade_name is None else fade_name)
            # Unmarked instances let Tool choose, which can vary by geometry.
            # Keep that editable choice instead of forcing a lighting policy.
            ob.nwo.poop_lighting = 'automatic'
        for char in ob.name[1:]:
            match char:
                case '+':
                    ob.nwo.poop_pathfinding = 'static'
                case '-':
                    ob.nwo.poop_pathfinding = 'none'
                case '?':
                    ob.nwo.poop_lighting = 'per_vertex'
                case '!':
                    ob.nwo.poop_lighting = 'per_pixel'
                case '>':
                    ob.nwo.poop_lighting = 'single_probe'
                case '*':
                    ob.nwo.poop_render_only = True
                case '&':
                    ob.nwo.poop_chops_portals = True
                case '^':
                    ob.nwo.poop_does_not_block_aoe = True
                case '<':
                    ob.nwo.poop_excluded_from_lightprobe = True
                case '|':
                    ob.nwo.poop_decal_spacing = True
                case _:
                    return


    def mesh_and_material(self, mesh_type, is_model):
        material = ""
        match mesh_type:
            case "collision":
                if is_model:
                    mesh_type = "_connected_geometry_mesh_type_collision"
                    material = "Collision"
                else:
                    mesh_type = "_connected_geometry_mesh_type_structure"
            case "physics":
                mesh_type = "_connected_geometry_mesh_type_physics"
                material = "Physics"
            case "default":
                if is_model:
                    mesh_type = "_connected_geometry_mesh_type_default"
                else:
                    mesh_type = "_connected_geometry_mesh_type_structure"
            case "io":
                mesh_type = "_connected_geometry_mesh_type_object_instance"
            case "instance":
                mesh_type = "_connected_geometry_mesh_type_default"
            case "seam":
                mesh_type = "_connected_geometry_mesh_type_seam"
                material = "Seam"
            case "portal":
                mesh_type = "_connected_geometry_mesh_type_portal"
                material = "Portal"
            case "water_surface":
                mesh_type = "_connected_geometry_mesh_type_water_surface"
            case "rain_sheet":
                mesh_type = "_connected_geometry_mesh_type_poop_vertical_rain_sheet"
                material = "RainSheet"
            case "fog":
                mesh_type = "_connected_geometry_mesh_type_planar_fog_volume"
                material = "Fog"
            case "lightmap_region":
                mesh_type = "_connected_geometry_mesh_type_lightmap_region"
                material = "LightmapRegion"
            case "soft_ceiling":
                mesh_type = "_connected_geometry_mesh_type_boundary_surface"
                material = "SoftCeiling"
            case "soft_kill":
                mesh_type = "_connected_geometry_mesh_type_boundary_surface"
                material = "SoftKill"
            case "slip_surface":
                mesh_type = "_connected_geometry_mesh_type_boundary_surface"
                material = "SlipSurface"
            case "water_physics":
                mesh_type = "_connected_geometry_mesh_type_water_surface"
                material = "WaterVolume"
            case "cookie_cutter":
                mesh_type = "_connected_geometry_mesh_type_cookie_cutter"
                material = "CookieCutter"
            case "rain_blocker":
                mesh_type = "_connected_geometry_mesh_type_poop_rain_blocker"
                material = "RainBlocker"
            case "weather_polyhedron":
                mesh_type = "_connected_geometry_mesh_type_weather_polyhedron"
                material = "+weather"
            case "decorator":
                mesh_type = "_connected_geometry_mesh_type_decorator"
                
        return mesh_type, material
            

# Legacy Animation importer
######################################################################
    def import_jma_files(self, jma_files, arm, *, add_biped_controller=None):
        """Imports all legacy animation files supplied"""
        if not jma_files:
            return []
        self.actions = []
        self.objects = []
        if jma_files:
            muted_armature_deforms = utils.mute_armature_mods()
            print("Importing Animations")
            print(
                "-----------------------------------------------------------------------\n"
            )
            try:
                for bone in arm.pose.bones:
                    bone.matrix_basis = IDENTITY_MATRIX
                self.context.view_layer.update()
                first_person, owner = animation_controller_context(self.scene_nwo, arm)
                for path in jma_files:
                    add_controller = (self.should_add_biped_controller(path, first_person=first_person, source_object=owner)
                                      if add_biped_controller is None else add_biped_controller)
                    self.import_legacy_animation(path, arm, add_biped_controller=add_controller)
            finally:
                utils.unmute_armature_mods(muted_armature_deforms)
                
            if self.scene_nwo.asset_type in {'model', 'animation'}:
                self.scene_nwo.active_animation_index = len(self.scene_nwo.animations) - 1

            self.register_control_rig_actions(arm, self.actions)
            return self.actions
            
    def import_legacy_animation(self, path, arm, *, add_biped_controller):
        path = Path(path)
        # existing_animations = bpy.data.actions[:]
        extension = path.suffix.strip('.')
        anim_name = path.with_suffix("").name
        if self.convert_animations:
            anim_name = convert_animation_name_for_project(
                anim_name, 'halo1', self.target_game)
        print(f"--- {anim_name}")
        jma = JMA()
        jma.from_file(path)
        action = jma.to_armature_action(
            arm, add_biped_controller=add_biped_controller if self.game in LEGACY_GAMES else None)
        if action is not None:
            action.name = anim_name
            self.actions.append(action)
            animation = self.scene_nwo.animations.add()
            animation.name = anim_name
            # action.use_fake_user = True
            action.use_frame_range = True
            animation.frame_start = 1
            animation.frame_end = jma.frame_count
            track = animation.action_tracks.add()
            track.object = arm
            track.action = action
            match extension.lower():
                case 'jmm':
                    set_animation_enum(animation, 'animation_type', 'base')
                    set_animation_enum(animation, 'animation_movement_data', 'none')
                case 'jma':
                    set_animation_enum(animation, 'animation_type', 'base')
                    set_animation_enum(animation, 'animation_movement_data', 'xy')
                case 'jmt':
                    set_animation_enum(animation, 'animation_type', 'base')
                    set_animation_enum(animation, 'animation_movement_data', 'xyyaw')
                case 'jmz':
                    set_animation_enum(animation, 'animation_type', 'base')
                    set_animation_enum(animation, 'animation_movement_data', 'xyzyaw')
                case 'jmv':
                    set_animation_enum(animation, 'animation_type', 'base')
                    set_animation_enum(animation, 'animation_movement_data', 'full')
                case 'jmw':
                    set_animation_enum(animation, 'animation_type', 'world')
                case 'jmo':
                    set_animation_enum(animation, 'animation_type', 'overlay')
                    # animation.animation_is_pose = any(hint in anim_name.lower() for hint in pose_hints)
                    # if animation.animation_is_pose:
                    #     pass
                case 'jmr':
                    set_animation_enum(animation, 'animation_type', 'replacement')
                case 'jmrx':
                    set_animation_enum(animation, 'animation_type', 'replacement')
                    set_animation_enum(animation, 'animation_space', 'local')
                        
def is_first_person_path(path):
    if not path:
        return False
    path = Path(path)
    for part in (*path.parent.parts, path.stem):
        name = re.sub(r'[- :]', '_', part.casefold())
        if (name in {'fp', 'first_person'} or name.startswith(('fp_', 'first_person_'))
                or name.endswith(('_fp', '_first_person'))):
            return True
    return False


def default_biped_controller_for_import(file, *, first_person=False, source_object=None):
    path = Path(file)
    owner = Path(source_object or path)
    if first_person or owner.suffix.lower() in UNIT_TAG_EXTENSIONS:
        return True
    if path.suffix.lower() in OBJECT_TAG_EXTS:
        return False
    if is_first_person_path(path) or any(owner.with_suffix(ext).is_file() for ext in UNIT_TAG_EXTENSIONS):
        return True
    if path.suffix.lower() in {'.model_animations', '.model_animation_graph'}:
        with read_only_tags(), AnimationGraphTag(path=path, raise_on_error=False, hide_prints=True) as graph:
            if graph.valid:
                names = graph.animation_names()
                return bool(names) and all(is_first_person_path(name) for name in names)
    return False


def animation_controller_context(scene_nwo, armature):
    first_person = scene_nwo.asset_type == 'animation' and scene_nwo.asset_animation_type == 'first_person'
    if armature is None:
        return first_person, None
    render = armature.nwo.node_order_source
    owner = armature.get('foundry_source_object_tag') or (Path(utils.get_tags_path(), render) if render else None)
    return first_person or is_first_person_path(render), owner


class NWO_OT_ImportFromDrop(bpy.types.Operator):
    bl_idname = "nwo.import_from_drop"
    bl_label = "Foundry Importer"
    bl_description = "Imports from drag n drop"
    bl_options = {'REGISTER', 'UNDO'}
    
    directory: bpy.props.StringProperty(subtype='DIR_PATH', options={'SKIP_SAVE', 'HIDDEN'})
    files: bpy.props.CollectionProperty(type=bpy.types.OperatorFileListElement, options={'SKIP_SAVE', 'HIDDEN'})
    
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    scope: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    from_file_browser: bpy.props.BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})
    from_asset_wizard: bpy.props.BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})
    source_tags_directory: bpy.props.StringProperty(
        name='Source Tags Folder', subtype='DIR_PATH', options={'SKIP_SAVE'},
        description='Optional root for an unregistered tag set with a custom folder name')
    source_data_directory: bpy.props.StringProperty(
        name='Source Data Folder', subtype='DIR_PATH', options={'SKIP_SAVE'},
        description='Optional companion data folder for bitmap extraction and source assets')
    source_project_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    import_template: bpy.props.EnumProperty(
        name="Template",
        description="Preset for common import goals",
        items=IMPORT_TEMPLATE_ITEMS,
        options={'SKIP_SAVE'},
        default=IMPORT_TEMPLATE_DEFAULT,
        update=import_template_update,
    )
    # filename: bpy.props.StringProperty(options={'SKIP_SAVE'})
    # filter_glob: bpy.props.StringProperty(
    #     default=".jms;.ass;.bitmap;.model;.render_model;.scenario;.scenario_structure_bsp;.jmm;.jma;.jmt;.jmz;.jmv;.jmw;.jmo;.jmr;.jmrx;.camera_track;.particle_model;.scenery;.biped;.model_animation_graph",
    #     options={"HIDDEN"},
    # )
    
    # find_shader_paths: bpy.props.BoolProperty(
    #     name="Find Shader Paths",
    #     description="Searches the tags folder after import and tries to find shader/material tags which match the name of importer materials",
    #     default=True,
    # )
    use_mips: bpy.props.BoolProperty(
        name="Use MIPs",
        description="Use authored bitmap MIP levels for material previews. Disable to use only the original texture samples",
        default=True,
    )

    build_blender_materials: bpy.props.BoolProperty(
        name="Generate Materials",
        description="Builds Blender material nodes for materials based off their shader/material tags (if found)",
        default=True,
    )

    build_materials_for_project: bpy.props.BoolProperty(
        name="Build Materials for Current Project",
        description="Convert materials to the current project's game. Unsupported effects use an approximate surface",
        default=False,
    )
    
    import_images_to_blender: bpy.props.BoolProperty(
        name="Import to Blend",
        description="Imports images into the blender after extracting bitmaps from the game",
        default=True,
    )
    images_fake_user: bpy.props.BoolProperty(
        name="Set Fake User",
        description="Sets the fake user property on imported images",
        default=True,
    )
    extracted_bitmap_format: bpy.props.EnumProperty(
        name="Image Format",
        description="Sets format to save the extracted bitmap as",
        items=[
            ("tiff", "TIFF", ""),
            ("png", "PNG", ""),
            ("jped", "JPEG", ""),
            ("bmp", "BMP", ""),
        ]
    )
    
    camera_track_animation_scale: bpy.props.FloatProperty(
        name='Animation Scale',
        default=1,
        min=1,
    )

    import_reference_camera_tracks: bpy.props.BoolProperty(
        name="Import Reference Camera Tracks",
        description="Import the camera tracks referenced by the unit and its seats as Blender cameras",
        options={'SKIP_SAVE'},
    )
    
    reuse_armature: bpy.props.BoolProperty(
        name="Reuse Scene Armature",
        description="Will reuse the main blend scene armature for this model instead of importing a new one",
        default=False,
    )
    align_reach_fp_arms: bpy.props.BoolProperty(
        name="Align FP Arms for Animation",
        description="Aligns the Reach first-person arm skeleton and meshes for animation authoring. "
                    "Leave off when preparing the arms for reimport into Reach to preserve the original rest pose",
        default=False,
        options={'SKIP_SAVE'},
    )
    tag_render: bpy.props.BoolProperty(
        name="Import Render Geometry",
        default=True,
    )
    render_lod: bpy.props.EnumProperty(
        name="LOD",
        description="Level of detail to import from Halo 1 or Halo 2 models",
        items=render_lod_items,
        default=0,
        options={'SKIP_SAVE'},
    )
    tag_markers: bpy.props.BoolProperty(
        name="Import Markers",
        default=True,
    )
    tag_collision: bpy.props.BoolProperty(
        name="Import Collision",
        default=False,
    )
    tag_physics: bpy.props.BoolProperty(
        name="Import Physics",
        default=False,
    )
    tag_animation: bpy.props.BoolProperty(
        name="Import Animation Graph",
        description="Imports animations, renames, and animation events. This importer is work in progress and additional functionaility is still to be added",
        options={'SKIP_SAVE'},
        default=False,
    )
    
    def items_tag_variant(self, context):
        var_match = False
        if utils.get_scene_props().asset_type in {"cinematic", "scenario"}:
            items = []
        else:
            items = [("all_variants", "All Variants", "Includes the full model geometry")]
        for var in variant_items:
            if var == last_used_variant:
                var_match = True
            else:
                items.append((var, var, ""))
                
        if var_match:
            items.insert(0, (last_used_variant, last_used_variant, ""))
            
        if not items:
            return [("all_variants", "All Variants", "Includes the full model geometry")]
            
        return items

    def items_tag_permutation(self, context):
        return [("all_permutations", "All Permutations", "Import every model permutation"), *(
            (permutation, permutation, "") for permutation in permutation_items
        )]
    
    def items_decorator_type(self, context):
        dec_match = False
        if utils.get_scene_props().asset_type in {"cinematic", "scenario"}:
            items = []
        else:
            items = [("all_types", "All Types", "Includes the full model geometry")]
        for dec in decorator_type_items:
            if dec.decorator_type_name == last_used_decorator_type:
                dec_match = True
            else:
                items.append((dec.decorator_type_name, dec.decorator_type_name, ""))
                
        if dec_match:
            items.insert(0, (last_used_decorator_type, last_used_decorator_type, ""))
            
        if not items:
            return [("all_types", "All Types", "Includes the full model geometry")]
            
        return items
    
    def items_sky(self, context):
        items = [("none", "None", "")]
        for sky in sky_items:
            items.append((sky, Path(sky).with_suffix("").name, ""))
            
        return items
    
    def items_cinematic_scene(self, context):
        items = [("all", "All", "")]
        for cin_scene in cinematic_scene_items:
            items.append((cin_scene, Path(cin_scene).with_suffix("").name, ""))
            
        return items
        
    
    tag_variant: bpy.props.EnumProperty(
        name="Variant",
        options={'SKIP_SAVE'},
        description="Model variant to import, or all",
        items=items_tag_variant,
    )

    use_mcc_customization: bpy.props.BoolProperty(
        name="Use MCC Customisation", default=False, options={'SKIP_SAVE'},
        description="Override the variant with this game's armour and colours from the most recently saved MCC profile",
    )

    tag_permutation: bpy.props.EnumProperty(
        name="Permutation",
        options={'SKIP_SAVE'},
        description="Halo 1 model permutation to import, or all",
        items=items_tag_permutation,
    )
    
    setup_as_asset: bpy.props.BoolProperty(
        name="Setup as Asset",
        default=False,
        description="Updates the scene asset settings so that this object can be immediately reimported into the game"
    )

    force_no_setup_as_asset: bpy.props.BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    
    def items_tag_bsp(self, context):
        return bsp_items or [("all_bsps", "All BSPs", "Import all scenario BSPs")]

    tag_bsp: bpy.props.EnumProperty(
        name="BSP",
        options={'SKIP_SAVE'},
        description="Select the Halo 1 or Halo 2 BSP to import",
        items=items_tag_bsp,
    )

    def items_tag_zone_set(self, context):
        if Path(self.filepath).suffix.lower() == '.cinematic':
            items = [("automatic_zone_set", "Automatic", "Use the zone set inferred for each cinematic")]
        else:
            items = [("all_zone_sets", "All Zone Sets", "All scenario bsps will be imported")]
        for zs, bsps in zone_set_items.items():
            bsps_str = "\n".join(bsps)
            items.append((zs, zs, f"Includes BSPs:\n{bsps_str}"))
            
        return items
    
    tag_zone_set: bpy.props.EnumProperty(
        name="Zone Set",
        options={'SKIP_SAVE'},
        description="Limits the bsps to import to those present in the specified zoneset",
        items=items_tag_zone_set,
    )
    
    tag_bsp_render_only: bpy.props.BoolProperty(
        name="Render Geometry Only",
        description="Skips importing bsp data like collision and portals. Use this if you aren't importing the BSP back into the game",
    )
    
    tag_bsp_import_geometry: bpy.props.BoolProperty(
        name="Import BSP Geometry",
        description="Imports the all geometry data within bsp tags",
        default=True,
    )

    tag_bsp_skip_structure_merge: bpy.props.BoolProperty(
        name="Skip Structure Merge",
        description="Keeps imported BSP clusters as separate objects instead of joining them into one structure mesh",
        default=False,
    )

    tag_bsp_merge_render_collision: bpy.props.BoolProperty(
        name="Merge Render and Collision",
        description="Reconstructs shared render and collision surfaces for Halo 1 BSPs. Disable to keep the original geometry separate, with its lighting and surface data",
        default=True,
    )
    
    tag_import_design: bpy.props.BoolProperty(
        name="Import Structure Design",
        description="Imports geometry from scenario structure design tags. Ignored if render only is set",
        default=True,
    )
    
    tag_sky: bpy.props.EnumProperty(
        name="Sky",
        description="Select the sky to import with this scenario",
        items=items_sky
    )
    
    tag_cinematic_import_scenario: bpy.props.BoolProperty(
        name="Import Scenario",
        default=True,
    )
    
    tag_cinematic_import_actors: bpy.props.BoolProperty(
        name="Import Actors",
        default=True,
    )
    
    tag_cinematic_scene: bpy.props.EnumProperty(
        name="Scene",
        options={'SKIP_SAVE'},
        description="Select a specific cinematic scene to import, or all (default)",
        items=items_cinematic_scene,
    )
    
    tag_scenario_import_ai_points: bpy.props.BoolProperty(
        name="Import AI Spawn References", default=False,
        description="Import AI starting points and formation anchors into their native squad/group hierarchy; reference import only",
    )

    tag_scenario_import_markers: bpy.props.BoolProperty(
        name="Import Metadata", default=False,
        description="Import scenario Player Starting points, Cutscene Camera Points, Cutscene Flags, and Airprobes",
    )

    tag_scenario_import_objects: bpy.props.BoolProperty(
        name="Import Objects",
        description="Imports scenario objects with editable scenario placement settings",
        default=False,
    )
    
    tag_scenario_import_decals: bpy.props.BoolProperty(
        name="Import Decals",
        description="Imports scenario decal placements and previews",
        default=False,
    )
    
    tag_scenario_import_decorators: bpy.props.BoolProperty(
        name="Import Decorators",
        description="Imports scenario decorators. These won't export by default unless you enable the option in the asset editor panel to control decorators from Blender",
        default=False,
    )
    
    decorator_single_lod: bpy.props.BoolProperty(
        name="Only single LOD",
        description="Import only a single level of detail for this decorator"
    )
    
    decorator_lod: bpy.props.EnumProperty(
        name="Decorator LOD",
        description="Level of detail for imported decorators",
        items=[
            ("1", "Highest", ""),
            ("2", "Medium", ""),
            ("3", "Low", ""),
            ("4", "Lowest", ""),
        ]
    )
    
    decorator_type: bpy.props.EnumProperty(
        name="Decorator Type",
        options={'SKIP_SAVE'},
        description="Decorator Type to import, or all",
        items=items_decorator_type,
    )
    
    tag_import_lights: bpy.props.BoolProperty(
        name="Import Lights",
        description="Imports the all lights found in scenario_structure_lighting_info tags",
        default=True,
    )

    tag_import_sh_lighting: bpy.props.BoolProperty(
        name="Import SH Lighting",
        description="Imports cinematic spherical harmonic and diffuse probe lighting. Does not affect dynamic or analytical lights",
        default=True,
    )
    
    tag_animation_filter: bpy.props.StringProperty(
        name="Animation Filter",
        description="Filter for the animations to import. Animation names that do not contain the specified string will be skipped"
    )
    
    tag_state: bpy.props.EnumProperty(
        name="Model State",
        description="The damage state to import. Only valid when a variant is set",
        default=1,
        items=state_items,
    )
    
    tag_model_override_type: bpy.props.EnumProperty(
        name="Model Override",
        description="The render model type to read from the model override block",
        items=[
            ('none', "None", ""),
            ('campaign', "Campaign", ""),
            ('multiplayer', "Multiplayer", ""),
            ('firefight', "Firefight", ""),
            ('mainmenu', "Main Menu", ""),
        ]
    )
    
    tag_import_attachments: bpy.props.BoolProperty(
        name="Attachments",
        description="Import object tag attachments. Currently supports lights and cheap lights"
    )
    
    graph_import_as_camera: bpy.props.BoolProperty(
        name="Import as Camera",
        description="Animate a camera from the root bone of each imported animation",
        options={'SKIP_SAVE'},
    )
    graph_import_animations: bpy.props.BoolProperty(
        name="Import Animations",
        default=True,
        description="Imports animations from the graph"
    )
    graph_bake_to_control_rig: bpy.props.BoolProperty(
        name="Bake to Control Rig",
        default=True,
        description="Bakes imported animations to an existing or newly built control rig",
    )
    graph_scale_animations_to_skeleton: bpy.props.BoolProperty(
        name="Root Translation / Scale Only",
        default=False,
        description="Applies translation and scale to root/pedestal bones and their direct children; tagged animations always use this, and the option applies it globally with idle-based foot height correction"
    )
    graph_import_pca_data: bpy.props.BoolProperty(
        name="Import PCA Data",
        description="Imports animations with their PCA (face animation) data",
        default=True,
    )
    graph_generate_renames: bpy.props.BoolProperty(
        name="Generate Renames and Copies",
        default=True,
        description="Reads graph paths to add complete hierarchy copies and individual animation renames"
    )
    graph_import_events: bpy.props.BoolProperty(
        name="Import Animation Events",
        default=True,
        description="Imports frame events from the graph tag and frame event list"
    )
    graph_import_ik_chains: bpy.props.BoolProperty(
        name="Import IK Chains",
        default=True,
        description="Sets up the IK chains graph tag block in blender"
    )
    
    import_fp_arms: bpy.props.EnumProperty(
        name="FP Arms",
        description="Imports the First person arms along with the weapon and joins the skeletons",
        items=fp_arms_items,
        default=0,
    )
    
    legacy_type: bpy.props.EnumProperty(
        name="JMS/ASS Type",
        description="Whether the importer should try to import a JMS/ASS file as a model, or bsp. Auto will determine this based on current asset type and contents of the JMS/ASS file",
        items=[
            ("auto", "Auto", ""),
            ("model", "Model", ""),
            ("bsp", "BSP", ""),
        ]
    )
    
    always_extract_bitmaps: bpy.props.BoolProperty(
        name="Always Extract Bitmaps",
        description="By default existing tiff files will be used for shaders. Checking this option means the bitmaps will always be re-extracted regardless if they exist or not",
        options=set(),
    )
    
    import_variant_children: bpy.props.BoolProperty(
        name="Import Child Objects",
        description="Imports the child objects associated with this model variant",
        default=True,
        options={'SKIP_SAVE'},
    )
    
    import_biped_weapon: bpy.props.BoolProperty(
        name="Import Biped Weapons",
        description="Imports all the biped's weapons if it has any",
    )

    attach_selected_biped_to_vehicle: bpy.props.BoolProperty(
        name="Attach Selected Biped",
        description="Constrain the selected armature to a vehicle seat and position the vehicle to preserve the biped's current transform",
        default=True,
    )

    vehicle_seat: bpy.props.EnumProperty(
        name="Seat",
        description="Vehicle seat whose marker the selected biped follows",
        items=vehicle_seat_items,
    )

    attach_weapon_to_selected_armature: bpy.props.BoolProperty(
        name="Attach to Selected Biped",
        description="Attach imported weapons to the selected armature using its original object tag",
        default=True,
    )

    weapon_secondary: bpy.props.BoolProperty(
        name="Secondary Weapon",
        description="Stow the weapon on the biped using the weapon tag's unit stow anchor (unsupported in Halo 1)",
        default=False,
    )

    biped_weapon_source: bpy.props.EnumProperty(
        name="Biped Weapon",
        description="Weapon source to import when importing biped weapons",
        items=biped_weapon_source_items,
    )
    
    legacy_okay : bpy.props.BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    
    place_at_mouse : bpy.props.BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    
    convert_to_instance: bpy.props.BoolProperty(
        name="Convert to Instance Geometry",
        description="Converts a model to instanced geometry",
    )
    
    import_as_instanced_collection: bpy.props.BoolProperty(
        name="Import as Game Marker",
        description="Imports the object as a game marker with an instanced collection",
        default=True
    )
    
    from_vert_normals: bpy.props.BoolProperty(
        name="Store Model Vertex Normals",
        description="Stores a models vertex normals so that it can be reimported in game with the exact same vertex order. This is done automatically for PCA meshes, this option just applies the same to everything. Any edits to meshes with this setting will probably break normals on export"
    )
    
    mouse_x : bpy.props.FloatProperty(options={"HIDDEN", "SKIP_SAVE"})
    mouse_y : bpy.props.FloatProperty(options={"HIDDEN", "SKIP_SAVE"})
    
    generate_frames: bpy.props.BoolProperty(
        name="Generate Missing Frames",
        description="Generates frames where possible for JMA imported animations. This is needed because base animations are missing a final frame, and replacement animations their first frame, which would have been present in their source file. If the missing frames have already been corrected, disable this option",
    )
    
    build_control_rig: bpy.props.BoolProperty(
        name="Build Control Rig",
        description="Builds an FK and IK control rig for imported models",
        default=False,
    )

    convert_animations: bpy.props.BoolProperty(
        name="Convert Animations for Project",
        description="Convert animation names, turn poses, aim/look overlays, and Halo 4 / H2AMP locomote composites to the current project game",
        default=True,
    )

    use_import_info: bpy.props.BoolProperty(
        name="Use Import Info",
        description="Uses embedded JMS, ASS, JMA, or Reach+ GR2 source data when available; falls back to compiled tag data if a source cannot be imported",
        default=True,
    )

    gr2_convert_scale: bpy.props.BoolProperty(
        name="Convert GR2 Scale",
        description="Convert GR2 source units and apply Foundry's scene scale multiplier. Disable to preserve original source dimensions without either scale conversion. Axis conversion is always applied",
        default=True,
    )
    
    make_meshes_editable: bpy.props.BoolProperty(
        name="Make Meshes Editable",
        description="Merges coincident vertices and replaces custom normals with sharp and smooth edges. Shading may differ from the imported normals",
        default=True,
    )

    def _get_add_biped_controller(self, value, is_set):
        if is_set:
            return value
        return (self.biped_controller_default
                or (self.filepath.lower().endswith('.weapon') and self.import_fp_arms not in {'', 'NONE'}))

    biped_controller_default: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    add_biped_controller: bpy.props.BoolProperty(
        name=BIPED_CONTROLLER_NAME,
        description=BIPED_CONTROLLER_DESCRIPTION,
        get_transform=_get_add_biped_controller,
        options={'SKIP_SAVE'},
    )

    @classmethod
    def poll(cls, context):
        return NWO_Import.poll(context)
    
    def execute(self, context):
        controller_option = {}
        if self.properties.is_property_set("add_biped_controller"):
            controller_option["add_biped_controller"] = self.add_biped_controller
        if getattr(self, 'import_type', '') == 'source_folders':
            if not self.source_tags_directory:
                self.report({'WARNING'}, 'Choose the Source Tags Folder for these files')
                return {'CANCELLED'}
            result = bpy.ops.nwo.import_from_drop(
                'INVOKE_DEFAULT',
                filepath=self.filepath,
                directory=self.directory,
                files=[{'name': file.name} for file in self.files],
                scope=self.scope,
                source_tags_directory=self.source_tags_directory,
                source_data_directory=self.source_data_directory,
                from_file_browser=self.from_file_browser,
                **controller_option,
            )
            return {'CANCELLED'} if 'CANCELLED' in result else {'FINISHED'}

        keywords = self.as_keywords()
        keywords.pop("import_template", None)
        keywords.pop("biped_controller_default", None)
        keywords.pop("add_biped_controller", None)
        keywords.update(controller_option)
        keywords.pop("from_file_browser", None)
        if keywords.pop("from_asset_wizard", False):
            keywords["place_at_mouse"] = False
        force_no_setup_as_asset = keywords.pop("force_no_setup_as_asset", False)
        if force_no_setup_as_asset:
            keywords["setup_as_asset"] = False
        keywords['files'] = [{'name': f.name} for f in self.files]
        ensure_import_operator_enum_defaults(keywords)
        try:
            bpy.ops.nwo.foundry_import(**keywords)
        finally:
            utils.clear_external_project()
        return {'FINISHED'}
    
    def invoke(self, context, event):
        try:
            select_project_for_tag_drop(self)
            utils.set_import_context_from_filepath(
                Path(self.filepath),
                bpy.path.abspath(self.source_tags_directory) if self.source_tags_directory else None,
                bpy.path.abspath(self.source_data_directory) if self.source_data_directory else None,
                self.source_project_id or None)
        except (OSError, ValueError, RuntimeError) as error:
            utils.clear_external_project()
            if self.from_file_browser and not self.source_tags_directory and isinstance(error, ValueError):
                self.import_type = 'source_folders'
                return context.window_manager.invoke_props_dialog(self, width=IMPORT_DIALOG_WIDTH)
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}
        try:
            return self._invoke_with_source_project(context, event)
        except Exception:
            utils.clear_external_project()
            raise

    def _invoke_with_source_project(self, context, event):
        scene_nwo = utils.get_scene_props()
        global checked_asset_once
        if not self.force_no_setup_as_asset and not self.setup_as_asset and not utils.valid_nwo_asset(context) and not checked_asset_once:
            checked_asset_once = True
            self.setup_as_asset = True
        suffix = Path(self.filepath).suffix.lower()
        if suffix == '.xml' and not (Path(self.filepath).name.lower() == 'sidecar.xml' or Path(self.filepath).name.lower().endswith('.sidecar.xml')):
            self.report({'WARNING'}, 'Only asset sidecar.xml files can be imported')
            utils.clear_external_project()
            return {'CANCELLED'}
        # Scenario drops are placements, even with an armature selected or before saving the asset.
        self.place_at_mouse = (not self.from_file_browser and not self.from_asset_wizard
                               and scene_nwo.asset_type == 'scenario'
                               and (suffix == '.prefab' or suffix == '.decorator_set' or suffix in OBJECT_TAG_EXTS))
        self.has_variants = False
        self.has_permutations = False
        self.has_zone_sets = False
        self.has_reach_fp_arms = False
        self.import_type = 'sidecar' if Path(self.filepath).name.lower() == 'sidecar.xml' or Path(self.filepath).name.lower().endswith('.sidecar.xml') else Path(self.filepath).suffix[1:].lower()
        self.biped_controller_default = False
        controller_import = (
            suffix in OBJECT_TAG_EXTS or suffix in AI_TAG_EXTENSIONS or suffix in legacy_model_formats
            or suffix in legacy_animation_formats or self.import_type in {
                'model', 'render_model', 'gbxmodel', 'sky', 'model_animation_graph', 'model_animations',
                'collision_model', 'model_collision_geometry', 'physics_model', 'physics'})
        project = utils.get_project() if controller_import else None
        if project is not None and project.game in LEGACY_GAMES:
            first_person, owner = False, None
            if suffix in legacy_animation_formats or self.import_type in {'model_animation_graph', 'model_animations'}:
                first_person, owner = animation_controller_context(scene_nwo, utils.get_rig_prioritize_active(context))
            self.biped_controller_default = default_biped_controller_for_import(
                self.filepath, first_person=first_person, source_object=owner)
        if self.import_type == 'render_model':
            if project is not None:
                fp_arm_models = reach_fp_arm_render_models(project.game, project.tags_directory)
                if fp_arm_models:
                    paths = [Path(self.filepath), *(Path(self.directory, file.name) for file in self.files)]
                    self.has_reach_fp_arms = any(path.resolve() in fp_arm_models for path in paths)
        if not self.from_asset_wizard:
            set_default_import_template(self)
        if self.force_no_setup_as_asset:
            self.setup_as_asset = False
        if scene_nwo.asset_type == "cinematic":
            self.tag_bsp_render_only = True
            self.tag_collision = False
            self.tag_physics = False
            # self.tag_animation = False
            self.tag_state = "default"

        if self.from_asset_wizard:
            configure_asset_wizard_import(self)

        if self.place_at_mouse:
            self.mouse_x = event.mouse_region_x
            self.mouse_y = event.mouse_region_y

        if self.import_type in {'sidecar', 'gr2', 'polyart_asset'}:
            return context.window_manager.invoke_props_dialog(self, width=IMPORT_DIALOG_WIDTH)
            
        if self.import_type in {"jms", "ass", "jmm", "jma", "jmt", "jmz", "jmv", "jmw", "jmo", "jmr", "jmrx"}:
            self.legacy_okay = True

        if self.import_type in {"camera_track", "jms", "ass", "model", "render_model", "gbxmodel", "collision_model", "model_collision_geometry", "physics_model", "physics", "sky", "scenario", "scenario_structure_bsp", "model_animation_graph", "model_animations", "actor", "actor_variant", "character", "biped", "crate", "creature", "device_control", "device_dispenser", "effect_scenery", "equipment", "giant", "device_machine", "projectile", "scenery", "spawner", "sound_scenery", "device_terminal", "vehicle", "weapon", "prefab", "decorator_set", "jmm", "jma", "jmt", "jmz", "jmv", "jmw", "jmo", "jmr", "jmrx", "cinematic"}:
            if self.import_type == "scenario":
                global zone_set_items
                global bsp_items
                global sky_items
                with ScenarioMetadataTag(path=self.filepath) as scenario:
                    bsp_items = [("all_bsps", "All BSPs", "Import all scenario BSPs")]
                    if scenario.game in {'halo1', 'halo2'}:
                        bsp_items.extend((Path(path).stem, Path(path).stem, path)
                                         for path in scenario.get_bsp_paths())
                        self.tag_bsp = "all_bsps"
                    zone_set_items = scenario.get_zone_sets_dict()
                    if zone_set_items:
                        self.has_zone_sets = True
                    sky_items = scenario.get_sky_paths()
                            
            elif self.import_type == 'cinematic':
                global cinematic_scene_items
                zone_set_items = {}
                sky_items = []
                with NativeCinematicTag(path=self.filepath) as cinematic:
                    cinematic_scene_items = []
                    environment = cinematic.resolve_environment()
                    for cin_scene_path, _ in cinematic.scene_references():
                        if cinematic.path_exists(cin_scene_path):
                            cinematic_scene_items.append(cin_scene_path.RelativePathWithExtension)
                    
                    if environment.scenario:
                        with ScenarioMetadataTag(path=environment.scenario) as scenario:
                            zone_set_items = scenario.get_zone_sets_dict()
                            self.has_zone_sets = bool(zone_set_items)
                            sky_items = scenario.get_sky_paths()
                    cinematic_count = sum(Path(file.name).suffix.lower() == '.cinematic' for file in self.files)
                    self.tag_zone_set = (environment.zone_set
                        if cinematic_count <= 1 and environment.zone_set in zone_set_items else 'automatic_zone_set')
                        
            elif self.import_type == 'decorator_set':
                global decorator_type_items
                with DecoratorSetTag(path=self.filepath) as decorator_Set:
                    decorator_type_items = decorator_Set.get_decorator_types()
                        
            elif self.import_type in {"model", "actor", "actor_variant", "character", "biped", "crate", "creature", "device_control", "device_dispenser", "effect_scenery", "equipment", "giant", "device_machine", "projectile", "scenery", "spawner", "sound_scenery", "device_terminal", "vehicle", "weapon"}:
                global variant_items
                global permutation_items
                variant_items = []
                permutation_items = []
                if self.import_type == "model":
                    with ModelTag(path=self.filepath) as model:
                        if model.game == 'halo1':
                            permutation_items = model.get_model_permutations()
                            self.has_permutations = True
                            self.tag_permutation = "all_permutations"
                        else:
                            variant_items = model.get_model_variants()
                else:
                    object_path = self.filepath
                    if Path(object_path).suffix.lower() in AI_TAG_EXTENSIONS:
                        project = utils.get_project(scene_nwo.scene_project)
                        try:
                            object_path = resolve_ai_import(object_path, project.tags_directory, project.game).unit.Filename
                            if project.game in LEGACY_GAMES:
                                self.biped_controller_default = default_biped_controller_for_import(object_path)
                        except (ValueError, FileNotFoundError) as error:
                            self.report({'WARNING'}, str(error))
                            utils.clear_external_project()
                            return {'CANCELLED'}
                    with ObjectTag(path=object_path) as object_tag:
                        if object_tag.game == 'halo1':
                            permutation_items = object_tag.get_model_permutations()
                            self.has_permutations = True
                            self.tag_permutation = "all_permutations"
                        else:
                            variant_items = object_tag.get_variants()
                if variant_items:
                    self.has_variants = True
            if self.place_at_mouse:
                return self.execute(context)
            else:
                return context.window_manager.invoke_props_dialog(self, width=IMPORT_DIALOG_WIDTH)
        else:
            if self.from_file_browser:
                return context.window_manager.invoke_props_dialog(self, width=IMPORT_DIALOG_WIDTH)
            return self.execute(context)

    def cancel(self, context):
        utils.clear_external_project()
    
    def draw(self, context):
        layout = self.layout.column(align=True)
        layout.use_property_split = False
        layout.use_property_decorate = False
        draw_import_summary(self, layout.column(align=True))
        if self.import_type == 'source_folders':
            box = import_options_box(layout, 'Choose the source folders for this tag set')
            box.prop(self, 'source_tags_directory')
            box.prop(self, 'source_data_directory')
            return
        corinth = utils.is_corinth(context)
        match self.import_type:
            case 'gr2':
                core_column, viewing_column = import_options_columns(layout)
                core = import_options_box(core_column, 'Core')
                draw_import_mesh_options(self, core)
                core.prop(self, 'gr2_convert_scale')
                rig = import_options_box(core_column, 'Rigging')
                rig.prop(self, 'reuse_armature')
                draw_material_import_options(self, viewing_column)
            case 'sidecar':
                core_column, viewing_column = import_options_columns(layout)
                core = import_options_box(core_column, 'Core')
                draw_import_mesh_options(self, core)
                rig = import_options_box(core_column, 'Rigging')
                rig.prop(self, 'reuse_armature')
                reimport = import_options_box(viewing_column, 'Game Reimport')
                reimport.prop(self, 'setup_as_asset', text='Set Up Scene as Export Asset')
                draw_material_import_options(self, viewing_column)
            case 'bitmap':
                bitmap = import_options_box(layout, 'Bitmap')
                draw_import_mesh_options(self, bitmap)
                bitmap.prop(self, 'extracted_bitmap_format')
                bitmap.prop(self, 'import_images_to_blender')
                if self.import_images_to_blender:
                    bitmap.prop(self, 'images_fake_user')
            case "model" | "actor" | "actor_variant" | "character" | "biped" | "crate" | "creature" | "device_control" | "device_dispenser" | "effect_scenery" | "equipment" | "giant" | "device_machine" | "projectile" | "scenery" | "spawner" | "sound_scenery" | "device_terminal" | "vehicle" | "weapon":
                if self.place_at_mouse:
                    draw_import_mesh_options(self, layout)
                    if self.has_variants or self.has_permutations or mcc_customization_supported(self):
                        draw_model_source_options(
                            self, layout, corinth, self.has_variants, self.has_variants,
                            show_permutation=self.has_permutations)
                    layout.prop(self, "convert_to_instance")
                else:
                    draw_model_tag_import_sections(
                        self,
                        layout,
                        corinth,
                        show_template=True,
                        show_source=self.has_variants or self.has_permutations or mcc_customization_supported(self),
                        has_variants=self.has_variants,
                        has_permutations=self.has_permutations,
                        show_fp_arms=self.import_type == "weapon",
                        show_biped_weapon=self.import_type in {"biped", "actor", "actor_variant", "character"},
                        show_weapon_attachment=self.import_type == "weapon",
                        show_vehicle_seat=self.import_type == "vehicle",
                        two_columns=True,
                        show_mesh_options=True,
                    )
            case 'decorator_set':
                selection = import_options_box(layout, 'Selection')
                selection.prop(self, "decorator_type")
                core_column, viewing_column = import_options_columns(layout)
                core = import_options_box(core_column, 'Core')
                draw_import_mesh_options(self, core)
                if self.place_at_mouse:
                    core.prop(self, "decorator_lod", text="LOD")
                else:
                    core.prop(self, "decorator_single_lod")
                    if self.decorator_single_lod:
                        core.prop(self, "decorator_lod", text="LOD")
                    reimport = import_options_box(core_column, 'Game Reimport')
                    reimport.prop(self, "setup_as_asset", text="Set Up Scene as Export Asset")
                draw_material_import_options(self, viewing_column)
            case "render_model" | "gbxmodel" | "sky":
                draw_render_model_import_sections(self, layout)
            case "collision_model" | "model_collision_geometry" | "physics_model" | "physics":
                layout.label(text="Uses selected armature or a skeleton from this tag folder")
                core_column, viewing_column = import_options_columns(layout)
                core = import_options_box(core_column, 'Core')
                draw_import_mesh_options(self, core)
                draw_biped_controller_option(self, core)
                draw_material_import_options(self, viewing_column)
            case "scenario":
                draw_scenario_import_sections(
                    self,
                    layout,
                    corinth,
                    show_template=True,
                    show_zone_set=True,
                    show_sky=True,
                    show_scenario_content=True,
                    show_setup_as_asset=True,
                    show_mesh_options=True,
                )
            case "scenario_structure_bsp" | "prefab":
                draw_scenario_import_sections(
                    self,
                    layout,
                    corinth,
                    show_template=True,
                    show_zone_set=False,
                    show_sky=False,
                    show_scenario_content=False,
                    show_setup_as_asset=True,
                    show_mesh_options=True,
                )
            case "model_animation_graph" | "model_animations":
                draw_graph_import_options(self, layout, corinth)
            case "camera_track":
                camera = import_options_box(layout, 'Camera Track')
                draw_import_mesh_options(self, camera)
                camera.prop(self, "camera_track_animation_scale")
                camera.prop(self, "setup_as_asset", text="Set Up Scene as Export Asset")
            case 'cinematic':
                draw_cinematic_import_sections(self, layout, corinth)
            case "ass" | "jms":
                core_column, viewing_column = import_options_columns(layout)
                core = import_options_box(core_column, 'Core')
                draw_import_mesh_options(self, core)
                core.row(align=True).prop(self, "legacy_type", expand=True)
                draw_biped_controller_option(self, core)
                draw_material_import_options(self, viewing_column)
            case 'particle_model' | 'polyart_asset' | 'structure_design' | 'scenario_structure_lighting_info':
                core_column, viewing_column = import_options_columns(layout)
                core = import_options_box(core_column, 'Core')
                draw_import_mesh_options(self, core)
                if self.import_type == 'polyart_asset':
                    core.prop(self, 'setup_as_asset', text='Set Up Scene as Export Asset')
                draw_material_import_options(self, viewing_column)
            case "jmm" | "jma" | "jmt" | "jmz" | "jmv" | "jmw" | "jmo" | "jmr" | "jmrx":
                animation = import_options_box(layout, 'Animations')
                animation.prop(self, "generate_frames")
                draw_animation_conversions(self, animation, enabled=True)
                draw_biped_controller_option(self, animation)
            case _:
                draw_import_mesh_options(self, import_options_box(layout, 'Core'))


class NWO_FH_Import(bpy.types.FileHandler):
    bl_idname = "NWO_FH_Import"
    bl_label = "File handler Foundry Importer"
    bl_import_operator = "nwo.import_from_drop"
    bl_file_extensions = ".wrl;.jms;.ass;.bitmap;.model;.gbxmodel;.render_model;.physics_model;.physics;.sky;.scenario;.scenario_structure_bsp;.scenario_structure_lighting_info;.jmm;.jma;.jmt;.jmz;.jmv;.jmw;.jmo;.jmr;.jmrx;.camera_track;.particle_model;.biped;.crate;.creature;.device_control;.device_dispenser;.effect_scenery;.equipment;.giant;.device_machine;.projectile;.scenery;.spawner;.sound_scenery;.device_terminal;.vehicle;.weapon;.model_animation_graph;.model_animations;.prefab;.structure_design;.polyart_asset;.decorator_set"

    @classmethod
    def poll_drop(cls, context):
        return (context.area and context.area.type == 'VIEW_3D')

class NWO_FH_ImportCollision(bpy.types.FileHandler):
    # Keep the general handler below Blender's 512-byte extension limit.
    bl_idname = "NWO_FH_ImportCollision"
    bl_label = "File handler Foundry Collision Importer"
    bl_import_operator = "nwo.import_from_drop"
    bl_file_extensions = ".collision_model;.model_collision_geometry"

    @classmethod
    def poll_drop(cls, context):
        return NWO_FH_Import.poll_drop(context)

class NWO_FH_ImportAI(bpy.types.FileHandler):
    bl_idname = "NWO_FH_ImportAI"
    bl_label = "File handler Foundry AI Importer"
    bl_import_operator = "nwo.import_from_drop"
    bl_file_extensions = ';'.join(AI_TAG_EXTENSIONS)

    @classmethod
    def poll_drop(cls, context):
        return NWO_FH_Import.poll_drop(context)


class NWO_FH_ImportGR2(bpy.types.FileHandler):
    bl_idname = "NWO_FH_ImportGR2"
    bl_label = "File handler Foundry GR2 Importer"
    bl_import_operator = "nwo.import_from_drop"
    bl_file_extensions = ".gr2"

    @classmethod
    def poll_drop(cls, context):
        return NWO_FH_Import.poll_drop(context)


class NWO_FH_ImportSidecar(bpy.types.FileHandler):
    bl_idname = "NWO_FH_ImportSidecar"
    bl_label = "File handler Foundry Sidecar Importer"
    bl_import_operator = "nwo.import_from_drop"
    bl_file_extensions = ".xml"

    @classmethod
    def poll_drop(cls, context):
        return NWO_FH_Import.poll_drop(context)


class NWO_FH_ImportCinematic(bpy.types.FileHandler):
    # Blender stores each extension list in a 512-byte buffer, including the
    # terminator. Appending .cinematic to the general handler truncates it.
    bl_idname = "NWO_FH_ImportCinematic"
    bl_label = "File handler Foundry Cinematic Importer"
    bl_import_operator = "nwo.import_from_drop"
    bl_file_extensions = ".cinematic"

    @classmethod
    def poll_drop(cls, context):
        return NWO_FH_Import.poll_drop(context)

class NWO_OT_ImportBitmap(bpy.types.Operator):
    bl_idname = "nwo.import_bitmap"
    bl_label = "Bitmap Importer"
    bl_description = "Imports an image and loads it as the active image in the image editor or as a texture node depending on area context"
    bl_options = {"UNDO"}
    
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filename: bpy.props.StringProperty(options={'SKIP_SAVE'}, subtype='FILE_NAME')
    filter_glob: bpy.props.StringProperty(
        default="*.bitmap",
        options={"HIDDEN"},
    )

    @classmethod
    def poll(cls, context):
        return True

    def execute(self, context):
        if Path(self.filepath).suffix != '.bitmap':
            return {'CANCELLED'}

        try:
            utils.set_import_context_from_filepath(Path(self.filepath))
        except (OSError, ValueError, RuntimeError) as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}
        try:
            clear_path_cache()
            importer = NWOImporter(context, [self.filepath], ['bitmap'])
            extracted_bitmaps = importer.extract_bitmaps([self.filepath], 'tiff')
            images = importer.load_bitmaps(extracted_bitmaps, False)
            if images:
                if context.area.type == 'IMAGE_EDITOR':
                    context.area.spaces.active.image = images[0]
                elif context.area.type == 'NODE_EDITOR' and context.material:
                    tree = context.material.node_tree
                    node = tree.nodes.new("ShaderNodeTexImage")
                    node.image = images[0]
                    for n in tree.nodes: n.select = False
                    node.select = True
                    node.location = context.region.view2d.region_to_view(self.mouse_x, self.mouse_y)
        finally:
            utils.clear_external_project()
                    
        return {"FINISHED"}
    
    def invoke(self, context, event):
        try:
            select_project_for_tag_drop(self)
        except (OSError, ValueError, RuntimeError) as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}
        self.mouse_x = event.mouse_region_x
        self.mouse_y = event.mouse_region_y
        return self.execute(context)
    
class NWO_FH_ImportBitmapAsImage(bpy.types.FileHandler):
    bl_idname = "NWO_FH_ImportBitmapAsImage"
    bl_label = "File handler Foundry Bitmap Importer"
    bl_import_operator = "nwo.import_bitmap"
    bl_file_extensions = ".bitmap"
    
    @classmethod
    def poll_drop(cls, context):
        return (context.area and context.area.type == 'IMAGE_EDITOR')

    
class NWO_FH_ImportBitmapAsNode(bpy.types.FileHandler):
    bl_idname = "NWO_FH_ImportBitmapAsNode"
    bl_label = "File handler Foundry Bitmap Importer"
    bl_import_operator = "nwo.import_bitmap"
    bl_file_extensions = ".bitmap"
    
    @classmethod
    def poll_drop(cls, context):
        return (context.area and context.area.type == 'NODE_EDITOR')
    
class NWO_OT_ImportShader(bpy.types.Operator):
    bl_idname = "nwo.import_shader"
    bl_label = "Shader Importer"
    bl_description = "Imports a shader/material tag"
    bl_options = {"UNDO"}
    
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filename: bpy.props.StringProperty(options={'SKIP_SAVE'}, subtype='FILE_NAME')
    filter_glob: bpy.props.StringProperty(
        default=IMPORT_SHADER_FILTER,
        options={"HIDDEN"},
    )

    use_mips: bpy.props.BoolProperty(
        name="Use MIPs",
        description="Use authored bitmap MIP levels for material previews. Disable to use only the original texture samples",
        default=True,
    )

    build_materials_for_project: bpy.props.BoolProperty(
        name="Build Materials for Current Project",
        description="Convert materials to the current project's game. Unsupported effects use an approximate surface",
        default=False,
    )

    @classmethod
    def poll(cls, context):
        return True

    def execute(self, context):
        if Path(self.filepath).suffix.lower() not in IMPORT_SHADER_EXTENSIONS:
            return {'CANCELLED'}
        
        project = utils.get_project(use_external=False)
        try:
            utils.set_import_context_from_filepath(Path(self.filepath))
        except (OSError, ValueError, RuntimeError) as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}
        mat = bpy.data.materials.new(str(Path(self.filepath).with_suffix("").name))
        try:
            with import_mips(self.use_mips):
                shader_path = utils.relative_path(self.filepath)
                mat.name = utils.imported_material_name(mat.name)
                mat.nwo['shader_path'] = shader_path
                tag_to_nodes(utils.is_corinth(context), mat, shader_path,
                             target_game=project.game if self.build_materials_for_project and project else None)
        finally:
            utils.clear_external_project()
        
        if not hasattr(self, "area"):
            self.area = None
            self.mouse_x = 0
            self.mouse_y = 0
        
        match self.area:
            case 'VIEW_3D':
                hit, face_location, face_normal, face_index, face_object, face_matrix = utils.ray_cast_mouse(context, (self.mouse_x, self.mouse_y))
                if hit and face_object.type in VALID_MESHES:
                    mesh = face_object.data
                    if mesh.materials and face_object.type == 'MESH':
                        mat_index = mesh.polygons[face_index].material_index
                        mesh.materials[mat_index] = mat
                    else:
                        mesh.materials.append(mat)
            case 'PROPERTIES' | 'NODE_EDITOR':
                if context.object and context.object.type in VALID_MESHES:
                    mesh = context.object.data
                    if context.material:
                        mat_index = mesh.materials.find(context.material.name)
                        mesh.materials[mat_index] = mat
                    else:
                        mesh.materials.append(mat)
                        
        
        self.report({'INFO'}, f"Imported {mat.name}")
                    
        return {"FINISHED"}
    
    def invoke(self, context, event):
        try:
            select_project_for_tag_drop(self)
        except (OSError, ValueError, RuntimeError) as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}
        self.mouse_x = event.mouse_region_x
        self.mouse_y = event.mouse_region_y
        self.area = context.area.type
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        layout = self.layout.column(align=True)
        layout.use_property_split = False
        layout.use_property_decorate = False
        row = layout.row()
        project = utils.get_project(use_external=False)
        row.enabled = project is not None
        row.prop(self, 'build_materials_for_project')
        layout.prop(self, "use_mips")
    
class NWO_FH_ImportShaderAsMaterial(bpy.types.FileHandler):
    bl_idname = "NWO_FH_ImportShaderAsMaterial"
    bl_label = "File handler Foundry Bitmap Importer"
    bl_import_operator = "nwo.import_shader"
    bl_file_extensions = ';'.join(IMPORT_SHADER_EXTENSIONS)
    
    @classmethod
    def poll_drop(cls, context):
        return (context.area and context.area.type in {'NODE_EDITOR', 'VIEW_3D', 'PROPERTIES'})
    
def merge_collection(collection: bpy.types.Collection, suffix="Marker", *, keep_pose=False):
    """Collect preview meshes/lights, retaining rig dependencies for saved poses."""
    # utils.deselect_all_objects()
    # any_parents = False
    # to_remove_objects = []
    # to_remove_data = []
    allowed_types = {'MESH', 'LIGHT'}
    if keep_pose:
        # Keep pose and attachment dependencies evaluated after unlinking the source.
        allowed_types.update({'ARMATURE', 'EMPTY'})
    merged_collection = bpy.data.collections.new(f"{collection.name} {suffix}")
    # if keep_armature:
    #     allowed_types.add('ARMATURE')
    for ob in collection.all_objects:
        if ob.type in allowed_types:
            merged_collection.objects.link(ob)
            # has_parent = ob.parent is not None
            # if has_parent:
            #     any_parents = True
            #     ob.select_set(True)
            #     bpy.context.view_layer.objects.active = ob
        # else:
        #     to_remove_objects.append(ob)
        #     if ob.data is not None:
        #         to_remove_data.append(ob.data)
    
    # if any_parents:
    #     bpy.ops.object.parent_clear(type='CLEAR_KEEP_TRANSFORM')
    # if to_remove_objects:
    #     bpy.data.batch_remove(to_remove_objects)
    #     if to_remove_data:
    #         bpy.data.batch_remove(to_remove_data)
    
    return merged_collection
    
    for ob in list(collection.all_objects):
        utils.unlink(ob)
        collection.objects.link(ob)
    
    for child in collection.children_recursive:
        bpy.data.collections.remove(child)
        
def setup_materials(context: bpy.types.Context, importer: NWOImporter, starting_materials, imported_objects: list[bpy.types.Object], build_materials: bool, always_extract_bitmaps=False, emissive_meshes=None):
    # Helper regions always need their display material, including source
    # imports with empty slots and imports with shader generation disabled.
    region_meshes = {ob.data for ob in imported_objects if ob.type == 'MESH'
                     and ob.data.nwo.mesh_type == '_connected_geometry_mesh_type_lightmap_region'}
    for mesh in region_meshes:
        apply_props_material_data(mesh, 'LightmapRegion')
        mesh.polygons.foreach_set('material_index', [0] * len(mesh.polygons))
    starting_materials = starting_materials if isinstance(starting_materials, set) else set(starting_materials)
    # Decorator previews own their bitmap-based materials outside shader tag lookup.
    new_materials = [mat for mat in bpy.data.materials
                     if mat not in starting_materials and DECORATOR_PREVIEW_MATERIAL_KEY not in mat]
    source_project = utils.get_project(importer.scene_nwo.scene_project)
    for mat in new_materials:
        mat.name = utils.imported_material_name(mat.name, source_project)
    # Clear duplicate materials
    missing_some_shader_paths = False
    if new_materials:
        new_materials = clear_duplicate_materials(True, new_materials)
        for m in new_materials:
            if not m.nwo.shader_path and utils.has_shader_path(m):
                missing_some_shader_paths = True
                break
    
    if missing_some_shader_paths:
        if utils.is_corinth(context):
            print('Updating material tag paths for imported objects')
        else:
            print('Updating shader tag paths for imported objects')
        imported_meshes = {ob.data for ob in imported_objects if ob.type in VALID_MESHES}
        if imported_meshes:
            find_shaders(new_materials)
                
    if build_materials:
        processed_shader_paths = {}
        material_count = len(new_materials)
        for index, mat in enumerate(new_materials):
            foundry_output.operation_progress(index, material_count)
            if not mat.users:
                bpy.data.materials.remove(mat)
                continue
            shader_path = mat.nwo.shader_path
            if shader_path:
                shader_key = (shader_path, mat.get('halo1_decal_bitmap_index'),
                              mat.get('halo1_shader_permutation'), mat.get('foundry_mcc_material_override'))
                existing_mat = processed_shader_paths.get(shader_key)
                if existing_mat is None:
                    result = tag_to_nodes(
                        importer.corinth, mat, shader_path, always_extract_bitmaps,
                        target_game=importer.target_game if importer.build_materials_for_project else None)
                    processed_shader_paths[shader_key] = mat
                else:
                    utils.copy_material_nodes(existing_mat, mat)
                    mat.nwo.game_functions = existing_mat.nwo.game_functions
                    mat.nwo.object_functions = existing_mat.nwo.object_functions
                    from .material_conversion import reset_conversion_metadata
                    reset_conversion_metadata(mat, existing_mat)
                    if importer.game in {'halo1', 'halo2'} and utils.get_prefs().import_classic_shader_emission:
                        # A preview refresh reads Material Attributes, even for copied graphs.
                        from ..tags.halo1_emissive import copy_material_emissive
                        copy_material_emissive(existing_mat, mat)
                    if existing_mat.get('foundry_material_target_game'):
                        mat.nwo['shader_path'] = existing_mat.nwo.shader_path
                        mat.nwo.prev_shader_path = existing_mat.nwo.prev_shader_path
                        mat.nwo.material_shader = existing_mat.nwo.material_shader
                        mat.nwo.shader_type = existing_mat.nwo.shader_type
                        for game in ('halo1', 'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'):
                            mat.nwo.set_shader_type(existing_mat.nwo.get_shader_type(game), game)
                        mat.nwo.uses_blender_nodes = existing_mat.nwo.uses_blender_nodes
                        mat.nwo.game_functions = existing_mat.nwo.game_functions
                        mat.nwo.object_functions = existing_mat.nwo.object_functions
                        mat.surface_render_method = existing_mat.surface_render_method
            elif importer.build_materials_for_project and mat.node_tree is not None:
                # Some decal-system materials are built while reading their
                # owning tag and have no standalone shader path to rebuild.
                from .material_game_mapping import convert_material_game
                convert_material_game(mat, importer.game, importer.target_game)

        if material_count:
            foundry_output.operation_progress(material_count, material_count)

        # Geometry and cached shader copies now exist. Resolve water UV names
        # before binding object drivers, including reused water materials.
        from ..tags.water_coordinates import bind_water_materials
        bind_water_materials({ob.data for ob in imported_objects if ob.type == 'MESH'})

    material_consumers = {}
    rig_functions = defaultdict(set)
    aliases_by_functions = {}

    def aliases_for(functions, owner):
        if not functions or owner is None or owner.type != 'ARMATURE':
            return {}
        key = id(functions)
        if key not in aliases_by_functions:
            aliases_by_functions[key] = builtin_function_aliases(context.scene, functions)
        return aliases_by_functions[key]

    for ob in imported_objects:
        functions = importer.obs_for_props.get(ob, {})
        if ob.type == 'ARMATURE':
            if functions:
                add_object_functions(context.scene, ob, None, functions, functions.keys(),
                                     aliases_for(functions, ob))
            continue
        slots = [(index, slot.material) for index, slot in enumerate(ob.material_slots)
                 if slot.material is not None and slot.material.node_tree is not None]
        required = {name.strip() for _, material in slots
                    for names in (material.nwo.game_functions, material.nwo.object_functions)
                    for name in names.split(',') if name.strip()}
        render_mesh = ob.type == 'MESH' and (
            ob in importer.obs_for_props or ob.data.nwo.mesh_type == '_connected_geometry_mesh_type_default')
        rig = utils.ultimate_armature_parent(ob) if render_mesh else None
        if rig is not None:
            rig_functions[rig].update(required)
        material_consumers[ob] = slots, required, functions, rig

    for ob, (slots, required, functions, rig) in material_consumers.items():
        owner = rig if rig is not None else ob.parent
        if rig is not None:
            # Every render mesh shares the rig controls, including meshes
            # whose current shaders do not use a particular function.
            required.update(rig_functions[rig])
            rig_definitions = importer.obs_for_props.get(rig, {})
            required.update(rig_definitions)
            functions = functions or rig_definitions
        required.update(functions)
        aliases = aliases_for(functions, owner)
        if required:
            add_object_functions(context.scene, ob, owner, functions, required, aliases)
        for index, _ in slots:
            bind_sequence_drivers(context.scene, ob, index, owner, aliases)

    for attachment in importer.attachments:
        if attachment.function_names:
            for ob in attachment.objects:
                add_object_functions(context.scene, ob, attachment.armature,
                                     attachment.object_functions, attachment.function_names,
                                     aliases_for(attachment.object_functions, attachment.armature))
                        
    if build_materials:
        # Shader building only updates materials. Resolve mesh face properties
        # after all geometry/material changes, including cached cinematic actors
        # and imports that reuse existing materials.
        if importer.corinth:
            from .wrinkle_tension import setup_object_wrinkles
            for ob in imported_objects:
                setup_object_wrinkles(ob)
        meshes = {ob.data for ob in imported_objects if ob.type == 'MESH'}
        meshes.update(emissive_meshes or ())
        preview_game = importer.target_game if importer.build_materials_for_project else importer.game
        if meshes:
            print("Updating Foundry mesh previews")
            materials = {mat for mesh in meshes for mat in mesh.materials if mat is not None}
            previous_nodes = {mat: set(mat.node_tree.nodes) if mat.node_tree else set()
                              for mat in materials}
            for mesh in meshes:
                utils.update_foundry_mesh(mesh, preview_game, arrange_nodes=False, update_materials=False)
            # Shared materials need one refresh for the entire import, regardless
            # of how many meshes use them.
            for mat in materials:
                utils.update_foundry_material(mat, preview_game, arrange_nodes=False)
            # Imported shaders already have their final layout. Only place a
            # material here if the preview refresh added/replaced its wrapper,
            # and do this once even when many meshes share that material.
            from .node_layout import layout_nodes
            for mat in materials:
                if mat.node_tree and set(mat.node_tree.nodes) != previous_nodes[mat]:
                    layout_nodes(mat.node_tree)


def import_game_instance_geometry(context, ob, *, use_mips=True, build_blender_materials=True,
                                  always_extract_bitmaps=False, decorator_lod=1, permutations=(),
                                  decorator_surface=None):
    """Attach a cached render preview to a game instance marker or decorator cloud."""
    is_cloud = utils.is_decorator_cloud(ob)
    tag_path_rel = utils.relative_path(ob.nwo.marker_game_instance_tag_name)
    tag_path_full = Path(utils.get_tags_path(), tag_path_rel)
    variant = ob.nwo.marker_game_instance_tag_variant_name.lower()
    if not tag_path_full.is_file():
        raise ValueError(f'Tag does not exist: {tag_path_full}')

    importer = NWOImporter(context)
    if ob.get('foundry_mcc_customization') and player_character(tag_path_full, importer.game) and not permutations:
        importer.mcc_interface = json.loads(ob['foundry_mcc_customization'])
        importer.mcc_signature = customization_signature(importer.mcc_interface)
    tag_suffix = tag_path_full.suffix.lower()
    preview_variant = f'{variant}:sprite:{ob.nwo.detail_object_sprite_index}' if tag_suffix == '.detail_object_collection' else variant
    preview_lod = decorator_lod if tag_suffix == '.decorator_set' else None
    preview_materials = build_blender_materials if preview_lod is not None and importer.game == 'reach' else None
    collection = importer.get_cached_game_object_collection(tag_path_rel, preview_variant, permutations=permutations,
                                                            customization=importer.mcc_signature, decorator_lod=preview_lod,
                                                            decorator_materials=preview_materials)
    if is_cloud and collection is not None and not collection.all_objects:
        collection = None

    with read_only_tags(), import_mips(use_mips):
        if collection is not None:
            if preview_materials and always_extract_bitmaps:
                importer.refresh_decorator_preview_bitmap(tag_path_rel)
        else:
            starting_objects, starting_collections = set(bpy.data.objects), set(bpy.data.collections)
            starting_materials, starting_meshes = set(bpy.data.materials), set(bpy.data.meshes)
            if is_cloud:
                selected_objects = set(context.selected_objects)
                active_object = context.view_layer.objects.active
            try:
                suffix = 'Marker'
                if tag_suffix == '.prefab':
                    suffix = 'Prefab'
                    collection = importer.import_prefab(ob)
                elif tag_suffix in {'.decorator_set', '.detail_object_collection'}:
                    suffix = 'Decorator'
                    collection = importer.import_decorator_set(ob, build_blender_materials, always_extract_bitmaps,
                        single_type=ob.nwo.marker_game_instance_tag_variant_name, lod=decorator_lod, only_single_type=True,
                        sprite_index=ob.nwo.detail_object_sprite_index if tag_suffix == '.detail_object_collection' else None)
                else:
                    collection = importer.import_object(ob, None, region_permutations=permutations)
                if collection is None:
                    raise ValueError(f'No model tag for game object: {tag_path_rel}')

                merged = merge_collection(collection, suffix=suffix)
                if is_cloud and not merged.all_objects:
                    raise ValueError('The selected decorator type has no preview geometry')
                context.scene.collection.children.unlink(collection)
                setup_materials(context, importer, starting_materials, merged.all_objects,
                                build_blender_materials, always_extract_bitmaps)
                set_imported_face_prop_colors(starting_meshes)
                collection = importer.cache_game_object_collection(merged, tag_path_rel, preview_variant, permutations=permutations,
                                                                    customization=importer.mcc_signature, decorator_lod=preview_lod,
                                                                    decorator_materials=preview_materials)
            except Exception:
                # An unsuccessful preview must not leave loose imported geometry
                # in the scene or disturb another marker's cached collection.
                bpy.data.batch_remove((set(bpy.data.objects) - starting_objects)
                                      | (set(bpy.data.collections) - starting_collections))
                raise
            finally:
                if is_cloud:
                    current_selection = set(context.selected_objects)
                    for selected in current_selection - selected_objects:
                        selected.select_set(False)
                    for selected in selected_objects - current_selection:
                        selected.select_set(True)
                    context.view_layer.objects.active = active_object

    if is_cloud:
        if add_decorator_cloud_instancer(ob, collection, surface=decorator_surface) is None:
            raise ValueError('The Instanced Decorators node group is unavailable')
        return collection

    ob.instance_type = 'COLLECTION'
    ob.instance_collection = collection
    ob.nwo.marker_instance = True
    ob.select_set(True)
    context.view_layer.objects.active = ob
    return collection


class NWO_ImportGameInstanceTag(bpy.types.Operator):
    bl_idname = "nwo.import_game_instance_tag"
    bl_label = "Import Game Tag"
    bl_description = "Import the referenced model for this game instance marker or decorator cloud"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        if not utils.poll_project(cls):
            return False
        ob = context.object
        if utils.is_decorator_cloud(ob):
            return context.mode == 'OBJECT' and ob.is_editable
        return ob is not None and ob.type == 'EMPTY' and bool(Path(ob.nwo.marker_game_instance_tag_name).suffix)

    always_extract_bitmaps: bpy.props.BoolProperty(
        name="Always Extract Bitmaps",
        description="By default existing tiff files will be used for shaders. Checking this option means the bitmaps will always be re-extracted regardless if they exist or not",
        options=set(),
    )
    
    use_mips: bpy.props.BoolProperty(
        name="Use MIPs",
        description="Use authored bitmap MIP levels for material previews. Disable to use only the original texture samples",
        default=True,
    )

    build_blender_materials: bpy.props.BoolProperty(
        name="Generate Materials",
        description="Builds Blender material nodes for materials based off their shader/material tags (if found)",
        default=True,
    )
    
    decorator_lod: bpy.props.EnumProperty(
        name="Decorator LOD",
        description="Level of detail for imported decorators",
        items=[
            ("1", "Highest", ""),
            ("2", "Medium", ""),
            ("3", "Low", ""),
            ("4", "Lowest", ""),
        ]
    )

    def execute(self, context):
        if not utils.require_project(self):
            return {'CANCELLED'}
        try:
            import_game_instance_geometry(context, context.object, use_mips=self.use_mips,
                build_blender_materials=self.build_blender_materials,
                always_extract_bitmaps=self.always_extract_bitmaps, decorator_lod=int(self.decorator_lod))
        except ValueError as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return {"FINISHED"}
    
    def draw(self, context):
        layout = self.layout.column(align=True)
        layout.use_property_split = False
        layout.use_property_decorate = False
        layout.prop(self, "build_blender_materials")
        row = layout.row()
        row.enabled = self.build_blender_materials
        row.prop(self, "use_mips")
        layout.prop(self, "always_extract_bitmaps")
        if context.object.nwo.marker_game_instance_tag_name.lower().endswith(".decorator_set"):
            layout.prop(self, "decorator_lod")
            
class NWO_OT_InstancerToInstance(bpy.types.Operator):
    bl_idname = "nwo.instancer_to_instance"
    bl_label = "Convert to Instanced Geometry"
    bl_description = "Convert the object tags referenced by selected markers into instanced geometry with the proxies supported by the project"
    bl_options = {"UNDO"}

    @staticmethod
    def can_convert(ob):
        return (ob is not None and ob.type == 'EMPTY'
                and ob.nwo.marker_type in {'_connected_geometry_marker_type_game_instance',
                                           '_connected_geometry_marker_type_scenario_object'}
                and ob.nwo.marker_game_instance_tag_name.strip().lower().endswith(utils.object_exts))

    @classmethod
    def poll(cls, context):
        return utils.poll_project(cls) and cls.can_convert(context.object)

    def execute(self, context):
        if not utils.require_project(self):
            return {'CANCELLED'}
        cache = {}
        count = 0
        rotation_matrix = import_transform.rotation_matrix(context.scene.nwo)
        
        for ob in context.selected_objects:
            if not self.can_convert(ob):
                continue
            
            object_tag = utils.relative_path(ob.nwo.marker_game_instance_tag_name.strip())
            variant = ob.nwo.marker_game_instance_tag_variant_name
            key = object_tag, variant
            collection = ob.users_collection[0] if ob.users_collection else context.scene.collection
            linked_instance = cache.get(key)
            if linked_instance is None:
                full_object_tag = Path(utils.get_tags_path(), object_tag)
                if not full_object_tag.is_file():
                    continue
                
                importer = NWOImporter(context, [str(full_object_tag)])
                importer.tag_variant = variant
                imported_objects, variant = importer.import_object([str(full_object_tag)], None, for_instance_conversion=True)
                
                converter = ModelInstance(object_tag, variant, importer.target_game)
                converter.from_objects(imported_objects)
                converter.to_instance(collection)
                converter.clean_up()
                new_instance = converter.instance
                if new_instance is None:
                    continue
                cache[key] = new_instance
            else:
                new_instance = linked_instance.copy()
                collection.objects.link(new_instance)

            new_instance.matrix_world = ob.matrix_world @ rotation_matrix
            # For Mjolnir Tool
            if hasattr(ob, "forge"):
                utils.copy_bl_props(ob.forge, new_instance.forge)

            count += 1
            bpy.data.objects.remove(ob)
        
        self.report({'INFO'}, f"Created {count} instanced geometries")
        return {"FINISHED"}
    
def find_or_create_free_track(ad, start, end):
    for track in ad.nla_tracks:
        conflict = False
        for st in track.strips:
            if not (end < st.frame_start or start > st.frame_end):
                conflict = True
                break
        if not conflict:
            return track

    track = ad.nla_tracks.new()
    track.name = f"Track {len(ad.nla_tracks)}"
    return track

def add_scene_data_to_nla(sdata, scene_nwo):
    for idx, shot_frame in enumerate(sdata.shot_frames):
        shot_idx = idx + 1
        if idx + 1 < len(sdata.shot_frames):
            shot_end = sdata.shot_frames[idx + 1]
        else:
            shot_end = sdata.blender_scene.frame_end + 1

        for cin_object in sdata.object_animations:
            if not cin_object.animations:
                continue
            animation_index = cin_object.animations.get(shot_idx)
            if animation_index is None:
                continue
            animation = scene_nwo.animations[animation_index]
            animation_start = animation.frame_start
            # Tags can retain extra terminal samples beyond the camera cut.
            # Trim the source range as well as the strip so playback stays 1:1.
            # NLA strip endpoints are inclusive, including across different
            # tracks. Stop just before the cut so the previous clip cannot win
            # over the new shot on its first frame.
            duration = min(max(1, animation.frame_end - animation_start), shot_end - shot_frame - 0.001)
            if duration <= 0:
                continue
            end = shot_frame + duration

            for action_track in animation.action_tracks:
                ob = action_track.object
                owner = ob.data.shape_keys if action_track.is_shape_key_action else ob
                action = action_track.action
                ad = owner.animation_data_create()
                track = find_or_create_free_track(ad, shot_frame, end)
                base_name = f"{ob.name}_shot{shot_idx}"
                strip_name = base_name
                existing = {strip.name for strip in track.strips}
                if strip_name in existing:
                    suffix = 1
                    while f"{base_name}_{suffix}" in existing:
                        suffix += 1
                    strip_name = f"{base_name}_{suffix}"

                strip = track.strips.new(strip_name, shot_frame, action)
                slots = action.slots
                if slots:
                    slot = slots.get(ad.last_slot_identifier)
                    if slot is None and len(slots) == 1:
                        slot = slots[0]
                    if slot is None:
                        raise ValueError(f'{ob.name}: no matching action slot in {action.name}')
                    if strip.action_slot != slot:
                        strip.action_slot = slot
                strip.action_frame_start = animation_start
                strip.action_frame_end = animation_start + duration
                strip.frame_start = shot_frame
                strip.frame_end = end
                strip.scale = 1.0
                strip.extrapolation = 'NOTHING'
                strip.blend_type = 'REPLACE'
                strip.use_auto_blend = False
                strip.blend_in = 0.0
                strip.blend_out = 0.0
                ad.action = None

def _remap_driver_targets(id_block, object_map):
    animation_data = getattr(id_block, "animation_data", None)
    if animation_data is None:
        return

    for fcurve in animation_data.drivers:
        for variable in fcurve.driver.variables:
            for target in variable.targets:
                if target.id in object_map:
                    target.id = object_map[target.id]

def _copy_collection_object(source_object: bpy.types.Object, copy_object_data=False):
    new_object = source_object.copy()
    if copy_object_data and source_object.data is not None and hasattr(source_object.data, "copy"):
        new_object.data = source_object.data.copy()
    return new_object

def clone_collection_hierarchy(source_collection: bpy.types.Collection, parent_collection=None, copy_object_data=False, collection_name=None):
    object_map = {}

    def clone_collection(source: bpy.types.Collection, target_parent=None, target_name=None):
        new_collection = bpy.data.collections.new(target_name or source.name)
        new_collection.hide_render = source.hide_render
        new_collection.hide_viewport = source.hide_viewport
        if hasattr(source, "color_tag"):
            new_collection.color_tag = source.color_tag

        if target_parent is not None:
            target_parent.children.link(new_collection)

        for source_object in source.objects:
            new_object = _copy_collection_object(source_object, copy_object_data=copy_object_data)
            new_collection.objects.link(new_object)
            object_map[source_object] = new_object

        for child in source.children:
            clone_collection(child, new_collection)

        return new_collection

    new_root = clone_collection(source_collection, parent_collection, collection_name)

    for source_object, new_object in object_map.items():
        if source_object.parent in object_map:
            new_object.parent = object_map[source_object.parent]
        else:
            new_object.parent = None

        new_object.parent_type = source_object.parent_type
        new_object.parent_bone = source_object.parent_bone

        for modifier in new_object.modifiers:
            target_object = getattr(modifier, "object", None)
            if target_object in object_map:
                modifier.object = object_map[target_object]

        for constraint in new_object.constraints:
            target_object = getattr(constraint, "target", None)
            if target_object in object_map:
                constraint.target = object_map[target_object]

        _remap_driver_targets(new_object, object_map)
        if new_object.data is not None:
            _remap_driver_targets(new_object.data, object_map)

    return new_root, object_map

def duplicate_cached_collection(template_collection: bpy.types.Collection, render_ref, parent_collection: bpy.types.Collection, copy_object_data=False):
    new_collection, object_map = clone_collection_hierarchy(
        template_collection,
        parent_collection,
        copy_object_data=copy_object_data,
    )
    new_objects = list(new_collection.all_objects)
    armature = next((obj for obj in new_objects if obj.type == 'ARMATURE' and obj.parent is None), None)
    return new_objects, armature, render_ref, new_collection, object_map

def duplicate_cached_import(template_objects, render_ref, collection_name, parent_collection):
    new_collection = bpy.data.collections.new(collection_name)
    parent_collection.children.link(new_collection)
    armature = None
    template_objects = set(template_objects)

    obj_map = {}

    for src in template_objects:
        obj = src.copy()
        if armature is None and obj.type == 'ARMATURE' and obj.parent is None:
            armature = obj

        new_collection.objects.link(obj)
        obj_map[src] = obj

    for src, obj in obj_map.items():
        if src.parent in obj_map:
            obj.parent = obj_map[src.parent]

        obj.parent_type = src.parent_type
        obj.parent_bone = src.parent_bone

    if armature is not None:
        for obj in obj_map.values():
            if obj.type == 'MESH':
                for mod in obj.modifiers:
                    if mod.type == 'ARMATURE':
                        mod.object = armature

    return list(obj_map.values()), armature, render_ref, new_collection

def remove_orphan_object_data(data):
    if data.users != 0:
        return

    for data_type, data_collection in (
        (bpy.types.Mesh, bpy.data.meshes),
        (bpy.types.Armature, bpy.data.armatures),
        (bpy.types.Light, bpy.data.lights),
        (bpy.types.Camera, bpy.data.cameras),
        (bpy.types.Curve, bpy.data.curves),
        (bpy.types.Lattice, bpy.data.lattices),
        (bpy.types.MetaBall, bpy.data.metaballs),
    ):
        if isinstance(data, data_type):
            data_collection.remove(data, do_unlink=True)
            return

def remove_collection_hierarchy(collection: bpy.types.Collection):
    if collection not in frozenset(bpy.data.collections):
        return

    data_to_remove = []
    for obj in list(collection.all_objects):
        data = getattr(obj, "data", None)
        if data is not None:
            data_to_remove.append(data)
        try:
            bpy.data.objects.remove(obj, do_unlink=True)
        except TypeError:
            return

    for data in dict.fromkeys(data_to_remove):
        remove_orphan_object_data(data)

    for child_collection in reversed(list(collection.children_recursive)):
        if child_collection in frozenset(bpy.data.collections):
            bpy.data.collections.remove(child_collection, do_unlink=True)

    if collection in frozenset(bpy.data.collections):
        bpy.data.collections.remove(collection, do_unlink=True)

def clear_cache():
    global objects_cache
    global tag_files_by_name_cache
    for cache_entry in objects_cache.values():
        if isinstance(cache_entry, dict):
            collection = cache_entry.get("collection")
            if collection is not None:
                try:
                    remove_collection_hierarchy(collection)
                except Exception as e:
                    utils.print_warning(f"Could not clear import cache collection '{collection.name}': {e}")
    objects_cache = {}
    tag_files_by_name_cache = {}
    connected_geometry.clear_cache()
