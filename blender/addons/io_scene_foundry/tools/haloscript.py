"""Transient HaloScript controls; no connection state is stored in a blend."""
from pathlib import Path
from contextlib import contextmanager
from dataclasses import dataclass
import time
import bpy

from . import mantini_help

from ..game import object_blend, object_debug, reach_model, reach_remote, remote_camera, remote_custom, remote_quick
from .. import sidebar, utils
from ..icons import get_icon_id
from . import camera_sync, haloscript_model, haloscript_cinematic, haloscript_mantini, haloscript_quick, haloscript_toggle, haloscript_device, haloscript_blend, haloscript_graphics, haloscript_custom, haloscript_transform, haloscript_capture
from . import haloscript_dropped, haloscript_halo1
from . import haloscript_target, haloscript_scripts

_enum_cache = {}  # Keep every returned string alive until unregister.
_empty_items = [('NONE', 'No launched tools', 'Launch a supported tool with HaloScript Connection enabled', 0, 0)]
_unselected_items = [('NONE', 'Select a tool', 'Select a launched tool for this project', 0, 0)]
_project_selections = {}  # Runtime only, like the connections themselves.
_running = {}  # id(operator) -> resources that survive Blender removing its RNA.
_had_sessions = False
# Mantini is moving to the standalone app under Foundry/mantini. Preserve its
# modules, but leave its Blender UI, operators and background polling dormant.
MANTINI_ENABLED = False
CAMERA_SYNC_INTERVAL = 1 / 60
COMMAND_RESULT_INTERVAL = 1 / 60
_PANEL_ITEMS = (
    ('CONNECTION', 'HaloScript', 'Run custom HaloScript and quick commands', 0),
    ('SCENARIO', 'Scenario', 'Load a scenario, switch BSPs or zone sets, and manage checkpoints', 4),
    ('OBJECTS', 'Objects', 'Drop objects and test their appearance, animation and damage', 1),
    ('TRANSFORMS', 'Object Sync', 'Sync object and prefab transforms with the game', 10),
    ('RECORDING', 'Animation', 'Inspect blend screens, record character motion and import JMM files', 9),
    ('GAMEPLAY', 'Gameplay', 'Set simulation speed and gravity, and inspect AI', 5),
    ('DISPLAY', 'Debug Display', 'Show HUD, physics, rendering and scenario geometry overlays', 6),
    ('GRAPHICS', 'Graphics', 'Adjust lighting, shadows, exposure and fog', 8),
    ('CHEATS', 'Cheats', 'Use cheats available in the selected game', 7),
    ('CINEMATIC', 'Cinematic', 'Preview cinematics, scenes and shots in the game', 2),
    ('CAMERA', 'Camera', 'Sync cameras, save bookmarks and take screenshots', 3),
    ('DIAGNOSTICS', 'Diagnostics', 'Manage the connection and inspect Live View performance and build logs', 11),
)
_PANEL_FLAG_ITEMS = tuple((identifier, name, description, 1 << number)
                          for identifier, name, description, number in _PANEL_ITEMS)
_PANEL_ICONS = {
    'CONNECTION': 'device_terminal',
    'SCENARIO': 'scenario',
    'OBJECTS': 'game_object',
    'TRANSFORMS': 'marker',
    'RECORDING': 'animation',
    'GAMEPLAY': 'biped',
    'DISPLAY': 'render',
    'GRAPHICS': 'light',
    'CHEATS': 'equipment',
    'CINEMATIC': 'cinematic',
    'CAMERA': 'camera_track_set',
}


@dataclass
class _RunningOperation:
    operator: object
    pid: str
    wm: object
    timer: object
    future: object
    window: object
    continuous: bool

    def close(self, *, cancel=False):
        if cancel and self.future is not None:
            self.future.cancel()
        if self.timer is not None:
            try:
                self.wm.event_timer_remove(self.timer)
            except (ReferenceError, RuntimeError, ValueError):
                pass  # Blender may already have removed the window/timer.
            self.timer = None


def _operations():
    for key, operation in tuple(_running.items()):
        try:
            valid = bool(operation.operator.as_pointer())
        except ReferenceError:
            valid = False
        if not valid:
            # A modal callback can be removed by Blender without cancel().
            # Release resources without touching the invalid operator again.
            operation.close(cancel=True)
            _running.pop(key, None)
            continue
        yield operation


def _active_operations():
    return tuple(operation.operator for operation in _operations())


def _busy(pid):
    if haloscript_mantini.busy(int(pid)):
        return True
    try:
        session=reach_remote.get_session(pid)
        if getattr(session, '_farm_running', False) or getattr(session,'script_compile_busy',False):
            return True
    except (ConnectionError, ValueError):
        pass
    return any(operation.pid == str(pid) and not operation.continuous for operation in _operations())


def _camera_running(pid):
    from . import game_view
    return (game_view.camera_running(pid)
            or any(operation.pid == str(pid) and operation.continuous for operation in _operations()))


def _release_camera_control(context, pid):
    from . import game_view
    game_view.follow_game(pid)
    # Cancel every window's pending pose/startup before queuing a game camera
    # command, otherwise the next update can switch the tool back to freecam.
    for operation in tuple(_operations()):
        if operation.continuous and operation.pid == str(pid):
            operation.operator.cancel(context)


def _project_path():
    project = utils.get_project()
    return project.project_path if project and project.game in {'halo1', 'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'} else None


def _session_items(self, context):
    project = _project_path()
    active = reach_remote.sessions(project) if project else []
    # RNA stores the integer value, not the identifier. Keep it stable when a
    # different process exits, so removing an item cannot retarget a command.
    items=[]
    for session in active:
        key=(session.pid,session.executable)
        prefix='Live View — ' if getattr(session,'live_view',False) else ''
        label=f'{prefix}{Path(session.executable).stem} ({session.pid})'
        previous=_enum_cache.get(key)
        if previous is None or previous[1]!=label:
            _enum_cache[key]=(str(session.pid),label,session.executable,0,
                              previous[4] if previous else len(_enum_cache)+1)
        items.append(_enum_cache[key])
    return _unselected_items + items if items else _empty_items


def _get_session(self):
    project = _project_path()
    if project is None:
        return 0
    value = _project_selections.get(reach_remote._project_key(project), 0)
    # A closed tool must not silently redirect commands to another process.
    return value if any(item[4] == value for item in _session_items(self, None)) else 0


def _set_session(self, value):
    project = _project_path()
    if project is not None:
        _project_selections[reach_remote._project_key(project)] = value


def _selected(context):
    project = _project_path()
    if project is None:
        raise ConnectionError('Select a supported Halo editing-kit project first')
    selected = context.window_manager.nwo_haloscript.session
    if not selected.isdecimal():
        raise ConnectionError('Select a launched tool')
    return reach_remote.get_session(int(selected), project_path=project)


def _expression_updated(self, context):
    # Only the sidebar field supplies this context. Python assignments and file
    # loading must not submit commands. INVOKE_DEFAULT supplies Blender's event
    # so confirming with Enter can be distinguished from clicking away or Tab.
    if (not self.expression_use_text and context.window and getattr(context, 'haloscript_input', None) == self
            and bpy.ops.nwo.haloscript_execute.poll()):
        bpy.ops.nwo.haloscript_execute('INVOKE_DEFAULT', from_field=True)


