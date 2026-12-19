from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import lru_cache
from math import ceil
from pathlib import Path

import bpy
from mathutils import Matrix

from ... import utils
from ...file_browser import tag_file_filter
from ...tags.animation import AnimationTag, AnimationType
from ...tags.animation_graph import AnimationGraphTag
from ...tags.animation_names import REACH_PLUS_GAMES, animation_name_key
from ...tags.backend import read_only_tags
from ...tags.model import ModelDocument
from ...tags.object import ObjectDocument
from . import preview_objects


GRAPH_EXTENSIONS = {'.model_animations', '.model_animation_graph'}
TAG_ERRORS = (OSError, ValueError, RuntimeError, TypeError, KeyError)
SETTINGS_KEY = 'animation_preview_settings'
SETTINGS_FIELDS = ('graph_path', 'animation_name', 'base_animation_name', 'root_translation_scale_only', 'no_root_movement',
                   'load_sync_participant', 'load_weapon', 'weapon_path', 'bake_ik', 'bake_replacement_corrections',
                   'apply_object_space_offsets', 'speed_scale', 'constant_interpolation',
                   'load_vehicle', 'vehicle_path', 'load_materials', 'clear_temp_objects')


def _tag_file(path):
    path = path.strip().strip('"')
    if path.startswith('//'):
        path = bpy.path.abspath(path)
    return (Path(utils.get_tags_path()) / path).resolve()


@contextmanager
def _tag_project(path):
    root = utils.get_tags_path()
    if root and path.is_relative_to(Path(root).resolve()):
        yield utils.get_game()
        return
    try:
        utils.set_import_context_from_filepath(path)
        yield utils.get_game()
    finally:
        utils.clear_external_project()


def _model_graph(path, root, game):
    with ModelDocument(path, tags_root=root, game=game, must_exist=True) as model:
        reference = model.reference_animation.Path
        return (Path(reference.Filename) if reference else None, model.get_render_model())


def _object_graph(path):
    with _tag_project(path) as game, read_only_tags():
        root = utils.get_tags_path()
        with ObjectDocument(path, tags_root=root, game=game, must_exist=True) as obj:
            if game == 'halo1':
                render, _, graph, _ = obj.get_halo1_model_paths()
                return Path(graph) if graph else None, render
            model = obj.reference_model.Path
        return _model_graph(model, root, game) if model else (None, '')


def _sibling_render_model(graph):
    extensions = ('.gbxmodel', '.model') if graph.suffix.lower() == '.model_animations' else ('.render_model',)
    return next((str(model) for ext in extensions if (model := graph.with_suffix(ext)).is_file()), '')


def _original_preview_graph(armature, errors):
    missing = None
    for source in dict.fromkeys((armature.get('foundry_source_object_tag', ''), armature.nwo.cinematic_object)):
        if not source.strip():
            continue
        try:
            path = _tag_file(source)
            if path.is_file():
                graph, render = _object_graph(path)
                if graph is not None:
                    if graph.is_file():
                        return graph, render
                    missing = missing or (graph, render)
        except TAG_ERRORS as exc:
            errors.append(str(exc))

    if source := armature.nwo.node_order_source:
        try:
            render = _tag_file(source)
            with _tag_project(render) as game, read_only_tags():
                graph = render.with_suffix('.model_animations' if game == 'halo1' else '.model_animation_graph')
                model = render.with_suffix('.model')
                if game != 'halo1' and model.is_file():
                    path, _ = _model_graph(model, utils.get_tags_path(), game)
                    if path is not None and path.is_file():
                        return path, str(render)
                if graph.is_file():
                    return graph, str(render)
        except TAG_ERRORS as exc:
            errors.append(str(exc))
    return missing


def resolve_preview_graph(armature, graph_path='', *, allow_missing=False, prefer_original=False):
    """Return the graph and its render model for skeleton defaults."""
    if graph_path.strip():
        graph = _tag_file(graph_path)
        if graph.suffix.lower() not in GRAPH_EXTENSIONS:
            raise ValueError('Choose a .model_animation_graph or .model_animations tag')
        if not allow_missing and not graph.is_file():
            raise FileNotFoundError(f'Animation graph does not exist: {graph}')
        return graph, _sibling_render_model(graph)

    errors = []
    fallback = None
    if prefer_original and (original := _original_preview_graph(armature, errors)):
        if original[0].is_file():
            return original
        fallback = original

    root = utils.get_tags_path()
    if root and utils.valid_nwo_asset():
        asset = Path(utils.get_asset_path())
        game = utils.get_game()
        ext = '.model_animations' if game == 'halo1' else '.model_animation_graph'
        graph = Path(root, asset, asset.name + ext).resolve()
        fallback = graph, _sibling_render_model(graph)
        if graph.is_file():
            return fallback
        model = graph.with_suffix('.model')
        if game != 'halo1' and model.is_file():
            try:
                with read_only_tags():
                    graph, render = _model_graph(model, root, game)
                if graph is not None:
                    if graph.is_file():
                        return graph, render
                    fallback = graph, render
            except TAG_ERRORS as exc:
                errors.append(str(exc))

    if allow_missing and fallback is not None:
        return fallback

    if not prefer_original and (original := _original_preview_graph(armature, errors)):
        if original[0].is_file():
            return original
        fallback = fallback or original
    if allow_missing and fallback is not None:
        return fallback
    if errors:
        raise ValueError(f'Could not resolve the animation graph: {errors[0]}')
    raise ValueError('No animation graph found for the asset or armature. Enter an Animation Graph path.')


