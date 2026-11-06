"""Scenario object transforms by name or identity, serialized with live commands."""
from dataclasses import dataclass, replace
import math
from pathlib import Path
import time

from . import reach_model
from ..scenario_object_identity import ObjectIdentifier, Halo1PlacementIdentifier

GAMES = reach_model.SUPPORTED_GAMES | {'halo1'}
NATIVE_POSE_GAMES = reach_model.BOUND_OBJECT_GAMES | {'halo1'}
UID_GAMES = {'halo1', 'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'}
NAMED_ONLY_GAMES = NATIVE_POSE_GAMES - UID_GAMES
INTERVAL = 1 / 60


def key(path):
    return str(path).replace('\\', '/').strip().casefold()


def real(value):
    if not math.isfinite(value) or abs(value) > 100000:
        raise ValueError('Object transforms must be finite and within 100,000 game units')
    return f'{value:.9f}'.rstrip('0').rstrip('.') or '0'


def basis(yaw, pitch, roll):
    """Scenario Euler composition: Rx(roll) Ry(-pitch) Rz(yaw).

    The H4/2AMP setters copy these raw tag angles. This differs from Mantini's
    yaw-first facing basis when more than one angle is nonzero.
    """
    cy, sy, cp, sp, cr, sr = math.cos(yaw), math.sin(yaw), math.cos(pitch), math.sin(pitch), math.cos(roll), math.sin(roll)
    return (cp*cy, cr*sy-sr*sp*cy, sr*sy+cr*sp*cy), (-sp, -sr*cp, cr*cp)


@dataclass(frozen=True)
class Transform:
    name: str
    definition: str
    position: tuple
    rotation: tuple  # Native scenario yaw, pitch, roll, in radians.
    scale: float
    by_uid: bool = False
    expected_handle: int | None = None  # Live picking pins one salted runtime object.
    identifier: ObjectIdentifier | Halo1PlacementIdentifier | None = None
    source_scenario: str = ''
    selection_id: int | None = None  # Blender identity, independent of the game datum.

    def validate(self):
        if not self.name or not self.definition:
            raise ValueError('Select a Scenario Object with an object tag')
        if not self.by_uid:
            reach_model.quote(self.name)
        if self.identifier is not None:
            self.identifier.pack()
        if len(self.position) != 3 or len(self.rotation) != 3:
            raise ValueError('A transform needs three position and rotation components')
        for value in (*self.position, *self.rotation, self.scale): real(value)
        if self.scale <= 0 or real(self.scale) == '0':
            raise ValueError('Object sync requires a positive, uniform scale')
        if self.expected_handle is not None and (type(self.expected_handle) is not int or not 0 <= self.expected_handle < 0xffffffff):
            raise ValueError('Invalid picked object handle')


@dataclass(frozen=True)
class Placement:
    name: str
    definition: str
    uid: int | None
    parent: int
    identifier: ObjectIdentifier | Halo1PlacementIdentifier | None = None
    scenario: str = ''


def selection_key(transform):
    return (transform.name, key(transform.definition), getattr(transform, 'bsp', ''),
            getattr(transform, 'expected_handle', None), getattr(transform, 'by_uid', False),
            getattr(transform, 'identifier', None), getattr(transform, 'source_scenario', '')) if transform is not None else None


def same_pose(a, b):
    if a is b:return a is not None
    return (a is not None and b is not None and type(a) is type(b) and selection_key(a) == selection_key(b)
            and all(abs(x-y) <= 1e-6 for x, y in zip((*a.position, *a.rotation, a.scale),
                                                   (*b.position, *b.rotation, b.scale))))


def selection_token(transform):
    token = getattr(transform, 'selection_id', None)
    return token if token is not None else selection_key(transform)


@dataclass(frozen=True)
class WakeTarget:
    transform: Transform
    handle: int


