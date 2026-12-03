"""Reach player starts and named starting profiles, with stable draft identities."""
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
from pathlib import Path, PureWindowsPath
import re
import struct

from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_ai import block, value
from .scenario_resources import _fingerprint
from .scenario_navigation import f32, vector, set_position
from .scenario_mission import remap
from .scenario_markers import editor_folder_table, folder_chain
from . import scenario_script_point_sources as sources

STARTS = 'player starting locations'
PROFILES = 'player starting profile'
TYPE = 25
POSITIONS = {'unit_add_equipment': {4: (1,)}, 'player_set_profile': {1: (0,), 2: (0,)}}
SCALARS = {'health': 'starting health damage', 'shield': 'starting shield damage',
           'primary_loaded': 'primaryrounds loaded', 'primary_total': 'primaryrounds total',
           'secondary_loaded': 'secondaryrounds loaded', 'secondary_total': 'secondaryrounds total',
           'frag': 'starting fragmentation grenade count', 'plasma': 'starting plasma grenade count',
           'folder': 'editor folder'}
REFERENCES = {'primary': ('primary weapon', 'weapon', 40),
              'secondary': ('secondary weapon', 'weapon', 60),
              'equipment': ('starting equipment', 'equipment', 84)}


@dataclass(frozen=True)
class Start:
    uid: str
    position: tuple
    rotation: tuple
    insertion: int = 0
    flags: int = 0
    folder: int = -1


@dataclass(frozen=True)
class Profile:
    uid: str
    name: str
    health: float = 0.
    shield: float = 0.
    primary: str = ''
    primary_loaded: int = 0
    primary_total: int = 0
    secondary: str = ''
    secondary_loaded: int = 0
    secondary_total: int = 0
    frag: int = 0
    plasma: int = 0
    equipment: str = ''
    folder: int = -1


@dataclass(frozen=True)
class Catalog:
    revision: str
    starts: tuple
    profiles: tuple
    folders: tuple | None = None


@dataclass(frozen=True)
class Edit:
    before: Catalog
    after: Catalog


@dataclass(frozen=True)
class Saved:
    catalog: Catalog
    count: int
    source_files: tuple = ()


def encode(cat):
    return json.dumps(asdict(cat))


def decode(encoded):
    data = json.loads(encoded)
    return Catalog(data['revision'], tuple(Start(**dict(r, position=tuple(r['position']), rotation=tuple(r['rotation']))) for r in data['starts']),
                   tuple(Profile(**r) for r in data['profiles']),
                   tuple(map(tuple, data['folders'])) if data.get('folders') is not None else None)


def values(cat):
    return tuple(replace(r, uid='') for r in cat.starts), tuple(replace(r, uid='') for r in cat.profiles)


def catalog(doc, identities=None):
    root = doc.tag.root()
    stamp = sha256(b''.join(_fingerprint(root.field(n)) for n in (STARTS, PROFILES))).hexdigest()
    starts, profiles = [], []
    for i, row in enumerate(block(root, STARTS)):
        uid = identities.starts[i].uid if identities and i < len(identities.starts) else f'start:{i}'
        starts.append(Start(uid, tuple(value(row, 'position').to_array()), (value(row, 'facing'), value(row, 'pitch'), 0.),
                            value(row, 'insertion point index'), struct.unpack_from('<H', row.raw, 22)[0], value(row, 'editor folder')))
    for i, row in enumerate(block(root, PROFILES)):
        uid = identities.profiles[i].uid if identities and i < len(identities.profiles) else f'profile:{i}'
        refs = {key: str(PureWindowsPath(ref.RelativePathWithExtension)).lower() if (ref := doc.reference(row, field)) else ''
                for key, (field, _, _) in REFERENCES.items()}
        profiles.append(Profile(uid, value(row, 'name'), **{k: value(row, f) for k, f in SCALARS.items()}, **refs))
    return Catalog(stamp, tuple(starts), tuple(profiles), editor_folder_table(doc))


def assigned_folders(before, after):
    previous = {r.uid: r.folder for r in (*before.starts, *before.profiles)}
    return {r.folder for r in (*after.starts, *after.profiles)
            if r.folder >= 0 and r.folder != previous.get(r.uid)}


