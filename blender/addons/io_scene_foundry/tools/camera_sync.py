from dataclasses import dataclass
import math
from pathlib import Path

import bpy
from mathutils import Matrix, Vector

from .. import utils
from ..game.camera_fov import H3_CAMERA_GAMES, observer_hfov_from_render_hfov, render_hfov_from_observer_hfov


CAMERA_SYNC_NAME = utils.CAMERA_SYNC_DEBUG_NAME
CAMERA_SYNC_FILENAME = f"{CAMERA_SYNC_NAME}.txt"
NAMED_CAMERA_GAMES = {'halo2', 'halo3', 'halo3odst'}
SIMPLE_CAMERA_GAMES = {'halo1', 'reach', 'halo4', 'halo2a'}
MIN_FOV = math.radians(1.0)
MAX_FOV = math.radians(150.0)
VECTOR_EPSILON = 1e-6


class CameraSyncError(Exception):
    pass


@dataclass
class CameraState:
    location: Vector
    forward: Vector
    up: Vector
    fov: float


def camera_sync_path() -> Path:
    project_path = utils.get_project_path()
    if not project_path:
        raise CameraSyncError("No valid Halo project is selected")

    return Path(project_path, CAMERA_SYNC_FILENAME)


def camera_sync_game() -> str:
    project = utils.get_project(utils.get_scene_props().scene_project)
    game = project.game if project else None
    if game not in NAMED_CAMERA_GAMES | SIMPLE_CAMERA_GAMES:
        raise CameraSyncError("No supported Halo project is selected")
    return game


def camera_sync_read_path() -> Path:
    """Find the game's latest Foundry save, including map-dependent names.

    save_name in H2/H3/ODST appends the running scenario's name. The game
    may have a different scenario open from Blender, so discover its output
    rather than guessing from the asset or last launched scenario.
    """
    path = camera_sync_path()
    candidates = [path, path.with_name(f"camera_{CAMERA_SYNC_FILENAME}")]
    if camera_sync_game() in NAMED_CAMERA_GAMES:
        candidates.extend(path.parent.glob(f"{CAMERA_SYNC_NAME}_*.txt"))
    candidates = [candidate for candidate in candidates if candidate.is_file()]
    if not candidates:
        _, save_command = camera_sync_commands()
        raise CameraSyncError(f"No camera sync file found in {path.parent}. Save in game with {save_command}")
    return max(candidates, key=lambda candidate: (candidate.stat().st_mtime_ns, candidate.name))


def camera_sync_commands() -> tuple[str, str]:
    """Console commands shared by the operator and the game debug menu."""
    game = camera_sync_game()
    if game in SIMPLE_CAMERA_GAMES:
        return (
            f'(debug_camera_load_simple_name "{CAMERA_SYNC_NAME}")',
            f'(debug_camera_save_simple_name "{CAMERA_SYNC_NAME}")',
        )

    save_command = f'(debug_camera_save_name "{CAMERA_SYNC_NAME}")'
    path = camera_sync_path()
    if not path.is_file():
        # Before the first Blender write, the symmetric named commands can
        # still load a camera saved by the game for its current scenario.
        return f'(debug_camera_load_name "{CAMERA_SYNC_NAME}")', save_command

    # All supported kits have load_text. Embedding the Blender camera avoids
    # having to predict which scenario the old engine will append on load.
    state = state_from_text(path.read_text(encoding="utf-8-sig"))
    values = " ".join(state_to_text(state).split())
    return f'(debug_camera_load_text "{values}")', save_command


def camera_debug_menu_commands() -> list[str]:
    commands = camera_sync_commands()
    names = ("Load Game Camera from Blender", "Save Game Camera for Blender")
    entries = []
    for name, command in zip(names, commands):
        escaped = command.replace('"', '\\"').replace('(', '\\(').replace(')', '\\)')
        entries.append(f'<item type = command name = "Foundry: {name}" variable = "{escaped}">\n')
    return entries


def clamp_fov(fov: float) -> float:
    if not math.isfinite(fov):
        return math.radians(78.0)

    return utils.clamp(fov, MIN_FOV, MAX_FOV)


def format_float(value: float) -> str:
    return f"{value:.6f}"


def format_vector(vector: Vector) -> str:
    return " ".join(format_float(v) for v in vector)


def orthonormalize(forward: Vector, up: Vector) -> tuple[Vector, Vector]:
    if forward.length <= VECTOR_EPSILON:
        raise CameraSyncError("Camera file has an invalid forward vector")
    if up.length <= VECTOR_EPSILON:
        raise CameraSyncError("Camera file has an invalid up vector")

    forward = forward.normalized()
    up = up.normalized()
    right = forward.cross(up)
    if right.length <= VECTOR_EPSILON:
        raise CameraSyncError("Camera file forward and up vectors are parallel")

    right.normalize()
    up = right.cross(forward)
    up.normalize()

    return forward, up


