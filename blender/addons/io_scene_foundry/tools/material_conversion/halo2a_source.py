"""H2AMP material shaders. Sampler layouts follow the H2AMPEK pixel passes."""
from .common import WHITE, BLACK, NEUTRAL_DETAIL, channel, mix, mul
from .halo3 import _lerp, _saturate
from .halo4_source import _data, _emission, _normals, _product, _reflection, _specular, _static
from .model import Diagnostic, UnsupportedMaterial, expression as expr


def _one_minus(value):
    return expr('SUBTRACT', 1., value)


def _lighting(i, d, albedo, metal, ao, rough, *, coeff=.04, spec=None, diffuse=1.):
    # Despite the UI label, "roughness" is the exponent input in
    # include/lighting/specular_models.fxh. Increasing it sharpens the lobe.
    if spec is None:
        spec = mix(mul(WHITE, expr('POWER', coeff, 2.2)), albedo, metal)
    _specular(i, d, ao, 0., spec, albedo)
    d.extensions.pop('h4_metal', None)
    d.extensions['h2a_roughness'] = rough
    d.specular_power = expr('POWER', 2048., rough)
    base = mul(albedo, ao)
    d.base_color = mul(base, _product(_one_minus(metal), diffuse))
    if 'change_color' in d.extensions:
        d.extensions['change_color']['base'] = d.base_color
    _reflection(i, d, d.specular_mask)
    if d.reflection is not None:
        d.reflection_intensity = i.constant(('reflection_intensity', 'reflection_multiplier'), 1.)
        d.diagnostics.append(Diagnostic('h2a_reflection',
            'The cube uses the normal-incidence specular mask without mip, cube alpha or scene lighting modulation'))
    return base


def _spartan(i, d, albedo):
    """The tint RGB channels are additive weights. Alpha mixes the result over albedo."""
    from .halo1 import _object_color
    tint = i.texture('tint_map', BLACK)
    alpha = i.texture('tint_map', 0., alpha=True)
    painted = mul(i.get('base_color', WHITE), channel(tint, 2))
    colors = [WHITE] * 4
    runtime = []
    for slot, key in enumerate(('Primary Change Color', 'Secondary Change Color')):
        value = i.get(key, WHITE)
        if _object_color(value):
            colors[slot] = value.node.inputs[7].links[0].from_socket if value.node.type == 'MIX' else value
            runtime.append(slot)
            value = WHITE
        painted = expr('ADD_COLOR', painted, mul(value, channel(tint, slot)))
    if runtime:
        mask = expr('COMBINE', *(_product(channel(tint, s), alpha) if s in runtime else 0. for s in range(2)), 0.)
        d.extensions['change_color'] = dict(mask=mask, alpha=0., mode='two_change_color', count=2,
            runtime_slots=tuple(runtime), colors=tuple(colors), multiply_layers=True)
        d.diagnostics.append(Diagnostic('h2a_change_color',
            'Runtime tints use multiplicative destination masks. Specular and glow use neutral team colours'))
    return mix(albedo, painted, alpha)


def _ddo(i, d, albedo):
    # The DDO pass applies gamma to specular RGB explicitly, and the
    # reciprocal gamma to its alpha for analytic highlights only.
    spec = mul(expr('GAMMA', _data(i, 'spec_map'), 2.2), i.get('spec_multiplier', .04))
    cavity = _data(i, 'cavity_map')
    rough = _product(expr('POWER', i.texture('spec_map', 1., alpha=True), 1. / 2.2), i.get('roughness', 1.))
    _lighting(i, d, mul(albedo, cavity), 0., 1., rough, spec=mul(spec, cavity))


def _foliage(i, d, albedo, combo, shader):
    if i.has_texture('macro_color_map'):
        albedo = mul(albedo, mul(i.texture('macro_color_map', NEUTRAL_DETAIL), 2. ** 2.2))
        d.opacity = _product(d.opacity, i.texture('macro_color_map', 1., alpha=True))
    d.alpha_test = True
    if shader.endswith('_unlit'):
        d.family, d.base_color, d.specular_intensity = 'unlit', albedo, 0.
        return
    # R controls gloss, G cavity, B transmission. Flood uses A for detail.
    if i.has_texture('detail_color_map'):
        detail = mul(i.texture('detail_color_map', NEUTRAL_DETAIL), 2. ** 2.2)
        weight = i.texture('combo_map', 1., alpha=True)
        albedo = mix(albedo, mul(albedo, detail), weight)
        d.opacity = _product(d.opacity, _lerp(1., i.texture('detail_color_map', 1., alpha=True), weight))
    rough = _product(channel(combo), i.get('roughness', 1.))
    ao = _lerp(1., channel(combo, 1), i.get('cavity_mult', 1.))
    metal = i.get('metallicness')
    spec = mix(mul(WHITE, i.get('spec_coeff', .08)), albedo, metal)
    _lighting(i, d, albedo, 0., ao, rough, spec=spec)
    d.specular_intensity = i.constant('spec_fudge', 1.)


