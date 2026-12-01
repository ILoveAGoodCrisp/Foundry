"""Session-bound dropped-object poses. Only the session worker talks to Halo."""
from dataclasses import dataclass, replace
from concurrent.futures import CancelledError, Future
from pathlib import Path

from . import dropped_object_pose, object_transform, reach_model
from ..mantini import mantini_spatial_native as native


@dataclass(frozen=True)
class Pose:
    position: tuple
    forward: tuple
    up: tuple
    scale: float = 1.

    def validate(self):
        for vector in (self.position, self.forward, self.up):
            if len(vector) != 3:
                raise ValueError('A dropped-object pose needs three components per axis')
            for value in vector:
                object_transform.real(value)
        if self.scale <= 0 or object_transform.real(self.scale) == '0':
            raise ValueError('Linked markers require positive uniform scale')
        if (any(abs(sum(v*v for v in axis) - 1) > .001 for axis in (self.forward, self.up))
                or abs(sum(a*b for a, b in zip(self.forward, self.up))) > .001):
            raise ValueError('Linked marker orientation must be orthonormal')


@dataclass(frozen=True)
class DropResult:
    message: str
    target: reach_model.DroppedObject
    pose: Pose
    variant: str = ''
    permutations: tuple = ()


@dataclass(frozen=True)
class AppearanceResult:
    message: str
    target: reach_model.DroppedObject
    variant: str | None = None  # A variant replaces all previous permutation overrides.
    permutations: tuple = ()  # A permutation edit changes only the supplied regions.


def supported(session):
    if session.info().state != 'connected':
        raise ConnectionError('Wait for the selected tool to connect')
    if session.protocol.game == 'reach':
        object_transform.supported(session)
        native.require_transform_readback(session)
    else:
        dropped_object_pose.require(session)


def check(session, target):
    info = session.info()
    if info.state != 'connected' or info.connections != target.connections:
        raise ConnectionError('The game connection changed; drop a new linked marker')
    if target.context is None or session.process.model_context() != target.context:
        raise ValueError('The loaded map changed; drop a new linked marker')


def verified_target(session, client, deadline, target):
    """Complete a live-view handoff using its exact handle and expected tag."""
    check(session, target)
    if session.protocol.game == 'halo1' and target.entry[0] == 0:
        from .halo1_object_sync import inspect
        return inspect(session, client, deadline, target)
    if session.protocol.game != 'reach' and target.entry[0] == 0:
        definition = dropped_object_pose.inspect(session, client, deadline, target.entry[1], target.context)
        actual = session.process.dropped_tag_name(definition)
        if object_transform.key(actual) != object_transform.key(Path(target.tag).with_suffix('')):
            raise ValueError('The linked runtime object tag differs from its scenario placement')
        target = replace(target, entry=(definition, target.entry[1]))
        check(session, target)
    return target


def read_pose(session, client, deadline, target):
    from . import reach_object_batch as batch
    if batch.available(session):
        result = exchange_targets(session, client, deadline, [(target, None)])[0][1]
        if isinstance(result, Exception): raise result
        return result
    target = verified_target(session, client, deadline, target)
    # The native lookup checks the full salted handle and rejects seated or
    # attached objects. A later drop must not redirect an existing marker.
    if session.protocol.game == 'reach':
        position, forward, up, scale = native.object_pose(session, client, deadline, target.entry[1], include_scale=True)
    else:
        position, forward, up, scale = dropped_object_pose.exchange(session, client, deadline, target)
    pose = Pose(position, forward, up, scale)
    pose.validate()
    check(session, target)
    return pose


def exchange_targets(session, client, deadline, entries, *, allowed=None):
    """Return (verified target, pose-or-error) pairs; one bad row keeps its peers."""
    from . import reach_object_batch as batch
    entries = tuple(entries)
    if not 1 <= len(entries) <= batch.MAX_OBJECTS:
        raise ValueError('Too many objects in one sync update')
    targets = [entry[0] for entry in entries]
    for target in targets: check(session, target)
    context = targets[0].context
    if any(t.context != context for t in targets): raise ValueError('Object batch spans different maps')
    errors, poses = {}, {}
    # Live picking initially knows only the salted handle and tag path. Inspect
    # these in one read batch, then pin the actual tag datum before any writes.
    unknown = [i for i, t in enumerate(targets) if t.entry[0] == 0]
    if unknown:
        rows = batch.exchange(session, client, deadline,
                              [batch.Request(targets[i].entry[1]) for i in unknown], context)
        for i, row in zip(unknown, rows):
            try:
                row.require_pose()
                actual = session.process.dropped_tag_name(row.tag)
                if object_transform.key(actual) != object_transform.key(Path(targets[i].tag).with_suffix('')):
                    raise ValueError('The linked runtime object tag differs from its scenario placement')
                targets[i] = replace(targets[i], entry=(row.tag, row.handle))
                if entries[i][1] is None: poses[i] = row.pose
            except Exception as exc: errors[i] = exc
    requests, indices = [], []
    for i, (target, (_, pose)) in enumerate(zip(targets, entries)):
        if i in errors or i in poses: continue
        try:
            if allowed is not None and not allowed[i]():
                raise CancelledError('Selection changed')
            request = batch.Request(target.entry[1], target.entry[0], pose)
            request.validate()
            requests.append(request)
            indices.append(i)
        except Exception as exc: errors[i] = exc
    if requests:
        for target in targets: check(session, target)
        rows = batch.exchange(session, client, deadline, requests, context)
        for i, row in zip(indices, rows):
            try: poses[i] = row.require_pose()
            except Exception as exc: errors[i] = exc
    for target in targets: check(session, target)
    return tuple((target, errors[i] if i in errors else poses[i]) for i, target in enumerate(targets))


