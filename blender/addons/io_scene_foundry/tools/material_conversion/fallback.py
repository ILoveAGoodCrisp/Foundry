"""Recover a static, editable surface when a full shader translation fails."""
from importlib import import_module

from ... import utils
from ..material_bitmap_mapping import _uv_transform
from ..shader_nodes import connected_nodes, constant_input
from . import finish_conversion
from .common import WHITE, mul
from .graph import GraphBuilder
from .model import GAME_PROFILES, ConversionResult, Diagnostic, MaterialDescription, Status


_BASE = ('base_map', 'color_map', 'base_color', 'diffuse_map', 'alpha_blend_map',
         'base_map_m_0', 'r_color', 'albedo', 'color', 'detail_map')
_NORMAL = ('bump_map', 'normal_map', 'normal', 'bump_map_m_0', 'r_normal')
_EMISSION = ('self_illum_map', 'selfillum_map', 'selfillum_mod_map', 'emission_color')
_ALPHA = ('alpha_test_map', 'alpha', 'opacity_map', 'alpha_blend_map')
_MAP_NAMES = set(_BASE + _NORMAL + _EMISSION + _ALPHA)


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
    for node in connected_nodes(tree):
        if not any(port.type == 'SHADER' for port in node.outputs):
            continue
        for port in node.inputs:
            key = port.name.casefold().removesuffix('.rgb').replace(' ', '_')
            if key == 'alpha_test_map.a':
                key = 'alpha_test_map'
            if key in {'alpha_test', 'alpha_tested', 'blend_mode', 'self_illumination',
                       'emission_strength', 'material_is_two_sided', 'two_sided'}:
                controls.setdefault(key, constant_input(port))
            if port.type == 'RGBA' and key not in colors:
                value = constant_input(port)
                if isinstance(value, (float, int)):
                    colors[key] = (value, value, value, 1.)
                elif value is not None:
                    colors[key] = tuple(value)
            if key in textures or key not in _MAP_NAMES or not port.is_linked:
                continue
            image = _image(link.from_node for link in port.links)
            if image is not None:
                textures[key] = image
        if node.type == 'GROUP' and node.node_tree and node.node_tree.get('foundry_source_compiled'):
            for sample in node.node_tree.nodes:
                key = sample.get('foundry_material_parameter', '').casefold()
                if (sample.type == 'TEX_IMAGE' and key in _MAP_NAMES
                        and not sample.get('foundry_preview_only') and _image([sample])):
                    textures.setdefault(key, sample)
    if not textures:
        # A custom shader may use arbitrary socket names.
        image = _image(connected_nodes(tree))
        if image is not None:
            textures['base_map'] = image
    return textures, colors, controls


def _sample(builder, source, diagnostics):
    """Sample the bitmap independently of unsupported runtime coordinate nodes."""
    node = builder.tree.nodes.new('ShaderNodeTexImage')
    node.image = source.image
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
        tint = next((colors[key] for key in ('base_color', 'water_color', 'color') if key in colors),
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
    return finish_conversion(material, result, layout=layout)
