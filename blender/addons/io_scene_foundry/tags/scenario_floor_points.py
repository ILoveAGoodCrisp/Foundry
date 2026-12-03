"""Generate and attach ground firing points using Reach's compiled navigation."""
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from hashlib import sha256
from math import ceil, cos, dist, floor, hypot, isfinite, sin, sqrt, tau
from struct import unpack, unpack_from

from ..scenario_object_identity import ObjectIdentifier
from .backend import TagDocument, read_only_tags
from .scenario import ScenarioDocument
from .scenario_ai import block, value
from . import scenario_navigation as navigation
from . import scenario_reference_frames as frames
from .scenario_navigation import at, check_revision, revision, set_position, world_position
from . import scenario_pathfinding as pathfinding
from .scenario_pathfinding import PATH_DATA, bsp_stamps, check_bsps, invalidate_task_connectivity
from .scenario_save_history import read_bytes
from .scenario_structure_inspection import dependency_path


MAX_GENERATED_POINTS = 512
MAX_AIRBORNE_POINTS = 1024
MAX_COVER_SAMPLES = 4096
# Wall base, leanable, start corner, and end corner in Reach's compiled links.
COVER_LINK_FLAGS = 0x1940
COVER_CAST_ABOVE = .5
COVER_CAST_BELOW = 4.
SECTOR_WALKABLE = 1
SECTOR_MOBILE = 1 << 2


@dataclass(frozen=True)
class FiringPlacement:
    position: tuple
    normal: tuple
    heading: float
    frame: frames.Frame | None = None
    transform: frames.Transform | None = None
    ground: bool = True
    flags: tuple[str, ...] | None = None
    cover_edge: bool = False


@dataclass(frozen=True)
class CoverSettings:
    minimum_length: float
    offset: float
    clearance: float

    def __post_init__(self):
        if not all(map(isfinite, (self.minimum_length, self.offset, self.clearance))):
            raise ValueError('Use finite distances for firing-point cover generation.')


def cover_offsets(a, b, left, settings):
    """Reach places up to two samples on the navigable side of each link."""
    length = dist(a, b)
    if not isfinite(length) or length <= max(.00001, settings.minimum_length):
        return
    dx, dy, dz = ((end - start) / length for start, end in zip(a, b))
    offset = settings.offset if left >= 0 else -settings.offset
    steps = (min(length * .5, .25), length - .5) if length >= .5 else (length * .5,)
    for step in steps:
        yield a[0] + dx * step - dy * offset, a[1] + dy * step + dx * offset, a[2] + dz * step


@dataclass(frozen=True)
class SaveAttachments:
    stamp: str
    bsp_stamps: tuple
    areas: dict
    ground: dict = field(default_factory=dict)

    @property
    def counts(self):
        resolved = sum(isinstance(request, navigation.MovingGroundPoint) for request in self.ground)
        unresolved = 0
        for points in self.areas.values():
            for binding in points.values():
                if binding is None:
                    unresolved += 1
                else:
                    resolved += 1
        return resolved, unresolved


def inside(x, y, outline):
    contained = False
    for a, b in zip(outline, (*outline[1:], outline[0])):
        if (a[1] > y) != (b[1] > y) and x < (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1]) + a[0]:
            contained = not contained
    return contained


def grid_samples(outline, spacing, stagger):
    first_row = ceil(min(y for _, y in outline) / spacing)
    last_row = floor(max(y for _, y in outline) / spacing)
    first_col = ceil(min(x for x, _ in outline) / spacing - .5)
    last_col = floor(max(x for x, _ in outline) / spacing)
    if (last_row - first_row + 1) * (last_col - first_col + 1) > 4096:
        raise ValueError('Increase the spacing to sample this area in one pass.')
    for row in range(first_row, last_row + 1):
        offset = .5 if stagger and row % 2 else 0
        for col in range(first_col, last_col + 1):
            yield (col + offset) * spacing, row * spacing


