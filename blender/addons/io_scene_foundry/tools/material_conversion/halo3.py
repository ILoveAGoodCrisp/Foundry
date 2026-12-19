"""Halo 3 and ODST bitmap semantics for destinations without compatible render methods.

The H3EK tags/shaders *_fx.hlsl_include files define these channel layouts.
In particular, albedo alpha has already been processed when the specular
mask pass reads it. The alpha test has a separate sampler.
"""
import json
import re

from .common import BLACK, WHITE, NORMAL, NEUTRAL_DETAIL, channel, mix, mul, name, require_option
from .model import Diagnostic, UnsupportedMaterial, expression as expr


DETAIL_GAIN = 2. ** 2.2


def _imported_function(port):
    if port is None or not port.is_linked:
        return None
    function = port.links[0].from_node
    if function.type == 'GROUP' and function.node_tree and function.node_tree.get('foundry_shader_function'):
        return function


def _function_value(port):
    """Only read endpoint controls created by the native tag importer."""
    function = _imported_function(port)
    if function is None:
        return None
    for node in function.node_tree.nodes:
        if (node.type != 'GROUP' or not node.node_tree
                or not re.fullmatch(r'Function - [234]-(?:float|color)(?:\.\d+)?', node.node_tree.name)):
            continue
        stops = [p.default_value for p in list(node.inputs)[1:] if p.type == port.type and not p.is_linked]
        if len(stops) < 2:
            continue
        if port.type == 'RGBA':
            return max(map(tuple, stops), key=lambda rgb: sum(rgb[:3]))
        return max(stops) if port.name.startswith(('self_illum', 'si_intensity', 'siIntensity', 'si_amount', 'channel_', 'meter_', 'detail_fade_')) else stops[0]


def _static_sampler(builder, sample, *, screen=False):
    from ..material_bitmap_mapping import _check_static_transform, _is_texture_tiling
    from .graph import put
    vector = sample.inputs['Vector']
    if not vector.is_linked:
        return
    mapping = vector.links[0].from_node
    address = None
    if (mapping.type == 'GROUP' and mapping.node_tree and 'foundry_address_modes' in sample
            and tuple(mapping.node_tree.get('foundry_address_modes', ())) == tuple(sample['foundry_address_modes'])):
        address = mapping
        vector = mapping.inputs['Vector']
        if not vector.is_linked:
            return
        mapping = vector.links[0].from_node
    def helper(node):
        if node and node.type == 'GROUP' and node.node_tree:
            return node.node_tree.get('foundry_resource_name', '')

    unwarped = False
    if helper(mapping) == 'srf_energy_sword vector [H2AMP]' and mapping.inputs['color_map_uv'].is_linked:
        vector = mapping.inputs['color_map_uv']
        mapping = vector.links[0].from_node
        unwarped = True
    if mapping.type == 'VECT_MATH' and mapping.operation == 'ADD' and mapping.inputs[1].is_linked:
        warp = mapping.inputs[1].links[0].from_node
        if warp.type == 'VECT_MATH' and warp.operation == 'SCALE' and warp.inputs[0].is_linked:
            warp = warp.inputs[0].links[0].from_node
        if helper(warp) in {'srf_ca_color_warp [vector]', 'srf_energy_sword vector [H2AMP]',
                            'srf_ca_skybox_6texcombine texture_vector'}:
            unwarped = True
            vector = mapping.inputs[0]
            mapping = vector.links[0].from_node if vector.is_linked else None
            if mapping is None:
                return
            builder.diagnostics.append(Diagnostic('h4_warp', 'Color and glow use unwarped UVs'))
    tiling = _is_texture_tiling(mapping)
    inputs = {}
    if tiling:
        vector = mapping.inputs['Vector']
        for port in mapping.inputs:
            if port.name != 'Vector' and port.is_linked:
                value = _function_value(port)
                if value is None:
                    return
                inputs[port.name] = value
    uv = vector.links[0].from_node if vector.is_linked else None
    projected = None
    if helper(uv) == 'srf_pbr_ca_terrain_macrocolor_paintrough_world - vector':
        projected = builder.tree.nodes.new('ShaderNodeUVMap').outputs['UV']
        builder.diagnostics.append(Diagnostic('h2a_projection', 'World projection uses static mesh UVs'))
    elif helper(uv) == 'srf_ca_skybox_6texcombine UV controls':
        projected = uv.inputs['UV0']
    elif (uv and uv.type == 'VECT_MATH' and uv.operation == 'ADD' and uv.inputs[1].is_linked
          and helper(uv.inputs[1].links[0].from_node) == 'srf_energy_sword vector [H2AMP]'):
        projected = uv.inputs[0]
    elif screen and uv is not None and uv.type in {'COMBXYZ', 'VECT_MATH'}:
        # Screen-space UVs depend on the camera. Keep any authored tiling.
        projected = builder.tree.nodes.new('ShaderNodeUVMap').outputs['UV']
    elif (uv is not None and uv.type == 'GROUP' and uv.node_tree
            and uv.node_tree.name.startswith('.ODST window intersection')):
        projected = uv.inputs.get('UV')
    elif (uv is not None and uv.type == 'GROUP' and uv.node_tree
            and re.fullmatch(r'Texture Rotate(?:\.\d+)?', uv.node_tree.name)
            and _imported_function(uv.inputs.get('Angle')) is not None):
        # H3 repurposes scale X as the angle and translation as the pivot.
        # Neither is a scale or offset in the static destination sampler.
        _check_static_transform(uv)
        projected = uv.inputs.get('Vector')
        builder.diagnostics.append(Diagnostic('h3_rotation', f'{sample.image.name} uses unrotated UVs'))
    elif uv is not None and (uv.get('h3_parallax_vector') or (
            uv.type == 'GROUP' and uv.node_tree and uv.node_tree.name.startswith('.Reach parallax vector'))):
        projected = uv.inputs.get('UV')
    elif uv is not None and uv.type == 'VECT_MATH' and uv.label == 'Reach source warp':
        projected = uv.inputs[0]
        builder.diagnostics.append(Diagnostic('reach_warp', 'Static maps use unwarped UVs'))
    elif uv is not None and uv.type == 'GROUP' and uv.node_tree and uv.node_tree.name.startswith('foundry_h3.shader_halogram - warp'):
        projected = uv.inputs.get('texcoords')
        builder.diagnostics.append(Diagnostic('h3_warp', 'Static hologram maps use unwarped UVs'))
    if not inputs and projected is None and not unwarped:
        return
    # A sequence driver may already have been resolved to a specific frame.
    frame = builder.texture_overrides.get(sample, sample)
    _check_static_transform(frame)
    _check_static_transform(mapping)
    if projected is not None:
        vector = projected
    if not vector.is_output and not vector.is_linked:
        return
    coord = vector if vector.is_output else vector.links[0].from_socket
    if tiling:
        static = builder.tree.nodes.new('ShaderNodeGroup')
        static.node_tree = mapping.node_tree
        for port in mapping.inputs:
            if port.name != 'Vector' and hasattr(port, 'default_value'):
                put(builder.tree, static.inputs[port.name], inputs.get(port.name, port.default_value))
        put(builder.tree, static.inputs['Vector'], coord)
        coord = static.outputs['Vector']
    if address:
        static = builder.tree.nodes.new('ShaderNodeGroup')
        static.node_tree = address.node_tree
        put(builder.tree, static.inputs['Vector'], coord)
        coord = static.outputs[0]
    texture = builder.tree.nodes.new('ShaderNodeTexImage')
    texture.image = frame.image
    texture.extension = sample.extension
    texture.interpolation = sample.interpolation
    texture.projection = sample.projection
    if 'foundry_address_modes' in sample:
        texture['foundry_address_modes'] = list(sample['foundry_address_modes'])
    put(builder.tree, texture.inputs['Vector'], coord)
    builder.texture_overrides[sample] = texture
    if inputs:
        builder.diagnostics.append(Diagnostic('h3_static_tiling',
            f'{sample.image.name} uses the first authored UV endpoints {inputs}'))


