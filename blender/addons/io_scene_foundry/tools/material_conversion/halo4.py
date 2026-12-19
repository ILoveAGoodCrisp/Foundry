"""Plan and emit H4 surfaces from the common description."""
from dataclasses import replace

from ... import utils
from ...rendering.material_shader_library import find_shader_tag, parameter_key, source_shader
from ...bitmap_color_space import DATA, bitmap_color_space_id, set_bitmap_color_space
from .model import (ConversionPlan, Diagnostic, UnsupportedMaterial, GAME_PROFILES, GEN3_GAMES,
                    LINEAR_SOURCES, MATERIAL_GAMES, expression as expr)
from .graph import put
from .common import NEUTRAL_DETAIL, channel, mul
from ..material_bitmap_mapping import _is_texture_tiling


def color_warp(source, builder, project):
    """Move H2AMP's internal color-warp samples to H4's surface and UV groups."""
    shader = source_shader(source.node_tree)
    if shader not in {'srf_ca_color_warp_vertmask_soft', 'srf_ca_color_warp_vertmask_soft_lookup',
                      'srf_ca_color_warp_soft_lookup', 'srf_ca_color_warp_vertmask_clip'}:
        return None
    template = 'srf_ca_color_warp_vertmask' if 'vertmask' in shader else 'srf_ca_color_warp'
    tags = getattr(project, 'tags_directory', None)
    if not source.node_tree.get('foundry_source_compiled') or (tags and (
            find_shader_tag(tags, shader) or not find_shader_tag(tags, template))):
        return None
    from ...tags.material_vectors import _offset
    from ..material_game_mapping import Mapping
    from .common import new_group
    from .halo4_source import Inputs
    from .material import validate_implementation
    from .model import MaterialDescription

    validate_implementation(source, 'halo2a')
    inputs = Inputs(source, MaterialDescription('halo2a', shader))
    names = ('diffuseMap', 'selfIllumMap', 'alphaMap', 'uvOffsetMap')
    samples = {}
    for name in names:
        node = inputs.samples.get(parameter_key(name))
        if node is None or not node.image or node.image.get('foundry_source_placeholder'):
            continue
        # Recover only the authored transform. H4 applies the animated
        # offset itself after tiling, and alphaMap never receives it.
        samples[name] = inputs._projected(node, name, False)
    if not samples.keys() & {'diffuseMap', 'selfIllumMap'}:
        return None
    tree = builder.tree
    target = new_group(builder, 'halo4', template)
    target['foundry_material_shader_path'] = template
    vector = new_group(builder, 'halo4', 'srf_ca_color_warp [vector]')
    for group in (target, vector):
        Mapping(tree, source, group, builder.baker.notes, builder.baker).matching_inputs()
    time = source.inputs['Shader time']
    put(tree, vector.inputs['time'], time.links[0].from_socket if time.is_linked else time.default_value)
    for name, sample in samples.items():
        texture = builder.signal(sample).node
        if name == 'alphaMap' and shader.endswith('_clip'):
            mask = channel(texture.outputs['Color'])
            visible = expr('SUBTRACT', 1., expr('LESS_THAN', mask, inputs.constant('clip_threshold', .001)))
            texture = builder.bitmap(expr('MULTIPLY', mask, visible), 'alpha_map', 1.)
        group = vector if name == 'uvOffsetMap' else target
        tree.links.new(texture.outputs['Color'], group.inputs[name])
        if name == 'diffuseMap':
            tree.links.new(texture.outputs['Alpha'], target.inputs['diffuseMap_alpha'])
        if name in {'diffuseMap', 'selfIllumMap'}:
            _offset(tree, texture, vector.outputs[0])
    for key in ('foundry_material_blend_mode', 'foundry_preview_blend_mode'):
        if key in source:
            target[key] = source[key]
    native = source.get('foundry_transferred_parameters') or source.get('foundry_native_parameters')
    if native:
        target['foundry_transferred_parameters'] = native
    loss = ('Cutout uses the red mask without depth clipping' if shader.endswith('_clip') else
            'Scene-depth and camera fades are omitted' + (' along with the fade lookup' if shader.endswith('_lookup') else ''))
    builder.diagnostics.append(Diagnostic('h2a_warp',
        f'{loss}. H4 keeps UV distortion with static tiling and non-inverted Fresnel'))
    builder.strategy = 'semantic_family'
    return target


