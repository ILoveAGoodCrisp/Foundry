"""Scenario and quick-command panels, menus, and screenshot references."""
from dataclasses import dataclass
from pathlib import Path
import math

import bpy
from mathutils import Vector

from ..game import remote_quick
from .. import utils
from . import haloscript_toggle

_destination_cache = {}
_destination_ids = {}
_empty_destinations = [('NONE', 'Select a BSP / zone set', '', 0, 0)]
_squad_cache = {}
_squad_ids = {}
_empty_squads = [('NONE', 'Select an AI squad', '', 0, 0)]
_live_updates = {}


def ai_scenario(props, session):
    # The Scenario panel can point at a map that has not been loaded yet.
    # AI selection always follows the running map, in every supported game.
    return remote_quick.loaded_scenario(utils.get_tags_path(), session)


def squad_items(props, context):
    try:
        session = _haloscript()._selected(context)
        root = Path(utils.get_tags_path()).resolve()
        source = ai_scenario(props, session)
        path = root / remote_quick.scenario_tag(root, source)
        binding = (session, session.info().connections, str(root), str(path), session.protocol.game)
        key = binding + (path.stat().st_mtime_ns,)
        if key not in _squad_cache:
            names = remote_quick.read_squads(root, source, session.protocol.game)
            _squad_cache[key] = _empty_squads + [
                (name, name, 'Select this squad in the game AI debugger', 0,
                 _squad_ids.setdefault(binding + (name,), len(_squad_ids) + 1)) for name in names]
        props.squad_error = '' if len(_squad_cache[key]) > 1 else 'This scenario has no named AI squads'
        props.squad_source = source
        return _squad_cache[key]
    except Exception as exc:
        props.squad_error, props.squad_source = str(exc), ''
        return _empty_squads


def _get_squad(self):
    selected = self.get('_squad', 0)
    return selected if any(item[4] == selected for item in squad_items(self, bpy.context)) else 0


def _set_squad(self, value):
    self['_squad'] = value


def _destination_error(owner, message):
    if hasattr(owner, 'destination_error'):
        owner.destination_error = message
    else:
        owner._destination_error = message


def destination_items(operator, context):
    try:
        session = _haloscript()._selected(context)
        root = utils.get_tags_path()
        if hasattr(operator, 'scenario_tags_root'):
            source = panel_scenario(operator, session)
        else:
            source = operator.scenario.strip() or remote_quick.loaded_scenario(root, session)
        path = (Path(root) / source.strip('"')).resolve()
        key = (str(Path(root).resolve()), str(path), session.protocol.game, path.stat().st_mtime_ns)
        if key not in _destination_cache:
            rows = remote_quick.read_destinations(root, source, session.protocol.game)
            _destination_cache[key] = _empty_destinations + [
                (value, label, '', 0, _destination_ids.setdefault(key[:3] + (value,), len(_destination_ids) + 1))
                for value, label in rows]
        _destination_error(operator, '')
        return _destination_cache[key] or _empty_destinations
    except Exception as exc:
        _destination_error(operator, str(exc))
        return _empty_destinations


def _scenario_updated(self, context):
    self.destination = 'NONE'
    self.destination_error = ''
    self.scenario_tags_root = str(Path(utils.get_tags_path()).resolve()) if self.scenario.strip() else ''


def _get_destination(self):
    selected = self.get('_destination', 0)
    return selected if any(item[4] == selected for item in destination_items(self, bpy.context)) else 0


def _set_destination(self, value):
    self['_destination'] = value


def panel_scenario(props, session=None):
    root = str(Path(utils.get_tags_path()).resolve())
    if props.scenario.strip() and props.scenario_tags_root and props.scenario_tags_root.casefold() != root.casefold():
        raise ValueError('Choose a scenario tag for the current project')
    if props.scenario.strip():
        return props.scenario
    session = session if session is not None else _haloscript()._selected(bpy.context)
    return remote_quick.loaded_scenario(root, session)