def static_inputs(source, builder):
    """Take a static snapshot of recognized H3 functions without editing source links."""
    from ..shader_nodes import connected_nodes
    from ..material_bitmap_mapping import _check_static_transform
    from .graph import prepare_sequences, put

    prepare_sequences(builder, 'h3_sequence')
    template = name(source)
    for node in list(connected_nodes(builder.tree)):
        if node.type == 'TEX_IMAGE' and node.image:
            _static_sampler(builder, node, screen=template.endswith('.shader_screen'))
    values = {}
    for port in source.inputs:
        value = _function_value(port)
        if value is not None:
            values[port.name] = value
    if values:
        builder.diagnostics.append(Diagnostic('h3_animation',
            'Static shader functions use the brightest color, glow and detail fade endpoints or first scalar endpoint. '
            + ', '.join(values)))
    if template.startswith('foundry_h3odst.'):
        from . import halo3_odst
        halo3_odst.static_inputs(source, builder, values)
    elif template.startswith('foundry_reach.'):
        from . import reach
        reach.static_inputs(source, builder, values)
    elif source.node_tree.get('foundry_material_game') in {'halo4', 'halo2a'} or template.startswith('srf_'):
        from . import halo4_source
        halo4_source.static_inputs(source, builder, values)
    blend = source.inputs.get('blend_mode')
    if (builder.game == 'halo2' and blend is not None
            and blend.default_value in {'multiply', 'double_multiply', 'pre_multiplied_alpha'}):
        values['blend_mode'] = 'alpha_blend'
        builder.diagnostics.append(Diagnostic('h3_blend',
            f'Halo 2 approximates {blend.default_value} with alpha blending. Color and coverage are retained, '
            'but compositing against the background differs'))
    parallax = source.inputs.get('parallax')
    if parallax and parallax.default_value in {'simple', 'simple_detail', 'interpolated'}:
        values['parallax'] = 'off'
        builder.diagnostics.append(Diagnostic('h3_parallax', 'Static maps preserve their UVs without parallax displacement'))
    env = source.inputs.get('environment_mapping')
    if env and env.default_value.startswith('from_flat_'):
        # The H3 flat projection uses a view vector and an optional helper
        # alpha sampler. Only a real cube can be used by a standard surface.
        flat = source.inputs.get('flat_environment_map.rgb')
        if flat and flat.is_linked and flat.links[0].from_node.type == 'TEX_ENVIRONMENT':
            values['environment_map.rgb'] = flat.links[0].from_socket
            values['environment_mapping'] = 'per_pixel'
        else:
            values['environment_mapping'] = 'none'
        values.update({'flat_environment_map.rgb': BLACK, 'flat_environment_map.a': 1.})
        builder.diagnostics.append(Diagnostic('h3_flat_projection', 'Flat environment projection is omitted. Only cube images are retained'))
    if source.get('h3_cortana_detail_texture'):
        from ...tags.halo3_specialized_io import source_detail_texture
        detail = source_detail_texture(source)
        if detail is not None:
            values['detail_map.rgb'] = detail.outputs['Color']
            values['detail_map.a'] = detail.outputs['Alpha']
        for port in source.inputs:
            if port.name.startswith(('scanline_map.', 'fade_gradient_map.', 'fade_noise_map.')):
                values[port.name] = WHITE if port.type == 'RGBA' else 1.
    if not values:
        return source
    _check_static_transform(source)
    snapshot = builder.tree.nodes.new('ShaderNodeGroup')
    snapshot.node_tree = source.node_tree
    for key in ('foundry_h3_preview_options', 'foundry_material_blend_mode', 'foundry_preview_blend_mode'):
        if key in source:
            snapshot[key] = source[key]
    for original, copy in zip(source.inputs, snapshot.inputs):
        if original.name in values:
            put(builder.tree, copy, values[original.name])
        elif original.is_linked:
            put(builder.tree, copy, original.links[0].from_socket)
        elif hasattr(original, 'default_value'):
            put(builder.tree, copy, original.default_value)
    return snapshot


