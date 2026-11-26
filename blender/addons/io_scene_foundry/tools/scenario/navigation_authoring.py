"""Zone and area actions in the Halo AI Navigation workspace."""
import json
from functools import lru_cache

import bpy

from ...coordinate_system import CoordinateSystem, axis_rotation
from ...tags import scenario_navigation_structure as tags
from ...tags.scenario_objective_edits import encode
from . import navigation_edit as edit


def available(context):
    from . import objectives, workspaces
    state = objectives.browser(context)
    return bool(context.mode == 'OBJECT' and workspaces.mode(context.workspace) == 'AI' and state
                and not objectives._catalog.has_separate_ai_tags)


def key_for(context, kind):
    _, zone, area = edit.selection(context)
    return str(zone.native_index) if kind == 'ZONE' and zone else f'{area.zone}:{area.area}' if kind == 'AREA' and area else None


def publish(context, changes, selected=None):
    from . import objectives
    edit.draft_for(context.scene).changes = encode(changes)
    if selected is not None:
        objectives.browser(context).navigation_scope = 'ZONE'
    objectives.refresh_navigation_choices(context, selected=selected)
    objectives.redraw(None, context)


@lru_cache(maxsize=8)
def bsp_choices(names):
    return [('-1', 'Any BSP', 'Resolve against any structure BSP', 0)] + [
        (str(i), name, f'Structure BSP {i}', i + 1) for i, name in enumerate(names)]


def bsp_items(_self, context):
    from . import objectives
    return bsp_choices(objectives._catalog.bsps if objectives.browser(context) else ())


