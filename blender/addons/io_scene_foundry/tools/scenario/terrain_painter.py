"""Paint individual Reach terrain blend weights without changing the shader or other channels."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PureWindowsPath
from shutil import copyfile
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Event
from time import monotonic
import json
import os
import struct

import bpy
import numpy as np
from bpy.app.handlers import persistent

from ... import utils
from ...coordinate_system import CoordinateSystem, axis_rotation
from ...tags import terrain_paint_projection, terrain_surfaces
from ...tags.backend import TagDocument, read_only_tags
from ...tags.metadata import enum_index
from ...tags.scenario_volumes import fingerprint


CHANNELS = tuple((key, name, '') for key, name in zip('RGBA', ('Red', 'Green', 'Blue', 'Alpha')))
EDGES = ('LEFT', 'RIGHT', 'TOP', 'BOTTOM')
PAINT_REGIONS = EDGES + terrain_paint_projection.CORNERS
OWNER = 'foundry_terrain_blend_scene'
SURFACE = 'foundry_terrain_surface_session'
BSP_PAINT_MATERIAL = 'foundry_bsp_paint_shader'
UV_TRANSFORMS = {'scale uniform', 'scale x', 'scale y', 'translation x', 'translation y'}


@dataclass(frozen=True)
class BlendMap:
    bitmap: str
    scale: tuple = (1., 1.)
    offset: tuple = (0., 0.)
    address: tuple = (0, 0)
    point_filter: bool = False

    @property
    def fixed_axes(self):
        return tuple(scale == 0. and offset is not None for scale, offset in zip(self.scale, self.offset))


def checked_path(root, relative, *, read_shared=False):
    relative = PureWindowsPath(relative)
    if relative.anchor or not relative.parts or '..' in relative.parts:
        raise ValueError('Choose a tag inside this project.')
    path = root.joinpath(*relative.parts).resolve()
    if not read_shared and not path.is_relative_to(root):
        raise ValueError('The blend map resolves outside this project. Writing requires a project-local copy.')
    return path


def fixed_uv_value(payload):
    from blam_tags import TagFunctionEditor
    if len(payload) >= 32 and payload[0] == 1:
        function = TagFunctionEditor(payload).describe()
        if not (function['master_type'] or function['is_ranged'] or function['colors'] or function['is_exclusion']):
            value = function['clamp'][0]
            if np.isfinite(value):
                return value
    return None


def blending_sampler_defaults(tags, definition, choices):
    """Reach terrain's blending option supplies sampler defaults below instance overrides."""
    if definition is None:
        return 0, False
    path = checked_path(tags, definition.RelativePathWithExtension, read_shared=True)
    if not path.is_file():
        return 0, False
    with TagDocument(path, tags_root=path.parent, game='reach', must_exist=True) as doc:
        for index, category in enumerate(doc.block(doc.tag.root(), 'categories')):
            if doc.value(category, 'category name') == 'blending':
                options = doc.block(category, 'options')
                choice = choices.get(index, 0)
                if not 0 <= choice < len(options):
                    raise ValueError('The terrain shader selects an invalid blending option.')
                option = doc.reference(options[choice], 'option')
                break
        else:
            return 0, False
    if option is None:
        return 0, False
    path = checked_path(tags, option.RelativePathWithExtension, read_shared=True)
    if path.is_file():
        with TagDocument(path, tags_root=path.parent, game='reach', must_exist=True) as doc:
            for parameter in doc.block(doc.tag.root(), 'parameters'):
                if doc.value(parameter, 'parameter name') == 'blend_map':
                    modes = ('wrap', 'clamp', 'mirror', 'black border', 'mirror once', 'mirror once border')
                    return (enum_index(doc.value(parameter, 'default address mode'), modes),
                            doc.value(parameter, 'default filter mode') in ('point', 1))
    return 0, False


def resolve_blend_map(tags, shader, *, surface=False):
    if Path(shader).suffix.lower() != '.shader_terrain':
        raise ValueError('Select a Reach terrain shader.')
    visited = set()
    result = None
    transforms = {}
    address = [None, None]
    filter_mode = None
    definition = None
    choices = {}
    with read_only_tags():
        while shader:
            path = checked_path(tags, shader, read_shared=True)
            if path in visited or path.suffix.lower() not in {'.shader_terrain', '.render_method'}:
                raise ValueError('The terrain shader has an invalid parent reference.')
            visited.add(path)
            with TagDocument(path, tags_root=path.parent, game='reach', must_exist=True) as doc:
                method = doc.tag.root()
                if path.suffix.lower() != '.render_method':
                    method = doc.required_field(method, 'render_method').as_struct()
                if surface:
                    definition = definition or doc.reference(method, 'definition')
                    for index, option in enumerate(doc.block(method, 'options')):
                        choice = doc.value(option, 'short')
                        if choice >= 0:
                            choices.setdefault(index, choice)
                local = {}
                for param in doc.block(method, 'parameters'):
                    if doc.value(param, 'parameter name') == 'blend_map':
                        if surface:
                            for row in doc.block(param, 'animated parameters'):
                                key = doc.value(row, 'type')
                                if key in UV_TRANSFORMS:
                                    function = doc.required_field(row, 'function').as_struct()
                                    payload = bytes(doc.value(function, 'data'))
                                    # Reach writes XY in tag order. Uniform sets both
                                    # components, including an earlier explicit axis.
                                    if key == 'scale uniform':
                                        local['scale x'] = local['scale y'] = payload
                                    else:
                                        local[key] = payload
                            flags = doc.value(param, 'bitmap flags')
                            if filter_mode is None and flags & 1:
                                filter_mode = doc.value(param, 'bitmap filter mode')
                            for axis, name in enumerate(('x', 'y')):
                                if address[axis] is None:
                                    if flags & (4 << axis):
                                        address[axis] = doc.value(param, 'bitmap address mode ' + name)
                                    elif flags & 2:
                                        address[axis] = doc.value(param, 'bitmap address mode')
                        bitmap = doc.reference(param, 'bitmap')
                        if result is None and bitmap and bitmap.Extension == 'bitmap':
                            result = bitmap.RelativePathWithExtension
                            if not surface:
                                return BlendMap(result)
                for key, payload in local.items():
                    transforms.setdefault(key, payload)
                parent = doc.reference(method, 'reference')
                shader = parent.RelativePathWithExtension if parent else None
        default_address, point_filter = 0, False
        if surface and (None in address or filter_mode is None):
            default_address, point_filter = blending_sampler_defaults(tags, definition, choices)
    if result is None:
        raise ValueError('This terrain shader has no blend_map bitmap.')
    values = {key: fixed_uv_value(data) for key, data in transforms.items()}
    scale = (values.get('scale x', 1.), values.get('scale y', 1.))
    offset = (values.get('translation x', 0.), values.get('translation y', 0.))
    mapping = BlendMap(result, scale, offset, tuple(default_address if mode is None else mode for mode in address),
                       point_filter if filter_mode is None else filter_mode == 1)
    if None in scale + offset and not any(mapping.fixed_axes):
        raise ValueError('This blend map uses a changing UV transform. Paint its channel in the Image Editor.')
    return mapping


def blend_bitmap(tags, shader, *, surface=False):
    return resolve_blend_map(tags, shader, surface=surface).bitmap


def source_path(root, bitmap):
    stem = checked_path(root, bitmap)
    paths = [stem.with_suffix(ext) for ext in ('.tif', '.tiff')]
    found = [path for path in paths if path.is_file()]
    if len(found) > 1:
        raise ValueError('Both .tif and .tiff exist for this blend map. Choose one source in the project.')
    path = (found or paths)[0].resolve()
    if not path.is_relative_to(root):
        raise ValueError('The blend-map TIFF resolves outside this project.')
    return path


