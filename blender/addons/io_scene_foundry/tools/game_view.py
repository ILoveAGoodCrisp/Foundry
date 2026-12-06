"""Experimental viewport backed by an independently running TagTest."""
import time
from dataclasses import dataclass, replace
from pathlib import Path

import bpy
import gpu
import numpy as np
from mathutils import Matrix, Vector
from bpy.app.handlers import persistent
from gpu_extras.batch import batch_for_shader

from ..game import game_view_capture, game_view_depth, game_view_geometry, remote_camera
from ..game.game_view_display import display_rect, display_size, contains, follow_scale
from ..game.game_view_gpu import Pixels as SharedPixels
from ..game.game_view_projection import projection
from ..game.game_view_performance import WorkBudget, Monitor, BACKGROUND_SECONDS
from . import camera_sync
from . import game_view_placement, game_view_render
from .game_view_loading import LoadingScreen
from .. import features

ENGINE = 'FOUNDRY_GAME_VIEW'
SUPPORTED_GAMES = frozenset(profile[0] for profile in game_view_depth.PROFILES.values())
GAME_NAMES = {'halo1': 'Halo 1', 'halo2': 'Halo 2', 'halo3': 'Halo 3', 'halo3odst': 'ODST', 'reach': 'Reach', 'halo4': 'Halo 4', 'halo2a': 'H2AMP'}
_live = None
_save_view = None
_status = ''
_draw_error = ''
DEPTH_SUPPORTED = 'bl_write_viewport_depth' in bpy.types.RenderEngine.bl_rna.properties
IDLE_VALIDATION_INTERVAL = .05
_keymaps = []
_registered = False

# Retain the experimental picking/highlight implementation, but leave Blender's
# normal selection controls in charge until the live-view interaction is refined.
CUSTOM_SELECTION = False
CUSTOM_HIGHLIGHTS = False
VIEWPORT_CAMERA_FIELDS = ('view_location', 'view_rotation', 'view_distance', 'view_perspective',
                          'view_camera_offset', 'view_camera_zoom')


def viewport_camera(space):
    region = space.region_3d
    return (tuple(tuple(getattr(region, name)) if name in {'view_location', 'view_rotation', 'view_camera_offset'}
                  else getattr(region, name) for name in VIEWPORT_CAMERA_FIELDS),
            space.lens)


def restore_viewport_camera(space, camera):
    fields, lens = camera
    for name, value in zip(VIEWPORT_CAMERA_FIELDS, fields):
        setattr(space.region_3d, name, value)
    space.lens = lens


def editing_available(context):
    return (_live is not None and _live.depth and _live.edits is not None and _live.frame is not None
            and not gameplay_preview(_live.session)
            and _live.editing_scenario() and _live.loading_screen is None
            and getattr(_live, 'camera_source', 'BLENDER') == 'BLENDER'
            and context.area == _live.area and context.mode == 'OBJECT')


class GameViewDisplay:
    """Preserve the scene's grading while showing already-tonemapped SDR frames.

    Blender applies scene colour management after RenderEngine.view_draw;
    bl_use_postprocess controls compositing, not this display transform.
    """
    def __init__(self, scene):
        self.scene = scene
        self.device = scene.display_settings.display_device
        self.settings = {name: getattr(scene.view_settings, name) for name in (
            'view_transform', 'look', 'exposure', 'gamma', 'use_curve_mapping',
            'use_white_balance') if hasattr(scene.view_settings, name)}

    def apply(self):
        self.scene.display_settings.display_device = 'sRGB'
        settings = self.scene.view_settings
        settings.view_transform = 'Standard'
        settings.look = 'None'
        settings.exposure = 0
        settings.gamma = 1
        settings.use_curve_mapping = False
        if hasattr(settings, 'use_white_balance'): settings.use_white_balance = False

    def restore(self):
        self.scene.display_settings.display_device = self.device
        for name, value in self.settings.items():
            setattr(self.scene.view_settings, name, value)


def camera_running(pid):
    return _live is not None and _live.session.pid == int(pid)


def object_sync_running(session):
    """Live editing owns its transform stream for the selected game session."""
    return (_live is not None and _live.session is session
            and (_live.edits is not None or sapien_object_sync(session) is not None))


def sapien_object_sync(session):
    controller=getattr(_live,'sapien_sync',None)
    return controller if (_live is not None and _live.session is session and controller is not None
                          and not controller.closed) else None


def follow_game(pid):
    """Release outgoing camera updates before a player/freecam mode command."""
    if camera_running(pid):
        from . import game_view_play
        if game_view_play.active(_live):game_view_play.stop('Player controls released for game camera',restore_camera=False)
        _live.set_camera_source('GAME')


def eligible(ob):
    from .haloscript_dropped_placements import owns
    return (ob.type == 'EMPTY' and ob.nwo.marker_type == '_connected_geometry_marker_type_scenario_object'
            and not owns(ob)
            and (ob.nwo.scenario_object_unique_name or
                 getattr(ob.nwo, 'scenario_object_identifier', '') and getattr(ob.nwo, 'scenario_object_source_scenario', ''))
            and ob.visible_get() and not ob.hide_select)


def object_tag(ob):
    from .. import utils
    return utils.relative_path(ob.nwo.marker_game_instance_tag_name.strip())


def candidate(ob, game='reach'):
    from ..game.game_view_picking import Candidate
    from ..game.object_transform import UID_GAMES
    from ..scenario_object_identity import ObjectIdentifier
    identifier = ObjectIdentifier.decode(getattr(ob.nwo, 'scenario_object_identifier', ''))
    source = getattr(ob.nwo, 'scenario_object_source_scenario', '')
    if (game not in UID_GAMES or game == 'halo1' and ob.nwo.scenario_object_unique_name
            and not ob.nwo.get('game_view_use_identifier',False)): identifier, source = None, ''
    if not source: identifier = None
    if identifier is None and not ob.nwo.scenario_object_unique_name:
        if game not in UID_GAMES: raise ValueError(f'{ob.name}: live sync requires a unique scenario object name in this game')
        raise ValueError(f'{ob.name}: import this scenario object to restore its saved ID')
    return Candidate(ob.name, object_tag(ob), identifier, source if identifier else '', ob.session_uid)


def candidates(context):
    result = []
    for ob in context.view_layer.objects:
        if not eligible(ob): continue
        try: result.append(candidate(ob, _live.session.protocol.game if _live else 'reach'))
        except ValueError: pass
    return result


def selection_stamp(context):
    active = context.view_layer.objects.active
    return (tuple(sorted(ob.session_uid for ob in context.selected_objects)),
            active.session_uid if active is not None else None)


def same_matrix(a, b):
    return np.allclose(a, b, atol=1e-6, rtol=0)


def frame_matrix(frame):
    from ..coordinate_system import CoordinateSystem, placement_matrix
    from .. import utils
    convention = CoordinateSystem.from_scene(utils.get_scene_props())
    world = Matrix.Identity(4)
    for i in range(3): world.col[i] = (*[v*frame[0] for v in frame[1+i*3:4+i*3]], 0)
    world.translation = Vector(frame[10:13])
    return placement_matrix(world, 1/convention.to_world_scale, convention.from_halo_rotation, marker=True)


def validate_view(context):
    space = context.space_data
    if space.region_quadviews or space.region_3d.view_perspective not in {'PERSP', 'CAMERA'}:
        raise ValueError('Use a single perspective viewport or perspective camera for Live Game View')
    if space.region_3d.view_perspective == 'CAMERA':
        camera = camera_sync.view_camera(context)
        if camera is None or camera.type != 'CAMERA' or camera.data.type != 'PERSP':
            raise ValueError('Live Game View requires a perspective camera')


