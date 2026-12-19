"""Native Reach to Halo 3 / ODST sampler and lighting conversions."""
from math import pi

from .common import Inputs, NEUTRAL_DETAIL, PREFIXES, WHITE, bind, name, new_group, set_value, signal
from .model import Diagnostic, expression as expr


def _options(i, game, suffix):
    # Do not try to load missing groups, even as a temporary destination.
    if suffix not in {'shader', 'shader_custom', 'shader_decal', 'shader_foliage', 'shader_halogram',
                      'shader_terrain', 'shader_skin', 'shader_water', 'shader_screen'}:
        return None
    if suffix == 'shader_screen' and game == 'halo3':
        return None
    if suffix == 'shader_water':
        return {('bankalpha', 'from_shape_texture_alpha'): 'paint'}
    if suffix == 'shader_terrain' and i.get('blending') == 'distance_blend_base':
        return {('blending', 'distance_blend_base'): 'morph'}
    if suffix == 'shader_decal':
        if (i.get('albedo') == 'emblem_change_color' or i.get('parallax') != 'off'
                or i.get('interier') != 'off'):
            return None
    if suffix == 'shader_halogram' and game == 'halo3' and i.get('warp') != 'none':
        return None
    if suffix == 'shader_foliage':
        return {('albedo', 'simple'): 'default',
                ('alpha_test', 'from_albedo_alpha'): 'simple',
                ('alpha_test', 'from_texture'): 'simple',
                ('material_model', i.get('material_model')): 'default'}
    if suffix not in {'shader', 'shader_custom'}:
        return {}
    # The destination takes opacity from albedo and has no multiplied mask
    # mode. Resolve such combinations with the semantic Reach reader.
    if (i.get('material_model') == 'organism'
            or i.get('alpha_blend_source', 'from_albedo_alpha_without_fresnel') != 'from_albedo_alpha_without_fresnel'
            or i.get('specular_mask') == 'specular_mask_mult_diffuse'
            or any(i.linked(key) for key in ('point_light_roughness', 'wide_specular_roughness',
                                             'wide_specular_contribution'))):
        return None
    return {('misc', 'default'): 'first_person_never',
            ('misc', 'rotating_bitmaps_super_slow'): 'first_person_never_w/rotating_bitmaps',
            ('albedo', 'simple'): 'default'}


def pbr(builder, target, specular, roughness, tint):
    # Both MCC Cook-Torrance PBR passes always read RG. Turning the switch
    # off preserves the diffuse coefficient instead of replacing it by 1-R.
    set_value(builder, target, 'material_model', 'cook_torrance_pbr_maps', required=True)
    set_value(builder, target, 'use_material_texture', False)
    # cook_torrance_fx replaces specular_coefficient with red. Move any
    # gain above the 8-bit texture range to the three light multipliers.
    specular = builder.signal(specular)
    gain = max(1., float(builder.baker.evaluate(specular, resample=True)[0].max()))
    if gain > 1.:
        specular = expr('DIVIDE', specular, gain)
        # The dynamic light multiplier still reads the scalar coefficient.
        # Compensate for the gain added to analytical_specular_contribution.
        coefficient = Inputs(target, category='material_model').constant('specular_coefficient', 1.)
        set_value(builder, target, 'specular_coefficient', coefficient / gain)
    packed = expr('COMBINE', specular, roughness, 0.)
    bind(builder, target, 'material_texture.rgb', packed, 1., alpha_name='material_texture.a')
    bind(builder, target, 'spec_tint_map.rgb', tint, 1., color=True,
         alpha_name='spec_tint_map.a' if 'spec_tint_map.a' in target.inputs else None)
    return gain


def phong_power(roughness):
    return max(1e-6, 2. / max(roughness * roughness, 1e-12) - 2.)


