"""Inspect the saved or acknowledged live users of a Reach frame anchor."""
from dataclasses import asdict
import json
from textwrap import wrap

import bpy

from ... import utils
from ...scenario_object_identity import ObjectIdentifier
from ...tags.scenario_frame_users import FrameUses, Use
from ...tags.scenario_reference_frames import ANCHOR_TYPES
from . import ai_frame_preview, object_edits, trigger_volumes


def selected_anchor(context):
    ob = context.object
    if ob is None or not object_edits.markers(context.scene, candidates=(ob,)):
        return None
    props = ob.nwo
    try:
        identifier = ObjectIdentifier.decode(props.scenario_object_identifier)
    except ValueError:
        return None
    if isinstance(identifier, ObjectIdentifier) and identifier.type in ANCHOR_TYPES and props.scenario_object_source_scenario:
        return props.scenario_object_source_scenario, identifier.encode(), ob.name


def decoded_frames(snapshot):
    for item in json.loads(snapshot):
        uses = tuple(Use(row['slot'], tuple(row['path']), tuple(row['names']), row['resource']) for row in item['uses'])
        yield FrameUses(item['slot'], item['node'], item['axes'], uses, item['moving_surface'])


class NWO_FrameUseRow(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty()
    label: bpy.props.StringProperty()
    detail: bpy.props.StringProperty()
    frame: bpy.props.StringProperty()
    axes: bpy.props.StringProperty()
    resource: bpy.props.StringProperty()
    set_name: bpy.props.StringProperty()
    point_name: bpy.props.StringProperty()


class NWO_UL_ReferenceFrameUses(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.split(factor=.26)
        row.label(text=item.frame, icon='LINKED')
        row.label(text=item.label)

    def filter_items(self, context, data, propname):
        if self.filter_name:
            rows = getattr(data, propname)
            return bpy.types.UI_UL_list.filter_items_by_name(self.filter_name, self.bitflag_filter_item, rows, 'name'), []
        return [], []


class NWO_OT_InspectReferenceFrameUses(bpy.types.Operator):
    bl_idname = 'nwo.inspect_reference_frame_uses'
    bl_label = 'Reference Frame Uses'
    bl_description = 'Find script points, AI placements and other scenario data attached to this object'
    bl_options = {'INTERNAL'}

    scenario: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    anchor: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    saved_only: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    snapshot: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    anchor_name: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    rows: bpy.props.CollectionProperty(type=NWO_FrameUseRow, options={'SKIP_SAVE'})
    active: bpy.props.IntProperty(options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return context.window is not None and utils.get_game() == 'reach'

    @classmethod
    def description(cls, context, properties):
        if properties.saved_only:
            return 'Inspect the saved scenario and its linked resources'
        return cls.bl_description

    def invoke(self, context, event):
        from . import object_authoring

        try:
            self.rows.clear()
            self.active = 0
            if self.snapshot:
                self.title = self.anchor_name
                self.source_label = 'Sapien Live View'
                self.fill(tuple(decoded_frames(self.snapshot)))
                return context.window_manager.invoke_popup(self, width=730)
            selected = selected_anchor(context)
            if not self.anchor and selected:
                self.scenario, self.anchor, name = selected
            else:
                name = selected[2] if selected and selected[1] == self.anchor else ''
            identifier = ObjectIdentifier.decode(self.anchor)
            if not isinstance(identifier, ObjectIdentifier) or identifier.type not in ANCHOR_TYPES:
                raise ValueError('Select a Reach scenario crate, machine or giant.')
            path, root = trigger_volumes.source_path(self.scenario)
            if (selected and selected[1] == self.anchor
                    and not object_edits.markers(context.scene, root, candidates=(context.object,))):
                raise ValueError('The selected object belongs to another Halo project.')
            self.scenario = str(path)
            self.title = name
            controller = object_authoring.controller(context)
            if not self.saved_only and controller and (controller.root / controller.source).resolve() == path:
                from ...game.sapien_reference_frames import inspect_placement
                writer = controller.state['placements']
                point = writer.model.get(self.anchor)
                if point:
                    self.title = point.name
                self.window, self.session = context.window, controller.session
                self.scene_uid = context.scene.session_uid
                self.session_state = controller.view.map, controller.view.connections
                self.future = self.session._submit_operation(
                    lambda _client, deadline: inspect_placement(writer, identifier, deadline), timeout=35)
                self.timer = context.window_manager.event_timer_add(.1, window=context.window)
                self.window.cursor_modal_set('WAIT')
                context.window_manager.modal_handler_add(self)
                return {'RUNNING_MODAL'}
            else:
                from ...tags.scenario_frame_users import inspect_saved
                self.source_label = 'Saved Scenario Tag'
                with ai_frame_preview.frame_document(context.scene, path, root) as document:
                    self.fill(inspect_saved(document, identifier))
            return context.window_manager.invoke_popup(self, width=730)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def modal(self, context, event):
        from .. import game_view

        if event.type == 'ESC':
            self.cancel(context)
            return {'CANCELLED'}
        if event.type != 'TIMER' or not self.future.done():
            return {'PASS_THROUGH'}
        self.stop_waiting(context)
        try:
            view = game_view._live
            if (view is None or view.session is not self.session
                    or (view.map, view.connections) != self.session_state
                    or self.window.scene.session_uid != self.scene_uid):
                raise ValueError('The Sapien session changed. Open the inspector again.')
            frames = self.future.result()
            bpy.ops.nwo.inspect_reference_frame_uses('INVOKE_DEFAULT', scenario=self.scenario, anchor=self.anchor,
                                                     anchor_name=self.title,
                                                     snapshot=json.dumps([asdict(frame) for frame in frames]))
        except (OSError, RuntimeError, ValueError, ReferenceError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}

    def fill(self, frames):
        self.status = '' if frames else 'This object has no reference frames in this source.'
        for frame in frames:
            title = f'{frame.slot} · {frame.node}'
            for use in frame.uses:
                row = self.rows.add()
                row.frame, row.detail, row.resource = title, use.label, use.resource
                row.axes = frame.axes
                row.name = f'{title} {use.label} {use.resource}'
                row.set_name, row.point_name = use.script_point
                if row.point_name:
                    row.label = f'{row.set_name} / {row.point_name}'
                elif row.set_name:
                    row.label = f'{row.set_name} (point set)'
                else:
                    row.label = row.detail
            if frame.moving_surface or not frame.uses:
                row = self.rows.add()
                row.frame = title
                row.axes = frame.axes
                row.label = 'Compiled moving surface' if frame.moving_surface else 'No recorded uses'
                row.name = f'{title} {row.label}'

    def draw(self, context):
        layout = self.layout
        layout.label(text=f'{self.title} · {self.source_label}' if self.title else self.source_label, icon='LINKED')
        if self.status:
            for line in wrap(self.status, width=92):
                layout.label(text=line)
        if not self.rows:
            return
        layout.template_list('NWO_UL_ReferenceFrameUses', '', self, 'rows', self, 'active', rows=8)
        if 0 <= self.active < len(self.rows):
            row = self.rows[self.active]
            layout.label(text=f'{row.frame} · {row.axes}')
            detail = row.detail or row.label
            label = f'{row.resource} / {detail}' if row.resource else detail
            for line in wrap(label, width=96):
                layout.label(text=line)
            if row.set_name and not row.resource:
                op = layout.operator('nwo.scenario_editing', text='Open Script Point' if row.point_name else 'Open Script Point Set',
                                     icon='FORWARD')
                op.mode, op.scenario = 'MISSION', self.scenario
                op.script_point_set, op.script_point = row.set_name, row.point_name

    def execute(self, context):
        return {'FINISHED'}

    def cancel(self, context):
        future = getattr(self, 'future', None)
        if future is not None:
            future.cancel()
        self.stop_waiting(context)

    def stop_waiting(self, context):
        timer = getattr(self, 'timer', None)
        if timer is not None:
            context.window_manager.event_timer_remove(timer)
            self.timer = None
            self.window.cursor_modal_restore()


classes = (NWO_FrameUseRow, NWO_UL_ReferenceFrameUses, NWO_OT_InspectReferenceFrameUses)