def radial_samples(outline, spacing, stagger):
    yield 0., 0.
    rings = floor(max(hypot(x, y) for x, y in outline) / spacing)
    count = 1
    for ring in range(1, rings + 1):
        radius = ring * spacing
        steps = ceil(tau * ring)
        count += steps
        if count > 4096:
            raise ValueError('Increase the spacing to sample this area in one pass.')
        offset = .5 if stagger and ring % 2 else 0
        for step in range(steps):
            angle = tau * (step + offset) / steps
            yield radius * cos(angle), radius * sin(angle)


def grid_layout(outline, spacing, angle, *, stagger, radial):
    if len(outline) < 3 or not isfinite(spacing) or spacing <= 0 or not isfinite(angle):
        raise ValueError('Use a closed area outline and a positive firing-point spacing.')
    c, s = cos(angle), sin(angle)
    origin_x = sum(p[0] for p in outline) / len(outline)
    origin_y = sum(p[1] for p in outline) / len(outline)
    local = tuple((c * (x - origin_x) + s * (y - origin_y),
                   -s * (x - origin_x) + c * (y - origin_y)) for x, y, _ in outline)
    coordinates = radial_samples(local, spacing, stagger) if radial else grid_samples(local, spacing, stagger)
    for x, y in coordinates:
        if inside(x, y, local):
            row = round(y / spacing)
            col = round(x / spacing - (.5 if stagger and row % 2 else 0.))
            yield (origin_x + c * x - s * y, origin_y + s * x + c * y), not radial and bool((row + col) % 2)


def sample_grid(outline, spacing, angle, *, stagger, existing=(), clearance=0, radial=False):
    samples = [position for position, _ in grid_layout(outline, spacing, angle, stagger=stagger, radial=radial)
               if not any(hypot(position[0] - p[0], position[1] - p[1]) < clearance for p in existing)]
    check_point_count(samples)
    return tuple(samples)


def sample_air_grid(outline, spacing, layer_spacing, angle, sink, extrusion, *, stagger, stagger_layers, radial):
    """Make a horizontal grid with layers descending from the area ceiling."""
    if not isfinite(layer_spacing) or layer_spacing <= 0:
        raise ValueError('Use a positive airborne spacing.')
    bottom = min(p[2] for p in outline) - max(0., sink)
    top = max(p[2] for p in outline) + max(0., extrusion)
    if not 0 < top - bottom <= 10000.:
        raise ValueError('Set the area’s extrusion or sink to give the airborne grid a usable height.')
    candidates = []
    for (x, y), alternate in grid_layout(outline, spacing, angle, stagger=stagger, radial=radial):
        start = top - (.5 * layer_spacing if stagger_layers and alternate else 0.)
        layers = max(0, ceil((start - bottom) / layer_spacing))
        if len(candidates) + layers > 4096:
            raise ValueError('Increase the spacing or reduce the area height to generate airborne points in one pass.')
        candidates.extend(tuple(navigation.vector((x, y, start - i * layer_spacing))) for i in range(layers))
    return tuple(candidates)


def check_point_count(points, *, already_accepted=0):
    if len(points) + already_accepted > MAX_GENERATED_POINTS:
        raise ValueError(f'Increase the spacing or reduce the cast height to generate at most {MAX_GENERATED_POINTS} firing points at once.')


def attachment_reach(position):
    # Allow the float32 round trip at large coordinates. Keep the bind ray
    # narrower than the step between layers in a generation column.
    return max(.0005, max(map(abs, position)) * 2 ** -22)


def trace_column(trace, origin, vector):
    """Keep casting through successive contacts, including non-walkable ones."""
    length = dist(vector, (0., 0., 0.))
    direction = tuple(v / length for v in vector)
    start = 0.
    for _ in range(64):
        remaining = length - start
        if remaining < .0001:
            return
        contact, hit = trace(tuple(o + start * d for o, d in zip(origin, direction)),
                             tuple(remaining * d for d in direction))
        if contact is None:
            return
        offset = tuple(p - o for p, o in zip(contact, origin))
        depth = sum(v * d for v, d in zip(offset, direction))
        if (not isfinite(depth) or not start - .005 <= depth <= length + .005
                or any(abs(v - depth * d) > .005 for v, d in zip(offset, direction))):
            raise ValueError('A floor collision lies outside the requested ray.')
        if hit is not None and depth >= start - .0001:
            yield hit
        # Advance by more than a float32 ULP at the hit, even far from the origin.
        start = max(start, depth) + 2 * attachment_reach(contact)
    raise ValueError('A grid column crossed too many collision surfaces. Reduce the cast height.')


