"""Transient brush cages; no authoring objects, point scans or idle depth queries."""
import time
from concurrent.futures import CancelledError
import bpy
import gpu
from gpu_extras.batch import batch_for_shader

from ...coordinate_system import CoordinateSystem
from ...tags.scenario_decorator_brush import footprint


class Preview:
    def __init__(self,owner):
        self.owner=owner;self.pixel=None;self.future=None;self.next_query=0.;self.dirty=False
        self.center=self.normal=self.key=None;self.batches=();self.shader=None;self.error=''
        self.handle=bpy.types.SpaceView3D.draw_handler_add(self.draw,(),'WINDOW','POST_VIEW')

    def cancel_query(self):
        if self.future is not None:self.future.cancel();self.future=None

    def close(self):
        self.cancel_query()
        if self.handle is not None:
            bpy.types.SpaceView3D.draw_handler_remove(self.handle,'WINDOW');self.handle=None
        try:self.owner.view.area.tag_redraw()
        except ReferenceError:pass

    def move(self,pixel):
        if self.pixel!=pixel:self.dirty=True
        self.pixel=pixel
        if pixel is None:
            self.center=None;self.cancel_query();self.owner.view.area.tag_redraw()

    def update(self,hit):
        self.center,self.normal=hit.position,hit.normal;self.error=''
        self.owner.view.area.tag_redraw()

    def tick(self,context):
        owner=self.owner
        if self.pixel is None or not context.scene.nwo_decorator_brush.show_preview or not (self.dirty or self.future is not None):return
        if self.future is None:
            if time.monotonic()<self.next_query:return
            self.next_query=time.monotonic()+.08
            try:self.future=owner.frame_future()
            except (OSError,ValueError,RuntimeError) as exc:self.error=str(exc);return
        if not self.future.done():return
        future,self.future=self.future,None
        try:
            frame,stamp=future.result()
            if time.monotonic()-stamp<.5:
                self.update(owner.hit(context,owner.surface_query(frame),frame,self.pixel));self.dirty=False
        except (OSError,ValueError,RuntimeError,CancelledError) as exc:
            self.error=str(exc)
            # The live camera can lag a newly positioned Blender view. Retry
            # that transient state without requiring another mouse movement;
            # sky and uncertain depth edges wait for a different cursor pixel.
            self.dirty=isinstance(exc,CancelledError) or self.error.startswith('Wait for ')
            self.center=None;owner.view.area.tag_redraw()

    def draw(self):
        owner=self.owner;ctx=bpy.context
        if (self.center is None or ctx.area!=owner.view.area or ctx.region!=owner.view.region
                or ctx.scene!=owner.scene or ctx.workspace!=owner.workspace
                or not ctx.scene.nwo_decorator_brush.show_preview or not ctx.space_data.overlay.show_overlays):return
        key=(self.center,self.normal,owner.radius,owner.shape,owner.feather,ctx.scene.nwo.scale,ctx.scene.nwo.forward_direction)
        if key!=self.key:
            cs=CoordinateSystem.from_scene(ctx.scene.nwo)
            outer,inner=footprint(self.center,self.normal,owner.radius,owner.shape,owner.feather)
            if self.shader is None:self.shader=gpu.shader.from_builtin('POLYLINE_UNIFORM_COLOR')
            self.batches=tuple(batch_for_shader(self.shader,'LINES',{'pos':tuple(cs.position(p,world_units=True) for p in lines)}) if lines else None
                               for lines in (outer,inner));self.key=key
        depth,mask,blend=gpu.state.depth_test_get(),gpu.state.depth_mask_get(),gpu.state.blend_get()
        try:
            gpu.state.depth_test_set('LESS_EQUAL');gpu.state.depth_mask_set(False);gpu.state.blend_set('ALPHA')
            self.shader.bind();self.shader.uniform_float('viewportSize',gpu.state.viewport_get()[2:]);self.shader.uniform_float('lineWidth',1.5)
            color=(1.,.3,.2) if owner.erase else (1.,.75,.2) if owner.adjust else (.3,.8,1.)
            for batch,alpha in zip(self.batches,(.9,.35)):
                if batch:self.shader.uniform_float('color',(*color,alpha));batch.draw(self.shader)
        finally:
            gpu.state.depth_test_set(depth);gpu.state.depth_mask_set(mask);gpu.state.blend_set(blend)
