"""Shared layout and local collection filters for scenario workspaces."""
from dataclasses import dataclass, field
import json
from hashlib import sha256
from pathlib import Path

import bpy
from bpy.app.handlers import persistent

from .object_collections import ROOT as OBJECT_ROOT, PATH as OBJECT_PATH, SOURCE as OBJECT_SOURCE, ORDER, source_key


WORKSPACE = 'foundry_scenario_editing'
MODE = 'foundry_scenario_workspace_mode'
LAYOUT = 'foundry_objective_layout'
LAYOUT_VERSION = 9
SHOW_ALL = 'foundry_scenario_show_other_collections'
LOADED = 'foundry_scenario_workspace_content'
SCENARIO_TAB = 'Scenario'
INSPECTOR_TAB = 'Inspector'
OUTLINER_MODES = {'PLACEMENTS', 'OBJECTS', 'TRIGGERS', 'AI', 'BSP', 'MISSION', 'DRESSING'}
MODES = (
    ('DRESSING', 'Halo Set Dressing', 'Edit scenario decals, decorators, flocks, emitters, lights and cubemap points'),
    ('MISSION', 'Halo Mission Editing', 'Edit mission markers, script points, player starts, world and multiplayer settings'),
    ('PLACEMENTS', 'Halo AI Placements', 'Edit scenario AI spawn placements'),
    ('OBJECTS', 'Halo Scenario Objects', 'Edit scenario objects and their live transforms'),
    ('TRIGGERS', 'Halo Trigger Volumes', 'Edit box and sector trigger volumes'),
    ('OBJECTIVES', 'Halo AI Objectives', 'Edit objective tasks and area assignments'),
    ('AI', 'Halo AI Navigation', 'Edit AI zones, area boundaries and firing points'),
    ('BSP', 'Halo BSP & Clusters', 'Edit Reach skies, cluster settings and environment presets. Inspect BSPs, portals and zone sets'),
)
NAMES = {identifier: label for identifier, label, _ in MODES}
_visibility = {}
_origins = {}
_content_attempts = {}
_selection = {}


@dataclass
class SelectionHistory:
    location: tuple
    layer: object
    saved: dict = field(default_factory=dict)
    pending: tuple | None = None
    departure: tuple | None = None


def visibility_changed(self, context):
    _visibility.clear()
    if context.window is not None and mode(context.workspace):
        area = main_view(context.window.screen)
        if area is not None:
            filter_collections(context, context.window, area, mode(context.workspace))


class NWO_ScenarioObjectVisibility(bpy.types.PropertyGroup):
    __annotations__ = {block.replace(' ', '_'): bpy.props.BoolProperty(
        name=block.title(), description=f'Show {block} in this scenario workspace',
        default=True, update=visibility_changed) for block in ORDER}


def hidden_types(workspace):
    filters = workspace.nwo_scenario_object_visibility
    return tuple(block for block in ORDER if not getattr(filters, block.replace(' ', '_')))


def draw_object_visibility(layout, context):
    box = layout.box()
    box.label(text='Show Object Types', icon='HIDE_OFF')
    grid = box.grid_flow(columns=2, even_columns=True)
    for block in ORDER:
        grid.prop(context.workspace.nwo_scenario_object_visibility, block.replace(' ', '_'))


def content_present(scene, kind, path, root):
    """Recognise imports from older blends without recreating deleted markers."""
    relative = path.relative_to(root).as_posix()
    for collection in scene.collection.children_recursive:
        if kind == 'TRIGGERS' and collection.get('foundry_trigger_source', '').casefold() == str(path).casefold():
            return True
        if (kind == 'PLACEMENTS' and not collection.get('runtime_ai_generated')
                and collection.get('scenario_ai_id', '') == 'reach:' + relative.casefold()):
            return True
        if (kind == 'OBJECTS' and collection.get(OBJECT_ROOT)
                and collection.get(OBJECT_SOURCE) == source_key(relative)):
            return True
    return False