def plan(description, project=None, *, target_game='halo4'):
    d = description
    linear_source = d.source_game in LINEAR_SOURCES
    legacy = linear_source or d.source_game in {'halo1', 'halo2'}
    notes = list(d.diagnostics)
    tags = getattr(project, 'tags_directory', None)
    if d.source_game == 'halo4' and d.family == 'unlit' and d.reflection is not None:
        # H2AMP lacks constant_reflection. Blinn can add the unlit RGB as
        # full-strength glow while the cubemap still follows the view.
        rgb = d.base_color if d.emission is None else expr('ADD_COLOR', d.base_color, d.emission)
        d = replace(d, family='surface', emission=rgb, extensions={
            **d.extensions, 'h4_reflective_constant': True, 'emission_rgb': (rgb, (1., 1., 1.))})
        notes.append(Diagnostic('h4_constant', 'The unlit color and glow are combined into one texture to retain cubemap reflection'))
    if 'reach_cutout' in d.extensions:
        d = replace(d, alpha_test=False)
        notes.append(Diagnostic('clip_blend', 'Cutout coverage is baked into continuous opacity. Depth sorting may differ'))
    if (d.extensions.get('reach_material_model') == 'none' and d.emission is not None
            and d.reflection is None and (d.alpha_test or d.blend_mode in {'opaque', 'additive'})):
        # Reach's unlit sky cards have a black diffuse term. Blinn clip
        # would multiply their glow by black. Constant clip has independent
        # RGB glow and a separate cutout, so the entire texture survives.
        d = replace(d, family='unlit')
    change = d.extensions.get('change_color') if legacy else None
    runtime = change.get('runtime_slots', ()) if change else ()
    change_template = None
    if change and (d.source_game == 'halo1' or runtime):
        # Blinn's pcc_amount_map samples object color A only. There is no
        # change-map variant with both self-illumination and reflection.
        primary = change['count'] == 1 if d.source_game == 'halo1' else 0 in runtime
        if primary and d.family != 'unlit' and (d.reflection is None or d.emission is None):
            variant = 'reflection_' if d.reflection is not None else 'selfillum_' if d.emission is not None else ''
            candidate = f'srf_blinn_{variant}colorchangemap'
            available = find_shader_tag(tags, candidate) if tags else target_game == 'halo4' or not variant
            if available:
                change_template = candidate
        if change_template:
            notes.append(Diagnostic('change_color', 'The destination applies the primary object tint to albedo luminance'))
        if linear_source or d.source_game == 'halo2':
            omitted = ', '.join(str(index + 1) for index in runtime if index or not change_template)
            if omitted:
                notes.append(Diagnostic('change_color', f'No compatible Blinn controls for object color slots {omitted}. These tints are omitted'))
        elif not change_template:
            notes.append(Diagnostic('change_color', 'No compatible Blinn template for this object color and map combination. The base remains untinted'))
    if legacy and d.alpha_test and (change_template or (d.emission is not None and d.reflection is not None)):
        # Both kits lack these combinations with ALPHA_CLIP. Retain all maps
        # and threshold the authored coverage before using the blend pass.
        d = replace(d, alpha_test=False, blend_mode='alpha_blend',
                    opacity=expr('SUBTRACT', 1., expr('LESS_THAN', d.opacity, d.alpha_threshold)))
        notes.append(Diagnostic('clip_blend', 'Cutout coverage uses thresholded color alpha with blending. Depth writing and sorting can differ'))
    if d.family == 'glass' and d.emission is None and not d.alpha_test:
        template = 'srf_glass'
        if 'h4_fresnel' not in d.extensions:
            notes.append(Diagnostic('glass_response', 'Glass retains native transparency and reflection; Fresnel and refraction use destination defaults'))
    elif d.family == 'unlit' or (d.extensions.get('h3_from_diffuse') and d.alpha_test and d.reflection is None):
        if d.family != 'unlit':
            d = replace(d, family='unlit')
        template = 'srf_constant_clip' if d.alpha_test else 'srf_constant'
    elif change_template:
        template = change_template
    elif (('h4_modulated_glow' in d.extensions or 'h2a_glow' in d.extensions) and d.emission is not None
          and not d.alpha_test and d.reflection is None
          and (not tags or find_shader_tag(tags, 'srf_blinn_reflection_selfillum'))):
        # Preserve the colored albedo modulation, RGB specular and detail
        # normal together. The standalone SpGlSi shader would add light
        # independently. The unused reflection pass has zero intensity.
        template = 'srf_blinn_reflection_selfillum'
    elif (linear_source or d.source_game == 'halo2') and d.emission is not None and not d.alpha_test and d.reflection is None:
        # The standalone SpGlSi variant adds light independently.
        # The similarly named SELFILLUM_MOD multiplies it by the base texture.
        template = 'srf_blinn_selfillum'
    elif ('emission_mask' in d.extensions and not d.alpha_test and d.reflection is None
          and (not tags or find_shader_tag(tags, 'srf_char_blinn_selfillum'))):
        # Character Blinn modulates albedo and has a single packed control
        # map. Without REFLECTION its blue channel carries self-illumination.
        template = 'srf_char_blinn_selfillum'
    elif d.emission is not None and not d.alpha_test and d.reflection is None:
        # Independent sampling for the emission mask; the H4 implementation
        # still multiplies that mask by albedo and a constant emission tint.
        template = 'srf_blinn_selfillum_mod'
    elif d.emission is not None:
        template = 'srf_blinn_selfillum_clip' if d.alpha_test else 'srf_char_blinn_reflection_selfillum'
        if linear_source and d.reflection is not None and (
                'detail_normal' in d.extensions or 'h3_spec_tint' in d.extensions):
            # Character Blinn lacks separate detail normal and RGB specular samplers.
            template = 'srf_blinn_reflection_selfillum'
        if d.alpha_test and d.reflection is not None:
            raise UnsupportedMaterial('Combined cutout, reflection and emission needs a dedicated Halo 4 template mapping')
    elif d.alpha_test:
        template = 'srf_blinn_reflection_clip' if d.reflection is not None else 'srf_blinn_clip'
    elif 'h2a_roughness' in d.extensions or (legacy and d.blend_mode != 'opaque' and 'h4_spec_without_detail' not in d.extensions):
        # The PBR diffuse already includes baked detail. COLOR_DETAIL
        # would multiply highlights by opacity and require a dummy sampler.
        template = 'srf_blinn_reflection' if d.reflection is not None else 'srf_blinn'
    else:
        template = 'srf_blinn_twotone_detail_reflection' if d.reflection is not None else 'srf_blinn_twotone_detail'
    if d.family != 'unlit' and (d.alpha_test or d.emission is not None):
        notes.append(Diagnostic('specular_tint',
            'The selected template has one specular tint; a separate glancing tint is approximated'))
    if tags:
        alternatives = {'srf_blinn_selfillum_mod': ('srf_blinn_selfillum',)}
        if (linear_source or d.source_game == 'halo2') and d.reflection is None:
            # A reduced kit may only include the reflective variant. Its cube
            # can be disabled without inventing a source bitmap or losing maps.
            alternatives.update({
                'srf_blinn_twotone_detail': ('srf_blinn_twotone_detail_reflection',),
                'srf_blinn_clip': ('srf_blinn_reflection_clip',),
                'srf_blinn_selfillum': ('srf_blinn_selfillum_mod', 'srf_char_blinn_reflection_selfillum'),
            })
        if linear_source:
            alternatives.update({
                'srf_blinn_reflection_selfillum': ('srf_char_blinn_reflection_selfillum',),
                'srf_char_blinn_reflection_selfillum': ('srf_blinn_reflection_selfillum',),
            })
        choices = (template, *alternatives.get(template, ()))
        available = next((name for name in choices if find_shader_tag(tags, name)), None)
        if available is None:
            raise UnsupportedMaterial(f'The destination kit is missing {template}.material_shader')
        template = available
    if (d.emission is not None and d.family != 'unlit' and 'emission_mask' not in d.extensions
            and not d.extensions.get('h4_reflective_constant')
            and (not {'h4_modulated_glow', 'h2a_glow'}.intersection(d.extensions) or template == 'srf_blinn_selfillum')):
        mode = 'adds light independently' if template == 'srf_blinn_selfillum' else 'modulates albedo'
        notes.append(Diagnostic('emission_mask',
            f'The destination {mode} with one mask and a constant tint. Varying emission hues use an average tint'))
    return ConversionPlan(target_game, template, d, notes)


