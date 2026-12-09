"""Common H3, ODST and Reach surfaces, independent of a bridge node graph."""
from .model import MaterialDescription, ConversionPlan, Diagnostic, UnsupportedMaterial, expression as expr
from .common import (Inputs, WHITE, BLACK, NORMAL, NEUTRAL_DETAIL, PREFIXES, name, mul, channel,
                     require_option, lighting_note, new_group, set_value, bind, scalar, bake_note,
                     SPECULAR_TINTS, GLANCING_SPECULAR_TINTS)


def recognizes(source):
    return source.type == 'GROUP' and source.node_tree is not None and name(source).startswith(
        ('foundry_h3.', 'foundry_h3odst.', 'foundry_reach.'))


def reach_socket(target, port):
    from ..material_game_mapping import PARAMETER_ALIASES
    key = port.name
    names = [key]
    if key.endswith('.rgb'):
        names.append(key.removesuffix('.rgb'))
    else:
        names.append(key + '.rgb')
    if key in {'Primary Color', 'Secondary Color', 'Tertiary Color', 'Quaternary Color'}:
        names.append(key.split()[0].lower() + '_change_color')
    elif key.endswith('_change_color'):
        names.append(key.split('_')[0].title() + ' Color')
    for aliases in PARAMETER_ALIASES:
        if key in aliases:
            names.extend(aliases)
            break
    for candidate in names:
        destination = target.inputs.get(candidate)
        if destination is not None and destination.type == port.type:
            return destination


def remap_animation(source, target):
    """Retarget keyed socket paths before Blender removes the original node."""
    animation = source.id_data.animation_data
    if animation is None:
        return
    paths = {}
    for port in source.inputs:
        destination = reach_socket(target, port)
        if destination is not None and hasattr(port, 'default_value'):
            paths[port.path_from_id('default_value')] = destination.path_from_id('default_value')

    for curve in animation.drivers:
        if curve.data_path in paths:
            curve.data_path = paths[curve.data_path]
        for variable in curve.driver.variables:
            for reference in variable.targets:
                if reference.id == source.id_data and reference.data_path in paths:
                    reference.data_path = paths[reference.data_path]

    def matching_curves(action, slot):
        for layer in action.layers:
            for strip in layer.strips:
                bag = strip.channelbag(slot)
                if bag is not None:
                    yield from (curve for curve in bag.fcurves if curve.data_path in paths)

    owners = [animation]
    owners.extend(strip for track in animation.nla_tracks for strip in track.strips if strip.type == 'CLIP')
    for owner in owners:
        action = owner.action
        slot = owner.action_slot
        if action is None or slot is None or not any(matching_curves(action, slot)):
            continue
        if action.users - int(action.use_fake_user) > 1 or action.library:
            identifier = slot.identifier
            action = action.copy()
            owner.action = action
            slot = action.slots[identifier]
            owner.action_slot = slot
        for curve in matching_curves(action, slot):
            curve.data_path = paths[curve.data_path]


