"""Visibility-scoped live task badges and deliberate playtest actions."""
from collections import Counter
from dataclasses import dataclass, field
import json
from pathlib import Path
import time

import bpy
from bpy.app.handlers import persistent

from ...game import ai_objective_inspection as remote
from ...game import runtime_objects
from . import navigation_playtest, navigation_rebuild, workspaces


INTERVAL = 1.0
LEASE = 2.5
MARKER = 'foundry_task_inspection'
_watch = None


@dataclass
class Watch:
    window: object
    scene: object
    touched: float
    key: tuple = ()
    samples: dict = field(default_factory=dict)
    states: dict | None = None
    next_read: float = 0
    next_redraw: float = 0
    cursor: int = 0
    future: object = None
    action: str = ''
    selection: tuple = ()
    handles: set = field(default_factory=set)
    total: int = 0
    status: str = ''
    notice: str = ''


def clear():
    global _watch
    if _watch and _watch.future:
        _watch.future.cancel()
    if _watch:
        try:
            remove_markers(_watch.scene)
        except ReferenceError:
            pass
    _watch = None
    if bpy.app.timers.is_registered(tick):
        bpy.app.timers.unregister(tick)


def invalidate(scene):
    if _watch and _watch.scene==scene:
        _watch.samples.clear();_watch.key=();_watch.next_read=0
        if _watch.future and not _watch.action:
            _watch.future.cancel();_watch.future=None


def touch(context):
    global _watch
    from . import objectives
    state = objectives.browser(context)
    if state is None or not state.live_inspect or workspaces.mode(context.workspace) != 'OBJECTIVES':
        return
    if _watch is None or _watch.window != context.window or _watch.scene != context.scene:
        clear()
        _watch = Watch(context.window, context.scene, time.monotonic())
    _watch.touched = time.monotonic()
    if not bpy.app.timers.is_registered(tick):
        bpy.app.timers.register(tick, first_interval=.1)


def context_key(context):
    from . import objectives
    from .. import game_view_play
    state = objectives.browser(context)
    draft = context.scene.nwo_objective_draft
    if state is None or workspaces.mode(context.workspace) != 'OBJECTIVES':
        raise ValueError('Open the AI Objectives workspace.')
    path = Path(state.source)
    view = navigation_rebuild.matching_view(context, path, Path(draft.tags_root))
    if view is None:
        raise ValueError('Open this scenario in Live View.')
    if game_view_play.active(view):
        raise ValueError('Inspection is paused during Play Game.')
    controller=getattr(view,'sapien_sync',None)
    if controller is not None:
        from . import objective_draft
        from ...game.sapien_inspection import acknowledged
        _,signature=acknowledged(controller,path,objective_draft.snapshot(context.scene))
        stamp=('sapien',signature)
        ai=controller.state.get('ai')
        if ai is not None:
            candidates=tuple(s['fields']['name'] for s in ai.model['squads'] if not s.get('deleted'))
            counts=Counter(n.casefold() for n in candidates)
            names=tuple(n for n in candidates if counts[n.casefold()]==1 and navigation_playtest.valid_reference(n))
            if tuple(r.name for r in state.playtest_squads)!=names:
                state.playtest_squads.clear()
                for name in names:state.playtest_squads.add().name=name
                if state.playtest_squad not in names:state.playtest_squad=''
    else:
        if draft.pending:raise ValueError('Save Scenario Tag and reload Live View to inspect these edits.')
        stamp = navigation_playtest.tag_stamp(path)
        if stamp != navigation_playtest._tag_stamp:raise ValueError('Reload the objectives to read the changed tag.')
        if stamp != view.scenario_stamp:raise ValueError('Reload Live View to inspect the saved scenario.')
    expected = remote.binding(view.session)
    key = (context.scene.as_pointer(), state.source, draft.revision, state.objective_index,
           view.session.pid, expected, stamp)
    return state, view, key


def authoring_request(view,key):
    if isinstance(key[6],tuple) and key[6][0]=='sapien':
        return view.sapien_sync.state['objectives'],key[6][1]


