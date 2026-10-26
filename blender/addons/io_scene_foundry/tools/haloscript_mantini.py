"""Independent Mantini sidebar, task editor and Reach preview controls."""
from pathlib import Path
from dataclasses import fields, replace
import json
import textwrap

import bpy

from .. import remote_mantini, mantini_tasks, utils

_jobs = {}
_pending = {}


class NWO_MantiniTask(bpy.types.PropertyGroup):
    kind: bpy.props.EnumProperty(name='Task', items=[(k, label, '') for k, label in zip(mantini_tasks.KINDS, mantini_tasks.LABELS)])
    animation: bpy.props.StringProperty(name='Animation')
    ticks: bpy.props.IntProperty(name='Ticks', default=30, min=0, max=18000)
    enabled: bpy.props.BoolProperty(name='Weapon Up', default=True)
    note: bpy.props.StringProperty(name='Legacy Task')
    point: bpy.props.StringProperty(name='Point')
    facing: bpy.props.StringProperty(name='Facing Point')
    value: bpy.props.StringProperty(name='Value')
    number: bpy.props.FloatProperty(name='Value')
    graph: bpy.props.StringProperty(name='Required Graph', description='Optional graph requirement retained from a legacy preset')
    target: bpy.props.StringProperty(name='Squad', default='User Squad')
    legacy_xml: bpy.props.StringProperty()
    vehicle: bpy.props.StringProperty(name='Vehicle Squad')
    seat: bpy.props.StringProperty(name='Seat', description='Seat label or substring; empty matches any seat')
    other: bpy.props.StringProperty(name='Other Squad')
    wait: bpy.props.BoolProperty(name='Wait for Completion', description='Wait for every targeted actor to complete the movement or enter its requested seat')
    timeout_ticks: bpy.props.IntProperty(name='Timeout (Ticks)', default=900, min=1, max=18000)
    objective: bpy.props.StringProperty(name='Objective')
    scenario_task: bpy.props.StringProperty(name='Scenario Task')
    tolerance: bpy.props.FloatProperty(name='Arrival Distance', default=0.5, min=0.05, max=5,
        description='Maximum distance from the point for every actor, in game world units')
    direction: bpy.props.FloatProperty(name='Direction (Degrees)', min=-100000, max=100000)
    distance: bpy.props.FloatProperty(name='Distance', default=1, min=0, max=100000,
        description='Travel distance in game units; zero turns in place')
    facing_angle: bpy.props.FloatProperty(name='Facing (Degrees)', min=-100000, max=100000)


