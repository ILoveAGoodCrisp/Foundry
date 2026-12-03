"""Reach objective trees with stable draft slots and reference-safe compaction."""
from dataclasses import replace
import re

from .scenario_ai import block, value
from .scenario_markers import field_name, scenario_schema


def validate_name(name, others, kind):
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,30}', name):
        raise ValueError(f'{kind} names need up to 31 letters, digits or underscores, starting with a letter or underscore.')
    if name.casefold() in {n.casefold() for n in others}:
        raise ValueError(f'{name}: that {kind.lower()} name is already in use.')


def new_task(name, *, gate=False):
    from . import scenario_objective_edits as edits
    from .scenario_objective_behaviour import defaults
    fields = {key: 0 for key in edits.FIELDS}
    fields.update(tag_name=name, squad_group=-1, capacity_min=0, capacity_max=0, exclusive=False)
    fields.update({key: edits.options(edits.FIELDS[key])[0] for key in ('movement', 'attitude', 'unit_filter')})
    fields.update({key: False for key in edits.FLAGS})
    fields['gate'] = gate
    return dict(fields=fields, areas=[], directions=None, parent=-1, first_child=-1, next_sibling=-1, priority=100,
                behaviour=defaults(), conditions=[])


def children(objective, parent):
    from .scenario_objective_edits import hierarchy
    return [i for i in hierarchy(objective) if objective['tasks'][i]['parent'] == parent]


def branch(objective, index):
    from .scenario_objective_edits import hierarchy
    rows, found = objective['tasks'], {index}
    for i in hierarchy(objective):
        if rows[i]['parent'] in found:
            found.add(i)
    return found


def link_children(objective, parent, indices):
    rows = objective['tasks']
    if parent == -1:
        objective['first'] = indices[0] if indices else -1
    else:
        rows[parent]['first_child'] = indices[0] if indices else -1
    for offset, index in enumerate(indices):
        rows[index].update(parent=parent, next_sibling=indices[offset + 1] if offset + 1 < len(indices) else -1,
                           priority=100 - offset)


def reparent(objective, index, parent):
    rows = objective['tasks']
    if not 0 <= index < len(rows) or rows[index].get('deleted'):
        raise ValueError('Select an existing task.')
    if parent != -1 and (not 0 <= parent < len(rows) or rows[parent].get('deleted')):
        raise ValueError('Choose an existing parent task or the objective root.')
    if parent in branch(objective, index):
        raise ValueError('A task cannot be parented to itself or one of its descendants.')
    old = rows[index]['parent']
    if old == parent:
        return False
    # Read both sibling lists before disconnecting the branch.
    previous, destination = children(objective, old), children(objective, parent)
    link_children(objective, old, [i for i in previous if i != index])
    link_children(objective, parent, [*destination, index])
    return True


def add_task(objective, name, parent=-1, *, gate=False):
    from .scenario_objective_edits import hierarchy
    hierarchy(objective)
    rows = objective['tasks']
    if len(rows) >= 100:
        raise ValueError('An objective supports 100 tasks. Save pending deletions before adding another.')
    if parent != -1 and (not 0 <= parent < len(rows) or rows[parent].get('deleted')):
        raise ValueError('Choose an existing parent task.')
    validate_name(name, [r['fields']['tag_name'] for r in rows if not r.get('deleted')], 'Task')
    siblings = children(objective, parent)
    rows.append(new_task(name, gate=gate))
    link_children(objective, parent, [*siblings, len(rows) - 1])
    return len(rows) - 1


def delete_task(objective, index):
    removed = branch(objective, index)
    parent = objective['tasks'][index]['parent']
    siblings = children(objective, parent)
    link_children(objective, parent, [i for i in siblings if i != index])
    for i in removed:
        objective['tasks'][i]['deleted'] = True
    return removed


def maps(after):
    objectives, tasks = {}, {}
    for oi, objective in enumerate(after):
        objectives[oi] = -1 if objective.get('deleted') else sum(v >= 0 for v in objectives.values())
        local = tasks[oi] = {}
        for ti, task in enumerate(objective['tasks']):
            local[ti] = -1 if objective.get('deleted') or task.get('deleted') else sum(v >= 0 for v in local.values())
    return objectives, tasks


def structural(before, after):
    return (len(before) != len(after) or any(o.get('deleted') for o in after)
            or any(len(old['tasks']) != len(new['tasks']) or any(t.get('deleted') for t in new['tasks'])
                   for old, new in zip(before, after)))


