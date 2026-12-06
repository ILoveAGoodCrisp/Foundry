"""Author interpolator channels and preview loaded channels in Reach."""
from collections import Counter
from dataclasses import replace
from pathlib import Path

import bpy

from ...game.reach_model import quote
from ...tags import scenario_interpolators as tags
from ..haloscript import _HaloScriptOperation, _busy
from . import ai_frame_preview, environment_profiles as presets


KIND = 'interpolators'


def controller_for(context, draft):
    from .ai_authoring import live_controller
    controller = live_controller(context)
    if controller and not controller.failed and (controller.root / controller.source).resolve() == Path(draft.source):
        return controller


class NWO_OT_BrowseScenarioInterpolators(bpy.types.Operator):
    bl_idname = 'nwo.browse_scenario_interpolators'
    bl_label = 'Browse Interpolator Channels'
    bl_description = 'Edit channel order, timing and curves, or preview a loaded channel'
    bl_options = {'INTERNAL'}

    def invoke(self, context, event):
        from .spawn_settings import draft_for
        draft = draft_for(context.scene)
        if not draft or not draft.interpolators:
            return {'CANCELLED'}
        try:
            self.path, self.source = draft.interpolators, draft.source
            self.stamp = tags.file_stamp(draft.root, self.path)
            self.owner = repr(presets.identity(context, draft, KIND))
            self.pending = presets.drafts(draft).get(KIND)
            if self.pending is None:
                self.channels = tags.channels(draft.root, self.path)
            else:
                from .world_references import REFERENCE_FIELDS
                with ai_frame_preview.frame_document(context.scene, Path(draft.source), Path(draft.root)) as document:
                    tag, _ = presets.tags.project(document, REFERENCE_FIELDS[KIND], self.pending)
                self.channels = tags.tag_channels(tag)
            self.names = Counter(row.name.casefold() for row in self.channels)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_popup(self, width=560)

    def draw(self, context):
        from .spawn_settings import draft_for
        draft = draft_for(context.scene)
        self.layout.label(text=Path(self.path).stem, icon='FCURVE')
        if repr(presets.identity(context, draft, KIND)) != self.owner:
            self.layout.label(text='The scenario or interpolator tag changed. Reopen the channel list.')
            return
        controller = controller_for(context, draft)
        loaded = bool(not self.pending and controller and controller.state.get('interpolator_reference') == (self.path, self.stamp))
        if controller and not loaded:
            self.layout.label(text='Save and reload Sapien to preview this bank.', icon='INFO')
        tools = self.layout.row(align=True)
        add = tools.operator('nwo.change_interpolator_channels', text='Add Channel', icon='ADD')
        add.action, add.owner = 'ADD', self.owner
        if self.channels:
            tools.operator('nwo.edit_scenario_environment_profile', text='Edit Settings', icon='GREASEPENCIL').kind = KIND
            tools.operator('nwo.edit_screen_falloffs', text='Edit Curves', icon='IPO_BEZIER').interpolators = True
        if not self.channels:
            self.layout.label(text='This tag has no channels.')
        for channel in self.channels:
            box = self.layout.box()
            row = box.row(align=True)
            named = channel.name and channel.name != '<empty>'
            row.label(text=f'{channel.slot + 1} · {channel.name if named else "Unnamed"}')
            for action, icon, enabled in (('UP', 'TRIA_UP', channel.slot > 0),
                                          ('DOWN', 'TRIA_DOWN', channel.slot + 1 < len(self.channels)),
                                          ('DUPLICATE', 'DUPLICATE', True), ('REMOVE', 'TRASH', True)):
                button = row.row(align=True)
                button.enabled = enabled
                op = button.operator('nwo.change_interpolator_channels', text='', icon=icon)
                op.action, op.owner, op.slot = action, self.owner, channel.slot
            if loaded and named and self.names[channel.name.casefold()] == 1:
                for action, icon in (('START', 'PLAY'), ('STOP', 'PAUSE')):
                    op = row.operator('nwo.preview_scenario_interpolator', text='', icon=icon)
                    op.action, op.channel, op.source, op.path = action, channel.name, self.source, self.path
                    op.connection = str(controller.session.pid)
                    op.stamp = repr(self.stamp)
            details = [f'{channel.duration:g} s', *channel.flags]
            box.label(text=' · '.join(details))