class NWO_HaloScriptProperties(bpy.types.PropertyGroup):
    toggles: bpy.props.CollectionProperty(type=haloscript_toggle.NWO_HaloScriptToggleValue, options={'SKIP_SAVE'})
    active_panels: bpy.props.EnumProperty(name='Panels', items=_PANEL_FLAG_ITEMS,
        default={'CONNECTION'}, options={'ENUM_FLAG', 'SKIP_SAVE'})
    pinned_panels: bpy.props.EnumProperty(name='Pinned Panels', items=_PANEL_FLAG_ITEMS,
        options={'ENUM_FLAG', 'SKIP_SAVE'})
    collapsed_panels: bpy.props.EnumProperty(name='Collapsed Panels', items=_PANEL_FLAG_ITEMS,
        options={'ENUM_FLAG', 'SKIP_SAVE'})
    session: bpy.props.EnumProperty(name='Tool', items=_session_items, description='Choose which running Halo tool receives commands',
                                    get=_get_session, set=_set_session, options={'SKIP_SAVE'})
    expression: bpy.props.StringProperty(name='HaloScript', default='unit_get_health $', options={'SKIP_SAVE'},
                                         update=_expression_updated,
                                         description='A HaloScript expression; press Enter to run. Use $ as a separate argument for the selected object, for example (physics_wake $)')
    expression_text: bpy.props.PointerProperty(name='HaloScript Text', type=bpy.types.Text,
        options={'SKIP_SAVE'}, description='Run commands from this Blender text; edit it in the Text Editor')
    expression_use_text: bpy.props.BoolProperty(name='Use HaloScript Text', default=False,
        options={'SKIP_SAVE'}, description='Use a Blender text datablock instead of the inline command')
    # Keep the original RNA identifiers for callers; the placeholder is now $.
    percent_target: bpy.props.EnumProperty(name='Target', default='PLAYER', items=remote_custom.TARGET_ITEMS,
        options={'SKIP_SAVE'}, description='Replace standalone $ variables in code when sending; quoted text and comments stay literal')
    percent_object: bpy.props.EnumProperty(name='Scenario Object', items=haloscript_custom.object_items,
        get=haloscript_custom.get_object, set=haloscript_custom.set_object, options={'SKIP_SAVE'})
    percent_expression: bpy.props.StringProperty(name='Object Expression', default='(player_get 0)',
        options={'SKIP_SAVE'}, description='A HaloScript expression returning the object to use for $')
    percent_error: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    loop: bpy.props.BoolProperty(name='Loop', default=False, options={'SKIP_SAVE'},
        description='Repeat the custom HaloScript in the selected tool until Stop Loop is pressed')
    loop_time: bpy.props.FloatProperty(name='Loop Time (s)', default=1.0, min=0.0,
        max=remote_custom.MAX_LOOP_TIME, precision=3, options={'SKIP_SAVE'},
        description='Seconds to wait after each iteration; converted to game ticks at 30 ticks per second')
    result: bpy.props.StringProperty(options={'SKIP_SAVE'})
    result_session: bpy.props.StringProperty(options={'SKIP_SAVE'})
    model: bpy.props.PointerProperty(type=haloscript_model.NWO_HaloScriptModelProperties, options={'SKIP_SAVE'})
    halo1: bpy.props.PointerProperty(type=haloscript_halo1.NWO_Halo1Properties, options={'SKIP_SAVE'})
    device: bpy.props.PointerProperty(type=haloscript_device.NWO_HaloScriptDeviceProperties, options={'SKIP_SAVE'})
    blend: bpy.props.PointerProperty(type=haloscript_blend.NWO_HaloScriptBlendProperties, options={'SKIP_SAVE'})
    cinematic: bpy.props.PointerProperty(type=haloscript_cinematic.NWO_HaloScriptCinematicProperties, options={'SKIP_SAVE'})
    quick: bpy.props.PointerProperty(type=haloscript_quick.NWO_HaloScriptQuickProperties, options={'SKIP_SAVE'})
    graphics: bpy.props.PointerProperty(type=haloscript_graphics.NWO_HaloScriptGraphicsProperties, options={'SKIP_SAVE'})
    transform: bpy.props.PointerProperty(type=haloscript_transform.NWO_HaloScriptTransformProperties, options={'SKIP_SAVE'})
    capture: bpy.props.PointerProperty(type=haloscript_capture.NWO_HaloScriptCaptureProperties, options={'SKIP_SAVE'})
    camera_target: bpy.props.EnumProperty(name='Target', options={'SKIP_SAVE'}, items=(
        ('AUTO', 'Active View', 'Follow the viewport; entering camera view uses its camera automatically'),
        ('VIEWPORT', 'Viewport', 'Sync the current 3D viewport'),
        ('CAMERA', 'Scene Camera', 'Sync the active scene camera; create one when reading if needed')),
        default='AUTO', description='Choose what to sync in Blender. For Halo 3 and ODST, match the render aspect ratio to the game display')
    camera_continuous: bpy.props.BoolProperty(name='Continuous to Game', default=False,
        options={'SKIP_SAVE'}, description='Stream camera changes at up to 60 updates per second while keeping HaloScript tools available; Game to Blender always runs once')


class _HaloScriptOperation:
    def _start(self, context, session, future):
        props = context.window_manager.nwo_haloscript
        self._pid = str(session.pid)
        self._future = future
        continuous = getattr(self, '_continuous', False)
        props.result = 'Continuous camera sync active' if continuous else 'Waiting for the tool…'
        props.result_session = self._pid
        self._wm = context.window_manager
        self._timer = self._wm.event_timer_add(
            CAMERA_SYNC_INTERVAL if continuous else COMMAND_RESULT_INTERVAL, window=context.window)
        self._wm.modal_handler_add(self)
        _running[id(self)] = _RunningOperation(self, self._pid, self._wm, self._timer,
            future, context.window, getattr(self, '_continuous', False))
        return {'RUNNING_MODAL'}

    def _finish(self):
        operation = _running.pop(id(self), None)
        if operation is not None:
            operation.close()
        self._timer = None

    def _set_future(self, future):
        self._future = future
        _running[id(self)].future = future

    def modal(self, context, event):
        if id(self) not in _running:
            return {'CANCELLED'}
        if event.type != 'TIMER' or not self._future.done():
            return {'PASS_THROUGH'}
        self._finish()
        context.window_manager.nwo_haloscript.result_session = self._pid
        try:
            result = self._future.result()
            text = self._completed(context, result)
        except Exception as exc:
            context.window_manager.nwo_haloscript.result = str(exc)[:1024]
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        context.window_manager.nwo_haloscript.result = text[:1024]
        self.report({'INFO'}, f'HaloScript: {text[:200]}')
        return {'FINISHED'}

    def _completed(self, context, result):
        return result if isinstance(result, str) else 'Completed' if result.type_id == 4 else repr(result.value)

    def cancel(self, context):
        self._future.cancel()  # Already-sent requests are allowed to finish, never replayed.
        self._finish()


