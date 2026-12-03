"""Translate authored AI palette references to stable, shared native slots."""
from copy import deepcopy

from .object_transform import key
from .sapien_objective_tree import PendingEdit
from .sapien_palettes import AI_CATEGORIES, tag_path
from ..tags.scenario_ai_edits import CHOICES


POINT_FIELDS = {'character type': 'character', 'initial weapon': 'weapon',
                'initial secondary weapon': 'weapon', 'initial equipment': 'equipment', 'vehicle type': 'vehicle'}


def index(value, kind, source, target):
    if value == -1: return -1
    if type(value) is not int or not 0 <= value < len(source[kind]):
        raise PendingEdit(f'Choose a valid {kind} palette entry')
    path = key(source[kind][value])
    # Preserve duplicate/empty shipped slots when their index still matches.
    if value < len(target[kind]) and key(target[kind][value]) == path: return value
    try: return next(i for i, p in enumerate(target[kind]) if key(p) == path)
    except StopIteration: raise PendingEdit(f'The {kind} tag is not in the live palette: {path}') from None


def row(kind, value, source, target):
    result = deepcopy(value)
    for field, palette in POINT_FIELDS.items() if kind == 'point' else (('vehicle type', 'vehicle'),) if kind == 'cell' else ():
        result[field] = index(value[field], palette, source, target)
    if kind == 'cell':
        for name, (palette, _) in CHOICES.items():
            for entry in result['choices'].get(name, ()): entry['index'] = index(entry['index'], palette, source, target)
    return result


def state(value, target):
    result = deepcopy(value); source = value['palettes']
    for squad in result['squads']:
        for cell in squad['cells']:
            values = row('cell', dict(cell['fields'], choices=cell['choices']), source, target)
            cell['choices'] = values.pop('choices'); cell['fields'] = values
        for point in squad['points']: point['fields'] = row('point', point['fields'], source, target)
    result['palettes'] = deepcopy(target)
    return result


def requests(manager, palettes, updates, accepted):
    """New palette entries plus changed loadouts; leave omitted stock tags alone."""
    result = [(AI_CATEGORIES[kind], key(tag_path(path))) for kind, paths in palettes.items() for path in paths
              if path and key(path) not in manager.paths[AI_CATEGORIES[kind]]]
    projected = manager.ai_paths(manager.projected(result))
    native_rows = {identity: row(identity[0], value, palettes, projected) for identity, value in updates.items()}
    for identity, value in updates.items():
        if native_rows[identity] == accepted.get(identity): continue
        for palette, i in references(identity[0], value):
            if i >= 0 and palettes[palette][i]: result.append((AI_CATEGORIES[palette], palettes[palette][i]))
    return result, native_rows, projected


def references(kind, values):
    if kind == 'point':
        return [(palette, values[field]) for field, palette in POINT_FIELDS.items()]
    if kind == 'cell':
        return [('vehicle', values['vehicle type'])] + [
            (palette, entry['index']) for name, (palette, _) in CHOICES.items() for entry in values['choices'].get(name, ())]
    return ()