def load_content(context, kind, source, *, reload=False, discard=False):
    """Load missing references once, preserving edits and intentional deletions."""
    if kind == 'DRESSING':
        from . import cubemaps, decals, decorators, flocks, neuticles, lights, trigger_volumes
        path, root = trigger_volumes.source_path(source)
        decals.load(context, path, root)
        decorators.load(context, path, root)
        flocks.load(context, path, root)
        neuticles.load(context, path, root)
        lights.load(context, path, root)
        cubemaps.load(context, path, root, reload=reload)
        return
    if kind == 'AI':
        from . import patrols, air_hints, trigger_volumes
        path, root = trigger_volumes.source_path(source)
        patrols.load(context, path, root)
        air_hints.load(context, path, root)
        return
    if kind == 'MISSION':
        from . import mission, mission_dialogue, named_locations, performances, script_points, players, scavenger, spawn_settings, titles, trigger_volumes
        path, root = trigger_volumes.source_path(source)
        scavenger.load(context, path, root, reload=reload, discard=discard)
        mission_dialogue.load(context, path, root, reload=reload, discard=discard)
        titles.load(context, path, root, reload=reload, discard=discard)
        named_locations.load(context, path, root, reload=reload, discard=discard)
        spawn_settings.load(context, path, root, reload=reload, discard=discard)
        if performances.draft_for(context.scene).source:
            performances.load(context, path, root, reload=reload, discard=discard)
        for editor in (mission, script_points, players):
            draft = editor.draft_for(context.scene)
            if not draft.collection or (draft.source, draft.tags_root) != (str(path), str(root)):
                editor.load(context, path, root)
        return
    if kind == 'BSP':
        from . import skies, trigger_volumes
        path, root = trigger_volumes.source_path(source)
        skies.load(context, path, root, reload=reload, discard=discard)
        return
    if kind not in {'OBJECTS', 'TRIGGERS', 'PLACEMENTS'}:
        return
    from . import ai, trigger_volumes
    path, root = trigger_volumes.source_path(source)
    if kind=='PLACEMENTS':
        from . import cues
        cues.load(context,path,root)
    # IDProperty names are limited to 63 bytes, shorter than many tag paths.
    key = sha256(str(path).casefold().encode('utf-8')).hexdigest()[:40]
    loaded = dict(context.scene.get(LOADED, {}))
    modes = set(loaded.get(key, '').split(','))
    if kind in modes:
        if kind == 'PLACEMENTS':
            from . import ai_authoring
            ai_authoring.begin(context, path, root)
        elif kind == 'OBJECTS':
            from . import devices
            devices.begin(context, path, root)
        return
    if not content_present(context.scene, kind, path, root):
        if kind == 'TRIGGERS':
            trigger_volumes.import_volumes(context, path, root)
        elif kind == 'PLACEMENTS':
            from ...tags import scenario_ai
            ai.import_catalog(context, scenario_ai.read(root, path.relative_to(root).as_posix(), 'reach'))
        else:
            from .. import game_view_scene
            game_view_scene.prepare(context, path.relative_to(root).as_posix(), root, 'reach')
    if kind == 'OBJECTS':
        from . import object_edits
        object_edits.begin(context, path, root)
    elif kind == 'PLACEMENTS':
        from . import ai_authoring
        ai_authoring.begin(context, path, root)
    modes.add(kind)
    loaded[key] = ','.join(sorted(modes - {''}))
    context.scene[LOADED] = loaded
    _visibility.clear()


def mode(workspace):
    return workspace.get(MODE, 'OBJECTIVES') if workspace and workspace.get(WORKSPACE) else None


def main_view(screen):
    return max((area for area in screen.areas if area.type == 'VIEW_3D'),
               key=lambda area: area.width * area.height, default=None)


