

from pathlib import Path
import bpy
from .. import utils
import os
from ..utils import get_prefs, get_project, get_project_path, get_scene_props, get_tags_path, is_corinth, open_in_explorer, os_sep_partition, redraw_area, relative_path

global_items = {}
HALO1_SHADER_EXTENSIONS = (
    '.shader', '.shader_environment', '.shader_model',
    '.shader_transparent_chicago', '.shader_transparent_chicago_extended',
    '.shader_transparent_generic', '.shader_transparent_glass',
    '.shader_transparent_meter', '.shader_transparent_plasma', '.shader_transparent_water',
)
cinematic_event_props = ("sound_tag", "female_sound_tag", "effect", "music", "script_damage_tag", "script_env_bitmap")
camera_event_tag_fields = {
    'cinematic_screen_effect': ('screen_effects', 'active_screen_effect_index', 'screen_effect'),
    'cinematic_texture_movie': ('texture_movies', 'active_texture_movie_index', 'bink_movie'),
}
scene_props = ('template_character', 'template_actor', 'template_actor_variant', 'template_style',
               'template_decorator_set', 'template_particle_model', 'template_render_model', 'template_collision_model', 'template_physics_model', 'template_model_animation_graph', 'parent_animation_graph', 'render_model_path',
               'template_model', 'template_biped', 'template_crate', 'template_creature', 'template_device_control', 'template_device_dispenser', 'template_device_machine',
               'template_device_terminal', 'template_effect_scenery', 'template_equipment', 'template_giant', 'template_scenery', 'template_vehicle', 'template_weapon', 'template_scenario', 'cinematic_scenario', 'animation_cmd_path', 'cinematic_transition_settings')

event_data_props = 'event_sound_tag', 'event_effect_tag', 'event_model'
attachment_props = ('attachment_type',)
mantini_tag_fields = {
    'mantini_character': ('character', '.character'),
    'mantini_weapon': ('weapon', '.weapon'),
    'mantini_secondary_weapon': ('secondary_weapon', '.weapon'),
    'mantini_vehicle': ('vehicle', '.vehicle'),
    'mantini_objective_scenario': ('objective_scenario', '.scenario'),
}

def active_actor_attachment(context):
    ob = context.object
    if ob is None:
        return None

    nwo = ob.nwo
    if not nwo.attachments:
        return None

    index = min(max(nwo.active_attachment_index, 0), len(nwo.attachments) - 1)
    return nwo.attachments[index]


def active_polyart_region(scene_nwo):
    if scene_nwo.asset_type != 'polyart' or not scene_nwo.regions_table:
        return None
    index = min(max(0, scene_nwo.regions_table_active_index), len(scene_nwo.regions_table)-1)
    return scene_nwo.regions_table[index]


def active_camera_event(context, prop):
    camera = context.object
    if camera is not None and camera.type == 'CAMERA':
        collection, index_prop, _ = camera_event_tag_fields[prop]
        rows = getattr(camera.nwo, collection)
        index = getattr(camera.nwo, index_prop)
        if index < len(rows):
            return rows[index]


def active_cinematic_event(context):
    settings = context.scene.nwo
    index = settings.active_cinematic_event_index
    if 0 <= index < len(settings.cinematic_events):
        return settings.cinematic_events[index]


def tag_list_items(list_type):
    if not utils.current_project_valid():
        return []
    tags_dir = get_tags_path()
    ext_list = extensions_from_type(list_type)
    cache_key = (os.path.normcase(os.path.abspath(tags_dir)), list_type, ext_list)
    if cache_key in global_items:
        return global_items[cache_key]
    global_items[cache_key] = []
    tags = walk_tags_dir(tags_dir, ext_list)
    for t in tags:
        if type(list_type) == str:
            display = f"{Path(Path(t).parent.name, Path(t).name)}"
        else:
            display = str(Path(t).name)

        if len(display) > 35:
            global_items[cache_key].append((t, f"...{display[-35:]}", t))
        else:
            global_items[cache_key].append((t, display, t))

    return global_items[cache_key]

