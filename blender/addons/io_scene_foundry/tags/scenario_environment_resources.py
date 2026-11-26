"""Keep scenario and split palettes in one namespace when Sapien reloads them."""
from copy import deepcopy

from . import scenario_environment as env, scenario_clusters as clusters


def plan(before, desired, resource, mappings):
    """Authored rows form the prefix; preserve foreign rows and their meaning."""
    palettes, remaps = {}, {}
    foreign = {b: r for b, r in resource['clusters'].items() if b not in before['clusters']}
    for palette, old in resource['palettes'].items():
        owned = set(mappings[palette])
        rows = []
        for item in desired['palettes'][palette]:
            row = deepcopy(item)
            source = item.get('native', -1)
            row['native'] = mappings[palette][source] if 0 <= source < len(mappings[palette]) else -1
            rows.append(row)
        required = set(range(len(old))) - owned
        for record in foreign.values():
            for field, (_, category) in clusters.FIELDS.items():
                if category == palette:
                    required.update([record['default']] if field == clusters.DEFAULT_ACOUSTICS else record['fields'][field])
        indices = {}
        for index in sorted(required - {-1}):
            if not 0 <= index < len(old):
                raise ValueError('A resource-only BSP references a missing environment preset')
            # Reuse an unchanged row; a foreign BSP must not inherit an edit
            # made to a preset belonging to the current scenario.
            target = next((i for i, row in enumerate(rows) if row['fields'] == old[index]['fields']), None)
            if target is None:
                target = len(rows)
                rows.append(dict(deepcopy(old[index]), native=index))
            indices[index] = target
        if len(rows) > 128:
            raise ValueError('The cluster resource palette is full; its other BSP presets must be preserved')
        palettes[palette], remaps[palette] = rows, indices
    return palettes, remaps


def stage(before, desired, resource, catalog):
    original = env.snapshot(resource, split=True)
    mappings = {p: [clusters.palette_index(catalog, p, i) for i in range(len(rows))]
                for p, rows in before['palettes'].items()}
    palettes, remaps = plan(before, desired, original, mappings)
    count = 0
    for palette, rows in palettes.items():
        if [r['fields'] for r in rows] != [r['fields'] for r in original['palettes'][palette]]:
            env.resize_copy(resource, palette, rows, split=True)
            count += 1
    foreign = clusters.indexed_rows(resource, clusters.SPLIT)
    for bsp, record in original['clusters'].items():
        if bsp in before['clusters']:
            continue
        for field, (_, palette) in clusters.FIELDS.items():
            values = [record['default']] if field == clusters.DEFAULT_ACOUSTICS else record['fields'][field]
            for i, value in enumerate(values):
                mapped = remaps[palette][value] if value >= 0 else -1
                if mapped != value:
                    clusters.assignment_field(foreign[bsp], -1 if field == clusters.DEFAULT_ACOUSTICS else i, field).set(mapped)
                    count += 1
    return count
