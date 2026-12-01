"""Mantini workspaces using the shared Foundry / HaloScript navigation style."""
from ..mantini import mantini_tasks, remote_mantini
from .. import sidebar, utils
from . import (haloscript_mantini as ui, haloscript_mantini_exchange,
               haloscript_mantini_live, haloscript_mantini_spatial, haloscript_performances)


def _link(layout, panel, text, icon='FORWARD'):
    layout.operator('nwo.mantini_panel_set', text=text, icon=icon).panel = panel


def _playback(layout, props, ready, *, animation=False):
    row = layout.row(align=True)
    row.prop(props, 'loop')
    row.prop(props, 'reset_position')
    if props.loop:
        if not animation: layout.prop(props, 'loop_start')
        layout.prop(props, 'repeat_count')
        layout.prop(props, 'respawn_each_pass')
    layout.prop(props, 'restart_on_death')
    task_set = ui._task_set(props)
    issues = mantini_tasks.task_issues(task_set, main_vehicle=props.vehicle) if not animation else ()
    if not animation and props.tasks:
        try: task_set.validate()
        except ValueError as exc: issues = (str(exc),) + issues
    row = layout.row()
    row.scale_y = 1.4
    row.enabled = ready and bool(props.character) and (bool(props.animation) if animation else bool(props.tasks) and not issues)
    row.operator('nwo.mantini_run', text='Play Animation' if animation else 'Run Tasks', icon='PLAY').source = 'ANIMATION' if animation else 'TASKS'
    if issues:
        ui._text(layout, f'{len(issues)} playback issues:')
        for issue in issues[:3]: ui._text(layout, issue)
        if len(issues) > 3: ui._text(layout, f'… and {len(issues) - 3} more. Select a task to inspect its parameters.')
        _link(layout, 'TASKS', 'Open Task Editor')


def _preview(layout, props, session, connected, ready, running):
    settings = layout.box()
    settings.enabled = not running
    for name in ('character', 'variant', 'weapon', 'vehicle'):
        if name == 'variant':
            settings.prop_search(props, name, props, 'variants')
        else:
            row = settings.row(align=True)
            row.prop(props, name)
            ui._tag_buttons(row, name)
    if props.vehicle:
        settings.prop(props, 'vehicle_variant')
    row = settings.row(align=True)
    row.prop(props, 'secondary_weapon')
    ui._tag_buttons(row, 'secondary_weapon')
    settings.prop(props, 'team')
    settings.prop(props, 'main_count')
    row = settings.row(align=True)
    row.prop(props, 'weapon_up')
    row.operator('nwo.mantini_refresh', text='', icon='FILE_REFRESH')
    setup = settings.row()
    setup.enabled = ready and bool(props.character.strip())
    setup.operator('nwo.mantini_action', text='Create / Respawn', icon='OUTLINER_OB_ARMATURE').action = 'CREATE'
    action = layout.box()
    action.enabled = not running
    action.prop(props, 'action')
    if props.action == 'ANIMATION':
        ui.animation_library(action, props)
    else:
        action.label(text=f'{props.task_name} · {len(props.tasks)} tasks')
        action.template_list('NWO_UL_MantiniTasks', 'simple', props, 'tasks', props, 'task_index', rows=4)
        row = action.row(align=True)
        _link(row, 'TASKS', 'Edit Tasks')
        _link(row, 'LIBRARY', 'Load a Preset', 'ASSET_MANAGER')
    _playback(action, props, ready, animation=props.action == 'ANIMATION')
    game = layout.box()
    game.label(text='Game')
    game.prop(props, 'speed', slider=True)
    buttons = game.column()
    buttons.enabled = connected and session.pid not in ui._pending
    row = buttons.row(align=True)
    row.operator('nwo.mantini_control', text='Apply Speed').action = 'SPEED'
    row.operator('nwo.mantini_control', text='', icon='PAUSE').action = 'PAUSE'
    row.operator('nwo.mantini_control', text='', icon='PLAY').action = 'RESUME'
    buttons.operator('nwo.mantini_action', text='Release Following').action = 'RELEASE_FOLLOW'
    buttons.operator('nwo.mantini_control', text='Stop Movement').action = 'STOP_MOVEMENT'
    camera = layout.box()
    camera.prop(props, 'camera')
    if props.live_camera_status: ui._text(camera, props.live_camera_status)
    row = camera.row()
    row.enabled = connected and session.pid not in ui._pending and props.camera != 'OTHER_CAMERA'
    row.operator('nwo.mantini_control', text='Apply Camera').action = 'CAMERA'