class NWO_MT_ShaderTags(bpy.types.Menu):
    bl_label = "Shaders"

    def draw(self, context):
        layout = self.layout
        layout.operator_context = 'EXEC_DEFAULT'
        for path, label, _ in tag_list_items('shader_path'):
            props = layout.operator('nwo.get_tags_list', text=label, translate=False)
            props.list_type = 'shader_path'
            props.tag_path = path

class NWO_GetTagsList(bpy.types.Operator):
    bl_label = ""
    bl_idname = 'nwo.get_tags_list'
    bl_property = "tag_list"
    bl_description = "Returns a searchable list of valid tags"
    bl_options = {"UNDO"}

    @classmethod
    def poll(cls, context):
        return utils.poll_project(cls)

    @classmethod
    def description(cls, context, properties):
        if properties.tag_path:
            return properties.tag_path
        if properties.list_type in {'haloscript_scenario', 'haloscript_object', 'haloscript_cinematic'}:
            kind = properties.list_type.removeprefix('haloscript_')
            return f'Search the project for {kind} tags'
        return cls.bl_description

    def tag_list_items(self, context):
        return tag_list_items(self.list_type)

    tag_list: bpy.props.EnumProperty(
        name="Tags",
        items=tag_list_items,
    )

    # comma delimited
    list_type: bpy.props.StringProperty()

    # Menu buttons avoid resolving the dynamic enum once for every shader.
    tag_path: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    mantini_squad_index: bpy.props.IntProperty(default=-1, options={'HIDDEN', 'SKIP_SAVE'})
    mantini_squad_name: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    mantini_project_path: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    
    def execute(self, context):
        if not utils.require_project(self):
            return {'CANCELLED'}
        tag_path = self.tag_path or self.tag_list
        if self.list_type == 'haloscript_object':
            return bpy.ops.nwo.haloscript_browse_model(filepath=tag_path)
        if self.list_type == 'haloscript_cinematic':
            return bpy.ops.nwo.haloscript_browse_cinematic(filepath=tag_path)
        if self.list_type == 'haloscript_scenario':
            return bpy.ops.nwo.haloscript_browse_scenario(filepath=tag_path)
        if self.list_type in mantini_tag_fields:
            return bpy.ops.nwo.mantini_browse(
                kind=mantini_tag_fields[self.list_type][0], filepath=tag_path,
                squad_index=self.mantini_squad_index, squad_name=self.mantini_squad_name,
                project_path=self.mantini_project_path)
        scene_nwo = get_scene_props()
        if self.list_type == 'sky_path':
            if not scene_nwo.scenario_skies:
                return {'CANCELLED'}
            index = min(max(scene_nwo.active_scenario_sky_index, 0), len(scene_nwo.scenario_skies) - 1)
            nwo = scene_nwo.scenario_skies[index]
            nwo.path = tag_path
            redraw_area(context, 'VIEW_3D')
            return {'FINISHED'}
        if self.list_type in scene_props:
            nwo = scene_nwo
        elif self.list_type == 'shader_path':
            nwo = context.object.active_material.nwo
            if get_prefs().rename_material:
                context.object.active_material.name = Path(tag_path).with_suffix("").name
        elif self.list_type.startswith('light'):
            nwo = context.object.data.nwo
        elif self.list_type in cinematic_event_props:
            nwo = active_cinematic_event(context)
            if nwo is None:
                return {'CANCELLED'}
        elif self.list_type in event_data_props:
            animation = scene_nwo if scene_nwo.asset_type == 'single_animation' else scene_nwo.animations[scene_nwo.active_animation_index]
            event = animation.animation_events[animation.active_animation_event_index]
            nwo = event.event_data[event.active_event_data_index]
        elif self.list_type in attachment_props:
            nwo = active_actor_attachment(context)
            if nwo is None:
                return {'CANCELLED'}
        elif self.list_type in camera_event_tag_fields:
            nwo = active_camera_event(context, self.list_type)
            if nwo is None:
                return {'CANCELLED'}
        elif self.list_type == 'template_polyart_asset':
            nwo = active_polyart_region(scene_nwo)
            if nwo is None:
                return {'CANCELLED'}
        else:
            nwo = context.object.nwo
        prop = camera_event_tag_fields[self.list_type][2] if self.list_type in camera_event_tag_fields else self.list_type
        setattr(nwo, prop, tag_path)
        redraw_area(context, 'VIEW_3D')
        return {'FINISHED'}
    
    def invoke(self, context, event):
        if not utils.require_project(self):
            return {'CANCELLED'}
        if self.list_type in mantini_tag_fields:
            from . import haloscript_mantini
            try:
                self.mantini_project_path = str(Path(haloscript_mantini._project().project_path).resolve())
                if self.mantini_squad_index >= 0:
                    self.mantini_squad_name = haloscript_mantini._props(context).squads[self.mantini_squad_index].name
            except Exception as exc:
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
        if self.list_type == 'shader_path':
            # Enum search popups ignore item descriptions; menu search supports tooltips.
            bpy.ops.wm.search_single_menu('INVOKE_DEFAULT', menu_idname='NWO_MT_ShaderTags')
        else:
            context.window_manager.invoke_search_popup(self)
        return {"FINISHED"}
    
