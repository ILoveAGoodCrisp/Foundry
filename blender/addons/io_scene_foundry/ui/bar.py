import os
from pathlib import Path
import bpy

from ..constants import VALID_MESHES

from ..tools.halo_export import export_quick, export
from ..tools.game_launcher_options import EVENT_FILTER_GAMES, LEGACY_PRUNING_COMMANDS, LEGACY_SETTINGS

from ..tags.lightmapper_globals import LightmapperGlobalsTag

from .. import utils
from .. import icons
from ..icons import get_icon_id
from .. import startup
from . import workflow

import blf

def display_fading_text(text, position=(200, 200), size=50, fade_in_start=1, fade_in_end=100, display_start=51, fade_out_start=150, fade_out_end=249):
    def smooth_step(t):
        import math
        return 0.5 - 0.5 * math.cos(t * math.pi)

    def calculate_alpha(frame):
        if fade_in_start <= frame <= fade_in_end:
            return smooth_step((frame - fade_in_start) / (fade_in_end - fade_in_start))
        elif display_start <= frame < fade_out_start:
            return 1.0
        elif fade_out_start <= frame <= fade_out_end:
            return smooth_step(1.0 - (frame - fade_out_start) / (fade_out_end - fade_out_start))
        else:
            return 0.0

    def draw_callback():
        font_id = 0
        current_frame = bpy.context.scene.frame_current
        alpha = calculate_alpha(current_frame)
        text_color = (1.0, 1.0, 1.0, alpha)
        
        if current_frame > fade_out_end:
            bpy.types.SpaceView3D.draw_handler_remove(draw_callback_handle, 'WINDOW')
            return bpy.ops.screen.animation_cancel()
            

        blf.size(font_id, size)
        blf.position(font_id, position[0], position[1], 0)
        blf.color(font_id, *text_color)
        blf.draw(font_id, text)

        bpy.context.area.tag_redraw()

    if not hasattr(bpy.types.SpaceView3D, "draw_handler_custom"):
        draw_callback_handle = bpy.types.SpaceView3D.draw_handler_custom = bpy.types.SpaceView3D.draw_handler_add(draw_callback, (), 'WINDOW', 'POST_PIXEL')

    bpy.context.area.tag_redraw()
    bpy.ops.screen.animation_play()
    
class NWO_OT_StartFoundry(bpy.types.Operator):
    bl_idname = "nwo.launch_foundry"
    bl_label = "Initialize Foundry Scene"
    bl_description = "Initialize Foundry's scene defaults and open its panel"
    bl_options = {"UNDO"}
    
    @classmethod
    def poll(cls, context):
        return True
    
    def execute(self, context):
        startup.initialize_foundry(context)
        return {"FINISHED"}


class NWO_OT_RegisterSceneSets(bpy.types.Operator):
    bl_idname = 'nwo.register_scene_sets'
    bl_label = 'Register Imported Regions and Permutations'
    bl_description = 'Add missing region and permutation names from this scene without changing its objects'
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        collections = [context.scene.collection, *context.scene.collection.children_recursive]
        startup.add_imported_sets([*context.scene.objects, *collections])
        return {'FINISHED'}


class NWO_OT_UnlinkInstanceProxies(bpy.types.Operator):
    bl_idname = 'nwo.unlink_instance_proxies'
    bl_label = 'Unlink Instance Proxy Objects'
    bl_description = 'Unlink local proxy objects visible in this view layer from all collections; retain their datablocks'
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        proxies = [ob for ob in context.view_layer.objects if ob.nwo.proxy_type and ob.library is None]
        for ob in proxies:
            utils.unlink(ob)
        utils.get_scene_props().instance_proxy_running = False
        self.report({'INFO'}, f'Unlinked {len(proxies)} proxy objects')
        return {'FINISHED'}

class NWO_OT_ReloadIcons(bpy.types.Operator):
    bl_idname = "nwo.reload_icons"
    bl_label = "Reload Foundry Icons"
    bl_description = "Force reload of Foundry's custom icons"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        return True

    def execute(self, context):
        try:
            complete = icons.load_all_icons(force_reload=True)
            for window in context.window_manager.windows:
                screen = window.screen
                if not screen:
                    continue
                for area in screen.areas:
                    area.tag_redraw()
            if complete:
                self.report({"INFO"}, "Foundry icons reloaded")
            else:
                self.report({"WARNING"}, "Some Foundry icons could not load; retrying automatically")
            return {"FINISHED"}
        except Exception as ex:
            self.report({"WARNING"}, f"Could not reload Foundry icons: {ex}")
            return {"CANCELLED"}

class NWO_MT_ProjectChooserMenu(bpy.types.Menu):
    bl_label = "Choose Project"
    bl_idname = "NWO_MT_ProjectChooser"

    @classmethod
    def poll(self, context):
        return context.scene is not None

    def draw(self, context):
        layout = self.layout
        prefs = utils.get_prefs()
        projects = prefs.projects
        for p in projects:
            name = p.name
            icon_id = utils.project_icon(context, p)
            layout.operator("nwo.project_select", text=name, icon_value=icon_id).project_name = p.project_id

        if self.bl_idname == "NWO_MT_ProjectChooser":
            layout.operator("nwo.project_add", text="New Project", icon="ADD").set_scene_project = True

class NWO_MT_ProjectChooserMenuDisallowNew(NWO_MT_ProjectChooserMenu):
    bl_idname = "NWO_MT_ProjectChooserDisallowNew"

class NWO_OT_ProjectChooser(bpy.types.Operator):
    bl_label = "Select Project"
    bl_idname = "nwo.project_select"
    bl_description = "Select the project this asset is rooted under"
    bl_property = "project_name"
    bl_options = {'UNDO'}

    @classmethod
    def poll(self, context):
        prefs = utils.get_prefs()
        return prefs.projects

    project_name : bpy.props.StringProperty()

    def execute(self, context):
        nwo = utils.get_scene_props()
        project = utils.get_project(self.project_name, use_external=False)
        if project is None:
            self.report({'WARNING'}, 'Project configuration no longer exists')
            return {'CANCELLED'}
        utils.set_scene_project(nwo, project)
        return {'FINISHED'}
    
    def draw(self, context):
        self.layout.label('Select the editing kit and content folders for this asset')
    
class NWO_HaloLauncherExplorerSettings(bpy.types.Panel):
    bl_label = "Explorer Settings"
    bl_idname = "NWO_PT_HaloLauncherExplorerSettings"
    bl_space_type = "VIEW_3D"
    bl_region_type = "HEADER"

    def draw(self, context):
        layout = self.layout
        scene_nwo_halo_launcher = utils.get_launcher_props()

        layout.use_property_split = False
        flow = layout.grid_flow(
            row_major=True,
            columns=0,
            even_columns=True,
            even_rows=False,
            align=False,
        )

        col = flow.column()
        row = col.row()
        row.prop(scene_nwo_halo_launcher, "explorer_default", expand=True)


class NWO_HaloLauncherGameSettings(bpy.types.Panel):
    bl_label = "Game Settings"
    bl_idname = "NWO_PT_HaloLauncherGameSettings"
    bl_space_type = "VIEW_3D"
    bl_region_type = "HEADER"

    def draw(self, context):
        layout = self.layout
        scene_nwo_halo_launcher = utils.get_launcher_props()

        layout.use_property_split = False
        flow = layout.grid_flow(
            row_major=True,
            columns=0,
            even_columns=True,
            even_rows=False,
            align=False,
        )

        col = flow.column()
        row = col.row()
        row.prop(scene_nwo_halo_launcher, "game_default", expand=True)
        from .. import features
        if features.LIVE_VIEW:
            col.prop(scene_nwo_halo_launcher, 'live_view', toggle=True,
                     text='Live View' if features.REACH_SAPIEN_LIVE_VIEW else 'TagTest Live View')
        draw_game_launcher_settings(scene_nwo_halo_launcher, col)
        if features.LIVE_VIEW and scene_nwo_halo_launcher.live_view:
            from ..tools.game_view_launch import draw_launch_settings
            col.separator()
            draw_launch_settings(col, context, show_game_settings=False,show_host=False,show_camera=False)

