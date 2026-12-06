"""Bounded engine-side reference-frame node snapshots for Blender editors."""
from contextlib import contextmanager
from math import isfinite
import struct

from .reach_remote_patch import _Code
from . import sapien_sync_native as native
from .sapien_edit_status import PendingEdit
from .sapien_staging import Arena
from ..tags import scenario_frame_users as users
from ..tags import scenario_reference_frames as frames
from ..tags.scenario_reference_frames import Transform


RECORD = 80
MARKER_MODE = 2
MARKER_RECORD = 128
MARKER_POSITION = 0x60  # Translation in Sapien's named-marker result.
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


class PlacementAnchorPending(PendingEdit):
    """A later frame-user edit can unblock the queued placement draft."""

    def __init__(self, cause):
        super().__init__(str(cause))
        self.identifier = cause.identifier


def placement_guards(owner, desired, changed):
    changes = users.changed_anchors({key: owner.model[key] for key in changed if key in owner.model}, desired)
    if not changes:
        return ()
    table, _, guards = read_table(owner)
    slots = users.matching_frames(table, changes)
    if slots:
        root, plan = users.scenario_fields()
        try:
            users.check_anchors(owner.document, slots, changes,
                                ((use.slot, use.label) for use in
                                 live_references(owner, owner.root, root, plan, slots, guards)))
        except users.AnchorInUse as exc:
            raise PlacementAnchorPending(exc) from exc
    return guards


def live_references(owner, address, definition, plan, wanted, guards, *,
                    count=1, path=(), indexed=False, ancestors=(), name_for=None):
    members = {name: (offset, size) for name, offset, size, _ in owner.layout.fields(definition)}
    stride = owner.layout.schema['structs'][definition]['size']
    direct = any(item.kind == 'selector' for item in plan)
    if direct:
        raw = owner.process.read(address, count * stride)
        guards.append((address, raw))
    for i in range(count):
        row = address + i * stride
        parent = (*path, i) if indexed else path
        names = (*ancestors, (len(path), row, definition)) if indexed and name_for else ancestors
        for item in plan:
            offset, size = members[item.name]
            label = (*parent, item.name)
            if item.kind == 'selector':
                if size != 2:
                    raise PendingEdit('Unverified Reach frame selector width.')
                index, = struct.unpack_from('<h', raw, i * stride + offset)
                if index in wanted:
                    display = tuple((slot, name_for(at, kind)) for slot, at, kind in names)
                    yield users.Use(index, label, display)
            elif item.kind == 'struct':
                yield from live_references(owner, row + offset, item.definition, item.children, wanted, guards,
                                           path=label, ancestors=names, name_for=name_for)
            else:
                child_stride = owner.layout.schema['structs'][item.definition]['size']
                pointer, length, checks = owner.block_data(row + offset, child_stride, 65536)
                guards.extend(checks)
                if length:
                    yield from live_references(owner, pointer, item.definition, item.children, wanted, guards,
                                               count=length, path=label, indexed=True, ancestors=names, name_for=name_for)


def inspect_placement(owner, identifier, deadline):
    from functools import lru_cache
    from .sapien_live_scripts import CompiledMemory

    owner.check()
    table, _, guards = read_table(owner)
    slots = users.matching_frames(table, {identifier.key})
    strings = None

    @lru_cache(maxsize=None)
    def row_name(address, definition):
        nonlocal strings
        fields = {name: (offset, size, spec['type']) for name, offset, size, spec in owner.layout.fields(definition)}
        for key in ('name', 'Name', 'point name'):
            if key not in fields:
                continue
            offset, size, kind = fields[key]
            if kind == 'string':
                raw = owner.process.read(address + offset, size)
                return raw.split(b'\0', 1)[0].decode('utf-8', errors='replace')
            if kind == 'string_id':
                if strings is None:
                    memory = CompiledMemory(owner.session)
                    memory.load_strings()
                    strings = memory.strings
                identifier, = struct.unpack('<I', owner.process.read(address + offset, 4))
                if name := strings.get(identifier):
                    return name
        return ''

    root, plan = users.scenario_fields()
    uses = tuple(live_references(owner, owner.root, root, plan, slots, guards, name_for=row_name)) if slots else ()
    native.exchange(owner.session, owner.expected, guards, (), deadline)
    placement = owner.model.get(identifier.encode())
    definition = placement.definition if placement is not None else ''
    return users.collect(owner.document, slots, uses, definition)


class FramePublication:
    """Stage a shared frame tail alongside its consumer in one guarded exchange."""
    def __init__(self, owner, desired, *, may_add=(), known=(), document=None):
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
                frames.validate_additions(document if document is not None else owner.document, current, added)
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
    """Read a current model node or the actual resolved named marker."""
    code = _Code(start)
    code.emit(bytes.fromhex('53 56 57 48 83 ec 30 49 8b d8 8b f2 44 89 4c 24 28'))
    code.call(base + 0x1073950)  # Object identifier to current salted handle.
    code.emit(bytes.fromhex('83 f8 ff'))
    code.jump(b'\x0f\x84', 'unavailable')
    code.emit(bytes.fromhex('8b f8 8b c8 ba ff ff ff ff'))
    code.call(base + 0x108e870)  # Nullable, salt-checked object lookup.
    code.emit(bytes.fromhex('48 85 c0'))
    code.jump(b'\x0f\x84', 'unavailable')
    code.emit(bytes.fromhex('83 7c 24 28') + bytes((MARKER_MODE,)))
    code.jump(b'\x0f\x84', 'marker')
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
    code.label('marker')
    # Named marker lookup resolves the current model permutation on the same salted object.
    code.emit(bytes.fromhex('8b cf 8b d6 4c 8b c3 41 b9 01 00 00 00'))
    code.call(base + 0x10812c0)
    code.emit(bytes.fromhex('0f b7 c0'))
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


def marker_center(placements, identity, marker, deadline):
    """Sample the named marker without publishing object or scenario edits."""
    placements.check()
    placements.staging.intern((marker,), deadline)
    name = placements.staging.strings[marker]
    if name in (0, 0xffffffff):
        return None
    identifier = bytes(placements.live_id(identity))
    at = placements.process.sapien_sync_callback + native.REFERENCE_FRAME_DATA
    output = at + 16
    placements.process.write(at, identifier + bytes(8 + MARKER_RECORD))
    result, = native.exchange(placements.session, placements.expected, ((at, identifier),), (), deadline,
                              operations=[(50, at, name, output, MARKER_MODE)])
    if result == 1:
        pos = struct.unpack('<3f', placements.process.read(output + MARKER_POSITION, 12))
        if all(map(isfinite, pos)):
            return pos
