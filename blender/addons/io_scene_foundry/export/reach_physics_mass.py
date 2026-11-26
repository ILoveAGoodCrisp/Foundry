"""Retain template mass properties only while the compiled convex shape is unchanged."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from math import isfinite
from pathlib import Path

from ..tags.backend import read_only_tags
from ..tags.physics import PhysicsDocument


MASS_FIELDS = ('center of mass', 'havok w center of mass',
               'inertia tensor i', 'havok w inertia tensor i',
               'inertia tensor j', 'havok w inertia tensor j',
               'inertia tensor k', 'havok w inertia tensor k')


def _number(field):
    value = field.value
    if hasattr(value, 'to_array'):
        value = tuple(value.to_array())
    numbers = value if isinstance(value, tuple) else (value,)
    if not all(isfinite(x) for x in numbers):
        raise ValueError('Non-finite Reach physics mass property')
    return value


@dataclass(frozen=True)
class HullMass:
    identity: tuple
    geometry: tuple
    volume: float
    distribution: tuple
    shape_index: int
    mass_index: int


def hull_masses(document):
    """Read raw collision cores, independent of import-time authoring reconstruction.

    Exact float comparisons deliberately skip numerically changed hulls. A
    reordered point buffer is harmless; an edited point must not reuse a cache.
    Shared mass records and non-unique body/shape identities are left to Tool.
    """
    root = document.tag.root()
    block, val = document.block, document.value
    shapes = block(root, 'polyhedra')
    nodes = block(root, 'nodes')
    node_names = [val(row, 'name') for row in nodes]
    if len(set(node_names)) != len(node_names):
        return []

    def ancestry(index):
        names, seen = [], set()
        while index != -1:
            if not 0 <= index < len(nodes) or index in seen:
                raise ValueError('Invalid Reach physics node hierarchy')
            seen.add(index)
            names.append(node_names[index])
            index = val(nodes[index], 'parent')
        return tuple(names)

    bodies = block(root, 'rigid bodies')
    body_keys = defaultdict(set)
    for region in block(root, 'regions'):
        for permutation in block(region, 'permutations'):
            for entry in block(permutation, 'rigid bodies'):
                index = val(entry, 'rigid body')
                if not 0 <= index < len(bodies):
                    continue
                body_keys[index].add((ancestry(val(bodies[index], 'node')),
                                      val(region, 'name'), val(permutation, 'name')))
    counts = Counter(key for keys in body_keys.values() for key in keys)
    owners = defaultdict(list)
    for index, keys in body_keys.items():
        if len(keys) != 1 or any(counts[key] != 1 for key in keys):
            continue
        for reference in document._primitive_references(bodies[index].field('shape reference').as_struct()):
            if val(reference, 'shape type') in ('polyhedron', 4):
                owners[val(reference, 'shape')].append(next(iter(keys)))

    materials = block(root, 'materials')
    distributions = block(root, 'mass distributions')
    uses = Counter(val(row.field('base').as_struct(), 'mass distribution index')
                   for kind in ('spheres', 'pills', 'boxes', 'polyhedra') for row in block(root, kind))
    vectors = list(block(root, 'polyhedron four vectors'))
    offset, result = 0, []
    for index, shape in enumerate(shapes):
        count = val(shape, 'four vectors size')
        if count < 0 or offset+count > len(vectors):
            raise ValueError('Invalid Reach physics convex vector range')
        points = []
        for row in vectors[offset:offset+count]:
            axes = [tuple(val(row, 'four vectors '+axis).to_array())
                    + (val(row, 'havok w four vectors '+axis),) for axis in 'xyz']
            points.extend(zip(*axes))
        offset += count
        size = val(shape, 'num vertices')
        if not 4 <= size <= len(points):
            raise ValueError('Invalid Reach physics convex vertex count')
        points = tuple(sorted(points[:size]))
        base = shape.field('base').as_struct()
        material_index = val(base, 'material')
        mass_index = val(base, 'mass distribution index')
        if (len(owners[index]) != 1 or not 0 <= material_index < len(materials)
                or not 0 <= mass_index < len(distributions) or uses[mass_index] != 1):
            continue
        material = materials[material_index]
        effective = val(material, 'global material name') or val(material, 'name')
        geometry = (points, _number(shape.field('polyhedron shape').as_struct().field('radius')),
                    _number(shape.field('aabb center')), _number(shape.field('aabb half extents')), effective,
                    tuple(str(val(base, name)) for name in ('material flags', 'relative mass scale', 'friction', 'restitution')))
        if not all(isfinite(x) for point in points for x in point):
            raise ValueError('Non-finite Reach physics convex vertex')
        result.append(HullMass((val(base, 'name'), owners[index][0]), geometry,
            _number(base.field('volume')), tuple(_number(distributions[mass_index].field(name)) for name in MASS_FIELDS),
            index, mass_index))
    return result


def unchanged_masses(previous, current):
    """Return only unique identity matches with identical compiled geometry."""
    before, after = defaultdict(list), defaultdict(list)
    for row in previous:
        before[row.identity].append(row)
    for row in current:
        after[row.identity].append(row)
    matches = [(before[key][0], rows[0]) for key, rows in after.items()
               if len(rows) == 1 and len(before.get(key, ())) == 1
               and before[key][0].geometry == rows[0].geometry]
    # Blender gives duplicate imports a numeric name suffix in bulk scenes.
    # Only absent identities may fall back to a unique geometry/body match;
    # an existing named shape with edited geometry must never borrow a cache.
    old_geometry, new_geometry = defaultdict(list), defaultdict(list)
    for row in previous:
        old_geometry[(row.identity[1], row.geometry)].append(row)
    for row in current:
        new_geometry[(row.identity[1], row.geometry)].append(row)
    for key, rows in new_geometry.items():
        old = old_geometry[key]
        if (len(old) == len(rows) == 1 and rows[0].identity not in before
                and old[0].identity not in after):
            matches.append((old[0], rows[0]))
    return matches


class ReachPhysicsMass:
    def __init__(self, path, tags_root, template):
        self.path, self.tags_root, self.previous = Path(path), tags_root, []
        # The template is the policy gate, even for an existing destination.
        if template is None or not Path(template).is_file():
            return
        source = self.path if self.path.is_file() else Path(template)
        with read_only_tags(), PhysicsDocument(source, tags_root=tags_root, game='reach', must_exist=True) as document:
            self.previous = hull_masses(document)

    def apply(self):
        if not self.previous or not self.path.is_file():
            return 0
        count = 0
        with PhysicsDocument(self.path, tags_root=self.tags_root, game='reach', must_exist=True) as document:
            root = document.tag.root()
            for old, new in unchanged_masses(self.previous, hull_masses(document)):
                base = document.block(root, 'polyhedra')[new.shape_index].field('base').as_struct()
                mass = document.block(root, 'mass distributions')[new.mass_index]
                if old.volume != new.volume:
                    base.field('volume').set(old.volume)
                    document.tag_has_changes = True
                for name, previous, current in zip(MASS_FIELDS, old.distribution, new.distribution):
                    if previous != current:
                        field = mass.field(name)
                        field.set(type(field.value)(*previous) if isinstance(previous, tuple) else previous)
                        document.tag_has_changes = True
                count += 1
        return count