class View:
    def __init__(self, context, session):
        self.session = session
        self.connections = session.info().connections
        self.map = session.process.model_context()
        if not self.map[0]: raise ValueError('Load a scenario in TagTest first')
        self.scenario_stamp = self.read_scenario_stamp()
        from ..game.scenario_sync_state import Reconnect
        self.reconnect = Reconnect(self.map, self.connections, follow_scenario=True)
        self.suspended = False
        self.loading_screen = None
        self.loading_started = None
        self.selection_errors = {}
        self.window, self.area, self.space = context.window, context.area, context.space_data
        self.workspace = self.window.workspace
        self.workspace_areas = {self.workspace: self.area}
        self.presentation_paused = False
        self.scene = context.scene
        preview = gameplay_preview(session)
        self.sync_scene_objects = not preview and bool(getattr(context.window_manager,'nwo_game_view_sync_objects',True))
        self.scene_name = self.scene.name
        self.scene_uid = self.scene.session_uid
        self.region = next(r for r in self.area.regions if r.type == 'WINDOW')
        self.previous_engine = self.scene.render.engine
        self.previous_shading = self.space.shading.type
        self.node_pose_overlays = None
        self.display = GameViewDisplay(self.scene)
        self.depth = DEPTH_SUPPORTED
        self.native_capture = self.depth or live_session(session) or getattr(context.window_manager,'nwo_game_view_hide_window',False)
        self.window_visibility = None
        self.auto_capture = not bpy.app.background and gpu.platform.backend_type_get() == 'VULKAN'
        self.camera_source = 'BLENDER'
        self.edit_lens = self.space.lens
        self.follow_viewport = None
        self.capture = (game_view_depth.DepthCapture(session, object_masks=CUSTOM_SELECTION or CUSTOM_HIGHLIGHTS)
                        if self.native_capture else game_view_capture.Capture(session.pid))
        if (self.depth and not (CUSTOM_SELECTION or CUSTOM_HIGHLIGHTS)
                and getattr(context.window_manager, 'nwo_game_view_gpu_sharing', False)
                and gpu.platform.backend_type_get() == 'OPENGL'):
            self.capture.enable_shared()
        self.window_size = None
        self.expected_size = None
        self.picker = self.resolver = self.stream = None
        self.edit_object = None
        self.edit_handle = None
        self.pick_future = None
        self.pick_extend = False
        self.pick_stamp = None
        self.pick_candidates = None
        self.binding_future = None
        self.binding_matrices = {}
        self.binding_attempted = set()
        self.selection_retry_at = 0
        self.binding_seen = None
        self.hover_future = None
        self.hover_position = self.hover_result = self.hover_request = None
        self.next_hover = 0
        self.highlight_generation = 0
        self.undoing = False
        self.restore_edits = False
        self.edits = None
        self.message = ''
        self.sapien_sync = None
        if sapien_session(session):
            from .game_view_sapien import Controller
            self.sapien_sync = Controller(self)
        self.sync_reported = False
        if self.depth and not sapien_session(session) and not preview:
            from ..game import game_view_picking, object_transform
            try:
                self.picker = game_view_picking.Picker(session)
                self.resolver = game_view_picking.Picker(session)
                self.stream = object_transform.Sync(session, live=True)
                if session.protocol.game == 'halo1':
                    from . import haloscript_transform
                    haloscript_transform.recover_missing_ids(context, self.stream)
                from ..game.game_view_editing import Edits
                self.edits = Edits(self.stream)
            except Exception:
                self.capture.close()
                raise
        self.frame = None
        self.still_capture = self.render_pixels = None
        self.frame_size = self.capture.size if self.depth else None
        self.serial = 0
        self.pending = None
        self.player_camera_future = None
        self.last_text = None
        self.started = False
        self.started_at = self.last_frame = time.monotonic()
        self.presented = self.fps = self.last_presented = 0
        self.fps_time = self.started_at

    def take_object_sync(self, context):
        """Hand existing links to live editing without a second transform writer."""
        if self.edits is None: return
        from . import haloscript_transform, haloscript_dropped
        from ..game import object_transform
        resources = haloscript_transform.active()
        if resources is None or resources.stream.session is not self.session: return
        bindings = []
        same_scenario = (resources.scene == context.scene and
            object_transform.key(resources.stream.context[0]) == object_transform.key(self.map[0]))
        if (same_scenario and resources.follow is not None
                and (resources.stream.context != self.map or resources.stream.connections != self.connections)):
            resources.follow.suspend('Waiting to reconnect')
        if (resources.scene == context.scene and resources.stream.context == self.map
                and resources.stream.connections == self.connections and resources.follow is not None):
            for link in resources.follow.links:
                try:
                    ob = link.marker
                    if context.view_layer.objects.get(ob.name) != ob or not eligible(ob): continue
                    link.stream.check()
                    transform = haloscript_transform.sample(context, ob=ob, selected_only=False)
                    if object_transform.selection_key(transform) != link.identity: continue
                    dirty = link.force_write or not haloscript_dropped.same_matrix(link.sample(), link.baseline)
                    bindings.append((ob.session_uid, transform, link.stream.target.entry[1], dirty,
                                     link.pending_wake, ob.select_get()))
                except (ReferenceError, ValueError, OSError):
                    continue  # Stale bindings must be picked again, never retargeted.
        if same_scenario and resources.follow is not None:
            for item in getattr(resources.follow, 'waiting', {}).values():
                try:
                    ob = item.marker
                    transform = haloscript_transform.sample(context, ob=ob, selected_only=False)
                    from ..game.game_view_editing import target_key
                    if target_key(transform) != target_key(item.value): continue
                    value = replace(transform, expected_handle=0)
                    binding = self.edits.bind(ob.session_uid, value, 0)
                    position, rotation, scale = haloscript_transform.matrix_transform(item.baseline)
                    binding.applied = (None if item.force_write else
                        replace(value, position=position, rotation=rotation, scale=scale))
                    binding.recovering, binding.error = True, item.error
                except (ReferenceError, ValueError): continue
        # Cancel the old owner. Preserve its acknowledged baseline so changing
        # renderers cannot turn a game readback into a new teleport/physics hold.
        haloscript_transform.close()
        for uid, transform, handle, dirty, holding, selected in bindings:
            binding = self.edits.bind(uid, replace(transform, expected_handle=handle), handle)
            if dirty: binding.applied = None
            binding.holding = holding
            if holding and not selected: self.edits.releases.add(uid)
        # Ownership is shown from the live view state, so stopping the view
        # cannot leave a stale "automatic sync" message in the standalone UI.
        resources.wm.nwo_haloscript.transform.status = ''

    def set_camera_source(self, source):
        if source!='GAME':
            from . import game_view_play
            if game_view_play.active(self):game_view_play.stop(restore_camera=False)
        if source == self.camera_source: return
        if source not in ('BLENDER', 'GAME'): raise ValueError('Unknown live view camera source')
        self.cancel_player_camera()
        if source == 'GAME':self.ensure_native_capture()
        if self.pending is not None:
            self.pending.cancel()
            self.pending = None
        if self.pick_future is not None:
            self.pick_future.cancel()
            self.pick_future = None
        self.clear_hover()
        self.cancel_bindings()
        self.edit_object = self.edit_handle = None
        if self.edits is not None:
            self.edits.invalidate()
            self.restore_edits = source == 'GAME'
        if source == 'GAME':
            self.edit_lens = self.space.lens
            self.follow_viewport = viewport_camera(self.space)
        else:
            self.space.lens = self.edit_lens
            self.follow_viewport = None
        self.camera_source = source
        self.follow_stamp=None
        if self.native_capture:
            self.capture.masks_enabled(source == 'BLENDER' and self.depth and (CUSTOM_SELECTION or CUSTOM_HIGHLIGHTS))
        self.started = False
        self.last_text = None
        self.message = 'Following game camera' if source == 'GAME' else 'Blender controls the camera'
        self.area.tag_redraw()

    def ensure_native_capture(self):
        if not self.native_capture:
            # Older Blender still needs the native camera constants to follow
            # gameplay, even though it cannot use the captured viewport depth.
            capture = game_view_depth.DepthCapture(self.session)
            try:
                self.capture.close()
            except Exception:
                capture.close()
                raise
            self.capture = capture
            self.native_capture = True
            self.frame = None
            self.frame_size = capture.size
            self.expected_size = None
            self.started_at = self.last_frame = time.monotonic()

    def set_hidden(self, hidden):
        from ..game.game_view_window import Visibility
        hidden=bool(hidden or live_session(self.session))
        if hidden:self.ensure_native_capture()
        if self.window_visibility is None or self.window_visibility.closed:
            self.window_visibility=getattr(self.session.process,'_game_view_visibility',None)
            if self.window_visibility is None and hidden:
                self.window_visibility=Visibility(self.session.process)
        if self.window_visibility is not None:self.window_visibility.set_hidden(hidden)

    def cancel_player_camera(self):
        future = getattr(self, 'player_camera_future', None)
        if future is not None: future.cancel()
        self.player_camera_future = None

    def follow_frame(self, context):
        if self.frame is None: return
        from .. import utils
        props=utils.get_scene_props()
        anchor=camera_sync.current_cinematic_anchor(context)
        anchor_pose=tuple(v for row in anchor.matrix_world for v in row) if anchor is not None else None
        rect = display_rect(self.area, self.region, context.window_manager)
        stamp=(tuple(self.frame[6]),self.region.width,self.region.height,rect,
               getattr(props,'scale','blender'),getattr(props,'forward_direction','y-'),anchor_pose)
        rv=self.space.region_3d
        viewport=(rv.view_perspective,tuple(rv.view_rotation),tuple(rv.view_location),rv.view_distance,self.space.lens)
        if getattr(self,'follow_stamp',None)==(stamp,viewport):return
        game_projection, camera, _ = game_view_geometry.matrices(self.frame[6])
        world = camera_sync.apply_cinematic_anchor_offset(context, utils.blender_transform_matrix(Matrix(camera)))
        rotation = world.to_3x3().normalized()
        rv = self.space.region_3d
        # Following gameplay moves the viewport, never the scene camera.
        rv.view_perspective = 'PERSP'
        rv.view_rotation = rotation.to_quaternion()
        # RegionView3D stores an orbit centre, not the eye position. Preserve
        # its distance so switching back to Blender leaves navigation usable.
        rv.view_location = world.translation - rotation.col[2] * rv.view_distance
        rv.update()
        sx, sy = follow_scale((self.region.width, self.region.height), rect)
        fitted = game_projection.copy()
        fitted[0, :3] *= max(sx, 1e-6)
        fitted[1, :3] *= max(sy, 1e-6)
        scale = game_view_geometry.fit_projection(fitted, (self.region.width, self.region.height))
        self.space.lens *= scale / abs(rv.window_matrix[0][0])
        rv.update()
        self.follow_stamp=stamp,(rv.view_perspective,tuple(rv.view_rotation),tuple(rv.view_location),rv.view_distance,self.space.lens)

    def resize(self, size):
        if self.still_capture is not None:
            raise ValueError('Wait for the game render to finish')
        if sapien_session(self.session):
            raise ValueError('Sapien capture follows its game window size; viewport capture scaling remains automatic')
        if self.window_size is None:
            self.window_size = game_view_capture.WindowSize(self.capture.hwnd, self.session.pid)
        if size is None:
            self.window_size.restore()
            actual = self.window_size.size()
        else:
            actual = self.window_size.resize(*size)
        self.expected_size = self.frame_size = actual
        self.frame = None
        self.last_text = None
        self.started_at = self.last_frame = time.monotonic()

    def read_scenario_stamp(self):
        if self.session.protocol.game != 'reach':
            return None
        try:
            root = Path(self.session.project_path, 'tags').resolve()
            name = self.map[0].replace('\\', '/').removesuffix('.scenario')
            path = (root / (name + '.scenario')).resolve()
            if path.is_relative_to(root):
                stat = path.stat()
                return path, stat.st_mtime_ns, stat.st_size
        except OSError:
            pass
        return None

    def update_node_pose_preview(self, context):
        from .scenario.node_poses import EDITING
        arm = context.object if context.mode == 'POSE' else None
        editing_nodes = arm is not None and arm.get(EDITING) is not None
        local_preview = editing_nodes
        if context.mode == 'PAINT_TEXTURE':
            from .scenario.terrain_painter import SURFACE
            painting = context.scene.get(SURFACE)
            local_preview = painting is not None and context.object == painting.get('object')
        if local_preview and self.node_pose_overlays is None and self.space.shading.type == 'RENDERED':
            self.node_pose_overlays = self.space.overlay.show_overlays
            self.space.overlay.show_overlays = True
            self.space.shading.type = 'SOLID'
            self.area.tag_redraw()
        elif not local_preview and self.restore_node_pose_preview():
            # Axis views and orthographic cameras are useful for posing. Resume
            # the game capture in perspective if the artist used one of them.
            try:
                validate_view(context)
            except ValueError:
                self.space.region_3d.view_perspective = 'PERSP'

    def restore_node_pose_preview(self):
        if self.node_pose_overlays is None:
            return False
        self.space.overlay.show_overlays = self.node_pose_overlays
        self.node_pose_overlays = None
        if self.space.shading.type == 'SOLID':
            self.space.shading.type = 'RENDERED'
        self.area.tag_redraw()
        return True

    def check(self, context):
        from . import haloscript
        shading = 'SOLID' if self.node_pose_overlays is not None else 'RENDERED'
        if (self.window.scene != self.scene or self.area.type != 'VIEW_3D'
                or self.space != self.area.spaces.active
                or self.scene.render.engine != ENGINE or self.space.shading.type != shading):
            raise ValueError('Live Game View stopped: the scene, editor or view mode changed')
        if self.node_pose_overlays is None:
            validate_view(context)
        if haloscript._selected(context) is not self.session:
            raise ValueError('Live Game View stopped: the selected tool changed')
        token = self.reconnect.poll(self.session)
        if token is None or token != (self.map, self.connections) or self.suspended:
            if not self.suspended:
                if self.still_capture is not None:
                    self.still_capture.close()
                self.suspended = True
                from . import game_view_play
                if game_view_play.active(self):game_view_play.stop(restore_camera=False)
                self.cancel_player_camera()
                if self.pending is not None: self.pending.cancel()
                self.pending = None
                self.cancel_bindings()
                self.clear_hover()
                if self.pick_future is not None: self.pick_future.cancel()
                self.pick_future = None
                if self.picker is not None: self.picker.close()
                if self.resolver is not None: self.resolver.close()
                if self.edits is not None: self.edits.suspend()
                self.frame = None
                self.edit_object = self.edit_handle = None
                self.restore_edits = False
            if self.loading_screen is None or not self.capture.loading:self.begin_loading()
            self.message = self.reconnect.waiting or 'Waiting to reconnect'
            if token is None: return False
            if self.edits is not None and self.editing_scenario(token[0]):
                from ..game import game_view_picking, object_transform
                try:
                    if self.stream is not None: self.stream.close()
                    self.stream = object_transform.Sync(self.session, live=True)
                    self.edits.stream = self.stream
                    self.picker = game_view_picking.Picker(self.session)
                    self.resolver = game_view_picking.Picker(self.session)
                except (OSError, ValueError, RuntimeError) as exc:
                    self.reconnect.pause(str(exc))
                    self.message = str(exc)
                    for binding in self.edits.bindings.values(): binding.error = str(exc)
                    return False
                # Recheck after construction; loading can race a UI tick.
                if (self.stream.context, self.stream.connections) != token: return False
            previous_map = self.map
            if getattr(self, 'sapien_sync', None) is not None and token != (self.map, self.connections):
                from ..game.sapien_edit_status import ReloadRequired
                changed = 'connection' if token[1] != self.connections else 'loaded scenario'
                self.sapien_sync.fail(ReloadRequired(f'The Sapien {changed} changed. Reload Sapien to resume editing.'))
            self.map, self.connections = token
            if self.map != previous_map:
                self.scenario_stamp = self.read_scenario_stamp()
            self.reconnect.accept(token)
            self.capture.loading_mode(False)
            self.suspended = False
            self.started = False
            self.last_text = None
            self.binding_attempted.clear()
            self.started_at = self.last_frame = time.monotonic()
            if gameplay_preview(self.session):
                self.message = 'Level changed' if self.map != previous_map else 'Reconnected'
            elif self.sapien_sync is not None:
                self.message = 'Reload Sapien to resume editing' if self.sapien_sync.failed else 'Reconnected'
            else:
                self.message = ('Reconnected; restoring object links' if self.editing_scenario()
                                else 'Level changed; object links are waiting for their original scenario')
        return True

    def editing_scenario(self, map_context=None):
        from ..game.object_transform import key
        source = self.map if map_context is None else map_context
        return key(source[0]).removesuffix('.scenario') == self.reconnect.scenario

    def begin_loading(self):
        self.ensure_native_capture()
        self.capture.loading_mode(True)
        if self.loading_screen is None:
            self.loading_screen = LoadingScreen(self.area, self.region)
            self.loading_started = time.monotonic()
        self.drawn = False
        self.area.tag_redraw()

    def loading_tick(self):
        if self.loading_screen.error:raise RuntimeError(self.loading_screen.error)
        if time.monotonic()-self.loading_started > 180:
            self.loading_screen.error = 'TagTest did not finish loading; restart Live View'
            raise RuntimeError(self.loading_screen.error)
        frame = self.capture.read()
        if frame is not None and frame[5] == 0:self.loading_screen.update(frame)

    def finish_loading(self):
        if self.loading_screen is not None:
            self.loading_screen.close()
            self.loading_screen = None
            self.loading_started = None

    def tick(self, context):
        # Fly/Walk own the viewport while their modal operator is running,
        # regardless of which shortcut/menu started navigation. Do this before
        # following a frame, including while the connection is recovering.
        if self.camera_source == 'GAME' and any(
                operator.bl_idname in {'VIEW3D_OT_fly', 'VIEW3D_OT_walk', 'VIEW3D_OT_navigate'}
                for operator in self.window.modal_operators):
            self.set_camera_source('BLENDER')
        from . import game_view_play
        if getattr(self,'controller_window_active',True):game_view_play.poll_controller(context,self)
        else:game_view_play.reset_controller()
        if self.undoing:
            self.performance().pause()
            return
        if self.sapien_sync is not None and (context.mode in {'POSE', 'PAINT_TEXTURE'} or self.node_pose_overlays is not None):
            self.update_node_pose_preview(context)
        if getattr(self,'window_visibility',None) is not None:self.window_visibility.check()
        if not self.check(context):
            self.performance().pause()
            self.loading_tick()
            return
        if self.still_capture is not None:
            return
        pose_preview = self.node_pose_overlays is not None
        if self.loading_screen is not None:
            if self.loading_screen.error:raise RuntimeError(self.loading_screen.error)
            # Keep the loading pixels over the viewport until a new world
            # frame has actually been drawn, avoiding a flash of the old map.
            if self.frame is not None and self.drawn:self.finish_loading()
        future = getattr(self, 'player_camera_future', None)
        if future is not None:
            if not future.done(): return
            self.player_camera_future = None
            future.result()
            self.message = 'Following player camera'
        began=time.perf_counter()
        if getattr(self, 'auto_capture', False) and self.native_capture:
            self.capture.fit_viewport(display_size(self.area, self.region, context.window_manager), began)
        frame = self.capture.read()
        self.performance().record('capture',time.perf_counter()-began)
        if getattr(self.capture, 'shared_error', ''):
            self.message = 'GPU sharing unavailable; using standard transfer: ' + self.capture.shared_error
        now = time.monotonic()
        if frame is not None and self.expected_size is not None:
            if game_view_geometry.source_size(frame) != self.expected_size: frame = None
            else: self.expected_size = None
        if frame is not None: self.frame_size = game_view_geometry.source_size(frame)
        if frame is not None and self.native_capture:
            try: game_view_geometry.matrices(frame[6])
            except ValueError:
                frame = None
        if frame is not None:
            self.frame = frame
            self.serial += 1
            self.performance().received(self.serial)
            self.last_frame = now
            pause = getattr(self, 'frame_pause', None)
            if pause is not None and pause[0].done():
                # Drain a few frames after the command completes: a queued
                # pre-load frame must not cancel the streaming allowance.
                self.frame_pause = None if pause[2] <= 1 else (*pause[:2], pause[2]-1)
            if not pose_preview:
                self.area.tag_redraw()
        if now-self.fps_time >= 1:
            self.fps = (self.presented-self.last_presented)/(now-self.fps_time)
            self.last_presented, self.fps_time = self.presented, now
        if self.frame is None:
            if self.loading_screen is not None:
                if now-self.loading_started > 180:
                    self.loading_screen.error = 'TagTest did not provide a game frame after loading'
                    raise RuntimeError(self.loading_screen.error)
                return
            if now - self.started_at > 10:
                raise RuntimeError('No game frames received; check TagTest or restart Game View')
            if self.frame_size is None: return
        self.check_frame_timeout(now)
        if pose_preview:
            if self.depth: self.edit_tick(context)
            return
        if self.camera_source == 'GAME':
            if self.depth: self.edit_tick(context)
            return
        if self.pending is not None:
            if not self.pending.done(): return
            self.pending.result()
            self.pending = None
            self.started = True
        text = self.camera_text(context)
        if text != self.last_text:
            # Startup must finish before native stream packets can overtake it.
            self.pending = (remote_camera.write_continuous if self.started else remote_camera.write)(self.session, text)
            self.last_text = text
        if self.depth:
            self.edit_tick(context)
            if CUSTOM_HIGHLIGHTS: self.hover_tick(context)

    def camera_text(self, context, frame_size=None):
        """Read Blender's last drawn viewport matrices for streaming or placement."""
        rv = self.space.region_3d
        hfov, _ = projection(abs(rv.window_matrix[0][0]),
                             (self.region.width, self.region.height), frame_size or self.frame_size,
                             (rv.window_matrix[0][2], rv.window_matrix[1][2]))
        matrix = camera_sync.remove_cinematic_anchor_offset(context, rv.view_matrix.inverted_safe())
        return camera_sync.state_to_text(camera_sync.state_from_blender_matrix(matrix, hfov))

    def allow_capture_catchup(self, now):
        # A tag save/undo can block Blender's timer while the game keeps
        # rendering. Give the asynchronous capture one poll cycle to catch up.
        previous = getattr(self, 'last_capture_poll', now)
        self.last_capture_poll = now
        if self.frame is not None and now-previous > 2:
            self.capture_catchup_until = min(now+2, self.last_frame+122.)

    def check_frame_timeout(self, now):
        if self.frame is None or now - self.last_frame <= 2: return
        if now < min(getattr(self, 'capture_catchup_until', 0.), self.last_frame+122.): return
        pause = getattr(self, 'frame_pause', None)
        if pause is not None:
            future, deadline, _ = pause
            failed = future.done() and (future.cancelled() or future.exception() is not None)
            if not failed and now < deadline: return
            self.frame_pause = None
        authoring = getattr(self, 'sapien_sync', None)
        if (authoring is not None and not authoring.closed and not authoring.failed
                and now < min(authoring.frame_wait_until, self.last_frame + 122.)):
            return
        raise RuntimeError('The game stopped producing frames; restart Live View')

    def edit_tick(self, context):
        if self.edits is None and self.sapien_sync is None:
            return
        from . import game_view_play
        if not self.restore_edits and game_view_play.active(self):
            now = time.monotonic()
            if now < getattr(self, 'next_play_sync', 0):
                return
            self.next_play_sync = now + .05
        else:
            self.next_play_sync = 0
        began=time.perf_counter()
        try:self._edit_tick(context)
        finally:self.performance().record('sync',time.perf_counter()-began)

    def performance(self):
        if not hasattr(self,'_performance'):self._performance=Monitor()
        return self._performance

    def _edit_tick(self, context):
        if getattr(self, 'sapien_sync', None) is not None:
            self.sapien_sync.tick(context)
            return
        if self.edits is None or not self.editing_scenario(): return
        from . import haloscript_transform
        from ..game.game_view_editing import target_key
        cache=self.scene_samples()
        graph=context.evaluated_depsgraph_get()
        objects={ob.session_uid:ob for ob in context.view_layer.objects if ob is not None}
        cache.retain(objects)
        props=haloscript_transform.utils.get_scene_props()
        coordinates=props.scale,props.forward_direction
        if self.pick_future is not None and self.pick_future.done():
            future, self.pick_future = self.pick_future, None
            try:
                result = future.result()
                if (self.pick_camera != self.last_text or context.mode != 'OBJECT'
                        or self.pick_stamp is not None and self.pick_stamp != selection_stamp(context)
                        or haloscript_transform.transforming(context)):
                    raise ValueError('The view changed; click the object again')
                self.selection_result = result
                # A real undoable operator establishes the adopted game pose
                # as the baseline for the next Blender transform.
                bpy.ops.nwo.game_view_select('EXEC_DEFAULT', True)
            except Exception as exc:
                self.message = str(exc)
        self.edit_object = self.edit_handle = None
        self.edits.pinned.clear()
        selected = set()
        selected_now={ob.session_uid for ob in context.selected_objects}
        previous_selected=getattr(self.edits,'selected',set())
        keys=tuple(self.edits.bindings)
        from ..game.object_transform import same_pose
        counts=None
        def sample_binding(uid,binding):
            nonlocal counts
            ob = objects.get(uid)
            binding.desired = None
            binding.blocked = ''
            if ob is None or not eligible(ob):
                binding.blocked = 'The Blender marker was removed or its object tag changed'
                return
            try:
                if cache.candidate(ob,self.session.protocol.game).definition!=binding.definition:
                    raise ValueError('The Blender marker object tag changed')
                transform = cache.sample(context,ob,self.session.protocol.game,binding.handle,graph,coordinates)
                if target_key(transform) != binding.identity:
                    binding.blocked = 'The Blender marker identity changed; restore it or restart sync'
                    return
                if binding.recovering:
                    if counts is None:counts=haloscript_transform.identity_counts(context)
                    if counts.get(target_key(transform)[:-1]) != 1:
                        binding.blocked = 'More than one Blender marker has this scenario identity'
                        return
                binding.name = ob.name
                binding.desired = transform
                if binding.applied is not transform and same_pose(transform,binding.applied):binding.applied=transform
            except ValueError as exc:
                binding.blocked = str(exc)
                return
            if ob.select_get(): selected.add(uid)
            if ob.select_get() and not binding.error and not binding.released and self.camera_source == 'BLENDER':
                if context.view_layer.objects.active == ob:
                    self.edit_object, self.edit_handle = ob, binding.handle
                if not self.restore_edits: self.edits.pinned.add(uid)
        urgent=set()
        for uid,binding in self.edits.bindings.items():
            if (uid in selected_now or uid in previous_selected or uid not in objects or self.restore_edits
                    or not binding.recovering and not binding.error
                    and (binding.desired is not None or binding.applied is None)
                    and not same_pose(binding.desired,binding.applied)):
                urgent.add(uid);sample_binding(uid,binding)
        props = getattr(getattr(context.window_manager, 'nwo_haloscript', None), 'transform', None)
        editing = haloscript_transform.transforming(context)
        self.edits.tick(selected=selected, wake_physics=bool(getattr(props, 'wake_physics', False)),
                        editing=editing, readback=not self.restore_edits and not self.edits.readbacks,
                        write_enabled=self.camera_source == 'BLENDER' or self.restore_edits)
        # Rotate which queue gets the first opportunity, preventing starvation
        # when a large scene consumes the entire soft budget in one phase.
        began_background=time.perf_counter()
        budget=WorkBudget()
        sampled=0
        def validate_idle():
            nonlocal sampled
            # Give the periodic safety sweep a turn even in animated scenes.
            now = time.monotonic()
            if keys and now >= cache.next_sweep:
                offset = getattr(self, 'sample_offset', 0) % len(keys)
                visited = 0
                while visited < len(keys) and sampled < 128:
                    uid = keys[(offset + visited) % len(keys)]
                    if uid not in urgent:
                        if not budget.take():
                            break
                        cache.changed.pop(uid, None)
                        sample_binding(uid, self.edits.bindings[uid])
                        sampled += 1
                    visited += 1
                self.sample_offset = (offset + visited) % len(keys)
                if visited:
                    cache.next_sweep = now + IDLE_VALIDATION_INTERVAL
            for uid in tuple(cache.changed):
                binding = self.edits.bindings.get(uid)
                if binding is None or uid in urgent:
                    cache.changed.pop(uid, None)
                    continue
                if sampled >= 128 or not budget.take():
                    break
                cache.changed.pop(uid, None)
                sample_binding(uid, binding)
                sampled += 1
        if not self.restore_edits:
            phases=(validate_idle,lambda:self.selection_tick(context,budget=budget,objects=objects),
                    lambda:self.apply_readbacks(context,budget=budget))
            turn=getattr(self,'background_turn',0)%len(phases)
            for phase in (*phases[turn:],*phases[:turn]):phase()
            self.background_turn=turn+1
        monitor=self.performance()
        monitor.record('background_sync',time.perf_counter()-began_background)
        monitor.deferred['validation']=max(0,len(keys)-len(urgent)-sampled)
        monitor.deferred['readbacks']=len(self.edits.readbacks)
        if self.restore_edits and self.edits.settled:
            self.restore_edits = False
            error = next((binding.error for binding in self.edits.bindings.values() if binding.error), '')
            self.message = error or ('Following game camera' if self.camera_source == 'GAME' else 'Transforms restored')
        problems = [b for b in self.edits.bindings.values() if b.state != 'Linked']
        if problems:
            self.message = f'{problems[0].name}: {problems[0].state}'
            self.sync_reported = True
        elif getattr(self, 'sync_reported', False) or self.message == 'Reconnected; restoring object links':
            count = len(self.edits.bindings)
            self.message = f'{count} object link{"s" if count != 1 else ""} restored'
            self.sync_reported = False

    def apply_readbacks(self, context, *, budget=None):
        from . import haloscript_transform, haloscript_dropped
        from ..game import object_transform
        from ..coordinate_system import CoordinateSystem
        replies, self.edits.readbacks = self.edits.readbacks, []
        if not replies or self.undoing or self.restore_edits or haloscript_transform.transforming(context): return
        convention = CoordinateSystem.from_scene(haloscript_transform.utils.get_scene_props())
        graph=context.evaluated_depsgraph_get()
        objects={ob.session_uid:ob for ob in context.view_layer.objects if ob is not None}
        accepted=[]
        # Keep a parent and its descendants together: applying half a family
        # changes the unsampled children's world matrices and loses baselines.
        families={}
        for reply in replies:
            ob=objects.get(reply[0].uid)
            if ob is None:continue
            root=ob
            while root.parent is not None:root=root.parent
            families.setdefault(root.session_uid,[]).append(reply)
        selected={ob.session_uid for ob in context.selected_objects}
        count=0
        for rows in families.values():
            priority=any(row[0].uid in selected for row in rows)
            if budget is not None and not priority and (count>=8 or not budget.take()):
                self.edits.readbacks.extend(rows)
                continue
            count+=len(rows)
            for binding,sampled,pose in rows:
                ob=objects[binding.uid]
                if (self.edits.bindings.get(binding.uid) is not binding or binding.blocked
                        or binding.recovering or binding.error):continue
                try:
                    current=replace(haloscript_transform.sample(context,ob=ob,selected_only=False,
                        matrix=ob.evaluated_get(graph).matrix_world.copy(),game=self.session.protocol.game),expected_handle=binding.handle)
                    if not object_transform.same_pose(current,sampled):continue
                    accepted.append((binding,ob,haloscript_dropped.pose_matrix(pose,convention)))
                except (ValueError,ReferenceError) as exc:binding.error=str(exc)
        # Apply parents before children and evaluate once per hierarchy level,
        # rather than rebuilding the graph after each independent marker.
        levels={}
        for binding,ob,matrix in accepted:
            depth=0;parent=ob.parent
            while parent is not None:depth+=1;parent=parent.parent
            levels.setdefault(depth,[]).append((binding,ob,matrix))
        for rows in (levels[k] for k in sorted(levels)):
            changed=False
            for binding,ob,matrix in rows:
                if not same_matrix(ob.matrix_world,matrix):ob.matrix_world=matrix;changed=True
            if changed:context.view_layer.update()
        if accepted:
            graph=context.evaluated_depsgraph_get()
            coordinates=convention.scale,convention.forward
            for binding,ob,_ in accepted:
                try:
                    binding.desired = binding.applied = self.scene_samples().sample(
                        context,ob,self.session.protocol.game,binding.handle,graph,coordinates)
                    binding.holding=False
                except (ValueError,ReferenceError) as exc:binding.error=str(exc)

    def scene_samples(self):
        from .game_view_scene_cache import SceneCache
        if not hasattr(self,'_scene_samples'):self._scene_samples=SceneCache()
        return self._scene_samples

    def select_result(self, context):
        from . import haloscript_transform
        from ..game.game_view_editing import target_key
        result = self.selection_result
        ob = None
        if result is not None:
            name, definition, handle, frame = result
            ob = context.view_layer.objects.get(name)
            if ob is None or not eligible(ob) or object_tag(ob) != definition:
                raise ValueError('The Blender object changed during picking')
            if self.pick_candidates is not None and candidate(ob, self.session.protocol.game) not in self.pick_candidates:
                raise ValueError('The Blender object identity changed during picking')
        extend = self.pick_extend
        if extend and ob is not None and ob.select_get():
            ob.select_set(False)
            if context.view_layer.objects.active == ob:
                context.view_layer.objects.active = next(iter(context.selected_objects), None)
            self.message = f'Deselected {ob.name}'
            return
        if ob is not None:
            if any(b.uid != ob.session_uid and b.handle == handle for b in self.edits.bindings.values()):
                raise ValueError('This game object is already linked to another Blender marker')
            binding = self.edits.bindings.get(ob.session_uid)
            current = haloscript_transform.sample(context, ob=ob, selected_only=False)
            if (binding is None or binding.error or binding.handle != handle
                    or binding.identity != target_key(current)):
                ob.matrix_world = frame_matrix(frame)
                context.view_layer.update()
                transform = replace(haloscript_transform.sample(context, ob=ob, selected_only=False), expected_handle=handle)
                self.edits.bind(ob.session_uid, transform, handle)
        if not extend:
            for selected in context.selected_objects: selected.select_set(False)
        if ob is not None:
            ob.select_set(True)
            context.view_layer.objects.active = ob
        elif not extend:
            context.view_layer.objects.active = None
        self.edit_object = ob
        self.edit_handle = result[2] if result else None
        self.message = f'Selected {ob.name}' if ob else 'No editable object at this point'

    def cancel_bindings(self):
        if self.resolver is not None: self.resolver.cancel()
        if self.binding_future is not None: self.binding_future.cancel()
        self.binding_future = None
        self.binding_seen = None

    def selection_tick(self, context, *, budget=None, objects=None):
        from . import haloscript_transform,game_view_scene
        if self.frame is None: return
        reuse=(self.binding_future is not None and self.binding_seen is not None
               and self.binding_seen[0]==selection_stamp(context))
        if reuse and not self.binding_future.done():
            return
        selected = []
        known = {b.uid for b in self.edits.bindings.values() if b.recovering or not b.released and not b.error}
        available=objects if objects is not None else {ob.session_uid:ob for ob in context.view_layer.objects if ob is not None}
        objects=({ob.session_uid:ob for ob in context.selected_objects} if self.camera_source=='BLENDER' else {})
        keys=tuple(available)
        offset=getattr(self,'discovery_offset',0)%max(1,len(keys));visited=0;discovered=0
        if not reuse and getattr(self,'sync_scene_objects',True):
            while visited<len(keys):
                uid=keys[(offset+visited)%len(keys)]
                if uid not in known and uid not in objects:
                    if budget is not None and (discovered>=16 or not budget.take()):break
                    ob=available[uid]
                    if game_view_scene.auto_link(ob,self.session.protocol.game,self.map[0]):
                        objects[uid]=ob;discovered+=1
                visited+=1
        self.discovery_offset=(offset+visited)%max(1,len(keys))
        for ob in (() if reuse else objects.values()):
            if ob.session_uid in known:continue
            if not eligible(ob): continue
            try: selected.append(self.scene_samples().candidate(ob, self.session.protocol.game))
            except ValueError as exc: self.message = str(exc)
        if reuse:selected=list(self.binding_seen[1])
        selected_now={ob.session_uid for ob in context.selected_objects}
        selected.sort(key=lambda c:(c.uid not in selected_now,c.uid))
        stamp = selection_stamp(context), tuple(selected)
        if stamp != self.binding_seen:
            self.cancel_bindings()
            self.binding_seen = stamp
            self.binding_attempted.clear()
        if self.selection_errors and time.monotonic() >= self.selection_retry_at:
            self.selection_retry_at = time.monotonic() + 1
            self.binding_attempted.clear()
            valid = set(available)
            self.selection_errors = {uid: row for uid, row in self.selection_errors.items() if uid in valid}
        if context.mode != 'OBJECT' or haloscript_transform.transforming(context) or self.pick_future is not None: return
        if self.binding_future is not None:
            if not self.binding_future.done(): return
            future, self.binding_future = self.binding_future, None
            try: results = future.result()
            except Exception as exc:
                self.message = str(exc)
                return
            self.binding_results = []
            adopt = False
            for item, result, error in results:
                ob = context.view_layer.objects.get(item.name)
                if (ob is None or not (ob.select_get() or game_view_scene.auto_link(ob,self.session.protocol.game,self.map[0]))
                        or candidate(ob, self.session.protocol.game) != item): continue
                if error:
                    self.message = error
                    current = replace(haloscript_transform.sample(context, ob=ob, selected_only=False), expected_handle=0)
                    binding = self.edits.bind(item.uid, current, 0)
                    position, rotation, scale = haloscript_transform.matrix_transform(self.binding_matrices[item])
                    binding.applied = replace(current, position=position, rotation=rotation, scale=scale)
                    binding.error = error
                    binding.recovering = True
                    binding.retry_at = time.monotonic() + 1
                    continue
                self.selection_errors.pop(item.uid, None)
                initial = self.binding_matrices[item]
                self.binding_results.append((item, result, initial))
                adopt |= (ob.select_get() and not game_view_scene.preserve_pose(ob)
                          and same_matrix(ob.matrix_world, initial) and not same_matrix(ob.matrix_world, frame_matrix(result[3])))
            # Adopt a fresh game pose as an undoable baseline. If Blender has
            # already edited the marker, preserve that edit and its undo step.
            if adopt: bpy.ops.nwo.game_view_bind('EXEC_DEFAULT', True)
            else: self.bind_selection(context)
            known={b.uid for b in self.edits.bindings.values() if b.recovering or not b.released and not b.error}
        wanted = [c for c in selected if c.uid not in known and c not in self.binding_attempted]
        if not wanted: return
        # Hidden duplicates still claim an identity and must block automatic
        # links just as they block reconnects and authored-ID recovery.
        counts = haloscript_transform.identity_counts(context)
        batch = []
        for item in wanted[:16]:
            self.binding_attempted.add(item)
            if counts.get(item.address) != 1:
                self.message = f'{item.name}: more than one Blender marker has this scenario identity'
                self.selection_errors[item.uid] = (item.name, 'Sync blocked', self.message)
                continue
            batch.append(item)
        if batch:
            self.binding_matrices = {c: context.view_layer.objects[c.name].matrix_world.copy() for c in batch}
            self.binding_future = self.resolver.resolve(batch)

    def bind_selection(self, context):
        from . import haloscript_transform,game_view_scene
        for item, result, initial in self.binding_results:
            ob = context.view_layer.objects.get(item.name)
            if (ob is None or not (ob.select_get() or game_view_scene.auto_link(ob,self.session.protocol.game,self.map[0]))
                    or candidate(ob, self.session.protocol.game) != item): continue
            handle = result[2]
            if any(b.uid != item.uid and b.handle == handle for b in self.edits.bindings.values()):
                self.message = f'{item.name}: this game object is linked to another Blender marker'
                continue
            edited = not same_matrix(ob.matrix_world, initial) or game_view_scene.preserve_pose(ob)
            if not edited: ob.matrix_world = frame_matrix(result[3])
            context.view_layer.update()
            try:
                transform = replace(haloscript_transform.sample(context, ob=ob, selected_only=False), expected_handle=handle)
            except ValueError as exc:
                self.message = str(exc)
                continue
            binding = self.edits.bind(item.uid, transform, handle)
            if edited: binding.applied = None
            if 'game_view_preserve_pose' in ob.nwo:ob.nwo['game_view_preserve_pose']=False
            self.message = f'Linked {ob.name}'
        self.binding_results = []

    def clear_hover(self):
        if self.hover_future is not None: self.hover_future.cancel()
        self.hover_future = self.hover_request = self.hover_result = None

    def pointer(self, position):
        if position != self.hover_position:
            self.clear_hover()
            self.hover_position = position
            self.area.tag_redraw()

    def picking_ray(self, context, position):
        if not contains(display_rect(self.area, self.region, context.window_manager), position):
            raise ValueError('Click inside the Live View display')
        if camera_sync.current_cinematic_anchor(context) is not None:
            raise ValueError('Use a scenario scene for live object editing')
        if self.frame is None or time.monotonic()-self.last_frame > .5:
            raise ValueError('Wait for a fresh game frame before picking')
        engine_projection, camera, _ = game_view_geometry.matrices(self.frame[6])
        desired = camera_sync.state_from_blender_matrix(context.region_data.view_matrix.inverted_safe(), 1.0)
        if (not np.allclose(camera[:3,3], desired.location, atol=.002, rtol=0)
                or not np.allclose(-camera[:3,2], desired.forward, atol=.002, rtol=0)):
            raise ValueError('Wait for the game camera to catch up before picking')
        u0,v0,u1,v1 = game_view_geometry.crop(engine_projection, context.region_data.window_matrix)
        uv = (u0+(u1-u0)*position[0]/context.region.width,
              v1-(v1-v0)*position[1]/context.region.height)
        self.pick_uv = uv
        return game_view_geometry.ray(self.frame[6], uv)

    def pick_at(self, context, position, entries):
        origin, direction = self.picking_ray(context, position)
        if self.frame is not None and len(self.frame) > 8:
            return self.picker.pick_handle(game_view_geometry.object_at(self.frame, self.pick_uv), entries)
        return self.picker.pick(origin, direction, entries)

    def hover_tick(self, context):
        from . import haloscript_transform
        if (self.hover_position is None or self.pick_future is not None or context.mode != 'OBJECT'
                or haloscript_transform.transforming(context)):
            self.clear_hover()
            return
        request = self.hover_position, self.last_text
        if self.hover_request != request: self.hover_result = None
        if self.hover_future is not None:
            if not self.hover_future.done(): return
            try:
                result = self.hover_future.result()
                if self.hover_request == request: self.hover_result = result
            except Exception:
                self.hover_result = None  # Walls/unmatched objects are ordinary hover misses.
            self.hover_future = None
            self.area.tag_redraw()
        if time.monotonic() < self.next_hover: return
        self.next_hover = time.monotonic()+.12
        try:
            entries = candidates(context)
            self.hover_request = request
            self.hover_future = self.pick_at(context, self.hover_position, entries)
        except ValueError:
            self.hover_result = None

    def close(self):
        if self.still_capture is not None:
            try: self.still_capture.close()
            except OSError as exc: self.message = str(exc)
        if getattr(self, 'sapien_sync', None) is not None: self.sapien_sync.close()
        from . import game_view_play
        if game_view_play.active(self):game_view_play.stop(restore_camera=False)
        try:game_view_play.game_input.manage_view(self.session,False)
        except (OSError,ValueError,RuntimeError):pass
        self.cancel_player_camera()
        if getattr(self,'surface_future',None) is not None: self.surface_future.cancel()
        if self.pending is not None: self.pending.cancel()
        if self.picker is not None: self.picker.close()
        if self.resolver is not None: self.resolver.close()
        if self.stream is not None: self.stream.close()
        try:
            try:self.finish_loading()
            finally:self.capture.close()
        finally:
            try:
                if self.window_size is not None: self.window_size.restore()
            finally:
                try:
                    if getattr(self,'window_visibility',None) is not None and not live_session(self.session):
                        self.window_visibility.close()
                finally:self.restore_view()

    def move_to_workspace(self, area, *, keep_view=False):
        """Move the presentation without recreating capture or object bindings."""
        from . import game_view_play
        if game_view_play.active(self):
            game_view_play.stop(restore_camera=False)
        region = next(r for r in area.regions if r.type == 'WINDOW')
        space = area.spaces.active
        following = self.camera_source == 'GAME'
        destination_camera = viewport_camera(space) if following else None
        if not following and not keep_view:
            restore_viewport_camera(space, viewport_camera(self.space))
            if space.region_3d.view_perspective == 'CAMERA':
                space.use_local_camera, space.camera = self.space.use_local_camera, self.space.camera
        loading_started = self.loading_started
        self.finish_loading()
        self.clear_hover()
        if self.pick_future is not None:
            self.pick_future.cancel()
            self.pick_future = None
        self.restore_viewport()
        self.workspace = self.window.workspace
        self.area, self.region, self.space = area, region, space
        self.workspace_areas[self.workspace] = area
        self.previous_shading = space.shading.type
        self.edit_lens = space.lens
        self.follow_viewport = destination_camera
        if following:
            # The next draw uses the ongoing game camera. Keep the inactive
            # editor's framing out of the followed projection.
            space.region_3d.view_perspective = 'PERSP'
        space.shading.type = 'RENDERED'
        self.follow_stamp = None
        self.drawn = False
        if loading_started is not None:
            self.loading_screen = LoadingScreen(area, region)
            self.loading_started = loading_started
        area.tag_redraw()

    def restore_viewport(self):
        self.restore_node_pose_preview()
        if self.camera_source == 'GAME' and self.follow_viewport is not None:
            restore_viewport_camera(self.space, self.follow_viewport)
        if self.space.shading.type == 'RENDERED':
            self.space.shading.type = self.previous_shading
        self.area.tag_redraw()

    def restore_view(self):
        try:
            self.display.restore()
            if self.scene.render.engine == ENGINE: self.scene.render.engine = self.previous_engine
            self.restore_viewport()
        except (ReferenceError, RuntimeError): pass


