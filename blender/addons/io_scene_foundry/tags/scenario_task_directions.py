"""Reach AI task direction polylines in authored sequence."""
from math import isfinite

from . import scenario_reference_frames as frames
from .scenario_reference_frames import identity
from .scenario_ai import block, value


def read(task, table):
    groups = block(task, 'direction')
    if not len(groups):
        return None
    points = []
    for row in block(groups[0], 'points'):
        frame = value(row, 'reference frame0')
        points.append(dict(position=list(value(row, 'point0').to_array()), frame=frame,
                           binding=identity(table, frame), bsp=value(row, 'structure bsp0')))
    return points


def frame_binding(point, table):
    index = point['frame']
    if type(index) is not int or index < -1:
        raise ValueError('Choose a valid task direction reference frame.')
    frame = frames.draft_frame(index)
    if frame is not None:
        if point['binding'] == frame.pack().hex():
            return frame
    elif index == -1 and not point['binding']:
        return None
    elif 0 <= index < len(table) and point['binding'] and point['binding'] == identity(table, index):
        return table[index]
    raise ValueError('The task direction reference frame changed. Choose its anchor again.')


def draft_points(objectives):
    for objective in objectives:
        if objective.get('deleted'):
            continue
        for task in objective['tasks']:
            if not task.get('deleted'):
                yield from task.get('directions') or ()


def draft_frames(objectives):
    return (frame_binding(point, ()) for point in draft_points(objectives) if point['frame'] >= frames.DRAFT_FRAME)


def direction_rows(document, objectives):
    """Yield staged point rows for existing consumers, excluding pending deletions."""
    for objective, data in zip(block(document.tag.root(), 'ai objectives'), objectives):
        if data.get('deleted'):
            continue
        for task, draft in zip(block(objective, 'tasks'), data['tasks']):
            groups = block(task, 'direction')
            if not draft.get('deleted') and len(groups):
                yield from block(groups[0], 'points')


def stable_directions(objectives):
    """Compare saved snapshots by their node binding when file indices change."""
    for objective in objectives:
        for task in objective['tasks']:
            for point in task.get('directions') or ():
                if point['frame'] >= 0 and point['binding']:
                    point['frame'] = 0
    return objectives


def patch(document, task, points):
    from .scenario_navigation import set_position

    groups = block(task, 'direction')
    if len(groups) > 1:
        raise ValueError('This task has more than one direction block.')
    if points is None:
        groups.clear()
        return
    if len(points) > 8:
        raise ValueError('A Reach task direction can have at most eight points.')
    bsps = block(document.tag.root(), 'structure bsps')
    table = frames.catalog(document)
    previous = read(task, table) or []
    selectors = []
    for i, point in enumerate(points):
        if i < len(previous) and previous[i] == point:
            selectors.append(point['frame'])
            continue
        if len(point['position']) != 3 or not all(isfinite(x) for x in point['position']):
            raise ValueError('Task direction coordinates must be finite.')
        frame, bsp = frame_binding(point, table), point['bsp']
        if frame:
            frame.validate()
        if type(bsp) is not int or not -1 <= bsp < len(bsps):
            raise ValueError('Choose an existing structure BSP or None for this direction point.')
        if frame is not None and point['frame'] >= frames.DRAFT_FRAME:
            frames.validate_placement_nodes(document, (frame,))
            selectors.append(frames.ensure(document, frame))
        else:
            selectors.append(point['frame'])
    group = groups[0] if len(groups) else groups[groups.add()]
    rows = block(group, 'points')
    while len(rows) > len(points):
        rows.delete(len(rows)-1)
    for i, (point, selector) in enumerate(zip(points, selectors, strict=True)):
        if i < len(previous) and previous[i] == point:
            continue
        row = rows[i] if i < len(rows) else rows[rows.add()]
        set_position(row, 'point0', point['position'])
        row.field('reference frame0').set(selector)
        row.field('structure bsp0').set(point['bsp'])
