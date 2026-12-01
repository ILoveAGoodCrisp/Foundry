"""Native decorator source placement writers for Halo 2 and later engines."""
from collections import Counter, defaultdict
from itertools import product
from math import atan2, dist, floor, isfinite, sqrt, tau
from pathlib import Path

from .backend import TagDocument
from .halo1_detail_objects import signed
from .scenario_markers import scenario_schema

_REACH_DECORATOR_TYPE_COUNT = 254  # BYTE_MAX-1 in the Reach decorator-set schema.


def _decorator_path(path):
    return path.replace('\\', '/').casefold()


def _reach_placement_matches(scenario, group, sets):
    """Match only unique placements that still have the same position and rotation."""
    tolerance = 0.0001  # Allow roundoff from the Blender scene transform and quaternion conversion.
    offsets = tuple(product((-1, 0, 1), repeat=3))
    previous, nearby = [], defaultdict(list)
    for source_index, source in enumerate(scenario.block(group, 'sets')):
        reference = scenario.reference(source, 'decorator set')
        if reference is None:
            continue
        path = _decorator_path(reference.RelativePathWithExtension)
        for row in scenario.block(source, 'placements'):
            type_index = int(scenario.value(row, 'type index')) & 0xFF
            if type_index >= _REACH_DECORATOR_TYPE_COUNT:
                continue
            position = tuple(scenario.value(row, 'position').to_array())
            rotation = tuple(scenario.value(row, 'rotation').to_array())
            if not all(isfinite(component) for component in (*position, *rotation)):
                continue
            cell = tuple(floor(component / tolerance) for component in position)
            nearby[path, *cell].append((len(previous), type_index, position, rotation))
            point, normal = row.field('original point'), row.field('original normal')
            anchor = ((tuple(point.value.to_array()), tuple(normal.value.to_array()))
                      if point is not None and normal is not None else None)
            previous.append((source_index, anchor, type_index))

    if not previous:
        return {}, {}

    def unique_matches(existing, *, same_type):
        matches, claims = {}, Counter()
        claimed = set(existing.values())
        for set_index, record in enumerate(sets):
            path = _decorator_path(record.definition)
            for index, placement in enumerate(record.placements):
                key = set_index, index
                if key in existing:
                    continue
                x, y, z = (floor(component / tolerance) for component in placement.position)
                opposite = tuple(-component for component in placement.rotation)
                candidates = []
                for dx, dy, dz in offsets:
                    cell = path, x + dx, y + dy, z + dz
                    for anchor, type_index, position, rotation in nearby.get(cell, ()):
                        if anchor in claimed or (same_type and type_index != placement.type_index):
                            continue
                        if (dist(position, placement.position) <= tolerance
                                and min(dist(rotation, placement.rotation), dist(rotation, opposite)) <= tolerance):
                            candidates.append(anchor)
                claims.update(candidates)
                if len(candidates) == 1:
                    matches[key] = candidates[0]
        return {key: anchor for key, anchor in matches.items() if claims[anchor] == 1}

    exact = unique_matches({}, same_type=True)
    switched = unique_matches(exact, same_type=False)
    # A type switch provides an anchor match, while brush remapping uses exact matches.
    exact_matches = {key: previous[anchor][:2] for key, anchor in exact.items()}
    switched_anchors = {}
    for (set_index, index), anchor in switched.items():
        _, surface, old_type = previous[anchor]
        if surface is not None and old_type != sets[set_index].placements[index].type_index:
            switched_anchors[set_index, index] = surface
    return exact_matches, switched_anchors


def _reach_brush_plan(scenario, group, sets, placement_matches):
    """Resolve brush indices before replacing the set table."""
    from .scenario import ScenarioDecoratorSet

    rows = scenario.block(group, 'sets')
    references = [scenario.reference(row, 'decorator set') for row in rows]
    old_paths = [_decorator_path(ref.RelativePathWithExtension) if ref else '' for ref in references]
    old_counts = Counter(old_paths)
    new_slots = defaultdict(list)
    for index, record in enumerate(sets):
        new_slots[_decorator_path(record.definition)].append(index)

    brush = group.field('brush')
    current = brush.as_struct().field('current set') if brush is not None else None
    palette = group.field('palette')
    fields = tuple(f'decorator set {slot}' for slot in range(8))
    palettes = [tuple(scenario.value(row, name) for name in fields)
                for row in palette.as_block()] if palette is not None else []
    referenced = {index for row in palettes for index in row}
    if current is not None:
        referenced.add(current.value)

    old_to_new, new_to_old = defaultdict(set), defaultdict(set)
    for (new_index, _), (old_index, _) in placement_matches.items():
        old_to_new[old_index].add(new_index)
        new_to_old[new_index].add(old_index)

    remap, retained = {}, []
    for index in sorted(referenced):
        if not 0 <= index < len(references) or references[index] is None:
            continue
        path = old_paths[index]
        candidates = new_slots[path]
        if old_counts[path] == 1 and len(candidates) == 1:
            remap[index] = candidates[0]
        elif len(old_to_new[index]) == 1 and len(new_to_old[slot := next(iter(old_to_new[index]))]) == 1:
            remap[index] = slot
        else:
            # The brush still owns this set even when its placements are gone
            # or its partition cannot be identified in the rebuilt table.
            ref = references[index]
            remap[index] = len(sets) + len(retained)
            retained.append(ScenarioDecoratorSet(ref.RelativePathWithExtension, ref.ShortName, ()))

    return retained, remap.get(current.value, -1) if current is not None else None, [
        dict(zip(fields, (remap.get(index, -1) for index in row), strict=True)) for row in palettes]


