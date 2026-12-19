"""Static layer composites from the H2AMP terrain and Frost shader passes."""
from .common import BLACK, WHITE, NORMAL, NEUTRAL_DETAIL, channel, mix, mul
from .halo2a_source import _lighting, _one_minus
from .halo3 import _lerp, _saturate
from .halo4_source import _data, _luminance, _normals, _product, _static
from .model import UnsupportedMaterial, expression as expr


def _normal(i, d, name):
    value = i.texture(name, NORMAL)
    if i.normal_convention(name, value) != d.normal_convention:
        value = expr('COMBINE', channel(value), _one_minus(channel(value, 1)), channel(value, 2))
    return value


def _strength(normal, gain):
    if gain == 1. or normal == NORMAL:
        return normal
    return expr('COMBINE', *(_lerp(.5, channel(normal, axis), gain) for axis in (0, 1)), channel(normal, 2))


def _cliffs(i, d):
    blend = _data(i, 'blend_map')
    weight = expr('POWER', channel(blend), i.get('blend_sharpen', 1.))
    color = i.texture('colorcavity_combomap')
    a = mul(i.get('layer_0_color', WHITE), channel(color))
    b = mul(i.get('layer_1_color', WHITE), channel(color, 1))
    albedo = mul(mix(a, b, weight), 2. ** 2.2)
    albedo = mul(albedo, mul(i.texture('color_map'), mul(i.texture('uber_color_map', NEUTRAL_DETAIL), 2. ** 2.2)))
    ao = _lerp(channel(color, 2), i.texture('colorcavity_combomap', 1., alpha=True), weight)
    _normals(i, d, 'layer_0_normal_map')
    normal = mix(d.normal, _normal(i, d, 'macro_normal_map'), .5)
    normal = mix(normal, _normal(i, d, 'layer_1_normal_map'), weight)
    strength = expr('POWER', channel(blend, 1), i.get('normIntensityMask_sharpen', 1.))
    d.normal = _strength(normal, _product(strength, _product(2. ** 2.2, i.get('normalmap_intensity', 1.))))
    _lighting(i, d, albedo, i.get('metallic'), ao, i.get('rough', .5))


def _weight(i, key, weight, height, cloud):
    influence = i.get(key + 'height_influence')
    if not influence:
        return weight
    # White vertex alpha, retaining the authored cloud and height masks.
    cloud = _lerp(1., cloud, i.get((key + 'cloud_influence', key + 'cloud_influnece')))
    width = expr('MAXIMUM', .01, _one_minus(cloud))
    edge = _saturate(expr('DIVIDE', expr('SUBTRACT', weight, _one_minus(height)), width))
    return _lerp(weight, edge, influence)