def _live_error(context, session, label, error):
    props = context.window_manager.nwo_haloscript
    props.result = f'Could not update {label}: {error}'[:1024]
    props.result_session = str(session.pid)


def queue_live_update(session, key, expression, label, *, completed=None):
    submit = session._submit_latest_operation if callable(expression) else session._submit_latest
    future = submit(key, expression)
    watch_live_update(session, key, future, label, completed=completed)
    return future


def watch_live_update(session, key, future, label, *, completed=None):
    _live_updates[session, key] = session.info().connections, future, label, completed


def _update_factor(props, context, name, *, action=None):
    # Apply edits from the sliders. Scripted property assignments can still
    # stage a value for the explicit quick command.
    if getattr(context, 'haloscript_live_factors', None) != props:
        return
    try:
        session = _haloscript()._selected(context)
    except (OSError, ValueError):
        return
    info = session.info()
    if info.state != 'connected':
        return
    try:
        action = action or name.upper()
        expression = remote_quick.command(session.protocol.game, action, factor=getattr(props, name))
        queue_live_update(session, action, expression, name.replace('_', ' '))
    except (OSError, ValueError, RuntimeError) as exc:
        _live_error(context, session, name, exc)


def sync_live(context):
    for (session, key), (connections, future, label, completed) in tuple(_live_updates.items()):
        if not future.done():
            continue
        del _live_updates[session, key]
        if future.cancelled():
            continue
        try:
            selected = _haloscript()._selected(context)
        except (OSError, ValueError):
            continue
        if selected is session and session.info().connections == connections:
            try:
                result = future.result()
                if completed is not None:
                    completed(context, result)
            except Exception as exc:
                _live_error(context, session, label, exc)


class NWO_HaloScriptQuickProperties(bpy.types.PropertyGroup):
    squad: bpy.props.EnumProperty(name='AI Squad', items=squad_items,
        get=_get_squad, set=_set_squad, options={'SKIP_SAVE'})
    squad_error: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    squad_source: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    scenario_tags_root: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    scenario: bpy.props.StringProperty(name='Scenario Tag', update=_scenario_updated,
        options={'SKIP_SAVE'}, description='Scenario tag to import, load or switch zones in; leave blank to use the scenario loaded in the selected tool where detection is supported')
    destination: bpy.props.EnumProperty(name='BSP / Zone Set', items=destination_items,
        get=_get_destination, set=_set_destination, options={'SKIP_SAVE'})
    destination_error: bpy.props.StringProperty(options={'SKIP_SAVE'})
    difficulty: bpy.props.EnumProperty(name='Difficulty', default='normal', options={'SKIP_SAVE'},
        items=tuple((name, name.title(), '') for name in remote_quick.DIFFICULTIES))
    coop_players: bpy.props.IntProperty(name='Players', default=1, min=1, max=4, options={'SKIP_SAVE'},
        description='Cooperative player count for the next scenario launch')
    insertion_point: bpy.props.IntProperty(name='Insertion Point', default=0, min=0, max=32767, options={'SKIP_SAVE'},
        description='Insertion point index to apply when loading the scenario; Set also changes it in the running game')
    speed: bpy.props.FloatProperty(name='Game Speed', default=1.0, min=0.0, max=10.0,
        subtype='FACTOR', precision=2, options={'SKIP_SAVE'},
        update=lambda self, context: _update_factor(self, context, 'speed'),
        description='Adjust game speed live. Zero pauses the game and one is normal speed')
    gravity: bpy.props.FloatProperty(name='Gravity', default=1.0, min=0.0, soft_max=10.0,
        subtype='FACTOR', precision=2, options={'SKIP_SAVE'},
        update=lambda self, context: _update_factor(self, context, 'gravity'),
        description='Adjust gravity live. One is normal gravity')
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
    entries = {action: label for action, label, _ in remote_quick.ACTION_ITEMS}
    actions = remote_quick.CHEAT_ACTIONS if group == 'CHEATS' else entries
    toggles = False
    for action in actions:
        label = entries[action]
        category = remote_quick.COMMANDS[action].group if action in remote_quick.COMMANDS else remote_quick.SPECIAL[action][1]
        if (group == 'CHEATS' or category == group) and remote_quick.available(session.protocol.game, action):
            if group == 'CHEATS' and label.startswith('Toggle ') and not toggles:
                layout.separator()
                toggles = True
            if action in {'COLLISION', 'PHYSICS'}:
                haloscript_toggle.draw(layout, context, 'OBJECT:' + action, label.removeprefix('Toggle '), session)
            else:
                _action(layout, session.protocol.game, action)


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