def draw_game_launcher_settings(scene_nwo_halo_launcher, col, *, is_sapien=False):
    game = utils.project_game_for_mcc(bpy.context)
    if not is_sapien:
        prefs = utils.get_prefs()
        col.prop(prefs, 'mcc_profile_on_launch')
        if not prefs.mcc_profile_on_launch:
            from ..tools.tagtest_profiles import draw as draw_tagtest_profiles
            draw_tagtest_profiles(col, scene_nwo_halo_launcher)
    col.prop(scene_nwo_halo_launcher, 'run_in_background')
    col.prop(scene_nwo_halo_launcher, 'start_mouse_unlocked')
    if not is_sapien:
        col.prop(scene_nwo_halo_launcher, 'difficulty')
        row = col.row()
        row.enabled = scene_nwo_halo_launcher.game_default != 'main_menu'
        row.prop(scene_nwo_halo_launcher, 'coop_players')
    if game == 'HaloReach':
        col.prop(scene_nwo_halo_launcher, 'reach_font_scale')
    if game in LEGACY_SETTINGS:
        # Use the selected project, rather than the Reach/H4 engine split.
        if game == 'Halo1':
            col.prop(scene_nwo_halo_launcher, 'h1_tag_reload')
            if not is_sapien:
                col.prop(scene_nwo_halo_launcher, 'h1_fresh_save')
        if game in {'Halo1', 'Halo2', 'Halo3', 'Halo3ODST'}:
            col.prop(scene_nwo_halo_launcher, 'enable_haloscript')
        for prop in ("use_play", "insertion_point_index", "initial_zone_set",
                     "custom_functions", "show_debugging", "run_game_scripts", "forge"):
            if prop in LEGACY_SETTINGS[game]:
                col.prop(scene_nwo_halo_launcher, prop)
        return
    row = col.row()
    row.prop(scene_nwo_halo_launcher, "use_play")
    if game in {'Halo4', 'Halo2A'}:
        row = col.row()
        row.enabled = not scene_nwo_halo_launcher.use_play
        row.prop(scene_nwo_halo_launcher, 'player_grabs')
    if game in {'HaloReach', 'Halo4', 'Halo2A'}:
        col.prop(scene_nwo_halo_launcher, 'enable_haloscript')
    col.separator()
    col.prop(scene_nwo_halo_launcher, "insertion_point_index")
    col.prop(scene_nwo_halo_launcher, "initial_zone_set")
    if utils.is_corinth():
        col.prop(scene_nwo_halo_launcher, "initial_bsp")
    col.prop(scene_nwo_halo_launcher, "custom_functions")
    
    col.separator()
    col.prop(scene_nwo_halo_launcher, "show_debugging")
    if game in EVENT_FILTER_GAMES:
        col.prop(scene_nwo_halo_launcher, "filter_debug_events")
    col.separator()

    col.prop(scene_nwo_halo_launcher, "run_game_scripts")
    col.prop(scene_nwo_halo_launcher, "forge")
    row = col.row(align=True)
    row.prop(scene_nwo_halo_launcher, "megalo_variant")
    row.operator("nwo.select_megalo_variant", text="", icon='VIEWZOOM')
    if utils.is_corinth():
        col.prop(scene_nwo_halo_launcher, "enable_firefight")
        if scene_nwo_halo_launcher.enable_firefight:
            col.prop(scene_nwo_halo_launcher, "firefight_mission")
            
    col.separator()
    col.prop(scene_nwo_halo_launcher, "never_instance_imposter")
    col.prop(scene_nwo_halo_launcher, "never_object_imposter")

class NWO_HaloLauncherGamePruneSettings(bpy.types.Panel):
    bl_label = "Pruning"
    bl_idname = "NWO_PT_HaloLauncherGamePruneSettings"
    bl_space_type = "VIEW_3D"
    bl_parent_id = "NWO_PT_HaloLauncherGameSettings"
    bl_region_type = "HEADER"

    @classmethod
    def poll(cls, context):
        return game_launcher_has_pruning(context)

    def draw(self, context):
        layout = self.layout
        scene_nwo_halo_launcher = utils.get_launcher_props()

        layout.use_property_split = False
        flow = layout.grid_flow(
            row_major=True,
            columns=0,
            even_columns=True,
            even_rows=False,
            align=False,
        )

        col = flow.column()
        draw_game_launcher_pruning(scene_nwo_halo_launcher, col)
                
def game_launcher_has_pruning(context):
    game = utils.project_game_for_mcc(context)
    return game not in LEGACY_PRUNING_COMMANDS or bool(LEGACY_PRUNING_COMMANDS[game])


def draw_game_launcher_pruning(scene_nwo_halo_launcher, col):
    game = utils.project_game_for_mcc(bpy.context)
    if game in LEGACY_PRUNING_COMMANDS:
        for prop in LEGACY_PRUNING_COMMANDS[game]:
            if prop == "prune_scenario_for_environment_editing_keep_cinematics":
                if not scene_nwo_halo_launcher.prune_scenario_for_environment_editing:
                    continue
            col.prop(scene_nwo_halo_launcher, prop)
        return
    col.prop(scene_nwo_halo_launcher, "prune_globals")
    col.prop(scene_nwo_halo_launcher, "prune_globals_keep_playable")
    if utils.is_corinth():
        col.prop(scene_nwo_halo_launcher, "prune_globals_use_empty")
        col.prop(
            scene_nwo_halo_launcher,
            "prune_models_enable_alternate_render_models",
        )
        col.prop(
            scene_nwo_halo_launcher,
            "prune_scenario_keep_scriptable_objects",
        )
    col.prop(scene_nwo_halo_launcher, "prune_scenario_all_lightmaps")
    col.prop(scene_nwo_halo_launcher, "prune_all_materials_use_gray_shader")
    if utils.is_corinth():
        col.prop(
            scene_nwo_halo_launcher,
            "prune_all_materials_use_default_textures",
        )
        col.prop(
            scene_nwo_halo_launcher,
            "prune_all_materials_use_default_textures_fx_textures",
        )
    col.prop(scene_nwo_halo_launcher, "prune_all_material_effects")
    col.prop(scene_nwo_halo_launcher, "prune_all_dialog_sounds")
    col.prop(scene_nwo_halo_launcher, "prune_all_error_geometry")
    if utils.is_corinth():
        col.prop(scene_nwo_halo_launcher, "prune_facial_animations")
        col.prop(scene_nwo_halo_launcher, "prune_first_person_animations")
        col.prop(scene_nwo_halo_launcher, "prune_low_quality_animations")
        col.prop(scene_nwo_halo_launcher, "prune_use_imposters")
        col.prop(scene_nwo_halo_launcher, "prune_cinematic_effects")
    else:
        col.prop(scene_nwo_halo_launcher, "prune_scenario_force_solo_mode")
        col.prop(
            scene_nwo_halo_launcher,
            "prune_scenario_force_single_bsp_zone_set",
        )
        col.prop(
            scene_nwo_halo_launcher,
            "prune_scenario_force_single_bsp_zones",
        )
        col.prop(scene_nwo_halo_launcher, "prune_keep_scripts")
    col.prop(scene_nwo_halo_launcher, "prune_scenario_for_environment_editing")
    if scene_nwo_halo_launcher.prune_scenario_for_environment_editing:
        col.prop(
            scene_nwo_halo_launcher,
            "prune_scenario_for_environment_editing_keep_cinematics",
        )
        col.prop(
            scene_nwo_halo_launcher,
            "prune_scenario_for_environment_editing_keep_scenery",
        )
        if utils.is_corinth():
            col.prop(
                scene_nwo_halo_launcher,
                "prune_scenario_for_environment_editing_keep_decals",
            )
            col.prop(
                scene_nwo_halo_launcher,
                "prune_scenario_for_environment_editing_keep_crates",
            )
            col.prop(
                scene_nwo_halo_launcher,
                "prune_scenario_for_environment_editing_keep_creatures",
            )
            col.prop(
                scene_nwo_halo_launcher,
                "prune_scenario_for_environment_editing_keep_pathfinding",
            )
            col.prop(
                scene_nwo_halo_launcher,
                "prune_scenario_for_environment_editing_keep_new_decorator_block",
            )
        else:
            col.prop(
                scene_nwo_halo_launcher,
                "prune_scenario_for_environment_finishing",
            )