def has_clearance(position, existing, clearance):
    return clearance <= 0 or not any(dist(position, p) < clearance for p in existing)


def object_nodes(data, owners):
    for row in block(data, 'object refs'):
        identifier = ObjectIdentifier(*unpack('<IhBB', row.field('object id').as_struct().raw))
        if identifier.key in owners:
            for node in block(row, 'bsps'):
                yield (identifier.key, value(node, 'node_index')), node


def moving_nodes(data, frame):
    for (_, index), node in object_nodes(data, {frame.object_id.key}):
        if index == frame.node:
            yield node


def placement_surface_nodes(document, owners):
    """Collect model nodes with saved moving-surface references for these placements."""
    data_rows = block(document.tag.root(), PATH_DATA)
    if not len(data_rows):
        return None
    return {key for data in data_rows for key, node in object_nodes(data, owners)
            if len(block(node, 'bsp2d refs'))}


def moving_surface_nodes(document, frames):
    wanted = {(frame.object_id.key, frame.node) for frame in frames}
    found = placement_surface_nodes(document, {identity for identity, _ in wanted})
    return None if found is None else wanted.intersection(found)


def has_moving_surface(document, frame):
    return any(len(block(node, 'bsp2d refs')) for data in block(document.tag.root(), PATH_DATA)
               for node in moving_nodes(data, frame))


def cover_sectors(data, frame):
    pending = [value(ref, 'node ref or sector ref') for node in moving_nodes(data, frame)
               for ref in block(node, 'bsp2d refs')]
    visited = set()
    sectors = set()
    nodes = block(data, 'bsp2d nodes')
    while pending:
        ref = pending.pop()
        if ref >= 0:
            sectors.add(ref)
        elif ref != -1 and ref not in visited:
            visited.add(ref)
            index = ref & 0x7fffffff
            if index < len(nodes):
                node = nodes[index]
                pending.extend((value(node, 'left child'), value(node, 'right child')))
    return sectors


