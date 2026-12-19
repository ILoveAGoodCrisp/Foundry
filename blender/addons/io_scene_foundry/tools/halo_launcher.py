

from contextlib import nullcontext
import os
import ctypes
import json
from pathlib import Path
import bpy
from .. import utils
from ..game import sapien_launch
from ..game.remote_quick import DIFFICULTIES, difficulty_command
from ..game.reach_remote_patch import resolve_tool as get_reach_exe
import xml.etree.ElementTree as ET
from .halo1_guerilla import prepare_guerilla_config
from ..ui.bar import draw_game_launcher_pruning, draw_game_launcher_settings, game_launcher_has_pruning
from .game_launcher_options import EVENT_FILTER_GAMES, LEGACY_SETTINGS, coop_players_command, legacy_init_commands
from .tagtest_profiles import profile_items, selected_get, selected_set
from ..tags.scenario import ScenarioMetadataTag
from ..utils import (
    save_project_settings,
    get_asset_path_full,
    get_data_path,
    get_exe,
    get_launcher_props,
    get_prefs,
    get_project,
    get_project_path,
    get_scene_props,
    get_tags_path,
    has_gr2_viewer,
    is_corinth,
    nwo_asset_type,
    relative_path,
    run_ek_cmd,
    update_debug_menu,
    valid_nwo_asset,
    current_project_valid,
    addon_root,
    copy_file,
    project_game_for_mcc,
)

FOUNDRY_PLUGIN_PATH = r"bin\tools\bonobo\FoundryPlugin\FoundryPlugin.dll"
FOUNDRY_PLUGIN_SHORT_PATH = r"FoundryPlugin\FoundryPlugin.dll"
PLUGINS_XML_PATH = r"bin\tools\bonobo\plugins.bonobo.xml"

OMAHA_SOURCE_PLUGIN_PATH = r"resources\foundation\FoundryPluginOmaha.dll"
MIDNIGHT_SOURCE_PLUGIN_PATH = r"resources\foundation\FoundryPluginMidnight.dll"
GROUNDHOG_SOURCE_PLUGIN_PATH = r"resources\foundation\FoundryPluginGroundhog.dll"

OMAHA_FOUNDATION_VERSION = "1.903.0.0"
MIDNIGHT_FOUNDATION_VERSION = "1.890.0.0"
GROUNDHOG_FOUNDATION_VERSION = "1.41.0.0"

GUERILLA_GAMES = {"Halo1", "Halo2", "Halo3", "Halo3ODST"}
LEGACY_SAPIEN_GAMES = {"halo1", "halo2", "halo3", "halo3odst"}


class _VSFixedFileInfo(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint32) for name in (
        "signature", "struct_version", "file_version_ms", "file_version_ls",
        "product_version_ms", "product_version_ls", "file_flags_mask",
        "file_flags", "file_os", "file_type", "file_subtype",
        "file_date_ms", "file_date_ls",
    )]


def _file_version(path: Path) -> tuple[int, int, int, int]:
    """Read a Windows PE file version without loading Python.NET."""
    version = ctypes.windll.version
    size = version.GetFileVersionInfoSizeW(str(path), None)
    if not size:
        raise OSError(f"No version resource in {path}")
    data = ctypes.create_string_buffer(size)
    if not version.GetFileVersionInfoW(str(path), 0, size, data):
        raise ctypes.WinError()
    address = ctypes.c_void_p()
    length = ctypes.c_uint()
    if not version.VerQueryValueW(data, "\\", ctypes.byref(address), ctypes.byref(length)):
        raise ctypes.WinError()
    info = ctypes.cast(address, ctypes.POINTER(_VSFixedFileInfo)).contents
    if info.signature != 0xFEEF04BD:
        raise ValueError(f"Invalid version resource in {path}")
    return (
        info.file_version_ms >> 16,
        info.file_version_ms & 0xFFFF,
        info.file_version_ls >> 16,
        info.file_version_ls & 0xFFFF,
    )


def _version_tuple(value: str) -> tuple[int, int, int, int]:
    parts = [int(part) for part in value.split(".")]
    return tuple((parts + [0] * 4)[:4])


def _foundation_executable(project_path):
    """Prefer Bonobo when available in the editing kit."""
    if Path(project_path, "bonobo.exe").exists():
        return "bonobo.exe"
    return "Foundation.exe"


def _baboon_executable(context=None):
    prefs = get_prefs()
    if getattr(prefs, "tag_editor", "default") != "baboon":
        return None
    filepath = getattr(prefs, "baboon_path", "").strip().strip('"')
    if not filepath:
        return None
    try:
        path = Path(bpy.path.abspath(filepath)).expanduser().resolve()
        if path.suffix.lower() == ".exe" and path.is_file():
            return str(path)
    except (OSError, ValueError):
        pass
    return None


def _baboon_editing_kit(executable):
    """Find the current project's profile name in Baboon's preferences."""
    prefs_path = Path(executable).with_name("prefs.json")
    try:
        if not prefs_path.exists():
            appdata = os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming"
            prefs_path = Path(appdata, "Baboon", "prefs.json")
        prefs = json.loads(prefs_path.read_text(encoding="utf-8-sig"))
        if not isinstance(prefs, dict):
            return None
        profiles = prefs.get("editing_kit_profiles", [])
        if not isinstance(profiles, list):
            return None

        def normalise(path):
            return os.path.normcase(str(Path(path).expanduser().resolve()))

        # A kit-root Baboon profile uses the default tags folder. A custom tag
        # set needs its own matching profile, otherwise use the native editor.
        tags_path, kit_path = get_tags_path(), get_project_path()
        project_paths = [normalise(tags_path)] if tags_path else []
        if kit_path and normalise(tags_path) == normalise(Path(kit_path, 'tags')):
            project_paths.append(normalise(kit_path))
        for project_path in project_paths:
            for profile in profiles:
                if not isinstance(profile, dict):
                    continue
                root = profile.get("root")
                name = profile.get("name")
                if not isinstance(root, str) or not root.strip():
                    continue
                if not isinstance(name, str) or not name.strip():
                    continue
                if normalise(root) == project_path:
                    return name.strip()
    except (OSError, ValueError, UnicodeError):
        pass
    return None


def tag_editor_executable(context=None):
    """Return the preferred editor, falling back to the active editing kit."""
    baboon = _baboon_executable(context)
    if baboon and _baboon_editing_kit(baboon):
        return baboon
    if project_game_for_mcc(context) in GUERILLA_GAMES:
        return "guerilla.exe"
    return _foundation_executable(get_project_path())


def _run_tag_editor(launch_args, context, report, load_tags=True):
    if launch_args[0] == _baboon_executable(context):
        editing_kit = _baboon_editing_kit(launch_args[0])
        if editing_kit is None:
            report({"ERROR"}, "No matching editing kit found in Baboon's preferences")
            return False
        # Baboon accepts a single path per invocation and no EK editor switches.
        tag_paths = [relative_path(path) for path in launch_args[1:] if path] if load_tags else []
        try:
            for path in tag_paths or [get_project_path()]:
                run_ek_cmd([launch_args[0], f"-{editing_kit}", path], True)
        except OSError as error:
            report({"ERROR"}, f"Could not launch Baboon: {error}")
            return False
        return True
    if project_game_for_mcc(context) == "Halo1":
        if load_tags:
            try:
                prepare_guerilla_config(get_project_path(), launch_args[1:])
            except (OSError, ValueError) as error:
                report({"ERROR"}, f"Could not prepare Guerilla: {error}")
                return False
        launch_args = [launch_args[0]]
    run_ek_cmd(launch_args, True)
    return True


def open_tag_in_editor(tag_path, context, report):
    """Shared single-tag launch path for tag fields and material shaders."""
    executable = tag_editor_executable(context)
    launch_args = [executable]
    if executable in {"bonobo.exe", "Foundation.exe"}:
        launch_args.append("/dontloadlastopenedwindows")
    launch_args.append(str(tag_path))
    return _run_tag_editor(launch_args, context, report)


