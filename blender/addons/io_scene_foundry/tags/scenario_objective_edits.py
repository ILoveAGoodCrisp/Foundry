"""Stage Reach objective edits, preserving hidden native data and compiled links."""
from dataclasses import dataclass
from hashlib import sha256
from math import isfinite
import json
import re

from .scenario_ai import authoring_restriction, block, value
from .scenario_markers import field_name, scenario_schema
from .scenario_resources import _fingerprint
from . import scenario_objective_structure as structure
from . import scenario_objective_behaviour as behaviour
from . import scenario_conditions as conditions
from . import scenario_reference_frames, scenario_task_directions


FIELDS = {
    'tag_name': 'name', 'movement': 'movement', 'attitude': 'attitude', 'unit_filter': 'filter',
    'squad_group': 'Squad group filter', 'max_bodies': 'max body count', 'lifetime_count': 'lifetime count',
    'min_strength': 'min strength', 'duration': 'maximum duration', 'exhaustion_delay': 'exhaustion delay',
}
FLAGS = {
    'gate': 'gate', 'disabled': 'DISABLE', 'single_use': 'single use', 'latch_on': 'latch ON',
    'latch_off': 'latch OFF', 'suppress_combat': 'suppress combat', 'suppress_camo': 'suppress active camo',
    'blind': 'blind', 'deaf': 'deaf', 'braindead': 'braindead', 'magic_sight': 'magic player sight',
    'ignore_fronts': 'ignore fronts', 'no_front': "don't generate front", 'reverse_direction': 'reverse direction',
}
LINKS = ('parent', 'first_child', 'next_sibling', 'priority')


def options(field, *, area=False):
    schema = scenario_schema('reach')
    fields = schema['structs']['zone_set_block_struct' if area else 'tasks_block_struct']['fields']
    definition = next(f['definition'] for f in fields if field_name(f.get('name')) == field)
    return tuple(item.split('{')[0] for item in schema['enums_flags'][definition]['options'])


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False)


def revision(document):
    # Protect native indices, scripts, hidden task fields and area identities.
    # Spawn transforms and other scenario authoring can be saved independently.
    root = document.tag.root()
    return sha256(b''.join(_fingerprint(root.field(name))
                           for name in ('ai objectives', 'zones', 'squad groups'))).hexdigest()


def snapshot(document):
    objectives = []
    frames = scenario_reference_frames.catalog(document)
    for objective in block(document.tag.root(), 'ai objectives'):
        tasks = []
        for row in block(objective, 'tasks'):
            fields = {key: value(row, name) for key, name in FIELDS.items()}
            fields.update({key: row.field('flags').get_flag(name) for key, name in FLAGS.items()})
            capacity = value(row, 'capacity')
            fields.update(capacity_min=capacity.lower, capacity_max=capacity.upper,
                          exclusive=row.field('filter flags').get_flag('exclusive'))
            areas = [dict(index=i, zone=value(link, 'zone'), area=value(link, 'area'),
                          role=value(link, 'area type'), goal=link.field('flags').get_flag('goal'))
                     for i, link in enumerate(block(row, 'areas'))]
            tasks.append(dict(fields=fields, areas=areas, directions=scenario_task_directions.read(row, frames),
                              behaviour=behaviour.task_snapshot(row), conditions=conditions.snapshot(row),
                              **{key: value(row, key) for key in LINKS}))
        objectives.append(dict(name=value(objective, 'name'), first=value(objective, 'first task index'),
                               tasks=tasks, settings=behaviour.objective_snapshot(objective)))
    return objectives


@dataclass(frozen=True)
class Edit:
    revision: str
    before: str
    after: str


@dataclass(frozen=True)
class Saved:
    revision: str
    data: str
    count: int
    objective_indices: dict | None = None
    task_indices: dict | None = None
    catalog: object = None