class SurfaceLookup:
    """Check the live result against the same collision surface in the saved tag."""
    def __init__(self, document, documents):
        self.document = document
        self.documents = documents
        root = document.tag.root()
        self.data = block(root, PATH_DATA)
        self.structures = block(root, 'structure bsps')
        self.bsps = {}
        self.read_stamps = {}

    def cover_samples(self, outline, bottom, top, settings, bsp, active_bsps, *, frame=None, to_area=None):
        polygon = tuple((p[0], p[1]) for p in outline)
        xmin, xmax = min(x for x, _ in polygon), max(x for x, _ in polygon)
        ymin, ymax = min(y for _, y in polygon), max(y for _, y in polygon)
        count = 0
        for index, data in enumerate(self.data):
            if not active_bsps & (1 << index) or frame is None and bsp >= 0 and index != bsp:
                continue
            sectors = block(data, 'sectors')
            if frame is None:
                mask = SECTOR_WALKABLE | SECTOR_MOBILE
                allowed = {i for i, row in enumerate(sectors)
                           if unpack_from('<H', row.raw)[0] & mask == SECTOR_WALKABLE}
            else:
                allowed = {i for i in cover_sectors(data, frame)
                           if i < len(sectors) and unpack_from('<H', sectors[i].raw)[0] & SECTOR_WALKABLE}
            if not allowed:
                continue
            vertices = tuple(unpack('<3f', row.raw) for row in block(data, 'vertices'))
            for row in block(data, 'links'):
                ai, bi, flags, _, _, _, left, right = unpack('<HHHhhhhh', row.raw)
                adjacent = {left, right} & allowed
                if (not flags & COVER_LINK_FLAGS or not adjacent
                        or ai >= len(vertices) or bi >= len(vertices)):
                    continue
                a, b = vertices[ai], vertices[bi]
                ends = (to_area(a), to_area(b)) if to_area else (a, b)
                if not any(xmin <= x <= xmax and ymin <= y <= ymax and inside(x, y, polygon) for x, y, _ in ends):
                    continue
                for position in cover_offsets(a, b, left, settings):
                    x, y, z = to_area(position) if to_area else position
                    if bottom - COVER_CAST_ABOVE <= z <= top + COVER_CAST_BELOW and inside(x, y, polygon):
                        count += 1
                        if count > MAX_COVER_SAMPLES:
                            raise ValueError('Use a smaller outline to sample at most 4,096 cover positions at once.')
                        yield index, adjacent, position

    def structure_path(self, index):
        row = self.structures[index]
        for name in ('local structure bsp', 'structure bsp'):
            ref = self.document.reference(row, name)
            if ref is not None:
                path = dependency_path(self.document.tags_root, ref.RelativePathWithExtension)
                if path.is_file():
                    return path
        raise ValueError(f'Structure BSP {index} is missing. Restore the tag before attaching points.')

    def structure(self, index):
        if index not in self.bsps:
            path = self.structure_path(index)
            bsp = self.documents.enter_context(TagDocument(path, tags_root=path.parent, game='reach', must_exist=True))
            self.bsps[index] = bsp.tag.root()
        return self.bsps[index]

    def instance_surface(self, data, hit):
        instances = block(data, 'instanced geometry refs')
        if not 0 <= hit.instance < len(instances):
            return None
        index = value(instances[hit.instance], 'pathfinding object_index')
        objects = block(data, 'object refs')
        if not 0 <= index < len(objects):
            return None
        bsps = block(objects[index], 'bsps')
        if len(bsps) != 1:
            return None
        refs = block(bsps[0], 'bsp2d refs')
        if not 0 <= hit.surface < len(refs):
            return None
        placements = block(self.structure(hit.bsp), 'instanced geometry instances')
        if hit.instance >= len(placements):
            return None
        placement = placements[hit.instance]
        scale = value(placement, 'scale')
        if not isfinite(scale) or scale <= 0:
            return None
        axes = tuple(value(placement, name).to_array() for name in ('forward', 'left', 'up'))
        normal = tuple(sum(a * b for a, b in zip(hit.normal, axis)) for axis in axes)
        offset = tuple(a - b for a, b in zip(hit.position, value(placement, 'position').to_array()))
        local = tuple(sum(a * b for a, b in zip(offset, axis)) / scale for axis in axes)
        if not all(map(isfinite, (*normal, *local))) or not any(normal):
            return None
        return value(refs[hit.surface], 'node ref or sector ref'), plane_point(normal, local)

    def check(self, hit, bsp=-1):
        if (hit is None or hit.kind not in (1, 3) or hit.reference_frame != -1
                or bsp >= 0 and hit.bsp != bsp or not 0 <= hit.bsp < min(len(self.data), len(self.structures))
                or not upward(hit.normal)):
            return False
        data = self.data[hit.bsp]
        sectors = block(data, 'sectors')
        if (not 0 <= hit.sector < len(sectors)
                or not sectors[hit.sector].field('Path-finding sector flags').get_flag('sector walkable')):
            return False
        if hit.kind == 3:
            surface = self.instance_surface(data, hit)
            if surface is None:
                return False
            ref, (x, y) = surface
        else:
            refs = block(data, 'bsp2d refs')
            if not 0 <= hit.surface < len(refs):
                return False
            ref = value(refs[hit.surface], 'node ref or sector ref')
            x, y, _ = hit.position
        return self.contains_sector(data, ref, hit.sector, (x, y))

    @staticmethod
    def contains_sector(data, ref, sector, point=None):
        return any(leaf == sector for leaf in SurfaceLookup.projected_sectors(data, ref, point))

    def outside_world_sector(self, bsp, surface, position):
        if not 0 <= bsp < len(self.data):
            return False
        data = self.data[bsp]
        refs = block(data, 'bsp2d refs')
        if not 0 <= surface < len(refs):
            return False
        ref = value(refs[surface], 'node ref or sector ref')
        return set(self.projected_sectors(data, ref, position[:2])) == {-1}

    @staticmethod
    def projected_sectors(data, ref, point):
        nodes = block(data, 'bsp2d nodes')
        pending = [ref]
        visited = set()
        while pending:
            ref = pending.pop()
            if ref >= 0 or ref == -1:
                yield ref
                continue
            if ref in visited:
                continue
            visited.add(ref)
            index = ref & 0x7fffffff
            if index >= len(nodes):
                continue
            row = nodes[index]
            if point is None:
                pending.extend((value(row, 'left child'), value(row, 'right child')))
                continue
            x, y = point
            plane = value(row, 'plane')
            side = plane.i * x + plane.j * y - plane.d
            # On an edge, a float32 round trip can select either adjacent leaf.
            if side >= -.0001:
                pending.append(value(row, 'left child'))
            if side <= .0001:
                pending.append(value(row, 'right child'))

    def check_moving(self, hit, frame):
        if (hit.kind != 4 or not upward(hit.normal) or not 0 <= hit.bsp < min(len(self.data), len(self.structures))):
            return False
        data = self.data[hit.bsp]
        sectors = block(data, 'sectors')
        if (not 0 <= hit.sector < len(sectors)
                or not sectors[hit.sector].field('Path-finding sector flags').get_flag('sector walkable')):
            return False
        for node in moving_nodes(data, frame):
            refs = block(node, 'bsp2d refs')
            if 0 <= hit.surface < len(refs):
                ref = value(refs[hit.surface], 'node ref or sector ref')
                # Sapien tested the contact against this tree. Verify that the
                # reported sector belongs to the node before using its index.
                if self.contains_sector(data, ref, hit.sector):
                    return True
        return False

    def cluster(self, hit):
        count = len(block(self.structure(hit.bsp), 'clusters'))
        return hit.cluster if 0 <= hit.cluster < count else 0 if count == 1 else -1