@dataclass(frozen=True)
class PreviewClipSource:
    path: Path
    name: str
    animation_type: AnimationType


@lru_cache(maxsize=24)
def _read_preview_graph(path, _mtime_ns, _size):
    with _tag_project(path), read_only_tags(), AnimationTag(path=path) as graph:
        clips = tuple(PreviewClipSource(path, clip.name.tag_name.replace(':', ' '), clip.animation_type)
                      for clip in graph.get_animations() if clip.has_preview_frames and clip.name.tag_name)
        parent = graph.parent_graph()
        return clips, graph.has_preview_ik(), Path(parent.Filename) if parent else None


def preview_clip_sources(path):
    """Index playable clips by name, keeping the closest graph's definition."""
    clips = {}
    has_ik = False
    seen = set()
    while path is not None:
        path = Path(path).resolve()
        if path in seen:
            break
        try:
            stat = path.stat()
            local, local_ik, parent = _read_preview_graph(path, stat.st_mtime_ns, stat.st_size)
        except TAG_ERRORS:
            if not seen:
                raise
            break
        seen.add(path)
        for clip in local:
            clips.setdefault(animation_name_key(clip.name), clip)
        has_ik |= local_ik
        path = parent
    return clips, has_ik


def _preview_graph_info(path):
    clips, has_ik = preview_clip_sources(path)
    return {clip.name: clip.animation_type for _, clip in sorted(clips.items())}, has_ik


def _search_armature(properties, context):
    if context is None:
        return None
    if hasattr(properties, 'recompile'):
        from .current_preview import current_preview

        session = current_preview(context.scene)
        return session.armature if session is not None else _animation_panel_target(context)[1]
    return context.object


def _search_clips(properties, context):
    armature = _search_armature(properties, context)
    if armature is None:
        return {}
    try:
        path, _ = resolve_preview_graph(armature, properties.graph_path)
        return _preview_graph_info(path)[0]
    except TAG_ERRORS:
        return {}


def _animation_name_search(properties, context, _edit_text):
    return tuple(_search_clips(properties, context))


def _base_animation_name_search(properties, context, _edit_text):
    return tuple(name for name, clip_type in _search_clips(properties, context).items()
                 if clip_type in (AnimationType.NONE, AnimationType.BASE))


class PlaybackState:
    def __init__(self, scene, armature):
        self.frame = scene.frame_current, scene.frame_subframe
        self.preview_range = scene.use_preview_range, scene.frame_preview_start, scene.frame_preview_end
        self.pose_position = armature.data.pose_position
        data = armature.animation_data
        self.binding = (data.action, data.action_slot, data.last_slot_identifier, data.use_nla) if data else None
        self.pose = {bone.name: (bone.rotation_mode, bone.matrix_basis.copy()) for bone in armature.pose.bones}
        self.controls = {}
        for bone in armature.pose.bones:
            if bone.name == 'CTRL_settings':
                keys = list(bone.keys())
            elif bone.bone.get('foundry_foot_roll') == 'control':
                keys = ('Bank', 'Heel Swivel', 'Toe Swivel', 'Toe Bend')
            else:
                continue
            self.controls[bone.name] = {key: bone[key] for key in keys if isinstance(bone.get(key), (bool, int, float))}

    def restore(self, scene, armature):
        if armature is not None:
            if self.binding is None:
                if armature.animation_data is not None:
                    armature.animation_data_clear()
            else:
                action, slot, identifier, use_nla = self.binding
                data = armature.animation_data_create()
                data.action = action if action is not None and action.name in bpy.data.actions else None
                if data.action is not None:
                    data.action_slot = slot
                data.last_slot_identifier = identifier
                data.use_nla = use_nla
            armature.data.pose_position = self.pose_position
            for name, (mode, matrix) in self.pose.items():
                bone = armature.pose.bones.get(name)
                if bone is not None:
                    bone.rotation_mode = mode
                    bone.matrix_basis = matrix
            for name, values in self.controls.items():
                bone = armature.pose.bones.get(name)
                if bone is not None:
                    for key, value in values.items():
                        bone[key] = value
        enabled, start, end = self.preview_range
        scene.use_preview_range = True
        scene.frame_preview_start, scene.frame_preview_end = start, end
        scene.use_preview_range = enabled
        scene.frame_set(self.frame[0], subframe=self.frame[1])


