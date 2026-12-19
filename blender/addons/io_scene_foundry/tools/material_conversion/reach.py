"""Read Reach's render-method samplers before adapting to another game.

The HREK templated shaders share albedo and illumination operations with H3,
but shared/blend and templated/materials/cook_torrance_core use different maps.
"""
from . import halo3, halo3_odst
from .common import (BLACK, WHITE, NORMAL, NEUTRAL_DETAIL, Inputs, channel, lighting_note,
                     mix, mul, name, require_option)
from .halo3 import _lerp, _saturate
from .model import Diagnostic, MaterialDescription, UnsupportedMaterial, expression as expr


class ReachInputs(Inputs):
    def get(self, names, default=0.):
        # Albedo samplers are float4 reads, including when the editor only
        # wired RGB. Keep explicit alpha links and edited constants first.
        if isinstance(names, str) and names.endswith('.a'):
            key = names[:-2]
            if key in {'base_map', 'detail_map', 'detail_map2', 'detail_map3',
                       'detail_map_overlay', 'change_color_map'}:
                port = self.port(names)
                if port and not port.is_linked:
                    original = self.source.node_tree.interface.items_tree.get(names)
                    if original is not None and port.default_value == original.default_value:
                        rgb = super().get(key + '.rgb', None)
                        if getattr(rgb, 'node', None) and rgb.node.type == 'TEX_IMAGE':
                            return rgb.node.outputs['Alpha']
                        # The library has zero-alpha detail placeholders.
                        # Missing detail must not erase opacity or highlights.
                        if key.startswith('detail_map'):
                            return 1.
        return super().get(names, default)


def static_inputs(source, builder, values):
    """Recover samples from the importer's view-dependent preview branches."""
    from ...tags.halo3_odst_io import source_texture
    halo3_odst.static_inputs(source, builder, values)
    i = Inputs(source)
    template = name(source)
    if template.endswith('.shader_water'):
        values.update({'wave_slope_array.rgb': NORMAL, 'wave_slope_array.a': 1.,
                       'time_warp': 0., 'time_warp_aux': 0.})
    elif template.endswith('.shader_screen') and i.get('base', '').startswith('normal_map_edge'):
        # screen.fx projects the sampled normal onto a camera ray. Use the
        # forward axis at the screen center when no camera is available.
        z = channel(i.get('normal_map.rgb', NORMAL), 2)
        u = expr('SUBTRACT', expr('MULTIPLY', 2., z), 1.)
        values['base_map.rgb'], values['base_map.a'] = halo3_odst._lookup(
            builder, i.get('palette.rgb', WHITE), u, values.get('palette_v', i.get('palette_v', 0.)))
        builder.diagnostics.append(Diagnostic('reach_screen_palette',
            'Screen edges use the palette at a fixed view direction without the live stencil buffer'))
    elif template.endswith('.shader_decal') and i.get('albedo', '').startswith('palettized'):
        values['palette.rgb'], values['palette.a'] = halo3_odst._lookup(
            builder, i.get('palette.rgb', WHITE), channel(i.get('base_map.rgb', WHITE)), i.get('palette_v', 0.))
    elif template.endswith('.shader_fur'):
        hairs = source_texture(source, i.port('fur_hairs_map.rgb'))
        if hairs:
            values['fur_hairs_map.rgb'] = hairs.outputs['Color']
            values['fur_hairs_map.a'] = hairs.outputs['Alpha']
    if i.constant('wetness', 'default') not in {'default', 'proof', 'off', 'simple'}:
        values['wetness'] = 'simple' if template.endswith(('.shader_glass', '.shader_foliage')) else 'default'
        builder.diagnostics.append(Diagnostic('reach_wetness', 'Static maps use dry colors without rain or ripples'))
    if i.constant('bump_mapping', '').endswith('_wrinkle'):
        values['bump_mapping'] = i.constant('bump_mapping').removesuffix('_wrinkle')
        builder.diagnostics.append(Diagnostic('reach_wrinkles', 'Base and detail normals use the unposed face'))


