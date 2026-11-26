"""Serialize verified generated streaming data without copying native pointers."""
import struct
from .scenario_ai import block, value

PVS = 'zone set pvs'
AUDIO = 'zone set audibility'
FOG = 'planar fog visibility'
MAX_PVS_ROWS = 49


def fill(row, node, layout):
    from ..game.sapien_ai_tree import fields, tag_field
    for path, at, size, spec in fields(layout, node.definition):
        kind = spec['type']
        if kind in {'pad', 'skip', 'useless_pad', 'terminator', 'custom', 'explanation'}:continue
        field = tag_field(row, path)
        if kind == 'block':
            target = field.as_block();target.clear()
            for child in node.children[path]:fill(target[target.add()], child, layout)
        elif kind in {'real', 'angle'}:field.set(struct.unpack_from('<f', node.raw, at)[0])
        elif kind == 'real_bounds':field.set(type(field.value)(*struct.unpack_from('<2f', node.raw, at)))
        elif kind in {'char_integer', 'short_integer', 'long_integer', 'int64_integer'} or kind.endswith('block_index'):
            field.set(int.from_bytes(node.raw[at:at+size], 'little', signed=True))
        elif kind.endswith('flags'):
            mask = int.from_bytes(node.raw[at:at+size], 'little')
            # Named flags have a dedicated API; block flags take the bitvector.
            if kind.endswith('block_flags'):field.set(mask)
            else:
                for i, name in enumerate(field.flag_names()):field.set_flag(name, bool(mask & (1 << i)))
        else:raise ValueError(f'Unsupported generated zone data: {kind}. The tag was not saved.')


def compiled_checksums(doc, mask):
    checksums = {}
    bsps = block(doc.tag.root(), 'structure bsps')
    if mask >> len(bsps):
        raise ValueError('Generated visibility includes a missing structure BSP.')
    for i, bsp in enumerate(bsps):
        if not mask & (1 << i):
            continue
        ref = doc.reference(bsp, 'structure bsp')
        if ref is None:
            raise ValueError('Generated visibility includes an unassigned structure BSP.')
        try:
            compiled = doc.api.TagFile.read(doc.tags_root/ref.RelativePathWithExtension)
            checksums[i] = value(compiled.root(), 'import info checksum') & 0xffffffff
        except (OSError, ValueError, RuntimeError, doc.api.BlamTagsError) as exc:
            raise ValueError(f'Cannot verify the compiled BSP for generated visibility: {ref.RelativePathWithExtension}') from exc
    return checksums


def verify_checksums(mask, checksums, actual):
    selected = tuple(actual[i] for i in range(mask.bit_length()) if mask & (1 << i))
    if len(checksums) != len(selected):
        raise ValueError('Generated visibility has an incorrect number of BSP checksums.')
    if checksums != selected:
        raise ValueError('A compiled BSP changed after visibility generation. Rebuild the visibility data.')


def pvs_slot(rows, mask, *, zone_rows=None):
    index = next((i for i, r in enumerate(rows) if value(r, 'structure bsp mask') & 0xffffffff == mask), None)
    if index is not None:
        return index
    if zone_rows is not None and len(rows) >= MAX_PVS_ROWS:
        used = {value(zone, 'pvs index') for zone in zone_rows}
        return next(i for i in range(len(rows)) if i not in used)
    return rows.add()


def install(doc, zone, generated):
    from ..game.sapien_objective_tree import Layout
    layout = Layout();mask, pvs, fog, audio = generated
    if value(zone, 'bsp zone flags') & 0xffffffff != mask or struct.unpack_from('<I', pvs.raw)[0] != mask:
        raise ValueError('Generated visibility belongs to another BSP combination.')
    if struct.unpack_from('<h', pvs.raw, 4)[0] != 11:raise ValueError('Zone visibility generation has not finished.')
    verify_checksums(mask, tuple(struct.unpack('<I', r.raw)[0] for r in pvs.children[('bsp checksums',)]),
                     compiled_checksums(doc, mask))
    rows = block(doc.tag.root(), PVS)
    index = pvs_slot(rows, mask)
    fill(rows[index], pvs, layout);zone.field('pvs index').set(index)
    target = block(zone, FOG);target.clear()
    for node in fog:fill(target[target.add()], node, layout)
    if audio is None:zone.field('audibility index').set(-1)
    else:
        target = block(doc.tag.root(), AUDIO)
        index = target.add();fill(target[index], audio, layout);zone.field('audibility index').set(index)
