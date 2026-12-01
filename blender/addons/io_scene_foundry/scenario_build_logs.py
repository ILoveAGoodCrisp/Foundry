"""Session logs for explicit scenario builds, including their private engine reports."""
from concurrent.futures import CancelledError
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from threading import RLock
from uuid import uuid4


_HISTORY_LIMIT = 12
_LOG_LIMIT = 8 * 1024 * 1024
_REPORT_LIMIT = 512 * 1024
_directory = None
_history = {}
_lock = RLock()
_current = ContextVar('scenario_build_log', default=None)


class BuildLog:
    def __init__(self, label, scenario, root, path):
        self.label = label
        self.scenario = scenario
        self.root = root
        self.path = path
        self.started = datetime.now().strftime('%H:%M:%S')
        self.status = 'Running'
        self._size = 0
        self._truncated = False
        self._lock = RLock()

    def write(self, data):
        with self._lock:
            if self.status != 'Running' or self._truncated:
                return
            remaining = _LOG_LIMIT - self._size
            if len(data) > remaining:
                data = data[:remaining] + b'\n[Build output exceeded 8 MiB.]\n'
                self._truncated = True
            self._append(data)

    def _append(self, data):
        try:
            with self.path.open('ab', buffering=0) as stream:
                self._size += stream.write(data)
        except OSError:
            # Diagnostics must not change build success or cleanup.
            pass

    def finish(self, status, message):
        with self._lock:
            self.status = status
            self._append(f'\n[{status}] {message}\n'.encode('utf-8', errors='replace'))
        with _lock:
            _prune()


def configure(directory):
    global _directory
    with _lock:
        _directory = directory
        _history.clear()


def recent(root):
    with _lock:
        return tuple(log for log in reversed(_history.values()) if log.root == root)


def find(identifier, root):
    with _lock:
        log = _history.get(identifier)
        return log if log is not None and log.root == root else None


def _prune():
    completed = [key for key, log in _history.items() if log.status != 'Running']
    for key in completed[:-_HISTORY_LIMIT]:
        try:
            _history[key].path.unlink(missing_ok=True)
        except OSError:
            # The output viewer may have the file open briefly. Retry later.
            continue
        del _history[key]


@contextmanager
def record(label, path, root, cancelled=None):
    with _lock:
        directory = _directory
        log = None
        if directory is not None:
            try:
                directory.mkdir(parents=True, exist_ok=True)
                identifier = uuid4().hex
                log = BuildLog(label, Path(path).relative_to(root).as_posix(), root, directory / (identifier + '.log'))
                log.path.touch(exist_ok=False)
            except (OSError, ValueError):
                log = None
            else:
                _history[identifier] = log
    if log is None:
        yield
        return
    token = _current.set(log)
    try:
        note(f'{label} · {log.scenario}')
        yield log
    except Exception as exc:
        was_cancelled = isinstance(exc, CancelledError) or (cancelled is not None and cancelled.is_set())
        log.finish('Cancelled' if was_cancelled else 'Failed', str(exc))
        raise
    else:
        if log.status == 'Running':
            log.finish('Complete', 'Build process finished.')
    finally:
        _current.reset(token)


def submit(executor, label, path, root, cancelled, function, *args, **kwargs):
    def run():
        with record(label, path, root, cancelled):
            return function(*args, **kwargs)

    return executor.submit(run)


def current():
    return _current.get()


def note(message):
    if log := current():
        log.write(f'\n{message}\n'.encode('utf-8', errors='replace'))


def progress_callback(state):
    log = current()

    def report(message):
        nonlocal log
        state.text = message
        if log is None:
            log = current()
        if log is not None:
            log.write(f'\n{message}\n'.encode('utf-8', errors='replace'))

    return report


def collect_engine_reports(working):
    """Copy reports from a private working directory before its cleanup."""
    log = current()
    if log is None:
        return
    try:
        working = working.resolve()
        reports = sorted((working / 'reports').glob('reports_*'), reverse=True)[:3]
        filenames = ('debug.txt', 'ai_debug.txt', 'debug_full.txt', 'system_log.txt', 'crash_info.txt')
        for folder in (working, working / 'crash_report', *reports):
            for name in filenames:
                path = folder / name
                try:
                    if not path.resolve().is_relative_to(working) or not path.is_file():
                        continue
                    with path.open('rb') as stream:
                        size = stream.seek(0, 2)
                        if not size:
                            continue
                        stream.seek(max(0, size - _REPORT_LIMIT))
                        data = stream.read(_REPORT_LIMIT)
                    label = path.relative_to(working).as_posix()
                    note(f'--- {label}' + (' (tail)' if size > _REPORT_LIMIT else '') + ' ---')
                    log.write(data)
                except (OSError, RuntimeError):
                    continue
    except (OSError, RuntimeError):
        pass