def references(state):
    from . import objectives
    active = objectives.objective(state)
    if active is None:
        return {}
    counts = Counter(t.name.casefold() for t in active.tasks)
    objectives_with_name = sum(not o.deleted and o.name.casefold() == active.name.casefold()
                              for o in state.scene.nwo_objective_draft.objectives)
    if objectives_with_name != 1 or '/' in active.name or not navigation_playtest.valid_reference(active.name):
        return {}
    return {t.index: f'{active.name}/{t.name}' for t in active.tasks
            if counts[t.name.casefold()] == 1 and '/' not in t.name and navigation_playtest.valid_reference(t.name)}


def batch(state, watch):
    from . import objectives
    active = objectives.objective(state)
    if active is None:
        return ()
    refs = references(state)
    selected = objectives.task(state)
    wanted = [selected.index] if selected and selected.index in refs else []
    visible = objectives.visible_tasks(active.tasks, [row.collapsed for row in state.tasks], state.task_query.strip().casefold())
    others = [t.index for t, show in zip(active.tasks, visible) if show and t.index in refs and t.index not in wanted]
    count = min(remote.MAX_TASKS - len(wanted), len(others))
    if others:
        wanted.extend(others[(watch.cursor + i) % len(others)] for i in range(count))
        watch.cursor = (watch.cursor + count) % len(others)
    return tuple((index, refs[index]) for index in wanted)


def sample(state, index):
    watch = _watch
    if (not watch or not state.live_inspect or state.scene != watch.scene
            or not watch.key or state.objective_index != watch.key[3]):
        return None
    value = watch.samples.get(index)
    return value[:2] if value and time.monotonic() - value[2] < 6 else None


def remove_markers(scene):
    for collection in tuple(scene.collection.children):
        if collection.get(MARKER):
            for ob in tuple(collection.objects):
                if ob.get(MARKER):
                    bpy.data.objects.remove(ob, do_unlink=True)
            bpy.data.collections.remove(collection)


@persistent
def after_load(_=None):
    # A blend saved while inspecting must not reopen with stale actor positions.
    for scene in bpy.data.scenes:
        remove_markers(scene)


def select_actors(context, view, snapshot, watch):
    """Only create explicit location snapshots; no per-frame object enumeration."""
    from ...coordinate_system import CoordinateSystem
    from ..haloscript_dropped import pose_matrix
    from . import objectives
    if snapshot.binding != watch.key[5]:
        raise ValueError('The game changed while locating actors.')
    remove_markers(context.scene)
    existing = {}
    bindings = view.edits.bindings if view.edits else {}
    for ob in context.scene.objects:
        binding = bindings.get(ob.session_uid)
        if binding and not binding.recovering and not binding.blocked:
            existing[binding.handle] = ob
        elif ob.nwo.get('runtime_owner') == str(view.session.pid):
            try:
                existing[int(ob.nwo.get('runtime_handle', ''), 16)] = ob
            except ValueError:
                pass
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    collection = None
    chosen, located = [], 0
    for obj in snapshot.objects:
        if obj.handle not in watch.handles:
            continue
        ob = existing.get(obj.handle)
        if collection is None:
            collection = bpy.data.collections.new('Task Actor Locations')
            collection[MARKER] = watch.key[1]
            context.scene.collection.children.link(collection)
        if ob is None:
            if obj.parent != 0xffffffff and not getattr(snapshot,'world_space',False):
                continue  # Attached object poses are local to their parent.
            ob = bpy.data.objects.new(f'{Path(obj.definition).stem} · {obj.handle:08X}', None)
            collection.objects.link(ob)
            ob[MARKER] = True
            ob.nwo.export_this = False
            ob.nwo['runtime_read_only'] = True
            ob.empty_display_type = 'ARROWS'
            ob.empty_display_size = coordinates.distance(.3, world_units=True)
            ob.matrix_world = pose_matrix(obj.pose, coordinates)
            ob.lock_location = ob.lock_rotation = ob.lock_scale = (True, True, True)
            located += 1
        else:
            collection.objects.link(ob)
        chosen.append(ob)
    for ob in context.selected_objects:
        ob.select_set(False)
    area = workspaces.main_view(context.screen)
    workspaces._visibility.clear()
    if area:
        workspaces.filter_collections(context, context.window, area, 'OBJECTIVES')
    context.view_layer.update()
    for ob in chosen:
        if ob.name in context.view_layer.objects:
            ob.select_set(True)
    if chosen:
        context.view_layer.objects.active = chosen[0]
        if view.camera_source == 'GAME':
            view.set_camera_source('BLENDER')
        objectives.frame_points(context.screen, [ob.matrix_world.translation.copy() for ob in chosen],
                                coordinates.distance(2, world_units=True))
    skipped = watch.total - len(chosen)
    watch.notice = f'{len(chosen)} actors located · {located} position snapshots.'
    if skipped:
        watch.notice += f' {skipped} attached, missing or beyond the {remote.MAX_ACTORS}-actor limit.'