def _install_foundation_plugin(project_path, plugin_path, plugins_xml):
    try:
        foundation_path = Path(project_path, _foundation_executable(project_path))
        foundation_version = _file_version(foundation_path)
        
        match project_game_for_mcc(bpy.context):
            case 'HaloReach':
                source_plugin_path = Path(addon_root(), OMAHA_SOURCE_PLUGIN_PATH)
                if foundation_version != _version_tuple(OMAHA_FOUNDATION_VERSION):
                    return
            case 'Halo4':
                source_plugin_path = Path(addon_root(), MIDNIGHT_SOURCE_PLUGIN_PATH)
                if foundation_version != _version_tuple(MIDNIGHT_FOUNDATION_VERSION):
                    return
            case 'Halo2A':
                source_plugin_path = Path(addon_root(), GROUNDHOG_SOURCE_PLUGIN_PATH)
                if foundation_version != _version_tuple(GROUNDHOG_FOUNDATION_VERSION):
                    return
            case _:
                return
        
        if not source_plugin_path.exists():
            return
        
        update_required = False
        
        if not plugin_path.exists():
            update_required = True
        else:
            source_version = _file_version(source_plugin_path)
            version = _file_version(plugin_path)
            update_required = source_version > version
            
        if update_required:
            dir = plugin_path.parent
            
            if not dir.exists():
                dir.mkdir(parents=True, exist_ok=True)
                
            copy_file(source_plugin_path, plugin_path)
        
        tree = ET.parse(plugins_xml)
        root = tree.getroot()

        plugins = root.find("plugins")
        if plugins is None:
            return

        for container in plugins.findall("container"):
            if container.get("path") == FOUNDRY_PLUGIN_SHORT_PATH:
                return

        new_container = ET.Element("container")
        new_container.set("path", FOUNDRY_PLUGIN_SHORT_PATH)

        plugins.insert(0, new_container)

        ET.indent(tree, space="\t", level=0)

        tree.write(plugins_xml, encoding="utf-8", xml_declaration=True)
    except:
        return
    
def _disable_foundation_plugin(plugins_xml):
    try:
        tree = ET.parse(plugins_xml)
        root = tree.getroot()

        plugins = root.find("plugins")
        if plugins is None:
            return

        for container in plugins.findall("container"):
            if container.get("path") == FOUNDRY_PLUGIN_SHORT_PATH:
                plugins.remove(container)
                tree.write(plugins_xml, encoding="utf-8", xml_declaration=True)
                return
            
    except:
        return
                

def foundation_plugin_update():
    project_path = get_project_path()
    plugin_path = Path(project_path, FOUNDRY_PLUGIN_PATH)
    
    plugins_xml = Path(project_path, PLUGINS_XML_PATH)
    
    if not plugins_xml.exists():
        return
    
    if get_prefs().allow_foundation_plugin_install:
        _install_foundation_plugin(project_path, plugin_path, plugins_xml)
    else:
        _disable_foundation_plugin(plugins_xml)

class NWO_OpenFoundationTag(bpy.types.Operator):
    bl_idname = "nwo.open_foundation_tag"
    bl_label = "Open in Tag Editor"
    bl_description = "Opens the specified tag in the current project's tag editor"

    tag_path : bpy.props.StringProperty()
    
    @classmethod
    def poll(cls, context):
        return current_project_valid()

    def execute(self, context):
        full_tag_path = Path(get_tags_path(), relative_path(self.tag_path))
        if full_tag_path.exists():
            if not open_tag_in_editor(full_tag_path, context, self.report):
                return {"CANCELLED"}
        else:
            self.report({"WARNING"}, "Tag does not exist")
        return {"FINISHED"}
        

def get_tag_if_exists(asset_path, asset_name, type, extra=""):
    tag = Path(get_tags_path(), asset_path, f"{asset_name}.{type}")
    if tag.exists():
        return str(tag)
    else:
        return ""

def halo1_tag_editor_options(asset_type, scene):
    """Property, label and actual H1 tag extension, shared by UI and launcher."""
    geometry = [("open_model", "Model", "model")]
    animations = ("open_model_animation_graph", "Model Animations", "model_animations")
    if asset_type == "model":
        options = geometry + [
            ("open_collision_model", "Model Collision Geometry", "model_collision_geometry"),
            ("open_physics_model", "Physics", "physics"), animations,
        ]
        for kind in ("biped", "device_control", "device_machine", "equipment",
                     "scenery", "vehicle", "weapon"):
            if getattr(scene, "output_" + kind, False):
                options.append(("open_" + kind, kind.replace("_", " ").title(), kind))
        return options
    if asset_type == "sky":
        return geometry + [("open_sky", "Sky", "sky")]
    if asset_type == "animation":
        return [animations]
    if asset_type == "scenario":
        return [("open_scenario", "Scenario", "scenario"),
                ("open_scenario_structure_bsp", "Scenario Structure BSP", "scenario_structure_bsp")]
    return []


def _halo1_asset_tags(settings, scene, asset_type):
    paths = []
    for prop, _label, extension in halo1_tag_editor_options(asset_type, scene):
        if not getattr(settings, prop):
            continue
        if extension == "scenario_structure_bsp":
            directory = Path(get_tags_path(), scene.asset_directory)
            if settings.bsp_name:
                path = directory / f"{settings.bsp_name}.scenario_structure_bsp"
                if path.is_file():
                    paths.append(str(path))
            else:
                paths.extend(str(path) for path in sorted(directory.glob("*.scenario_structure_bsp"))
                             if path.is_file())
        else:
            extensions = ("model", "gbxmodel") if extension == "model" else (extension,)
            for tag_extension in extensions:
                path = get_tag_if_exists(scene.asset_directory, scene.asset_name, tag_extension)
                if path:
                    paths.append(path)
    if asset_type == "camera_track_set" and settings.camera_track_name:
        path = get_tag_if_exists(scene.asset_directory, settings.camera_track_name, "camera_track")
        if path:
            paths.append(path)
    return paths


