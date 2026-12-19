"""Recover a static, editable surface when a full shader translation fails."""
from importlib import import_module
import re

from ... import utils
from ..material_bitmap_mapping import _uv_transform
from ..shader_nodes import connected_nodes, constant_input
from . import finish_conversion
from .common import WHITE, mul, channel, SPECULAR_TINTS, GLANCING_SPECULAR_TINTS
from .graph import GraphBuilder
from .model import GAME_PROFILES, H3_GAMES, ConversionResult, Diagnostic, MaterialDescription, Status, expression


_BASE = ('base_map', 'color_map', 'base_color', 'diffuse_map', 'alpha_blend_map',
         'base_map_m_0', 'r_color', 'albedo', 'color', 'layer_color', 'detail_map')
_NORMAL = ('bump_map', 'normal_map', 'normal', 'bump_map_m_0', 'r_normal', 'layer_normal')
_EMISSION = ('self_illum_map', 'selfillum_map', 'selfillum_mod_map', 'emission_color')
_ALPHA = ('alpha_test_map', 'alpha', 'opacity_map', 'alpha_blend_map')
_MASK = ('specular_mask_texture', 'specular_mask_mult_texture', 'specular_map')
_MAP_NAMES = set(_BASE + _NORMAL + _EMISSION + _ALPHA + _MASK + ('multipurpose_map',))
_H2_EFFECT_MAPS = {
    'cloud_map': 'base_map', 'waves1': 'base_map', 'foreground_map': 'base_map',
    'alpha_map_texture': 'alpha_blend_map', 'alpha_map.a': 'opacity_map',
}


def _map_role(name):
    # Compiled material groups use both layer0_coMap and layer_0_normal_map.
    # Prefer the lowest authored layer when the destination has a single slot.
    key = name.casefold().removesuffix('.rgb').replace(' ', '_')
    layer = re.fullmatch(r'layer_?(\d+)_(co_?map|color_map|diffuse_map|base_map|normal_map|bump_map|nm_?map)', key)
    if layer:
        role = 'layer_normal' if layer[2] in {'normal_map', 'bump_map', 'nmmap', 'nm_map'} else 'layer_color'
        return role, int(layer[1])
    return key, 0


def _image(nodes):
    """Find an original bitmap through preview wrappers and normal-map nodes."""
    pending = list(nodes)
    seen = set()
    while pending:
        node = pending.pop(0)
        if node in seen:
            continue
        seen.add(node)
        if node.type == 'TEX_IMAGE':
            image = node.image
            if image and image.source in {'FILE', 'GENERATED'} and min(image.size) > 0:
                return node
            continue
        original = node.inputs.get('Original Color')
        inputs = [original] if original is not None else node.inputs
        pending.extend(link.from_node for port in inputs for link in port.links)


def _surface_inputs(tree):
    # Prefer named parameters over incidental images such as masks and noise.
    textures = {}
    colors = {}
    controls = {}
    layers = {}
    has_h2_template = False
    for node in connected_nodes(tree):
        if not any(port.type == 'SHADER' for port in node.outputs):
            continue
        h2 = node.type == 'GROUP' and node.node_tree and node.node_tree.get('h2_template')
        if h2:
            has_h2_template = True
        for port in node.inputs:
            key, layer = _map_role(port.name)
            if h2:
                key = _H2_EFFECT_MAPS.get(key, key)
            if key.removesuffix('.a') in _MASK + ('alpha_test_map',):
                key = key.removesuffix('.a')
            if key in {'alpha_test', 'alpha_tested', 'blend_mode', 'self_illumination',
                       'multipurpose_map_uses_og_xbox_channel_order',
                       'emission_strength', 'material_is_two_sided', 'two_sided', 'specular_mask',
                       'material_model', 'specular_coefficient', 'specular_intensity', 'specular_ior_level',
                       'point_specular_contribution', 'analytical_specular_contribution',
                       'wide_specular_contribution', 'area_specular_contribution', 'normal_specular_power'}:
                controls.setdefault(key, constant_input(port))
            if port.type == 'RGBA' and key not in colors:
                value = constant_input(port)
                if isinstance(value, (float, int)):
                    colors[key] = (value, value, value, 1.)
                elif value is not None:
                    colors[key] = tuple(value)
            if layer >= layers.get(key, float('inf')) or key not in _MAP_NAMES or not port.is_linked:
                continue
            image = _image(link.from_node for link in port.links)
            if image is not None:
                textures[key] = image
                layers[key] = layer
        if node.type == 'GROUP' and node.node_tree and node.node_tree.get('foundry_source_compiled'):
            for sample in node.node_tree.nodes:
                key, layer = _map_role(sample.get('foundry_material_parameter', ''))
                if (sample.type == 'TEX_IMAGE' and key in _MAP_NAMES
                        and not sample.get('foundry_preview_only') and not sample.get('foundry_source_alpha')
                        and _image([sample])):
                    if layer < layers.get(key, float('inf')):
                        textures[key] = sample
                        layers[key] = layer
    if not textures and not has_h2_template:
        # Custom shaders may use arbitrary socket names. On H2 templates
        # this would promote plasma noise or packed meter data to albedo.
        image = _image(connected_nodes(tree))
        if image is not None:
            textures['base_map'] = image
    return textures, colors, controls


