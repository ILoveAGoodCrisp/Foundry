"""Cached overlays for AI zones, area outlines and firing positions."""
from dataclasses import dataclass, replace
from itertools import product
from mathutils import Vector

from ...tags.scenario_objectives import FramePoint, frame_point
from . import objective_overlay


@dataclass(frozen=True)
class Selection:
    zones: tuple
    areas: tuple
    unassigned: tuple
    skipped: int
    framed_unassigned: tuple = ()

    @property
    def points(self):
        return tuple(p for area in self.areas for p in (*area.outline, *area.firing_points)) + self.unassigned

    @property
    def point_count(self):
        return (sum(len(area.firing_points) + len(area.framed_points) for area in self.areas)
                + len(self.unassigned) + len(self.framed_unassigned))

    @property
    def unbound_count(self):
        return sum(len(area.unbound.intersection((*area.firing_indices, *(i for i, _ in area.framed_points))))
                   for area in self.areas)


def select(catalog, zone=-1, area=-1):
    zones = tuple(z for z in (catalog.zones if zone < 0 else catalog.zones[zone:zone + 1]) if not z.deleted)
    keys = [key for item in zones for key in item.areas if area < 0 or key == (zone, area)]
    areas = tuple(catalog.areas[key] for key in keys)
    orphaned = tuple(p for item in zones for p in item.unassigned_points) if area < 0 else ()
    framed = tuple(p for item in zones for p in item.framed_unassigned) if area < 0 else ()
    skipped = sum(a.skipped_points for a in areas) + (sum(z.skipped_points for z in zones) if area < 0 else 0)
    return Selection(tuple(zones), areas, orphaned, skipped, framed)


def edited_outline(area, change, frames):
    if 'outline_vertices' in change:
        points = tuple(frame_point(row['position'], row['reference'], frames, row['record'])
                       for row in change['outline_vertices'])
    elif 'outline' in change:
        binding = change.get('outline_frame', {})
        index = binding.get('index', change.get('outline_reference', -1))
        previous = {point.frame for point in area.framed_outline}
        if not binding and index >= 0 and len(previous) == 1:
            frame, = previous
            points = tuple(FramePoint(tuple(position), frame) for position in change['outline'])
        else:
            points = tuple(frame_point(position, index, frames, binding.get('record', '')) for position in change['outline'])
    else:
        return area.outline, area.framed_outline
    if None in points:
        return (), ()
    if any(point.frame is not None for point in points):
        return (), points
    return tuple(point.position for point in points), ()


def edited_points(area, change, frames, remap):
    firing = {str(i): FramePoint(position) for i, position in zip(area.firing_indices, area.firing_points)}
    firing.update((str(i), point) for i, point in area.framed_points)
    moved = change.get('points', {})
    added = change.get('added', {})
    for index in change.get('removed', ()):
        firing.pop(index, None)
    for index, patch in moved.items():
        previous = firing.get(index)
        position = patch.get('position', previous.position if previous else None)
        if position is None:
            continue
        binding = patch.get('frame')
        if binding:
            point = frame_point(position, binding['index'], frames, binding['record'])
        elif previous:
            point = FramePoint(tuple(position), previous.frame)
        else:
            continue
        if point is None:
            firing.pop(index, None)
        else:
            firing[index] = point
    firing.update((index, FramePoint(tuple(point['position']))) for index, point in added.items())

    world, framed, ground, unbound = {}, {}, set(), set()
    for original, point in firing.items():
        old = int(original) if original.isdecimal() else original
        index = int(remap[original]) if original in remap else old
        if point.frame is None:
            world[index] = point.position
        else:
            framed[index] = point
        patch = moved.get(original, {})
        flags = added.get(original, patch).get('flags', {})
        if flags.get('ground point', old in area.ground):
            ground.add(index)
            if original in added or old in area.unbound or 'position' in patch or 'ground point' in flags:
                unbound.add(index)
    return dict(firing_indices=tuple(world), firing_points=tuple(world.values()), framed_points=tuple(framed.items()),
                ground=frozenset(ground), unbound=frozenset(unbound))