def placements(tags_root, scenario, game, *, include_unnamed=False):
    """Read the loaded scenario and its children without modifying any tags."""
    from ..tags.scenario_objects import object_types, native_field, placement_identifier
    from ..tags.backend import TagDocument, read_only_tags
    result, visited = {}, set()
    tags_root = Path(tags_root).resolve()

    def visit(path):
        path = (tags_root / path).resolve()
        if not path.is_relative_to(tags_root):
            raise ValueError('Scenario references must be inside the project tags folder')
        if path in visited: return
        visited.add(path)
        with TagDocument(path, tags_root=tags_root, game=game, must_exist=True) as doc:
            root = doc.tag.root()
            names = [doc.value(row, 'name') for row in doc.block(root, 'object names')]
            for block, palette, *_ in object_types(game):
                references = [doc.reference(row, 'name') for row in doc.block(root, palette)]
                for index, row in enumerate(doc.block(root, block)):
                    name_index, type_index = doc.value(row, 'name'), doc.value(row, 'type')
                    if not 0 <= type_index < len(references): continue
                    name = names[name_index] if 0 <= name_index < len(names) else ''
                    reference = references[type_index]
                    if (not name and not include_unnamed) or reference is None: continue
                    uid = native_field(row, ('object data', 'object id', 'unique id'), required=False)
                    parent = native_field(row, ('object data', 'parent id', 'parent object'), required=False)
                    entry = Placement(name, reference.RelativePathWithExtension,
                                      uid.value if uid is not None else None,
                                      parent.value if parent is not None else -1,
                                      placement_identifier(game, block, index, row), path.relative_to(tags_root).as_posix())
                    result.setdefault(name.casefold(), []).append(entry)
            children = root.field('child scenarios')
            for row in children.as_block() if children is not None else ():
                reference = doc.reference(row, 'child scenario' if game == 'halo1' else 'tag')
                if reference is not None: visit(reference.RelativePathWithExtension)

    with read_only_tags():
        visit(str(scenario).removesuffix('.scenario') + '.scenario')
    return result


def orientation_command(game, transform, uid=None):
    if game not in {'halo4', 'halo2a'}:
        raise ValueError('Direct orientation commands require Halo 4 or Halo 2AMP')
    transform.validate()
    name = reach_model.quote(transform.name)
    if transform.by_uid:
        if type(uid) is not int or not -0x80000000 <= uid < 0xffffffff or uid == -1:
            raise ValueError('This scenario object has no valid UID')
        target = str(uid - 0x100000000 if uid > 0x7fffffff else uid)
        function = 'object_set_orientation_direct_by_id'
    else:
        target, function = name, 'object_set_orientation_direct'
    values = ' '.join(real(value) for value in (*transform.position, *transform.rotation))
    exists = f'(> (list_count {name}) 0)'
    # A direct orientation edit can rebuild the placed object. Resolve its name
    # again for scale, rather than reusing the previous runtime datum.
    return (f'(begin (if {exists} (begin ({function} {target} {values}) '
            f'(if {exists} (object_set_scale {name} {real(transform.scale)} 0)))) {exists})')


def supported(session):
    if session.protocol.game not in GAMES:
        raise ValueError('Object transform sync requires a supported Halo editing kit')
    if session.info().state != 'connected':
        raise ConnectionError('Wait for the selected tool to connect')
    if session.protocol.game == 'reach':
        from ..mantini import mantini_spatial_native as native
        native.require_pose(session)
        if getattr(session.process, 'mantini_pose_version', 0) < 9:
            raise ValueError('Relaunch Reach TagTest through Foundry to enable object transform sync')
    elif session.protocol.game in NATIVE_POSE_GAMES:
        from . import dropped_object_pose
        dropped_object_pose.require_inspection(session)


