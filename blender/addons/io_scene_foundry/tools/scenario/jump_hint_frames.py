"""Inspect node-local Reach hint vertices and detach them at their displayed pose."""
from dataclasses import asdict, replace
from functools import lru_cache
import json
from pathlib import Path

import bpy

from ...coordinate_system import CoordinateSystem, axis_rotation
from ...tags import scenario_jump_hints as tags, scenario_reference_frames as frames
from ...tags.scenario_navigation import vector
from ...tags.scenario_objective_edits import encode


LOCAL = 'foundry_attached_hint_geometry'
PREVIEW = 'foundry_hint_world_preview'


def sample(ob):
    return decode(ob[LOCAL])


@lru_cache(maxsize=16)
def decode(data):
    row = json.loads(data)
    return tags.Hint(tuple(map(tuple, row['points'])), tuple(row['bsps']), row['height'], row['bidirectional'],
                     tuple(row['controls']), row['kind'], tuple(row['references']), tuple(row['bindings']))


@lru_cache(maxsize=16)
def records(hint):
    return tuple(frames.Frame.decode(bytes.fromhex(ref)) if ref else None for ref in hint.bindings)


@lru_cache(maxsize=4)
def saved_frames(path, root, stamp):
    with tags.read_only_tags(), tags.ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        return frames.catalog(document)


def frame_table(draft):
    from . import ai_frame_preview
    path = Path(draft.source)
    return saved_frames(path, Path(draft.tags_root), ai_frame_preview.source_stamp(draft.id_data, path))


def frame_menu(self, context):
    from . import jump_hints, task_directions
    try:
        draft = jump_hints.draft_for(context.scene)
        if not draft or not draft.collection:
            return ()
        ob = jump_hints.selected(context, draft)
        refs = sample(ob).references if ob is not None and LOCAL in ob else ()
        existing = refs[self.vertex] if 0 <= self.vertex < len(refs) else -1
        return task_directions.attachment_items(frame_table(draft), existing >= frames.DRAFT_FRAME)
    except (AttributeError, OSError, RuntimeError, ValueError):
        return ()


def search_anchor(self, context, _text):
    from . import ai_spawn_frames, jump_hints
    try:
        return tuple(ai_spawn_frames.anchors(jump_hints.draft_for(context.scene))[0])
    except (AttributeError, OSError, RuntimeError, ValueError):
        return ()


def search_node(self, context, _text):
    from . import ai_spawn_frames, jump_hints
    try:
        return tuple(ai_spawn_frames.anchor_nodes(jump_hints.draft_for(context.scene), self.anchor)[1])
    except (AttributeError, OSError, RuntimeError, ValueError):
        return ()


def node_axes(_self, _context):
    from .ai_spawn_frames import NODE_AXES
    return NODE_AXES


def choose_frame(draft, table, choice, current, anchor, node, axes):
    if choice == 'NODE':
        from . import ai_spawn_frames, script_point_frames
        owner, nodes = ai_spawn_frames.anchor_nodes(draft, anchor)
        node = node or next(iter(nodes), None)
        if node not in nodes:
            raise ValueError('Choose a node from the anchor’s model.')
        target = script_point_frames.choose_node_frame(draft, owner, nodes[node], axes, table)
        return (table.index(target) if target in table else frames.draft_selector(target)), target
    if choice == 'CURRENT_NODE':
        if target := frames.draft_frame(current):
            return current, target
        raise ValueError('Choose a saved frame or a model node.')
    selector = int(choice)
    if not -1 <= selector < len(table):
        raise ValueError('Choose a saved reference frame, Object Node or World.')
    return selector, table[selector] if selector >= 0 else None


def draw_frame_picker(layout, operator):
    layout.prop(operator, 'frame')
    if operator.frame == 'NODE':
        layout.prop(operator, 'anchor')
        layout.prop(operator, 'node')
        layout.prop(operator, 'axes')


def world_points(hint, poses):
    if not hint.references:
        return hint.points
    result = []
    for point, index, frame in zip(hint.points, hint.references, records(hint)):
        if index == -1:
            result.append(point)
        elif frame in poses:
            result.append(tuple(vector(poses[frame].point(point, to_world=True))))
        else:
            raise ValueError('A model node for this hint is unavailable. Load its BSP and anchor to locate the hint.')
    return tuple(result)


