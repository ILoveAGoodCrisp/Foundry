"""Lossless Reach decal palettes and placements, independent of compiled BSPs."""
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path, PureWindowsPath
import struct

from .scenario_ai import block, value
from .scenario_resources import _copy_struct, _fingerprint

PALETTE = 'decal palette'
PLACEMENTS = 'decals'


@dataclass(frozen=True)
class Palette:
    uid: str
    path: str


@dataclass(frozen=True)
class Decal:
    uid: str
    palette: str
    position: tuple = (0., 0., 0.)
    rotation: tuple = (0., 0., 0., 1.)
    scale: tuple = (1., 1.)
    bsps: int = 0


@dataclass(frozen=True)
class Catalog:
    revision: str
    palette: tuple
    rows: tuple
    bsps: tuple = ()


@dataclass(frozen=True)
class Edit:
    before: Catalog
    after: Catalog


@dataclass(frozen=True)
class Saved:
    catalog: Catalog
    count: int


def encode(cat): return json.dumps(asdict(cat), separators=(',', ':'))


def decode(text):
    data = json.loads(text)
    return Catalog(data['revision'], tuple(Palette(**r) for r in data['palette']),
                   tuple(Decal(**dict(r, **{k: tuple(r[k]) for k in ('position', 'rotation', 'scale')})) for r in data['rows']),
                   tuple(data['bsps']))


def values(cat): return cat.palette, cat.rows


def f32(v):
    try:
        result = struct.unpack('<f', struct.pack('<f', float(v)))[0]
    except (OverflowError, ValueError, TypeError, struct.error) as exc:
        raise ValueError('Decal values must fit a finite 32-bit number.') from exc
    if not isfinite(result): raise ValueError('Decal values must be finite.')
    return result


def tag_path(path):
    p = PureWindowsPath(path)
    if (not path or p.is_absolute() or p.drive or p.root or '..' in p.parts or ':' in path
            or p.suffix.casefold() != '.decal_system' or '\x00' in path):
        raise ValueError('Choose a decal_system tag inside this project’s tags folder.')
    return p.as_posix()


def revision(doc):
    return sha256(repr(tuple(_fingerprint(doc.tag.root().field(n)) for n in (PALETTE, PLACEMENTS, 'structure bsps'))).encode()).hexdigest()


def catalog(doc, identities=None):
    root = doc.tag.root()
    previous = identities.palette if identities else ()
    palette = tuple(Palette(previous[i].uid if i < len(previous) else f'palette:{i}',
                            ref.RelativePathWithExtension.replace('\\', '/') if (ref := doc.reference(row, 'reference')) else '')
                    for i, row in enumerate(block(root, PALETTE)))
    old = identities.rows if identities else ()
    rows = []
    for i, row in enumerate(block(root, PLACEMENTS)):
        index = value(row, 'decal palette index')
        rows.append(Decal(old[i].uid if i < len(old) else f'decal:{i}',
                          palette[index].uid if 0 <= index < len(palette) else f'#index:{index}',
                          tuple(value(row, 'position').to_array()), tuple(value(row, 'rotation').to_array()),
                          (value(row, 'scale x'), value(row, 'scale y')), int(value(row, 'manual bsp flags')) & 0xffff))
    bsps = tuple(ref.RelativePathWithExtension if (ref := doc.reference(row, 'structure bsp')) else ''
                 for row in block(root, 'structure bsps'))
    return Catalog(revision(doc), palette, tuple(rows), bsps)


def read(path, root):
    from .backend import read_only_tags
    from .scenario import ScenarioDocument
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        return catalog(doc)


