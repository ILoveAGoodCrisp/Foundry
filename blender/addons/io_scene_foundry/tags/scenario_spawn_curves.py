"""Reach scalar falloff functions used by multiplayer spawn influences."""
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


TRANSITIONS = ('Linear', 'Early', 'Very Early', 'Late', 'Very Late', 'Cosine', 'One', 'Zero')
PERIODIC_FUNCTIONS = ('One', 'Zero', 'Cosine', 'Cosine (Variable Period)', 'Diagonal Wave',
                      'Diagonal Wave (Variable Period)', 'Slide', 'Slide (Variable Period)',
                      'Noise', 'Jitter', 'Wander', 'Spark')
RANGED = 1
PAIRED_GRAPHS = {'TRANSITION', 'PERIODIC', 'EXPONENT'}
FIXED_GRAPHS = {'IDENTITY': (0, struct.Struct('')), 'CONSTANT': (1, struct.Struct('')),
                'TRANSITION': (2, struct.Struct('<B3x2f')), 'PERIODIC': (3, struct.Struct('<B3x4f')),
                'EXPONENT': (9, struct.Struct('<3f'))}


@dataclass(frozen=True)
class ScalarGraph:
    kind: str
    parameters: tuple
    output: tuple[float, float] = (0., 1.)
    clamped: bool = True
    ranged: bool = False
    secondary: tuple | None = None


def decode_graph(data):
    if not data or len(data) < HEADER_SIZE or data[2] or data[1] & ~(RANGED | CLAMPED | OPTIMIZED):
        return None
    for kind, (type_id, layout) in FIXED_GRAPHS.items():
        if type_id != data[0]:
            continue
        size, = struct.unpack_from('<I', data, 28)
        ranged = bool(data[1] & RANGED)
        count = 2 if ranged and kind in PAIRED_GRAPHS else 1
        if size != count * layout.size or len(data) < HEADER_SIZE + size:
            return None
        end = HEADER_SIZE + size
        trailer = len(data) - end
        if trailer != size and not (not trailer and data[1] & OPTIMIZED):
            return None
        output = struct.unpack_from('<2f', data, 4)
        if not all(map(isfinite, output)):
            return None
        graphs = []
        for index in range(count):
            offset = index * layout.size
            parameters = layout.unpack_from(data, HEADER_SIZE + offset)
            if trailer and layout.unpack_from(data, end + offset) != parameters:
                return None
            if (not all(map(isfinite, parameters)) or
                    kind == 'TRANSITION' and parameters[0] >= len(TRANSITIONS) or
                    kind == 'PERIODIC' and parameters[0] >= len(PERIODIC_FUNCTIONS)):
                return None
            graphs.append(parameters)
        secondary = graphs[1] if count == 2 else None
        return ScalarGraph(kind, graphs[0], output, bool(data[1] & CLAMPED), ranged, secondary)
    return None


