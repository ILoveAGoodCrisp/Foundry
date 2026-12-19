"""Translate source lighting into the controls and curves used by Reach."""
import json
from math import pi

from .reach_upgrade import f32


LIGHTING_PARAMETERS = frozenset((
    'diffuse_coefficient', 'specular_coefficient', 'area_specular_contribution',
    'analytical_specular_contribution', 'environment_map_specular_contribution',
    'normal_specular_power', 'glancing_specular_power', 'normal_specular_tint',
    'glancing_specular_tint', 'specular_tint', 'fresnel_color', 'fresnel_curve_steepness',
    'roughness', 'albedo_specular_tint_blend', 'albedo_blend', 'env_roughness_scale',
))


def power_to_roughness(power):
    # Reach's templated/materials/power_roughness_conversion.hlsl_include.
    power = min(2000., max(.01, power))
    return min(1., f32(f32(.553773) * f32(power ** f32(-.4551))))


def upgrade_lighting(values, model):
    """Use explicit parameter rows, including dormant powers on Cook-Torrance tags."""
    result = {k: v for k, v in values.items() if k in LIGHTING_PARAMETERS and v is not None}
    if not result:
        return result

    # Reach folds the old global multiplier into each light contribution.
    coefficient = result.get('specular_coefficient', 1.)
    for key, default in (('area_specular_contribution', .5), ('analytical_specular_contribution', .5),
                         ('environment_map_specular_contribution', 0.)):
        if key in result or 'specular_coefficient' in result:
            result[key] = result.get(key, default) * coefficient
    if 'area_specular_contribution' in result:
        result['area_specular_contribution'] /= pi
    if 'specular_coefficient' in result:
        result['specular_coefficient'] = 1.

    if 'normal_specular_power' in result:
        result['roughness'] = power_to_roughness(result['normal_specular_power'])
    if 'glancing_specular_power' in result:
        result['glancing_roughness'] = power_to_roughness(result['glancing_specular_power'])
    if 'roughness' in result:
        result['analytical_roughness'] = result['roughness']
        if 'env_roughness_scale' in result:
            result['env_roughness_offset'] = (1. - result['roughness']) * .5

    normal, grazing = (('normal_specular_tint', 'glancing_specular_tint')
                       if model == 'two_lobe_phong' else ('specular_tint', 'fresnel_color'))
    if model in {'two_lobe_phong', 'cook_torrance', 'organism'} and any(
            key in result for key in (normal, grazing, 'fresnel_curve_steepness')):
        white = (1., 1., 1., 1.)
        result['normal_color'] = result.get(normal, white)
        result['glancing_color'] = result.get(grazing, white)
        result['exponent'] = max(0., result.get('fresnel_curve_steepness', 5.))
        if 'legacy_exponent' in values:
            result['legacy_exponent'] = values['legacy_exponent']
    return result


def _preview_defaults(model):
    # Reach shader_options defaults are applied *after* migration. Treating them
    # as H3 rows would invent powers, curves and multiplier overrides.
    if model not in {'two_lobe_phong', 'cook_torrance', 'organism'}:
        return dict(env_roughness_offset=.5, env_roughness_scale=1.)
    phong = model == 'two_lobe_phong'
    white = (1., 1., 1., 1.)
    values = dict(diffuse_coefficient=1., specular_coefficient=1.,
                  area_specular_contribution=.16 if model == 'organism' else 0.,
                  analytical_specular_contribution=.1 if phong else .5,
                  environment_map_specular_contribution=.1 if phong else 0.,
                  roughness=0. if phong else .04, analytical_roughness=.02 if phong else .5,
                  env_roughness_offset=.5, env_roughness_scale=1., fresnel_curve_steepness=5.,
                  specular_color_by_angle=white)
    if phong:
        values.update(normal_specular_power=10., glancing_specular_power=10.,
                      normal_specular_tint=white, glancing_specular_tint=white,
                      albedo_specular_tint_blend=0.)
    else:
        values.update(specular_tint=white, fresnel_color=(128./255.,) * 3 + (1.,), albedo_blend=0.)
    return values


def reach_lighting_sockets(target, upgraded, *, defaults=True):
    """Drive the renderer inputs and the duplicate editor controls together."""
    model = target.inputs['material_model'].default_value
    phong = model == 'two_lobe_phong'
    bindings = json.loads(target.node_tree.get('reach_parameter_sockets', '{}'))
    params = _preview_defaults(model) if defaults else {}
    params.update(upgraded)
    params.pop('albedo_blend' if phong else 'albedo_specular_tint_blend', None)
    values = {}
    for key, value in params.items():
        for name in bindings.get(key, (key,)):
            values[name] = value
    if 'roughness' in params:
        values['wide_specular_roughness'] = params['roughness']
    if 'normal_color' in upgraded:
        values['specular_color_by_angle'] = upgraded['normal_color']
        values['normal_specular_tint' if phong else 'specular_tint'] = upgraded['normal_color']
        values['glancing_specular_tint' if phong else 'fresnel_color'] = upgraded['glancing_color']
        values['fresnel_curve_steepness'] = upgraded['exponent']
    if 'normal_color' in upgraded or (defaults and model in {'two_lobe_phong', 'cook_torrance', 'organism'}):
        values['normal_specular_color'] = values['normal_specular_tint' if phong else 'specular_tint']
        values['glancing_specular_color'] = values['glancing_specular_tint' if phong else 'fresnel_color']
        values['specular_color_exponent'] = values['fresnel_curve_steepness']
    for socket in target.inputs:
        if socket.name in values:
            value = values[socket.name]
            if socket.type == 'RGBA' and len(value) == 3:
                value = (*value, 1.)
            yield socket, value


def apply_upgraded_lighting(target, upgraded):
    for socket, value in reach_lighting_sockets(target, upgraded):
        if not socket.is_linked:
            socket.default_value = value
    target['foundry_reach_lighting'] = json.dumps(upgraded)
    bindings = json.loads(target.node_tree.get('reach_parameter_sockets', '{}'))
    implicit = {}
    for key in _preview_defaults(target.inputs['material_model'].default_value):
        if key in upgraded or (key == 'specular_color_by_angle' and 'normal_color' in upgraded):
            continue
        names = bindings.get(key)
        socket = target.inputs.get(names[0]) if names else None
        if socket is not None and not socket.is_linked:
            implicit[key] = list(socket.default_value) if socket.type == 'RGBA' else socket.default_value
    target['foundry_reach_lighting_defaults'] = json.dumps(implicit)


def mark_preview_lighting(target):
    """Keep current Reach preview controls when writing a converted basic surface."""
    if target.inputs['material_model'].default_value != 'two_lobe_phong':
        return
    inputs = target.inputs
    values = dict(normal_color=list(inputs['normal_specular_color'].default_value),
                  glancing_color=list(inputs['glancing_specular_color'].default_value),
                  exponent=inputs['specular_color_exponent'].default_value,
                  roughness=inputs['wide_specular_roughness'].default_value,
                  analytical_roughness=inputs['point_light_roughness'].default_value)
    for socket, value in reach_lighting_sockets(target, values, defaults=False):
        if not socket.is_linked:
            socket.default_value = value
    target['foundry_reach_lighting'] = json.dumps(values)
