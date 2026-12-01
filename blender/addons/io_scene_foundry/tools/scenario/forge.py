"""Edit Reach's Forge settings, categories, entries and variants in Blender."""
from pathlib import Path
from uuid import uuid4

import bpy

from ...tags import scenario_forge as tags
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from . import workspaces


BRANCHES = ('categories', 'entries', 'variants')
FILTER = ';'.join('*.' + extension for extension in tags.EXTENSIONS)


def draft_for(context):
    return getattr(context.scene, 'nwo_spawn_settings', None)


def editable(draft):
    if not draft or not draft.source or not draft.forge.ready:
        return False
    from .spawn_settings import baseline
    catalogue = baseline(draft.baseline).forge
    return catalogue is not None and catalogue.compatibility is not None


def changed(self, _context):
    from .spawn_settings import dirty
    dirty(self.id_data)


def selected(parent, branch):
    rows = getattr(parent, branch)
    return rows[parent.index] if 0 <= parent.index < len(rows) else None


def parent_for(draft, depth):
    parent = draft.forge
    for branch in BRANCHES[:depth]:
        parent = selected(parent, branch)
        if parent is None:
            break
    return parent


def row_value(row, depth):
    if depth == 2:
        return tags.Variant(row.name, row.tag_path, row.model)
    child = tuple(row_value(v, depth + 1) for v in getattr(row, BRANCHES[depth + 1]))
    if depth == 1:
        return tags.Entry(row.name, row.maximum, row.price, row.version, child)
    return tags.Palette(row.name, row.extra_flags | int(row.hidden), row.version, child)


def set_row(row, data, depth):
    if depth == 2:
        row.uid = uuid4().hex
        row.name, row.tag_path, row.model = data.display, data.path, data.model
        return
    row.name, row.version = data.name, data.version
    if depth == 1:
        row.maximum, row.price = data.maximum, data.price
        children = data.variants
    else:
        row.hidden, row.extra_flags = bool(data.flags & 1), data.flags & ~1
        children = data.entries
    rows = getattr(row, BRANCHES[depth + 1])
    for child in children:
        set_row(rows.add(), child, depth + 1)
    row.index = 0 if rows else -1


def value(forge):
    return tags.Forge(tuple(forge.origin), forge.budget, tuple(row_value(row, 0) for row in forge.categories))


def load(forge, model):
    forge.origin, forge.budget = model.origin, model.budget
    forge.categories.clear()
    for row in model.palettes:
        set_row(forge.categories.add(), row, 0)
    forge.index = 0 if forge.categories else -1
    forge.ready = True


class NWO_ForgeVariant(bpy.types.PropertyGroup):
    uid: bpy.props.StringProperty()
    name: bpy.props.StringProperty(name='Display Name Key', update=changed)
    tag_path: bpy.props.StringProperty(update=changed)
    model: bpy.props.StringProperty(name='Model Variant', update=changed)