class NWO_HaloLauncherFoundationSettings(bpy.types.Panel):
    bl_label = "Tag Editor Settings"
    bl_idname = "NWO_PT_HaloLauncherFoundationSettings"
    bl_space_type = "VIEW_3D"
    bl_region_type = "HEADER"

    # @classmethod
    # def poll(cls, context):
    #     return valid_nwo_asset(context)

    def draw(self, context):
        layout = self.layout
        scene_nwo = utils.get_scene_props()
        scene_nwo_halo_launcher = utils.get_launcher_props()

        layout.use_property_split = False
        flow = layout.grid_flow(
            row_major=True,
            columns=0,
            even_columns=True,
            even_rows=False,
            align=False,
        )

        col = flow.column()
        row = col.row()
        row.prop(scene_nwo_halo_launcher, "foundation_default", expand=True)
        col = layout.column(heading="Open")
        if scene_nwo_halo_launcher.foundation_default == "asset":
            if utils.project_game_for_mcc(context) == "Halo1":
                from ..tools.halo_launcher import halo1_tag_editor_options
                asset_type = utils.nwo_asset_type()
                for prop, label, _extension in halo1_tag_editor_options(asset_type, scene_nwo):
                    col.prop(scene_nwo_halo_launcher, prop, text=label)
                if asset_type == "scenario" and scene_nwo_halo_launcher.open_scenario_structure_bsp:
                    col.prop(scene_nwo_halo_launcher, "bsp_name")
                elif asset_type == "camera_track_set" and scene_nwo_halo_launcher.camera_track_name:
                    col.use_property_split = True
                    col.prop(scene_nwo_halo_launcher, "camera_track_name", text="Track")
                return
            if utils.nwo_asset_type() == "model":
                col.prop(scene_nwo_halo_launcher, "open_model")
                col.prop(scene_nwo_halo_launcher, "open_render_model")
                col.prop(scene_nwo_halo_launcher, "open_collision_model")
                col.prop(scene_nwo_halo_launcher, "open_physics_model")
                if len(bpy.data.actions) > 0:
                    col.prop(scene_nwo_halo_launcher, "open_model_animation_graph")
                    if not utils.uses_legacy_export():
                        col.prop(scene_nwo_halo_launcher, "open_frame_event_list")
                col.separator()
                if scene_nwo.output_biped:
                    col.prop(scene_nwo_halo_launcher, "open_biped")
                if scene_nwo.output_crate:
                    col.prop(scene_nwo_halo_launcher, "open_crate")
                if scene_nwo.output_creature:
                    col.prop(scene_nwo_halo_launcher, "open_creature")
                if scene_nwo.output_device_control:
                    col.prop(scene_nwo_halo_launcher, "open_device_control")
                if scene_nwo.output_device_dispenser:
                    col.prop(scene_nwo_halo_launcher, "open_device_dispenser")
                if scene_nwo.output_device_machine:
                    col.prop(scene_nwo_halo_launcher, "open_device_machine")
                if scene_nwo.output_device_terminal:
                    col.prop(scene_nwo_halo_launcher, "open_device_terminal")
                if scene_nwo.output_effect_scenery:
                    col.prop(scene_nwo_halo_launcher, "open_effect_scenery")
                if scene_nwo.output_equipment:
                    col.prop(scene_nwo_halo_launcher, "open_equipment")
                if scene_nwo.output_giant:
                    col.prop(scene_nwo_halo_launcher, "open_giant")
                if scene_nwo.output_scenery:
                    col.prop(scene_nwo_halo_launcher, "open_scenery")
                if scene_nwo.output_vehicle:
                    col.prop(scene_nwo_halo_launcher, "open_vehicle")
                if scene_nwo.output_weapon:
                    col.prop(scene_nwo_halo_launcher, "open_weapon")
            elif utils.nwo_asset_type() == "scenario":
                col.prop(scene_nwo_halo_launcher, "open_scenario")
                col.prop(scene_nwo_halo_launcher, "open_scenario_structure_bsp")
                if utils.get_game() == 'halo2':
                    col.prop(scene_nwo_halo_launcher, "open_scenario_structure_lightmap")
                else:
                    col.prop(scene_nwo_halo_launcher, "open_scenario_lightmap_bsp_data")
                    col.prop(scene_nwo_halo_launcher, "open_scenario_structure_lighting_info")
                if any(
                    [
                        scene_nwo_halo_launcher.open_scenario_structure_bsp,
                        scene_nwo_halo_launcher.open_scenario_lightmap_bsp_data,
                        scene_nwo_halo_launcher.open_scenario_structure_lighting_info,
                    ]
                ):
                    col.prop(scene_nwo_halo_launcher, "bsp_name")
            elif utils.nwo_asset_type() == "sky":
                col.prop(scene_nwo_halo_launcher, "open_model")
                col.prop(scene_nwo_halo_launcher, "open_render_model")
                col.prop(scene_nwo_halo_launcher, "open_scenery")
            elif utils.nwo_asset_type() == "decorator_set":
                col.prop(scene_nwo_halo_launcher, "open_decorator_set")
            elif utils.nwo_asset_type() == "particle_model":
                col.prop(scene_nwo_halo_launcher, "open_particle_model")
            elif utils.nwo_asset_type() == "prefab":
                if utils.is_corinth():
                    col.prop(scene_nwo_halo_launcher, "open_prefab")
                col.prop(scene_nwo_halo_launcher, "open_scenario_structure_bsp")
                if utils.is_corinth():
                    col.prop(scene_nwo_halo_launcher, "open_scenario_structure_lighting_info")
            elif utils.nwo_asset_type() == "animation":
                col.prop(scene_nwo_halo_launcher, "open_model_animation_graph")
                if not utils.uses_legacy_export():
                    col.prop(scene_nwo_halo_launcher, "open_frame_event_list")
            elif utils.nwo_asset_type() == "camera_track_set" and scene_nwo_halo_launcher.camera_track_name:
                col.use_property_split = True
                col.prop(scene_nwo_halo_launcher, "camera_track_name", text='Track')
                
class NWO_HaloExportSettings(bpy.types.Panel):
    bl_label = "Quick Export Settings"
    bl_idname = "NWO_PT_HaloExportSettings"
    bl_space_type = "VIEW_3D"
    bl_region_type = "HEADER"
    bl_ui_units_x = 18

    def draw(self, context):
        layout = self.layout
        scene_nwo = utils.get_scene_props()
        scene_nwo_export = utils.get_export_props()
        h4 = utils.is_corinth(context)
        asset_type = scene_nwo.asset_type
        project = utils.get_project(scene_nwo.scene_project)
        halo1 = bool(project and project.game == 'halo1')
        layout.use_property_split = False
        flow = layout.grid_flow(
            row_major=True,
            columns=0,
            even_columns=True,
            even_rows=False,
            align=False,
        )
        col = flow.column()
        workflow.draw_export_controls(
            col, scene_nwo, scene_nwo_export, context,
            show_scope=not NWO_HaloExportSettingsScope.poll(context),
        )
        if asset_type in {'cinematic', 'model', 'animation'}:
            col.prop(scene_nwo_export, "faster_animation_export")
        col.separator()
        col = flow.column()
        col.use_property_split = False
        if not scene_nwo.is_child_asset or asset_type == 'cinematic' or asset_type == 'single_animation':
            col.prop(scene_nwo_export, "export_mode", text="")
            col.prop(scene_nwo_export, "event_level", text="")
        if asset_type == 'camera_track_set':
            return
        draw_halo1_model_type(col, scene_nwo, scene_nwo_export,
                             project.game if project else None)
        if utils.uses_legacy_export(scene_nwo.scene_project) and not halo1:
            col.prop(scene_nwo_export, "legacy_generate_checksum")
            if not scene_nwo_export.legacy_generate_checksum:
                col.prop(scene_nwo_export, "legacy_file_checksum")
        scenario = asset_type == "scenario"
        render = utils.poll_ui(("model", "sky"))
        if asset_type in {'model', 'sky'} and project and project.game in {'reach', 'halo4', 'halo2a'}:
            col.prop(scene_nwo_export, "generate_imposter")
        scenario_lightmap = (h4 and render) or scenario
        if (render and not halo1) or scenario:
            if scenario:
                lighting_name = "Light Scenario"
            elif scenario_lightmap:
                lighting_name = "Light Model"
            else:
                lighting_name = "Light Model (PRT)"
            
            if scenario_lightmap and utils.supports_game_feature('lighting_info'):
                col.prop(scene_nwo_export, "update_lighting_info")
            col.prop(scene_nwo_export, "lightmap_structure", text=lighting_name)
            if scene_nwo_export.lightmap_structure and scenario_lightmap:
                if asset_type == "scenario":
                    draw_lightmap_settings(col, scene_nwo_export)


def draw_halo1_model_type(layout, scene, export, game):
    if (game == 'halo1' and utils.get_prefs().halo1_use_invader
            and scene.asset_type in {'model', 'sky', 'multi_model', 'animation', 'single_animation'}):
        layout.prop(export, 'halo1_model_type', expand=True)


def draw_halo1_lightmap_settings(layout, export):
    layout.prop(export, "lightmap_quality_h1")
    layout.prop(export, "lightmap_stop_threshold_h1")
    layout.prop(export, "lightmap_noassert_h1")


def draw_lightmap_settings(layout, settings, *, bsp_settings=None, region_settings=None):
    game = utils.get_game(use_external=False)
    corinth = utils.is_corinth()
    if game == 'halo1':
        draw_halo1_lightmap_settings(layout, settings)
    else:
        layout.prop(settings, "lightmap_quality_h4" if corinth else "lightmap_quality")
    if region_settings is not None:
        if utils.supports_game_feature('lightmap_tag_regions'):
            layout.prop(region_settings, "lightmap_region")
    elif utils.supports_game_feature('lightmap_region') and (
            not corinth or settings.lightmap_quality_h4 in {'__custom__', '__asset__'}):
        layout.prop(settings, "lightmap_region")
    bsp_settings = settings if bsp_settings is None else bsp_settings
    layout.prop(bsp_settings, "lightmap_all_bsps")
    if not bsp_settings.lightmap_all_bsps:
        layout.prop(bsp_settings, "lightmap_specific_bsp")
    if not corinth and game != 'halo1':
        layout.prop(settings, "lightmap_threads")


