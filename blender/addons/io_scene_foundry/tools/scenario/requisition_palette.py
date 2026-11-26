"""Requisition item controls in the Halo Mission Editing workspace."""
from pathlib import Path
from uuid import uuid4

import bpy

from ...tags import scenario_requisition_palette as tags
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from . import workspaces


PATHS = ('primary', 'secondary', 'tertiary')
SUBMENUS = tuple((label.upper(), label, '', i) for i, label in enumerate(tags.SUBMENUS)) + (
    ('IMPORTED', 'Imported Value', 'Retain the original submenu index', len(tags.SUBMENUS)),
)
PALETTES = tuple((label.split()[0].upper(), label.title().removesuffix(' Palette'), '', 1 << i)
                 for i, label in enumerate(tags.FLAGS))
FILTER = ';'.join('*.' + extension for extension in tags.GROUPS)


def draft_for(context):
    return getattr(context.scene, 'nwo_spawn_settings', None)


def changed(self, context):
    from .spawn_settings import dirty
    dirty(self.id_data)


def item_value(row):
    flags = int(row.extra_flags, 16) | sum(mask for key, _, _, mask in PALETTES if key in row.palettes)
    return tags.Item(tuple(getattr(row, field) for field in PATHS), row.display_key, row.category, row.maximum,
                     row.price, row.variant, row.bounty, row.fireteam_tier, row.frags, row.plasmas, flags)


def set_item(row, entry):
    if not row.uid:
        row.uid = uuid4().hex
    for field, path in zip(PATHS, entry.paths):
        setattr(row, field, path)
    row.display_key, row.category, row.maximum = entry.name, entry.category, entry.maximum
    row.price, row.variant, row.bounty = entry.price, entry.variant, entry.bounty
    row.fireteam_tier, row.frags, row.plasmas = entry.fireteam_tier, entry.frags, entry.plasmas
    row.palettes = {key for key, _, _, mask in PALETTES if mask & entry.flags}
    row.extra_flags = hex(entry.flags & ~tags.KNOWN_FLAGS)


def set_submenu(row, index):
    if 0 <= index < len(tags.SUBMENUS):
        row.category = index


class NWO_RequisitionItem(bpy.types.PropertyGroup):
    uid: bpy.props.StringProperty()
    primary: bpy.props.StringProperty(update=changed)
    secondary: bpy.props.StringProperty(update=changed)
    tertiary: bpy.props.StringProperty(update=changed)
    display_key: bpy.props.StringProperty(name='Display Name Key', update=changed)
    category: bpy.props.IntProperty(update=changed)
    submenu: bpy.props.EnumProperty(name='Submenu', items=SUBMENUS,
        get=lambda self: self.category if 0 <= self.category < len(tags.SUBMENUS) else len(tags.SUBMENUS), set=set_submenu)
    maximum: bpy.props.IntProperty(name='Maximum In Play', update=changed)
    price: bpy.props.FloatProperty(name='Price', update=changed)
    variant: bpy.props.StringProperty(name='Model Variant', update=changed)
    bounty: bpy.props.FloatProperty(name='Destruction Bounty', update=changed)
    fireteam_tier: bpy.props.IntProperty(name='Minimum Fireteam Tier', min=-32768, max=32767, update=changed,
        description='Reach tier index. Bronze is 0, Silver is 1 and Gold is 2')
    frags: bpy.props.IntProperty(name='Frag Grenades', min=-128, max=127, update=changed)
    plasmas: bpy.props.IntProperty(name='Plasma Grenades', min=-128, max=127, update=changed)
    palettes: bpy.props.EnumProperty(name='Enabled By Default', items=PALETTES, options={'ENUM_FLAG'}, update=changed)
    extra_flags: bpy.props.StringProperty(default='0', options={'HIDDEN'})


def selected(draft):
    return draft.requisitions[draft.requisition_index] if 0 <= draft.requisition_index < len(draft.requisitions) else None


