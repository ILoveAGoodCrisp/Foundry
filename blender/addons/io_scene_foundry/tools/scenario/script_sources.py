"""Reach mission source links and local HaloScript files."""
from dataclasses import asdict
import json
from pathlib import Path, PureWindowsPath

import bpy

from ... import utils
from ...tags import scenario_script_sources as tags
from ...tags.scenario_save_history import transaction
from . import save_history, workspaces


def source(context):
    from ..haloscript_scripts import source
    return source(context)


def draft_for(scene):
    return getattr(scene, 'nwo_script_sources', None)


def entries(draft):
    groups = [[] for _ in json.loads(draft.baseline)]
    for row in draft.links:
        split = tags.SplitInput(**json.loads(row.split_stamp)) if row.split_stamp else None
        groups[row.group].append(tags.Link(row.tag, row.write_tag, row.create_source, row.restore_source, split))
    return tuple(tuple(group) for group in groups)


def edit_for(scene, path, root):
    draft = draft_for(scene)
    if draft is None or (draft.source, draft.root) != (str(path), str(root)) or not draft.revision:
        return None
    groups = entries(draft)
    baseline = tuple(tuple(group) for group in json.loads(draft.baseline))
    desired = tuple(tuple(link.tag for link in group) for group in groups)
    if desired != baseline or tags.pending(groups):
        return tags.Edit(draft.revision, groups)
    return None


def check_saved_text(edit, root):
    if edit is None:
        return
    sources = {tags.paths(root, link.tag)[1].resolve() for group in edit.groups for link in group
               if link.tag and (link.write_tag or link.restore_source) and not link.create_source}
    for text in bpy.data.texts:
        if text.filepath and text.is_dirty and Path(bpy.path.abspath(text.filepath)).resolve() in sources:
            raise ValueError(f'Save the edited HaloScript source {text.name} before updating its saved files.')


def append(draft, group, link):
    row = draft.links.add()
    row.tag, row.group = link.tag, group
    row.write_tag, row.create_source = link.write_tag, link.create_source
    row.restore_source = link.restore_source
    row.split_stamp = json.dumps(asdict(link.split)) if link.split is not None else ''
    return row


def apply(draft, groups):
    index = draft.active
    draft.links.clear()
    for group, links in enumerate(groups):
        for link in links:
            append(draft, group, link)
    draft.active = max(0, min(index, len(draft.links) - 1))


def set_catalog(draft, catalog):
    draft.revision = catalog.revision
    draft.baseline = json.dumps(catalog.groups)
    apply(draft, tuple(tuple(tags.Link(name) for name in group) for group in catalog.groups))


def accept_saved(scene, saved):
    if saved is None:
        return lambda: None
    draft = draft_for(scene)
    revision, baseline, groups = draft.revision, draft.baseline, entries(draft)
    set_catalog(draft, saved.catalog)

    def restore():
        draft.revision, draft.baseline = revision, baseline
        apply(draft, groups)

    return restore


class NWO_ScriptSourceLink(bpy.types.PropertyGroup):
    tag: bpy.props.StringProperty()
    group: bpy.props.IntProperty(min=0)
    write_tag: bpy.props.BoolProperty()
    create_source: bpy.props.BoolProperty()
    restore_source: bpy.props.BoolProperty()
    split_stamp: bpy.props.StringProperty(options={'HIDDEN'})


class NWO_ScriptSourcesDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    root: bpy.props.StringProperty()
    revision: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty()
    links: bpy.props.CollectionProperty(type=NWO_ScriptSourceLink)
    active: bpy.props.IntProperty(min=0)


