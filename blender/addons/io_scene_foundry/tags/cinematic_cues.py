"""Script cue types shared by cinematic authoring and export."""
from pathlib import Path
import re

from .cinematic_script import script_from_text


HALO1_SCREEN_CUES = (
    ('SCREEN_FILTER', 'Screen Filter', 'Ramp light enhancement and desaturation'),
    ('SCREEN_TINT', 'Desaturation Tint', 'Set the colour used by the desaturation filter'),
    ('SCREEN_CONVOLUTION', 'Convolution', 'Ramp a full-screen convolution effect'),
    ('SCREEN_VIDEO', 'Video Noise', 'Set video noise and overbright'),
    ('SCREEN_CLEAR', 'Stop Screen Treatment', 'Return control of screen effects to the game'),
)
HALO2_REFLECTION_CUES = (
    ('ENV_ATTENUATION', 'Reflection Attenuation', 'Ramp environment map intensity on flagged shaders'),
    ('ENV_BITMAP', 'Reflection Bitmap', 'Replace the environment map on flagged shaders'),
    ('ENV_BITMAP_RESET', 'Reset Reflection Bitmap', 'Restore the default environment map'),
    ('ENV_TINT', 'Reflection Tint', 'Set perpendicular and parallel reflection colours on flagged shaders'),
    ('ENV_TINT_RESET', 'Reset Reflection Tint', 'Restore the default reflection colours'),
    ('ENV_DYNAMIC', 'Dynamic Reflections', 'Set dynamic reflections and filtering'),
)
CAMERA_PREDICT_CUE = ('CAMERA_PREDICT', 'Predict Camera Resources', 'Preload resources seen by the camera at a target frame')
MOVE_ATTACHMENTS_CUE = ('MOVE_ATTACHMENTS', 'Move Attached Objects', 'Move an actor’s children between its attachment markers')
HALO1_SCREEN_TYPES = {kind for kind, *_ in HALO1_SCREEN_CUES}
HALO2_RENDER_TYPES = {kind for kind, *_ in (*HALO2_REFLECTION_CUES, CAMERA_PREDICT_CUE)}
CUE_SECTIONS = (
    ('Attachments', (MOVE_ATTACHMENTS_CUE,)),
    ('Screen Treatment', HALO1_SCREEN_CUES),
    ('Reflections', HALO2_REFLECTION_CUES),
    ('Camera', (CAMERA_PREDICT_CUE,)),
)
REFLECTION_RESETS = {
    'ENV_ATTENUATION': '(cinematic_set_environment_map_attenuation 1 1 0)',
    'ENV_BITMAP': '(cinematic_reset_environment_map_bitmap)',
    'ENV_TINT': '(cinematic_reset_environment_map_tint)',
    'ENV_DYNAMIC': '(cinematic_dynamic_reflections false false)',
}
CUE_PROPERTIES = {
    'SCREEN_FILTER': ('script_screen_light', 'script_screen_desaturation'),
    'SCREEN_CONVOLUTION': ('script_screen_modes', 'script_screen_amount'),
    'SCREEN_VIDEO': ('script_screen_noise', 'script_screen_overbright'),
    'ENV_ATTENUATION': ('script_env_attenuation',),
    'ENV_BITMAP': ('script_env_bitmap',),
    'ENV_TINT': ('script_env_parallel', 'script_env_brightness'),
    'ENV_DYNAMIC': ('script_env_filtering',),
    'CAMERA_PREDICT': ('script_predict_shot', 'script_predict_frame'),
    'MOVE_ATTACHMENTS': ('script_move_from', 'script_move_to', 'script_move_child'),
}
_MOVE_SCRIPT = re.compile(
    r'\(cinematic_move_attached_objects \(cinematic_object_get "([^"]+)"\) "([^"]+)" "([^"]+)" "([^"]*)"\)'
)


def cue_available(game, kind):
    if kind in HALO1_SCREEN_TYPES:
        return game == 'halo1'
    if kind in HALO2_RENDER_TYPES:
        return game == 'halo2'
    return kind != 'MOVE_ATTACHMENTS' or game != 'halo1'


def _values(*groups):
    return ' '.join(f'{value:g}' for group in groups for value in group)