def launch_tag_editor(settings, context, report):
    scene_nwo = get_scene_props()
    executable = tag_editor_executable(context)
    launch_args = [executable]
    # set the launch args
    load_tags = settings.foundation_default == "asset" and valid_nwo_asset(context)
    if load_tags:
        if executable in {"bonobo.exe", "Foundation.exe"}:
            launch_args.append("/dontloadlastopenedwindows")
        asset_path = scene_nwo.asset_directory
        asset_path_full = Path(get_tags_path(), asset_path)
        asset_name = scene_nwo.asset_name
        if project_game_for_mcc(context) == "Halo1":
            launch_args.extend(_halo1_asset_tags(settings, scene_nwo, nwo_asset_type()))
        elif nwo_asset_type() == "model":
            if settings.open_model:
                launch_args.append(get_tag_if_exists(asset_path, asset_name, "model"))
            if settings.open_render_model:
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "render_model")
                )
            if settings.open_collision_model:
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "collision_model")
                )
            if settings.open_physics_model:
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "physics_model")
                )
            if settings.open_model_animation_graph and len(bpy.data.actions) > 0:
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "model_animation_graph")
                )
            if settings.open_frame_event_list and len(bpy.data.actions) > 0 and not utils.uses_legacy_export():
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "frame_event_list")
                )

            if settings.open_biped and scene_nwo.output_biped:
                launch_args.append(get_tag_if_exists(asset_path, asset_name, "biped"))
            if settings.open_crate and scene_nwo.output_crate:
                launch_args.append(get_tag_if_exists(asset_path, asset_name, "crate"))
            if settings.open_creature and scene_nwo.output_creature:
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "creature")
                )
            if settings.open_device_control and scene_nwo.output_device_control:
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "device_control")
                )
            if (
                settings.open_device_dispenser
                and scene_nwo.output_device_dispenser
                and is_corinth()
            ):
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "device_dispenser")
                )
            if settings.open_device_machine and scene_nwo.output_device_machine:
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "device_machine")
                )
            if settings.open_device_terminal and scene_nwo.output_device_terminal:
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "device_terminal")
                )
            if settings.open_effect_scenery and scene_nwo.output_effect_scenery:
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "effect_scenery")
                )
            if settings.open_equipment and scene_nwo.output_equipment:
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "equipment")
                )
            if settings.open_giant and scene_nwo.output_giant:
                launch_args.append(get_tag_if_exists(asset_path, asset_name, "giant"))
            if settings.open_scenery and scene_nwo.output_scenery:
                launch_args.append(get_tag_if_exists(asset_path, asset_name, "scenery"))
            if settings.open_vehicle and scene_nwo.output_vehicle:
                launch_args.append(get_tag_if_exists(asset_path, asset_name, "vehicle"))
            if settings.open_weapon and scene_nwo.output_weapon:
                launch_args.append(get_tag_if_exists(asset_path, asset_name, "weapon"))

        elif nwo_asset_type() == "scenario":
            if settings.open_scenario:
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "scenario")
                )
            if settings.open_scenario_structure_bsp:
                if settings.bsp_name == "":
                    for file in asset_path_full.glob("*.scenario_structure_bsp"):
                        launch_args.append(str(file))
                else:
                    bsp = Path(asset_path_full, f"{settings.bsp_name}.scenario_structure_bsp")
                    if bsp.exists():
                        launch_args.append(str(bsp))

            if utils.get_game() == 'halo2' and settings.open_scenario_structure_lightmap:
                launch_args.extend(str(path) for path in asset_path_full.glob('*.scenario_structure_lightmap'))
            if settings.open_scenario_lightmap_bsp_data and utils.get_game() != 'halo2':
                if settings.bsp_name == "":
                    for file in asset_path_full.glob("*.scenario_lightmap_bsp_data"):
                        launch_args.append(str(file))
                else:
                    bsp = Path(asset_path_full, f"{settings.bsp_name}.scenario_lightmap_bsp_data")
                    if bsp.exists():
                        launch_args.append(str(bsp))
                        
            if settings.open_scenario_structure_lighting_info and utils.supports_game_feature('lighting_info'):
                if settings.bsp_name == "":
                    for file in asset_path_full.glob("*.scenario_structure_lighting_info"):
                        launch_args.append(str(file))
                else:
                    bsp = Path(asset_path_full, f"{settings.bsp_name}.scenario_structure_lighting_info")
                    if bsp.exists():
                        launch_args.append(str(bsp))

        elif nwo_asset_type() == "sky":
            if settings.open_model:
                launch_args.append(get_tag_if_exists(asset_path, asset_name, "model"))
            if settings.open_render_model:
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "render_model")
                )
            if settings.open_scenery:
                launch_args.append(get_tag_if_exists(asset_path, asset_name, "scenery"))

        elif nwo_asset_type() == "decorator_set":
            if settings.open_decorator_set:
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "decorator_set")
                )

        elif nwo_asset_type() == "particle_model":
            if settings.open_particle_model:
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "particle_model")
                )

        elif nwo_asset_type() == "prefab":
            if settings.open_prefab and utils.is_corinth():
                launch_args.append(get_tag_if_exists(asset_path, asset_name, "prefab"))
            if settings.open_scenario_structure_bsp:
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "scenario_structure_bsp")
                )
            if settings.open_scenario_structure_lighting_info and utils.is_corinth():
                launch_args.append(
                    get_tag_if_exists(
                        asset_path,
                        asset_name,
                        "scenario_structure_lighting_info",
                    )
                )

        elif nwo_asset_type() == "animation":
            if settings.open_model_animation_graph:
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "model_animation_graph")
                )
            if settings.open_frame_event_list and not utils.uses_legacy_export():
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "frame_event_list")
                )
                
        elif nwo_asset_type() == "camera_track_set":
            if settings.camera_track_name:
                launch_args.append(
                    get_tag_if_exists(asset_path, settings.camera_track_name, "camera_track")
                )
                
        elif nwo_asset_type() == "cinematic":
                launch_args.append(
                    get_tag_if_exists(asset_path, asset_name, "cinematic")
                )

    if executable in {"bonobo.exe", "Foundation.exe"}:
        # Install the plugin before launch and start its companion tag watcher.
        foundation_plugin_update()
    if not _run_tag_editor(launch_args, context, report, load_tags):
        return {"CANCELLED"}
    if executable in {"bonobo.exe", "Foundation.exe"}:
        run_ek_cmd([os.path.join("bin", "tools", "bonobo", "TagWatcher.exe")], True)

    return {"FINISHED"}


# Kept for callers using the old Python helper name. The Blender operator ID also
# remains nwo.launch_foundation so existing keymaps and saved workspaces continue
# to work.
launch_foundation = launch_tag_editor


def last_scenario_path(tags_root, last_scenario):
    """Resolve the project's stored scenario name, including extensionless names."""
    if not last_scenario:
        return None
    path = Path(tags_root, last_scenario)
    if not path.name:
        return None
    return path if path.suffix.lower() == '.scenario' else path.with_name(path.name + '.scenario')


