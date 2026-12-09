"""Recover editable geometry information from Halo 2 tags.

BSP render-leaf references identify an index-buffer offset and a BSP3D node.
The parallel collision leaf supplies BSP2D trees for that node's plane.
Only those trees' surfaces may own the referenced render triangle.
"""
from collections import defaultdict
from dataclasses import replace
from functools import cached_property
from math import dist, isclose
from zlib import error as ZlibError

from mathutils import Vector
from mathutils.kdtree import KDTree

from ..legacy.jms_format import JMS

from .classic_geometry import _area, _subtract
from .prefab import StructureBspSurfaceMapping


class RenderSourceWinding:
    """Identify authored fronts of the opposing faces emitted by Tool."""

    # Tool can weld nearly coincident source positions during import. Match
    # both position and UV at every corner before using the source winding.
    _position_tolerance = 0.0002  # Tag units (JMS coordinates divided by 100).
    _uv_tolerance = 0.00001

    def __init__(self, document):
        self.document = document

    @cached_property
    def _groups(self):
        groups = defaultdict(list)
        for source in self.document.import_info_sources():
            if source.suffix != '.jms':
                continue
            try:
                jms = JMS.from_bytes(source.decompressed_data())
            except (ValueError, ZlibError):
                continue  # The compiled geometry can still be imported.
            for key, triangles in jms.triangle_groups().items():
                faces = groups[tuple(value.casefold() for value in key)]
                for triangle in triangles:
                    vertices = [jms.vertices[i] for i in triangle.vertices]
                    if all(vertex.uvs for vertex in vertices):
                        points = tuple(Vector(vertex.position) / 100 for vertex in vertices)
                        uvs = tuple((vertex.uvs[0][0], 1 - vertex.uvs[0][1]) for vertex in vertices)
                        faces.append((points, uvs))

        indexed = {}
        for key, faces in groups.items():
            if not faces:
                continue
            tree = KDTree(len(faces))
            for index, (points, _) in enumerate(faces):
                tree.insert(self._centre(points), index)
            tree.balance()
            indexed[key] = (faces, tree)
        return indexed

    @staticmethod
    def _centre(points):
        return (points[0] + points[1] + points[2]) / 3

    @staticmethod
    def _normal(points):
        return (points[1] - points[0]).cross(points[2] - points[0]).normalized()

    def flip(self, record, scopes, indices):
        points = tuple(Vector(record.positions[i]) for i in indices)
        uvs = tuple(record.texcoords[i] for i in indices)
        centre, normal = self._centre(points), self._normal(points)
        directions = set()
        for scope in scopes:
            group = self._groups.get(scope)
            if group is None:
                continue
            faces, tree = group
            for _, index, _ in tree.find_range(centre, self._position_tolerance):
                source_points, source_uvs = faces[index]
                matches = [{j for j, (source_point, source_uv) in enumerate(zip(source_points, source_uvs))
                            if (point - source_point).length <= self._position_tolerance
                            and dist(uv, source_uv) <= self._uv_tolerance}
                           for point, uv in zip(points, uvs)]
                if all(len(match) == 1 for match in matches) and len(set.union(*matches)) == 3:
                    alignment = normal.dot(self._normal(source_points))
                    if abs(alignment) >= 0.98:
                        directions.add(alignment < 0)
        return directions.pop() if len(directions) == 1 else None


# Tag-space tolerance, independent of the Blender import scale. The relative
# area cap below keeps genuinely small surfaces from being discarded.
_COVERAGE_TOLERANCE = 2e-5


def _area_tolerance(polygon, area, distance):
    perimeter = sum(dist(a, b) for a, b in zip(polygon, polygon[1:] + polygon[:1]))
    return min(area * .001, distance * perimeter)


