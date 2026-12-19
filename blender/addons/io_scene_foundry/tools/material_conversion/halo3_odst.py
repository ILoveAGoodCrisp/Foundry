"""ODST dependent texture reads for targets without the native render method."""

from .common import BLACK, WHITE, NEUTRAL_DETAIL, Inputs, channel, mix, mul, name
from .model import Diagnostic, UnsupportedMaterial, expression as expr


def _lookup(builder, table, u, v):
    """Sample an ODST color table at dependent coordinates without baking its UV graph."""
    import bpy
    import numpy as np
    from ..material_bitmap_mapping import _shared_repeat_scale, _uv_transform, texture_sources

    if isinstance(table, tuple):
        return table, table[3]
    table = builder.signal(table)
    if table.node.type != 'TEX_IMAGE' or not table.node.image:
        raise UnsupportedMaterial('A dependent color lookup needs a bitmap')
    # Only the table pixels are needed. Its vector can depend on camera or
    # light directions, so exclude it when finding the input sampling domain.
    rgb, alpha, (width, height), _ = builder.baker.evaluate(table, table.node.outputs['Alpha'])
    data = np.column_stack((rgb, alpha)).reshape(height, width, 4)
    uv = builder.signal(expr('COMBINE', u, v, 0.))
    scale = _shared_repeat_scale(texture_sources(uv), builder.baker.notes)
    coords, _, size, anchor = builder.baker.evaluate(uv, resample=True, uv_scale=scale)
    # HLSL uses top-down rows. Clamp at the ends so that a full-strength
    # mask cannot wrap back to the first entry. Work in strips for large maps.
    pixels = np.empty((size[0] * size[1], 4), dtype=np.float32)
    for start in range(0, len(coords), 131072):
        part = coords[start:start + 131072]
        x = np.clip(part[:, 0] * width - .5, 0., width - 1)
        y = np.clip((1. - part[:, 1]) * height - .5, 0., height - 1)
        dest = pixels[start:start + len(part)] if len(coords) > 1 else pixels
        if table.node.interpolation == 'Closest':
            dest[:] = data[(y + .5).astype(int), (x + .5).astype(int)]
        else:
            x0, y0 = x.astype(int), y.astype(int)
            x1, y1 = np.minimum(x0 + 1, width - 1), np.minimum(y0 + 1, height - 1)
            fx, fy = (x - x0)[:, None], (y - y0)[:, None]
            dest[:] = ((data[y0, x0] * (1. - fx) + data[y0, x1] * fx) * (1. - fy)
                       + (data[y1, x0] * (1. - fx) + data[y1, x1] * fx) * fy)
    # Keep this intermediate linear and unquantized. The destination writer
    # applies its own color space and channel packing to the final image.
    image = bpy.data.images.new('ODST lookup', *size, alpha=True, float_buffer=True)
    builder.images.append(image)
    image.colorspace_settings.name = 'Non-Color'
    image.alpha_mode = 'CHANNEL_PACKED'
    image.pixels.foreach_set(pixels.ravel())
    texture = builder.tree.nodes.new('ShaderNodeTexImage')
    texture.image = image
    if anchor:
        image['foundry_source_bitmap_path'] = anchor.image.get('foundry_source_bitmap_path', '')
        if scale is not None:
            transform = builder.mapping(_uv_transform(anchor)[0], (*scale, 1.), (0., 0., 0.))
            builder.tree.links.new(transform.outputs[0], texture.inputs['Vector'])
        else:
            texture.extension = anchor.extension
            texture.interpolation = anchor.interpolation
            if anchor.inputs['Vector'].is_linked:
                builder.tree.links.new(anchor.inputs['Vector'].links[0].from_socket, texture.inputs['Vector'])
    return texture.outputs['Color'], texture.outputs['Alpha']


