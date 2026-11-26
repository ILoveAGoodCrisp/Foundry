"""Rebuild existing placement attachments against the private BSPs."""
from collections import Counter
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass
from itertools import islice
from math import dist, isfinite, sqrt
from struct import unpack, unpack_from

from .sapien_authoring import Memory
from .sapien_flocks import bindings as flock_bindings
from .sapien_navigation import _collision_data, _sector_hit, _world_hit, sector_rays
from ..tags import scenario_acoustics, scenario_environment, scenario_floor_points, scenario_pathfinding, scenario_patrols, scenario_script_points
from ..tags.scenario_ai import block, value


SCRIPT_FLOOR_PATCH_RADIUS = .025
WALKABLE_REVIEW_LIMIT = 16
WALKABLE_REVIEW_RADII = (.00625, .0125, .025, .05, .1, .2)


@dataclass(frozen=True)
class WalkableFloor:
    position: tuple[float, float, float]
    sector: int


@dataclass(frozen=True)
class FloorContacts:
    saved: tuple[float, float, float] | None
    rebuilt: tuple[float, float, float] | None
    walkable: WalkableFloor | None = None

    def positions(self):
        return self.saved, self.rebuilt, self.walkable.position if self.walkable is not None else None


@dataclass(frozen=True)
class AttachmentIssue:
    kind: str
    label: str
    bsp: int
    position: tuple[float, float, float] | None
    detail: str
    floors: FloorContacts | None = None


@dataclass(frozen=True)
class GroundPoint:
    kind: str
    label: str
    row: object
    bsp: int
    position: tuple[float, float, float]


def firing_ray(position):
    x, y, z = position
    return (x, y, z + .2), (0., 0., -.55)


def exact_floor_ray(position):
    x, y, z = position
    reach = scenario_floor_points.attachment_reach(position)
    return (x, y, z + reach), (0., 0., -2 * reach)


def near_script_floor(hit, saved):
    return (hit.kind == saved.kind
            and dist(hit.position, saved.position) <= scenario_floor_points.attachment_reach(saved.position))


def script_floor_patch(saved):
    # Re-triangulation can slightly change a contact normal while leaving the
    # supporting surface in place. Verify the old tangent plane over a small
    # cross, using the same position tolerance as the centre (no angle waiver).
    x, y, z = saved.position
    nx, ny, nz = saved.normal
    radius = SCRIPT_FLOOR_PATCH_RADIUS
    return tuple((x + dx, y + dy, z - (nx * dx + ny * dy) / nz)
                 for dx, dy in ((radius, 0.), (-radius, 0.), (0., radius), (0., -radius)))


