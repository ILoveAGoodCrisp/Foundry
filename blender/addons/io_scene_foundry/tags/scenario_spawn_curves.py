"""Reach scalar MultiSpline falloff functions with editable segment records."""
from dataclasses import dataclass
from math import hypot, isfinite
import struct


MULTISPLINE = 8
CLAMPED = 4
OPTIMIZED = 16
HEADER_SIZE = 32
EDITOR_PART = struct.Struct('<3Bx8f')
EDITOR_SIZE = 4 + 4 * EDITOR_PART.size
FLOAT_MAX = float.fromhex('0x1.fffffep+127')
KINDS = {'LINEAR': 4, 'SPLINE': 7, 'BIASED': 10}
BY_ID = {code: name for name, code in KINDS.items()}
COEFFICIENTS = {4: 2, 7: 4, 10: 7}
LIMIT = 4
MIN_SPAN = .0001


@dataclass(frozen=True)
class Segment:
    kind: str
    points: tuple[tuple[float, float], ...]
    smooth_left: bool = False
    smooth_right: bool = False


@dataclass(frozen=True)
class Curve:
    segments: tuple[Segment, ...]
    output: tuple[float, float] = (0., 1.)
    clamped: bool = True


DEFAULT = Curve((Segment('LINEAR', ((0., 1.), (1., 0.))),))


def validate(curve):
    if not 1 <= len(curve.segments) <= LIMIT:
        raise ValueError('A spawn falloff curve needs one to four segments.')
    if (len(curve.output) != 2 or any(not isfinite(y) or abs(y) > FLOAT_MAX for y in curve.output)
            or abs(curve.output[1] - curve.output[0]) > FLOAT_MAX):
        raise ValueError('Enter a finite falloff output range.')
    previous = None
    for segment in curve.segments:
        points = segment.points
        if segment.kind not in KINDS or len(points) != (2 if segment.kind == 'LINEAR' else 4):
            raise ValueError('Incomplete falloff curve segment.')
        if any(not isfinite(x) or not isfinite(y) or not 0. <= x <= 1. or not 0. <= y <= 1. for x, y in points):
            raise ValueError('Falloff positions and multipliers must be between zero and one.')
        start, end = points[0], points[-1]
        if previous is not None and start != previous:
            raise ValueError('Adjacent falloff curve segments must meet at a shared point.')
        if end[0] - start[0] < MIN_SPAN:
            raise ValueError('Falloff curve points must increase in distance.')
        if any(not start[0] <= x <= end[0] for x, _ in points[1:-1]):
            raise ValueError('Falloff handles must lie within their segment’s distance range.')
        previous = end
    if curve.segments[0].points[0][0] != 0. or previous[0] != 1.:
        raise ValueError('The falloff curve must cover the full distance from zero to one.')


def _slope(start, handle, precision):
    difference = handle[0] - start[0]
    return (handle[1] - start[1]) / difference if abs(difference) >= precision else 0.


def _coefficients(segment):
    points = segment.points
    (x0, y0), (x1, y1) = points[0], points[-1]
    width = x1 - x0
    if segment.kind == 'LINEAR':
        slope = (y1 - y0) / width
        return slope, y0 - x0 * slope
    precision = width * MIN_SPAN if segment.kind == 'BIASED' else .000001
    start_tangent = width * _slope(points[0], points[1], precision)
    end_tangent = width * _slope(points[-1], points[-2], precision)
    difference = y1 - y0
    a = start_tangent + end_tangent - 2. * difference
    b = 3. * difference - 2. * start_tangent - end_tangent
    c = start_tangent
    if segment.kind == 'BIASED':
        left = hypot(points[1][0] - x0, points[1][1] - y0)
        right = hypot(points[2][0] - x1, points[2][1] - y1)
        bias = left / right if right >= .01 else 0.
        return a, b, c, y0, x0, width, bias
    # Expand the local Hermite polynomial into powers of world-domain X.
    a /= width ** 3
    b /= width ** 2
    c /= width
    return a, b - 3. * a * x0, c + x0 * (3. * a * x0 - 2. * b), y0 - x0 * (c - x0 * (b - a * x0))


def encode(curve):
    validate(curve)
    compact = bytearray(struct.pack('<I', len(curve.segments)))
    editor = bytearray(EDITOR_SIZE)
    struct.pack_into('<I', editor, 0, len(curve.segments))
    for index, segment in enumerate(curve.segments):
        kind = KINDS[segment.kind]
        last = index + 1 == len(curve.segments)
        end_x = FLOAT_MAX if last else segment.points[-1][0]
        compact.extend(struct.pack('<B3xf', kind, end_x))
        values = _coefficients(segment)
        compact.extend(struct.pack(f'<{len(values)}f', *values))
        flat = tuple(value for point in segment.points for value in point)
        EDITOR_PART.pack_into(editor, 4 + index * EDITOR_PART.size, kind, segment.smooth_left,
                              segment.smooth_right, *flat, *(0.,) * (8 - len(flat)))
    header = struct.pack('<4B2f16xI', MULTISPLINE, CLAMPED if curve.clamped else 0, 0, 0,
                         *curve.output, len(compact))
    return header + compact + editor


def decode(data):
    """Return editable scalar segments, preserving other imported blobs as-is."""
    if not data or len(data) < HEADER_SIZE + 4 + EDITOR_SIZE:
        return None
    if data[0] != MULTISPLINE or data[1] & ~(CLAMPED | OPTIMIZED) or data[2] != 0:
        return None
    compact_size, = struct.unpack_from('<I', data, 28)
    editor = HEADER_SIZE + compact_size
    if compact_size < 4 or editor + EDITOR_SIZE != len(data):
        return None
    compact_count, = struct.unpack_from('<I', data, HEADER_SIZE)
    count, = struct.unpack_from('<I', data, editor)
    if count != compact_count or not 1 <= count <= LIMIT:
        return None
    segments = []
    offset = HEADER_SIZE + 4
    for index in range(count):
        kind, left, right, *flat = EDITOR_PART.unpack_from(data, editor + 4 + index * EDITOR_PART.size)
        name = BY_ID.get(kind)
        if name is None or left > 1 or right > 1:
            return None
        points = tuple(zip(flat[::2], flat[1::2]))[:(2 if name == 'LINEAR' else 4)]
        part = struct.Struct(f'<B3x{COEFFICIENTS[kind] + 1}f')
        if offset + part.size > editor:
            return None
        compact_kind, end_x, *coefficients = part.unpack_from(data, offset)
        if (compact_kind != kind or not all(map(isfinite, coefficients)) or
                end_x != (FLOAT_MAX if index + 1 == count else points[-1][0])):
            return None
        offset += part.size
        segments.append(Segment(name, points, bool(left), bool(right)))
    if offset != editor:
        return None
    curve = Curve(tuple(segments), struct.unpack_from('<2f', data, 4), bool(data[1] & CLAMPED))
    try:
        validate(curve)
    except ValueError:
        return None
    return curve