def read_source(tags, path, bitmap):
    """Return the stored channel values in top-down order, without premultiplying weights."""
    import OpenImageIO as oiio
    if not path.is_file():
        from ...tags.bitmap import BitmapTag
        source = checked_path(tags, bitmap, read_shared=True)
        with read_only_tags(), TagDocument(source, tags_root=source.parent, game='reach', must_exist=True) as doc:
            if len(doc.block(doc.tag.root(), 'bitmaps')) != 1:
                raise ValueError('A single 2D bitmap is required to recover the missing TIFF.')
            data = doc.tag.bitmap_tiff(0)
        width, height, rgba = BitmapTag._uncompressed_rgba_tiff(data)
        return np.frombuffer(rgba, np.uint8).reshape(height, width, 4).copy(), oiio.ImageSpec(width, height, 4, oiio.UINT8), None
    data = path.read_bytes()
    # OIIO presents a flattened composite for Photoshop TIFFs with embedded layers.
    # A save must not silently flatten the layered authoring document.
    if len(data) < 8 or data[:2] not in (b'II', b'MM'):
        raise ValueError('Use a TIFF source for this blend map.')
    byteorder = '<' if data[:2] == b'II' else '>'
    version, offset = struct.unpack_from(byteorder + 'HI', data, 2)
    if version != 42 or offset + 2 > len(data):
        raise ValueError('Use a standard single-image TIFF for this blend map.')
    count, = struct.unpack_from(byteorder + 'H', data, offset)
    end = offset + 2 + 12 * count
    if end > len(data):
        raise ValueError('The blend-map TIFF directory is truncated.')
    entries = struct.iter_unpack(byteorder + 'H10x', memoryview(data)[offset + 2:end])
    if any(tag in (330, 37724) for tag, in entries):
        raise ValueError('Export a flattened TIFF to the project data folder before painting this blend map.')
    stamp = sha256(data).digest()
    del data
    config = oiio.ImageSpec()
    config.attribute('oiio:UnassociatedAlpha', 1)
    reader = oiio.ImageInput.open(str(path), config)
    if reader is None:
        raise ValueError(f'Could not open {path.name} as a TIFF.')
    try:
        spec = oiio.ImageSpec(reader.spec())
        if (spec.depth != 1 or spec.format.basetype not in (oiio.UINT8, oiio.UINT16)
                or tuple(spec.channelnames) not in (('R','G','B'), ('R','G','B','A'))
                or spec.channelformats or spec.get_int_attribute('Orientation', 1) != 1
                or reader.seek_subimage(1, 0) or reader.seek_subimage(0, 1)):
            raise ValueError('Use a single, top-left RGB or RGBA TIFF with 8-bit or 16-bit channels.')
        pixels = reader.read_image(0, 0, 0, spec.nchannels, spec.format)
        if pixels is None:
            raise ValueError(f'Could not read the channels in {path.name}.')
        return pixels, spec, stamp
    finally:
        reader.close()


def projects(root):
    data = utils.get_data_path()
    if not data or not root or Path(utils.get_tags_path()).resolve() != Path(root).resolve():
        raise ValueError('Load the scenario in its matching Reach project.')
    return Path(root).resolve(), Path(data).resolve()


def channel_hash(pixels, channel):
    return sha256(pixels[:, :, channel].tobytes()).hexdigest()


def fixed_region(mapping, size):
    if not any(mapping.fixed_axes):
        return ''
    axes = [terrain_paint_projection.fixed_axis_texels(offset, count, address, mapping.point_filter)
            if fixed else None
            for fixed, offset, address, count in zip(mapping.fixed_axes, mapping.offset, mapping.address, size)]
    return 'UV:' + json.dumps(axes, separators=(',', ':'))


def region_label(region):
    if region in EDGES:
        return region.title() + ' Edge'
    if region in terrain_paint_projection.CORNERS:
        return region.replace('_', ' ').title() + ' Texel'
    labels = []
    for axis, indices in zip(('Column', 'Row'), json.loads(region[3:])):
        if indices is not None:
            numbers = ' & '.join(str(i + 1) for i in indices)
            labels.append(f'{axis}{"s" if len(indices) > 1 else ""} {numbers}')
    return ', '.join(labels)


def texel_slice(indices, size):
    if indices is None:
        return slice(None)
    if len(indices) not in (1, 2) or any(not isinstance(i, int) or not 0 <= i < size for i in indices):
        raise ValueError('The blend-map dimensions changed. Reopen the material’s paint channel.')
    first = indices[0]
    if len(indices) == 1:
        return slice(first, first + 1)
    # Keep a writable NumPy view even when a wrapping sampler spans the last and first texels.
    last = indices[1]
    step = last - first
    if not step:
        raise ValueError('The paint canvas has an invalid texel range.')
    stop = last + (1 if step > 0 else -1)
    return slice(first, None if stop < 0 else stop, step)


def edge_pixels(top_down, edge):
    if edge.startswith('UV:'):
        columns, rows = json.loads(edge[3:])
        return top_down[texel_slice(rows, top_down.shape[0]), texel_slice(columns, top_down.shape[1])]
    if not edge:
        return top_down
    if edge not in PAINT_REGIONS:
        raise ValueError('Choose a valid edge or corner of the blend map.')
    sides = edge.split('_')
    rows = slice(1) if 'TOP' in sides else slice(-1, None) if 'BOTTOM' in sides else slice(None)
    columns = slice(1) if 'LEFT' in sides else slice(-1, None) if 'RIGHT' in sides else slice(None)
    return top_down[rows, columns]


def find_canvas(scene, tags, bitmap, path, channel, edge=''):
    return next((item for item in bpy.data.images if item.get(OWNER) == scene and item.get('terrain_channel') == channel
                 and item.get('terrain_edge', '') == edge and Path(item.get('terrain_source', '')) == path
                 and Path(item.get('terrain_tags', str(tags))) == tags
                 and PureWindowsPath(item.get('terrain_bitmap', '')) == PureWindowsPath(bitmap)), None)


def image_rgba(image):
    width, height = image.size
    rgba = np.empty((height, width, 4), np.float32)
    image.pixels.foreach_get(rgba.ravel())
    return rgba


def painted_weights(top_down, dtype):
    weight = top_down[:, :, :3] @ np.asarray((.2126, .7152, .0722), np.float32)
    if not np.isfinite(weight).all():
        raise ValueError('The painted blend channel contains invalid values.')
    return np.rint(np.clip(weight, 0., 1.) * np.iinfo(dtype).max).astype(dtype)


def update_canvas_edge(parent, rgba, edge, samples):
    edge_pixels(rgba[::-1], edge)[:, :, :3] = (samples.astype(np.float32) / np.iinfo(samples.dtype).max)[:, :, None]
    parent.pixels.foreach_set(rgba.ravel())
    parent.update()


