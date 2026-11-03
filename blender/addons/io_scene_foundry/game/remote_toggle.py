"""One-time game state snapshots and connection-scoped checkbox caching."""
from dataclasses import dataclass, field
import time

from . import object_debug, remote_graphics, remote_quick
from .reach_remote_command import encode_expression


def state_expression(game, key):
    group, action = key.split(':', 1)
    if group == 'QUICK':
        return remote_quick.toggle_read(game, action)
    if group == 'OBJECT':
        return object_debug.state_variable(game, action)
    if group == 'GRAPHICS':
        return remote_graphics.variable(game, action)
    return None


def keys_for_game(game):
    return tuple('QUICK:' + action for action, _, _ in remote_quick.ACTION_ITEMS
                 if remote_quick.toggle_read(game, action)) + tuple(
                 'OBJECT:' + action for action in object_debug.OPTIONS
                 if object_debug.available(game, action)) + tuple(
                 'GRAPHICS:' + key for key in remote_graphics.TOGGLES if remote_graphics.variable(game, key))


def local_changes(game, key, enabled):
    group, action = key.split(':', 1)
    if group == 'QUICK':
        changes = remote_quick.toggle_changes(game, action, enabled)
    elif group == 'GRAPHICS':
        changes = {remote_graphics.variable(game, action): enabled}
    else:
        changes = {object_debug.state_variable(game, action): enabled}
        if action != 'MASTER':
            changes['debug_objects'] = True
    # Keep aliases and master flags consistent with the command we sent.
    return {candidate: changes[state_expression(game, candidate)]
            for candidate in keys_for_game(game) if state_expression(game, candidate) in changes}


def snapshot_batches(game, keys):
    """Pack up to 12 flags per numeric reply, within every kit's wire budget.

    HS addition returns a real. Twelve bits remain exactly representable even
    in single precision. Snapshots contain no setters and never change the game.
    A leading zero gives + its required two operands even for a single flag.
    """
    batches, batch, terms = [], [], []
    for key in dict.fromkeys(keys):
        state = state_expression(game, key)
        if state is None:
            raise ValueError('This option has no readable game state')
        term = f'(if {state} {1 << len(batch)} 0)'
        expression = '(+ 0 ' + ' '.join(terms + [term]) + ')'
        if batch and (len(batch) == 12 or len(expression) > 950):
            batches.append((tuple(batch), '(+ 0 ' + ' '.join(terms) + ')'))
            batch, terms = [], []
            term = f'(if {state} 1 0)'
        batch.append(key)
        terms.append(term)
    if batch:
        batches.append((tuple(batch), '(+ 0 ' + ' '.join(terms) + ')'))
    from .reach_remote_command import PROTOCOLS
    for _, expression in batches:
        encode_expression(expression, PROTOCOLS[game])
    return tuple(batches)


def read(session, keys):
    batches = snapshot_batches(session.protocol.game, keys)

    def operation(client, deadline):
        values = {}
        for batch, expression in batches:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Reading game checkbox states timed out')
            result = client.request(expression, remaining)
            value = result.value
            if (result.type_id not in {6, 7, 8} or not isinstance(value, (int, float))
                    or not 0 <= value < 1 << len(batch) or int(value) != value):
                raise ValueError('The tool did not return checkbox states')
            mask = int(value)
            values.update((key, bool(mask & (1 << index))) for index, key in enumerate(batch))
        return values

    return session._submit_operation(operation, timeout=5.0)


@dataclass
class _Snapshot:
    connections: int
    values: dict = field(default_factory=dict)
    requested: bool = False
    started: bool = False
    poll: object = None
    write: object = None
    error: str = ''
    report_sync: bool = False
    after_pending: dict = field(default_factory=dict)


