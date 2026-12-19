"""Decode Halo 2 shader bindings into editable surfaces and write H2 destination tags."""
import json
import re

from .common import BLACK, WHITE, NORMAL, NEUTRAL_DETAIL, Inputs, channel, lighting_note, mix, mul
from .model import LINEAR_SOURCES, MATERIAL_GAMES, Diagnostic, MaterialDescription, UnsupportedMaterial, expression as expr


# Only reviewed profiles belong here. Similar names can use different sources
# for alpha test, reflection, self-illumination and even the detail blend.
CHANGE_COLOR_TEMPLATES = {
    'tex_bump_one_change_color': 1, 'tex_bump_two_change_color': 2, 'tex_bump_four_change_color': 4,
    'tex_bump_env_two_change_color': 2, 'tex_bump_env_four_change_color': 4,
    'tex_bump_env_two_change_color_combined': 2, 'tex_bump_env_two_change_color_indexed': 2,
    'tex_bump_env_illum_two_change_color': 2, 'tex_bump_env_illum_two_change_color_combined': 2,
    'tex_bump_env_illum_four_change_color_no_lod': 4,
    'tex_bump_env_two_change_color_multiply_map_self_illum': 2,
}
BLENDED_DETAIL = {
    'tex_detail_blend', 'tex_bump_detail_blend', 'tex_bump_detail_blend_detail',
    'tex_bump_detail_keep_blend', 'tex_bump_three_detail_blend',
    'tex_bump_detail_blend_specular', 'tex_bump_detail_blend_specular_dblmult',
    'tex_bump_env_detail_blend_specular',
}
TWO_DETAIL = {'tex_bump_two_detail', 'tex_bump_env_two_detail', 'tex_bump_env_two_detail_combined'}
OVERLAY = {'tex_bump_detail_overlay', 'tex_bump_env_detail_overlay', 'tex_bump_env_detail_overlay_combined'}
TILING_SPECULAR = {'tex_bump_tiling_specular', 'tex_bump_env_tiling_specular', 'tex_bump_env_illum_tiling_specular'}
BASE_ONLY = {'tex_bump_env_no_detail', 'tex_bump_illum_3_channel', 'tex_bump_illum_alpha_test',
             'tex_bump_illum_alpha_test_illum', 'tex_bump_illum_alpha_test_single_pass'}
BASE_MASK = {'tex_bump_alpha_test_clamped', 'tex_bump_alpha_test_clamped_single_pass', 'tex_bump_detail_keep',
             'tex_bump_dprs_env', 'tex_bump_dprs_env_illum', 'tex_bump_env_fast_masked',
             'tex_bump_illum_bloom', 'tex_bump_illum_detail', 'tex_illum', 'tex_illum_bloom',
             'tex_bump_env_illum_3_channel_occlusion_combined'}
PRT = {'prt_simple', 'prt_lightmap', 'prt_simple_lm_emissive', 'prt_scarab'}
SURFACE_TEMPLATES = {
    'tex_bump', 'tex_bump_shiny', 'tex_env', 'tex_bump_env', 'tex_bump_illum', 'tex_bump_env_illum',
    'tex_bump_env_combined', 'tex_bump_env_clamped', 'tex_bump_env_clamped_combined',
    'tex_bump_env_dbl_spec', 'tex_bump_env_illum_combined',
    'tex_alpha_test', 'tex_bump_alpha_test', 'tex_bump_alpha_test_single_pass', 'tex_bump_env_alpha_test',
    'tex_bump_env_alpha_test_combined', 'tex_bump_env_alpha_test_indexed',
    'tex_bump_illum_no_specular', 'tex_bump_no_alpha', 'tex_env_3_channel_illum',
    'tex_bump_env_illum_3_channel', 'tex_bump_env_illum_3_channel_combined',
    'tex_bump_env_illum_3_channel_combined_unfucked', 'Basic H2 shader',
    'tex_bump_illum_detail_honor_guard', 'tex_bump_env_illum_detail_honor_guard',
} | BLENDED_DETAIL | TWO_DETAIL | OVERLAY | TILING_SPECULAR | BASE_ONLY | BASE_MASK | PRT
GLASS = {'one_alpha_env', 'one_alpha_env_illum', 'one_alpha_env_fixed', 'two_alpha_env_illum',
         'two_alpha_env_detail', 'two_alpha_env_multichannel', 'sky_one_alpha_env',
         'sky_one_alpha_env_clamped', 'sky_one_alpha_env_illum', 'one_alpha_env_illum_specular_mask'}
ADDITIVE = {'one_add_env_illum', 'one_add_env_illum_clamped', 'two_add_env_illum',
            'two_add_env_illum_3_channel', 'one_add_illum_no_fog'}
UNLIT = {'illum', 'illum_detail', 'foundry_h2.illum_detail', 'illum_clamped', 'illum_opaque',
         'illum_3_channel', 'illum_3_channel_opaque', 'one_add_illum', 'one_add_illum_detail',
         'sky_one_add_illum_detail'}


def identity(group):
    path = group.get('h2_template_path', '').replace('\\', '/').removesuffix('.shader_template')
    name = group.get('h2_template')
    if path:
        return path, path.rsplit('/', 1)[-1]
    resource = group.get('foundry_h2_resource_name', group.get('foundry_h2_source_group', group.name))
    resource = re.sub(r'\.\d{3,}$', '', resource)
    if name:
        return name, name
    if resource in {'Basic H2 shader', 'foundry_h2.illum_detail'}:
        return resource, resource
    return '', ''


