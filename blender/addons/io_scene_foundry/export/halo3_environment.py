"""Reconcile authored H3 cluster environments with newly compiled geometry.

H3 Sapien's 45DF30 projects scenario assignments to BSP clusters. A changed
checksum/count selects the nearest saved centroid using float32 distances;
419F50 tests freshness and 41A040 writes the resulting metadata back.
"""
from dataclasses import dataclass
from math import isfinite
import struct

from ..exceptions import ExportCancelled
from ..tags.backend import TagDocument, read_only_tags
from ..tags.scenario_resources import _copy_field


# Scenario assignment, scenario palette, BSP assignment, BSP palette.
ASSIGNMENTS = (
    ('acoustics', 'acoustics palette', 'acoustics', 'acoustics palette'),
    ('OLD background sounds', 'OLD background sound palette', 'background sound', 'background sound palette'),
    ('sound environments', 'sound environment palette', 'sound environment', 'sound environment palette'),
    ('weather properties', 'weather palette', 'weather', 'weather palette'),
    ('atmospheric properties', 'atmosphere', 'atmosphere index', 'atmosphere palette'),
    ('camera fx properties', 'camera fx palette', 'camera fx index', 'camera fx palette'),
)
MAX_FLOAT = struct.unpack('<f', bytes.fromhex('ffff7f7f'))[0]


def f32(value):
    try:
        return struct.unpack('<f', struct.pack('<f', value))[0]
    except OverflowError:
        return float('inf')


@dataclass(frozen=True)
class Environment:
    checksum: int
    centroids: tuple
    assignments: tuple  # One tuple per old cluster, in ASSIGNMENTS order.


@dataclass(frozen=True)
class Geometry:
    checksum: int
    centroids: tuple  # None denotes native empty/sentinel bounds.


def capture(document, slots):
    """Detach selected authoring before Tool changes either scenario or BSP."""
    root = document.tag.root()
    records = document.block(root, 'scenario cluster data')
    bsps = document.block(root, 'structure bsps')
    result = {}
    for slot in slots:
        # An intentionally empty destination must not be repopulated from its
        # template or from stale split-resource copies.
        result[slot] = None
        if slot >= len(records):
            continue
        row = records[slot]
        centers = tuple(tuple(item.field('centroid').value.to_array())
                        for item in document.block(row, 'cluster centroids'))
        columns = [tuple(int(item.field('type').value) for item in document.block(row, name))
                   for name, *_ in ASSIGNMENTS]
        reference = document.reference(row, 'bsp')
        expected = document.reference(bsps[slot], 'structure bsp') if slot < len(bsps) else None
        if reference is None and not centers and not any(columns):
            continue
        if (reference is None or expected is None or
                reference.RelativePathWithExtension.casefold() != expected.RelativePathWithExtension.casefold()):
            raise ExportCancelled('Cluster environments do not match their scenario BSP slots; reimport before exporting')
        count = len(centers)
        for column, (name, palette, bsp_field, _) in zip(columns, ASSIGNMENTS):
            if column and len(column) != count:
                raise ExportCancelled(f'Cluster {name} and saved centroids have different counts')
            limit = len(document.block(root, palette))
            if any(value < -1 or value >= limit or
                   (bsp_field in {'atmosphere index', 'camera fx index'} and value > 127) for value in column):
                raise ExportCancelled(f'Cluster {name} contain an invalid palette index')
        # Empty individual channels are explicit cleared assignments, represented
        # by NONE in the rebuilt table, not by a native zero-filled resize.
        columns = [column or (-1,) * count for column in columns]
        result[slot] = Environment(int(row.field('bsp checksum').value), centers, tuple(zip(*columns)))
    return result


def geometry(document):
    centers = []
    for row in document.block(document.tag.root(), 'clusters'):
        axes = [row.field('bounds ' + axis).value for axis in 'xyz']
        values = [v for axis in axes for v in (axis.lower, axis.upper)]
        if any(not isfinite(v) for v in values):
            raise ExportCancelled('Rebuilt BSP has non-finite cluster bounds')
        if MAX_FLOAT in values or any(axis.lower > axis.upper for axis in axes):
            centers.append(None)
        else:
            centers.append(tuple(f32(f32(axis.lower + axis.upper) * .5) for axis in axes))
    return Geometry(int(document.tag.root().field('import info checksum').value), tuple(centers))


