bl_info = {
    "name": "Halo Tag Export",
    "author": "Crisp",
    "version": (1, 0, 0),
    "blender": (4, 0, 0),
    "location": "File > Export",
    "category": "Export",
    "description": "Asset Exporter and Toolset for Halo Reach, Halo 4, and Halo 2 Anniversary Multiplayer",
}

from contextlib import suppress
from pathlib import Path
import bpy
from bpy.props import StringProperty
from bpy.types import Operator
from os.path import exists as file_exists
from os import path
import time
import os
import ctypes
import traceback
import subprocess
from ..exceptions import ExportCancelled

from bpy_extras.io_utils import ExportHelper

from ..tools.refresh_cinematic_controls import add_controls_to_debug_menu

from ..tools.asset_types import AssetType, is_camera_animation_graph

from ..tools.camera_track_sync import export_current_action_as_camera_track
from ..tags.polyart import export_polyart

from .imposter_flags import export_imposter_flags
from .process import ExportScene
from .settings import print_export_settings

from ..icons import get_icon_id, get_icon_id_in_directory
from ..ui.bar import NWO_MT_ProjectChooserMenuDisallowNew, draw_halo1_lightmap_settings, draw_halo1_model_type

from ..utils import (
    clean_text,
    get_asset_path_full,
    get_data_path,
    get_asset_info,
    get_prefs,
    get_project_path,
    get_tool_path,
    human_time,
    is_corinth,
    print_error,
    print_section,
    print_warning,
    update_debug_menu,
    validate_ek,
)
from .. import foundry_output, utils

# export keywords
process = {}

# lightmapper_run_once = False
sidecar_read = False

sidecar_path = ""

def menu_func_export(self, context):
    self.layout.operator(NWO_ExportScene.bl_idname, text="Halo Foundry Export")


def _prefab_has_active_collection(layer: bpy.types.LayerCollection, active_collections: set[bpy.types.Collection]) -> bool:
    if layer.exclude or not layer.is_visible or layer.collection.nwo.type == 'exclude':
        return False
    return layer.collection in active_collections or any(
        _prefab_has_active_collection(child, active_collections) for child in layer.children
    )


def _is_child_animation_export(scene_nwo) -> bool:
    return scene_nwo.is_child_asset and scene_nwo.asset_type == 'animation'


def _data_path(path_value: str | Path, data_dir=None) -> Path:
    value = Path(path_value)
    if value.is_absolute():
        return value

    return Path(get_data_path() if data_dir is None else data_dir, value)


def _legacy_marker_asset_path(scene_nwo, *, data_dir=None) -> Path | None:
    """Resolve a legacy asset from its sidecar, then its saved blend location."""
    data_dir = Path(get_data_path() if data_dir is None else data_dir).resolve()
    sidecar = scene_nwo.sidecar_path.strip()
    if sidecar:
        marker = _data_path(sidecar, data_dir).resolve()
        if marker.is_relative_to(data_dir) and marker.parent != data_dir:
            return marker.parent

    if bpy.data.filepath:
        blend = Path(bpy.data.filepath).resolve()
        if blend.is_relative_to(data_dir) and blend.parent != data_dir:
            folder = blend.parent
            if folder.name.casefold() in {'models', 'animations', 'work'}:
                folder = folder.parent
            if folder != data_dir:
                return folder

    return None


def _child_animation_parent_asset_path(scene_nwo, *, data_dir=None) -> Path | None:
    parent_sidecar = scene_nwo.parent_sidecar.strip()
    if parent_sidecar:
        return _data_path(parent_sidecar, data_dir).parent

    parent_asset = scene_nwo.parent_asset.strip()
    if parent_asset:
        path = _data_path(parent_asset, data_dir)
        if path.suffix == ".blend" or path.is_file():
            return path.parent

        return path

    if scene_nwo.sidecar_path.strip():
        return _data_path(scene_nwo.sidecar_path, data_dir).parent

    return None


def _export_tool_path(scene_nwo) -> Path:
    project = utils.get_project(scene_nwo.scene_project)
    if project is None:
        return Path()

    tool_type = "tool" if project.game == "halo1" else utils.get_tool_type()
    return Path(project.project_path, tool_type).with_suffix(".exe")


def _export_project_error(scene_nwo) -> str | None:
    """Validate the parts of an editing kit required by this export format."""
    error = validate_ek()
    if error:
        return error
    if not utils.uses_legacy_export(scene_nwo.scene_project):
        return None

    project_path = get_project_path()
    if not project_path or not Path(project_path).exists():
        return f"{scene_nwo.scene_project} Editing Kit path invalid"

    data_path = get_data_path()
    if not data_path or not Path(data_path).exists():
        return f"Data folder not found: {data_path}. Edit this project in Foundry Preferences"

    if not _export_tool_path(scene_nwo).exists():
        return f"Tool not found, please check that you have tool.exe within your {scene_nwo.scene_project} directory"

    return None


def draw_scene_convention(layout, scene_settings, export_settings, legacy):
    box = layout.box()
    box.label(text="Scene Convention")
    col = box.column()
    col.prop(scene_settings, "scale", text="Scale")
    col.prop(scene_settings, "forward_direction", text="Forward")
    col.prop(scene_settings, "export_visible_only")
    col.prop(scene_settings, "export_selected_only")
    if scene_settings.asset_type != 'camera_track_set':
        col.prop(export_settings, "granny_mirror")
        if not legacy:
            col.prop(export_settings, "gr2_writer")