def remember_origin(window, workspace):
    if workspace is not None and mode(workspace) is None:
        _origins[window.as_pointer()] = workspace


def return_workspace(window):
    workspace = _origins.get(window.as_pointer()) if window else None
    if workspace is not None:
        try:
            if bpy.data.workspaces.get(workspace.name) == workspace:
                return workspace
        except ReferenceError:
            pass
    return None


def capture_selection(layer):
    def identity(ob):
        return (ob.session_uid, ob.name) if ob is not None else None
    return tuple(map(identity, layer.objects.selected)), identity(layer.objects.active)


def observe_workspace(window):
    key = window.as_pointer()
    workspace, scene, layer = window.workspace, window.scene, window.view_layer
    location = (workspace.session_uid, scene.session_uid, layer.name, mode(workspace))
    state = _selection.get(key)
    if state is None:
        state = _selection[key] = SelectionHistory(location, layer)
    elif state.location != location:
        old = state.location
        outgoing, state.departure = state.departure or state.pending, None
        state.pending = None
        if old[1] != location[1]:
            state.saved.clear()
        elif old[0] != location[0] and (old[3] or location[3]):
            try:
                state.saved[old[:3]] = outgoing if outgoing is not None else capture_selection(state.layer)
            except ReferenceError:
                pass
            state.pending = state.saved.get(location[:3], state.saved.get(old[:3]))
        state.location = location
    state.layer = layer
    return state


def switch_workspace(window, workspace, *, departing=None):
    state = observe_workspace(window)
    if window.workspace != workspace:
        state.departure = departing if departing is not None else capture_selection(window.view_layer)
        window.workspace = workspace


def restore_selection(window, area):
    state = observe_workspace(window)
    if state.pending is None:
        return
    selected, active = state.pending
    state.pending = None
    layer = window.view_layer
    objects = layer.objects
    if objects.active is not None and objects.active.mode != 'OBJECT':
        return
    space = area.spaces.active if area is not None else None
    by_uid = None

    def resolve(entry):
        nonlocal by_uid
        if entry is None:
            return None
        uid, name = entry
        ob = objects.get(name)
        if ob is None or ob.session_uid != uid:
            # An object can be renamed while using another editor. Resolve
            # by identity only on that uncommon path.
            if by_uid is None:
                by_uid = {item.session_uid: item for item in objects}
            ob = by_uid.get(uid)
        return ob if ob and not ob.hide_select and ob.visible_get(view_layer=layer, viewport=space) else None

    wanted = {ob for entry in selected if (ob := resolve(entry)) is not None}
    present = set(objects.selected)
    for ob in present-wanted:
        ob.select_set(False, view_layer=layer)
    for ob in wanted-present:
        ob.select_set(True, view_layer=layer)
    objects.active = resolve(active)


def draw_choices(layout, source, current):
    for identifier, label, _ in MODES:
        icon = 'RADIOBUT_ON' if identifier == current else 'RADIOBUT_OFF'
        operator = layout.operator('nwo.scenario_editing', text=label, icon=icon)
        operator.mode, operator.scenario = identifier, source


def collection_kind(collection):
    if (collection.get('foundry_scenario_decals') or collection.get('foundry_scenario_decorators')
            or collection.get('foundry_flocks') or collection.get('foundry_scenario_neuticles')
            or collection.get('foundry_scenario_lights') or collection.get('foundry_scenario_cubemaps')):
        return 'DRESSING'
    if (collection.get('foundry_mission_markers') or collection.get('foundry_ai_script_points')
            or collection.get('foundry_player_starts') or collection.get('foundry_named_locations')):
        return 'MISSION'
    if collection.get('foundry_environment_source') or collection.get('foundry_ceiling_design') or collection.get('foundry_scenario_airprobes'):
        return 'BSP'
    if collection.get('foundry_task_inspection'):
        return 'OBJECTIVES'
    if collection.get('foundry_ai_air_hints') or collection.get('foundry_ai_patrols') or collection.get('foundry_ai_navigation') or collection.get('foundry_ai_jump_hints'):
        return 'AI'
    if collection.get('runtime_owner'):
        return 'PLACEMENTS' if collection.get('runtime_ai_parent') else 'OBJECTS'
    if collection.get('foundry_ai_cues'):
        return 'PLACEMENTS'
    if collection.get('scenario_ai_id'):
        return 'PLACEMENTS'
    if collection.get('foundry_trigger_source'):
        return 'TRIGGERS'
    if collection.get(OBJECT_ROOT) or collection.get(OBJECT_PATH) or collection.get('nwo_scenario_object_placements'):
        return 'OBJECTS'
    return None