def transfer_to_reach(source, target, builder):
    """Keep native samplers, including independent detail UVs and tag functions."""
    from ..material_game_mapping import Mapping
    from .common import signal

    mapping = Mapping(builder.tree, source, target, set(), builder.baker)
    copied = mapping.matching_inputs()
    for port in source.inputs:
        if port.identifier in copied or port.type == 'MENU':
            continue
        destination = reach_socket(target, port)
        if destination is not None and not destination.is_linked:
            mapping.copy(port.name, destination.name)
        elif destination is None and port.is_linked and port.name != 'Preview wave slope':
            builder.diagnostics.append(Diagnostic('missing_input', f'Reach has no {port.name} input'))
    template = name(target)
    if source.get('h3_dependent_textures'):
        target['h3_dependent_textures'] = source['h3_dependent_textures']
    if name(source).endswith('.shader_cortana'):
        from ...tags.halo3_specialized_io import source_detail_texture
        detail = source_detail_texture(source)
        if detail is not None:
            mapping.set('detail_map.rgb', detail.outputs['Color'])
            mapping.set('detail_map.a', detail.outputs['Alpha'])
        mapping.set('blend_mode', 'alpha_blend')
        mapping.set('self_illumination', 'from_diffuse')
        mapping.set('self_illum_color', WHITE)
        mapping.set('self_illum_intensity', 1.)
        builder.diagnostics.append(Diagnostic('cortana_surface',
            'Reach uses an emissive translucent surface for Cortana. Scanlines and view-dependent fading are approximated.'))

    if source.get('foundry_mcc_albedo') == 'texture_from_misc' and mapping.get('albedo') == 'constant_color':
        # The MCC preview multiplies these maps in a projected colour graph.
        # Reach can retain both authored samplers as base and detail.
        texture = next((node for node in builder.tree.nodes if node.type == 'TEX_IMAGE'
                        and node.get('foundry_shader_parameter') == 'color_texture'), None)
        if texture is not None:
            mapping.set('albedo', 'default')
            mapping.set('detail_map.rgb', texture.outputs['Color'])
            mapping.set('detail_map.a', texture.outputs['Alpha'])
            mapping.set('albedo_color', WHITE)
            mapping.set('albedo_color_alpha', 1.)

    transfer_options(mapping, builder)

    # H3 two-colour uses a normal-directed cube lookup. Its mean tint
    # keeps both authored colours in Reach's simple base-map mode.
    albedo = source.inputs.get('albedo')
    if albedo is not None and albedo.default_value == 'two_color':
        for suffix in ('', '_alpha'):
            first = mapping.get('albedo_color' + suffix)
            second = mapping.get('albedo_second_color' + suffix)
            if isinstance(first, tuple) and isinstance(second, tuple):
                mapping.set('albedo_color' + suffix, tuple((a + b) / 2 for a, b in zip(first, second)))
            elif isinstance(first, float) and isinstance(second, float):
                mapping.set('albedo_color' + suffix, (first + second) / 2)
    elif albedo is not None and albedo.default_value in {'chameleon', 'chameleon_masked', 'two_change_color_chameleon'}:
        mapping.copy('chameleon_color0', 'albedo_color')

    # H3 exposes some bitmap parameters only via alpha. Reach's tag writer
    # looks up their RGB sockets, even when the shader uses only alpha.
    for alpha in target.inputs:
        if not alpha.name.endswith('.a') or not alpha.is_linked:
            continue
        key = alpha.name.removesuffix('.a')
        rgb = target.inputs.get(key + '.rgb') or target.inputs.get(key)
        if rgb is None or rgb.type != 'RGBA' or rgb.is_linked:
            continue
        sample = signal(alpha)
        if hasattr(sample, 'node') and sample.node.type == 'TEX_IMAGE':
            builder.tree.links.new(sample.node.outputs['Color'], rgb)

    if template in {'foundry_reach.shader', 'foundry_reach.shader_custom'}:
        transfer_lighting(source, target, builder)
    elif template.endswith('.shader_water'):
        from ...tags.reach_water import setup_wave_sampler
        wave = builder.tree.nodes.get('Water wave UV')
        if wave is not None and wave.type == 'UVMAP':
            setup_wave_sampler(builder.tree, target, wave.outputs['UV'])
    elif template.endswith('.shader_foliage') and source.inputs.get('back_light') is not None:
        back_light = signal(source.inputs['back_light'])
        if isinstance(back_light, tuple):
            set_value(builder, target, 'foliage_translucency_scale', sum(back_light[:3]) / 3.)

    builder.strategy = 'native_family'
    builder.diagnostics.append(Diagnostic('lighting_model', 'Reach uses its own lighting and reflection response'))


def transfer_options(mapping, builder):
    import json
    source, target = mapping.source, mapping.target
    template = name(target)
    # Some H3 menus have renamed or simplified counterparts in Reach.
    equivalents = {
        'bump_mapping': {'detail_masked': 'detail_blend', 'detail_plus_detail_masked': 'three_detail_blend'},
        'albedo': {'two_change_color_anim_overlay': 'two_change_color',
                   'two_change_color_tex_overlay': 'two_change_color', 'two_change_color_chameleon': 'two_change_color',
                   'color_mask_hard_light': 'color_mask', 'two_color': 'simple', 'custom_cube': 'simple'},
        'specular_mask': {'specular_mask_from_color_texture': 'specular_mask_from_texture'},
        'environment_mapping': {'custom_map': 'per_pixel', 'from_flat_texture_as_cubemap': 'from_flat_texture'},
        'reflection': {'static_ssr': 'static'},
        'self_illumination': {'illum_change_color': 'change_color', 'simple_four_change_color': 'change_color',
                              'illum_detail_world_space_four_cc': 'change_color_detail',
                              'ml_add_five_change_color': 'multilayer_additive',
                              'ml_add_four_change_color': 'multilayer_additive',
                              'plasma_wide_and_sharp_five_change_color': 'plasma',
                              'self_illum_holograms': 'simple'},
    }
    choices = json.loads(target.node_tree.get('reach_option_choices', '{}'))
    # Restore engine options hidden behind H3 preview substitutes, while
    # respecting edits made to those menus after import.
    authored = {}
    for category, (original, preview) in json.loads(source.get('foundry_h3_preview_options', '{}')).items():
        port = source.inputs.get(category)
        if port is not None and port.default_value == preview:
            authored[category] = original
    for category, options in choices.items():
        original = source.inputs.get(category)
        destination = target.inputs.get(category)
        if destination is None or not options:
            continue
        if category in authored and authored[category] in options:
            mapping.set(category, authored[category])
            continue
        if original is None or not original.default_value:
            if not destination.default_value:
                mapping.set(category, options[0])
            continue
        value = authored.get(category, original.default_value)
        if value in options:
            continue
        replacement = equivalents.get(category, {}).get(value)
        if category.startswith('material_') and value.endswith('_plus_self_illum'):
            replacement = value.removesuffix('_plus_self_illum')
        elif template.endswith('.shader_foliage') and category == 'alpha_test':
            mask = source.inputs.get('alpha_test_map.a')
            replacement = 'from_texture' if mask is not None and mask.is_linked else 'from_albedo_alpha'
        elif template.endswith('.shader_foliage') and category == 'material_model':
            replacement = 'translucent'
        elif category == 'material_model':
            replacement = 'cook_torrance' if value.startswith('cook_torrance') or value == 'car_paint' else 'two_lobe_phong'
        mapping.set(category, replacement if replacement in options else options[0])

    for port in source.inputs:
        if port.type != 'MENU' or not (port.default_value or port.name in authored):
            continue
        destination = target.inputs.get(port.name)
        choice = (destination.default_value or 'default') if destination is not None else 'omitted'
        value = authored.get(port.name, port.default_value)
        if choice != value:
            builder.diagnostics.append(Diagnostic('native_option', f'{port.name}: {value} -> {choice}'))