def reconcile(source, target, *, cleared=(-1,) * len(ASSIGNMENTS)):
    """Return detached assignments; reject conflicting equally close matches."""
    if source is None:
        return (cleared,) * len(target.centroids)
    if source.checksum == target.checksum and len(source.centroids) == len(target.centroids):
        return source.assignments
    result = []
    for center in target.centroids:
        if center is None:
            result.append(cleared)
            continue
        distance, candidates = MAX_FLOAT, set()
        for point, assignment in zip(source.centroids, source.assignments):
            if not all(isfinite(v) and abs(v) < 1e30 for v in point):
                continue
            x, y, z = (f32(a - b) for a, b in zip(point, center))
            squared = f32(f32(f32(y*y) + f32(x*x)) + f32(z*z))
            if squared < distance:
                distance, candidates = squared, {assignment}
            elif squared == distance and squared < MAX_FLOAT:
                candidates.add(assignment)
        if len(candidates) > 1:
            raise ExportCancelled('Equally close saved clusters have different environment settings; '
                                  'cannot safely assign the rebuilt cluster')
        if not candidates and any(values != cleared for values in source.assignments):
            raise ExportCancelled('No valid saved cluster centre can locate the authored environment settings')
        result.append(next(iter(candidates), cleared))
    return tuple(result)


def project(document, bsp, assignments):
    """Publish the renderer's BSP copy as well as the scenario authoring table."""
    for _, source_palette, _, target_palette in ASSIGNMENTS:
        _copy_field(document.tag.root().field(source_palette), bsp.tag.root().field(target_palette))
    for row, values in zip(bsp.block(bsp.tag.root(), 'clusters'), assignments):
        for (_, _, field, _), value in zip(ASSIGNMENTS, values):
            row.field(field).set(value)
        for field in ('acoustics sound cluster index', 'background sound sound cluster index', 'reverb sound cluster index'):
            row.field(field).set(-1)
    # These groups address the old projected sound assignments. Sapien/Tool
    # regenerates them; retaining the previous groups would be misleading.
    for name in ('acoustics sound clusters', 'ambience sound clusters', 'reverb sound clusters'):
        field = bsp.tag.root().field(name)
        if field is not None:
            field.as_block().clear()
    bsp.tag_has_changes = True


def restore(sources, document, bindings, resolve):
    plan = []
    for slot, path in bindings.items():
        with read_only_tags(), TagDocument(resolve(path), tags_root=document.tags_root,
                                           game=document.game, must_exist=True) as bsp:
            compiled = geometry(bsp)
        source = sources.get(slot)
        plan.append((slot, path, compiled, reconcile(source, compiled), source))
    # All spatial/palette checks precede mutations. The encompassing scenario
    # transaction backs up compiled BSPs and localized split resources too.
    for slot, path, compiled, assignments, source in plan:
        with TagDocument(resolve(path), tags_root=document.tags_root, game=document.game, must_exist=True) as bsp:
            project(document, bsp, assignments)
        if source is None:
            continue
        row = document.block(document.tag.root(), 'scenario cluster data')[slot]
        document.set_reference(row, 'bsp', path)
        row.field('bsp checksum').set(compiled.checksum)
        for column, (name, *_) in enumerate(ASSIGNMENTS):
            block = document.block(document.block(document.tag.root(), 'scenario cluster data')[slot], name)
            block.clear()
            for values in assignments:
                block = document.block(document.block(document.tag.root(), 'scenario cluster data')[slot], name)
                block[block.add()].field('type').set(values[column])
        block = document.block(document.block(document.tag.root(), 'scenario cluster data')[slot], 'cluster centroids')
        block.clear()
        for point in compiled.centroids:
            block = document.block(document.block(document.tag.root(), 'scenario cluster data')[slot], 'cluster centroids')
            field = block[block.add()].field('centroid')
            field.set(type(field.value)(*(point if point is not None else (MAX_FLOAT,) * 3)))
        document.tag_has_changes = True
