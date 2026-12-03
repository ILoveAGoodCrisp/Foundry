"""Edit Reach AI navigation in the coordinate space stored by the tag."""
from dataclasses import dataclass, field
from math import isfinite, pi
import re
from struct import pack, unpack

from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_ai import authoring_restriction, block, value
from .scenario_objective_edits import revision
from .scenario_sectors import TriggerSector, signed_area, validate as validate_sector
from . import scenario_reference_frames as frames


AREA_FLAGS = ('vehicle area', 'turret deployment area')
AREA_VALUES = ('extrusion', 'sink')
GENERATION_PRESETS = ('High Density', 'Medium Density', 'Low Density', 'High Density Vehicle',
                      'Medium Density Vehicle', 'Airborne', 'Engineer', 'Dogfight', 'Dropship', 'Orbital')
GENERATION_FLAGS = ('exclude cover', 'ignore existing', 'generate radial', "don't stagger",
                    'airborne', 'airborne stagger', 'continue casting')
GENERATION_ANGLES = ('grid orientation', 'firing point orientation')
GENERATION_DISTANCES = ('spacing', 'too close distance', 'airborne spacing', 'min cover length',
                        'cover spacing', 'cover offset distance')
GENERATION_DEFAULTS = {'preset': 0, **dict.fromkeys(GENERATION_FLAGS, False),
                       **dict.fromkeys((*GENERATION_ANGLES, *GENERATION_DISTANCES), 0.),
                       'spacing': 1.5, 'airborne spacing': 1.5, 'too close distance': .5}
GENERATION_FIELDS = {'preset', 'flags', *GENERATION_ANGLES, *GENERATION_DISTANCES}
# Reach Sapien's area generation preset table, in enum order. Distances
# follow the tag layout here: ground, airborne, minimum cover, cover spacing,
# cover offset, then clearance. The preset leaves angles and heights alone.
GENERATION_PRESET_VALUES = (
    (False, 0x02, 1., 1., .2, .7, .25, .5),    # High Density
    (False, 0x02, 1.5, 1., .2, 1.2, .25, .5),  # Medium Density
    (False, 0x02, 2., 1., .5, 1.5, .25, .5),   # Low Density
    (True, 0x03, 2., 1., .5, 1.5, .25, .5),    # High Density Vehicle
    (True, 0x03, 4., 1., .5, 1.5, .25, .5),    # Medium Density Vehicle
    (False, 0x3a, 2., 1., .2, .7, .25, .5),    # Airborne
    (False, 0x3a, 1., 1., .2, .7, .25, .5),    # Engineer
    (True, 0x3b, 10., 5., .2, .7, .25, .5),    # Dogfight
    (True, 0x3b, 15., 10., .2, .7, .25, .5),   # Dropship
    (True, 0x3b, 30., 30., .2, .7, .25, .5),   # Orbital
)
POINT_FLAGS = ('open', 'partial', 'closed', 'mobile', 'wall lean', 'perch', 'ground point', 'dynamic cover point')
POSTURES = ('corner_left', 'corner_right', 'bunker', 'bunker high', 'bunker low')
ZONE_FLAG = 'giants zone'
MAX_FIRING_POINTS = 2048
MAX_OUTLINE_VERTICES = 32
NEW_POINT = re.compile(r'new:[0-9a-f]{32}').fullmatch


@dataclass(frozen=True)
class Edit:
    revision: str
    changes: dict


@dataclass(frozen=True)
class MovingGroundPoint:
    frame: frames.Frame
    position: tuple
    previous_bsp: int
    previous_cluster: int
    exact: bool = False
    area_bsp: int = -1


@dataclass(frozen=True)
class WorldGroundPoint:
    position: tuple
    bsp: int
    exact: bool = False


def moving_ground_request(document, row, target, position, area_bsp):
    previous = value(row, 'reference frame')
    same_node = previous >= 0 and target.same_node(at(frames.catalog(document), previous))
    return MovingGroundPoint(target, position, value(row, 'bsp index') if same_node else -1,
                             value(row, 'cluster index') if same_node else -1, area_bsp=area_bsp)