def current_cinematic_anchor(context: bpy.types.Context) -> bpy.types.Object | None:
    scene_nwo = context.scene.nwo
    main_nwo = utils.get_scene_props()
    if scene_nwo.asset_type != 'cinematic' and main_nwo.asset_type != 'cinematic':
        return None

    anchor = scene_nwo.cinematic_anchor
    if anchor is None or not anchor.name:
        return None
    if context.scene.objects.get(anchor.name) is None:
        return None

    return anchor


def remove_cinematic_anchor_offset(context: bpy.types.Context, matrix: Matrix) -> Matrix:
    anchor = current_cinematic_anchor(context)
    if anchor is None:
        return matrix

    return anchor.matrix_world.inverted_safe() @ matrix


def apply_cinematic_anchor_offset(context: bpy.types.Context, matrix: Matrix) -> Matrix:
    anchor = current_cinematic_anchor(context)
    if anchor is None:
        return matrix

    return anchor.matrix_world @ matrix


def state_from_blender_matrix(matrix: Matrix, fov: float) -> CameraState:
    halo_matrix = utils.halo_transform_matrix(matrix)
    rotation = halo_matrix.to_3x3().normalized()
    forward, up = orthonormalize(-rotation.col[2], rotation.col[1])

    return CameraState(
        location=halo_matrix.translation.copy(),
        forward=forward,
        up=up,
        fov=clamp_fov(fov),
    )


def blender_matrix_from_state(state: CameraState) -> Matrix:
    forward, up = orthonormalize(state.forward, state.up)
    right = forward.cross(up)
    right.normalize()
    back = -forward

    halo_matrix = Matrix(
        (
            (right.x, up.x, back.x, state.location.x),
            (right.y, up.y, back.y, state.location.y),
            (right.z, up.z, back.z, state.location.z),
            (0.0, 0.0, 0.0, 1.0),
        )
    )

    matrix = utils.blender_transform_matrix(halo_matrix)
    # Geometry conversion scales the linear part as well as translation.
    # A camera's basis describes direction, so keep it at unit scale.
    result = matrix.to_3x3().normalized().to_4x4()
    result.translation = matrix.translation
    return result


def state_to_text(state: CameraState) -> str:
    return (
        f"{format_vector(state.location)}\n"
        f"{format_vector(state.forward)}\n"
        f"{format_vector(state.up)}\n"
        f"{format_float(clamp_fov(state.fov))}\n"
    )


def state_from_text(text: str) -> CameraState:
    tokens = text.lstrip("\ufeff").split()
    if len(tokens) != 10:
        raise CameraSyncError("Camera file must contain position, forward, up, and FOV values")

    try:
        values = [float(token) for token in tokens]
    except ValueError as error:
        raise CameraSyncError("Camera file contains invalid numeric values") from error

    if any(not math.isfinite(value) for value in values[:10]):
        raise CameraSyncError("Camera file contains non-finite values")

    forward, up = orthonormalize(Vector(values[3:6]), Vector(values[6:9]))
    return CameraState(
        location=Vector(values[:3]),
        forward=forward,
        up=up,
        fov=clamp_fov(values[9]),
    )


def write_camera_state(state: CameraState) -> Path:
    path = camera_sync_path()
    path.write_text(state_to_text(state), encoding="utf-8")
    return path


def read_camera_state(path: Path | None = None) -> CameraState:
    if path is None:
        path = camera_sync_read_path()
    try:
        return state_from_text(path.read_text(encoding="utf-8-sig"))
    except CameraSyncError as error:
        raise CameraSyncError(f"{path.name}: {error}") from error


def viewport_region_3d(context: bpy.types.Context) -> bpy.types.RegionView3D:
    space = context.space_data
    if not space or space.type != 'VIEW_3D' or not space.region_3d:
        raise CameraSyncError("A 3D Viewport must be active for viewport camera sync")

    return space.region_3d


def view_camera(context: bpy.types.Context) -> bpy.types.Object | None:
    """Camera shown by this viewport, including its local camera override."""
    return context.space_data.camera if context.space_data.use_local_camera else context.scene.camera


def resolve_camera_target(context: bpy.types.Context, target: str) -> str:
    if target != 'AUTO':
        return target
    return 'CAMERA' if viewport_region_3d(context).view_perspective == 'CAMERA' else 'VIEWPORT'


def active_view_camera_state(context: bpy.types.Context) -> CameraState:
    if resolve_camera_target(context, 'AUTO') == 'CAMERA':
        return scene_camera_state(context, camera=view_camera(context))
    return viewport_camera_state(context)