def validate(edit, actual, root=None):
    if edit.before.revision != actual.revision or values(edit.before) != values(actual):
        raise ValueError('Decals changed outside Blender. Reload Set Dressing before saving.')
    after = edit.after
    if after.bsps != actual.bsps:
        raise ValueError('Structure BSP references changed. Reload Set Dressing before editing decals.')
    if len(after.palette) > 128 or len(after.rows) > 65536:
        raise ValueError('Reach supports 128 decal palettes and 65,536 placements.')
    for entries in (after.palette, after.rows):
        if any(not r.uid for r in entries) or len({r.uid for r in entries}) != len(entries):
            raise ValueError('Duplicate decal identity. Use the Set Dressing Add or Duplicate controls.')
    if {p.uid for p in after.palette} & {r.uid for r in after.rows}:
        raise ValueError('Palette entries and decal placements require distinct identities.')
    old_palette = {r.uid: r for r in edit.before.palette}
    for p in after.palette:
        if old_palette.get(p.uid) == p: continue
        name = tag_path(p.path)
        if root is not None:
            # Project-relative read-only dependency junctions are valid. No
            # dependency is written by scenario authoring.
            target = Path(root) / name
            if not target.is_file():
                raise ValueError('The selected decal tag is missing or outside this project: ' + name)
    ids = {p.uid for p in after.palette}
    paths = {p.uid: p.path for p in after.palette}
    old = {r.uid: r for r in edit.before.rows}
    for r in after.rows:
        if old.get(r.uid) == r:
            # Preserve malformed shipped operands, but never turn an invalid
            # ordinal into a different valid tag by growing the palette.
            if r.palette.startswith('#index:'):
                index=int(r.palette.partition(':')[2])
                if 0 <= index < len(after.palette):
                    raise ValueError('Repair this decal’s invalid palette reference before adding palette entries.')
            continue
        if r.palette not in ids: raise ValueError('Choose a decal palette entry before placing this decal.')
        path = tag_path(paths[r.palette])
        if root is not None and not (Path(root)/path).is_file():
            raise ValueError('The selected decal tag is missing: '+path)
        if len(r.position) != 3 or len(r.rotation) != 4 or len(r.scale) != 2:
            raise ValueError('Invalid decal transform.')
        numbers = (*r.position, *r.rotation, *r.scale)
        if not all(isfinite(v) and abs(v) < 1e8 for v in numbers): raise ValueError('Invalid decal transform.')
        for v in numbers: f32(v)
        if abs(sum(v*v for v in r.rotation) - 1.) > 1e-4:
            raise ValueError('Decal rotation must be a normalized quaternion.')
        if any(abs(v) < 1e-6 for v in r.scale): raise ValueError('Decal X and Y scale must be nonzero.')
        if not isinstance(r.bsps, int) or r.bsps < 0 or r.bsps >> min(16, len(actual.bsps)):
            raise ValueError('Choose decal BSPs from the first 16 structure BSPs.')
    removed = set(old_palette) - ids
    if any(r.palette in removed for r in after.rows):
        raise ValueError('Replace or remove decals using this palette entry before deleting it.')


def change_count(before,after):
    old={r.uid:r for r in before.rows}; desired={r.uid:r for r in after.rows}
    return (sum(old.get(uid)!=row for uid,row in desired.items()) + len(old.keys()-desired.keys())
            + int(before.palette!=after.palette))


def stage(doc, edit, baseline=None):
    if edit is None: return None
    actual = baseline or catalog(doc, edit.before)
    validate(edit, actual, doc.tags_root)
    if values(edit.before) == values(edit.after): return Saved(actual, 0)
    root = doc.tag.root()
    # Copy entire original structs before block mutation; retain unknown fields.
    scratch = doc.api.TagFile.read_from_bytes(doc.tag.write_to_bytes())
    source = scratch.root()
    for name, before, after in ((PALETTE, edit.before.palette, edit.after.palette),
                                (PLACEMENTS, edit.before.rows, edit.after.rows)):
        previous = {r.uid: i for i, r in enumerate(before)}
        target = block(root, name); target.clear()
        for r in after:
            row = target[target.add()]
            if r.uid in previous: _copy_struct(block(source, name)[previous[r.uid]], row)
            if name == PALETTE:
                if r.uid not in previous or before[previous[r.uid]].path != r.path:
                    # Store the validated project-relative name. Resolving a
                    # dependency junction here would turn a valid reference
                    # into an out-of-project write target, though no dependency
                    # file is written by this operation.
                    path = PureWindowsPath(tag_path(r.path)).with_suffix('')
                    row.field('reference').set((doc.api.parse_group_tag('decs'), str(path)))
            else:
                index = next((i for i, p in enumerate(edit.after.palette) if p.uid == r.palette), None)
                if index is None:
                    if r.uid not in previous or before[previous[r.uid]] != r: raise ValueError('Invalid decal palette reference.')
                    continue
                row.field('decal palette index').set(index)
                for name2, v in (('position', r.position), ('rotation', r.rotation)):
                    f = row.field(name2); f.set(type(f.value)(*v))
                row.field('scale x').set(r.scale[0]); row.field('scale y').set(r.scale[1])
                row.field('manual bsp flags').set(r.bsps)
    return Saved(catalog(doc, edit.after), change_count(edit.before,edit.after))
