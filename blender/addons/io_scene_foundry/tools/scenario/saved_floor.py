"""Resolve a short downward cast against Reach's saved collision and navigation."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from functools import lru_cache
from math import atan2, cos, dist, inf, isfinite, sin

from mathutils import Matrix, Vector
from mathutils.bvhtree import BVHTree
from mathutils.geometry import intersect_ray_tri, tessellate_polygon

from ...tags.prefab import ReachGeometryDocument
from ...tags import scenario_floor_points as floors, scenario_reference_frames
from ...tags.model import ModelDocument
from ...tags.object import ObjectDocument
from ...tags.scenario_ai import block, value
from ...tags.scenario_acoustics import point_cluster
from ...tags.scenario_attachment_markers import field
from ...tags.scenario_floor_points import attachment_reach, moving_nodes, plane_point, upward
from ...tags.scenario_navigation import MovingGroundPoint
from ...tags.scenario_pathfinding import file_stamp
from ...tags.scenario_save_history import current, revision
from ...tags.scenario_structure_inspection import dependency_path


_executor = None


def submit(function, *args):
    global _executor
    if _executor is None:
        _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Foundry navigation collision')
    return _executor.submit(function, *args)


def close():
    global _executor
    if _executor:
        _executor.shutdown(wait=False, cancel_futures=True)
        _executor = None
    bounds_and_instances.cache_clear()
    collision_tree.cache_clear()
    node_parts.cache_clear()
    cluster_tree.cache_clear()


def overlaps(bounds, origin, depth):
    x, y, z = origin
    return (bounds[0] <= x <= bounds[1] and bounds[2] <= y <= bounds[3]
            and bounds[4] <= z and bounds[5] >= z - depth)


def read_version(lookup, path, stamp):
    if lookup.read_stamps.setdefault(path, stamp) != stamp:
        raise ValueError(f'{path.name} changed during navigation editing. Try the edit again.')
    history = current()
    return revision(history.reads[path]) if history and path in history.reads else stamp


@lru_cache(maxsize=32)
def bounds_and_instances(path, version):
    with ReachGeometryDocument(path, path.parent) as document:
        root = document.tag.root()
        limits = [value(root, 'world bounds ' + axis) for axis in 'xyz']
        bounds = tuple(number for limit in limits for number in (limit.lower, limit.upper))
        instances = []
        for index, row in enumerate(block(root, 'instanced geometry instances')):
            if row.field('flags').get_flag('render only'):
                continue
            extent = tuple(value(row, 'bounds ' + side) for side in ('x0', 'x1', 'y0', 'y1', 'z0', 'z1'))
            axes = Matrix(tuple(value(row, name).to_array() for name in ('forward', 'left', 'up')))
            instances.append((extent, index, value(row, 'instance definition'), axes,
                              Vector(value(row, 'position').to_array()), value(row, 'scale')))
        return bounds, instances


@lru_cache(maxsize=32)
def collision_tree(path, version, definition):
    with ReachGeometryDocument(path, path.parent) as document:
        if definition is None:
            geometry = document.structure_collision()
        else:
            definitions = document._instance_definition_block()
            if not 0 <= definition < len(definitions):
                raise ValueError(f'{path.name} contains an invalid collision instance definition.')
            geometry = document.instance_collision(definitions[definition], definition)
        return surface_tree(path, geometry)


def surface_tree(path, geometry):
    if geometry is None:
        return None
    polygons, faces = [], []
    for surface, polygon in zip(geometry.surfaces, geometry.polygons, strict=True):
        if surface.invalid or not polygon:
            continue
        if not 0 <= surface.plane_index < len(geometry.planes):
            raise ValueError(f'{path.name} contains a collision surface with an invalid plane.')
        normal = Vector(geometry.planes[surface.plane_index][:3])
        faces.append((surface.index, -normal if surface.negated else normal, surface.two_sided, polygon))
        polygons.append(polygon)
    if polygons:
        return BVHTree.FromPolygons(geometry.vertices, polygons), faces, geometry.vertices


def cast(mesh, start, direction, distance):
    if mesh is None:
        return None
    tree, faces, vertices = mesh
    _, _, index, travel = tree.ray_cast(start, direction, distance)
    if index is None:
        return None
    surface, normal, two_sided, _ = faces[index]
    if two_sided or normal.dot(direction) < 0:
        return surface, normal, travel

    # A thin floor can have two one-sided surfaces in exactly the same plane.
    # Stepping the ray past the back face would also skip the walkable side.
    # Query just the faces near this short segment, then test their triangles.
    ray = direction.normalized()
    radius = distance * .5
    nearby = tree.find_nearest_range(start + radius * ray, radius + .00001)
    nearest = None
    for index in {hit[2] for hit in nearby}:
        surface, normal, two_sided, polygon = faces[index]
        if not two_sided and normal.dot(ray) >= 0:
            continue
        points = [Vector(vertices[i]) for i in polygon]
        for a, b, c in tessellate_polygon([points]):
            hit = intersect_ray_tri(points[a], points[b], points[c], ray, start, True)
            if hit is None:
                continue
            travel = (hit - start).dot(ray)
            if 0 <= travel <= distance and (nearest is None or travel < nearest[2]):
                nearest = surface, normal, travel
    return nearest


@dataclass(frozen=True)
class Contact:
    bsp: int
    surface: int
    instance: int
    position: tuple
    normal: tuple


def contacts(path, version, bsp, origin, depth):
    bounds, instances = bounds_and_instances(path, version)
    if not overlaps(bounds, origin, depth):
        return
    down = Vector((0., 0., -1.))
    if hit := cast(collision_tree(path, version, None), origin, down, depth):
        surface, normal, travel = hit
        yield Contact(bsp, surface, -1, tuple(origin + travel * down), tuple(normal))
    for extent, index, definition, axes, center, scale in instances:
        if not overlaps(extent, origin, depth):
            continue
        if not isfinite(scale) or scale <= 0:
            raise ValueError(f'{path.name} has an invalid scale on collision instance {index}.')
        if hit := cast(collision_tree(path, version, definition), (axes @ (origin - center)) / scale,
                       axes @ down, depth / scale):
            surface, normal, travel = hit
            yield Contact(bsp, surface, index, tuple(origin + (travel * scale) * down), tuple(axes.transposed() @ normal))


def walkable_sector(lookup, data, ref, xy, *, mobile=False):
    leaves = set(lookup.projected_sectors(data, ref, xy))
    if len(leaves) == 1:
        index = leaves.pop()
        sectors = block(data, 'sectors')
        if 0 <= index < len(sectors):
            flags = sectors[index].field('Path-finding sector flags')
            if flags.get_flag('sector walkable') and flags.get_flag('sector mobile') == mobile:
                return index


def world_contact(lookup, position, bsp, above, length):
    if len(position) != 3 or not all(map(isfinite, position)):
        raise ValueError('Choose a finite navigation point position.')
    origin = Vector((*position[:2], position[2] + above))
    hits = []
    for index in range(len(lookup.structures)):
        if bsp not in (-1, index):
            continue
        path = lookup.structure_path(index)
        stamp = file_stamp(path)
        version = read_version(lookup, path, stamp)
        hits.extend(contacts(path, version, index, origin, length))
        if file_stamp(path) != stamp:
            raise ValueError(f'{path.name} changed while checking waypoint collision. Try the edit again.')
    highest = max((hit.position[2] for hit in hits), default=None)
    sectors = {}
    for hit in hits:
        if highest - hit.position[2] > .0001:
            continue
        if not upward(hit.normal) or hit.bsp >= len(lookup.data):
            break
        data = lookup.data[hit.bsp]
        if hit.instance >= 0:
            binding = lookup.instance_surface(data, hit)
        else:
            refs = block(data, 'bsp2d refs')
            binding = ((value(refs[hit.surface], 'node ref or sector ref'), hit.position[:2])
                       if hit.surface < len(refs) else None)
        if binding is None:
            break
        index = walkable_sector(lookup, data, *binding)
        if index is None:
            break
        key = hit.bsp, index
        if key not in sectors or hit.position[2] > sectors[key].position[2]:
            sectors[key] = hit
    else:
        if len(sectors) == 1:
            (_, index), hit = sectors.popitem()
            return hit, index


def sector(lookup, position, bsp=-1):
    result = world_contact(lookup, position, bsp, .2, .75)
    if result:
        hit, index = result
        return hit.bsp, index
    raise ValueError('Place the waypoint on a floor inside one walkable sector of the saved map.')


@lru_cache(maxsize=16)
def cluster_tree(path, version):
    with ReachGeometryDocument(path, path.parent) as document:
        return document.portal_collision_tree()


def world_cluster(lookup, hit):
    count = len(block(lookup.structure(hit.bsp), 'clusters'))
    if count == 1:
        return 0
    path = lookup.structure_path(hit.bsp)
    stamp = file_stamp(path)
    version = read_version(lookup, path, stamp)
    tree = cluster_tree(path, version)
    if file_stamp(path) != stamp:
        raise ValueError(f'{path.name} changed while checking the firing point’s cluster.')
    if tree and tree['clusters']:
        # A point exactly on the floor can classify as solid. Use the free
        # side of the contact plane, within the map's float32 position tolerance.
        sample = Vector(hit.position) + attachment_reach(hit.position) * Vector(hit.normal)
        cluster = point_cluster(tree, sample)
        if 0 <= cluster < count:
            return cluster
    return -1


def firing_binding(lookup, request, anchors):
    if isinstance(request, MovingGroundPoint):
        anchor = anchors.get(request.frame)
        if anchor is None or not anchor.rest or not anchor.moving_surface:
            raise ValueError('Choose a model node with a saved pose and walkable navigation for this firing point.')
        bsp, index = moving_sector(lookup, request.position, request.frame, anchor,
                                   previous_bsp=request.previous_bsp, area_bsp=request.area_bsp, exact=request.exact)
        cluster = request.previous_cluster if bsp == request.previous_bsp else -1
        return bsp, index, cluster
    reach = attachment_reach(request.position)
    contact = world_contact(lookup, request.position, request.bsp, reach, 2 * reach)
    if contact is None and not request.exact:
        contact = world_contact(lookup, request.position, request.bsp, .2, .55)
    if contact:
        hit, index = contact
        return hit.bsp, index, world_cluster(lookup, hit)


def firing_attachments(document, saved, deferred):
    from .ai_frame_preview import saved_anchors

    anchors = saved_anchors(document, {request.frame for request in deferred.values()
                                       if isinstance(request, MovingGroundPoint)})
    bindings = {}
    resolved = {}
    pending = dict(deferred)
    with ExitStack() as stack:
        lookup = floors.SurfaceLookup(document, stack)
        for key, bsp, rows in floors.changed_firing_rows(document, saved):
            area = bindings[tuple(map(int, key.split(':')))] = {}
            additions = saved.changes[key].get('added', {})
            for point, row in rows:
                required = pending.pop((key, point), None)
                request = required or floors.world_request(row, bsp, additions.get(point))
                if request is None:
                    if floors.is_world_ground(row) or floors.air_position(row) is not None:
                        area[point] = None
                    continue
                if request not in resolved:
                    resolved[request] = firing_binding(lookup, request, anchors)
                area[point] = resolved[request]
                if required and area[point] is None:
                    raise ValueError(f'Area {key}, firing point {point}: choose a walkable surface in the destination frame.')
    if pending:
        raise ValueError('The firing point rows changed before their floor attachments could be verified.')
    return bindings, lookup.read_stamps


@dataclass(frozen=True)
class MovingPart:
    selector: int
    count: int
    unique_count: bool
    mesh: object

    def matches(self, node):
        packed = value(node, 'bsp reference') & 0xffffffff
        if self.count != len(block(node, 'bsp2d refs')):
            return False
        if packed == self.selector:
            return True
        # Shipped navigation can use permutation zero even when the current
        # collision model orders 'default' second. Accept a reordered part
        # only if its surface count identifies it within that region/BSP/node.
        return (self.unique_count and (packed & 0x00ff0000) == 0
                and packed == (self.selector & 0xff00ffff))


@lru_cache(maxsize=16)
def node_parts(path, version, node_name, model_path, model_version, variant):
    """Keep alternatives grouped by region so mutually exclusive meshes never occlude each other."""
    with ReachGeometryDocument(path, path.parent) as document, ModelDocument(
            model_path, tags_root=model_path.parent, game='reach', must_exist=True) as model:
        root = document.tag.root()
        nodes = [i for i, row in enumerate(block(root, 'nodes')) if value(row, 'name') == node_name]
        if len(nodes) != 1:
            raise ValueError(f'The collision model has no unique node named {node_name}.')
        regions = block(root, 'regions')
        names = {value(r, 'name'): tuple(value(p, 'name') for p in block(r, 'permutations')) for r in regions}
        variants = model.get_model_variants()
        if variant and variant not in variants:
            raise ValueError(f'{model_path.name} has no model variant named {variant}.')
        choices = model._variant_region_choices(variant or next(iter(variants), ''), state=0, render_regions=names,
                                                collision=True)
        result = []
        for ri, region in enumerate(regions):
            name = value(region, 'name')
            options = names[name]
            parts = {}
            sizes = {}
            for pi, permutation in enumerate(block(region, 'permutations')):
                items = []
                for bi, bsp in enumerate(block(permutation, 'bsps')):
                    if value(bsp, 'node index') != nodes[0]:
                        continue
                    collision = bsp.field('bsp').as_struct()
                    count = len(block(collision, 'surfaces'))
                    sizes[bi, count] = sizes.get((bi, count), 0) + 1
                    items.append((pi, bi, collision, count))
                if options[pi] in parts:
                    raise ValueError(f'{name}: the collision model contains duplicate permutation names.')
                parts[options[pi]] = items
            if not any(parts.values()):
                continue
            default = 'default' if 'default' in options else options[0]
            alternatives = []
            for permutation in dict.fromkeys(p for p, _ in choices.get(name, ((default, 1.),))):
                if permutation and permutation not in parts:
                    raise ValueError(f'{name}: no saved collision permutation named {permutation}.')
                meshes = []
                for pi, bi, collision, count in parts.get(permutation, ()):
                    geometry = document._collision_bsp(collision, large=False, label=f'{name}/{permutation}/{node_name}')
                    selector = (ri << 24) | (pi << 16) | (bi << 8) | nodes[0]
                    meshes.append(MovingPart(selector, count, sizes[bi, count] == 1, surface_tree(path, geometry)))
                alternatives.append(meshes)
            result.append(alternatives)
        return result


def node_contacts(regions, origin, down, length, tolerance):
    """Find all contacts that could be first for any permitted choice in each region."""
    guaranteed_distance = inf
    candidates = []
    for alternatives in regions:
        distances = []
        for parts in alternatives:
            hits = [(part, hit) for part in parts if (hit := cast(part.mesh, origin, down, length)) is not None]
            nearest = min((hit[2] for _, hit in hits), default=inf)
            candidates.extend((part, hit) for part, hit in hits if hit[2] <= nearest + tolerance)
            distances.append(nearest)
        if distances:
            guaranteed_distance = min(guaranteed_distance, max(distances))
    if guaranteed_distance < inf:
        return [(part, hit) for part, hit in candidates if hit[2] <= guaranteed_distance + tolerance]
    return []


def moving_contact(lookup, position, frame, anchor, *, bsp=-1, previous_bsp=-1, area_bsp=-1, exact=False):
    doc = lookup.document
    owner = scenario_reference_frames.placement_anchors(doc, {frame.object_id.key}).get(frame.object_id.key)
    if owner is None:
        raise ValueError('The moving floor’s placed object is missing.')
    object_path = dependency_path(doc.tags_root, owner[2])
    stamps = {object_path: file_stamp(object_path)}
    variant_field = field(owner[1], 'variant name')
    with ObjectDocument(object_path, tags_root=object_path.parent, game='reach', must_exist=True) as obj:
        ref = obj.reference_model.Path
        if ref is None:
            raise ValueError(f'{object_path.name} has no model.')
        model = dependency_path(doc.tags_root, ref.RelativePathWithExtension)
        variant = (variant_field.value if variant_field else '') or obj.get_default_variant()
    stamps[model] = file_stamp(model)
    with ModelDocument(model, tags_root=model.parent, game='reach', must_exist=True) as model_doc:
        ref = model_doc.reference_collision_model.Path
        if ref is None:
            raise ValueError(f'{model.name} has no collision model.')
        collision = dependency_path(doc.tags_root, ref.RelativePathWithExtension)
    stamps[collision] = file_stamp(collision)
    versions = {path: read_version(lookup, path, stamp) for path, stamp in stamps.items()}
    regions = node_parts(collision, versions[collision], anchor.node_name, model, versions[model], variant)
    # Collision vertices are in model-node axes. Undo the scenario frame's
    # permutation before casting from world up into the node's scaled space.
    order = frame.projection
    axes = Matrix(tuple(anchor.rest.axes[i] for i in order))
    down = axes @ Vector((0., 0., -1.))
    local = Vector(tuple(position[i] for i in order))
    reach = attachment_reach(anchor.rest.point(position, to_world=True)) if exact else .2
    origin = local - (reach / anchor.rest.scale) * down
    length = 2 * reach if exact else .55
    hits = node_contacts(regions, origin, down, length / anchor.rest.scale, .0001 / anchor.rest.scale)
    if not hits or not all(upward(axes.transposed() @ normal) for _, (_, normal, _) in hits):
        raise ValueError('Place the point on the walkable floor of its saved model node.')
    candidates = {}
    for index, data in enumerate(lookup.data):
        if bsp not in (-1, index) or index >= len(lookup.structures):
            continue
        nodes = tuple(moving_nodes(data, frame))
        sectors = set()
        for part, (face, normal, travel) in hits:
            records = [node for node in nodes if part.matches(node)]
            if len(records) != 1:
                break
            ref = value(block(records[0], 'bsp2d refs')[face], 'node ref or sector ref')
            xy = plane_point(normal, origin + travel * down)
            sectors.add(walkable_sector(lookup, data, ref, xy, mobile=True))
        else:
            if len(sectors) == 1 and None not in sectors:
                candidates[index] = sectors.pop()
    if any(file_stamp(p) != stamp for p, stamp in stamps.items()):
        raise ValueError('The model or its collision changed during the waypoint edit. Try again.')
    selected = next((i for i in (previous_bsp, area_bsp) if i in candidates), None)
    if selected is None:
        if len(candidates) > 1:
            raise ValueError('This moving floor appears in several BSPs. Choose a matching navigation BSP or verify the floor in Sapien Live View.')
        if not candidates:
            raise ValueError('The point has no unique walkable sector on this model node.')
        selected = next(iter(candidates))
    surfaces = tuple((reach - travel * anchor.rest.scale, tuple(axes.transposed() @ normal))
                     for _, (_, normal, travel) in hits)
    return selected, candidates[selected], surfaces


def moving_sector(lookup, position, frame, anchor, **options):
    return moving_contact(lookup, position, frame, anchor, **options)[:2]


def cursor_placement(path, root, reads, frame, position, heading, bsp, overrides=None):
    from ...tags.backend import read_only_tags
    from ...tags.scenario import ScenarioDocument
    from ...tags.scenario_save_history import transaction
    from .ai_frame_preview import saved_anchors

    with transaction(reads), read_only_tags(), ExitStack() as stack:
        doc = stack.enter_context(ScenarioDocument(path, tags_root=root, game='reach', must_exist=True))
        lookup = floors.SurfaceLookup(doc, stack)
        if frame is None:
            contact = world_contact(lookup, position, bsp, .2, .55)
            if contact is None:
                return None
            hit, _ = contact
            return floors.FiringPlacement(hit.position, hit.normal, heading)
        anchor = saved_anchors(doc, (frame,), overrides=overrides).get(frame)
        if anchor is None or not anchor.moving_surface:
            raise ValueError('The selected node has no saved walkable surface.')
        pose = anchor.rest
        local = pose.point(position, to_world=False)
        _, _, surfaces = moving_contact(lookup, local, frame, anchor, area_bsp=bsp)
        height, normal = surfaces[0]
        if any(abs(other_height - height) > .0001 or dist(other_normal, normal) > .001
               for other_height, other_normal in surfaces[1:]):
            raise ValueError('The model variants have different floor shapes here. Pick the active surface in Sapien Live View.')
        local = pose.point((*position[:2], position[2] + height), to_world=False)
        x, y, _ = pose.direction((cos(heading), sin(heading), 0.), to_world=False)
        return floors.FiringPlacement(local, pose.direction(normal, to_world=False), atan2(y, x), frame, pose)