def cook_texture(i):
    """Only material alpha drives the two independent Reach interpolations."""
    roughness = i.get('point_light_roughness', .5)
    if not i.constant('use_material_texture', False):
        return 1., roughness
    a = i.bitmap_alpha('material_texture')
    return (_lerp(i.get('material_texture_black_specular_multiplier', 1.), 1., a),
            _lerp(i.get('material_texture_black_roughness', 1.), roughness, a))


def _opacity(i, d, alpha):
    test = i.constant('alpha_test', 'none')
    d.alpha_test = test not in {'none', 'off', ''}
    mode = i.constant('alpha_blend_source', 'from_albedo_alpha_without_fresnel')
    opacity = alpha
    if d.blend_mode != 'opaque' and mode != 'from_albedo_alpha_without_fresnel':
        if mode == 'from_opacity_map_rgb':
            color = i.get('opacity_texture.rgb', WHITE)
            opacity = 0.
            for j, weight in enumerate((.2126, .7152, .0722)):
                opacity = expr('ADD', opacity, expr('MULTIPLY', channel(color, j), weight))
        elif mode in {'from_opacity_map_alpha', 'from_opacity_map_alpha_and_albedo_alpha'}:
            opacity = i.bitmap_alpha('opacity_texture')
            if mode.endswith('_and_albedo_alpha'):
                opacity = _lerp(opacity, 1., alpha)
        elif mode != 'from_albedo_alpha':
            raise UnsupportedMaterial(f'Unknown Reach opacity source {mode}')
        # shared/blend uses 1 - (1 - opacity) * (1 - Fresnel).
        # Retain the face-on term. The grazing term requires the camera.
        bias = i.constant('opacity_fresnel_curve_bias', 0.)
        coefficient = i.constant('opacity_fresnel_coefficient', 0.)
        if i.constant('opacity_fresnel_curve_steepness', 1.) == 0.:
            bias += coefficient
        if bias:
            opacity = _lerp(opacity, 1., min(1., max(0., bias)))
        if coefficient:
            d.diagnostics.append(Diagnostic('reach_fresnel', 'Opacity uses the face-on Fresnel value'))
    if d.alpha_test:
        coverage = alpha if test == 'from_albedo_alpha' else i.bitmap_alpha('alpha_test_map')
        if test == 'multiply_map':
            coverage = expr('MULTIPLY', coverage, i.bitmap_alpha('multiply_map'))
        if d.blend_mode in {'alpha_blend', 'pre_multiplied_alpha'}:
            # H3 and ODST can keep both samplers. Single-alpha destinations
            # must clip the coverage before applying the continuous opacity.
            d.extensions['reach_cutout'] = coverage
            d.extensions['reach_blend'] = opacity
            opacity = expr('MULTIPLY', opacity, expr('SUBTRACT', 1., expr('LESS_THAN', coverage, .5)))
        else:
            opacity = coverage
    d.opacity = opacity


def _normals(i, d):
    mode = require_option(i, 'bump_mapping', {'off', 'standard', 'detail', 'detail_blend', 'three_detail_blend'})
    if mode in {'', 'off'}:
        return
    d.normal = i.get(halo3._alias(i, 'bump_map', 'bump_map.rgb'), NORMAL)
    if mode == 'standard':
        return
    detail = i.get('bump_detail_map', NORMAL)
    if mode.endswith('_blend'):
        # extended_bump_mapping uses the raw base alpha, before the
        # albedo pass replaces it with the interpolated detail alpha.
        factor = expr('MULTIPLY', i.get('base_map.a', 1.), i.get('blend_alpha', 1.))
        if mode == 'three_detail_blend':
            factor = expr('MULTIPLY', 2., factor)
        detail = mix(detail, i.get('bump_detail_map2', NORMAL), _saturate(factor))
        if mode == 'three_detail_blend':
            detail = mix(detail, i.get('bump_detail_map3', NORMAL), _saturate(expr('SUBTRACT', factor, 1.)))
    d.extensions['detail_normal'] = detail


