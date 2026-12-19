"""Halo 3 render method upgrades observed in Reach's tag loader."""

import struct
from collections.abc import Sequence
from ctypes import c_float
from math import sqrt


# The version stored in the render method is independent of the tag header
# and the version field on its render method definition.
UPGRADE_VERSION = {
    'shader': 9,
    'shader_cortana': 9,
    'shader_custom': 9,
    'shader_decal': 0,
    'shader_foliage': 9,
    'shader_halogram': 9,
    'shader_terrain': 1,
    'shader_water': 1,
}

_MISC_SLOT = {'shader': 9, 'shader_custom': 9, 'shader_halogram': 3}


def upgrade_options(family: str, source: Sequence[int], widths: Sequence[int], *, version: int = 0) -> list[int]:
    """Return the stored option indices in Reach render method definition order.

    When the H3 render method has no version field the upgrade starts at 0.
    Reach keeps numeric selections even when an option name changes. The two
    versioned rewrites run before validation against the destination widths.
    An unset slot remains -1 until template selection resolves it to a default.
    """
    misc = _MISC_SLOT.get(family)
    result = []
    for index, width in enumerate(widths):
        value = source[index] if index < len(source) else -1
        if version < 2 and family == 'shader' and index == 4 and value == 6:
            value = 4
        if version < 8 and index == misc and value != -1:
            # Only the fourth H3 first-person mode enables rotating bitmaps.
            value = int(value == 3)
        result.append(value if 0 <= value < width else -1)
    return result


# Verified against the option definitions and shader includes in both kits.
# Only correct an observed source -> native pair, never a similar-looking name.
_MASK = ('specular_mask', 'specular_mask_from_texture', 'specular_mask_mult_diffuse', 'specular_mask_from_texture')
_TEXTURE_OPTIONS = {
    'shader': (_MASK,),
    'shader_custom': (_MASK,),
    'shader_foliage': (('albedo', 'default', 'simple', 'default'),
                       ('alpha_test', 'simple', 'from_albedo_alpha', 'from_texture')),
    'shader_halogram': (('self_illumination', 'self_illum_holograms', 'off', 'self_illum_times_diffuse'),),
    'shader_terrain': tuple(
        (f'material_{layer}', base + '_plus_self_illum', 'diffuse_only', base)
        for layer in range(3) for base in ('diffuse_only', 'diffuse_plus_specular')
    ),
    'shader_water': (('bankalpha', 'paint', 'from_shape_texture_alpha', 'paint'),),
}


def preserve_texture_options(family, source_categories, source, categories, slots):
    """Retain H3's sampler and channel when the same slot reads a different one."""
    changes = []
    for key, old, native, replacement in _TEXTURE_OPTIONS.get(family, ()):
        if key not in categories or key not in source_categories:
            continue
        i = list(categories).index(key)
        if i >= len(source) or list(source_categories).index(key) != i:
            continue
        choices = source_categories[key]
        if not 0 <= source[i] < len(choices) or choices[source[i]] != old:
            continue
        options = list(categories[key])
        # Reach resolves an out-of-range H3 selection to the first option.
        # Preserve that unset slot unless this exact fallback is known.
        if replacement not in options or options[max(0, slots[i])] != native:
            continue
        slots[i] = options.index(replacement)
        changes.append((key, native, replacement))
    return changes


def f32(value):
    """Round each operation as Reach's single-precision curve editor does."""
    return c_float(value).value


def _exclude(value, low, high):
    if value <= low:
        return value
    if value < high:
        return low if value < f32(low + high) * .5 else f32(low + .0001)
    return f32(value - f32(high - low))


def _length_sq(x, y):
    return f32(f32(x * x) + f32(y * y))


def _align_handle(data, segment, left):
    """At a smooth join, rotate the adjacent handle without changing its length."""
    if data[segment - (3 if left else 2)] != 2:
        return
    x0, y0, x1, y1 = struct.unpack_from('<4f', data, segment + (-20 if left else 36))
    slope = f32(f32(y1 - y0) / f32(x1 - x0))
    x, y = struct.unpack_from('<2f', data, segment + (0 if left else 24))
    handle = segment + (8 if left else 16)
    hx, hy = struct.unpack_from('<2f', data, handle)
    dx = f32(hx - x)
    length = f32(sqrt(_length_sq(dx, f32(hy - y))))
    dy = f32(f32(y + f32(slope * dx)) - y)
    rotated = f32(sqrt(_length_sq(dx, dy)))
    struct.pack_into('<2f', data, handle, x + f32(f32(dx * length) / rotated), y + f32(f32(dy * length) / rotated))


