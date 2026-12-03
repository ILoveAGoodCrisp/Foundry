"""Edit the selected AI task's ordered direction points in the task inspector."""
from functools import lru_cache
import json
from pathlib import Path

import bpy
from mathutils import Vector

from ...coordinate_system import CoordinateSystem, axis_rotation
from ...tags import scenario_reference_frames as reference
from ...tags import scenario_task_directions as tags
from ...tags.scenario_navigation import vector
from . import ai_spawn_frames, script_point_frames
from .objective_overlay import Overlay


overlay = Overlay()


@lru_cache(maxsize=8)
def frame_items(frames):
    items = [('-1', 'World', 'Scenario world space', 0)]
    for i, frame in enumerate(frames):
        if frame is not None:
            items.append((str(i), f'{i} · Node {frame.node} · Object {frame.object_id.uid:08X}',
                          'Follow this saved placement and model node', i+1))
    return items


@lru_cache(maxsize=8)
def bsp_items(names):
    return [('-1', 'None', 'No structure BSP assigned', 0),
            *((str(i), name, '', i+1) for i, name in enumerate(names))]


def frames_menu(_self, context):
    from . import objectives
    active = selection(context) if context else None
    pending = False
    if active:
        row = active[1]
        points = json.loads(row.directions) or ()
        pending = 0 <= row.direction_index < len(points) and points[row.direction_index]['frame'] >= reference.DRAFT_FRAME
    return attachment_items(objectives._catalog.frames if objectives._catalog else (), pending)


@lru_cache(maxsize=8)
def attachment_items(frames, pending):
    items = [*frame_items(frames), ('NODE', 'Object Node', 'Use a placed object’s model node as a reference frame', 1000)]
    if pending:
        items.append(('CURRENT_NODE', 'Current Object Node', 'Keep the point’s pending model node', 1001))
    return items


def search_anchor(self, context, text):
    try:
        active = selection(context) if context else None
        return tuple(ai_spawn_frames.anchors(active[0])[0]) if active else ()
    except (OSError, RuntimeError, ValueError):
        return ()


def search_node(self, context, text):
    try:
        active = selection(context) if context else None
        return tuple(ai_spawn_frames.anchor_nodes(active[0], self.anchor)[1]) if active else ()
    except (OSError, RuntimeError, ValueError):
        return ()


def bsps_menu(_self, _context):
    from . import objectives
    return bsp_items(objectives._catalog.bsps if objectives._catalog else ())


def selection(context):
    from . import objectives, workspaces
    if workspaces.mode(context.workspace) != 'OBJECTIVES':
        return None
    state = objectives.browser(context)
    if not state or not objectives.editable(context):
        return None
    row = objectives.selected_draft(context)
    if row is None:
        return None
    draft = context.scene.nwo_objective_draft
    return draft, row, (context.scene.session_uid, draft.source, draft.tags_root, row.as_pointer(),
                        row.tag_name, row.directions, row.direction_index)


def cursor(context):
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    return list((axis_rotation(cs.to_halo_rotation).to_3x3() @ context.scene.cursor.location) * cs.to_world_scale)


def bound(rows, index):
    if not 0 <= index < len(rows):
        raise ValueError('Select a task direction point.')
    return rows[index]


@lru_cache(maxsize=16)
def preview_points(data, table):
    result = []
    for point in json.loads(data) or ():
        try:
            frame = tags.frame_binding(point, table)
        except ValueError:
            result.append(None)
        else:
            result.append((tuple(point['position']), frame))
    return tuple(result)


