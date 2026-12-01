"""Game-filtered lighting controls with live numeric and rendering-view edits."""
from types import SimpleNamespace
import math

import bpy

from ..game import remote_graphics
from .. import utils
from . import haloscript_quick, haloscript_toggle

_adjustment_items = {game: tuple((key, spec.label,
    f'Adjust live from {spec.minimum:g} to {spec.maximum:g}', 0, index + 1)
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
    self['_value_revision'] = self.get('_value_revision', 0) + 1


def _value_key(props):
    return '_value_' + str(game_for(bpy.context)) + '_' + props.adjustment


def _get_value(self):
    option = remote_graphics.ADJUSTMENTS.get(self.adjustment)
    return self.get(_value_key(self), option.default if option else 0.0)


def _set_value(self, value):
    self[_value_key(self)] = value
    self['_value_revision'] = self.get('_value_revision', 0) + 1


def _views(self, context):
    return _view_items.get(game_for(context), ())


def _get_view(self):
    value = self.get('_view', 0)
    return value if 0 <= value < len(_views(self, bpy.context)) else 0


def _set_view(self, value):
    self['_view'] = value
    self['_view_revision'] = self.get('_view_revision', 0) + 1


def _update_graphics(props, context, action):
    if getattr(context, 'haloscript_live_graphics', None) != props:
        return
    try:
        session = _haloscript()._selected(context)
    except (OSError, ValueError):
        return
    if session.info().state != 'connected':
        return
    try:
        if action == 'APPLY':
            option = remote_graphics.adjustment(session.protocol.game, props.adjustment)
            if not math.isfinite(props.value):
                raise ValueError('Enter a finite graphics value')
            value = min(option.maximum, max(option.minimum, props.value))
            if value != props.value:
                _set_value(props, value)
        prepare(context, session, SimpleNamespace(action=action), live=True)
    except (OSError, ValueError, RuntimeError) as exc:
        haloscript_quick._live_error(context, session, 'graphics', exc)


class NWO_HaloScriptGraphicsProperties(bpy.types.PropertyGroup):
    adjustment: bpy.props.EnumProperty(name='Adjustment', items=_adjustments,
        get=_get_adjustment, set=_set_adjustment, options={'SKIP_SAVE'},
        update=lambda self, context: _update_graphics(self, context, 'READ'),
        description='Choose an adjustment and read its current game value')
    value: bpy.props.FloatProperty(name='Value', get=_get_value, set=_set_value,
        precision=3, options={'SKIP_SAVE'},
        update=lambda self, context: _update_graphics(self, context, 'APPLY'),
        description='Adjust the selected setting live in the game')
    view: bpy.props.EnumProperty(name='Rendering View', items=_views,
        get=_get_view, set=_set_view, options={'SKIP_SAVE'},
        update=lambda self, context: _update_graphics(self, context, 'VIEW'),
        description='Switch the game rendering view immediately')
    diagnostics_expanded: bpy.props.BoolProperty(name='Lighting Diagnostics', default=False, options={'SKIP_SAVE'})


def prepare(context, session, operator, *, live=False):
    """Capture the current editor selection before queuing an operation."""
    props = context.window_manager.nwo_haloscript.graphics
    game = session.protocol.game
    key = 'GRAPHICS:' + operator.action
    if operator.action in {'READ', 'APPLY'}:
        operator._adjustment = props.adjustment
        operator._revision = props.get('_value_revision', 0)
        operator._label = remote_graphics.adjustment(game, props.adjustment).label
        expression = remote_graphics.adjustment_command(game, props.adjustment,
            None if operator.action == 'READ' else props.value)
        if operator.action == 'APPLY':
            key = 'GRAPHICS:ADJUSTMENT:' + props.adjustment
    elif operator.action in {'VIEW', 'VIEW_RESET'}:
        operator._label = 'Rendering view'
        operator._revision = props.get('_view_revision', 0)
        expression = remote_graphics.view_command(game, 0 if operator.action == 'VIEW_RESET' else int(props.view))
        key = 'GRAPHICS:VIEW'
    elif operator.action == 'SWITCH':
        option = remote_graphics.SWITCHES.get(operator.key)
        operator._label = option.label if option else 'Graphics setting'
        expression = remote_graphics.switch_command(game, operator.key, operator.enabled)
        key += ':' + operator.key
    else:
        raise ValueError('Choose a lighting or graphics action')
    operator._session, operator._connections = session, session.info().connections
    if live:
        return haloscript_quick.queue_live_update(session, key, expression, operator._label,
            completed=lambda context, result: completed(context, operator, result))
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
        if result.type_id != 6 or not isinstance(result.value, (int, float)) or not math.isfinite(result.value):
            raise ValueError('The game did not return a numeric graphics value')
        if (current and props.adjustment == operator._adjustment
                and props.get('_value_revision', 0) == operator._revision):
            _set_value(props, result.value)
        return f'{operator._label}: {result.value:g}'
    if operator.action == 'SWITCH':
        return operator._label + (': enabled' if operator.enabled else ': disabled')
    if (current and operator.action == 'VIEW_RESET'
            and props.get('_view_revision', 0) == operator._revision):
        _set_view(props, 0)
    return operator._label + ': applied'


def _haloscript():
    from . import haloscript
    return haloscript


def _switch(layout, key, spec):
    split = layout.split(factor=.54, align=True)
    split.label(text='Auto Exposure' if key == 'AUTO_EXPOSURE' else spec.label)
    row = split.row(align=True)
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
    box.label(text='Image & Exposure' if title == 'Image' else title)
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
    column.context_pointer_set('haloscript_live_graphics', props)
    row = column.row(align=True)
    row.prop(props, 'adjustment', text='')
    row.operator('nwo.haloscript_graphics_action', text='', icon='FILE_REFRESH').action = 'READ'
    column.prop(props, 'value')
    box = controls.box()
    column = box.column(align=True)
    column.context_pointer_set('haloscript_live_graphics', props)
    column.prop(props, 'view', text='View')
    column.operator('nwo.haloscript_graphics_action', text='Normal View').action = 'VIEW_RESET'
    box = controls.box()
    box.prop(props, 'diagnostics_expanded', emboss=False,
             icon='TRIA_DOWN' if props.diagnostics_expanded else 'TRIA_RIGHT')
    if props.diagnostics_expanded:
        _group(box, context, session, game, 'Diagnostics')


property_classes = (NWO_HaloScriptGraphicsProperties,)
