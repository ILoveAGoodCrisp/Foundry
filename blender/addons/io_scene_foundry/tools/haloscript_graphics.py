"""Game-filtered lighting controls and explicitly applied numeric adjustments."""
import bpy

from ..game import remote_graphics
from .. import utils
from . import haloscript_toggle

_adjustment_items = {game: tuple((key, spec.label,
    f'Value to apply, from {spec.minimum:g} to {spec.maximum:g}; Read retrieves the current game value', 0, index + 1)
    for index, (key, spec) in enumerate(remote_graphics.ADJUSTMENTS.items()) if game in spec.games)
    for game in remote_graphics.GAMES}
_view_items = {game: remote_graphics.view_items(game) for game in remote_graphics.GAMES}
_empty = [('NONE', 'Unavailable', '', 0, 0)]


def game_for(context, session=None):
    if session is not None:
        return session.protocol.game
    project = utils.get_project()
    return project.game if project is not None else None


def _adjustments(self, context):
    return _adjustment_items.get(game_for(context), _empty)


def _get_adjustment(self):
    items = _adjustments(self, bpy.context)
    value = self.get('_adjustment', items[0][4])
    return value if any(row[4] == value for row in items) else items[0][4]


def _set_adjustment(self, value):
    self['_adjustment'] = value


def _value_key(props):
    return '_value_' + str(game_for(bpy.context)) + '_' + props.adjustment


def _get_value(self):
    option = remote_graphics.ADJUSTMENTS.get(self.adjustment)
    return self.get(_value_key(self), option.default if option else 0.0)


def _set_value(self, value):
    self[_value_key(self)] = value


def _views(self, context):
    return _view_items.get(game_for(context), ())


def _get_view(self):
    value = self.get('_view', 0)
    return value if 0 <= value < len(_views(self, bpy.context)) else 0


def _set_view(self, value):
    self['_view'] = value


class NWO_HaloScriptGraphicsProperties(bpy.types.PropertyGroup):
    adjustment: bpy.props.EnumProperty(name='Adjustment', items=_adjustments,
        get=_get_adjustment, set=_set_adjustment, options={'SKIP_SAVE'})
    value: bpy.props.FloatProperty(name='Value to Apply', get=_get_value, set=_set_value,
        precision=3, options={'SKIP_SAVE'}, description='Staged value; click Apply to change the selected tool, or Read to copy its current value')
    view: bpy.props.EnumProperty(name='Rendering View', items=_views,
        get=_get_view, set=_set_view, options={'SKIP_SAVE'})
    diagnostics_expanded: bpy.props.BoolProperty(name='Lighting Diagnostics', default=False, options={'SKIP_SAVE'})


def prepare(context, session, operator):
    """Capture the current editor selection before queuing an operation."""
    props = context.window_manager.nwo_haloscript.graphics
    game = session.protocol.game
    if operator.action in {'READ', 'APPLY'}:
        operator._adjustment = props.adjustment
        operator._label = remote_graphics.adjustment(game, props.adjustment).label
        expression = remote_graphics.adjustment_command(game, props.adjustment,
            None if operator.action == 'READ' else props.value)
    elif operator.action in {'VIEW', 'VIEW_RESET'}:
        operator._label = 'Rendering view'
        expression = remote_graphics.view_command(game, 0 if operator.action == 'VIEW_RESET' else int(props.view))
    elif operator.action == 'SWITCH':
        option = remote_graphics.SWITCHES.get(operator.key)
        operator._label = option.label if option else 'Graphics setting'
        expression = remote_graphics.switch_command(game, operator.key, operator.enabled)
    else:
        raise ValueError('Choose a lighting or graphics action')
    operator._session, operator._connections = session, session.info().connections
    return session.submit(expression)


def completed(context, operator, result):
    hs = _haloscript()
    try:
        selected = hs._selected(context)
    except (OSError, ValueError):
        selected = None
    current = selected is operator._session and selected.info().connections == operator._connections
    props = context.window_manager.nwo_haloscript.graphics
    if operator.action == 'READ':
        import math
        if result.type_id != 6 or not isinstance(result.value, (int, float)) or not math.isfinite(result.value):
            raise ValueError('The game did not return a numeric graphics value')
        if current and props.adjustment == operator._adjustment:
            props.value = result.value
        return f'{operator._label}: {result.value:g}'
    if operator.action == 'SWITCH':
        return operator._label + (': enabled' if operator.enabled else ': disabled')
    if current and operator.action == 'VIEW_RESET':
        props.view = '0'
    return operator._label + ': applied'


def _haloscript():
    from . import haloscript
    return haloscript


def _switch(layout, key, spec):
    row = layout.row(align=True)
    row.label(text=spec.label)
    for enabled, label in ((True, 'Enable'), (False, 'Disable')):
        op = row.operator('nwo.haloscript_graphics_action', text=label)
        op.action, op.key, op.enabled = 'SWITCH', key, enabled


def _group(layout, context, session, game, title):
    toggles = [(key, spec) for key, spec in remote_graphics.TOGGLES.items()
               if game in spec.games and spec.group == title]
    switches = [(key, spec) for key, spec in remote_graphics.SWITCHES.items()
                if game in spec.games and spec.group == title]
    if not toggles and not switches:
        return
    box = layout.box()
    box.label(text='Exposure / Post-processing' if title == 'Image' else title)
    column = box.column(align=True)
    for key, spec in toggles:
        haloscript_toggle.draw(column, context, 'GRAPHICS:' + key, spec.label, session)
    for key, spec in switches:
        _switch(column, key, spec)


def draw(layout, context, session, busy=False):
    game = game_for(context, session)
    if game not in remote_graphics.GAMES:
        layout.label(text='Select a supported HaloScript project')
        return
    props = context.window_manager.nwo_haloscript.graphics
    controls = layout.column()
    controls.enabled = session is not None and session.info().state == 'connected' and not busy
    for title in ('Lighting', 'Light Sources', 'Image', 'Atmosphere'):
        _group(controls, context, session, game, title)
    box = controls.box()
    box.label(text='Adjustments')
    column = box.column(align=True)
    column.prop(props, 'adjustment', text='')
    row = column.row(align=True)
    row.prop(props, 'value', text='Value')
    row.operator('nwo.haloscript_graphics_action', text='Read').action = 'READ'
    row.operator('nwo.haloscript_graphics_action', text='Apply').action = 'APPLY'
    box = controls.box()
    column = box.column(align=True)
    column.prop(props, 'view')
    row = column.row(align=True)
    row.operator('nwo.haloscript_graphics_action', text='Apply View').action = 'VIEW'
    row.operator('nwo.haloscript_graphics_action', text='Normal View').action = 'VIEW_RESET'
    box = controls.box()
    box.prop(props, 'diagnostics_expanded', emboss=False,
             icon='TRIA_DOWN' if props.diagnostics_expanded else 'TRIA_RIGHT')
    if props.diagnostics_expanded:
        _group(box, context, session, game, 'Diagnostics')


property_classes = (NWO_HaloScriptGraphicsProperties,)
