"""Named scenario object transforms, serialized with the other live commands."""
from dataclasses import dataclass, replace
import math
from pathlib import Path
import time

from . import reach_model

GAMES = {'reach', 'halo4', 'halo2a'}
INTERVAL = 1 / 60


def key(path):
    return str(path).replace('\\', '/').strip().casefold()


def real(value):
    if not math.isfinite(value) or abs(value) > 100000:
        raise ValueError('Object transforms must be finite and within 100,000 game units')
    return f'{value:.9f}'.rstrip('0').rstrip('.') or '0'


def basis(yaw, pitch, roll):
    """Scenario Euler composition: Rx(roll) Ry(-pitch) Rz(yaw).

    The H4/2AMP setters copy these raw tag angles. This differs from Mantini's
    yaw-first facing basis when more than one angle is nonzero.
    """
    cy, sy, cp, sp, cr, sr = math.cos(yaw), math.sin(yaw), math.cos(pitch), math.sin(pitch), math.cos(roll), math.sin(roll)
    return (cp*cy, cr*sy-sr*sp*cy, sr*sy+cr*sp*cy), (-sp, -sr*cp, cr*cp)


@dataclass(frozen=True)
class Transform:
    name: str
    definition: str
    position: tuple
    rotation: tuple  # Native scenario yaw, pitch, roll, in radians.
    scale: float
    by_uid: bool = False

    def validate(self):
        if not self.name or not self.definition:
            raise ValueError('Select a named Scenario Object with an object tag')
        reach_model.quote(self.name)
        if len(self.position) != 3 or len(self.rotation) != 3:
            raise ValueError('A transform needs three position and rotation components')
        for value in (*self.position, *self.rotation, self.scale): real(value)
        if self.scale <= 0 or real(self.scale) == '0':
            raise ValueError('Object sync requires a positive, uniform scale')


@dataclass(frozen=True)
class Placement:
    name: str
    definition: str
    uid: int | None
    parent: int


def placements(tags_root, scenario, game):
    """Read the loaded scenario and its children without modifying any tags."""
    from ..tags.scenario_objects import object_types, native_field
    from ..tags.backend import TagDocument, read_only_tags
    result, visited = {}, set()
    tags_root = Path(tags_root).resolve()

    def visit(path):
        path = (tags_root / path).resolve()
        if not path.is_relative_to(tags_root):
            raise ValueError('Scenario references must be inside the project tags folder')
        if path in visited: return
        visited.add(path)
        with TagDocument(path, tags_root=tags_root, game=game, must_exist=True) as doc:
            root = doc.tag.root()
            names = [doc.value(row, 'name') for row in doc.block(root, 'object names')]
            for block, palette, *_ in object_types(game):
                references = [doc.reference(row, 'name') for row in doc.block(root, palette)]
                for row in doc.block(root, block):
                    name_index, type_index = doc.value(row, 'name'), doc.value(row, 'type')
                    if not 0 <= name_index < len(names) or not 0 <= type_index < len(references): continue
                    name, reference = names[name_index], references[type_index]
                    if not name or reference is None: continue
                    uid = native_field(row, ('object data', 'object id', 'unique id'), required=False)
                    parent = native_field(row, ('object data', 'parent id', 'parent object'), required=False)
                    entry = Placement(name, reference.RelativePathWithExtension,
                                      uid.value if uid is not None else None,
                                      parent.value if parent is not None else -1)
                    result.setdefault(name.casefold(), []).append(entry)
            children = root.field('child scenarios')
            for row in children.as_block() if children is not None else ():
                reference = doc.reference(row, 'tag')
                if reference is not None: visit(reference.RelativePathWithExtension)

    with read_only_tags():
        visit(str(scenario).removesuffix('.scenario') + '.scenario')
    return result


def orientation_command(game, transform, uid=None):
    if game not in {'halo4', 'halo2a'}:
        raise ValueError('Direct orientation commands require Halo 4 or Halo 2AMP')
    transform.validate()
    name = reach_model.quote(transform.name)
    if transform.by_uid:
        if type(uid) is not int or not -0x80000000 <= uid < 0xffffffff or uid == -1:
            raise ValueError('This scenario object has no valid UID')
        target = str(uid - 0x100000000 if uid > 0x7fffffff else uid)
        function = 'object_set_orientation_direct_by_id'
    else:
        target, function = name, 'object_set_orientation_direct'
    values = ' '.join(real(value) for value in (*transform.position, *transform.rotation))
    exists = f'(> (list_count {name}) 0)'
    # A direct orientation edit can rebuild the placed object. Resolve its name
    # again for scale, rather than reusing the previous runtime datum.
    return (f'(begin (if {exists} (begin ({function} {target} {values}) '
            f'(if {exists} (object_set_scale {name} {real(transform.scale)} 0)))) {exists})')


