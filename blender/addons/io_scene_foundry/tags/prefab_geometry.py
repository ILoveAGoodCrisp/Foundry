"""Classify prefab instances against an existing compiled level partition."""
from collections import defaultdict
from functools import lru_cache
from types import SimpleNamespace

from .bsp_collision_tree import portal_collision_tree, raw_resource_items
from .prefab_mopp import bounds, enclosing_box
from .prefab_transfer import block, definitions, instances, render, value
from .render_geometry import with_legacy_index_topology


def _clip(poly, distances, front):
    previous, old = poly[-1], distances[-1]
    result = []
    for point, distance in zip(poly, distances):
        if (old < 0) != (distance < 0):
            fraction = old / (old - distance)
            result.append(tuple(a + fraction * (b - a) for a, b in zip(previous, point)))
        if (distance >= 0) == front:
            result.append(point)
        previous, old = point, distance
    return result


def cluster_classifier(tree):
    """Clip triangles into non-solid leaves, preserving portal crossings.

    A subtree's cluster mask lets us skip it once all its labels have
    already been found. No solid space inherits a neighbour's cluster.
    """
    epsilon = 1 / 4096
    planes = [tuple(map(float, p)) for p in tree.planes]
    nodes = [(planes[p], back & 0xffffffff, front & 0xffffffff)
             for p, back, front in tree.nodes]

    @lru_cache(None)
    def mask(node):
        if node == 0xffffffff:
            return 0
        if node & 0x80000000:
            cluster = tree.leaf_clusters[node & 0x7fffffff]
            return 1 << cluster if cluster >= 0 else 0
        _, back, front = nodes[node]
        return mask(back) | mask(front)

    all_clusters = mask(tree.root)

    def classify(vertices, triangles):
        found = 0
        for i, j, k in triangles:
            if found == all_clusters:
                break
            pending = [(tree.root, [vertices[i], vertices[j], vertices[k]])]
            while pending:
                node, polygon = pending.pop()
                if not mask(node) & ~found:
                    continue
                if node & 0x80000000:
                    found |= mask(node)
                    continue
                (a, b, c, d), back, front = nodes[node]
                distances = [a*x + b*y + c*z - d for x, y, z in polygon]
                low, high = min(distances), max(distances)
                if low >= 0:
                    pending.append((front, polygon))
                elif high < 0:
                    pending.append((back, polygon))
                else:
                    # Ignore slivers when the opposite side has a point
                    # beyond tolerance. Intersections use the true plane.
                    if high > epsilon or low >= -epsilon:
                        pending.append((front, _clip(polygon, distances, True)))
                    if low < -epsilon or high <= epsilon:
                        pending.append((back, _clip(polygon, distances, False)))
        return tuple(i for i in range(found.bit_length()) if found & (1 << i))

    return classify


def _polygon(collision, index, surface, large=False):
    edges = block(collision, 'edges')
    mask = 0xffffffff if large else 0xffff
    first = edge = value(surface, 'first edge') & mask
    polygon = []
    for _ in range(len(edges)):
        row = edges[edge]
        if value(row, 'left surface') & mask == index:
            polygon.append(value(row, 'start vertex') & mask)
            edge = value(row, 'forward edge') & mask
        elif value(row, 'right surface') & mask == index:
            polygon.append(value(row, 'end vertex') & mask)
            edge = value(row, 'reverse edge') & mask
        else:
            raise ValueError(f"Invalid edge for collision surface {index}")
        if edge == first:
            return polygon
    raise ValueError(f"Open edge loop on collision surface {index}")


def _halo2_mesh(definition):
    data = block(definition.field('render info').as_struct(), 'render data')
    if not len(data):
        return [], []
    section = data[0].field('section').as_struct()
    vertices = [value(v, 'position').to_array() for v in block(section, 'raw vertices')]
    indices = [value(i, 'index') & 0xffff for i in block(section, 'strip indices')]
    triangles = []
    for part in block(section, 'parts'):
        begin = value(part, 'strip start index') & 0xffff
        end = begin + (value(part, 'strip length') & 0xffff)
        if end > len(indices):
            raise ValueError("Invalid Halo 2 instance strip range")
        step = 3 if part.field('flags').get_flag('override triangle list') else 1
        for offset in range(begin, end - 2, step):
            tri = indices[offset:offset + 3]
            if len(set(tri)) == 3 and 0xffff not in tri:
                triangles.append(tri)
    return vertices, triangles


