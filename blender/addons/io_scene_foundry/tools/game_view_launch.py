"""Launch one scenario, wait for rendered frames, then hand it to Game View."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import time

import bpy
from .. import features, utils
from ..game import reach_remote,remote_quick,game_view_depth,game_view_geometry
from .game_launcher_options import COOP_PLAYER_LIMITS, EVENT_FILTER_GAMES, coop_players_command
from .game_view_loading import LoadingScreen

_pending=None
_owners = {}
_sapien_recovery = None


@dataclass(frozen=True)
class SapienRecovery:
    window: bpy.types.Window
    scene_uid: int
    project: str
    scenario: Path
    area: bpy.types.Area


def clear_recovery():
    global _sapien_recovery
    _sapien_recovery = None


def remember_sapien(view, filepath=None):
    global _sapien_recovery
    controller = getattr(view, 'sapien_sync', None)
    if not (features.REACH_SAPIEN_LIVE_VIEW and controller and getattr(view.session, 'live_view', False)
            and owns_scene(view.window, view.scene_uid)):
        return
    scenario = Path(filepath) if filepath is not None else controller.root / controller.source
    _sapien_recovery = SapienRecovery(view.window, view.scene_uid, view.session.project_path,
                                      scenario.resolve(), view.area)
    if not bpy.app.timers.is_registered(check_hosts):
        bpy.app.timers.register(check_hosts, first_interval=.25)
    return _sapien_recovery


def recovery_for(context):
    request = _sapien_recovery
    if not features.REACH_SAPIEN_LIVE_VIEW or request is None:
        return None
    if not owns_scene(request.window, request.scene_uid):
        clear_recovery()
        return None
    if context.window != request.window or context.scene.session_uid != request.scene_uid:
        return None
    project = utils.get_project()
    if project and project.game == 'reach' and reach_remote._project_key(project.project_path) == request.project:
        return request


class Settings:
    enable_haloscript=True
    run_in_background=True
    start_mouse_unlocked=True
    use_play=False
    game_default='custom'
    def __init__(self,source,*,gameplay_preview):
        self.source=source
        self.run_game_scripts=gameplay_preview and source.run_game_scripts
    def __getattr__(self,name):return getattr(self.source,name)


def cancel_pending(*, close_host=False):
    return _pending.finish(close_host=close_host) if _pending is not None else ''


def remember_host(session, window, scene):
    if not getattr(session, 'live_view', False):
        return
    _owners[session.pid] = session, window, scene.session_uid
    if not bpy.app.timers.is_registered(check_hosts):
        bpy.app.timers.register(check_hosts, first_interval=.25)


def owns_scene(window, scene_uid):
    try:
        return window in tuple(bpy.context.window_manager.windows) and window.scene.session_uid == scene_uid
    except ReferenceError:
        return False


def check_hosts():
    """A stopped viewport can still have a hidden preview ready to resume."""
    from . import game_view
    request = _sapien_recovery
    if request is not None and not owns_scene(request.window, request.scene_uid):
        clear_recovery()
    for session, window, scene_uid in tuple(_owners.values()):
        state = session.info().state
        if (state in {'exited', 'closed', 'error'} and game_view._live is not None
                and game_view._live.session is session and owns_scene(window, scene_uid)):
            game_view.host_ended(game_view._live)
            continue
        if state == 'exited':
            _owners.pop(session.pid, None)
            continue
        if not owns_scene(window, scene_uid):
            reason = 'the window or scene changed'
        elif state in {'closed', 'error'}:
            reason = 'the engine connection ended'
        else:
            continue
        message = f'Live Game View stopped: {reason}'
        if _pending is not None and _pending.session is session:
            notice = cancel_pending(close_host=True)
        elif game_view._live is not None and game_view._live.session is session:
            game_view.stop(message, close_host=True)
            continue
        else:
            notice = release_host(session)
        game_view._status = f'{message} • {notice}' if notice else message
    return .25 if _owners or _sapien_recovery is not None else None


def release_hosts():
    """Retire previews left behind by a manual Stop or by saving Blender."""
    return [notice for session, _, _ in tuple(_owners.values()) if (notice := release_host(session))]


def _stop_host_sync(session):
    from . import game_view_runtime, haloscript_transform
    tracker = game_view_runtime._tracker
    if tracker is not None and tracker.session is session:
        game_view_runtime.stop()
    sync = haloscript_transform.active()
    if sync is not None and sync.stream.session is session:
        haloscript_transform.close()


def release_host(session):
    if session is None or not getattr(session, 'live_view', False):
        return ''
    _owners.pop(session.pid, None)
    _stop_host_sync(session)
    try:
        close_owned_host(session)
    except (OSError, ValueError, RuntimeError) as exc:
        # A revealed editor can contain its own changes. Restore its window if
        # necessary and release the bridge when forced shutdown is unsafe.
        process = session.process
        guard = getattr(process, '_game_view_visibility', None)
        if guard is not None:
            guard.close()
        notice = f'Engine detached • {exc}'
        try:
            process.release_parent_lifetime()
        except OSError as error:
            notice += f' • Could not release the engine from Blender’s lifetime: {error}'
        session.live_view = False
        session.close()
        return notice
    return ''


def _can_discard_host(session):
    guard = getattr(session.process, '_game_view_visibility', None)
    return (getattr(session, 'live_view', False) and guard is not None
            and not guard.closed and guard.requested_hidden and not guard.has_been_revealed)


def close_tool(session):
    from . import game_view
    from ..game.game_view_window import request_tool_close

    if _can_discard_host(session):
        if _pending is not None and _pending.session is session:
            _pending.finish(transfer=True)
        if game_view._live is not None and game_view._live.session is session:
            game_view.stop()
        _stop_host_sync(session)
        close_owned_host(session)
        game_view._status = 'Live View tool closed'
    else:
        guard = getattr(session.process, '_game_view_visibility', None)
        if guard is not None and not guard.closed and guard.requested_hidden:
            # A native close can open a save prompt in a previously revealed editor.
            guard.set_hidden(False)
        request_tool_close(session.pid)


def _replaceable_host_handle(session):
    if not getattr(session, 'live_view', False):
        raise ValueError('Only a Live View host launched by Foundry can be replaced')
    process = session.process
    process_handle = process.h
    if not process_handle and session.info().state != 'exited':
        # The bridge worker releases its process handle and visibility guard
        # even if the editor is still running. Let that editor run on its own.
        raise ValueError('The engine connection has already closed')
    if process_handle and process.poll() is None and not _can_discard_host(session):
        raise ValueError('The revealed Live View host may contain editor changes. Close it from its own window.')
    return process_handle


def close_owned_host(session):
    """Discard a Live View preview before replacing it; never save stale tags."""
    process_handle = _replaceable_host_handle(session)
    process = session.process
    if process_handle:
        # The session worker closes its handle when the child exits. Keep an
        # independent handle alive until the single-instance mutex is released.
        api = process.api
        current = api.GetCurrentProcess()
        handle = api.DuplicateHandle(current, process_handle, current, 0, False, 2)
        try:
            if api.WaitForSingleObject(handle, 0) == 258:
                api.TerminateProcess(handle, 0)
            if api.WaitForSingleObject(handle, 3000) != 0:
                raise TimeoutError('The previous Live View host has not finished closing')
        finally:
            api.CloseHandle(handle)
    session.close()
    _owners.pop(session.pid, None)


def restart_sapien(context, view, filepath):
    from . import game_view, haloscript, haloscript_scripts
    if not features.REACH_SAPIEN_LIVE_VIEW:
        raise ValueError('Reach Sapien Live View is temporarily disabled.')
    if game_view._live is not view or not game_view.sapien_session(view.session):
        raise ValueError('The Sapien Live View changed before reload')
    if haloscript._busy(view.session.pid):
        raise ValueError('Wait for the current editor command before reloading')
    if _pending is not None or haloscript_scripts._job is not None:
        raise ValueError('Finish the current launch or script compilation before reloading')
    project = utils.get_project()
    if project is None or project.game != 'reach' or reach_remote._project_key(project.project_path) != view.session.project_path:
        raise ValueError('Select the Reach project used by this Sapien session before reloading')
    remote_quick.scenario_tag(utils.get_tags_path(), str(filepath))
    window, area, region, session = view.window, view.area, view.region, view.session
    _replaceable_host_handle(session)
    remember_sapien(view, filepath)
    game_view.stop('Reloading Sapien…')
    close_owned_host(session)
    with context.temp_override(window=window, area=area, region=region):
        result = bpy.ops.nwo.game_view_launch(filepath=str(filepath), host='SAPIEN', reload_scene=True)
    if result != {'RUNNING_MODAL'}:
        raise RuntimeError('Sapien Live View could not restart')
    return _pending.session


def reset_sapien_preview(context, session):
    """Reset an owned, hidden authoring preview and reattach its Blender drafts."""
    from . import game_view, haloscript_scripts

    view = game_view._live
    controller = getattr(view, 'sapien_sync', None)
    if (not controller or controller.closed or view.session is not session or view.window != context.window
            or view.scene != context.scene or view.suspended or not view.editing_scenario()
            or not _can_discard_host(session)):
        return False
    from ..game.scenario_sync_state import model_context

    if model_context(session) != view.map:
        return False
    path = controller.root / controller.source
    if haloscript_scripts.has_unsaved_live_output(context, path, session):
        return False
    restart_sapien(context, view, path)
    return True


def resume_sapien(context, request):
    from .scenario import workspaces

    remote_quick.scenario_tag(utils.get_tags_path(), str(request.scenario))
    screen = request.window.screen
    area = request.area
    try:
        present = area in screen.areas[:] and area.type == 'VIEW_3D'
    except ReferenceError:
        present = False
    if not present:
        area = workspaces.main_view(screen)
    if area is None or not (region := next((r for r in area.regions if r.type == 'WINDOW'), None)):
        raise ValueError('Open a 3D Viewport in the scenario scene before resuming Sapien.')
    with context.temp_override(window=request.window, area=area, region=region):
        result = bpy.ops.nwo.game_view_launch(filepath=str(request.scenario), host='SAPIEN', reload_scene=True)
    if result != {'RUNNING_MODAL'}:
        raise RuntimeError('Sapien Live View could not resume.')
    return _pending.session


def sapien_needs_reload(view):
    controller = getattr(view, 'sapien_sync', None)
    return bool(features.REACH_SAPIEN_LIVE_VIEW and controller and not controller.closed
                and (controller.failed or view.session.info().state in {'disconnected', 'reconnecting'}))


def bar_scenario(*, browse=False):
    """Resolve the bar's asset or last launched scenario inside this project's tags."""
    from . import halo_launcher
    mode = utils.get_launcher_props().game_default
    if browse and mode in {'default', 'main_menu'}:
        return None
    root = Path(utils.get_tags_path())
    asset = None
    if mode == 'asset':
        scene = utils.get_scene_props()
        if scene.is_valid_asset:
            if scene.asset_type == 'scenario':
                asset = halo_launcher.get_tag_if_exists(scene.asset_directory, scene.asset_name, 'scenario')
            elif scene.asset_type == 'cinematic' and scene.cinematic_scenario:
                asset = root / utils.relative_path(scene.cinematic_scenario)
    last = halo_launcher.last_scenario_path(root, utils.get_project().last_scenario)
    # Clicking Asset should browse when the scene cannot supply a scenario.
    # Direct execution can still use the remembered map without a picker.
    candidates = (asset,) if browse and mode == 'asset' else (asset, last)
    for path in candidates:
        if path:
            try:
                return root / remote_quick.scenario_tag(root, str(path))
            except (OSError, ValueError):
                continue
    return None


def draw_launch_settings(layout, context, *, show_game_settings=True,show_host=True,show_camera=True,host=None):
    wm=context.window_manager
    if host is None:
        from . import game_view
        view = game_view._live
        if view is not None:
            host = 'SAPIEN' if game_view.sapien_session(view.session) else 'TAGTEST'
            show_host = False
    game = utils.get_game()
    if host is None or host == 'DEFAULT':
        host = wm.nwo_game_view_host
    sapien = features.REACH_SAPIEN_LIVE_VIEW and game == 'reach' and host == 'SAPIEN'
    if show_host and game == 'reach' and features.REACH_SAPIEN_LIVE_VIEW:
        layout.prop(wm, 'nwo_game_view_host')
    if show_game_settings:
        settings = utils.get_launcher_props()
        layout.prop(settings, 'difficulty')
        if not sapien and not features.TAGTEST_LIVE_VIEW_EDITING:
            layout.prop(settings, 'run_game_scripts', text='Run Game Scripts')
        if utils.project_game_for_mcc(context) in EVENT_FILTER_GAMES:
            layout.prop(settings, 'filter_debug_events')
    if sapien:
        layout.label(text='Sapien editor · F5 places the preview player')
    elif show_camera:
        layout.prop(wm,'nwo_game_view_launch_camera')
    layout.prop(wm,'nwo_game_view_fit_panels')
    if not sapien and not features.TAGTEST_LIVE_VIEW_EDITING:
        return
    layout.prop(wm,'nwo_game_view_sync_objects', text='Import Scenario Objects' if sapien else 'Sync Scenario Objects')
    column=layout.column()
    cubemaps = utils.supports_game_feature('cubemap_points', game)
    column.enabled=wm.nwo_game_view_sync_objects or wm.nwo_game_view_import_ai_points or (
        cubemaps and wm.nwo_game_view_import_cubemap_points)
    column.prop(wm,'nwo_game_view_scene_mode')
    row=column.row();row.enabled=wm.nwo_game_view_sync_objects
    row.prop(wm,'nwo_game_view_object_geometry')
    layout.prop(wm,'nwo_game_view_import_ai_points')
    if cubemaps:
        layout.prop(wm, 'nwo_game_view_import_cubemap_points')
    if not sapien:
        layout.prop(wm,'nwo_game_view_track_runtime')
        row=layout.row();row.enabled=wm.nwo_game_view_track_runtime
        row.prop(wm,'nwo_game_view_runtime_geometry')
    layout.prop(wm,'nwo_game_view_import_geometry')


def import_level(filepath):
    # Execute the existing importer directly: no second dialog, asset setup,
    # scenario object import or material extraction on this optional path.
    result=bpy.ops.nwo.foundry_import('EXEC_DEFAULT',filepath=filepath,show_import_options=False,cancel_on_failure=True,
        setup_as_asset=False,tag_bsp_import_geometry=True,tag_bsp_render_only=False,
        tag_import_design=False,tag_import_lights=False,tag_sky='none',
        tag_scenario_import_objects=False,tag_scenario_import_markers=False,tag_scenario_import_ai_points=False,
        tag_scenario_import_decals=False,tag_scenario_import_decorators=False,
        build_blender_materials=False)
    if result!={'FINISHED'}:raise RuntimeError('Level geometry import was cancelled; TagTest was not launched')


class NWO_OT_GameViewLaunch(bpy.types.Operator):
    bl_idname='nwo.game_view_launch'
    bl_label='Launch Live View'
    bl_description='Launch a scenario in this viewport. Hidden previews close when you leave the scene or exit Blender'
    filepath:bpy.props.StringProperty(name='Scenario',subtype='FILE_PATH',options={'SKIP_SAVE'})
    filter_glob:bpy.props.StringProperty(default='*.scenario',options={'HIDDEN'})
    from_bar:bpy.props.BoolProperty(default=False,options={'HIDDEN','SKIP_SAVE'})
    host:bpy.props.EnumProperty(items=(('DEFAULT','Launch Settings',''),('TAGTEST','TagTest',''),('SAPIEN','Sapien','')),
                               default='DEFAULT',options={'HIDDEN','SKIP_SAVE'})
    reload_scene:bpy.props.BoolProperty(default=False,options={'HIDDEN','SKIP_SAVE'})

    @classmethod
    def poll(cls,context):
        from . import game_view, haloscript_scripts
        project=utils.get_project()
        return (project is not None and project.game in game_view.SUPPORTED_GAMES and _pending is None
                and game_view._live is None and haloscript_scripts._job is None
                and context.area is not None and context.area.type=='VIEW_3D')

    def invoke(self,context,event):
        from . import haloscript_quick
        from .halo_launcher import last_scenario_path

        if self.host == 'SAPIEN' and not features.REACH_SAPIEN_LIVE_VIEW:
            self.report({'WARNING'}, 'Reach Sapien Live View is temporarily disabled.')
            return {'CANCELLED'}
        if self.filepath:
            return self.execute(context)
        if self.from_bar:
            path = bar_scenario(browse=True)
        else:
            source = context.window_manager.nwo_haloscript.quick.scenario.strip() or haloscript_quick.default_scenario()
            path = last_scenario_path(utils.get_tags_path(), source or utils.get_project().last_scenario)
        if path is not None and path.is_file():
            self.filepath = str(path)
            return self.execute(context)
        self.filepath=str(Path(utils.get_tags_path()))+'/'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def draw(self,context):
        draw_launch_settings(self.layout,context,host=self.host,show_host=self.host=='DEFAULT',show_camera=not self.from_bar)

    def execute(self,context):
        global _pending
        from . import game_view,halo_launcher,game_view_scene
        self.session=self.capture=self.timer=self.loading_screen=None
        self.startup_future = None
        self.scripts_connection = None
        self.prepared=None
        self.recovering = False
        if self.host == 'SAPIEN' and not features.REACH_SAPIEN_LIVE_VIEW:
            self.report({'WARNING'}, 'Reach Sapien Live View is temporarily disabled.')
            return {'CANCELLED'}
        try:
            if not self.poll(context):raise ValueError('Finish the current Game View before launching another')
            project=utils.get_project()
            if self.host == 'SAPIEN' and project.game != 'reach':
                raise ValueError('Sapien Live View currently supports Reach only')
            host = context.window_manager.nwo_game_view_host if self.host == 'DEFAULT' else self.host
            self.sapien = features.REACH_SAPIEN_LIVE_VIEW and project.game == 'reach' and host == 'SAPIEN'
            editing = self.sapien or features.TAGTEST_LIVE_VIEW_EDITING
            self.host_label = 'Sapien' if self.sapien else 'TagTest'
            self.project=(reach_remote._project_key(project.project_path),project.game)
            self.window,self.area,self.scene=context.window,context.area,context.scene
            self.region=next(r for r in self.area.regions if r.type=='WINDOW')
            self.camera='BLENDER' if self.sapien else 'PLAYER' if self.from_bar else context.window_manager.nwo_game_view_launch_camera
            filepath = self.filepath
            if not filepath and self.from_bar:
                path = bar_scenario()
                if path is None:
                    raise ValueError('Choose a scenario. This project has no usable last scenario.')
                filepath = str(path)
            tags_root = utils.get_tags_path()
            if not self.sapien:
                # The file browser can return a directory when no scenario was selected.
                selected = Path(tags_root, filepath.strip().strip('"'))
                if selected.suffix.lower() != '.scenario' or not selected.is_file():
                    last = halo_launcher.last_scenario_path(tags_root, project.last_scenario)
                    if last is not None and last.is_file():
                        filepath = str(last)
            source = remote_quick.scenario_tag(tags_root, filepath)
            self.source=source
            self.expected=source.replace('\\','/').removesuffix('.scenario').casefold()
            filepath=str(Path(tags_root)/source)
            request = recovery_for(context) if self.sapien and self.reload_scene else None
            self.recovering = request is not None and request.scenario == Path(filepath).resolve()
            settings=Settings(utils.get_launcher_props(),gameplay_preview=not editing)
            self.run_game_scripts=settings.run_game_scripts
            self.difficulty = settings.difficulty
            self.coop_players = min(settings.coop_players, COOP_PLAYER_LIMITS.get(project.game, 4))
            wm=context.window_manager
            if not editing or not wm.nwo_game_view_track_runtime:
                from . import game_view_runtime
                game_view_runtime.stop()
            # A launch can follow a scene switch before the owner timer runs.
            check_hosts()
            # Sapien refuses a second engine instance. Replace only previews
            # owned by this Blender session, never an ordinary tool session.
            previous = [reach_remote.get_session(info.pid) for info in reach_remote.sessions(project.project_path)
                        if info.live_view and info.state not in {'closed', 'exited', 'error'}]
            replacing = [old for old in previous if self.sapien or game_view.sapien_session(old)]
            from . import haloscript
            if any(haloscript._busy(old.pid) for old in replacing):
                raise ValueError('Wait for the previous Live View command before switching hosts')
            for old in replacing:
                close_owned_host(old)
            if editing and not self.reload_scene:
                cubemap_points = (wm.nwo_game_view_import_cubemap_points and
                                  utils.supports_game_feature('cubemap_points', project.game))
                if wm.nwo_game_view_sync_objects or wm.nwo_game_view_import_ai_points or cubemap_points:
                    self.prepared=game_view_scene.prepare(context,source,utils.get_tags_path(),project.game,
                        new_scene=wm.nwo_game_view_scene_mode=='NEW',geometry=wm.nwo_game_view_object_geometry,
                        ai_points=wm.nwo_game_view_import_ai_points,sync_objects=wm.nwo_game_view_sync_objects,
                        cubemap_points=cubemap_points)
                    self.scene=self.prepared.scene
                    if self.prepared.new_scene and self.area.spaces.active.region_3d.view_perspective=='CAMERA':
                        self.area.spaces.active.region_3d.view_perspective='PERSP'
                if wm.nwo_game_view_import_geometry:
                    import_level(filepath)
            self.scene_uid = self.scene.session_uid
            self.session=halo_launcher.launch_game(self.sapien,settings,filepath,utils.get_scene_props(),
                ignore_play=True,report=self.report,start_hidden=True,
                return_session=True,close_with_parent=True)
            if not self.session or not hasattr(self.session,'pid'):raise RuntimeError(f'{self.host_label} could not be launched')
            self.session.live_view=True
            remember_host(self.session, self.window, self.scene)
            context.window_manager.nwo_haloscript.session=str(self.session.pid)
            context.window_manager.nwo_haloscript.quick.scenario=source
            self.started=time.monotonic();self.observed=None;self.since=self.started
            self.load_sent=False
            self.loading_screen=LoadingScreen(self.area,self.region)
            self.timer=context.window_manager.event_timer_add(1/30,window=self.window)
            context.window_manager.modal_handler_add(self)
            _pending=self
            game_view._status=f'Launching {self.host_label}…'
            return {'RUNNING_MODAL'}
        except Exception as exc:
            if self.prepared is not None and not self.session:self.prepared.rollback();self.prepared=None
            self.finish();self.report({'ERROR'},str(exc));return {'CANCELLED'}

    def modal(self,context,event):
        from . import game_view,haloscript,haloscript_toggle
        if _pending is not self:return {'CANCELLED'}
        try:
            if not owns_scene(self.window, self.scene_uid):
                notice = self.finish(close_host=True)
                game_view._status = 'Game View launch cancelled: the window or scene changed'
                if notice: game_view._status += f' • {notice}'
                return {'CANCELLED'}
            if event.type in {'ESC','RIGHTMOUSE'}:
                cancel_launch(self)
                return {'CANCELLED'}
            if event.type!='TIMER':return {'PASS_THROUGH'}
            project=utils.get_project()
            if (project is None or (reach_remote._project_key(project.project_path),project.game)!=self.project
                    or self.area.type!='VIEW_3D' or context.window!=self.window):
                raise ValueError('The project, scene or viewport changed; Game View launch was cancelled')
            if haloscript._selected(context) is not self.session:raise ValueError('The selected engine changed; Game View launch was cancelled')
            info=self.session.info()
            guard=getattr(self.session.process,'_game_view_visibility',None)
            if guard is not None:guard.check()
            if info.state in {'exited','closed','error'}:raise RuntimeError(info.detail)
            if time.monotonic()-self.started>180:raise TimeoutError(f'{self.host_label} did not finish loading; Game View launch was cancelled')
            if self.loading_screen.error:raise RuntimeError(self.loading_screen.error)
            # A game window and swap chain precede the HaloScript connection.
            # Capture them now, while the engine is still displaying tag paths.
            if self.capture is None:
                try:hwnd=game_view_depth.render_window(self.session)
                except ValueError:return {'RUNNING_MODAL'}
                self.capture=game_view_depth.DepthCapture(self.session,loading=True,hwnd=hwnd)
            frame=self.capture.read()
            if frame is not None:self.loading_screen.update(frame)
            if info.state!='connected':return {'RUNNING_MODAL'}
            if self.startup_future is not None:
                if not self.startup_future.done():return {'RUNNING_MODAL'}
                self.startup_future.result()
                self.startup_future = None
                if not self.load_sent:
                    changes = remote_quick.toggle_changes(self.project[1], 'RUN_GAME_SCRIPTS', self.run_game_scripts)
                    haloscript_toggle.state.record_changes(self.session, self.scripts_connection, changes)
            if self.scripts_connection is None:
                # Reapply the launch setting before any fallback scenario load
                # in case the engine read a user-managed init file.
                self.scripts_connection = info.connections
                expression = remote_quick.command(self.project[1], 'RUN_GAME_SCRIPTS', enabled=self.run_game_scripts)
                self.startup_future = self.session.submit(expression)
                return {'RUNNING_MODAL'}
            try:token=(self.session.process.model_context(),info.connections)
            except (OSError,ValueError,RuntimeError):return {'RUNNING_MODAL'}
            if token!=self.observed:self.observed=token;self.since=time.monotonic()
            if time.monotonic()-self.since<1:return {'RUNNING_MODAL'}
            if token[0][0].replace('\\','/').removesuffix('.scenario').casefold()!=self.expected:
                if self.sapien:
                    raise ValueError('Sapien opened a different scenario. Relaunch Live View with the intended scenario.')
                # Legacy kits may retain a user-managed init.txt. Load the
                # explicitly selected map once, after that initial map settles.
                if not self.load_sent:
                    props=context.window_manager.nwo_haloscript.quick
                    game = self.project[1]
                    expression = remote_quick.command(game, 'LOAD_SCENARIO', scenario=self.source,
                        difficulty=self.difficulty, players=self.coop_players, insertion_point=props.insertion_point)
                    if game == 'halo1' and self.coop_players > 1:
                        expression = f'(begin ({coop_players_command(game, self.coop_players)}) {expression})'
                    self.startup_future = self.session.submit(expression, timeout=120)
                    self.load_sent=True
                game_view._status='Waiting for the selected scenario…';return {'RUNNING_MODAL'}
            game_view._status='Waiting for the first game frame…'
            if self.capture.loading:
                self.capture.loading_mode(False)
                return {'RUNNING_MODAL'}
            if frame is None:return {'RUNNING_MODAL'}
            try:game_view_geometry.matrices(frame[6])
            except ValueError:return {'RUNNING_MODAL'}
            self.capture.close();self.capture=None
            with context.temp_override(window=self.window,area=self.area,region=self.region):
                if context.region_data.view_perspective=='ORTHO':context.region_data.view_perspective='PERSP'
                if bpy.ops.nwo.game_view(camera_source=self.camera)!={'FINISHED'}:raise RuntimeError('Game View could not start')
                if self.prepared is not None:
                    self.report({'INFO'},self.prepared.message)
                    if game_view._live is not None:game_view._live.message=self.prepared.message
            self.finish(transfer=True)
            clear_recovery()
            return {'FINISHED'}
        except Exception as exc:
            if game_view._live is not None and game_view._live.session is self.session:game_view.stop(str(exc))
            self.finish();game_view._status=str(exc);self.report({'WARNING'},str(exc));return {'CANCELLED'}

    def finish(self, *, transfer=False, close_host=False):
        global _pending
        if _pending is self:_pending=None
        notice = ''
        try:
            if getattr(self,'loading_screen',None) is not None:self.loading_screen.close();self.loading_screen=None
            if getattr(self,'capture',None) is not None:self.capture.close();self.capture=None
            if getattr(self, 'startup_future', None) is not None:
                self.startup_future.cancel()
                self.startup_future = None
            if getattr(self,'timer',None) is not None:
                try: bpy.context.window_manager.event_timer_remove(self.timer)
                except (ReferenceError, RuntimeError): pass
                self.timer = None
        finally:
            if not transfer and getattr(self,'session',None):
                if close_host or self.recovering:
                    notice = release_host(self.session)
                else:
                    guard=getattr(self.session.process,'_game_view_visibility',None)
                    if guard is not None:guard.close()
        return notice

    def cancel(self,context):self.finish()


def cancel_launch(job):
    from . import game_view
    notice = job.finish()
    game_view._status = ('Sapien restart cancelled' if job.recovering else
                         f'Game View launch cancelled; {job.host_label} will stay open')
    if notice:
        game_view._status += f' • {notice}'


class NWO_OT_GameViewLaunchCancel(bpy.types.Operator):
    bl_idname='nwo.game_view_launch_cancel'
    bl_label='Cancel Launch'
    bl_description='Cancel opening Game View and reveal the launched engine without closing it'
    @classmethod
    def poll(cls,context):return _pending is not None

    @classmethod
    def description(cls, context, properties):
        return 'Cancel the Sapien restart' if _pending and _pending.recovering else cls.bl_description

    def execute(self,context):
        cancel_launch(_pending)
        return {'FINISHED'}


class NWO_OT_GameViewRestartSapien(bpy.types.Operator):
    bl_idname = 'nwo.game_view_restart_sapien'
    bl_label = 'Reload Sapien'
    bl_description = 'Restart the hidden Sapien session from its saved tag and sync the current Blender draft'

    @classmethod
    def poll(cls, context):
        from . import game_view
        view = game_view._live
        controller = getattr(view, 'sapien_sync', None)
        if not features.REACH_SAPIEN_LIVE_VIEW or _pending is not None:
            return False
        if view is None:
            return recovery_for(context) is not None
        return bool(controller and not controller.closed and context.window == view.window and context.scene == view.scene)

    def execute(self, context):
        from . import game_view
        view = game_view._live
        try:
            if view is None:
                request = recovery_for(context)
                if request is None:
                    raise ValueError('This window no longer owns the Sapien recovery.')
                resume_sapien(context, request)
            else:
                controller = view.sapien_sync
                restart_sapien(context, view, controller.root / controller.source)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


classes=(NWO_OT_GameViewLaunch,NWO_OT_GameViewLaunchCancel,NWO_OT_GameViewRestartSapien)
