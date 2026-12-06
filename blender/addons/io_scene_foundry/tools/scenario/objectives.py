"""Reach objective tree, task inspector and area editing in a dedicated workspace."""
from dataclasses import dataclass, replace
from functools import partial
import json
from pathlib import Path
from textwrap import wrap

import bpy
from bpy.app.handlers import persistent
from mathutils import Vector

from ...coordinate_system import CoordinateSystem, axis_rotation
from ...tags import scenario_objectives
from ...tags import scenario_objective_edits as edits
from . import ai, clusters, jump_hints, objective_authoring, objective_behaviour, objective_draft, objective_live, objective_overlay, trigger_volumes, navigation, navigation_edit, navigation_playtest, navigation_rebuild, workspaces
from . import script_points, mission, players, patrols, air_hints, cues, multiplayer_placements
from . import task_directions


WORKSPACE = workspaces.WORKSPACE
WORKSPACE_SOURCE = 'foundry_objective_source'
_catalog = None
_objective_cache = {}
_overlay = objective_overlay.Overlay()
_navigation_overlay = objective_overlay.Overlay()
_reference_overlay = objective_overlay.Overlay()
_saved_projections = {}
_pending_projections = {}
_active_point_overlay = objective_overlay.Overlay()
_navigation_cache = {}
_preview_cache = {}
_draw_handle = None
_refreshing_objectives = False


def browser(context):
    state = context.window_manager.nwo_objective_browser
    source = context.scene.nwo_objective_draft.source
    return state if state.scene == context.scene and state.source == source and _catalog is not None else None


def objective(state):
    if _catalog is not None and state is not None and 0 <= state.objective_index < len(state.scene.nwo_objective_draft.objectives):
        key = state.scene.as_pointer(), state.objective_index
        if key in _objective_cache:
            return _objective_cache[key]
        base = (_catalog.objectives[state.objective_index] if state.objective_index < len(_catalog.objectives)
                else scenario_objectives.Objective('', '', (), ''))
        draft = state.scene.nwo_objective_draft
        if state.objective_index >= len(draft.objectives):
            return base
        row = draft.objectives[state.objective_index]
        if row.deleted:
            return None
        by_index = {item.index: item for item in base.tasks}
        from . import ai_task_references
        groups = ai_task_references.names(state.scene,'group',_catalog.squad_groups)
        project = ai_task_references.projector(state.scene)
        ordered, visited, pending = [], set(), [(row.first, -1, 0)]
        while pending:
            index, parent_row, depth = pending.pop()
            if index == -1:
                continue
            if index in visited or not 0 <= index < len(row.tasks) or row.tasks[index].deleted:
                return replace(base, hierarchy_warning='Task hierarchy is invalid. Reload before editing.')
            visited.add(index)
            item = row.tasks[index]
            flags = tuple(native for key, native in edits.FLAGS.items() if getattr(item, key))
            gi = project('group',item.squad_group,item.squad_group_key)
            group = groups[gi] if 0 <= gi < len(groups) else ''
            task = scenario_objectives.Task(index=index, name=item.tag_name, parent_row=parent_row, depth=depth,
                           has_children=item.first_child >= 0, flags=flags, priority=item.priority,
                           movement=item.movement, attitude=item.attitude, unit_filter=item.unit_filter,
                           squad_group=group, capacity=(item.capacity_min, item.capacity_max),
                           max_bodies=item.max_bodies, duration=item.duration, exhaustion_delay=item.exhaustion_delay,
                           conditions=by_index[index].conditions if index in by_index else (),
                           areas=tuple(scenario_objectives.AreaLink(a.zone, a.area, a.role) for a in item.areas))
            pending.extend(((item.next_sibling, parent_row, depth), (item.first_child, len(ordered), depth + 1)))
            ordered.append(task)
        zones = navigation_catalog(state).zones
        zone = zones[row.settings.zone].name if row.settings_loaded and 0 <= row.settings.zone < len(zones) else ''
        result = replace(base, name=row.name, zone=zone, tasks=tuple(ordered)) if len(ordered) == sum(not t.deleted for t in row.tasks) else base
        _objective_cache[key] = result
        return result
    return None


def task(state):
    active = objective(state)
    if active is not None and 0 <= state.task_index < len(active.tasks):
        return active.tasks[state.task_index]
    return None


def redraw(state, context):
    for window in context.window_manager.windows:
        for area in window.screen.areas:
            if area.type in {'VIEW_3D', 'PROPERTIES'}:
                area.tag_redraw()


def navigation_catalog(state):
    draft = navigation_edit.draft_for(state.scene)
    changes = draft.changes if draft and draft.revision == _catalog.revision else '{}'
    key = id(_catalog), changes
    if key not in _preview_cache:
        _preview_cache.clear()
        _preview_cache[key] = navigation.with_edits(_catalog, json.loads(changes))
    return _preview_cache[key]


def refresh_navigation_choices(context, *, selected=None):
    state = browser(context)
    if state is None:
        return
    zone = state.zones.get(state.zone_choice)
    area = state.navigation_areas.get(state.navigation_area)
    if selected is None:
        selected = f'{area.zone}:{area.area}' if area else str(zone.native_index) if zone else ''
    catalog = navigation_catalog(state)
    state.zones.clear()
    used = set()
    for index, item in enumerate(catalog.zones):
        if item.deleted:
            continue
        row = state.zones.add()
        row.name = item.name if item.name not in used else f'{item.name} [{index + 1}]'
        used.add(row.name)
        row.native_index = index
    zi, _, ai = (selected or '').partition(':')
    state.zone_choice = next((r.name for r in state.zones if str(r.native_index) == zi), state.zones[0].name if state.zones else '')
    choose_zone(state, context)
    state.navigation_area = next((r.name for r in state.navigation_areas if str(r.area) == ai), '')
    state.available_areas.clear()
    used.clear()
    for (zone, area), item in catalog.areas.items():
        row = state.available_areas.add()
        label = f'{item.zone_name} / {item.name}'
        row.name = label if label not in used else f'{label} [{zone}:{area}]'
        used.add(row.name)
        row.zone, row.area = zone, area
    if state.area_choice not in state.available_areas:
        state.area_choice = ''
    _navigation_cache.clear()
    _navigation_overlay.clear()
    _overlay.clear()


def choose_zone(state, context):
    state.navigation_areas.clear()
    zone = state.zones.get(state.zone_choice)
    if _catalog is not None and zone is not None:
        catalog = navigation_catalog(state)
        used = set()
        if zone.native_index >= len(catalog.zones):
            return
        for key in catalog.zones[zone.native_index].areas:
            area = catalog.areas[key]
            row = state.navigation_areas.add()
            row.name = area.name if area.name not in used else f'{area.name} [{key[1]}]'
            used.add(row.name)
            row.zone, row.area = key
    state.navigation_area = ''
    redraw(state, context)


def choose_area(state, context):
    if state.scene is not None:
        zone = state.zones.get(state.zone_choice)
        area = state.navigation_areas.get(state.navigation_area)
        state.scene.nwo_navigation_draft.selection = (f'{area.zone}:{area.area}' if area else
                                                       str(zone.native_index) if zone else '')
    navigation_playtest.task_choices(state, _catalog)
    redraw(state, context)


def navigation_selection(state, *, for_overlay=False):
    zone = state.zones.get(state.zone_choice) if state.navigation_scope == 'ZONE' else None
    zone_index = zone.native_index if zone is not None else -1
    area = state.navigation_areas.get(state.navigation_area) if zone_index >= 0 else None
    selected = zone_index, area.area if area is not None else -1
    draft = navigation_edit.draft_for(state.scene)
    active = draft.active if for_overlay and draft and draft.collection else ''
    changes = draft.changes if draft and draft.revision == _catalog.revision else '{}'
    key = selected, active, changes
    if key not in _navigation_cache:
        catalog = navigation_catalog(state)
        selection = navigation.select(catalog, *selected)
        if active:
            edit_key = tuple(map(int, active.split(':')))
            item = catalog.areas.get(edit_key)
            selection = replace(selection, areas=tuple(a for a in selection.areas if a is not item))
        if len(_navigation_cache) >= 16:
            _navigation_cache.clear()
        _navigation_cache[key] = selection
    return key, _navigation_cache[key]


@dataclass(frozen=True)
class ReferenceOverlay:
    key: tuple
    source: str
    areas: tuple
    unassigned: tuple
    visible: tuple
    directions: tuple = ()
    direction_index: int = -1
    spatial_frames: tuple = ()

    def frames(self):
        area_frames = navigation.frame_dependencies(self.areas, self.unassigned, outlines=self.visible[0],
                                                   points=any(self.visible[1:]))
        direction_frames = (point[1] for point in self.directions if point is not None and point[1] is not None)
        return tuple(dict.fromkeys((*area_frames, *direction_frames, *self.spatial_frames)))


def reference_overlay(context):
    mode = workspaces.mode(context.workspace)
    if mode == 'MISSION':
        from . import performance_viewport
        return performance_viewport.reference_overlay(context)
    if (mode not in {'AI', 'OBJECTIVES'} or (state := browser(context)) is None
            or not workspaces.editing_source(context.workspace, state.source)):
        return None
    prefix = state.scene.session_uid, state.source, mode, id(_catalog)
    if mode == 'AI':
        visible = (state.navigation_boundaries, state.navigation_points, state.navigation_unbound) if state.show_navigation else (False,) * 3
        areas = unassigned = hint_frames = ()
        key = hint_key = well_key = None
        active = jump_hints.jump_hint_frames.active_overlay(context)
        if active and active[0].source == state.source:
            _, ob, hint = active
            hint_frames = tuple(frame for frame in jump_hints.jump_hint_frames.records(hint) if frame is not None)
            hint_key = ob.session_uid, hint
        hint_draft = jump_hints.draft_for(context.scene)
        if hint_draft and hint_draft.source == state.source:
            well = jump_hints.well_hints.active_guide(hint_draft)
            if well and well.frames:
                hint_frames += well.frames
                well_key = well
        if any(visible):
            key, selected = navigation_selection(state, for_overlay=True)
            areas, unassigned = selected.areas, selected.framed_unassigned
        if any(visible) or hint_frames:
            return ReferenceOverlay((*prefix, key, visible, hint_key, well_key), state.source, areas, unassigned, visible,
                                    spatial_frames=hint_frames)
    if mode == 'OBJECTIVES' and (selected := task(state)) is not None:
        visible = state.show_areas, state.show_firing_points, False
        directions = ()
        direction_index = -1
        if state.inspector == 'DIRECTION' and (draft := selected_draft(context)) is not None:
            directions = task_directions.preview_points(draft.directions, _catalog.frames)
            direction_index = draft.direction_index
        if any(visible) or directions:
            catalog = navigation_catalog(state)
            key = id(catalog), selected.areas, directions
            return ReferenceOverlay((*prefix, key, visible), state.source, objective_overlay.selected_areas(catalog, selected),
                                    (), visible, directions, direction_index)


def load_saved_projection(scene, key, draft_for, requested_frames):
    from . import ai_frame_preview, save_history, script_point_frames
    draft = draft_for(scene)
    if (not draft or (draft.source, draft.tags_root) != key[:2]
            or (save_history.epoch(scene, draft.source), ai_frame_preview.pose_stamp(scene)) != key[3]):
        return None
    try:
        poses = script_point_frames.saved_poses(draft, requested_frames())
    except (ImportError, OSError, RuntimeError, ValueError):
        poses = {}
    if len(_saved_projections) >= 8:
        _saved_projections.pop(next(iter(_saved_projections)))
    result = (object(), poses) if poses else None
    _saved_projections[key] = result
    return result