def _decode(tag):
    root = tag.root()
    compression = [-1] * len(render(root, 'meshes'))
    for definition in definitions(root):
        index = value(definition, 'mesh index')
        if 0 <= index < len(compression):
            compression[index] = value(definition, 'compression index')
    return with_legacy_index_topology(tag).sbsp_render_meshes(compression)


def _geometry(definition, meshes):
    info = definition.field('collision info').as_struct()
    vertices = [value(v, 'point').to_array() for v in block(info, 'vertices')]
    faces = [_polygon(info, i, s) for i, s in enumerate(block(info, 'surfaces'))]
    if meshes is None:
        positions, triangles = _halo2_mesh(definition)
    else:
        index = value(definition, 'mesh index')
        mesh = meshes[index] if index >= 0 else {}
        positions = mesh.get('positions', ())
        ids = mesh.get('indices', ())
        if len(ids) % 3:
            raise ValueError("Invalid prefab triangle indices")
        triangles = list(zip(ids[::3], ids[1::3], ids[2::3]))

    # A blocker may have no render faces, or extend past its visible mesh.
    # Keep collision vertices first for the Reach stitched primitive keys.
    count = len(vertices)
    vertices.extend(positions)
    all_triangles = [(a+count, b+count, c+count) for a, b, c in triangles]
    for face in faces:
        all_triangles.extend((face[0], face[j], face[j+1]) for j in range(1, len(face)-1))
    return vertices, all_triangles, faces, count


def _world(row, vertices):
    scale = value(row, 'scale')
    forward, left, up, pos = (value(row, key).to_array()
                               for key in ('forward', 'left', 'up', 'position'))
    return [tuple((forward[i]*x + left[i]*y + up[i]*z)*scale + pos[i] for i in range(3))
            for x, y, z in vertices]


def _physics_boxes(row, definition, vertices, faces, count, reach):
    """Yield one box per Havok primitive, or one for a nested local tree."""
    if not len(block(row, 'physics' if reach else 'bsp_physics')):
        return
    if not reach and (not faces or not len(block(definition, 'mopp codes'))
                      or 'render only' in value(row, 'flags')):
        return
    stitched = reach and 'stitched physics' in value(definition, 'flags')
    polyhedra = block(definition, 'polyhedra_with_materials')
    if len(polyhedra):
        # Each polyhedron's vectors pack four vertices by component.
        vectors = block(definition, 'polyhedron four vectors')
        offset = 0
        boxes = []
        for item in polyhedra:
            shape = item.field('polyhedron').as_struct()
            points = []
            for i in range(value(shape, 'four vectors size')):
                vector = vectors[offset+i]
                points.extend(zip(*(value(vector, 'four vectors '+axis).to_array()
                                    for axis in 'xyz')))
                points.append(tuple(value(vector, 'havok w four vectors '+axis) for axis in 'xyz'))
            offset += value(shape, 'four vectors size')
            boxes.append(bounds(_world(row, points[:value(shape, 'num vertices')])))
        if stitched:
            yield from boxes
        else:
            yield enclosing_box(boxes)
    elif stitched:
        for face in faces:
            yield bounds([vertices[i] for i in face])
    else:
        yield bounds(vertices[:count])


def _seams(document):
    materials = {i: value(m, 'seam mapping index')
                 for i, m in enumerate(block(document.tag.root(), 'collision materials'))
                 if value(m, 'seam mapping index') >= 0}
    polygons = defaultdict(list)
    if materials:
        for resource in raw_resource_items(document):
            for field in ('collision bsp', 'large collision bsp'):
                for info in block(resource, field):
                    vertices = block(info, 'vertices')
                    for i, surface in enumerate(block(info, 'surfaces')):
                        seam = materials.get(value(surface, 'material'))
                        if seam is None:
                            continue
                        indices = _polygon(info, i, surface, field == 'large collision bsp')
                        points = [value(vertices[j], 'point').to_array() for j in indices]
                        polygons[seam].append((bounds(points), points))
    return polygons


