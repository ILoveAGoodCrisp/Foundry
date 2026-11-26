"""Create and compact Reach AI zones without retargeting indexed references."""
import re

from .scenario_ai import block, value
from .scenario_markers import scenario_schema, field_name


def structural(changes):
    return any(set(change) & {'create', 'delete', 'name'} for change in changes.values())


def new_area(name, outline, bsp=-1):
    from .scenario_navigation import GENERATION_DEFAULTS
    return dict(name=name, outline=outline, points={}, manual_reference=-1, bsp=bsp,
                generation=GENERATION_DEFAULTS.copy(),
                properties={'vehicle area': False, 'turret deployment area': False, 'extrusion': 2., 'sink': .5})


def validate_name(name, others):
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,30}', name):
        raise ValueError('Use an AI name of up to 31 letters, digits or underscores, starting with a letter or underscore.')
    if name.casefold() in {n.casefold() for n in others}:
        raise ValueError(f'{name}: that name is already used here.')


def prepare(document, changes):
    """Append temporary rows before objective assignments are validated."""
    from .scenario_navigation import GENERATION_DEFAULTS, at, patch_outline, set_generation_settings
    zones = block(document.tag.root(), 'zones')
    for key, change in sorted(changes.items(), key=lambda item: tuple(map(int, item[0].split(':')))):
        if 'create' not in change:
            continue
        indices = tuple(map(int, key.split(':')))
        if len(indices) == 1:
            if indices[0] != len(zones) or len(zones) >= 128:
                raise ValueError('Invalid new AI zone or the 128-zone limit was reached.')
            zones.add()
            zones[indices[0]].field('name').set(change['create']['name'])
        elif len(indices) == 2:
            zone = at(zones, indices[0])
            areas = block(zone, 'areas')
            if indices[1] != len(areas) or len(areas) >= 128:
                raise ValueError('Invalid new AI area or the 128-area limit was reached.')
            settings = change['create']
            bsp = settings['bsp']
            if type(bsp) is not int or not -1 <= bsp < len(block(document.tag.root(), 'structure bsps')):
                raise ValueError('Choose a valid structure BSP for the new AI area.')
            area = areas[areas.add()]
            area.field('name').set(settings['name'])
            for name in ('manual reference frame', 'runtime reference frame', 'structure index', 'runtime starting index'):
                area.field(name).set(-1)
            area.field('bsp index').set(bsp)
            for name, number in (('extrusion', 2.), ('sink', .5)):
                area.field(name).set(number)
            set_generation_settings(area, GENERATION_DEFAULTS | settings.get('generation', {}))
            patch_outline(area, settings['outline'])
        else:
            raise ValueError('Invalid AI navigation identity.')


def validate_names(document, changes):
    zones = block(document.tag.root(), 'zones')
    def names(rows, prefix):
        kept = [(i, changes.get(prefix + str(i), {}), value(row, 'name')) for i, row in enumerate(rows)
                if not changes.get(prefix + str(i), {}).get('delete')]
        for index, change, original in kept:
            if 'name' in change or 'create' in change:
                name = change.get('name', original)
                validate_name(name, [c.get('name', n) for i, c, n in kept if i != index])
    names(zones, '')
    for zi, zone in enumerate(zones):
        if not changes.get(str(zi), {}).get('delete'):
            names(block(zone, 'areas'), f'{zi}:')


def compact(document, changes, point_indices):
    """Remove owned firing points and repair compound and simple references."""
    from .scenario_navigation import recount_firing_rows
    from .scenario_object_edits import remap_indices
    from .scenario_pathfinding import invalidate_task_connectivity
    root = document.tag.root()
    zones = block(root, 'zones')
    zone_map, area_maps = {}, {}
    for zi, zone in enumerate(zones):
        zone_map[zi] = -1 if changes.get(str(zi), {}).get('delete') else sum(v >= 0 for v in zone_map.values())
        mapping = area_maps[zi] = {}
        areas = block(zone, 'areas')
        for ai in range(len(areas)):
            mapping[ai] = (-1 if zone_map[zi] < 0 or changes.get(f'{zi}:{ai}', {}).get('delete')
                           else sum(v >= 0 for v in mapping.values()))
        if zone_map[zi] < 0 or all(i == n for i, n in mapping.items()):
            continue
        firing = block(zone, 'firing positions')
        retained = {}
        for pi in reversed(range(len(firing))):
            row = firing[pi]
            area = value(row, 'area')
            if mapping.get(area, area) < 0 and area >= 0:
                firing.delete(pi)
            else:
                retained[pi] = None
                if area in mapping:
                    row.field('area').set(mapping[area])
        retained = {old: str(new) for new, old in enumerate(sorted(retained))}
        previous = point_indices.get(zi, {str(i): str(i) for i in retained})
        point_indices[zi] = {key: retained[int(index)] for key, index in previous.items() if int(index) in retained}
        for ai in reversed(range(len(areas))):
            if mapping[ai] < 0:
                areas.delete(ai)
        recount_firing_rows(zone)
    changed = any(i != n for i, n in zone_map.items()) or any(i != n for m in area_maps.values() for i, n in m.items())
    if changed:
        schema = scenario_schema('reach')
        def visit(row, definition):
            if definition == 'user_hint_volume_avoidance_struct':
                zi, ai = value(row, 'zone_index'), value(row, 'area_index')
                zone = zone_map.get(zi, zi)
                area = area_maps.get(zi, {}).get(ai, ai) if zone >= 0 else -1
                row.field('zone_index').set(zone if area >= 0 else -1)
                row.field('area_index').set(area)
            for spec in schema['structs'][definition]['fields']:
                name = field_name(spec.get('name'))
                field = row.field(name) if name else None
                if field is None:
                    continue
                if spec['type'] == 'struct':
                    visit(field.as_struct(), spec['definition'])
                elif spec['type'] == 'block':
                    rows = field.as_block()
                    if spec['definition'] == 'zone_set_block':
                        for i in reversed(range(len(rows))):
                            link = rows[i]
                            zi, ai = value(link, 'zone'), value(link, 'area')
                            mapped = area_maps.get(zi, {}).get(ai, ai)
                            if zone_map.get(zi, zi) < 0 or mapped < 0 and ai >= 0:
                                rows.delete(i)
                            elif mapped != ai:
                                link.field('area').set(mapped)
                    else:
                        for child in rows:
                            visit(child, schema['blocks'][spec['definition']]['struct'])
                elif definition == 'combat_cue_payload_block_struct' and name == 'area':
                    # Runtime cue areas have no zone identity. Let Reach resolve them again.
                    field.set(-1)
        visit(root, schema['blocks'][schema['block']]['struct'])
        remap_indices(document, {'zone_block': zone_map})
        invalidate_task_connectivity(root)
        for zi in reversed(range(len(zones))):
            if zone_map[zi] < 0:
                zones.delete(zi)
    return zone_map, area_maps


def remap_key(key, zone_map, area_maps):
    indices = list(map(int, key.split(':')))
    zi = zone_map.get(indices[0], indices[0])
    if zi < 0:
        return None
    if len(indices) == 1:
        return str(zi)
    ai = area_maps.get(indices[0], {}).get(indices[1], indices[1])
    return f'{zi}:{ai}' if ai >= 0 else None