@dataclass(frozen=True)
class Saved:
    revision: str
    changes: dict
    geometry_changed: bool
    point_indices: dict = field(default_factory=dict)
    pending_areas: frozenset | None = None
    ground_status: dict = field(default_factory=dict)
    zone_indices: dict = field(default_factory=dict)
    area_indices: dict = field(default_factory=dict)
    catalog: object = None
    frame_indices: dict = field(default_factory=dict)
    attachment_counts: tuple[int, int] | None = None

    @property
    def count(self):
        return len(self.changes)


def flags(row, field, names):
    return {name: row.field(field).get_flag(name) for name in names}


def generation_settings(area):
    return {'preset': area.field('preset').options().current,
            **{name: value(area, name) for name in (*GENERATION_ANGLES, *GENERATION_DISTANCES)},
            **flags(area, 'flags', GENERATION_FLAGS)}


def generation_preset(index):
    if type(index) is not int or not 0 <= index < len(GENERATION_PRESET_VALUES):
        raise ValueError('Choose a Reach firing-point generation preset.')
    vehicle, mask, *distances = GENERATION_PRESET_VALUES[index]
    names = ('spacing', 'airborne spacing', 'min cover length', 'cover spacing', 'cover offset distance', 'too close distance')
    settings = dict(zip(names, map(f32, distances)))
    settings.update((name, bool(mask & (1 << bit))) for bit, name in enumerate(GENERATION_FLAGS))
    return settings, vehicle


def set_generation_settings(area, settings):
    if type(settings) is not dict or settings.keys() - GENERATION_DEFAULTS.keys():
        raise ValueError('Invalid AI firing-point generation settings.')
    for name, setting in settings.items():
        if name == 'preset':
            if type(setting) is not int or not 0 <= setting < len(GENERATION_PRESETS):
                raise ValueError('Choose a Reach firing-point generation preset.')
            area.field(name).set(setting)
        elif name in GENERATION_FLAGS:
            set_flags(area, 'flags', {name: setting}, GENERATION_FLAGS)
        else:
            area.field(name).set(f32(setting))


def local_position(row, name):
    position = list(value(row, name).to_array())
    return position if all(map(isfinite, position)) else None


def world_position(row, name):
    return local_position(row, name) if value(row, 'reference frame') == -1 else None


def point_ground_status(row):
    if not row.field('flags').get_flag('ground point'):
        return None
    return value(row, 'bsp index') >= 0 and value(row, 'sector index') >= 0


def ground_status(document, selected_zones=None):
    status = {}
    for zone_index, zone in enumerate(block(document.tag.root(), 'zones')):
        if selected_zones is not None and zone_index not in selected_zones:
            continue
        areas = tuple((set(), set()) for _ in block(zone, 'areas'))
        for index, point in enumerate(block(zone, 'firing positions')):
            area = value(point, 'area')
            if not 0 <= area < len(areas):
                continue
            bound = point_ground_status(point)
            if bound is not None:
                areas[area][0].add(index)
                if not bound:
                    areas[area][1].add(index)
        status.update(((zone_index, i), (frozenset(ground), frozenset(unbound)))
                      for i, (ground, unbound) in enumerate(areas))
    return status


def area_snapshot(zone, index):
    area = at(block(zone, 'areas'), index)
    outline_rows = block(area, 'points')
    vertices = outline_rows_snapshot(outline_rows)
    references = {row['reference'] for row in vertices}
    uniform = len(references) == 1
    outline = [row['position'] for row in vertices] if uniform else []
    points = {}
    for i, row in enumerate(block(zone, 'firing positions')):
        if value(row, 'area') != index:
            continue
        position = local_position(row, 'position (local)')
        facing = value(row, 'facing')
        reference = value(row, 'reference frame')
        if reference >= -1 and position is not None and isfinite(facing):
            points[str(i)] = dict(position=position, facing=facing, flags=flags(row, 'flags', POINT_FLAGS),
                                  postures=flags(row, 'posture flags', POSTURES),
                                  reference=reference,
                                  bound=point_ground_status(row),
                                  normal=normal_angles(row),
                                  generated=row.field('flags').get_flag('automatically generated'))
    return dict(name=value(area, 'name') or f'Area {index + 1}', outline=outline, points=points,
                outline_reference=next(iter(references)) if outline else -1,
                outline_normals=[row['normal'] for row in vertices] if outline else [],
                outline_bsps=[row['bsp'] for row in vertices] if outline else [],
                outline_vertices=vertices if not uniform else [],
                mixed_outline=len(references) > 1,
                bsp=value(area, 'bsp index'),
                manual_reference=value(area, 'manual reference frame'),
                generation=generation_settings(area),
                properties={**flags(area, 'area flags', AREA_FLAGS), **{name: value(area, name) for name in AREA_VALUES}})


