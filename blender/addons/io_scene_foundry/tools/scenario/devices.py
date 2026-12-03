"""Device-group authoring in Halo Objects; previews never edit saved defaults."""
import json
import time
from pathlib import Path
from uuid import uuid4

import bpy

from ...tags import scenario_devices as tags
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from ...tags.scenario_markers import editor_folder_table, folder_chain, folder_options
from ...tags.scenario_objects import object_fields
from ..game_view_sapien_objects import changed


def rows(draft):
    return [dict(key=r.key, native=r.native, name=r.name, initial=r.initial,
                 flags=(r.flags & ~1) | int(r.once), folder=r.folder, deleted=r.deleted,
                 **({'folder_path': r.folder_path} if r.folder_path else {})) for r in draft.groups]


def matching(scene, path):
    draft = scene.nwo_device_groups
    return draft if draft.source and Path(draft.source).resolve() == Path(path).resolve() else None


def begin(context, path, root):
    draft = context.scene.nwo_device_groups
    path, root = Path(path).resolve(), Path(root).resolve()
    if matching(context.scene, path): return draft
    if draft.source and tags.encode(rows(draft)) != draft.baseline:
        raise ValueError('Save or undo the current device-group edits before opening another scenario')
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        data, revision = tags.snapshot(doc), tags.revision(doc)
    return load_snapshot(draft, path, root, data, revision)


def load_snapshot(draft, path, root, data, revision):
    draft.groups.clear()
    for row in data:
        item = draft.groups.add()
        for name in ('key','native','name','initial','flags','folder','deleted'): setattr(item, name, row[name])
        item.folder_path = row.get('folder_path', '')
        item.once = bool(row['flags'] & 1)
    draft.source, draft.root = str(path), str(root)
    draft.revision, draft.baseline = revision, tags.encode(data)
    draft.active = next((i for i, r in enumerate(data) if not r['deleted']), 0)
    changed()
    return draft


def edit_for(scene, path):
    draft = matching(scene, path)
    return tags.Edit(draft.revision, draft.baseline, tags.encode(rows(draft))) if draft else None


def accept(scene, path, saved):
    draft = matching(scene, path)
    if draft is None or saved is None: return lambda: None
    old = draft.revision, draft.baseline, [r.native for r in draft.groups]
    draft.revision, draft.baseline = saved.revision, saved.data
    for item, row in zip(draft.groups, json.loads(saved.data)): item.native = row['native']
    changed()
    def restore():
        draft.revision, draft.baseline = old[:2]
        for item, native in zip(draft.groups, old[2]): item.native = native
        changed()
    return restore


def members(context, channel='BOTH', selection=None):
    from . import lights, placement_tools
    from .object_collections import source_key
    draft = context.scene.nwo_device_groups
    source = source_key(Path(draft.source).relative_to(Path(draft.root)))
    for ob in context.scene.objects if selection is None else selection:
        if not placement_tools.matches(ob, source):
            continue
        for field in object_fields('reach', ob.nwo.scenario_object_type):
            if field.index_block == 'device groups' and (channel == 'BOTH' or field.path[-1] == channel + ' group'):
                yield ob, ob.nwo, field.property_name()
    light_draft = lights.draft_for(context.scene)
    if light_draft and light_draft.collection and Path(light_draft.source) == Path(draft.source):
        lights_in_draft = light_draft.collection.all_objects
        for ob in lights_in_draft if selection is None else selection:
            if lights.ROW in ob and (selection is None or ob.name in lights_in_draft):
                for field in lights.tags.DEVICE_LINKS:
                    if channel == 'BOTH' or field == channel + '_group':
                        yield ob, ob.nwo_scenario_light, field


def set_membership(links, target):
    changes = [(ob, props, field, old) for ob, props, field in links if (old := getattr(props, field)) != target]
    for ob, props, field, _ in changes:
        if ob.library or ob.override_library or len(ob.users_scene) > 1 or props.is_property_readonly(field):
            raise ValueError(f'{ob.name} must be editable and belong to this scene alone to change its device group.')
    applied = []
    try:
        for change in changes:
            _, props, field, _ = change
            setattr(props, field, target)
            applied.append(change)
    except (RuntimeError, TypeError, ValueError):
        for _, props, field, value in reversed(applied):
            setattr(props, field, value)
        raise
    return len(changes)


def copy_name(label, names):
    stem = label if label.isascii() and not any(c in label for c in '\0\r\n"') else 'device_group'
    serial = 1
    while True:
        suffix = '_copy' if serial == 1 else f'_copy_{serial}'
        name = stem[:31 - len(suffix)] + suffix
        if name.casefold() not in names:
            return name
        serial += 1