def _saturate(value):
    return expr('MAXIMUM', 0., expr('MINIMUM', value, 1.))


def _lerp(a, b, weight):
    return expr('ADD', a, expr('MULTIPLY', expr('SUBTRACT', b, a), weight))


def _alias(i, key, alternative):
    """ODST exposes a legacy preview control and a tag control for one input."""
    if i.linked(key) or i.port(alternative) is None:
        return key
    if i.linked(alternative) or i.port(key) is None:
        return alternative
    # The unused change-color socket defaults to transparent black. A manually
    # authored tint on that socket still counts when the preview is untouched.
    if (alternative.endswith('_change_color') and i.get(key) == WHITE
            and i.get(alternative) != (0., 0., 0., 0.)):
        return alternative
    return key


def detail_normal(i, bump):
    """Return the XY offset encoded about 0.5. H3 adds both layers before normalizing."""
    if bump not in {'detail', 'detail_masked', 'detail_plus_detail_masked', 'detail_unorm'}:
        return None
    detail = i.get(_alias(i, 'bump_detail_map', 'bump_detail_map.rgb'), NORMAL)
    strength = i.get('bump_detail_coefficient', 1.)
    second = None
    if bump in {'detail_masked', 'detail_plus_detail_masked'}:
        mask = channel(i.get('bump_detail_mask_map', WHITE))
        if bump == 'detail_masked':
            if i.constant('invert_mask', False):
                mask = expr('SUBTRACT', 1., mask)
            strength = expr('MULTIPLY', mask, strength)
        else:
            second = i.get('bump_detail_masked_map', NORMAL)
            second_strength = expr('MULTIPLY', mask, i.get('bump_detail_masked_coefficient', 1.))
    if second is None and strength == 1.:
        return detail

    def component(index):
        delta = expr('MULTIPLY', expr('SUBTRACT', channel(detail, index), .5), strength)
        if second is not None:
            extra = expr('MULTIPLY', expr('SUBTRACT', channel(second, index), .5), second_strength)
            delta = expr('ADD', delta, extra)
        return expr('ADD', .5, delta)

    return expr('COMBINE', component(0), component(1), channel(detail, 2))


def _change_colors(i, d, albedo, base):
    from .halo1 import OBJECT_CHANGE_COLORS, _object_color
    count = 4 if albedo == 'four_change_color' else 2
    mask = i.get('change_color_map.rgb', BLACK)
    alpha = i.get('change_color_map.a', 0.) if count == 4 else 0.
    colors = [WHITE] * 4
    runtime = []
    tinted = base
    for slot, key in enumerate(OBJECT_CHANGE_COLORS[:count]):
        key = _alias(i, key, key.split()[0].lower() + '_change_color')
        value = i.get(key, WHITE)
        if _object_color(value):
            colors[slot] = value.node.inputs[7].links[0].from_socket if value.node.type == 'MIX' else value
            runtime.append(slot)
        else:
            colors[slot] = i.constant(key, WHITE)
            if colors[slot] != WHITE:
                # Independent multiplicative layers, even when the masks overlap.
                weight = alpha if slot == 3 else channel(mask, slot)
                tinted = mul(tinted, mix(WHITE, colors[slot], weight))
    d.extensions['change_color'] = dict(mask=mask, alpha=alpha, mode=albedo, count=count,
        base=base, runtime_slots=tuple(runtime), colors=tuple(colors), multiply_layers=True)
    return tinted


