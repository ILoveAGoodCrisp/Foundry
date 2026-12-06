"""Undoable editing of local environment preset drafts in World Settings."""
from dataclasses import asdict, replace
from functools import lru_cache
import json
from pathlib import Path

import bpy

from ...tags import scenario_environment_profiles as tags
from . import ai_frame_preview


KINDS = (('ambient_occlusion', 'Ambient Occlusion', ''), ('atmosphere', 'Atmosphere', ''),
         ('camera_effects', 'Camera Effects', ''), ('screen_effect', 'Screen Effect', ''),
         ('interpolators', 'Scenario Interpolators', ''), ('sound_effects', 'Sound Effects', ''),
         ('game_performance', 'Game Performance Throttles', ''), ('render_performance', 'Rendering Throttles', ''))
ROW_KINDS = tuple(item for item in KINDS if item[0] in {'atmosphere', 'screen_effect'})
ROW_LABELS = {'atmosphere': 'Underwater Setting', 'screen_effect': 'Screen Effect'}


@lru_cache(maxsize=12)
def decoded(data):
    return {kind: tags.Edit(**{**edit, 'changes': tuple(map(tuple, edit['changes'])),
                              'row_order': tuple(edit['row_order']) if edit.get('row_order') is not None else None})
            for kind, edit in json.loads(data).items()}


def drafts(draft):
    return decoded(draft.environment_profiles or '{}')


def set_edit(draft, kind, edit=None):
    edits = dict(drafts(draft))
    if edit is None:
        edits.pop(kind, None)
    else:
        edits[kind] = edit
    draft.environment_profiles = json.dumps({key: asdict(value) for key, value in edits.items()}, separators=(',', ':'))


def apply_links(draft, props, environment):
    edits = tuple(drafts(draft).values())
    if not edits:
        return environment, ()
    if environment is None:
        raise ValueError('Reopen World Settings before saving these environment presets.')
    paths = list(environment)
    for edit in edits:
        index = props.index(edit.kind)
        reference = edit.source if edit.reference is None else edit.reference
        if index >= len(paths) or paths[index] != reference:
            raise ValueError('The scenario reference changed. Discard the affected preset draft and open it again.')
        paths[index] = edit.destination
    return tuple(paths), edits


def identity(context, draft, kind):
    return (context.scene.session_uid, draft.source, draft.root, kind, getattr(draft, kind), drafts(draft).get(kind))


def open_preset(context, kind):
    from .spawn_settings import draft_for
    from .world_references import REFERENCE_FIELDS, tags as world_tags

    draft = draft_for(context.scene)
    assigned = getattr(draft, kind)
    performance = kind in tags.PERFORMANCE
    inherited = performance or kind == 'sound_effects'
    if not assigned and not inherited:
        raise ValueError('Choose an environment tag to use as the source preset.')
    field = REFERENCE_FIELDS[kind]
    owner = identity(context, draft, kind)
    existing = owner[-1]
    with ai_frame_preview.frame_document(context.scene, Path(draft.source), Path(draft.root)) as document:
        source = assigned
        if kind == 'sound_effects' and not source:
            source = tags.sound_effects.project_default(document)
            if not source:
                raise ValueError('Choose a sound effect collection first.')
        if performance and not source:
            source = world_tags.project_performance_path(document, field)
            if not source:
                raise ValueError('Choose a performance profile tag first. The project has no default assigned.')
        _, stamp, members = tags.load(document, field, source, row_order=existing.row_order if existing else None)
        if existing is not None and (existing.source, existing.stamp) != (source, stamp):
            raise ValueError('The source environment preset changed. Discard the draft and open the preset again.')
        edit = existing or tags.Edit(kind, source, stamp, tags.new_reference(document, field), (),
                                     reference=assigned if inherited else None)
    return owner, edit, members


