"""Read current H2 template sockets, never reread a tag over the user's edits."""
import json
import re

from .model import Diagnostic, MaterialDescription, UnsupportedMaterial, expression as expr


# Explicit profiles: similarly named H2 templates can have different packing,
# pass ordering and alpha rules. Extend this list with reviewed fixtures.
SURFACE_TEMPLATES = {
    'tex_bump', 'tex_bump_env', 'tex_bump_illum', 'tex_bump_env_illum',
    'tex_bump_alpha_test', 'tex_bump_env_alpha_test', 'tex_bump_illum_alpha_test',
    'tex_bump_illum_no_specular', 'tex_bump_no_alpha',
}
CHANGE_COLOR_TEMPLATES = {
    'tex_bump_one_change_color': 1,
    'tex_bump_two_change_color': 2,
    'tex_bump_four_change_color': 4,
    'tex_bump_env_two_change_color': 2,
}


def identity(group):
    path = group.get('h2_template_path', '').replace('\\', '/').removesuffix('.shader_template')
    name = group.get('h2_template')
    if path:
        return path, path.rsplit('/', 1)[-1]
    resource = group.get('foundry_h2_resource_name', group.get('foundry_h2_source_group', group.name))
    resource = re.sub(r'\.\d{3,}$', '', resource)
    if name:
        return name, name
    if resource in {'Basic H2 shader', 'foundry_h2.illum_detail'}:
        return resource, resource
    return '', ''


def recognizes(node):
    return node.type == 'GROUP' and node.node_tree is not None and bool(identity(node.node_tree)[0])


def signal(socket):
    """Unwrap display-only mip helpers, preserving authored pixels and UVs."""
    seen = set()
    while socket.is_linked:
        output = socket.links[0].from_socket
        node = output.node
        if node in seen:
            raise UnsupportedMaterial('A cyclic input graph cannot be converted')
        seen.add(node)
        if node.type == 'REROUTE':
            socket = node.inputs[0]
        elif node.type == 'GROUP' and node.node_tree and node.node_tree.get('foundry_detail_mip_fade'):
            socket = node.inputs['Original Alpha' if 'alpha' in output.name.lower() else 'Original Color']
        else:
            return output
    value = socket.default_value
    return tuple(value) if socket.type in {'RGBA', 'VECTOR'} else value