def upward(normal):
    return all(map(isfinite, normal)) and normal[2] > max(abs(normal[0]), abs(normal[1]), .2)


def plane_point(normal, local):
    # A world floor can be a wall in the collision model. Reach prefers Z,
    # then Y on ties, and swaps the projected axes on negative-facing planes.
    axis = max((2, 1, 0), key=lambda index: abs(normal[index]))
    first, second = (axis + 1) % 3, (axis + 2) % 3
    if normal[axis] < 0:
        first, second = second, first
    return local[first], local[second]


def generate(path, root, expected_revision, bsp, samples, bottom, top, cast, *, trace=None, retained=(), clearance=0.):
    with read_only_tags(), ExitStack() as documents, ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        check_revision(document, expected_revision, revision(document))
        lookup = SurfaceLookup(document, documents)
        hits = []
        length = top - bottom
        for x, y in samples:
            origin = x, y, top
            candidates = trace_column(trace, origin, (0., 0., -length)) if trace else (cast(origin, length),)
            for hit in candidates:
                if (lookup.check(hit, bsp) and bottom - .0001 <= hit.position[2] <= top + .0001
                        and hypot(hit.position[0] - x, hit.position[1] - y) <= .005
                        and has_clearance(hit.position, retained, clearance)):
                    hits.append(hit)
                    check_point_count(hits)
        return tuple(hits)


def update_area_mean(area, positions):
    if not positions or value(area, 'runtime reference frame') != -1:
        return
    mean = tuple(sum(point[i] for point in positions) / len(positions) for i in range(3))
    deviation = sqrt(sum(dist(point, mean) ** 2 for point in positions) / len(positions))
    set_position(area, 'runtime relative mean point', mean)
    area.field('runtime standard deviation').set(deviation)


