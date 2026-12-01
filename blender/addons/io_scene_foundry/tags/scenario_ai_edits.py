"""Reach squad/cell authoring with stable draft keys and native row preservation."""
from dataclasses import dataclass
from hashlib import sha256
import json
import re

from .scenario_ai import block, struct, value, authoring_restriction
from .scenario_markers import scenario_schema, block_definition
from .scenario_resources import _fingerprint
from .scenario_object_edits import remap_indices, equal, rotation_equal

PALETTES = {'character': ('character palette', 'reference', 'character'),
            'weapon': ('weapon palette', 'name', 'weapon'), 'vehicle': ('vehicle palette', 'name', 'vehicle'),
            'equipment': ('equipment palette', 'name', 'equipment')}
SQUAD_FIELDS = ('name', 'team', 'initial zone', 'initial objective', 'initial task')
CELL_FIELDS = ('name', 'normal diff count', 'vehicle type', 'vehicle variant', 'Placement script')
POINT_FIELDS = ('name', 'character type', 'initial weapon', 'initial secondary weapon', 'initial equipment',
                'vehicle type', 'seat type', 'structure bsp', 'placement script', 'actor variant name', 'vehicle variant name')
CHOICES = {'character type': ('character', 'character type'), 'initial weapon': ('weapon', 'weapon type'),
           'initial secondary weapon': ('weapon', 'weapon type')}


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


def all_difficulties(row):
    field = struct(row, 'place on').field('difficulty flags')
    for _, name, _ in field.options().flags:
        field.set_flag(name, True)


