"""Find and open the individual AI task direction points attached to a Reach frame."""
from dataclasses import dataclass
import json

from ...tags import scenario_objective_edits as edits, scenario_performance_tasks as targets
from ...tags import scenario_reference_frames as frames, scenario_task_directions as directions
from ...tags.scenario_ai import block
from . import ai_frame_preview, objective_draft


@dataclass(frozen=True)
class DirectionUse:
    revision: str
    task: tuple
    index: int
    point: str
    order: tuple
    label: str
    frame: str
    source: str


def point_key(point):
    # The persisted and live frame indices can differ for the same node.
    return edits.encode((point['position'], point['bsp'], point['binding']))


def links(rows, anchor, revision, source):
    for ref, label, points in rows:
        order = None
        for index, point in enumerate(points):
            if not point['binding']:
                continue
            frame = frames.Frame.decode(bytes.fromhex(point['binding']))
            if frame.object_id.key == anchor.key:
                if order is None:
                    order = tuple(map(point_key, points))
                slot = point['frame']
                frame_label = f'Frame {slot}' if slot < frames.DRAFT_FRAME else f'Node {frame.node} · Unsaved'
                yield DirectionUse(revision, ref, index, order[index], order,
                                   f'{label} · Point {index + 1}', frame_label, source)


def task_label(names, oi, ti):
    objective = names[oi][0] or f'Objective {oi + 1}'
    task = names[oi][1][ti] or f'Task {ti + 1}'
    return f'{objective} / {task}'


def draft_rows(draft):
    table = objective_draft.target_table(draft)
    for oi, objective in enumerate(draft.objectives):
        if objective.deleted:
            continue
        for ti, task in enumerate(objective.tasks):
            if not task.deleted and (points := json.loads(task.directions)):
                yield table.identity(oi, ti), task_label(table.names, oi, ti), points


def saved_rows(document, table, bindings):
    for oi, objective in enumerate(block(document.tag.root(), 'ai objectives')):
        for ti, task in enumerate(block(objective, 'tasks')):
            if points := directions.read(task, bindings):
                yield table.identity(oi, ti), task_label(table.names, oi, ti), points


def inspect(scene, path, root, anchor, *, saved_only=False):
    draft = getattr(scene, 'nwo_objective_draft', None)
    matching = draft and (draft.source, draft.tags_root) == (str(path), str(root))
    if matching and not saved_only:
        yield from links(draft_rows(draft), anchor, draft.revision, 'Blender Draft')
        return
    with ai_frame_preview.frame_document(scene, path, root) as document:
        bindings = frames.catalog(document)
        if not any(frame.object_id.key == anchor.key for frame in bindings):
            return
        revision = edits.revision(document)
        identities = objective_draft.target_ids(draft, baseline=True) if matching and draft.revision == revision else None
        table = targets.Table.native(document, identities)
        yield from links(saved_rows(document, table, bindings), anchor, revision, 'Saved Scenario Tag')


def open_use(context, path, root, payload):
    from . import objectives

    message = 'The task direction point changed or was reattached. Open Reference Frame Uses again.'
    try:
        use = DirectionUse(**json.loads(payload))
    except (TypeError, ValueError) as exc:
        raise ValueError(message) from exc
    if (not isinstance(use.task, (list, tuple)) or len(use.task) != 2
            or not isinstance(use.order, (list, tuple)) or type(use.index) is not int):
        raise ValueError(message)
    draft = context.scene.nwo_objective_draft
    if (draft.source, draft.tags_root, draft.revision) != (str(path), str(root), use.revision):
        raise ValueError(message)
    table = objective_draft.target_table(draft)
    selected = table.position(use.task)
    if selected is None or selected[1] is None:
        raise ValueError(message)
    oi, ti = selected
    objective = draft.objectives[oi]
    task = objective.tasks[ti]
    if objective.deleted or task.deleted:
        raise ValueError(message)
    order = tuple(map(point_key, json.loads(task.directions) or ()))
    matches = [i for i, key in enumerate(order) if key == use.point]
    if use.index in matches and order == tuple(use.order):
        index = use.index
    elif len(matches) == 1 and use.order.count(use.point) == 1:
        index = matches[0]
    else:
        raise ValueError(message)
    objectives.focus_objective_target(context, oi, ti, inspector='DIRECTION')
    task.direction_index = index
    objectives.redraw(None, context)
