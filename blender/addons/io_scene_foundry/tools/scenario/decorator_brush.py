"""Single-undo surface painting for packed decorator point clouds."""
from pathlib import Path
from concurrent.futures import CancelledError, Future
from dataclasses import replace
from functools import lru_cache
from random import Random
from math import pi,cos,sin,sqrt,degrees,radians,isfinite
from threading import Event, Thread
import time
import struct

import bpy
from bpy.app.handlers import persistent

from ...tags import scenario_brush as brush,scenario_decorator_brush as kernel,scenario_decorator_bindings as bindings
from ...tags import scenario_decorator_timed as timed
from ...tags import scenario_decorator_reapply as reapply
from . import decorators,workspaces,decal_brush

_active_stroke = None


class _AwaitBrushCamera(Exception):
    """Keep the pending mouse sample until capture matches the viewport."""


def stroke_in_progress(view):
    owner = _active_stroke
    return bool(owner and owner.view is view and (owner.dragging or owner.released))


def live_sampler(context):
    from .. import game_view
    view = game_view._live
    controller = getattr(view, 'sapien_sync', None)
    if controller and not controller.closed and view.scene == context.scene and view.window == context.window:
        return controller.decorators


def update_schedule(settings, context):
    if settings.live_updates == 'STROKE':
        sampler = live_sampler(context)
        if sampler:
            sampler.flush_strokes()


def calculate_async(action, name, *args, **options):
    future, cancel = Future(), Event()

    def calculate():
        if future.set_running_or_notify_cancel():
            try:future.set_result(action(*args,cancel=cancel,**options))
            except Exception as exc:future.set_exception(exc)

    Thread(target=calculate,name=name,daemon=True).start()
    return future,cancel


def cancel_stroke(view=None, *, retire_on_event=True):
    owner = _active_stroke
    if owner is not None and (view is None or owner.view is view):
        owner.finish(bpy.context, retire_on_event=retire_on_event)


@persistent
def before_history_or_load(_):
    cancel_stroke()


@lru_cache(maxsize=64)
def type_items(entries):return [('ALL','Weighted Types','Use the decorator tag placement weights',0)]+[(str(i),name,'Place only this decorator type',i+1) for i,name in entries]


def type_choices(self,context):
    d=decorators.draft_for(context.scene)
    if not d or not 0<=d.set_index<len(d.sets):return type_items(())
    return type_items(tuple((i,t.name) for i,t in enumerate(decorators.types(d.tags_root,d.sets[d.set_index].path)) if t.valid))