def _unit_up(rotation):
    x, y, z, w = rotation
    return 2 * (x*z + w*y), 2 * (y*z - w*x), 1 - 2 * (x*x + y*y)


def _validate(scenario, sets):
    for record in sets:
        path = Path(record.definition.replace('\\', '/'))
        if path.suffix.lower() != '.decorator_set' or path.is_absolute() or '..' in path.parts:
            raise ValueError(f'Invalid decorator set: {record.definition!r}')
        if not (scenario.tags_root / path).is_file():
            raise FileNotFoundError(scenario.tags_root / path)
        for p in record.placements:
            if not all(isfinite(v) for v in (*p.position, *p.rotation, p.scale, *p.tint)) or p.scale <= 0:
                raise ValueError('Invalid decorator transform or tint')
            if sum(v * v for v in p.rotation) < 1e-12:
                raise ValueError('Invalid decorator quaternion')
            if not all(isfinite(v) for value in (p.surface_point, p.surface_normal) if value is not None for v in value):
                raise ValueError('Invalid decorator surface point or normal')
            if scenario.game in {'halo3', 'halo3odst'} and p.bsp_index != -1 and not 0 <= p.bsp_index < len(scenario.block(scenario.tag.root(), 'structure bsps')):
                raise ValueError('Invalid decorator editor BSP index')


def replace_decorators(scenario, sets):
    """Replace authored source placements, leaving cache generation to Sapien."""
    sets = list(sets)
    _validate(scenario, sets)
    if scenario.game == 'halo2':
        return _replace_halo2(scenario, sets)
    if scenario.game == 'halo1':
        raise ValueError('Halo 1 detail objects belong to the structure BSP')
    reach = scenario.game == 'reach'
    limits = scenario_schema(scenario.game)['blocks']
    if (len(sets) > limits['decorator_scenario_set_block']['max_count'] or
            any(len(record.placements) > limits['global_decorator_placement_block']['max_count'] for record in sets)):
        raise ValueError('Too many decorator sets or placements')
    for record in sets:
        with TagDocument(record.definition, tags_root=scenario.tags_root, game=scenario.game, must_exist=True) as definition:
            count = len(definition.block(definition.tag.root(), 'decorator types'))
            if reach:
                count = min(count, _REACH_DECORATOR_TYPE_COUNT)
            if any(not 0 <= p.type_index < count for p in record.placements):
                raise ValueError(f'{record.definition}: invalid decorator type index')
    root = scenario.tag.root()
    decorators = scenario.block(root, 'decorators')
    # Fresh exports seed an explicit template before this write. Reading the
    # destination here also gives existing edits and clears precedence.
    placement_matches, switched_anchors, current, palettes = {}, {}, None, []
    if reach and len(decorators):
        placement_matches, switched_anchors = _reach_placement_matches(scenario, decorators[0], sets)
        retained, current, palettes = _reach_brush_plan(scenario, decorators[0], sets, placement_matches)
        sets.extend(retained)
        if len(sets) > limits['decorator_scenario_set_block']['max_count']:
            raise ValueError('Too many decorator sets to retain the referenced brush sets')
    if not len(decorators):
        decorators.add()
    def sets_block():
        return scenario.block(scenario.block(root, 'decorators')[0], 'sets')
    sets_block().clear()
    for record_index, record in enumerate(sets):
        set_index = sets_block().add()
        scenario.set_reference(sets_block()[set_index], 'decorator set', record.definition)
        def placements():
            return scenario.block(sets_block()[set_index], 'placements')
        for point_index, p in enumerate(record.placements):
            index = placements().add()
            row = placements()[index]
            for name, values in (('position', p.position), ('rotation', p.rotation), ('tint color', p.tint)):
                field = scenario.required_field(row, name)
                field.set(type(field.value)(*values))
            if reach:
                key = record_index, point_index
                _, surface = placement_matches.get(key, (None, None))
                if (switched_surface := switched_anchors.get(key)) is not None:
                    point, normal = switched_surface
                    surface = switched_surface if p.surface_hit_is_fallback else (
                        p.surface_point if p.surface_point is not None else point,
                        p.surface_normal if p.surface_normal is not None else normal)
                if surface is None:
                    length = sqrt(sum(value * value for value in p.rotation))
                    surface = (p.surface_point if p.surface_point is not None else p.position,
                               p.surface_normal if p.surface_normal is not None else
                               _unit_up(tuple(value / length for value in p.rotation)))
                for name, values in zip(('original point', 'original normal'), surface, strict=True):
                    field = row.field(name)
                    if field is not None:
                        field.set(type(field.value)(*values))
            for name, value in (('scale', p.scale), ('type index', signed(p.type_index, 8) if reach else p.type_index),
                                ('motion scale', p.motion_scale if scenario.game in {'halo4', 'halo2a'} else signed(p.motion_scale, 8)),
                                ('ground tint', p.ground_tint if scenario.game in {'halo4', 'halo2a'} else signed(p.ground_tint, 8)),
                                ('cluster index', -1), ('cluster decorator set index', -1),
                                ('bsp index', -1), ('runtime bsp index', -1), ('editor bound to bsp', p.bsp_index)):
                field = row.field(name)
                if field is not None:
                    field.set(value)
    group = scenario.block(root, 'decorators')[0]
    if current is not None:
        scenario.required_field(group.field('brush').as_struct(), 'current set').set(current)
    if palettes:
        for row, values in zip(scenario.block(group, 'palette'), palettes, strict=True):
            for name, value in values.items():
                scenario.required_field(row, name).set(value)
    scenario.tag_has_changes = True