class NWO_UL_RequisitionItems(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.label(text=item.display_key or Path(item.primary).stem or 'Unassigned Item')


class NWO_OT_RequisitionTag(bpy.types.Operator):
    bl_idname = 'nwo.requisition_tag'
    bl_label = 'Choose Requisition Tag'
    bl_options = {'UNDO', 'INTERNAL'}
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(default=FILTER, options={'HIDDEN', 'SKIP_SAVE'})
    slot: bpy.props.IntProperty(default=-1, min=-1, max=2, options={'HIDDEN', 'SKIP_SAVE'})
    source: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    uid: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        draft = draft_for(context)
        return bool(draft and draft.source and draft.requisition_ready)

    def invoke(self, context, event):
        draft = draft_for(context)
        row = selected(draft) if self.slot >= 0 else None
        if self.slot >= 0 and row is None:
            return {'CANCELLED'}
        self.source = draft.source
        self.uid = row.uid if row else ''
        path = getattr(row, PATHS[self.slot]) if row else ''
        self.filepath = str(Path(draft.root) / path) if path else draft.root + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        draft = draft_for(context)
        rows = draft.requisitions
        try:
            if self.source and self.source != draft.source:
                raise ValueError('The scenario changed while choosing a requisition tag.')
            index = (next((i for i, row in enumerate(rows) if row.uid == self.uid), -1)
                     if self.uid else draft.requisition_index)
            if self.slot >= 0 and not 0 <= index < len(rows):
                raise ValueError('Select the requisition item again.')
            if self.slot < 0 and len(rows) >= tags.LIMIT:
                raise ValueError('The playtest requisition palette is full.')
            root = Path(draft.root)
            relative = Path(self.filepath).absolute().relative_to(root).as_posix()
            with read_only_tags(), ScenarioDocument(draft.source, tags_root=root, game='reach', must_exist=True) as doc:
                path = tags.validate_reference(doc, relative)
            if self.slot >= 0:
                setattr(rows[index], PATHS[self.slot], path)
                draft.requisition_index = index
            else:
                category = tuple(tags.GROUPS).index(Path(path).suffix[1:])
                set_item(rows.add(), tags.Item((path, '', ''), category=category))
                draft.requisition_index = len(rows) - 1
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_EditRequisitionItem(bpy.types.Operator):
    bl_idname = 'nwo.edit_requisition_item'
    bl_label = 'Edit Requisition Item'
    bl_options = {'UNDO', 'INTERNAL'}
    action: bpy.props.EnumProperty(items=(('REMOVE', 'Remove Item', ''), ('DUPLICATE', 'Duplicate Item', ''),
                                         ('UP', 'Move Up', ''), ('DOWN', 'Move Down', ''), ('CLEAR', 'Clear Tag', '')))
    slot: bpy.props.IntProperty(min=0, max=2, options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return NWO_OT_RequisitionTag.poll(context) and selected(draft_for(context)) is not None

    def execute(self, context):
        draft = draft_for(context)
        rows, index = draft.requisitions, draft.requisition_index
        if self.action == 'DUPLICATE':
            if len(rows) >= tags.LIMIT:
                self.report({'ERROR'}, 'The playtest requisition palette is full.')
                return {'CANCELLED'}
            value = item_value(rows[index])
            set_item(rows.add(), value)
            rows.move(len(rows) - 1, index + 1)
            draft.requisition_index = index + 1
        elif self.action == 'REMOVE':
            rows.remove(index)
            draft.requisition_index = min(index, len(rows) - 1)
        elif self.action == 'CLEAR':
            setattr(rows[index], PATHS[self.slot], '')
        else:
            target = index + (1 if self.action == 'DOWN' else -1)
            if not 0 <= target < len(rows):
                return {'CANCELLED'}
            rows.move(index, target)
            draft.requisition_index = target
        changed(draft, context)
        return {'FINISHED'}


class NWO_PT_RequisitionPalette(bpy.types.Panel):
    bl_label = 'Playtest Requisition Palette'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB
    bl_parent_id = 'NWO_PT_SpawnSettings'
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        draft = draft_for(context)
        return bool(draft and draft.requisition_ready)

    def draw(self, context):
        draft = draft_for(context)
        rows = self.layout.row()
        rows.template_list('NWO_UL_RequisitionItems', 'requisition_items', draft, 'requisitions',
                           draft, 'requisition_index', rows=4)
        controls = rows.column(align=True)
        controls.operator('nwo.requisition_tag', text='', icon='ADD').slot = -1
        item = selected(draft)
        if item is None:
            return
        for action, icon in (('REMOVE', 'REMOVE'), ('DUPLICATE', 'DUPLICATE'), ('UP', 'TRIA_UP'), ('DOWN', 'TRIA_DOWN')):
            controls.operator('nwo.edit_requisition_item', text='', icon=icon).action = action
        fields = self.layout.column()
        fields.prop(item, 'display_key')
        for i, field in enumerate(PATHS):
            row = fields.row(align=True)
            path = getattr(item, field)
            label = ('Primary Tag', 'Second Tag', 'Third Tag')[i]
            row.operator('nwo.requisition_tag', text=Path(path).name if path else label, icon='FILEBROWSER').slot = i
            if path:
                clear = row.operator('nwo.edit_requisition_item', text='', icon='X')
                clear.action, clear.slot = 'CLEAR', i
        fields.prop(item, 'submenu')
        fields.prop(item, 'variant')
        fields.prop(item, 'price')
        fields.prop(item, 'bounty')
        fields.prop(item, 'maximum')
        fields.prop(item, 'fireteam_tier')
        row = fields.row(align=True)
        row.prop(item, 'frags')
        row.prop(item, 'plasmas')
        fields.label(text='Enabled By Default')
        fields.prop(item, 'palettes', text='', expand=True)


CLASSES = (NWO_RequisitionItem, NWO_UL_RequisitionItems, NWO_OT_RequisitionTag, NWO_OT_EditRequisitionItem)
