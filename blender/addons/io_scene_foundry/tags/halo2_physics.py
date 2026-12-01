"""Read the complete four-lane vertex storage in Halo 2 physics polyhedra."""
from math import isfinite
from struct import unpack_from


def polyhedron_vertices(document):
    """Return (external group offset, points) per hull, in tag coordinates."""
    root = document.tag.root()
    hulls = document.block(root, 'polyhedra')
    if not len(hulls):
        return []
    vectors = document.block(root, 'polyhedron four vectors')
    result, offset = [], 0
    group_size = 48
    inline_groups = 3
    for hull in hulls:
        groups = int(document.value(hull, 'four vectors size'))
        count = int(document.value(hull, 'num vertices'))
        if groups < 0 or count < 4 or count > groups * 4:
            raise ValueError('Halo 2 physics polyhedron vertex count is invalid')
        if groups <= inline_groups:
            storage = document.required_field(hull, 'four vectors storage')
            following = document.required_field(hull, 'num vertices')
            raw = hull.raw_bytes
            if storage.type_name != 'array' or following.offset - storage.offset != inline_groups * group_size:
                raise ValueError('Unsupported inline Halo 2 physics vertex-group layout')
            rows = [(raw, storage.offset + index * group_size) for index in range(groups)]
        else:
            if offset + groups > len(vectors):
                raise ValueError('Halo 2 physics polyhedron vector range is out of bounds')
            rows = []
            for index in range(offset, offset + groups):
                row = vectors[index]
                raw = row.raw_bytes
                fields = [row.field(f'four vectors {axis}') for axis in ('x', 'y', 'z')]
                if len(raw) != group_size or any(field is None or field.offset != i * 16
                                                 for i, field in enumerate(fields)):
                    raise ValueError('Unsupported Halo 2 physics vertex-group layout')
                rows.append((raw, 0))
        points = []
        for raw, start in rows[:(count + 3) // 4]:
            axes = unpack_from('<12f', raw, start)
            points.extend((axes[i], axes[i + 4], axes[i + 8])
                          for i in range(min(4, count - len(points))))
        if len(set(points)) < 4 or any(not isfinite(v) for point in points for v in point):
            raise ValueError('Invalid Halo 2 physics polyhedron vertices')
        result.append((offset, points))
        if groups > inline_groups:
            offset += groups
    return result


def compound_children(document):
    """Map Halo 2 list and MOPP shapes to the child references stored in the tag."""
    root = document.tag.root()
    lists = document.block(root, 'lists')
    external = document.block(root, 'list shapes')
    children, offset = {}, 0
    inline_count, stride = 4, 8
    for index, row in enumerate(lists):
        count = int(document.value(row, 'child shapes size'))
        if count < 0:
            raise ValueError('Halo 2 physics list has a negative child count')
        if count <= inline_count:
            storage = document.required_field(row, 'child shapes storage')
            raw = row.raw_bytes
            if storage.type_name != 'array' or len(raw) - storage.offset != inline_count * stride:
                raise ValueError('Unsupported inline Halo 2 physics list layout')
            references = tuple(unpack_from('<2h', raw, storage.offset + i * stride)
                               for i in range(count))
        else:
            if offset + count > len(external):
                raise ValueError('Halo 2 physics list child range is out of bounds')
            rows = [external[i].raw_bytes for i in range(offset, offset + count)]
            if any(len(raw) != stride for raw in rows):
                raise ValueError('Unsupported external Halo 2 physics list layout')
            references = tuple(unpack_from('<2h', raw) for raw in rows)
            offset += count
        children[14, index] = references
    for index, row in enumerate(document.block(root, 'mopps')):
        raw = row.raw_bytes
        if len(raw) != 20:
            raise ValueError('Unsupported Halo 2 physics MOPP layout')
        # A 12-byte Havok header and two padding bytes precede the list index.
        children[15, index] = ((14, unpack_from('<h', raw, 14)[0]),)
    return children
