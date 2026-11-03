"""Reusable Mantini point and squad definitions, including Bonobo XML import."""
from dataclasses import asdict
import json
from pathlib import Path
import uuid

from mantini_core.mantini_tasks import MAX_FILE_BYTES, NamedPoint, Squad, Task


def directory(project, kind):
    if kind not in {'POINTS', 'SQUADS'}: raise ValueError('Unknown library kind')
    return Path(project).resolve() / 'user/all/mantini/foundry' / ('point_sets' if kind == 'POINTS' else 'squads')


def read(path, kind):
    with Path(path).open('rb') as stream: data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES: raise ValueError('Library file exceeds 1 MiB')
    cls = NamedPoint if kind == 'POINTS' else Squad
    if Path(path).suffix.lower() == '.xml':
        from mantini_core.mantini_legacy import xml_root, _points, import_squads
        root = xml_root(data)
        if kind == 'POINTS':
            if root.tag not in {'PointSet', 'TaskSet'}: raise ValueError('Choose a Mantini point-set XML file')
            rows = tuple(_points(root))
        else:
            if root.tag != 'Squad' or not root.get('Name'): raise ValueError('Choose a Bonobo squad XML file')
            rows, notes = import_squads((Task('STANCE', target=root.get('Name'), value='default'),),
                                       resources=(data.decode('utf-8-sig'),))
            if notes: raise ValueError('; '.join(notes))
            from mantini_core.mantini_exchange import extension
            from dataclasses import replace
            extra = extension(root)
            if extra and 'auto_spawn' in extra:
                rows = tuple(replace(row, auto_spawn=extra['auto_spawn']) for row in rows)
    else:
        doc = json.loads(data)
        if not isinstance(doc, dict) or doc.get('format') != 'foundry-mantini-library' or doc.get('version') != 1 or doc.get('kind') != kind:
            raise ValueError('Choose a matching Foundry Mantini library file')
        try: rows = tuple(cls(**row) for row in doc['items'])
        except (KeyError, TypeError) as exc: raise ValueError('Invalid library definitions') from exc
    validate(rows, kind)
    return rows


def validate(rows, kind):
    if kind not in {'POINTS', 'SQUADS'}: raise ValueError('Unknown library kind')
    limit = 512 if kind == 'POINTS' else 128
    if not 1 <= len(rows) <= limit or len({row.name for row in rows}) != len(rows):
        raise ValueError(f'Choose between 1 and {limit} uniquely named definitions')
    for row in rows: row.validate()


def save(path, kind, rows):
    validate(rows, kind)
    path = Path(path)
    if not path.suffix: path = path.with_suffix('.json')
    if path.suffix.lower() != '.json': raise ValueError('Save libraries as JSON; imported XML remains unchanged')
    content = json.dumps(dict(format='foundry-mantini-library', version=1, kind=kind,
                              items=[asdict(row) for row in rows]), ensure_ascii=False, indent=2) + '\n'
    if len(content.encode('utf-8')) > MAX_FILE_BYTES: raise ValueError('Library file exceeds 1 MiB')
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name('.mantini_' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_text(content, encoding='utf-8')
        temporary.replace(path)
    finally:
        if temporary.exists(): temporary.unlink()
    return path
