"""Halo 3+ scenario placement poses, in render-model node order.

The two masks are contiguous at *bit* node_count, despite the allocation
being twice the size of a dword-padded mask. The signed-short stream is
interleaved per node: optional XYZW rotation, then optional XYZ translation.
These replace the model defaults; they are not rest-pose deltas.
"""
from dataclasses import dataclass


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
