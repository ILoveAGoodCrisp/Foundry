"""Place scenario AI and monitor a squad's arrival in a Reach area."""
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from textwrap import wrap
import time

import bpy

from ...game import ai_area_playtest, remote_quick
from ...game.reach_model import quote
from . import jump_hints, navigation_edit, navigation_rebuild


SAMPLE_INTERVAL = .8
PLAYTEST_SECONDS = 45
PLACEMENT_LABELS = {'SQUAD': 'Squad', 'GROUP': 'Squad Group', 'POINT': 'Starting Point', 'FORMATION': 'Formation'}
_tag_stamp = None
_run = _report = _placement = None


@dataclass
class Run:
    view: object
    binding: tuple
    source: str
    area_key: tuple
    area_name: str
    target: ai_area_playtest.Target
    started: float
    next_sample: float
    future: object
    stamp: tuple
    step: int = 0
    sample: ai_area_playtest.Sample | None = None


def tag_stamp(path):
    path = Path(path)
    stat = path.stat()
    return path, stat.st_mtime_ns, stat.st_size


def note_saved(state):
    global _tag_stamp
    try:
        _tag_stamp = tag_stamp(state.source)
    except OSError:
        _tag_stamp = None


def valid_reference(name):
    try:
        return bool(name.strip()) and bool(quote(name))
    except ValueError:
        return False


def choices(state, catalog):
    state.ai_placement_targets.clear()
    state.playtest_squads.clear()
    state.ai_placement_status = ''
    counts = Counter(name.casefold() for _, name in catalog.placement_targets)
    order = tuple(PLACEMENT_LABELS)
    for kind, name in sorted(catalog.placement_targets, key=lambda entry: (order.index(entry[0]), entry[1].casefold())):
        if counts[name.casefold()] != 1 or not valid_reference(name):
            continue
        row = state.ai_placement_targets.add()
        row.name, row.reference = f'{PLACEMENT_LABELS[kind]} · {name}', name
        if kind == 'SQUAD':
            state.playtest_squads.add().name = name
    if state.playtest_squad not in state.playtest_squads:
        state.playtest_squad = ''
    task_choices(state, catalog)
    note_saved(state)


def area_key(state):
    item = state.navigation_areas.get(state.navigation_area) if state.navigation_scope == 'ZONE' else None
    return (item.zone, item.area) if item is not None else None


def task_choices(state, catalog):
    current = state.playtest_task
    state.playtest_tasks.clear()
    key = area_key(state)
    if catalog is None or key is None:
        state.playtest_task = ''
        return
    objectives = navigation_edit.display_data(catalog.draft)
    counts = Counter(item['name'].casefold() for item in objectives)
    linked = []
    for objective in objectives:
        name = objective['name']
        if counts[name.casefold()] != 1 or '/' in name or not valid_reference(name):
            continue
        tasks = Counter(task['fields']['tag_name'].casefold() for task in objective['tasks'])
        for task in objective['tasks']:
            task_name = task['fields']['tag_name']
            if tasks[task_name.casefold()] != 1 or '/' in task_name or not valid_reference(task_name):
                continue
            links = [link for link in task['areas'] if (link['zone'], link['area']) == key]
            if links:
                linked.append((not any(link['goal'] for link in links), name, task_name))
    for _, objective, task in sorted(linked, key=lambda row: (row[0], row[1].casefold(), row[2].casefold())):
        item = state.playtest_tasks.add()
        item.name, item.objective, item.task = f'{objective} / {task}', objective, task
    state.playtest_task = current if current in state.playtest_tasks else (
        state.playtest_tasks[0].name if state.playtest_tasks else '')


def finish(job, message):
    global _run, _report
    if job.future is not None:
        job.future.cancel()
    task = f'{job.target.objective} / {job.target.task}'
    _report = (job.source, job.area_key, job.target.squad, message, task, job.stamp)
    _run = None
    navigation_rebuild.redraw()
    return None


def tick():
    from .. import game_view
    job = _run
    if job is None:
        return None
    view = game_view._live
    if view is not job.view or view.suspended or (view.connections, view.map) != job.binding:
        return finish(job, 'Playtest ended when Live View changed.')
    now = time.monotonic()
    try:
        if job.future is not None and job.future.done():
            job.sample = job.future.result()
            job.future = None
            if job.sample.reached:
                return finish(job, f'Reached {job.area_name} on the selected task in {now - job.started:.1f} s.')
            if not job.sample.living:
                return finish(job, 'The squad has no living actors.')
            navigation_rebuild.redraw()
        if now - job.started >= PLAYTEST_SECONDS:
            return finish(job, f'Arrival in {job.area_name} was not observed after {PLAYTEST_SECONDS} s.')
        if job.future is None and now >= job.next_sample:
            job.step += 1
            job.future = ai_area_playtest.submit(view.session, job.binding, job.target, step=job.step)
            job.next_sample = now + SAMPLE_INTERVAL
    except Exception as exc:
        return finish(job, str(exc))
    return .15


