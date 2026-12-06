"""Paint Reach wetness vertices with one Blender undo step per stroke."""
from bisect import bisect_right
from functools import cached_property
from time import monotonic

import bpy
import numpy as np
from bpy_extras import view3d_utils
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.kdtree import KDTree

from ...coordinate_system import CoordinateSystem, axis_rotation
from . import wetness
from .objective_overlay import Overlay


EXPOSED = (.2, .78, 1., 1.)
SHELTERED = (1., .57, .12, 1.)


class FramePending(ValueError):
    pass


class Patch:
    def __init__(self, surface, part=None):
        if part is None:
            self.positions, self.triangles = surface.positions, surface.triangles
        else:
            first_vertex, last_vertex, first_face, last_face = part
            self.positions = surface.positions[first_vertex:last_vertex]
            self.triangles = surface.triangles[first_face:last_face] - first_vertex
        self.tree = BVHTree.FromPolygons(self.positions, self.triangles, all_triangles=True)

    def ray_cast(self, origin, direction):
        return self.tree.ray_cast(origin, direction)

    @cached_property
    def topology(self):
        points = KDTree(len(self.positions))
        neighbours = [set() for _ in self.positions]
        seams = {}
        for index, position in enumerate(self.positions):
            key = tuple(position)
            first = seams.setdefault(key, index)
            if first != index:
                neighbours[index].add(first)
                neighbours[first].add(index)
            points.insert(position, index)
        points.balance()
        for triangle in self.triangles:
            for index in triangle:
                neighbours[index].update(triangle)
        return points, neighbours

    def within(self, hit, face, radius):
        points, neighbours = self.topology
        nearby = {index for _, index, _ in points.find_range(hit, radius)}
        selected = set()
        pending = list(nearby.intersection(self.triangles[face]))
        while pending:
            index = pending.pop()
            if index in selected:
                continue
            selected.add(index)
            pending.extend(neighbours[index].intersection(nearby) - selected)
        return list(selected)


class PartitionedPatch:
    """Keep cluster seams connected and index packed instances when hit."""

    def __init__(self, surface):
        self.surface = surface
        self.face_ends = tuple(part[3] for part in surface.parts)
        positions = [surface.positions[start:end] for start, end, _, _ in surface.parts]
        self.low = np.asarray([vertices.min(axis=0) for vertices in positions])
        self.high = np.asarray([vertices.max(axis=0) for vertices in positions])
        self.patches = {}

    def patch(self, index):
        if index not in self.patches:
            self.patches[index] = Patch(self.surface, self.surface.parts[index])
        return self.patches[index]

    def ray_cast(self, origin, direction):
        origin_data = np.asarray(origin, dtype=np.float64)
        direction_data = np.asarray(direction, dtype=np.float64)
        moving = direction_data != 0.
        if not moving.any():
            return None, None, None, None
        outside = np.any(~moving & ((origin_data < self.low) | (origin_data > self.high)), axis=1)
        low = (self.low[:, moving] - origin_data[moving]) / direction_data[moving]
        high = (self.high[:, moving] - origin_data[moving]) / direction_data[moving]
        enter = np.maximum(0., np.minimum(low, high).max(axis=1))
        leave = np.maximum(low, high).min(axis=1)
        candidates = np.flatnonzero(~outside & (enter <= leave))
        closest = float('inf')
        result = None, None, None, None
        for index in candidates[np.argsort(enter[candidates], kind='stable')]:
            if enter[index] > closest:
                break
            position, normal, face, distance = self.patch(index).ray_cast(origin, direction)
            if face is not None and distance < closest:
                closest = distance
                result = position, normal, int(face) + self.surface.parts[index][2], distance
        return result

    def within(self, hit, face, radius):
        index = bisect_right(self.face_ends, face)
        first_vertex, _, first_face, _ = self.surface.parts[index]
        return [first_vertex + vertex for vertex in self.patch(index).within(hit, face - first_face, radius)]


