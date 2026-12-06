"""Reach world settings, campaign scoring, multiplayer spawning and Forge."""
from dataclasses import dataclass, replace
import json
from math import isfinite
from pathlib import PureWindowsPath
import struct
from typing import NamedTuple

from . import scenario_campaign_scoring as scoring
from . import scenario_player_representations as representations
from . import scenario_world_references as world_references
from . import scenario_map_flags as map_flags
from . import scenario_forge as forge_tags, scenario_requisition_palette as requisition
from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_players import path as validate_tag_path
from .scenario_save_history import read_bytes


SPAWN_DATA = 'spawn data'
WORLD_FIELDS = ('local north', 'local sea level', 'altitude cap')
WORLD = struct.Struct('<3f')
IDENTIFIER_FIELDS = ('campaign id', 'map id', 'map name', 'sound permutation mission id')
DEFAULT_VEHICLE_SET = 'default vehicle set'
HEIGHT = 'game object reset height'
PLAYERS = (
    ('enemy forbid influence', 'Enemy Exclusion', 'ef'),
    ('enemy bias influence', 'Enemy Bias', 'eb'),
    ('ally bias influence', 'Ally Bias', 'ab'),
    ('selected ally bias influence', 'Selected Ally Bias', 'sab'),
    ('dead teammate influence', 'Dead Teammate', 'dt'),
)
FIELDS = ('full weight radius', 'fall-off radius', 'upper height', 'lower height', 'weight')
FALLOFF = 'falloff function'
FALLOFF_DATA = 'function/function/data'
MAX_CURVE_BYTES = 872  # Reach's k_max_function_size.


@dataclass(frozen=True)
class ObjectKind:
    extension: str
    group: str
    limit: int
    fields: tuple[str, ...]

    @property
    def block(self):
        return f'{self.extension} spawn influencers'

    @property
    def stride(self):
        return 16 + 4 * len(self.fields)


OBJECTS = (
    ObjectKind('weapon', 'weap', 32, ('full weight range', 'fall-off range', 'fall-off cone radius', 'weight')),
    ObjectKind('vehicle', 'vehi', 18, ('pill radius', 'lead time', 'minimum velocity', 'weight')),
    ObjectKind('projectile', 'proj', 32, ('lead time', 'collision cylinder radius', 'weight')),
    ObjectKind('equipment', 'eqip', 18, ('weight',)),
)
EMPTY_OBJECTS = ((),) * len(OBJECTS)


@dataclass(frozen=True)
class ObjectInfluence:
    path: str
    values: tuple[float, ...]


def tag_path(path, kind):
    return PureWindowsPath(validate_tag_path(path, kind.extension)).as_posix()


def validate_reference(root, path, kind):
    from blam_tags import TagFile
    path = tag_path(path, kind)
    data = TagFile.read_from_bytes(read_bytes(root / path))
    if data.group_tag != kind.group:
        raise ValueError(f'{path} contains a different tag type. Choose a .{kind.extension} tag.')
    return path


def falloff_curve(preset, multiplier=1.):
    if preset == 'DEFAULT':
        return None
    data = bytearray(32)
    if preset == 'LINEAR':
        data[1] = 4  # Clamped identity with descending output endpoints.
        struct.pack_into('<2f', data, 4, 1., 0.)
    elif preset == 'CONSTANT':
        if not 0. <= multiplier <= 1.:
            raise ValueError('Enter a falloff multiplier between zero and one.')
        data[0] = 1
        struct.pack_into('<f', data, 4, multiplier)
    else:
        raise ValueError('Unknown spawn falloff function.')
    return bytes(data)


def identify_curve(data):
    if data is None:
        return 'DEFAULT', 1.
    if data == falloff_curve('LINEAR'):
        return 'LINEAR', 1.
    if len(data) == 32 and data[0] == 1:
        multiplier, = struct.unpack_from('<f', data, 4)
        if 0. <= multiplier <= 1. and data == falloff_curve('CONSTANT', multiplier):
            return 'CONSTANT', multiplier
    return 'IMPORTED', 1.


@dataclass(frozen=True)
class Influence:
    values: tuple[float, float, float, float, float]
    curve: bytes | None = None


class World(NamedTuple):
    north: float
    sea_level: float
    altitude_cap: float


