"""Reach's named multiplayer location volumes."""
from dataclasses import dataclass, replace
import json
from math import pi
from pathlib import Path
import struct

from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_chapter_text import EXTENSION as STRING_EXTENSION, parsed as text_contents
from .scenario_save_history import read_bytes
from .scenario_sectors import TriggerSector, validate as validate_sector


BLOCK = 'named location volumes'
GLOBALS = 'location name globals'
LIMIT = 128
POINT = struct.Struct('<5f')
METADATA = struct.Struct('<ffI')


@dataclass(frozen=True)
class Location:
    name: str
    points: tuple[tuple[float, ...], ...]
    height: float
    sink: float


def encode(rows):
    return json.dumps([(row.name, row.points, row.height, row.sink) for row in rows], separators=(',', ':'))


def decode(text):
    return tuple(Location(name, tuple(map(tuple, points)), height, sink)
                 for name, points, height, sink in json.loads(text))


def read(document, root=None):
    return tuple(Location(document.value(row, 'location name') or '',
                          tuple(POINT.unpack(point.raw) for point in document.block(row, 'points')),
                          document.value(row, 'height'), document.value(row, 'sink'))
                 for row in document.block(document.tag.root() if root is None else root, BLOCK))


def catalog(path, root):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        return read(document)


def name_choices(document):
    reference = document.reference(document.tag.root(), GLOBALS)
    if reference is None:
        return ()
    root = document.tags_root
    globals_path = root / reference.RelativePathWithExtension.replace('\\', '/')
    globals_tag = document.api.TagFile.read_from_bytes(read_bytes(globals_path))
    if globals_tag.group_tag != 'locs':
        raise ValueError('The scenario needs a Location Name Globals tag.')
    fields = globals_tag.root()
    keys = tuple(row.field('name').value or '' for row in fields.field('location names').as_block())
    text = document.reference(fields, 'location name string list')
    labels = {}
    if text is not None and Path(text.RelativePathWithExtension).suffix.casefold() == STRING_EXTENSION:
        path = root / text.RelativePathWithExtension.replace('\\', '/')
        if path.is_file():
            strings = text_contents(document.api.TagFile.read_from_bytes(read_bytes(path)))
            labels = dict(strings.for_language(0))
    return tuple((name, labels.get(name) or '') for name in keys)


def checked(row):
    if (not row.name.strip() or len(row.name) > 127 or not row.name.isascii() or not row.name.isprintable()):
        raise ValueError('Enter a location name key of up to 127 printable ASCII characters.')
    if any(len(p) != 5 or not (-pi - 1e-6 <= p[3] <= pi + 1e-6 and -pi / 2 - 1e-6 <= p[4] <= pi / 2 + 1e-6)
           for p in row.points):
        raise ValueError(f'{row.name}: invalid outline normal.')
    sector = TriggerSector(0, row.name, (0., 0., 0.), (1., 0., 0.), (0., 0., 1.),
                           tuple(p[:3] for p in row.points), row.height, row.sink)
    validate_sector(sector)
    points = tuple(POINT.unpack(POINT.pack(*p)) for p in row.points)
    height, sink, _ = METADATA.unpack(METADATA.pack(row.height, row.sink, 0))
    return replace(row, points=points, height=height, sink=sink)


def validate_edit(before, after):
    if len(after) > LIMIT:
        raise ValueError(f'Reach supports up to {LIMIT} named location volumes.')
    return tuple(row if row in before else checked(row) for row in after)


def stage(document, edit):
    if edit is None:
        return None
    before, after = edit
    if read(document) != before:
        raise ValueError('The saved named location volumes changed. Reload them before replacing the tag.')
    after = validate_edit(before, after)
    if before == after:
        return None
    rows = document.block(document.tag.root(), BLOCK)
    rows.clear()
    for entry in after:
        row = rows[rows.add()]
        row.field('location name').set(entry.name)
        row.field('height').set(entry.height)
        row.field('sink').set(entry.sink)
        points = row.field('points').as_block()
        for x, y, z, yaw, pitch in entry.points:
            point = points[points.add()]
            for name, components in (('position', (x, y, z)), ('normal', (yaw, pitch))):
                field = point.field(name)
                field.set(type(field.value)(*components))
    return read(document)
