"""Edit Reach scavenger-hunt exports in Halo Mission Editing."""
from functools import lru_cache
import json
from pathlib import Path

import bpy

from ...tags import scenario_scavenger as tags
from . import workspaces


def draft_for(scene):
    return getattr(scene, 'nwo_scavenger_draft', None)


def changed(self, context):
    dirty(self.id_data)


def dirty(scene):
    from .. import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    sampler = getattr(controller, 'scavenger', None)
    if sampler and controller.view.scene == scene:
        sampler.dirty = True


def wanted(draft):
    return tuple(tags.Link(row.export_name, row.target_slot, row.target_id) for row in draft.links)


def edit_for(scene, path, root):
    draft = draft_for(scene)
    if not draft or not draft.source or (str(path), str(root)) != (draft.source, draft.root):
        return None
    before, after = tags.decode(draft.baseline), wanted(draft)
    return (before, after) if before != after else None


def apply_catalog(draft, catalog):
    draft.baseline = tags.encode(catalog.links)
    draft.names = json.dumps(catalog.names)
    draft.links.clear()
    for link in catalog.links:
        row = draft.links.add()
        row.export_name = link.name
        row.target_slot, row.target_id = link.slot, link.object_id
        row.target_label = target_label(catalog.names, link.slot)
    draft.index = min(max(0, draft.index), len(draft.links) - 1)


def target_label(names, slot):
    if slot == -1:
        return 'Unassigned'
    if not 0 <= slot < len(names) or not names[slot][0]:
        return f'Missing object-name slot {slot}'
    text, bound, _ = names[slot]
    return text if bound else f'{text} (unbound name)'


def protects(context, path, root, reload):
    draft = draft_for(context.scene)
    return bool(draft and draft.source and (reload or (draft.source, draft.root) != (str(path), str(root)))
                and edit_for(context.scene, draft.source, draft.root))


def load(context, path, root, *, reload=False, discard=False):
    draft = draft_for(context.scene)
    current = draft.source, draft.root
    identity = str(path), str(root)
    if current == identity and not reload:
        return
    if not discard and protects(context, path, root, reload):
        raise ValueError('Save scavenger-hunt edits or confirm discarding them before reloading.')
    data = tags.read(path, root)
    draft.source, draft.root = identity if data is not None else ('', '')
    apply_catalog(draft, data if data is not None else tags.Catalog((), ()))
    dirty(context.scene)


def accept_saved(scene, path, root, result):
    draft = draft_for(scene)
    if result is None or not draft or (draft.source, draft.root) != (str(path), str(root)):
        return lambda: None
    previous = (draft.baseline, draft.names, tuple((row.target_slot, row.target_id, row.target_label) for row in draft.links))
    draft.baseline = tags.encode(result.links)
    draft.names = json.dumps(result.names)
    for row, entry in zip(draft.links, result.links):
        row.target_slot, row.target_id = entry.slot, entry.object_id
        row.target_label = target_label(result.names, entry.slot)
    dirty(scene)

    def restore():
        draft.baseline, draft.names = previous[:2]
        for row, target in zip(draft.links, previous[2]):
            row.target_slot, row.target_id, row.target_label = target
        dirty(scene)

    return restore


class NWO_ScavengerLink(bpy.types.PropertyGroup):
    export_name: bpy.props.StringProperty(name='Exported Name', maxlen=31, update=changed)
    target_slot: bpy.props.IntProperty(default=-1, update=changed)
    target_id: bpy.props.StringProperty(update=changed)
    target_label: bpy.props.StringProperty(default='Unassigned')


class NWO_ScavengerDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    root: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty(default='[]')
    names: bpy.props.StringProperty(default='[]')
    links: bpy.props.CollectionProperty(type=NWO_ScavengerLink)
    index: bpy.props.IntProperty(default=-1)


def selected(draft):
    return draft.links[draft.index] if 0 <= draft.index < len(draft.links) else None


@lru_cache(maxsize=16)
def choices(data):
    names = json.loads(data)
    return (('NONE', 'Unassigned', 'Clear the assigned object-name slot', 0), *(
        (f'S{slot}', target_label(names, slot), f'Scenario object-name slot {slot}', slot + 1)
        for slot, (label, _, _) in enumerate(names) if label))


def target_choices(self, context):
    draft = draft_for(context.scene) if context else None
    return choices(draft.names if draft else '[]')