class Sync:
    """One connection/map, one outstanding update, and no backlog of old poses."""
    def __init__(self, session, *, scenario='', wake_physics=False, live=False):
        supported(session)
        self.live_pose = live and session.protocol.game in {'halo4', 'halo2a'}
        if self.live_pose:
            from . import dropped_object_pose
            dropped_object_pose.require_inspection(session)
        self.session = session
        self.connections = session.info().connections
        self.context = session.process.model_context()
        if scenario and key(scenario).removesuffix('.scenario') != key(self.context[0]):
            raise ValueError('Load this Blender scenario in the selected tool before syncing objects')
        self.catalog = None
        self.prefab_catalog = None
        self.future = None
        self.next_send = 0
        self.stopped = False
        self.selection = None
        self.status = ''
        self.wake_physics = wake_physics
        self._applied = {}
        self._wake_targets = {}
        self.selected = set()

    @property
    def pending_wake(self):
        return bool(self._wake_targets)

    def check(self):
        if self.stopped:
            raise ConnectionError('Object sync stopped')
        info = self.session.info()
        if info.state != 'connected' or info.connections != self.connections:
            raise ConnectionError('The connection changed; restart object sync')
        if self.session.process.model_context() != self.context:
            raise ValueError('The loaded map changed; restart object sync')

    def _wake(self, client, deadline, target):
        self.check()
        # Recheck selection on the worker too: reselecting cancels a queued
        # release, even when the object has not moved again yet.
        token = selection_token(target.transform)
        if token in self.selected:
            return 'Object is still selected'
        handle = target.handle
        if self.session.protocol.game == 'halo1':
            from .halo1_object_sync import wake
            obj = reach_model.DroppedObject(target.transform.definition, (0, handle), self.context, self.connections)
            wake(self.session, client, deadline, obj)
            self.check()
            if self._wake_targets.get(token) is target:
                del self._wake_targets[token]
            return f'Physics awake: {target.transform.name}'
        literal = handle - 0x100000000 if handle > 0x7fffffff else handle
        bound = self.session.protocol.game in reach_model.BOUND_OBJECT_GAMES
        if bound:
            literal = 'NONE'
        exists = f'(>= (object_get_health {literal}) 0)'
        reply = reach_model._request(client, deadline,
            f'(begin (if {exists} (object_wake_physics {literal})) {exists})',
            object_datum=handle if bound else None, object_epoch=self.context[3])
        self.check()
        if self._wake_targets.get(token) is target:
            del self._wake_targets[token]
        return (f'Physics awake: {target.transform.name}' if reply.type_id == 5 and reply.value
                else f'{target.transform.name}: not currently present in game')

    def wake(self, transform, handle, *, allowed):
        """Release an exact live-view binding after its final transform write."""
        target = WakeTarget(transform, handle)
        def operation(client, deadline):
            self.check()
            if not allowed(): return 'Wake cancelled'
            return self._wake(client, deadline, target)
        return self.session._submit_operation(operation, 5)

    def read(self, transform, handle):
        """Read one exact live-view instance without sending its Blender pose."""
        from . import dropped_object_sync
        target = reach_model.DroppedObject(transform.definition, (0, handle), self.context, self.connections)
        def operation(client, deadline):
            self.check()
            result = dropped_object_sync.read_pose(self.session, client, deadline, target)
            self.check()
            return result
        return self.session._submit_operation(operation, 5)

    @property
    def batch_supported(self):
        from . import reach_object_batch
        return reach_object_batch.available(self.session)

    def batch(self, entries, *, read_only=False):
        """Exchange already-bound Game View instances; never resolve a new name."""
        from . import dropped_object_sync, reach_object_batch
        from concurrent.futures import CancelledError
        entries = tuple(entries)  # (transform, handle, still_bound predicate)
        if not self.batch_supported or not 1 <= len(entries) <= reach_object_batch.MAX_OBJECTS:
            raise ValueError('Invalid Reach live-view batch')
        self.check()
        selection = self.selection = object()
        if not hasattr(self, '_batch_targets'): self._batch_targets = {}

        def operation(client, deadline):
            self.check()
            results = ['Selection changed'] * len(entries)
            if selection is not self.selection: return results
            active, requests = [], []
            for i, (transform, handle, allowed) in enumerate(entries):
                try:
                    if not allowed(): continue
                    transform.validate()
                    if transform.expected_handle is not None and transform.expected_handle != handle:
                        raise ValueError('The selected game object was replaced; pick it again')
                    cache_key = handle, key(transform.definition)
                    target = self._batch_targets.get(cache_key)
                    if target is None:
                        target = reach_model.DroppedObject(transform.definition, (0, handle), self.context, self.connections)
                    pose = None if read_only else dropped_object_sync.Pose(transform.position, *basis(*transform.rotation), transform.scale)
                    if pose is not None:
                        pose.validate()
                        reach_object_batch.position(pose.position)
                    active.append((i, cache_key))
                    requests.append((target, pose))
                except Exception as exc: results[i] = exc
            if requests:
                replies = dropped_object_sync.exchange_targets(self.session, client, deadline, requests,
                    allowed=[lambda i=i: selection is self.selection and entries[i][2]() for i, _ in active])
                self.check()
                for (i, cache_key), (target, result) in zip(active, replies):
                    self._batch_targets[cache_key] = target
                    results[i] = ('Selection changed' if isinstance(result, CancelledError) else
                                  result if isinstance(result, Exception) or read_only else f'Synced {entries[i][0].name}')
            return results
        return self.session._submit_operation(operation, 5)

    def resolve(self, transform):
        """Resolve a fresh incarnation and read its pose without moving it."""
        transform = replace(transform, expected_handle=None)
        self.selection = selection_key(transform)
        return self.submit(transform, link=True, read_only=True)

    def submit(self, transform, *, link=False, read_only=False):
        from . import prefab_transform, dropped_object_sync
        transform.validate()
        self.check()
        if self.session.protocol.game == 'reach' and not read_only:
            from .reach_object_batch import position
            position(transform.position)
        if link:
            dropped_object_sync.supported(self.session)
        session, selection = self.session, self.selection
        if session.protocol.game in NAMED_ONLY_GAMES and getattr(transform, 'by_uid', False):
            raise ValueError('This game requires a unique scenario object name for transform sync')
        uid_addressing = session.protocol.game in UID_GAMES and getattr(transform, 'by_uid', False)
        if uid_addressing:
            if transform.identifier is None or not transform.source_scenario:
                raise ValueError('Import or export this Scenario Object first to establish its scenario identity')
            if isinstance(transform.identifier, Halo1PlacementIdentifier) != (session.protocol.game == 'halo1'):
                raise ValueError('The saved scenario object ID belongs to a different game; refresh scenario objects')
            if session.protocol.game == 'halo1':
                from . import dropped_object_pose
                dropped_object_pose.require_inspection(session)
            elif session.protocol.game == 'reach':
                from ..mantini import mantini_spatial_native as native
                native.require_object_identifier(session)
            else:
                from . import dropped_object_pose
                dropped_object_pose.require_identifier(session)

        def operation(client, deadline):
            self.check()
            if selection != self.selection: return 'Selection changed'
            if isinstance(transform, prefab_transform.Transform):
                return prefab_transform.update(self, client, deadline, transform, selection)
            if self.catalog is None:
                self.catalog = placements(Path(session.project_path) / 'tags', self.context[0], session.protocol.game,
                                          include_unnamed=True)
            if uid_addressing:
                entries = [p for rows in self.catalog.values() for p in rows if p.identifier is not None
                           and p.identifier.key == transform.identifier.key
                           and (session.protocol.game != 'halo1' or key(p.scenario) == key(transform.source_scenario))]
                if len(entries) == 1 and key(entries[0].scenario) != key(transform.source_scenario):
                    raise ValueError('This object UID belongs to a different source scenario; refresh the scenario objects')
            else:
                entries = self.catalog.get(transform.name.casefold(), ())
            if not entries: return f'{transform.name}: no matching placement in the loaded scenario'
            if len(entries) != 1:
                return f'{transform.name}: the scenario {"UID" if uid_addressing else "name"} is ambiguous'
            entry = entries[0]
            if key(entry.definition) != key(transform.definition):
                return f'{transform.name}: the in-game object tag differs from Blender'
            if entry.parent >= 0:
                return f'{transform.name}: sync its parent; attached placements use a relative transform'
            if transform.by_uid and not uid_addressing:
                if sum(p.uid == entry.uid for rows in self.catalog.values() for p in rows) != 1:
                    raise ValueError('The scenario UID is ambiguous; select Object Name addressing')
            self.check()
            if selection != self.selection: return 'Selection changed'
            name = reach_model.quote(entry.name) if not uid_addressing else ''
            if (session.protocol.game in NATIVE_POSE_GAMES or self.live_pose
                    or uid_addressing and session.protocol.game != 'reach'):
                from . import dropped_object_pose
                from .dropped_object_sync import Pose
                if uid_addressing:
                    if session.protocol.game == 'halo1':
                        from .halo1_object_sync import object_by_identifier
                        found = object_by_identifier(session, client, deadline, entry, self.context)
                    else:
                        found = dropped_object_pose.object_by_identifier(session, client, deadline, entry.identifier, self.context)
                    if found is None:
                        return f'{transform.name}: not currently present in game'
                    handle, definition = found
                else:
                    handle = reach_model._request(client, deadline, f'(list_get {name} 0)').raw_value
                if handle is None or handle == 0xffffffff:
                    return f'{entry.name}: not currently present in game'
                if transform.expected_handle is not None and handle != transform.expected_handle:
                    raise reach_model.ModelCommandError('The selected game object was replaced; pick it again')
                if session.protocol.game == 'halo1':
                    target = reach_model.DroppedObject(entry.definition, (0, handle), self.context, self.connections)
                    target = dropped_object_sync.verified_target(session, client, deadline, target)
                    definition = target.entry[0]
                elif not uid_addressing:
                    definition = dropped_object_pose.inspect(session, client, deadline, handle, self.context)
                if session.protocol.game != 'halo1':
                    actual = session.process.dropped_tag_name(definition)
                    if key(actual) != key(Path(entry.definition).with_suffix('')):
                        raise reach_model.ModelCommandError('The runtime object tag differs from its scenario placement; sync was not applied')
                self.check()
                if selection != self.selection: return 'Selection changed'
                target = reach_model.DroppedObject(entry.definition, (definition, handle), self.context, self.connections)
                if read_only:
                    pose = dropped_object_sync.read_pose(session, client, deadline, target)
                    self.check()
                    return dropped_object_sync.DropResult(f'Linked {transform.name}', target, pose)
                forward, up = basis(*transform.rotation)
                pose = Pose(transform.position, forward, up, transform.scale)
                result = dropped_object_pose.exchange(session, client, deadline, target, pose)
                self.check()
                if link:
                    return dropped_object_sync.DropResult(f'Synced {transform.name}', target,
                                                          dropped_object_sync.Pose(*result))
                if self.wake_physics:
                    target = WakeTarget(transform, handle)
                    self._wake_targets[selection_token(transform)] = target
                    self._applied[selection_key(transform)] = transform
                return f'Synced {transform.name}'
            if session.protocol.game == 'reach':
                from ..mantini import mantini_spatial_native as native
                if uid_addressing:
                    found = native.object_by_identifier(session, client, deadline, entry.identifier)
                    if found is None:
                        return f'{transform.name}: not currently present in game'
                    handle, definition = found
                    actual = session.process.dropped_tag_name(definition)
                    if key(actual) != key(Path(entry.definition).with_suffix('')):
                        raise ValueError('The runtime object tag differs from its scenario placement; sync was not applied')
                else:
                    reply = reach_model._request(client, deadline, f'(list_get {name} 0)')
                    handle = reply.raw_value
                if handle is None or handle == 0xffffffff:
                    return f'{entry.name}: not currently present in game'
                if transform.expected_handle is not None and handle != transform.expected_handle:
                    raise ValueError('The selected game object was replaced; pick it again')
                if read_only:
                    if not uid_addressing:
                        # Validate the actual tag even when falling back to a
                        # unique scenario name. Resolution must never retarget.
                        if entry.identifier is None:
                            raise ValueError('Refresh scenario objects to restore the saved object identity')
                        found = native.object_by_identifier(session, client, deadline, entry.identifier)
                        if found is None: return f'{transform.name}: not currently present in game'
                        if found[0] != handle:
                            raise ValueError('The named runtime object differs from its scenario placement')
                        definition = found[1]
                        actual = session.process.dropped_tag_name(definition)
                        if key(actual) != key(Path(entry.definition).with_suffix('')):
                            raise ValueError('The runtime object tag differs from its scenario placement')
                    target = reach_model.DroppedObject(entry.definition, (definition, handle), self.context, self.connections)
                    pose = dropped_object_sync.read_pose(session, client, deadline, target)
                    self.check()
                    return dropped_object_sync.DropResult(f'Linked {transform.name}', target, pose)
                self.check()
                if selection != self.selection: return 'Selection changed'
                from . import reach_object_batch
                if reach_object_batch.available(session):
                    target = reach_model.DroppedObject(entry.definition, (definition if uid_addressing else 0, handle),
                                                       self.context, self.connections)
                    pose = dropped_object_sync.Pose(transform.position, *basis(*transform.rotation), transform.scale)
                    target, result = dropped_object_sync.exchange_targets(session, client, deadline, [(target, pose)],
                        allowed=[lambda: selection == self.selection and not self.stopped])[0]
                    if isinstance(result, Exception): raise result
                    self.check()
                    if link: return dropped_object_sync.DropResult(f'Synced {transform.name}', target, result)
                    if self.wake_physics:
                        self._wake_targets[selection_token(transform)] = WakeTarget(transform, handle)
                        self._applied[selection_key(transform)] = transform
                    return f'Synced {transform.name}'
                native.move_object(session, client, deadline, handle, transform.position,
                                   basis(*transform.rotation))
                if self.wake_physics:
                    self._wake_targets[selection_token(transform)] = WakeTarget(transform, handle)
                self.check()
                if selection != self.selection: return 'Selection changed'
                if uid_addressing:
                    name = str(handle - 0x100000000 if handle > 0x7fffffff else handle)
                    exists = f'(>= (object_get_health {name}) 0)'
                else:
                    exists = f'(> (list_count {name}) 0)'
                expression = f'(begin (if {exists} (object_set_scale {name} {real(transform.scale)} 0)) {exists})'
            else:
                if read_only:
                    from . import dropped_object_pose
                    handle = reach_model._request(client, deadline, f'(list_get {name} 0)').raw_value
                    if handle is None or handle == 0xffffffff:
                        return f'{entry.name}: not currently present in game'
                    definition = dropped_object_pose.inspect(session, client, deadline, handle, self.context)
                    actual = session.process.dropped_tag_name(definition)
                    if key(actual) != key(Path(entry.definition).with_suffix('')):
                        raise ValueError('The runtime object tag differs from its scenario placement')
                    target = reach_model.DroppedObject(entry.definition, (definition, handle), self.context, self.connections)
                    pose = dropped_object_sync.read_pose(session, client, deadline, target)
                    self.check()
                    return dropped_object_sync.DropResult(f'Linked {transform.name}', target, pose)
                expression = orientation_command(session.protocol.game, replace(transform, name=entry.name), entry.uid)
            reply = reach_model._request(client, deadline, expression)
            self.check()
            if reply.type_id != 5 or not reply.value:
                return f'{entry.name}: not currently present in game'
            if self.wake_physics or link:
                if session.protocol.game != 'reach':
                    # Direct orientation edits may rebuild the H4/2AMP object.
                    # Capture the new incarnation only after the final setter.
                    handle = reach_model._request(client, deadline, f'(list_get {name} 0)').raw_value
                if handle is not None and handle != 0xffffffff:
                    if link:
                        from . import dropped_object_pose
                        # Reach's reader validates the salted object directly;
                        # the other bridges also require its actual tag datum.
                        definition = 0
                        if session.protocol.game != 'reach':
                            definition = dropped_object_pose.inspect(session, client, deadline, handle, self.context)
                            actual = session.process.dropped_tag_name(definition)
                            if key(actual) != key(Path(entry.definition).with_suffix('')):
                                raise reach_model.ModelCommandError('The runtime object tag differs from its scenario placement')
                        target = reach_model.DroppedObject(entry.definition, (definition, handle), self.context, self.connections)
                        pose = dropped_object_sync.read_pose(session, client, deadline, target)
                        return dropped_object_sync.DropResult(f'Synced {transform.name}', target, pose)
                    target = WakeTarget(transform, handle)
                    self._wake_targets[selection_token(transform)] = target
                    self._applied[selection_key(transform)] = transform
            return f'Synced {transform.name}'

        catalog = self.prefab_catalog if isinstance(transform, prefab_transform.Transform) else self.catalog
        return session._submit_operation(operation, 15 if catalog is None else 5)

    def tick(self, transform, *, blocked=False, now=None, editing=False, final=False, selected=None):
        self.check()
        now = time.monotonic() if now is None else now
        # Selection changes invalidate queued work before its worker starts.
        self.selection = selection_key(transform)
        self.selected = set(selected) if selected is not None else ({selection_token(transform)} if transform is not None else set())
        if self.future is not None:
            if not self.future.done(): return
            self.status = self.future.result()
            self.future = None
        if blocked or now < self.next_send: return
        if self.wake_physics:
            target = next((target for token, target in self._wake_targets.items() if token not in self.selected), None)
            if target is not None:
                self.future = self.session._submit_operation(
                    lambda client, deadline: self._wake(client, deadline, target), 5)
                self.next_send = now + INTERVAL
                return
        if transform is None: return
        if (self.wake_physics and isinstance(transform, Transform) and not editing
                and same_pose(transform, self._applied.get(self.selection))):
            # The game owns the pose until Blender actually changes it again.
            return
        self.future = self.submit(transform)
        self.next_send = now + INTERVAL

    def close(self):
        self.stopped = True
        if self.future is not None: self.future.cancel()