def launch_game(is_sapien, settings, filepath, scene_nwo, ignore_play=False, report=None, *, start_hidden=False, return_session=False, close_with_parent=False):
    asset_path = scene_nwo.asset_directory
    asset_name = scene_nwo.asset_name
    project = get_project()
    game = project_game_for_mcc(bpy.context, project)
    legacy_game = bool(project and project.game in LEGACY_SAPIEN_GAMES)
    legacy_sapien = is_sapien and legacy_game
    main_menu = not is_sapien and settings.game_default == "main_menu"
    use_play = settings.use_play and (not legacy_game or "use_play" in LEGACY_SETTINGS[game])
    enable_haloscript = bool(project and (project.game == 'halo1' and not is_sapien or project.game in {'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'}) and settings.enable_haloscript)
    
    prefs = get_prefs()
    
    if scene_nwo.asset_type == 'model' and prefs.debug_menu_on_launch:
        update_debug_menu(asset_path, asset_name)
    
    asset_type = scene_nwo.asset_type
    if asset_type in {"scenario", "cinematic"} and settings.game_default == "asset":
        if asset_type == "scenario":
            new_filepath = get_tag_if_exists(asset_path, asset_name, "scenario")
            if new_filepath:
                filepath = new_filepath
        else:
            cin_scen_path = Path(get_tags_path(), relative_path(scene_nwo.cinematic_scenario))
            if cin_scen_path.exists() and cin_scen_path.is_file() and cin_scen_path.is_absolute():
                filepath = str(cin_scen_path)

    if main_menu:
        filepath = ""
    elif legacy_sapien:
        if settings.game_default == "last":
            last = last_scenario_path(get_tags_path(), project.last_scenario)
            filepath = str(last) if last is not None else ""
        if filepath and (not Path(filepath).is_file() or Path(filepath).suffix.lower() != '.scenario'):
            if report:
                report({'WARNING'}, 'Scenario not found; opening Sapien\'s file browser')
            filepath = ""
        if filepath and not Path(filepath).resolve().is_relative_to(Path(get_tags_path()).resolve()):
            if report:
                report({'WARNING'}, 'Scenario is outside this project\'s tags folder; opening Sapien\'s file browser')
            filepath = ""
    else:
        if not filepath or not Path(filepath).exists() or Path(filepath).suffix.lower() != ".scenario" or settings.game_default == "last":
            last = last_scenario_path(get_tags_path(), project.last_scenario)
            if last is None:
                if report:
                    report({'WARNING'}, "No scenario selected")
                return

            if not last.is_file():
                if report:
                    report({'WARNING'}, f"Tried to load last scenario but it does not exist: {last}")

                return

            filepath = str(last)
    
    play = not ignore_play and use_play
    tool_name = ('sapien_play' if play else 'sapien') if is_sapien else ('tag_play' if play else 'tag_test')
    try:
        executable = get_reach_exe(get_project_path(), tool_name, project.game) if enable_haloscript else get_exe(tool_name)
    except (OSError, ValueError) as error:
        if report:
            report({'ERROR'}, f'{error}. Disable HaloScript Connection to use the normal launcher')
            return False
        raise
    args = [executable]
    profile_patches = []
    if not is_sapien:
        from ..game.mcc_launch_profile import launch_patches
        try:
            launch_prefs = get_prefs()
            profile_patches = launch_patches(executable, project.game, tool_name, get_tags_path(),
                use_mcc=launch_prefs.mcc_profile_on_launch, report=report)
        except (OSError, ValueError, RuntimeError) as error:
            if report:
                report({'ERROR'}, str(error))
                return False
            raise
    if project and project.game == 'halo1' and not is_sapien:
        args.append('-windowed')
    sapien_plan = None
    if legacy_sapien and filepath:
        try:
            sapien_plan = sapien_launch.prepare(executable, project.game, tool_name, filepath, get_tags_path())
            if sapien_plan is None and report:
                report({'WARNING'}, 'Automatic scenario opening is unavailable for this Sapien build; using its file browser')
        except ValueError as error:
            if report:
                report({'WARNING'}, f'{error}; using Sapien\'s file browser')
        except OSError as error:
            if report:
                report({'ERROR'}, f'Could not prepare Sapien launch: {error}')
                return False
            raise
        if sapien_plan is not None:
            filepath = sapien_plan.scenario_path
            args.append(filepath)
    # Reach and later handle their scenario argument natively.
    if is_sapien and not legacy_sapien:
        args.append(filepath)

    os.chdir(get_project_path())
    # Write the init file
    init_filename = "init.txt" if legacy_game else "bonobo_init.txt"
    init_backup = str(Path(init_filename).with_stem(Path(init_filename).stem + "_old"))
    init = ""
    if not legacy_game or prefs.update_legacy_init_on_launch:
        if os.path.exists(init_filename):
            try:
                if os.path.exists(init_backup):
                    os.remove(init_backup)
                os.rename(init_filename, init_backup)
                init = init_filename
            except:
                print(f"Unable to replace {init_filename}. It is currently read only")
        else:
            init = init_filename

    if init != "":
        h4_plus = is_corinth()
        with open(init, "w") as file:
            multiplayer = False
            if not is_sapien and filepath:
                if not legacy_game or settings.coop_players > 1 or (game == "Halo3" and settings.forge):
                    multiplayer = scenario_is_multiplayer(filepath)
                if settings.coop_players > 1 and not multiplayer:
                    file.write(coop_players_command(project.game, settings.coop_players) + "\n")

            if legacy_game:
                zone_set_index = None
                if not main_menu and "initial_zone_set" in LEGACY_SETTINGS[game] and settings.initial_zone_set.strip():
                    zone_set = settings.initial_zone_set.strip()
                    try:
                        zone_set_index = int(zone_set)
                    except ValueError:
                        with ScenarioMetadataTag(path=filepath) as scenario:
                            names = scenario.zone_set_names()
                        if zone_set in names:
                            zone_set_index = names.index(zone_set)
                        elif report:
                            report({'WARNING'}, f"Zone set not found: {zone_set}")
                firefight = bool(not is_sapien and filepath and game == "Halo3ODST" and scenario_is_firefight(filepath))
                for command in legacy_init_commands(
                        game, settings, is_sapien=is_sapien, zone_set_index=zone_set_index,
                        multiplayer=multiplayer, firefight=firefight):
                    file.write(command + "\n")
            else:
                if settings.prune_globals:
                    if h4_plus:
                        file.write("prune_globals 1\n")
                    else:
                        file.write("prune_global 1\n")

                if settings.prune_globals_keep_playable:
                    if h4_plus:
                        file.write("prune_globals_keep_playable 1\n")
                    else:
                        file.write("prune_global_keep_playable 1\n")
                if settings.prune_scenario_for_environment_editing:
                    file.write("prune_scenario_for_environment_editing 1\n")
                    if settings.prune_scenario_for_environment_editing:
                        if settings.prune_scenario_for_environment_editing_keep_cinematics:
                            file.write(
                                "prune_scenario_for_environment_editing_keep_cinematics 1\n"
                            )
                        if settings.prune_scenario_for_environment_editing_keep_scenery:
                            file.write(
                                "prune_scenario_for_environment_editing_keep_scenery 1\n"
                            )
                        if settings.prune_scenario_for_environment_editing_keep_decals:
                            file.write(
                                "prune_scenario_for_environment_editing_keep_decals 1\n"
                            )
                        if settings.prune_scenario_for_environment_editing_keep_crates:
                            file.write(
                                "prune_scenario_for_environment_editing_keep_crates 1\n"
                            )
                        if settings.prune_scenario_for_environment_editing_keep_creatures:
                            file.write(
                                "prune_scenario_for_environment_editing_keep_creatures 1\n"
                            )
                        if settings.prune_scenario_for_environment_editing_keep_pathfinding:
                            if h4_plus:
                                file.write(
                                    "prune_scenario_for_environment_editing_keep_pathfinding 1\n"
                                )
                            else:
                                file.write("prune_scenario_for_environment_pathfinding 1\n")

                        if (
                            settings.prune_scenario_for_environment_editing_keep_new_decorator_block
                        ):
                            file.write(
                                "prune_scenario_for_environmnet_editing_keep_new_decorator_block 1\n"
                            )
                if settings.prune_scenario_all_lightmaps:
                    if h4_plus:
                        file.write("prune_scenario_all_lightmaps 1\n")
                    else:
                        file.write("prune_scenario_lightmaps 1\n")

                if settings.prune_all_materials_use_gray_shader:
                    if h4_plus:
                        file.write("prune_all_materials_use_gray_shader 1\n")
                    else:
                        file.write("prune_scenario_use_gray_shader 1\n")
                if settings.prune_all_material_effects:
                    if h4_plus:
                        file.write("prune_all_material_effects 1\n")
                    else:
                        file.write("prune_global_material_effects 1\n")

                if settings.prune_all_dialog_sounds:
                    if h4_plus:
                        file.write("prune_all_dialog_sounds 1\n")
                    else:
                        file.write("prune_global_dialog_sounds 1\n")

                if settings.prune_all_error_geometry:
                    if h4_plus:
                        file.write("prune_all_error_geometry 1\n")
                    else:
                        file.write("prune_error_geometry 1\n")
                # H4+ only
                if h4_plus:
                    if settings.prune_globals_use_empty:
                        file.write("prune_globals_use_empty 1\n")
                    if settings.prune_models_enable_alternate_render_models:
                        file.write("prune_models_enable_alternate_render_models 1\n")
                    if settings.prune_scenario_keep_scriptable_objects:
                        file.write("prune_scenario_keep_scriptable_objects 1\n")
                    if settings.prune_all_materials_use_default_textures:
                        file.write("prune_all_materials_use_default_textures 1\n")
                    if settings.prune_all_materials_use_default_textures_fx_textures:
                        file.write(
                            "prune_all_materials_use_default_textures_keep_fx_textures 1\n"
                        )
                    if settings.prune_facial_animations:
                        file.write("prune_facial_animations 1\n")
                    if settings.prune_first_person_animations:
                        file.write("prune_first_person_animations 1\n")
                    if settings.prune_low_quality_animations:
                        file.write("prune_low_quality_animations 1\n")
                    if settings.prune_use_imposters:
                        file.write("prune_use_imposters 1\n")
                    if settings.prune_cinematic_effects:
                        file.write("prune_cinematic_effects 1\n")
                # Reach Only
                else:
                    if settings.prune_scenario_force_solo_mode:
                        file.write("prune_scenario_force_solo_mode 1\n")
                    if settings.prune_scenario_for_environment_editing:
                        if settings.prune_scenario_for_environment_finishing:
                            file.write("prune_scenario_for_environment_finishing 1\n")
                    if settings.prune_scenario_force_single_bsp_zone_set:
                        file.write("prune_scenario_force_single_bsp_zone_set 1\n")
                    if settings.prune_scenario_force_single_bsp_zones:
                        file.write("prune_scenario_add_single_bsp_zones 1\n")
                    if settings.prune_keep_scripts:
                        file.write("pruning_keep_scripts 1\n")
                    
            
                if not is_sapien:
                    if multiplayer:
                        if settings.forge:
                            file.write('game_multiplayer sandbox\n')
                        else:
                            file.write('game_multiplayer megalo\n')
                        if settings.megalo_variant:
                            file.write(f'game_set_variant {settings.megalo_variant}\n')
                    elif filepath and scenario_is_firefight(filepath):
                        file.write('game_multiplayer survival\n')
                        if settings.megalo_variant:
                            file.write(f'game_set_variant {settings.megalo_variant}\n')
                
                    file.write(
                        f'run_game_scripts {"1" if settings.run_game_scripts else "0"}\n'
                    )
                
                if game in EVENT_FILTER_GAMES and settings.filter_debug_events:
                    # Missing firing-point evaluators are logged as AI errors.
                    file.write('events_category_display "ai" critical\n')
                    file.write('events_category_force_display "ai" critical\n')

                    if game == "HaloReach" and not is_sapien:
                        # Reach repeats stance warnings during play. Keep them visible in Sapien.
                        file.write('events_category_display "animation:stances" error\n')
                        file.write('events_category_force_display "animation:stances" error\n')

                if not settings.show_debugging:
                    file.write('error_geometry_hide_all\n')
                    file.write('events_enabled 0\n')
                    file.write('ai_hide_actor_errors 1\n')
                    file.write('terminal_render 0\n')
                    file.write('console_status_string_render 0\n')
                    file.write('events_debug_spam_render 0\n')

                if settings.initial_zone_set != "":
                    file.write(f"game_initial_zone_set {settings.initial_zone_set}\n")
                elif settings.initial_bsp != "" and h4_plus:
                    file.write(f"game_initial_BSP {settings.initial_bsp}\n")

                if settings.insertion_point_index > -1:
                    file.write(
                        f"game_insertion_point_set {settings.insertion_point_index}\n"
                    )

                if settings.enable_firefight and h4_plus:
                    file.write(f"game_firefight {settings.enable_firefight}\n")
                    if settings.firefight_mission == "":
                        file.write(f'game_set_variant "midnight_firefight_firefight"\n')
                    else:
                        file.write(f'game_set_variant "{settings.firefight_mission}"\n')
                    
                if settings.never_instance_imposter:
                    file.write(f"render_debug_instance_imposter_never 1\n")
                if settings.never_object_imposter:
                    file.write(f"render_debug_object_imposter_never 1\n")

            if not is_sapien:
                file.write(difficulty_command(project.game, settings.difficulty) + "\n")


            if settings.custom_functions != "":
                try:
                    for line in bpy.data.texts[settings.custom_functions].lines:
                        file.write(f"{line.body}\n")
                except:
                    if os.path.exists(f"{settings.custom_functions}.txt"):
                        with open(
                            f"{settings.custom_functions}.txt", "r"
                        ) as custom_init:
                            new_lines = custom_init.readlines()

                        for line in new_lines:
                            file.write(f"{line}\n")
                    else:
                        file.write(f"{settings.custom_functions}\n")
                        
                        
            if not is_sapien and filepath:
                start_command = "map_name" if project and project.game == "halo1" else "game_start"
                file.write(
                    f'{start_command} "{str(Path(relative_path(filepath)).with_suffix(""))}"\n'
                )

    # write last scenario to project
    if project and filepath:
        project.last_scenario = str(Path(relative_path(filepath)).with_suffix(''))
        try:
            save_project_settings(project)
        except (OSError, ValueError) as error:
            if report:
                report({'WARNING'}, f'Could not save last scenario: {error}')

    try:
        launch_options = {'background_tool': tool_name} if settings.run_in_background else {}
        if is_sapien and project.game == 'halo1':
            launch_options['h1_tag_reload'] = getattr(settings, 'h1_tag_reload', True)
        if sapien_plan is not None:
            launch_options['sapien_plan'] = sapien_plan
        launch_options['version_tool'] = tool_name
        if profile_patches:
            launch_options['tagtest_profile_patches'] = profile_patches
        if project.game in {'reach', 'halo4'} and tool_name in {'tag_test', 'sapien'}:
            launch_options['snapshot_tool'] = tool_name
        if (project.game in {'halo4', 'halo2a'} and tool_name in {'tag_test', 'sapien'}
                and getattr(settings, 'player_grabs', True)):
            launch_options['grab_tool'] = tool_name
        if not is_sapien:
            launch_options.update(mouse_tool=tool_name,
                                  start_mouse_unlocked=settings.start_mouse_unlocked)
            if project.game == 'reach' and getattr(settings, 'reach_font_scale', 1.0) != 1.0:
                launch_options['reach_font_scale'] = getattr(settings, 'reach_font_scale', 1.0)
        if enable_haloscript:
            if start_hidden:launch_options['start_hidden']=True
            if close_with_parent:launch_options['close_with_parent']=True
            launch_options['reach_remote'] = True
        checkpoint = nullcontext()
        if project.game == 'halo1' and tool_name == 'tag_test' and getattr(settings, 'h1_fresh_save', False):
            from .halo1_tagtest_save import fresh_save
            checkpoint = fresh_save()
        with checkpoint as backup:
            session = run_ek_cmd(args, True, **launch_options)
        if backup is not None:
            print(f'--- Backed up the Halo 1 Tag Test save to {backup}')
        if enable_haloscript:
            bpy.context.window_manager.nwo_haloscript.session = str(session.pid)
            if report:
                source = Path(session.executable)
                if source.parent == Path(get_project_path()).resolve():
                    source = source.name
                report({'INFO'}, f'Launched {source}; HaloScript bridge will connect when loading finishes')
    except (OSError, ValueError, RuntimeError) as error:
        if report:
            options = []
            if enable_haloscript:
                options.append('HaloScript Connection')
            if settings.run_in_background:
                options.append('Run in Background')
            if 'grab_tool' in launch_options:
                options.append('Biped and Crate Grabs')
            if is_sapien and project.game == 'halo1' and getattr(settings, 'h1_tag_reload', True):
                options.append('Reload H1 Tags in Sapien')
            if not is_sapien and settings.start_mouse_unlocked:
                options.append('Start with Mouse Unlocked')
            hint = f". Try turning off {' and '.join(options)} for an unsupported tool build" if options else ''
            if not is_sapien and project.game == 'reach' and getattr(settings, 'reach_font_scale', 1.0) != 1.0:
                hint += '. Debug Font Scale can be reset to 1.0'
            report({'ERROR'}, f'Could not launch tool: {error}{hint}')
            return False
        raise
    if legacy_sapien and sapien_plan is None and prefs.copy_scenario_path_on_sapien_launch and filepath:
        scenario_path = Path(filepath)
        if scenario_path.is_file() and scenario_path.suffix.lower() == ".scenario":
            full_path = str(scenario_path.resolve())
            bpy.context.window_manager.clipboard = full_path
            if report:
                report({'INFO'}, f"Copied scenario tag path to clipboard: {full_path}")
    return session if return_session and enable_haloscript else True

