"""Plan and emit H4 surfaces from the common description."""
from ... import utils
from ...rendering.material_shader_library import find_shader_tag, parameter_key
from ...bitmap_color_space import DATA, bitmap_color_space_id, set_bitmap_color_space
from .model import ConversionPlan, Diagnostic, UnsupportedMaterial, GAME_PROFILES, expression as expr
from .graph import put
from ..material_bitmap_mapping import _is_texture_tiling


def plan(description, project=None, *, target_game='halo4'):
    d = description
    notes = list(d.diagnostics)
    if d.family == 'glass' and d.emission is None and not d.alpha_test:
        template = 'srf_glass'
        notes.append(Diagnostic('glass_response', 'Glass retains native transparency and reflection; Fresnel and refraction use destination defaults'))
    elif d.family == 'unlit':
        template = 'srf_constant_clip' if d.alpha_test else 'srf_constant'
    elif d.emission is not None and not d.alpha_test and d.reflection is None:
        # Independent sampling for the emission mask; the H4 implementation
        # still multiplies that mask by albedo and a constant emission tint.
        template = 'srf_blinn_selfillum_mod'
    elif d.emission is not None:
        template = 'srf_blinn_selfillum_clip' if d.alpha_test else 'srf_char_blinn_reflection_selfillum'
        if d.alpha_test and d.reflection is not None:
            raise UnsupportedMaterial('Combined cutout, reflection and emission needs a dedicated Halo 4 template mapping')
    elif d.alpha_test:
        template = 'srf_blinn_reflection_clip' if d.reflection is not None else 'srf_blinn_clip'
    else:
        template = 'srf_blinn_twotone_detail_reflection' if d.reflection is not None else 'srf_blinn_twotone_detail'
    if d.emission is not None and d.family != 'unlit':
        notes.append(Diagnostic('emission_mask',
            'Target lit emission multiplies albedo by a mask and constant tint; independent emission colours use an average tint'))
    if d.family != 'unlit' and (d.alpha_test or d.emission is not None):
        notes.append(Diagnostic('specular_tint',
            'The selected template has one specular tint; a separate glancing tint is approximated'))
    if project is not None and getattr(project, 'tags_directory', None):
        if template == 'srf_blinn_selfillum_mod' and not find_shader_tag(project.tags_directory, template) and find_shader_tag(project.tags_directory, 'srf_blinn_selfillum'):
            template = 'srf_blinn_selfillum'
        if not find_shader_tag(project.tags_directory, template):
            raise UnsupportedMaterial(f'The destination kit is missing {template}.material_shader')
    return ConversionPlan(target_game, template, d, notes)


def write(plan, builder):
    d, tree = plan.description, builder.tree
    resource = utils.add_node_from_resources(GAME_PROFILES[plan.target_game].library, plan.template)
    if resource is None:
        raise UnsupportedMaterial(f'no compatible target resource: {plan.template}')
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
    color = builder.bitmap(d.base_color if d.family != 'unlit' else (0., 0., 0., 1.),
                           'color_map', d.opacity, color=True, usage='Diffuse Map')
    bind('color_map', color, alpha=True)
    set_value('albedo_tint', (1., 1., 1., 1.))
    set_value('diffuse_intensity', 0. if d.family == 'unlit' else 1.)
    set_value('material is two-sided', d.two_sided)
    if target.inputs.get('blend mode') is not None and target.inputs['blend mode'].default_value != '':
        set_value('blend mode', d.blend_mode)
    set_value('clip_threshold', d.alpha_threshold)
    has_specular_map = False
    gloss = .5
    if d.family != 'unlit':
        detail = d.extensions.get('detail_normal')
        detail_key = next((key for key in ('detail_normal_map', 'normal_detail_map') if has_texture(key)), None)
        from .common import combined_normal
        normal = builder.bitmap(combined_normal(d, plan) if detail is not None and detail_key is None else d.normal,
                                'normal_map', usage='ZBrush Bump Map (from Bump Map)')
        bind('normal_map', normal)
        set_value('specular_color', d.specular_color)
        set_value('glancing_specular_color', d.glancing_specular_color)
        set_value('specular_intensity', d.specular_intensity)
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
        set_value('specular_mix_albedo', 0.)
        set_value('diffuse_alpha_mask_specular', 0.)
        set_value('detail_alpha_mask_specular', 0.)
        set_value('detail_normals', detail is not None and detail_key is not None)
        detail_texture = None
        if detail is not None and detail_key is not None:
            detail_texture = builder.bitmap(detail, detail_key, usage='ZBrush Bump Map (from Bump Map)')
            bind(detail_key, detail_texture)
        if has_texture('color_detail_map'):
            # H4, like H2, uses 2**2.2 as the linear detail multiplier.
            neutral = (.5 ** 2.2,) * 3 + (1.,)
            bind('color_detail_map', builder.bitmap(neutral, 'color_detail_map', 1., color=True, usage='Detail Map'), alpha=True)
        has_specular_map = has_texture('specular_map')
        if has_specular_map:
            bind('specular_map', builder.bitmap(d.specular_mask, 'specular_map', gloss), alpha=True)
        set_value('reflection_color', d.reflection_color)
        set_value('reflection_intensity', d.reflection_intensity if d.reflection is not None else 0.)
        set_value('diffuse_mask_reflection', 0.)
        if d.reflection is not None:
            reflection = builder.cubemap(d.reflection)
            if reflection is not None:
                bind('reflection_map', reflection, alpha=True)
            else:
                set_value('reflection_intensity', 0.)

    if d.emission is not None:
        emission = builder.bitmap(d.emission, 'selfillum_mod_map' if compiled else 'selfillum_map',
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
            emission = maximum2
            if has_texture('selfillum_mod_map'):
                bind('selfillum_mod_map', builder.bitmap(emission.outputs[0], 'selfillum_mask', 1.,
                                                       color=True, usage='Self-Illum Map'))
    else:
        set_value('si_intensity', 0.)
    control_name = next((n for n in ('control_map_spglrfsi', 'control_map_spglsi', 'control_map_spglrf') if has_texture(n)), None)
    if control_name is not None:
        combine = tree.nodes.new('ShaderNodeCombineColor')
        # Standard Blinn multiplies specular_map by control.r; character Blinn
        # has only control.r. Never apply the source mask twice.
        put(tree, combine.inputs[0], 1. if has_specular_map else builder.signal(d.specular_mask))
        put(tree, combine.inputs[1], builder.signal(gloss))
        put(tree, combine.inputs[2], emission.outputs[0] if control_name == 'control_map_spglsi' and d.emission is not None else 1.)
        alpha = emission.outputs[0] if d.emission is not None and not has_texture('selfillum_mod_map') and d.family != 'unlit' else 1.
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