def check_revision(document, expected, current):
    if not expected or expected != current:
        raise ValueError('AI navigation changed on disk. Keep a copy of your blend and reload the scenario before editing the new tag.')
    restriction = authoring_restriction(document)
    if restriction:
        raise ValueError(restriction + ' Navigation is available as reference geometry only.')


def read_area(path, root, expected, zone, area):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        check_revision(document, expected, revision(document))
        zones = block(document.tag.root(), 'zones')
        snapshot = area_snapshot(at(zones, zone), area)
        indices = {point['reference'] for point in snapshot['points'].values()} | {snapshot['outline_reference']}
        indices.update(vertex['reference'] for vertex in snapshot['outline_vertices'])
        rows = block(document.tag.root(), 'reference frames')
        snapshot['frames'] = {str(i): frames.Frame.decode(rows[i].raw).pack().hex()
                              for i in sorted(indices) if 0 <= i < len(rows)}
        return snapshot


def read_generation(path, root, expected, key):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        check_revision(document, expected, revision(document))
        zone = at(block(document.tag.root(), 'zones'), key[0])
        return generation_settings(at(block(zone, 'areas'), key[1]))


def at(rows, index):
    if not 0 <= index < len(rows):
        raise ValueError('An AI navigation row no longer exists. Reload the scenario.')
    return rows[index]


def f32(number):
    if type(number) not in (int, float) or not isfinite(number) or abs(number) > 3.4028234e38:
        raise ValueError('AI navigation needs finite 32-bit values.')
    return unpack('<f', pack('<f', number))[0]


def vector(position):
    if len(position) != 3:
        raise ValueError('An AI navigation position needs three coordinates.')
    return [f32(v) for v in position]


def normal_angles(row):
    normal = value(row, 'normal')
    angles = [normal.yaw, normal.pitch]
    return angles if all(map(isfinite, angles)) else None


def outline_rows_snapshot(rows):
    vertices = [dict(position=local_position(row, 'point'), reference=value(row, 'reference frame'),
                     normal=normal_angles(row), bsp=value(row, 'structure bsp')) for row in rows]
    if (not 3 <= len(vertices) <= MAX_OUTLINE_VERTICES
            or any(v['position'] is None or v['reference'] < -1 for v in vertices)):
        return []
    return vertices


def outline_vertex_data(snapshot):
    if snapshot.get('outline_vertices'):
        return snapshot['outline_vertices']
    outline = snapshot['outline']
    reference = snapshot.get('outline_reference', -1)
    normals, bsps = snapshot.get('outline_normals', ()), snapshot.get('outline_bsps', ())
    return [dict(position=p, reference=reference, normal=normals[i] if i < len(normals) else [0., f32(pi / 2)],
                 bsp=bsps[i] if i < len(bsps) else snapshot.get('bsp', -1)) for i, p in enumerate(outline)]


def set_normal(row, angles):
    if not isinstance(angles, (list, tuple)) or len(angles) != 2:
        raise ValueError('Each AI navigation surface normal needs two angles.')
    yaw, pitch = map(f32, angles)
    if abs(yaw) > f32(pi) or abs(pitch) > f32(pi / 2):
        raise ValueError('Invalid AI navigation surface normal.')
    field = row.field('normal')
    field.set(type(field.value)(yaw, pitch))


def binding_frame(binding):
    raw = bytes.fromhex(binding['record'])
    if len(raw) != 16:
        raise ValueError('Invalid AI navigation reference-frame record.')
    return frames.Frame.decode(raw)