def exchange_many(entries):
    """Fan a single worker request out to independent linked-marker futures."""
    from . import reach_object_batch as batch
    entries = tuple(entries)
    if not entries or len(entries) > batch.MAX_OBJECTS: raise ValueError('Invalid linked marker batch size')
    session = entries[0][0].session
    if not batch.available(session): raise ValueError('Batched sync requires updated Reach TagTest')
    children = []
    for stream, pose in entries:
        stream.check()
        if stream.session is not session: raise ValueError('Object batch spans different connections')
        if stream.future is not None and not stream.future.done(): raise RuntimeError('Object update is already pending')
        child = Future()
        children.append(child)
    for (stream, _), child in zip(entries, children): stream.future = child

    def operation(client, deadline):
        active = []
        for (stream, pose), child in zip(entries, children):
            if not child.set_running_or_notify_cancel(): continue
            try:
                stream.check()
                active.append((stream, pose, child))
            except Exception as exc: child.set_exception(exc)
        if not active: return
        try:
            results = exchange_targets(session, client, deadline, [(s.target, p) for s, p, _ in active],
                                       allowed=[lambda stream=stream: not stream.closed for stream, _, _ in active])
            for (stream, _, child), (target, result) in zip(active, results):
                stream.target = target
                if isinstance(result, Exception): child.set_exception(result)
                else: child.set_result(result)
        except Exception as exc:
            for _, _, child in active:
                if not child.done(): child.set_exception(exc)

    def completed(parent):
        # Queue rejection/disconnect can complete a parent without running it.
        for child in children:
            if not child.done():
                if parent.cancelled(): child.cancel()
                else:
                    error = parent.exception()
                    child.set_exception(error or RuntimeError('Object batch did not complete'))
    try:
        parent = session._submit_operation(operation, 5)
    except Exception as exc:
        for child in children: child.set_exception(exc)
        return tuple(children)
    for stream, _ in entries: stream.batch_future = parent
    parent.add_done_callback(completed)
    return tuple(children)


class Sync:
    """One exact dropped instance, independent of the panel's latest target."""
    def __init__(self, session, target):
        supported(session)
        check(session, target)
        self.session, self.target = session, target
        self.future = None
        self.closed = False

    def check(self):
        if self.closed:
            raise ValueError('Linked marker sync stopped')
        check(self.session, self.target)

    def exchange(self, pose=None):
        from . import reach_object_batch as batch
        if batch.available(self.session):
            return exchange_many([(self, pose)])[0]
        self.check()
        if pose is not None:
            pose.validate()
        if self.future is not None and not self.future.done():
            raise RuntimeError('A linked marker update is already pending')

        def operation(client, deadline):
            self.check()
            if self.session.protocol.game != 'reach':
                self.target = verified_target(self.session, client, deadline, self.target)
                result = Pose(*dropped_object_pose.exchange(self.session, client, deadline, self.target, pose))
                result.validate()
                self.check()
                return result
            if pose is not None:
                # The engine-thread setter validates the salt and parent before
                # writing. Never use a scenario name or the most recent drop.
                native.move_object(self.session, client, deadline, self.target.entry[1],
                                   pose.position, (pose.forward, pose.up))
                self.check()
                reach_model._request(client, deadline,
                    f'(object_set_scale {self.target.expression} {object_transform.real(pose.scale)} 0)')
            self.check()
            return read_pose(self.session, client, deadline, self.target)

        self.future = self.session._submit_operation(operation, 5)
        return self.future

    def close(self):
        self.closed = True
        if self.future is not None:
            self.future.cancel()

    def wake(self, can_wake):
        """Release this exact instance only if Blender has finished moving it."""
        self.check()
        if self.future is not None and not self.future.done():
            raise RuntimeError('A linked marker update is already pending')

        def operation(client, deadline):
            self.check()
            if not can_wake():
                return False
            # Validate the salt, tag, parent and map before issuing a release.
            read_pose(self.session, client, deadline, self.target)
            self.check()
            if not can_wake():
                return False
            if self.session.protocol.game == 'halo1':
                from .halo1_object_sync import wake
                return wake(self.session, client, deadline, self.target)
            obj, datum = reach_model._object_arguments(self.session.protocol.game, self.target)
            exists = f'(>= (object_get_health {obj}) 0)'
            result = reach_model._request(client, deadline,
                f'(begin (if {exists} (object_wake_physics {obj})) {exists})',
                object_datum=datum, object_epoch=self.target.context[3])
            self.check()
            if result.type_id != 5 or not result.value:
                raise reach_model.ModelCommandError('The linked object no longer exists')
            return True

        self.future = self.session._submit_operation(operation, 5)
        return self.future