def open_channel(scene, root, shader, channel, *, reload=False, surface=False, mapping=None, edge=''):
    tags, data = projects(root)
    mapping = mapping or resolve_blend_map(tags, shader, surface=surface or edge.startswith('UV:'))
    bitmap = mapping.bitmap
    path = source_path(data, bitmap)
    pixels = None
    if (surface and any(mapping.fixed_axes)) or edge.startswith('UV:'):
        pixels, _, _ = read_source(tags, path, bitmap)
        current_region = fixed_region(mapping, (pixels.shape[1], pixels.shape[0]))
        if edge and edge != current_region:
            raise ValueError('The material now samples different texels. Reopen its paint channel.')
        edge = current_region
    image = find_canvas(scene, tags, bitmap, path, channel, edge)
    if image is not None and not reload:
        if pixels is not None and tuple(image['terrain_source_size']) != (pixels.shape[1], pixels.shape[0]):
            raise ValueError('The source dimensions changed. Reload Channel to use the current TIFF.')
        image['terrain_tags'], image['terrain_shader'] = str(tags), shader
        image.use_fake_user = True
        return image
    if pixels is None:
        pixels, _, _ = read_source(tags, path, bitmap)
    index = 'RGBA'.index(channel)
    original_size = pixels.shape[1], pixels.shape[0]
    source = edge_pixels(pixels, edge)
    height, width, count = source.shape
    if index >= count:
        raise ValueError('This RGB blend map has no alpha channel.')
    samples = source[:, :, index]
    parent = find_canvas(scene, tags, bitmap, path, channel) if edge else None
    from_parent = False
    if parent:
        if tuple(parent.size) != original_size:
            raise ValueError('Reload the full blend channel from this TIFF before opening a portion of it.')
        parent_rgba = image_rgba(parent)
        current = painted_weights(edge_pixels(parent_rgba[::-1], edge), pixels.dtype)
        disk_hash = channel_hash(pixels, index)
        can_rebase = parent['terrain_baseline'] == disk_hash
        if reload and not can_rebase and image:
            # Prove the disk change was confined to this edge before advancing
            # the full canvas's baseline. Other unsaved paint stays in Blender.
            old = image.get('terrain_saved_edge', '')
            if len(old) == 2 * samples.nbytes:
                try:
                    previous = np.frombuffer(bytes.fromhex(old), dtype=pixels.dtype).reshape(samples.shape)
                except ValueError:
                    previous = None
                if previous is not None:
                    disk_samples = samples.copy()
                    samples[:] = previous
                    can_rebase = parent['terrain_baseline'] == channel_hash(pixels, index)
                    samples[:] = disk_samples
        from_parent = not reload and (can_rebase or np.array_equal(current, samples))
        if from_parent:
            samples = current
    weights = samples[::-1].astype(np.float32) / np.iinfo(pixels.dtype).max
    rgba = np.ones((height, width, 4), np.float32)
    rgba[:, :, :3] = weights[:, :, None]
    if image is None:
        suffix = ' · ' + region_label(edge) if edge else ''
        image = bpy.data.images.new(f'{path.stem} · {channel}{suffix}', width, height, alpha=False, float_buffer=True, is_data=True)
    elif tuple(image.size) != (width, height):
        image.scale(width, height)
    image.pixels.foreach_set(rgba.ravel())
    image.update()
    image.use_fake_user = True
    image[OWNER], image['terrain_shader'], image['terrain_bitmap'] = scene, shader, bitmap
    image['terrain_tags'] = str(tags)
    image['terrain_source'], image['terrain_channel'] = str(path), channel
    image['terrain_baseline'] = channel_hash(source, index)
    if edge:
        image['terrain_edge'], image['terrain_source_size'] = edge, original_size
        image.display_aspect = (min(64., height / width), 1.) if width < height else (1., min(64., width / height))
        image['terrain_saved_edge'] = source[:, :, index].tobytes().hex()
        image['terrain_parent_edge'] = sha256(current.tobytes()).hexdigest() if from_parent else image['terrain_baseline']
        if parent and reload:
            if not np.array_equal(current, samples):
                update_canvas_edge(parent, parent_rgba, edge, samples)
            if can_rebase:
                parent['terrain_baseline'] = disk_hash
    return image


def binding(scene, state, image):
    tags, data = projects(image.get('terrain_tags', state.root))
    region = image.get('terrain_edge', '')
    fixed = region.startswith('UV:')
    mapping = resolve_blend_map(tags, image['terrain_shader'], surface=fixed)
    bitmap = mapping.bitmap
    path = source_path(data, bitmap)
    if (image.get(OWNER) != scene or PureWindowsPath(bitmap) != PureWindowsPath(image['terrain_bitmap'])
            or path != Path(image['terrain_source'])):
        raise ValueError('This canvas belongs to a different scene, project or blend-map binding.')
    if fixed and fixed_region(mapping, image['terrain_source_size']) != region:
        raise ValueError('The material now samples different texels. Reopen its paint channel.')
    return tags, path, bitmap


def write_source(path, pixels, spec):
    import OpenImageIO as oiio
    # Reach Tool's TIFF reader silently imports some Deflate images as a black 1x1 bitmap.
    spec.attribute('oiio:UnassociatedAlpha', 1)
    spec.attribute('compression', 'none')
    output = oiio.ImageOutput.create(str(path))
    if output is None or not output.open(str(path), spec):
        raise ValueError(f'Could not prepare the terrain TIFF {path.name}.')
    try:
        if not output.write_image(np.ascontiguousarray(pixels)):
            raise ValueError(f'Could not write the terrain weights to {path.name}.')
    finally:
        closed = output.close()
    if not closed:
        raise ValueError(f'Could not finish the terrain TIFF {path.name}.')


def publish_source(path, pixels, spec, stamp):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix='.tif', delete=False) as handle:
        pending = Path(handle.name)
    try:
        write_source(pending, pixels, spec)
        if stamp is None:
            os.link(pending, path)
        elif sha256(path.read_bytes()).digest() == stamp:
            os.replace(pending, path)
        else:
            raise ValueError('The blend-map TIFF changed during save. Reload Channel to use the current TIFF.')
    finally:
        pending.unlink(missing_ok=True)


@dataclass
class ChannelPaint:
    pixels: np.ndarray
    spec: object
    stamp: bytes | None
    weights: np.ndarray
    channel: int
    edge: str
    digest: str
    changed: bool
    parent: bpy.types.Image | None
    parent_rgba: np.ndarray | None = None
    parent_changed: bool = False
    parent_in_sync: bool = False

    @property
    def revision(self):
        return self.stamp, self.channel, self.edge, self.digest


def prepare_channel(scene, image, tags, path, bitmap):
    pixels, spec, stamp = read_source(tags, path, bitmap)
    index = 'RGBA'.index(image['terrain_channel'])
    edge = image.get('terrain_edge', '')
    source = edge_pixels(pixels, edge)
    height, width, count = source.shape
    full_size = pixels.shape[1], pixels.shape[0]
    if (tuple(image.get('terrain_source_size', full_size)) != full_size or (width, height) != tuple(image.size)
            or index >= count):
        raise ValueError('The source channel changed since painting began. Reload Channel to use the current TIFF.')
    weights = painted_weights(image_rgba(image)[::-1], pixels.dtype)
    new_hash = sha256(weights.tobytes()).hexdigest()
    disk_hash = channel_hash(source, index)
    if disk_hash != image['terrain_baseline'] and not (edge and disk_hash == new_hash):
        raise ValueError('The source channel changed since painting began. Reload Channel to use the current TIFF.')
    parent = find_canvas(scene, tags, bitmap, path, image['terrain_channel']) if edge else None
    paint = ChannelPaint(pixels, spec, stamp, weights, index, edge, new_hash,
                         stamp is None or new_hash != disk_hash, parent)
    if parent:
        if tuple(parent.size) != full_size:
            raise ValueError('The full blend canvas has changed dimensions. Reload the full channel first.')
        paint.parent_rgba = image_rgba(parent)
        parent_strip = edge_pixels(paint.parent_rgba[::-1], edge)
        existing = painted_weights(parent_strip, pixels.dtype)
        paint.parent_changed = not np.array_equal(existing, weights)
        if paint.parent_changed and sha256(existing.tobytes()).hexdigest() != image['terrain_parent_edge']:
            raise ValueError('These texels were edited on the full blend canvas. Reload this canvas before saving.')
        paint.parent_in_sync = parent['terrain_baseline'] == channel_hash(pixels, index)
    source[:, :, index] = weights
    return paint


def accept_channel(image, paint):
    image['terrain_baseline'] = paint.digest
    if paint.parent_changed:
        update_canvas_edge(paint.parent, paint.parent_rgba, paint.edge, paint.weights)
    if paint.parent_in_sync:
        paint.parent['terrain_baseline'] = channel_hash(paint.pixels, paint.channel)
    if paint.edge:
        image['terrain_parent_edge'] = paint.digest
        image['terrain_saved_edge'] = paint.weights.tobytes().hex()


