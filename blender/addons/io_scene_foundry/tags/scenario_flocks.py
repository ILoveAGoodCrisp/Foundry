"""Reach flock authoring, preserving scenario references and native source bindings."""
from dataclasses import asdict, dataclass, field, replace
from itertools import zip_longest
from hashlib import sha256
from math import isfinite
from pathlib import Path, PureWindowsPath
import json
import re

from .scenario_ai import block, value
from .scenario_navigation import set_position
from .scenario_resources import _fingerprint
from .scenario_players import path as validate_tag_path


PALETTES = (
    ('flock palette', 'reference', 'flck', 'flock', 50),
    ('creature palette', 'name', 'crea', 'creature', 256),
    ('big battle creature palette', 'reference', 'bbcr', 'big_battle_creature', 256),
)
FLAGS = ('not initially created', 'hard boundaries on volume', 'flock initially stopped',
         'flock initially perched', 'one creature per source', 'scared by AI',
         'creatures respect kill volumes', 'big battle squad')
DESTINATIONS = ('sink', 'front', 'circle')
SCALARS = {'definition': 'flock definition', 'bsp': 'bsp', 'volume': 'bounding volume',
           'margin': 'ecology margin', 'source_fade': 'source scale to 0 radius',
           'destination_fade': 'sink scale to 0 radius', 'destroy_duration': 'flock destroy duration',
           'creature': 'boid creature', 'big_creature': 'big battle creature',
           'enemy_distance': 'enemy flock max target distance'}
RANGES = {'production': 'production frequency bounds', 'scale': 'scale', 'count': 'boid count'}
FLOCK_ARGUMENTS = {f'flock_{command}': {1: (0,)} for command in ('start', 'stop', 'create', 'delete', 'destroy', 'unperch')}
FLOCK_ARGUMENTS.update({f'flock_{command}': {2: (0,)} for command in ('definition_set', 'set_targeting_group')})
FLOCK_ARGUMENTS.update({f'flock_destination_{command}': {3: (0,)} for command in ('set_enabled', 'set_position', 'copy_position')})
DESTINATION_ARGUMENTS = {'flock_destination_set_enabled': {3: (1,)}, 'flock_destination_set_position': {3: (1,)},
                         'flock_destination_copy_position': {3: (1, 2)}}
NAME = re.compile(r'[a-zA-Z_][a-zA-Z_0-9]{0,126}\Z')


@dataclass(frozen=True)
class Marker:
    uid: str
    name: str
    position: tuple
    radius: float = 1.
    facing: tuple = (0., 0.)
    ground: bool = False
    weight: float = 1.
    kind: str = 'sink'
    penetration: float = 0.
    volume: int = -1
    binding: tuple = (-1, -1)
    volume_key: str = ''


@dataclass(frozen=True)
class Flock:
    uid: str
    name: str
    definition: int = -1
    bsp: int = -1
    volume: int = -1
    flags: tuple = ('not initially created',)
    margin: float = 0.
    sources: tuple = ()
    destinations: tuple = ()
    production: tuple = (1., 2.)
    scale: tuple = (1., 1.)
    source_fade: float = 0.
    destination_fade: float = 0.
    destroy_duration: float = 0.
    creature: int = -1
    big_creature: int = -1
    count: tuple = (1, 3)
    enemy: str = ''
    enemy_distance: float = 0.
    volume_key: str = ''


@dataclass(frozen=True)
class Catalog:
    revision: str
    rows: tuple
    palettes: tuple
    bsps: tuple
    volumes: tuple
    trigger_stamp: str = field(default='', compare=False)


@dataclass(frozen=True)
class Edit:
    before: Catalog
    after: Catalog


@dataclass(frozen=True)
class Saved:
    catalog: Catalog
    count: int


def trigger_references(catalog):
    bounds = {(row.uid, None, row.volume_key or row.volume) for row in catalog.rows if row.volume_key or row.volume >= 0}
    destinations = {(row.uid, point.uid, point.volume_key or point.volume) for row in catalog.rows
                    for point in row.destinations if point.volume_key or point.volume >= 0}
    return bounds | destinations