class NWO_MantiniSquad(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(name='Squad Name')
    character: bpy.props.StringProperty(name='Character')
    weapon: bpy.props.StringProperty(name='Weapon')
    secondary_weapon: bpy.props.StringProperty(name='Secondary Weapon')
    variant: bpy.props.StringProperty(name='Actor Variant')
    team: bpy.props.EnumProperty(name='Team', items=[(x, x.title(), '') for x in remote_mantini.TEAMS], default='default')
    vehicle: bpy.props.StringProperty(name='Vehicle')
    vehicle_variant: bpy.props.StringProperty(name='Vehicle Variant')
    count: bpy.props.IntProperty(name='Actors', default=1, min=1, max=8)
    x: bpy.props.FloatProperty(name='X')
    y: bpy.props.FloatProperty(name='Y')
    z: bpy.props.FloatProperty(name='Z')
    yaw: bpy.props.FloatProperty(name='Yaw')
    pitch: bpy.props.FloatProperty(name='Pitch')
    roll: bpy.props.FloatProperty(name='Roll')
    from_camera: bpy.props.BoolProperty(name='From Game Camera')
    auto_spawn: bpy.props.BoolProperty(name='Spawn at Start', default=True)
    ready: bpy.props.BoolProperty(name='Use This Setup', default=False)


class NWO_MantiniTaskPoint(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(name='Point Name')
    use_scenario: bpy.props.BoolProperty(name='Use Loaded Map Point', default=False,
        description='Use an existing point-set/name in the loaded scenario, including its height and facing')
    x: bpy.props.FloatProperty(name='X')
    y: bpy.props.FloatProperty(name='Y')
    z: bpy.props.FloatProperty(name='Z')
    yaw: bpy.props.FloatProperty(name='Yaw')
    pitch: bpy.props.FloatProperty(name='Pitch')
    roll: bpy.props.FloatProperty(name='Roll')
    ready: bpy.props.BoolProperty(name='Use These Coordinates', default=False,
        description='Confirm that this new point has been positioned for the loaded map')


class NWO_MantiniPreset(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty()
    path: bpy.props.StringProperty()
    category: bpy.props.StringProperty()
    legacy: bpy.props.BoolProperty()
    issues: bpy.props.IntProperty()


def _animation_selected(self, context):
    if 0 <= self.animation_index < len(self.animations):
        self.animation = self.animations[self.animation_index].name


class NWO_MantiniName(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(options={'SKIP_SAVE'})


class NWO_MantiniObjective(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(options={'SKIP_SAVE'})
    tasks: bpy.props.CollectionProperty(type=NWO_MantiniName, options={'SKIP_SAVE'})


class NWO_MantiniPoint(bpy.types.PropertyGroup):
    from_camera: bpy.props.BoolProperty(name='From Game Camera', options={'SKIP_SAVE'},
        description='Use the surface hit by the game camera when creating the setup')
    x: bpy.props.FloatProperty(name='X', options={'SKIP_SAVE'},
        description='Game world units; these are not Blender scene coordinates')
    y: bpy.props.FloatProperty(name='Y', options={'SKIP_SAVE'},
        description='Game world units; these are not Blender scene coordinates')
    yaw: bpy.props.FloatProperty(name='Yaw', options={'SKIP_SAVE'},
        description='Facing angle passed to the Reach Mantini command')
    pitch: bpy.props.FloatProperty(name='Pitch', options={'SKIP_SAVE'},
        description='Pitch angle passed to the Reach Mantini command')


class NWO_MantiniProperties(bpy.types.PropertyGroup):
    mode: bpy.props.EnumProperty(name='Mode', items=(('SIMPLE', 'Simple', ''), ('ADVANCED', 'Advanced', 'Edit and reorder tasks')), default='SIMPLE')
    action: bpy.props.EnumProperty(name='Action', items=(('ANIMATION', 'Play Animation', ''), ('TASK_SET', 'Play Task Set', '')), default='ANIMATION')
    loop: bpy.props.BoolProperty(name='Loop', default=False)
    reset_position: bpy.props.BoolProperty(name='Reset Position', default=True, description='Return the actor to the start point between loop passes')
    loop_start: bpy.props.IntProperty(name='Loop From Task', default=1, min=1, max=mantini_tasks.MAX_TASKS,
        description='Tasks before this row run once; following passes start at this row')
    task_points: bpy.props.CollectionProperty(type=NWO_MantiniTaskPoint)
    point_index: bpy.props.IntProperty()
    show_task_points: bpy.props.BoolProperty(name='Task Points')
    show_legacy_details: bpy.props.BoolProperty(name='Original Parameters')
    source_scenario: bpy.props.StringProperty(name='Original Scenario')
    objective_scenario: bpy.props.StringProperty(name='Objective Scenario',
        description='Read objective names from this scenario; load the corresponding map before running')
    objectives: bpy.props.CollectionProperty(type=NWO_MantiniObjective, options={'SKIP_SAVE'})
    objectives_source: bpy.props.StringProperty(options={'SKIP_SAVE'})
    task_description: bpy.props.StringProperty(name='Description')
    character_filter: bpy.props.StringProperty(default='[]')
    import_notes: bpy.props.StringProperty(default='[]')
    legacy_map_xml: bpy.props.StringProperty()
    legacy_squads: bpy.props.StringProperty(default='[]')
    squads: bpy.props.CollectionProperty(type=NWO_MantiniSquad)
    squad_names: bpy.props.CollectionProperty(type=NWO_MantiniName)
    squad_index: bpy.props.IntProperty()
    show_squads: bpy.props.BoolProperty(name='Squads and Vehicles')
    vehicle_seats: bpy.props.CollectionProperty(type=NWO_MantiniName)
    seat_vehicle: bpy.props.StringProperty()
    weapon_up: bpy.props.BoolProperty(name='Weapon Up', default=True)
    animation_index: bpy.props.IntProperty(default=0, update=_animation_selected)
    tasks: bpy.props.CollectionProperty(type=NWO_MantiniTask)
    task_index: bpy.props.IntProperty(default=0)
    task_name: bpy.props.StringProperty(name='Task Set', default='Untitled')
    category: bpy.props.StringProperty(name='Category', default='Custom')
    preset_path: bpy.props.StringProperty()
    preset_project: bpy.props.StringProperty()
    presets: bpy.props.CollectionProperty(type=NWO_MantiniPreset)
    preset_index: bpy.props.IntProperty(default=0)
    catalog_project: bpy.props.StringProperty()
    catalog_message: bpy.props.StringProperty()
    speed: bpy.props.FloatProperty(name='Game Speed', default=1.0, min=0, max=10, soft_max=2)
    camera: bpy.props.EnumProperty(name='Camera', items=(('FREE_CAMERA', 'Free Cam', ''), ('FOLLOW', 'Follow Character', ''), ('PLAYER_CAMERA', 'Player Camera', '')), default='FREE_CAMERA')
    debug_objects: bpy.props.BoolProperty(name='Debug Objects')
    debug_vectors: bpy.props.BoolProperty(name='Unit Vectors')
    debug_bounds: bpy.props.BoolProperty(name='Bounding Spheres')
    debug_physics: bpy.props.BoolProperty(name='Physics Model')
    debug_collision: bpy.props.BoolProperty(name='Collision Model')
    debug_nodes: bpy.props.BoolProperty(name='Render Model Nodes')
    debug_markers: bpy.props.BoolProperty(name='Render Model Markers')
    motion_blur: bpy.props.BoolProperty(name='Motion Blur', default=True)
    show_debug: bpy.props.BoolProperty(name='Show Debug Panel')
    show_map_setup: bpy.props.BoolProperty(name='Map Setup')
    result: bpy.props.StringProperty(options={'SKIP_SAVE'})
    result_session: bpy.props.StringProperty(options={'SKIP_SAVE'})
    initialized: bpy.props.BoolProperty(options={'SKIP_SAVE'})
    character: bpy.props.StringProperty(name='Character', options={'SKIP_SAVE'})
    weapon: bpy.props.StringProperty(name='Weapon', options={'SKIP_SAVE'},
        description='Optional primary weapon tag')
    secondary_weapon: bpy.props.StringProperty(name='Secondary Weapon', options={'SKIP_SAVE'})
    vehicle: bpy.props.StringProperty(name='Preview Vehicle', options={'SKIP_SAVE'})
    vehicle_variant: bpy.props.StringProperty(name='Vehicle Variant', options={'SKIP_SAVE'})
    variant: bpy.props.StringProperty(name='Variant', options={'SKIP_SAVE'})
    team: bpy.props.EnumProperty(name='Team', items=[(x, x.title(), '') for x in remote_mantini.TEAMS],
        default='default', options={'SKIP_SAVE'})
    origin: bpy.props.PointerProperty(type=NWO_MantiniPoint, options={'SKIP_SAVE'})
    destination: bpy.props.PointerProperty(type=NWO_MantiniPoint, options={'SKIP_SAVE'})
    animations: bpy.props.CollectionProperty(type=NWO_MantiniName, options={'SKIP_SAVE'})
    variants: bpy.props.CollectionProperty(type=NWO_MantiniName, options={'SKIP_SAVE'})
    animation: bpy.props.StringProperty(name='Animation', options={'SKIP_SAVE'})
    graph: bpy.props.StringProperty(options={'SKIP_SAVE'})
    loaded_character: bpy.props.StringProperty(options={'SKIP_SAVE'})
    loaded_project: bpy.props.StringProperty(options={'SKIP_SAVE'})


def _project():
    project = utils.get_project()
    if not project or project.game != 'reach':
        raise remote_mantini.MantiniError('Select a Reach project for Mantini preview')
    return project


def _props(context):
    props = context.window_manager.nwo_mantini
    if not props.initialized:
        props.origin.from_camera = True
        props.destination.x = 3
        props.initialized = True
    names = ('User Squad', *(s.name for s in props.squads))
    if tuple(props.squad_names.keys()) != names:
        props.squad_names.clear()
        for name in names: props.squad_names.add().name = name
    return props


def refresh(context):
    project = _project()
    props = _props(context)
    # Invalidate first: an unsuccessful refresh must not leave usable old options.
    props.loaded_project = ''
    props.loaded_character = ''
    props.graph = ''
    props.animations.clear()
    props.variants.clear()
    info = remote_mantini.read_character(Path(project.project_path) / 'tags', props.character)
    props.character = info.character
    props.graph = info.graph
    for name in info.animations:
        props.animations.add().name = name
    for name in info.variants:
        props.variants.add().name = name
    if props.animation not in info.animations:
        props.animation = info.animations[0] if info.animations else ''
    props.animation_index = info.animations.index(props.animation) if props.animation in info.animations else 0
    if props.variant not in info.variants:
        props.variant = ''
    props.loaded_character = info.character
    props.loaded_project = str(Path(project.project_path).resolve()).casefold()
    return info


def _options_match(context, session):
    props = _props(context)
    return (props.loaded_project == str(Path(session.project_path).resolve()).casefold()
            and props.loaded_character == props.character and bool(props.loaded_character))


def start(context, session, action):
    project = _project()
    if Path(project.project_path).resolve() != Path(session.project_path).resolve():
        raise remote_mantini.MantiniError('Selected tool belongs to another project')
    props = _props(context)
    if action == 'CREATE':
        # Read the current tags before allocating any in-game resources.
        refresh(context)
        spec = _spec(props)
        return remote_mantini.start(session, action, spec=spec)
    if action == 'PLAY':
        if not _options_match(context, session):
            raise remote_mantini.MantiniError('Refresh character options before playing')
        # Re-read the graph so exported/removed animations cannot use stale options.
        animation = props.animation
        info = refresh(context)
        if animation not in info.animations:
            raise remote_mantini.MantiniError('The selected animation is no longer in the character graph')
        return remote_mantini.start(session, action, character=info.character,
            graph=info.graph, animation=animation)
    return remote_mantini.start(session, action)


def _spec(props):
    def point(p):
        return remote_mantini.Point(p.x, p.y, p.yaw, p.pitch, p.from_camera)
    return remote_mantini.PreviewSpec(props.character, props.weapon, props.variant, props.team,
                                     point(props.origin), point(props.destination), vehicle=props.vehicle,
                                     vehicle_variant=props.vehicle_variant, secondary_weapon=props.secondary_weapon)


def _task(row):
    return mantini_tasks.Task(**{field.name: getattr(row, field.name) for field in fields(mantini_tasks.Task)})


def _set_task(row, task):
    for key in (field.name for field in fields(mantini_tasks.Task)):
        setattr(row, key, getattr(task, key))


def _task_set(props):
    return mantini_tasks.TaskSet(props.task_name, props.category, tuple(_task(t) for t in props.tasks),
        props.loop, props.reset_position, loop_start=props.loop_start - 1,
        points=tuple(mantini_tasks.NamedPoint(**{f.name: getattr(p, f.name) for f in fields(mantini_tasks.NamedPoint)}) for p in props.task_points),
        scenario=props.source_scenario, objective_scenario=props.objective_scenario, description=props.task_description,
        character_filter=tuple(json.loads(props.character_filter)), import_notes=tuple(json.loads(props.import_notes)),
        legacy_map_xml=props.legacy_map_xml, legacy_squads=tuple(json.loads(props.legacy_squads)),
        squads=tuple(mantini_tasks.Squad(**{f.name: getattr(s, f.name) for f in fields(mantini_tasks.Squad)}) for s in props.squads))


def _load_task_set(props, item, project):
    props.tasks.clear()
    for task in item.tasks:
        _set_task(props.tasks.add(), task)
    props.task_name, props.category = item.name, item.category
    props.loop, props.reset_position = item.loop, item.reset_position
    props.preset_path, props.preset_project = item.source, project
    props.task_index = 0
    props.action = 'TASK_SET'
    props.loop_start = item.loop_start + 1
    props.task_points.clear()
    for point in item.points:
        row = props.task_points.add()
        for field in fields(mantini_tasks.NamedPoint):
            setattr(row, field.name, getattr(point, field.name))
    props.point_index = 0
    props.source_scenario, props.task_description = item.scenario, item.description
    props.objective_scenario = item.objective_scenario
    props.objectives.clear()
    props.objectives_source = ''
    props.character_filter, props.import_notes = json.dumps(item.character_filter), json.dumps(item.import_notes)
    props.legacy_map_xml, props.legacy_squads = item.legacy_map_xml, json.dumps(item.legacy_squads)
    props.squads.clear()
    for squad in item.squads:
        row = props.squads.add()
        for field in fields(mantini_tasks.Squad): setattr(row, field.name, getattr(squad, field.name))
    props.squad_index = 0


def _can_save(props):
    try:
        project = str(Path(_project().project_path).resolve())
        path = Path(props.preset_path).resolve()
        return (props.preset_project == project and path.parent == mantini_tasks.preset_directory(project)
                and path.suffix == '.json' and path.is_file())
    except (OSError, ValueError, RuntimeError):
        return False


def busy(pid):
    return pid in _pending or pid in _jobs and not _jobs[pid].done


def track(context, session, future):
    props = _props(context)
    props.result, props.result_session = 'Waiting for the tool…', str(session.pid)
    _pending[session.pid] = session, future
    return {'FINISHED'}


def _session(context):
    from . import haloscript
    project = _project()
    session = haloscript._selected(context)
    if Path(session.project_path).resolve() != Path(project.project_path).resolve():
        raise ValueError('The selected tool belongs to another project')
    if session.protocol.game != 'reach' or session.info().state != 'connected':
        raise ValueError('Connect a Reach tool first')
    return session


def _tick():
    context = bpy.context
    if not hasattr(context.window_manager, 'nwo_mantini'):
        return .1
    props = _props(context)
    try:
        selected = _session(context)
    except (OSError, ValueError, RuntimeError):
        selected = None
    needs_redraw = bool(_jobs or _pending)
    for pid, job in tuple(_jobs.items()):
        if selected is not job.session and not job.done:
            try:
                _pending[pid] = job.session, job.stop()
            except Exception:
                job.done = True
            job.status = 'Task set stopped because the selected tool or project changed'
        job.pump()
        if selected is job.session:
            props.result, props.result_session = job.status, str(pid)
        if job.done:
            _jobs.pop(pid, None)
    for pid, (session, future) in tuple(_pending.items()):
        if future.done():
            try:
                result = future.result()
                text = result if isinstance(result, str) else 'Completed'
            except Exception as exc:
                text = str(exc)
            if selected is session:
                props.result, props.result_session = text, str(pid)
            _pending.pop(pid, None)
    if needs_redraw:
        for window in context.window_manager.windows:
            if window.screen:
                for area in window.screen.areas:
                    if area.type == 'VIEW_3D':
                        area.tag_redraw()
    return .1


@bpy.app.handlers.persistent
def _load_pre(_):
    clear()


def clear():
    for job in tuple(_jobs.values()):
        try:
            job.stop()
        except Exception:
            job.future.cancel()
    _jobs.clear()
    _pending.clear()


def register_runtime():
    bpy.app.timers.register(_tick, first_interval=.1, persistent=True)
    bpy.app.handlers.load_pre.append(_load_pre)


def unregister_runtime():
    if bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)
    if _load_pre in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(_load_pre)
    clear()


class NWO_OT_MantiniRun(bpy.types.Operator):
    bl_idname = 'nwo.mantini_run'
    bl_label = 'Run Tasks'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        try:
            from . import haloscript
            session = _session(context)
            if haloscript._busy(session.pid):
                raise ValueError('Stop the current operation before running another task set')
            props = _props(context)
            animation = props.animation
            info = refresh(context)
            task_set = _task_set(props)
            if props.mode == 'SIMPLE' and props.action == 'ANIMATION':
                task_set = mantini_tasks.TaskSet('Play Animation', 'Animation',
                    (mantini_tasks.Task('ANIMATION', animation=animation),), props.loop, props.reset_position)
            job = mantini_tasks.Job(session, _spec(props), info, task_set, weapon_up=props.weapon_up)
            _jobs[session.pid] = job
            props.result, props.result_session = job.status, str(session.pid)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniStop(bpy.types.Operator):
    bl_idname = 'nwo.mantini_stop'
    bl_label = 'Stop / Remove'
    bl_description = 'Stop the task set and remove only its preview actor'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        try:
            session = _session(context)
            job = _jobs.pop(session.pid, None)
            future = job.stop() if job else remote_mantini.start(session, 'STOP')
            return track(context, session, future)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class NWO_OT_MantiniControl(bpy.types.Operator):
    bl_idname = 'nwo.mantini_control'
    bl_label = 'Mantini Control'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=[(k, k.replace('_', ' ').title(), '') for k in
        ('SPEED', 'PAUSE', 'RESUME', 'CAMERA', 'DEBUG', 'RESET_MAP', 'WEAPON_UP')])
    captured_pid: bpy.props.IntProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        if self.action == 'RESET_MAP':
            try:
                self.captured_pid = _session(context).pid
            except (OSError, ValueError) as exc:
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
            return context.window_manager.invoke_confirm(self, event)
        return self.execute(context)

    def execute(self, context):
        try:
            session = _session(context)
            if self.captured_pid and self.captured_pid != session.pid:
                raise ValueError('The selected tool changed; choose Reset Map again')
            if session.pid in _pending:
                raise ValueError('Wait for the current control to finish')
            props = _props(context)
            if self.action == 'RESET_MAP':
                job = _jobs.pop(session.pid, None)
                if job:
                    job.stop()
            if self.action == 'CAMERA':
                future = (remote_mantini.start(session, 'FOLLOW') if props.camera == 'FOLLOW'
                          else remote_mantini.control(session, props.camera))
            elif self.action == 'WEAPON_UP':
                future = remote_mantini.start(session, 'WEAPON_UP', weapon_up=props.weapon_up)
            elif self.action in {'PAUSE', 'RESUME', 'SPEED'}:
                speed = 0 if self.action == 'PAUSE' else (props.speed or 1.0)
                if self.action == 'SPEED':
                    speed = props.speed
                future = remote_mantini.control(session, 'SPEED', speed=speed)
            elif self.action == 'DEBUG':
                flags = {k: getattr(props, 'debug_' + k) for k in remote_mantini.DEBUG_FLAGS}
                flags['motion_blur'] = props.motion_blur
                future = remote_mantini.control(session, 'DEBUG', flags=flags)
            else:
                future = remote_mantini.control(session, self.action)
            return track(context, session, future)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class NWO_OT_MantiniEditTask(bpy.types.Operator):
    bl_idname = 'nwo.mantini_edit_task'
    bl_label = 'Edit Task List'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=[(k, k.title(), '') for k in ('ADD', 'INSERT', 'COPY', 'DELETE', 'UP', 'DOWN')])

    def execute(self, context):
        props = _props(context)
        count = len(props.tasks)
        index = min(max(0, props.task_index), max(0, count - 1))
        boundary = props.loop_start - 1
        if self.action in {'ADD', 'INSERT', 'COPY'}:
            if count >= mantini_tasks.MAX_TASKS:
                self.report({'ERROR'}, 'Task list is full')
                return {'CANCELLED'}
            value = _task(props.tasks[index]) if count and self.action == 'COPY' else mantini_tasks.Task()
            _set_task(props.tasks.add(), value)
            target = count if self.action == 'ADD' else index + (self.action == 'COPY')
            props.tasks.move(count, target)
            props.task_index = target
            if target <= boundary and count:
                boundary += 1
        elif count and self.action == 'DELETE':
            props.tasks.remove(index)
            props.task_index = min(index, max(0, count - 2))
            if index < boundary:
                boundary -= 1
        elif count:
            target = min(max(0, index + (-1 if self.action == 'UP' else 1)), count - 1)
            props.tasks.move(index, target)
            props.task_index = target
            if boundary == index:
                boundary = target
            elif target <= boundary < index:
                boundary += 1
            elif index < boundary <= target:
                boundary -= 1
        props.loop_start = min(max(1, boundary + 1), max(1, len(props.tasks)))
        return {'FINISHED'}


class NWO_OT_MantiniEditPoint(bpy.types.Operator):
    bl_idname = 'nwo.mantini_edit_point'
    bl_label = 'Edit Task Points'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=(('ADD', 'Add', ''), ('DELETE', 'Delete', ''),
        ('MISSING', 'Add Missing Points', 'Add placeholders for referenced points; set their coordinates before playback')))

    def execute(self, context):
        props = _props(context)
        if self.action == 'DELETE':
            if 0 <= props.point_index < len(props.task_points):
                props.task_points.remove(props.point_index)
                props.point_index = max(0, min(props.point_index, len(props.task_points) - 1))
            return {'FINISHED'}
        names = {p.name for p in props.task_points}
        if self.action == 'MISSING':
            missing = sorted({n for t in props.tasks if t.kind in mantini_tasks.POINT_TASKS for n in (t.point, t.facing) if n} - names)
        else:
            number = 1
            while f'custom/point{number}' in names: number += 1
            missing = [f'custom/point{number}']
        if len(props.task_points) + len(missing) > 512:
            self.report({'ERROR'}, 'Task set supports at most 512 points')
            return {'CANCELLED'}
        for name in missing:
            props.task_points.add().name = name
        props.point_index = max(0, len(props.task_points) - len(missing))
        if missing:
            self.report({'INFO'}, 'Set the added point coordinates for the loaded map before running')
        return {'FINISHED'}


class NWO_OT_MantiniEditSquad(bpy.types.Operator):
    bl_idname = 'nwo.mantini_edit_squad'
    bl_label = 'Edit Squads'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=(('ADD', 'Add', ''), ('DELETE', 'Delete', ''),
        ('MISSING', 'Add Missing Squads', ''), ('COPY_PREVIEW', 'Use Preview Character', 'Copy the main character and weapons into this squad')))

    def execute(self, context):
        props = _props(context)
        if self.action == 'DELETE':
            if 0 <= props.squad_index < len(props.squads):
                props.squads.remove(props.squad_index)
                props.squad_index = max(0, min(props.squad_index, len(props.squads) - 1))
        elif self.action == 'COPY_PREVIEW':
            if 0 <= props.squad_index < len(props.squads):
                row = props.squads[props.squad_index]
                for key in ('character', 'weapon', 'secondary_weapon', 'variant'): setattr(row, key, getattr(props, key))
        else:
            names = {'User Squad', *(s.name for s in props.squads)}
            if self.action == 'MISSING':
                missing = sorted({n for t in props.tasks for n in mantini_tasks.squad_references(_task(t)) if n} - names)
            else:
                number = 2
                while f'User Squad {number}' in names: number += 1
                missing = [f'User Squad {number}']
            if len(props.squads) + len(missing) > 128:
                self.report({'ERROR'}, 'Task set supports at most 128 squad definitions')
                return {'CANCELLED'}
            for name in missing: props.squads.add().name = name
            props.squad_index = max(0, len(props.squads) - len(missing))
        return {'FINISHED'}


