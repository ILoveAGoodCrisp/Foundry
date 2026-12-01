"""Serialized H1 process mailbox transport; no sockets or remote threads."""
import struct
import threading
import time

from .halo1_remote_patch import COMMAND, TEXT, CAMERA, REPLY
from .reach_remote_command import ScriptResult, encode_expression, CAMERA_POLL_INTERVAL
from .halo3_remote_command import ScriptExecutionError


class MailboxConnection:
    socket = None

    def __init__(self, process, protocol):
        self.process, self.protocol = process, protocol
        self.on_poll = None
        self._closed = threading.Event()

    @property
    def closed(self):
        return self._closed.is_set()

    def close(self):
        self._closed.set()

    def poll_camera(self, deadline):
        if self.on_poll:
            self.on_poll(min(.1, max(.001, deadline - time.monotonic())))

    def _check(self, deadline):
        if self.closed or self.process.poll() is not None:
            raise ConnectionError('Halo 1 disconnected')
        if time.monotonic() >= deadline:
            raise TimeoutError('Halo 1 command timed out; it may still execute and was not replayed')

    def request(self, expression, timeout, *, wait_for_completion=True):
        encode_expression(expression, self.protocol)
        p, s = self.process, self.process.state
        deadline = time.monotonic() + timeout
        try:
            # Wait for the engine to acknowledge this connection generation and
            # finish any older command. Never reuse a live command buffer.
            while True:
                self._check(deadline)
                control, acknowledged = struct.unpack('<II', p.read(s, 8))
                pending = struct.unpack('<I', p.read(s + COMMAND, 4))[0]
                if control == acknowledged and not pending:
                    break
                self._closed.wait(CAMERA_POLL_INTERVAL)
            request_id = p.next_request_id()
            p.write(s + TEXT, expression.encode('ascii') + b'\0')
            p.write(s + REPLY, struct.pack('<Q6I', request_id, 0, 0, 0, 0xffffffff, 0, 0))
            p.write(s + COMMAND, struct.pack('<I', 1))
            while True:
                self._check(deadline)
                # Once the engine releases the command slot, subsequent commands
                # can run while this void script sleeps in its own native thread.
                if p.read(s + COMMAND, 4) != bytes(4):
                    self.poll_camera(deadline)
                    self._closed.wait(CAMERA_POLL_INTERVAL)
                    continue
                reply = p.read(s + REPLY, 32)
                identity, status, kind, value, thread, _, _ = struct.unpack('<Q6I', reply)
                if identity != request_id:
                    raise ConnectionError('Halo 1 command ownership changed')
                if not wait_for_completion and status == 1 and kind == 4 and thread != 0xffffffff:
                    return ScriptResult(4, 0)
                if status == 2:
                    # H1 type IDs share the scalar range with the later engines.
                    # Type 37 is an object datum (list_get), not a pointer.
                    # Pointer-valued results must never escape as empty strings.
                    if kind not in (4, 5, 6, 7, 8, 37):
                        raise ScriptExecutionError(f'Halo 1 return type {kind} is not supported; use a scalar query')
                    return ScriptResult(kind, value)
                if status == 3:
                    raise ScriptExecutionError('Halo 1 could not compile the expression; check the game console')
                if status == 4:
                    raise ScriptExecutionError('Halo 1 aborted the expression')
                self.poll_camera(deadline)
                self._closed.wait(CAMERA_POLL_INTERVAL)
        except (OSError, ValueError):
            self.close()
            raise

    def send_camera(self, frame, timeout):
        if self.closed:
            raise ConnectionError('Halo 1 disconnected')
        # Single writer, single consumer. Do not overwrite text while the game
        # parses it, or discard the final pose when the user stops navigating.
        s = self.process.state + CAMERA
        deadline = time.monotonic() + timeout
        while self.process.read(s, 4) != bytes(4):
            self._check(deadline)
            self._closed.wait(CAMERA_POLL_INTERVAL)
        if not frame.endswith(b'\0') or len(frame) > 256:
            raise ValueError('Invalid Halo 1 camera frame')
        self.process.write(s + 4, frame)
        self.process.write(s, struct.pack('<I', 1))