def _albedo(i, d, mode):
    base = i.get('base_map.rgb', WHITE)
    alpha = i.get('base_map.a', 1.)
    tint = i.get('albedo_color', WHITE)
    tint_alpha = i.get('albedo_color_alpha', 1.)
    if mode == 'constant_color':
        return tint, tint_alpha
    if mode == 'waterfall':
        # albedo_custom.fx multiplies the three scrolling colors but adds
        # their alphas, with independent weights for froth and the base.
        rgb = i.get('waterfall_base_mask.rgb', WHITE)
        froth = 0.
        for layer in range(3):
            rgb = mul(rgb, i.get(f'waterfall_layer{layer}.rgb', WHITE))
            froth = expr('ADD', froth, i.get(f'waterfall_layer{layer}.a', 1.))
        opacity = expr('MULTIPLY', i.get('transparency_frothy_weight', 1.), froth)
        weight = expr('MULTIPLY', i.get('transparency_base_weight', 1.), i.get('waterfall_base_mask.a', 1.))
        return rgb, _saturate(expr('ADD', expr('ADD', opacity, weight), i.get('transparency_bias', 0.)))
    if mode in {'custom_cube', 'two_color'}:
        # The normal-directed lookup has no mesh-independent UV equivalent.
        key = 'custom_cube.rgb' if mode == 'custom_cube' else 'blend_map.rgb'
        cube = i.get(key, WHITE)
        if hasattr(cube, 'node') and cube.node.type == 'TEX_ENVIRONMENT':
            from ..material_bitmap_mapping import _to_linear
            import numpy as np
            image = cube.node.image
            pixels = np.empty(len(image.pixels), dtype=np.float32)
            image.pixels.foreach_get(pixels)
            cube = tuple(_to_linear(pixels.reshape(-1, 4)[:, :3], image).mean(axis=0)) + (1.,)
            d.diagnostics.append(Diagnostic('h3_tint_cube', 'Normal-directed albedo uses the mean cube tint'))
        if mode == 'two_color':
            a, b = (expr('MULTIPLY', 2., channel(cube, j)) for j in (1, 2))
            cube = expr('ADD_COLOR', mul(a, tint), mul(b, i.get('albedo_second_color', WHITE)))
            tint_alpha = expr('ADD', expr('MULTIPLY', a, tint_alpha),
                              expr('MULTIPLY', b, i.get('albedo_second_color_alpha', 1.)))
        return mul(base, cube), expr('MULTIPLY', alpha, tint_alpha)

    detail = i.get('detail_map.rgb', NEUTRAL_DETAIL)
    da = i.get('detail_map.a', 1.)
    original = json.loads(i.source.get('foundry_h3_preview_options', '{}')).get('albedo')
    if original == ['texture_from_misc', mode] and i.linked('detail_map.rgb'):
        # The importer exposes the projected color_texture through detail_map
        # when the mesh lacks MCC's secondary coordinates. It is a plain product.
        d.diagnostics.append(Diagnostic('h3_projected', 'Projected color uses the available texture UVs'))
        return mul(base, detail), expr('MULTIPLY', alpha, da)
    if mode in {'detail_blend', 'three_detail_blend', 'two_detail_overlay'}:
        # Blend alpha in parallel with RGB. Base alpha is the interpolation
        # coordinate and is no longer a mask after this step.
        factor = alpha
        if mode != 'two_detail_overlay':
            factor = expr('MULTIPLY', factor, i.get('blend_alpha', 1.))
        if mode == 'three_detail_blend':
            factor = expr('MULTIPLY', 2., factor)
        for layer in range(2, 4 if mode == 'three_detail_blend' else 3):
            weight = _saturate(factor if layer == 2 else expr('SUBTRACT', factor, 1.))
            detail = mix(detail, i.get(f'detail_map{layer}.rgb', NEUTRAL_DETAIL), weight)
            da = _lerp(da, i.get(f'detail_map{layer}.a', 1.), weight)
        if mode == 'two_detail_overlay':
            detail = mul(mul(detail, i.get('detail_map_overlay.rgb', NEUTRAL_DETAIL)), DETAIL_GAIN)
            da = expr('MULTIPLY', da, i.get('detail_map_overlay.a', 1.))
        return mul(mul(base, detail), DETAIL_GAIN), da
    if mode in {'two_detail', 'two_detail_black_point'}:
        detail = mul(mul(detail, i.get('detail_map2.rgb', NEUTRAL_DETAIL)), DETAIL_GAIN)
        da = expr('MULTIPLY', da, i.get('detail_map2.a', 1.))
        if mode == 'two_detail_black_point':
            # utilities.fx apply_black_point(black_point, alpha)
            mid = expr('MULTIPLY', .5, expr('ADD', alpha, 1.))
            slope = expr('DIVIDE', expr('SUBTRACT', da, alpha), expr('SUBTRACT', mid, alpha))
            da = expr('ADD', expr('MULTIPLY', mid, _saturate(slope)), _saturate(expr('SUBTRACT', da, mid)))
        else:
            da = expr('MULTIPLY', alpha, da)
        return mul(mul(base, detail), DETAIL_GAIN), da

    if mode.startswith('chameleon'):
        face = i.get('chameleon_color3', WHITE)
        d.diagnostics.append(Diagnostic('h3_chameleon', 'Chameleon tint uses the face-on color'))
        mask = channel(i.get('chameleon_mask_map.rgb', WHITE))
        if mode == 'chameleon_albedo_masked':
            other = mul(i.get('base_masked_map.rgb', WHITE), i.get('albedo_masked_color', WHITE))
            other_alpha = expr('MULTIPLY', i.get('base_masked_map.a', 1.), i.get('albedo_masked_color_alpha', 1.))
            return (mix(mul(base, tint), mul(other, face), mask),
                    _lerp(expr('MULTIPLY', alpha, tint_alpha), other_alpha, mask))
        base = mul(base, face if mode == 'chameleon' else mix(WHITE, face, mask))
    elif mode == 'color_mask':
        mask = i.get('color_mask_map.rgb', BLACK)
        neutral = i.constant('neutral_gray', WHITE)
        inverse = tuple(1. / v if v else 0. for v in neutral[:3]) + (1.,)
        for index, key in enumerate(('albedo_color', 'albedo_color2', 'albedo_color3')):
            weight = channel(mask, index)
            base = mul(base, mix(WHITE, mul(i.get(key, WHITE), inverse), weight))
            alpha = expr('MULTIPLY', alpha, _lerp(1., i.get(key + '_alpha', 1.), weight))
    elif mode in {'two_change_color', 'four_change_color'}:
        base = _change_colors(i, d, mode, base)
    elif mode == 'default':
        base = mul(base, tint)
        alpha = expr('MULTIPLY', alpha, tint_alpha)
    else:
        raise UnsupportedMaterial(f'Halo 3 albedo {mode} requires a specialized mapping')
    d.extensions['albedo_layers'] = base, detail
    return mul(mul(base, detail), DETAIL_GAIN), expr('MULTIPLY', alpha, da)