def _load_preview(context, armature, graph_path, render_model, animation_name, *,
                  base_animation_name='', root_translation_scale_only=False, no_root_movement=False,
                  bake_replacement_corrections=True, apply_object_space_offsets=True,
                  read_sync_action=False, update_timeline=True):
    from ..rigging.create_rig import armature_has_control_rig, bake_imported_actions_to_control_rig

    ignore_final_frame = update_timeline and utils.get_prefs().ignore_final_frame
    graph_path = Path(graph_path).resolve()
    clips, _ = preview_clip_sources(graph_path)
    source = clips.get(animation_name_key(animation_name))
    if source is None:
        raise ValueError(f'Choose an animation from the graph or its parents: {animation_name}')
    base = None
    if base_animation_name.strip() and source.animation_type in (AnimationType.OVERLAY, AnimationType.REPLACEMENT):
        base = clips.get(animation_name_key(base_animation_name))
        if base is None or base.animation_type not in (AnimationType.NONE, AnimationType.BASE):
            raise ValueError(f'Choose a base animation for the preview: {base_animation_name}')

    sync = None
    with _tag_project(graph_path) as game, read_only_tags(), ExitStack() as stack:
        graph = stack.enter_context(AnimationTag(path=source.path))
        if read_sync_action and game in REACH_PLUS_GAMES:
            try:
                if source.path != graph_path:
                    with AnimationGraphTag(path=graph_path) as root:
                        sync = preview_objects.find_sync_action(root, animation_name)
                if sync is None:
                    sync = preview_objects.find_sync_action(graph, animation_name)
            except TAG_ERRORS as exc:
                utils.print_warning(f'Could not read sync actions in {graph_path.name}: {exc}')
        base_graph = (stack.enter_context(AnimationTag(path=base.path))
                      if base is not None and base.path != source.path else None)
        result = graph.to_blender(
            render_model, armature, '', metadata=graph.import_metadata(),
            scale_animations_to_skeleton=root_translation_scale_only,
            preview_name=source.name, preview_base_name=base.name if base is not None else '',
            preview_base_graph=base_graph,
            preview_skip_final_base_frame=ignore_final_frame, no_root_movement=no_root_movement,
            preview_bake_replacement_corrections=bake_replacement_corrections,
            preview_apply_object_space_offsets=apply_object_space_offsets,
        )
        if not result or not result[0]:
            raise ValueError('The graph has no animation to preview')

    action = result[0][0]
    slot = action.slots[0]
    scene = context.scene
    state = PlaybackState(scene, armature)
    paths = {curve.data_path for curve in utils.get_fcurves(action, slot)}
    bones = [bone for bone in armature.pose.bones if bone.path_from_id('rotation_quaternion') in paths]
    try:
        for bone in bones:
            bone.rotation_mode = 'QUATERNION'
        has_control_rig = armature_has_control_rig(armature)
        if has_control_rig:
            bake_imported_actions_to_control_rig(context, armature, [action])
        animation_data = armature.animation_data_create()
        for bone in armature.pose.bones:
            bone.matrix_basis = Matrix.Identity(4)
        animation_data.action = action
        animation_data.action_slot = slot
        action.use_fake_user = False
        if armature.data.pose_position == 'REST':
            armature.data.pose_position = 'POSE'
        if has_control_rig:
            utils.reset_control_rig_props(armature)
        if update_timeline:
            start, end = int(action.frame_start), int(action.frame_end)
            scene.use_preview_range = True
            scene.frame_preview_start = start
            scene.frame_preview_end = end
            scene.frame_set(start)
    except Exception:
        state.restore(scene, armature)
        bpy.data.actions.remove(action)
        raise
    return action, sync