def _surface_coverage(points, plane, candidates, *, tolerance=_COVERAGE_TOLERANCE):
    """Return real render matches and the collision area they do not cover.

    A leaf reference identifies candidate surfaces, not complete coverage.
    Reject rounding-sized edge contacts, then subtract the union of the
    accepted triangles. Work relative to one corner to avoid cancellation.
    """
    origin = points[0]
    drop = max(range(3), key=lambda axis: abs(plane[axis]))
    axes = [axis for axis in range(3) if axis != drop]

    def project(vertices):
        return [tuple(p[a] - origin[a] for a in axes) for p in vertices]

    polygon = project(points)
    area = _area(polygon)
    if not area:
        return (), []
    # BSP surfaces are normally convex. Triangulate a concave outline before
    # clipping so disconnected remainders cannot become a bridged polygon.
    turns = [(b[0]-a[0])*(c[1]-b[1]) - (b[1]-a[1])*(c[0]-b[0])
             for a, b, c in zip(polygon, polygon[1:]+polygon[:1], polygon[2:]+polygon[:2])]
    if min(turns) < -area*1e-12 and max(turns) > area*1e-12:
        from mathutils import Vector
        from mathutils.geometry import tessellate_polygon
        corners = [Vector((x, y, 0)) for x, y in polygon]
        parts = [[polygon[p] if isinstance(p, int) else (p.x, p.y) for p in tri]
                 for tri in tessellate_polygon([corners])]
    else:
        parts = [polygon]

    matches, cutters = [], []
    for identity, vertices in candidates:
        clip = project(vertices)
        overlaps = [_subtract(part, clip)[1] for part in parts]
        overlap = sum(_area(piece) for piece in overlaps)
        limit = min(area, _area(clip))
        contact = sum(_area_tolerance(piece, limit, tolerance) for piece in overlaps if piece)
        if overlap > max(1e-20, contact):
            matches.append(identity)
            cutters.append(clip)
    if not matches:
        return (), [points]

    remaining = parts
    for clip in cutters:
        remaining = [piece for part in remaining for piece in _subtract(part, clip)[0]]
    if sum(_area(piece) for piece in remaining) <= _area_tolerance(polygon, area, tolerance):
        return tuple(matches), []

    def unproject(piece):
        result = []
        for point in piece:
            vertex = list(origin)
            for axis, component in zip(axes, point):
                vertex[axis] += component
            vertex[drop] -= sum(plane[axis] * point[i] for i, axis in enumerate(axes)) / plane[drop]
            result.append(tuple(vertex))
        return result

    return tuple(matches), [unproject(piece) for piece in remaining
                            if _area(piece) > _area_tolerance(piece, area, tolerance)]


def _retain_collision_remainders(record, mappings, meshes):
    """Append editable collision fragments without changing source indices."""
    vertices, surfaces, polygons = list(record.vertices), list(record.surfaces), list(record.polygons)
    resolved = []
    fragments = []
    for surface, polygon, pairs in zip(record.surfaces, record.polygons, mappings, strict=True):
        if not pairs or surface.invalid:
            resolved.append(StructureBspSurfaceMapping(surface.index, (), ()))
            continue
        candidates = []
        for face, section in sorted(pairs):
            mesh = meshes[section]
            candidates.append(((face, section), [mesh.positions[i] for i in mesh.indices[face*3:face*3+3]]))
        accepted, remaining = _surface_coverage(
            [record.vertices[i] for i in polygon], record.planes[surface.plane_index], candidates)
        resolved.append(StructureBspSurfaceMapping(surface.index, (), accepted))
        # With no accepted match, the existing whole surface remains collision
        # only. With partial coverage, import only the uncovered fragments.
        if accepted:
            fragments.extend((surface, piece) for piece in remaining)
    for source, points in fragments:
        index = len(surfaces)
        polygons.append(tuple(range(len(vertices), len(vertices)+len(points))))
        vertices.extend(points)
        surfaces.append(replace(source, index=index))
        resolved.append(StructureBspSurfaceMapping(index, (), ()))
    return replace(record, vertices=tuple(vertices), surfaces=tuple(surfaces), polygons=tuple(polygons)), resolved