class MapIdentifiers(NamedTuple):
    campaign: int
    map_id: int
    name: str
    sound_mission: int


@dataclass(frozen=True)
class Settings:
    reset_height: float | None
    players: tuple[Influence | None, ...]
    objects: tuple[tuple[ObjectInfluence, ...], ...] | None = EMPTY_OBJECTS
    requisitions: tuple[requisition.Item, ...] | None = ()
    forge: forge_tags.Forge | None = forge_tags.Forge()
    world: World | None = None
    campaign_scoring: scoring.Scoring | None = None
    player_representations: representations.Settings | None = None
    identifiers: MapIdentifiers | None = None
    default_vehicle_set: str | None = None
    environment_tags: tuple[str | None, ...] | None = None
    required_resources: str | None = None
    map_flags: int | None = None


def live_settings(settings):
    flags = settings.map_flags
    return replace(settings, environment_tags=None, required_resources=None,
                   map_flags=None if flags is None else flags & map_flags.LIVE_MASK)


@dataclass(frozen=True)
class Edit:
    before: Settings
    after: Settings
    vehicle_catalogue: str | None = None
    environment_profiles: tuple[world_references.profiles.Edit, ...] = ()

    def live(self):
        """Use the subset of scenario settings that Sapien can apply in place."""
        catalogue = (self.vehicle_catalogue if self.after.environment_tags is None
                     else world_references.object_catalogue(self.after.environment_tags))
        return Edit(live_settings(self.before), live_settings(self.after), catalogue)


def encode(settings):
    return json.dumps((settings.reset_height, [None if row is None else (
        row.values, row.curve.hex() if row.curve is not None else None) for row in settings.players],
        None if settings.objects is None else [[(row.path, row.values) for row in group] for group in settings.objects],
        requisition.encode(settings.requisitions), forge_tags.encode(settings.forge), settings.world,
        settings.campaign_scoring.encode() if settings.campaign_scoring is not None else None,
        None,  # Reserved for compatibility with saved scenario settings drafts.
        settings.player_representations.encode() if settings.player_representations is not None else None,
        settings.identifiers, settings.default_vehicle_set, settings.environment_tags, settings.required_resources,
        settings.map_flags),
        separators=(',', ':'))


def decode(text):
    height, players, *extra = json.loads(text)
    objects = extra[0] if extra else None
    return Settings(height, tuple(None if row is None else Influence(tuple(row[0]),
        bytes.fromhex(row[1]) if row[1] is not None else None) for row in players),
        None if objects is None else tuple(tuple(ObjectInfluence(path, tuple(values))
                                                  for path, values in group) for group in objects),
        requisition.decode(extra[1]) if len(extra) > 1 else None,
        forge_tags.decode(extra[2]) if len(extra) > 2 else None,
        World(*extra[3]) if len(extra) > 3 and extra[3] is not None else None,
        scoring.Scoring.decode(extra[4]) if len(extra) > 4 and extra[4] is not None else None,
        representations.Settings.decode(extra[6]) if len(extra) > 6 and extra[6] is not None else None,
        MapIdentifiers(*extra[7]) if len(extra) > 7 and extra[7] is not None else None,
        extra[8] if len(extra) > 8 else None,
        tuple(extra[9]) if len(extra) > 9 and extra[9] is not None else None,
        extra[10] if len(extra) > 10 else None,
        extra[11] if len(extra) > 11 else None)


def read(document):
    root = document.tag.root()
    spawn = single(root.field(SPAWN_DATA).as_block())
    vehicle_set = root.field(DEFAULT_VEHICLE_SET)
    return Settings(None if spawn is None else document.value(spawn, HEIGHT),
                    tuple(influence(single(root.field(name).as_block()), 'override ') for name, _, _ in PLAYERS),
                    tuple(object_rows(document, root, kind, kind.block) for kind in OBJECTS),
                    requisition.read(document), forge_tags.read(document),
                    World(*(document.value(root, name) for name in WORLD_FIELDS)), scoring.read(root),
                    representations.read(document),
                    MapIdentifiers(*(document.value(root, name) for name in IDENTIFIER_FIELDS)),
                    vehicle_set.value if vehicle_set is not None and vehicle_set.type_name == 'string id' else None,
                    world_references.read(document), world_references.read_reference(document, 'required resources'),
                    map_flags.read(root))


