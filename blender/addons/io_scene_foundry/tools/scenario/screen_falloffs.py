"""Edit the four authored falloffs of a Reach screen effect."""
import bpy

from ...tags import scenario_screen_falloffs as tags, scenario_spawn_curves as curves
from . import environment_profiles as presets, spawn_curve_preview, spawn_settings as widgets


SHAPES = (
    ('IMPORTED', 'Original Mapping', 'Keep the mapping as it was when this dialog opened'),
    ('IDENTITY', 'Linear Remap', 'Map the input between two output values'),
    ('CONSTANT', 'Constant', 'Apply a fixed multiplier, with optional range input'),
    ('CUSTOM', 'Custom Curve', 'Edit a curve with up to four segments'),
    ('TRANSITION', 'Transition', 'Ease between two amplitudes'),
    ('EXPONENT', 'Exponent', 'Shape the falloff with a power function'),
    ('PERIODIC', 'Periodic', 'Vary the multiplier with a repeating waveform'),
)


def select_shape(row, _context):
    row.curve.falloff = row.shape


class NWO_ScreenCurveSegment(bpy.types.PropertyGroup):
    kind: bpy.props.EnumProperty(name='Interpolation', items=widgets.INTERPOLATION)
    end: bpy.props.FloatVectorProperty(size=2, min=0., max=1.)
    outgoing: bpy.props.FloatVectorProperty(size=2, soft_min=0., soft_max=1.)
    incoming: bpy.props.FloatVectorProperty(size=2, soft_min=0., soft_max=1.)
    smooth_left: bpy.props.BoolProperty()
    smooth_right: bpy.props.BoolProperty()


class NWO_ScreenRangeEndpoint(widgets.SpawnGraphParameters, widgets.SpawnCurvePoints, bpy.types.PropertyGroup):
    segments: bpy.props.CollectionProperty(type=NWO_ScreenCurveSegment)


class NWO_ScreenCurve(widgets.SpawnGraphParameters, widgets.SpawnCurvePoints,
                      widgets.ScalarFalloffParameters, bpy.types.PropertyGroup):
    segments: bpy.props.CollectionProperty(type=NWO_ScreenCurveSegment)
    range_endpoint: bpy.props.PointerProperty(type=NWO_ScreenRangeEndpoint)


class NWO_ScreenFalloff(bpy.types.PropertyGroup):
    index: bpy.props.IntProperty()
    field: bpy.props.StringProperty()
    authored: bpy.props.StringProperty()
    input_variable: bpy.props.StringProperty(name='Input Variable')
    range_variable: bpy.props.StringProperty(name='Range Variable')
    shape: bpy.props.EnumProperty(name='Shape', items=SHAPES, update=select_shape)
    curve: bpy.props.PointerProperty(type=NWO_ScreenCurve)


def load_curve(row, value):
    data = bytes.fromhex(value)
    row.authored = value
    base = tags.editable_bytes(data)
    curve = row.curve
    curve.has_imported_curve = True
    curve.curve = base.hex()
    if custom := curves.decode(base, extended_handles=True):
        widgets.set_custom_curve(curve, custom)
        row.shape = 'CUSTOM'
    elif graph := curves.decode_graph(base):
        widgets.set_scalar_graph(curve, graph)
        row.shape = graph.kind
    else:
        row.shape = 'IMPORTED'


def authored_data(row):
    if row.shape == 'IMPORTED':
        return bytes.fromhex(row.authored)
    if row.shape == 'CUSTOM':
        graph = widgets.custom_curve(row.curve)
    else:
        graph = widgets.scalar_graph(row.curve)
    return tags.encode(graph, bytes.fromhex(row.authored))