def layer_rows(layer):
    """Match Blender's collection operator indices: siblings before descendants."""
    yield layer
    yield from layer_children(layer.children)


def layer_children(children):
    yield from children
    for child in children:
        yield from layer_children(child.children)


def filter_collections(context, window, area, kind):
    space = area.spaces.active
    show_all = window.workspace.get(SHOW_ALL, False)
    hidden = hidden_types(window.workspace)
    region = next((region for region in area.regions if region.type == 'WINDOW'), None)
    if region is None:
        return False
    with context.temp_override(window=window, area=area, region=region):
        space.use_local_collections = True
        # Blender can run out of local collection slots in very large UI layouts.
        # Never call the collection operator if it would change global visibility.
        if not space.use_local_collections:
            return False
        parents = set()
        for index, layer in enumerate(layer_rows(window.view_layer.layer_collection)):
            if layer.exclude or layer.hide_viewport or layer.collection.hide_viewport or layer in parents:
                parents.update(layer.children)
                continue
            category = collection_kind(layer.collection)
            path = json.loads(layer.collection.get(OBJECT_PATH, '[]'))
            block = next((label for node, label in path if node == 'TYPE'), None)
            visible = (show_all or category is None or category == kind or (kind == 'AI' and collection_kind(layer.collection) == 'MISSION' and layer.collection.get('foundry_ai_script_points'))) and block not in hidden
            if kind == 'BSP' and not show_all:
                from . import zone_sets
                browser = context.window_manager.nwo_cluster_browser
                designers = browser.view == 'DESIGNERS'
                if designers and category == 'OBJECTS':visible = True
                if browser.view == 'PROBES' and browser.probe_kind == 'CUBEMAPS' and layer.collection == browser.cubemap_collection:
                    visible = True
                visible = visible and (designers or zone_sets.preview_visible(context.scene, layer.collection))
            # Restore matching branches as well as hiding the other kinds. All
            # changes stay local to this viewport; Layout and other views keep
            # their own collection visibility.
            if layer.visible_get() != visible:
                bpy.ops.object.hide_collection('EXEC_DEFAULT', False, collection_index=index, toggle=True)
            if not visible:
                parents.update(layer.children)
        area.tag_redraw()
    return True


def prepare_view(context, window, area):
    key = window.as_pointer()
    kind = mode(window.workspace)
    if kind and area is not None:
        from .zone_sets import preview_stamp
        browser = context.window_manager.nwo_cluster_browser
        panel = (browser.view, browser.probe_kind) if kind == 'BSP' else ()
        stamp = (panel, preview_stamp(window.scene) if kind == 'BSP' else (), window.workspace.as_pointer(),
                 area.as_pointer(), window.scene.as_pointer(), window.view_layer.as_pointer(), len(bpy.data.collections),
                 window.workspace.get(SHOW_ALL, False), hidden_types(window.workspace))
        if _visibility.get(key) != stamp:
            if not filter_collections(context, window, area, kind):
                return
            _visibility[key] = stamp
    else:
        _visibility.pop(key, None)
    restore_selection(window, area)


