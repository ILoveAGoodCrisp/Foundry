"""Performance document service. Native tags stay on one editor worker."""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from mantini_core import mantini_performances as native, remote_mantini as runtime


@dataclass(frozen=True)
class CastRequest:
    scenario: str
    owner: str
    hashes: tuple
    performance: str = ''
    spec: object = None
    squads: tuple = ()
    squad: str = ''

    def verify(self):
        for path, digest in self.hashes:
            if not Path(path).is_file() or sha256(Path(path).read_bytes()).digest() != digest:
                raise ValueError('The scenario or its resources changed on disk. Reload the performance editor before continuing.')


class Editor:
    def __init__(self):
        self.doc = self.project = None
        self.path, self.index, self.active = ['thespian'], 0, 0

    def close(self):
        if self.doc:
            self.doc.close()
            native.documents.pop(self.doc.key, None)
        self.doc = self.project = None

    def open(self, project, scenario):
        if not project or project.game != 'reach':
            raise ValueError('Scenario performance editing currently requires Reach.')
        scenario = str(scenario).strip()
        if not scenario:
            raise ValueError('Choose a scenario to open.')
        if not scenario.lower().endswith('.scenario'):
            scenario += '.scenario'
        doc = native.Document(project.root, scenario, tags_root=project.tags_root)
        self.close()
        self.doc, self.project = doc, project
        self.path, self.index, self.active = ['thespian'], 0, 0
        return self.snapshot()

    def snapshot(self):
        doc = self.doc
        if not doc:
            return None
        block = doc.block(self.path)
        self.index = max(0, min(self.index, len(block) - 1))
        names = doc.performance_names()
        if self.path[0] == 'thespian':
            self.active = self.path[1] if len(self.path) > 1 else self.index
        self.active = max(0, min(self.active, len(names) - 1))
        fields, blocks = doc.fields(self.path, self.index) if len(block) else ([], [])
        squads = tuple(str(doc.doc.value(row, 'name') or '') for row in doc.doc.block(doc.doc.tag.root(), 'squads'))
        return dict(scenario=doc.scenario, owner=doc.owner, revision=doc.revision, dirty=doc.dirty,
            path=list(self.path), index=self.index, active=self.active, names=names,
            rows=tuple(doc.label(row, i) for i, row in enumerate(block)), fields=fields, blocks=blocks,
            roles=doc.roles(self.active) if names else [], squads=tuple(name for name in squads if name))

    def navigate(self, path, index=0):
        self.path, self.index = list(path), index
        return self.snapshot()

    def points(self):
        rows = self.doc.doc.block(self.doc.doc.tag.root(), 'scripting data')
        if not len(rows):
            rows.add()
            self.doc.changed()
        return self.navigate(['scripting data', 0, 'point sets'])

    def set(self, name, kind, value, bit=-1, *, palette=False):
        if palette:
            self.doc.palette_tag(self.path, self.index, name, value)
        else:
            self.doc.set(self.path, self.index, name, kind, value, bit)
        return self.snapshot()

    def execute(self, action, args=(), kwargs=None, changes=()):
        """Commit visible fields before navigating, saving or preparing a cast."""
        try:
            for field, value in changes:
                self.doc.set(self.path, self.index, field['name'], field['kind'], value, field.get('bit', -1))
            result = getattr(self, action)(*args, **(kwargs or {}))
            return result, self.snapshot(), ''
        except Exception as exc:
            return None, self.snapshot(), str(exc)

    def edit(self, action):
        self.index = self.doc.edit(self.path, self.index, action)
        return self.snapshot()

    def save(self, copy_path=''):
        result = self.doc.save(copy_path)
        return self.snapshot(), result

    def request(self, casts=(), camera=True, *, require_cast=False, squad=''):
        doc = self.doc
        if doc is None:
            raise ValueError('Open a performance scenario first.')
        if doc.dirty:
            raise ValueError('Save the scenario before loading or playing its performances.')
        request = CastRequest(doc.scenario, doc.owner, tuple((str(p), digest) for p, digest in doc.hashes.items()))
        request.verify()
        names = doc.performance_names()
        from dataclasses import replace
        if not names and require_cast:
            raise ValueError('Select a performance.')
        if names:
            request = replace(request, performance=names[self.active])
        if squad:
            if squad not in self.snapshot()['squads']:
                raise ValueError('Choose a scenario squad.')
            request = replace(request, squad=squad)
        if not require_cast:
            return request
        roles = doc.roles(self.active)
        if tuple(r['name'] for r in roles) != tuple(r['name'] for r in casts):
            raise ValueError('Refresh the cast after changing roles.')
        own = [r for r in casts if not r.get('use_scenario')]
        if not own:
            raise ValueError('Use Activate Existing Cast when all roles use scenario actors.')
        if len(own) > 16:
            raise ValueError('Create at most 16 preview actors; bind additional roles to scenario squads.')
        squads = tuple(dict.fromkeys(r.get('squad', '') for r in casts if r.get('use_scenario')))
        available = self.snapshot()['squads']
        if any(not name or name not in available for name in squads):
            raise ValueError('Choose valid scenario squads for the existing cast.')
        perf = doc.block(['thespian'])[self.active]
        position, facing = (doc.doc.value(perf, key) for key in ('position', 'template facing'))
        def origin(row):
            role = next(r for r in roles if r['name'] == row['name'])
            return runtime.Point(position.x, position.y, facing.yaw, facing.pitch, from_camera=camera,
                scenario_reference=role['spawn_point'] if not camera else '', z=position.z, use_xyz=not camera)
        first = own[0]
        spec = runtime.PreviewSpec(first['character'], first['weapon'], vehicle=first['vehicle'], origin=origin(first),
            squads=tuple(runtime.SquadSpec('performance_role_' + str(i), row['character'], row['weapon'],
                vehicle=row['vehicle'], origin=origin(row)) for i, row in enumerate(own[1:])))
        return replace(request, spec=spec, squads=squads)
