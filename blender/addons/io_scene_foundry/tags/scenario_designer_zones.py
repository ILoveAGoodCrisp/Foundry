"""Reach designer zones contain palette references, not placement indices.

Keep zone slots stable, including deleted slots, for compiled scripts and zone
set bitmasks. Membership is keyed by tag path so palette remapping is harmless.
"""
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
import re

from .scenario_ai import block, value
from .scenario_objects import object_types
from . import scenario_script_point_sources as sources

BLOCK = 'designer zones'
TYPE = 29
POSITIONS = {name: {1: (0,)} for name in ('dump_designer_zone', 'designer_zone_activate', 'designer_zone_deactivate')}
KINDS = dict(zip(('biped', 'vehicle', 'weapon', 'equipment', 'scenery', 'machine', 'terminal', 'control',
                  'sound_scenery', 'crate', 'creature', 'giant', 'effect_scenery'),
                 ('bipeds', 'vehicles', 'weapons', 'equipment', 'scenery', 'machines', 'terminals', 'controls',
                  'sound scenery', 'crates', 'creatures', 'giants', 'effect scenery')))
SPECS = {kind: (next(p for n, p, *_ in object_types('reach') if n == name), 'name') for kind, name in KINDS.items()}
SPECS.update(character=('character palette', 'reference'), budget_reference=('budget references', 'reference'))


def path_key(path):return str(path).replace('\\', '/').casefold()


@dataclass(frozen=True)
class Zone:
    uid: str
    name: str
    members: tuple = ()
    flags: int = 0
    deleted: bool = False


@dataclass(frozen=True)
class Catalog:
    revision: str
    rows: tuple


@dataclass(frozen=True)
class Edit:
    before: Catalog
    after: Catalog


@dataclass(frozen=True)
class Saved:
    catalog: Catalog
    count: int


def encode(cat):return json.dumps(asdict(cat))


def decode(text):
    d = json.loads(text)
    return Catalog(d['revision'], tuple(Zone(**dict(r, members=tuple(tuple(m) for m in r['members']))) for r in d['rows']))


def values(cat):return tuple(replace(r, uid='') for r in cat.rows)


def palettes(doc):
    return {kind: tuple(path_key(ref.RelativePathWithExtension) if (ref := doc.reference(row, field)) else f'#index:{i}'
                       for i, row in enumerate(block(doc.tag.root(), name))) for kind, (name, field) in SPECS.items()}


def catalog(doc, identities=None):
    available = palettes(doc);rows = []
    for i, row in enumerate(block(doc.tag.root(), BLOCK)):
        members = []
        for kind in SPECS:
            for member in block(row, kind):
                index = value(member, 'palette index')
                members.append((kind, available[kind][index] if 0 <= index < len(available[kind]) else f'#index:{index}'))
        name = value(row, 'name')
        rows.append(Zone(identities.rows[i].uid if identities and i < len(identities.rows) else f'designer:{i}',
                         name, tuple(sorted(set(members))), int.from_bytes(row.raw[4:8], 'little'), not bool(name)))
    result = Catalog('', tuple(rows))
    return replace(result, revision=sha256(repr(values(result)).encode()).hexdigest())


def read(path, root):
    from .backend import read_only_tags
    from .scenario import ScenarioDocument
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:return catalog(doc)


def validate(edit, actual):
    if edit.before.revision != actual.revision or values(edit.before) != values(actual):
        raise ValueError('Designer zones changed on disk. Reload their workspace before saving.')
    before, after = edit.before.rows, edit.after.rows
    if len(after) > 32:raise ValueError('Reach has 32 designer-zone slots, including deleted slots retained for script references.')
    if tuple(r.uid for r in after[:len(before)]) != tuple(r.uid for r in before):
        raise ValueError('Designer-zone slots cannot be reordered or reused. Use Delete to retire a zone.')
    if len({r.uid for r in after}) != len(after):raise ValueError('Duplicate designer-zone identity.')
    names = [r.name.casefold() for r in after if not r.deleted]
    if len(set(names)) != len(names):raise ValueError('Use a unique designer-zone name.')
    for i, row in enumerate(after):
        old = before[i] if i < len(before) else None
        if not row.deleted and (not old or old.name != row.name):
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,126}', row.name):
                raise ValueError('Use letters, digits and underscores, starting with a letter or underscore (up to 127 characters).')
        if row.flags != (old.flags if old else 0):raise ValueError('Unknown designer-zone flags must be preserved.')
        if len(set(row.members)) != len(row.members):raise ValueError('Duplicate designer-zone member.')
        for kind, path in row.members:
            if kind not in SPECS or not path:raise ValueError('Invalid designer-zone member.')
            if path.startswith('#index:') and (not old or (kind, path) not in old.members):
                raise ValueError('Cannot add an unresolved palette entry.')


def changes(edit):
    return {old.name.casefold(): (None if new.deleted else new.name) for old, new in zip(edit.before.rows, edit.after.rows)
            if not old.deleted and (new.deleted or old.name != new.name)}


def references(doc, edit):
    removed = {i for i, (a, b) in enumerate(zip(edit.before.rows, edit.after.rows)) if not a.deleted and b.deleted}
    if not removed:return
    mask = sum(1 << i for i in removed)
    for row in block(doc.tag.root(), 'zone sets'):
        if (value(row, 'required designer zones') | value(row, 'forbidden designer zones')) & mask:
            raise ValueError(f"Zone set {value(row, 'name')} still uses this designer zone. Clear that membership before deleting it.")
    if any(value(r, 'type') == 'designer_zone' for r in block(doc.tag.root(), 'globals')):
        raise ValueError('Designer-zone globals can retain indices. Update and compile those scripts separately before deletion.')
    for row in block(doc.tag.root(), 'hs syntax datums'):
        if value(row, 'type') == TYPE and value(row, 'flags') & 1 and not value(row, 'flags') & 20:
            if value(row, 'data') & 0xffff in removed:raise ValueError('A compiled script still references this designer zone.')


def stage(doc, edit, *, baseline=None, available=None, sources_enabled=True):
    if edit is None:return None
    validate(edit, baseline or catalog(doc, edit.before));references(doc, edit)
    if sources_enabled:sources.stage_renames(doc, changes(edit), reference_type='designer_zone', positions=POSITIONS)
    available = available or palettes(doc)
    rows = block(doc.tag.root(), BLOCK)
    copies = [rows.snapshot(i) for i in range(len(rows))]
    rows.clear()
    for i, entry in enumerate(edit.after.rows):
        row = rows[rows.paste(len(rows), copies[i]) if i < len(copies) else rows.add()]
        row.field('name').set('' if entry.deleted else entry.name)
        for kind in SPECS:
            target = block(row, kind);target.clear()
            for k, path in (() if entry.deleted else entry.members):
                if k != kind:continue
                indices = [j for j, p in enumerate(available[kind]) if p == path]
                if path.startswith('#index:'):indices = [int(path.split(':')[1])]
                if not indices:raise ValueError(f'{entry.name}: {path} is missing from the {kind} palette. Add its tag before assigning it.')
                for index in indices:target[target.add()].field('palette index').set(index)
    result = catalog(doc, edit.after) if available == palettes(doc) else edit.after
    count = sum(a != b for a, b in zip(edit.before.rows, edit.after.rows))+len(edit.after.rows)-len(edit.before.rows)
    return Saved(result, count)