def _material(i, d, base):
    """Unpack Cook-Torrance material parameters before writing scalar destination controls."""
    model = i.constant('material_model', 'diffuse_only')
    diffuse = i.get('diffuse_coefficient', 1.)
    pbr = model == 'cook_torrance_pbr_maps'
    if pbr or (model.startswith('cook_torrance') and i.constant('use_material_texture', False)):
        packed = i.get('material_texture.rgb', WHITE)
        spec = channel(packed)
        rough = channel(packed, 1) if pbr else i.bitmap_alpha('material_texture')
        rim = model == 'cook_torrance_rim_fresnel'
        if rim:
            # The rim pass multiplies the authored parameters by the texture.
            rough = expr('MULTIPLY', rough, i.get('roughness', .5))
        else:
            d.specular_intensity = 1.
            d.extensions['cubemap_specular_coefficient'] = 1.
            if not pbr or i.constant('use_material_texture', False):
                diffuse = expr('SUBTRACT', 1., spec)
        d.specular_mask = expr('MULTIPLY', d.specular_mask, spec)
        d.specular_power = expr('MAXIMUM', expr('SUBTRACT', expr('DIVIDE', 2.,
            expr('MAXIMUM', 1e-12, expr('MULTIPLY', rough, rough))), 2.), 1e-6)
        if not pbr:
            if not rim:
                d.reflection_intensity = 1.
            d.reflection_mask = expr('MULTIPLY', d.specular_mask, channel(packed, 2))
            blend = channel(packed, 1)
            if rim:
                blend = expr('MULTIPLY', blend, i.get('albedo_blend', 0.))
            if not (rim and i.constant('albedo_blend_with_specular_tint', False)):
                d.extensions['h3_fresnel'] = mix(i.get('fresnel_color', WHITE), base, blend)
        else:
            tint = i.get('spec_tint_map.rgb', WHITE) if i.linked('spec_tint_map.rgb') else WHITE
            blend = i.get('albedo_blend', 0.)
            if blend != 0.:
                # Fully metallic ODST maps can have no diffuse component.
                # Keep the albedo contribution to the highlight before 1-R
                # removes it from the diffuse term.
                tint = mul(tint, mix(i.get('fresnel_color', WHITE), base, blend))
                d.extensions['h3_spatial_specular'] = True
            if tint != WHITE:
                d.extensions['h3_spec_tint'] = tint
    elif model == 'custom_specular':
        # The ODST lighting pass squares the RGB lobe, then applies the
        # view-dependent falloff and the ordinary mask. The cube skips the lobe.
        falloff = i.get('glancing_falloff.rgb', WHITE)
        lobe = i.get('specular_lobe.rgb', WHITE)
        d.reflection_mask = d.specular_mask
        d.specular_power = 50.
        d.specular_color = WHITE
        d.extensions['h3_spec_tint'] = mul(mul(lobe, lobe), falloff)
        d.extensions['h3_spatial_specular'] = True
        d.extensions['specular_lighting'] = dict(point=1., wide=0.)
        if i.get('environment_mapping') == 'per_pixel_mip':
            d.diagnostics.append(Diagnostic('odst_mip',
                'The destination samples the authored cube with its own mip and reflection alpha rules'))
    elif model in {'organism', 'hair'}:
        # organism_material.fx and hair_material.fx replace the ordinary mask with a colored
        # specular bitmap. Its alpha scales power, independently of coverage.
        rgb = i.get('specular_map.rgb', WHITE)
        d.specular_intensity = 1.
        peak = expr('MAXIMUM', channel(rgb), expr('MAXIMUM', channel(rgb, 1), channel(rgb, 2)))
        d.specular_mask = d.reflection_mask = peak
        # Keep spatial brightness in the scalar mask on every destination.
        # Standard Blinn can multiply it by this normalized RGB tint.
        d.extensions['h3_spec_tint'] = mul(rgb, expr('DIVIDE', 1., expr('MAXIMUM', peak, 1e-8)))
        d.extensions['cubemap_specular_coefficient'] = 1.
        d.extensions['specular_lighting'] = dict(point=i.get('analytical_specular_coefficient', 1.),
                                                  wide=i.get('area_specular_coefficient', 1.))
        d.specular_power = expr('MULTIPLY', i.get('specular_map.a', 1.), i.get('specular_power', 32.))
        d.reflection_color = i.constant('environment_map_tint', WHITE)
        d.reflection_intensity = i.constant('environment_map_coefficient', 1.)
        diffuse = mul(diffuse, mul(i.get('diffuse_tint', WHITE), i.get('final_tint', WHITE)))
        if model == 'hair':
            d.specular_color = i.constant('specular_tint', WHITE)
            d.diagnostics.append(Diagnostic('odst_hair',
                'Hair uses the colored specular map and alpha power. Strand shift and the secondary noise lobe are omitted'))
        else:
            d.diagnostics.append(Diagnostic('h3_organism',
                'Organism highlights use the specular bitmap. Subsurface, rim and occlusion passes use destination lighting'))
    elif model == 'glass':
        # H3 glass uses Fresnel directly for its cube gain.
        bias = i.constant('fresnel_curve_bias', 0.)
        d.reflection_intensity = max(0., i.constant('fresnel_coefficient', 1.) + bias)
        d.glancing_reflection_intensity = max(0., 1. + bias)
    elif model == 'two_lobe_phong_tint_map':
        d.specular_power = i.get('normal_specular_power', 32.)
        for key, port in [('h3_spec_tint', 'normal_specular_tint_map.rgb'),
                          ('h3_edge_tint', 'glancing_specular_tint_map.rgb')]:
            if i.linked(port):
                d.extensions[key] = i.get(port)
    if model == 'none':
        d.specular_intensity = 0.
    apply_diffuse(d, base, diffuse)


def apply_diffuse(d, base, diffuse):
    """Preserve separate detail and uncolored layers for writers that support them."""
    d.base_color = mul(base, diffuse)
    if 'albedo_layers' in d.extensions:
        color, detail = d.extensions['albedo_layers']
        d.extensions['albedo_layers'] = mul(color, diffuse), detail
    if 'change_color' in d.extensions:
        change = d.extensions['change_color']
        detail = d.extensions['albedo_layers'][1]
        change['base'] = mul(mul(mul(change['base'], detail), DETAIL_GAIN), diffuse)