def _strip_faces(doc, section, mesh):
    """Keep original strip offsets while accounting for skipped degenerates.

    The native scene expands triangles, so neither strip offsets nor lightmap
    triangle indices can be used directly as Blender polygon indices.
    """
    vertices = [tuple(doc.value(v, 'position').to_array())
                for v in doc.block(section, 'raw vertices')]
    indices = [int(doc.value(i, 'index')) & 0xffff
               for i in doc.block(section, 'strip indices')]
    offsets = {}
    face = 0
    for part in doc.block(section, 'parts'):
        start = int(doc.value(part, 'strip start index')) & 0xffff
        count = int(doc.value(part, 'strip length')) & 0xffff
        triangle_list = part.field('flags').get_flag('override triangle list')
        if start + count > len(indices):
            raise ValueError('Halo 2 render part has an invalid strip range')
        for offset in range(start, start + count - 2, 3 if triangle_list else 1):
            tri = indices[offset:offset + 3]
            if len(set(tri)) != 3 or 0xffff in tri:
                continue
            if any(i >= len(vertices) for i in tri):
                raise ValueError('Halo 2 render strip vertex is out of range')
            # Validate native decoding order before consuming authoritative IDs.
            native = mesh.indices[face * 3:face * 3 + 3]
            if len(native) != 3 or not all(any(
                    all(isclose(a, b, rel_tol=1e-6, abs_tol=1e-5) for a, b in zip(vertices[i], mesh.positions[j]))
                    for j in native) for i in tri):
                raise ValueError(f'Halo 2 native mesh {mesh.index} triangle {face} does not match strip offset {offset}')
            offsets[offset] = face
            face += 1
    if face * 3 != len(mesh.indices):
        raise ValueError('Halo 2 native triangle count does not match the source strips')
    return offsets