def expect_frame_pause(session, future, *, timeout=60.):
    """Keep the last frame through a temporary capture interruption."""
    if _live is not None and _live.session is session:
        deadline = min(time.monotonic()+min(120., max(0., timeout)), _live.last_frame+122.)
        _live.frame_pause = future, deadline, 3


def stop(message='Live Game View stopped', *, keep_sync=False, close_host=False):
    global _live, _status
    view, _live = _live, None
    _status = message
    if view is not None:
        try:
            from .scenario import decorator_brush, decorator_geometry
            decorator_brush.cancel_stroke(view)
            try:view.close()
            finally:decorator_geometry.visibility(view.scene, False)
        finally:
            if close_host:
                from .game_view_launch import release_host
                notice = release_host(view.session)
                if notice:_status += f' • {notice}'
        if keep_sync and not close_host and not gameplay_preview(view.session) and view.editing_scenario():
            from . import haloscript_transform
            try: haloscript_transform.resume_game_view(view)
            except Exception as exc: _status += f' • Object sync could not resume: {exc}'


def refresh_node_pose_preview(context):
    view = _live
    if (view is not None and view.sapien_sync is not None and context.window == view.window
            and context.scene == view.scene and view.area in tuple(view.window.screen.areas)):
        with context.temp_override(area=view.area, region=view.region):
            view.update_node_pose_preview(context)


