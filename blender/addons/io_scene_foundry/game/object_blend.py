"""Named animation blend channels and explicit live debug commands."""
import math
from pathlib import Path
import time

from . import reach_model
from .reach_remote_command import PROTOCOLS, encode_expression

GAMES = frozenset({'reach', 'halo4', 'halo2a'})
VIEW_ITEMS = (('0', 'Standard', ''), ('1', 'Interpolation', ''),
              ('2', 'First Person Primary', ''), ('3', 'First Person Secondary', ''),
              ('4', 'Ranged Action', ''))
STREAM_INTERVAL = 1 / 60


def _value(row, name, default=None):
    field = row.field(name) if row is not None else None
    return field.value if field is not None else default


def _struct(row, name):
    field = row.field(name) if row is not None else None
    return field.as_struct() if field is not None else None


def _block(row, name):
    field = row.field(name) if row is not None else None
    return field.as_block() if field is not None else ()


def animation_key(name):
    return str(name).strip().lower().replace(' ', ':')


# Every branch containing animation_index_struct in the Reach/Corinth
# MODE-n-STATE GRAPH, including ranged, damage, transition and sync actions.
_STATE_BLOCKS = ('modes', 'weapon class', 'weapon type', 'sets', 'actions',
    'overlay animations', 'death and damage', 'directions', 'regions',
    'transitions', 'destinations', 'ranged actions', 'animations',
    'sync actions groups', 'sync actions', 'same type participants')


def graph_screens(doc, animation=''):
    """Follow actual animation references and ancestor groups, never name prefixes."""
    from ..tags.backend import TagDocument

    root = doc.tag.root()
    definitions = _struct(root, 'definitions')
    if definitions is None:
        definitions = _struct(root, 'resources')
    if definitions is None:
        raise ValueError('The animation graph has no definitions')
    animations = tuple(_block(definitions, 'animations'))
    pools = {-1: tuple(animation_key(_value(row, 'name', '')) for row in animations)}
    runtime = _struct(root, 'run time data')
    inherited = tuple(_block(runtime, 'new inheritance list')) or tuple(_block(runtime, 'inheritence list'))

    def resolve(reference):
        graph_index = _value(reference, 'graph index', -1)
        index = _value(reference, 'animation', -1)
        if index < 0:
            return ''
        if graph_index not in pools:
            pools[graph_index] = ()
            if 0 <= graph_index < len(inherited):
                ref = doc.reference(inherited[graph_index], 'inherited graph')
                if ref is not None:
                    with TagDocument(ref, tags_root=doc.tags_root, game=doc.game, must_exist=True) as parent:
                        data = _struct(parent.tag.root(), 'definitions')
                        pools[graph_index] = tuple(animation_key(_value(row, 'name', ''))
                                                  for row in _block(data, 'animations'))
        pool = pools[graph_index]
        return pool[index] if 0 <= index < len(pool) else ''

    screens = tuple(_block(definitions, 'NEW blend screens'))
    valid = {i: str(_value(row, 'name', '')) for i, row in enumerate(screens)
             if _value(row, 'name', '') and resolve(_struct(row, 'animation'))}
    if not animation.strip():
        return tuple(dict.fromkeys(valid.values()))
    wanted = animation_key(animation)
    groups = tuple(_block(definitions, 'overlay groups'))
    found = set()

    def walk(row, ancestors=()):
        group = _value(row, 'overlay group', -1)
        if 0 <= group < len(groups):
            ancestors = (*ancestors, group)
        reference = _struct(row, 'animation')
        if reference is not None and resolve(reference) == wanted:
            for index in ancestors:
                for item in _block(groups[index], 'blend screens'):
                    screen = _value(item, 'blend screen', -1)
                    if screen in valid:
                        found.add(screen)
        for name in _STATE_BLOCKS:
            for child in _block(row, name):
                walk(child, ancestors)

    content = _struct(root, 'content')
    if content is not None:
        walk(content)
    return tuple(dict.fromkeys(valid[i] for i in valid if i in found))


def read_screens(tags_root, object_tag, game='reach', *, graph_path='', animation=''):
    """Read named channels from the playback graph, optionally for one animation."""
    from ..tags.backend import TagDocument, read_only_tags

    if game not in GAMES:
        raise ValueError('This game does not expose the named blend screen debugger')
    graph = graph_path or reach_model.read_animation_graph(tags_root, object_tag, game)
    with read_only_tags(), TagDocument(graph, tags_root=tags_root, game=game, must_exist=True) as doc:
        return graph, graph_screens(doc, animation)


def target_for(session):
    if session.protocol.game not in GAMES:
        raise ValueError('This game does not expose the named blend screen debugger')
    target = getattr(session, 'model_target', None)
    if target is None:
        raise ValueError('Drop an object in the selected tool first')
    return target