def object_rows(document, root, kind, field):
    rows = root.field(field).as_block()
    result = []
    for row in rows:
        ref = document.reference(row, kind.extension)
        path = ref.RelativePathWithExtension.replace('\\', '/').casefold() if ref else ''
        result.append(ObjectInfluence(path, tuple(document.value(row, name) for name in kind.fields)))
    return tuple(result)


def single(block):
    if len(block) > 1:
        raise ValueError('Reach spawn settings use at most one row per player influence.')
    return block[0] if len(block) else None


def influence(row, prefix):
    if row is None:
        return None
    curve = single(row.field(prefix + FALLOFF).as_block())
    return Influence(tuple(row.field(prefix + field).value for field in FIELDS),
                     curve.field_path(FALLOFF_DATA).value if curve is not None else None)


def catalog(path, root):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        return read(doc)


def default_influences(document):
    globals_path = document.tags_root / 'globals/globals.globals'
    globals_tag = document.api.TagFile.read_from_bytes(read_bytes(globals_path))
    reference = document.reference(globals_tag.root(), 'multiplayer globals')
    if reference is None:
        raise ValueError('The project globals have no multiplayer globals reference.')
    path = document.tags_root / reference.RelativePathWithExtension.replace('\\', '/')
    tag = document.api.TagFile.read_from_bytes(read_bytes(path))
    runtime = single(tag.root().field('runtime').as_block())
    constants = single(runtime.field('multiplayer constants').as_block()) if runtime is not None else None
    if constants is None:
        raise ValueError('The multiplayer globals tag has no spawn defaults.')
    return Settings(None, tuple(influence(constants, prefix + ' ') for _, _, prefix in PLAYERS),
                    tuple(object_rows(document, constants, kind, f'{kind.extension} influencers') for kind in OBJECTS))


def vehicle_set_names(document, path=''):
    """Use the scenario catalogue or inherited project catalogue for suggestions."""
    try:
        return world_references.multiplayer.vehicle_names(document, path)
    except (OSError, ValueError, RuntimeError, document.api.BlamTagsError):
        return ()


def scalar(value):
    try:
        rounded, = struct.unpack('<f', struct.pack('<f', value))
    except (OverflowError, struct.error) as exc:
        raise ValueError('Enter a finite Reach spawn setting.') from exc
    if not isfinite(rounded):
        raise ValueError('Enter a finite Reach spawn setting.')
    return rounded


