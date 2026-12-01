"""Temporary camera framing; authored transforms and cinematic control stay separate."""
import bpy
from bpy.app.handlers import persistent
from . import workspaces

_state=None
FIELDS=('view_perspective','view_rotation','view_location','view_distance','view_camera_offset','view_camera_zoom')


def active():return _state is not None


def main(context):
    area=workspaces.main_view(context.window.screen)
    if area is None:raise ValueError('A 3D viewport is required.')
    return area,next(r for r in area.regions if r.type=='WINDOW')


def view_state(context):
    from .. import camera_sync
    area,region=main(context)
    try:
        with context.temp_override(area=area,region=region):return camera_sync.active_view_camera_state(context)
    except camera_sync.CameraSyncError as exc:raise ValueError(str(exc)) from exc


def capture(context,ob,state=None):
    from .. import camera_sync
    from . import mission
    if state is None:state=view_state(context)
    ob.matrix_world=camera_sync.blender_matrix_from_state(state)
    ob.data.sensor_fit='HORIZONTAL';ob.data.angle=state.fov
    context.view_layer.update();mission.changed(context=context)


def unavailable(ob):
    from .. import game_view,game_view_play
    if ob.nwo_mission.relative:return 'Relative camera preview needs a reference object.'
    view=game_view._live
    if view is not None and (view.camera_source!='BLENDER' or game_view_play.active(view)):
        return 'Switch to Editor View to preview this camera.'
    return ''


def start(context,ob):
    global _state
    from .. import game_view
    from . import mission
    row=mission.selected(context)
    if row is None or row.kind!='CAMERA':raise ValueError('Select a mission camera.')
    reason=unavailable(ob)
    if reason:raise ValueError(reason)
    view=game_view._live
    area,region=main(context);space=area.spaces.active;rv=space.region_3d
    if _state is None:
        _state=dict(window=context.window,workspace=context.workspace,space=space,
                    fields={name:getattr(rv,name).copy() if hasattr(getattr(rv,name),'copy') else getattr(rv,name) for name in FIELDS},
                    lens=space.lens,local=space.use_local_camera,camera=space.camera,view=view)
    elif _state['space']!=space:stop();return start(context,ob)
    _state['object']=ob
    space.use_local_camera=True;space.camera=ob;rv.view_perspective='CAMERA';rv.view_camera_offset=(0,0);rv.view_camera_zoom=0
    if not bpy.app.timers.is_registered(watch):bpy.app.timers.register(watch,first_interval=.1)
    area.tag_redraw()


def stop(*_,restore_view=True):
    global _state
    state,_state=_state,None
    if state is None:return
    try:
        space=state['space'];space.camera=state['camera'];space.use_local_camera=state['local']
        if restore_view:
            space.lens=state['lens']
            for name,value in state['fields'].items():setattr(space.region_3d,name,value)
    except (ReferenceError,RuntimeError):pass


def watch():
    from .. import game_view
    from . import mission
    if _state is None:return None
    try:
        window=_state['window'];draft=mission.draft_for(window.scene);ob=_state['object']
        if (window.workspace!=_state['workspace'] or game_view._live is not _state['view']
                or not draft.collection or ob.name not in window.scene.objects or not ob.get(mission.ROW)
                or _state['space'].camera!=ob
                or (_state['view'] is not None and _state['view'].camera_source!='BLENDER')):
            stop();return None
        if _state['space'].region_3d.view_perspective!='CAMERA':
            # Orbiting out of preview intentionally chooses a new editor view.
            stop(restore_view=False);return None
    except (ReferenceError,RuntimeError):stop();return None
    return .1


@persistent
def clear(*_):
    global _state
    _state=None
    from . import mission
    mission._saved.clear();mission.decode.cache_clear()


class NWO_OT_MissionPreview(bpy.types.Operator):
    bl_idname='nwo.mission_preview'
    bl_label='Mission Camera Preview'
    bl_options={'REGISTER'}
    action:bpy.props.EnumProperty(items=(('PREVIEW','Preview Camera',''),('RETURN','Return to Editor',''),('CAPTURE','Update from View','')))
    @classmethod
    def poll(cls,context):return context.window is not None and workspaces.mode(context.workspace)=='MISSION'
    def execute(self,context):
        from . import mission
        try:
            if self.action=='RETURN':stop()
            else:
                row=mission.selected(context)
                if row is None or row.kind!='CAMERA':raise ValueError('Select a mission camera.')
                if self.action=='CAPTURE':
                    state=view_state(context)
                    bpy.ops.ed.undo_push(message='Before capturing mission camera')
                    capture(context,context.object,state)
                    bpy.ops.ed.undo_push(message='Captured mission camera')
                else:start(context,context.object)
        except (ValueError,RuntimeError) as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}
        return {'FINISHED'}


def register():
    bpy.utils.register_class(NWO_OT_MissionPreview)
    bpy.app.handlers.undo_pre.append(stop);bpy.app.handlers.redo_pre.append(stop);bpy.app.handlers.load_pre.append(stop);bpy.app.handlers.load_post.append(clear)


def unregister():
    stop()
    if bpy.app.timers.is_registered(watch):bpy.app.timers.unregister(watch)
    for handler,function in ((bpy.app.handlers.undo_pre,stop),(bpy.app.handlers.redo_pre,stop),(bpy.app.handlers.load_pre,stop),(bpy.app.handlers.load_post,clear)):
        if function in handler:handler.remove(function)
    bpy.utils.unregister_class(NWO_OT_MissionPreview)