def refresh_saved_projections():
    requests = tuple(_pending_projections.values())
    _pending_projections.clear()
    scenes = {scene.session_uid: scene for scene in bpy.data.scenes}
    for uid, key, draft_for, requested_frames in requests:
        if uid in scenes and key not in _saved_projections:
            load_saved_projection(scenes[uid], key, draft_for, requested_frames)
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()


def clear_saved_projections():
    _saved_projections.clear()
    _pending_projections.clear()
    if bpy.app.timers.is_registered(refresh_saved_projections):
        bpy.app.timers.unregister(refresh_saved_projections)


def reference_projection(context, overlay, *, defer=False):
    from .. import game_view
    if overlay is None:
        return None
    live = game_view._live
    if live is not None and live.scene == context.scene:
        controller = getattr(live, 'sapien_sync', None)
        if controller and live.window == context.window and not (live.suspended or controller.failed or controller.closed):
            return controller.navigation.projection(overlay.key)
        return None
    draft_for = objective_frame_draft if overlay.directions else navigation_edit.draft_for
    draft = draft_for(context.scene)
    if not draft or draft.source != overlay.source:
        return None
    return saved_projection(context, draft, draft_for, overlay.key, overlay.frames, defer=defer)


def objective_frame_draft(scene):
    return scene.nwo_objective_draft


def saved_projection(context, draft, draft_for, selection, requested_frames, *, defer):
    from . import ai_frame_preview, save_history
    key = (draft.source, draft.tags_root, context.scene.session_uid,
           (save_history.epoch(context.scene, draft.source), ai_frame_preview.pose_stamp(context.scene)),
           draft_for, selection)
    if key in _saved_projections:
        return _saved_projections[key]
    if defer:
        # The viewport may redraw several times while the user changes areas.
        # Read the latest selection's model poses outside the draw callback.
        _pending_projections[context.window.as_pointer(), draft_for] = (
            context.scene.session_uid, key, draft_for, requested_frames)
        if not bpy.app.timers.is_registered(refresh_saved_projections):
            bpy.app.timers.register(refresh_saved_projections)
        return None
    return load_saved_projection(context.scene, key, draft_for, requested_frames)


def draw_reference_overlay(context, mode, coordinates, *, xray, direction_xray=False):
    overlay = reference_overlay(context)
    if overlay is None:
        return
    projection = reference_projection(context, overlay, defer=True)
    revision, transforms = projection or (None, {})
    if projection and any(overlay.visible):
        colours = (navigation.COLOURS[1:] if mode == 'AI'
                   else (objective_overlay.AREA_COLOUR, objective_overlay.POINT_COLOUR, navigation.UNBOUND_COLOUR))
        widths = (1.8, 1.4, 2.4) if mode == 'AI' else (2.6, 1.8, 2.4)
        _reference_overlay.draw_geometry((overlay.key, revision, coordinates),
            lambda: navigation.projected_vertices(overlay.areas, overlay.unassigned, transforms, coordinates),
            overlay.visible, colours, widths, xray=xray)
    if overlay.directions:
        task_directions.draw_overlay((overlay.key, revision), overlay.directions, transforms, coordinates,
                                     overlay.direction_index, xray=direction_xray)


def accept_saved(context, path, saved_objectives, saved_navigation, ground_status=None, saved_ai=None):
    global _catalog
    state = browser(context)
    if state is None or state.source != str(path):
        return lambda: None
    before = _catalog
    selected_zone = state.zones.get(state.zone_choice)
    selected_area = state.navigation_areas.get(state.navigation_area)
    selected_key = (f'{selected_area.zone}:{selected_area.area}' if selected_area else
                    str(selected_zone.native_index) if selected_zone else '')
    ai_changed = bool(saved_ai and saved_ai.count)
    if ai_changed:
        data = json.loads(saved_ai.data)
        targets = [('GROUP', g['name']) for g in data['groups'] if g['name']]
        for squad in data['squads']:
            name = squad['fields']['name']
            if name:
                targets.append(('SQUAD', name))
                for kind, field in (('POINT', 'points'), ('FORMATION', 'formations')):
                    targets.extend((kind, name + '/' + p['fields']['name'])
                                   for p in squad.get(field, ()) if p['fields']['name'])
        _catalog = replace(_catalog, squad_groups=tuple(g['name'] for g in data['groups']), placement_targets=tuple(targets),
                           squads=tuple(s['fields']['name'] for s in data['squads']))
    navigation_playtest.note_saved(state)
    if saved_navigation is None and saved_objectives is None:
        return lambda: navigation_playtest.note_saved(state)
    if saved_navigation:
        _catalog = saved_navigation.catalog or navigation.with_edits(_catalog, saved_navigation.changes, saved_navigation.point_indices)
        ground_status = saved_navigation.ground_status
    if saved_objectives and saved_objectives.catalog:
        _catalog = saved_objectives.catalog
    revision = saved_navigation.revision if saved_navigation else saved_objectives.revision
    if saved_navigation is None and revision == _catalog.revision and not ground_status and not ai_changed and not (saved_objectives and saved_objectives.count):
        return lambda: navigation_playtest.note_saved(state)
    _catalog = navigation.with_ground_status(_catalog, ground_status)
    _catalog = replace(_catalog, revision=revision, draft=getattr(saved_objectives, 'data', _catalog.draft))
    if saved_navigation and saved_navigation.catalog:
        from ...tags.scenario_navigation_structure import remap_key
        refresh_navigation_choices(context, selected=remap_key(selected_key, saved_navigation.zone_indices, saved_navigation.area_indices) if selected_key else '')
    if _catalog.draft != before.draft:
        navigation_playtest.task_choices(state, _catalog)
    _objective_cache.clear()
    refresh_objective_choices(context)
    if ai_changed:
        navigation_playtest.choices(state, _catalog)
    _navigation_cache.clear()
    _navigation_overlay.clear()
    _overlay.clear()
    redraw(state, context)

    def rollback():
        global _catalog
        _catalog = before
        _objective_cache.clear()
        refresh_objective_choices(context)
        refresh_navigation_choices(context, selected=selected_key)
        navigation_playtest.note_saved(state)
        navigation_playtest.task_choices(state, _catalog)
        if ai_changed:
            navigation_playtest.choices(state, _catalog)
        _navigation_cache.clear()
        _navigation_overlay.clear()
        _overlay.clear()

    return rollback


def refresh_triggers(context):
    state = browser(context)
    if state is None:
        return
    state.triggers.clear()
    for ob in sorted(trigger_volumes.volume_objects(context.scene, Path(state.source)), key=lambda ob: ob.name):
        row = state.triggers.add()
        row.name, row.object = ob.name, ob
    active = context.view_layer.objects.active
    state.trigger_choice = active.name if active and active.name in state.triggers else ''
    redraw(state, context)


def choose_trigger(state, context):
    item = state.triggers.get(state.trigger_choice)
    ob = item.object if item is not None else None
    if (ob is not None and ob != context.view_layer.objects.active
            and ob.name in context.view_layer.objects and context.mode == 'OBJECT'):
        for selected in context.selected_objects:
            selected.select_set(False)
        ob.select_set(True)
        context.view_layer.objects.active = ob
    redraw(state, context)


def change_objective(state, context):
    if _refreshing_objectives:
        return
    state.scene.nwo_objective_draft.selected_objective = state.objective_index
    update_tree(state, context, preserve=False)
    redraw(state, context)


def change_task(state, context):
    if not _refreshing_objectives and state.scene is not None:
        selected = task(state)
        state.scene.nwo_objective_draft.selected_task = selected.index if selected else -1
    redraw(state, context)


def refresh_objective_choices(context, *, selected=None):
    global _refreshing_objectives
    state = browser(context)
    if state is None:
        return
    draft = context.scene.nwo_objective_draft
    oi, ti = selected if selected is not None else (draft.selected_objective, draft.selected_task)
    previous_objective = state.objective_index
    _refreshing_objectives = True
    try:
        state.objectives.clear()
        used = set()
        for i, item in enumerate(draft.objectives):
            if item.deleted:
                continue
            row = state.objectives.add()
            name = item.name or f'Objective {i + 1}'
            row.name = name if name not in used else f'{name} [{i + 1}]'
            row.native_index = i
            used.add(row.name)
        existing = {row.native_index for row in state.objectives}
        state.objective_index = oi if oi in existing else (state.objectives[0].native_index if state.objectives else -1)
        update_tree(state, context, preserve=state.objective_index == previous_objective)
        state.task_index = next((i for i, row in enumerate(state.tasks) if row.native_index == ti), 0 if state.tasks else -1)
        draft.selected_objective = state.objective_index
        draft.selected_task = state.tasks[state.task_index].native_index if state.task_index >= 0 else -1
    finally:
        _refreshing_objectives = False


def update_tree(state, context, preserve=True):
    previous = state.tasks[state.task_index].native_index if preserve and 0 <= state.task_index < len(state.tasks) else -1
    collapsed = {row.native_index: row.collapsed for row in state.tasks} if preserve else {}
    active = objective(state)
    state.tasks.clear()
    if active is not None:
        state.objective_choice = next((r.name for r in state.objectives if r.native_index == state.objective_index), '')
        for item in active.tasks:
            row = state.tasks.add()
            row.name = item.name
            row.native_index = item.index
            row.collapsed = collapsed.get(item.index, False)
    else:
        state.objective_choice = ''
    state.task_index = next((i for i, row in enumerate(state.tasks) if row.native_index == previous),
                            0 if state.tasks else -1)
    change_task(state, context)


def choose_objective(state, context):
    if _refreshing_objectives:
        return
    row = state.objectives.get(state.objective_choice)
    index = row.native_index if row else -1
    if index >= 0 and index != state.objective_index:
        state.objective_index = index


def open_direction_use(context, objective_name, task_name):
    state = browser(context)
    draft = context.scene.nwo_objective_draft
    matches = [(i, row) for i, row in enumerate(draft.objectives)
               if not row.deleted and row.name == objective_name]
    if state is None or len(matches) != 1:
        raise ValueError(f'Objective {objective_name!r} is missing or ambiguous in the Blender draft.')
    oi, row = matches[0]
    tasks = [i for i, item in enumerate(row.tasks) if not item.deleted and item.tag_name == task_name]
    if len(tasks) != 1:
        raise ValueError(f'Task {task_name!r} is missing or ambiguous in the Blender draft.')
    focus_objective_target(context, oi, tasks[0], inspector='DIRECTION')


def focus_objective_target(context, objective_index, task_index, *, inspector='TASK'):
    state = browser(context)
    if state is None:
        raise ValueError('Open the scenario’s objective tree first.')
    refresh_objective_choices(context, selected=(objective_index, task_index if task_index is not None else -1))
    active = objective(state)
    index = state.task_index
    if active is None or state.objective_index != objective_index:
        raise ValueError('The objective is unavailable in the objective tree.')
    if task_index is not None:
        if not 0 <= index < len(active.tasks) or active.tasks[index].index != task_index:
            raise ValueError('The task is unavailable in the objective tree.')
        query = state.task_query.strip().casefold()
        if query and not visible_tasks(active.tasks, (), query)[index]:
            state.task_query = ''
        parent = active.tasks[index].parent_row
        while parent >= 0:
            state.tasks[parent].collapsed = False
            parent = active.tasks[parent].parent_row
    state.inspector = inspector
    redraw(state, context)