def resolve_point(lookup, position, bsp, cast, *, exact=False):
    x, y, z = position
    reach = attachment_reach(position)
    hit = cast((x, y, z + reach), 2 * reach)
    if lookup.check(hit, bsp) and dist(hit.position, position) <= reach:
        return hit.bsp, hit.sector, lookup.cluster(hit)
    if not exact:
        hit = cast((x, y, z + .2), .55)
        if lookup.check(hit, bsp):
            return hit.bsp, hit.sector, lookup.cluster(hit)


def attach_point(point, binding):
    bsp, sector, cluster = binding
    if value(point, 'reference frame') == -1:
        point.field('structure bsp').set(bsp)
    point.field('bsp index').set(bsp if sector >= 0 else -1)
    point.field('sector index').set(sector)
    point.field('cluster index').set(cluster)


def air_position(row):
    flags = row.field('flags')
    if flags.get_flag('automatically generated') and not flags.get_flag('ground point'):
        if (position := world_position(row, 'position (local)')) is not None:
            return tuple(position)


def air_binding(locations, position, bsp):
    location = locations.get(position)
    if location is not None and (bsp < 0 or location[0] == bsp):
        return location[0], -1, location[1]


def include_airborne_bsp(zone, binding):
    bsp, sector, _ = binding
    if sector == -1:
        mask, = unpack_from('<H', zone.raw, 34)
        if not mask & (1 << bsp):
            zone.field('runtime bsp flags').set(mask | (1 << bsp))


def update_area(area, points, clusters):
    positions = [position for point in points if (position := world_position(point, 'position (local)')) is not None]
    update_area_mean(area, positions)
    occupancy = area.field('cluster occupancy').as_array()
    for cluster in clusters:
        word, bit = divmod(cluster, 32)
        if word < len(occupancy):
            field = occupancy[word].field('bitvector data')
            mask = (field.value | (1 << bit)) & 0xffffffff
            field.set(mask - 0x100000000 if mask >= 0x80000000 else mask)


def changed_firing_rows(document, saved):
    from .scenario_navigation_structure import remap_key

    for key, points in navigation.firing_changes(saved.changes):
        original_zone = int(key.split(':')[0])
        zone_index, area_index = map(int, remap_key(key, saved.zone_indices, saved.area_indices).split(':'))
        zone = at(block(document.tag.root(), 'zones'), zone_index)
        area = at(block(zone, 'areas'), area_index)
        rows = block(zone, 'firing positions')
        indices = saved.point_indices.get(original_zone, {})
        yield key, value(area, 'bsp index'), [(p, at(rows, int(indices.get(p, p)))) for p in points]


def is_world_ground(row):
    return value(row, 'reference frame') == -1 and row.field('flags').get_flag('ground point')


def world_request(row, bsp, addition):
    if is_world_ground(row):
        position = world_position(row, 'position (local)')
        if position is not None:
            return navigation.WorldGroundPoint(tuple(position), bsp, bool(addition and addition.get('generated')))


def prepare_save(path, root, edit, cast, *, bind_moving=None, bind_airborne=None):
    """Resolve changed firing rows against an in-memory preview of the save."""
    stamp = sha256(path.read_bytes()).hexdigest()
    with read_only_tags(), ExitStack() as documents, ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        structures = bsp_stamps(document, root)
        ground = {}
        lookup = SurfaceLookup(document, documents)

        def resolve_ground(document, request):
            if request not in ground:
                if isinstance(request, navigation.MovingGroundPoint):
                    ground[request] = bind_moving(document, request) if bind_moving else None
                else:
                    ground[request] = resolve_point(lookup, request.position, request.bsp, cast, exact=request.exact)
            return ground[request]

        saved = navigation.stage(document, edit, revision(document), bind_ground=resolve_ground)
        bindings = {}
        pending_air = []
        for key, bsp, rows in changed_firing_rows(document, saved):
            attached = bindings[tuple(map(int, key.split(':')))] = {}
            for point, row in rows:
                request = world_request(row, bsp, saved.changes[key].get('added', {}).get(point))
                if request is not None:
                    attached[point] = resolve_ground(document, request)
                elif is_world_ground(row):
                    attached[point] = None
                elif (position := air_position(row)) is not None:
                    pending_air.append((attached, point, position, bsp))
        locations = bind_airborne(tuple(p for _, _, p, _ in pending_air)) if bind_airborne and pending_air else {}
        for attached, point, position, bsp in pending_air:
            attached[point] = air_binding(locations, position, bsp)
        check_bsps(structures)
        return SaveAttachments(stamp, structures, bindings, ground)


