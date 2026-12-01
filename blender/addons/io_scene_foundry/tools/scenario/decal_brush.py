"""One-undo decal paint/erase strokes against the captured game surface."""
from dataclasses import replace
from pathlib import Path
import time
from uuid import uuid4
import bpy
from mathutils import Quaternion, Vector

from ...tags import scenario_brush as brush
from ...tags import scenario_decals as tags
from . import decals, workspaces


class NWO_DecalBrush(bpy.types.PropertyGroup):
    spacing: bpy.props.FloatProperty(name='Spacing', default=.5, min=.01, max=100.)
    size: bpy.props.FloatProperty(name='Scale', default=1., min=.001, max=1000.)
    radius: bpy.props.FloatProperty(name='Erase Radius', default=.75, min=.01, max=100.)
    angle: bpy.props.FloatProperty(name='Roll', subtype='ANGLE')
    angle_jitter: bpy.props.FloatProperty(name='Roll Variation', subtype='ANGLE', min=0, max=3.14159265)
    scale_jitter: bpy.props.FloatProperty(name='Scale Variation', subtype='PERCENTAGE', min=0., max=99.)
    seed: bpy.props.IntProperty(name='Seed', default=0, min=0)
    palette_only: bpy.props.BoolProperty(name='Erase Selected Palette Only', default=True)


