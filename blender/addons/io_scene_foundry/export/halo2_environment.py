"""Rebind authored H2 cluster environments to newly compiled BSPs."""
from dataclasses import dataclass
from math import isfinite

from ..exceptions import ExportCancelled
from ..tags.backend import TagDocument, read_only_tags
from .halo1_scenario import key


ASSIGNMENTS = (
    ('background sounds', 'background sound palette'),
    ('sound environments', 'sound environment palette'),
    ('weather properties', 'weather palette'),
    ('atmospheric fog properties', 'atmospheric fog palette'),
)
TOLERANCE = .00025  # Existing classic BSP reconstruction tolerance in tag units.


@dataclass(frozen=True)
class Geometry:
    bounds: tuple
    checksum: int

    @property
    def centroids(self):
        return tuple(tuple((a+b)*.5 for a,b in zip(lower,upper)) for lower,upper in self.bounds)


@dataclass(frozen=True)
class Environment:
    geometry: Geometry
    assignments: tuple


def read_geometry(path, tags_root):
    with read_only_tags(), TagDocument(path, tags_root=tags_root, game='halo2', must_exist=True) as document:
        bounds, checksums = [], set()
        for row in document.block(document.tag.root(), 'clusters'):
            axes = [document.value(row, f'bounds {axis}') for axis in 'xyz']
            corners = tuple(tuple(getattr(axis, edge) for axis in axes) for edge in ('lower','upper'))
            if (any(not isfinite(x) for corner in corners for x in corner)
                    or any(a>b for a,b in zip(*corners))):
                raise ExportCancelled('Cannot preserve cluster environments: BSP bounds are invalid')
            bounds.append(corners)
            checksums.add(int(document.value(row, 'checksum from structure')))
        if len(checksums)>1:
            raise ExportCancelled('Cannot preserve cluster environments: BSP cluster checksums disagree')
        return Geometry(tuple(bounds), next(iter(checksums), 0))


def capture(document, resolve):
    """Detach assignments and source geometry before Tool overwrites the BSP."""
    root = document.tag.root()
    slots = {}
    for index,row in enumerate(document.block(root, 'structure bsps')):
        ref = document.reference(row, 'structure bsp')
        if ref is not None:
            slots.setdefault(key(ref.RelativePathWithExtension), []).append(index)
    result = {}
    for row in document.block(root, 'scenario cluster data'):
        ref = document.reference(row, 'bsp')
        if ref is None:
            if any(len(document.block(row, name)) for name in ('cluster centroids', *(a for a,_ in ASSIGNMENTS))):
                raise ExportCancelled('Cluster environment assignments have no BSP reference')
            continue  # Empty editor placeholder, not authored assignments.
        matches = slots.get(key(ref.RelativePathWithExtension), ())
        if len(matches)!=1 or matches[0] in result:
            raise ExportCancelled('Cluster environment records have ambiguous BSP references')
        geometry = read_geometry(resolve(ref.RelativePathWithExtension), document.tags_root)
        if document.value(row, 'bsp checksum') != geometry.checksum:
            raise ExportCancelled('Cluster environment assignments are stale for their source BSP')
        count = len(geometry.bounds)
        centroids = [tuple(document.value(item, 'centroid').to_array())
                     for item in document.block(row, 'cluster centroids')]
        if centroids and (len(centroids)!=count or any(
                not isfinite(a) or abs(a-b)>TOLERANCE
                for actual,expected in zip(centroids,geometry.centroids) for a,b in zip(actual,expected))):
            raise ExportCancelled('Cluster environment centroids do not match their source BSP')
        columns = []
        for field,palette in ASSIGNMENTS:
            values = tuple(int(document.value(item, 'type')) for item in document.block(row, field))
            if not values:
                values = (-1,)*count
            palette_count = len(document.block(root, palette))
            if len(values)!=count or any(index < -1 or index >= palette_count for index in values):
                raise ExportCancelled(f'Cluster {field} contain an invalid count or palette index')
            columns.append(values)
        result[matches[0]] = Environment(geometry, tuple(zip(*columns)))
    return result


def rebind(source, target):
    """Spatial matches may share an assignment, but never choose between them."""
    values = source.assignments
    if not values:
        if target.bounds:
            raise ExportCancelled('Source BSP has no cluster environments for the rebuilt geometry')
        return ()
    if len(set(values)) == 1:
        # Splitting or merging uniformly assigned clusters is unambiguous.
        return (values[0],)*len(target.bounds)
    result = []
    for bounds in target.bounds:
        candidates = {values[index] for index,original in enumerate(source.geometry.bounds)
                      if all(abs(a-b)<=TOLERANCE for ac,bc in zip(bounds,original) for a,b in zip(ac,bc))}
        if len(candidates)!=1:
            raise ExportCancelled('Cannot safely match rebuilt BSP clusters to their environment assignments; '
                                  'the previous output tags have been retained')
        result.append(candidates.pop())
    return tuple(result)


def restore(sources, document, resolve):
    # Resolve and validate every BSP before writing any assignment records.
    plan = []
    for index,source in sorted(sources.items()):
        row = document.block(document.tag.root(), 'structure bsps')[index]
        ref = document.reference(row, 'structure bsp')
        if ref is None:
            raise ExportCancelled('Rebuilt cluster environments have no BSP reference')
        geometry = read_geometry(resolve(ref.RelativePathWithExtension), document.tags_root)
        plan.append((ref, geometry, rebind(source, geometry)))
    document.block(document.tag.root(), 'scenario cluster data').clear()
    for ref,geometry,assignments in plan:
        block = document.block(document.tag.root(), 'scenario cluster data')
        index = block.add()
        document.set_reference(block[index], 'bsp', ref)
        block[index].field('bsp checksum').set(geometry.checksum)
        # Growing nested blocks invalidates handles: reacquire their owner.
        for column,(field,_) in enumerate(ASSIGNMENTS):
            for values in assignments:
                row = document.block(document.tag.root(), 'scenario cluster data')[index]
                entries = document.block(row, field)
                entries[entries.add()].field('type').set(values[column])
        for centroid in geometry.centroids:
            row = document.block(document.tag.root(), 'scenario cluster data')[index]
            entries = document.block(row, 'cluster centroids')
            field = entries[entries.add()].field('centroid')
            field.set(type(field.value)(*centroid))
    document.tag_has_changes = True
