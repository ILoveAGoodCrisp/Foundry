"""Animation diagnostics and cached blend screens for dropped or selected units."""
from pathlib import Path
from itertools import count
import textwrap

import bpy

from ..game import object_blend, remote_quick
from .. import utils
from . import haloscript_quick, haloscript_target, haloscript_toggle

_loaded = {}
_items = {}
_ids = {}
_enum_strings = {}
_searches = {}
_search_ids = count(1)
_none = [('NONE', 'Select a blend screen', '', 0, 0)]


def _source(context, session=None):
    if session is None:
        from .haloscript import _selected
        session = _selected(context)
    if session is None or session.info().state != 'connected':
        raise ValueError('Connect to a game tool first')
    if session.protocol.game not in object_blend.GAMES:
        raise ValueError('Named blend screen debugging requires Reach, Halo 4 or 2AMP')
    nwo = utils.get_scene_props()
    props = context.window_manager.nwo_haloscript.blend
    target = (haloscript_target.selected(context, session) if props.target == 'SELECTED'
              else object_blend.target_for(session))
    if Path(target.tag).suffix.lower() not in {'.biped', '.vehicle', '.giant'}:
        raise ValueError('Choose a biped, vehicle or giant for the blend debugger')
    root = str(Path(utils.get_tags_path()).resolve())
    binding = (id(session), session.pid, session.info().connections, root, session.protocol.game,
        id(target), target.tag, getattr(target, 'entry', None), target.context, nwo.animation_cmd_path.strip(),
        object_blend.animation_key(nwo.animation_cmd_name))
    return session, target, root, binding


def screen_items(self, context):
    try:
        _, _, _, binding = _source(context or bpy.context)
        return _items.get(binding, _none)
    except (OSError, ValueError):
        return _none


def _get_screen(self):
    value = self.get('_blend_screen', 0)
    return value if any(item[4] == value for item in screen_items(self, bpy.context)) else 0


def _set_screen(self, value):
    self['_blend_screen'] = value


def _update(props, context, name):
    if getattr(context, 'haloscript_live_blend', None) != props:
        return
    target = None
    try:
        target = haloscript_target.editing(context)
        screen = props.screen if name == 'screen' else context.haloscript_object_binding.screen
        if screen == 'NONE':
            return
        _apply_live(props, context, target, screen)
    except (OSError, ValueError, RuntimeError) as exc:
        if target is not None:
            haloscript_quick._live_error(context, target.session, 'animation blend', exc)


def _apply_live(props, context, target, screen):
    from .haloscript import _selected
    if _selected(context) is not target.session:
        raise ValueError('The selected tool changed. Choose the target again')
    key = 'ANIMATION:BLEND', id(target)
    future = object_blend.start(target.session, reference=target, screen=screen,
        horizontal=props.horizontal, vertical=props.vertical, view=int(props.view), latest_key=key)
    haloscript_quick.watch_live_update(target.session, key, future, 'animation blend')


class NWO_HaloScriptBlendProperties(bpy.types.PropertyGroup):
    expanded: bpy.props.BoolProperty(name='Animation Debug', default=False, options={'SKIP_SAVE'})
    target: bpy.props.EnumProperty(name='Target', items=(
        ('DROPPED', 'Last Dropped Object', 'Use the last object dropped from this panel'),
        ('SELECTED', 'Selected Blender Object', 'Use the active scenario object, linked drop or runtime object')),
        default='DROPPED', options={'SKIP_SAVE'})
    screen: bpy.props.EnumProperty(name='Blend Screen', items=screen_items,
        description='Blend channels in overlay groups used by the selected animation; matching channel names are overridden game-wide',
        get=_get_screen, set=_set_screen, options={'SKIP_SAVE'},
        update=lambda self, context: _update(self, context, 'screen'))
    horizontal: bpy.props.FloatProperty(name='Horizontal', default=0, min=-1, max=1, step=1, precision=4,
        description='Adjust the horizontal blend input live', options={'SKIP_SAVE'},
        update=lambda self, context: _update(self, context, 'horizontal'))
    vertical: bpy.props.FloatProperty(name='Vertical', default=0, min=-1, max=1, step=1, precision=4,
        description='Adjust the vertical blend input live', options={'SKIP_SAVE'},
        update=lambda self, context: _update(self, context, 'vertical'))
    view: bpy.props.EnumProperty(name='Debug View', items=object_blend.VIEW_ITEMS, default='1', options={'SKIP_SAVE'},
        update=lambda self, context: _update(self, context, 'view'))


