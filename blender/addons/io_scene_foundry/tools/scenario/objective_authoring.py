"""Undoable objective and task tree operations in the Scenario Editing workspace."""
from collections import Counter

import bpy

from ...game.sapien_edit_status import Phase
from ...tags import scenario_objective_structure as tree
from . import objective_draft


KINDS = (('OBJECTIVE', 'Objective', ''), ('TASK', 'Task', ''))
_parents = {}


def available(context):
    from . import objectives
    return bool(objectives.browser(context) and not objectives._catalog.has_separate_ai_tags
                and context.scene.library is None and context.scene.override_library is None)


def selection(context):
    from . import objectives
    state = objectives.browser(context)
    task = objectives.task(state)
    return state.objective_index, task.index if task else -1


def publish(context, data, oi, ti=-1):
    from . import objectives
    objective_draft.populate(context.scene, data)
    draft = context.scene.nwo_objective_draft
    draft.selected_objective, draft.selected_task = oi, ti
    objective_draft.changed(draft, context)
    # A new child should be visible immediately even if its parent was folded.
    for row in objectives.browser(context).tasks:
        row.collapsed = False


class NWO_OT_AddObjectiveEntry(bpy.types.Operator):
    bl_idname = 'nwo.add_objective_entry'
    bl_label = 'Add Objective or Task'
    bl_description = 'Stage a new objective or task; commit it with Save Scenario Tag'
    bl_options = {'UNDO'}
    kind: bpy.props.EnumProperty(items=KINDS, options={'HIDDEN'})
    name: bpy.props.StringProperty(name='Name')
    child: bpy.props.BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})
    gate: bpy.props.BoolProperty(name='Gate', default=False, options={'SKIP_SAVE'},
                                 description='A container task that controls its child tasks')

    @classmethod
    def poll(cls, context):
        return available(context)

    def invoke(self, context, event):
        self.gate = False
        data = objective_draft.snapshot(context.scene)
        oi, _ = selection(context)
        names = [o['name'] for o in data if not o.get('deleted')] if self.kind == 'OBJECTIVE' else (
            [t['fields']['tag_name'] for t in data[oi]['tasks'] if not t.get('deleted')] if oi >= 0 else [])
        prefix = 'objective' if self.kind == 'OBJECTIVE' else 'task'
        used = {name.casefold() for name in names}
        self.name = next(f'{prefix}_{i}' for i in range(1, 1000) if f'{prefix}_{i}' not in used)
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        self.layout.prop(self, 'name')
        if self.kind == 'TASK':
            self.layout.prop(self, 'gate')

    def execute(self, context):
        from . import objectives
        data = objective_draft.snapshot(context.scene)
        oi, ti = selection(context)
        try:
            if self.kind == 'OBJECTIVE':
                if len(data) >= 64:
                    raise ValueError('A scenario supports 64 objectives. Save pending deletions before adding another.')
                tree.validate_name(self.name, [o['name'] for o in data if not o.get('deleted')], 'Objective')
                data.append(dict(name=self.name, first=-1, tasks=[]))
                oi, ti = len(data) - 1, -1
            else:
                if not objectives.editable(context) or (self.child and ti < 0):
                    raise ValueError('Select an editable objective or a parent task first.')
                ti = tree.add_task(data[oi], self.name, ti if self.child else -1, gate=self.gate)
            publish(context, data, oi, ti)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_RenameObjectiveEntry(bpy.types.Operator):
    bl_idname = 'nwo.rename_objective_entry'
    bl_label = 'Rename Objective or Task'
    bl_description = 'Rename this entry; update any script source references separately'
    bl_options = {'UNDO'}
    kind: bpy.props.EnumProperty(items=KINDS, options={'HIDDEN'})
    name: bpy.props.StringProperty(name='Name')

    @classmethod
    def poll(cls, context):
        from . import objectives
        return available(context) and objectives.objective(objectives.browser(context)) is not None

    def invoke(self, context, event):
        oi, ti = selection(context)
        row = objective_draft.snapshot(context.scene)[oi]
        if self.kind == 'TASK' and ti < 0:
            return {'CANCELLED'}
        self.name = row['name'] if self.kind == 'OBJECTIVE' else row['tasks'][ti]['fields']['tag_name']
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        data = objective_draft.snapshot(context.scene)
        oi, ti = selection(context)
        if self.kind == 'TASK' and ti < 0:
            return {'CANCELLED'}
        target = data[oi] if self.kind == 'OBJECTIVE' else data[oi]['tasks'][ti]['fields']
        field = 'name' if self.kind == 'OBJECTIVE' else 'tag_name'
        if target[field] == self.name:
            return {'FINISHED'}
        others = ([o['name'] for i, o in enumerate(data) if i != oi and not o.get('deleted')] if self.kind == 'OBJECTIVE'
                  else [t['fields']['tag_name'] for i, t in enumerate(data[oi]['tasks']) if i != ti and not t.get('deleted')])
        try:
            tree.validate_name(self.name, others, self.kind.title())
            target[field] = self.name
            publish(context, data, oi, ti)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_DeleteObjectiveEntry(bpy.types.Operator):
    bl_idname = 'nwo.delete_objective_entry'
    bl_label = 'Delete Objective or Task Branch'
    bl_description = 'Delete the selected objective or task and its descendants; references are cleared on Save Scenario Tag'
    bl_options = {'UNDO'}
    kind: bpy.props.EnumProperty(items=KINDS, options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return NWO_OT_RenameObjectiveEntry.poll(context)

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event,
            message='Delete this objective and all its tasks?' if self.kind == 'OBJECTIVE' else 'Delete this task and all its children?',
            confirm_text='Delete', icon='WARNING')

    def execute(self, context):
        data = objective_draft.snapshot(context.scene)
        oi, ti = selection(context)
        if self.kind == 'TASK' and ti < 0:
            return {'CANCELLED'}
        try:
            if self.kind == 'OBJECTIVE':
                data[oi]['deleted'] = True
                oi = next((i for i, o in enumerate(data) if not o.get('deleted')), -1)
                ti = -1
            else:
                parent = data[oi]['tasks'][ti]['parent']
                tree.delete_task(data[oi], ti)
                ti = parent
            publish(context, data, oi, ti)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def parents(self, context):
    from . import objectives
    state = objectives.browser(context)
    oi, ti = selection(context)
    data = objective_draft.snapshot(context.scene)
    excluded = tree.branch(data[oi], ti) if oi >= 0 and ti >= 0 else set()
    active = objectives.objective(state)
    result = [('-1', 'Objective Root', 'Make this a top-level task', 0, 0)]
    if active:
        paths = {}
        for row, task in enumerate(active.tasks):
            paths[row] = (paths[task.parent_row] + ' / ' if task.parent_row >= 0 else '') + task.name
        counts = Counter(paths.values())
        for row, task in enumerate(active.tasks):
            if task.index not in excluded:
                label = paths[row] if counts[paths[row]] == 1 else f'{paths[row]} [{task.index + 1}]'
                result.append((str(task.index), label, 'Move the branch under this task', 0, task.index + 1))
    key = tuple(result)
    if key not in _parents:
        _parents[key] = result
    return _parents[key]