def surface_mappings(doc, owner, collision, meshes, sections, *, leaves_name='leaves'):
    """Return detached collision data and explicit (triangle, section) pairs."""
    record = doc._collision_bsp(collision, large=False, label='Halo 2 collision')
    render_leaves = doc.block(owner, leaves_name)
    collision_leaves = doc.block(collision, 'leaves')
    references = doc.block(owner, 'surface references')
    nodes = doc.block(collision, 'bsp3d nodes')
    planes = doc.block(collision, 'planes')
    refs2d = doc.block(collision, 'bsp2d references')
    nodes2d = doc.block(collision, 'bsp2d nodes')
    if len(render_leaves) != len(collision_leaves):
        raise ValueError('Halo 2 render and collision leaf counts differ')
    strip_faces = {index: _strip_faces(doc, sections[index], mesh) for index, mesh in meshes.items()}
    strip_counts = {index: len(doc.block(section, 'strip indices')) for index, section in sections.items()}
    surface_sets = {}

    def surfaces_for_node(root):
        root &= 0xffff
        if root in surface_sets:
            return surface_sets[root]
        pending, visited, result = [root], set(), set()
        while pending:
            node = pending.pop()
            if node == 0xffff or node in visited:
                continue
            visited.add(node)
            if node & 0x8000:
                index = node & 0x7fff
                if index >= len(record.surfaces):
                    raise ValueError('Halo 2 BSP2D surface is out of range')
                result.add(index)
            else:
                if node >= len(nodes2d):
                    raise ValueError('Halo 2 BSP2D node is out of range')
                pending.extend(int(doc.value(nodes2d[node], side)) & 0xffff
                               for side in ('left child', 'right child'))
        surface_sets[root] = result
        return result

    mappings = [set() for _ in record.surfaces]
    tested = set()
    for leaf_index, leaf in enumerate(render_leaves):
        section = int(doc.value(leaf, 'cluster')) if leaves_name == 'leaves' else next(iter(meshes), -1)
        if section not in meshes:
            continue
        first = int(doc.value(leaf, 'first surface reference index'))
        count = int(doc.value(leaf, 'surface reference count')) & 0xffff
        if first < 0 or first + count > len(references):
            if not count:
                continue
            raise ValueError('Halo 2 render leaf has an invalid surface reference range')
        collision_leaf = collision_leaves[leaf_index]
        first2d = int(doc.value(collision_leaf, 'first bsp2d reference')) & 0xffff
        count2d = int(doc.value(collision_leaf, 'bsp2d reference count')) & 0xff
        if count2d and first2d + count2d > len(refs2d):
            raise ValueError('Halo 2 collision leaf has an invalid BSP2D range')
        by_plane = defaultdict(set)
        for i in range(first2d, first2d + count2d):
            ref = refs2d[i]
            by_plane[int(doc.value(ref, 'plane')) & 0x7fff].update(
                surfaces_for_node(int(doc.value(ref, 'bsp2d node'))))
        for i in range(first, first + count):
            ref = references[i]
            node_index = int(doc.value(ref, 'bsp node index'))
            if node_index == -1:
                continue  # Explicitly not attached to a collision splitter.
            if not 0 <= node_index < len(nodes):
                raise ValueError('Halo 2 surface reference BSP3D node is out of range')
            raw = bytes(nodes[node_index].raw_bytes)
            if len(raw) != 8:
                raise ValueError('Unsupported Halo 2 packed BSP3D node')
            plane_index = int.from_bytes(raw[0:2], 'little') & 0x7fff
            if plane_index >= len(planes):
                raise ValueError('Halo 2 BSP3D plane is out of range')
            offset = int(doc.value(ref, 'strip index')) & 0xffff
            if offset + 2 >= strip_counts[section]:
                raise ValueError('Halo 2 surface reference strip offset is out of range')
            face = strip_faces[section].get(offset)
            if face is None:
                continue  # Degenerate strip connector, not an emitted triangle.
            value = doc.value(planes[plane_index], 'plane')
            plane = (value.i, value.j, value.k, value.d)
            drop = max(range(3), key=lambda axis: abs(plane[axis]))
            axes = [axis for axis in range(3) if axis != drop]
            mesh = meshes[section]
            triangle = [tuple(mesh.positions[v][a] for a in axes)
                        for v in mesh.indices[face * 3:face * 3 + 3]]
            for surface in by_plane[plane_index]:
                key = (section, face, surface)
                if key in tested or record.surfaces[surface].invalid:
                    continue
                tested.add(key)
                polygon = [tuple(record.vertices[v][a] for a in axes) for v in record.polygons[surface]]
                # BSP leaves/planes identify the candidates. The projected
                # intersection selects the owning surface within that leaf;
                # no normal/plane-distance heuristic overrides the tag links.
                _, intersection = _subtract(triangle, polygon)
                if intersection and _area(intersection) > max(1e-12, _area(triangle) * 1e-7):
                    mappings[surface].add((face, section))
    return _retain_collision_remainders(record, mappings, meshes)


def instance_placements(doc, instances, meshes=None):
    """Pair native render instances with their authoritative H2 tag records."""
    clusters = doc.block(doc.tag.root(), 'clusters')
    cluster_sources = set()
    # Clusters precede placements in the native scene. An instance may itself
    # be named cluster_0, so take only the first native occurrence of each name.
    for index in range(len(clusters)):
        native = next((item for item in instances if item['mesh_type'] == 'render'
                       and item['name'] == f'cluster_{index}' and item['object_index'] >= 0), None)
        if native is not None:
            cluster_sources.add(native['object_index'])
    native = [item for item in instances if item['mesh_type'] == 'render'
              and item['object_index'] >= 0 and item['object_index'] not in cluster_sources]
    placements = list(doc.block(doc.tag.root(), 'instanced geometry instances'))
    definitions = doc.block(doc.tag.root(), 'instanced geometries definitions')
    if len(native) != len(placements):
        if meshes is None:
            raise ValueError('Halo 2 native instance placements do not match tag placements')
        # The native decoder omits definitions with no render triangles.
        # Restore those placements from the tag so invisible blockers survive.
        collision_sources = {}
        complete = []
        for row in placements:
            definition = int(doc.value(row, 'instance definition'))
            if not 0 <= definition < len(definitions):
                raise ValueError('Halo 2 instance definition is out of range')
            render = definitions[definition].field('render info').as_struct()
            section = render.field('section info').as_struct()
            if int(doc.value(section, 'total triangle count')):
                continue
            collision_sources[definition] = None
        if len(native) != sum(int(doc.value(row, 'instance definition')) not in collision_sources
                              for row in placements):
            raise ValueError('Halo 2 native instance placements do not match tag placements')
        decoded = iter(native)
        for row in placements:
            definition = int(doc.value(row, 'instance definition'))
            if definition not in collision_sources:
                complete.append(next(decoded))
                continue
            index = collision_sources[definition]
            if index is None:
                index = len(meshes)
                collision_sources[definition] = index
                meshes.append(None)
            complete.append(dict(object_index=index, name=str(doc.value(row, 'name')),
                                 rotation=(0, 0, 0, 1), translation=(0, 0, 0), scale=1,
                                 mesh_type='render', reference=''))
        excluded = {id(item) for item in native}
        instances[:] = [item for item in instances if id(item) not in excluded] + complete
        native = complete
    sources = {}
    for item, row in zip(native, placements, strict=True):
        definition = int(doc.value(row, 'instance definition'))
        if not 0 <= definition < len(definitions):
            raise ValueError('Halo 2 instance definition is out of range')
        previous = sources.setdefault(definition, item['object_index'])
        if previous != item['object_index'] or item['name'] != str(doc.value(row, 'name')):
            raise ValueError('Halo 2 native instance identity does not match its tag definition')
    return list(zip(native, placements, strict=True))


