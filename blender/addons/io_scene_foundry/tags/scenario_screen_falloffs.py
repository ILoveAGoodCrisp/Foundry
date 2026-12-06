"""Reach screen-effect mappings and their expanded editor data."""
from functools import lru_cache
from math import isfinite
import struct

from . import scenario_spawn_curves as curves


FIELDS = ('distance falloff', 'time falloff', 'angle falloff', 'object falloff')
VARIABLES = ('Input Variable', 'Range Variable')
NATIVE_FLAG = 0x20
MAX_BYTES = 872
HEADER_SIZE = curves.HEADER_SIZE


def mapping(row, name):
    field = row.field(name)
    if field is None or (record := field.as_struct()) is None:
        return None, None
    wrapper = record.field('Mapping')
    data = wrapper.as_struct() if wrapper is not None else None
    data = data.field('data') if data is not None else None
    return record, data


@lru_cache(maxsize=64)
def editable_bytes(data):
    """Expose the active curves to the shared scalar codec.

    Retail screen effects retain an unused second editor spline and reserve
    bytes up to the maximum function size. Fixed graphs also carry inactive
    editor data beyond the runtime parameters and their active editor copy.
    """
    if not HEADER_SIZE <= len(data) <= MAX_BYTES:
        return b''
    size, = struct.unpack_from('<I', data, 28)
    end = HEADER_SIZE + size
    if end > len(data):
        return b''
    header = bytearray(data[:HEADER_SIZE])
    header[1] &= ~NATIVE_FLAG
    runtime = data[HEADER_SIZE:end]
    if header[0] == curves.MULTISPLINE:
        slots = 2 if header[1] & curves.RANGED else 1
        editable_end = end + slots * curves.EDITOR_SIZE
        if editable_end > len(data):
            return b''
        candidate = bytes(header) + runtime + data[end:editable_end]
        return candidate if curves.decode(candidate, extended_handles=True) is not None else b''
    if header[0] in {kind for kind, _ in curves.FIXED_GRAPHS.values()}:
        candidate = bytes(header) + runtime + data[end:end + size]
        return candidate if curves.decode_graph(candidate) is not None else b''
    return b''


def encode(graph, original):
    base = editable_bytes(original)
    if isinstance(graph, curves.Curve):
        edited = curves.encode(graph, base, extended_handles=True)
    else:
        edited = curves.encode_graph(graph, base)
    if base and edited == base:
        return original
    if not base:
        return edited
    result = bytearray(edited)
    result[1] |= original[1] & NATIVE_FLAG
    if edited[0] != base[0]:
        result[12:28] = original[12:28]
        return bytes(result)
    tail = original[len(base):]
    if original[0] == curves.MULTISPLINE and len(original) == MAX_BYTES:
        was_ranged = bool(base[1] & curves.RANGED)
        is_ranged = bool(result[1] & curves.RANGED)
        if is_ranged and not was_ranged:
            tail = tail[curves.EDITOR_SIZE:]
        elif was_ranged and not is_ranged:
            tail = base[-curves.EDITOR_SIZE:] + tail
        room = MAX_BYTES - len(result)
        if room < 0 or any(byte not in (0, 0xcd) for byte in tail[room:]):
            raise ValueError('This curve change would overwrite retained screen-effect editor data.')
        result.extend(tail[:room].ljust(room, tail[-1:] or b'\0'))
    else:
        result.extend(tail)
    if len(result) > MAX_BYTES:
        raise ValueError('This curve exceeds Reach’s screen-effect mapping size.')
    return bytes(result)


def describe(data):
    if not data:
        return 'Default'
    editable = editable_bytes(data)
    if curve := curves.decode(editable, extended_handles=True):
        count = len(curve.segments)
        return f'Custom curve · {count} {"segment" if count == 1 else "segments"}'
    if graph := curves.decode_graph(editable):
        return f'{graph.kind.title()} · {graph.output[0]:.3g} to {graph.output[1]:.3g}'
    return 'Imported curve'


def checked_data(api, value):
    if not isinstance(value, str) or len(value) > MAX_BYTES * 2:
        raise ValueError('Invalid screen-effect mapping.')
    try:
        data = bytes.fromhex(value)
    except ValueError as exc:
        raise ValueError('Invalid screen-effect mapping.') from exc
    if data:
        if not editable_bytes(data):
            raise ValueError('Unsupported screen-effect curve.')
        try:
            evaluator = api.TagFunctionEditor(data)
            if not all(isfinite(evaluator.evaluate(i / 16, endpoint)) for endpoint in (0., 1.) for i in range(17)):
                raise ValueError('Non-finite screen-effect mapping.')
        except (api.BlamTagsError, RuntimeError, OverflowError, ValueError) as exc:
            raise ValueError('The tag library could not evaluate this screen-effect curve.') from exc
    return data.hex()
