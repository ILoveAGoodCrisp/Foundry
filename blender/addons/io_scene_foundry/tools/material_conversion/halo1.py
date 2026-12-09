"""CE model/environment packing and static transparent surfaces."""
from ... import utils
from ...bitmap_usage import H1_BASE_ALPHA, H1_BITMAP_PACKING, H1_CUTOUT_BUMP, H1_MULTIPURPOSE
from ...rendering.halo1_preview import CUTOUT_PACKING, ENVIRONMENT_PACKING
from ..material_bitmap_mapping import _uv_transform, texture_is_uniform, texture_sources
from .model import MaterialDescription, ConversionPlan, Diagnostic, UnsupportedMaterial, expression as expr
from .common import (Inputs, WHITE, BLACK, NORMAL, NEUTRAL_DETAIL, name, mul, mix, channel,
                     lighting_note, new_group, set_value, bind, bake_note, combined_normal, scalar)


OBJECT_CHANGE_COLORS = {'Primary Color', 'Secondary Color', 'Tertiary Color', 'Quaternary Color'}


def recognizes(source):
    return source.type == 'GROUP' and source.node_tree is not None and name(source).startswith('foundry_h1.')


def read(material, source, *, source_game='halo1'):
    i = Inputs(source)
    family = name(source).split('.', 1)[-1]
    if family == 'shader_transparent_glass':
        d = MaterialDescription('halo1', name(source), family='glass', blend_mode='alpha_blend')
        d.base_color = mul(mul(i.get('diffuse map', WHITE), i.get('diffuse detail map', NEUTRAL_DETAIL)), 2. ** 2.2)
        d.opacity = i.get('diffuse map alpha', .5)
        d.normal = i.get('bump map', NORMAL)
        d.specular_color = i.constant('perpendicular tint color', WHITE)
        d.glancing_specular_color = i.constant('parallel tint color', d.specular_color)
        if i.linked('reflection map'):
            d.reflection = i.get('reflection map')
        d.reflection_color = d.specular_color
        d.reflection_intensity = float(i.constant('perpendicular brightness', 1.))
        lighting_note(d)
        return d
    if family not in {'shader_model', 'shader_environment'}:
        raise UnsupportedMaterial(f'CE {family} needs a specialised mapping')
    model = family == 'shader_model'
    d = MaterialDescription('halo1', name(source), two_sided=bool(i.constant('Two-Sided', False)))
    base = i.get('Base Map', WHITE)
    alpha = i.get('Base Map Alpha', 1.)
    d.alpha_test = not i.constant('Not Alpha-Tested', True) if model else bool(i.constant('Alpha Tested', False))
    d.opacity = alpha
    d.blend_mode = 'alpha_blend' if i.constant('Alpha-Blended Decal', False) else 'opaque'
    d.normal = i.get('Bump Map', NORMAL) if i.constant('Bump Strength', 0.) else NORMAL
    d.specular_color = i.constant(('Perpendicular Tint Color', 'Perpendicular Color'), WHITE)
    d.glancing_specular_color = i.constant(('Parallel Tint Color', 'Parallel Color'), d.specular_color)
    d.specular_intensity = float(i.constant('Brightness', 1. if model else 0.))
    if model:
        multipurpose = i.get('Multipurpose Map', (1., 0., 1., 1.))
        auxiliary, reflection, change = channel(multipurpose), channel(multipurpose, 2), i.get('Multipurpose Map Alpha', 0.)
        if i.constant('Multipurpose Map Uses OG Xbox Channel Order', False):
            auxiliary, reflection, change = i.get('Multipurpose Map Alpha', 0.), channel(multipurpose), channel(multipurpose, 2)
        d.specular_mask = reflection
        base = mul(base, mix(WHITE, i.get('Primary Change Color', WHITE), change))
        d.diagnostics.append(Diagnostic('change_color', 'CE static change colour is baked; object-driven changes require a native-compatible route'))
        if i.linked('Animation Color Lower Bound', 'Animation Color Upper Bound') or any(i.constant('Animation Color Lower Bound', BLACK)[:3]) or any(i.constant('Animation Color Upper Bound', BLACK)[:3]):
            tint = mix(i.get('Animation Color Lower Bound', BLACK), i.get('Animation Color Upper Bound', BLACK), i.get('Animation Color Bound Factor', 0.))
            d.emission = mul(channel(multipurpose, 1), tint)
        mask_name = i.constant('Detail Mask', 'none')
        mask = {'none': 1., 'reflection mask': reflection, 'self-illumination mask': channel(multipurpose, 1),
                'change-color mask': change, 'multipurpose map alpha': auxiliary}.get(mask_name.removesuffix(' inverse'))
        if mask is None:
            raise UnsupportedMaterial(f'Unknown CE detail mask {mask_name}')
        if mask_name.endswith(' inverse'):
            mask = expr('SUBTRACT', 1., mask)
        details = [(i.get('Detail Map', NEUTRAL_DETAIL), i.constant('Detail Function', 'double/biased multiply'), mask, 2. ** 2.2)]
    else:
        bump_is_mask = i.constant('Bump Map Is Specular Mask', False)
        d.specular_mask = i.get('Bump Map Alpha', alpha) if bump_is_mask else alpha
        legacy_packing = bump_is_mask and source.get('foundry_source_game') == 'halo1'
        if d.alpha_test and not legacy_packing and i.linked('Bump Map Alpha'):
            d.opacity = i.get('Bump Map Alpha')
        detail = i.get('Primary Detail Map', (.5, .5, .5, 1.))
        if i.linked('Secondary Detail Map'):
            detail = mix(detail, i.get('Secondary Detail Map'), alpha)
            d.diagnostics.append(Diagnostic('ce_detail', 'CE environment detail transitions use a static base-alpha blend'))
        details = [(detail, i.constant('Detail Map Function', 'double/biased multiply'), 1., 2.)]
        if i.linked('Micro Detail Map'):
            details.append((i.get('Micro Detail Map'), i.constant('Micro Detail Map Function', 'double/biased multiply'), 1., 2.))
        if any(i.linked(layer + ' On Color', layer + ' Off Color') or any(i.constant(layer + ' On Color', BLACK)[:3]) or any(i.constant(layer + ' Off Color', BLACK)[:3]) for layer in ('Primary', 'Secondary', 'Plasma')):
            emission = BLACK
            for index, layer in enumerate(('Primary', 'Secondary', 'Plasma')):
                tint = mix(i.get(layer + ' Off Color', BLACK), i.get(layer + ' On Color', BLACK), i.get(layer + ' Self-Illumination Activation Level', 0.))
                emission = expr('ADD_COLOR', emission, mul(tint, channel(i.get('Self-Illumination Map', WHITE), index)))
            d.emission = emission
    for detail, mode, mask, multiplier in details:
        if mode == 'double/biased multiply':
            composed = mul(mul(base, detail), multiplier)
        elif mode == 'multiply':
            composed = mul(base, detail)
        elif mode == 'double/biased add':
            composed = expr('SUBTRACT_COLOR', expr('ADD_COLOR', base, detail), .5)
        else:
            raise UnsupportedMaterial(f'CE detail function {mode} has no mapping')
        base = mix(base, composed, mask)
    d.base_color = base
    if i.linked('Reflection Cube Map'):
        d.reflection = i.get('Reflection Cube Map')
        d.reflection_color = d.specular_color
        d.reflection_intensity = float(i.constant('Perpendicular Brightness', 1.))
    lighting_note(d)
    return d


