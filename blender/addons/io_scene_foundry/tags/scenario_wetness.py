"""Resolve a Reach wetness atlas through the saved lightmap's BSP binding."""
from __future__ import annotations

from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
from functools import cached_property
from hashlib import sha256
from pathlib import Path, PureWindowsPath

import numpy as np

from ..mcc_texture import decode_texture
from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_clusters import block, key, read_value
from .scenario_save_history import current, disk_revision, read_bytes


@dataclass(frozen=True)
class Mask:
    bsp: str
    lightmap: str
    data: str
    bitmap: str
    width: int
    height: int
    payload: bytes
    format: str
    stamp: str
    layout: str
    bsp_index: int
    structure_checksum: int
    lightmap_checksum: int
    probe_stamp: str
    probes: bytes
    instance_offsets: tuple[tuple[int, bool], ...]
    airprobes: AirprobeLayout | None = None

    def pixels(self):
        # Reach rounds its two interpolated RGB endpoints. Floor rounding can
        # change all four wetness bits even when the displayed colour is close.
        kind = 'PF_DXT5' if self.format == 'dxt5' else 'PF_B8G8R8A8'
        return decode_texture(self.payload, self.width, self.height, kind, round_rgb=True)


@dataclass(frozen=True)
class Edit:
    bsp: str
    bitmap: str
    stamp: str
    layout: str
    samples: tuple[tuple[int, bool], ...]
    probes: tuple[tuple[int, int], ...] = ()
    probe_stamp: str = ''
    airprobes: tuple[tuple[int, bool], ...] = ()
    airprobe_layout: str = ''
    airprobes_enabled: bool | None = None

    @property
    def edits_airprobes(self):
        return bool(self.airprobes) or self.airprobes_enabled is not None


@dataclass(frozen=True)
class Update:
    path: Path
    data: bytes
    stamp: str | None
    lighting_checks: tuple[tuple[Path, Path, str | None], ...] = ()


@dataclass(frozen=True)
class ClusterExposure:
    positions: np.ndarray
    triangles: np.ndarray
    offset: int
    exposed: np.ndarray
    bitmap: str
    stamp: str
    layout: str
    atlas_indices: np.ndarray | None = None
    # Half-open vertex and triangle ranges for separately indexed surfaces.
    parts: tuple[tuple[int, int, int, int], ...] = ()

    @cached_property
    def samples(self):
        if self.atlas_indices is not None:
            return self.atlas_indices
        return np.arange(self.offset, self.offset + len(self.exposed), dtype=np.int64)

    @cached_property
    def atlas_order(self):
        if self.atlas_indices is not None and np.any(self.samples[:-1] > self.samples[1:]):
            return self.samples.argsort()
        return None

    def sample_slots(self, indices):
        """Match packed atlas indices to this surface's vertex order."""
        order = self.atlas_order
        slots = self.samples.searchsorted(indices, sorter=order)
        present = slots < len(self.samples)
        if order is not None:
            slots[present] = order[slots[present]]
        present[present] = self.samples[slots[present]] == indices[present]
        return slots[present], present


@dataclass(frozen=True)
class Instance:
    index: int
    name: str
    probe: int | None
    center: tuple[float, float, float]
    bounds: tuple


@dataclass(frozen=True)
class AirprobeExposure:
    name: str
    position: tuple[float, float, float]
    exposed: bool | None
    index: int = -1


@dataclass(frozen=True)
class AirprobeLayout:
    lighting: str
    offset: int
    rows: tuple[AirprobeExposure, ...]
    words: tuple[int, ...]
    word_count: int

    @cached_property
    def stamp(self):
        rows = tuple((row.name, row.position) for row in self.rows)
        return sha256(repr((self.lighting, self.offset, rows, self.word_count)).encode()).hexdigest()


def baked_airprobe(row, index, exposed):
    position = tuple(row.field('airprobe position').value.to_array())
    if not np.isfinite(position).all():
        raise ValueError(f'Baked airprobe {index} has an invalid position.')
    return AirprobeExposure(read_value(row, 'airprobe name') or '', position, exposed, index)


