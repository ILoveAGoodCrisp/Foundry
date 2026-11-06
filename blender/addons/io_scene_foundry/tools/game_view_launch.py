"""Launch one scenario, wait for rendered frames, then hand it to Game View."""
from pathlib import Path
import time

import bpy
from .. import utils
from ..game import reach_remote,remote_quick,game_view_depth,game_view_geometry
from .game_view_loading import LoadingScreen

_pending=None


class Settings:
    enable_haloscript=True
    run_in_background=True
    start_mouse_unlocked=True
    use_play=False
    game_default='custom'
    def __init__(self,source):self.source=source
    def __getattr__(self,name):return getattr(self.source,name)


def cancel_pending():
    if _pending is not None:_pending.finish()


def bar_scenario():
    """Use the same Browse / Asset / Last selection as the other bar launchers."""
    from . import halo_launcher
    settings=utils.get_launcher_props();scene=utils.get_scene_props();project=utils.get_project()
    if settings.game_default=='last':return project.last_scenario
    if settings.game_default=='default' or not scene.is_valid_asset or scene.asset_type not in {'scenario','cinematic'}:
        return ''
    if scene.asset_type=='scenario':
        return halo_launcher.get_tag_if_exists(scene.asset_directory,scene.asset_name,'scenario') or project.last_scenario
    path=Path(utils.get_tags_path())/utils.relative_path(scene.cinematic_scenario)
    return str(path) if path.is_file() else project.last_scenario