class NWO_MT_HaloScriptQuickCheats(bpy.types.Menu):
    bl_label = 'Cheats'

    def draw(self, context):
        menu_draw(self.layout, context, 'CHEATS')


def _game(session):
    project = utils.get_project()
    return session.protocol.game if session is not None else project.game if project else None


def _controls(layout, session, busy):
    controls = layout.column(align=True)
    controls.enabled = session is not None and session.info().state == 'connected' and not busy
    controls.operator_context = 'INVOKE_DEFAULT'
    return controls


def _action(layout, game, action, *, text=None, panel_settings=False):
    if not remote_quick.available(game, action):
        return None
    label = next(label for key, label, _ in remote_quick.ACTION_ITEMS if key == action)
    if remote_quick.toggle_read(game, action) is not None:
        haloscript_toggle.draw(layout, bpy.context, 'QUICK:' + action,
                              (text if text is not None else label).removeprefix('Toggle '))
        return None
    operator = layout.operator('nwo.haloscript_quick_action', text=text if text is not None else label)
    operator.action = action
    operator.use_panel_settings = panel_settings
    return operator


_sections_actions = {
    'Checkpoints': ('SAVE', 'SAVE_CANCEL', 'REVERT', 'SAFE_TO_SAVE', 'SAVE_IN_PROGRESS', 'SAVE_IMMEDIATE', 'SAVE_QUIT'),
    'Map': ('RESTART', 'RESTART_RANDOM', 'BREAKABLES', 'DIFFICULTY_CURRENT'),
    'Mission State': ('MISSION_WIN', 'MISSION_LOSE', 'MISSION_CLEAR_LOSS'),
    'Scripting': ('SCRIPT_DEBUG', 'SCRIPT_DEBUG_ON', 'SCRIPT_DEBUG_OFF', 'SCRIPT_GLOBALS_ON', 'SCRIPT_GLOBALS_OFF', 'SCRIPT_RECOMPILE'),
    'Content Source': ('SCENARIO_CONTENT_DEBUG', 'CONTENT_RELOAD', 'CONTENT_LOCAL', 'CONTENT_CONTENT', 'CONTENT_CLEAR'),
    'AI Actions': ('IGNORE', 'ACKNOWLEDGE', 'AI_GRENADES_ON', 'AI_GRENADES_OFF', 'AI_DIALOGUE_ON', 'AI_DIALOGUE_OFF', 'AI_ERASE'),
    'HUD & View': ('HUD_ON', 'HUD_OFF', 'FIRST_PERSON', 'WIREFRAME'),
    'Rendering': ('LIGHTS_ON', 'LIGHTS_OFF', 'RENDER_STRUCTURE', 'RENDER_INSTANCES', 'RENDER_SKY',
                  'RENDER_SCREEN_EFFECTS', 'SCREEN_EFFECTS_DEBUG'),
    'World Physics': ('COLLISION_RAYS', 'COLLISION_FEATURES', 'COLLISION_HIT_FACE', 'PHYSICS_DEBUG', 'HAVOK_STATS'),
    'Collision Filters': tuple(key for key, _, _ in remote_quick.REACH_COLLISION_FILTERS),
    'Set Dressing': remote_quick.SET_DRESSING_DIAGNOSTICS,
    'Audio': (*remote_quick.AUDIO_DIAGNOSTICS, *remote_quick.AUDIO_FILTER_ACTIONS),
    'Audio Mix': remote_quick.AUDIO_MIX_DIAGNOSTICS,
    **remote_quick.BSP_DIAGNOSTICS,
    'Cheat Actions': tuple(action for action in remote_quick.CHEAT_ACTIONS
        if 'CAMOUFLAGE' not in action and not any(remote_quick.toggle_read(game, action) for game in remote_quick.GAMES)),
    'Camouflage': tuple(action for action in remote_quick.CHEAT_ACTIONS if 'CAMOUFLAGE' in action),
    'Game Camera': (*remote_quick.CAMERA_MODE_ACTIONS, 'TELEPORT'),
    **remote_quick.AI_DIAGNOSTICS,
}
_section_menu_names = {title: 'NWO_MT_HaloScriptActions' + ''.join(c for c in title if c.isalnum())
                       for title in _sections_actions}
