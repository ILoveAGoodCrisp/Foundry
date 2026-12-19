"""Retain legacy animation settings when a clip becomes its own blend file."""
from pathlib import Path
from types import SimpleNamespace
import xml.etree.ElementTree as ET

from .exceptions import ExportCancelled


PLAYBACK_SETTING_NAMES = (
    'author_type', 'weight', 'loop_frame_index',
    'disable_interpolation_in', 'disable_interpolation_out',
    'disable_mode_ik', 'disable_weapon_ik', 'disable_weapon_aim',
    'disable_look_screen', 'disable_transition_adjustment', 'force_weapon_ik_on',
    'enable_animated_source_interpolation', 'disable_ik_sets', 'disable_ik_chains',
    'translate_and_scale_root_only', 'enable_blend_out_on_replacement_anims',
    'override_player_input_with_motion', 'disable_subframe_interp_on_loop',
    'override_blend_in_time', 'override_blend_out_time', 'pca_group_name', 'pca_best_quality',
)

SETTING_NAMES = ('animation_type', 'animation_movement_data', 'animation_space',
                 'compression', 'pose_overlay', 'pose_overlay_source', 'blend_screen',
                 'source_authoring_data', *PLAYBACK_SETTING_NAMES)


def copy_settings(scene, source):
    target = scene.single_animation_settings
    for name in SETTING_NAMES:
        # Preserve saved enum values even if the current game's menu hides them;
        # export validation must reject unsupported choices, not replace them.
        stored = source.get(name) if hasattr(source, 'get') else None
        if isinstance(stored, int) and not isinstance(stored, bool):
            target[name] = stored
        else:
            setattr(target, name, getattr(source, name, getattr(target, name)))
    scene.animation_overlay = target.animation_type == 'overlay'
    scene.single_animation_settings_source = 'EXPLICIT'
    if hasattr(source, 'animation_renames'):
        target.animation_renames.clear()
        for alias in source.animation_renames:
            target.animation_renames.add().name = alias.name
    return target


def _graph_candidates(scene, game, tags_root, data_root):
    extension = '.model_animations' if game == 'halo1' else '.model_animation_graph'
    template = scene.template_model_animation_graph.strip()
    if template:
        yield Path(tags_root, template)
    if scene.parent_sidecar:
        sidecar = Path(data_root, scene.parent_sidecar)
        if sidecar.is_file():
            for output in ET.parse(sidecar).iter('OutputTag'):
                if output.get('Type') in {'model_animation_graph', 'model_animations'} and output.text:
                    yield Path(tags_root, output.text.strip()).with_suffix(extension)
    if scene.parent_asset:
        parent = Path(data_root, scene.parent_asset).resolve()
        if parent.is_relative_to(Path(data_root).resolve()):
            yield Path(tags_root, parent.relative_to(Path(data_root).resolve())).with_suffix(extension)


def resolve_settings(scene, game, name):
    """Recover old single clips from a matching graph, or require explicit settings."""
    if scene.single_animation_settings_source == 'EXPLICIT':
        return _validated(scene.single_animation_settings, game, name)
    from . import utils
    from .tags.animation import AnimationTag
    from .tags.animation_names import compiled_animation_name_key
    from .tags.backend import read_only_tags

    key = compiled_animation_name_key(name, game)
    seen = set()
    try:
        for path in _graph_candidates(scene, game, utils.get_tags_path(), utils.get_data_path()):
            path = path.resolve()
            if path in seen or not path.is_file():
                continue
            seen.add(path)
            with read_only_tags(), AnimationTag(path=path) as graph:
                matches = [a for a in graph.get_animations()
                           if compiled_animation_name_key(a.name.tag_name, game) == key]
                if len(matches) != 1:
                    continue
                animation = matches[0]
                kind = animation.animation_type.name.lower()
                if kind == 'base' and animation.world_relative:
                    kind = 'world'
                movement = {0: 'none', 1: 'xy', 2: 'xyyaw', 3: 'xyzyaw', 4: 'full', 5: 'full'}.get(int(animation.frame_info_type))
                if kind not in {'base', 'overlay', 'replacement', 'world'} or movement is None:
                    raise ValueError(f'{name}: unsupported animation settings in {path}')
                compression_key = animation.name.tag_name.replace(':', ' ').casefold()
                compression = graph.animation_compressions().get(compression_key, 'Medium')
                screen = graph.blend_screens().get(animation.name.tag_name)
                space = 'object'
                if kind == 'replacement' and game in {'halo2', 'halo3', 'halo3odst'}:
                    corrections = animation.shared_element.SelectField('object-space parent nodes')
                    if corrections is not None and corrections.Elements.Count:
                        space = 'local'
                elif kind == 'replacement' and game == 'reach':
                    if graph.replacement_corrections_match_automatic(animation.index):
                        space = 'local'
                settings = copy_settings(scene, SimpleNamespace(
                    animation_type=kind, animation_movement_data=movement, animation_space=space,
                    compression=compression, pose_overlay=animation.is_pose_overlay,
                    pose_overlay_source='pose' if animation.is_pose_overlay else 'time',
                    blend_screen=screen.label if screen is not None else '', source_authoring_data=''))
                return _validated(settings, game, name)
    except (OSError, ValueError, ET.ParseError) as exc:
        raise ExportCancelled(f'Cannot recover settings for {name}: {exc}') from exc
    raise ExportCancelled(
        f'{name}: animation type and movement settings are missing. Select Custom Settings '
        'in the Single Animation asset settings, or provide a parent/template graph containing this animation')


def _validated(settings, game, name):
    from .game_capabilities import validate_legacy_animation
    try:
        if settings.animation_movement_data not in {'none', 'xy', 'xyyaw', 'xyzyaw', 'full'}:
            raise ValueError(f'{name}: select a valid movement mode in Single Animation settings')
        if settings.animation_space not in {'object', 'local'}:
            raise ValueError(f'{name}: select a valid replacement space in Single Animation settings')
        if settings.compression not in {'Medium', 'Rough', 'Uncompressed'}:
            raise ValueError(f'{name}: select valid compression in Single Animation settings')
        validate_legacy_animation(settings, game, name)
    except ValueError as exc:
        raise ExportCancelled(str(exc)) from exc
    return settings


def draw_settings(layout, scene):
    from . import utils
    layout.prop(scene, 'single_animation_settings_source', text='Animation Settings')
    if scene.single_animation_settings_source == 'EXPLICIT':
        settings = scene.single_animation_settings
        layout.prop(settings, 'animation_type')
        if settings.animation_type in {'base', 'world'}:
            layout.prop(settings, 'animation_movement_data')
        elif settings.animation_type == 'replacement':
            layout.prop(settings, 'animation_space')
        if utils.get_game() != 'halo1':
            layout.prop(settings, 'compression')
        if utils.get_game() in {'halo3', 'halo3odst'}:
            box = layout.box()
            box.label(text='Playback Settings')
            box.prop(settings, 'author_type', expand=True)
            column = box.column()
            column.enabled = settings.author_type == 'BLENDER'
            for name in ('weight', 'loop_frame_index', 'disable_interpolation_in',
                         'disable_interpolation_out', 'disable_mode_ik', 'disable_weapon_ik',
                         'disable_weapon_aim', 'disable_look_screen',
                         'disable_transition_adjustment', 'force_weapon_ik_on'):
                column.prop(settings, name)