def camera_sync_render_aspect(context: bpy.types.Context) -> float:
    """Use the scene's output aspect as the target game display aspect."""
    render = context.scene.render
    width = render.resolution_x * render.pixel_aspect_x
    height = render.resolution_y * render.pixel_aspect_y
    if width <= 0 or height <= 0:
        raise CameraSyncError('Camera sync needs a positive render resolution and pixel aspect')
    return width / height


def viewport_horizontal_gate(context: bpy.types.Context) -> float:
    # Blender's perspective viewport uses a 36 mm sensor and zoom factor 2.
    # Auto sensor fit makes 72 mm the gate along the longer viewport dimension.
    region = context.region if context.region and context.region.type == 'WINDOW' else next(
        (region for region in context.area.regions if region.type == 'WINDOW'), None)
    if region is None or region.width <= 0 or region.height <= 0:
        raise CameraSyncError('Camera sync needs a visible 3D Viewport window region')
    return 72.0 * min(1.0, region.width / region.height)


def game_fov_from_blender(context: bpy.types.Context, hfov: float) -> float:
    if camera_sync_game() not in H3_CAMERA_GAMES:
        return clamp_fov(hfov)
    try:
        return clamp_fov(observer_hfov_from_render_hfov(hfov, camera_sync_render_aspect(context)))
    except ValueError as error:
        raise CameraSyncError(str(error)) from error


def blender_fov_from_game(context: bpy.types.Context, hfov: float) -> float:
    if camera_sync_game() not in H3_CAMERA_GAMES:
        return clamp_fov(hfov)
    return render_hfov_from_observer_hfov(hfov, camera_sync_render_aspect(context))


def viewport_fov(context: bpy.types.Context) -> float:
    lens = max(context.space_data.lens, VECTOR_EPSILON)
    if camera_sync_game() in H3_CAMERA_GAMES:
        region_3d = viewport_region_3d(context)
        if region_3d.is_perspective:
            # Includes viewport aspect and camera-view zoom when writing that view.
            region_3d.update()
            x_scale = abs(region_3d.window_matrix[0][0])
            if not math.isfinite(x_scale) or x_scale <= 0:
                raise CameraSyncError('The viewport has no valid perspective projection')
            hfov = 2.0 * math.atan(1.0 / x_scale)
        else:
            hfov = 2.0 * math.atan(viewport_horizontal_gate(context) / (2.0 * lens))
        return game_fov_from_blender(context, hfov)
    sensor_width = 36.0 if utils.is_corinth(context) else 74.0
    return clamp_fov(2.0 * math.atan(sensor_width / (2.0 * lens)))


def set_viewport_fov(context: bpy.types.Context, fov: float):
    if camera_sync_game() in H3_CAMERA_GAMES:
        hfov = blender_fov_from_game(context, fov)
        context.space_data.lens = viewport_horizontal_gate(context) / (2.0 * math.tan(hfov / 2.0))
        return
    sensor_width = 36.0 if utils.is_corinth(context) else 74.0
    context.space_data.lens = sensor_width / (2.0 * math.tan(clamp_fov(fov) / 2.0))


def viewport_camera_state(context: bpy.types.Context) -> CameraState:
    region_3d = viewport_region_3d(context)
    region_3d.update()
    matrix = remove_cinematic_anchor_offset(context, region_3d.view_matrix.inverted_safe())
    return state_from_blender_matrix(matrix, viewport_fov(context))


def scene_camera_state(context: bpy.types.Context, *, camera=None) -> CameraState:
    if camera is None:
        camera = context.scene.camera
    if not camera:
        raise CameraSyncError("Scene has no active camera")
    if camera.data.type != 'PERSP' or camera.data.shift_x or camera.data.shift_y:
        raise CameraSyncError('Camera sync requires a perspective camera without lens shift')

    matrix = remove_cinematic_anchor_offset(context, camera.matrix_world)
    fov = camera.data.angle
    if camera_sync_game() in H3_CAMERA_GAMES:
        corners = camera.data.view_frame(scene=context.scene)
        width = (max(v.x for v in corners) - min(v.x for v in corners)) / abs(corners[0].z)
        fov = game_fov_from_blender(context, 2.0 * math.atan(width / 2.0))
    return state_from_blender_matrix(matrix, fov)


def write_viewport_camera(context: bpy.types.Context) -> Path:
    return write_camera_state(viewport_camera_state(context))


def write_scene_camera(context: bpy.types.Context) -> Path:
    return write_camera_state(scene_camera_state(context))


