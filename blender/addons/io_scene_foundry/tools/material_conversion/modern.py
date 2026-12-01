"""Common H3, ODST and Reach surfaces, independent of a bridge node graph."""
from .model import MaterialDescription, ConversionPlan, Diagnostic, UnsupportedMaterial, expression as expr
from .common import (Inputs, WHITE, BLACK, NORMAL, PREFIXES, name, mul, channel,
                     require_option, lighting_note, new_group, set_value, bind, scalar, bake_note)


def recognizes(source):
    return source.type == 'GROUP' and source.node_tree is not None and name(source).startswith(
        ('foundry_h3.', 'foundry_h3odst.', 'foundry_reach.'))


def read(material, source, *, source_game='reach'):
    i = Inputs(source, category='material_model')
    family = name(source).split('.', 1)[-1]
    if family not in {'shader', 'shader_custom', 'shader_glass', 'shader_decal', 'shader_foliage', 'shader_halogram', 'shader_skin'}:
        raise UnsupportedMaterial(f'{family} needs a specialised conversion')
    d = MaterialDescription(source_game, name(source), two_sided=bool(i.constant('material is two-sided', False)))
    albedo = require_option(i, 'albedo', {'default', 'simple', 'map', 'constant_color', 'two_change_color', 'four_change_color'})
    base = i.get('base_map.rgb', WHITE)
    if albedo == 'constant_color':
        base = WHITE
    if albedo not in {'simple', 'map', 'constant_color'}:
        base = mul(mul(base, i.get('detail_map.rgb', (.5, .5, .5, 1.))), 2.)
    base = mul(base, i.get('albedo_color', WHITE))
    if 'change_color' in albedo or i.linked('change_color_map.rgb'):
        d.extensions['change_color'] = {'mask': i.get('change_color_map.rgb', BLACK),
            'alpha': i.get('change_color_map.a', 0.), 'mode': albedo,
            'base': mul(base, i.get(('diffuse_contribution', 'diffuse_coefficient'), 1.)),
            'colors': tuple(i.get(key, WHITE) for key in ('Primary Color', 'Secondary Color', 'Tertiary Color', 'Quaternary Color'))}
    if 'change_color' in albedo:
        from .common import mix
        mask = i.get('change_color_map.rgb', BLACK)
        tint = WHITE
        for index, key in enumerate(('Primary Color', 'Secondary Color', 'Tertiary Color', 'Quaternary Color')[:2 if albedo == 'two_change_color' else 4]):
            weight = i.get('change_color_map.a', 0.) if index == 3 else channel(mask, index)
            tint = mix(tint, i.get(key, WHITE), weight)
        base = mul(base, tint)
    d.base_color = mul(base, i.get(('diffuse_contribution', 'diffuse_coefficient'), 1.))
    d.blend_mode = i.constant('blend_mode', 'alpha_blend' if family == 'shader_glass' else 'opaque')
    d.alpha_test = i.constant('alpha_test', 'none') not in {'none', 'off', ''}
    d.opacity = i.get('alpha_test_map.a', 1.) if d.alpha_test else expr('MULTIPLY', i.get('base_map.a', 1.), i.get('albedo_color_alpha', 1.))
    alpha_source = i.constant('alpha_blend_source', '')
    if alpha_source not in {'', 'from_albedo_alpha_without_fresnel'}:
        raise UnsupportedMaterial(f'Opacity source {alpha_source} requires an explicit Fresnel mapping')
    bump = require_option(i, 'bump_mapping', {'off', 'standard', 'detail'})
    d.normal = i.get(('bump_map', 'bump_map.rgb'), NORMAL) if bump != 'off' else NORMAL
    if bump == 'detail':
        detail = i.get(('bump_detail_map', 'bump_detail_map.rgb'), NORMAL)
        strength = i.get('bump_detail_coefficient', 1.)
        if strength != 1.:
            detail = expr('COMBINE', *(expr('ADD', .5, expr('MULTIPLY', expr('SUBTRACT', channel(detail, c), .5), strength))
                                      for c in (0, 1)), channel(detail, 2))
        d.extensions['detail_normal'] = detail
    mask_mode = require_option(i, 'specular_mask', {'no_specular_mask', 'specular_mask_from_diffuse', 'specular_mask_from_texture', 'specular_mask_mult_diffuse'})
    d.specular_mask = {'specular_mask_from_diffuse': i.get('base_map.a', 1.),
                       'specular_mask_from_texture': i.get('specular_mask_texture.a', 1.),
                       'specular_mask_mult_diffuse': expr('MULTIPLY', i.get('base_map.a', 1.), i.get('specular_mask_mult_texture.a', 1.))}.get(mask_mode, 1.)
    model = i.constant('material_model', 'diffuse_only')
    d.specular_intensity = 0. if model == 'diffuse_only' else float(i.constant('specular_coefficient', 1.))
    d.specular_color = i.constant(('normal_specular_color', 'normal_specular_tint', 'specular_tint'), WHITE)
    d.glancing_specular_color = i.constant(('glancing_specular_color', 'glancing_specular_tint', 'fresnel_color'), d.specular_color)
    d.extensions['specular_lighting'] = {
        'point': i.get(('point_specular_contribution', 'analytical_specular_contribution'), .1),
        'wide': i.get(('wide_specular_contribution', 'area_specular_contribution'), 0.),
    }
    if model in {'two_lobe_phong', 'single_lobe_phong', 'phong'}:
        d.specular_power = i.get(('normal_specular_power', 'specular_power'), 32.)
    else:
        roughness = i.get(('point_light_roughness', 'roughness'), .5)
        d.specular_power = expr('MAXIMUM', expr('SUBTRACT', expr('DIVIDE', 2., expr('MAXIMUM', expr('MULTIPLY', roughness, roughness), 1e-12)), 2.), 1e-6)
    if source_game == 'reach' and model == 'two_lobe_phong':
        roughness = i.get('point_light_roughness', .5)
        d.specular_power = expr('MAXIMUM', expr('SUBTRACT', expr('DIVIDE', 2., expr('MAXIMUM', expr('MULTIPLY', roughness, roughness), 1e-12)), 2.), 1e-6)
    env = i.constant('environment_mapping', 'none')
    if env not in {'none', ''}:
        if i.linked('environment_map.rgb'):
            d.reflection = i.get('environment_map.rgb')
        else:
            d.diagnostics.append(Diagnostic('global_reflection', 'Engine-provided environment reflection has no authored cubemap; the destination uses its own lighting'))
        d.reflection_color = i.constant('env_tint_color', WHITE)
        d.reflection_intensity = float(i.constant('environment_map_specular_contribution', 1.))
    illum = require_option(i, 'self_illumination', {'off', 'simple', 'from_diffuse', 'self_illum_times_diffuse'})
    if illum not in {'off', ''}:
        emission = i.get('self_illum_map.rgb', WHITE)
        if illum == 'from_diffuse':
            emission = base
        elif illum == 'self_illum_times_diffuse':
            emission = mul(emission, base)
        d.emission = mul(mul(emission, i.get('self_illum_color', WHITE)), i.get('self_illum_intensity', 1.))
    for option in ('parallax', 'wetness'):
        require_option(i, option, {'off', 'none', 'default'})
    if family == 'shader_halogram':
        for option in ('overlay', 'edge_fade', 'warp'):
            require_option(i, option, {'off', 'none'})
        d.family = 'unlit'
        d.emission = d.emission if d.emission is not None else base
    elif family != 'shader' and family != 'shader_custom':
        d.family = family.removeprefix('shader_')
    lighting_note(d)
    return d