class NWO_UL_ScriptSources(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        name = PureWindowsPath(item.tag).stem if item.tag else 'Empty Link'
        layout.label(text=name, icon='FILE_TEXT' if item.tag else 'DOT')
        if item.group:
            layout.label(text=f'Group {item.group + 1}')
        if item.write_tag or item.restore_source or item.split_stamp:
            layout.label(text='Pending', icon='TIME')


class NWO_OT_ScriptSources(bpy.types.Operator):
    bl_idname = 'nwo.script_sources'
    bl_label = 'Edit Script Sources'
    bl_options = {'UNDO'}

    action: bpy.props.EnumProperty(items=(
        ('LOAD', 'Load Script Sources', ''), ('RELOAD', 'Discard Draft and Reload', ''),
        ('ADD', 'Link Source Tag', ''), ('REPLACE', 'Replace Link', ''),
        ('LOCAL', 'Link Local .hsc', ''), ('NEW', 'New Local Script', ''),
        ('REFRESH', 'Refresh Source Tag', ''), ('RESTORE', 'Restore Missing .hsc', ''), ('REMOVE', 'Remove Link', ''),
        ('UP', 'Move Up', ''), ('DOWN', 'Move Down', ''),
    ), options={'HIDDEN', 'SKIP_SAVE'})
    filepath: bpy.props.StringProperty(name='Source Tag', subtype='FILE_PATH', options={'SKIP_SAVE'})
    name: bpy.props.StringProperty(name='Script Name', options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        scene = context.scene
        return (scene is not None and scene.library is None and scene.override_library is None
                and utils.get_game() == 'reach')

    def invoke(self, context, event):
        if self.action in {'ADD', 'REPLACE', 'LOCAL', 'NEW'}:
            return context.window_manager.invoke_props_dialog(self)
        if self.action == 'RELOAD':
            return context.window_manager.invoke_confirm(self, event, message='Discard pending script source changes?')
        return self.execute(context)

    def draw(self, context):
        if self.action in {'ADD', 'REPLACE'}:
            self.layout.prop(self, 'filepath')
        else:
            self.layout.prop(self, 'name')

    def selected_link(self, draft):
        index = draft.active
        if not 0 <= index < len(draft.links):
            raise ValueError('Select a script source link.')
        return index, draft.links[index]

    def tag_name(self, root):
        path = Path(self.filepath)
        if self.filepath.startswith('//'):
            path = Path(bpy.path.abspath(self.filepath))
        if path.is_absolute():
            try:
                path = path.relative_to(root)
            except ValueError as exc:
                raise ValueError('Choose a source tag inside this project’s tags folder.') from exc
        return str(tags.relative_tag(str(path)))

    def execute(self, context):
        try:
            path, root = source(context)
            draft = draft_for(context.scene)
            if self.action in {'LOAD', 'RELOAD'}:
                with transaction(save_history.floor_reads(context.scene, path)):
                    catalog = tags.read(path, root)
                draft.source, draft.root = str(path), str(root)
                set_catalog(draft, catalog)
                return {'FINISHED'}
            if (draft.source, draft.root) != (str(path), str(root)) or not draft.revision:
                raise ValueError('Load Script Sources for the current scenario first.')
            if self.action in {'ADD', 'LOCAL', 'NEW'}:
                if self.action == 'ADD':
                    link = tags.Link(self.tag_name(root))
                else:
                    name = tags.local_tag(path, root, self.name.strip())
                    link = tags.Link(name, True, self.action == 'NEW')
                group = draft.links[draft.active].group if draft.links else 0
                if len(entries(draft)[group]) >= tags.LIMIT:
                    raise ValueError(f'This resource group already has {tags.LIMIT} source links.')
                index = sum(row.group <= group for row in draft.links)
                append(draft, group, link)
                draft.links.move(len(draft.links) - 1, index)
                draft.active = index
            else:
                index, row = self.selected_link(draft)
                if self.action == 'REPLACE':
                    row.tag = self.tag_name(root)
                    row.write_tag = row.create_source = row.restore_source = False
                    row.split_stamp = ''
                elif self.action in {'REFRESH', 'RESTORE'}:
                    tag, source_file = tags.paths(root, row.tag)
                    if not tag.is_relative_to(path.parent / 'scripts'):
                        raise ValueError('Choose a script tag from this scenario’s local scripts folder.')
                    if self.action == 'RESTORE':
                        if source_file.exists() or not tag.is_file():
                            raise ValueError('Restore requires a saved source tag and a missing .hsc file.')
                        row.write_tag = row.create_source = False
                        row.restore_source = True
                    else:
                        row.write_tag = True
                        row.restore_source = False
                    row.split_stamp = ''
                elif self.action == 'REMOVE':
                    draft.links.remove(index)
                    draft.active = max(0, min(index, len(draft.links) - 1))
                else:
                    other = index + (-1 if self.action == 'UP' else 1)
                    if 0 <= other < len(draft.links) and row.group == draft.links[other].group:
                        draft.links.move(index, other)
                        draft.active = other
            return {'FINISHED'}
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class NWO_ScriptSplitChoice(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty()
    detail: bpy.props.StringProperty()
    available: bpy.props.BoolProperty()
    selected: bpy.props.BoolProperty()


class NWO_UL_ScriptSplitChoices(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        toggle = row.row(align=True)
        toggle.enabled = item.available
        toggle.prop(item, 'selected', text='')
        row.label(text=item.name, icon='TEXT')
        row.label(text=item.detail)


class NWO_OT_PrepareScriptSplit(bpy.types.Operator):
    bl_idname = 'nwo.prepare_script_split'
    bl_label = 'Prepare Script Split'
    bl_description = 'Review local and embedded HaloScript sources for publishing with Save Scenario Tag'
    bl_options = {'UNDO'}

    choices: bpy.props.CollectionProperty(type=NWO_ScriptSplitChoice, options={'SKIP_SAVE'})
    active: bpy.props.IntProperty(options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return NWO_OT_ScriptSources.poll(context)

    def prepare(self, context):
        path, root = source(context)
        draft = draft_for(context.scene)
        if not draft.revision or (draft.source, draft.root) != (str(path), str(root)):
            raise ValueError('Load Script Sources for the current scenario first.')
        before = tags.Edit(draft.revision, entries(draft))
        group = draft.links[draft.active].group if 0 <= draft.active < len(draft.links) else 0
        with transaction(save_history.floor_reads(context.scene, path)):
            planned = tags.split_plan(path, root, before, group)
        self.choices.clear()
        for item in planned:
            choice = self.choices.add()
            choice.name, choice.detail = item.name, item.detail
            choice.available = choice.selected = item.link is not None
        self.active = 0
        self.plan = path, root, before, planned

    def invoke(self, context, event):
        try:
            self.prepare(context)
            return context.window_manager.invoke_props_dialog(self, width=630)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def draw(self, context):
        layout = self.layout
        layout.template_list('NWO_UL_ScriptSplitChoices', '', self, 'choices', self, 'active', rows=9)
        if self.active < len(self.choices):
            layout.label(text=self.choices[self.active].detail, icon='INFO')
        layout.label(text='Publish the selected sources with Save Scenario Tag.')

    def execute(self, context):
        try:
            if not hasattr(self, 'plan'):
                self.prepare(context)
            path, root, before, items = self.plan
            draft = draft_for(context.scene)
            if (source(context) != (path, root) or (draft.source, draft.root) != (str(path), str(root))
                    or draft.revision != before.revision or entries(draft) != before.groups):
                raise ValueError('The script source draft changed. Prepare the split again.')
            selected = tuple(item for item, choice in zip(items, self.choices) if choice.selected and item.link is not None)
            if not selected:
                self.report({'INFO'}, 'No eligible sources selected.')
                return {'CANCELLED'}
            apply(draft, tags.with_split(before.groups, selected))
            self.report({'INFO'}, f'Prepared {len(selected)} script source(s). Review the files before saving.')
            return {'FINISHED'}
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class NWO_OT_ScriptSourceFiles(bpy.types.Operator):
    bl_idname = 'nwo.script_source_files'
    bl_label = 'Review Script Source Changes'

    def invoke(self, context, event):
        try:
            path, root = source(context)
            edit = edit_for(context.scene, path, root)
            if edit is None:
                return {'CANCELLED'}
            self.files = tuple(file.relative_to(root.parent) for file in tags.file_writes(path, root, edit.groups))
            return context.window_manager.invoke_popup(self, width=560)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def draw(self, context):
        self.layout.label(text='Files Prepared for Save Scenario Tag')
        for path in self.files:
            self.layout.label(text=path.as_posix(), icon='FILE')

    def execute(self, context):
        return {'FINISHED'}


def draw(layout, context):
    draft = draft_for(context.scene)
    try:
        path, root = source(context)
    except (OSError, RuntimeError, ValueError) as exc:
        layout.label(text=str(exc), icon='INFO')
        return
    if not draft.revision or (draft.source, draft.root) != (str(path), str(root)):
        layout.operator('nwo.script_sources', text='Load Script Sources', icon='FILE_REFRESH').action = 'LOAD'
        return
    pending = edit_for(context.scene, path, root)
    row = layout.row(align=True)
    row.label(text=path.name, icon='SCENE_DATA')
    row.operator('nwo.script_sources', text='', icon='FILE_REFRESH').action = 'RELOAD' if pending else 'LOAD'
    row = layout.row()
    row.template_list('NWO_UL_ScriptSources', '', draft, 'links', draft, 'active', rows=5)
    side = row.column(align=True)
    side.operator('nwo.script_sources', text='', icon='ADD').action = 'ADD'
    side.operator('nwo.script_sources', text='', icon='REMOVE').action = 'REMOVE'
    side.separator()
    side.operator('nwo.script_sources', text='', icon='TRIA_UP').action = 'UP'
    side.operator('nwo.script_sources', text='', icon='TRIA_DOWN').action = 'DOWN'
    row = layout.row(align=True)
    row.operator('nwo.script_sources', text='New Local Script').action = 'NEW'
    row.operator('nwo.script_sources', text='Link Local .hsc').action = 'LOCAL'
    layout.operator('nwo.prepare_script_split', icon='DUPLICATE')
    if 0 <= draft.active < len(draft.links):
        entry = draft.links[draft.active]
        row = layout.row(align=True)
        row.operator('nwo.script_sources', text='Replace Link').action = 'REPLACE'
        if entry.tag:
            try:
                tag, script = tags.paths(root, entry.tag)
            except ValueError:
                layout.label(text='Invalid script source link', icon='ERROR')
            else:
                layout.label(text=entry.tag, icon='LINKED')
                if not entry.create_source:
                    row.operator('nwo.sapien_script_open', text='Open Source', icon='TEXT').filepath = str(script)
                    layout.operator('nwo.sapien_script_open', text='View Stored Text', icon='TEXT').stored_tag = entry.tag
                    if tag.is_relative_to(path.parent / 'scripts'):
                        row = layout.row(align=True)
                        row.operator('nwo.script_sources', text='Refresh Source Tag', icon='FILE_REFRESH').action = 'REFRESH'
                        row.operator('nwo.script_sources', text='Restore Missing .hsc', icon='RECOVER_LAST').action = 'RESTORE'
    if pending:
        layout.operator('nwo.script_source_files', icon='FILE_TEXT')


class NWO_PT_MissionScriptSources(bpy.types.Panel):
    bl_label = 'Script Sources'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return workspaces.mode(context.workspace) == 'MISSION' and utils.get_game() == 'reach'

    def draw(self, context):
        draw(self.layout, context)


classes = (NWO_ScriptSourceLink, NWO_ScriptSourcesDraft, NWO_UL_ScriptSources,
           NWO_OT_ScriptSources, NWO_ScriptSplitChoice, NWO_UL_ScriptSplitChoices,
           NWO_OT_PrepareScriptSplit, NWO_OT_ScriptSourceFiles, NWO_PT_MissionScriptSources)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_script_sources = bpy.props.PointerProperty(type=NWO_ScriptSourcesDraft)


def unregister():
    del bpy.types.Scene.nwo_script_sources
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
