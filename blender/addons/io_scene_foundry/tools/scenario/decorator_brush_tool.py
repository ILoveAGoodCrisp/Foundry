"""Persistent toolbar bindings; transient, read-only hover previews."""
import time
import bpy
from bpy.app.handlers import persistent
from . import decorator_brush as brush,workspaces
from .decorator_brush_preview import Preview

TOOL='nwo.decorator_brush_tool'
_requests={}
_hovers={}
_registered=False
NUMBER_KEYS = ('ZERO', 'ONE', 'TWO', 'THREE', 'FOUR', 'FIVE', 'SIX', 'SEVEN', 'EIGHT', 'NINE')


class NWO_OT_DecoratorBrushShortcut(bpy.types.Operator):
    bl_idname = 'nwo.decorator_brush_shortcut'
    bl_label = 'Adjust Decorator Brush'
    bl_options = {'INTERNAL'}

    setting: bpy.props.EnumProperty(items=(('RADIUS', 'Radius', ''), ('FEATHER', 'Feather', ''),
                                           ('RATE', 'Paint Rate', ''), ('PALETTE', 'Palette', '')))
    step: bpy.props.IntProperty()

    @classmethod
    def poll(cls, context):
        return brush.NWO_OT_ScenarioDecoratorBrush.poll(context) and active(context)

    def execute(self, context):
        props = context.scene.nwo_decorator_brush
        if self.setting == 'RADIUS':
            props.radius *= 1.2 ** self.step
        elif self.setting == 'FEATHER':
            props.feather += .05 * self.step
        elif self.setting == 'RATE':
            props.strength = self.step / 9
        else:
            draft = brush.decorators.draft_for(context.scene)
            if not 0 <= self.step < len(draft.palette):
                self.report({'INFO'}, 'Create a brush palette for that shortcut first.')
                return {'CANCELLED'}
            draft.palette_index = self.step
            props.source = 'PALETTE'
        for area in context.window.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()
        return {'FINISHED'}


class Hover:
    frame_future=brush.NWO_OT_ScenarioDecoratorBrush.frame_future
    surface_query=brush.NWO_OT_ScenarioDecoratorBrush.surface_query
    hit=brush.NWO_OT_ScenarioDecoratorBrush.hit

    def __init__(self,context,view):
        self.view=view;self.scene=context.scene;self.workspace=context.workspace
        self.erase=self.adjust=False;self.key=None;self.camera=None
        self.preview=Preview(self)
        self.refresh(context)

    def refresh(self,context):
        p=context.scene.nwo_decorator_brush
        key=p.radius,p.shape,p.feather,p.floating_depth
        if key!=self.key or self.camera!=self.view.last_text:
            self.radius,self.shape,self.feather,self.floating_depth=key
            self.key=key;self.camera=self.view.last_text;self.preview.dirty=True;self.preview.center=None


def active(context):
    tool=context.workspace.tools.from_space_view3d_mode(context.mode,create=False)
    return tool is not None and tool.idname==TOOL


def request(context,pixel):
    if not brush.NWO_OT_ScenarioDecoratorBrush.poll(context):return
    key=context.window.as_pointer(),context.area.as_pointer()
    _requests[key]=(context.window,context.area,context.region,context.scene,context.workspace,tuple(pixel),time.monotonic())
    if not bpy.app.timers.is_registered(tick):bpy.app.timers.register(tick,first_interval=.01)


def suspend(context):
    key=context.window.as_pointer(),context.area.as_pointer()
    hover=_hovers.pop(key,None);_requests.pop(key,None)
    if hover is not None:hover.preview.close()


def tick():
    from .. import game_view
    for key in tuple(set(_requests)|set(_hovers)):
        item=_requests.get(key);hover=_hovers.get(key)
        try:
            if item is None:raise ValueError()
            window,area,region,scene,workspace,pixel,stamp=item
            if (time.monotonic()-stamp>.3 or window.workspace!=workspace or window.scene!=scene
                    or area not in tuple(window.screen.areas) or region not in tuple(area.regions)):raise ValueError()
            with bpy.context.temp_override(window=window,area=area,region=region):
                ctx=bpy.context
                if not active(ctx) or not brush.NWO_OT_ScenarioDecoratorBrush.poll(ctx):raise ValueError()
                view=game_view._live
                if area!=view.area or region!=view.region:raise ValueError()
                if hover is not None and (hover.view is not view or hover.scene!=scene or hover.workspace!=workspace):
                    hover.preview.close();hover=None
                if hover is None:hover=_hovers[key]=Hover(ctx,view)
                hover.refresh(ctx);hover.preview.move(pixel);hover.preview.tick(ctx)
        except (ReferenceError,RuntimeError,ValueError):
            if hover is not None:hover.preview.close()
            _hovers.pop(key,None);_requests.pop(key,None)
    return .08 if _requests or _hovers else None


