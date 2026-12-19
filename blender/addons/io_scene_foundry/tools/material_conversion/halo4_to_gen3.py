"""Translate Halo 4 and H2A MP material masks and gloss to Gen3 samplers."""
from ..material_bitmap_mapping import _uv_transform, texture_sources
from .common import WHITE, bind, mul, scalar, set_value
from .model import Diagnostic, expression as expr


def _separate_uv(d, builder):
    if 'h4_albedo' not in d.extensions or 'h4_spec_without_detail' not in d.extensions:
        return False
    sources = texture_sources(*(builder.signal(v) for v in d.extensions['h4_albedo']))
    return len({_uv_transform(tex)[0] for tex in sources}) > 1


def _fit_gain(plan, builder, mask, intensity, environment):
    # Gen3's contribution sockets stop at one. Use any available headroom
    # in the shared mask before limiting either light contribution.
    gain = max(intensity, environment)
    pbr = 'h2a_roughness' in plan.description.extensions
    if gain > 1. or (pbr and gain > 0.):
        peak = float(builder.baker.evaluate(builder.signal(mask), resample=True)[0].max())
        scale = max(1., min(gain, 1. / max(peak, 1e-6)))
        # H2A MP dielectrics default to .04 ** 2.2. At this strength every
        # 8-bit mask texel rounds to zero. Store the gain on the lights and
        # preserve the cavity pattern in the full range of the texture.
        if pbr and 0. < peak < 1. / 255.:
            scale = 1. / peak
        if scale < gain:
            plan.diagnostics.append(Diagnostic('h4_specular_range',
                'Specular or reflection gain exceeds the available mask and light contribution range'))
        if scale > 1.:
            mask = expr('MULTIPLY', mask, scale)
        intensity = min(1., intensity / scale)
        environment = min(1., environment / scale)
    return mask, intensity, environment


def _mask(plan, builder, target, intensity):
    d = plan.description
    highlight = d.specular_mask
    base_alpha, detail_alpha = d.opacity, 1.
    split = False
    detail_gain = 1.
    if _separate_uv(d, builder):
        plan.diagnostics.append(Diagnostic('h4_detail_uv',
            'The Blender detail sampler retains its second UV set and tiling. Gen3 shaders use the base UV set in-game, so a different UV layout needs a mesh bake'))
        factor = d.extensions['h4_detail_mask']
        if factor != 1.:
            highlight = expr('MULTIPLY', d.extensions['h4_spec_without_detail'], d.opacity)
            split = d.blend_mode == 'opaque' and not d.extensions.get('change_color')
            if not split:
                # Preserve independent opacity on blended materials.
                highlight = expr('MULTIPLY', highlight, scalar(builder, factor, plan, 'Secondary UV detail specular gain'))
            elif d.reflection is not None:
                detail_gain = float(builder.baker.evaluate(builder.signal(factor), resample=True)[0].mean())
    environment = 0.
    if d.reflection is not None:
        cube = builder.cubemap(d.reflection)
        if cube is not None:
            set_value(builder, target, 'environment_map.rgb', cube.outputs['Color'], required=True)
            set_value(builder, target, 'env_tint_color', d.reflection_color)
            environment = d.reflection_intensity
            endpoints = d.extensions.get('reflection_fresnel_endpoints')
            if endpoints and endpoints != (1., 1.):
                environment *= sum(endpoints) / 2.
                plan.diagnostics.append(Diagnostic('reflection_fresnel',
                    'Cubemap intensity uses the average of the normal and grazing Fresnel gains'))
            if d.reflection_mask is not None and highlight != d.reflection_mask:
                # Both destinations multiply the cube and direct lobes by one
                # mask. Reflection-only shaders can keep the exact blue map.
                direct = float(builder.baker.evaluate(builder.signal(highlight), resample=True)[0].mean()) * detail_gain
                if not intensity or direct <= 1e-6:
                    intensity = 0.
                    highlight = d.reflection_mask
                    split = False
                else:
                    reflected = builder.baker.evaluate(builder.signal(d.reflection_mask), resample=True)[0].mean()
                    environment *= float(reflected) / direct
                    plan.diagnostics.append(Diagnostic('h4_shared_mask',
                        'Direct highlights and reflections share the specular mask. Cubemap gain uses the relative average of the two source masks'))
    if split and plan.target_game == 'reach':
        highlight = d.extensions['h4_spec_without_detail']
    highlight, intensity, environment = _fit_gain(plan, builder, highlight, intensity, environment)
    if split:
        # Default Gen3 albedo multiplies base.a by detail.a at runtime, so
        # we can keep both UV transforms instead of baking across UV sets.
        detail_alpha = d.extensions['h4_detail_mask']
        if plan.target_game != 'reach':
            set_value(builder, target, 'specular_mask', 'specular_mask_from_diffuse')
            return intensity, environment, (highlight, detail_alpha)
        set_value(builder, target, 'specular_mask', 'specular_mask_mult_diffuse')
    mask = builder.bitmap(highlight, 'specular_mask_texture', highlight)
    set_value(builder, target, 'specular_mask_texture.rgb', mask.outputs['Color'])
    set_value(builder, target, 'specular_mask_texture.a', mask.outputs['Alpha'], required=True)
    if split:
        set_value(builder, target, 'specular_mask_mult_texture.a', mask.outputs['Alpha'], required=True)
    return intensity, environment, (base_alpha, detail_alpha)