class NWO_HaloExportSettingsScope(bpy.types.Panel):
    bl_label = "Scope"
    bl_idname = "NWO_PT_HaloExportSettingsScope"
    bl_space_type = "VIEW_3D"
    bl_parent_id = "NWO_PT_HaloExportSettings"
    bl_region_type = "HEADER"

    @classmethod
    def poll(self, context):
        return utils.poll_ui(('model', 'scenario', 'prefab', 'animation', 'cinematic', 'multi_model', 'multi_prefab', 'camera_track_set'))

    def draw_header_preset(self, context):
        nwo = utils.get_scene_props()
        row = self.layout.row()
        row.alignment = 'RIGHT'
        row.prop(nwo, 'workflow_export_scope_expanded', text='Export Scope',
                 icon='TRIA_DOWN' if nwo.workflow_export_scope_expanded else 'TRIA_RIGHT', emboss=False)

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        scene_nwo_export = utils.get_export_props()
        scene_nwo = utils.get_scene_props()
        workflow.draw_export_scope_details(layout, scene_nwo, scene_nwo_export, context)
        if scene_nwo.asset_type == 'camera_track_set':
            layout.prop(scene_nwo_export, "camera_track_scope", expand=True)
            return
        from ..tools.asset_types import is_camera_animation_graph
        if is_camera_animation_graph(scene_nwo):
            layout.prop(scene_nwo_export, "export_animations", expand=True)
            return
        project = utils.get_project(scene_nwo.scene_project)
        game = project.game if project else 'reach'

        layout.use_property_split = False
        flow = layout.grid_flow(
            row_major=True,
            columns=2,
            even_columns=True,
            even_rows=False,
            align=False,
        )
        if scene_nwo.asset_type in {"model", 'multi_mopdel'}:
            flow.prop(scene_nwo_export, "export_render", text="Render", icon_value=get_icon_id("render"))
            flow.prop(scene_nwo_export, "export_collision", text="Collision", icon_value=get_icon_id("collider"))
            flow.prop(scene_nwo_export, "export_physics", text="Physics", icon_value=get_icon_id("physics"))
            flow.prop(scene_nwo_export, "export_markers", icon_value=get_icon_id("marker"))
            flow.prop(scene_nwo_export, "export_skeleton", icon='OUTLINER_OB_ARMATURE')
        elif scene_nwo.asset_type == "animation":
            flow.prop(scene_nwo_export, "export_skeleton", icon='OUTLINER_OB_ARMATURE')
        elif scene_nwo.asset_type == "scenario" and game not in {'halo1', 'halo2'}:
            flow.prop(scene_nwo_export, "export_structure", icon_value=get_icon_id("render"))
            flow.prop(scene_nwo_export, "export_design", text="Design", icon_value=get_icon_id("soft_ceiling"))


        col = layout.column()
        col.use_property_split = False
        if scene_nwo.asset_type == "scenario":
            col.separator()
            col.prop(scene_nwo_export, "lightmap_all_bsps")
            if not scene_nwo_export.lightmap_all_bsps:
                col.prop(scene_nwo_export, "lightmap_specific_bsp")
            col.separator()
        if scene_nwo.asset_type == 'model' or (
            scene_nwo.asset_type in {'scenario', 'prefab'}
            and not utils.uses_legacy_export(scene_nwo.scene_project)
        ):
            col.separator()
            is_layer = scene_nwo.asset_type in {'scenario', 'prefab'}
            if not scene_nwo_export.export_all_permutations:
                col.prop(scene_nwo_export, "export_specific_perm", text="Specific Layer" if is_layer else "Specific Permutation")
            col.prop(scene_nwo_export, "export_all_permutations", text="All Layers" if is_layer else "All Permutations")
        if scene_nwo.asset_type in {'animation', 'model'}:
            col.separator()
            col.prop(scene_nwo_export, "export_animations", expand=True)
        if scene_nwo.asset_type == 'cinematic':
            col.prop(scene_nwo_export, "cinematic_scope", expand=True)
            col.separator()
            col.prop(scene_nwo_export, "current_scene_only")
            if scene_nwo_export.current_scene_only:
                col.prop(scene_nwo_export, "current_shot_only")
                col.prop(scene_nwo_export, "selected_cinematic_objects_only")
                
        if scene_nwo.asset_type in {'multi_model', 'multi_prefab'}:
            col.separator()
            col.prop(scene_nwo_export, "active_collections_only")


class NWO_HaloExportSettingsFlags(bpy.types.Panel):
    bl_label = "Tool Compilation Options"
    bl_idname = "NWO_PT_HaloExportSettingsFlags"
    bl_space_type = "VIEW_3D"
    bl_parent_id = "NWO_PT_HaloExportSettings"
    bl_region_type = "HEADER"

    @classmethod
    def poll(self, context):
        from ..tools.asset_types import is_camera_animation_graph
        scene_nwo = utils.get_scene_props()
        if is_camera_animation_graph(scene_nwo):
            return False
        project = utils.get_project(scene_nwo.scene_project)
        game = project.game if project else 'reach'
        if game == 'halo1':
            return utils.poll_ui(('model', 'scenario', 'sky', 'animation'))
        if game in {'halo2', 'halo3', 'halo3odst'}:
            return utils.poll_ui(('model', 'multi_model', 'scenario', 'animation'))
        return utils.poll_ui(('model', 'scenario', 'prefab', 'sky', 'particle_model', 'decorator_set', 'animation', 'multi_model', 'multi_prefab'))

    def draw(self, context):
        layout = self.layout
        scene_nwo = utils.get_scene_props()
        scene_nwo_export = utils.get_export_props()
        h4 = utils.is_corinth(context)
        scenario = scene_nwo.asset_type == "scenario"
        prefab = scene_nwo.asset_type in {"prefab", "multi_prefab"}
        model = scene_nwo.asset_type in {"model", "multi_model"}
        actual_model = scene_nwo.asset_type == 'model'
        animation = scene_nwo.asset_type == "animation"
        game = utils.get_game(scene_nwo.scene_project)
        scenario_wrl = scenario and utils.supports_game_feature('scenario_wrl', game)

        layout.use_property_split = False
        flow = layout.grid_flow(
            row_major=True,
            columns=0,
            even_columns=True,
            even_rows=False,
            align=False,
        )
        col = flow.column()
        if actual_model or animation:
            col.prop(scene_nwo_export, "disable_automatic_suspension_computation")
        if model and game != 'halo1':
            col.prop(scene_nwo_export, "auto_precise")
        if utils.uses_legacy_export(scene_nwo.scene_project):
            if game == 'halo1':
                col.prop(scene_nwo_export, "legacy_maya_order")
                col.prop(scene_nwo_export, "legacy_generate_checksum")
                if not scene_nwo_export.legacy_generate_checksum:
                    col.prop(scene_nwo_export, "legacy_file_checksum")
                if scenario:
                    col.prop(scene_nwo_export, "halo1_fix_phantom_bsp")
            if scenario:
                if scenario_wrl:
                    col.prop(scene_nwo_export, "import_wrl")
                col.prop(scene_nwo_export, "preserve_non_asset_bsps")
                if game in {'halo1', 'halo2'}:
                    return
                col.prop(scene_nwo_export, "create_debug_zone_set")
                col.prop(scene_nwo_export, "allow_proxy_decals")
            return
        if scenario or prefab:
            col.prop(scene_nwo_export, "force_imposter_policy_never")
            if scenario:
                col.prop(scene_nwo_export, "create_debug_zone_set")
                if not h4:
                    col.prop(scene_nwo_export, "preserve_non_asset_bsps")
                if h4:
                    col.prop(scene_nwo_export, "relink_lighting")
                else:
                    col.prop(scene_nwo_export, "allow_proxy_decals")
        if (actual_model or animation) and h4:
            col.prop(scene_nwo_export, "debug_composites")
        col.prop(scene_nwo_export, "import_force", text="Force full export")
        if h4:
            if scenario or prefab:
                if scenario:
                    col.prop(
                        scene_nwo_export,
                        "import_seam_debug",
                        text="Show more seam debugging info",
                    )
                    col.prop(
                        scene_nwo_export,
                        "import_skip_instances",
                        text="Skip importing instances",
                    )
                col.prop(
                    scene_nwo_export,
                    "import_meta_only",
                    text="Only import structure_meta tag",
                )
                col.prop(
                    scene_nwo_export,
                    "import_lighting",
                    text="Only reimport lighting information",
                )
                col.prop(
                    scene_nwo_export,
                    "import_disable_hulls",
                    text="Skip instance convex hull decomp",
                )
                col.prop(
                    scene_nwo_export,
                    "import_disable_collision",
                    text="Don't generate complex collision",
                )
            else:
                col.prop(
                    scene_nwo_export, "import_no_pca", text="Skip PCA calculations"
                )
                col.prop(
                    scene_nwo_export,
                    "import_force_animations",
                    text="Force import error animations",
                )
        else:
            # col.prop(scene_nwo_export, "import_verbose", text="Verbose Output")
            col.prop(
                scene_nwo_export,
                "import_suppress_errors",
                text="Don't write errors to VRML",
            )
            if scenario_wrl:
                row = col.row()
                row.enabled = not scene_nwo_export.import_suppress_errors
                row.prop(scene_nwo_export, "import_wrl")
            if scenario:
                col.prop(
                    scene_nwo_export,
                    "import_seam_debug",
                    text="Show more seam debugging info",
                )
                col.prop(
                    scene_nwo_export,
                    "import_skip_instances",
                    text="Skip importing instances",
                )
            # else:
            #     col.prop(scene_nwo_export, "import_draft", text="Skip PRT generation")
                
