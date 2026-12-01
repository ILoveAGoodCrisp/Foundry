"""Player appearance and equipment interface in Halo Mission Editing."""
from pathlib import Path

import bpy

from ...tags import scenario_player_representations as tags
from . import workspaces


PROPERTIES = ('hud', 'hands', 'body', 'unit', 'zoom_in', 'zoom_out')


def changed(self, context):
    from .spawn_settings import dirty
    dirty(self.id_data)


def path_value(path, root):
    if not path:
        return ''
    selected = Path(bpy.path.abspath(path) if path.startswith('//') else path)
    return (selected.relative_to(root) if selected.is_absolute() else selected).as_posix()


def value(draft):
    rows = tuple(tags.Representation(row.health_packs,
                 tuple(path_value(getattr(row, prop), draft.root) for prop in PROPERTIES),
                 row.variant, row.player_info) for row in draft.player_slots)
    return tags.Settings(draft.player_override, rows)


def set_row(row, data):
    row.health_packs = data.health_packs
    row.variant, row.player_info = data.variant, data.player_info
    for prop, path in zip(PROPERTIES, data.references, strict=True):
        setattr(row, prop, path)


def load(draft, data):
    draft.player_override = data.enabled
    draft.player_slots.clear()
    for entry in data.rows:
        set_row(draft.player_slots.add(), entry)


class NWO_PlayerRepresentation(bpy.types.PropertyGroup):
    health_packs: bpy.props.BoolProperty(name='Can Use Health Packs', update=changed)
    hud: bpy.props.StringProperty(name='HUD', subtype='FILE_PATH', update=changed)
    hands: bpy.props.StringProperty(name='First-person Hands', subtype='FILE_PATH', update=changed)
    body: bpy.props.StringProperty(name='First-person Body', subtype='FILE_PATH', update=changed)
    unit: bpy.props.StringProperty(name='Third-person Unit', subtype='FILE_PATH', update=changed)
    zoom_in: bpy.props.StringProperty(name='Zoom In Sound', subtype='FILE_PATH', update=changed)
    zoom_out: bpy.props.StringProperty(name='Zoom Out Sound', subtype='FILE_PATH', update=changed)
    variant: bpy.props.StringProperty(name='Third-person Variant', update=changed)
    player_info: bpy.props.IntProperty(name='Player Information', min=-1, update=changed,
        description='Index into the player information block of the project globals')


class NWO_OT_PlayerRepresentationOverride(bpy.types.Operator):
    bl_idname = 'nwo.player_representation_override'
    bl_label = 'Change Player Representation Override'
    bl_options = {'UNDO', 'INTERNAL'}

    action: bpy.props.EnumProperty(items=(('ENABLE', 'Use Scenario Overrides', ''),
                                         ('DISABLE', 'Use Project Defaults', ''),
                                         ('RESET', 'Restore Slot Default', '')))

    @classmethod
    def poll(cls, context):
        from .spawn_settings import baseline, draft_for
        draft = draft_for(context.scene)
        return bool(draft and draft.source and baseline(draft.baseline).player_representations is not None)

    def execute(self, context):
        from .spawn_settings import dirty, draft_for
        draft = draft_for(context.scene)
        if self.action == 'DISABLE':
            draft.player_override = False
        else:
            try:
                defaults, _ = tags.defaults(Path(draft.root))
                if len(defaults) != len(tags.ROLES):
                    raise ValueError('The project globals need Spartan, Elite and Monitor representations.')
                if self.action == 'ENABLE':
                    for default in defaults[len(draft.player_slots):]:
                        set_row(draft.player_slots.add(), default)
                    draft.player_override = True
                else:
                    index = int(draft.player_slot)
                    if not 0 <= index < len(draft.player_slots):
                        return {'CANCELLED'}
                    set_row(draft.player_slots[index], defaults[index])
            except (OSError, RuntimeError, ValueError) as exc:
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
        dirty(context.scene)
        return {'FINISHED'}


class NWO_PT_PlayerRepresentations(bpy.types.Panel):
    bl_label = 'Player Representation'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return workspaces.mode(context.workspace) == 'MISSION' and NWO_OT_PlayerRepresentationOverride.poll(context)

    def draw(self, context):
        from .ai_authoring import live_controller
        from .spawn_settings import draft_for
        draft = draft_for(context.scene)
        layout = self.layout
        if not draft.player_override:
            layout.operator('nwo.player_representation_override', text='Use Scenario Overrides',
                            icon='ADD').action = 'ENABLE'
        else:
            layout.prop(draft, 'player_slot', text='Character')
            index = int(draft.player_slot)
            if index < len(draft.player_slots):
                item = draft.player_slots[index]
                for prop in ('unit', 'variant', 'hands', 'body', 'hud', 'zoom_in', 'zoom_out', 'health_packs', 'player_info'):
                    layout.prop(item, prop)
                layout.operator('nwo.player_representation_override', text='Restore Slot Default',
                                icon='LOOP_BACK').action = 'RESET'
            else:
                layout.operator('nwo.player_representation_override', text='Fill Missing Slots',
                                icon='ADD').action = 'ENABLE'
            layout.operator('nwo.player_representation_override', text='Use Project Defaults',
                            icon='X').action = 'DISABLE'
        controller = live_controller(context)
        sampler = controller.spawn_settings if controller else None
        if sampler and sampler.identity == (draft.source, draft.root) and sampler.error:
            layout.label(text=sampler.error, icon='ERROR')
            layout.operator('nwo.edit_spawn_influence', text='Retry Scenario Settings',
                            icon='FILE_REFRESH').action = 'RETRY'


CLASSES = (NWO_PlayerRepresentation, NWO_OT_PlayerRepresentationOverride, NWO_PT_PlayerRepresentations)
