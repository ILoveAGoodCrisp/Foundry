"""Reach squad/cell authoring with stable draft keys and native row preservation."""
from dataclasses import dataclass
from hashlib import sha256
import json
from math import isfinite
import re
from struct import Struct

from .scenario_ai import block, struct, value, authoring_restriction, valid_placement_name
from .scenario_markers import scenario_schema, block_definition
from .scenario_resources import _fingerprint
from .scenario_object_edits import remap_indices, equal, rotation_equal
from . import scenario_reference_frames as reference_frames
from .scenario_reference_frames import DRAFT_FRAME, draft_frame, draft_selector

PALETTES = {'character': ('character palette', 'reference', 'character'),
            'weapon': ('weapon palette', 'name', 'weapon'), 'vehicle': ('vehicle palette', 'name', 'vehicle'),
            'equipment': ('equipment palette', 'name', 'equipment')}
SQUAD_FIELDS = ('name', 'team', 'initial zone', 'initial objective', 'initial task')
CELL_BEHAVIOUR = {'activity name': '', 'movement set': ''}
POINT_BEHAVIOUR = {**CELL_BEHAVIOUR, 'voice designator': '', 'initial movement distance': 0., 'initial movement mode': 0}
CELL_FIELDS = ('name', 'normal diff count', 'vehicle type', 'vehicle variant', 'Placement script', 'grenade type', *CELL_BEHAVIOUR)
POINT_FIELDS = ('name', 'character type', 'initial weapon', 'initial secondary weapon', 'initial equipment',
                'vehicle type', 'seat type', 'structure bsp', 'placement script', 'actor variant name', 'vehicle variant name',
                'grenade type', *POINT_BEHAVIOUR)
FORMATION_FIELDS = ('name', 'formation', 'initial movement distance', 'initial movement mode',
                    'placement script', 'activity name', 'movement set')
CHOICES = {'character type': ('character', 'character type'), 'initial weapon': ('weapon', 'weapon type'),
           'initial secondary weapon': ('weapon', 'weapon type'), 'initial equipment': ('equipment', 'equipment type')}
EQUIPMENT = 'initial equipment'
# All difficulties, unrestricted Firefight rounds and sets.
DEFAULT_CONDITIONS = '0f00' + '00' * 10
CONDITIONS = Struct('<H2s4h')


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False)


def revision(document):
    root = document.tag.root()
    return sha256(b''.join(_fingerprint(root.field(name)) for name in
        ('squads', 'squad groups', *(p[0] for p in PALETTES.values())))).hexdigest()


def scalar(row, name):
    field = row.field(name)
    options = field.options() if field is not None else None
    return options.current if options is not None and not options.is_flags else value(row, name)


def grenade_types():
    return scenario_schema('reach')['enums_flags']['global_ai_grenade_type_enum']['options']


def weighted_choices(cell):
    return {name: [dict(index=value(row, field), chance=value(row, 'chance'),
                        conditions=bytes(struct(row, 'place on').raw).hex()) for row in block(cell, name)]
            for name, (_, field) in CHOICES.items()}


def condition_fields(encoded):
    if not isinstance(encoded, str) or not re.fullmatch(r'[0-9a-fA-F]{24}', encoded):
        raise ValueError('The AI spawn conditions are invalid. Reload the cell.')
    return CONDITIONS.unpack(bytes.fromhex(encoded))


def edited_conditions(original, difficulties, rounds, sets):
    flags, padding, *_ = condition_fields(original)
    mask = sum(1 << bit for bit, enabled in enumerate(difficulties) if enabled)
    return CONDITIONS.pack(flags & ~15 | mask, padding, *rounds, *sets).hex()


def condition_template(raw):
    flags, padding, *_ = CONDITIONS.unpack(raw)
    return flags & ~15, padding


def set_conditions(row, encoded):
    place = struct(row, 'place on')
    if bytes(place.raw).hex() == encoded:
        return
    flags, _, *bounds = condition_fields(encoded)
    field = place.field('difficulty flags')
    for bit, name, _ in field.options().flags:
        field.set_flag(name, bool(flags & (1 << bit)))
    for name, ends in (('round range', bounds[:2]), ('set range', bounds[2:])):
        field = place.field(name)
        field.set(type(field.value)(*ends))


def saved_loadouts(document):
    result = {}
    for si, squad in enumerate(block(document.tag.root(), 'squads')):
        for kind, rows in (('points', block(squad, 'spawn points')),
                           ('designer', block(struct(squad, 'designer'), 'cells')),
                           ('templated', block(struct(squad, 'templated'), 'cells'))):
            for index, row in enumerate(rows):
                behaviour = POINT_BEHAVIOUR if kind == 'points' else CELL_BEHAVIOUR
                result[si, kind, index] = (scalar(row, 'grenade type'), weighted_choices(row) if kind != 'points' else {},
                                           {name: scalar(row, name) for name in behaviour})
    return result