class NWO_HaloExportCoordinateSystem(bpy.types.Panel):
    bl_label = "Scene Convention"
    bl_idname = "NWO_PT_HaloExportCoordinateSystem"
    bl_space_type = "VIEW_3D"
    bl_parent_id = "NWO_PT_HaloExportSettings"
    bl_region_type = "HEADER"
    
    def draw(self, context):
        layout = self.layout
        scene_nwo = utils.get_scene_props()
        scene_nwo_export = utils.get_export_props()
        layout.use_property_split = False
        flow = layout.grid_flow(
            row_major=True,
            columns=0,
            even_columns=True,
            even_rows=False,
            align=False,
        )
        col = flow.column()
        col.prop(scene_nwo, 'scale', text='Scale')
        col.prop(scene_nwo, "forward_direction", text="Forward")
        col.prop(scene_nwo_export, "granny_mirror")
        col.prop(scene_nwo, "export_visible_only")
        col.prop(scene_nwo, "export_selected_only")
                
class NWO_HaloExportGranny(bpy.types.Panel):
    bl_label = "GR2 Debug Settings"
    bl_idname = "NWO_PT_HaloExportGranny"
    bl_space_type = "VIEW_3D"
    bl_parent_id = "NWO_PT_HaloExportSettings"
    bl_region_type = "HEADER"

    @classmethod
    def poll(self, context):
        return utils.has_gr2_viewer()

    def draw(self, context):
        layout = self.layout
        scene_nwo_export = utils.get_export_props()
        layout.use_property_split = False
        flow = layout.grid_flow(
            row_major=True,
            columns=0,
            even_columns=True,
            even_rows=False,
            align=False,
        )
        col = flow.column()
        col.prop(scene_nwo_export, 'granny_open')
        col.prop(scene_nwo_export, 'granny_textures')
        if utils.poll_ui(('animation',)):
            col.prop(scene_nwo_export, 'granny_animations_mesh')
        
class NWO_HaloExportTriangulation(bpy.types.Panel):
    bl_label = "Triangulation"
    bl_idname = "NWO_PT_HaloExportTriangulation"
    bl_space_type = "VIEW_3D"
    bl_parent_id = "NWO_PT_HaloExportSettings"
    bl_region_type = "HEADER"

    @classmethod
    def poll(self, context):
        return utils.poll_ui(('model', 'scenario', 'prefab', 'sky', 'particle_model', 'decorator_set', 'animation', 'multi_model', 'multi_prefab'))

    def draw(self, context):
        layout = self.layout
        scene_nwo_export = utils.get_export_props()
        layout.use_property_split = False
        flow = layout.grid_flow(
            row_major=True,
            columns=0,
            even_columns=True,
            even_rows=False,
            align=False,
        )
        col = flow.column()
        col.prop(scene_nwo_export, 'triangulate_quad_method', text="Quad Method")
        col.prop(scene_nwo_export, 'triangulate_ngon_method', text="N-gon Method")
        if utils.nwo_asset_type() == 'scenario' and utils.get_game() == 'halo1':
            col.prop(scene_nwo_export, 'halo1_instance_cut_mode')


class NWO_HaloExport(bpy.types.Operator):
    bl_idname = "nwo.export_quick"
    bl_label = "Quick Export"
    bl_description = "Exports the current Halo asset and creates tags"

    @classmethod
    def poll(cls, context):
        return utils.current_project_valid()

    def execute(self, context):
        scene_nwo_export = utils.get_export_props()
        if scene_nwo_export.export_quick and (utils.valid_nwo_asset(context) or utils.nwo_asset_type() == 'single_animation'):
            return bpy.ops.nwo.export_scene()
        else:
            return bpy.ops.nwo.export_scene("INVOKE_DEFAULT")