def validate(edit):
    if len(edit.after.players) != len(PLAYERS) or len(edit.before.players) != len(PLAYERS):
        raise ValueError('Unexpected Reach player influence layout.')
    players = []
    for row, old, (_, label, _) in zip(edit.after.players, edit.before.players, PLAYERS):
        if row is None or row == old:
            players.append(row)
            continue
        if len(row.values) != len(FIELDS):
            raise ValueError(f'{label} has an incomplete player influence.')
        values = tuple(map(scalar, row.values))
        if values[0] < 0 or values[1] < values[0]:
            raise ValueError(f'{label} needs a fall-off radius at least as large as its full-weight radius.')
        if row.curve is not None and len(row.curve) > MAX_CURVE_BYTES:
            raise ValueError(f'{label} has an oversized falloff function.')
        players.append(Influence(values, row.curve))
    height = edit.after.reset_height
    before, after = edit.before.objects, edit.after.objects
    if after is not None:
        if before is None or len(before) != len(OBJECTS) or len(after) != len(OBJECTS):
            raise ValueError('Reload the workspace to edit Reach object spawn influence rows.')
        groups = []
        for kind, old, desired in zip(OBJECTS, before, after):
            if len(desired) > kind.limit:
                raise ValueError(f'Reach supports up to {kind.limit} {kind.extension} spawn influence overrides.')
            existing = {row.path for row in old}
            rows = []
            for row in desired:
                if len(row.values) != len(kind.fields):
                    raise ValueError(f'Incomplete {kind.extension} spawn influence.')
                path = row.path if row.path in existing else tag_path(row.path, kind)
                rows.append(ObjectInfluence(path, tuple(map(scalar, row.values))))
            groups.append(tuple(rows))
        after = tuple(groups)
    items = edit.after.requisitions
    if items is not None:
        if edit.before.requisitions is None:
            raise ValueError('Reload the workspace to edit the playtest requisition palette.')
        items = requisition.validate(edit.before.requisitions, items)
    catalog = edit.after.forge
    if catalog is not None:
        if edit.before.forge is None:
            raise ValueError('Reload the workspace to edit the Forge catalogue.')
        catalog = forge_tags.validate(edit.before.forge, catalog)
    world = edit.after.world
    if world is not None and world != edit.before.world:
        if edit.before.world is None:
            raise ValueError('Reload the workspace to edit world settings.')
        try:
            world = World(*WORLD.unpack(WORLD.pack(*world)))
        except (OverflowError, struct.error) as exc:
            raise ValueError('Enter finite world settings.') from exc
        if not all(map(isfinite, world)):
            raise ValueError('Enter finite world settings.')
    campaign = edit.after.campaign_scoring
    if campaign is not None and campaign != edit.before.campaign_scoring:
        if edit.before.campaign_scoring is None:
            raise ValueError('Reload the workspace to edit campaign scoring.')
        campaign = scoring.validate(campaign)
    player_representations = edit.after.player_representations
    if player_representations is not None and player_representations != edit.before.player_representations:
        if edit.before.player_representations is None:
            raise ValueError('Reload the workspace to edit player representations.')
        player_representations = representations.validate(player_representations)
    identifiers = edit.after.identifiers
    if identifiers is not None and identifiers != edit.before.identifiers:
        if edit.before.identifiers is None:
            raise ValueError('Reload the scenario to edit its map identifiers.')
        for label, number, bits in (('Campaign ID', identifiers.campaign, 32), ('Map ID', identifiers.map_id, 32),
                                    ('Sound Permutation Mission ID', identifiers.sound_mission, 16)):
            if type(number) is not int or not -(1 << (bits - 1)) <= number < (1 << (bits - 1)):
                raise ValueError(f'{label} must be a signed {bits}-bit integer.')
        if identifiers.name != edit.before.identifiers.name and (not isinstance(identifiers.name, str)
                or len(identifiers.name) > 127 or any(not ' ' <= c <= '~' for c in identifiers.name)):
            raise ValueError('Map Name accepts up to 127 printable ASCII characters.')
    vehicle_set = edit.after.default_vehicle_set
    if vehicle_set is not None and vehicle_set != edit.before.default_vehicle_set:
        if edit.before.default_vehicle_set is None:
            raise ValueError('Reload the scenario to edit its default vehicle set.')
        if not isinstance(vehicle_set, str) or len(vehicle_set) > 127 or any(not ' ' <= c <= '~' for c in vehicle_set):
            raise ValueError('Default Vehicle Set accepts up to 127 printable ASCII characters.')
    environment = edit.after.environment_tags
    if environment is not None and environment != edit.before.environment_tags:
        if edit.before.environment_tags is None:
            raise ValueError('Reload World Settings before editing the environment tags.')
        environment = world_references.normalized(environment, edit.before.environment_tags)
    required = edit.after.required_resources
    if required != edit.before.required_resources:
        if required is None or edit.before.required_resources is None:
            raise ValueError('Reload World Settings before editing Required Resources.')
        required = world_references.reference_path(required, {'.scenario_required_resource': 'sdzg'})
    flags = map_flags.validate(edit.before.map_flags, edit.after.map_flags)
    return Settings(scalar(height) if height is not None else None, tuple(players), after, items, catalog, world,
                    campaign, player_representations, identifiers, vehicle_set, environment, required, flags)


def stage_objects(document, before, after):
    root = document.tag.root()
    for kind, previous, desired in zip(OBJECTS, before, after):
        if previous == desired:
            continue
        previous_paths = {row.path for row in previous}
        for path in {row.path for row in desired} - previous_paths:
            validate_reference(document.tags_root, path, kind)
        block = root.field(kind.block).as_block()
        block.clear()
        group = document.api.parse_group_tag(kind.group)
        for entry in desired:
            row = block[block.add()]
            if entry.path:
                row.field(kind.extension).set((group, str(PureWindowsPath(entry.path).with_suffix(''))))
            for field, value in zip(kind.fields, entry.values):
                row.field(field).set(value)


