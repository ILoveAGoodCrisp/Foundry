"""Reach scenario airprobes and their named object lighting assignments."""
from collections import Counter
from dataclasses import dataclass, replace
from math import isfinite
from pathlib import Path, PureWindowsPath
import struct

from .backend import TagDocument
from .scenario_markers import block_definition
from .scenario_objects import bsp_references, native_field, object_identifier, object_types
from .scenario_resources import _references


BLOCK = 'airprobes'
MARKER = '_connected_geometry_marker_type_airprobe'
LIGHTING = '.new_cinematic_lighting'
LIGHTING_GROUP = 0x6e636c74  # nclt


@dataclass(frozen=True)
class Point:
    index: int
    name: str
    position: tuple[float, float, float]
    bsp_mask: int = 0
    lighting: str = ''


@dataclass(frozen=True)
class Edit:
    before: tuple[Point, ...]
    after: tuple[Point, ...]


def reference_path(reference):
    return PureWindowsPath(reference.RelativePathWithExtension).as_posix() if reference else ''


def read(document):
    points = []
    for index, row in enumerate(document.block(document.tag.root(), BLOCK)):
        pos = tuple(document.value(row, 'airprobe position').to_array())
        if not all(map(isfinite, pos)):
            raise ValueError(f'Airprobe {index} has a non-finite position.')
        points.append(Point(index, str(document.value(row, 'airprobe name') or ''), pos,
                            document.value(row, 'manual bsp flags') & 0xffff,
                            reference_path(document.reference(row, 'manual lighting'))))
    return tuple(points)


def position(point):
    try:
        values = struct.unpack('<3f', struct.pack('<3f', *point))
    except (OverflowError, struct.error) as exc:
        raise ValueError('Invalid airprobe position.') from exc
    if not all(map(isfinite, values)):
        raise ValueError('Invalid airprobe position.')
    return values


def lighting_path(value):
    path = PureWindowsPath(value)
    if path.anchor or '..' in path.parts or path.suffix.casefold() != LIGHTING:
        raise ValueError(f'Choose a {LIGHTING} tag relative to this project.')
    return path


def validate(document, edit):
    actual = read(document)
    if actual != edit.before:
        raise ValueError('Airprobes changed on disk. Reload the lighting probe editor.')
    if len(edit.after) > block_definition('reach', BLOCK)['max_count']:
        raise ValueError('Reach supports at most 512 scenario airprobes.')
    allowed = sum(1 << i for i, ref in enumerate(bsp_references(document)) if ref is not None)
    prepared = []
    overrides = set()
    for point in edit.after:
        if not -1 <= point.index < len(actual):
            raise ValueError('An airprobe no longer has a valid original row.')
        previous = actual[point.index] if point.index >= 0 else None
        if '\0' in point.name or len(point.name.encode('utf-8')) > 255:
            raise ValueError('Use an airprobe name of up to 255 UTF-8 bytes.')
        grandfathered = previous.bsp_mask if previous is not None else 0
        if not 0 <= point.bsp_mask <= 0xffff or point.bsp_mask & ~(allowed | grandfathered):
            raise ValueError(f'{point.name or "Airprobe"} uses an unassigned BSP slot.')
        if point.lighting and (previous is None or point.lighting != previous.lighting):
            tag = lighting_path(point.lighting)
            if tag not in overrides:
                source = Path(document.tags_root).joinpath(*tag.parts)
                if not source.is_file():
                    raise ValueError(f'Missing airprobe lighting tag {tag.as_posix()}.')
                if document.api.TagFile.read(source).group_tag != 'nclt':
                    raise ValueError(f'{tag.as_posix()} is not a Reach cinematic lighting tag.')
                overrides.add(tag)
            point = replace(point, lighting=tag.as_posix())
        prepared.append(replace(point, position=position(point.position)))
    return tuple(prepared)


def stage(document, edit):
    if edit is None:
        return None
    points = validate(document, edit)
    rows = document.block(document.tag.root(), BLOCK)
    if tuple(point.index for point in points) != tuple(range(len(rows))):
        snapshots = [rows.snapshot(i) for i in range(len(rows))]
        rows.clear()
        for point in points:
            if point.index >= 0:
                rows.paste(len(rows), snapshots[point.index])
            else:
                rows.add()
    for i, point in enumerate(points):
        previous = edit.before[point.index] if point.index >= 0 else None
        if previous == point:
            continue
        row = rows[i]
        target = row.field('airprobe position')
        target.set(type(target.value)(*point.position))
        row.field('airprobe name').set(point.name)
        row.field('manual bsp flags').set(point.bsp_mask)
        if previous is None or previous.lighting != point.lighting:
            value = (LIGHTING_GROUP, str(PureWindowsPath(point.lighting).with_suffix(''))) if point.lighting else None
            row.field('manual lighting').set(value)
    return tuple(replace(point, index=i) for i, point in enumerate(points))


class AirprobeInUse(ValueError):
    pass


def check_named_users(document, edit, staged, *, live_placements=None):
    """Duplicate probes may share a name. Preserve any name still used by objects."""
    removed = {p.name for p in edit.before if p.name} - {p.name for p in edit.after}
    if not removed:
        return

    assignment = ('object data', 'light airprobe name')
    if live_placements is not None:
        for placement in live_placements.values():
            name = placement.options.get(assignment)
            if name in removed:
                raise AirprobeInUse(f'{placement.name or placement.block} still uses airprobe {name!r}. '
                                    'Change its lighting assignment or retain a probe with that name.')

    def check(owner):
        root = owner.tag.root()
        for block, *_ in object_types('reach'):
            field = root.field(block)
            if field is None:
                continue
            rows = field.as_block()
            id_counts = None
            for index, row in enumerate(rows):
                setting = native_field(row, assignment, required=False)
                if setting is None or setting.value not in removed:
                    continue
                if owner is document and live_placements is not None:
                    identifier = object_identifier(row)
                    placement = live_placements.get(identifier.encode()) if identifier else None
                    if placement and placement.block == block and assignment in placement.options:
                        if id_counts is None:
                            id_counts = Counter(obj.key for r in rows if (obj := object_identifier(r)))
                        if id_counts[identifier.key] == 1:
                            continue  # This unique object's live assignment supersedes the saved one.
                raise AirprobeInUse(f'{owner.system_path.name}, {block} {index}, still uses airprobe {setting.value!r}. '
                                    'Change its lighting assignment or retain a probe with that name.')

    check(document)
    for reference, _ in _references(document):
        path = (document.tags_root / reference.RelativePathWithExtension).resolve()
        if path in staged:
            check(staged[path])
        else:
            with TagDocument(path, tags_root=path.parent, game='reach', must_exist=True) as resource:
                check(resource)