def tick():
    global _watch
    from . import objectives
    from .. import haloscript
    watch = _watch
    if watch is None:
        return None
    now = time.monotonic()
    if watch.window not in tuple(bpy.context.window_manager.windows) or now - watch.touched > LEASE:
        if watch.future:
            watch.future.cancel()
        _watch = None
        remove_markers(watch.scene)
        return None
    with bpy.context.temp_override(window=watch.window):
        context = bpy.context
        state = objectives.browser(context)
        if context.scene != watch.scene or state is None or not state.live_inspect or workspaces.mode(context.workspace) != 'OBJECTIVES':
            if watch.future:
                watch.future.cancel()
            _watch = None
            remove_markers(watch.scene)
            return None
        try:
            state, view, key = context_key(context)
            if key != watch.key:
                remove_markers(context.scene)
                if watch.future:
                    watch.future.cancel()
                watch.future = None
                watch.action = ''
                watch.samples.clear()
                watch.states = None
                watch.key = key
                watch.next_read = 0
                watch.status = ''
                watch.notice = ''
            if watch.future:
                if not watch.future.done():
                    if now >= watch.next_redraw:
                        watch.next_redraw = now + INTERVAL
                        objectives.redraw(state, context)
                    return .15
                future, watch.future = watch.future, None
                result = future.result()
                if watch.action:
                    watch.status = ''
                    item = objectives.task(state)
                    if watch.selection != (state.objective_index, item.index if item else -1):
                        watch.action = ''
                        watch.notice = 'Selection changed; the previous task action finished.'
                    elif watch.action == 'ACTORS':
                        watch.handles, watch.total = result
                        if watch.handles:
                            watch.future = (remote.locate_sapien(view.session,key[5],watch.handles,authoring=authoring_request(view,key))
                                            if getattr(view,'sapien_sync',None) is not None else runtime_objects.snapshot(view.session))
                            watch.action = 'LOCATE'
                            return .15
                        watch.notice, watch.action = 'No actors on this task.', ''
                        remove_markers(context.scene)
                    elif watch.action == 'LOCATE':
                        select_actors(context, view, result, watch)
                        watch.action = ''
                    else:
                        watch.notice, watch.action = result, ''
                    watch.next_read = 0
                else:
                    watch.states, values = result
                    watch.samples.update({index: (*value, now) for index, value in values.items()})
                    watch.status = ''
                objectives.redraw(state, context)
            if not watch.future and now >= watch.next_read:
                watch.next_read = now + INTERVAL
                if not haloscript._busy(view.session.pid):
                    tasks = batch(state, watch)
                    if tasks:
                        watch.future = remote.submit(view.session, key[5], tasks, states=watch.states,authoring=authoring_request(view,key))
        except (OSError, ValueError, RuntimeError, ConnectionError) as exc:
            changed = watch.status != str(exc)
            watch.status = str(exc)
            if watch.action:
                watch.notice = str(exc)
            watch.samples.clear()
            remove_markers(context.scene)
            if watch.future:
                watch.future.cancel()
            watch.future, watch.action = None, ''
            watch.next_read = now + INTERVAL
            if changed:
                objectives.redraw(state, context)
        return .15 if watch.future else INTERVAL