def _sample(builder, source, diagnostics):
    """Sample the bitmap independently of unsupported runtime coordinate nodes."""
    node = builder.tree.nodes.new('ShaderNodeTexImage')
    node.image = source.image.get('foundry_bitmap_export_source') or source.image
    space = source.get('foundry_source_color_space_id')
    if space:
        # Compiled previews perform gamma decoding within their shader group.
        from ...bitmap_color_space import bitmap_color_space_id, set_bitmap_color_space
        if bitmap_color_space_id(node.image) != space:
            node.image = node.image.copy()
            builder.images.append(node.image)
            set_bitmap_color_space(node.image, space)
    node.extension = source.extension
    node.interpolation = source.interpolation
    try:
        uv, matrix, tiling = _uv_transform(source, include_tiling=True)
    except ValueError as error:
        diagnostics.append(Diagnostic('default_uv', f'{source.image.name} uses the active UV map. {error}'))
    else:
        mapping = builder.mapping(uv, (matrix[0, 0], matrix[1, 1], 1.),
                                  (matrix[0, 2], matrix[1, 2], 0.), tiling)
        builder.tree.links.new(mapping.outputs[0], node.inputs['Vector'])
    return node


def build_fallback(material, source_game, target_game, project, reason, *, layout=True):
    """Keep the original graph available and connect a simpler exportable surface."""
    project = project or utils.get_project(use_external=False)
    had_nodes = material.node_tree is not None
    material.use_nodes = True
    tree = material.node_tree
    result = ConversionResult(source_game, target_game, status=Status.APPROXIMATE,
                              family='surface', strategy='static_fallback')
    result.diagnostics.append(Diagnostic('simplified_surface', f'Used a simplified surface. {reason}'))
    textures, colors, controls = _surface_inputs(tree) if had_nodes else ({}, {}, {})
    if 'layer_color' in textures or 'layer_normal' in textures:
        result.diagnostics.append(Diagnostic('surface_layer',
            'Used the first available colour and normal layers. Mesh-dependent blending is omitted.'))
    base = next((textures[key] for key in _BASE if key in textures), None)
    normal = next((textures[key] for key in _NORMAL if key in textures), None)
    emission = next((textures[key] for key in _EMISSION if key in textures), None)
    alpha = next((textures[key] for key in _ALPHA if key in textures), None)
    alpha_mode = controls.get('alpha_test', controls.get('alpha_tested'))
    if alpha_mode == 'from_albedo_alpha':
        alpha = base
    illumination = controls.get('self_illumination')
    if illumination in {'off', 'none'} or controls.get('emission_strength') == 0:
        emission = None
    elif illumination == 'from_diffuse':
        emission = base
    tint = next((colors[key] for key in ('albedo_color', 'color_tint', 'alpha_blend_color')
                 if key in colors), WHITE)
    if base is None:
        keys = ('base_map', 'diffuse_map') if source_game == 'halo1' else ()
        tint = next((colors[key] for key in keys + ('base_color', 'water_color', 'color') if key in colors),
                    tint if tint != WHITE else tuple(material.diffuse_color))
    original = set(tree.nodes)
    builder = GraphBuilder(tree, getattr(project, 'data_directory', None), target_game)
    description = MaterialDescription(source_game, '', base_color=tint)
    description.alpha_test = bool(alpha_mode and alpha_mode not in {'off', 'none'})
    description.two_sided = bool(controls.get('material_is_two_sided', controls.get('two_sided')))
    blend = controls.get('blend_mode')
    if blend and blend != 'opaque':
        description.blend_mode = 'alpha_blend'
    elif not blend and material.surface_render_method == 'BLENDED' and not description.alpha_test:
        description.blend_mode = 'alpha_blend'
    elif alpha is not None and 'alpha' in textures and alpha_mode is None:
        description.alpha_test = True
    try:
        if base is not None:
            sample = _sample(builder, base, result.diagnostics)
            description.base_color = mul(sample.outputs['Color'], tint)
            description.opacity = sample.outputs['Alpha']
        # Keep independent lighting inputs even if a different branch forced
        # the surface fallback. In particular, diffuse alpha often masks metal.
        mask_mode = controls.get('specular_mask')
        if mask_mode == 'specular_mask_from_diffuse':
            description.specular_mask = description.opacity
        elif mask_mode in {'specular_mask_from_texture', 'specular_mask_mult_diffuse',
                           'specular_mask_from_color_texture'}:
            key = 'specular_mask_mult_texture' if mask_mode == 'specular_mask_mult_diffuse' else 'specular_mask_texture'
            if key in textures:
                mask = _sample(builder, textures[key], result.diagnostics)
                description.specular_mask = (channel(mask.outputs['Color']) if mask_mode == 'specular_mask_from_color_texture' and source_game not in H3_GAMES
                                             else mask.outputs['Alpha'])
                if mask_mode == 'specular_mask_mult_diffuse':
                    description.specular_mask = expression('MULTIPLY', description.opacity, description.specular_mask)
        elif source_game == 'halo1' and 'multipurpose_map' in textures:
            # Even when another input forced a simplified surface, a packed
            # control bitmap must never become the fallback diffuse texture.
            from .halo1 import model_channels
            packed = _sample(builder, textures['multipurpose_map'], result.diagnostics)
            xbox = controls.get('multipurpose_map_uses_og_xbox_channel_order')
            if xbox is not None:
                _, _, description.specular_mask, _ = model_channels(packed.outputs['Color'], packed.outputs['Alpha'], xbox)
            result.diagnostics.append(Diagnostic('ce_multipurpose',
                'The simplified surface omits multipurpose detail, illumination and change color'))
        elif source_game in {'halo4', 'halo2a'} and 'specular_map' in textures:
            mask = _sample(builder, textures['specular_map'], result.diagnostics)
            description.specular_mask = channel(mask.outputs['Color'])
        specular_color = next((colors[key] for key in SPECULAR_TINTS if key in colors), None)
        glancing_color = next((colors[key] for key in GLANCING_SPECULAR_TINTS if key in colors), None)
        intensity = next((controls[key] for key in ('specular_coefficient', 'specular_intensity', 'specular_ior_level')
                          if isinstance(controls.get(key), (float, int))), None)
        if controls.get('material_model') == 'diffuse_only':
            description.specular_intensity = 0.
        elif intensity is not None:
            description.specular_intensity = intensity
        elif (target_game == 'halo1' and specular_color is None and glancing_color is None
              and not any(key in textures for key in _MASK) and mask_mode not in {
                  'specular_mask_from_diffuse', 'specular_mask_from_texture',
                  'specular_mask_mult_diffuse', 'specular_mask_from_color_texture'}):
            description.specular_intensity = 0.
        if isinstance(controls.get('normal_specular_power'), (float, int)):
            description.specular_power = controls['normal_specular_power']
        description.specular_color = specular_color or glancing_color or WHITE
        description.glancing_specular_color = glancing_color or description.specular_color
        if target_game == 'halo1':
            if source_game == 'halo2' and (specular_color is not None or glancing_color is not None):
                description.extensions['specular_tint_gamma'] = 2.2
            lighting = {}
            for lobe, keys in (('point', ('point_specular_contribution', 'analytical_specular_contribution')),
                               ('wide', ('wide_specular_contribution', 'area_specular_contribution'))):
                value = next((controls[key] for key in keys if isinstance(controls.get(key), (float, int))), None)
                if value is not None:
                    lighting[lobe] = value
            description.extensions['specular_lighting'] = lighting
        if alpha is not None and alpha != base:
            description.opacity = _sample(builder, alpha, result.diagnostics).outputs['Alpha']
        if normal is not None:
            description.normal = _sample(builder, normal, result.diagnostics).outputs['Color']
            if source_game in {'halo4', 'halo2a'}:
                description.normal_convention = 'OPENGL'
        if emission is not None:
            description.emission = _sample(builder, emission, result.diagnostics).outputs['Color']
        writer = import_module('.' + GAME_PROFILES[target_game].writer, __package__)
        plan = writer.plan(description, project, target_game=target_game)
        target = writer.write(plan, builder)
        result.template = plan.template
        result.diagnostics.extend(plan.diagnostics)
    except Exception as error:
        for node in set(tree.nodes) - original:
            tree.nodes.remove(node)
        builder.rollback()
        # All game tag writers support the ordinary Blender surface path.
        result.strategy = 'principled_fallback'
        result.template = 'Principled BSDF'
        result.diagnostics.append(Diagnostic('basic_surface', f'Used Principled BSDF. {error}'))
        target = tree.nodes.new('ShaderNodeBsdfPrincipled')
        target.inputs['Base Color'].default_value = tint
        image = None
        if base is not None:
            image = tree.nodes.new('ShaderNodeTexImage')
            image.image = base.image
            tree.links.new(image.outputs['Color'], target.inputs['Base Color'])
        if description.alpha_test or description.blend_mode != 'opaque':
            if alpha is not None and alpha != base:
                image = tree.nodes.new('ShaderNodeTexImage')
                image.image = alpha.image
            if image is not None:
                tree.links.new(image.outputs['Alpha'], target.inputs['Alpha'])

    material.surface_render_method = 'BLENDED' if description.blend_mode != 'opaque' else 'DITHERED'
    output = next((node for node in tree.nodes if node.type == 'OUTPUT_MATERIAL'
                   and node.is_active_output and node.target in {'ALL', 'EEVEE'}), None)
    if output is None:
        output = tree.nodes.new('ShaderNodeOutputMaterial')
    tree.links.new(next(port for port in target.outputs if port.type == 'SHADER'), output.inputs['Surface'])
    # Drop temporary sampling/math nodes used only to bake the new bitmaps.
    for node in set(tree.nodes) - original - set(connected_nodes(tree)):
        if node.type != 'OUTPUT_MATERIAL':
            tree.nodes.remove(node)
    return finish_conversion(material, result, project=project, layout=layout)