def validate_grenade(row, previous):
    grenade = row['fields'].get('grenade type')
    if grenade is not None and (previous is None or grenade != previous['fields'].get('grenade type')):
        if type(grenade) is not int or not 0 <= grenade < len(grenade_types()):
            raise ValueError('Choose a Reach grenade type.')


def validate_spawn_behaviour(fields, previous, defaults):
    for name in defaults:
        if name not in fields or name in previous and fields[name] == previous[name]:
            continue
        value = fields[name]
        if name == 'initial movement distance':
            if type(value) not in (float, int) or not isfinite(value) or abs(value) > 3.4028234663852886e38:
                raise ValueError('Enter a finite initial movement distance in world units.')
        elif name == 'initial movement mode':
            modes = scenario_schema('reach')['enums_flags']['actor_movement_modes']['options']
            if type(value) is not int or not 0 <= value < len(modes):
                raise ValueError('Choose a Reach initial movement mode.')
        elif not isinstance(value, str) or len(value) > 127 or any(not ' ' <= c <= '~' for c in value):
            raise ValueError(f'{name.title()} accepts up to 127 printable ASCII characters.')


def all_difficulties(row):
    field = struct(row, 'place on').field('difficulty flags')
    for _, name, _ in field.options().flags:
        field.set_flag(name, True)


def new_formation(key, name, position=(0., 0., 0.)):
    fields = dict.fromkeys(FORMATION_FIELDS, '')
    fields.update(name=name, **{'initial movement distance': 0., 'initial movement mode': 0})
    return dict(key=key, native=-1, fields=fields, position=list(position), rotation=[0., 0., 0.],
                frame=-1, conditions=DEFAULT_CONDITIONS)


def pose_binding(table, index, bsp):
    if not 0 <= index < len(table) or bsp < -1:
        return None
    frame = table[index]
    try:
        frame.validate_new()
    except ValueError:
        return None
    return [index, bsp, frame.pack().hex()]


def saved_pose_binding(document, row, table, index=None):
    if index is None:
        index = value(row, 'reference frame', -1)
    if not 0 <= index < len(table):
        return None
    bsp = value(row, 'structure bsp', -1)
    anchor = table[index].object_id
    required = ([bsp] if bsp != -1 else []) + ([anchor.origin_bsp] if anchor.source == 0 else [])
    if required:
        bsps = document.block(document.tag.root(), 'structure bsps')
        if any(not 0 <= i < len(bsps) or document.reference(bsps[i], 'structure bsp') is None for i in required):
            return None
    return pose_binding(table, index, bsp)


def add_pose_binding(item, row, table, document):
    binding = saved_pose_binding(document, row, table)
    if binding is not None:
        item['pose_frame'] = binding
    return item


def spawn_frame(item):
    binding = item.get('pose_frame')
    return item.get('frame', binding[0] if binding else -1)


def draft_frame_rows(state):
    for squad in state['squads']:
        for family in ('points', 'formations'):
            for row in squad.get(family, ()):
                frame = draft_frame(spawn_frame(row))
                if frame is not None:
                    binding = row.get('pose_frame')
                    if not binding or len(binding) != 3 or binding[0] != row['frame'] or binding[2] != frame.pack().hex():
                        raise ValueError('The draft spawn frame does not match its object node.')
                    yield row, frame


def resolve_draft_frames(document, state):
    rows = list(draft_frame_rows(state))
    if rows:
        frames = tuple(dict.fromkeys(frame for _, frame in rows))
        reference_frames.validate_placement_nodes(document, frames)
        current = reference_frames.catalog(document)
        additions = tuple(frame for frame in frames if frame not in current)
        table = reference_frames.write_tail(document, current, current + additions) if additions else current
        for row, frame in rows:
            row['frame'] = row['pose_frame'][0] = table.index(frame)


def validate_pose(item):
    if any(len(item[k]) != 3 or any(type(v) not in (float, int) or not isfinite(v) or abs(v) >= 1e10
                                    for v in item[k]) for k in ('position', 'rotation')):
        raise ValueError('Enter a finite spawn position and orientation within Reach’s coordinate range.')