class PreviewOptions:
    animation_name: bpy.props.StringProperty(
        name='Animation', description='Search the animation graph and its parents',
        search=_animation_name_search, search_options={'SUGGESTION'}, options={'SKIP_SAVE'},
    )
    base_animation_name: bpy.props.StringProperty(
        name='Base Animation', description='Optional base animation from the graph or its parents to play under the selected clip',
        search=_base_animation_name_search, search_options={'SUGGESTION'}, options={'SKIP_SAVE'},
    )
    graph_path: bpy.props.StringProperty(
        name='Animation Graph', description='Optional graph override. Accepts a full path or a path relative to tags',
        options={'SKIP_SAVE'},
    )
    speed_scale: bpy.props.FloatProperty(
        name='Speed Scale',
        description='Play at this multiple of normal speed. For example, 0.5 plays at half speed',
        default=1.0, min=0.01, soft_min=0.1, soft_max=4.0, options={'SKIP_SAVE'},
    )
    constant_interpolation: bpy.props.BoolProperty(
        name='Constant Interpolation',
        description='Hold each keyed pose until the next keyframe',
        default=False, options={'SKIP_SAVE'},
    )
    root_translation_scale_only: bpy.props.BoolProperty(
        name='Root Translation / Scale Only',
        description='Applies translation and scale to root/pedestal bones and their direct children, '
                    'with idle-based foot height correction',
        default=False, options={'SKIP_SAVE'},
    )
    no_root_movement: bpy.props.BoolProperty(
        name='No Root Movement',
        description='Skip the root movement stored in the graph so locomotion plays in place',
        default=False, options={'SKIP_SAVE'},
    )
    load_sync_participant: bpy.props.BoolProperty(
        name='Load Sync Action Participant',
        description='Preview the other participant and the weapon used in the sync action',
        options={'SKIP_SAVE'},
    )
    load_weapon: bpy.props.BoolProperty(
        name='Load Weapon',
        description='Load a weapon matching the animation’s weapon class and type',
        options={'SKIP_SAVE'},
    )
    bake_ik: bpy.props.BoolProperty(
        name='Bake IK', description='Bake enabled weapon and mode IK into the preview action',
        default=True, options={'SKIP_SAVE'},
    )
    apply_object_space_offsets: bpy.props.BoolProperty(
        name='Apply Object-Space Offsets',
        description='Apply the overlay’s recorded model-space bone adjustments during playback',
        default=True, options={'SKIP_SAVE'},
    )
    bake_replacement_corrections: bpy.props.BoolProperty(
        name='Bake Replacement Corrections',
        description='Bake the object-space parent offsets recorded by replacement correction nodes',
        default=True, options={'SKIP_SAVE'},
    )
    weapon_path: bpy.props.StringProperty(
        name='Weapon', description='Optional weapon tag override. Accepts a full path or a path relative to tags',
        search=preview_objects.weapon_search, search_options={'SUGGESTION'}, options={'SKIP_SAVE'},
    )
    load_vehicle: bpy.props.BoolProperty(
        name='Load Vehicle',
        description='Load a temporary vehicle for the animation’s seat',
        options={'SKIP_SAVE'},
    )
    vehicle_path: bpy.props.StringProperty(
        name='Vehicle', description='Optional .vehicle tag override. Accepts a full path or a path relative to tags',
        search=preview_objects.vehicle_search, search_options={'SUGGESTION'}, options={'SKIP_SAVE'},
    )
    load_materials: bpy.props.BoolProperty(
        name='Load Materials',
        description='Load materials and textures for imported preview objects',
        default=True, options={'SKIP_SAVE'},
    )
    clear_temp_objects: bpy.props.BoolProperty(
        name='Clear Temp Objects',
        description='Remove temporary objects from previous previews when loading an animation',
        default=True, options={'SKIP_SAVE'},
    )

class NWO_OT_BrowsePreviewAnimationGraph(bpy.types.Operator):
    bl_idname = 'nwo.browse_preview_animation_graph'
    bl_label = 'Select Animation Graph'
    bl_description = "Browse the active project's tags for an animation graph"

    directory: bpy.props.StringProperty(subtype='DIR_PATH', options={'SKIP_SAVE'})
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        self._target = context.animation_preview_options
        self._tags_root = utils.get_tags_path()
        self.directory = self._tags_root
        self.filter_glob = tag_file_filter('model_animations' if utils.get_game() == 'halo1' else 'model_animation_graph')
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        target = getattr(self, '_target', None)
        if target is None:
            return {'CANCELLED'}
        path = Path(bpy.path.abspath(self.filepath)).resolve()
        if path.suffix.lower() not in GRAPH_EXTENSIONS or not path.is_file():
            self.report({'WARNING'}, 'Select an existing Halo animation graph tag')
            return {'CANCELLED'}
        if self._tags_root:
            root = Path(self._tags_root).resolve()
            if path.is_relative_to(root):
                path = path.relative_to(root)
        try:
            target.graph_path = str(path)
        except ReferenceError:
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_PreviewAnimation(PreviewOptions, bpy.types.Operator):
    bl_idname = 'nwo.preview_animation'
    bl_label = 'Preview Animation'
    bl_description = 'Load an animation from a Halo graph onto this armature for preview'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        armature = context.object
        if armature is None or armature.type != 'ARMATURE' or not armature.is_editable:
            return False
        if armature.mode == 'EDIT':
            cls.poll_message_set('Leave armature Edit Mode to preview an animation')
            return False
        if armature.animation_data and armature.animation_data.use_tweak_mode:
            cls.poll_message_set('Leave NLA Tweak Mode to preview an animation')
            return False
        return True

    def invoke(self, context, event):
        settings = context.scene.nwo.get(SETTINGS_KEY, {})
        for name in SETTINGS_FIELDS:
            if name in settings and not self.properties.is_property_set(name):
                setattr(self, name, settings[name])
        return context.window_manager.invoke_props_dialog(self, width=510, confirm_text='Preview')

    def draw(self, context):
        draw_preview_options(self.layout, self, context.object)

    def execute(self, context):
        action = run_preview(context, context.object, self, self.report)
        return {'FINISHED'} if action is not None else {'CANCELLED'}