class LiveState:
    """One initial read per connection; further reads require explicit re-sync."""

    def __init__(self):
        self.token = 0
        self.session = None
        self.connections = None
        self._snapshots = {}
        self._current = None

    @property
    def values(self):
        return self._current.values if self._current is not None else {}

    @property
    def write(self):
        return self._current.write if self._current is not None else None

    @property
    def reading(self):
        return self._current is not None and self._current.poll is not None

    @property
    def error(self):
        return self._current.error if self._current is not None else ''

    @staticmethod
    def _cancel(snapshot):
        if snapshot.poll is not None:
            snapshot.poll.cancel()
        if snapshot.write is not None:
            snapshot.write[0].cancel()

    def bind(self, session):
        connections = session.info().connections if session is not None else None
        if session is not None and session.info().state != 'connected':
            session, connections = None, None
        if session is self.session and connections == self.connections:
            return
        self.token += 1
        self.session, self.connections = session, connections
        self._current = None
        if session is not None:
            snapshot = self._snapshots.get(session)
            if snapshot is None or snapshot.connections != connections:
                if snapshot is not None:
                    self._cancel(snapshot)
                snapshot = self._snapshots[session] = _Snapshot(connections)
            self._current = snapshot

    def clear(self):
        for snapshot in self._snapshots.values():
            self._cancel(snapshot)
        self._snapshots.clear()
        self.token += 1
        self.session, self.connections = None, None
        self._current = None

    def request_initial(self, session):
        self.bind(session)
        if self._current is not None:
            self._current.requested = True
        return self.token

    def known(self, key, token):
        return token == self.token and self.session is not None and key in self.values

    def checked(self, key, token):
        if token != self.token:
            return False
        if self.write is not None and self.write[1] == key:
            return self.write[2]
        return self.values.get(key, False)

    def set_pending(self, future, key, enabled):
        if self._current is None or self.reading or self.write is not None:
            raise RuntimeError('Wait for the current checkbox command')
        self._current.write = (future, key, enabled)

    def record_changes(self, session, connections, changes):
        """Apply confirmed one-shot effects to that connection's cached states."""
        snapshot = self._snapshots.get(session)
        if snapshot is None or snapshot.connections != connections or session.info().connections != connections:
            return
        values = {key: changes[state_expression(session.protocol.game, key)]
            for key in keys_for_game(session.protocol.game)
            if state_expression(session.protocol.game, key) in changes}
        snapshot.values.update(values)
        # The serialized worker completed earlier reads/writes first, but their
        # UI callbacks may still be pending. Do not let those older values win.
        if snapshot.poll is not None or snapshot.write is not None:
            snapshot.after_pending.update(values)

    def resync(self, session):
        self.bind(session)
        if self._current is None:
            raise ConnectionError('Select a connected tool')
        if self.reading or self.write is not None:
            raise RuntimeError('Wait for the current checkbox command')
        self._current.requested = True
        self._current.started = False
        self._current.error = ''
        self._current.report_sync = True

    def take_sync_result(self):
        snapshot = self._current
        if snapshot is not None and snapshot.report_sync and snapshot.started and not self.reading:
            snapshot.report_sync = False
            return snapshot.error or 'Toggle states synchronized'

    def tick(self, session, *, busy=False):
        self.bind(session)
        for previous in tuple(self._snapshots):
            if previous.info().state in {'closed', 'exited', 'error'}:
                self._cancel(self._snapshots.pop(previous))
        snapshot = self._current
        if snapshot is None:
            return None
        write_error = None
        if snapshot.poll is not None and snapshot.poll.done():
            future, snapshot.poll = snapshot.poll, None
            try:
                values = future.result()
                snapshot.values.update(values)
                snapshot.error = ''
            except Exception as exc:
                snapshot.error = str(exc)
        if self.write is not None and self.write[0].done():
            future, key, enabled = self.write
            try:
                future.result()
                snapshot.values.update(local_changes(session.protocol.game, key, enabled))
            except Exception as exc:
                write_error = str(exc)
            snapshot.write = None
        if snapshot.poll is None and snapshot.write is None and snapshot.after_pending:
            snapshot.values.update(snapshot.after_pending)
            snapshot.after_pending.clear()
        if snapshot.requested and not snapshot.started and not busy and self.write is None:
            snapshot.started = True  # Failures require explicit re-sync, never a retry loop.
            try:
                snapshot.poll = read(session, keys_for_game(session.protocol.game))
            except Exception as exc:
                snapshot.error = str(exc)
        return write_error