@persistent
def clear(_=None):
    for hover in tuple(_hovers.values()):hover.preview.close()
    _hovers.clear();_requests.clear()


class NWO_WST_DecoratorBrush(bpy.types.WorkSpaceTool):
    bl_space_type='VIEW_3D'
    bl_context_mode='OBJECT'
    bl_idname=TOOL
    bl_label='Decorator Brush'
    bl_description='Paint or adjust decorators using the scenario’s mouse bindings. Each stroke is one undo step. Middle Mouse navigates between strokes'
    bl_icon='ops.paint.weight_gradient'
    bl_cursor='PAINT_CROSS'
    bl_keymap=tuple(('nwo.scenario_decorator_brush',dict(type=button,value='PRESS',ctrl=ctrl,alt=alt,shift=shift),
                    {'properties':[('from_tool',True)]})
                   for button in ('LEFTMOUSE','RIGHTMOUSE') for ctrl,alt in ((False,False),(True,False),(False,True)) for shift in (False,True)) + tuple(
        ('nwo.decorator_brush_shortcut', dict(type=key, value='PRESS', repeat=True), {'properties': [('setting', setting), ('step', step)]})
        for key, setting, step in (('LEFT_BRACKET', 'RADIUS', -1), ('RIGHT_BRACKET', 'RADIUS', 1),
                                   ('MINUS', 'FEATHER', -1), ('EQUAL', 'FEATHER', 1))) + tuple(
        ('nwo.decorator_brush_shortcut', dict(type=key, value='PRESS', shift=shift),
         {'properties': [('setting', 'PALETTE' if shift else 'RATE'), ('step', (number - 1) % 10 if shift else number)]})
        for number, key in enumerate(NUMBER_KEYS) for shift in (False, True))

    @staticmethod
    def draw_cursor(context,tool,xy):
        ctx=bpy.context
        if ctx.window and ctx.area and ctx.region:request(ctx,xy)

    @staticmethod
    def draw_settings(context,layout,tool):
        if workspaces.mode(context.workspace)!='DRESSING':
            layout.label(text='Available in Halo Set Dressing');return
        p=context.scene.nwo_decorator_brush
        layout.prop(p,'radius');layout.prop(p,'strength',text='Paint Rate');layout.prop(p,'shape',text='')
        if p.shape=='FLOATING':layout.prop(p,'floating_depth')
        layout.popover(panel='NWO_PT_DecoratorToolBindings',text='Mouse Bindings')


class NWO_PT_DecoratorToolBindings(bpy.types.Panel):
    bl_space_type='VIEW_3D'
    bl_region_type='HEADER'
    bl_label='Decorator Mouse Bindings'
    bl_ui_units_x=26
    def draw(self,context):
        brush.draw_bindings(self.layout,context)
        col = self.layout.column(align=True)
        col.label(text='[ / ]  Radius     − / =  Feather')
        col.label(text='0–9  Paint Rate     Shift + number  Palette')
        col.label(text='Hold Shift to reverse scaling up or rotation')


def register():
    global _registered
    bpy.utils.register_class(NWO_OT_DecoratorBrushShortcut)
    bpy.utils.register_class(NWO_PT_DecoratorToolBindings)
    if not bpy.app.background:
        bpy.utils.register_tool(NWO_WST_DecoratorBrush,after={'builtin.measure'},separator=True)
        _registered=True
    for handlers in (bpy.app.handlers.load_pre,bpy.app.handlers.undo_pre,bpy.app.handlers.redo_pre):handlers.append(clear)


def unregister():
    global _registered
    clear()
    if bpy.app.timers.is_registered(tick):bpy.app.timers.unregister(tick)
    for handlers in (bpy.app.handlers.load_pre,bpy.app.handlers.undo_pre,bpy.app.handlers.redo_pre):handlers.remove(clear)
    if _registered:bpy.utils.unregister_tool(NWO_WST_DecoratorBrush);_registered=False
    bpy.utils.unregister_class(NWO_PT_DecoratorToolBindings)
    bpy.utils.unregister_class(NWO_OT_DecoratorBrushShortcut)