def with_edits(catalog, changes, point_indices=None):
    if not changes:
        return catalog
    areas, zones = catalog.areas.copy(), list(catalog.zones)
    touched = set()
    point_indices = point_indices or {}
    from ...tags.scenario_objectives import Zone, Area
    for key, change in sorted(changes.items(), key=lambda item: tuple(map(int, item[0].split(':')))):
        indices = tuple(map(int, key.split(':')))
        zone = indices[0]
        if len(indices) == 1:
            if 'create' in change:
                zones.append(Zone(change['create']['name'], (), (), 0, ()))
            zones[zone] = replace(zones[zone], name=change.get('name', zones[zone].name),
                                  giants=change.get('giants zone', zones[zone].giants), deleted=change.get('delete', False))
            continue
        if 'create' in change:
            new = change['create']
            areas[indices] = Area(new['name'], zones[zone].name, tuple(map(tuple, new['outline'])), (), 0, extrusion=2., sink=.5)
            zones[zone] = replace(zones[zone], areas=(*zones[zone].areas, indices))
        touched.add(zone)
    for zi, zone in enumerate(zones):
        keys = tuple(key for key in zone.areas if not changes.get(f'{key[0]}:{key[1]}', {}).get('delete') and not zone.deleted)
        for key in zone.areas:
            if key not in keys:
                areas.pop(key, None)
            else:
                areas[key] = replace(areas[key], name=changes.get(f'{key[0]}:{key[1]}', {}).get('name', areas[key].name), zone_name=zone.name)
        zones[zi] = replace(zone, areas=keys, unassigned_points=() if zone.deleted else zone.unassigned_points,
                            framed_unassigned=() if zone.deleted else zone.framed_unassigned)
    for index in touched:
        zone = zones[index]
        remap = point_indices.get(index, {})
        for key in zone.areas:
            area = areas[key]
            change = changes.get(f'{key[0]}:{key[1]}', {})
            if not change and not remap:
                continue
            outline, framed = edited_outline(area, change, catalog.frames)
            properties = change.get('properties', {})
            point_edits = edited_points(area, change, catalog.frames, remap) if remap or {'points', 'removed', 'added'} & change.keys() else {}
            areas[key] = replace(area, outline=outline, framed_outline=framed,
                                 extrusion=properties.get('extrusion', area.extrusion), sink=properties.get('sink', area.sink),
                                 **point_edits)
        points = tuple(p for key in zone.areas for p in (*areas[key].outline, *areas[key].firing_points)) + zone.unassigned_points
        bounds = tuple(tuple(fn(p[axis] for p in points) for axis in range(3)) for fn in (min, max)) if points else ()
        zones[index] = replace(zone, bounds=bounds)
    return replace(catalog, areas=areas, zones=tuple(zones))


def with_ground_status(catalog, status):
    if not status:
        return catalog
    areas = catalog.areas.copy()
    for key, (ground, unbound) in status.items():
        if key in areas:
            areas[key] = replace(areas[key], ground=ground, unbound=unbound)
    return replace(catalog, areas=areas)


def frame_dependencies(areas, unassigned, *, outlines, points):
    used = {}
    for area in areas:
        if outlines:
            used.update((point.frame, None) for point in area.framed_outline if point.frame is not None)
        if points:
            used.update((point.frame, None) for _, point in area.framed_points)
    if points:
        used.update((point.frame, None) for point in unassigned)
    return tuple(used)


def projected_areas(areas, transforms):
    for area in areas:
        if not area.framed_outline and not area.framed_points:
            continue
        outline = tuple(p.world(transforms) for p in area.framed_outline)
        firing = [(index, world) for index, point in area.framed_points if (world := point.world(transforms)) is not None]
        yield replace(area, outline=() if None in outline else outline,
                      firing_indices=tuple(index for index, _ in firing), firing_points=tuple(p for _, p in firing))


def projected_vertices(areas, unassigned, transforms, coordinates):
    from ...tags.scenario_objectives import Area
    projected = tuple(projected_areas(areas, transforms))
    unassigned = tuple(world for point in unassigned if (world := point.world(transforms)) is not None)
    if unassigned:
        projected = (*projected, Area('', '', (), unassigned, 0))
    outlines, points = objective_overlay.line_vertices(projected, coordinates)
    unbound = (coordinates.position(position, world_units=True) for area in projected
               for index, position in zip(area.firing_indices, area.firing_points) if index in area.unbound)
    return outlines, points, unbound_vertices(unbound, coordinates)


def box_lines(bounds, coordinates):
    if not bounds:
        return ()
    points = {corner: coordinates.position(tuple(bounds[v][axis] for axis, v in enumerate(corner)), world_units=True)
              for corner in product((0, 1), repeat=3)}
    return tuple(p for corner in points for axis in range(3) if not corner[axis]
                 for p in (points[corner], points[tuple(1 if i == axis else v for i, v in enumerate(corner))]))


def vertices(selection, coordinates):
    outlines, points = objective_overlay.line_vertices(selection.areas, coordinates)
    # Include points whose native area index is unset or unresolved.
    if selection.unassigned:
        from ...tags.scenario_objectives import Area
        _, extra = objective_overlay.line_vertices((Area('', '', (), selection.unassigned, 0),), coordinates)
        points.extend(extra)
    zones = tuple(p for zone in selection.zones for p in box_lines(zone.bounds, coordinates))
    unbound = (coordinates.position(position, world_units=True) for area in selection.areas
               for index, position in zip(area.firing_indices, area.firing_points) if index in area.unbound)
    return zones, outlines, points, unbound_vertices(unbound, coordinates)


def unbound_vertices(positions, coordinates):
    radius = coordinates.distance(.12, world_units=True)
    offsets = tuple(Vector(point) * radius for point in ((0, 1, .3), (1, 0, .3), (0, -1, .3), (-1, 0, .3)))
    return tuple(center + offset for center in positions
                 for a, b in zip(offsets, (*offsets[1:], offsets[0])) for offset in (a, b))


UNBOUND_COLOUR = (1., .26, .16, 1.)
COLOURS = ((0.65, 0.45, 1.0, 0.7), (0.25, 0.62, 0.57, 0.8), (0.85, 0.65, 0.28, 0.8), UNBOUND_COLOUR)