class NWO_ForgeEntry(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(name='Entry Name Key', update=changed)
    maximum: bpy.props.IntProperty(name='Maximum In Play', update=changed)
    price: bpy.props.IntProperty(name='Price Per Instance', update=changed)
    version: bpy.props.IntProperty(name='Minimum Thorage Version', min=-32768, max=32767, update=changed)
    variants: bpy.props.CollectionProperty(type=NWO_ForgeVariant)
    index: bpy.props.IntProperty(default=-1)


class NWO_ForgeCategory(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(name='Category Name Key', update=changed)
    version: bpy.props.IntProperty(name='Minimum Thorage Version', min=-32768, max=32767, update=changed)
    hidden: bpy.props.BoolProperty(name='Superforge Only', update=changed)
    extra_flags: bpy.props.IntProperty(options={'HIDDEN'})
    entries: bpy.props.CollectionProperty(type=NWO_ForgeEntry)
    index: bpy.props.IntProperty(default=-1)


class NWO_ForgeSettings(bpy.types.PropertyGroup):
    ready: bpy.props.BoolProperty(options={'HIDDEN'})
    origin: bpy.props.FloatVectorProperty(name='Origin (WU)', size=3, update=changed,
        description='World-unit origin for Forge map variant coordinates')
    budget: bpy.props.FloatProperty(name='Budget', update=changed,
        description='Budget used when Reach creates a Forge map variant. New variants use whole numbers')
    categories: bpy.props.CollectionProperty(type=NWO_ForgeCategory)
    index: bpy.props.IntProperty(default=-1)


class NWO_OT_ForgeRow(bpy.types.Operator):
    bl_idname = 'nwo.forge_row'
    bl_label = 'Edit Forge Catalogue'
    bl_options = {'UNDO', 'INTERNAL'}
    depth: bpy.props.IntProperty(min=0, max=2, options={'HIDDEN', 'SKIP_SAVE'})
    action: bpy.props.EnumProperty(items=(('ADD', 'Add', ''), ('REMOVE', 'Remove', ''),
        ('DUPLICATE', 'Duplicate', ''), ('UP', 'Move Up', ''), ('DOWN', 'Move Down', '')))

    @classmethod
    def poll(cls, context):
        return editable(draft_for(context))

    def execute(self, context):
        draft = draft_for(context)
        parent = parent_for(draft, self.depth)
        if parent is None:
            return {'CANCELLED'}
        branch = BRANCHES[self.depth]
        rows, index = getattr(parent, branch), parent.index
        row = selected(parent, branch)
        if self.action != 'ADD' and row is None:
            return {'CANCELLED'}
        if self.action in ('ADD', 'DUPLICATE'):
            if len(rows) >= tags.LIMITS[self.depth]:
                self.report({'ERROR'}, 'This Forge list is full.')
                return {'CANCELLED'}
            if self.action == 'DUPLICATE':
                item = row_value(row, self.depth)
                target = index + 1
            else:
                item = (tags.Palette, tags.Entry, tags.Variant)[self.depth]()
                target = len(rows)
            set_row(rows.add(), item, self.depth)
            rows.move(len(rows) - 1, target)
            parent.index = target
        elif self.action == 'REMOVE':
            rows.remove(index)
            parent.index = min(index, len(rows) - 1)
        else:
            target = index + (1 if self.action == 'DOWN' else -1)
            if not 0 <= target < len(rows):
                return {'CANCELLED'}
            rows.move(index, target)
            parent.index = target
        changed(draft, context)
        return {'FINISHED'}


class NWO_OT_ForgeTag(bpy.types.Operator):
    bl_idname = 'nwo.forge_tag'
    bl_label = 'Choose Forge Object Tag'
    bl_options = {'UNDO', 'INTERNAL'}
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(default=FILTER, options={'HIDDEN', 'SKIP_SAVE'})
    source: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    uid: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    clear: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return NWO_OT_ForgeRow.poll(context)

    def invoke(self, context, event):
        if self.clear:
            return self.execute(context)
        draft = draft_for(context)
        entry = parent_for(draft, 2)
        row = selected(entry, 'variants') if entry else None
        if row is None:
            return {'CANCELLED'}
        self.source, self.uid = draft.source, row.uid
        self.filepath = str(Path(draft.root) / row.tag_path) if row.tag_path else draft.root + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        draft = draft_for(context)
        try:
            if self.source and self.source != draft.source:
                raise ValueError('The scenario changed while choosing a Forge tag.')
            entry = parent_for(draft, 2)
            row = selected(entry, 'variants') if entry else None
            if row is None or (self.uid and row.uid != self.uid):
                raise ValueError('Select the Forge object variant again.')
            if self.clear:
                row.tag_path = ''
                return {'FINISHED'}
            root = Path(draft.root)
            relative = Path(self.filepath).absolute().relative_to(root).as_posix()
            with read_only_tags(), ScenarioDocument(draft.source, tags_root=root, game='reach', must_exist=True) as doc:
                row.tag_path = tags.validate_reference(doc, relative)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_UL_ForgeRows(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        path = getattr(item, 'tag_path', '')
        layout.label(text=item.name or (Path(path).stem if path else 'Unnamed'))


class NWO_PT_ForgeCatalogue(bpy.types.Panel):
    bl_label = 'Forge Catalogue'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB
    bl_parent_id = 'NWO_PT_SpawnSettings'
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        draft = draft_for(context)
        return bool(draft and draft.forge.ready)

    def draw(self, context):
        draft = draft_for(context)
        forge = draft.forge
        can_edit = editable(draft)
        layout = self.layout
        if not can_edit:
            layout.label(text='Forge catalogue is read-only for this scenario layout.', icon='INFO')
        settings = layout.column()
        settings.enabled = can_edit
        settings.prop(forge, 'budget')
        settings.prop(forge, 'origin')
        parent = forge
        for depth, title in enumerate(('Categories', 'Entries', 'Object Variants')):
            panel = layout.box()
            panel.label(text=title)
            branch = BRANCHES[depth]
            row = panel.row()
            row.template_list('NWO_UL_ForgeRows', branch, parent, branch, parent, 'index', rows=3)
            item = selected(parent, branch)
            if can_edit:
                controls = row.column(align=True)
                for action, icon in (('ADD', 'ADD'), ('REMOVE', 'REMOVE'), ('DUPLICATE', 'DUPLICATE'),
                                     ('UP', 'TRIA_UP'), ('DOWN', 'TRIA_DOWN')):
                    if action == 'ADD' or item is not None:
                        operator = controls.operator('nwo.forge_row', text='', icon=icon)
                        operator.action, operator.depth = action, depth
            if item is None:
                return
            details = panel.column(align=True)
            details.enabled = can_edit
            details.prop(item, 'name')
            if depth < 2:
                if can_edit:
                    details.prop(item, 'version')
                if depth == 0:
                    details.prop(item, 'hidden')
                else:
                    details.prop(item, 'maximum')
                    details.prop(item, 'price')
            else:
                if can_edit:
                    tag = details.row(align=True)
                    tag.operator('nwo.forge_tag', text=Path(item.tag_path).name or 'Choose Object Tag', icon='FILEBROWSER')
                    if item.tag_path:
                        tag.operator('nwo.forge_tag', text='', icon='X').clear = True
                else:
                    details.prop(item, 'tag_path', text='Object Tag')
                details.prop(item, 'model')
            parent = item


CLASSES = (NWO_ForgeVariant, NWO_ForgeEntry, NWO_ForgeCategory, NWO_ForgeSettings, NWO_OT_ForgeRow,
           NWO_OT_ForgeTag, NWO_UL_ForgeRows)
