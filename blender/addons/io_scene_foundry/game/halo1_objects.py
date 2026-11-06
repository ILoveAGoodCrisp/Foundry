"""Connection-scoped H1 object tags and engine-owned dropped object records."""
import ctypes
from dataclasses import dataclass, replace
import math
from pathlib import PureWindowsPath
import struct
import time

from . import halo1_object_native as native


@dataclass(frozen=True)
class Tag:
    datum: int
    group: int
    name: str

    @property
    def path(self):
        return self.name + '.' + native.GROUP_IDS[self.group]


@dataclass(frozen=True)
class Object:
    identity: int
    datum: int
    tag: Tag


@dataclass(frozen=True)
class Snapshot:
    binding: tuple
    tags: tuple
    objects: tuple
    selected: int = 0


def binding(session):
    if session.protocol.game != 'halo1' or session.info().state != 'connected':
        raise ConnectionError('Connect Halo 1 TagTest first')
    if not getattr(session.process, 'h1_objects', None):
        raise ConnectionError('Relaunch Halo 1 TagTest through Foundry to enable object drops')
    return (session.info().connections, session.process.model_context())


def snapshot(session):
    value = getattr(session, 'h1_object_snapshot', None)
    try:
        return value if value and value.binding == binding(session) else None
    except (OSError, ValueError, RuntimeError):
        return None


def _clock():
    return ctypes.windll.kernel32.GetTickCount() & 0xffffffff


def _read(process, box, expected, deadline):
    memory = box - native.BOX
    while time.monotonic() < deadline:
        header = process.read(box, 80)
        fields = struct.unpack('<20I', header)
        if fields[11] & 1:
            continue
        if fields[10] != expected[1][3]:
            raise RuntimeError('The map changed; refresh loaded tags')
        count = fields[13]
        if count > native.MAX_TAGS or fields[19] != native.MAGIC:
            raise RuntimeError('Invalid H1 object bridge snapshot')
        raw_tags = process.read(memory + native.TAGS, count * native.TAG_SIZE)
        raw_tracks = process.read(memory + native.TRACKS, native.MAX_TRACKS * native.TRACK_SIZE)
        if header != process.read(box, 80):
            continue
        tags = []
        for offset in range(0, len(raw_tags), native.TAG_SIZE):
            datum, group = struct.unpack_from('<II', raw_tags, offset)
            name = raw_tags[offset+8:offset+264].split(b'\0', 1)[0].decode('ascii')
            if group in native.GROUP_IDS and name:
                tags.append(Tag(datum, group, name))
        lookup = {(tag.datum, tag.group): tag for tag in tags}
        objects = []
        for offset in range(0, len(raw_tracks), native.TRACK_SIZE):
            identity, datum, tag, group = struct.unpack_from('<4I', raw_tracks, offset)
            if not identity: continue
            definition = lookup.get((tag, group))
            if definition is None:
                # A tag may have been reloaded. Keep deletion available, but do
                # not fabricate a selectable loaded-tag entry from an old name.
                definition = Tag(tag, group, f'Unknown tag {tag:08X}')
            objects.append(Object(identity, datum, definition))
        return Snapshot(expected, tuple(sorted(tags, key=lambda item: item.path)), tuple(objects), fields[18])
    raise TimeoutError('Could not read a stable H1 object snapshot; refresh the list')


def disk_tag(tags_root, path):
    from .reach_model import object_tag
    relative = PureWindowsPath(object_tag(tags_root, path, 'halo1'))
    name = str(relative.with_suffix('')).lower()
    name.encode('ascii')
    group = next(group for group, suffix in native.GROUP_IDS.items() if suffix == relative.suffix[1:].lower())
    return Tag(0xffffffff, group, name)


