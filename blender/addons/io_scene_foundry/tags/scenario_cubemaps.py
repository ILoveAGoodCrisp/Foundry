"""Authored scenario cubemap points and their per-engine BSP bindings."""
from dataclasses import dataclass
from math import isfinite
from pathlib import PureWindowsPath
import struct

from .scenario_markers import MARKER_PREFIX, block_definition, enum_options, scenario_schema
from .scenario_objects import bsp_references


BLOCK = 'cubemaps'
MARKER_TYPE = MARKER_PREFIX + 'cubemap'
NAMED_GAMES = {'reach', 'halo4', 'halo2a'}
RESOLUTIONS = ('16', '32', '64', '128', '256')


def registration_point(position):
    """Reach identifies a reflection sample by its quantized position."""
    x, y, z = (int(value * 10) for value in position)
    a = (y - 456204533) & 0xffffffff
    b = (((z - 456204533) ^ a) - (a >> 18 ^ a << 14)) & 0xffffffff
    c = (((x - 456204533) ^ b) - (b >> 21 ^ b << 11)) & 0xffffffff
    d = ((a ^ c) - (c << 25 ^ c >> 7)) & 0xffffffff
    b = ((b ^ d) - (d >> 16 ^ d << 16)) & 0xffffffff
    a = ((b ^ c) - (b >> 28 ^ b << 4)) & 0xffffffff
    a = ((d ^ a) - (a >> 18 ^ a << 14)) & 0xffffffff
    checksum = ((b ^ a) - (a << 24 ^ a >> 8)) & 0xffffffff
    return struct.unpack('<hh', struct.pack('<I', checksum))


@dataclass(frozen=True)
class Point:
    position: tuple[float, float, float]
    resolution: int = 1
    name: str = ''
    bsps: tuple[str, ...] = ()
    references: tuple[tuple[tuple[float, float, float], int], ...] = ()


def bsp_keys(document):
    return tuple(PureWindowsPath(ref.RelativePathWithExtension).as_posix().casefold() if ref else ''
                 for ref in bsp_references(document))


def resolve_bsps(keys, names):
    indices = set()
    for name in names:
        path = PureWindowsPath(name).as_posix().casefold()
        matches = [i for i, key in enumerate(keys) if key and path == key]
        if not matches:
            # A scenario export may rebase BSP tag paths into the asset's
            # folder. Preserve the assignment when the BSP name is unique.
            stem = PureWindowsPath(path).stem
            matches = [i for i, key in enumerate(keys) if key and stem == PureWindowsPath(key).stem]
        if len(matches) != 1:
            raise ValueError(f'Cubemap BSP {name!r} must identify one scenario BSP')
        indices.add(matches[0])
    return tuple(sorted(indices))


def read(document):
    field = document.tag.root().field(BLOCK)
    if field is None:
        return ()
    keys = bsp_keys(document) if document.game == 'reach' else ()
    points = []
    for row in field.as_block():
        name, bsps, references = '', (), ()
        if (name_field := row.field('name')) is not None:
            name = str(name_field.value or '')
            manual = document.required_field(row, 'manual bsp flags')
            if (manual_struct := manual.as_struct()) is None:
                mask = int(manual.value) & 0xffff
                bsps = tuple((keys[i] if i < len(keys) else '') or f'#{i}'
                             for i in range(16) if mask & (1 << i))
            else:
                mask = int(document.value(manual_struct, 'flags')) & 0xffffffff
                bsps = tuple(PureWindowsPath(ref.RelativePathWithExtension).as_posix().casefold()
                             for i, entry in enumerate(document.block(manual_struct, 'references block'))
                             if mask & (1 << i) and (ref := document.reference(entry, 'structure design')))
            references = tuple((tuple(document.value(entry, 'reference point').to_array()),
                                int(document.value(entry, 'point index')))
                               for entry in document.block(row, 'reference points'))
        position = tuple(document.value(row, 'cubemap position').to_array())
        points.append(Point(position, document.required_field(row, 'cubemap resolution').options().current,
                            name, bsps, references))
    return tuple(points)


def float_position(position):
    try:
        point = struct.unpack('<3f', struct.pack('<3f', *position))
    except (OverflowError, struct.error) as exc:
        raise ValueError('Invalid cubemap point position') from exc
    if not all(map(isfinite, point)):
        raise ValueError('Invalid cubemap point position')
    return point


def manual_indices(game, point, keys):
    if game != 'reach':
        return resolve_bsps(keys, point.bsps)
    # Stock tags can carry flags for unassigned slots. Keep those bits on
    # round-trip and accept named BSPs for new authoring.
    names = [name for name in point.bsps if not name.startswith('#')]
    indices = set(resolve_bsps(keys, names))
    indices.update(int(name[1:]) for name in point.bsps if name.startswith('#'))
    if any(not 0 <= i < 16 for i in indices):
        raise ValueError('Reach supports manual cubemap BSP indices 0 through 15')
    return tuple(sorted(indices))


def write(document, points):
    """Validate the full list, then replace the authored cubemap block."""
    if len(points) > block_definition(document.game, BLOCK)['max_count']:
        raise ValueError('Too many scenario cubemap points')
    named = document.game in NAMED_GAMES
    keys = bsp_keys(document) if named else ()
    resolutions = enum_options(document.game, BLOCK, 'cubemap resolution')
    reference_limit = 0
    if named:
        reference_limit = scenario_schema(document.game)['blocks']['cubemap_reference_points_block']['max_count']
    prepared = []
    for point in points:
        if not 0 <= point.resolution < len(resolutions):
            raise ValueError('Invalid cubemap resolution')
        if named and ('\0' in point.name or len(point.name.encode('utf-8')) > 255):
            raise ValueError('Invalid cubemap point name')
        if len(point.references) > reference_limit:
            raise ValueError('Too many cubemap reference points')
        references = tuple((float_position(position), index) for position, index in point.references)
        if any(not -0x80000000 <= index <= 0x7fffffff for _, index in references):
            raise ValueError('Invalid cubemap reference point index')
        indices = manual_indices(document.game, point, keys) if named else ()
        if len(indices) > 32:
            raise ValueError('Cubemaps support at most 32 manual BSP references')
        prepared.append((float_position(point.position), indices, references))

    root = document.tag.root()
    rows = document.block(root, BLOCK)
    rows.clear()
    for point, (position, indices, references) in zip(points, prepared):
        row = rows[rows.add()]
        field = document.required_field(row, 'cubemap position')
        field.set(type(field.value)(*position))
        document.required_field(row, 'cubemap resolution').set(point.resolution)
        if not named:
            continue
        document.required_field(row, 'name').set(point.name)
        manual = document.required_field(row, 'manual bsp flags')
        if (manual_struct := manual.as_struct()) is None:
            manual.set(sum(1 << i for i in indices))
        else:
            refs = document.block(manual_struct, 'references block')
            for i in indices:
                document.set_reference(refs[refs.add()], 'structure design', keys[i])
            mask = (1 << len(indices)) - 1
            document.required_field(manual_struct, 'flags').set(mask if mask < 0x80000000 else mask - 0x100000000)
        refs = document.block(row, 'reference points')
        for ref_position, index in references:
            ref = refs[refs.add()]
            field = document.required_field(ref, 'reference point')
            field.set(type(field.value)(*ref_position))
            document.required_field(ref, 'point index').set(index)
    document.tag_has_changes = True


def stage(document, edit):
    if edit is None:
        return None
    before, after = edit
    current = read(document)
    if current != before and current != after:
        raise ValueError('Cubemap points changed on disk. Reload them before saving.')
    if current != after:
        write(document, after)
    return read(document)