class NWO_OT_ObjectiveLiveAction(bpy.types.Operator):
    bl_idname = 'nwo.objective_live_action'
    bl_label = 'Live Task Action'
    bl_description = 'Act on the acknowledged live task; use Save Scenario Tag to persist authored edits'
    action: bpy.props.EnumProperty(items=(('ASSIGN', 'Place & Assign Squad', ''), ('RESET', 'Reset Task', ''),
                                          ('ACTORS', 'Locate Actors', 'Create selectable position snapshots for untracked actors')),
                                   options={'SKIP_SAVE'})

    def execute(self, context):
        from . import objectives
        from .. import haloscript
        try:
            state, view, key = context_key(context)
            task = objectives.task(state)
            target = references(state).get(task.index) if task else None
            if not target:
                raise ValueError('Select a task with a unique name in this objective.')
            if context.mode != 'OBJECT':
                raise ValueError('Return to Object Mode to inspect actors.')
            if haloscript._busy(view.session.pid) or (_watch and _watch.future):
                raise ValueError('Wait for the current task query to finish.')
            if self.action == 'ASSIGN':
                if state.playtest_squad not in state.playtest_squads:
                    raise ValueError('Choose a squad that has finished syncing to the game.')
                # Do not assign a squad into a branch that follows that same squad.
                from ...game.sapien_inspection import followed_squads
                followed = followed_squads(getattr(view,'sapien_sync',None),state.playtest_squad,objectives._catalog.squads)
                from ...tags.scenario_objective_structure import branch
                from . import objective_draft
                data = objective_draft.snapshot(context.scene)[state.objective_index]
                for index in branch(data, task.index):
                    behaviour = data['tasks'][index]['behaviour']
                    if behaviour['follow'] == 'squad' and behaviour['follow_squad'] in followed:
                        raise ValueError('This branch follows the selected squad. Assign a different squad.')
            state.live_inspect = True
            touch(context)
            watch = _watch
            watch.key, watch.selection = key, (state.objective_index, task.index)
            watch.action = self.action
            watch.notice = ''
            watch.status = 'Locating actors…' if self.action == 'ACTORS' else 'Applying task action…'
            watch.future = remote.submit(view.session, key[5], action=self.action, target=target, squad=state.playtest_squad,authoring=authoring_request(view,key))
            return {'FINISHED'}
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


def draw(layout, context, state, task):
    from textwrap import wrap
    touch(context)
    layout.prop(state, 'live_inspect')
    value = sample(state, task.index)
    if value:
        layout.label(text=f'{value[0]} · {value[1]} living actors', icon='PLAY')
        layout.label(text='Count includes child tasks.')
    # Drawing never talks to the engine or reads the tag. The timer and actions
    # validate the map and saved revision before each asynchronous request.
    reason = '' if task.index in references(state) else 'Task names must be unique for live inspection.'
    from .. import game_view
    has_authoring=getattr(game_view._live,'sapien_sync',None) is not None
    if context.scene.nwo_objective_draft.pending and not has_authoring:
        reason = 'Save Scenario Tag and reload Live View to inspect these edits.'
    notice = _watch.notice if _watch and _watch.selection == (state.objective_index, task.index) else ''
    message = reason or (_watch.status or notice if _watch else 'Waiting for a task sample…')
    for line in wrap(message, max(24, int(context.region.width / 8) - 5)):
        layout.label(text=line)
    controls = layout.column()
    controls.enabled = not reason and not (_watch and _watch.future)
    controls.prop_search(state, 'playtest_squad', state, 'playtest_squads', text='Squad')
    controls.operator('nwo.objective_live_action', text='Place & Assign Squad', icon='PLAY').action = 'ASSIGN'
    row = controls.row(align=True)
    row.operator('nwo.objective_live_action', text='Reset Task', icon='FILE_REFRESH').action = 'RESET'
    row.operator('nwo.objective_live_action', text='Locate Actors', icon='RESTRICT_SELECT_OFF').action = 'ACTORS'
    layout.label(text='Locate frames position snapshots; repeat to refresh.')


classes = (NWO_OT_ObjectiveLiveAction,)
