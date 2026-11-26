"""Keep renderer palette slots stable while Blender compacts authored rows."""
from copy import deepcopy

from ..tags import scenario_environment as env, scenario_environment_references as refs


def materialize(initial, native, slots, wanted, *, first=False):
    cached = deepcopy(native['palettes'])
    maps = {p: {} for p in slots} if first else deepcopy(slots)
    indices = {}
    for palette, rows in wanted['palettes'].items():
        active = set()
        indices[palette] = []
        for row in rows:
            key = row['key']
            index = maps[palette].get(key)
            if index is None:
                # A reopened .blend retains UUIDs, while the freshly loaded
                # tag has ordinal identities. The first draft's saved row
                # indices establish the mapping; later edits use stable keys.
                source = row.get('native', -1)
                source = (slots[palette][initial['palettes'][palette][source]['key']]
                          if first and 0 <= source < len(initial['palettes'][palette]) else -1)
                if 0 <= source < len(cached[palette]) and source not in active:
                    index = source
                else:
                    index = len(cached[palette])
                    cached[palette].append(deepcopy(row))
                maps[palette][key] = index
            if index in active:
                raise ValueError('Two authored presets resolve to the same live slot; reload Live View')
            active.add(index)
            indices[palette].append(index)
            cached[palette][index] = deepcopy(row)
        # Inactive slots remain owned by their original key through undo.
        for i, row in enumerate(cached[palette]):
            row['key'] = f'native:{palette}:{i}'
    projected = refs.remap(wanted, indices)
    projected['palettes'] = cached
    try:
        env.validate(projected)
    except ValueError as exc:
        if 'is full' in str(exc):
            raise ValueError('The live environment cache is full; save and reload Live View to reclaim removed slots') from exc
        raise
    return projected, maps
