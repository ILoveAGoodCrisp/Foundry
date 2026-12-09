"""Lossless recovery of the source color plates in Halo 1/2 bitmap tags."""
import struct
import zlib

import numpy as np

SOURCE_DESCRIPTION = b'Foundry: recovered classic bitmap source pixels\x00'
DATA_SOURCE_DESCRIPTION = b'Foundry: recovered classic Non-Color source pixels\x00'
COMPILED_DESCRIPTION = b'Foundry: compiled bitmap pixels\x00'
COMPILED_SRGB_DESCRIPTION = b'Foundry: compiled bitmap pixels converted to sRGB\x00'


def tiff_description(path) -> bytes:
    """Read the short ImageDescription used by Foundry's TIFF writer."""
    try:
        with open(path, 'rb') as stream:
            header = stream.read(8)
            if len(header) != 8 or header[:4] != b'II*\x00':
                return b''
            stream.seek(struct.unpack_from('<I', header, 4)[0])
            count = struct.unpack('<H', stream.read(2))[0]
            for _ in range(count):
                tag, kind, length, offset = struct.unpack('<HHII', stream.read(12))
                if tag == 270 and kind == 2 and 4 < length <= 256:
                    stream.seek(offset)
                    return stream.read(length)
    except (OSError, struct.error):
        pass
    return b''


def tiff_has_source_pixels(path) -> bool:
    """Recognize recovered color plates across Blender sessions."""
    return tiff_description(path) in {SOURCE_DESCRIPTION, DATA_SOURCE_DESCRIPTION}


def decode_color_plate(width: int, height: int, data: bytes) -> tuple[int, int, bytes]:
    # Both classic formats store a big-endian byte count followed by zlib BGRA,
    # not the original TIFF container (its metadata/compression are not retained).
    size = width * height * 4
    if width <= 0 or height <= 0 or len(data) < 4:
        raise ValueError('invalid color plate dimensions or header')
    if struct.unpack_from('>I', data)[0] != size:
        raise ValueError('color plate byte count does not match its dimensions')
    decoder = zlib.decompressobj()
    try:
        pixels = decoder.decompress(data[4:], size + 1)
    except zlib.error as exc:
        raise ValueError(f'invalid compressed color plate: {exc}') from exc
    if len(pixels) != size or not decoder.eof or decoder.unused_data:
        raise ValueError('incomplete or oversized color plate pixel data')
    bgra = np.frombuffer(pixels, dtype=np.uint8).reshape(-1, 4)
    return width, height, bgra[:, [2, 1, 0, 3]].tobytes()


def color_plate_frames(plate, count: int):
    """Split ordinary 2D plates, preserving source resolution and frame order.

    Sprite atlases and volumes need Tool's packing and are handled by the caller.
    Only accept a marked plate when all its frames can be identified unambiguously.
    """
    width, height, rgba = plate
    pixels = np.frombuffer(rgba, dtype=np.uint8).reshape(height, width, 4)
    rgb = pixels[:, :, :3]
    if tuple(rgb[0, 0]) != (0, 0, 255):
        return [plate] if count == 1 else None
    if width < 3 or height < 3:
        return None
    background, border, transparent = rgb[0, :3]
    if np.array_equal(background, border):
        return None
    borders = np.flatnonzero(np.all(rgb == border, axis=(1, 2)))
    if not len(borders) or borders[0] != 1:
        return None
    borders = [*borders, height]
    frames = []
    for top, bottom in zip(borders, borders[1:]):
        if bottom <= top + 1:
            continue
        row = rgb[top + 1:bottom]
        occupied = np.any(row != background, axis=2) & np.any(row != border, axis=2)
        columns = np.any(occupied, axis=0)
        starts = np.flatnonzero(columns & ~np.r_[False, columns[:-1]])
        ends = np.flatnonzero(columns & ~np.r_[columns[1:], False]) + 1
        for left, right in zip(starts, ends):
            region = row[:, left:right]
            occupied = np.any(region != background, axis=2)
            ys, xs = np.nonzero(occupied)
            if not len(xs):
                continue
            crop = pixels[top + 1 + ys.min():top + 2 + ys.max(),
                          left + xs.min():left + 1 + xs.max()]
            # Registration-color regions require compiler processing. Do not
            # accidentally display those pixels as part of an ordinary texture.
            if (not np.array_equal(transparent, background) and
                    not np.array_equal(transparent, border) and
                    np.any(np.all(crop[:, :, :3] == transparent, axis=2))):
                return None
            frames.append((crop.shape[1], crop.shape[0], crop.tobytes()))
    return frames if len(frames) == count else None