def draw_launch_settings(layout,context):
    wm=context.window_manager
    layout.prop(wm,'nwo_game_view_launch_camera')
    layout.prop(wm,'nwo_game_view_sync_objects')
    column=layout.column()
    column.enabled=wm.nwo_game_view_sync_objects or wm.nwo_game_view_import_ai_points
    column.prop(wm,'nwo_game_view_scene_mode')
    row=column.row();row.enabled=wm.nwo_game_view_sync_objects
    row.prop(wm,'nwo_game_view_object_geometry')
    layout.prop(wm,'nwo_game_view_import_ai_points')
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
    bl_description='Launch a scenario in this viewport; this TagTest closes when Blender exits'
    filepath:bpy.props.StringProperty(name='Scenario',subtype='FILE_PATH',options={'SKIP_SAVE'})
    filter_glob:bpy.props.StringProperty(default='*.scenario',options={'HIDDEN'})
    from_bar:bpy.props.BoolProperty(default=False,options={'HIDDEN','SKIP_SAVE'})

    @classmethod
    def poll(cls,context):
        from . import game_view
        project=utils.get_project()
        return (project is not None and project.game in game_view.SUPPORTED_GAMES and _pending is None
                and game_view._live is None and context.area is not None and context.area.type=='VIEW_3D')

    def invoke(self,context,event):
        from . import haloscript_quick
        project=utils.get_project()
        source=(bar_scenario() if self.from_bar else
            context.window_manager.nwo_haloscript.quick.scenario.strip() or haloscript_quick.default_scenario() or project.last_scenario)
        if source:
            path=Path(utils.get_tags_path())/source
            if path.suffix.lower()!='.scenario':path=path.with_suffix('.scenario')
            if path.is_file():self.filepath=str(path);return self.execute(context)
        self.filepath=str(Path(utils.get_tags_path()))+'/'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def draw(self,context):
        draw_launch_settings(self.layout,context)

    def execute(self,context):
        global _pending
        from . import game_view,halo_launcher,game_view_scene
        self.session=self.capture=self.timer=self.loading_screen=None
        self.prepared=None
        try:
            if not self.poll(context):raise ValueError('Finish the current Game View before launching another')
            project=utils.get_project()
            self.project=(reach_remote._project_key(project.project_path),project.game)
            self.window,self.area,self.scene=context.window,context.area,context.scene
            self.region=next(r for r in self.area.regions if r.type=='WINDOW')
            self.camera=context.window_manager.nwo_game_view_launch_camera
            source=remote_quick.scenario_tag(utils.get_tags_path(),self.filepath)
            self.source=source
            self.expected=source.replace('\\','/').removesuffix('.scenario').casefold()
            filepath=str(Path(utils.get_tags_path())/source)
            settings=Settings(utils.get_launcher_props())
            wm=context.window_manager
            if not wm.nwo_game_view_track_runtime:
                from . import game_view_runtime
                game_view_runtime.stop()
            if wm.nwo_game_view_sync_objects or wm.nwo_game_view_import_ai_points:
                self.prepared=game_view_scene.prepare(context,source,utils.get_tags_path(),project.game,
                    new_scene=wm.nwo_game_view_scene_mode=='NEW',geometry=wm.nwo_game_view_object_geometry,
                    ai_points=wm.nwo_game_view_import_ai_points,sync_objects=wm.nwo_game_view_sync_objects)
                self.scene=self.prepared.scene
                if self.prepared.new_scene and self.area.spaces.active.region_3d.view_perspective=='CAMERA':
                    self.area.spaces.active.region_3d.view_perspective='PERSP'
            if wm.nwo_game_view_import_geometry:import_level(filepath)
            self.session=halo_launcher.launch_game(False,settings,filepath,utils.get_scene_props(),
                ignore_play=True,report=self.report,start_hidden=True,
                return_session=True,close_with_parent=True)
            if not self.session or not hasattr(self.session,'pid'):raise RuntimeError('TagTest could not be launched')
            self.session.live_view=True
            context.window_manager.nwo_haloscript.session=str(self.session.pid)
            context.window_manager.nwo_haloscript.quick.scenario=source
            self.started=time.monotonic();self.observed=None;self.since=self.started
            self.load_future=None;self.load_sent=False
            self.loading_screen=LoadingScreen(self.area,self.region)
            self.timer=context.window_manager.event_timer_add(1/30,window=self.window)
            context.window_manager.modal_handler_add(self)
            _pending=self
            game_view._status='Launching TagTest…'
            return {'RUNNING_MODAL'}
        except Exception as exc:
            if self.prepared is not None and not self.session:self.prepared.rollback();self.prepared=None
            self.finish();self.report({'ERROR'},str(exc));return {'CANCELLED'}

    def modal(self,context,event):
        from . import game_view,haloscript
        if _pending is not self:return {'CANCELLED'}
        try:
            if event.type in {'ESC','RIGHTMOUSE'}:
                self.finish();game_view._status='Game View launch cancelled; TagTest will stay open';return {'CANCELLED'}
            if event.type!='TIMER':return {'PASS_THROUGH'}
            project=utils.get_project()
            if (project is None or (reach_remote._project_key(project.project_path),project.game)!=self.project
                    or self.window.scene!=self.scene or self.area.type!='VIEW_3D' or context.window!=self.window):
                raise ValueError('The project, scene or viewport changed; Game View launch was cancelled')
            if haloscript._selected(context) is not self.session:raise ValueError('The selected TagTest changed; Game View launch was cancelled')
            info=self.session.info()
            guard=getattr(self.session.process,'_game_view_visibility',None)
            if guard is not None:guard.check()
            if info.state in {'exited','closed','error'}:raise RuntimeError(info.detail)
            if time.monotonic()-self.started>180:raise TimeoutError('TagTest did not finish loading; Game View launch was cancelled')
            if self.loading_screen.error:raise RuntimeError(self.loading_screen.error)
            # A game window and swap chain precede the HaloScript connection.
            # Capture them now, while the engine is still displaying tag paths.
            if self.capture is None:
                try:hwnd=game_view_depth.find_window(self.session.pid,include_hidden=True)
                except ValueError:return {'RUNNING_MODAL'}
                self.capture=game_view_depth.DepthCapture(self.session,loading=True,hwnd=hwnd)
            frame=self.capture.read()
            if frame is not None:self.loading_screen.update(frame)
            if info.state!='connected':return {'RUNNING_MODAL'}
            if self.load_future is not None:
                if not self.load_future.done():return {'RUNNING_MODAL'}
                self.load_future.result();self.load_future=None
            try:token=(self.session.process.model_context(),info.connections)
            except (OSError,ValueError,RuntimeError):return {'RUNNING_MODAL'}
            if token!=self.observed:self.observed=token;self.since=time.monotonic()
            if time.monotonic()-self.since<1:return {'RUNNING_MODAL'}
            if token[0][0].replace('\\','/').removesuffix('.scenario').casefold()!=self.expected:
                # Legacy kits may retain a user-managed init.txt. Load the
                # explicitly selected map once, after that initial map settles.
                if not self.load_sent:
                    props=context.window_manager.nwo_haloscript.quick
                    self.load_future=self.session.submit(remote_quick.command(self.project[1],'LOAD_SCENARIO',
                        scenario=self.source,difficulty=props.difficulty,players=props.coop_players,
                        insertion_point=props.insertion_point),timeout=120)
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
            return {'FINISHED'}
        except Exception as exc:
            self.finish();game_view._status=str(exc);self.report({'WARNING'},str(exc));return {'CANCELLED'}

    def finish(self,*,transfer=False):
        global _pending
        if getattr(self,'loading_screen',None) is not None:self.loading_screen.close();self.loading_screen=None
        if getattr(self,'capture',None) is not None:self.capture.close();self.capture=None
        if getattr(self,'load_future',None) is not None:self.load_future.cancel();self.load_future=None
        if getattr(self,'timer',None) is not None:
            bpy.context.window_manager.event_timer_remove(self.timer);self.timer=None
        if not transfer and getattr(self,'session',None):
            guard=getattr(self.session.process,'_game_view_visibility',None)
            if guard is not None:guard.close()
        if _pending is self:_pending=None

    def cancel(self,context):self.finish()


class NWO_OT_GameViewLaunchCancel(bpy.types.Operator):
    bl_idname='nwo.game_view_launch_cancel'
    bl_label='Cancel Launch'
    bl_description='Cancel opening Game View and reveal the launched TagTest without closing it'
    @classmethod
    def poll(cls,context):return _pending is not None
    def execute(self,context):
        from . import game_view
        cancel_pending()
        game_view._status='Game View launch cancelled; TagTest will stay open'
        return {'FINISHED'}


classes=(NWO_OT_GameViewLaunch,NWO_OT_GameViewLaunchCancel)