def _tasks(layout, props, ready, running):
    editor = layout.column()
    editor.enabled = not running
    _link(editor, 'LIBRARY', 'Browse Task Sets', 'ASSET_MANAGER')
    editor.prop(props, 'show_animation_library', icon='TRIA_DOWN' if props.show_animation_library else 'TRIA_RIGHT', emboss=False)
    if props.show_animation_library: ui.animation_library(editor.box(), props)
    ui._editor(editor, props)
    row = layout.row(align=True)
    _link(row, 'MAP', f'Points ({len(props.task_points)})', 'WORLD')
    _link(row, 'SQUADS', f'Squads ({len(props.squads)})', 'GROUP')
    playback = layout.box()
    playback.enabled = not running
    _playback(playback, props, ready)


def _playlist(layout, props, ready):
    playlist = layout.box()
    playlist.template_list('UI_UL_list', 'mantini_playlist', props, 'playlist', props, 'playlist_index', rows=4)
    row = playlist.row(align=True)
    row.operator('nwo.mantini_playlist', text='Add Saved Set').action = 'ADD'
    row.operator('nwo.mantini_playlist', text='', icon='REMOVE').action = 'DELETE'
    row.operator('nwo.mantini_playlist', text='', icon='TRIA_UP').action = 'UP'
    row.operator('nwo.mantini_playlist', text='', icon='TRIA_DOWN').action = 'DOWN'
    if 0 <= props.playlist_index < len(props.playlist):
        entry = props.playlist[props.playlist_index]
        playlist.prop(entry, 'path')
        playlist.prop(entry, 'repeat')
    row = playlist.row(align=True)
    row.operator('nwo.mantini_playlist', text='Load Playlist').action = 'LOAD'
    row.operator('nwo.mantini_playlist', text='Save Playlist').action = 'SAVE'
    playlist.prop(props, 'playlist_loop')
    row = playlist.row()
    row.enabled = ready
    row.operator('nwo.mantini_playlist', text='Run Playlist', icon='PLAY').action = 'RUN'


def _map(layout, context, props, session, connected, ready, running):
    haloscript_mantini_live.draw(layout, props, connected, section='MAP')
    maps = layout.box()
    row = maps.row(align=True)
    row.enabled = connected and session.pid not in ui._pending
    row.operator('nwo.mantini_load_map', text='Load Map')
    row.operator('nwo.mantini_control', text='Reset Map').action = 'RESET_MAP'
    maps.prop(props, 'show_map_setup', text='Start & Destination', icon='TRIA_DOWN' if props.show_map_setup else 'TRIA_RIGHT', emboss=False)
    if props.show_map_setup:
        config = maps.column()
        config.enabled = not running
        for name, title in (('origin', 'Start Point'), ('destination', 'Destination')):
            box = config.box()
            box.label(text=title)
            point = getattr(props, name)
            box.prop(point, 'from_camera')
            if not point.from_camera:
                ui._point_space(box, point, name.upper())
                row = box.row(align=True)
                row.prop(point, 'x'); row.prop(point, 'y'); row.prop(point, 'z')
                if point.space == 'WORLD': box.prop(point, 'use_xyz')
            row = box.row(align=True)
            row.prop(point, 'yaw'); row.prop(point, 'pitch'); row.prop(point, 'roll')
            row = box.row(align=True)
            haloscript_mantini_spatial.viewport_button(row, name.upper())
            haloscript_mantini_spatial.pick_button(row, name.upper())
        moves = maps.column()
        moves.enabled = ready
        moves.label(text='Movement (Experimental)')
        row = moves.row(align=True)
        row.operator('nwo.mantini_action', text='Move to Destination').action = 'MOVE'
        row.operator('nwo.mantini_action', text='Return to Start').action = 'RETURN'
        row = moves.row(align=True)
        row.enabled = props.destination.space != 'WORLD'
        row.operator('nwo.mantini_action', text='Chase Destination').action = 'CHASE'
    points = layout.column()
    points.enabled = not running
    ui._task_points(points, props)
    haloscript_mantini_spatial.draw(layout, context, ready)


def _debug(layout, props, session, connected, ready):
    haloscript_mantini_live.draw(layout, props, connected, section='DEBUG')
    debug = layout.box()
    debug.prop(props, 'debug_objects')
    objects = debug.column()
    objects.enabled = props.debug_objects
    for key in ('animation', 'names', 'vectors', 'bounds', 'physics', 'collision', 'player_only'):
        objects.prop(props, 'debug_' + key)
    for key in ('nodes', 'markers'):
        debug.prop(props, 'debug_' + key)
    debug.prop(props, 'debug_map_info')
    debug.prop(props, 'debug_character_only')
    debug.prop(props, 'motion_blur')
    row = debug.row()
    row.enabled = connected and session.pid not in ui._pending
    row.operator('nwo.mantini_control', text='Apply Debug Settings').action = 'DEBUG'
    animation = layout.box()
    animation.label(text='Animation / Blend Debug')
    animation.prop(props, 'animation_debug_enabled')
    animation.prop(props, 'animation_debug_view')
    animation.prop_search(props, 'blend_screen', props, 'blend_screens')
    animation.prop(props, 'blend_horizontal', slider=True)
    animation.prop(props, 'blend_vertical', slider=True)
    row = animation.row()
    row.enabled = connected and session.pid not in ui._pending
    row.operator('nwo.mantini_control', text='Apply Animation Debug').action = 'ANIMATION_DEBUG'
    row = animation.row()
    row.enabled = ready and bool(props.blend_screen)
    row.operator('nwo.mantini_blend_pad', text='Blend Pad', icon='ORIENTATION_VIEW')