def _material(i, d, base, alpha, albedo):
    from .modern import _lighting
    _lighting(i, d)
    mask = require_option(i, 'specular_mask', {'no_specular_mask', 'specular_mask_from_diffuse',
                          'specular_mask_from_texture', 'specular_mask_mult_diffuse'})
    if mask == 'specular_mask_from_diffuse':
        d.specular_mask = alpha
    elif mask in {'specular_mask_from_texture', 'specular_mask_mult_diffuse'}:
        sample = i.bitmap_alpha('specular_mask_texture')
        if mask == 'specular_mask_mult_diffuse':
            # The importer can wire the tag sampler or the preview alias.
            # A dormant white preview socket must not hide the authored map.
            mult = i.get('specular_mask_mult_texture.a', 1.)
            if i.linked('specular_mask_mult_texture.a') or (mult != 1. and not i.linked('specular_mask_texture.a')):
                sample = mult
            sample = expr('MULTIPLY', alpha, sample)
        d.specular_mask = sample

    model = i.constant('material_model', 'diffuse_only')
    d.extensions['reach_material_model'] = model
    d.extensions['reach_environment_mapping'] = i.constant('environment_mapping', 'none')
    if model in {'cook_torrance', 'organism', 'two_lobe_phong'}:
        multiplier, roughness = cook_texture(i) if model != 'two_lobe_phong' else (1., i.get('point_light_roughness', .5))
        if multiplier != 1.:
            # Keep values above white in the coefficient so the normalized
            # destination mask retains the gradient across both endpoints.
            peak = max(1., i.constant('material_texture_black_specular_multiplier', 1.))
            if peak > 1.:
                multiplier = expr('DIVIDE', multiplier, peak)
                d.specular_intensity *= peak
            d.specular_mask = expr('MULTIPLY', d.specular_mask, multiplier)
        d.extensions['reach_roughness'] = roughness
        d.extensions['reach_wide_roughness'] = i.get('wide_specular_roughness', roughness)
        d.extensions['reach_metal'] = i.get('0_plastic_1_metal', 0.)
        if model == 'two_lobe_phong':
            # Phong consumes power directly. Retain Foundry's conversion
            # from its editable point roughness to a single Phong lobe.
            squared = expr('MAXIMUM', 1e-12, expr('MULTIPLY', roughness, roughness))
            d.specular_power = expr('MAXIMUM', expr('SUBTRACT', expr('DIVIDE', 2., squared), 2.), 1e-6)
        else:
            # HREK Cook calls power_roughness_conversion with this exponent.
            d.specular_power = expr('MULTIPLY', .27291, expr('POWER', expr('MAXIMUM', .01, roughness), -1.3973))
        if model == 'organism':
            d.diagnostics.append(Diagnostic('reach_organism', 'Cook highlights are retained without subsurface and rim lighting'))
    elif model in {'none', 'diffuse_only', 'foliage', 'flat', 'translucent'}:
        d.specular_intensity = 0.
    elif model == 'specular':
        d.specular_intensity = i.constant('specular_intensity', 1.)
        d.specular_power = i.get('specular_power', 32.)
    elif model in {'hair', 'custom_specular'}:
        halo3._material(i, d, base)
        return
    if albedo == 'four_change_color_applying_to_specular':
        change = d.extensions['change_color']
        normal, edge = (2, 3) if model == 'two_lobe_phong' else (3, 2)
        for index, attr in ((normal, 'specular_color'), (edge, 'glancing_specular_color')):
            if index not in change['runtime_slots']:
                setattr(d, attr, change['colors'][index])
        if set(change['runtime_slots']).intersection({2, 3}):
            d.diagnostics.append(Diagnostic('reach_specular_tint', 'Runtime change colors on highlights use the material tints'))
    d.extensions['cubemap_specular_coefficient'] = d.specular_intensity
    if model == 'none':
        # material_model_none clears diffuse lighting. The original albedo
        # is still required for glow, opacity and specular mask evaluation.
        d.base_color = BLACK
        d.extensions.pop('albedo_layers', None)
        d.extensions.pop('change_color', None)
        return
    diffuse = i.get(('diffuse_contribution', 'diffuse_coefficient'), 1.)
    d.extensions['reach_albedo'] = base, d.extensions.get('albedo_layers')
    d.extensions['reach_diffuse'] = diffuse
    if 'change_color' in d.extensions:
        d.extensions['reach_uncolored'] = d.extensions['change_color']['base']
    halo3.apply_diffuse(d, base, diffuse)