def plan(description, project=None, *, target_game='halo1'):
    template = 'foundry_h1.shader_model' if description.blend_mode != 'opaque' else 'foundry_h1.shader_environment'
    change = description.extensions.get('change_color')
    if change and 'change_color' in change['mode'] and utils.get_scene_props().asset_type != 'scenario':
        template = 'foundry_h1.shader_model'
    if description.family == 'glass' and description.emission is None:
        template = 'foundry_h1.shader_transparent_glass'
    notes = list(description.diagnostics)
    if description.blend_mode not in {'opaque', 'alpha_blend'}:
        notes.append(Diagnostic('ce_blending', 'CE model conversion approximates this blend mode with alpha blending'))
    notes.append(Diagnostic('ce_lighting', 'CE specular sharpness and Fresnel use its fixed model/environment shader response'))
    return ConversionPlan('halo1', template, description, notes)


def _object_color_attribute(socket):
    return (hasattr(socket, 'is_output') and socket.name == 'Color' and socket.node.type == 'ATTRIBUTE'
            and socket.node.attribute_type == 'INSTANCER' and socket.node.attribute_name in OBJECT_CHANGE_COLORS)


def _object_color(socket):
    if _object_color_attribute(socket):
        return True
    if not hasattr(socket, 'is_output') or socket.node.type != 'MIX':
        return False
    node = socket.node
    if node.data_type != 'RGBA' or node.blend_type != 'MIX':
        return False
    # The Halo 2 importer uses attribute alpha to select white for uncolored objects.
    factor, default, color = node.inputs[0], node.inputs[6], node.inputs[7]
    if not factor.is_linked or default.is_linked or tuple(default.default_value) != WHITE or not color.is_linked:
        return False
    weight, tint = factor.links[0].from_socket, color.links[0].from_socket
    return _object_color_attribute(tint) and weight.node == tint.node and weight.name == 'Alpha'


