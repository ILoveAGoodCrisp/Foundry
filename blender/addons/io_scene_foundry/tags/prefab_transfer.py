"""Transfer Tool-built instanced geometry between editable structure BSPs.

The target is a staging tag. Rebuild its spatial data after all placements,
and discard the staging tag on error. Donors are always read-only.
"""

import math
import struct

from .scenario_resources import _copy_struct


def block(row, name):
    field = row.field(name)
    return field.as_block() if field is not None else ()


def value(row, name):
    return row.field(name).value


def instances(root):
    return block(root, 'instanced geometry instances')


def definitions(root):
    if root.field('instanced geometries definitions') is None:
        resources = block(root.field('resource interface').as_struct(), 'raw_resources')
        if len(resources) != 1:
            raise ValueError('Prefab transfer requires editable structure BSP resources')
        root = resources[0].field('raw_items').as_struct()
    return block(root, 'instanced geometries definitions')


def render(root, name):
    return block(root.field('render geometry').as_struct(), name)


# The placement and definition block limits differ across Tool versions.
_LIMITS = {
    'halo2': (1024, 512),
    'halo3': (4096, 1024),
    'halo3odst': (4096, 1024),
    'reach': (8192, 1024),
}


def _copy(source, index, target, *, at=None, classic=False):
    if not 0 <= index < len(source):
        raise ValueError(f'Invalid prefab block index {index} for {len(source)} entries')
    if classic:
        # The classic schema is external and identical for both files.
        return target.paste(len(target), source.snapshot(index))
    if at is None or at == len(target):
        at = target.add()
    else:
        target.insert(at)
    # Modern BSPs can have different embedded schema versions, even within
    # one game. Copy into the target layout, including nested raw geometry.
    _copy_struct(source[index], target[at])
    return at


def _set_vector(row, key, xyz):
    field = row.field(key)
    field.set(type(field.value)(*xyz))


def _validate_transform(position, basis, scale):
    if not math.isfinite(scale) or scale <= 0:
        raise ValueError('Prefab scale must be positive and finite')
    for vector in (position, *basis):
        if len(vector) != 3 or not all(map(math.isfinite, vector)):
            raise ValueError('Expected finite XYZ coordinates in the prefab transform')
    x, y, z = basis
    cross = (x[1] * y[2] - x[2] * y[1], x[2] * y[0] - x[0] * y[2], x[0] * y[1] - x[1] * y[0])
    if (any(abs(math.hypot(*axis) - 1) > 1e-4 for axis in basis)
            or abs(sum(a * b for a, b in zip(x, y))) > 1e-4 or math.dist(cross, z) > 1e-4):
        raise ValueError('Prefab orientation must be a right-handed orthonormal basis')


def _transform(basis, vector, position=(0, 0, 0), scale=1):
    return tuple(position[i] + scale * sum(v * col[i] for v, col in zip(vector, basis))
                 for i in range(3))


def _checksum(row):
    # Tool XORs the bits of these nine floats. Scale and left are omitted.
    result = 0
    for key in ('position', 'forward', 'up'):
        data = struct.pack('<3f', *value(row, key).to_array())
        for word in struct.unpack('<3i', data):
            result ^= word
    return result


def _scale_shape(shape, factor):
    if factor == 1:
        return
    # Shape coordinates are pre-scaled, but Havok's convex radius is fixed.
    radius = value(shape, 'havok w half extent')
    center = value(shape, 'center').to_array()
    extent = value(shape, 'half extent').to_array()
    _set_vector(shape, 'center', [c * factor for c in center])
    _set_vector(shape, 'half extent', [(e - radius) * factor + radius for e in extent])


def _physics(row, factor):
    scale = value(row, 'scale')
    mopp_scale = 0.0 if scale == 1.0 else scale
    for shape in block(row, 'bsp_physics'):
        _scale_shape(shape, factor)
        shape.field('scale').set(mopp_scale)
        shape.field('mopp scale').set(mopp_scale)
    for physics in block(row, 'physics'):
        physics.field('mopp bv tree shape').as_struct().field('mopp scale').set(mopp_scale)
        for key in ('collision geometry shape', 'polyhedra list shape'):
            for shape in block(physics, key):
                _scale_shape(shape, factor)
                shape.field('scale').set(scale)