def start(session, action, *, tag=None, identity=0, distance=3.0, path=None, tags_root=None, import_marker=False):
    expected = binding(session)
    actions = {'REFRESH': 1, 'DROP': 2, 'DELETE': 3}
    operation = actions[action]
    current = snapshot(session)
    if action == 'DROP':
        if path is not None:
            tag = disk_tag(tags_root, path)
            operation = 9
        elif not current or tag not in current.tags:
            raise ValueError('Refresh and choose a tag loaded by this game')
        if not math.isfinite(distance) or not .1 <= distance <= 100:
            raise ValueError('Use a drop distance between 0.1 and 100 world units')
    if action == 'DELETE' and (not current or identity not in {obj.identity for obj in current.objects}):
        raise ValueError('Choose an object dropped by Foundry in this map')

    def run(client, deadline):
        exchange(session, client, deadline, expected, operation, tag=tag, identity=identity, distance=distance)
        result = _read(session.process, session.process.h1_objects, expected, deadline)
        if binding(session) != expected:
            raise ConnectionError('The map or connection changed; refresh loaded tags')
        session.h1_object_snapshot = result
        if action == 'DROP' and import_marker:
            from .halo1_object_sync import link_result
            try:
                linked = link_result(session, client, deadline, result, result.selected)
                return replace(linked, message=f'Dropped object {result.selected}')
            except Exception as exc:
                raise RuntimeError(f'Object {result.selected} was dropped, but its marker could not be read: {exc}') from exc
        return result
    return session._submit_operation(run, timeout=30.0 if operation == 9 else 8.0)


def require(session):
    binding(session)
    process = session.process
    if struct.unpack('<I', process.read(process.h1_objects + 76, 4))[0] != native.MAGIC:
        raise RuntimeError('Relaunch Halo 1 TagTest to update the object bridge')
    return process


def exchange(session, client, deadline, expected, operation, *, tag=None, identity=0, distance=0., pose=None, placement=None, ray=None):
    """Worker-only mailbox ownership shared by drops, poses and physics release."""
    process = require(session)
    box = process.h1_objects
    def check():
        client._check(deadline)
        if binding(session) != expected:
            raise ConnectionError('The map or connection changed; restart object sync or refresh loaded tags')
    while True:
        check()
        status = struct.unpack('<I', process.read(box, 4))[0]
        control, acknowledged = struct.unpack('<II', process.read(process.state, 8))
        if status not in (1, 2) and control == acknowledged and control & 0x80000000:
            break
        client.poll_camera(deadline)
        time.sleep(.001)
    name = tag.name.encode('ascii') if tag else b''
    if len(name) > 255 or b'\0' in name: raise ValueError('Invalid object tag name')
    if pose is not None:
        pose.validate()
        process.write(box + native.POSE_IN, struct.pack('<10f', *pose.position, *pose.forward, *pose.up, pose.scale))
    if placement is not None:
        process.write(box + native.IDENTITY, placement.pack())
    if ray is not None:
        process.write(box+0x700,struct.pack('<6f',*ray[0],*ray[1]))
    expiry = (_clock() + max(1, min(5000, int((deadline-time.monotonic())*1000)))) & 0xffffffff
    request = process.next_request_id() & 0xffffffff
    process.write(box + 4, struct.pack('<7If', operation, expected[1][3], control, expiry,
                  tag.datum if tag else 0xffffffff, tag.group if tag else 0, identity, distance))
    process.write(box + 48, struct.pack('<I', request))
    process.write(box + 72, bytes(4))
    process.write(box + 0x100, name.ljust(256, b'\0'))
    check()
    process.write(box, struct.pack('<I', 1))  # Transfer ownership last; never replay.
    while True:
        check()
        status = struct.unpack('<I', process.read(box, 4))[0]
        if status not in (1, 2):
            if struct.unpack('<I', process.read(box + 48, 4))[0] != request:
                raise ConnectionError('H1 object request ownership changed')
            check()
            if status != 3 and not (operation == 7 and status == 14):
                from .dropped_object_pose import PoseError
                raise PoseError(native.ERRORS.get(status, 'H1 object operation failed'))
            return status
        client.poll_camera(deadline)
        time.sleep(.001)