class NWO_DecoratorBrush(bpy.types.PropertyGroup):
    __annotations__={'binding_'+name:bpy.props.EnumProperty(name=label,items=bindings.ITEMS,default=default)
                     for (name,label),default in zip(bindings.SLOTS,bindings.DEFAULTS)}
    mappings_expanded:bpy.props.BoolProperty(name='Mouse Bindings',default=False)
    source:bpy.props.EnumProperty(name='Paint With',items=(('SET','Selected Set','Use the selected decorator set'),('PALETTE','Brush Palette','Choose sets using the selected brush palette weights')))
    live_updates: bpy.props.EnumProperty(
        name='Update Sapien',
        items=(('STROKE','After Each Stroke','Publish each finished brush stroke'),
               ('PAUSE','After a Painting Pause','Publish the latest Blender draft after a 1.25-second pause between strokes')),
        default='STROKE', update=update_schedule)
    style:bpy.props.EnumProperty(name='Stroke',items=(('POINT','Line','Precisely spaced points along the cursor path'),('AIRBRUSH','Airbrush','Scatter over the captured surface within the brush radius')))
    kind:bpy.props.EnumProperty(name='Type',items=type_choices)
    expanded:bpy.props.BoolProperty(name='Brush Settings',default=False)
    spacing:bpy.props.FloatProperty(name='Spacing',default=.15,min=.01,max=100.)
    size:bpy.props.FloatProperty(name='Scale Multiplier',default=1.,min=.001,max=1000.)
    radius:bpy.props.FloatProperty(name='Radius',default=.75,min=.01,max=100.)
    shape:bpy.props.EnumProperty(name='Shape',items=(('FLAT','Flattened Sphere','One fifth depth along the surface normal'),
        ('SPHERE','Sphere','Equal radius in every direction'),('TALL','Tall Sphere','Five times the depth along the surface normal'),
        ('FLOATING','Floating Sphere','Paint a volume at the chosen distance ahead of the camera, without requiring a surface')))
    floating_depth:bpy.props.FloatProperty(name='Floating Depth',description='Distance ahead of the camera in game world units; independent of surface depth',default=3.,min=.001,max=10000.)
    show_preview:bpy.props.BoolProperty(name='Show Brush',default=True,description='Show the active brush volume and feathered edge')
    feather:bpy.props.FloatProperty(name='Feather',default=0.,min=0.,max=1.,subtype='FACTOR',description='Width of the soft outer edge; zero gives full strength throughout the brush')
    seed:bpy.props.IntProperty(name='Seed',default=0,min=0)
    minimum_distance:bpy.props.BoolProperty(name='Respect Type Spacing',description='Use the minimum placement distance from each decorator type',default=True)
    all_sets:bpy.props.BoolProperty(name='Affect All Sets',default=False)
    adjustment:bpy.props.EnumProperty(name='Adjustment',items=(('TINT','Color','Paint placement tint'),('SCALE','Scale','Multiply placement scale'),
        ('SCALE_ADD','Add Scale','Increase placement scale by a fixed amount'),('SCALE_SUBTRACT','Subtract Scale','Decrease scale, retaining positive authored values'),
        ('LOCAL_ROTATION','Rotate Local','Rotate about each placement’s own up axis'),
        ('COMB','Comb','Turn placements along the stroke while retaining their tilt to the surface'),
        ('MOTION','Motion','Paint wind response'),('GROUND','Ground Tint','Paint ground tint amount'),('NORMAL','Align to Surface','Align local up to the captured surface'),
        ('RANDOM_ROTATION','Random Rotation','Randomize rotation about local up'),('THIN','Thin','Use each decorator type’s minimum distance to remove crowded placements'),
        ('DROP','Drop to Floor','Cast down from the offset ray start'),('RAISE','Raise to Floor','Cast up from the offset ray start'),
        ('REAPPLY','Reapply Tag Settings','Reapply checked properties from each decorator type')))
    distance:bpy.props.FloatProperty(name='Floor Search Distance',default=2.,min=.001,max=5000.)
    floor_offset:bpy.props.FloatProperty(name='Ray Start Offset',default=.1,min=-5000.,max=5000.,
        description='Height added to each placement before the brush casts ten game units up or down')
    global_up:bpy.props.BoolProperty(name='Use Global Up',default=False)
    thin_entire_scope:bpy.props.BoolProperty(name='Entire Scope',default=False,
        description='Apply Thin, Reapply, Raise or Drop throughout the active set, palette, or all sets')
    __annotations__.update({name:bpy.props.BoolProperty(name=label,default=True) for name,label in (
        ('reapply_hover','Hover'),('reapply_orientation','Orientation'),('reapply_scale','Scale'),
        ('reapply_motion','Motion'),('reapply_color','Color'),('reapply_ground','Ground Tint'))})
    strength:bpy.props.FloatProperty(name='Strength',default=1.,min=0.,max=1.,subtype='FACTOR')
    tint:bpy.props.FloatVectorProperty(name='Color',size=3,subtype='COLOR',default=(1.,1.,1.),min=0.,max=1.)
    motion:bpy.props.FloatProperty(name='Motion',default=1.,min=0.,max=1.,subtype='FACTOR')
    ground:bpy.props.FloatProperty(name='Ground Tint',default=1.,min=0.,max=1.,subtype='FACTOR')
    scale_delta:bpy.props.FloatProperty(name='Scale Step',default=.1,min=0.,max=1000.)
    angle:bpy.props.FloatProperty(name='Rotation Step',default=pi/12,subtype='ANGLE')
    angle_snap:bpy.props.FloatProperty(name='Angle Snap',default=0.,min=0.,max=2*pi,subtype='ANGLE')
    clamp_scale:bpy.props.BoolProperty(name='Clamp to Type Scale',default=False)