def static_inputs(source, builder, values):
    """Recover the original art upstream of the importer's view-dependent helpers."""
    from ...tags.halo3_odst_io import source_texture

    i = Inputs(source)

    def get(key, default=0.):
        return values[key] if key in values else i.get(key, default)

    mode = i.get('self_illumination')
    if mode == 'window_room':
        # The transform parameter is a grid transform, often an intentionally
        # empty image node. Only the wall contributes to this static view.
        for key in ('transform', 'ceiling', 'floors', 'window_property_map'):
            values[key + '.rgb'] = WHITE
            values[key + '.a'] = 1.
        values['distance_fade_scale'] = 0.
        wall = source_texture(source, i.port('walls.rgb'))
        if wall is not None:
            values['walls.rgb'] = wall.outputs['Color']
    elif mode in {'palettized_plasma', 'palettized_plasma_change_color', 'palettized_depth_fade'}:
        a, b = (channel(get(f'noise_map_{suffix}.rgb', WHITE)) for suffix in ('a', 'b'))
        noise = a if mode == 'palettized_depth_fade' else expr('MAXIMUM', expr('SUBTRACT', a, b), expr('SUBTRACT', b, a))
        modulation = expr('MULTIPLY', expr('SUBTRACT', 1., i.bitmap_alpha('alpha_mask_map')), get('alpha_modulation_factor'))
        values['palette.rgb'], values['palette.a'] = _lookup(
            builder, get('palette.rgb', WHITE), expr('ADD', noise, modulation), get('v_coordinate'))
    elif mode in {'multilayer_additive', 'scope_blur'}:
        original = source_texture(source, i.port('self_illum_map.rgb'))
        if original is not None:
            values['self_illum_map.rgb'] = original.outputs['Color']
        if mode == 'scope_blur':
            # Keep all four offset samples from setup_scope_blur. Its
            # Vector Math nodes are outside the bitmap baker's color model.
            if original is not None and original.get('h3_sampling_offset'):
                from ..material_bitmap_mapping import texture_sources
                corners = texture_sources(i.get('self_illum_map.rgb'))
                if len(corners) == 4 and all(tex.image == original.image for tex in corners):
                    total = BLACK
                    for tex in corners:
                        total = expr('ADD_COLOR', total, tex.outputs['Color'])
                    values['self_illum_map.rgb'] = builder.signal(mul(total, .25))
            # Some scope overlays use a runtime framebuffer in place of a base.
            missing_base = False
            for key in ('base_map.rgb', 'base_map.a'):
                port = i.port(key)
                if port and port.is_linked:
                    node = port.links[0].from_node
                    if node.type == 'TEX_IMAGE' and node.image is None:
                        values[key] = BLACK if key.endswith('.rgb') else 1.
                        missing_base = True
            if missing_base:
                builder.diagnostics.append(Diagnostic('odst_scope_base', 'Scope background uses black without a framebuffer'))
    if i.get('material_model') == 'custom_specular':
        # custom_specular.fx indexes the lobe by H.N and material green,
        # and samples a separate row by N.V. Use face-on lighting for both.
        values['specular_lobe.rgb'], values['specular_lobe.a'] = _lookup(
            builder, get('specular_lobe.rgb', WHITE), 1., channel(get('material_map.rgb', WHITE), 1))
        values['glancing_falloff.rgb'], values['glancing_falloff.a'] = _lookup(
            builder, get('glancing_falloff.rgb', WHITE), 1., 0.)
        builder.diagnostics.append(Diagnostic('odst_custom_specular',
            'Custom specular uses the material green channel and face-on lobe and falloff samples'))
    if name(source).endswith('.shader_screen'):
        # Several screen passes bind the kit's alpha_black placeholder before
        # the engine supplies the scene. Only replace that exact resource,
        # and only where a detail layer would otherwise disappear.
        base = i.get('base_map.rgb')
        if (i.get('overlay_a', '').startswith('detail_') and getattr(base, 'node', None)
                and base.node.type == 'TEX_IMAGE' and base.node.image):
            path = base.node.image.get('foundry_source_bitmap_path', '').replace('\\', '/').lower()
            if path == 'shaders/default_bitmaps/bitmaps/alpha_black.bitmap':
                values['base_map.rgb'] = NEUTRAL_DETAIL
                builder.diagnostics.append(Diagnostic('odst_screen_base',
                    'Screen detail uses a neutral background in place of the alpha_black scene placeholder'))
    elif name(source) == 'foundry_h3odst.shader_water':
        values['Preview wave slope'] = (0., 0., 1.)
        values['time_warp'] = values['time_warp_aux'] = 0.
    elif name(source) == 'foundry_h3odst.shader_decal' and i.get('albedo', '').startswith('palettized'):
        values['palette.rgb'], values['palette.a'] = _lookup(
            builder, get('palette.rgb', WHITE), channel(get('base_map.rgb', WHITE)), get('palette_v'))


