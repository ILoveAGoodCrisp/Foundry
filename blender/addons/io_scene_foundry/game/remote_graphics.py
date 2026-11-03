"""Lighting controls reviewed against each installed kit's hs_doc/debug menus.

Metadata is static: no kit files are scanned during panel drawing. Functions
without getters use explicit Enable/Disable actions, never guessed checkboxes.
"""
from dataclasses import dataclass
import math

from .reach_remote_command import PROTOCOLS, encode_expression

GAMES = frozenset({'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'})
H2 = frozenset({'halo2'})
LATER = GAMES - H2
REACH = frozenset({'reach'})
CORINTH = frozenset({'halo4', 'halo2a'})
HDR = frozenset({'halo3', 'halo3odst'}) | CORINTH


@dataclass(frozen=True)
class Toggle:
    label: str
    variable: str
    group: str
    games: frozenset = GAMES


TOGGLES = {key: Toggle(label, variable, group, games) for key, label, variable, group, games in (
    ('LIGHTS', 'Dynamic Lights', 'render_lights', 'Lighting', LATER),
    ('DEFAULT_LIGHTING', 'Default Lighting', 'render_default_lighting', 'Lighting', GAMES),
    ('LIGHTMAP_SHADOWS', 'Lightmap Shadows', 'render_lightmap_shadows', 'Lighting', LATER),
    ('SCREEN_SHADOWS', 'Screen-space Shadows', 'render_shadow_screenspace', 'Lighting', LATER),
    ('POINT_LIGHTMAP', 'Point Lightmap Lighting', 'render_debug_analytical_lightmap_light_enabled', 'Light Sources', REACH),
    ('AREA_LIGHTMAP', 'Area Lightmap Lighting', 'render_debug_vmf_lightmap_light_enabled', 'Light Sources', REACH),
    ('BOUNCE_LIGHT', 'Bounce Lighting', 'render_debug_bounce_light_enabled', 'Light Sources', REACH),
    ('SUN', 'Sun / Analytical Lighting', 'ObjectLightingSunEnable', 'Light Sources', CORINTH),
    ('SURFACE_DIRECT', 'Surface Direct Lighting', 'ObjectLightingSurfaceProbeDirectEnable', 'Light Sources', CORINTH),
    ('SURFACE_INDIRECT', 'Surface Indirect Lighting', 'ObjectLightingSurfaceProbeIndirectEnable', 'Light Sources', CORINTH),
    ('AIR_PROBE_LIGHT', 'Air-probe Lighting', 'ObjectLightingSHEnable', 'Light Sources', CORINTH),
    ('AUTHORED_PROBE', 'Authored Light Probes', 'ObjectLightingAuthoredLightProbeEnable', 'Light Sources', CORINTH),
    ('POSTPROCESS', 'Post-processing', 'render_postprocess', 'Image', LATER),
    ('LENS_FLARES', 'Lens Flares', 'render_lens_flares', 'Image', GAMES),
    ('EXPOSURE_LOCK', 'Lock Exposure', 'render_exposure_lock', 'Image', LATER),
    ('EXPOSURE_METER', 'Exposure Meter', 'display_exposure', 'Image', LATER),
    ('HDR_BLOOM', 'HDR Bloom Scaling', 'use_hdr_bloom_scaling', 'Image', HDR),
    ('DEFAULT_GRADING', 'Default Colour Grading', 'render_debug_toggle_default_color_grading', 'Image', CORINTH),
    ('FOG', 'Fog', 'render_fog', 'Atmosphere', H2),
    ('ATMOSPHERIC_FOG', 'Atmospheric Fog', 'rasterizer_fog_atmosphere', 'Atmosphere', H2),
    ('PLANAR_FOG', 'Planar Fog', 'rasterizer_fog_plane', 'Atmosphere', H2),
    ('PATCHY_FOG', 'Patchy Fog', 'render_patchy_fog', 'Atmosphere', H2),
    ('DEBUG_LIGHTS', 'Light Volumes', 'debug_lights', 'Diagnostics', GAMES),
    ('OBJECT_SAMPLES', 'Object Lighting Samples', 'render_debug_object_lighting', 'Diagnostics', GAMES),
    ('LIGHTMAP_DEBUG', 'Lightmap Debug', 'collision_debug_lightmaps', 'Diagnostics', LATER),
    ('POINT_SAMPLE', 'Point-sampled Lightmaps', 'lightmap_pointsample', 'Diagnostics', GAMES),
    ('SHADOW_BOUNDS', 'Shadow Bounds', 'render_shadow_bounds', 'Diagnostics', LATER),
    ('AIR_PROBES', 'Air Probes', 'render_debug_show_air_probes', 'Diagnostics', LATER),
    ('PROBE_NAMES', 'Air-probe Names', 'render_debug_show_air_probe_names', 'Diagnostics', CORINTH),
    ('LIGHTMAP_UVS', 'Lightmap UVs', 'LightmapUVVisualization', 'Diagnostics', CORINTH),
    ('H2_SHADOW_DEBUG', 'Shadow Debug', 'ssc_debug', 'Diagnostics', H2),
)}