def checked_frame(document, binding, resolved):
    index = binding['index']
    if index == -1 and binding['record'] == '':
        return index
    if type(index) is not int or index < 0:
        raise ValueError('Invalid AI navigation reference-frame index.')
    expected = binding_frame(binding)
    if index >= frames.MAX_FRAMES:
        target = frames.ensure(document, expected)
        if resolved.setdefault(index, target) != target:
            raise ValueError('An unsaved AI navigation frame identifies two different anchors.')
        return target
    rows = block(document.tag.root(), frames.BLOCK)
    if index >= len(rows):
        raise ValueError('The chosen AI navigation frame is no longer in the scenario tag.')
    if expected != frames.Frame.decode(rows[index].raw):
        raise ValueError('The chosen AI navigation frame has changed. Reopen the area and select the frame again.')
    expected.validate()
    return index


def set_position(row, name, position):
    field = row.field(name)
    field.set(type(field.value)(*position))


def set_flags(row, field, changes, allowed):
    for name, enabled in changes.items():
        if name not in allowed or type(enabled) is not bool:
            raise ValueError(f'Unsupported AI navigation flag: {name}.')
        row.field(field).set_flag(name, enabled)


def validate_outline(name, before, positions):
    points = tuple(tuple(vector(p)) for p in positions)
    validate_sector(TriggerSector(0, name, (0, 0, 0), (1, 0, 0), (0, 0, 1), points, 1, 0))
    if before and signed_area(before) * signed_area(points) < 0:
        raise ValueError(f'{name}: keep the original outline winding.')


def patch_outline(area, positions, binding=None):
    points = block(area, 'points')
    before = [local_position(p, 'point') for p in points]
    references = {value(row, 'reference frame') for row in points}
    if len(references) > 1 or None in before:
        raise ValueError('An editable AI area outline must use one shared coordinate space.')
    reference = next(iter(references), -1)
    new_reference = binding['index'] if binding else reference
    validate_outline(value(area, 'name'), before if new_reference == reference else (), positions)
    if len(before) == len(positions):
        for point, position in zip(points, positions):
            set_position(point, 'point', vector(position))
    else:
        originals = {tuple(position): points.snapshot(i) for i, position in enumerate(before)}
        points.clear()
        for position in positions:
            old = originals.get(tuple(position))
            row = points[points.paste(len(points), old) if old is not None else points.add()]
            set_position(row, 'point', vector(position))
            if old is None:
                row.field('reference frame').set(reference)
                row.field('structure bsp').set(value(area, 'bsp index'))
                set_normal(row, (0, pi / 2))
    if binding:
        normals = binding['normals']
        if len(normals) != len(positions):
            raise ValueError('The rebased area outline has the wrong number of surface normals.')
        for row, normal in zip(points, normals):
            row.field('reference frame').set(new_reference)
            set_normal(row, normal)
        area.field('manual reference frame').set(new_reference)
    # The task connectivity cache depends on these outlines; invalidated in stage.


def patch_outline_vertices(document, area, vertices, resolved_frames):
    if not 3 <= len(vertices) <= MAX_OUTLINE_VERTICES:
        raise ValueError('An AI area outline needs 3–32 vertices.')
    rows = block(area, 'points')
    before = outline_rows_snapshot(rows)
    if not before:
        raise ValueError('The original AI area has no editable outline.')
    checked = []
    for vertex in vertices:
        if set(vertex) != {'position', 'normal', 'bsp', 'reference', 'record'}:
            raise ValueError('Invalid AI area outline vertex.')
        reference = checked_frame(document, {'index': vertex['reference'], 'record': vertex['record']}, resolved_frames)
        bsp = vertex['bsp']
        if type(bsp) is not int or not -1 <= bsp < len(block(document.tag.root(), 'structure bsps')):
            raise ValueError('Choose a valid structure BSP for each outline vertex.')
        checked.append((vector(vertex['position']), reference, bsp, vertex['normal']))
    references = {reference for _, reference, _, _ in checked}
    old_references = {v['reference'] for v in before}
    if len(references) == 1:
        previous = [v['position'] for v in before] if old_references == references else ()
        validate_outline(value(area, 'name'), previous, [p for p, _, _, _ in checked])
    while len(rows) > len(checked):
        rows.delete(len(rows) - 1)
    while len(rows) < len(checked):
        rows.add()
    for row, (position, reference, bsp, normal) in zip(rows, checked):
        set_position(row, 'point', position)
        row.field('reference frame').set(reference)
        row.field('structure bsp').set(bsp)
        set_normal(row, normal)
    manual = value(area, 'manual reference frame')
    if manual != -1 and old_references == {manual} and references != old_references:
        area.field('manual reference frame').set(next(iter(references)) if len(references) == 1 else -1)