def _lighting(i, builder, target):
    model = i.get('material_model')
    if model not in {'two_lobe_phong', 'cook_torrance'}:
        return
    def set(key, value):
        set_value(builder, target, key, value)
    tint = i.get('normal_specular_color', WHITE)
    glancing = i.get('glancing_specular_color', WHITE)
    roughness = i.constant('point_light_roughness', .5)
    set('specular_coefficient', i.get('specular_coefficient', 1.))
    gain = 1.
    set('fresnel_curve_steepness', i.get('specular_color_exponent', 5.))
    if model == 'two_lobe_phong':
        set('normal_specular_tint', tint)
        set('glancing_specular_tint', glancing)
        set('albedo_specular_tint_blend', i.get('0_plastic_1_metal', 0.))
        set('normal_specular_power', phong_power(roughness))
        wide = i.constant('wide_specular_roughness', roughness)
        set('glancing_specular_power', phong_power(wide))
    else:
        set('specular_tint', tint)
        set('fresnel_color', glancing)
        set('albedo_blend', i.get('0_plastic_1_metal', 0.))
        set('roughness', roughness)
        if i.constant('use_material_texture', False):
            from .reach import cook_texture
            multiplier, roughness = cook_texture(i)
            specular = expr('MULTIPLY', multiplier, i.get('specular_coefficient', 1.))
            gain = pbr(builder, target, specular, roughness, tint)
            builder.diagnostics.append(Diagnostic('reach_cook_texture',
                'Reach material alpha drives Halo 3 PBR red (specular coefficient) and green (point roughness). '
                'Area and point lights share this roughness in the destination'))
    for src, dest, default, scale in (
            ('point_specular_contribution', 'analytical_specular_contribution', .5, gain),
            ('wide_specular_contribution', 'area_specular_contribution', 0., gain * pi),
            ('environment_map_specular_contribution', 'environment_map_specular_contribution', 0., gain)):
        set(dest, i.get(src, default) if scale == 1. else i.constant(src, default) * scale)


def _water(i, builder, target, allow_static):
    from ..material_bitmap_mapping import _uv_transform
    from ...tags.halo3_odst_io import source_texture
    from .halo3 import _static_sampler

    # Reach's slope preview is a closure over the original array. H3 needs
    # the actual bitmap as the sampler and owns its own wave reconstruction.
    slope = source_texture(i.source, i.port('wave_slope_array.rgb'))
    if slope:
        set_value(builder, target, 'wave_slope_array.rgb', slope.outputs['Color'])
        set_value(builder, target, 'wave_slope_array.a', slope.outputs['Alpha'])
    if i.get('waveshape') == 'default':
        # Halo 3 decodes a signed array as (sample - 0.5) * range.
        # The source arrays represent normalized signed components.
        for axis in 'xyz':
            set_value(builder, target, 'displacement_range_' + axis, 2.)
        for axis in 'xy':
            set_value(builder, target, 'slope_range_' + axis, 2. * i.constant('slope_scaler', 1.))
        wave = builder.tree.nodes.get('Water wave UV')
        if wave is not None and wave.type == 'UVMAP':
            from ...tags.halo3_water import setup_wave_sampler
            setup_wave_sampler(builder.tree, target, wave.outputs['UV'])
        builder.diagnostics.append(Diagnostic('reach_water_waves',
            'Wave arrays retain signed amplitude. Halo 3 also scales slopes by the square root of wave height'))
    if i.get('detail') == 'none':
        set_value(builder, target, 'detail_slope_steepness', 0.)

    # H3 water_shading_fx samples both paint textures directly at base_tex.
    # Bake the Reach transforms into that domain and put the bank mask in
    # watercolor.a, retaining the independent shape RGB used by waves/foam.
    shape_bank = i.get('bankalpha') == 'from_shape_texture_alpha'
    if allow_static:
        for key in ('watercolor_texture', 'global_shape_texture'):
            color = i.get(key + '.rgb', WHITE)
            if getattr(color, 'node', None) and color.node.type == 'TEX_IMAGE':
                _static_sampler(builder, color.node)
    for key in ('watercolor_texture', 'global_shape_texture'):
        color = i.get(key + '.rgb', WHITE)
        repack = shape_bank and key == 'watercolor_texture'
        original = color
        color = builder.signal(color)
        if not repack:
            if not getattr(color, 'node', None) or color.node.type != 'TEX_IMAGE':
                continue
            _, matrix = _uv_transform(color.node)
            if original == color and (matrix == ((1., 0., 0.), (0., 1., 0.), (0., 0., 1.))).all():
                continue
        alpha = builder.signal(i.bitmap_alpha('global_shape_texture' if repack else key))
        paint = builder.baker.bake(color, key, alpha, resample=True, uv_scale=(1., 1.),
                                   color=key == 'watercolor_texture',
                                   usage='Diffuse Map' if key == 'watercolor_texture' else 'Material Map')
        set_value(builder, target, key + '.rgb', paint.outputs['Color'])
        set_value(builder, target, key + '.a', paint.outputs['Alpha'])
    if shape_bank:
        builder.diagnostics.append(Diagnostic('reach_water_bank',
            'Global shape alpha moved to watercolor alpha for painted banks'))