def load_browser(context, path, tags_root, *, reload=False, discard=False):
    global _catalog
    from . import decals,decorators,flocks,neuticles,lights
    draft = context.scene.nwo_objective_draft
    same_source = bool(draft.source and Path(draft.source) == path and Path(draft.tags_root) == tags_root)
    if not discard and ((draft.pending and (reload or not same_source))
                        or navigation_edit.protects(context, path, tags_root, reload)
                        or jump_hints.protects(context, path, tags_root, reload)
                        or script_points.protects(context, path, tags_root, reload)
                        or mission.protects(context, path, tags_root, reload)
                        or players.protects(context, path, tags_root, reload)
                        or decals.protects(context, path, tags_root, reload)
                        or decorators.protects(context, path, tags_root, reload)
                        or flocks.protects(context, path, tags_root, reload)
                        or neuticles.protects(context, path, tags_root, reload)
                        or lights.protects(context, path, tags_root, reload)
                        or cues.protects(context, path, tags_root, reload)
                        or air_hints.protects(context, path, tags_root, reload)
                        or patrols.protects(context, path, tags_root, reload)):
        raise ValueError('Save the scenario changes first, or use Reload to discard them.')
    loaded = scenario_objectives.read(path, tags_root)
    if reload or discard:
        from . import save_history
        save_history.forget_external(context.scene,path)
    if not reload and same_source:
        if loaded.revision != draft.revision:
            raise ValueError('The objectives or their areas changed on disk. Reload Objectives to read the new tag.')
    jump_hints.reset(context, path, tags_root, reload=reload or discard)
    script_points.reset(context, path, tags_root, reload=reload or discard)
    mission.reset(context, path, tags_root, reload=reload or discard)
    players.reset(context, path, tags_root, reload=reload or discard)
    decals.reset(context, path, tags_root, reload=reload or discard)
    decorators.reset(context, path, tags_root, reload=reload or discard)
    flocks.reset(context, path, tags_root, reload=reload or discard)
    neuticles.reset(context, path, tags_root, reload=reload or discard)
    lights.reset(context, path, tags_root, reload=reload or discard)
    patrols.reset(context, path, tags_root, reload=reload or discard)
    air_hints.reset(context, path, tags_root, reload=reload or discard)
    cues.reset(context, path, tags_root, reload=reload or discard)
    navigation_edit.reset(context, path, tags_root, loaded.revision, discard=reload or discard)
    if reload or not same_source:
        objective_draft.initialize(context.scene, path, tags_root, loaded)
    else:
        objective_draft.upgrade(context.scene, loaded)
    state = context.window_manager.nwo_objective_browser
    previous = browser(context) if state.source == str(path) else None
    old_objective = objective(previous)
    old_task = task(previous)
    _catalog = loaded
    _objective_cache.clear()
    _overlay.clear()
    _navigation_cache.clear()
    _navigation_overlay.clear()
    state.scene = context.scene
    state.source = str(path)
    state.zones.clear()
    used_zones = set()
    for index, zone in enumerate(loaded.zones):
        row = state.zones.add()
        row.name = zone.name if zone.name not in used_zones else f'{zone.name} [{index + 1}]'
        used_zones.add(row.name)
        row.native_index = index
    state.zone_choice = state.zone_choice if state.zone_choice in state.zones else state.zones[0].name if state.zones else ''
    state.available_areas.clear()
    used_areas = set()
    for (zone, area), item in loaded.areas.items():
        row = state.available_areas.add()
        label = f'{item.zone_name} / {item.name}'
        row.name = label if label not in used_areas else f'{label} [{zone}:{area}]'
        used_areas.add(row.name)
        row.zone, row.area = zone, area
    state.area_choice = ''
    selected = (next((i for i, item in enumerate(loaded.objectives) if old_objective and item.name == old_objective.name),
                     0 if loaded.objectives else -1), old_task.index if old_task else -1)
    refresh_objective_choices(context, selected=selected if reload or not same_source else None)
    refresh_triggers(context)
    navigation_playtest.choices(state, loaded)
    refresh_navigation_choices(context)
    return loaded


def active_unbound(draft, area, coordinates):
    baseline = navigation_edit.display_data(draft.baseline)['points']
    to_halo = axis_rotation(coordinates.to_halo_rotation).to_3x3()
    for ob in draft.collection.objects:
        key = ob.get(navigation_edit.ROW)
        if ob.type != 'EMPTY' or not navigation_edit.is_firing_point(key) or not ob.nwo_navigation_point.ground_point:
            continue
        old = baseline.get(key)
        center = ob.matrix_world.translation
        if old and old.get('reference', -1) >= 0:
            if not ob.hide_get() and old.get('bound') is False:
                yield center
            continue
        if old is None or not key.isdecimal() or int(key) not in area.ground or int(key) in area.unbound or not navigation_edit.same_position(
                (to_halo @ center) * coordinates.to_world_scale, old['position']):
            yield center


def active_points_changed(*_):
    _active_point_overlay.key = None


@persistent
def update_active_points(scene, depsgraph):
    multiplayer_placements.collections_changed(depsgraph)
    if _active_point_overlay.key is None:
        return
    draft = navigation_edit.draft_for(scene)
    if not draft or not draft.collection:
        return
    for update in depsgraph.updates:
        item = update.id.original
        if item == draft.collection or (isinstance(item, bpy.types.Object) and item.name in draft.collection.objects
                                        and navigation_edit.is_firing_point(item.get(navigation_edit.ROW))):
            active_points_changed()
            return


def draw_overlay():
    context = bpy.context
    if not context.space_data.overlay.show_overlays:
        return
    mode = workspaces.mode(context.workspace)
    if mode == 'OBJECTS':
        multiplayer_placements.draw_overlay(context)
        return
    state = browser(context)
    if state is None or not workspaces.editing_source(context.workspace, state.source):
        return
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    if mode == 'DRESSING':
        from . import lights
        lights.draw_overlay(context)
    if mode == 'AI':
        jump_hints.draw_overlay(context)
    if mode == 'AI' and state.show_navigation:
        key, selection = navigation_selection(state, for_overlay=True)
        _navigation_overlay.draw_geometry((id(_catalog), key, coordinates),
            lambda: navigation.vertices(selection, coordinates),
            (state.navigation_zones, state.navigation_boundaries, state.navigation_points, state.navigation_unbound),
            navigation.COLOURS, (1.2, 1.8, 1.4, 2.4), xray=state.navigation_xray)
        selected, active, _ = key
        if state.navigation_unbound and active:
            draft = navigation_edit.draft_for(state.scene)
            active_key = tuple(map(int, active.split(':')))
            area = navigation_catalog(state).areas.get(active_key)
            if area and (selected[0] in {-1, active_key[0]} and selected[1] in {-1, active_key[1]}):
                _active_point_overlay.draw_geometry((id(_catalog), draft.collection.as_pointer(), coordinates),
                    lambda: (navigation.unbound_vertices(active_unbound(draft, area, coordinates), coordinates),),
                    (True,), (navigation.UNBOUND_COLOUR,), (2.4,), xray=state.navigation_xray)
    selected = task(state) if mode == 'OBJECTIVES' else None
    if selected is not None:
        _overlay.draw(navigation_catalog(state), selected, coordinates, state.show_areas, state.show_firing_points)
    if mode in {'AI', 'OBJECTIVES'}:
        draw_reference_overlay(context, mode, coordinates, xray=mode == 'OBJECTIVES' or state.navigation_xray,
                               direction_xray=state.direction_xray)


def frame_task(context, screen):
    state = browser(context)
    selected = task(state)
    if selected is None:
        return False
    areas = objective_overlay.selected_areas(navigation_catalog(state), selected)
    if projection := reference_projection(context, reference_overlay(context)):
        areas = (*areas, *navigation.projected_areas(areas, projection[1]))
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    points = [coordinates.position(p, world_units=True) for area in areas for p in (*area.outline, *area.firing_points)]
    return frame_points(screen, points, coordinates.distance(2, world_units=True))


def frame_points(screen, points, minimum):
    views = [area for area in screen.areas if area.type == 'VIEW_3D']
    viewport = max(views, key=lambda area: (not area.spaces.active.show_region_ui, area.width * area.height), default=None)
    if viewport is None:
        return False
    if not points:
        return False
    lower = Vector(tuple(min(p[axis] for p in points) for axis in range(3)))
    upper = Vector(tuple(max(p[axis] for p in points) for axis in range(3)))
    space = viewport.spaces.active
    view = space.region_3d
    view.view_location = (lower + upper) * 0.5
    view.view_distance = max((upper - lower).length * 1.3, minimum)
    space.clip_end = max(space.clip_end, view.view_distance * 4)
    if view.view_perspective == 'CAMERA':
        view.view_perspective = 'PERSP'
    viewport.tag_redraw()
    return True


def viewport_settings(context):
    area = max((a for a in context.screen.areas if a.type == 'VIEW_3D'),
               key=lambda a: a.width * a.height, default=None)
    if area is None:
        return None
    space = area.spaces.active
    from .. import game_view
    live = game_view._live
    shading = live.previous_shading if live is not None and live.space == space else space.shading.type
    return dict(rotation=tuple(space.region_3d.view_rotation), shading=shading,
                lens=space.lens, clip_start=space.clip_start, clip_end=space.clip_end,
                visibility={p.identifier: getattr(space, p.identifier) for p in space.bl_rna.properties
                            if p.identifier.startswith(('show_object_viewport_', 'show_object_select_'))})


def configure_visibility(space, settings=None):
    # The Asset Editor template hides all native object types. Its centre view
    # becomes a real scene viewport here; inherit the source view's filters.
    visibility = settings.get('visibility', {}) if settings else {}
    for prop in space.bl_rna.properties:
        if prop.identifier.startswith(('show_object_viewport_', 'show_object_select_')):
            setattr(space, prop.identifier, visibility.get(prop.identifier, True))


def configure_workspace(window, workspace, settings=None, attempts=40, *, inspector_category=None):
    context = bpy.context
    if window not in context.window_manager.windows[:] or workspace not in bpy.data.workspaces[:]:
        return None
    version = workspace.get(workspaces.LAYOUT, 0)
    if version >= workspaces.LAYOUT_VERSION:
        return None
    if window.workspace != workspace:
        if attempts:
            bpy.app.timers.register(partial(configure_workspace, window, workspace, settings, attempts - 1,
                                            inspector_category=inspector_category), first_interval=0.05)
        return None
    if window.screen.show_fullscreen:
        return None
    # Reuse Foundry's full-width native sidebar template. Each side is an
    # independent editor, so scrolling the inspector cannot hide the tree.
    areas = sorted(window.screen.areas, key=lambda area: area.x)
    if version < 4 and len(areas) == 1:
        with context.temp_override(window=window, area=areas[0]):
            bpy.ops.screen.area_split(direction='VERTICAL', factor=0.22)
    elif version < 4 and len(areas) == 2:
        with context.temp_override(window=window, area=areas[-1]):
            bpy.ops.screen.area_split(direction='VERTICAL', factor=0.66)
    else:
        viewport = workspaces.main_view(window.screen)
        if viewport is None:
            workspace[workspaces.LAYOUT] = workspaces.LAYOUT_VERSION
            return None
        sidebars = [area for area in areas if area.type == 'VIEW_3D' and area != viewport]
        left = next((area for area in sidebars if area.x < viewport.x), None)
        right = next((area for area in sidebars if area.x > viewport.x), None)
        if ((right is not None or version < 4) and workspaces.mode(workspace) in workspaces.OUTLINER_MODES
                and not any(area.type == 'OUTLINER' for area in areas)):
            right = split_outliner(window, right) if right is not None else None
            if right is None:
                # A layout switch may still be completing. Do not record a
                # finished layout when Blender could not split the inspector.
                if attempts:
                    bpy.app.timers.register(partial(configure_workspace, window, workspace, settings, attempts - 1,
                                                    inspector_category=inspector_category),
                                            first_interval=0.1)
                return None
        for area, category in ((left, workspaces.SCENARIO_TAB), (right, inspector_category or workspaces.INSPECTOR_TAB),
                               (viewport, '')):
            if area is None:
                continue
            space = area.spaces.active
            if area == viewport:
                # Saving and workspace switching now live in the Foundry bar.
                space.show_region_tool_header = True
                if version >= 4:
                    continue
            space.show_region_ui = bool(category)
            space.show_region_toolbar = not category
            space.show_region_tool_header = not category
            space.show_region_header = not category
            space.overlay.show_overlays = not category
            if category:
                bpy.app.timers.register(partial(configure_sidebar, window, area, category), first_interval=0.1)
            else:
                configure_visibility(space, settings)
                if settings is not None:
                    space.region_3d.view_rotation = settings['rotation']
                    space.shading.type = settings['shading']
                    for name in ('lens', 'clip_start', 'clip_end'):
                        setattr(space, name, settings[name])
        workspace[workspaces.LAYOUT] = workspaces.LAYOUT_VERSION
        from .. import game_view
        if version < 3 and game_view._live is None and workspaces.mode(workspace) == 'OBJECTIVES':
            with context.temp_override(window=window):
                frame_task(context, window.screen)
        return None
    if attempts:
        bpy.app.timers.register(partial(configure_workspace, window, workspace, settings, attempts - 1,
                                        inspector_category=inspector_category), first_interval=0.1)
    return None