class NWO_HaloExportPropertiesGroup(bpy.types.PropertyGroup):
    
    faster_animation_export: bpy.props.BoolProperty(
        name="Faster Animation Export",
        description="Drastically speeds up process of animation sampling by muting armature deform modifiers during export.\nIf you require armature modifiers to be active (such as using constraints for animation which rely on mesh vertex groups), disable this option",
        default=True,
        options=set(),
    )
    
    cinematic_scope: bpy.props.EnumProperty(
        name="Cinematic Scope",
        description="Whether to export object animation or camera animation, or both",
        items=[
            ('BOTH', "Shot Data & Object Animation", ""),
            ('CAMERA', "Shot Data Only", ""),
            ('OBJECT', "Object Animation Only", ""),
        ],
        options=set(),
    )
    
    selected_cinematic_objects_only: bpy.props.BoolProperty(
        name="Selected Actors Only",
        description="Exports only the armature objects which are currently selected",
        options=set(),
    )
    
    current_scene_only: bpy.props.BoolProperty(
        name="Current Scene Only",
        description="Only exports the currently active cinematic scene",
        options=set(),
    )
    
    current_shot_only: bpy.props.BoolProperty(
        name="Current Shot Only",
        description="Only exports object animation for the current shot",
        options=set(),
    )
    
    active_collections_only: bpy.props.BoolProperty(
        name="Active Collections Only",
        description="Exports only active collections (defined by collections containing selected objects)",
        options=set(),
    )
    
    force_imposter_policy_never: bpy.props.BoolProperty(
        name="Disable Instance Imposters",
        description="Exports all instanced geometry with their imposter policy set to 'Never'. This will also clear all imposter definition tags for exported BSPs",
        options=set(),
    )
    
    event_level: bpy.props.EnumProperty(
        name="Event Level",
        description="Describes the level of error/warning event reporting to be output during exports. ",
        options=set(),
        default='DEFAULT',
        items=[
            ("DEFAULT", "Default Events", "Shows most events, but culls out unnecessary warnings"),
            ("LOG", "Log Events", "Errors & warnings are logged to a separate file instead of being shown in the Blender output. This file will be opened once Tool has finished executing if any warnings or errors were reported"),
            ("VERBOSE", "Verbose Events", ""),
            ("STATUS", "Status Events", ""),
            ("MESSAGE", "Message Events", ""),
            ("WARNING", "Warning Events", ""),
            ("ERROR", "Error Events", ""),
            ("CRITICAL", "Critical Events", ""),
            ("NONE", "No Events", "No errors or warnings are reported"),
        ]
    )
    
    triangulate_quad_method: bpy.props.EnumProperty(
        name="Triangulate Quad Method",
        description="The quad method to use when meshes are triangulated at export. This only applies to objects without an existing triangulation modifier",
        options=set(),
        default='BEAUTY',
        items=[
            ("BEAUTY", "Beauty", "Split the quads in nice triangles, slower method"),
            ("FIXED", "Fixed", "Split the quads on their first and third vertices"),
            ("FIXED_ALTERNATE", "Fixed Alternate", "Split the quads on their second and fourth vertices"),
            ("SHORTEST_DIAGONAL", "Shortest Diagonal", "Split the quads along their shortest diagonal"),
            ("LONGEST_DIAGONAL", "Longest Diagonal", "Split the quads along their longest diagonal")
        ]
    )
    triangulate_ngon_method: bpy.props.EnumProperty(
        name="Triangulate N-gon Method",
        description="The n-gon method to use when meshes are triangulated at export. This only applies to objects without an existing triangulation modifier",
        options=set(),
        default='BEAUTY',
        items=[
            ("BEAUTY", "Beauty", "Arrange the new triangles evenly (slow)"),
            ("CLIP", "Clip", "Split the polygons with an ear clipping algorithm")
        ]
    )

    halo1_instance_cut_mode: bpy.props.EnumProperty(
        name="Instance Cuts",
        description="How to finish stitched instance geometry during Halo 1 export and Stitch Instance Geometry",
        options=set(),
        default='BALANCED',
        items=[
            ('STANDARD', "Standard", "Keep the stitched seams and optimized diagonals"),
            ('COLLISION', "Fewer Collision Surfaces", "Remove redundant seam vertices to reduce collision surfaces. This can change baked lighting"),
            ('BALANCED', "Balanced", "Remove redundant seam vertices, then subdivide long, thin triangle fans for smoother baked lighting"),
            ('LIGHTMAP', "Lightmap Quality", "Keep seam vertices and subdivide long, thin triangle fans for smoother baked lighting. This can increase collision surfaces"),
        ],
    )

    legacy_asset_path: bpy.props.StringProperty(name="Legacy Asset Folder", subtype='DIR_PATH')

    import_wrl: bpy.props.BoolProperty(
        name="Import WRL Diagnostics",
        description="Import newly generated scenario diagnostics into Blender even when Tool compilation succeeds. Failed compilations automatically import any reports Tool writes",
        default=False, options=set(),
    )

    halo1_fix_phantom_bsp: bpy.props.BoolProperty(
        name="Fix Phantom BSP",
        description="Enable H1 MCC Tool's phantom BSP collision fix during scenario compilation. May increase collision data size",
        default=False, options=set(),
    )

    halo1_model_type: bpy.props.EnumProperty(
        name="Model Tag Type",
        description="Model tag format created by Invader for Halo 1",
        items=[
            ('gbxmodel', 'gbxmodel', 'Create a gbxmodel tag'),
            ('model', 'model', 'Create a model tag'),
        ],
        default='gbxmodel', options=set(),
    )

    legacy_maya_order: bpy.props.BoolProperty(
        name="Use Maya Sorting",
        description="Use H1 Maya biped child/sibling ordering for both JMS and JMA exports",
        default=False, options=set(),
    )
    legacy_generate_checksum: bpy.props.BoolProperty(
        name="Generate Node Checksum",
        description="Calculate the node checksum from the exported hierarchy for both JMS and JMA",
        default=True, options=set(),
    )
    legacy_file_checksum: bpy.props.IntProperty(
        name="File Checksum",
        description="Custom node checksum used when automatic generation is disabled",
        default=0, options=set(),
    )

    export_mode: bpy.props.EnumProperty(
        name="Export Mode",
        options=set(),
        items=[
            ("FULL", "Full Export", "Builds intermediate files and then uses these to generate tags"),
            ("GRANNY", "Intermediate Files Only", "Builds intermediate files only"),
            ("TAGS", "Tags Only", "Skips building intermediate files and attempts to build tags. This will not work if no intermediate files exist")
        ]
    )
    
    export_all_permutations: bpy.props.BoolProperty(
        name="All Permutations",
        description="Export all layers or permutations",
        default=True,
        options=set(),
    )

    def perm_items(self, context):
        return [(perm.name, perm.name, '') for perm in utils.get_scene_props().permutations_table]

    export_specific_perm: bpy.props.EnumProperty(
        name="Specific Permutation",
        description="The layer or permutation to export when exporting a single one",
        items=perm_items,
        options=set(),
    )

    import_to_game: bpy.props.BoolProperty(
        name="Import to Game",
        description="",
        default=True,
        options=set(),
    )
    export_quick: bpy.props.BoolProperty(
        name="Quick Export",
        description="Exports the scene without a file dialog, provided this scene is a Halo asset",
        default=True,
        options=set(),
    )
    
    material_export: bpy.props.EnumProperty(
        name="Material Export",
        description="Control which material tags to create or update during asset export",
        items=[
            ('NONE', 'None', 'Skip exporting Blender materials', 0),
            ('CREATE_ONLY', 'Create Only', 'Create missing shader or material tags', 1),
            # Value 2 was saved as Always Update in older files.
            ('UPDATE_SHADERS', 'Update Shaders', 'Create or update shader and material tags, reusing existing bitmaps', 2),
            ('UPDATE_SHADERS_AND_BITMAPS', 'Update Shaders and Bitmaps',
             'Create or update shader and material tags and refresh referenced bitmaps enabled for export', 3),
        ],
        default='CREATE_ONLY',
        options=set(),
    )
    
    debug_composites: bpy.props.BoolProperty(
        name="Debug Composites",
        description="Does not overwrite existing composite files with the information set in Blender"
    )
    
    # import_draft: bpy.props.BoolProperty(
    #     name="Draft",
    #     description="Skip generating PRT data. Faster speed, lower quality",
    #     default=True,
    #     options=set(),
    # )
    lightmap_structure: bpy.props.BoolProperty(
        name="Burn Lighting",
        default=False,
        options=set(),
    )

    generate_imposter: bpy.props.BoolProperty(
        name="Generate Imposter Model",
        description="Run the object imposter tool on this asset after tag post-processing (Full or Tags export)",
        default=False,
        options=set(),
    )

    lightmap_quality_h1: bpy.props.EnumProperty(
        name="Radiosity Quality",
        description="Halo 1 Tool radiosity mode",
        items=[('0', "Preview", "Fast radiosity for checking lighting"),
               ('1', "Final", "Full radiosity for release lightmaps")],
        default='0',
        options=set(),
    )
    lightmap_stop_threshold_h1: bpy.props.FloatProperty(
        name="Stop Threshold",
        description="Stop when the residual light reaches this value; lower values take longer",
        default=0.1,
        min=0.000001,
        precision=6,
        options=set(),
    )
    lightmap_noassert_h1: bpy.props.BoolProperty(
        name="Skip Error Checks (-noassert)",
        description="Skip Tool's error checks on a structure already verified by a normal lightmap run",
        default=False,
        options=set(),
    )
    
    update_lighting_info: bpy.props.BoolProperty(
        name="Update Lighting Info",
        description="Update the lighting info tags for this asset based on the lighting data in blender. If disabled, any existing lighting info tags will be untouched during exports",
        default=True,
        options=set(),
    )

    def item_lightmap_quality_h4(self, context):
        items = []
        items.append(
            (
                "__custom__",
                "Custom",
                "Opens a lightmap settings dialog",
            )
        )
        items.append(
            (
                "__asset__",
                "Asset",
                "Uses the asset defined lightmap settings",
            )
        )
        lightmapper_globals_dir = Path(utils.get_tags_path(), "globals", "lightmapper_settings")
        if lightmapper_globals_dir.exists():
            for file in lightmapper_globals_dir.iterdir():
                if file.suffix == ".lightmapper_globals":
                    name = file.with_suffix('').name
                    items.append((name, name.replace('_', ' ').capitalize(), ''))
        return items

    lightmap_quality_h4: bpy.props.EnumProperty(
        name="Quality",
        options=set(),
        items=item_lightmap_quality_h4,
        description="The Lightmap quality you wish to use",
    )
    
    def poll_lightmap_region(self, object: bpy.types.Object):
        return object.type in VALID_MESHES and object.data.nwo.mesh_type == '_connected_geometry_mesh_type_lightmap_region'

    lightmap_region: bpy.props.PointerProperty(
        name="Region",
        type=bpy.types.Object,
        poll=poll_lightmap_region,
        description="Restricts the area used by the lightmapper to that contained within the volume of the given lightmap region (or within its bounding box if Halo 4 or Halo 2AMP)",
        options=set(),
    )
    
    def lightmap_quality_items(self, context: bpy.types.Context) -> list[bpy.types.EnumProperty]:
        items = []
        project = utils.get_project(use_external=False)
        if project and project.game == 'halo2':
            return [(name, name.replace('_', ' ').title(), '') for name in
                    ('direct_only', 'checkerboard', 'cuban', 'draft_low',
                     'draft_medium', 'draft_high', 'draft_super', 'low', 'medium', 'high', 'super')]
        if project and project.game in {'halo3', 'halo3odst'}:
            return [(name, name.replace('_', ' ').title(), '') for name in
                    ('direct_only', 'draft', 'low', 'medium', 'high', 'super_slow', 'debug')]
        lightmapper_globals_tag_path = Path(utils.get_tags_path(), r"globals\lightmapper_globals.lightmapper_globals")
        if not lightmapper_globals_tag_path.exists():
            return [("direct_only", "Direct Only", ""),
                    ("draft", "Draft", ""),
                    ("low", "Low", ""),
                    ("medium", "Medium", ""),
                    ("high", "High", ""),
                    ("super_slow", "Super Slow", ""),
                    ("checkerboard", "Checkboard", ""),
                    ("special_v1", "Special V1", ""),
                    ("special_weekend", "Special Weekend", ""),
                    ]
        
        with LightmapperGlobalsTag(path=lightmapper_globals_tag_path) as lightmapper_globals:
            for name in lightmapper_globals.quality_names():
                items.append((name, name.replace('_', ' ').capitalize(), ''))
        
        return items

    lightmap_quality: bpy.props.EnumProperty(
        name="Quality",
        items=lightmap_quality_items,
        options=set(),
        description="The lightmap quality you wish to use. You can change and add to this list by editing your lightmapper globals tag found here:\n\ntags\\globals\\lightmapper_globals.lightmapper_globals",
    )
    lightmap_all_bsps: bpy.props.BoolProperty(
        name="All BSPs",
        description="Export geometry for all BSPs and lightmap them when lightmapping is enabled",
        default=True,
        options=set(),
    )
    
    def bsp_items(self, context):
        items = []
        bsps = [region.name for region in utils.get_scene_props().regions_table if region.name.lower() != 'shared']
        for bsp in bsps:
            items.append((bsp, bsp, ''))
        
        return items
    
    lightmap_specific_bsp: bpy.props.EnumProperty(
        name="Specific BSP",
        description="The BSP whose geometry is exported and lightmapped when All BSPs is disabled",
        options=set(),
        items=bsp_items,
    )
    
    def get_lightmap_threads(self):
        cpu_count = os.cpu_count() or 1
        requested = self.get("lightmap_threads", 0)
        return min(requested, cpu_count) if requested > 0 else cpu_count
    

    def set_lightmap_threads(self, value):
        self['lightmap_threads'] = value
    
    lightmap_threads: bpy.props.IntProperty(
        name="Thread Count",
        description="The number of CPU threads to use when lightmapping",
        get=get_lightmap_threads,
        set=set_lightmap_threads,
        min=1,
        options=set(),
    )
    
    ################################
    # Detailed settings
    ###############################
    camera_track_scope: bpy.props.EnumProperty(
        name="Camera Track Scope",
        description="Choose which camera animations to export as camera track tags",
        default="ACTIVE",
        items=[
            ("ACTIVE", "Active Animation", "Export the currently active camera animation"),
            ("ALL", "All Animations", "Export all camera animations as separate camera track tags"),
        ],
        options=set(),
    )
    export_animations: bpy.props.EnumProperty(
        name="Animations",
        description="",
        default="ALL",
        items=[
            ("ALL", "All Animations", "All animations flagged for export will be included"),
            ("ACTIVE", "Active Animation", "Only the currently active animation will be exported"),
            ("NONE", "No Animations", "No animations will be exported"),
        ],
        options=set(),
    )
    export_skeleton: bpy.props.BoolProperty(
        name="Skeleton",
        description="",
        default=True,
        options=set(),
    )
    export_render: bpy.props.BoolProperty(
        name="Render Models",
        description="",
        default=True,
        options=set(),
    )
    export_collision: bpy.props.BoolProperty(
        name="Collision Models",
        description="",
        default=True,
        options=set(),
    )
    export_physics: bpy.props.BoolProperty(
        name="Physics Models",
        description="",
        default=True,
        options=set(),
    )
    export_markers: bpy.props.BoolProperty(
        name="Markers",
        description="",
        default=True,
        options=set(),
    )
    export_structure: bpy.props.BoolProperty(
        name="Structure",
        description="",
        default=True,
        options=set(),
    )
    export_design: bpy.props.BoolProperty(
        name="Structure Design",
        description="",
        default=True,
        options=set(),
    )
    # use_mesh_modifiers: bpy.props.BoolProperty(
    #     name="Apply Modifiers",
    #     description="",
    #     default=True,
    #     options=set(),
    # )
    # global_scale: FloatProperty(
    #     name="Scale",
    #     description="",
    #     default=1.0,
    #     options=set(),
    # )
    # use_armature_deform_only: bpy.props.BoolProperty(
    #     name="Deform Bones Only",
    #     description="Only export bones with the deform property ticked",
    #     default=True,
    #     options=set(),
    # )
    # meshes_to_empties: bpy.props.BoolProperty(
    #     name="Markers as Empties",
    #     description="Export all mesh Halo markers as empties. Helps save on export / import time and file size",
    #     default=True,
    #     options=set(),
    # )

    preserve_non_asset_bsps: bpy.props.BoolProperty(
        name="Preserve Non-Asset BSPs",
        description="Keep existing scenario BSP references that are not part of this asset when exporting",
        default=False,
    )

    create_debug_zone_set: bpy.props.BoolProperty(
        name="Create Debug Zone Set",
        description="Adds a zone set containing all BSPs and structure designs to the scenario on export",
        default=True,
    )

    show_output: bpy.props.BoolProperty(
        name="Open Output on Export",
        description="Select whether the Foundry Output window should open at export",
        default=True,
        options=set(),
    )

    # keep_fbx: bpy.props.BoolProperty(
    #     name="FBX",
    #     description="Keep the source FBX file after GR2 conversion",
    #     default=False,
    #     options=set(),
    # )
    # keep_json: bpy.props.BoolProperty(
    #     name="JSON",
    #     description="Keep the source JSON file after GR2 conversion",
    #     default=False,
    #     options=set(),
    # )
    
    gr2_writer: bpy.props.EnumProperty(
        name="GR2 Writer",
        description="Choose automatic, compiled Rust, Python, or the original Granny runtime writer",
        items=[('auto_gr2', 'Auto', 'Use the compiled Rust writer when available, otherwise Python'),
               ('rust_gr2', 'Rust', 'Require the compiled Rust GR2 writer'),
               ('python_gr2', 'Python', 'Use the independent Python GR2 writer'),
               ('native_gr2', 'Original', 'Use the original Granny runtime writer')],
        default='auto_gr2',
        options=set(),
    )

    granny_mirror: bpy.props.BoolProperty(
        name="Mirror",
        description="Mirror exported GR2, JMS, ASS and animation files by flipping Y coordinates",
        options=set(),
    )
    
    granny_open: bpy.props.BoolProperty(
        name="Open Exported Model Files",
        description="Opens model GR2 files after they have been exported",
        options=set(),
    )
    
    granny_textures: bpy.props.BoolProperty(
        name="Textures",
        description="Adds textures to export gr2 files using the shader/material tag paths set. This has no effect on the results of the imported model but can be useful for debugging issues. Please note this will increase both export time and filesize",
        options=set(),
    )
    
    granny_animations_mesh: bpy.props.BoolProperty(
        name="Animation Exports Mesh",
        description="Exports meshes with animation exports. This has no effect on the results of the imported animations but can be useful for debugging animation issues",
        options=set(),
    )
    
    disable_automatic_suspension_computation: bpy.props.BoolProperty(
        name="Disable Suspension Depth Calculation",
        description="Skip automatic suspension extension and compression depth calculation and its warnings during export"
    )
    
    auto_precise: bpy.props.BoolProperty(
        name="Precise Meshes",
        description="Use Precise Position on export for meshes without an authored precision setting",
        default=True,
    )
    
    allow_proxy_decals: bpy.props.BoolProperty(
        name="Allow Proxy Decals",
        description="Updates BSP tags post export to allow decals (like bullet impacts) to draw on proxy instance collision",
        default=False,
    )
    
    relink_lighting: bpy.props.BoolProperty(
        name="Relink Lighting",
        description="Tries to keep the existing lightmap on a reimport. For efficiency, this won't run if the export process includes a lightmapping step",
        default=False,
    )

    import_force: bpy.props.BoolProperty(
        name="Force",
        description="Force all files to import even if they haven't changed",
        default=False,
        options=set(),
    )

    # import_draft: bpy.props.BoolProperty(
    #     name="Draft",
    #     description="Skip generating self-shadowing data. This can be a very long process on complex models",
    #     default=True,
    #     options=set(),
    # )
    import_seam_debug: bpy.props.BoolProperty(
        name="Seam Debug",
        description="Write extra seam debugging information to the console",
        default=False,
        options=set(),
    )
    import_skip_instances: bpy.props.BoolProperty(
        name="Skip Instances",
        description="Skip importing all instanced geometry",
        default=False,
        options=set(),
    )
    import_suppress_errors: bpy.props.BoolProperty(
        name="Surpress Errors",
        description="Do not write errors to vrml files",
        default=False,
        options=set(),
    )
    import_lighting: bpy.props.BoolProperty(
        name="Lighting Info Only",
        description="Only the scenario_structure_lighting_info tag will be reimported",
        default=False,
        options=set(),
    )
    import_meta_only: bpy.props.BoolProperty(
        name="Meta Only",
        description="Import only the structure_meta tag",
        default=False,
        options=set(),
    )
    import_disable_hulls: bpy.props.BoolProperty(
        name="Disable Hulls",
        description="Disables the contruction of convex hulls for instance physics and collision",
        default=False,
        options=set(),
    )
    import_disable_collision: bpy.props.BoolProperty(
        name="Disable Collision",
        description="Do not generate complex collision",
        default=False,
        options=set(),
    )
    import_no_pca: bpy.props.BoolProperty(
        name="No PCA",
        description="Skips PCA calculations",
        default=False,
        options=set(),
    )
    import_force_animations: bpy.props.BoolProperty(
        name="Force Animations",
        description="Force import of all animations that had errors during the last import",
        default=False,
        options=set(),
    )
    fix_bone_rotations: bpy.props.BoolProperty(
        name="Fix Bone Rotations",
        description="Sets the rotation of the following bones to match Halo conventions: pedestal, aim_pitch, aim_yaw, gun",
        default=True,
        options=set(),
    )
    
