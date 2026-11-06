"""Cached enum choices for the last dropped object's blend debugger."""
from pathlib import Path
import textwrap

import bpy

from ..game import object_blend
from .. import utils

_loaded = {}
_items = {}
_ids = {}
_enum_strings = {}
_none = [('NONE', 'Select a blend screen', '', 0, 0)]


def _source(context, session=None):
    if session is None:
        from .haloscript import _selected
        session = _selected(context)
    if session is None or session.info().state != 'connected':
        raise ValueError('Connect to a tool and drop an object first')
    if session.protocol.game not in object_blend.GAMES:
        raise ValueError('Named blend screen debugging requires Reach, Halo 4 or 2AMP')
    nwo = utils.get_scene_props()
    if nwo.animation_cmd_object_type != 'last_dropped':
        raise ValueError('Select Last Dropped Object to use the blend debugger')
    target = object_blend.target_for(session)
    root = str(Path(utils.get_tags_path()).resolve())
    binding = (id(session), session.pid, session.info().connections, root, session.protocol.game,
        id(target), target.tag, target.entry, target.context, nwo.animation_cmd_path.strip(),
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


class NWO_HaloScriptBlendProperties(bpy.types.PropertyGroup):
    expanded: bpy.props.BoolProperty(name='Blend Screen Debugger', default=False, options={'SKIP_SAVE'})
    screen: bpy.props.EnumProperty(name='Blend Screen', items=screen_items,
        description='Blend channels in overlay groups used by the selected animation; matching channel names are overridden game-wide',
        get=_get_screen, set=_set_screen, options={'SKIP_SAVE'})
    horizontal: bpy.props.FloatProperty(name='Horizontal', default=0, min=-1, max=1, precision=2,
        description='Horizontal blend input; sent by Apply or continuously while Graph View is open', options={'SKIP_SAVE'})
    vertical: bpy.props.FloatProperty(name='Vertical', default=0, min=-1, max=1, precision=2,
        description='Vertical blend input; sent by Apply or continuously while Graph View is open', options={'SKIP_SAVE'})
    view: bpy.props.EnumProperty(name='Debug View', items=object_blend.VIEW_ITEMS, default='1', options={'SKIP_SAVE'})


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
        graph = animation_graph_path(context, session)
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
    _, _, _, binding = _source(context, session)
    # Refresh before applying so deleted channels and changed model references
    # cannot silently reuse a stale enum choice.
    sync(context, force=True)
    if _source(context, session)[3] != binding:
        raise ValueError('The dropped object changed; select its blend screen again')
    _, error = _loaded.get(binding, ('', 'Refresh the blend screen list'))
    if error:
        raise ValueError(error)
    if props.screen == 'NONE':
        raise ValueError('Select a blend screen from the current object graph')
    horizontal, vertical = (0, 0) if action == 'CENTER' else (props.horizontal, props.vertical)
    return object_blend.start(session, screen=props.screen, horizontal=horizontal,
                             vertical=vertical, view=int(props.view))


class NWO_OT_HaloScriptRefreshBlendScreens(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_refresh_blend_screens'
    bl_label = 'Refresh Blend Screens'
    bl_description = 'Read the playback graph and find blend screens through the selected animation\'s mode/state overlay groups'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        try:
            _, _, _, binding = _source(context)
            sync(context, force=True)
            error = _loaded.get(binding, ('', 'The dropped object changed'))[1]
            if error:
                raise ValueError(error)
        except (OSError, ValueError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_HaloScriptSearchBlendScreens(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_search_blend_screens'
    bl_label = 'Search Blend Screens'
    bl_description = 'Search the cached blend screen names for the last dropped object'
    bl_property = 'screen'
    bl_options = {'INTERNAL'}

    def search_items(self, context):
        return getattr(self, '_choices', ())

    screen: bpy.props.EnumProperty(name='Blend Screen', items=search_items, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return len(screen_items(None, context)) > 1

    def invoke(self, context, event):
        try:
            _, _, _, binding = _source(context)
            self._binding = (binding, _loaded.get(binding))
            # Keep the popup stable while it is open. These strings are retained
            # by the enum cache; opening/searching needs no tag or game queries.
            self._choices = tuple(item[:3] for item in screen_items(None, context)[1:])
            if not self._choices:
                raise ValueError('Refresh the blend screen list first')
            selected = context.window_manager.nwo_haloscript.blend.screen
            self.screen = selected if selected != 'NONE' else self._choices[0][0]
        except (OSError, ValueError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        context.window_manager.invoke_search_popup(self)
        return {'FINISHED'}

    def execute(self, context):
        try:
            _, _, _, binding = _source(context)
            if (getattr(self, '_binding', None) != (binding, _loaded.get(binding))
                    or self.screen not in {item[0] for item in screen_items(None, context)[1:]}):
                raise ValueError('The blend screen list changed; open the search again')
            context.window_manager.nwo_haloscript.blend.screen = self.screen
        except (OSError, ValueError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        utils.redraw_area(context, 'VIEW_3D')
        return {'FINISHED'}


def draw(layout, context, session, busy=False):
    game = session.protocol.game if session is not None else utils.get_game()
    if game not in object_blend.GAMES:
        return
    props = context.window_manager.nwo_haloscript.blend
    box = layout.box()
    box.prop(props, 'expanded', emboss=False, icon='TRIA_DOWN' if props.expanded else 'TRIA_RIGHT')
    if not props.expanded:
        return
    box = box.column(align=True)
    try:
        _, target, _, binding = _source(context, session)
        box.label(text='Target: ' + Path(target.tag).name)
        _, error = _loaded.get(binding, ('', 'Loading blend screens…'))
    except (OSError, ValueError) as exc:
        error = str(exc)
    row = box.row(align=True)
    row.prop(props, 'screen')
    row.operator('nwo.haloscript_search_blend_screens', text='', icon='VIEWZOOM')
    row.operator('nwo.haloscript_refresh_blend_screens', text='', icon='FILE_REFRESH')
    if error:
        for line in textwrap.wrap(error, 48):
            box.label(text=line)
    settings = box.column(align=True)
    settings.use_property_split = True
    settings.prop(props, 'view')
    settings.prop(props, 'horizontal', slider=True)
    settings.prop(props, 'vertical', slider=True)
    ready = session is not None and session.info().state == 'connected' and not busy
    from . import haloscript_blend_pad
    graph = box.row(align=True)
    graph.enabled = haloscript_blend_pad.active() or (ready and not error and props.screen != 'NONE')
    graph.operator('nwo.haloscript_blend_pad', text='Close Graph View' if haloscript_blend_pad.active() else 'Open Graph View',
                   icon='GRAPH')
    row = box.row(align=True)
    apply = row.row(align=True)
    apply.enabled = ready and not error and props.screen != 'NONE'
    apply.operator('nwo.haloscript_blend_action', text='Apply', icon='PLAY').action = 'APPLY'
    apply.operator('nwo.haloscript_blend_action', text='Center').action = 'CENTER'
    clear = row.row(align=True)
    clear.enabled = ready and session.protocol.game in object_blend.GAMES
    clear.operator('nwo.haloscript_blend_action', text='Clear', icon='X').action = 'CLEAR'


def clear():
    from . import haloscript_blend_pad
    haloscript_blend_pad.close(cancel=True)
    _loaded.clear()
    _items.clear()
    _ids.clear()
    _enum_strings.clear()


property_classes = (NWO_HaloScriptBlendProperties,)
from .haloscript_blend_pad import NWO_OT_HaloScriptBlendPad
operator_classes = (NWO_OT_HaloScriptRefreshBlendScreens, NWO_OT_HaloScriptSearchBlendScreens, NWO_OT_HaloScriptBlendPad)
