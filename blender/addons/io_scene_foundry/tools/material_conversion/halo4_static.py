"""Static interpretations for Halo 4 shaders without a matching native target.

Mesh, scene-buffer and time-dependent effects are deliberately kept out of
the strict conversion path. See also H4EK/data/shaders/material_shaders.
"""
from dataclasses import replace

from .common import BLACK, WHITE, NORMAL, NEUTRAL_DETAIL, channel, mix, mul
from .model import Diagnostic, TextureSample, UnsupportedMaterial, expression as expr
from .halo3 import _lerp, _saturate
from .halo4_source import _data, _emission, _luminance, _normals, _product, _reflection, _specular, _static, _surface


def eye(i, d):
    # Both lobes have independent strengths. Use the outer normal and
    # outer inverse-power endpoints for the single destination lobe.
    ctrl = i.texture('eye_control_map')
    tint = mix(WHITE, i.get('iris_tint', WHITE), i.texture('eye_control_map', 1., alpha=True))
    color = mul(mul(i.texture('color_map'), tint), i.get('albedo_tint', WHITE))
    d.base_color = mul(color, i.get('diffuse_intensity', 1.))
    rgb = BLACK
    for index, key in enumerate(('iris_in_', 'iris_out_')):
        spec = mix(i.get(key + 'spec_color', WHITE), color, i.get(key + 'albedo_mix'))
        rgb = expr('ADD_COLOR', rgb, mul(spec, _product(channel(ctrl, index), i.get(key + 'spec_intensity', 1.))))
    _specular(i, d, 1., 1., rgb, color)
    power = _lerp(i.get('iris_out_power_max'), i.get('iris_out_power_min', .01), channel(ctrl, 2))
    d.specular_power = expr('DIVIDE', 1., expr('MAXIMUM', power, 1.e-5))
    _normals(i, d, 'iris_out_normal_map')
    _reflection(i, d, 1.)
    d.reflection_intensity = i.constant('reflection_intensity1', 1.)
    d.extensions['reflection_fresnel_endpoints'] = (1., i.constant('reflection_intensity2', 1.) / max(d.reflection_intensity, 1.e-5))
    d.diagnostics.append(Diagnostic('h4_eye', 'Iris highlights share the outer normal and gloss'))


def _layers(i, d):
    if i.has_texture('r_color'):
        weights = i.texture('blend_map', (1., 0., 0., 1.))
        d.base_color = BLACK
        for index, prefix in enumerate('rgb'):
            rgb = mul(i.texture(prefix + '_color'), i.get(prefix + '_color_tint', WHITE))
            d.base_color = expr('ADD_COLOR', d.base_color, mul(rgb, channel(weights, index)))
        _normals(i, d, 'r_normal')
        d.specular_intensity = 0.
        return
    # Height-blended materials use R for layer 1, G for layer 2, and
    # composite in that order. Do not treat RGB as three channel weights.
    blend = i.texture('blend_map', BLACK)
    normal = i.sampler('layer0_nmMap', 'layer0_normal1_map', 'layer0_normal_map')
    _normals(i, d, normal)
    color, spec, gloss, reflection = BLACK, BLACK, 1., 1.
    for index in range(3):
        key = f'layer{index}_'
        name = i.sampler(key + 'coMap', key + 'color_map')
        if not i.has_texture(name) or (index and not i.has_texture('blend_map')):
            break
        rgb = i.texture(name)
        layer = mul(rgb, i.get((key + 'co_tint', key + 'albedo_tint'), WHITE))
        sp = i.sampler(key + 'spMap', key + 'spec_map')
        if i.has_texture(sp):
            tint = mul(i.texture(sp), i.get(key + 'sp_tint', WHITE))
            shine = i.texture(sp, 1., alpha=True)
        elif i.port(key + 'specular_color'):
            diff = key + 'specular_diff_'
            gray = mix(rgb, _luminance(rgb), i.get(diff + 'desaturate'))
            source = expr('GAMMA', gray, i.get(diff + 'power', 1.))
            source = expr('CLAMP_COLOR', expr('ADD_COLOR', mul(source, i.get(diff + 'scale', 1.)), i.get(diff + 'offset')))
            tint = mix(i.get(key + 'specular_color'), source, i.get(key + 'specular_use_diffuse'))
            shine = i.get((key + 'specular_roghness', key + 'specular_roughness'), 1.)
        else:
            tint, shine = BLACK, 1.
        cube = 1.
        if i.has_texture(key + 'control_map_spglrf'):
            ctrl = i.texture(key + 'control_map_spglrf')
            tint = mul(tint, channel(ctrl))
            shine = channel(ctrl, 1)
            cube = _product(channel(ctrl, 2), i.get(key + 'reflection_intensity', 1.))
        if not index:
            color, spec, gloss, reflection = layer, tint, shine, cube
            continue
        weight = channel(blend, index - 1)
        influence = i.get(key + 'height_influence')
        if influence:
            height = i.texture(name, 1., alpha=True)
            raised = _saturate(expr('SUBTRACT', expr('ADD', weight, height), 1.))
            weight = _lerp(weight, raised, influence)
        color = mix(color, layer, weight)
        spec = mix(spec, tint, weight)
        gloss = _lerp(gloss, shine, weight)
        reflection = _lerp(reflection, cube, weight)
    detail = i.texture(i.sampler('all_layers_color_detail_map', 'color_detail_map'), NEUTRAL_DETAIL)
    if detail != NEUTRAL_DETAIL:
        color = mul(color, mul(detail, 2. ** 2.2))
    d.base_color = color
    if spec != BLACK:
        _specular(i, d, 1., gloss, spec, color)
    else:
        d.specular_intensity = 0.
    _reflection(i, d, reflection)


