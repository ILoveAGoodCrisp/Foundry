"""Remove a preset and remap every authored palette reference together."""
from pathlib import Path

from . import scenario_environment as env, scenario_environment_references as refs
from . import scenario_environment_assignments as assignments
from . import scenario_clusters as clusters


def remove(model, palette, preset, replacement=''):
    env.validate(model)
    if 'references' not in model:
        raise ValueError('Reload Cluster Data before removing presets from an older Blender draft')
    index = assignments.preset_index(model, palette, preset)
    target = assignments.preset_index(model, palette, replacement) if replacement else -1
    if index == target:
        raise ValueError('Choose a different replacement preset')
    indices = {p: list(range(len(rows))) for p, rows in model['palettes'].items()}
    compact = lambda i: i-1 if i > index else i
    indices[palette] = [compact(target) if i == index else compact(i) for i in indices[palette]]
    result = refs.remap(model, indices)
    result['palettes'][palette].pop(index)
    env.validate(result)
    return result


def prepare(root, model, palette, preset, replacement=''):
    result = remove(model, palette, preset, replacement)
    index = assignments.preset_index(model, palette, preset)
    count = sum(not inherited for _, _, _, inherited in assignments.uses(model, palette, preset))
    count += len(refs.uses(model, palette, index))
    records, signatures = {}, {}
    for bsp, row in result['clusters'].items():
        if env.authored_record(row) == env.authored_record(model['clusters'][bsp]): continue
        path = Path(root)/bsp
        stamp = clusters.fingerprint(path)
        if row['stamp'] and row['stamp'] != stamp:
            raise ValueError(f'{Path(bsp).stem} changed since these edits; reload Cluster Data')
        row['stamp'] = stamp
        stat = path.stat()
        signatures[bsp] = stat.st_size, stat.st_mtime_ns
        records[bsp] = row
    for bsp, row in records.items():
        if clusters.fingerprint(Path(root)/bsp) != row['stamp']:
            raise ValueError('A compiled BSP changed while checking preset removal')
    return assignments.Batch(records, count, 0, signatures, result['references'], (palette, preset))
