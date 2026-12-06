"""Inspect the saved or acknowledged live users of a Reach frame anchor."""
from dataclasses import asdict
import json
from textwrap import wrap

import bpy

from ... import utils
from ...scenario_object_identity import ObjectIdentifier
from ...tags.scenario_frame_users import FrameUses, Use
from ...tags.scenario_reference_frames import ANCHOR_TYPES
from . import (ai_frame_preview, frame_ai_uses, frame_direction_uses, frame_hint_uses, frame_navigation_uses,
               frame_trigger_uses, object_edits, trigger_volumes)


def selected_anchor(context):
    ob = context.object
    if ob is None or not object_edits.markers(context.scene, candidates=(ob,)):
        return None
    props = ob.nwo
    try:
        identifier = ObjectIdentifier.decode(props.scenario_object_identifier)
    except ValueError:
        return None
    if (isinstance(identifier, ObjectIdentifier) and props.scenario_object_source_scenario
            and (identifier.type in ANCHOR_TYPES or props.scenario_object_unique_name)):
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
    objective_name: bpy.props.StringProperty()
    task_name: bpy.props.StringProperty()
    squad_name: bpy.props.StringProperty()
    spawn_name: bpy.props.StringProperty()
    spawn_kind: bpy.props.StringProperty()
    hint: bpy.props.StringProperty()
    ai_use: bpy.props.StringProperty()
    ai_kind: bpy.props.StringProperty()
    trigger_use: bpy.props.StringProperty()
    area_use: bpy.props.StringProperty()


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
    bl_description = 'Find AI areas, points, script points and other scenario data attached to this object'
    bl_options = {'INTERNAL'}

    scenario: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    anchor: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    saved_only: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    snapshot: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    anchor_name: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    rows: bpy.props.CollectionProperty(type=NWO_FrameUseRow, options={'SKIP_SAVE'})
    active: bpy.props.IntProperty(options={'SKIP_SAVE'})
    hints: bpy.props.CollectionProperty(type=NWO_FrameUseRow, options={'SKIP_SAVE'})
    active_hint: bpy.props.IntProperty(options={'SKIP_SAVE'})
    ai_uses: bpy.props.CollectionProperty(type=NWO_FrameUseRow, options={'SKIP_SAVE'})
    active_ai_use: bpy.props.IntProperty(options={'SKIP_SAVE'})
    trigger_uses: bpy.props.CollectionProperty(type=NWO_FrameUseRow, options={'SKIP_SAVE'})
    active_trigger_use: bpy.props.IntProperty(options={'SKIP_SAVE'})
    area_uses: bpy.props.CollectionProperty(type=NWO_FrameUseRow, options={'SKIP_SAVE'})
    active_area_use: bpy.props.IntProperty(options={'SKIP_SAVE'})
    tab: bpy.props.EnumProperty(items=(('FRAMES', 'Reference Frames', 'Inspect scenario frame bindings'),
                                      ('HINTS', 'Navigation Hints', 'Open attached hints in Halo AI Navigation'),
                                      ('AI', 'AI Points', 'Open attached cues, patrol waypoints and task direction points'),
                                      ('TRIGGERS', 'Trigger Volumes', 'Open attached trigger boxes and sectors'),
                                      ('AREAS', 'AI Areas & Points', 'Open attached area outlines, vertices and firing points')),
                                options={'SKIP_SAVE'})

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
                path, root = trigger_volumes.source_path(self.scenario)
                self.fill_links(context, path, root, ObjectIdentifier.decode(self.anchor))
                return context.window_manager.invoke_popup(self, width=730)
            selected = selected_anchor(context)
            if not self.anchor and selected:
                self.scenario, self.anchor, name = selected
            else:
                name = selected[2] if selected and selected[1] == self.anchor else ''
            identifier = ObjectIdentifier.decode(self.anchor)
            if not isinstance(identifier, ObjectIdentifier):
                raise ValueError('Select a Reach scenario object attached to scenario data.')
            path, root = trigger_volumes.source_path(self.scenario)
            if (selected and selected[1] == self.anchor
                    and not object_edits.markers(context.scene, root, candidates=(context.object,))):
                raise ValueError('The selected object belongs to another Halo project.')
            self.scenario = str(path)
            self.title = name
            controller = object_authoring.controller(context)
            if (identifier.type in ANCHOR_TYPES and not self.saved_only and controller
                    and (controller.root / controller.source).resolve() == path):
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
            self.fill_links(context, path, root, identifier)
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
                                                     anchor_name=self.title, tab=self.tab,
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
                row.objective_name, row.task_name = use.objective_task
                row.squad_name, row.spawn_name, row.spawn_kind = use.squad_spawn
                if row.point_name:
                    row.label = f'{row.set_name} / {row.point_name}'
                elif row.set_name:
                    row.label = f'{row.set_name} (point set)'
                elif row.objective_name and row.task_name:
                    row.label = f'{row.objective_name} / {row.task_name} (direction point {use.path[7] + 1})'
                elif row.spawn_kind:
                    row.label = f'{row.squad_name} / {row.spawn_name}'
                else:
                    row.label = row.detail
            if frame.moving_surface or not frame.uses:
                row = self.rows.add()
                row.frame = title
                row.axes = frame.axes
                row.label = 'Compiled moving surface' if frame.moving_surface else 'No recorded uses'
                row.name = f'{title} {row.label}'

    def fill_hints(self, context, path, root, identifier):
        self.hints.clear()
        self.active_hint = 0
        self.hint_status = ''
        self.hint_source = ''
        try:
            revision, self.hint_source, uses = frame_hint_uses.inspect(context.scene, path, root, identifier,
                                                                      saved_only=self.saved_only)
        except (OSError, RuntimeError, ValueError, ReferenceError) as exc:
            self.hint_status = str(exc)
            return
        for use in uses:
            row = self.hints.add()
            row.name = row.detail = row.label = use.label
            row.frame = use.frame
            row.hint = json.dumps((revision, asdict(use)))
        if not self.rows and self.hints and self.tab == 'FRAMES':
            self.tab = 'HINTS'
        if not self.hints:
            self.hint_status = 'This object has no attached navigation hints in this source.'

    def fill_links(self, context, path, root, identifier):
        self.fill_triggers(context, path, root, identifier)
        if identifier.type in ANCHOR_TYPES:
            self.fill_area_uses(context, path, root, identifier)
            self.fill_hints(context, path, root, identifier)
            self.fill_ai_uses(context, path, root, identifier)
        else:
            self.hints.clear()
            self.ai_uses.clear()
            self.area_uses.clear()
            self.hint_source = ''
            self.hint_status = 'This object has no navigation frame bindings.'
            self.ai_status = 'This object has no AI point frame bindings.'
            self.area_status = 'This object has no AI area frame bindings.'
        if not self.rows and self.area_uses and self.tab == 'FRAMES':
            self.tab = 'AREAS'
        if not (self.rows or self.hints or self.ai_uses or self.area_uses) and self.trigger_uses and self.tab == 'FRAMES':
            self.tab = 'TRIGGERS'

    def fill_area_uses(self, context, path, root, identifier):
        self.area_uses.clear()
        self.active_area_use = 0
        self.area_status = ''
        try:
            uses = tuple(use for use, _ in frame_navigation_uses.read(context, path, root, identifier, saved_only=self.saved_only))
        except (OSError, RuntimeError, ValueError, ReferenceError) as exc:
            self.area_status = str(exc)
            return
        for use in uses:
            row = self.area_uses.add()
            row.name = row.label = use.label
            row.frame, row.detail = use.frame, use.source
            row.area_use = json.dumps(asdict(use))
        if not self.area_uses:
            self.area_status = 'This object has no attached AI areas or firing points in this source.'

    def draw_area_uses(self, layout):
        if self.title:
            layout.label(text=self.title, icon='LINKED')
        if self.area_status:
            for line in wrap(self.area_status, width=92):
                layout.label(text=line)
        if not self.area_uses:
            return
        layout.template_list('NWO_UL_ReferenceFrameUses', 'areas', self, 'area_uses', self, 'active_area_use', rows=8)
        if 0 <= self.active_area_use < len(self.area_uses):
            row = self.area_uses[self.active_area_use]
            layout.label(text=f'{row.frame} · {row.detail}')
            op = layout.operator('nwo.scenario_editing', text='Open in Halo AI Navigation', icon='FORWARD')
            op.mode, op.scenario, op.ai_area_use = 'AI', self.scenario, row.area_use

    def fill_ai_uses(self, context, path, root, identifier):
        self.ai_uses.clear()
        self.active_ai_use = 0
        self.ai_status = ''
        try:
            uses = tuple(frame_ai_uses.inspect(context.scene, path, root, identifier, saved_only=self.saved_only))
        except (OSError, RuntimeError, ValueError, ReferenceError) as exc:
            self.ai_status = str(exc)
            uses = ()
        try:
            direction_uses = tuple(frame_direction_uses.inspect(context.scene, path, root, identifier,
                                                               saved_only=self.saved_only))
        except (OSError, RuntimeError, ValueError, ReferenceError) as exc:
            self.ai_status = ' '.join(filter(None, (self.ai_status, str(exc))))
            direction_uses = ()
        for use in uses:
            row = self.ai_uses.add()
            prefix = 'Cue' if use.kind == 'CUE' else 'Patrol'
            row.name = row.label = f'{prefix} · {use.label}'
            row.detail = use.source
            row.frame = use.frame
            row.ai_use = json.dumps(asdict(use))
            row.ai_kind = use.kind
        for use in direction_uses:
            row = self.ai_uses.add()
            row.name = row.label = f'Direction · {use.label}'
            row.detail, row.frame = use.source, use.frame
            row.ai_use = json.dumps(asdict(use))
            row.ai_kind = 'DIRECTION'
        if not self.rows and not self.hints and self.ai_uses and self.tab == 'FRAMES':
            self.tab = 'AI'
        if not self.ai_uses and not self.ai_status:
            self.ai_status = 'This object has no attached AI points in this source.'

    def draw_ai_uses(self, layout):
        if self.title:
            layout.label(text=self.title, icon='LINKED')
        if self.ai_status:
            for line in wrap(self.ai_status, width=92):
                layout.label(text=line)
        if not self.ai_uses:
            return
        layout.template_list('NWO_UL_ReferenceFrameUses', 'ai', self, 'ai_uses', self, 'active_ai_use', rows=8)
        if 0 <= self.active_ai_use < len(self.ai_uses):
            row = self.ai_uses[self.active_ai_use]
            layout.label(text=f'{row.frame} · {row.detail}')
            if row.ai_kind == 'DIRECTION':
                op = layout.operator('nwo.scenario_editing', text='Open Direction Point', icon='FORWARD')
                op.mode, op.scenario, op.direction_point_use = 'OBJECTIVES', self.scenario, row.ai_use
                return
            cue = row.ai_kind == 'CUE'
            op = layout.operator('nwo.scenario_editing', text='Open AI Cue' if cue else 'Open Patrol Waypoint', icon='FORWARD')
            op.mode, op.scenario, op.ai_frame_use = ('PLACEMENTS' if cue else 'AI'), self.scenario, row.ai_use

    def fill_triggers(self, context, path, root, identifier):
        self.trigger_uses.clear()
        self.active_trigger_use = 0
        self.trigger_status = ''
        try:
            uses = tuple(frame_trigger_uses.inspect(context.scene, path, root, identifier, saved_only=self.saved_only))
        except (OSError, RuntimeError, ValueError, ReferenceError) as exc:
            self.trigger_status = str(exc)
            return
        for use in uses:
            row = self.trigger_uses.add()
            row.label = use.name or 'Unnamed Trigger'
            row.frame = 'Sector' if use.kind == 'SECTOR' else 'Box'
            row.detail = f'{use.node} · {use.source}'
            row.name = f'{row.label} {row.frame} {row.detail}'
            row.trigger_use = json.dumps(asdict(use))
        if not uses:
            self.trigger_status = 'This object has no attached trigger volumes in this source.'

    def draw_triggers(self, layout):
        if self.title:
            layout.label(text=self.title, icon='LINKED')
        if self.trigger_status:
            for line in wrap(self.trigger_status, width=92):
                layout.label(text=line)
        if not self.trigger_uses:
            return
        layout.template_list('NWO_UL_ReferenceFrameUses', 'triggers', self, 'trigger_uses', self, 'active_trigger_use', rows=8)
        if 0 <= self.active_trigger_use < len(self.trigger_uses):
            row = self.trigger_uses[self.active_trigger_use]
            layout.label(text=row.detail)
            op = layout.operator('nwo.scenario_editing', text='Open Trigger Volume', icon='FORWARD')
            op.mode, op.scenario, op.trigger_use = 'TRIGGERS', self.scenario, row.trigger_use

    def draw(self, context):
        layout = self.layout
        layout.row(align=True).prop(self, 'tab', expand=True)
        if self.tab == 'TRIGGERS':
            self.draw_triggers(layout)
            return
        if self.tab == 'AI':
            self.draw_ai_uses(layout)
            return
        if self.tab == 'AREAS':
            self.draw_area_uses(layout)
            return
        if self.tab == 'HINTS':
            title = ' · '.join(part for part in (self.title, self.hint_source) if part)
            if title:
                layout.label(text=title, icon='LINKED')
            if self.hint_status:
                for line in wrap(self.hint_status, width=92):
                    layout.label(text=line)
            if self.hints:
                layout.template_list('NWO_UL_ReferenceFrameUses', 'navigation', self, 'hints', self, 'active_hint', rows=8)
                if 0 <= self.active_hint < len(self.hints):
                    row = self.hints[self.active_hint]
                    op = layout.operator('nwo.scenario_editing', text='Open Hint in Halo AI Navigation', icon='FORWARD')
                    op.mode, op.scenario, op.navigation_use = 'AI', self.scenario, row.hint
            return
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
            elif row.objective_name and row.task_name:
                op = layout.operator('nwo.scenario_editing', text='Open Task Direction', icon='FORWARD')
                op.mode, op.scenario = 'OBJECTIVES', self.scenario
                op.direction_objective, op.direction_task = row.objective_name, row.task_name
            elif row.spawn_kind:
                label = 'Open Spawn Formation' if row.spawn_kind == 'FORMATION' else 'Open Starting Point'
                op = layout.operator('nwo.scenario_editing', text=label, icon='FORWARD')
                op.mode, op.scenario = 'PLACEMENTS', self.scenario
                op.spawn_squad, op.spawn_name, op.spawn_kind = row.squad_name, row.spawn_name, row.spawn_kind
                op.saved_spawn = not self.snapshot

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