def split_outliner(window, inspector):
    """Give the Outliner the top of the column and return the remaining inspector."""
    areas = tuple(window.screen.areas)
    sibling = next((area for area in areas if area != inspector and area.type == 'VIEW_3D'
                    and area.x == inspector.x and area.width == inspector.width), None)
    if sibling is None:
        region = next((region for region in inspector.regions if region.type == 'WINDOW'), None)
        if region is None:
            return None
        with bpy.context.temp_override(window=window, area=inspector, region=region):
            if bpy.ops.screen.area_split('EXEC_DEFAULT', direction='HORIZONTAL', factor=0.58) != {'FINISHED'}:
                return None
        sibling = next((area for area in window.screen.areas if area not in areas), None)
        if sibling is None:
            return None
        # Blender creates the new half above the existing inspector. Newly
        # split areas can still report the old coordinates in this callback.
        sibling.type = 'OUTLINER'
        return inspector
    lower, upper = sorted((inspector, sibling), key=lambda area: area.y)
    upper.type = 'OUTLINER'
    return lower


def configure_sidebar(window, area, category, attempts=20):
    if window not in bpy.context.window_manager.windows[:] or area not in window.screen.areas[:]:
        return None
    region = next((r for r in area.regions if r.type == 'UI'), None)
    if region is not None and not region.is_property_readonly('active_panel_category'):
        try:
            region.active_panel_category = category
            area.tag_redraw()
            return None
        except (AttributeError, TypeError):
            pass
    if attempts:
        bpy.app.timers.register(partial(configure_sidebar, window, area, category, attempts - 1), first_interval=0.1)
    return None


def focus_scenario_inspector(window, workspace, category, attempts=25):
    if window not in bpy.context.window_manager.windows[:] or workspace not in bpy.data.workspaces[:]:
        return None
    if window.workspace != workspace or workspace.get(workspaces.LAYOUT, 0) < workspaces.LAYOUT_VERSION:
        if attempts:
            bpy.app.timers.register(partial(focus_scenario_inspector, window, workspace, category, attempts - 1),
                                    first_interval=0.15)
        return None
    viewport = workspaces.main_view(window.screen)
    if viewport is not None:
        inspector = next((area for area in window.screen.areas if area.type == 'VIEW_3D' and area.x > viewport.x), viewport)
        inspector.spaces.active.show_region_ui = True
        configure_sidebar(window, inspector, category)
    return None


class NWO_ObjectiveRow(bpy.types.PropertyGroup):
    collapsed: bpy.props.BoolProperty(default=False)
    native_index: bpy.props.IntProperty()


class NWO_ObjectiveAreaChoice(bpy.types.PropertyGroup):
    zone: bpy.props.IntProperty()
    area: bpy.props.IntProperty()


class NWO_TriggerChoice(bpy.types.PropertyGroup):
    object: bpy.props.PointerProperty(type=bpy.types.Object)


class NWO_ObjectiveBrowser(bpy.types.PropertyGroup):
    scene: bpy.props.PointerProperty(type=bpy.types.Scene)
    source: bpy.props.StringProperty(subtype='FILE_PATH')
    triggers: bpy.props.CollectionProperty(type=NWO_TriggerChoice)
    trigger_choice: bpy.props.StringProperty(name='Trigger', update=choose_trigger)
    zones: bpy.props.CollectionProperty(type=NWO_ObjectiveRow)
    zone_choice: bpy.props.StringProperty(name='Zone', update=choose_zone)
    navigation_scope: bpy.props.EnumProperty(name='Display', items=(('ZONE', 'Zone', 'Choose one zone or area'),
        ('ALL', 'All Zones', 'Display the entire scenario')), default='ZONE', update=choose_area)
    navigation_areas: bpy.props.CollectionProperty(type=NWO_ObjectiveAreaChoice)
    navigation_area: bpy.props.StringProperty(name='Area', description='Leave empty to display all areas in the zone', update=choose_area)
    show_navigation: bpy.props.BoolProperty(name='Show Reference Overlay', default=True, update=redraw)
    navigation_zones: bpy.props.BoolProperty(name='Zone Bounds', description='Display a helper box enclosing the zone’s visible areas and firing points', default=True, update=redraw)
    navigation_boundaries: bpy.props.BoolProperty(name='Area Boundaries', default=True, update=redraw)
    navigation_points: bpy.props.BoolProperty(name='Firing Points', default=True, update=redraw)
    navigation_unbound: bpy.props.BoolProperty(name='Highlight Unbound Points', default=True, update=redraw,
        description='Mark ground firing points that need a navigation sector with red diamonds')
    navigation_xray: bpy.props.BoolProperty(name='Show Through Geometry', default=False, update=redraw)
    ai_placement_targets: bpy.props.CollectionProperty(type=navigation_playtest.NWO_AIPlacementChoice)
    ai_placement_status: bpy.props.StringProperty()
    playtest_tasks: bpy.props.CollectionProperty(type=navigation_playtest.NWO_AIPlaytestTask)
    playtest_task: bpy.props.StringProperty(name='Task')
    playtest_squads: bpy.props.CollectionProperty(type=NWO_ObjectiveRow)
    playtest_squad: bpy.props.StringProperty(name='Squad')
    live_inspect: bpy.props.BoolProperty(name='Live Task Inspection', default=True,
        description='Sample at most four tasks per second while this panel is visible; pause during Play Game', update=redraw)
    objectives: bpy.props.CollectionProperty(type=NWO_ObjectiveRow)
    objective_index: bpy.props.IntProperty(name='Objective', default=-1, update=change_objective)
    objective_choice: bpy.props.StringProperty(name='Objective', update=choose_objective)
    tasks: bpy.props.CollectionProperty(type=NWO_ObjectiveRow)
    task_index: bpy.props.IntProperty(name='Task', default=-1, update=change_task)
    task_query: bpy.props.StringProperty(name='Search Tasks', update=redraw)
    inspector: bpy.props.EnumProperty(name='Inspector', items=(('TASK', 'Task', 'Behaviour and limits'),
        ('AREAS', 'Areas', 'Assign zones and areas'), ('CONDITIONS', 'Scripts', 'Bind compiled scripts and inspect conditions'),
        ('BEHAVIOUR', 'Behaviour', 'Follow settings, inhibitors and dialogue'), ('LIVE', 'Live', 'Inspect the task in the running game'),
        ('DIRECTION', 'Direction', 'Edit the ordered points that define the task direction')),
        default='TASK', update=redraw)
    objective_settings: bpy.props.BoolProperty(name='Objective Settings', update=redraw)
    advanced: bpy.props.BoolProperty(name='Advanced Behaviour', update=redraw)
    available_areas: bpy.props.CollectionProperty(type=NWO_ObjectiveAreaChoice)
    area_choice: bpy.props.StringProperty(name='Find Area')
    show_areas: bpy.props.BoolProperty(name='Areas', description='Show the selected task’s area boundaries in teal',
                                      default=True, update=redraw)
    show_firing_points: bpy.props.BoolProperty(name='Firing Points', description='Show firing points in amber',
                                              default=True, update=redraw)
    direction_xray: bpy.props.BoolProperty(name='In Front', description='Show the task direction through geometry', update=redraw)


