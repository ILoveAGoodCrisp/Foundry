"""H1 object drops and verified debug controls in the Halo Bridge sidebar."""
import bpy
from ..game import halo1_debug, halo1_objects, remote_quick
from . import haloscript_quick

_items = {}
_empty_tags = [('NONE', 'Refresh loaded tags', '', 0, 0)]
_empty_objects = [('NONE', 'No dropped object selected', '', 0, 0)]


def current():
    from . import haloscript
    try:
        session = haloscript._selected(bpy.context)
        return session, halo1_objects.snapshot(session)
    except (OSError, ValueError, RuntimeError):
        return None, None


def items(kind):
    session, value = current()
    empty = _empty_tags if kind == 'tag' else _empty_objects
    if value is None: return empty
    key = (session, value.binding, kind)
    rows = ([(str(tag.datum), tag.path, 'Drop this loaded object tag', 0, index+1)
             for index, tag in enumerate(value.tags)] if kind == 'tag' else
            [(str(obj.identity), f'{obj.identity}: {obj.tag.path}', f'Object {obj.datum:08X}', 0, index+1)
             for index, obj in enumerate(value.objects)])
    result = empty + rows
    # Blender retains pointers into dynamic enum strings. Keep the list alive.
    if _items.get(key) != result: _items[key] = result
    return _items[key]


def scope():
    session, value = current()
    return repr((id(session), value.binding)) if value is not None else ''


def get_selection(owner, kind):
    if owner.get('_' + kind + '_scope', '') != scope(): return 0
    identifier = owner.get('_' + kind, 'NONE')
    return next((row[4] for row in items(kind) if row[0] == identifier), 0)


def set_selection(owner, kind, number):
    owner['_' + kind] = next((row[0] for row in items(kind) if row[4] == number), 'NONE')
    owner['_' + kind + '_scope'] = scope()


class NWO_Halo1Properties(bpy.types.PropertyGroup):
    source: bpy.props.EnumProperty(name='Drop Source', default='FILE', options={'SKIP_SAVE'}, items=(
        ('FILE', 'Any Object Tag', 'Load an object tag from the current project, including its dependencies'),
        ('LOADED', 'Loaded Tags', 'Choose an object tag already loaded by this map')))
    tag: bpy.props.EnumProperty(name='Loaded Tag', items=lambda s, c: items('tag'),
        get=lambda s: get_selection(s, 'tag'), set=lambda s, v: set_selection(s, 'tag', v), options={'SKIP_SAVE'})
    object: bpy.props.EnumProperty(name='Dropped Object', items=lambda s, c: items('object'),
        get=lambda s: get_selection(s, 'object'), set=lambda s, v: set_selection(s, 'object', v), options={'SKIP_SAVE'})
    distance: bpy.props.FloatProperty(name='Drop Distance', default=3, min=.1, max=100, options={'SKIP_SAVE'},
        description='Distance ahead of the game camera in Halo world units')
    master_gain: bpy.props.FloatProperty(name='Master', default=1, min=0, max=1, options={'SKIP_SAVE'},
        description='Adjust the master volume live',
        update=lambda self, context: haloscript_quick._update_factor(self, context, 'master_gain', action='H1_MASTER_GAIN'))
    music_gain: bpy.props.FloatProperty(name='Music', default=1, min=0, max=1, options={'SKIP_SAVE'},
        description='Adjust the music volume live',
        update=lambda self, context: haloscript_quick._update_factor(self, context, 'music_gain', action='H1_MUSIC_GAIN'))
    effects_gain: bpy.props.FloatProperty(name='Effects', default=1, min=0, max=1, options={'SKIP_SAVE'},
        description='Adjust the effects volume live',
        update=lambda self, context: haloscript_quick._update_factor(self, context, 'effects_gain', action='H1_EFFECTS_GAIN'))


def start(context, session, action):
    from .game_view import gameplay_preview
    if gameplay_preview(session):
        raise ValueError('TagTest Live View is gameplay-only in this build')
    props = context.window_manager.nwo_haloscript.halo1
    if action == 'LINK':
        from ..game.halo1_object_sync import link
        return link(session, int(props.object) if props.object.isdecimal() else 0)
    value = halo1_objects.snapshot(session)
    tag = next((tag for tag in value.tags if str(tag.datum) == props.tag), None) if value else None
    options = {}
    if action == 'DROP':
        model = context.window_manager.nwo_haloscript.model
        options['import_marker'] = model.import_marker
        if props.source == 'FILE':
            from .. import utils
            if not model.tag_override.strip():
                raise ValueError('Choose an object tag first')
            options.update(path=model.tag_override, tags_root=utils.get_tags_path())
    return halo1_objects.start(session, action, tag=tag if action == 'DROP' else None,
                              identity=int(props.object) if props.object.isdecimal() else 0,
                              distance=props.distance, **options)


def completed(context, session, action, result, *, geometry=None):
    from . import haloscript
    from ..game.dropped_object_sync import DropResult
    if action == 'LINK' or isinstance(result, DropResult):
        from . import haloscript_dropped
        if haloscript._selected(context) is not session:
            raise ValueError('The selected game connection changed')
        value = halo1_objects.snapshot(session)
        if action == 'DROP' and value:
            selected=next((obj.identity for obj in value.objects
                           if (obj.tag.datum,obj.datum)==result.target.entry),0)
            if selected:context.window_manager.nwo_haloscript.halo1.object = str(selected)
        for link in haloscript_dropped._links:
            if link.stream.session is session and link.stream.target == result.target:
                return 'This dropped object is already linked to Blender'
        try:
            marker = haloscript_dropped.create(context, session, result, geometry=geometry)
        except Exception as exc:
            raise RuntimeError(f'{result.message}, but its Blender marker could not be created: {exc}') from exc
        return result.message + f'; Blender marker: {marker.name}'
    if haloscript._selected(context) is session and result.binding == halo1_objects.binding(session):
        if action == 'DROP' and result.selected:
            context.window_manager.nwo_haloscript.halo1.object = str(result.selected)
    if action == 'DROP': return f'Dropped object {result.selected}; {len(result.objects)} tracked'
    if action == 'DELETE': return f'Object deleted; {len(result.objects)} tracked'
    return f'{len(result.tags)} loaded object tags; {len(result.objects)} tracked objects'