class NWO_OT_ReparentObjectiveTask(bpy.types.Operator):
    bl_idname = 'nwo.reparent_objective_task'
    bl_label = 'Change Task Parent'
    bl_description = 'Move this branch to another parent within its objective, or to the objective root'
    bl_options = {'UNDO'}
    parent: bpy.props.EnumProperty(name='Parent', items=parents)

    @classmethod
    def poll(cls, context):
        from . import objectives
        return objectives.editable(context) and objectives.selected_draft(context) is not None

    def invoke(self, context, event):
        oi, ti = selection(context)
        self.parent = str(objective_draft.snapshot(context.scene)[oi]['tasks'][ti]['parent'])
        return context.window_manager.invoke_props_dialog(self, width=420)

    def execute(self, context):
        data = objective_draft.snapshot(context.scene)
        oi, ti = selection(context)
        try:
            if tree.reparent(data[oi], ti, int(self.parent)):
                publish(context, data, oi, ti)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_RetryObjectiveSync(bpy.types.Operator):
    bl_idname = 'nwo.retry_objective_sync'
    bl_label = 'Retry Objective Sync'
    bl_description = 'Apply the current Blender objective and task draft to Sapien again'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        from .ai_authoring import live_controller
        controller = live_controller(context)
        if controller is None or controller.authoring_busy or not available(context):
            return False
        result = controller.readiness.features.get('objectives')
        return bool(result and result.phase in {Phase.PENDING, Phase.CONFLICT})

    def execute(self, context):
        from ..game_view_sapien import changed
        changed(context.scene)
        return {'FINISHED'}


classes = (NWO_OT_AddObjectiveEntry, NWO_OT_RenameObjectiveEntry, NWO_OT_DeleteObjectiveEntry, NWO_OT_ReparentObjectiveTask,
           NWO_OT_RetryObjectiveSync)