def supported(session):
    if session.protocol.game not in GAMES:
        raise ValueError('Object transform sync supports Reach, Halo 4 and Halo 2AMP')
    if session.info().state != 'connected':
        raise ConnectionError('Wait for the selected tool to connect')
    if session.protocol.game == 'reach':
        from ..mantini import mantini_spatial_native as native
        native.require_pose(session)
        if getattr(session.process, 'mantini_pose_version', 0) < 9:
            raise ValueError('Relaunch Reach TagTest through Foundry to enable object transform sync')


class Sync:
    """One connection/map, one outstanding update, and no backlog of old poses."""
    def __init__(self, session, *, scenario=''):
        supported(session)
        self.session = session
        self.connections = session.info().connections
        self.context = session.process.model_context()
        if scenario and key(scenario).removesuffix('.scenario') != key(self.context[0]):
            raise ValueError('Load this Blender scenario in the selected tool before syncing objects')
        self.catalog = None
        self.prefab_catalog = None
        self.future = None
        self.next_send = 0
        self.stopped = False
        self.selection = None
        self.status = ''

    def check(self):
        if self.stopped:
            raise ConnectionError('Object sync stopped')
        info = self.session.info()
        if info.state != 'connected' or info.connections != self.connections:
            raise ConnectionError('The connection changed; restart object sync')
        if self.session.process.model_context() != self.context:
            raise ValueError('The loaded map changed; restart object sync')

    def submit(self, transform):
        from . import prefab_transform
        transform.validate()
        self.check()
        session, selection = self.session, self.selection

        def operation(client, deadline):
            self.check()
            if selection != self.selection: return 'Selection changed'
            if isinstance(transform, prefab_transform.Transform):
                return prefab_transform.update(self, client, deadline, transform, selection)
            if self.catalog is None:
                self.catalog = placements(Path(session.project_path) / 'tags', self.context[0], session.protocol.game)
            entries = self.catalog.get(transform.name.casefold(), ())
            if not entries: return f'{transform.name}: no named placement in the loaded scenario'
            if len(entries) != 1:
                return f'{transform.name}: the scenario name is ambiguous'
            entry = entries[0]
            if key(entry.definition) != key(transform.definition):
                return f'{transform.name}: the in-game object tag differs from Blender'
            if entry.parent >= 0:
                return f'{transform.name}: sync its parent; attached placements use a relative transform'
            if transform.by_uid and session.protocol.game != 'reach':
                if sum(p.uid == entry.uid for rows in self.catalog.values() for p in rows) != 1:
                    raise ValueError('The scenario UID is ambiguous; select Object Name addressing')
            self.check()
            if selection != self.selection: return 'Selection changed'
            name = reach_model.quote(entry.name)
            if session.protocol.game == 'reach':
                from ..mantini import mantini_spatial_native as native
                reply = reach_model._request(client, deadline, f'(list_get {name} 0)')
                handle = reply.raw_value
                if handle is None or handle == 0xffffffff:
                    return f'{entry.name}: not currently present in game'
                self.check()
                if selection != self.selection: return 'Selection changed'
                native.move_object(session, client, deadline, handle, transform.position,
                                   basis(*transform.rotation))
                self.check()
                if selection != self.selection: return 'Selection changed'
                exists = f'(> (list_count {name}) 0)'
                expression = f'(begin (if {exists} (object_set_scale {name} {real(transform.scale)} 0)) {exists})'
            else:
                expression = orientation_command(session.protocol.game, replace(transform, name=entry.name), entry.uid)
            reply = reach_model._request(client, deadline, expression)
            self.check()
            if reply.type_id != 5 or not reply.value:
                return f'{entry.name}: not currently present in game'
            return f'Synced {entry.name}'

        catalog = self.prefab_catalog if isinstance(transform, prefab_transform.Transform) else self.catalog
        return session._submit_operation(operation, 15 if catalog is None else 5)

    def tick(self, transform, *, blocked=False, now=None):
        self.check()
        # Selection changes invalidate queued work before its worker starts.
        self.selection = (transform.name, key(transform.definition), getattr(transform, 'bsp', '')) if transform is not None else None
        if self.future is not None:
            if not self.future.done(): return
            self.status = self.future.result()
            self.future = None
        now = time.monotonic() if now is None else now
        if transform is None or blocked or now < self.next_send: return
        self.future = self.submit(transform)
        self.next_send = now + INTERVAL

    def close(self):
        self.stopped = True
        if self.future is not None: self.future.cancel()
