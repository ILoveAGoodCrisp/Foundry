"""Coalesce live edits while retaining exact object bindings across undo."""
from concurrent.futures import CancelledError
from dataclasses import dataclass, replace
import time

from . import object_transform
from .reach_object_batch import MAX_OBJECTS
from .scenario_sync_state import RETRY_INTERVAL, error_state


def target_key(transform):
    if transform.by_uid:
        return ('UID', transform.identifier.key, object_transform.key(transform.source_scenario),
                object_transform.key(transform.definition))
    return ('NAME', transform.name.casefold(), object_transform.key(transform.definition))


@dataclass
class Binding:
    uid: int
    name: str
    definition: str
    handle: int
    applied: object = None
    desired: object = None
    error: str = ''
    last_sent: float = 0
    identity: tuple = ()
    released: bool = False
    holding: bool = False
    last_read: float = 0
    recovering: bool = False
    retry_at: float = 0
    blocked: str = ''  # Local identity/transform validation; never resolve around it.

    @property
    def state(self):
        if self.blocked: return 'Sync blocked'
        if self.error: return error_state(self.error)
        return 'Waiting to reconnect' if self.recovering else 'Linked'


class Edits:
    def __init__(self, stream):
        self.stream = stream
        self.bindings = {}
        self.pending = None
        self.pinned = set()
        self.selected = set()
        self.releases = set()
        self.wake_physics = False
        self.readbacks = []

    def bind(self, uid, transform, handle):
        binding = Binding(uid, transform.name, transform.definition, handle, transform, transform)
        binding.identity = target_key(transform)
        self.bindings[uid] = binding
        return binding

    def invalidate(self):
        # Cancel queued writes before undo replaces Blender's data. A write
        # already executing is followed by the newest restored pose, never by
        # a queue of intermediate drag positions.
        self.stream.selection = None
        if self.stream.future is not None: self.stream.future.cancel()
        self.readbacks.clear()
        for binding in self.bindings.values(): binding.applied = None

    def suspend(self, message='Waiting to reconnect'):
        """Discard the old transport while preserving acknowledged pose baselines."""
        self.stream.close()
        self.stream.future = None
        self.pending = None
        self.readbacks.clear()
        self.releases.clear()
        for binding in self.bindings.values():
            binding.recovering = True
            binding.error = message
            binding.holding = False
            binding.retry_at = 0

    @property
    def settled(self):
        return ((self.pending is None or self.pending[2] in ('READ', 'BATCH_READ'))
                and all(b.desired is None or b.error or object_transform.same_pose(b.desired, b.applied)
                        for b in self.bindings.values()))

    def tick(self, *, selected=None, wake_physics=False, editing=False, readback=False, write_enabled=True):
        selected = set(self.pinned if selected is None else selected)
        self.wake_physics = wake_physics
        if wake_physics: self.releases.update(self.selected-selected)
        else: self.releases.clear()
        self.selected = selected
        self.releases.difference_update(selected)
        self.stream.selected = {object_transform.selection_token(b.desired) for uid, b in self.bindings.items()
                                if uid in selected and b.desired is not None}
        if self.stream.future is not None:
            if not self.stream.future.done(): return
            if self.pending[2].startswith('BATCH_'):
                entries, _, batch_kind = self.pending
                kind = batch_kind.removeprefix('BATCH_')
                try:
                    statuses = self.stream.future.result()
                    if len(statuses) != len(entries): raise RuntimeError('Incomplete live-view batch')
                except CancelledError:
                    statuses = ['Selection changed'] * len(entries)
                except Exception as exc:
                    statuses = [exc] * len(entries)
                for (binding, submitted), status in zip(entries, statuses):
                    if self.bindings.get(binding.uid) is not binding: continue
                    if binding.desired is None or target_key(binding.desired) != target_key(submitted): continue
                    if isinstance(status, Exception):
                        binding.error = str(status)
                        binding.recovering = True
                        binding.retry_at = time.monotonic() + RETRY_INTERVAL
                    elif kind == 'READ':
                        if (status != 'Selection changed' and not editing and not binding.blocked
                                and object_transform.same_pose(binding.desired, submitted)
                                and object_transform.same_pose(binding.applied, submitted)):
                            self.readbacks.append((binding, submitted, status))
                    elif status == f'Synced {submitted.name}':
                        binding.applied = submitted
                        binding.error = ''
                        binding.released = False
                        binding.holding = True
                self.stream.future = None
                self.pending = None
                if self.readbacks: return
        if self.stream.future is not None:
            binding, submitted, kind = self.pending
            try:
                status = self.stream.future.result()
                if self.bindings.get(binding.uid) is not binding:
                    pass  # A deleted/retargeted marker cannot accept an old reply.
                elif kind == 'RESOLVE':
                    from .dropped_object_sync import DropResult
                    if not isinstance(status, DropResult):
                        binding.error = str(status)
                    elif binding.desired is not None and not binding.blocked:
                        if any(b is not binding and not b.recovering and b.handle == status.target.entry[1]
                               for b in self.bindings.values()):
                            raise ValueError('This game object is already linked to another Blender marker')
                        clean = object_transform.same_pose(binding.desired, binding.applied)
                        binding.handle = status.target.entry[1]
                        binding.desired = replace(binding.desired, expected_handle=binding.handle)
                        binding.error = ''
                        binding.recovering = binding.released = binding.holding = False
                        binding.applied = binding.desired if clean and not editing else None
                        if clean and not editing:
                            self.readbacks.append((binding, binding.desired, status.pose))
                elif kind == 'READ':
                    if (not editing and self.bindings.get(binding.uid) is binding
                            and object_transform.same_pose(binding.desired, submitted)
                            and object_transform.same_pose(binding.applied, submitted)):
                        self.readbacks.append((binding, submitted, status))
                elif kind == 'WAKE':
                    if status.startswith('Physics awake: '):
                        binding.released = True
                        binding.holding = False
                    elif status not in ('Wake cancelled', 'Object is still selected'):
                        binding.error = str(status)
                elif status == f'Synced {submitted.name}':
                    binding.applied = submitted
                    binding.error = ''
                    binding.released = False
                    binding.holding = True
                elif status != 'Selection changed':
                    binding.error = str(status)
            except CancelledError:
                pass
            except Exception as exc:
                binding.error = str(exc)
            finally:
                if binding.error:
                    binding.recovering = True
                    binding.retry_at = time.monotonic() + RETRY_INTERVAL
                self.stream.future = None
                self.pending = None
            if self.readbacks: return  # Blender accepts the pose before the next request.
        candidates = []
        now = time.monotonic()
        for binding in self.bindings.values():
            value = binding.desired
            if value is None or binding.error or binding.recovering or binding.blocked: continue
            unchanged = object_transform.same_pose(value, binding.applied)
            hold = binding.uid in self.pinned and (editing or wake_physics and binding.holding)
            if unchanged and (not hold or now-binding.last_sent < 1/30): continue
            candidates.append((unchanged, binding.last_sent, binding.uid, binding))
        # Final drag/undo poses take priority, then releases, then idle pinning.
        # Camera handoff and undo temporarily unpin objects without deselecting
        # them; only actual Blender selection changes may request a release.
        # Missing links get a turn before idle holds; otherwise one selected
        # physics object could prevent every other object from reconnecting.
        if readback and not editing and not any(not candidate[0] for candidate in candidates):
            waiting = [b for b in self.bindings.values() if b.recovering and b.desired is not None
                       and not b.blocked and now >= b.retry_at]
            if waiting:
                binding = min(waiting, key=lambda b: (b.retry_at, b.uid))
                binding.retry_at = now + RETRY_INTERVAL
                try:
                    self.stream.future = self.stream.resolve(binding.desired)
                    self.pending = binding, binding.desired, 'RESOLVE'
                except (ValueError, RuntimeError, OSError) as exc:
                    binding.error = str(exc)
                return
        if write_enabled and not any(not candidate[0] for candidate in candidates):
            for uid in tuple(self.releases):
                binding = self.bindings.get(uid)
                self.releases.discard(uid)
                if binding is None or binding.error or binding.recovering or binding.blocked or binding.desired is None: continue
                def allowed(binding=binding):
                    return (self.wake_physics and binding.uid not in self.selected
                            and self.bindings.get(binding.uid) is binding
                            and binding.desired is not None and not binding.error
                            and object_transform.same_pose(binding.desired, binding.applied))
                self.stream.future = self.stream.wake(binding.desired, binding.handle, allowed=allowed)
                self.pending = binding, binding.desired, 'WAKE'
                return
        if write_enabled and candidates:
            if getattr(self.stream, 'batch_supported', False):
                bindings = [c[3] for c in sorted(candidates, key=lambda c: c[:3])[:MAX_OBJECTS]]
                self._batch(bindings, 'WRITE', now)
                return
            binding = min(candidates, key=lambda candidate: candidate[:3])[3]
            value = binding.desired
            self.stream.selection = object_transform.selection_key(value)
            self.stream.future = self.stream.submit(value)
            self.pending = binding, value, 'WRITE'
            binding.last_sent = now
        elif readback and not editing:
            readable = [b for b in self.bindings.values() if b.desired is not None and not b.error
                        and not b.recovering and not b.blocked
                        and object_transform.same_pose(b.desired, b.applied) and now-b.last_read >= 1/30
                        and not (write_enabled and b.uid in self.pinned and wake_physics and b.holding)]
            if readable:
                if getattr(self.stream, 'batch_supported', False):
                    self._batch(sorted(readable, key=lambda b: (b.last_read, b.uid))[:MAX_OBJECTS], 'READ', now)
                    return
                binding = min(readable, key=lambda b: (b.last_read, b.uid))
                self.stream.future = self.stream.read(binding.desired, binding.handle)
                self.pending = binding, binding.desired, 'READ'
                binding.last_read = now

    def _batch(self, bindings, kind, now):
        entries = tuple((b, b.desired) for b in bindings)
        def allowed(binding, submitted):
            return (self.bindings.get(binding.uid) is binding and not binding.blocked and not binding.recovering
                    and binding.desired is not None
                    and target_key(binding.desired) == target_key(submitted))
        self.stream.future = self.stream.batch(
            [(b.desired, b.handle, lambda b=b, value=b.desired: allowed(b, value)) for b in bindings],
            read_only=kind == 'READ')
        self.pending = entries, None, 'BATCH_' + kind
        for binding in bindings:
            if kind == 'READ': binding.last_read = now
            else: binding.last_sent = now

