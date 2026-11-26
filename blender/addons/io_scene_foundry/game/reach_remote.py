"""Live HaloScript sessions. Workers use no Blender APIs.

submit() returns a concurrent.futures.Future[ScriptResult]; execute() waits for
that result and is intended for scripts outside Blender's UI thread. A PID (or
a project containing exactly one session) selects the destination explicitly.
Connections reconnect automatically. Requests are never replayed.
"""
from collections import deque
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
import math
import os
from pathlib import Path
import select
import socket
import threading
import time

from .reach_remote_command import (RemoteCommandConnection, ProtocolError, encode_expression,
                                   PROTOCOLS, REACH_PROTOCOL, CAMERA_POLL_INTERVAL)
from .halo3_remote_command import MemoryReplyConnection, ScriptExecutionError


@dataclass(frozen=True)
class SessionInfo:
    pid: int
    executable: str
    project_path: str
    state: str
    detail: str
    port: int
    connections: int
    game: str = 'reach'
    live_view: bool = False


def _project_key(path):
    return os.path.normcase(str(Path(path).resolve()))


def _close_socket(sock):
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        sock.close()


def _close_client(client):
    if client.socket is not None:
        _close_socket(client.socket)
    client.close()


class RemoteSession:
    RETRY_INTERVAL = 2.0
    MAX_QUEUED = 128

    def __init__(self, process, listener, project_path, *, on_closed=None, protocol=REACH_PROTOCOL):
        self.process = process
        self.protocol = protocol
        self.pid = process.pid
        self.executable = str(process.exe)
        self.project_path = _project_key(project_path)
        self.port = listener.getsockname()[1] if listener is not None else 0
        self._listener = listener
        self._lock = threading.RLock()
        self._pending = deque()
        self._camera_pending = None  # Latest unsent pose, outside the script queue.
        self._stop = threading.Event()
        self._change = threading.Event()
        self._enabled = True
        self._client = None
        self._state = 'connecting'
        self._detail = 'Waiting for the tool to finish loading'
        self._connections = 0
        self.model_target = None
        self.live_view = False  # Explicit launch intent; ordinary TagTest stays separate.
        self.script_compiler = False  # Private temporary host, not a selectable editor.
        self._model_check_at = 0.0
        self._on_closed = on_closed
        self._thread = threading.Thread(target=self._run, name=f'Foundry HaloScript {self.pid}', daemon=True)

    def start(self):
        self._thread.start()
        return self

    def info(self):
        with self._lock:
            return SessionInfo(self.pid, self.executable, self.project_path, self._state,
                               self._detail, self.port, self._connections, self.protocol.game,self.live_view)

    @contextmanager
    def current_connection(self, generation):
        """Keep disconnect and reconnect from interrupting a request publication."""
        with self._lock:
            if (self._connections != generation or self._state != 'connected' or not self._enabled
                    or self._change.is_set() or self._stop.is_set() or self._client is None or self._client.closed):
                raise ConnectionError('The Sapien connection changed. Reopen Live View to keep editing.')
            yield

    def _status(self, state, detail):
        with self._lock:
            self._state, self._detail = state, detail

    def submit(self, expression, timeout=5.0):
        encode_expression(expression, self.protocol)  # Validate before queuing anything.
        return self._enqueue(expression, timeout)

    def _submit_latest(self, key, expression, timeout=5.0):
        """Replace an unsent slider update and queue the new value in order."""
        encode_expression(expression, self.protocol)
        return self._enqueue(expression, timeout, key=key)

    def _submit_latest_operation(self, key, operation, timeout=5.0):
        """Coalesce a live edit whose target must be checked on the worker."""
        return self._enqueue(operation, timeout, key=key)

    def _submit_operation(self, operation, timeout=30.0):
        """Serialize a bounded compound operation with ordinary script requests.

        operation(client, deadline) runs on the socket worker and must not use
        Blender APIs. It must honor the shared deadline and never replay work.
        """
        return self._enqueue(operation, timeout)

    def _enqueue(self, work, timeout, *, key=None):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('HaloScript timeout must be finite and positive')
        future = Future()
        previous = None
        with self._lock:
            if self._stop.is_set() or self._state in {'closed', 'exited', 'error'}:
                raise ConnectionError('This HaloScript session has ended; launch the tool again')
            if not self._enabled:
                raise ConnectionError('HaloScript is disconnected; reconnect first')
            if key is not None:
                if self._change.is_set() or self._state != 'connected':
                    raise ConnectionError('Live settings require a connected tool')
                previous = next((item for item in self._pending if item[3] == key), None)
                if previous is not None:
                    self._pending.remove(previous)
            if len(self._pending) >= self.MAX_QUEUED:
                raise RuntimeError('The HaloScript request queue is full')
            self._pending.append((future, work, time.monotonic() + timeout, key))
        if previous is not None:
            previous[0].cancel()
        return future

    def execute(self, expression, timeout=5.0):
        return self.submit(expression, timeout).result()

    def _submit_camera(self, frame, timeout):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('Camera timeout must be finite and positive')
        future = Future()
        with self._lock:
            if (self._stop.is_set() or self._change.is_set() or not self._enabled
                    or self._state != 'connected'):
                raise ConnectionError('Camera sync requires a connected tool')
            previous = self._camera_pending
            # This is the desired camera state, not a queued script command.
            # It stays current until replaced/cancelled, even if a compound
            # operation temporarily keeps the worker away from its polling loop.
            self._camera_pending = (future, frame, timeout)
        if previous is not None:
            previous[0].cancel()
        return future

    def _send_camera(self, timeout=0.1):
        """Run only on the socket worker, including while awaiting script replies."""
        with self._lock:
            item, self._camera_pending = self._camera_pending, None
            ready = self._enabled and not self._change.is_set() and not self._stop.is_set()
        if item is None:
            return
        future, frame, send_timeout = item
        if not future.set_running_or_notify_cancel():
            return
        if not ready:
            future.set_exception(ConnectionError('Camera sync stopped; camera was not sent'))
            return
        try:
            self._client.send_camera(frame, min(timeout, send_timeout))
        except (OSError, ValueError) as exc:
            future.set_exception(exc)
            raise
        else:
            future.set_result(None)

    def _interrupt_connection(self):
        with self._lock:
            if self._client:
                _close_client(self._client)

    def disconnect(self):
        with self._lock:
            self._enabled = False
            self._change.set()
        self._interrupt_connection()

    def reconnect(self):
        with self._lock:
            if self._stop.is_set():
                raise ConnectionError('The tool session has ended')
            self._enabled = True
            self._change.set()
        self._interrupt_connection()

    def close(self):
        """Detach without killing the editor/game or touching its saved files."""
        self._stop.set()
        self._interrupt_connection()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=2)

    def _drop(self, detail):
        with self._lock:
            # Camera poses belong to this connection and must never be replayed.
            if self._camera_pending is not None:
                self._camera_pending[0].cancel()
                self._camera_pending = None
            # Slider updates are tied to the connection where they were made.
            slider_updates = [item[0] for item in self._pending if item[3] is not None]
            self._pending = deque(item for item in self._pending if item[3] is None)
            self.model_target = None
            if self._client:
                _close_client(self._client)
                self._client = None
            self._status('reconnecting', detail)
        for future in slider_updates:
            future.cancel()

    def _expire(self, *, all_requests=False):
        expired = []
        now = time.monotonic()
        with self._lock:
            if self._camera_pending is not None and all_requests:
                expired.append(self._camera_pending[0])
                self._camera_pending = None
            keep = deque()
            for item in self._pending:
                if all_requests or item[2] <= now:
                    expired.append(item[0])
                elif not item[0].cancelled():
                    keep.append(item)
            self._pending = keep
        for future in expired:
            if future.set_running_or_notify_cancel():
                if all_requests:
                    future.set_exception(ConnectionError('HaloScript disconnected; queued command was not sent'))
                else:
                    future.set_exception(TimeoutError('HaloScript was not ready before the deadline; command was not sent'))

    def _run(self):
        next_retry = time.monotonic() + self.RETRY_INTERVAL
        try:
            while not self._stop.is_set():
                if self.process.poll() is not None:
                    self._status('exited', 'The tool has exited')
                    break
                if self.process.registration_failed():
                    self._status('error', 'The tool could not initialize the HaloScript hook')
                    break
                self._expire()
                if self._change.is_set():
                    with self._lock:
                        self._change.clear()
                        enabled = self._enabled
                    self._drop('Reconnecting to the tool')
                    self.process.connect(enabled)
                    next_retry = time.monotonic() + self.RETRY_INTERVAL
                    if not enabled:
                        self._expire(all_requests=True)
                        self._status('disconnected', 'Disconnected; the tool is still open')
                if not self._enabled:
                    self._stop.wait(0.05)
                    continue
                if self._client is None:
                    if time.monotonic() >= next_retry:
                        self.process.connect()
                        next_retry = time.monotonic() + self.RETRY_INTERVAL
                    if self.protocol.game == 'halo1':
                        from .halo1_remote_command import MailboxConnection
                        with self._lock:
                            self._client = MailboxConnection(self.process, self.protocol)
                    else:
                        readable, _, _ = select.select([self._listener], [], [], 0.05)
                        if not readable:
                            continue
                        connection, peer = self._listener.accept()
                        if peer[0] != '127.0.0.1':
                            connection.close()
                            continue
                        with self._lock:
                            self._client = (MemoryReplyConnection(connection, self.process, self.protocol)
                                            if self.protocol.game in {'halo2', 'halo3', 'halo3odst'}
                                            else RemoteCommandConnection(connection, self.protocol))
                    try:
                        # A socket alone does not establish scripting readiness.
                        result = self._client.request('(+ 0 0)', 3.0)
                        if result.type_id != 6 or result.value != 0.0:
                            raise ProtocolError(f'Unexpected HaloScript readiness reply: '
                                                f'type={result.type_id}, raw=0x{result.raw_value:08X}')
                    except (OSError, ValueError, ScriptExecutionError) as exc:
                        self._drop(str(exc))
                        next_retry = time.monotonic() + self.RETRY_INTERVAL
                    else:
                        with self._lock:
                            self._connections += 1
                        self._client.on_poll = self._send_camera
                        self._status('connected', 'Ready for HaloScript commands')
                    continue
                try:
                    self._send_camera()
                except (OSError, ValueError) as exc:
                    self._drop(str(exc))
                    next_retry = time.monotonic() + self.RETRY_INTERVAL
                    continue
                if self.model_target is not None and time.monotonic() >= self._model_check_at:
                    from .reach_model import refresh_target
                    refresh_target(self)
                    self._model_check_at = time.monotonic() + 0.5
                with self._lock:
                    item = self._pending.popleft() if self._pending else None
                if item:
                    future, expression, deadline, _ = item
                    if not future.set_running_or_notify_cancel():
                        continue
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        future.set_exception(TimeoutError('HaloScript command expired before it was sent'))
                        continue
                    try:
                        result = (expression(self._client, deadline) if callable(expression)
                                  else self._client.request(expression, remaining))
                    except Exception as exc:
                        # Compound operations also raise ValueError/OSError for
                        # local validation, cancelled picks and stale bindings.
                        # The transport closes its socket on a failed exchange
                        # (including a timeout with an uncertain reply). Only
                        # those failures require reconnecting; never replay work.
                        future.set_exception(exc)
                        if self._client.closed or isinstance(exc, ProtocolError):
                            self._drop(str(exc))
                            next_retry = time.monotonic() + self.RETRY_INTERVAL
                    else:
                        future.set_result(result)
                    continue
                if self.protocol.game == 'halo1':
                    self._stop.wait(CAMERA_POLL_INTERVAL)
                    continue
                try:
                    readable, _, _ = select.select([self._client.socket], [], [], CAMERA_POLL_INTERVAL)
                    if readable:
                        data = self._client.socket.recv(8192)
                        if not data:
                            raise ConnectionError('The tool disconnected; reconnecting')
                        if any(p.kind == self.protocol.result_kind for p in self._client.decoder.feed(data)):
                            raise ProtocolError('Unexpected HaloScript reply without a request')
                except (OSError, ValueError) as exc:
                    self._drop(str(exc))
                    next_retry = time.monotonic() + self.RETRY_INTERVAL
        except Exception as exc:
            self._status('error', str(exc))
        finally:
            self._stop.set()
            try:
                if self.process.poll() is None:
                    self.process.connect(False)
            except OSError:
                pass
            self._interrupt_connection()
            if self._listener is not None:
                self._listener.close()
            self._expire(all_requests=True)
            self.process.close()
            if self._state not in {'exited', 'error'}:
                self._status('closed', 'Detached; the tool is still open')
            if self._on_closed:
                self._on_closed(self)