class NWO_OT_ScenarioDecoratorBrush(bpy.types.Operator):
    bl_idname='nwo.scenario_decorator_brush'
    bl_label='Decorator Brush Stroke'
    bl_description='Paint or adjust decorators in Live View. Release to apply, Esc to cancel. Shift reverses supported mouse brushes while held'
    bl_options={'REGISTER','UNDO'}
    erase:bpy.props.BoolProperty(default=False,options={'HIDDEN'})
    adjust:bpy.props.BoolProperty(default=False,options={'HIDDEN'})
    from_tool:bpy.props.BoolProperty(default=False,options={'HIDDEN','SKIP_SAVE'})

    @classmethod
    def poll(cls,context):
        from .. import game_view
        d=decorators.draft_for(context.scene);view=game_view._live
        return bool(_active_stroke is None and context.mode=='OBJECT' and workspaces.mode(context.workspace)=='DRESSING' and d and d.collection
                    and view and view.session.process.image.profile.tool=='sapien' and view.camera_source=='BLENDER'
                    and context.scene == view.scene and context.window == view.window and context.area == view.area
                    and view.frame is not None and not view.suspended and view.sapien_sync is not None
                    and not getattr(view.session,'script_compile_busy',False)
                    and not getattr(view,'placing',False) and not view.undoing)

    def invoke(self,context,event):
        global _active_stroke
        from .. import game_view
        self.owns=False;self.future=None;self.timer=None;self.project_future=None;self.projection_status=None;self.preview=None
        self.calculation_cancel=None
        self.camera_wait_started = None
        self.finished = False
        try:
            from .decorator_brush_tool import active, suspend
            suspend(context)
            self.view=game_view._live;self.draft=decorators.draft_for(context.scene);d=self.draft
            if (self.view.sapien_sync.root/self.view.sapien_sync.source).resolve()!=Path(d.source).resolve():
                raise ValueError('Set Dressing and Live View must show the same scenario.')
            info = self.view.session.info()
            if info.state != 'connected' or info.connections != self.view.connections:
                raise ValueError('Wait for Sapien to reconnect before painting.')
            self.map_token = info.connections, self.view.map
            self.snapshot=decorators.StrokeSnapshot()
            self.before=decorators.collect(context,d,snapshot=self.snapshot).after
            props=context.scene.nwo_decorator_brush;self.weights={}
            self.bindings=tuple(getattr(props,'binding_'+name) for name,label in bindings.SLOTS)
            self.command='';self.precise=False;self.precision_done=False;self.precision_pixel=None
            self.stroke_button=event.type if self.from_tool else 'LEFTMOUSE'
            if self.from_tool:
                self.command=getattr(props,'binding_'+bindings.slot(event.type,event.ctrl,event.alt))
                if self.command in {'UNSUPPORTED','DENSITY_SMOOTH'}:
                    raise ValueError('This saved brush command is inactive in Reach. Choose another mouse binding.')
                self.erase=self.command in {'AIR_ERASE','ERASE','PRECISE_DELETE'}
                self.adjust=not self.erase and self.command not in {'PAINT','PRECISE_ADD'}
                self.precise=self.command in {'PRECISE_ADD','PRECISE_DELETE'}
            if (self.erase or self.adjust) and props.all_sets:self.weights={s.uid:1 for s in self.before.sets}
            elif props.source=='PALETTE':
                if not 0<=d.palette_index<len(self.before.palette):raise ValueError('Choose a decorator brush palette first.')
                palette=self.before.palette[d.palette_index]
                for uid,weight in zip(palette.sets,palette.weights):
                    if uid and weight>0:self.weights[uid]=self.weights.get(uid,0)+weight
            elif 0<=d.set_index<len(self.before.sets):self.weights[self.before.sets[d.set_index].uid]=1
            if not self.weights:raise ValueError('Choose a decorator set or a brush palette with positive weights.')
            self.selected_set=self.before.sets[d.set_index].uid if props.source=='SET' and 0<=d.set_index<len(self.before.sets) else ''
            self.selected_palette=self.before.palette[d.palette_index].uid if props.source=='PALETTE' and 0<=d.palette_index<len(self.before.palette) else ''
            if props.kind not in {item[0] for item in type_choices(props,context)}:raise ValueError('Choose a valid decorator type for the selected set.')
            self.kinds={self.selected_set:int(props.kind)} if self.selected_set and props.kind!='ALL' else None
            self.metadata={s.uid:decorators.types(d.tags_root,s.path) for s in self.before.sets if s.uid in self.weights}
            self.seed,self.minimum_distance=props.seed,props.minimum_distance
            self.adjustment=self.command if self.adjust and self.from_tool else props.adjustment
            self.floor_offset,self.global_up=props.floor_offset,props.global_up
            self.thin_entire_scope=props.thin_entire_scope
            self.reapply_flags=sum(1<<i for i,name in enumerate(reapply.FIELDS) if getattr(props,'reapply_'+name))
            self.shape,self.feather,self.opacity=props.shape,props.feather,props.strength
            self.all_sets = props.all_sets
            self.floating_depth=props.floating_depth
            if self.shape=='FLOATING' and self.adjust and self.adjustment in {'DROP','RAISE'}:
                raise ValueError('Use a surface brush shape for floor projection, as in Sapien.')
            self.adjust_options=dict(factor=props.size,tint=tuple(props.tint),motion=props.motion,ground=props.ground,strength=props.strength,seed=props.seed,
                                     shape=props.shape,feather=props.feather,scale_delta=props.scale_delta,angle=props.angle,angle_snap=props.angle_snap,clamp_scale=props.clamp_scale)
            self.style=('AIRBRUSH' if self.command=='PAINT' else 'POINT') if self.from_tool else props.style
            self.scatter = Random(props.seed)
            self.airbrush = kernel.AirbrushClock(self.opacity) if not self.erase and not self.adjust and self.style == 'AIRBRUSH' else None
            self.air_pixel = self.air_origin = None
            self.attempts = 0
            self.timed = self.command in timed.COMMANDS
            self.stroke = (timed.TimedStroke(self.command, self.opacity) if self.timed
                           else brush.Stroke(props.spacing, props.seed, scale=props.size))
            self.radius=props.radius
            self.scene,self.window,self.workspace=context.scene,context.window,context.workspace
            self.camera=self.view.last_text;self.dragging=self.released=False;self.pending=self.previous=None
            self.source,self.draft_layout=d.source,d.layout_stamp
            self.region, self.area = self.view.region, self.view.area
            self.tool_owned = self.from_tool and active(context)
            self.manager = context.window_manager
            self.timer=self.manager.event_timer_add(.03,window=context.window)
            self.owns=True;self.view.placing=True;_active_stroke=self
            self.window.cursor_modal_set('PAINT_CROSS');self.manager.modal_handler_add(self)
            from .decorator_brush_preview import Preview
            self.preview=Preview(self)
            self.workspace.status_text_set('Release to apply; Esc cancels' if self.from_tool else 'Drag Left Mouse to adjust decorators; Esc cancels' if self.adjust else 'Drag Left Mouse to erase decorators; Esc cancels' if self.erase else 'Drag Left Mouse to paint decorators; Esc cancels')
            if self.from_tool:return self.modal(context,event)
            return {'RUNNING_MODAL'}
        except (OSError,ValueError,RuntimeError,ReferenceError) as exc:
            self.finish(context);self.report({'WARNING'},str(exc));return {'CANCELLED'}

    # Share capture timing, depth-edge rejection, release/cancel and cleanup
    # with decal strokes; only the confirmed draft mutation differs.
    def modal(self,context,event):
        if self.finished:
            self.remove_timer()
            return {'CANCELLED'}
        try:
            return self.handle_event(context, event)
        except _AwaitBrushCamera:
            return {'RUNNING_MODAL'}
        except (OSError, ValueError, RuntimeError, ReferenceError, CancelledError) as exc:
            self.finish(context)
            if str(exc): self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}

    def handle_event(self, context, event):
        from .decorator_brush_tool import active
        if (self.view.suspended or context.window != self.window or self.view.area != self.area
                or self.view.region != self.region or (self.tool_owned and not active(context))):
            self.finish(context)
            return {'CANCELLED'}
        if event.type == 'TIMER' and getattr(event, 'timer', self.timer) != self.timer:
            return {'RUNNING_MODAL'}
        if self.released and event.type == self.stroke_button:
            return {'RUNNING_MODAL'}
        if self.from_tool and event.type in {'LEFTMOUSE','RIGHTMOUSE'}:
            if event.type!=self.stroke_button:
                if event.value=='PRESS':self.finish(context);return {'CANCELLED'}
                return {'RUNNING_MODAL'}
            event=BrushEvent(event,'LEFTMOUSE')
            if self.precise and self.precision_pixel is None:
                self.precision_pixel=event.mouse_x-self.view.region.x,event.mouse_y-self.view.region.y
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS' and not self.dragging and not self.released:
            sampler = live_sampler(context)
            if sampler is not None:
                sampler.begin_stroke()
        if not self.timed and event.type=='LEFTMOUSE' and event.value=='PRESS' and not self.dragging and not self.released and self.adjust and getattr(event,'shift',False):
            if self.adjustment in {'SCALE_ADD','SCALE_SUBTRACT'}:
                self.adjustment='SCALE_SUBTRACT' if self.adjustment=='SCALE_ADD' else 'SCALE_ADD'
            elif self.adjustment=='SCALE':self.adjust_options['factor']=1/self.adjust_options['factor']
            elif self.adjustment=='LOCAL_ROTATION':self.adjust_options['angle']=-self.adjust_options['angle']
        if self.airbrush is not None:
            self.airbrush_event(event)
        if self.timed:
            self.timed_event(event)
        result=decal_brush.NWO_OT_ScenarioDecalBrush.modal(self,context,event)
        if self.airbrush is not None and event.type in {'LEFTMOUSE', 'MOUSEMOVE'}:
            self.pending = self.air_pixel if self.attempts else None
        if self.timed and event.type != 'TIMER':
            self.pending = self.stroke.requests[-1][0] if self.stroke.requests else None
        if result=={'RUNNING_MODAL'} and self.preview is not None:
            if event.type in {'MOUSEMOVE','LEFTMOUSE'}:
                r=self.view.region;p=event.mouse_x-r.x,event.mouse_y-r.y
                self.preview.move(p if 0<=p[0]<r.width and 0<=p[1]<r.height else None)
            if event.type=='LEFTMOUSE' and event.value=='PRESS':self.preview.cancel_query()
            if event.type=='TIMER' and not self.dragging and not self.released and self.pending is None:
                with context.temp_override(area=self.view.area,region=self.view.region):self.preview.tick(context)
        return result
    cancel=decal_brush.NWO_OT_ScenarioDecalBrush.cancel

    def remove_timer(self):
        if self.timer is not None:
            try: self.manager.event_timer_remove(self.timer)
            except (ReferenceError, RuntimeError, ValueError): pass
            self.timer = None

    def finish(self, context, *, retire_on_event=False):
        global _active_stroke
        # External cancellation releases resources immediately. Keep the timer
        # until its next event so Blender wakes and removes the modal handler
        # even when the mouse remains stationary.
        if not retire_on_event:
            self.remove_timer()
        if self.finished:
            return
        self.finished = True
        self.snapshot = None
        if self.preview is not None:
            try: self.preview.close()
            except (ReferenceError, RuntimeError, ValueError): pass
            self.preview = None
        if self.calculation_cancel is not None:self.calculation_cancel.set()
        if self.project_future is not None:self.project_future.cancel();self.project_future=None
        if self.future is not None:self.future.cancel();self.future=None
        if _active_stroke is self:
            _active_stroke = None
        if self.owns:
            self.view.placing = False
            self.owns = False
            try: self.window.cursor_modal_restore()
            except (ReferenceError, RuntimeError): pass
            try: self.workspace.status_text_set(None)
            except (ReferenceError, RuntimeError): pass

    def draft_changed(self):
        return self.draft.source != self.source or self.draft.layout_stamp != self.draft_layout

    def airbrush_event(self, event):
        if event.type not in {'LEFTMOUSE', 'MOUSEMOVE'}:
            return
        now = time.monotonic()
        region = self.region
        pixel = event.mouse_x - region.x, event.mouse_y - region.y
        inside = 0 <= pixel[0] < region.width and 0 <= pixel[1] < region.height
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS' and not self.dragging and not self.released:
            self.air_pixel = self.air_origin = pixel if inside else None
            self.airbrush.start(now, inside=inside)
        elif self.dragging:
            self.airbrush.advance(now, inside=self.air_pixel is not None)
            if inside:
                self.air_pixel = pixel
            elif event.value != 'RELEASE':
                self.air_pixel = self.air_origin = None
                self.attempts = 0
                self.airbrush.credit = 0.
                self.previous = None
            if event.type == 'LEFTMOUSE' and event.value == 'RELEASE':
                self.airbrush.stop()

    def timed_event(self, event):
        if event.type not in {'LEFTMOUSE', 'MOUSEMOVE', 'LEFT_SHIFT', 'RIGHT_SHIFT'}:
            return
        now = time.monotonic()
        reverse = bool(getattr(event, 'shift', False))
        if event.type in {'LEFT_SHIFT', 'RIGHT_SHIFT'}:
            if self.dragging:
                self.stroke.move(now, self.stroke.pixel, reverse)
            return
        region = self.region
        pixel = event.mouse_x - region.x, event.mouse_y - region.y
        if not (0 <= pixel[0] < region.width and 0 <= pixel[1] < region.height):
            pixel = None
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS' and not self.dragging:
            self.stroke.start(now, pixel, reverse)
        elif self.dragging and event.type == 'LEFTMOUSE' and event.value == 'RELEASE':
            self.stroke.stop(now)
        elif self.dragging:
            self.stroke.move(now, pixel, reverse)

    def tick_stroke(self,context):
        info = self.view.session.info()
        if info.state != 'connected' or (info.connections, self.view.map) != self.map_token:
            raise ValueError('The game connection or map changed; start the stroke again.')
        if self.timed and (self.dragging or self.released):
            self.stroke.advance(time.monotonic())
            self.pending = self.stroke.requests[-1][0] if self.stroke.requests else None
        if self.airbrush is not None and (self.dragging or self.released):
            self.airbrush.advance(time.monotonic(), inside=self.dragging and self.air_pixel is not None)
            self.attempts = min(self.airbrush.MAX_ATTEMPTS, self.attempts + self.airbrush.take())
            self.pending = self.air_pixel if self.attempts else None

    def sample_path(self, context, surfaces, frame, start, end):
        from .. import game_view_placement as placement
        from ...game.game_view_display import display_rect
        # Test the camera before consuming clicks, airbrush attempts or timed samples.
        left, bottom, right, top = display_rect(context.area, context.region, context.window_manager)
        try:
            placement.surface_uv(context, frame, ((left + right) / 2, (bottom + top) / 2))
        except placement.SurfaceCameraPending:
            now = time.monotonic()
            if self.camera_wait_started is None:
                self.camera_wait_started = now
                self.workspace.status_text_set('Waiting for the game camera to match the brush')
            if now - self.camera_wait_started >= 1.5:
                raise ValueError('The game camera did not settle. Wait for it to stop moving and repeat this stroke.') from None
            raise _AwaitBrushCamera from None
        self.camera_wait_started = None
        if self.timed:
            for pixel, reverse, count in self.stroke.take():
                try:
                    hit = self.hit(context, surfaces, frame, pixel)
                except ValueError:
                    continue
                if self.preview is not None:
                    self.preview.update(hit)
                self.stroke.add(hit.position, hit.normal, reverse, count)
            return
        if self.airbrush is None:
            return decal_brush.NWO_OT_ScenarioDecalBrush.sample_path(self, context, surfaces, frame, start, end)
        attempts, self.attempts = self.attempts, 0
        for index in range(1, attempts + 1):
            if self.air_origin is not None:
                pixel, self.air_origin = self.air_origin, None
            else:
                pixel = tuple(a + (b - a) * index / attempts for a, b in zip(start, end))
            try: self.add_surface(context, surfaces, frame, pixel)
            except ValueError: continue

    def frame_future(self):
        if self.shape!='FLOATING':return decal_brush.NWO_OT_ScenarioDecalBrush.frame_future(self)
        if self.view.frame is None or time.monotonic()-self.view.last_frame>.5:raise ValueError('Wait for a fresh game camera frame')
        result=Future();result.set_result((self.view.frame,self.view.last_frame));return result

    def surface_query(self,frame):
        return None if self.shape=='FLOATING' else decal_brush.NWO_OT_ScenarioDecalBrush.surface_query(self,frame)

    def hit(self,context,surfaces,frame,pixel):
        from .. import game_view_placement as placement
        uv=placement.surface_uv(context,frame,pixel)
        if self.shape!='FLOATING':return surfaces.at(uv)
        from ...game.game_view_geometry import view_plane_point
        from ...game.game_view_surfaces import Hit
        return Hit(view_plane_point(frame[6],uv,self.floating_depth),(0.,0.,1.))

    def add_surface(self,context,surfaces,frame,pixel):
        from .. import game_view_placement as placement
        from ...coordinate_system import CoordinateSystem
        from bpy_extras.view3d_utils import location_3d_to_region_2d
        from mathutils import Vector
        if self.precise and self.precision_done:return
        if self.precision_pixel is not None:pixel=self.precision_pixel
        hit=self.hit(context,surfaces,frame,pixel)
        if self.preview is not None:self.preview.update(hit)
        if self.erase or self.adjust or self.style=='POINT':
            if self.erase or self.adjust or self.precise or self.scatter.random()<self.opacity:self.stroke.add(hit.position,hit.normal)
            if self.precise:self.precision_done=True
            return
        cs=CoordinateSystem.from_scene(context.scene.nwo);normal=Vector(hit.normal)
        tangent=normal.cross(Vector((0,0,1)))
        if tangent.length<1e-5:tangent=Vector((1,0,0))
        else:tangent.normalize()
        bitangent=normal.cross(tangent);center=Vector(hit.position)
        # Surface shapes use actual depth for every accepted candidate. A
        # floating brush instead samples its explicit free-space volume.
        angle = self.scatter.random() * 2 * pi
        direction = tangent * cos(angle) + bitangent * sin(angle)
        if self.shape == 'FLOATING':
            distance = self.radius * self.scatter.random() ** (1/3)
            height = self.scatter.uniform(-1., 1.)
            direction = direction * sqrt(max(0., 1 - height * height)) + normal * height
        else:
            distance = self.radius * sqrt(self.scatter.random())
        weight = 1. if self.feather == 0 else min(1., (1 - distance / self.radius) / self.feather)
        # Paint rate controls attempt count. Feather alone controls the odds
        # at the edge, so lowering the paint rate isn't applied twice.
        if self.scatter.random() >= weight:
            return
        candidate = center + direction * distance
        if self.shape == 'FLOATING':
            self.stroke.add(candidate, hit.normal)
            return
        screen = location_3d_to_region_2d(context.region, context.region_data, cs.position(candidate, world_units=True))
        if screen is None:
            return
        sample = surfaces.at(placement.surface_uv(context, frame, screen))
        delta = Vector(sample.position) - center
        if float(kernel.brush_distance(delta, normal, self.shape)) <= self.radius:
            self.stroke.add(sample.position, sample.normal)

    def apply_stroke(self,context):
        from ...game import sapien_sync_native as native
        session = self.view.session
        if self.project_future is not None and not self.project_future.done():
            if self.projection_status:self.workspace.status_text_set(self.projection_status[0])
            return False
        if (session.info().connections, native.model_context(session.process)) != self.map_token:
            raise ValueError('The game map changed; start the stroke again.')
        if self.timed:
            after = timed.apply_timed(self.before, self.stroke.samples, self.metadata, self.radius, self.weights, self.command,
                                     strength=self.opacity, shape=self.shape, feather=self.feather,
                                     tint=self.adjust_options['tint'], angle_snap=self.adjust_options['angle_snap'],
                                     clamp_scale=self.adjust_options['clamp_scale'])
            selected = None
        elif self.adjust and self.adjustment in {'DROP','RAISE'}:
            if self.project_future is None:
                from .decorator_projection import project
                self.projection_status=['Finding affected decorators; Esc cancels']
                self.project_future,self.calculation_cancel=calculate_async(
                    project,'Foundry Project Decorator Brush',session,self.map_token,self.before,tuple(self.stroke.samples),
                    self.metadata,self.radius,self.weights,self.adjustment,self.floor_offset,shape=self.shape,
                    entire_scope=self.thin_entire_scope,flags=self.reapply_flags|1,seed=self.seed,
                    global_up=self.global_up,progress=self.projection_status)
                return False
            after,found,total=self.project_future.result()
            if found!=total:self.report({'INFO'},f'Projected {found:,} of {total:,} decorators')
            self.project_future=None;selected=None
        elif self.adjust and self.adjustment in {'THIN','REAPPLY'}:
            if self.project_future is None:
                args = self.before, tuple(self.stroke.samples), self.metadata, self.radius, self.weights
                options = dict(shape=self.shape,entire_scope=self.thin_entire_scope)
                if self.adjustment=='THIN':
                    action,message=kernel.thin,'Checking decorator spacing'
                else:
                    action,message=reapply.apply,'Reapplying decorator type settings'
                    options.update(flags=self.reapply_flags,seed=self.seed)
                self.project_future,self.calculation_cancel=calculate_async(action,'Foundry Decorator Brush',*args,**options)
                self.workspace.status_text_set(message+'; Esc cancels')
                return False
            after=self.project_future.result()
            self.project_future=None
            selected=None
        elif self.adjust:
            after=kernel.adjust(self.before,self.stroke.samples,self.metadata,self.radius,self.weights,self.adjustment,**self.adjust_options)
            selected=None
        elif self.erase:
            if self.command=='PRECISE_DELETE':
                after=kernel.precise_delete(self.before,self.stroke.samples[0],self.metadata,self.weights,shape=self.shape)
            else:
                hard=self.command=='ERASE'
                after=kernel.erase(self.before,self.stroke.samples,self.metadata,self.radius,self.weights,
                                   shape=self.shape,feather=0. if hard else self.feather,strength=1. if hard else self.opacity,seed=self.seed)
            selected=None
        else:
            if self.project_future is None:
                self.project_future,self.calculation_cancel=calculate_async(
                    kernel.paint,'Foundry Paint Decorators',self.before,tuple(self.stroke.samples),self.metadata,self.weights,
                    seed=self.seed,minimum_distance=self.minimum_distance,kinds=self.kinds,shape=self.shape)
                self.workspace.status_text_set('Placing decorators. Esc cancels')
                return False
            additions=self.project_future.result()
            self.project_future=None
            after,selected=kernel.apply_paint(self.before,additions,
                lambda s,count:decorators.next_ids(context.scene,self.draft,s.uid,count,s.ids))
        group=bytearray(bindings.write(after.group,self.bindings));struct.pack_into('<f',group,24,self.radius)
        struct.pack_into('<f',group,28,1-self.feather)
        group[35]=kernel.SHAPES.index(self.shape)
        group[34]=(group[34]&~7)|int(self.adjust_options['clamp_scale'])|(2 if self.minimum_distance else 0)|(4 if self.all_sets else 0)
        struct.pack_into('<f',group,48,self.opacity)
        struct.pack_into('<f',group,68,degrees(self.adjust_options['angle_snap']))
        struct.pack_into('<i',group,44,self.kinds[self.selected_set] if self.kinds else -1)
        if self.adjust and self.adjustment=='TINT':struct.pack_into('<3f',group,52,*self.adjust_options['tint'])
        if self.adjust and self.adjustment in {'THIN','REAPPLY','DROP','RAISE'}:
            group[32]=(group[32]&~64)|(64 if self.thin_entire_scope else 0)
        if self.adjust and self.adjustment in {'DROP','RAISE','REAPPLY'}:
            group[32]=(group[32]&192)|self.reapply_flags
        if self.adjust and self.adjustment in {'DROP','RAISE'}:
            group[34]=(group[34]&~8)|(8 if self.global_up else 0)
            struct.pack_into('<f',group,64,self.floor_offset)
        after=replace(after, group=bytes(group), current_set=self.selected_set, current_palette=self.selected_palette)
        decorators.commit(context,after,selected,expected=self.before,snapshot=self.snapshot,brush_stroke=True)