def _emission_rgb(d, builder, *, unlit=False):
    # Keep constant tint in the tag. Normalize overbright layered or detail
    # emission before the 8-bit bake and restore its gain in the shader.
    key = 'h4_unlit_emission' if unlit and 'h4_unlit_emission' in d.extensions else 'emission_rgb'
    rgb, tint = d.extensions.get(key, (d.emission, (1., 1., 1.)))
    rgb = builder.signal(rgb)
    pixels = builder.baker.evaluate(rgb, resample=True)[0]
    scale = max(1., float(pixels.max()))
    if scale > 1.:
        rgb = builder.signal(mul(rgb, 1. / scale))
    return rgb, tuple(float(c * scale) for c in tint[:3]), pixels.mean(axis=0)


def _illumination(d, builder, independent, color):
    """Fit RGB emission to the destination's one scalar mask and one tint."""
    layers = d.extensions.get('emission_layers', ())
    if len(layers) == 1:
        mask, tint = layers[0]
        mask = builder.signal(mask)
        tint = tint[:3]
    else:
        # Derive brightness before multiplying by a constant tint. This keeps
        # weakly tinted masks from quantizing to black in an 8-bit control map.
        rgb, tint, mean = _emission_rgb(d, builder)
        peak = max(float(mean.max()), 1e-8)
        if len(mean) == 1:
            mean = (mean[0],) * 3
        tint = [float(c * value / peak) for c, value in zip(tint, mean)]
        mask = builder.signal(expr('MAXIMUM', expr('MAXIMUM', channel(rgb), channel(rgb, 1)), channel(rgb, 2)))
    if not independent:
        # REFLECTION and CLIP variants multiply by albedo. Compensate with
        # the mean albedo under the emitting pixels, excluding unlit areas.
        weight = builder.baker.evaluate(mask, resample=True)[0].mean()
        if weight > 0:
            try:
                lit = builder.baker.evaluate(builder.signal(mul(mask, color)), resample=True)[0]
                albedo = lit.mean(axis=0) / weight
            except ValueError:
                # Different UV sets cannot be matched without a mesh bake.
                albedo = builder.baker.evaluate(color)[0].mean(axis=0)
                builder.baker.notes.add('Glow uses average albedo across the material because sampling differs')
            tint = [float(c / a) if a > .001 else float(c) for c, a in zip(tint, albedo)]
    gain = max(1., max(tint))
    # Both kits' srf_blinn_selfillum.fx apply si_intensity twice.
    return mask, tuple(c / gain for c in tint) + (1.,), gain ** .5 if independent else gain