def write_pose(document, row, item, table, original=None):
    position = list(value(row, 'position').to_array())
    facing = value(row, 'facing (yaw, pitch)')
    rotation = [facing.yaw, facing.pitch, value(row, 'roll')]
    index = value(row, 'reference frame', -1)
    target = item.get('frame', index)
    if type(target) is not int or target < -1:
        raise ValueError('Choose a saved spawn reference frame or World.')
    if 'frame' in item and target == -1 and item.get('pose_frame') is not None:
        raise ValueError('A world-space spawn cannot retain a local pose binding.')
    if target != index:
        if index >= 0 and (not original or not original.get('pose_frame')
                           or original['pose_frame'] != saved_pose_binding(document, row, table)):
            raise ValueError('The original spawn reference frame changed. Reload AI placements.')
        binding = saved_pose_binding(document, row, table, target) if target >= 0 else None
        if (target >= 0 and binding is None) or binding != item.get('pose_frame'):
            raise ValueError('The target spawn reference frame or BSP changed. Reload AI placements.')
        validate_pose(item)
        document._set_value(row, 'reference frame', target)
    elif position == item['position'] and rotation == item['rotation'] and not (index >= 0 and item.get('native', 0) < 0):
        return
    elif index >= 0 or item.get('pose_frame') is not None:
        binding = saved_pose_binding(document, row, table)
        if not binding or binding != item.get('pose_frame'):
            raise ValueError('The local pose belongs to a different or missing reference frame. Reload AI placements.')
    validate_pose(item)
    for label, old, new in (('position', position, item['position']), ('facing (yaw, pitch)', rotation[:2], item['rotation'][:2])):
        if old != new:
            field = row.field(label)
            field.set(type(field.value)(*new))
    if rotation[2] != item['rotation'][2]:
        document._set_value(row, 'roll', item['rotation'][2])


def formation_rows(squad_tag_row, squad_index, table=(), document=None):
    rows = []
    for i, row in enumerate(block(squad_tag_row, 'spawn formations')):
        facing = value(row, 'facing (yaw, pitch)')
        rows.append(add_pose_binding(dict(key=f'f:{squad_index}:{i}', native=i, fields={n: scalar(row, n) for n in FORMATION_FIELDS},
                         position=list(value(row, 'position').to_array()), rotation=[facing.yaw, facing.pitch, value(row, 'roll')],
                         frame=value(row, 'reference frame'), conditions=bytes(struct(row, 'place on').raw).hex()), row, table, document))
    return rows


def recover_formation_rows(document, *states):
    squads = block(document.tag.root(), 'squads')
    for state in states:
        for squad in state['squads']:
            if 'formations' in squad:
                continue
            origin = squad.get('template', squad['native'])
            if not -1 <= origin < len(squads):
                raise ValueError('The original squad for these spawn formations is missing. Reload AI placements.')
            rows = formation_rows(squads[origin], origin) if origin >= 0 else []
            if squad['native'] < 0:
                for i, row in enumerate(rows):
                    row.update(key=f"f:{squad['key']}:{i}", native=-1, template=i)
            squad['formations'] = rows


def validate_formations(squad, originals, identities):
    schema = scenario_schema('reach')
    if len(squad['formations']) > schema['blocks']['spawn_formation_block']['max_count']:
        raise ValueError('A Reach squad can have at most eight spawn formations.')
    for form in squad['formations']:
        key = form['key']
        if not key or key in identities:
            raise ValueError('Each AI formation needs a unique draft identity.')
        identities.add(key)
        index = form.get('template', form['native'])
        if type(index) is not int or not -1 <= index < len(originals):
            raise ValueError('The original spawn formation is missing. Reload AI placements.')
        old = originals[index] if index >= 0 else new_formation(key, '')
        if form['frame'] != old['frame'] and form['frame'] != -1 and not form.get('pose_frame'):
            raise ValueError('Choose a valid formation reference frame.')
        if any(len(form[field]) != 3 or not all(type(v) in (float, int) and isfinite(v) for v in form[field])
               for field in ('position', 'rotation')):
            raise ValueError('A formation needs a finite position and rotation.')
        condition_fields(form['conditions'])
        if condition_template(bytes.fromhex(form['conditions'])) != condition_template(bytes.fromhex(old['conditions'])):
            raise ValueError('The reserved bytes in a formation’s spawn conditions must remain unchanged.')
        fields = form['fields']
        if set(fields) != set(FORMATION_FIELDS):
            raise ValueError('The formation settings are incomplete. Reload AI placements.')
        if type(fields['initial movement distance']) not in (float, int) or not isfinite(fields['initial movement distance']):
            raise ValueError('A formation needs a finite initial movement distance.')
        mode = fields['initial movement mode']
        if mode != old['fields']['initial movement mode'] and (type(mode) is not int or not 0 <= mode < len(schema['enums_flags']['actor_movement_modes']['options'])):
            raise ValueError('Choose a Reach formation movement mode.')
        if any(not isinstance(fields[name], str) or '\x00' in fields[name] for name in FORMATION_FIELDS
               if name not in ('initial movement distance', 'initial movement mode')):
            raise ValueError('Formation names and script settings must be text.')


