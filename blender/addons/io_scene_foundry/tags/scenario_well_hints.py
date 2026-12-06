"""Ordered Reach AI wells, sector hint outlines and scenario cookie cutters."""
from dataclasses import dataclass
from math import isfinite

from . import scenario_reference_frames as frames
from .scenario_ai import authoring_restriction, block, value
from .scenario_jump_hints import HINTS, options, revision
from .scenario_navigation import set_normal, set_position


WELLS = 'well hints'
COOKIE = 'COOKIE'
COOKIE_ROWS = 'cookie cutters'
POINT_TYPES = 'user_hint_well_point_type_enum'
KINDS = ('WELL', 'GIANT', 'FLOOD', COOKIE)
COOKIE_LIMIT = 512


def native_rows(group, kind, *, create=False):
    if group is None:
        return ()
    if kind == 'WELL':
        return block(group, WELLS)
    if kind == COOKIE:
        return block(group, COOKIE_ROWS)
    label = kind.lower()
    parent = block(group, f'{label} hints')
    if len(parent) > 1:
        raise ValueError(f'This scenario has multiple {label} hint groups.')
    if not len(parent) and not create:
        return ()
    return block(parent[0] if len(parent) else parent[parent.add()], f'{label} sector hints')


def giant_sectors_at_xy(document, bsp, xy):
    """Query the saved giant navigation trees in a BSP at horizontal world coordinates."""
    from .scenario_floor_points import SurfaceLookup
    from .scenario_pathfinding import PATH_DATA

    if len(xy) != 2 or not all(isfinite(v) for v in xy):
        raise ValueError('Set the 3D cursor to a finite world position.')
    root = document.tag.root()
    if not 0 <= bsp < len(block(root, 'structure bsps')):
        raise ValueError('Assign a structure BSP to the selected point before checking its giant navigation.')
    graphs = block(root, PATH_DATA)
    if bsp >= len(graphs):
        return 0, ()
    graph = graphs[bsp]
    sector_count = len(block(graph, 'sectors'))
    roots = [value(row, 'bsp2d root') for row in block(graph, 'giant pathfinding data')]
    results = set()
    for ref in roots:
        if ref == -1:
            continue
        leaves = set(SurfaceLookup.projected_sectors(graph, ref, xy))
        if not leaves or any(i < -1 or i >= sector_count for i in leaves):
            raise ValueError('The saved giant navigation tree contains an invalid sector. Rebuild AI Navigation.')
        results.update(i for i in leaves if i >= 0)
    return sum(ref != -1 for ref in roots), tuple(sorted(results))


@dataclass(frozen=True)
class Saved:
    rows: list
    previous_revision: str
    revision: str
    frames: tuple


def catalog(document, template=()):
    groups = block(document.tag.root(), HINTS)
    if len(groups) > 1:
        raise ValueError('This scenario has multiple AI user hint blocks.')
    table = frames.catalog(document)
    group = groups[0] if len(groups) else None
    result = []
    for kind in KINDS:
        previous = [row for row in template if row['kind'] == kind]
        result.extend(read_shapes(native_rows(group, kind), kind, previous, table))
    return result


def cookie_cutters(document):
    groups = block(document.tag.root(), HINTS)
    if len(groups) > 1:
        raise ValueError('This scenario has multiple AI user hint blocks.')
    table = frames.catalog(document)
    return list(read_shapes(native_rows(groups[0] if len(groups) else None, COOKIE), COOKIE, (), table)), table


def read_shapes(native, kind, template, table):
    for i, row in enumerate(native):
        old = template[i] if i < len(template) else {}
        uid = old.get('id', f'{kind.lower()}:{i}')
        points = []
        for j, p in enumerate(block(row, 'points')):
            normal = value(p, 'normal')
            selector = value(p, 'reference frame')
            point_id = old['points'][j]['id'] if j < len(old.get('points', ())) else f'{uid}:point:{j}'
            points.append(dict(id=point_id, position=list(value(p, 'point').to_array()),
                               normal=[normal.yaw, normal.pitch], type=value(p, 'type') if kind == 'WELL' else '',
                               frame=selector, binding=frames.identity(table, selector), bsp=value(p, 'structure bsp')))
        bidirectional = kind == 'WELL' and row.field('flags').get_flag('bidirectional')
        shape = dict(id=uid, kind=kind, bidirectional=bidirectional, points=points)
        if kind == COOKIE:
            shape.update(z_height=value(row, 'z height'), z_sink=value(row, 'z sink'))
        yield shape


def ordered(rows, before, after, limit=1000):
    """Retain each existing native row, including its padding and unknown flags."""
    current = [row['id'] for row in before]
    desired = [row['id'] for row in after]
    if len(desired) > limit or len(set(desired)) != len(desired):
        raise ValueError(f'This hint block supports up to {limit} distinct entries.')
    remaining = set(desired)
    for i in reversed(range(len(current))):
        if current[i] not in remaining:
            rows.delete(i)
            current.pop(i)
    for at, uid in enumerate(desired):
        if uid not in current:
            rows.insert(at)
            current.insert(at, uid)
        elif current[at] != uid:
            index = current.index(uid)
            rows.move_element(index, at)
            current.insert(at, current.pop(index))