def _packed_rotation(p, bounds):
    x, y, z, w = p.rotation
    length = sqrt(x*x + y*y + z*z + w*w)
    x, y, z, w = (v / length for v in (x, y, z, w))
    normal = _unit_up((x, y, z, w))
    nx, ny, nz = normal
    if nz <= -0.999999:
        ax, ay, az, aw = 1., 0., 0., 0.
    else:
        factor = sqrt(2 * (1 + nz))
        ax, ay, az, aw = -ny/factor, nx/factor, 0., factor/2
    # The local Z twist is align.inverse() * rotation.
    twist_z = aw*z - ax*y + ay*x - az*w
    twist_w = aw*w + ax*x + ay*y + az*z
    angle = round((2 * atan2(twist_z, twist_w) % tau) / tau * 15) & 15
    lower, upper = bounds
    fraction = (p.scale - lower) / (upper - lower) if upper > lower else 0.
    scale = max(0, min(15, round(fraction * 15)))
    packed = p.type_index | (p.permutation_index << 3) | (angle << 9) | (scale << 16)
    for value, shift in zip(normal, (20, 24, 28)):
        packed |= max(0, min(15, round((value + 1) * 7.5))) << shift
    return signed(packed, 32)


def _replace_halo2(scenario, sets):
    # H2 stores source placements in 8-unit octree leaves, grouped by shader.
    # Runtime vertex caches are rebuilt by Sapien's decorator_rebuild_all.
    definitions = {}
    metadata = {}
    for record in sets:
        key = record.definition.replace('\\', '/').casefold()
        set_index = definitions.setdefault(key, len(definitions))
        with TagDocument(record.definition, tags_root=scenario.tags_root, game='halo2', must_exist=True) as tag:
            classes = tag.block(tag.tag.root(), 'classes')
            for p in record.placements:
                if not 0 <= p.type_index < min(8, len(classes)):
                    raise ValueError('Invalid Halo 2 decorator class')
                row = classes[p.type_index]
                permutations = tag.block(row, 'permutations')
                if not 0 <= p.permutation_index < min(64, len(permutations)):
                    raise ValueError('Invalid Halo 2 decorator permutation')
                permutation = permutations[p.permutation_index]
                bounds = tag.value(permutation, 'scale')
                if bounds.upper > bounds.lower and not bounds.lower <= p.scale <= bounds.upper:
                    raise ValueError(f'{record.definition}: scale is outside the selected permutation bounds')
                kind = tag.required_field(row, 'type').options().current
                shader = int(tag.value(permutation, 'shader'))
                metadata[set_index, p.type_index, p.permutation_index] = (kind, shader, (float(bounds.lower), float(bounds.upper)))
    if len(definitions) > 32:
        raise ValueError('Halo 2 supports at most 32 decorator sets')
    points = [p.position for record in sets for p in record.placements]
    minimum = tuple(floor(min(p[a] for p in points) / 8) for a in range(3)) if points else (0, 0, 0)
    maximum = tuple(floor(max(p[a] for p in points) / 8) for a in range(3)) if points else (0, 0, 0)
    depth = (max(maximum[a] - minimum[a] for a in range(3))).bit_length()
    if depth > 28:
        raise ValueError('Halo 2 decorators exceed the supported world range')
    cell_count = 1 << depth
    grouped = defaultdict(list)
    paths = {()}
    for record in sets:
        set_index = definitions[record.definition.replace('\\', '/').casefold()]
        for p in record.placements:
            cell = tuple(floor(v / 8) for v in p.position)
            indices = tuple(cell[a] - minimum[a] for a in range(3))
            path = tuple(sum(((indices[a] >> bit) & 1) << (2-a) for a in range(3)) for bit in reversed(range(depth)))
            paths.update(path[:length] for length in range(depth + 1))
            kind, shader, bounds = metadata[set_index, p.type_index, p.permutation_index]
            quant = [max(0, min(1023, round((p.position[a] / 8 - cell[a]) * 1023))) for a in range(3)]
            position = signed(quant[0] | quant[1] << 10 | quant[2] << 22, 32)
            tint = [max(0, min(255, round(c * 255))) for c in p.tint]
            color = tint[0] << 16 | tint[1] << 8 | tint[2]
            grouped[path, set_index, kind, shader, p.cluster_index].append((_packed_rotation(p, bounds), position, color))
    paths = sorted(paths, key=lambda path: (len(path), path))
    if len(paths) > 32767:
        raise ValueError('Too many Halo 2 decorator octree cells')
    plans = [(key, values[start:start+32767]) for key, values in sorted(grouped.items())
             for start in range(0, len(values), 32767)]
    if len(plans) > 4096:
        raise ValueError('Too many Halo 2 decorator cache groups')
    root = scenario.tag.root()
    scenario.block(root, 'decorators').clear()
    scenario.block(root, 'decorator palette').clear()
    for key in definitions:
        block = scenario.block(root, 'decorator palette')
        index = block.add()
        original = next(record.definition for record in sets if record.definition.replace('\\', '/').casefold() == key)
        scenario.set_reference(scenario.block(root, 'decorator palette')[index], 'decorator set', original)
    scenario.block(root, 'decorators').add()
    def definition():
        return scenario.block(root, 'decorators')[0]
    origin = scenario.required_field(definition(), 'grid origin')
    origin.set(type(origin.value)(*((minimum[a] + cell_count/2) * 8 for a in range(3))))
    scenario._set_value(definition(), 'cell count per dimension', cell_count)
    def add(block_name, values, parent=None):
        parent = definition() if parent is None else parent
        block = scenario.block(parent, block_name)
        index = block.add()
        row = scenario.block(parent, block_name)[index]
        for name, value in values.items():
            field = scenario.required_field(row, name)
            field.set(type(field.value)(value) if name.endswith('color') and not isinstance(field.value, int) else value)
        return index
    path_indices = {path: index for index, path in enumerate(paths)}
    group_indices = defaultdict(list)
    for key, values in plans:
        path, set_index, kind, shader, cluster = key
        cache = add('cache blocks', {})
        cache_row = scenario.block(definition(), 'cache blocks')[cache]
        data_index = add('cache block data', {}, cache_row)
        for internal, position, color in values:
            data = scenario.block(scenario.block(definition(), 'cache blocks')[cache], 'cache block data')[data_index]
            add('placements', {'internal data 1': internal, 'compressed position': position,
                'tint color': color, 'lightmap color': 0xffffff,
                'compressed light direction': 0, 'compressed light 2 direction': 0}, data)
        group_index = add('groups', {'decorator set': set_index, 'decorator_type': kind,
            'shader index': shader, 'cluster': cluster, 'cache block': cache,
            'decorator start index': 0, 'decorator count': len(values)})
        group_indices[path].append(group_index)
    for path in paths:
        groups = group_indices[path]
        index = add('cells', {'cache block index': -1, 'group count': len(groups),
                             'group start index': groups[0] if groups else 0})
        children = scenario.required_field(scenario.block(definition(), 'cells')[index], 'child indices').as_array()
        for octant in range(8):
            scenario.required_field(children[octant], 'child index').set(path_indices.get(path + (octant,), -1))
    scenario.tag_has_changes = True