def _seat_vehicle(props, task):
    name = task.vehicle if task.kind in mantini_tasks.VEHICLE_ACTOR_TASKS else task.target
    if name == 'User Squad': return props.vehicle
    return next((s.vehicle for s in props.squads if s.name == name), '')


class NWO_OT_MantiniReadSeats(bpy.types.Operator):
    bl_idname = 'nwo.mantini_read_seats'
    bl_label = 'Read Vehicle Seats'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        try:
            props = _props(context)
            task = props.tasks[props.task_index]
            vehicle = _seat_vehicle(props, task)
            seats = remote_mantini.read_vehicle_seats(Path(_project().project_path) / 'tags', vehicle)
            props.vehicle_seats.clear()
            for seat in seats: props.vehicle_seats.add().name = seat
            props.seat_vehicle = vehicle
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniPresets(bpy.types.Operator):
    bl_idname = 'nwo.mantini_presets'
    bl_label = 'Mantini Task Sets'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=[(k, label, '') for k, label in
        (('REFRESH', 'Refresh Task Sets'), ('LOAD', 'Load Task Set'), ('SAVE', 'Save'), ('SAVE_AS', 'Save As'),
         ('NEW', 'New Task Set'), ('UPGRADE', 'Upgrade Legacy Steps'))])
    name: bpy.props.StringProperty(name='Name')
    captured_project: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        if self.action == 'SAVE_AS':
            self.captured_project = str(Path(_project().project_path).resolve())
            self.name = _props(context).task_name
            return context.window_manager.invoke_props_dialog(self, width=360)
        return self.execute(context)

    def execute(self, context):
        try:
            props = _props(context)
            project = str(Path(_project().project_path).resolve())
            if self.captured_project and self.captured_project != project:
                raise ValueError('Project changed; choose Save As again')
            if self.action == 'NEW':
                _load_task_set(props, mantini_tasks.TaskSet('Untitled', 'Custom', ()), project)
            elif self.action == 'UPGRADE':
                from ..mantini_legacy import upgrade
                item = replace(_task_set(props), source=props.preset_path)
                _load_task_set(props, upgrade(item), project)
            elif self.action == 'REFRESH':
                props.presets.clear()
                errors = 0
                ready_count = 0
                for path in mantini_tasks.catalog(project):
                    try:
                        info = mantini_tasks.read(path)
                    except (OSError, ValueError, TypeError):
                        errors += 1
                        continue
                    row = props.presets.add()
                    row.name, row.path, row.category = info.name, str(path), info.category
                    row.legacy = path.suffix.lower() == '.xml'
                    row.issues = len(mantini_tasks.task_issues(info))
                    ready_count += row.issues == 0
                props.catalog_project = project
                props.preset_index = 0
                props.catalog_message = (f'{len(props.presets)} task sets; {ready_count} pass dependency checks'
                                         + (f'; {errors} unreadable' if errors else ''))
            elif self.action == 'LOAD':
                if props.catalog_project != project or not 0 <= props.preset_index < len(props.presets):
                    raise ValueError('Refresh task sets for this project first')
                item = mantini_tasks.read(props.presets[props.preset_index].path)
                _load_task_set(props, item, project)
            else:
                if self.action == 'SAVE_AS':
                    props.task_name = self.name.strip() or props.task_name
                overwrite = None
                if self.action == 'SAVE':
                    if props.preset_project != project:
                        raise ValueError('Use Save As for this project')
                    overwrite = props.preset_path
                path = mantini_tasks.save(project, _task_set(props), overwrite=overwrite)
                props.preset_path, props.preset_project = str(path), project
                self.report({'INFO'}, f'Saved {path.name}')
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_UL_MantiniTasks(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index=0, flt_flag=0):
        layout.label(text=f'{index + 1}. ' + _task(item).label, icon='ERROR' if item.kind == 'UNSUPPORTED' else 'ANIM' if item.kind == 'ANIMATION' else 'TIME' if item.kind == 'WAIT' else 'PLAY')