_section_descriptions = {
    'Checkpoints': 'Save or restore a checkpoint and check save status',
    'Map': 'Restart the map, reset breakables or check difficulty',
    'Mission State': 'Test mission success and failure',
    'Scripting': 'Debug or recompile scenario scripts',
    'Content Source': 'Choose where the game loads scenario tags from',
    'AI Actions': 'Change how AI interacts with players',
    'HUD & View': 'Change the HUD and first-person view',
    'Rendering': 'Show or hide lights, level geometry, sky and screen effects',
    'World Physics': 'Inspect physics and collision in the level',
    'Collision Filters': 'Choose what the collision query debugger tests',
    'Set Dressing': 'Inspect decorator bounds and control set dressing visibility',
    'Audio': 'Inspect acoustic sectors, active sounds, listeners and reverb',
    'Audio Mix': 'Inspect speaker levels, sound channel usage and mixing in the running editor',
    'Cheat Actions': 'Run one-off cheats in the game',
    'Camouflage': 'Give or remove active camouflage',
    'Game Camera': 'Switch game cameras or move the player to the camera',
    'BSP Seams': 'Inspect seam edges and triangles between BSPs',
    'Portals & Visibility': 'Inspect portals, clusters and visibility in the level',
    'Instanced Geometry': 'Inspect placed instances and their collision and bounds',
    'Actors & Behavior': 'Inspect actor state, orders and behaviour',
    'Paths & Movement': 'Show AI paths, destinations and obstacles',
    'Perception & Targets': 'Inspect AI sight, hearing and targets',
    'Combat & Firing': 'Show firing positions, aiming and combat ranges',
    'Navigation & Hints': 'Show AI navigation sectors, links and hints',
    'Pathfinding Errors': 'Inspect sector geometry errors and suspect links',
    'Mission AI': 'Inspect squad patrols, formations and Thespian performances',
}
_section_labels = {
    'Portals & Visibility': 'Visibility', 'Instanced Geometry': 'Instances',
    'Actors & Behavior': 'Actors', 'Paths & Movement': 'Paths', 'Perception & Targets': 'Perception',
    'Combat & Firing': 'Combat', 'Navigation & Hints': 'Navigation',
}
_camera_labels = {'CAMERA_OFF': 'Player', 'CAMERA_THIRD_PERSON': '3rd Person'}


def _sections(layout, game, sections):
    grid = layout.grid_flow(columns=2, align=True)
    for title in sections:
        actions = _sections_actions[title]
        actions = [action for action in actions if remote_quick.available(game, action)]
        if actions:
            grid.menu(_section_menu_names[title], text=_section_labels.get(title, title))


class _ActionsMenu:
    def draw(self, context):
        hs = _haloscript()
        try:
            session = hs._selected(context)
        except (OSError, ValueError):
            self.layout.label(text='Select a launched tool')
            return
        controls = _controls(self.layout, session, hs._busy(session.pid))
        for action in _sections_actions[self.bl_label]:
            _action(controls, session.protocol.game, action)


def draw_simulation(layout, context, *, include_gravity=True):
    props = context.window_manager.nwo_haloscript.quick
    sliders = layout.column(align=True)
    sliders.context_pointer_set('haloscript_live_factors', props)
    sliders.prop(props, 'speed', text='Speed', slider=True)
    if include_gravity:
        sliders.prop(props, 'gravity', slider=True)