def resolve_bitmap_controls(d, builder):
    """Classic and Blinn destinations have constant specular tint controls."""
    if d.extensions.get('h3_spatial_specular') and builder.game not in {'halo4', 'halo2a'}:
        tint = d.extensions['h3_spec_tint']
        peak = expr('MAXIMUM', channel(tint), expr('MAXIMUM', channel(tint, 1), channel(tint, 2)))
        d.specular_mask = expr('MULTIPLY', d.specular_mask, peak)
        d.extensions['h3_spec_tint'] = mul(tint, expr('DIVIDE', 1., expr('MAXIMUM', peak, 1e-8)))
    for key, attr in (('h3_fresnel', 'glancing_specular_color'), ('h3_spec_tint', 'specular_color'),
                      ('h3_edge_tint', 'glancing_specular_color')):
        if key == 'h3_spec_tint' and builder.game in {'halo4', 'halo2a'}:
            continue  # Blinn can retain the RGB tint in a separate specular sampler.
        if key in d.extensions:
            pixels = builder.baker.evaluate(builder.signal(d.extensions[key]), resample=True)[0]
            tint = tuple(float(c) for c in pixels.mean(axis=0))
            if key != 'h3_fresnel':
                tint = tuple(v * c for v, c in zip(tint, getattr(d, attr) or WHITE))
            setattr(d, attr, tint + (1.,))
            d.diagnostics.append(Diagnostic('h3_specular_tint', f'{attr} uses an average bitmap tint'))


def _illumination(i, d, base):
    mode = i.constant('self_illumination', 'off')
    if mode in {'', 'off'}:
        return
    rgb = i.get('self_illum_map.rgb', WHITE)
    color = i.constant('self_illum_color', WHITE)
    intensity = i.constant('self_illum_intensity', 1.)
    if mode in {'illum_change_color', 'self_illum_times_diffuse'}:
        from .halo1 import _object_color
        factor = i.constant('primary_change_color_blend', 0.)
        if factor and _object_color(i.get('Primary Color', WHITE)):
            d.diagnostics.append(Diagnostic('h3_illum_color', 'Object-dependent illumination uses its authored tint'))
        elif factor:
            primary = i.constant('Primary Color', WHITE)
            color = tuple(a + (b - a) * factor for a, b in zip(color, primary))
    if mode == '3_channel_self_illum':
        packed, rgb, color = rgb, BLACK, WHITE
        for index, key in enumerate(('channel_a', 'channel_b', 'channel_c')):
            layer = mul(i.get(key, WHITE), i.get(key + '_alpha', 1.))
            rgb = expr('ADD_COLOR', rgb, mul(channel(packed, index), layer))
    elif mode == 'illum_detail':
        rgb = mul(mul(rgb, i.get('self_illum_detail_map.rgb', NEUTRAL_DETAIL)), DETAIL_GAIN)
    elif mode == 'simple_with_alpha_mask':
        rgb = mul(rgb, i.bitmap_alpha('self_illum_map'))
        # ODST declares a COLOR here. Its unused Blender alpha can be zero.
        intensity *= i.constant('self_illum_color_alpha', 1.)
    elif mode == 'window_room':
        rgb = mul(i.get('walls.rgb', WHITE), i.get('opacity_map.rgb', WHITE))
        color = WHITE
        d.diagnostics.append(Diagnostic('odst_window',
            'Window illumination uses the wall and RGB opacity maps without room depth, floors or ceiling'))
    elif mode in {'palettized_plasma', 'palettized_plasma_change_color', 'palettized_depth_fade'}:
        rgb = i.get('palette.rgb', BLACK)
        d.diagnostics.append(Diagnostic('odst_plasma', 'Illumination uses the sampled palette without scene depth fading'))
    elif mode == 'multilayer_additive':
        from math import ceil
        # Face-on tangent view has zero layer offset. The geometric sum
        # retains the intensity of all layers without needing a camera.
        layers = i.constant('layers_of_4', 1.)
        decay = i.constant('depth_darken', 1.)
        count = max(0, ceil(layers) * 4)
        total = count if decay == 1. else (1. - decay ** count) / (1. - decay)
        rgb = expr('GAMMA', mul(rgb, total / (layers * 4.)), i.get('layer_contrast', 1.)) if layers > 0. else BLACK
        d.diagnostics.append(Diagnostic('odst_layers', 'Multilayer glow uses face-on accumulation with depth darkening'))
    elif mode == 'scope_blur':
        red, green = channel(rgb), channel(rgb, 1)
        heat = expr('MULTIPLY', expr('SUBTRACT', 1., red), green)
        rgb = expr('ADD_COLOR', mul(color, red), mul(i.get('self_illum_heat_color', BLACK), heat))
        color = WHITE
    elif mode == 'from_diffuse':
        rgb = base
        d.extensions['h3_from_diffuse'] = True
        # This pass consumes the albedo and clears it before diffuse lighting.
        d.base_color = BLACK
        d.extensions.pop('albedo_layers', None)
        if not d.alpha_test and d.reflection is None and d.blend_mode in {'opaque', 'additive'}:
            d.family = 'unlit'
    elif mode in {'self_illum_times_diffuse', 'self_illum_holograms'}:
        # The upper tenth of green progressively bypasses diffuse modulation.
        bypass = expr('MAXIMUM', 0., expr('SUBTRACT', expr('MULTIPLY', 10., channel(rgb, 1)), 9.))
        rgb = mul(rgb, mix(base, WHITE, bypass))
    elif mode == 'plasma':
        delta = expr('SUBTRACT', channel(i.get('noise_map_a.rgb', WHITE)), channel(i.get('noise_map_b.rgb', WHITE)))
        noise = expr('SUBTRACT', 1., expr('MAXIMUM', delta, expr('SUBTRACT', 0., delta)))
        rgb, color = BLACK, WHITE
        previous = 0.
        for layer in ('sharp', 'medium', 'wide'):
            edge = expr('POWER', noise, i.get('thinness_' + layer, 1.))
            tint = mul(i.get('color_' + layer, WHITE), i.get('color_' + layer + '_alpha', 1.))
            rgb = expr('ADD_COLOR', rgb, mul(tint, expr('SUBTRACT', edge, previous)))
            previous = edge
        rgb = mul(rgb, i.bitmap_alpha('alpha_mask_map'))
    elif mode == 'meter':
        off = expr('LESS_THAN', i.get('meter_value', 0.), i.get('meter_map.a', 1.))
        visible = expr('SUBTRACT', 1., expr('LESS_THAN', channel(i.get('meter_map.rgb', BLACK)), .5))
        rgb = mul(mix(i.get('meter_color_on', WHITE), i.get('meter_color_off', BLACK), off), visible)
        intensity, color = 1., WHITE
    elif mode not in {'simple', 'illum_change_color', 'change_color', 'change_color_detail'}:
        raise UnsupportedMaterial(f'Halo 3 illumination {mode} requires a specialized mapping')
    if mode in {'change_color', 'change_color_detail', 'palettized_plasma_change_color'}:
        from .halo1 import _object_color
        key = _alias(i, 'Primary Color', 'primary_change_color')
        if _object_color(i.get(key, WHITE)):
            color = WHITE
            d.diagnostics.append(Diagnostic('reach_illum_color', 'Runtime illumination tint uses neutral white'))
        else:
            color = i.constant(key, WHITE)
        if mode == 'change_color_detail':
            rgb = mul(mul(rgb, i.get('self_illum_detail_map.rgb', NEUTRAL_DETAIL)), DETAIL_GAIN)
    tint = tuple(c * intensity for c in color[:3]) + (1.,)
    d.extensions['emission_rgb'] = rgb, tint
    d.emission = mul(rgb, tint)


