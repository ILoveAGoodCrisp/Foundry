"""Shared results for Reach Live View authoring and its diagnostics."""
from dataclasses import dataclass
from enum import Enum


class Phase(Enum):
    READY = 'Ready'
    APPLYING = 'Syncing'
    APPLIED = 'Applied'
    PENDING = 'Pending'
    UNSUPPORTED = 'Unsupported'
    REBUILD = 'Rebuild required'
    RELOAD = 'Reload required'
    CONFLICT = 'Changed during sync'
    DISCONNECTED = 'Connection lost'
    FAILED = 'Sync paused'


class PendingEdit(ValueError):
    """A draft remains in Blender until its requirements are met."""
    phase = Phase.PENDING


class UnsupportedEdit(PendingEdit):
    phase = Phase.UNSUPPORTED


class RebuildRequired(PendingEdit):
    phase = Phase.REBUILD


class ReloadRequired(PendingEdit):
    phase = Phase.RELOAD


class Issue(str):
    """Keep the message compatible with existing Blender reports and samplers."""
    def __new__(cls, detail, phase, prefix=''):
        issue = super().__new__(cls, f'{prefix}{detail}')
        issue.phase = phase
        issue.detail = detail
        return issue


def issue(value, prefix=''):
    phase = getattr(value, 'phase', None)
    if phase is None:
        if isinstance(value, (ConnectionError, TimeoutError)):
            phase = Phase.DISCONNECTED
        else:
            phase = Phase.PENDING
    return Issue(getattr(value, 'detail', str(value)), phase, prefix)


@dataclass(frozen=True)
class Status:
    phase: Phase
    message: str = ''

    @property
    def actionable(self):
        if self.phase == Phase.PENDING:
            return bool(self.message)
        return self.phase not in {Phase.READY, Phase.APPLYING, Phase.APPLIED}


class Readiness:
    """Keep the last result per feature and discard stale UI acknowledgements."""
    def __init__(self):
        self.connection = Status(Phase.APPLYING)
        self.features = {}
        self.generation = 0

    def begin(self, features):
        for name in features:
            self.features[name] = Status(Phase.APPLYING)
        return self.generation

    def finish(self, generation, features, errors):
        if generation != self.generation:
            return False
        for name in features:
            error = errors.get(name)
            if error:
                self.block(name, error)
            else:
                self.features[name] = Status(Phase.APPLIED)
        return True

    def block(self, name, error):
        entry = issue(error)
        self.features[name] = Status(entry.phase, entry.detail)

    def invalidate(self):
        self.generation += 1
        self.features.clear()

    def fail(self, exc, *, connected):
        failure = issue(exc)
        phase = failure.phase
        if not connected or isinstance(exc, (ConnectionError, TimeoutError)):
            phase = Phase.DISCONNECTED
        elif phase == Phase.PENDING:
            phase = Phase.FAILED
        self.connection = Status(phase, failure.detail)
        for name, result in self.features.items():
            if result.phase == Phase.APPLYING:
                self.features[name] = self.connection

    def for_save(self, *, busy, settled, matches, error):
        if self.connection.actionable:
            return self.connection
        if self.connection.phase == Phase.APPLYING or busy or not settled:
            return Status(Phase.APPLYING)
        if error:
            entry = issue(error)
            return Status(entry.phase, entry.detail)
        if matches:
            return Status(Phase.APPLIED)
        return Status(Phase.PENDING)