def recognizes(node):
    return node.type == 'GROUP' and node.node_tree is not None and bool(identity(node.node_tree)[0])


def prepare_static_inputs(source, builder):
    """Select explicit H2 fallbacks without editing the source nodes."""
    from .graph import prepare_sequences
    prepare_sequences(builder, 'h2_sequence')

    # A shader-only import often has no object driving the glow. Use the
    # brightest authored endpoint so pulsing lights still have a visible mask.
    values = {}
    for port in source.inputs:
        if not port.is_linked or not re.fullmatch(r'(self_illum|channel_[abc])_(color|brightness)|burn_scale|detail_map_value_scale', port.name):
            continue
        function = port.links[0].from_node
        if function.type != 'GROUP' or not function.node_tree or not function.node_tree.get('foundry_shader_function'):
            continue
        kind = 'color' if port.type == 'RGBA' else 'float'
        for helper in function.node_tree.nodes:
            if (helper.type != 'GROUP' or not helper.node_tree or
                    not re.fullmatch(r'Function - [234]-' + kind + r'(?:\.\d+)?', helper.node_tree.name)):
                continue
            stops = [p for p in list(helper.inputs)[1:] if p.type == port.type and not p.is_linked]
            if len(stops) < 2:
                continue
            if kind == 'color':
                values[port.name] = max((tuple(p.default_value) for p in stops), key=lambda c: sum(c[:3]))
            else:
                values[port.name] = max(p.default_value for p in stops)
            break
    if values:
        builder.diagnostics.append(Diagnostic('h2_animation',
            'Static illumination uses the brightest authored endpoints for ' + ', '.join(values)))
    return values


class _H2Inputs(Inputs):
    def __init__(self, source, static_values):
        super().__init__(source)
        self.values = static_values or {}

    def get(self, names, default=0.):
        if names in self.values:
            return self.values[names]
        return super().get(names, default)


def _encoded(rgb):
    return expr('GAMMA', rgb, 1. / 2.2)


def _linear(rgb):
    return expr('GAMMA', rgb, 2.2)


def _clamp(value):
    return expr('MAXIMUM', 0., expr('MINIMUM', 1., value))


def _lerp(a, b, factor):
    return expr('ADD', a, expr('MULTIPLY', expr('SUBTRACT', b, a), factor))


def _detailed(base, detail):
    # H2 doubles the encoded product before decoding it to linear.
    return mul(mul(base, detail), 2. ** 2.2)


def _blended_detail(i, name, base, factor):
    def layer(key):
        return _encoded(i.get(key + '.rgb', NEUTRAL_DETAIL)), i.get(key + '.a', 1.)

    if name == 'tex_bump_three_detail_blend':
        a, b, c = (layer('detail_map_' + suffix) for suffix in 'abc')
        ab = _clamp(expr('MULTIPLY', 2., factor))
        bc = _clamp(expr('SUBTRACT', expr('MULTIPLY', 2., factor), 1.))
        rgb = mix(mix(a[0], b[0], ab), c[0], bc)
        mask = _lerp(_lerp(a[1], b[1], ab), c[1], bc)
    else:
        overlay = name == 'tex_bump_detail_blend_detail'
        a, b = (layer('blend_detail_map_1'), layer('blend_detail_map_2')) if overlay else (
            layer('detail_map'), layer('secondary_detail_map'))
        rgb = mix(a[0], b[0], factor)
        mask = _lerp(a[1], b[1], factor)
        if overlay:
            rgb = mul(mul(rgb, layer('overlay_detail_map')[0]), 2.)
        if 'blend_specular' in name:
            mask = i.get('specular_map.a', 1.)
            if name.endswith('_dblmult'):
                for alpha in (a[1], b[1]):
                    mask = _clamp(expr('MULTIPLY', 2., expr('MULTIPLY', mask, alpha)))
    color = mul(mul(_encoded(base), rgb), 2.)
    return _apply_diffuse(i, color), mask


def _apply_diffuse(i, color):
    tinted = mul(expr('CLAMP_COLOR', color), i.get('diffuse_color', WHITE))
    return _linear(expr('ADD_COLOR', tinted, i.get('diffuse_color_offset', BLACK)))


def _mean_rgb(rgb):
    return expr('DIVIDE', expr('ADD', expr('ADD', channel(rgb), channel(rgb, 1)), channel(rgb, 2)), 3.)