def _spline(points, kind, low=0., high=0.):
    """Compile a Hermite segment from the editor's endpoints and tangent handles."""
    x0, y0, x1, y1, x2, y2, x3, y3 = points
    width = f32(x3 - x0)
    left, right = f32(x1 - x0), f32(x2 - x3)
    dy1, dy2 = f32(y1 - y0), f32(y2 - y3)
    u, v = f32(dy1 / f32(left / width)), f32(dy2 / f32(right / width))
    y0, y3 = _exclude(y0, low, high), _exclude(y3, low, high)
    a = f32(f32(f32(2 * (y0 - y3)) + u) + v)
    b = f32(f32(f32(f32(3 * y3) - f32(3 * y0)) - 2 * u) - v)
    if kind == 10:  # Spline2 stores a local polynomial plus domain and bias.
        denom = _length_sq(right, dy2)
        bias = sqrt(f32(_length_sq(left, dy1) / denom)) if denom >= .0001 else 0.
        return a, b, u, y0, x0, width, bias
    if abs(x0) < .0001 and abs(x3 - 1.) < .0001:
        return a, b, u, y0

    # Ordinary splines are re-evaluated at 0 and 1 and compiled a second
    # time in global coordinates. Direct polynomial expansion rounds differently.
    def endpoint(t, dx):
        t2 = f32(t * t)
        y = f32(f32(f32(f32(a * f32(t * t2)) + f32(b * t2)) + f32(u * t)) + y0)
        slope = f32(f32(f32(f32(f32(3 * t) * t) * a) + f32(2 * t * b)) + u)
        return y, f32(y + f32(f32(slope * dx) / width))

    start, first = endpoint(f32(-x0 / width), left)
    end, last = endpoint(f32(f32(1 - x0) / width), right)
    return _spline((0., start, max(f32(.001), left), first, min(f32(.999), f32(1 + right)), last, 1., end), kind)


def _compile_curve(data, low, high):
    # Up to four compact segments per graph, followed by the fixed-size
    # editable graphs. Rebuild only the coefficients and smooth joins.
    editor = 32 + struct.unpack_from('<I', data, 28)[0]
    compact = 32
    for graph in range(1 + (data[1] & 1)):
        start = editor + 148 * graph
        count = struct.unpack_from('<I', data, start)[0]
        if not 1 <= count <= 4 or count != struct.unpack_from('<I', data, compact)[0]:
            return False
        if count > 1:
            _align_handle(data, start + 8 + 36, True)
            _align_handle(data, start + 8 + 36 * (count - 2), False)
        compact += 4
        for i in range(count):
            segment = start + 8 + 36 * i
            kind = data[segment - 4]
            if kind != data[compact] or kind not in (4, 7, 10):
                return False
            points = struct.unpack_from('<8f', data, segment)
            if kind == 4:
                x0, y0, x1, y1 = points[:4]
                y0, y1 = _exclude(y0, low, high), _exclude(y1, low, high)
                slope = f32(f32(y1 - y0) / f32(x1 - x0))
                coeff = slope, y0 - f32(slope * x0)
            else:
                coeff = _spline(points, kind, low, high)
            struct.pack_into(f'<{len(coeff)}f', data, compact + 8, *coeff)
            compact += 8 + 4 * len(coeff)
    return compact == editor


def upgrade_reach_function(data: bytes) -> bytes:
    """Apply Reach's tag-function fixups before any parameter-specific scaling."""
    if len(data) < 32 or data[0] not in (1, 2, 3, 8, 9):
        return data

    result = bytearray(data)
    result[1] |= 0x20  # GPU evaluation, except for variable/noise/spark waveforms.
    low, high = struct.unpack_from('<ff', data, 20)
    if data[0] == 1:
        # Basic functions keep a valid editor exclusion interval even though
        # exclusion is disabled. Reach scales these fields along with the value.
        result[1] &= ~0x08
        high = min(.999, max(.002, high))
        low = min(high - .001, max(.001, low))
        struct.pack_into('<ff', result, 20, low, high)
    elif data[0] in (2, 3, 9):
        # Transition, periodic and exponent graphs put their amplitude
        # limits at different offsets in the compact and editor records.
        size, limits = {2: (12, 4), 3: (20, 12), 9: (12, 0)}[data[0]]
        graphs = 1 + (data[1] & 1)
        start = 32 + graphs * size
        if struct.unpack_from('<I', data, 28)[0] != graphs * size or len(data) < start + graphs * size:
            return data
        # The last active graph determines GPU eligibility, even for a pair.
        if data[0] == 3 and data[start + (graphs - 1) * size] in (3, 5, 7, 8, 11):
            result[1] &= ~0x20
        result[32:start] = data[start:start + graphs * size]
        if data[1] & 0x08:
            for offset in range(32, start, size):
                bounds = struct.unpack_from('<ff', result, offset + limits)
                struct.pack_into('<ff', result, offset + limits, *(_exclude(v, low, high) for v in bounds))
    elif data[0] == 8 and len(data) == 872:
        if not data[1] & 0x08:
            low = high = 0.
        try:
            if not _compile_curve(result, low, high):
                return data
        except (ArithmeticError, struct.error, IndexError):
            # Keep the original payload for a degenerate or unrecognised curve.
            return data
    elif data[0] == 8 and len(data) == 747:
        # Reach replaces the old multipart editor layout with an identity
        # curve. Keep the outer clamp, colours and exclusion bounds.
        result = result[:28] + bytearray(872 - 28)
        struct.pack_into('<IIIIff', result, 28, 20, 1, 4, 0x7f7fffff, 1., 0.)
        for offset in (52, 200):
            struct.pack_into('<II4f', result, offset, 1, 4, 0., 0., 1., 1.)
    return bytes(result)