def draw_preview_options(layout, props, armature, *, managed=False, authored_type=None):
    graph = None
    game = utils.get_game()
    error = ''
    animation_types = {}
    has_ik = False
    try:
        graph, _ = resolve_preview_graph(armature, props.graph_path, allow_missing=managed)
        if graph.is_file():
            with _tag_project(graph) as game:
                clips, has_ik = _preview_graph_info(graph)
            animation_types = {animation_name_key(name): clip_type for name, clip_type in clips.items()}
        if managed and animation_name_key(props.animation_name) not in animation_types:
            layout.label(text='The current animation will be compiled on preview', icon='INFO')
        elif not animation_types:
            error = 'The graph contains no animations'
    except TAG_ERRORS as exc:
        error = str(exc)

    graph_row = layout.row(align=True)
    graph_row.prop(props, 'graph_path', placeholder='Use the asset or original object tag')
    target = props.properties if isinstance(props, bpy.types.Operator) else props
    graph_row.context_pointer_set('animation_preview_options', target)
    graph_row.operator_context = 'INVOKE_DEFAULT'
    graph_row.operator('nwo.browse_preview_animation_graph', text='', icon='FILE_FOLDER')
    if error:
        layout.label(text=error, icon='INFO')
    elif graph is not None and not props.graph_path.strip():
        layout.label(text=graph.name, icon='FILE')
    if managed:
        layout.label(text=props.animation_name, icon='ACTION')
    else:
        row = layout.row()
        row.enabled = bool(animation_types)
        row.prop(props, 'animation_name', placeholder='Search animations')
    clip_type = animation_types.get(animation_name_key(props.animation_name), authored_type)
    if clip_type in (AnimationType.OVERLAY, AnimationType.REPLACEMENT):
        layout.prop(props, 'base_animation_name', placeholder='Search base animations')
    timing = layout.column(align=True)
    timing.prop(props, 'speed_scale')
    timing.prop(props, 'constant_interpolation')
    options = layout.column(align=True)
    options.prop(props, 'root_translation_scale_only')
    options.prop(props, 'no_root_movement')
    supports_sync = game in REACH_PLUS_GAMES
    load_sync = supports_sync and props.load_sync_participant
    if game != 'halo1':
        corrections_row = options.row()
        corrections_row.active = load_sync or clip_type == AnimationType.REPLACEMENT
        corrections_row.prop(props, 'bake_replacement_corrections')
    if supports_sync:
        offsets_row = options.row()
        offsets_row.active = clip_type == AnimationType.OVERLAY or load_sync
        offsets_row.prop(props, 'apply_object_space_offsets')
        options.prop(props, 'load_sync_participant')
    options.prop(props, 'load_weapon')
    if props.load_weapon:
        options.prop(props, 'weapon_path', placeholder='Match the animation')
    load_vehicle = False
    if graph is not None and preview_objects.uses_vehicle_seat(graph, props.animation_name):
        options.prop(props, 'load_vehicle')
        load_vehicle = props.load_vehicle
        if load_vehicle:
            options.prop(props, 'vehicle_path', placeholder='Match the animation’s seat')
    ik_row = options.row()
    ik_row.active = has_ik and (props.load_weapon or load_sync or load_vehicle)
    ik_row.prop(props, 'bake_ik')
    material_row = options.row()
    material_row.active = props.load_weapon or load_sync or load_vehicle
    material_row.prop(props, 'load_materials')
    options.prop(props, 'clear_temp_objects')


def _set_preview_timing(action, origin, speed_scale, constant_interpolation):
    def scaled_frame(frame):
        return origin + (frame - origin) / speed_scale

    scale_time = speed_scale != 1.0
    for slot in action.slots:
        for curve in utils.get_fcurves(action, slot) or ():
            for key in curve.keyframe_points:
                if scale_time:
                    key.co.x = scaled_frame(key.co.x)
                    key.handle_left.x = scaled_frame(key.handle_left.x)
                    key.handle_right.x = scaled_frame(key.handle_right.x)
                if constant_interpolation:
                    key.interpolation = 'CONSTANT'
            curve.update()
    if scale_time and action.use_frame_range:
        action.frame_range = scaled_frame(action.frame_start), scaled_frame(action.frame_end)