def snapshot(document):
    root = document.tag.root()
    groups = [dict(key=f'g:{i}', native=i, name=value(row, 'name'),
                   parent=f'g:{value(row, "parent")}' if value(row, 'parent') >= 0 else '',
                   objective=value(row, 'initial objective')) for i, row in enumerate(block(root, 'squad groups'))]
    squads = []
    for si, row in enumerate(block(root, 'squads')):
        branch = 'designer' if len(block(struct(row, 'designer'), 'cells')) else 'templated' if len(block(struct(row, 'templated'), 'cells')) else 'designer'
        cells = []
        for ci, cell in enumerate(block(struct(row, branch), 'cells')):
            choices = {name: [dict(index=value(choice, field), chance=value(choice, 'chance'))
                              for choice in block(cell, name)] for name, (_, field) in CHOICES.items()}
            cells.append(dict(key=f'c:{si}:{ci}', native=ci, fields={n: scalar(cell, n) for n in CELL_FIELDS}, choices=choices))
        points = []
        for pi, point in enumerate(block(row, 'spawn points')):
            facing = value(point, 'facing (yaw, pitch)')
            points.append(dict(key=f'p:{si}:{pi}', native=pi,
                cell=cells[value(point, 'cell')]['key'] if 0 <= value(point, 'cell') < len(cells) else '',
                fields={n: scalar(point, n) for n in POINT_FIELDS}, position=list(value(point, 'position').to_array()),
                rotation=[facing.yaw, facing.pitch, value(point, 'roll')]))
        squads.append(dict(key=f's:{si}', native=si, parent=f'g:{value(row, "parent")}' if value(row, 'parent') >= 0 else '',
                           branch=branch, fields={n: scalar(row, n) for n in SQUAD_FIELDS}, cells=cells, points=points))
    palettes = {kind: [ref.RelativePathWithExtension if (ref := document.reference(row, field)) else ''
                       for row in block(root, name)] for kind, (name, field, _) in PALETTES.items()}
    return dict(groups=groups, squads=squads, palettes=palettes,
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
    return result


def remap_script_ai(document, before, after):
    """Update compiled Reach AI literals without compiling or changing source."""
    group_after = {g['key']: i for i, g in enumerate(after['groups'])}
    squad_after = {s['key']: i for i, s in enumerate(after['squads'])}
    groups = {g['native']: group_after.get(g['key'], -1) for g in before['groups']}
    squads = {s['native']: squad_after.get(s['key'], -1) for s in before['squads']}
    points = {}
    for squad in before['squads']:
        newer = next((s for s in after['squads'] if s['key'] == squad['key']), None)
        retained = {p['key']: i for i, p in enumerate(newer['points'])} if newer else {}
        points[squad['native']] = {p['native']: retained.get(p['key'], -1) for p in squad['points']}
    if (all(k == v for k, v in groups.items()) and all(k == v for k, v in squads.items())
            and all(k == v for mapping in points.values() for k, v in mapping.items())):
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
        elif kind == 0x80000000:
            squad, point = (raw >> 16) & 0x1fff, raw & 0xffff
            if squad not in squads or point not in points[squad]:
                raise ValueError('A compiled AI starting-point literal is invalid. Recompile scripts before editing its indices.')
            si, pi = squads[squad], points[squad][point]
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
    if before == after:
        return Saved(edit.revision, encode(snapshot(document)), binding_map(after), 0)
    issue = authoring_restriction(document)
    if issue:
        raise ValueError(issue)
    root = document.tag.root()
    groups, squads = after['groups'], after['squads']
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
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,30}', name) or counts[name.casefold()] > 1:
                raise ValueError(f'{name}: use a unique AI name of up to 31 letters, numbers or underscores.')
    names(groups, lambda g: g['name'], before['groups'])
    names(squads, lambda s: s['fields']['name'], before['squads'])
    def index(value, count, label):
        if type(value) is not int or not -1 <= value < count:
            raise ValueError(f'{label}: choose an entry from the current scenario.')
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
            if old_cell is not None and equal(old_cell, cell):
                continue
            index(cell['fields']['vehicle type'], len(after['palettes']['vehicle']), 'Cell vehicle')
            if not 0 <= cell['fields']['normal diff count'] <= 32767:
                raise ValueError('Cell actor count must be between 0 and 32767.')
            for name, (kind, _) in CHOICES.items():
                choices = cell['choices'][name]
                if len(choices) > 8 or any(not 0 <= c['index'] < len(after['palettes'][kind]) or not 0 <= c['chance'] <= 32767 for c in choices):
                    raise ValueError(f'Choose valid {kind} palette entries and weights for {cell["fields"]["name"]}.')
        for point in squad['points']:
            old_point = next((p for p in original['points'] if p['key'] == point['key']), None) if original else None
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
                document._set_value(cell_rows[idx], name, data)
            if origin < 0:
                document._set_value(cell_rows[idx], 'placement script index', -1)
                all_difficulties(cell_rows[idx])
            for name, (_, field) in CHOICES.items():
                rows = block(cell_rows[idx], name)
                old = [rows.snapshot(i) for i in range(len(rows))]
                rows.clear()
                for i, choice in enumerate(cell['choices'][name]):
                    rows = block(block(struct(squad_row(), branch), 'cells')[idx], name)
                    ri = rows.paste(len(rows), old[i]) if i < len(old) else rows.add()
                    document._set_value(rows[ri], field, choice['index'])
                    document._set_value(rows[ri], 'chance', choice['chance'])
                    if i >= len(old):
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
            for name, data in point['fields'].items():
                document._set_value(row, name, data)
            document._set_value(row, 'cell', cell_ids.get(point['cell'], -1))
            for name, data in (('position', point['position']), ('facing (yaw, pitch)', point['rotation'][:2])):
                field = row.field(name)
                field.set(type(field.value)(*data))
            document._set_value(row, 'roll', point['rotation'][2])
            if origin < 0:
                for name in ('reference frame', 'placement script index', 'emitter vehicle', 'giant body', 'biped body', 'point set'):
                    document._set_value(row, name, -1)
                all_difficulties(row)
            bindings[point['key']] = ('SPAWN', si, pi)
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
    bindings.update({g['key']: ('SQUAD_GROUP', i) for i, g in enumerate(groups)})
    return Saved(revision(document), encode(snapshot(document)), bindings, 1)
