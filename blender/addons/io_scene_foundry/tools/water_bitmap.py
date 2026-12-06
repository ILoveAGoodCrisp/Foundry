"""Rebuild imported water texture arrays from Blender's stacked layer preview."""
from pathlib import Path

import numpy as np

from .. import utils
from ..tags.backend import TagDocument
from ..tags.bitmap import BitmapTag
from .bitmap_tiff import rgba_tiff_bytes


def is_water_array(image):
    shape = image.get('foundry_bitmap_shape')
    if not shape or len(shape) != 3 or shape[2] <= 1 or image.get('foundry_preview_mip'):
        return False
    # Older imports only recorded the shape and original bitmap path.
    original = image.get('foundry_source_bitmap_path', '').casefold()
    return bool(image.get('foundry_water_format') or original.endswith('_water.bitmap'))


def _format(image):
    return image.get('foundry_water_format') or (
        'v8u8' if 'slope' in image['foundry_source_bitmap_path'].casefold() else 'a8r8g8b8')


def write_water_plate(image, directory):
    width, height, depth = image['foundry_bitmap_shape']
    if tuple(image.size) != (width, height * depth):
        raise ValueError(f'{image.name}: expected {depth} stacked {width} x {height} water layers')
    pixels = np.empty(width * height * depth * 4, dtype=np.float32)
    image.pixels.foreach_get(pixels)
    layers = np.rint(np.clip(pixels, 0, 1) * 255).astype(np.uint8)
    layers = layers.reshape(height * depth, width, 4)[::-1].reshape(depth, height, width, 4)
    original = layers.tobytes()
    if _format(image) == 'v8u8':
        # The preview displays signed V/U as biased R/G. Tool packs source
        # R/G as U/V in the positive half of the signed range.
        vector = layers[..., [1, 0]].astype(np.int16)
        layers[..., :2] = np.clip((vector - 128) * 2 + 1, 0, 255)

    # Each horizontal strip becomes one array. Separate its layers in blue.
    plate = np.empty((height + 2, (width + 1) * depth + 1, 4), dtype=np.uint8)
    plate[:] = (0, 0, 255, 255)
    for index, layer in enumerate(layers):
        start = 1 + index * (width + 1)
        plate[1:-1, start:start + width] = layer
    encoded = rgba_tiff_bytes(plate.shape[1], plate.shape[0], plate.tobytes())
    directory.mkdir(parents=True, exist_ok=True)
    stem = utils.valid_image_name(image.name) + '_array'
    path = directory / (stem + '.tif')
    suffix = 2
    while path.exists() and path.read_bytes() != encoded:
        path = directory / f'{stem}_{suffix}.tif'
        suffix += 1
    if not path.exists():
        path.write_bytes(encoded)
    return path, original


def configure_water_array(bitmap, image):
    bitmap.longenum_usage.set('Water Array')
    if bitmap.charenum_usage is not None:
        bitmap.charenum_usage.set('choose best')
    formats = {'a8r8g8b8': 'Best Uncompressed Color Format', 'v8u8': 'Best Uncompressed Bump Format',
               'dxn': 'DXN Compressed Normals (better)'}
    bitmap._set_enum(bitmap.tag.root(), 'force bitmap format',
                     formats.get(_format(image), 'Use Default (defined by usage)'))
    if not len(bitmap.block_usage_override):
        bitmap.block_usage_override.add()
    override = bitmap.block_usage_override[0]
    for name, value in [('type', 'array'), ('slicer', 'Color Plate Slicer'),
                        ('source gamma', 1.), ('bitmap curve', 'linear'),
                        ('bitmap format', 'Use Default (defined by usage)'), ('mipmap limit', 0)]:
        bitmap.required_field(override, name).set(value)


def finish_water_array(bitmap, image, pixels):
    """Keep authored mip levels when the source and target share the exact layout."""
    entry = bitmap.block_bitmaps[0]
    shape = tuple(entry.field(key).value for key in ('width', 'height', 'depth'))
    if entry.field('type').value != 'array' or shape != tuple(image['foundry_bitmap_shape']):
        raise RuntimeError(f'{image.name}: Tool produced {shape}, expected {tuple(image["foundry_bitmap_shape"])}')
    try:
        _restore_water_mips(bitmap, image, pixels, entry)
    except (OSError, RuntimeError, ValueError, IndexError):
        # Source tags are optional after conversion. Tool already built the array.
        return


def _restore_water_mips(bitmap, image, pixels, entry):
    source = image.get('foundry_water_tag')
    game = image.get('foundry_water_game')
    if not source and image.filepath:
        project = utils.project_for_file(Path(image.filepath_from_user()), data=True)
        if project is not None:
            game = project.game
            source = Path(project.tags_directory, image['foundry_source_bitmap_path'])
    if not source or game not in {'halo3', 'halo3odst', 'reach'} or bitmap.game not in {'halo3', 'halo3odst', 'reach'}:
        return
    path = Path(source)
    if path.suffix.lower() != '.bitmap' or not path.is_file() or path == bitmap.system_path:
        return
    with TagDocument(path.name, tags_root=path.parent, game=game, must_exist=True) as original:
        root = original.tag.root()
        entries = original.block(root, 'bitmaps')
        if len(entries) != 1 or len(bitmap.block_bitmaps) != 1:
            return
        source_entry = entries[0]
        keys = ('width', 'height', 'depth', 'type', 'format', 'mipmap count', 'curve', 'pixels offset')
        if any(source_entry.field(key) is None or source_entry.field(key).value != entry.field(key).value
               for key in keys):
            return
        data = root.field('processed pixel data').value
        target = bitmap.tag.root().field('processed pixel data')
        if len(data) != len(target.value) or BitmapTag._uncompressed_rgba_tiff(original.tag.bitmap_tiff(0))[2] != pixels:
            return
        if source_entry.field('more flags') is None or source_entry.field('pixels size') is None:
            return
        big_endian = 'xbox360 byte order' in source_entry.field('more flags').value
        target.set(data)
        entry.field('pixels size').set(source_entry.field('pixels size').value)
        entry.field('more flags').set_flag('xbox360 byte order', big_endian)
        bitmap.tag_has_changes = True