def stage(document, edit):
    if edit is None:
        return None
    current = read(document)
    if edit.before.objects is None:
        current = replace(current, objects=None)
    if edit.before.requisitions is None:
        current = replace(current, requisitions=None)
    if edit.before.forge is None:
        current = replace(current, forge=None)
    if edit.before.world is None:
        current = replace(current, world=None)
    if edit.before.campaign_scoring is None:
        current = replace(current, campaign_scoring=None)
    if edit.before.player_representations is None:
        current = replace(current, player_representations=None)
    if edit.before.identifiers is None:
        current = replace(current, identifiers=None)
    if edit.before.default_vehicle_set is None:
        current = replace(current, default_vehicle_set=None)
    if edit.before.required_resources is None:
        current = replace(current, required_resources=None)
    if edit.before.map_flags is None:
        current = replace(current, map_flags=None)
    known_environment = edit.before.environment_tags
    current = replace(current, environment_tags=current.environment_tags[:len(known_environment)]
                      if known_environment is not None else None)
    if current != edit.before:
        raise ValueError('Saved scenario settings changed. Reload the scenario before saving these settings.')
    desired = validate(edit)
    if desired == edit.before:
        return None
    if desired.required_resources != edit.before.required_resources:
        field = world_references.REQUIRED_RESOURCES
        world_references.check_tag(document, desired.required_resources, field)
        world_references.assign(document, field, desired.required_resources)
    root = document.tag.root()
    if desired.reset_height != edit.before.reset_height:
        block = root.field(SPAWN_DATA).as_block()
        if desired.reset_height is None:
            block.clear()
        else:
            row = block[0] if len(block) else block[block.add()]
            row.field(HEIGHT).set(desired.reset_height)
    for (name, _, _), old, entry in zip(PLAYERS, edit.before.players, desired.players):
        if old == entry:
            continue
        block = root.field(name).as_block()
        if entry is None:
            block.clear()
            continue
        row = block[0] if len(block) else block[block.add()]
        for field, value in zip(FIELDS, entry.values):
            row.field('override ' + field).set(value)
        if old is None or entry.curve != old.curve:
            curves = row.field('override ' + FALLOFF).as_block()
            if entry.curve is None:
                curves.clear()
            else:
                curve = curves[0] if len(curves) else curves[curves.add()]
                curve.field_path(FALLOFF_DATA).set(entry.curve)
    if desired.objects is not None:
        stage_objects(document, edit.before.objects, desired.objects)
    if desired.requisitions is not None:
        requisition.stage(document, edit.before.requisitions, desired.requisitions)
    if desired.forge is not None:
        forge_tags.stage(document, edit.before.forge, desired.forge)
    if desired.world is not None and desired.world != edit.before.world:
        for name, before, after in zip(WORLD_FIELDS, edit.before.world, desired.world):
            if before != after:
                root.field(name).set(after)
    scoring.stage(root, edit.before.campaign_scoring, desired.campaign_scoring)
    representations.stage(document, edit.before.player_representations, desired.player_representations)
    map_flags.stage(root, edit.before.map_flags, desired.map_flags)
    if desired.identifiers is not None and desired.identifiers != edit.before.identifiers:
        for field, old, new in zip(IDENTIFIER_FIELDS, edit.before.identifiers, desired.identifiers):
            if old != new:
                root.field(field).set(new)
    if desired.default_vehicle_set is not None and desired.default_vehicle_set != edit.before.default_vehicle_set:
        root.field(DEFAULT_VEHICLE_SET).set(desired.default_vehicle_set)
    profiles = world_references.stage(document, edit.before.environment_tags, desired.environment_tags, edit.environment_profiles)
    if profiles:
        document._scenario_environment_updates = profiles
    result = read(document)
    return replace(result, objects=None if desired.objects is None else result.objects,
                   requisitions=None if desired.requisitions is None else result.requisitions,
                   forge=None if desired.forge is None else result.forge,
                   world=None if desired.world is None else result.world,
                   campaign_scoring=None if desired.campaign_scoring is None else result.campaign_scoring,
                   player_representations=(None if desired.player_representations is None else result.player_representations),
                   identifiers=None if desired.identifiers is None else result.identifiers,
                   default_vehicle_set=None if desired.default_vehicle_set is None else result.default_vehicle_set,
                   required_resources=None if desired.required_resources is None else result.required_resources,
                   map_flags=None if desired.map_flags is None else result.map_flags,
                   environment_tags=result.environment_tags[:len(desired.environment_tags)]
                   if desired.environment_tags is not None else None)