_sessions = {}
_sessions_lock = threading.RLock()


def _remove(session):
    with _sessions_lock:
        if _sessions.get(session.pid) is session:
            del _sessions[session.pid]


def launch(command, cwd, *, memory_patches=(), game=None, mouse_plan=None, version_plan=None, sapien_plan=None, start_hidden=False, close_with_parent=False, script_compiler=False):
    """Launch a verified tool with remote commands; apply loop_it fixes to Reach."""
    from .reach_remote_patch import Image, ReachProcess
    image = Image(Path(command[0]).read_bytes())
    if game is not None and image.profile.game != game:
        raise ValueError('The HaloScript executable does not match the selected project game')
    listener = None if image.profile.game == 'halo1' else socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    process = None
    try:
        if listener is not None:
            if os.name == 'nt':
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind(('127.0.0.1', 0))
            listener.listen(4)
        runtime_options = {'mouse_plan': mouse_plan} if mouse_plan is not None else {}
        if start_hidden: runtime_options['start_hidden'] = True
        if close_with_parent: runtime_options['close_with_parent'] = True
        if version_plan is not None:
            runtime_options['version_plan'] = version_plan
        if sapien_plan is not None:
            runtime_options['sapien_plan'] = sapien_plan
        process = ReachProcess(command, cwd, listener.getsockname()[1] if listener is not None else 0, image=image,
                               memory_patches=memory_patches, **runtime_options)
        session = RemoteSession(process, listener, cwd, on_closed=_remove,
                                protocol=PROTOCOLS[image.profile.game])
        session.script_compiler = bool(script_compiler)
        with _sessions_lock:
            _sessions[session.pid] = session
        return session.start()
    except BaseException:
        if listener is not None:
            listener.close()
        if process:
            with _sessions_lock:
                _sessions.pop(process.pid, None)
            process.terminate()  # Only this incomplete launch, never an existing editor.
            process.close()
        raise


