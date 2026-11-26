"""Reject incomplete Halo 3/ODST particle imports, including zero-exit failures."""
import math

from ..exceptions import ExportCancelled
from ..tags.backend import TagDocument


def validate_geometry(meshes, variants, children):
    if len(meshes) != len(children):
        raise ValueError(f'expected {len(children)} compiled particle meshes')
    for mesh in meshes:
        positions = mesh.get('positions', ())
        indices = mesh.get('indices', ())
        if not positions or len(indices) < 3 or len(indices) % 3:
            raise ValueError('empty or incomplete particle geometry')
        if any(len(p) != 3 or any(not math.isfinite(v) for v in p) for p in positions):
            raise ValueError('invalid particle positions')
        if any(not isinstance(i, int) or not 0 <= i < len(positions) for i in indices):
            raise ValueError('invalid particle vertex index')
    # The first GPU row holds the variant count and largest variant's stream length.
    # Remaining rows hold inclusive start/end offsets for each JMI child.
    if (len(variants) != len(children) + 1 or any(len(row) != 4 for row in variants)
            or variants[0][0] != len(children)):
        raise ValueError(f'expected {len(children)} compiled particle variants')
    size = variants[0][1]
    if not math.isfinite(size) or size < 3 or size != int(size):
        raise ValueError('invalid particle stream length')
    previous = -1
    for child, row in zip(children, variants[1:]):
        start, end = row[:2]
        if (not math.isfinite(start) or not math.isfinite(end)
                or start != int(start) or end != int(end)
                or start != previous + 1 or end - start < 2 or end - start + 1 > size):
            raise ValueError(f'empty or invalid compiled particle variant {child!r}')
        previous = end


def validate_output(path, tags_root, game, children):
    try:
        with TagDocument(path, tags_root=tags_root, game=game, must_exist=True) as tag:
            gpu = tag.required_field(tag.tag.root(), 'm_gpu_data').as_struct()
            variants = [tuple(tag.value(value, 'runtime gpu_real')
                              for value in tag.required_field(row, 'runtime m_count').as_array())
                        for row in tag.block(gpu, 'm_variants')]
            validate_geometry(tag.tag.particle_meshes('particle'), variants, children)
    except (OSError, ValueError, RuntimeError) as error:
        raise ExportCancelled(f'Tool did not produce the requested particle geometry: {error}') from error