def terrain_layers(i, *, reach=False):
    """Use the active channels of sample_blend_normalized in terrain and terrain_new."""
    blend = i.get('blend_map.rgb', WHITE)
    weights = [channel(blend, j) for j in range(3)] + [i.get('blend_map.a', 0.)]
    if reach:
        # The DX11 pass gives every channel a small floor for black texels.
        weights = [expr('ADD', w, 1e-8) for w in weights]
    if i.constant('blending', '') == 'dynamic_morph':
        amount = _saturate(expr('MULTIPLY', expr('SUBTRACT', weights[3], i.get('transition_threshold', 1.)),
                                i.get('transition_sharpness', 1.)))
        dynamic = i.get('dynamic_material', BLACK)
        weights = [_lerp(weights[j], channel(dynamic, j), amount) for j in range(3)]
        weights.append(expr('MULTIPLY', amount, i.get('dynamic_material_alpha', 0.)))
    active = {j: i.constant(f'material_{j}', 'off') for j in range(4)}
    active = {j: mode for j, mode in active.items() if mode != 'off'}
    if not active:
        raise UnsupportedMaterial('Terrain has no active material layer')
    total = 0.
    for j in active:
        total = expr('ADD', total, weights[j])
    return [(j, mode, expr('DIVIDE', weights[j], total)) for j, mode in active.items()]


def terrain(i, d):
    layers = terrain_layers(i)
    d.base_color = BLACK
    alpha = spec = 0.
    for j, mode, weight in layers:
        color = mul(i.get(f'base_map_m_{j}.rgb', WHITE), i.get(f'detail_map_m_{j}.rgb', NEUTRAL_DETAIL))
        d.base_color = expr('ADD_COLOR', d.base_color, mul(color, weight))
        layer_alpha = expr('MULTIPLY', i.get(f'base_map_m_{j}.a', 1.), i.get(f'detail_map_m_{j}.a', 1.))
        alpha = expr('ADD', alpha, expr('MULTIPLY', layer_alpha, weight))
        if 'plus_specular' in mode:
            spec = expr('ADD', spec, expr('MULTIPLY', weight, i.get(f'specular_coefficient_m_{j}', 1.)))
        if 'self_illum' in mode:
            glow = mul(i.get(f'self_illum_map_m_{j}.rgb', BLACK), i.get(f'self_illum_color_m_{j}', WHITE))
            glow = mul(glow, mul(i.get(f'self_illum_detail_map_m_{j}.rgb', NEUTRAL_DETAIL), DETAIL_GAIN))
            intensity = expr('MULTIPLY', weight, i.get(f'self_illum_intensity_m_{j}', 1.))
            d.emission = expr('ADD_COLOR', d.emission or BLACK, mul(glow, intensity))
    d.base_color = mul(d.base_color, mul(DETAIL_GAIN, i.get('global_albedo_tint', 1.)))
    d.normal = i.get(f'bump_map_m_{layers[0][0]}', NORMAL)
    d.specular_mask = expr('MULTIPLY', alpha, spec)
    if i.constant('environment_map', 'none') == 'per_pixel' and i.linked('environment_map.rgb'):
        d.reflection = i.get('environment_map.rgb')
        d.reflection_color = i.constant('env_tint_color', WHITE)


def water(i, d):
    d.blend_mode = 'alpha_blend'
    d.opacity = .5
    if d.source_game == 'reach':
        # Represent the bank coverage even when the surface cannot model
        # depth-dependent transmission. Shape and paint have distinct UVs.
        bank = i.constant('bankalpha', 'none')
        if bank in {'from_shape_texture_alpha', 'paint'}:
            key = 'global_shape_texture' if bank == 'from_shape_texture_alpha' else 'watercolor_texture'
            d.opacity = expr('MULTIPLY', d.opacity, i.bitmap_alpha(key))
            d.diagnostics.append(Diagnostic('reach_bank', 'Water uses half opacity scaled by the bank mask'))
    if i.constant('watercolor', 'pure') == 'texture':
        d.base_color = mul(i.get('watercolor_texture.rgb', WHITE), i.get('watercolor_coefficient', 1.))
    else:
        d.base_color = i.get('water_color_pure', (.05, .12, .15, 1.))
    if i.constant('waveshape', 'none') == 'bump':
        d.normal = i.get('bump_map.rgb', NORMAL)
        if i.linked('bump_detail_map.rgb'):
            d.extensions['detail_normal'] = i.get('bump_detail_map.rgb')
    if i.constant('reflection', 'none') in {'static', 'static_ssr'} and i.linked('environment_map.rgb'):
        d.reflection = i.get('environment_map.rgb')
        d.reflection_intensity = i.constant('reflection_coefficient', 1.)