def command(game, *, target=None, screen='', horizontal=0, vertical=0, view=1, clear=False):
    if game not in GAMES:
        raise ValueError('This game does not expose the named blend screen debugger')
    if clear:
        commands = ['(set debug_animation_override_blend_channel_input NONE)',
                    '(set debug_animation_blend_test_horizontal 0)',
                    '(set debug_animation_blend_test_vertical 0)',
                    '(set g_animation_debug_rendering_on false)',
                    f'(set g_animation_debug_current_target {"-1" if game == "reach" else "NONE"})',
                    '(and (= debug_animation_override_blend_channel_input NONE) (not g_animation_debug_rendering_on))']
    else:
        if target is None:
            raise ValueError('Select a tracked dropped object')
        if not screen:
            raise ValueError('Select a blend screen from the object graph')
        if type(view) is not int or not 0 <= view <= 4:
            raise ValueError('Select an animation debug view')
        if any(not math.isfinite(value) or not -1 <= value <= 1 for value in (horizontal, vertical)):
            raise ValueError('Blend inputs must be between -1 and 1')
        # HS real literals do not accept scientific notation near the center.
        h, v = (f'{value:.9f}'.rstrip('0').rstrip('.') for value in (horizontal, vertical))
        commands = [f'(set g_animation_debug_current_target {target.expression})',
                    f'(set g_animation_debug_view_type_selected {view})',
                    f'(set debug_animation_override_blend_channel_input {reach_model.quote(screen)})',
                    f'(set debug_animation_blend_test_horizontal {h})',
                    f'(set debug_animation_blend_test_vertical {v})',
                    '(set g_animation_debug_rendering_on true)']
    expression = '(begin ' + ' '.join(commands) + ')'
    if not clear:
        exists = f'(>= (object_get_health {target.expression}) 0)'
        expression = f'(begin (if {exists} {expression}) {exists})'
    encode_expression(expression, PROTOCOLS[game])
    return expression


def start(session, *, screen='', horizontal=0, vertical=0, view=1, clear=False, expected_target=None,
          reference=None, latest_key=None):
    if session.info().state != 'connected':
        raise ConnectionError('Wait for the selected tool to connect')
    target = None if clear or reference is not None else target_for(session)
    if expected_target is not None and target is not expected_target:
        raise reach_model.ModelCommandError('The dropped object changed; reopen the blend graph')
    generation = session.info().connections
    if reference is None:
        command(session.protocol.game, target=target, screen=screen,
                horizontal=horizontal, vertical=vertical, view=view, clear=clear)

    def operation(client, deadline):
        if session.info().connections != generation:
            raise ConnectionError('The connection changed; apply the blend settings again')
        bound = reference.resolve(client, deadline) if reference is not None else target
        if target is not None:
            reach_model.validate_target(session, client, deadline, target, check_health=False)
        expression = command(session.protocol.game, target=bound, screen=screen,
            horizontal=horizontal, vertical=vertical, view=view, clear=clear)
        result = reach_model._request(client, deadline, expression)
        if not clear and (result.type_id != 5 or not result.value):
            raise reach_model.ModelCommandError('The animation target no longer exists; choose an object again')
        if clear and (result.type_id != 5 or not result.value):
            raise RuntimeError('The blend debugger did not clear its override')
        return 'Blend debugger cleared' if clear else f'Blend screen {screen} applied to {Path(bound.tag).name}'

    if latest_key is not None:
        return session._submit_latest_operation(latest_key, operation, 5)
    return session._submit_operation(operation, 5)


class BlendStream:
    """Continuously reapply the latest point, with at most one outstanding write."""
    def __init__(self, session, target, screen, view):
        self.session, self.target, self.screen, self.view = session, target, screen, view
        self.connections = session.info().connections
        self.future, self.sent, self.next_send = None, None, 0

    def tick(self, point, *, closing=False, blocked=False, now=None):
        info = self.session.info()
        if info.state != 'connected' or info.connections != self.connections:
            raise ConnectionError('The connection changed; reopen the blend graph')
        reference = self.target if callable(getattr(self.target, 'resolve', None)) else None
        if reference is None and self.session.model_target is not self.target:
            raise reach_model.ModelCommandError('The dropped object changed; reopen the blend graph')
        if self.future is not None:
            if not self.future.done():
                return False
            self.future.result()  # A failed write ends the stream; never retry it.
            self.future = None
        if closing and self.sent == point:
            return True
        now = time.monotonic() if now is None else now
        if blocked or now < self.next_send:
            return False
        self.future = start(self.session, screen=self.screen, horizontal=point[0], vertical=point[1],
                            view=self.view, expected_target=self.target if reference is None else None,
                            reference=reference)
        self.sent = point
        self.next_send = now + STREAM_INTERVAL
        return False

    def cancel(self):
        if self.future is not None:
            self.future.cancel()
