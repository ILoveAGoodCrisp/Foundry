"""H1 exact-instance poses, using the same guarded engine mailbox as drops."""
from dataclasses import replace
from pathlib import PureWindowsPath
import struct

from . import halo1_objects as objects, halo1_object_native as native


def _tag(path, datum=0):
    path = PureWindowsPath(path)
    group = next((group for group, suffix in native.POSE_GROUP_IDS.items()
                  if '.' + suffix == path.suffix.lower()), None)
    if group is None:
        raise ValueError('Unsupported Halo 1 object tag type')
    if path.is_absolute() or '..' in path.parts:
        raise ValueError('Object tags must be relative to the project tags folder')
    return objects.Tag(datum, group, str(path.with_suffix('')).lower())


def object_by_identifier(session, client, deadline, entry, context):
    from ..scenario_object_identity import Halo1PlacementIdentifier
    if not isinstance(entry.identifier, Halo1PlacementIdentifier):
        raise ValueError('Refresh this Halo 1 scenario object to restore its placement identity')
    expected = (session.info().connections, context)
    status = objects.exchange(session, client, deadline, expected, 7,
                              tag=_tag(entry.definition), placement=entry.identifier)
    if status == 14:
        return None
    process, box = session.process, session.process.h1_objects
    return (struct.unpack('<I', process.read(box + 56, 4))[0],
            struct.unpack('<I', process.read(box + 36, 4))[0])


def _exchange(session, client, deadline, target, pose=None, *, wake=False):
    from .dropped_object_sync import check
    check(session, target)
    tag = _tag(target.tag, target.entry[0])
    objects.exchange(session, client, deadline, (target.connections, target.context),
                     6 if wake else 5 if pose is not None else 4,
                     tag=tag, identity=target.entry[1], pose=pose)
    process, box = session.process, session.process.h1_objects
    definition = struct.unpack('<I', process.read(box + 36, 4))[0]
    values = struct.unpack('<10f', process.read(box + native.POSE_OUT, 40))
    check(session, target)
    # H1 leaves a new object's scale override at zero. Its renderer skips the
    # multiplier in that case (RVA 0x401268 / 0x401b17): effective scale is one.
    scale = 1.0 if values[9] == 0.0 else values[9]
    return replace(target, entry=(definition, target.entry[1])), (values[:3], values[3:6], values[6:9], scale)


def inspect(session, client, deadline, target):
    return _exchange(session, client, deadline, target)[0]


def exchange(session, client, deadline, target, pose=None):
    return _exchange(session, client, deadline, target, pose)[1]


def wake(session, client, deadline, target):
    _exchange(session, client, deadline, target, wake=True)
    return True


def link_result(session, client, deadline, current, identity):
    """Read the exact newly dropped instance on the session's existing worker."""
    from . import reach_model
    from .dropped_object_sync import DropResult, Pose
    selected = next((obj for obj in current.objects if obj.identity == identity), None) if current else None
    if selected is None:
        raise ValueError('Refresh and choose an object dropped by Foundry in this map')
    target = reach_model.DroppedObject(selected.tag.path, (selected.tag.datum, selected.datum),
                                      current.binding[1], current.binding[0])
    pose = Pose(*exchange(session, client, deadline, target))
    pose.validate()
    return DropResult(f'Linked dropped object {identity}', target, pose)


def link(session, identity):
    """Link only an engine-owned drop selected from this map's registry."""
    current = objects.snapshot(session)
    if not current or not any(obj.identity == identity for obj in current.objects):
        raise ValueError('Refresh and choose an object dropped by Foundry in this map')
    def run(client, deadline):
        return link_result(session, client, deadline, current, identity)
    return session._submit_operation(run, 5)
