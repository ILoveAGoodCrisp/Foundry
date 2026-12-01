"""Halo 3+ scenario placement poses, in render-model node order.

The two masks are contiguous at *bit* node_count, despite the allocation
being twice the size of a dword-padded mask. The signed-short stream is
interleaved per node: optional XYZW rotation, then optional XYZ translation.
These replace the model defaults; they are not rest-pose deltas.
"""
from dataclasses import dataclass
from math import isfinite


MAX_NODES = 255


@dataclass(frozen=True)
class ScenarioNodeOrientations:
    rotations: tuple[tuple[float, float, float, float] | None, ...]
    translations: tuple[tuple[float, float, float] | None, ...]

    @property
    def node_count(self):
        return len(self.rotations)


def decode_node_orientations(node_count, bit_vector, values):
    if node_count < 0:
        raise ValueError('Negative scenario pose node count')
    expected_bytes = ((node_count + 31) // 32) * 8
    if len(bit_vector) != expected_bytes:
        raise ValueError(f'Scenario pose mask has {len(bit_vector)} bytes; expected {expected_bytes}')

    def enabled(bit):
        return bool(bit_vector[bit // 8] & (1 << (bit % 8)))

    expected_values = sum(4 * enabled(i) + 3 * enabled(node_count + i) for i in range(node_count))
    if len(values) != expected_values:
        raise ValueError(f'Scenario pose has {len(values)} values; expected {expected_values}')
    if any(value < -32768 or value > 32767 for value in values):
        raise ValueError('Scenario pose values must be signed shorts')
    cursor = 0
    rotations, translations = [], []
    for i in range(node_count):
        rotation = translation = None
        if enabled(i):
            rotation = tuple(value / 32767.0 for value in values[cursor:cursor + 4])
            cursor += 4
        if enabled(node_count + i):
            # Native decoder: short * 15.0f / 32767.0f, in world units.
            translation = tuple(value * 15.0 / 32767.0 for value in values[cursor:cursor + 3])
            cursor += 3
        rotations.append(rotation)
        translations.append(translation)
    return ScenarioNodeOrientations(tuple(rotations), tuple(translations))


def encode_node_orientations(pose):
    """Pack sparse absolute node transforms in the scenario tag's stream order."""
    count = pose.node_count
    if not 0 <= count <= MAX_NODES or len(pose.translations) != count:
        raise ValueError('Scenario poses support up to 255 matching rotation and translation rows.')
    bits = bytearray(((count + 31) // 32) * 8)
    values = []

    def append(bit, components, size, scale):
        if len(components) != size or not all(isfinite(value) for value in components):
            raise ValueError('Every node transform must contain finite components.')
        words = [round(value * (32767 / scale)) for value in components]
        if any(not -32768 <= word <= 32767 for word in words):
            raise ValueError('Node translations must be within 15 world units of the parent.' if size == 3
                             else 'Node rotations must be normalized quaternions.')
        if size == 4 and not any(words):
            raise ValueError('Node rotations must be normalized quaternions.')
        bits[bit // 8] |= 1 << (bit % 8)
        values.extend(words)

    for index, (rotation, translation) in enumerate(zip(pose.rotations, pose.translations)):
        if rotation is not None:
            append(index, rotation, 4, 1.)
        if translation is not None:
            append(count + index, translation, 3, 15.)
    return bytes(bits), tuple(values)


def canonical(pose):
    if pose is None:
        return None
    mask, values = encode_node_orientations(pose)
    return decode_node_orientations(pose.node_count, mask, values) if values else None


def read_node_orientations(object_data):
    field = object_data.field('node orientations')
    if field is None or not len(field.as_block()):
        return None
    row = field.as_block()[0]
    count = row.field('node count').value
    if count == 0:
        return None
    return decode_node_orientations(count,
        bytes(element.field('data').value & 255 for element in row.field('bit vector').as_block()),
        [element.field('number').value for element in row.field('orientations').as_block()])


def write_node_orientations(object_data, pose):
    field = object_data.field('node orientations')
    if field is None:
        if pose is not None:
            raise ValueError('This scenario placement cannot store node orientations.')
        return
    mask, values = encode_node_orientations(pose) if pose is not None else (b'', ())
    rows = field.as_block()
    if not values:
        rows.clear()
        return
    if not len(rows):
        rows.add()
    row = rows[0]
    row.field('node count').set(pose.node_count)
    bits, words = row.field('bit vector').as_block(), row.field('orientations').as_block()
    bits.clear()
    words.clear()
    for value in mask:
        item = bits[bits.add()].field('data')
        item.set(value if item.type_name == 'byte integer' or value < 128 else value - 256)
    for value in values:
        words[words.add()].field('number').set(value)