def resolve_volume_links(catalog, trigger_indices):
    """Use the trigger editor's final saved indices for explicit links."""
    def resolved(row):
        if not row.volume_key:
            return row
        if row.volume_key not in trigger_indices:
            raise ValueError(f'{row.name}: restore the linked trigger volume or choose another before saving.')
        return replace(row, volume=trigger_indices[row.volume_key], volume_key='')
    return replace(catalog, rows=tuple(replace(resolved(row), destinations=tuple(map(resolved, row.destinations)))
                                       for row in catalog.rows))


def finish_volume_links(doc, draft, trigger_indices):
    if not any(isinstance(key, str) for _, _, key in trigger_references(draft)):
        return
    effective = resolve_volume_links(draft, trigger_indices)
    rows = block(doc.tag.root(), 'flocks')
    for row, authored, resolved in zip(rows, draft.rows, effective.rows):
        if authored.volume_key:
            row.field('bounding volume').set(resolved.volume)
        for marker, prior, point in zip(block(row, 'destinations'), authored.destinations, resolved.destinations):
            if prior.volume_key:
                marker.field('destination volume').set(point.volume)


def encode(model):
    return json.dumps(asdict(model))


def decode(data):
    model = json.loads(data)
    rows = []
    for row in model['rows']:
        for key in ('sources', 'destinations'):
            row[key] = tuple(Marker(**{**p, 'position': tuple(p['position']), 'facing': tuple(p['facing']),
                                        'binding': tuple(p['binding'])}) for p in row[key])
        for key in (*RANGES, 'flags'):
            row[key] = tuple(row[key])
        rows.append(Flock(**row))
    return Catalog(model['revision'], tuple(rows), tuple(map(tuple, model['palettes'])),
                   tuple(model['bsps']), tuple(model['volumes']), model.get('trigger_stamp', ''))


def read_markers(row, name, prior, uid):
    result = []
    for index, child in enumerate(block(row, name)):
        identity = prior[index].uid if index < len(prior) else f'{uid}:{name}:{index}'
        args = identity, value(child, 'name'), tuple(value(child, 'position').to_array()), value(child, 'radius')
        if name == 'sources':
            angles = value(child, 'starting yaw, pitch')
            result.append(Marker(*args, facing=(angles.yaw, angles.pitch),
                                 ground=child.field('source flags').get_flag('ground source'), weight=value(child, 'weight'),
                                 binding=(value(child, 'bsp_index'), value(child, 'cluster index'))))
        else:
            result.append(Marker(*args, kind=value(child, 'type'), volume=value(child, 'destination volume'),
                                 penetration=value(child, 'max destination volume penetration')))
    return tuple(result)


def catalog(doc, identities=None):
    root = doc.tag.root()
    rows = block(root, 'flocks')
    prior = identities.rows if identities else ()
    uids = tuple(prior[i].uid if i < len(prior) else f'flock:{i}' for i in range(len(rows)))
    result = []
    for i, row in enumerate(rows):
        identity = uids[i]
        enemy = value(row, 'enemy flock')
        args = {key: value(row, field) for key, field in SCALARS.items()}
        for key, field in RANGES.items():
            bounds = value(row, field)
            args[key] = bounds.lower, bounds.upper
        for family in ('sources', 'destinations'):
            args[family] = read_markers(row, family, getattr(prior[i], family) if i < len(prior) else (), identity)
        result.append(Flock(identity, value(row, 'flock name'), flags=tuple(flag for flag in FLAGS if row.field('flags').get_flag(flag)),
                            enemy=uids[enemy] if 0 <= enemy < len(uids) else '' if enemy == -1 else f'#index:{enemy}', **args))
    palettes = tuple(tuple(ref.RelativePathWithExtension.replace('\\', '/') if (ref := doc.reference(row, field)) else ''
                           for row in block(root, table)) for table, field, _, _, _ in PALETTES)
    bsps = tuple(ref.RelativePathWithExtension if (ref := doc.reference(row, 'structure bsp')) else ''
                 for row in block(root, 'structure bsps'))
    volumes = tuple(value(row, 'name') for row in block(root, 'trigger volumes'))
    fields = ('flocks', *(table[0] for table in PALETTES), 'trigger volumes', 'structure bsps')
    fingerprints = tuple(_fingerprint(root.field(name)) for name in fields)
    revision = sha256(b''.join(fingerprints)).hexdigest()
    return Catalog(revision, tuple(result), palettes, bsps, volumes, fingerprints[-2].hex())