def read(source):
    i = ReachInputs(source, category='material_model')
    family = name(source).split('.', 1)[-1]
    d = MaterialDescription('reach', name(source), two_sided=bool(i.constant('material is two-sided', False)))
    if family == 'shader_black':
        d.base_color, d.specular_intensity = BLACK, 0.
        return d
    if family not in {'shader', 'shader_custom', 'shader_glass', 'shader_foliage', 'shader_halogram',
                       'shader_cortana', 'shader_skin', 'shader_mux', 'shader_mux_material'}:
        raise UnsupportedMaterial(f'{family} needs a specialised conversion')
    require_option(i, 'parallax', {'off', 'none', 'default'})
    wetness = require_option(i, 'wetness', {'off', 'none', 'default', 'proof', 'simple'})
    if wetness == 'simple':
        d.diagnostics.append(Diagnostic('reach_wetness', 'Static maps use dry colors without rain'))
    albedo = i.constant('albedo', 'default')
    if albedo in {'simple', 'base', 'base_only'}:
        base, alpha = i.get('base_map.rgb', WHITE), i.get('base_map.a', 1.)
        if albedo == 'simple':
            base = mul(base, i.get('albedo_color', WHITE))
            alpha = expr('MULTIPLY', alpha, i.get('albedo_color_alpha', 1.))
    else:
        mode = {'map': 'default', 'base_and_detail': 'default',
                'four_change_color_applying_to_specular': 'four_change_color'}.get(albedo, albedo)
        base, alpha = halo3._albedo(i, d, mode)
    d.blend_mode = i.constant('blend_mode', 'alpha_blend' if family == 'shader_glass' else 'opaque')
    _opacity(i, d, alpha)
    _normals(i, d)
    _material(i, d, base, alpha, albedo)
    halo3._illumination(i, d, base)
    halo3.set_family(i, d, family, base)
    if family == 'shader_glass':
        d.family = 'glass'
    elif family.startswith('shader_mux'):
        d.normal = i.get('bump_map.rgb', NORMAL)
        if i.constant('bump', '') == 'base_and_detail':
            d.extensions['detail_normal'] = i.get('bump_detail_map.rgb', NORMAL)
        d.diagnostics.append(Diagnostic('reach_mux', 'Mux uses the base atlas and detail without per-pixel material selection'))
    lighting_note(d)
    return d


