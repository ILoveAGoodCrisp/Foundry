"""Preserve Thespian scenery targets when scenario placements change names."""
from collections import Counter

from .scenario_ai import block, value
from .scenario_objects import object_identifier


ACTION_BLOCK = 'Scenery Sync Actions'
FIELD = 'scenery object name'
STRUCT = 'scenario_performance_line_scenery_sync_action_block_struct'


def names(document):
    root = document.tag.root()
    labels = tuple(value(row, 'name') for row in block(root, 'object names'))
    return {identity.encode(): labels[index] for row in block(root, 'scenery')
            if value(row, 'type') >= 0 and 0 <= (index := value(row, 'name')) < len(labels)
            and labels[index] and (identity := object_identifier(row)) is not None}


def by_name(document):
    targets = {}
    for identity, name in names(document).items():
        key = name.casefold()
        targets[key] = identity if key not in targets else None
    return targets


def placements(model):
    return {identity: point.name for identity, point in model.items()
            if point.block == 'scenery' and point.unique_name}


def changes(before, after):
    counts = Counter(name.casefold() for name in before.values())
    return {name.casefold(): (name, after.get(identity), counts[name.casefold()] != 1)
            for identity, name in before.items() if after.get(identity) != name}


def target_name(change, performance):
    old, new, ambiguous = change
    if ambiguous:
        raise ValueError(f'{performance}: scenery action target {old!r} is ambiguous. Retarget the action before editing the placement.')
    if new is None:
        raise ValueError(f'{performance}: scenery action still uses {old!r}. Retarget or remove the action before removing the named scenery.')
    return new


def entries(root):
    for owner, performance in enumerate(block(root, 'thespian')):
        label = value(performance, 'name')
        for index, line in enumerate(block(performance, 'Lines')):
            for slot, action in enumerate(block(line, ACTION_BLOCK)):
                yield ('thespian', owner, 'Lines', index, ACTION_BLOCK, slot), label, action.field(FIELD)


def action_fields(root):
    for _, label, field in entries(root):
        yield label, field


def remap(document, renamed, *, bound=()):
    if not renamed:
        return
    protected = dict(bound)
    pending = [(field, target_name(renamed[field.value.casefold()], label))
               for path, label, field in entries(document.tag.root())
               if path not in protected and field.value and field.value.casefold() in renamed]
    from .scenario_performance_resource_merge import GROUP, matches
    from .scenario_resource_layout import read_tag, references
    from .scenario import ScenarioDocument
    from .scenario_structure_inspection import dependency_path

    for _, group, relative in references(document):
        if group != GROUP:
            continue
        resource, _ = read_tag(document, dependency_path(document.tags_root, relative), group)
        if any(field.value and field.value.casefold() in renamed for _, field in action_fields(resource.root())):
            with ScenarioDocument(document.system_path, tags_root=document.tags_root, game='reach', must_exist=True) as baseline:
                if not matches(document, resource, baseline.tag.root()):
                    raise ValueError('Merge Performances before changing scenery referenced by a different split performance table.')
    for field, name in pending:
        field.set(name)


def finish(editor, bindings):
    targets = names(editor.doc)
    counts = Counter(name.casefold() for name in targets.values())
    for path, identity in bindings:
        label = value(editor.row(path[:1], path[1]), 'name')
        name = targets.get(identity)
        if not name or counts[name.casefold()] != 1:
            raise ValueError(f'{label}: retarget the scenery action to an existing unique named placement before saving.')
        editor.row(path[:-1], path[-1]).field(FIELD).set(name)