def encode_graph(graph, original=None):
    previous = decode_graph(original)
    if previous == graph:
        return original
    if (len(graph.output) != 2 or
            not all(isfinite(v) and abs(v) <= FLOAT_MAX for v in (*graph.output, *graph.parameters, *(graph.secondary or ())))
            or abs(graph.output[1] - graph.output[0]) > FLOAT_MAX):
        raise ValueError('Enter finite values for the spawn falloff function.')
    type_id, layout = FIXED_GRAPHS[graph.kind]
    if (graph.secondary is not None) != (graph.ranged and graph.kind in PAIRED_GRAPHS):
        raise ValueError('A ranged falloff needs one graph at each range endpoint.')
    # Reach stores all runtime graphs first, followed by their editor copies.
    # Constant and identity carry just a header, including when RANGE is set.
    same_kind = previous is not None and previous.kind == graph.kind
    header = bytearray(original[:HEADER_SIZE]) if same_kind else bytearray(HEADER_SIZE)
    old_size = struct.unpack_from('<I', header, 28)[0]
    optimized = bool(same_kind and header[1] & OPTIMIZED and len(original) == HEADER_SIZE + old_size)
    header[0] = type_id
    header[1] = (CLAMPED if graph.clamped else 0) | (RANGED if graph.ranged else 0) | (OPTIMIZED if optimized else 0)
    struct.pack_into('<2f', header, 4, *graph.output)
    compact, editor = bytearray(), bytearray()
    endpoints = (graph.parameters,) if graph.secondary is None else (graph.parameters, graph.secondary)
    for index, parameters in enumerate(endpoints):
        if (graph.kind == 'TRANSITION' and (not parameters or parameters[0] not in range(len(TRANSITIONS))) or
                graph.kind == 'PERIODIC' and (not parameters or parameters[0] not in range(len(PERIODIC_FUNCTIONS)))):
            raise ValueError('Select a supported falloff shape.')
        block = bytearray(layout.pack(*parameters))
        editable = block.copy()
        if same_kind and graph.kind in {'TRANSITION', 'PERIODIC'}:
            # Retain the original padding of each graph; a new range endpoint
            # uses the primary graph as its template.
            offset = HEADER_SIZE + (index * layout.size if index < old_size // layout.size else 0)
            block[1:4] = original[offset+1:offset+4]
            if not optimized:
                editable[1:4] = original[offset+old_size+1:offset+old_size+4]
        compact.extend(block)
        if not optimized:
            editor.extend(editable)
    struct.pack_into('<I', header, 28, len(compact))
    return bytes(header + compact + editor)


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
    secondary: tuple[Segment, ...] | None = None


DEFAULT = Curve((Segment('LINEAR', ((0., 1.), (1., 0.))),))


def validate(curve, *, extended_handles=False):
    if (len(curve.output) != 2 or any(not isfinite(y) or abs(y) > FLOAT_MAX for y in curve.output)
            or abs(curve.output[1] - curve.output[0]) > FLOAT_MAX):
        raise ValueError('Enter a finite falloff output range.')
    if curve.secondary is None:
        validate_segments(curve.segments, extended_handles=extended_handles)
        return
    for slot, segments in enumerate((curve.segments, curve.secondary)):
        try:
            validate_segments(segments, extended_handles=extended_handles)
        except ValueError as exc:
            raise ValueError(f'Range {slot}: {exc}') from exc


def validate_segments(segments, *, extended_handles=False):
    if not 1 <= len(segments) <= LIMIT:
        raise ValueError('A spawn falloff curve needs one to four segments.')
    previous = None
    for segment in segments:
        points = segment.points
        if segment.kind not in KINDS or len(points) != (2 if segment.kind == 'LINEAR' else 4):
            raise ValueError('Incomplete falloff curve segment.')
        bounded = (points[0], points[-1]) if extended_handles else points
        if any(not 0. <= x <= 1. or not 0. <= y <= 1. for x, y in bounded):
            raise ValueError('Falloff positions and multipliers must be between zero and one.')
        start, end = points[0], points[-1]
        if previous is not None and start != previous:
            raise ValueError('Adjacent falloff curve segments must meet at a shared point.')
        if end[0] - start[0] < MIN_SPAN:
            raise ValueError('Falloff curve points must increase in distance.')
        if extended_handles:
            if any(not -FLOAT_MAX <= x <= FLOAT_MAX or not -FLOAT_MAX <= y <= FLOAT_MAX for x, y in points[1:-1]):
                raise ValueError('Falloff handles must contain finite coordinates.')
        elif any(not start[0] <= x <= end[0] for x, _ in points[1:-1]):
            raise ValueError('Falloff handles must lie within their segment’s distance range.')
        previous = end
    if segments[0].points[0][0] != 0. or previous[0] != 1.:
        raise ValueError('The falloff curve must cover the full distance from zero to one.')


def _slope(start, handle, precision):
    difference = handle[0] - start[0]
    return (handle[1] - start[1]) / difference if abs(difference) >= precision else 0.


def split_segment(segment, *, straighten=False):
    """Insert a midpoint. Reach's ordinary spline handles specify endpoint slopes."""
    start, end = segment.points[0], segment.points[-1]
    width = end[0] - start[0]
    if width / 2 < MIN_SPAN:
        raise ValueError('This segment is too short to split.')
    middle_x = (start[0] + end[0]) / 2
    if straighten or segment.kind == 'LINEAR':
        middle = (middle_x, (start[1] + end[1]) / 2)
        return (Segment('LINEAR', (start, middle), segment.smooth_left and not straighten),
                Segment('LINEAR', (middle, end), smooth_right=segment.smooth_right and not straighten))
    if segment.kind != 'SPLINE':
        raise ValueError('Choose Split into Straight Segments to replace a biased segment.')

    left = _slope(start, segment.points[1], .000001)
    right = _slope(end, segment.points[2], .000001)
    # Value and derivative of the cubic Hermite interpolant at t = 1/2.
    middle = (middle_x, (start[1] + end[1]) / 2 + width * (left - right) / 8)
    tangent = 1.5 * (end[1] - start[1]) / width - (left + right) / 4
    if not 0 <= middle[1] <= 1:
        raise ValueError('The spline midpoint lies outside the editable multiplier range. Use Split into Straight Segments to reshape it.')

    def handle(point, slope, sign):
        step = width / 6
        rise = sign * slope
        if rise:
            margin = 1 - point[1] if rise > 0 else point[1]
            step = min(step, margin / abs(rise))
            if step <= .000001:
                raise ValueError('These tangents cannot fit the split without changing the curve. Use Split into Straight Segments to reshape it.')
        return point[0] + sign * step, min(1., max(0., point[1] + rise * step))

    return (Segment('SPLINE', (start, handle(start, left, 1), handle(middle, tangent, -1), middle),
                    segment.smooth_left, True),
            Segment('SPLINE', (middle, handle(middle, tangent, 1), handle(end, right, -1), end),
                    True, segment.smooth_right))


def join_with_end_tangents(left, right):
    """Join two ordinary segments with the outgoing and incoming endpoint slopes."""
    if left.kind not in {'LINEAR', 'SPLINE'} or right.kind not in {'LINEAR', 'SPLINE'}:
        raise ValueError('Use a straight join to replace a biased spline.')
    start, end = left.points[0], right.points[-1]

    def linear_handle(endpoint, other):
        return tuple(a + (b - a) / 3 for a, b in zip(endpoint, other))

    outgoing = left.points[1] if left.kind == 'SPLINE' else linear_handle(start, left.points[-1])
    incoming = right.points[-2] if right.kind == 'SPLINE' else linear_handle(end, right.points[0])
    return Segment('SPLINE', (start, outgoing, incoming, end), left.smooth_left, right.smooth_right)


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


def _pack_segments(segments):
    compact = bytearray(struct.pack('<I', len(segments)))
    editor = bytearray(EDITOR_SIZE)
    struct.pack_into('<I', editor, 0, len(segments))
    for index, segment in enumerate(segments):
        kind = KINDS[segment.kind]
        last = index + 1 == len(segments)
        end_x = FLOAT_MAX if last else segment.points[-1][0]
        compact.extend(struct.pack('<B3xf', kind, end_x))
        values = _coefficients(segment)
        compact.extend(struct.pack(f'<{len(values)}f', *values))
        flat = tuple(value for point in segment.points for value in point)
        EDITOR_PART.pack_into(editor, 4 + index * EDITOR_PART.size, kind, segment.smooth_left,
                              segment.smooth_right, *flat, *(0.,) * (8 - len(flat)))
    return compact, editor


def _read_segments(data, offset, end, editor):
    if offset + 4 > end:
        return None
    compact_count, = struct.unpack_from('<I', data, offset)
    count, = struct.unpack_from('<I', data, editor)
    if count != compact_count or not 1 <= count <= LIMIT:
        return None
    segments = []
    offset += 4
    for index in range(count):
        kind, left, right, *flat = EDITOR_PART.unpack_from(data, editor + 4 + index * EDITOR_PART.size)
        name = BY_ID.get(kind)
        if name is None or left > 2 or right > 2:
            return None
        points = tuple(zip(flat[::2], flat[1::2]))[:(2 if name == 'LINEAR' else 4)]
        part = struct.Struct(f'<B3x{COEFFICIENTS[kind] + 1}f')
        if offset + part.size > end:
            return None
        compact_kind, end_x, *coefficients = part.unpack_from(data, offset)
        if (compact_kind != kind or not all(map(isfinite, coefficients)) or
                end_x != (FLOAT_MAX if index + 1 == count else points[-1][0])):
            return None
        offset += part.size
        segments.append(Segment(name, points, bool(left), bool(right)))
    return tuple(segments), offset


def _read_slots(data):
    if not data or len(data) < HEADER_SIZE or data[0] != MULTISPLINE or data[2] != 0:
        return None
    if data[1] & ~(CLAMPED | RANGED | OPTIMIZED):
        return None
    size, = struct.unpack_from('<I', data, 28)
    end = HEADER_SIZE + size
    count = 2 if data[1] & RANGED else 1
    if len(data) != end + count * EDITOR_SIZE:
        return None
    slots = []
    offset = HEADER_SIZE
    for i in range(count):
        editor = end + i * EDITOR_SIZE
        result = _read_segments(data, offset, end, editor)
        if result is None:
            return None
        segments, following = result
        slots.append((segments, data[offset:following], data[editor:editor + EDITOR_SIZE]))
        offset = following
    return slots if offset == end else None


def encode(curve, original=None, *, extended_handles=False):
    validate(curve, extended_handles=extended_handles)
    slots = _read_slots(original)
    header = bytearray(original[:HEADER_SIZE]) if slots else bytearray(HEADER_SIZE)
    header[0] = MULTISPLINE
    header[1] = ((header[1] & OPTIMIZED) | (CLAMPED if curve.clamped else 0)
                 | (RANGED if curve.secondary is not None else 0))
    struct.pack_into('<2f', header, 4, *curve.output)
    compact, editor = bytearray(), bytearray()
    endpoints = (curve.segments,) if curve.secondary is None else (curve.segments, curve.secondary)
    for index, segments in enumerate(endpoints):
        if slots and index < len(slots) and slots[index][0] == segments:
            _, runtime, authoring = slots[index]
        else:
            runtime, authoring = _pack_segments(segments)
        compact.extend(runtime)
        editor.extend(authoring)
    struct.pack_into('<I', header, 28, len(compact))
    return bytes(header + compact + editor)


def decode(data, *, extended_handles=False):
    """Return editable scalar segments, preserving other imported blobs as-is."""
    slots = _read_slots(data)
    if not slots:
        return None
    curve = Curve(slots[0][0], struct.unpack_from('<2f', data, 4), bool(data[1] & CLAMPED),
                  slots[1][0] if len(slots) == 2 else None)
    try:
        validate(curve, extended_handles=extended_handles)
    except ValueError:
        return None
    return curve