class NWO_DeviceGroup(bpy.types.PropertyGroup):
    key: bpy.props.StringProperty()
    native: bpy.props.IntProperty(default=-1)
    name: bpy.props.StringProperty(name='Name', update=changed)
    initial: bpy.props.FloatProperty(name='Initial Value', min=0, max=1, update=changed)
    flags: bpy.props.IntProperty()
    once: bpy.props.BoolProperty(name='Can Change Only Once', update=changed)
    folder: bpy.props.IntProperty(default=-1)
    folder_path: bpy.props.StringProperty(options={'HIDDEN'})
    deleted: bpy.props.BoolProperty(update=changed)


class NWO_DeviceGroupDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    root: bpy.props.StringProperty()
    revision: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty()
    groups: bpy.props.CollectionProperty(type=NWO_DeviceGroup)
    active: bpy.props.IntProperty()
    channel: bpy.props.EnumProperty(name='Membership', items=(
        ('BOTH', 'Power & Position', 'Work with both group assignments'),
        ('power', 'Power', 'Work with power group assignments'),
        ('position', 'Position', 'Work with position group assignments')))


class NWO_UL_DeviceGroups(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.prop(item, 'name', text='', emboss=False, icon='LINKED')

    def filter_items(self, context, data, propname):
        return [0 if r.deleted or self.filter_name and self.filter_name.casefold() not in r.name.casefold()
                else self.bitflag_filter_item for r in getattr(data, propname)], []


class NWO_OT_LoadDeviceGroups(bpy.types.Operator):
    bl_idname = 'nwo.load_device_groups'
    bl_label = 'Load Device Groups'
    bl_options = {'UNDO'}

    def execute(self, context):
        from .scenario_save import toolbar_source
        from .trigger_volumes import source_path
        try: begin(context, *source_path(toolbar_source(context)))
        except (ValueError, OSError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc)); return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_EditDeviceGroups(bpy.types.Operator):
    bl_idname = 'nwo.edit_device_groups'
    bl_label = 'Edit Device Groups'
    bl_options = {'REGISTER', 'UNDO'}
    action: bpy.props.EnumProperty(items=[
        ('ADD', 'Add Group', ''), ('DELETE', 'Delete Group', ''), ('SELECT', 'Select Members', ''),
        ('DUPLICATE', 'Duplicate Group', 'Copy the group defaults into a new group'),
        ('ASSIGN', 'Assign Selection', 'Set the selected devices and lights to this group'),
        ('REMOVE', 'Remove Selection', 'Clear matching assignments to this group on selected devices and lights')])

    def execute(self, context):
        draft = context.scene.nwo_device_groups
        if not draft.source: return {'CANCELLED'}
        index = draft.active
        if self.action != 'ADD' and (not 0 <= index < len(draft.groups) or draft.groups[index].deleted):
            return {'CANCELLED'}
        if self.action in {'ADD', 'DUPLICATE'}:
            if len(draft.groups) >= 128:
                self.report({'ERROR'}, 'All 128 device-group slots are in use, including reserved deleted slots'); return {'CANCELLED'}
            names = {r.name.casefold() for r in draft.groups if not r.deleted}
            row = draft.groups.add()
            row.key = uuid4().hex
            if self.action == 'DUPLICATE':
                original = draft.groups[index]
                row.name = copy_name(original.name, names)
                row.initial, row.flags, row.once, row.folder = original.initial, original.flags, original.once, original.folder
                row.folder_path = original.folder_path
            else:
                serial = 1
                while f'device_group_{serial}' in names: serial += 1
                row.name = f'device_group_{serial}'
            draft.active = len(draft.groups)-1
        elif self.action == 'DELETE':
            assigned = (link for link in members(context) if getattr(link[1], link[2]) == index)
            try:
                count = set_membership(assigned, -1)
            except (ValueError, TypeError, RuntimeError) as exc:
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
            draft.groups[index].deleted = True
            draft.active = next((i for i, r in enumerate(draft.groups) if not r.deleted), 0)
            self.report({'INFO'}, f'Deleted group and cleared {count} Blender assignments; tag references are cleared on sync/save')
        elif self.action == 'SELECT':
            selectable = set(context.selectable_objects)
            selected = {ob for ob, props, field in members(context, draft.channel)
                        if ob in selectable and getattr(props, field) == index}
            if not selected:
                self.report({'INFO'}, 'No visible members for this assignment.')
                return {'CANCELLED'}
            for ob in context.selected_objects: ob.select_set(False)
            for ob in selected:
                ob.select_set(True)
            context.view_layer.objects.active = min(selected, key=lambda ob: ob.name)
            return {'FINISHED'}
        else:
            links = members(context, draft.channel, set(context.selected_objects))
            clearing = self.action == 'REMOVE'
            try:
                count = set_membership((link for link in links if not clearing or getattr(link[1], link[2]) == index),
                                       -1 if clearing else index)
            except (ValueError, TypeError, RuntimeError) as exc:
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
            if not count:
                self.report({'INFO'}, 'No matching assignments to change on the selected devices or lights.')
                return {'CANCELLED'}
            self.report({'INFO'}, f'Updated {count} device group assignments.')
        changed()
        return {'FINISHED'}


