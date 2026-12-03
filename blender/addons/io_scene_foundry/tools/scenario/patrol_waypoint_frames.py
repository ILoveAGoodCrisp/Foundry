"""Edit a patrol waypoint's frame with a verified native floor binding."""
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path, PureWindowsPath

import bpy

from ...coordinate_system import CoordinateSystem
from ...game import sapien_reference_frames as live
from ...game.sapien_navigation import GroundBindings
from ...tags import scenario_reference_frames as frames
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from ...tags.scenario_floor_points import SurfaceLookup
from ...tags.scenario_save_history import transaction
from . import ai_frame_preview, ai_spawn_frames, saved_floor, save_history, script_point_frames, script_points


def editor(context):
    from . import patrols
    from .ai_authoring import live_controller

    current = live_controller(context)
    draft = patrols.draft_for(context.scene)
    waypoint = patrols.selected_waypoint(draft)
    if (context.mode != 'OBJECT' or waypoint is None or not draft.baseline or not script_point_frames.owns_helpers(draft)
            or not waypoint.object.is_editable or waypoint.object.override_library
            or len(waypoint.object.users_collection) != 1 or len(waypoint.object.users_scene) != 1):
        return None
    if current is None:
        if not script_point_frames.offline(context):
            return None
    elif (current.view.suspended or current.view.window != context.window
          or not {'patrols', 'placements'} <= current.state.keys()
          or Path(draft.source).resolve() != (current.root/current.source).resolve()):
        return None
    return current, draft, waypoint


def search_anchor(_self, context, _text):
    selected = editor(context) if context else None
    if selected:
        current, draft, _ = selected
        try:
            return tuple(script_point_frames.anchor_choices(current) if current else ai_spawn_frames.anchors(draft)[0])
        except (OSError, ValueError, RuntimeError):
            pass
    return ()


def search_node(self, context, _text):
    selected = editor(context) if context else None
    try:
        if selected:
            current, draft, _ = selected
            if not current:
                return tuple(ai_spawn_frames.anchor_nodes(draft, self.anchor)[1])
            anchor = script_point_frames.anchor_choices(current).get(self.anchor)
            if anchor:
                return tuple(script_point_frames.node_choices(current, anchor))
    except (OSError, ValueError, RuntimeError):
        pass
    return ()


def bsp_choices(draft):
    from . import patrols
    return {f'{i}: {PureWindowsPath(path).name}': i for i, path in enumerate(patrols.decode(draft.baseline).bsps) if path}


def search_bsp(self, context, _text):
    selected = editor(context) if context else None
    return tuple(bsp_choices(selected[1])) if selected else ()


def position_in_frame(row, previous, target, cursor, poses):
    if any(f not in poses for f in (previous if cursor is None else None, target) if f is not None):
        raise ValueError('The waypoint’s object or model node has no available pose.')
    world = cursor
    if world is None:
        world = poses[previous].point(row.position, to_world=True) if previous else row.position
    return poses[target].point(world, to_world=False) if target else world


def saved_binding(lookup, waypoint, target, anchors):
    world = waypoint.position
    if target is not None:
        anchor = anchors.get(target)
        if anchor is None:
            raise ValueError('The waypoint’s anchor has no saved model-node pose.')
        if anchor.moving_surface:
            return saved_floor.moving_sector(lookup, waypoint.position, target, anchor,
                                            bsp=waypoint.bsp, previous_bsp=waypoint.sector_bsp)
        world = anchor.rest.point(waypoint.position, to_world=True)
    return saved_floor.sector(lookup, world, waypoint.bsp)


def offline_position(path, root, reads, pending, row, previous, target, cursor, requested, overrides=None):
    with transaction(reads), read_only_tags(), ExitStack() as stack:
        document = stack.enter_context(ScenarioDocument(path, tags_root=root, game='reach', must_exist=True))
        table = frames.catalog(document)
        additions = tuple(sorted(pending.difference(table), key=frames.draft_selector))
        frames.validate_tail(table, table + additions)
        frames.validate_additions(document, table, additions)
        anchors = ai_frame_preview.saved_anchors(document, requested, overrides=overrides)
        position = position_in_frame(row, previous, target, cursor, {f: b.rest for f, b in anchors.items()})
        binding = saved_binding(SurfaceLookup(document, stack), replace(row, position=position), target, anchors)
        return position, binding