def _rock(i, albedo, ao, combo):
    albedo = mul(albedo, i.get('color_multiplier', 1.))
    if i.has_texture('grime_map') and i.constant('use_grime_layer', True):
        albedo = expr('ADD_COLOR', albedo, mul(i.texture('grime_map', BLACK), i.get('grime_intensity', 1.)))
    if i.has_texture('ao_detail_map') and i.constant('detail_normals', True):
        detail = channel(_data(i, 'ao_detail_map'))
        if i.has_texture('ao_detail_2_map') and i.constant('detail_normals_2', True):
            weight = expr('POWER', channel(combo, 1), i.get('detail_blend_power', 1.))
            weight = _saturate(_product(weight, i.get('detail_blend_intensity', 1.)))
            detail = _lerp(channel(_data(i, 'ao_detail_2_map')), detail, weight)
        ao = _product(ao, detail)
    return albedo, ao


def surface(i, d, shader):
    if shader.startswith(('pbr_ca_', 'pbr_frost', 'pbr_forge_')):
        if i.static is None:
            raise UnsupportedMaterial(f'{d.template} requires static terrain layer blending')
        from .halo2a_terrain import terrain
        return terrain(i, d, shader)
    if not i.has_texture('color_map') or not (i.has_texture('combo_map') or shader.startswith('pbr_ddo') or shader.endswith('_unlit')):
        raise UnsupportedMaterial(f'{d.template} has no reviewed PBR sampler layout')
    _normals(i, d)
    albedo = i.texture('color_map')
    d.opacity = i.texture('color_map', 1., alpha=True)
    if i.has_texture('tint_map'):
        albedo = _spartan(i, d, albedo)
    if shader == 'pbr_visor':
        from .halo1 import _object_color
        tint = i.get(('Tertiary Change Color', 'front_color'), WHITE)
        if _object_color(tint):
            if tint.node.type == 'MIX':
                tint = tint.node.inputs[7].links[0].from_socket
            d.extensions['change_color'] = dict(mask=(0., 0., 1., 1.), alpha=0., mode='four_change_color',
                count=4, runtime_slots=(2,), colors=(WHITE, WHITE, tint, WHITE), multiply_layers=True)
        else:
            albedo = mul(albedo, tint)
    else:
        albedo = mul(albedo, i.get('albedo_tint', WHITE))
    if shader.startswith('pbr_ddo'):
        return _ddo(i, d, albedo)

    combo = _data(i, 'combo_map')
    if shader.startswith(('pbr_foliage', 'pbr_infected', 'pbr_lockout')):
        _static(d, 'h2a_foliage', 'Foliage retains coverage and surface lighting without wind or subsurface scattering')
        return _foliage(i, d, albedo, combo, shader)

    terrain = shader in {'pbr_grime_zan', 'pbr_vertalpha_height_clip_terraincombo'}
    metal = _product(channel(combo, 2 if terrain else 0), i.get('metallicness'))
    ao = _lerp(1., channel(combo, 0 if terrain else 1), i.get('cavity_mult', 1.))
    gloss = channel(combo, 1) if terrain else i.texture('combo_map', 1., alpha=True)
    rough = _saturate(_product(gloss, i.get('roughness', 1.)))
    if shader == 'ca_skybox_pbr':
        _static(d, 'h2a_sky', 'The sky uses the authored albedo without distance fog or fixed scene lights')
        spec = mix((.04 ** 2.2,) * 3 + (1.,), albedo, metal)
        _lighting(i, d, albedo, 0., 1., rough, spec=spec)
        d.specular_power = expr('POWER', 512., rough)
        return
    if shader.startswith('pbr_grime'):
        grime = i.texture('grime_map')
        amount = i.get('grime_multiplier', 1.)
        albedo = mix(albedo, mul(albedo, grime), amount)
        rough = _lerp(rough, _product(rough, channel(grime)), amount)
        _static(d, 'h2a_grime', 'Grime colour and red-channel gloss use the available static texture coordinates')
    if shader.startswith('pbr_rock'):
        albedo, ao = _rock(i, albedo, ao, combo)
    if shader == 'pbr_forerunner':
        albedo = mul(albedo, i.get('albedo_tint_facing', WHITE))
    if shader.startswith(('pbr_covenant', 'pbr_visor', 'pbr_forerunner', 'pbr_rock', 'pbr_ice',
                          'pbr_height', 'pbr_vertalpha')) or shader.endswith('glass'):
        _static(d, 'h2a_surface', 'Uses the facing base layer without secondary lighting, slope, vertex or parallax effects')

    base = _lighting(i, d, albedo, metal, ao, rough, coeff=i.get('spec_coeff', .04))
    if shader.endswith('glass'):
        d.family = 'glass'
        if shader == 'pbr_glass':
            d.base_color = mul(i.get('parallax_tint', WHITE), _product(d.opacity, ao))
        else:
            d.base_color = mul(d.base_color, d.opacity)
            d.specular_intensity = 0.  # Flood glass has only reflected highlights.
        d.opacity = _lerp(d.opacity, 1., i.get('opaqueness'))
    gain = i.constant(('emissive', 'emissive_mult'))
    if gain and not terrain:
        glow = channel(combo, 2)
        if i.has_texture('self_illum_noise_map'):
            glow = _product(glow, channel(_data(i, 'self_illum_noise_map')))
        if i.port('emissive_tint') is not None:
            _emission(d, mul(WHITE, _product(glow, ao)), i.constant('emissive_tint', WHITE), gain)
        else:
            _emission(d, mul(base, glow), WHITE, gain)
            d.extensions['h2a_glow'] = (base, metal, glow, WHITE, gain)
