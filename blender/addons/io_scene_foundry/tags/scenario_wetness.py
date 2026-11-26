"""Resolve a Reach wetness atlas through the saved lightmap's BSP binding."""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PureWindowsPath

import numpy as np

from ..mcc_texture import decode_texture
from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_clusters import block, key, read_value
from .scenario_save_history import current, read_bytes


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


@dataclass(frozen=True)
class Update:
    path: Path
    data: bytes
    stamp: str | None


@dataclass(frozen=True)
class ClusterExposure:
    positions: np.ndarray
    triangles: np.ndarray
    offset: int
    exposed: np.ndarray
    bitmap: str
    stamp: str
    layout: str


@dataclass(frozen=True)
class Instance:
    index: int
    name: str
    probe: int | None
    center: tuple[float, float, float]
    bounds: tuple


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


def mesh_surface(geometry, mesh_index):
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
    if (not len(vertices) or not len(indices) or len(indices) % 3
            or not mesh.field('flags').get_flag('indices are triangle lists')):
        raise ValueError('This surface has no saved triangle mesh for the wetness overlay.')
    positions = np.asarray([vertex.field('position').value.to_array() for vertex in vertices], dtype=np.float32)
    triangles = np.asarray([read_value(index, 'word') & index_mask for index in indices], dtype=np.int64).reshape(-1, 3)
    if not np.isfinite(positions).all() or triangles.max() >= len(positions):
        raise ValueError('The wetness overlay mesh has invalid vertices or indices.')
    return positions, triangles.astype(np.int32)


def exposure_surface(mask, positions, triangles, start, end):
    if start + len(positions) > end:
        raise ValueError('The wetness sample offsets do not match the saved source geometry.')
    exposed = exposure_samples(mask.pixels()[:, :, 0], start, len(positions))
    return ClusterExposure(positions, triangles, start, exposed, mask.bitmap, mask.stamp, mask.layout)


def cluster_exposure(mask, structure, lightmap_bsp, data, cluster_index):
    clusters = block(structure, 'clusters')
    if not 0 <= cluster_index < len(clusters):
        raise ValueError('Select a BSP cluster to show its wetness.')
    mesh_index = read_value(clusters[cluster_index], 'mesh index', -1)
    geometry = source_geometry(structure, lightmap_bsp)
    positions, triangles = mesh_surface(geometry, mesh_index)
    offsets = [read_value(row, 'cluster offset') for row in block(data, 'cluster_offset')]
    start = offsets[cluster_index]
    # Single-probe instance offsets index the separate scalar byte table.
    bounds = offsets[cluster_index+1:] + [offset for offset, single in mask.instance_offsets if not single]
    end = min((offset for offset in bounds if offset >= start), default=mask.width * mask.height * 4)
    return exposure_surface(mask, positions, triangles, start, end)


def instance_mesh(geometry, row):
    positions, triangles = mesh_surface(geometry, read_value(row, 'mesh_index', -1))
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


def instance_exposure(mask, structure, lightmap_bsp, data, index):
    instances = block(structure, 'instanced geometry instances')
    if not 0 <= index < len(instances):
        raise ValueError('Select a BSP instance to show its wetness.')
    start, single = mask.instance_offsets[index]
    if single:
        raise ValueError('This instance uses one probe exposure for the entire mesh.')
    world, triangles = instance_mesh(source_geometry(structure, lightmap_bsp), instances[index])
    bounds = [offset for i, (offset, single) in enumerate(mask.instance_offsets)
              if not single and i != index and (offset > start or offset == start and i > index)]
    bounds.extend(read_value(row, 'cluster offset') for row in block(data, 'cluster_offset')
                  if read_value(row, 'cluster offset') >= start)
    end = min(bounds, default=mask.width * mask.height * 4)
    return exposure_surface(mask, world, triangles, start, end)


def reference(document, row, name, extension):
    ref = document.reference(row, name)
    if ref is None:
        return ''
    path = PureWindowsPath(ref.RelativePathWithExtension)
    if path.is_absolute() or path.drive or '..' in path.parts or path.suffix.casefold() != extension:
        raise ValueError(f'Invalid {name} reference in the saved wetness data.')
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