class FiringAttachments:
    def __init__(self, document):
        self.document = document
        self.zones = block(document.tag.root(), 'zones')
        self.bindings = {}
        self.issues = {}
        self.floors = {}
        self.saved_contacts = {}
        self.saved_probes = set()

    def point(self, issue):
        return block(self.zones[issue.zone], 'firing positions')[issue.point]

    def detail(self, issue):
        if issue.position is None:
            return 'The point uses a reference frame. Review its attachment in Halo AI Navigation.'
        details = sorted(self.issues.get(issue, ()))
        if self.bindings.get(issue) is not None:
            details.append('Sapien did not retain the rebuilt sector when the candidate reopened.')
        return ' '.join(details)

    def remember(self, session, bound, active, deadline):
        pending = []
        for issue in sorted(bound):
            if issue.area < 0 or issue.position is None or issue.sector < 0:
                continue
            key = issue, issue.sector
            probe = key, active
            if key in self.saved_contacts or probe in self.saved_probes:
                continue
            ray = firing_ray(issue.position)
            if all(isfinite(value) and abs(value) <= 100000 for value in ray[0]):
                self.saved_probes.add(probe)
                pending.append((key, ray))
        if not pending:
            return
        expected = Memory(session).expected
        pending = iter(pending)
        while batch := tuple(islice(pending, 4096)):
            hits = sector_rays(session, (ray for _, ray in batch), deadline, expected)
            for ((issue, sector), _), hit in zip(batch, hits, strict=True):
                if (hit is not None and (hit.bsp, hit.sector) == (issue.bsp, sector)
                        and hit.kind in (1, 3) and scenario_floor_points.upward(hit.normal)):
                    self.saved_contacts[issue, sector] = hit

    def sample(self, session, missing, deadline, *, saved_document=None):
        points = sorted(issue for issue in missing if issue.position is not None and issue.area >= 0)
        if not points:
            return
        memory = Memory(session)
        with ExitStack() as stack:
            lookup = scenario_floor_points.SurfaceLookup(self.document, stack)
            original_lookup = scenario_floor_points.SurfaceLookup(saved_document, stack) if saved_document is not None else None
            for issue in points:
                point = self.point(issue)
                if (value(point, 'structure bsp') != issue.bsp or value(point, 'reference frame') != -1
                        or value(point, 'area') != issue.area
                        or tuple(value(point, 'position (local)').to_array()) != issue.position
                        or not point.field('flags').get_flag('ground point')):
                    continue
                origin, direction = firing_ray(issue.position)
                packed, data = _collision_data(session, origin, direction, deadline, memory.expected)
                hit = _sector_hit(packed, data, None)
                saved = self.saved_contacts.get((issue, issue.sector))
                if (lookup.check(hit, issue.bsp)
                        and matches_firing_contact(issue.position, hit, saved)
                        and (cluster := lookup.cluster(hit)) >= 0):
                    binding = hit.bsp, hit.sector, cluster
                    if self.bindings.setdefault(issue, binding) != binding:
                        self.bindings[issue] = None
                        self.issues.setdefault(issue, set()).add('The rebuilt sector differs between zone sets.')
                else:
                    contact = _world_hit(data, origin, direction)
                    remember_floor_contacts(self.floors, issue, saved, contact, lookup, issue.bsp, data[64:], hit,
                                            lambda rays: sector_rays(session, rays, deadline, memory.expected))
                    detail = contact_detail(lookup, issue, data[64:], contact, hit, saved, original=original_lookup)
                    self.issues.setdefault(issue, set()).add(detail)

    def stage(self):
        affected, staged = {}, set()
        for issue, binding in self.bindings.items():
            if binding is not None:
                scenario_floor_points.attach_point(self.point(issue), binding)
                affected.setdefault((issue.zone, issue.area), set()).add(binding[2])
                staged.add(issue)
        for (zone, area), clusters in affected.items():
            points = [point for point in block(self.zones[zone], 'firing positions') if value(point, 'area') == area]
            scenario_floor_points.update_area(block(self.zones[zone], 'areas')[area], points, clusters)
        if affected:
            scenario_pathfinding.invalidate_task_connectivity(self.document.tag.root(), affected)
        return staged


def matches_firing_contact(position, hit, saved):
    reach = scenario_floor_points.attachment_reach(position)
    return (dist(hit.position, position) <= reach
            or saved is not None and hit.kind == saved.kind and dist(hit.position, saved.position) <= reach
            and dist(hit.normal, saved.normal) <= .001)


def surface_label(lookup, bsp, kind, face, instance=-1):
    if face < 0 or not 0 <= bsp < len(lookup.structures):
        return ''
    if kind == 1:
        return f'BSP {bsp + 1} collision face {face}'
    if kind == 3:
        instances = block(lookup.structure(bsp), 'instanced geometry instances')
        if 0 <= instance < len(instances):
            name = value(instances[instance], 'name') or f'Instance {instance}'
            return f'{name} collision face {face}'
    return ''


def nearby_walkable_floor(lookup, bsp, collision, contact, sector, cast):
    # An empty leaf may border a walkable part of the same collision face.
    # A different face or a floor at another height is a different support.
    if contact is None or sector is not None or not scenario_floor_points.upward(contact.normal):
        return None
    kind, = unpack_from('<I', collision)
    face, = unpack_from('<i', collision, 0x54)
    if kind != 1 or collision[0x14] != bsp or not lookup.outside_world_sector(bsp, face, contact.position):
        return None
    x, y, z = contact.position
    nx, ny, nz = contact.normal
    diagonal = sqrt(.5)
    directions = ((1., 0.), (-1., 0.), (0., 1.), (0., -1.),
                  (diagonal, diagonal), (diagonal, -diagonal), (-diagonal, diagonal), (-diagonal, -diagonal))
    positions = tuple((x + radius * dx, y + radius * dy, z - radius * (nx * dx + ny * dy) / nz)
                      for radius in WALKABLE_REVIEW_RADII for dx, dy in directions)
    positions = tuple(p for p in positions if all(abs(v) < 99999 for v in p))
    verified = (hit for hit, p in zip(cast(map(exact_floor_ray, positions)), positions, strict=True)
                if hit is not None and (hit.bsp, hit.kind, hit.surface) == (bsp, kind, face)
                and dist(hit.position, p) <= scenario_floor_points.attachment_reach(p)
                and lookup.check(hit, bsp) and lookup.cluster(hit) >= 0)
    hit = min(verified, key=lambda hit: dist(hit.position, contact.position), default=None)
    if hit is not None:
        return WalkableFloor(hit.position, hit.sector)