class NWO_OT_ScenarioEditing(bpy.types.Operator):
    bl_idname = 'nwo.scenario_editing'
    bl_label = 'Open Scenario Editing'
    bl_description = 'Open a dedicated workspace for this Reach scenario'
    bl_options = {'UNDO'}
    scenario: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    placement_identifier: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    script_point_set: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    script_point: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    direction_objective: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    direction_task: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    direction_point_use: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    performance_assignment: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    objective_target: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    navigation_use: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    ai_frame_use: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    ai_area_use: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    trigger_use: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    spawn_squad: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    spawn_name: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    spawn_kind: bpy.props.EnumProperty(items=(('SPAWN', 'Starting Point', ''), ('FORMATION', 'Formation', '')),
                                       options={'HIDDEN', 'SKIP_SAVE'})
    saved_spawn: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    mode: bpy.props.EnumProperty(items=workspaces.MODES, default='OBJECTIVES', options={'SKIP_SAVE'})
    reload: bpy.props.BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})
    discard: bpy.props.BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.placement_identifier:
            return 'Open Halo Scenario Objects and select the placement used for this baked probe'
        if properties.script_point_set:
            return 'Open the referenced script point or set in Halo Mission Editing'
        if properties.direction_point_use:
            return 'Open the attached point in the Halo AI Objectives direction inspector'
        if properties.direction_objective:
            return 'Open the referenced task in the Halo AI Objectives direction inspector'
        if properties.performance_assignment:
            return 'Open the referenced assignment in Halo Mission Editing'
        if properties.objective_target:
            return 'Open the assigned objective or task in Halo AI Objectives'
        if properties.navigation_use:
            return 'Open the attached navigation hint and select its point in Halo AI Navigation'
        if properties.ai_frame_use:
            return 'Open the attached AI cue or patrol waypoint in its authoring workspace'
        if properties.ai_area_use:
            return 'Open the attached AI area and select its geometry in Halo AI Navigation'
        if properties.trigger_use:
            return 'Open the attached box or sector in Halo Trigger Volumes'
        if properties.spawn_squad:
            return 'Open the referenced starting point or formation in Halo AI Placements'
        if properties.reload:
            return 'Reload the selected scenario in this workspace'
        return next(description for mode, _, description in workspaces.MODES if mode == properties.mode)

    @classmethod
    def poll(cls, context):
        return context.window is not None and context.screen is not None and not context.screen.show_fullscreen

    def workspace_mode(self, context):
        return self.mode if self.properties.is_property_set('mode') else workspaces.mode(context.workspace) or self.mode

    def invoke(self, context, event):
        from . import cubemaps, decals, decorators, flocks, neuticles, lights, mission_dialogue, mission_text, named_locations, performances, scavenger, skies, spawn_settings, titles
        mode = self.workspace_mode(context)
        cluster_mode = mode == 'BSP'
        draft = context.scene.nwo_cluster_draft if cluster_mode else context.scene.nwo_objective_draft
        try:
            source = self.scenario
            if not source:
                from ..haloscript_quick import panel_scenario
                source = panel_scenario(context.window_manager.nwo_haloscript.quick)
            path, root = trigger_volumes.source_path(source)
        except (OSError, ValueError, RuntimeError, AttributeError):
            return self.execute(context)
        if cluster_mode:
            from .environment import pending as environment_pending
            pending = environment_pending(draft)
            pending = pending or skies.protects(context, path, root, self.reload)
            from . import zone_sets
            from . import designer_zones
            dd = designer_zones.draft_for(context.scene)
            pending = pending or bool(dd and dd.baseline and designer_zones.edit_for(context, dd.source, dd.tags_root))
            zd = zone_sets.draft_for(context.scene)
            pending = pending or bool(zd and zd.baseline and zone_sets.edit_for(context, zd.source, zd.tags_root))
        else:
            pending = draft.pending
        if (pending and (self.reload or Path(draft.source) != path)) or (
                mode == 'DRESSING' and self.reload and cubemaps.protects(context, path)) or (
                mode == 'MISSION' and (scavenger.protects(context, path, root, self.reload)
                                       or mission_dialogue.protects(context, path, root, self.reload)
                                       or mission_text.protects(context, path, root, self.reload)
                                       or titles.protects(context, path, root, self.reload)
                                       or named_locations.protects(context, path, root, self.reload)
                                       or spawn_settings.protects(context, path, root, self.reload)
                                       or performances.protects(context, path, root, self.reload))) or (
                not cluster_mode and (navigation_edit.protects(context, path, root, self.reload)
                                      or jump_hints.protects(context, path, root, self.reload)
                                      or script_points.protects(context, path, root, self.reload)
                                      or mission.protects(context, path, root, self.reload)
                                      or players.protects(context, path, root, self.reload)
                                      or decals.protects(context, path, root, self.reload)
                                      or decorators.protects(context, path, root, self.reload)
                                      or flocks.protects(context, path, root, self.reload)
                                      or neuticles.protects(context, path, root, self.reload)
                                      or lights.protects(context, path, root, self.reload)
                                      or cues.protects(context, path, root, self.reload)
                                      or air_hints.protects(context, path, root, self.reload)
                                      or patrols.protects(context, path, root, self.reload))):
            self.discard = True
            title = 'Discard staged cluster assignments?' if cluster_mode else 'Discard staged scenario edits?'
            return context.window_manager.invoke_confirm(self, event, title=title,
                message='The saved scenario tag will be read again. Save Scenario Tag first to keep your edits.',
                confirm_text='Discard and Reload')
        return self.execute(context)

    def execute(self, context):
        try:
            source = self.scenario
            if not source:
                from ..haloscript_quick import panel_scenario
                source = panel_scenario(context.window_manager.nwo_haloscript.quick)
            path, root = trigger_volumes.source_path(source)
            mode = self.workspace_mode(context)
            departing = workspaces.capture_selection(context.window.view_layer)
            if mode == 'PLACEMENTS':
                from . import ai_authoring
                ai_authoring.check_scenario_switch(context, path, root)
            if mode == 'DRESSING' and self.reload and not self.discard:
                from . import cubemaps
                if cubemaps.protects(context, path):
                    raise ValueError('Save cubemap points or confirm discarding the edits before reloading.')
            if mode == 'MISSION' and not self.discard:
                from . import mission_dialogue, mission_text, named_locations, performances, scavenger, spawn_settings, titles
                if mission_text.protects(context, path, root, self.reload):
                    raise ValueError('Save mission objective text or confirm discarding the edits before reloading.')
                if scavenger.protects(context, path, root, self.reload):
                    raise ValueError('Save scavenger-hunt edits or confirm discarding them before reloading.')
                if mission_dialogue.protects(context, path, root, self.reload):
                    raise ValueError('Save mission dialogue edits or confirm discarding them before reloading.')
                if titles.protects(context, path, root, self.reload):
                    raise ValueError('Save cutscene titles or confirm discarding the edits before reloading.')
                if named_locations.protects(context, path, root, self.reload):
                    raise ValueError('Save named locations or confirm discarding the edits before reloading.')
                if spawn_settings.protects(context, path, root, self.reload):
                    raise ValueError('Save scenario settings or confirm discarding the edits before reloading.')
                if performances.protects(context, path, root, self.reload):
                    raise ValueError('Save performances or confirm discarding the edits before reloading.')
            if mode == 'BSP':
                from . import skies
                if not self.discard and skies.protects(context, path, root, self.reload):
                    raise ValueError('Save sky edits or confirm discarding them before reloading.')
                clusters.load_browser(context, path, root, reload=self.reload, discard=self.discard)
            else:
                state = browser(context)
                if self.reload or state is None or Path(state.source) != path:
                    load_browser(context, path, root, reload=self.reload, discard=self.discard)
            workspaces.load_content(context, mode, str(path), reload=self.reload, discard=self.discard)
            selected = None
            selected_collection = None
            inspector_category = None
            if mode == 'OBJECTS' and self.placement_identifier:
                from .object_edits import find_placement
                selected = find_placement(context.scene, path, root, self.placement_identifier)
                if selected.hide_select or selected.hide_viewport or selected.hide_get():
                    raise ValueError(f'Enable viewport selection and visibility for {selected.name} before editing it.')
            elif mode == 'MISSION' and self.script_point_set:
                selected = script_points.open_use(context, path, root, self.script_point_set, self.script_point)
            elif mode == 'MISSION' and self.performance_assignment:
                from . import performance_task_uses
                performance_task_uses.open_assignment(context, path, root, self.performance_assignment)
                inspector_category = workspaces.INSPECTOR_TAB
            elif mode == 'OBJECTIVES' and self.direction_point_use:
                from . import frame_direction_uses
                frame_direction_uses.open_use(context, path, root, self.direction_point_use)
                inspector_category = workspaces.INSPECTOR_TAB
            elif mode == 'OBJECTIVES' and self.direction_objective:
                open_direction_use(context, self.direction_objective, self.direction_task)
            elif mode == 'OBJECTIVES' and self.objective_target:
                from . import performance_task_uses
                performance_task_uses.open_objective(context, self.objective_target)
                inspector_category = workspaces.INSPECTOR_TAB
            elif mode == 'AI' and self.navigation_use:
                from . import frame_hint_uses
                selected, selected_collection = frame_hint_uses.open_use(context, path, root, self.navigation_use)
            elif mode == 'AI' and self.ai_area_use:
                from . import frame_navigation_uses
                selected, selected_collection = frame_navigation_uses.open_use(context, path, root, self.ai_area_use)
                inspector_category = workspaces.INSPECTOR_TAB
            elif mode in {'AI', 'PLACEMENTS'} and self.ai_frame_use:
                from . import frame_ai_uses
                kind = 'CUE' if mode == 'PLACEMENTS' else 'PATROL'
                selected, selected_collection = frame_ai_uses.open_use(context, path, root, self.ai_frame_use, kind)
                inspector_category = workspaces.INSPECTOR_TAB if kind == 'CUE' else 'Patrols'
            elif mode == 'TRIGGERS' and self.trigger_use:
                from . import frame_trigger_uses
                selected, selected_collection = frame_trigger_uses.open_use(context, path, self.trigger_use)
                inspector_category = workspaces.INSPECTOR_TAB
            elif mode == 'PLACEMENTS' and self.spawn_squad:
                selected_collection = ai_authoring.open_spawn_use(context, self.spawn_squad, self.spawn_name,
                                                                  self.spawn_kind, saved=self.saved_spawn)
            workspace = next((ws for ws in bpy.data.workspaces if workspaces.mode(ws) == mode), None)
            if workspace is None:
                template = Path(__file__).resolve().parents[2] / 'blends' / 'foundry_ui.blend'
                if not template.is_file():
                    raise RuntimeError('The Foundry workspace template is missing. Reinstall Foundry.')
                with bpy.data.libraries.load(str(template)) as (_, data_to):
                    data_to.workspaces = ['Foundry']
                workspace = data_to.workspaces[0]
                if workspace is None:
                    raise RuntimeError('Blender could not create the Scenario Editing workspace.')
                if 'foundry_window' in workspace:
                    del workspace['foundry_window']
                for screen in workspace.screens:
                    if 'foundry_window' in screen:
                        del screen['foundry_window']
                workspace[WORKSPACE] = True
                workspace[workspaces.LAYOUT] = 0
                workspace.use_pin_scene = False
            workspace.name = workspaces.NAMES[mode]
            workspace[workspaces.MODE] = mode
            if workspaces.SHOW_ALL not in workspace:
                workspace[workspaces.SHOW_ALL] = False
            version = workspace.get(workspaces.LAYOUT, 0)
            if version < workspaces.LAYOUT_VERSION:
                settings = viewport_settings(context) if version < 3 else None
                bpy.app.timers.register(partial(configure_workspace, context.window, workspace, settings,
                                                inspector_category=inspector_category),
                                        first_interval=0.05)
            workspace[WORKSPACE_SOURCE] = str(path)
            if mode == 'TRIGGERS':
                refresh_triggers(context)
            workspaces.remember_origin(context.window, context.workspace)
            if selected is not None and mode == 'OBJECTS':
                filters = workspace.nwo_scenario_object_visibility
                category = selected.nwo.scenario_object_type.replace(' ', '_')
                if not getattr(filters, category):
                    setattr(filters, category, True)
            workspaces.switch_workspace(context.window, workspace, departing=departing, select=selected,
                                        select_collection=selected_collection)
            if inspector_category:
                bpy.app.timers.register(partial(focus_scenario_inspector, context.window, workspace, inspector_category),
                                        first_interval=0.25)
        except (OSError, ValueError, RuntimeError, AttributeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_FrameObjectiveTask(bpy.types.Operator):
    bl_idname = 'nwo.frame_objective_task'
    bl_label = 'Frame Task'
    bl_description = 'Frame the selected task’s areas and firing points in the viewport'

    @classmethod
    def poll(cls, context):
        return in_workspace(context) and task(browser(context)) is not None

    def execute(self, context):
        if frame_task(context, context.screen):
            return {'FINISHED'}
        self.report({'INFO'}, 'This task has no world-space area geometry to frame.')
        return {'CANCELLED'}


class NWO_OT_ToggleObjectiveBranch(bpy.types.Operator):
    bl_idname = 'nwo.toggle_objective_branch'
    bl_label = 'Toggle Task Branch'
    row: bpy.props.IntProperty()

    def execute(self, context):
        state = browser(context)
        active = objective(state)
        if active is None or not 0 <= self.row < len(active.tasks):
            return {'CANCELLED'}
        item = state.tasks[self.row]
        item.collapsed = not item.collapsed
        parent = state.task_index
        while item.collapsed and parent >= 0:
            parent = active.tasks[parent].parent_row
            if parent == self.row:
                state.task_index = self.row
                break
        return {'FINISHED'}


def selected_draft(context):
    state = browser(context)
    selected = task(state)
    if selected is None:
        return None
    return context.scene.nwo_objective_draft.objectives[state.objective_index].tasks[selected.index]


def editable(context):
    state = browser(context)
    active = objective(state)
    return bool(active and not active.hierarchy_warning and not _catalog.has_separate_ai_tags
                and context.scene.library is None and context.scene.override_library is None)


class NWO_OT_MoveObjectiveTask(bpy.types.Operator):
    bl_idname = 'nwo.move_objective_task'
    bl_label = 'Move Task Branch'
    bl_description = 'Move this task and its children within the current parent, preserving native task identities and priority slots'
    bl_options = {'UNDO'}
    direction: bpy.props.EnumProperty(items=(('UP', 'Earlier', ''), ('DOWN', 'Later', '')))

    @classmethod
    def poll(cls, context):
        return editable(context) and selected_draft(context) is not None

    def execute(self, context):
        state = browser(context)
        selected = task(state)
        data = objective_draft.snapshot(context.scene)[state.objective_index]
        if not edits.move_sibling(data, selected.index, -1 if self.direction == 'UP' else 1):
            return {'CANCELLED'}
        row = context.scene.nwo_objective_draft.objectives[state.objective_index]
        with objective_draft.loading():
            row.first = data['first']
            for target, source in zip(row.tasks, data['tasks']):
                for key in edits.LINKS:
                    setattr(target, key, source[key])
        objective_draft.changed(row, context)
        return {'FINISHED'}


class NWO_OT_AssignObjectiveArea(bpy.types.Operator):
    bl_idname = 'nwo.assign_objective_area'
    bl_label = 'Assign Area'
    bl_description = 'Assign the chosen area to this task and preview its firing points'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return editable(context) and selected_draft(context) is not None

    def execute(self, context):
        state = browser(context)
        selected = selected_draft(context)
        choice = state.available_areas.get(state.area_choice)
        if choice is None:
            self.report({'ERROR'}, 'Choose a zone and area from Find Area.')
            return {'CANCELLED'}
        if any((a.zone, a.area) == (choice.zone, choice.area) for a in selected.areas):
            self.report({'WARNING'}, 'This area is already assigned to the task.')
            return {'CANCELLED'}
        available = navigation_catalog(state).areas
        if any(a.zone != choice.zone and (a.zone, a.area) in available for a in selected.areas):
            self.report({'ERROR'}, 'Use areas from one AI zone per task. Remove the other zone’s assignments first.')
            return {'CANCELLED'}
        if len(selected.areas) >= 64:
            self.report({'ERROR'}, 'A task can contain at most 64 area assignments.')
            return {'CANCELLED'}
        with objective_draft.loading():
            link = selected.areas.add()
            link.zone, link.area, link.role = choice.zone, choice.area, 'normal'
            selected.area_index = len(selected.areas) - 1
        objective_draft.changed(selected, context)
        return {'FINISHED'}


class NWO_OT_RemoveObjectiveArea(bpy.types.Operator):
    bl_idname = 'nwo.remove_objective_area'
    bl_label = 'Remove Area Assignment'
    bl_description = 'Remove the selected assignment from this task. The scenario area and firing points remain intact'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        selected = selected_draft(context)
        return editable(context) and selected is not None and 0 <= selected.area_index < len(selected.areas)

    def execute(self, context):
        selected = selected_draft(context)
        selected.areas.remove(selected.area_index)
        selected.area_index = min(selected.area_index, len(selected.areas) - 1)
        objective_draft.changed(selected, context)
        return {'FINISHED'}


_group_choices = []


def group_choices(self, context):
    global _group_choices
    _group_choices = [('-1', 'Any Squad Group', '')]
    if _catalog:
        from . import ai_task_references, ai_authoring
        names = ai_task_references.names(context.scene,'group',_catalog.squad_groups)
        sources = ai_task_references.sources(context.scene)
        keys = sources['group'] if sources else [f'g:{i}' for i in range(len(names))]
        _group_choices.extend((key,name,'') for key,name in zip(keys,names))
        return ai_authoring.enum_items(_group_choices)
    return _group_choices


class NWO_OT_ObjectiveSquadGroup(bpy.types.Operator):
    bl_idname = 'nwo.objective_squad_group'
    bl_label = 'Choose Squad Group Filter'
    bl_options = {'UNDO'}
    bl_property = 'group'
    group: bpy.props.EnumProperty(items=group_choices)

    @classmethod
    def poll(cls, context):
        return editable(context) and selected_draft(context) is not None

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        from . import ai_task_references
        sources = ai_task_references.sources(context.scene)
        keys = sources['group'] if sources else [f'g:{i}' for i in range(len(_catalog.squad_groups))]
        if self.group != '-1' and self.group not in keys:
            self.report({'ERROR'},'That squad group was removed. Choose another group.')
            return {'CANCELLED'}
        selected = selected_draft(context)
        selected.squad_group = keys.index(self.group) if self.group != '-1' else -1
        selected.squad_group_key = self.group if self.group != '-1' else ''
        objective_draft.changed(selected,context)
        return {'FINISHED'}


def visible_tasks(tasks, collapsed, query):
    if query:
        matches = set()
        for index, item in enumerate(tasks):
            if query in item.name.casefold():
                while index >= 0 and index not in matches:
                    matches.add(index)
                    index = tasks[index].parent_row
        return [i in matches for i in range(len(tasks))]
    visible = []
    for item in tasks:
        parent = item.parent_row
        visible.append(parent < 0 or (visible[parent] and not collapsed[parent]))
    return visible


class NWO_UL_ScenarioObjectiveTasks(bpy.types.UIList):
    def filter_items(self, context, data, propname):
        active = objective(data)
        if active is None:
            return [], []
        visible = visible_tasks(active.tasks, [item.collapsed for item in data.tasks],
                                (data.task_query or self.filter_name).strip().casefold())
        return [self.bitflag_filter_item if item else 0 for item in visible], []

    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        active = objective(data)
        if active is None or index >= len(active.tasks):
            return
        task = active.tasks[index]
        row = layout.row(align=True)
        for _ in range(min(task.depth, 6)):
            row.separator(factor=1.45)
        if task.has_children:
            row.operator('nwo.toggle_objective_branch', text='', emboss=False,
                         icon='TRIA_RIGHT' if item.collapsed else 'TRIA_DOWN').row = index
        else:
            row.label(text='', icon='DOT')
        row.label(text=item.name, icon='FILTER' if 'gate' in task.flags else 'NONE')
        if 'DISABLE' in task.flags:
            row.label(text='', icon='HIDE_ON')
        value = objective_live.sample(data, task.index)
        if value:
            row.label(text=f'{value[0]} · {value[1]}')


class NWO_UL_ObjectiveAreas(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        state = browser(context)
        area = navigation_catalog(state).areas.get((item.zone, item.area)) if state else None
        row = layout.row(align=True)
        row.label(text=area.name if area else 'Unresolved Area', icon='OUTLINER_DATA_MESH' if area else 'ERROR')
        row.label(text=item.role.title())


class NWO_OT_FrameAINavigation(bpy.types.Operator):
    bl_idname = 'nwo.frame_ai_navigation'
    bl_label = 'Frame AI Selection'
    bl_description = 'Frame the displayed zone or area and its firing positions'

    @classmethod
    def poll(cls, context):
        return browser(context) is not None

    def execute(self, context):
        key, selection = navigation_selection(browser(context))
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        positions = selection.points
        if projection := reference_projection(context, reference_overlay(context)):
            transforms = projection[1]
            areas = navigation.projected_areas(selection.areas, transforms)
            positions += tuple(p for area in areas for p in (*area.outline, *area.firing_points))
            positions += tuple(p for local in selection.framed_unassigned if (p := local.world(transforms)) is not None)
        points = [coordinates.position(p, world_units=True) for p in positions]
        draft = navigation_edit.draft_for(context.scene)
        if draft.collection is not None and draft.active == ':'.join(map(str, key[0])):
            edited_points = []
            for ob in draft.collection.objects:
                if ob.hide_get():
                    continue
                if ob.get(navigation_edit.ROW) == navigation_edit.OUTLINE:
                    try:
                        edited_points.extend(navigation_edit.curve_positions(ob))
                    except ValueError:
                        pass
                elif ob.get(navigation_edit.ROW) is not None:
                    edited_points.append(ob.matrix_world.translation.copy())
            if edited_points:
                points = edited_points
        if points:
            from .. import game_view
            live = game_view._live
            if live is not None and live.window == context.window and live.camera_source == 'GAME':
                live.set_camera_source('BLENDER')
        if frame_points(context.screen, points, coordinates.distance(2, world_units=True)):
            return {'FINISHED'}
        self.report({'INFO'}, 'This selection has no world-space AI geometry.')
        return {'CANCELLED'}


class NWO_OT_RefreshScenarioTriggers(bpy.types.Operator):
    bl_idname = 'nwo.refresh_scenario_triggers'
    bl_label = 'Refresh Scene Trigger List'
    bl_description = 'Refresh the picker from the trigger volumes already in this Blender scene'

    @classmethod
    def poll(cls, context):
        return browser(context) is not None

    def execute(self, context):
        refresh_triggers(context)
        return {'FINISHED'}


def in_workspace(context):
    return bool(context.workspace and context.workspace.get(WORKSPACE))


class NWO_OT_ScenarioWorkspaceBack(bpy.types.Operator):
    bl_idname = 'nwo.scenario_workspace_back'
    bl_label = 'Return to Previous Workspace'
    bl_description = 'Return to the workspace you were using before entering Halo Scenario Editing'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return (in_workspace(context) and context.screen is not None and not context.screen.show_fullscreen
                and workspaces.return_workspace(context.window) is not None)

    def execute(self, context):
        workspaces.switch_workspace(context.window, workspaces.return_workspace(context.window))
        return {'FINISHED'}


class NWO_MT_ScenarioWorkspaces(bpy.types.Menu):
    bl_label = 'Scenario Workspaces'
    bl_description = 'Open a Reach workspace for scenario objects, triggers, or AI'

    def draw(self, context):
        if in_workspace(context):
            draft = context.scene.nwo_cluster_draft if workspaces.mode(context.workspace) == 'BSP' else context.scene.nwo_objective_draft
            source = draft.source or context.workspace.get(WORKSPACE_SOURCE, '')
            previous = workspaces.return_workspace(context.window)
            if previous is not None:
                self.layout.operator('nwo.scenario_workspace_back', text=f'Back to {previous.name}', icon='LOOP_BACK')
                self.layout.separator()
        else:
            from .scenario_save import toolbar_source
            source = toolbar_source(context)
            if not source:
                self.layout.label(text='Select a scenario in Halo Bridge', icon='INFO')
                return
        workspaces.draw_choices(self.layout, source, workspaces.mode(context.workspace))


class NWO_PT_ScenarioObjectives(bpy.types.Panel):
    bl_label = 'Scenario Editing'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.SCENARIO_TAB

    @classmethod
    def poll(cls, context):
        return in_workspace(context) and context.area.type == 'VIEW_3D'

    def draw(self, context):
        layout = self.layout
        mode = workspaces.mode(context.workspace)
        if workspaces.SHOW_ALL in context.workspace:
            layout.prop(context.workspace, f'["{workspaces.SHOW_ALL}"]', text='Show Other Scenario Collections')
        from .. import game_view, game_view_launch
        if game_view._live is not None:
            game_view.draw_button(layout, game_view._live.session, context=context)
        elif game_view_launch.recovery_for(context) is not None:
            game_view.draw_button(layout, None, context=context)
        if mode == 'BSP':
            clusters.draw(layout, context, context.workspace.get(WORKSPACE_SOURCE, ''))
            return
        state = browser(context)
        if state is None:
            draft = context.scene.nwo_objective_draft
            source = draft.source or context.workspace.get(WORKSPACE_SOURCE)
            if source:
                layout.operator('nwo.scenario_editing', text=f'Open {Path(source).name}', icon='FILE_FOLDER').scenario = source
                reload = layout.operator('nwo.scenario_editing', text='Reload from Scenario Tag', icon='FILE_REFRESH')
                reload.scenario, reload.reload = source, True
            layout.operator('nwo.scenario_editing', text='Load Halo Bridge Scenario', icon='FILE_REFRESH')
            return
        row = layout.row(align=True)
        draft = context.scene.nwo_objective_draft
        row.label(text=Path(state.source).name, icon='FILE_BLEND')
        if mode == 'OBJECTS':
            reload = row.row(align=True)
            reload.enabled = game_view._live is None or game_view._live.scene != context.scene
            reload.operator('nwo.refresh_scenario_objects', text='', icon='FILE_REFRESH').scenario = state.source
        else:
            reload = row.operator('nwo.scenario_editing', text='', icon='FILE_REFRESH')
            reload.scenario, reload.reload = state.source, True
        if mode == 'DRESSING':
            from . import cubemaps, decals, decorators, flocks, neuticles, lights
            dressing = decorators.draft_for(context.scene)
            layout.prop(dressing, 'section', text='')
            {'DECALS': decals, 'DECORATORS': decorators, 'FLOCKS': flocks, 'NEUTICLES': neuticles,
             'LIGHTS': lights, 'CUBEMAPS': cubemaps}[dressing.section].draw(layout, context)
            return
        if mode == 'MISSION':
            mission.draw_actions(layout, context)
            return
        if mode == 'PLACEMENTS':
            from . import ai_authoring
            if _catalog.has_separate_ai_tags:
                layout.label(text='AI placements use separate scenario resources', icon='LOCKED')
            ai_authoring.draw_actions(layout, context)
            cues.draw_actions(layout,context)
            layout.operator('nwo.import_ai_spawns', icon='IMPORT').scenario = state.source
            navigation_playtest.draw_placement(layout, context, state)
            layout.label(text='Select a spawn or cue to edit.')
            return
        if mode == 'OBJECTS':
            from . import object_authoring, placement_tools
            placement_tools.draw(layout)
            object_authoring.draw(layout, context)
            from . import devices
            devices.draw(layout, context)
            workspaces.draw_object_visibility(layout, context)
            from .. import haloscript, haloscript_transform
            try:
                session = haloscript._selected(context)
            except (OSError, ValueError):
                session = None
            haloscript_transform.draw(layout, context, session, session is not None and haloscript._busy(session.pid))
            return
        if mode == 'TRIGGERS':
            trigger_volumes.draw(layout, context, state.source, 'reach')
            row = layout.row(align=True)
            row.enabled = context.mode == 'OBJECT'
            row.prop_search(state, 'trigger_choice', state, 'triggers', text='Trigger')
            row.operator('nwo.refresh_scenario_triggers', text='', icon='FILE_REFRESH')
            return
        if mode == 'AI':
            if not _catalog.has_separate_ai_tags:
                navigation_rebuild.draw(layout, context)
            layout.prop(state, 'show_navigation')
            col = layout.column()
            col.prop(state, 'navigation_scope', expand=True)
            if state.navigation_scope == 'ZONE':
                col.prop_search(state, 'zone_choice', state, 'zones', text='Zone')
                col.prop_search(state, 'navigation_area', state, 'navigation_areas', text='Area')
                if not state.navigation_area:
                    col.label(text='All areas in this zone')
            col.separator()
            display = col.column()
            display.active = state.show_navigation
            for key in ('navigation_zones', 'navigation_boundaries', 'navigation_points', 'navigation_unbound', 'navigation_xray'):
                display.prop(state, key)
            col.operator('nwo.frame_ai_navigation', icon='VIEWZOOM')
            return
        layout.label(text='Staged objective changes' if draft.pending else 'No staged objective changes',
                     icon='DOT' if draft.pending else 'CHECKMARK')
        if objective_authoring.NWO_OT_RetryObjectiveSync.poll(context):
            layout.operator('nwo.retry_objective_sync', icon='FILE_REFRESH')
        if _catalog.has_separate_ai_tags:
            layout.label(text='Separate AI tags · reference only', icon='LOCKED')
        row = layout.row(align=True)
        row.operator('nwo.add_objective_entry', text='New Objective', icon='ADD').kind = 'OBJECTIVE'
        row.operator('nwo.rename_objective_entry', text='', icon='GREASEPENCIL').kind = 'OBJECTIVE'
        row.operator('nwo.delete_objective_entry', text='', icon='TRASH').kind = 'OBJECTIVE'
        if not state.objectives:
            layout.label(text='This scenario has no objectives in its main tag.')
            return
        row = layout.row(align=True)
        row.prop_search(state, 'objective_choice', state, 'objectives', text='Objective')
        row.operator('nwo.find_performance_task_uses', text='', icon='VIEWZOOM').whole_objective = True
        reassign = row.row(align=True)
        reassign.enabled = editable(context)
        reassign.operator('nwo.reassign_performance_task_uses', text='', icon='FILE_REFRESH').whole_objective = True
        active = objective(state)
        if active is not None:
            objective_behaviour.draw_settings(layout, context, state)
            title = f'Tasks · {active.zone}' if active.zone else 'Tasks'
            layout.label(text=title, icon='GROUP')
            if active.hierarchy_warning:
                layout.label(text=active.hierarchy_warning, icon='ERROR')
            layout.prop(state, 'task_query', text='Search', icon='VIEWZOOM')
            objective_live.touch(context)
            rows = min(18, max(4, len(active.tasks)))
            layout.template_list('NWO_UL_ScenarioObjectiveTasks', '', state, 'tasks', state, 'task_index', rows=rows)
            row = layout.row(align=True)
            row.enabled = editable(context)
            op = row.operator('nwo.add_objective_entry', text='Root Task', icon='ADD')
            op.kind, op.child = 'TASK', False
            child = row.row(align=True)
            child.enabled = task(state) is not None
            op = child.operator('nwo.add_objective_entry', text='Child Task', icon='ADD')
            op.kind, op.child = 'TASK', True
            child.operator('nwo.delete_objective_entry', text='', icon='TRASH').kind = 'TASK'
            row = layout.row(align=True)
            row.enabled = editable(context)
            selected = task(state)
            siblings = [t.index for t in active.tasks if selected and t.parent_row == selected.parent_row]
            position = siblings.index(selected.index) if selected else -1
            up, down = row.row(align=True), row.row(align=True)
            up.enabled = position > 0
            down.enabled = 0 <= position < len(siblings) - 1
            up.operator('nwo.move_objective_task', text='Earlier', icon='TRIA_UP').direction = 'UP'
            down.operator('nwo.move_objective_task', text='Later', icon='TRIA_DOWN').direction = 'DOWN'
        row = layout.row(align=True)
        row.prop(state, 'show_areas', toggle=True)
        row.prop(state, 'show_firing_points', toggle=True)
        layout.operator('nwo.frame_objective_task', icon='VIEWZOOM')


class NWO_PT_ScenarioDressingInspector(bpy.types.Panel):
    bl_label = 'Selected Placement'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB

    @staticmethod
    def kind(context):
        from . import cubemaps, flocks, lights, neuticles

        if workspaces.mode(context.workspace) != 'DRESSING' or context.object is None:
            return None
        if flocks.NWO_PT_FlockPoint.poll(context):
            return 'FLOCK'
        if neuticles.NWO_PT_NeuticleProperties.poll(context):
            return 'EMITTER'
        if lights.NWO_PT_ScenarioLightVolume.poll(context):
            return 'LIGHT'
        if cubemaps.selected(context, cubemaps.editor_collection(context)):
            return 'CUBEMAP'
        return None

    @classmethod
    def poll(cls, context):
        return cls.kind(context) is not None

    def draw(self, context):
        from . import cubemaps, flocks, lights, neuticles

        layout = self.layout
        kind = self.kind(context)
        if kind == 'FLOCK':
            layout.label(text='Flock Marker', icon='EMPTY_DATA')
            flocks.draw_point(layout, context)
        elif kind == 'EMITTER':
            neuticles.draw_properties(layout, context)
        elif kind == 'LIGHT':
            lights.properties(layout, context, lights.draft_for(context.scene))
        elif kind == 'CUBEMAP':
            layout.label(text='Cubemap Point', icon='LIGHTPROBE_SPHERE')
            layout.use_property_split = True
            cubemaps.draw_properties(layout, context.object.nwo, 'reach')


class NWO_PT_ScenarioTaskInspector(bpy.types.Panel):
    bl_label = 'Task Inspector'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB

    @classmethod
    def poll(cls, context):
        return workspaces.mode(context.workspace) == 'OBJECTIVES' and browser(context) is not None

    def draw(self, context):
        state = browser(context)
        item = task(state)
        layout = self.layout
        if item is None:
            layout.label(text='Select an objective task.' if state.objectives else 'No objective tasks in this scenario.')
            return
        draft = selected_draft(context)
        objective_live.touch(context)
        layout.prop(state, 'inspector', text='View')
        if state.inspector == 'LIVE':
            objective_live.draw(layout, context, state, item)
            return
        if state.inspector == 'CONDITIONS':
            objective_behaviour.draw_scripts(layout, context, draft, item)
            return
        content = layout.column()
        content.enabled = editable(context)
        if state.inspector == 'DIRECTION':
            task_directions.draw(content, draft)
            layout.prop(state, 'direction_xray')
            return
        if state.inspector == 'BEHAVIOUR':
            objective_behaviour.draw_behaviour(content, context, draft)
            return
        if state.inspector == 'AREAS':
            content.label(text=f'{len(draft.areas)} assigned areas', icon='GROUP')
            content.template_list('NWO_UL_ObjectiveAreas', '', draft, 'areas', draft, 'area_index', rows=4)
            if 0 <= draft.area_index < len(draft.areas):
                link = draft.areas[draft.area_index]
                area = navigation_catalog(state).areas.get((link.zone, link.area))
                if area is not None:
                    content.label(text=f'{area.zone_name} · {len(area.firing_points)} firing points')
                    if not area.outline or area.skipped_points:
                        content.label(text='Some area geometry is not in world space.', icon='INFO')
                row = content.row(align=True)
                row.prop(link, 'role', text='')
                row.prop(link, 'goal')
                row.operator('nwo.remove_objective_area', text='', icon='X')
            content.separator()
            content.prop_search(state, 'area_choice', state, 'available_areas', text='Find Area', icon='VIEWZOOM')
            content.operator('nwo.assign_objective_area', icon='ADD')
            return
        row = content.row(align=True)
        row.prop(draft, 'tag_name', text='')
        row.operator('nwo.rename_objective_entry', text='', icon='GREASEPENCIL').kind = 'TASK'
        active = objective(state)
        parent = active.tasks[item.parent_row].name if item.parent_row >= 0 else active.name
        content.label(text=f'{parent} · Priority {item.priority}', icon='OUTLINER')
        content.operator('nwo.reparent_objective_task', icon='OUTLINER')
        links = layout.row(align=True)
        links.operator('nwo.find_performance_task_uses', text='Find Performance Uses', icon='VIEWZOOM')
        reassign = links.row(align=True)
        reassign.enabled = editable(context)
        reassign.operator('nwo.reassign_performance_task_uses', text='Reassign Uses', icon='FILE_REFRESH')
        row = content.row(align=True)
        row.prop(draft, 'gate', toggle=True)
        row.prop(draft, 'single_use', toggle=True)
        row.prop(draft, 'disabled', toggle=True)
        box = content.box()
        box.use_property_split = True
        box.prop(draft, 'movement')
        box.prop(draft, 'attitude')
        box.prop(draft, 'unit_filter')
        box.prop(draft, 'exclusive')
        box.operator('nwo.objective_squad_group', text=item.squad_group or 'Any Squad Group', icon='GROUP')
        box = content.box()
        box.label(text='Capacity & Exhaustion')
        row = box.row(align=True)
        row.prop(draft, 'capacity_min')
        row.prop(draft, 'capacity_max')
        box.use_property_split = True
        for key in ('max_bodies', 'lifetime_count', 'min_strength', 'duration', 'exhaustion_delay'):
            box.prop(draft, key)
        content.prop(state, 'advanced', icon='TRIA_DOWN' if state.advanced else 'TRIA_RIGHT', emboss=False)
        if state.advanced:
            grid = content.grid_flow(columns=2, even_columns=True)
            for key in edits.FLAGS:
                if key not in {'gate', 'single_use', 'disabled'}:
                    grid.prop(draft, key)


class NWO_PT_AINavigationInspector(bpy.types.Panel):
    bl_label = 'AI Navigation'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB

    @classmethod
    def poll(cls, context):
        state = browser(context)
        return workspaces.mode(context.workspace) == 'AI' and state is not None

    def draw(self, context):
        state = browser(context)
        _, selection = navigation_selection(state)
        layout = self.layout
        layout.label(text=state.zone_choice if state.navigation_scope == 'ZONE' else 'All Zones', icon='GROUP')
        if state.navigation_scope == 'ZONE' and state.navigation_area:
            layout.label(text=state.navigation_area, icon='OUTLINER_DATA_MESH')
        zone_count, area_count, point_count = len(selection.zones), len(selection.areas), selection.point_count
        layout.label(text=f'{zone_count} zone{"s" if zone_count != 1 else ""} · {area_count} area{"s" if area_count != 1 else ""}')
        layout.label(text=f'{point_count} firing point{"s" if point_count != 1 else ""}', icon='PARTICLES')
        unassigned = len(selection.unassigned) + len(selection.framed_unassigned)
        if unassigned:
            layout.label(text=f'{unassigned} points have no valid area assignment', icon='INFO')
        missing = sum(not (a.outline or a.framed_outline) for a in selection.areas)
        if missing:
            layout.label(text=f'{missing} areas have no usable boundary', icon='INFO')
        if selection.skipped:
            layout.label(text=f'{selection.skipped} unresolved points are hidden', icon='INFO')
        if selection.unbound_count:
            layout.label(text=f'{selection.unbound_count} ground points need a sector check', icon='ERROR')
        navigation_edit.draw(layout, context, _catalog)


class NWO_PT_AINavigationPlaytest(bpy.types.Panel):
    bl_label = 'Playtest Area'
    bl_parent_id = 'NWO_PT_AINavigationInspector'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB

    def draw(self, context):
        navigation_playtest.draw(self.layout, context, browser(context))


class NWO_PT_AINavigationHints(bpy.types.Panel):
    bl_label = 'Jump & Climb Hints'
    bl_parent_id = 'NWO_PT_AINavigationInspector'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB

    @classmethod
    def poll(cls, context):
        return _catalog is not None and not _catalog.has_separate_ai_tags

    def draw(self, context):
        jump_hints.draw(self.layout, context)


class NWO_PT_AIScriptPoints(bpy.types.Panel):
    bl_label = 'Script Points'
    bl_parent_id = 'NWO_PT_AINavigationInspector'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return _catalog is not None and not _catalog.has_separate_ai_tags

    def draw(self, context):
        script_points.draw(self.layout, context)


class NWO_PT_ScenarioTriggerInspector(bpy.types.Panel):
    bl_label = 'Trigger Inspector'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB

    @classmethod
    def poll(cls, context):
        state = browser(context)
        return workspaces.mode(context.workspace) == 'TRIGGERS' and state is not None

    def draw(self, context):
        ob = context.view_layer.objects.active
        if ob is None or ob.nwo_trigger_box.source != browser(context).source:
            self.layout.label(text='Select a trigger in the viewport or picker.')
            return
        trigger_volumes.draw_properties(self.layout, context, ob, save=False)
        if ob.type == 'CURVE' and not ob.nwo_trigger_box.restriction:
            self.layout.operator('object.editmode_toggle', text='Finish Outline' if ob.mode == 'EDIT' else 'Edit Outline', icon='EDITMODE_HLT')


class NWO_PT_ScenarioPlacementInspector(bpy.types.Panel):
    bl_label = 'AI Placement Inspector'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB

    @classmethod
    def poll(cls, context):
        return workspaces.mode(context.workspace) == 'PLACEMENTS' and cues.selected(context) is None

    def draw(self, context):
        from . import ai_authoring
        ai_authoring.draw_inspector(self.layout, context)
        if ai_authoring.inspected_spawn(context) is not None:
            return
        self.layout.separator()
        if ai.NWO_PT_AISpawn.poll(context):
            self.layout.label(text='Starting Point · ' + context.object.name, icon='EMPTY_AXIS')
            ai.NWO_PT_AISpawn.draw(self, context)
        else:
            self.layout.label(text='Select an AI spawn marker.')


class NWO_PT_ScenarioObjectInspector(bpy.types.Panel):
    bl_label = 'Scenario Object Inspector'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB

    @classmethod
    def poll(cls, context):
        return workspaces.mode(context.workspace) == 'OBJECTS'

    def draw(self, context):
        from ..haloscript_transform import SCENARIO_OBJECT
        from . import node_poses
        ob = context.view_layer.objects.active
        if ob is not None and ob.type in {'ARMATURE', 'MESH'}:
            marker = node_poses.marker_for(ob)
            if marker is not None:
                self.layout.label(text=marker.name, icon='ARMATURE_DATA')
                node_poses.draw(self.layout, context)
                return
        if ob is None or ob.type != 'EMPTY' or ob.nwo.marker_type != SCENARIO_OBJECT:
            self.layout.label(text='Select a scenario object marker.')
            return
        self.layout.label(text=ob.name, icon='OBJECT_ORIGIN')
        if ob.nwo.get('runtime_read_only'):
            self.layout.label(text='Runtime reference', icon='LOCKED')
            return
        transforms = self.layout.column()
        transforms.prop(ob, 'location')
        rotation = {'QUATERNION': 'rotation_quaternion', 'AXIS_ANGLE': 'rotation_axis_angle'}
        transforms.prop(ob, rotation.get(ob.rotation_mode, 'rotation_euler'))
        transforms.prop(ob, 'scale')
        from .objects import draw_scenario_object
        draw_scenario_object(self.layout, ob.nwo, 'reach')


@persistent
def clear_browser(_=None):
    global _catalog
    _catalog = None
    clear_saved_projections()
    from . import ai_task_references
    ai_task_references.clear()
    from . import save_history
    save_history.clear()
    _objective_cache.clear()
    _overlay.clear()
    _navigation_cache.clear()
    _navigation_overlay.clear()
    _reference_overlay.clear()
    task_directions.overlay.clear()
    _active_point_overlay.clear()
    jump_hints._overlay.clear()
    multiplayer_placements.clear_preview()
    from . import decals,decorators,flocks,neuticles,lights,mission_dialogue
    decals._saved.clear(); decals.decode.cache_clear()
    decorators._saved.clear();decorators._ids.clear();decorators._type_files.clear();decorators.decode.cache_clear();decorators._types.cache_clear()
    flocks._saved.clear(); flocks.decode.cache_clear()
    neuticles._saved.clear(); neuticles.decode.cache_clear()
    lights._saved.clear(); lights.decode.cache_clear(); lights._aim.clear()
    mission_dialogue._saved.clear(); mission_dialogue.line_items.cache_clear()
    players._saved.clear()
    players.decode.cache_clear()
    mission._saved.clear()
    mission.decode.cache_clear()
    script_points._saved.clear()
    script_points.decode.cache_clear()
    navigation_playtest.clear()
    objective_live.clear()
    clusters.clear()
    workspaces.clear()


@persistent
def after_undo(_=None):
    from . import ai_task_references
    clear_saved_projections()
    multiplayer_placements.clear_preview()
    ai_task_references.clear()
    objective_live.clear()
    _objective_cache.clear()
    _navigation_cache.clear()
    _navigation_overlay.clear()
    _reference_overlay.clear()
    task_directions.overlay.clear()
    _active_point_overlay.clear()
    context = bpy.context
    draft = context.scene.nwo_objective_draft
    if draft.source:
        draft.pending = edits.encode(objective_draft.snapshot(context.scene)) != draft.baseline
    state = browser(context)
    if state is not None:
        refresh_navigation_choices(context, selected=context.scene.nwo_navigation_draft.selection or None)
        refresh_objective_choices(context)
        if workspaces.mode(context.workspace) == 'TRIGGERS':
            refresh_triggers(context)
        redraw(state, context)
    _overlay.clear()


classes = (*navigation_playtest.classes, *objective_authoring.classes, *objective_behaviour.classes, *objective_live.classes, task_directions.NWO_OT_TaskDirectionPoint, NWO_ObjectiveRow, NWO_ObjectiveAreaChoice, NWO_TriggerChoice, NWO_ObjectiveBrowser, NWO_OT_ScenarioEditing, NWO_OT_FrameObjectiveTask,
           NWO_OT_ToggleObjectiveBranch, NWO_UL_ScenarioObjectiveTasks,
           NWO_OT_MoveObjectiveTask, NWO_OT_AssignObjectiveArea, NWO_OT_RemoveObjectiveArea,
           NWO_OT_ObjectiveSquadGroup, NWO_UL_ObjectiveAreas, NWO_OT_FrameAINavigation, NWO_OT_RefreshScenarioTriggers,
           NWO_OT_ScenarioWorkspaceBack, NWO_MT_ScenarioWorkspaces, NWO_PT_ScenarioObjectives,
           NWO_PT_ScenarioDressingInspector, NWO_PT_ScenarioTaskInspector,
           NWO_PT_AINavigationInspector, NWO_PT_AINavigationHints, NWO_PT_AIScriptPoints, NWO_PT_AINavigationPlaytest, NWO_PT_ScenarioTriggerInspector, NWO_PT_ScenarioPlacementInspector,
           NWO_PT_ScenarioObjectInspector)


def register():
    global _draw_handle
    from . import decals,decorators,flocks,neuticles,lights,mission_dialogue
    decals.register()
    decorators.register()
    flocks.register()
    neuticles.register()
    lights.register()
    objective_draft.register()
    navigation_edit.register()
    jump_hints.register()
    script_points.register()
    from . import patrols
    patrols.register()
    air_hints.register()
    cues.register()
    mission.register()
    mission_dialogue.register()
    players.register()
    navigation_rebuild.register()
    clusters.register()
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.WindowManager.nwo_objective_browser = bpy.props.PointerProperty(type=NWO_ObjectiveBrowser)
    workspaces.register()
    bpy.app.handlers.load_pre.append(clear_browser)
    bpy.app.handlers.load_post.append(objective_live.after_load)
    bpy.app.handlers.exit_pre.append(clear_browser)
    bpy.app.handlers.undo_post.append(after_undo)
    bpy.app.handlers.redo_post.append(after_undo)
    bpy.app.handlers.depsgraph_update_post.append(update_active_points)
    if not bpy.app.background:
        _draw_handle = bpy.types.SpaceView3D.draw_handler_add(draw_overlay, (), 'WINDOW', 'POST_VIEW')


def unregister():
    global _draw_handle
    from . import decals,decorators,flocks,neuticles,lights,mission_dialogue
    lights.unregister()
    neuticles.unregister()
    flocks.unregister()
    decorators.unregister()
    decals.unregister()
    workspaces.unregister()
    if _draw_handle is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_draw_handle, 'WINDOW')
        _draw_handle = None
    bpy.app.handlers.exit_pre.remove(clear_browser)
    bpy.app.handlers.undo_post.remove(after_undo)
    bpy.app.handlers.redo_post.remove(after_undo)
    bpy.app.handlers.depsgraph_update_post.remove(update_active_points)
    bpy.app.handlers.load_pre.remove(clear_browser)
    bpy.app.handlers.load_post.remove(objective_live.after_load)
    clear_browser()
    del bpy.types.WindowManager.nwo_objective_browser
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    clusters.unregister()
    navigation_rebuild.unregister()
    jump_hints.unregister()
    players.unregister()
    mission_dialogue.unregister()
    mission.unregister()
    from . import patrols
    patrols.unregister()
    cues.unregister()
    air_hints.unregister()
    script_points.unregister()
    navigation_edit.unregister()
    objective_draft.unregister()