def run_preview(context, armature, props, report, *, resolved=None):
    if not props.animation_name.strip():
        report({'WARNING'}, 'Choose an animation to preview')
        return None
    options = dict(root_translation_scale_only=props.root_translation_scale_only,
                   no_root_movement=props.no_root_movement,
                   bake_replacement_corrections=props.bake_replacement_corrections,
                   apply_object_space_offsets=props.apply_object_space_offsets)
    try:
        graph, render = resolved or resolve_preview_graph(armature, props.graph_path)
        action, sync = _load_preview(context, armature, graph, render, props.animation_name,
                                     base_animation_name=props.base_animation_name,
                                     read_sync_action=props.load_sync_participant, **options)
    except TAG_ERRORS as exc:
        report({'ERROR'}, str(exc))
        return None
    scene = context.scene
    if props.clear_temp_objects:
        preview_objects.clear_temporary_objects(scene, armature)
    adjust_timing = props.speed_scale != 1.0 or props.constant_interpolation
    existing_actions = set(bpy.data.actions) if adjust_timing and sync is not None else None
    load_objects = sync is not None or props.load_weapon or props.load_vehicle
    if load_objects:
        with preview_objects.preserve_selection(context):
            mode_target = None
            if props.load_vehicle:
                try:
                    seat = preview_objects.select_vehicle(graph, props.animation_name, props.vehicle_path)
                    if seat is not None:
                        target, aligned = preview_objects.load_vehicle(
                            context, armature, seat, load_materials=props.load_materials,
                        )
                        if aligned:
                            mode_target = target
                        else:
                            report({'WARNING'}, f'Loaded {seat.path.name} at the armature origin because its seat marker is unavailable')
                except TAG_ERRORS as exc:
                    report({'WARNING'}, str(exc))
            loaded_class_weapon = False
            if sync is not None:
                try:
                    loaded_class_weapon = preview_objects.load_sync_participant(
                        context, armature, graph, render, sync, load_materials=props.load_materials,
                        bake_ik=props.bake_ik,
                        weapon_override=props.weapon_path if props.load_weapon else '', **options,
                    )
                except TAG_ERRORS as exc:
                    report({'WARNING'}, str(exc))
            if props.load_weapon and not loaded_class_weapon:
                try:
                    weapon = preview_objects.select_weapon(armature, graph, props.animation_name, props.weapon_path)
                    if weapon is None:
                        report({'WARNING'}, 'No weapon matches the animation')
                    else:
                        preview_objects.load_weapon(
                            context, armature, weapon, load_materials=props.load_materials, graph_path=graph,
                            bake_ik=props.bake_ik, mode_target=mode_target,
                            animation_name=props.animation_name, base_animation_name=props.base_animation_name,
                        )
                        mode_target = None
                except TAG_ERRORS as exc:
                    report({'WARNING'}, str(exc))
            if props.bake_ik and mode_target is not None:
                from .preview_weapon_ik import bake_weapon_ik

                try:
                    bake_weapon_ik(context, armature, None, graph, props.animation_name,
                                   base_name=props.base_animation_name, mode_target=mode_target)
                except TAG_ERRORS as exc:
                    report({'WARNING'}, str(exc))
    if adjust_timing:
        # IK baking and sync events use the original game frame numbers.
        origin = action.frame_start
        _set_preview_timing(action, origin, props.speed_scale, props.constant_interpolation)
        if existing_actions is not None:
            for companion_action in bpy.data.actions:
                if companion_action not in existing_actions and companion_action.get(preview_objects.TEMP_KEY):
                    _set_preview_timing(companion_action, origin, props.speed_scale, props.constant_interpolation)
        scene.frame_preview_end = ceil(action.frame_end)
    if load_objects or adjust_timing:
        scene.frame_set(scene.frame_current, subframe=scene.frame_subframe)
    scene.nwo[SETTINGS_KEY] = {name: getattr(props, name) for name in SETTINGS_FIELDS}
    report({'INFO'}, f'Loaded {action.name}')
    return action


def _animation_panel_target(context):
    from ...props.scene import last_used_compo_leaf

    scene_nwo = utils.get_scene_props()
    index = scene_nwo.active_animation_index
    if not 0 <= index < len(scene_nwo.animations):
        return None, None
    animation = scene_nwo.animations[index]
    if animation.animation_type == 'composite':
        leaf = last_used_compo_leaf.get(animation)
        animation = scene_nwo.animations.get(leaf.animation) if leaf is not None else None
        if animation is None or animation.animation_type == 'composite':
            return None, None

    rigs = [track.object for track in animation.action_tracks
            if track.action and track.object is not None and track.object.type == 'ARMATURE'
            and track.object.name in context.view_layer.objects]
    active_rig = utils.ultimate_armature_parent(context.object)
    main_rig = scene_nwo.main_armature
    if rigs:
        armature = next((rig for rig in (active_rig, main_rig) if rig in rigs), rigs[0])
    else:
        armature = active_rig or main_rig
    if (armature is None or armature.type != 'ARMATURE' or armature.mode == 'EDIT'
            or armature.name not in context.view_layer.objects or not armature.is_editable):
        return animation, None
    return animation, armature