def read(path, root):
    from .backend import read_only_tags
    from .scenario import ScenarioDocument
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        return catalog(doc)


def indices(items):
    result = {row.uid: i for i, row in enumerate(items)}
    if len(result) != len(items) or '' in result:
        raise ValueError('Flock and marker identities must be unique.')
    return result


def tag_path(path, extension):
    return PureWindowsPath(validate_tag_path(path, extension)).as_posix()


def validate_fields(row, previous, *, label):
    if row.name != getattr(previous, 'name', None) and not NAME.fullmatch(row.name):
        raise ValueError(f'{label} needs a name made from letters, digits and underscores.')


def palette_changes(before, after):
    return tuple((i, path) for i, (old, new) in enumerate(zip(before.palettes, after.palettes))
                 for j, path in enumerate(new) if j >= len(old) or old[j] != path)


def validate(edit, actual, root):
    before, after = edit.before, edit.after
    if before != actual:
        raise ValueError('Flocks or their scenario references changed on disk. Reload Halo Set Dressing.')
    if len(after.rows) > 50:
        raise ValueError('Reach scenarios support at most 50 flocks.')
    if len(after.palettes) != len(PALETTES):
        raise ValueError('Invalid flock palettes.')
    roster = indices(after.rows)
    old = {row.uid: row for row in before.rows}
    for desired, (_, _, _, extension, limit) in zip(after.palettes, PALETTES):
        if len(desired) > limit:
            raise ValueError(f'The {extension} palette holds at most {limit} entries.')
    for family, path in palette_changes(before, after):
        extension = PALETTES[family][3]
        path = tag_path(path, extension)
        matches = sum(entry.casefold() == path.casefold() for entry in after.palettes[family])
        if matches != 1 or not (Path(root)/path).is_file():
            raise ValueError(f'Choose an existing {extension} tag that appears once in this palette.')
    names = [row.name.casefold() for row in after.rows]
    for row in after.rows:
        previous = old.get(row.uid)
        for field, entries, original in zip(('definition', 'creature', 'big_creature'), after.palettes, before.palettes):
            slot = getattr(row, field)
            if len(entries) <= slot < len(original):
                raise ValueError(f'{row.name}: clear or update its {field.replace("_", " ")} before removing that palette slot.')
        if row == previous:
            if row.enemy in old and row.enemy not in roster:
                raise ValueError(f'{row.name}: clear its enemy flock before deleting it.')
            continue
        validate_fields(row, previous, label='A flock')
        if row.name and names.count(row.name.casefold()) > 1 and (not previous or row.name != previous.name):
            raise ValueError('Use unique flock names.')
        for index, choices in ((row.definition, after.palettes[0]), (row.bsp, actual.bsps), (row.volume, actual.volumes),
                               (row.creature, after.palettes[1]), (row.big_creature, after.palettes[2])):
            if type(index) is not int or not -1 <= index < len(choices):
                raise ValueError(f'{row.name}: choose a valid palette entry, BSP or bounding volume.')
        if row.volume_key and row.volume != -1:
            raise ValueError(f'{row.name}: choose one bounding volume.')
        for field, choices, (_, _, _, extension, _) in zip(('definition', 'creature', 'big_creature'), after.palettes, PALETTES):
            slot = getattr(row, field)
            if slot >= 0 and slot != getattr(previous, field, None):
                path = tag_path(choices[slot], extension)
                if not (Path(root)/path).is_file():
                    raise ValueError(f'{row.name}: the selected {extension} tag is missing.')
        if row.enemy and (row.enemy == row.uid or row.enemy not in roster) and row.enemy != getattr(previous, 'enemy', None):
            raise ValueError(f'{row.name}: choose a different existing flock as its enemy.')
        if set(row.flags)-set(FLAGS):
            raise ValueError('Unknown flock flags.')
        numbers = (row.margin, row.source_fade, row.destination_fade, row.destroy_duration, row.enemy_distance)
        if any(not isfinite(v) or not 0 <= v < 1e8 for v in numbers):
            raise ValueError('Use finite nonnegative flock distances and durations.')
        for bounds in (row.production, row.scale, row.count):
            if len(bounds) != 2 or not 0 <= bounds[0] <= bounds[1] < 1e8:
                raise ValueError('Flock bounds need a minimum followed by a maximum.')
        if any(type(n) is not int or n > 32767 for n in row.count):
            raise ValueError('Flock population must fit signed 16-bit bounds.')
        for family in ('sources', 'destinations'):
            children = getattr(row, family)
            prior = {p.uid: p for p in getattr(previous, family, ())}
            if len(children) > 10:
                raise ValueError(f'{row.name}: use up to ten {family} per flock.')
            indices(children)
            names_in_block = [p.name.casefold() for p in children]
            for child in children:
                old_child = prior.get(child.uid)
                if child == old_child:
                    continue
                validate_fields(child, old_child, label='A flock marker')
                if child.name and names_in_block.count(child.name.casefold()) > 1 and child.name != getattr(old_child, 'name', None):
                    raise ValueError(f'{row.name}: use unique {family} names in this flock.')
                if (len(child.position) != 3 or len(child.facing) != 2
                        or any(not isfinite(n) or abs(n) >= 1e8 for n in (*child.position, *child.facing))
                        or any(not isfinite(n) or not 0 <= n < 1e8 for n in (child.radius, child.weight, child.penetration))):
                    raise ValueError(f'{row.name}: invalid flock marker transform, radius or weight.')
                if child.kind not in DESTINATIONS or not -1 <= child.volume < len(actual.volumes):
                    raise ValueError(f'{row.name}: choose a valid destination kind and trigger volume.')
                if child.volume_key and (family != 'destinations' or child.volume != -1):
                    raise ValueError(f'{row.name}: choose one trigger volume per destination.')