def emblem(i):
    """player_emblem.fx packs icon weights in B/G/R, flags in tint alphas."""
    from .halo3 import _saturate
    back, one, two = ('emblem_color_' + key + '_argb' for key in ('background', 'icon1', 'icon2'))
    foreground = i.get('tex1_sampler.rgb', BLACK)

    def weight(value, flip):
        return expr('SUBTRACT', 1., value) if i.constant(flip + '_alpha', 0.) else value

    opacity = weight(channel(foreground, 1), one)
    color = mul(i.get(one, WHITE), opacity)
    if i.constant(back + '_alpha', 0.):
        alternate = weight(channel(foreground), one)
        color = mix(color, i.get(two, WHITE), alternate)
        opacity = _saturate(expr('ADD', opacity, alternate))
    background = weight(channel(i.get('tex0_sampler.rgb', BLACK), 2), two)
    visible = expr('MULTIPLY', background, expr('SUBTRACT', 1., opacity))
    color = expr('ADD_COLOR', color, mul(i.get(back, WHITE), visible))
    opacity = _saturate(expr('ADD', opacity, background))
    return mul(color, expr('DIVIDE', 1., expr('MAXIMUM', .001, opacity))), opacity


def vector_decal(i, base, mode):
    from .halo3 import _saturate
    scale = max(1., 1000. * i.constant('antialias_tweak', 1.))

    def coverage(key, sharpness):
        distance = expr('SUBTRACT', channel(i.get(key + '.rgb', BLACK), 1), .5)
        slope = min(scale, i.constant(sharpness, 1.))
        return _saturate(expr('ADD', .5, expr('MULTIPLY', distance, slope)))

    alpha = coverage('vector_map', 'vector_sharpness')
    color = mul(base, alpha)
    if mode == 'vector_alpha_drop_shadow':
        shadow = expr('MULTIPLY', coverage('shadow_vector_map', 'shadow_sharpness'), i.get('shadow_darkness', 1.))
        alpha = _saturate(expr('ADD', alpha, shadow))
    return color, alpha


def screen(i, d):
    """Represent ODST screen.fx overlays on a full-frame mesh UV domain."""
    from .halo3 import _lerp, _saturate
    d.blend_mode = i.constant('blend_mode', 'opaque')
    rgb, alpha = i.get('base_map.rgb', WHITE), i.get('base_map.a', 1.)
    for layer in ('a', 'b'):
        mode = i.constant('overlay_' + layer, 'none')
        if mode == 'tint_add_color':
            rgb = expr('ADD_COLOR', mul(rgb, i.get('tint_color', WHITE)), i.get('add_color', BLACK))
            alpha = expr('ADD', expr('MULTIPLY', alpha, i.get('tint_color_alpha', 1.)), i.get('add_color_alpha', 0.))
        elif mode.startswith('detail_'):
            detail = mul(i.get('detail_map_a.rgb', WHITE), i.get('detail_multiplier_a', 1.))
            fade = 1. if mode == 'detail_pixel_space' else i.get('detail_fade_a', 1.)
            if mode == 'detail_masked_screen_space':
                fade = _saturate(expr('MULTIPLY', fade, i.get('detail_mask_a.a', 1.)))
            rgb = mul(rgb, mix(WHITE, detail, fade))
            alpha = expr('MULTIPLY', alpha, _lerp(1., i.get('detail_map_a.a', 1.), fade))
    fade = i.get('fade', 1.)
    if d.blend_mode == 'alpha_blend':
        alpha = expr('MULTIPLY', alpha, fade)
    elif d.blend_mode != 'opaque':
        neutral = {'multiply': 1., 'double_multiply': .5}.get(d.blend_mode, 0.)
        rgb = mix((neutral, neutral, neutral, 1.), rgb, fade)
        alpha = _lerp(1. if d.blend_mode == 'pre_multiplied_alpha' else neutral, alpha, fade)
    d.emission, d.opacity = rgb, alpha
    d.base_color = BLACK
    d.diagnostics.append(Diagnostic('odst_screen', 'Screen overlays use full-frame UVs without camera warp'))