def _animation_companion_graph(armature):
    if armature is not None:
        try:
            return resolve_preview_graph(armature)[0]
        except TAG_ERRORS:
            # Authored animations can use a weapon class or seat before export.
            pass
    return None


@lru_cache(maxsize=16)
def _sync_action_clips(path, _mtime_ns, _size):
    with _tag_project(path), read_only_tags(), AnimationGraphTag(path=path) as graph:
        return frozenset(animation_name_key(participant.animation)
                         for action in graph.sync_actions() for participant in action.participants)


def animation_panel_companions(context):
    animation, armature = _animation_panel_target(context)
    if animation is None:
        return False, False

    graph = _animation_companion_graph(armature)
    vehicle = False
    try:
        vehicle = preview_objects.uses_vehicle_seat(graph, animation.name)
    except TAG_ERRORS:
        pass

    sync = False
    if utils.get_game(use_external=False) in REACH_PLUS_GAMES:
        name = animation_name_key(animation.name)
        sync = bool({'sync_action', 'sync_actions'}.intersection(name.split(':')))
        if not sync and graph is not None:
            try:
                clip = preview_clip_sources(graph)[0].get(name)
                for path in dict.fromkeys((graph, clip.path if clip is not None else graph)):
                    stat = path.stat()
                    if name in _sync_action_clips(path, stat.st_mtime_ns, stat.st_size):
                        sync = True
                        break
            except TAG_ERRORS:
                pass
    return vehicle, sync


def _animation_panel_weapon_search(_properties, context, _edit_text):
    if context is None:
        return ()
    try:
        _, armature = _animation_panel_target(context)
        if armature is not None:
            return preview_objects.weapon_tag_paths(_animation_companion_graph(armature))
    except TAG_ERRORS:
        pass
    return ()


def _animation_panel_vehicle_search(_properties, context, _edit_text):
    if context is None:
        return ()
    try:
        animation, armature = _animation_panel_target(context)
        if animation is not None and armature is not None:
            return preview_objects.vehicle_tag_paths(_animation_companion_graph(armature), animation.name)
    except TAG_ERRORS:
        pass
    return ()


class _AnimationCompanionOperator:
    bl_options = {'UNDO'}

    bake_ik: bpy.props.BoolProperty(
        name='Bake Weapon IK', description='Bake enabled weapon IK markers, events and sets into the preview action',
        default=True, options={'SKIP_SAVE'},
    )
    load_materials: bpy.props.BoolProperty(
        name='Load Materials',
        description='Load materials and textures for imported objects',
        default=True, options={'SKIP_SAVE'},
    )
    keep_objects: bpy.props.BoolProperty(
        name='Keep Objects',
        description='Keep imported objects in the scene after switching animations',
        default=False, options={'SKIP_SAVE'},
    )

    @classmethod
    def poll(cls, context):
        if context.mode not in {'OBJECT', 'POSE'}:
            cls.poll_message_set('Switch to Object or Pose Mode to load animation objects')
            return False
        animation, armature = _animation_panel_target(context)
        if animation is None or armature is None:
            cls.poll_message_set('Select an animation and its armature')
            return False
        return True

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=460, confirm_text='Load')


