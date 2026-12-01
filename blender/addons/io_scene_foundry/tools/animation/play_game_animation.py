from pathlib import Path
import math
import textwrap
import bpy

from ...tags.animation_graph import AnimationGraphTag
from ...tags.backend import read_only_tags
from ...game import reach_model
from ... import utils

animation_names = None
last_graph_path = None
SPEED_GAMES = {'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'}

def animation_target(nwo, session=None, context=None):
    """Resolve the command kind without sending HaloScript or reading tags."""
    kind = nwo.animation_cmd_object_type
    if kind == 'selected':
        if session is None:
            raise ValueError('Connect to a game tool to animate the selected Blender object')
        from .. import haloscript_target
        target = haloscript_target.selected(context or bpy.context, session)
        suffix = Path(target.tag).suffix.lower()[1:]
        if suffix not in {'biped', 'vehicle', 'giant', 'scenery'} | reach_model.DEVICE_TYPES:
            raise ValueError('Select a biped, vehicle, scenery or device to animate')
        return '$', suffix == 'scenery' or suffix in reach_model.DEVICE_TYPES
    if kind == 'last_dropped':
        if session is None or session.info().state != 'connected':
            raise ValueError('Connect to a tool and drop an object first')
        if session.protocol.game not in reach_model.SUPPORTED_GAMES:
            raise ValueError('Tracked dropped objects are unavailable in this game')
        target = getattr(session, 'model_target', None)
        if target is None:
            raise ValueError('Drop an object from this panel in the selected tool first')
        tag_type = Path(target.tag).suffix.lower()
        scenery = tag_type == '.scenery' or tag_type[1:] in reach_model.DEVICE_TYPES
        if not scenery and tag_type not in {'.biped', '.vehicle', '.giant'}:
            raise ValueError(f'Animation commands are not supported for {tag_type or "this object type"}')
        return reach_model._object_arguments(session.protocol.game, target)[0], scenery
    if kind == 'player':
        return '(player_get 0)', False
    expression = nwo.animation_cmd_expression.strip()
    if not expression:
        raise ValueError('Enter an object expression to animate')
    return expression, kind == 'scenery'


def draw_animation_copy_settings(layout, context, session=None):
    from ...ui.panel import draw_tag_path

    nwo = utils.get_scene_props()
    game = session.protocol.game if session is not None else utils.get_game()
    col = layout.column(align=True)
    col.use_property_split = True
    col.prop(nwo, 'animation_cmd_object_type')
    if nwo.animation_cmd_object_type in {'unit', 'scenery'}:
        col.prop(nwo, 'animation_cmd_expression')
    elif nwo.animation_cmd_object_type == 'last_dropped':
        target = getattr(session, 'model_target', None)
        if target is not None:
            col.label(text='Target: ' + Path(target.tag).name)
    elif nwo.animation_cmd_object_type == 'selected' and session is not None:
        from .. import haloscript_target
        try:
            col.label(text=haloscript_target.selected(context, session).label)
        except (OSError, ValueError):
            pass
    scenery = nwo.animation_cmd_object_type == 'scenery'
    try:
        _, scenery = animation_target(nwo, session, context)
        error = ''
    except (OSError, ValueError) as exc:
        error = str(exc)
    if game != 'halo1':
        col.prop(nwo, 'animation_cmd_loop')
    if not scenery:
        col.prop(nwo, 'animation_cmd_interpolate')
    if game in SPEED_GAMES:
        row = col.row(align=True)
        row.enabled = not error
        if not error and session is not None:
            try:
                from .. import haloscript_target
                target = speed_target(context, session)
                haloscript_target.bind(row, target)
                row.context_pointer_set('haloscript_live_animation', nwo)
            except (OSError, ValueError, RuntimeError):
                row.enabled = False
        row.prop(nwo, 'animation_cmd_speed', slider=True)
    draw_tag_path(col, nwo, 'animation_cmd_path', set_row_split=True)
    row = col.row(align=True)
    row.prop(nwo, 'animation_cmd_name')
    if NWO_OT_AnimationNameSearch.poll(context):
        row.operator('nwo.animation_name_search', text='', icon='VIEWZOOM')
    if error:
        for line in textwrap.wrap(error, 48):
            col.label(text=line)
    row = col.row(align=True)
    row.enabled = not error
    if game == 'halo1':
        row.operator('nwo.copy_game_animation', icon='COPYDOWN')
    else:
        row.operator('nwo.play_game_animation', icon='PLAY')
        row.operator('nwo.stop_game_animation', icon='PAUSE')