def placement_identity(context, draft):
    from .objects import SCENARIO_OBJECT
    ob = context.object
    if ob is None or ob.type != 'EMPTY':
        return ''
    props = ob.nwo
    scenario = Path(draft.source).relative_to(draft.root).as_posix().casefold()
    return (props.scenario_object_identifier if props.marker_type == SCENARIO_OBJECT and not props.get('runtime_read_only')
            and props.scenario_object_unique_name
            and props.scenario_object_source_scenario.replace('\\', '/').casefold() == scenario else '')


class NWO_OT_ScavengerLink(bpy.types.Operator):
    bl_idname = 'nwo.scavenger_link'
    bl_label = 'Edit Scavenger-Hunt Link'
    bl_options = {'UNDO', 'INTERNAL'}
    bl_property = 'target'

    action: bpy.props.EnumProperty(items=(('ADD', 'Add', ''), ('DELETE', 'Delete', ''),
        ('TARGET', 'Choose Target', ''), ('ACTIVE', 'Use Active Object', '')))
    target: bpy.props.EnumProperty(name='Scenario Object Name', items=target_choices)

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return context.mode == 'OBJECT' and workspaces.mode(context.workspace) == 'MISSION' and bool(draft and draft.source)

    def invoke(self, context, event):
        if self.action == 'TARGET':
            context.window_manager.invoke_search_popup(self)
            return {'RUNNING_MODAL'}
        return self.execute(context)

    def execute(self, context):
        draft = draft_for(context.scene)
        row = selected(draft)
        if self.action == 'ADD':
            if len(draft.links) >= tags.LIMIT:
                self.report({'ERROR'}, 'Reach supports up to 16 scavenger-hunt links.')
                return {'CANCELLED'}
            from .script_points import unique_name
            name = unique_name('scavenger', (link.export_name for link in draft.links))
            row = draft.links.add()
            row.export_name = name
            draft.index = len(draft.links) - 1
        elif row is None:
            return {'CANCELLED'}
        elif self.action == 'DELETE':
            draft.links.remove(draft.index)
            draft.index = min(draft.index, len(draft.links) - 1)
        elif self.action == 'ACTIVE':
            identity = placement_identity(context, draft)
            if not identity:
                self.report({'ERROR'}, 'Select a named scenario object from this scenario.')
                return {'CANCELLED'}
            row.target_slot, row.target_id, row.target_label = -1, identity, context.object.name
        elif self.action == 'TARGET':
            names = json.loads(draft.names)
            slot = -1 if self.target == 'NONE' else int(self.target[1:])
            row.target_slot, row.target_id = slot, names[slot][2] if slot >= 0 else ''
            row.target_label = target_label(names, slot)
        dirty(context.scene)
        return {'FINISHED'}


class NWO_UL_ScavengerLinks(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname):
        row = layout.row()
        row.label(text=item.export_name, icon='LINKED')
        row.label(text=item.target_label)


class NWO_PT_ScavengerLinks(bpy.types.Panel):
    bl_label = 'Scavenger Hunt'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return workspaces.mode(context.workspace) == 'MISSION' and bool(draft and draft.source)

    def draw(self, context):
        draft = draft_for(context.scene)
        layout = self.layout
        row = layout.row()
        row.template_list('NWO_UL_ScavengerLinks', '', draft, 'links', draft, 'index', rows=4)
        buttons = row.column(align=True)
        buttons.operator('nwo.scavenger_link', text='', icon='ADD').action = 'ADD'
        buttons.operator('nwo.scavenger_link', text='', icon='REMOVE').action = 'DELETE'
        if item := selected(draft):
            layout.prop(item, 'export_name')
            actions = layout.row(align=True)
            actions.operator_context = 'INVOKE_DEFAULT'
            actions.operator('nwo.scavenger_link', text='Choose Target', icon='VIEWZOOM').action = 'TARGET'
            active = actions.row()
            active.enabled = bool(placement_identity(context, draft))
            active.operator('nwo.scavenger_link', text='Use Active Object', icon='EYEDROPPER').action = 'ACTIVE'
        from .. import game_view
        view = game_view._live
        sampler = getattr(getattr(view, 'sapien_sync', None), 'scavenger', None)
        if sampler and view.scene == context.scene and sampler.error:
            layout.label(text=sampler.error, icon='INFO')


classes = (NWO_ScavengerLink, NWO_ScavengerDraft, NWO_OT_ScavengerLink, NWO_UL_ScavengerLinks, NWO_PT_ScavengerLinks)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_scavenger_draft = bpy.props.PointerProperty(type=NWO_ScavengerDraft)


def unregister():
    del bpy.types.Scene.nwo_scavenger_draft
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    choices.cache_clear()