def _snow(i, d):
    # Surface slope, per-vertex bias and view-dependence are unavailable
    # without geometry. Keep the bias and authored diffuse-alpha influence.
    _normals(i, d)
    base = mul(i.texture('color_map'), i.get('albedo_tint', WHITE))
    if i.has_texture('color_detail_map'):
        base = mul(base, mul(i.texture('color_detail_map', NEUTRAL_DETAIL), 2. ** 2.2))
    alpha = i.texture('color_map', 1., alpha=True)
    bias = i.get('mask_bias', .5)
    weight = _product(bias, _lerp(1., expr('SUBTRACT', 1., alpha), i.get('mask_diffuse_alpha_influence')))
    if i.has_texture('maskbias_map'):
        weight = channel(i.texture('maskbias_map'))
    weight = expr('POWER', _saturate(_product(weight, i.get('mask_intensity', 1.))), i.get('mask_power', 1.))
    color = mix(base, mul(i.texture('color1_map'), i.get('albedo1_tint', WHITE)), weight)
    d.base_color = mul(color, i.get('diffuse_intensity', 1.))
    def spec(index):
        name = f'specular{index}_'
        tint = mul(i.get(name + 'color', WHITE), mix(WHITE, color, i.get(name + 'mix_albedo')))
        return mul(tint, i.get(name + 'intensity', 1.))
    _specular(i, d, 1., 1., mix(spec(0), spec(1), weight), color)
    d.specular_power = _lerp(i.get('specular0_power', 20.), i.get('specular1_power', 20.), weight)
    _reflection(i, d, 1.)


def _sky_terrain(i, d):
    colors = _data(i, 'color_combo_map')
    blend = _data(i, 'mix_map')
    trees = _data(i, 'tree_color_map')

    def tinted(key, value):
        color = i.get((key + '_color', key + '_tint'), WHITE)
        return mul(mul(color, value), i.get(key + '_intensity', 1.))

    sharpness = i.get('mid_sharpness', 1.)
    middle = _saturate(expr('POWER', _product(channel(blend, 1), sharpness), sharpness))
    base = mix(tinted('bottom', channel(colors, 1)), tinted('middle', channel(colors)),
               _product(i.get('middle_opacity', 1.), middle))
    snow = _saturate(expr('POWER', channel(blend, 2), i.get('snow_sharpness', 1.)))
    base = expr('ADD_COLOR', base, expr('CLAMP_COLOR', expr('ADD_COLOR', base, tinted('snow', snow))))
    mask = _saturate(expr('SUBTRACT', i.texture('tree_color_map', 1., alpha=True), expr('SUBTRACT', 1., channel(blend))))
    weight = _product(i.get('tree_opacity', 1.), expr('POWER', mask, 1. - i.constant('tree_mask_intensity')))
    base = mix(base, tinted('tree', trees), weight)
    modulation = tinted('modulate', expr('GAMMA', i.texture('modulate_map'), i.get('modulate_sharpness', 1.)))
    amount = expr('CLAMP_COLOR', mul(modulation, expr('SUBTRACT', 1., snow)))
    d.base_color = expr('ADD_COLOR', base, mul(base, amount))
    _normals(i, d, 'macro_normal_map')
    d.normal = mix(d.normal, i.texture('tree_normal_map', NORMAL), weight)