class NWO_ExportScene(Operator, ExportHelper):
    bl_idname = "nwo.export_scene"
    bl_label = "Export Asset"
    bl_options = {"PRESET", "UNDO"}
    bl_description = "Export this asset using the connected Halo editing kit and the selected scope"
    
    filename_ext = ".asset"

    filter_glob: StringProperty(
        default="*.asset",
        options={"HIDDEN"},
        maxlen=1024,
    )
    
    for_cache_build: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    
    @classmethod
    def poll(cls, context):
        scene_nwo = utils.get_scene_props()
        return utils.current_project_valid() and not _export_project_error(scene_nwo) and scene_nwo.asset_type != 'resource' and (utils.nwo_asset_type() == 'single_animation' or _is_child_animation_export(scene_nwo) or not scene_nwo.is_child_asset)
    
    @classmethod
    def description(cls, context, properties):
        d = _export_project_error(utils.get_scene_props())
        if d is not None:
            return "Export Unavailable: " + d
        return "Export this asset with the current settings"
        
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # SETUP #
        self.game_path_not_set = False
        nwo = utils.get_scene_props()
        legacy = utils.uses_legacy_export(nwo.scene_project)
        self.game_path_not_set = _export_project_error(nwo) is not None
        if utils.nwo_asset_type() == 'single_animation':
            if not bpy.data.filepath:
                return
            if legacy:
                asset_path = Path(bpy.data.filepath).parent.parent
                self.filepath = str(asset_path / f"{asset_path.name}.asset")
            else:
                name = Path(bpy.data.filepath).with_suffix("").name
                parent = Path(bpy.data.filepath).parent.parent
                export = Path(parent, "export", "animations", name).with_suffix(".gr2")
                self.filepath = str(export)
            return

        data_dir = get_data_path()

        if legacy:
            asset_path = _legacy_marker_asset_path(nwo)
            if asset_path is None:
                asset_path = utils.get_export_props().legacy_asset_path
            if asset_path:
                asset_path = Path(asset_path)
                self.filepath = str(asset_path / f"{asset_path.name}.asset")
            elif data_dir:
                self.filepath = str(Path(data_dir, "halo", "halo.asset"))
            return

        if _export_tool_path(nwo).exists():
            # get sidecar path from users EK data path + internal path
            sidecar_filepath = str(Path(data_dir, nwo.sidecar_path))
            if not sidecar_filepath.endswith(".sidecar.xml"):
                sidecar_filepath = ""
            if sidecar_filepath and file_exists(sidecar_filepath):
                self.filepath = utils.dot_partition(sidecar_filepath)
            elif bpy.data.is_saved:
                try:
                    filepath_list = bpy.data.filepath.split(os.sep)
                    del filepath_list[-1]
                    if filepath_list[-1] == "work" and filepath_list[-2] in (
                        "models",
                        "animations",
                    ):
                        del filepath_list[-1]
                        del filepath_list[-1]
                    elif filepath_list[-1] in ("models", "animations"):
                        del filepath_list[-1]
                    drive = filepath_list[0]
                    del filepath_list[0]
                    self.filepath = path.join(drive, path.sep, *filepath_list, "halo")
                except:
                    if data_dir != "":
                        self.filepath = path.join(get_data_path(), "halo")

            elif data_dir != "":
                self.filepath = path.join(get_data_path(), "halo")

        else:
            self.game_path_not_set = True
            
    def export_invalid(self, asset_path):
        nwo = utils.get_scene_props()
        tool_missing = not _export_tool_path(nwo).exists()
        if (
           # not check_path(self.filepath)
            tool_missing
            or asset_path.lower() + os.sep == get_data_path().lower()
        ):  # check the user is saving the file to a location in their editing kit data directory AND tool exists. AND prevent exports to root data dir
            game = nwo.scene_project
            if get_project_path() is None or get_project_path() == "":
                ctypes.windll.user32.MessageBoxW(
                    0,
                    f"No {game} Editing Kit path found. Please check your {game} editing kit path in add-on preferences [Edit > Preferences > Add-ons > Halo Asset Blender Development Toolset] and ensure this points to your {game} editing kit directory.",
                    f"Invalid {game} Project Path",
                    0,
                )
            elif tool_missing:
                ctypes.windll.user32.MessageBoxW(
                    0,
                    f"{game} Tool not found. Could not find {game} tool or tool_fast. Please check your {game} editing kit path in add-on preferences [Edit > Preferences > Add-ons > Halo Asset Blender Development Toolset] and ensure this points to your {game} editing kit directory.",
                    f"Invalid {game} Tool Path",
                    0,
                )
            elif asset_path.lower() + path.sep == get_data_path().lower():
                ctypes.windll.user32.MessageBoxW(
                    0,
                    f'You cannot export directly to your root {game} editing kit data directory. Please create a valid asset directory such as "data\\my_asset" and direct your export to this folder',
                    f"Root Data Folder Export",
                    0,
                )
            # elif nwo.is_child_asset and not valid_child_asset():
            #     ctypes.windll.user32.MessageBoxW(
            #         0,
            #         f'Asset is marked as a child asset but does not specify a parent asset. Ensure the data relative path to the parent asset directory is set in the asset editor panel',
            #         f"Invalid Child Asset",
            #         0,
            #     )
            else:
                ctypes.windll.user32.MessageBoxW(
                    0,
                    f"The selected export folder is outside of your {game} editing kit data directory, please ensure you are exporting to a directory within your {game} editing kit data folder.",
                    f"Invalid {game} Export Path",
                    0,
                )

            return True

        return False

    def execute(self, context):
        """Keep operation state and results consistent across every exit."""
        from ..ui.workflow import record_export
        nwo = utils.get_scene_props()
        if nwo.export_in_progress:
            self.report({'WARNING'}, "An export is already running. Cancel it in Foundry Output first")
            return {'CANCELLED'}
        started = time.perf_counter()
        result = {'CANCELLED'}
        self.failed = False
        self.fail_explanation = ""
        self._process_results = []
        self._armature_transform_warning = None
        self._output_started = False
        nwo.export_in_progress = True
        try:
            result = self._execute_export(context)
            return result
        except KeyboardInterrupt:
            self.fail_explanation = "Export cancelled by user"
            self.report({'WARNING'}, self.fail_explanation)
            return result
        except Exception as error:
            self.failed = True
            self.fail_explanation = str(error)
            traceback.print_exc()
            self.report({'ERROR'}, "Export failed. Open Foundry Output for details")
            return result
        finally:
            nwo.export_in_progress = False
            warning_count = bool(self._armature_transform_warning) + sum(len(getattr(item, 'warnings', ())) +
                                len(getattr(getattr(item, 'virtual_scene', None), 'warnings', ()))
                                for item in self._process_results if item is not None)
            completed = 'FINISHED' in result
            if self._output_started:
                outcome = 'success' if completed else 'failed' if self.failed else 'cancelled'
                foundry_output.operation_event('end', state=outcome)
            if completed:
                status = 'COMPLETED_WITH_WARNINGS' if warning_count else 'COMPLETED'
                message = f'{warning_count} export warnings. Open Foundry Output to inspect them.' if warning_count else 'Export completed. Inspect the tags or test the asset.'
            else:
                status = 'FAILED' if self.failed else 'CANCELLED'
                message = self.fail_explanation or 'Export did not complete. Review the export messages and run Check Asset.'
            record_export(nwo, status, message, time.perf_counter() - started)
            if (completed and not self.for_cache_build and not bpy.app.background
                    and get_prefs().export_completion_sound):
                with suppress(ImportError, RuntimeError):
                    import winsound
                    flags = winsound.SND_ALIAS | winsound.SND_ASYNC | winsound.SND_NODEFAULT
                    winsound.PlaySound('SystemAsterisk', flags)

    def _execute_export(self, context):
        scene_nwo_export = utils.get_export_props()
        scene_nwo = utils.get_scene_props()
        legacy = utils.uses_legacy_export(scene_nwo.scene_project)
        
        # Write last export version
        scene_nwo.export_version = utils.get_version_string()
        
        if self.game_path_not_set:
            error = _export_project_error(scene_nwo)
            self.fail_explanation = error or "Configure the scene project before exporting"
            self.report(
                {"WARNING"},
                f"Unable to export. {error or f'Your {scene_nwo.scene_project} path must be set in preferences'}",
            )
            return {"CANCELLED"}
        
        global process
        process = self.as_keywords()

        start = time.perf_counter()
        # get the asset name and path to the asset folder
        single_animation = utils.nwo_asset_type() == 'single_animation'
        child_animation = _is_child_animation_export(scene_nwo)
        
        if single_animation and not bpy.data.filepath:
            self.fail_explanation = "Save this animation blend file before exporting"
            self.report({'WARNING'}, "Single Animation files must be saved before export")
            return {'CANCELLED'}
        
        global sidecar_path
        if legacy and not single_animation:
            # Resolve durable asset markers during execute. Blender forbids
            # writing Scene properties from this operator's constructor.
            marker_asset_path = _legacy_marker_asset_path(scene_nwo)
            asset_path = (str(marker_asset_path) if marker_asset_path is not None
                          else scene_nwo_export.legacy_asset_path.strip())
            if asset_path:
                asset_path = str(Path(bpy.path.abspath(asset_path)).resolve())
                asset_name = Path(asset_path).name
            else:
                asset_path, asset_name = get_asset_info(self.filepath)
            scene_nwo_export.legacy_asset_path = asset_path
            sidecar_path_full = sidecar_path = ''
            if self.export_invalid(asset_path):
                self.fail_explanation = "Choose an asset folder inside this project data folder"
                return {'CANCELLED'}
        elif single_animation:
            sidecar_path_full = ""
            sidecar_path = ""
            asset_name = ""
            asset_path = ""
            
            if not legacy and scene_nwo.is_child_asset and scene_nwo.parent_sidecar:
                par_sidecar = Path(utils.get_data_path(), scene_nwo.parent_sidecar)
                if par_sidecar.exists():
                    sidecar_path_full = str(par_sidecar)
                    sidecar_path = utils.relative_path(par_sidecar)
        elif child_animation:
            parent_asset_path = _child_animation_parent_asset_path(scene_nwo)
            if parent_asset_path is None:
                self.fail_explanation = "Child animation asset has no parent asset path"
                self.report({'WARNING'}, "Child animation asset has no parent asset path")
                return {'CANCELLED'}

            asset_path = str(parent_asset_path)
            asset_name = parent_asset_path.name
            sidecar_path_full = str(Path(parent_asset_path, asset_name).with_suffix(".sidecar.xml"))
            sidecar_path = utils.relative_path(sidecar_path_full)

            if self.export_invalid(asset_path):
                self.fail_explanation = "Choose an asset folder inside this project data folder"
                scene_nwo_export.export_quick = False
                self.report({"WARNING"}, "Export aborted")
                return {"CANCELLED"}
            
        else:
            if scene_nwo.sidecar_path:
                asset_path = get_asset_path_full()
                asset_name = Path(asset_path).name
            else:
                asset_path, asset_name = get_asset_info(self.filepath)

            sidecar_path_full = str(Path(asset_path, asset_name).with_suffix(".sidecar.xml"))
            # print(sidecar_path_full)
            
            sidecar_path = str(Path(sidecar_path_full).relative_to(get_data_path()))

            scene_nwo.sidecar_path = sidecar_path
        
            # Check that we can export
            if self.export_invalid(asset_path):
                self.fail_explanation = "Choose an asset folder inside this project data folder"
                scene_nwo_export.export_quick = False
                self.report({"WARNING"}, "Export aborted")
                return {"CANCELLED"}
        
        if not self.for_cache_build:
            # toggle the console
            utils.clear_output()
            foundry_output.operation_event('begin', operation='Export')
            self._output_started = True
            if utils.get_export_props().show_output:
                utils.show_output()  # open Foundry Output so users can see progress

            export_title = f"►►► {scene_nwo.asset_type.replace('_', ' ').upper()} EXPORT ◄◄◄"

            print(export_title)

        print_export_settings(scene_nwo, scene_nwo_export, legacy=legacy, for_cache_build=self.for_cache_build)

        self.failed = False
        self.fail_explanation = ""
        foundry_failed = False

        from ..tools.rigging.apply_transforms import armature_transform_warning
        self._armature_transform_warning = (
            None if is_camera_animation_graph(scene_nwo) else armature_transform_warning(context, scene_nwo.asset_type)
        )
        if self._armature_transform_warning:
            print_warning(self._armature_transform_warning)
            self.report({'WARNING'}, self._armature_transform_warning)
        
        if scene_nwo.asset_type == 'camera_track_set':
            scene_nwo.export_gr2s = False
            
        try:
            try:
                process_results = None
                
                if scene_nwo.asset_type in {'multi_model', 'multi_prefab'}:
                    # Isolating a collection can change the selection for later children.
                    object_scope = utils.export_object_scope(context, scene_nwo)
                    active_collections = None
                    if scene_nwo_export.active_collections_only:
                        active_collections = {c for ob in context.selected_objects for c in ob.users_collection}
                        print("Export Active Collection Only")
                        
                    # Decide the batch before temporarily isolating any child.
                    # Later exports must not depend on intermediate visibility.
                    collections = []
                    for coll_layer in context.view_layer.layer_collection.children:
                        coll = coll_layer.collection
                        if coll_layer.exclude or coll.nwo.type != 'none':
                            continue
                        if not legacy and not coll.all_objects:
                            continue
                        if object_scope is not None and object_scope.isdisjoint(coll.all_objects):
                            continue
                        if active_collections is not None:
                            active = (_prefab_has_active_collection(coll_layer, active_collections)
                                      if scene_nwo.asset_type == 'multi_prefab' else coll in active_collections)
                            if not active:
                                continue
                        collections.append((coll, coll_layer, clean_text(coll.name)))

                    # All children share one output folder. Sanitizing names can
                    # collapse distinct collections onto the same Windows path.
                    destinations = {}
                    for coll, _, coll_asset_name in collections:
                        destination_key = coll_asset_name.casefold()
                        previous = destinations.get(destination_key)
                        if previous is not None:
                            raise ExportCancelled(
                                f'Collections "{previous.name}" and "{coll.name}" resolve to the same '
                                f'export destination: {Path(asset_path, coll_asset_name)}. '
                                'Rename one of these collections before exporting.')
                        destinations[destination_key] = coll

                    if legacy and collections:
                        from .legacy import ensure_asset_marker
                        # The batch owns the persistent scene path. Children
                        # still need their own markers while they export.
                        parent_marker = ensure_asset_marker(
                            Path(asset_path), Path(get_data_path()), scene_nwo)
                        parent_sidecar = str(parent_marker.relative_to(get_data_path()))
                    elif collections:
                        # Native batches need the same parent identity marker
                        # that New Asset creates; only child sidecars reach Tool.
                        from .build_sidecar import Sidecar
                        if not Path(sidecar_path_full).exists():
                            Path(asset_path).mkdir(parents=True, exist_ok=True)
                            Sidecar(sidecar_path_full, sidecar_path, asset_path, asset_name,
                                    None, scene_nwo, is_corinth(context), context).build()
                        parent_sidecar = sidecar_path

                    collection_count = len(collections)
                    for index, (coll, coll_layer, coll_asset_name) in enumerate(collections):
                        print_section(f"Exporting Collection - {coll.name}")
                        
                        coll_asset_path = Path(asset_path, coll_asset_name)
                        
                        if legacy:
                            coll_sidecar_path_full = coll_sidecar_path = ""
                        else:
                            coll_sidecar_path_full = str(Path(coll_asset_path, coll_asset_name).with_suffix(".sidecar.xml"))
                            coll_sidecar_path = str(Path(coll_sidecar_path_full).relative_to(get_data_path()))
                        
                        try:
                            collection_start = 0.03 + 0.95 * index / collection_count
                            collection_end = 0.03 + 0.95 * (index + 1) / collection_count
                            with foundry_output.operation_range(collection_start, collection_end):
                                process_results = export_asset(
                                    context, coll_sidecar_path_full, coll_sidecar_path, coll_asset_name,
                                    str(coll_asset_path), scene_nwo, scene_nwo_export, is_corinth(context),
                                    False, False, coll_layer, object_scope=object_scope)
                        finally:
                            scene_nwo.sidecar_path = parent_sidecar
                            if legacy:
                                scene_nwo_export.legacy_asset_path = asset_path
                        self._process_results.append(process_results)
                    
                    if not collections:
                        self.fail_explanation = ("No collections to export" if legacy else
                                                 "No non-empty collections to export in the current scope")
                    
                else:
                    process_results = export_asset(context, sidecar_path_full, sidecar_path, asset_name, asset_path, scene_nwo, scene_nwo_export, is_corinth(context), single_animation, self.for_cache_build)
                    self._process_results.append(process_results)
            
            except ExportCancelled as e:
                self.fail_explanation = str(e)
            except subprocess.CalledProcessError as e:
                self.failed = True
                self.fail_explanation = (
                    f'Tool failed during export (exit code {e.returncode}). '
                    'Review the Tool output above and any imported BSP error geometry for details.')
            except (FileNotFoundError, PermissionError) as e:
                self.failed = True
                self.fail_explanation = str(e)
            except Exception:
                print_error("\n\nException hit. Please include in report\n")
                traceback.print_exc()
                self.failed = True
                foundry_failed = True

            # A batch may cancel before its marker is created. Retain its
            # selected destination so correcting the scope can retry there.
            if (not legacy and scene_nwo.asset_type not in {'multi_model', 'multi_prefab'}
                    and not Path(sidecar_path_full).exists()):
                utils.get_scene_props().sidecar_path = ""

            end = time.perf_counter()
            for result in self._process_results:
                if getattr(result, 'sidecar_import_failed', False):
                    self.failed = True
                    self.fail_explanation = getattr(result, 'sidecar_import_error', '') or "Tool failed to create tags. Open Foundry Output for details"
                elif getattr(result, 'lightmap_failed', False):
                    self.failed = True
                    self.fail_explanation = getattr(result, 'lightmap_message', '') or "Lighting failed. Open Foundry Output for details"

            if self.failed:
                if foundry_failed:
                    print("FOUNDRY VERSION: ", utils.get_version_string())
                    print_warning(
                        "Export failed. Open Foundry Output and use Copy All to include details in a report: https://github.com/ILoveAGoodCrisp/Foundry/issues\n"
                    )
                else:
                    print_error("\nEXPORT FAILED\n")
                    print_error(self.fail_explanation)
                    self.report({'WARNING'}, self.fail_explanation)
                
            elif self.fail_explanation:
                print_warning("\n\nEXPORT CANCELLED\n")
                print_error(self.fail_explanation)
                self.report({'WARNING'}, self.fail_explanation)

            else:
                foundry_output.operation_stage("Finalizing export", 0.98, 0.99)
                print(
                    "\n-----------------------------------------------------------------------"
                )
                print(f"Export Completed in {human_time(end - start, True)}")

                print(
                    "-----------------------------------------------------------------------\n"
                )
                if get_prefs().debug_menu_on_export:
                    if scene_nwo.asset_type == 'model':
                        update_debug_menu(asset_path, asset_name)
                    elif scene_nwo.asset_type == 'cinematic' and utils.get_game() not in {'halo1', 'halo2'}:
                        asset_path = utils.get_asset_path()
                        asset_name = Path(asset_path).name
                        scene_id = "000"
                        for cs in scene_nwo.cinematic_scenes:
                            if cs.scene == context.scene:
                                scene_id = cs.name
                        scene_name = f"{asset_name}_{scene_id}"
                        shot_index = utils.current_shot_index(context)
                        add_controls_to_debug_menu(utils.is_corinth(context), Path(asset_path, asset_name).with_suffix(".cinematic"), scene_name, shot_index)

        except KeyboardInterrupt:
            print_warning("\n\nEXPORT CANCELLED BY USER")
            self.fail_explanation = "Export cancelled by user"

        if self.failed or self.fail_explanation:
            return {"CANCELLED"}
        return {"FINISHED"}

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        # PROJECT
        row = layout.row()
        projects = get_prefs().projects
        scene_nwo_export = utils.get_export_props()
        scene_nwo = utils.get_scene_props()
        scenario = scene_nwo.asset_type == "scenario"
        prefab = scene_nwo.asset_type == "prefab"
        for p in projects:
            if p == utils.get_project(scene_nwo.scene_project, use_external=False):
                thumbnail = os.path.join(p.project_path, p.image_path)
                if os.path.isfile(thumbnail):
                    icon_id = get_icon_id_in_directory(thumbnail)
                else:
                    icon_id = utils.project_game_icon(context, p)
                row.menu(NWO_MT_ProjectChooserMenuDisallowNew.bl_idname, text=scene_nwo.scene_project, icon_value=icon_id)
                break
        else:
            if projects:
                row.menu(NWO_MT_ProjectChooserMenuDisallowNew.bl_idname, text="Choose Project", icon_value=get_icon_id("tag_test"))
        # SETTINGS #
        box = layout.box()
        box.label(text="Settings")

        h4 = is_corinth(context)
        project = utils.get_project(scene_nwo.scene_project)
        game = project.game if project else None
        halo1 = game == 'halo1'
        legacy = utils.uses_legacy_export(scene_nwo.scene_project)
        scenario_wrl = scenario and game is not None and utils.supports_game_feature('scenario_wrl', game)

        col = box.column()
        row = col.row()
        col.prop(scene_nwo, "asset_type", text="Asset Type")
        from ..ui.workflow import draw_export_controls
        draw_export_controls(col, scene_nwo, scene_nwo_export, context)
        camera_graph = is_camera_animation_graph(scene_nwo)
        if not camera_graph and scene_nwo.asset_type in {'cinematic', 'model', 'animation', 'single_animation'}:
            col.prop(scene_nwo_export, "faster_animation_export")
        col.separator()
        col.use_property_split = False
        # if not scene_nwo.is_child_asset:
        if utils.uses_legacy_export(scene_nwo.scene_project):
            col.prop(scene_nwo_export, "legacy_asset_path")
            if utils.get_project(scene_nwo.scene_project).game == 'halo1':
                col.prop(scene_nwo_export, "legacy_maya_order")
            col.prop(scene_nwo_export, "legacy_generate_checksum")
            if not scene_nwo_export.legacy_generate_checksum:
                col.prop(scene_nwo_export, "legacy_file_checksum")
        draw_halo1_model_type(col, scene_nwo, scene_nwo_export, game)
        col.prop(scene_nwo_export, "export_mode", text="")
        col.prop(scene_nwo_export, "event_level", text="")
        if scene_nwo.asset_type == 'camera_track_set':
            box = layout.box()
            box.label(text="Scope")
            box.prop(scene_nwo_export, "camera_track_scope", expand=True)
            draw_scene_convention(layout, scene_nwo, scene_nwo_export, legacy)
            return
        if camera_graph:
            box = layout.box()
            box.label(text="Scope")
            box.prop(scene_nwo_export, "export_animations", expand=True)
            draw_scene_convention(layout, scene_nwo, scene_nwo_export, legacy)
            return
        scenario = scene_nwo.asset_type == "scenario"
        render = utils.poll_ui(("model", "sky"))
        model = scene_nwo.asset_type == "model"
        precise_meshes = not halo1 and scene_nwo.asset_type in {'model', 'multi_model'}
        animation = scene_nwo.asset_type == "animation"
        if scene_nwo.asset_type in {'model', 'sky'} and game in {'reach', 'halo4', 'halo2a'}:
            col.prop(scene_nwo_export, "generate_imposter")
        scenario_lightmap = (h4 and render) or scenario
        if (render and not halo1) or scenario:
            if scenario:
                lighting_name = "Light Scenario"
            elif scenario_lightmap:
                lighting_name = "Light Model"
            else:
                lighting_name = "Light Model (PRT)"
            
            if scenario_lightmap and not halo1:
                col.prop(scene_nwo_export, "update_lighting_info")
            col.prop(scene_nwo_export, "lightmap_structure", text=lighting_name)
            if scene_nwo_export.lightmap_structure and scenario_lightmap:
                if scene_nwo.asset_type == "scenario":
                    if halo1:
                        draw_halo1_lightmap_settings(col, scene_nwo_export)
                    elif h4:
                        col.prop(scene_nwo_export, "lightmap_quality_h4")
                    else:
                        col.prop(scene_nwo_export, "lightmap_quality")
                    if not scene_nwo_export.lightmap_all_bsps:
                        col.prop(scene_nwo_export, "lightmap_specific_bsp")
                    col.prop(scene_nwo_export, "lightmap_all_bsps")
                    if not h4 and not halo1:
                        col.prop(scene_nwo_export, "lightmap_threads")
                        
        box = layout.box()
        box.label(text="Scope")
        col = box.column()
                        
        if scene_nwo.asset_type == "model":
            col.prop(scene_nwo_export, "export_render", text="Render")
            col.prop(scene_nwo_export, "export_collision", text="Collision")
            col.prop(scene_nwo_export, "export_physics", text="Physics")
            col.prop(scene_nwo_export, "export_markers")
            col.prop(scene_nwo_export, "export_skeleton")
        elif scene_nwo.asset_type == "animation":
            col.prop(scene_nwo_export, "export_skeleton")
        elif scene_nwo.asset_type == "scenario":
            # col.prop(scene_nwo_export, "export_hidden", text="Hidden")
            if game not in {"halo1", "halo2"}:
                col.prop(scene_nwo_export, "export_structure")
                col.prop(scene_nwo_export, "export_design", text="Design")
        elif scene_nwo.asset_type != "prefab":
            # col.prop(scene_nwo_export, "export_hidden", text="Hidden")
            col.prop(scene_nwo_export, "export_render")

        col = layout.column()
        col.use_property_split = False
        col.separator()
        if scene_nwo.asset_type == "scenario":
            if not scene_nwo_export.lightmap_all_bsps:
                col.prop(scene_nwo_export, "lightmap_specific_bsp")
            col.prop(scene_nwo_export, "lightmap_all_bsps")
            col.separator()
        if scene_nwo.asset_type not in {"scenario", "prefab"} or not legacy:
            is_layer = scene_nwo.asset_type in {'scenario', 'prefab'}
            if not scene_nwo_export.export_all_permutations:
                col.prop(scene_nwo_export, "export_specific_perm", text="Specific Layer" if is_layer else "Specific Permutation")
            col.prop(scene_nwo_export, "export_all_permutations", text="All Layers" if is_layer else "All Permutations")
            col.separator()
        if scene_nwo.asset_type in {'animation', 'model'}:
            col.prop(scene_nwo_export, "export_animations", expand=True)
            
        draw_scene_convention(layout, scene_nwo, scene_nwo_export, legacy)
        
        box = layout.box()
        box.label(text="Triangulation")
        col = box.column()
        
        col.prop(scene_nwo_export, 'triangulate_quad_method', text="Quad Method")
        col.prop(scene_nwo_export, 'triangulate_ngon_method', text="N-gon Method")
        if game == 'halo1' and scenario:
            col.prop(scene_nwo_export, 'halo1_instance_cut_mode')
        
        if game in {'halo1', 'halo2', 'halo3', 'halo3odst'} and scenario:
            box = layout.box()
            box.label(text="Import Flags")
            col = box.column()
            if scenario_wrl:
                col.prop(scene_nwo_export, "import_wrl")
            col.prop(scene_nwo_export, "preserve_non_asset_bsps")
            if game in {'halo3', 'halo3odst'}:
                col.prop(scene_nwo_export, "create_debug_zone_set")
                col.prop(scene_nwo_export, "allow_proxy_decals")
        elif legacy and (model or animation or precise_meshes):
            box = layout.box()
            box.label(text="Import Flags")
            if model or animation:
                box.prop(scene_nwo_export, "disable_automatic_suspension_computation")
            if precise_meshes:
                box.prop(scene_nwo_export, "auto_precise")
        elif not legacy:
            box = layout.box()
            box.label(text="Import Flags")
            col = box.column()
        
            flow = col.grid_flow(
                row_major=True,
                columns=0,
                even_columns=True,
                even_rows=False,
                align=False,
            )
            col = flow.column()
            if scenario or prefab:
                col.prop(scene_nwo_export, "force_imposter_policy_never")
                if scenario:
                    col.prop(scene_nwo_export, "create_debug_zone_set")
                    if game == 'reach':
                        col.prop(scene_nwo_export, "preserve_non_asset_bsps")
                    if h4:
                        col.prop(scene_nwo_export, "relink_lighting")
                    else:
                        col.prop(scene_nwo_export, "allow_proxy_decals")
            if model or animation:
                col.prop(scene_nwo_export, "disable_automatic_suspension_computation")
                if h4:
                    col.prop(scene_nwo_export, "debug_composites")
            if precise_meshes:
                col.prop(scene_nwo_export, "auto_precise")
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
                
            flow = col.grid_flow(
                row_major=True,
                columns=0,
                even_columns=True,
                even_rows=False,
                align=False,
            )
        
        if utils.has_gr2_viewer():
            box = layout.box()
            box.label(text="GR2 Debug Settings")
            col = box.column()
            col.prop(scene_nwo_export, 'granny_open')
            col.prop(scene_nwo_export, 'granny_textures')
            if utils.poll_ui(('animation',)):
                col.prop(scene_nwo_export, 'granny_animations_mesh')