def save_channel(scene, state, image):
    tags, path, bitmap = binding(scene, state, image)
    paint = prepare_channel(scene, image, tags, path, bitmap)
    if paint.changed:
        publish_source(path, paint.pixels, paint.spec, paint.stamp)
    accept_channel(image, paint)
    return path


def compile_bitmap(project, tags, bitmap, source, cancelled):
    """Compile in isolation. Only the main thread can publish after rechecking the binding."""
    import OpenImageIO as oiio
    from ...bitmap_usage import bitmap_import_command
    from ...tags.bitmap import BitmapTag
    from .seam_build import run_logged_tool

    target = checked_path(tags, bitmap)
    original = target.read_bytes()
    tool = project / 'tool.exe'
    if not tool.is_file():
        raise FileNotFoundError('Reach Tool is required to reimport the blend map.')
    if not source.is_file():
        raise ValueError('Save the blend map TIFF before reimporting it.')
    pixels, _, source_hash = read_source(tags, source, bitmap)
    if source_hash is None:
        raise ValueError('The blend map TIFF was removed before reimport.')
    height, width, channels = pixels.shape
    with TemporaryDirectory(prefix='foundry_terrain_') as directory:
        working = Path(directory)
        copyfile(project / 'project.root', working / 'project.root')
        candidate = working / 'tags' / bitmap
        candidate.parent.mkdir(parents=True)
        candidate.write_bytes(original)
        with TagDocument(candidate, tags_root=working / 'tags', game='reach', must_exist=True) as doc:
            root = doc.tag.root()
            max_size = doc.value(root, 'max resolution')
            # Tool sometimes exits successfully without updating an existing tag.
            doc.block(root, 'bitmaps').clear()
            doc.required_field(root, 'source data').set(b'')
            doc.tag.write_atomic(candidate)
        plate = (working / 'data' / bitmap).with_suffix('.tif')
        plate.parent.mkdir(parents=True)
        # Tool consumes 8-bit weights. Normalise only its private input so existing
        # 16-bit, LZW and Deflate authoring sources retain their original precision.
        if pixels.dtype == np.uint16:
            pixels = np.rint(pixels.astype(np.float32) / 257.).astype(np.uint8)
        write_source(plate, pixels, oiio.ImageSpec(width, height, channels, oiio.UINT8))
        run_logged_tool([str(tool), *bitmap_import_command(bitmap, 'reach')], working, 'terrain.log', cancelled)
        with read_only_tags(), TagDocument(candidate, tags_root=working / 'tags', game='reach', must_exist=True) as doc:
            root = doc.tag.root()
            if len(doc.block(root, 'bitmaps')) != 1 or plate.read_bytes() not in doc.value(root, 'source data'):
                raise ValueError('Reach Tool did not import the saved terrain weights. Check the build log.')
            while max_size > 0 and max(width, height) > max_size:
                width, height = max(1, width // 2), max(1, height // 2)
            actual_width, actual_height, _ = BitmapTag._uncompressed_rgba_tiff(doc.tag.bitmap_tiff(0))
            if (actual_width, actual_height) != (width, height):
                raise ValueError(f'Reach Tool produced a {actual_width} × {actual_height} bitmap. Expected {width} × {height}.')
        return candidate.read_bytes(), sha256(original).digest(), source_hash


def publish_bitmap(target, source, result):
    compiled, tag_hash, source_hash = result
    with NamedTemporaryFile(dir=target.parent, suffix='.tmp', delete=False) as handle:
        pending = Path(handle.name)
    try:
        pending.write_bytes(compiled)
        if sha256(target.read_bytes()).digest() != tag_hash or sha256(source.read_bytes()).digest() != source_hash:
            raise ValueError('The bitmap or its source changed during compilation. Reimport the current TIFF again.')
        os.replace(pending, target)
    finally:
        pending.unlink(missing_ok=True)


def compile_channel(project, tags, bitmap, source, cancelled, *, pixels, spec):
    if pixels is None:
        return compile_bitmap(project, tags, bitmap, source, cancelled), None
    with TemporaryDirectory(prefix='foundry_terrain_source_') as directory:
        pending = Path(directory) / source.name
        write_source(pending, pixels, spec)
        result = compile_bitmap(project, tags, bitmap, pending, cancelled)
        return result, pending.read_bytes()


def publish_channel(target, source, result, target_revision, source_stamp):
    from ...tags.scenario_resources import _commit_files
    from ...tags.scenario_save_history import disk_revision

    (compiled, bitmap_stamp, imported_stamp), tiff = result
    if bitmap_stamp.hex() != target_revision or imported_stamp != (source_stamp if tiff is None else sha256(tiff).digest()):
        raise ValueError('The terrain inputs changed before compilation. Save and apply the channel again.')
    expected = {target: target_revision, source: source_stamp.hex() if source_stamp is not None else None}
    files = [(target, compiled)]
    if tiff is not None:
        files.insert(0, (source, tiff))

    def verify():
        for path, stamp in expected.items():
            if disk_revision(path) != stamp:
                raise ValueError(f'{path.name} changed during compilation. Save and apply the channel again.')

    _commit_files(files, expected=expected, verify=verify)


def active_shader(context):
    ob = context.active_object
    if ob and ob.get(BSP_PAINT_MATERIAL):
        return ob[BSP_PAINT_MATERIAL]
    material = ob.active_material if ob and ob.type == 'MESH' else None
    return material.nwo.shader_path if material else ''


def saved_material(state, shader):
    from . import clusters
    geometry = clusters._geometry
    bsp = clusters.selected_bsp(state)
    if (not bsp or not geometry or Path(geometry.path) != Path(bsp.path)
            or shader != state.terrain_material or shader not in geometry.terrain_materials):
        raise ValueError('Choose a terrain material from the current BSP.')
    return geometry


def remove_paint_mesh(scene, ob, mesh, material):
    if ob is not None:
        if any(other != scene for other in ob.users_scene):
            if scene.collection.objects.get(ob.name) == ob:
                scene.collection.objects.unlink(ob)
        else:
            bpy.data.objects.remove(ob, do_unlink=True)
    if mesh is not None and not mesh.users:
        bpy.data.meshes.remove(mesh)
    if material is not None and not material.users:
        bpy.data.materials.remove(material)


def paint_saved_surface(context, state, geometry, shader, image, mapping):
    session = context.scene.get(SURFACE)
    if session is not None:
        if (session.get('bsp_path') != str(Path(state.root) / geometry.path)
                or session.get('bsp_stamp') != geometry.stamp or session.get('bsp_shader') != shader):
            raise ValueError('Finish painting the current surface before opening another BSP material.')
        paint_surface(context, image, mapping)
        return
    if context.mode != 'OBJECT' or not context.area or context.area.type != 'VIEW_3D':
        raise ValueError('Start painting in Object Mode in a 3D Viewport.')
    positions, uvs, faces = terrain_surfaces.read_surface(state.root, geometry.path, shader, geometry.stamp)
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    rotation = np.asarray(axis_rotation(cs.from_halo_rotation).to_3x3(), dtype=np.float32)
    positions = positions @ rotation.T * cs.distance(1., world_units=True)
    face_uvs = uvs[faces.ravel()]
    enabled = None
    edges = ()
    if any(mapping.address):
        mapped = map_uvs(face_uvs, mapping).reshape(-1, 3, 2)
        if terrain_paint_projection.requires_projection(mapped, mapping.address):
            positions, face_uvs, enabled, edges = terrain_paint_projection.addressed_triangles(
                positions[faces], mapped, np.ones(len(faces), bool), mapping.address, image.size, mapping.point_filter)
            positions = positions.reshape(-1, 3)
            faces = np.arange(len(positions), dtype=np.int32).reshape(-1, 3)
    start_proxy(context, image, shader, mapping, positions, faces, face_uvs, enabled, edges)
    session = context.scene[SURFACE]
    session['bsp_path'] = str(Path(state.root) / geometry.path)
    session['bsp_source'] = state.source
    session['bsp_stamp'], session['bsp_shader'] = geometry.stamp, shader


def start_proxy(context, image, shader, mapping, positions, faces, face_uvs, enabled, edges, original=None):
    previous = context.view_layer.objects.active
    source_selected = original.select_get() if original else False
    source_hidden = original.hide_get() if original else False
    name = f'{Path(shader).stem} · Paint Surface'
    mesh = bpy.data.meshes.new(name)
    ob = material = None
    try:
        mesh.vertices.add(len(positions))
        mesh.vertices.foreach_set('co', positions.ravel())
        mesh.loops.add(faces.size)
        mesh.loops.foreach_set('vertex_index', faces.ravel())
        mesh.polygons.add(len(faces))
        mesh.polygons.foreach_set('loop_start', np.arange(0, faces.size, 3, dtype=np.int32))
        mesh.update(calc_edges=True)
        uv = mesh.uv_layers.new(name='UVMap0')
        uv.uv.foreach_set('vector', np.ascontiguousarray(face_uvs, dtype=np.float32).ravel())
        material = bpy.data.materials.new(name)
        mesh.materials.append(material)
        ob = bpy.data.objects.new(name, mesh)
        ob[BSP_PAINT_MATERIAL] = shader
        ob.nwo.export_this = False
        ob.hide_render = True
        context.scene.collection.objects.link(ob)
        if context.space_data.local_view:
            ob.local_view_set(context.space_data, True)
        if original:
            ob.matrix_world = original.matrix_world
            original.hide_set(True)
        ob.select_set(True)
        context.view_layer.objects.active = ob
        paint_surface(context, image, mapping, prepared=enabled)
    except Exception:
        remove_paint_mesh(context.scene, ob, mesh, material)
        if original:
            original.hide_set(source_hidden)
            original.select_set(source_selected)
        context.view_layer.objects.active = previous
        raise
    session = context.scene[SURFACE]
    session['temporary'] = True
    if edges:
        session['clamped_edges'] = ' '.join(edges)
        session['all_clamped'] = not enabled.any()
    if previous:
        session['previous_object'] = previous
    if original:
        session['source_object'], session['source_selected'] = original, source_selected
        session['source_layer'], session['source_hidden'] = context.view_layer.name, source_hidden


def face_flags(mesh, field):
    values = np.empty(len(mesh.polygons), dtype=np.bool_)
    mesh.polygons.foreach_get(field, values)
    return values


def restore_surface(context):
    scene = context.scene
    session = scene.get(SURFACE)
    if session is None:
        return
    mesh = session.get('mesh')
    if mesh and mesh.is_editmode:
        raise ValueError('Leave Mesh Edit Mode to finish terrain painting.')
    owner = session.get('object')
    if owner and owner.mode == 'TEXTURE_PAINT' and owner != context.object:
        raise ValueError(f'Select {owner.name} to finish its terrain painting session.')
    if (context.object and context.object == session.get('object')
            and context.object.mode == 'TEXTURE_PAINT'):
        if bpy.ops.object.mode_set('EXEC_DEFAULT', False, mode='OBJECT') != {'FINISHED'}:
            raise ValueError('Could not leave Texture Paint mode.')
    paint = scene.tool_settings.image_paint
    paint.canvas, paint.mode = session.get('canvas'), session['mode']
    paint.use_occlude = session['occlude']
    temporary_mesh = session.get('temporary') or session.get('bsp_shader')
    if mesh and not temporary_mesh:
        temporary = mesh.uv_layers.get(session.get('paint_uv', ''))
        if temporary:
            mesh.uv_layers.remove(temporary)
        mesh.use_paint_mask = session['face_mask']
        mesh.use_paint_mask_vertex = session['vertex_mask']
        if len(mesh.polygons) == session['faces']:
            packed = np.frombuffer(bytes.fromhex(session['selection']), np.uint8)
            selected = np.unpackbits(packed, count=len(mesh.polygons)).astype(np.bool_)
            mesh.polygons.foreach_set('select', selected)
        uv = mesh.uv_layers.get(session['uv'])
        if uv:
            mesh.uv_layers.active = uv
        render_uv = mesh.uv_layers.get(session['render_uv'])
        if render_uv:
            render_uv.active_render = True
        mesh.update()
    if temporary_mesh:
        was_active = context.view_layer.objects.active == owner
        previous = session.get('previous_object')
        original = session.get('source_object')
        selected = session.get('source_selected', False)
        source_layer = scene.view_layers.get(session.get('source_layer', '')) or context.view_layer
        hidden = session.get('source_hidden', False)
        material = session.get('material')
        del scene[SURFACE]
        remove_paint_mesh(scene, owner, mesh, material)
        if original and source_layer.objects.get(original.name) == original:
            original.hide_set(hidden, view_layer=source_layer)
            original.select_set(selected, view_layer=source_layer)
        if was_active and previous and context.view_layer.objects.get(previous.name) == previous:
            context.view_layer.objects.active = previous
    else:
        del scene[SURFACE]


def map_uvs(coordinates, mapping):
    sx, sy = mapping.scale
    tx, ty = mapping.offset
    # Reach applies its transform in top-down texture coordinates.
    coordinates = coordinates * np.asarray((sx, sy), dtype=np.float32)
    coordinates += (tx, 1. - sy - ty)
    if not np.isfinite(coordinates).all():
        raise ValueError('The selected terrain faces have invalid blend UVs.')
    return coordinates


def addressed_object(context, ob, image, mapping):
    evaluated = ob.evaluated_get(context.evaluated_depsgraph_get())
    mesh = evaluated.data
    uv = mesh.uv_layers.get('UVMap0') or next((layer for layer in mesh.uv_layers if layer.active_render), None)
    if uv is None:
        raise ValueError('The evaluated terrain mesh has no primary UV layer.')
    coords = np.empty((len(mesh.loops), 2), np.float32)
    uv.uv.foreach_get('vector', coords.ravel())
    coords = map_uvs(coords, mapping)
    indices = np.empty(len(mesh.polygons), np.int32)
    mesh.polygons.foreach_get('material_index', indices)
    slots = [i for i, slot in enumerate(evaluated.material_slots)
             if slot.material and slot.material.original == ob.active_material]
    visible = ~face_flags(mesh, 'hide')
    chosen = np.isin(indices, slots) & visible
    if not chosen.any():
        raise ValueError('No evaluated terrain faces use this material.')
    counts = np.empty(len(mesh.polygons), np.int32)
    mesh.polygons.foreach_get('loop_total', counts)
    starts = np.cumsum(counts[chosen]) - counts[chosen]
    if not terrain_paint_projection.requires_projection(coords[np.repeat(chosen, counts)], mapping.address, starts):
        return False
    mesh.calc_loop_triangles()
    triangles = mesh.loop_triangles
    parents = np.empty(len(triangles), np.int32)
    triangles.foreach_get('polygon_index', parents)
    vertex_indices = np.empty((len(triangles), 3), np.int32)
    loop_indices = np.empty_like(vertex_indices)
    triangles.foreach_get('vertices', vertex_indices.ravel())
    triangles.foreach_get('loops', loop_indices.ravel())
    points = np.empty((len(mesh.vertices), 3), np.float32)
    mesh.vertices.foreach_get('co', points.ravel())
    keep = visible[parents]
    positions, uvs, enabled, edges = terrain_paint_projection.addressed_triangles(
        points[vertex_indices[keep]], coords[loop_indices[keep]], chosen[parents[keep]],
        mapping.address, image.size, mapping.point_filter)
    positions = positions.reshape(-1, 3)
    faces = np.arange(len(positions), dtype=np.int32).reshape(-1, 3)
    start_proxy(context, image, active_shader(context), mapping, positions, faces, uvs, enabled, edges, ob)
    return True


def paint_surface(context, image, mapping, *, prepared=None):
    scene, ob = context.scene, context.active_object
    paint = scene.tool_settings.image_paint
    session = scene.get(SURFACE)
    if session is not None:
        if (ob is None or ob != session.get('object') or ob.mode != 'TEXTURE_PAINT'
                or ob.active_material != session.get('material') or ob.data != session.get('mesh')):
            raise ValueError('Finish the previous terrain painting session before choosing another surface.')
        layer = ob.data.uv_layers.active
        if (session.get('bitmap', image['terrain_bitmap']) != mapping.bitmap
                or tuple(session.get('mapping', (1., 1., 0., 0.))) != mapping.scale + mapping.offset
                or tuple(session.get('address', (0, 0))) != mapping.address
                or session.get('point_filter', False) != mapping.point_filter
                or not layer or not layer.active_render or layer.name != session.get('surface_uv', layer.name)):
            raise ValueError('The blend mapping changed. Finish surface painting and reopen the channel.')
        paint.canvas = image
        return
    if ob.mode != 'OBJECT' or not context.area or context.area.type != 'VIEW_3D':
        raise ValueError('Start surface painting in Object Mode in the 3D Viewport.')
    mesh = ob.data
    if not ob.is_editable or not mesh.is_editable:
        raise ValueError('Make the selected terrain mesh editable before painting on its surface.')
    for other in bpy.data.scenes:
        painting = other.get(SURFACE)
        if other != scene and painting is not None and painting.get('mesh') == mesh:
            raise ValueError(f'Finish painting this mesh in {other.name} before starting here.')
    uv = mesh.uv_layers.get('UVMap0') or next((layer for layer in mesh.uv_layers if layer.active_render), None)
    if not uv or not mesh.uv_layers.active:
        raise ValueError('The selected terrain mesh needs texture UVs.')
    indices = np.empty(len(mesh.polygons), np.int32)
    mesh.polygons.foreach_get('material_index', indices)
    slots = [i for i, slot in enumerate(ob.material_slots) if slot.material == ob.active_material]
    selected = np.isin(indices, slots) & ~face_flags(mesh, 'hide')
    if not np.any(selected):
        raise ValueError('No visible faces use the selected terrain material.')

    if prepared is not None:
        selected = prepared
    elif any(mapping.address) and not ob.get(BSP_PAINT_MATERIAL) and addressed_object(context, ob, image, mapping):
        return
    transformed = prepared is None and (mapping.scale != (1., 1.) or mapping.offset != (0., 0.))
    if transformed:
        source_uvs = np.empty((len(mesh.loops), 2), np.float32)
        uv.uv.foreach_get('vector', source_uvs.ravel())
        coordinates = map_uvs(source_uvs, mapping)
    prior = dict(object=ob, mesh=mesh, material=ob.active_material, faces=len(mesh.polygons),
                 bitmap=mapping.bitmap, mapping=mapping.scale + mapping.offset, address=mapping.address,
                 point_filter=mapping.point_filter,
                 tags_root=image['terrain_tags'],
                 selection=np.packbits(face_flags(mesh, 'select')).tobytes().hex(),
                 face_mask=mesh.use_paint_mask, vertex_mask=mesh.use_paint_mask_vertex,
                 uv=mesh.uv_layers.active.name,
                 render_uv=next((u.name for u in mesh.uv_layers if u.active_render), ''),
                 mode=paint.mode, occlude=paint.use_occlude)
    if paint.canvas:
        prior['canvas'] = paint.canvas
    scene[SURFACE] = prior
    try:
        if transformed:
            try:
                uv = mesh.uv_layers.new(name='Foundry Blend UV', do_init=False)
            except RuntimeError as exc:
                raise ValueError('Could not add the temporary blend UV layer. Paint this channel in the Image Editor.') from exc
            if uv is None:
                raise ValueError('Surface painting needs a free UV layer for this transform. Paint the channel in the Image Editor.')
            scene[SURFACE]['paint_uv'] = uv.name
            uv.uv.foreach_set('vector', coordinates.ravel())
        scene[SURFACE]['surface_uv'] = uv.name
        mesh.uv_layers.active = uv
        uv.active_render = True
        mesh.use_paint_mask = True
        mesh.polygons.foreach_set('select', selected)
        mesh.update()
        paint.mode, paint.canvas, paint.use_occlude = 'IMAGE', image, True
        if bpy.ops.object.mode_set('EXEC_DEFAULT', False, mode='TEXTURE_PAINT') != {'FINISHED'}:
            raise ValueError('Could not enter Texture Paint mode on the selected mesh.')
    except Exception:
        restore_surface(context)
        raise


class NWO_OT_FinishTerrainSurface(bpy.types.Operator):
    bl_idname = 'nwo.finish_terrain_surface'
    bl_label = 'Finish Surface Painting'
    bl_description = 'Return to object editing and restore the mesh selection, UVs and paint settings'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.scene and SURFACE in context.scene

    def execute(self, context):
        try:
            restore_surface(context)
        except (ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_TerrainBlendChannel(bpy.types.Operator):
    bl_idname = 'nwo.terrain_blend_channel'
    bl_label = 'Paint Blend Channel'
    bl_description = 'Paint white to add weight to this terrain channel or black to remove it'
    bl_options = {'UNDO'}
    channel: bpy.props.EnumProperty(items=CHANNELS)
    edge: bpy.props.EnumProperty(items=(('FULL', 'Full Image', ''), *((key, region_label(key), '') for key in PAINT_REGIONS)),
                                 options={'HIDDEN', 'SKIP_SAVE'})
    surface: bpy.props.BoolProperty(options={'SKIP_SAVE'})
    bsp_shader: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        state = context.window_manager.nwo_cluster_browser
        return (active_shader(context).lower().endswith('.shader_terrain')
                or bool(state.scene == context.scene and state.terrain_material))

    def execute(self, context):
        from . import clusters
        state = clusters.browser(context)
        if state is None:
            return {'CANCELLED'}
        try:
            session = context.scene.get(SURFACE)
            if (self.surface and session is not None and session.get('tags_root')
                    and Path(session['tags_root']) != Path(state.root).resolve()):
                raise ValueError('Finish the previous project’s surface before painting here.')
            if (self.surface and session is not None and session.get('bsp_source')
                    and Path(session['bsp_source']) != Path(state.source)):
                raise ValueError('Finish the previous scenario’s paint surface before painting here.')
            shader = active_shader(context)
            geometry = None
            if self.bsp_shader or (session is None and (state.terrain_use_bsp or not shader.lower().endswith('.shader_terrain'))):
                shader = self.bsp_shader or state.terrain_material
                geometry = saved_material(state, shader)
            edge = '' if self.edge == 'FULL' else self.edge
            if edge and (self.surface or not session or edge not in session.get('clamped_edges', '').split()):
                raise ValueError('Choose an edge or corner sampled by this terrain paint surface.')
            mapping = resolve_blend_map(Path(state.root).resolve(), shader, surface=True) if self.surface or edge else None
            fixed = self.surface and any(mapping.fixed_axes)
            if fixed and session is not None:
                raise ValueError('Finish the active surface before opening the fixed UV paint canvas.')
            if geometry is not None and (fixed or not self.surface) and fingerprint(Path(state.root) / geometry.path) != geometry.stamp:
                raise ValueError('The saved BSP changed. Reload Cluster Data before painting.')
            if edge and (session.get('bitmap') != mapping.bitmap or tuple(session['address']) != mapping.address
                         or tuple(session['mapping']) != mapping.scale + mapping.offset
                         or session.get('point_filter', False) != mapping.point_filter):
                raise ValueError('The terrain sampler changed. Finish surface painting and reopen its channel.')
            image = open_channel(context.scene, state.root, shader, self.channel, surface=self.surface, mapping=mapping, edge=edge)
            if self.surface and not fixed:
                if geometry is not None:
                    paint_saved_surface(context, state, geometry, shader, image, mapping)
                else:
                    paint_surface(context, image, mapping)
            elif not bpy.app.background:
                area = next((a for w in context.window_manager.windows if w.scene == context.scene for a in w.screen.areas
                             if a.type == 'IMAGE_EDITOR' and a.spaces.active.image == image), None)
                if area is None:
                    windows = set(context.window_manager.windows)
                    if bpy.ops.screen.area_dupli('INVOKE_DEFAULT') != {'FINISHED'}:
                        raise ValueError('Could not open the blend channel.')
                    window = next((w for w in context.window_manager.windows if w not in windows), None)
                    if window is None:
                        raise ValueError('Could not open the blend channel window.')
                    area = window.screen.areas[0]
                    area.type = 'IMAGE_EDITOR'
                area.spaces.active.mode = 'PAINT'
                area.spaces.active.image = image
            if fixed:
                self.report({'INFO'}, f'Fixed terrain UV. Paint {region_label(image["terrain_edge"])} in the Image Editor.')
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_SaveTerrainBlendChannel(bpy.types.Operator):
    bl_idname = 'nwo.save_terrain_blend_channel'
    bl_label = 'Save Blend Map TIFF'
    bl_description = 'Write this channel to the source blend map in the project data folder'
    image_name: bpy.props.StringProperty(options={'SKIP_SAVE'})

    def execute(self, context):
        image = bpy.data.images.get(self.image_name)
        if image is None or image.get(OWNER) != context.scene:
            return {'CANCELLED'}
        try:
            path = save_channel(context.scene, context.window_manager.nwo_cluster_browser, image)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        root = Path(image.get('terrain_tags') or context.window_manager.nwo_cluster_browser.root)
        target = checked_path(root, image['terrain_bitmap'], read_shared=True)
        next_step = ('Reimport the bitmap to update the game.' if target.is_relative_to(root)
                     else 'Reimport requires a project-local copy of the shared bitmap.')
        self.report({'INFO'}, f'Saved {path.name}. {next_step}')
        return {'FINISHED'}


def live_binding(context, tags, state):
    from .. import game_view
    from .navigation_rebuild import matching_view
    view = game_view._live
    if not (view and state.scene == context.scene and state.source and view.scene == context.scene
            and game_view.sapien_session(view.session)):
        return None
    with context.temp_override(window=view.window):
        if matching_view(context, tags / state.source, tags) is view:
            return view.session, view.map, view.connections
    return None


def refresh_bitmap(binding, bitmap):
    return refresh_bitmaps(binding, (bitmap,))


def refresh_bitmaps(binding, bitmaps):
    from ...game.reach_model import quote
    from ...game.scenario_sync_state import model_context
    session, expected_map, generation = binding
    literals = tuple(quote(Path(bitmap).as_posix()).replace('/', '\\') for bitmap in bitmaps)

    def reload(client, deadline):
        results = []
        for literal in literals:
            if session.info().connections != generation or model_context(session) != expected_map:
                raise ValueError('The Sapien map changed before the bitmap refresh.')
            results.append(client.request(f'(tag_reload_force {literal})', deadline - monotonic()))
        return tuple(results)

    return session._submit_operation(reload, timeout=8.)


def restoring_bitmaps(scene, tags, reads):
    from ...tags.scenario_save_history import disk_revision, revision

    bitmaps = {path for path, payload in reads.items() if payload is not None
               and path.suffix.casefold() == '.bitmap' and path.is_relative_to(tags)}
    if not bitmaps:
        return ()
    candidates = {tags / Path(image['terrain_bitmap']) for image in bpy.data.images
                      if image.get(OWNER) == scene and image.get('terrain_bitmap')
                      and image.get('terrain_tags') == str(tags)}
    if data_path := utils.get_data_path():
        data = Path(data_path).resolve()
        candidates.update(tags / path.relative_to(data).with_suffix('.bitmap') for path in reads
                          if path.suffix.casefold() in {'.tif', '.tiff'} and path.is_relative_to(data))
    return tuple(str(path.relative_to(tags)) for path in sorted(bitmaps & candidates)
                 if disk_revision(path) != revision(reads[path]))


def refresh_restored(wm, view, bitmaps, message):
    try:
        future = refresh_bitmaps((view.session, view.map, view.connections), bitmaps)
    except (OSError, RuntimeError, ValueError) as exc:
        return message + f'. Terrain refresh unconfirmed. {exc}'
    status = message + '. Refreshing terrain in Sapien…'

    def finish():
        try:
            if wm.nwo_scenario_save_status != status:
                return None
            if not future.done():
                return .15
            future.result()
            wm.nwo_scenario_save_status = message + '. Sapien acknowledged the terrain refresh.'
        except ReferenceError:
            pass
        except (OSError, RuntimeError, ValueError) as exc:
            wm.nwo_scenario_save_status = message + f'. Terrain refresh unconfirmed. {exc}'
        return None

    bpy.app.timers.register(finish, first_interval=.15)
    return status


def bound_scenario(scene, tags, state):
    if state.scene == scene and state.source:
        path = (tags / state.source).resolve()
        if path.is_relative_to(tags) and path.suffix.casefold() == '.scenario' and path.is_file():
            return path


class _TerrainBitmapBuild:
    save_paint = False

    def execute(self, context):
        from ... import scenario_build_logs
        from ...tags.scenario_save_history import disk_revision
        from . import save_history

        self.scene = context.scene
        self.pool = self.timer = None
        image = bpy.data.images.get(self.image_name)
        if image is None or image.get(OWNER) != self.scene:
            return {'CANCELLED'}
        try:
            state = context.window_manager.nwo_cluster_browser
            self.paths = binding(self.scene, state, image)
            tags, source, bitmap = self.paths
            self.target = checked_path(tags, bitmap)
            compiler, options = compile_bitmap, {}
            if self.save_paint:
                self.scenario = bound_scenario(self.scene, tags, state)
                if self.scenario and save_history.restore_pending(self.scene, self.scenario):
                    raise ValueError('Use Save Scenario Tag to publish the restored Blender state before applying terrain paint.')
                self.target_revision = disk_revision(self.target)
                paint = prepare_channel(self.scene, image, tags, source, bitmap)
                self.channel_revision = paint.revision
                compiler = compile_channel
                options = dict(pixels=paint.pixels if paint.changed else None, spec=paint.spec)
            elif not source.is_file():
                raise ValueError('Save the blend map TIFF before reimporting it.')
            project = Path(utils.get_project_path()).resolve()
            self.live = live_binding(context, tags, state)
            self.refresh = None
            self.cancelled = Event()
            self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Foundry terrain reimport')
            self.build = scenario_build_logs.submit(self.pool, 'Terrain Bitmap', self.target, tags,
                                                    self.cancelled, compiler, project, tags, bitmap,
                                                    source, self.cancelled, **options)
            if bpy.app.background:
                try:
                    return self.finish_build(context)
                finally:
                    self.cancel(context)
            self.timer = context.window_manager.event_timer_add(.15, window=context.window)
            context.window_manager.modal_handler_add(self)
            return {'RUNNING_MODAL'}
        except (OSError, RuntimeError, ValueError) as exc:
            self.cancel(context)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def finish_build(self, context):
        from . import save_history

        result = self.build.result()
        state = context.window_manager.nwo_cluster_browser
        image = bpy.data.images.get(self.image_name)
        if (context.scene != self.scene or not image or image.get(OWNER) != self.scene
                or binding(self.scene, state, image) != self.paths):
            raise ValueError('The terrain painting target changed during compilation.')
        tags, source, bitmap = self.paths
        if checked_path(tags, bitmap) != self.target:
            raise ValueError('The terrain bitmap moved during compilation.')
        if self.save_paint:
            if bound_scenario(self.scene, tags, state) != self.scenario:
                raise ValueError('The scenario changed during terrain compilation.')
            paint = prepare_channel(self.scene, image, tags, source, bitmap)
            if paint.revision != self.channel_revision:
                raise ValueError('The canvas or TIFF changed during compilation. Save and apply the channel again.')
            history = (save_history.record_asset_save(self.scene, self.scenario, editor_open=True)
                       if self.scenario else nullcontext())
            with history:
                publish_channel(self.target, source, result, self.target_revision, paint.stamp)
                accept_channel(image, paint)
        else:
            publish_bitmap(self.target, source, result)
        self.build = None
        self.saved_message = (f'Saved and reimported {Path(bitmap).name}.' if self.save_paint
                              else f'Reimported {Path(bitmap).name}.')
        if self.live:
            try:
                if self.live != live_binding(context, tags, state):
                    raise ValueError('the Live View session changed')
                self.refresh = refresh_bitmap(self.live, bitmap)
                if not bpy.app.background:
                    return {'RUNNING_MODAL'}
                self.refresh.result(timeout=9.)
            except (OSError, RuntimeError, ValueError) as exc:
                self.report({'WARNING'}, f'{self.saved_message} Sapien refresh unconfirmed. {exc}')
                return {'FINISHED'}
        self.report({'INFO'}, self.saved_message)
        return {'FINISHED'}

    def modal(self, context, event):
        if self.build is not None and (context.scene != self.scene or (event.type == 'ESC' and event.value == 'PRESS')):
            self.cancel(context)
            return {'CANCELLED'}
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        if self.build is not None:
            if not self.build.done():
                return {'PASS_THROUGH'}
            try:
                status = self.finish_build(context)
            except (OSError, RuntimeError, ReferenceError, ValueError) as exc:
                self.report({'ERROR'}, str(exc))
                status = {'CANCELLED'}
        else:
            if not self.refresh.done():
                return {'PASS_THROUGH'}
            try:
                self.refresh.result()
                self.report({'INFO'}, f'{self.saved_message} Sapien acknowledged the refresh.')
            except (OSError, RuntimeError, ValueError) as exc:
                self.report({'WARNING'}, f'{self.saved_message} Sapien refresh unconfirmed. {exc}')
            status = {'FINISHED'}
        if status != {'RUNNING_MODAL'}:
            self.cancel(context)
        return status

    def cancel(self, context):
        if self.pool is not None:
            self.cancelled.set()
            self.pool.shutdown(wait=False)
            self.pool = None
        if self.timer is not None:
            context.window_manager.event_timer_remove(self.timer)
            self.timer = None


class NWO_OT_ReimportTerrainBitmap(_TerrainBitmapBuild, bpy.types.Operator):
    bl_idname = 'nwo.reimport_terrain_bitmap'
    bl_label = 'Reimport Saved TIFF'
    bl_description = 'Compile the last saved TIFF with Reach Tool and refresh the bitmap in the current Sapien session'
    image_name: bpy.props.StringProperty(options={'SKIP_SAVE'})


class NWO_OT_SaveTerrainPaint(_TerrainBitmapBuild, bpy.types.Operator):
    bl_idname = 'nwo.save_terrain_paint'
    bl_label = 'Save & Apply Channel'
    bl_description = 'Compile the current paint channel, save the TIFF and bitmap together, and refresh Sapien'
    bl_options = {'UNDO'}
    save_paint = True
    image_name: bpy.props.StringProperty(options={'SKIP_SAVE'})


class NWO_OT_ReloadTerrainBlendChannel(bpy.types.Operator):
    bl_idname = 'nwo.reload_terrain_blend_channel'
    bl_label = 'Reload Channel'
    bl_description = 'Discard edits to this canvas and load the current source channel'
    image_name: bpy.props.StringProperty(options={'SKIP_SAVE'})

    def invoke(self, context, event):
        image = bpy.data.images.get(self.image_name)
        if image and (edge := image.get('terrain_edge')):
            return context.window_manager.invoke_confirm(
                self, event, title=f'Reload {region_label(edge)}?',
                message='Restore these texels from the TIFF on both this canvas and the full channel.')
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        image = bpy.data.images.get(self.image_name)
        if image is None or image.get(OWNER) != context.scene:
            return {'CANCELLED'}
        state = context.window_manager.nwo_cluster_browser
        try:
            binding(context.scene, state, image)
            # The window's cluster browser can belong to another scene after switching workspaces.
            open_channel(context.scene, image['terrain_tags'], image['terrain_shader'], image['terrain_channel'],
                         reload=True, edge=image.get('terrain_edge', ''))
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def draw_channel_actions(layout, image):
    layout.operator('nwo.save_terrain_paint', icon='CHECKMARK').image_name = image.name
    row = layout.row(align=True)
    edge = image.get('terrain_edge', '')
    label = f'Save {region_label(edge)} to TIFF' if edge else 'Save Blend Map TIFF'
    row.operator('nwo.save_terrain_blend_channel', text=label, icon='FILE_TICK').image_name = image.name
    row.operator_context = 'INVOKE_DEFAULT'
    row.operator('nwo.reload_terrain_blend_channel', text='', icon='FILE_REFRESH').image_name = image.name
    layout.operator('nwo.reimport_terrain_bitmap', icon='IMPORT').image_name = image.name


def image_header(self, context):
    image = context.space_data.image
    if image and image.get(OWNER) == context.scene:
        draw_channel_actions(self.layout, image)


def surface_header(self, context):
    if SURFACE in context.scene:
        self.layout.operator('nwo.finish_terrain_surface', icon='CHECKMARK')


@persistent
def pack_canvases(*args):
    for image in bpy.data.images:
        if image.get(OWNER) and image.has_data and (image.is_dirty or not image.packed_file):
            image.file_format = 'OPEN_EXR'
            image.pack()


def draw(layout, context):
    state = context.window_manager.nwo_cluster_browser
    session = context.scene.get(SURFACE)
    if session is not None:
        image = context.scene.tool_settings.image_paint.canvas
        if image and image.get(OWNER) == context.scene:
            layout.label(text=image.name, icon='IMAGE_DATA')
            draw_channel_actions(layout, image)
            edges = session.get('clamped_edges', '').split()
            if edges:
                if session.get('all_clamped'):
                    layout.label(text='This material only samples edge texels.', icon='INFO')
                layout.label(text='Paint Edge or Corner in Image Editor')
                edge_row = layout.grid_flow(columns=2, align=True)
                for edge in edges:
                    action = edge_row.operator('nwo.terrain_blend_channel', text=region_label(edge))
                    action.channel, action.edge = image['terrain_channel'], edge
        layout.operator('nwo.finish_terrain_surface', icon='CHECKMARK')
        shader = active_shader(context)
        if not shader or context.active_object != session.get('object'):
            return
        # Keep channel switching bound to the painting object even if the user browses another BSP.
        saved = False
        surface = True
    else:
        shader = active_shader(context)
        active = shader.lower().endswith('.shader_terrain')
        if active:
            layout.prop(state, 'terrain_use_bsp')
        saved = not active or state.terrain_use_bsp
        if saved:
            layout.prop_search(state, 'bsp', state, 'bsps')
            if not state.terrain_materials:
                layout.label(text=state.status or 'No terrain materials in this BSP.', icon='INFO')
                return
            layout.prop_search(state, 'terrain_material', state, 'terrain_materials', icon='MATERIAL')
            shader = state.terrain_material
            if not shader:
                return
        else:
            layout.label(text=Path(shader).stem, icon='MATERIAL')
        layout.prop(state, 'terrain_editor', expand=True)
        surface = state.terrain_editor == 'SURFACE'
    row = layout.row(align=True)
    for key, label, _ in CHANNELS:
        op = row.operator('nwo.terrain_blend_channel', text=label)
        op.channel, op.surface = key, surface
        op.bsp_shader = shader if saved else ''