def _sky_illumination(i, d):
    color = i.texture('color_texture')
    tint = i.get('albedo_tint', WHITE)
    base = mul(color, tint)
    if i.constant('has_alpha', False):
        d.opacity = i.texture('color_texture', 1., alpha=True)
        d.alpha_test = True
    if i.has_texture('lightning_mask_1'):
        flashes = BLACK
        for index in (1, 2):
            lights = mul(i.texture(f'lightning_mask_{index}'), i.texture(f'lightning_scroll_{index}'))
            for slot in range(3):
                flash = mul(i.get(f'lightning{slot + 1}_tint', WHITE), channel(lights, slot))
                flashes = expr('ADD_COLOR', flashes, flash)
        darkness = expr('POWER', expr('SUBTRACT', 1., _luminance(color)), i.get('lightningmask_power', 1.))
        base = expr('ADD_COLOR', base, mul(flashes, _saturate(_product(darkness, i.get('lightningmask_intensity', 1.)))))
    d.base_color = mul(mul(base, tint), i.get('albedo_intensity', 1.))
    glow = expr('GAMMA', base, i.get('si_power', 1.))
    _emission(d, mix(glow, _luminance(glow), i.get('si_desaturate')), WHITE, i.constant('si_intensity', 1.))


def _sky_water(i, d):
    d.family = 'surface'
    d.base_color = mul(i.texture('color_map'), i.get('water_tint', WHITE))
    _normals(i, d, 'waves01_normal_map')
    # Sum all three tangent XY pairs. The first layer supplies Z.
    xy = [channel(d.normal, c) for c in range(2)]
    for key in ('waves02_normal_map', 'waves03_normal_map'):
        wave = i.texture(key, NORMAL)
        flip = i.normal_convention(key, wave) != d.normal_convention
        for c in range(2):
            value = expr('SUBTRACT', channel(wave, c), .5)
            xy[c] = expr('SUBTRACT' if c and flip else 'ADD', xy[c], value)
    strength = _product(i.get('wave_strength', 1.), .0833)
    d.normal = expr('COMBINE', *(_lerp(.5, v, strength) for v in xy), channel(d.normal, 2))
    mask = i.texture('color_map', 1., alpha=True)
    noise = expr('POWER', channel(_data(i, 'noise_map')), i.get('noise_intensity', 1.))
    edge = expr('POWER', expr('SUBTRACT', 1.00001, mask), -i.constant('edge_intensity', 1.))
    d.opacity = _saturate(expr('SUBTRACT', edge, noise))
    d.alpha_test, d.alpha_threshold = True, 254.5 / 255.
    d.specular_power = expr('POWER', 512., i.get('water_roughness', 1.))
    d.specular_mask = mask
    d.specular_intensity = .04 * i.constant('light_1_intensity', 1.)
    d.specular_color = i.constant('light_1_color', WHITE)
    _reflection(i, d, mask)
    d.reflection_intensity = i.constant('reflection_strength', 1.)
    d.extensions['h4_fresnel'] = dict(fresnel_power=5., fresnel_intensity=1., fresnel_inv=1.,
                                      fresnel_mask_reflection=.96, reflection_normal=1.)
    d.diagnostics.append(Diagnostic('h2a_sky_water',
        'Wave normals use static UVs without rotation. Destination lighting replaces the fixed sun and fog'))