class NWO_UL_MantiniPresets(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index=0, flt_flag=0):
        layout.label(text=item.name, icon='ERROR' if item.issues else 'LOCKED' if item.legacy else 'PRESET')
        if item.category:
            layout.label(text=item.category)
        if item.issues:
            layout.label(text=f'{item.issues} issues')

    def filter_items(self, context, data, propname):
        items = getattr(data, propname)
        needle = self.filter_name.casefold()
        return [self.bitflag_filter_item if needle in (i.name + ' ' + i.category).casefold() else 0 for i in items], []


class NWO_OT_MantiniImportPreset(bpy.types.Operator):
    bl_idname = 'nwo.mantini_import_preset'
    bl_label = 'Import Mantini Task Set'
    bl_description = 'Read a Foundry or legacy Mantini task set; unsupported tasks are marked for replacement'
    bl_options = {'INTERNAL'}
    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default='*.xml;*.json', options={'HIDDEN'})
    project: bpy.props.StringProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        self.project = str(Path(_project().project_path).resolve())
        self.filepath = str(Path(self.project) / 'user/all/mantini') + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            project = str(Path(_project().project_path).resolve())
            if self.project and self.project != project:
                raise ValueError('Project changed; import the task set again')
            _load_task_set(_props(context), mantini_tasks.read(self.filepath), project)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniRefresh(bpy.types.Operator):
    bl_idname = 'nwo.mantini_refresh'
    bl_label = 'Read Character Options'
    bl_description = 'Read the character, model variants and animation graph without changing tags'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        try:
            refresh(context)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniBrowse(bpy.types.Operator):
    bl_idname = 'nwo.mantini_browse'
    bl_label = 'Choose Mantini Tag'
    bl_options = {'INTERNAL'}
    kind: bpy.props.EnumProperty(items=(('character', 'Character', ''), ('weapon', 'Weapon', ''),
        ('secondary_weapon', 'Secondary Weapon', ''), ('vehicle', 'Vehicle', ''),
        ('objective_scenario', 'Objective Scenario', '')),
        options={'SKIP_SAVE'})
    squad_index: bpy.props.IntProperty(default=-1, options={'SKIP_SAVE'})
    squad_name: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    project_path: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        try:
            self.project_path = str(Path(_project().project_path).resolve())
            if self.squad_index >= 0:
                self.squad_name = _props(context).squads[self.squad_index].name
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.filter_glob = '*.' + {'secondary_weapon': 'weapon', 'objective_scenario': 'scenario'}.get(self.kind, self.kind)
        self.filepath = str(Path(self.project_path) / 'tags') + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            project = str(Path(_project().project_path).resolve())
            if self.project_path and self.project_path != project:
                raise ValueError('Project changed while choosing the tag; open the picker again')
            path = remote_mantini.tag_path(Path(project) / 'tags', self.filepath,
                                           {'secondary_weapon': 'weapon', 'objective_scenario': 'scenario'}.get(self.kind, self.kind))
            props = _props(context)
            target = props
            if self.squad_index >= 0:
                if self.squad_index >= len(props.squads) or props.squads[self.squad_index].name != self.squad_name:
                    raise ValueError('Squad changed while choosing a tag; open the picker again')
                target = props.squads[self.squad_index]
            setattr(target, self.kind, path)
            if self.kind == 'objective_scenario': _read_objectives(props, project)
            if self.kind == 'character' and self.squad_index < 0:
                refresh(context)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def _read_objectives(props, project):
    props.objectives_source = ''
    props.objectives.clear()
    for name, tasks in remote_mantini.read_objectives(Path(project) / 'tags', props.objective_scenario).items():
        row = props.objectives.add()
        row.name = name
        for task in tasks: row.tasks.add().name = task
    props.objectives_source = str(Path(project).resolve()) + '|' + props.objective_scenario