def uses_dropped_graph(nwo):
    return nwo.animation_cmd_object_type in {'last_dropped', 'selected'} and not nwo.animation_cmd_path.strip()


def animation_graph_path(context, session=None, *, target=None):
    """Resolve the same graph for playback and search, only on explicit actions."""
    nwo = utils.get_scene_props()
    extension = '.model_animations' if utils.get_game() == 'halo1' else '.model_animation_graph'
    root = Path(utils.get_tags_path()).resolve()
    if target is not None and not nwo.animation_cmd_path.strip():
        path = reach_model.read_animation_graph(root, target.tag, game=session.protocol.game)
    elif uses_dropped_graph(nwo):
        if session is None:
            from ..haloscript import _selected
            session = _selected(context)
        animation_target(nwo, session, context)
        if nwo.animation_cmd_object_type == 'selected':
            from .. import haloscript_target
            target = haloscript_target.selected(context, session)
        else:
            target = session.model_target
        path = reach_model.read_animation_graph(root, target.tag, game=session.protocol.game)
        if nwo.animation_cmd_object_type == 'last_dropped' and session.model_target is not target:
            raise ValueError('The dropped object changed; choose its animation again')
    else:
        path = utils.relative_path(nwo.animation_cmd_path)
    if not path.strip('. ') and utils.valid_nwo_asset(context):
        asset_path = Path(utils.get_asset_path())
        path = str((asset_path / asset_path.name).with_suffix(extension))
    if not path.strip('. '):
        ob = utils.get_rig_prioritize_active(context)
        if ob is None or not ob.nwo.node_order_source:
            raise ValueError('No graph path specified')
        path = str(Path(utils.relative_path(ob.nwo.node_order_source)).with_suffix(extension))
    full_path = (root / path).resolve()
    if not full_path.is_relative_to(root):
        raise ValueError('Choose an animation graph inside the current project tags folder')
    if not full_path.is_file():
        raise ValueError(f'Graph path does not exist: {full_path}')
    return full_path.relative_to(root).as_posix()


def animation_settings(context, session=None):
    nwo = utils.get_scene_props()
    path = animation_graph_path(context, session)
    anim_name = nwo.animation_cmd_name.strip()
    if not anim_name:
        if not uses_dropped_graph(nwo) and 0 <= nwo.active_animation_index < len(nwo.animations):
            anim_name = nwo.animations[nwo.active_animation_index].name
        else:
            raise ValueError('Choose an animation name from the graph')
    return anim_name, path, nwo.animation_cmd_loop and utils.get_game() != 'halo1'


def animation_name_choices(context, session=None):
    global animation_names, last_graph_path
    nwo = utils.get_scene_props()
    if not nwo.animation_cmd_path.strip() and not uses_dropped_graph(nwo) and nwo.animations:
        animation_names = [(a.name, a.name, '') for a in nwo.animations]
        last_graph_path = None
        return animation_names
    path = animation_graph_path(context, session)
    root = Path(utils.get_tags_path()).resolve()
    stamp = (root / path).stat()
    cache_key = (str(root), utils.get_game(), path, stamp.st_mtime_ns, stamp.st_size)
    if animation_names is None or last_graph_path != cache_key:
        with read_only_tags(), AnimationGraphTag(path=path) as graph:
            names = graph.animation_names()
        animation_names = [(name, name, '') for name in dict.fromkeys(names) if name]
        last_graph_path = cache_key
    return animation_names


def start_animation(context, session, timeout=5):
    if session.info().state != 'connected':
        raise ConnectionError('Wait for the selected tool to connect')
    nwo = utils.get_scene_props()
    target = getattr(session, 'model_target', None) if nwo.animation_cmd_object_type == 'last_dropped' else None
    expression, scenery = animation_target(nwo, session, context)
    name, path, loop = animation_settings(context, session)
    function = 'scenery_animation_start' if scenery else 'custom_animation'
    if loop:
        function += '_loop'
    graph = reach_model.quote(path)
    if session.protocol.game == 'halo2':
        graph = graph.replace('/', '\\')
    interpolation = '' if scenery else ' ' + str(nwo.animation_cmd_interpolate).lower()
    command = (f'({function} {expression} {graph} '
               f'{reach_model.quote(name.strip().lower().replace(" ", ":"))}{interpolation})')
    if session.protocol.game in SPEED_GAMES:
        speed = _speed_command(nwo, session, expression)
        # Set speed after starting, and only if a unit's start succeeded. Keep
        # the entire operation under the same exact dropped-object binding.
        command = (f'(begin {command} {speed})' if scenery else
                   f'(if {command} (begin {speed} (= 0 0)) (= 0 1))')
    return _submit_animation(session, target, expression, command, boolean_result=not scenery, timeout=timeout,
        failure='Animation could not start; check the object, graph and animation name',
        completed='Animation command completed', reference=selected_target(context, session))


