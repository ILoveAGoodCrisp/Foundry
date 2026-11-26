"""Read the complete four-lane vertex storage in Halo 2 physics polyhedra."""
from math import isfinite
from struct import unpack


def polyhedron_vertices(document):
    """Return (group offset, points) per hull, in unscaled tag coordinates."""
    root = document.tag.root()
    hulls = document.block(root, 'polyhedra')
    if not len(hulls):
        return []
    vectors = document.block(root, 'polyhedron four vectors')
    result, offset = [], 0
    for hull in hulls:
        groups = int(document.value(hull, 'four vectors size'))
        count = int(document.value(hull, 'num vertices'))
        if groups < 0 or offset + groups > len(vectors):
            raise ValueError('Halo 2 physics polyhedron vector range is out of bounds')
        if count < 4 or count > groups * 4:
            raise ValueError('Halo 2 physics polyhedron vertex count is invalid')
        points = []
        for index in range(offset, offset + (count + 3) // 4):
            row = vectors[index]
            # The schema names XYZ but skips W. The inline record is three
            # four-float vectors; raw classic H2 fields use little endian.
            raw = row.raw_bytes
            fields = [row.field(f'four vectors {axis}') for axis in ('x', 'y', 'z')]
            if len(raw) != 48 or any(field is None or field.offset != i * 16
                                      for i, field in enumerate(fields)):
                raise ValueError('Unsupported Halo 2 physics vertex-group layout')
            axes = unpack('<12f', raw)
            points.extend((axes[i], axes[i + 4], axes[i + 8])
                          for i in range(min(4, count - len(points))))
        if len(set(points)) < 4 or any(not isfinite(v) for point in points for v in point):
            raise ValueError('Invalid Halo 2 physics polyhedron vertices')
        result.append((offset, points))
        # Use the stored group size, not the number of vertices or capacity:
        # following hulls can have a different final-group padding count.
        offset += groups
    return result