def _pbr_glow(plan, builder):
    """Factor H2AMP glow into Blinn's albedo, diffuse intensity and SI mask."""
    base, metal, mask, tint, gain = plan.description.extensions['h2a_glow']
    # In PBR only diffuse is attenuated by (1 - metallic). For constant
    # metalness the diffuse intensity can express that factor independently.
    diffuse = builder.signal(expr('MAXIMUM', 0., expr('SUBTRACT', 1., metal)))
    values = builder.baker.evaluate(diffuse, resample=True)[0]
    if float(values.max() - values.min()) < 1e-6:
        return base, float(values.min()), (mask, tint, gain)
    # Blinn scales both terms by the same texture. On emitting metals keep
    # a small amount of colour, limiting mask amplification to 16x so the
    # 8-bit mask can still represent dim glow elsewhere on the same object.
    weight = expr('MAXIMUM', diffuse, expr('MULTIPLY', mask, 1. / 16.))
    adjusted = builder.signal(expr('DIVIDE', mask, expr('MAXIMUM', weight, 1e-8)))
    peak = max(1., float(builder.baker.evaluate(adjusted, resample=True)[0].max()))
    if peak >= 16.:
        plan.diagnostics.append(Diagnostic('h2a_glow',
            'Glowing metals retain up to 1/16 diffuse colour so Blinn can reproduce their glow'))
    return mul(base, weight), 1., (expr('DIVIDE', adjusted, peak), tint, gain * peak)


def _pbr_range(builder, signal, gain, *, color=False):
    # Dielectrics often have a linear F0 of 0.04 ** 2.2. Storing that
    # directly in an 8-bit material map would erase the entire highlight.
    signal = builder.signal(signal)
    peak = float(builder.baker.evaluate(signal, resample=True)[0].max())
    if 0. < peak < .1 or peak > 1.:
        signal = mul(signal, 1. / peak) if color else expr('DIVIDE', signal, peak)
        gain *= peak
    return signal, gain


