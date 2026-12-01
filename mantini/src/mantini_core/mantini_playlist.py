"""Sequential Mantini task-set playlists using the existing owned job runner."""
from dataclasses import dataclass, replace
import json
from pathlib import Path
import uuid

from mantini_core import mantini_tasks as tasks

MAX_ENTRIES = 128


@dataclass(frozen=True)
class Entry:
    path: str
    repeat: int = 1

    def validate(self):
        if not isinstance(self.path, str) or not self.path or len(self.path) > 4096:
            raise ValueError('Choose a saved task set for every playlist entry')
        if type(self.repeat) is not int or not 1 <= self.repeat <= 100000:
            raise ValueError('Entry repeats must be between 1 and 100000')


def validate(entries):
    if not 1 <= len(entries) <= MAX_ENTRIES: raise ValueError(f'Playlists need 1 to {MAX_ENTRIES} entries')
    for entry in entries: entry.validate()


def save(path, project, entries, *, loop=False):
    validate(entries)
    if type(loop) is not bool: raise ValueError('Invalid playlist loop option')
    root, path = Path(project).resolve(), Path(path)
    if not path.suffix: path = path.with_suffix('.json')
    if path.suffix.lower() != '.json': raise ValueError('Save playlists as JSON')
    rows = []
    for entry in entries:
        source = Path(entry.path).resolve()
        rows.append(dict(path=source.relative_to(root).as_posix() if source.is_relative_to(root) else str(source), repeat=entry.repeat))
    content = json.dumps(dict(format='foundry-mantini-playlist', version=1, entries=rows, loop=loop), indent=2) + '\n'
    if len(content.encode('utf8')) > tasks.MAX_FILE_BYTES: raise ValueError('Playlist exceeds 1 MiB')
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name('.playlist_' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_text(content, encoding='utf8')
        temporary.replace(path)
    finally:
        if temporary.exists(): temporary.unlink()


def read(path, project, *, with_loop=False):
    with Path(path).open('rb') as stream: data = stream.read(tasks.MAX_FILE_BYTES + 1)
    if len(data) > tasks.MAX_FILE_BYTES: raise ValueError('Playlist exceeds 1 MiB')
    doc = json.loads(data)
    if not isinstance(doc, dict) or doc.get('format') != 'foundry-mantini-playlist' or doc.get('version') != 1:
        raise ValueError('Not a Foundry Mantini playlist')
    rows = doc.get('entries')
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_ENTRIES: raise ValueError('Invalid playlist entries')
    entries = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('path'), str): raise ValueError('Invalid playlist entry')
        entry = Entry(str((Path(project) / row['path']).resolve()), row.get('repeat', 1))
        entry.validate()
        entries.append(entry)
    loop = doc.get('loop', False)
    if type(loop) is not bool: raise ValueError('Invalid playlist loop option')
    return (tuple(entries), loop) if with_loop else tuple(entries)


class Job:
    def __init__(self, session, spec, info, entries, *, loop=False, weapon_up=True, task_sets=None, start=True):
        validate(entries)
        if type(loop) is not bool: raise ValueError('Invalid playlist loop option')
        if task_sets is not None and len(task_sets) != len(entries): raise ValueError('Playlist snapshots do not match its entries')
        self.session, self.spec, self.info = session, spec, info
        self.loop, self.weapon_up = loop, weapon_up
        self.sets = []
        # Resolve and validate every entry before creating any actors. Changes
        # made to a source file during playback take effect on the next run.
        self.prepared = []
        for index, entry in enumerate(entries):
            item = replace(tasks.read(entry.path) if task_sets is None else task_sets[index], loop=entry.repeat > 1, repeat_count=entry.repeat)
            try:
                self.prepared.append(tasks.Job(session, spec, info, item, weapon_up=weapon_up, start=False))
            except (ValueError, OSError) as exc:
                raise ValueError(f'Entry {index+1} — {item.name}: {exc}') from exc
            self.sets.append(item)
        self.index, self.cycle, self.done = 0, 1, False
        self.current = None
        self.previous = None
        self.status = 'Playlist ready'
        if start:
            self.start()

    def start(self):
        if self.current is not None: raise ValueError('Playlist has already started')
        self._start()

    @property
    def future(self):
        return self.current.future if self.current is not None else None

    def _start(self):
        candidate = (self.prepared[self.index] if self.cycle == 1 else
            tasks.Job(self.session, self.spec, self.info, self.sets[self.index], weapon_up=self.weapon_up, start=False))
        # A synchronous CREATE rejection (for example a missing weapon tag)
        # leaves the previous entry's actors and ownership intact for Stop.
        candidate.start()
        self.previous, self.current = self.current, candidate
        self._status()

    def _status(self):
        self.status = f'Playlist {self.index + 1}/{len(self.sets)} · {self.sets[self.index].name} · {self.current.status}'

    def stop(self, *, remove=True):
        self.done, self.status = True, 'Stopping playlist…'
        if self.previous is not None and (self.current.phase == 'OBJECTIVES' or
                                          self.current.phase == 'CREATE' and self.current.future.cancel()):
            # Until the queued CREATE runs, the previous entry still owns the
            # visible actors. Keep that ownership token when cancelling it.
            self.current.future.cancel()
            self.current.done = True
            return self.previous.stop(remove=remove)
        return self.current.stop(remove=remove)

    def pump(self):
        if self.done: return
        try:
            self.current.pump()
            self._status()
            if not self.current.done: return
            if self.current.status != 'Task set finished':
                self.done = True
                return
            self.index += 1
            if self.index == len(self.sets):
                if not self.loop:
                    self.done, self.status = True, 'Playlist finished'
                    return
                self.index = 0
                self.cycle += 1
            self._start()
        except Exception as exc:
            self.done, self.status = True, f'Playlist stopped: {exc}'
