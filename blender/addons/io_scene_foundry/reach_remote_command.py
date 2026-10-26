"""Editing-kit remote_command wire protocol, independent of Blender.

The tool connects OUT to a localhost server; Foundry assigns a port per tool. Stock 2023
tools require the activation/compatibility fixes documented in
REACH_RUNTIME_PATCHES.md. This module does not launch, hook or patch processes.
"""
from dataclasses import dataclass
import math
import re
import select
import socket
import struct
import threading
import time

MAX_EXPRESSION_BYTES = 1020  # Native encoder needs version, NUL and packet ID.
MAX_PACKET_BYTES = 1024
MAX_PAYLOAD_BYTES = 8 * 1024 * 1024
CAMERA_POLL_INTERVAL = 1 / 120
_HEADER = re.compile(rb'>RCN([0-9]+):([0-9]+)/')


@dataclass(frozen=True)
class WireProtocol:
    game: str
    expression_kind: int
    result_kind: int | None
    max_expression_bytes: int = MAX_EXPRESSION_BYTES


PROTOCOLS = {
    'halo2': WireProtocol('halo2', 7, None, MAX_EXPRESSION_BYTES - 21),
    'halo3': WireProtocol('halo3', 7, None, MAX_EXPRESSION_BYTES - 21),
    'halo3odst': WireProtocol('halo3odst', 7, None, MAX_EXPRESSION_BYTES - 21),
    'reach': WireProtocol('reach', 7, 8),
    'halo4': WireProtocol('halo4', 11, 12),
    'halo2a': WireProtocol('halo2a', 11, 12),
}
REACH_PROTOCOL = PROTOCOLS['reach']


class ProtocolError(ValueError):
    pass


def encode_expression(expression: str, protocol=REACH_PROTOCOL) -> bytes:
    """Encode an ASCII HaloScript expression as a complete TCP frame."""
    text = expression.encode('ascii')
    if not text or b'\0' in text or len(text) > protocol.max_expression_bytes:
        raise ValueError(f'Expression must contain 1–{protocol.max_expression_bytes} ASCII bytes and no NUL')
    packet = b'\x01' + text + b'\0' + bytes([protocol.expression_kind])
    return f'>RCN{len(packet)}:0/'.encode('ascii') + packet


@dataclass(frozen=True)
class Packet:
    kind: int
    data: bytes
    payload: bytes


class FrameDecoder:
    """Incrementally decode fragmented or coalesced TCP frames."""
    def __init__(self):
        self.buffer = bytearray()

    def feed(self, data: bytes) -> list[Packet]:
        self.buffer.extend(data)
        result = []
        while self.buffer:
            slash = self.buffer.find(b'/')
            if slash < 0:
                if len(self.buffer) >= 32:
                    raise ProtocolError('Remote-command header exceeds 31 bytes')
                break
            if slash >= 31:
                raise ProtocolError('Remote-command header exceeds 31 bytes')
            match = _HEADER.fullmatch(self.buffer[:slash + 1])
            if match is None:
                raise ProtocolError('Invalid remote-command header')
            total, payload_size = map(int, match.groups())
            packet_size = total - payload_size
            if not 2 <= packet_size <= MAX_PACKET_BYTES or not 0 <= payload_size <= MAX_PAYLOAD_BYTES:
                raise ProtocolError('Invalid remote-command frame sizes')
            end = slash + 1 + total
            if len(self.buffer) < end:
                break
            packet = bytes(self.buffer[slash + 1:slash + 1 + packet_size])
            payload = bytes(self.buffer[slash + 1 + packet_size:end])
            del self.buffer[:end]
            if packet[0] != 1:
                raise ProtocolError('Unsupported remote-command packet version')
            result.append(Packet(packet[-1], packet[1:-1], payload))
        return result


@dataclass(frozen=True)
class ScriptResult:
    type_id: int
    raw_value: int
    payload: bytes = b''

    @classmethod
    def from_packet(cls, packet: Packet, protocol=REACH_PROTOCOL):
        if packet.kind != protocol.result_kind or len(packet.data) != 8:
            raise ProtocolError('Expected an eight-byte HaloScript result')
        return cls(*struct.unpack('>II', packet.data), packet.payload)

    @property
    def value(self):
        """Decode common scalar types; retain raw bits for other engine types.

        Requires the reply-type initialization fix. String packet decoding is
        supported, but native string-returning expressions are not yet working
        in live tests. Payloads stay bytes: character encoding is not negotiated.
        """
        if self.type_id == 4:
            return None
        if self.type_id == 5:
            return bool(self.raw_value & 0xff)
        if self.type_id == 6:
            return struct.unpack('>f', struct.pack('>I', self.raw_value))[0]
        if self.type_id == 7:
            return struct.unpack('>h', struct.pack('>H', self.raw_value & 0xffff))[0]
        if self.type_id == 8:
            return struct.unpack('>i', struct.pack('>I', self.raw_value))[0]
        if self.type_id in (9, 11):
            return self.payload.removesuffix(b'\0')
        return self.raw_value


class RemoteCommandConnection:
    """One serialized request at a time on an accepted loopback connection.

    The native protocol has no request IDs or explicit compile-error response.
    On timeout or malformed input this connection is closed: a command may have
    executed, so callers must not automatically retry commands with side effects.
    """
    def __init__(self, connection: socket.socket, protocol=REACH_PROTOCOL):
        if connection.getpeername()[0] != '127.0.0.1':
            raise ValueError('Only IPv4 localhost connections are supported')
        self.socket = connection
        self.protocol = protocol
        self.decoder = FrameDecoder()
        self.lock = threading.Lock()
        self.on_poll = None  # Session worker may send a pending native camera packet.
        self._camera_no_delay = False

    def close(self):
        self.socket.close()

    def send_camera(self, frame, timeout):
        """Worker-only send of a native camera packet; there is no result to read.

        Called between requests or by their polling loop, never concurrently
        with another socket writer. Keep backpressure bounded as well.
        """
        try:
            if not self._camera_no_delay:
                # A stream of small packets with no application replies must
                # not wait for Nagle/delayed-ACK batching between camera poses.
                self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self._camera_no_delay = True
            self.socket.settimeout(min(timeout, 0.1))
            self.socket.sendall(frame)
        except OSError:
            self.close()
            raise

    def poll_camera(self, deadline):
        if self.on_poll is not None:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                self.on_poll(remaining)

    def request(self, expression: str, timeout: float = 5.0) -> ScriptResult:
        frame = encode_expression(expression, self.protocol)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('Timeout must be finite and positive')
        with self.lock:
            deadline = time.monotonic() + timeout
            try:
                self.socket.settimeout(timeout)
                self.socket.sendall(frame)
                while True:
                    self.poll_camera(deadline)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError('HaloScript reply timed out; the command may have executed')
                    self.socket.settimeout(remaining)
                    if self.on_poll is not None:
                        readable, _, _ = select.select([self.socket], [], [], min(remaining, CAMERA_POLL_INTERVAL))
                        if not readable:
                            continue
                    chunk = self.socket.recv(8192)
                    if not chunk:
                        raise ConnectionError('The tool closed the remote-command connection')
                    replies = [ScriptResult.from_packet(p, self.protocol) for p in self.decoder.feed(chunk)
                               if p.kind == self.protocol.result_kind]
                    if len(replies) > 1:
                        raise ProtocolError('Unexpected extra data following the HaloScript reply')
                    if replies:
                        return replies[0]
            except TimeoutError as exc:
                self.close()
                raise TimeoutError('HaloScript reply timed out; the command may have executed') from exc
            except (OSError, ValueError):
                self.close()
                raise