class NWO_OT_ChangeInterpolatorChannels(bpy.types.Operator):
    bl_idname = 'nwo.change_interpolator_channels'
    bl_label = 'Change Interpolator Channels'
    bl_options = {'INTERNAL', 'UNDO'}
    action: bpy.props.EnumProperty(items=(('ADD', 'Add Channel', ''), ('DUPLICATE', 'Duplicate Channel', ''),
                                         ('REMOVE', 'Remove Channel', ''), ('UP', 'Move Up', ''), ('DOWN', 'Move Down', '')))
    slot: bpy.props.IntProperty(default=-1, options={'HIDDEN', 'SKIP_SAVE'})
    owner: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, _context, props):
        return cls.bl_rna.properties['action'].enum_items[props.action].name

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event) if self.action == 'REMOVE' else self.execute(context)

    def execute(self, context):
        from .script_points import unique_name

        try:
            owner, edit, members = presets.open_preset(context, KIND)
            if self.owner and self.owner != repr(owner):
                raise ValueError('The scenario or bank changed. Reopen the channel list.')
            names = [item for item in members if item.field == 'name']
            order = list(range(len(names)) if edit.row_order is None else edit.row_order)
            values = [{} for _ in order]
            for slot, field, value in edit.changes:
                values[slot][field] = value
            channel_names = [values[index].get('name', item.value) for index, item in enumerate(names)]
            slot = self.slot
            if self.action == 'ADD':
                order.append(None)
                values.append({'name': unique_name('interpolator', channel_names), 'duration': 1.})
            elif not 0 <= slot < len(order):
                raise ValueError('Select an interpolator channel.')
            elif self.action == 'DUPLICATE':
                name = channel_names[slot]
                name = unique_name((name if name and name != '<empty>' else 'interpolator') + '_copy', channel_names)
                order.insert(slot + 1, order[slot])
                values.insert(slot + 1, {**values[slot], 'name': name})
            elif self.action == 'REMOVE':
                order.pop(slot)
                values.pop(slot)
            else:
                destination = slot - 1 if self.action == 'UP' else slot + 1
                if not 0 <= destination < len(order):
                    return {'CANCELLED'}
                order[slot], order[destination] = order[destination], order[slot]
                values[slot], values[destination] = values[destination], values[slot]
            changes = [(index, field, value) for index, row in enumerate(values) for field, value in row.items()]
            presets.stage_preset(context, owner, replace(edit, row_order=tuple(order)), changes)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_PreviewScenarioInterpolator(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.preview_scenario_interpolator'
    bl_label = 'Preview Interpolator'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=(('START', 'Start', ''), ('STOP', 'Stop', '')))
    channel: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})
    source: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})
    path: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})
    connection: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})
    stamp: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})

    @classmethod
    def description(cls, context, properties):
        return f'{properties.action.title()} {properties.channel} in Sapien'

    def execute(self, context):
        from . import scenario_save, spawn_settings
        draft = spawn_settings.draft_for(context.scene)
        controller = controller_for(context, draft) if draft else None
        try:
            if not controller or (draft.source, draft.interpolators, str(controller.session.pid)) != (
                    self.source, self.path, self.connection):
                raise ValueError('The scenario or session changed. Reopen the channel list.')
            if KIND in presets.drafts(draft):
                raise ValueError('Save and reload Sapien to preview the edited channels.')
            scenario_save.require_sapien_save_connection(context, Path(self.source))
            stamp = tags.file_stamp(draft.root, self.path)
            if not stamp or repr(stamp) != self.stamp or controller.state.get('interpolator_reference') != (self.path, stamp):
                raise ValueError('Save and reload Sapien to use the selected interpolator bank.')
            if (not self.channel or self.channel == '<empty>' or
                    sum(row.name.casefold() == self.channel.casefold() for row in tags.channels(draft.root, self.path)) != 1):
                raise ValueError('Choose a uniquely named interpolator channel.')
            if _busy(controller.session.pid):
                raise ValueError('Wait for the current Halo Bridge command.')
            expression = f'(interpolator_{self.action.lower()} {quote(self.channel)})'
            return self._start(context, controller.session, controller.session.submit(expression, timeout=5))
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


CLASSES = (NWO_OT_BrowseScenarioInterpolators, NWO_OT_ChangeInterpolatorChannels, NWO_OT_PreviewScenarioInterpolator)
