"""Quick-command menus and screenshot references for the live HaloScript panel."""
from dataclasses import dataclass
from pathlib import Path
import math

import bpy
from mathutils import Vector

from .. import remote_quick, utils

_destination_cache = {}
_destination_ids = {}
_empty_destinations = [('NONE', 'Select a scenario tag', '', 0, 0)]


def destination_items(operator, context):
    try:
        session = _haloscript()._selected(context)
        root = utils.get_tags_path()
        source = operator.scenario.strip()
        if not source:
            return _empty_destinations
        path = (Path(root) / source.strip('"')).resolve()
        key = (str(Path(root).resolve()), str(path), session.protocol.game, path.stat().st_mtime_ns)
        if key not in _destination_cache:
            rows = remote_quick.read_destinations(root, source, session.protocol.game)
            _destination_cache[key] = _empty_destinations + [
                (value, label, '', 0, _destination_ids.setdefault(key[:3] + (value,), len(_destination_ids) + 1))
                for value, label in rows]
        operator._destination_error = ''
        return _destination_cache[key] or _empty_destinations
    except Exception as exc:
        operator._destination_error = str(exc)
        return _empty_destinations


class NWO_HaloScriptQuickProperties(bpy.types.PropertyGroup):
    speed: bpy.props.FloatProperty(name='Game Speed', default=1.0, min=0.0, max=10.0,
        subtype='FACTOR', precision=2, options={'SKIP_SAVE'},
        description='Simulation speed factor; zero pauses, one is normal. Click Apply to send')
    gravity: bpy.props.FloatProperty(name='Gravity', default=1.0, min=0.0, soft_max=10.0,
        subtype='FACTOR', precision=2, options={'SKIP_SAVE'},
        description='Gravity relative to normal Halo gravity; click Apply to send')
    import_screenshot: bpy.props.BoolProperty(name='Import into Blender', default=False, options={'SKIP_SAVE'},
        description='Create an image reference aligned to the current view, or active camera when looking through it')
    screenshot_path: bpy.props.StringProperty(name='Last Screenshot', subtype='FILE_PATH', options={'SKIP_SAVE'})


@dataclass
class ImagePlacement:
    scene: object
    matrix: object
    width: float
    height: float


def capture_placement(context):
    """Snapshot Blender coordinates/projection now, before asynchronous capture."""
    space = context.space_data
    if space is None or space.type != 'VIEW_3D' or space.region_3d is None:
        raise ValueError('Use a 3D View to import a screenshot reference')
    view = space.region_3d
    if view.view_perspective == 'CAMERA':
        camera = space.camera if space.use_local_camera else context.scene.camera
        if camera is None or camera.type != 'CAMERA':
            raise ValueError('The active view needs a camera')
        camera = camera.evaluated_get(context.evaluated_depsgraph_get())
        if camera.data.type not in {'PERSP', 'ORTHO'}:
            raise ValueError('Screenshot references need a perspective or orthographic camera')
        matrix = camera.matrix_world.copy()
        corners = camera.data.view_frame(scene=context.scene)
        perspective = camera.data.type == 'PERSP'
        distance = max(10.0, camera.data.clip_start * 2)
    else:
        if bpy.app.background:
            raise ValueError('Viewport screenshot import needs an interactive Blender view')
        view.update()
        matrix = view.view_matrix.inverted()
        projection = view.window_matrix.inverted()
        corners = []
        for x, y in ((-1, -1), (-1, 1), (1, -1), (1, 1)):
            corner = projection @ Vector((x, y, 0.0, 1.0))
            if abs(corner.w) < 1e-8:
                raise ValueError('The view projection cannot place an image')
            corners.append(corner.xyz / corner.w)
        perspective = view.is_perspective
        distance = max(view.view_distance, space.clip_start * 2, 1.0)
    # Camera object scale should not scale the reference image or its distance.
    rotation = matrix.to_quaternion().to_matrix().to_4x4()
    rotation.translation = matrix.translation
    points = [v * (distance / -v.z) if perspective else Vector((v.x, v.y, -distance)) for v in corners]
    xmin, xmax = min(v.x for v in points), max(v.x for v in points)
    ymin, ymax = min(v.y for v in points), max(v.y for v in points)
    width, height = xmax - xmin, ymax - ymin
    if not all(math.isfinite(v) and v > 0 for v in (width, height)):
        raise ValueError('The view has an invalid image frame')
    center = rotation @ Vector(((xmin + xmax) / 2, (ymin + ymax) / 2, -distance))
    rotation.translation = center
    return ImagePlacement(context.scene, rotation, width, height)