def guide_vertices(points, transforms, coordinates, selected):
    world = []
    for point in points:
        center = None
        if point is not None:
            position, frame = point
            if frame is None:
                center = coordinates.position(position, world_units=True)
            elif frame in transforms:
                center = coordinates.position(transforms[frame].point(position, to_world=True), world_units=True)
        world.append(center)
    path, markers, active = [], [], []
    radius = coordinates.distance(.09, world_units=True)
    up = Vector((0., 0., 1.))
    for start, end in zip(world, world[1:]):
        if start is None or end is None:
            continue
        path.extend((start, end))
        direction = end - start
        if direction.length <= radius:
            continue
        size = min(direction.length * .25, radius * 3.)
        direction.normalize()
        side = direction.cross(up)
        if side.length_squared < 1e-6:
            side = direction.cross(Vector((1., 0., 0.)))
        side = side.normalized() * (size * .5)
        base = end - direction * size
        path.extend((end, base + side, end, base - side))
    for index, point in enumerate(world):
        if point is None:
            continue
        chosen = index == selected
        size = radius * (1.6 if chosen else 1.)
        lines = active if chosen else markers
        for axis in range(3):
            start, end = point.copy(), point.copy()
            start[axis] -= size
            end[axis] += size
            lines.extend((start, end))
    return path, markers, active


def draw_overlay(key, points, transforms, coordinates, selected, *, xray):
    overlay.draw_geometry((key, coordinates, selected),
        lambda: guide_vertices(points, transforms, coordinates, selected), (True, True, True),
        ((.24, .63, 1., .95), (.45, .75, 1., .95), (1., .71, .24, 1.)), (2.2, 1.8, 2.5), xray=xray)


