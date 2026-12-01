"""Decode the BC1, BC3 and BGRA textures used by MCC's visor packages."""
import numpy as np


def decode_texture(raw, width, height, pixel_format, *, round_rgb=False):
    if pixel_format == 'PF_B8G8R8A8':
        if len(raw) != width * height * 4:
            raise ValueError('MCC BGRA texture size differs')
        return np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 4)[:, :, [2, 1, 0, 3]].copy()
    block_size = {'PF_DXT1': 8, 'PF_DXT5': 16}.get(pixel_format)
    nx, ny = (width + 3) // 4, (height + 3) // 4
    if block_size is None or len(raw) != nx * ny * block_size:
        raise ValueError('MCC block-compressed texture size differs')
    blocks = np.frombuffer(raw, dtype=np.uint8).reshape(-1, block_size)
    colors = blocks[:, -8:]
    endpoints = colors[:, :4].copy().view('<u2').reshape(-1, 2).astype(np.uint32)
    r, g, b = (endpoints >> 11) & 31, (endpoints >> 5) & 63, endpoints & 31
    rgb = np.stack(((r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)), axis=2)
    palette = np.full((len(blocks), 4, 4), 255, dtype=np.uint32)
    palette[:, :2, :3] = rgb
    palette[:, 2, :3] = (2 * rgb[:, 0] + rgb[:, 1] + round_rgb) // 3
    palette[:, 3, :3] = (rgb[:, 0] + 2 * rgb[:, 1] + round_rgb) // 3
    if pixel_format == 'PF_DXT1':
        transparent = endpoints[:, 0] <= endpoints[:, 1]
        palette[transparent, 2, :3] = (rgb[transparent, 0] + rgb[transparent, 1]) // 2
        palette[transparent, 3] = 0
    bits = colors[:, 4:8].copy().view('<u4').reshape(-1)
    indices = (bits[:, None] >> (2 * np.arange(16, dtype=np.uint32))) & 3
    pixels = palette[np.arange(len(blocks))[:, None], indices].astype(np.uint8)
    if pixel_format == 'PF_DXT5':
        a, b = blocks[:, 0].astype(np.uint32), blocks[:, 1].astype(np.uint32)
        alpha = np.empty((len(blocks), 8), dtype=np.uint32)
        alpha[:, :2] = np.stack((a, b), axis=1)
        high = a > b
        for index in range(2, 8):
            alpha[high, index] = ((8 - index) * a[high] + (index - 1) * b[high]) // 7
        for index in range(2, 6):
            alpha[~high, index] = ((6 - index) * a[~high] + (index - 1) * b[~high]) // 5
        alpha[~high, 6], alpha[~high, 7] = 0, 255
        bits = np.zeros(len(blocks), dtype=np.uint64)
        for index in range(6):
            bits |= blocks[:, index + 2].astype(np.uint64) << (index * 8)
        indices = (bits[:, None] >> (3 * np.arange(16, dtype=np.uint64))) & 7
        pixels[:, :, 3] = alpha[np.arange(len(blocks))[:, None], indices]
    return pixels.reshape(ny, nx, 4, 4, 4).transpose(0, 2, 1, 3, 4).reshape(ny * 4, nx * 4, 4)[:height, :width]