def register():
    bpy.utils.register_class(NWO_ExportScene)
    bpy.types.TOPBAR_MT_file_export.append(menu_func_export)
    from . import standalone
    standalone.register()

def unregister():
    from . import standalone
    standalone.unregister()
    bpy.types.TOPBAR_MT_file_export.remove(menu_func_export)
    bpy.utils.unregister_class(NWO_ExportScene)

def _schedule_scene_restore(window: bpy.types.Window, scene: bpy.types.Scene):
    scene_name = scene.name if scene is not None else ""
    if not scene_name:
        return

    def restore_scene():
        target_scene = bpy.data.scenes.get(scene_name)
        if target_scene is None:
            return None

        restore_window = window
        try:
            if restore_window is not None and restore_window.scene != target_scene:
                restore_window.scene = target_scene
        except ReferenceError:
            restore_window = bpy.context.window
            if restore_window is None and bpy.context.window_manager.windows:
                restore_window = bpy.context.window_manager.windows[0]
            if restore_window is not None and restore_window.scene != target_scene:
                restore_window.scene = target_scene

        return None

    bpy.app.timers.register(restore_scene, first_interval=0.0)

def export_asset(context, sidecar_path_full, sidecar_path, asset_name, asset_path, scene_settings,
                 export_settings, corinth, single_animation, for_cache_build, collection_view_layer=None,
                 *, object_scope=None):
    from ..tags.imported_templates import imported_templates
    project = utils.get_project(scene_settings.scene_project, use_external=False)
    effects = None
    if (context is not None and project is not None and not single_animation and scene_settings.get('template_origins')
            and getattr(export_settings, 'export_mode', '') in {'FULL', 'TAGS'}):
        from .effect_dependencies import EffectDependencies
        effects = EffectDependencies(context, project, scene_settings, asset_path)
    redirects = effects.redirects if effects else None
    attachments = None
    if (project is not None and project.game != 'halo1' and not single_animation
            and getattr(scene_settings, 'export_attached_objects', False) and scene_settings.asset_type == 'model'
            and export_settings.export_mode in {'FULL', 'TAGS'}):
        from .attached_objects import AttachedObjects
        attachments = AttachedObjects(context, project, scene_settings, asset_path, effects)
        attachments.build(asset_name)
        redirects = attachments.redirects
    with imported_templates(scene_settings, project, asset_path, asset_name, export_settings,
                            single_animation=single_animation, redirects=redirects,
                            defer_model_attachments=bool(attachments and attachments.plans),
                            effect_dependencies=effects):
        result = _export_asset(context, sidecar_path_full, sidecar_path, asset_name, asset_path, scene_settings,
                               export_settings, corinth, single_animation, for_cache_build, collection_view_layer,
                               object_scope=object_scope)
    if effects:
        effects.report()
    if attachments:
        attachments.finish()
    return result