def validate_spawn_names(squad, original):
    # HaloScript addresses both families as squad/name. Retain a shipped
    # ambiguity only for the same rows under the same spelling.
    def names(rows):
        return {r['key']: r['fields']['name'].casefold() for r in rows if r['fields']['name']}

    points, formations = names(squad['points']), names(squad.get('formations', ()))
    shared = set(points.values()).intersection(formations.values())
    if shared:
        for current, family in ((points, 'points'), (formations, 'formations')):
            previous = names(original.get(family, ())) if original else {}
            for key, name in current.items():
                if name in shared and previous.get(key) != name:
                    raise ValueError(f'{name}: starting points and formations in the same squad must have distinct names.')


def write_formations(document, squad_row, forms, originals, si, bindings, table):
    bindings.update({form['key']: ('FORMATION', si, i) for i, form in enumerate(forms)})
    if forms == originals:
        return
    rows = block(squad_row(), 'spawn formations')
    copies = [rows.snapshot(i) for i in range(len(rows))]
    rows.clear()
    for i, form in enumerate(forms):
        origin = form.get('template', form['native'])
        rows = block(squad_row(), 'spawn formations')
        index = rows.paste(len(rows), copies[origin]) if origin >= 0 else rows.add()
        row = rows[index]
        old = originals[origin] if origin >= 0 else None
        for name, data in form['fields'].items():
            if old is None or data != old['fields'][name]:
                document._set_value(row, name, data)
        if old is None:
            for name in ('reference frame', 'structure bsp', 'point set'):
                document._set_value(row, name, -1)
        if old is None or form['fields']['placement script'] != old['fields']['placement script']:
            document._set_value(row, 'placement script index', -1)
        write_pose(document, row, form, table, old)
        set_conditions(row, form['conditions'])


def snapshot(document):
    root = document.tag.root()
    table = reference_frames.catalog(document)
    groups = [dict(key=f'g:{i}', native=i, name=value(row, 'name'),
                   parent=f'g:{value(row, "parent")}' if value(row, 'parent') >= 0 else '',
                   objective=value(row, 'initial objective')) for i, row in enumerate(block(root, 'squad groups'))]
    squads = []
    for si, row in enumerate(block(root, 'squads')):
        branch = 'designer' if len(block(struct(row, 'designer'), 'cells')) else 'templated' if len(block(struct(row, 'templated'), 'cells')) else 'designer'
        cells = []
        for ci, cell in enumerate(block(struct(row, branch), 'cells')):
            choices = weighted_choices(cell)
            cells.append(dict(key=f'c:{si}:{ci}', native=ci, fields={n: scalar(cell, n) for n in CELL_FIELDS}, choices=choices))
        points = []
        for pi, point in enumerate(block(row, 'spawn points')):
            facing = value(point, 'facing (yaw, pitch)')
            points.append(add_pose_binding(dict(key=f'p:{si}:{pi}', native=pi, frame=value(point, 'reference frame', -1),
                cell=cells[value(point, 'cell')]['key'] if 0 <= value(point, 'cell') < len(cells) else '',
                fields={n: scalar(point, n) for n in POINT_FIELDS}, position=list(value(point, 'position').to_array()),
                rotation=[facing.yaw, facing.pitch, value(point, 'roll')]), point, table, document))
        squads.append(dict(key=f's:{si}', native=si, parent=f'g:{value(row, "parent")}' if value(row, 'parent') >= 0 else '',
                           branch=branch, fields={n: scalar(row, n) for n in SQUAD_FIELDS}, cells=cells, points=points,
                           formations=formation_rows(row, si, table, document)))
    palettes = {kind: [ref.RelativePathWithExtension if (ref := document.reference(row, field)) else ''
                       for row in block(root, name)] for kind, (name, field, _) in PALETTES.items()}
    return dict(groups=groups, squads=squads, palettes=palettes, pose_bindings_version=1,
                zones=[value(row, 'name') for row in block(root, 'zones')],
                objectives=[dict(name=value(row, 'name'), tasks=[value(t, 'name') for t in block(row, 'tasks')])
                            for row in block(root, 'ai objectives')],
                bsps=[ref.ShortName if (ref := document.reference(row, 'structure bsp')) else '' for row in block(root, 'structure bsps')])


@dataclass(frozen=True)
class Edit:
    revision: str
    before: str
    after: str


@dataclass(frozen=True)
class Saved:
    revision: str
    data: str
    bindings: dict
    count: int