def bsp_mappings(doc, meshes, instances):
    """Resolve native scene mesh IDs to cluster/instance mapping groups."""
    root = doc.tag.root()
    clusters = doc.block(root, 'clusters')
    cluster_instances = {}
    for instance in instances:
        if instance['mesh_type'] == 'render' and instance['object_index'] >= 0:
            cluster_instances.setdefault(instance['name'], instance)
    cluster_meshes, sections, source_ids = {}, {}, {}
    for index, cluster in enumerate(clusters):
        instance = cluster_instances.get(f'cluster_{index}')
        if instance is None:
            continue  # Empty clusters are omitted by the native extractor.
        source = instance['object_index']
        data = doc.block(cluster, 'cluster data')
        if not len(data):
            raise ValueError('Halo 2 cluster has no editable render data')
        cluster_meshes[index] = meshes[source]
        sections[index] = data[0].field('section').as_struct()
        source_ids[index] = source
    groups = []

    def geometry(owner, collision, render, sections, *, leaves_name='leaves'):
        if render:
            return surface_mappings(doc, owner, collision, render, sections, leaves_name=leaves_name)
        # A collision-only definition has no render triangles to associate.
        record = doc._collision_bsp(collision, large=False, label='Halo 2 collision')
        return record, [StructureBspSurfaceMapping(surface.index, (), ()) for surface in record.surfaces]

    collisions = doc.block(root, 'collision bsp')
    if len(collisions) > 1:
        raise ValueError('Halo 2 BSP contains multiple structure collision trees')
    if len(collisions):
        record, mappings = geometry(root, collisions[0], cluster_meshes, sections)
        groups.append((record, mappings, source_ids, True))
    definitions = doc.block(root, 'instanced geometries definitions')
    seen = set()
    for native, placement in instance_placements(doc, instances):
        definition_index = int(doc.value(placement, 'instance definition'))
        source = native['object_index']
        if (definition_index, source) in seen:
            continue
        seen.add((definition_index, source))
        if not 0 <= definition_index < len(definitions):
            raise ValueError('Halo 2 instance definition is out of range')
        definition = definitions[definition_index]
        collision = definition.field('collision info').as_struct()
        if meshes[source] is None:
            record, mappings = geometry(definition, collision, {}, {})
            groups.append((record, mappings, {0: source}, False))
            continue
        info = definition.field('render info').as_struct()
        data = doc.block(info, 'render data')
        if not len(data):
            raise ValueError('Halo 2 instance has no editable render data')
        record, mappings = geometry(
            definition, collision,
            {0: meshes[source]}, {0: data[0].field('section').as_struct()}, leaves_name='render leaves')
        groups.append((record, mappings, {0: source}, False))
    return groups