def plan(description, project=None, *, target_game='reach'):
    glass = description.family == 'glass' and target_game == 'reach' and description.emission is None and not description.alpha_test
    template = PREFIXES[target_game] + ('shader_glass' if glass else 'shader')
    return ConversionPlan(target_game, template, description, list(description.diagnostics))


def write(plan, builder):
    d = plan.description
    target = new_group(builder, plan.target_game, plan.template)
    bake_note(plan)
    def set(key, value):
        set_value(builder, target, key, value)
    glass = plan.template.endswith('shader_glass')
    set('albedo', 'map' if glass else 'default')
    set('bump_mapping', 'standard')
    set('alpha_test', 'simple' if d.alpha_test else 'none')
    set('blend_mode', d.blend_mode)
    set('material_model', 'two_lobe_phong')
    set('specular_mask', 'specular_mask_from_texture')
    set('self_illumination', 'simple' if d.emission is not None else 'off')
    set('environment_mapping', 'per_pixel' if d.reflection is not None else 'none')
    set('material is two-sided', d.two_sided)
    set('albedo_color', WHITE)
    set('albedo_color_alpha', 1.)
    set('diffuse_contribution', 0. if d.family == 'unlit' else 1.)
    set('diffuse_coefficient', 0. if d.family == 'unlit' else 1.)
    change = d.extensions.get('change_color')
    bind(builder, target, 'base_map.rgb', change['base'] if change else d.base_color, d.opacity, color=True, usage='Diffuse Map', alpha_name='base_map.a')
    if change:
        set('albedo', change['mode'])
        bind(builder, target, 'change_color_map.rgb', change['mask'], change['alpha'], alpha_name='change_color_map.a')
        for key, color in zip(('Primary Color', 'Secondary Color', 'Tertiary Color', 'Quaternary Color'), change['colors']):
            set(key, color)
    bind(builder, target, 'detail_map.rgb', (.5, .5, .5, 1.), 1., color=True, usage='Detail Map', alpha_name='detail_map.a')
    normal = d.normal
    if d.normal_convention == 'OPENGL':
        normal = expr('COMBINE', channel(normal), expr('SUBTRACT', 1., channel(normal, 1)), channel(normal, 2))
    bind(builder, target, 'bump_map', normal, usage='ZBrush Bump Map (from Bump Map)')
    detail = d.extensions.get('detail_normal')
    if detail is not None:
        if d.extensions.get('detail_normal_convention', d.normal_convention) == 'OPENGL':
            detail = expr('COMBINE', channel(detail), expr('SUBTRACT', 1., channel(detail, 1)), channel(detail, 2))
        set_value(builder, target, 'bump_mapping', 'detail', required=True)
        bind(builder, target, 'bump_detail_map', detail, usage='ZBrush Bump Map (from Bump Map)',
             alpha=1., alpha_name='bump_detail_map.a' if target.inputs.get('bump_detail_map.a') is not None else None)
        plan.diagnostics.append(Diagnostic('detail_normal_response',
            'Detail normals retain their own bitmap and UV tiling; blending and distance fade use destination-game rules'))
    # Reach exports the RGB sampler socket. Linking alpha alone leaves the
    # parameter unset and the engine uses its all-white default mask.
    mask = builder.bitmap(d.specular_mask, 'specular_mask_texture', d.specular_mask)
    set('specular_mask_texture.rgb', mask.outputs['Color'])
    set('specular_mask_texture.a', mask.outputs['Alpha'])
    if d.alpha_test:
        alpha = builder.bitmap(WHITE, 'alpha_test_map', d.opacity)
        set('alpha_test_map.rgb', alpha.outputs['Color'])
        set('alpha_test_map.a', alpha.outputs['Alpha'])
        if abs(d.alpha_threshold - .5) > 1e-5:
            plan.diagnostics.append(Diagnostic('alpha_threshold', 'The destination uses its fixed alpha-test threshold'))
    for key in ('specular_color', 'specular_color_by_angle', 'normal_specular_color', 'normal_specular_tint', 'specular_tint'):
        set(key, d.specular_color)
    for key in ('glancing_specular_color', 'glancing_specular_tint'):
        set(key, d.glancing_specular_color)
    intensity = d.specular_intensity
    if glass:
        intensity *= scalar(builder, d.specular_mask, plan, 'Glass specular mask')
    set('specular_coefficient', 0. if d.family == 'unlit' else intensity)
    power = max(scalar(builder, d.specular_power, plan, 'Specular power'), 1e-6)
    for key in ('normal_specular_power', 'glancing_specular_power', 'specular_power'):
        set(key, power)
    roughness = min(1., (2. / (power + 2.)) ** .5)
    if plan.target_game == 'reach':
        # Initialize both Reach lobes instead of inheriting the generic group's
        # bright 0.5 point contribution and an effectively mirror-sharp lobe.
        roughness = max(.02, roughness)
        lighting = d.extensions.get('specular_lighting', {})
        specular = 0. if d.family == 'unlit' else max(0., intensity)
        set('point_specular_contribution', min(1., max(0., scalar(builder, lighting.get('point', .1), plan,
                                                             'Point specular contribution') * specular)))
        set('wide_specular_contribution', min(1., max(0., scalar(builder, lighting.get('wide', 0.), plan,
                                                            'Wide specular contribution') * specular)))
        set('wide_specular_roughness', roughness)
        set('wide_roughness', roughness)
        set('environment_map_specular_contribution', 0. if d.reflection is None else d.reflection_intensity)
    for key in ('point_light_roughness', 'roughness'):
        set(key, roughness)
    if d.reflection is not None:
        reflection = builder.cubemap(d.reflection)
        if reflection is not None:
            set('environment_map.rgb', reflection.outputs['Color'])
        set('env_tint_color', d.reflection_color)
        set('environment_map_specular_contribution', d.reflection_intensity)
    if d.emission is not None:
        bind(builder, target, 'self_illum_map.rgb', d.emission, 1., color=True, usage='Self-Illum Map')
        set('self_illum_color', WHITE)
        set('self_illum_intensity', 1.)
    return target
