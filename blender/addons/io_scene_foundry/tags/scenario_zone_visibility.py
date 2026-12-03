"""Serialize verified generated streaming data without copying native pointers."""
from dataclasses import replace
import struct
from .scenario_ai import block, value

PVS = 'zone set pvs'
AUDIO = 'zone set audibility'
FOG = 'planar fog visibility'
MAX_PVS_ROWS = 49


def with_sky_slots(generated, source, target):
    """Convert captured selectors into the slot order used by the destination tag."""
    from .scenario_skies import BSP_PVS, SKY_INDICES, SKY_MASK, verify_cluster_visibility

    destinations = {slot: index for index, slot in enumerate(target)}
    remap = {index: destinations.get(slot) for index, slot in enumerate(source) if destinations.get(slot) != index}
    if not remap:
        return generated
    mask, pvs, fog, audio = generated
    children = pvs.children.copy()
    bsps = []
    for bsp in children[(BSP_PVS,)]:
        nodes = bsp.children.copy()
        counts = tuple(len(nodes[(name,)]) for name in SKY_INDICES)
        masks = tuple(int.from_bytes(node.raw, 'little') for node in nodes[(SKY_MASK,)])
        verify_cluster_visibility(*counts, masks)
        for name in SKY_INDICES:
            converted = []
            for node in nodes[(name,)]:
                old, = node.raw
                index = remap.get(old, old)
                if index is None:
                    raise ValueError('Activate this zone set again after removing its sky slot.')
                converted.append(replace(node, raw=bytearray((index,))) if index != old else node)
            nodes[(name,)] = converted
        bsps.append(replace(bsp, children=nodes))
    children[(BSP_PVS,)] = bsps
    return mask, replace(pvs, children=children), fog, audio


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


def matching_pvs_slot(rows, mask):
    return next((i for i, r in enumerate(rows) if value(r, 'structure bsp mask') & 0xffffffff == mask), None)


def pvs_slot(rows, mask, *, zone_rows=None):
    index = matching_pvs_slot(rows, mask)
    if index is not None:
        return index
    if zone_rows is not None and len(rows) >= MAX_PVS_ROWS:
        used = {value(zone, 'pvs index') for zone in zone_rows}
        index = next((i for i in range(len(rows)) if i not in used), None)
        if index is None:
            raise ValueError('Every visibility entry is used. Remove an unused zone-set BSP combination before adding another.')
        return index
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