class NWO_OT_ScenarioDecalBrush(bpy.types.Operator):
    bl_idname = 'nwo.scenario_decal_brush'
    bl_label = 'Paint Decals on Game Surfaces'
    bl_description = 'Drag a stroke over visible game geometry; release to apply, or Esc to discard the entire stroke'
    bl_options = {'REGISTER', 'UNDO'}
    erase: bpy.props.BoolProperty(default=False, options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        from .. import game_view
        d = decals.draft_for(context.scene); view = game_view._live
        return bool(workspaces.mode(context.workspace) == 'DRESSING' and d and d.collection and view
                    and view.session.process.image.profile.tool == 'sapien' and view.camera_source == 'BLENDER'
                    and not getattr(view,'placing',False) and not view.undoing)

    def invoke(self, context, event):
        from .. import game_view, game_view_placement as placement
        self.owns = False; self.future = None; self.timer = None
        try:
            self.view = game_view._live; self.draft = decals.draft_for(context.scene)
            self.before = decals.collect(context, self.draft).after
            d = self.draft
            self.palette = self.before.palette[d.palette_index].uid if 0 <= d.palette_index < len(self.before.palette) else ''
            if not self.erase and not self.palette: raise ValueError('Choose a decal palette tag first.')
            if (self.view.sapien_sync.root/self.view.sapien_sync.source).resolve() != Path(d.source).resolve():
                raise ValueError('Set Dressing and Live View must show the same scenario.')
            props = context.scene.nwo_decal_brush
            self.stroke = brush.Stroke(props.spacing, props.seed, props.angle, props.angle_jitter, props.size, props.scale_jitter*.01)
            self.radius,self.palette_only = props.radius,props.palette_only
            self.scene,self.window,self.workspace = context.scene,context.window,context.workspace
            self.camera = self.view.last_text; self.dragging = self.released = False; self.pending = None; self.previous = None
            self.source,self.draft_layout = d.source,d.layout
            self.map_token=self.view.session.info().connections,self.view.session.process.model_context()
            self.timer = context.window_manager.event_timer_add(.03, window=context.window)
            self.window.cursor_modal_set('PAINT_CROSS'); context.window_manager.modal_handler_add(self)
            self.owns = True; self.view.placing = True
            self.workspace.status_text_set('Drag Left Mouse to erase decals' if self.erase else 'Drag Left Mouse to paint decals; Esc cancels the stroke')
            return {'RUNNING_MODAL'}
        except (ValueError, RuntimeError, OSError) as exc:
            self.finish(context); self.report({'WARNING'},str(exc)); return {'CANCELLED'}

    def finish(self, context):
        if self.future is not None: self.future.cancel(); self.future = None
        if self.timer is not None: context.window_manager.event_timer_remove(self.timer); self.timer = None
        if self.owns:
            self.view.placing = False
            try: self.window.cursor_modal_restore(); self.workspace.status_text_set(None)
            except (ReferenceError, RuntimeError): pass
            self.owns = False

    def apply_stroke(self,context):
        if self.erase:
            eraser=brush.Eraser(self.stroke.samples,self.radius)
            def remove(r):
                x,y,z,w=r.rotation; normal=Quaternion((w,x,y,z))@Vector((0,0,1))
                return (not self.palette_only or r.palette==self.palette) and eraser.contains(r.position,normal)
            rows=tuple(r for r in self.before.rows if not remove(r))
        else:
            rows=(*self.before.rows,*(tags.Decal(uuid4().hex,self.palette,tuple(tags.f32(v) for v in s.position),tuple(tags.f32(v) for v in s.rotation),(tags.f32(s.scale),)*2) for s in self.stroke.samples))
        decals.commit(context,replace(self.before,rows=rows))

    def tick_stroke(self,context):
        if (self.view.session.info().state!='connected' or (self.view.session.info().connections,self.view.session.process.model_context())!=self.map_token):
            raise ValueError('The game map changed; start the stroke again.')

    def add_surface(self,context,surfaces,frame,pixel):
        from .. import game_view_placement as placement
        hit=surfaces.at(placement.surface_uv(context,frame,pixel))
        self.stroke.add(hit.position,hit.normal)

    def frame_future(self):
        from .. import game_view_placement as placement
        return placement.depth_frame(self.view)

    def surface_query(self,frame):
        from ...game.game_view_surfaces import Surfaces
        return Surfaces(frame)

    def draft_changed(self):
        return self.draft.source != self.source or self.draft.layout != self.draft_layout

    def sample_path(self, context, surfaces, frame, start, end):
        distance = max(abs(end[0] - start[0]), abs(end[1] - start[1]))
        steps = min(32, max(1, int(distance / 4)))
        first = 0 if not self.stroke.samples and start != end else 1
        for i in range(first, steps + 1):
            point = tuple(a + (b - a) * i / steps for a, b in zip(start, end))
            try:
                self.add_surface(context, surfaces, frame, point)
            except ValueError:
                continue  # Never paint across sky or depth edges.

    def modal(self, context, event):
        from .. import game_view
        try:
            if event.type in {'ESC','RIGHTMOUSE','WINDOW_DEACTIVATE'}: self.finish(context); return {'CANCELLED'}
            if (game_view._live is not self.view or self.view.undoing or self.view.camera_source != 'BLENDER'
                    or context.workspace != self.workspace or context.scene != self.scene or self.view.last_text != self.camera
                    or self.draft_changed()):
                raise ValueError('The view or set-dressing draft changed; start the stroke again.')
            region = self.view.region
            if event.type == 'LEFTMOUSE' and event.value == 'PRESS': self.dragging = True
            if self.dragging and event.type in {'MOUSEMOVE','LEFTMOUSE'}:
                pos = event.mouse_x-region.x,event.mouse_y-region.y
                if 0 <= pos[0] < region.width and 0 <= pos[1] < region.height:
                    # Preserve the initial click while the first coherent
                    # depth request is pending. Otherwise a short drag can
                    # collapse to its final pixel before any sample arrives.
                    if self.previous is None:self.previous=pos
                    self.pending = pos
            if event.type == 'LEFTMOUSE' and event.value == 'RELEASE' and self.dragging:
                self.dragging = False; self.released = True
            if event.type == 'TIMER':
                self.tick_stroke(context)
                if self.stroke.full:self.pending=None
                if self.future is None and self.pending is not None: self.future = self.frame_future()
                if self.future is not None and self.future.done():
                    frame,stamp = self.future.result(); self.future = None
                    if time.monotonic()-stamp < .5 and self.pending is not None:
                        surfaces = self.surface_query(frame); end = self.pending; start = self.previous or end
                        with context.temp_override(area=self.view.area,region=region):
                            self.sample_path(context, surfaces, frame, start, end)
                        self.previous,self.pending = end,None
                        limit=' (stroke limit reached)' if self.stroke.full else ''
                        self.workspace.status_text_set(f'{len(self.stroke.samples)} surface samples{limit}; release to apply, Esc to cancel')
                if self.released and self.pending is None and self.future is None:
                    if not self.stroke.samples: self.finish(context); return {'CANCELLED'}
                    if self.apply_stroke(context) is False:return {'RUNNING_MODAL'}
                    self.finish(context); return {'FINISHED'}
            return {'RUNNING_MODAL'}
        except (OSError, ValueError, RuntimeError, ReferenceError) as exc:
            self.finish(context); self.report({'WARNING'},str(exc)); return {'CANCELLED'}

    def cancel(self, context): self.finish(context)


def draw(layout, context):
    row = layout.row(align=True)
    row.operator('nwo.scenario_decal_brush',text='Paint',icon='BRUSH_DATA')
    row.operator('nwo.scenario_decal_brush',text='Erase',icon='BRUSH_DATA').erase=True
    p = context.scene.nwo_decal_brush
    box = layout.box(); box.prop(p,'spacing'); box.prop(p,'size'); box.prop(p,'radius')
    row = box.row(align=True); row.prop(p,'angle'); row.prop(p,'angle_jitter')
    box.prop(p,'scale_jitter'); box.prop(p,'seed'); box.prop(p,'palette_only')


def register():
    bpy.utils.register_class(NWO_DecalBrush); bpy.utils.register_class(NWO_OT_ScenarioDecalBrush)
    bpy.types.Scene.nwo_decal_brush=bpy.props.PointerProperty(type=NWO_DecalBrush)


def unregister():
    del bpy.types.Scene.nwo_decal_brush
    bpy.utils.unregister_class(NWO_OT_ScenarioDecalBrush); bpy.utils.unregister_class(NWO_DecalBrush)
