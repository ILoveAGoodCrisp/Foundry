"""Uncompressed RGBA TIFFs supported by the editing kits' TIFF readers."""
import struct
from io import BytesIO


def write_rgba_tiff(path, width, height, rgba, *, depth=8, description=b''):
    """Write straight RGBA samples in top-to-bottom row order."""
    encoded = rgba_tiff_bytes(width, height, rgba, depth=depth, description=description)
    with open(path, 'wb') as stream:
        stream.write(encoded)


def rgba_tiff_bytes(width, height, rgba, *, depth=8, description=b''):
    """Encode the canonical TIFF representation, also used to detect conflicts."""
    if depth not in (8, 16) or width < 1 or height < 1 or len(rgba) != width * height * 4 * (depth // 8):
        raise ValueError('Invalid RGBA TIFF dimensions or pixel data')
    count = 11 + bool(description)
    bits_offset = 8 + 2 + count * 12 + 4
    description_offset = bits_offset + 8
    pixel_offset = description_offset + len(description)
    fields = [(256, 4, 1, width), (257, 4, 1, height),
              (258, 3, 4, bits_offset), (259, 3, 1, 1), (262, 3, 1, 2),
              (273, 4, 1, pixel_offset), (277, 3, 1, 4), (278, 4, 1, height),
              (279, 4, 1, len(rgba)), (284, 3, 1, 1), (338, 3, 1, 2)]
    if description:
        fields.insert(5, (270, 2, len(description), description_offset))
    with BytesIO() as stream:
        stream.write(struct.pack('<2sHIH', b'II', 42, 8, count))
        for tag, kind, length, value in fields:
            stream.write(struct.pack('<HHII', tag, kind, length, value))
        stream.write(struct.pack('<I4H', 0, depth, depth, depth, depth))
        stream.write(description)
        stream.write(rgba)
        return stream.getvalue()


def write_image_tiff(image, path):
    """Save a converted byte image without Blender's view transform or Deflate."""
    import numpy as np
    from ..bitmap_color_space import DATA, DATA_TIFF_DESCRIPTION, bitmap_color_space_id
    width, height = image.size
    pixels = np.empty(width * height * 4, dtype=np.float32)
    image.pixels.foreach_get(pixels)
    rgba = np.rint(np.clip(pixels.reshape(height, width, 4), 0, 1) * 255).astype(np.uint8)
    description = DATA_TIFF_DESCRIPTION if bitmap_color_space_id(image) == DATA else b''
    write_rgba_tiff(path, width, height, rgba[::-1].tobytes(), description=description)


def write_float_image_tiff(image, path, *, depth, srgb):
    """Quantize the float buffer without mixing alpha into packed RGB."""
    import numpy as np
    from ..bitmap_color_space import DATA, DATA_TIFF_DESCRIPTION, bitmap_color_space_id, linear_rec709_to_srgb

    width, height = image.size
    pixels = np.empty((height, width, 4), dtype=np.float32)
    image.pixels.foreach_get(pixels.ravel())
    rgb, alpha = pixels[..., :3], pixels[..., 3:4]
    if image.alpha_mode == 'PREMUL':
        np.divide(rgb, alpha, out=rgb, where=alpha > 0)
    elif image.alpha_mode == 'NONE':
        alpha.fill(1.)
    if srgb:
        rgb[:] = linear_rec709_to_srgb(rgb)
    peak = (1 << depth) - 1
    dtype = np.uint8 if depth == 8 else '<u2'
    rgba = np.rint(np.clip(pixels, 0, 1) * peak).astype(dtype)
    description = DATA_TIFF_DESCRIPTION if bitmap_color_space_id(image) == DATA else b''
    write_rgba_tiff(path, width, height, rgba[::-1].tobytes(), depth=depth, description=description)


def write_cube_tiff(image, path, *, classic=False):
    """Repack an extracted DirectX cross into Tool's cube-slicer plate.

    Tool reads the middle row left-to-right, then the top-left and bottom-left
    cells, into the six DirectX storage faces (+X,-X,+Y,-Y,+Z,-Z).
    CE/H2 additionally rotate faces during import; undo those rotations in the
    source plate. This is a lossless rearrangement, not a lat-long bake.
    """
    import numpy as np
    width, height = image.size
    if width % 4 or height % 3 or width // 4 != height // 3:
        raise ValueError(f'{image.name}: expected a 4x3 cube cross, got {width}x{height}')
    size = width // 4
    pixels = np.empty(width * height * 4, dtype=np.float32)
    image.pixels.foreach_get(pixels)
    source = np.rint(np.clip(pixels.reshape(height, width, 4), 0, 1) * 255).astype(np.uint8)[::-1]
    plate = np.empty_like(source)
    plate[:] = (0, 0, 255, 255)
    source_cells = ((0, 1), (2, 1), (1, 0), (1, 2), (1, 1), (3, 1))
    target_cells = ((0, 1), (1, 1), (2, 1), (3, 1), (0, 0), (0, 2))
    rotations = (-1, -2, -3, 0, -1, -1) if classic else (0,) * 6
    for (sx, sy), (dx, dy), rotation in zip(source_cells, target_cells, rotations):
        face = source[sy*size:(sy+1)*size, sx*size:(sx+1)*size]
        plate[dy*size:(dy+1)*size, dx*size:(dx+1)*size] = np.rot90(face, rotation)
    write_rgba_tiff(path, width, height, plate.tobytes())
