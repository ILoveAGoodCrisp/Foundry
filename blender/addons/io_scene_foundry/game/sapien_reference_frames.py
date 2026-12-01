"""Bounded engine-side reference-frame node snapshots for Blender editors."""
from contextlib import contextmanager
import struct

from .reach_remote_patch import _Code
from . import sapien_sync_native as native
from .sapien_edit_status import PendingEdit
from .sapien_staging import Arena
from ..tags import scenario_reference_frames as frames
from ..tags.scenario_reference_frames import Transform


RECORD = 80
# One snapshot can hold all 32 previous point frames and the new set anchor.
MAX_QUERIES = min(64, (native.REFERENCE_FRAME_REQUEST - native.REFERENCE_FRAME_DATA) // RECORD)
UNWIND = bytes.fromhex('01 07 04 00 07 52 03 70 02 60 01 30')


def read_table(owner):
    address, count, guards = owner.block_data(owner.root + 0x728, 16, frames.MAX_FRAMES)
    raw = owner.process.read(address, count * 16) if count else b''
    layout = tuple(frames.Frame.decode(raw[i:i+16]) for i in range(0, len(raw), 16))
    if raw:
        guards.append((address, raw))
    return layout, raw, guards


class FramePublication:
    """Stage a shared frame tail alongside its consumer in one guarded exchange."""
    def __init__(self, owner, desired, *, may_add=(), known=()):
        current, self.raw, self.guards = read_table(owner)
        if known and current[:len(known)] != known:
            raise PendingEdit('Loaded reference frames changed in Sapien. Reload Live View.')
        try:
            self.layout, self.slots = frames.live_layout(current, desired)
        except ValueError as exc:
            raise PendingEdit(str(exc)) from exc
        added = self.layout[len(current):]
        if not set(added).issubset(may_add):
            raise PendingEdit('An existing scenario reference frame is missing in Sapien. Reload Live View.')
        if added:
            try:
                frames.validate_additions(owner.document, current, added)
            except ValueError as exc:
                raise PendingEdit(str(exc)) from exc
        self.owner = owner
        self.append = (len(current), len(self.layout)) if added else None
        self.payload = self.raw + b''.join(frame.pack() for frame in added)
        self.write = None
        self.published = False

    @contextmanager
    def stage(self, deadline):
        if self.append is None:
            yield self
            return
        header, old = self.guards[0]
        arena = Arena(self.owner, capacity=1)
        try:
            replacement = arena.allocate(len(self.layout), 16, old[8:], deadline, limit=frames.MAX_FRAMES)
            arena.write(replacement.address, self.payload)
            self.guards = [*self.guards, *arena.guards, (replacement.address, self.payload)]
            self.write = header, old, replacement.header
            try:
                yield self
            finally:
                if self.published:
                    arena.published(replacement, old)
        finally:
            arena.close(deadline)


def node_callback(base, start):
    """Read the actual node matrix from the same array as Reach's AI frame code."""
    code = _Code(start)
    code.emit(bytes.fromhex('53 56 57 48 83 ec 30 49 8b d8 8b f2 44 89 4c 24 28'))
    code.call(base + 0x1073950)  # Object identifier to current salted handle.
    code.emit(bytes.fromhex('83 f8 ff'))
    code.jump(b'\x0f\x84', 'unavailable')
    code.emit(bytes.fromhex('8b f8 8b c8 ba ff ff ff ff'))
    code.call(base + 0x108e870)  # Nullable, salt-checked object lookup.
    code.emit(bytes.fromhex('48 85 c0'))
    code.jump(b'\x0f\x84', 'unavailable')
    code.emit(bytes.fromhex('83 7c 24 28 00')); code.jump(b'\x0f\x84', 'node')
    code.emit(bytes.fromhex('8b cf')); code.call(base + 0x1fd760)
    code.emit(bytes.fromhex('84 c0')); code.jump(b'\x0f\x84', 'unavailable')
    code.label('node')
    code.emit(bytes.fromhex('8b cf 48 8d 54 24 20'))
    code.call(base + 0x1081370)  # Object node matrices and count.
    code.emit(bytes.fromhex('48 85 c0'))
    code.jump(b'\x0f\x84', 'unavailable')
    code.emit(bytes.fromhex('3b 74 24 20'))
    code.jump(b'\x0f\x83', 'unavailable')
    code.emit(bytes.fromhex('48 6b d6 34 48 03 c2 0f 10 00 0f 11 03 0f 10 40 10 0f 11 43 10 '
                            '0f 10 40 20 0f 11 43 20 8b 40 30 89 43 30 89 7b 34 b8 01 00 00 00'))
    code.jump(b'\xe9', 'done')
    code.label('unavailable'); code.emit(b'\x33\xc0')
    code.label('done'); code.emit(bytes.fromhex('48 83 c4 30 5f 5e 5b c3'))
    return code.finish()


def append_callback(base, start):
    """Bind appended frames with Reach's normal object creation notification."""
    c = _Code(start)
    c.emit(bytes.fromhex('53 56 57 48 83 ec 30 48 8d 99 28 07 00 00 8b f2 41 8b f8'))
    c.emit(bytes.fromhex('81 ff 96 00 00 00')); c.jump(b'\x0f\x87', 'done')
    c.emit(bytes.fromhex('3b 3b')); c.jump(b'\x0f\x85', 'done')
    # Unavailable while Reach is tearing down the map's AI state.
    c.emit(bytes.fromhex('65 48 8b 04 25 58 00 00 00'))
    c.rip(b'\x8b\x15', base + 0x3f472a8)
    c.emit(bytes.fromhex('48 8b 04 d0 48 85 c0')); c.jump(b'\x0f\x84', 'done')
    c.emit(bytes.fromhex('48 83 b8 28 04 00 00 00')); c.jump(b'\x0f\x84', 'done')
    c.label('next')
    c.emit(bytes.fromhex('3b f7')); c.jump(b'\x0f\x83', 'done')
    c.emit(bytes.fromhex('48 8b cb 8b d6 41 b8 10 00 00 00'))
    c.call(base + 0x3cd700)  # Native array element (16-byte frame row).
    c.emit(bytes.fromhex('48 8b c8')); c.call(base + 0x1073950)
    c.emit(bytes.fromhex('83 f8 ff')); c.jump(b'\x0f\x84', 'advance')
    c.emit(bytes.fromhex('89 44 24 20 8b c8 ba ff ff ff ff')); c.call(base + 0x108e870)
    c.emit(bytes.fromhex('48 85 c0')); c.jump(b'\x0f\x84', 'advance')
    c.emit(bytes.fromhex('8b 4c 24 20')); c.call(base + 0x1fd7f0)
    c.label('advance'); c.emit(bytes.fromhex('ff c6')); c.jump(b'\xe9', 'next')
    c.label('done'); c.emit(bytes.fromhex('48 83 c4 30 5f 5e 5b c3'))
    return c.finish()


def sample(session, expected, frames, deadline, *, require_anchor=False):
    """Read only the requested nodes. Missing objects remain unresolvable."""
    frames = tuple(dict.fromkeys(frames))
    if len(frames) > MAX_QUERIES:
        raise ValueError('Too many reference-frame nodes in one preview.')
    if not frames:
        return {}
    process = session.process
    native.require_ready(process)
    at = process.sapien_sync_callback + native.REFERENCE_FRAME_DATA
    requests = bytearray(RECORD * len(frames))
    operations, guards = [], []
    for i, frame in enumerate(frames):
        frame.projection
        address = at + i * RECORD
        identity = frame.object_id.pack()
        requests[i * RECORD:i * RECORD + 8] = identity
        guards.append((address, identity))
        operations.append((50, address, frame.node, address + 16, int(require_anchor)))
    process.write(at, bytes(requests))
    found = native.exchange(session, expected, guards, (), deadline, operations=operations)
    payload = process.read(at, len(requests))
    transforms = {}
    for i, (frame, ok) in enumerate(zip(frames, found)):
        if ok:
            raw = struct.unpack_from('<13f', payload, i * RECORD + 16)
            try:
                transforms[frame] = Transform.from_node(frame, raw)
            except ValueError:
                continue
    return transforms
