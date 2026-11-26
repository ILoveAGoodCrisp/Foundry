"""Stable Blender AI identities behind the scenario's positional task selectors."""
from copy import deepcopy


FIELDS = (('group', 'fields', 'squad_group'), ('squad', 'behaviour', 'follow_squad'))


def keys(state):
    return {kind: [row['key'] for row in state[name]] for kind, name in (('group', 'groups'), ('squad', 'squads'))}


def project(index, identity, before, after):
    if index < 0 and not identity:
        return index
    if not identity:
        if not 0 <= index < len(before):
            return index  # Preserve shipped, unresolved references until edited.
        identity = before[index]
    return after.index(identity) if identity in after else -1


def remap(model, before, after):
    result = deepcopy(model)
    for objective in result:
        for task in objective['tasks']:
            for kind, section, field in FIELDS:
                if section in task:
                    task[section][field] = project(task[section][field], '', before[kind], after[kind])
    return result


def apply(document, model):
    """Apply draft-space selectors after the AI stage has compacted its rows.

    The objective stage still retains its slots here. Task compaction follows
    this step, so no retained selector is interpreted twice as an old index.
    """
    from .scenario_ai import block
    objectives = block(document.tag.root(), 'ai objectives')
    count = 0
    for oi, objective in enumerate(model):
        if objective.get('deleted'):
            continue
        tasks = block(objectives[oi], 'tasks')
        for ti, task in enumerate(objective['tasks']):
            if task.get('deleted'):
                continue
            for section, field, native in (('fields', 'squad_group', 'Squad group filter'),
                                            ('behaviour', 'follow_squad', 'follow squad')):
                value = task[section][field]
                target = tasks[ti].field(native)
                if target.value != value:
                    target.set(value)
                    count += 1
    return count
