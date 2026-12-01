"""Animation capture lifecycle and completed-file checks, without Blender API."""
from dataclasses import dataclass
import math
from pathlib import Path
import re
import time

from .reach_model import quote
from .reach_remote_command import encode_expression
from . import animation_capture_origin, reach_model, remote_custom

GAMES = {'reach', 'halo4', 'halo2a'}
ORIGIN_ITEMS = (
    ('PLAYER', 'The Player', 'Use the first player as the capture origin'),
    ('DROPPED', 'Last Dropped Object', 'Use the last object dropped from this panel in the selected tool'),
    ('NAMED', 'Named Scenario Object', 'Choose an origin object from the loaded scenario'),
    ('CUSTOM', 'Custom Expression', 'Use a HaloScript expression that returns the origin object'),
    ('NONE', 'None', 'Record in world space without an origin object'),
    ('SELECTED', 'Selected Blender Object', 'Use the active scenario object, linked drop or tracked runtime object'),
)


def supported(session):
    return (session.protocol.game == 'reach' or session.protocol.game in {'halo4', 'halo2a'}
            and getattr(getattr(session, 'process', None), 'animation_capture_supported', False) is True)


def capture_path(project, name):
    """The engine appends .jmm and stores its base name in a 64-byte buffer."""
    name = name.strip()
    if name.lower().endswith('.jmm'):
        name = name[:-4]
    if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 _.-]{0,54}', name)
            or name.endswith(('.', ' ')) or '..' in name
            or name.split('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL',
                *(f'{p}{i}' for p in ('COM', 'LPT') for i in range(1, 10))}):
        raise ValueError('Use a capture name of 1–55 letters, numbers, spaces, dots, dashes or underscores')
    root = Path(project).resolve()
    if not root.is_dir():
        raise ValueError('The project folder is unavailable')
    path = root / (name + '.jmm')
    if path.is_symlink() or path.resolve().parent != root:
        raise ValueError('The capture file must be in the project folder, without a symbolic link')
    if path.exists() and not path.is_file():
        raise ValueError('The capture name points to a folder')
    return path


def file_stamp(path):
    try:
        stat = path.stat()
        return stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
    except FileNotFoundError:
        return None


def complete_jmm(path):
    """Reject a still-open capture's placeholder frame count or partial pose."""
    try:
        with Path(path).open() as stream:
            def line():
                return next(stream).partition(';')[0].strip()
            version = int(line())
            if version != 16395:
                return False
            int(line())  # checksum
            frames, fps, actors = int(line()), int(line()), int(line())
            line()  # actor name
            nodes = int(line())
            if frames < 1 or fps < 1 or actors != 1 or not 1 <= nodes <= 1024:
                return False
            for _ in range(nodes):
                if not line():
                    return False
                parent = int(line())
                if not -1 <= parent < nodes:
                    return False
            for _ in range(frames * nodes):
                for count in (3, 4, 1):
                    values = tuple(map(float, line().split()))
                    if len(values) != count or not all(math.isfinite(v) for v in values):
                        return False
            return not any(row.partition(';')[0].strip() for row in stream)
    except (OSError, ValueError, StopIteration, UnicodeError):
        return False


@dataclass
class Capture:
    session: object
    connections: int
    map_context: tuple
    path: Path
    previous_file: object = None
    status: str = 'STARTING'

    def validate(self):
        info = self.session.info()
        if info.state != 'connected' or info.connections != self.connections:
            raise ConnectionError('The recording connection changed; start a new capture')
        if self.session.process.model_context() != self.map_context:
            raise ValueError('The loaded map changed; start a new capture')


