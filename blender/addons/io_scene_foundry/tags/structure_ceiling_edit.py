"""Snapshots and isolated compiled updates for Reach structure-design ceilings."""
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from itertools import product
from math import floor, isclose, isfinite
from pathlib import Path
import struct

from .backend import TagDocument, read_only_tags
from .scenario_resources import _copy_field, _fingerprint


CEILINGS = 'soft ceilings block'
MOPP = 'soft ceiling mopp code block'
TRIANGLES = 'soft ceiling triangles'
DESIGN_REFERENCES = ('structure design', 'local structure design')
NEIGHBOURS = tuple(product((-1, 0, 1), repeat=3))


@dataclass(frozen=True)
class Ceiling:
    name: str
    kind: int
    triangles: tuple


@dataclass(frozen=True)
class Build:
    path: Path
    baseline: str
    source_digest: str
    generated: bytes | None


@dataclass(frozen=True)
class Update:
    path: Path
    stamp: str
    baseline: str
    source_digest: str
    data: bytes


@dataclass(frozen=True)
class CollisionDraft:
    path: Path
    baseline: str
    build: Build | None = None


def physics(document):
    return document.required_field(document.tag.root(), 'physics').as_struct()


def signature(document):
    owner = physics(document)
    return sha256(b''.join(_fingerprint(owner.field(name)) for name in (CEILINGS, MOPP))).hexdigest()


def design_references(document):
    for row in document.block(document.tag.root(), 'structure designs'):
        for field in DESIGN_REFERENCES:
            ref = document.reference(row, field)
            if ref is not None:
                yield ref


def targets(document):
    paths = {}
    for ref in design_references(document):
        if not document.path_exists(ref):
            continue
        path = Path(ref.Filename).resolve()
        if path.is_relative_to(document.tags_root):
            paths[path] = ref.ShortName
    return paths


def read(document):
    rows = []
    for row in document.block(physics(document), CEILINGS):
        triangles = tuple(tuple(tuple(document.value(tri, f'vertex{i}').to_array()) for i in range(3))
                          for tri in document.block(row, TRIANGLES))
        rows.append(Ceiling(str(document.value(row, 'name') or ''),
                            document.required_field(row, 'type').options().current, triangles))
    return tuple(rows)


def collision(document):
    trees = tuple((struct.pack('<4f', *(document.value(row, f'v.{axis}') for axis in 'ijkw')),
                   bytes(byte.raw[0] for byte in document.block(row, 'mopp data block')))
                  for row in document.block(physics(document), MOPP))
    return read(document), trees


def source_hash(surfaces):
    digest = sha256()
    for surface in surfaces:
        name = surface.name.encode('utf-8')
        digest.update(struct.pack('<III', len(name), surface.kind, len(surface.triangles)))
        digest.update(name)
        for triangle in surface.triangles:
            for point in triangle:
                digest.update(struct.pack('<3f', *point))
    return digest.hexdigest()


def normal(triangle):
    a, b, c = triangle
    u = tuple(b[i] - a[i] for i in range(3))
    v = tuple(c[i] - a[i] for i in range(3))
    x, y, z = (u[1]*v[2] - u[2]*v[1], u[2]*v[0] - u[0]*v[2], u[0]*v[1] - u[1]*v[0])
    length = (x*x + y*y + z*z) ** .5
    if not isfinite(length) or not length:
        raise ValueError('Ceiling collision needs finite triangles with nonzero area.')
    return x/length, y/length, z/length


def validate_source(surfaces):
    for surface in surfaces:
        if not 0 <= surface.kind < 3 or '\0' in surface.name or len(surface.name.encode('utf-8')) > 127:
            raise ValueError('Invalid ceiling name or boundary type.')
        if not surface.triangles:
            raise ValueError(f'{surface.name or "Unnamed ceiling"} has no faces. Delete its mesh to remove the boundary.')
        for triangle in surface.triangles:
            if any(not isfinite(value) for point in triangle for value in point):
                raise ValueError('Ceiling vertices must be finite.')
            normal(triangle)


def grouped(surfaces):
    result = defaultdict(list)
    for row in surfaces:
        result[(row.name, row.kind)].extend(row.triangles)
    return result