def patch_firing_point(row, patch):
    if 'position' in patch:
        set_position(row, 'position (local)', vector(patch['position']))
    if 'facing' in patch:
        facing = f32(patch['facing'])
        if abs(facing) > f32(pi):
            raise ValueError('Firing point facing must be between −180° and 180°.')
        row.field('facing').set(facing)
    set_flags(row, 'flags', patch.get('flags', {}), POINT_FLAGS)
    set_flags(row, 'posture flags', patch.get('postures', {}), POSTURES)


def point_snapshot_after(snapshot, change, indices, frame_indices=None):
    """Rebind the active Blender editor to the row numbers written to disk."""
    result = {**snapshot, 'outline': change.get('outline', snapshot['outline']),
              'properties': {**snapshot['properties'], **change.get('properties', {})}, 'points': {}}
    if 'generation' in snapshot or 'generation' in change:
        result['generation'] = {**snapshot.get('generation', {}), **change.get('generation', {})}
    result['frames'] = dict(snapshot.get('frames', {}))
    frame_indices = frame_indices or {}
    if 'outline' in change and len(result['outline']) != len(snapshot['outline']):
        previous = {tuple(v['position']): v for v in outline_vertex_data(snapshot)}
        rows = [previous.get(tuple(position), {}) for position in result['outline']]
        result['outline_normals'] = [v.get('normal', [0., f32(pi / 2)]) for v in rows]
        result['outline_bsps'] = [v.get('bsp', snapshot.get('bsp', -1)) for v in rows]
    if vertices := change.get('outline_vertices'):
        vertices = [dict(v, reference=frame_indices.get(v['reference'], v['reference'])) for v in vertices]
        references = {v['reference'] for v in vertices}
        old_reference = snapshot.get('outline_reference', -1)
        common = len(references) == 1
        reference = next(iter(references)) if common else -1
        manual = snapshot.get('manual_reference', -1)
        if manual != -1 and old_reference == manual:
            manual = reference
        result.update(outline_vertices=vertices, outline=[v['position'] for v in vertices] if common else [],
                      outline_reference=reference, manual_reference=manual, mixed_outline=not common)
        for v in vertices:
            if v['reference'] >= 0:
                result['frames'][str(v['reference'])] = v['record']
    if frame := change.get('outline_frame'):
        reference = frame_indices.get(frame['index'], frame['index'])
        result.update(outline_reference=reference, manual_reference=reference, outline_normals=frame['normals'])
        if reference >= 0:
            result['frames'][str(reference)] = frame['record']
    removed = set(change.get('removed', ()))
    for key, point in snapshot['points'].items():
        if key in removed:
            continue
        patch = change.get('points', {}).get(key, {})
        result['points'][indices.get(key, key)] = {
            **point, **patch, 'flags': {**point['flags'], **patch.get('flags', {})},
            'postures': {**point['postures'], **patch.get('postures', {})},
        }
        if frame := patch.get('frame'):
            point = result['points'][indices.get(key, key)]
            point.pop('frame')
            reference = frame_indices.get(frame['index'], frame['index'])
            point.update(reference=reference, normal=frame['normal'])
            if reference >= 0:
                result['frames'][str(reference)] = frame['record']
    for key, point in change.get('added', {}).items():
        entry = {name: point[name] for name in ('position', 'facing', 'flags', 'postures', 'normal')}
        entry['generated'] = point.get('generated', False)
        entry['reference'] = -1
        if frame := point.get('frame'):
            reference = frame_indices.get(frame['index'], frame['index'])
            entry.update(reference=reference, bound=True if point['flags']['ground point'] else None)
            result['frames'][str(reference)] = frame['record']
        result['points'][indices[key]] = entry
    return result