def draw_quick_commands(layout, context, game, *, session=None):
    from . import game_view
    _action(layout, game, 'DEBUGGING')
    _action(layout, game, 'RUN_GAME_SCRIPTS')
    row = layout.row(align=True)
    for action in ('PAUSE', 'RESUME'):
        _action(row, game, action)
    draw_simulation(layout, context, include_gravity=False)
    layout.separator()
    row = layout.row(align=True)
    for action in remote_quick.CAMERA_MODE_ACTIONS:
        _action(row, game, action, text=_camera_labels.get(action))
    _action(layout, game, 'TELEPORT')
    game_view.draw_follow_toggle(layout, context, session)
    layout.separator()
    for actions in (('SAVE', 'REVERT'), ('CORE_SAVE', 'CORE_LOAD')):
        row = layout.row(align=True)
        for action in actions:
            _action(row, game, action, text='Revert' if action == 'REVERT' else None)
    row = layout.row(align=True)
    _action(row, game, 'RESTART', text='Map Reset')
    _action(row, game, 'RESTART_RANDOM', text='New Seed')


class NWO_MT_HaloScriptQuickCommands(bpy.types.Menu):
    bl_label = 'Quick Commands'
    bl_description = 'Open shortcuts for simulation, cameras, checkpoints and map reset'

    def draw(self, context):
        hs = _haloscript()
        try:
            session = hs._selected(context)
        except (OSError, ValueError):
            self.layout.label(text='Select a launched tool')
            return
        controls = _controls(self.layout, session, hs._busy(session.pid))
        draw_quick_commands(controls, context, session.protocol.game, session=session)


def draw(layout, context, session, busy):
    box = layout.box()
    box.label(text='Quick Commands', icon='CONSOLE')
    draw_quick_commands(_controls(box, session, busy), context, _game(session), session=session)