def _surface_maps(i, name, d):
    base = i.get('base_map.rgb', WHITE)
    base_alpha = i.get('base_map.a', 1.)
    detail = i.get('detail_map.rgb', NEUTRAL_DETAIL)
    detail_alpha = i.get('detail_map.a', 1.)
    if name == 'tex_bump_env_two_change_color_multiply_map_self_illum':
        base = mul(base, i.get('multiply_map.rgb', WHITE))
        base_alpha = expr('MULTIPLY', base_alpha, i.get('multiply_map.a', 1.))

    if name in BLENDED_DETAIL:
        d.base_color, d.specular_mask = _blended_detail(i, name, base, base_alpha)
    elif name in OVERLAY:
        secondary = i.get('secondary_detail_map.rgb', NEUTRAL_DETAIL)
        combined = expr('CLAMP_COLOR', _detailed(detail, secondary))
        d.base_color = _apply_diffuse(i, _encoded(_detailed(base, combined)))
        d.specular_mask = 0.
    elif name in BASE_ONLY or i.port('detail_map.rgb') is None:
        d.base_color, d.specular_mask = base, base_alpha
    else:
        d.base_color = _detailed(base, detail)
        d.specular_mask = expr('MULTIPLY', base_alpha, detail_alpha)
        if name not in TWO_DETAIL | PRT:
            d.extensions['halo2']['albedo_layers'] = base, base_alpha, detail, detail_alpha
        if name in TWO_DETAIL:
            d.base_color = _detailed(expr('CLAMP_COLOR', d.base_color), i.get('secondary_detail_map.rgb', NEUTRAL_DETAIL))
            d.specular_mask = expr('MULTIPLY', d.specular_mask, i.get('secondary_detail_map.a', 1.))
        elif name in TILING_SPECULAR:
            d.specular_mask = channel(i.get('specular_monochrome.rgb', WHITE), 2)
        elif name in BASE_MASK:
            d.specular_mask = base_alpha
        elif name == 'tex_bump_env_dbl_spec':
            d.specular_mask = _clamp(expr('MULTIPLY', d.specular_mask, 2.))
        elif name == 'tex_bump_no_alpha':
            d.specular_mask = 1.
        elif name == 'tex_bump_illum_no_specular':
            d.specular_mask = 0.
        elif name in PRT:
            d.base_color = mul(d.base_color, i.get('prt_diffuse_scale', 1.))
            d.diagnostics.append(Diagnostic('h2_prt', 'PRT irradiance and direction use destination lighting'))
        else:
            d.extensions['halo2']['layer_maps'] = base, base_alpha, detail, detail_alpha
    d.normal = i.get('bump_map', NORMAL)
    if name == 'tex_bump_illum_no_specular' or i.port('specular_color', 'specular_glancing_color') is None:
        d.specular_intensity = 0.
    else:
        d.specular_color = i.constant('specular_color', WHITE)
        d.glancing_specular_color = i.constant('specular_glancing_color', d.specular_color)
        d.extensions['specular_tint_gamma'] = 2.2

    if 'alpha_test' in name or i.source.node_tree.get('h2_surface_mode') == 'clip':
        d.alpha_test = True
        # Single-pass bump templates use normal alpha. The multipass
        # templates multiply that channel by the separate cutout texture.
        if name == 'tex_alpha_test':
            d.opacity = base_alpha
        else:
            d.opacity = expr('MULTIPLY', i.get('bump_map.a', 1.), i.get('alpha_test_map.a', 1.))
        d.diagnostics.append(Diagnostic('alpha_test',
            'Halo 2 multipass coverage uses one destination alpha test at 0.5'))


def _change_colors(i, d, count):
    from .halo1 import _object_color
    from ...tags.function_driver import CHANGE_COLOR_PROPERTIES

    mask = i.get('change_color_map.rgb', BLACK)
    alpha = i.get('change_color_map.a', 0.) if count == 4 else 0.
    if count == 1:
        # The H2 one-color pass uses a *vector* mix factor. Literal tints
        # can be applied exactly, even when the mask is not grayscale.
        if not _object_color(i.get('Primary Color', WHITE)):
            color = i.constant('Primary Color', WHITE)
            tint = expr('SUBTRACT_COLOR', WHITE, mul(mask, expr('SUBTRACT_COLOR', WHITE, color)))
            d.base_color = mul(d.base_color, _linear(tint))
            return
        mask = expr('COMBINE', _mean_rgb(mask), 0., 0.)
        d.diagnostics.append(Diagnostic('h2_object_mask',
            'The runtime primary color uses the mean of the H2 RGB mask. Grayscale masks are unchanged'))
    elif count == 2:
        mask = expr('COMBINE', channel(mask), channel(mask, 1), 0.)
    base = d.base_color
    colors = [WHITE] * 4
    runtime = []
    for slot, key in enumerate(CHANGE_COLOR_PROPERTIES[:count]):
        color = i.get(key, WHITE)
        if _object_color(color):
            # The importer wraps an instance attribute with a neutral-white
            # fallback. Retain the object input without trying to bake it.
            colors[slot] = color.node.inputs[7].links[0].from_socket if color.node.type == 'MIX' else color
            runtime.append(slot)
        else:
            colors[slot] = i.constant(key, WHITE)
            if colors[slot] != WHITE:
                weight = alpha if slot == 3 else channel(mask, slot)
                d.base_color = mul(d.base_color, _linear(mix(WHITE, colors[slot], weight)))
    d.extensions['change_color'] = dict(mask=mask, alpha=alpha, count=count, base=base,
        mode='four_change_color' if count == 4 else 'two_change_color', colors=tuple(colors),
        runtime_slots=tuple(runtime), multiply_layers=True)


def _reflection(i, d, name):
    key = 'specular_cube_map.rgb' if name in PRT else 'environment_map.rgb'
    if not i.linked(key):
        return
    d.reflection = i.get(key)
    d.reflection_mask = d.specular_mask
    if name in OVERLAY:
        d.reflection_mask = 1.
    if name == 'tex_bump_env_fast_masked' and i.linked('environment_mask.rgb'):
        # The mask is exposed but unused in the preview. The H2 fast-masked
        # shader pass uses its RGB to tint and its alpha to scale brightness.
        rgb = _encoded(i.get('environment_mask.rgb'))
        d.extensions['halo2']['reflection_tint_map'] = rgb
        peak = expr('MAXIMUM', channel(rgb), expr('MAXIMUM', channel(rgb, 1), channel(rgb, 2)))
        d.reflection_mask = expr('MULTIPLY', peak, i.get('environment_mask.a', 1.))
    tint = i.constant(('env_tint_color', 'specular_tint', 'specular_tint0'), WHITE)
    brightness = i.constant('env_brightness', 1.)
    d.reflection_color = _linear_reflection_color(tint)
    d.glancing_reflection_color = _linear_reflection_color(i.constant(('env_glancing_tint_color', 'specular_tint1'), tint))
    d.reflection_intensity = max(0., brightness) ** 2.2
    d.glancing_reflection_intensity = max(0., i.constant('env_glancing_brightness', brightness)) ** 2.2
    d.extensions['reflection_gamma'] = 2.2
    d.diagnostics.append(Diagnostic('reflection_fresnel',
        'H2 midrange reflection tint and scene-lit reflections use destination Fresnel equivalents'))