def frame_bindings(changes):
    for key, change in changes.items():
        if change.get('delete') or changes.get(key.split(':')[0], {}).get('delete'):
            continue
        if binding := change.get('outline_frame'):
            yield binding
        for vertex in change.get('outline_vertices', ()):
            yield {'index': vertex['reference'], 'record': vertex['record']}
        for group in ('points', 'added'):
            for point in change.get(group, {}).values():
                if binding := point.get('frame'):
                    yield binding


def shape_changes(changes):
    return {key for key, change in changes.items() if ':' in key and (
        'outline' in change or 'outline_vertices' in change or 'create' in change or set(change.get('properties', ())) & set(AREA_VALUES))
            and not change.get('delete') and not changes.get(key.split(':')[0], {}).get('delete')}


def firing_changes(changes):
    for key, change in changes.items():
        if ':' not in key or change.get('delete') or changes.get(key.split(':')[0], {}).get('delete'):
            continue
        points = list(change.get('added', ()))
        points.extend(index for index, patch in change.get('points', {}).items()
                      if 'position' in patch or 'ground point' in patch.get('flags', {}))
        if points or change.get('removed'):
            yield key, points


def update_firing_rows(zone, changes, bound_points):
    firing = block(zone, 'firing positions')
    areas = block(zone, 'areas')
    removed = {int(key) for _, change in changes for key in change.get('removed', ())}
    additions = {area: change['added'] for area, change in changes if change.get('added')}
    if len(firing) - len(removed) + sum(map(len, additions.values())) > MAX_FIRING_POINTS:
        raise ValueError(f'{value(zone, "name")}: a zone supports up to {MAX_FIRING_POINTS} firing points.')
    order = [(str(i), value(row, 'area')) for i, row in enumerate(firing) if i not in removed]
    for index in sorted(removed, reverse=True):
        firing.delete(index)
    for area_index, new_points in additions.items():
        # Keep each area's rows adjacent and retain the order of every existing row.
        end = max((i + 1 for i, (_, area) in enumerate(order) if area == area_index), default=len(order))
        for key, point in new_points.items():
            firing.insert(end)
            row = firing[end]
            row.field('area').set(area_index)
            row.field('structure bsp').set(value(areas[area_index], 'bsp index'))
            for name in ('reference frame', 'cluster index', 'bsp index', 'sector index'):
                row.field(name).set(-1)
            set_normal(row, point['normal'])
            patch_firing_point(row, point)
            if item := bound_points.get((area_index, key)):
                from .scenario_floor_points import attach_point
                reference, attachment = item
                row.field('reference frame').set(reference)
                if attachment is not None:
                    row.field('structure bsp').set(-1)
                    attach_point(row, attachment)
            row.field('flags').set_flag('automatically generated', point.get('generated', False))
            order.insert(end, (key, area_index))
            end += 1
    recount_firing_rows(zone)
    return {key: str(index) for index, (key, _) in enumerate(order)}


def recount_firing_rows(zone):
    groups = {}
    for index, point in enumerate(block(zone, 'firing positions')):
        groups.setdefault(value(point, 'area'), []).append(index)
    for area_index, area in enumerate(block(zone, 'areas')):
        indices = groups.get(area_index, ())
        if indices and indices[-1] - indices[0] + 1 != len(indices):
            raise ValueError('This zone has noncontiguous firing-point groups.')
        area.field('runtime starting index').set(indices[0] if indices else -1)
        area.field('runtime count').set(len(indices))


