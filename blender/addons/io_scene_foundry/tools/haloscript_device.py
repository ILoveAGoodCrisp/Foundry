"""Compact, explicit device controls for the Objects sub-panel."""
from pathlib import Path
import textwrap

import bpy

from ..game import remote_device
from .. import utils


def _game():
    project = utils.get_project()
    return project.game if project else None


def _actions(self, context):
    return [item for item in remote_device.ACTION_ITEMS if remote_device.available(_game(), item[0])]


def _get_action(self):
    value = self.get('_device_action', 3)
    return value if any(item[3] == value for item in _actions(self, None)) else 3


def _set_action(self, value):
    self['_device_action'] = value


class NWO_HaloScriptDeviceProperties(bpy.types.PropertyGroup):
    expanded: bpy.props.BoolProperty(name='Device Controls', default=False, options={'SKIP_SAVE'})
    target: bpy.props.EnumProperty(name='Target', items=(
        ('DROPPED', 'Last Dropped Object', 'Use the last device dropped from this panel (Reach)'),
        ('NAMED', 'Named Device', 'Use an object name from the loaded scenario'),
        ('SELECTED', 'Selected Blender Object', 'Use the active scenario device, linked drop or tracked runtime device')), options={'SKIP_SAVE'})
    device_name: bpy.props.StringProperty(name='Device Name', options={'SKIP_SAVE'})
    action: bpy.props.EnumProperty(name='Command', items=_actions, get=_get_action, set=_set_action, options={'SKIP_SAVE'})
    group: bpy.props.StringProperty(name='Device Group', description='Device group name in the loaded scenario', options={'SKIP_SAVE'})
    track: bpy.props.StringProperty(name='Track Animation', options={'SKIP_SAVE'})
    value: bpy.props.FloatProperty(name='Value', default=1, min=0, max=1, options={'SKIP_SAVE'})
    seconds: bpy.props.FloatProperty(name='Time (seconds)', default=0, min=0, options={'SKIP_SAVE'})
    duration: bpy.props.FloatProperty(name='Duration (seconds)', default=1, min=0, options={'SKIP_SAVE'})
    acceleration: bpy.props.FloatProperty(name='Acceleration (seconds)', default=0, min=0, options={'SKIP_SAVE'})
    deceleration: bpy.props.FloatProperty(name='Deceleration (seconds)', default=0, min=0, options={'SKIP_SAVE'})
    position_flag: bpy.props.BoolProperty(name='Interpolate', default=False, options={'SKIP_SAVE'},
        description='Final boolean argument to device_animate_position, believed to control interpolation; hs_doc does not specify its meaning')
    result: bpy.props.StringProperty(options={'SKIP_SAVE'})
    result_session: bpy.props.StringProperty(options={'SKIP_SAVE'})


def start(context, session, action, enabled):
    props = context.window_manager.nwo_haloscript.device
    reference = (selected_target(context, session) if props.target == 'SELECTED'
                 and 'device' in remote_device.COMMANDS[action].parameters else None)
    return remote_device.start(session, action, use_dropped=props.target == 'DROPPED', device_name=props.device_name,
        group=props.group, track=props.track, value=props.value, seconds=props.seconds,
        duration=props.duration, acceleration=props.acceleration, deceleration=props.deceleration,
        enabled=props.position_flag if action == 'ANIMATE_POSITION' else enabled, reference=reference)


def selected_target(context, session):
    from . import haloscript_target
    target = haloscript_target.selected(context, session)
    if Path(target.tag).suffix.lower()[1:] not in remote_device.reach_model.DEVICE_TYPES:
        raise ValueError('Select a device object in Blender')
    return target


def draw(layout, context, session, busy=False):
    props = context.window_manager.nwo_haloscript.device
    box = layout.box()
    box.prop(props, 'expanded', emboss=False, icon='TRIA_DOWN' if props.expanded else 'TRIA_RIGHT')
    if not props.expanded:
        return
    col = box.column(align=True)
    col.use_property_split = True
    col.prop(props, 'action')
    spec = remote_device.COMMANDS[props.action]
    error = ''
    if 'device' in spec.parameters:
        col.prop(props, 'target')
        if props.target == 'NAMED':
            col.prop(props, 'device_name')
            if not props.device_name.strip():
                error = 'Enter a scenario device name'
        elif session is not None:
            try:
                target = (selected_target(context, session) if props.target == 'SELECTED'
                          else remote_device.dropped_target(session))
                col.label(text='Target: ' + Path(target.tag).name)
            except (OSError, ValueError, RuntimeError) as exc:
                error = str(exc)
    for param in spec.parameters:
        if param in {'device', 'enabled'}:
            continue
        if param == 'value':
            label = 'Power' if props.action == 'POWER_SET' else 'Position' if 'POSITION' in props.action else 'Value'
            col.prop(props, param, text=label)
        elif param == 'seconds' and props.action == 'POSITION_TRACK':
            col.prop(props, param, text='Blend Time (seconds)')
        else:
            col.prop(props, param)
        if param in {'group', 'track'} and not getattr(props, param).strip():
            error = 'Enter a device group name' if param == 'group' else 'Enter a track animation name'
    if props.action == 'ANIMATE_POSITION':
        col.prop(props, 'position_flag')
    if error:
        for line in textwrap.wrap(error, 48):
            col.label(text=line)
    row = col.row(align=True)
    row.enabled = (not error and session is not None and session.info().state == 'connected'
                   and not busy and remote_device.available(session.protocol.game, props.action))
    if props.action in remote_device.FLAG_ACTIONS:
        for value, text in ((True, 'Enable'), (False, 'Disable')):
            op = row.operator('nwo.haloscript_device_action', text=text)
            op.action, op.enabled = props.action, value
    else:
        row.operator('nwo.haloscript_device_action', text=spec.label,
                     icon='VIEWZOOM' if spec.result == 'real' else 'PLAY').action = props.action
    if session is not None and props.result_session == f'{session.pid}:{session.info().connections}':
        for line in textwrap.wrap(props.result, 48):
            col.label(text=line)


property_classes = (NWO_HaloScriptDeviceProperties,)
