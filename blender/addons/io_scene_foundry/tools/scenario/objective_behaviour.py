"""Behaviour, compiled-script selectors and objective settings for the inspector."""
from collections import Counter
from textwrap import wrap

import bpy

from ...tags import scenario_objective_behaviour as tags
from . import objective_draft

_choices = {}
KINDS = (('ZONE', 'Default Zone', ''), ('SQUAD', 'Follow Squad', ''), ('OPPOSING', 'Opposing Objective', ''),
         ('entry', 'Entry Script', ''), ('command', 'Command Script', ''), ('exhaustion', 'Exhaustion Script', ''))


def selection(context):
    from . import objectives
    state = objectives.browser(context)
    row = context.scene.nwo_objective_draft.objectives[state.objective_index]
    return state, row, objectives.selected_draft(context)


def choices(self, context):
    from . import objectives
    state, objective, task = selection(context)
    result = [('-1', 'None', '', 0, 0)]
    if self.kind == 'ZONE':
        result.extend((str(i), z.name, 'Default zone used by the objective editor', 0, i + 1)
                      for i, z in enumerate(objectives.navigation_catalog(state).zones) if not z.deleted)
    elif self.kind == 'SQUAD':
        from . import ai_task_references, ai_authoring
        names = ai_task_references.names(context.scene,'squad',objectives._catalog.squads)
        sources = ai_task_references.sources(context.scene)
        keys = sources['squad'] if sources else [f's:{i}' for i in range(len(names))]
        return ai_authoring.enum_items([('-1','None','')] + [(key,name or f'Squad {i}','Follow this scenario squad')
                                       for i,(key,name) in enumerate(zip(keys,names))])
    elif self.kind == 'OPPOSING':
        assigned = {e.objective for e in objective.settings.opposing}
        result.extend((str(i), o.name, 'Add an opposing objective', 0, i + 1)
                      for i, o in enumerate(context.scene.nwo_objective_draft.objectives)
                      if i != state.objective_index and i not in assigned and not o.deleted)
    else:
        available = [s for s in objectives._catalog.scripts if s.accepts(self.kind)]
        counts = Counter(s.name.casefold() for s in available)
        result.extend((str(s.index), s.name, f'{s.kind} · {s.returns} · no parameters', 0, s.index + 1)
                      for s in available if counts[s.name.casefold()] == 1)
    key = tuple(result)
    if key not in _choices:
        _choices[key] = result
    return _choices[key]


