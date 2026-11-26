"""Checkboxes initialized once, with explicit writes and user-requested re-sync."""
import bpy

from ..game import object_debug, remote_graphics, remote_quick, remote_toggle

state = remote_toggle.LiveState()
COMPLETION_INTERVAL = 1 / 60


def _haloscript():
    from . import haloscript
    return haloscript


def _get(self):
    return state.checked(self.name, self.token)


def _submit(context, key, enabled, token, target_pid=None):
    hs = _haloscript()
    props = context.window_manager.nwo_haloscript
    session = hs._selected(context)
    state.bind(session)
    if target_pid is not None and target_pid != session.pid:
        raise RuntimeError('The selected tool changed; click the setting again')
    if (not state.known(key, token) or state.write is not None or state.reading
            or hs._busy(session.pid)):
        raise RuntimeError('Wait for the current game state and tool connection')
    group, action = key.split(':', 1)
    if group == 'OBJECT':
        from .haloscript_model import debug_only_dropped
        future = object_debug.start(session, action, only_dropped=debug_only_dropped(context, session), enabled=enabled)
    elif group == 'GRAPHICS':
        future = session.submit(remote_graphics.toggle_command(session.protocol.game, action, enabled))
    else:
        future = session.submit(remote_quick.command(session.protocol.game, action, enabled=enabled))
    state.set_pending(future, key, enabled)
    props.result = 'Updating game setting…'
    props.result_session = str(session.pid)
    _watch_pending()


def _set(self, enabled):
    # Retain the Python property API; panel controls use click-only operators.
    try:
        _submit(bpy.context, self.name, enabled, self.token)
    except Exception as exc:
        bpy.context.window_manager.nwo_haloscript.result = str(exc)[:1024]


def _redraw_controls():
    for window in bpy.context.window_manager.windows:
        if window.screen:
            for area in window.screen.areas:
                if area.type == 'VIEW_3D':
                    for region in area.regions:
                        if region.type == 'UI':
                            region.tag_redraw()


def _pending_update():
    # UI-only completion checks: no repeated game reads or tag metadata scans.
    sync(bpy.context)
    _redraw_controls()
    return COMPLETION_INTERVAL if state.write is not None or state.reading else None


def _watch_pending():
    if not bpy.app.timers.is_registered(_pending_update):
        bpy.app.timers.register(_pending_update, first_interval=COMPLETION_INTERVAL)


def clear():
    if bpy.app.timers.is_registered(_pending_update):
        bpy.app.timers.unregister(_pending_update)
    state.clear()