def _three_channels(i, rgb):
    """H2 tints and sums the encoded channels before one final gamma decode."""
    combined = None
    layers = []
    for index, key in enumerate('abc'):
        tint = i.constant(f'channel_{key}_color', WHITE)
        gain = i.constant(f'channel_{key}_brightness', 1.)
        color = tuple(c * gain for c in tint[:3]) + (1.,)
        layer = mul(channel(rgb, index), color)
        layers.append((expr('POWER', channel(rgb, index), 2.2), _linear_reflection_color(color)))
        combined = layer if combined is None else expr('ADD_COLOR', combined, layer)
    return combined if combined is not None else BLACK, tuple(layers)


def _illumination(i, name, d):
    if i.port('self_illum_map.rgb') is None:
        return
    illumination = i.get('self_illum_map.rgb', BLACK)
    if i.port('channel_a_color') is not None:
        rgb, layers = _three_channels(i, _encoded(illumination))
        if i.port('occlusion_map.rgb') is not None:
            occlusion = i.get('occlusion_map.rgb', BLACK)
            for index, key in enumerate('abc'):
                rgb = mul(rgb, mix(WHITE, i.get(f'occlusion_{key}_color', WHITE), channel(occlusion, index)))
        else:
            d.extensions['emission_layers'] = tuple(layer for layer in layers if any(layer[1][:3]))
            d.extensions['halo2']['three_channel'] = illumination, tuple(tint for _, tint in layers)
        d.emission = _linear(rgb)
        return

    tint = i.constant('self_illum_color', WHITE)
    if i.port('self_illum_detail.rgb') is not None:
        # Unlike unlit illum_detail, this pass adds a scaled detail image
        # weighted by the sum of the three already tinted glow components.
        detail = _encoded(i.get('self_illum_detail.rgb', BLACK))
        glow = mul(_encoded(illumination), tint)
        strength = _clamp(expr('ADD', channel(glow), expr('ADD', channel(glow, 1), channel(glow, 2))))
        extra = mul(detail, expr('MULTIPLY', strength, i.get('detail_map_value_scale', 1.)))
        d.emission = _linear(expr('ADD_COLOR', glow, extra))
        if name.endswith('_honor_guard'):
            burn = mul(mul(_encoded(illumination), detail), i.get('burn_scale', 0.))
            d.base_color = mul(expr('CLAMP_COLOR', d.base_color), _linear(expr('SUBTRACT_COLOR', WHITE, burn)))
            d.extensions['halo2'].pop('layer_maps', None)
            d.extensions['halo2'].pop('albedo_layers', None)
        return
    if (d.family == 'glass' or name in ADDITIVE) and (illumination == BLACK or not any(tint[:3])):
        return
    if name == 'foundry_h2.illum_detail':
        # Compatibility group generated without the legacy RGB boundary.
        gain = 2. * i.constant('self_illum_brightness', 1.)
        d.emission = mul(mul(illumination, i.get('detail_map.rgb', WHITE)), mul(tint, gain))
        return
    brightness = i.constant('brightness', 1.)
    color = i.constant('tint_color', WHITE)
    tint = _linear_reflection_color(tuple(c * f * brightness for c, f in zip(tint[:3], color[:3])))
    detail = i.get('detail_map.rgb', NEUTRAL_DETAIL) if name.endswith('illum_detail') else None
    d.extensions['halo2']['emission_maps'] = illumination, tint, detail
    if detail is not None:
        illumination = _detailed(illumination, detail)
    d.extensions['emission_rgb'] = illumination, tint
    d.emission = mul(illumination, tint)