class NWO_OT_MantiniReadObjectives(bpy.types.Operator):
    bl_idname = 'nwo.mantini_read_objectives'
    bl_label = 'Read Scenario Objectives'
    bl_description = 'Read objective and task names without changing the scenario'

    def execute(self, context):
        try:
            _read_objectives(_props(context), _project().project_path)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniLoadMap(bpy.types.Operator):
    bl_idname = 'nwo.mantini_load_map'
    bl_label = 'Load Map'
    bl_options = {'INTERNAL'}
    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default='*.scenario', options={'HIDDEN'})
    project: bpy.props.StringProperty(options={'HIDDEN'})
    pid: bpy.props.IntProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        try:
            session = _session(context)
            self.project, self.pid = session.project_path, session.pid
            self.filepath = str(Path(self.project) / 'tags') + '\\'
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            session = _session(context)
            if session.pid != self.pid or session.project_path != self.project:
                raise ValueError('The selected tool changed; choose the map again')
            # Validate before stopping the current job.
            path = remote_mantini.tag_path(Path(self.project) / 'tags', self.filepath, 'scenario')
            job = _jobs.pop(session.pid, None)
            if job:
                job.stop()
            return track(context, session, remote_mantini.control(session, 'LOAD_MAP', scenario=path))
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


def _text(layout, text, width=42):
    for line in textwrap.wrap(text, width):
        layout.label(text=line)