class NWO_OT_LoadAnimationSyncParticipant(_AnimationCompanionOperator, bpy.types.Operator):
    bl_idname = 'nwo.load_animation_sync_participant'
    bl_label = 'Load Sync Actor'
    bl_description = 'Load and animate the other sync participant and load any weapon used by the sync action'

    graph_path: bpy.props.StringProperty(
        name='Animation Graph', description='Optional override for the graph defining the sync action',
        subtype='FILE_PATH', options={'SKIP_SAVE'},
    )
    bake_replacement_corrections: bpy.props.BoolProperty(
        name='Bake Replacement Corrections',
        description='Bake the object-space parent offsets in the companion’s replacement animation',
        default=True, options={'SKIP_SAVE'},
    )

    @classmethod
    def poll(cls, context):
        return utils.get_game(use_external=False) in REACH_PLUS_GAMES and super().poll(context)

    def draw(self, context):
        self.layout.prop(self, 'graph_path', placeholder='Use the asset or original object tag')
        self.layout.prop(self, 'bake_ik')
        self.layout.prop(self, 'bake_replacement_corrections')
        self.layout.prop(self, 'load_materials')
        self.layout.prop(self, 'keep_objects')

    def execute(self, context):
        animation, armature = _animation_panel_target(context)
        try:
            path, render_model = resolve_preview_graph(armature, self.graph_path)
            with _tag_project(path) as game, read_only_tags(), AnimationGraphTag(path=path) as graph:
                if game not in REACH_PLUS_GAMES:
                    raise ValueError('Choose a Reach or later animation graph')
                sync = preview_objects.find_sync_action(graph, animation.name)
            if sync is None:
                raise ValueError(f'No sync action for {animation.name} in {path.name}')
            with preview_objects.preserve_selection(context):
                preview_objects.load_sync_participant(
                    context, armature, path, render_model, sync, animation=animation,
                    bake_ik=self.bake_ik, bake_replacement_corrections=self.bake_replacement_corrections,
                    temporary=not self.keep_objects, load_materials=self.load_materials,
                )
            scene = context.scene
            scene.frame_set(scene.frame_current, subframe=scene.frame_subframe)
        except TAG_ERRORS as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_LoadAnimationVehicle(_AnimationCompanionOperator, bpy.types.Operator):
    bl_idname = 'nwo.load_animation_vehicle'
    bl_label = 'Load Vehicle'
    bl_description = 'Load a vehicle and align its seat to the selected animation rig'

    vehicle_path: bpy.props.StringProperty(
        name='Vehicle', description='Optional .vehicle tag override. Accepts a full path or a path relative to tags',
        search=_animation_panel_vehicle_search, search_options={'SUGGESTION'}, options={'SKIP_SAVE'},
    )
    bake_ik: bpy.props.BoolProperty(
        name='Bake Vehicle IK', description='Apply seat IK from the animation graph to a preview copy of the action',
        default=True, options={'SKIP_SAVE'},
    )

    def draw(self, context):
        self.layout.prop(self, 'vehicle_path', placeholder="Match the animation's seat")
        self.layout.prop(self, 'bake_ik')
        self.layout.prop(self, 'load_materials')
        self.layout.prop(self, 'keep_objects')

    def execute(self, context):
        from .preview_weapon_ik import bake_weapon_ik

        animation, armature = _animation_panel_target(context)
        graph = _animation_companion_graph(armature)
        try:
            seat = preview_objects.select_vehicle(graph, animation.name, self.vehicle_path)
            if seat is None:
                raise ValueError(f'No vehicle seat matches {animation.name}')
            with preview_objects.preserve_selection(context):
                target, aligned = preview_objects.load_vehicle(
                    context, armature, seat, temporary=not self.keep_objects, load_materials=self.load_materials,
                )
                if not aligned:
                    self.report({'WARNING'}, f'Loaded {seat.path.name} at the rig origin because its seat marker is unavailable')
                elif self.bake_ik and graph is not None:
                    try:
                        bake_weapon_ik(context, armature, None, graph, animation.name,
                                       animation=animation, mode_target=target)
                    except TAG_ERRORS as exc:
                        self.report({'WARNING'}, f'Could not bake vehicle IK: {exc}')
            scene = context.scene
            scene.frame_set(scene.frame_current, subframe=scene.frame_subframe)
        except TAG_ERRORS as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_LoadAnimationWeapon(_AnimationCompanionOperator, bpy.types.Operator):
    bl_idname = 'nwo.load_animation_weapon'
    bl_label = 'Load Weapon'
    bl_description = 'Load a weapon for the selected Foundry animation'

    weapon_path: bpy.props.StringProperty(
        name='Weapon', description='Optional weapon tag override. Accepts a full path or a path relative to tags',
        search=_animation_panel_weapon_search, search_options={'SUGGESTION'}, options={'SKIP_SAVE'},
    )

    def draw(self, context):
        self.layout.prop(self, 'weapon_path', placeholder='Match the animation')
        self.layout.prop(self, 'bake_ik')
        self.layout.prop(self, 'load_materials')
        self.layout.prop(self, 'keep_objects')

    def execute(self, context):
        animation, armature = _animation_panel_target(context)
        try:
            graph = _animation_companion_graph(armature)
            weapon = preview_objects.select_weapon(
                armature, graph, animation.name, self.weapon_path,
            )
            if weapon is None:
                raise ValueError(f'No weapon matches {animation.name}. Choose a weapon tag to load.')
            with preview_objects.preserve_selection(context):
                preview_objects.load_weapon(context, armature, weapon, temporary=not self.keep_objects,
                                            load_materials=self.load_materials, graph_path=graph, bake_ik=self.bake_ik,
                                            animation_name=animation.name, animation=animation)
        except TAG_ERRORS as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}