def preview_points(ob, scene):
    cs = CoordinateSystem.from_scene(scene.nwo)
    if data := ob.get(PREVIEW):
        return tuple(cs.position(p, world_units=True) for p in json.loads(data))


def active_overlay(context):
    from . import jump_hints
    draft = jump_hints.draft_for(context.scene)
    ob = jump_hints.selected(context, draft) if draft and draft.show_direction else None
    if ob is not None and LOCAL in ob:
        return draft, ob, sample(ob)


def preview_saved(context, draft, entries):
    from . import script_point_frames
    if not entries or not script_point_frames.offline(context):
        return
    requested = {ref for _, hint in entries for ref in records(hint) if ref}
    poses = script_point_frames.saved_poses(draft, requested)
    for ob, hint in entries:
        try:
            ob[PREVIEW] = encode(world_points(hint, poses))
        except ValueError:
            ob.pop(PREVIEW, None)


def restore_saved(context, path):
    from . import jump_hints
    draft = jump_hints.draft_for(context.scene)
    if draft and draft.source == str(path) and draft.collection:
        preview_saved(context, draft, [(ob, sample(ob)) for ob in draft.collection.objects if LOCAL in ob])
        jump_hints.well_hints.refresh(context, draft)


def draw_list(layout, context, draft):
    from . import jump_hints
    for ob in draft.collection.objects:
        if LOCAL in ob:
            op = layout.operator('nwo.attached_hint', text=ob.name, icon='CONSTRAINT', depress=ob == context.object)
            op.action, op.key = 'SELECT', ob[jump_hints.ROW]


def draw(layout, ob, edit_mode, endpoint=None):
    attached = LOCAL in ob
    hint = sample(ob) if attached else None
    size = 4 if ob.nwo_jump_hint.kind == 'JUMP' else 2
    box = layout.box()
    box.operator_context = 'INVOKE_DEFAULT'
    box.label(text='Endpoint Reference Frames')
    box.enabled = not edit_mode
    for i in range(size):
        line = box.row(align=True)
        ref = hint.references[i] if attached else -1
        name = 'World' if ref == -1 else 'Object Node' if ref >= frames.DRAFT_FRAME else f'Frame {ref}'
        op = line.operator('nwo.attached_hint', text=f'{i + 1} · {name}',
                           icon='RADIOBUT_ON' if i == endpoint else 'CONSTRAINT', depress=i == endpoint)
        op.action, op.vertex = 'ATTACH', i
        if attached:
            op = line.operator('nwo.attached_hint', text='', icon='GREASEPENCIL')
            op.action, op.vertex = 'EDIT', i
            op = line.operator('nwo.attached_hint', text='', icon='PIVOT_CURSOR')
            op.action, op.vertex = 'CURSOR', i
    if attached:
        line = box.row(align=True)
        line.operator('nwo.attached_hint', text='Frame Hint', icon='VIEWZOOM').action = 'LOCATE'
        line.operator('nwo.attached_hint', text='Detach All', icon='UNLINKED').action = 'DETACH'
        box.label(text='Save and rebuild navigation to apply attached routes.', icon='INFO')