def read(path, root):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        return catalog(doc)


def profile_map(before, after):
    desired = {r.uid: i for i, r in enumerate(after.profiles)}
    return {i: desired.get(r.uid) for i, r in enumerate(before.profiles)}


def path(value, extension):
    name = PureWindowsPath(value)
    if (name.drive or name.root or '..' in name.parts or name.suffix.lower() != '.' + extension
            or any(c in value for c in '\0\r\n<>:"|?*') or not value.isascii() or len(str(name.with_suffix(''))) >= 256):
        raise ValueError(f'Choose a .{extension} tag inside the project tags folder.')
    return str(name).lower()


def validate(edit, before):
    if edit.before.revision != before.revision or values(edit.before) != values(before):
        raise ValueError('Player starts or profiles changed on disk. Reload their workspace before saving.')
    all_rows = (*edit.after.starts, *edit.after.profiles)
    if len({r.uid for r in all_rows}) != len(all_rows) or any(not r.uid for r in all_rows):
        raise ValueError('Player start and profile identities must be unique.')
    if len(edit.after.starts) > 256 or len(edit.after.profiles) > 256:
        raise ValueError('Reach supports at most 256 player starts and 256 starting profiles.')
    if ({r.uid for r in edit.before.starts} & {r.uid for r in edit.after.profiles}
            or {r.uid for r in edit.before.profiles} & {r.uid for r in edit.after.starts}):
        raise ValueError('Player definitions cannot change identity type.')
    old = {r.uid: r for r in edit.before.starts}
    for row in edit.after.starts:
        vector(row.position)
        if len(row.rotation) != 3 or abs(row.rotation[2]) > 1e-5:
            raise ValueError('Player starts support yaw and pitch, without roll.')
        for angle in row.rotation:f32(angle)
        if not -1 <= row.insertion <= 32767 or not -1 <= row.folder <= 32767 or not 0 <= row.flags <= 65535:
            raise ValueError('Invalid player start settings.')
        if (row.flags ^ (old[row.uid].flags if row.uid in old else 0)) & ~3:
            raise ValueError('Unknown player start flags must be preserved.')
    old = {r.uid: r for r in edit.before.profiles}
    if len({r.name.casefold() for r in edit.after.profiles}) != len(edit.after.profiles):
        raise ValueError('Starting profile names must be unique.')
    for row in edit.after.profiles:
        previous = old.get(row.uid)
        if previous is None or previous.name != row.name:
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_ -]{0,30}', row.name) or row.name != row.name.strip():
                raise ValueError('Use up to 31 letters, digits, spaces, hyphens or underscores, starting with a letter or underscore.')
        for v in (row.health, row.shield):
            if not 0 <= f32(v) <= 1:raise ValueError('Starting damage must be between zero and one.')
        for key in ('primary_loaded', 'primary_total', 'secondary_loaded', 'secondary_total'):
            if not 0 <= getattr(row, key) <= 32767:raise ValueError('Ammunition counts must be between 0 and 32767.')
        if not 0 <= row.frag <= 127 or not 0 <= row.plasma <= 127 or not -1 <= row.folder <= 32767:
            raise ValueError('Invalid grenade count or editor folder.')
        for key, (_, extension, _) in REFERENCES.items():
            if getattr(row, key):path(getattr(row, key), extension)