class NWO_OT_EditScreenFalloffSegment(bpy.types.Operator):
    bl_idname = 'nwo.edit_screen_falloff_segment'
    bl_label = 'Edit Screen Falloff Segment'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=widgets.CURVE_ACTIONS, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        row = getattr(context, 'screen_effect_falloff', None)
        return isinstance(row, NWO_ScreenFalloff) and row.shape == 'CUSTOM'

    def execute(self, context):
        try:
            widgets.edit_segment(context.screen_effect_falloff.curve, self.action, extended_handles=True)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_EditScreenFalloffs(bpy.types.Operator):
    bl_idname = 'nwo.edit_screen_falloffs'
    bl_label = 'Edit Screen Effect Falloffs'
    bl_description = 'Edit and preview distance, time, angle and object falloff curves'
    bl_options = {'INTERNAL', 'UNDO'}

    rows: bpy.props.CollectionProperty(type=NWO_ScreenFalloff, options={'SKIP_SAVE'})
    interpolators: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    selected: bpy.props.StringProperty(name='Falloff', options={'SKIP_SAVE'})

    @classmethod
    def description(cls, _context, props):
        return 'Edit and preview the selected interpolator bank’s curves' if props.interpolators else cls.bl_description

    @classmethod
    def poll(cls, context):
        draft = widgets.draft_for(context.scene)
        return bool(draft and draft.source and draft.environment_tags_loaded and (draft.screen_effect or draft.interpolators))

    def invoke(self, context, _event):
        try:
            kind = 'interpolators' if self.interpolators else 'screen_effect'
            self.owner, self.copy, members = presets.open_preset(context, kind)
            self.members = tuple(item for item in members if item.kind in {'mapping', 'mapping variable'})
            pending = {(index, name): value for index, name, value in self.copy.changes}
            values = {(item.row, item.field): pending.get((item.row, item.field), item.value) for item in self.members}
            self.rows.clear()
            for item in self.members:
                if item.kind != 'mapping':
                    continue
                row = self.rows.add()
                row.name = item.group if self.interpolators else f'{item.group.rsplit(" · ", 1)[0]} · {item.label}'
                row.index, row.field = item.row, item.field
                load_curve(row, values[item.row, item.field])
                if item.field == 'object falloff':
                    row.input_variable, row.range_variable = (values.get((item.row, key), '') for key in tags.VARIABLES)
            if not self.rows:
                raise ValueError('Add a channel first.' if self.interpolators else 'This screen effect has no falloff curves.')
            self.selected = self.rows[0].name
        except (OSError, ValueError, RuntimeError, TypeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        title = 'Edit Interpolator Curves' if self.interpolators else 'Edit Screen Effect Falloffs'
        return context.window_manager.invoke_props_dialog(self, width=510, title=title, confirm_text='Stage Curves')

    def draw(self, _context):
        layout = self.layout
        layout.prop_search(self, 'selected', self, 'rows', text='Channel' if self.interpolators else 'Falloff')
        row = self.rows.get(self.selected)
        if row is None:
            return
        layout.prop(row, 'shape')
        form = layout.column()
        form.context_pointer_set('screen_effect_falloff', row)
        curve = row.curve
        if row.shape == 'CUSTOM':
            widgets.NWO_PT_SpawnSettings.draw_curve(form, curve, operator='nwo.edit_screen_falloff_segment',
                                                    menus=False, extended_handles=True)
        elif row.shape == 'CONSTANT':
            form.prop(curve, 'multiplier')
            form.prop(curve, 'graph_ranged')
            if curve.graph_ranged:
                form.prop(curve, 'graph_range_end')
                form.prop(curve, 'curve_clamped')
        elif row.shape in curves.PAIRED_GRAPHS:
            form.prop(curve, 'graph_ranged')
            if curve.graph_ranged:
                form.prop(curve, 'graph_slot', expand=True)
            endpoint = curve.range_endpoint if curve.graph_ranged and curve.graph_slot == 'SECONDARY' else curve
            if row.shape == 'TRANSITION':
                form.prop(endpoint, 'graph_transition')
            elif row.shape == 'EXPONENT':
                form.prop(endpoint, 'graph_exponent')
            else:
                for field in ('graph_wave', 'graph_frequency', 'graph_phase'):
                    form.prop(endpoint, field)
            form.prop(endpoint, 'graph_amplitude')
            widgets.NWO_PT_SpawnSettings.draw_output(form, curve)
        elif row.shape == 'IDENTITY':
            widgets.NWO_PT_SpawnSettings.draw_output(form, curve)
        if row.field == 'object falloff':
            form.prop(row, 'input_variable')
            form.prop(row, 'range_variable')
        try:
            data = authored_data(row)
            if data:
                spawn_curve_preview.draw_data(layout, data)
                layout.label(text='Normalized input 0 to 1')
        except (ImportError, TypeError, ValueError, OverflowError) as exc:
            layout.label(text=str(exc), icon='INFO')

    def execute(self, context):
        if not hasattr(self, 'owner'):
            return {'CANCELLED'}
        try:
            values = {}
            for row in self.rows:
                values[row.index, row.field] = authored_data(row).hex()
                if row.field == 'object falloff':
                    values.update({(row.index, key): value for key, value in
                                   zip(tags.VARIABLES, (row.input_variable, row.range_variable), strict=True)})
            changes = presets.retained_changes(self.copy, self.members)
            for item in self.members:
                value = values[item.row, item.field]
                if value != item.value:
                    changes.append((item.row, item.field, value))
            presets.stage_preset(context, self.owner, self.copy, changes)
        except (OSError, ValueError, RuntimeError, TypeError, OverflowError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


classes = (NWO_ScreenCurveSegment, NWO_ScreenRangeEndpoint, NWO_ScreenCurve, NWO_ScreenFalloff,
           NWO_OT_EditScreenFalloffSegment, NWO_OT_EditScreenFalloffs)
