"""Device-group authoring in Halo Objects; previews never edit saved defaults."""
import json
import time
from pathlib import Path
from uuid import uuid4

import bpy

from ...tags import scenario_devices as tags
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from ...tags.scenario_objects import object_fields
from ..game_view_sapien_objects import changed


def rows(draft):
    return [dict(key=r.key, native=r.native, name=r.name, initial=r.initial,
                 flags=(r.flags & ~1) | int(r.once), folder=r.folder, deleted=r.deleted) for r in draft.groups]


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


def members(context):
    from .object_edits import markers
    from . import lights
    from ...game.object_transform import key
    draft = context.scene.nwo_device_groups
    source = Path(draft.source).relative_to(Path(draft.root)).as_posix()
    for ob in markers(context.scene):
        if key(ob.nwo.scenario_object_source_scenario) != key(source): continue
        for field in object_fields('reach', ob.nwo.scenario_object_type):
            if field.index_block == 'device groups': yield ob, ob.nwo, field.property_name()
    light_draft = lights.draft_for(context.scene)
    if light_draft and light_draft.collection and Path(light_draft.source) == Path(draft.source):
        for ob in light_draft.collection.all_objects:
            if lights.ROW in ob:
                for field in lights.tags.DEVICE_LINKS:
                    yield ob, ob.nwo_scenario_light, field


class NWO_DeviceGroup(bpy.types.PropertyGroup):
    key: bpy.props.StringProperty()
    native: bpy.props.IntProperty(default=-1)
    name: bpy.props.StringProperty(name='Name', update=changed)
    initial: bpy.props.FloatProperty(name='Initial Value', min=0, max=1, update=changed)
    flags: bpy.props.IntProperty()
    once: bpy.props.BoolProperty(name='Can Change Only Once', update=changed)
    folder: bpy.props.IntProperty(default=-1)
    deleted: bpy.props.BoolProperty(update=changed)


class NWO_DeviceGroupDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    root: bpy.props.StringProperty()
    revision: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty()
    groups: bpy.props.CollectionProperty(type=NWO_DeviceGroup)
    active: bpy.props.IntProperty()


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
    action: bpy.props.EnumProperty(items=[('ADD','Add Group',''),('DELETE','Delete Group',''),('SELECT','Select Members','')])

    def execute(self, context):
        draft = context.scene.nwo_device_groups
        if not draft.source: return {'CANCELLED'}
        if self.action == 'ADD':
            if len(draft.groups) >= 128:
                self.report({'ERROR'}, 'All 128 device-group slots are in use, including reserved deleted slots'); return {'CANCELLED'}
            names = {r.name.casefold() for r in draft.groups if not r.deleted}
            index = 1
            while f'device_group_{index}' in names: index += 1
            row = draft.groups.add(); row.key = uuid4().hex; row.name = f'device_group_{index}'
            draft.active = len(draft.groups)-1
        elif not 0 <= draft.active < len(draft.groups) or draft.groups[draft.active].deleted:
            return {'CANCELLED'}
        elif self.action == 'DELETE':
            draft.groups[draft.active].deleted = True
            count = 0
            for _, props, field in members(context):
                if getattr(props, field) == draft.active:
                    setattr(props, field, -1); count += 1
            draft.active = next((i for i, r in enumerate(draft.groups) if not r.deleted), 0)
            self.report({'INFO'}, f'Deleted group and cleared {count} Blender assignments; tag references are cleared on sync/save')
        else:
            for ob in context.selected_objects: ob.select_set(False)
            selected = {ob for ob, props, field in members(context) if getattr(props, field) == draft.active
                        and ob.name in context.view_layer.objects and ob.visible_get()}
            for ob in selected:
                if ob.name in context.view_layer.objects: ob.select_set(True)
            if selected: context.view_layer.objects.active = next(iter(selected))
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
        context.window_manager.invoke_search_popup(self); return {'RUNNING_MODAL'}
    def execute(self, context):
        from . import lights
        from ...game.object_transform import key
        ob = context.object
        draft = context.scene.nwo_device_groups
        if not ob or not draft.source:
            return {'CANCELLED'}
        if lights.ROW in ob:
            light_draft = lights.draft_for(context.scene)
            if (self.field not in lights.tags.DEVICE_LINKS or not light_draft or not light_draft.collection
                    or Path(light_draft.source) != Path(draft.source) or ob.name not in light_draft.collection.all_objects):
                return {'CANCELLED'}
            props = ob.nwo_scenario_light
        else:
            valid = {field.property_name() for field in object_fields('reach', ob.nwo.scenario_object_type)
                     if field.index_block == 'device groups'}
            source = Path(draft.source).relative_to(Path(draft.root)).as_posix()
            if self.field not in valid or key(ob.nwo.scenario_object_source_scenario) != key(source):
                return {'CANCELLED'}
            props = ob.nwo
        index = int(self.group); groups = draft.groups
        if index != -1 and (not 0 <= index < len(groups) or groups[index].deleted): return {'CANCELLED'}
        setattr(props, self.field, index)
        return {'FINISHED'}