class HintFrameRequest:
    def request_poses(self, context, draft, refs):
        from . import script_point_frames
        if not refs:
            return self.finish(context, {})
        if script_point_frames.offline(context):
            return self.finish(context, script_point_frames.saved_poses(draft, refs))
        from .. import game_view
        from ...game import sapien_reference_frames
        view = game_view._live
        controller = getattr(view, 'sapien_sync', None)
        if (not controller or controller.closed or controller.failed or view.suspended or view.window != context.window
                or (controller.root / controller.source).resolve() != Path(draft.source).resolve()):
            raise ValueError('Open the same scenario in Sapien Editor View.')
        writer = controller.state.get('objectives')
        if not writer:
            raise ValueError('Wait for scenario authoring to connect.')
        self._controller = controller
        requested = tuple(refs)
        limit = sapien_reference_frames.MAX_QUERIES

        def read_poses(_client, deadline):
            poses = {}
            for start in range(0, len(requested), limit):
                poses.update(sapien_reference_frames.sample(writer.session, writer.expected,
                    requested[start:start+limit], deadline, require_anchor=True))
            return poses

        self._future = controller.session._submit_operation(read_poses, timeout=8)
        self._timer = context.window_manager.event_timer_add(.08, window=context.window)
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        self._future.cancel()
        context.window_manager.event_timer_remove(self._timer)

    def modal(self, context, event):
        if event.type == 'ESC':
            self.cancel(context)
            return {'CANCELLED'}
        if event.type != 'TIMER' or not self._future.done():
            return {'PASS_THROUGH'}
        self.cancel(context)
        from .. import game_view
        try:
            if getattr(game_view._live, 'sapien_sync', None) != self._controller:
                raise ValueError('The Sapien connection changed.')
            return self.finish(context, self._future.result())
        except (OSError, ValueError, IndexError, RuntimeError, ReferenceError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

class NWO_OT_AttachedHint(HintFrameRequest, bpy.types.Operator):
    bl_idname = 'nwo.attached_hint'
    bl_label = 'Edit Attached Navigation Hint'
    bl_options = {'UNDO'}

    action: bpy.props.EnumProperty(items=tuple((k, label, '') for k, label in (
        ('SELECT', 'Select Attached Hint'), ('EDIT', 'Edit Endpoint Coordinates'),
        ('CURSOR', 'Move Endpoint to Cursor'), ('LOCATE', 'Frame Current Pose'), ('DETACH', 'Detach to World'),
        ('ATTACH', 'Set Endpoint Reference Frame'))), options={'SKIP_SAVE'})
    key: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})
    vertex: bpy.props.IntProperty(min=0, options={'SKIP_SAVE', 'HIDDEN'})
    position: bpy.props.FloatVectorProperty(name='Endpoint Position', precision=4, options={'SKIP_SAVE'})
    frame: bpy.props.EnumProperty(name='Reference Frame', items=frame_menu, options={'SKIP_SAVE'})
    anchor: bpy.props.StringProperty(name='Anchor Object', search=search_anchor, options={'SKIP_SAVE'})
    node: bpy.props.StringProperty(name='Model Node', search=search_node, options={'SKIP_SAVE'})
    axes: bpy.props.EnumProperty(name='Projection Axes', items=node_axes, options={'SKIP_SAVE'})

    def selection(self, context):
        from . import jump_hints as ui
        draft = ui.draft_for(context.scene)
        if not draft or not draft.collection or context.mode != 'OBJECT':
            raise ValueError('Open the navigation hints in Object Mode.')
        if self.action == 'SELECT':
            ob = next((ob for ob in draft.collection.objects if ob.get(ui.ROW) == self.key and LOCAL in ob), None)
        else:
            ob = ui.selected(context, draft)
        if (ob is None or (LOCAL not in ob and self.action != 'ATTACH') or not ob.is_editable or ob.override_library or
                len(ob.users_collection) != 1 or len(ob.users_scene) != 1):
            raise ValueError('Select a local navigation hint.')
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        if (coordinates.scale, coordinates.forward) != (draft.scale, draft.forward):
            raise ValueError('Restore the scene units and forward axis used to load the navigation hints.')
        hint = ui.sample(ob, coordinates, None)
        return draft, ob, (context.scene.session_uid, draft.source, draft.collection.session_uid, ob.session_uid,
                           coordinates, hint)

    def invoke(self, context, _event):
        try:
            draft, ob, self._opened = self.selection(context)
            if self.action == 'EDIT':
                self.position = sample(ob).points[self.vertex]
                return context.window_manager.invoke_props_dialog(self, title=f'Edit Endpoint {self.vertex + 1}')
            if self.action == 'ATTACH':
                hint = self._opened[-1]
                if self.vertex >= len(hint.points):
                    raise ValueError('Select an endpoint of this hint.')
                current = hint.references[self.vertex] if hint.references else -1
                self.frame = 'CURRENT_NODE' if current >= frames.DRAFT_FRAME else str(current)
                self.axes = 'AUTO'
                return context.window_manager.invoke_props_dialog(self, title=f'Endpoint {self.vertex + 1} Reference Frame')
            return self.execute(context)
        except (IndexError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def draw(self, _context):
        if self.action == 'ATTACH':
            draw_frame_picker(self.layout, self)
        else:
            self.layout.prop(self, 'position')

    def execute(self, context):
        from . import navigation_edit
        try:
            draft, ob, token = self.selection(context)
            if token != getattr(self, '_opened', token):
                raise ValueError('The hint changed while the editor was open.')
            self._opened = token
            cs, hint = token[-2:]
            if self.action == 'SELECT':
                navigation_edit.select_object(context, ob)
                return {'FINISHED'}
            self._cursor = tuple((axis_rotation(cs.to_halo_rotation).to_3x3() @ context.scene.cursor.location) * cs.to_world_scale)
            refs = {frame for frame in records(hint) if frame}
            if self.action == 'ATTACH':
                table = frame_table(draft)
                if self.vertex >= len(hint.points):
                    raise ValueError('Select an endpoint of this hint.')
                previous = hint.references[self.vertex] if hint.references else -1
                selector, target = choose_frame(draft, table, self.frame, previous, self.anchor, self.node, self.axes)
                if selector == previous:
                    return {'CANCELLED'}
                self._target = selector, target
                if target is not None:
                    refs.add(target)
            if self.action == 'EDIT':
                return self.finish(context, {})
            return self.request_poses(context, draft, refs)
        except (OSError, ValueError, IndexError, RuntimeError, ReferenceError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


    def finish(self, context, poses):
        from . import jump_hints as ui, objectives, script_point_frames
        draft, ob, token = self.selection(context)
        if token != self._opened:
            raise ValueError('The selected hint changed. Try again.')
        cs, hint = token[-2:]
        if self.action in {'EDIT', 'CURSOR'}:
            points = list(hint.points)
            if self.action == 'CURSOR':
                frame = records(hint)[self.vertex]
                if hint.references[self.vertex] >= 0 and frame not in poses:
                    raise ValueError('The selected endpoint’s anchor is unavailable.')
                position = poses[frame].point(self._cursor, to_world=False) if frame else self._cursor
            else:
                position = self.position
            points[self.vertex] = tuple(vector(position))
            hint = replace(hint, points=tuple(points))
            ob[LOCAL] = encode(asdict(hint))
            ob.pop(PREVIEW, None)
            if self.action == 'EDIT' and script_point_frames.offline(context):
                preview_saved(context, draft, [(ob, hint)])
            elif self.action == 'CURSOR':
                try:
                    ob[PREVIEW] = encode(world_points(hint, poses))
                except ValueError:
                    pass
            ui.changed(context=context)
        elif self.action == 'ATTACH':
            selector, target = self._target
            world = world_points(hint, poses)
            if target is not None and target not in poses:
                raise ValueError('The chosen model node is unavailable.')
            points = list(hint.points)
            indices = list(hint.references or (-1,) * len(points))
            bindings = list(hint.bindings or ('',) * len(points))
            points[self.vertex] = tuple(vector(poses[target].point(world[self.vertex], to_world=False) if target else world[self.vertex]))
            indices[self.vertex], bindings[self.vertex] = selector, target.pack().hex() if target else ''
            attached = any(index >= 0 for index in indices)
            new = replace(hint, points=tuple(points), references=tuple(indices) if attached else (),
                          bindings=tuple(bindings) if attached else ())
            if not attached:
                if min(hint.bsps) < 0:
                    raise ValueError('Assign both BSPs before detaching the last endpoint.')
                tags.validated_points(new.points, hint.kind)
            if attached and LOCAL in ob:
                ob[LOCAL] = encode(asdict(new))
            else:
                ob = self.replace_hint(context, draft, ob, new, cs, world)
            if attached:
                ob[PREVIEW] = encode(world)
            ui.changed(context=context)
        else:
            world = world_points(hint, poses)
            positions = tuple(cs.position(p, world_units=True) for p in world)
            if self.action == 'LOCATE':
                ob[PREVIEW] = encode(world)
                if not objectives.frame_points(context.screen, positions, cs.distance(1, world_units=True)):
                    raise ValueError('A 3D View is required to frame the hint.')
            elif self.action == 'DETACH':
                if min(hint.bsps) < 0:
                    raise ValueError('This hint has an unassigned BSP. A world hint needs both BSP assignments.')
                tags.validated_points(world, hint.kind)
                self.replace_hint(context, draft, ob, replace(hint, points=world, references=(), bindings=()), cs, world)
                ui.changed(context=context)
        return {'FINISHED'}

    @staticmethod
    def replace_hint(context, draft, ob, hint, coordinates, world):
        from . import jump_hints as ui, navigation_edit
        name = ob.name
        positions = tuple(coordinates.position(point, world_units=True) for point in world)
        new = ui.mesh_object(draft, ob[ui.ROW], positions, hint)
        ui.remove_object(ob)
        new.name = name
        navigation_edit.select_object(context, new)
        return new
