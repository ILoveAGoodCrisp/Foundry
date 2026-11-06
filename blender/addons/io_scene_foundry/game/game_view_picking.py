"""Read-only authored-object resolution, with optional Reach collision picking."""
from dataclasses import dataclass
from pathlib import Path

from . import object_transform, reach_model, dropped_object_pose, dropped_object_sync
from ..mantini import mantini_spatial_native as native


@dataclass(frozen=True)
class Candidate:
    name: str
    definition: str
    identifier: object_transform.ObjectIdentifier | None = None
    source_scenario: str = ''
    uid: int = 0  # Blender session identity, never a runtime handle.

    @property
    def address(self):
        if self.identifier is not None:
            return ('UID', self.identifier.key, object_transform.key(self.source_scenario))
        return ('NAME', self.name.casefold())


class Picker:
    def __init__(self, session):
        object_transform.supported(session)
        self.game = session.protocol.game
        if self.game == 'reach' and getattr(session.process, 'mantini_pose_version', 0) < 10:
            raise ValueError('Relaunch Reach TagTest through Foundry to enable live object picking')
        if self.game != 'reach': dropped_object_pose.require_inspection(session)
        self.session = session
        self.context = session.process.model_context()
        self.connections = session.info().connections
        self.generation = 0
        self.closed = False
        self.catalog = None
        self.identifiers = None
        self.handles = {}
        self.future = None

    def check(self, generation):
        info = self.session.info()
        if (self.closed or generation != self.generation or info.state != 'connected'
                or info.connections != self.connections or self.session.process.model_context() != self.context):
            raise ValueError('The live view changed; pick the object again')

    def cancel(self):
        self.generation += 1
        if self.future is not None: self.future.cancel()

    def prepare(self):
        if self.catalog is None:
            self.catalog = object_transform.placements(Path(self.session.project_path)/'tags',
                self.context[0], self.game, include_unnamed=True)
        if self.identifiers is None:
            self.identifiers = {}
            for rows in self.catalog.values():
                for entry in rows:
                    if entry.identifier is not None:
                        key = (entry.identifier.key, object_transform.key(entry.scenario)) if self.game == 'halo1' else entry.identifier.key
                        self.identifiers.setdefault(key, []).append(entry)

    def resolve_one(self, client, deadline, candidate, generation, *, hit=None):
        self.check(generation)
        self.prepare()
        key = ((candidate.identifier.key, object_transform.key(candidate.source_scenario))
               if self.game == 'halo1' else candidate.identifier.key) if candidate.identifier is not None else None
        entries = (self.identifiers.get(key, ()) if candidate.identifier is not None
                   else self.catalog.get(candidate.name.casefold(), ()))
        if len(entries) != 1:
            raise ValueError(f'{candidate.name}: scenario identity is absent or ambiguous')
        entry = entries[0]
        if candidate.identifier is not None and object_transform.key(entry.scenario) != object_transform.key(candidate.source_scenario):
            raise ValueError(f'{candidate.name}: the saved ID belongs to a different source scenario')
        if object_transform.key(entry.definition) != object_transform.key(candidate.definition):
            raise ValueError(f'{candidate.name}: the object tag differs from its scenario placement')
        if entry.parent >= 0:
            raise ValueError(f'{candidate.name}: select the parent of this attached placement')
        if candidate.identifier is not None:
            if self.game == 'halo1':
                from .halo1_object_sync import object_by_identifier
                found = object_by_identifier(self.session, client, deadline, entry, self.context)
            elif self.game == 'reach':
                found = native.object_by_identifier(self.session, client, deadline, entry.identifier)
            else:
                found = dropped_object_pose.object_by_identifier(self.session, client, deadline, entry.identifier, self.context)
            if found is None: return None
            handle, definition = found
            if self.game != 'halo1':
                actual = self.session.process.dropped_tag_name(definition)
                if object_transform.key(actual) != object_transform.key(Path(entry.definition).with_suffix('')):
                    raise ValueError(f'{candidate.name}: the runtime object tag differs from its placement')
        else:
            handle = reach_model._request(client, deadline, f'(list_get {reach_model.quote(entry.name)} 0)').raw_value
        self.handles[candidate] = handle
        if handle == 0xffffffff or handle is None or hit is not None and handle != hit: return None
        if self.game != 'reach':
            target = reach_model.DroppedObject(entry.definition, (0, handle), self.context, self.connections)
            target = dropped_object_sync.verified_target(self.session, client, deadline, target)
            pose = dropped_object_sync.read_pose(self.session, client, deadline, target)
            f, u = pose.forward, pose.up
            left = (u[1]*f[2]-u[2]*f[1], u[2]*f[0]-u[0]*f[2], u[0]*f[1]-u[1]*f[0])
            frame = (pose.scale, *f, *left, *u, *pose.position)
            self.check(generation)
            return candidate.name, candidate.definition, handle, frame
        if native.object_parent(self.session, client, deadline, handle) != 0xffffffff:
            raise ValueError('Select the parent of this attached object')
        frame, _ = native.object_frame(self.session, client, deadline, handle)
        self.check(generation)
        return candidate.name, candidate.definition, handle, frame

    def resolve(self, candidates):
        """Bind an Outliner selection without writing any game transforms."""
        self.cancel()
        generation, candidates = self.generation, tuple(candidates)

        def operation(client, deadline):
            results = []
            for candidate in candidates:
                self.check(generation)
                try:
                    result = self.resolve_one(client, deadline, candidate, generation)
                    results.append((candidate, result, '' if result else 'Object is not currently present in game'))
                except (ValueError, dropped_object_pose.PoseError) as exc:
                    # A local mismatch must not prevent other selected objects
                    # from binding. Transport failures still abort the batch.
                    if getattr(client, 'closed', False) or client.socket is not None and client.socket.fileno() < 0: raise
                    results.append((candidate, None, str(exc)))
            self.check(generation)
            return results

        self.future = self.session._submit_operation(operation, 20)
        return self.future

    def pick(self, origin, direction, candidates):
        """Candidates contain Blender identities and saved scenario addresses.

        Return a salted handle, validated authored name and current root matrix.
        An unrepresented object still blocks the ray; never select through it.
        """
        if self.game != 'reach': raise ValueError('Use Blender selection in this game')
        origin, direction = native.xyz(origin), native.xyz(direction)
        length = sum(v*v for v in direction) ** .5
        if length < 1e-8: raise ValueError('Invalid picking ray')
        vector = tuple(v * 10000 / length for v in direction)
        def trace(client, deadline):
            hit = native._request(self.session, client, deadline, 1, origin, vector, details=True, pick_objects=True)
            return hit.object_handle if hit is not None else None
        return self._pick(candidates, trace)

    def pick_handle(self, handle, candidates):
        """Resolve a captured pixel's salted object without a collision ray."""
        if handle is not None and (type(handle) is not int or not 0 <= handle < 0xffffffff):
            raise ValueError('Invalid rendered object handle')
        return self._pick(candidates, lambda client, deadline: handle)

    def _pick(self, candidates, trace):
        self.cancel()
        generation = self.generation
        candidates = tuple(c if isinstance(c, Candidate) else Candidate(*c) for c in candidates)
        session = self.session

        def operation(client, deadline):
            self.check(generation)
            handle = trace(client, deadline)
            if handle is None: return None
            # Duplicated imported markers must not silently target one object.
            counts = {}
            for candidate in candidates:
                counts[candidate.address] = counts.get(candidate.address, 0) + 1
            ordered = sorted(candidates, key=lambda c: self.handles.get(c) != handle)
            for candidate in ordered:
                self.check(generation)
                if counts[candidate.address] != 1: continue
                try:
                    result = self.resolve_one(client, deadline, candidate, generation, hit=handle)
                except (ValueError, dropped_object_pose.PoseError):
                    if client is not None and (getattr(client, 'closed', False)
                            or client.socket is not None and client.socket.fileno() < 0): raise
                    continue
                if result is not None: return result
            self.check(generation)
            raise ValueError('No matching Scenario Object in Blender; import the loaded scenario objects first')

        self.future = session._submit_operation(operation, 20)
        return self.future

    def close(self):
        self.closed = True
        self.cancel()
