"""Interactive blend graph with bounded, continuous game-thread updates."""
from dataclasses import dataclass

import bpy

from .. import blend_pad
from ..game import object_blend


@dataclass
class Resources:
    operator: object
    wm: object
    window: object
    area: object
    space: object
    scene: object
    stream: object
    handler: object = None
    timer: object = None


_resources = None


def close(*, cancel=False):
    global _resources
    resources, _resources = _resources, None
    if resources is None:
        return
    if cancel:
        resources.stream.cancel()
    if resources.handler is not None:
        try: bpy.types.SpaceView3D.draw_handler_remove(resources.handler, 'WINDOW')
        except (ReferenceError, RuntimeError, ValueError): pass
    if resources.timer is not None:
        try: resources.wm.event_timer_remove(resources.timer)
        except (ReferenceError, RuntimeError, ValueError): pass
    try: resources.area.tag_redraw()
    except ReferenceError: pass


def active():
    if _resources is not None:
        r = _resources
        try:
            valid = (bool(r.operator.as_pointer()) and r.window in tuple(r.wm.windows)
                     and r.area in tuple(r.window.screen.areas) and r.area.type == 'VIEW_3D'
                     and r.area.spaces.active == r.space and r.window.scene == r.scene)
        except (ReferenceError, RuntimeError):
            valid = False
        if not valid:
            close(cancel=True)
    return _resources is not None


class NWO_OT_HaloScriptBlendPad(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_blend_pad'
    bl_label = 'Blend Screen Graph'
    bl_description = 'Drag inside the graph to change blend inputs. Hold Shift for finer control. Drag the title to move the panel; Enter or Esc closes and keeps the last point'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return context.area is not None and context.area.type == 'VIEW_3D'

    def execute(self, context):
        return self.invoke(context, None)

    def invoke(self, context, event):
        global _resources
        if active():
            _resources.operator.closing = True
            return {'FINISHED'}
        from . import haloscript, haloscript_blend as ui
        try:
            session, target, _, binding = ui._source(context)
            if haloscript._busy(session.pid):
                raise ValueError('Finish the current command before opening the graph')
            ui.sync(context, force=True)
            if ui._source(context)[3] != binding:
                raise ValueError('The animation target changed; reopen the graph')
            _, error = ui._loaded.get(binding, ('', 'Refresh blend screens first'))
            props = context.window_manager.nwo_haloscript.blend
            if error or props.screen == 'NONE':
                raise ValueError(error or 'Select a blend screen first')
            self.session, self.binding = session, binding
            self.channel, self.view = props.screen, props.view
            self.point = (props.horizontal, props.vertical)
            self.dragging = self.moving = self.closing = False
            self.drag_mouse = None
            self.position = None
            self.region = next(r for r in context.area.regions if r.type == 'WINDOW')
            stream = object_blend.BlendStream(session, target, self.channel, int(self.view))
            _resources = Resources(self, context.window_manager, context.window, context.area,
                                   context.space_data, context.scene, stream)
            import gpu
            self.shader = gpu.shader.from_builtin('UNIFORM_COLOR')
            _resources.handler = bpy.types.SpaceView3D.draw_handler_add(self.draw_overlay, (), 'WINDOW', 'POST_PIXEL')
            _resources.timer = context.window_manager.event_timer_add(object_blend.STREAM_INTERVAL, window=context.window)
            context.window_manager.modal_handler_add(self)
            context.area.tag_redraw()
            return {'RUNNING_MODAL'}
        except Exception as exc:
            close(cancel=True)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def rect(self):
        area = _resources.area if _resources is not None else bpy.context.area
        return blend_pad.rectangle(self.region.width, self.region.height,
                                   bounds=blend_pad.visible_bounds(area, self.region), position=self.position)

    def modal(self, context, event):
        if not active() or _resources.operator is not self:
            return {'CANCELLED'}
        from . import haloscript, haloscript_blend as ui
        r = _resources
        try:
            with context.temp_override(window=r.window, area=r.area):
                props = context.window_manager.nwo_haloscript.blend
                if ui._source(context)[3] != self.binding:
                    raise ValueError('Tool, animation, graph or blend screen changed; reopen the graph')
                if props.screen != self.channel or props.view != self.view:
                    self.channel, self.view = props.screen, props.view
                    r.stream.screen, r.stream.view = self.channel, int(self.view)
                    r.stream.sent = None
                consumed = False
                if event.type in {'ESC', 'RIGHTMOUSE', 'RET', 'NUMPAD_ENTER'} and event.value == 'PRESS':
                    self.closing, self.dragging, self.moving, consumed = True, False, False, True
                if not self.closing and event.type in {'LEFTMOUSE', 'MOUSEMOVE'}:
                    x, y = event.mouse_x-self.region.x, event.mouse_y-self.region.y
                    left, bottom, size = self.rect()
                    if event.type == 'LEFTMOUSE' and event.value == 'PRESS':
                        self.moving = blend_pad.in_header(self.rect(), x, y)
                        self.dragging = not self.moving and left <= x <= left+size and bottom <= y <= bottom+size
                        if self.moving:
                            self.grab_offset = (x-left, y-bottom)
                        elif self.dragging:
                            self.drag_mouse = (x, y)
                            if not getattr(event, 'shift', False):
                                props.horizontal, props.vertical = blend_pad.point(self.rect(), x, y)
                    if self.moving:
                        self.position = (x-self.grab_offset[0], y-self.grab_offset[1])
                        self.position = self.rect()[:2]
                        consumed = True
                    elif self.dragging:
                        # Relative movement keeps the current point steady when
                        # Shift changes and when a fine drag starts off the point.
                        dx, dy = x-self.drag_mouse[0], y-self.drag_mouse[1]
                        props.horizontal, props.vertical = blend_pad.drag_point(self.rect(),
                            (props.horizontal, props.vertical), dx, dy, fine=getattr(event, 'shift', False))
                        self.drag_mouse = (x, y)
                        consumed = True
                    if event.type == 'LEFTMOUSE' and event.value == 'RELEASE':
                        self.dragging = self.moving = False
                self.point = (props.horizontal, props.vertical)
                if event.type == 'TIMER' or self.closing:
                    if r.stream.tick(self.point, closing=self.closing, blocked=haloscript._busy(self.session.pid)):
                        close()
                        return {'FINISHED'}
                r.area.tag_redraw()
                return {'RUNNING_MODAL'} if consumed else {'PASS_THROUGH'}
        except Exception as exc:
            close(cancel=True)
            props = context.window_manager.nwo_haloscript
            props.result, props.result_session = str(exc)[:1024], str(self.session.pid)
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}

    def cancel(self, context):
        if _resources is not None and _resources.operator is self:
            close(cancel=True)

    def draw_overlay(self):
        if _resources is not None and _resources.operator is self and bpy.context.area == _resources.area:
            blend_pad.draw(self.shader, self.rect(), self.point, self.channel,
                           closing=self.closing, movable=True, fine_drag=True)