class NWO_OT_Halo1ObjectAction(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.halo1_object_action'
    bl_label = 'Halo 1 Object Action'
    bl_description = 'Drop object tags in Halo 1, optionally with a linked Blender marker'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=(('REFRESH', 'Refresh', ''), ('DROP', 'Drop', ''),
                                        ('LINK', 'Link to Blender', ''),
                                        ('DELETE', 'Delete', '')), options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        return {
            'REFRESH': 'Update the lists of loaded object tags and tracked drops',
            'DROP': 'Spawn the chosen object in front of the game camera',
            'LINK': 'Create a Blender marker linked to the selected game object',
            'DELETE': 'Remove the selected dropped object from the game',
        }[properties.action]

    def execute(self, context):
        try:
            session = _selected(context)
            if _busy(session.pid): raise RuntimeError('Wait for the current command')
            self._session = session
            self._scene = context.scene
            self._geometry = context.window_manager.nwo_haloscript.model.import_geometry
            return self._start(context, session, haloscript_halo1.start(context, session, self.action))
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def _completed(self, context, result):
        from ..game.dropped_object_sync import DropResult
        if isinstance(result, DropResult) and context.scene != self._scene:
            return result.message + '; marker import skipped because the scene changed'
        return haloscript_halo1.completed(context, self._session, self.action, result, geometry=self._geometry)


class NWO_OT_HaloScriptExecute(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.haloscript_execute'
    bl_label = 'Run HaloScript'
    bl_description = 'Run the command or text in the selected tool'
    bl_options = {'INTERNAL'}

    from_field: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        try:
            session = _selected(context)
        except (OSError, ValueError):
            return False
        return (session.info().state == 'connected'
                and haloscript_custom.has_source(context)
                and not _busy(session.pid))

    def invoke(self, context, event):
        if self.from_field and (event.type not in {'RET', 'NUMPAD_ENTER'}
                                or event.value != 'PRESS' or event.is_repeat):
            return {'CANCELLED'}
        return self.execute(context)

    def execute(self, context):
        try:
            session = _selected(context)
            props = context.window_manager.nwo_haloscript
            self._looping = props.loop and session.protocol.game in remote_custom.LOOP_GAMES
            future = haloscript_custom.start(context, session, loop=self._looping)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return self._start(context, session, future)

    def _completed(self, context, result):
        if getattr(self, '_looping', False):
            return 'Loop started'
        return _HaloScriptOperation._completed(self, context, result)


class NWO_OT_HaloScriptStopLoop(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.haloscript_stop_loop'
    bl_label = 'Stop Loop'
    bl_description = 'Stop the running HaloScript loop, including one started from the game console'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        try:
            session = _selected(context)
        except (OSError, ValueError):
            return False
        return (session.protocol.game in remote_custom.LOOP_GAMES
                and session.info().state == 'connected' and not _busy(session.pid))

    def execute(self, context):
        try:
            session = _selected(context)
            future = session.submit(remote_custom.stop_command(session.protocol.game))
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return self._start(context, session, future)

    def _completed(self, context, result):
        return 'Loop stopped'


class NWO_OT_HaloScriptQuickAction(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.haloscript_quick_action'
    bl_label = 'HaloScript Quick Command'
    bl_description = 'Run a quick command in the selected tool'
    bl_options = {'INTERNAL'}

    action: bpy.props.EnumProperty(items=remote_quick.ACTION_ITEMS, options={'SKIP_SAVE'})
    use_panel_settings: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    focus_tagtest: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    slot: bpy.props.EnumProperty(name='Bookmark', items=(('1', 'Slot 1', ''), ('2', 'Slot 2', ''),
        ('3', 'Slot 3', '')), default='1', options={'SKIP_SAVE'})
    scenario: bpy.props.StringProperty(name='Scenario Tag', subtype='FILE_PATH', options={'SKIP_SAVE'},
        description='Scenario currently loaded in the selected tool; relative to the project tags folder')
    squad: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    destination: bpy.props.EnumProperty(name='Destination', items=haloscript_quick.destination_items,
        options={'SKIP_SAVE'})
    sound_class: bpy.props.EnumProperty(name='Channel Family', items=remote_quick.AUDIO_CHANNEL_CLASSES,
        default='ALL', options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        try:
            session = _selected(context)
        except (OSError, ValueError):
            return False
        return (session.protocol.game in remote_quick.SUPPORTED_GAMES and session.info().state == 'connected'
                and not _busy(session.pid))

    @classmethod
    def description(cls, context, properties):
        if properties.focus_tagtest:
            from ..game import mouse_capture
            try: supported = mouse_capture.focus_supported(_selected(context))
            except (OSError, ValueError): supported = False
            if not supported: return 'Relaunch TagTest through Foundry to enable mouse focus control'
            return 'Restore the player camera and give mouse and keyboard control to TagTest. Ctrl+M releases the mouse'
        return next((description for action, _, description in remote_quick.ACTION_ITEMS
                     if action == properties.action), cls.bl_description)

    def invoke(self, context, event):
        self._invoked_session = _selected(context)
        if self.use_panel_settings:
            return self.execute(context)
        if self.action in remote_quick.AUDIO_FILTER_ACTIONS:
            title = 'Show Channel Family' if self.action == 'AUDIO_FILTER_SHOW' else 'Hide Channel Family'
            return context.window_manager.invoke_props_dialog(self, width=340, title=title, confirm_text='Apply')
        if self.action.startswith('BOOKMARK_') or self.action == 'SWITCH':
            if self.action == 'SWITCH':
                self.scenario = haloscript_quick.default_scenario()
            return context.window_manager.invoke_props_dialog(self, width=420)
        return self.execute(context)

    def draw(self, context):
        if self.action == 'SWITCH':
            self.layout.prop(self, 'scenario')
            self.layout.prop(self, 'destination')
            if getattr(self, '_destination_error', ''):
                self.layout.label(text=self._destination_error[:80], icon='ERROR')
            self.layout.label(text='Use the scenario loaded in the selected tool')
        elif self.action in remote_quick.AUDIO_FILTER_ACTIONS:
            self.layout.prop(self, 'sound_class')
        else:
            self.layout.prop(self, 'slot')

    def execute(self, context):
        try:
            session = _selected(context)
            if self.action == 'SCRIPT_RECOMPILE' and session.protocol.game == 'reach':
                from ..game import sapien_editor
                if sapien_editor.supported(session):
                    return bpy.ops.nwo.sapien_scripts_compile('INVOKE_DEFAULT')
            if session.info().state != 'connected' or _busy(session.pid):
                raise RuntimeError('Wait for the tool connection and its current command')
            if getattr(self, '_invoked_session', session) is not session:
                raise RuntimeError('The selected tool changed; choose the command again')
            if self.action == 'RESTART' and session.protocol.game == 'reach':
                from . import game_view_launch
                if game_view_launch.reset_sapien_preview(context, session):
                    context.window_manager.nwo_haloscript.result = ''
                    self.report({'INFO'}, 'Sapien reset requested')
                    return {'FINISHED'}
            self._capture_session = session
            self._capture_connections = session.info().connections
            self._placement = None
            self._focus_request = None
            if self.focus_tagtest:
                if self.action != 'CAMERA_OFF': raise ValueError('Focus TagTest requires the player camera command')
                from ..game.mouse_capture import FocusRequest
                self._focus_request = FocusRequest(session)
                self._focus_scene = context.scene
            props = context.window_manager.nwo_haloscript.quick
            if self.action in {'COLLISION', 'PHYSICS'} and session.protocol.game != 'halo1':
                future = haloscript_model.start_debug(context, session, self.action)
            elif self.action == 'SCREENSHOT':
                if props.import_screenshot:
                    self._placement = haloscript_quick.capture_placement(context)
                future = remote_quick.screenshot(session)
            else:
                destination = ''
                squad = ''
                source = props.scenario if self.use_panel_settings else self.scenario
                if self.use_panel_settings and self.action in {'SWITCH', 'PREPARE_ZONE', 'LOAD_SCENARIO'}:
                    source = haloscript_quick.panel_scenario(props, session)
                elif not source.strip() and self.action in {'SWITCH', 'PREPARE_ZONE', 'LOAD_SCENARIO'}:
                    source = remote_quick.loaded_scenario(utils.get_tags_path(), session)
                if self.action in {'SWITCH', 'PREPARE_ZONE'}:
                    destination = props.destination if self.use_panel_settings else self.destination
                    choices = remote_quick.read_destinations(utils.get_tags_path(), source, session.protocol.game)
                    if destination not in {value for value, _ in choices}:
                        raise ValueError('Select a destination from the current scenario tag')
                elif self.action == 'LOAD_SCENARIO':
                    source = remote_quick.scenario_tag(utils.get_tags_path(), source)
                elif self.action in {'AI_SELECT', 'AI_SQUAD_ROUTE'}:
                    source = haloscript_quick.ai_scenario(props, session)
                    if self.scenario and remote_quick.scenario_tag(utils.get_tags_path(), self.scenario) != source:
                        raise ValueError('Load the selected scenario to show its squad route')
                    squad = self.squad or props.squad
                    if squad not in remote_quick.read_squads(utils.get_tags_path(), source, session.protocol.game):
                        raise ValueError('Select an AI squad from the currently loaded scenario')
                    if haloscript_quick.ai_scenario(props, session) != source:
                        raise ValueError('The loaded scenario changed; select the squad again')
                expression = remote_quick.command(session.protocol.game, self.action,
                    factor=(getattr(context.window_manager.nwo_haloscript.halo1, self.action.lower()[3:])
                            if self.action in remote_quick.halo1_debug.GAINS else
                            props.speed if self.action == 'SPEED' else props.gravity),
                    slot=self.slot, pid=session.pid, destination=destination,
                    scenario=source, difficulty=props.difficulty, players=props.coop_players, squad=squad,
                    insertion_point=props.insertion_point, sound_class=self.sound_class)
                if self.action in remote_quick.CAMERA_MODE_ACTIONS:
                    _release_camera_control(context, session.pid)
                timeout = 60.0 if self.action == 'SWITCH' else 30.0 if self.action in {'CORE_SAVE', 'CORE_LOAD'} else 12.0 if self.action == 'SAVE' else 5.0
                future = session.submit(expression, timeout=timeout)
                if self.action == 'SWITCH':
                    from . import game_view
                    game_view.expect_frame_pause(session, future, timeout=timeout)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return self._start(context, session, future)

    def _completed(self, context, result):
        if getattr(self, '_focus_request', None) is not None:
            if _selected(context) is not self._capture_session or context.scene != self._focus_scene:
                raise ValueError('The selected tool or scene changed; click Focus TagTest again')
            self._focus_request.focus()
            return 'TagTest has control; Ctrl+M releases the mouse'
        if self.action != 'SCREENSHOT':
            changes = remote_quick.action_changes(self.action)
            if changes:
                haloscript_toggle.state.record_changes(self._capture_session, self._capture_connections, changes)
            label = next(label for action, label, _ in remote_quick.ACTION_ITEMS if action == self.action)
            if self.action in remote_quick.QUERY_ACTIONS:
                value = result.value
                if self.action == 'DIFFICULTY_CURRENT' and type(value) is int and value in range(4):
                    value = remote_quick.DIFFICULTIES[value].title()
                elif isinstance(value, bool):
                    value = 'Yes' if value else 'No'
                return f'{label}: {value}'
            return 'Safe checkpoint requested' if self.action == 'SAVE' else f'{label}: completed'
        path = str(result)
        context.window_manager.nwo_haloscript.quick.screenshot_path = path
        if self._placement is not None:
            try:
                selected = _selected(context)
            except (OSError, ValueError):
                selected = None
            if (selected is not self._capture_session or context.scene != self._placement.scene
                    or selected.info().connections != self._capture_connections):
                return f'Screenshot saved; scene or connection changed, so import was skipped: {path}'
            try:
                haloscript_quick.import_screenshot(path, self._placement)
            except Exception as exc:
                raise RuntimeError(f'Screenshot saved at {path}; import failed: {exc}') from exc
            return f'Screenshot imported at the captured Blender view: {path}'
        return f'Screenshot saved: {path}'


class NWO_OT_HaloScriptCapture(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.haloscript_capture'
    bl_label = 'Animation Recording'
    bl_description = 'Start or stop animation capture on the character possessed by the player'
    bl_options = {'INTERNAL'}

    action: bpy.props.EnumProperty(items=(('START', 'Start Recording', ''), ('STOP', 'Stop Recording', ''),
                                        ('POSSESS', 'Possess AI', '')),
        options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        return {
            'START': 'Record the character the player controls to a JMM file. Overwrites a recording with the same name',
            'STOP': 'Finish the recording and import it if Import on Completion is enabled',
            'POSSESS': 'Give Player 0 control of an actor from the selected squad',
        }[properties.action]

    @classmethod
    def poll(cls, context):
        try:
            session = _selected(context)
        except (OSError, ValueError):
            return False
        return (session.protocol.game in haloscript_capture.animation_capture.GAMES
                and session.info().state == 'connected' and not _busy(session.pid))

    def execute(self, context):
        try:
            session = _selected(context)
            future = haloscript_capture.prepare(context, session, self)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return self._start(context, session, future)

    def _completed(self, context, result):
        return haloscript_capture.completed(context, self, result)


class NWO_OT_HaloScriptGraphicsAction(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.haloscript_graphics_action'
    bl_label = 'Lighting / Graphics'
    bl_description = 'Apply the chosen lighting or graphics setting in the selected tool'
    bl_options = {'INTERNAL'}

    action: bpy.props.StringProperty(options={'SKIP_SAVE'})
    key: bpy.props.StringProperty(options={'SKIP_SAVE'})
    enabled: bpy.props.BoolProperty(options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.action == 'SWITCH':
            option = haloscript_graphics.remote_graphics.SWITCHES.get(properties.key)
            if option is not None:
                return f"{'Enable' if properties.enabled else 'Disable'} {option.label.lower()} in the game"
        return {
            'READ': 'Copy the current game setting into the Value field',
            'APPLY': 'Send the Value field to the game for the selected adjustment',
            'VIEW': 'Switch the game to the selected rendering view',
            'VIEW_RESET': 'Restore the normal game rendering view',
        }.get(properties.action, cls.bl_description)

    @classmethod
    def poll(cls, context):
        try:
            session = _selected(context)
        except (OSError, ValueError):
            return False
        return session.info().state == 'connected' and not _busy(session.pid)

    def execute(self, context):
        try:
            session = _selected(context)
            future = haloscript_graphics.prepare(context, session, self)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return self._start(context, session, future)

    def _completed(self, context, result):
        return haloscript_graphics.completed(context, self, result)


class NWO_OT_HaloScriptObjectDebug(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.haloscript_object_debug'
    bl_label = 'Object Debug'
    bl_description = 'Apply object debug settings in the selected tool'
    bl_options = {'INTERNAL'}

    action: bpy.props.EnumProperty(items=object_debug.ACTION_ITEMS, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        try:
            session = _selected(context)
        except (OSError, ValueError):
            return False
        return (session.protocol.game in object_debug.GAMES and session.info().state == 'connected'
                and not _busy(session.pid) and (not haloscript_model.debug_only_dropped(context, session)
                or getattr(session, 'model_target', None) is not None))

    @classmethod
    def description(cls, context, properties):
        return next(item[2] for item in object_debug.ACTION_ITEMS if item[0] == properties.action)

    def execute(self, context):
        try:
            session = _selected(context)
            if session.info().state != 'connected' or _busy(session.pid):
                raise RuntimeError('Wait for the tool connection and its current command')
            future = haloscript_model.start_debug(context, session, self.action)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return self._start(context, session, future)


class NWO_OT_HaloScriptModelAction(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.haloscript_model_action'
    bl_label = 'Preview Model in Tool'
    bl_description = 'Execute model drop, appearance or damage commands in the selected tool'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=(('DROP', 'Drop Object', ''),
        ('VARIANT', 'Apply Variant', ''), ('PERMUTATIONS', 'Apply Permutations', ''),
        ('REGION_STATE', 'Set Region State', ''), ('MODEL_PROPERTY', 'Set Model Property', ''),
          ('DAMAGE', 'Apply Damage', ''), ('WAKE', 'Wake Physics', 'Wake the last dropped object')), options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        return {
            'DROP': 'Spawn the chosen object tag using the drop settings',
            'VARIANT': 'Apply the selected variant to the last dropped object',
            'PERMUTATIONS': 'Apply the checked region permutations to the last dropped object',
            'REGION_STATE': 'Set the selected region’s state on the last dropped object',
            'MODEL_PROPERTY': 'Change the selected model property on the last dropped object',
            'DAMAGE': 'Damage the selected parts of the last dropped object',
            'WAKE': 'Resume physics on the last dropped object',
        }[properties.action]

    def execute(self, context):
        try:
            session = _selected(context)
            if session.info().state != 'connected':
                raise ConnectionError('Wait for the selected tool to connect')
            if _busy(session.pid):
                raise RuntimeError('Wait for the current command to finish')
            self._marker_session = session
            self._marker_scene = context.scene
            future = haloscript_model.start(context, session, self.action)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return self._start(context, session, future)

    def _completed(self, context, result):
        if isinstance(result, haloscript_dropped.sync.AppearanceResult):
            try:
                updated = haloscript_dropped.refresh_appearance(context, self._marker_session, result)
            except Exception as exc:
                raise RuntimeError(f'{result.message} in game, but its linked Blender mesh could not be updated: {exc}') from exc
            return result.message + ('; linked Blender preview updated' if updated else '')
        if not isinstance(result, haloscript_dropped.sync.DropResult):
            return super()._completed(context, result)
        try:
            same_session = _selected(context) is self._marker_session
        except (OSError, ValueError):
            same_session = False
        if context.scene != self._marker_scene or not same_session:
            return result.message + '; marker import skipped because the scene or selected tool changed'
        try:
            marker = haloscript_dropped.create(context, self._marker_session, result)
        except Exception as exc:
            raise RuntimeError(f'{result.message}, but its Blender marker could not be created: {exc}') from exc
        return result.message + f'; linked Blender marker: {marker.name}'


class _GameAnimationOperation(_HaloScriptOperation):
    _action = 'PLAY'

    @classmethod
    def poll(cls, context):
        if not utils.poll_project(cls):
            return False
        from .animation.play_game_animation import animation_target, SPEED_GAMES
        try:
            session = _selected(context)
            if cls._action == 'SPEED' and session.protocol.game not in SPEED_GAMES:
                cls.poll_message_set('Custom animation speed is unavailable in this game')
                return False
            if session.info().state != 'connected' or _busy(session.pid):
                cls.poll_message_set('Wait for the tool connection and its current command')
                return False
            animation_target(utils.get_scene_props(), session, context)
        except (OSError, ValueError) as exc:
            cls.poll_message_set(str(exc))
            return False
        return True

    def execute(self, context):
        from .animation.play_game_animation import start_animation, stop_animation, set_animation_speed
        try:
            session = _selected(context)
            if session.info().state != 'connected' or _busy(session.pid):
                raise RuntimeError('Wait for the tool connection and its current command')
            action = {'PLAY': start_animation, 'STOP': stop_animation, 'SPEED': set_animation_speed}[self._action]
            future = action(context, session)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return self._start(context, session, future)


class NWO_OT_PlayGameAnimation(_GameAnimationOperation, bpy.types.Operator):
    bl_idname = 'nwo.play_game_animation'
    bl_label = 'Play Animation'
    bl_description = 'Play the selected animation in the connected tool without blocking Blender'
    bl_options = {'INTERNAL'}


class NWO_OT_StopGameAnimation(_GameAnimationOperation, bpy.types.Operator):
    bl_idname = 'nwo.stop_game_animation'
    bl_label = 'Stop Animation'
    bl_description = 'Stop the target unit’s custom animation, or return scenery and devices to idle'
    bl_options = {'INTERNAL'}
    _action = 'STOP'


class NWO_OT_SetGameAnimationSpeed(_GameAnimationOperation, bpy.types.Operator):
    bl_idname = 'nwo.set_game_animation_speed'
    bl_label = 'Apply Animation Speed'
    bl_description = 'Apply the speed scale to the target’s current custom animation without restarting it'
    bl_options = {'INTERNAL'}
    _action = 'SPEED'


class NWO_OT_HaloScriptDeviceAction(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.haloscript_device_action'
    bl_label = 'Device Command'
    bl_description = 'Run the selected device command without blocking Blender'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=haloscript_device.remote_device.ACTION_ITEMS, options={'SKIP_SAVE'})
    enabled: bpy.props.BoolProperty(options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        try:
            session = _selected(context)
        except (OSError, ValueError):
            return False
        return session.info().state == 'connected' and not _busy(session.pid)

    @classmethod
    def description(cls, context, properties):
        action = properties.action
        device = haloscript_device.remote_device
        if action in device.FLAG_ACTIONS:
            setting = device.COMMANDS[action].label.lower()
            return f"{'Enable' if properties.enabled else 'Disable'} the {setting} setting"
        return {
            'POWER_GET': 'Read the device’s current power',
            'POWER_SET': 'Set the device’s power to the entered value',
            'POSITION_GET': 'Read the device’s current position',
            'POSITION_SET': 'Move the device to the entered position using its transition time',
            'POSITION_IMMEDIATE': 'Move the device to the entered position instantly',
            'TRANSITION_TIME': 'Set how long the device takes to move between positions',
            'POSITION_TRACK': 'Set the animation track that drives the device position',
            'OVERLAY_TRACK': 'Set the device’s overlay animation track',
            'ANIMATE_POSITION': 'Animate the device to the entered position over the set duration',
            'ANIMATE_OVERLAY': 'Animate the overlay to the entered value over the set duration',
            'GROUP_GET': 'Read the current value of the named device group',
            'GROUP_SET': 'Change the named group’s value using the chosen device',
            'GROUP_IMMEDIATE': 'Set the named group’s value instantly',
        }.get(action, cls.bl_description)

    def execute(self, context):
        try:
            session = _selected(context)
            if session.info().state != 'connected' or _busy(session.pid):
                raise RuntimeError('Wait for the tool connection and its current command')
            props = context.window_manager.nwo_haloscript.device
            self._device_session = f'{session.pid}:{session.info().connections}'
            spec = haloscript_device.remote_device.COMMANDS[self.action]
            if 'group' in spec.parameters:
                self._device_name = props.group
            elif props.target == 'SELECTED':
                self._device_name = haloscript_device.selected_target(context, session).label
            elif props.target == 'DROPPED':
                target = haloscript_device.remote_device.dropped_target(session)
                self._device_name = Path(target.tag).name
            else:
                self._device_name = props.device_name
            future = haloscript_device.start(context, session, self.action, self.enabled)
            props.result = ''
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return self._start(context, session, future)

    def _completed(self, context, result):
        spec = haloscript_device.remote_device.COMMANDS[self.action]
        value = 'Completed' if result is None else str(result)
        if self.action in haloscript_device.remote_device.FLAG_ACTIONS:
            value = 'Enable requested' if self.enabled else 'Disable requested'
        text = f'{self._device_name} — {spec.label}: {value}'
        props = context.window_manager.nwo_haloscript.device
        props.result, props.result_session = text, self._device_session
        return text


class NWO_OT_HaloScriptBlendAction(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.haloscript_blend_action'
    bl_label = 'Animation Debug'
    bl_description = 'Apply or clear blend screen debugging without blocking Blender'
    bl_options = {'INTERNAL'}
    _actions = (('APPLY', 'Apply', 'Send the selected blend screen and inputs to the game'),
        ('CENTER', 'Center', 'Apply the selected screen with both inputs at zero'),
        ('CLEAR', 'Clear', 'Remove the blend override and turn off animation debugging'))
    action: bpy.props.EnumProperty(items=_actions, options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        return next(description for action, _, description in cls._actions if action == properties.action)

    @classmethod
    def poll(cls, context):
        try:
            session = _selected(context)
        except (OSError, ValueError):
            return False
        return (session.info().state == 'connected' and not _busy(session.pid)
                and session.protocol.game in haloscript_blend.object_blend.GAMES)

    def execute(self, context):
        try:
            session = _selected(context)
            if session.info().state != 'connected' or _busy(session.pid):
                raise RuntimeError('Wait for the tool connection and its current command')
            future = haloscript_blend.start(context, session, self.action)
            if self.action == 'CENTER':
                props = context.window_manager.nwo_haloscript.blend
                props.horizontal = props.vertical = 0
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return self._start(context, session, future)


class NWO_OT_HaloScriptCinematicAction(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.haloscript_cinematic_action'
    bl_label = 'Cinematic Control'
    bl_description = 'Control cinematic playback in the selected tool'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=(('PLAY', 'Play Cinematic', ''),
        ('CHECKED', 'Play Checked', ''), ('CURRENT_SCENE', 'Play Current Scene', ''),
        ('CURRENT_SHOT', 'Play Current Shot', ''), ('STOP', 'Stop', ''), ('PAUSE', 'Pause / Resume', ''),
        ('STEP', 'Step', ''), ('SHOW_SHOT', 'Show Current Shot', ''),
        ('REBUILD_LIGHTING', 'Rebuild Lighting', '')), options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        try:
            session = _selected(context)
        except (OSError, ValueError):
            return False
        game = session.protocol.game
        classic = (game in haloscript_cinematic.remote_cinematic.CLASSIC_GAMES
                   and utils.get_scene_props().asset_type == 'cinematic')
        return (session.info().state == 'connected' and not _busy(session.pid)
                and haloscript_cinematic.remote_cinematic.playback_available(session)
                and (classic or game in haloscript_cinematic.remote_cinematic.SUPPORTED_GAMES))

    @classmethod
    def description(cls, context, properties):
        return {
            'PLAY': 'Play the full cinematic in its loaded scenario',
            'CHECKED': 'Play checked scenes and shots in order. With no shots checked, play the entire checked scene',
            'CURRENT_SCENE': 'Play the active Blender cinematic scene in the game',
            'CURRENT_SHOT': 'Play the shot at the current Blender timeline position',
            'STOP': 'Stop playback and restore the game state saved before the preview',
            'PAUSE': 'Pause or resume playback. In older games this pauses the whole simulation',
            'STEP': 'Advance cinematic playback by one frame',
            'SHOW_SHOT': 'Show the current cinematic scene and shot in the game',
            'REBUILD_LIGHTING': 'Rebuild spherical-harmonic lighting for the cinematic',
        }[properties.action]

    def execute(self, context):
        try:
            session = _selected(context)
            if session.info().state != 'connected' or _busy(session.pid):
                raise RuntimeError('Wait for the tool connection and its current command')
            future = haloscript_cinematic.start(context, session, self.action)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return self._start(context, session, future)


class NWO_OT_MantiniAction(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.mantini_action'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Mantini Preview'
    bl_description = 'Control the Reach preview actor in the selected tool; Stop removes only that actor'
    bl_options = {'INTERNAL'}

    def _start(self, context, session, future):
        return haloscript_mantini.track(context, session, future)
    action: bpy.props.EnumProperty(items=(('CREATE', 'Create / Respawn', ''),
        ('PLAY', 'Play from Start', ''), ('MOVE', 'Move to Destination', ''),
        ('RETURN', 'Return to Start', ''), ('STOP', 'Stop / Remove', ''),
        ('RELEASE_FOLLOW', 'Release Following', 'Detach owned Mantini followers at their current positions'),
        ('CHASE', 'Chase Destination', 'Keep chasing the relative destination until stopped'),
        ('CANCEL_MOVEMENT', 'Stop Movement', 'Cancel movement and chasing; release continuous attachments'),
        ('STATUS', 'Check Status', '')), options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        try:
            session = haloscript_mantini._session(context)
        except (OSError, ValueError, RuntimeError):
            return False
        return not _busy(session.pid)

    def execute(self, context):
        try:
            session = _selected(context)
            if _busy(session.pid):
                raise RuntimeError('Wait for the current command to finish')
            future = haloscript_mantini.start(context, session, self.action)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return self._start(context, session, future)


class _CameraSyncOperation(_HaloScriptOperation):
    @classmethod
    def poll(cls, context):
        try:
            session = _selected(context)
        except (OSError, ValueError):
            return False
        return (context.window is not None and session.info().state == 'connected'
                and not _busy(session.pid) and not _camera_running(session.pid))

    def _prepare(self, context):
        session = _selected(context)
        if session.info().state != 'connected':
            raise ConnectionError('Wait for the selected tool to connect')
        if _busy(session.pid):
            raise RuntimeError('Wait for the current command to finish')
        if _camera_running(session.pid):
            raise RuntimeError('Stop the active camera sync before starting another camera transfer')
        self._target = context.window_manager.nwo_haloscript.camera_target
        if self._target in {'AUTO', 'VIEWPORT'}:
            camera_sync.viewport_region_3d(context)
        # Reads keep their original destination; continuous writes resolve the
        # active view on every sample so camera view and camera cuts stay live.
        self._resolved_target = camera_sync.resolve_camera_target(context, self._target)
        self._scene = context.scene
        self._camera = camera_sync.view_camera(context) if self._target == 'AUTO' else context.scene.camera
        self._window, self._area, self._space = context.window, context.area, context.space_data
        self._project = session.project_path
        self._session = session
        return session

    @contextmanager
    def _view_context(self, context):
        # An asynchronous operation belongs to the original editor and scene.
        if not any(w == self._window for w in context.window_manager.windows):
            raise RuntimeError('The camera sync window was closed; sync again')
        if not any(a == self._area for a in self._window.screen.areas):
            raise RuntimeError('The camera sync editor was closed; sync again')
        with context.temp_override(window=self._window, area=self._area):
            if (context.scene != self._scene or _project_path() is None
                    or reach_remote._project_key(_project_path()) != self._project):
                raise RuntimeError('The project or scene changed during camera sync; sync again')
            if self._target in {'AUTO', 'VIEWPORT'} and context.space_data != self._space:
                raise RuntimeError('The viewport changed during camera sync; sync again')
            if self._resolved_target == 'CAMERA' and not (self._target == 'AUTO' and getattr(self, '_continuous', False)):
                camera = camera_sync.view_camera(context) if self._target == 'AUTO' else context.scene.camera
                if camera != self._camera:
                    raise RuntimeError('The active scene camera changed during camera sync; sync again')
            yield context


class NWO_OT_CameraSyncFromGame(_CameraSyncOperation, bpy.types.Operator):
    bl_idname = 'nwo.camera_sync_from_game'
    bl_label = 'Game to Blender'
    bl_description = 'Copy the game camera to the chosen Blender view'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        try:
            session = self._prepare(context)
            future = remote_camera.read(session)
        except (OSError, ValueError, RuntimeError, camera_sync.CameraSyncError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return self._start(context, session, future)

    def _completed(self, context, result):
        with self._view_context(context):
            state = camera_sync.state_from_text(result)
            if self._resolved_target == 'VIEWPORT':
                camera_sync.apply_to_viewport(context, state)
            else:
                camera_sync.apply_to_scene_camera(context, state, camera=self._camera)
        return 'Blender viewport updated' if self._resolved_target == 'VIEWPORT' else 'Blender scene camera updated'


class NWO_OT_CameraSyncToGame(_CameraSyncOperation, bpy.types.Operator):
    bl_idname = 'nwo.camera_sync_to_game'
    bl_label = 'Blender to Game'
    bl_description = 'Copy the chosen Blender view to the game’s debug camera'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return _live_camera(context) is not None or super().poll(context)

    @classmethod
    def description(cls, context, properties):
        if _live_camera(context) is not None:
            return 'Stop sending Blender camera updates to the game'
        if context.window_manager.nwo_haloscript.camera_continuous:
            return 'Keep the game’s debug camera synced to the chosen Blender view'
        return cls.bl_description

    def _camera_text(self, context):
        if self._target == 'AUTO':
            state = camera_sync.active_view_camera_state(context)
        else:
            state = (camera_sync.viewport_camera_state(context) if self._target == 'VIEWPORT'
                     else camera_sync.scene_camera_state(context))
        return camera_sync.state_to_text(state)

    def execute(self, context):
        live = _live_camera(context)
        if live is not None:
            live.cancel(context)
            context.window_manager.nwo_haloscript.result = 'Continuous camera sync stopped'
            return {'FINISHED'}
        try:
            session = self._prepare(context)
            self._continuous = context.window_manager.nwo_haloscript.camera_continuous
            self._connections = session.info().connections
            self._last_text = self._camera_text(context)
            # Startup selects the debug camera and applies the initial pose in
            # order. Native stream packets can bypass pending script replies,
            # so wait for this request before sending any subsequent poses.
            self._starting = self._continuous
            future = remote_camera.write(session, self._last_text)
            self._next_update = time.monotonic() + CAMERA_SYNC_INTERVAL
        except (OSError, ValueError, RuntimeError, camera_sync.CameraSyncError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return self._start(context, session, future)

    def modal(self, context, event):
        if not self._continuous:
            return super().modal(context, event)
        # Stop clicks remove the timer immediately, but Blender may still
        # deliver a final event to this modal handler.
        if id(self) not in _running:
            return {'CANCELLED'}
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        props = context.window_manager.nwo_haloscript
        try:
            # bpy.types.Event exposes no timer identity. Other add-ons' timer
            # events also reach this handler; use elapsed time to cap updates.
            now = time.monotonic()
            if now < self._next_update:
                return {'PASS_THROUGH'}
            self._next_update = now + CAMERA_SYNC_INTERVAL
            with self._view_context(context):
                info = self._session.info()
                if (_selected(context) is not self._session or info.state != 'connected'
                        or info.connections != self._connections):
                    raise RuntimeError('Camera sync stopped because the tool or connection changed; start it again when ready')
                if self._starting:
                    if not self._future.done():
                        return {'PASS_THROUGH'}
                    if self._future.cancelled():
                        raise RuntimeError('Camera sync startup was cancelled')
                    self._future.result()
                    self._set_future(None)
                    self._starting = False
                if self._future is not None:
                    if self._future.done():
                        if not self._future.cancelled():
                            self._future.result()
                        self._set_future(None)
                # Sample without waiting for the previous send. The worker
                # replaces its single unsent pose, even during script requests.
                text = self._camera_text(context)
                if text != self._last_text:
                    self._set_future(remote_camera.write_continuous(self._session, text))
                    self._last_text = text
        except Exception as exc:
            self.cancel(context)
            props.result_session = self._pid
            props.result = str(exc)[:1024]
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'PASS_THROUGH'}

    def cancel(self, context):
        if self._future is not None:
            self._future.cancel()
        self._finish()

    def _completed(self, context, result):
        return 'Game camera command completed'


def _live_camera(context):
    return next((operation.operator for operation in _operations()
                 if operation.continuous and operation.window == context.window), None)


class NWO_OT_HaloScriptReconnect(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_reconnect'
    bl_label = 'Reconnect'
    bl_description = 'Reconnect to the running tool'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        try:
            _selected(context).reconnect()
        except (OSError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_HaloScriptDisconnect(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_disconnect'
    bl_label = 'Disconnect'
    bl_description = 'Stop the HaloScript connection and leave the tool open'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        try:
            _selected(context).disconnect()
        except (OSError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_HaloScriptCloseTool(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_close_tool'
    bl_label = 'Close Tool'
    bl_description = 'Close the selected Halo tool and stop its Live View'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        try:
            return _selected(context).info().state not in {'closed', 'exited', 'error'}
        except (OSError, ValueError):
            return False

    def execute(self, context):
        from . import game_view_launch

        try:
            game_view_launch.close_tool(_selected(context))
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_MT_HaloScriptConnection(bpy.types.Menu):
    bl_label = 'Connection'
    bl_description = 'Connection status, reconnect and disconnect'

    def draw(self, context):
        try:
            info = _selected(context).info()
        except (OSError, ValueError) as exc:
            self.layout.label(text=str(exc))
            return
        self.layout.label(text=info.state.replace('_', ' ').title(),
                          icon='LINKED' if info.state == 'connected' else 'UNLINKED')
        self.layout.separator()
        self.layout.operator('nwo.haloscript_reconnect', icon='FILE_REFRESH')
        self.layout.operator('nwo.haloscript_disconnect', icon='UNLINKED')


def draw_connection(layout, context):
    props = context.window_manager.nwo_haloscript
    box = layout.column(align=True)
    tool = box.row(align=True)
    tool.prop(props, 'session', text='')
    try:
        session = _selected(context)
    except (OSError, ValueError) as exc:
        if props.session.isdecimal():
            box.label(text=str(exc), icon='ERROR')
        session = None
    info = session.info() if session is not None else None
    tool.menu('NWO_MT_HaloScriptConnection', text='',
              icon='LINKED' if info is not None and info.state == 'connected' else 'UNLINKED')
    if info is not None:
        if info.state != 'connected':
            box.label(text=info.state.replace('_', ' ').title(), icon='INFO')
            if info.detail:
                box.label(text=info.detail[:85])


def draw(layout, context):
    props = context.window_manager.nwo_haloscript
    box = layout.column()
    try:
        session = _selected(context)
    except (OSError, ValueError):
        session = None
    info = session.info() if session is not None else None
    haloscript_custom.draw(box, context)
    game = session.protocol.game if session is not None else utils.get_game()
    loop_supported = game in remote_custom.LOOP_GAMES
    if loop_supported:
        box.prop(props, 'loop')
        if props.loop:
            box.prop(props, 'loop_time')
    box.separator(factor=.5)
    row = box.row()
    ready = info is not None and info.state == 'connected' and not _busy(session.pid)
    run = row.row(align=True)
    run.enabled = ready
    run.operator('nwo.haloscript_execute', text='Run', icon='PLAY').from_field = False
    if loop_supported:
        stop = row.row(align=True)
        stop.enabled = ready
        # Turning Loop off does not stop a loop already running in the game.
        stop.operator('nwo.haloscript_stop_loop', text='Stop Loop', icon='PAUSE')
    if session is not None and props.result and props.result_session == str(session.pid):
        box.separator(factor=.5)
        box.label(text=f'Result: {props.result[:100]}')


class NWO_OT_HaloScriptPanelSet(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_panel_set'
    bl_label = 'Switch HaloScript Panel'
    bl_options = {'INTERNAL'}

    panel: bpy.props.EnumProperty(items=_PANEL_ITEMS, options={'SKIP_SAVE'})
    multi: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    pin: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        description = next(item[2] for item in _PANEL_ITEMS if item[0] == properties.panel)
        return description + '\n\nShift+Click to select multiple\nCtrl+Click to pin'

    def execute(self, context):
        props = context.window_manager.nwo_haloscript
        active, pinned = set(props.active_panels), set(props.pinned_panels)
        if self.pin:
            if self.panel in pinned:
                pinned.remove(self.panel)
                active.discard(self.panel)
            else:
                pinned.add(self.panel)
                active.add(self.panel)
        elif self.multi and self.panel in active:
            active.remove(self.panel)
        else:
            active.add(self.panel)
        if not self.multi and not self.pin:
            active.intersection_update(pinned | {self.panel})
        props.active_panels, props.pinned_panels = active, pinned
        return {'FINISHED'}

    def invoke(self, context, event):
        self.multi, self.pin = event.shift, event.ctrl
        return self.execute(context)


class NWO_OT_HaloScriptPanelPin(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_panel_pin'
    bl_label = 'Pin/Unpin HaloScript Panel'
    bl_description = 'Keep this panel visible when selecting another panel'
    bl_options = {'INTERNAL'}

    panel: bpy.props.EnumProperty(items=_PANEL_ITEMS, options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.panel in context.window_manager.nwo_haloscript.pinned_panels:
            return 'Unpin this section'
        return cls.bl_description

    def execute(self, context):
        props = context.window_manager.nwo_haloscript
        props.pinned_panels = set(props.pinned_panels) ^ {self.panel}
        return {'FINISHED'}


class NWO_OT_HaloScriptPanelExpand(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_panel_expand'
    bl_label = 'Expand/Collapse HaloScript Panel'
    bl_options = {'INTERNAL'}

    panel: bpy.props.EnumProperty(items=_PANEL_ITEMS, options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.panel in context.window_manager.nwo_haloscript.collapsed_panels:
            return 'Expand this section'
        return 'Collapse this section'

    def execute(self, context):
        props = context.window_manager.nwo_haloscript
        props.collapsed_panels = set(props.collapsed_panels) ^ {self.panel}
        return {'FINISHED'}


class NWO_PT_HaloScript(bpy.types.Panel):
    bl_idname = 'NWO_PT_HaloScript'
    bl_label = 'Halo Bridge'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Halo Bridge'

    @classmethod
    def poll(cls, context):
        # Saved custom scripts can be prepared without launching a game tool.
        return _project_path() is not None

    def draw_header_preset(self, context):
        self.layout.operator('nwo.open_foundry_window', text='', icon='WINDOW', emboss=False).panel = 'HALO_BRIDGE'

    def draw(self, context):
        from . import game_view
        props = context.window_manager.nwo_haloscript
        game = utils.get_game()
        try:
            session = _selected(context)
        except (OSError, ValueError):
            session = None
        hidden = {'RECORDING'} if game == 'halo1' else set()
        if game_view.gameplay_preview(session):
            hidden.add('TRANSFORMS')
        if not haloscript_cinematic.remote_cinematic.playback_available(session):
            hidden.add('CINEMATIC')
        panel_items = tuple(item for item in _PANEL_ITEMS if item[0] not in hidden)
        show_names = not utils.get_prefs().sidebar_icons_only
        name_factor = sidebar.name_split_factor(context, (item[1] for item in panel_items))
        if context.region is not None and name_factor > .35:
            show_names = False
        row = (self.layout.split(factor=name_factor, align=True) if show_names
               else self.layout.row(align=True))
        navigation = row.column(align=True).box().column(align=True)
        navigation.scale_x = 1.0 if show_names else 1.2
        content = row.column(align=True)
        navigation.scale_y = 1.2
        active, pinned = props.active_panels, props.pinned_panels
        for identifier, name, _, _ in panel_items:
            navigation.operator('nwo.haloscript_panel_set', text=name if show_names else '',
                                **panel_icon(identifier),
                                emboss=identifier in active, depress=identifier in pinned).panel = identifier
        busy = session is not None and _busy(session.pid)
        game_view.draw_controls(content, context, session, busy)
        if session is not None:
            content.operator('nwo.haloscript_close_tool', icon='X')
        for identifier, name, _, _ in panel_items:
            if identifier not in active:
                continue
            box = content.box()
            header = box.row(align=True)
            collapsed = identifier in props.collapsed_panels
            header.operator('nwo.haloscript_panel_expand', text='',
                            icon='TRIA_RIGHT' if collapsed else 'TRIA_DOWN', emboss=False).panel = identifier
            header.label(text=name, **panel_icon(identifier))
            header.operator('nwo.haloscript_panel_pin', text='',
                            icon='PINNED' if identifier in pinned else 'UNPINNED', emboss=False).panel = identifier
            if not collapsed:
                _draw_panel_content(box, context, session, busy, identifier)
        if (('CONNECTION' not in active or 'CONNECTION' in props.collapsed_panels) and session is not None
                and props.result and props.result_session == str(session.pid)):
            content.box().label(text=props.result[:100])


def panel_icon(identifier):
    if identifier == 'DIAGNOSTICS':
        return {'icon': 'INFO'}
    return {'icon_value': get_icon_id(_PANEL_ICONS[identifier])}


def _draw_panel_content(layout, context, session, busy, panel):
    from . import game_view
    preview = game_view.gameplay_preview(session)
    if panel in {'GAMEPLAY','SCENARIO'}:
        from .scenario.ai import draw_reference
        draw_reference(layout,context)
    if panel=='OBJECTS' and hasattr(context.window_manager,'nwo_game_view_runtime_characters'):
        from . import game_view_runtime
        game_view_runtime.draw(layout,context,session)
    if (session is not None and session.protocol.game == 'halo1'
            and panel in {'OBJECTS', 'GAMEPLAY', 'DISPLAY', 'GRAPHICS', 'CHEATS'}):
        haloscript_halo1.draw(layout, context, session, busy, panel)
        return
    if panel == 'CONNECTION':
        draw(layout, context)
        layout.separator()
        haloscript_quick.draw(layout, context, session, busy)
    elif panel == 'OBJECTS':
        if not preview:
            from .scenario import object_authoring
            object_authoring.draw(layout, context)
            haloscript_model.draw(layout, context, session, busy)
            if haloscript_model.selected_object_type(context, session) in reach_model.DEVICE_TYPES:
                haloscript_device.draw(layout, context, session, busy)
        haloscript_model.draw_debug(layout, context, session, busy)
    elif panel == 'TRANSFORMS':
        haloscript_transform.draw(layout, context, session, busy)
    elif panel == 'CINEMATIC':
        haloscript_cinematic.draw(layout, context, session, busy)
    elif panel == 'RECORDING':
        haloscript_model.draw_animation(layout, context, session)
        haloscript_blend.draw(layout, context, session, busy)
        capture = layout.box()
        capture.label(text='Animation Capture')
        haloscript_capture.draw(capture, context, session, busy)
    elif panel == 'CAMERA':
        game_view.draw_camera_controls(layout, context, session)
        draw_camera_sync(layout, context)
        haloscript_quick.draw_camera(layout, context, session, busy)
    elif panel == 'SCENARIO':
        haloscript_quick.draw_scenario(layout, context, session, busy)
    elif panel == 'GAMEPLAY':
        haloscript_quick.draw_gameplay(layout, context, session, busy)
    elif panel == 'DISPLAY':
        haloscript_quick.draw_display(layout, context, session, busy)
    elif panel == 'GRAPHICS':
        haloscript_graphics.draw(layout, context, session, busy)
    elif panel == 'CHEATS':
        haloscript_quick.draw_cheats(layout, context, session, busy)
    elif panel == 'DIAGNOSTICS':
        from . import game_view_runtime
        draw_connection(layout, context)
        layout.separator()
        layout.menu('NWO_MT_scenario_build_logs', icon='TEXT')
        game_view.draw_status(layout)
        game_view.draw_authoring_status(layout, context)
        game_view.draw_performance(layout, context)
        if not preview:
            if context.window_manager.nwo_haloscript.transform.status:
                layout.label(text=context.window_manager.nwo_haloscript.transform.status)
            haloscript_transform.draw_sync_status(layout, context, session)
            game_view_runtime.draw_status(layout)


def draw_camera_sync(layout, context):
    props = context.window_manager.nwo_haloscript
    live = _live_camera(context)
    layout = layout.column(align=True)
    settings = layout.column(align=True)
    settings.enabled = live is None
    settings.prop(props, 'camera_target')
    settings.prop(props, 'camera_continuous')
    row = layout.row(align=True)
    row.operator('nwo.camera_sync_from_game', text='From Game', icon='IMPORT')
    row.operator('nwo.camera_sync_to_game',
                 text='Stop Sync' if live else 'Start Sync' if props.camera_continuous else 'To Game',
                 icon='PAUSE' if live else 'EXPORT')


def _redraw():
    global _had_sessions
    _active_operations()  # Also release timers if Blender removed a modal handler.
    from . import haloscript_blend_pad
    haloscript_blend_pad.active()  # Release graph resources if its editor/operator was removed.
    haloscript_transform.active()
    haloscript_toggle.sync(bpy.context)
    haloscript_quick.sync_live(bpy.context)
    active = bool(reach_remote.sessions())
    project = _project_path()
    if project and reach_remote.sessions(project):
        haloscript_model.sync(bpy.context)
        haloscript_cinematic.sync(bpy.context)
        props = bpy.context.window_manager.nwo_haloscript
        if ('RECORDING' in props.active_panels and 'RECORDING' not in props.collapsed_panels
                and props.blend.expanded):
            haloscript_blend.sync(bpy.context)
    # Redraw once after the last session ends so its sidebar tab disappears.
    if active or _had_sessions:
        for window in bpy.context.window_manager.windows:
            if window.screen:
                for area in window.screen.areas:
                    if area.type == 'VIEW_3D':
                        area.tag_redraw()
    _had_sessions = active
    return 0.5


_classes = (*haloscript_target.property_classes, *haloscript_halo1.property_classes, *haloscript_toggle.property_classes, *haloscript_model.property_classes, *haloscript_model.menu_classes, *haloscript_cinematic.property_classes,
            *haloscript_scripts.classes,
            *haloscript_device.property_classes, *haloscript_blend.property_classes,
            *haloscript_graphics.property_classes, *haloscript_transform.property_classes, *haloscript_capture.property_classes,
            *(haloscript_mantini.property_classes if MANTINI_ENABLED else ()),
            *haloscript_quick.property_classes, *haloscript_quick.menu_classes, *haloscript_quick.operator_classes,
            NWO_HaloScriptProperties, NWO_OT_HaloScriptExecute, NWO_OT_HaloScriptStopLoop,
            *haloscript_custom.operator_classes, *haloscript_custom.menu_classes,
            *haloscript_toggle.operator_classes, *haloscript_transform.operator_classes,
            *haloscript_dropped.operator_classes,
            NWO_OT_HaloScriptQuickAction, NWO_OT_Halo1ObjectAction,
            NWO_OT_HaloScriptGraphicsAction,
            NWO_OT_HaloScriptCapture, *haloscript_capture.operator_classes,
            NWO_OT_HaloScriptObjectDebug,
            NWO_OT_HaloScriptModelAction, *haloscript_model.operator_classes,
            NWO_OT_PlayGameAnimation, NWO_OT_StopGameAnimation, NWO_OT_SetGameAnimationSpeed,
            NWO_OT_HaloScriptDeviceAction,
            NWO_OT_HaloScriptBlendAction, *haloscript_blend.operator_classes,
            NWO_OT_HaloScriptCinematicAction, *haloscript_cinematic.operator_classes,
            *((NWO_OT_MantiniAction, *haloscript_mantini.operator_classes) if MANTINI_ENABLED else ()),
            NWO_OT_CameraSyncFromGame, NWO_OT_CameraSyncToGame,
            NWO_OT_HaloScriptReconnect, NWO_OT_HaloScriptDisconnect, NWO_OT_HaloScriptCloseTool,
            NWO_MT_HaloScriptConnection,
            NWO_OT_HaloScriptPanelSet, NWO_OT_HaloScriptPanelPin, NWO_OT_HaloScriptPanelExpand, NWO_PT_HaloScript,
            *(haloscript_mantini.panel_classes if MANTINI_ENABLED else ()))


def register():
    for cls in _classes:
        bpy.utils.register_class(cls)
    bpy.types.WindowManager.nwo_haloscript = bpy.props.PointerProperty(
        type=NWO_HaloScriptProperties, options={'SKIP_SAVE'})
    haloscript_target.register()
    # Blender restricts bpy.data while enabling add-ons. Populate per-window
    # toggle rows in _redraw -> sync, after registration has finished.
    if MANTINI_ENABLED:
        bpy.types.WindowManager.nwo_mantini = bpy.props.PointerProperty(
            type=haloscript_mantini.NWO_MantiniProperties, options={'SKIP_SAVE'})
        haloscript_mantini.register_runtime()
    bpy.app.timers.register(_redraw, first_interval=0.5, persistent=True)
    haloscript_dropped.register()
    haloscript_transform.register_runtime()


def unregister():
    global _had_sessions
    haloscript_dropped.unregister()
    haloscript_transform.unregister_runtime()
    if MANTINI_ENABLED:
        haloscript_mantini.unregister_runtime()
    if bpy.app.timers.is_registered(_redraw):
        bpy.app.timers.unregister(_redraw)
    for operation in tuple(_running.values()):
        operation.close(cancel=True)
    _running.clear()
    haloscript_toggle.clear()
    haloscript_target.unregister()
    reach_remote.shutdown()
    del bpy.types.WindowManager.nwo_haloscript
    if MANTINI_ENABLED:
        del bpy.types.WindowManager.nwo_mantini
    for cls in reversed(_classes):
        bpy.utils.unregister_class(cls)
    _enum_cache.clear()
    _project_selections.clear()
    haloscript_model.clear()
    haloscript_cinematic.clear()
    haloscript_quick.clear()
    haloscript_scripts.clear()
    haloscript_halo1._items.clear()
    haloscript_blend.clear()
    haloscript_custom.clear()
    haloscript_capture.recorder.clear()
    _had_sessions = False