class NWO_OT_AddAINavigation(bpy.types.Operator):
    bl_idname = 'nwo.add_ai_navigation'
    bl_label = 'Add AI Navigation'
    bl_description = 'Create a zone or a square area outline at the 3D cursor; save with Save Scenario Tag'
    bl_options = {'UNDO'}
    kind: bpy.props.EnumProperty(items=(('ZONE', 'Zone', ''), ('AREA', 'Area', '')), options={'HIDDEN'})
    name: bpy.props.StringProperty(name='Name', default='new_zone', maxlen=31)
    size: bpy.props.FloatProperty(name='Area Width', default=5, min=.01, description='Initial square width in Halo world units')
    bsp: bpy.props.EnumProperty(name='Structure BSP', items=bsp_items)

    @classmethod
    def poll(cls, context):
        return available(context)

    def invoke(self, context, _event):
        self.name = 'new_zone' if self.kind == 'ZONE' else 'new_area'
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        self.layout.prop(self, 'name')
        if self.kind == 'AREA':
            self.layout.prop(self, 'size')
            self.layout.prop(self, 'bsp')

    def execute(self, context):
        from . import objectives
        draft = edit.draft_for(context.scene)
        try:
            changes = edit.collect_changes(context, draft)
            catalog = objectives.navigation_catalog(objectives.browser(context))
            if self.kind == 'ZONE':
                tags.validate_name(self.name, [z.name for z in catalog.zones if not z.deleted])
                if len(catalog.zones) >= 128:
                    raise ValueError('Save deletions before adding more zones; Reach supports 128 zones.')
                key = str(len(catalog.zones))
                changes[key] = {'create': {'name': self.name}}
                publish(context, changes, key)
            else:
                key = key_for(context, 'ZONE')
                if key is None:
                    raise ValueError('Choose a zone for the new area.')
                zi = int(key)
                tags.validate_name(self.name, [catalog.areas[k].name for k in catalog.zones[zi].areas])
                original_count = len(objectives._catalog.zones[zi].areas) if zi < len(objectives._catalog.zones) else 0
                created = [int(k.split(':')[1]) + 1 for k, c in changes.items() if k.startswith(key + ':') and 'create' in c]
                ai = max([original_count, *created])
                if ai >= 128:
                    raise ValueError('Save deletions before adding more areas; a zone supports 128 areas.')
                coordinates = CoordinateSystem.from_scene(context.scene.nwo)
                center = axis_rotation(coordinates.to_halo_rotation).to_3x3() @ context.scene.cursor.location * coordinates.to_world_scale
                r = self.size * .5
                outline = [[center.x + x, center.y + y, center.z] for x, y in ((-r, -r), (r, -r), (r, r), (-r, r))]
                key = f'{zi}:{ai}'
                baseline = tags.new_area(self.name, outline, int(self.bsp or '-1'))
                changes[key] = {'create': baseline}
                draft.changes = encode(changes)
                edit.open_area(context, key, baseline)
                publish(context, json.loads(draft.changes), key)
        except (ValueError, RuntimeError, AttributeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_RenameAINavigation(bpy.types.Operator):
    bl_idname = 'nwo.rename_ai_navigation'
    bl_label = 'Rename AI Navigation'
    bl_description = 'Rename the selected zone or area without changing its identity'
    bl_options = {'UNDO'}
    kind: bpy.props.EnumProperty(items=(('ZONE', 'Zone', ''), ('AREA', 'Area', '')), options={'HIDDEN'})
    name: bpy.props.StringProperty(name='Name', maxlen=31)

    @classmethod
    def poll(cls, context):
        return available(context)

    def invoke(self, context, _event):
        from . import objectives
        key = key_for(context, self.kind)
        if key is None:
            return {'CANCELLED'}
        catalog = objectives.navigation_catalog(objectives.browser(context))
        self.name = catalog.zones[int(key)].name if self.kind == 'ZONE' else catalog.areas[tuple(map(int, key.split(':')))].name
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        from . import objectives
        try:
            key = key_for(context, self.kind)
            if key is None:
                raise ValueError('Choose a zone or area first.')
            draft = edit.draft_for(context.scene)
            changes = edit.collect_changes(context, draft)
            catalog = objectives.navigation_catalog(objectives.browser(context))
            if self.kind == 'ZONE':
                others = [z.name for i, z in enumerate(catalog.zones) if i != int(key) and not z.deleted]
                current = catalog.zones[int(key)].name
            else:
                zi, ai = map(int, key.split(':'))
                others = [catalog.areas[k].name for k in catalog.zones[zi].areas if k != (zi, ai)]
                current = catalog.areas[zi, ai].name
            if self.name == current:
                return {'FINISHED'}
            tags.validate_name(self.name, others)
            changes.setdefault(key, {})['name'] = self.name
            publish(context, changes)
            if draft.collection and (draft.active == key or self.kind == 'ZONE' and draft.active.startswith(key + ':')):
                active = objectives.navigation_catalog(objectives.browser(context)).areas[tuple(map(int, draft.active.split(':')))]
                draft.collection.name = f'AI Area Edit · {active.name}'
                for ob in draft.collection.objects:
                    if ob.get(edit.ROW) == edit.OUTLINE:
                        ob.name = f'{active.name} · Outline'
        except (ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_DeleteAINavigation(bpy.types.Operator):
    bl_idname = 'nwo.delete_ai_navigation'
    bl_label = 'Delete AI Navigation'
    bl_description = 'Delete the selected zone or area and its firing points; remove its task assignments on Save Scenario Tag'
    bl_options = {'UNDO'}
    kind: bpy.props.EnumProperty(items=(('ZONE', 'Zone', ''), ('AREA', 'Area', '')), options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return available(context)

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event, title=f'Delete AI {self.kind.title()}?',
            message='Owned areas and firing points will be deleted. Their task assignments will be removed when you save the tag.',
            confirm_text='Delete')

    def execute(self, context):
        try:
            key = key_for(context, self.kind)
            if key is None:
                raise ValueError('Choose a zone or area first.')
            draft = edit.draft_for(context.scene)
            changes = edit.collect_changes(context, draft)
            change = changes.setdefault(key, {})
            # Retain creates as temporary slots until save, so subsequent indices stay stable.
            changes[key] = {k: v for k, v in change.items() if k == 'create'} | {'delete': True}
            if draft.active == key or self.kind == 'ZONE' and draft.active.startswith(key + ':'):
                edit.remove_editor(context.scene, draft)
            publish(context, changes, key.split(':')[0] if self.kind == 'AREA' else '')
        except (ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def draw(layout, context):
    _, zone, area = edit.selection(context)
    box = layout.box()
    box.label(text='Zones and Areas', icon='GROUP')
    for kind, selected in (('ZONE', zone), ('AREA', area)):
        row = box.row(align=True)
        row.operator_context = 'INVOKE_DEFAULT'
        add = row.row(align=True)
        add.enabled = kind == 'ZONE' or zone is not None
        add.operator('nwo.add_ai_navigation', text=f'Add {kind.title()}', icon='ADD').kind = kind
        actions = row.row(align=True)
        actions.enabled = selected is not None
        actions.operator('nwo.rename_ai_navigation', text='', icon='GREASEPENCIL').kind = kind
        actions.operator('nwo.delete_ai_navigation', text='', icon='TRASH').kind = kind


classes = (NWO_OT_AddAINavigation, NWO_OT_RenameAINavigation, NWO_OT_DeleteAINavigation)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
