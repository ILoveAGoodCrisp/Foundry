"""Show the multiplier Reach evaluates between the two spawn influence radii."""
from functools import lru_cache
from hashlib import blake2s
from math import isfinite

import bpy.utils.previews
import numpy as np

from ...tags.scenario_spawn_curves import RANGED

WIDTH, HEIGHT = 160, 96
MARGIN = 6
_icons = None


@lru_cache(maxsize=8)
def sample(data):
    from blam_tags import BlamTagsError, TagFunctionEditor

    if len(data) < 32 or data[2] != 0:
        raise ValueError('A scalar falloff is required for this preview.')
    try:
        evaluator = TagFunctionEditor(data)
        # The scalar identity always uses distance, including in ranged tags.
        inputs = (0., 1.) if data[0] and data[1] & RANGED else (0.,)
        count = WIDTH - 2 * MARGIN
        lines = tuple(tuple(evaluator.evaluate(i / (count - 1), scale) for i in range(count)) for scale in inputs)
    except (BlamTagsError, ValueError, RuntimeError, OverflowError) as exc:
        raise ValueError('The tag library could not evaluate this falloff.') from exc
    if not all(isfinite(value) for line in lines for value in line):
        raise ValueError('The falloff produced a non-finite multiplier.')
    return lines


def pixels(lines, low, high):
    x = np.arange(WIDTH)[None, :] - MARGIN
    y = np.arange(HEIGHT)[:, None]
    width, height = WIDTH - 2 * MARGIN - 1, HEIGHT - 2 * MARGIN - 1
    image = np.empty((HEIGHT, WIDTH, 4), dtype=np.float32)
    image[:] = (.11, .12, .13, 1.)
    inside = (x >= 0) & (x <= width) & (y >= MARGIN) & (y <= MARGIN + height)
    grid = (np.abs(x * 4 / width - np.round(x * 4 / width)) * width / 4 < .6)
    grid = grid | (np.abs((y - MARGIN) * 4 / height - np.round((y - MARGIN) * 4 / height)) * height / 4 < .6)
    image[inside & grid, :3] = (.24, .26, .27)
    zero = MARGIN - low / (high - low) * height
    image[inside & (np.abs(y - zero) < .7), :3] = (.4, .42, .43)
    for i, line in enumerate(lines):
        ys = MARGIN + (np.asarray(line, dtype=np.float64) - low) / (high - low) * height
        # Distance to nearby line segments gives an antialiased plot even
        # where the sampled falloff drops almost vertically.
        distance = np.full((HEIGHT, WIDTH), np.inf)
        for offset in (-2, -1, 0, 1):
            index = np.clip(x + offset, 0, width - 1)
            slope = ys[index + 1] - ys[index]
            dx, dy = x - index, y - ys[index]
            t = np.clip((dx + dy * slope) / (1. + slope * slope), 0., 1.)
            np.minimum(distance, np.hypot(dx - t, dy - t * slope), out=distance)
        alpha = np.clip(1.8 - distance, 0., 1.)
        if i:
            alpha *= (x % 10 < 6)
        ink = (.30, .82, .98) if not i else (1., .73, .34)
        image[:, :, :3] += alpha[:, :, None] * (np.asarray(ink) - image[:, :, :3])
    return image.ravel()


def draw(layout, row):
    from .spawn_settings import influence
    if row.falloff == 'DEFAULT':
        return
    header, body = layout.panel('FOUNDRY_spawn_falloff_preview', default_closed=True)
    header.label(text='Falloff Preview')
    if body is None:
        return
    try:
        data = influence(row).curve
        draw_data(body, data)
    except (ImportError, TypeError, ValueError, OverflowError) as exc:
        body.label(text=str(exc), icon='INFO')
        return
    body.label(text=f'Distance {row.values[0]:.3g} to {row.values[1]:.3g} WU')


def draw_data(layout, data):
    lines = sample(data)
    global _icons
    if _icons is None:
        _icons = bpy.utils.previews.new()
    # Always include zero and one, so switching roles keeps comparable axes.
    low = min(0., *(min(line) for line in lines))
    high = max(1., *(max(line) for line in lines))
    key = blake2s(data, digest_size=16).hexdigest()
    if key not in _icons:
        if len(_icons) >= 8:
            del _icons[next(iter(_icons))]
        icon = _icons.new(key)
        image = pixels(lines, low, high)
        icon.icon_size = icon.image_size = (WIDTH, HEIGHT)
        icon.icon_pixels_float = icon.image_pixels_float = image
    graph = layout.row()
    graph.alignment = 'CENTER'
    graph.template_icon(icon_value=_icons[key].icon_id, scale=8)
    layout.label(text=f'Multiplier {low:.3g} to {high:.3g}')
    if len(lines) == 2:
        layout.label(text='Range 0 solid · Range 1 dashed')


def clear():
    global _icons
    if _icons is not None:
        bpy.utils.previews.remove(_icons)
        _icons = None
    sample.cache_clear()