def _presets(layout, props):
    row = layout.row(align=True)
    row.label(text='Task Sets')
    row.operator('nwo.mantini_presets', text='', icon='FILE_REFRESH').action = 'REFRESH'
    layout.template_list('NWO_UL_MantiniPresets', '', props, 'presets', props, 'preset_index', rows=5)
    row = layout.row(align=True)
    row.operator('nwo.mantini_presets', text='New', icon='ADD').action = 'NEW'
    row.operator('nwo.mantini_presets', text='Load', icon='IMPORT').action = 'LOAD'
    row.operator('nwo.mantini_import_preset', text='', icon='FILE_FOLDER')
    if props.catalog_message:
        _text(layout, props.catalog_message)


def _tag_buttons(row, kind, squad_index=-1):
    search = row.operator('nwo.get_tags_list', text='', icon='VIEWZOOM')
    search.list_type = 'mantini_' + kind
    search.mantini_squad_index = squad_index
    browse = row.operator('nwo.mantini_browse', text='', icon='FILE_FOLDER')
    browse.kind, browse.squad_index = kind, squad_index


def _editor(layout, props, metadata=None):
    metadata = metadata if metadata is not None else layout
    metadata.prop(props, 'task_name')
    metadata.prop(props, 'category')
    row = metadata.row(align=True)
    save = row.row(align=True)
    save.enabled = _can_save(props)
    save.operator('nwo.mantini_presets', text='Save').action = 'SAVE'
    row.operator('nwo.mantini_presets', text='Save As').action = 'SAVE_AS'
    if props.preset_path.lower().endswith('.xml'):
        metadata.label(text='Legacy source · Save As to make a copy', icon='LOCKED')
    if any(t.kind == 'UNSUPPORTED' and t.legacy_xml for t in props.tasks):
        metadata.operator('nwo.mantini_presets', text='Upgrade Legacy Steps', icon='FILE_REFRESH').action = 'UPGRADE'
    if props.source_scenario:
        metadata.prop(props, 'source_scenario')
    if any(t.kind in {'SET_OBJECTIVE', 'SET_TASK'} for t in props.tasks):
        row = metadata.row(align=True)
        row.prop(props, 'objective_scenario')
        _tag_buttons(row, 'objective_scenario')
        row.operator('nwo.mantini_read_objectives', text='', icon='FILE_REFRESH')
        _text(metadata, 'Load this scenario in Tag Test before running objective tasks.')
        _text(metadata, 'Duplicate objective or task names are excluded from the lists.')
    if props.task_description:
        _text(metadata, props.task_description)
    filters = json.loads(props.character_filter)
    if filters:
        _text(metadata, 'Original character filters: ' + ', '.join(filters))
    for note in json.loads(props.import_notes):
        _text(metadata, note)
    row = layout.row()
    row.template_list('NWO_UL_MantiniTasks', '', props, 'tasks', props, 'task_index', rows=7)
    col = row.column(align=True)
    col.operator('nwo.mantini_edit_task', text='', icon='TRIA_UP').action = 'UP'
    col.operator('nwo.mantini_edit_task', text='', icon='TRIA_DOWN').action = 'DOWN'
    row = layout.row(align=True)
    for action, label in (('ADD', 'Add'), ('INSERT', 'Insert'), ('COPY', 'Copy'), ('DELETE', 'Delete')):
        row.operator('nwo.mantini_edit_task', text=label).action = action
    if 0 <= props.task_index < len(props.tasks):
        task = props.tasks[props.task_index]
        box = layout.box()
        box.prop(task, 'kind')
        if task.kind not in {'WAIT', 'PRINT', 'UNSUPPORTED'}:
            box.prop_search(task, 'target', props, 'squad_names')
        if task.kind == 'ANIMATION':
            if task.target == 'User Squad': box.prop_search(task, 'animation', props, 'animations')
            else: box.prop(task, 'animation')
            box.prop(task, 'graph')
        elif task.kind == 'WAIT':
            box.prop(task, 'ticks')
        elif task.kind in {'SET_OBJECTIVE', 'SET_TASK'}:
            project = utils.get_project()
            source = str(Path(project.project_path).resolve()) + '|' + props.objective_scenario if project else ''
            valid = bool(source and props.objectives_source == source)
            if valid: box.prop_search(task, 'objective', props, 'objectives')
            else: box.prop(task, 'objective')
            if task.kind == 'SET_TASK':
                objective = props.objectives.get(task.objective) if valid else None
                if objective: box.prop_search(task, 'scenario_task', objective, 'tasks')
                else: box.prop(task, 'scenario_task')
        elif task.kind in mantini_tasks.BOOL_TASKS:
            box.prop(task, 'enabled', text=mantini_tasks.TASK_LABELS[task.kind])
        elif task.kind in mantini_tasks.POINT_TASKS:
            box.prop_search(task, 'point', props, 'task_points')
            if task.kind in {'GO_TO', 'FLY_TO', 'GO_TO_POSTURE'}:
                box.prop(task, 'tolerance')
            if task.kind in {'TELEPORT', 'GO_BY'}:
                box.prop_search(task, 'facing', props, 'task_points', text='Plane Point' if task.kind == 'GO_BY' else 'Facing Point')
            if task.kind == 'GO_TO_POSTURE': box.prop(task, 'value', text='Posture')
            if task.kind == 'FLY_TO':
                _text(box, 'Use a flight-capable actor or vehicle and a reachable point at flight height.')
            elif task.kind == 'GO_TO_POSTURE':
                _text(box, 'Needs a posture supported by this character and a suitable map point.')
        elif task.kind == 'MOVE_DIRECTION':
            box.prop(task, 'direction')
            box.prop(task, 'distance')
            box.prop(task, 'facing_angle')
        elif task.kind in mantini_tasks.TEXT_TASKS:
            box.prop(task, 'value', text={'TEAM': 'Team', 'POSTURE': 'Posture', 'ACTIVITY': 'Activity', 'PRINT': 'Message'}[task.kind])
        elif task.kind in {'SHIELD', 'COMBAT_STATUS'}:
            box.prop(task, 'number')
            _text(box, '0–1 shield strength' if task.kind == 'SHIELD' else '0: Default · 1: Idle · 2: Alert · 3: Active')
        elif task.kind == 'UNSUPPORTED':
            _text(box, task.note)
            _text(box, 'Choose a supported task above or delete this row before running.')
        if task.kind in mantini_tasks.VEHICLE_ACTOR_TASKS:
            box.prop_search(task, 'vehicle', props, 'squad_names')
            box.prop(task, 'wait')
            if task.wait: box.prop(task, 'timeout_ticks')
        if task.kind in mantini_tasks.MOVEMENT_TASKS:
            box.prop(task, 'wait', text='Wait for Movement')
            box.prop(task, 'timeout_ticks')
            _text(box, 'Requires Reach Tag Test launched with this version of Foundry.')
            _text(box, 'Movement temporarily enables AI for braindead actors and restores it afterward.')
        if task.kind in mantini_tasks.SEAT_TASKS:
            row = box.row(align=True)
            if props.seat_vehicle and props.seat_vehicle == _seat_vehicle(props, task):
                row.prop_search(task, 'seat', props, 'vehicle_seats')
            else: row.prop(task, 'seat')
            row.operator('nwo.mantini_read_seats', text='', icon='FILE_REFRESH')
        if task.kind in {'SEE_SQUAD', 'SHOOT_SQUAD'}:
            box.prop_search(task, 'other', props, 'squad_names')
        if task.kind != 'UNSUPPORTED':
            selected = _task_set(props)
            for issue in mantini_tasks.task_issues(selected, main_vehicle=props.vehicle):
                if not issue.startswith(f'Task {props.task_index + 1}: '):
                    continue
                _text(box, issue.removeprefix(f'Task {props.task_index + 1}: '))
        if task.legacy_xml:
            box.prop(props, 'show_legacy_details')
            if props.show_legacy_details:
                from ..mantini_legacy import xml_root
                try:
                    elements = xml_root(task.legacy_xml.encode('utf8')).iter()
                    next(elements)  # The root has no parameter value.
                except (ValueError, UnicodeError):
                    elements = ()
                    _text(box, 'Original XML is preserved but cannot be displayed.')
                for element in elements:
                    if not element.text or not element.text.strip(): continue
                    if 'Script' in element.tag: continue
                    key = element.get('ArgumentIndex') or element.get('index')
                    _text(box, f'{element.tag}{" " + key if key is not None else ""}: {element.text.strip()}')
    layout.prop(props, 'show_task_points', icon='TRIA_DOWN' if props.show_task_points else 'TRIA_RIGHT', emboss=False)
    if props.show_task_points:
        points = layout.box()
        points.template_list('UI_UL_list', 'mantini_points', props, 'task_points', props, 'point_index', rows=4)
        row = points.row(align=True)
        row.operator('nwo.mantini_edit_point', text='Add').action = 'ADD'
        row.operator('nwo.mantini_edit_point', text='Delete').action = 'DELETE'
        points.operator('nwo.mantini_edit_point', text='Add Missing Points').action = 'MISSING'
        if 0 <= props.point_index < len(props.task_points):
            point = props.task_points[props.point_index]
            points.prop(point, 'name')
            points.prop(point, 'use_scenario')
            for keys in (('x', 'y', 'z'), ('yaw', 'pitch', 'roll')):
                row = points.row(align=True)
                row.enabled = not point.use_scenario
                for key in keys: row.prop(point, key)
            if not point.use_scenario: points.prop(point, 'ready')
        _text(points, 'Use Loaded Map Point keeps an authored point’s height and facing. Enter its point-set/name. New runtime points use ground-level XY coordinates.')
    layout.prop(props, 'show_squads', icon='TRIA_DOWN' if props.show_squads else 'TRIA_RIGHT', emboss=False)
    if props.show_squads:
        squads = layout.box()
        squads.template_list('UI_UL_list', 'mantini_squads', props, 'squads', props, 'squad_index', rows=4)
        row = squads.row(align=True)
        row.operator('nwo.mantini_edit_squad', text='Add').action = 'ADD'
        row.operator('nwo.mantini_edit_squad', text='Delete').action = 'DELETE'
        squads.operator('nwo.mantini_edit_squad', text='Add Missing Squads').action = 'MISSING'
        if 0 <= props.squad_index < len(props.squads):
            squad = props.squads[props.squad_index]
            squads.prop(squad, 'name')
            squads.operator('nwo.mantini_edit_squad', text='Use Preview Character').action = 'COPY_PREVIEW'
            for key in ('character', 'weapon', 'secondary_weapon', 'vehicle'):
                row = squads.row(align=True)
                row.prop(squad, key)
                _tag_buttons(row, key, props.squad_index)
            for key in ('variant', 'vehicle_variant', 'team', 'count', 'from_camera'):
                squads.prop(squad, key)
            if not squad.from_camera:
                row = squads.row(align=True)
                for key in ('x', 'y', 'z'): row.prop(squad, key)
            row = squads.row(align=True)
            for key in ('yaw', 'pitch', 'roll'): row.prop(squad, key)
            squads.prop(squad, 'auto_spawn')
            squads.prop(squad, 'ready')
        _text(squads, 'Only referenced squads are created. Use one vehicle per squad; up to 16 actors per preview.')