def _glass(i, name, d):
    d.family, d.blend_mode = 'glass', 'alpha_blend'
    if name in ADDITIVE:
        d.family, d.blend_mode = 'surface', 'additive'
    brightness = min(1., max(0., i.constant('brightness', 1.)))
    tint = i.constant('tint_color', WHITE)
    if name == 'two_alpha_env_multichannel':
        # R controls glass color, G controls detail influence, B supplies
        # coverage and A masks the cubemap. Detail blue also gates coverage.
        mask = i.get('multichannel_map.rgb', BLACK)
        red, green, blue = (channel(mask, c) for c in range(3))
        detail = mix((.5, .5, .5, 1.), _encoded(i.get('detail_map.rgb', NEUTRAL_DETAIL)), green)
        factor = expr('MULTIPLY', blue, i.constant('transparency', 1.) * brightness)
        d.opacity = _clamp(expr('MULTIPLY', factor, channel(detail, 2)))
        detail_alpha = _clamp(expr('ADD', expr('SUBTRACT', 1., green), i.get('detail_map.a', 1.)))
        d.specular_mask = expr('MULTIPLY', i.get('multichannel_map.a', 0.), detail_alpha)
        color = expr('CLAMP_COLOR', mul(mul(red, i.get('transparent_color', WHITE)), 2.))
        glass = expr('CLAMP_COLOR', mul(mul(color, detail), 2.))
        # Divide out coverage after the encoded premultiplied pass is
        # decoded, leaving coverage ** (2.2 - 1) in the unassociated color.
        d.base_color = mul(_linear(mul(mul(glass, tint), brightness)), expr('POWER', d.opacity, 1.2))
        d.reflection_intensity = (2. * brightness) ** 2.2
    else:
        base_tint = i.constant('alpha_blend_color', WHITE)
        color = tuple(a * b for a, b in zip(base_tint[:3], tint[:3]))
        d.base_color = mul(i.get('alpha_blend_map.rgb', WHITE), _linear_reflection_color(color))
        d.opacity = _clamp(expr('MULTIPLY', i.get('alpha_blend_map.a', 1.),
                                i.constant('alpha_blend_opacity', 1.) * brightness))
        raw = i.get('specular_map.rgb', WHITE)
        if name == 'one_alpha_env_illum_specular_mask':
            raw = expr('MULTIPLY', i.get('alpha_blend_map.a', 1.), i.constant('alpha_blend_opacity', 1.))
        elif 'specular_map' not in json.loads(i.source.node_tree.get('h2_data_maps', '[]')):
            raw = _encoded(raw)
        d.extensions['specular_mask_rgb'] = raw
        d.specular_mask = _mean_rgb(raw)
        if name == 'two_alpha_env_detail':
            d.base_color = _detailed(d.base_color, i.get('detail_map.rgb', NEUTRAL_DETAIL))
        d.reflection_intensity = brightness ** 2.2
    if i.linked('environment_map.rgb'):
        d.reflection = i.get('environment_map.rgb')
        d.reflection_mask = d.specular_mask
        env = i.constant('environment_color', WHITE)
        d.reflection_color = _linear_reflection_color(tuple(a * b for a, b in zip(env[:3], tint[:3])))
        d.extensions['reflection_gamma'] = 2.2
    d.diagnostics.append(Diagnostic('h2_glass',
        'Glass approximates H2 pass blending with face-on tint and opacity. Scalar masks average RGB highlights'))


def water(i, d):
    d.blend_mode = 'alpha_blend'
    if i.port('base_map.rgb') is not None:
        d.base_color = i.get('base_map.rgb', WHITE)
        d.opacity = i.get('base_map.a', 1.)
        return
    d.normal = i.get('bump_map', NORMAL)
    d.base_color = (.05, .12, .15, 1.)
    d.opacity = .5
    if i.linked('reflection_map.rgb'):
        reflection = i.get('reflection_map.rgb')
        if reflection.node.type == 'TEX_ENVIRONMENT':
            d.reflection = reflection
        else:
            d.extensions['water_reflection'] = reflection
    if i.linked('refraction_map.rgb'):
        d.base_color = i.get('refraction_map.rgb')
    if i.linked('fresnel_map.a'):
        d.extensions['water_fresnel'] = i.get('fresnel_map.a')
    d.diagnostics.append(Diagnostic('h2_water',
        'Water uses average Fresnel coverage and static maps in place of view-dependent reflection and refraction'))


def resolve_bitmap_controls(d, builder):
    """Reduce only inputs for which the destination has a single constant."""
    tint_map = d.extensions.get('halo2', {}).get('reflection_tint_map')
    if tint_map is not None:
        mean = builder.baker.evaluate(builder.signal(tint_map), resample=True)[0].mean(axis=0)
        peak = max(float(mean.max()), 1e-8)
        tint = tuple((float(c) / peak) ** 2.2 for c in mean)
        for key in ('reflection_color', 'glancing_reflection_color'):
            color = getattr(d, key)
            setattr(d, key, tuple(a * b for a, b in zip(color, tint)) + (1.,))
        d.diagnostics.append(Diagnostic('h2_reflection_mask',
            'The H2 environment mask supplies spatial brightness and an average reflection tint'))
    fresnel = d.extensions.get('water_fresnel')
    if fresnel is not None:
        d.opacity = float(builder.baker.evaluate(builder.signal(fresnel))[0].mean())
    if 'water_reflection' in d.extensions:
        d.base_color = mix(d.base_color, d.extensions['water_reflection'], d.opacity)


def read(material, source, *, source_game='halo2', static_values=None):
    group = source.node_tree
    path, name = identity(group)
    if name not in SURFACE_TEMPLATES and name not in CHANGE_COLOR_TEMPLATES and name not in GLASS | ADDITIVE | UNLIT:
        raise UnsupportedMaterial(f'Halo 2 template {path!r} has no reviewed conversion yet')
    category = 'transparent' if name in GLASS | ADDITIVE or name.startswith(('one_add_', 'sky_')) else 'opaque'
    if '/' in path and not path.startswith(f'shaders/shader_templates/{category}/'):
        raise UnsupportedMaterial(f'Halo 2 template path {path!r} is not a reviewed {category} template')
    i = _H2Inputs(source, static_values)
    if i.constant('Active Camo amount', 0.) != 0:
        raise UnsupportedMaterial('Active camouflage requires an explicit static-surface fallback')
    metadata = dict(parameters=json.loads(group.get('h2_parameter_metadata', '{}')),
                    source_surface_mode=group.get('h2_surface_mode', 'opaque'))
    d = MaterialDescription('halo2', path, two_sided=bool(group.get('h2_two_sided', not material.use_backface_culling)),
                            extensions={'halo2': metadata})
    lighting_note(d)
    d.diagnostics.append(Diagnostic('template_semantics',
        'Conversion uses the template inputs. Custom edits inside the H2 group are omitted'))
    if name == 'Basic H2 shader':
        d.diagnostics.append(Diagnostic('fallback_template',
            'Basic H2 shader lacks template metadata. Only its exposed surface controls are converted'))
    if name in GLASS | ADDITIVE:
        _glass(i, name, d)
    elif name in UNLIT:
        d.family = 'unlit'
        d.specular_intensity = 0.
        if not name.endswith('_opaque'):
            d.blend_mode = 'additive'
            d.diagnostics.append(Diagnostic('illumination_pass',
                'H2 framebuffer composition is approximated as an additive surface'))
    else:
        _surface_maps(i, name, d)
        if count := CHANGE_COLOR_TEMPLATES.get(name):
            _change_colors(i, d, count)
        _reflection(i, d, name)
    _illumination(i, name, d)
    if 'bloom' in name:
        d.diagnostics.append(Diagnostic('h2_bloom', 'Bloom strength uses destination postprocessing'))
    return d


