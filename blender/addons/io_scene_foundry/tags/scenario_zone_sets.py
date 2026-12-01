"""Reach streaming definitions, stable editor identities and reference-safe saves.

Zone sets are not AI zones. Structure designs and designer zones are also
separate namespaces. Generated PVS data is matched by BSP mask, never by row.
"""
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
import re
import struct

from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_ai import block, value
from .scenario_resources import _fingerprint
from .scenario_mission import remap
from . import scenario_script_point_sources as sources, scenario_trigger_behaviour as triggers

BLOCK = 'zone sets'
TYPE = 28
POSITIONS = {'switch_zone_set': {1: (0,)}, 'prepare_to_switch_to_zone_set': {1: (0,)}}
FIELDS = {'bsps': 'bsp zone flags', 'designs': 'structure design zone flags',
          'required': 'required designer zones', 'forbidden': 'forbidden designer zones',
          'cinematics': 'cinematic zones'}


@dataclass(frozen=True)
class Zone:
    uid: str
    name: str
    bsps: int = 0
    designs: int = 0
    required: int = 0
    forbidden: int = 0
    cinematics: int = 0
    flags: int = 0
    previous: str = ''
    template: str = ''


@dataclass(frozen=True)
class Catalog:
    revision: str
    sets: tuple
    bsps: tuple = ()
    designs: tuple = ()
    designers: tuple = ()
    cinematics: tuple = ()


@dataclass(frozen=True)
class Edit:
    before: Catalog
    after: Catalog


@dataclass(frozen=True)
class Saved:
    catalog: Catalog
    count: int
    trigger_names: tuple = ()


def encode(cat):return json.dumps(asdict(cat))


def decode(text):
    data = json.loads(text)
    return Catalog(data['revision'], tuple(Zone(**r) for r in data['sets']),
                   *(tuple(data.get(k, ())) for k in ('bsps', 'designs', 'designers', 'cinematics')))


def values(cat):
    indices = {r.uid: i for i, r in enumerate(cat.sets)}
    return tuple(replace(r, uid='', template='', previous=str(indices.get(r.previous, -1))) for r in cat.sets)


def catalog(doc, identities=None):
    root = doc.tag.root();rows = block(root, BLOCK)
    ids = [identities.sets[i].uid if identities and i < len(identities.sets) else f'zone_set:{i}' for i in range(len(rows))]
    entries = []
    for i, row in enumerate(rows):
        previous = value(row, 'hint previous zone set')
        entries.append(Zone(ids[i], value(row, 'name'), **{k: value(row, n) & 0xffffffff for k, n in FIELDS.items()},
                            flags=struct.unpack_from('<I', row.raw, 0x108)[0], previous=ids[previous] if 0 <= previous < len(ids) else ''))
    names = [];references = []
    for name, field in (('structure bsps', 'structure bsp'), ('structure designs', 'structure design'),
                        ('designer zones', 'name'), ('cinematics', 'name')):
        names.append(tuple((str(ref.RelativePathWithExtension).replace('\\', '/').rsplit('/', 1)[-1].rsplit('.', 1)[0]
                            if (ref := doc.reference(r, field)) else f'{name} {i}') if name != 'designer zones' else value(r, field)
                           for i, r in enumerate(block(root, name))))
        if name != 'designer zones':
            references.append(tuple(str(ref.RelativePathWithExtension).casefold() if (ref := doc.reference(r, field)) else ''
                                    for r in block(root, name)))
    # Generated indices/runtime flags may change after activation. Authority is
    # established from the authored definitions and their membership namespaces.
    semantic = Catalog('', tuple(entries), *names)
    stamp = sha256(repr((values(semantic), names, references)).encode()).hexdigest()
    return replace(semantic, revision=stamp)


def read(path, root):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:return catalog(doc)