class NWO_OT_ApplyDecoratorStrokes(bpy.types.Operator):
    bl_idname = 'nwo.apply_decorator_strokes'
    bl_label = 'Update Decorators Now'
    bl_description = 'Submit all finished Blender strokes to Sapien immediately'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        sampler = live_sampler(context)
        return bool(sampler and sampler.queued_strokes)

    def execute(self, context):
        live_sampler(context).flush_strokes()
        return {'FINISHED'}


def draw(layout,context):
    box=layout.box();box.label(text='Decorator Brush',icon='BRUSH_DATA')
    p=context.scene.nwo_decorator_brush
    row=box.row(align=True);row.enabled=context.mode=='OBJECT'
    row.operator('wm.tool_set_by_id',text='Brush Tool',icon='BRUSH_DATA').name='nwo.decorator_brush_tool'
    row.operator('nwo.scenario_decorator_brush',text='Paint',icon='BRUSH_DATA')
    row.operator('nwo.scenario_decorator_brush',text='Erase',icon='BRUSH_DATA').erase=True
    if context.mode!='OBJECT':box.label(text='Exit Edit Mode to paint surface strokes.')
    if p.live_updates == 'PAUSE':
        sampler = live_sampler(context)
        if sampler and sampler.queued_strokes:
            count = sampler.queued_strokes
            box.operator('nwo.apply_decorator_strokes', text=f"Update Now · {count} {'Stroke' if count == 1 else 'Strokes'}",
                         icon='FILE_REFRESH')
    box.prop(p,'source')
    if p.source=='SET':box.prop(p,'kind')
    box.prop(p,'expanded',icon='TRIA_DOWN' if p.expanded else 'TRIA_RIGHT',emboss=False)
    if p.expanded:
        box.prop(p,'live_updates')
        box.prop(p,'style');box.prop(p,'spacing');box.prop(p,'size');box.prop(p,'radius')
        box.prop(p,'shape');box.prop(p,'feather')
        if p.shape=='FLOATING':box.prop(p,'floating_depth')
        box.prop(p,'show_preview')
        box.prop(p,'strength',text='Paint Rate' if p.style=='AIRBRUSH' else 'Opacity');box.prop(p,'minimum_distance');box.prop(p,'all_sets');box.prop(p,'seed')
    box.prop(p,'mappings_expanded',icon='TRIA_DOWN' if p.mappings_expanded else 'TRIA_RIGHT',emboss=False)
    if p.mappings_expanded:draw_bindings(box,context)
    box=layout.box();row=box.row(align=True);row.prop(p,'adjustment',text='')
    row.operator('nwo.scenario_decorator_brush',text='Adjust',icon='BRUSH_DATA').adjust=True
    if p.adjustment in {'DROP','RAISE','REAPPLY'}:
        box.prop(p,'thin_entire_scope')
        if p.adjustment!='REAPPLY':box.prop(p,'floor_offset');box.prop(p,'global_up')
        box.label(text='Reapply from each type')
        for names in (('hover','orientation'),('scale','motion'),('color','ground')):
            row=box.row(align=True)
            for name in names:
                if name!='hover' or p.adjustment=='REAPPLY':row.prop(p,'reapply_'+name)
    elif p.adjustment=='THIN':box.prop(p,'thin_entire_scope')
    else:box.prop(p,'strength')
    if p.adjustment in {'TINT','MOTION','GROUND'}:box.prop(p,{'TINT':'tint','MOTION':'motion','GROUND':'ground'}[p.adjustment])
    elif p.adjustment in {'SCALE','SCALE_ADD','SCALE_SUBTRACT'}:
        box.prop(p,'size' if p.adjustment=='SCALE' else 'scale_delta');box.prop(p,'clamp_scale')
    elif p.adjustment in {'LOCAL_ROTATION','RANDOM_ROTATION','COMB'}:
        if p.adjustment=='LOCAL_ROTATION':box.prop(p,'angle')
        box.prop(p,'angle_snap')