def remember_floor_contacts(contacts, key, saved, rebuilt, lookup, bsp, collision, sector, cast):
    previous = contacts.get(key)
    saved = saved.position if saved is not None else None
    location = rebuilt.position if rebuilt is not None else None
    if previous is None:
        walkable = (nearby_walkable_floor(lookup, bsp, collision, rebuilt, sector, cast)
                    if len(contacts) < WALKABLE_REVIEW_LIMIT else None)
    else:
        # Show a proposal only while every inspected loss agrees on it.
        walkable = (nearby_walkable_floor(lookup, bsp, collision, rebuilt, sector, cast)
                    if previous.walkable is not None else None)
        if previous.walkable != walkable:
            walkable = None
        saved = previous.saved or saved
        location = previous.rebuilt or location
    contacts[key] = FloorContacts(saved, location, walkable)


def contact_detail(lookup, issue, collision, contact, hit, saved=None, *, original=None):
    if contact is None:
        return 'No rebuilt collision below the authored point.'
    notes = []
    kind, = unpack_from('<I', collision)
    bsp = collision[0x14]
    instance = unpack_from('<I', collision, 0x3c)[0] & 0xffff
    face, = unpack_from('<i', collision, 0x54)
    distance = dist(contact.position, saved.position if saved is not None else issue.position)
    if distance > scenario_floor_points.attachment_reach(issue.position):
        if saved is not None:
            notes.append(f'The rebuilt floor contact moved {distance:.4f} game units from the saved contact.')
        else:
            notes.append(f'Rebuilt collision is {distance:.4f} game units from the authored point.')
    if hit is None:
        notes.append('Sapien found no walkable sector at the collision contact.')
        if kind == 1 and lookup.outside_world_sector(bsp, face, contact.position):
            notes.append('The rebuilt navigation for this surface excludes the contact position.')
    elif hit.bsp != issue.bsp:
        notes.append(f'The sector belongs to BSP {hit.bsp + 1}.')
    elif not lookup.check(hit, issue.bsp):
        notes.append(f'Could not verify Sapien sector {hit.sector} in the compiled navigation data.')
    elif saved is not None and dist(contact.normal, saved.normal) > .001:
        notes.append('The rebuilt floor normal differs from the saved contact.')
    elif not notes:
        notes.append('The floor binding could not be verified.')

    if label := surface_label(lookup, bsp, kind, face, instance):
        notes.append(f'The rebuilt contact is on {label}.')
    if saved is not None and original is not None:
        if label := surface_label(original, saved.bsp, saved.kind, saved.surface, saved.instance):
            notes.append(f'The saved contact was on {label}.')
    return ' '.join(notes)


