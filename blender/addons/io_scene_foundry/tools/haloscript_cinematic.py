"""Transient cinematic controls for the live HaloScript sidebar."""
from pathlib import Path
import bpy

from ..game import remote_cinematic
from .. import utils

_loaded = None


def _shot_checked(self, context):
    if not self.checked or context is None:
        return
    for scene in context.window_manager.nwo_haloscript.cinematic.scenes:
        if any(shot == self for shot in scene.shots):
            scene.checked = True
            break


class NWO_HaloScriptCinematicShot(bpy.types.PropertyGroup):
    number: bpy.props.IntProperty(options={'SKIP_SAVE'})
    checked: bpy.props.BoolProperty(name='Play Shot', update=_shot_checked, options={'SKIP_SAVE'})


class NWO_HaloScriptCinematicScene(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(options={'SKIP_SAVE'})
    index: bpy.props.IntProperty(options={'SKIP_SAVE'})
    checked: bpy.props.BoolProperty(name='Play Scene', default=True, options={'SKIP_SAVE'},
        description='Include this scene; if no shots are checked, play the whole scene')
    expanded: bpy.props.BoolProperty(name='Show Shots', options={'SKIP_SAVE'})
    shots: bpy.props.CollectionProperty(type=NWO_HaloScriptCinematicShot, options={'SKIP_SAVE'})


class NWO_HaloScriptCinematicProperties(bpy.types.PropertyGroup):
    tag_override: bpy.props.StringProperty(name='Cinematic Tag', options={'SKIP_SAVE'},
        description='A relative cinematic tag path or an absolute path inside the project tags folder')
    loop: bpy.props.BoolProperty(name='Loop', default=True, options={'SKIP_SAVE'})
    reset: bpy.props.BoolProperty(name='Reset', default=False, options={'SKIP_SAVE'},
        description='Reset the current map before any Play button; reset once before playback, even when looping')
    game_camera: bpy.props.BoolProperty(name='Return Camera to Game', default=True, options={'SKIP_SAVE'},
        description='Let the cinematic control the camera when playing: stop Camera Sync and make Live Game View follow the game')
    prune: bpy.props.BoolProperty(name='Prune Header / Footer Scripts', options={'SKIP_SAVE'},
        description='Skip cinematic header and footer scripts during Halo 4 / 2AMP playback')
    scenes: bpy.props.CollectionProperty(type=NWO_HaloScriptCinematicScene, options={'SKIP_SAVE'})


def asset_tag(context):
    project = utils.get_project()
    if not project or project.game not in remote_cinematic.SUPPORTED_GAMES:
        raise remote_cinematic.CinematicError('Select a Halo 3 or later project')
    scene = utils.get_scene_props()
    if scene.asset_type != 'cinematic' or not scene.sidecar_path:
        raise remote_cinematic.CinematicError('Open a cinematic asset to use its tag')
    directory = Path(scene.parent_asset if scene.is_child_asset else utils.get_asset_path())
    return (directory / (directory.name + '.cinematic')).as_posix()


def _source(context):
    props = context.window_manager.nwo_haloscript.cinematic
    project = utils.get_project()
    if not project or project.game not in remote_cinematic.SUPPORTED_GAMES:
        raise remote_cinematic.CinematicError('Select a Halo 3 or later project')
    source = props.tag_override.strip()
    if not source:
        raise remote_cinematic.CinematicError('Choose a cinematic tag or use the current cinematic asset')
    root = utils.get_tags_path()
    full = (Path(root) / source.strip('"')).resolve()
    stamp = full.stat().st_mtime_ns if full.is_file() else None
    return root, source, (str(Path(root).resolve()), str(full), stamp, project.game)


def sync(context, force=False):
    global _loaded
    try:
        root, source, key = _source(context)
    except (OSError, ValueError, AttributeError, remote_cinematic.CinematicError) as exc:
        _loaded = (None, None, str(exc))
        return
    if not force and _loaded and _loaded[0] == key:
        return
    try:
        info = remote_cinematic.read_info(root, source, key[3])
    except Exception as exc:
        _loaded = (key, None, str(exc))
        return
    props = context.window_manager.nwo_haloscript.cinematic
    same = bool(_loaded and _loaded[1] and _loaded[0][:2] == key[:2] and _loaded[0][3] == key[3])
    previous = {(s.index, s.name): (s.checked, s.expanded, {v.number for v in s.shots if v.checked})
                for s in props.scenes} if same else {}
    props.scenes.clear()
    for item in info.scenes:
        row = props.scenes.add()
        row.name, row.index = item.name, item.index
        enabled, expanded, checked = previous.get((item.index, item.name), (True, False, set()))
        row.expanded = expanded
        for number in range(1, item.shots + 1):
            shot = row.shots.add()
            shot.number, shot.checked = number, number in checked
        row.checked = enabled
    _loaded = (key, info, '')


def info_for(context):
    _, _, key = _source(context)
    if not _loaded or _loaded[0] != key or _loaded[1] is None:
        raise remote_cinematic.CinematicError(_loaded[2] if _loaded and _loaded[0] == key else 'Refresh the cinematic first')
    return _loaded[1]


def current_scene(context, info):
    """Resolve the active Blender scene by identity/name, never by list order."""
    asset = utils.get_scene_props()
    if asset.asset_type != 'cinematic':
        raise remote_cinematic.CinematicError('Open a cinematic asset to play the current Blender scene')
    entries = getattr(asset, 'cinematic_scenes', ())
    linked = [item for item in entries if item.scene == context.scene]
    if len(linked) > 1:
        raise remote_cinematic.CinematicError('The current Blender scene is assigned to multiple cinematic scene IDs')
    if entries and not linked:
        raise remote_cinematic.CinematicError('The current Blender scene is not listed in the cinematic asset')

    # Exports use <asset>_<scene ID>. Imported scenes retain the original tag's
    # basename as their Blender scene name, which may differ from its script name.
    names = {context.scene.name.casefold()}
    asset_name = Path(utils.get_asset_path()).name
    selected_name = Path(info.tag.replace('\\', '/')).stem
    if linked:
        scene_id = linked[0].name.strip()
        if not scene_id:
            raise remote_cinematic.CinematicError('Assign a cinematic scene ID before playing this Blender scene')
        names.update(f'{name}_{scene_id}'.casefold() for name in (asset_name, selected_name))
    elif asset.is_child_asset:
        names.update(f'{name}_{asset_name}'.casefold()
                     for name in (Path(asset.parent_asset).name, selected_name))
    else:
        names.update(f'{name}_000'.casefold() for name in (asset_name, selected_name))

    matches = [scene for scene in info.scenes if scene.name.casefold() in names
               or (scene.tag and Path(scene.tag.replace('\\', '/')).stem.casefold() in names)]
    if not matches:
        raise remote_cinematic.CinematicError('No matching exported scene in this cinematic; export it or choose the matching cinematic tag')
    if len(matches) != 1:
        raise remote_cinematic.CinematicError('More than one exported scene matches Blender; use Play Checked to choose one')
    return matches[0]


def current_shot(context, scene):
    # Use the same value shown in Blender's cinematic controls: the first shot
    # starts at frame_start, even without a camera marker there.
    number = getattr(getattr(context.scene, 'nwo', None), 'current_shot', 0)
    if not 1 <= number <= scene.shots:
        raise remote_cinematic.CinematicError(f'Blender shot {number} is not in the exported scene; export the updated shots first')
    return number


def start(context, session, action):
    props = context.window_manager.nwo_haloscript.cinematic
    info = None
    if action in {'PLAY', 'CHECKED', 'CURRENT_SCENE', 'CURRENT_SHOT'} or (
            action == 'STOP' and session.protocol.game == 'reach'
            and not getattr(getattr(session, 'cinematic_state', None), 'cinematic', None)):
        sync(context, force=True)
        info = info_for(context)
    checked = {s.index: tuple(v.number for v in s.shots if v.checked) for s in props.scenes if s.checked}
    if action in {'CURRENT_SCENE', 'CURRENT_SHOT'}:
        scene = current_scene(context, info)
        checked = {scene.index: (current_shot(context, scene),) if action == 'CURRENT_SHOT' else ()}
        action = 'CHECKED'

    def release_camera():
        from .haloscript import _release_camera_control
        _release_camera_control(context, session.pid)

    return remote_cinematic.start(session, action, info, checked=checked,
        loop=props.loop, prune=props.prune, reset=props.reset,
        game_camera=props.game_camera, before_play=release_camera)


class NWO_OT_HaloScriptCinematicOptions(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_cinematic_options'
    bl_label = 'Cinematic Selection'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=(('REFRESH', 'Refresh', 'Read the current cinematic tags'),
        ('ALL', 'Select All', 'Select every scene in full'),
        ('NONE', 'Clear Checked', 'Clear all scene and shot selections')),
        default='REFRESH', options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        return {'REFRESH': 'Reread cinematic tags, preserving selections that still exist',
                'ALL': 'Select every scene in full',
                'NONE': 'Clear all scene and shot selections'}[properties.action]

    def execute(self, context):
        if self.action in {'ALL', 'NONE'}:
            for scene in context.window_manager.nwo_haloscript.cinematic.scenes:
                scene.checked = self.action == 'ALL'
                for shot in scene.shots:
                    shot.checked = False
        else:
            sync(context, force=True)
            if _loaded and _loaded[2]:
                self.report({'ERROR'}, _loaded[2])
                return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_HaloScriptBrowseCinematic(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_browse_cinematic'
    bl_label = 'Choose Cinematic Tag'
    bl_options = {'INTERNAL'}
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(default='*.cinematic', options={'HIDDEN'})

    def invoke(self, context, event):
        self.filepath = str(Path(utils.get_tags_path())) + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            relative = remote_cinematic.cinematic_tag(utils.get_tags_path(), self.filepath)
        except (OSError, ValueError, remote_cinematic.CinematicError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        props = context.window_manager.nwo_haloscript.cinematic
        props.tag_override = relative
        sync(context, force=True)
        return {'FINISHED'}


class NWO_OT_HaloScriptCinematicUseAsset(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_cinematic_use_asset'
    bl_label = 'Use Current Asset Tag'
    bl_description = 'Fill the cinematic tag selection from the current asset; child assets use their parent cinematic'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        try:
            return bool(asset_tag(context))
        except (OSError, ValueError, AttributeError, remote_cinematic.CinematicError):
            return False

    def execute(self, context):
        try:
            source = asset_tag(context)
        except (OSError, ValueError, AttributeError, remote_cinematic.CinematicError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        context.window_manager.nwo_haloscript.cinematic.tag_override = source
        sync(context, force=True)
        return {'FINISHED'}


def draw(layout, context, session, busy=False):
    props = context.window_manager.nwo_haloscript.cinematic
    project = utils.get_project()
    if not project or project.game not in remote_cinematic.SUPPORTED_GAMES:
        layout.label(text='Cinematic controls require Halo 3 or later', icon='INFO')
        return
    layout = layout.column(align=True)
    box = layout.box()
    box.label(text='Cinematic Tag')
    box = box.column(align=True)
    row = box.row(align=True)
    row.prop(props, 'tag_override', text='')
    row.operator('nwo.get_tags_list', text='', icon='VIEWZOOM').list_type = 'haloscript_cinematic'
    row.operator('nwo.haloscript_browse_cinematic', text='', icon='FILE_FOLDER')
    box.operator('nwo.haloscript_cinematic_use_asset', icon='SEQUENCE')
    ready = session is not None and session.info().state == 'connected' and not busy
    try:
        info = info_for(context)
        layout.label(text=info.name, icon='SEQUENCE')
    except (OSError, ValueError, AttributeError, remote_cinematic.CinematicError) as exc:
        info = None
        layout.label(text=str(exc)[:90])
    row = layout.row(align=True)
    row.prop(props, 'loop')
    row.prop(props, 'reset')
    row.operator('nwo.haloscript_cinematic_options', text='Refresh', icon='FILE_REFRESH')
    layout.prop(props, 'game_camera')
    if project.game in remote_cinematic.NATIVE_GAMES:
        layout.prop(props, 'prune')
    actions = layout.column(align=True)
    row = actions.row(align=True)
    row.enabled = ready and info is not None
    row.operator('nwo.haloscript_cinematic_action', text='Play Cinematic', icon='PLAY').action = 'PLAY'
    checked = row.row(align=True)
    checked.enabled = ready and info is not None and any(s.checked for s in props.scenes)
    checked.operator('nwo.haloscript_cinematic_action', text='Play Checked', icon='CHECKBOX_HLT').action = 'CHECKED'
    current = None
    shot = None
    detail = ''
    if info is not None:
        try:
            current = current_scene(context, info)
            shot = current_shot(context, current)
        except (OSError, ValueError, AttributeError, remote_cinematic.CinematicError) as exc:
            detail = str(exc)
    row = actions.row(align=True)
    scene_button = row.row(align=True)
    scene_button.enabled = ready and current is not None
    scene_button.operator('nwo.haloscript_cinematic_action', text='Play Current Scene').action = 'CURRENT_SCENE'
    shot_button = row.row(align=True)
    shot_button.enabled = ready and shot is not None
    shot_button.operator('nwo.haloscript_cinematic_action', text='Play Current Shot').action = 'CURRENT_SHOT'
    if current is not None and shot is not None:
        layout.label(text=f'Blender: {current.name} / Shot {shot}')
    elif detail and utils.get_scene_props().asset_type == 'cinematic':
        layout.label(text=detail[:100])
    row = actions.row(align=True)
    row.enabled = ready
    row.operator('nwo.haloscript_cinematic_action', text='Stop', icon='PAUSE').action = 'STOP'
    row.operator('nwo.haloscript_cinematic_action', text='Pause / Resume').action = 'PAUSE'
    if project.game in remote_cinematic.NATIVE_GAMES:
        row.operator('nwo.haloscript_cinematic_action', text='Step').action = 'STEP'
    else:
        layout.label(text='Pause / Resume affects the whole simulation')
    row = layout.row(align=True)
    row.enabled = ready
    row.operator('nwo.haloscript_cinematic_action', text='Show Current Shot').action = 'SHOW_SHOT'
    row.operator('nwo.haloscript_cinematic_action', text='Rebuild Lighting').action = 'REBUILD_LIGHTING'
    if info is None:
        return
    row = layout.row(align=True)
    row.operator('nwo.haloscript_cinematic_options', text='Select All', icon='CHECKBOX_HLT').action = 'ALL'
    row.operator('nwo.haloscript_cinematic_options', text='Clear Checked', icon='CHECKBOX_DEHLT').action = 'NONE'
    selected = [s for s in props.scenes if s.checked]
    shots = sum(sum(v.checked for v in s.shots) or len(s.shots) for s in selected)
    layout.label(text=f'Selected: {len(selected)} scene{"s" if len(selected) != 1 else ""}, {shots} shot{"s" if shots != 1 else ""}')
    for scene in props.scenes:
        box = layout.box()
        row = box.row(align=True)
        row.prop(scene, 'expanded', text='', emboss=False, icon='TRIA_DOWN' if scene.expanded else 'TRIA_RIGHT')
        row.prop(scene, 'checked', text=scene.name)
        if scene.expanded:
            box = box.column(align=True)
            box.label(text='No shots checked = whole scene')
            for shot in scene.shots:
                box.prop(shot, 'checked', text=f'Shot {shot.number}')


def clear():
    global _loaded
    _loaded = None


property_classes = (NWO_HaloScriptCinematicShot, NWO_HaloScriptCinematicScene, NWO_HaloScriptCinematicProperties)
operator_classes = (NWO_OT_HaloScriptCinematicOptions, NWO_OT_HaloScriptBrowseCinematic,
                    NWO_OT_HaloScriptCinematicUseAsset)