def apply_area_bindings(document, saved, areas):
    scene = document.tag.root()
    zones = block(scene, 'zones')
    pending = navigation.shape_changes(saved.changes)
    for (zone_index, area_index), bindings in areas.items():
        from .scenario_navigation_structure import remap_key
        original_zone = zone_index
        original_area = area_index
        zone_index, area_index = map(int, remap_key(f'{zone_index}:{area_index}', saved.zone_indices, saved.area_indices).split(':'))
        zone = at(zones, zone_index)
        area = at(block(zone, 'areas'), area_index)
        rows = block(zone, 'firing positions')
        indices = saved.point_indices.get(original_zone, {})
        clusters = set()
        for key, binding in bindings.items():
            if binding is None:
                pending.add(f'{original_zone}:{original_area}')
                continue
            row = at(rows, int(indices.get(key, key)))
            attach_point(row, binding)
            if binding[1] >= 0 and value(row, 'reference frame') >= 0:
                row.field('structure bsp').set(-1)
            include_airborne_bsp(zone, binding)
            bsp, _, cluster = binding
            if cluster >= 0 and bsp == value(area, 'bsp index'):
                clusters.add(cluster)
        update_area(area, (point for point in rows if value(point, 'area') == area_index), clusters)
    invalidate_task_connectivity(scene)
    return replace(saved, revision=revision(document), geometry_changed=bool(pending), pending_areas=frozenset(pending))


def reattach(path, root, expected_revision, key, cast, *, bind_airborne=None):
    stamp = sha256(read_bytes(path)).hexdigest()
    with read_only_tags(), ExitStack() as documents, ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        check_revision(document, expected_revision, revision(document))
        checks = pathfinding.dependencies(document)
        source_inputs = pathfinding.inputs(document)
        scene = document.tag.root()
        zone = at(block(scene, 'zones'), key[0])
        area = at(block(zone, 'areas'), key[1])
        lookup = SurfaceLookup(document, documents)
        resolved = unresolved = 0
        clusters = set()
        points = [point for point in block(zone, 'firing positions') if value(point, 'area') == key[1]]
        bsp = value(area, 'bsp index')
        air = {i: position for i, point in enumerate(points) if value(point, 'sector index') == -1
               and (position := air_position(point)) is not None} if bind_airborne is not None else {}
        locations = bind_airborne(tuple(air.values())) if air else {}
        for i, point in enumerate(points):
            if i in air:
                binding = air_binding(locations, air[i], bsp)
            else:
                position = world_position(point, 'position (local)')
                if position is None or not point.field('flags').get_flag('ground point'):
                    continue
                binding = resolve_point(lookup, position, bsp, cast)
            if binding is None:
                unresolved += 1
                continue
            attach_point(point, binding)
            include_airborne_bsp(zone, binding)
            hit_bsp, _, cluster = binding
            if cluster >= 0 and hit_bsp == bsp:
                clusters.add(cluster)
            resolved += 1
        if not resolved:
            raise ValueError('No firing points matched a walkable surface or airborne cluster in the loaded BSPs.')
        update_area(area, points, clusters)
        invalidate_task_connectivity(scene, {key})
        pathfinding.checkpoint(root, checks)
        return pathfinding.Build(stamp, source_inputs, checks, pathfinding.pack(document, full=False),
                                 resolved, unresolved, area=key)