def sessions(project_path=None):
    key = _project_key(project_path) if project_path is not None else None
    with _sessions_lock:
        return [s.info() for s in _sessions.values() if not getattr(s, 'script_compiler', False) and (key is None or s.project_path == key)]


def get_session(pid=None, *, project_path=None):
    key = _project_key(project_path) if project_path is not None else None
    with _sessions_lock:
        matches = [s for s in _sessions.values() if (pid is not None or not getattr(s, 'script_compiler', False))
                   and (pid is None or s.pid == int(pid))
                   and (key is None or s.project_path == key)]
    if not matches:
        raise ConnectionError('Launch a supported tool from Foundry with HaloScript Connection enabled')
    if len(matches) != 1:
        raise ValueError('More than one tool is open; select a process ID')
    return matches[0]


def submit(expression, *, pid=None, project_path=None, timeout=5.0):
    return get_session(pid, project_path=project_path).submit(expression, timeout)


def execute(expression, *, pid=None, project_path=None, timeout=5.0):
    return submit(expression, pid=pid, project_path=project_path, timeout=timeout).result()


def shutdown():
    with _sessions_lock:
        active = list(_sessions.values())
    for session in active:
        if getattr(session, 'script_compiler', False) and session.process.h:
            session.process.terminate()
        session.close()