def stage(document, edit, baseline_revision, *, prepared=False, defer_compaction=False, bind_ground=None, deferred_ground=None):
    if edit is None or not edit.changes:
        return None
    check_revision(document, edit.revision, baseline_revision)
    from . import scenario_navigation_structure as structure
    if not prepared:
        structure.prepare(document, edit.changes)
    structure.validate_names(document, edit.changes)
    zones = block(document.tag.root(), 'zones')
    geometry_changed = False
    structural = {}
    bound_points = {}
    resolved_frames = {}

    def ground_binding(area_key, point_key, request, error):
        if deferred_ground is not None:
            # The offline writer resolves these against the final placement
            # and pathfinding blocks, after structural edits in the same save.
            deferred_ground[area_key, point_key] = request
            return None
        attachment = bind_ground(document, request)
        if attachment is None:
            raise ValueError(error)
        return attachment

    for key, change in edit.changes.items():
        indices = tuple(map(int, key.split(':')))
        zone = at(zones, indices[0])
        if len(indices) == 1:
            if set(change) - {ZONE_FLAG, 'name', 'create', 'delete'}:
                raise ValueError('Invalid AI zone edit.')
            if 'name' in change:
                zone.field('name').set(change['name'])
            set_flags(zone, 'flags', {k: v for k, v in change.items() if k == ZONE_FLAG}, (ZONE_FLAG,))
            continue
        if len(indices) != 2 or set(change) - {'outline', 'outline_reference', 'outline_frame', 'outline_vertices',
                                             'points', 'properties', 'generation', 'added', 'removed', 'name', 'create', 'delete'}:
            raise ValueError('Invalid AI navigation edit.')
        index = indices[1]
        area = at(block(zone, 'areas'), index)
        if change.get('delete') or edit.changes.get(str(indices[0]), {}).get('delete'):
            continue
        if 'name' in change:
            area.field('name').set(change['name'])
        if 'create' in change:
            geometry_changed = True
        old = area_snapshot(zone, index)
        for name, setting in change.get('properties', {}).items():
            if name in AREA_VALUES:
                if f32(setting) < 0:
                    raise ValueError(f'{old["name"]}: {name} must be non-negative.')
                area.field(name).set(setting)
                geometry_changed = True
            else:
                set_flags(area, 'area flags', {name: setting}, AREA_FLAGS)
        set_generation_settings(area, change.get('generation', {}))
        outline_frame = change.get('outline_frame')
        vertices = change.get('outline_vertices')
        if vertices is not None:
            if {'outline', 'outline_frame', 'outline_reference'} & change.keys():
                raise ValueError('Use one representation for the edited AI area outline.')
            patch_outline_vertices(document, area, vertices, resolved_frames)
            geometry_changed = True
        if outline_frame is not None and 'outline' not in change:
            raise ValueError('Changing an area outline frame needs its rebased vertices.')
        if 'outline' in change:
            if change.get('outline_reference', -1) != old['outline_reference']:
                raise ValueError('The reference frame of this AI area outline has changed.')
            if outline_frame:
                if not old['outline'] or old['manual_reference'] not in (-1, old['outline_reference']):
                    raise ValueError('The outline has a separate manual area frame or no editable polygon.')
                outline_frame = dict(outline_frame, index=checked_frame(document, outline_frame, resolved_frames))
            patch_outline(area, change['outline'], outline_frame)
            geometry_changed = True
        firing = block(zone, 'firing positions')
        removed = change.get('removed', ())
        added = change.get('added', {})
        if removed or added:
            if len(set(removed)) != len(removed) or any(key not in old['points'] for key in removed):
                raise ValueError('Only existing firing points in this area can be removed.')
            was_world = old['manual_reference'] == old['outline_reference'] == -1
            outline_frames = {value(v, 'reference frame') for v in block(area, 'points')}
            is_world = value(area, 'manual reference frame') == -1 and outline_frames <= {-1}
            for point_key, point in added.items():
                if (not NEW_POINT(point_key) or set(point) - {'generated', 'frame'} != {'position', 'facing', 'normal', 'flags', 'postures'}
                        or type(point.get('generated', False)) is not bool):
                    raise ValueError('Invalid new firing point.')
                exact = point.get('generated', False)
                air = point['flags'].get('ground point') is False
                if binding := point.get('frame'):
                    reference = checked_frame(document, binding, resolved_frames)
                    if reference < 0:
                        raise ValueError('Choose an object node for the new firing point’s reference frame.')
                    if air:
                        # Airborne points have a local pose and a BSP selector,
                        # with no walkable sector, just like an existing air point.
                        bound_points.setdefault(indices[0], {})[index, point_key] = reference, None
                        continue
                    if point['flags'].get('ground point') is not True:
                        raise ValueError('Choose ground or airborne for the new frame-attached firing point.')
                    target = at(frames.catalog(document), reference)
                    if bind_ground is None and deferred_ground is None:
                        raise ValueError('Open Sapien Live View to verify the new firing point’s moving surface.')
                    request = MovingGroundPoint(target, tuple(vector(point['position'])), -1, -1, exact=exact,
                                                area_bsp=value(area, 'bsp index'))
                    attachment = ground_binding(key, point_key, request, 'A new firing point needs a walkable surface on its reference frame.')
                    bound_points.setdefault(indices[0], {})[index, point_key] = reference, attachment
                elif not air and len(outline_frames) > 1:
                    if (bind_ground is None and deferred_ground is None) or point['flags'].get('ground point') is not True:
                        raise ValueError('New world points in a mixed outline need a ground surface verified in Live View.')
                    request = WorldGroundPoint(tuple(vector(point['position'])), value(area, 'bsp index'), exact=exact)
                    attachment = ground_binding(key, point_key, request, 'A new firing point needs a walkable world surface.')
                    bound_points.setdefault(indices[0], {})[index, point_key] = -1, attachment
                elif not (air or is_world or was_world and not old['mixed_outline']):
                    raise ValueError('Ground point placement requires a world-space AI area or a verified moving surface.')
            structural.setdefault(indices[0], []).append((index, change))
            geometry_changed = True
        for point, patch in change.get('points', {}).items():
            if point not in old['points'] or point in removed or set(patch) - {'position', 'facing', 'flags', 'postures', 'frame'}:
                raise ValueError('Only existing firing points in the selected area can be edited.')
            original = old['points'][point]
            row = at(firing, int(point))
            binding = patch.get('frame')
            previous = reference = original['reference']
            flags = patch.get('flags', {})
            if previous >= 0 and 'ground point' in flags:
                raise ValueError('Ground status on an anchored firing point belongs to its reference frame.')
            if binding:
                if not {'position', 'facing'} <= patch.keys():
                    raise ValueError('Changing a firing point’s reference frame needs its rebased position and facing.')
                reference = checked_frame(document, binding, resolved_frames)
            ground = flags.get('ground point', original['flags']['ground point'])
            attachment = None
            if ground and 'position' in patch and (reference >= 0 or binding):
                if bind_ground is None and deferred_ground is None:
                    raise ValueError('Open Sapien Live View to verify this firing point’s surface before changing its reference frame.'
                                     if binding else 'Open Sapien Live View to verify this firing point’s moving surface before relocation.')
                position = tuple(vector(patch['position']))
                if reference >= 0:
                    target = at(frames.catalog(document), reference)
                    request = moving_ground_request(document, row, target, position, value(area, 'bsp index'))
                else:
                    request = WorldGroundPoint(position, value(area, 'bsp index'))
                surface = 'in the destination frame' if binding else 'on its original reference frame'
                attachment = ground_binding(key, point, request, f'{old["name"]}: firing point {point} needs a walkable surface {surface}.')
            patch_firing_point(row, patch)
            if binding:
                row.field('reference frame').set(reference)
                set_normal(row, binding['normal'])
                if ground and reference >= 0:
                    row.field('structure bsp').set(-1)
                for field in ('cluster index', 'bsp index', 'sector index'):
                    row.field(field).set(-1)
            ground_changed = 'ground point' in patch.get('flags', {})
            if 'position' in patch or ground_changed:
                if attachment is not None:
                    from .scenario_floor_points import attach_point
                    attach_point(row, attachment)
                elif ground_changed or ground or (reference == -1 and original['generated']):
                    for field in ('cluster index', 'bsp index', 'sector index'):
                        row.field(field).set(-1)
                geometry_changed = True
    point_indices = {zone: update_firing_rows(zones[zone], changes, bound_points.get(zone, {}))
                     for zone, changes in structural.items()}
    if defer_compaction:
        zone_indices = {i: i for i in range(len(zones))}
        area_indices = {i: {a: a for a in range(len(block(z, 'areas')))} for i, z in enumerate(zones)}
    else:
        zone_indices, area_indices = structure.compact(document, edit.changes, point_indices)
    if geometry_changed:
        from .scenario_pathfinding import invalidate_task_connectivity
        invalidate_task_connectivity(document.tag.root())
    return Saved(revision(document), edit.changes, geometry_changed, point_indices,
                 zone_indices=zone_indices, area_indices=area_indices, frame_indices=resolved_frames)