def sync(context, *, force=False):
    """One local tag read per target/connection; never a recurring game query."""
    try:
        session, target, root, binding = _source(context)
    except (OSError, ValueError):
        return
    if binding in _loaded and not force:
        return
    try:
        from .animation.play_game_animation import animation_graph_path
        graph = animation_graph_path(context, session, target=target)
        animation = utils.get_scene_props().animation_cmd_name.strip()
        graph, names = object_blend.read_screens(root, target.tag, session.protocol.game,
            graph_path=graph, animation=animation)
        error = '' if names else ('No blend screens are linked to this animation in the mode/state graph'
                                  if animation else 'This animation graph has no valid named blend screens')
        items = _none.copy()
        for name in names:
            key = (binding, graph, name)
            # Blender retains pointers to dynamic enum strings; keep old tuples
            # alive even when refreshing or switching the selected object.
            item = _enum_strings.setdefault(key, (name, name, f'Blend channel in {Path(graph).name}', 0,
                                                 _ids.setdefault(key, len(_ids) + 1)))
            items.append(item)
    except Exception as exc:
        graph, error, items = '', str(exc), _none
    _loaded[binding] = (graph, error)
    _items[binding] = items


def start(context, session, action):
    props = context.window_manager.nwo_haloscript.blend
    if action == 'CLEAR':
        from . import haloscript_blend_pad
        haloscript_blend_pad.close(cancel=True)
        return object_blend.start(session, clear=True)
    _, target, _, binding = _source(context, session)
    # Refresh before applying so deleted channels and changed model references
    # cannot silently reuse a stale enum choice.
    sync(context, force=True)
    if _source(context, session)[3] != binding:
        raise ValueError('The animation target changed; select its blend screen again')
    _, error = _loaded.get(binding, ('', 'Refresh the blend screen list'))
    if error:
        raise ValueError(error)
    if props.screen == 'NONE':
        raise ValueError('Select a blend screen from the current object graph')
    horizontal, vertical = (0, 0) if action == 'CENTER' else (props.horizontal, props.vertical)
    return object_blend.start(session, screen=props.screen, horizontal=horizontal,
                             vertical=vertical, view=int(props.view),
                             reference=target if props.target == 'SELECTED' else None)