def open_file_explorer_default(is_tags, tags_dir, data_dir):
    if is_tags:
        os.startfile(tags_dir)
    else:
        os.startfile(data_dir)

def open_file_explorer(type, is_tags, scene_nwo):
    tags_dir = get_tags_path()
    data_dir = get_data_path()
    if type == "asset":
        asset_path = scene_nwo.asset_directory
        if valid_nwo_asset():
            asset_folder = Path(tags_dir if is_tags else data_dir, asset_path)
            if asset_folder.is_dir():
                return os.startfile(asset_folder)
            return open_file_explorer_default(is_tags, tags_dir, data_dir)

    if type == "asset" or type == "blend":
        blend_folder = os.path.dirname(bpy.data.filepath)
        if not blend_folder.startswith(data_dir):
            return open_file_explorer_default(is_tags, tags_dir, data_dir)
        
        relative = blend_folder.replace(data_dir, "")
        if is_tags:
            folder_path = str(Path(tags_dir, relative))
            folder_path2 = os.path.dirname(folder_path)
            folder_path3 = os.path.dirname(folder_path2)
            if os.path.exists(folder_path):
                return os.startfile(folder_path)
            elif os.path.exists(folder_path2):
                return os.startfile(folder_path2)
            elif os.path.exists(folder_path3):
                return os.startfile(folder_path3)
            else:
                return open_file_explorer_default(is_tags, tags_dir, data_dir)
        
        elif Path(data_dir, relative).exists():
            return os.startfile(Path(data_dir, relative))
            
        
    return open_file_explorer_default(is_tags, tags_dir, data_dir)


class NWO_MaterialGirl(bpy.types.Operator):
    bl_label = "Material Viewer"
    bl_idname = "nwo.open_matman"
    
    @classmethod
    def poll(cls, context):
        return current_project_valid()

    def execute(self, context):
        project_path = get_project_path()
        launch_args = [os.path.join(project_path, _foundation_executable(project_path))]
        launch_args.append("/pluginset:matman")
        run_ek_cmd(launch_args, True)
        run_ek_cmd(["bin\\tools\\bonobo\\TagWatcher.exe"], True)
        return {'FINISHED'}

def scenario_is_multiplayer(scenario_path):
    with ScenarioMetadataTag(path=scenario_path) as scenario:
        scenario_type = scenario.scenario_type()
        
    return scenario_type == 1

def scenario_is_firefight(scenario_path):
    with ScenarioMetadataTag(path=scenario_path) as scenario:
        return scenario.survival_mode()
    
class NWO_HaloLauncher_Foundation(bpy.types.Operator):
    """Launches the current project's tag editor"""

    bl_idname = "nwo.launch_foundation"
    bl_label = "Tag Editor"
    
    @classmethod
    def poll(cls, context):
        return current_project_valid()

    def execute(self, context):
        return launch_tag_editor(get_launcher_props(), context, self.report)