def read_bound(document, bsp):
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
    wetness = reference(document, row, 'wetness bsp reference', '.scenario_wetness_bsp_data')
    if not wetness or not exists(document.tags_root / wetness):
        raise ValueError('The selected BSP has no saved wetness mask. Generate Wetness Data first.')
    wetness_tag, probe_stamp = bound_tag(document, wetness)
    data = wetness_tag.root()
    structure = open_root(document, bsp)
    expected = read_value(structure, 'import info checksum')
    lightmap_checksum = read_value(lightmap_bsp, 'structure BSP import checksum')
    if (expected is None or lightmap_checksum is None or read_value(data, 'bsp reference index', -1) not in (-1, index)
            or read_value(data, 'structure BSP import checksum') != expected
            or read_value(data, 'lightmap BSP import checksum') != lightmap_checksum):
        raise ValueError('The wetness mask was generated for different BSP or lightmap geometry.')
    if (len(block(data, 'cluster_offset')) != len(block(structure, 'clusters'))
            or len(block(data, 'instance_offset')) != len(block(structure, 'instanced geometry instances'))):
        raise ValueError('The wetness mask does not match the BSP cluster and instance counts.')
    bitmap = reference(document, data, 'wetness pervertrex texture reference', '.bitmap')
    if not bitmap:
        raise ValueError('The wetness data has no packed vertex texture.')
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
    from .scenario_resources import _fingerprint
    layout = sha256(repr((lightmap, wetness, bitmap, index, expected, lightmap_checksum, width, height)).encode())
    for name in ('cluster_offset', 'instance_offset'):
        layout.update(_fingerprint(data.field(name)))
    probes = bytes(read_value(entry, 'bytes') & 0xff for entry in block(data, 'wetness in bytes'))
    instance_offsets = tuple((read_value(entry, 'cluster offset'), bool(read_value(entry, 'single probe')))
                             for entry in block(data, 'instance_offset'))
    mask = Mask(bsp, lightmap, wetness, bitmap, width, height, pixels[offset:offset + size],
                format_name, stamp, layout.hexdigest(), index, expected, lightmap_checksum,
                probe_stamp, probes, instance_offsets)
    return mask, structure, lightmap_bsp, data, bitmap_tag


def read(path, root, bsp, *, cluster=None, instance=None):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        mask, structure, lightmap_bsp, data, _ = read_bound(document, bsp)
        if instance is not None:
            return instance_exposure(mask, structure, lightmap_bsp, data, instance)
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
    if ((mask.bitmap, mask.layout) != (edit.bitmap, edit.layout) or edit.samples and mask.stamp != edit.stamp
            or edit.probes and mask.probe_stamp != edit.probe_stamp):
        raise ValueError(f'{Path(edit.bsp).stem}: the wetness data changed since painting. Reopen the mask before saving.')


def desired_probes(mask, changes):
    if not changes:
        return mask.probes
    offsets = {offset for offset, single in mask.instance_offsets if single}
    result = bytearray(mask.probes)
    for index, value in changes:
        if (type(index) != int or not 0 <= index < len(result) or index not in offsets
                or type(value) != int or not 0 <= value <= 127):
            raise ValueError('A wetness probe edit has an invalid instance binding or exposure.')
        result[index] = value
    return bytes(result)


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

    def stage_tag(reference, tag, stamp):
        path = (document.tags_root / reference).resolve()
        if path in updates:
            raise ValueError('Multiple wetness drafts use the same tag.')
        if path.parent != document.system_path.parent:
            raise ValueError('Give this scenario its own wetness tags in its scenario folder before editing.')
        updates[path] = Update(path, tag.write_to_bytes(), stamp)

    for edit in edits:
        mask, _, _, _, tag = read_bound(document, edit.bsp)
        validate_edit(mask, edit)
        if edit.samples:
            paint_bitmap(mask, tag, edit.samples)
            stage_tag(mask.bitmap, tag, mask.stamp)
        if edit.probes:
            desired = desired_probes(mask, edit.probes)
            data, stamp = bound_tag(document, mask.data)
            if stamp != mask.probe_stamp:
                raise ValueError('The wetness probe tag changed while staging the save.')
            rows = block(data.root(), 'wetness in bytes')
            for index, _ in edit.probes:
                rows[index].field('bytes').set(desired[index])
            stage_tag(mask.data, data, stamp)
    return tuple(updates.values())
