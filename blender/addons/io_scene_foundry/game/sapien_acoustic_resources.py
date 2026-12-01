"""Verify Reach's linked acoustic data against the initial live scenario."""
from copy import deepcopy
import struct

from .sapien_objective_tree import PendingEdit
from ..tags import scenario_acoustics as acoustics, scenario_clusters as clusters
from ..tags.scenario_environment_references import FIELDS
from ..tags.scenario_resource_layout import linked_object_resource


PALETTE = acoustics.PALETTE
SHAPES = {
    acoustics.SECTORS: ('points', 'top plane', 'bottom plane', 'height', 'sink'),
    acoustics.TRANSITIONS: (*acoustics.VECTORS, *acoustics.SCALARS),
}


def linked(document, loaded_presets):
    resource = linked_object_resource(document, 'SOUND')
    if resource is None:
        return {}
    root = resource.root()
    names = tuple(row['fields']['name'] for row in loaded_presets)
    slots = acoustics.preset_slots(acoustics.preset_names(root), names)

    syntax = acoustics.snapshot_rows(root)
    result = {}
    for block in acoustics.BLOCKS:
        bound = []
        for row in clusters.block(root, block):
            refs = {}
            for field in FIELDS[block]:
                index = row.field(field).value
                if index not in slots:
                    raise PendingEdit(f'{path.name} has an invalid {field} preset index.')
                refs[field] = slots[index]
            bound.append(refs)
        result[block] = syntax[block], bound
    return result


def native_row(block, raw, points):
    if block == acoustics.SECTORS:
        values = struct.unpack_from('<8fhh2f', raw, 12)
        return {
            'points': points, 'top plane': list(values[:4]), 'bottom plane': list(values[4:8]),
            'folder': values[9], 'height': values[10], 'sink': values[11],
        }
    vectors = struct.unpack_from('<9f', raw)
    row = {name: list(vectors[i:i+3]) for name, i in zip(acoustics.VECTORS, (0, 3, 6))}
    row.update(zip(acoustics.SCALARS, struct.unpack_from('<4f', raw, 36)))
    row['folder'] = struct.unpack_from('<h', raw, 64)[0]
    for side in range(2):
        sector, bsp, cluster = struct.unpack_from('<hBB', raw, 56+4*side)
        row[f'location {side}'] = [sector, bsp if bsp != 255 else -1, cluster if cluster != 255 else -1]
    return row


def match(block, candidate, rows, refs):
    shapes, selectors = candidate
    return (selectors == refs and len(shapes) == len(rows) and
            all(all(a[field] == b[field] for field in SHAPES[block]) for a, b in zip(shapes, rows)))


def preserve(initial, loaded, authored, desired):
    """Retain the loader's acoustic projection through unrelated edits and undo."""
    old_palette = initial['palettes'][PALETTE]
    new_palette = desired['palettes'][PALETTE]
    for block in acoustics.BLOCKS:
        if acoustics.authored(authored['acoustics'][block]) != acoustics.authored(initial['acoustics'][block]):
            return
        original = initial['references'][block]
        projected = desired['references'][block]
        if len(original) != len(projected):
            return
        for before, after in zip(original, projected):
            for name, index in before.items():
                slot = after[name]
                if index == slot == -1:
                    continue
                if not (0 <= index < len(old_palette) and 0 <= slot < len(new_palette)
                        and old_palette[index]['fields'] == new_palette[slot]['fields']):
                    return
    for block in acoustics.BLOCKS:
        desired['acoustics'][block] = deepcopy(loaded['acoustics'][block])
        desired['references'][block] = deepcopy(loaded['references'][block])