def draw_foundry_nodes_toolbar(self, context):
    #if context.region.alignment == 'RIGHT':
    foundry_nodes_toolbar(self.layout, context)

def draw_project_selection_toolbar(row, context, *, standalone=False):
    nwo = utils.get_scene_props()
    if standalone or nwo.toolbar_expanded:
        selection = row.row(align=True)
        selection.ui_units_x = 9
        if utils.get_prefs().projects:
            selection.menu('NWO_MT_ProjectChooser', text='Select Project', icon_value=get_icon_id('tag_test'))
        else:
            selection.operator('nwo.project_add', text='Add First Project', icon_value=get_icon_id('tag_test')).set_scene_project = True
    if not standalone:
        row.prop(nwo, 'toolbar_expanded', text='', icon_value=get_icon_id('foundry'))


def foundry_nodes_toolbar(layout, context):
    row = layout.row()
    nwo = utils.get_scene_props()
    row.scale_x = 1
    box = row.box()
    box.scale_x = 0.3
    box.label(text="")
    if utils.get_project(use_external=False) is None:
        draw_project_selection_toolbar(row, context)
        return
    if not nwo.toolbar_expanded:
        sub_foundry = row.row(align=True)
        sub_foundry.prop(nwo, "toolbar_expanded", text="", icon_value=get_icon_id("foundry"))
    if nwo.toolbar_expanded:
        # Check we have any projects
        projects = utils.get_prefs().projects
        if not projects:
            return box.operator("nwo.project_add", text="Add New Project (Editing Kit)")
        if not nwo.scene_project:
            return box.menu("NWO_MT_ProjectChooser")
        error = utils.validate_ek()
        if error is not None:
            sub_error = row.row()
            sub_error.label(text=error, icon="ERROR")
            sub_foundry = row.row(align=True)
            sub_foundry.prop(nwo, "toolbar_expanded", text="", icon_value=get_icon_id("foundry"))
            return