def apply_to_viewport(context: bpy.types.Context, state: CameraState):
    region_3d = viewport_region_3d(context)
    matrix = apply_cinematic_anchor_offset(context, blender_matrix_from_state(state))

    region_3d.view_perspective = 'PERSP'
    try:
        region_3d.view_matrix = matrix.inverted_safe()
    except Exception:
        region_3d.view_location = matrix.translation
        region_3d.view_rotation = matrix.to_quaternion()
        region_3d.view_distance = 0.0

    set_viewport_fov(context, state.fov)
    region_3d.update()
    if context.area:
        context.area.tag_redraw()


def apply_to_scene_camera(context: bpy.types.Context, state: CameraState, *, camera=None):
    if camera is None:
        camera = context.scene.camera
    if not camera:
        name = "Game Camera"
        camera_data = bpy.data.cameras.new(name)
        camera = bpy.data.objects.new(name, camera_data)
        context.scene.collection.objects.link(camera)
        context.scene.camera = camera

    camera.matrix_world = apply_cinematic_anchor_offset(context, blender_matrix_from_state(state))
    camera.data.type = 'PERSP'
    camera.data.shift_x = camera.data.shift_y = 0.0
    if camera_sync_game() in H3_CAMERA_GAMES:
        hfov = blender_fov_from_game(context, state.fov)
        camera.data.sensor_fit = 'HORIZONTAL'
        camera.data.lens = camera.data.sensor_width / (2.0 * math.tan(hfov / 2.0))
    else:
        camera.data.angle = state.fov


def read_to_viewport(context: bpy.types.Context):
    path = camera_sync_read_path()
    apply_to_viewport(context, read_camera_state(path))
    return path


def read_to_scene_camera(context: bpy.types.Context):
    path = camera_sync_read_path()
    apply_to_scene_camera(context, read_camera_state(path))
    return path


def update_camera_debug_menu() -> bool:
    camera_sync_game()
    utils.update_debug_menu(update_type=utils.DebugMenuType.CAMERA)
    return True


class NWO_OT_CameraSync(bpy.types.Operator):
    bl_idname = "nwo.camera_sync"
    bl_label = "Camera Sync"
    bl_description = "Reads and writes cameras between Blender and the game. For Halo 3/ODST, match the game display to the scene render aspect. Writing to Halo 4 Sapien puts the camera at the world origin"
    bl_options = {'REGISTER'}

    mode: bpy.props.EnumProperty(
        items=[
            ("WRITE_VIEWPORT", "Write Viewport", ""),
            ("WRITE_CAMERA", "Write Camera", ""),
            ("READ_VIEWPORT", "Read Viewport", ""),
            ("READ_CAMERA", "Read Camera", ""),
            ("UPDATE_DEBUG_MENU", "Update Debug Menu", ""),
        ],
        default="WRITE_VIEWPORT",
        options={'SKIP_SAVE'},
    )

    @classmethod
    def poll(cls, context):
        return utils.current_project_valid()

    def execute(self, context):
        try:
            match self.mode:
                case "WRITE_VIEWPORT":
                    path = write_viewport_camera(context)
                    update_camera_debug_menu()
                    self.report({'INFO'}, f"Wrote viewport camera to {path}. Run debug_menu_rebuild in game")
                case "WRITE_CAMERA":
                    path = write_scene_camera(context)
                    update_camera_debug_menu()
                    self.report({'INFO'}, f"Wrote scene camera to {path}. Run debug_menu_rebuild in game")
                case "READ_VIEWPORT":
                    path = read_to_viewport(context)
                    update_camera_debug_menu()
                    self.report({'INFO'}, f"Read {path.name} into viewport")
                case "READ_CAMERA":
                    path = read_to_scene_camera(context)
                    update_camera_debug_menu()
                    self.report({'INFO'}, f"Read {path.name} into scene camera")
                case "UPDATE_DEBUG_MENU":
                    update_camera_debug_menu()
                    self.report({'INFO'}, "Updated camera sync debug menu entries. Run debug_menu_rebuild in game")
                case _:
                    raise CameraSyncError(f"Unknown camera sync mode: {self.mode}")
        except CameraSyncError as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}
        except OSError as error:
            self.report({'WARNING'}, f"Camera sync file error: {error}")
            return {'CANCELLED'}

        return {'FINISHED'}

    @classmethod
    def description(cls, context, properties) -> str:
        match properties.mode:
            case "WRITE_VIEWPORT":
                return f"Write the current Blender viewport to {CAMERA_SYNC_FILENAME}"
            case "WRITE_CAMERA":
                return f"Write the active Blender camera to {CAMERA_SYNC_FILENAME}"
            case "READ_VIEWPORT":
                return "Move the Blender viewport to the most recent Foundry camera saved by the game"
            case "READ_CAMERA":
                return "Move the Blender camera to the most recent Foundry camera saved by the game"
            case "UPDATE_DEBUG_MENU":
                return "Create camera load/save debug menu entries, then run debug_menu_rebuild in game"

        return cls.bl_description