def load_settings(context,cat):
    """Import native brush preferences without changing any authored data."""
    p=context.scene.nwo_decorator_brush;raw=cat.group
    for (name,label),command in zip(bindings.SLOTS,bindings.read(raw)):setattr(p,'binding_'+name,command)
    for offset,name in ((24,'radius'),(48,'strength')):
        value=struct.unpack_from('<f',raw,offset)[0]
        if isfinite(value) and (value>=0 if name=='strength' else value>0):setattr(p,name,value)
    floor_offset=struct.unpack_from('<f',raw,64)[0]
    if isfinite(floor_offset):p.floor_offset=floor_offset
    inner=struct.unpack_from('<f',raw,28)[0]
    if isfinite(inner) and 0<=inner<=1:p.feather=1-inner
    if raw[35]<len(kernel.SHAPES):p.shape=kernel.SHAPES[raw[35]]
    snap=struct.unpack_from('<f',raw,68)[0]
    if isfinite(snap) and snap>=0:p.angle_snap=radians(snap)
    p.clamp_scale=bool(raw[34]&1);p.minimum_distance=bool(raw[34]&2);p.all_sets=bool(raw[34]&4)
    p.global_up=bool(raw[34]&8)
    p.thin_entire_scope=bool(raw[32]&64)
    for i,name in enumerate(reapply.FIELDS):setattr(p,'reapply_'+name,bool(raw[32]&(1<<i)))
    tint=struct.unpack_from('<3f',raw,52)
    if all(isfinite(v) and 0<=v<=1 for v in tint):p.tint=tint
    kind=struct.unpack_from('<i',raw,44)[0]
    choices=type_choices(p,context)
    p.kind=str(kind) if any(v[0]==str(kind) for v in choices) else 'ALL'
    p.source='PALETTE' if cat.current_palette and not cat.current_set else 'SET'