def read(material, source, *, source_game='halo2'):
    group = source.node_tree
    path, name = identity(group)
    if name in {'one_alpha_env', 'one_alpha_env_illum'}:
        from .common import Inputs, WHITE, BLACK, mul, channel, lighting_note
        i = Inputs(source)
        tint = i.constant('alpha_blend_color', WHITE)
        d = MaterialDescription('halo2', path, family='glass', blend_mode='alpha_blend')
        d.base_color = mul(i.get('alpha_blend_map.rgb', WHITE), tuple(max(0., c) ** 2.2 for c in tint[:3]) + (1.,))
        d.opacity = expr('MULTIPLY', i.get('alpha_blend_map.a', 1.), i.get('alpha_blend_opacity', 1.))
        d.specular_mask = channel(i.get('specular_map.rgb', WHITE))
        if i.linked('environment_map.rgb'):
            d.reflection = i.get('environment_map.rgb')
        d.reflection_color = _linear_reflection_color(i.constant('environment_color', WHITE))
        d.extensions['reflection_gamma'] = 2.2
        if name.endswith('_illum'):
            d.emission = mul(i.get('self_illum_map.rgb', BLACK), i.get('self_illum_color', WHITE))
        lighting_note(d)
        return d
    if name not in SURFACE_TEMPLATES and name not in CHANGE_COLOR_TEMPLATES and name not in {
            'Basic H2 shader', 'illum_detail', 'foundry_h2.illum_detail'}:
        raise UnsupportedMaterial(f'Halo 2 template {path!r} has no reviewed conversion yet')
    if '/' in path and not path.startswith('shaders/shader_templates/opaque/'):
        raise UnsupportedMaterial(f'Halo 2 template path {path!r} is not a reviewed opaque template')
    metadata = json.loads(group.get('h2_parameter_metadata', '{}'))
    def get(name, default):
        socket = source.inputs.get(name)
        return signal(socket) if socket is not None else default

    def constant(name, default):
        value = get(name, default)
        if hasattr(value, 'is_output'):
            if value.node.type in {'VALUE', 'RGB'}:
                value = value.default_value
            else:
                raise UnsupportedMaterial(f'{name}: animated or procedural controls need an explicit mapping')
        return value

    camo = constant('Active Camo amount', 0.)
    if camo != 0:
        raise UnsupportedMaterial('Active camouflage requires an explicit static-surface fallback')
    result = MaterialDescription('halo2', path, two_sided=not material.use_backface_culling,
                                 extensions={'halo2': {'parameters': metadata}})
    result.diagnostics.append(Diagnostic('lighting_model',
        'Halo 2 lightmaps, dynamic lighting and specular response use destination-game equivalents'))
    result.diagnostics.append(Diagnostic('template_semantics',
        'Conversion reads current template sockets and their input graphs; custom edits inside the template group are not translated'))
    if name == 'Basic H2 shader':
        result.diagnostics.append(Diagnostic('fallback_template',
            'Basic H2 shader has no original template metadata; only its exposed surface controls are converted'))

    base = get('base_map.rgb', (1., 1., 1., 1.))
    detail = get('detail_map.rgb', (0.5 ** 2.2,) * 3 + (1.,))
    # H2 doubles the encoded product, then decodes gamma 2.2. These are
    # already linear texture signals, so the equivalent multiplier is 2**2.2.
    result.base_color = expr('MULTIPLY_COLOR', expr('MULTIPLY_COLOR', base, detail), (2. ** 2.2,) * 3 + (1.,))
    if color_count := CHANGE_COLOR_TEMPLATES.get(name):
        from .common import BLACK, WHITE, channel, mix, mul
        mask = get('change_color_map.rgb', BLACK)
        mask_alpha = get('change_color_map.a', 0.)
        # The one-color template takes a grayscale map. The multi-color
        # templates multiply the independently tinted RGB/A regions.
        if color_count == 1:
            mask = expr('COMBINE', channel(mask), 0., 0.)
        colors = tuple(get(key + ' Color', WHITE) for key in ('Primary', 'Secondary', 'Tertiary', 'Quaternary'))
        result.extensions['change_color'] = {'mask': mask, 'alpha': mask_alpha, 'count': color_count,
            'mode': 'four_change_color' if color_count == 4 else 'two_change_color',
            'base': result.base_color, 'colors': colors, 'multiply_layers': True}
        for index, tint in enumerate(colors[:color_count]):
            weight = mask_alpha if index == 3 else channel(mask, index)
            result.base_color = mul(result.base_color, mix(WHITE, tint, weight))
    base_alpha = get('base_map.a', 1.)
    result.specular_mask = (1. if name == 'tex_bump_no_alpha' else
                            expr('MULTIPLY', base_alpha, get('detail_map.a', 1.)))
    result.normal = get('bump_map', (0.5, 0.5, 1., 1.))
    if name == 'tex_bump_illum_no_specular' or (name == 'Basic H2 shader' and not (
            source.inputs.get('specular_color') or source.inputs.get('specular_glancing_color'))):
        result.specular_intensity = 0.
    else:
        result.specular_color = tuple(constant('specular_color', (1., 1., 1., 1.)))
        result.glancing_specular_color = tuple(constant('specular_glancing_color', result.specular_color))
        # H2's direct specular pass decodes its tag tint before lighting.
        result.extensions['specular_tint_gamma'] = 2.2
    result.alpha_test = group.get('h2_surface_mode') == 'clip' or 'alpha_test' in name
    if result.alpha_test:
        result.opacity = get('alpha_test_map.a', base_alpha)
        result.diagnostics.append(Diagnostic('alpha_test',
            'Halo 2 multipass coverage is approximated with a single destination alpha test at 0.5'))
    environment = source.inputs.get('environment_map.rgb')
    if environment is not None and environment.is_linked:
        result.reflection = signal(environment)
        tint = constant('env_tint_color', (1., 1., 1., 1.))
        brightness = constant('env_brightness', 1.)
        result.reflection_color = _linear_reflection_color(tint)
        result.glancing_reflection_color = _linear_reflection_color(constant('env_glancing_tint_color', tint))
        result.reflection_intensity = max(0., float(brightness)) ** 2.2
        result.glancing_reflection_intensity = max(0., float(constant('env_glancing_brightness', brightness))) ** 2.2
        result.extensions['reflection_gamma'] = 2.2
        result.diagnostics.append(Diagnostic('reflection_fresnel',
            'H2 midrange reflection tint and scene-lit reflections use destination Fresnel equivalents'))
    if 'illum' in name:
        illumination = get('self_illum_map.rgb', (0., 0., 0., 1.))
        tint = constant('self_illum_color', (1., 1., 1., 1.))
        linear_tint = tuple(max(0., c) ** 2.2 for c in tint[:3]) + (1.,)
        result.emission = expr('MULTIPLY_COLOR', illumination, linear_tint)
        if name in {'illum_detail', 'foundry_h2.illum_detail'}:
            result.family = 'unlit'
            result.emission = expr('MULTIPLY_COLOR', result.emission,
                                   expr('MULTIPLY_COLOR', detail, (2. ** 2.2,) * 3 + (1.,)))
            result.diagnostics.append(Diagnostic('illumination_pass',
                'H2 illum_detail framebuffer composition is approximated as an additive surface'))
            result.blend_mode = 'additive'
        if 'emissive_power' in source.inputs:
            result.diagnostics.append(Diagnostic('baked_emission',
                'H2 emissive power/color for light baking are not converted; visible self illumination is retained'))
    # Controls outside these profiles must never disappear without a report.
    result.extensions['halo2']['source_surface_mode'] = group.get('h2_surface_mode', 'opaque')
    return result


