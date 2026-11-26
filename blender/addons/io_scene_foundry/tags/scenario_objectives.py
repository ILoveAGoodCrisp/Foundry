"""Read Reach objective hierarchies and their authored navigation geometry."""
from collections import defaultdict
from dataclasses import dataclass
from math import isfinite

from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_ai import authoring_restriction, block, reach_placement_targets, value
from . import scenario_objective_edits as edits
from . import scenario_reference_frames as reference_frames
from .scenario_navigation import point_ground_status


@dataclass(frozen=True)
class FramePoint:
    position: tuple
    frame: reference_frames.Frame | None = None

    def world(self, transforms):
        if self.frame is None:
            return self.position
        anchor = transforms.get(self.frame)
        return anchor.point(self.position, to_world=True) if anchor is not None else None


@dataclass(frozen=True)
class Area:
    name: str
    zone_name: str
    outline: tuple
    firing_points: tuple
    skipped_points: int
    firing_indices: tuple = ()
    ground: frozenset = frozenset()
    unbound: frozenset = frozenset()
    extrusion: float = 0.
    sink: float = 0.
    framed_outline: tuple = ()
    framed_points: tuple = ()


@dataclass(frozen=True)
class Zone:
    name: str
    areas: tuple
    unassigned_points: tuple
    skipped_points: int
    bounds: tuple
    giants: bool = False
    deleted: bool = False
    framed_unassigned: tuple = ()


@dataclass(frozen=True)
class AreaLink:
    zone: int
    area: int
    role: str

    @property
    def key(self):
        return self.zone, self.area


@dataclass(frozen=True)
class Condition:
    name: str
    source: str
    compile_state: str


@dataclass(frozen=True)
class Task:
    index: int
    name: str
    parent_row: int
    depth: int
    has_children: bool
    flags: tuple
    priority: int
    movement: str
    attitude: str
    unit_filter: str
    squad_group: str
    capacity: tuple
    max_bodies: int
    duration: float
    exhaustion_delay: float
    conditions: tuple
    areas: tuple


@dataclass(frozen=True)
class Objective:
    name: str
    zone: str
    tasks: tuple
    hierarchy_warning: str


@dataclass(frozen=True)
class Catalog:
    objectives: tuple
    areas: dict
    has_separate_ai_tags: bool
    revision: str
    draft: str
    squad_groups: tuple
    zones: tuple = ()
    placement_targets: tuple = ()
    bsps: tuple = ()
    squads: tuple = ()
    scripts: tuple = ()
    frames: tuple = ()


def task_order(rows, first):
    """Return (native index, parent display row, depth) in native sibling order."""
    ordered = []
    visited = set()
    pending = [(first, -1, 0)]
    while pending:
        index, parent_row, depth = pending.pop()
        if index == -1:
            continue
        if index in visited or not 0 <= index < len(rows):
            break
        task = rows[index]
        parent = ordered[parent_row][0] if parent_row >= 0 else -1
        if value(task, 'parent') != parent:
            break
        visited.add(index)
        pending.append((value(task, 'next_sibling', -1), parent_row, depth))
        pending.append((value(task, 'first_child', -1), len(ordered), depth + 1))
        ordered.append((index, parent_row, depth))
    else:
        if len(ordered) == len(rows):
            return ordered, ''
    return [(index, -1, 0) for index in range(len(rows))], 'Task hierarchy is incomplete. Showing native row order.'


def frame_point(position, index, frames, record=''):
    if index == -1:
        return FramePoint(tuple(position))
    if index < 0:
        return None
    try:
        if record:
            raw = bytes.fromhex(record)
            if len(raw) != 16:
                return None
            frame = reference_frames.Frame.decode(raw)
            frame.validate()
        else:
            frame = frames[index]
        if frame is not None:
            return FramePoint(tuple(position), frame)
    except (IndexError, ValueError):
        return None


def read_point(row, field, frames):
    position = value(row, field).to_array()
    if all(map(isfinite, position)):
        return frame_point(position, value(row, 'reference frame', -1), frames)


def read_areas(zones, keys, frames):
    """Resolve linked areas and group firing positions by their authored area index."""
    areas = {}
    by_zone = defaultdict(set)
    for zone, area in keys:
        if 0 <= zone < len(zones):
            by_zone[zone].add(area)
    for zone_index, needed in by_zone.items():
        zone = zones[zone_index]
        rows = block(zone, 'areas')
        points = defaultdict(list)
        skipped = defaultdict(int)
        for native_index, firing in enumerate(block(zone, 'firing positions')):
            index = value(firing, 'area', -1)
            if index not in needed:
                continue
            position = read_point(firing, 'position (local)', frames)
            if position is None:
                skipped[index] += 1
            else:
                points[index].append((native_index, position, point_ground_status(firing)))
        for index in sorted(needed):
            if not 0 <= index < len(rows):
                continue
            row = rows[index]
            outline = tuple(read_point(point, 'point', frames) for point in block(row, 'points'))
            if len(outline) < 3 or None in outline:
                outline = ()
            framed_outline = outline if any(p.frame is not None for p in outline) else ()
            world_outline = tuple(p.position for p in outline) if not framed_outline and value(row, 'manual reference frame', -1) == -1 else ()
            firing = points[index]
            world = [(i, p.position) for i, p, _ in firing if p.frame is None]
            areas[zone_index, index] = Area(value(row, 'name') or f'Area {index + 1}',
                                            value(zone, 'name') or f'Zone {zone_index + 1}',
                                            world_outline, tuple(p for _, p in world), skipped[index],
                                            tuple(i for i, _ in world),
                                            frozenset(i for i, _, bound in firing if bound is not None),
                                            frozenset(i for i, _, bound in firing if bound is False),
                                            value(row, 'extrusion'), value(row, 'sink'), framed_outline,
                                            tuple((i, p) for i, p, _ in firing if p.frame is not None))
    return areas