class NWO_OT_PreviewDeviceGroup(bpy.types.Operator):
    bl_idname = 'nwo.preview_device_group'
    bl_label = 'Preview Device Group'
    bl_description = 'Set a temporary live group value without changing its saved initial value'
    value: bpy.props.FloatProperty(min=0, max=1)
    reset: bpy.props.BoolProperty(default=False)
    def execute(self, context):
        from .object_authoring import controller
        from ...game import remote_device
        c = controller(context); draft = context.scene.nwo_device_groups
        if c is None or c.failed or c.future is not None or c.placements.error or c.placements.dirty:
            self.report({'ERROR'}, 'Wait for device-group edits to sync before previewing'); return {'CANCELLED'}
        if not 0 <= draft.active < len(draft.groups): return {'CANCELLED'}
        row = draft.groups[draft.active]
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
    source = Path(draft.source).relative_to(Path(draft.root)).as_posix()
    from ...game.object_transform import key
    if key(nwo.scenario_object_source_scenario) != key(source): return False
    name = field.property_name()
    draw_group_picker(layout, draft, getattr(nwo, name), field.path[-1].title(), name)
    return True


def draw_group_picker(layout, draft, index, label, field):
    name = ('None' if index == -1 else draft.groups[index].name
            if 0 <= index < len(draft.groups) and not draft.groups[index].deleted else 'Missing Group')
    layout.label(text=label)
    layout.operator('nwo.assign_device_group', text=name, icon='DOWNARROW_HLT').field = field


def draw(layout, context):
    box = layout.box(); box.label(text='Device Groups')
    draft = context.scene.nwo_device_groups
    if not draft.source:
        box.operator('nwo.load_device_groups', icon='IMPORT'); return
    row = box.row(); row.template_list('NWO_UL_DeviceGroups','',draft,'groups',draft,'active',rows=3)
    col = row.column(align=True)
    col.operator('nwo.edit_device_groups',text='',icon='ADD').action = 'ADD'
    col.operator('nwo.edit_device_groups',text='',icon='REMOVE').action = 'DELETE'
    if not 0 <= draft.active < len(draft.groups) or draft.groups[draft.active].deleted: return
    item = draft.groups[draft.active]
    box.prop(item,'initial'); box.prop(item,'once')
    box.operator('nwo.edit_device_groups',text='Select Members',icon='RESTRICT_SELECT_OFF').action = 'SELECT'
    from .object_authoring import controller
    if controller(context) is not None:
        row = box.row(align=True)
        row.operator('nwo.preview_device_group',text='Preview 0').value = 0
        row.operator('nwo.preview_device_group',text='Preview 1').value = 1
        row.operator('nwo.preview_device_group',text='Reset Preview').reset = True


classes = (NWO_DeviceGroup, NWO_DeviceGroupDraft, NWO_UL_DeviceGroups, NWO_OT_LoadDeviceGroups,
           NWO_OT_EditDeviceGroups, NWO_OT_AssignDeviceGroup, NWO_OT_PreviewDeviceGroup)

def register():
    for cls in classes: bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_device_groups = bpy.props.PointerProperty(type=NWO_DeviceGroupDraft)

def unregister():
    del bpy.types.Scene.nwo_device_groups
    for cls in reversed(classes): bpy.utils.unregister_class(cls)
