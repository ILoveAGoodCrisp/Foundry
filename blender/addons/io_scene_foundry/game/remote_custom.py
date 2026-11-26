"""Custom HaloScript input and native managed-loop command construction."""
import math
from dataclasses import dataclass
from pathlib import Path

from .reach_remote_command import PROTOCOLS, encode_expression
from . import reach_model

LOOP_GAMES = frozenset({'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'})
# sleep takes a signed short tick count. Keep 30 * seconds below its limit.
MAX_LOOP_TIME = 1092.0
OBJECT_PLACEHOLDER = '$'
TARGET_ITEMS = (
    ('NONE', 'None', 'Leave $ unchanged'),
    ('PLAYER', 'The Player', 'Replace $ with the first player'),
    ('DROPPED', 'Last Dropped Object', 'Replace $ with the last object dropped from this panel in the selected tool'),
    ('NAMED', 'Named Scenario Object', 'Replace $ with a name from the loaded scenario'),
    ('CUSTOM', 'Custom Expression', 'Replace $ with an expression that returns an object'),
    ('SELECTED', 'Selected Blender Object', 'Use the active scenario object, linked drop or tracked runtime object'),
)


def code_tokens(text, *, include_strings=False):
    """Offsets of code tokens, excluding comments and usually quoted strings."""
    index, block = 0, 0
    while index < len(text):
        if text.startswith(';*', index):
            block += 1
            index += 2
        elif block:
            if text.startswith('*;', index):
                block -= 1
                index += 2
            else:
                index += 1
        elif text[index] == ';':
            while index < len(text) and text[index] not in '\r\n': index += 1
        elif text[index] == '"':
            start = index
            index += 1
            while index < len(text):
                char = text[index]
                index += 1
                if char == '\\' and index < len(text): index += 1
                elif char == '"': break
            if include_strings: yield start, index, text[start:index]
        elif text[index].isspace() or text[index] in '(){}':
            index += 1
        else:
            start = index
            while index < len(text) and not text[index].isspace() and text[index] not in '(){};"': index += 1
            yield start, index, text[start:index]


def has_placeholder(text):
    return any(token == OBJECT_PLACEHOLDER for _, _, token in code_tokens(text))


def substitute(text, replacement):
    output, end = [], 0
    for start, stop, token in code_tokens(text):
        if token != OBJECT_PLACEHOLDER: continue
        output.extend((text[end:start], replacement))
        end = stop
    return ''.join((*output, text[end:]))


@dataclass(frozen=True)
class ObjectNames:
    names: tuple
    files: tuple

    def current(self):
        return all((path.stat().st_mtime_ns, path.stat().st_size) == stamp for path, stamp in self.files)


def read_object_names(tags_root, scenario, game):
    """Read object names from the loaded scenario and its children, read-only."""
    from ..tags.backend import TagDocument, read_only_tags
    root = Path(tags_root).resolve()
    names, files = {}, {}

    def visit(relative):
        path = (root / str(relative).replace('\\', '/')).resolve()
        if not path.is_relative_to(root):
            raise ValueError('Scenario references must be inside the current project tags folder')
        if path in files: return
        stamp = path.stat()
        files[path] = (stamp.st_mtime_ns, stamp.st_size)
        with TagDocument(path, tags_root=root, game=game, must_exist=True) as doc:
            for row in doc.block(doc.tag.root(), 'object names'):
                name = str(doc.value(row, 'name'))
                if name: names.setdefault(name.casefold(), name)
            children = next((field for key in ('child scenarios', '@child scenarios')
                             if (field := doc.tag.root().field(key)) is not None), None)
            for row in children.as_block() if children is not None else ():
                field = 'tag' if row.field('tag') is not None else 'child scenario'
                ref = doc.reference(row, field)
                if ref is not None: visit(ref.RelativePathWithExtension)

    with read_only_tags():
        visit(str(scenario).removesuffix('.scenario') + '.scenario')
    result = ObjectNames(tuple(sorted(names.values(), key=str.casefold)), tuple(files.items()))
    if not result.current(): raise ValueError('Scenario tags changed while reading object names; refresh the list')
    return result