def extensions_from_type(list_type):
    if list_type in mantini_tag_fields:
        return (mantini_tag_fields[list_type][1],)
    project = get_project()
    halo1 = project is not None and project.game == 'halo1'
    match list_type:
        case 'haloscript_object':
            from ..game import reach_model
            return tuple('.' + kind for kind in reach_model.object_types(project.game if project else None))
        case 'haloscript_cinematic':
            return ('.cinematic',)
        case 'haloscript_scenario':
            return ('.scenario',)
        case 'sky_path':
            return ('.sky', '.scenery')
        case "marker_game_instance_tag_name":
            if project is not None and project.game in {'halo2', 'halo3', 'halo3odst'}:
                from ..legacy.references import ass_game_object_extensions
                return ass_game_object_extensions(project.game)
            return (".crate", ".scenery", ".effect_scenery", ".device_control", ".device_machine", ".device_terminal",
                        ".device_dispenser", ".biped", ".creature", ".giant", ".vehicle", ".weapon", ".equipment",
                        ".prefab", ".light", ".cheap_light", ".leaf")
        case 'marker_decal_tag_name':
            return ('.decal',) if project and project.game in {'halo1', 'halo2'} else ('.decal_system',)
        case 'marker_decorator_tag_name':
            return ('.detail_object_collection',) if halo1 else ('.decorator_set',)
        case 'scenario_object_tag_name':
            from ..tags.scenario_objects import object_types
            return tuple('.' + row[2] for row in object_types(project.game if project else 'reach')
                         if row[0] == bpy.context.object.nwo.scenario_object_type)
        case 'marker_looping_effect':
            return (".effect")
        case 'marker_light_cone_tag':
            return (".light_cone")
        case 'marker_light_cone_curve':
            return (".curve_scalar")
        case 'fog_appearance_tag':
            return (".planar_fog_parameters")
        case 'halo2_water_shader':
            return ('.shader',)
        case 'light_tag_override':
            return (".light")
        case 'light_shader_reference':
            return (".render_method_definition")
        case 'light_gel_reference':
            return (".bitmap")
        case 'light_lens_flare_reference':
            return (".lens_flare")
        case 'template_render_model':
            return (".model", ".gbxmodel") if halo1 else (".render_model")
        case 'template_collision_model':
            return (".model_collision_geometry") if halo1 else (".collision_model")
        case 'template_model_animation_graph':
            return (".model_animations") if halo1 else (".model_animation_graph")
        case 'parent_animation_graph':
            return (".model_animations") if halo1 else (".model_animation_graph")
        case 'template_physics_model':
            return (".physics") if halo1 else (".physics_model")
        case 'template_particle_model':
            return ('.particle_model',)
        case 'template_decorator_set':
            return ('.decorator_set',)
        case 'template_character' | 'template_actor' | 'template_actor_variant' | 'template_style':
            return ('.' + list_type.removeprefix('template_'),)
        case 'template_polyart_asset':
            return ('.polyart_asset',)
        case 'fp_model_path':
            return (".render_model")
        case 'gun_model_path':
            return (".render_model")
        case 'render_model_path':
            return (".model", ".gbxmodel") if halo1 else (".render_model")
        case 'shader_path':
            if halo1:
                return HALO1_SHADER_EXTENSIONS
            return (".material", '.shader', '.shader_black', '.shader_cortana', '.shader_custom', '.shader_decal', '.shader_foliage', '.shader_fur', '.shader_fur_stencil', '.shader_glass', '.shader_halogram', '.shader_mux', '.shader_mux_material', '.shader_screen', '.shader_skin', '.shader_terrain', '.shader_water')
        case 'template_model':
            return (".model")
        case 'template_biped':
            return (".biped")
        case 'template_crate':
            return ('.crate')
        case 'template_creature':
            return ('.creature')
        case 'template_device_control':
            return ('.device_control')
        case 'template_device_dispenser':
            return ('.device_dispenser')
        case 'template_device_machine':
            return ('.device_machine')
        case 'template_device_terminal':
            return ('.device_terminal')
        case 'template_effect_scenery':
            return ('.effect_scenery')
        case 'template_equipment':
            return ('.equipment')
        case 'template_giant':
            return ('.giant')
        case 'template_scenery':
            return ('.scenery')
        case 'template_vehicle':
            return ('.vehicle')
        case 'template_weapon':
            return ('.weapon')
        case 'template_weapon':
            return ('.weapon')
        case 'template_scenario':
            return ('.scenario')
        case 'cinematic_object':
            return (".crate", ".scenery", ".effect_scenery", ".device_control", ".device_machine", ".device_terminal",
                        ".device_dispenser", ".biped", ".creature", ".giant", ".vehicle", ".weapon", ".equipment")
        case 'attachment_type':
            return (".crate", ".scenery", ".effect_scenery", ".device_control", ".device_machine", ".device_terminal",
                        ".device_dispenser", ".biped", ".creature", ".giant", ".vehicle", ".weapon", ".equipment",
                        ".prefab", ".light", ".cheap_light", ".leaf", ".decorator_set")
        case 'cinematic_scenario':
            return (".scenario")
        case 'animation_cmd_path':
            return (".model_animation_graph")
        case 'sound_tag' | 'female_sound_tag':
            return (".sound", ".sound_looping") if project is not None and project.game == 'halo2a' else (".sound",)
        case 'effect':
            return (".effect")
        case 'script_damage_tag':
            return (".damage_effect",)
        case 'script_env_bitmap':
            return (".bitmap",)
        case 'music':
            return (".sound", ".sound_looping")
        case 'screen_effect' | 'cinematic_screen_effect':
            return (".area_screen_effect")
        case 'cinematic_texture_movie':
            return ".bink"
        case 'cubemap':
            return ".bitmap"
        case 'cinematic_transition_settings':
            return (".cinematic_transition")
        case 'event_sound_tag':
            return (".sound")
        case 'event_effect_tag':
            return (".effect")
        case 'event_model':
            return (".model")
        