def lighting(plan, builder, target):
    d = plan.description
    def set(key, value):
        set_value(builder, target, key, value)
    diffuse = d.extensions['h4_diffuse'] if 'h4_albedo' in d.extensions else 1.
    if d.family == 'unlit':
        diffuse = 0.
    metal = scalar(builder, d.extensions.get('h4_metal', 0.), plan, 'Albedo blend')
    intensity, environment, alphas = _mask(plan, builder, target, 0. if d.family == 'unlit' else d.specular_intensity)
    # Keep direct gain out of the shared coefficient, which also scales
    # reflections in H3 and ODST. Reach stores the contributions separately.
    set('diffuse_coefficient', diffuse)
    set('specular_coefficient', 1. if intensity or environment else 0.)
    set('analytical_specular_contribution', intensity)
    set('area_specular_contribution', 0.)
    set('environment_map_specular_contribution', environment)
    power = builder.signal(d.specular_power)
    if plan.target_game == 'reach':
        from ...tags.reach_lighting import apply_upgraded_lighting
        # Invert Reach Cook's power_roughness_conversion. Only material
        # alpha modulates point roughness, independently of the direct mask.
        set('material_model', 'cook_torrance')
        roughness = expr('POWER', expr('DIVIDE', .27291, expr('MAXIMUM', power, 1e-5)), 1. / 1.3973)
        roughness = builder.signal(expr('MINIMUM', 1., expr('MAXIMUM', 1e-5, roughness)))
        values = builder.baker.evaluate(roughness, resample=True)[0]
        low, high = float(values.min()), float(values.max())
        varying = high - low > 1e-5
        wide = float(values.mean())
        del values
        set('use_material_texture', bool(varying))
        point = wide
        if varying:
            # H2A MP Blinn-Phong can reach power 2048. Values below .01
            # collapse to just a few alpha levels on an 8-bit bitmap. Use
            # Reach's two roughness endpoints to encode the full range.
            if low < .01:
                roughness = expr('DIVIDE', expr('SUBTRACT', roughness, low), high - low)
                black, point = low, high
            else:
                black, point = 0., 1.
            set('material_texture_black_specular_multiplier', 1.)
            set('material_texture_black_roughness', black)
            bind(builder, target, 'material_texture.rgb', WHITE, roughness, alpha_name='material_texture.a')
        apply_upgraded_lighting(target, dict(
            normal_color=d.specular_color, glancing_color=d.glancing_specular_color, exponent=5.,
            diffuse_coefficient=diffuse, specular_coefficient=1., albedo_blend=metal,
            roughness=wide, analytical_roughness=point,
            analytical_specular_contribution=intensity, area_specular_contribution=0.,
            environment_map_specular_contribution=environment,
        ))
        return alphas
    tint = d.extensions.get('h3_spec_tint')
    values = builder.baker.evaluate(power, resample=True)[0]
    varying = values.max() - values.min() > 1e-5
    if varying or tint is not None:
        # Simple lights read the scalar roughness even in the PBR maps
        # model. Invert get_material_cook_torrance_pbr_maps_specular_power
        # separately from the Beckmann distribution sampled below.
        set('roughness', min(1., float(((.27291 / values.clip(min=1e-5)) ** (1. / 2.1973)).mean())))
        del values
        # MCC cook_torrance_pbr_maps reads RG even with this switch off.
        # Enabling it would replace diffuse_coefficient with 1 - red.
        set('material_model', 'cook_torrance_pbr_maps')
        set('use_material_texture', False)
        set('albedo_blend', metal)
        set('fresnel_color', WHITE)
        set('specular_tint', d.specular_color)
        roughness = expr('SQRT', expr('DIVIDE', 2., expr('ADD', power, 2.)))
        packed = expr('COMBINE', 1., roughness, 0.)
        bind(builder, target, 'material_texture.rgb', packed, 1., alpha_name='material_texture.a')
        # cook_torrance_fx samples tint at the raw mesh UV, ignoring an
        # exported transform. Fold tiling and translation into this map.
        rgb = mul(tint, d.specular_color) if tint is not None else d.specular_color
        sample = builder.baker.bake(builder.signal(rgb), 'spec_tint_map', 1., color=True,
                                    resample=True, uv_scale=(1., 1.))
        set('spec_tint_map.rgb', sample.outputs['Color'])
        set('spec_tint_map.a', sample.outputs['Alpha'])
    else:
        set('albedo_specular_tint_blend', metal)
        set('normal_specular_tint', d.specular_color)
        set('glancing_specular_tint', d.glancing_specular_color)
        set('normal_specular_power', float(values.mean()))
        set('glancing_specular_power', float(values.mean()))
    return alphas
