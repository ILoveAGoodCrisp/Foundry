'''UI for the main Foundry panel'''
from pathlib import Path
import webbrowser

from ...icons import get_icon_id
from ...animation_events import CUSTOM_OBJECT_FUNCTION, EVENT_TYPE_WRINKLE_MAP, object_function_identifier
from ...tags.animation_names import REACH_PLUS_GAMES

from ... import constants, features
from ... import utils
from ... import sidebar
from ... import game_capabilities as capabilities
from ... import startup, object_type_defaults
from ..bar import draw_lightmap_settings
from .. import workflow
from .animation import animation_move_targets, animation_track_warning
import bpy

from ...props.object import IgnoreReason
from ...tools.object_visibility import visibility_items
from ...tools.asset_types import draw_asset_type_menu, is_camera_animation_graph
from ...tools.animation.current_preview import draw_current_preview
from ...tools.animation.preview import animation_panel_companions
from ...tools.physics_preview import PREVIEW_SOURCE

FOUNDRY_DOCS = r"https://halomods.com/Tools/Foundry"
FOUNDRY_GITHUB = r"https://github.com/ILoveAGoodCrisp/Foundry"

from mathutils import Vector


from ...tags.connected_material import functions_list
from ...tags.halo1_shader_conversion import shader_path_warning
from ...tags.halo2_water import WATER_APPEARANCE_FIELDS
from ...constants import FORCED_SHADER_PERMUTATION
game_functions = {func.name for func in functions_list}


def draw_halo2_water(layout, nwo):
    layout.label(text='One water definition per BSP')
    layout.label(text='Height follows the water plane')
    draw_tag_path(layout, nwo, 'halo2_water_shader')
    for suffix, _, _, _ in WATER_APPEARANCE_FIELDS:
        if suffix in {'sun_specular_power', 'sun_dir_heading', 'fog_near'}:
            layout.separator()
        layout.prop(nwo, 'halo2_water_' + suffix)


def draw_fog_settings(layout, nwo, game):
    if game in {'halo1', 'halo2'}:
        layout.label(text='Assign fog to this plane in Sapien')
    elif game in {'halo3', 'halo3odst'}:
        layout.label(text='Fog sheets are not supported by this game', icon='ERROR')
        layout.label(text='Use atmosphere fog in Sapien')
    else:
        draw_tag_path(layout, nwo, 'fog_appearance_tag')
        layout.prop(nwo, 'fog_volume_depth', text='Fog Volume Depth')

all_change_color_prop_names = ("Primary Color", "Secondary Color", "Tertiary Color", "Quaternary Color")
all_change_color_prop_display_names = ("Primary", "Secondary", "Tertiary", "Quaternary")

def _draw_event_data_recovery(layout, data, game):
    for prop in ('marker','marker_name','flag_allow_on_player','flag_left_arm_only','flag_right_arm_only',
                 'flag_first_person_only','flag_third_person_only','flag_forward_only','flag_reverse_only',
                 'flag_fp_no_aged_weapons','event_model','variant'):
        if getattr(data, prop, None) and not capabilities.event_data_property_supported(game, prop, data.data_type):
            row = layout.row()
            row.alert = True
            row.prop(data, prop, text='Unsupported ' + prop.removeprefix('flag_').replace('_', ' ').title() + ' (clear)')

BONE_COLLECTION_UI_GROUPS = (
    ("Controls", ("FK", "Face Controls", "IK", "Other")),
    ("Deform", ("Free Deform Bones", "Controlled Deform Bones", "Helper Deform Bones", "Face Deform Bones")),
    ("Game Data", ("Pedestal Bones", "Aim Bones")),
    ("Utility", ("Settings Control",)),
)

BONE_COLLECTION_UI_LABELS = {
    "Free Deform Bones": "Free",
    "Controlled Deform Bones": "Controlled",
    "Helper Deform Bones": "Helpers",
    "Face Deform Bones": "Face",
    "Pedestal Bones": "Pedestal",
    "Aim Bones": "Aim",
    "Settings Control": "Settings",
}

FINGER_IK_POSE_CONTROL_TOKENS = ("thumb", "index", "middle", "ring", "pinky", "finger")

def _animation_armature_for_event_ui(context: bpy.types.Context, animation) -> bpy.types.Object | None:
    for track in getattr(animation, "action_tracks", []):
        if track.object is not None and track.object.type == 'ARMATURE':
            return track.object

    rig = utils.get_rig_prioritize_active(context)
    if rig is not None:
        return rig

    if context.object is not None:
        if context.object.type == 'ARMATURE':
            return context.object
        return utils.ultimate_armature_parent(context.object)

    return None


def _event_influence_property_name(item) -> str:
    event_type = getattr(item, "event_type", "")
    if event_type.startswith('_connected_geometry_animation_event_type_ik'):
        ik_chain = getattr(item, "ik_chain", "")
        if not ik_chain or ik_chain == "none":
            return ""
        return f"{ik_chain} IK Influence"

    if event_type == "_connected_geometry_animation_event_type_wrinkle_map":
        region_name = getattr(item, "wrinkle_map_face_region", "").strip()
        return f"{region_name} Influence" if region_name else "Wrinkle Map Influence"

    if event_type == "_connected_geometry_animation_event_type_object_function":
        function_name = object_function_identifier(item)
        return f"{function_name} Influence" if function_name else "Function Influence"

    return ""


def _event_influence_pose_bone_for_event_ui(item, animation, context: bpy.types.Context):
    armature = _animation_armature_for_event_ui(context, animation)
    if armature is None or armature.type != 'ARMATURE':
        return None, None

    root = utils.rig_root_deform_bone(armature)
    if isinstance(root, bpy.types.Bone):
        pose_bone = armature.pose.bones.get(root.name)
        if pose_bone is not None:
            return armature, pose_bone

    for pose_bone in armature.pose.bones:
        if pose_bone.parent is None:
            return armature, pose_bone

    return armature, None


def _round_event_influence_value(value: float) -> float:
    value = max(0.0, min(1.0, float(value)))
    if value <= constants.IK_INFLUENCE_ROUNDING_TOLERANCE:
        return 0.0
    if 1.0 - value <= constants.IK_INFLUENCE_ROUNDING_TOLERANCE:
        return 1.0
    return round(value, 6)


def _action_slot_identifier_for_ui(action: bpy.types.Action) -> str:
    slots = getattr(action, "slots", None)
    if not slots:
        return ""

    active_slot = getattr(slots, "active", None)
    if active_slot:
        return active_slot.identifier

    return slots[0].identifier


def _event_influence_action_for_event_ui(animation, armature: bpy.types.Object, single_animation: bool):
    if armature is None:
        return None, ""

    if not single_animation:
        for track in getattr(animation, "action_tracks", []):
            if track.object == armature and track.action is not None and not track.is_shape_key_action:
                animation_data = armature.animation_data
                if animation_data is not None and animation_data.action == track.action:
                    slot_identifier = getattr(animation_data, "last_slot_identifier", "")
                    if slot_identifier:
                        return track.action, slot_identifier
                return track.action, _action_slot_identifier_for_ui(track.action)

    animation_data = armature.animation_data
    if animation_data is not None and animation_data.action is not None:
        slot_identifier = getattr(animation_data, "last_slot_identifier", "") or _action_slot_identifier_for_ui(animation_data.action)
        return animation_data.action, slot_identifier

    return None, ""


def _event_influence_is_keyed_for_event_ui(action: bpy.types.Action, slot_identifier: str, pose_bone: bpy.types.PoseBone, property_name: str) -> bool:
    if action is None or not slot_identifier or pose_bone is None or not property_name or property_name not in pose_bone:
        return False

    fcurves = utils.get_fcurves(action, slot_identifier)
    if fcurves is None:
        return False

    fcurve = fcurves.find(pose_bone.path_from_id(f'["{bpy.utils.escape_identifier(property_name)}"]'))
    return fcurve is not None and bool(fcurve.keyframe_points)


def _ensure_event_influence_pose_bone_property(pose_bone: bpy.types.PoseBone, property_name: str, default_value: float) -> None:
    if property_name not in pose_bone:
        pose_bone[property_name] = _round_event_influence_value(default_value)
    property_path = f'["{bpy.utils.escape_identifier(property_name)}"]'
    pose_bone.property_overridable_library_set(property_path, True)
    pose_bone.id_properties_ui(property_name).update(
        min=0.0,
        max=1.0,
        soft_min=0.0,
        soft_max=1.0,
        description="Animated influence used when exporting this animation event",
    )


def _draw_event_influence_property(layout, item, animation, context: bpy.types.Context, single_animation: bool = False, text: str = "Influence") -> None:
    layout.prop(item, 'event_value', text=text)

    property_name = _event_influence_property_name(item)
    if not property_name:
        return

    armature, pose_bone = _event_influence_pose_bone_for_event_ui(item, animation, context)
    if pose_bone is None:
        layout.label(text="Animated influence keys are stored on the root bone", icon='INFO')
        return

    action, slot_identifier = _event_influence_action_for_event_ui(animation, armature, single_animation)
    if _event_influence_is_keyed_for_event_ui(action, slot_identifier, pose_bone, property_name):
        _ensure_event_influence_pose_bone_property(pose_bone, property_name, item.event_value)
        layout.prop(pose_bone, f'["{property_name}"]', text="Keyed Influence")
        return

    op = layout.operator("nwo.key_event_influence_property", icon='KEY_HLT', text="Key Root Influence")
    op.single_animation = single_animation

PANELS_PROPS = [
    "scene_properties",
    "asset_editor",
    "sets_manager",
    "object_properties",
    "material_properties",
    "animation_manager",
    "tools",
    "help",
    "settings"
]

def bone_collection_bone_names(collection) -> set[str]:
    armature = collection.id_data
    if armature.is_editmode:
        # Collection.bones is unavailable while Blender uses edit bones.
        names = {bone.name for bone in armature.edit_bones if collection.name in bone.collections}
    else:
        names = {bone.name for bone in collection.bones}
    for child in getattr(collection, "children", ()):
        names.update(bone_collection_bone_names(child))

    return names

def selected_armature_bone_names(arm: bpy.types.Object) -> set[str]:
    if arm.mode == 'EDIT':
        return {bone.name for bone in arm.data.edit_bones if bone.select}

    return {bone.name for bone in arm.pose.bones if bone.select}

def grouped_bone_collections(collections: list):
    by_name = {collection.name: collection for collection in collections}
    grouped_names = set()
    for group_name, names in BONE_COLLECTION_UI_GROUPS:
        group = [by_name[name] for name in names if name in by_name]
        if group:
            grouped_names.update(collection.name for collection in group)
            yield group_name, group

    other = [collection for collection in collections if collection.name not in grouped_names]
    if other:
        yield "Other", other

def pose_control_group_name(prop_name: str) -> str:
    lower_name = prop_name.lower()
    if lower_name.startswith('pole twist '):
        return "Limb Twist"
    if lower_name.startswith(('grip ', 'spread ', 'thumb opposition')):
        return "Hand Posing"
    follows_root = is_root_follow_pose_control(prop_name)
    follows_ik = is_ik_pole_follow_pose_control(prop_name)
    is_ik = lower_name.startswith(("ik ", "ik_")) or lower_name.startswith("root_follow_ik")
    if "gun" in lower_name:
        return "Gun"
    if is_finger_curl_pose_control(prop_name):
        return "Finger Curl"
    if is_ik:
        if is_finger_ik_follow_pose_control(prop_name):
            return "Finger IK Follow"
        if is_finger_ik_pose_control(prop_name):
            return "Finger IK"
        if follows_ik:
            return "IK Pole Follow"
        if follows_root:
            return "IK Root Follow"
        return "IK Blend"
    if any(token in lower_name for token in ("head", "eye", "look")):
        return "Look"
    if follows_root:
        return "Root Follow"

    return "Other"

def is_ik_pole_follow_pose_control(prop_name: str) -> bool:
    lower_name = prop_name.lower()
    return (
        "pole target follows ik" in lower_name
        or "pole target follow ik" in lower_name
        or "pt follows ik" in lower_name
    )

def is_finger_ik_pose_control(prop_name: str) -> bool:
    lower_name = prop_name.lower()
    is_ik = lower_name.startswith(("ik ", "ik_"))
    return is_ik and any(token in lower_name for token in FINGER_IK_POSE_CONTROL_TOKENS)

def is_finger_ik_follow_pose_control(prop_name: str) -> bool:
    lower_name = prop_name.lower()
    return is_finger_ik_pose_control(prop_name) and (
        "follows ik hand" in lower_name
        or "follows hand" in lower_name
        or "follow ik hand" in lower_name
        or "follow hand" in lower_name
    )

def is_finger_curl_pose_control(prop_name: str) -> bool:
    lower_name = prop_name.lower()
    return lower_name.startswith(("finger curl", "finger_curl"))

def is_root_follow_pose_control(prop_name: str) -> bool:
    lower_name = prop_name.lower()
    return (
        "follows root" in lower_name
        or "follow root" in lower_name
        or "ignore root" in lower_name
        or "ignores root" in lower_name
        or "root_ignore" in lower_name
    )

def is_ik_blend_pose_control(prop_name: str) -> bool:
    lower_name = prop_name.lower()
    is_ik = lower_name.startswith("ik ") or lower_name.startswith("ik_")
    follows_root = is_root_follow_pose_control(prop_name)
    return (
        is_ik
        and not follows_root
        and not is_ik_pole_follow_pose_control(prop_name)
        and not is_finger_ik_follow_pose_control(prop_name)
    )

def has_snap_bake_pose_control(prop_name: str) -> bool:
    return pose_control_group_name(prop_name) not in {"Other", "Limb Twist", "Hand Posing"}

def pose_control_label(prop_name: str) -> str:
    return utils.formalise_string(prop_name)

def pose_control_sections(arm):
    """Include only sidebar sections supported by the active armature."""
    from ...tools.rigging.face_animation import face_controls

    sections = {}
    settings = arm.pose.bones.get('CTRL_settings')
    if settings is not None and arm.mode in {'OBJECT', 'POSE'}:
        groups = {}
        for key in sorted(settings.keys()):
            if not key.startswith(('_', 'Hand space')):
                groups.setdefault(pose_control_group_name(key), []).append(key)
        for name, group_names in (
            ('ik', ('IK Blend',)),
            ('look', ('Look', 'Gun')),
            ('follow', ('Limb Twist', 'IK Pole Follow', 'IK Root Follow', 'Root Follow')),
            ('other', ('Other',)),
        ):
            keys = [key for group in group_names for key in groups.get(group, ())]
            if keys:
                sections[name] = keys
        if 'follow' in sections:
            sections.setdefault('ik', [])
        if any(pb.bone.get('foundry_foot_roll') == 'control' for pb in arm.pose.bones):
            sections['feet'] = []
        hand_keys = [key for group in ('Hand Posing', 'Finger IK', 'Finger Curl', 'Finger IK Follow')
                     for key in groups.get(group, ())]
        if hand_keys or any(arm.pose.bones.get(name + side)
                            for name in ('IK_hand.', 'IK_wriste.') for side in ('L', 'R')):
            sections['hands'] = hand_keys
        if any(face_controls(arm)):
            sections['face'] = []
    if getattr(arm.data, 'collections_all', arm.data.collections):
        sections['collections'] = []
    return sections


def _cinematic_event_script_attachment(event):
    attachment_key = event.script_attachment
    if event.actor is None or attachment_key in {"", "NONE"}:
        return None

    for index, attachment in enumerate(event.actor.nwo.attachments):
        if (
            attachment_key == str(index + 1)
            or attachment_key == f"ATTACHMENT_{index}"
            or attachment_key == attachment.name
            or (attachment_key == "0" and index == 0)
        ):
            return attachment

    return None

def _cinematic_event_script_target_tag_path(event):
    attachment = _cinematic_event_script_attachment(event)
    if attachment is not None and attachment.attachment_type.strip():
        return utils.relative_path(attachment.attachment_type)

    if event.actor is not None and event.actor.nwo.cinematic_object.strip():
        return utils.relative_path(event.actor.nwo.cinematic_object)

    return ""

def _sidebar_name_split_factor(context):
    return sidebar.name_split_factor(context, workflow.PANEL_NAMES.values())


