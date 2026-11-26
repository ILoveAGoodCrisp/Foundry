"""Edit a patrol waypoint's frame with a verified native floor binding."""
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

import bpy

from ...coordinate_system import CoordinateSystem
from ...game import sapien_reference_frames as live
from ...game.sapien_navigation import GroundBindings
from ...tags import scenario_reference_frames as frames
from ...tags.backend import read_only_tags
from ...tags.scenario_floor_points import SurfaceLookup
from . import script_point_frames, script_points


def editor(context):
    from . import patrols
    from .ai_authoring import live_controller

    current = live_controller(context)
    draft = patrols.draft_for(context.scene)
    waypoint = patrols.selected_waypoint(draft)
    if (context.mode != 'OBJECT' or current is None or waypoint is None or not draft.baseline
            or not {'patrols', 'placements'} <= current.state.keys()
            or Path(draft.source).resolve() != (current.root/current.source).resolve()):
        return None
    return current, draft, waypoint


def search_anchor(_self, context, _text):
    selected = editor(context) if context else None
    return tuple(script_point_frames.anchor_choices(selected[0])) if selected else ()


def search_node(self, context, _text):
    selected = editor(context) if context else None
    anchor = script_point_frames.anchor_choices(selected[0]).get(self.anchor) if selected else None
    try:
        return tuple(script_point_frames.node_choices(selected[0], anchor)) if anchor else ()
    except (OSError, ValueError, RuntimeError):
        return ()


class NWO_OT_PatrolWaypointFrame(bpy.types.Operator):
    bl_idname = 'nwo.edit_patrol_waypoint_frame'
    bl_label = 'Set Patrol Waypoint Reference Frame'
    bl_description = 'Change which model node the waypoint follows and verify its navigation sector'
    bl_options = {'UNDO'}

    detach: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    keep_frame: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    place_at_cursor: bpy.props.BoolProperty(name='Move to 3D Cursor', options={'SKIP_SAVE'},
                                           description='Use the cursor position when checking the waypoint’s floor binding')
    anchor: bpy.props.StringProperty(name='Anchor Object', search=search_anchor, options={'SKIP_SAVE'})
    node: bpy.props.StringProperty(name='Model Node', search=search_node, options={'SKIP_SAVE'},
                                  description='Leave blank to use the model’s first node')
    axes: bpy.props.EnumProperty(name='Node Axes', items=script_point_frames.AXES, default='5', options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return editor(context) is not None

    def invoke(self, context, _event):
        if self.keep_frame:
            return self.execute(context)
        return context.window_manager.invoke_props_dialog(self, title='Detach Patrol Waypoint' if self.detach else 'Set Patrol Waypoint Frame')

    def draw(self, context):
        if not self.detach:
            self.layout.prop(self, 'anchor')
            self.layout.prop(self, 'node')
            self.layout.prop(self, 'axes')
        self.layout.prop(self, 'place_at_cursor')

    def execute(self, context):
        from . import patrols

        try:
            selected = editor(context)
            if selected is None:
                raise ValueError('Select a patrol waypoint in Sapien Live View.')
            current, draft, waypoint = selected
            before = patrols.snapshot(context, draft)
            row = next(w for p in before.rows for t in p.transitions for w in t.waypoints if w.uid == waypoint.uid)
            previous = patrols.tags.waypoint_frame(before, row)
            cursor = patrols.world(context, context.scene.cursor.location) if self.place_at_cursor or self.keep_frame else None
            if row.frame >= 0 and previous is None and (cursor is None or self.keep_frame):
                raise ValueError('The waypoint uses an unresolved frame. Choose Move to 3D Cursor when changing it.')
            if self.detach:
                target = None
            elif self.keep_frame:
                target = previous
            else:
                anchor = script_point_frames.anchor_choices(current).get(self.anchor)
                if anchor is None:
                    raise ValueError('Choose a scenario object from the anchor search.')
                nodes = script_point_frames.node_choices(current, anchor)
                node = self.node or next(iter(nodes), None)
                if node not in nodes:
                    raise ValueError('Choose a node from the anchor’s render model.')
                axis, sign = divmod(int(self.axes), 2)
                target = frames.Frame(anchor.identifier, nodes[node], axis, bool(sign))
            if target is not None:
                target.validate_new()
            if target == previous and cursor is None:
                return {'CANCELLED'}

            writer = current.state['patrols']
            requests = tuple(dict.fromkeys(frame for frame in (previous if cursor is None else None, target) if frame is not None))

            def resolve(_client, deadline):
                writer.check()
                if target is not None:
                    table, _, _ = live.read_table(writer)
                    if target not in table:
                        if len(table) >= frames.MAX_FRAMES:
                            raise ValueError('Live reference frame slots are full. Save the scenario tag and reload Live View.')
                        frames.validate_additions(writer.document, table, (target,))
                poses = live.sample(writer.session, writer.expected, requests, deadline, require_anchor=True)
                if any(frame not in poses for frame in requests):
                    raise ValueError('The waypoint’s object node is inactive or cannot serve as a Reach reference frame.')
                world = cursor if cursor is not None else poses[previous].point(row.position, to_world=True) if previous else row.position
                position = poses[target].point(world, to_world=False) if target else world
                with read_only_tags(), ExitStack() as stack:
                    lookup = SurfaceLookup(writer.document, stack)
                    writer.bind_waypoint(replace(row, position=position, bsp=-1), target, lookup, GroundBindings(writer, deadline))
                return position

            self._future = current.session._submit_operation(resolve, timeout=8)
            self._request = current, draft.collection.session_uid, waypoint.uid, before, target
            self._timer = context.window_manager.event_timer_add(.08, window=context.window)
            context.window_manager.modal_handler_add(self)
            return {'RUNNING_MODAL'}
        except (OSError, ValueError, RuntimeError, StopIteration) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def cancel(self, context):
        self._future.cancel()
        if self._timer is not None:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None

    def modal(self, context, event):
        if event.type == 'ESC':
            self.cancel(context)
            return {'CANCELLED'}
        if event.type != 'TIMER' or not self._future.done():
            return {'PASS_THROUGH'}
        self.cancel(context)
        from . import patrols

        try:
            current, collection, uid, before, target = self._request
            selected = editor(context)
            if selected is None:
                raise ValueError('The patrol editor closed while resolving the waypoint.')
            active, draft, waypoint = selected
            if (active != current or draft.collection.session_uid != collection or waypoint.uid != uid
                    or patrols.snapshot(context, draft) != before):
                raise ValueError('The patrol waypoint changed while resolving its frame. Try the edit again.')
            position = self._future.result()
            table = before.frames
            index = -1
            if target is not None:
                index = table.index(target) if target in table else len(table)
                if index == len(table):
                    table = (*table, target)
            ob = waypoint.object
            coordinates = CoordinateSystem.from_scene(context.scene.nwo)
            ob.location = coordinates.position(position, world_units=True)
            ob.hide_select = ob.hide_viewport = index >= 0
            waypoint.frame, waypoint.bsp = index, -1
            waypoint.sector_bsp = waypoint.sector = -1
            draft.frame_layout = script_points.encode_frames(table) if table != patrols.decode(draft.baseline).frames else ''
            patrols.changed(context=context)
            return {'FINISHED'}
        except (OSError, ValueError, RuntimeError, ReferenceError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
