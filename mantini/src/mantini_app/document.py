"""Desktop document operations that preserve the existing version-12 format."""
from dataclasses import asdict, replace
import json
from pathlib import Path
import uuid

from mantini_core import mantini_tasks as tasks


def new_document():
    return tasks.TaskSet('Untitled', '', (tasks.Task(),))


def save_file(path, item):
    item.validate()
    path = Path(path).resolve()
    if path.suffix.lower() != '.json':
        raise ValueError('Save as a JSON preset. Use Export XML for the legacy format.')
    payload = asdict(item)
    payload.pop('source')
    payload.update(format='foundry-mantini', version=12)
    data = (json.dumps(payload, indent=2, ensure_ascii=False) + '\n').encode('utf-8')
    if len(data) > tasks.MAX_FILE_BYTES:
        raise ValueError('Task set is larger than 1 MiB')
    temporary = path.with_name('.mantini_' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_bytes(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return replace(item, source=str(path))


def library(project):
    rows, errors = [], []
    for path in dict.fromkeys(tasks.catalog(project)):
        try:
            rows.append((path, tasks.read(path)))
        except (OSError, ValueError, TypeError) as exc:
            errors.append(f'{path.name}: {exc}')
    return rows, errors