class NWO_FoundryPanelProps(bpy.types.Panel):
    bl_label = "Foundry"
    bl_idname = "NWO_PT_FoundryPanelProps"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    # bl_options = {'DEFAULT_CLOSED'}
    bl_category = "Foundry"

    #######################################
    # ADD MENU TOOLS
    
    @classmethod
    def poll(cls, context):
        return context.scene is not None and hasattr(context.scene, 'nwo')

    def draw(self, context):
        self.context = context
        layout = self.layout
        from ..window import is_foundry_window
        if is_foundry_window(context):
            from ..bar import foundry_toolbar
            foundry_toolbar(layout, context, standalone=True)
            layout.separator()
        if not utils.get_prefs().welcome_complete:
            from ...preferences import draw_foundry_welcome
            draw_foundry_welcome(layout)
            return
        if not startup.load_handler_complete:
            layout.operator('nwo.launch_foundry')
            return
        self.h4 = utils.get_game(use_external=False) in {'halo4', 'halo2a'}
        self.scene = context.scene
        self.scene_nwo = utils.get_scene_props()
        self.scene_nwo_export = utils.get_export_props()
        self.asset_type = self.scene_nwo.asset_type
        if self.scene_nwo.instance_proxy_running:    
            box = layout.box()
            ob = context.object
            if ob:
                box.label(text=f"Editing: {ob.name}")
                box2 = box.box()
                box2.label(text="Mesh Properties")
                self.draw_expandable_box(box.box(), self.scene_nwo, "mesh_properties", ob=ob)

            row = box.row()
            row.scale_y = 2
            row.operator("nwo.proxy_instance_cancel", text="Exit Proxy Edit Mode")
            return
        
        show_tab_names = not utils.get_prefs().sidebar_icons_only
        if show_tab_names:
            row = layout.split(factor=_sidebar_name_split_factor(context), align=True)
        else:
            row = layout.row(align=True)
        col1 = row.column(align=True)
        col2 = row.column(align=True)
        box = col1.box()
        for p in PANELS_PROPS:
            if p == "help":
                box = col1.box()
            elif p == "animation_manager":
                if not utils.poll_ui(('model', 'animation', 'camera_track_set', 'cinematic')):
                    continue
            
            row_icon = box.row(align=True)
            panel_active = getattr(self.scene_nwo, f"{p}_active")
            panel_pinned = getattr(self.scene_nwo, f"{p}_pinned")
            row_icon.scale_x = 1.0 if show_tab_names else 1.2
            row_icon.scale_y = 1.2
            tab_name = "Events" if p == 'animation_manager' and self.asset_type == 'cinematic' else workflow.PANEL_NAMES[p]
            row_icon.operator(
                "nwo.panel_set",
                text=tab_name if show_tab_names else "",
                icon_value=get_icon_id(f"category_{p}_pinned") if panel_pinned else get_icon_id(f"category_{p}"),
                emboss=panel_active,
                depress=panel_pinned,
            ).panel_str = p

            if panel_active:
                if p == 'animation_manager' and self.asset_type == 'cinematic':
                    panel_display_name = "Cinematic Events"
                else:
                    panel_display_name = f"{p.replace('_', ' ').title()}"
                panel_expanded = getattr(self.scene_nwo, f"{p}_expanded")
                self.box = col2.box()
                row_header = self.box.row(align=True)
                row_header.operator(
                    "nwo.panel_expand",
                    text=panel_display_name,
                    icon="TRIA_DOWN" if panel_expanded else "TRIA_RIGHT",
                    emboss=False,
                ).panel_str = p
                row_header.operator(
                    "nwo.panel_unpin",
                    text="",
                    icon="PINNED" if panel_pinned else "UNPINNED",
                    emboss=False,
                ).panel_str = p
                row_header.operator(
                    "nwo.open_foundry_window",
                    text="",
                    icon="WINDOW",
                    emboss=False,
                )

                if panel_expanded:
                    draw_panel = getattr(self, f"draw_{p}")
                    if callable(draw_panel):
                        draw_panel()

    def draw_scene_properties(self):
        box = self.box
        scene = self.scene

        col = box.column()
        row = col.row()
        col.scale_y = 1.5

        col.operator('nwo.scale_scene', text='Convert Scene Coordinates', icon='MOD_LENGTH')
        col.operator('nwo.transform_selected', text='Transform Selected Objects', icon='ORIENTATION_GLOBAL')
        if any(addon.module.split('.')[-1] == 'io_scene_halo' for addon in bpy.context.preferences.addons):
            col.separator()
            col.operator('nwo.convert_scene', text='Convert Toolset Scene', icon='TOOL_SETTINGS')
        col = box.column()
        col.scale_y = 1.25
        col.separator()
        col.label(text="Current Scene Convention")
        row = col.row()
        row.scale_y = 1.1
        row = col.row(heading="Scale")
        row.prop(self.scene_nwo, 'scale', text='Scale', expand=True)
        row = col.row(heading="Forward")
        row.prop(self.scene_nwo, "forward_direction", text="Forward", expand=True)
        row = col.row(align=True)
        row.prop(self.scene_nwo, "export_visible_only")
        row.prop(self.scene_nwo, "export_selected_only")
        # col.label(text="These settings describe the current scene.")
        # col.label(text="Use Convert Scene to preserve in-game placement.")
        col.label(text="Units Display")
        row = col.row()
        row.scale_y = 1.1
        row.prop(self.scene_nwo, 'scale_display', text=' ', expand=True)
        # if self.scene_nwo.scale_display == 'world_units':
        #     col.label(text="Display only: Blender length labels represent WU.")
        # else:
        #     col.label(text="Display only; exported size is unchanged.")
        
        col.label(text="Scene Project")
        row = col.row()
        row.scale_y = 1.1
        project = utils.get_project(use_external=False)
        row.menu("NWO_MT_ProjectChooser", text=project.name if project else 'Select Project',
                 icon_value=utils.project_icon(bpy.context))
        row.operator('nwo.workflow_project_settings', text='', icon='PREFERENCES')
        if project and project.game in {'halo1', 'halo2'}:
            col.label(text=f'Tags: {project.tags_directory}')
            col.label(text=f'Data: {project.data_directory}')
        
        if utils.nwo_asset_type() in ('model', 'scenario', 'sky'):
            col.label(text="File Collections")
            row = col.row()
            row.scale_y = 1.1
            row.operator("nwo.file_split", icon='LINKED')
            row.operator("nwo.file_aggregate", icon='UNLINKED')


    def draw_asset_editor(self):
        box = self.box
        if self.context.scene.get(PREVIEW_SOURCE):
            box.label(text='Physics Preview', icon='PHYSICS')
            box.label(text='Play the timeline to simulate.')
            box.label(text='Socket limits approximate game physics.')
            box.operator('nwo.clear_physics_preview', icon='LOOP_BACK')
            return
        nwo = self.scene_nwo
        project = utils.get_project(nwo.scene_project, use_external=False)
        col = box.column()
        row = col.row()
        row.scale_y = 1.5
        draw_asset_type_menu(row, nwo)
        col.separator()
        asset_name = nwo.asset_name
        
        row = col.row()
        row.scale_y = 1.5
        if asset_name:
            row.operator("nwo.new_asset", text=f"Copy {asset_name}", icon_value=get_icon_id("halo_asset")) 
            row.operator("nwo.clear_asset", text="", icon='X')
            
        else:
            row.scale_y = 1.5
            row.operator("nwo.new_asset", text="New Asset", icon_value=get_icon_id("halo_asset"))
        
        col.prop(nwo, "is_child_asset", text="Child Asset")

        rig = nwo.main_armature
        if (rig is not None and self.context.scene not in rig.users_scene
                and (nwo.asset_type == 'sky' or (nwo.is_child_asset and nwo.asset_type in {'model', 'animation'}))):
            self.draw_rig_ui(self.context, nwo)
        
        if nwo.is_child_asset:
            col.prop(nwo, "parent_asset")
            col.operator("nwo.open_parent_asset", icon='BLENDER')
            col.prop(nwo, "parent_sidecar")
            if nwo.asset_type == 'single_animation':
                if utils.uses_legacy_export(nwo.scene_project):
                    from ...single_animation import draw_settings
                    draw_settings(col, nwo)
                else:
                    col.prop(nwo, "animation_overlay")
                self.draw_rig_ui(self.context, nwo)
                self.draw_single_animation_events(nwo, box)
                self.draw_single_animation_nodes(nwo, box)
        elif nwo.asset_type == 'single_animation':
            if utils.uses_legacy_export(nwo.scene_project):
                from ...single_animation import draw_settings
                draw_settings(col, nwo)
            else:
                col.prop(nwo, "animation_overlay")
            self.draw_rig_ui(self.context, nwo)
            self.draw_single_animation_events(nwo, box)
            self.draw_single_animation_nodes(nwo, box)
        else:
            if nwo.asset_type == 'model':
                self.draw_rig_ui(self.context, nwo)
                self.draw_expandable_box(self.box.box(), nwo, 'output_tags')
                self.draw_expandable_box(self.box.box(), nwo, 'model', 'Model Tags')
            elif nwo.asset_type == 'multi_model' and project and project.game == 'halo2':
                col.prop(nwo, 'halo2_multi_model_type', expand=True)
                col.label(text='One asset per scene child collection')
                self.draw_output_tag(col, nwo, nwo.halo2_multi_model_type)
                
            elif nwo.asset_type == 'sky' and project and project.game not in {'halo1', 'halo2'}:
                box = self.box.box()
                col = box.column()
                col.use_property_split = True
                if project.game == 'halo4':
                    draw_tag_path(col, nwo, 'template_model', text='Model Template',
                                  asset_tag_path=utils.get_asset_tag('model'))
                if project.game in {'halo3', 'halo3odst', 'halo4'}:
                    draw_tag_path(col, nwo, 'template_scenery', text='Scenery Template',
                                  asset_tag_path=utils.get_asset_tag('scenery'))
                if project.game == 'reach':
                    col.prop(nwo, "sun_size")
                    col.prop(nwo, "sun_as_vmf_light")
                    col.separator()
                    col.prop(nwo, "sun_bounce_scale")
                    col.prop(nwo, "skylight_bounce_scale")
                    col.separator()
                col.operator("nwo.sky_generate", icon='LIGHT_SUN')
                
            if self.h4 and nwo.asset_type in ('model', 'sky'):
                self.draw_expandable_box(self.box.box(), nwo, 'lighting')
            
            if nwo.asset_type == "animation":
                box = self.box.box()
                col = box.column()
                col.use_property_split = True
                col.prop(nwo, "asset_animation_type")
                if is_camera_animation_graph(nwo):
                    if graph_path := utils.get_asset_animation_graph():
                        self.box.operator("nwo.open_foundation_tag", text="Open Animation Graph",
                                          icon_value=utils.get_tag_editor_icon_id()).tag_path = graph_path
                else:
                    self.draw_expandable_box(self.box.box(), nwo, 'animation_graph')
                    self.draw_rig_ui(self.context, nwo)
                
            elif nwo.asset_type == "scenario":
                self.draw_scenario_settings(self.box, nwo)
                
            elif nwo.asset_type == 'camera_track_set':
                box = self.box.box()
                col = box.column()
                col.operator('nwo.foundry_import', text="Import Camera Track", icon='IMPORT').scope = 'camera_track'
                col.prop(nwo, 'camera_track_camera', text="Camera")
                
            elif nwo.asset_type == 'particle_model':
                col.prop(nwo, 'particle_uses_custom_points')
                if utils.get_game(nwo.scene_project, use_external=False) == 'halo2':
                    draw_tag_path(col, nwo, 'template_particle_model')
            elif nwo.asset_type == 'decorator_set' and utils.get_game(nwo.scene_project, use_external=False) in {'halo2', 'halo3', 'halo3odst', 'halo4', 'halo2a'}:
                draw_tag_path(self.box.box(), nwo, 'template_decorator_set')
                
            elif nwo.asset_type == 'cinematic':
                box = self.box.box()
                box.label(text="Cinematic")
                classic = utils.get_game(nwo.scene_project, use_external=False) in {'halo1', 'halo2'}
                if classic:
                    playback = box.row(align=True)
                    playback.operator('nwo.haloscript_cinematic_action', text='Play Cinematic', icon='PLAY').action = 'PLAY'
                    playback.operator('nwo.haloscript_cinematic_action', text='Stop', icon='SNAP_FACE').action = 'STOP'
                else:
                    box.operator("nwo.refresh_cinematic_controls", icon='FILE_REFRESH')
                draw_tag_path(box, nwo, "cinematic_scenario")
                scenario_path = Path(utils.get_tags_path(), utils.relative_path(nwo.cinematic_scenario))
                scenario_exists = scenario_path.is_absolute() and scenario_path.is_file()
                if classic:
                    bsp = box.row(align=True)
                    bsp.enabled = scenario_exists
                    bsp.label(text='BSP')
                    bsp_name = Path(nwo.cinematic_bsp.replace('\\', '/')).stem
                    bsp.operator_menu_enum('nwo.select_cinematic_bsp', 'bsp', text=bsp_name or 'Keep Current BSP')
                col = box.column()
                col.operator("nwo.copy_scenario", icon='COPY_ID')
                row_import = col.row()
                row_import.enabled = scenario_exists
                row_import.operator("nwo.import_cinematic_scenario", icon='IMPORT')
                col.separator()
                if not classic:
                    row = col.row(align=True)
                    row.enabled = scenario_exists
                    row.prop(nwo, 'cinematic_zone_set')
                    row.operator_menu_enum("nwo.get_zone_sets", "zone_set", icon="DOWNARROW_HLT", text="")
                
                box_cin_set = box.box()
                box_cin_set.label(text="Cinematic Settings")
                col = box_cin_set.column()
                col.use_property_split = True
                project = utils.get_project(nwo.scene_project)
                if classic or (project and project.game in {'halo3', 'halo3odst', 'halo4'}):
                    col.prop(nwo, "cinematic_disable_letterbox")
                self.draw_script_field(col, nwo, "cinematic_header", "cinematic_header_text", "cinematic_header_use_text", "Header Script")
                self.draw_script_field(col, nwo, "cinematic_footer", "cinematic_footer_text", "cinematic_footer_use_text", "Footer Script")
                if not classic:
                    self.draw_script_field(col, nwo, "cinematic_skip_footer", "cinematic_skip_footer_text", "cinematic_skip_footer_use_text", "Skip Script")
                    col.separator()
                    col.prop(nwo, "cinematic_channel_type")
                    col.prop(nwo, "cinematic_easing_in_time")
                    col.prop(nwo, "cinematic_easing_out_time")
                    if project and project.game in {'halo3', 'halo3odst'}:
                        col.prop(nwo, "cinematic_fade_in_color")
                        col.prop(nwo, "cinematic_fade_in_time")
                        col.prop(nwo, "cinematic_fade_out_color")
                        col.prop(nwo, "cinematic_fade_out_time")
                    else:
                        draw_tag_path(col, nwo, "cinematic_transition_settings")
                    col.separator()
                    col.prop(nwo, "cinematic_bink_movie")
                    if self.h4:
                        col.prop(nwo, "cinematic_bink_movie_on_disc")
                    col.separator()
                    col.prop(nwo, "cinematic_outro")
                    if self.h4:
                        col.prop(nwo, "cinematic_extra_memory_bink")
                        col.prop(nwo, "cinematic_opaque_bink")
                        col.prop(nwo, "cinematic_dont_stretch_bink")
                        col.prop(nwo, "cinematic_dont_force_hologram_render")
                
                box_cin_scene = box.box()
                box_cin_scene.label(text="Cinematic Scenes")
                col = box_cin_scene.column()
                row = col.row()
                row.use_property_split = True
                row.prop(self.context.scene.nwo, 'cinematic_anchor', text="Scene Anchor") # specifically calling the current scene's nwo props
                col.operator('nwo.cinematic_anchor_offset', icon='PIVOT_CURSOR')
                col.separator()
                box_scene = col.box()
                # box_scene.label(text="Cinematic Scenes")
                row = box_scene.row()
                row.template_list(
                    "NWO_UL_CinematicScenes",
                    "",
                    nwo,
                    "cinematic_scenes",
                    nwo,
                    "active_cinematic_scene_index",
                )
                col_cin = row.column(align=True)
                col_cin.operator("nwo.cinematic_scene_new", text="", icon="ADD")
                col_cin.operator("nwo.cinematic_scene_remove", icon="REMOVE", text="")
                index = nwo.active_cinematic_scene_index
                cin_scene = nwo.cinematic_scenes[index] if 0 <= index < len(nwo.cinematic_scenes) else None
                if cin_scene is not None:
                    col_cin.separator()
                    col_cin.operator("nwo.cinematic_scene_move", text="", icon="TRIA_UP").direction = 'up'
                    col_cin.operator("nwo.cinematic_scene_move", icon="TRIA_DOWN", text="").direction = 'down'
                    col_cin.separator()
                    col_cin.operator("nwo.scene_switch", icon="SCENE_DATA", text="")
                    col_end = col.column()
                    col_end.use_property_split = True
                    col_end.prop(cin_scene, "name")
                    col_end.prop(cin_scene, "scene")
                    if not classic:
                        col_end.prop(cin_scene, "reset_object_lighting")
                    self.draw_script_field(col_end, cin_scene, "header", "header_text", "header_use_text", "Header Script")
                    self.draw_script_field(col_end, cin_scene, "footer", "footer_text", "footer_use_text", "Footer Script")
                if not classic:
                    self.draw_cinematic_extra_cameras(box, self.context.scene.nwo)

            
            # if nwo.asset_type in {'model', 'sky', 'scenario', 'animation', 'cinematic'}:
            #     self.draw_expandable_box(self.box.box(), nwo, "child_assets", panel_display_name="Child Assets" if nwo.asset_type != 'cinematic' else "Other Cinematic Scenes")
            
    def draw_single_animation_nodes(self, nwo, box):
        box = box.box()
        col = box.column()
        col.label(text="Animation Nodes")
        row = col.row()
        rows = 3
        row.template_list(
            "NWO_UL_AnimProps_Node",
            "",
            nwo,
            "animation_nodes",
            nwo,
            "active_animation_node_index",
            rows=rows,
        )
        col = row.column(align=True)
        col.operator("nwo.single_add_animation_node", text="", icon="ADD")
        col.operator("nwo.single_remove_animation_node", icon="REMOVE", text="")
        
        if nwo.animation_nodes:
            node = nwo.animation_nodes[nwo.active_animation_node_index]
            col = box.column()
            ob = self.context.object
            if not ob or ob.type != 'ARMATURE':
                return col.label(text="Select Armature to set node bone")
            col.prop_search(node, "name", ob.pose, 'bones', results_are_suggestions=True, icon='BONE_DATA')
            col.prop(node, "node_type", expand=True)
            
    def draw_single_animation_events(self, nwo, box):
        box = box.box()
        row = box.row()
        row.label(text="Animation Events")
        row = box.row()
        rows = 4
        row.template_list(
            "NWO_UL_AnimProps_Events",
            "",
            nwo,
            "animation_events",
            nwo,
            "active_animation_event_index",
            rows=rows,
        )

        col = row.column(align=True)
        col.operator("nwo.single_animation_event_list_add", icon="ADD", text="")
        col.operator("nwo.single_animation_event_list_remove", icon="REMOVE", text="")

        if nwo.animation_events:
            item = nwo.animation_events[nwo.active_animation_event_index]
            # row = layout.row()
            # row.prop(item, "name") # debug only
            flow = box.grid_flow(
                row_major=True,
                columns=0,
                even_columns=True,
                even_rows=False,
                align=False,
            )
            col = flow.column()
            col.use_property_split = True
            col.prop(item, "event_type")
            if item.event_type == '_connected_geometry_animation_event_type_frame':
                row = col.row()
                if utils.get_game() != 'halo1':
                    row.prop(item, 'multi_frame', expand=True)
                if item.multi_frame == "range":
                    row = col.row(align=True)
                    row.prop(item, "frame_frame", text="Frame Start")
                    row.operator("nwo.animation_event_set_frame", text="", icon="KEYFRAME_HLT").prop_to_set = "frame_frame"
                    row = col.row(align=True)
                    row.prop(item, "frame_range", text="Frame End")
                    row.operator("nwo.animation_event_set_frame", text="", icon="KEYFRAME_HLT").prop_to_set = "frame_range"
                else:
                    row = col.row(align=True)
                    row.prop(item, "frame_frame")
                    row.operator("nwo.animation_event_set_frame", text="", icon="KEYFRAME_HLT").prop_to_set = "frame_frame"
                    
                col.prop(item, "frame_name", text="Event")
                
                
                if item.event_data:
                    box = box.box()
                    row = box.row()
                    row.label(text="Animation Event Data")
                    row = box.row()
                    rows = 3
                    row.template_list(
                        "NWO_UL_AnimProps_EventsData",
                        "",
                        item,
                        "event_data",
                        item,
                        "active_event_data_index",
                        rows=rows,
                    )
                    col = row.column(align=True)
                    col.operator("nwo.single_add_animation_event_data", icon="ADD", text="")
                    col.operator("nwo.single_remove_animation_event_data", icon="REMOVE", text="")
                    
                    data = item.event_data[item.active_event_data_index]
                    
                    col = box.column()
                    col.separator()
                    col.use_property_split = True
                    row = col.row()
                    row.use_property_split = False
                    row.prop(data, "data_type", expand=True)
                    col.separator()
                    col.prop(data, "frame_offset")
                    col.separator()
                    if data.data_type == 'DIALOGUE':
                        col.prop(data, "dialogue_event")
                        if capabilities.event_data_property_supported(utils.get_game(), 'damage_effect_reporting_type', data.data_type):
                            col.prop(data, "damage_effect_reporting_type")
                    else:
                        if data.data_type == 'EFFECT':
                            draw_tag_path(col, data, "event_effect_tag")
                            if capabilities.event_data_property_supported(utils.get_game(), 'damage_effect_reporting_type', data.data_type):
                                col.prop(data, 'damage_effect_reporting_type')
                            if capabilities.event_data_property_supported(utils.get_game(), 'marker', data.data_type):
                                col.prop(data, "marker")
                            if capabilities.event_data_property_supported(utils.get_game(), 'marker_name', data.data_type):
                                col.prop(data, "marker_name")
                        else:
                            draw_tag_path(col, data, "event_sound_tag")
                            if capabilities.event_data_property_supported(utils.get_game(), 'marker', data.data_type):
                                col.prop(data, "marker")
                            if capabilities.event_data_property_supported(utils.get_game(), 'marker_name', data.data_type):
                                col.prop(data, "marker_name")
                        col.separator()
                        if self.h4:
                            draw_tag_path(col, data, "event_model")
                            col.prop(data, "variant")
                        col.separator()
                        if capabilities.event_data_property_supported(utils.get_game(), 'flag_allow_on_player', data.data_type):
                            col.prop(data, "flag_allow_on_player")
                        if capabilities.event_data_property_supported(utils.get_game(), 'flag_left_arm_only', data.data_type):
                            col.prop(data, "flag_left_arm_only")
                        if capabilities.event_data_property_supported(utils.get_game(), 'flag_right_arm_only', data.data_type):
                            col.prop(data, "flag_right_arm_only")
                        if capabilities.event_data_property_supported(utils.get_game(), 'flag_first_person_only', data.data_type):
                            col.prop(data, "flag_first_person_only")
                        if capabilities.event_data_property_supported(utils.get_game(), 'flag_third_person_only', data.data_type):
                            col.prop(data, "flag_third_person_only")
                        if capabilities.event_data_property_supported(utils.get_game(), 'flag_forward_only', data.data_type):
                            col.prop(data, "flag_forward_only")
                        if capabilities.event_data_property_supported(utils.get_game(), 'flag_reverse_only', data.data_type):
                            col.prop(data, "flag_reverse_only")
                        if capabilities.event_data_property_supported(utils.get_game(), 'flag_fp_no_aged_weapons', data.data_type):
                            col.prop(data, "flag_fp_no_aged_weapons")
                        _draw_event_data_recovery(col, data, utils.get_game())
                else:
                    box.operator("nwo.single_add_animation_event_data", icon="ADD", text="Add Event Data")
                
            elif (
                item.event_type
                == "_connected_geometry_animation_event_type_wrinkle_map"
            ):
                row = col.row(align=True)
                col.prop(item, "wrinkle_map_face_region", text="Face Region")
                _draw_event_influence_property(col, item, nwo, self.context, single_animation=True, text="Wrinkle Map Factor")
                # col.prop(item, "name", text="Event Name")
            elif (
                item.event_type
                == "_connected_geometry_animation_event_type_import"
            ):
                row = col.row(align=True)
                row.prop(item, "frame_frame", text="Frame")
                row.operator("nwo.animation_event_set_frame", text="", icon="KEYFRAME_HLT").prop_to_set = "frame_frame"
                col.prop(item, "import_name")
            elif item.event_type.startswith('_connected_geometry_animation_event_type_ik'):
                valid_ik_chains = [chain for chain in nwo.ik_chains if chain.start_node and chain.effector_node]
                if not valid_ik_chains:
                    col.label(text='Add IK Chains in the Asset Editor tab', icon='ERROR')
                    return
                col.prop(item, "ik_chain")
                # col.prop(item, "ik_active_tag")
                # col.prop(item, "ik_target_tag")
                col.prop(item, "ik_target_marker", icon_value=get_icon_id('marker'))
                col.prop(item, "ik_game_marker_name")
                col.prop(item, "ik_target_usage")
                _draw_event_influence_property(col, item, nwo, self.context, single_animation=True, text="IK Influence")
                # col.prop(item, "name", text="Event Name")
                col.prop(item, 'ik_pole_vector')
                # col.operator("nwo.preview_ik_event", text="Toggle IK Preview", icon='CON_KINEMATIC').single_animation = True
                # col.prop(item, "ik_proxy_target_id")
                # col.prop(item, "ik_pole_vector_id")
                # col.prop(item, "ik_effector_id")
            elif (
                item.event_type
                == "_connected_geometry_animation_event_type_object_function"
            ):
                col.prop(item, "object_function_name")
                if item.object_function_name == CUSTOM_OBJECT_FUNCTION:
                    col.prop(item, "object_function_custom_name")
                _draw_event_influence_property(col, item, nwo, self.context, single_animation=True, text="Function Value")
                # col.prop(item, "name", text="Event Name")
            elif (
                item.event_type
                == "_connected_geometry_animation_event_type_import"
            ):
                col.prop(item, "frame_frame")
                col.prop(item, "import_name")
    
    def draw_expandable_box(self, box: bpy.types.UILayout, nwo, name, panel_display_name='', ob=None, material=None, *, compact=False):
        if not panel_display_name:
            panel_display_name = f"{name.replace('_', ' ').title()}"
        panel_expanded = getattr(nwo, f"{name}_expanded")
        row_header = box.row(align=True)
        row_header.alignment = 'LEFT'
        row_header.operator(
            "nwo.panel_expand",
            text=panel_display_name,
            icon="TRIA_DOWN" if panel_expanded else "TRIA_RIGHT",
            emboss=False,
        ).panel_str = name

        if panel_expanded:
            draw_panel = getattr(self, f"draw_{name}")
            if callable(draw_panel):
                if compact:
                    row = box.row()
                    row.separator()
                    box = row.column()
                if ob:
                    draw_panel(box, ob)
                elif material:
                    draw_panel(box, material)
                else:
                    draw_panel(box, nwo)
                if compact:
                    box.separator(factor=0.5)
                    
                return panel_expanded
            
        return False

    def draw_script_field(self, layout: bpy.types.UILayout, prop_group, script_prop: str, text_prop: str, use_text_prop: str, label: str):
        row = layout.row(align=True)
        row.prop(prop_group, text_prop if getattr(prop_group, use_text_prop) else script_prop)
        row.prop(prop_group, use_text_prop, text="", icon='TEXT', toggle=True)

    def draw_scenario_settings(self, layout: bpy.types.UILayout, nwo):
        layout.prop(nwo, 'scenario_authoring_all', text="Author All Scenario Data in Blender")
        layout.prop(nwo, 'scenario_export_all_on_save')
        layout.separator(factor=0.5)
        layout.row(align=True).prop(nwo, 'scenario_settings_tab', expand=True)
        layout.separator(factor=0.5)

        match nwo.scenario_settings_tab:
            case 'setup':
                sections = [('scenario', "Scenario & Skies")]
            case 'content':
                sections = [
                    ('scenario_objects', "Objects"),
                    ('scenario_metadata', "Markers & Cameras"),
                    ('decals', "Decals"),
                    ('decorators', "Decorators"),
                ]
                game = utils.get_game(nwo.scene_project, use_external=False)
                if capabilities.supports(game, 'structure_metadata'):
                    sections.append(('structure_metadata', "Structure Metadata"))
                if self.h4:
                    sections.append(('prefabs', "Prefabs"))
            case 'lighting':
                sections = [('lighting', "Lightmapping & Lights")]
                game = utils.get_game(nwo.scene_project, use_external=False)
                if capabilities.supports(game, 'airprobes'):
                    sections.append(('airprobes', "Airprobes"))

        for name, label in sections:
            self.draw_expandable_box(layout.column(align=True), nwo, name, label, compact=True)
    
    def draw_scenario_objects(self, box: bpy.types.UILayout, nwo):
        from ...tags.scenario_objects import object_types, authoring_property
        project = utils.get_project(nwo.scene_project)
        box.label(text="Authored in Blender")
        grid = box.grid_flow(row_major=True, columns=0, even_columns=True, align=True)
        for block, *_ in object_types(project.game if project else 'reach'):
            grid.prop(nwo, authoring_property(block), text=block.title())
        box.operator('nwo.refresh_scenario_objects', icon='FILE_REFRESH')
        box.prop(nwo, 'scenario_objects_export_on_save', text="Export on Save")

    def draw_scenario(self, box: bpy.types.UILayout, nwo):
        tag_path = utils.get_asset_tag(".scenario")
        if tag_path:
            box.operator('nwo.open_foundation_tag', icon_value=utils.get_tag_editor_icon_id(), text="Open Scenario Tag").tag_path = tag_path
        col = box.column()
        col.use_property_split = False
        col.label(text="Scenario Template")
        draw_tag_path(col, nwo, "template_scenario", text="")
        col.prop(nwo, "scenario_auto_bsp_by_origin")
        col.separator()
        col.label(text="Skies")
        col.prop(nwo, "skies_authored_from_blender", text="Author in Blender")
        row = col.row()
        row.template_list("NWO_UL_ScenarioSkies", "", nwo, "scenario_skies", nwo, "active_scenario_sky_index", rows=3)
        buttons = row.column(align=True)
        buttons.operator("nwo.scenario_sky_add", text="", icon='ADD')
        buttons.operator("nwo.scenario_sky_remove", text="", icon='REMOVE')
        buttons.separator()
        buttons.operator("nwo.scenario_sky_move", text="", icon='TRIA_UP').direction = -1
        buttons.operator("nwo.scenario_sky_move", text="", icon='TRIA_DOWN').direction = 1
        if nwo.scenario_skies:
            index = min(max(nwo.active_scenario_sky_index, 0), len(nwo.scenario_skies) - 1)
            sky = nwo.scenario_skies[index]
            row = col.row(align=True)
            row.use_property_split = True
            row.prop(sky, "path", text="Sky Tag")
            row.operator("nwo.get_tags_list", icon="VIEWZOOM", text="").list_type = "sky_path"
            row.operator("nwo.tag_explore", icon="FILE_FOLDER", text="").prop = "sky_path"
            row = col.row(align=True)
            row.operator("nwo.scenario_sky_import", icon='IMPORT')
            row.operator("nwo.scenario_sky_remove_imported", icon='TRASH')
        col.operator("nwo.scenario_skies_update", text="Update Scenario Skies", icon_value=get_icon_id('sky'))
        
    def draw_decals(self, box: bpy.types.UILayout, nwo):
        box.prop(nwo, "decals_from_blender", text="Author in Blender")
        if nwo.decals_from_blender:
            box.operator("nwo.export_decals", icon='EXPORT')
            box.prop(nwo, "decals_export_on_save", text="Export on Save")

    def draw_decorators(self, box: bpy.types.UILayout, nwo):
        box.operator('nwo.create_decorator_cloud', icon='OUTLINER_OB_POINTCLOUD')
        box.prop(nwo, "decorators_from_blender", text="Author in Blender")
        if self.h4:
            row = box.row(align=True)
            row.prop(nwo, "decorators_from_blender_child_scenario", text="Child Scenario")
            row.operator('nwo.select_child_scenario', text='', icon='VIEWZOOM').scene_property = 'decorators_from_blender_child_scenario'
        if not nwo.decorators_from_blender:
            return
        box.operator("nwo.export_decorators", icon='EXPORT')
        box.prop(nwo, "decorators_export_on_save", text="Export on Save")

    def draw_scenario_metadata(self, box: bpy.types.UILayout, nwo):
        from ...props.scenario_authoring import metadata_properties, scenario_metadata_enabled
        box.label(text="Authored in Blender")
        for prop in metadata_properties(nwo):
            box.prop(nwo, prop, text=prop.removesuffix('_from_blender').replace('_', ' ').title())
        if scenario_metadata_enabled(nwo):
            box.operator('nwo.export_scenario_metadata', icon='EXPORT')
            box.prop(nwo, 'scenario_metadata_export_on_save', text="Export on Save")

    def draw_structure_metadata(self, box: bpy.types.UILayout, nwo):
        box.operator('nwo.export_structure_metadata', icon='EXPORT')
        box.prop(nwo, 'structure_metadata_export_on_save', text="Export on Save")

    def draw_airprobes(self, box: bpy.types.UILayout, nwo):
        box.prop(nwo, "airprobes_from_blender", text="Author in Blender")
        if not nwo.airprobes_from_blender:
            return
        box.operator("nwo.export_airprobes", icon='EXPORT')
        box.prop(nwo, "airprobes_export_on_save", text="Export on Save")
        
    def draw_lighting(self, box: bpy.types.UILayout, nwo):
        scene_nwo_export = self.scene_nwo_export
        project = utils.get_project(nwo.scene_project)
        game = utils.get_game(nwo.scene_project, use_external=False)
        _, asset_name = utils.get_asset_info()
        if self.asset_type == 'scenario':
            lighting_name = "Lightmap Scenario"
        else:
            lighting_name = "Lightmap Model"
        
        if capabilities.supports(game, 'lighting_info'):
            box_lights = box.column() if self.asset_type == 'scenario' else box.box()
            box_lights.label(text="Lights")
            box_lights.operator("nwo.export_lights", icon='EXPORT')
            box_lights.prop(nwo, "lights_export_on_save")
            box_lights.separator()
            if self.asset_type == 'scenario':
                tag_paths = utils.get_asset_tags(".scenario_structure_lighting_info")
                if tag_paths:
                    for path in tag_paths:
                        name = path.with_suffix("").name
                        if name.startswith(asset_name):
                            name = name[len(asset_name) + 1:]
                        box_lights.operator('nwo.open_foundation_tag', icon_value=utils.get_tag_editor_icon_id(), text=f"Open {name} Lighting Tag").tag_path = str(path)
            else:
                tag_path = utils.get_asset_tag(".scenario_structure_lighting_info")
                if tag_path:
                    box.operator('nwo.open_foundation_tag', icon_value=utils.get_tag_editor_icon_id(), text=f"Open Lighting Tag").tag_path = tag_path
        
        box_lightmapping = box.column() if self.asset_type == 'scenario' else box.box()
        box_lightmapping.label(text="Lightmapping")
        if self.asset_type == "scenario":
            draw_lightmap_settings(box_lightmapping, scene_nwo_export)
                    
        box_lightmapping.operator('nwo.lightmap', text=lighting_name, icon='LIGHT_SUN')
        if self.asset_type == "scenario":
            from ...tools.scenario.lightmap_charts import draw_panel
            draw_panel(box_lightmapping, bpy.context)
    
    def draw_prefabs(self, box: bpy.types.UILayout, nwo):
        box.operator("nwo.export_prefabs", icon='EXPORT')
        box.prop(nwo, "prefabs_export_on_save", text="Export on Save")
    
    # def draw_zone_sets(self, box: bpy.types.UILayout, nwo):
    #     row = box.row()
    #     rows = 4
    #     row.template_list(
    #         "NWO_UL_ZoneSets",
    #         "",
    #         nwo,
    #         "zone_sets",
    #         nwo,
    #         "zone_sets_active_index",
    #         rows=rows,
    #     )
    #     col = row.column(align=True)
    #     col.operator("nwo.zone_set_add", text="", icon="ADD")
    #     col.operator("nwo.zone_set_remove", icon="REMOVE", text="")
    #     col.separator()
    #     col.operator("nwo.remove_existing_zone_sets", icon="X", text="")
    #     col.separator()
    #     col.operator("nwo.zone_set_move", text="", icon="TRIA_UP").direction = 'up'
    #     col.operator("nwo.zone_set_move", icon="TRIA_DOWN", text="").direction = 'down'
    #     if not nwo.zone_sets:
    #         return
    #     zone_set = nwo.zone_sets[nwo.zone_sets_active_index]
    #     box.label(text=f"Zone Set BSPs")
    #     if zone_set.name.lower() == "default":
    #         return box.label(text="All BSPs included in Zone Set")
    #     grid = box.grid_flow()
    #     grid.scale_x = 0.8
    #     max_index = 31 if self.h4 else 15
    #     bsps = [region.name for region in nwo.regions_table]
    #     for index, bsp in enumerate(bsps):
    #         if index >= max_index:
    #             break
    #         if bsp.lower() != "shared":
    #             grid.prop(zone_set, f"bsp_{index}", text=bsp)
                
    def draw_child_assets(self, box: bpy.types.UILayout, nwo):
        box.operator("nwo.new_child_asset", text="New Child Asset" if self.asset_type != 'cinematic' else "New Cinematic Scene", icon='NEWFOLDER')
        row = box.row()
        row.template_list(
            "NWO_UL_ChildAsset",
            "",
            nwo,
            "child_assets",
            nwo,
            "active_child_asset_index",
        )
        col = row.column(align=True)
        col.operator("nwo.add_child_asset", text="", icon="ADD")
        col.operator("nwo.remove_child_asset", icon="REMOVE", text="")
        col.separator()
        col.operator("nwo.move_child_asset", text="", icon="TRIA_UP").direction = 'up'
        col.operator("nwo.move_child_asset", icon="TRIA_DOWN", text="").direction = 'down'
        if nwo.child_assets and nwo.active_child_asset_index > -1:
            row = box.row()
            row.operator("nwo.open_child_asset", icon='BLENDER')
    
    def draw_output_tags(self, box: bpy.types.UILayout, nwo):
        col = box.column()
        if nwo.asset_type == "model":
            project = utils.get_project(nwo.scene_project)
            game = utils.get_game(nwo.scene_project, use_external=False)
            row = col.grid_flow(
                row_major=True,
                columns=0,
                even_columns=True,
                even_rows=True,
                align=True,
            )
            row.scale_x = 0.65
            row.scale_y = 1.3

            if game != 'halo1':
                row.prop(
                    nwo,
                    "output_crate",
                    # text="",
                    icon_value=get_icon_id("crate"),
                )
            row.prop(
                nwo,
                "output_scenery",
                # text="",
                icon_value=get_icon_id("scenery"),
            )
            if game not in {'halo1', 'halo2'}:
                row.prop(
                    nwo,
                    "output_effect_scenery",
                    text="Effect",
                    icon_value=get_icon_id("effect_scenery"),
                )

            row.prop(
                nwo,
                "output_device_control",
                text="Control",
                icon_value=get_icon_id("device_control"),
            )
            row.prop(
                nwo,
                "output_device_machine",
                text="Machine",
                icon_value=get_icon_id("device_machine"),
            )
            if game not in {'halo1', 'halo2'}:
                row.prop(
                    nwo,
                    "output_device_terminal",
                    text="Terminal",
                    icon_value=get_icon_id("device_terminal"),
                )
            if utils.is_corinth(self.context):
                row.prop(
                    nwo,
                    "output_device_dispenser",
                    text="Dispenser",
                    icon_value=get_icon_id("device_dispenser"),
                )

            row.prop(
                nwo,
                "output_biped",
                # text="",
                icon_value=get_icon_id("biped"),
            )
            row.prop(
                nwo,
                "output_creature",
                # text="",
                icon_value=get_icon_id("creature"),
            )
            if game not in {'halo1', 'halo2'}:
                row.prop(
                    nwo,
                    "output_giant",
                    # text="",
                    icon_value=get_icon_id("giant"),
                )

            row.prop(
                nwo,
                "output_vehicle",
                # text="",
                icon_value=get_icon_id("vehicle"),
            )
            row.prop(
                nwo,
                "output_weapon",
                # text="",
                icon_value=get_icon_id("weapon"),
            )
            row.prop(
                nwo,
                "output_equipment",
                # text="",
                icon_value=get_icon_id("equipment"),
            )
            
            col.separator()
            if game != 'halo1' and nwo.output_crate:
                self.draw_crate(col, nwo)
            if nwo.output_scenery:
                self.draw_scenery(col, nwo)
            if game not in {'halo1', 'halo2'} and nwo.output_effect_scenery:
                self.draw_effect_scenery(col, nwo)
            if nwo.output_device_control:
                self.draw_device_control(col, nwo)
            if nwo.output_device_machine:
                self.draw_device_machine(col, nwo)
            if game not in {'halo1', 'halo2'} and nwo.output_device_terminal:
                self.draw_device_terminal(col, nwo)
            if utils.is_corinth(self.context) and nwo.output_device_dispenser:
                self.draw_device_dispenser(col, nwo)
            if nwo.output_biped:
                self.draw_biped(col, nwo)
            if nwo.output_creature:
                self.draw_creature(col, nwo)
            if game not in {'halo1', 'halo2'} and nwo.output_giant:
                self.draw_giant(col, nwo)
            if nwo.output_vehicle:
                self.draw_vehicle(col, nwo)
            if nwo.output_weapon:
                self.draw_weapon(col, nwo)
            if nwo.output_equipment:
                self.draw_equipment(col, nwo)
            ai_kinds = ("actor", "actor_variant") if game == "halo1" else ("character", "style")
            for kind in ("character", "actor", "actor_variant", "style"):
                if kind in ai_kinds or getattr(nwo, "template_" + kind):
                    draw_tag_path(col, nwo, "template_" + kind, text=kind.replace("_", " ").title(),
                                  asset_tag_path=utils.get_asset_tag(kind) if kind in ai_kinds else None)
        
    def draw_output_tag(self, box: bpy.types.UILayout, nwo, tag_type: str):
        template_name = f"template_{tag_type}"
        draw_tag_path(box, nwo, template_name, text=tag_type.replace('_', ' ').title(),
                      asset_tag_path=utils.get_asset_tag(tag_type))
        from ...tags.imported_templates import foreign_origin
        if utils.valid_nwo_asset(self.context) and getattr(nwo, template_name) and not foreign_origin(nwo, template_name, utils.get_game()):
            box.operator('nwo.load_template', icon='DUPLICATE').tag_type = tag_type
        
    def draw_crate(self, box: bpy.types.UILayout, nwo):
        self.draw_output_tag(box, nwo,'crate')
        
    def draw_scenery(self, box: bpy.types.UILayout, nwo):
        self.draw_output_tag(box, nwo,'scenery')
        
    def draw_crate(self, box: bpy.types.UILayout, nwo):
        self.draw_output_tag(box, nwo,'crate')
        
    def draw_effect_scenery(self, box: bpy.types.UILayout, nwo):
        self.draw_output_tag( box, nwo,'effect_scenery')
        
    def draw_device_control(self, box: bpy.types.UILayout, nwo):
        self.draw_output_tag(box, nwo,'device_control')
        
    def draw_device_machine(self, box: bpy.types.UILayout, nwo):
        self.draw_output_tag(box, nwo,'device_machine')
        
    def draw_device_terminal(self, box: bpy.types.UILayout, nwo):
        self.draw_output_tag(box, nwo,'device_terminal')
        
    def draw_device_dispenser(self, box: bpy.types.UILayout, nwo):
        self.draw_output_tag(box, nwo,'device_dispenser')
        
    def draw_biped(self, box: bpy.types.UILayout, nwo):
        self.draw_output_tag(box, nwo,'biped')
        
    def draw_creature(self, box: bpy.types.UILayout, nwo):
        self.draw_output_tag(box, nwo,'creature')
        
    def draw_giant(self, box: bpy.types.UILayout, nwo):
        self.draw_output_tag(box, nwo,'giant')
        
    def draw_vehicle(self, box: bpy.types.UILayout, nwo):
        self.draw_output_tag(box, nwo,'vehicle')
        
    def draw_weapon(self, box: bpy.types.UILayout, nwo):
        self.draw_output_tag(box, nwo,'weapon')
        box.prop(nwo, "use_as_fp_render_model")
        
    def draw_equipment(self, box: bpy.types.UILayout, nwo):
        self.draw_output_tag(box, nwo,'equipment')
                
    def draw_model(self, box: bpy.types.UILayout, nwo):
        project = utils.get_project()
        halo1 = project is not None and project.game == 'halo1'
        if not halo1:
            draw_tag_path(box, nwo, "template_model", text="Model", asset_tag_path=utils.get_asset_tag(".model"))
            from ...tags.imported_templates import foreign_origin
            if utils.valid_nwo_asset(self.context) and nwo.template_model and not foreign_origin(nwo, 'template_model', utils.get_game()):
                box.operator('nwo.load_template', icon='DUPLICATE').tag_type = 'model'
        self.draw_render_model(box, nwo)
        self.draw_collision_model(box, nwo)
        self.draw_animation_graph(box, nwo, compact=True)
        self.draw_physics_model(box, nwo)
        box.prop(nwo, "copy_referenced_tags")
        if not halo1 and nwo.asset_type == "model":
            box.prop(nwo, "export_attached_objects")
    
    def draw_render_model(self, box: bpy.types.UILayout, nwo):
        col = box.column()
        project = utils.get_project()
        halo1 = project is not None and project.game == 'halo1'
        draw_tag_path(col, nwo, "template_render_model", text="Model" if halo1 else "Render",
                      asset_tag_path=utils.get_asset_render_model())
    
    def draw_collision_model(self, box: bpy.types.UILayout, nwo):
        col = box.column()
        draw_tag_path(col, nwo, "template_collision_model", text="Collision", asset_tag_path=utils.get_asset_collision_model())
    
    def draw_animation_graph(self, box: bpy.types.UILayout, nwo, compact=False):
        col = box.column()
        draw_tag_path(col, nwo, "template_model_animation_graph", text="Animation", asset_tag_path=utils.get_asset_animation_graph())
        if not compact:
            self.draw_animation_graph_settings(col, nwo)
            if nwo.main_armature:
                self.draw_expandable_box(col.box(), nwo, 'animation_copies')

    def draw_animation_graph_settings(self, box: bpy.types.UILayout, nwo):
        col = box.column()
        col.separator()
        if utils.get_game() != 'halo1':
            draw_tag_path(col, nwo, "parent_animation_graph", set_row_split=True)
        elif nwo.parent_animation_graph:
            recovery = col.column()
            recovery.alert = True
            draw_tag_path(recovery, nwo, "parent_animation_graph", text="Unsupported Parent Graph (clear)")
        project = utils.get_project(nwo.scene_project)
        row = col.row()
        row.use_property_split = True
        if project and project.game == 'halo1':
            row.prop(nwo, "compress_all_animations")
            row = col.row()
            row.use_property_split = True
            row.prop(nwo, "force_idle_compression")
        else:
            row.prop(nwo, "forced_animation_compression")
        row = col.row()
        row.use_property_split = True
        row.prop(nwo, "frame_events_from_blender")
        project = utils.get_project(nwo.scene_project)
        if project and project.game not in {'halo1', 'halo2', 'halo3', 'halo3odst'}:
            frame_events_tag_path = utils.get_asset_tag(".frame_event_list")
            if frame_events_tag_path:
                row.operator('nwo.open_foundation_tag', icon_value=utils.get_tag_editor_icon_id(), text="").tag_path = frame_events_tag_path
        if project and project.game in {'halo1', 'halo2', 'halo3', 'halo3odst'}:
            row = col.row()
            row.use_property_split = True
            row.prop(nwo, "blend_screens_from_blender")
        elif project and project.game in {'reach', 'halo4', 'halo2a'}:
            col.prop(nwo, "setup_overlay_groups")
            overlay = col.column()
            overlay.enabled = nwo.setup_overlay_groups
            overlay.prop(nwo, "overlay_group_profile")
            overlay.prop(nwo, "overlay_group_overrides")
            overlay.operator('nwo.preview_overlay_groups', icon='VIEWZOOM')
        # if self.h4:
        #     self.draw_expandable_box(box.box(), nwo, 'animation_composites')

    
    def draw_physics_model(self, box: bpy.types.UILayout, nwo):
        col = box.column()
        draw_tag_path(col, nwo, "template_physics_model", text="Physics", asset_tag_path=utils.get_asset_physics_model())
    
    # def draw_model_overrides(self, box: bpy.types.UILayout, nwo):
    #     asset_dir, asset_name = utils.get_asset_info()
    #     self_path = str(Path(asset_dir, asset_name))
    #     everything_overidden = nwo.template_render_model and nwo.template_collision_model and nwo.template_model_animation_graph and nwo.template_physics_model
    #     if everything_overidden:
    #         box.alert = True
    #     col = box.column()
    #     row = col.row(align=True)
    #     if nwo.render_model_path and utils.dot_partition(nwo.render_model_path) == self_path:
    #         row.alert = True
    #         row.label(icon='ERROR')
            
    #     row.prop(nwo, "render_model_path", text="Render", icon_value=get_icon_id("tags"))
    #     row.operator("nwo.get_tags_list", icon="VIEWZOOM", text="").list_type = "render_model_path"
    #     row.operator("nwo.tag_explore", text="", icon="FILE_FOLDER").prop = 'render_model_path'
    #     row = col.row(align=True)
    #     row.prop(nwo, "collision_model_path", text="Collision", icon_value=get_icon_id("tags"))
    #     row.operator("nwo.get_tags_list", icon="VIEWZOOM", text="").list_type = "collision_model_path"
    #     row.operator("nwo.tag_explore", text="", icon="FILE_FOLDER").prop = 'collision_model_path'
    #     row = col.row(align=True)
    #     row.prop(nwo, "animation_graph_path", text="Animation", icon_value=get_icon_id("tags"))
    #     row.operator("nwo.get_tags_list", icon="VIEWZOOM", text="").list_type = "animation_graph_path"
    #     row.operator("nwo.tag_explore", text="", icon="FILE_FOLDER").prop = 'animation_graph_path'
    #     row = col.row(align=True)
    #     row.prop(nwo, "physics_model_path", text="Physics", icon_value=get_icon_id("tags"))
    #     row.operator("nwo.get_tags_list", icon="VIEWZOOM", text="").list_type = "physics_model_path"
    #     row.operator("nwo.tag_explore", text="", icon="FILE_FOLDER").prop = 'physics_model_path'
    #     if everything_overidden:
    #         row = col.row(align=True)
    #         row.label(text='All overrides specified', icon='ERROR')
    #         row = col.row(align=True)
    #         row.label(text='Everything exported from this scene will be overwritten')
            
    def draw_model_rig(self, box: bpy.types.UILayout, nwo):
        col = box.column()
        col.use_property_split = True
        col.prop(nwo, 'main_armature', text="Armature", icon='OUTLINER_OB_ARMATURE')
        rig = nwo.main_armature
        if rig is not None and self.context.scene not in rig.users_scene:
            box.label(text="Armature is outside the current scene", icon='ERROR')
            if not rig.is_missing:
                box.operator('nwo.relink_scene_rig', icon='LINKED')
        # if not nwo.main_armature: return
        # col.separator()
        # arm_count = utils.get_arm_count(self.context)
        # if arm_count > 1 or nwo.support_armature_a:
        #     col.prop(nwo, 'support_armature_a', icon='OUTLINER_OB_ARMATURE')
        #     if nwo.support_armature_a:
        #         row = col.row()
        #         row.prop_search(nwo, 'support_armature_a_parent_bone', nwo.main_armature.data, 'bones')
        #         if not nwo.support_armature_a_parent_bone:
        #             row.operator("nwo.link_armatures", text="", icon='DECORATE_LINKED').support_arm = 0
        #         col.separator()
        # if arm_count > 2 or nwo.support_armature_b:
        #     col.prop(nwo, 'support_armature_b', icon='OUTLINER_OB_ARMATURE')
        #     if nwo.support_armature_b:
        #         row = col.row()
        #         row.prop_search(nwo, 'support_armature_b_parent_bone', nwo.main_armature.data, 'bones')
        #         if not nwo.support_armature_b_parent_bone:
        #             row.operator("nwo.link_armatures", text="", icon='DECORATE_LINKED').support_arm = 1
        # if arm_count > 3 or nwo.support_armature_c:
        #     col.prop(nwo, 'support_armature_c', icon='OUTLINER_OB_ARMATURE')
        #     if nwo.support_armature_c:
        #         row = col.row()
        #         row.prop_search(nwo, 'support_armature_c_parent_bone', nwo.main_armature.data, 'bones')
        #         if not nwo.support_armature_c_parent_bone:
        #             row.operator("nwo.link_armatures", text="", icon='DECORATE_LINKED').support_arm = 2
                
        #col.separator()
                
    # def draw_rig_controls(self, box: bpy.types.UILayout, nwo):
    #     box.use_property_split = True
    #     row = box.row(align=True)
    #     row.prop_search(nwo, 'control_aim', nwo.main_armature.data, 'bones')
    #     if not nwo.control_aim:
    #         row.operator('nwo.add_pose_bones', text='', icon='ADD').skip_invoke = True
    
    def draw_rig_usages(self, box, nwo):
        box.use_property_split = True
        col = box.column()
        if not nwo.main_armature:
            return col.label(text="Select a skeleton armature to use")
        col.prop_search(nwo, "node_usage_pedestal", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_pose_blend_pitch", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_pose_blend_yaw", nwo.main_armature.data, "bones")
        if nwo.asset_type == 'single_animation':
            return
        col.prop_search(nwo, "node_usage_physics_control", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_camera_control", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_origin_marker", nwo.main_armature.data, "bones")
        if self.h4:
            col.prop_search(nwo, "node_usage_weapon_ik", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_pelvis", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_left_clavicle", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_left_upperarm", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_left_foot", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_right_foot", nwo.main_armature.data, "bones")
        if self.h4:
            col.prop_search(nwo, "node_usage_left_hand", nwo.main_armature.data, "bones")
            col.prop_search(nwo, "node_usage_right_hand", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_damage_root_gut", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_damage_root_chest", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_damage_root_head", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_damage_root_left_shoulder", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_damage_root_left_arm", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_damage_root_left_leg", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_damage_root_left_foot", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_damage_root_right_shoulder", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_damage_root_right_arm", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_damage_root_right_leg", nwo.main_armature.data, "bones")
        col.prop_search(nwo, "node_usage_damage_root_right_foot", nwo.main_armature.data, "bones")
        
    def draw_ik_chains(self, box, nwo):
        if not nwo.ik_chains:
            box.operator("nwo.add_ik_chain", text="Add Game IK Chain", icon_value=get_icon_id("ik_chain"))
            return
        row = box.row()
        row.template_list(
            "NWO_UL_IKChain",
            "",
            nwo,
            "ik_chains",
            nwo,
            "ik_chains_active_index",
        )
        col = row.column(align=True)
        col.operator("nwo.add_ik_chain", text="", icon="ADD")
        col.operator("nwo.remove_ik_chain", icon="REMOVE", text="")
        col.separator()
        col.operator("nwo.move_ik_chain", text="", icon="TRIA_UP").direction = 'up'
        col.operator("nwo.move_ik_chain", icon="TRIA_DOWN", text="").direction = 'down'
        if nwo.ik_chains and nwo.ik_chains_active_index > -1:
            chain = nwo.ik_chains[nwo.ik_chains_active_index]
            col = box.column()
            col.use_property_split = True
            col.prop_search(chain, 'start_node', nwo.main_armature.data, 'bones', text='Start Bone')
            col.prop_search(chain, 'effector_node', nwo.main_armature.data, 'bones', text='Effector Bone')

    def draw_blend_screens(self, box, nwo):
        row = box.row()
        row.template_list("UI_UL_list", "blend_screens", nwo, "blend_screens",
                          nwo, "blend_screens_active_index")
        col = row.column(align=True)
        col.operator("nwo.add_blend_screen", text="", icon="ADD")
        col.operator("nwo.remove_blend_screen", text="", icon="REMOVE")
        if not nwo.blend_screens or not 0 <= nwo.blend_screens_active_index < len(nwo.blend_screens):
            return
        screen = nwo.blend_screens[nwo.blend_screens_active_index]
        col = box.column()
        col.use_property_split = True
        for name in ('name', 'right_yaw_per_frame', 'left_yaw_per_frame',
                     'right_frame_count', 'left_frame_count',
                     'down_pitch_per_frame', 'up_pitch_per_frame',
                     'down_pitch_frame_count', 'up_pitch_frame_count'):
            col.prop(screen, name)
            
    def draw_animation_copies(self, box, nwo):
        if not nwo.animation_copies:
            box.operator("nwo.animation_copy_add", text="New Animation Copy", icon_value=get_icon_id("animation_copy"))
            return
        row = box.row()
        row.template_list(
            "NWO_UL_AnimationCopies",
            "",
            nwo,
            "animation_copies",
            nwo,
            "animation_copies_active_index",
        )
        col = row.column(align=True)
        col.operator("nwo.animation_copy_add", text="", icon="ADD")
        col.operator("nwo.animation_copy_remove", icon="REMOVE", text="")
        col.separator()
        col.operator("nwo.animation_copy_move", text="", icon="TRIA_UP").direction = 'up'
        col.operator("nwo.animation_copy_move", icon="TRIA_DOWN", text="").direction = 'down'
        if nwo.animation_copies and nwo.animation_copies_active_index > -1:
            item = nwo.animation_copies[nwo.animation_copies_active_index]
            col = box.column()
            col.use_property_split = True
            col.prop(item, "source_name")
            col.prop(item, "name")
            
    def draw_animation_composites(self, box: bpy.types.UILayout, item):
        col = box.column()
        col.use_property_split = True
        col.prop(item, "overlay")
        col.prop_search(item, "timing_source", self.scene_nwo, "animations", icon='ANIM')
        box = col.box()
        box.label(text="Blend Axes")
        row = box.row()
        row.template_list(
            "NWO_UL_AnimationBlendAxis",
            "",
            item,
            "blend_axis",
            item,
            "blend_axis_active_index",
        )
        col = row.column(align=True)
        col.operator("nwo.animation_blend_axis_add", text="", icon="ADD")
        col.operator("nwo.animation_blend_axis_remove", icon="REMOVE", text="")
        col.separator()
        col.operator("nwo.animation_blend_axis_move", text="", icon="TRIA_UP").direction = 'up'
        col.operator("nwo.animation_blend_axis_move", icon="TRIA_DOWN", text="").direction = 'down'
        
        if not item.blend_axis or item.blend_axis_active_index <= -1:
            return
        
        blend_axis = item.blend_axis[item.blend_axis_active_index]
        
        parent_stack = []
        for idx, axis in enumerate(item.blend_axis):
            rel = axis.relationship

            if idx == 0 or rel == 'PARENT':
                parent_stack = [axis]
            elif rel == 'CHILD':
                parent_stack.append(axis)
            elif rel == 'SIBLING':
                if len(parent_stack) > 1:
                    parent_stack.pop()
                parent_stack.append(axis)
            if idx == item.blend_axis_active_index:
                break
        
        col = box.column()
        col.use_property_split = True

        col.prop(blend_axis, "name")
        if item.blend_axis_active_index > 0:
            col.prop(blend_axis, "relationship")
        col.separator()
        col.prop(blend_axis, "animation_source_bounds_manual")
        if blend_axis.animation_source_bounds_manual:
            col.prop(blend_axis, "animation_source_bounds")
        col.prop(blend_axis, "animation_source_limit")
        col.separator()
        col.prop(blend_axis, "runtime_source_bounds_manual")
        if blend_axis.runtime_source_bounds_manual:
            col.prop(blend_axis, "runtime_source_bounds")
        col.prop(blend_axis, "runtime_source_clamped")
        col.prop(blend_axis, "adjusted")
        col.prop(blend_axis, "phase_priority")
        col.separator()
        if not blend_axis.dead_zones:
            col.operator("nwo.animation_dead_zone_add", text="Add Dead Zone", icon='CON_OBJECTSOLVER')
        else:
            box = col.box()
            box.label(text="Dead Zones")
            row = box.row()
            row.template_list(
                "NWO_UL_AnimationDeadZone",
                "",
                blend_axis,
                "dead_zones",
                blend_axis,
                "dead_zones_active_index",
            )
            col = row.column(align=True)
            col.operator("nwo.animation_dead_zone_add", text="", icon="ADD")
            col.operator("nwo.animation_dead_zone_remove", icon="REMOVE", text="")
            col.separator()
            col.operator("nwo.animation_dead_zone_move", text="", icon="TRIA_UP").direction = 'up'
            col.operator("nwo.animation_dead_zone_move", icon="TRIA_DOWN", text="").direction = 'down'
            if blend_axis.dead_zones and blend_axis.dead_zones_active_index > -1:
                dead_zone = blend_axis.dead_zones[blend_axis.dead_zones_active_index]
                col = box.column()
                col.use_property_split = True
                col.prop(dead_zone, "bounds")
                col.prop(dead_zone, "rate")
            
        self.draw_animation_leaves(col, blend_axis, False, parent_stack=parent_stack)
        if not blend_axis.phase_sets:
            col.operator("nwo.animation_phase_set_add", text="Add Animation Set", icon='PRESET')
        else:
            box = col.box()
            box.label(text="Sets")
            row = box.row()
            row.template_list(
                "NWO_UL_AnimationPhaseSet",
                "",
                blend_axis,
                "phase_sets",
                blend_axis,
                "phase_sets_active_index",
            )
            col = row.column(align=True)
            col.operator("nwo.animation_phase_set_add", text="", icon="ADD")
            col.operator("nwo.animation_phase_set_remove", icon="REMOVE", text="")
            col.separator()
            col.operator("nwo.animation_phase_set_move", text="", icon="TRIA_UP").direction = 'up'
            col.operator("nwo.animation_phase_set_move", icon="TRIA_DOWN", text="").direction = 'down'
            if blend_axis.phase_sets and blend_axis.phase_sets_active_index > -1:
                phase_set = blend_axis.phase_sets[blend_axis.phase_sets_active_index]
                col = box.column()
                col.use_property_split = True
                col.prop(phase_set, "name")
                col.prop_search(phase_set, "timing_source", self.scene_nwo, "animations", icon='ANIM')
                col.prop(phase_set, "bounds_manual")
                if phase_set.bounds_manual:
                    col.prop(phase_set, "bounds")
                col.label(text="Synchronise Using Frame Events")
                grid = col.grid_flow()
                grid.prop(phase_set, 'key_primary_keyframe')
                grid.prop(phase_set, 'key_secondary_keyframe')
                grid.prop(phase_set, 'key_tertiary_keyframe')
                grid.prop(phase_set, 'key_left_foot')
                grid.prop(phase_set, 'key_right_foot')
                grid.prop(phase_set, 'key_body_impact')
                grid.prop(phase_set, 'key_left_foot_lock')
                grid.prop(phase_set, 'key_left_foot_unlock')
                grid.prop(phase_set, 'key_right_foot_lock')
                grid.prop(phase_set, 'key_right_foot_unlock')
                grid.prop(phase_set, 'key_blend_range_marker')
                grid.prop(phase_set, 'key_stride_expansion')
                grid.prop(phase_set, 'key_stride_contraction')
                grid.prop(phase_set, 'key_ragdoll_keyframe')
                grid.prop(phase_set, 'key_drop_weapon_keyframe')
                grid.prop(phase_set, 'key_match_a')
                grid.prop(phase_set, 'key_match_b')
                grid.prop(phase_set, 'key_match_c')
                grid.prop(phase_set, 'key_match_d')
                grid.prop(phase_set, 'key_jetpack_closed')
                grid.prop(phase_set, 'key_jetpack_open')
                grid.prop(phase_set, 'key_sound_event')
                grid.prop(phase_set, 'key_effect_event')
                
                self.draw_animation_leaves(col, phase_set, True, parent_stack=parent_stack)
                
        if not blend_axis.groups:
            col.operator("nwo.animation_group_add", text="Add Animation Group", icon='GROUP_VERTEX')
        else:
            box = col.box()
            box.label(text="Groups")
            row = box.row()
            row.template_list(
                "NWO_UL_AnimationGroup",
                "",
                blend_axis,
                "groups",
                blend_axis,
                "groups_active_index",
            )
            col = row.column(align=True)
            col.operator("nwo.animation_group_add", text="", icon="ADD")
            col.operator("nwo.animation_group_remove", icon="REMOVE", text="")
            col.separator()
            col.operator("nwo.animation_group_move", text="", icon="TRIA_UP").direction = 'up'
            col.operator("nwo.animation_group_move", icon="TRIA_DOWN", text="").direction = 'down'
            
            group = blend_axis.groups[blend_axis.groups_active_index]
            col = box.column()
            col.use_property_split = True
            col.prop_search(group, "phase_set", blend_axis, "phase_sets", icon='PRESET')
            for idx, par in enumerate(parent_stack):
                if idx > 9:
                    break
                name, function = blend_axis_name(par.name)
                col.prop(group, f"manual_blend_axis_{idx}", text=f"Manual {name}")
                if getattr(group, f"manual_blend_axis_{idx}"):
                    col.prop(group, f"blend_axis_{idx}", text=f"{function} value")
                
            self.draw_animation_leaves(col, group, in_group=True, parent_stack=parent_stack)
        
        col.separator()
        col = box.column()
        row = col.row()
        if not item.animation_renames:
            row.operator("nwo.animation_rename_add", text="New Rename", icon_value=get_icon_id('animation_rename'))
        else:
            rename_box = box.box()
            col = rename_box.column()
            row = col.row()
            row.label(text="Animation Renames")
            row = col.row()
            rows = 3
            row.template_list(
                "NWO_UL_AnimationRename",
                "",
                item,
                "animation_renames",
                item,
                "active_animation_rename_index",
                rows=rows,
            )
            col = row.column(align=True)
            col.operator("nwo.animation_rename_add", text="", icon="ADD")
            col.operator("nwo.animation_rename_remove", icon="REMOVE", text="")
            edit = col.operator("nwo.set_animation_name", text="", icon="GREASEPENCIL")
            edit.target = "rename"
            col.separator()
            col.operator("nwo.animation_rename_move", text="", icon="TRIA_UP").direction = 'up'
            col.operator("nwo.animation_rename_move", icon="TRIA_DOWN", text="").direction = 'down'
                
            
    def draw_animation_leaves(self, col: bpy.types.UILayout, parent, in_set=False, in_group=False, parent_stack=[]):
        box = col.box()
        if in_set:
            box.label(text="Phase Set Animations")
        elif in_group:
            box.label(text="Group Animations")
        else:
            box.label(text="Blend Axis Animations")
        row = box.row()
        row.template_list(
            "NWO_UL_AnimationLeaf",
            "",
            parent,
            "leaves",
            parent,
            "leaves_active_index",
        )
        col = row.column(align=True)
        add = col.operator("nwo.animation_leaf_add", text="", icon="ADD")
        add.phase_set = in_set
        add.group = in_group
        remove = col.operator("nwo.animation_leaf_remove", icon="REMOVE", text="")
        remove.phase_set = in_set
        remove.group = in_group
        col.separator()
        move_up = col.operator("nwo.animation_leaf_move", text="", icon="TRIA_UP")
        move_up.direction = 'up'
        move_up.phase_set = in_set
        move_up.group = in_group
        move_down = col.operator("nwo.animation_leaf_move", icon="TRIA_DOWN", text="")
        move_down.direction = 'down'
        move_down.phase_set = in_set
        move_down.group = in_group
        if parent.leaves and parent.leaves_active_index > -1:
            leaf = parent.leaves[parent.leaves_active_index]
            col = box.column()
            col.use_property_split = True
            col.prop_search(leaf, "animation", self.scene_nwo, "animations", icon='ANIM', results_are_suggestions=True)
            
            for idx, par in enumerate(parent_stack):
                if idx > 9:
                    break
                name, function = blend_axis_name(par.name)
                col.prop(leaf, f"manual_blend_axis_{idx}", text=f"Manual {name}")
                if getattr(leaf, f"manual_blend_axis_{idx}"):
                    col.prop(leaf, f"blend_axis_{idx}", text=f"{function} value")
    
    def draw_rig_ui(self, context, nwo):
        rig = nwo.main_armature
        if rig is None and not any(ob.type == 'ARMATURE' for ob in context.scene.objects):
            return
        box = self.box.box()
        if self.draw_expandable_box(box, nwo, 'model_rig', 'Model Skeleton'):
            if rig is not None and context.scene not in rig.users_scene:
                return
            if nwo.asset_type == 'model' and rig:
                self.draw_expandable_box(box.box(), nwo, 'animation_graph_settings', 'Animation Graph Settings')
                self.draw_expandable_box(box.box(), nwo, 'animation_copies')
            project = utils.get_project(nwo.scene_project)
            if project and project.game in capabilities.LEGACY_GAMES:
                if rig is not None:
                    row = box.row(align=True)
                    row.prop_search(rig.nwo, 'biped_controller_bone', rig.data, 'bones')
                    row.operator('nwo.add_biped_controller', text='', icon='ADD')
                self.draw_expandable_box(box.box(), nwo, 'blend_screens')
            elif nwo.main_armature:
                self.draw_expandable_box(box.box(), nwo, 'rig_usages', 'Node Usages')
                if nwo.asset_type != 'single_animation':
                    self.draw_expandable_box(box.box(), nwo, 'ik_chains', panel_display_name='IK Chains')

    def draw_sets_manager(self):
        row = self.box.row(align=True)
        row.operator('nwo.update_sets', icon='FILE_REFRESH')
        box = self.box
        nwo = self.scene_nwo
        if not nwo.regions_table:
            workflow.draw_text(box, "No regions or BSPs yet. Refresh sets to initialize them, or add the first set.", self.context)
            box.operator('nwo.region_add', text='Add First BSP' if nwo.asset_type == 'scenario' else 'Add First Region', icon='ADD').set_object_prop = False
            return
        box.label(text='Viewport visibility', icon='HIDE_OFF')
        controls = box.row(align=True)
        controls.operator('nwo.workflow_visibility', text='Show All', icon='HIDE_OFF').action = 'SHOW'
        controls.operator('nwo.workflow_visibility', text='Isolate', icon='RESTRICT_VIEW_ON').action = 'ISOLATE'
        restore = controls.row()
        restore.enabled = workflow.has_visibility_snapshot(self.context)
        restore.operator('nwo.workflow_visibility', text='', icon='LOOP_BACK').action = 'RESTORE'

        if self.asset_type in {'model', 'sky'}:
            box.operator('nwo.model_variant_viewer', icon='COMMUNITY')

        is_scenario = nwo.asset_type == 'scenario'
        self.draw_object_visibility(box.box(), nwo)
        if self.asset_type in {'model', 'sky', 'scenario', 'prefab', 'polyart', 'resource'}:
            self.draw_expandable_box(box.box(), nwo, "regions_table", "BSPs" if is_scenario else "Regions")
            if self.asset_type != 'polyart':
                self.draw_expandable_box(box.box(), nwo, "permutations_table", "Layers" if is_scenario else "Permutations")


    def draw_object_visibility(self, box: bpy.types.UILayout, nwo):
        project = utils.get_project(nwo.scene_project)
        game = project.game if project else ('corinth' if self.h4 else 'reach')
        grid = box.grid_flow(align=True, even_columns=True)
        grid.operator_context = 'INVOKE_DEFAULT'
        for object_type, label, icon in visibility_items(nwo.asset_type, game):
            visible = getattr(nwo, f"{object_type[1:]}_visible")
            operator = grid.operator(
                "nwo.hide_object_type", text="",
                icon_value=get_icon_id(icon if visible else f"{icon}_off"),
                emboss=False, depress=visible,
            )
            operator.object_type = object_type
            operator.toggle = True

    def draw_regions_table(self, box, nwo):
        row = box.row()
        region = nwo.regions_table[min(max(0, nwo.regions_table_active_index), len(nwo.regions_table) - 1)]
        rows = 4
        row.template_list(
            "NWO_UL_Regions",
            "",
            nwo,
            "regions_table",
            nwo,
            "regions_table_active_index",
            rows=rows,
        )
        col = row.column(align=True)
        col.operator("nwo.region_add", text="", icon="ADD").set_object_prop = False
        col.operator("nwo.region_remove", icon="REMOVE", text="")
        if self.asset_type == 'scenario':
            col.separator()
            col.menu('NWO_MT_BSPContextMenu', text="", icon='DOWNARROW_HLT')
        col.separator()
        col.operator("nwo.region_move", text="", icon="TRIA_UP").direction = 'up'
        col.operator("nwo.region_move", icon="TRIA_DOWN", text="").direction = 'down'

        row = box.row()

        sub = row.row(align=True)
        sub.operator("nwo.region_assign", text=f"Assign ({len(self.context.selected_objects)})").name = region.name

        sub = row.row(align=True)
        sub.operator("nwo.region_select", text="Select").select = True
        sub.operator("nwo.region_select", text="Deselect").select = False  
        if self.asset_type == 'polyart':
            draw_tag_path(box, region, 'template_polyart_asset')
    
    def draw_permutations_table(self, box, nwo):
        row = box.row()
        if not nwo.permutations_table:
            box.label(text='No permutations or layers yet')
            box.operator('nwo.permutation_add', text='Add First Set', icon='ADD').set_object_prop = False
            return
        permutation = nwo.permutations_table[min(max(0, nwo.permutations_table_active_index), len(nwo.permutations_table) - 1)]
        rows = 4
        row.template_list(
            "NWO_UL_Permutations",
            "",
            nwo,
            "permutations_table",
            nwo,
            "permutations_table_active_index",
            rows=rows,
        )
        col = row.column(align=True)
        col.operator("nwo.permutation_add", text="", icon="ADD").set_object_prop = False
        col.operator("nwo.permutation_remove", icon="REMOVE", text="")
        col.separator()
        col.operator("nwo.permutation_move", text="", icon="TRIA_UP").direction = 'up'
        col.operator("nwo.permutation_move", icon="TRIA_DOWN", text="").direction = 'down'

        row = box.row()

        sub = row.row(align=True)
        sub.operator("nwo.permutation_assign", text=f"Assign ({len(self.context.selected_objects)})").name = permutation.name

        sub = row.row(align=True)
        sub.operator("nwo.permutation_select", text="Select").select = True
        sub.operator("nwo.permutation_select", text="Deselect").select = False
        
        if self.h4 and nwo.asset_type in {'model', 'sky'}:
            if not permutation.clones:
                row = box.row()
                return row.operator("nwo.add_permutation_clone", text="New Permutation Clone", icon='ADD')
            
            box.label(text="Clones")
            row = box.row()
            rows = 4
            row.template_list(
                "NWO_UL_PermutationClones",
                "",
                permutation,
                "clones",
                permutation,
                "active_clone_index",
                rows=rows,
            )
            col = row.column(align=True)
            col.operator("nwo.add_permutation_clone", text="", icon="ADD")
            col.operator("nwo.remove_permutation_clone", icon="REMOVE", text="")
            col.separator()
            col.operator("nwo.move_permutation_clone", text="", icon="TRIA_UP").direction = 'up'
            col.operator("nwo.move_permutation_clone", icon="TRIA_DOWN", text="").direction = 'down'
            clone = permutation.clones[permutation.active_clone_index]
            if not clone.material_overrides:
                row = box.row()
                return row.operator("nwo.add_material_override", text="New Material Override", icon='ADD')
            
            box.label(text="Material Overrides")
            row = box.row()
            rows = 4
            row.template_list(
                "NWO_UL_MaterialOverrides",
                "",
                clone,
                "material_overrides",
                clone,
                "active_material_override_index",
                rows=rows,
            )
            col = row.column(align=True)
            col.operator("nwo.add_material_override", text="", icon="ADD")
            col.operator("nwo.remove_material_override", icon="REMOVE", text="")
            col.separator()
            col.operator("nwo.move_material_override", text="", icon="TRIA_UP").direction = 'up'
            col.operator("nwo.move_material_override", icon="TRIA_DOWN", text="").direction = 'down'
            
            override = clone.material_overrides[clone.active_material_override_index]
            col = box.column()
            col.use_property_split = True
            col.prop(override, "source_material")
            col.prop(override, "destination_material")
            col.separator()
            col.operator("nwo.swap_material", icon='UV_SYNC_SELECT')
            
    def draw_custom_properties(self, box: bpy.types.UILayout, ob: bpy.types.Object):
        from ...tags.function_driver import OBJECT_FUNCTIONS_PROPERTY

        custom_props = [k for k, v in ob.items() if not k.startswith("_") and not isinstance(v, str)]
        authored = set(ob.get(OBJECT_FUNCTIONS_PROPERTY, '').split(','))

        change_colors_props = [k for k in custom_props if k in all_change_color_prop_names]
        weapon_props = [k for k in custom_props if k in ("Ammo", "Tether Distance")]
        shader_props = [k for k in custom_props if k == FORCED_SHADER_PERMUTATION]
        function_props = [k for k in custom_props if k in game_functions and k not in authored]
        built_in_props = set(change_colors_props + weapon_props + shader_props + function_props)
        tag_props = [k for k in custom_props if k and (k.lower() == k or k in authored) and k not in built_in_props]
        driven_paths = ({curve.data_path for curve in ob.animation_data.drivers}
                        if ob.animation_data is not None else set())
        function_props = [k for k in function_props
                          if f'["{bpy.utils.escape_identifier(k)}"]' not in driven_paths]
        tag_props = [k for k in tag_props
                     if k in authored or f'["{bpy.utils.escape_identifier(k)}"]' not in driven_paths]
        has_driver_remap = ob.type == 'ARMATURE'

        if not (change_colors_props or weapon_props or shader_props or function_props or tag_props or has_driver_remap):
            box.label(text="No custom properties")
            return

        box.use_property_split = True
        if has_driver_remap:
            box.operator("nwo.remap_child_drivers_to_armature", icon='DRIVER')
            if change_colors_props or weapon_props or shader_props or function_props or tag_props:
                box.separator()
        if change_colors_props:
            change_colors_box = box.box()
            change_colors_box.label(text="Change Colors")
            change_colors_box.separator()
            for key, display in zip(all_change_color_prop_names, all_change_color_prop_display_names):
                if key in change_colors_props:
                    change_colors_box.prop(ob, f'["{key}"]', text=display)

        if shader_props:
            shader_box = box.box()
            shader_box.label(text="Shader")
            shader_box.prop(ob, f'["{FORCED_SHADER_PERMUTATION}"]')

        if weapon_props:
            weapon_box = box.box()
            weapon_box.label(text="Weapon")
            weapon_box.separator()
            for key in sorted(weapon_props):
                weapon_box.prop(ob, f'["{key}"]')

        if function_props:
            function_box = box.box()
            function_box.label(text="Built In Functions")
            function_box.separator()
            for key in sorted(function_props):
                function_box.prop(ob, f'["{key}"]', text="Engine RPM" if key.endswith("_rpm") else utils.formalise_string(key))

        if tag_props:
            tag_box = box.box()
            tag_box.label(text="Object Tag Functions")
            tag_box.separator()
            for key in sorted(tag_props):
                path = f'["{bpy.utils.escape_identifier(key)}"]'
                row = tag_box.row()
                row.enabled = path not in driven_paths
                row.prop(ob, path, text=utils.formalise_string(key))

    def draw_attachments(self, box: bpy.types.UILayout, arm: bpy.types.Object):
        nwo = arm.nwo
        if nwo.active_attachment_index > len(nwo.attachments) - 1:
            nwo.active_attachment_index = len(nwo.attachments) - 1

        attachment_box = box.box()
        row = attachment_box.row()
        row.label(text="Attachments")
        row = attachment_box.row()
        row.template_list(
            "NWO_UL_ActorAttachments",
            "",
            nwo,
            "attachments",
            nwo,
            "active_attachment_index",
            rows=3,
        )

        col = row.column(align=True)
        col.operator("nwo.actor_attachment_add", icon="ADD", text="")
        col.operator("nwo.actor_attachment_remove", icon="REMOVE", text="")
        col.operator("nwo.actor_attachment_copy", icon="DUPLICATE", text="")
        col.separator()
        col.operator("nwo.actor_attachment_move", text="", icon="TRIA_UP").direction = 'up'
        col.operator("nwo.actor_attachment_move", icon="TRIA_DOWN", text="").direction = 'down'

        if not nwo.attachments:
            return

        item = nwo.attachments[nwo.active_attachment_index]
        col = attachment_box.column()
        col.use_property_split = True
        if utils.get_game() != 'halo1':
            col.prop(item, "invisible")
        row = col.row(align=True)
        row.prop(item, "marker_name")
        if bpy.ops.nwo.get_actor_attachment_marker.poll():
            row.operator_menu_enum("nwo.get_actor_attachment_marker", "marker", icon="DOWNARROW_HLT", text="")
        draw_tag_path(col, item, "attachment_type")
        row = col.row(align=True)
        row.enabled = bool(item.attachment_type.strip())
        row.prop(item, "attachment_marker_name")
        if bpy.ops.nwo.get_actor_attachment_type_marker.poll():
            row.operator_menu_enum("nwo.get_actor_attachment_type_marker", "marker", icon="DOWNARROW_HLT", text="")

    def draw_cinematic_lighting(self, box: bpy.types.UILayout, arm: bpy.types.Object):
        nwo = arm.nwo
        col = box.column()
        col.use_property_split = True
        game = utils.get_game(self.scene_nwo.scene_project)
        if game != 'halo1':
            from .cinematic_lighting import draw_actor_lighting
            draw_actor_lighting(col, arm, self.scene)
        if game in {'halo1', 'halo2'}:
            col.prop(nwo, "effect_object")
            if game == 'halo2':
                col.prop(nwo, "no_lightmap_shadow", text="Disable Actor Shadows")
            col.label(text="Skip Actor If Game Is:")
            col.prop(nwo, "override_1_player", invert_checkbox=True)
            col.prop(nwo, "override_2_player", invert_checkbox=True)
            self.draw_script_field(col, nwo, "override_script", "override_script_text",
                                   "override_script_use_text", "Actor Condition")
            return
        col.prop(nwo, "cinematic_lighting")
        if nwo.cinematic_lighting == 'TEMPLATE':
            for index, assignment in enumerate(nwo.cinematic_lighting_templates):
                template_box = col.box()
                template_box.prop(assignment, "shot")
                template_box.prop(assignment, "lighting")
                template_box.prop(assignment, "marker")
                template_box.prop(assignment, "persist")
                template_box.operator("nwo.open_cinematic_lighting_tag", text="Open Exported Lighting",
                    icon_value=utils.get_tag_editor_icon_id()).assignment_index = index
        elif nwo.cinematic_lighting in {'PERSIST', 'PER_SHOT'}:
            col.prop(nwo, "cinematic_lighting_template")
        if nwo.cinematic_lighting in {'PERSIST', 'PER_SHOT'}:
            row = col.row(align=True)
            row.prop(nwo, "cinematic_lighting_marker")
            if bpy.ops.nwo.get_model_markers.poll():
                row.operator_menu_enum("nwo.get_model_markers", "marker", icon="DOWNARROW_HLT", text="")
            col.operator("nwo.open_cinematic_lighting_tag", icon_value=utils.get_tag_editor_icon_id(),
                         text=f"Open Cinematic Lighting Tag for Shot {self.scene.nwo.current_shot}")
        col.separator()
        col.prop(nwo, "object_source")
        col.label(text="Flags")
        col.prop(nwo, "effect_object")
        col.prop(nwo, "no_lightmap_shadow")
        col.prop(nwo, "apply_player_customization")
        col.prop(nwo, "apply_first_person_player_customization")
        col.prop(nwo, "english_lipsync_manual")
        if self.h4:
            col.prop(nwo, "primary_cortana")
            col.prop(nwo, "preload_textures")

        col.label(text="Don't Create If Game Is:")
        col.prop(nwo, "override_1_player", invert_checkbox=True)
        col.prop(nwo, "override_2_player", invert_checkbox=True)
        col.prop(nwo, "override_3_player", invert_checkbox=True)
        col.prop(nwo, "override_4_player", invert_checkbox=True)
        self.draw_script_field(col, nwo, "override_script", "override_script_text", "override_script_use_text", "Script")

    def draw_armature_controls(self, box: bpy.types.UILayout, arm: bpy.types.Object):
        nwo = arm.nwo
        box.use_property_split = True
        row = box.row(align=True)
        row.prop_search(nwo, 'control_aim', arm.pose, 'bones')
        if not nwo.control_aim:
            row.operator('nwo.add_pose_bones', text='', icon='ADD').skip_invoke = True

        box.operator("nwo.invert_aim_control", icon='CONSTRAINT_BONE', depress=nwo.invert_control_aim)
        box.separator()
        has_control_rig = any(b.name.startswith(("FK_", "IK_", "PT_", "CTRL_")) for b in arm.data.bones)
        box.operator(
            "nwo.build_control_rig",
            text="Update Control Rig" if has_control_rig else "Build Control Rig",
            icon='BONE_DATA',
        )
        box.operator("nwo.invert_control_rig", icon='CONSTRAINT_BONE', depress=nwo.invert_control_rig)
        row = box.row()
        row.enabled = has_control_rig
        row.operator("nwo.clear_control_rig", icon='TRASH')
        box.separator()
        box.operator("nwo.bake_to_control", icon='POSE_HLT')
        box.operator("nwo.apply_armature_transforms", icon='OBJECT_ORIGIN')
        box.separator()
        self.draw_rig_validation(box, self.scene_nwo)

    def draw_bone_collections(self, box: bpy.types.UILayout, arm: bpy.types.Object):
        collections_all = getattr(arm.data, "collections_all", arm.data.collections)
        collections = list(collections_all)
        if not collections:
            return

        box.use_property_split = box.use_property_decorate = False
        selected_names = selected_armature_bone_names(arm)
        icons = {'Controls': 'POSE_HLT', 'Deform': 'ARMATURE_DATA',
                 'Game Data': 'FILE_3D', 'Utility': 'PREFERENCES'}
        for index, (group_name, group_collections) in enumerate(grouped_bone_collections(collections)):
            if index:
                box.separator(factor=0.6)
            box.label(text=group_name, icon=icons.get(group_name, 'GROUP_BONE'))
            rows = box.column(align=True)
            for collection in group_collections:
                bone_names = bone_collection_bone_names(collection)
                all_selected = bool(bone_names) and bone_names.issubset(selected_names)
                selected_count = len(bone_names.intersection(selected_names))
                display_name = BONE_COLLECTION_UI_LABELS.get(collection.name, collection.name)
                parent = collection.parent
                while parent is not None:
                    display_name = "  " + display_name
                    parent = parent.parent
                icon = 'HIDE_OFF' if collection.is_visible else 'HIDE_ON'

                row = rows.split(factor=0.78, align=True)
                select_col = row.row(align=True)
                select_col.alignment = 'LEFT'
                select_col.enabled = bool(bone_names)
                op = select_col.operator(
                    "nwo.toggle_bone_collection_selection",
                    text=display_name,
                    icon='CHECKBOX_HLT' if all_selected else 'CHECKBOX_DEHLT',
                    emboss=False,
                    depress=all_selected,
                )
                op.collection_name = collection.name
                details = row.row(align=True)
                count = details.row(align=True)
                count.alignment = 'RIGHT'
                count.label(text=f"{selected_count}/{len(bone_names)}" if 0 < selected_count < len(bone_names) else str(len(bone_names)))
                details.prop(collection, "is_visible", text="", icon=icon, emboss=False)

    def draw_armature_pose_controls(self, box: bpy.types.UILayout, arm: bpy.types.Object):
        from ...tools.rigging.animator import (
            draw_animator_tools, draw_foot_controls, draw_hand_attachment, draw_pose_control_select,
            draw_pose_section, hand_properties,
        )
        from ...tools.rigging.face_animation import draw_face_animation

        context = self.context
        state = context.scene.nwo
        settings = arm.pose.bones.get('CTRL_settings')
        if settings is not None and arm.mode in {'OBJECT', 'POSE'}:
            activation = box.row()
            activation.operator_context = 'INVOKE_DEFAULT'
            activation.scale_y = 1.4
            activation.operator('nwo.toggle_pose_controls', icon='BONE_DATA')

        sections = pose_control_sections(arm)
        items = [item for item in constants.POSE_CONTROL_PANEL_ITEMS if item[0] in sections]
        if not items:
            draw_animator_tools(box, arm)
            return
        show_names = not utils.get_prefs().sidebar_icons_only
        name_factor = sidebar.name_split_factor(context, (item[1] for item in items)) if show_names else 0.0
        if context.region is not None and name_factor > 0.35:
            show_names = False
        row = (box.split(factor=name_factor, align=True)
               if show_names else box.row(align=True))
        navigation = row.column(align=True)
        content = row.column(align=True)
        rail = navigation.box()
        active = set(state.rig_pose_active_panels).intersection(sections)
        pinned = state.rig_pose_pinned_panels
        if not active and state.rig_pose_active_panels:
            active = {items[0][0]}
        for name, label, _, icon, _ in items:
            if name == 'collections':
                rail = navigation.box()
            tab = rail.row(align=True)
            tab.scale_x = 1.0 if show_names else 1.2
            tab.scale_y = 1.2
            tab.operator('nwo.pose_panel_set', text=label if show_names else '',
                         icon=icon, emboss=name in active, depress=name in pinned).panel = name

        if settings is not None and arm.mode in {'OBJECT', 'POSE'}:
            draw_animator_tools(content, arm)

        def draw_properties(layout, keys):
            col = layout.column(align=True)
            col.use_property_split = True
            for key in keys:
                prop_row = col.row(align=True)
                path = f'["{bpy.utils.escape_identifier(key)}"]'
                prop_row.prop(settings, path, text=key)
                if has_snap_bake_pose_control(key):
                    op = prop_row.operator('nwo.bake_ik_control', text='', icon='FILE_REFRESH')
                    op.prop_name = key
                    op.direction = 'TOGGLE'
                draw_pose_control_select(prop_row, prop_name=key)

        for name, label, _, _, _ in items:
            if name not in active:
                continue
            body = content.box()
            header = body.row(align=True)
            collapsed = name in state.rig_pose_collapsed_panels
            header.operator('nwo.pose_panel_expand', text=label,
                            icon='TRIA_RIGHT' if collapsed else 'TRIA_DOWN', emboss=False).panel = name
            header.operator('nwo.pose_panel_pin', text='',
                            icon='PINNED' if name in pinned else 'UNPINNED', emboss=False).panel = name
            if collapsed:
                continue
            if name == 'collections':
                self.draw_bone_collections(body, arm)
                continue
            body.operator_context = 'INVOKE_DEFAULT'
            if name == 'ik':
                draw_properties(body, sections[name])
                if follow_keys := sections.get('follow'):
                    follow = draw_pose_section(body, 'follow', 'Follow & Twist')
                    if follow is not None:
                        draw_properties(follow, follow_keys)
            elif name == 'feet':
                body.operator('nwo.plant_foot', text='Plant Foot…')
                draw_foot_controls(body, arm)
            elif name == 'face':
                draw_face_animation(body, context, arm)
            elif name == 'hands':
                keys_by_side = {'L': [], 'R': [], '': []}
                for key in sections[name]:
                    # Follow properties can put the side before the rest of the name.
                    side = next((part[-1].upper() for part in key.lower().split()
                                 if part.endswith(('_l', '_r', '.l', '.r'))), '')
                    keys_by_side[side].append(key)
                for side, hand_label in (('L', 'Left Hand'), ('R', 'Right Hand')):
                    keys = keys_by_side[side]
                    if not keys and not any(arm.pose.bones.get(bone + side) for bone in ('IK_hand.', 'IK_wriste.')):
                        continue
                    hand = draw_pose_section(body, 'hand_' + side.lower(), hand_label)
                    if hand is not None:
                        draw_hand_attachment(hand, arm, side)
                        if hand_properties(arm, side):
                            hand.operator('nwo.grip_pose', text='Apply / Save Hand Pose…').side = side
                        draw_properties(hand, keys)
                if keys_by_side['']:
                    body.label(text='Shared Hand Controls')
                    draw_properties(body, keys_by_side[''])
            else:
                draw_properties(body, sections[name])

    def draw_cinematic_extra_cameras(self, box, settings):
        box = box.box()
        box.label(text="Extra Cameras", icon='CAMERA_DATA')
        row = box.row()
        row.template_list("NWO_UL_CinematicExtraCameras", "", settings, "cinematic_extra_cameras",
                          settings, "active_cinematic_extra_camera_index", rows=2)
        col = row.column(align=True)
        col.operator("nwo.cinematic_extra_camera_add", text="", icon='ADD')
        col.operator("nwo.cinematic_extra_camera_remove", text="", icon='REMOVE')
        index = settings.active_cinematic_extra_camera_index
        if not 0 <= index < len(settings.cinematic_extra_cameras):
            return
        item = settings.cinematic_extra_cameras[index]
        col = box.column()
        col.use_property_split = True
        col.prop(item, "name")
        col.prop(item, "camera")
        col.label(text="Texture Camera" if item.camera_type == 'texture' else f"Imported type: {item.camera_type}")
        if item.camera is not None:
            col.prop(item.camera.nwo, "cinematic_extra_camera_enabled")
            col.operator("nwo.cinematic_extra_camera_preview", icon='VIEW_CAMERA')
        if item.camera_type == 'texture':
            col.prop(settings, "texture_camera_override_settings")
            row = col.row(align=True)
            row.enabled = settings.texture_camera_override_settings
            row.prop(settings, "texture_camera_resolution_x")
            row.prop(settings, "texture_camera_resolution_y")
            col.prop(settings, "texture_camera_aspect_ratio")
            project = utils.get_project()
            if project and project.game in {'halo3', 'halo3odst'}:
                col.label(text="Texture cameras use position, rotation and lens")

    def draw_camera_shot_properties(self, box: bpy.types.UILayout, camera: bpy.types.Object):
        nwo = camera.nwo
        col = box.column()
        col.use_property_split = True
        self.draw_script_field(col, nwo, "header", "header_text", "header_use_text", "Header Script")
        self.draw_script_field(col, nwo, "footer", "footer_text", "footer_use_text", "Footer Script")
        game = utils.get_game(self.scene_nwo.scene_project)
        if game in {'halo1', 'halo2'}:
            col.prop(nwo, "cinematic_override_near_clip")
            if nwo.cinematic_override_near_clip:
                col.prop(camera.data, "clip_start", text="Near Clip")
        if game == 'halo2':
            col.prop(nwo, "cinematic_override_far_clip")
            if nwo.cinematic_override_far_clip:
                col.prop(camera.data, "clip_end", text="Far Clip")
            col.separator()
            col.prop(nwo, "cinematic_crossfade_duration")
            if nwo.cinematic_crossfade_duration > 0:
                col.prop(nwo, "cinematic_crossfade_exponent")
            col.separator()
            col.prop(camera.data.dof, "use_dof", text="Depth of Field")
            if camera.data.dof.use_dof:
                col.prop(camera.data.dof, "focus_object")
                if camera.data.dof.focus_object is None:
                    col.prop(camera.data.dof, "focus_distance")
                col.prop(camera.data.dof, "aperture_fstop")
            return
        if game == 'halo1':
            row = col.row()
            row.prop(nwo, "cinematic_halo1_camera_mode", expand=True)
            if nwo.cinematic_halo1_camera_mode == 'POINTS':
                col.prop(nwo, "cinematic_camera_point_reduction", slider=True)
            else:
                col.operator('nwo.match_halo1_cinematic_fov', icon='CAMERA_DATA')
            return
        col.separator()
        col.prop(nwo, "generate_looping_script")
        col.separator()
        col.prop(nwo, "instant_auto_exposure")
        col.prop(nwo, "environment_darken")
        col.separator()
        col.prop(nwo, "force_exposure")
        row = col.row()
        row.enabled = nwo.force_exposure
        row.prop(nwo, "forced_exposure")
        col.separator()
        col.prop(nwo, "cinematic_dof_source")
        if nwo.cinematic_dof_source == 'HALO':
            col.prop(nwo, "cinematic_dof_enabled")
            dof_col = col.column()
            dof_col.enabled = nwo.cinematic_dof_enabled
            dof_col.prop(nwo, "cinematic_dof_near_focal_plane_distance")
            dof_col.prop(nwo, "cinematic_dof_far_focal_plane_distance")
            fields = ('near_focal_depth', 'far_focal_depth', 'near_blur_amount', 'far_blur_amount') if self.h4 else ('focal_depth', 'blur_amount')
            for field in fields:
                dof_col.prop(nwo, 'cinematic_dof_' + field)

        if self.h4:
            col.separator()
            col.prop(nwo, "lightmap_direct_scalar")
            col.prop(nwo, "lightmap_indirect_scalar")
            col.prop(nwo, "lightmap_scalar_option")
            col.separator()
            col.prop(nwo, "sun_scalar")
            col.prop(nwo, "sun_scalar_option")
            col.separator()
            draw_tag_path(col, nwo, "atmosphere_fog")
            col.prop(nwo, "atmosphere_fog_option")
            col.separator()
            draw_tag_path(col, nwo, "camera_effects")
            col.prop(nwo, "camera_effects_option")
            col.separator()
            draw_tag_path(col, nwo, "cubemap")
            col.prop(nwo, "cubemap_option")

    def draw_camera_screen_effect(self, box: bpy.types.UILayout, camera: bpy.types.Object):
        nwo = camera.nwo
        col = box.column()
        project = utils.get_project(self.scene_nwo.scene_project)
        if project is not None and project.game in {'reach', 'halo2a'}:
            if nwo.screen_effects_initialized or nwo.screen_effects:
                row = col.row()
                row.template_list("NWO_UL_CinematicScreenEffects", "", nwo, "screen_effects",
                                  nwo, "active_screen_effect_index", rows=3)
                controls = row.column(align=True)
                controls.operator("nwo.cinematic_screen_effect_edit", text="", icon='ADD').action = 'ADD'
                remove = controls.row(align=True)
                remove.enabled = bool(nwo.screen_effects)
                remove.operator("nwo.cinematic_screen_effect_edit", text="", icon='REMOVE').action = 'REMOVE'
                index = nwo.active_screen_effect_index
                if index < len(nwo.screen_effects):
                    effect = nwo.screen_effects[index]
                    draw_tag_path(col, effect, "screen_effect", override_name="cinematic_screen_effect")
                    timing = col.row(align=True)
                    timing.prop(effect, "delay")
                    if not effect.persist:
                        timing.prop(effect, "duration")
                    col.prop(effect, "persist")
                return
            col.operator("nwo.cinematic_screen_effect_edit", text="Add Screen Effect", icon='ADD').action = 'ADD'
        draw_tag_path(col, nwo, "screen_effect")
        row = col.row(align=True)
        row.prop(nwo, "screen_effect_delay")
        row.prop(nwo, "screen_effect_time")

    def draw_camera_user_input(self, box: bpy.types.UILayout, camera: bpy.types.Object):
        nwo = camera.nwo
        col = box.column(align=True)
        project = utils.get_project(self.scene_nwo.scene_project)
        if project is not None and project.game in {'reach', 'halo2a'}:
            if nwo.input_constraints_initialized or nwo.input_constraints:
                row = col.row()
                row.template_list("NWO_UL_CinematicInputConstraints", "", nwo, "input_constraints",
                                  nwo, "active_input_constraint_index", rows=3)
                controls = row.column(align=True)
                controls.operator("nwo.cinematic_input_constraint_edit", text="", icon='ADD').action = 'ADD'
                remove = controls.row(align=True)
                remove.enabled = bool(nwo.input_constraints)
                remove.operator("nwo.cinematic_input_constraint_edit", text="", icon='REMOVE').action = 'REMOVE'
                index = nwo.active_input_constraint_index
                if index >= len(nwo.input_constraints):
                    return
                nwo = nwo.input_constraints[index]
                col.separator()
            else:
                col.operator("nwo.cinematic_input_constraint_edit", text="Add Input Constraint", icon='ADD').action = 'ADD'
        col.label(text="Input Bounds")

        grid = col.grid_flow(
            row_major=True,
            columns=3,
            even_columns=True,
            even_rows=True,
            align=True,
        )

        # Row 1: [empty] [Up] [empty]
        grid.label(text="")
        grid.prop(nwo, "user_input_bounds_t", text="Up", icon='TRIA_UP')
        grid.label(text="")

        # Row 2: [Left] [empty] [Right]
        grid.prop(nwo, "user_input_bounds_l", text="Left", icon='TRIA_LEFT')
        grid.label(text="")
        grid.prop(nwo, "user_input_bounds_r", text="Right", icon='TRIA_RIGHT')

        # Row 3: [empty] [Down] [empty]
        grid.label(text="")
        grid.prop(nwo, "user_input_bounds_b", text="Down", icon='TRIA_DOWN')
        grid.label(text="")

        col.separator()

        col.prop(nwo, "frictional_force", text="User Input Friction")

        row = col.row(align=True)
        row.prop(nwo, "user_input_bounds_delay", text="Delay")
        row.prop(nwo, "user_input_bounds_time")

    def draw_camera_texture_movies(self, box: bpy.types.UILayout, camera: bpy.types.Object):
        settings = camera.nwo
        row = box.row()
        row.template_list("NWO_UL_CinematicTextureMovies", "", settings, "texture_movies",
                          settings, "active_texture_movie_index", rows=3)
        controls = row.column(align=True)
        controls.operator("nwo.cinematic_texture_movie_edit", text="", icon='ADD').action = 'ADD'
        remove = controls.row(align=True)
        remove.enabled = bool(settings.texture_movies)
        remove.operator("nwo.cinematic_texture_movie_edit", text="", icon='REMOVE').action = 'REMOVE'
        index = settings.active_texture_movie_index
        if index < len(settings.texture_movies):
            cue = settings.texture_movies[index]
            draw_tag_path(box, cue, "bink_movie", override_name="cinematic_texture_movie")
            row = box.row(align=True)
            row.prop(cue, "frame_offset")
            row.prop(cue, "action")

    def draw_halo1_screen_treatment(self, box: bpy.types.UILayout, camera: bpy.types.Object):
        settings = camera.nwo.halo1_screen_treatment
        col = box.column()
        col.use_property_split = True
        col.prop(settings, 'filter')
        if settings.filter:
            col.prop(settings, 'script_screen_light', index=0, text="Light Enhancement From")
            col.prop(settings, 'script_screen_light', index=1, text="Light Enhancement To")
            col.prop(settings, 'script_screen_desaturation', index=0, text="Desaturation From")
            col.prop(settings, 'script_screen_desaturation', index=1, text="Desaturation To")
            col.prop(settings, 'script_bool')
            col.prop(settings, 'filter_time')
        col.prop(settings, 'tint')
        if settings.tint:
            col.prop(settings, 'script_color')
        col.prop(settings, 'convolution')
        if settings.convolution:
            col.prop(settings, 'script_screen_modes', index=0, text="Mode 1")
            col.prop(settings, 'script_screen_modes', index=1, text="Mode 2")
            col.prop(settings, 'script_screen_amount', index=0, text="Strength From")
            col.prop(settings, 'script_screen_amount', index=1, text="Strength To")
            col.prop(settings, 'convolution_time')
        col.prop(settings, 'video')
        if settings.video:
            col.prop(settings, 'script_screen_noise')
            col.prop(settings, 'script_screen_overbright')
        col.prop(settings, 'script_value')
        if settings.script_value:
            col.prop(settings, 'value_index')
            col.prop(settings, 'value')

    def draw_camera_clip_planes(self, box: bpy.types.UILayout, camera: bpy.types.Object):
        settings = camera.nwo
        col = box.column()
        col.use_property_split = True
        col.prop(settings, 'cinematic_auto_clip')
        if settings.cinematic_auto_clip:
            col.prop(camera.data, 'clip_start', text="Near Clip")
            col.prop(camera.data, 'clip_end', text="Far Clip")
        row = box.row()
        row.template_list("NWO_UL_CinematicClipPlanes", "", settings, "clip_planes",
                          settings, "active_clip_plane_index", rows=3)
        controls = row.column(align=True)
        controls.operator("nwo.cinematic_clip_plane_edit", text="", icon='ADD').action = 'ADD'
        remove = controls.row(align=True)
        remove.enabled = bool(settings.clip_planes)
        remove.operator("nwo.cinematic_clip_plane_edit", text="", icon='REMOVE').action = 'REMOVE'
        index = settings.active_clip_plane_index
        if index >= len(settings.clip_planes):
            return
        plane = settings.clip_planes[index]
        box.prop(plane, "center")
        box.prop(plane, "direction")
        row = box.row(align=True)
        row.prop(plane, "frame_start")
        row.prop(plane, "frame_end")
        box.operator("nwo.cinematic_clip_plane_edit", text="Add Actor", icon='ADD').action = 'ADD_SUBJECT'
        for index, subject in enumerate(plane.subjects):
            row = box.row(align=True)
            row.prop(subject, "actor", text=subject.actor_name if subject.actor is None else "")
            op = row.operator("nwo.cinematic_clip_plane_edit", text="", icon='REMOVE')
            op.action = 'REMOVE_SUBJECT'
            op.subject_index = index

    def draw_camera_actors(self, box: bpy.types.UILayout, camera: bpy.types.Object):
        nwo = camera.nwo
        box.use_property_split = False
        game = utils.get_game(self.scene_nwo.scene_project)
        if game not in {'halo1', 'halo2'}:
            box.prop(nwo, "use_lightmap", icon='SHADING_RENDERED')
        if game == 'halo2':
            box.prop(nwo, "use_high_res", text="Actors Use Highest LOD", icon='MESH_MONKEY')
        elif self.h4:
            box.prop(nwo, "use_high_res", icon='MESH_MONKEY')
        row = box.row()
        row.prop(nwo, "actors_type", text=" ", expand=True)
        row = box.row()
        row.template_list(
            "NWO_UL_CameraActors",
            "",
            nwo,
            "actors",
            nwo,
            "active_actor_index",
        )
        col = row.column(align=True)
        col.operator("nwo.camera_actor_add", text="", icon='ADD')
        col.operator("nwo.camera_actor_remove", text="", icon='REMOVE')
        col.separator()
        col.operator("nwo.camera_actor_clear", text="", icon='CANCEL')
        if 0 <= nwo.active_actor_index < len(nwo.actors):
            entry = nwo.actors[nwo.active_actor_index]
            row = box.row(align=True)
            row.prop(entry, "actor", icon='OUTLINER_OB_ARMATURE')
            if game == 'halo2' and nwo.actors_type == 'include':
                box.prop(entry, "high_res", text="Highest LOD")
        row = box.row(align=True)
        row.operator("nwo.camera_actors_select", icon='RESTRICT_SELECT_OFF')

    def draw_camera_lights(self, box: bpy.types.UILayout, camera: bpy.types.Object):
        nwo = camera.nwo
        box.use_property_split = False
        row = box.row()
        row.prop(nwo, "cinematic_lights_type", text=" ", expand=True)
        row = box.row()
        row.template_list(
            "NWO_UL_CameraLights",
            "",
            nwo,
            "cinematic_lights",
            nwo,
            "active_cinematic_light_index",
        )
        col = row.column(align=True)
        col.operator("nwo.camera_light_add", text="", icon='ADD')
        col.operator("nwo.camera_light_remove", text="", icon='REMOVE')
        col.separator()
        col.operator("nwo.camera_light_clear", text="", icon='CANCEL')
        if nwo.cinematic_lights and nwo.active_cinematic_light_index > -1:
            row = box.row(align=True)
            row.prop(nwo.cinematic_lights[nwo.active_cinematic_light_index], "light", icon='OUTLINER_OB_LIGHT')
        row = box.row(align=True)
        row.operator("nwo.camera_lights_select", icon='RESTRICT_SELECT_OFF')

    def draw_object_properties(self):
        box = self.box
        row = box.row()
        context = self.context
        ob = context.object
        h4 = self.h4
        project = utils.get_project(self.scene_nwo.scene_project)
        game = project.game if project else ('corinth' if h4 else 'reach')
        legacy = game in {'halo1', 'halo2', 'halo3', 'halo3odst'}
        if ob is None:
            row.label(text="Select an object to edit its Halo properties")
            return

        is_cinematic = self.asset_type == 'cinematic'
        nwo = ob.nwo
        col1 = row.column()
        col1.template_ID(context.view_layer.objects, "active", filter="AVAILABLE")
        if ob.type == 'CAMERA' and is_cinematic:
            self.draw_expandable_box(box.box(), self.scene_nwo, "camera_shot_properties", ob=ob)
            if game not in {'halo1', 'halo2'}:
                self.draw_expandable_box(box.box(), self.scene_nwo, "camera_screen_effect", ob=ob)
            if game in {'halo3odst', 'reach', 'halo4', 'halo2a', 'corinth'}:
                self.draw_expandable_box(box.box(), self.scene_nwo, "camera_user_input", ob=ob)
            if game == 'halo1':
                self.draw_expandable_box(box.box(), self.scene_nwo, "halo1_screen_treatment", "Screen Treatment", ob=ob)
            if game == 'halo2a':
                self.draw_expandable_box(box.box(), self.scene_nwo, "camera_texture_movies", "Texture Movies", ob=ob)
            if game not in {'halo1', 'halo2'}:
                self.draw_expandable_box(box.box(), self.scene_nwo, "camera_clip_planes", "Clipping Planes", ob=ob)
            box.operator("nwo.bake_visibility_to_keyframes", icon='DECORATE_KEYFRAME')
            box.operator("nwo.clear_visibility_keyframes", icon='X')
            markers = utils.get_timeline_markers(self.scene)
            camera_shots = [str(idx + 2) for idx, marker in enumerate(markers) if marker.camera == ob]
            if len(camera_shots) == 1:
                box.label(text=f"Camera Shot: {camera_shots[0]}")
            elif camera_shots:
                box.label(text=f"Camera Shots: {', '.join(camera_shots)}")
            self.draw_expandable_box(box.box(), self.scene_nwo, "camera_actors", ob=ob)

            if not self.h4:
                return

            self.draw_expandable_box(box.box(), self.scene_nwo, "camera_lights", ob=ob)

            return
        
        col2 = row.column()
        col2.alignment = "RIGHT"
        col2.prop(nwo, "export_this", text="Export")
        custom_properties_drawn = False
        if ob.type == "CURVE" or (ob.type == "MESH" and ob.get("hwt_river_curve")):
            from ...tools.water.river_ui import draw_object_section as draw_river_from_curve
            draw_river_from_curve(box, self.context, ob)

        if not nwo.export_this:
            box.label(text="Object is excluded from export")
            if ob.type == 'ARMATURE':
                self.draw_expandable_box(box.box(), self.scene_nwo, "custom_properties", ob=ob)
                custom_properties_drawn = True
        
        elif nwo.ignore_for_export:
            txt = "Object is excluded from export. "
            col2.enabled = False
            match IgnoreReason(ob.nwo.ignore_for_export):
                case IgnoreReason.invalid_type:
                    txt += "Object is an unsupported type"
                case IgnoreReason.view_layer:
                    txt += "Object is not in the view layer"
                case IgnoreReason.exclude:
                    txt += "Object is in an exclude collection"
                case IgnoreReason.parent:
                    txt += "Object's parent is set to not export"
                    
            box.label(text=txt)
        
        if ob.type == 'CAMERA' and self.asset_type == 'scenario':
            from ...tags.scenario_markers import block_fields
            camera_box = box.box()
            camera_box.label(text='Cutscene Camera Point', icon='CAMERA_DATA')
            camera_box.prop(self.scene_nwo, 'camera_points_from_blender')
            from ...tools.scenario.objects import draw_child_scenario
            draw_child_scenario(camera_box, nwo, project.game if project else 'reach')
            fields = block_fields(project.game if project else 'reach', 'cutscene camera points')
            col = camera_box.column()
            col.enabled = self.scene_nwo.camera_points_from_blender and nwo.export_this
            col.prop(nwo, 'camera_point_name')
            if 'type' in fields:
                col.prop(nwo, 'camera_point_type')
                # col.prop(nwo, 'camera_point_edit_as_relative')
            if 'zone set' in fields:
                col.prop(nwo, 'camera_point_zone_set')
            if 'field of view' in fields:
                col.prop(ob.data, 'angle', text='Field of View')
            return

        if utils.is_decorator_cloud(ob):
            cloud_box = box.box()
            cloud_box.label(text='Decorator Point Cloud', icon='OUTLINER_OB_POINTCLOUD')
            count = len(ob.data.points) if ob.type == 'POINTCLOUD' else len(ob.data.vertices)
            cloud_box.label(text=f'{count:,} placement points')
            draw_tag_path(cloud_box, nwo, 'marker_decorator_tag_name')
            cloud_box.prop(nwo, 'marker_game_instance_tag_variant_name', text='Decorator Type')
            if self.asset_type == 'scenario':
                cloud_box.prop(self.scene_nwo, 'decorators_from_blender')
                from ...tools.scenario.objects import draw_child_scenario
                draw_child_scenario(cloud_box, nwo, game)
            cloud_box.operator('nwo.import_game_instance_tag', text='Import Decorator Model', icon='IMPORT')
            cloud_box.operator('nwo.decorator_cloud_to_instances', icon='OUTLINER_OB_EMPTY')
            return

        instanced = ob.is_instancer and ob.instance_collection and ob.instance_collection.all_objects
        if instanced:
            box.prop(nwo, "marker_instance")
            if not ob.nwo.marker_instance:
                box.label(text=f"Object is derived from Instanced Collection: {ob.instance_collection.name}")
                return box.label(text="This object will be made real at export")

        elif ob.type == "ARMATURE":
            box.label(text='Frame' if self.asset_type != 'cinematic' else "Cinematic Actor")
            armature_col = box.column()
            armature_col.operator("nwo.select_child_objects", icon='CON_CHILDOF')
            preview_row = armature_col.row()
            preview_row.operator_context = 'INVOKE_DEFAULT'
            preview_row.operator("nwo.preview_animation", icon='ACTION')
            if bpy.ops.nwo.change_first_person_weapon.poll():
                weapon_row = armature_col.row()
                weapon_row.operator_context = 'INVOKE_DEFAULT'
                weapon_row.operator("nwo.change_first_person_weapon", icon='FILE_REFRESH')
            elif bpy.ops.nwo.add_first_person_weapon.poll():
                weapon_row = armature_col.row()
                weapon_row.operator_context = 'INVOKE_DEFAULT'
                weapon_row.operator("nwo.add_first_person_weapon", icon='ADD')
            if is_cinematic:
                armature_col.separator()
                box_cinematic = armature_col.box()
                box_cinematic.label(text="Actor Properties")
                col = box_cinematic.column()
                col.use_property_split = True
                source = nwo.classic_actor_source if game in {'halo1', 'halo2'} else 'CREATE'
                if game in {'halo1', 'halo2'}:
                    col.prop(nwo, "classic_actor_source")
                    if source in {'USE', 'CREATE_ANEW'}:
                        col.prop(nwo, "classic_actor_scenario_name")
                draw_tag_path(col, nwo, "cinematic_object")
                if source == 'CREATE':
                    row = col.row(align=True)
                    row.prop(nwo, "cinematic_permutation" if game == 'halo1' else "cinematic_variant")
                    if bpy.ops.nwo.get_cinematic_model_variants.poll():
                        row.operator_menu_enum("nwo.get_cinematic_model_variants", "variant", icon="DOWNARROW_HLT", text="")

                if game not in {'halo1', 'halo2'}:
                    col.prop(nwo, "cinematic_animation_compression")
                col.operator("nwo.update_actor", icon='FILE_REFRESH')
                if game != 'halo1' and source in {'CREATE', 'CREATE_ANEW'} and Path(nwo.cinematic_object).suffix.lower() == '.biped':
                    col.prop(nwo, "cinematic_clone_player_weapon")
                    if nwo.cinematic_clone_player_weapon:
                        col.prop(nwo, "cinematic_player_weapon_marker")
                        col.prop(nwo, "cinematic_player_weapon_child_marker")
                if not nwo.attachments:
                    armature_col.operator("nwo.actor_attachment_add", text="New Attachment", icon='ADD')
                else:
                    self.draw_expandable_box(armature_col.box(), self.scene_nwo, "attachments", ob=ob)
                self.draw_expandable_box(armature_col.box(), self.scene_nwo, "cinematic_lighting", ob=ob, panel_display_name="Actor Settings")
                if game in REACH_PLUS_GAMES:
                    self.draw_expandable_box(armature_col.box(), self.scene_nwo, "cinematic_animation_events",
                                             ob=ob, panel_display_name="Animation Events")
                    
            elif utils.poll_ui(("model", "sky", "animation")):
                armature_col.separator()
                box_node_order = armature_col.box()
                box_node_order.prop(nwo, "node_order_source", icon_value=get_icon_id("tags"))
                
            if not custom_properties_drawn:
                self.draw_expandable_box(box.box(), self.scene_nwo, "custom_properties", ob=ob)
            
            self.draw_expandable_box(box.box(), self.scene_nwo, "armature_controls", ob=ob)

            return

        if utils.ultimate_armature_parent(ob) is not None:
            box.operator("nwo.select_parent_armature", icon='OUTLINER_OB_ARMATURE')

        row = box.row(align=True)
        row.scale_x = 0.5
        row.scale_y = 1.3
        data = ob.data

        is_light = ob.type == 'LIGHT'
        has_mesh_types = utils.is_mesh(ob) and utils.poll_ui(('model', 'scenario', 'multi_model'))

        if is_light:
            is_sun = data.type == 'SUN'
            from ...rendering.light_conversion import halo_node
            halo_light = halo_node(data) is not None
            row.prop(data, "type", expand=True)
            col = box.column()
            col.use_property_split = True
            self.draw_table_menus(col, nwo, ob)
            
            nwo = data.nwo
            ob_nwo = ob.nwo

            if not ob.get('foundry_h2_preview_companion'):
                if halo_light:
                    col.operator("nwo.halo_light_toggle", text="Convert to Blender Light", icon='OUTLINER_OB_LIGHT').toggle_on = False
                else:
                    col.operator("nwo.halo_light_toggle", text="Convert to Halo Light", icon_value=get_icon_id('light_cone')).toggle_on = True
                
            if halo_light:
                box_halo = box.box()
                box_halo.use_property_split = True
                box_halo.label(text="Halo Light Properties")
                if self.h4 and (nwo.light_physically_correct or is_sun):
                    box_halo.prop(data, "energy", text="Power")
                else:
                    box_halo.prop(nwo, "light_intensity")
                    box_halo.prop(nwo, "light_far_attenuation_start", text="Light Falloff")
                    box_halo.prop(nwo, "light_far_attenuation_end", text="Light Cutoff")
                if utils.get_game() in {'halo2', 'halo3', 'halo3odst'}:
                    box_halo.prop(nwo, "light_preview_model")
                    if nwo.light_preview_model == 'H3_DYNAMIC':
                        box_halo.prop(nwo, "light_distance_diffusion")
                        box_halo.prop(nwo, "light_angular_smoothness")
                        box_halo.prop(nwo, "light_percent_spherical")
                    if nwo.light_source_type == 'SPOT':
                        box_halo.prop(nwo, "light_cone_angle")
                        if nwo.light_preview_model != 'H3_DYNAMIC':
                            box_halo.prop(nwo, "light_hotspot_angle")
                    if nwo.light_preview_model == 'H3_BAKED':
                        box_halo.prop(nwo, "light_use_near_attenuation")
                        if nwo.light_use_near_attenuation:
                            box_halo.prop(nwo, "light_near_attenuation_start")
                            box_halo.prop(nwo, "light_near_attenuation_end")
                        box_halo.prop(nwo, "light_use_far_attenuation")
                    elif nwo.light_preview_model == 'H2_BAKED':
                        box_halo.prop(nwo, "light_emitter_radius")
                        box_halo.prop(nwo, "light_lightmap_scale")
                        box_halo.prop(nwo, "light_half_life")
                    if is_sun:
                        box_halo.prop(nwo, "light_directional_hotspot")
                        box_halo.prop(nwo, "light_directional_falloff")
            
            box_ins = box.box() if game == 'reach' or self.h4 else box
            box_ins.use_property_split = True
            if game == 'reach' or self.h4:
                box_ins.label(text="Light Instance Properties")
            col = box_ins.column()
            
            is_dynamic = self.h4 and (ob_nwo.light_mode == "_connected_geometry_light_mode_dynamic" or ob_nwo.is_cinematic_light)
            is_cinematic = self.h4 and self.asset_type == 'cinematic'
            
            if is_cinematic:
                col.prop(ob_nwo, "is_cinematic_light")
            if self.h4:
                if not ob_nwo.is_cinematic_light:
                    col.prop(ob_nwo, "light_mode", expand=True)
            elif game == 'reach':
                col.prop(ob_nwo, "light_game_type", text="Light Type")
                col.prop(ob_nwo, "light_screenspace_has_specular")
                col.prop(ob_nwo, "light_bounce_ratio", text="Light Bounce Ratio")
                col.separator()
                col.prop(ob_nwo, "light_volume_distance")
                col.prop(ob_nwo, "light_volume_intensity")
                col.separator()
                col.prop(ob_nwo, "light_fade_start_distance")
                col.prop(ob_nwo, "light_fade_end_distance")
                col.separator()
                draw_tag_path(col, ob_nwo, "light_tag_override")
                draw_tag_path(col, ob_nwo, "light_shader_reference")
                draw_tag_path(col, ob_nwo, "light_gel_reference")
                draw_tag_path(col, ob_nwo, "light_lens_flare_reference")
            
            col.separator()
            box_def = box.box()
            box_def.use_property_split = True
            box_def.label(text="Light Definition Properties")

            col = box_def.column()
            heading = col.column(align=True, heading="Temperature")
            row = heading.column(align=True).row(align=True)
            row.use_property_decorate = False
            row.prop(data, "use_temperature", text="")
            if False: # data.use_temperature:
                sub = row.split(factor=0.7, align=True)
                sub.active = data.use_temperature
                sub.prop(data, "temperature", text="")
                sub.prop(data, "temperature_color", text="")
            else:
                sub = row.row()
                sub.active = data.use_temperature
                sub.prop(data, "temperature", text="")
                row.prop_decorator(data, "temperature")
                
            if data.use_temperature:
                col.prop(data, "color", text="Tint")
            else:
                col.prop(data, "color", text="Color")
            
            row = col.row()
            row.prop(data, "energy")
            row.enabled = not halo_light
            
            if data.type == 'AREA':
                # Area lights use emissive settings, as they will be converted to lightmap only emissive planes at export
                col.separator()
                col.prop(data, "shape")
                if data.shape in {'SQUARE', 'DISK'}:
                    col.prop(data, "size")
                elif data.shape in {'RECTANGLE', 'ELLIPSE'}:
                    col.prop(data, "size", text="Size X")
                    col.prop(data, "size_y", text="Y")
                col.separator()
                col.prop(nwo, "light_quality")
                col.prop(data, "spread")
                col.prop(ob.nwo, "light_bounce_ratio")
                col.separator()
                col.prop(nwo, "light_use_shader_gel")
                col.prop(data, "normalize")
                return

            if data.type == 'SPOT':
                col.separator()
                col.prop(data, "spot_size", text="Cone Size")
                col.prop(data, "spot_blend", text="Cone Blend", slider=True)
                col.prop(data, "show_cone")

            col.separator()
            if self.h4:
                row = col.row()
                col.prop(nwo, "is_sun")
                if not is_sun:
                    col.prop(nwo, "light_physically_correct")
                    if nwo.light_physically_correct:
                        col.prop(nwo, "light_use_authored_attenuation")
                        if nwo.light_use_authored_attenuation:
                            col.prop(nwo, "light_far_attenuation_start", text="Light Falloff")
                            col.prop(nwo, "light_far_attenuation_end", text="Light Cutoff")
                if data.type == "SPOT":
                    col.separator()
                    row = col.row()
                    row.prop(nwo, "light_cone_projection_shape", expand=True)

                col.separator()

                if is_dynamic:
                    if not is_cinematic:
                        row = col.row()
                        row.prop(nwo, "light_cinema", expand=True)
                    col.separator()

                    col.prop(nwo, "light_shadows")
                    if nwo.light_shadows:
                        # col.prop(nwo, "light_shadow_color")
                        row = col.row()
                        row.prop(nwo, "light_dynamic_shadow_quality", expand=True)
                        col.prop(nwo, "light_shadow_near_clipplane")
                        col.prop(nwo, "light_shadow_far_clipplane")
                        col.prop(nwo, "light_shadow_bias_offset")
                    if data.type == 'SPOT':
                        col.prop(nwo, "light_cinema_objects_only")
                    col.prop(nwo, "light_specular_contribution")
                    col.prop(nwo, "light_diffuse_contribution")
                    col.prop(nwo, "light_ignore_dynamic_objects")
                    col.prop(nwo, "light_screenspace")
                    if nwo.light_screenspace:
                        col.prop(nwo, "light_specular_power")
                        col.prop(nwo, "light_specular_intensity")

                else:
                    row = col.row()
                    row.prop(nwo, "light_jitter_quality", expand=True)
                    col.prop(nwo, "light_jitter_angle")
                    col.prop(data, "shadow_soft_size", text="Jitter Sphere Radius")

                    col.separator()

                    col.prop(nwo, "light_amplification_factor")

                    col.separator()
                    col.prop(nwo, "light_indirect_only")
                    col.prop(nwo, "light_static_analytic")

            else:
                col.prop(nwo, "light_shape", text="Shape")

                col.separator()

                col.prop(nwo, "light_falloff_shape", text="Falloff Shape")
                col.prop(nwo, "light_aspect", text="Light Aspect")

                col.separator()

                # col_box.prop(nwo, "light_frustum_width", text="Frustum Width")
                # col_box.prop(nwo, "light_frustum_height", text="Frustum Height")

                # col_box.separator()

                # col.prop(nwo, "light_volume_distance", text="Light Volume Distance")
                # col.prop(nwo, "light_volume_intensity", text="Light Volume Intensity")

                col.separator()
                
                col.prop(data, "shadow_soft_size", text="Radius")

                col.separator()
                # col.separator() # commenting out light clipping for now.

                # col.prop(nwo, 'Light_Clipping_Size_X_Pos', text='Clipping Size X Forward')
                # col.prop(nwo, 'Light_Clipping_Size_Y_Pos', text='Clipping Size Y Forward')
                # col.prop(nwo, 'Light_Clipping_Size_Z_Pos', text='Clipping Size Z Forward')
                # col.prop(nwo, 'Light_Clipping_Size_X_Neg', text='Clipping Size X Backward')
                # col.prop(nwo, 'Light_Clipping_Size_Y_Neg', text='Clipping Size Y Backward')
                # col.prop(nwo, 'Light_Clipping_Size_Z_Neg', text='Clipping Size Z Backward')

        elif utils.is_mesh(ob):
            if has_mesh_types:
                display_name, icon_id = utils.get_mesh_display(nwo.mesh_type)
                row.menu('NWO_MT_MeshTypes', text=display_name, icon_value=icon_id)
                
            object_type_defaults.draw(box, context, self.asset_type)

            # SPECIFIC MESH PROPS
            flow = box.grid_flow(
                row_major=True,
                columns=0,
                even_columns=True,
                even_rows=False,
                align=False,
            )
            mesh_nwo = ob.data.nwo
            col = flow.column()
            row = col.row()
            row.scale_y = 1.25
            row.emboss = "NORMAL"
            # row.menu(NWO_MeshMenu.bl_idname, text=mesh_type_name, icon_value=get_icon_id(mesh_type_icon))
            flow = box.grid_flow(
                row_major=True,
                columns=0,
                even_columns=True,
                even_rows=False,
                align=False,
            )
            col = flow.column()
            col.use_property_split = True
            if self.asset_type == 'decorator_set':
                col.label(text="Decorator")
                col.prop(nwo, "decorator_lod", text="Level of Detail", expand=True)
                return
            elif self.asset_type == 'particle_model':
                col.label(text="Particle Model")
                if utils.get_game(use_external=False) in {'halo3', 'halo3odst'}:
                    col.label(text="Each mesh is a separate particle variant")
                return
            
            if self.asset_type in {'model', 'sky', 'scenario', 'prefab', 'polyart', 'resource'}:
                if nwo.mesh_type == '_connected_geometry_mesh_type_object_instance':
                    row = col.row()
                    row.use_property_split = False
                    row.prop(nwo, "marker_uses_regions", text='Region', icon_value=get_icon_id("collection_creator") if nwo.region_name_locked else 0)
                    if nwo.marker_uses_regions:
                        col.menu("NWO_MT_Regions", text=utils.true_region(nwo), icon_value=get_icon_id("region"))
                        col.separator()
                        rows = 3
                        row = col.row(heading='Permutations')
                        row.use_property_split = False
                        row.prop(nwo, "marker_permutation_type", text=" ", expand=True)
                        row = col.row()
                        row.template_list(
                            "NWO_UL_MarkerPermutations",
                            "",
                            nwo,
                            "marker_permutations",
                            nwo,
                            "marker_permutations_index",
                            rows=rows,
                        )
                        col_perm = row.column(align=True)
                        col_perm.menu("NWO_MT_MarkerPermutations", text="", icon="ADD")
                        col_perm.operator("nwo.marker_perm_remove", icon="REMOVE", text="")
                        if nwo.marker_permutation_type == "include" and not nwo.marker_permutations:
                            row = col.row()
                            row.label(text="No permutations in include list", icon="ERROR")
                else:
                    self.draw_table_menus(col, nwo, ob)

            if nwo.mesh_type == "_connected_geometry_mesh_type_physics":
                col.operator('nwo.preview_physics', icon='PHYSICS')
                if utils.get_game() == 'reach':
                    col.prop(nwo, "physics_material_name")
                row = col.row(align=True)
                row.prop(nwo, "global_material", text="Global Material" if utils.get_game() == 'reach' else "Physics Material")
                row.menu("NWO_MT_AddGlobalMaterial", text="", icon='DOWNARROW_HLT')
                if utils.get_game() == 'reach' and nwo.physics_material_name:
                    col.prop(nwo, "physics_material_override_global")
                col.prop(nwo, "mesh_primitive_type", text="Primitive Type")
                if utils.get_game() in {'halo3', 'halo3odst'}:
                    col.prop(nwo, "physics_constraint_child_frame", text="Child Frame")
                    if nwo.physics_constraint_child_frame:
                        col.label(text="Edit the child frame object's transform")
                use_havok = nwo.rigid_body_type == 'HAVOK' and self.h4
                if self.h4:
                    row = col.row()
                    row.prop(nwo, "rigid_body_type", expand=True)
                    if use_havok:
                        if nwo.mesh_primitive_type == '_connected_geometry_primitive_type_none':
                            col.prop(nwo, "mopp_physics")
                            col.separator()
                
                        col.prop(nwo, "havok_friction")
                        col.prop(nwo, "havok_restitution")
                        col.prop(nwo, "havok_change_mass")
                        
                        col.separator()
                        row = col.row()
                        row.enabled = nwo.havok_change_mass
                        row.prop(nwo, "havok_mass")
                        
                        col.separator()
                        col.prop(nwo, "havok_change_center_of_mass")
                        row = col.row()
                        row.enabled = nwo.havok_change_center_of_mass
                        row.prop(nwo, "havok_center_of_mass")
                        
                        col.separator()
                        col.prop(nwo, "havok_change_inertia_tensor")
                        row = col.row()
                        row.enabled = nwo.havok_change_inertia_tensor
                        row.prop(nwo, "havok_inertia_tensor")
                        
                        col.separator()
                        col.prop(nwo, "havok_scale_inertia_tensor")
                        row = col.row()
                        row.enabled = nwo.havok_scale_inertia_tensor
                        row.prop(nwo, "havok_inertia_tensor_scale")
                        
                        col.separator()
                        col.prop(nwo, "havok_change_linear_damping")
                        row = col.row()
                        row.enabled = nwo.havok_change_linear_damping
                        row.prop(nwo, "havok_linear_damping")
                        
                        col.separator()
                        col.prop(nwo, "havok_change_angular_damping")
                        row = col.row()
                        row.enabled = nwo.havok_change_angular_damping
                        row.prop(nwo, "havok_angular_damping")

            elif nwo.mesh_type == "_connected_geometry_mesh_type_portal":
                if game in {'halo2', 'halo3', 'halo3odst'}:
                    col.prop(nwo, "portal_group_index")
                    if nwo.portal_group_index == -1:
                        col.label(text="-1: Automatic groups")
                row = col.row()
                if game != 'halo1':
                    row.prop(nwo, "portal_type", text="Portal Type", expand=True)

                col.separator()

                col = col.column(heading="Flags")

                col.prop(
                    nwo,
                    "portal_ai_deafening",
                    text="AI Deafening",
                )
                if game != 'halo1':
                    col.prop(nwo, "portal_blocks_sounds", text="Blocks Sounds")
                    col.prop(nwo, "portal_is_door", text="Is Door")

            elif (
                nwo.mesh_type
                == "_connected_geometry_mesh_type_planar_fog_volume"
            ):
                draw_fog_settings(col, nwo, game)
            elif nwo.mesh_type == '_connected_geometry_mesh_type_weather_polyhedron':
                if game in {'halo3', 'halo3odst'}:
                    col.label(text='Legacy weather polyhedron', icon='INFO')
                    col.label(text='Use clusters for weather in this game')
                
            elif (
                nwo.mesh_type
                == "_connected_geometry_mesh_type_lightmap_region"
            ):
                return
            elif (
                nwo.mesh_type
                == "_connected_geometry_mesh_type_boundary_surface"
            ):
                col.prop(
                    mesh_nwo,
                    "boundary_surface_type",
                    icon_value=get_icon_id(mesh_nwo.boundary_surface_type.lower())
                )
            elif (
                nwo.mesh_type
                == "_connected_geometry_mesh_type_obb_volume"
            ):
                col.prop(
                    mesh_nwo,
                    "obb_volume_type",
                    icon_value=get_icon_id("streaming" if mesh_nwo.obb_volume_type == "STREAMING_VOLUME" else "lightmap_exclude")
                )

            elif (
                nwo.mesh_type == "_connected_geometry_mesh_type_water_surface"
            ):
                if game == 'halo2':
                    draw_halo2_water(col, nwo)
                    if utils.has_mesh_props(ob):
                        self.draw_expandable_box(self.box.box(), self.scene_nwo, "mesh_properties", ob=ob)
                    return
                row = col.row()
                row.prop(nwo, "water_type", expand=True)
                if nwo.water_type != 'SURFACE' and game in {'halo3', 'halo3odst'}:
                    col.prop(nwo, 'water_volume_direction')
                    col.prop(nwo, 'water_volume_angle')
                elif nwo.water_type != 'SURFACE':
                    col.prop(
                        nwo,
                        "water_volume_depth",
                        text="Water Depth",
                    )
                    if nwo.water_volume_depth:
                        col.prop(
                            nwo,
                            "water_volume_flow_direction",
                            text="Water Flow Direction",
                        )
                        col.prop(
                            nwo,
                            "water_volume_flow_velocity",
                            text="Water Flow Velocity",
                        )
                        col.prop(
                            nwo,
                            "water_volume_fog_color",
                            text="Underwater Fog Color",
                        )
                        col.prop(
                            nwo,
                            "water_volume_fog_murkiness",
                            text="Underwater Fog Murkiness",
                        )
                        col.separator()
                        col.operator("nwo.show_water_direction", depress=self.scene_nwo.show_water_direction, icon='MATFLUID')

            elif nwo.mesh_type in (
                "_connected_geometry_mesh_type_default",
                "_connected_geometry_mesh_type_structure",
                "_connected_geometry_mesh_type_collision",
            ) and utils.poll_ui(('scenario', 'prefab', 'multi_prefab')):
                if h4 and nwo.mesh_type == "_connected_geometry_mesh_type_structure" and utils.poll_ui(('scenario',)):
                    row = col.row()
                    row.use_property_split = False
                    picon = 'CHECKBOX_HLT' if nwo.proxy_instance else 'CHECKBOX_DEHLT'
                    row.prop(nwo, "proxy_instance", text="Instanced Structure", icon=picon)
                if self.asset_type == 'scenario' and nwo.mesh_type == "_connected_geometry_mesh_type_collision":
                    if h4:
                        col.prop(nwo, "poop_collision_type")
                    if game != 'halo1':
                        col.prop(nwo, "poop_pathfinding", text="Pathfinding Policy")
                elif (game == 'halo1' and nwo.mesh_type == "_connected_geometry_mesh_type_default"
                      and ob.data.nwo.proxy_collision is None):
                    col.prop(nwo, "poop_render_only", text="Render Only")
                elif game != 'halo1' and (nwo.mesh_type in {"_connected_geometry_mesh_type_default", "_connected_geometry_mesh_type_collision"} or (
                    nwo.mesh_type == "_connected_geometry_mesh_type_structure"
                    and h4
                    and nwo.proxy_instance
                )):
                    if h4:
                        col.prop(nwo, "poop_collision_type")
                    col.prop(nwo, "poop_lighting", text="Lighting Policy")

                    if h4:
                        col.prop(nwo, "poop_lightmap_resolution_scale")

                    col.prop(
                        nwo,
                        "poop_pathfinding",
                        text="Pathfinding Policy",
                    )

                    if game in {'halo3', 'halo3odst'}:
                        col.prop(nwo, "poop_fade_pixels_start")
                        col.prop(nwo, "poop_fade_pixels_end")
                    elif not legacy:
                        col.prop(
                            nwo,
                            "poop_imposter_policy",
                            text="Imposter Policy",
                        )
                        if (
                            nwo.poop_imposter_policy
                            != "never"
                        ):
                            sub = col.row(heading="Imposter Transition")
                            sub.prop(
                                nwo,
                                "poop_imposter_transition_distance_auto",
                                text="Automatic",
                            )
                            if not nwo.poop_imposter_transition_distance_auto:
                                sub.prop(
                                    nwo,
                                    "poop_imposter_transition_distance",
                                    text="Distance",
                                )
                            if h4:
                                col.prop(nwo, "poop_imposter_brightness")

                    if h4:
                        col.prop(nwo, "poop_streaming_priority")
                        col.prop(nwo, "poop_cinematic_properties")

                    col.separator()

                    col = col.column(heading="Instance Flags")
                    col.prop(
                        nwo,
                        "poop_render_only",
                        text="Render Only",
                    )
                    col.prop(
                        nwo,
                        "poop_chops_portals",
                        text="Chops Portals",
                    )
                    col.prop(
                        nwo,
                        "poop_does_not_block_aoe",
                        text="Does Not Block AOE",
                    )
                    col.prop(
                        nwo,
                        "poop_excluded_from_lightprobe",
                        text="Excluded From Lightprobe",
                    )
                    col.prop(nwo, "poop_decal_spacing", text='Decal Spacing')
                    if h4:
                        col.prop(nwo, "poop_remove_from_shadow_geometry")
                        col.prop(nwo, "poop_disallow_lighting_samples")
                        # col.prop(nwo, "poop_rain_occluder")

            # MESH LEVEL / FACE LEVEL PROPERTIES

        elif utils.is_marker(ob) and utils.poll_ui(
            ("model", "scenario", "sky", "prefab", "multi_model", "multi_prefab")
        ):
            # MARKER PROPERTIES
            flow = box.grid_flow(
                row_major=True,
                columns=0,
                even_columns=False,
                even_rows=False,
                align=False,
            )
            flow.use_property_split = False
            col = flow.column()
            col.prop(nwo, "is_frame")
            col.separator()
            if nwo.is_frame:
                return
            row = col.row()
            row.scale_y = 1.25
            row.emboss = "NORMAL"
            display_name, icon_id = utils.get_marker_display(nwo.marker_type, ob)
            row.menu('NWO_MT_MarkerTypes', text=display_name, icon_value=icon_id)
            object_type_defaults.draw(col, context, self.asset_type)

            col.separator()

            flow = box.grid_flow(
                row_major=True,
                columns=0,
                even_columns=False,
                even_rows=False,
                align=False,
            )
            flow.use_property_split = False
            col = flow.column()
            
            #col.prop(nwo, "frame_override")

            if (project and project.game in {'halo3', 'halo3odst'}
                    and utils.poll_ui(("model", "sky", "multi_model"))
                    and nwo.marker_type in {
                        '_connected_geometry_marker_type_model', '_connected_geometry_marker_type_effects',
                        '_connected_geometry_marker_type_garbage', '_connected_geometry_marker_type_hint',
                        '_connected_geometry_marker_type_target'}):
                col.prop(nwo, "marker_scale")

            if utils.poll_ui(("scenario",)):
                col.use_property_split = True
                self.draw_table_menus(col, nwo, ob)

            if nwo.marker_type in {'_connected_geometry_marker_type_scenario_object', '_connected_geometry_marker_type_decal',
                                  '_connected_geometry_marker_type_decorator', '_connected_geometry_marker_type_player_start',
                                  '_connected_geometry_marker_type_cutscene_flag', '_connected_geometry_marker_type_cubemap'}:
                from ...tools.scenario.objects import draw_child_scenario
                draw_child_scenario(col, nwo, project.game if project else 'reach')

            if nwo.marker_type == '_connected_geometry_marker_type_scenario_object':
                from ...tools.scenario.objects import draw_scenario_object
                draw_scenario_object(col, nwo, project.game if project else 'reach')
                return

            if nwo.marker_type in (
                "_connected_geometry_marker_type_model",
                "_connected_geometry_marker_type_garbage",
                "_connected_geometry_marker_type_effects",
                "_connected_geometry_marker_type_target",
                "_connected_geometry_marker_type_hint",
                "_connected_geometry_marker_type_pathfinding_sphere",
            ):
                if utils.poll_ui(("model", "sky")):
                    if nwo.marker_type in ('_connected_geometry_marker_type_model', '_connected_geometry_marker_type_garbage', '_connected_geometry_marker_type_effects'):
                        col.prop(nwo, 'marker_model_group', text="Marker Group")
                    row = col.row()
                    row.use_property_split = False
                    row.prop(nwo, "marker_uses_regions", text='Region', icon_value=get_icon_id("collection_creator") if nwo.region_name_locked else 0)
                    if nwo.marker_uses_regions:
                        col.menu("NWO_MT_Regions", text=utils.true_region(nwo), icon_value=get_icon_id("region"))
                    
                    # marker perm ui
                    if nwo.marker_uses_regions:
                        col.separator()
                        rows = 3
                        row = col.row(heading='Permutations')
                        row.use_property_split = False
                        # row.label(text="Marker Permutations")
                        row.prop(nwo, "marker_permutation_type", text=" ", expand=True)
                        row = col.row()
                        row.template_list(
                            "NWO_UL_MarkerPermutations",
                            "",
                            nwo,
                            "marker_permutations",
                            nwo,
                            "marker_permutations_index",
                            rows=rows,
                        )
                        col_perm = row.column(align=True)
                        col_perm.menu("NWO_MT_MarkerPermutations", text="", icon="ADD")
                        col_perm.operator("nwo.marker_perm_remove", icon="REMOVE", text="")
                        if nwo.marker_permutation_type == "include" and not nwo.marker_permutations:
                            row = col.row()
                            row.label(text="No permutations in include list", icon="ERROR")


            elif nwo.marker_type == '_connected_geometry_marker_type_decal':
                draw_tag_path(col, nwo, 'marker_decal_tag_name')
                project = utils.get_project()
                game = project.game if project else 'reach'
                if h4:
                    col.prop(nwo, 'decal_force_planar')
                    col.prop(nwo, 'decal_cull_angle')
            elif nwo.marker_type == '_connected_geometry_marker_type_airprobe':
                if utils.supports_game_feature('airprobes'):
                    self.draw_table_menus(col, nwo, ob)
                    if self.h4:
                        col.prop(nwo, 'airprobe_bsp')
            elif nwo.marker_type == '_connected_geometry_marker_type_decorator':
                draw_tag_path(col, nwo, 'marker_decorator_tag_name')
                project = utils.get_project()
                game = project.game if project else 'reach'
                if game == 'halo1':
                    col.prop(nwo, 'detail_object_sprite_index')
                row = col.row(align=True)
                row.prop(
                    nwo,
                    "marker_game_instance_tag_variant_name",
                    text="Decorator Type",
                )
                if bpy.ops.nwo.get_decorator_types.poll():
                    row.operator_menu_enum("nwo.get_decorator_types", "decorator_type", icon="DOWNARROW_HLT", text="")
                col.separator()
                if game == 'halo2':
                    col.prop(nwo, 'decorator_permutation_index')
                    col.prop(nwo, 'decorator_cluster_index')
                elif game != 'halo1':
                    col.prop(nwo, "decorator_motion_scale")
                    col.prop(nwo, "decorator_ground_tint")
                col.prop(nwo, "decorator_tint")
                if game != 'halo1':
                    col.operator('nwo.import_game_instance_tag', icon='IMPORT')
            elif nwo.marker_type == '_connected_geometry_marker_type_player_start':
                from ...tags.scenario_markers import PLAYER_FIELDS, block_fields, enum_options
                project = utils.get_project()
                game = project.game if project else 'reach'
                fields = block_fields(game, 'player starting locations')
                for prop, field in PLAYER_FIELDS.items():
                    if field in fields:
                        col.prop(nwo, prop)
                if 'flags' in fields:
                    col.prop(nwo, 'player_start_survival')
                    if len(enum_options(game, 'player starting locations', 'flags')) > 1:
                        col.prop(nwo, 'player_start_survival_elite')
            elif nwo.marker_type == '_connected_geometry_marker_type_cutscene_flag':
                col.prop(nwo, 'cutscene_flag_name')
                if utils.get_project() and utils.get_project().game not in {'halo1', 'halo2'}:
                    col.prop(nwo, 'scenario_editor_folder')
                if h4:
                    col.prop(nwo, 'cutscene_flag_source_bsp')
            elif nwo.marker_type == '_connected_geometry_marker_type_cubemap':
                from ...tools.scenario.cubemaps import draw_properties
                draw_properties(col, nwo, project.game if project else 'reach')
            elif nwo.marker_type == "_connected_geometry_marker_type_game_instance":
                from ...tools.haloscript_dropped_placements import draw as draw_kept_drop
                draw_kept_drop(col, context)
                draw_tag_path(col, nwo, "marker_game_instance_tag_name")
                tag_name = Path(nwo.marker_game_instance_tag_name).suffix.lower()
                project = utils.get_project()
                if project and project.game in {'halo2', 'halo3', 'halo3odst'}:
                    from ...legacy.references import ass_game_object_extensions
                    if tag_name and tag_name not in ass_game_object_extensions(project.game):
                        row = col.row()
                        row.alert = True
                        kinds = 'Scenery, Device Machine or Crate' if project.game in {'halo3', 'halo3odst'} else 'Scenery or Device Machine'
                        row.label(text=f"ASS game objects require {kinds}", icon='ERROR')
                if tag_name not in (".prefab", ".cheap_light", ".light", ".leaf"):
                    row = col.row(align=True)
                    row.prop(
                        nwo,
                        "marker_game_instance_tag_variant_name",
                        text="Tag Variant",
                    )
                    if bpy.ops.nwo.get_model_variants.poll():
                        row.operator_menu_enum("nwo.get_model_variants", "variant", icon="DOWNARROW_HLT", text="")
                    if h4:
                        col.prop(nwo, "marker_always_run_scripts")
                        
                elif tag_name == ".prefab":
                    col.separator()
                    tip(col, "Prefab Overrides", "Prefab overrides will override the default properties of the referenced prefab tag for this specific prefab instance")
                    col.prop(nwo, "prefab_lighting")
                    col.prop(nwo, "prefab_lightmap_res")
                    col.prop(nwo, "prefab_pathfinding")
                    col.prop(nwo, "prefab_imposter_policy")
                    if nwo.prefab_imposter_policy != "never":
                        sub = col.row(heading="Imposter Transition")
                        sub.prop(
                            nwo,
                            "prefab_imposter_transition_distance_auto",
                            text="Automatic",
                        )
                        if not nwo.prefab_imposter_transition_distance_auto:
                            sub.prop(
                                nwo,
                                "prefab_imposter_transition_distance",
                                text="Distance",
                            )
                            
                    col.prop(nwo, "prefab_imposter_brightness")

                    col.prop(nwo, "prefab_streaming_priority")
                    col.prop(nwo, "prefab_cinematic_properties")
                    col.separator()
                    col = col.column(heading="Prefab Flags")
                    col.prop(nwo, "prefab_render_only")
                    col.prop(nwo, "prefab_does_not_block_aoe")
                    col.prop(nwo, "prefab_decal_spacing")
                    col.prop(nwo, "prefab_remove_from_shadow_geometry")
                    col.prop(nwo, "prefab_disallow_lighting_samples")
                    col.prop(nwo, "prefab_excluded_from_lightprobe")
                    
                col.operator("nwo.import_game_instance_tag", icon='IMPORT')
                    
            if nwo.marker_type == "_connected_geometry_marker_type_hint":
                col.operator("nwo.set_hint_name", icon='GREASEPENCIL')

            elif nwo.marker_type == "_connected_geometry_marker_type_garbage":
                col.prop(nwo, "marker_velocity", text="Marker Velocity")

            elif (
                nwo.marker_type
                == "_connected_geometry_marker_type_pathfinding_sphere"
            ):
                col = col.column(heading="Flags")
                col.prop(
                    nwo,
                    "marker_pathfinding_sphere_vehicle",
                    text="Vehicle Only",
                )
                col.prop(
                    nwo,
                    "pathfinding_sphere_remains_when_open",
                    text="Remains When Open",
                )
                col.prop(
                    nwo,
                    "pathfinding_sphere_with_sectors",
                    text="With Sectors",
                )
                # if ob.type != "MESH":
                #     col.prop(nwo, "marker_sphere_radius")

            elif (
                nwo.marker_type
                == "_connected_geometry_marker_type_physics_constraint"
            ):
                col.operator('nwo.preview_physics', icon='PHYSICS')
                col.prop(
                    nwo,
                    "physics_constraint_parent",
                    text="Constraint Parent",
                )
                parent = nwo.physics_constraint_parent
                if parent is not None and parent.type == "ARMATURE":
                    col.prop_search(
                        nwo,
                        "physics_constraint_parent_bone",
                        parent.data,
                        "bones",
                        text="Bone",
                    )
                col.prop(
                    nwo,
                    "physics_constraint_child",
                    text="Constraint Child",
                )
                child = nwo.physics_constraint_child
                if child is not None and child.type == "ARMATURE":
                    col.prop_search(
                        nwo,
                        "physics_constraint_child_bone",
                        child.data,
                        "bones",
                        text="Bone",
                    )
                    
                use_havok = nwo.rigid_body_type == 'HAVOK' and self.h4
                if self.h4:
                    row = col.row()
                    row.prop(nwo, "rigid_body_type", expand=True)
                    col.separator()
                if use_havok:
                    row = col.row()
                    row.prop(nwo, "havok_constraint_type")
                    match nwo.havok_constraint_type:
                        case 'hkNodeBallAndSocketConstraint':
                            col.prop(nwo, "point_change_rest_length")
                            row = col.row()
                            row.enabled = nwo.point_change_rest_length
                            row.prop(nwo, "point_rest_length")
                        case 'hkNodeStiffSpringConstraint':
                            col.prop(nwo, "point_rest_length")
                        case 'hkNodeHingeConstraint':
                            col.prop(nwo, "physics_constraint_uses_limits", text="Uses Limits")
                            if nwo.physics_constraint_uses_limits:
                                col.prop(nwo, "hinge_constraint_minimum", text="Minimum")
                                col.prop(nwo, "hinge_constraint_maximum", text="Maximum")
                        case 'hkNodePrismaticConstraint':
                            col.prop(nwo, "prismatic_change_min")
                            row = col.row()
                            row.enabled = nwo.prismatic_change_min
                            row.prop(nwo, "prismatic_limit_min")
                            col.prop(nwo, "prismatic_change_max")
                            row = col.row()
                            row.enabled = nwo.prismatic_change_max
                            row.prop(nwo, "prismatic_limit_max")
                            col.prop(nwo, "prismatic_limit_friction")
                        case 'hkNodeRagDollConstraint':
                            col.prop(nwo, "physics_constraint_uses_limits", text="Uses Limits")
                            if nwo.physics_constraint_uses_limits:
                                col.prop(nwo, "twist_constraint_start", text="Twist Start")
                                col.prop(nwo, "twist_constraint_end", text="Twist End")
                                col.separator()
                                col.prop(nwo, "cone_angle", text="Cone Angle")
                                col.separator()
                                col.prop(nwo,"plane_constraint_minimum", text="Plane Minimum")
                                col.prop(nwo, "plane_constraint_maximum",text="Plane Maximum")
                else:
                    row = col.row()
                    row.prop(
                        nwo,
                        "physics_constraint_type",
                        text="Constraint Type",
                        expand=True,
                    )
                    col.prop(
                        nwo,
                        "physics_constraint_uses_limits",
                        text="Uses Limits",
                    )

                    if nwo.physics_constraint_uses_limits:
                        if (
                            nwo.physics_constraint_type
                            == "_connected_geometry_marker_type_physics_hinge_constraint"
                        ):
                            col.prop(
                                nwo,
                                "hinge_constraint_minimum",
                                text="Minimum",
                            )
                            col.prop(
                                nwo,
                                "hinge_constraint_maximum",
                                text="Maximum",
                            )

                        elif (
                            nwo.physics_constraint_type
                            == "_connected_geometry_marker_type_physics_socket_constraint"
                        ):
                            col.prop(
                                nwo,
                                "twist_constraint_start",
                                text="Twist Start",
                            )
                            col.prop(
                                nwo,
                                "twist_constraint_end",
                                text="Twist End",
                            )
                            col.separator()
                            if legacy:
                                col.prop(nwo, "cone_angle_minimum", text="Cone Minimum")
                            col.prop(nwo, "cone_angle", text="Cone Maximum" if legacy else "Cone Angle")
                            col.separator()
                            col.prop(
                                nwo,
                                "plane_constraint_minimum",
                                text="Plane Minimum",
                            )
                            col.prop(
                                nwo,
                                "plane_constraint_maximum",
                                text="Plane Maximum",
                            )


            # elif (
            #     nwo.marker_type
            #     == "_connected_geometry_marker_type_target"
            # ):
            #     # if ob.type != "MESH":
            #     #     col.prop(nwo, "marker_sphere_radius")

            elif nwo.marker_type == "_connected_geometry_marker_type_envfx" and h4:
                draw_tag_path(col, nwo, "marker_looping_effect")
                if nwo.marker_looping_effect.strip() and Path(utils.get_tags_path(), utils.relative_path(nwo.marker_looping_effect)).exists():
                    row.operator("nwo.open_foundation_tag", text="", icon_value=utils.get_tag_editor_icon_id()).tag_path = nwo.marker_looping_effect

            elif (
                nwo.marker_type == "_connected_geometry_marker_type_lightCone" and h4
            ):
                draw_tag_path(col, nwo, "marker_light_cone_tag")
                if nwo.marker_light_cone_tag.strip() and Path(utils.get_tags_path(), utils.relative_path(nwo.marker_light_cone_tag)).exists():
                    row.operator("nwo.open_foundation_tag", text="", icon_value=utils.get_tag_editor_icon_id()).tag_path = nwo.marker_light_cone_tag
                col.prop(nwo, "marker_light_cone_color", text='Color')
                # col.prop(nwo, "marker_light_cone_alpha", text='Alpha')
                col.prop(nwo, "marker_light_cone_intensity", text='Intensity')
                col.prop(nwo, "marker_light_cone_width", text='Width')
                col.prop(nwo, "marker_light_cone_length", text='Length')
                draw_tag_path(col, nwo, "marker_light_cone_curve")
                if nwo.marker_light_cone_curve.strip() and Path(utils.get_tags_path(), utils.relative_path(nwo.marker_light_cone_curve)).exists():
                    row.operator("nwo.open_foundation_tag", text="", icon_value=utils.get_tag_editor_icon_id()).tag_path = nwo.marker_light_cone_curve
                
        elif ob.type == 'ARMATURE' and utils.poll_ui(
            ("model", "scenario", "sky", "animation", "prefab")):
            col = box.column()
            col.label(text='Frame', icon_value=get_icon_id('frame'))
            col.operator("nwo.select_child_objects", icon='CON_CHILDOF')
            preview_row = col.row()
            preview_row.operator_context = 'INVOKE_DEFAULT'
            preview_row.operator("nwo.preview_animation", icon='ACTION')
            return
                

        if not utils.has_mesh_props(ob) or (h4 and not nwo.proxy_instance and utils.poll_ui(('scenario',)) and nwo.mesh_type == "_connected_geometry_mesh_type_structure"):
            return

        if ob.type == "MESH" and ob.nwo.mesh_type == "_connected_geometry_mesh_type_water_surface" and game != "halo2":
            from ...tools.water.foundry_panel import draw_section as draw_water_generator
            draw_water_generator(self.box.box(), self.context, ob)

        if utils.has_face_props(ob):
            self.draw_expandable_box(self.box.box(), self.scene_nwo, "mesh_properties", ob=ob)
  
        nwo = ob.data.nwo
        # Instance Proxy Operators
        if ob.type != 'MESH' or ob.nwo.mesh_type != "_connected_geometry_mesh_type_default" or not utils.poll_ui(('scenario', 'prefab', 'multi_prefab')):
            return
        
        col.separator()
        self.draw_expandable_box(self.box.box(), self.scene_nwo, "instance_proxies", ob=ob)
        
    def draw_mesh_properties(self, box, ob):
        if ob.type == 'MESH' and ob.data.users > 1:
            box.label(text=f"Shared mesh: {ob.data.users} users")
        if ob.data.nwo.mesh_type == '_connected_geometry_mesh_type_water_surface':
            box.label(text="Applies to water surfaces only", icon='INFO')
        if ob.type == 'MESH' and utils.is_corinth(self.context) and ob.data.shape_keys:
            box.operator('nwo.setup_wrinkle_tension', icon='GEOMETRY_NODES')
        self.draw_face_material_properties(box, ob, False)
        
    def draw_material_attributes(self, box, ob):
        self.draw_face_material_properties(box, ob, True)

    def draw_face_material_properties(self, box, id, for_material):
        op_prefix = "nwo.material" if for_material else "nwo.face"
        nwo = id.nwo if for_material  else id.data.nwo
        props = nwo.material_props if for_material else nwo.face_props
        active_prop_index = nwo.material_props_active_index if for_material else nwo.face_props_active_index
        scenario_collision = (not for_material and self.asset_type == 'scenario'
                              and nwo.mesh_type == '_connected_geometry_mesh_type_collision')
        
        context = self.context
        if not for_material and id.type == 'MESH':
            box.label(text=f"Face Count: {utils.human_number(len(id.data.polygons))}", icon='FACE_MAPS')
            row = box.row()
            row.operator(f"nwo.face_attribute_count_refresh", text="Refresh Face Counts", icon='FILE_REFRESH')
            if utils.face_attributes.has_legacy(id.data):
                row.operator("nwo.convert_face_attributes", text="Convert Legacy Attributes", icon='FILE_REFRESH')
            else:
                row.operator(f"nwo.face_attribute_consolidate", icon='AREA_JOIN_UP')
        box.operator('nwo.update_foundry_node', icon='MATERIAL').for_material = for_material
        
        row = box.row()
        
        if for_material:
            row.template_list(
                "NWO_UL_MaterialPropList",
                "",
                nwo,
                "material_props",
                nwo,
                "material_props_active_index",
            )
        else:
            row.template_list(
                "NWO_UL_FacePropList",
                "",
                nwo,
                "face_props",
                nwo,
                "face_props_active_index",
            )

        col = row.column(align=True)
        edit_mode = context.mode == 'EDIT_MESH'
        if for_material:
            col.menu("NWO_MT_MaterialAttributeAddMenu", text="", icon="ADD")
        else:
            col.menu("NWO_MT_FaceAttributeAddMenu", text="", icon="ADD")
            
        col.operator(f"{op_prefix}_attribute_delete", icon="REMOVE", text="")
        col.separator()
        if not for_material:
            col.operator("nwo.face_attribute_color_all", text="", icon="SHADING_RENDERED", depress=id.data.nwo.highlight).enable_highlight = not id.data.nwo.highlight
            col.separator()
        # col.operator(f"{op_prefix}_attribute_move", icon="TRIA_UP", text="").direction = "UP"
        # col.operator(f"{op_prefix}_attribute_move", icon="TRIA_DOWN", text="").direction = "DOWN"
        if not for_material:
            col.separator()
            col.menu("NWO_MT_FacePropOperatorsMenu", text="", icon='DOWNARROW_HLT')

        row = box.row()

        if not for_material:
            if id.type == 'MESH':
                if edit_mode:
                    sub = row.row(align=True)
                    sub.enabled = bool(props)
                    sub.operator("nwo.face_attribute_assign", text="Assign")
                    sub.operator("nwo.face_attribute_remove", text="Remove")
                    sub = row.row(align=True)
                    sub.enabled = bool(props)
                    sub.operator("nwo.face_attribute_select", text="Select").select = True
                    sub.operator("nwo.face_attribute_select", text="Deselect").select = False

                else:
                    sub = row.row(align=False)
                    sub.operator("nwo.face_attribute_assign", text="Assign To All Faces", icon='MESH_CUBE')
                    sub.operator("nwo.edit_face_attributes", text="Enter Edit Mode", icon="EDITMODE_HLT")

        col = box.column()
        col.use_property_split = True
        if props:
            item = props[active_prop_index]
            if (not for_material and nwo.mesh_type == '_connected_geometry_mesh_type_water_surface'
                    and item.type not in constants.WATER_SURFACE_FACE_PROPS):
                col.label(text="This property does not apply to water surfaces", icon='INFO')
                return
            col.separator()
            match item.type:
                case 'face_sides':
                    col.prop(item, 'two_sided')
                    if self.h4 and not scenario_collision:
                        col.prop(item, 'face_sides_type')
                case 'face_mode':
                    col.prop(item, 'collision_face_mode' if scenario_collision else 'face_mode')
                case 'region':
                    row = box.row()
                    row.label(text='Region')
                    row = box.row()
                    if for_material:
                        row.menu("NWO_MT_MaterialRegions", text=item.region, icon_value=get_icon_id("region"))
                    else:
                        row.menu("NWO_MT_FaceRegions", text=item.region, icon_value=get_icon_id("region"))
                case 'global_material':
                    row = box.row(align=True)
                    row.prop(item, "global_material")
                    if utils.poll_ui(('scenario', 'prefab', 'multi_prefab')):
                        if for_material:
                            row.operator("nwo.global_material_globals",text="", icon="VIEWZOOM").type = 'MATERIAL'
                        else:
                            row.operator("nwo.global_material_globals",text="", icon="VIEWZOOM").type = 'FACE'
                    else:
                        if for_material:
                            row.menu("NWO_MT_AddGlobalMaterialMaterial", text="", icon="DOWNARROW_HLT")
                        else:
                            row.menu("NWO_MT_AddGlobalMaterialFace", text="", icon="DOWNARROW_HLT")
                case 'emissive':
                    box = col.box()
                    project = utils.get_project(self.scene_nwo.scene_project)
                    halo2 = bool(project and project.game == 'halo2')
                    classic_material = bool(for_material and project and project.game in {'halo1', 'halo2'})
                    if classic_material:
                        box.operator('nwo.update_halo_material_emissive', icon='MATERIAL', text="Update Shader Emission")
                    row = box.row()
                    row.label(text="Emissive Settings")
                    if for_material or not halo2:
                        row = box.row()
                        row.prop(item, "material_lighting_emissive_color", text="Color")
                        row = box.row()
                        row.prop(item, "material_lighting_emissive_power", text="Power")
                    if halo2 and not for_material:
                        box.prop(item, 'material_lighting_emissive_power_scale')
                    if halo2:
                        box.prop(item, 'material_lighting_emissive_half_life')
                    if not classic_material and not halo2:
                        row = box.row()
                        row.prop(item, "material_lighting_emissive_quality", text="Quality")
                        row = box.row()
                        row.prop(item, "material_lighting_emissive_focus", text="Focus")
                        legacy_lighting = project and project.game in {'halo3', 'halo3odst'}
                        if legacy_lighting:
                            box.prop(item, "material_lighting_attenuation_mode")
                        row = box.row()
                        row.enabled = not legacy_lighting or item.material_lighting_attenuation_mode != 'DISABLED'
                        row.prop(item, "material_lighting_attenuation_falloff", text="Light Falloff")
                        row = box.row()
                        row.enabled = not legacy_lighting or item.material_lighting_attenuation_mode != 'DISABLED'
                        row.prop(item, "material_lighting_attenuation_cutoff", text="Light Cutoff")
                        if not legacy_lighting:
                            row = box.row()
                            row.prop(item, "material_lighting_bounce_ratio", text="Bounce Ratio",)
                        row = box.row()
                        row.prop(item, "material_lighting_use_shader_gel", text="Shader Gel")
                        row = box.row()
                        row.prop(item, "material_lighting_emissive_per_unit")
                        if legacy_lighting:
                            box.prop(item, "material_lighting_emissive_frustum")
                            if item.material_lighting_emissive_frustum:
                                box.prop(item, "material_lighting_frustum_blend")
                                box.prop(item, "material_lighting_frustum_falloff")
                                box.prop(item, "material_lighting_frustum_cutoff")
                case 'lightmap_resolution_scale':
                    project = utils.get_project(self.scene_nwo.scene_project)
                    if project and project.game in {'halo2', 'halo3', 'halo3odst'}:
                        col.prop(item, 'lightmap_resolution_scale_legacy')
                    else:
                        col.prop(item, 'lightmap_resolution_scale')
                case _:
                    col.prop(item, item.type)
            
            if not for_material:
                col: bpy.types.UILayout
                col.separator()
                col.operator("nwo.change_attribute", icon='MESH_DATA')
                
    def draw_instance_proxies(self, box, ob):
        nwo = ob.data.nwo
        supported_types = capabilities.instance_proxy_types(utils.get_game())
        if not supported_types:
            return
        collision = nwo.proxy_collision if 'collision' in supported_types else None
        physics = ([getattr(nwo, f"proxy_physics{i}", None) for i in range(200)]
                   if 'physics' in supported_types else [])
        all_physics_slots_used = all(physics)
        cookie_cutter = nwo.proxy_cookie_cutter if 'cookie_cutter' in supported_types else None

        if collision:
            row = box.row(align=True)
            row.operator("nwo.proxy_instance_edit", text="Edit Proxy Collision", icon_value=get_icon_id("collider")).proxy = collision.name
            row.operator("nwo.proxy_instance_delete", text="", icon="X").proxy = collision.name


        for idx, item in enumerate(physics):
            if item is not None:
                row = box.row(align=True)
                row.operator("nwo.proxy_instance_edit", text=f"Edit Proxy Physics [{idx}]", icon_value=get_icon_id("physics")).proxy = item.name
                row.operator("nwo.proxy_instance_delete", text="", icon="X").proxy = item.name

        if cookie_cutter:
            row = box.row(align=True)
            row.operator("nwo.proxy_instance_edit", text="Edit Proxy Cookie Cutter", icon_value=get_icon_id("cookie_cutter")).proxy = cookie_cutter.name
            row.operator("nwo.proxy_instance_delete", text="", icon="X").proxy = cookie_cutter.name

        can_add_proxy = (('collision' in supported_types and not collision)
                         or ('physics' in supported_types and not all_physics_slots_used)
                         or ('cookie_cutter' in supported_types and not cookie_cutter))
        has_physics = any(physics)
        if can_add_proxy or has_physics:
            row = box.row(align=True)
            row.scale_y = 1.3
            if can_add_proxy:
                row.operator("nwo.proxy_instance_new", text="New Instance Proxy", icon="ADD")
            if has_physics:
                row.operator(
                    "nwo.proxy_instance_physics_clear",
                    text="" if can_add_proxy else "Clear Physics Proxies",
                    icon="TRASH",
                )
    
        if (collision or has_physics or cookie_cutter) and len(self.context.selected_objects) > 1:
            row = box.row()
            row.scale_y = 1.3
            row.operator("nwo.proxy_instance_copy_to_selected", text="Copy to Selected", icon="DUPLICATE")

    def draw_material_properties(self):
        box = self.box
        row = box.row()
        context = self.context
        ob = context.object
        h4 = self.h4
        if not ob:
            row.label(text="No active object")
            return
        ob_type = ob.type
        if ob_type not in ("MESH", "CURVE", "SURFACE", "META", "FONT"):
            row.label(text="Active object does not support materials")
            return

        mat = ob.active_material
        col1 = row.column()
        col1.template_ID(ob, "active_material", new="nwo.duplicate_material")
        if mat:
            txt = "Halo Material" if h4 else "Halo Shader"
            nwo = mat.nwo

        is_sortable = len(ob.material_slots) > 1
        rows = 3
        if is_sortable:
            rows = 5

        row = box.row()

        row.template_list(
            "MATERIAL_UL_matslots",
            "",
            ob,
            "material_slots",
            ob,
            "active_material_index",
            rows=rows,
        )

        col = row.column(align=True)
        col.operator("object.material_slot_add", icon="ADD", text="")
        col.operator("object.material_slot_remove", icon="REMOVE", text="")

        col.separator()

        col.menu("MATERIAL_MT_context_menu", icon="DOWNARROW_HLT", text="")

        if is_sortable:
            col.separator()

            col.operator(
                "object.material_slot_move", icon="TRIA_UP", text=""
            ).direction = "UP"
            col.operator(
                "object.material_slot_move", icon="TRIA_DOWN", text=""
            ).direction = "DOWN"

        row = box.row()

        if ob.mode == "EDIT":
            row = box.row(align=True)
            row.operator("object.material_slot_assign", text="Assign")
            row.operator("object.material_slot_select", text="Select")
            row.operator("object.material_slot_deselect", text="Deselect")
        if mat:
            tag_type = "Material" if h4 else "Shader"
            col = box.column()
            if nwo.SpecialMaterial:
                if mat.name.startswith('+seamsealer'):
                    col.label(text=f'SeamSealer Material applied')
                elif mat.name.startswith('+seam'):
                    col.label(text=f'Seam Material applied')
                else:
                    col.label(text=f'Sky Material applied')
                    sky_perm = utils.get_sky_perm(mat)
                    if sky_perm > -1:
                        if sky_perm > 31:
                            col.label(text='Maximum Sky Permutation Index is 31', icon='ERROR')
                        else:
                            col.label(text=f"Sky Permutation {str(sky_perm)}")
                    if not h4:
                        col.operator("nwo.set_sky", text="Set Sky Permutation")
                return
            elif nwo.ConventionMaterial:
                return col.label(text=f'Non-Rendered {tag_type} applied')
            else:
                col.label(text=f"{txt} Path")
                row = col.row(align=True)
                row.prop(nwo, "shader_path", text="", icon_value=get_icon_id("tags"))
                row.operator("nwo.shader_finder_single", icon_value=get_icon_id("material_finder"), text="")
                row.operator("nwo.get_tags_list", icon="VIEWZOOM", text="").list_type = "shader_path"
                row.operator("nwo.tag_explore", text="", icon="FILE_FOLDER").prop = 'shader_path'
                has_valid_path = nwo.shader_path and Path(utils.get_tags_path(), utils.relative_path(nwo.shader_path)).exists()
                if has_valid_path:
                    row.operator(
                        "nwo.open_halo_material",
                        icon_value=utils.get_tag_editor_icon_id(),
                        text="",
                    )
                scene = utils.get_scene_props()
                project = utils.get_project(scene.scene_project)
                if project and project.game == 'halo1':
                    warning = shader_path_warning(nwo.shader_path, scene.asset_type)
                    if warning:
                        for line in warning.splitlines():
                            warning_row = col.row()
                            warning_row.alert = True
                            warning_row.label(text=line, icon='ERROR')
                if has_valid_path:
                    shader_path = mat.nwo.shader_path
                    full_path = Path(utils.get_tags_path(), shader_path)
                    col = box.box()
                    row = col.row(align=True)
                    if full_path.exists():
                        row.operator('nwo.shader_to_nodes', text='Build Preview from Tag', icon='NODE_MATERIAL').mat_name = mat.name
                    row.operator("nwo.shader_duplicate", icon='DUPLICATE')
                    col.prop(nwo, "uses_blender_nodes", text="Write Tag from Blender Nodes", icon='NODETREE')
                    if nwo.uses_blender_nodes:
                        col.operator("nwo.build_shader_single", text=f"Write Nodes to {tag_type} Tag", icon_value=get_icon_id("material_exporter")).linked_to_blender = True
                        col.separator()
                        if h4:
                            row = col.row(align=True)
                            row.prop(nwo, "material_shader", text="Default Shader")
                            row.operator("nwo.get_material_shaders", icon="VIEWZOOM", text="").batch_panel = False
                        else:
                            col.prop(nwo, nwo.shader_type_property(), text="Shader Type")

                else:
                    if nwo.shader_path:
                        col.label(text=f"{txt} Tag Not Found")
                    else:
                        col.separator()
                        col.label(text=f'Create Game {tag_type} Tag')
                        row = col.row()
                        row.operator("nwo.build_shader_single", text=f"New Empty {tag_type} Tag", icon_value=get_icon_id("material_exporter")).linked_to_blender = False
                        row.operator("nwo.build_shader_single", text=f"New Linked {tag_type} Tag", icon_value=get_icon_id("material_exporter")).linked_to_blender = True
                        col.separator()
                        col_props = col.column()
                        col_props.use_property_split = True
                        if h4:
                            row = col_props.row(align=True)
                            row.prop(nwo, "material_shader", text="Default Shader")
                            row.operator("nwo.get_material_shaders", icon="VIEWZOOM", text="")
                        else:
                            col_props.prop(nwo, nwo.shader_type_property(), text="Shader Type")

            if mat.node_tree:
                box.operator('nwo.convert_material_game', text='Convert Nodes to Project Game', icon='NODETREE').material_name = mat.name
                if mat.get('foundry_material_conversion_report'):
                    box.operator('nwo.material_conversion_report', text='Conversion Report', icon='TEXT').material_name = mat.name

            # TEXTURE PROPS
            # First validate if Material has images
            if mat.node_tree:
                if utils.recursive_image_search(mat):
                    self.draw_expandable_box(self.box.box(), self.scene_nwo, "image_properties", material=mat)
            
            self.draw_expandable_box(self.box.box(), self.scene_nwo, "material_attributes", material=mat)

                
    def draw_image_properties(self, box, mat):
        box.use_property_split = False
        nwo = mat.nwo
        col = box.column()
        col.operator("nwo.reload_images", icon='FILE_REFRESH')
        image = nwo.active_image
        col.template_ID_preview(nwo, "active_image")
        if not image:
            return
        bitmap = image.nwo
        editor = self.context.preferences.filepaths.image_editor
        if editor and image.filepath and Path(image.filepath_from_user()).exists():
            col.separator()
            end_part = utils.os_sep_partition(editor.lower(), True).strip("\"'")
            if "photoshop" in end_part:
                editor_name = "Photoshop"
                editor_icon = "photoshop"
            elif "gimp" in end_part:
                editor_name = "Gimp"
                editor_icon = "paint" # gimp
            elif "paint" in end_part:
                editor_name = "Paint"
                editor_icon = "paint"
            elif "affinity" in end_part:
                editor_name = "Affinity"
                editor_icon = "affinity"
            else:
                editor_name = "Image Editor"
                editor_icon = ""
            col.operator("nwo.open_image_editor", text=f"Open in {editor_name}", icon_value=get_icon_id(editor_icon))
            
        

        tags_dir = utils.get_tags_path()
        data_dir = utils.get_data_path()
        if bitmap.filepath:
            bitmap_path = str(Path(bitmap.filepath).with_suffix(".bitmap"))
            if not Path(tags_dir, bitmap_path).exists():
                bitmap_path = utils.dot_partition(image.filepath_from_user().lower().replace(data_dir, "")) + '.bitmap'
        else:
            bitmap_path = utils.dot_partition(image.filepath_from_user().lower().replace(data_dir, "")) + '.bitmap'

        if not Path(tags_dir, bitmap_path).exists():
            col.separator()
            col.label(text='Bitmap Export Tools')
            col.operator("nwo.export_bitmaps_single", text="Export Bitmap", icon_value=get_icon_id("texture_export"))
            col.separator()
            col_props = col.column()
            col_props.use_property_split = True
            col_props.prop(bitmap, "bitmap_type", text="Type")
            if utils.get_game() in {'halo1', 'halo2'}:
                col_props.prop(bitmap, "bitmap_shape")
            return
        col.separator()
        col.operator("nwo.open_foundation_tag", text="Open Bitmap Tag", icon_value=utils.get_tag_editor_icon_id()).tag_path = bitmap_path
        col.separator()
        col.label(text='Bitmap Export Tools')
        col.prop(bitmap, "export", text="Link Bitmap to Blender Image", icon="TEXTURE")
        if bitmap.export:
            col.operator("nwo.export_bitmaps_single", text="Update Bitmap", icon_value=get_icon_id("texture_export"))
            col.separator()
            col_props = col.column()
            col_props.use_property_split = True
            col_props.prop(bitmap, "bitmap_type", text="Type")
            if utils.get_game() in {'halo1', 'halo2'}:
                col_props.prop(bitmap, "bitmap_shape")
            col_props.prop(bitmap, "reexport_tiff", text="Update source TIFF")
            
    def draw_cinematic_animation_events(self, box, actor):
        nwo = actor.nwo
        events = nwo.cinematic_animation_events
        if not events:
            box.operator('nwo.edit_cinematic_animation_events', text='New Event', icon='ADD').operation = 'ADD'
            return

        row = box.row()
        row.template_list('NWO_UL_CinematicAnimationEvents', '', nwo, 'cinematic_animation_events',
                          nwo, 'active_cinematic_animation_event_index', rows=4)
        buttons = row.column(align=True)
        buttons.operator('nwo.edit_cinematic_animation_events', text='', icon='ADD').operation = 'ADD'
        buttons.operator('nwo.edit_cinematic_animation_events', text='', icon='REMOVE').operation = 'REMOVE'
        buttons.operator('nwo.edit_cinematic_animation_events', text='', icon='DUPLICATE').operation = 'DUPLICATE'
        buttons.separator()
        buttons.operator('nwo.edit_cinematic_animation_events', text='', icon='TRIA_UP').operation = 'UP'
        buttons.operator('nwo.edit_cinematic_animation_events', text='', icon='TRIA_DOWN').operation = 'DOWN'

        index = nwo.active_cinematic_animation_event_index
        if not 0 <= index < len(events):
            return
        event = events[index]
        col = box.column()
        col.use_property_split = True
        col.prop(event, 'shot')
        col.prop(event, 'event_type')
        if event.event_type == EVENT_TYPE_WRINKLE_MAP:
            col.prop(event, 'wrinkle_map_face_region')
            label = 'Wrinkle Map Factor'
        else:
            col.prop(event, 'object_function_name')
            if event.object_function_name == CUSTOM_OBJECT_FUNCTION:
                col.prop(event, 'object_function_custom_name')
            label = 'Function Value'
        col.use_property_decorate = True
        col.prop(nwo, f'["{event.name}"]', text=label)
        col.use_property_decorate = False
        col.prop(event, 'use_frame_range')
        if event.use_frame_range:
            col.prop(event, 'frame_start')
            col.prop(event, 'frame_end')

    def draw_cinematic_events(self, nwo, ob, box):
        workflow.draw_text(box, f"Shot {self.context.scene.nwo.current_shot} · Scene frame {self.context.scene.frame_current} · Shot frame {self.context.scene.nwo.shot_frame}", self.context, 'CAMERA_DATA')
        camera = self.context.scene.camera
        workflow.draw_text(box, f"Current camera: {camera.name if camera else 'None'}", self.context)
        event = None
        event_index = nwo.active_cinematic_event_index
        if 0 <= event_index < len(nwo.cinematic_events):
            event = nwo.cinematic_events[event_index]

        row = box.row(align=True)
        row.operator('object.select_camera', text='Select Current Camera', icon='OUTLINER_OB_CAMERA')
        if event is not None:
            row.operator('nwo.workflow_jump_event', text='Jump to Event Frame', icon='TIME').frame = event.frame

        row = box.row()
        row.template_list(
            "NWO_UL_CinematicEvents",
            "",
            nwo,
            "cinematic_events",
            nwo,
            "active_cinematic_event_index",
        )
        col = row.column(align=True)
        col.operator("nwo.cinematic_event_add", icon="ADD", text="")
        col.operator("nwo.cinematic_event_remove", icon="REMOVE", text="")
        col.operator("nwo.cinematic_event_duplicate", icon="DUPLICATE", text="")
        col.separator()
        col.operator("nwo.cinematic_events_clear", icon="CANCEL", text="")
        if nwo.cinematic_events:
            col.separator()
            op = col.operator("nwo.transform_cinematic_event_frames", icon="ARROW_LEFTRIGHT", text="")
            op.operation = 'MOVE'
            op = col.operator("nwo.transform_cinematic_event_frames", icon="FULLSCREEN_ENTER", text="")
            op.operation = 'SCALE'
        
        if event is None:
            return
        
        game = utils.get_game()
        classic = game in {'halo1', 'halo2'}
        col = box.column()
        col.use_property_split = True
        row = col.row()
        row.use_property_split = False
        row.prop(event, "type", expand=True)
        row = col.row(align=True)
        row.prop(event, "frame", text="Fallback Frame" if event.type == 'DIALOGUE' and event.sound_strip else "Frame")
        row.operator("nwo.cinematic_event_set_frame", text="", icon="KEYFRAME_HLT")
        match event.type:
            case 'DIALOGUE':
                draw_tag_path(col, event, "sound_tag")
                if not classic:
                    draw_tag_path(col, event, "female_sound_tag")
                    if game in {'reach', 'halo2a'}:
                        col.prop(event, "dialogue_use_fallback")
                col.prop(event, "sound_scale")
                col.prop(event, "actor")
                if game == 'halo2':
                    col.prop(event, "default_sound_effect")
                elif not classic:
                    row = col.row(align=True)
                    row.prop(event, "default_sound_effect")
                    row.operator_menu_enum("nwo.get_sound_effects", "fx", icon="DOWNARROW_HLT", text="")
                if game != 'halo1':
                    col.prop(event, "subtitle")
                if not classic:
                    col.prop(event, "female_subtitle")
                    col.prop(event, "subtitle_character")
                if self.scene.sequence_editor:
                    col.prop_search(
                        event,
                        "sound_strip",
                        self.scene.sequence_editor,
                        "strips_all",
                        text="Sound Strip",
                        icon='PLAY_SOUND'
                    )
            case 'EFFECT':
                draw_tag_path(col, event, "effect")
                col.prop(event, "marker")
                row = col.row(align=True)
                row.prop(event, "marker_name")
                if bpy.ops.nwo.get_model_markers_event.poll():
                    row.operator_menu_enum("nwo.get_model_markers_event", "marker", icon="DOWNARROW_HLT", text="")
                if self.h4:
                    col.prop(event, "effect_state")
                    col.prop(event, "effect_size_scale")
                    col.prop(event, "function_a")
                    col.prop(event, "function_b")
                    col.prop(event, "looping")
            case 'SCRIPT':
                col.prop(event, "script_type")
                from ...tags.cinematic_cues import cue_available
                supported = cue_available(game, event.script_type)
                if classic:
                    from ...export.classic_cinematic import script_event_supported
                    supported = script_event_supported(game, event.script_type)
                if not supported:
                    col.label(text="This script type is unavailable in this game", icon='INFO')
                    return
                get_item_available = False
                tag_path = _cinematic_event_script_target_tag_path(event)
                if tag_path:
                    path = Path(utils.get_tags_path(), tag_path)
                    get_item_available = path.exists() and path.is_file()

                def draw_script_target(text="Object"):
                    col.prop(event, "actor", text=text)
                    if event.actor is not None and event.actor.nwo.attachments:
                        col.prop(event, "script_attachment")
                        
                match event.script_type:
                    case 'CUSTOM':
                        col.prop(event, "actor")
                        self.draw_script_field(col, event, "script", "text", "script_use_text", "Script")
                    case 'WEAPON_TRIGGER_START' | 'WEAPON_TRIGGER_STOP':
                        draw_script_target("Actor")
                        row = col.row()
                        row.prop(event, "script_weapon_barrel", expand=True)
                        if event.script_type == 'WEAPON_TRIGGER_START':
                            col.prop(event, "script_bool", text="Hold Trigger")
                    case 'SET_VARIANT':
                        draw_script_target()
                        row = col.row()
                        row.prop(event, "script_variant", text="Variant")
                        if get_item_available:
                            row.operator_menu_enum("nwo.get_cinematic_variant", "item", icon="DOWNARROW_HLT", text="")
                    case 'SET_PERMUTATION':
                        draw_script_target()
                        row = col.row()
                        row.prop(event, "script_region", text="Region")
                        if get_item_available:
                            row.operator_menu_enum("nwo.get_cinematic_region", "item", icon="DOWNARROW_HLT", text="")
                        row = col.row()
                        row.prop(event, "script_permutation", text="Permutation")
                        if get_item_available:
                            row.operator_menu_enum("nwo.get_cinematic_permutation", "item", icon="DOWNARROW_HLT", text="")
                    case 'SET_REGION_STATE':
                        draw_script_target()
                        row = col.row()
                        row.prop(event, "script_region", text="Region")
                        if get_item_available:
                            row.operator_menu_enum("nwo.get_cinematic_region", "item", icon="DOWNARROW_HLT", text="")
                        col.prop(event, "script_state", text="State")
                    case 'SET_MODEL_STATE_PROPERTY':
                        draw_script_target()
                        col.prop(event, "script_state_property", text="State Property")
                        col.prop(event, "script_bool", text="On")
                    case 'HIDE' | 'UNHIDE' | 'DESTROY' | 'OBJECT_CANNOT_DIE' | 'OBJECT_CAN_DIE' | 'OBJECT_PROJECTILE_COLLISION_ON' | 'OBJECT_PROJECTILE_COLLISION_OFF':
                        draw_script_target()
                    case 'DAMAGE_OBJECT':
                        draw_script_target()
                        if classic:
                            draw_tag_path(col, event, "script_damage_tag")
                            return
                        row = col.row()
                        row.prop(event, "script_region", text="Region")
                        if get_item_available:
                            row.operator_menu_enum("nwo.get_cinematic_region", "item", icon="DOWNARROW_HLT", text="")
                        col.prop(event, "script_damage", text="Damage")
                    case 'FADE_IN' | 'FADE_OUT':
                        col.prop(event, "script_color", text="Color")
                        col.prop(event, "script_seconds", text="Seconds")
                    case 'SET_TITLE':
                        row = col.row(align=True)
                        row.prop(event, "script_text", text="Title String ID")
                        if bpy.ops.nwo.get_scenario_cutscene_titles.poll():
                            row.operator_menu_enum("nwo.get_scenario_cutscene_titles", "cutscene_title", icon="DOWNARROW_HLT", text="")
                    case 'PLAY_SOUND':
                        draw_tag_path(col, event, "sound_tag")
                        draw_script_target()
                        col.prop(event, "script_factor", text="Sound Scale")
                    case 'SOUND_CLASS_GAIN':
                        row = col.row()
                        row.prop(event, "script_text", text="Sound Class(es)")
                        if not classic:
                            row.operator_menu_enum("nwo.get_sound_classes", "sound_class", icon="DOWNARROW_HLT", text="")
                        col.prop(event, "script_float", text="Gain (dB)")
                        col.prop(event, "script_seconds", text="Transition Time")
                    case 'SOUND_ENABLE_DUCKER' | 'SOUND_DISABLE_DUCKER':
                        row = col.row()
                        row.prop(event, "script_text", text="Sound Class(es)")
                        if not classic:
                            row.operator_menu_enum("nwo.get_sound_classes", "sound_class", icon="DOWNARROW_HLT", text="")
                    case 'START_GLOBAL_EFFECT':
                        row = col.row()
                        row.prop(event, "default_sound_effect", text="Sound Effect")
                        row.operator_menu_enum("nwo.get_sound_effects", "fx", icon="DOWNARROW_HLT", text="")
                        col.prop(event, "script_factor", text="Scale")
                        col.prop(event, "script_seconds", text="Duration")
                    case 'STOP_GLOBAL_EFFECT':
                        row = col.row()
                        row.prop(event, "default_sound_effect", text="Sound Effect")
                        row.operator_menu_enum("nwo.get_sound_effects", "fx", icon="DOWNARROW_HLT", text="")
                    case 'SET_GRAVITY':
                        col.prop(event, "script_float", text="Gravity Scale")
                    case 'MOVE_ATTACHMENTS':
                        col.prop(event, "actor")
                        col.prop(event, "script_move_from")
                        col.prop(event, "script_move_to")
                        col.prop(event, "script_move_child")
                    case 'SCREEN_FILTER':
                        col.prop(event, "script_screen_light", index=0, text="Light Enhancement From")
                        col.prop(event, "script_screen_light", index=1, text="Light Enhancement To")
                        col.prop(event, "script_screen_desaturation", index=0, text="Desaturation From")
                        col.prop(event, "script_screen_desaturation", index=1, text="Desaturation To")
                        col.prop(event, "script_bool", text="Additive")
                        col.prop(event, "script_seconds", text="Duration")
                    case 'SCREEN_TINT':
                        col.prop(event, "script_color", text="Desaturation Tint")
                    case 'SCREEN_CONVOLUTION':
                        col.prop(event, "script_screen_modes", index=0, text="Mode 1")
                        col.prop(event, "script_screen_modes", index=1, text="Mode 2")
                        col.prop(event, "script_screen_amount", index=0, text="Strength From")
                        col.prop(event, "script_screen_amount", index=1, text="Strength To")
                        col.prop(event, "script_seconds", text="Duration")
                    case 'SCREEN_VIDEO':
                        col.prop(event, "script_screen_noise")
                        col.prop(event, "script_screen_overbright")
                    case 'ENV_ATTENUATION':
                        col.prop(event, "script_env_attenuation", index=0, text="Attenuation From")
                        col.prop(event, "script_env_attenuation", index=1, text="Attenuation To")
                        col.prop(event, "script_seconds", text="Duration")
                    case 'ENV_BITMAP':
                        draw_tag_path(col, event, "script_env_bitmap")
                    case 'ENV_TINT':
                        col.prop(event, "script_color", text="Perpendicular Tint")
                        col.prop(event, "script_env_brightness", index=0, text="Perpendicular Brightness")
                        col.prop(event, "script_env_parallel")
                        col.prop(event, "script_env_brightness", index=1, text="Parallel Brightness")
                    case 'ENV_DYNAMIC':
                        col.prop(event, "script_bool", text="Enable Dynamic Reflections")
                        row = col.row()
                        row.enabled = event.script_bool
                        row.prop(event, "script_env_filtering")
                    case 'CAMERA_PREDICT':
                        col.prop(event, "script_predict_shot")
                        col.prop(event, "script_predict_frame")
                        
            case 'MUSIC':
                draw_tag_path(col, event, "music")
                col.prop(event, "stop", text="Stop Music / Foley")
            case 'FUNCTION':
                if game == 'halo1':
                    col.label(text="Function cues are unavailable in Halo 1", icon='INFO')
                    return
                col.prop(event, "actor")
                row = col.row(align=True)
                row.prop(event, "function_name")
                if bpy.ops.nwo.get_cinematic_functions.poll():
                    row.operator_menu_enum("nwo.get_cinematic_functions", "function", icon="DOWNARROW_HLT", text="")
                col.prop(event, "clear_function")
                row = col.row()
                row.enabled = (not event.clear_function)
                row.prop(event, "value")
                row = col.row()
                row.enabled = (not event.clear_function)
                row.prop(event, "interpolation_time")
                

    def draw_animation_manager(self):
        box = self.box
        context = self.context
        ob = context.object
        scene_nwo = utils.get_scene_props()

        if self.asset_type == 'cinematic':
            return self.draw_cinematic_events(context.scene.nwo, ob, box)

        camera_graph = is_camera_animation_graph(scene_nwo)
        if not camera_graph and draw_current_preview(context, box):
            return

        if not scene_nwo.animations:
            if camera_graph:
                box.label(text="Select a camera to create an animation.", icon='CAMERA_DATA')
            box.operator("nwo.new_animation", icon="ANIM", text="New Animation")
            if not camera_graph:
                box.operator("nwo.select_armature", text="Select Armature", icon='OUTLINER_OB_ARMATURE')
            box.operator("nwo.animations_from_actions", icon='UV_SYNC_SELECT')
            box.operator("nwo.animations_from_blend", icon='IMPORT')
            return

        row = box.row()
        row.template_list(
            "NWO_UL_AnimationList",
            "",
            scene_nwo,
            "animations",
            scene_nwo,
            "active_animation_index",
        )

        col = row.column(align=True)
        col.operator("nwo.new_animation", icon="ADD", text="")
        col.operator("nwo.delete_animation", icon="REMOVE", text="")
        col.operator("nwo.set_animation_name", icon='GREASEPENCIL', text="")
        col.separator()
        up_index, down_index = animation_move_targets(context, scene_nwo, use_cached_flags=True)
        move_up = col.row(align=True)
        move_up.enabled = up_index is not None
        move_up.operator("nwo.move_animation", icon='TRIA_UP', text="").direction = 'UP'
        move_down = col.row(align=True)
        move_down.enabled = down_index is not None
        move_down.operator("nwo.move_animation", icon='TRIA_DOWN', text="").direction = 'DOWN'
        col.separator()
        col.operator("nwo.unlink_animation", icon="X", text="")
        col.separator()
        col.operator("nwo.set_timeline", text="", icon='TIME')
        if not camera_graph and (not ob or ob.type != "ARMATURE"):
            col.separator()
            col.operator("nwo.select_armature", text="", icon='OUTLINER_OB_ARMATURE')

        if not camera_graph:
            col.separator()
            col.menu("NWO_MT_AnimationTools", text="", icon='DOWNARROW_HLT')

        if scene_nwo.active_animation_index < 0:
            box.label(text="No Animation Selected")
            return

        animation = scene_nwo.animations[min(scene_nwo.active_animation_index, len(scene_nwo.animations) - 1)]
        if camera_graph:
            row = box.row(align=True)
            row.prop(animation, "frame_start", text="Start Frame", icon='KEYFRAME_HLT')
            row.prop(animation, "frame_end", text="End Frame", icon='KEYFRAME_HLT')
        else:
            show_vehicle, show_sync_actor = animation_panel_companions(context)
            toolbar = box.row(align=True)
            toolbar.operator_context = 'INVOKE_DEFAULT'
            toolbar.operator('nwo.preview_current_animation', text='Preview', icon='PLAY')
            companions = toolbar.row(align=True)
            companions.alignment = 'RIGHT'
            companions.operator('nwo.load_animation_weapon', text='', icon_value=get_icon_id('weapon'))
            if show_vehicle:
                companions.operator('nwo.load_animation_vehicle', text='', icon_value=get_icon_id('vehicle'))
            if show_sync_actor:
                companions.operator('nwo.load_animation_sync_participant', text='', icon_value=get_icon_id('biped'))

            if utils.uses_legacy_export():
                try:
                    capabilities.validate_legacy_animation(animation, utils.get_game(), animation.name)
                except ValueError as exc:
                    workflow.draw_text(box, str(exc), context, 'ERROR')

            project = utils.get_project(scene_nwo.scene_project)
            game = project.game if project else utils.get_game()
            animation_type = animation.animation_type
            box.separator(factor=0.5)
            settings = box.column(align=True)
            settings.use_property_split = True
            settings.prop(animation, "animation_type")
            if animation_type == 'base':
                settings.prop(animation, 'animation_movement_data')
            elif animation_type == 'replacement':
                settings.row().prop(animation, 'animation_space', expand=True)
            if game != 'halo1':
                settings.prop(animation, "compression", text="Compression")

            if animation_type == 'overlay':
                if game in capabilities.LEGACY_GAMES:
                    settings.prop_search(animation, "blend_screen", scene_nwo, "blend_screens")
                    if not animation.external:
                        row = box.row(align=True)
                        row.operator('nwo.generate_blend_screen_poses', text='Regenerate Aim Keys', icon='ANIM')
                        row.operator('nwo.generate_blend_screen_poses', text='New Authored Screen', icon='ADD').create_screen = True
                else:
                    settings.prop(animation, "pose_overlay")
                    if animation.pose_overlay and not animation.external:
                        box.operator('nwo.generate_poses', text='Generate Poses', icon='ANIM')

            if animation_type == 'composite':
                if self.h4:
                    self.draw_animation_composites(box, animation)
                else:
                    game_name = workflow.GAME_NAMES.get(game, game)
                    box.label(text=f"Composite animations are not supported by {game_name}")
            elif animation_type != 'world':
                row = box.row(align=True)
                row.prop(animation, "frame_start", text='Start Frame', icon='KEYFRAME_HLT')
                row.prop(animation, "frame_end", text='End Frame', icon='KEYFRAME_HLT')
                tokens = utils.tokenise(animation.name)
                if tokens and tokens[0] == "suspension":
                    suspension = box.column(align=True)
                    suspension.use_property_split = True
                    suspension.prop(animation, "suspension_marker", icon='OUTLINER_OB_EMPTY')
                    suspension.prop(animation, "suspension_contact_marker", icon='OUTLINER_OB_EMPTY')
                    suspension.prop_search(animation, "suspension_destroyed_region_name", scene_nwo, "regions_table")
                    if animation.suspension_destroyed_region_name:
                        suspension.prop(animation, "suspension_destroyed_contact_marker", icon='OUTLINER_OB_EMPTY')

        box.separator(factor=0.5)
        if not camera_graph and animation.external:
            col = box.column(align=True)
            col.prop(animation, "external")
            row = col.row(align=True)
            row.prop(animation, "gr2_path")
            row.operator("nwo.select_external_animation_path", text="", icon='FILEBROWSER').path_type = 'GR2'
            if utils.has_gr2_viewer():
                row.operator("nwo.open_external_animation_gr2", icon_value=get_icon_id("granny3d"), text="")
            row = col.row(align=True)
            row.prop(animation, "blend_path")
            row.operator("nwo.select_external_animation_path", text="", icon='FILEBROWSER').path_type = 'BLEND'
            row.operator("nwo.open_external_animation_blend", icon='BLENDER', text="")
        else:
            header = box.row(align=True)
            header.label(text="Action Tracks")
            actions = header.row(align=True)
            actions.alignment = 'RIGHT'
            actions.operator("nwo.animation_frames_sync_to_keyframes", text="", icon='FILE_REFRESH',
                             depress=scene_nwo.keyframe_sync_active)
            actions.operator("nwo.action_tracks_set_active", text="", icon='ACTION_TWEAK')
            if utils.has_gr2_viewer():
                actions.operator("nwo.open_external_animation_gr2", icon_value=get_icon_id("granny3d"), text="")

            row = box.row()
            row.template_list(
                "NWO_UL_ActionTrack",
                "",
                animation,
                "action_tracks",
                animation,
                "active_action_group_index",
                rows=3,
            )
            col = row.column(align=True)
            col.operator("nwo.action_track_add", text="", icon="ADD")
            col.operator("nwo.action_track_remove", icon="REMOVE", text="")
            col.separator()
            col.operator("nwo.action_track_move", text="", icon="TRIA_UP").direction = 'up'
            col.operator("nwo.action_track_move", icon="TRIA_DOWN", text="").direction = 'down'

            warning = animation_track_warning(animation)
            if warning:
                workflow.draw_text(box, warning, context, 'ERROR')

        if camera_graph:
            return

        if not scene_nwo.is_child_asset:
            self.draw_expandable_box(box.box(), scene_nwo, "animation_renames",
                                     f"Renames ({len(animation.animation_renames)})", ob=animation)

        if not animation.external:
            self.draw_expandable_box(box.box(), scene_nwo, "animation_events",
                                     f"Events ({len(animation.animation_events)})", ob=animation)

        if not scene_nwo.is_child_asset:
            self.draw_expandable_box(box.box(), scene_nwo, "animation_nodes",
                                     f"Nodes ({len(animation.animation_nodes)})", ob=animation)
            tag_props_label = "Tag Properties (Blender)" if animation.author_type == 'BLENDER' else "Tag Properties"
            self.draw_expandable_box(box.box(), scene_nwo, "animation_tag_props", tag_props_label, ob=animation)

    def draw_animation_renames(self, box, animation):
        if not animation.animation_renames:
            box.operator("nwo.animation_rename_add", text="New Rename", icon_value=get_icon_id('animation_rename'))
            return
        rename_box = box.box()
        col = rename_box.column()
        row = col.row()
        row.label(text="Animation Renames")
        row = col.row()
        rows = 3
        row.template_list(
            "NWO_UL_AnimationRename",
            "",
            animation,
            "animation_renames",
            animation,
            "active_animation_rename_index",
            rows=rows,
        )
        col = row.column(align=True)
        col.operator("nwo.animation_rename_add", text="", icon="ADD")
        col.operator("nwo.animation_rename_remove", icon="REMOVE", text="")
        edit = col.operator("nwo.set_animation_name", text="", icon="GREASEPENCIL")
        edit.target = "rename"
        col.separator()
        col.operator("nwo.animation_rename_move", text="", icon="TRIA_UP").direction = 'up'
        col.operator("nwo.animation_rename_move", icon="TRIA_DOWN", text="").direction = 'down'
        
    def draw_animation_events(self, box, animation):
        if not animation.animation_events:
            box.operator("nwo.animation_event_list_add", text="New Event", icon_value=get_icon_id('animation_event'))
            if bpy.ops.nwo.paste_events.poll():
                box.operator("nwo.paste_events", icon="PASTEDOWN")
            return
        scene_nwo = self.scene_nwo
        event_box = box.box()
        row = event_box.row()
        row.label(text="Animation Events")
        row = event_box.row()
        rows = 4
        row.template_list(
            "NWO_UL_AnimProps_Events",
            "",
            animation,
            "animation_events",
            animation,
            "active_animation_event_index",
            rows=rows,
        )

        col = row.column(align=True)
        col.operator("nwo.animation_event_list_add", icon="ADD", text="")
        col.operator("nwo.animation_event_list_remove", icon="REMOVE", text="")
        col.operator("nwo.animation_event_list_copy", icon="DUPLICATE", text="")
        col.separator()
        col.operator("nwo.animation_event_move", text="", icon="TRIA_UP").direction = 'up'
        col.operator("nwo.animation_event_move", icon="TRIA_DOWN", text="").direction = 'down'
        
        row = event_box.row()
        row.operator("nwo.copy_events", icon="COPYDOWN")
        row.operator("nwo.paste_events", icon="PASTEDOWN")
        row = event_box.row()
        row.operator("nwo.export_animation_frame_events", icon="EXPORT")

        if animation.animation_events:
            item = animation.animation_events[animation.active_animation_event_index]
            # row = layout.row()
            # row.prop(item, "name") # debug only
            flow = event_box.grid_flow(
                row_major=True,
                columns=0,
                even_columns=True,
                even_rows=False,
                align=False,
            )
            col = flow.column()
            col.use_property_split = True
            col.prop(item, "event_type")
            if item.event_type == '_connected_geometry_animation_event_type_frame':
                row = col.row()
                if utils.get_game() != 'halo1':
                    row.prop(item, 'multi_frame', expand=True)
                if item.multi_frame == "range":
                    row = col.row(align=True)
                    row.prop(item, "frame_frame", text="Frame Start")
                    row.operator("nwo.animation_event_set_frame", text="", icon="KEYFRAME_HLT").prop_to_set = "frame_frame"
                    row = col.row(align=True)
                    row.prop(item, "frame_range", text="Frame End")
                    row.operator("nwo.animation_event_set_frame", text="", icon="KEYFRAME_HLT").prop_to_set = "frame_range"
                else:
                    row = col.row(align=True)
                    row.prop(item, "frame_frame")
                    row.operator("nwo.animation_event_set_frame", text="", icon="KEYFRAME_HLT").prop_to_set = "frame_frame"
                    
                col.prop(item, "frame_name", text="Event")
                
                
                if item.event_data:
                    event_data_box = event_box.box()
                    row = event_data_box.row()
                    row.label(text="Animation Event Data")
                    row = event_data_box.row()
                    rows = 3
                    row.template_list(
                        "NWO_UL_AnimProps_EventsData",
                        "",
                        item,
                        "event_data",
                        item,
                        "active_event_data_index",
                        rows=rows,
                    )
                    col = row.column(align=True)
                    col.operator("nwo.add_animation_event_data", icon="ADD", text="")
                    col.operator("nwo.remove_animation_event_data", icon="REMOVE", text="")
                    
                    data = item.event_data[item.active_event_data_index]
                    
                    col = event_data_box.column()
                    col.separator()
                    col.use_property_split = True
                    row = col.row()
                    row.use_property_split = False
                    row.prop(data, "data_type", expand=True)
                    col.separator()
                    col.prop(data, "frame_offset")
                    col.separator()
                    if data.data_type == 'DIALOGUE':
                        col.prop(data, "dialogue_event")
                        if capabilities.event_data_property_supported(utils.get_game(), 'damage_effect_reporting_type', data.data_type):
                            col.prop(data, "damage_effect_reporting_type")
                    else:
                        if data.data_type == 'EFFECT':
                            draw_tag_path(col, data, "event_effect_tag")
                            if capabilities.event_data_property_supported(utils.get_game(), 'damage_effect_reporting_type', data.data_type):
                                col.prop(data, 'damage_effect_reporting_type')
                            if capabilities.event_data_property_supported(utils.get_game(), 'marker', data.data_type):
                                col.prop(data, "marker")
                        else:
                            draw_tag_path(col, data, "event_sound_tag")
                            if capabilities.event_data_property_supported(utils.get_game(), 'marker', data.data_type):
                                col.prop(data, "marker")
                        col.separator()
                        if self.h4:
                            draw_tag_path(col, data, "event_model")
                            col.prop(data, "variant")
                        col.separator()
                        if capabilities.event_data_property_supported(utils.get_game(), 'flag_allow_on_player', data.data_type):
                            col.prop(data, "flag_allow_on_player")
                        if capabilities.event_data_property_supported(utils.get_game(), 'flag_left_arm_only', data.data_type):
                            col.prop(data, "flag_left_arm_only")
                        if capabilities.event_data_property_supported(utils.get_game(), 'flag_right_arm_only', data.data_type):
                            col.prop(data, "flag_right_arm_only")
                        if capabilities.event_data_property_supported(utils.get_game(), 'flag_first_person_only', data.data_type):
                            col.prop(data, "flag_first_person_only")
                        if capabilities.event_data_property_supported(utils.get_game(), 'flag_third_person_only', data.data_type):
                            col.prop(data, "flag_third_person_only")
                        if capabilities.event_data_property_supported(utils.get_game(), 'flag_forward_only', data.data_type):
                            col.prop(data, "flag_forward_only")
                        if capabilities.event_data_property_supported(utils.get_game(), 'flag_reverse_only', data.data_type):
                            col.prop(data, "flag_reverse_only")
                        if capabilities.event_data_property_supported(utils.get_game(), 'flag_fp_no_aged_weapons', data.data_type):
                            col.prop(data, "flag_fp_no_aged_weapons")
                        _draw_event_data_recovery(col, data, utils.get_game())
                    
                    
                    
                else:
                    event_box.operator("nwo.add_animation_event_data", icon="ADD", text="Add Event Data")
                
            elif (
                item.event_type
                == "_connected_geometry_animation_event_type_wrinkle_map"
            ):
                row = col.row(align=True)
                col.prop(item, "wrinkle_map_face_region", text="Face Region")
                _draw_event_influence_property(col, item, animation, self.context, text="Wrinkle Map Factor")
                # col.prop(item, "name", text="Event Name")
            elif (
                item.event_type
                == "_connected_geometry_animation_event_type_import"
            ):
                row = col.row(align=True)
                row.prop(item, "frame_frame", text="Frame")
                row.operator("nwo.animation_event_set_frame", text="", icon="KEYFRAME_HLT").prop_to_set = "frame_frame"
                col.prop(item, "import_name")
            elif item.event_type.startswith('_connected_geometry_animation_event_type_ik'):
                active = item.event_type == '_connected_geometry_animation_event_type_ik_active'
                valid_ik_chains = [chain for chain in scene_nwo.ik_chains if chain.start_node and chain.effector_node]
                if not valid_ik_chains:
                    col.label(text='Add IK Chains in the Asset Editor tab', icon='ERROR')
                    return
                col.prop(item, "ik_chain")
                # col.prop(item, "ik_active_tag")
                # col.prop(item, "ik_target_tag")
                col.prop(item, "ik_game_marker_name")
                col.prop(item, "ik_target_usage")
                _draw_event_influence_property(col, item, animation, self.context, text="IK Influence")
                col.separator()
                col.prop(item, "ik_target_marker", icon='EMPTY_AXIS')
                if utils.pointer_ob_valid(item.ik_target_marker) and item.ik_target_marker.type == 'ARMATURE':
                    col.prop(item, "ik_target_marker_bone", icon='BONE_DATA')
                col.prop(item, 'ik_pole_vector', icon='SPHERE')
                if utils.pointer_ob_valid(item.ik_pole_vector) and item.ik_pole_vector.type == 'ARMATURE':
                    col.prop(item, "ik_pole_vector_bone", icon='BONE_DATA')
                    
                # col.operator("nwo.preview_ik_event", text="Toggle IK Preview", icon='CON_KINEMATIC').single_animation = False
                # col.prop(item, "ik_proxy_target_id")
                # col.prop(item, "ik_pole_vector_id")
                # col.prop(item, "ik_effector_id")
            elif (
                item.event_type
                == "_connected_geometry_animation_event_type_object_function"
            ):
                col.prop(item, "object_function_name")
                if item.object_function_name == CUSTOM_OBJECT_FUNCTION:
                    col.prop(item, "object_function_custom_name")
                _draw_event_influence_property(col, item, animation, self.context, text="Function Value")
                # col.prop(item, "name", text="Event Name")
            elif (
                item.event_type
                == "_connected_geometry_animation_event_type_import"
            ):
                col.prop(item, "frame_frame")
                col.prop(item, "import_name")
    
    def draw_animation_nodes(self, box, animation):
        if not animation.animation_nodes:
            box.operator("nwo.add_animation_node", text="New Animation Node", icon='BONE_DATA')
            return
        ob = self.context.object
        node_box = box.box()
        col = node_box.column()
        row = col.row()
        row.label(text="Animation Nodes")
        row = col.row()
        rows = 3
        row.template_list(
            "NWO_UL_AnimProps_Node",
            "",
            animation,
            "animation_nodes",
            animation,
            "active_animation_node_index",
            rows=rows,
        )
        col = row.column(align=True)
        col.operator("nwo.add_animation_node", text="", icon="ADD")
        col.operator("nwo.remove_animation_node", icon="REMOVE", text="")
        node = animation.animation_nodes[animation.active_animation_node_index]
        col = node_box.column()
        if not ob or ob.type != 'ARMATURE':
            return col.label(text="Select Armature to set node bone")
        col.prop_search(node, "name", ob.pose, 'bones', results_are_suggestions=True, icon='BONE_DATA')
        col.prop(node, "node_type", expand=True)
    
    def draw_animation_tag_props(self, box, animation):
        is_replacement = animation.animation_type == 'replacement'
        row = box.row()
        row.prop(animation, "author_type", expand=True)
        col = box.column()
        col.use_property_split = True
        col.enabled = animation.author_type == 'BLENDER'
        col.separator()
        col.prop(animation, "weight")
        col.prop(animation, "loop_frame_index")
        if utils.get_game() == 'halo1':
            for prop in ('disable_interpolation_in','disable_interpolation_out','disable_mode_ik','disable_weapon_ik',
                         'disable_weapon_aim','disable_look_screen','disable_transition_adjustment','force_weapon_ik_on',
                         'enable_animated_source_interpolation','disable_ik_sets','disable_ik_chains','translate_and_scale_root_only',
                         'enable_blend_out_on_replacement_anims','disable_subframe_interp_on_loop',
                         'do_not_monitor_changes','verify_sound_events','do_not_inherit_for_player_graphs',
                         'override_blend_in_time','override_blend_out_time'):
                if getattr(animation, prop):
                    recovery = col.row()
                    recovery.alert = True
                    recovery.prop(animation, prop, text='Unsupported ' + prop.replace('_', ' ').title() + ' (clear)')
            return
        col.label(text="Flags")
        col.prop(animation, "disable_interpolation_in")
        col.prop(animation, "disable_interpolation_out")
        col.prop(animation, "disable_mode_ik")
        col.prop(animation, "disable_weapon_ik")
        col.prop(animation, "disable_weapon_aim")
        col.prop(animation, "disable_look_screen")
        col.prop(animation, "disable_transition_adjustment")
        col.prop(animation, "force_weapon_ik_on")
        col.prop(animation, "enable_animated_source_interpolation")
        col.prop(animation, "disable_ik_sets")
        col.prop(animation, "disable_ik_chains")
        col.prop(animation, "translate_and_scale_root_only")
            
        if self.h4:
            col.prop(animation, "override_player_input_with_motion")
        else:
            col.prop(animation, "disable_subframe_interp_on_loop")
            
        col.label(text="Blending")
        col.prop(animation, "override_blend_in_time")
        if is_replacement:
            col.prop(animation, "enable_blend_out_on_replacement_anims")
            row = col.row()
            row.enabled = animation.enable_blend_out_on_replacement_anims
            row.prop(animation, "override_blend_out_time")
            
        col.label(text="Production Flags")
        col.prop(animation, "do_not_monitor_changes")
        col.prop(animation, "verify_sound_events")
        col.prop(animation, "do_not_inherit_for_player_graphs")
        if self.h4:
            col.prop(animation, "keep_raw_data_in_tag")
            col.prop(animation, "allow_ball_roll_on_foot")
            
            col.label(text="PCA")
            col.prop(animation, "pca_best_quality")
            row = col.row()
            row.enabled = not animation.pca_best_quality
            row.prop(animation, "pca_group_name")
        
        
    def draw_tools(self):
        nwo = self.scene_nwo
        self.draw_expandable_box(self.box.box(), nwo, "asset_shaders", "Materials")
        self.draw_expandable_box(self.box.box(), nwo, "light_tools", "Lighting")
        if utils.get_game() == 'halo1':
            self.draw_expandable_box(self.box.box(), nwo, "animation_tools")
        self.draw_expandable_box(self.box.box(), nwo, "scenario_tools", "Level Tools")
        self.draw_expandable_box(self.box.box(), nwo, "cache_tools", "Game and Cache Tools")
        self.box.operator('nwo.report_missing_sounds', icon='SOUND')

    def draw_light_tools(self, box, nwo):
        box.operator_context = 'INVOKE_DEFAULT'
        row = box.row(align=True)
        op = row.operator('nwo.halo_light_toggle', text='All to Halo Lights', icon_value=get_icon_id('light_cone'))
        op.toggle_on, op.scope = True, 'SCENE'
        op = row.operator('nwo.halo_light_toggle', text='All to Blender Lights', icon='OUTLINER_OB_LIGHT')
        op.toggle_on, op.scope = False, 'SCENE'
        row = box.row(align=True)
        row.operator('nwo.emissive_preview_toggle', text='Halo Emissives', icon='MATERIAL').halo = True
        row.operator('nwo.emissive_preview_toggle', text='Simple Emission', icon='LIGHT').halo = False
        row = box.row(align=True)
        row.operator('nwo.emissive_area_lights', text='Emission to Area Lights', icon='LIGHT_AREA')
        row.operator('nwo.emissive_area_lights', text='Restore Surface Emission', icon='LOOP_BACK').restore = True

    def draw_scenario_tools(self, box, nwo):
        row = box.row()
        col = row.column()
        col.operator('nwo.auto_seam', text='Auto-Seam', icon_value=get_icon_id('seam'))
        col.operator('nwo.lightmap_scenario', text='Lightmapper', icon='LIGHT_SUN')
        if utils.supports_game_feature('cubemap_farm'):
            col.operator('nwo.cubemap', text='Cubemap Farm', icon_value=get_icon_id("cubemap"))
        if utils.supports_game_feature('imposter_farm'):
            col.operator('nwo.instance_imposter_generate', text='Imposter Farm', icon_value=get_icon_id('imposter'))
            col.operator('nwo.object_imposter_generate', text='Object Imposter', icon_value=get_icon_id('imposter'))
        if utils.supports_game_feature('wetness'):
            col.operator('nwo.generate_wetness_data', text='Generate Wetness Data', icon='MOD_FLUIDSIM')
        col.operator('hwt.river_tool', text='River From Curve', icon='MOD_OCEAN')
        project = utils.get_project(self.scene_nwo.scene_project)
        # if project is not None and project.game == 'halo1':
        #     col.operator('nwo.export_halo1_decal_placements', icon='EXPORT')
        
    def draw_cache_tools(self, box, nwo):
        col = box.column()
        col.operator("nwo.cache_build", icon_value=get_icon_id("excession"))
        if utils.supports_game_feature('megalo'):
            col.operator("nwo.build_megalo_variants", text="Build Megalo Variants", icon='FILE_SCRIPT')
        col.operator("nwo.launch_mcc", icon_value=get_icon_id("tag_test"))
        if features.MANTINI_STANDALONE:
            col.operator("nwo.launch_mantini", icon='ARMATURE_DATA')
        if bpy.ops.nwo.open_mod_folder.poll():
            col.operator("nwo.open_mod_folder", icon='FILE_FOLDER')
        
    def draw_camera_sync(self, box: bpy.types.UILayout, nwo):
        from ...game import reach_remote
        game = utils.get_game()
        if (game in {'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'}
                or game == 'halo1' and reach_remote.sessions(utils.get_project_path())):
            from ...tools.haloscript import draw_camera_sync
            box.label(text='Uses the tool selected in N > HaloScript')
            draw_camera_sync(box, bpy.context)
            return
        col = box.column(align=True)
        row = col.row(align=True)
        row.operator("nwo.camera_sync", text="Write Viewport", icon='VIEW_CAMERA').mode = "WRITE_VIEWPORT"
        row.operator("nwo.camera_sync", text="Write Camera", icon='CAMERA_DATA').mode = "WRITE_CAMERA"
        row = col.row(align=True)
        row.operator("nwo.camera_sync", text="Read Viewport", icon='HIDE_OFF').mode = "READ_VIEWPORT"
        row.operator("nwo.camera_sync", text="Read Camera", icon='CAMERA_DATA').mode = "READ_CAMERA"
        col.operator("nwo.camera_sync", text="Update Game Debug Menu", icon='FILE_REFRESH').mode = "UPDATE_DEBUG_MENU"
        col.label(text="Run debug_menu_rebuild after writing")
        col.separator()
        if self.h4:
            col.operator("nwo.launch_sapien", text="Launch Sapien", icon_value=get_icon_id("sapien")).ignore_play = True
        else:
            col.operator("nwo.launch_tagtest", text="Launch Game", icon_value=get_icon_id("tag_test")).ignore_play = True
        
    def draw_rig_validation(self, box, nwo):
        row = box.row()
        col = row.column()
        col.use_property_split = True
        col.operator('nwo.validate_rig', text='Validate Rig', icon='ARMATURE_DATA')
        if nwo.multiple_root_bones:
            col.label(text='Multiple Root Bones', icon='ERROR')
        if nwo.armature_has_parent:
            col.label(text='Armature is parented', icon='ERROR')
        if nwo.armature_bad_transforms:
            col.label(text='Armature has bad transforms', icon='ERROR')
            col.operator('nwo.apply_armature_transforms', icon='SHADERFX')
        if nwo.invalid_root_bone:
            col.label(text='Root Bone has non-standard transforms', icon='QUESTION')
            col.operator('nwo.fix_root_bone', text='Fix Root Bone', icon='SHADERFX')
        # if nwo.needs_pose_bones:
        #     col.label(text='Rig not setup for pose overlay animations', icon='ERROR')
        #     col.operator('nwo.add_pose_bones', text='Fix for Pose Overlays', icon='SHADERFX')
        if nwo.pose_bones_bad_transforms:
            col.label(text='Pose bones have bad transforms', icon='ERROR')
            col.operator('nwo.fix_pose_bones', text='Fix Pose Bones', icon='SHADERFX')
        if nwo.too_many_bones:
            col.label(text='Rig exceeds the maxmimum number of bones', icon='ERROR')
        if nwo.bone_names_too_long:
            col.label(text='Rig has bone names that exceed 31 characters', icon='ERROR')
            
    def draw_animation_tools(self, box, nwo):
        self.draw_expandable_box(box.box(), nwo, "game_animation_copy_settings")
        
    def draw_game_animation_copy_settings(self, box, nwo):
        from ...tools.animation.play_game_animation import draw_animation_copy_settings
        draw_animation_copy_settings(box, self.context)

    def draw_asset_shaders(self, box, nwo):
        h4 = self.h4
        count, total = utils.get_halo_material_count()
        shader_type = "Material" if h4 else "Shader"
        # if total:
        row = box.row()
        col = row.column()
        col.use_property_split = True
        # col.separator()
        col.label(
            text=f"{count}/{total} {shader_type} tag paths found",
            icon='CHECKMARK' if total == count else 'ERROR'
        )
        row = col.row(align=True)
        col.operator("nwo.shader_finder", text=f"Find Missing {shader_type}s", icon_value=get_icon_id("material_finder"))
        col.operator("nwo.shader_farm", text=f"Batch Build {shader_type}s", icon_value=get_icon_id("material_exporter"))
        col.separator()
        col.operator("nwo.shader_to_nodes_bulk", text=f"Convert {shader_type}s to Blender Materials", icon='NODE_MATERIAL')
        col.operator('nwo.convert_material_game', text='Convert Existing Nodes to Project Game', icon='NODETREE').scope = 'SELECTED'
        if self.context.scene.get('foundry_material_conversion_batch_report'):
            col.operator('nwo.material_conversion_report', text='Last Conversion Report', icon='TEXT')
        col.operator("nwo.rebuild_foundry_mesh_previews", icon='FILE_REFRESH')
        if h4:
            col.operator("nwo.shader_to_material", text="Convert Shaders to Material Tags", icon_value=get_icon_id("material_exporter"))
        if utils.supports_game_feature('shader_templates'):
            col.operator("nwo.build_shader_templates", text="Generate Missing Shader Templates", icon='VIEWZOOM')
        col.separator()
        col.operator("nwo.stomp_materials", text=f"Remove Duplicate Materials", icon='X')
        col.operator("nwo.clear_shader_paths", text=f"Clear {shader_type} Paths", icon='X')
        col.separator()
        col.operator("nwo.append_foundry_materials", text="Append Special Materials", icon_value=get_icon_id("special_material"))
        col.operator("nwo.append_grid_materials", text="Append Grid Materials", icon_value=get_icon_id("grid_material"))
        if h4:
            col.separator()
            col.operator("nwo.open_matman", text="Open Material Tag Viewer", icon_value=utils.get_tag_editor_icon_id())

    def draw_help(self):
        from ...preferences import HALO_MODS_DISCORD
        from ...keymap import draw_shortcuts

        self.box.operator("extensions.userpref_show_for_update", text="Check for Update", icon_value=get_icon_id("foundry"))
        box_websites = self.box.box()
        box_websites.label(text="Foundry Guidance & Support")
        col = box_websites.column()
        col.operator("nwo.open_url", text="Documentation", icon='HELP').url = FOUNDRY_DOCS
        col.operator("nwo.open_url", text="Github", icon_value=get_icon_id("github")).url = FOUNDRY_GITHUB
        col.operator("nwo.open_url", text="Halo Mods Discord", icon_value=get_icon_id('discord')).url = HALO_MODS_DISCORD
        col.operator("nwo.open_url", text="Halo Mods Wiki", icon_value=get_icon_id("halo_mods")).url = "https://halomods.com"
        col.operator("nwo.open_url", text="The Reclaimers Library", icon_value=get_icon_id("c20_reclaimers")).url = "https://c20.reclaimers.net/"

        box_hotkeys = self.box.box()
        box_hotkeys.label(text="Keyboard Shortcuts")
        draw_shortcuts(box_hotkeys, self.context)

    def draw_settings(self):
        prefs = utils.get_prefs()
        context = self.context
        from ...preferences import draw_foundry_preferences

        draw_foundry_preferences(self.box, prefs, context, show_save_button=True, show_setup=False)


    def draw_table_menus(self, col, nwo, ob):
        if self.asset_type == 'polyart':
            row = col.row()
            row.enabled = not nwo.region_name_locked
            row.label(text="Region", icon_value=get_icon_id("collection_creator") if nwo.region_name_locked else 0)
            row.menu("NWO_MT_Regions", text=utils.true_region(nwo), icon_value=get_icon_id("region"))
            col.separator()
            return

        perm_name = "Permutation"
        region_name = "Region"
        is_mesh = utils.is_mesh(ob)
        is_seam = nwo.mesh_type == "_connected_geometry_mesh_type_seam" and utils.is_mesh(ob)
        manual_bsp_mesh_types = {
            "_connected_geometry_mesh_type_structure",
            "_connected_geometry_mesh_type_portal",
            "_connected_geometry_mesh_type_planar_fog_volume",
            "_connected_geometry_mesh_type_lightmap_region",
            "_connected_geometry_mesh_type_water_surface",
            "_connected_geometry_mesh_type_water_physics_volume",
            "_connected_geometry_mesh_type_boundary_surface",
            "_connected_geometry_mesh_type_seam",
            "_connected_geometry_mesh_type_weather_polyhedron",
        }
        auto_bsp = (
            utils.poll_ui(("scenario",))
            and self.scene_nwo.scenario_auto_bsp_by_origin
            and is_mesh
            and nwo.mesh_type not in manual_bsp_mesh_types
        )
        if utils.poll_ui(("scenario",)):
            perm_name = "Layer"
            if is_seam:
                region_name = "Frontfacing BSP"
            else:
                region_name = "BSP"
        elif utils.poll_ui(('model', 'multi_model')) and utils.is_mesh(ob):
            if ob.data.nwo.face_props and nwo.mesh_type in ('_connected_geometry_mesh_type_object_structure', '_connected_geometry_mesh_type_collision', '_connected_geometry_mesh_type_default'):
                for prop in ob.data.nwo.face_props:
                    if prop.type == 'region':
                        region_name += '*'
                        break

        project = utils.get_project(self.scene_nwo.scene_project)
        show_halo2_lod = (
            project is not None
            and project.game in {'halo1', 'halo2'}
            and utils.poll_ui(('model', 'multi_model'))
            and is_mesh
            and nwo.mesh_type == '_connected_geometry_mesh_type_default'
            and not is_seam
        )

        row = col.row()
        split = row.split()
        col1 = split.column()
        col2 = split.column()
        if is_seam and not nwo.seam_back_manual:
            col3 = split.column()
        elif show_halo2_lod:
            col3 = split.column()
        col1.enabled = not nwo.region_name_locked and not auto_bsp
        if is_seam and not nwo.seam_back_manual:
            col3.enabled = not nwo.permutation_name_locked
        else:
            col2.enabled = not nwo.permutation_name_locked
        col1.label(text=region_name, icon_value=get_icon_id("collection_creator") if nwo.region_name_locked else 0)
        if is_seam and not nwo.seam_back_manual:
            col2.label(text="Backfacing BSP", icon_value=get_icon_id("collection_creator") if nwo.permutation_name_locked else 0)
            col3.label(text=perm_name, icon_value=get_icon_id("collection_creator") if nwo.permutation_name_locked else 0)
        else:
            col2.label(text=perm_name, icon_value=get_icon_id("collection_creator") if nwo.permutation_name_locked else 0)
            if show_halo2_lod:
                col3.label(text="LOD")
        # if auto_bsp or nwo.region_name_locked or nwo.permutation_name_locked or region_name.endswith('*'):
        #     col.prop(self.scene_nwo, 'workflow_assignment_details_expanded', text='Assignment Details',
        #              icon='TRIA_DOWN' if self.scene_nwo.workflow_assignment_details_expanded else 'TRIA_RIGHT', emboss=False)
        #     if self.scene_nwo.workflow_assignment_details_expanded:
                # for kind, title, locked in (('region', region_name, nwo.region_name_locked), ('permutation', perm_name, nwo.permutation_name_locked)):
                #     if locked:
                #         owner = workflow.controlling_collection(ob, kind)
                #         workflow.draw_text(col, f"{title} inherited from {owner.name if owner else 'a collection'}: {locked}", self.context, 'LINKED')
                        # if owner:
                        #     col.operator('nwo.workflow_select_collection', text='Inspect Controlling Collection', icon='OUTLINER_COLLECTION').collection_name = owner.name
                # if region_name.endswith('*'):
                #     workflow.draw_text(col, "Some faces override this object's region. Inspect Mesh Properties.", self.context)
        if auto_bsp:
            col1.label(text="Auto", icon_value=get_icon_id("region"))
        else:
            col1.menu("NWO_MT_Regions", text=utils.true_region(nwo), icon_value=get_icon_id("region"))
        if is_seam and not nwo.seam_back_manual:
            backface_row = col2.row(align=True)
            if utils.true_region(nwo) == nwo.seam_back:
                backface_row.menu("NWO_MT_SeamBackface", text="", icon='ERROR')
            else:
                backface_row.menu("NWO_MT_SeamBackface", text=nwo.seam_back, icon_value=get_icon_id("region"))
            backface_row.operator("nwo.seam_backface_assign_closest", text="", icon="FILE_REFRESH")
            col3.menu("NWO_MT_Permutations", text=utils.true_permutation(nwo), icon_value=get_icon_id("permutation"))
        else:
            col2.menu("NWO_MT_Permutations", text=utils.true_permutation(nwo), icon_value=get_icon_id("permutation"))
            if show_halo2_lod:
                col3.prop(nwo, "mesh_lod", text="")
        col.separator()
        
        if is_seam:
            row = col.row()
            row.use_property_split = False
            row.prop(nwo, "seam_back_manual")

class NWO_OT_ToggleBoneCollectionSelection(bpy.types.Operator):
    bl_idname = "nwo.toggle_bone_collection_selection"
    bl_label = "Toggle Bone Collection Selection"
    bl_description = "Adds or removes the bones in this collection from the armature selection"
    bl_options = {"UNDO"}

    collection_name: bpy.props.StringProperty()

    @classmethod
    def poll(cls, context):
        return context.object is not None and context.object.type == 'ARMATURE'

    def execute(self, context):
        arm = context.object
        collections_all = getattr(arm.data, "collections_all", arm.data.collections)
        collection = collections_all.get(self.collection_name)
        if collection is None:
            self.report({'WARNING'}, f"Bone collection not found: {self.collection_name}")
            return {'CANCELLED'}

        bone_names = bone_collection_bone_names(collection)
        if not bone_names:
            self.report({'INFO'}, f"{self.collection_name} has no bones")
            return {'CANCELLED'}

        selected_names = selected_armature_bone_names(arm)
        select_bones = not bone_names.issubset(selected_names)
        if arm.mode == 'EDIT':
            for name in bone_names:
                bone = arm.data.edit_bones.get(name)
                if bone is None:
                    continue
                bone.select = select_bones
                bone.select_head = select_bones
                bone.select_tail = select_bones
        else:
            for name in bone_names:
                bone = arm.pose.bones.get(name)
                if bone is not None:
                    bone.select = select_bones

        context.view_layer.update()
        return {'FINISHED'}
            
class NWO_OT_PosePanelSet(bpy.types.Operator):
    bl_idname = 'nwo.pose_panel_set'
    bl_label = 'Switch Pose Controls Panel'
    bl_options = {'INTERNAL'}

    panel: bpy.props.EnumProperty(items=constants.POSE_CONTROL_PANEL_ITEMS, options={'SKIP_SAVE'})
    multi: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    pin: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        description = next(item[2] for item in constants.POSE_CONTROL_PANEL_ITEMS if item[0] == properties.panel)
        return description + '\n\nShift+Click to select multiple\nCtrl+Click to pin'

    def execute(self, context):
        state = context.scene.nwo
        active, pinned = set(state.rig_pose_active_panels), set(state.rig_pose_pinned_panels)
        if self.pin:
            if self.panel in pinned:
                pinned.remove(self.panel)
                active.discard(self.panel)
            else:
                pinned.add(self.panel)
                active.add(self.panel)
        elif self.multi and self.panel in active:
            active.remove(self.panel)
        else:
            active.add(self.panel)
        if not self.multi and not self.pin:
            active.intersection_update(pinned | {self.panel})
        state.rig_pose_active_panels, state.rig_pose_pinned_panels = active, pinned
        return {'FINISHED'}

    def invoke(self, context, event):
        self.multi, self.pin = event.shift, event.ctrl
        return self.execute(context)


class NWO_OT_PosePanelPin(bpy.types.Operator):
    bl_idname = 'nwo.pose_panel_pin'
    bl_label = 'Pin/Unpin Pose Controls Panel'
    bl_description = 'Keep this panel visible when selecting another panel'
    bl_options = {'INTERNAL'}

    panel: bpy.props.EnumProperty(items=constants.POSE_CONTROL_PANEL_ITEMS, options={'SKIP_SAVE'})

    def execute(self, context):
        state = context.scene.nwo
        state.rig_pose_pinned_panels = set(state.rig_pose_pinned_panels) ^ {self.panel}
        # The visible section may be the fallback for a different rig or mode.
        state.rig_pose_active_panels = set(state.rig_pose_active_panels) | {self.panel}
        return {'FINISHED'}


class NWO_OT_PosePanelExpand(bpy.types.Operator):
    bl_idname = 'nwo.pose_panel_expand'
    bl_label = 'Expand/Collapse Pose Controls Panel'
    bl_options = {'INTERNAL'}

    panel: bpy.props.EnumProperty(items=constants.POSE_CONTROL_PANEL_ITEMS, options={'SKIP_SAVE'})

    def execute(self, context):
        state = context.scene.nwo
        state.rig_pose_collapsed_panels = set(state.rig_pose_collapsed_panels) ^ {self.panel}
        return {'FINISHED'}


class NWO_PT_FoundryPoseControls(bpy.types.Panel):
    bl_label = "Pose Controls"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Foundry Pose Controls"

    draw_armature_pose_controls = NWO_FoundryPanelProps.draw_armature_pose_controls
    draw_bone_collections = NWO_FoundryPanelProps.draw_bone_collections

    @classmethod
    def poll(cls, context):
        arm = context.object
        return bool(
            context.scene is not None and hasattr(context.scene, 'nwo')
            and arm is not None and arm.type == 'ARMATURE'
            and (getattr(arm.data, 'collections_all', arm.data.collections)
                 or (context.mode in {'OBJECT', 'POSE'} and arm.pose.bones.get('CTRL_settings') is not None))
        )

    def draw_header_preset(self, context):
        self.layout.operator('nwo.open_foundry_window', text='', icon='WINDOW', emboss=False).panel = 'POSE_CONTROLS'

    def draw(self, context):
        self.context = context
        self.layout.label(text=context.object.name, icon='ARMATURE_DATA')
        self.draw_armature_pose_controls(self.layout, context.object)


class NWO_ShaderEditorMaterialPanel(bpy.types.Panel):
    bl_label = "Material Properties"
    bl_idname = "NWO_PT_ShaderEditorMaterialPanel"
    bl_space_type = "NODE_EDITOR"
    bl_region_type = "UI"
    bl_category = "Foundry"

    # Reuse only the material helpers from the main Foundry panel.
    draw_expandable_box = NWO_FoundryPanelProps.draw_expandable_box
    draw_material_properties = NWO_FoundryPanelProps.draw_material_properties
    draw_material_attributes = NWO_FoundryPanelProps.draw_material_attributes
    draw_face_material_properties = NWO_FoundryPanelProps.draw_face_material_properties
    draw_image_properties = NWO_FoundryPanelProps.draw_image_properties

    @classmethod
    def poll(cls, context):
        space = context.space_data
        return (
            startup.load_handler_complete
            and space
            and space.type == "NODE_EDITOR"
            and getattr(space, "tree_type", "") == "ShaderNodeTree"
            and utils.get_prefs().projects
            and utils.get_scene_props().scene_project
        )

    def draw(self, context):
        self.context = context
        self.h4 = utils.is_corinth(context)
        self.scene = context.scene
        self.scene_nwo = utils.get_scene_props()
        self.scene_nwo_export = utils.get_export_props()
        self.asset_type = self.scene_nwo.asset_type
        self.box = self.layout
        self.draw_material_properties()

class NWO_FoundryPanelPopover(bpy.types.Operator, NWO_FoundryPanelProps):
    bl_label = "Foundry"
    bl_idname = "nwo.show_foundry_panel"
    bl_description = "Loads the Foundry Panel at the position of the mouse cursor"
    
    def execute(self, context):
        return context.window_manager.invoke_popup(self, width=450)
    
class NWO_HotkeyDescription(bpy.types.Operator):
    bl_label = "Keyboard Shortcut Description"
    bl_idname = "nwo.describe_hotkey"
    bl_description = "Provides a description of this keyboard shortcut"

    hotkey : bpy.props.StringProperty()

    def execute(self, context):
        return {'FINISHED'}
    
    @classmethod
    def description(cls, context, properties) -> str:
        match properties.hotkey:
            case "apply_mesh_type":
                return "Opens a pie menu with a set of possible mesh types to apply to selected mesh objects. Applying a type through this menu will apply special materials if the type selected is not one that supports textures in game"
            case "apply_marker_type":
                return "Opens a pie menu with a set of possible marker types to apply to selected mesh and empty objects"
            case "halo_join":
                return "Joins two or more mesh objects and merges Halo Face Properties"
            case "move_to_halo_collection":
                return "Opens a dialog to specify a new halo collection to create, and then moves the selected objects into this collection"
            case "show_foundry_panel":
                return "Opens the Foundry Panel at the current mouse cursor position"
                

    @staticmethod
    def hotkey_info(self, context):
        layout = self.layout
        layout.label(text=NWO_HotkeyDescription.description(context, self.hotkey))

class NWO_OpenURL(bpy.types.Operator):
    bl_label = "Open URL"
    bl_idname = "nwo.open_url"
    bl_description = "Opens a URL"

    url : bpy.props.StringProperty()

    def execute(self, context):
        webbrowser.open_new_tab(self.url)
        return {'FINISHED'}
    
    @classmethod
    def description(cls, context, properties) -> str:
        from ...preferences import HALO_MODS_DISCORD, FOUNDRY_DISCORD_FORUM

        if properties.url == FOUNDRY_DOCS:
            return "Open Foundry guidance on HaloMods.com in a new tab"
        elif properties.url == HALO_MODS_DISCORD:
            return "Join the Halo Mods Discord to ask questions about Foundry"
        elif properties.url == FOUNDRY_GITHUB:
            return "Opens the github page for Foundry in a new tab"
        
class NWO_OT_FoundryTip(bpy.types.Operator):
    bl_idname = "nwo.show_tip"
    bl_label = ""
    bl_description = ""
    bl_options = {"UNDO"}
    
    tip: bpy.props.StringProperty({'HIDDEN'})

    def execute(self, context):
        # self.report({"INFO"}, self.tip)
        return {"FINISHED"}
    
    @classmethod
    def description(cls, context, properties) -> str:
        return properties.tip
    
def tip(ui: bpy.types.UILayout, label: str, desc: str):
    """Adds a button in the UI which displays the given text when pressed and hovered over. Requires the UI element to render the button in to be passed as the first argument"""
    ui.operator("nwo.show_tip", text=label, emboss=False).tip = desc
    
class NWO_OT_PanelUnpin(bpy.types.Operator):
    bl_idname = "nwo.panel_unpin"
    bl_label = "Pin/Unpin Panel"
    bl_options = set()

    panel_str : bpy.props.StringProperty()

    def execute(self, context):
        nwo = utils.get_scene_props()
        prop_pin = f"{self.panel_str}_pinned"
        setattr(nwo, prop_pin, not getattr(nwo, prop_pin))

        return {"FINISHED"}

class NWO_OT_PanelSet(bpy.types.Operator):
    """Toggles a Foundry panel on/off"""

    bl_idname = "nwo.panel_set"
    bl_label = ""
    bl_options = set()

    panel_str : bpy.props.StringProperty()
    keep_enabled : bpy.props.BoolProperty()
    pin : bpy.props.BoolProperty()

    def execute(self, context):
        nwo = utils.get_scene_props()
        prop = f"{self.panel_str}_active"
        prop_pin = f"{self.panel_str}_pinned"
        pinned = getattr(nwo, prop_pin)
        if self.pin and not pinned:
            setattr(nwo, prop_pin, True)
            setattr(nwo, prop, True)
        elif self.pin and pinned:
            setattr(nwo, prop_pin, False)
            setattr(nwo, prop, False)
        elif self.multi and getattr(nwo, prop):
            setattr(nwo, prop, False)
        else:
            setattr(nwo, prop, True)

        # toggle all others off
        if not self.keep_enabled:
            for p in PANELS_PROPS:
                p_name = f"{p}_active"
                if p_name != prop and not getattr(nwo, f"{p}_pinned"):
                    setattr(nwo, p_name, False)

        return {"FINISHED"}
    
    def invoke(self, context, event):
        self.keep_enabled = event.shift or event.ctrl
        self.pin = event.ctrl
        self.multi = event.shift
        return self.execute(context)
        
    
    @classmethod
    def description(cls, context, properties):
        name = properties.panel_str.title().replace("_", " ")
        descr = "Shift+Click to select multiple\nCtrl+Click to pin"
        full_descr = f'{name}\n\n{descr}'
        return full_descr


class NWO_OT_PanelExpand(bpy.types.Operator):
    """Expands or contracts Foundry panel on/off"""

    bl_idname = "nwo.panel_expand"
    bl_label = ""
    bl_options = set()
    bl_description = "Expand a panel"

    panel_str: bpy.props.StringProperty()

    def execute(self, context):
        nwo = utils.get_scene_props()
        prop = f"{self.panel_str}_expanded"
        setattr(nwo, prop, not getattr(nwo, prop))
        return {"FINISHED"}
    
    @classmethod
    def description(cls, context, properties):
        match properties.panel_str:
            # Main panel descriptions
            case "scene_properties":
                return "Settings for tweaking the coordinate system (forward direction and scale) of the Blender scene and how units are displayed. This also gives access to the Transform Scene Tool to transform the full scene to the desired coordinate system"
            case "asset_editor":
                return "Describes the type of asset you are building, as well as giving access to many tools and properties to edit the tags for this asset"
            case "sets_manager":
                return "Lets you manage the halo regions, permutations, and BSPs of your asset. This panel allows you to bulk assign objects to different sets as well as manage the Blender viewport visibility of sets and object types"
            case "object_properties":
                return "Allows you set the various Halo specific properties of the active object, and its underlying mesh (if it has one)"
            case "material_properties":
                return "Panel for viewing and setting the properties of the materials on the active object. This is also the place to generate tags from a specific blender material"
            case "animation_manager":
                return "Describes the full list of animations (actions) in this blend file. Use this to manage which animations should export and the properties of these animations. Clicking on an animation in the list will load it"
            case "tools":
                return "Contains a collection of miscellaneous tools to aid in asset development"
            case "help":
                return "Provides resources and links to help with asset creation. If you've installed Foundry as a remote repository you can check for updates here. If you've noticed any of Foundry's custom icons are not loading, you can refresh them here"
            case "settings":
                return "These are Foundry's preferences. You this to manage your different Halo projects (editing kits) and set various behaviors for the addon"
            
            # Asset editor descriptions
            case "rig_usages":
                return "A list of special bones that unique properties used by Halo's animation system. Any bones you set here will be added to the animation graph tag for you automatically whenever you export the asset. Leave all these fields blank to if you'd prefer to set the values in the tag yourself, or do not need them"

def blend_axis_name(name):
    blend_axis_name = "NAME_ERROR"
    blend_axis_function = "FUNCTION_ERROR"
    match name:
        case 'movement_angles':
            blend_axis_name = "Movement Angle"
            blend_axis_function = "get_move_angle"
        case 'movement_speed':
            blend_axis_name = "Movement Speed"
            blend_axis_function = "get_move_speed"
        case 'turn_rate':
            blend_axis_name = "Turn Rate"
            blend_axis_function = "get_turn_rate"
        case 'turn_angle':
            blend_axis_name = "Turn Angle"
            blend_axis_function = "get_turn_angle"
        case 'vertical':
            blend_axis_name = "Vertical"
            blend_axis_function = "get_destination_vertical"
        case 'horizontal':
            blend_axis_name = "Horizontal"
            blend_axis_function = "get_destination_forward"
        case "aim_pitch":
            blend_axis_name = "Aim Pitch"
            blend_axis_function = "get_aim_pitch"
        case "aim_yaw":
            blend_axis_name = "Aim Yaw"
            blend_axis_function = "get_aim_yaw"
        case "aim_yaw_from_start":
            blend_axis_name = "Aim Yaw From Start"
            blend_axis_function = "get_aim_yaw_from_start"
            
    return blend_axis_name, blend_axis_function

def draw_tag_path(ui, prop_group, prop_name, override_name=None, set_row_split=False, text=None, asset_tag_path=None):
    
    tag_row = ui.row(align=True)
    row = tag_row.row(align=True) if asset_tag_path else tag_row
    
    if set_row_split:
        row.use_property_split = True
    
    attr = getattr(prop_group, prop_name)
    
    origin = None
    if prop_name.startswith("template_") and prop_group == utils.get_scene_props():
        from ...tags.imported_templates import foreign_origin, source_root
        origin = foreign_origin(prop_group, prop_name, utils.get_game())
        row.operator("nwo.template_project", text="", icon="WORLD").key = prop_name
    if origin:
        root = source_root(origin)
        row.alert = not (root / origin["path"]).is_file()
        ui.label(text=f"Metadata from {root.parent.name} ({origin['game']}) {origin['path']}", icon="INFO")
    else:
        row.alert = prop_path_should_alert(attr)
    if text is None:
        row.prop(prop_group, prop_name, icon_value=get_icon_id("tags"))
    else:
        row.prop(prop_group, prop_name, text=text, icon_value=get_icon_id("tags"))
    
    if override_name is not None:
        prop_name = override_name
    
    row.operator("nwo.get_tags_list", icon="VIEWZOOM", text="").list_type = prop_name
    row.operator("nwo.tag_explore", text="", icon="FILE_FOLDER").prop = prop_name
    if attr.strip() and not row.alert and not origin:
        row.operator("nwo.open_foundation_tag", text="", icon_value=utils.get_tag_editor_icon_id()).tag_path = attr
    if asset_tag_path:
        tag_row.operator("nwo.open_foundation_tag", text="", icon_value=utils.get_tag_editor_icon_id()).tag_path = asset_tag_path

def prop_path_should_alert(value, data=False):
    if value.strip():
        return not utils.project_file_exists(value, data)
    
    return False
