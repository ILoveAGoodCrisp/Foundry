"""Explicit device commands; no polling or inferred runtime flag state."""
from dataclasses import dataclass
import math
from pathlib import Path

from . import reach_model
from .reach_remote_command import PROTOCOLS, encode_expression

GAMES = reach_model.SUPPORTED_GAMES


@dataclass(frozen=True)
class Command:
    function: str
    label: str
    parameters: tuple
    result: str = 'void'
    games: frozenset = GAMES


COMMANDS = {
    'POWER_GET': Command('device_get_power', 'Get Power', ('device',), 'real'),
    'POWER_SET': Command('device_set_power', 'Set Power', ('device', 'value')),
    'POSITION_GET': Command('device_get_position', 'Get Position', ('device',), 'real'),
    'POSITION_SET': Command('device_set_position', 'Set Position', ('device', 'value'), 'boolean'),
    'POSITION_IMMEDIATE': Command('device_set_position_immediate', 'Set Position Immediately', ('device', 'value')),
    'TRANSITION_TIME': Command('device_set_position_transition_time', 'Set Position Transition Time',
        ('device', 'seconds'), games=frozenset({'reach', 'halo4', 'halo2a'})),
    'POSITION_TRACK': Command('device_set_position_track', 'Set Position Track', ('device', 'track', 'seconds'), 'boolean'),
    'OVERLAY_TRACK': Command('device_set_overlay_track', 'Set Overlay Track', ('device', 'track'), 'boolean'),
    'ANIMATE_POSITION': Command('device_animate_position', 'Animate Position',
        ('device', 'value', 'duration', 'acceleration', 'deceleration', 'enabled')),
    'ANIMATE_OVERLAY': Command('device_animate_overlay', 'Animate Overlay',
        ('device', 'value', 'duration', 'acceleration', 'deceleration')),
    'NEVER_LOCKED': Command('device_set_never_appears_locked', 'Never Appears Locked', ('device', 'enabled')),
    'ONE_SIDED': Command('device_one_sided_set', 'One-Sided', ('device', 'enabled')),
    'IGNORE_PLAYER': Command('device_ignore_player_set', 'Ignore Player', ('device', 'enabled'), games=GAMES - {'halo2'}),
    'AUTO_OPEN': Command('device_operates_automatically_set', 'Operates Automatically', ('device', 'enabled')),
    'AUTO_CLOSE': Command('device_closes_automatically_set', 'Closes Automatically', ('device', 'enabled')),
    'GROUP_GET': Command('device_group_get', 'Get Group Value', ('group',), 'real'),
    'GROUP_SET': Command('device_group_set', 'Set Group Value', ('device', 'group', 'value'), 'boolean'),
    'GROUP_IMMEDIATE': Command('device_group_set_immediate', 'Set Group Value Immediately', ('group', 'value')),
    'GROUP_ONCE': Command('device_group_change_only_once_more_set', 'Group Changes Only Once More', ('group', 'enabled')),
}
ACTION_ITEMS = tuple((key, spec.label, spec.function, index) for index, (key, spec) in enumerate(COMMANDS.items()))
FLAG_ACTIONS = frozenset(key for key, spec in COMMANDS.items()
                         if 'enabled' in spec.parameters and key != 'ANIMATE_POSITION')


def available(game, action):
    return action in COMMANDS and game in COMMANDS[action].games


def named(value, label):
    value = str(value).strip()
    if not value:
        raise ValueError(f'Enter a {label}')
    return reach_model.quote(value)


def dropped_target(session):
    if session.protocol.game != 'reach':
        raise ValueError('Tracked drops require Reach; choose a named device')
    target = getattr(session, 'model_target', None)
    if target is None:
        raise ValueError('Drop a device in the selected tool first')
    if Path(target.tag).suffix.lower()[1:] not in reach_model.DEVICE_TYPES:
        raise ValueError('The last dropped object is not a device')
    return target


def command(game, action, *, device='', group='', track='', value=1, seconds=0,
            duration=1, acceleration=0, deceleration=0, enabled=False):
    if not available(game, action):
        raise ValueError('This device command is not available in the selected game')
    values = locals()
    arguments = []
    for param in COMMANDS[action].parameters:
        if param == 'device':
            if not device:
                raise ValueError('Select a device target')
            arguments.append(device)
        elif param in {'group', 'track'}:
            arguments.append(named(values[param], 'device group name' if param == 'group' else 'track animation name'))
        elif param == 'enabled':
            arguments.append('true' if enabled else 'false')
        else:
            number = float(values[param])
            if not math.isfinite(number) or number < 0 or (param == 'value' and number > 1):
                raise ValueError('Device values must be 0–1 and times must be finite and non-negative')
            arguments.append(f'{number:.9g}')
    expression = f'({COMMANDS[action].function} {" ".join(arguments)})'
    encode_expression(expression, PROTOCOLS[game])
    return expression


def start(session, action, *, use_dropped=True, device_name='', timeout=5, reference=None, **settings):
    if session.info().state != 'connected':
        raise ConnectionError('Wait for the selected tool to connect')
    if not available(session.protocol.game, action):
        raise ValueError('This device command is not available in the selected game')
    target = None
    device = ''
    if 'device' in COMMANDS[action].parameters:
        if reference is not None:
            device = '$'
        elif use_dropped:
            target = dropped_target(session)
            device = target.expression
        else:
            device = named(device_name, 'scenario device name')
    expression = command(session.protocol.game, action, device=device, **settings)
    # Negative one is outside every documented device value and return type.
    # The real-valued branch keeps queries and boolean results intact while
    # checking existence in the same request as the command.
    spec = COMMANDS[action]
    if target is not None or reference is not None:
        exists = f'(>= (object_get_health {device}) 0)'
        if spec.result == 'void':
            result = f'(begin {expression} (+ 0.0 1.0))'
        elif spec.result == 'boolean':
            result = f'(if {expression} (+ 0.0 1.0) (+ 0.0 0.0))'
        else:
            result = expression
        expression = f'(if {exists} {result} (+ 0.0 -1.0))'
        encode_expression(expression, session.protocol)

    def operation(client, deadline):
        request, bound = expression, target
        if reference is not None:
            from .remote_custom import substitute
            bound = reference.resolve(client, deadline)
            request = substitute(expression, reach_model._object_arguments(session.protocol.game, bound)[0])
        if target is not None:
            reach_model.validate_target(session, client, deadline, target, check_health=False)
        datum = reach_model._object_arguments(session.protocol.game, bound)[1] if bound is not None else None
        reply = reach_model._request(client, deadline, request, object_datum=datum,
            object_epoch=bound.context[-1] if bound is not None and bound.context is not None else None)
        if bound is not None:
            if reply.type_id != 6 or reply.value < 0:
                raise reach_model.ModelCommandError('The device was removed; choose a device again')
            return None if spec.result == 'void' else bool(reply.value) if spec.result == 'boolean' else reply.value
        expected = {'void': 4, 'boolean': 5, 'real': 6}[spec.result]
        if reply.type_id != expected:
            raise RuntimeError('The tool returned an unexpected device result')
        return None if spec.result == 'void' else reply.value

    return session._submit_operation(operation, timeout)
