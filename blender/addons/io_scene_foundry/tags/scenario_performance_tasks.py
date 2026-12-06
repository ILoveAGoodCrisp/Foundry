"""Resolve performance task assignments through the objective draft's row identities."""
from collections import Counter, defaultdict

from .scenario_ai import block, value
from .scenario_performance_points import Table as ReferenceTable, move_rows


FIELDS = {'objective', 'task'}


def original_ids(rows):
    return tuple((f'o:{oi}', tuple(f't:{oi}:{ti}' for ti in range(len(tasks))))
                 for oi, (_, tasks) in enumerate(rows))


class Table(ReferenceTable):
    @classmethod
    def native(cls, document, identities=None):
        rows = tuple((value(row, 'name'), tuple(value(t, 'name') for t in block(row, 'tasks')))
                     for row in block(document.tag.root(), 'ai objectives'))
        ids = original_ids(rows) if identities is None else identities
        if len(rows) != len(ids) or any(len(tasks) != len(keys) for (_, tasks), (_, keys) in zip(rows, ids)):
            raise ValueError('Objective identities differ from the saved scenario. Reload the objective editor.')
        return cls(rows, ids)

    def name(self, ref):
        target = super().name(ref)
        if target and target[0] and (ref[1] is None or target[1]):
            return target

    def choices(self, parent=None):
        if parent and self.name(parent) is None:
            return []
        return [(ref, label) for ref, label in super().choices(parent) if label]


class Bindings:
    def __init__(self, base):
        self.base = base
        self.edits = {}

    def ref(self, editor, path):
        if path in self.edits:
            return self.edits[path]
        row = editor.row(path[:-1], path[-1])
        task = value(row, 'task')
        return self.base.identity(value(row, 'objective'), task if task >= 0 else None)

    def set(self, editor, path, target):
        if len(path) != 4 or path[2] != 'tasks':
            raise ValueError('Select a performance task assignment.')
        row = editor.row(path[:-1], path[-1])
        if target is not None:
            if (not isinstance(target, list) or len(target) != 2 or not target[0] or not isinstance(target[0], str)
                    or target[1] is not None and (not target[1] or not isinstance(target[1], str))):
                raise ValueError('Invalid objective or task identity.')
            target = tuple(target)
        if self.ref(editor, path) == target and (target is not None or value(row, 'objective') < 0):
            return
        if target is not None:
            self.edits[path] = target
        else:
            self.edits.pop(path, None)
        for name in FIELDS:
            row.field(name).set(-1)
        editor.changed()

    def moved(self, path, previous, index, action):
        self.edits = move_rows(self.edits, path, previous, index, action)


def match_objective_tasks(table, source, destination, references):
    """Keep objective-only assignments and match tasks by an unambiguous name."""
    if source == destination or destination[1] is not None or table.name(destination) is None:
        raise ValueError('Choose a different objective.')
    source_counts = Counter(name.casefold() for _, name in table.choices(source))
    by_name = defaultdict(list)
    for reference, name in table.choices(destination):
        by_name[name.casefold()].append(reference)
    targets, missing = {}, []
    for reference in dict.fromkeys(references):
        if reference == source:
            targets[reference] = destination
            continue
        named = table.name(reference)
        name = named[1] if named else ''
        candidates = by_name.get(name.casefold(), ())
        if source_counts[name.casefold()] == len(candidates) == 1:
            targets[reference] = candidates[0]
        else:
            missing.append(name or 'Unavailable task')
    return targets, missing


def resolve(document, edits, identities, model=None):
    if model is None:
        table = Table.native(document, identities)
    else:
        rows = tuple((row['name'], tuple(task['fields']['tag_name'] for task in row['tasks'])) for row in model)
        table = Table(rows, identities if identities is not None else original_ids(rows))
    definitions = block(document.tag.root(), 'thespian')
    for (_, index, _, assignment), target in edits:
        at = table.position(target)
        if at is None:
            raise ValueError('A performance task assignment targets a missing objective or task. Reassign it before saving.')
        row = block(definitions[index], 'tasks')[assignment]
        objective, task = at
        row.field('objective').set(objective)
        row.field('task').set(task if task is not None else -1)