def matches(source, compiled):
    """Tool may reorder rows/faces and rotate a triangle's starting vertex."""
    a, b = grouped(source), grouped(compiled)
    if a.keys() != b.keys():
        return False

    def same(left, right):
        if len(left) != len(right):
            return False
        # Tool converts Float32 authoring centimeters to world units. Use the
        # largest acceptable rounding distance to index the triangle centers.
        span = max((abs(v) for tri in left for vertex in tri for v in vertex), default=0.)
        size = max(.00004, span * 2e-7)

        def cell(triangle):
            return tuple(floor(sum(point[i] for point in triangle) / (3 * size)) for i in range(3))

        def equivalent(triangle, candidate):
            return any(all(isclose(x, y, rel_tol=2e-7, abs_tol=.00004)
                           for a, b in zip(triangle, candidate[n:] + candidate[:n]) for x, y in zip(a, b))
                       for n in range(3))

        buckets = defaultdict(list)
        for triangle in right:
            buckets[cell(triangle)].append(triangle)
        for triangle in left:
            i, j, k = cell(triangle)
            found = False
            for dx, dy, dz in NEIGHBOURS:
                candidates = buckets.get((i+dx, j+dy, k+dz), ())
                match = next((n for n, candidate in enumerate(candidates) if equivalent(triangle, candidate)), None)
                if match is not None:
                    candidates.pop(match)
                    found = True
                    break
            if not found:
                return False
        return True

    return all(same(triangles, b[key]) for key, triangles in a.items())


def collect_build(output, root, path, baseline, surfaces):
    if not surfaces:
        return Build(path, baseline, source_hash(surfaces), None)
    with read_only_tags(), TagDocument(output, tags_root=root, game='reach', must_exist=True) as compiled:
        if not matches(surfaces, read(compiled)):
            raise ValueError('Reach Tool changed the boundary names, types or triangles. The build was discarded.')
        owner = physics(compiled)
        if not len(compiled.block(owner, MOPP)):
            raise ValueError('Reach Tool did not generate ceiling collision.')
        return Build(path, baseline, source_hash(surfaces), compiled.tag.write_to_bytes())


def copy_mopps(source, target):
    generated, saved = source.field(MOPP).as_block(), target.field(MOPP).as_block()
    while len(saved) > len(generated):
        saved.delete(len(saved)-1)
    scalars = ('size', 'count', 'v.i', 'v.j', 'v.k', 'v.w', 'int m_size', 'int m_capacityAndFlags')
    for index, current in enumerate(generated):
        row = saved[index] if index < len(saved) else saved[saved.add()]
        # Stock Reach tags retain the older 64-byte row. Tool emits the
        # 96-byte layout with native pointer values. Preserve the destination
        # layout and copy only scalar collision settings and serialized bytes.
        for name in scalars:
            row.field(name).set(current.field(name).value)
        old_kind = row.field('m_buildType') or row.field('mopp build type')
        new_kind = current.field('m_buildType') or current.field('mopp build type')
        old_kind.set(new_kind.value)
        _copy_field(current.field('mopp data block'), row.field('mopp data block'))


def stage(scenario, built):
    """Copy only compiled ceiling triangles and their matching Havok tree."""
    if not built:
        return ()
    allowed = targets(scenario)
    result = []
    for build in built:
        if build.path not in allowed:
            raise ValueError('The built design is no longer referenced by this scenario.')
        stamp = sha256(build.path.read_bytes()).hexdigest()
        with read_only_tags(), TagDocument(build.path, tags_root=scenario.tags_root, game='reach', must_exist=True) as design:
            if signature(design) != build.baseline:
                raise ValueError(f'{build.path.name} changed on disk. Reload its ceilings before saving.')
            owner = physics(design)
            if build.generated is None:
                for name in (CEILINGS, MOPP):
                    design.block(owner, name).clear()
            else:
                original = design.tag
                compiled = design.api.TagFile.read_from_bytes(build.generated)
                design._tag = compiled
                try:
                    generated = physics(design)
                finally:
                    design._tag = original
                _copy_field(generated.field(CEILINGS), owner.field(CEILINGS))
                copy_mopps(generated, owner)
            result.append(Update(build.path, stamp, signature(design), build.source_digest, design.tag.write_to_bytes()))
    return tuple(result)
