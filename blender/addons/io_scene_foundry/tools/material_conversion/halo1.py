"""CE model/environment packing and static transparent surfaces."""
from .model import MaterialDescription, ConversionPlan, Diagnostic, UnsupportedMaterial, expression as expr
from .common import (Inputs, WHITE, BLACK, NORMAL, NEUTRAL_DETAIL, name, mul, mix, channel,
                     lighting_note, new_group, set_value, bind, bake_note, combined_normal)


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
        d.specular_mask = i.get('Bump Map Alpha', alpha) if i.constant('Bump Map Is Specular Mask', False) else alpha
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
    if description.family == 'glass' and description.emission is None:
        template = 'foundry_h1.shader_transparent_glass'
    notes = list(description.diagnostics)
    if description.blend_mode not in {'opaque', 'alpha_blend'}:
        notes.append(Diagnostic('ce_blending', 'CE model conversion approximates this blend mode with alpha blending'))
    notes.append(Diagnostic('ce_lighting', 'CE specular sharpness and Fresnel use its fixed model/environment shader response'))
    return ConversionPlan('halo1', template, description, notes)


def write(plan, builder):
    d = plan.description
    target = new_group(builder, 'halo1', plan.template)
    model = plan.template.endswith('shader_model')
    bake_note(plan)
    def set(key, value):
        set_value(builder, target, key, value)
    if plan.template.endswith('shader_transparent_glass'):
        bind(builder, target, 'diffuse map', d.base_color, d.opacity, color=True, usage='Diffuse Map', alpha_name='diffuse map alpha')
        bind(builder, target, 'diffuse detail map', NEUTRAL_DETAIL, 1., color=True, usage='Detail Map', alpha_name='diffuse detail map alpha')
        normal = combined_normal(d, plan)
        if d.normal_convention == 'OPENGL':
            normal = expr('COMBINE', channel(normal), expr('SUBTRACT', 1., channel(normal, 1)), channel(normal, 2))
        bind(builder, target, 'bump map', normal, usage='ZBrush Bump Map (from Bump Map)')
        set('two sided', d.two_sided)
        set('alpha tested', d.alpha_test)
        set('perpendicular tint color', d.reflection_color)
        set('parallel tint color', d.glancing_specular_color)
        set('perpendicular brightness', d.reflection_intensity if d.reflection is not None else 0.)
        set('parallel brightness', d.reflection_intensity if d.reflection is not None else 0.)
        if d.reflection is not None:
            reflection = builder.cubemap(d.reflection)
            if reflection is not None:
                set('reflection map', reflection.outputs[0])
        plan.diagnostics.append(Diagnostic('ce_glass', 'CE glass uses destination background-tint and Fresnel behaviour'))
        return target
    bind(builder, target, 'Base Map', d.base_color, d.opacity if d.alpha_test or model else d.specular_mask,
         color=True, usage='Diffuse Map', alpha_name='Base Map Alpha')
    set('Alpha Tested', d.alpha_test)
    set('Not Alpha-Tested', not d.alpha_test)
    set('Alpha-Blended Decal', d.blend_mode != 'opaque')
    set('Two-Sided', d.two_sided)
    set('Perpendicular Brightness', d.reflection_intensity if d.reflection is not None else 0.)
    set('Parallel Brightness', d.reflection_intensity if d.reflection is not None else 0.)
    set('Brightness', d.specular_intensity)
    for key in ('Perpendicular Color', 'Perpendicular Tint Color'):
        set(key, d.reflection_color if d.reflection is not None else d.specular_color)
    for key in ('Parallel Color', 'Parallel Tint Color'):
        set(key, d.glancing_specular_color)
    if model:
        bind(builder, target, 'Detail Map', NEUTRAL_DETAIL, 1., color=True, usage='Detail Map', alpha_name='Detail Map Alpha')
        emission = d.emission if d.emission is not None else BLACK
        texture = builder.bitmap(emission, 'emission_rgb', 1., color=True, usage='Self-Illum Map')
        pixels, _, _, _ = builder.baker.evaluate(texture.outputs['Color'])
        tint = pixels.mean(axis=0)
        peak = max(float(tint.max()), 1e-8)
        set('Animation Color Upper Bound', tuple(float(c / peak) for c in tint) + (1.,))
        set('Animation Color Bound Factor', 1.)
        mask = expr('MAXIMUM', expr('MAXIMUM', channel(texture.outputs[0]), channel(texture.outputs[0], 1)), channel(texture.outputs[0], 2))
        bind(builder, target, 'Multipurpose Map', expr('COMBINE', 1., mask, d.specular_mask), 0., alpha_name='Multipurpose Map Alpha')
        if d.emission is not None:
            plan.diagnostics.append(Diagnostic('ce_emission', 'CE model emission uses one mask and an average tint; spatial emission hue is approximated'))
        plan.diagnostics.append(Diagnostic('ce_model_normal', 'CE model shaders do not provide a tangent-space bump-map input'))
    else:
        bind(builder, target, 'Primary Detail Map', (.5, .5, .5, 1.), 1., color=True, usage='Detail Map', alpha_name='Primary Detail Map Alpha')
        normal = combined_normal(d, plan)
        if d.normal_convention == 'OPENGL':
            normal = expr('COMBINE', channel(normal), expr('SUBTRACT', 1., channel(normal, 1)), channel(normal, 2))
        bind(builder, target, 'Bump Map', normal, d.specular_mask, usage='ZBrush Bump Map (from Bump Map)', alpha_name='Bump Map Alpha')
        set('Bump Strength', 1.)
        set('Bump Map Is Specular Mask', True)
        if d.emission is not None:
            bind(builder, target, 'Self-Illumination Map', d.emission, color=False)
            for index, layer in enumerate(('Primary', 'Secondary', 'Plasma')):
                set(layer + ' Off Color', BLACK)
                set(layer + ' On Color', tuple(float(c == index) for c in range(3)) + (1.,))
                set(layer + ' Self-Illumination Activation Level', 1.)
    if d.reflection is not None:
        reflection = builder.cubemap(d.reflection)
        if reflection is not None:
            set('Reflection Cube Map', reflection.outputs[0])
    return target