class NWO_HaloLauncher_Data(bpy.types.Operator):
    """Opens the Data Folder"""

    bl_idname = "nwo.launch_data"
    bl_label = "Data"
    
    @classmethod
    def poll(cls, context):
        return current_project_valid()

    def execute(self, context):
        scene_nwo_halo_launcher = get_launcher_props()

        open_file_explorer(
            scene_nwo_halo_launcher.explorer_default,
            False,
            get_scene_props()
        )
        
        return {'FINISHED'}


class NWO_HaloLauncher_Tags(bpy.types.Operator):
    """Opens the Tags Folder"""

    bl_idname = "nwo.launch_tags"
    bl_label = "Tags"
    
    @classmethod
    def poll(cls, context):
        return current_project_valid()

    def execute(self, context):
        scene_nwo_halo_launcher = get_launcher_props()

        open_file_explorer(
            scene_nwo_halo_launcher.explorer_default,
            True,
            get_scene_props()
        )
        
        return {'FINISHED'}
        
class NWO_HaloLauncher_Granny(bpy.types.Operator):
    bl_idname = "nwo.launch_granny_viewer"
    bl_label = "Open GR2 File"
    
    @classmethod
    def poll(cls, context):
        return has_gr2_viewer()
    
    filepath: bpy.props.StringProperty(
        name="GR2 File", description="Path to a gr2 file", subtype="FILE_PATH"
    )
    
    filter_glob: bpy.props.StringProperty(
        default="*.gr2",
        options={"HIDDEN"},
        maxlen=1024,
    )

    def execute(self, context):
        os.startfile(Path(get_prefs().granny_viewer_path.strip("""'\" """)).with_suffix(".exe"), arguments=f'"{self.filepath}"')
        return {'FINISHED'}
    
    def invoke(self, context, _):
        single_animation = nwo_asset_type() == 'single_animation'
        if single_animation or valid_nwo_asset():
            if single_animation:
                self.filepath = str(Path(bpy.data.filepath).parent)
            else:
                self.filepath = get_asset_path_full()
        
            models = Path(self.filepath, "export", "models")
            if models.exists():
                self.filepath = str(models)
                
            self.filepath += os.sep
        
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

def _live_view_launch(operator,context,sapien,*,invoke=False):
    """The existing tool buttons share one opt-in Blender launch mode."""
    from .. import features
    settings = get_launcher_props()
    if (not features.LIVE_VIEW or not settings.live_view
            or (sapien and not features.REACH_SAPIEN_LIVE_VIEW)
            or (not sapien and settings.game_default == 'main_menu')):
        return None
    from . import game_view
    from .scenario.workspaces import main_view
    project=get_project()
    if project is None or project.game not in game_view.SUPPORTED_GAMES or sapien and project.game!='reach':
        operator.report({'ERROR'},'Sapien Live View currently supports Reach only' if sapien else 'Live View is not available for this game')
        return {'CANCELLED'}
    area=context.area if context.area and context.area.type=='VIEW_3D' else main_view(context.screen)
    if area is None:
        operator.report({'ERROR'},'Open a 3D viewport to launch Live View');return {'CANCELLED'}
    region=next(r for r in area.regions if r.type=='WINDOW')
    options=dict(from_bar=True,host='SAPIEN' if sapien else 'TAGTEST')
    if not invoke:options['filepath']=operator.filepath
    try:
        with context.temp_override(area=area,region=region):
            return bpy.ops.nwo.game_view_launch('INVOKE_DEFAULT' if invoke else 'EXEC_DEFAULT',**options)
    except RuntimeError as exc:
        operator.report({'ERROR'},str(exc));return {'CANCELLED'}


class NWO_HaloLauncher_Sapien(bpy.types.Operator):
    """Opens Sapien"""

    bl_idname = "nwo.launch_sapien"
    bl_label = "Sapien"

    filter_glob: bpy.props.StringProperty(
        default="*.scenario",
        options={"HIDDEN"},
    )

    filepath: bpy.props.StringProperty(
        name="filepath",
        description="Set path for the scenario",
        subtype="FILE_PATH",
    )
    
    ignore_play: bpy.props.BoolProperty(options={'SKIP_SAVE'})
    
    @classmethod
    def poll(cls, context):
        return current_project_valid()

    @classmethod
    def description(cls,context,properties):
        from .. import features
        if (features.LIVE_VIEW and features.REACH_SAPIEN_LIVE_VIEW and utils.get_game() == 'reach'
                and getattr(get_launcher_props(), 'live_view', False)):
            return 'Open the scenario in Blender editor mode using Sapien'
        return 'Open the scenario in Sapien'

    def execute(self, context):
        live=_live_view_launch(self,context,True)
        if live is not None:return live
        scene_nwo_halo_launcher = get_launcher_props()
        launched = launch_game(True, scene_nwo_halo_launcher, self.filepath.lower(), get_scene_props(), self.ignore_play, self.report)
        return {'FINISHED'} if launched else {'CANCELLED'}

    def invoke(self, context, event):
        live=_live_view_launch(self,context,True,invoke=True)
        if live is not None:return live
        scene_nwo_halo_launcher = get_launcher_props()
        scene_nwo = get_scene_props()
        if scene_nwo_halo_launcher.game_default == "last":
            self.filepath = ""
            return self.execute(context)
        if (
            scene_nwo_halo_launcher.game_default in {"default", "main_menu"}
            or not scene_nwo.is_valid_asset
            or scene_nwo.asset_type not in {'cinematic', 'scenario'}
        ):
            self.filepath = get_tags_path() + os.sep
            context.window_manager.fileselect_add(self)
            return {"RUNNING_MODAL"}
        else:
            self.filepath = ""
            return self.execute(context)
        
    def draw(self, context):
        layout = self.layout
        scene_nwo_launcher = get_launcher_props()
        draw_game_launcher_settings(scene_nwo_launcher, layout, is_sapien=True)
        if game_launcher_has_pruning(context):
            box = layout.box()
            box.label(text="Pruning")
            draw_game_launcher_pruning(scene_nwo_launcher, box)
        

class NWO_HaloLauncher_TagTest(bpy.types.Operator):
    """Opens Tag Test"""

    bl_idname = "nwo.launch_tagtest"
    bl_label = "Tag Test"

    filter_glob: bpy.props.StringProperty(
        default="*.scenario",
        options={"HIDDEN"},
    )

    filepath: bpy.props.StringProperty(
        name="filepath",
        description="Set path for the scenario",
        subtype="FILE_PATH",
    )
    
    ignore_play: bpy.props.BoolProperty(options={'SKIP_SAVE'})
    
    @classmethod
    def poll(cls, context):
        return current_project_valid()

    @classmethod
    def description(cls,context,properties):
        from .. import features
        settings = get_launcher_props()
        if settings.game_default == 'main_menu':
            return 'Open the Tag Test main menu'
        if features.LIVE_VIEW and settings.live_view:
            return 'Open TagTest Live View in Blender. Use Play Game to take control'
        return 'Open the scenario in TagTest'

    def execute(self, context):
        live=_live_view_launch(self,context,False)
        if live is not None:return live
        scene_nwo = get_scene_props()
        scene_nwo_halo_launcher = get_launcher_props()
        launched = launch_game(False, scene_nwo_halo_launcher, self.filepath.lower(), scene_nwo, self.ignore_play, self.report)
        return {'FINISHED'} if launched else {'CANCELLED'}

    def invoke(self, context, event):
        live=_live_view_launch(self,context,False,invoke=True)
        if live is not None:return live
        scene_nwo = get_scene_props()
        scene_nwo_halo_launcher = get_launcher_props()
        if scene_nwo_halo_launcher.game_default == "main_menu":
            self.filepath = ""
            return self.execute(context)
        if (
            scene_nwo_halo_launcher.game_default == "default"
            or not scene_nwo.is_valid_asset
            or scene_nwo.asset_type not in {'cinematic', 'scenario'}
        ):
            self.filepath = get_tags_path() + os.sep
            context.window_manager.fileselect_add(self)
            return {"RUNNING_MODAL"}
        else:
            self.filepath = ""
            return self.execute(context)
        
    def draw(self, context):
        layout = self.layout
        scene_nwo_launcher = get_launcher_props()
        draw_game_launcher_settings(scene_nwo_launcher, layout)
        if game_launcher_has_pruning(context):
            box = layout.box()
            box.label(text="Pruning")
            draw_game_launcher_pruning(scene_nwo_launcher, box)