def _export_asset(context, sidecar_path_full, sidecar_path, asset_name, asset_path, scene_settings,
                 export_settings, corinth, single_animation, for_cache_build, collection_view_layer=None,
                 *, object_scope=None):
    foundry_output.operation_stage("Preparing asset", 0.0, 0.05)
    project = utils.get_project(scene_settings.scene_project, use_external=False)
    if project is not None:
        scene_settings.export_project = project.name
        scene_settings.export_game = project.game

    asset_type = scene_settings.asset_type
    if project is not None and project.game == 'reach' and asset_type == 'scenario':
        from ..tools.scenario.skies import draft_for

        draft = draft_for(context.scene)
        if draft and draft.order:
            root = Path(project.tags_directory).resolve()
            scenario = (root / utils.relative_path(asset_path) / f'{asset_name}.scenario').resolve()
            if (draft.source, draft.root) == (str(scenario), str(root)):
                raise ExportCancelled('Save Scenario Tag to publish the new sky order before exporting its BSPs.')
    if is_camera_animation_graph(scene_settings):
        if project is None:
            raise ExportCancelled('Select a project before exporting a camera graph')
        from .camera_graph import export_camera_graph
        return export_camera_graph(context, project, asset_path, scene_settings, export_settings,
                                   object_scope=object_scope)
    if asset_type == 'camera_track_set':
        # Camera tracks write native tags for every engine, without intermediates.
        foundry_output.operation_stage("Writing camera tracks", 0.05, 0.98)
        return export_current_action_as_camera_track(context, asset_path, export_settings.camera_track_scope)
    if utils.uses_legacy_export(scene_settings.scene_project):
        from .legacy import export_legacy_asset
        return export_legacy_asset(context, asset_name, asset_path, scene_settings, export_settings,
                                   single_animation, collection_view_layer, for_cache_build=for_cache_build,
                                   object_scope=object_scope)
    child_animation = _is_child_animation_export(scene_settings)
    if asset_type == 'polyart':
        if export_settings.export_mode == 'GRANNY':
            raise ExportCancelled("Polyart assets do not produce GR2 files. Use Full or Tags export mode")
        print("\n\nWriting Polyart Tags")
        print("-----------------------------------------------------------------------\n")
        foundry_output.operation_stage("Writing polyart tags", 0.05, 0.98)
        return export_polyart(context, asset_path)
    start_scene = context.scene
    start_window = context.window
    restore_start_scene_scheduled = False

    def schedule_start_scene_restore():
        nonlocal restore_start_scene_scheduled
        if restore_start_scene_scheduled:
            return
        restore_start_scene_scheduled = True
        _schedule_scene_restore(start_window, start_scene)

    export_scene = ExportScene(context, sidecar_path_full, sidecar_path, asset_type, asset_name, asset_path, corinth, export_settings, scene_settings, start_scene)
    scenes = []
    current_scene_only = False
    if asset_type == 'cinematic':
        current_scene_only = export_settings.current_scene_only
        seen_scenes = set()
        for idx, cin_scene in enumerate(scene_settings.cinematic_scenes):
            if not cin_scene.name.strip():
                utils.print_warning(f"Cinematic Scene Index {idx} has not scene ID, skipping")
                continue
            
            if cin_scene.scene is None or cin_scene.scene not in set(bpy.data.scenes):
                utils.print_warning(f"Cinematic Scene Index {idx} has no blender scene linked, skipping")
                continue
            
            # if not cin_scene.scene.camera:
            #     utils.print_warning(f"Cinematic Scene Index {idx} has no active camera, skipping")
            #     continue
            
            # scene specific
            if cin_scene.scene not in seen_scenes:
                seen_scenes.add(cin_scene.scene)
                scenes.append((cin_scene.scene, cin_scene.name, cin_scene))
        if current_scene_only:
            scenes = [scene_tuple for scene_tuple in scenes if scene_tuple[0] == start_scene]
    else:
        scenes = [(context.scene, "default", None)]
        
    if not scenes:
        raise ExportCancelled("No valid scenes to export")
        
    cinematic_tags_only = asset_type == 'cinematic' and export_settings.export_mode == 'TAGS'
    writes_tags = export_settings.export_mode in {'FULL', 'TAGS'} and (
        bool(sidecar_path) if single_animation else not child_animation)
    lightmaps = writes_tags and not single_animation and not for_cache_build and (
        export_settings.lightmap_structure
        and (export_scene.asset_type == AssetType.SCENARIO or (corinth and export_scene.is_model)))
    if writes_tags:
        sources_end = 0.30 if lightmaps else 0.55
        if export_settings.export_mode == 'TAGS' and not cinematic_tags_only:
            sources_end = 0.18
    else:
        sources_end = 0.98
    tags_end = 0.55 if lightmaps else 0.90

    if export_settings.export_mode in {'FULL', 'GRANNY'} or cinematic_tags_only:
        scene_span = (sources_end - 0.05) / len(scenes)
        for index, (bscene, scene_id, cinematic_scene_settings) in enumerate(scenes):
            start = 0.05 + index * scene_span
            processed = start + 0.25 * scene_span
            built = start + 0.50 * scene_span
            sampled = start + 0.80 * scene_span
            scene_end = start + scene_span
            mapped = export_scene.begin_scene_processing(f"Processing {bscene.name}", start, processed)
            print(f"\n\nProcessing {bscene.name}")
            print("-----------------------------------------------------------------------\n")
            if context.scene != bscene:
                context.window.scene = bscene
            export_scene.new_scene(scene_id, cinematic_scene_settings)
            try:
                export_scene.ready_scene(collection_view_layer, object_scope=object_scope)
                export_scene.get_initial_export_objects()
                export_scene.map_halo_properties()
                export_scene.export_materials(mapped, processed)
                if not current_scene_only or bscene == start_scene:
                    if cinematic_tags_only:
                        foundry_output.operation_stage("Sampling cinematic shots", processed, scene_end)
                        export_scene.sample_shots(reuse_animations=True)
                    else:
                        foundry_output.operation_stage("Building export scene", processed, built)
                        export_scene.set_template_node_order()
                        export_scene.create_virtual_tree()
                        if export_scene.asset_type == AssetType.CINEMATIC:
                            foundry_output.operation_stage("Sampling cinematic shots", built, sampled)
                            export_scene.sample_shots()
                        else:
                            foundry_output.operation_stage("Sampling animations", built, sampled)
                            export_scene.sample_animations(single_animation)
                    export_scene.report_warnings()
                    if not cinematic_tags_only:
                        foundry_output.operation_stage("Writing source files", sampled, scene_end)
                        export_scene.export_files(single_animation)
            finally:
                export_scene.restore_scene()
                if context.scene != start_scene:
                    schedule_start_scene_restore()
        if context.scene != start_scene:
            schedule_start_scene_restore()
        if not cinematic_tags_only and not single_animation and not child_animation:
            export_scene.write_sidecar()
            
    if single_animation and writes_tags:
        foundry_output.operation_stage("Writing tags", sources_end, 0.98)
        print("\n\nWriting Tags")
        print("-----------------------------------------------------------------------\n")
        with export_imposter_flags(export_scene.tags_dir, export_scene.project_game,
                                   export_scene.data_dir / sidecar_path):
            export_scene.tool_import_simple(sidecar_path)
        export_scene.export_single_animation_events(sidecar_path)
        
    if not single_animation and writes_tags:
        if export_settings.export_mode == 'TAGS' and not cinematic_tags_only:
            mapped = export_scene.begin_scene_processing("Processing export scene", 0.05, sources_end)
            # Need to figure out what perms/bsps are selected in this case
            print("\n\nQuick Scene Process")
            print("-----------------------------------------------------------------------\n")
            export_scene.new_scene("default")
            try:
                export_scene.ready_scene(collection_view_layer, object_scope=object_scope)
                export_scene.get_initial_export_objects()
                export_scene.map_halo_properties()
                export_scene.export_materials(mapped, sources_end)
            finally:
                export_scene.restore_scene()
        
        foundry_output.operation_stage("Writing tags", sources_end, tags_end)
        if export_scene.is_prefab_donor:
            from .prefab_asset import build_prefab
            build_prefab(export_scene)
            return export_scene
        # Camera-only cinematic exports don't run Tool.
        if export_scene.asset_type == AssetType.CINEMATIC:
            export_scene.validate_cinematic_tags()
        run_import = not (export_scene.asset_type == AssetType.CINEMATIC
                          and (export_settings.cinematic_scope == 'CAMERA' or not export_scene.cinematic_actors_all))
        template_path = scene_settings.template_model_animation_graph
        from .reach_scenario import scenario_preservation
        with scenario_preservation(export_scene):
            with export_imposter_flags(
                    export_scene.tags_dir, export_scene.project_game,
                    export_scene.data_dir / export_scene.sidecar_path if run_import else None,
                    template_path=Path(utils.relative_path(template_path)) if template_path else None):
                export_scene.preprocess_tags()
                if run_import:
                    print("\n\nWriting Tags")
                    print("-----------------------------------------------------------------------\n")
                    export_scene.invoke_tool_import()

            foundry_output.operation_stage("Updating tags", tags_end, 0.63 if lightmaps else 0.98)
            preservation = export_scene.reach_scenario_preservation
            if preservation is not None:
                preservation.finish()
            export_scene.postprocess_tags()
        export_scene.generate_imposter()
        if not for_cache_build:
            if lightmaps:
                foundry_output.operation_stage("Lightmapping", 0.63, 0.98)
            export_scene.lightmap()
            
            
    if context.scene != start_scene:
        schedule_start_scene_restore()
    return export_scene