def write(plan, builder):
    d, tree = plan.description, builder.tree
    gen3 = d.source_game in GEN3_GAMES
    linear_source = d.source_game in LINEAR_SOURCES
    pbr = 'h2a_roughness' in d.extensions
    resource = utils.add_node_from_resources(GAME_PROFILES[plan.target_game].library, plan.template)
    if resource is None:
        raise UnsupportedMaterial(f'no compatible target resource: {plan.template}')
    if plan.template == 'srf_glass' and 'h4_specular_pair' in d.extensions:
        from ...tags.material import expose_material_bitmaps
        private = expose_material_bitmaps(resource, ('specular_map',))
        if private != resource:
            builder.groups.append(private)
            resource = private
    target = tree.nodes.new('ShaderNodeGroup')
    target.node_tree = resource
    target['foundry_material_shader_path'] = plan.template
    # Some source-built groups have an intentionally empty preview menu.
    # Keep the authored tag mode even when that menu cannot represent it.
    target['foundry_material_blend_mode'] = d.blend_mode
    compiled = bool(resource.get('foundry_source_compiled'))
    if compiled:
        target.node_tree = resource.copy()
        target.node_tree['foundry_source_instance'] = True
        target.node_tree.use_fake_user = False
        builder.groups.append(target.node_tree)

    def has_texture(name):
        if not compiled:
            return target.inputs.get(name) is not None
        return any(n.type in {'TEX_IMAGE', 'TEX_ENVIRONMENT'} and
                   parameter_key(n.get('foundry_material_parameter', '')) == parameter_key(name) and
                   not n.get('foundry_preview_only') for n in target.node_tree.nodes)
    plan.diagnostics.append(Diagnostic('static_texture_bake',
        'Composed textures are baked to 8-bit TIFFs; source texture files are preserved'))

    def set_value(name, value, required=False):
        port = target.inputs.get(name)
        if port is None:
            if required:
                raise UnsupportedMaterial(f'{plan.template} does not expose required control {name}')
            return
        put(tree, port, value)

    def bind(name, texture, *, alpha=False):
        if not compiled:
            port = target.inputs.get(name)
            if port is None:
                raise UnsupportedMaterial(f'{plan.template} does not expose required texture {name}')
            tree.links.new(texture.outputs['Color'], port)
            if alpha and texture.outputs.get('Alpha') is not None and target.inputs.get(name + '_alpha') is not None:
                tree.links.new(texture.outputs['Alpha'], target.inputs[name + '_alpha'])
            return
        # Source-built templates sample inside their private group. Populate
        # those samples and their export transform metadata, not just sockets.
        group = target.node_tree
        samples = [n for n in group.nodes if n.type in {'TEX_IMAGE', 'TEX_ENVIRONMENT'}
                   and parameter_key(n.get('foundry_material_parameter', '')) == parameter_key(name)
                   and not n.get('foundry_preview_only')]
        if not samples:
            raise UnsupportedMaterial(f'{plan.template} has no authored sample for {name}')
        image = texture.image.copy()
        builder.images.append(image)
        image['foundry_bitmap_export_source'] = texture.image
        original_space = bitmap_color_space_id(image)
        # Shader source performs its own gamma decoding, as in material_source_io.
        set_bitmap_color_space(image, DATA)
        mapping = texture.inputs['Vector'].links[0].from_node
        uv = mapping.inputs['Vector'].links[0].from_node.uv_map
        for old in group.nodes:
            if parameter_key(old.get('foundry_material_transform', '')) == parameter_key(name):
                del old['foundry_material_transform']
        coord = group.nodes.new('ShaderNodeUVMap'); coord.uv_map = uv
        transform = group.nodes.new(mapping.bl_idname)
        if _is_texture_tiling(mapping):
            transform.node_tree = mapping.node_tree
            for source, destination in zip(mapping.inputs, transform.inputs):
                if source.name != 'Vector':
                    destination.default_value = source.default_value
        else:
            transform.inputs['Scale'].default_value = mapping.inputs['Scale'].default_value
            transform.inputs['Location'].default_value = mapping.inputs['Location'].default_value
        transform['foundry_material_transform'] = samples[0]['foundry_material_parameter']
        group.links.new(coord.outputs[0], transform.inputs['Vector'])
        for sample in samples:
            if sample.get('foundry_source_alpha'):
                raise UnsupportedMaterial('Separate internal alpha sampling requires an explicit mapping')
            sample.image = image
            sample['foundry_source_color_space_id'] = original_space
            sample.extension = texture.extension
            sample.interpolation = texture.interpolation
            group.links.new(transform.outputs[0], sample.inputs['Vector'])

    # Baked maps are intentionally materialized even for constants: an
    # unlinked Blender socket is not a bitmap override in the exported tag.
    # COLOR_DETAIL always multiplies specular by color alpha. The generated
    # specular map already includes the source alpha where applicable.
    opacity = d.opacity
    base = d.base_color
    layers = d.extensions.get('albedo_layers')
    diffuse = 1.
    modulated_glow = d.extensions.get('h4_modulated_glow')
    if 'h2a_glow' in d.extensions and plan.template != 'srf_blinn_selfillum':
        base, diffuse, modulated_glow = _pbr_glow(plan, builder)
    metal = d.extensions.get('h4_metal', d.extensions.get('reach_metal', 0.))
    if 'h4_albedo' in d.extensions and d.family != 'unlit' and target.inputs.get('diffuse_intensity') is not None:
        # Keep the unscaled color for metallic highlights, including black
        # diffuse. Only combine detail into RGB if the replacement lacks a slot.
        gain = d.extensions['h4_diffuse']
        if isinstance(gain, (int, float)) and 0. <= gain <= 1.:
            layers = d.extensions['h4_albedo']
            base, detail = layers
            if plan.template.endswith('_colorchangemap'):
                base = d.extensions.get('h4_uncolored', base)
            if not has_texture('color_detail_map') and detail != NEUTRAL_DETAIL:
                base = mul(mul(base, detail), 2. ** 2.2)
            diffuse = gain
    if 'reach_albedo' in d.extensions and not d.extensions.get('h3_from_diffuse') and d.family != 'unlit':
        # Reach and Blinn both tint highlights from albedo before diffuse
        # scaling. Even at zero diffuse gain a metal needs the original RGB.
        gain = d.extensions['reach_diffuse']
        if target.inputs.get('diffuse_intensity') is not None and isinstance(gain, (int, float)) and 0. <= gain <= 1.:
            base, layers = d.extensions['reach_albedo']
            diffuse = gain
    # Gen3 from_diffuse consumes the albedo, leaving no diffuse light.
    # Reflective Blinn variants multiply their glow by albedo. Carry the
    # consumed RGB there and disable diffuse lighting to preserve its hue.
    glow_base = ((d.extensions.get('h3_from_diffuse') or d.extensions.get('h4_reflective_constant')) and d.family != 'unlit'
                 and plan.template != 'srf_blinn_selfillum')
    if glow_base:
        base, glow_tint, _ = _emission_rgb(d, builder)
    if linear_source and d.family == 'unlit':
        # The constant shader multiplies emission by color alpha, and its
        # clip threshold is hardcoded to 254.5/255 in both kits.
        if d.alpha_test:
            opacity = expr('SUBTRACT', 1., expr('LESS_THAN', opacity, d.alpha_threshold))
        elif d.blend_mode in {'opaque', 'additive'} and 'h4_unlit_emission' not in d.extensions:
            opacity = 1.
        elif d.source_game == 'halo2a' and d.emission is not None and 'h4_unlit_emission' not in d.extensions:
            # A flattened effect already includes its masks. Feeding that
            # colour to constant's SI slot applies opacity a second time.
            combined = builder.signal(expr('ADD_COLOR', base, d.emission))
            diffuse = max(1., float(builder.baker.evaluate(combined, resample=True)[0].max()))
            base = mul(combined, 1. / diffuse)
            d = replace(d, emission=None)
            plan.diagnostics.append(Diagnostic('h2a_constant',
                'The unlit texture includes glow to preserve opacity. Bloom can differ'))
    detail_color = NEUTRAL_DETAIL
    detail_alpha = 1.
    detail_specular = has_texture('color_detail_map') and 'h4_spec_without_detail' in d.extensions
    if has_texture('color_detail_map'):
        if detail_specular:
            # Both Blinn detail variants multiply specular by the base
            # alpha and the weighted detail alpha. Keep these separate so
            # a second UV set never needs folding into the specular bitmap.
            detail_alpha = d.extensions['h4_detail_mask']
            if 'uv2' in d.template:
                plan.diagnostics.append(Diagnostic('h4_detail_uv',
                    'The preview retains secondary UVs. The destination Blinn shader samples the primary UV set'))
        elif linear_source or d.source_game == 'halo1':
            opacity = 1.
        # Both Gen3 and Blinn multiply linear base and detail by 2 ** 2.2.
        # Preserve the two native samplers and their independent UVs.
        if linear_source and layers is not None:
            base, detail_color = layers
    # H4 constant variants add a separate diffuse texture to self-illumination.
    # Keep that contribution and let the target multiply glow by color alpha once.
    omit_diffuse = d.family == 'unlit' and d.source_game not in MATERIAL_GAMES
    color = builder.bitmap(base if not omit_diffuse else (0., 0., 0., 1.),
                           'color_map', opacity, color=True, usage='Diffuse Map')
    bind('color_map', color, alpha=True)
    if plan.template.endswith('_colorchangemap'):
        change = d.extensions['change_color']
        bind('color_change_map', builder.bitmap(channel(change['mask']), 'color_change_map', 1.))
        set_value('color_change_map_curve', 1.)
        primary = change['colors'][0]
        for port in target.inputs:
            if port.name == 'Primary Change Color':
                put(tree, port, primary if port.type == 'RGBA' else primary.node.outputs['Alpha'])
    set_value('albedo_tint', (1., 1., 1., 1.))
    set_value('diffuse_intensity', 0. if omit_diffuse or glow_base else diffuse)
    set_value('material is two-sided', d.two_sided)
    if target.inputs.get('blend mode') is not None and target.inputs['blend mode'].default_value != '':
        mode = d.blend_mode
        if d.source_game in MATERIAL_GAMES:
            from ...tags.material import SUPPORTED_BLEND_MODES
            if mode not in SUPPORTED_BLEND_MODES:
                mode = 'alpha_blend'
                target['foundry_preview_blend_mode'] = mode
        set_value('blend mode', mode)
    set_value('clip_threshold', d.alpha_threshold)
    has_specular_map = False
    control_specular = d.specular_mask
    reflection_mask = d.reflection_mask
    gloss = .5
    if d.family != 'unlit':
        detail = d.extensions.get('detail_normal')
        detail_key = next((key for key in ('detail_normal_map', 'normal_detail_map') if has_texture(key)), None)
        from .common import combined_normal
        normal = builder.bitmap(combined_normal(d, plan) if detail is not None and detail_key is None else d.normal,
                                'normal_map', usage='ZBrush Bump Map (from Bump Map)')
        bind('normal_map', normal)
        has_specular_map = has_texture('specular_map')
        specular_map = d.extensions['h4_spec_without_detail'] if detail_specular else d.specular_mask
        specular_color = d.specular_color
        if has_specular_map:
            control_specular = 1.
        split_specular = ('h4_specular_pair' in d.extensions and ('h4_albedo' in d.extensions or pbr)
                          and has_specular_map and has_texture('control_map_spglrf')
                          and plan.template != 'srf_blinn_twotone_detail')
        if split_specular:
            # Both shaders sample RGB specular separately from control R.
            # Keep their independent coordinates. Nonreflective twotone
            # detail only exposes a control map in the Blender preview.
            specular_map, control_specular = d.extensions['h4_specular_pair']
        elif pbr and has_specular_map and 'h4_specular_pair' in d.extensions:
            specular_map = mul(*d.extensions['h4_specular_pair'])
        elif 'h3_spec_tint' in d.extensions:
            tint = d.extensions['h3_spec_tint']
            if has_specular_map:
                # Standard Blinn samples RGB specular, preserving spatial
                # tint. Its single RGB texture also affects grazing light.
                specular_map = mul(specular_map, tint)
            else:
                pixels = builder.baker.evaluate(builder.signal(tint), resample=True)[0]
                specular_color = tuple(float(c * v) for c, v in zip(specular_color, pixels.mean(axis=0))) + (1.,)
                plan.diagnostics.append(Diagnostic('h3_specular_tint',
                    'The packed Blinn mask has one specular channel. Its tint uses the bitmap average'))
        gamma = d.extensions.get('specular_tint_gamma', 1.)
        for key, tint in (('specular_color', specular_color), ('glancing_specular_color', d.glancing_specular_color)):
            set_value(key, tuple(max(0., c) ** gamma for c in tint[:3]) + (1.,))
        specular_gain = d.specular_intensity
        if pbr:
            if has_specular_map:
                specular_map, specular_gain = _pbr_range(builder, specular_map, specular_gain, color=True)
            else:
                control_specular, specular_gain = _pbr_range(builder, control_specular, specular_gain)
        set_value('specular_intensity', specular_gain)
        # H4 stores inverse power at the gloss map's white/black endpoints.
        # Preserve spatial roughness in specular alpha (plain Blinn) or G
        # (control-map variants), instead of silently reverting to defaults.
        inverse = builder.signal(expr('DIVIDE', 1., expr('MAXIMUM', d.specular_power, 1e-6)))
        powers, _, _, _ = builder.baker.evaluate(inverse, resample=True)
        if float(powers.min()) < 1e-5 or float(powers.max()) > 1.:
            plan.diagnostics.append(Diagnostic('specular_range', 'Specular power is limited to the destination shader range [1, 100000]'))
        lower, upper = max(1e-5, min(1., float(powers.min()))), max(1e-5, min(1., float(powers.max())))
        set_value('specular_power_min', lower)
        set_value('specular_power_max', upper)
        if upper - lower > 1e-7:
            gloss = expr('SUBTRACT', 1., expr('DIVIDE', expr('SUBTRACT', expr('MINIMUM', expr('MAXIMUM', inverse, lower), upper), lower), upper - lower))
        set_value('specular_mix_albedo', metal)
        set_value('diffuse_alpha_mask_specular', 0.)
        set_value('detail_alpha_mask_specular', float(detail_specular))
        set_value('detail_normals', detail is not None and detail_key is not None)
        detail_texture = None
        if detail is not None and detail_key is not None:
            detail_texture = builder.bitmap(detail, detail_key, usage='ZBrush Bump Map (from Bump Map)')
            bind(detail_key, detail_texture)
        if has_texture('color_detail_map'):
            bind('color_detail_map', builder.bitmap(detail_color, 'color_detail_map', detail_alpha, color=True, usage='Detail Map'), alpha=True)
        if has_specular_map:
            # With independent control sampling G carries gloss and can
            # use different UV coordinates from specular RGB.
            specular_alpha = 1. if split_specular else gloss
            bind('specular_map', builder.bitmap(specular_map, 'specular_map', specular_alpha), alpha=True)
        set_value('reflection_color', d.reflection_color)
        reflection_gain = d.reflection_intensity if d.reflection is not None else 0.
        if pbr and reflection_mask is not None:
            reflection_mask, reflection_gain = _pbr_range(builder, reflection_mask, reflection_gain)
            # H2AMP lights the cube with diffuse irradiance. Its facing F0
            # is already in B; the default Blinn Fresnel would zero it.
            set_value('fresnel_mask_reflection', 0.)
            set_value('reflection_normal', 1.)
        set_value('reflection_intensity', reflection_gain)
        set_value('diffuse_mask_reflection', float(pbr))
        for name, value in d.extensions.get('h4_fresnel', {}).items():
            set_value(name, value)
        if d.reflection is not None:
            if gen3:
                # Gen3 scales the cube by the active specular lobe. Blinn's
                # reflection gain is independent of its direct highlight.
                peak = max(d.reflection_intensity, d.glancing_reflection_intensity or 0.)
                set_value('reflection_intensity', peak * d.extensions.get('cubemap_specular_coefficient', 1.))
                set_value('fresnel_mask_reflection', 1. - d.reflection_intensity / peak if peak else 0.)
            elif d.source_game == 'halo2':
                # Default Blinn Fresnel suppresses all face-on reflections.
                # Preserve the imported face and edge gains under the mask.
                face = d.reflection_intensity
                edge = d.glancing_reflection_intensity if d.glancing_reflection_intensity is not None else face
                peak = max(face, edge)
                set_value('reflection_intensity', peak)
                set_value('fresnel_mask_reflection', 1. - min(face, edge) / peak if peak > 0 else 0.)
                if plan.template != 'srf_glass':
                    set_value('fresnel_inv', float(edge > face))
                    set_value('fresnel_power', 1.)
                    set_value('fresnel_intensity', 1.)
            reflection = builder.cubemap(d.reflection)
            if reflection is not None:
                bind('reflection_map', reflection, alpha=True)
            else:
                set_value('reflection_intensity', 0.)

    illumination = 1.
    if (linear_source or d.source_game == 'halo2') and d.emission is not None:
        if d.family == 'unlit' or glow_base:
            if glow_base:
                tint = glow_tint
            else:
                rgb, tint, _ = _emission_rgb(d, builder, unlit=True)
                bind('selfillum_map', builder.bitmap(rgb, 'selfillum_map', 1., color=True, usage='Self-Illum Map'))
            gain = max(1., max(tint))
            tint = tuple(c / gain for c in tint) + (1.,)
        elif modulated_glow is not None and plan.template != 'srf_blinn_selfillum':
            # Both shaders multiply the same albedo. Keep the original
            # mask, including the red modulation texture, independent of it.
            illumination, tint, gain = modulated_glow
            illumination = builder.signal(illumination)
        else:
            illumination, tint, gain = _illumination(
                d, builder, plan.template == 'srf_blinn_selfillum', color.outputs['Color'])
        set_value('si_color', tint)
        set_value('si_intensity', gain)
        set_value('si_amount', 1.)
    elif 'emission_mask' in d.extensions:
        # Keep the CE green channel independent of tint, base color and
        # gamma conversion. Packing it through a color TIFF loses precision.
        illumination, tint = d.extensions['emission_mask']
        illumination = builder.signal(illumination)
        set_value('si_color', tint)
        set_value('si_intensity', 1.)
        set_value('si_amount', 1.)
    elif d.emission is not None:
        modulated = d.source_game == 'halo1' and 'emission_from_base' in d.extensions and plan.template != 'srf_blinn_selfillum'
        emission = builder.bitmap(d.extensions['emission_from_base'] if modulated else d.emission,
                                  'selfillum_mod_map' if compiled else 'selfillum_map',
                                  1., color=True, usage='Self-Illum Map')
        set_value('si_color', (1., 1., 1., 1.))
        set_value('si_intensity', 1.)
        set_value('si_amount', 1.)
        if d.family == 'unlit':
            bind('selfillum_map', emission)
        else:
            # H4's SELFILLUM_MOD assigns a sampled vector to control_mask.a,
            # implicitly taking red. Supply a grayscale mask, never RGB whose
            # green/blue emission would disappear. Compensate tint for average
            # albedo, while reporting that spatial hue/albedo cannot be exact.
            pixels, _, _, _ = builder.baker.evaluate(emission.outputs['Color'])
            tint = pixels.mean(axis=0)
            peak = max(float(tint.max()), 1e-8)
            average_albedo = (1., 1., 1.)
            if not modulated and plan.template != 'srf_blinn_selfillum':
                albedo, _, _, _ = builder.baker.evaluate(color.outputs['Color'])
                average_albedo = albedo.mean(axis=0)
            tint = [float(v / peak) / max(float(a), .001) for v, a in zip(tint, average_albedo)]
            intensity = max(max(tint), 1.)
            set_value('si_color', tuple(v / intensity for v in tint) + (1.,))
            set_value('si_intensity', intensity)
            separate = tree.nodes.new('ShaderNodeSeparateColor')
            tree.links.new(emission.outputs['Color'], separate.inputs[0])
            maximum = tree.nodes.new('ShaderNodeMath'); maximum.operation = 'MAXIMUM'
            tree.links.new(separate.outputs[0], maximum.inputs[0]); tree.links.new(separate.outputs[1], maximum.inputs[1])
            maximum2 = tree.nodes.new('ShaderNodeMath'); maximum2.operation = 'MAXIMUM'
            tree.links.new(maximum.outputs[0], maximum2.inputs[0]); tree.links.new(separate.outputs[2], maximum2.inputs[1])
            illumination = maximum2.outputs[0]
    else:
        set_value('si_intensity', 0.)
    if d.emission is not None and has_texture('selfillum_mod_map'):
        bind('selfillum_mod_map', builder.bitmap(illumination, 'selfillum_mask', 1.,
                                                color=d.source_game != 'halo1', usage='Self-Illum Map'))
        illumination = 1.
    control_name = next((n for n in ('control_map_spglrfsi', 'control_map_spglsi', 'control_map_spglrf') if has_texture(n)), None)
    if control_name is not None:
        combine = tree.nodes.new('ShaderNodeCombineColor')
        # Standard Blinn multiplies specular_map by control.r; character Blinn
        # has only control.r. Never apply the source mask twice.
        put(tree, combine.inputs[0], builder.signal(control_specular))
        put(tree, combine.inputs[1], builder.signal(gloss))
        # The character group keeps the same socket name with or without a
        # cube. Its shader repurposes B for glow when reflection is off.
        blue_illum = control_name == 'control_map_spglsi' or plan.template == 'srf_char_blinn_selfillum'
        if reflection_mask is None:
            if d.source_game in MATERIAL_GAMES and d.reflection is None:
                reflection_mask = 0.
            else:
                reflection_mask = d.specular_mask if gen3 and d.reflection is not None else 1.
        if d.reflection_mask is not None and 'reflection_gamma' in d.extensions:
            # H2 applies the reflection mask before decoding its cubemap
            # pass. Blinn multiplies the already decoded cube by control B.
            reflection_mask = expr('POWER', reflection_mask, d.extensions['reflection_gamma'])
        put(tree, combine.inputs[2], illumination if blue_illum else builder.signal(reflection_mask))
        alpha = 1. if blue_illum else illumination
        bind(control_name, builder.bitmap(combine.outputs[0], control_name, alpha), alpha=True)
    if d.family != 'unlit':
        from ...tags.material_normals import setup_material_normals, adapt_socket
        if compiled:
            conventions = {'normal_map': d.normal_convention}
            if detail_texture is not None:
                conventions[detail_key] = d.extensions.get('detail_normal_convention', d.normal_convention)
            setup_material_normals(None, tree, target, {}, conventions)
        else:
            adapt_socket(tree, normal.outputs['Color'], [target.inputs['normal_map']], d.normal_convention, 'normal_map')
            if detail_texture is not None:
                adapt_socket(tree, detail_texture.outputs['Color'], [target.inputs[detail_key]],
                             d.extensions.get('detail_normal_convention', d.normal_convention), detail_key)
    return target