def _shore_water(i, d, foam_only):
    _normals(i, d)
    color = i.texture('color_map')
    alpha = i.texture('color_map', 1., alpha=True)
    if foam_only:
        # HEIGHT_MASK compares the higher of the two texture heights to
        # vertex alpha. Use full vertex opacity for a mesh-independent bake.
        other = i.texture('color_map2', BLACK)
        color = expr('COMBINE', *(expr('MAXIMUM', channel(color, c), channel(other, c)) for c in range(3)))
        albedo = mul(color, i.get('albedo_tint', WHITE))
        height = expr('MAXIMUM', alpha, i.texture('color_map2', 0., alpha=True))
        threshold = expr('MAXIMUM', .001, i.get('threshold_softness', .1))
        d.opacity = _lerp(1., _saturate(expr('DIVIDE', height, threshold)), i.get('height_influence', 1.))
        rgb = i.texture('specular_map')
        gloss = i.texture('specular_map', 1., alpha=True)
        # The .fx explicitly addresses specular_map with normal_map_transform.
        if isinstance(rgb, TextureSample) and isinstance(d.normal, TextureSample):
            rgb = replace(d.normal, node=rgb.node, color_space=rgb.color_space)
            gloss = replace(rgb, channel='Alpha')
        _specular(i, d, 1., gloss, rgb, albedo)
    else:
        foam = mul(i.texture('foam_map'), i.get('foam_tint', WHITE))
        coverage = _product(i.texture('foam_map', 0., alpha=True), _saturate(i.get('foam_intensity', 1.)))
        albedo = mix(mul(color, i.get('albedo_tint', WHITE)), foam, coverage)
        # Opaque foam suppresses both the highlight and the cube, while
        # the original water alpha remains the framebuffer opacity.
        d.opacity = alpha
        mask = _lerp(1., alpha, i.get('diffuse_alpha_mask_specular'))
        mask = _product(mask, expr('SUBTRACT', 1., coverage))
        _specular(i, d, mask, 1., WHITE, albedo)
        _reflection(i, d, mask)
        d.normal = mix(NORMAL, d.normal, _product(i.get('normal_intensity', 1.), alpha))
        if 'detail_normal' in d.extensions:
            d.extensions['detail_normal'] = mix(NORMAL, d.extensions['detail_normal'], alpha)
    gain = i.constant('diffuse_intensity', 1.)
    d.extensions.update(h4_albedo=(albedo, NEUTRAL_DETAIL), h4_diffuse=gain)
    d.base_color = mul(albedo, gain)


def _sky(i, d):
    if i.has_texture('color_combo_map'):
        return _sky_terrain(i, d)
    if i.has_texture('color_texture'):
        return _sky_illumination(i, d)
    if i.has_texture('cloud_alpha_map'):
        cloud = i.texture('cloud_alpha_map')
        fade = channel(i.texture('cloud_mask_map'))
        d.base_color = mul(mul(cloud, i.get('cloud_color', WHITE)), fade)
        d.opacity = _product(_product(channel(cloud), fade), i.get('cloud_opacity', 1.))
        _normals(i, d, 'cloud_normal_map')
        return
    if i.has_texture('cloud_map') and i.has_texture('shadow_map'):
        clouds = i.texture('cloud_map')
        shade = _saturate(expr('SUBTRACT', 1., _product(channel(clouds, 1), i.get('cloud_shadow_intensity'))))
        sky = expr('ADD_COLOR', mul(i.texture('color_map'), shade), i.get('ambient_color', BLACK))
        sky = expr('ADD_COLOR', sky, _product(channel(clouds), i.get('cloud_intensity', 1.)))
        d.base_color = mul(sky, i.texture('shadow_map'))
        return
    if i.port('water_tint') and i.has_texture('waves01_normal_map'):
        return _sky_water(i, d)
    if i.port('albedo_tint'):
        d.base_color = mul(i.texture('color_map'), i.get('albedo_tint', WHITE))
        if i.has_texture('detail_color_map'):
            d.base_color = mul(d.base_color, mul(i.texture('detail_color_map', NEUTRAL_DETAIL), 2. ** 2.2))
        _normals(i, d)
        return
    if i.has_texture('texture_01_map'):
        def layer(index):
            key = f'texture_{index:02}_'
            return mul(mul(i.texture(key + 'map'), i.get(key + 'color', WHITE)), i.get(key + 'intensity', 1.))

        def combine(a, b, control):
            return expr('ADD_COLOR', a, b) if i.constant(control, False) else mul(a, b)

        first = combine(layer(1), layer(2), 'one_plus_two')
        second = combine(layer(3), layer(4), 'three_plus_four')
        third = combine(layer(5), layer(6), 'five_plus_six')
        color = combine(combine(first, second, 'onetwo_plus_threefour'), third, 'onetwothreefour_plus_fivesix')
        d.base_color = expr('GAMMA', mul(color, i.get('combined_intensity', 1.)), i.get('edge_sharpness', 1.))
        return
    if i.port('top_color'):
        d.base_color = mul(mix(i.get('top_color'), i.get('bottom_color'), .5), i.get('si_intensity', 1.))
        return
    d.base_color = mul(mul(i.texture('color_map'), i.get('color_tint', WHITE)), i.get('color_intensity', 1.))
    d.opacity = _product(i.texture('color_map', 1., alpha=True), i.get('alpha_intensity', 1.))
    for key, name in [('detail', 'color_detail_map'), ('third', 'third_map'), ('top', 'color_top_map'), ('mask', 'mask_map')]:
        if not i.has_texture(name):
            continue
        color = mul(mul(i.texture(name), i.get(key + '_tint', WHITE)), i.get(key + '_intensity', 1.))
        alpha = _product(i.texture(name, 1., alpha=True), i.get(key + '_alpha_intensity', 1.))
        if key == 'top':
            d.base_color = mix(d.base_color, color, alpha)
            d.opacity = _saturate(expr('ADD', d.opacity, alpha))
        else:
            d.base_color = mul(d.base_color, color)
            d.opacity = _product(d.opacity, alpha)