def stage(doc, edit):
    if edit is None:return None
    before = catalog(doc, edit.before)
    validate(edit, before)
    for slot in assigned_folders(edit.before, edit.after):
        current = folder_chain(before.folders, slot)
        if edit.after.folders is not None and folder_chain(edit.after.folders, slot) != current:
            raise ValueError('The selected player editor folder changed on disk. Choose its current folder before saving.')
    if values(edit.before) == values(edit.after) and edit.before.starts == edit.after.starts and edit.before.profiles == edit.after.profiles:
        return Saved(before, 0)
    # Preserve shipped references, but do not save a new missing or wrongly typed tag.
    existing = {getattr(r, k).lower() for r in edit.before.profiles for k in REFERENCES}
    for entry in edit.after.profiles:
        for key, (_, extension, _) in REFERENCES.items():
            reference = getattr(entry, key)
            if not reference or reference.lower() in existing:continue
            file = doc.tags_root / Path(path(reference, extension))
            try:
                tag = doc.api.TagFile.read(file)
                group = tag.group_tag if isinstance(tag.group_tag, str) else doc.api.format_group_tag(tag.group_tag)
                if group.rstrip() != ('weap' if extension == 'weapon' else 'eqip'):raise ValueError('Wrong tag group')
            except (OSError, RuntimeError, ValueError, doc.api.BlamTagsError) as exc:
                raise ValueError(f'Cannot read starting-profile tag {reference}: {exc}') from exc
    mapping = profile_map(edit.before, edit.after)
    changed = any(i != j for i, j in mapping.items())
    shifted = any(j is not None and i != j for i, j in mapping.items())
    if changed and any(value(r, 'type') == 'starting_profile' for r in block(doc.tag.root(), 'globals')):
        raise ValueError('Starting-profile globals can retain indices. Update and compile their scripts before deleting profiles.')
    for row in block(doc.tag.root(), 'hs syntax datums') if changed else ():
        if value(row, 'type') != TYPE or not value(row, 'flags') & 1:continue
        if value(row, 'flags') & 20:
            if shifted:raise ValueError('Starting-profile parameters can retain indices. Update their scripts before compacting profiles.')
            continue
        remap(value(row, 'data') & 0xffffffff, mapping, 'starting profile')
    desired = {r.uid: r for r in edit.after.profiles}
    renames = {r.name.casefold(): desired[r.uid].name if r.uid in desired else None for r in edit.before.profiles
               if r.uid not in desired or desired[r.uid].name != r.name}
    files = sources.stage_renames(doc, renames, reference_type='starting_profile', positions=POSITIONS)
    for name, old, new in ((STARTS, edit.before.starts, edit.after.starts), (PROFILES, edit.before.profiles, edit.after.profiles)):
        rows = block(doc.tag.root(), name)
        snapshots = {r.uid: rows.snapshot(i) for i, r in enumerate(old)}
        rows.clear()
        for entry in new:
            row = rows[rows.paste(len(rows), snapshots[entry.uid]) if entry.uid in snapshots else rows.add()]
            if name == STARTS:
                set_position(row, 'position', entry.position)
                for field, val in (('facing', entry.rotation[0]), ('pitch', entry.rotation[1]),
                                   ('insertion point index', entry.insertion), ('editor folder', entry.folder)):
                    row.field(field).set(val)
                for bit, field in enumerate(('survival mode', 'survival mode elite')):
                    row.field('flags').set_flag(field, bool(entry.flags & (1 << bit)))
            else:
                row.field('name').set(entry.name)
                for key, field in SCALARS.items():row.field(field).set(getattr(entry, key))
                for key, (field, extension, _) in REFERENCES.items():
                    reference_path = getattr(entry, key)
                    # Keep a validated project-relative name even when the tag
                    # directory uses junctions to shared read-only resources.
                    reference = None
                    if reference_path:
                        group = doc.api.parse_group_tag('weap' if extension == 'weapon' else 'eqip')
                        reference = group, str(PureWindowsPath(path(reference_path, extension)).with_suffix(''))
                    row.field(field).set(reference)
    for row in block(doc.tag.root(), 'hs syntax datums') if changed else ():
        if value(row, 'type') != TYPE or not value(row, 'flags') & 1 or value(row, 'flags') & 20:continue
        old = value(row, 'data') & 0xffffffff
        new = remap(old, mapping, 'starting profile')
        if new != old:row.field('data').set(new if new < 0x80000000 else new - 0x100000000)
    old = {r.uid: r for r in (*edit.before.starts, *edit.before.profiles)}
    new = {r.uid: r for r in (*edit.after.starts, *edit.after.profiles)}
    count = sum(old.get(uid) != r for uid, r in new.items()) + len(old.keys() - new.keys())
    return Saved(catalog(doc, edit.after), count, files)