def _model_change_color(description, plan):
    change = description.extensions.get('change_color')
    if not change:
        return description.base_color, 0., None
    mask = channel(change['mask'])
    if 'change_color' not in change['mode'] or not _object_color(change['colors'][0]):
        # A constant tint has no native tag control. Keep its appearance in the base map.
        plan.diagnostics.append(Diagnostic('ce_change_color',
            'The primary mask is stored in multipurpose alpha and the fixed change colors are baked into the base map'))
        return description.base_color, mask, None
    primary, *other_colors = change['colors']
    count = change.get('count', 2 if change['mode'] == 'two_change_color' else 4)
    other_colors = other_colors[:count - 1]
    if other_colors:
        plan.diagnostics.append(Diagnostic('ce_change_color',
            'CE uses one runtime change-color source. Other runtime colors are omitted and static tints are baked'))
    tint = WHITE
    for index, color in enumerate(other_colors, 1):
        if _object_color(color):
            continue
        weight = change['alpha'] if index == 3 else channel(change['mask'], index)
        if change.get('multiply_layers'):
            tint = mul(tint, mix(WHITE, color, weight))
        else:
            tint = mix(tint, color, weight)
            mask = expr('MULTIPLY', mask, expr('SUBTRACT', 1., weight))
    return mul(change['base'], tint), mask, primary