def clear():
    global _run, _report, _placement, _tag_stamp
    if _run is not None and _run.future is not None:
        _run.future.cancel()
    if _placement is not None:
        _placement[0].cancel()
    for timer in (tick, placed):
        if bpy.app.timers.is_registered(timer):
            bpy.app.timers.unregister(timer)
    _run = _report = _placement = _tag_stamp = None


class NWO_AIPlacementChoice(bpy.types.PropertyGroup):
    reference: bpy.props.StringProperty()


class NWO_AIPlaytestTask(bpy.types.PropertyGroup):
    objective: bpy.props.StringProperty()
    task: bpy.props.StringProperty()


class NWO_OT_PlaytestAIArea(bpy.types.Operator):
    bl_idname = 'nwo.playtest_ai_area'
    bl_label = 'Playtest Area'
    bl_description = 'Place the squad if needed, assign its saved objective task, and watch for arrival in the selected area'

    @classmethod
    def poll(cls, context):
        from . import objectives, workspaces
        state = objectives.browser(context)
        return bool(_run is None and state and workspaces.mode(context.workspace) == 'AI' and area_key(state)
                    and state.playtest_task in state.playtest_tasks and state.playtest_squad in state.playtest_squads)

    def execute(self, context):
        from .. import haloscript
        from . import objectives
        global _run, _report
        state = objectives.browser(context)
        catalog = objectives._catalog
        key = area_key(state)
        try:
            path = Path(state.source)
            root = Path(context.scene.nwo_objective_draft.tags_root)
            view = navigation_rebuild.matching_view(context, path, root)
            if view is None:
                raise ValueError('Open this scenario in Live View to playtest the area.')
            stamp = tag_stamp(path)
            if stamp != _tag_stamp:
                raise ValueError('Reload the scenario in the workspace to read the updated tag.')
            if jump_hints.needs_rebuild(context.scene, path):
                raise ValueError('Rebuild AI Navigation to include the saved navigation hints.')
            if stamp != view.scenario_stamp:
                raise ValueError('Reload Live View to playtest the saved scenario.')
            if haloscript._busy(view.session.pid):
                raise ValueError('Wait for the current HaloScript command to finish.')
            area = catalog.areas[key]
            task = state.playtest_tasks[state.playtest_task]
            points = tuple(pos for index, pos in zip(area.firing_indices, area.firing_points) if index not in area.unbound)
            if not area.outline and not points:
                raise ValueError('This area needs a world-space outline or firing points to monitor arrival.')
            heights = (min(p[2] for p in area.outline) - max(0., area.sink) - .25,
                       max(p[2] for p in area.outline) + max(0., area.extrusion) + .25) if area.outline else ()
            target = ai_area_playtest.Target(state.playtest_squad, task.objective, task.task, area.outline, points, heights)
            expected = view.connections, view.map
            future = ai_area_playtest.submit(view.session, expected, target, start=True)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        started = time.monotonic()
        _run = Run(view, expected, state.source, key, area.name, target, started, started + SAMPLE_INTERVAL, future, stamp)
        _report = None
        if not bpy.app.timers.is_registered(tick):
            bpy.app.timers.register(tick, first_interval=.15)
        navigation_rebuild.redraw()
        return {'FINISHED'}


class NWO_OT_StopAIAreaPlaytest(bpy.types.Operator):
    bl_idname = 'nwo.stop_ai_area_playtest'
    bl_label = 'Stop Monitoring'
    bl_description = 'Stop watching this area and leave the squad in the running scenario'

    @classmethod
    def poll(cls, context):
        return _run is not None

    def execute(self, context):
        finish(_run, 'Monitoring stopped.')
        return {'FINISHED'}


def placed():
    global _placement
    if _placement is None:
        return None
    future, source, reference = _placement
    if not future.done():
        return .15
    _placement = None
    state = bpy.context.window_manager.nwo_objective_browser
    if state.source == source:
        try:
            future.result()
            state.ai_placement_status = f'Placement requested for {reference}.'
        except Exception as exc:
            state.ai_placement_status = f'AI placement failed. {exc}'
        navigation_rebuild.redraw()
    return None