def _linear_reflection_color(tint):
    return tuple(max(0., c) ** 2.2 for c in tint[:3]) + (1.,)


def set_lightmap_emission(node, emission):
    """H2 shader builds read template inputs, some of which default to white light."""
    if not recognizes(node):
        return
    for prefix in ('emissive_', 'lightmap_emissive_'):
        power = node.inputs.get(prefix + 'power')
        if power is not None:
            power.default_value = emission.material_lighting_emissive_power if emission else 0.
        color = node.inputs.get(prefix + 'color')
        if color is not None and emission is not None:
            color.default_value = tuple(c ** (1 / 2.2) for c in emission.material_lighting_emissive_color) + (1.,)


def _change_template(d, count):
    # Keep the original slots so that the exported mask addresses the same
    # object properties in Halo 2.
    if d.emission is not None:
        return ('tex_bump_env_illum_two_change_color' if count <= 2
                else 'tex_bump_env_illum_four_change_color_no_lod')
    if d.reflection is not None:
        return 'tex_bump_env_two_change_color' if count <= 2 else 'tex_bump_env_four_change_color'
    if count == 1:
        return 'tex_bump_one_change_color'
    return 'tex_bump_two_change_color' if count == 2 else 'tex_bump_four_change_color'


def plan(description, project=None, *, target_game='halo2'):
    from dataclasses import replace
    from .model import ConversionPlan
    from .common import check_tag
    from .halo1 import classic_surface
    notes = list(description.diagnostics)
    d = classic_surface(description, notes)
    linear_source = d.source_game in LINEAR_SOURCES
    if (d.source_game in MATERIAL_GAMES and d.family == 'unlit' and
            (d.reflection is not None or (d.alpha_test and d.blend_mode == 'opaque'))):
        # The unlit templates have no cube or cutout input. Keep emission
        # independent of both terms by disabling diffuse and specular lighting.
        d = replace(d, family='surface', base_color=BLACK, specular_mask=0., specular_intensity=0.)
    if linear_source and d.family == 'unlit' and d.blend_mode in {'opaque', 'additive', 'alpha_blend'}:
        template = {'opaque': 'illum_opaque', 'additive': 'illum', 'alpha_blend': 'one_alpha_env'}[d.blend_mode]
    elif d.family == 'unlit':
        template = 'illum_detail'
        if d.blend_mode != 'additive':
            notes.append(Diagnostic('h2_unlit_blending', 'Halo 2 illum_detail uses additive framebuffer composition'))
    elif linear_source and d.blend_mode == 'additive':
        template = 'one_add_env_illum'
        notes.append(Diagnostic('h2_additive', 'Halo 2 uses an additive pass without tangent-space lighting'))
    elif d.blend_mode != 'opaque':
        if d.blend_mode != 'alpha_blend':
            raise UnsupportedMaterial(f'Halo 2 has no reviewed lit {d.blend_mode} mapping')
        template = 'one_alpha_env_illum' if d.emission is not None else 'one_alpha_env'
        notes.append(Diagnostic('h2_transparency', 'Halo 2 transparency approximates normal, specular and Fresnel response with one_alpha_env'))
        if (linear_source or d.source_game == 'halo1') and d.alpha_test:
            notes.append(Diagnostic('h2_transparent_alpha', 'Halo 2 uses the blended opacity without a separate cutout pass'))
    else:
        template = 'tex_bump'
        if d.reflection is not None:
            template += '_env'
        if d.emission is not None:
            template += '_illum'
        if d.alpha_test:
            template += '_alpha_test'
        if template == 'tex_bump_env_illum_alpha_test':
            if not linear_source and d.source_game != 'halo1':
                raise UnsupportedMaterial('Halo 2 has no reviewed combined reflection, illumination and cutout template; choose an explicit fallback')
            template = 'tex_bump_illum_alpha_test'
            notes.append(Diagnostic('h2_reflection', 'Halo 2 omits the cubemap to preserve cutout coverage, specular masking and self-illumination'))
        if (linear_source and template == 'tex_bump_env' and d.reflection_mask is not None
                and d.reflection_mask is not d.specular_mask):
            # The fast-masked pass preserves separate direct and cubemap masks.
            candidate = 'tex_bump_env_fast_masked'
            try:
                check_tag(project, f'shaders/shader_templates/opaque/{candidate}.shader_template')
            except UnsupportedMaterial:
                pass
            else:
                template = candidate
    change = d.extensions.get('change_color') if linear_source or d.source_game == 'halo1' else None
    if linear_source and change and not change.get('runtime_slots'):
        change = None  # The source reader baked all fixed colors.
    if change:
        if d.alpha_test or d.blend_mode != 'opaque' or d.family == 'unlit':
            notes.append(Diagnostic('h2_change_color', 'Halo 2 cutout and transparent templates omit object change colour'))
        else:
            candidate = _change_template(d, change['count'])
            try:
                check_tag(project, f'shaders/shader_templates/opaque/{candidate}.shader_template')
            except UnsupportedMaterial:
                notes.append(Diagnostic('h2_change_color', f'The destination kit lacks {candidate}. Object change colour is omitted'))
            else:
                template = candidate
    category = 'transparent' if template.startswith(('one_alpha', 'one_add')) else 'opaque'
    check_tag(project, f'shaders/shader_templates/{category}/{template}.shader_template')
    notes.append(Diagnostic('h2_specular', 'Halo 2 template lighting uses its own fixed specular response; source roughness is not independently editable'))
    if d.alpha_test and d.blend_mode != 'additive' and abs(d.alpha_threshold - .5) > 1e-5:
        notes.append(Diagnostic('alpha_threshold', 'Halo 2 uses template-defined alpha coverage instead of an adjustable cutout threshold'))
    return ConversionPlan('halo2', template, d, notes)


