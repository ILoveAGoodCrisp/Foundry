"""Resolve placed BSP prefabs and apply their absolute transforms over HS."""
from dataclasses import dataclass
from pathlib import Path

from . import object_transform, reach_model
from .reach_remote_command import PROTOCOLS, encode_expression

GAMES = {'halo4', 'halo2a'}


@dataclass(frozen=True)
class Transform:
    name: str
    definition: str
    position: tuple
    rotation: tuple  # Unit quaternion, engine XYZW order (Blender uses WXYZ).
    scale: float
    bsp: str = ''

    def validate(self):
        if not self.name or not object_transform.key(self.definition).endswith('.prefab'):
            raise ValueError('Select a prefab marker with a .prefab tag')
        if len(self.position) != 3 or len(self.rotation) != 4:
            raise ValueError('A prefab needs XYZ position and a rotation quaternion')
        for value in (*self.position, *self.rotation, self.scale): object_transform.real(value)
        if abs(sum(v*v for v in self.rotation)-1) > .0001:
            raise ValueError('Prefab rotation must be a unit quaternion')
        if self.scale <= 0 or object_transform.real(self.scale) == '0':
            raise ValueError('Prefab sync requires a positive, uniform scale')


@dataclass(frozen=True)
class Placement:
    name: str
    definition: str
    bsp_path: str
    bsp_index: int
    prefab_index: int


class Catalog:
    def __init__(self, tags_root, scenario, game):
        from ..tags.backend import TagDocument, read_only_tags
        self.entries, self.files = {}, {}
        tags_root = Path(tags_root).resolve()

        def path(relative):
            full = (tags_root / str(relative).replace('\\', '/')).resolve()
            if not full.is_relative_to(tags_root):
                raise ValueError('Prefab references must be inside the project tags folder')
            self.files[full] = self.stamp(full)
            return full

        with read_only_tags(), TagDocument(path(str(scenario).removesuffix('.scenario')+'.scenario'),
                tags_root=tags_root, game=game, must_exist=True) as doc:
            root = doc.tag.root()
            self.zones = tuple(int(doc.value(row, 'bsp zone flags')) for row in doc.block(root, 'zone sets'))
            for bsp_index, row in enumerate(doc.block(root, 'structure bsps')):
                reference = doc.reference(row, 'structure bsp')
                if reference is None: continue
                bsp_path = reference.RelativePathWithExtension
                with TagDocument(path(bsp_path), tags_root=tags_root, game=game, must_exist=True) as bsp:
                    for prefab_index, row in enumerate(bsp.block(bsp.tag.root(), 'external references')):
                        definition, name = bsp.reference(row, 'prefab reference'), str(bsp.value(row, 'name'))
                        if not name or definition is None: continue
                        entry = Placement(name, definition.RelativePathWithExtension, bsp_path, bsp_index, prefab_index)
                        self.entries.setdefault(name.casefold(), []).append(entry)
        self.check()

    @staticmethod
    def stamp(path):
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size

    def check(self):
        if any(self.stamp(path) != stamp for path, stamp in self.files.items()):
            raise ValueError('Scenario or BSP tags changed; reload the map and restart prefab sync')

    def resolve(self, transform):
        entries = self.entries.get(transform.name.casefold(), ())
        if not entries: return None, f'{transform.name}: no prefab placement in this scenario'
        entries = [entry for entry in entries if object_transform.key(entry.definition) == object_transform.key(transform.definition)]
        if not entries: return None, f'{transform.name}: the prefab tag differs from Blender'
        if len(entries) > 1 and transform.bsp:
            hint = object_transform.key(transform.bsp)
            entries = [entry for entry in entries if hint in (object_transform.key(entry.bsp_path),
                       Path(object_transform.key(entry.bsp_path)).stem)]
        if len(entries) != 1:
            return None, f'{transform.name}: ambiguous prefab name; assign its BSP in Blender'
        return entries[0], ''

    def active(self, entry, zone):
        return type(zone) is int and 0 <= zone < len(self.zones) and bool(self.zones[zone] & (1 << entry.bsp_index))


def command(game, transform, entry, zone):
    if game not in GAMES: raise ValueError('Prefab transform sync requires Halo 4 or Halo 2AMP')
    transform.validate()
    if (any(type(value) is not int or value < 0 for value in (entry.bsp_index, entry.prefab_index, zone))
            or entry.bsp_index >= 32 or entry.prefab_index >= 65536 or zone >= 65536):
        raise ValueError('Invalid prefab placement or zone-set index')
    real = object_transform.real
    target = f'{entry.bsp_index} {entry.prefab_index}'
    ready = f'(and (= (current_zone_set) {zone}) (= (current_zone_set_fully_active) {zone}))'
    # Recheck on the game thread: a zone switch may occur after our read. All
    # three setters execute together without sleeps or other yielding commands.
    expression = (f'(begin (if {ready} (begin (prefab_set_scale {target} {real(transform.scale)}) '
        f'(prefab_set_rotation {target} {" ".join(map(real, transform.rotation))}) '
        f'(prefab_set_translation {target} {" ".join(map(real, transform.position))}))) {ready})')
    encode_expression(expression, PROTOCOLS[game])
    return expression


def update(stream, client, deadline, transform, selection):
    session = stream.session
    if session.protocol.game not in GAMES:
        return 'Prefab transform sync requires Halo 4 or Halo 2AMP'
    if stream.prefab_catalog is None:
        stream.prefab_catalog = Catalog(Path(session.project_path)/'tags', stream.context[0], session.protocol.game)
    catalog = stream.prefab_catalog
    catalog.check()
    entry, message = catalog.resolve(transform)
    if entry is None: return message
    zone = reach_model._request(client, deadline, '(current_zone_set_fully_active)')
    if zone.type_id != 8 or not catalog.active(entry, zone.value):
        return f'{entry.name}: its BSP is not active in the loaded zone set'
    stream.check()
    if selection != stream.selection: return 'Selection changed'
    reply = reach_model._request(client, deadline, command(session.protocol.game, transform, entry, zone.value))
    stream.check()
    if reply.type_id != 5 or not reply.value:
        return f'{entry.name}: waiting for its BSP to finish loading'
    return f'Synced prefab {entry.name}'