def register():
    from .decorator_projection import NWO_OT_ProjectSelectedDecorators
    bpy.utils.register_class(NWO_DecoratorBrush);bpy.utils.register_class(NWO_OT_ScenarioDecoratorBrush)
    bpy.utils.register_class(NWO_OT_ProjectSelectedDecorators)
    bpy.utils.register_class(NWO_OT_ApplyDecoratorStrokes)
    bpy.types.Scene.nwo_decorator_brush=bpy.props.PointerProperty(type=NWO_DecoratorBrush)
    bpy.utils.register_class(NWO_OT_DecoratorBindingsApply)
    for handlers in (bpy.app.handlers.load_pre,bpy.app.handlers.undo_pre,bpy.app.handlers.redo_pre):
        handlers.append(before_history_or_load)
    from . import decorator_brush_tool
    decorator_brush_tool.register()


def unregister():
    from .decorator_projection import NWO_OT_ProjectSelectedDecorators
    from . import decorator_brush_tool
    cancel_stroke(retire_on_event=False)
    for handlers in (bpy.app.handlers.load_pre,bpy.app.handlers.undo_pre,bpy.app.handlers.redo_pre):
        handlers.remove(before_history_or_load)
    decorator_brush_tool.unregister()
    bpy.utils.unregister_class(NWO_OT_DecoratorBindingsApply)
    del bpy.types.Scene.nwo_decorator_brush
    bpy.utils.unregister_class(NWO_OT_ApplyDecoratorStrokes)
    bpy.utils.unregister_class(NWO_OT_ProjectSelectedDecorators)
    bpy.utils.unregister_class(NWO_OT_ScenarioDecoratorBrush);bpy.utils.unregister_class(NWO_DecoratorBrush)
    type_items.cache_clear()


