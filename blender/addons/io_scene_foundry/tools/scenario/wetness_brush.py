"""Paint the bound Reach cluster vertices with one Blender undo step per stroke."""
from pathlib import Path
from time import monotonic

import bpy
from bpy_extras import view3d_utils
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.kdtree import KDTree

from ...coordinate_system import CoordinateSystem, axis_rotation
from . import wetness


class FramePending(ValueError):
    pass


class Patch:
    def __init__(self, surface):
        self.triangles = surface.triangles
        self.tree = BVHTree.FromPolygons(surface.positions, surface.triangles, all_triangles=True)
        self.points = KDTree(len(surface.positions))
        self.neighbours = [set() for _ in surface.positions]
        seams = {}
        for index, position in enumerate(surface.positions):
            key = tuple(position)
            first = seams.setdefault(key, index)
            if first != index:
                self.neighbours[index].add(first)
                self.neighbours[first].add(index)
            self.points.insert(position, index)
        self.points.balance()
        for triangle in self.triangles:
            for index in triangle:
                self.neighbours[index].update(triangle)

    def within(self, hit, face, radius):
        nearby = {index for _, index, _ in self.points.find_range(hit, radius)}
        selected = set()
        pending = list(nearby.intersection(self.triangles[face]))
        while pending:
            index = pending.pop()
            if index in selected:
                continue
            selected.add(index)
            pending.extend(self.neighbours[index].intersection(nearby) - selected)
        return list(selected)


class NWO_OT_WetnessBrush(bpy.types.Operator):
    bl_idname = 'nwo.wetness_brush'
    bl_label = 'Paint Surface Wetness'
    bl_description = 'Drag on the selected surface, Shift reverses the brush and Esc cancels the stroke'
    bl_options = {'UNDO'}

    expose: bpy.props.BoolProperty(default=True, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        from . import clusters, workspaces
        state = clusters.browser(context)
        bsp = clusters.selected_bsp(state) if state else None
        return bool(workspaces.mode(context.workspace) == 'BSP' and state and state.view == 'WETNESS'
                    and bsp is not None and wetness._preview_key == wetness.preview_key(state, bsp))

    def invoke(self, context, event):
        from . import clusters, workspaces
        from .. import game_view
        state = clusters.browser(context)
        if (Path(state.root) / wetness._baseline.bitmap).resolve().parent != Path(state.source).parent:
            self.report({'WARNING'}, 'Give this scenario its own wetness bitmap in its scenario folder before painting.')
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
        self.before = wetness._surface
        self.baseline = wetness._baseline
        self.exposure = self.before.exposed.copy()
        self.patch = Patch(self.before)
        self.radius = state.wetness_radius
        self.dragging = self.released = False
        self.last = self.dab = self.timer = None
        self.future = self.frame = self.depth = None
        self.map_token = (self.view.map, self.view.connections) if self.view else None
        if self.view:
            from ..game_view_placement import depth_frame
            try:
                self.future = depth_frame(self.view)
            except ValueError as exc:
                self.report({'INFO'}, str(exc))
                return {'CANCELLED'}
        self.window.cursor_modal_set('PAINT_CROSS')
        self.workspace.status_text_set('Drag to paint · Shift reverses · Esc cancels')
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
        self.window.cursor_modal_restore()
        self.workspace.status_text_set(None)

    def cancel(self, context):
        from . import clusters
        if wetness._preview_key == self.key and wetness._baseline is self.baseline:
            wetness.set_preview(self.before.exposed)
        self.finish(context)
        clusters.redraw()

    def hit(self, context, region, pixel):
        from .. import game_view_placement as placement
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        region_view = self.viewport.spaces.active.region_3d
        rotation = axis_rotation(coordinates.to_halo_rotation).to_3x3()
        origin = view3d_utils.region_2d_to_origin_3d(region, region_view, pixel)
        direction = view3d_utils.region_2d_to_vector_3d(region, region_view, pixel)
        world_origin = rotation @ origin * coordinates.to_world_scale
        world_direction = rotation @ direction
        visible = None
        if self.view:
            from ...game import game_view_geometry as geometry
            from ...game.game_view_display import contains, display_rect
            from ...game.game_view_surfaces import Surfaces
            if not contains(display_rect(self.viewport, region, context.window_manager), pixel):
                return None, None
            if self.depth is None:
                if self.future is None:
                    try:
                        self.future = placement.depth_frame(self.view)
                    except ValueError as exc:
                        raise FramePending(str(exc)) from exc
                if not self.future.done():
                    raise FramePending('Waiting for game depth.')
                try:
                    self.frame, _ = self.future.result()
                except ValueError as exc:
                    self.future = None
                    raise FramePending(str(exc)) from exc
                self.depth = Surfaces(self.frame)
            try:
                with context.temp_override(area=self.viewport, region=region):
                    uv = placement.surface_uv(bpy.context, self.frame, pixel)
            except ValueError as exc:
                # The artist may navigate before pressing the brush. Capture
                # the new camera on the next dab instead of retaining stale depth.
                self.future = self.frame = self.depth = None
                raise FramePending(str(exc)) from exc
            visible = Vector(self.depth.at(uv).position)
            world_origin, world_direction = map(Vector, geometry.ray(self.frame[6], uv))
        position, _, face, _ = self.patch.tree.ray_cast(world_origin, world_direction)
        if face is not None:
            if visible is not None:
                tolerance = min(.15, max(.01, (world_origin - visible).length * .002))
                if (position - visible).length > tolerance:
                    return None, None
            elif context.scene.ray_cast(context.evaluated_depsgraph_get(), origin, direction,
                                        distance=max(0., (position - world_origin).length / coordinates.to_world_scale - .005))[0]:
                return None, None
        return position, face

    def stroke(self, context, region, pixel, expose):
        previous = self.last if self.last is not None else pixel
        length = max(abs(b - a) for a, b in zip(previous, pixel))
        steps = min(40, max(1, int(length / 4)))
        selected = set()
        for step in range(1, steps + 1):
            point = tuple(a + (b - a) * step / steps for a, b in zip(previous, pixel))
            try:
                position, face = self.hit(context, region, point)
            except FramePending:
                raise
            except ValueError:
                continue
            if face is not None:
                selected.update(self.patch.within(position, face, self.radius))
        self.last = pixel
        if selected:
            indices = list(selected)
            if (self.exposure[indices] != expose).any():
                self.exposure[indices] = expose
                wetness.set_preview(self.exposure.copy())
                self.viewport.tag_redraw()

    def modal(self, context, event):
        from . import clusters
        from .. import game_view
        state = clusters.browser(context)
        bsp = clusters.selected_bsp(state) if state else None
        if (event.type in {'ESC', 'RIGHTMOUSE', 'WINDOW_DEACTIVATE'} or bsp is None
                or context.workspace != self.workspace or self.viewport not in tuple(context.screen.areas)
                or self.key != wetness.preview_key(state, bsp) or wetness._baseline is not self.baseline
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
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS' and inside:
            self.dragging = True
        if not self.dragging:
            return {'PASS_THROUGH'}
        if not self.released and event.type in {'LEFTMOUSE', 'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'}:
            self.dab = (pixel, self.expose != event.shift) if inside else None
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