def host_is_ended(session, *, check_process=False):
    states = {'exited', 'closed', 'error'}
    if session.info().state in states:
        return True
    if check_process and hasattr(session.process, 'h'):
        # Capture can observe the exit before the connection worker reports it.
        try:
            return not session.process.h or session.process.poll() is not None
        except OSError:
            return session.info().state in states
    return False


def host_ended(view):
    global _status
    from .game_view_launch import remember_sapien

    if _live is not view:
        return
    if sapien_session(view.session) and remember_sapien(view) is not None:
        message = 'Sapien closed. Resume Sapien to continue editing.'
    else:
        message = 'Live Game View stopped: the game connection closed'
    try:
        stop(message, close_host=True)
    except (OSError, ReferenceError, RuntimeError, ValueError) as exc:
        _status += f' • Could not finish closing Live View: {exc}'


def tick():
    global _status
    view = _live
    if view is None: return None
    from .game_view_launch import owns_scene
    if not owns_scene(view.window, view.scene_uid):
        stop('Live Game View stopped: the window or scene changed', close_host=True)
        return None
    if host_is_ended(view.session):
        host_ended(view)
        return None
    view.controller_window_active=bpy.context.window==view.window
    began=time.perf_counter()
    view.allow_capture_catchup(time.monotonic())
    try:
        if view.window.workspace != view.workspace:
            from .scenario import workspaces
            workspace = view.window.workspace
            workspaces.observe_workspace(view.window)
            if workspaces.mode(workspace):
                workspaces.remember_origin(view.window, view.workspace)
                if workspace.get(workspaces.LAYOUT, 0) < workspaces.LAYOUT_VERSION:
                    return 1 / 30  # Wait for the workspace template to finish splitting.
            remembered_area = view.workspace_areas.get(workspace)
            area = remembered_area
            if area not in tuple(view.window.screen.areas) or area.type != 'VIEW_3D':
                area = workspaces.main_view(view.window.screen)
            if area is None:
                view.presentation_paused = True
                view.performance().pause()
                from . import game_view_play
                if game_view_play.active(view):
                    game_view_play.stop(restore_camera=False)
                _status = 'Live View paused in this workspace'
                return .1
            workspaces.prepare_view(bpy.context, view.window, area)
            keep_view = (view.camera_source == 'BLENDER' and area == remembered_area
                         and workspaces.mode(view.workspace) is not None
                         and workspace == workspaces.return_workspace(view.window))
            view.move_to_workspace(area, keep_view=keep_view)
        if view.presentation_paused:
            view.presentation_paused = False
            view.started_at = view.last_frame = time.monotonic()
        if view.area not in tuple(view.window.screen.areas):
            raise ValueError('Live Game View editor closed')
        with bpy.context.temp_override(window=view.window, area=view.area, region=view.region):
            view.tick(bpy.context)
        _status = (f'{GAME_NAMES[view.session.protocol.game]} live view — {view.frame[0]} × {view.frame[1]} • {view.fps:.0f} FPS' if view.frame else 'Waiting for TagTest frames…')
        if view.message: _status += ' • ' + view.message
        if view.hover_result is not None: _status += ' • Hover: ' + view.hover_result[0]
    except Exception as exc:
        # A map reset may begin between the preflight check and an async camera
        # reply. Keep the renderer and its link intents alive through that race.
        if host_is_ended(view.session, check_process=True):
            host_ended(view)
            return None
        fatal = view.loading_screen is not None and bool(view.loading_screen.error)
        if not fatal and (isinstance(exc, (ConnectionError, TimeoutError))
                or view.reconnect.poll(view.session) != (view.map, view.connections)):
            view.reconnect.pause('Waiting to reconnect')
            view.message = 'Waiting to reconnect'
            return 1 / 30
        stop(str(exc), keep_sync=True)
        return None
    finally:
        view.performance().record('tick',time.perf_counter()-began)
    # Poll between engine frames; redraw only when a new frame arrives. A 30 Hz
    # timer plus upload/draw time previously limited even a fast game to ~20 FPS.
    return 1 / 120