def read_zones(rows, areas, frames):
    zones = []
    for index, row in enumerate(rows):
        keys = tuple((index, i) for i in range(len(block(row, 'areas'))))
        unassigned, framed, skipped = [], [], 0
        for point in block(row, 'firing positions'):
            if 0 <= value(point, 'area', -1) < len(keys):
                continue
            position = read_point(point, 'position (local)', frames)
            if position is None:
                skipped += 1
            elif position.frame is not None:
                framed.append(position)
            else:
                unassigned.append(position.position)
        points = [p for key in keys for p in (*areas[key].outline, *areas[key].firing_points)] + unassigned
        bounds = tuple(tuple(fn(p[axis] for p in points) for axis in range(3)) for fn in (min, max)) if points else ()
        zones.append(Zone(value(row, 'name') or f'Zone {index + 1}', keys, tuple(unassigned), skipped, bounds,
                          row.field('flags').get_flag('giants zone'), framed_unassigned=tuple(framed)))
    return tuple(zones)


def read(path, tags_root):
    with read_only_tags(), ScenarioDocument(path, tags_root=tags_root, game='reach', must_exist=True) as document:
        return read_document(document)


def read_document(document):
    from . import scenario_objective_behaviour
    root = document.tag.root()
    zones = block(root, 'zones')
    groups = block(root, 'squad groups')
    objectives = []
    keys = set()
    for index, row in enumerate(block(root, 'ai objectives')):
        zone = value(row, 'zone index', -1)
        rows = block(row, 'tasks')
        order, warning = task_order(rows, value(row, 'first task index', -1))
        parents = {parent_row for _, parent_row, _ in order}
        tasks = []
        for display_row, (task_index, parent_row, depth) in enumerate(order):
            task = rows[task_index]
            links = tuple(AreaLink(value(link, 'zone', -1), value(link, 'area', -1), value(link, 'area type'))
                          for link in block(task, 'areas'))
            keys.update(link.key for link in links)
            conditions = tuple(Condition(value(condition, 'script name'), value(condition, 'script source'),
                                         value(condition, 'compile state'))
                               for condition in block(task, 'activation script'))
            group = value(task, 'Squad group filter', -1)
            group_name = value(groups[group], 'name') if 0 <= group < len(groups) else ''
            capacity = value(task, 'capacity')
            tasks.append(Task(
                task_index, value(task, 'name') or f'Task {task_index + 1}', parent_row, depth,
                display_row in parents, tuple(value(task, 'flags')), value(task, 'priority'),
                value(task, 'movement'), value(task, 'attitude'), value(task, 'filter'), group_name,
                (capacity.lower, capacity.upper), value(task, 'max body count'), value(task, 'maximum duration'),
                value(task, 'exhaustion delay'), conditions, links,
            ))
        zone_name = value(zones[zone], 'name') if 0 <= zone < len(zones) else ''
        objectives.append(Objective(value(row, 'name') or f'Objective {index + 1}', zone_name, tuple(tasks), warning))
    # The assignment picker needs unassigned areas as well as existing links.
    keys.update((zi, ai) for zi, zone in enumerate(zones) for ai in range(len(block(zone, 'areas'))))
    frames = []
    for frame in reference_frames.catalog(document):
        try:
            frame.validate()
        except ValueError:
            frame = None
        frames.append(frame)
    frames = tuple(frames)
    areas = read_areas(zones, keys, frames)
    return Catalog(tuple(objectives), areas, bool(authoring_restriction(document)),
                   edits.revision(document), edits.encode(edits.snapshot(document)),
                   tuple(value(row, 'name') or f'Group {i + 1}' for i, row in enumerate(groups)),
                   read_zones(zones, areas, frames), reach_placement_targets(root),
                   tuple(ref.ShortName if (ref := document.reference(row, 'structure bsp')) else f'BSP {i}'
                         for i, row in enumerate(block(root, 'structure bsps'))),
                   tuple(value(row, 'name') for row in block(root, 'squads')),
                   scenario_objective_behaviour.scripts(document), frames)