def _collision_bsps(definition):
    yield definition.field('collision info').as_struct()
    yield from block(definition, 'render bsp')


def _collision_materials(definition):
    bsps = list(_collision_bsps(definition))
    cutter = definition.field('poopie cutter collision')
    if cutter is not None:
        bsps.append(cutter.as_struct())
    for bsp in bsps:
        for surface in block(bsp, 'surfaces'):
            yield surface.field('material')
    for polyhedron in block(definition, 'polyhedra_with_materials'):
        yield polyhedron.field('material index')


def _classic_parts(definition):
    for data in block(definition.field('render info').as_struct(), 'render data'):
        yield from block(data.field('section').as_struct(), 'parts')


def _reach_points(donor):
    # Reach stores a world-space AABB. A rotated donor AABB gives an
    # overestimate, so transform the actual decompressed and collision points.
    from .render_geometry import with_legacy_index_topology

    root = donor.root()
    compression = [-1] * len(render(root, 'meshes'))
    for definition in definitions(root):
        index = value(definition, 'mesh index')
        if 0 <= index < len(compression):
            compression[index] = value(definition, 'compression index')
    decoded = with_legacy_index_topology(donor).sbsp_render_meshes(compression)
    result = []
    for definition in definitions(root):
        mesh = value(definition, 'mesh index')
        points = list(decoded[mesh]['positions']) if mesh >= 0 else []
        for bsp in _collision_bsps(definition):
            points.extend(value(v, 'point').to_array() for v in block(bsp, 'vertices'))
        result.append(points)
    return result


def _reach_bounds(row, points, basis, pos, scale):
    low = [math.inf] * 3
    high = [-math.inf] * 3
    for point in points:
        for i, coord in enumerate(_transform(basis, point, pos, scale)):
            low[i] = min(low[i], coord)
            high[i] = max(high[i], coord)
    if not all(map(math.isfinite, (*low, *high))):
        raise ValueError('A prefab instance has no usable render or collision vertices')
    bounds = list(zip(low, high))
    for axis, (lo, hi) in zip('xyz', bounds):
        row.field(f'bounds {axis}0').set(lo)
        row.field(f'bounds {axis}1').set(hi)
    size = [hi - lo for lo, hi in bounds]
    row.field('flags').set_flag('(mostly) planar', min(size) <= 0.025 and max(size) >= 0.025)
    center = [(lo + hi) / 2 for lo, hi in bounds]
    return center, math.hypot(*size) / 2