class Recorder:
    def __init__(self):
        self.captures = {}

    def get(self, session):
        capture = self.captures.get(session)
        if capture and capture.status in {'STARTING', 'RECORDING', 'STOPPING', 'FAILED'}:
            try:
                capture.validate()
            except (OSError, ValueError):
                capture.status = 'INVALID'
        return capture

    def clear(self):
        self.captures.clear()

    def start(self, session, name, origin='', timeout=10, *, origin_binding=None,
              origin_mode=None, origin_expression='', origin_catalog=None, object_target=None):
        if not supported(session):
            raise ValueError('Recording requires Reach or a verified H4 / 2AMP TagTest launched with HaloScript enabled')
        previous = self.get(session)
        if previous and previous.status in {'STARTING', 'RECORDING', 'STOPPING'}:
            try:
                previous.validate()
            except (OSError, ValueError):
                pass
            else:
                raise ValueError('Stop the current recording before starting another')
        context = session.process.model_context()
        if origin_binding is not None and origin_binding != (session.info().connections, context):
            raise ValueError('The origin object belongs to a previous map or connection; select it again')
        if not context[0]:
            raise ValueError('Load a scenario and enter the game first')
        path = capture_path(session.project_path, name)
        capture = Capture(session, session.info().connections, context, path, file_stamp(path))
        mode = origin_mode or ('NAMED' if origin.strip() else 'NONE')
        expression = None
        target = None
        if mode == 'PLAYER':
            expression = '(player_get 0)'
        elif mode == 'DROPPED':
            target = getattr(session, 'model_target', None)
            if target is None:
                raise ValueError('Drop an object from this panel in the selected tool first')
            expression = reach_model._object_arguments(session.protocol.game, target)[0]
        elif mode == 'NAMED':
            if not origin.strip():
                raise ValueError('Choose an origin object from the loaded scenario')
            expression = quote(origin.strip())
        elif mode == 'CUSTOM':
            expression = remote_custom._console_body(origin_expression)
            if remote_custom.has_placeholder(expression):
                raise ValueError('The origin expression cannot contain $')
            if not expression.startswith(('(', '"')) and any(c.isspace() for c in expression):
                expression = f'({expression})'
        elif mode == 'SELECTED':
            if object_target is None or object_target.session is not session:
                raise ValueError('Select a Blender object linked to this game tool')
        elif mode != 'NONE':
            raise ValueError('Choose a capture origin type')
        # list_get evaluates object expressions once. A tracked drop already
        # has its datum: numeric object literals cannot be parsed as object_list.
        resolve = f'(list_get {expression} 0)' if expression is not None and target is None else None
        if resolve is not None:
            encode_expression(resolve, session.protocol)
        capture_spec = animation_capture_origin.require_idle(session.process)
        # Empty string explicitly clears a previous capture's named origin.
        commands = (f'(animation_capture_set_file_name {quote(capture.path.stem)})',
                    f'(animation_capture_set_origin_object_name {quote(origin.strip() if mode == "NAMED" else "")})',
                    '(animation_capture_start_recording)')
        for command in commands:
            encode_expression(command, session.protocol)
        capture.validate()
        self.captures[session] = capture

        def operation(client, deadline):
            try:
                capture.validate()
                if capture.path.is_symlink():
                    raise ValueError('The capture path became a symbolic link')
                capture.previous_file = file_stamp(capture.path)
                result = client.request('(list_count (players))', max(.01, deadline - time.monotonic()))
                if not isinstance(result.value, (int, float)) or result.value < 1:
                    raise ValueError('Enter the game and possess a living character before recording')
                capture.validate()
                if origin_catalog is not None and not origin_catalog.current():
                    raise ValueError('Scenario object names changed; select the origin again')
                if mode != 'NONE':
                    if object_target is not None:
                        datum = object_target.resolve(client, deadline).entry[1]
                    elif target is not None:
                        reach_model.validate_target(session, client, deadline, target)
                        datum = target.entry[1]
                    else:
                        result = reach_model._request(client, deadline, resolve)
                        datum = result.raw_value if result.type_id > 11 else None
                    if type(datum) is not int or not 0 <= datum < 0xffffffff:
                        raise ValueError('The selected capture origin does not exist in game')
                    handle = datum if datum < 0x80000000 else datum - 0x100000000
                    health = reach_model._request(client, deadline, f'(object_get_health {handle})')
                    if health.type_id != 6 or health.value < 0:
                        raise ValueError('The selected capture origin no longer exists in game')
                animation_capture_origin.require_idle(session.process)
                # Capture configuration/start are console commands. Keep each
                # top-level, serialized in one operation on the selected tool.
                for command in commands:
                    capture.validate()
                    if command == commands[-1] and mode not in {'NAMED', 'NONE'}:
                        if object_target is not None:
                            object_target.resolve(client, deadline)
                        elif target is not None:
                            reach_model.validate_target(session, client, deadline, target)
                            capture.validate()
                        if time.monotonic() >= deadline:
                            raise TimeoutError('Recording request expired before setting its origin')
                        animation_capture_origin.set_object(session.process, datum)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError('Recording request expired; check the game before retrying')
                    client.request(command, remaining)
                capture.validate()
                if session.process.read(session.process.base + capture_spec.recording, 1) != b'\1':
                    raise ValueError('The game did not start recording; possess a living character and try again')
                capture.status = 'RECORDING'
                return capture
            except Exception:
                capture.status = 'FAILED'
                raise
        future = session._submit_operation(operation, timeout)
        future.add_done_callback(lambda done: setattr(capture, 'status', 'FAILED') if done.cancelled() else None)
        return future

    def stop(self, session, timeout=30):
        capture = self.get(session)
        if capture is None or capture.status not in {'RECORDING', 'FAILED'}:
            raise ValueError('Start a recording in this tool first')
        capture.validate()
        capture.status = 'STOPPING'

        def operation(client, deadline):
            try:
                capture.validate()
                client.request('(animation_capture_stop_recording)', max(.01, deadline - time.monotonic()))
                previous, stable_since = None, time.monotonic()
                while time.monotonic() < deadline:
                    capture.validate()
                    try:
                        if capture.path.is_symlink():
                            raise ValueError('The capture path became a symbolic link')
                        stamp = file_stamp(capture.path)
                        if stamp and stamp != capture.previous_file and stamp == previous and stamp[0] > 0:
                            if time.monotonic() - stable_since >= .3 and complete_jmm(capture.path):
                                capture.status = 'COMPLETE'
                                return capture
                        else:
                            previous, stable_since = stamp, time.monotonic()
                    except OSError:
                        previous, stable_since = None, time.monotonic()
                    time.sleep(min(.05, max(0, deadline - time.monotonic())))
                raise TimeoutError(f'No completed JMM yet; check the game console and import manually: {capture.path}')
            except Exception:
                capture.status = 'FAILED'
                raise
        future = session._submit_operation(operation, timeout)
        future.add_done_callback(lambda done: setattr(capture, 'status', 'FAILED') if done.cancelled() else None)
        return future