class NWO_OT_PlaceScenarioAI(bpy.types.Operator):
    bl_idname = 'nwo.place_scenario_ai'
    bl_label = 'Place AI'
    bl_description = 'Place a named squad, squad group, starting point or formation in the loaded Reach scenario'

    target: bpy.props.StringProperty(name='AI', options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        from . import objectives
        state = objectives.browser(context)
        return bool(_placement is None and state and state.ai_placement_targets)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=430, confirm_text='Place AI')

    def draw(self, context):
        from . import objectives
        state = objectives.browser(context)
        if state is not None:
            self.layout.prop_search(self, 'target', state, 'ai_placement_targets', text='AI')

    def execute(self, context):
        from .. import haloscript
        from . import objectives
        global _placement
        state = objectives.browser(context)
        try:
            item = state.ai_placement_targets.get(self.target)
            if item is None:
                raise ValueError('Choose a squad, squad group, starting point or formation.')
            session = haloscript._selected(context)
            root = Path(context.scene.nwo_objective_draft.tags_root)
            if (session.protocol.game != 'reach' or Path(session.project_path, 'tags').resolve() != root
                    or root / remote_quick.loaded_scenario(root, session) != Path(state.source)):
                raise ValueError('Load this Reach scenario before placing AI.')
            if tag_stamp(state.source) != _tag_stamp:
                raise ValueError('Reload the scenario in the workspace to refresh the placement list.')
            if haloscript._busy(session.pid):
                raise ValueError('Wait for the current HaloScript command to finish.')
            reference = item.reference
            expected = ai_area_playtest.binding(session)
            future = ai_area_playtest.submit_place(session, expected, reference)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        state.ai_placement_status = f'Placing {reference}…'
        _placement = future, state.source, reference
        bpy.app.timers.register(placed, first_interval=.15)
        navigation_rebuild.redraw()
        return {'FINISHED'}


def draw_placement(layout, context, state):
    layout.operator('nwo.place_scenario_ai', icon='ADD')
    if state.ai_placement_status:
        for line in lines(context, state.ai_placement_status):
            layout.label(text=line)


def lines(context, message):
    return wrap(message, max(20, int(context.region.width / (8 * max(1, context.preferences.system.ui_scale))) - 4))


def draw_route(layout, state, squad):
    operator = layout.operator('nwo.haloscript_quick_action', text='Show Squad Route', icon='TRACKING_FORWARDS')
    operator.action, operator.squad, operator.scenario = 'AI_SQUAD_ROUTE', squad, state.source


def draw(layout, context, state):
    from .. import game_view
    draw_placement(layout, context, state)
    if _run is not None and _run.view.scene == context.scene and _run.source == state.source:
        layout.separator()
        for line in lines(context, f'{_run.target.squad} · {_run.area_name}'):
            layout.label(text=line)
        for line in lines(context, f'{_run.target.objective} / {_run.target.task}'):
            layout.label(text=line)
        sample = _run.sample
        if sample is None:
            layout.label(text='Starting squad…')
        else:
            layout.label(text=f'{sample.living} alive · {sample.observed_on_task} seen on task')
            layout.label(text='Watching for arrival' if sample.observed_on_task else 'Waiting for squad on task')
        draw_route(layout, state, _run.target.squad)
        layout.operator('nwo.stop_ai_area_playtest', icon='PAUSE')
        return
    key = area_key(state)
    if key is None:
        layout.label(text='Select an area to playtest.')
        return
    if not state.playtest_tasks:
        layout.label(text='This area has no saved objective task.', icon='INFO')
        return
    layout.separator()
    layout.prop_search(state, 'playtest_task', state, 'playtest_tasks', text='Task')
    layout.prop_search(state, 'playtest_squad', state, 'playtest_squads', text='Squad')
    view = game_view._live
    matching = (view is not None and view.window == context.window and view.scene == context.scene
                and not view.suspended and view.scenario_stamp is not None and _tag_stamp is not None
                and view.scenario_stamp[0] == _tag_stamp[0])
    if jump_hints.needs_rebuild(context.scene, state.source):
        layout.operator('nwo.rebuild_ai_navigation', icon='FILE_REFRESH')
    elif matching and view.scenario_stamp != _tag_stamp:
        operator = layout.operator('nwo.haloscript_quick_action', text='Reload Live View', icon='FILE_REFRESH')
        operator.action = 'LOAD_SCENARIO'
        operator.scenario = Path(state.source).relative_to(context.scene.nwo_objective_draft.tags_root).as_posix()
    else:
        row = layout.row()
        row.enabled = matching
        row.operator('nwo.playtest_ai_area', icon='PLAY')
    if matching and state.playtest_squad in state.playtest_squads:
        draw_route(layout, state, state.playtest_squad)
    if not matching:
        layout.label(text='Open this scenario in Live View.', icon='INFO')
    if (_report is not None and _report[:3] == (state.source, key, state.playtest_squad)
            and _report[4:] == (state.playtest_task, _tag_stamp)):
        for line in lines(context, _report[3]):
            layout.label(text=line)


classes = (NWO_AIPlacementChoice, NWO_AIPlaytestTask, NWO_OT_PlaceScenarioAI,
           NWO_OT_PlaytestAIArea, NWO_OT_StopAIAreaPlaytest)