_items = []
class NWO_OT_AssignDeviceGroup(bpy.types.Operator):
    bl_idname = 'nwo.assign_device_group'
    bl_label = 'Assign Device Group'
    bl_options = {'UNDO'}
    bl_property = 'group'
    field: bpy.props.StringProperty(options={'HIDDEN'})
    def items(self, context):
        global _items
        _items = [('-1','None','No device group',0)] + [(str(i), r.name, '', i+1)
            for i, r in enumerate(context.scene.nwo_device_groups.groups) if not r.deleted]
        return _items
    group: bpy.props.EnumProperty(name='Group', items=items)
    def invoke(self, context, event):
        draft = context.scene.nwo_device_groups
        self.assignment_context = (draft.source, context.object.session_uid if context.object else None,
                                   tuple(row.key for row in draft.groups))
        context.window_manager.invoke_search_popup(self); return {'RUNNING_MODAL'}
    def execute(self, context):
        ob = context.object
        draft = context.scene.nwo_device_groups
        if not ob or not draft.source:
            return {'CANCELLED'}
        if (hasattr(self, 'assignment_context') and self.assignment_context !=
                (draft.source, ob.session_uid, tuple(row.key for row in draft.groups))):
            self.report({'ERROR'}, 'The placement or device groups changed. Choose the assignment again.')
            return {'CANCELLED'}
        index = int(self.group); groups = draft.groups
        if index != -1 and (not 0 <= index < len(groups) or groups[index].deleted): return {'CANCELLED'}
        links = [link for link in members(context, selection=(ob,)) if link[2] == self.field]
        if not links:
            return {'CANCELLED'}
        try:
            set_membership(links, index)
        except (ValueError, TypeError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_DeviceGroupFolder(bpy.types.Operator):
    bl_idname = 'nwo.device_group_editor_folder'
    bl_label = 'Choose Device Group Editor Folder'
    bl_options = {'UNDO'}
    bl_property = 'folder'

    def items(self, context):
        return folder_options(getattr(self, 'folders', ()))

    folder: bpy.props.EnumProperty(name='Editor Folder', items=items, options={'SKIP_SAVE'})

    def invoke(self, context, event):
        draft = context.scene.nwo_device_groups
        if not draft.source or not 0 <= draft.active < len(draft.groups) or draft.groups[draft.active].deleted:
            return {'CANCELLED'}
        try:
            with read_only_tags(), ScenarioDocument(draft.source, tags_root=draft.root, game='reach', must_exist=True) as doc:
                self.folders = editor_folder_table(doc)
        except (ValueError, RuntimeError, OSError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.owner = draft.source, draft.groups[draft.active].key
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        draft = context.scene.nwo_device_groups
        if not 0 <= draft.active < len(draft.groups):
            return {'CANCELLED'}
        group = draft.groups[draft.active]
        if group.deleted or getattr(self, 'owner', None) != (draft.source, group.key):
            self.report({'ERROR'}, 'The selected device group changed. Choose its editor folder again.')
            return {'CANCELLED'}
        try:
            slot = int(self.folder)
            path = tags.encode(folder_chain(self.folders, slot)) if slot != -1 else ''
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        group.folder, group.folder_path = slot, path
        changed()
        return {'FINISHED'}


class NWO_OT_PreviewDeviceGroup(bpy.types.Operator):
    bl_idname = 'nwo.preview_device_group'
    bl_label = 'Preview Device Group'
    bl_description = 'Set a temporary live group value without changing its saved initial value'
    value: bpy.props.FloatProperty(name='Preview Value', min=0, max=1, options={'SKIP_SAVE'})
    reset: bpy.props.BoolProperty(default=False, options={'SKIP_SAVE'})
    custom: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        if not self.custom:
            return self.execute(context)
        draft = context.scene.nwo_device_groups
        if not 0 <= draft.active < len(draft.groups) or draft.groups[draft.active].deleted:
            return {'CANCELLED'}
        row = draft.groups[draft.active]
        self.group_identity = draft.source, row.key
        self.value = row.initial
        return context.window_manager.invoke_props_dialog(self, title='Preview Device Group', confirm_text='Apply')

    def draw(self, context):
        self.layout.prop(self, 'value', slider=True)

    def execute(self, context):
        from .object_authoring import controller
        from ...game import remote_device
        c = controller(context); draft = context.scene.nwo_device_groups
        if c is None or c.failed or c.future is not None or c.placements.error or c.placements.dirty:
            self.report({'ERROR'}, 'Wait for device-group edits to sync before previewing'); return {'CANCELLED'}
        if not 0 <= draft.active < len(draft.groups): return {'CANCELLED'}
        row = draft.groups[draft.active]
        if self.custom and getattr(self, 'group_identity', None) != (draft.source, row.key):
            self.report({'ERROR'}, 'The selected device group changed. Open its preview again.')
            return {'CANCELLED'}
        writer = c.state.get('placements')
        if row.deleted or not writer or row.key not in writer.devices.values:
            self.report({'ERROR'}, 'Sync this device group before previewing'); return {'CANCELLED'}
        expression = remote_device.command('reach','GROUP_IMMEDIATE',group=row.name,
                                           value=row.initial if self.reset else self.value)
        if self.reset:
            flags = remote_device.command('reach','GROUP_ONCE',group=row.name,enabled=row.once)
            expression = f'(begin {flags} {expression})'
        def preview(client, deadline):
            writer.check()
            client.request(expression, max(.001, deadline-time.monotonic()))
            writer.check()
            return 'Device preview updated; saved defaults unchanged'
        c.submit(preview, timeout=5)
        return {'FINISHED'}


def draw_assignment(layout, context, nwo, field):
    draft = context.scene.nwo_device_groups
    ob = context.object
    if not draft.source or not ob: return False
    from . import placement_tools
    from .object_collections import source_key
    if not placement_tools.matches(ob, source_key(Path(draft.source).relative_to(draft.root))): return False
    name = field.property_name()
    draw_group_picker(layout, draft, getattr(nwo, name), field.path[-1].title(), name)
    return True


def draw_group_picker(layout, draft, index, label, field):
    name = ('None' if index == -1 else draft.groups[index].name
            if 0 <= index < len(draft.groups) and not draft.groups[index].deleted else 'Missing Group')
    layout.label(text=label)
    picker = layout.row(align=True)
    picker.operator_context = 'INVOKE_DEFAULT'
    picker.operator('nwo.assign_device_group', text=name, icon='DOWNARROW_HLT').field = field


def draw(layout, context):
    box = layout.box(); box.label(text='Device Groups')
    draft = context.scene.nwo_device_groups
    if not draft.source:
        box.operator('nwo.load_device_groups', icon='IMPORT'); return
    row = box.row(); row.template_list('NWO_UL_DeviceGroups','',draft,'groups',draft,'active',rows=3)
    col = row.column(align=True)
    col.operator('nwo.edit_device_groups',text='',icon='ADD').action = 'ADD'
    col.operator('nwo.edit_device_groups',text='',icon='REMOVE').action = 'DELETE'
    col.operator('nwo.edit_device_groups',text='',icon='DUPLICATE').action = 'DUPLICATE'
    if not 0 <= draft.active < len(draft.groups) or draft.groups[draft.active].deleted: return
    item = draft.groups[draft.active]
    box.prop(item,'initial'); box.prop(item,'once')
    folder = 'No Editor Folder' if item.folder < 0 else f'Folder {item.folder}'
    if item.folder_path:
        folder = '/'.join(row[1] for _, row in json.loads(item.folder_path)) or folder
    picker = box.row()
    picker.operator_context = 'INVOKE_DEFAULT'
    picker.operator('nwo.device_group_editor_folder', text=folder, icon='FILE_FOLDER')
    box.prop(draft, 'channel')
    row = box.row(align=True)
    row.operator('nwo.edit_device_groups', text='Assign Selected').action = 'ASSIGN'
    row.operator('nwo.edit_device_groups', text='Remove Selected').action = 'REMOVE'
    box.operator('nwo.edit_device_groups',text='Select Members',icon='RESTRICT_SELECT_OFF').action = 'SELECT'
    from .object_authoring import controller
    if controller(context) is not None:
        row = box.row(align=True)
        row.operator_context = 'INVOKE_DEFAULT'
        row.label(text='Preview')
        row.operator('nwo.preview_device_group',text='0').value = 0
        row.operator('nwo.preview_device_group',text='1').value = 1
        row.operator('nwo.preview_device_group',text='Value…').custom = True
        row.operator('nwo.preview_device_group',text='Reset').reset = True


classes = (NWO_DeviceGroup, NWO_DeviceGroupDraft, NWO_UL_DeviceGroups, NWO_OT_LoadDeviceGroups,
           NWO_OT_EditDeviceGroups, NWO_OT_AssignDeviceGroup, NWO_OT_DeviceGroupFolder, NWO_OT_PreviewDeviceGroup)

def register():
    for cls in classes: bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_device_groups = bpy.props.PointerProperty(type=NWO_DeviceGroupDraft)

def unregister():
    del bpy.types.Scene.nwo_device_groups
    for cls in reversed(classes): bpy.utils.unregister_class(cls)