def _meter(i, d):
    d.opacity = i.texture('color_map', 1., alpha=True)
    d.base_color = mul(mul(i.texture('color_map'), i.get('albedo_tint', WHITE)), i.get(('albedo_intensity', 'diffuse_intensity'), 1.))
    visible = expr('SUBTRACT', 1., expr('LESS_THAN', channel(i.texture('meter_map')), .5))
    off = expr('LESS_THAN', i.get('meter_value'), i.texture('meter_map', 1., alpha=True))
    glow = mix(i.get(('meter_on_color', 'meter_color_on'), WHITE), i.get(('meter_off_color', 'meter_color_off'), BLACK), off)
    _emission(d, mul(glow, visible), WHITE, 1.)


def plasma(i, d):
    a = channel(i.texture(i.sampler('noise_a_map', 'noise_map_a')))
    b = channel(i.texture(i.sampler('noise_b_map', 'noise_map_b')))
    delta = expr('MAXIMUM', expr('SUBTRACT', a, b), expr('SUBTRACT', b, a))
    diff = expr('SUBTRACT', 1., delta)
    mask = i.texture('alpha_mask_map', 1., alpha=True)
    glow = BLACK
    previous = 0.
    for key in ('sharp', 'medium', 'wide'):
        edge = expr('POWER', diff, i.get('thinness_' + key, 1.))
        strength = _product(expr('SUBTRACT', edge, previous), i.get('color_' + key + '_alpha', 1.))
        glow = expr('ADD_COLOR', glow, mul(i.get('color_' + key, WHITE), strength))
        previous = edge
    _emission(d, mul(glow, mask), WHITE, i.constant('self_illum_intensity', 1.))