def removed_names(edit):
    after = {row.uid: row for row in edit.after.rows}
    removed_flocks, removed_destinations = set(), set()
    for row in edit.before.rows:
        newer = after.get(row.uid)
        if row.name and (not newer or newer.name != row.name):
            removed_flocks.add(row.name.casefold())
        targets = {p.uid: p.name for p in newer.destinations} if newer else {}
        removed_destinations.update(p.name.casefold() for p in row.destinations if p.name and targets.get(p.uid) != p.name)
    return removed_flocks, removed_destinations


def guard_names(doc, edit):
    from . import scenario_script_point_sources as sources
    removed_flocks, removed_destinations = removed_names(edit)
    if not (removed_flocks or removed_destinations):
        return
    strings = value(doc.tag.root(), 'script string data')
    removed = removed_flocks | removed_destinations
    for row in block(doc.tag.root(), 'hs syntax datums'):
        at = value(row, 'source_offset')
        flags = value(row, 'flags')
        if value(row, 'type') == 11 and flags & 1 and not flags & 20 and 0 <= at < len(strings):
            text = strings[at:].split(b'\0', 1)[0].decode('ascii', errors='replace').strip('"').casefold()
            if text in removed:
                raise ValueError(f'A compiled script still uses {text}. Update and compile its references before editing this name.')
    for names, positions in ((removed_flocks, FLOCK_ARGUMENTS), (removed_destinations, DESTINATION_ARGUMENTS)):
        sources.stage_renames(doc, dict.fromkeys(names), reference_type='flock_name', positions=positions)


def patch_markers(target, original, desired, family, *, bsp_changed, bindings):
    rows = block(target, family)
    snapshots = {p.uid: (p, rows.snapshot(i)) for i, p in enumerate(original)}
    rows.clear()
    for point in desired:
        old, raw = snapshots.get(point.uid, (None, None))
        row = rows[rows.paste(len(rows), raw) if raw is not None else rows.add()]
        if point == old and not bsp_changed:
            continue
        row.field('name').set(point.name)
        row.field('radius').set(point.radius)
        set_position(row, 'position', point.position)
        if family == 'sources':
            row.field('source flags').set_flag('ground source', point.ground)
            set_position(row, 'starting yaw, pitch', point.facing)
            row.field('weight').set(point.weight)
            if old is None or old.position != point.position or bsp_changed:
                bsp, cluster = bindings.get(point.uid, (-1, -1))
                row.field('bsp_index').set(bsp)
                row.field('cluster index').set(cluster)
        else:
            row.field('type').set(point.kind)
            row.field('destination volume').set(point.volume)
            row.field('max destination volume penetration').set(point.penetration)