def terrain(i, d, shader):
    _static(d, 'h2a_terrain',
        'Static terrain uses mesh UVs and white vertex alpha. Projection, slope and animated lighting are approximate')
    if shader.startswith('pbr_ca_crazycliffs'):
        return _cliffs(i, d)
    if not i.has_texture('layer0_coMap'):
        raise UnsupportedMaterial(f'{d.template} has no reviewed terrain sampler layout')
    frost = shader == 'pbr_frost'
    plaster = shader == 'pbr_ca_plaster'
    world = '_world' in shader
    paint = 'paintrough' in shader
    blend = _data(i, 'blend_map', BLACK)
    alpha = i.texture('blend_map', 1., alpha=True)
    cloud = alpha if 'on_alpha' in shader else channel(blend, 2)
    _normals(i, d, 'layer_0_normal_map')
    albedo, metal, rough, ao, coeff = BLACK, 0., 0., 1., .04
    macro = i.get('layer_0_macro_influence', 1.)
    heights, weights = [], []
    for index in range(3):
        key = f'layer_{index}_'
        duplicate = plaster and index == 1
        layer = 0 if duplicate else index
        name = f'layer{layer}_coMap'
        if not i.has_texture(name):
            break
        height = i.texture(name, 1., alpha=True)
        color = mul(albedo if duplicate else i.texture(name), i.get(key + 'co_tint', WHITE))
        if not index:
            weight = 1.
        elif not i.has_texture('blend_map'):
            # Forge stone uses vertex alpha instead of a blend bitmap.
            weight = _weight(i, key, 1., height, 1.)
        else:
            weight = _weight(i, key, channel(blend, index - 1), height, 1. if paint else cloud)
        if index == 2 and shader.endswith('_world_blend'):
            weight = _product(weight, height)
        heights.append(height)
        weights.append(weight)
        coeff = _lerp(coeff, i.get(key + 'spec_coefficient', .04), weight)
        if index == 1 and i.port('layer_1_macro_influence'):
            macro = _lerp(macro, i.get('layer_1_macro_influence'), weight)
        elif index == 2 and i.port('layer_2_macro_influence'):
            macro = _product(macro, _lerp(1., i.get('layer_2_macro_influence'), weight))
        if index == 2 and world:
            d.normal = _strength(d.normal, _lerp(1., i.get(key + 'norm_mult', 1.), weight))
        if index == 2 and shader.endswith('_world'):
            albedo = mul(albedo, mix(WHITE, mul(color, 2. ** 2.2), weight))
            break
        albedo = mix(albedo, color, weight) if index else color
        if duplicate:
            albedo = mul(albedo, mul(i.texture('color_detail_map', NEUTRAL_DETAIL), 2. ** 2.2))
        normal = key + 'normal_map'
        if not index and not plaster:
            d.normal = _strength(d.normal, i.get(key + 'norm_mult', 1.))
        elif index and i.has_texture(normal):
            value = _normal(i, d, normal)
            if not plaster:
                value = _strength(value, i.get(key + 'norm_mult', 1.))
            if index == 2 and 'grime' in shader:
                d.normal = expr('ADD_COLOR', d.normal, mul(expr('SUBTRACT_COLOR', value, NORMAL), weight))
            else:
                d.normal = mix(d.normal, value, weight)

        # CA uses R cavity, G gloss, B metal. Frost uses the regular PBR
        # R metal, G cavity, A gloss layout, despite having identical ports.
        name = f'layer_{layer}_combo_map'
        combo = WHITE if index == 2 and ('macrocolor' in shader or world) else _data(i, name)
        gloss = i.texture(name, 1., alpha=True) if frost else channel(combo, 1)
        if index == 2 and world:
            gloss = _saturate(_product(_luminance(albedo, (.2125, .7154, .0721)), 5.))
        cavity = ao if duplicate else channel(combo, 1 if frost else 0)
        cavity = _lerp(1., cavity, i.get(key + 'cavity', 1.))
        metal = _lerp(metal, _product(channel(combo, 0 if frost else 2), i.get(key + 'metallic')), weight)
        rough = _lerp(rough, _product(gloss, i.get(key + 'roughness', 1.)), weight)
        ao = _lerp(ao, cavity, weight)

    if i.has_texture('macro_normal_map'):
        gain = _product(macro, i.get('macro_intensity', 1.))
        d.extensions['detail_normal'] = _strength(_normal(i, d, 'macro_normal_map'), gain)
        d.extensions['detail_normal_convention'] = d.normal_convention
    if 'vertalpha' in shader and len(weights) == 3:
        # With white vertex alpha each layer contributes 1 - w * (1 - height).
        weights[0] = _one_minus(expr('ADD', weights[1], weights[2]))
        coverage = 3.
        for w, h in zip(weights, heights):
            coverage = expr('SUBTRACT', coverage, _product(w, _one_minus(h)))
        d.opacity = _saturate(expr('DIVIDE', coverage, expr('MAXIMUM', .001, i.get('alpha_mask_falloff', 1.))))
    if i.has_texture('team_color_map'):
        from .halo1 import _object_color
        tint = i.get('Primary Change Color', WHITE)
        mask = i.texture('team_color_map', 0., alpha=True)
        if _object_color(tint):
            if tint.node.type == 'MIX':
                tint = tint.node.inputs[7].links[0].from_socket
            d.extensions['change_color'] = dict(mask=expr('COMBINE', mask, 0., 0.), alpha=0.,
                mode='two_change_color', count=1, runtime_slots=(0,), colors=(tint, WHITE, WHITE, WHITE),
                multiply_layers=True)
        elif tint != WHITE:
            albedo = mix(albedo, tint, mask)
    if plaster:
        albedo = mul(albedo, i.texture('grundge_coMap'))
    if 'macrocolor' in shader:
        albedo = mul(albedo, mul(i.texture('macro_coMap', NEUTRAL_DETAIL), 2. ** 2.2))
    if world or 'macroao' in shader:
        albedo = mul(albedo, alpha if world else _product(alpha, 2. ** 2.2))
    if paint:
        albedo = mul(albedo, _one_minus(_product(cloud, i.get('macro_darkening_multiplier'))))
        rough = _saturate(expr('ADD', rough, _product(cloud, i.get('macro_roughness_multiplier'))))
        coeff = _lerp(coeff, i.get('blend_rough_spec_coefficient', .04), cloud)
    diffuse = _one_minus(coeff) if i.port('layer_0_spec_coefficient') else 1.
    _lighting(i, d, albedo, metal, ao, rough, coeff=coeff, diffuse=diffuse)
    if 'on_alpha' in shader:
        d.specular_intensity = i.constant('spec_intensity', 1.)