class NWO_HaloLauncherPropertiesGroup(bpy.types.PropertyGroup):
    live_view:bpy.props.BoolProperty(name='Live View',default=False,
        description='Open supported game previews in the Blender viewport')
    explorer_default: bpy.props.EnumProperty(
        name="Folder",
        default="asset",
        options=set(),
        items=[("default", "Root", ""), ("asset", "Asset", ""), ("blend", "Blend", "")],
    )

    foundation_default: bpy.props.EnumProperty(
        name="Tags",
        description="Select whether the tag editor should use its default workspace, or open the selected asset tags",
        default="asset",
        options=set(),
        items=[
            ("last", "Default", ""),
            ("asset", "Asset", ""),
        ],
    )

    game_default: bpy.props.EnumProperty(
        name="Scenario",
        description="Choose what to open when launching Sapien, Tag Test, or Live View",
        default="asset",
        options=set(),
        items=[
            ("default", "Browse", "Choose a scenario to open"),
            ("asset", "Asset", "Opens the current asset's scenario. Sapien builds without automatic opening use their file browser"),
            ("last", "Last", "Opens the last scenario selected for the current project"),
            ("main_menu", "Main Menu", "Open the standalone Tag Test main menu. Sapien opens the scenario browser"),
        ],
    )

    open_model: bpy.props.BoolProperty(
        name="Model",
        default=True,
        options=set(),
    )

    open_render_model: bpy.props.BoolProperty(options=set(), name="Render Model")

    open_collision_model: bpy.props.BoolProperty(options=set(), name="Collision Model")

    open_physics_model: bpy.props.BoolProperty(options=set(), name="Physics Model")

    open_model_animation_graph: bpy.props.BoolProperty(
        options=set(), name="Model Animation Graph"
    )

    open_frame_event_list: bpy.props.BoolProperty(options=set(), name="Frame Event List")

    open_biped: bpy.props.BoolProperty(options=set(), name="Biped")

    open_crate: bpy.props.BoolProperty(options=set(), name="Crate")

    open_creature: bpy.props.BoolProperty(options=set(), name="Creature")

    open_device_control: bpy.props.BoolProperty(options=set(), name="Device Control")

    open_device_dispenser: bpy.props.BoolProperty(options=set(), name="Device Dispenser")

    open_device_machine: bpy.props.BoolProperty(options=set(), name="Device Machine")

    open_device_terminal: bpy.props.BoolProperty(options=set(), name="Device Terminal")

    open_effect_scenery: bpy.props.BoolProperty(options=set(), name="Effect Scenery")

    open_equipment: bpy.props.BoolProperty(options=set(), name="Equipment")

    open_giant: bpy.props.BoolProperty(options=set(), name="Giant")

    open_scenery: bpy.props.BoolProperty(options=set(), name="Scenery")

    open_sky: bpy.props.BoolProperty(options=set(), name="Sky", default=True)

    open_vehicle: bpy.props.BoolProperty(options=set(), name="Vehicle")

    open_weapon: bpy.props.BoolProperty(options=set(), name="Weapon")

    open_scenario: bpy.props.BoolProperty(options=set(), name="Scenario", default=True)

    open_prefab: bpy.props.BoolProperty(options=set(), name="Prefab", default=True)

    open_particle_model: bpy.props.BoolProperty(
        options=set(), name="Particle Model", default=True
    )

    open_decorator_set: bpy.props.BoolProperty(options=set(), name="Decorator Set", default=True)
    
    def camera_track_items(self, context):
        items = []
        actions = [a for a in bpy.data.actions if a.use_frame_range]
        for a in actions:
            items.append((a.name, a.name, ''))
            
        return items
    
    camera_track_name: bpy.props.EnumProperty(
        options=set(),
        name="Camera Track",
        description="The camera track tag to open",
        items=camera_track_items, 
    )
    
    def bsp_name_items(self, context):
        items = []
        scene_nwo = get_scene_props()
        bsps = [b.name for b in scene_nwo.regions_table if b.name.lower() != "shared"]
        for b in bsps:
            items.append((b, b, ''))
            
        return items

    bsp_name: bpy.props.EnumProperty(
        options=set(),
        name="BSP",
        description="The BSP tag to open",
        items=bsp_name_items,
    )

    open_scenario_structure_bsp: bpy.props.BoolProperty(
        options=set(),
        name="BSP",
    )

    open_scenario_lightmap_bsp_data: bpy.props.BoolProperty(
        options=set(),
        name="Lightmap Data",
    )

    open_scenario_structure_lightmap: bpy.props.BoolProperty(options=set(), name="Lightmap")

    open_scenario_structure_lighting_info: bpy.props.BoolProperty(
        options=set(),
        name="Lightmap Info",
    )

    ##### game launch #####

    tagtest_profile: bpy.props.EnumProperty(
        name='Player Profile', description='Saved player name, armor, and colors applied on this game\'s TagTest or TagPlay launch',
        items=profile_items, get=selected_get, set=selected_set, options=set(),
    )

    reach_font_scale: bpy.props.FloatProperty(
        name="Debug Font Scale",
        description="Scale Reach TagTest and Tag Play's default monospace debug text, including the animation debugger. 1.0 is the original size. Applies on the next launch; large values can crowd debug panels",
        default=1.0,
        min=1.0,
        max=4.0,
        step=25,
        precision=2,
    )

    start_mouse_unlocked: bpy.props.BoolProperty(
        name="Start with Mouse Unlocked",
        description="Launch TagTest without capturing the mouse. Click inside its game window or press Ctrl+M to capture it; Ctrl+M releases it again. Applies to TagTest and Tag Play",
        default=True,
    )

    run_in_background: bpy.props.BoolProperty(
        name="Run in Background",
        description="Keep Sapien and tag test running when unfocused using a memory patch at launch. No HaloScript command is executed. Uncheck to keep the tool's normal behaviour",
        default=True,
    )

    player_grabs: bpy.props.BoolProperty(
        name="Biped and Crate Grabs",
        description="Restore player grab interactions in Halo 4 and H2AMP TagTest and Sapien. "
                    "Requires configured grab seats or grabbable crates and matching animation graphs. "
                    "Applies in memory on the next launch. Play variants are excluded",
        default=True,
    )

    enable_haloscript: bpy.props.BoolProperty(
        name="HaloScript Connection",
        description="Connect Blender to verified Halo 1 TagTest or Halo 2, Halo 3, ODST, Reach, Halo 4 and 2AMP tools. Reach also receives its loop_it fix",
        default=True,
    )

    h1_fresh_save: bpy.props.BoolProperty(
        name="Start with a Fresh Save",
        description="Back up the active Halo 1 profile's savegame.bin so Tag Test can start fresh. "
                    "Each launch replaces the previous Foundry backup",
        default=False,
    )

    h1_tag_reload: bpy.props.BoolProperty(
        name="Reload H1 Tags in Sapien",
        description="Watch loaded shaders, sound environments and the active structure BSP while Blender is running. "
                    "BSP refresh skips unsaved BSP edits and clears affected selections. Applies to newly launched H1 Sapien sessions",
        default=True,
    )

    use_play : bpy.props.BoolProperty(
        name="Use Play Variant",
        description="Launches sapien_play / tag_play instead. These versions have less debug information and should load faster",
    )

    difficulty: bpy.props.EnumProperty(
        name="Difficulty",
        description="Starting difficulty for Tag Test, Tag Play, and Live View",
        items=tuple((name, name.title(), "") for name in DIFFICULTIES),
        default="normal",
    )

    coop_players: bpy.props.IntProperty(
        name="Co-op Players",
        description="Total players to spawn in a co-op scenario, including the first player. Halo 1 and Halo 2 use up to two players",
        default=1,
        min=1,
        max=4,
    )

    run_game_scripts: bpy.props.BoolProperty(
        options=set(),
        description="Runs all startup, dormant, and continuous scripts on map load",
        name="TagTest Run Scripts",
        default=True,
    )
    
    forge: bpy.props.BoolProperty(
        name="TagTest Load Forge",
        description="Open the scenario with the Forge gametype loaded if the scenario type is set to multiplayer"
    )
    
    megalo_variant: bpy.props.StringProperty(
        name="Megalo Variant",
        description="Name of the megalo variant to load",
    )
    
    show_debugging: bpy.props.BoolProperty(
        name="Show Debugging/Errors",
        description="If disabled, will turn off debugging text spew and error geometry",
        default=True,
    )

    filter_debug_events: bpy.props.BoolProperty(
        name="Filter Debug Events",
        description="Reduce on-screen AI event spam and Reach Tag Test stance warnings",
        default=True,
    )
    
    never_instance_imposter: bpy.props.BoolProperty(
        name="Never Use Instance Imposters",
        description="Forces instances to render fully without ever switching to their imposter model",
    )
    
    never_object_imposter: bpy.props.BoolProperty(
        name="Never Use Object Imposters",
        description="Forces objects to render fully without ever switching to their imposter model",
    )

    prune_globals: bpy.props.BoolProperty(
        options=set(),
        description="Strips all player information, global materials, grenades and powerups from the globals tag, as well as interface global tags. Don't use this if you need the game to be playable",
        name="Globals",
    )

    prune_globals_keep_playable: bpy.props.BoolProperty(
        options=set(),
        description="Strips player information (keeping one single player element), global materials, grenades and powerups. Keeps the game playable.",
        name="Globals (Keep Playable)",
    )

    prune_globals_use_empty: bpy.props.BoolProperty(
        options=set(),
        description="Uses global_empty.globals instead of globals.globals",
        name="Globals Use Empty",
    )

    prune_models_enable_alternate_render_models: bpy.props.BoolProperty(
        options=set(),
        description="Allows tag build to use alternative render models specified in the .model",
        name="Allow Alternate Render Models",
    )

    prune_scenario_keep_scriptable_objects: bpy.props.BoolProperty(
        options=set(),
        description="Attempts to run scripts while pruning",
        name="Keep Scriptable Objects",
    )

    prune_scenario_for_environment_editing: bpy.props.BoolProperty(
        options=set(),
        description="Removes everything but the environment: Weapons, vehicles, bipeds, equipment, cinematics, AI, etc",
        name="Prune for Environment Editing",
    )

    prune_scenario_for_environment_editing_keep_cinematics: bpy.props.BoolProperty(
        options=set(),
        description="Supersedes prune_scenario_for_environment_editing, with the inclusion of cutscene flags and cinematics",
        name="Keep Cinematics",
    )

    prune_scenario_for_environment_editing_keep_scenery: bpy.props.BoolProperty(
        options=set(),
        description="Supersedes prune_scenario_for_environment_editing, with the inclusion of scenery",
        name="Keep Scenery",
    )

    prune_scenario_for_environment_editing_keep_decals: bpy.props.BoolProperty(
        options=set(),
        description="Supersedes prune_scenario_for_environment_editing, with the inclusion of decals",
        name="Keep Decals",
    )

    prune_scenario_for_environment_editing_keep_crates: bpy.props.BoolProperty(
        options=set(),
        description="Supersedes prune_scenario_for_environment_editing, with the inclusion of crates",
        name="Keep Crates",
    )

    prune_scenario_for_environment_editing_keep_creatures: bpy.props.BoolProperty(
        options=set(),
        description="Supersedes prune_scenario_for_environment_editing, with the inclusion of creatures",
        name="Keep Creatures",
    )

    prune_scenario_for_environment_editing_keep_pathfinding: bpy.props.BoolProperty(
        options=set(),
        description="Supersedes prune_scenario_for_environment_editing, with the inclusion of pathfinding",
        name="Keep Pathfinding",
    )

    prune_scenario_for_environment_editing_keep_new_decorator_block: bpy.props.BoolProperty(
        options=set(),
        description="Supersedes prune_scenario_for_environment_editing, with the inclusion of decorators",
        name="Keep Decorators",
    )

    prune_scenario_all_lightmaps: bpy.props.BoolProperty(
        options=set(),
        description="Loads the scenario without lightmaps",
        name="Prune Lightmaps",
    )

    prune_all_materials_use_gray_shader: bpy.props.BoolProperty(
        options=set(),
        description="Replaces all shaders in the scene with a gray shader, allowing designers to load larger zone sets (the game looks gray, but without artifacts)",
        name="Use Gray Shader",
    )

    prune_all_materials_use_default_textures: bpy.props.BoolProperty(
        options=set(),
        description="Replaces all material textures in the scene with the material shader's default, allowing designers to load larger zone sets",
        name="Use Default Textures",
    )

    prune_all_materials_use_default_textures_fx_textures: bpy.props.BoolProperty(
        options=set(),
        description="Loads only material textures related to FX, all other material textures will show up as the shader's default",
        name="Include FX materials",
    )

    prune_all_material_effects: bpy.props.BoolProperty(
        options=set(),
        description="Loads the scenario without material effects",
        name="Prune Material Effects",
    )

    prune_all_dialog_sounds: bpy.props.BoolProperty(
        options=set(),
        description="Removes all dialog sounds referenced in the globals tag",
        name="Prune Dialog Sounds",
    )

    prune_all_error_geometry: bpy.props.BoolProperty(
        options=set(),
        description="If you're working on geometry and don't need to see the (40+ MB of) data that gets loaded in tags then you should enable this command",
        name="Prune Error Geometry",
    )

    prune_facial_animations: bpy.props.BoolProperty(
        options=set(),
        description="Skips loading the PCA data for facial animations",
        name="Prune Facial Animations",
    )

    prune_first_person_animations: bpy.props.BoolProperty(
        options=set(),
        description="Skips laoding the first-person animations",
        name="Prune First Person Animations",
    )

    prune_low_quality_animations: bpy.props.BoolProperty(
        options=set(),
        description="Use low-quality animations if they are available",
        name="Use Low Quality Animations",
    )

    prune_use_imposters: bpy.props.BoolProperty(
        options=set(),
        description="Uses imposters if they available",
        name="Use Imposters only",
    )

    prune_cinematic_effects: bpy.props.BoolProperty(
        options=set(),
        description="Skips loading and player cinematic effects",
        name="Prune Cinematic Effects",
    )
    # REACH Only prunes
    prune_scenario_force_solo_mode: bpy.props.BoolProperty(
        options=set(),
        description="Forces the map to be loaded in solo mode even if it is a multiplayer map. The game will look for a solo map spawn point",
        name="Force Solo Mode",
    )

    prune_scenario_for_environment_finishing: bpy.props.BoolProperty(
        options=set(),
        description="Supersedes prune_scenario_for_environment_editing, with the inclusion of decals, scenery, crates and decorators",
        name="Prune Finishing",
    )

    prune_scenario_force_single_bsp_zone_set: bpy.props.BoolProperty(
        options=set(),
        description="Removes all but the first BSP from the initial zone set. Ensures that the initial zone set will not crash on load due to low memory",
        name="Prune Zone Sets",
    )

    prune_scenario_force_single_bsp_zones: bpy.props.BoolProperty(
        options=set(),
        description="Add single bsp zone sets (for each BSP) to the debug menu",
        name="Single BSP zone sets",
    )

    prune_keep_scripts: bpy.props.BoolProperty(
        options=set(),
        description="Attempts to run scripts while pruning",
        name="Keep Scripts",
    )
    # Other
    enable_firefight: bpy.props.BoolProperty(options=set(), name="Enable Spartan Ops")

    firefight_mission: bpy.props.StringProperty(
        options=set(),
        name="Spartan Ops Mission",
        description="Set the string that matches the spartan ops mission that should be loaded",
        default="",
    )

    insertion_point_index: bpy.props.IntProperty(
        options=set(),
        name="Insertion Point",
        default=-1,
        min=-1,
        soft_max=4,
    )

    initial_zone_set: bpy.props.StringProperty(
        options=set(),
        name="Zone Set",
        description="Opens the scenario to the zone set specified. This should match a zone set defined in the .scenario tag",
    )

    initial_bsp: bpy.props.StringProperty(
        options=set(),
        name="BSP",
        description="Opens the scenario to the bsp specified. This should match a bsp name in your blender scene",
    )

    custom_functions: bpy.props.StringProperty(
        options=set(),
        name="Custom",
        description="Name of Blender blender text editor file to get custom init lines from. If no such text exists, instead looks in the root editing kit for an init.txt with this name. If this doesn't exist, then the actual text is used instead",
        default="",
    )
    