class BrushCursor:
    """Display the same connected samples that a single dab will paint."""
    def __init__(self, surface, window, viewport):
        self.surface = surface
        self.window, self.viewport = window, viewport
        self.hit = None
        self.revision = 0
        self.overlay = Overlay()

    def clear(self):
        if self.hit is not None:
            self.hit = None
            self.overlay.clear()
            try:
                self.viewport.tag_redraw()
            except ReferenceError:
                pass

    def update(self, position, face, indices, radius, expose):
        if face is None:
            self.clear()
            return
        self.hit = tuple(position), face, indices, radius, expose
        self.revision += 1
        self.projection = self.viewport.spaces.active.region_3d.perspective_matrix.copy()
        self.viewport.tag_redraw()

    def vertices(self, coordinates):
        center, face, indices, radius, expose = self.hit
        a, b, c = self.surface.positions[self.surface.triangles[face]]
        normal = np.cross(b - a, c - a)
        length = np.linalg.norm(normal)
        if length < 1e-12:
            return ((), (), ()) if expose is None else ((), ())
        normal /= length
        tangent = np.cross(normal, (0., 0., 1.) if abs(normal[2]) < .9 else (0., 1., 0.))
        tangent /= np.linalg.norm(tangent)
        bitangent = np.cross(normal, tangent)
        angles = np.linspace(0, 2 * np.pi, 49)
        ring = center + radius * (np.cos(angles)[:, None] * tangent + np.sin(angles)[:, None] * bitangent)
        ring = np.stack((ring[:-1], ring[1:]), axis=1).reshape(-1, 3)
        # Tiny crosses identify individual samples even when the hit triangle
        # is larger than the brush or overlaps a disconnected shell.
        points = self.surface.positions[indices]
        arms = np.asarray((-tangent, tangent, -bitangent, bitangent)) * min(.04, radius * .04)
        marks = (points[:, None] + arms).reshape(-1, 3)
        rotation = np.asarray(axis_rotation(coordinates.from_halo_rotation).to_3x3())
        scale = coordinates.distance(1., world_units=True)
        ring = (ring @ rotation.T * scale).astype(np.float32)
        marks = (marks @ rotation.T * scale).astype(np.float32)
        if expose is None:
            saved = self.surface.exposed[indices]
            crosses = marks.reshape(-1, 4, 3)
            return ring, crosses[saved].reshape(-1, 3), crosses[~saved].reshape(-1, 3)
        return ring, marks

    def draw(self, context, coordinates, xray):
        if (self.hit is None or context.window != self.window or context.area != self.viewport
                or context.region_data is None or self.projection != context.region_data.perspective_matrix):
            return
        if self.hit[-1] is None:
            colors = ((1., 1., 1., 1.), EXPOSED, SHELTERED)
            widths = (1.8, 2.5, 2.5)
        else:
            color = EXPOSED if self.hit[-1] else SHELTERED
            colors = (color, color)
            widths = (1.8, 2.5)
        self.overlay.draw_geometry((self.revision, coordinates), lambda: self.vertices(coordinates),
                                   (True,) * len(colors), colors, widths, xray=xray)