def hierarchy(objective):
    """Validate a draft tree and return native indices in preorder."""
    rows = objective['tasks']
    result, visited = [], set()
    pending = [(objective['first'], -1)]
    while pending:
        index, parent = pending.pop()
        if index == -1:
            continue
        if index in visited or not 0 <= index < len(rows) or rows[index].get('deleted') or rows[index]['parent'] != parent:
            raise ValueError('The task hierarchy is invalid. Reload the objectives from the tag.')
        visited.add(index)
        result.append(index)
        pending.extend(((rows[index]['next_sibling'], parent), (rows[index]['first_child'], index)))
    if len(result) != sum(not row.get('deleted', False) for row in rows):
        raise ValueError('The task hierarchy has disconnected tasks. Reload the objectives before editing the tree.')
    return result


def move_sibling(objective, index, delta):
    """Move the whole branch, retaining block indices and authored priority slots."""
    order = hierarchy(objective)
    rows = objective['tasks']
    if index not in order or delta not in (-1, 1):
        return False
    parent = rows[index]['parent']
    siblings = [i for i in order if rows[i]['parent'] == parent]
    position = siblings.index(index)
    other = position + delta
    if not 0 <= other < len(siblings):
        return False
    priorities = [rows[i]['priority'] for i in siblings]
    siblings[position], siblings[other] = siblings[other], siblings[position]
    if parent == -1:
        objective['first'] = siblings[0]
    else:
        rows[parent]['first_child'] = siblings[0]
    for offset, native in enumerate(siblings):
        rows[native]['next_sibling'] = siblings[offset + 1] if offset + 1 < len(siblings) else -1
        rows[native]['priority'] = priorities[offset]
    return True


def validate_fields(fields, old, names, groups):
    if set(fields) != set(old):
        raise ValueError('The objective draft has an incompatible format. Reload it from the tag.')
    name = fields['tag_name']
    if name != old['tag_name']:
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,30}', name):
            raise ValueError('Task names need up to 31 letters, digits or underscores, starting with a letter or underscore.')
        if names.count(name.casefold()) > 1:
            raise ValueError(f'{name}: a task with that name already exists in this objective.')
    for key in ('movement', 'attitude', 'unit_filter'):
        if fields[key] != old[key] and fields[key] not in options(FIELDS[key]):
            raise ValueError(f'{name}: invalid {key.replace("_", " ")}.')
    for key in ('capacity_min', 'capacity_max', 'max_bodies', 'lifetime_count'):
        if fields[key] != old[key] and (type(fields[key]) is not int or not 0 <= fields[key] <= 32767):
            raise ValueError(f'{name}: {key.replace("_", " ")} must be between 0 and 32767.')
    if ((fields['capacity_min'], fields['capacity_max']) != (old['capacity_min'], old['capacity_max'])
            and fields['capacity_max'] and fields['capacity_min'] > fields['capacity_max']):
        raise ValueError(f'{name}: minimum capacity exceeds maximum capacity.')
    for key in ('duration', 'exhaustion_delay', 'min_strength'):
        number = fields[key]
        maximum = 1 if key == 'min_strength' else 3.4028234e38
        if number != old[key] and (not isfinite(number) or not 0 <= number <= maximum):
            raise ValueError(f'{name}: invalid {key.replace("_", " ")}.')
    if fields['squad_group'] != old['squad_group'] and not -1 <= fields['squad_group'] < groups:
        raise ValueError(f'{name}: the squad group no longer exists.')


