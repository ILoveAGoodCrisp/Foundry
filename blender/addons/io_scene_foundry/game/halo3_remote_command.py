"""H2/H3/ODST native commands with correlated, process-memory completion replies."""
import math
import select
import struct
import time

from .reach_remote_command import (RemoteCommandConnection, REACH_PROTOCOL,
                                  ScriptResult, ProtocolError, encode_expression, CAMERA_POLL_INTERVAL)

_DIGITS = 'ABCDEFGHIJKLMNOP'
PREFIX_SIZE = 21


class ScriptExecutionError(RuntimeError):
    """The engine replied with a script error; the connection remains usable."""


def request_prefix(request_id):
    if not 0 < request_id < 1 << 64:
        raise ValueError('Invalid HaloScript request ID')
    return 'FDR1' + ''.join(_DIGITS[(request_id >> shift) & 15] for shift in range(60, -1, -4)) + ':'


def read_reply(read, address, *, accept_started=False):
    """Read a coherent snapshot without suspending the game thread."""
    before = read(address + 28, 4)
    if struct.unpack('<I', before)[0] & 1:
        return None
    data = read(address, 32)
    if before != data[28:] or before != read(address + 28, 4):
        return None
    request_id, status, type_id, value, thread, compiling, _ = struct.unpack('<Q6I', data)
    if accept_started and status == 1 and type_id == 4 and thread != 0xffffffff and not compiling:
        # The evaluator owns a native thread for this void command. The caller
        # asked for acceptance only, so it can send Stop while playback sleeps.
        return request_id, 2, type_id, 0
    return request_id, status, type_id, value


class MemoryReplyConnection(RemoteCommandConnection):
    def __init__(self, connection, process, protocol):
        super().__init__(connection, protocol)
        self.process = process

    def request(self, expression, timeout=5.0, *, object_datum=None, object_epoch=None,
                wait_for_completion=True):
        encode_expression(expression, self.protocol)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('Timeout must be finite and positive')
        with self.lock:
            request_id = self.process.next_request_id()
            # H2/H3/ODST share Reach's command-7 framing. The native hook strips the
            # private token before passing the original expression to HaloScript.
            frame = encode_expression(request_prefix(request_id) + expression, REACH_PROTOCOL)
            deadline = time.monotonic() + timeout
            try:
                if object_datum is not None:
                    self.process.bind_script_object(request_id, object_datum, object_epoch)
                self.socket.settimeout(timeout)
                self.socket.sendall(frame)
                while True:
                    self.poll_camera(deadline)
                    if self.socket.fileno() < 0:
                        raise ConnectionError('HaloScript connection was interrupted')
                    if self.process.poll() is not None:
                        raise ConnectionError('The tool has exited')
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError('HaloScript completion timed out; the command may still be running')
                    reply = (self.process.script_reply() if wait_for_completion
                             else self.process.script_reply(accept_started=True))
                    if reply is not None and reply[0] == request_id:
                        _, status, type_id, value = reply
                        if status == 2:
                            # Object results are salted 32-bit datums, not pointers.
                            object_types = {'halo2': range(50, 56), 'halo3': range(65, 72),
                                            'halo3odst': range(67, 74)}.get(self.protocol.game, ())
                            if not 4 <= type_id <= 8 and type_id not in object_types:
                                raise ScriptExecutionError(
                                    f'Command completed, but HaloScript return type {type_id} is not supported yet')
                            return ScriptResult(type_id, value)
                        if status == 3:
                            raise ScriptExecutionError('HaloScript compilation failed; check the tool console')
                        if status == 4:
                            raise ScriptExecutionError('HaloScript execution failed or was aborted; check the tool console')
                        if status != 1:
                            raise ProtocolError('Invalid HaloScript completion state')
                    readable, _, _ = select.select([self.socket], [], [],
                        min(remaining, CAMERA_POLL_INTERVAL if self.on_poll is not None else 0.02))
                    if readable:
                        chunk = self.socket.recv(8192)
                        if not chunk:
                            raise ConnectionError('The tool closed the remote-command connection')
                        self.decoder.feed(chunk)  # Other native commands may have network replies.
            except TimeoutError as exc:
                self.close()
                raise TimeoutError('HaloScript completion timed out; the command may have executed or may still be running') from exc
            except (OSError, ValueError):
                self.close()
                raise
            finally:
                if object_datum is not None:
                    self.process.clear_script_object()


# Retain the existing Python API while sharing the mailbox client with H2.
Halo3Connection = MemoryReplyConnection