def save_bindings(document, requests):
    with ExitStack() as stack:
        lookup = SurfaceLookup(document, stack)
        anchors = ai_frame_preview.saved_anchors(document, {target for _, target in requests if target is not None})
        return {row.uid: saved_binding(lookup, row, target, anchors) for row, target in requests}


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
    axes: bpy.props.EnumProperty(name='Node Axes', items=script_point_frames.AXES, default='AUTO', options={'SKIP_SAVE'})
    navigation_bsp: bpy.props.StringProperty(name='Navigation BSP', search=search_bsp, options={'SKIP_SAVE'},
        description='Choose the structure containing the floor. Leave blank to keep the current BSP selection')

    @classmethod
    def poll(cls, context):
        return editor(context) is not None

    def invoke(self, context, _event):
        current, draft, waypoint = editor(context)
        self._opened = current, draft.collection.session_uid, waypoint.object.session_uid, waypoint.uid
        if self.keep_frame:
            return self.execute(context)
        return context.window_manager.invoke_props_dialog(self, title='Detach Patrol Waypoint' if self.detach else 'Set Patrol Waypoint Frame')

    def draw(self, context):
        if not self.detach:
            self.layout.prop(self, 'anchor')
            self.layout.prop(self, 'node')
            self.layout.prop(self, 'axes')
        self.layout.prop(self, 'place_at_cursor')
        self.layout.prop(self, 'navigation_bsp')

    def execute(self, context):
        from . import patrols

        try:
            selected = editor(context)
            if selected is None:
                raise ValueError('Select an editable patrol waypoint for this scenario.')
            current, draft, waypoint = selected
            selection = current, draft.collection.session_uid, waypoint.object.session_uid, waypoint.uid
            if getattr(self, '_opened', selection) != selection:
                raise ValueError('The selected patrol waypoint changed. Choose its frame again.')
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
                if current:
                    anchor = script_point_frames.anchor_choices(current).get(self.anchor)
                    if anchor is None:
                        raise ValueError('Choose a scenario object from the anchor search.')
                    owner, nodes = anchor.identifier, script_point_frames.node_choices(current, anchor)
                else:
                    owner, nodes = ai_spawn_frames.anchor_nodes(draft, self.anchor)
                node = self.node or next(iter(nodes), None)
                if node not in nodes:
                    raise ValueError('Choose a node from the anchor’s render model.')
                target = script_point_frames.choose_node_frame(draft, owner, nodes[node], self.axes, before.frames)
            if target is not None:
                target.validate_new()
            bsp = row.bsp
            if self.navigation_bsp:
                bsp = bsp_choices(draft).get(self.navigation_bsp)
                if bsp is None:
                    raise ValueError('Choose a Navigation BSP from the scenario.')
            if target == previous and cursor is None and bsp == row.bsp:
                return {'CANCELLED'}
            same_node = previous is not None and target is not None and previous.same_node(target)
            row = replace(row, bsp=bsp, sector_bsp=row.sector_bsp if same_node else -1)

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
                position = position_in_frame(row, previous, target, cursor, poses)
                with read_only_tags(), ExitStack() as stack:
                    lookup = SurfaceLookup(writer.document, stack)
                    binding = writer.bind_waypoint(replace(row, position=position), target, lookup, GroundBindings(writer, deadline))
                return position, binding

            path = Path(draft.source)
            stamp = None
            if current:
                writer = current.state['patrols']
                self._future = current.session._submit_operation(resolve, timeout=8)
            else:
                stamp = ai_frame_preview.source_stamp(context.scene, path)
                pending = set(ai_spawn_frames.other_editor_frames(draft.id_data, (draft.source, draft.tags_root)))
                pending.update(before.frames)
                if target:
                    pending.add(target)
                self._future = saved_floor.submit(offline_position, path, Path(draft.tags_root),
                    save_history.floor_reads(context.scene, path), pending, row, previous, target, cursor, requests,
                    ai_frame_preview.pose_overrides(context.scene, path, Path(draft.tags_root), requests))
            self._request = selection, before, target, bsp, stamp
            self._timer = context.window_manager.event_timer_add(.08, window=context.window)
            context.window_manager.modal_handler_add(self)
            return {'RUNNING_MODAL'}
        except (OSError, ValueError, RuntimeError, StopIteration) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def cancel(self, context):
        if future := getattr(self, '_future', None):
            future.cancel()
        if getattr(self, '_timer', None) is not None:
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
            selection, before, target, bsp, stamp = self._request
            selected = editor(context)
            if selected is None:
                raise ValueError('The patrol editor closed while resolving the waypoint.')
            active, draft, waypoint = selected
            if ((active, draft.collection.session_uid, waypoint.object.session_uid, waypoint.uid) != selection
                    or patrols.snapshot(context, draft) != before
                    or (stamp is not None and ai_frame_preview.source_stamp(context.scene, Path(draft.source)) != stamp)):
                raise ValueError('The patrol waypoint changed while resolving its frame. Try the edit again.')
            position, binding = self._future.result()
            table = before.frames
            index = -1
            if target is not None:
                index = table.index(target) if target in table else len(table)
                if index == len(table):
                    table = (*table, target)
            ob = waypoint.object
            coordinates = CoordinateSystem.from_scene(context.scene.nwo)
            ob.location = coordinates.position(position, world_units=True)
            if index == -1:
                ob.location -= ob.delta_location
            ob.hide_select = ob.hide_viewport = index >= 0
            waypoint.frame, waypoint.bsp = index, bsp
            waypoint.sector_bsp, waypoint.sector = binding
            draft.frame_layout = script_points.encode_frames(table) if table != patrols.decode(draft.baseline).frames else ''
            patrols.changed(context=context)
            return {'FINISHED'}
        except (OSError, ValueError, RuntimeError, ReferenceError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