def terrain(i, d):
    """Flatten Reach terrain_new at camera distance zero, including all active normals."""
    layers = halo3.terrain_layers(i, reach=True)
    distance = i.constant('blending', '') == 'distance_blend_base'
    amount = min(1., max(0., i.constant('blend_amount_at_camera', 0.))) if distance else 0.
    color = BLACK
    normal = detail = NORMAL
    diffuse = specular = alpha = 0.
    for j, mode, weight in layers:
        base = i.get(f'base_map_m_{j}.rgb', WHITE)
        coverage = i.get(f'base_map_m_{j}.a', 1.)
        if amount:
            fade = min(amount, i.constant(f'blend_max_{j}', 1.))
            base = mix(base, i.get(f'blend_target_{j}', WHITE), fade)
            coverage = _lerp(coverage, i.get(f'blend_target_{j}_alpha', 1.), fade)
        visible = expr('MULTIPLY', weight, expr('LESS_THAN', .04, weight))
        layer = mul(base, i.get(f'detail_map_m_{j}.rgb', NEUTRAL_DETAIL))
        color = expr('ADD_COLOR', color, mul(layer, visible))
        mask = expr('MULTIPLY', coverage, i.get(f'detail_map_m_{j}.a', 1.))
        alpha = expr('ADD', alpha, expr('MULTIPLY', mask, visible))
        offset = expr('SUBTRACT_COLOR', i.get(f'bump_map_m_{j}', NORMAL), NORMAL)
        normal = expr('ADD_COLOR', normal, mul(offset, visible))
        if len(layers) < 4:
            offset = expr('SUBTRACT_COLOR', i.get(f'detail_bump_m_{j}', NORMAL), NORMAL)
            detail = expr('ADD_COLOR', detail, mul(offset, visible))
        gain = 1.
        if 'plus_specular' in mode:
            gain = i.get(f'diffuse_coefficient_m_{j}', 1.)
            specular = expr('ADD', specular, expr('MULTIPLY', weight, i.get(f'specular_coefficient_m_{j}', 1.)))
        diffuse = expr('ADD', diffuse, expr('MULTIPLY', weight, gain))
    scale = expr('MULTIPLY', halo3.DETAIL_GAIN, i.get('global_albedo_tint', 1.))
    d.base_color = mul(color, expr('MULTIPLY', scale, diffuse))
    d.normal = normal
    if len(layers) < 4 and any(i.linked(f'detail_bump_m_{j}') for j, _, _ in layers):
        d.extensions['detail_normal'] = detail
    d.specular_mask = expr('MULTIPLY', alpha, specular)
    if i.constant('environment_map', 'none') == 'per_pixel' and i.linked('environment_map.rgb'):
        d.reflection = i.get('environment_map.rgb')
        d.reflection_color = i.constant('env_tint_color', WHITE)
    d.diagnostics.append(Diagnostic('family_fallback',
        'Terrain uses blended colors, masks and normals at the camera without distance transitions or per-layer lighting'))


def fur(source):
    i = Inputs(source)
    d = MaterialDescription('reach', name(source), specular_intensity=0.)
    if name(source).endswith('.shader_fur_stencil'):
        d.alpha_test = i.constant('alpha_test', 'on') == 'on'
        if d.alpha_test:
            d.opacity = i.bitmap_alpha('alpha_test_map')
        d.diagnostics.append(Diagnostic('reach_stencil', 'Fur stencil uses an alpha-tested white surface'))
        return d
    if not name(source).endswith('.shader_fur'):
        raise UnsupportedMaterial('This Reach effect has no static mapping')
    layers = max(1, int(i.constant('layers_of_4', 1.))) * 4
    decay = i.constant('depth_darken', 1.)
    weight = 1. if decay == 1. else (1. - decay ** layers) / ((1. - decay) * layers)
    hair = mul(mul(i.get('fur_hairs_map.rgb', WHITE), weight), i.get('fur_tint_color', WHITE))
    tint = mul(i.get('fur_tint_map.rgb', WHITE), i.get('fur_intensity', 1.))
    d.base_color = mul(expr('ADD_COLOR', i.get('fur_deep_color', BLACK), hair), tint)
    d.blend_mode = i.constant('blend_mode', 'opaque')
    d.opacity = _saturate(expr('MULTIPLY', weight * i.constant('fur_alpha_scale', 1.), i.bitmap_alpha('fur_hairs_map')))
    d.diagnostics.append(Diagnostic('reach_fur', 'Fur uses face-on depth attenuation without view-dependent shear'))
    return d