def picker_status(session):
    """Explain an empty picker instead of silently discarding binding errors."""
    if session is None:
        return None, 'Connect Halo 1 TagTest first'
    try:
        expected = halo1_objects.binding(session)
    except (OSError, ValueError, RuntimeError) as exc:
        return None, str(exc)
    value = getattr(session, 'h1_object_snapshot', None)
    if value is None:
        return None, 'Click Refresh Loaded Tags to list tags'
    if value.binding != expected:
        return None, 'Map or connection changed'
    if not value.tags:
        return value, 'This map has no supported object tags loaded'
    return value, ''


def draw_drops(controls, context, session):
    from . import haloscript_dropped
    props = context.window_manager.nwo_haloscript.halo1
    model = context.window_manager.nwo_haloscript.model
    value, message = picker_status(session)
    box = controls.box()
    box.prop(props, 'source', expand=True)
    if props.source == 'FILE':
        box.label(text='Object Tag')
        row = box.row(align=True)
        row.prop(model, 'tag_override', text='')
        row.operator('nwo.get_tags_list', text='', icon='VIEWZOOM').list_type = 'haloscript_object'
        row.operator('nwo.haloscript_browse_model', text='', icon='FILE_FOLDER')
    else:
        box.label(text=f'Loaded Object Tags ({len(value.tags) if value else 0})')
        box.operator('nwo.halo1_object_action', text='Refresh Loaded Tags', icon='FILE_REFRESH').action = 'REFRESH'
        if message:
            box.label(text=message, icon='INFO')
        row = box.row()
        row.enabled = value is not None and bool(value.tags)
        row.prop(props, 'tag', text='')
    box.prop(props, 'distance')
    box.prop(model, 'import_marker', text='Drop as Marker')
    if model.import_marker:
        box.prop(model, 'import_geometry')
        box.prop(model, 'wake_physics')
    row = box.row()
    row.enabled = bool(model.tag_override.strip()) if props.source == 'FILE' else value is not None and props.tag != 'NONE'
    row.operator('nwo.halo1_object_action', text='Drop Object', icon='ADD').action = 'DROP'
    box = controls.box()
    box.label(text=f'Dropped Objects ({len(value.objects) if value else 0})')
    box.prop(props, 'object', text='')
    box.prop(model, 'import_geometry')
    row = box.row()
    row.enabled = value is not None and props.object != 'NONE'
    row.operator('nwo.halo1_object_action', text='Link Marker', icon='LINKED').action = 'LINK'
    row.operator('nwo.halo1_object_action', text='Delete Drop', icon='TRASH').action = 'DELETE'
    haloscript_dropped.draw_status(controls, context, session, boxed=True)


def draw(layout, context, session, busy, panel):
    from . import haloscript_quick as quick
    from .game_view import gameplay_preview
    props = context.window_manager.nwo_haloscript.halo1
    controls = quick._controls(layout, session, busy)
    def actions(parent, keys):
        for key in keys: quick._action(parent, 'halo1', key)
    def toggles(section):
        box = controls.box()
        box.label(text=section)
        grid = box.grid_flow(columns=1 if section == 'Object Debug' else -2, align=True)
        actions(grid, ('H1_' + entry[0] for entry in halo1_debug.TOGGLES[section]))
    if panel == 'OBJECTS':
        if not gameplay_preview(session):
            draw_drops(controls, context, session)
        toggles('Object Debug')
        actions(controls, ('COLLISION',))
    elif panel == 'GAMEPLAY':
        quick.draw_simulation(controls, context)
        actions(controls.row(align=True), ('H1_AI_ON', 'H1_AI_OFF'))
        actions(controls.column(align=True), ('IGNORE', 'ACKNOWLEDGE', 'AI_GRENADES_ON', 'AI_GRENADES_OFF', 'AI_ERASE', 'AI_DESELECT'))
        actions(controls.row(align=True), ('AI_RENDER', 'AI_ALL_ACTORS', 'AI_INACTIVE'))
        quick._sections(controls, 'halo1', remote_quick.AI_DIAGNOSTICS)
    elif panel == 'GRAPHICS':
        toggles('Rendering')
        box = controls.box()
        box.label(text='Audio')
        actions(box.row(align=True), ('H1_SOUND_ON', 'H1_SOUND_OFF'))
        gains = box.column(align=True)
        gains.context_pointer_set('haloscript_live_factors', props)
        for key in halo1_debug.GAINS:
            gains.prop(props, key.lower()[3:], slider=True)
        toggles('Audio Debug')
    elif panel == 'CHEATS':
        quick.draw_cheats(layout, context, session, busy)
        actions(controls.column(align=True), ('H1_CAMOUFLAGE', 'H1_CHARACTERS', 'H1_WARTHOG'))
        toggles('Skulls')
    elif panel == 'DISPLAY':
        quick.draw_display(layout, context, session, busy)
        actions(controls.row(align=True), ('H1_EFFECTS_ON', 'H1_EFFECTS_OFF'))
        actions(controls, ('H1_MENU',))


property_classes = (NWO_Halo1Properties,)
