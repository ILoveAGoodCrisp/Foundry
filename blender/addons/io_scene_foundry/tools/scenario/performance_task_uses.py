"""Navigate and reassign Thespian task references using Blender's stable IDs."""
import json
from pathlib import Path

import bpy

from ...tags import scenario_performances as tags
from ...tags import scenario_performance_tasks as tasks
from ...tags.scenario_ai import block, value
from . import objective_draft, performances, workspaces


TASKS = 'tasks'


def selected_objective(context, whole_objective):
    from . import objectives

    state = objectives.browser(context)
    if state is None or workspaces.mode(context.workspace) != 'OBJECTIVES':
        raise ValueError('Select an objective in Halo AI Objectives.')
    draft = context.scene.nwo_objective_draft
    task = None if whole_objective else objectives.task(state)
    if not whole_objective and task is None:
        raise ValueError('Select an objective task.')
    table = objective_draft.target_table(draft)
    target = table.identity(state.objective_index, task.index if task is not None else None)
    if table.name(target) is None:
        raise ValueError('Select a named objective or task.')
    return Path(draft.source), Path(draft.tags_root), target, table


def target_label(table, reference):
    target = table.name(reference)
    if target is None:
        return 'Unavailable target'
    objective, task = target
    return f'{objective} / {task}' if task else objective


def assignments(editor, target, *, children=False):
    for index, performance in enumerate(editor.block([tags.BLOCK])):
        label = value(performance, 'name') or f'Performance {index + 1}'
        for ordinal in range(len(block(performance, TASKS))):
            path = tags.BLOCK, index, TASKS, ordinal
            reference = editor.task_refs.ref(editor, path)
            if reference and (reference == target or children and reference[0] == target[0]):
                yield path, reference, label


def open_assignment(context, path, root, payload):
    performances.load(context, path, root)
    draft = performances.draft_for(context.scene)
    selected, reference = json.loads(payload)
    if (not isinstance(selected, list) or len(selected) != 4 or selected[0] != tags.BLOCK
            or selected[2] != TASKS or any(type(i) is not int or i < 0 for i in selected[1::2])
            or not isinstance(reference, list) or len(reference) != 2):
        raise ValueError('Select a valid performance assignment.')
    with performances.open_editor(draft) as (editor, before):
        if selected[1] >= len(editor.block([tags.BLOCK])):
            raise ValueError('The performance was removed. Find its uses again.')
        rows = editor.block(selected[:-1])
        if (selected[-1] >= len(rows) or editor.task_refs.ref(editor, tuple(selected)) != tuple(reference)):
            raise ValueError('The performance assignment changed. Find its uses again.')
        performances.remember(draft, editor, before, selected[:-1], selected[-1])


def open_objective(context, payload):
    from . import objectives

    target = json.loads(payload)
    if not isinstance(target, list) or len(target) != 2:
        raise ValueError('Select a valid objective or task.')
    table = objective_draft.target_table(context.scene.nwo_objective_draft)
    if table.name(target) is None:
        raise ValueError('The assigned objective or task was removed.')
    objectives.focus_objective_target(context, *table.position(target))


def inspection(context, whole_objective):
    path, root, target, table = selected_objective(context, whole_objective)
    performances.load(context, path, root)
    draft = performances.draft_for(context.scene)
    stamp = context.scene.session_uid, str(path), str(root), target, draft.revision, draft.operations, table
    return draft, stamp


class NWO_PerformanceAssignmentChoice(bpy.types.PropertyGroup):
    payload: bpy.props.StringProperty()
    warning: bpy.props.StringProperty()


def add_choice(items, label, payload):
    name = label
    index = 2
    while name in items:
        name = f'{label} [{index}]'
        index += 1
    item = items.add()
    item.name, item.payload = name, json.dumps(payload)
    return item


class NWO_OT_FindPerformanceTaskUses(bpy.types.Operator):
    bl_idname = 'nwo.find_performance_task_uses'
    bl_label = 'Find Performance Uses'
    bl_description = 'Find performances assigned to the selected objective or task'
    bl_options = {'INTERNAL'}
    whole_objective: bpy.props.BoolProperty(options={'SKIP_SAVE'})
    results: bpy.props.CollectionProperty(type=NWO_PerformanceAssignmentChoice, options={'SKIP_SAVE'})
    use: bpy.props.StringProperty(name='Assignment', options={'SKIP_SAVE'})

    def invoke(self, context, _event):
        try:
            draft, self.stamp = inspection(context, self.whole_objective)
            self.results.clear()
            with performances.open_editor(draft) as (editor, _):
                for path, target, name in assignments(editor, self.stamp[3], children=self.whole_objective):
                    label = f'{name} · Assignment {path[-1] + 1}'
                    if self.whole_objective:
                        label += ' · ' + target_label(editor.objective_table, target)
                    add_choice(self.results, label, (path, target))
            if not self.results:
                self.report({'INFO'}, 'No performances use this selection.')
                return {'CANCELLED'}
            self.use = self.results[0].name if len(self.results) == 1 else ''
            return context.window_manager.invoke_props_dialog(self, width=490, confirm_text='Open Assignment')
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}

    def draw(self, _context):
        self.layout.prop_search(self, 'use', self, 'results')

    def execute(self, context):
        try:
            _, stamp = inspection(context, self.whole_objective)
            if getattr(self, 'stamp', None) != stamp:
                raise ValueError('The scenario or its assignments changed. Find the uses again.')
            selected = self.results.get(self.use)
            if selected is None:
                raise ValueError('Choose a performance assignment.')
            return bpy.ops.nwo.scenario_editing(mode='MISSION', scenario=stamp[1], performance_assignment=selected.payload)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}