def _effect(i, d, shader):
    d.family = 'unlit'
    if shader.startswith('ca_skybox'):
        _sky(i, d)
    elif shader == 'constant_meter':
        _meter(i, d)
    elif shader.startswith('forerunner_lewis_lights'):
        d.opacity = i.texture('selfillum_map', 1., alpha=True)
        d.base_color = mul(mul(i.texture('selfillum_map'), i.get('si_color', WHITE)), i.get('si_intensity', 1.))
    elif shader.startswith('ca_color_warp'):
        alpha = channel(i.texture('alpha_map'))
        color = mul(i.texture('diffuse_map'), i.get('diffuse_tint', WHITE))
        d.base_color = mul(color, _product(alpha, i.get('diffuse_intensity', 1.)))
        d.opacity = _product(alpha, i.texture('diffuse_map', 1., alpha=True))
        _emission(d, mul(i.texture('selfillum_map'), alpha), i.constant('si_color', WHITE), i.constant('si_intensity', 1.))
    elif shader == 'energy_sword' and i.has_texture('fog_map'):
        core = i.texture('color_map')
        frost = _product(i.texture('flow_map', 1., alpha=True),
                         expr('ADD', _product(i.get('frost_energy_intensity'), channel(core)), i.get('frost_edge_intensity')))
        color = expr('ADD_COLOR', mul(core, i.get('core_tint', WHITE)), mul(i.get('frost_tint', WHITE), frost))
        for key, rgb in (('core', core), ('detail', i.texture('detail_map'))):
            color = expr('ADD_COLOR', color, mul(expr('GAMMA', rgb, i.get(key + '_power', 1.)), i.get(key + '_intensity')))
        fog = _product(channel(i.texture('fog_map')), i.get('fog_intensity'))
        d.base_color = expr('ADD_COLOR', color, mul(i.get('fog_tint', WHITE), fog))
        d.opacity = _saturate(_product(_luminance(d.base_color), i.get('alpha_strength', 1.)))
    elif shader == 'energy_sword' and i.has_texture('palette_map'):
        a = channel(_data(i, 'noise_a_map'))
        b = channel(_data(i, 'noise_b_map'))
        delta = expr('MAXIMUM', expr('SUBTRACT', a, b), expr('SUBTRACT', b, a))
        edge = expr('SUBTRACT', 1., i.texture('alpha_mask_map', 1., alpha=True))
        index = _saturate(expr('ADD', delta, _product(edge, i.get('alpha_modulation_factor'))))
        tint = mul(i.get('self_illum_color', WHITE), i.get('self_illum_intensity', 1.))
        overlay = mul(_data(i, 'overlay_map'), mul(_data(i, 'overlay_detail_map', NEUTRAL_DETAIL), 2. ** 2.2))
        overlay = mul(overlay, mul(i.get('overlay_tint', WHITE), i.get('overlay_intensity', 1.)))
        d.extensions['sword_palette'] = (_data(i, 'palette_map'), index, i.get('palette_v_coordinate', .5),
                                         tint, overlay, _data(i, 'overlay_multiply_map'))
    elif shader in {'plasma', 'energy_sword'}:
        d.base_color = BLACK
        plasma(i, d)
    elif shader.startswith('env_distancefade'):
        d.base_color = mul(mul(i.texture('color_map'), i.get('si_color', WHITE)), i.get('si_intensity', 1.))
        d.opacity = i.texture('color_map', 1., alpha=True)
    elif shader == 'plasma_palettized':
        a = channel(i.texture('noise_a_map'))
        b = channel(i.texture('noise_b_map'))
        index = expr('MAXIMUM', expr('SUBTRACT', a, b), expr('SUBTRACT', b, a))
        d.extensions['h4_palette'] = (i.texture('palette'), index, i.get('self_illum_color', WHITE),
                                      i.get('self_illum_intensity', 1.))
    elif shader.startswith('ca_softedge'):
        d.base_color = mix(i.get('colorBlack', BLACK), i.get('colorWhite', WHITE), .5)
    else:
        name = i.sampler('base_map', 'color_map', 'diffuse_map', 'overlay_map', 'circuit_map')
        if not i.has_texture(name):
            raise UnsupportedMaterial(f'{d.template} has no independent surface bitmap')
        tint = i.get(('tint_color', 'overlay_tint', 'albedo_tint', 'data_flow_color', 'color_multiplier'), WHITE)
        d.base_color = mul(i.texture(name), tint)
        d.opacity = i.texture(name, 1., alpha=True)
        if i.has_texture('detail_map'):
            d.base_color = mul(d.base_color, i.texture('detail_map'))


def _lava(i, d):
    # The lava control has no specular channels. R mixes crust layers,
    # G selects crust over glow, and B suppresses darkening.
    ctrl = i.texture('control_map')
    slow = i.texture('color_map')
    dark = expr('POWER', channel(slow), i.get('slow_crust_intensity', 1.))
    slow = mul(slow, _lerp(dark, 1., channel(ctrl, 2)))
    crust = mix(slow, i.texture('color1_map'), channel(ctrl))
    lava = mul(expr('GAMMA', i.texture('selfillum_map'), i.get('si_contrast', 1.)), i.get('si_color', WHITE))
    d.family = 'unlit'
    d.base_color = mul(mix(lava, crust, channel(ctrl, 1)), i.get('si_intensity', 1.))
    _normals(i, d, 'lava_normal_map')