def draw_foundry_toolbar(self, context):
    #if context.region.alignment == 'RIGHT':
    foundry_toolbar(self.layout, context)

def _draw_toolbar_popover(layout, panel):
    # Sidebar layouts otherwise stretch empty popover buttons across the panel.
    button = layout.row(align=True)
    button.ui_units_x = 1
    button.popover(panel=panel, text="")

def foundry_toolbar(layout, context, *, standalone=False):
    #layout.label(text=" ")
    row = layout.row()
    nwo = utils.get_scene_props()
    icons_only = utils.get_prefs().toolbar_icons_only
    expanded = standalone or nwo.toolbar_expanded
    row.scale_x = 1
    if standalone:
        row.alignment = 'LEFT'
    else:
        box = row.box()
        box.scale_x = 0.3
        box.label(text="")
    if not startup.load_handler_complete:
        sub = row.row()
        sub.operator("nwo.launch_foundry")
        return
    if utils.get_project(use_external=False) is None:
        draw_project_selection_toolbar(row, context, standalone=standalone)
        return
    if not expanded:
        sub_foundry = row.row(align=True)
        sub_foundry.prop(nwo, "toolbar_expanded", text="", icon_value=get_icon_id("foundry"))
    if expanded:
        # Check we have any projects
        projects = utils.get_prefs().projects
        if not projects:
            sub_button = row.row(align=True)
            return sub_button.operator("nwo.project_add", text="Add New Project (Editing Kit)")
        if not nwo.scene_project:
            sub_button = row.row(align=True)
            return sub_button.menu("NWO_MT_ProjectChooser")
        sub_project = row.row(align=True)
        sub_project.menu("NWO_MT_ProjectChooser", text="", icon_value=utils.project_icon(context))
        error = utils.validate_ek()
        if error is not None:
            sub_error = row.row()
            sub_error.label(text=error, icon="ERROR")
            sub_foundry = row.row(align=True)
            sub_foundry.prop(nwo, "toolbar_expanded", text="", icon_value=get_icon_id("foundry"))
            return
        
        # sub_game_version = row.row(align=True)
        # sub_game_version.label(text="", icon_value=project_game_icon(context))

        sub0 = row.row(align=True)
        
        from ..tools.scenario import scenario_save, workspaces
        if not scenario_save.draw_toolbar(sub0, context, icons_only):
            single_animation = utils.nwo_asset_type() == 'single_animation'
            child_animation = nwo.is_child_asset and nwo.asset_type == 'animation'
        
            if nwo.is_child_asset:
                sub0.operator("nwo.open_parent_asset", text="" if icons_only else "Open Parent Blend", icon='BLENDER')
                if single_animation or child_animation:
                    sub0 = row.row(align=True)
        
            if single_animation or child_animation or not nwo.is_child_asset:
                if single_animation or child_animation or (nwo.is_valid_asset and nwo.asset_type != 'resource'):
                    sub0.operator(
                        "nwo.export_quick",
                        text="" if icons_only else "Export",
                        icon_value=get_icon_id("quick_export"),
                    )
                    _draw_toolbar_popover(sub0, "NWO_PT_HaloExportSettings")
                elif nwo.sidecar_path:
                    sub0.operator(
                        "nwo.new_asset",
                        text="" if icons_only else f"Copy {nwo.asset_name}",
                        icon_value=get_icon_id("halo_asset"),
                    )
                else:
                    sub0.operator(
                        "nwo.new_asset",
                        text="" if icons_only else "New Asset",
                        icon_value=get_icon_id("halo_asset"),
                    )
        from .. import features
        from ..tools import game_view
        launcher = utils.get_launcher_props() if features.LIVE_VIEW else None
        view = game_view._live
        if (launcher is not None and launcher.live_view
                and (features.TAGTEST_LIVE_VIEW_EDITING or features.REACH_SAPIEN_LIVE_VIEW)
                and utils.get_game() == 'reach' and hasattr(context.window_manager, 'nwo_objective_browser')):
            workspace = row.row(align=True)
            if workspaces.mode(context.workspace) and workspaces.return_workspace(context.window) is not None:
                workspace.operator('nwo.scenario_workspace_back', text='', icon='LOOP_BACK')
            if view is None or not game_view.gameplay_preview(view.session):
                workspace.menu('NWO_MT_ScenarioWorkspaces', text='' if icons_only else 'Workspaces', icon='WORKSPACE')
        sub1 = row.row(align=True)
        sub1.operator(
            "nwo.launch_sapien",
            text="" if icons_only else "Sapien",
            icon_value=get_icon_id("sapien"),
        )
        if launcher is not None:
            sub1.prop(launcher, 'live_view', text='', icon='VIEW3D', toggle=True)
        sub1.operator(
            "nwo.launch_tagtest",
            text="" if icons_only else "Tag Test",
            icon_value=get_icon_id("tag_test"),
        )
        _draw_toolbar_popover(sub1, "NWO_PT_HaloLauncherGameSettings")
        sub2 = row.row(align=True)
        sub2.operator(
            "nwo.launch_foundation",
            text="" if icons_only else "Tag Editor",
            icon_value=utils.get_tag_editor_icon_id(),
        )
        _draw_toolbar_popover(sub2, "NWO_PT_HaloLauncherFoundationSettings")
        if utils.has_gr2_viewer():
            sub_granny = row.row(align=True)
            sub_granny.operator("nwo.launch_granny_viewer", text="", icon_value=get_icon_id("granny3d"))
        sub3 = row.row(align=True)
        sub3.operator(
            "nwo.launch_data",
            text="" if icons_only else "Data",
            icon_value=get_icon_id("data"),
        )
        sub3.operator(
            "nwo.launch_tags",
            text="" if icons_only else "Tags",
            icon_value=get_icon_id("tags"),
        )
        _draw_toolbar_popover(sub3, "NWO_PT_HaloLauncherExplorerSettings")

        sub_output = row.row(align=True)
        sub_output.operator("nwo.show_foundry_output", text="", icon='CONSOLE')

        if not standalone:
            sub_foundry = row.row(align=True)
            sub_foundry.prop(nwo, "toolbar_expanded", text="", icon_value=get_icon_id("foundry"))
        
def menu_func_import(self, context):
    self.layout.operator("nwo.foundry_import", text="Halo File Import")
    if utils.get_game() in {'halo1', 'halo2'}:
        self.layout.operator('nwo.import_classic_cinematic')

def menu_func_animation_search(self, context):
    # Expose these tools to F3 without adding buttons to the regular menus.
    if not getattr(context, "is_menu_search", False):
        return
    layout = self.layout
    layout.operator_context = 'INVOKE_DEFAULT'
    layout.operator("nwo.movement_data_transfer", icon='GRAPH')
    layout.operator("nwo.convert_legacy_pose_overlays", icon='GRAPH')
    layout.operator("nwo.generate_aim_look_overlays", icon='GRAPH')

def menu_func_external_data(self, context):
    layout = self.layout
    layout.separator()
    layout.operator_context = 'INVOKE_DEFAULT'
    layout.operator("nwo.find_foundry_shader_nodes")
    layout.operator('nwo.launch_foundry')
    layout.operator('nwo.register_scene_sets')
    layout.operator('nwo.unlink_instance_proxies')