def remap_scripts(document, objective_map, task_maps):
    if all(k == v for k, v in objective_map.items()) and all(k == v for m in task_maps.values() for k, v in m.items()):
        return
    for node in block(document.tag.root(), 'hs syntax datums'):
        flags = value(node, 'flags')
        if value(node, 'type') != 19 or not flags & 1 or flags & (4 | 16):
            continue
        raw = value(node, 'data') & 0xffffffff
        kind = raw & 0xe0000000
        if raw == 0xffffffff or kind in {0x20000000, 0x40000000, 0x80000000, 0xa0000000}:
            continue
        if kind != 0xc0000000:
            raise ValueError('This scenario has an unsupported compiled AI reference. Its objectives cannot be reindexed safely.')
        # Reach AI task literals store the objective in the low word and task
        # in the upper 13 bits, as in m70's obj_vehicles/mg_left = 0xc0020002.
        # Whole-objective literals use task 0x1fff (verified in m10/m20/m30).
        oi, ti = raw & 0xffff, (raw >> 16) & 0x1fff
        if oi not in objective_map or (ti != 0x1fff and ti not in task_maps[oi]):
            raise ValueError('A compiled AI task reference points outside its objective. Recompile scripts before deleting indexed tasks.')
        obj, task = objective_map[oi], task_maps[oi][ti] if ti != 0x1fff else ti
        newer = 0xc0000000 | task << 16 | obj if obj >= 0 and task >= 0 else 0xffffffff
        if newer != raw:
            node.field('data').set(newer - 0x100000000)


def compact(document, after, saved, *, cue_edit=None):
    """Run after squad authoring, while references still use draft slot indices."""
    objective_map, task_maps = maps(after)
    if cue_edit is None:
        from .scenario_cues import check_retired_tasks
        check_retired_tasks(document, objective_map, task_maps)
    remap_scripts(document, objective_map, task_maps)
    schema = scenario_schema('reach')
    root = document.tag.root()
    objectives = block(root, 'ai objectives')
    for oi, row in enumerate(objectives):
        local = task_maps[oi]
        first = value(row, 'first task index')
        row.field('first task index').set(local.get(first, first))
        tasks = block(row, 'tasks')
        for task in tasks:
            for name in ('parent', 'first_child', 'next_sibling'):
                old = value(task, name)
                task.field(name).set(local.get(old, old))
        for ti in reversed(range(len(tasks))):
            if local[ti] < 0:
                tasks.delete(ti)

    def visit(row, definition):
        specs = schema['structs'][definition]['fields']
        refs = [field_name(f.get('name')) for f in specs if f.get('definition') == 'objectives_block' and f['type'].endswith('block_index')]
        for name in refs:
            field = row.field(name)
            if field is None:
                continue
            old = field.value
            # These task selectors are custom indices, local to their objective.
            task_name = 'initial task' if name == 'initial objective' else 'task'
            task = row.field(task_name)
            if task is not None and old in task_maps:
                task.set(-1 if objective_map[old] < 0 else task_maps[old].get(task.value, task.value))
            if old in objective_map:
                field.set(objective_map[old])
        for spec in specs:
            name, kind = field_name(spec.get('name')), spec['type']
            field = row.field(name) if name else None
            if field is None:
                continue
            if kind == 'struct':
                visit(field.as_struct(), spec['definition'])
            elif kind == 'block':
                children = field.as_block()
                definition = schema['blocks'][spec['definition']]['struct']
                for i in reversed(range(len(children))):
                    child = children[i]
                    if spec['definition'] in {'opposing_objective_block', 'task_distribution_block', 'scenario_performance_task_block', 'squad_patrol_point_block'}:
                        oi = value(child, 'objective', -1)
                        ti = value(child, 'task', -1)
                        if (oi in objective_map and objective_map[oi] < 0) or (ti >= 0 and task_maps.get(oi, {}).get(ti, ti) < 0):
                            if spec['definition'] == 'squad_patrol_point_block':
                                raise ValueError('Remove the objective from its patrol destinations before deleting it.')
                            children.delete(i)
                            continue
                    visit(child, definition)
    visit(root, schema['blocks'][schema['block']]['struct'])
    for oi in reversed(range(len(objectives))):
        if objective_map[oi] < 0:
            objectives.delete(oi)
    from .scenario_objective_edits import revision, encode, snapshot
    return replace(saved, revision=revision(document), data=encode(snapshot(document)),
                   objective_indices=objective_map, task_indices=task_maps)