def stop_animation(context, session, timeout=5):
    """Stop the chosen target without needing a graph or animation selection."""
    if session.info().state != 'connected':
        raise ConnectionError('Wait for the selected tool to connect')
    nwo = utils.get_scene_props()
    target = getattr(session, 'model_target', None) if nwo.animation_cmd_object_type == 'last_dropped' else None
    expression, scenery = animation_target(nwo, session, context)
    function = 'scenery_animation_idle' if scenery else 'unit_stop_custom_animation'
    return _submit_animation(session, target, expression, f'({function} {expression})', boolean_result=False,
        timeout=timeout, failure='Animation could not stop; the object may no longer exist',
        completed='Returned to idle animation' if scenery else 'Animation stopped',
        reference=selected_target(context, session))


def _speed_command(nwo, session, expression):
    if session.protocol.game not in SPEED_GAMES:
        raise ValueError('Custom animation speed requires Halo 3, ODST, Reach, Halo 4 or Halo 2AMP')
    speed = float(nwo.animation_cmd_speed)
    if not math.isfinite(speed) or speed < 0:
        raise ValueError('Animation speed must be a finite number greater than or equal to zero')
    return f'(object_set_custom_animation_speed {expression} {speed:g})'


def set_animation_speed(context, session, timeout=5, *, reference=None, live=False):
    """Change an already playing custom animation without restarting it."""
    if session.info().state != 'connected':
        raise ConnectionError('Wait for the selected tool to connect')
    nwo = utils.get_scene_props()
    target = getattr(session, 'model_target', None) if nwo.animation_cmd_object_type == 'last_dropped' else None
    if reference is None:
        reference = selected_target(context, session)
    expression = '$' if reference is not None else animation_target(nwo, session, context)[0]
    command = _speed_command(nwo, session, expression)
    return _submit_animation(session, target, expression, command, boolean_result=False, timeout=timeout,
        failure='Animation speed could not be applied; the object may no longer exist',
        completed=f'Animation speed set to {nwo.animation_cmd_speed:g}×', reference=reference,
        latest_key=('ANIMATION:SPEED', id(reference)) if live else None)


def selected_target(context, session):
    if utils.get_scene_props().animation_cmd_object_type == 'selected':
        from .. import haloscript_target
        return haloscript_target.selected(context, session)
    return None


def speed_target(context, session):
    from .. import haloscript_target
    nwo = utils.get_scene_props()
    if nwo.animation_cmd_object_type == 'selected':
        return haloscript_target.selected(context, session)
    if nwo.animation_cmd_object_type == 'last_dropped':
        return haloscript_target.dropped(session)
    expression, _ = animation_target(nwo, session, context)
    return haloscript_target.expression(session, expression, 'Animation target')


def update_animation_speed(nwo, context):
    if getattr(context, 'haloscript_live_animation', None) != nwo:
        return
    from .. import haloscript_target, haloscript_quick
    target = None
    try:
        target = haloscript_target.editing(context)
        from ..haloscript import _selected
        if _selected(context) is not target.session:
            raise ValueError('The selected tool changed. Choose the target again')
        future = set_animation_speed(context, target.session, reference=target, live=True)
        haloscript_quick.watch_live_update(target.session, ('ANIMATION:SPEED', id(target)), future, 'animation speed')
    except (OSError, ValueError, RuntimeError) as exc:
        if target is not None:
            haloscript_quick._live_error(context, target.session, 'animation speed', exc)


def _submit_animation(session, target, expression, command, *, boolean_result, timeout, failure, completed,
                      reference=None, latest_key=None):
    if target is not None and reference is None:
        exists = f'(>= (object_get_health {expression}) 0)'
        if not boolean_result:
            command = f'(begin {command} {exists})'
        command = f'(if {exists} {command} (= 0 1))'
    reach_model.encode_expression(command, session.protocol)

    def operation(client, deadline):
        request_command, bound = command, target
        if reference is not None:
            from ...game.remote_custom import substitute
            bound = reference.resolve(client, deadline)
            object_expression = reach_model._object_arguments(session.protocol.game, bound)[0]
            request_command = substitute(command, object_expression)
            exists = f'(>= (object_get_health {object_expression}) 0)'
            if not boolean_result:
                request_command = f'(begin {request_command} {exists})'
            request_command = f'(if {exists} {request_command} (= 0 1))'
        elif target is not None:
            reach_model.validate_target(session, client, deadline, target, check_health=False)
        datum = reach_model._object_arguments(session.protocol.game, bound)[1] if bound is not None else None
        result = reach_model._request(client, deadline, request_command, object_datum=datum,
            object_epoch=bound.context[-1] if bound is not None and bound.context is not None else None)
        expected = 5 if boolean_result or bound is not None else 4
        if result.type_id != expected:
            raise RuntimeError('The tool returned an unexpected animation result')
        if expected == 5 and not result.value:
            raise RuntimeError(failure)
        return completed

    if latest_key is not None:
        return session._submit_latest_operation(latest_key, operation, timeout)
    return session._submit_operation(operation, timeout)