def stage_palette(doc, definition, old, new, retain_creatures):
    table, field, group, extension, limit = definition
    if new == old:
        return
    root = doc.tag.root()
    paths = list(new)
    if table == 'creature palette':
        # The replacement applies to flocks. Placements and designer zones
        # keep their existing tag in the shared palette.
        by_path = {path.casefold(): i for i, path in enumerate(paths)}
        def keep(path):
            key = path.casefold()
            if key not in by_path:
                if len(paths) >= limit:
                    raise ValueError('The creature palette is full and another scenario reference uses this tag.')
                by_path[key] = len(paths)
                paths.append(path)
            return by_path[key]
        selectors = [row.field('type') for row in block(root, 'creatures')]
        selectors.extend(row.field('palette index') for zone in block(root, 'designer zones')
                         for row in block(zone, 'creature'))
        for field_index in selectors:
            index = field_index.value
            if index == -1:
                continue
            if not 0 <= index < len(old):
                raise ValueError('An existing creature reference has an invalid palette index.')
            path = old[index]
            if index < len(paths) and paths[index] == path:
                continue
            field_index.set(keep(path))
        for path in old:
            if path.casefold() in retain_creatures:
                keep(path)
    rows = block(root, table)
    originals = [rows.snapshot(i) for i in range(len(rows))]
    by_path = {path.casefold(): index for index, path in enumerate(old)}
    rows.clear()
    for i, path in enumerate(paths):
        prior = i if i < len(old) and old[i] == path else by_path.get(path.casefold())
        if prior is not None:
            rows.paste(i, originals[prior])
        else:
            ref = PureWindowsPath(tag_path(path, extension)).with_suffix('')
            rows[rows.add()].field(field).set((doc.api.parse_group_tag(group), str(ref)))


def stage(doc, edit, bindings=None, *, retain_creatures=(), trigger_keys=()):
    if edit is None:
        return None
    actual = catalog(doc, edit.before)
    validate(edit, actual, doc.tags_root)
    before, after = edit.before, edit.after
    if any(isinstance(key, str) and key not in trigger_keys for _, _, key in trigger_references(after)):
        raise ValueError('Restore the linked flock trigger volume or choose another before saving.')
    current = {row.uid: row for row in before.rows}
    changed = sum(current.get(row.uid) != row for row in after.rows) + len(current.keys()-indices(after.rows).keys())
    count = changed + sum(a != b for old, new in zip(before.palettes, after.palettes) for a, b in zip_longest(old, new))
    if not count and before.rows == after.rows:
        return Saved(actual, 0)
    guard_names(doc, edit)
    root = doc.tag.root()
    for definition, old, new in zip(PALETTES, before.palettes, after.palettes):
        stage_palette(doc, definition, old, new, retain_creatures)
    rows = block(root, 'flocks')
    snapshot = {row.uid: rows.snapshot(i) for i, row in enumerate(before.rows)}
    roster = indices(after.rows)
    rows.clear()
    for flock in after.rows:
        raw = snapshot.get(flock.uid)
        previous = current.get(flock.uid)
        row = rows[rows.paste(len(rows), raw) if raw is not None else rows.add()]
        if flock != previous:
            row.field('flock name').set(flock.name)
            for key, field in SCALARS.items():
                row.field(field).set(getattr(flock, key))
            for key, field in RANGES.items():
                set_position(row, field, getattr(flock, key))
            for flag in FLAGS:
                row.field('flags').set_flag(flag, flag in flock.flags)
            for family in ('sources', 'destinations'):
                children = getattr(flock, family)
                old = getattr(previous, family, ())
                bsp_changed = family == 'sources' and previous is not None and flock.bsp != previous.bsp
                if children != old or bsp_changed:
                    patch_markers(row, old, children, family, bsp_changed=bsp_changed, bindings=bindings or {})
        if not flock.enemy.startswith('#index:'):
            row.field('enemy flock').set(roster.get(flock.enemy, -1))
    return Saved(catalog(doc, after), max(1, count))
