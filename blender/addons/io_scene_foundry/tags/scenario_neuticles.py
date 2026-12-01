"""Reach scenario particle emitters (neuticles) and their tag palette."""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import PureWindowsPath

from .scenario_ai import block, value
from .scenario_navigation import set_position, vector
from .scenario_palette_placements import Catalog, Edit, Palette, Saved, index, indices, values
from .scenario_players import path as validate_tag_path
from .scenario_resources import _fingerprint


PALETTE = 'neuticle palette'
PLACEMENTS = 'neuticles'
REFERENCE = 'definition'
EXTENSION = 'cheap_particle_emitter'
MAX_PALETTE = 20
MAX_PLACEMENTS = 100


@dataclass(frozen=True)
class Emitter:
    uid: str
    palette: str
    position: tuple
    rotation: tuple


def encode(model):
    return json.dumps(asdict(model), separators=(',', ':'))


def decode(text):
    data = json.loads(text)
    return Catalog(data['revision'], tuple(Palette(**p) for p in data['palette']),
                   tuple(Emitter(r['uid'], r['palette'], tuple(r['position']), tuple(r['rotation']))
                         for r in data['rows']))


def tag_path(path):
    return PureWindowsPath(validate_tag_path(path, EXTENSION)).as_posix()


def catalog(document, identities=None, *, scenario=None):
    if scenario is None:
        scenario = document.tag.root()
    stamp = sha256(b''.join(_fingerprint(scenario.field(n)) for n in (PALETTE, PLACEMENTS))).hexdigest()
    prior_palette = identities.palette if identities else ()
    prior_rows = identities.rows if identities else ()
    palette = tuple(Palette(prior_palette[i].uid if i < len(prior_palette) else f'palette:{i}',
                            ref.RelativePathWithExtension.replace('\\', '/') if (ref := document.reference(row, REFERENCE)) else '')
                    for i, row in enumerate(block(scenario, PALETTE)))
    rows = []
    for i, row in enumerate(block(scenario, PLACEMENTS)):
        index = value(row, 'palette index')
        angles = value(row, 'rotation')
        rows.append(Emitter(prior_rows[i].uid if i < len(prior_rows) else f'emitter:{i}',
                            palette[index].uid if 0 <= index < len(palette) else f'#index:{index}',
                            tuple(value(row, 'position').to_array()), (angles.yaw, angles.pitch, angles.roll)))
    return Catalog(stamp, palette, tuple(rows))


def read(path, root):
    from .backend import read_only_tags
    from .scenario import ScenarioDocument
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        return catalog(document)


def validate(edit, actual, root=None):
    if edit.before != actual:
        raise ValueError('Particle emitters changed on disk. Reload Halo Set Dressing before editing.')
    after = edit.after
    if len(after.palette) > MAX_PALETTE or len(after.rows) > MAX_PLACEMENTS:
        raise ValueError('Reach supports 20 particle emitter tags and 100 placements per scenario.')
    ids = [r.uid for r in (*after.palette, *after.rows)]
    if len(ids) != len(set(ids)) or any(not uid or uid.startswith('#index:') for uid in ids):
        raise ValueError('Use the Particle Emitters controls to add or duplicate placements.')
    old_palette = {p.uid: p for p in actual.palette}
    palette = {p.uid: p.path for p in after.palette}
    for entry in after.palette:
        if entry.path and entry != old_palette.get(entry.uid):
            path = tag_path(entry.path)
            if root is not None and not (root / path).is_file():
                raise ValueError(f'Missing particle emitter tag: {path}')
    old_rows = {r.uid: r for r in actual.rows}
    for row in after.rows:
        if row.palette not in palette:
            if (row == old_rows.get(row.uid) and row.palette.startswith('#index:')
                    and not 0 <= int(row.palette.removeprefix('#index:')) < len(after.palette)):
                continue
            raise ValueError('Choose a palette tag for each emitter before placing it or deleting its tag.')
        if row != old_rows.get(row.uid):
            if palette[row.palette]:
                path = tag_path(palette[row.palette])
                if root is not None and not (root / path).is_file():
                    raise ValueError(f'Missing particle emitter tag: {path}')
            vector(row.position)
            vector(row.rotation)


def stage(document, edit):
    if edit is None:
        return None
    scenario = document.tag.root()
    actual = catalog(document, edit.before)
    validate(edit, actual, document.tags_root)
    desired = edit.after
    if values(actual) == values(desired):
        return Saved(actual, 0)
    palette = indices(desired)
    for name, before, after in ((PALETTE, actual.palette, desired.palette), (PLACEMENTS, actual.rows, desired.rows)):
        rows = block(scenario, name)
        old = {r.uid: (r, rows.snapshot(i)) for i, r in enumerate(before)}
        rows.clear()
        for entry in after:
            prior = old.get(entry.uid)
            row = rows[rows.paste(len(rows), prior[1]) if prior else rows.add()]
            if name == PALETTE:
                if entry.path and (not prior or entry.path != prior[0].path):
                    path = PureWindowsPath(tag_path(entry.path)).with_suffix('')
                    row.field(REFERENCE).set((document.api.parse_group_tag('cpem'), str(path)))
            else:
                row.field('palette index').set(index(entry, palette))
                set_position(row, 'position', entry.position)
                rotation = row.field('rotation')
                rotation.set(type(rotation.value)(*entry.rotation))
    old = {r.uid: r for r in actual.rows}
    count = sum(old.get(r.uid) != r for r in desired.rows) + len(old.keys() - {r.uid for r in desired.rows})
    return Saved(catalog(document, desired), count + int(actual.palette != desired.palette))