@persistent
def close_on_file_change(*_):
    global _status, _save_view
    from .game_view_launch import cancel_pending, clear_recovery, release_hosts
    _save_view = None
    clear_recovery()
    pending_notice = ''
    try:
        try:
            pending_notice = cancel_pending(close_host=True)
        finally:
            stop('Live Game View stopped for file change', close_host=True)
    finally:
        # A viewport can fail to restore while the file is being replaced.
        # Still retire any hosts kept after Save or Stop Live View.
        for notice in (pending_notice, *release_hosts()):
            if notice: _status += f' • {notice}'


@dataclass(frozen=True)
class BlendSaveView:
    filepath: str
    view: View
    camera: tuple
    shading: str
    overlays: bool
    pose_overlays: bool | None


@persistent
def prepare_file_save(filepath):
    global _save_view
    from .game_view_launch import cancel_pending, owns_scene
    _save_view = None
    cancel_pending()
    view = _live
    if view is None:
        return
    if view.sapien_sync is None or not owns_scene(view.window, view.scene_uid):
        stop('Live Game View stopped for file save')
        return
    from . import game_view_play
    from .scenario import decorator_brush
    try:
        if game_view_play.active(view):
            game_view_play.stop(restore_camera=False)
        decorator_brush.cancel_stroke(view)
        view.performance().pause()
        saved = BlendSaveView(filepath, view, viewport_camera(view.space), view.space.shading.type,
                              view.space.overlay.show_overlays, view.node_pose_overlays)
        # The blend stores the user's display settings and authored transforms.
        # Keep the transport and writers available for the post-save viewport.
        with bpy.context.temp_override(window=view.window):
            view.sapien_sync.restore_previews(bpy.context)
        view.restore_view()
        _save_view = saved
    except (OSError, ReferenceError, RuntimeError, ValueError) as exc:
        stop(f'Live Game View stopped during file save. {exc}')


@persistent
def resume_after_file_save(filepath):
    global _save_view
    saved = _save_view
    if saved is None or saved.filepath != filepath:
        return
    _save_view = None
    view = saved.view
    if view is not _live:
        return
    try:
        view.display.apply()
        view.scene.render.engine = ENGINE
        restore_viewport_camera(view.space, saved.camera)
        view.space.overlay.show_overlays = saved.overlays
        view.space.shading.type = saved.shading
        view.node_pose_overlays = saved.pose_overlays
        view.started_at = view.last_frame = time.monotonic()
        view.area.tag_redraw()
    except (ReferenceError, RuntimeError, ValueError) as exc:
        stop(f'Live Game View could not resume after file save. {exc}')


@persistent
def restore_attachment_previews(*_):
    from .scenario.attachments import restore_loaded
    restore_loaded(bpy.context)


@persistent
def note_transform_updates(scene, depsgraph):
    view = _live
    if view is None or getattr(view, 'scene', None) != scene or view.undoing:
        return
    if getattr(view, 'sapien_sync', None) is not None:
        if getattr(getattr(view.sapien_sync, 'attachments', None), 'applying', False): return
        changed = {update.id.original.session_uid for update in depsgraph.updates
                   if update.is_updated_transform and isinstance(update.id, bpy.types.Object)}
        view.sapien_sync.changed_objects.update(changed)
        view.sapien_sync.ai.transforms.update(changed)
        placement_writer = view.sapien_sync.state.get('placements')
        if any(isinstance(u.id, bpy.types.Object) and u.id.original.type == 'EMPTY'
               and u.id.original.nwo.marker_type == '_connected_geometry_marker_type_scenario_object'
               and not u.id.original.nwo.get('runtime_read_only')
               and (not u.is_updated_transform
                    or (placement_writer is not None
                        and u.id.original.nwo.scenario_object_type in placement_writer.held_categories)
                    or u.id.original.parent is not None and u.id.original.parent.type=='EMPTY'
                    and u.id.original.parent.nwo.marker_type=='_connected_geometry_marker_type_scenario_object')
               for u in depsgraph.updates):
            # Root poses use the bounded native pose writer above. Attachment
            # transforms and authored properties still need the placement tree.
            from .game_view_sapien_objects import changed as placements_changed
            placements_changed()
        if any((isinstance(u.id, bpy.types.Object) and u.id.original.nwo_trigger_box.source)
               or (isinstance(u.id, bpy.types.Curve) and u.id.original.session_uid in view.sapien_sync.triggers.curve_ids)
               for u in depsgraph.updates):
            from .game_view_sapien_triggers import changed as triggers_changed
            triggers_changed()
        from .scenario.navigation_edit import ROW
        from .scenario.navigation_outline import PREVIEW as OUTLINE_PREVIEW
        from .scenario.jump_hints import ROW as JUMP_ROW
        from .scenario.players import ROW as PLAYER_ROW, COLLECTION as PLAYER_COLLECTION
        if any((isinstance(u.id, bpy.types.Object) and u.id.original.get(PLAYER_ROW) is not None)
               or (isinstance(u.id, bpy.types.Collection) and u.id.original.get(PLAYER_COLLECTION)) for u in depsgraph.updates):
            from .game_view_sapien_players import changed as players_changed
            players_changed()
        from .scenario.decals import ROW as DECAL_ROW, COLLECTION as DECAL_COLLECTION
        decal_ids = {u.id.original.session_uid for u in depsgraph.updates
                     if isinstance(u.id,bpy.types.Object) and DECAL_ROW in u.id.original}
        decal_collections = any(isinstance(u.id,bpy.types.Collection) and u.id.original.get(DECAL_COLLECTION) for u in depsgraph.updates)
        if decal_ids or decal_collections:
            from .game_view_sapien_decals import changed as decals_changed
            # Blender also dirties an owning collection's bounds for a simple
            # object transform. Keep that from invalidating every pose sample.
            decals_changed(object_ids=decal_ids if decal_ids else None)
        from .scenario.decorators import ROW as DECORATOR_ROW,COLLECTION as DECORATOR_COLLECTION
        decorator_ids={u.id.original.session_uid for u in depsgraph.updates
                       if isinstance(u.id,bpy.types.Object) and DECORATOR_ROW in u.id.original}
        decorator_data={u.id.original.session_uid for u in depsgraph.updates if isinstance(u.id,bpy.types.PointCloud)}
        decorator_collections=any(isinstance(u.id,bpy.types.Collection) and u.id.original.get(DECORATOR_COLLECTION) for u in depsgraph.updates)
        if decorator_data:
            sampler=getattr(view.sapien_sync,'decorators',None)
            if sampler:
                decorator_ids.update(ob.session_uid for ob in sampler.cache.get('controls',{}).values()
                                     if ob.data.session_uid in decorator_data)
        if decorator_ids or decorator_collections:
            from .game_view_sapien_decorators import changed as decorators_changed
            decorators_changed(object_ids=decorator_ids if decorator_ids else None)
        from .scenario.flocks import POINT as FLOCK_POINT, COLLECTION as FLOCK_COLLECTION
        if any((isinstance(u.id,bpy.types.Object) and u.id.original.get(FLOCK_POINT))
               or (isinstance(u.id,bpy.types.Collection) and u.id.original.get(FLOCK_COLLECTION)) for u in depsgraph.updates):
            from .game_view_sapien_flocks import changed as flocks_changed
            flocks_changed(scene=view.scene)
        from .scenario.neuticles import ROW as NEUTICLE_ROW, COLLECTION as NEUTICLE_COLLECTION
        if any((isinstance(u.id, bpy.types.Object) and NEUTICLE_ROW in u.id.original)
               or (isinstance(u.id, bpy.types.Collection) and u.id.original.get(NEUTICLE_COLLECTION)) for u in depsgraph.updates):
            from .game_view_sapien_neuticles import changed as neuticles_changed
            neuticles_changed(scene=scene)
        from .scenario.lights import ROW as LIGHT_ROW, COLLECTION as LIGHT_COLLECTION, changed as lights_changed
        if any((isinstance(u.id,bpy.types.Object) and LIGHT_ROW in u.id.original)
               or (isinstance(u.id,bpy.types.Collection) and u.id.original.get(LIGHT_COLLECTION)) for u in depsgraph.updates):
            lights_changed(scene=scene)
        from .scenario.cubemaps import COLLECTION as CUBEMAP_COLLECTION
        from ..tags.scenario_cubemaps import MARKER_TYPE as CUBEMAP_MARKER
        if any((isinstance(u.id, bpy.types.Object) and u.id.original.nwo.marker_type == CUBEMAP_MARKER)
               or (isinstance(u.id, bpy.types.Collection) and u.id.original.get(CUBEMAP_COLLECTION))
               for u in depsgraph.updates):
            from .game_view_sapien_cubemaps import changed as cubemaps_changed
            cubemaps_changed(scene)
        from .scenario.airprobes import COLLECTION as AIRPROBE_COLLECTION
        from ..tags.scenario_airprobes import MARKER as AIRPROBE_MARKER
        if any((isinstance(u.id, bpy.types.Object) and u.id.original.nwo.marker_type == AIRPROBE_MARKER)
               or (isinstance(u.id, bpy.types.Collection) and u.id.original.get(AIRPROBE_COLLECTION))
               for u in depsgraph.updates):
            from .game_view_sapien_airprobes import changed as airprobes_changed
            airprobes_changed(scene)
        from .scenario.mission import ROW as MISSION_ROW, COLLECTION as MISSION_COLLECTION
        if any((isinstance(u.id, bpy.types.Object) and u.id.original.get(MISSION_ROW) is not None)
               or (isinstance(u.id, bpy.types.Collection) and u.id.original.get(MISSION_COLLECTION)) for u in depsgraph.updates):
            from .game_view_sapien_mission import changed as mission_changed
            mission_changed()
        from .scenario.cues import ROW as CUE_ROW, COLLECTION as CUE_COLLECTION, FOLDER as CUE_FOLDER
        if any((isinstance(u.id,bpy.types.Object) and CUE_ROW in u.id.original and view.sapien_sync.cues.transformed(u.id.original))
               or (isinstance(u.id,bpy.types.Collection) and (CUE_COLLECTION in u.id.original or CUE_FOLDER in u.id.original))
               for u in depsgraph.updates):
            from .game_view_sapien_cues import changed as cues_changed
            cues_changed()
        from .scenario.air_hints import ROW as AIR_ROW, COLLECTION as AIR_COLLECTION
        if any((isinstance(u.id, bpy.types.Object) and u.id.original.get(AIR_ROW) is not None)
               or (isinstance(u.id, bpy.types.Collection) and u.id.original.get(AIR_COLLECTION))
               or (isinstance(u.id, bpy.types.Curve) and u.id.original.session_uid in view.sapien_sync.air_hints.curve_ids)
               for u in depsgraph.updates):
            from .game_view_sapien_air_hints import changed as air_changed
            air_changed()
        from .scenario.patrols import ROW as PATROL_ROW, COLLECTION as PATROL_COLLECTION
        if any((isinstance(u.id, bpy.types.Object) and u.id.original.get(PATROL_ROW) is not None)
               or (isinstance(u.id, bpy.types.Collection) and u.id.original.get(PATROL_COLLECTION)) for u in depsgraph.updates):
            from .game_view_sapien_patrols import changed as patrols_changed
            patrols_changed()
        from .scenario.script_points import ROW as SCRIPT_POINT_ROW, COLLECTION as SCRIPT_POINT_COLLECTION
        if any((isinstance(u.id, bpy.types.Object) and u.id.original.get(SCRIPT_POINT_ROW) is not None)
               or (isinstance(u.id, bpy.types.Collection) and u.id.original.get(SCRIPT_POINT_COLLECTION))
               for u in depsgraph.updates):
            from .game_view_sapien_script_points import changed as script_points_changed
            script_points_changed()
        if any((isinstance(u.id, bpy.types.Object) and u.id.original.get(JUMP_ROW) is not None)
               or (isinstance(u.id, bpy.types.Mesh) and u.id.original.session_uid in view.sapien_sync.jumps.mesh_ids)
               for u in depsgraph.updates):
            from .game_view_sapien_jump_hints import changed as jumps_changed
            jumps_changed()
        if any(isinstance(u.id, bpy.types.Object) and (u.id.original or u.id).get(ROW) is not None
               and not (u.id.original or u.id).get(OUTLINE_PREVIEW) for u in depsgraph.updates):
            from .game_view_sapien_navigation import changed as navigation_changed
            navigation_changed()
        return
    if view.edits is None: return
    for update in depsgraph.updates:
        if not update.is_updated_transform or not isinstance(update.id, bpy.types.Object):
            continue
        original = update.id.original or update.id
        uid = original.session_uid
        if uid in view.edits.bindings:
            view.scene_samples().changed[uid] = None


@persistent
def before_undo(*_):
    from . import game_view_play
    game_view_play.stop('Player controls released for undo')
    view = _live
    if view is None: return
    view.performance().pause()
    view.undoing = True
    cache = view.scene_samples()
    cache.changed.clear()
    cache.next_sweep = 0.0
    view.clear_hover()
    view.cancel_bindings()
    if view.pick_future is not None: view.pick_future.cancel()
    view.pick_future = None
    view.edit_object = None
    if view.edits is not None: view.edits.invalidate()


@persistent
def after_undo(*_):
    view = _live
    if view is None: return
    try:
        scene = view.window.scene
        if scene.name != view.scene_name:
            stop('Live Game View stopped: undo changed the scene', close_host=True)
            return
        view.scene = view.display.scene = scene
        view.scene_uid = scene.session_uid
        from .game_view_launch import remember_host
        remember_host(view.session, view.window, scene)
        view.display.apply()
        scene.render.engine = ENGINE
        view.restore_node_pose_preview()
        view.space.shading.type = 'RENDERED'
        view.highlight_generation += 1
        view.undoing = False
        if getattr(view, 'sapien_sync', None) is not None: view.sapien_sync.restore()
        view.restore_edits = view.edits is not None
        view.message = 'Restoring transforms…' if view.restore_edits else ''
        view.area.tag_redraw()
    except (ReferenceError, RuntimeError):
        stop('Live Game View stopped: its editor changed during undo')