def _linear_reflection_color(tint):
    return tuple(max(0., c) ** 2.2 for c in tint[:3]) + (1.,)


def plan(description, project=None, *, target_game='halo2'):
    from .model import ConversionPlan
    from .common import check_tag
    d = description
    notes = list(d.diagnostics)
    if d.family == 'unlit':
        template = 'illum_detail'
        if d.blend_mode != 'additive':
            notes.append(Diagnostic('h2_unlit_blending', 'Halo 2 illum_detail uses additive framebuffer composition'))
    elif d.blend_mode != 'opaque':
        if d.blend_mode != 'alpha_blend':
            raise UnsupportedMaterial(f'Halo 2 has no reviewed lit {d.blend_mode} mapping')
        template = 'one_alpha_env_illum' if d.emission is not None else 'one_alpha_env'
        notes.append(Diagnostic('h2_transparency', 'Halo 2 transparency approximates normal, specular and Fresnel response with one_alpha_env'))
    else:
        template = 'tex_bump'
        if d.reflection is not None:
            template += '_env'
        if d.emission is not None:
            template += '_illum'
        if d.alpha_test:
            template += '_alpha_test'
        if template == 'tex_bump_env_illum_alpha_test':
            raise UnsupportedMaterial('Halo 2 has no reviewed combined reflection, illumination and cutout template; choose an explicit fallback')
    category = 'transparent' if template.startswith('one_alpha') else 'opaque'
    check_tag(project, f'shaders/shader_templates/{category}/{template}.shader_template')
    notes.append(Diagnostic('h2_specular', 'Halo 2 template lighting uses its own fixed specular response; source roughness is not independently editable'))
    if d.alpha_test and abs(d.alpha_threshold - .5) > 1e-5:
        notes.append(Diagnostic('alpha_threshold', 'Halo 2 uses template-defined alpha coverage instead of an adjustable cutout threshold'))
    return ConversionPlan('halo2', template, d, notes)


def write(plan, builder):
    from .common import new_group, set_value, bind, bake_note, NEUTRAL_DETAIL, WHITE
    from .model import expression as expr
    d = plan.description
    target = new_group(builder, 'halo2', plan.template)
    bake_note(plan)

    def value(name, signal):
        set_value(builder, target, name, signal)

    def bitmap(name, signal, alpha=1., *, color=False, usage='Material Map'):
        key = name if target.inputs.get(name) is not None else name + '.rgb'
        alpha_key = name + '.a' if target.inputs.get(name + '.a') is not None else None
        texture = bind(builder, target, key, signal, alpha, color=color, usage=usage, alpha_name=alpha_key)
        mapping = texture.inputs['Vector'].links[0].from_node
        mapping['h2_static_transform'] = json.dumps({'parameter': name})
        return texture

    transparent = plan.template.startswith('one_alpha')
    if d.family != 'unlit':
        bitmap('alpha_blend_map' if transparent else 'base_map', d.base_color,
               d.opacity if transparent else d.specular_mask, color=True, usage='Diffuse Map')
        if transparent:
            value('alpha_blend_color', WHITE)
            value('alpha_blend_opacity', 1.)
            bitmap('specular_map', d.specular_mask)
            value('brightness', d.specular_intensity)
        else:
            from .common import combined_normal
            normal = combined_normal(d, plan)
            if d.normal_convention == 'OPENGL':
                from .common import channel
                normal = expr('COMBINE', channel(normal, 0), expr('SUBTRACT', 1., channel(normal, 1)), channel(normal, 2))
            bitmap('bump_map', normal, usage='ZBrush Bump Map (from Bump Map)')
            value('specular_color', tuple(c * d.specular_intensity for c in d.specular_color[:3]) + (1.,))
            value('specular_glancing_color', tuple(c * d.specular_intensity for c in d.glancing_specular_color[:3]) + (1.,))
        if d.alpha_test:
            bitmap('alpha_test_map', WHITE, d.opacity)
            bitmap('lightmap_alphatest_map', WHITE, d.opacity)
    if target.inputs.get('detail_map.rgb') is not None:
        bitmap('detail_map', NEUTRAL_DETAIL, color=True, usage='Detail Map')
    if d.reflection is not None and target.inputs.get('environment_map.rgb') is not None:
        reflection = builder.cubemap(d.reflection)
        if reflection is not None:
            value('environment_map.rgb', reflection.outputs['Color'])
        tint = tuple(max(0., c) ** (1/2.2) for c in d.reflection_color[:3]) + (1.,)
        value('environment_color' if transparent else 'env_tint_color', tint)
        value('env_brightness', max(0., d.reflection_intensity) ** (1/2.2))
    if d.emission is not None:
        bitmap('self_illum_map', d.emission, color=True, usage='Self-Illum Map')
        value('self_illum_color', WHITE)
    return target