def draw(layout, context, session, busy):
    props = _props(context)
    connected = session is not None and session.protocol.game == 'reach' and session.info().state == 'connected'
    running = connected and session.pid in _jobs
    ready = connected and not busy
    header = layout.row(align=True)
    header.prop(context.window_manager.nwo_haloscript, 'session', text='Tool')
    header.operator('nwo.haloscript_reconnect', text='', icon='FILE_REFRESH')
    layout.row().prop(props, 'mode', expand=True)
    # A wide sidebar follows the original two-column arrangement. Narrow
    # sidebars stack the same groups, keeping labels readable at default width.
    width = getattr(getattr(context, 'region', None), 'width', 0)
    scale = context.preferences.system.ui_scale or 1.0
    wide_editor = width / scale >= 760 and props.mode == 'ADVANCED'
    if wide_editor:
        split = layout.split(factor=.72)
        workspace, controls = split.column(), split.column()
        columns = workspace.split(factor=.43)
        main, task_column = columns.column(), columns.column()
    elif width / scale >= 540:
        split = layout.split(factor=.55)
        main, controls = split.column(), split.column()
    else:
        main, controls = layout.column(), None
    settings = main.box()
    settings.enabled = not running
    for name in ('character', 'variant', 'weapon', 'vehicle'):
        if name == 'variant':
            settings.prop_search(props, name, props, 'variants')
        else:
            row = settings.row(align=True)
            row.prop(props, name)
            _tag_buttons(row, name)
    if props.vehicle:
        settings.prop(props, 'vehicle_variant')
    row = settings.row(align=True)
    row.prop(props, 'weapon_up')
    row.operator('nwo.mantini_refresh', text='', icon='FILE_REFRESH')
    setup = settings.row()
    setup.enabled = ready and bool(props.character.strip())
    setup.operator('nwo.mantini_action', text='Create / Respawn', icon='OUTLINER_OB_ARMATURE').action = 'CREATE'
    action = task_column.box() if wide_editor else main.box()
    action.enabled = not running
    if props.mode == 'SIMPLE':
        action.prop(props, 'action')
        if props.action == 'ANIMATION':
            action.template_list('UI_UL_list', 'mantini_animations', props, 'animations', props, 'animation_index', rows=7)
            action.prop_search(props, 'animation', props, 'animations')
        else:
            _presets(action, props)
            action.label(text=f'{props.task_name} · {len(props.tasks)} tasks')
            action.template_list('NWO_UL_MantiniTasks', 'simple', props, 'tasks', props, 'task_index', rows=4)
    else:
        if wide_editor:
            library = main.box()
            library.enabled = not running
            _presets(library, props)
            metadata = main.box()
            metadata.enabled = not running
            _editor(action, props, metadata)
        else:
            _presets(action, props)
            _editor(action, props)
    row = action.row(align=True)
    row.prop(props, 'loop')
    row.prop(props, 'reset_position')
    if props.loop and (props.mode == 'ADVANCED' or props.action == 'TASK_SET'):
        action.prop(props, 'loop_start')
    row = action.row()
    row.scale_y = 1.4
    single_animation = props.mode == 'SIMPLE' and props.action == 'ANIMATION'
    task_set = _task_set(props)
    issues = mantini_tasks.task_issues(task_set, main_vehicle=props.vehicle) if not single_animation else ()
    if not single_animation and props.tasks:
        try: task_set.validate()
        except ValueError as exc: issues = (str(exc),) + issues
    row.enabled = ready and bool(props.character) and (bool(props.animation) if single_animation else bool(props.tasks) and not issues)
    row.operator('nwo.mantini_run', text='Play Animation' if props.mode == 'SIMPLE' and props.action == 'ANIMATION' else 'Run Tasks', icon='PLAY')
    if issues:
        _text(action, f'{len(issues)} playback issues — resolve in Advanced mode:')
        for issue in issues[:3]: _text(action, issue)
        if len(issues) > 3: _text(action, f'… and {len(issues) - 3} more. Select a task to inspect its parameters.')
    maps = main.box()
    row = maps.row(align=True)
    row.enabled = connected and session.pid not in _pending
    row.operator('nwo.mantini_load_map', text='Load Map')
    row.operator('nwo.mantini_control', text='Reset Map').action = 'RESET_MAP'
    maps.prop(props, 'show_map_setup', icon='TRIA_DOWN' if props.show_map_setup else 'TRIA_RIGHT', emboss=False)
    if props.show_map_setup:
        config = maps.column()
        config.enabled = not running
        config.prop(props, 'team')
        row = config.row(align=True)
        row.prop(props, 'secondary_weapon')
        _tag_buttons(row, 'secondary_weapon')
        for name, title in (('origin', 'Start Point'), ('destination', 'Destination')):
            box = config.box()
            box.label(text=title)
            point = getattr(props, name)
            box.prop(point, 'from_camera')
            if not point.from_camera:
                row = box.row(align=True)
                row.prop(point, 'x'); row.prop(point, 'y')
            row = box.row(align=True)
            row.prop(point, 'yaw'); row.prop(point, 'pitch')
        _text(maps, 'Manual XY uses game units, with no height control. Camera points are captured at creation.')
        _text(maps, 'Character, weapon and vehicle assets must be active in the loaded map zone.')
        moves = maps.column()
        moves.enabled = ready
        moves.label(text='Movement (Experimental)')
        row = moves.row(align=True)
        row.operator('nwo.mantini_action', text='Move to Destination').action = 'MOVE'
        row.operator('nwo.mantini_action', text='Return to Start').action = 'RETURN'
    if controls is None:
        controls = layout.column()
    game = controls.box()
    game.label(text='Game')
    game.prop(props, 'speed', slider=True)
    buttons = game.column()
    buttons.enabled = connected and session.pid not in _pending
    row = buttons.row(align=True)
    row.operator('nwo.mantini_control', text='Apply Speed').action = 'SPEED'
    row.operator('nwo.mantini_control', text='', icon='PAUSE').action = 'PAUSE'
    row.operator('nwo.mantini_control', text='', icon='PLAY').action = 'RESUME'
    buttons.operator('nwo.mantini_stop', text='Stop / Remove', icon='CANCEL')
    camera = controls.box()
    camera.prop(props, 'camera')
    row = camera.row()
    row.enabled = connected and session.pid not in _pending
    row.operator('nwo.mantini_control', text='Apply Camera').action = 'CAMERA'
    controls.prop(props, 'show_debug')
    if props.show_debug:
        debug = controls.box()
        debug.prop(props, 'debug_objects')
        objects = debug.column()
        objects.enabled = props.debug_objects
        for key in ('vectors', 'bounds', 'physics', 'collision'):
            objects.prop(props, 'debug_' + key)
        for key in ('nodes', 'markers'):
            debug.prop(props, 'debug_' + key)
        debug.prop(props, 'motion_blur')
        row = debug.row()
        row.enabled = connected and session.pid not in _pending
        row.operator('nwo.mantini_control', text='Apply Debug Settings').action = 'DEBUG'
    status = controls.box()
    status.label(text='Tool Status: ' + ('Running Tasks' if running else 'Ready' if connected else 'Not Connected'), icon='TIME' if running else 'CHECKMARK' if connected else 'UNLINKED')
    if not connected:
        _text(status, 'Launch Tag Test with HaloScript Connection enabled, then select it above.')
    elif props.result_session == str(session.pid) and props.result:
        _text(status, props.result)
    row = status.row()
    row.enabled = ready
    row.operator('nwo.mantini_action', text='Check Actor', icon='INFO').action = 'STATUS'