class NWO_OT_ReassignPerformanceTaskUses(bpy.types.Operator):
    bl_idname = 'nwo.reassign_performance_task_uses'
    bl_label = 'Reassign Performance Uses'
    bl_description = 'Move performance assignments for this objective or task to a new target'
    bl_options = {'INTERNAL', 'UNDO'}

    whole_objective: bpy.props.BoolProperty(options={'SKIP_SAVE'})
    destinations: bpy.props.CollectionProperty(type=NWO_PerformanceAssignmentChoice, options={'SKIP_SAVE'})
    destination: bpy.props.StringProperty(name='New Target', options={'SKIP_SAVE'})

    def invoke(self, context, _event):
        try:
            draft, self.stamp = inspection(context, self.whole_objective)
            origin = self.stamp[3]
            self.destinations.clear()
            with performances.open_editor(draft) as (editor, _):
                current = tuple(assignments(editor, origin, children=self.whole_objective))
                self.count = len(current)
                table = editor.objective_table
                self.origin_label = target_label(table, origin)
                for parent, name in table.choices():
                    if parent != origin:
                        choice = add_choice(self.destinations, name, parent)
                        if self.whole_objective:
                            _, missing = tasks.match_objective_tasks(table, origin, parent, (ref for _, ref, _ in current))
                            if missing:
                                choice.warning = json.dumps(list(dict.fromkeys(missing)))
                    if self.whole_objective:
                        continue
                    for reference, _ in table.choices(parent):
                        if reference != origin:
                            add_choice(self.destinations, target_label(table, reference), reference)
            if not self.count:
                self.report({'INFO'}, 'No performance assignments use this selection.')
                return {'CANCELLED'}
            self.destination = ''
            return context.window_manager.invoke_props_dialog(self, width=430, confirm_text='Reassign')
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}

    def draw(self, _context):
        self.layout.label(text=self.origin_label)
        self.layout.label(text=f'{self.count} performance {"assignment" if self.count == 1 else "assignments"}')
        self.layout.prop_search(self, 'destination', self, 'destinations')
        if self.whole_objective:
            self.layout.label(text='Assigned tasks follow unique matching names.')
            selected = self.destinations.get(self.destination)
            if selected is not None and selected.warning:
                box = self.layout.box()
                box.alert = True
                box.label(text='No unique match for these tasks', icon='ERROR')
                missing = json.loads(selected.warning)
                for name in missing[:6]:
                    box.label(text=name)
                if len(missing) > 6:
                    box.label(text=f'And {len(missing) - 6} more')

    def execute(self, context):
        from . import objectives

        try:
            draft, stamp = inspection(context, self.whole_objective)
            if getattr(self, 'stamp', None) != stamp or not objectives.editable(context):
                raise ValueError('The selection or its assignments changed. Open Reassign Uses again.')
            selected = self.destinations.get(self.destination)
            if selected is None:
                raise ValueError('Choose a new target.')
            target = tuple(json.loads(selected.payload))
            with performances.open_editor(draft) as (editor, before):
                origin = stamp[3]
                if target == origin or editor.objective_table.name(target) is None:
                    raise ValueError('Choose a different named objective or task.')
                current = tuple(assignments(editor, origin, children=self.whole_objective))
                if not current:
                    raise ValueError('No performance assignments still use this selection.')
                if self.whole_objective:
                    replacements, missing = tasks.match_objective_tasks(
                        editor.objective_table, origin, target, (ref for _, ref, _ in current))
                    if missing:
                        raise ValueError(f'Reassign or add matching tasks first. No unique match for {", ".join(dict.fromkeys(missing))}.')
                else:
                    replacements = {origin: target}
                operations = [
                    ['TASK_TARGET', list(path[:-1]), path[-1], list(replacements[ref])]
                    for path, ref, _ in current
                ]
                for operation in operations:
                    tags.operate(editor, operation)
                editor.validate()
                draft.operations = json.dumps([*json.loads(draft.operations), *operations], separators=(',', ':'))
                performances.remember(draft, editor, before, json.loads(draft.path), draft.index)
            return {'FINISHED'}
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}


classes = (NWO_PerformanceAssignmentChoice, NWO_OT_FindPerformanceTaskUses, NWO_OT_ReassignPerformanceTaskUses)