class NWO_OT_HaloScriptBrowseScenario(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_browse_scenario'
    bl_label = 'Choose Scenario Tag'
    bl_description = 'Browse the project’s tags folder for a scenario'
    bl_options = {'INTERNAL'}
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(default='*.scenario', options={'HIDDEN'})

    def invoke(self, context, event):
        self.filepath = str(Path(utils.get_tags_path())) + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            source = remote_quick.scenario_tag(utils.get_tags_path(), self.filepath)
        except (OSError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        context.window_manager.nwo_haloscript.quick.scenario = source
        _scenario_updated(context.window_manager.nwo_haloscript.quick, context)
        return {'FINISHED'}


class NWO_OT_HaloScriptScenarioUseAsset(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_scenario_use_asset'
    bl_label = 'Use Current Scenario Asset'
    bl_description = 'Use the current scenario asset as the scenario tag selection'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        source = default_scenario()
        if not source:
            self.report({'ERROR'}, 'Open a scenario asset or browse to a scenario tag')
            return {'CANCELLED'}
        context.window_manager.nwo_haloscript.quick.scenario = source
        _scenario_updated(context.window_manager.nwo_haloscript.quick, context)
        return {'FINISHED'}


class NWO_OT_HaloScriptImportScenario(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_import_scenario'
    bl_label = 'Import Scenario'
    bl_description = 'Open Blender import options for the selected scenario tag, or the loaded scenario when the tag field is empty'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return (context.scene is not None and utils.poll_project(cls)
                and not getattr(utils.get_scene_props(), 'export_in_progress', False))

    def execute(self, context):
        try:
            root = Path(utils.get_tags_path()).resolve()
            source = panel_scenario(context.window_manager.nwo_haloscript.quick)
            path = root / remote_quick.scenario_tag(root, source)
            result = bpy.ops.nwo.import_from_drop('INVOKE_DEFAULT', filepath=str(path), from_file_browser=True)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'CANCELLED'} if 'CANCELLED' in result else {'FINISHED'}


def draw_scenario(layout, context, session, busy):
    props = context.window_manager.nwo_haloscript.quick
    game = _game(session)
    box = layout.box()
    box.label(text='Scenario Tag')
    box = box.column(align=True)
    row = box.row(align=True)
    row.prop(props, 'scenario', text='')
    row.operator('nwo.get_tags_list', text='', icon='VIEWZOOM').list_type = 'haloscript_scenario'
    row.operator('nwo.haloscript_browse_scenario', text='', icon='FILE_FOLDER')
    box.operator('nwo.haloscript_scenario_use_asset', icon='SCENE_DATA')
    try:
        source = panel_scenario(props, session)
        source_error = ''
    except (OSError, ValueError, RuntimeError, AttributeError) as exc:
        source, source_error = '', str(exc)
    if not props.scenario.strip():
        box.label(text=('Using loaded: ' + source) if source else source_error[:100], icon='INFO')
    row = box.row()
    row.enabled = bool(source)
    row.operator('nwo.haloscript_import_scenario', icon='IMPORT')
    controls = _controls(layout, session, busy)
    box = controls.box()
    box.label(text='Load Scenario')
    box = box.column(align=True)
    _action(box, game, 'RUN_GAME_SCRIPTS')
    row = box.row(align=True)
    row.prop(props, 'difficulty', text='')
    if game != 'halo1': row.prop(props, 'coop_players')
    if game in remote_quick.LATER:
        row = box.row(align=True)
        row.prop(props, 'insertion_point', text='Insertion')
        _action(row, game, 'INSERTION_POINT', text='Set', panel_settings=True)
    row = box.row()
    row.enabled = bool(source)
    _action(row, game, 'LOAD_SCENARIO',
            text='Reload Current Scenario' if not props.scenario.strip() else None, panel_settings=True)
    box = controls.box()
    box.label(text='BSP Switching' if game in {'halo1', 'halo2'} else 'Zone Set Switching')
    box = box.column(align=True)
    box.prop(props, 'destination', text='BSP' if game in {'halo1', 'halo2'} else 'Zone Set')
    if props.destination_error:
        box.label(text=props.destination_error[:90], icon='INFO')
    row = box.row(align=True)
    row.enabled = bool(source) and props.destination not in {'', 'NONE'}
    _action(row, game, 'SWITCH', text='Switch', panel_settings=True)
    _action(row, game, 'PREPARE_ZONE', text='Prepare', panel_settings=True)
    _action(box, game, 'CURRENT_ZONE')
    _sections(controls, game, ('Checkpoints', 'Map'))
    _sections(controls, game, ('Mission State', 'Scripting', 'Content Source'))
    from . import haloscript_scripts
    haloscript_scripts.draw(layout, context)


def draw_gameplay(layout, context, session, busy):
    props = context.window_manager.nwo_haloscript.quick
    game = _game(session)
    controls = _controls(layout, session, busy)
    box = controls.box()
    box.label(text='Simulation')
    box = box.column(align=True)
    draw_simulation(box, context)
    row = controls.row(align=True)
    _action(row, game, 'AI', text='Enable AI')
    row.menu(_section_menu_names['AI Actions'])
    box = controls.box().column(align=True)
    _action(box, game, 'AI_RENDER')
    squad_items(props, context)
    row = box.row(align=True)
    row.prop(props, 'squad', text='')
    select = row.row(align=True)
    select.enabled = bool(props.squad_source) and props.squad != 'NONE'
    _action(select, game, 'AI_SELECT', text='Select', panel_settings=True)
    _action(row, game, 'AI_DESELECT', text='Clear')
    if props.squad_error:
        box.label(text=props.squad_error[:95], icon='INFO')
    elif props.squad_source:
        box.label(text='Squads: ' + Path(props.squad_source).stem, icon='SCENE_DATA')
    row = box.row(align=True)
    _action(row, game, 'AI_ALL_ACTORS')
    _action(row, game, 'AI_INACTIVE')
    _sections(box, game, remote_quick.AI_DIAGNOSTICS)


def draw_display(layout, context, session, busy):
    controls = _controls(layout, session, busy)
    game = _game(session)
    _action(controls, game, 'DEBUGGING')
    _sections(controls, game, ('HUD & View', 'Rendering', 'World Physics', 'Collision Filters',
                              'Set Dressing', 'Audio', 'Audio Mix'))
    box = controls.box()
    box.label(text='Scenario Geometry')
    box = box.column(align=True)
    _sections(box, game, remote_quick.BSP_DIAGNOSTICS)


def draw_cheats(layout, context, session, busy):
    labels = {key: label for key, label, _ in remote_quick.ACTION_ITEMS}
    toggles = tuple(action for action in remote_quick.CHEAT_ACTIONS if labels[action].startswith('Toggle '))
    controls = _controls(layout, session, busy)
    _sections(controls, _game(session), ('Cheat Actions', 'Camouflage'))
    grid = controls.grid_flow(columns=-2, align=True)
    for action in toggles:
        _action(grid, _game(session), action)


def draw_focus(layout, session, busy=False):
    from .game_view import live_session
    if live_session(session):return
    from ..game import mouse_capture
    row = layout.row(align=True)
    row.enabled = not busy and mouse_capture.focus_supported(session)
    operator = row.operator('nwo.haloscript_quick_action', text='Focus TagTest', icon='MOUSE_LMB')
    operator.action = 'CAMERA_OFF'
    operator.focus_tagtest = True


def draw_camera(layout, context, session, busy):
    controls = _controls(layout, session, busy)
    game = _game(session)
    box = controls.box()
    box.label(text='Game Camera')
    box = box.column(align=True)
    row = box.row(align=True)
    for action in remote_quick.CAMERA_MODE_ACTIONS:
        _action(row, game, action, text=_camera_labels.get(action))
    _action(box, game, 'TELEPORT')
    if game == 'halo1': return
    box = controls.box()
    box.label(text='Camera Bookmarks')
    box = box.column(align=True)
    for slot in ('1', '2', '3'):
        row = box.row(align=True)
        row.label(text='Slot ' + slot)
        for action, label in (('BOOKMARK_SAVE', 'Save'), ('BOOKMARK_LOAD', 'Restore')):
            operator = _action(row, game, action, text=label, panel_settings=True)
            if operator is not None:
                operator.slot = slot
    props = context.window_manager.nwo_haloscript.quick
    box = layout.box()
    box.label(text='Screenshot')
    box = box.column(align=True)
    capture = _controls(box, session, busy)
    capture.prop(props, 'import_screenshot')
    capture.operator('nwo.haloscript_quick_action', text='Take Screenshot', icon='RENDER_STILL').action = 'SCREENSHOT'
    if props.screenshot_path:
        box.prop(props, 'screenshot_path', text='Last Capture')


def default_scenario():
    asset = utils.get_scene_props()
    if asset.asset_type == 'scenario' and asset.sidecar_path:
        directory = Path(asset.parent_asset if asset.is_child_asset else utils.get_asset_path())
        return str(directory / (directory.name + '.scenario'))
    return ''


property_classes = (NWO_HaloScriptQuickProperties,)
operator_classes = (NWO_OT_HaloScriptBrowseScenario, NWO_OT_HaloScriptScenarioUseAsset, NWO_OT_HaloScriptImportScenario)
menu_classes = (NWO_MT_HaloScriptQuickCommands, NWO_MT_HaloScriptQuickCamera, NWO_MT_HaloScriptQuickGameplay,
                NWO_MT_HaloScriptQuickDisplay, NWO_MT_HaloScriptQuickScenario, NWO_MT_HaloScriptQuickCheats) + tuple(
    type(name, (_ActionsMenu, bpy.types.Menu), {
        'bl_label': title,
        'bl_description': _section_descriptions.get(title, f'Open {title.lower()} debug controls'),
        '__module__': __name__,
    })
    for title, name in _section_menu_names.items())


def clear():
    for _, future, _, _ in _live_updates.values():
        future.cancel()
    _live_updates.clear()
    _destination_cache.clear()
    _destination_ids.clear()
    _squad_cache.clear()
    _squad_ids.clear()