class NWO_PT_Mantini(bpy.types.Panel):
    bl_idname = 'NWO_PT_Mantini'
    bl_label = 'Mantini'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Mantini'

    @classmethod
    def poll(cls, context):
        project = utils.get_project()
        return bool(project and project.game == 'reach')

    def draw(self, context):
        from . import haloscript
        try:
            session = haloscript._selected(context)
        except (OSError, ValueError):
            session = None
        draw(self.layout, context, session, session is not None and haloscript._busy(session.pid))


property_classes = (NWO_MantiniName, NWO_MantiniObjective, NWO_MantiniPoint, NWO_MantiniTask, NWO_MantiniTaskPoint, NWO_MantiniSquad, NWO_MantiniPreset, NWO_MantiniProperties)
operator_classes = (NWO_OT_MantiniRefresh, NWO_OT_MantiniBrowse, NWO_OT_MantiniRun, NWO_OT_MantiniStop,
                    NWO_OT_MantiniControl, NWO_OT_MantiniEditTask, NWO_OT_MantiniPresets, NWO_OT_MantiniLoadMap,
                    NWO_OT_MantiniImportPreset, NWO_OT_MantiniEditPoint, NWO_OT_MantiniEditSquad,
                    NWO_OT_MantiniReadSeats, NWO_OT_MantiniReadObjectives, NWO_UL_MantiniTasks, NWO_UL_MantiniPresets)
panel_classes = (NWO_PT_Mantini,)
