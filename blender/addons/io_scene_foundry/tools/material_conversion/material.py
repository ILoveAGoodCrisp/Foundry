"""Read reviewed H4/H2AMP Blinn and constant materials, including internal samples."""
from ...rendering.material_shader_library import parameter_key, source_shader
from .model import MaterialDescription, TextureSample, Diagnostic, UnsupportedMaterial, expression as expr
from .common import Inputs, WHITE, BLACK, NORMAL, NEUTRAL_DETAIL, mul, mix, channel, lighting_note
from ..material_bitmap_mapping import _is_texture_tiling, _uv_transform

SURFACES = {'srf_blinn', 'srf_blinn_clip', 'srf_blinn_detail', 'srf_blinn_twotone_detail',
            'srf_blinn_twotone_detail_reflection', 'srf_blinn_reflection', 'srf_blinn_reflection_clip',
            'srf_blinn_selfillum_mod', 'srf_blinn_selfillum', 'srf_blinn_selfillum_clip',
            'srf_char_blinn', 'srf_char_blinn_clip', 'srf_char_blinn_reflection_selfillum',
            'srf_constant', 'srf_constant_clip', 'srf_glass'}


def recognizes(source):
    return source.type == 'GROUP' and source.node_tree is not None and (
        source.node_tree.get('foundry_material_game') in {'halo4', 'halo2a'} or source_shader(source.node_tree).startswith('srf_'))


class MaterialInputs(Inputs):
    def normal_convention(self, name, value):
        port = self.port(name)
        consumers = [port.links[0].from_node] if port is not None and port.is_linked else []
        if isinstance(value, TextureSample):
            consumers.extend(link.to_node for link in value.node.outputs['Color'].links)
        for adapter in consumers:
            if adapter.type == 'GROUP' and adapter.node_tree and adapter.node_tree.get('foundry_normal_sample'):
                normal = next((n for n in adapter.node_tree.nodes if n.type == 'NORMAL_MAP'), None)
                if normal is not None:
                    return normal.convention
        return 'OPENGL'

    def has_texture(self, name):
        return self.port(name) is not None or any(n.type in {'TEX_IMAGE', 'TEX_ENVIRONMENT'} and
            parameter_key(n.get('foundry_material_parameter', '')) == parameter_key(name) and
            not n.get('foundry_preview_only') for n in self.source.node_tree.nodes)

    def texture(self, name, default=WHITE, *, alpha=False):
        port = self.port(name + '_alpha') if alpha else self.port(name)
        if port is not None:
            return self.get(port.name, default)
        if not self.source.node_tree.get('foundry_source_compiled'):
            port = self.port(name)
            if alpha and port is not None and port.is_linked:
                value = self.get(name)
                if hasattr(value, 'node') and value.node.type == 'TEX_IMAGE':
                    return value.node.outputs['Alpha']
            return default
        samples = [n for n in self.source.node_tree.nodes if n.type in {'TEX_IMAGE', 'TEX_ENVIRONMENT'}
                   and parameter_key(n.get('foundry_material_parameter', '')) == parameter_key(name)
                   and not n.get('foundry_preview_only') and not n.get('foundry_source_alpha')]
        for sampler in samples:
            pending = [link.from_node for link in sampler.inputs['Vector'].links]
            seen = set()
            while pending:
                node = pending.pop()
                if node in seen:
                    continue
                seen.add(node)
                if node.type not in {'REROUTE', 'GROUP_INPUT', 'UVMAP', 'TEX_COORD', 'MAPPING', 'MATH', 'VECT_MATH', 'COMBXYZ', 'SEPXYZ', 'VALUE', 'RGB', 'GROUP'}:
                    raise UnsupportedMaterial(f'{name}: {node.type} sampling needs an explicit mapping')
                if node.type == 'GROUP' and not node.get('foundry_material_transform') and not _is_texture_tiling(node):
                    raise UnsupportedMaterial(f'{name}: custom sampling groups need an explicit mapping')
                pending.extend(link.from_node for port in node.inputs for link in port.links)
        sample = next((n for n in samples if n.image is not None and not n.image.get('foundry_source_placeholder')), None)
        if sample is None:
            return default
        if sample.image.source not in {'FILE', 'GENERATED'}:
            raise UnsupportedMaterial(f'{name}: animated or tiled internal texture sampling is not supported')
        transform = next((n for n in sample.id_data.nodes if parameter_key(n.get('foundry_material_transform', '')) == parameter_key(name)), None)
        scale, location, uv = (1., 1., 1.), (0., 0., 0.), ''
        def constant(socket):
            if socket.is_linked:
                linked = socket.links[0].from_socket
                if linked.node.type == 'GROUP_INPUT':
                    return self.constant(linked.name)
                if linked.node.type in {'VALUE', 'RGB'}:
                    return linked.default_value
                raise UnsupportedMaterial(f'{name}: animated/procedural internal UVs need a dedicated mapping')
            return socket.default_value
        tiling = False
        if transform is not None:
            if _is_texture_tiling(transform):
                uv, matrix = _uv_transform(sample)
                scale = (matrix[0, 0], matrix[1, 1], 1.)
                location = (matrix[0, 2], matrix[1, 2], 0.)
                tiling = True
            elif transform.type == 'MAPPING':
                if any(abs(v) > 1e-7 for v in constant(transform.inputs['Rotation'])):
                    raise UnsupportedMaterial(f'{name}: rotated internal texture coordinates require a mesh bake')
                scale, location = tuple(constant(transform.inputs['Scale'])), tuple(constant(transform.inputs['Location']))
                vector = transform.inputs['Vector']
                if vector.is_linked:
                    upstream = vector.links[0].from_node
                    if upstream.type == 'UVMAP':
                        uv = upstream.uv_map
                    elif upstream.type != 'TEX_COORD' or vector.links[0].from_socket.name != 'UV':
                        raise UnsupportedMaterial(f'{name}: internal projection requires a mesh bake')
            elif transform.get('foundry_transform_components'):
                ports = transform.inputs
                scale = (constant(ports['Scale X']) * constant(ports['Scale Multiplier']), constant(ports['Scale Y']) * constant(ports['Scale Multiplier']), 1.)
                location = (constant(ports['Translate X']), constant(ports['Translate Y']), 0.)
            else:
                raise UnsupportedMaterial(f'{name}: unreviewed internal texture transform')
        color_space = sample.get('foundry_source_color_space_id', sample.get('foundry_source_color_space', ''))
        return TextureSample(sample, 'Alpha' if alpha else 'Color', color_space, uv, scale, location, tiling)


