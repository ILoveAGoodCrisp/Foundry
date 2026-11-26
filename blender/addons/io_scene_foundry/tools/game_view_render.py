"""Capture a Halo still and publish it through Blender's normal render pipeline."""
from concurrent.futures import CancelledError
from contextlib import ExitStack
import time

import bpy
import numpy as np

from ..game import game_view_capture, game_view_geometry, remote_camera, remote_quick
from ..game.game_view_gpu import Pixels as SharedPixels


CAPTURE_ERRORS = (OSError, RuntimeError, ValueError, CancelledError)
SRGB = np.arange(256, dtype=np.float32) / 255
LINEAR = np.where(SRGB <= 0.04045, SRGB / 12.92, ((SRGB + 0.055) / 1.055) ** 2.4)


def output_size(render):
    return tuple(max(1, side * render.resolution_percentage // 100)
                 for side in (render.resolution_x, render.resolution_y))


def frame_pixels(frame):
    width, height, pixels = frame[:3]
    # The game transport starts at the top left. Blender render passes start
    # at the bottom left and use scene-linear colour with straight alpha.
    packed = np.frombuffer(pixels, dtype=np.uint8).reshape(height, width, 4)[::-1, :, :3]
    if len(frame) == 3 or frame[4] in (87, 91):
        packed = packed[..., ::-1]
    return LINEAR[packed]


def screenshot_pixels(path):
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        width, height = image.size
        if not width or not height:
            raise ValueError('Blender could not decode the game screenshot')
        pixels = np.empty(width * height * 4, dtype=np.float32)
        image.pixels.foreach_get(pixels)
        rgb = pixels.reshape(height, width, 4)[..., :3]
        if image.is_float:
            return rgb
        return LINEAR[np.rint(rgb * 255).astype(np.uint8)]
    finally:
        bpy.data.images.remove(image)


def write_result(engine, pixels):
    width, height = engine.resolution_x, engine.resolution_y
    source_h, source_w = pixels.shape[:2]
    # Older kits can capture at the game window size. Crop to the output aspect and
    # sample in linear light so the result still fills the output cleanly.
    scale = max(width / source_w, height / source_h)
    x = np.clip((np.arange(width) + .5 - width / 2) / scale + (source_w - 1) / 2, 0, source_w - 1)
    ix = x.astype(np.intp)
    right = np.minimum(ix + 1, source_w - 1)
    fx = (x - ix).astype(np.float32)[None, :, None]
    for row in range(0, height, 128):
        if engine.test_break():
            return
        end = min(row + 128, height)
        rgba = np.ones((end - row, width, 4), dtype=np.float32)
        if (source_w, source_h) == (width, height):
            rgba[..., :3] = pixels[row:end]
        else:
            y = np.clip((np.arange(row, end) + .5 - height / 2) / scale + (source_h - 1) / 2, 0, source_h - 1)
            iy = y.astype(np.intp)
            above = np.minimum(iy + 1, source_h - 1)
            fy = (y - iy).astype(np.float32)[:, None, None]
            lower = pixels[iy[:, None], ix] * (1 - fx) + pixels[iy[:, None], right] * fx
            upper = pixels[above[:, None], ix] * (1 - fx) + pixels[above[:, None], right] * fx
            rgba[..., :3] = lower * (1 - fy) + upper * fy
        result = engine.begin_result(0, row, width, end - row)
        try:
            for layer in result.layers:
                layer.passes['Combined'].rect = rgba.reshape(-1, 4)
        except Exception:
            engine.end_result(result, cancel=True)
            raise
        engine.end_result(result)


class StillCapture:
    def __init__(self, view, context, size, *, resize_window):
        self.view, self.size = view, size
        self.game = view.session.protocol.game
        self.map_token = view.map, view.connections
        self.resources = ExitStack()
        self.camera = self.future = None
        self.closed = False
        self.resize_target = None
        self.deadline = None
        self.best_frame = None
        try:
            if self.game in {'halo1', 'halo2'} and resize_window:
                self.resize_game_window()
            camera_text = None
            if view.camera_source == 'BLENDER' and view.node_pose_overlays is None:
                camera_text = view.camera_text(context, self.resize_target)
            if self.game == 'halo1':
                if view.native_capture:
                    self.resources.enter_context(view.capture.full_resolution())
                if isinstance(view.frame[2], SharedPixels):
                    view.frame = None
                elif camera_text is None or camera_text == view.last_text:
                    self.best_frame = view.frame
            if camera_text is not None:
                # Wait for the director to apply the pose before asking it to render.
                self.camera = remote_camera.write(view.session, camera_text)
        except CAPTURE_ERRORS:
            self.close()
            raise

    def resize_game_window(self):
        if not all(64 <= side <= 4096 for side in self.size):
            return
        try:
            window = game_view_capture.WindowSize(self.view.capture.hwnd, self.view.session.pid)
            before = window.size()
            if before != self.size:
                self.resources.callback(window.restore)
                after = window.resize(*self.size)
                if after != before and min(after) > 0:
                    self.resize_target = after
        except OSError:
            # A plain screenshot can still be cropped and scaled to the output.
            pass

    def poll(self):
        if self.camera is not None:
            if not self.camera.done():
                return None
            self.camera.result()
            self.camera = None
        if self.future is not None:
            return screenshot_pixels(self.future.result()) if self.future.done() else None

        if self.deadline is None:
            self.deadline = time.monotonic() + 3
        if self.game == 'halo1':
            return self.halo1_frame()
        if self.resize_target is not None and time.monotonic() < self.deadline:
            try:
                frame = self.view.capture.read()
            except CAPTURE_ERRORS:
                self.resize_target = None
            else:
                if frame is None or game_view_geometry.source_size(frame) != self.resize_target:
                    return None
        self.future = remote_quick.screenshot(self.view.session, size=self.size)
        return None

    def halo1_frame(self):
        # Halo 1 has no script command for a still from the current camera.
        frame = self.view.capture.read()
        if frame is not None and not isinstance(frame[2], SharedPixels):
            self.best_frame = frame
            if self.resize_target is None or game_view_geometry.source_size(frame) == self.resize_target:
                return frame_pixels(frame)
        if time.monotonic() < self.deadline:
            return None
        if self.best_frame is not None:
            return frame_pixels(self.best_frame)
        raise RuntimeError('Halo 1 did not provide a frame for the render')

    def close(self):
        if self.closed:
            return
        self.closed = True
        for future in (self.camera, self.future):
            if future is not None:
                future.cancel()
        try:
            self.resources.close()
        finally:
            self.view.last_frame = self.view.started_at = time.monotonic()
            self.view.still_capture = None


class NWO_OT_GameViewRender(bpy.types.Operator):
    bl_idname = 'nwo.game_view_render'
    bl_label = 'Render Live Game View'
    bl_description = 'Capture the current game camera at the resolution in Output Properties'

    @classmethod
    def poll(cls, context):
        from . import game_view
        view = game_view._live
        return (view is not None and context.window == view.window and context.scene == view.scene
                and context.scene.render.engine == game_view.ENGINE)

    def invoke(self, context, event):
        from . import game_view
        view = game_view._live
        if view.still_capture is not None or bpy.app.is_job_running('RENDER'):
            self.report({'INFO'}, 'A render is already running')
            return {'CANCELLED'}
        if view.frame is None or view.suspended or view.loading_screen is not None:
            self.report({'WARNING'}, 'Wait for the game view to finish loading')
            return {'CANCELLED'}
        self.wm = context.window_manager
        self.timer = None
        try:
            self.capture = StillCapture(view, context, output_size(context.scene.render),
                                        resize_window=not game_view.sapien_session(view.session))
        except CAPTURE_ERRORS as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        view.still_capture = self.capture
        try:
            self.timer = self.wm.event_timer_add(0.03, window=context.window)
            self.wm.modal_handler_add(self)
        except RuntimeError as exc:
            self.cancel(context)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        capture = self.capture
        view = capture.view
        if (event.type == 'ESC' and event.value == 'PRESS' or capture.closed or not self.poll(context)
                or view.suspended or (view.map, view.connections) != capture.map_token):
            self.cancel(context)
            return {'CANCELLED'}
        if event.type != 'TIMER':
            return {'RUNNING_MODAL', 'PASS_THROUGH'}
        try:
            pixels = capture.poll()
            if pixels is None:
                return {'RUNNING_MODAL'}
            self.cancel(context)
            settings = context.scene.render
            if capture.size != output_size(settings):
                raise ValueError('Output resolution changed during capture. Press F12 to render again')
            border = settings.use_border
            view.render_pixels = pixels
            try:
                settings.use_border = False
                if 'FINISHED' not in bpy.ops.render.render('EXEC_DEFAULT'):
                    raise RuntimeError('Blender could not publish the game render')
            finally:
                settings.use_border = border
                view.render_pixels = None
            if pixels.shape[:2][::-1] != capture.size:
                self.report({'INFO'}, f'Resized the game capture to {capture.size[0]} × {capture.size[1]}')
            if context.preferences.view.render_display_type != 'NONE':
                bpy.ops.render.view_show('INVOKE_DEFAULT')
        except CAPTURE_ERRORS as exc:
            self.cancel(context)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}

    def cancel(self, context):
        if self.timer is not None:
            self.wm.event_timer_remove(self.timer)
            self.timer = None
        self.capture.close()