class BrushEvent:
    def __init__(self,event,kind):self.event=event;self.type=kind
    def __getattr__(self,name):return getattr(self.event,name)


def draw_bindings(layout,context):
    p=context.scene.nwo_decorator_brush
    for names in (('left','right'),('ctrl_left','ctrl_right'),('alt_left','alt_right')):
        row=layout.column(align=True)
        for name in names:row.prop(p,'binding_'+name)
    commands={getattr(p,'binding_'+name) for name,label in bindings.SLOTS}
    if commands&{'THIN','REAPPLY','DROP','RAISE'}:
        layout.prop(p,'thin_entire_scope')
    if commands&{'DROP','RAISE'}:layout.prop(p,'floor_offset')
    layout.operator('nwo.decorator_brush_bindings_apply',icon='CHECKMARK')


class NWO_OT_DecoratorBindingsApply(bpy.types.Operator):
    bl_idname='nwo.decorator_brush_bindings_apply'
    bl_label='Apply Mouse Bindings'
    bl_description='Update the Blender scenario draft; Save Scenario Tag writes these bindings to disk'
    bl_options={'UNDO'}

    @classmethod
    def poll(cls,context):
        d=decorators.draft_for(context.scene)
        return bool(context.mode=='OBJECT' and workspaces.mode(context.workspace)=='DRESSING' and d and d.collection)

    def execute(self,context):
        try:
            d=decorators.draft_for(context.scene);cat=decorators.collect(context,d).after
            values=tuple(getattr(context.scene.nwo_decorator_brush,'binding_'+name) for name,label in bindings.SLOTS)
            decorators.commit(context,replace(cat,group=bindings.write(cat.group,values)),expected=cat)
            return {'FINISHED'}
        except (OSError,ValueError,RuntimeError) as exc:self.report({'WARNING'},str(exc));return {'CANCELLED'}