def decal(i, d):
    mode = i.constant('albedo', 'diffuse_only')
    original = json.loads(i.source.get('foundry_h3_preview_options', '{}')).get('albedo')
    if original == ['emblem_change_color', mode] and i.port('tex0_sampler.rgb') is not None:
        mode = 'emblem_change_color'
    d.blend_mode = i.constant('blend_mode', 'alpha_blend')
    if d.blend_mode == 'opaque':
        d.blend_mode = 'alpha_blend'
    d.base_color = i.get('base_map.rgb', WHITE)
    d.opacity = i.get('alpha_map.a', 1.) if 'plus_alpha' in mode else i.get('base_map.a', 1.)
    if mode == 'patchy_emblem':
        # Reach's emblem color and silhouette come from the player. The
        # authored alpha sampler still supplies the patch wear pattern.
        d.opacity = _saturate(_lerp(i.get('alpha_min', 0.), i.get('alpha_max', 1.), i.bitmap_alpha('alpha_map')))
        d.base_color = WHITE
        d.diagnostics.append(Diagnostic('reach_patch', 'Patch wear uses a white emblem without player artwork'))
    elif mode == 'emblem_change_color':
        from .halo3_odst import emblem
        d.base_color, d.opacity = emblem(i)
    elif mode.startswith('palettized'):
        d.base_color = i.get('palette.rgb', WHITE)
        if mode == 'palettized':
            d.opacity = i.get('palette.a', 1.)
    elif mode.startswith('vector_alpha'):
        from .halo3_odst import vector_decal
        d.base_color, d.opacity = vector_decal(i, d.base_color, mode)
    elif mode == 'change_color':
        d.base_color = WHITE
        mask = i.get('change_color_map.rgb', BLACK)
        d.opacity = i.get('change_color_map.a', 1.)
        for index, key in enumerate(('Primary Color', 'Secondary Color', 'Tertiary Color')):
            key = _alias(i, key, key.split()[0].lower() + '_change_color')
            if not i.linked(key):
                d.base_color = mul(d.base_color, mix(WHITE, i.get(key, WHITE), channel(mask, index)))
        d.diagnostics.append(Diagnostic('h3_decal_tint', 'Object-dependent decal tints use neutral white'))
    if i.constant('tinting', 'none') != 'none':
        d.base_color = mul(d.base_color, mul(i.get('tint_color', WHITE), i.get('intensity', 1.)))
    if i.constant('bump_mapping', 'leave') != 'leave':
        d.normal = i.get('bump_map.rgb', NORMAL)
    d.specular_intensity = 0.


def read(i, d, family):
    d.blend_mode = i.constant('blend_mode', 'opaque')
    albedo = i.constant('albedo', 'default')
    base, diffuse_alpha = _albedo(i, d, albedo)
    test = i.constant('alpha_test', 'none')
    d.alpha_test = test not in {'none', 'off', ''}
    d.opacity = i.bitmap_alpha('alpha_test_map') if d.alpha_test else diffuse_alpha
    if test == 'multiply_map':
        d.opacity = expr('MULTIPLY', d.opacity, i.bitmap_alpha('multiply_map'))
    bump = require_option(i, 'bump_mapping', {'off', 'standard', 'detail', 'detail_masked',
                                             'detail_plus_detail_masked', 'detail_unorm'})
    if bump != 'off':
        d.normal = i.get(_alias(i, 'bump_map', 'bump_map.rgb'), NORMAL)
    detail = detail_normal(i, bump)
    if detail is not None:
        d.extensions['detail_normal'] = detail
    mask = require_option(i, 'specular_mask', {'no_specular_mask', 'specular_mask_from_diffuse',
        'specular_mask_from_texture', 'specular_mask_from_color_texture'})
    if mask == 'specular_mask_from_diffuse':
        d.specular_mask = diffuse_alpha
    elif mask in {'specular_mask_from_texture', 'specular_mask_from_color_texture'}:
        # Both H3 specular_mask.fx implementations sample .a.
        d.specular_mask = i.bitmap_alpha('specular_mask_texture')
    _material(i, d, base)
    _illumination(i, d, base)
    require_option(i, 'parallax', {'off', 'none', 'default'})
    set_family(i, d, family, base)


def set_family(i, d, family, base):
    if family in {'shader_halogram', 'shader_cortana'}:
        d.family = 'unlit'
        d.diagnostics.append(Diagnostic('h3_hologram', 'Screen/depth effects use static emissive layers'))
        if d.emission is None:
            d.emission = base
        if family == 'shader_cortana':
            d.blend_mode = 'alpha_blend'
            d.diagnostics.append(Diagnostic('h3_layers', 'Using the base and first detail layer without scanlines or depth fade'))
        overlay = i.constant('overlay', 'none')
        if overlay not in {'off', 'none'}:
            color = mul(i.get('overlay_map.rgb', WHITE), mul(i.get('overlay_tint', WHITE), i.get('overlay_intensity', 1.)))
            if overlay.endswith('_detail'):
                detail = i.get(('overlay_detail_map.rgb', 'overlay_detail_map'), NEUTRAL_DETAIL)
                color = mul(color, mul(detail, DETAIL_GAIN))
            if overlay == 'multiply_and_additive_detail':
                d.emission = mul(d.emission, i.get(('overlay_multiply_map.rgb', 'overlay_multiply_map'), WHITE))
            d.emission = mul(d.emission, color) if overlay == 'multiply' else expr('ADD_COLOR', d.emission, color)
            d.extensions['emission_rgb'] = d.emission, WHITE
        if i.constant('edge_fade', 'none') != 'none':
            d.diagnostics.append(Diagnostic('h3_edge', 'View-dependent edge fade is omitted'))
    elif family in {'shader_foliage', 'shader_skin'}:
        d.family = family.removeprefix('shader_')
    elif i.constant('material_model', '') == 'glass':
        d.family = 'glass'