class NWO_OT_TaskDirectionPoint(bpy.types.Operator):
    bl_idname = 'nwo.task_direction_point'
    bl_label = 'Task Direction Point'
    bl_options = {'UNDO'}

    action: bpy.props.EnumProperty(items=tuple((k, label, '') for k, label in (
        ('ADD', 'Add at Cursor'), ('EDIT', 'Edit Coordinates'), ('ATTACH', 'Set Reference Frame'),
        ('CURSOR', 'Move to Cursor'), ('LOCATE', 'Frame Point'), ('UP', 'Move Earlier'),
        ('DOWN', 'Move Later'), ('REMOVE', 'Remove Point'), ('SELECT', 'Select Point'))), options={'SKIP_SAVE'})
    index: bpy.props.IntProperty(default=-1, options={'SKIP_SAVE', 'HIDDEN'})
    position: bpy.props.FloatVectorProperty(name='Position', size=3, precision=4, options={'SKIP_SAVE'})
    frame: bpy.props.EnumProperty(name='Reference Frame', items=frames_menu, options={'SKIP_SAVE'})
    anchor: bpy.props.StringProperty(name='Anchor Object', search=search_anchor, options={'SKIP_SAVE'})
    node: bpy.props.StringProperty(name='Model Node', search=search_node, options={'SKIP_SAVE'})
    axes: bpy.props.EnumProperty(name='Projection Axes', items=ai_spawn_frames.NODE_AXES, default='AUTO', options={'SKIP_SAVE'})
    bsp: bpy.props.EnumProperty(name='Structure BSP', items=bsps_menu, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return selection(context) is not None

    def invoke(self, context, _event):
        _draft, row, self._opened = selection(context)
        rows = json.loads(row.directions) or []
        if self.action in {'ADD', 'EDIT', 'ATTACH'}:
            point = rows[row.direction_index] if 0 <= row.direction_index < len(rows) else None
            if self.action != 'ADD' and point is None:
                return {'CANCELLED'}
            self.bsp = str(point['bsp']) if point and str(point['bsp']) in {v[0] for v in bsps_menu(self, context)} else '-1'
            if self.action == 'EDIT':
                self.position = point['position']
            if self.action == 'ATTACH':
                current = 'CURRENT_NODE' if point['frame'] >= reference.DRAFT_FRAME else str(point['frame'])
                self.frame = current if current in {v[0] for v in frames_menu(self, context)} else '-1'
            return context.window_manager.invoke_props_dialog(self, title=self.bl_rna.properties['action'].enum_items[self.action].name)
        return self.execute(context)

    def draw(self, _context):
        if self.action == 'ATTACH':
            self.layout.prop(self, 'frame')
            if self.frame == 'NODE':
                self.layout.prop(self, 'anchor')
                self.layout.prop(self, 'node')
                self.layout.prop(self, 'axes')
            self.layout.label(text='Preserves the point’s world position.')
        else:
            if self.action == 'EDIT':
                self.layout.label(text='Coordinates in the point’s reference frame, in world units.')
                self.layout.prop(self, 'position')
            self.layout.prop(self, 'bsp')

    def execute(self, context):
        from . import objectives
        try:
            active = selection(context)
            if not active or getattr(self, '_opened', active[2]) != active[2]:
                raise ValueError('The selected task direction changed. Open the point again.')
            draft, row, self._opened = active
            rows = json.loads(row.directions) or []
            index = row.direction_index
            action = self.action
            if action == 'SELECT':
                bound(rows, self.index)
                row.direction_index = self.index
                objectives.redraw(None, context)
                return {'FINISHED'}
            if action == 'ADD':
                if len(rows) >= 8:
                    raise ValueError('A Reach task direction can contain eight points.')
                index = len(rows)
                rows.append(dict(position=cursor(context), frame=-1, binding='', bsp=int(self.bsp)))
            else:
                point = bound(rows, index)
                if action == 'EDIT':
                    point.update(position=list(self.position), bsp=int(self.bsp))
                elif action == 'REMOVE':
                    rows.pop(index)
                    index = max(0, min(index, len(rows) - 1))
                elif action in {'UP', 'DOWN'}:
                    other = index + (1 if action == 'DOWN' else -1)
                    bound(rows, other)
                    rows[index], rows[other] = rows[other], rows[index]
                    index = other
                else:
                    frames = objectives._catalog.frames
                    old = tags.frame_binding(point, frames)
                    selector, new = point['frame'], old
                    if action == 'ATTACH' and self.frame == 'NODE':
                        owner, choices = ai_spawn_frames.anchor_nodes(draft, self.anchor)
                        chosen = self.node or next(iter(choices), None)
                        if chosen not in choices:
                            raise ValueError('Choose a node from the anchor’s model.')
                        new = script_point_frames.choose_node_frame(
                            draft, owner, choices[chosen], self.axes, (frame for frame in frames if frame is not None))
                        selector = frames.index(new) if new in frames else reference.draft_selector(new)
                    elif action == 'ATTACH' and self.frame != 'CURRENT_NODE':
                        selector = int(self.frame)
                        if selector != -1 and (not 0 <= selector < len(frames) or frames[selector] is None):
                            raise ValueError('Choose a saved reference frame, Object Node or World.')
                        new = frames[selector] if selector >= 0 else None
                    self._edit = rows, index, old, new, selector, cursor(context)
                    requested = {frame for frame in (old, new) if frame is not None}
                    if not requested:
                        return self.finish(context, {})
                    if script_point_frames.offline(context):
                        return self.finish(context, script_point_frames.saved_poses(draft, requested))
                    from .. import game_view
                    from ...game import sapien_reference_frames
                    view = game_view._live
                    live = getattr(view, 'sapien_sync', None)
                    if (not live or live.closed or live.failed or view.window != context.window or view.suspended
                            or (live.root / live.source).resolve() != Path(draft.source).resolve()):
                        raise ValueError('Open the same scenario in Sapien Editor View to resolve the moving anchor.')
                    writer = live.state.get('objectives')
                    if not writer:
                        raise ValueError('Wait for the scenario reference frames to sync.')
                    self._live = live
                    self._future = live.session._submit_operation(
                        lambda _client, deadline: sapien_reference_frames.sample(writer.session, writer.expected,
                            tuple(requested), deadline, require_anchor=True), timeout=8)
                    self._timer = context.window_manager.event_timer_add(.08, window=context.window)
                    context.window_manager.modal_handler_add(self)
                    return {'RUNNING_MODAL'}
            row.direction_index = index
            if action == 'REMOVE' and not rows:
                state = objectives.browser(context)
                oi, ti = state.objective_index, objectives.task(state).index
                original = json.loads(draft.baseline)
                if (oi >= len(original) or ti >= len(original[oi]['tasks']) or
                        original[oi]['tasks'][ti].get('directions') is None):
                    rows = None
            row.directions = json.dumps(rows, separators=(',', ':'))
            return {'FINISHED'}
        except (IndexError, OSError, ReferenceError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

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
            if getattr(game_view._live, 'sapien_sync', None) != self._live:
                raise ValueError('The Sapien session changed while locating the point.')
            return self.finish(context, self._future.result())
        except (OSError, ReferenceError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def finish(self, context, poses):
        from . import objectives
        active = selection(context)
        if not active or active[2] != self._opened:
            raise ValueError('The task changed while locating its reference frame.')
        _, row, _ = active
        rows, index, old, new, selector, world_cursor = self._edit
        frames = objectives._catalog.frames
        if any(frame is not None and frame not in poses for frame in (old, new)):
            raise ValueError('The direction point’s anchor has no available model-node pose.')
        point = rows[index]
        if tags.frame_binding(point, frames) != old or (0 <= selector < reference.DRAFT_FRAME and
                                                         (selector >= len(frames) or frames[selector] != new)):
            raise ValueError('The scenario reference frames changed. Open the direction point again.')
        world = world_cursor if self.action == 'CURSOR' else point['position']
        if self.action != 'CURSOR' and old is not None:
            world = poses[old].point(world, to_world=True)
        if self.action == 'LOCATE':
            cs = CoordinateSystem.from_scene(context.scene.nwo)
            if not objectives.frame_points(context.screen, [cs.position(world, world_units=True)], cs.distance(1, world_units=True)):
                raise ValueError('A 3D viewport is required to frame the point.')
        elif self.action != 'ATTACH' or selector != point['frame']:
            point.update(frame=selector, binding=new.pack().hex() if new else '', position=vector(
                world if new is None else poses[new].point(world, to_world=False)))
            row.directions = json.dumps(rows, separators=(',', ':'))
        return {'FINISHED'}


def draw(layout, row):
    rows = json.loads(row.directions) or []

    def button(line, action, text, icon):
        op = line.operator('nwo.task_direction_point', text=text, icon=icon)
        op.action = action

    layout.label(text='Task Direction')
    for i, p in enumerate(rows):
        name = 'World' if p['frame'] < 0 else 'Pending Object Node' if p['frame'] >= reference.DRAFT_FRAME else f'Frame {p["frame"]}'
        label = f'{i + 1} · {name}'
        op = layout.operator('nwo.task_direction_point', text=label, depress=i == row.direction_index)
        op.action, op.index = 'SELECT', i
    line = layout.row(align=True)
    add = line.row(align=True)
    add.enabled = len(rows) < 8
    button(add, 'ADD', 'Add at Cursor', 'ADD')
    if not 0 <= row.direction_index < len(rows):
        return
    button(line, 'REMOVE', '', 'REMOVE')
    for action, icon, enabled in (('UP', 'TRIA_UP', row.direction_index > 0),
                                  ('DOWN', 'TRIA_DOWN', row.direction_index < len(rows) - 1)):
        part = line.row(align=True)
        part.enabled = enabled
        button(part, action, '', icon)
    p = rows[row.direction_index]
    layout.label(text=', '.join(format(x, '.3f') for x in p['position']))
    line = layout.row(align=True)
    button(line, 'EDIT', 'Coordinates', 'GREASEPENCIL')
    button(line, 'ATTACH', 'Reference Frame', 'CONSTRAINT')
    line = layout.row(align=True)
    button(line, 'CURSOR', 'Move to Cursor', 'PIVOT_CURSOR')
    button(line, 'LOCATE', 'Frame Point', 'VIEWZOOM')