def binding_map(state):
    result = {g['key']: ('SQUAD_GROUP', i) for i, g in enumerate(state['groups'])}
    for si, squad in enumerate(state['squads']):
        result[squad['key']] = ('SQUAD', si)
        result.update({c['key']: ('CELL', si, ci) for ci, c in enumerate(squad['cells'])})
        result.update({p['key']: ('SPAWN', si, pi) for pi, p in enumerate(squad['points'])})
        result.update({f['key']: ('FORMATION', si, i) for i, f in enumerate(squad.get('formations', ()))})
    return result


def remap_script_ai(document, before, after):
    """Update compiled Reach AI literals without compiling or changing source."""
    group_after = {g['key']: i for i, g in enumerate(after['groups'])}
    squad_after = {s['key']: i for i, s in enumerate(after['squads'])}
    groups = {g['native']: group_after.get(g['key'], -1) for g in before['groups']}
    squads = {s['native']: squad_after.get(s['key'], -1) for s in before['squads']}
    children = {'points': {}, 'formations': {}}
    for squad in before['squads']:
        newer = next((s for s in after['squads'] if s['key'] == squad['key']), None)
        for name, mapping in children.items():
            retained = {row['key']: i for i, row in enumerate(newer.get(name, ()))} if newer else {}
            mapping[squad['native']] = {row['native']: retained.get(row['key'], -1) for row in squad.get(name, ())}
    squads_changed = any(k != v for k, v in squads.items())
    groups_changed = any(k != v for k, v in groups.items())
    changed_children = {name for name, family in children.items()
                        if any(k != v for mapping in family.values() for k, v in mapping.items())}
    if not (squads_changed or groups_changed or changed_children):
        return
    for node in block(document.tag.root(), 'hs syntax datums'):
        flags = value(node, 'flags')
        # Primitive AI constants are type 19. Global and script-parameter
        # expressions also have this type, but their data is a variable index.
        if value(node, 'type') != 19 or not flags & 1 or flags & (4 | 16):
            continue
        raw = value(node, 'data') & 0xffffffff
        if raw == 0xffffffff:
            continue
        kind = raw & 0xe0000000
        if kind != 0xa0000000 and not squads_changed and not groups_changed and changed_children == {'formations'}:
            continue
        if kind == 0xc0000000:
            # Objective/task AI references use their own index space. This
            # editor preserves objective and task row indices.
            continue
        if kind in {0x20000000, 0x40000000} and raw & 0x1fff0000 == 0:
            table = squads if kind == 0x20000000 else groups
            original = raw & 0xffff
            if original not in table:
                raise ValueError('A compiled AI literal points outside its squad/group block. Recompile scripts before editing its indices.')
            index = table[original]
            newer = kind | index if index >= 0 else 0xffffffff
        elif kind in (0x80000000, 0xa0000000):
            # m30's unsc_militia/river and /cliffside are 0xa0460001/2.
            mapping = children['formations' if kind == 0xa0000000 else 'points']
            squad, point = (raw >> 16) & 0x1fff, raw & 0xffff
            if squad not in squads or point not in mapping[squad]:
                raise ValueError('A compiled AI spawn reference is invalid. Recompile scripts before editing its indices.')
            si, pi = squads[squad], mapping[squad][point]
            if kind == 0xa0000000 and (si < 0 or pi < 0):
                raise ValueError('A compiled script still references this spawn formation. Update and compile its script before deleting it.')
            newer = kind | (si << 16) | pi if si >= 0 and pi >= 0 else 0xffffffff
        else:
            raise ValueError('This scenario has an unsupported compiled AI reference. Its indexed AI rows cannot be deleted safely yet.')
        if newer != raw:
            node.field('data').set(newer if newer < 0x80000000 else newer - 0x100000000)