def _intersects(box, polygon):
    # Use the .05 WU seam tolerance on the compiled polygons. Tool uses
    # a temporary source-triangle MOPP which can also report near misses.
    for axis in range(3):
        for side, direction in ((0, 1), (1, -1)):
            distances = [(p[axis]-box[side][axis])*direction + .05 for p in polygon]
            if max(distances) < 0:
                return False
            if min(distances) < 0:
                polygon = _clip(polygon, distances, True)
    return True


def reach_bounds(row):
    return tuple(tuple(value(row, 'bounds '+axis+side) for axis in 'xyz') for side in ('0', '1'))


def _touch_seams(row, seams):
    box = reach_bounds(row)
    mask = 0
    for index, polygons in seams.items():
        for (low, high), points in polygons:
            if any(low[i] > box[1][i]+.05 or high[i] < box[0][i]-.05 for i in range(3)):
                continue
            if _intersects(box, points):
                if index >= 128:
                    raise ValueError("Reach seam index exceeds the placement bit vector")
                mask |= 1 << index
                break
    row.field('flags').set_flag('seam colliding', bool(mask))
    for i in range(4):
        word = (mask >> (32*i)) & 0xffffffff
        row.field(f'seam bit vector {i}').set(word if word < 0x80000000 else word - 0x100000000)


def classify_instances(tag, game, first_instance):
    """Compute only new membership and physics keys. Keep native rows intact."""
    import blam_tags
    from .collision_solid import collision_query_from_tree

    document = SimpleNamespace(tag=tag, game=game, block=block, value=value, api=blam_tags,
                               path='Destination BSP')
    data = portal_collision_tree(document)
    if not data or not data['clusters']:
        raise ValueError("Cannot map destination collision leaves to BSP clusters")
    classify = cluster_classifier(collision_query_from_tree(data, allow_cluster_regions=True))
    reach = game == 'reach'
    meshes = None if game == 'halo2' else _decode(tag)
    seams = _seams(document) if reach else {}
    templates = {}
    defs = definitions(tag.root())
    memberships, physics = {}, {}
    for i, row in enumerate(instances(tag.root())):
        if i < first_instance:
            continue
        di = value(row, 'instance definition')
        if not 0 <= di < len(defs):
            raise ValueError(f"Invalid definition {di} for prefab instance {i}")
        definition = defs[di]
        if di not in templates:
            templates[di] = _geometry(definition, meshes)
        positions, triangles, faces, count = templates[di]
        vertices = _world(row, positions)
        clusters = classify(vertices, triangles)
        if not clusters:
            raise ValueError(f"Prefab instance {value(row, 'name')} touches no playable BSP cluster")
        memberships[i] = clusters
        if reach:
            _touch_seams(row, seams)
            row.field('flags').set_flag('outside map', False)
        if game != 'halo2':
            stitched = reach and 'stitched physics' in value(definition, 'flags')
            boxes = _physics_boxes(row, definition, vertices, faces, count, reach)
            for sub, box in enumerate(boxes):
                if sub >= 8192:
                    raise ValueError("Too many Reach physics primitives for a stitched instance")
                key = (0x60000000 | (sub << 16) | i) if stitched else (0x40000000 | i)
                physics[key] = box
    return memberships, physics


def cluster_collision_bounds(root, indices):
    """H3 cluster broad phase includes collision and render-BSP support vertices."""
    defs = definitions(root)
    rows = instances(root)
    points, boxes = {}, {}
    for i in indices:
        row = rows[i]
        di = value(row, 'instance definition')
        if di not in points:
            info = defs[di].field('collision info').as_struct()
            shapes = [info, *block(defs[di], 'render bsp')]
            points[di] = []
            for shape in shapes:
                surfaces = block(shape, 'surfaces')
                if len(surfaces) and 'invalid' not in value(surfaces[len(surfaces)-1], 'flags'):
                    points[di].extend(value(v, 'point').to_array() for v in block(shape, 'vertices'))
        if points[di]:
            boxes[i] = bounds(_world(row, points[di]))
    return boxes