def bake_aligned_maps(baker, base, base_alpha, packed, packed_alpha, *, cutout=False):
    """Bake both maps on the UV scale the CE tag can actually express."""
    sources = texture_sources(base, base_alpha, packed, packed_alpha)
    anchor = next(iter(sources), None)
    scale = (1., 1.)
    if anchor is not None:
        mappings = {node: _uv_transform(node) for node in sources}
        if len({uv for uv, _ in mappings.values()}) > 1:
            anchor = next((node for node in mappings if not texture_is_uniform(node)), anchor)
        # Retain the base tiling when every source repeats within that tile.
        # Otherwise bake the full UV tile so a slower mask cannot repeat too early.
        preferred = (1., 1.) if cutout else tuple(abs(float(v)) or 1. for v in mappings[anchor][1].diagonal()[:2])
        periods = [(matrix.diagonal()[:2], node.extension) for node, (_, matrix) in mappings.items()
                   if node == anchor or not texture_is_uniform(node)]
        scales = []
        for axis, tiling in enumerate(preferred):
            repeats = [abs(uv[axis]) / (2. if wrap == 'MIRROR' else 1.) for uv, wrap in periods]
            if any(abs(value / tiling - round(value / tiling)) > 1e-6 for value in repeats):
                tiling = 1.
            if (any(abs(value / tiling - round(value / tiling)) > 1e-6 for value in repeats)
                    or any(wrap not in {'REPEAT', 'MIRROR'} for _, wrap in periods)):
                baker.notes.add('CE repeating textures approximate source UV sampling outside the baked tile')
            scales.append(tiling)
        scale = tuple(scales)
    reference = sources.get(anchor)
    base_map = baker.bake(base, 'Base Map', base_alpha, color=True, usage='Diffuse Map', resample=True,
                          reference=reference, uv_scale=scale)
    base_map.image[H1_BITMAP_PACKING] = H1_BASE_ALPHA
    name, usage, packing = ('Bump Map Cutout', 'vector map', H1_CUTOUT_BUMP) if cutout else (
        'Multipurpose Map', 'Material Map', H1_MULTIPURPOSE)
    packed_map = baker.bake(packed, name, packed_alpha, usage=usage, resample=True,
                            reference=reference, uv_scale=scale)
    packed_map.image[H1_BITMAP_PACKING] = packing
    return base_map, packed_map