class NWO_OT_GameView(bpy.types.Operator):
    bl_idname = 'nwo.game_view'
    bl_label = 'Toggle Live Game View'
    bl_description = 'Open the connected TagTest in this viewport and navigate with Blender’s camera'
    camera_source: bpy.props.EnumProperty(items=(
        ('BLENDER', 'Blender', 'Navigate in Blender to control the game camera'),
        ('GAME', 'Game', 'Follow the current game camera, including player control and zoom'),
        ('PLAYER', 'Player', 'Follow the game camera without changing its player or cinematic director'),
    ), default='BLENDER')

    @classmethod
    def poll(cls,context):
        if _live is not None:return True
        cls.poll_message_set('Launch Live View from the Foundry bar')
        if context.area is None or context.area.type!='VIEW_3D':return False
        from . import haloscript
        try:return supported_session(haloscript._selected(context))
        except (OSError,ValueError,RuntimeError):return False

    @classmethod
    def description(cls, context, properties):
        if _live is not None:
            return 'Close Live View and restore the Blender viewport'
        if properties.camera_source == 'PLAYER':
            return 'Open Live View from the player’s perspective. Use Play Game to control the player'
        if properties.camera_source == 'GAME':
            return 'Open Live View and follow the active camera in TagTest'
        return cls.bl_description

    def execute(self, context):
        global _live, _status
        if _live is not None:
            stop(keep_sync=True)
            return {'FINISHED'}
        from . import haloscript
        try:
            if not context.area or context.area.type != 'VIEW_3D':
                raise ValueError('Start Live Game View from a 3D Viewport')
            session = haloscript._selected(context)
            if not live_session(session):raise ValueError('Launch Live View from the Foundry bar; ordinary TagTest sessions use their own window')
            if sapien_session(session) and not features.REACH_SAPIEN_LIVE_VIEW:
                raise ValueError('Reach Sapien Live View is temporarily disabled.')
            from . import game_view_launch
            owner = game_view_launch._owners.get(session.pid)
            if owner is not None and owner[2] != context.scene.session_uid:
                game_view_launch.check_hosts()
                raise ValueError('Launch Live View for the current Blender scene')
            if not supported_session(session):
                raise ValueError('Live view requires a connected TagTest or Reach Sapien launched from Foundry')
            if session.info().state != 'connected': raise ValueError('Wait for TagTest to connect')
            player = self.camera_source == 'PLAYER'
            if not player and haloscript._camera_running(session.pid): raise ValueError('Stop Camera Sync before starting Live Game View')
            if haloscript._busy(session.pid): raise ValueError('Wait for the current game command to finish')
            if context.scene.render.engine == ENGINE:
                raise ValueError('Select the previous render engine before starting Live Game View')
            if player:
                context.space_data.region_3d.view_perspective = 'PERSP'
            validate_view(context)
            if player: haloscript._release_camera_control(context, session.pid)
            _live = View(context, session)
            from .scenario import decorator_geometry
            decorator_geometry.visibility(context.scene,True)
            from ..game.game_input import manage_view
            manage_view(session,True)
            _live.set_camera_source('GAME' if player else self.camera_source)
            _live.set_hidden(getattr(context.window_manager,'nwo_game_view_hide_window',False))
            _live.display.apply()
            context.scene.render.engine = ENGINE
            context.space_data.shading.type = 'RENDERED'
            if not bpy.app.timers.is_registered(tick): bpy.app.timers.register(tick)
            _live.take_object_sync(context)
            from . import game_view_runtime
            if not sapien_session(session) and not gameplay_preview(session) and getattr(context.window_manager,'nwo_game_view_track_runtime',False):
                try:game_view_runtime.start(context,session)
                except (ValueError,RuntimeError,OSError) as exc:game_view_runtime._status=str(exc)
            else:game_view_runtime.stop()
            if player:
                _live.message = 'Following game camera'
            game_view_launch.remember_host(session, context.window, context.scene)
            _status = 'Starting live game view…'
        except Exception as exc:
            stop(str(exc))
            if 'session' in locals():
                guard=getattr(session.process,'_game_view_visibility',None)
                if guard is not None:guard.close()
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_GAME_VIEW_ENGINE(bpy.types.RenderEngine):
    bl_idname = ENGINE
    bl_label = 'Halo Live View (Experimental)'
    bl_use_preview = False
    bl_use_postprocess = False
    bl_use_image_save = False
    bl_write_viewport_depth = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.texture = self.shader = self.depth_texture = None
        self.serial = None
        self.colour_buffer = self.colour_values = None
        self.use_storage = hasattr(gpu.types, 'GPUStorageBuf')
        self.colour_storage = self.depth_storage = None
        self.storage_frames = [(None, None, None) for _ in range(3)]
        self.storage_index = 0
        self.highlights = None
        self.shared_frame = False
        self.shared_size = None
        self.transfer_framebuffer = None

    def render(self, depsgraph):
        view = _live
        if self.is_animation:
            self.error_set('Halo Live View renders still images')
            return
        if view is None or depsgraph.scene.original != view.scene:
            self.error_set('Start Halo Live View before rendering')
            return
        if view.render_pixels is None:
            self.error_set('Press F12 to capture a still from Halo Live View')
            return
        game_view_render.write_result(self, view.render_pixels)

    def view_update(self, context, depsgraph):
        if self.highlights is not None and any(
                isinstance(update.id, (bpy.types.Mesh, bpy.types.Collection)) or
                isinstance(update.id, bpy.types.Object) and update.id.type == 'MESH' and update.is_updated_geometry
                for update in depsgraph.updates):
            self.highlights.cache.clear()

    def upload_textures(self, frame):
        width, height, pixels = frame[:3]
        # Older Blender APIs accept only FLOAT texture uploads. RGB fits exactly
        # in one float's 24-bit significand, reducing upload traffic by 75%.
        if self.colour_values is None or len(self.colour_values) != width*height:
            self.colour_buffer = gpu.types.Buffer('FLOAT', width*height)
            self.colour_values = np.frombuffer(self.colour_buffer, dtype=np.float32)
        np.bitwise_and(np.frombuffer(pixels, dtype='<u4'), 0xffffff,
                       out=self.colour_values, casting='unsafe')
        self.texture = gpu.types.GPUTexture((width, height), format='R32F', data=self.colour_buffer)
        self.texture.filter_mode(False)  # Packed values cannot be interpolated.
        if len(frame) > 3 and DEPTH_SUPPORTED:
            z = game_view_geometry.depth_values(frame[3], frame[5])
            self.depth_texture = gpu.types.GPUTexture((width, height), format='R32F',
                data=gpu.types.Buffer('FLOAT', len(z), z))
            self.depth_texture.filter_mode(False)

    def upload_frame(self, frame):
        width, height, pixels = frame[:3]
        if self.shared_frame:
            if self.shared_size != (width, height):
                self.transfer_framebuffer = None
                self.texture = gpu.types.GPUTexture((width,height),format='RGBA8')
                self.depth_texture = gpu.types.GPUTexture((width,height),format='R32F')
                self.texture.filter_mode(False);self.depth_texture.filter_mode(False)
                self.transfer_framebuffer = gpu.types.GPUFrameBuffer(color_slots=(self.texture,self.depth_texture))
                self.shared_size = width,height
            with self.transfer_framebuffer.bind(): pixels.copy()
        elif self.use_storage:
            # Rotate three pairs so an upload need not wait for the previous draw.
            colour = gpu.types.Buffer('UBYTE', len(pixels), pixels)
            self.colour_storage, self.depth_storage, size = self.storage_frames[self.storage_index]
            resize = size != (width, height)
            if resize: self.colour_storage = gpu.types.GPUStorageBuf(colour)
            else: self.colour_storage.update(colour)
            if len(frame) > 3 and DEPTH_SUPPORTED:
                raw = frame[3]
                depth = gpu.types.Buffer('UBYTE', len(raw), raw)
                if resize: self.depth_storage = gpu.types.GPUStorageBuf(depth)
                else: self.depth_storage.update(depth)
            self.storage_frames[self.storage_index] = self.colour_storage, self.depth_storage, (width, height)
            self.storage_index = (self.storage_index+1) % len(self.storage_frames)
        else:
            self.upload_textures(frame)

    def view_draw(self, context, depsgraph):
        view=_live
        began=time.perf_counter()
        try:self._view_draw(context,depsgraph)
        finally:
            if view is not None:view.performance().record('draw',time.perf_counter()-began)

    def _view_draw(self, context, depsgraph):
        view = _live
        if view is None or context.area != view.area or view.frame is None: return
        try:
            if view.camera_source == 'GAME' and not view.undoing and not view.suspended:
                # RegionView3D.update uses Blender's active GPU matrices. The
                # timer can run as a floating editor window is being closed.
                with gpu.matrix.push_pop(), gpu.matrix.push_pop_projection():
                    view.follow_frame(context)
            width, height, pixels = view.frame[:3]
            native_frame = len(view.frame) > 3
            engine_depth = native_frame and DEPTH_SUPPORTED
            shared_frame = isinstance(pixels, SharedPixels)
            if shared_frame != self.shared_frame:
                self.shared_frame = shared_frame
                self.use_storage = not shared_frame and hasattr(gpu.types, 'GPUStorageBuf')
                self.shader = None
                self.shared_size = None
                self.transfer_framebuffer = None
                self.serial = None
            new_frame = self.serial != (id(view), view.serial)
            if new_frame:
                began=time.perf_counter()
                try: self.upload_frame(view.frame)
                except (OSError,RuntimeError,ValueError) as exc:
                    if not shared_frame: raise
                    view.capture.disable_shared(str(exc))
                    view.frame = None
                    view.started_at = view.last_frame = time.monotonic()
                    return
                finally:view.performance().record('transfer',time.perf_counter()-began)
                self.serial = id(view), view.serial
            if shared_frame:
                game_view_placement.read_shared_depth(view, self.depth_texture)
            if self.shader is None:
                interface = gpu.types.GPUStageInterfaceInfo('foundry_game_uv')
                interface.smooth('VEC2', 'uv')
                interface.smooth('VEC2', 'displayUV')
                info = gpu.types.GPUShaderCreateInfo()
                info.vertex_in(0, 'VEC2', 'pos')
                info.vertex_in(1, 'VEC2', 'texCoord')
                info.vertex_in(2, 'VEC2', 'displayCoord')
                info.vertex_out(interface)
                info.push_constant('IVEC2', 'frameSize')
                info.push_constant('INT', 'bgra')
                if self.use_storage:
                    info.storage_buf(0, 'uint', 'colourPixels[]', qualifiers={'READ'})
                else:
                    info.sampler(0, 'FLOAT_2D', 'image')
                if engine_depth:
                    if self.use_storage:
                        info.storage_buf(1, 'uint', 'depthPixels[]', qualifiers={'READ'})
                        info.push_constant('INT', 'packedDepth')
                    else:
                        info.sampler(1, 'FLOAT_2D', 'engineDepth')
                    info.push_constant('MAT4', 'engineToView')
                    info.push_constant('IVEC2', 'sourceSize')
                    info.depth_write('ANY')
                info.fragment_out(0, 'VEC4', 'fragColor')
                info.vertex_source('void main(){gl_Position=vec4(pos,0.0,1.0);uv=texCoord;displayUV=displayCoord;}')
                # Decode sRGB before interpolation, preserving the colour fix.
                # Colour uses bilinear sampling; depth remains point sampled.
                colour_read = ('colourPixels[p.y*frameSize.x+p.x]' if self.use_storage
                               else 'uint(texelFetch(image,p,0).r)')
                colour_decode = ('vec3 c=texelFetch(image,p,0).rgb;' if self.shared_frame else
                    'uint colourBits=' + colour_read + ';vec3 c=vec3(colourBits&255u,(colourBits>>8u)&255u,(colourBits>>16u)&255u)/255.0;')
                colour_source = '''
                    vec3 colourTexel(ivec2 p) {
                        p=clamp(p,ivec2(0),frameSize-ivec2(1));
                        ''' + colour_decode + '''
                        return mix(c/12.92,pow((c+0.055)/1.055,vec3(2.4)),greaterThan(c,vec3(0.04045)));
                    }
                    vec3 colourAt(vec2 uv) {
                        vec2 p=uv*vec2(frameSize)-0.5;
                        ivec2 i=ivec2(floor(p)); vec2 f=fract(p);
                        return mix(mix(colourTexel(i),colourTexel(i+ivec2(1,0)),f.x),
                                   mix(colourTexel(i+ivec2(0,1)),colourTexel(i+ivec2(1,1)),f.x),f.y);
                    }
                '''
                depth_read = 'ivec2 p=clamp(ivec2(uv*vec2(frameSize)),ivec2(0),frameSize-ivec2(1));' + ('''
                    uint bits=depthPixels[p.y*frameSize.x+p.x];
                    float z=packedDepth!=0 ? float(bits&0xffffffu)/16777215.0 : uintBitsToFloat(bits);
                ''' if self.use_storage else 'float z=texelFetch(engineDepth,p,0).r;')
                info.fragment_source(colour_source + ('''void main(){
                    if(any(lessThan(displayUV,vec2(0))) || any(greaterThanEqual(displayUV,vec2(1)))
                            || any(lessThan(uv,vec2(0))) || any(greaterThan(uv,vec2(1)))) {
                        fragColor=vec4(0,0,0,1); gl_FragDepth=1.0; return;
                    }
                    vec3 rgb=colourAt(uv);
                    fragColor=vec4(bgra!=0 ? rgb.bgr : rgb,1.0);
                ''' + depth_read + '''
                    vec2 depthUV=uv;
                    if(any(notEqual(sourceSize,frameSize))) {
                        ivec2 samplePixel=(2*p+1)*sourceSize/(2*frameSize);
                        depthUV=(vec2(samplePixel)+0.5)/vec2(sourceSize);
                    }
                    vec4 clip=engineToView*vec4(depthUV.x*2.0-1.0,1.0-depthUV.y*2.0,z,1.0);
                    gl_FragDepth=(z<=0.0 || clip.w<=0.0) ? 1.0 : clamp(clip.z/clip.w*.5+.5,0.0,1.0);
                }''' if engine_depth else '''void main(){
                    if(any(lessThan(displayUV,vec2(0))) || any(greaterThanEqual(displayUV,vec2(1)))
                            || any(lessThan(uv,vec2(0))) || any(greaterThan(uv,vec2(1)))) {
                        fragColor=vec4(0,0,0,1); return;
                    }
                    vec3 rgb=colourAt(uv);
                    fragColor=vec4(bgra!=0 ? rgb.bgr : rgb,1.0);
                }'''))
                self.shader = gpu.shader.create_from_info(info)
            _, (u0, v0, u1, v1) = projection(abs(context.region_data.window_matrix[0][0]),
                (context.region.width, context.region.height), game_view_geometry.source_size(view.frame),
                (context.region_data.window_matrix[0][2], context.region_data.window_matrix[1][2]))
            if native_frame:
                game_projection, _, inverse = game_view_geometry.matrices(view.frame[6])
                u0, v0, u1, v1 = game_view_geometry.crop(game_projection, context.region_data.window_matrix)
            # Clip the presentation without moving Blender's projected objects,
            # native gizmos or picking rays relative to the captured game pixels.
            left, bottom, right, top = display_rect(context.area, context.region, context.window_manager)
            dw, dh = max(1, right-left), max(1, top-bottom)
            x0, y0 = -left/dw, -bottom/dh
            x1, y1 = (context.region.width-left)/dw, (context.region.height-bottom)/dh
            batch = batch_for_shader(self.shader, 'TRI_FAN', {
                'pos': ((-1,-1), (1,-1), (1,1), (-1,1)),
                'texCoord': ((u0,v1), (u1,v1), (u1,v0), (u0,v0)),
                'displayCoord': ((x0,y0), (x1,y0), (x1,y1), (x0,y1))})
            depth, blend = gpu.state.depth_test_get(), gpu.state.blend_get()
            mask = gpu.state.depth_mask_get()
            try:
                gpu.state.depth_test_set('ALWAYS' if engine_depth else 'NONE')
                gpu.state.depth_mask_set(engine_depth)
                gpu.state.blend_set('NONE')
                self.shader.bind()
                if self.use_storage: self.shader.storage_block('colourPixels', self.colour_storage)
                else: self.shader.uniform_sampler('image', self.texture)
                if engine_depth:
                    from .. import utils
                    conversion = camera_sync.apply_cinematic_anchor_offset(context, utils.blender_transform_matrix(Matrix.Identity(4)))
                    if self.use_storage:
                        self.shader.storage_block('depthPixels', self.depth_storage)
                        self.shader.uniform_int('packedDepth', int(view.frame[5] in (44,45)))
                    else:
                        self.shader.uniform_sampler('engineDepth', self.depth_texture)
                    self.shader.uniform_float('engineToView', context.region_data.perspective_matrix @ conversion @ Matrix(inverse))
                    self.shader.uniform_int('sourceSize', game_view_geometry.source_size(view.frame))
                self.shader.uniform_int('frameSize', (width, height))
                # Interop exposes logical RGBA; CPU buffers retain native byte order.
                # Set constants after samplers: Blender 5.4 OpenGL sampler binding
                # can overwrite a scalar uniform at location zero.
                self.shader.uniform_int('bgra', int(not shared_frame and (not native_frame or view.frame[4] in (87, 91))))
                batch.draw(self.shader)
                if CUSTOM_HIGHLIGHTS and engine_depth and getattr(view, 'camera_source', 'BLENDER') == 'BLENDER':
                    if self.highlights is None:
                        from .game_view_highlight import Highlights
                        self.highlights = Highlights(self.use_storage)
                    self.highlights.draw(self, context, view, depsgraph)
                view.drawn = True
                if new_frame:
                    if view.performance().presented(view.serial):
                        view.presented = getattr(view, 'presented', 0)+1
            finally:
                gpu.state.depth_test_set(depth)
                gpu.state.depth_mask_set(mask)
                gpu.state.blend_set(blend)
        except Exception as exc:
            # Defer cleanup: changing render engines inside view_draw is unsafe.
            global _status, _draw_error
            _status = _draw_error = f'Live Game View drawing failed: {exc}'
            if not bpy.app.timers.is_registered(draw_failed): bpy.app.timers.register(draw_failed)