def validate_implementation(source, source_game):
    """Custom implementations must not borrow semantics from their filenames."""
    if source.node_tree.get('foundry_source_compiled'):
        from ... import utils
        from .model import GAME_PROFILES
        from ..material_source_mapping import _material_files
        resource = utils.add_node_from_resources(GAME_PROFILES[source_game].library, source_shader(source.node_tree))
        if resource is None:
            raise UnsupportedMaterial('no compatible target or reviewed source resource is available')
        if _material_files(resource) != _material_files(source.node_tree):
            raise UnsupportedMaterial('Source-built shader implementations differ; a reviewed mapping is required')


def read(material, source, *, source_game='halo4'):
    template = source_shader(source.node_tree)
    if template not in SURFACES:
        raise UnsupportedMaterial(f'{template}: use a matching native template or a specialised conversion')
    validate_implementation(source, source_game)
    i = MaterialInputs(source)
    d = MaterialDescription(source_game, template, two_sided=bool(i.constant('material is two-sided', False)))
    base = i.texture('color_map')
    base_alpha = i.texture('color_map', 1., alpha=True)
    if 'detail' in template:
        base = mul(mul(base, i.texture('color_detail_map', NEUTRAL_DETAIL)), 2. ** 2.2)
    albedo = mul(base, i.get('albedo_tint', WHITE))
    d.base_color = mul(albedo, i.get('diffuse_intensity', 1.))
    d.blend_mode = i.constant('blend mode', 'opaque') or source.get('foundry_material_blend_mode', 'alpha_blend' if template == 'srf_glass' else 'opaque')
    d.alpha_test = 'clip' in template
    d.alpha_threshold = float(i.constant('clip_threshold', .5))
    d.opacity = base_alpha
    d.normal = i.texture('normal_map', NORMAL)
    d.normal_convention = i.normal_convention('normal_map', d.normal)
    control_name = next((key for key in ('control_map_spglrfsi', 'control_map_spglsi', 'control_map_spglrf') if i.has_texture(key)), 'control_map_spglrf')
    control = i.texture(control_name, WHITE)
    has_control = 'reflection' in template or 'selfillum' in template or template.startswith('srf_char') or template == 'srf_glass'
    has_specular = not template.startswith('srf_char') and template not in {'srf_glass', 'srf_blinn_selfillum'}
    d.specular_mask = channel(i.texture('specular_map', WHITE)) if has_specular else 1.
    if has_control:
        d.specular_mask = expr('MULTIPLY', d.specular_mask, channel(control))
    d.specular_mask = expr('MULTIPLY', d.specular_mask, expr('ADD',
        expr('MULTIPLY', base_alpha, i.get('diffuse_alpha_mask_specular', 0.)), expr('SUBTRACT', 1., i.get('diffuse_alpha_mask_specular', 0.))))
    gloss = channel(control, 1) if has_control else i.texture('specular_map', 1., alpha=True)
    inverse = expr('ADD', expr('MULTIPLY', i.get('specular_power_min', .01), gloss), expr('MULTIPLY', i.get('specular_power_max', .01), expr('SUBTRACT', 1., gloss)))
    d.specular_power = expr('DIVIDE', 1., expr('MAXIMUM', inverse, 1e-5))
    d.specular_color = i.constant('specular_color', WHITE)
    d.glancing_specular_color = i.constant('glancing_specular_color', d.specular_color)
    d.specular_intensity = float(i.constant('specular_intensity', 1.))
    if blend := i.get('specular_mix_albedo', 0.):
        d.extensions['specular_albedo_blend'] = (albedo, blend)
    reflection = i.texture('reflection_map', BLACK)
    if isinstance(reflection, TextureSample) or hasattr(reflection, 'is_output'):
        d.reflection = reflection
        d.reflection_color = i.constant('reflection_color', WHITE)
        d.reflection_intensity = float(i.constant('reflection_intensity', 1.))
        if control_name in {'control_map_spglrf', 'control_map_spglrfsi'}:
            # These shaders use control R for direct highlights and B for the cube.
            d.reflection_mask = channel(control, 2)
        if i.port('fresnel_mask_reflection') is not None:
            # At normal incidence and grazing incidence, N·V is 1 and 0 respectively.
            try:
                weight = i.constant('fresnel_mask_reflection', 0.)
                invert = min(1., max(0., i.constant('fresnel_inv', 1.)))
                power = max(0., i.constant('fresnel_power', 3.))
                intensity = i.constant('fresnel_intensity', 1.)
            except UnsupportedMaterial as exc:
                d.diagnostics.append(Diagnostic('reflection_fresnel', f'Used the base cubemap gain. {exc}'))
            else:
                d.extensions['reflection_fresnel_endpoints'] = tuple(
                    1. - weight + weight * intensity * cosine ** power for cosine in (1. - invert, invert)
                )
    if template.startswith('srf_constant'):
        d.family = 'unlit'
        d.emission = expr('ADD_COLOR', d.base_color, mul(mul(i.texture('selfillum_map'), i.get('si_color', BLACK)), i.get('si_intensity', 1.)))
    elif 'selfillum' in template:
        mask = channel(control, 2) if control_name == 'control_map_spglsi' else i.texture(control_name, 0., alpha=True)
        if template.endswith('_mod'):
            mask = expr('MULTIPLY', mask, channel(i.texture('selfillum_mod_map')))
        d.emission = mul(mul(mul(d.base_color, i.get('si_color', BLACK)), i.get('si_intensity', 1.)), mask)
    if template == 'srf_glass':
        d.family = 'glass'
    if i.constant('detail_normals', False):
        for key in ('detail_normal_map', 'normal_detail_map'):
            if i.has_texture(key):
                detail = i.texture(key, NORMAL)
                d.extensions['detail_normal'] = detail
                d.extensions['detail_normal_convention'] = i.normal_convention(key, detail)
                break
    lighting_note(d)
    return d