class NWO_OT_HaloScriptRefreshBlendScreens(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_refresh_blend_screens'
    bl_label = 'Refresh Blend Screens'
    bl_description = 'Read the playback graph and find blend screens through the selected animation\'s mode/state overlay groups'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        try:
            _, _, _, binding = _source(context)
            sync(context, force=True)
            error = _loaded.get(binding, ('', 'The animation target changed'))[1]
            if error:
                raise ValueError(error)
        except (OSError, ValueError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_HaloScriptSearchBlendScreens(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_search_blend_screens'
    bl_label = 'Search Blend Screens'
    bl_description = 'Search the cached blend screen names for the chosen object'
    bl_property = 'screen'
    bl_options = {'INTERNAL'}

    def search_items(self, context):
        snapshot = _searches.get(self.search_id)
        return snapshot[1] if snapshot is not None else ()

    search_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    screen: bpy.props.EnumProperty(name='Blend Screen', items=search_items, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return len(screen_items(None, context)) > 1

    def invoke(self, context, event):
        try:
            _, _, _, binding = _source(context)
            choices = tuple(screen_items(None, context)[1:])
            if not choices:
                raise ValueError('Refresh the blend screen list first')
            # RNA enum callbacks receive fresh Python wrappers. Keep the popup
            # snapshot outside the wrapper and identify it with an RNA property.
            self.search_id = str(next(_search_ids))
            _searches[self.search_id] = ((binding, _loaded.get(binding)), choices)
            selected = context.window_manager.nwo_haloscript.blend.screen
            self.screen = selected if selected in {item[0] for item in choices} else choices[0][0]
        except (OSError, ValueError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        context.window_manager.invoke_search_popup(self)
        return {'FINISHED'}

    def execute(self, context):
        try:
            session, target, _, binding = _source(context)
            snapshot = _searches.get(self.search_id)
            if (snapshot is None or snapshot[0] != (binding, _loaded.get(binding))
                    or self.screen not in {item[0] for item in screen_items(None, context)[1:]}):
                raise ValueError('The blend screen list changed; open the search again')
            props = context.window_manager.nwo_haloscript.blend
            reference = target if props.target == 'SELECTED' else haloscript_target.dropped(session)
            with context.temp_override(haloscript_live_blend=None):
                props.screen = self.screen
            _apply_live(props, context, reference, self.screen)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        utils.redraw_area(context, 'VIEW_3D')
        return {'FINISHED'}


def draw(layout, context, session, busy=False):
    game = session.protocol.game if session is not None else utils.get_game()
    if game not in remote_quick.GAMES:
        return
    props = context.window_manager.nwo_haloscript.blend
    box = layout.box()
    box.prop(props, 'expanded', emboss=False, icon='TRIA_DOWN' if props.expanded else 'TRIA_RIGHT')
    if not props.expanded:
        return
    ready = session is not None and session.info().state == 'connected' and not busy
    if game in object_blend.GAMES:
        _draw_blend(box, context, session, props, ready)
        box.separator()
    controls = box.column(align=True)
    controls.enabled = ready
    controls.label(text='Game Debug Options')
    for action, option in remote_quick.COMMANDS.items():
        if option.group == 'ANIMATION' and game in option.games:
            haloscript_toggle.draw(controls, context, 'QUICK:' + action, option.label.removeprefix('Toggle '), session)


def _draw_blend(box, context, session, props, ready):
    box = box.column(align=True)
    box.prop(props, 'target')
    reference = None
    try:
        _, target, _, binding = _source(context, session)
        reference = target if props.target == 'SELECTED' else haloscript_target.dropped(session)
        box.label(text=target.label if props.target == 'SELECTED' else 'Target: ' + Path(target.tag).name)
        _, error = _loaded.get(binding, ('', 'Loading blend screens…'))
    except (OSError, ValueError) as exc:
        error = str(exc)
    row = box.row(align=True)
    if reference is not None:
        haloscript_target.bind(row, reference, screen=props.screen)
        row.context_pointer_set('haloscript_live_blend', props)
    row.prop(props, 'screen', text='')
    row.operator('nwo.haloscript_search_blend_screens', text='', icon='VIEWZOOM')
    row.operator('nwo.haloscript_refresh_blend_screens', text='', icon='FILE_REFRESH')
    if error:
        for line in textwrap.wrap(error, 48):
            box.label(text=line)
    settings = box.column(align=True)
    settings.enabled = ready and not error and props.screen != 'NONE'
    if reference is not None:
        haloscript_target.bind(settings, reference, screen=props.screen)
        settings.context_pointer_set('haloscript_live_blend', props)
    settings.use_property_split = True
    settings.prop(props, 'view')
    settings.prop(props, 'horizontal', slider=True)
    settings.prop(props, 'vertical', slider=True)
    from . import haloscript_blend_pad
    graph = box.row(align=True)
    graph.enabled = haloscript_blend_pad.active() or (ready and not error and props.screen != 'NONE')
    graph.operator('nwo.haloscript_blend_pad', text='Close Graph View' if haloscript_blend_pad.active() else 'Open Graph View',
                   icon='GRAPH')
    row = box.row(align=True)
    apply = row.row(align=True)
    apply.enabled = ready and not error and props.screen != 'NONE'
    apply.operator('nwo.haloscript_blend_action', text='Center').action = 'CENTER'
    clear = row.row(align=True)
    clear.enabled = ready
    clear.operator('nwo.haloscript_blend_action', text='Clear', icon='X').action = 'CLEAR'


def clear():
    from . import haloscript_blend_pad
    haloscript_blend_pad.close(cancel=True)
    _loaded.clear()
    _items.clear()
    _ids.clear()
    _enum_strings.clear()
    _searches.clear()


property_classes = (NWO_HaloScriptBlendProperties,)
from .haloscript_blend_pad import NWO_OT_HaloScriptBlendPad
operator_classes = (NWO_OT_HaloScriptRefreshBlendScreens, NWO_OT_HaloScriptSearchBlendScreens, NWO_OT_HaloScriptBlendPad)