def validate_area_zones(document, edit, saved=None):
    if edit is None:
        return
    before, after = json.loads(edit.before), json.loads(edit.after)
    objectives = block(document.tag.root(), 'ai objectives')
    for oi, new in enumerate(after):
        if new.get('deleted'):
            continue
        old_tasks = before[oi]['tasks'] if oi < len(before) else []
        for ti, task in enumerate(new['tasks']):
            if task.get('deleted') or (ti < len(old_tasks) and old_tasks[ti]['areas'] == task['areas']):
                continue
            obj = saved.objective_indices.get(oi, oi) if saved and saved.objective_indices is not None else oi
            index = saved.task_indices[oi].get(ti, ti) if saved and saved.task_indices is not None else ti
            row = block(objectives[obj], 'tasks')[index]
            zones = {value(link, 'zone') for link in block(row, 'areas') if value(link, 'zone') >= 0}
            if len(zones) > 1:
                # Reach asserts in its area connectivity builder when one task
                # combines areas from different zones (objectives.cpp:1691).
                raise ValueError(f'{value(row, "name")}: assign areas from one AI zone per task. Remove the other zone’s assignments first.')


def stage(document, edit, *, baseline_revision=None, defer_area_validation=False, defer_compaction=False,
          ai_counts=None, deferred_directions=None):
    """Validate everything before the shared scenario transaction writes any file."""
    if edit is None:
        return None
    current = snapshot(document)
    before = behaviour.complete(json.loads(edit.before), current)
    after = behaviour.complete(json.loads(edit.after), before)
    if not edit.revision or (baseline_revision or revision(document)) != edit.revision or current != before:
        raise ValueError('AI objectives or their areas changed on disk. Save a copy of your blend, then reload the objectives.')
    if before == after:
        return Saved(edit.revision, encode(before), 0)
    restriction = authoring_restriction(document)
    if restriction:
        raise ValueError(restriction + ' Objective editing is currently available in the main scenario only.')
    root = document.tag.root()
    objectives, zones, groups = block(root, 'ai objectives'), block(root, 'zones'), block(root, 'squad groups')
    if not len(before) <= len(after) <= 64:
        raise ValueError('A scenario supports 64 objectives. Delete through the editor and save pending deletions first.')
    changed_tasks = 0
    for oi, new_objective in enumerate(after):
        old_objective = before[oi] if oi < len(before) else dict(name='', first=-1, tasks=[], settings=behaviour.objective_defaults())
        if oi >= len(objectives):
            row = objectives[objectives.add()]
            for name in ('zone index', 'first task index', 'editor folder'):
                row.field(name).set(-1)
        if new_objective == old_objective:
            continue
        changed_tasks += 1
        if new_objective.get('deleted'):
            continue
        if new_objective['name'] != old_objective['name']:
            structure.validate_name(new_objective['name'], [o['name'] for i, o in enumerate(after)
                                    if i != oi and not o.get('deleted')], 'Objective')
        if not len(old_objective['tasks']) <= len(new_objective['tasks']) <= 100:
            raise ValueError('An objective supports 100 tasks. Delete through the editor and save pending deletions first.')
        hierarchy(old_objective)
        hierarchy(new_objective)
        old_tasks, new_tasks = old_objective['tasks'], new_objective['tasks']
        names = [task['fields']['tag_name'].casefold() for task in new_tasks if not task.get('deleted')]
        for ti, new in enumerate(new_tasks):
            old = old_tasks[ti] if ti < len(old_tasks) else structure.new_task('')
            if old == new or new.get('deleted'):
                continue
            validate_fields(new['fields'], old['fields'], names, ai_counts['group'] if ai_counts is not None else len(groups))
            if type(new['priority']) is not int or not -32768 <= new['priority'] <= 32767:
                raise ValueError('Task priority must fit a signed 16-bit value.')
            if len(new['areas']) > 64:
                raise ValueError('A task can contain at most 64 area assignments.')
            seen_indices = set()
            new_keys = [(link['zone'], link['area']) for link in new['areas']]
            for link in new['areas']:
                index, key = link['index'], (link['zone'], link['area'])
                if index < -1 or index >= len(old['areas']) or (index >= 0 and index in seen_indices):
                    raise ValueError('An area assignment has an invalid source identity.')
                seen_indices.add(index)
                if index >= 0 and key != (old['areas'][index]['zone'], old['areas'][index]['area']):
                    raise ValueError('Remove an assignment and add its replacement from the area picker.')
                if index == -1 or link != old['areas'][index]:
                    if (not 0 <= key[0] < len(zones) or not 0 <= key[1] < len(block(zones[key[0]], 'areas'))
                            or link['role'] not in options('area type', area=True)):
                        raise ValueError('Choose a valid zone, area and assignment role.')
                if index == -1 and new_keys.count(key) > 1:
                    raise ValueError('That area is already assigned to this task.')
        # Append into stable draft slots; compact only after all authoring
        # stages have finished writing references to those slots.
        objective = objectives[oi]
        objective.field('name').set(new_objective['name'])
        objective.field('first task index').set(new_objective['first'])
        behaviour.patch_objective(document, objective, old_objective['settings'], new_objective['settings'], oi, after)
        tasks = block(objective, 'tasks')
        for ti, new in enumerate(new_tasks):
            created = ti >= len(old_tasks)
            old = old_tasks[ti] if not created else structure.new_task('')
            if ti >= len(tasks):
                row = tasks[tasks.add()]
                for name in ('follow squad', 'Squad group filter', 'Script index', 'Command script index',
                             'Exhaustion script index', 'script index', 'parent', 'first_child', 'next_sibling'):
                    row.field(name).set(-1)
            if new.get('deleted') or (new == old and not created):
                continue
            changed_tasks += 1
            row = tasks[ti]
            conditions.patch(row, old['conditions'], new['conditions'])
            if created or new['behaviour'] != old['behaviour']:
                behaviour.patch_task(document, row, old['behaviour'], new['behaviour'], created=created,
                                     follow_count=ai_counts['squad'] if ai_counts is not None else None)
            for key, native in FIELDS.items():
                if created or new['fields'][key] != old['fields'][key]:
                    row.field(native).set(new['fields'][key])
            for key, native in FLAGS.items():
                if created or new['fields'][key] != old['fields'][key]:
                    row.field('flags').set_flag(native, new['fields'][key])
            if created or new['fields']['exclusive'] != old['fields']['exclusive']:
                row.field('filter flags').set_flag('exclusive', new['fields']['exclusive'])
            capacity = tuple(new['fields'][key] for key in ('capacity_min', 'capacity_max'))
            if created or capacity != tuple(old['fields'][key] for key in ('capacity_min', 'capacity_max')):
                field = row.field('capacity')
                field.set(type(field.value)(*capacity))
            for key in LINKS:
                if created or new[key] != old[key]:
                    row.field(key).set(new[key])
            if new['directions'] != old['directions']:
                if deferred_directions is not None:
                    deferred_directions.append((oi, ti, new['directions']))
                else:
                    scenario_task_directions.patch(document, row, new['directions'])
            if new['areas'] != old['areas']:
                areas = block(row, 'areas')
                retained = {link['index']: areas.snapshot(link['index'])
                            for link in new['areas'] if link['index'] >= 0}
                areas.clear()
                for link in new['areas']:
                    index = areas.paste(len(areas), retained[link['index']]) if link['index'] >= 0 else areas.add()
                    target = areas[index]
                    for key, native in (('zone', 'zone'), ('area', 'area'), ('role', 'area type')):
                        target.field(native).set(link[key])
                    target.field('flags').set_flag('goal', link['goal'])
                    # Connections index the assignment list. Rebuild on map load.
                    for i in range(4):
                        target.field(f'connection flags {i}').set(0)
                row.field('runtime flags').set_flag('area connectivity valid', False)
    saved = Saved(revision(document), encode(snapshot(document)), changed_tasks)
    if not defer_compaction and structure.structural(before, after):
        saved = structure.compact(document, after, saved)
    if not defer_area_validation:
        validate_area_zones(document, edit, saved)
        behaviour.validate_follow(document, edit, saved)
    return saved