def _foliage(i, builder, target):
    if i.get('alpha_test') != 'from_albedo_alpha':
        return
    # H3 foliage has only a separate alpha-test sampler. Retain the original
    # base bitmap and its transform whenever it already carries the mask.
    alpha = i.bitmap_alpha('base_map')
    for factor in (i.get('albedo_color_alpha', 1.), i.bitmap_alpha('detail_map') if i.get('albedo') == 'default' else 1.):
        if factor != 1.:
            alpha = expr('MULTIPLY', alpha, factor)
    if getattr(alpha, 'node', None) and alpha.node.type == 'TEX_IMAGE' and alpha.name == 'Alpha':
        texture = alpha.node
    else:
        texture = builder.bitmap(WHITE, 'alpha_test_map', alpha)
    set_value(builder, target, 'alpha_test_map.rgb', texture.outputs['Color'])
    set_value(builder, target, 'alpha_test_map.a', texture.outputs['Alpha'])


def native(source, game, builder, *, allow_static=False):
    from ..material_game_mapping import Mapping
    from .modern import reach_socket, transfer_h3_bitmaps
    i = Inputs(source, category='material_model')
    suffix = name(source).split('.', 1)[-1]
    options = _options(i, game, suffix)
    if options is None:
        return None
    target = new_group(builder, game, PREFIXES[game] + suffix)
    notes = set()
    mapping = Mapping(builder.tree, source, target, notes, builder.baker)
    copied = mapping.matching_inputs(menu_overrides=options)
    if notes:
        builder.tree.nodes.remove(target)
        return None
    # Hidden H3 options have no menu socket. The exporter reads the original
    # render-method option by name instead of copying incompatible indices.
    for key in ('misc', 'render_pass'):
        if key in source.inputs and key not in target.inputs:
            value = i.get(key)
            target['foundry_h3_' + key] = options.get((key, value), value)
    for port in source.inputs:
        if port.type == 'MENU' or port.identifier in copied:
            continue
        destination = reach_socket(target, port)
        if destination is not None and not destination.is_linked:
            mapping.set(destination.name, signal(port))
    # ODST exposes several samplers twice, once for export and once for
    # preview. Keep both representations in step, including RGB-only edits.
    for port in target.inputs:
        if port.is_linked:
            continue
        key, _, channel = port.name.partition('.')
        if channel not in {'rgb', 'a'}:
            continue
        if key == 'palette' and i.linked('pallete.rgb'):
            key = 'pallete'
        sample = i.get((key + '.rgb', key, key + '.a'), None)
        if getattr(sample, 'node', None) and sample.node.type in {'TEX_IMAGE', 'TEX_ENVIRONMENT'}:
            builder.tree.links.new(sample.node.outputs['Color' if channel == 'rgb' else 'Alpha'], port)
    if source.get('h3_dependent_textures'):
        target['h3_dependent_textures'] = True
    if i.get('albedo') in {'two_change_color', 'four_change_color', 'change_color'}:
        from .halo3 import _alias
        for ordinal in ('Primary', 'Secondary', 'Tertiary', 'Quaternary'):
            preview, parameter = ordinal + ' Color', ordinal.lower() + '_change_color'
            if i.port(preview, parameter) is not None:
                color = i.get(_alias(i, preview, parameter))
                set_value(builder, target, preview, color)
                set_value(builder, target, parameter, color)
    if i.get('albedo') == 'simple':
        bind(builder, target, 'detail_map.rgb', NEUTRAL_DETAIL, 1., color=True,
             usage='Detail Map', alpha_name='detail_map.a')
    transfer_h3_bitmaps(source, target, builder)
    if suffix == 'shader_foliage':
        _foliage(i, builder, target)
    elif suffix == 'shader_water':
        _water(i, builder, target, allow_static)
    elif suffix == 'shader_terrain' and i.get('blending') == 'distance_blend_base':
        builder.diagnostics.append(Diagnostic('reach_terrain_distance',
            'Terrain retains its painted layers without distance-dependent blending'))
    elif suffix in {'shader', 'shader_custom'}:
        _lighting(i, builder, target)
    builder.strategy = 'static_fallback' if builder.texture_overrides else 'native_family'
    builder.diagnostics.append(Diagnostic('native_family',
        'Shared bitmap samplers use the destination render method. Reach wetness, lighting and '
        'other game-specific effects use destination behavior'))
    return target