class Attachments:
    def __init__(self, document):
        self.document = document
        self.ground = {}
        self.flocks = {}
        self.resolved = Counter()
        self.original_floors = {}
        self.script_probes = set()
        self.floor_notes = {}
        self.floors = {}
        root = document.tag.root()
        for set_index, point_set in enumerate(scenario_script_points.rows(document), 1):
            name = value(point_set, 'name') or f'Set {set_index}'
            for point_index, point in enumerate(block(point_set, 'points'), 1):
                label = f'{name}/{value(point, "name") or point_index}'
                self.add_ground('script point', label, point)
        for patrol_index, patrol in enumerate(block(root, scenario_patrols.BLOCK), 1):
            name = value(patrol, 'name') or f'Patrol {patrol_index}'
            for transition_index, transition in enumerate(block(patrol, 'transitions'), 1):
                for point_index, point in enumerate(block(transition, 'waypoints'), 1):
                    self.add_ground('patrol waypoint', f'{name} · Transition {transition_index} · {point_index}', point)
        for cue_index, cue in enumerate(block(root, 'full cues'), 1):
            payload = cue.field('payload').as_struct()
            name = value(cue, 'name') or f'Cue {cue_index}'
            for point_index, point in enumerate(block(payload, 'combat cue'), 1):
                point = point.field('firing point').as_struct() if point.field('firing point') is not None else point
                if point.field('sector index') is not None:
                    self.add_ground('combat cue', f'{name} · Point {point_index}', point)
        for flock_index, flock in enumerate(block(root, 'flocks'), 1):
            name = value(flock, 'name') or f'Flock {flock_index}'
            for source_index, source in enumerate(block(flock, 'sources'), 1):
                bsp = value(source, 'bsp_index')
                if bsp >= 0 and value(source, 'cluster index') != -1:
                    position = tuple(value(source, 'position').to_array())
                    self.flocks[len(self.flocks)] = (source, bsp, position, f'{name} · Source {source_index}')

    def add_ground(self, kind, label, row):
        bsp = value(row, 'bsp index')
        if bsp >= 0 and value(row, 'sector index') >= 0:
            position = row.field('position') or row.field('position (local)')
            self.ground[len(self.ground)] = GroundPoint(kind, label, row, bsp, tuple(position.value.to_array()))

    def remember_script_floors(self, original, session, active, deadline):
        pending = []
        for index, point in self.ground.items():
            probe = index, active
            if (point.kind != 'script point' or index in self.original_floors or probe in self.script_probes
                    or value(point.row, 'reference frame') != -1 or not active & (1 << point.bsp)):
                continue
            x, y, z = point.position
            origin = x, y, z + .2
            if not all(isfinite(v) and abs(v) <= 100000 for v in origin):
                continue
            # Some authored script points hover several units above their floor.
            pending.append((index, point, (origin, (0., 0., -16.))))
            self.script_probes.add(probe)
        if not pending:
            return
        expected = Memory(session).expected
        with ExitStack() as stack:
            lookup = scenario_floor_points.SurfaceLookup(original, stack)
            pending = iter(pending)
            while batch := tuple(islice(pending, 4096)):
                hits = sector_rays(session, (ray for _, _, ray in batch), deadline, expected)
                for (index, point, _), hit in zip(batch, hits, strict=True):
                    if (hit is not None and hit.sector == value(point.row, 'sector index')
                            and lookup.check(hit, point.bsp)):
                        self.original_floors[index] = hit

    def sample_ground(self, session, deadline, expected, lookup, pending, *, near, saved_floor):
        rays = []
        for index, point in pending.items():
            saved = self.original_floors.get(index) if saved_floor else None
            if saved_floor and saved is None:
                continue
            position = saved.position if saved is not None else point.position
            # Start at the verified contact where possible. A hovering script point
            # can have another collision surface between its pose and that floor.
            origin, direction = exact_floor_ray(position) if near else firing_ray(point.position)
            if saved is not None and not near:
                direction = (0., 0., -16.)
            rays.append((index, point, (origin, direction), saved))
        patches = []
        rays = iter(rays)
        while batch := tuple(islice(rays, 4096)):
            hits = sector_rays(session, (ray for _, _, ray, _ in batch), deadline, expected)
            for (index, point, _, saved), hit in zip(batch, hits, strict=True):
                if not lookup.check(hit, point.bsp):
                    continue
                if saved is not None:
                    if not near_script_floor(hit, saved):
                        continue
                    if dist(hit.normal, saved.normal) > .001:
                        patches.append((index, point, hit, script_floor_patch(saved)))
                        continue
                elif near and dist(hit.position, point.position) > scenario_floor_points.attachment_reach(point.position):
                    continue
                self.attach_ground(index, point, hit, lookup, pending)
        patches = iter(patches)
        while batch := tuple(islice(patches, 1024)):
            hits = iter(sector_rays(session, (exact_floor_ray(position) for _, _, _, patch in batch for position in patch),
                                    deadline, expected))
            for index, point, centre, patch in batch:
                samples = tuple(islice(hits, len(patch)))
                if all(lookup.check(sample, point.bsp) and sample.kind == centre.kind
                       and dist(sample.position, position) <= scenario_floor_points.attachment_reach(position)
                       for sample, position in zip(samples, patch, strict=True)):
                    self.attach_ground(index, point, centre, lookup, pending)

    def attach_ground(self, index, point, hit, lookup, pending):
        row = point.row
        row.field('bsp index').set(hit.bsp)
        row.field('sector index').set(hit.sector)
        if row.field('cluster index') is not None:
            row.field('cluster index').set(lookup.cluster(hit))
        del pending[index]
        del self.ground[index]
        self.resolved[point.kind] += 1

    def sample(self, session, active, deadline, *, saved_document=None):
        memory = Memory(session)
        pending = {index: point for index, point in self.ground.items()
                   if value(point.row, 'reference frame') == -1 and active & (1 << point.bsp)
                   and all(isfinite(v) and abs(v) <= 100000 for v in point.position)}
        with ExitStack() as stack:
            lookup = scenario_floor_points.SurfaceLookup(self.document, stack)
            original_lookup = scenario_floor_points.SurfaceLookup(saved_document, stack) if saved_document is not None else None
            # Retain ordinary ground reattachment before consulting historical
            # contacts for hovering points and other cases missed by those rays.
            for saved_floor in (False, True):
                for near in (True, False):
                    self.sample_ground(session, deadline, memory.expected, lookup, pending,
                                       near=near, saved_floor=saved_floor)
            for index, point in pending.items():
                origin, direction = firing_ray(point.position)
                original = self.original_floors.get(index)
                if original is not None:
                    direction = (0., 0., -16.)
                packed, data = _collision_data(session, origin, direction, deadline, memory.expected)
                hit = _sector_hit(packed, data, None)
                contact = _world_hit(data, origin, direction)
                remember_floor_contacts(self.floors, index, original, contact, lookup, point.bsp, data[64:], hit,
                                        lambda rays: sector_rays(session, rays, deadline, memory.expected))
                detail = contact_detail(lookup, point, data[64:], contact, hit, original, original=original_lookup)
                self.floor_notes.setdefault(index, set()).add(detail)
        positions = {index: position for index, (_, bsp, position, _) in self.flocks.items() if active & (1 << bsp)}
        for index, location in flock_bindings(memory, positions, deadline, strict=False).items():
            row, bsp, _, _ = self.flocks[index]
            actual, cluster = unpack('<bb', location)
            if actual == bsp and cluster != -1:
                row.field('bsp_index').set(actual)
                row.field('cluster index').set(cluster)
                del self.flocks[index]
                self.resolved['flock source'] += 1

    def finish(self):
        root = self.document.tag.root()
        issues = []
        for index, point in self.ground.items():
            if value(point.row, 'reference frame') != -1:
                position = None
                detail = 'Review the attachment in its reference frame.'
            else:
                position = point.position
                detail = ' '.join(sorted(self.floor_notes.get(index, ()))) or 'The BSP was unavailable for the floor check.'
            issues.append(AttachmentIssue(point.kind, point.label, point.bsp, position, detail, self.floors.get(index)))
        for _, bsp, position, label in self.flocks.values():
            issues.append(AttachmentIssue('flock source', label, bsp, position, 'No verified cluster in the rebuilt BSP.'))
        if len(block(root, scenario_acoustics.TRANSITIONS)):
            before = scenario_environment.snapshot(self.document)
            after = deepcopy(before)
            scenario_acoustics.rebuild(after, self.document.tags_root)
            transitions = zip(before['acoustics'][scenario_acoustics.TRANSITIONS],
                              after['acoustics'][scenario_acoustics.TRANSITIONS], strict=True)
            for index, (old, new) in enumerate(transitions, 1):
                for sample, position in enumerate(scenario_acoustics.sample_points(new)):
                    side = f'location {sample}'
                    if old[side] == scenario_acoustics.INVALID:
                        continue
                    if new[side] == scenario_acoustics.INVALID:
                        label = f'Transition {index} · Sample {sample + 1}'
                        issues.append(AttachmentIssue('acoustic transition sample', label, old[side][1], tuple(position),
                                                      'No verified cluster at the rebuilt sample position.'))
                    else:
                        self.resolved['acoustic transition sample'] += 1
            scenario_acoustics.stage(self.document, before, after)
        return tuple(sorted(self.resolved.items())), tuple(issues)
