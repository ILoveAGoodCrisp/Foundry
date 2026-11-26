from pathlib import Path
import addon_utils
from bpy.app.handlers import persistent
import bpy

from .tools.light_exporter import export_lights
from .tools.prefab_exporter import export_prefabs
from .tools.decal_exporter import export_decals
from .tools.decorator_exporter import export_decorators
from .tools.airprobe_exporter import export_airprobes
from .tools.scenario.metadata import export_scenario_metadata
from .tools.scenario.structure_metadata import export_structure_metadata
from .tools.scenario.objects import export_scenario_objects

from . import utils, runtime_state
from .exceptions import ExportCancelled

# -----------------------------------------------------------------------------
# Globals
# -----------------------------------------------------------------------------

load_handler_complete = False
_subscription_owner = None  # prevent msgbus GC


# -----------------------------------------------------------------------------
# MsgBus
# -----------------------------------------------------------------------------

def msgbus_callback(context):
    try:
        ob = context.object
        if ob and context.mode == "EDIT_MESH":
            highlight = ob.data.nwo.highlight
            if highlight:
                bpy.ops.nwo.face_attribute_color_all(enable_highlight=highlight)
    except Exception:
        pass


def subscribe(owner):
    bpy.msgbus.subscribe_rna(
        key=(bpy.types.Object, "mode"),
        owner=owner,
        args=(bpy.context,),
        notify=msgbus_callback,
        options={"PERSISTENT"},
    )


# -----------------------------------------------------------------------------
# Handlers
# -----------------------------------------------------------------------------

def load_projects():
    """Read project configurations and restore only the runtime UI selection."""
    projects = utils.setup_projects_list()
    if not getattr(bpy.context, "scene", None):
        return projects
    nwo = bpy.context.scene.nwo
    project = utils.resolve_scene_project(projects, nwo.scene_project_id,
                                         nwo.scene_project, nwo.scene_project_snapshot)
    utils.sync_project_selection(nwo, project)
    return projects

@persistent
def load_set_output_state(dummy):
    utils.foundry_output_state = utils.get_export_props().show_output


@persistent
def unlink_imported_instance_proxies(import_context):
    """Keep transferred proxies as mesh dependencies outside scene collections."""
    for item in import_context.import_items:
        if item.id_type != 'OBJECT':
            continue

        ob = item.id
        if ob is None or not ob.nwo.proxy_type:
            continue

        # Collection membership belongs to the collection, even for linked objects.
        for collection in ob.users_collection:
            if collection.is_editable:
                collection.objects.unlink(ob)


def add_imported_sets(items):
    """Explicitly register the sets used by appended objects and collections."""
    for id in items:
        if id is None or id.id_type is None:
            continue

        match id.id_type:
            case 'OBJECT':
                # RNA getters fall back to an existing table entry. Read the
                # authored names so appended sets can actually be recovered.
                region = id.nwo.get('region_name', '')
                permutation = id.nwo.get('permutation_name', '')
                if region:
                    utils.add_region(region)
                if permutation:
                    utils.add_permutation(permutation)

                if id.type == 'MESH':
                    for prop in id.data.nwo.face_props:
                        if prop.type == 'region' and prop.region:
                            utils.add_region(prop.region)

            case 'COLLECTION':
                match id.nwo.type:
                    case 'region':
                        if id.nwo.region:
                            utils.add_region(id.nwo.region)
                    case 'permutation':
                        if id.nwo.permutation:
                            utils.add_permutation(id.nwo.permutation)

@persistent
def load_handler(dummy):
    """Restore runtime state without changing saved scenes or graphs."""

    global load_handler_complete, _subscription_owner

    load_handler_complete = False
    runtime_state.clear()
    load_projects()
    # -------------------------------------------------------------------------
    # Resolve module reference
    # -------------------------------------------------------------------------

    module_name = bpy.context.preferences.addons[__package__].module
    for m in addon_utils.modules():
        if m.__name__ == module_name:
            utils.module = m
            break

    if not bpy.app.background:
        if _subscription_owner is None:
            _subscription_owner = object()
        bpy.msgbus.clear_by_owner(_subscription_owner)
        subscribe(_subscription_owner)
    load_handler_complete = True


def initialize_scene_defaults(scene):
    """Create missing metadata only for explicit setup or asset creation."""
    nwo = scene.nwo
    if not any(s.nwo.is_main_scene for s in bpy.data.scenes):
        nwo.is_main_scene = True
    if not nwo.regions_table:
        r = nwo.regions_table.add()
        r.old = "default"
        r.name = "default"

    if not nwo.permutations_table:
        p = nwo.permutations_table.add()
        p.old = "default"
        p.name = "default"

    default_scene_id = "010"
    if not nwo.cinematic_scenes:
        from .cinematic_setup import DEFAULT_SCENE_PLACEHOLDER
        c = nwo.cinematic_scenes.add()
        c.name = default_scene_id
        c.scene = nwo.id_data
        c[DEFAULT_SCENE_PLACEHOLDER] = True
    elif not nwo.sidecar_path or nwo.asset_type != 'cinematic':
        # Older Foundry versions stored this starter entry even in non-cinematic files.
        first_scene = nwo.cinematic_scenes[0]
        if (first_scene.name == "default" and first_scene.scene == scene
                and nwo.cinematic_scenes.get(default_scene_id) is None):
            first_scene.name = default_scene_id


def initialize_foundry(context):
    """Apply the same scene setup for explicit launch and project creation."""
    load_handler(context)
    initialize_scene_defaults(utils.get_scene_props().id_data)
    load_set_output_state(context)
    if context.space_data and context.space_data.type == 'VIEW_3D':
        context.space_data.show_region_ui = True
    bpy.app.timers.register(utils.set_foundry_panel_active, first_interval=0.01)
    nwo = utils.get_scene_props()
    projects = utils.get_prefs().projects
    if projects and not nwo.scene_project and not nwo.scene_project_id and not bpy.data.filepath:
        utils.set_scene_project(nwo, projects[0])


@persistent
def save_object_positions_to_tags(dummy):
    if not bpy.context or not bpy.context.scene:
        return

    nwo = utils.get_scene_props()
    if not utils.valid_nwo_asset():
        return

    if nwo.asset_type != 'scenario':
        return

    def sync(label, writer, *args, **kwargs):
        print(f"Exporting {label}")
        try:
            writer(*args, **kwargs)
        except ExportCancelled as error:
            utils.print_warning(f"{label} skipped on save. {error}")

    if nwo.scenario_objects_export_on_save:
        sync("Scenario Objects", export_scenario_objects, context=bpy.context)

    if nwo.scenario_metadata_export_on_save:
        sync("Scenario Metadata", export_scenario_metadata, context=bpy.context)

    if nwo.structure_metadata_export_on_save and utils.supports_game_feature('structure_metadata'):
        sync("Structure Metadata", export_structure_metadata, bpy.context)

    if nwo.prefabs_export_on_save and utils.is_corinth():
        sync("Prefabs", export_prefabs)

    if nwo.lights_export_on_save and utils.supports_game_feature('lighting_info'):
        sync("Lights", export_lights, *utils.get_asset_info())

    if nwo.decals_export_on_save and nwo.decals_from_blender:
        sync("Decals", export_decals)

    if nwo.decorators_export_on_save and nwo.decorators_from_blender:
        sync("Decorators", export_decorators, utils.is_corinth(bpy.context))

    if nwo.airprobes_export_on_save and nwo.airprobes_from_blender and utils.supports_game_feature('airprobes'):
        sync("Airprobes", export_airprobes)