class NWO_OT_WetnessBrush(bpy.types.Operator):
    bl_idname = 'nwo.wetness_brush'
    bl_label = 'Paint Surface Wetness'
    bl_description = 'Preview the affected vertices under the cursor, then drag to paint. Shift reverses the brush and Esc cancels'
    bl_options = {'UNDO'}

    expose: bpy.props.BoolProperty(default=True, options={'SKIP_SAVE'})
    restore_saved: bpy.props.BoolProperty(name='Restore Saved Exposure', options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.restore_saved:
            return 'Restore the saved exposure of each vertex under the brush. Esc cancels the stroke'
        return cls.bl_description

    @classmethod
    def poll(cls, context):
        return wetness.displayed_surface(context) is not None

    def invoke(self, context, event):
        from . import workspaces
        from .. import game_view
        target = wetness.displayed_surface(context)
        if target is None:
            return {'CANCELLED'}
        state, _ = target
        try:
            wetness.require_owned_bitmap(state)
        except ValueError as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        self.viewport = workspaces.main_view(context.screen)
        if not self.viewport:
            return {'CANCELLED'}
        self.view = game_view._live
        if self.view and (self.view.area != self.viewport or self.view.scene != context.scene):
            self.view = None
        if self.view and self.view.camera_source != 'BLENDER':
            self.report({'WARNING'}, 'Switch Live View to Editor View to paint wetness.')
            return {'CANCELLED'}
        self.window, self.workspace = context.window, context.workspace
        self.key = wetness._preview_key
        self.baseline = wetness._baseline
        self.preview = self.before = wetness._surface
        self.exposure = self.before.exposed.copy()
        self.patch = wetness.brush_patch()
        self.radius = state.wetness_radius
        self.dragging = self.released = False
        self.last = self.dab = self.timer = None
        self.future = self.frame = self.depth = None
        self.frame_stamp = 0.
        self.map_token = (self.view.map, self.view.connections) if self.view else None
        if self.view:
            from ..game_view_placement import depth_frame
            try:
                self.future = depth_frame(self.view)
            except ValueError:
                # The next hover or dab retries when Live View has fresh depth.
                pass
        self.cursor_overlay = wetness.brush_cursor = BrushCursor(self.baseline, self.window, self.viewport)
        self.hover_pixel = None
        self.next_hover = 0.
        self.window.cursor_modal_set('PAINT_CROSS')
        if self.restore_saved:
            self.workspace.status_text_set('Drag to restore blue vertices to exposed and amber to sheltered · Esc cancels')
        else:
            self.workspace.status_text_set('Hover to preview vertices · Drag to paint · Shift reverses · Esc cancels')
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def clear_timer(self, context):
        if self.timer is not None:
            context.window_manager.event_timer_remove(self.timer)
            self.timer = None

    def finish(self, context):
        self.clear_timer(context)
        if self.future is not None:
            self.future.cancel()
        if wetness.brush_cursor is self.cursor_overlay:
            wetness.brush_cursor = None
        self.cursor_overlay.clear()
        self.window.cursor_modal_restore()
        self.workspace.status_text_set(None)

    def cancel(self, context):
        from . import clusters
        if wetness._preview_key == self.key and wetness._surface is self.preview:
            wetness.set_preview(self.before.exposed)
        self.finish(context)
        clusters.redraw()

    def hit(self, context, region, pixel):
        from .. import game_view_placement as placement
        visible = None
        if self.view:
            from ...game.game_view_display import contains, display_rect
            from ...game.game_view_surfaces import Surfaces
            if not contains(display_rect(self.viewport, region, context.window_manager), pixel):
                return None, None
            if self.depth is not None and not self.dragging and monotonic() - self.frame_stamp > .25:
                self.future = self.frame = self.depth = None
            if self.depth is None:
                if self.future is None:
                    try:
                        self.future = placement.depth_frame(self.view)
                    except ValueError as exc:
                        raise FramePending(str(exc)) from exc
                if not self.future.done():
                    raise FramePending('Waiting for game depth.')
                try:
                    self.frame, self.frame_stamp = self.future.result()
                except ValueError as exc:
                    self.future = None
                    raise FramePending(str(exc)) from exc
                if monotonic() - self.frame_stamp > .5:
                    self.future = self.frame = None
                    raise FramePending('Waiting for fresh game depth.')
                self.depth = Surfaces(self.frame)
            try:
                with context.temp_override(area=self.viewport, region=region):
                    uv = placement.surface_uv(bpy.context, self.frame, pixel)
            except ValueError as exc:
                # The artist may navigate before pressing the brush. Capture
                # the new camera on the next dab instead of retaining stale depth.
                self.future = self.frame = self.depth = None
                raise FramePending(str(exc)) from exc
            world_origin, world_direction, visible = map(Vector, self.depth.ray_at(uv))
        else:
            coordinates = CoordinateSystem.from_scene(context.scene.nwo)
            region_view = self.viewport.spaces.active.region_3d
            rotation = axis_rotation(coordinates.to_halo_rotation).to_3x3()
            origin = view3d_utils.region_2d_to_origin_3d(region, region_view, pixel)
            direction = view3d_utils.region_2d_to_vector_3d(region, region_view, pixel)
            world_origin = rotation @ origin * coordinates.to_world_scale
            world_direction = rotation @ direction
        position, _, face, _ = self.patch.ray_cast(world_origin, world_direction)
        if face is not None:
            if visible is not None:
                tolerance = min(.15, max(.01, (world_origin - visible).length * .002))
                if (position - visible).length > tolerance:
                    return None, None
            elif context.scene.ray_cast(context.evaluated_depsgraph_get(), origin, direction,
                                        distance=max(0., (position - world_origin).length / coordinates.to_world_scale - .005))[0]:
                return None, None
        return position, face

    def samples(self, context, region, pixel):
        position, face = self.hit(context, region, pixel)
        indices = self.patch.within(position, face, self.radius) if face is not None else []
        return position, face, indices

    def hover(self, context, region, pixel, expose):
        now = monotonic()
        if now >= self.next_hover:
            self.next_hover = now + .04
            try:
                self.cursor_overlay.update(*self.samples(context, region, pixel), self.radius, expose)
                self.clear_timer(context)
                return
            except FramePending:
                self.cursor_overlay.clear()
                if now >= self.hover_deadline:
                    self.clear_timer(context)
                    return
            except (ValueError, OSError, RuntimeError):
                self.cursor_overlay.clear()
                self.clear_timer(context)
                return
        if self.timer is None:
            self.timer = context.window_manager.event_timer_add(.06, window=self.window)

    def stroke(self, context, region, pixel, expose):
        previous = self.last if self.last is not None else pixel
        length = max(abs(b - a) for a, b in zip(previous, pixel))
        steps = min(40, max(1, int(length / 4)))
        selected = set()
        for step in range(1, steps + 1):
            point = tuple(a + (b - a) * step / steps for a, b in zip(previous, pixel))
            try:
                position, face, indices = self.samples(context, region, point)
            except FramePending:
                self.cursor_overlay.clear()
                raise
            except ValueError:
                self.cursor_overlay.clear()
                continue
            selected.update(indices)
            if step == steps:
                self.cursor_overlay.update(position, face, indices, self.radius, expose)
        self.last = pixel
        if selected:
            indices = list(selected)
            desired = self.baseline.exposed[indices] if expose is None else expose
            if (self.exposure[indices] != desired).any():
                self.exposure[indices] = desired
                wetness.set_preview(self.exposure.copy())
                self.preview = wetness._surface
                self.viewport.tag_redraw()

    def modal(self, context, event):
        from . import clusters
        from .. import game_view
        state = clusters.browser(context)
        bsp = clusters.selected_bsp(state) if state else None
        if (event.type in {'ESC', 'RIGHTMOUSE', 'WINDOW_DEACTIVATE'} or bsp is None
                or context.workspace != self.workspace or self.viewport not in tuple(context.screen.areas)
                or self.key != wetness.preview_key(state, bsp) or wetness._surface is not self.preview
                or (self.view and (game_view._live is not self.view or self.view.camera_source != 'BLENDER'
                                   or (self.view.map, self.view.connections) != self.map_token))):
            self.cancel(context)
            return {'CANCELLED'}
        region = next((row for row in self.viewport.regions if row.type == 'WINDOW'), None)
        if region is None:
            self.cancel(context)
            return {'CANCELLED'}
        pixel = event.mouse_x - region.x, event.mouse_y - region.y
        inside = 0 <= pixel[0] < region.width and 0 <= pixel[1] < region.height
        expose = None if self.restore_saved else self.expose != event.shift
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS' and inside:
            self.clear_timer(context)
            if self.view and self.depth is not None and monotonic() - self.frame_stamp > .25:
                self.future = self.frame = self.depth = None
            self.dragging = True
        if not self.dragging:
            if not inside:
                self.hover_pixel = None
                self.cursor_overlay.clear()
                self.clear_timer(context)
            elif event.type in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE', 'LEFT_SHIFT', 'RIGHT_SHIFT'}:
                self.hover_pixel = pixel
                self.hover_deadline = monotonic() + 1.5
                self.hover(context, region, pixel, expose)
            elif event.type == 'TIMER' and self.timer is not None and self.hover_pixel is not None:
                self.hover(context, region, self.hover_pixel, expose)
            return {'PASS_THROUGH'}
        if not self.released and event.type in {'LEFTMOUSE', 'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'}:
            self.dab = (pixel, expose) if inside else None
            if not inside:
                self.cursor_overlay.clear()
            if self.last is None or not inside:
                self.last = pixel if inside else None
        if event.type == 'LEFTMOUSE' and event.value == 'RELEASE':
            self.released = True
        if self.dab is not None:
            if self.timer is not None and event.type == 'TIMER' and monotonic() < self.next_retry:
                return {'RUNNING_MODAL'}
            try:
                self.stroke(context, region, *self.dab)
            except FramePending as exc:
                now = monotonic()
                if self.timer is None:
                    self.timer = context.window_manager.event_timer_add(.06, window=self.window)
                    self.frame_deadline = now + 1.5
                self.next_retry = now + .06
                if now < self.frame_deadline:
                    return {'RUNNING_MODAL'}
                self.report({'INFO'}, str(exc))
                self.cancel(context)
                return {'CANCELLED'}
            except (OSError, RuntimeError) as exc:
                self.report({'WARNING'}, str(exc))
                self.cancel(context)
                return {'CANCELLED'}
            self.dab = None
        self.clear_timer(context)
        if self.released:
            changed = wetness.stage_stroke(context.scene, state, bsp, self.exposure)
            self.finish(context)
            clusters.redraw()
            return {'FINISHED'} if changed else {'CANCELLED'}
        return {'RUNNING_MODAL'}