def draw(layout, context, session, busy):
    props = ui._props(context)
    project = utils.get_project()
    runtime_supported = bool(project and project.game in remote_mantini.SUPPORTED_GAMES)
    tool_connected = (session is not None and project is not None
                      and session.protocol.game == project.game and session.info().state == 'connected')
    connected = tool_connected and runtime_supported
    running = connected and session.pid in ui._jobs
    ready = connected and not busy
    header = layout.row(align=True)
    header.prop(context.window_manager.nwo_haloscript, 'session', text='Tool')
    header.operator('nwo.haloscript_reconnect', text='', icon='FILE_REFRESH')
    transport = layout.row(align=True)
    transport.enabled = connected and session.pid not in ui._pending
    transport.operator('nwo.mantini_control', text='', icon='PAUSE').action = 'PAUSE'
    transport.operator('nwo.mantini_control', text='', icon='PLAY').action = 'RESUME'
    transport.operator('nwo.mantini_stop', text='Stop / Remove', icon='CANCEL')
    show_names = not utils.get_prefs().sidebar_icons_only
    if show_names:
        row = layout.split(factor=sidebar.name_split_factor(context, (item[1] for item in ui._PANEL_ITEMS)), align=True)
    else:
        row = layout.row(align=True)
    navigation = row.column(align=True).box()
    content = row.column(align=True).box()
    for identifier, name, _, icon, _ in ui._PANEL_ITEMS:
        active = props.active_panel == identifier
        button = navigation.row(align=True)
        button.scale_x = 1.0 if show_names else 1.2
        button.scale_y = 1.2
        button.operator('nwo.mantini_panel_set', text=name if show_names else '', icon=icon,
                        emboss=active, depress=active).panel = identifier
        if active: content.label(text=name, icon=icon)
    match props.active_panel:
        case 'PREVIEW':
            _preview(content, props, session, connected, ready, running)
        case 'TASKS':
            _tasks(content, props, ready, running)
        case 'SQUADS':
            body = content.column()
            body.enabled = not running
            ui._squads(body, props)
            if 0 <= props.squad_index < len(props.squads):
                controls = content.column(align=True)
                controls.enabled = ready
                row = controls.row(align=True)
                row.operator('nwo.mantini_squad_action', text='Test Squad', icon='PLAY').action = 'TEST'
                row.operator('nwo.mantini_squad_action', text='Check Squad', icon='INFO').action = 'STATUS'
                row = content.row()
                row.enabled = not busy
                row.operator('nwo.mantini_squad_action', text='Add Task for Squad', icon='ADD').action = 'TASK'
            _link(content, 'PREVIEW', 'Configure User Squad', 'OUTLINER_OB_ARMATURE')
        case 'MAP':
            _map(content, context, props, session, connected, ready, running)
        case 'PERFORMANCES':
            haloscript_performances.draw(content, context, connected)
        case 'LIBRARY':
            body = content.column()
            body.enabled = not running
            presets = body.box()
            presets.label(text='Task Sets', icon='ACTION')
            ui._presets(presets, props)
            _link(presets, 'TASKS', 'Edit Current Task Set')
            body.prop(props, 'show_playlist', icon='TRIA_DOWN' if props.show_playlist else 'TRIA_RIGHT', emboss=False)
            if props.show_playlist: _playlist(body, props, ready)
            body.label(text='Bonobo Library / XML', icon='ASSET_MANAGER')
            haloscript_mantini_exchange.draw(body, context, busy, expanded=True)
        case 'DEBUG':
            _debug(content, props, session, connected, ready)
    status = layout.box()
    state = ('Running Tasks' if running else 'Ready' if connected else
             'Connected (Editor Only)' if tool_connected else 'Not Connected')
    status.label(text='Tool Status: ' + state,
                 icon='TIME' if running else 'CHECKMARK' if tool_connected else 'UNLINKED')
    if not runtime_supported:
        ui._text(status, 'Editor available. Live preview currently requires Reach.')
    elif not connected:
        ui._text(status, 'Launch Tag Test with HaloScript Connection enabled, then select it above.')
    elif props.result_session == str(session.pid) and props.result:
        ui._text(status, props.result)
    row = status.row()
    row.enabled = ready
    row.operator('nwo.mantini_action', text='Check Actor', icon='INFO').action = 'STATUS'