def validate(edit, actual, *, designer_names=None):
    if edit.before.revision != actual.revision or values(edit.before) != values(actual):
        raise ValueError('Zone sets changed on disk. Reload their workspace before saving.')
    if any(getattr(edit.before, k) != getattr(actual, k) for k in ('bsps', 'designs', 'designers', 'cinematics')):
        raise ValueError('Zone-set membership resources changed. Reload the workspace.')
    rows = edit.after.sets
    if not 1 <= len(rows) <= 48:raise ValueError('Reach requires between 1 and 48 zone sets.')
    ids = {r.uid for r in rows}
    if len(ids) != len(rows) or '' in ids:raise ValueError('Zone-set identities must be unique.')
    if len({r.name.casefold() for r in rows}) != len(rows):raise ValueError('Zone-set names must be unique.')
    old = {r.uid: r for r in edit.before.sets}
    for row in rows:
        previous = old.get(row.uid) or old.get(row.template)
        if previous is None or row.name != previous.name:
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,126}', row.name):
                raise ValueError('Use up to 127 letters, digits or underscores, starting with a letter or underscore.')
        for field, namespace in (('bsps', 'bsps'), ('designs', 'designs'), ('required', 'designers'), ('forbidden', 'designers'), ('cinematics', 'cinematics')):
            mask = getattr(row, field)
            allowed = (1 << min(32, len(designer_names if namespace == 'designers' and designer_names is not None else getattr(actual, namespace))))-1
            if not 0 <= mask <= 0xffffffff or (mask ^ (getattr(previous, field) if previous else 0)) & ~allowed:
                raise ValueError(f'{row.name}: {field} includes a missing resource.')
        if row.required & row.forbidden:raise ValueError(f'{row.name}: a designer zone cannot be both required and forbidden.')
        if row.previous and row.previous not in ids:raise ValueError(f'{row.name} still refers to a deleted previous zone set.')
        if row.previous == row.uid:raise ValueError('A zone set cannot be its own previous zone set.')
        if row.template and row.template not in old and row.uid not in old:raise ValueError('The zone-set duplication template is no longer available.')
        if not 0 <= row.flags <= 0xffffffff or (row.flags ^ (previous.flags if previous else 0)) & ~3:
            raise ValueError('Unknown zone-set flags must be preserved.')


def mapping(before, after):
    desired = {r.uid: i for i, r in enumerate(after.sets)}
    return {i: desired.get(r.uid) for i, r in enumerate(before.sets)}


def renames(before, after):
    desired = {r.uid: r.name for r in after.sets}
    return {r.name.casefold(): desired.get(r.uid) for r in before.sets if desired.get(r.uid) != r.name}


def projected_triggers(original, pending_triggers):
    names = dict(enumerate(original))
    if pending_triggers is not None:
        volumes, removed = pending_triggers
        next_index = len(names)
        for index in removed:
            names.pop(index, None)
        for volume in volumes:
            if volume.index >= 0:
                names[volume.index] = volume.name
            else:
                names[next_index] = volume.name
                next_index += 1
    return names


def transition_names(doc, changes, *, names=None):
    if not changes:
        return ()
    if names is None:
        names = dict(enumerate(value(row, 'name') for row in block(doc.tag.root(), 'trigger volumes')))
    result = []
    for i, name in names.items():
        behaviour = triggers.parse(name)
        if behaviour.kind not in ('PREPARE', 'COMMIT') or behaviour.zone.casefold() not in changes:continue
        target = changes[behaviour.zone.casefold()]
        if target is None:raise ValueError(f'Trigger volume {name} still uses this zone set. Change its target before deleting the set.')
        prefix = name[:name.index(':')+1]
        result.append((i, name, prefix+target+(':'+behaviour.suffix if ':' in name[len(prefix):] else '')))
    return tuple(result)


def references(doc, before, after):
    indices = mapping(before, after)
    changed = any(i != j for i, j in indices.items())
    if not changed:return indices
    if any(value(r, 'type') == 'zone_set' for r in block(doc.tag.root(), 'globals')):
        raise ValueError('Zone-set globals can retain indices. Update and compile their scripts separately before deleting sets.')
    shifted = any(j is not None and i != j for i, j in indices.items())
    for row in block(doc.tag.root(), 'hs syntax datums'):
        if value(row, 'type') != TYPE or not value(row, 'flags') & 1:continue
        if value(row, 'flags') & 20:
            if shifted:raise ValueError('Zone-set script variables can retain indices. Update their scripts before compacting sets.')
            continue
        remap(value(row, 'data') & 0xffffffff, indices, 'zone set')
    return indices


def finish(doc, edit):
    changes = renames(edit.before, edit.after)
    before_names = tuple(value(r, 'name') for r in block(doc.tag.root(), 'trigger volumes')) if changes else ()
    names = transition_names(doc, changes, names=dict(enumerate(before_names)))
    sources.stage_renames(doc, changes, reference_type='zone_set', positions=POSITIONS)
    if names:
        after_names = dict(enumerate(before_names));after_names.update((i, new) for i, _, new in names)
        triggers.stage_names(doc, before_names, after_names)
        for i, _, name in names:block(doc.tag.root(), 'trigger volumes')[i].field('name').set(name)
    if names or any(i != j for i, j in mapping(edit.before, edit.after).items()):triggers.rebuild(doc)
    indices = mapping(edit.before, edit.after)
    for row in block(doc.tag.root(), 'hs syntax datums') if any(i != j for i, j in indices.items()) else ():
        if value(row, 'type') != TYPE or not value(row, 'flags') & 1 or value(row, 'flags') & 20:continue
        data = value(row, 'data') & 0xffffffff;target = remap(data, indices, 'zone set')
        if target != data:row.field('data').set(target if target < 0x80000000 else target-0x100000000)
    return names


