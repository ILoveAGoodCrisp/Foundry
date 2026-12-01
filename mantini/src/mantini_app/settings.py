from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import uuid

from foundry_runtime.project_config import directory_path, read_project_records

GAMES = {'halo2': 'Halo 2', 'halo3': 'Halo 3', 'halo3odst': 'Halo 3: ODST',
         'reach': 'Halo: Reach', 'halo4': 'Halo 4', 'halo2a': 'Halo 2 Anniversary MP'}


@dataclass(frozen=True)
class Project:
    root: str
    game: str = 'reach'
    name: str = ''
    tags: str = ''
    data: str = ''

    @property
    def tags_root(self):
        return directory_path(self.root, self.tags, 'tags')

    @property
    def data_root(self):
        return directory_path(self.root, self.data, 'data')

    @property
    def label(self):
        return self.name or Path(self.root).name


class Settings:
    def __init__(self, path=None):
        self.path = Path(path) if path else Path(os.environ.get('APPDATA', Path.home())) / 'Foundry/Mantini/settings.json'
        self.values = {}
        self.warning = ''
        try:
            if self.path.exists():
                value = json.loads(self.path.read_text(encoding='utf-8'))
                if not isinstance(value, dict):
                    raise ValueError('Expected an object')
                self.values = value
        except (OSError, ValueError) as exc:
            self.warning = f'Could not load Mantini settings: {exc}'

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + '.' + uuid.uuid4().hex + '.tmp')
        try:
            temporary.write_text(json.dumps(self.values, indent=2) + '\n', encoding='utf-8')
            temporary.replace(self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def projects(self):
        result = []
        for record in self.values.get('projects', []):
            try:
                p = Project(**record)
                if p.root and p.game in GAMES:
                    result.append(p)
            except (TypeError, KeyError):
                continue
        # Import Foundry configurations read-only, keeping distinct tags/data roots.
        foundry = Path(os.environ.get('APPDATA', Path.home())) / 'Foundry/projects.json'
        try:
            records = read_project_records(foundry)
            for r in records:
                if r.get('game') in GAMES:
                    p = Project(r['project_path'], r['game'], r.get('name', ''),
                                r.get('tags_directory', ''), r.get('data_directory', ''))
                    if p not in result:
                        result.append(p)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            self.warning = f'Could not import Foundry projects: {exc}'
        return result

    def remember_projects(self, projects):
        self.values['projects'] = [asdict(p) for p in projects]