def submit(session, expression, *, mode='NONE', custom='', name='', catalog=None, map_context=None,
           loop=False, loop_time=1, from_text=False, object_target=None):
    """Resolve placeholders at Run time, retaining the stored source verbatim."""
    tokens = tuple(code_tokens(expression))
    if mode == 'NONE' or not any(token == OBJECT_PLACEHOLDER for _, _, token in tokens):
        return session.submit(command(session.protocol.game, expression, loop=loop, loop_time=loop_time, from_text=from_text))
    target, datum = None, None
    game = session.protocol.game
    if mode == 'PLAYER':
        replacement = '(unit (list_get (players) 0))' if game == 'halo1' else '(player_get 0)'
    elif mode == 'CUSTOM':
        replacement = _console_body(custom)
        if has_placeholder(replacement):
            raise ValueError('The custom object expression cannot contain $')
        if not replacement.startswith(('(', '"')) and any(c.isspace() for c in replacement):
            replacement = f'({replacement})'
    elif mode == 'NAMED':
        if catalog is None or not name or name not in catalog.names or map_context is None:
            raise ValueError('Select an object from the currently loaded scenario')
        replacement = reach_model.quote(name)
    elif mode == 'DROPPED':
        target = getattr(session, 'model_target', None)
        if target is None:
            raise ValueError('Drop an object from this panel in the selected tool first')
        replacement, datum = reach_model._object_arguments(game, target)
    elif mode == 'SELECTED':
        if object_target is None or object_target.session is not session:
            raise ValueError('Select a Blender object linked to the selected game tool')
        replacement = 'NONE'  # The exact handle is resolved on the session worker.
    else:
        raise ValueError('Choose a valid object target')
    if mode in {'DROPPED', 'SELECTED'} and game in reach_model.BOUND_OBJECT_GAMES:
        # The legacy binder patches typed NONE literals in this compilation.
        # loop_it compiles a separate script later, outside that binding.
        if loop or any(token.casefold() == 'loop_it' for _, _, token in tokens):
            raise ValueError('This object target supports one-shot commands in H2/H3/ODST. Turn Loop off')
        if any(token.strip('"').casefold() == 'none' for _, _, token in code_tokens(expression, include_strings=True)):
            raise ValueError('H2/H3/ODST cannot mix this object target with explicit NONE literals in the same command')
    source = expression
    expression = command(game, substitute(expression, replacement), loop=loop, loop_time=loop_time, from_text=from_text)
    connections = session.info().connections

    def check():
        info = session.info()
        if info.state != 'connected' or info.connections != connections:
            raise ConnectionError('The tool connection changed; run the command again')
        if map_context is not None and session.process.model_context() != map_context:
            raise ValueError('The loaded scenario changed; select its object again')
        if catalog is not None and not catalog.current():
            raise ValueError('Scenario object names changed; refresh the list and select the object again')

    def operation(client, deadline):
        check()
        bound, command_text, object_datum = target, expression, datum
        if object_target is not None:
            bound = object_target.resolve(client, deadline)
            replacement, object_datum = reach_model._object_arguments(game, bound)
            command_text = command(game, substitute(source, replacement), loop=loop,
                loop_time=loop_time, from_text=from_text)
        if target is not None:
            reach_model.validate_target(session, client, deadline, target)
            check()
        return reach_model._request(client, deadline, command_text, object_datum=object_datum,
            object_epoch=bound.context[-1] if bound is not None and bound.context is not None else None)

    check()
    return session._submit_operation(operation, 10)


def _console_body(text):
    """Keep the native console command on one line without losing HS strings."""
    output, quoted, block, index = [], False, 0, 0
    while index < len(text):
        char = text[index]
        if block:
            if text.startswith(';*', index):
                block += 1
                index += 2
            elif text.startswith('*;', index):
                block -= 1
                index += 2
            else:
                index += 1
            continue
        if quoted:
            if char in '\r\n':
                raise ValueError('Quoted HaloScript text must stay on one line')
            if char == '\\' and index + 1 < len(text):
                if text[index + 1] in '\r\n':
                    raise ValueError('Quoted HaloScript text must stay on one line')
                output.extend(text[index:index + 2])
                index += 2
                continue
            if char == '"':
                quoted = False
        elif text.startswith(';*', index):
            output.append(' ')
            block = 1
            index += 2
            continue
        elif char == ';':
            while index < len(text) and text[index] not in '\r\n':
                index += 1
            continue
        elif char == '"':
            quoted = True
        elif char.isspace():
            char = ' '
        output.append(char)
        index += 1
    if quoted or block:
        raise ValueError('Close quoted text and block comments before running HaloScript')
    body = ''.join(output).strip()
    if not body:
        raise ValueError('Enter a HaloScript expression')
    return body


def command(game, expression, *, loop=False, loop_time=1.0, from_text=False):
    if game not in PROTOCOLS:
        raise ValueError('Select a supported HaloScript game')
    if not expression.strip():
        raise ValueError('Enter a HaloScript expression')
    if loop:
        if game not in LOOP_GAMES:
            raise ValueError('Halo 2 does not support loop_it')
        if (isinstance(loop_time, bool) or not isinstance(loop_time, (int, float))
                or not math.isfinite(loop_time) or not 0 <= loop_time <= MAX_LOOP_TIME):
            raise ValueError(f'Loop time must be between 0 and {MAX_LOOP_TIME:g} seconds')
        # The console truncates multiline brace strings. Remove comments and
        # flatten whitespace outside quoted text before appending the delay.
        body = _console_body(expression)
        # Console shorthand needs its own expression before the sleep is added.
        if not body.startswith('('):
            body = f'({body})'
        expression = f'(loop_it {{{body} (sleep (* {loop_time:.9g} 30))}})'
    elif from_text:
        # A Text datablock may contain multiple expressions and comments. Send
        # one native expression so every command runs, in order, exactly once.
        body = _console_body(expression)
        # Preserve console-style input such as `print "hello"` when a saved
        # inline command is loaded back into Text mode.
        expression = f'(begin {body})' if body.startswith('(') else body
    encode_expression(expression, PROTOCOLS[game])
    return expression


def stop_command(game):
    if game not in LOOP_GAMES:
        raise ValueError('This game does not support loop_clear')
    return '(loop_clear)'