class NWO_HaloScriptToggleValue(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(options={'SKIP_SAVE'})
    token: bpy.props.IntProperty(options={'SKIP_SAVE'})
    enabled: bpy.props.BoolProperty(get=_get, set=_set, options={'SKIP_SAVE'},
        description='Initialized from the game once; click to set it, or use Force Re-sync after console changes')


def initialize(wm):
    rows = wm.nwo_haloscript.toggles
    keys = ['QUICK:' + action for action, _, _ in remote_quick.ACTION_ITEMS
            if any(remote_quick.toggle_read(game, action) for game in remote_quick.SUPPORTED_GAMES)]
    keys += ['OBJECT:' + action for action in object_debug.OPTIONS]
    keys += ['GRAPHICS:' + key for key in remote_graphics.TOGGLES]
    for key in keys:
        if rows.get(key) is None:
            rows.add().name = key


def draw(layout, context, key, label, session=None):
    hs = _haloscript()
    if session is None:
        try:
            session = hs._selected(context)
        except (OSError, ValueError):
            pass
    state.request_initial(session)
    token = state.token
    row = layout.row(align=True)
    row.alignment = 'LEFT'
    known = state.known(key, token)
    row.enabled = known and state.write is None and not state.reading and session is not None and not hs._busy(session.pid)
    if key.startswith('OBJECT:') and session is not None:
        from .haloscript_model import debug_only_dropped
        if debug_only_dropped(context, session) and getattr(session, 'model_target', None) is None:
            row.enabled = False
    checked = state.checked(key, token)
    # Property checkboxes support Blender's drag-to-edit gesture. Operator
    # buttons keep the checkbox appearance but require a separate activation.
    row.operator_context = 'INVOKE_DEFAULT'
    operator = row.operator('nwo.haloscript_toggle', text=label,
                            icon='CHECKBOX_HLT' if checked else 'CHECKBOX_DEHLT', emboss=False)
    operator.key, operator.enabled = key, not checked
    operator.snapshot_token = token
    operator.target_pid = session.pid if session is not None else 0


def sync(context):
    hs = _haloscript()
    props = context.window_manager.nwo_haloscript
    if not props.toggles:
        initialize(context.window_manager)
    try:
        session = hs._selected(context)
    except (OSError, ValueError):
        session = None
    was_writing = state.write is not None
    write_token = state.token
    error = state.tick(session, busy=session is not None and hs._busy(session.pid))
    for item in props.toggles:
        if item.token != state.token:
            item.token = state.token
    if error:
        props.result = error[:1024]
    elif (was_writing and state.write is None and session is not None
          and session is state.session and write_token == state.token):
        props.result = 'Game setting updated'
    sync_result = state.take_sync_result()
    if sync_result:
        props.result = sync_result[:1024]
        props.result_session = str(session.pid)
    if state.write is not None or state.reading:
        _watch_pending()


class NWO_OT_HaloScriptToggle(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_toggle'
    bl_label = 'Set HaloScript Option'
    bl_description = 'Change a setting in the selected game'
    bl_options = {'INTERNAL'}

    key: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    enabled: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    snapshot_token: bpy.props.IntProperty(default=-1, options={'HIDDEN', 'SKIP_SAVE'})
    target_pid: bpy.props.IntProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        group, _, action = properties.key.partition(':')
        enable = 'Enable' if properties.enabled else 'Disable'
        if group == 'QUICK' and action == 'CHEAT_BUMP_POSSESSION':
            description = ('Walk into a character to take control' if properties.enabled
                           else 'Disable bump possession')
        elif group == 'QUICK' and (command := remote_quick.COMMANDS.get(action)) is not None:
            description = f'{enable} {command.label.removeprefix("Toggle ").lower()}'
        elif group == 'OBJECT' and (option := object_debug.OPTIONS.get(action)) is not None:
            description = f"{'Show' if properties.enabled else 'Hide'} {option.label.lower()} in the game"
        elif group == 'GRAPHICS' and (option := remote_graphics.TOGGLES.get(action)) is not None:
            description = f'{enable} {option.label.lower()} in the game'
        else:
            description = cls.bl_description
        if not properties.target_pid:
            return f'{description}\nSelect a running tool to use this setting'
        if not state.known(properties.key, properties.snapshot_token):
            hint = 'Game value unavailable. Try Re-sync' if state.error else 'Waiting for the game value'
            return f'{description}\n{hint}'
        return description

    def invoke(self, context, event):
        if event.type in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'} or getattr(event, 'is_repeat', False):
            return {'CANCELLED'}
        return self.execute(context)

    def execute(self, context):
        try:
            _submit(context, self.key, self.enabled, self.snapshot_token, self.target_pid)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class NWO_OT_HaloScriptResyncToggles(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_resync_toggles'
    bl_label = 'Re-sync Game Settings'
    bl_description = 'Refresh the toggle values from the game after changes in the console'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        hs = _haloscript()
        try:
            session = hs._selected(context)
        except (OSError, ValueError):
            return False
        state.bind(session)
        return (session.info().state == 'connected' and not hs._busy(session.pid)
                and not state.reading and state.write is None)

    def execute(self, context):
        hs = _haloscript()
        try:
            session = hs._selected(context)
            if session.info().state != 'connected' or hs._busy(session.pid):
                raise RuntimeError('Wait for the tool connection and its current command')
            state.resync(session)
            props = context.window_manager.nwo_haloscript
            props.result = 'Reading toggle states…'
            props.result_session = str(session.pid)
            return {'FINISHED'}
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


property_classes = (NWO_HaloScriptToggleValue,)
operator_classes = (NWO_OT_HaloScriptToggle, NWO_OT_HaloScriptResyncToggles)