@dataclass(frozen=True)
class Adjustment:
    label: str
    variable: str
    minimum: float
    maximum: float
    default: float
    games: frozenset


ADJUSTMENTS = {key: Adjustment(*values) for key, values in (
    ('EXPOSURE', ('Exposure Bias (stops)', 'render_exposure_stops', -20, 20, 0, LATER)),
    ('LIGHT_INTENSITY', ('Dynamic Light Intensity', 'render_light_intensity', 0, 200, 1, LATER)),
    ('BOUNCE_INTENSITY', ('Bounce Light Intensity', 'render_bounce_light_intensity', 0, 200, 1, frozenset({'halo3', 'halo3odst', 'reach'}))),
    ('BLOOM_INTENSITY', ('HDR Bloom Intensity', 'hdr_bloom_intensity', 0, 20, 1, HDR)),
    ('GAMMA', ('Screen Gamma', 'render_screen_gamma', 1, 3, 2.2, LATER)),
    ('DIRECT_SCALE', ('Lightmap Direct Intensity', 'lightmapDirectScalar', 0, 20, 1, CORINTH)),
    ('INDIRECT_SCALE', ('Lightmap Indirect Intensity', 'lightmapIndirectScalar', 0, 20, 1, CORINTH)),
    ('SUN_SCALE', ('Lightmap Sun Intensity', 'lightmapAnalyticScalar', 0, 20, 1, CORINTH)),
    ('GAMMA_BIAS', ('Dynamic Gamma Bias', 'rasterizer_dynamic_gamma_bias', -1, 1, 0, H2)),
    ('BLOOM_SCALE', ('Bloom Scale', 'rasterizer_dynamic_gamma_bloom_scale', 0, 20, 1, H2)),
    ('BLOOM_THRESHOLD', ('Bloom Threshold', 'rasterizer_bloom_default_threshold', 0, 1, 0.5, H2)),
)}


@dataclass(frozen=True)
class Switch:
    label: str
    function: str
    group: str
    games: frozenset


SWITCHES = {key: Switch(*values) for key, values in (
    ('LIGHTS', ('Dynamic Lights', 'render_lights', 'Lighting', H2)),
    ('ATMOSPHERE', ('Atmospheric Fog', 'render_atmosphere_fog', 'Atmosphere', LATER)),
    ('PATCHY', ('Patchy Fog', 'render_patchy_fog', 'Atmosphere', LATER)),
    ('PLANAR', ('Planar Fog', 'render_planar_fog', 'Atmosphere', REACH | CORINTH)),
    ('SSAO', ('Ambient Occlusion', 'render_ssao', 'Image', REACH)),
    ('AUTO_EXPOSURE', ('Automatic Exposure', 'render_autoexposure_enable', 'Image', LATER)),
    ('BLOOM_OVERRIDE', ('Bloom Override', 'rasterizer_bloom_override', 'Image', H2)),
)}


def variable(game, key):
    option = TOGGLES.get(key)
    if option is None or game not in option.games:
        return None
    if key == 'DEBUG_LIGHTS' and game in CORINTH:
        return 'debug_midnight_lights'
    return option.variable


def toggle_command(game, key, enabled):
    name = variable(game, key)
    if name is None or type(enabled) is not bool:
        raise ValueError('Choose a supported graphics checkbox and boolean state')
    return _checked(game, f'(set {name} {str(enabled).lower()})')


def adjustment(game, key):
    option = ADJUSTMENTS.get(key)
    if option is None or game not in option.games:
        raise ValueError('This adjustment is unavailable for the selected game')
    return option


def adjustment_command(game, key, value=None):
    option = adjustment(game, key)
    if value is None:
        # Addition avoids unsupported primitive/global return wrappers in older
        # tools, while retaining an exactly representable real result.
        return _checked(game, f'(+ 0 {option.variable})')
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError('Enter a finite graphics value')
    if not option.minimum <= value <= option.maximum:
        raise ValueError(f'{option.label} must be between {option.minimum:g} and {option.maximum:g}')
    return _checked(game, f'(set {option.variable} {value:.9g})')


def switch_command(game, key, enabled):
    option = SWITCHES.get(key)
    if option is None or game not in option.games or type(enabled) is not bool:
        raise ValueError('Choose a supported graphics command and boolean state')
    return _checked(game, f'({option.function} {str(enabled).lower()})')


def view_items(game):
    if game not in GAMES:
        return ()
    labels = ('Normal', 'Lightmaps', 'Texture Accumulation') if game == 'halo2' else (
        'Normal', 'Lighting', 'Colour', 'Specular', 'Normals', *(['Ambient Occlusion'] if game in CORINTH else []))
    return tuple((str(index), label, '') for index, label in enumerate(labels))


def view_command(game, value):
    if type(value) is not int or str(value) not in {row[0] for row in view_items(game)}:
        raise ValueError('Choose a rendering view supported by the selected game')
    return _checked(game, f'(set render_debug_toggle_default_lightmaps_texaccum {value})')


def _checked(game, expression):
    encode_expression(expression, PROTOCOLS[game])
    return expression