def walk_tags_dir(tags_dir, ext_list, source_project=None):
    tags_set = set()
    fav_tags = set()
    # Display the favorite tags first, so grab these
    if (source_project.corinth if source_project is not None else is_corinth()):
        project_path = source_project.project_path if source_project is not None else get_project_path()
        fav_tags_file = os.path.join(project_path, "FavoriteTags.txt")
        if os.path.exists(fav_tags_file):
            with open(fav_tags_file, "r") as file:
                for line in file:
                    l = line.strip("\n ")
                    if l and not l.startswith(";") and l.endswith(ext_list):
                        fav_tags.add(l)

    for root, dirs, files in os.walk(tags_dir):
        for file in files:
            if file.endswith(ext_list):
                relative_path = str(Path(root, file).relative_to(tags_dir))
                if relative_path not in fav_tags:
                    tags_set.add(relative_path)

    tags_sorted = sorted(tags_set, key=lambda x: os_sep_partition(x, True))
    tags = [t for t in fav_tags]
    tags.extend(tags_sorted)
    return tags

class NWO_TagExplore(bpy.types.Operator):
    bl_label = "Select Tag"
    bl_idname = 'nwo.tag_explore'
    bl_options = {'UNDO'}
    bl_property = "prop"
    bl_description = 'Opens a file explorer dialog filtered for valid tags. Holding alt while clicking will open the currently set path in file explorer'

    filter_glob: bpy.props.StringProperty(
        default="*",
        options={"HIDDEN", "SKIP_SAVE"},
    )

    filepath: bpy.props.StringProperty(
        name="path", description="Set the path to the tag", subtype="FILE_PATH"
    )

    prop: bpy.props.StringProperty()
    
    open_in_explorer: bpy.props.BoolProperty(
        name="Open in File Explorer",
        options={'SKIP_SAVE'}
    )

    @classmethod
    def poll(cls, context):
        return utils.poll_project(cls)

    def execute(self, context):

        if not utils.require_project(self):
            return {'CANCELLED'}
        if not hasattr(self, "nwo"):
            return {'CANCELLED'}
            
        if self.open_in_explorer:
            if self.filepath:
                if not open_in_explorer(self.filepath):
                    self.report({'WARNING'}, "Failed to open file")
        else:
            setattr(self.nwo, self.target_prop(), relative_path(self.filepath))
            if getattr(self, "do_rename", False):
                context.object.active_material.name = Path(self.filepath).with_suffix("").name
        return {"FINISHED"}
    
    def set_nwo(self, context):
        scene_nwo = get_scene_props()
        if self.prop == 'sky_path':
            if not scene_nwo.scenario_skies:
                return
            index = min(max(scene_nwo.active_scenario_sky_index, 0), len(scene_nwo.scenario_skies) - 1)
            nwo = scene_nwo.scenario_skies[index]
        elif self.prop in scene_props:
            nwo = scene_nwo
        elif self.prop == 'shader_path':
            nwo = context.object.active_material.nwo
            if not self.open_in_explorer and get_prefs().rename_material:
                self.do_rename = True
        elif self.prop.startswith('light'):
            nwo = context.object.data.nwo
        elif self.prop in cinematic_event_props:
            nwo = active_cinematic_event(context)
            if nwo is None:
                return
        elif self.prop in event_data_props:
            animation = scene_nwo if scene_nwo.asset_type == 'single_animation' else scene_nwo.animations[scene_nwo.active_animation_index]
            event = animation.animation_events[animation.active_animation_event_index]
            nwo = event.event_data[event.active_event_data_index]
        elif self.prop in attachment_props:
            nwo = active_actor_attachment(context)
            if nwo is None:
                return
        elif self.prop in camera_event_tag_fields:
            nwo = active_camera_event(context, self.prop)
            if nwo is None:
                return
        elif self.prop == 'template_polyart_asset':
            nwo = active_polyart_region(scene_nwo)
            if nwo is None:
                return
        else:
            nwo = context.object.nwo
            
        self.nwo = nwo
        self.filepath = str(Path(get_tags_path(), relative_path(getattr(nwo, self.target_prop(), ""))))

    def target_prop(self):
        if self.prop in camera_event_tag_fields:
            return camera_event_tag_fields[self.prop][2]
        return 'path' if self.prop == 'sky_path' else self.prop

    def invoke(self, context, event):
        if not utils.require_project(self):
            return {'CANCELLED'}
        self.open_in_explorer = event.alt
        self.set_nwo(context)
        self.filter_glob = get_glob_from_prop(self.prop)
        if self.open_in_explorer:
            return self.execute(context)
        context.window_manager.fileselect_add(self)

        return {"RUNNING_MODAL"}
    
    def draw(self, context):
        pass
    