def write(plan, builder):
    d = plan.description
    target = new_group(builder, 'halo1', plan.template)
    model = plan.template.endswith('shader_model')
    glass = plan.template.endswith('shader_transparent_glass')
    reflection = builder.cubemap(d.reflection) if d.reflection is not None else None
    face_tint, edge_tint, face_gain, edge_gain = _reflection_settings(d, reflection is not None, model or glass)
    bake_note(plan)
    def set(key, value):
        set_value(builder, target, key, value)
    if glass:
        bind(builder, target, 'diffuse map', d.base_color, d.opacity, color=True, usage='Diffuse Map', alpha_name='diffuse map alpha')
        bind(builder, target, 'diffuse detail map', NEUTRAL_DETAIL, 1., color=True, usage='Detail Map', alpha_name='diffuse detail map alpha')
        normal = combined_normal(d, plan)
        if d.normal_convention == 'OPENGL':
            normal = expr('COMBINE', channel(normal), expr('SUBTRACT', 1., channel(normal, 1)), channel(normal, 2))
        bind(builder, target, 'bump map', normal, usage='ZBrush Bump Map (from Bump Map)')
        set('two sided', d.two_sided)
        set('alpha tested', d.alpha_test)
        set('perpendicular tint color', face_tint)
        set('parallel tint color', edge_tint)
        set('perpendicular brightness', face_gain)
        set('parallel brightness', edge_gain)
        if reflection is not None:
            set('reflection map', reflection.outputs[0])
        plan.diagnostics.append(Diagnostic('ce_glass', 'CE glass uses destination background-tint and Fresnel behaviour'))
        return target
    set('Alpha Tested', d.alpha_test)
    set('Not Alpha-Tested', not d.alpha_test)
    set('Alpha-Blended Decal', d.blend_mode != 'opaque')
    set('Two-Sided', d.two_sided)
    if model:
        set('Perpendicular Tint Color', face_tint)
        set('Parallel Tint Color', edge_tint)
        reflection_mask = d.reflection_mask if reflection is not None and d.reflection_mask is not None else d.specular_mask
        bind(builder, target, 'Detail Map', NEUTRAL_DETAIL, 1., color=True, usage='Detail Map', alpha_name='Detail Map Alpha')
        base, change_mask, object_color = _model_change_color(d, plan)
        emission = d.emission if d.emission is not None else BLACK
        if object_color is not None and 'emission_from_base' in d.extensions:
            emission = mul(base, d.extensions['emission_from_base'])
        emission = builder.signal(emission)
        pixels, _, _, _ = builder.baker.evaluate(emission, resample=True)
        tint = pixels.clip(0., 1.).mean(axis=0)
        if len(tint) == 1:
            tint = tint.repeat(3)
        peak = max(float(tint.max()), 1e-8)
        set('Animation Color Upper Bound', tuple(float(c / peak) for c in tint) + (1.,))
        set('Animation Color Bound Factor', 1.)
        mask = expr('MAXIMUM', expr('MAXIMUM', channel(emission), channel(emission, 1)), channel(emission, 2))
        base_map, multipurpose = bake_aligned_maps(builder.baker, builder.signal(base), builder.signal(d.opacity),
            builder.signal(expr('COMBINE', 1., mask, reflection_mask)), builder.signal(change_mask))
        set('Base Map', base_map.outputs['Color'])
        set('Base Map Alpha', base_map.outputs['Alpha'])
        set('Multipurpose Map', multipurpose.outputs['Color'])
        set('Multipurpose Map Alpha', multipurpose.outputs['Alpha'])
        set('Multipurpose Map Uses OG Xbox Channel Order', False)
        if object_color is not None:
            set('Primary Change Color', object_color)
        if d.emission is not None:
            plan.diagnostics.append(Diagnostic('ce_emission', 'CE model emission uses one mask and an average tint; spatial emission hue is approximated'))
        plan.diagnostics.append(Diagnostic('ce_model_normal', 'CE model shaders do not provide a tangent-space bump-map input'))
    else:
        brightness, perpendicular, parallel = _environment_specular(
            plan, builder, (face_tint, edge_tint) if reflection is not None else None)
        set('Brightness', brightness)
        set('Perpendicular Color', perpendicular)
        set('Parallel Color', parallel)
        specular_mask = d.specular_mask
        if reflection is not None and d.reflection_mask is not None:
            if brightness == 0.:
                specular_mask = d.reflection_mask
            else:
                try:
                    direct = scalar(builder, specular_mask, plan, 'Direct specular mask')
                    cube = scalar(builder, d.reflection_mask, plan, 'Cubemap mask')
                except ValueError as exc:
                    plan.diagnostics.append(Diagnostic('ce_reflection_mask', f'Used the direct mask for the cubemap. {exc}'))
                else:
                    if direct <= 0.:
                        set('Brightness', 0.)
                        set('Perpendicular Color', face_tint)
                        set('Parallel Color', edge_tint)
                        specular_mask = d.reflection_mask
                    else:
                        # CE shares one mask. Preserve direct detail and reduce the cube's average gain.
                        attenuation = min(1., max(0., cube / direct))
                        face_gain *= attenuation
                        edge_gain *= attenuation
                        plan.diagnostics.append(Diagnostic('ce_reflection_mask',
                            'CE shares one mask for direct highlights and cubemaps. Cubemap brightness approximates its average coverage'))
        bind(builder, target, 'Primary Detail Map', (.5, .5, .5, 1.), 1., color=True, usage='Detail Map', alpha_name='Primary Detail Map Alpha')
        normal = combined_normal(d, plan)
        if d.normal_convention == 'OPENGL':
            normal = expr('COMBINE', channel(normal), expr('SUBTRACT', 1., channel(normal, 1)), channel(normal, 2))
        if d.alpha_test:
            base_map, bump_map = bake_aligned_maps(builder.baker, builder.signal(d.base_color), builder.signal(specular_mask),
                builder.signal(normal), builder.signal(d.opacity), cutout=True)
            set('Base Map', base_map.outputs['Color'])
            set('Base Map Alpha', base_map.outputs['Alpha'])
            set('Bump Map', bump_map.outputs['Color'])
            set('Bump Map Alpha', bump_map.outputs['Alpha'])
        else:
            bind(builder, target, 'Base Map', d.base_color, specular_mask, color=True, usage='Diffuse Map', alpha_name='Base Map Alpha')
            bind(builder, target, 'Bump Map', normal, specular_mask, usage='vector map', alpha_name='Bump Map Alpha')
        set('Bump Strength', 1.)
        set('Bump Map Is Specular Mask', not d.alpha_test)
        target[ENVIRONMENT_PACKING] = CUTOUT_PACKING if d.alpha_test else True
        if d.emission is not None:
            bind(builder, target, 'Self-Illumination Map', d.emission, color=False)
            for index, layer in enumerate(('Primary', 'Secondary', 'Plasma')):
                set(layer + ' Off Color', BLACK)
                set(layer + ' On Color', tuple(float(c == index) for c in range(3)) + (1.,))
                set(layer + ' Self-Illumination Activation Level', 1.)
    if reflection is not None:
        set('Reflection Cube Map', reflection.outputs[0])
    set('Perpendicular Brightness', face_gain)
    set('Parallel Brightness', edge_gain)
    return target