def screen_treatment_script(event, kind=None, duration=None):
    match kind or event.script_type:
        case 'SCREEN_FILTER':
            values = _values(event.script_screen_light, event.script_screen_desaturation)
            seconds = event.script_seconds if duration is None else duration
            return f'(cinematic_screen_effect_set_filter {values} {str(event.script_bool).lower()} {seconds:g})'
        case 'SCREEN_TINT':
            return f'(cinematic_screen_effect_set_filter_desaturation_tint {_values(event.script_color)})'
        case 'SCREEN_CONVOLUTION':
            values = _values(event.script_screen_modes, event.script_screen_amount)
            seconds = event.script_seconds if duration is None else duration
            return f'(cinematic_screen_effect_set_convolution {values} {seconds:g})'
        case 'SCREEN_VIDEO':
            return f'(cinematic_screen_effect_set_video {event.script_screen_noise} {event.script_screen_overbright:g})'
        case 'SCREEN_CLEAR':
            return '(cinematic_screen_effect_stop)'


HALO1_SHOT_TREATMENT_FIELDS = (
    'filter', 'tint', 'convolution', 'video', 'script_value', 'script_screen_light',
    'script_screen_desaturation', 'script_bool', 'filter_time', 'script_color',
    'script_screen_modes', 'script_screen_amount', 'convolution_time',
    'script_screen_noise', 'script_screen_overbright', 'value_index', 'value',
)


def halo1_shot_treatment(settings):
    enabled = (settings.tint, settings.filter, settings.convolution, settings.video)
    commands = [screen_treatment_script(settings, kind, duration) for active, (kind, duration) in zip(
        enabled, (('SCREEN_TINT', None), ('SCREEN_FILTER', settings.filter_time),
                  ('SCREEN_CONVOLUTION', settings.convolution_time), ('SCREEN_VIDEO', None))) if active]
    if commands:
        commands.insert(0, '(cinematic_screen_effect_start true)')
    if settings.script_value:
        commands.append(f'(script_screen_effect_set_value {settings.value_index} {settings.value:g})')
    return commands, any(enabled)


def environment_script(event, tags_root, tag_literal):
    match event.script_type:
        case 'ENV_ATTENUATION':
            return f'(cinematic_set_environment_map_attenuation {_values(event.script_env_attenuation)} {event.script_seconds:g})'
        case 'ENV_BITMAP':
            path = Path(event.script_env_bitmap.strip())
            if path.is_absolute():
                try:
                    path = path.relative_to(tags_root)
                except ValueError:
                    raise ValueError('the environment map must be in the project tags directory') from None
            if '..' in path.parts or path.suffix.lower() != '.bitmap' or not (tags_root / path).is_file():
                raise ValueError('select an existing environment map bitmap')
            return f'(cinematic_set_environment_map_bitmap {tag_literal(path)})'
        case 'ENV_BITMAP_RESET':
            return '(cinematic_reset_environment_map_bitmap)'
        case 'ENV_TINT':
            a, b = event.script_env_brightness
            values = _values((*event.script_color, a), (*event.script_env_parallel, b))
            return f'(cinematic_set_environment_map_tint {values})'
        case 'ENV_TINT_RESET':
            return '(cinematic_reset_environment_map_tint)'
        case 'ENV_DYNAMIC':
            enabled = event.script_bool
            filtering = enabled and event.script_env_filtering
            return f'(cinematic_dynamic_reflections {str(enabled).lower()} {str(filtering).lower()})'


def move_attached_objects_script(event, target):
    if not target:
        raise ValueError('select an actor active in this shot')
    source, destination, child = (getattr(event, field).strip() for field in CUE_PROPERTIES['MOVE_ATTACHMENTS'])
    if not source or not destination or source.casefold() == destination.casefold():
        raise ValueError('choose two different actor markers for the attachment move')
    if any(char in marker for marker in (source, destination, child) for char in '"\\\r\n'):
        raise ValueError('attachment markers cannot contain quotes, backslashes or line breaks')
    return f'(cinematic_move_attached_objects {target} "{source}" "{destination}" "{child}")'


def attachment_moves(settings, actor_names):
    """Find actor markers that can already hold a moved clone."""
    moves = {}
    for event in sorted(settings.cinematic_events, key=lambda item: item.frame):
        if event.type != 'SCRIPT':
            continue
        if event.script_type == 'MOVE_ATTACHMENTS':
            name = actor_names.get(event.actor)
            if name:
                moves.setdefault(name, []).append((event.script_move_from.strip(), event.script_move_to.strip()))
        elif event.script_type == 'CUSTOM':
            text = event.text.as_string() if event.script_use_text and event.text else event.script
            if 'cinematic_move_attached_objects' in text:
                for name, start, end, _ in _MOVE_SCRIPT.findall(script_from_text(False, text)):
                    moves.setdefault(name, []).append((start, end))
    return moves