class PrefabTransfer:
    """Append placements, reusing a source's definitions for each subsequent copy."""

    def __init__(self, target, game):
        self.game = game
        self.classic = game == 'halo2'
        self.reach = game == 'reach'
        self.target = target
        self._validate(target)
        self.root = target.root()
        self._names = {(value(row, 'name') or '').casefold() for row in instances(self.root)}
        if not self.classic and any(value(row, 'mesh index') != i
                                    for i, row in enumerate(definitions(self.root))):
            raise ValueError('Expected BSP instance meshes before cluster meshes in definition order')
        self._definitions = {}
        self._materials = {}
        self._sorting = {}
        self._points = {}

    def _validate(self, tag):
        root = tag.root()
        if (self.game not in _LIMITS or tag.group_tag != 'sbsp'
                or self.classic != (tag.classic_engine == 'Halo2V4')
                or self.reach != (root.field('instance group to instance spheres') is not None)
                or root.field('instance imposter infos') is not None):
            raise ValueError(f'Expected a {self.game} structure BSP')
        # ODST ships some H3-layout target levels. New Tool donors always
        # have their own game's layout, even when importing those targets.
        if self.game in ('halo3', 'halo3odst'):
            halo3 = root.field('structure surfaces') is not None
            if (self.game == 'halo3') != halo3 and not (halo3 and tag is self.target):
                raise ValueError(f'Expected a {self.game} structure BSP')

    def _material(self, source, source_id, palette, index):
        if index == -1:
            return -1
        key = source_id, palette, index
        if key in self._materials:
            return self._materials[key]
        target = block(self.root, palette)
        if len(target) >= (1024 if palette == 'materials' else 512):
            raise ValueError(f'No space left in BSP {palette}')
        new = _copy(block(source, palette), index, target, classic=self.classic)
        for dependency in ('breakable surface index', 'conveyor surface index', 'seam mapping index'):
            field = target[new].field(dependency)
            if field is not None and field.value >= 0:
                raise ValueError(f'Prefab material references BSP-local {dependency}')
        self._materials[key] = new
        return new

    def _mesh(self, source, source_id, definition_index, at):
        definition = definitions(source)[definition_index]
        mesh = value(definition, 'mesh index')
        compression = value(definition, 'compression index')
        if compression >= 0:
            compression = _copy(render(source, 'compression info'), compression,
                                render(self.root, 'compression info'))

        # Tool puts definition meshes first and cluster meshes last. Keep
        # parallel geometry blocks aligned, including the target clusters.
        for name in ('per mesh temporary', 'per mesh mopp', 'per mesh node map',
                     'per mesh subpart visibility', 'meshes'):
            src = render(source, name)
            dst = render(self.root, name)
            if not len(src) and not len(dst) and name != 'meshes':
                continue
            if (len(src) != len(render(source, 'meshes'))
                    or len(dst) != len(render(self.root, 'meshes'))):
                raise ValueError(f'Prefab BSP {name} entries do not match the mesh count')
            _copy(src, mesh, dst, at=at)

        src = render(source, 'per_mesh_prt_data')
        dst = render(self.root, 'per_mesh_prt_data')
        if len(src) or len(dst):
            while len(dst) < at:
                dst.add()
            if len(src):
                _copy(src, definition_index, dst, at=at)
            else:
                dst.add()
        new_mesh = render(self.root, 'meshes')[at]
        if value(new_mesh, 'PRT vertex type') != 'No PRT':
            user_data = render(self.root, 'user data')
            if len(user_data) < 64:
                for i, entry in enumerate(render(source, 'user data')):
                    if value(entry.field('user data header').as_struct(), 'data type') == 'PRT Info':
                        _copy(render(source, 'user data'), i, user_data)
                        break

        for part in block(new_mesh, 'parts'):
            sorting = part.field('transparent sorting index')
            if sorting.value >= 0:
                key = source_id, sorting.value
                if key not in self._sorting:
                    self._sorting[key] = _copy(render(source, 'part sorting position'), sorting.value,
                                               render(self.root, 'part sorting position'))
                sorting.set(self._sorting[key])
        return compression

    def _definition(self, source, source_id, index):
        target = definitions(self.root)
        new = _copy(definitions(source), index, target, classic=self.classic)
        definition = target[new]
        if len(block(definition, 'breakable surface sets')):
            raise ValueError('Prefab instances cannot reference BSP breakable surfaces')
        if self.classic:
            parts = _classic_parts(definition)
            palette_field = 'material'
        else:
            compression = self._mesh(source, source_id, index, new)
            definition.field('mesh index').set(new)
            definition.field('compression index').set(compression)
            parts = block(render(self.root, 'meshes')[new], 'parts')
            palette_field = 'render method index'

        for part in parts:
            material = part.field(palette_field)
            material.set(self._material(source, source_id, 'materials', material.value))
        for material in _collision_materials(definition):
            material.set(self._material(source, source_id, 'collision materials', material.value))
        self._definitions[source_id, index] = new

    def _modern_placement(self, source, row, basis, pos, factor, bounds):
        definition = definitions(self.root)[value(row, 'instance definition')]
        scale = value(row, 'scale')
        if self.reach:
            row.field('mesh_index').set(value(definition, 'mesh index'))
            row.field('compression_index').set(value(definition, 'compression index'))
            for i in range(4):
                row.field(f'seam bit vector {i}').set(0)
            for flag in ('seam colliding', 'outside map'):
                row.field('flags').set_flag(flag, False)
            for field in row.field('cubemap sample 0').as_struct().fields():
                field.set(0)
            center, radius = _reach_bounds(row, *bounds)
            distance = row.field('imposter transition complete distance')
            if value(row, 'imposter policy') == 'never':
                distance.set(max(10.0, radius * 400))
            else:
                distance.set(distance.value * factor)
        else:
            coords = row.field('lightmap texcoord block index')
            if coords.value >= 0:
                coords.set(_copy(render(source, 'per_instance_lightmap_texcoords'), coords.value,
                                 render(self.root, 'per_instance_lightmap_texcoords')))
            for key in ('cubemap 0 bitmap index', 'cubemap 1 bitmap index', 'cubemap blend factor'):
                row.field(key).set(0)
            center = _transform(basis, value(definition, 'bounding sphere center').to_array(), pos, scale)
            radius = value(definition, 'bounding sphere radius') * scale
        _set_vector(row, 'world bounding sphere center', center)
        row.field('world bounding sphere radius').set(radius)
        _physics(row, factor)

    def place(self, donor, source_id, prefix, position, forward, left, up, scale=1.0):
        """Compose a marker transform (world units, basis columns) with each source instance."""
        if donor is self.target:
            raise ValueError('A BSP cannot be its own prefab donor')
        self._validate(donor)
        if not prefix:
            raise ValueError('A prefab requires a name prefix')
        basis = forward, left, up
        _validate_transform(position, basis, scale)
        source = donor.root()
        placements = instances(source)
        target = instances(self.root)
        first = len(target)
        start = len(definitions(self.root))
        limit, definition_limit = _LIMITS[self.game]
        if not len(placements):
            raise ValueError('Prefab donor has no instances')
        if first + len(placements) > limit:
            raise ValueError(f'Prefab would exceed the BSP limit of {limit} placements')
        indices = [value(row, 'instance definition') for row in placements]
        added = [i for i in dict.fromkeys(indices) if (source_id, i) not in self._definitions]
        if start + len(added) > definition_limit:
            raise ValueError(f'Prefab would exceed the BSP limit of {definition_limit} definitions')
        axial = all(max(map(abs, axis)) == 1 and sum(map(abs, axis)) == 1 for axis in basis)
        if self.reach and not axial and source_id not in self._points:
            self._points[source_id] = _reach_points(donor)
        if added and not self.classic:
            for rows in (block(self.root, 'clusters'), render(self.root, 'water bounding box block')):
                for row in rows:
                    mesh = row.field('mesh index')
                    if mesh.value >= start:
                        mesh.set(mesh.value + len(added))
        for index in added:
            self._definition(source, source_id, index)

        for i, index in enumerate(indices):
            name = f'{prefix}_{i:04d}'
            if name.casefold() in self._names:
                raise ValueError(f'Duplicate prefab instance name {name}')
            self._names.add(name.casefold())
            row = target[_copy(placements, i, target, classic=self.classic)]
            row.field('name').set(name)
            row.field('instance definition').set(self._definitions[source_id, index])
            row.field('scale').set(value(row, 'scale') * scale)
            pos = _transform(basis, value(row, 'position').to_array(), position, scale)
            _set_vector(row, 'position', pos)
            for key in ('forward', 'left', 'up'):
                _set_vector(row, key, _transform(basis, value(row, key).to_array()))
            row.field('checksum').set(_checksum(row))
            if not self.classic:
                child_basis = tuple(value(row, key).to_array() for key in ('forward', 'left', 'up'))
                bounds = None
                if self.reach:
                    if axial:
                        # Axis permutations can reuse Tool's exact extrema,
                        # with no need to decompress the donor's vertices.
                        corners = [[value(row, f'bounds {axis}{end}') for axis in 'xyz']
                                   for end in (0, 1)]
                        bounds = corners, basis, position, scale
                    else:
                        bounds = self._points[source_id][index], child_basis, pos, value(row, 'scale')
                self._modern_placement(source, row, child_basis, pos, scale, bounds)
        return tuple(range(first, len(target)))