def anim_play_cmd_to_clipboard(animation_name: str, graph_path="", scenery=False, loop=False, object_expression="(player_get 0)", interpolate=False) -> str:
    halo1 = utils.get_game() == 'halo1'
    if halo1 and loop:
        raise ValueError('Halo 1 has no looping custom-animation command')
    if scenery:
        command = "scenery_animation_start"
    else:
        command = "custom_animation"
    if loop:
        command += "_loop"
    
    command += f" {object_expression} "
    
    command += graph_path
        
    name = animation_name.strip().lower()
    if halo1:
        name = '"' + name.replace(':', ' ').replace('"', '\\"') + '"'
    else:
        name = name.replace(' ', ':')
    command += f' {name}'
    
    if not scenery:
        command += f" {int(interpolate)}"
        
    utils.copy_to_clipboard(command)
    return command


class NWO_OT_AnimationNameSearch(bpy.types.Operator):
    bl_idname = 'nwo.animation_name_search'
    bl_label = "Search Animation Names"
    bl_property = "selected_animation_name"
    bl_description = "Returns a searchable list of animation names"
    bl_options = {"REGISTER", "UNDO"}
    
    @classmethod
    def poll(cls, context):
        scene_nwo = utils.get_scene_props()
        if uses_dropped_graph(scene_nwo):
            # Drawing the panel must not read object/model/animation tags.
            from ..haloscript import _selected
            try:
                animation_target(scene_nwo, _selected(context), context)
            except (OSError, ValueError) as exc:
                cls.poll_message_set(str(exc))
                return False
            return True
        if scene_nwo.animations and not scene_nwo.animation_cmd_path.strip():
            return True
        if not utils.poll_project(cls):
            return False
        try:
            return bool(animation_graph_path(context))
        except (OSError, ValueError):
            return False
    
    def animation_name_items(self, context):
        if animation_names:
            return animation_names
        else:
            return [("none", "No Animations in Graph", "")]

    selected_animation_name: bpy.props.EnumProperty(
        name="Animation Name",
        items=animation_name_items,
    )
    
    area: bpy.props.StringProperty()
    
    def execute(self, context):
        if self.selected_animation_name == 'none' and not animation_names:
            self.report({'WARNING'}, 'This graph has no animations')
            return {'CANCELLED'}
        scene_nwo = utils.get_scene_props()
        scene_nwo.animation_cmd_name = self.selected_animation_name
        utils.redraw_area(context, 'VIEW_3D')
        return {'FINISHED'}
    
    def invoke(self, context, event):
        try:
            animation_name_choices(context)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        context.window_manager.invoke_search_popup(self)
        return {'FINISHED'}

class NWO_OT_CopyGameAnimation(bpy.types.Operator):
    bl_idname = "nwo.copy_game_animation"
    bl_label = "Copy Play Animation Command"
    bl_description = "Copies to the clipboard the command to play the selected animation on the given object"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        if utils.get_game() != 'halo1':
            return False
        if not utils.poll_project(cls):
            return False
        nwo = utils.get_scene_props()
        try:
            session = None
            if nwo.animation_cmd_object_type == 'last_dropped':
                from ..haloscript import _selected
                session = _selected(context)
            animation_target(nwo, session)
        except (OSError, ValueError) as exc:
            cls.poll_message_set(str(exc))
            return False
        return True

    def execute(self, context):
        if not utils.require_project(self):
            return {'CANCELLED'}
        nwo = utils.get_scene_props()
        try:
            expression, scenery = animation_target(nwo)
            anim_name, path, loop = animation_settings(context)
        except (OSError, ValueError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        command = anim_play_cmd_to_clipboard(anim_name, graph_path=path, scenery=scenery, loop=loop,
                                            object_expression=expression, interpolate=nwo.animation_cmd_interpolate)
        self.report({'INFO'}, f"Copied to clipboard: {command}")
        return {"FINISHED"}