def surface(i, d, shader):
    d.specular_intensity = 0.
    if shader == 'explicit_shaders/effects/volume_fog':
        d.family = 'unlit'
        d.base_color = i.get('Preview fog color', WHITE)
        density = _saturate(_product(i.get('Preview fog distance', 1.), i.get('distance_scale', 1.)))
        d.opacity = _saturate(expr('ADD', density, _product(channel(i.texture('noise_map')), i.get('noise_intensity'))))
        loss = 'Volume fog is approximated at the preview distance with static noise'
    elif shader == 'explicit_shaders/postprocess/volumetric_light_shafts':
        d.family = 'unlit'
        d.base_color = mul(i.texture('mask_map'), i.get('masked_intensity', 1.))
        loss = 'Light shafts use the authored mask without the scene depth buffer'
    elif shader.startswith('decals/') and i.has_texture('color_map'):
        d.base_color = mul(i.texture('color_map'), i.get('tint_color', WHITE))
        d.opacity = i.texture(i.sampler('alpha_map', 'color_map'), 1., alpha=True)
        _normals(i, d)
        d.blend_mode = 'alpha_blend'
        loss = 'Decal color and coverage use a flat surface without receiver projection'
    elif shader in {'ca_water_zan', 'ca_water_foam_zan'}:
        _shore_water(i, d, shader == 'ca_water_foam_zan')
        loss = 'Water uses full vertex opacity without wave deformation or UV distortion'
    elif shader.startswith('water/'):
        d.base_color = mix(i.get('water_color_pure', (.05, .12, .15, 1.)), i.texture('diffuse_map'), i.get('diffuse_map_mix'))
        d.opacity = channel(i.texture('alpha_map', .5))
        d.blend_mode = 'alpha_blend'
        _reflection(i, d, 1.)
        loss = 'Water retains tint, coverage and cubemap without waves, foam or scene refraction'
    elif i.has_texture('layer0_coMap') or i.has_texture('r_color') or i.has_texture('layer0_color_map'):
        _layers(i, d)
        loss = 'Baked terrain layers use the first normal, neutral vertex and cloud modulation, or layer zero for vertex-only blends'
    elif shader.startswith(('ca_snow', 'ca_dirty')):
        _snow(i, d)
        loss = 'Snow or dirt coverage uses the bitmap mask and bias without mesh slope or vertex modulation'
    elif shader == 'ca_special_foliage_fakelit':
        d.base_color = mul(i.texture('color_map'), mul(_data(i, 'tint_map'), 2.))
        d.opacity = i.texture('color_map', 1., alpha=True)
        d.alpha_test = True
        _normals(i, d)
        loss = 'Foliage retains the UV tint and cutout without fixed directional lights or wind'
    elif shader == 'special_lava_lasagna':
        _lava(i, d)
        loss = 'Lava and crust use the authored control channels without animated distortion'
    elif shader == 'special_breach_hole_ref':
        _surface(i, d, shader)
        # At the authored lava height the initial mask is one. The .fx
        # subtracts occlusion R and derives reflection from the complement.
        occ = _product(channel(i.texture('control_map_sirf')), i.get('occlusion_intensity', 1.))
        glow = _saturate(expr('SUBTRACT', 1., occ))
        _emission(d, mul(WHITE, glow), i.constant('si_color', WHITE), i.constant('si_intensity', 1.))
        d.reflection_mask = expr('POWER', _saturate(occ), i.get('reflection_mask_power', 1.))
        loss = 'Breach lava uses the authored height without vertex occlusion or edge darkening'
    elif shader.startswith(('special_', 'ca_special_', 'env_m90_', 'ca_organic_', 'dlc_', 'matcap_',
                            'snow_', 'forerunner_parallax', 'xsrf_fill_')) and i.has_texture('color_map'):
        _surface(i, d, shader)
        if i.has_texture('selfillum_map'):
            _emission(d, i.texture('selfillum_map'), i.constant('si_color', WHITE), i.constant('si_intensity', 1.))
        loss = 'Static surface uses the primary layer without view, height or displacement effects'
    elif shader.startswith(('fx/', 'screen/', 'ca_', 'constant_meter', 'forerunner_lewis_', 'plasma',
                            'halogram', 'xsrf_', 'energy_sword', 'env_distancefade')):
        _effect(i, d, shader)
        loss = 'Static effect omits scrolling, palette lookups, projection and scene-dependent modulation'
    else:
        raise UnsupportedMaterial(f'{d.template} needs a specialised mapping')
    _static(d, 'h4_static', loss)
