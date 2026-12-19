"""Common H3, ODST and Reach surfaces, independent of a bridge node graph."""
from .model import H3_GAMES, MATERIAL_GAMES, MaterialDescription, ConversionPlan, Diagnostic, UnsupportedMaterial, expression as expr
from .common import (Inputs, WHITE, BLACK, NEUTRAL_DETAIL, PREFIXES, name, mul, channel,
                     lighting_note, new_group, set_value, bind, scalar, bake_note,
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


def _h3_cook_texture(source):
    """PBR always samples RG. Ordinary Cook-Torrance gates RGBA on a switch."""
    inputs = Inputs(source, category='material_model')
    model = inputs.get('material_model', '')
    if not isinstance(model, str) or not model.startswith('cook_torrance') or not inputs.linked('material_texture.rgb'):
        return False
    return model == 'cook_torrance_pbr_maps' or inputs.get('use_material_texture') is True


def _reach_cook_texture(source, target, builder):
    """Reach samples only material_texture.a, unlike the H3 Cook-Torrance passes."""
    from math import pi
    inputs = Inputs(source, category='material_model')
    model = inputs.get('material_model')
    pbr = model == 'cook_torrance_pbr_maps'
    rim = model == 'cook_torrance_rim_fresnel'
    packed = inputs.get('material_texture.rgb')
    mode = inputs.get('specular_mask')
    # Use Reach's native multiply option to preserve independently tiled
    # albedo/detail alpha. With a separate mask we must combine both inputs.
    specular = channel(packed)
    if mode in {'specular_mask_from_texture', 'specular_mask_from_color_texture'}:
        specular = expr('MULTIPLY', specular, inputs.bitmap_alpha('specular_mask_texture'))
    roughness = channel(packed, 1) if pbr else inputs.bitmap_alpha('material_texture')
    try:
        # Single-source channel extraction keeps the original sampler and
        # animated UV functions. A combined mask needs a shared UV domain.
        rgb, alpha, *_ = builder.baker.evaluate(packed, builder.signal(roughness), resample=True)
        mean = rgb.mean(axis=0)
        spec = builder.baker.bake(builder.signal(specular), 'specular_mask_texture', resample=True)
        if pbr:
            material = builder.baker.bake(builder.signal(roughness), 'material_texture', resample=True)
    except ValueError as error:
        builder.diagnostics.append(Diagnostic('h3_cook_texture',
            f'Could not unpack the H3 material texture. Keeping its native Reach upgrade. {error}'))
        return

    def set(key, value):
        set_value(builder, target, key, value)

    diffuse = mode == 'specular_mask_from_diffuse'
    set('specular_mask', 'specular_mask_mult_diffuse' if diffuse else 'specular_mask_from_texture')
    set('specular_mask_texture.rgb', spec.outputs['Color'])
    set('specular_mask_texture.a', spec.outputs['Alpha'])
    if diffuse:
        set('specular_mask_mult_texture.a', spec.outputs['Alpha'])
    if pbr:
        set('material_texture.rgb', material.outputs['Color'])
        set('material_texture.a', material.outputs['Alpha'])
    # The analytical lobe interpolates roughness using texture alpha. The
    # wide lobe, albedo blend and environment weight are scalar controls.
    end = inputs.get('roughness', 1.) if rim else 1.
    set('use_material_texture', True)
    set('material_texture_black_roughness', 0.)
    set('material_texture_black_specular_multiplier', 1.)
    set('point_light_roughness', end)
    if isinstance(end, (int, float)):
        for key in ('wide_roughness', 'wide_specular_roughness'):
            set(key, float(alpha.mean()) * end)

    # H3's rim pass multiplies the authored coefficient by R. Other passes
    # replace it entirely, so undo its folding into Reach's light lobes.
    if not rim:
        diffuse = inputs.get('diffuse_coefficient', 1.) if pbr and not inputs.get('use_material_texture') else 1. - float(mean[0])
        set('diffuse_contribution', diffuse)
        set('specular_coefficient', 1.)
        for old, new, divisor in (('analytical_specular_contribution', 'point_specular_contribution', 1.),
                                  ('area_specular_contribution', 'wide_specular_contribution', pi)):
            value = inputs.get(old, .5)
            if isinstance(value, (int, float)):
                set(new, value / divisor)
    if pbr:
        # PBR reads specular from R even when the material toggle is off.
        # Undo the default Reach upgrade's specular coefficient multiplier.
        set('environment_map_specular_contribution', inputs.get('environment_map_specular_contribution', 0.))
        if inputs.linked('spec_tint_map.rgb'):
            builder.diagnostics.append(Diagnostic('h3_pbr_tint',
                'Reach Cook-Torrance has no separate RGB specular tint sampler. Its constant tint is retained'))
    for key, value in (('0_plastic_1_metal', mean[1]), ('environment_map_specular_contribution', mean[2])):
        port = target.inputs.get(key)
        if not pbr and port is not None and not port.is_linked:
            set(key, float(value) * (port.default_value if rim else 1.))
    builder.diagnostics.append(Diagnostic('h3_cook_texture',
        'Reach uses H3 material red for specular and ' + ('green' if pbr else 'alpha') +
        ' for point-light roughness. Area roughness and spatial lighting coefficients use averages'))


def transfer_h3_bitmaps(source, target, builder, *, preserve=True):
    """Resolve samplers whose destination needs more than a matching socket name."""
    from .graph import validate_static

    inputs = Inputs(source)
    masks = []
    if inputs.get('specular_mask') in {'specular_mask_from_texture', 'specular_mask_from_color_texture'}:
        masks.append('specular_mask_texture')
    if inputs.get('alpha_test') in {'simple', 'on', 'multiply_map', 'from_texture'}:
        masks.append('alpha_test_map')
        if inputs.get('alpha_test') == 'multiply_map':
            masks.append('multiply_map')
    if inputs.get('self_illumination') in {'plasma', 'palettized_plasma'}:
        masks.append('alpha_mask_map')
    if inputs.get('albedo') in {'diffuse_plus_alpha', 'diffuse_plus_alpha_mask',
                                'palettized_plus_alpha', 'palettized_plus_alpha_mask'}:
        masks.append('alpha_map')
    for key in masks:
        port = inputs.port(key + '.a')
        if port is None or target.inputs.get(key + '.a') is None:
            continue
        # H3 exposes some masks only as alpha. ODST and Reach usually
        # export the same sampler from RGB. Both previews and tag writers
        # must use the selected channel even when it was edited in Blender.
        mask = inputs.bitmap_alpha(key)
        if not port.is_linked and mask == 1.:
            continue
        if getattr(mask, 'node', None) and mask.node.type == 'TEX_IMAGE' and mask.name == 'Alpha':
            texture = mask.node
        else:
            if hasattr(mask, 'node'):
                validate_static(mask.node)
            texture = builder.bitmap(mask, key, mask)
        set_value(builder, target, key + '.rgb', texture.outputs['Color'])
        set_value(builder, target, key + '.a', texture.outputs['Alpha'])
        if key == 'specular_mask_texture' and target.inputs['specular_mask'].default_value == 'specular_mask_mult_diffuse':
            # Reach's native upgrade mode uses a separate preview socket
            # for this branch, but still exports specular_mask_texture.
            set_value(builder, target, 'specular_mask_mult_texture.a', texture.outputs['Alpha'])

    bump = inputs.get('bump_mapping')
    if not preserve or bump not in {'detail', 'detail_unorm', 'detail_masked', 'detail_plus_detail_masked'}:
        return
    if bump in {'detail', 'detail_unorm'} and inputs.get('bump_detail_coefficient', 1.) == 1.:
        if bump == 'detail_unorm':
            # Extracted normals already have XY encoded into [0,1].
            set_value(builder, target, 'bump_mapping', 'detail')
        return
    # ODST and Reach add detail.xy directly. Reach's similarly numbered
    # detail_blend instead interpolates multiple normals using albedo alpha.
    from .halo3 import detail_normal
    set_value(builder, target, 'bump_mapping', 'detail')
    try:
        detail = detail_normal(inputs, bump)
        texture = builder.bitmap(detail, 'bump_detail_map', 1., usage='ZBrush Bump Map (from Bump Map)')
    except ValueError as error:
        # Keep the still-editable main detail sampler when an animated
        # mask or strength cannot be represented by a static image.
        builder.diagnostics.append(Diagnostic('h3_detail_normal',
            f'Using the original detail normal without its H3 mask or strength. {error}'))
        return
    for key in ('bump_detail_map', 'bump_detail_map.rgb'):
        set_value(builder, target, key, texture.outputs['Color'])
    set_value(builder, target, 'bump_detail_map.a', texture.outputs['Alpha'])
    builder.diagnostics.append(Diagnostic('h3_detail_normal',
        'Baked H3 detail normal strength and masking into the destination detail normal', 'info'))


def transfer_to_reach(source, target, builder, project=None, original=None, *, h3_mode='PRESERVE'):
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
            if h3_mode == 'PRESERVE' and port.name in {'bump_detail_mask_map', 'bump_detail_masked_map',
                                                        'bump_detail_coefficient', 'bump_detail_masked_coefficient'}:
                continue
            builder.diagnostics.append(Diagnostic('missing_input', f'Reach has no {port.name} input'))
    template = name(target)
    if source.get('h3_dependent_textures'):
        target['h3_dependent_textures'] = source['h3_dependent_textures']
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

    from ...tags.reach_conversion import convert, uses_first_load_fresnel
    cook_texture = (template in {'foundry_reach.shader', 'foundry_reach.shader_custom'}
                    and _h3_cook_texture(source))
    upgraded = convert(source, target, project, builder, original, mode=h3_mode, cook_texture=cook_texture)
    if not upgraded:
        approximate_options(mapping, builder)
        if template.endswith('.shader_water'):
            from ...tags.reach_water import setup_wave_sampler
            wave = builder.tree.nodes.get('Water wave UV')
            if wave is not None and wave.type == 'UVMAP':
                setup_wave_sampler(builder.tree, target, wave.outputs['UV'])
        elif template in {'foundry_reach.shader', 'foundry_reach.shader_custom'}:
            transfer_lighting(source, target, builder, first_load=uses_first_load_fresnel(h3_mode))
        elif template.endswith('.shader_foliage') and source.inputs.get('back_light') is not None:
            back_light = signal(source.inputs['back_light'])
            if isinstance(back_light, tuple):
                set_value(builder, target, 'foliage_translucency_scale', sum(back_light[:3]) / 3.)

    # Both H3 and ODST use the same packed Cook–Torrance channels. Apply
    # changes after retaining any imported H3 tag snapshot so the Reach
    # writer exports these overrides on initial build and update.
    preserve = not upgraded or h3_mode == 'PRESERVE'
    transfer_h3_bitmaps(source, target, builder, preserve=preserve)
    if preserve and cook_texture:
        _reach_cook_texture(source, target, builder)
    builder.strategy = 'native_family'
    if not upgraded:
        if source.get('foundry_source_game') == 'halo3' or name(source).startswith('foundry_h3.'):
            builder.diagnostics.append(Diagnostic('reach_source',
                'Using the Blender controls because the original Halo 3 tag data or Reach definition is unavailable.'))
        else:
            builder.diagnostics.append(Diagnostic('lighting_model', 'Reach uses its own lighting and reflection response'))


def approximate_options(mapping, builder):
    source = mapping.source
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


def authored_options(source):
    """Restore import-time preview substitutes unless the user edited them."""
    import json
    authored = {}
    for category, (original, preview) in json.loads(source.get('foundry_h3_preview_options', '{}')).items():
        port = source.inputs.get(category)
        if port is not None and port.default_value == preview:
            authored[category] = original
    return authored


def transfer_options(mapping, builder):
    import json
    source, target = mapping.source, mapping.target
    template = name(target)
    # Some H3 menus have renamed or simplified counterparts in Reach.
    equivalents = {
        'bump_mapping': {'detail_masked': 'detail', 'detail_plus_detail_masked': 'detail', 'detail_unorm': 'detail'},
        'albedo': {'two_change_color_anim_overlay': 'two_change_color',
                   'two_change_color_tex_overlay': 'two_change_color', 'two_change_color_chameleon': 'two_change_color',
                   'color_mask_hard_light': 'color_mask', 'two_color': 'simple', 'custom_cube': 'simple'},
        'specular_mask': {'specular_mask_from_color_texture': 'specular_mask_from_texture'},
        'environment_mapping': {'custom_map': 'per_pixel', 'from_flat_texture_as_cubemap': 'from_flat_texture'},
        'reflection': {'static_ssr': 'static'},
        'misc': {'first_person_never_w/rotating_bitmaps': 'rotating_bitmaps_super_slow'},
        'self_illumination': {'illum_change_color': 'change_color', 'simple_four_change_color': 'change_color',
                              'illum_detail_world_space_four_cc': 'change_color_detail',
                              'ml_add_five_change_color': 'multilayer_additive',
                              'ml_add_four_change_color': 'multilayer_additive',
                              'plasma_wide_and_sharp_five_change_color': 'plasma',
                              'self_illum_holograms': 'self_illum_times_diffuse'},
    }
    choices = json.loads(target.node_tree.get('reach_option_choices', '{}'))
    authored = authored_options(source)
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
            replacement = 'from_texture' if value == 'simple' else 'from_albedo_alpha'
        elif template.endswith('.shader_foliage') and category == 'material_model':
            replacement = 'translucent'
        elif category == 'material_model':
            replacement = 'cook_torrance' if value.startswith('cook_torrance') or value == 'car_paint' else 'two_lobe_phong'
        mapping.set(category, replacement if replacement in options else options[0])
        if category == 'self_illumination' and value == 'self_illum_holograms' and replacement in options:
            mapping.set('primary_change_color_blend', 0.)

    for port in source.inputs:
        if port.type != 'MENU' or not (port.default_value or port.name in authored):
            continue
        destination = target.inputs.get(port.name)
        choice = (destination.default_value or 'default') if destination is not None else 'omitted'
        value = authored.get(port.name, port.default_value)
        if choice != value:
            builder.diagnostics.append(Diagnostic('native_option', f'{port.name}: {value} -> {choice}'))


def lighting_ports(inputs, model):
    """Read active H3 controls without treating unused sockets as authored tag rows."""
    from ...tags.reach_lighting import LIGHTING_PARAMETERS

    for key in LIGHTING_PARAMETERS:
        source_key = key
        if model == 'car_paint' and key not in {'env_roughness_scale', 'fresnel_curve_steepness'}:
            source_key += '1' if key == 'environment_map_specular_contribution' else '0'
        port = inputs.port(source_key)
        if port is None or port.is_linked:
            continue
        if key != 'env_roughness_scale' and inputs.preferred and port.identifier not in inputs.preferred:
            continue
        yield key, port


def _lighting_controls(inputs, model):
    return {key: list(port.default_value) if port.type == 'RGBA' else port.default_value
            for key, port in lighting_ports(inputs, model)}


def remember_lighting_controls(source):
    """Distinguish subsequent Blender edits from defaults supplied by the H3 preview."""
    import json
    inputs = Inputs(source, category='material_model')
    source['foundry_h3_lighting_controls'] = json.dumps(_lighting_controls(inputs, inputs.get('material_model', '')))


def transfer_lighting(source, target, builder, *, first_load=False):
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
    lighting = upgrade_lighting(values, destination.default_value)
    if (first_load and name(source) == 'foundry_h3.shader' and 'legacy_exponent' in lighting
            and tuple(lighting['normal_color'][:3]) != tuple(lighting['glancing_color'][:3])):
        lighting['exponent'] = lighting['fresnel_curve_steepness'] = lighting['legacy_exponent']
    apply_upgraded_lighting(target, lighting)


def read(material, source, *, source_game='reach'):
    if source_game == 'reach':
        from . import reach
        return reach.read(source)
    i = Inputs(source, category='material_model')
    family = name(source).split('.', 1)[-1]
    if source_game == 'halo3odst' and family == 'shader_black':
        return MaterialDescription(source_game, name(source), base_color=BLACK, specular_intensity=0.)
    if family not in {'shader', 'shader_custom', 'shader_glass', 'shader_decal', 'shader_foliage', 'shader_halogram', 'shader_skin'} and not (
            source_game in H3_GAMES and family == 'shader_cortana'):
        raise UnsupportedMaterial(f'{family} needs a specialised conversion')
    d = MaterialDescription(source_game, name(source), two_sided=bool(i.constant('material is two-sided', False)))
    from . import halo3
    _lighting(i, d)
    halo3.read(i, d, family)
    lighting_note(d)
    return d


def _lighting(i, d):
    source_game = d.source_game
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
    env = i.constant('environment_mapping', 'none')
    if env not in {'none', ''}:
        if i.linked('environment_map.rgb'):
            d.reflection = i.get('environment_map.rgb')
        else:
            d.diagnostics.append(Diagnostic('global_reflection', 'Engine-provided environment reflection has no authored cubemap; the destination uses its own lighting'))
        d.reflection_color = i.constant('env_tint_color', WHITE)
        d.reflection_intensity = float(i.constant('environment_map_specular_contribution' + ('1' if primary_lobe else ''), 0.))
        if source_game in H3_GAMES:
            d.extensions['cubemap_specular_coefficient'] = (
                float(i.constant('specular_coefficient1', 1.)) if primary_lobe else d.specular_intensity)


def plan(description, project=None, *, target_game='reach'):
    glass = description.family == 'glass' and target_game == 'reach' and description.emission is None and not description.alpha_test
    notes = list(description.diagnostics)
    if glass and description.source_game == 'halo2' and not isinstance(description.specular_mask, (float, int)):
        # The dedicated Reach glass group has no specular texture sampler.
        glass = False
        notes.append(Diagnostic('glass_mask',
            'A blended Reach shader preserves the Halo 2 glass specular map independently of opacity'))
    if glass and description.source_game in MATERIAL_GAMES:
        glass = False
        notes.append(Diagnostic('glass_mask',
            'The regular Reach shader keeps glass opacity, specular strength and gloss in separate samplers'))
    template = PREFIXES[target_game] + ('shader_glass' if glass else 'shader')
    return ConversionPlan(target_game, template, description, notes)


def write(plan, builder):
    d = plan.description
    target = new_group(builder, plan.target_game, plan.template)
    bake_note(plan)
    def set(key, value):
        set_value(builder, target, key, value)
    glass = plan.template.endswith('shader_glass')
    from_reach = d.source_game == 'reach' and plan.target_game in H3_GAMES
    from_material = d.source_game in MATERIAL_GAMES
    h2 = d.extensions.get('halo2', {})
    diffuse_mask = 'layer_maps' in h2
    layers = h2.get('layer_maps') or h2.get('albedo_layers')
    emission = d.emission
    if from_material and d.family == 'unlit':
        emission = d.base_color if emission is None else expr('ADD_COLOR', d.base_color, emission)
    set('albedo', 'map' if glass else 'default')
    set('bump_mapping', 'standard')
    set('alpha_test', 'simple' if d.alpha_test else 'none')
    set('blend_mode', d.blend_mode)
    set('material_model', 'two_lobe_phong')
    set('specular_mask', 'specular_mask_from_diffuse' if diffuse_mask else 'specular_mask_from_texture')
    set('self_illumination', 'simple' if emission is not None else 'off')
    set('environment_mapping', 'per_pixel' if d.reflection is not None else 'none')
    set('material is two-sided', d.two_sided)
    set('albedo_color', WHITE)
    set('albedo_color_alpha', 1.)
    set('diffuse_contribution', 0. if d.family == 'unlit' else 1.)
    set('diffuse_coefficient', 0. if d.family == 'unlit' else 1.)
    if from_material:
        from .halo4_to_gen3 import lighting
        material_alphas = lighting(plan, builder, target)
    change = d.extensions.get('change_color')
    if layers:
        # These albedo options implement the H2 base/detail product directly.
        # Only some H2 templates use the alpha product for specular as well.
        base, base_alpha, detail_color, detail_alpha = layers
    elif from_material and 'h4_albedo' in d.extensions:
        base, detail_color = d.extensions['h4_albedo']
        if change:
            base = d.extensions['h4_uncolored']
        base_alpha, detail_alpha = material_alphas
    elif from_reach and 'reach_albedo' in d.extensions and not d.extensions.get('h3_from_diffuse'):
        # Halo 3 computes metallic highlights from the unscaled albedo.
        # Applying diffuse in the bitmap makes those highlights black at zero.
        original, albedo_layers = d.extensions['reach_albedo']
        base, detail_color = albedo_layers or (original, NEUTRAL_DETAIL)
        if change:
            base = d.extensions['reach_uncolored']
        if d.family != 'unlit':
            set('diffuse_coefficient', d.extensions['reach_diffuse'])
        base_alpha, detail_alpha = d.opacity, 1.
    else:
        base, base_alpha = change['base'] if change else d.base_color, d.opacity
        detail_color, detail_alpha = NEUTRAL_DETAIL, 1.
    if from_reach and 'reach_blend' in d.extensions:
        base_alpha = d.extensions['reach_blend']
    bind(builder, target, 'base_map.rgb', base, base_alpha, color=True, usage='Diffuse Map', alpha_name='base_map.a')
    if change:
        set('albedo', change['mode'])
        bind(builder, target, 'change_color_map.rgb', change['mask'], change['alpha'], alpha_name='change_color_map.a')
        if d.source_game == 'halo2':
            plan.diagnostics.append(Diagnostic('h2_change_color',
                'Halo 2 mixes change color in encoded RGB. The destination blends in linear RGB, which can change soft mask edges'))
        for key, color in zip(('Primary Color', 'Secondary Color', 'Tertiary Color', 'Quaternary Color'), change['colors']):
            if d.source_game == 'halo2' and not hasattr(color, 'is_output'):
                color = tuple(max(0., component) ** 2.2 for component in color[:3]) + (1.,)
            set(key, color)
            if from_reach or from_material or d.source_game == 'halo2' or (d.source_game == 'halo1' and hasattr(color, 'is_output')):
                # Some groups have separate preview and export inputs. A
                # constant on the latter would override the object attribute.
                set(key.split()[0].lower() + '_change_color', color)
    bind(builder, target, 'detail_map.rgb', detail_color, detail_alpha, color=True, usage='Detail Map', alpha_name='detail_map.a')
    normal = d.normal
    if d.normal_convention == 'OPENGL':
        normal = expr('COMBINE', channel(normal), expr('SUBTRACT', 1., channel(normal, 1)), channel(normal, 2))
    bump = bind(builder, target, 'bump_map', normal, usage='ZBrush Bump Map (from Bump Map)')
    if from_reach or from_material:
        set('bump_map.rgb', bump.outputs['Color'])
        set('bump_map.a', bump.outputs['Alpha'])
    detail = d.extensions.get('detail_normal')
    if detail is not None:
        if d.extensions.get('detail_normal_convention', d.normal_convention) == 'OPENGL':
            detail = expr('COMBINE', channel(detail), expr('SUBTRACT', 1., channel(detail, 1)), channel(detail, 2))
        set_value(builder, target, 'bump_mapping', 'detail', required=True)
        sample = bind(builder, target, 'bump_detail_map', detail, usage='ZBrush Bump Map (from Bump Map)',
                      alpha=1., alpha_name='bump_detail_map.a' if target.inputs.get('bump_detail_map.a') is not None else None)
        if from_reach or from_material:
            set('bump_detail_map.rgb', sample.outputs['Color'])
        plan.diagnostics.append(Diagnostic('detail_normal_response',
            'Detail normals retain their own bitmap and UV tiling; blending and distance fade use destination-game rules'))
    # Reach exports the RGB sampler socket. Linking alpha alone leaves the
    # parameter unset and the engine uses its all-white default mask.
    if not diffuse_mask and not glass and not from_material:
        highlight = d.specular_mask
        if (d.source_game == 'halo2' and d.reflection is not None
                and d.reflection_mask is not None and d.reflection_mask != highlight):
            highlight = d.reflection_mask
            plan.diagnostics.append(Diagnostic('h2_shared_mask',
                'The destination uses the dedicated environment mask for both cubemap reflections and direct highlights'))
        mask = builder.bitmap(highlight, 'specular_mask_texture', highlight)
        set('specular_mask_texture.rgb', mask.outputs['Color'])
        set('specular_mask_texture.a', mask.outputs['Alpha'])
    if d.alpha_test:
        cutout = d.extensions.get('reach_cutout', d.opacity)
        if abs(d.alpha_threshold - .5) > 1e-5:
            if from_material:
                # Move the clip boundary into the independent alpha-test map
                # without changing the continuous opacity on the base sampler.
                cutout = expr('ADD', cutout, .5 - d.alpha_threshold)
            else:
                plan.diagnostics.append(Diagnostic('alpha_threshold', 'The destination uses its fixed alpha-test threshold'))
        alpha = builder.bitmap(WHITE, 'alpha_test_map', cutout)
        set('alpha_test_map.rgb', alpha.outputs['Color'])
        set('alpha_test_map.a', alpha.outputs['Alpha'])
    if not from_material:
        _write_lighting(plan, builder, target, from_reach, glass)
    if emission is not None:
        tint, brightness = WHITE, 1.
        h2_emission = h2.get('emission_maps')
        three_channel = h2.get('three_channel')
        if three_channel:
            # All three engines support independent RGB masks with per-layer
            # tint and strength. Avoid clipping overlapping colors in a bake.
            set('self_illumination', '3_channel_self_illum')
            packed, colors = three_channel
            bind(builder, target, 'self_illum_map.rgb', packed, 1., usage='Material Map')
            intensity = max(1., *(max(rgb[:3]) for rgb in colors))
            for key, rgb in zip(('channel_a', 'channel_b', 'channel_c'), colors):
                set(key, tuple(c / intensity for c in rgb[:3]) + (1.,))
                set(key + '_alpha', 1.)
            set('self_illum_intensity', intensity)
            plan.diagnostics.append(Diagnostic('h2_illumination',
                'The destination sums three illumination channels in linear RGB. Overlapping tints can be dimmer than in Halo 2'))
            return target
        if h2_emission:
            emission, tint, illum_detail = h2_emission
            # The destination color parameter is normalized. Preserve HDR
            # tint through its independent scalar intensity.
            brightness = max(1., *tint[:3])
            tint = tuple(component / brightness for component in tint[:3]) + (1.,)
            if illum_detail is not None:
                set('self_illumination', 'illum_detail')
                bind(builder, target, 'self_illum_detail_map.rgb', illum_detail, 1., color=True, usage='Detail Map')
        if d.source_game == 'halo1' and 'emission_from_base' in d.extensions:
            set('self_illumination', 'self_illum_times_diffuse')
            set('primary_change_color_blend', 0.)
            emission = d.extensions['emission_from_base']
        if d.source_game == 'halo3odst' or from_reach or from_material:
            # Native transfers keep the original controls. A flattened room
            # or palette effect can exceed one after combining glow layers.
            # Move that gain to the tag scalar before writing an 8-bit map.
            emission = builder.signal(emission)
            peak = float(builder.baker.evaluate(emission, resample=True)[0].max())
            if peak > 1.:
                brightness = peak
                emission = mul(emission, 1. / peak)
        mask = d.extensions.get('emission_mask')
        if mask:
            emission, tint = mask
        bind(builder, target, 'self_illum_map.rgb', emission, 1., color=not mask, usage='Self-Illum Map')
        set('self_illum_color', tint)
        set('self_illum_intensity', brightness)
    return target


def _write_lighting(plan, builder, target, from_reach, glass):
    d = plan.description
    def set(key, value):
        set_value(builder, target, key, value)
    normal_color, glancing_color = d.specular_color, d.glancing_specular_color
    gamma = d.extensions.get('specular_tint_gamma')
    if d.source_game == 'halo2' and gamma:
        normal_color, glancing_color = (tuple(max(0., c) ** gamma for c in tint[:3]) + (1.,)
                                        for tint in (normal_color, glancing_color))
    for key in ('specular_color', 'specular_color_by_angle', 'normal_specular_color', 'normal_specular_tint', 'specular_tint'):
        set(key, normal_color)
    for key in ('glancing_specular_color', 'glancing_specular_tint'):
        set(key, glancing_color)
    intensity = d.specular_intensity
    if glass:
        intensity *= scalar(builder, d.specular_mask, plan, 'Glass specular mask')
    if d.source_game == 'halo2' and d.reflection is not None and not intensity:
        # H3 and ODST multiply the cubemap by specular_coefficient too.
        # Disable the direct lobes separately on reflection-only templates.
        set('specular_coefficient', 1.)
        set('analytical_specular_contribution', 0.)
        set('area_specular_contribution', 0.)
    else:
        set('specular_coefficient', 0. if d.family == 'unlit' else intensity)
    gain = 1.
    phong = from_reach and d.extensions.get('reach_material_model') == 'two_lobe_phong'
    cook = d.extensions.get('reach_roughness') if from_reach and not phong else None
    if cook is not None:
        set('fresnel_color', glancing_color)
        set('albedo_blend', d.extensions.get('reach_metal', 0.))
        if isinstance(cook, (int, float)):
            set('material_model', 'cook_torrance')
            set('use_material_texture', False)
            set('roughness', cook)
        else:
            # The semantic reader has already combined the material's
            # specular multiplier and any other masks in specular_mask.
            from .reach_to_h3 import pbr
            gain = pbr(builder, target, intensity, cook, normal_color)
    else:
        power = max(scalar(builder, d.specular_power, plan, 'Specular power'), 1e-6)
        for key in ('normal_specular_power', 'glancing_specular_power', 'specular_power'):
            set(key, power)
        roughness = min(1., (2. / (power + 2.)) ** .5)
        for key in ('point_light_roughness', 'roughness'):
            set(key, roughness)
    if from_reach:
        from math import pi
        if phong:
            set('albedo_specular_tint_blend', d.extensions.get('reach_metal', 0.))
            if 'reach_wide_roughness' in d.extensions:
                from .reach_to_h3 import phong_power
                wide = scalar(builder, d.extensions['reach_wide_roughness'], plan, 'Wide roughness')
                set('glancing_specular_power', phong_power(wide))
        lighting = d.extensions.get('specular_lighting', {})
        set('analytical_specular_contribution', gain * scalar(builder, lighting.get('point', .1), plan, 'Point contribution'))
        set('area_specular_contribution', gain * pi * scalar(builder, lighting.get('wide', 0.), plan, 'Area contribution'))
        if d.extensions.get('reach_environment_mapping') == 'dynamic':
            set('environment_mapping', 'dynamic')
            set('env_tint_color', d.reflection_color)
            set('environment_map_specular_contribution', gain * d.reflection_intensity)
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
        set('point_light_roughness', roughness)
        set('environment_map_specular_contribution', 0. if d.reflection is None else d.reflection_intensity)
        set('roughness', roughness)
    if d.reflection is not None:
        reflection = builder.cubemap(d.reflection)
        if reflection is not None:
            set('environment_map.rgb', reflection.outputs['Color'])
        set('env_tint_color', d.reflection_color)
        set('environment_map_specular_contribution', gain * d.reflection_intensity)
    if plan.target_game == 'reach' and not glass:
        # These are already Reach units. Mark fresh semantic and fallback graphs
        # for the same versioned angle writer used by native H3 conversions.
        from ...tags.reach_lighting import apply_upgraded_lighting
        apply_upgraded_lighting(target, dict(
            normal_color=normal_color, glancing_color=glancing_color,
            diffuse_coefficient=0. if d.family == 'unlit' else 1.,
            exponent=5., roughness=roughness, analytical_roughness=roughness,
            glancing_roughness=roughness,
            analytical_specular_contribution=target.inputs['point_specular_contribution'].default_value,
            area_specular_contribution=target.inputs['wide_specular_contribution'].default_value,
            environment_map_specular_contribution=0. if d.reflection is None else d.reflection_intensity,
            specular_coefficient=1., normal_specular_power=power, glancing_specular_power=power,
        ))