def stage(document, edit):
    if edit is None:
        return None
    if revision(document) != edit.revision:
        raise ValueError('AI squads, cells or palettes changed on disk. Reload AI placements before saving.')
    before, after = json.loads(edit.before), json.loads(edit.after)
    recover_formation_rows(document, before, after)
    if before == after:
        return Saved(edit.revision, encode(snapshot(document)), binding_map(after), 0)
    issue = authoring_restriction(document)
    if issue:
        raise ValueError(issue)
    resolve_draft_frames(document, after)
    root = document.tag.root()
    groups, squads = after['groups'], after['squads']
    table = reference_frames.catalog(document)
    group_ids = {g['key']: i for i, g in enumerate(groups)}
    if len(group_ids) != len(groups) or len({s['key'] for s in squads}) != len(squads):
        raise ValueError('AI draft identities must be unique.')
    if len(groups) > block_definition('reach', 'squad groups')['max_count'] or len(squads) > block_definition('reach', 'squads')['max_count']:
        raise ValueError('The scenario AI group or squad limit was reached.')
    def names(rows, get, originals):
        old = {row['key']: get(row) for row in originals}
        counts = {}
        for row in rows:
            counts[get(row).casefold()] = counts.get(get(row).casefold(), 0) + 1
        for row in rows:
            name = get(row)
            if old.get(row['key']) == name:
                continue
            if not valid_placement_name(name) or counts[name.casefold()] > 1:
                raise ValueError(f'{name}: use a unique AI name of up to 31 letters, numbers or underscores.')
    names(groups, lambda g: g['name'], before['groups'])
    names(squads, lambda s: s['fields']['name'], before['squads'])
    def index(value, count, label):
        if type(value) is not int or not -1 <= value < count:
            raise ValueError(f'{label}: choose an entry from the current scenario.')
    original_formation_rows = {s['native']: s['formations'] for s in before['squads']}
    identities = set(binding_map(dict(groups=groups, squads=[dict(s, formations=[]) for s in squads])))
    for group in groups:
        previous = next((g for g in before['groups'] if g['key'] == group['key']), None)
        if previous is None or previous['objective'] != group['objective']:
            index(group['objective'], len(after['objectives']), 'Initial objective')
        seen = {group['key']}
        parent = group['parent']
        while parent:
            if parent not in group_ids or parent in seen:
                raise ValueError('Squad group parenting must not contain cycles or missing groups.')
            seen.add(parent)
            parent = groups[group_ids[parent]]['parent']
    for squad in squads:
        if squad['parent'] and squad['parent'] not in group_ids:
            raise ValueError('Choose an existing parent squad group.')
        original = next((s for s in before['squads'] if s['key'] == squad['key']), None)
        prior_forms = original_formation_rows.get(squad.get('template', squad['native']), ())
        validate_formations(squad, prior_forms, identities)
        validate_spawn_names(squad, original)
        # Copies may retain an unnamed or otherwise noncanonical shipped label.
        prior_names = original['formations'] if original else [
            dict(prior_forms[idx], key=form['key']) for form in squad['formations']
            if (idx := form.get('template', form['native'])) >= 0]
        names(squad['formations'], lambda f: f['fields']['name'], prior_names)
        names(squad['cells'], lambda c: c['fields']['name'], original['cells'] if original else [])
        names(squad['points'], lambda p: p['fields']['name'], original['points'] if original else [])
        if len(squad['cells']) > scenario_schema('reach')['blocks']['cell_block']['max_count'] or len(squad['points']) > scenario_schema('reach')['blocks']['spawn_points_block']['max_count']:
            raise ValueError('The squad has reached its cell or starting-point limit.')
        fields = squad['fields']
        for name, count in (('team', len(scenario_schema('reach')['enums_flags']['ai_team_enum']['options'])),
                            ('initial zone', len(after['zones'])), ('initial objective', len(after['objectives']))):
            if original is None or original['fields'][name] != fields[name]:
                index(fields[name], count, name)
        if original is None or any(original['fields'][n] != fields[n] for n in ('initial objective', 'initial task')):
            tasks = after['objectives'][fields['initial objective']]['tasks'] if 0 <= fields['initial objective'] < len(after['objectives']) else []
            index(fields['initial task'], len(tasks), 'Initial task')
        if squad['branch'] != 'designer' and (original is None or not equal(squad['cells'], original['cells'])):
            raise ValueError('Templated cell definitions are reference only. Author a new designer squad instead.')
        keys = {c['key'] for c in squad['cells']}
        if any(p['cell'] and p['cell'] not in keys for p in squad['points']):
            raise ValueError('A starting point refers to a deleted cell. Assign it to a remaining cell first.')
        for cell in squad['cells']:
            old_cell = next((c for c in original['cells'] if c['key'] == cell['key']), None) if original else None
            validate_grenade(cell, old_cell)
            validate_spawn_behaviour(cell['fields'], old_cell['fields'] if old_cell else {}, CELL_BEHAVIOUR)
            if old_cell is not None and equal(old_cell, cell):
                continue
            index(cell['fields']['vehicle type'], len(after['palettes']['vehicle']), 'Cell vehicle')
            if not 0 <= cell['fields']['normal diff count'] <= 32767:
                raise ValueError('Cell actor count must be between 0 and 32767.')
            for name, (kind, _) in CHOICES.items():
                choices = cell['choices'].get(name)
                if choices is None:
                    continue  # Older saved drafts preserve unmodeled native choices.
                if old_cell and choices == old_cell['choices'].get(name):
                    continue
                if len(choices) > 8 or any(not 0 <= c['index'] < len(after['palettes'][kind]) or not 0 <= c['chance'] <= 32767 for c in choices):
                    raise ValueError(f'Choose valid {kind} palette entries and weights for {cell["fields"]["name"]}.')
        for point in squad['points']:
            old_point = next((p for p in original['points'] if p['key'] == point['key']), None) if original else None
            validate_grenade(point, old_point)
            validate_spawn_behaviour(point['fields'], old_point['fields'] if old_point else {}, POINT_BEHAVIOUR)
            for name, kind in (('character type', 'character'), ('initial weapon', 'weapon'), ('initial secondary weapon', 'weapon'),
                               ('initial equipment', 'equipment'), ('vehicle type', 'vehicle')):
                if old_point is None or old_point['fields'][name] != point['fields'][name]:
                    index(point['fields'][name], len(after['palettes'][kind]), name)
    # Append palette entries, retaining all old indices and unused types.
    for kind, (name, field, extension) in PALETTES.items():
        previous, newer = before['palettes'][kind], after['palettes'][kind]
        if newer[:len(previous)] != previous:
            raise ValueError('Existing AI palette entries must keep their indices.')
        if len(newer) > block_definition('reach', name)['max_count']:
            raise ValueError(f'The {kind} palette is full.')
        for path in newer[len(previous):]:
            from pathlib import Path
            relative = Path(path.replace('\\', '/'))
            if relative.is_absolute() or '..' in relative.parts or relative.suffix != '.' + extension or not (document.tags_root / relative).is_file():
                raise ValueError(f'Choose an existing {extension} tag in this project.')
            rows = block(root, name)
            rows.add()
            document.set_reference(rows[len(rows)-1], field, relative)
    group_rows, squad_rows = block(root, 'squad groups'), block(root, 'squads')
    group_snapshots = [group_rows.snapshot(i) for i in range(len(group_rows))]
    squad_snapshots = [squad_rows.snapshot(i) for i in range(len(squad_rows))]
    # Snapshot child rows before rebuilding any parent block.
    children = {}
    for si, squad in enumerate(squad_rows):
        for branch in ('designer', 'templated'):
            rows = block(struct(squad, branch), 'cells')
            children[si, branch] = [rows.snapshot(i) for i in range(len(rows))]
        rows = block(squad, 'spawn points')
        children[si, 'points'] = [rows.snapshot(i) for i in range(len(rows))]
    group_rows.clear()
    for group in groups:
        template = group.get('template', group['native'])
        index = group_rows.paste(len(group_rows), group_snapshots[template]) if template >= 0 else group_rows.add()
        row = group_rows[index]
        for name, data in (('name', group['name']), ('parent', group_ids.get(group['parent'], -1)), ('initial objective', group['objective'])):
            document._set_value(row, name, data)
    squad_rows.clear()
    bindings = {}
    for si, squad in enumerate(squads):
        template = squad.get('template', squad['native'])
        index = squad_rows.paste(len(squad_rows), squad_snapshots[template]) if template >= 0 else squad_rows.add()
        def squad_row():
            return block(document.tag.root(), 'squads')[index]
        for name, data in squad['fields'].items():
            document._set_value(squad_row(), name, data)
        document._set_value(squad_row(), 'parent', group_ids.get(squad['parent'], -1))
        if template < 0:
            document._set_value(squad_row(), 'squad template index', -1)
        bindings[squad['key']] = ('SQUAD', si)
        branch = squad['branch']
        cell_ids = {c['key']: i for i, c in enumerate(squad['cells'])}
        cell_rows = block(struct(squad_row(), branch), 'cells')
        cell_rows.clear()
        for ci, cell in enumerate(squad['cells']):
            origin = cell.get('template', cell['native'])
            prior = children.get((template, branch), [])
            cell_rows = block(struct(squad_row(), branch), 'cells')
            idx = cell_rows.paste(len(cell_rows), prior[origin]) if origin >= 0 else cell_rows.add()
            for name, data in cell['fields'].items():
                if name in CELL_BEHAVIOUR and data == scalar(cell_rows[idx], name):
                    continue
                document._set_value(cell_rows[idx], name, data)
            if origin < 0:
                document._set_value(cell_rows[idx], 'placement script index', -1)
                all_difficulties(cell_rows[idx])
            for name, (_, field) in CHOICES.items():
                if name not in cell['choices']:
                    continue
                rows = block(cell_rows[idx], name)
                old = [rows.snapshot(i) for i in range(len(rows))]
                # Each Reach choice contains just its condition struct, palette
                # index and weight. Preserve reserved flag bits and padding even
                # if the user removes an earlier choice or edits its conditions.
                templates = {condition_template(bytes(struct(r, 'place on').raw)): old[i] for i, r in enumerate(rows)}
                rows.clear()
                for i, choice in enumerate(cell['choices'][name]):
                    rows = block(block(struct(squad_row(), branch), 'cells')[idx], name)
                    condition = choice.get('conditions')
                    if condition is not None:
                        flags, padding, *_ = condition_fields(condition)
                        origin_key = flags & ~15, padding
                        original_choice = templates.get(origin_key)
                        if original_choice is None and origin_key != (0, bytes(2)):
                            raise ValueError('The original AI loadout row is missing. Reload the cell before editing its spawn conditions.')
                    else:
                        original_choice = old[i] if i < len(old) else None
                    ri = rows.paste(len(rows), original_choice) if original_choice is not None else rows.add()
                    document._set_value(rows[ri], field, choice['index'])
                    document._set_value(rows[ri], 'chance', choice['chance'])
                    if condition is not None:
                        set_conditions(rows[ri], condition)
                    elif original_choice is None:
                        all_difficulties(rows[ri])
            bindings[cell['key']] = ('CELL', si, ci)
        point_rows = block(squad_row(), 'spawn points')
        point_rows.clear()
        for pi, point in enumerate(squad['points']):
            origin = point.get('template', point['native'])
            prior = children.get((template, 'points'), [])
            point_rows = block(squad_row(), 'spawn points')
            idx = point_rows.paste(len(point_rows), prior[origin]) if origin >= 0 else point_rows.add()
            row = point_rows[idx]
            framed = origin >= 0 and value(row, 'reference frame', -1) >= 0
            if origin >= 0 and spawn_frame(point) >= 0 and point['fields']['structure bsp'] != value(row, 'structure bsp'):
                raise ValueError('An attached starting point must retain its original structure BSP.')
            if framed:
                if (point['fields']['structure bsp'] != value(row, 'structure bsp')
                        or point['fields'].keys() - set(POINT_FIELDS)):
                    raise ValueError('A frame-attached starting point must retain its BSP and attachment.')
                if branch != 'designer':
                    original = before['squads'][template]['points'][origin]
                    source_fields = original['fields']
                    if point['native'] < 0:
                        source_fields = dict(source_fields, name=point['fields']['name'])
                    if point['cell'] != original['cell'] or point['fields'] != source_fields:
                        raise ValueError('A frame-attached template starting point must retain its template settings.')
            for name, data in point['fields'].items():
                if (framed or name in POINT_BEHAVIOUR) and data == scalar(row, name):
                    continue
                document._set_value(row, name, data)
            cell_index = cell_ids.get(point['cell'], -1)
            prior_cell = value(row, 'cell')
            # A shipped point can carry a legacy unresolved cell. Retain its
            # selector when no assignment was made in the draft.
            if not (framed and not point['cell'] and prior_cell not in range(len(children[template, branch]))):
                document._set_value(row, 'cell', cell_index)
            if origin < 0:
                for name in ('reference frame', 'placement script index', 'emitter vehicle', 'giant body', 'biped body', 'point set'):
                    document._set_value(row, name, -1)
                all_difficulties(row)
            original_point = before['squads'][template]['points'][origin] if origin >= 0 else None
            write_pose(document, row, point, table, original_point)
            bindings[point['key']] = ('SPAWN', si, pi)
        write_formations(document, squad_row, squad['formations'], original_formation_rows.get(template, ()), si, bindings, table)
    # Rewrite native references to retained squads/groups after row deletion.
    mappings = {'squad_groups_block': {g['native']: group_ids[g['key']] for g in before['groups'] if g['key'] in group_ids},
                'squads_block': {s['native']: i for i, s in enumerate(squads) if s['native'] >= 0}}
    for name, rows in (('squad_groups_block', before['groups']), ('squads_block', before['squads'])):
        for row in rows:
            mappings[name].setdefault(row['native'], -1)
    # Parent fields already contain the new indices.
    for patrol in block(root, 'squad patrols'):
        if any(mappings['squads_block'].get(value(member, 'squad'), value(member, 'squad')) < 0
               and value(member, 'squad') >= 0 for member in block(patrol, 'squads')):
            raise ValueError('Remove the squad from its patrol before deleting it.')
    parents = [value(row, 'parent') for row in block(root, 'squad groups')]
    squad_parents = [value(row, 'parent') for row in block(root, 'squads')]
    remap_indices(document, mappings)
    for row, parent in zip(block(root, 'squad groups'), parents):
        document._set_value(row, 'parent', parent)
    for row, parent in zip(block(root, 'squads'), squad_parents):
        document._set_value(row, 'parent', parent)
    remap_script_ai(document, before, after)
    from .scenario_ai_formations import stage_sources
    stage_sources(document, before, after)
    bindings.update({g['key']: ('SQUAD_GROUP', i) for i, g in enumerate(groups)})
    return Saved(revision(document), encode(snapshot(document)), bindings, 1)