def stage(doc, edit, *, allow_unbuilt=False, generated=None, defer_sources=False, designer_names=None, building=(),
          pending_triggers=None):
    if edit is None:return None
    actual = catalog(doc, edit.before);validate(edit, actual, designer_names=designer_names)
    if edit.before.sets == edit.after.sets:return Saved(actual, 0)
    references(doc, edit.before, edit.after)
    changes = renames(edit.before, edit.after)
    original_triggers = tuple(value(r, 'name') for r in block(doc.tag.root(), 'trigger volumes')) if changes else ()
    trigger_names = projected_triggers(original_triggers, pending_triggers) if changes else {}
    names = transition_names(doc, changes, names=trigger_names)
    rows = block(doc.tag.root(), BLOCK)
    snapshots = {r.uid: rows.snapshot(i) for i, r in enumerate(edit.before.sets)}
    old = {r.uid: r for r in edit.before.sets}
    pvs = block(doc.tag.root(), 'zone set pvs')
    available = {value(r, 'structure bsp mask') & 0xffffffff: i for i, r in enumerate(pvs)}
    rows.clear();desired_indices = {r.uid: i for i, r in enumerate(edit.after.sets)}
    for entry in edit.after.sets:
        origin = entry.uid if entry.uid in snapshots else entry.template
        row = rows[rows.paste(len(rows), snapshots[origin]) if origin in snapshots else rows.add()]
        prior = old.get(origin)
        row.field('name').set(entry.name);row.field('name string').set(entry.name)
        for key, field in FIELDS.items():row.field(field).set(getattr(entry, key))
        for flag, label in enumerate(('begin loading next level', 'debug purposes only')):
            row.field('flags').set_flag(label, bool(entry.flags & (1 << flag)))
        row.field('hint previous zone set').set(desired_indices.get(entry.previous, -1))
        row.field('runtime bsp zone flags').set(entry.bsps)
        row.field('sruntime tructure design zone flags').set(entry.designs)
        if prior is None or prior.bsps != entry.bsps:
            cached = (generated or {}).get(entry.bsps)
            if cached:
                from .scenario_zone_visibility import install
                install(doc, row, cached)
                available[entry.bsps] = value(row, 'pvs index')
            elif entry.bsps in available:
                row.field('pvs index').set(available[entry.bsps])
                matching = next((i for i, r in enumerate(edit.before.sets) if r.bsps == entry.bsps), None)
                if matching is not None:
                    # Fog and audio are per-zone-set caches, not the BSP mask field.
                    temp = rows[rows.paste(len(rows), snapshots[edit.before.sets[matching].uid])]
                    row = rows[len(rows)-2]
                    source_fog = block(temp, 'planar fog visibility')
                    fog = [source_fog.snapshot(i) for i in range(len(source_fog))]
                    target_fog = block(row, 'planar fog visibility');target_fog.clear()
                    for snapshot in fog:target_fog.paste(len(target_fog), snapshot)
                    row.field('audibility index').set(value(temp, 'audibility index'))
                    rows.delete(len(rows)-1)
                else:
                    row.field('audibility index').set(-1);block(row, 'planar fog visibility').clear()
            else:
                if not allow_unbuilt and entry.uid not in building:
                    raise ValueError(f'{entry.name}: build visibility and audibility or activate this set in Sapien Live View before saving.')
                row.field('pvs index').set(-1);row.field('audibility index').set(-1);block(row, 'planar fog visibility').clear()
    if not defer_sources:
        if pending_triggers is None:
            names = finish(doc, edit)
        else:
            # A draft preflight can check its source references now. Trigger
            # rows and compiled selectors are staged together by the caller.
            sources.stage_renames(doc, changes, reference_type='zone_set', positions=POSITIONS)
            if changes:
                trigger_names.update((i, new) for i, _, new in names)
                triggers.stage_names(doc, original_triggers, trigger_names)
    count = sum(old.get(r.uid) != r for r in edit.after.sets) + len(old.keys()-desired_indices.keys())
    return Saved(catalog(doc, edit.after), count, names)
