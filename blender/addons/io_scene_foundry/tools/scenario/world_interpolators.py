"""Inspect the authored channel list and play a channel in the bound Reach scenario."""
from collections import Counter
from pathlib import Path

import bpy

from ...game.reach_model import quote
from ...tags import scenario_interpolators as tags
from ..haloscript import _HaloScriptOperation, _busy


def controller_for(context, draft):
    from .ai_authoring import live_controller
    controller = live_controller(context)
    if controller and not controller.failed and (controller.root / controller.source).resolve() == Path(draft.source):
        return controller


class NWO_OT_BrowseScenarioInterpolators(bpy.types.Operator):
    bl_idname = 'nwo.browse_scenario_interpolators'
    bl_label = 'Browse Interpolator Channels'
    bl_description = 'Inspect channel slots, duration and playback flags in the selected interpolator tag'
    bl_options = {'INTERNAL'}

    def invoke(self, context, event):
        from .spawn_settings import draft_for
        draft = draft_for(context.scene)
        if not draft or not draft.interpolators:
            return {'CANCELLED'}
        try:
            self.path, self.source = draft.interpolators, draft.source
            self.stamp = tags.file_stamp(draft.root, self.path)
            self.channels = tags.channels(draft.root, self.path)
            self.names = Counter(row.name.casefold() for row in self.channels)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_popup(self, width=470)

    def draw(self, context):
        from .spawn_settings import draft_for
        draft = draft_for(context.scene)
        self.layout.label(text=Path(self.path).stem, icon='FCURVE')
        if (draft.source, draft.interpolators) != (self.source, self.path):
            self.layout.label(text='The scenario or interpolator tag changed. Reopen the channel list.')
            return
        controller = controller_for(context, draft)
        loaded = bool(controller and controller.state.get('interpolator_reference') == (self.path, self.stamp))
        if controller and not loaded:
            self.layout.label(text='Save and reload Sapien to preview this bank.', icon='INFO')
        if not self.channels:
            self.layout.label(text='This tag has no channels.')
        for channel in self.channels:
            box = self.layout.box()
            row = box.row(align=True)
            named = channel.name and channel.name != '<empty>'
            row.label(text=f'{channel.slot + 1} · {channel.name if named else "Unnamed"}')
            if loaded and named and self.names[channel.name.casefold()] == 1:
                for action, icon in (('START', 'PLAY'), ('STOP', 'PAUSE')):
                    op = row.operator('nwo.preview_scenario_interpolator', text='', icon=icon)
                    op.action, op.channel, op.source, op.path = action, channel.name, self.source, self.path
                    op.connection = str(controller.session.pid)
                    op.stamp = repr(self.stamp)
            details = [f'{channel.duration:g} s', *channel.flags]
            box.label(text=' · '.join(details))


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


CLASSES = (NWO_OT_BrowseScenarioInterpolators, NWO_OT_PreviewScenarioInterpolator)