def import_screenshot(path, placement):
    """Create a packed reference; preserve aspect ratio and the captured view."""
    if not any(scene == placement.scene for scene in bpy.data.scenes):
        raise ValueError('The original scene was removed; the screenshot remains saved on disk')
    image = bpy.data.images.load(str(path), check_existing=False)
    obj = None
    try:
        width, height = image.size
        if not image.has_data or width <= 0 or height <= 0:
            raise ValueError('Blender could not decode the screenshot')
        image.pack()
        obj = bpy.data.objects.new('Halo Screenshot', None)
        obj.empty_display_type = 'IMAGE'
        obj.data = image
        obj.empty_image_depth = 'DEFAULT'
        obj.empty_image_side = 'DOUBLE_SIDED'
        obj.empty_image_offset = (-0.5, -0.5)
        obj.empty_display_size = max(width, height) * min(placement.width / width, placement.height / height)
        obj.matrix_world = placement.matrix
        obj.hide_render = True
        if hasattr(obj, 'nwo'):
            obj.nwo.export_this = False
        placement.scene.collection.objects.link(obj)
        return obj
    except Exception:
        if obj is not None:
            bpy.data.objects.remove(obj, do_unlink=True)
        bpy.data.images.remove(image)
        raise


def _haloscript():
    from . import haloscript
    return haloscript


def menu_draw(layout, context, group):
    hs = _haloscript()
    try:
        session = hs._selected(context)
    except (OSError, ValueError):
        layout.label(text='Select a launched tool')
        return
    layout.enabled = session.info().state == 'connected' and not hs._busy(session.pid)
    layout.operator_context = 'INVOKE_DEFAULT'
    for action, label, _ in remote_quick.ACTION_ITEMS:
        category = remote_quick.COMMANDS[action].group if action in remote_quick.COMMANDS else remote_quick.SPECIAL[action][1]
        if category == group and remote_quick.available(session.protocol.game, action):
            layout.operator('nwo.haloscript_quick_action', text=label).action = action


class NWO_MT_HaloScriptQuickCamera(bpy.types.Menu):
    bl_label = 'Camera'

    def draw(self, context):
        menu_draw(self.layout, context, 'CAMERA')


class NWO_MT_HaloScriptQuickGameplay(bpy.types.Menu):
    bl_label = 'Gameplay'

    def draw(self, context):
        menu_draw(self.layout, context, 'GAMEPLAY')


class NWO_MT_HaloScriptQuickDisplay(bpy.types.Menu):
    bl_label = 'Debug Display'

    def draw(self, context):
        menu_draw(self.layout, context, 'DISPLAY')


class NWO_MT_HaloScriptQuickScenario(bpy.types.Menu):
    bl_label = 'Scenario'

    def draw(self, context):
        menu_draw(self.layout, context, 'SCENARIO')


def draw(layout, context, session, busy):
    props = context.window_manager.nwo_haloscript.quick
    controls = layout.column()
    controls.enabled = session is not None and session.info().state == 'connected' and not busy
    for prop, action in (('speed', 'SPEED'), ('gravity', 'GRAVITY')):
        row = controls.row(align=True)
        row.prop(props, prop)
        row.operator('nwo.haloscript_quick_action', text='Apply').action = action
    grid = controls.grid_flow(columns=2, align=True)
    for menu in menu_classes:
        grid.menu(menu.__name__)
    controls.separator()
    controls.prop(props, 'import_screenshot')
    controls.operator('nwo.haloscript_quick_action', text='Take Screenshot', icon='RENDER_STILL').action = 'SCREENSHOT'
    if props.screenshot_path:
        layout.prop(props, 'screenshot_path', text='Last Capture')


def default_scenario():
    asset = utils.get_scene_props()
    if asset.asset_type == 'scenario' and asset.sidecar_path:
        directory = Path(asset.parent_asset if asset.is_child_asset else utils.get_asset_path())
        return str(directory / (directory.name + '.scenario'))
    return ''


property_classes = (NWO_HaloScriptQuickProperties,)
menu_classes = (NWO_MT_HaloScriptQuickCamera, NWO_MT_HaloScriptQuickGameplay,
                NWO_MT_HaloScriptQuickDisplay, NWO_MT_HaloScriptQuickScenario)


def clear():
    _destination_cache.clear()
    _destination_ids.clear()