def update_visibility():
    context = bpy.context
    windows = set()
    for window in context.window_manager.windows:
        key = window.as_pointer()
        windows.add(key)
        observe_workspace(window)
        kind = mode(window.workspace)
        if kind is None:
            remember_origin(window, window.workspace)
            _content_attempts.pop(key, None)
            prepare_view(context, window, main_view(window.screen))
            continue
        if key in _layout_restore and not window.screen.show_fullscreen:
            _layout_restore.discard(key)
            # Undo can restore the template's three editors while keeping the
            # newer workspace version. Repair the missing Outliner once, after
            # Blender finishes restoring its screens; preserve the main view.
            if (kind in OUTLINER_MODES and not any(a.type == 'OUTLINER' for a in window.screen.areas)
                    and sum(a.type == 'VIEW_3D' for a in window.screen.areas) >= 3):
                window.workspace[LAYOUT] = min(window.workspace.get(LAYOUT, 0), LAYOUT_VERSION - 1)
        source = window.workspace.get('foundry_objective_source', '')
        content_stamp = (window.workspace.as_pointer(), window.scene.as_pointer(), source)
        if source and _content_attempts.get(key) != content_stamp:
            _content_attempts[key] = content_stamp
            try:
                with context.temp_override(window=window):
                    from . import objectives, clusters, trigger_volumes
                    path, root = trigger_volumes.source_path(source)
                    if kind == 'BSP':
                        state = clusters.browser(context)
                        if state is None or Path(state.source) != path:
                            clusters.load_browser(context, path, root)
                    else:
                        state = objectives.browser(context)
                        if state is None or Path(state.source) != path:
                            objectives.load_browser(context, path, root)
                    load_content(context, kind, source)
            except (OSError, ValueError, RuntimeError, AttributeError) as exc:
                context.window_manager.nwo_scenario_save_status = f'Workspace could not load: {exc}'
        if window.workspace.get(LAYOUT, 0) < LAYOUT_VERSION:
            # Finish a template if the user left before its setup timer fired.
            from .objectives import configure_workspace
            configure_workspace(window, window.workspace, attempts=0)
            continue
        prepare_view(context, window, main_view(window.screen))
    for records in (_visibility, _origins, _content_attempts, _selection):
        for key in records.keys() - windows:
            del records[key]
    _layout_restore.intersection_update(windows)
    return .5


@persistent
def rename_workspaces(_=None):
    for workspace in bpy.data.workspaces:
        name = NAMES.get(mode(workspace))
        if name and not workspace.name.startswith('Halo '):
            workspace.name = name


_layout_restore = set()


@persistent
def restore_layout(*_):
    _layout_restore.update(window.as_pointer() for window in bpy.context.window_manager.windows)


def register():
    bpy.utils.register_class(NWO_ScenarioObjectVisibility)
    bpy.types.WorkSpace.nwo_scenario_object_visibility = bpy.props.PointerProperty(type=NWO_ScenarioObjectVisibility)
    bpy.app.handlers.load_post.append(rename_workspaces)
    bpy.app.handlers.undo_post.append(restore_layout)
    bpy.app.handlers.redo_post.append(restore_layout)
    if not bpy.app.background:
        bpy.app.timers.register(rename_workspaces)
        bpy.app.timers.register(update_visibility, persistent=True)


def unregister():
    bpy.app.handlers.load_post.remove(rename_workspaces)
    bpy.app.handlers.undo_post.remove(restore_layout)
    bpy.app.handlers.redo_post.remove(restore_layout)
    _layout_restore.clear()
    for timer in (rename_workspaces, update_visibility):
        if bpy.app.timers.is_registered(timer):
            bpy.app.timers.unregister(timer)
    clear()
    del bpy.types.WorkSpace.nwo_scenario_object_visibility
    bpy.utils.unregister_class(NWO_ScenarioObjectVisibility)


def clear():
    _visibility.clear()
    _origins.clear()
    _content_attempts.clear()
    _selection.clear()