def stage_preset(context, owner, edit, changes):
    from .spawn_settings import draft_for
    from .world_references import REFERENCE_FIELDS

    draft = draft_for(context.scene)
    if owner != identity(context, draft, edit.kind):
        raise ValueError('The scenario or its preset changed. Open the editor again.')
    edit = replace(edit, changes=tuple(changes))
    with ai_frame_preview.frame_document(context.scene, Path(draft.source), Path(draft.root)) as document:
        projected, values = tags.project(document, REFERENCE_FIELDS[edit.kind], edit)
        if edit.kind == 'interpolators':
            from ...tags.scenario_interpolators import check_replacement
            from ...tags.scenario_world_references import read_reference
            check_replacement(document, read_reference(document, 'interpolators'), edit.destination, projected=projected)
        elif edit.kind == 'sound_effects':
            from ...tags.scenario_world_references import read_reference
            original = read_reference(document, 'sound effect collection')
            tags.sound_effects.check_replacement(document, original, edit.destination, projected=projected)
    set_edit(draft, edit.kind, replace(edit, changes=values) if values or edit.payload or edit.row_order is not None else None)


def retained_changes(edit, members):
    edited = {(member.row, member.field) for member in members}
    return [change for change in edit.changes if change[:2] not in edited]


class NWO_EnvironmentChoice(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty()


class NWO_EnvironmentField(bpy.types.PropertyGroup):
    number: bpy.props.FloatProperty(precision=5)
    integer: bpy.props.IntProperty()
    enabled: bpy.props.BoolProperty()
    color: bpy.props.FloatVectorProperty(size=3, subtype='COLOR', soft_min=0., soft_max=1.)
    vector: bpy.props.FloatVectorProperty(size=3, precision=5)
    reference: bpy.props.StringProperty(subtype='FILE_PATH')
    option: bpy.props.StringProperty()
    text: bpy.props.StringProperty()
    choices: bpy.props.CollectionProperty(type=NWO_EnvironmentChoice)


VALUES = {'real': 'number', 'real fraction': 'number', 'real rgb color': 'color', 'real vector 3d': 'vector',
          'tag reference': 'reference', 'char enum': 'option', 'long enum': 'option', 'string id': 'text',
          'short integer': 'integer', 'long integer': 'integer', 'bool': 'enabled'}


class NWO_OT_EditEnvironmentProfile(bpy.types.Operator):
    bl_idname = 'nwo.edit_scenario_environment_profile'
    bl_label = 'Edit Local Environment Preset'
    bl_description = 'Stage a local copy with new settings for Save Scenario Tag'
    bl_options = {'UNDO', 'INTERNAL'}

    kind: bpy.props.EnumProperty(items=KINDS, options={'SKIP_SAVE'})
    preset_row: bpy.props.IntProperty(default=-1, options={'HIDDEN', 'SKIP_SAVE'})
    discard: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    fields: bpy.props.CollectionProperty(type=NWO_EnvironmentField, options={'SKIP_SAVE'})
    sections: bpy.props.CollectionProperty(type=NWO_EnvironmentChoice, options={'SKIP_SAVE'})
    section: bpy.props.StringProperty(name='Section', options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        from .spawn_settings import draft_for

        draft = draft_for(context.scene)
        return bool(draft and draft.source and draft.environment_tags_loaded)

    @classmethod
    def description(cls, context, props):
        return 'Discard the pending environment preset edits' if props.discard else cls.bl_description

    def invoke(self, context, _event):
        from .world_references import REFERENCE_FIELDS

        if self.discard:
            return self.execute(context)
        try:
            field = REFERENCE_FIELDS[self.kind]
            self.owner, self.copy, members = open_preset(context, self.kind)
            self.members = tuple(item for item in members if item.kind in VALUES)
            if not self.members:
                raise ValueError('This preset has no authored settings to edit.')
            changes = {(index, name): value for index, name, value in self.copy.changes}
            self.fields.clear()
            self.sections.clear()
            self.section = ''
            self.section_keys = {}
            for item in self.members:
                row = self.fields.add()
                setattr(row, VALUES[item.kind], changes.get((item.row, item.field), item.value))
                for option in item.choices:
                    row.choices.add().name = option
                if item.row >= 0:
                    label = f'{item.group} · {item.row + 1}' if self.kind == 'atmosphere' else item.group
                    if label not in self.section_keys:
                        self.section_keys[label] = item.row, item.group
                        self.sections.add().name = label
                        if not self.section:
                            self.section = label
            self.section = next((label for label, (index, _) in self.section_keys.items()
                                 if index == self.preset_row), self.section)
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        confirm = 'Stage Changes' if self.kind == 'interpolators' else 'Stage Preset'
        return context.window_manager.invoke_props_dialog(self, width=510, title=f'Edit {field[1]}', confirm_text=confirm)

    def draw(self, _context):
        layout = self.layout
        if self.kind in tags.PERFORMANCE:
            layout.label(text='Source · ' + Path(self.copy.source).stem, icon='FILE')
            layout.label(text='Save and reload Live View to use the local copy.', icon='INFO')
        groups = {}
        if len(self.sections) > 1:
            heading = {'atmosphere': 'Underwater Setting', 'interpolators': 'Channel',
                       'game_performance': 'Profile'}.get(self.kind, 'Section')
            layout.prop_search(self, 'section', self, 'sections', text=heading)
        selected = self.section_keys.get(self.section)
        for item, row in zip(self.members, self.fields, strict=True):
            group = item.row, item.group
            if item.row >= 0 and group != selected:
                continue
            if group not in groups:
                box = groups[group] = layout.box()
                box.label(text=item.group)
            box = groups[group]
            label = item.label
            value = VALUES[item.kind]
            if item.choices:
                box.prop_search(row, value, row, 'choices', text=label)
            else:
                box.prop(row, value, text=label)

    def execute(self, context):
        from .spawn_settings import draft_for

        draft = draft_for(context.scene)
        existing = drafts(draft).get(self.kind)
        if self.discard:
            if existing is None:
                return {'CANCELLED'}
            set_edit(draft, self.kind)
            return {'FINISHED'}
        try:
            if getattr(self, 'owner', None) != identity(context, draft, self.kind):
                raise ValueError('The scenario or its preset changed. Open the editor again.')
            changes = retained_changes(self.copy, self.members)
            for item, row in zip(self.members, self.fields, strict=True):
                value = getattr(row, VALUES[item.kind])
                if item.kind in ('real rgb color', 'real vector 3d'):
                    value = tuple(value)
                elif item.kind == 'tag reference' and value:
                    selection = Path(bpy.path.abspath(value)) if value.startswith('//') else Path(value)
                    if selection.is_absolute():
                        try:
                            value = selection.relative_to(draft.root).as_posix()
                        except ValueError:
                            raise ValueError(f'Choose a {item.label.lower()} tag within the project tags folder.') from None
                if value != item.value:
                    changes.append((item.row, item.field, value))
            stage_preset(context, self.owner, self.copy, changes)
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def row_names(kind, edit, members):
    _, name_field, _ = tags.PRESET_ROWS[tags.PROFILES[kind]]
    changes = {(index, name): value for index, name, value in edit.changes}
    return tuple(changes.get((item.row, name_field), item.value)
                 for item in members if item.row >= 0 and item.field == name_field)


class NWO_OT_BrowseEnvironmentPresetRows(bpy.types.Operator):
    bl_idname = 'nwo.browse_environment_preset_rows'
    bl_label = 'Edit Environment Preset'
    bl_description = 'Edit, add, duplicate or reorder rows in a local copy of the selected preset'
    bl_options = {'INTERNAL'}

    kind: bpy.props.EnumProperty(items=ROW_KINDS, options={'SKIP_SAVE'})

    def invoke(self, context, _event):
        try:
            self.owner, self.edit, members = open_preset(context, self.kind)
            self.names = row_names(self.kind, self.edit, members)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_popup(self, width=480)

    def draw(self, context):
        from .spawn_settings import draft_for

        layout = self.layout
        draft = draft_for(context.scene)
        if draft is None or self.owner != identity(context, draft, self.kind):
            layout.label(text='The scenario or its preset changed. Reopen the editor.', icon='INFO')
            return
        title = ROW_LABELS[self.kind]
        _, _, limit = tags.PRESET_ROWS[tags.PROFILES[self.kind]]
        room = len(self.names) < limit
        layout.label(text=Path(self.edit.source).stem, icon='FILE')
        toolbar = layout.row(align=True)
        if self.kind == 'atmosphere':
            toolbar.operator('nwo.edit_scenario_environment_profile', text='Edit Fog', icon='GREASEPENCIL').kind = self.kind
        elif self.names:
            toolbar.operator('nwo.edit_screen_falloffs', text='Edit Falloffs', icon='IPO_BEZIER')
        owner = repr((*self.owner, self.edit.stamp))
        add = toolbar.row(align=True)
        add.enabled = room
        op = add.operator('nwo.change_environment_preset_row', text=f'Add {title}', icon='ADD')
        op.kind, op.action, op.owner = self.kind, 'ADD', owner
        if not self.names:
            layout.label(text=f'No {title.lower()} rows.')
        for slot, name in enumerate(self.names):
            row = layout.row(align=True)
            op = row.operator('nwo.edit_scenario_environment_profile',
                              text=f'{slot + 1} · {name or "Unnamed"}', icon='GREASEPENCIL')
            op.kind, op.preset_row = self.kind, slot
            for action, icon, enabled in (('UP', 'TRIA_UP', slot > 0), ('DOWN', 'TRIA_DOWN', slot + 1 < len(self.names)),
                                          ('DUPLICATE', 'DUPLICATE', room), ('REMOVE', 'TRASH', True)):
                button = row.row(align=True)
                button.enabled = enabled
                op = button.operator('nwo.change_environment_preset_row', text='', icon=icon)
                op.kind, op.action, op.slot, op.owner = self.kind, action, slot, owner


class NWO_OT_ChangeEnvironmentPresetRow(bpy.types.Operator):
    bl_idname = 'nwo.change_environment_preset_row'
    bl_label = 'Change Environment Preset Row'
    bl_options = {'UNDO', 'INTERNAL'}

    kind: bpy.props.EnumProperty(items=ROW_KINDS, options={'SKIP_SAVE'})
    action: bpy.props.EnumProperty(items=(('ADD', 'Add', ''), ('DUPLICATE', 'Duplicate', ''), ('REMOVE', 'Remove', ''),
                                         ('UP', 'Move Up', ''), ('DOWN', 'Move Down', '')), options={'SKIP_SAVE'})
    slot: bpy.props.IntProperty(default=-1, options={'HIDDEN', 'SKIP_SAVE'})
    owner: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, _context, props):
        action = cls.bl_rna.properties['action'].enum_items[props.action].name
        return f'{action} · {ROW_LABELS[props.kind]}'

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event) if self.action == 'REMOVE' else self.execute(context)

    def execute(self, context):
        from .script_points import unique_name

        try:
            owner, edit, members = open_preset(context, self.kind)
            if self.owner and self.owner != repr((*owner, edit.stamp)):
                raise ValueError('The scenario or its preset changed. Reopen the editor.')
            names = row_names(self.kind, edit, members)
            _, name_field, limit = tags.PRESET_ROWS[tags.PROFILES[self.kind]]
            order = list(range(len(names)) if edit.row_order is None else edit.row_order)
            values = [{} for _ in order]
            for index, name, value in edit.changes:
                if index >= 0:
                    values[index][name] = value
            action, slot = self.action, self.slot
            if action in {'ADD', 'DUPLICATE'} and len(names) >= limit:
                raise ValueError(f'This preset already has Reach’s maximum of {limit} rows.')
            base_name = ROW_LABELS[self.kind].lower().replace(' ', '_')
            if action == 'ADD':
                order.append(None)
                values.append({name_field: unique_name(base_name, names)})
            elif not 0 <= slot < len(order):
                raise ValueError('Select a preset row.')
            elif action == 'DUPLICATE':
                name = names[slot]
                name = unique_name(f'{name or base_name}_copy', names)
                order.insert(slot + 1, order[slot])
                values.insert(slot + 1, {**values[slot], name_field: name})
            elif action == 'REMOVE':
                order.pop(slot)
                values.pop(slot)
            else:
                destination = slot - 1 if action == 'UP' else slot + 1
                if not 0 <= destination < len(order):
                    return {'CANCELLED'}
                order[slot], order[destination] = order[destination], order[slot]
                values[slot], values[destination] = values[destination], values[slot]
            changes = [change for change in edit.changes if change[0] < 0]
            changes.extend((i, name, value) for i, row in enumerate(values) for name, value in row.items())
            stage_preset(context, owner, replace(edit, row_order=tuple(order)), changes)
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


classes = (NWO_EnvironmentChoice, NWO_EnvironmentField, NWO_OT_EditEnvironmentProfile,
           NWO_OT_BrowseEnvironmentPresetRows, NWO_OT_ChangeEnvironmentPresetRow)