def draw_failed():
    stop(_draw_error)


class NWO_OT_GameViewCamera(bpy.types.Operator):
    bl_idname = 'nwo.game_view_camera'
    bl_label = 'Live View Camera'
    bl_description = 'Choose whether Blender controls the camera or follows gameplay'
    source: bpy.props.EnumProperty(items=(
        ('BLENDER', 'Blender', 'Navigate and edit objects from Blender'),
        ('GAME', 'Game', 'Follow the player, freecam or cinematic camera in TagTest'),
    ))

    @classmethod
    def description(cls, context, properties):
        if properties.source == 'GAME':
            return 'Follow the player, freecam or cinematic camera in TagTest'
        return 'Use Blender to navigate and edit in Live View'

    @classmethod
    def poll(cls, context):
        return _live is not None and context.area == _live.area

    def execute(self, context):
        try:
            _live.set_camera_source(self.source)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_GameViewSize(bpy.types.Operator):
    bl_idname = 'nwo.game_view_size'
    bl_label = 'Live View Resolution'
    bl_description = 'Set the game render size; its previous window is restored when live view stops'
    size: bpy.props.EnumProperty(items=(
        ('VIEWPORT', 'Match Viewport', 'Render using the viewport width and height'),
        ('DOUBLE', '2× Viewport', 'Render twice the viewport dimensions for finer detail'),
        ('HD', '1920 × 1080', 'Full HD'),
        ('QHD', '2560 × 1440', 'Quad HD'),
        ('UHD', '3840 × 2160', '4K; requires more GPU and transfer time'),
        ('RESTORE', 'Restore Game Window', 'Restore the original game window and resolution'),
    ))

    @classmethod
    def poll(cls, context):
        return _live is not None and context.area == _live.area

    def execute(self, context):
        try:
            view = _live
            sizes = {'HD': (1920,1080), 'QHD': (2560,1440), 'UHD': (3840,2160)}
            size = sizes.get(self.size)
            if self.size in ('VIEWPORT', 'DOUBLE'):
                scale = 2 if self.size == 'DOUBLE' else 1
                width, height = display_size(view.area, view.region, context.window_manager)
                w,h = width*scale, height*scale
                fit = min(1, 4096/max(w,h))
                size = max(64,round(w*fit)),max(64,round(h*fit))
            view.resize(size)
        except (OSError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_GameViewPick(bpy.types.Operator):
    bl_idname = 'nwo.game_view_pick'
    bl_label = 'Pick Game Object'
    bl_description = 'Select the visible Scenario Object under the cursor in TagTest'
    bl_options = {'INTERNAL'}
    extend: bpy.props.BoolProperty(default=False, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return CUSTOM_SELECTION and editing_available(context)

    def invoke(self, context, event):
        view = _live
        try:
            view.check(context)
            entries = candidates(context)
            view.clear_hover()
            view.cancel_bindings()
            view.pick_camera = view.last_text
            view.pick_stamp = selection_stamp(context)
            view.pick_candidates = entries
            view.pick_extend = self.extend
            view.pick_future = view.pick_at(context, (event.mouse_region_x, event.mouse_region_y), entries)
            view.message = 'Picking game object…'
        except Exception as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_GameViewSelect(bpy.types.Operator):
    bl_idname = 'nwo.game_view_select'
    bl_label = 'Select Game Object'
    bl_options = {'UNDO', 'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return NWO_OT_GameViewPick.poll(context) and hasattr(_live, 'selection_result')

    def execute(self, context):
        try:
            _live.select_result(context)
        except Exception as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_GameViewBind(bpy.types.Operator):
    bl_idname = 'nwo.game_view_bind'
    bl_label = 'Link Game Selection'
    bl_options = {'UNDO', 'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return editing_available(context) and hasattr(_live, 'binding_results')

    def execute(self, context):
        _live.bind_selection(context)
        return {'FINISHED'}


class NWO_OT_GameViewHover(bpy.types.Operator):
    bl_idname = 'nwo.game_view_hover'
    bl_label = 'Hover Game Object'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return CUSTOM_HIGHLIGHTS and _live is not None and _live.depth and hasattr(_live, 'hover_position')

    def invoke(self, context, event):
        view = _live
        position = None
        if (event.type != 'WINDOW_DEACTIVATE' and context.window == view.window
                and context.area == view.area and context.region == view.region
                and view.camera_source == 'BLENDER'):
            x, y = event.mouse_x-view.region.x, event.mouse_y-view.region.y
            if 0 <= x < view.region.width and 0 <= y < view.region.height:
                position = x, y
        view.pointer(position)
        return {'PASS_THROUGH'}


def live_session(session):
    return session is not None and getattr(session,'live_view',False) is True


def sapien_session(session):
    return (session is not None and session.protocol.game == 'reach'
            and getattr(getattr(getattr(session, 'process', None), 'image', None), 'profile', None) is not None
            and session.process.image.profile.tool == 'sapien')


def gameplay_preview(session):
    return not features.TAGTEST_LIVE_VIEW_EDITING and live_session(session) and not sapien_session(session)


def supported_session(session):
    if not live_session(session) or session.protocol.game not in SUPPORTED_GAMES:
        return False
    host_available = features.REACH_SAPIEN_LIVE_VIEW if sapien_session(session) else 'tag_test' in session.executable.lower()
    return host_available and session.info().state == 'connected'


def draw_button(layout, session, busy=False, *, context=None):
    from . import game_view_launch
    recovery = game_view_launch.recovery_for(context or bpy.context)
    if (session is not None and not live_session(session) and _live is None
            and game_view_launch._pending is None and recovery is None):
        return
    row = layout.row(align=True)
    row.enabled = _live is not None or not busy and game_view_launch._pending is None
    if game_view_launch._pending is not None:
        row.enabled=True
        row.operator('nwo.game_view_launch_cancel',text='Cancel Launch',icon='CANCEL')
    elif _live is not None:
        row.operator('nwo.game_view', text='Stop Live View', icon='PAUSE', depress=True)
        if game_view_launch.sapien_needs_reload(_live):
            row.operator('nwo.game_view_restart_sapien', icon='FILE_REFRESH')
    elif recovery is not None:
        row.operator('nwo.game_view_restart_sapien', text='Resume Sapien', icon='FILE_REFRESH')
    elif supported_session(session):
        label = 'Blender View' if gameplay_preview(session) else 'Editor View'
        row.operator('nwo.game_view', text=label, icon='VIEW3D').camera_source = 'BLENDER'
        if not sapien_session(session):
            row.operator('nwo.game_view', text='Player View', icon='VIEW_CAMERA').camera_source = 'PLAYER'
    else:row.operator('nwo.game_view_launch', text='Launch Live View', icon='PLAY')


def draw_controls(layout, context, session, busy=False):
    from . import game_view_launch, haloscript_quick
    if not features.LIVE_VIEW:
        utilities = layout.row(align=True)
        utilities.operator('nwo.haloscript_resync_toggles', text='Re-sync', icon='FILE_REFRESH')
        haloscript_quick.draw_focus(utilities, session, busy)
        return
    show_live = session is None or live_session(session) or _live is not None or game_view_launch.recovery_for(context) is not None
    if show_live:
        launch = layout.row(align=True)
        draw_button(launch, session, busy, context=context)
        launch.popover(panel='NWO_PT_GameViewSettings', text='', icon='PREFERENCES')
    from . import game_view_play
    if session is not None or game_view_play.active():
        utilities = layout.row(align=True)
        game_view_play.draw(utilities, context, session)
        if session is not None:
            utilities.operator('nwo.haloscript_resync_toggles', text='' if live_session(session) else 'Re-sync', icon='FILE_REFRESH')
            haloscript_quick.draw_focus(utilities, session, busy)
    if _live is None or _live.frame is None:
        draw_status(layout)
    controller = getattr(_live, 'sapien_sync', None)
    if controller is not None and controller.view.scene == context.scene:
        connection = controller.readiness.connection
        if connection.actionable:
            from textwrap import wrap
            for i, line in enumerate(wrap(connection.message or connection.phase.value, width=48)):
                layout.label(text=line, icon='ERROR' if not i else 'NONE')
        elif problems := controller.issues():
            from .game_view_sapien import FEATURES
            name, status = problems[0]
            count = len(problems) - 1
            label = f'{FEATURES[name][0]} · {status.phase.value}'
            layout.label(text=f'{label} (+{count})' if count else label, icon='INFO')
    game_view_placement.draw(layout, context, settings=False)


def draw_edit_settings(layout, context, session):
    from .game_view_launch import draw_launch_settings
    draw_launch_settings(layout,context)
    game_view_placement.draw(layout, context, actions=False)
    if DEPTH_SUPPORTED:
        row = layout.row()
        row.enabled = not bpy.app.background and _live is None and gpu.platform.backend_type_get() == 'OPENGL'
        row.prop(context.window_manager, 'nwo_game_view_gpu_sharing')
    if object_sync_running(session) and sapien_object_sync(session) is None:
        layout.prop(context.window_manager.nwo_haloscript.transform, 'wake_physics')


def report_host(session):
    image = getattr(getattr(session, 'process', None), 'image', None)
    digest = getattr(getattr(image, 'build', None), 'sha256', None)
    host = {'executable': Path(getattr(session, 'executable', '')).name,
            'tool': getattr(getattr(image, 'profile', None), 'tool', None),
            'sha256': digest}
    if sapien_session(session):
        from ..game.sapien_editor import SHA256, FILE_VERSION
        host['verified_sapien_sha256'] = SHA256
        host['matches_verified_build'] = digest == SHA256 if digest else None
        if digest == SHA256:
            host['file_version'] = FILE_VERSION
    return host


def performance_report(view):
    report=view.performance().snapshot(fresh=True).copy()
    report['game']=view.session.protocol.game
    report['host'] = report_host(view.session)
    report['blender_version'] = bpy.app.version_string
    report['graphics_backend'] = None if bpy.app.background else gpu.platform.backend_type_get()
    controller = getattr(view, 'sapien_sync', None)
    if controller is not None:
        from .game_view_sapien import FEATURES
        connection = controller.readiness.connection
        report['authoring'] = {
            'connection': {'state': connection.phase.value, 'detail': connection.message},
            'features': {FEATURES[key][0]: {'state': status.phase.value, 'detail': status.message}
                         for key, status in controller.readiness.features.items()}}
    report['resolution']=list(view.frame[:2]) if view.frame else None
    report['game_resolution']=list(game_view_geometry.source_size(view.frame)) if view.frame else None
    report['transfer']='Direct GPU sharing' if view.frame and isinstance(view.frame[2],SharedPixels) else 'Standard transfer'
    report['background_budget_ms']=BACKGROUND_SECONDS*1000
    return report


class NWO_OT_GameViewPerformanceCopy(bpy.types.Operator):
    bl_idname='nwo.game_view_performance_copy'
    bl_label='Copy Performance Report'
    bl_description='Copy host build, graphics backend, frame timings and Sapien authoring status'
    @classmethod
    def poll(cls,context):return _live is not None
    def execute(self,context):
        import json
        context.window_manager.clipboard=json.dumps(performance_report(_live),indent=2)
        self.report({'INFO'},'Live View performance report copied')
        return {'FINISHED'}


def draw_performance(layout,context):
    if _live is None:
        if features.LIVE_VIEW:
            layout.label(text='Live View is idle', icon='INFO')
        return
    box=layout.box()
    expanded=context.window_manager.nwo_game_view_show_performance
    box.prop(context.window_manager,'nwo_game_view_show_performance',text='Performance',emboss=False,
             icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT')
    if not expanded:return
    report=_live.performance().snapshot()
    frames=report['presentation']
    if frames['samples']:
        box.label(text=f"Frame time: {frames['mean_ms']:.1f} ms • 95%: {frames['p95_ms']:.1f} ms")
        box.label(text=f"Longest: {frames['max_ms']:.1f} ms • Missed slots (est.): {frames['missed_60hz_slots']}")
        box.label(text=f"Received frames skipped: {frames['received_not_drawn']}")
    else:box.label(text='Waiting for frame timing samples…')
    shared=_live.frame is not None and isinstance(_live.frame[2],SharedPixels)
    box.label(text='Direct GPU sharing' if shared else 'Standard frame transfer')
    preview = gameplay_preview(_live.session)
    for key,label in (('tick','Live View'),('sync','Object sync'),('runtime','Runtime objects'),
                      ('capture','Capture read'),('transfer','Frame transfer'),('draw','Viewport draw')):
        if preview and key in {'sync', 'runtime'}:
            continue
        costs=report['cpu'].get(key)
        if costs and costs['samples']:box.label(text=f"{label}: {costs['mean_ms']:.2f} ms • 95%: {costs['p95_ms']:.2f}")
    if not preview:
        pending=report['deferred']
        box.label(text=f"Deferred checks: {pending.get('validation',0)} • Poses: {pending.get('readbacks',0)+pending.get('runtime',0)}")
    box.label(text='CPU timings overlap; 60 FPS target: 16.7 ms')
    box.operator('nwo.game_view_performance_copy',text='Copy Report',icon='COPYDOWN')


class NWO_PT_GameViewSettings(bpy.types.Panel):
    bl_idname = 'NWO_PT_GameViewSettings'
    bl_label = 'Live View Settings'
    bl_description = 'Set up Live View launch and viewport options'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'HEADER'
    bl_ui_units_x = 18

    def draw(self, context):
        from . import haloscript
        try: session = haloscript._selected(context)
        except (OSError, ValueError): session = None
        if _live is None:
            draw_button(self.layout, None, context=context)
        elif getattr(_live, 'sapien_sync', None) is not None:
            self.layout.operator('nwo.game_view_restart_sapien', icon='FILE_REFRESH')
        draw_camera_controls(self.layout, context, session)
        draw_edit_settings(self.layout, context, session)
        from .game_view_play import shortcut_label
        self.layout.separator()
        self.layout.label(text='Play: '+shortcut_label(context)+' / Esc to release')
        self.layout.label(text='Xbox: hold View + Menu to toggle')
        if features.REACH_SAPIEN_LIVE_VIEW and sapien_session(session):
            self.layout.label(text='Sapien: Ctrl+Q also places the player at camera')


def draw_camera_controls(layout, context, session):
    if not features.LIVE_VIEW:return
    if _live is not None:
        row = layout.row(align=True)
        row.enabled = context.area == _live.area
        row.label(text='Camera')
        for source, label in (('BLENDER', 'Blender'), ('GAME', 'Game')):
            row.operator('nwo.game_view_camera', text=label,
                         depress=_live.camera_source == source).source = source
    elif supported_session(session):
        layout.operator('nwo.game_view', text='Follow Game Camera', icon='VIEW_CAMERA').camera_source = 'GAME'


def draw_follow_toggle(layout, context, session):
    """Quick-menu shortcut sharing the live view's camera source state."""
    if not features.LIVE_VIEW or not live_session(session):return
    row = layout.row(align=True)
    following = _live is not None and _live.session is session and _live.camera_source == 'GAME'
    options = dict(text='Blender Follow Game Camera', depress=following,
                   icon='CHECKBOX_HLT' if following else 'CHECKBOX_DEHLT')
    if _live is not None:
        row.enabled = layout.enabled and _live.session is session and context.area == _live.area
        row.operator('nwo.game_view_camera', **options).source = 'BLENDER' if following else 'GAME'
    else:
        row.enabled = (layout.enabled and supported_session(session)
                       and context.area is not None and context.area.type == 'VIEW_3D')
        row.operator('nwo.game_view', **options).camera_source = 'GAME'


def draw_status(layout):
    if _status:
        column = layout.column()
        column.scale_y = .85
        import textwrap
        for line in textwrap.wrap(_status, width=45): column.label(text=line)


def draw_authoring_status(layout, context):
    controller = getattr(_live, 'sapien_sync', None)
    if controller is None or controller.view.scene != context.scene:
        return
    from textwrap import wrap
    from .game_view_sapien import FEATURES

    box = layout.box()
    status = controller.readiness.connection
    box.label(text=f'Sapien authoring · {status.phase.value}', icon='ERROR' if status.actionable else 'LINKED')
    host = report_host(controller.view.session)
    if host.get('matches_verified_build') is not None:
        label = f"Verified build {host['file_version']}" if host['matches_verified_build'] else 'Unverified build'
        box.label(text=f"{label} · {host['sha256'][:12]}")
    for line in wrap(status.message, width=46):
        box.label(text=line)
    for name, status in controller.readiness.features.items():
        column = box.column(align=True)
        column.label(text=f'{FEATURES[name][0]} · {status.phase.value}',
                     icon='INFO' if status.actionable else 'NONE')
        for line in wrap(status.message, width=46):
            column.label(text=line)


from .game_view_launch import classes as launch_classes
from .game_view_play import classes as play_classes

classes = (NWO_GAME_VIEW_ENGINE, game_view_render.NWO_OT_GameViewRender,
           NWO_OT_GameView, NWO_OT_GameViewCamera, NWO_OT_GameViewSize,
           NWO_OT_GameViewPick, NWO_OT_GameViewSelect, NWO_OT_GameViewBind, NWO_OT_GameViewHover,
           NWO_PT_GameViewSettings,NWO_OT_GameViewPerformanceCopy,
           *game_view_placement.classes,*launch_classes,*play_classes)


def hidden_updated(wm,context):
    global _status
    if _live is not None:
        try:_live.set_hidden(wm.nwo_game_view_hide_window)
        except Exception as exc:
            stop(str(exc),keep_sync=True)
            _status=str(exc)
    else:
        from . import game_view_launch
        pending=game_view_launch._pending
        if pending is not None:
            try:
                from ..game.game_view_window import Visibility
                process=pending.session.process
                guard=getattr(process,'_game_view_visibility',None)
                if guard is None:guard=Visibility(process)
                guard.set_hidden(True)
            except Exception as exc:
                game_view_launch.cancel_pending();_status=str(exc)


def display_updated(wm, context):
    # Covers an active view and a launch still displaying loading pixels.
    for window in wm.windows:
        for area in window.screen.areas:
            if area.type == 'VIEW_3D': area.tag_redraw()


def register():
    global _registered
    if not features.LIVE_VIEW:return
    bpy.types.WindowManager.nwo_game_view_show_performance=bpy.props.BoolProperty(
        name='Performance',default=False,options={'SKIP_SAVE'})
    bpy.types.WindowManager.nwo_game_view_fit_panels=bpy.props.BoolProperty(
        name='Fit Within Panels',default=False,options={'SKIP_SAVE'},update=display_updated,
        description='Keep loading and game frames inside the toolbar, sidebar and header; disable to use the full 3D viewport')
    from . import game_view_runtime
    game_view_runtime.register()
    bpy.types.WindowManager.nwo_game_view_import_ai_points=bpy.props.BoolProperty(
        name='Import AI Spawn References',default=False,options={'SKIP_SAVE'},
        description='Import authored AI start points and formation anchors grouped by encounter, squad, fireteam or cell')
    bpy.types.WindowManager.nwo_game_view_import_cubemap_points = bpy.props.BoolProperty(
        name='Import Cubemap Points', default=False, options={'SKIP_SAVE'},
        description='Import the scenario’s cubemap points as editable markers')
    bpy.types.WindowManager.nwo_game_view_sync_objects=bpy.props.BoolProperty(
        name='Sync Scenario Objects',default=True,options={'SKIP_SAVE'},
        description='Reuse matching scenario markers and add missing placements as linked empties, preserving existing Blender edits')
    bpy.types.WindowManager.nwo_game_view_scene_mode=bpy.props.EnumProperty(
        name='Scene',default='CURRENT',options={'SKIP_SAVE'},items=(
            ('CURRENT','Use Current Scene','Keep this asset and add only missing scenario placements'),
            ('NEW','New Live Scene','Create a separate scene of linked scenario empties')))
    bpy.types.WindowManager.nwo_game_view_object_geometry=bpy.props.BoolProperty(
        name='Import Object Geometry',default=False,options={'SKIP_SAVE'},
        description='Attach optional geometry previews to scenario empties; leave off for faster loading')
    bpy.types.WindowManager.nwo_game_view_import_geometry=bpy.props.BoolProperty(
        name='Import Level Geometry',default=False,options={'SKIP_SAVE'},
        description='Import the selected scenario BSP geometry into Blender before launching Game View; leave off for a faster launch')
    bpy.types.WindowManager.nwo_game_view_hide_window=bpy.props.BoolProperty(
        name='Hide Engine Window',default=True,options={'SKIP_SAVE'},update=hidden_updated,
        description='Show Live View only in Blender; use Play Game for keyboard, mouse or Xbox controller input')
    blender_camera = (('BLENDER', 'Editor', 'Navigate and edit from Blender')
                      if features.TAGTEST_LIVE_VIEW_EDITING else ('BLENDER', 'Blender', 'Navigate with the Blender viewport'))
    bpy.types.WindowManager.nwo_game_view_launch_camera=bpy.props.EnumProperty(
        name='Launch Camera',items=(blender_camera,
            ('PLAYER','Player','Follow the current game camera, including cinematics')),default='BLENDER',options={'SKIP_SAVE'})
    hosts = [('TAGTEST', 'TagTest — Gameplay', 'Game simulation with Blender Play Game controls')]
    if features.REACH_SAPIEN_LIVE_VIEW:
        hosts.append(('SAPIEN', 'Sapien — Editing (Reach)', 'Reach editor rendering with colour and depth'))
    bpy.types.WindowManager.nwo_game_view_host=bpy.props.EnumProperty(
        name='Live View Host', default='TAGTEST', options={'SKIP_SAVE'}, items=hosts)
    bpy.types.WindowManager.nwo_game_view_gpu_sharing = bpy.props.BoolProperty(
        name='Direct GPU Sharing (OpenGL)', default=False, options={'SKIP_SAVE'},
        description='Share game colour and depth directly on the GPU. Requires the OpenGL graphics backend and a compatible driver; enable before starting Game View')
    for cls in classes: bpy.utils.register_class(cls)
    from bl_ui.properties_output import RENDER_PT_format
    RENDER_PT_format.COMPAT_ENGINES.add(ENGINE)
    bpy.types.WindowManager.nwo_game_placement = bpy.props.PointerProperty(type=game_view_placement.NWO_GamePlacementProperties)
    bpy.app.handlers.load_pre.append(close_on_file_change)
    bpy.app.handlers.load_post.append(restore_attachment_previews)
    bpy.app.handlers.save_pre.append(prepare_file_save)
    bpy.app.handlers.save_post.append(resume_after_file_save)
    bpy.app.handlers.save_post_fail.append(resume_after_file_save)
    bpy.app.handlers.depsgraph_update_post.append(note_transform_updates)
    for handlers in (bpy.app.handlers.undo_pre, bpy.app.handlers.redo_pre): handlers.append(before_undo)
    for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post): handlers.append(after_undo)
    config = bpy.context.window_manager.keyconfigs.addon
    if config is not None:
        keymap = config.keymaps.new(name='Screen', space_type='EMPTY')
        item = keymap.keymap_items.new('nwo.game_view_render', 'F12', 'PRESS', head=True)
        _keymaps.append((keymap, item))
    if config is not None and CUSTOM_SELECTION:
        keymap = config.keymaps.new(name='3D View', space_type='VIEW_3D')
        item = keymap.keymap_items.new('nwo.game_view_pick', 'LEFTMOUSE', 'CLICK', head=True)
        _keymaps.append((keymap, item))
        item = keymap.keymap_items.new('nwo.game_view_pick', 'LEFTMOUSE', 'CLICK', shift=True, head=True)
        item.properties.extend = True
        _keymaps.append((keymap, item))
    if config is not None and CUSTOM_HIGHLIGHTS:
        keymap = config.keymaps.new(name='Window', space_type='EMPTY')
        for event in ('MOUSEMOVE', 'WINDOW_DEACTIVATE'):
            item = keymap.keymap_items.new('nwo.game_view_hover', event, 'ANY', head=True)
            _keymaps.append((keymap, item))


    _registered=True


def unregister():
    global _registered, _save_view
    if not _registered:return
    _registered=False
    _save_view = None
    from bl_ui.properties_output import RENDER_PT_format
    RENDER_PT_format.COMPAT_ENGINES.discard(ENGINE)
    if hasattr(bpy.types.WindowManager,'nwo_game_view_show_performance'):
        del bpy.types.WindowManager.nwo_game_view_show_performance
    from . import game_view_runtime
    game_view_runtime.unregister()
    from .game_view_launch import cancel_pending, check_hosts, clear_recovery, release_hosts
    clear_recovery()
    cancel_pending(close_host=True)
    stop(close_host=True)
    release_hosts()
    from .game_view_play import reset_controller
    reset_controller()
    for name in ('nwo_game_view_fit_panels','nwo_game_view_hide_window','nwo_game_view_launch_camera','nwo_game_view_host','nwo_game_view_import_geometry',
                 'nwo_game_view_sync_objects','nwo_game_view_scene_mode','nwo_game_view_object_geometry'):
        if hasattr(bpy.types.WindowManager,name):delattr(bpy.types.WindowManager,name)
    if hasattr(bpy.types.WindowManager,'nwo_game_view_import_ai_points'):del bpy.types.WindowManager.nwo_game_view_import_ai_points
    if hasattr(bpy.types.WindowManager, 'nwo_game_view_import_cubemap_points'):
        del bpy.types.WindowManager.nwo_game_view_import_cubemap_points
    if hasattr(bpy.types.WindowManager,'nwo_game_placement'):
        del bpy.types.WindowManager.nwo_game_placement
    if hasattr(bpy.types.WindowManager, 'nwo_game_view_gpu_sharing'):
        del bpy.types.WindowManager.nwo_game_view_gpu_sharing
    for keymap, item in _keymaps: keymap.keymap_items.remove(item)
    _keymaps.clear()
    for timer in (tick, draw_failed, check_hosts):
        if bpy.app.timers.is_registered(timer): bpy.app.timers.unregister(timer)
    if close_on_file_change in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(close_on_file_change)
    if restore_attachment_previews in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(restore_attachment_previews)
    if prepare_file_save in bpy.app.handlers.save_pre:
        bpy.app.handlers.save_pre.remove(prepare_file_save)
    for handlers in (bpy.app.handlers.save_post, bpy.app.handlers.save_post_fail):
        if resume_after_file_save in handlers:
            handlers.remove(resume_after_file_save)
    if note_transform_updates in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(note_transform_updates)
    for handlers in (bpy.app.handlers.undo_pre, bpy.app.handlers.redo_pre):
        if before_undo in handlers: handlers.remove(before_undo)
    for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
        if after_undo in handlers: handlers.remove(after_undo)
    for cls in reversed(classes): bpy.utils.unregister_class(cls)