def airprobe_exposure(lighting, data):
    rows = block(lighting, 'airprobes')
    if not len(rows):
        return ()
    # The stored prefix starts at zero even in shipped masks with the channel
    # disabled (-1). Confirm ownership before editing or enabling that prefix.
    words = block(data, 'wetness')
    scalars = block(data, 'wetness in bytes')
    if (read_value(data, 'air_probe offset') not in (-1, 0) or len(scalars) < len(rows)
            or len(words) * 32 < len(rows)
            or any(read_value(entry, 'single probe') and read_value(entry, 'cluster offset') < len(rows)
                   for entry in block(data, 'instance_offset'))):
        raise ValueError('The saved wetness layout does not match the baked airprobes. Rebuild Wetness for this BSP.')
    result = []
    for i, row in enumerate(rows):
        bit = (read_value(words[i // 32], 'bits') >> (i % 32)) & 1
        if (read_value(scalars[i], 'bytes') & 0xff) != bit:
            raise ValueError(f'Airprobe {i} has conflicting wetness samples. Rebuild Wetness for this BSP.')
        result.append(baked_airprobe(row, i, bool(bit)))
    return tuple(result)


def read_airprobes(path, root, bsp, *, allow_unbound=False, with_mask=False):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        binding = bound_lighting(document, bsp)
        index, _, row, lighting = binding
        wetness = reference(document, row, 'wetness bsp reference', '.scenario_wetness_bsp_data')
        if not wetness or not exists(document.tags_root / wetness):
            if allow_unbound:
                rows = tuple(baked_airprobe(point, i, None) for i, point in enumerate(block(lighting, 'airprobes')))
                return (rows, None) if with_mask else rows
            raise ValueError('The selected BSP has no saved wetness mask. Generate Wetness Data first.')
        if with_mask:
            try:
                mask, *_ = read_bound(document, bsp, with_airprobes=True, binding=binding)
            except ValueError:
                if not allow_unbound:
                    raise
                # Keep the baked probes inspectable if the vertex atlas is damaged.
            else:
                return mask.airprobes.rows, mask
        data = open_root(document, wetness)
        validate_wetness_geometry(index, open_root(document, bsp), lighting, data)
        rows = airprobe_exposure(lighting, data)
        return (rows, None) if with_mask else rows


def exposure_samples(red, first, count):
    """Reach addresses one low red bit per vertex in row-major texel order."""
    flat = np.asarray(red, dtype=np.uint8).ravel()
    if first < 0 or count < 0 or first + count > 4 * flat.size:
        raise ValueError('The cluster sample range is outside the wetness mask.')
    samples = np.arange(first, first + count, dtype=np.int64)
    return (flat[samples // 4] & (1 << (samples % 4))) != 0


def source_geometry(structure, lightmap_bsp):
    # Wet-mask generation prefers the lightmap mesh when its structure
    # checksum matches and falls back to the structure mesh otherwise.
    geometry_field = (lightmap_bsp.field('imported geometry')
                      if read_value(structure, 'import info checksum') ==
                      read_value(lightmap_bsp, 'structure BSP import checksum')
                      else structure.field('render geometry'))
    if geometry_field is None:
        raise ValueError('The wetness mask has no matching source geometry.')
    return geometry_field.as_struct()


def mesh_surface(geometry, mesh_index, *, allow_empty=False):
    meshes = block(geometry, 'per mesh temporary')
    if not 0 <= mesh_index < len(meshes):
        raise ValueError('The wetness mask has no matching source mesh for this surface.')
    mesh = meshes[mesh_index]
    vertices = block(mesh, 'raw vertices')
    indices = block(mesh, 'raw indices32')
    index_mask = 0xffffffff
    if not len(indices):
        indices = block(mesh, 'raw indices')
        index_mask = 0xffff
    if allow_empty and not len(vertices) and not len(indices):
        return None
    if (not len(vertices) or not len(indices) or len(indices) % 3
            or not mesh.field('flags').get_flag('indices are triangle lists')):
        raise ValueError('This surface has no saved triangle mesh for the wetness overlay.')
    positions = np.asarray([vertex.field('position').value.to_array() for vertex in vertices], dtype=np.float32)
    triangles = np.asarray([read_value(index, 'word') & index_mask for index in indices], dtype=np.int64).reshape(-1, 3)
    if not np.isfinite(positions).all() or triangles.max() >= len(positions):
        raise ValueError('The wetness overlay mesh has invalid vertices or indices.')
    return positions, triangles.astype(np.int32)


def exposure_surface(mask, positions, triangles, start, end, *, red=None):
    if start + len(positions) > end:
        raise ValueError('The wetness sample offsets do not match the saved source geometry.')
    if red is None:
        red = mask.pixels()[:, :, 0]
    exposed = exposure_samples(red, start, len(positions))
    return ClusterExposure(positions, triangles, start, exposed, mask.bitmap, mask.stamp, mask.layout)


def cluster_exposures(mask, structure, lightmap_bsp, data, indices=None):
    clusters = block(structure, 'clusters')
    geometry = source_geometry(structure, lightmap_bsp)
    red = np.ascontiguousarray(mask.pixels()[:, :, 0])
    offsets = [read_value(row, 'cluster offset') for row in block(data, 'cluster_offset')]
    # Single-probe instance offsets index the separate scalar byte table.
    instance_starts = [offset for offset, single in mask.instance_offsets if not single]
    capacity = mask.width * mask.height * 4
    all_clusters = indices is None
    for index in range(len(clusters)) if all_clusters else indices:
        if not 0 <= index < len(clusters):
            raise ValueError('Select a BSP cluster to show its wetness.')
        mesh_index = read_value(clusters[index], 'mesh index', -1)
        if all_clusters and mesh_index == -1:
            continue
        mesh = mesh_surface(geometry, mesh_index, allow_empty=all_clusters)
        if mesh is None:
            continue
        positions, triangles = mesh
        start = offsets[index]
        bounds = offsets[index + 1:] + instance_starts
        end = min((offset for offset in bounds if offset >= start), default=capacity)
        yield exposure_surface(mask, positions, triangles, start, end, red=red)


def cluster_exposure(mask, structure, lightmap_bsp, data, cluster_index):
    return next(cluster_exposures(mask, structure, lightmap_bsp, data, (cluster_index,)))


def join_exposure(mask, surfaces, *, partition=False):
    if not surfaces:
        raise ValueError('This BSP has no vertex wetness geometry to paint.')
    if len(surfaces) == 1:
        return surfaces[0]
    positions, triangles, exposed, samples = [], [], [], []
    parts = []
    vertex = face = 0
    for surface in surfaces:
        positions.append(surface.positions)
        triangles.append(surface.triangles + vertex)
        exposed.append(surface.exposed)
        samples.append(surface.samples)
        if partition:
            parts.append((vertex, vertex + len(surface.positions), face, face + len(surface.triangles)))
        vertex += len(surface.exposed)
        face += len(surface.triangles)
    combined = ClusterExposure(np.concatenate(positions), np.concatenate(triangles), surfaces[0].offset,
                               np.concatenate(exposed), mask.bitmap, mask.stamp, mask.layout, np.concatenate(samples),
                               tuple(parts))
    ordered = combined.samples if combined.atlas_order is None else combined.samples[combined.atlas_order]
    if np.any(ordered[:-1] == ordered[1:]):
        raise ValueError('The wetness sample ranges overlap in the atlas.')
    return combined


def bsp_exposure(mask, structure, lightmap_bsp, data, *, include_instances=False):
    clusters = sorted(cluster_exposures(mask, structure, lightmap_bsp, data), key=lambda surface: surface.offset)
    if not include_instances:
        return join_exposure(mask, clusters)
    surfaces = [join_exposure(mask, clusters)] if clusters else []
    surfaces.extend(instance_exposures(mask, structure, lightmap_bsp, data))
    return join_exposure(mask, surfaces, partition=True)


def instance_mesh(geometry, row, meshes, *, allow_empty=False):
    index = read_value(row, 'mesh_index', -1)
    if allow_empty and index == -1:
        return None
    if index not in meshes:
        meshes[index] = mesh_surface(geometry, index, allow_empty=allow_empty)
    if meshes[index] is None:
        return None
    positions, triangles = meshes[index]
    compression = read_value(row, 'compression_index', -1)
    if compression >= 0:
        bounds = block(geometry, 'compression info')
        if compression >= len(bounds):
            raise ValueError('The wetness instance has missing compression bounds.')
        x0, x1, y0 = bounds[compression].field('position bounds 0').value.to_array()
        y1, z0, z1 = bounds[compression].field('position bounds 1').value.to_array()
        positions = positions * np.asarray((x1 - x0, y1 - y0, z1 - z0), np.float32) + (x0, y0, z0)
    basis = np.asarray([row.field(name).value.to_array() for name in ('forward', 'left', 'up')])
    origin = np.asarray(row.field('position').value.to_array())
    world = np.asarray((positions @ basis) * read_value(row, 'scale', 1.) + origin, dtype=np.float32)
    if not np.isfinite(world).all():
        raise ValueError('The wetness instance has an invalid transform.')
    return world, triangles


def instance_exposures(mask, structure, lightmap_bsp, data, indices=None):
    instances = block(structure, 'instanced geometry instances')
    capacity = mask.width * mask.height * 4
    packed = sorted((offset, i) for i, (offset, single) in enumerate(mask.instance_offsets) if not single)
    limits = {index: end for (_, index), (end, _) in zip(packed, packed[1:] + [(capacity, -1)])}
    cluster_starts = sorted(read_value(row, 'cluster offset') for row in block(data, 'cluster_offset'))
    geometry = source_geometry(structure, lightmap_bsp)
    red = np.ascontiguousarray(mask.pixels()[:, :, 0])
    meshes = {}
    all_instances = indices is None
    if all_instances:
        indices = sorted(limits)
    for index in indices:
        if not 0 <= index < len(instances):
            raise ValueError('Select a BSP instance to show its wetness.')
        start, single = mask.instance_offsets[index]
        if single:
            raise ValueError('This instance uses one probe exposure for the entire mesh.')
        mesh = instance_mesh(geometry, instances[index], meshes, allow_empty=all_instances)
        if mesh is None:
            continue
        next_cluster = bisect_left(cluster_starts, start)
        end = limits[index]
        if next_cluster < len(cluster_starts):
            end = min(end, cluster_starts[next_cluster])
        yield exposure_surface(mask, *mesh, start, end, red=red)


def instance_exposure(mask, structure, lightmap_bsp, data, index):
    return next(instance_exposures(mask, structure, lightmap_bsp, data, (index,)))


def reference(document, row, name, extension):
    ref = document.reference(row, name)
    if ref is None:
        return ''
    path = PureWindowsPath(ref.RelativePathWithExtension)
    if path.is_absolute() or path.drive or '..' in path.parts or path.suffix.casefold() != extension:
        raise ValueError(f'Invalid {name} reference while reading lighting for {document.path}.')
    return path.as_posix()


def open_root(document, reference):
    try:
        path = (document.tags_root / reference).resolve()
        scope = current()
        tag = (document.api.TagFile.read_from_bytes(read_bytes(path)) if scope and path in scope.reads
               else document.api.TagFile.read(path))
        return tag.root()
    except (OSError, ValueError, RuntimeError, document.api.BlamTagsError) as exc:
        raise ValueError(f'Could not read {reference}.') from exc


def bound_tag(document, reference):
    try:
        raw = read_bytes(document.tags_root / reference)
        return document.api.TagFile.read_from_bytes(raw), sha256(raw).hexdigest()
    except (OSError, RuntimeError, ValueError, document.api.BlamTagsError) as exc:
        raise ValueError(f'Could not read {reference}.') from exc


def exists(path):
    path = path.resolve()
    scope = current()
    return scope.reads[path] is not None if scope and path in scope.reads else path.is_file()


def bsp_binding(document, lightmap, index):
    refs = block(lightmap, 'lightmap BSP references')
    # The lightmap omits unlit BSPs. Check the recorded index even when the
    # usual case has one lightmap row at the corresponding scenario index.
    order = ([index] if index < len(refs) else []) + [i for i in range(len(refs)) if i != index]
    for i in order:
        row = refs[i]
        path = reference(document, row, 'lightmap bsp data reference', '.scenario_lightmap_bsp_data')
        if not path or not exists(document.tags_root / path):
            continue
        data = open_root(document, path)
        if read_value(data, 'bsp reference index', -1) == index:
            return row, data
    raise ValueError('The selected BSP has no available saved lightmap data.')


def bound_lighting(document, bsp):
    scenario = document.tag.root()
    indices = [i for i, row in enumerate(block(scenario, 'structure bsps'))
               if key(reference(document, row, 'structure bsp', '.scenario_structure_bsp')) == key(bsp)]
    if len(indices) != 1:
        raise ValueError('The selected BSP does not have a unique slot in this scenario.')
    index, = indices
    lightmap = reference(document, scenario, 'new lightmaps', '.scenario_lightmap')
    if not lightmap:
        raise ValueError('This scenario has no saved lightmap.')
    row, lightmap_bsp = bsp_binding(document, open_root(document, lightmap), index)
    return index, lightmap, row, lightmap_bsp


def validate_wetness_geometry(index, structure, lightmap_bsp, data):
    expected = read_value(structure, 'import info checksum')
    lightmap_checksum = read_value(lightmap_bsp, 'structure BSP import checksum')
    if (expected is None or lightmap_checksum is None or read_value(data, 'bsp reference index', -1) not in (-1, index)
            or read_value(data, 'structure BSP import checksum') != expected
            or read_value(data, 'lightmap BSP import checksum') != lightmap_checksum):
        raise ValueError('The wetness mask was generated for different BSP or lightmap geometry.')
    if (len(block(data, 'cluster_offset')) != len(block(structure, 'clusters'))
            or len(block(data, 'instance_offset')) != len(block(structure, 'instanced geometry instances'))):
        raise ValueError('The wetness mask does not match the BSP cluster and instance counts.')
    return expected, lightmap_checksum


def read_atlas(document, bitmap):
    bitmap_tag, stamp = bound_tag(document, bitmap)
    texture = bitmap_tag.root()
    entries = block(texture, 'bitmaps')
    if len(entries) != 1 or read_value(entries[0], 'format') not in {'dxt5', 'a8r8g8b8'}:
        raise ValueError('The wetness mask must contain one DXT5 or 32-bit RGBA texture.')
    entry = entries[0]
    format_name = read_value(entry, 'format')
    width, height = (read_value(entry, name, 0) for name in ('width', 'height'))
    offset = read_value(entry, 'pixels offset', 0)
    pixels = read_value(texture, 'processed pixel data', b'')
    size = (((width + 3) // 4) * ((height + 3) // 4) * 16 if format_name == 'dxt5'
            else width * height * 4)
    if (width <= 0 or height <= 0 or read_value(entry, 'depth') != 1
            or not 0 <= offset <= len(pixels) - size):
        raise ValueError('The wetness mask has invalid dimensions or pixel data.')
    return width, height, pixels[offset:offset + size], format_name, stamp, bitmap_tag


def read_bound(document, bsp, *, with_airprobes=False, binding=None):
    index, lightmap, row, lightmap_bsp = binding or bound_lighting(document, bsp)
    wetness = reference(document, row, 'wetness bsp reference', '.scenario_wetness_bsp_data')
    if not wetness or not exists(document.tags_root / wetness):
        raise ValueError('The selected BSP has no saved wetness mask. Generate Wetness Data first.')
    wetness_tag, probe_stamp = bound_tag(document, wetness)
    data = wetness_tag.root()
    structure = open_root(document, bsp)
    expected, lightmap_checksum = validate_wetness_geometry(index, structure, lightmap_bsp, data)
    bitmap = reference(document, data, 'wetness pervertrex texture reference', '.bitmap')
    if bitmap:
        width, height, payload, format_name, stamp, bitmap_tag = read_atlas(document, bitmap)
    elif with_airprobes:
        width, height, payload, format_name, stamp, bitmap_tag = 0, 0, b'', '', '', None
    else:
        raise ValueError('The wetness data has no packed vertex texture.')
    from .scenario_resources import _fingerprint
    layout = sha256(repr((lightmap, wetness, bitmap, index, expected, lightmap_checksum, width, height)).encode())
    for name in ('cluster_offset', 'instance_offset'):
        layout.update(_fingerprint(data.field(name)))
    probes = bytes(read_value(entry, 'bytes') & 0xff for entry in block(data, 'wetness in bytes'))
    instance_offsets = tuple((read_value(entry, 'cluster offset'), bool(read_value(entry, 'single probe')))
                             for entry in block(data, 'instance_offset'))
    airprobes = None
    if with_airprobes:
        air = airprobe_exposure(lightmap_bsp, data)
        words = block(data, 'wetness')
        prefix = tuple(read_value(words[i], 'bits') & 0xffffffff for i in range((len(air) + 31) // 32))
        lighting = reference(document, row, 'lightmap bsp data reference', '.scenario_lightmap_bsp_data')
        airprobes = AirprobeLayout(lighting, read_value(data, 'air_probe offset'), air, prefix, len(words))
    mask = Mask(bsp, lightmap, wetness, bitmap, width, height, payload,
                format_name, stamp, layout.hexdigest(), index, expected, lightmap_checksum,
                probe_stamp, probes, instance_offsets, airprobes)
    return mask, structure, lightmap_bsp, data, bitmap_tag


def read(path, root, bsp, *, cluster=None, instance=None, all_clusters=False, include_instances=False):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        mask, structure, lightmap_bsp, data, _ = read_bound(document, bsp)
        if instance is not None:
            return instance_exposure(mask, structure, lightmap_bsp, data, instance)
        if all_clusters:
            return bsp_exposure(mask, structure, lightmap_bsp, data, include_instances=include_instances)
        return mask if cluster is None else cluster_exposure(mask, structure, lightmap_bsp, data, cluster)


def instances(path, root, bsp):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        mask, structure, _, _, _ = read_bound(document, bsp)
        rows = []
        for i, (row, (offset, single)) in enumerate(zip(block(structure, 'instanced geometry instances'),
                                                        mask.instance_offsets)):
            bounds = tuple(tuple(read_value(row, f'bounds {axis}{side}') for axis in 'xyz') for side in range(2))
            center = tuple(row.field('world bounding sphere center').value.to_array())
            if not np.isfinite(center).all():
                raise ValueError('A wetness instance has an invalid bounding center.')
            if not np.isfinite(bounds).all() or any(lo > hi for lo, hi in zip(*bounds)):
                bounds = ()
            rows.append(Instance(i, read_value(row, 'name') or f'Instance {i}', offset if single else None, center, bounds))
        if any(row.probe is not None and not 0 <= row.probe < len(mask.probes) for row in rows):
            raise ValueError('A wetness instance points outside the saved probe table.')
    return mask, tuple(rows)


def apply_samples(pixels, samples):
    if any(type(index) != int or type(exposed) != bool or not 0 <= index < pixels.shape[0] * pixels.shape[1] * 4
           for index, exposed in samples):
        raise ValueError('A painted sample is outside the wetness atlas.')
    red = pixels.reshape(-1, 4)[:, 0]
    for index, exposed in samples:
        pixel, bit = divmod(index, 4)
        current = int(red[pixel])
        red[pixel] = current | (1 << bit) if exposed else current & ~(1 << bit)


def validate_edit(mask, edit):
    if ((mask.bitmap, mask.layout) != (edit.bitmap, edit.layout) or edit.samples and (not mask.bitmap or mask.stamp != edit.stamp)
            or (edit.probes or edit.edits_airprobes) and mask.probe_stamp != edit.probe_stamp
            or edit.edits_airprobes and (mask.airprobes is None or not mask.airprobes.rows
                                       or mask.airprobes.stamp != edit.airprobe_layout)):
        raise ValueError(f'{Path(edit.bsp).stem}: the wetness data changed since painting. Reopen the mask before saving.')


def airprobe_offset(layout, enabled):
    if enabled is None:
        return layout.offset if layout is not None else None
    if type(enabled) != bool or layout is None or not layout.rows:
        raise ValueError('Use Baked Exposure needs a verified baked airprobe range.')
    return 0 if enabled else -1


def desired_probes(mask, changes):
    if not changes:
        return mask.probes
    owners = Counter(offset for offset, single in mask.instance_offsets if single)
    result = bytearray(mask.probes)
    for index, value in changes:
        if (type(index) != int or not 0 <= index < len(result) or owners[index] != 1
                or type(value) != int or not 0 <= value <= 127):
            raise ValueError('A wetness probe edit has an invalid instance binding or exposure.')
        result[index] = value
    return bytes(result)


def probe_targets(mask, edit):
    probes = desired_probes(mask, edit.probes if edit else ())
    words = mask.airprobes.words if mask.airprobes is not None else ()
    if edit is None or not edit.airprobes:
        return probes, words
    if mask.airprobes is None:
        raise ValueError('The selected wetness data has no validated baked airprobe layout.')
    probes, words = bytearray(probes), list(words)
    for index, exposed in edit.airprobes:
        if type(index) != int or not 0 <= index < len(mask.airprobes.rows) or type(exposed) != bool:
            raise ValueError('An airprobe exposure edit has an invalid baked sample or exposure.')
        probes[index] = int(exposed)
        word, bit = divmod(index, 32)
        words[word] = words[word] | (1 << bit) if exposed else words[word] & ~(1 << bit)
    return bytes(probes), tuple(words)


def paint_bitmap(mask, tag, samples):
    root = tag.root()
    bitmap, = block(root, 'bitmaps')
    payload = root.field('processed pixel data')
    if (read_value(bitmap, 'mipmap count') or read_value(bitmap, 'pixels offset')
            or read_value(bitmap, 'high res pixels offset offset') or read_value(bitmap, 'high res pixels size')
            or len(payload.value) != len(mask.payload) or len(block(root, 'hardware textures'))
            or len(block(root, 'interleaved hardware textures'))):
        raise ValueError('Painting requires a generated wetness atlas with one mip level and inline pixel data.')
    pixels = np.ascontiguousarray(mask.pixels())
    apply_samples(pixels, samples)
    # The low red bits are independently writable in an uncompressed atlas.
    bgra = pixels[:, :, [2, 1, 0, 3]].tobytes()
    bitmap.field('format').set('a8r8g8b8')
    bitmap.field('flags').set_flag('compressed', False)
    if read_value(bitmap, 'pixels size'):
        bitmap.field('pixels size').set(len(bgra))
    payload.set(bgra)
    return bgra


def stage(document, edits):
    updates = {}

    def stage_tag(reference, tag, stamp, lighting_checks=()):
        path = (document.tags_root / reference).resolve()
        if path in updates:
            raise ValueError('Multiple wetness drafts use the same tag.')
        if path.parent != document.system_path.parent:
            raise ValueError('Give this scenario its own wetness tags in its scenario folder before editing.')
        updates[path] = Update(path, tag.write_to_bytes(), stamp, lighting_checks)

    for edit in edits:
        lighting_checks = ()
        if edit.edits_airprobes:
            _, lightmap, row, _ = bound_lighting(document, edit.bsp)
            lighting = reference(document, row, 'lightmap bsp data reference', '.scenario_lightmap_bsp_data')
            # Watch physical files even when this edit uses a private staged bake or undo snapshot.
            checks = []
            for name in (lightmap, lighting):
                path = document.tags_root / name
                real = path.resolve()
                checks.append((path, real, disk_revision(real)))
            lighting_checks = tuple(checks)
        mask, _, _, _, tag = read_bound(document, edit.bsp, with_airprobes=edit.edits_airprobes)
        validate_edit(mask, edit)
        if edit.samples:
            paint_bitmap(mask, tag, edit.samples)
            stage_tag(mask.bitmap, tag, mask.stamp)
        if edit.probes or edit.edits_airprobes:
            desired, words = probe_targets(mask, edit)
            data, stamp = bound_tag(document, mask.data)
            if stamp != mask.probe_stamp:
                raise ValueError('The wetness probe tag changed while staging the save.')
            rows = block(data.root(), 'wetness in bytes')
            for index, _ in (*edit.probes, *edit.airprobes):
                rows[index].field('bytes').set(desired[index])
            if edit.airprobes:
                rows = block(data.root(), 'wetness')
                for i, (before, after) in enumerate(zip(mask.airprobes.words, words, strict=True)):
                    if before != after:
                        rows[i].field('bits').set(after if after < (1 << 31) else after - (1 << 32))
            if edit.airprobes_enabled is not None:
                data.root().field('air_probe offset').set(airprobe_offset(mask.airprobes, edit.airprobes_enabled))
            stage_tag(mask.data, data, stamp, lighting_checks)
    return tuple(updates.values())


def verify_lighting(checks):
    for path, real, stamp in checks:
        if path.resolve() != real or disk_revision(real) != stamp:
            raise ValueError(f'{path.name} changed while saving airprobe exposure. Reopen the wetness editor.')