def _lighting_controls(inputs, model):
    """Read active H3 controls without treating unused sockets as authored tag rows."""
    from ...tags.reach_lighting import LIGHTING_PARAMETERS

    controls = {}
    for key in LIGHTING_PARAMETERS:
        source_key = key
        if model == 'car_paint' and key not in {'env_roughness_scale', 'fresnel_curve_steepness'}:
            source_key += '1' if key == 'environment_map_specular_contribution' else '0'
        port = inputs.port(source_key)
        if port is None or port.is_linked:
            continue
        if key != 'env_roughness_scale' and inputs.preferred and port.identifier not in inputs.preferred:
            continue
        controls[key] = list(port.default_value) if port.type == 'RGBA' else port.default_value
    return controls


def remember_lighting_controls(source):
    """Distinguish subsequent Blender edits from defaults supplied by the H3 preview."""
    import json
    inputs = Inputs(source, category='material_model')
    source['foundry_h3_lighting_controls'] = json.dumps(_lighting_controls(inputs, inputs.get('material_model', '')))


def transfer_lighting(source, target, builder):
    import json
    from ...tags.reach_lighting import apply_upgraded_lighting, upgrade_lighting
    from .common import signal

    inputs = Inputs(source, category='material_model')
    model = inputs.get('material_model', '')
    if model == 'glass':
        set_value(builder, target, 'alpha_blend_source', 'from_albedo_alpha')
    if model == 'car_paint':
        for key in ('specular_tint', 'fresnel_color', 'use_material_texture'):
            set_value(builder, target, key, inputs.get(key + '0'))
    # Keep links for animated parameters, including duplicate sockets belonging
    # to different implementations of the material model.
    for old, new in (
            ('diffuse_coefficient', 'diffuse_contribution'),
            ('specular_coefficient', 'specular_coefficient'),
            ('analytical_specular_contribution', 'point_specular_contribution'),
            ('area_specular_contribution', 'wide_specular_contribution'),
            ('environment_map_specular_contribution', 'environment_map_specular_contribution')):
        source_key = old
        if model == 'car_paint':
            source_key += '1' if old == 'environment_map_specular_contribution' else '0'
        if port := inputs.port(source_key):
            set_value(builder, target, new, signal(port))

    destination = target.inputs.get('material_model')
    if (name(source) not in {'foundry_h3.shader', 'foundry_h3odst.shader'} or destination is None
            or destination.default_value not in {'diffuse_only', 'two_lobe_phong', 'cook_torrance', 'organism'}):
        # Other families have their own parameter layouts and upgrade versions.
        roughness = inputs.get('roughness0' if model == 'car_paint' else 'roughness', .5)
        if model in {'two_lobe_phong', 'single_lobe_phong', 'two_lobe_phong_tint_map'}:
            power = inputs.get(('normal_specular_power', 'specular_power'), 32.)
            if isinstance(power, (int, float)):
                roughness = (2. / (max(0., power) + 2.)) ** .5
            for old, new in (('normal_specular_tint', 'normal_specular_color'),
                             ('glancing_specular_tint', 'glancing_specular_color')):
                if port := inputs.port(old):
                    set_value(builder, target, new, signal(port))
        for key in ('point_light_roughness', 'wide_roughness', 'wide_specular_roughness'):
            set_value(builder, target, key, roughness)
        return

    values = json.loads(source.get('foundry_h3_lighting', '{}'))
    original = json.loads(source.get('foundry_h3_lighting_controls', '{}')) if 'foundry_h3_lighting' in source else {}
    controls = _lighting_controls(inputs, model)
    for key, value in controls.items():
        if value != original.get(key) or model in {'single_lobe_phong', 'car_paint'}:
            values[key] = value
            if key == 'fresnel_curve_steepness':
                values.pop('legacy_exponent', None)
    if model == 'single_lobe_phong':
        # A single lobe uses the same tint and roughness at either angle.
        if 'specular_tint' in values:
            values['normal_specular_tint'] = values['glancing_specular_tint'] = values['specular_tint']
        values.pop('normal_specular_power', None)
        values.pop('glancing_specular_power', None)
    apply_upgraded_lighting(target, upgrade_lighting(values, destination.default_value))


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
        base = mul(mul(base, i.get('detail_map.rgb', NEUTRAL_DETAIL)), 2. ** 2.2)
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
    alpha_test = i.constant('alpha_test', 'none')
    d.alpha_test = alpha_test not in {'none', 'off', ''}
    d.opacity = expr('MULTIPLY', i.get('base_map.a', 1.), i.get('albedo_color_alpha', 1.))
    if d.alpha_test and alpha_test != 'from_albedo_alpha':
        d.opacity = i.get('alpha_test_map.a', 1.)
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
    primary_lobe = '0' if model == 'car_paint' else ''
    d.specular_intensity = 0. if model == 'diffuse_only' else float(i.constant('specular_coefficient' + primary_lobe, 1.))
    d.specular_color = i.constant('specular_tint0' if primary_lobe else SPECULAR_TINTS, WHITE)
    d.glancing_specular_color = (d.specular_color if primary_lobe else
                                 i.constant(GLANCING_SPECULAR_TINTS, d.specular_color))
    d.extensions['specular_lighting'] = {
        'point': i.get(('point_specular_contribution', 'analytical_specular_contribution' + primary_lobe), .1),
        'wide': i.get(('wide_specular_contribution', 'area_specular_contribution' + primary_lobe), 0.),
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
        d.reflection_intensity = float(i.constant('environment_map_specular_contribution' + ('1' if primary_lobe else ''), 0.))
        if source_game in {'halo3', 'halo3odst'}:
            d.extensions['cubemap_specular_coefficient'] = (
                float(i.constant('specular_coefficient1', 1.)) if primary_lobe else d.specular_intensity)
    illum = require_option(i, 'self_illumination', {'off', 'simple', 'from_diffuse', 'self_illum_times_diffuse'})
    if illum not in {'off', ''}:
        emission = i.get('self_illum_map.rgb', WHITE)
        tint = mul(i.get('self_illum_color', WHITE), i.get('self_illum_intensity', 1.))
        if illum == 'from_diffuse':
            emission = base
            d.extensions['emission_from_base'] = tint
        elif illum == 'self_illum_times_diffuse':
            d.extensions['emission_from_base'] = mul(emission, tint)
            emission = mul(emission, base)
        d.emission = mul(emission, tint)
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
    bind(builder, target, 'detail_map.rgb', NEUTRAL_DETAIL, 1., color=True, usage='Detail Map', alpha_name='detail_map.a')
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
    if plan.target_game == 'reach' and not glass:
        # These are already Reach units. Mark fresh semantic and fallback graphs
        # for the same versioned angle writer used by native H3 conversions.
        from ...tags.reach_lighting import apply_upgraded_lighting
        apply_upgraded_lighting(target, dict(
            normal_color=d.specular_color, glancing_color=d.glancing_specular_color,
            exponent=5., roughness=roughness, analytical_roughness=roughness,
            glancing_roughness=roughness,
            analytical_specular_contribution=target.inputs['point_specular_contribution'].default_value,
            area_specular_contribution=target.inputs['wide_specular_contribution'].default_value,
            environment_map_specular_contribution=0. if d.reflection is None else d.reflection_intensity,
            specular_coefficient=1., normal_specular_power=power, glancing_specular_power=power,
        ))
    if d.emission is not None:
        bind(builder, target, 'self_illum_map.rgb', d.emission, 1., color=True, usage='Self-Illum Map')
        set('self_illum_color', WHITE)
        set('self_illum_intensity', 1.)
    return target