class NWO_OT_ObjectiveReference(bpy.types.Operator):
    bl_idname = 'nwo.objective_reference'
    bl_label = 'Choose Objective Reference'
    bl_description = 'Choose a scenario reference; script choices contain only compatible, already-compiled scripts'
    bl_options = {'UNDO'}
    bl_property = 'value'
    kind: bpy.props.EnumProperty(items=KINDS, options={'HIDDEN', 'SKIP_SAVE'})
    value: bpy.props.EnumProperty(name='Reference', items=choices, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        from . import objectives
        return objectives.editable(context)

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        from . import objectives
        state, objective, task = selection(context)
        if self.kind == 'SQUAD':
            from . import ai_task_references
            sources = ai_task_references.sources(context.scene)
            keys = sources['squad'] if sources else [f's:{i}' for i in range(len(objectives._catalog.squads))]
            if self.value != '-1' and self.value not in keys:
                self.report({'ERROR'},'That squad was removed. Choose another squad.')
                return {'CANCELLED'}
            index = keys.index(self.value) if self.value != '-1' else -1
        else:
            index = int(self.value)
        if self.kind == 'ZONE':
            objective.settings.zone = index
        elif self.kind == 'OPPOSING':
            if index < 0:
                return {'CANCELLED'}
            if len(objective.settings.opposing) >= 4:
                self.report({'ERROR'}, 'An objective supports at most four opposing objectives.')
                return {'CANCELLED'}
            if index == state.objective_index or any(e.objective == index for e in objective.settings.opposing):
                return {'CANCELLED'}
            with objective_draft.loading():
                entry = objective.settings.opposing.add()
                entry.objective = index
            objective_draft.changed(objective.settings, context)
        elif task is not None:
            if self.kind == 'SQUAD':
                task.behaviour.follow_squad = index
                task.behaviour.follow_squad_key = self.value if self.value != '-1' else ''
                objective_draft.changed(task.behaviour,context)
            else:
                script = next((s for s in objectives._catalog.scripts if s.index == index and s.accepts(self.kind)), None)
                if index >= 0 and script is None:
                    self.report({'ERROR'}, 'This script is no longer available. Reload the objectives after compiling.')
                    return {'CANCELLED'}
                setattr(task.behaviour, self.kind, script.name if script else '')
        return {'FINISHED'}


class NWO_OT_RemoveOpposingObjective(bpy.types.Operator):
    bl_idname = 'nwo.remove_opposing_objective'
    bl_label = 'Remove Opposing Objective'
    bl_options = {'UNDO'}
    index: bpy.props.IntProperty(options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return NWO_OT_ObjectiveReference.poll(context)

    def execute(self, context):
        _, row, _ = selection(context)
        if not 0 <= self.index < len(row.settings.opposing):
            return {'CANCELLED'}
        row.settings.opposing.remove(self.index)
        objective_draft.changed(row.settings, context)
        return {'FINISHED'}


def picker(layout, kind, text, icon='VIEWZOOM'):
    op = layout.operator('nwo.objective_reference', text=text or 'None', icon=icon)
    op.kind = kind


def draw_settings(layout, context, state):
    from . import objectives
    layout.prop(state, 'objective_settings', icon='TRIA_DOWN' if state.objective_settings else 'TRIA_RIGHT', emboss=False)
    if not state.objective_settings:
        return
    _, objective, _ = selection(context)
    box = layout.box()
    box.enabled = objectives.editable(context)
    settings = objective.settings
    zones = objectives.navigation_catalog(state).zones
    box.label(text='Default Zone')
    picker(box, 'ZONE', zones[settings.zone].name if 0 <= settings.zone < len(zones) else 'None', 'GROUP')
    for flag in tags.options('objective_flags'):
        box.prop_enum(settings, 'flags', flag)
    box.separator()
    box.label(text='Opposing Objectives')
    rows = context.scene.nwo_objective_draft.objectives
    for i, entry in enumerate(settings.opposing):
        row = box.row(align=True)
        label = rows[entry.objective].name if 0 <= entry.objective < len(rows) else 'Unresolved Objective'
        if 0 <= entry.objective < len(rows) and rows[entry.objective].deleted:
            label += ' (pending deletion)'
        row.label(text=label)
        row.operator('nwo.remove_opposing_objective', text='', icon='X').index = i
    row = box.row()
    row.enabled = len(settings.opposing) < 4
    picker(row, 'OPPOSING', 'Add Opposing Objective', 'ADD')


def draw_behaviour(layout, context, task):
    from . import objectives
    props = task.behaviour
    box = layout.box()
    box.use_property_split = True
    box.prop(props, 'follow')
    if props.follow == 'squad':
        from . import ai_task_references
        names = ai_task_references.names(context.scene,'squad',objectives._catalog.squads)
        index = ai_task_references.resolve(context.scene,'squad',props.follow_squad,props.follow_squad_key)
        picker(box, 'SQUAD', names[index] if 0 <= index < len(names) else 'Choose Follow Squad', 'GROUP')
    if props.follow != 'NONE':
        box.prop(props, 'follow_radius')
        box.prop(props, 'follow_z')
        if props.follow in {'player', 'lead player', 'player front'}:
            box.label(text='Follow Players')
            grid = box.grid_flow(columns=4, even_columns=True)
            grid.use_property_split = False
            for player in tags.options('players'):
                grid.prop_enum(props, 'players', player)
        if props.follow == 'player front':
            box.prop(props, 'front_radius')
        box.label(text='Distances are Halo world units')
    box = layout.box()
    box.label(text='Inhibit Behaviours')
    grid = box.grid_flow(columns=2, even_columns=True)
    for flag in tags.options('inhibit'):
        grid.prop_enum(props, 'inhibit', flag)
    box = layout.box()
    box.label(text='Inhibit on Difficulty')
    row = box.row(align=True)
    for flag in tags.options('difficulty'):
        row.prop_enum(props, 'difficulty', flag)
    box = layout.box()
    box.use_property_split = True
    box.prop(props, 'dialogue')
    box.prop(props, 'kungfu')


def draw_scripts(layout, context, task, item):
    from . import objectives
    box = layout.box()
    box.enabled = objectives.editable(context)
    box.label(text='Compiled Script Bindings')
    for key in tags.SCRIPTS:
        box.label(text=key.title() + ' Script')
        picker(box, key, getattr(task.behaviour, key) or 'None', 'SCRIPT')
    layout.label(text='Save binds existing scripts; it does not compile.')
    box = layout.box()
    box.label(text='Saved Activation Conditions', icon='TEXT')
    if not item.conditions:
        box.label(text='No activation condition')
    width = max(24, int(context.region.width / (8 * max(1, context.preferences.system.ui_scale))) - 5)
    for condition in item.conditions:
        box.label(text=f'{condition.name or "Condition"} · {condition.compile_state.title()}')
        for line in wrap(condition.source, width):
            box.label(text=line)
    layout.label(text='Compile separately, then reload the objectives.')


classes = (NWO_OT_ObjectiveReference, NWO_OT_RemoveOpposingObjective)