def _reflection_settings(description, has_reflection, encoded):
    if not has_reflection:
        return BLACK, BLACK, 0., 0.
    d = description
    glancing_tint = d.glancing_reflection_color or d.reflection_color
    glancing_gain = d.glancing_reflection_intensity
    if glancing_gain is None:
        glancing_gain = d.reflection_intensity
    coefficient = max(0., d.extensions.get('cubemap_specular_coefficient', 1.))
    fresnel = d.extensions.get('reflection_fresnel_endpoints', (1., 1.))
    # The Halo 2 reader linearizes these legacy inputs. CE model/glass applies
    # its own gamma decode after the cubemap has been tinted and attenuated.
    exponent = 1. / d.extensions.get('reflection_gamma', 1.) if encoded else 1.
    facing, grazing = (tuple(max(0., c) ** exponent for c in tint[:3]) + (1.,)
                       for tint in (d.reflection_color, glancing_tint))
    facing_gain, grazing_gain = (min(1., max(0., value * coefficient * weight) ** exponent)
                                 for value, weight in zip((d.reflection_intensity, glancing_gain), fresnel))
    return facing, grazing, facing_gain, grazing_gain


def _environment_specular(plan, builder, reflection_tints):
    d = plan.description
    brightness = 0. if d.family == 'unlit' else max(0., d.specular_intensity)
    lighting = d.extensions.get('specular_lighting')
    if brightness and lighting:
        # CE has one direct specular control for the source's two lighting lobes.
        try:
            brightness *= sum(max(0., scalar(builder, lighting[key], plan, label)) for key, label in
                              (('point', 'Point specular contribution'), ('wide', 'Area specular contribution'))
                              if key in lighting)
        except ValueError as exc:
            plan.diagnostics.append(Diagnostic('ce_specular_lighting',
                f'Used the global specular coefficient because the source lighting contributions could not be baked. {exc}'))

    gamma = d.extensions.get('specular_tint_gamma', 1.)
    perpendicular, parallel = (tuple(max(0., float(c)) ** gamma for c in tint[:3]) + (1.,)
                               for tint in (d.specular_color, d.glancing_specular_color))
    blend = d.extensions.get('specular_albedo_blend')
    if brightness and blend:
        albedo, amount = blend
        try:
            tints = [builder.baker.evaluate(builder.signal(mix(tint, albedo, amount)), resample=True)[0]
                     for tint in (perpendicular, parallel)]
        except ValueError as exc:
            plan.diagnostics.append(Diagnostic('ce_specular_albedo', f'Used the constant specular tints. {exc}'))
        else:
            perpendicular, parallel = (tuple(float(c) for c in pixels.mean(axis=0)) + (1.,) for pixels in tints)
            if any(len(pixels) > 1 for pixels in tints):
                plan.diagnostics.append(Diagnostic('ce_specular_albedo', 'CE uses an average of the albedo-tinted highlights'))
    if brightness <= 0. or (perpendicular == BLACK and parallel == BLACK):
        face, edge = reflection_tints or (BLACK, BLACK)
        return 0., face, edge
    if reflection_tints is not None and (perpendicular, parallel) != reflection_tints:
        plan.diagnostics.append(Diagnostic('ce_shared_specular_tint',
            'The environment shader shares its tints with the cubemap. The source direct specular tints take precedence'))
    return min(1., brightness), perpendicular, parallel