def get_glob_from_prop(prop):
    project = get_project()
    halo1 = project is not None and project.game == 'halo1'
    match prop:
        case 'sky_path':
            return '*.sky;*.scenery'
        case 'marker_game_instance_tag_name':
            if project is not None and project.game in {'halo2', 'halo3', 'halo3odst'}:
                return ';'.join('*' + extension for extension in extensions_from_type(prop))
            return "*.biped;*.crate;*.creature;*.device_*;*.effect_sc*;*.equipment;*.giant;*.scenery;*.vehicle;*.weapon;*.prefab;*.cheap_light;*.light"
        case 'marker_decal_tag_name':
            return '*.decal' if project and project.game in {'halo1', 'halo2'} else '*.decal_system'
        case 'marker_decorator_tag_name':
            return '*.detail_object_collection' if halo1 else '*.decorator_set'
        case 'scenario_object_tag_name':
            return ';'.join('*' + extension for extension in extensions_from_type(prop))
        case 'attachment_type':
            return "*.biped;*.crate;*.creature;*.device_*;*.effect_sc*;*.equipment;*.giant;*.scenery;*.vehicle;*.weapon;*.prefab;*.cheap_light;*.light;dec*_set"
        case 'fog_appearance_tag':
            return "*.pl*parameters"
        case 'halo2_water_shader':
            return '*.shader'
        case 'marker_looping_effect':
            return "*.effect"
        case 'marker_light_cone_tag':
            return "*.light_cone"
        case 'marker_light_cone_curve':
            return "*.curve_scalar"
        case 'light_tag_override':
            return "*.light"
        case 'light_shader_reference':
            return "*.re*definition"
        case 'light_gel_reference':
            return "*.bitmap"
        case 'light_lens_flare_reference':
            return "*.lens_flare"
        case 'template_render_model':
            return "*.model;*.gbxmodel" if halo1 else "*.render_model"
        case 'template_collision_model':
            return "*.model_collision_geometry" if halo1 else "*.collision_mo*"
        case 'template_model_animation_graph':
            return "*.model_animations" if halo1 else "*.model_*_graph"
        case 'parent_animation_graph':
            return "*.model_animations" if halo1 else "*.model_*_graph"
        case 'template_physics_model':
            return "*.physics" if halo1 else "*.physics_model"
        case 'template_particle_model':
            return '*.particle_model'
        case 'template_decorator_set':
            return '*.decorator_set'
        case 'template_character' | 'template_actor' | 'template_actor_variant' | 'template_style':
            return '*.' + prop.removeprefix('template_')
        case 'template_polyart_asset':
            return '*.polyart_asset'
        case 'render_model_path':
            return "*.model;*.gbxmodel" if halo1 else "*.render_model"
        case 'shader_path':
            return "*.shader;*.shader_*" if halo1 else "*.material;*.shade*"
        case 'template_model':
            return "*.model"
        case 'template_biped':
            return "*.biped"
        case 'template_crate':
            return '*.crate'
        case 'template_creature':
            return '*.creature'
        case 'template_device_control':
            return '*.device_con*'
        case 'template_device_dispenser':
            return '*.device_d*'
        case 'template_device_machine':
            return '*.device_ma*'
        case 'template_device_terminal':
            return '*.device_te*'
        case 'template_effect_scenery':
            return '*.effect_sc*'
        case 'template_equipment':
            return '*.equipment'
        case 'template_giant':
            return '*.giant'
        case 'template_scenery':
            return '*.scenery'
        case 'template_vehicle':
            return '*.vehicle'
        case 'template_weapon':
            return '*.weapon'
        case 'template_scenario':
            return '*.scenario'
        case 'cinematic_object':
            return "*.biped;*.crate;*.creature;*.device_*;*.effect_sc*;*.equipment;*.giant;*.scenery;*.vehicle;*.weapon"
        case 'attachment_type':
            return "*.biped;*.crate;*.creature;*.device_*;*.effect_sc*;*.equipment;*.giant;*.scenery;*.vehicle;*.weapon;*.prefab;*.cheap_light;*.light;dec*_set"
        case 'cinematic_scenario':
            return '*.scenario'
        case 'animation_cmd_path':
            return "*.model_*_graph"
        case 'sound_tag' | 'female_sound_tag':
            return ';'.join('*' + extension for extension in extensions_from_type(prop))
        case 'effect':
            return "*.effect"
        case 'script_damage_tag':
            return "*.damage_effect"
        case 'script_env_bitmap':
            return "*.bitmap"
        case 'music':
            return "*.sound;*.sound_looping"
        case 'screen_effect' | 'cinematic_screen_effect':
            return "*.a*s*n_effect"
        case 'cinematic_texture_movie':
            return "*.bink"
        case 'cubemap':
            return "*.bitmap"
        case 'cinematic_transition_settings':
            return "*.cinematic_transition"
        case 'event_sound_tag':
            return "*.sound"
        case 'event_effect_tag':
            return "*.effect"
        case 'event_model':
            return "*.model"
        case _:
            return "*"