def point_frame(point, table):
    slot, identity = point['frame'], point['binding']
    if type(slot) is int:
        if slot == -1 and not identity:
            return None
        if frame := frames.draft_frame(slot):
            if frame.pack().hex() == identity:
                return frame
        elif slot >= 0 and identity and frames.identity(table, slot) == identity:
            return table[slot]
    raise ValueError('The point’s reference frame is unavailable. Choose a saved node or use world coordinates.')


def draft_frames(rows):
    for shape in rows:
        for point in shape['points']:
            if type(point['frame']) is int and point['frame'] >= frames.DRAFT_FRAME:
                yield point_frame(point, ())


def saved_frames(rows, table):
    for shape in rows:
        for point in shape['points']:
            slot, binding = point['frame'], point['binding']
            if type(slot) is int and binding and frames.identity(table, slot) == binding:
                yield table[slot]


def cookie_extents(shape):
    if not 3 <= len(shape['points']) <= 32:
        raise ValueError('A cookie cutter outline needs 3 to 32 points.')
    extents = shape['z_height'], shape['z_sink']
    if any(type(value) not in {int, float} or not isfinite(value) or value < 0 for value in extents):
        raise ValueError('Cookie cutter height and sink must be finite, nonnegative distances.')
    return extents


def validate_point(point, bsps):
    if (type(point['bsp']) is not int or not -1 <= point['bsp'] < bsps
            or len(point['position']) != 3 or len(point['normal']) != 2
            or not all(isfinite(v) for coords in (point['position'], point['normal']) for v in coords)):
        raise ValueError('Choose a valid structure BSP and finite hint coordinates.')


def stage(document, edit):
    if not edit:
        return None
    before, after = edit
    if before == after:
        return None
    restriction = authoring_restriction(document)
    if restriction:
        raise ValueError(restriction)
    current = catalog(document, before)
    if not any(shape['kind'] == COOKIE for rows in (before, after) for shape in rows):
        # Older Blender drafts never loaded this block. Preserve those rows
        # when saving a pending edit from another hint family.
        current = [shape for shape in current if shape['kind'] != COOKIE]
    if before != current:
        raise ValueError('The scenario hints or their node references changed. Reload the navigation hints.')
    root = document.tag.root()
    bsps, table = len(block(root, 'structure bsps')), frames.catalog(document)
    pending = set(draft_frames(after))
    additions = tuple(sorted(pending.difference(table), key=frames.draft_selector))
    if pending:
        frames.validate_placement_nodes(document, pending)
    if additions:
        table = frames.write_tail(document, table, table + additions)
    old_revision = revision(document)
    groups = block(root, HINTS)
    group = groups[0] if len(groups) else groups[groups.add()]
    if any(w['kind'] not in KINDS for w in after):
        raise ValueError('Choose a well, sector hint or cookie cutter.')
    for kind in KINDS:
        previous = [w for w in before if w['kind'] == kind]
        desired = [w for w in after if w['kind'] == kind]
        if previous != desired:
            native = native_rows(group, kind, create=bool(desired))
            write_shapes(native, kind, previous, desired, bsps, table)
    return Saved(catalog(document, after), old_revision, revision(document), table)


def write_shapes(native, kind, before, after, bsps, table):
    original = {w['id']: w for w in before}
    ordered(native, before, after, COOKIE_LIMIT if kind == COOKIE else 1000)
    for row, well in zip(native, after):
        old = original.get(well['id'], {})
        if well == old:
            continue
        if kind == 'WELL':
            row.field('flags').set_flag('bidirectional', well['bidirectional'])
        elif kind == COOKIE:
            height, sink = cookie_extents(well)
            row.field('z height').set(height)
            row.field('z sink').set(sink)
        points = block(row, 'points')
        old_points = {p['id']: p for p in old.get('points', ())}
        ordered(points, old.get('points', ()), well['points'], 1000 if kind == 'WELL' else 32)
        for target, p in zip(points, well['points']):
            if old_points.get(p['id']) == p:
                continue
            frame = point_frame(p, table)
            slot = p['frame']
            if frame is not None:
                frame.validate()
                if slot >= frames.DRAFT_FRAME:
                    slot = table.index(frame)
            validate_point(p, bsps)
            if kind == 'WELL' and p['type'] not in options(POINT_TYPES):
                raise ValueError('Choose a valid well point type.')
            set_position(target, 'point', p['position'])
            set_normal(target, p['normal'])
            if kind == 'WELL':
                target.field('type').set(p['type'])
            target.field('reference frame').set(slot)
            target.field('structure bsp').set(p['bsp'])
