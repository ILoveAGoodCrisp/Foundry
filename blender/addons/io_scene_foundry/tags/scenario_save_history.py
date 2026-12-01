"""Guarded scenario-save checkpoints, independent of Blender's undo storage.

Undo changes the author's desired state, never disk. An explicit later save can
replay that state's transaction baseline, including hidden/deleted native rows.
Every touched file must still match the last acknowledged disk version.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import file_digest, sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
import zlib

_active = ContextVar('foundry_scenario_save_history', default=None)


def current():return _active.get()


def file_bytes(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def disk_revision(path):
    try:
        with path.open('rb') as source:
            return file_digest(source, 'sha256').hexdigest()
    except FileNotFoundError:
        return None


@dataclass(frozen=True)
class FilePayload:
    """An owned snapshot of a generated tag that may be too large for undo memory."""
    path: Path
    digest: str
    owner: TemporaryDirectory = field(repr=False, compare=False)

    @classmethod
    def capture(cls, source, storage):
        directory = TemporaryDirectory(prefix='foundry_saved_tag_', dir=storage)
        path = Path(directory.name) / source.name
        try:
            with path.open('wb') as output:
                digest = cls._copy(source, output)
        except BaseException:
            directory.cleanup()
            raise
        return cls(path, digest, directory)

    @staticmethod
    def _copy(path, destination):
        digest = sha256()
        with path.open('rb') as source:
            while chunk := source.read(1024 * 1024):
                destination.write(chunk)
                digest.update(chunk)
        return digest.hexdigest()

    def write_to(self, destination):
        if self._copy(self.path, destination) != self.digest:
            raise ValueError(f'The stored copy of {self.path.name} changed. Rebuild it before saving.')

    def read(self):
        data = self.path.read_bytes()
        if revision(data) != self.digest:
            raise ValueError(f'The stored copy of {self.path.name} changed. Rebuild it before saving.')
        return data

    def __deepcopy__(self, memo):
        return self


def revision(data):
    if isinstance(data, FilePayload):
        return data.digest
    return sha256(data).hexdigest() if data is not None else None


def read_bytes(path):
    path=Path(path).resolve();scope=current()
    if scope and path in scope.reads:
        data = scope.reads[path]
        if data is None:
            raise FileNotFoundError(str(path))
        return data.read() if isinstance(data, FilePayload) else data
    return path.read_bytes()


def replaying():
    scope=current()
    return bool(scope and scope.reads)


@dataclass
class Transaction:
    reads: dict = field(default_factory=dict)
    expected: dict = field(default_factory=dict)
    committed: dict = field(default_factory=dict)
    file_backed: dict = field(default_factory=dict)
    acknowledged_sources: dict = field(default_factory=dict)

    def acknowledge_edited_source(self, path, data):
        """An explicit source operation can journal the selected on-disk edit."""
        stamp = revision(data)
        if self.reads or path not in self.expected or self.expected[path] == stamp:
            return
        self.expected[path] = stamp
        self.acknowledged_sources[path] = data

    def plan(self, files, expected):
        result=dict(self.reads);result.update(files)
        guards=dict(expected or {})
        for path,stamp in self.expected.items():
            actual=disk_revision(path)
            if actual!=stamp:raise ValueError(f'{path.name} changed outside this scenario save history. Reload its editors before saving.')
            if path in result:guards[path]=stamp
        return tuple(result.items()),guards


@contextmanager
def transaction(reads=None, expected=None, *, file_backed=None):
    scope=Transaction(dict(reads or {}),dict(expected or {}),file_backed=dict(file_backed or {}));token=_active.set(scope)
    try:
        yield scope
    except BaseException:
        # A UI-binding failure after the file commit must not leave a half
        # acknowledged save. Disable replay while restoring that commit.
        _active.reset(token);token=None
        replaced = {path: (old, new) for path, (old, new) in scope.committed.items() if old != new}
        if replaced:
            from .scenario_resources import _commit_files
            _commit_files(((p,old) for p,(old,new) in replaced.items()),
                          expected={p:revision(new) for p,(_,new) in replaced.items()},
                          file_backed={p:new for p,(_,new) in replaced.items() if isinstance(new, FilePayload)})
        raise
    finally:
        if token is not None:_active.reset(token)


def archive(data):
    return data if data is None or isinstance(data, FilePayload) else zlib.compress(data)


def unarchive(data):
    return zlib.decompress(data) if isinstance(data, bytes) else data


class History:
    def __init__(self, epoch, source, caches):
        self.source=Path(source).resolve();self.disk=epoch
        raw=self.source.read_bytes()
        self.versions={epoch:({self.source:zlib.compress(raw)},caches)}
        self.expected={self.source:sha256(raw).hexdigest()}
        self.file_backed={}

    def prepare(self, epoch):
        if epoch not in self.versions:
            raise ValueError('This scenario undo state has no saved baseline. Reload the scenario editors before saving.')
        files,caches=self.versions[epoch]
        reads={p:unarchive(raw) for p,raw in files.items()} if epoch!=self.disk else {}
        return reads,dict(self.expected),caches

    def accept(self, scope, caches):
        if not scope.committed:return self.disk
        # Files first touched in a later save still need their original bytes
        # in older checkpoints (split resources and referenced source files).
        for path,(old,_) in scope.committed.items():
            before = archive(old)
            for files,_ in self.versions.values():files.setdefault(path,before)
        files=dict(self.versions[self.disk][0])
        for path,(old,new) in scope.committed.items():
            files[path]=archive(new)
            self.expected[path]=revision(new)
            if isinstance(new, FilePayload):self.file_backed[path]=new
            else:self.file_backed.pop(path,None)
        self.disk=uuid4().hex;self.versions[self.disk]=files,caches
        return self.disk