def _encoded_light_color(tint, intensity):
    """H2 multiplies tint, mask and intensity before its final gamma decode."""
    return tuple(max(0., c * intensity) ** (1. / 2.2) for c in tint[:3]) + (1.,)


def _linear_change_mask(change):
    # H2 re-import wires all instance colors. Clear fixed slots or those
    # regions would be tinted a second time by the destination object.
    active = change['runtime_slots']
    rgb = expr('COMBINE', *(channel(change['mask'], slot) if slot in active else 0. for slot in range(3)))
    return rgb, change['alpha'] if 3 in active else 0.


def _linear_emission(d, builder, cutout=None):
    rgb, tint = d.extensions.get('emission_rgb', (d.emission, WHITE))
    if cutout is not None:
        rgb = mul(rgb, cutout)
    # Overlapping channels and detail can exceed one. Move the excess into
    # the editable tint before the TIFF is quantized.
    rgb = builder.signal(rgb)
    peak = max(1., float(builder.baker.evaluate(rgb, resample=True)[0].max()))
    if peak > 1.:
        rgb = mul(rgb, 1. / peak)
    return rgb, _encoded_light_color(tint, peak)


def write(plan, builder):
    from .common import new_group, set_value, bind, bake_note, scalar
    from .model import expression as expr
    d = plan.description
    linear_source = d.source_game in LINEAR_SOURCES
    target = new_group(builder, 'halo2', plan.template)
    bake_note(plan)

    def value(name, signal):
        set_value(builder, target, name, signal)

    def bitmap(name, signal, alpha=1., *, color=False, usage='Material Map'):
        key = name if target.inputs.get(name) is not None else name + '.rgb'
        alpha_key = name + '.a' if target.inputs.get(name + '.a') is not None else None
        texture = bind(builder, target, key, signal, alpha, color=color, usage=usage, alpha_name=alpha_key)
        mapping = texture.inputs['Vector'].links[0].from_node
        transform = {'parameter': name}
        if linear_source and mapping.type == 'MAPPING':
            transform['blender_uv'] = True
        mapping['h2_static_transform'] = json.dumps(transform)
        return texture

    transparent = plan.template.startswith(('one_alpha', 'one_add'))
    additive = linear_source and d.blend_mode == 'additive'
    cutout = None
    if additive and d.alpha_test:
        # one_add_env_illum applies alpha only to the base. The independent
        # cubemap and illumination terms also need the source clip test.
        cutout = expr('SUBTRACT', 1., expr('LESS_THAN', d.opacity, d.alpha_threshold))
    detail = NEUTRAL_DETAIL
    detail_alpha = 1.
    if linear_source and d.family == 'unlit' and transparent:
        # A blended hologram needs independent coverage. An additive
        # illumination template would make zero-alpha texels visible.
        emission, tint = _linear_emission(d, builder)
        bitmap('alpha_blend_map', emission, d.opacity, color=True, usage='Diffuse Map')
        value('alpha_blend_color', tint)
        value('alpha_blend_opacity', 1.)
        value('environment_color', BLACK)
    elif d.family != 'unlit':
        base, mask = d.base_color, d.specular_mask
        reflection_mask = d.reflection_mask if d.reflection_mask is not None else mask
        if linear_source and not transparent:
            from .halo1 import classic_masks
            if plan.template not in BASE_ONLY:
                base, detail = d.extensions.get('albedo_layers', (base, detail))
            mask, detail_alpha = classic_masks(plan, builder, detail_alpha=(
                'detail_map.rgb' in target.inputs and plan.template not in BASE_MASK | BASE_ONLY))
            if plan.template == 'tex_bump_env_fast_masked':
                bitmap('environment_mask', WHITE, expr('POWER', reflection_mask, 1. / 2.2), color=True)
                plan.diagnostics.append(Diagnostic('h2_environment_mask',
                    'The fast-masked pass reads a separate reflection mask in game. Its preview uses the base mask'))
            elif ('environment_map.rgb' in target.inputs and d.reflection is not None and reflection_mask is not mask):
                mask = reflection_mask
                detail_alpha = 1.
                plan.diagnostics.append(Diagnostic('h2_shared_mask',
                    'Halo 2 shares one mask for highlights and reflection. The cubemap mask takes priority'))
            mask = expr('POWER', mask, 1. / 2.2)
        opacity = d.opacity
        if additive:
            # Additive source RGB is independent of albedo alpha, which
            # can be carrying the specular mask instead of coverage.
            opacity = cutout if cutout is not None else 1.
            if cutout is not None:
                reflection_mask = expr('MULTIPLY', reflection_mask, cutout)
        bitmap('alpha_blend_map' if transparent else 'base_map', base,
               opacity if transparent else mask, color=True, usage='Diffuse Map')
        if transparent:
            value('alpha_blend_color', WHITE)
            value('alpha_blend_opacity', 1.)
            if d.source_game == 'halo1':
                # one_alpha_env samples colour and re-encodes it before
                # multiplying the cube. CE supplies an already encoded mask.
                bitmap('specular_map', expr('POWER', d.specular_mask, 2.2), color=True, usage='Specular Map')
            elif linear_source:
                # one_alpha_env re-encodes a color sample. one_add_env_illum
                # reads a raw mask before the pass's final gamma decode.
                raw = 'specular_map' in json.loads(target.node_tree.get('h2_data_maps', '[]'))
                if raw:
                    reflection_mask = expr('POWER', reflection_mask, 1. / 2.2)
                bitmap('specular_map', reflection_mask, color=not raw, usage='Specular Map')
                if d.reflection is None:
                    value('environment_color', BLACK)
            else:
                bitmap('specular_map', d.specular_mask)
            # Brightness also scales blend opacity, including on diffuse-only materials.
            value('brightness', 1. if linear_source else d.specular_intensity)
        else:
            from .common import combined_normal
            normal = combined_normal(d, plan)
            if d.normal_convention == 'OPENGL':
                normal = expr('COMBINE', channel(normal, 0), expr('SUBTRACT', 1., channel(normal, 1)), channel(normal, 2))
            bitmap('bump_map', normal, usage='ZBrush Bump Map (from Bump Map)')
            if linear_source:
                from .halo1 import classic_specular_tints
                intensity = d.specular_intensity
                lighting = d.extensions.get('specular_lighting')
                if lighting and intensity:
                    intensity *= sum(max(0., scalar(builder, v, plan, 'Specular contribution')) for v in lighting.values())
                face, edge = classic_specular_tints(plan, builder, intensity)
                value('specular_color', _encoded_light_color(face, intensity))
                value('specular_glancing_color', _encoded_light_color(edge, intensity))
            else:
                value('specular_color', tuple(c * d.specular_intensity for c in d.specular_color[:3]) + (1.,))
                value('specular_glancing_color', tuple(c * d.specular_intensity for c in d.glancing_specular_color[:3]) + (1.,))
        if d.alpha_test and not transparent:
            bitmap('alpha_test_map', WHITE, d.opacity)
            lightmap = 'lightmap_alpha_test_map' if 'lightmap_alpha_test_map.a' in target.inputs else 'lightmap_alphatest_map'
            bitmap(lightmap, WHITE, d.opacity)
        if (linear_source or d.source_game == 'halo1') and 'change_color_map.rgb' in target.inputs:
            change = d.extensions['change_color']
            # Single-colour H2 uses a grayscale mask. Multi-colour templates
            # independently sample R/G/B/A for primary through quaternary.
            mask, alpha = _linear_change_mask(change) if linear_source else (change['mask'], change['alpha'])
            if plan.template == 'tex_bump_one_change_color':
                mask = channel(mask)
            bitmap('change_color_map', mask, alpha, usage='Change Color Map')
            from .halo1 import OBJECT_CHANGE_COLORS
            for index, (key, tint) in enumerate(zip(OBJECT_CHANGE_COLORS, change['colors'])):
                if not linear_source or index in change['runtime_slots']:
                    value(key, tint)
            if linear_source:
                plan.diagnostics.append(Diagnostic('h2_change_color',
                    'H2 applies instance colors in encoded space. Soft mask edges and overlapping colors can differ'))
            if d.reflection is None and d.emission is not None:
                # Only environment templates combine illumination and change colour.
                value('env_brightness', 0.)
                value('env_glancing_brightness', 0.)
    if target.inputs.get('detail_map.rgb') is not None:
        bitmap('detail_map', detail, expr('POWER', detail_alpha, 1. / 2.2) if detail_alpha != 1. else 1.,
               color=True, usage='Detail Map')
    if d.reflection is not None and target.inputs.get('environment_map.rgb') is not None:
        reflection = builder.cubemap(d.reflection)
        if reflection is not None:
            value('environment_map.rgb', reflection.outputs['Color'])
        gain = d.reflection_intensity
        if linear_source:
            coefficient = d.extensions.get('cubemap_specular_coefficient', 1.)
            face, edge = d.extensions.get('reflection_fresnel_endpoints', (1., 1.))
            glancing = d.glancing_reflection_intensity if d.glancing_reflection_intensity is not None else gain
            value('env_glancing_brightness', max(0., glancing * coefficient * edge) ** (1. / 2.2))
            value('env_glancing_tint_color', _encoded_light_color(d.glancing_reflection_color or d.reflection_color, 1.))
            gain *= coefficient * face
        tint = _encoded_light_color(d.reflection_color, gain if linear_source and transparent else 1.)
        value('environment_color' if transparent else 'env_tint_color', tint)
        value('env_brightness', max(0., gain) ** (1/2.2))
    if d.emission is not None and 'self_illum_map.rgb' in target.inputs:
        emission, tint = _linear_emission(d, builder, cutout) if linear_source else (d.emission, WHITE)
        bitmap('self_illum_map', emission, color=True, usage='Self-Illum Map')
        value('self_illum_color', tint)
    elif linear_source and transparent:
        value('self_illum_color', BLACK)
    return target
