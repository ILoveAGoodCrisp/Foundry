"""Texture-coordinate sampling required by H4/H2AMP material templates."""
from math import pi

import bpy

from .. import utils
from ..rendering.material_shader_library import MATERIAL_LIBRARIES, parameter_key, source_shader


# texcoord.zw bindings for the hand-built variants. Source-compiled groups
# already own their sampling graphs. UV selection precedes tiling and wrapping.
SECOND_UV = {
    'srf_blinn_detail_uv2': ('color_detail_map',),
    'srf_blinn_reflection_detail_uv2': ('color_detail_map',),
    'srf_layered_three_height_uv2': ('blend_map',),
    'srf_layered_two_height_uv2': ('blend_map', 'layer1_coMap', 'layer1_nmMap', 'layer1_spMap'),
    'srf_matcap_normal_uv2': ('normal_map',),
    'srf_ca_skybox_cloudlayer_masked': ('cloud_mask_map',),
    'srf_ca_skybox_halo': ('shadow_map',),
    # USE_FIRST_UV_BLEND keeps the terrain blend map on the primary channel.
    'srf_pbr_ca_terrain_2uv_blendon1': ('macro_normal_map',),
}


def _socket(node, name):
    key = parameter_key(name)
    return next((s for s in node.inputs if parameter_key(s.name) == key), None)


def _texture(node, name):
    socket = _socket(node, name)
    if socket is not None and socket.links:
        source = socket.links[0].from_node
        if source.type == 'TEX_IMAGE':
            return source


def _duplicate(tree, texture):
    copy = tree.nodes.new('ShaderNodeTexImage')
    for attr in ('image', 'extension', 'interpolation', 'projection', 'projection_blend'):
        setattr(copy, attr, getattr(texture, attr))
    if texture.inputs['Vector'].links:
        tree.links.new(_copy_vector_chain(tree, texture.inputs['Vector'].links[0].from_socket), copy.inputs['Vector'])
    return copy


def _copy_vector_chain(tree, output):
    node = output.node
    if node.type not in {'GROUP', 'MAPPING', 'REROUTE'} or node.inputs.get('Vector') is None:
        return output
    copy = tree.nodes.new(node.bl_idname)
    if node.type == 'GROUP':
        copy.node_tree = node.node_tree
    elif node.type == 'MAPPING':
        copy.vector_type = node.vector_type
    for key, value in node.items():
        copy[key] = value
    for source, target in zip(node.inputs, copy.inputs):
        if source.links:
            upstream = source.links[0].from_socket
            tree.links.new(_copy_vector_chain(tree, upstream) if source.name == 'Vector' else upstream, target)
        elif hasattr(source, 'default_value'):
            target.default_value = source.default_value
    return next(s for s in copy.outputs if s.identifier == output.identifier)


def _vector_input(texture, before_transform=False):
    socket = texture.inputs['Vector']
    seen = set()
    while socket.links:
        node = socket.links[0].from_node
        if node in seen:
            break
        seen.add(node)
        address = node.type == 'GROUP' and node.node_tree and 'foundry_address_modes' in node.node_tree
        if not address and not before_transform:
            break
        upstream = node.inputs.get('Vector')
        if upstream is None:
            break
        socket = upstream
    return socket


def _uv(tree, name='UVMap0'):
    node = tree.nodes.new('ShaderNodeUVMap')
    node.uv_map = name
    return node.outputs['UV']


def _reflection_coordinates(composite):
    """Sample RGB and alpha along the same HLSL reflect(view, normal) ray."""
    from ..rendering.material_lighting_nodes import Graph, layout_nodes, socket

    name = 'Foundry cubemap reflection' + (' with detail' if composite else '')
    group = bpy.data.node_groups.get(name)
    if group and group.get('foundry_cubemap_coordinates'):
        return group
    group = bpy.data.node_groups.new(name, 'ShaderNodeTree')
    group['foundry_cubemap_coordinates'] = True
    socket(group, 'Base', 'NodeSocketColor', default=(.5, .5, 1., 1.))
    if composite:
        socket(group, 'Detail', 'NodeSocketColor', default=(.5, .5, 1., 1.))
        socket(group, 'Detail amount', 'NodeSocketFloat', default=1.)
    socket(group, 'Reflection normal', 'NodeSocketFloat', default=1.)
    socket(group, 'Vector', 'NodeSocketVector', 'OUTPUT')
    socket(group, 'Alpha UV', 'NodeSocketVector', 'OUTPUT')
    g = Graph(group)
    ins = g.node('NodeGroupInput').outputs
    out = g.node('NodeGroupOutput')
    encoded = ins['Base']
    if composite:
        blend = g.node('ShaderNodeGroup', node_tree=composite)
        g.link(encoded, blend.inputs['Color1'])
        g.link(1., blend.inputs['Strength1'])
        g.link(ins['Detail'], blend.inputs['Color2'])
        g.link(ins['Detail amount'], blend.inputs['Strength2'])
        encoded = blend.outputs['Color']
    mapped = g.node('ShaderNodeNormalMap')
    g.link(encoded, mapped.inputs['Color'])
    geometry = g.node('ShaderNodeNewGeometry').outputs
    delta = g.vector('SUBTRACT', mapped.outputs['Normal'], geometry['Normal'])
    normal = g.vector('ADD', geometry['Normal'], g.scale(delta, ins['Reflection normal']))
    incident = g.scale(geometry['Incoming'], -1.)
    twice = g.math('MULTIPLY', 2., g.vector('DOT_PRODUCT', normal, incident))
    ray = g.vector('NORMALIZE', g.vector('SUBTRACT', incident, g.scale(normal, twice)))
    g.link(ray, out.inputs['Vector'])

    # Environment Texture exposes RGB only. Reuse the existing alpha sampler
    # with Blender's direction_to_equirectangular projection (camera/projection.h).
    split = g.node('ShaderNodeSeparateXYZ')
    g.link(ray, split.inputs[0])
    x, y, z = split.outputs
    uv = g.node('ShaderNodeCombineXYZ')
    g.link(g.math('SUBTRACT', .5, g.math('DIVIDE', g.math('ARCTAN2', y, x), 2 * pi)), uv.inputs[0])
    g.link(g.math('ADD', .5, g.math('DIVIDE', g.math('ARCSINE', z), pi)), uv.inputs[1])
    g.link(uv.outputs[0], out.inputs['Alpha UV'])
    layout_nodes(group, group.nodes)
    return group


def setup_reflection_vector(tree, surface):
    """Share the adapted normal samples of hand-built reflection templates."""
    port = surface.inputs.get('reflection_map')
    if port is None or not port.is_linked or 'normal_map' not in surface.inputs:
        return
    cubemap = port.links[0].from_node
    if cubemap.type != 'TEX_ENVIRONMENT' or cubemap.inputs['Vector'].is_linked:
        return
    detail = surface.node_tree.get('foundry_composite_detail')
    composite = None
    if detail:
        composite = next((n.node_tree for n in surface.node_tree.nodes if n.type == 'GROUP'
                          and n.node_tree.name.startswith('.Foundry CompositeDetailNormalMap')), None)
    helper = tree.nodes.new('ShaderNodeGroup')
    helper.node_tree = _reflection_coordinates(composite)
    for role, target in (('normal_map', 'Base'), (detail, 'Detail'), ('detail_normals', 'Detail amount'),
                         ('reflection_normal', 'Reflection normal')):
        if not role or role not in surface.inputs or target not in helper.inputs:
            continue
        source = surface.inputs[role]
        if source.is_linked:
            tree.links.new(source.links[0].from_socket, helper.inputs[target])
        elif source.type in {'VALUE', 'BOOLEAN'}:
            helper.inputs[target].default_value = float(source.default_value)
    tree.links.new(helper.outputs['Vector'], cubemap.inputs['Vector'])
    alpha = _texture(surface, 'reflection_map_alpha')
    if alpha and alpha.image == cubemap.image:
        alpha.extension = 'EXTEND'
        tree.links.new(helper.outputs['Alpha UV'], alpha.inputs['Vector'])


def _coordinates(tree, texture, before_transform=False):
    socket = _vector_input(texture, before_transform)
    return socket, socket.links[0].from_socket if socket.links else _uv(tree)


def _offset(tree, texture, offset, before_transform=False):
    socket, previous = _coordinates(tree, texture, before_transform)
    add = tree.nodes.new('ShaderNodeVectorMath'); add.operation = 'ADD'
    tree.links.new(previous, add.inputs[0]); tree.links.new(offset, add.inputs[1])
    tree.links.new(add.outputs['Vector'], socket)


def _time(tree):
    node = tree.nodes.new('ShaderNodeValue'); node.label = 'Shader time (seconds)'
    driver = node.outputs[0].driver_add('default_value').driver
    for name, path in (('start', 'frame_start'), ('fps', 'render.fps'), ('base', 'render.fps_base')):
        variable = driver.variables.new(); variable.name = name; variable.type = 'SINGLE_PROP'
        variable.targets[0].id_type = 'SCENE'; variable.targets[0].id = bpy.context.scene
        variable.targets[0].data_path = path
    driver.expression = '(frame - start) * base / fps'
    return node.outputs[0]


def setup_material_vectors(material, tree, surface, ui_parameters, true_parameters):
    shader = source_shader(surface.node_tree)
    basename = shader.rsplit('/', 1)[-1]
    library = MATERIAL_LIBRARIES[material.game]

    for role in SECOND_UV.get(basename, ()):
        texture = _texture(surface, role)
        if texture:
            utils.insert_uv_map_node(texture, 'UVMap1')
    if basename == 'srf_matcap_normal_uv2':
        # The edge-map vector helper has its own normal sample.
        for node in tree.nodes:
            if (node.type == 'GROUP' and node.node_tree and
                    node.node_tree.get('foundry_resource_name') == 'srf_matcap_normal_uv2 - edge_map_vector'):
                texture = _texture(node, 'normal_map')
                if texture:
                    utils.insert_uv_map_node(texture, 'UVMap1')

    def helper(name):
        resource = utils.add_node_from_resources(library, name)
        if resource is None:
            return None
        node = tree.nodes.new('ShaderNodeGroup'); node.node_tree = resource
        material.populate_chiefster_node(tree, node, ui_parameters, true_parameters)
        if 'time' in node.inputs:
            tree.links.new(_time(tree), node.inputs['time'])
        return node

    if basename in {'srf_ca_color_warp', 'srf_ca_color_warp_vertmask'}:
        node = helper('srf_ca_color_warp [vector]')
        if node:
            for name in ('diffuseMap', 'selfIllumMap'):
                texture = _texture(surface, name)
                if texture:
                    _offset(tree, texture, node.outputs[0])

    elif basename.startswith('srf_forerunner_lewis_lights'):
        texture = _texture(surface, 'selfillum_map')
        if texture is None:
            return
        scroll = helper('srf_forerunner_lewis_lights - scroll_vector')
        vector = helper('srf_forerunner_lewis_lights - selfillum_map_vector')
        if scroll is None or vector is None:
            return
        uv = _uv(tree)
        tree.links.new(uv, scroll.inputs['UV']); tree.links.new(uv, vector.inputs['UV'])
        # Alpha is sampled at the original coordinates; only emission is warped.
        alpha = _socket(surface, 'selfillum_map_alpha')
        if alpha is not None:
            original = _duplicate(tree, texture)
            tree.links.new(original.outputs['Alpha'], alpha)
        for index in (1, 2):
            sample = _duplicate(tree, texture)
            # Give auxiliary samples their own address graph before changing UVs.
            from .shader_address import setup_address
            for link in list(sample.inputs['Vector'].links):
                tree.links.remove(link)
            tree.links.new(scroll.outputs[f'UV{index}'], sample.inputs['Vector'])
            setup_address(tree, sample, texture.get('foundry_address_modes', (0, 0)))
            tree.links.new(sample.outputs['Color'], vector.inputs[f'scrolling_map{index}'])
        tree.links.new(vector.outputs[0], _vector_input(texture, before_transform=True))

    elif basename == 'srf_ca_skybox_6texcombine':
        node = helper('srf_ca_skybox_6texcombine texture_vector')
        if node is None:
            return
        controls = helper('srf_ca_skybox_6texcombine UV controls')
        if controls is None:
            return
        tree.links.new(_uv(tree), controls.inputs['UV0'])
        tree.links.new(_uv(tree, 'UVMap1'), controls.inputs['UV1'])
        for index in range(1, 7):
            texture = _texture(surface, f'texture_{index:02}_map')
            if texture is None:
                continue
            # Keep these scalar parameters in a group so export can recover them.
            tree.links.new(controls.outputs[f'UV{index}'], _vector_input(texture, before_transform=True))
            scale = tree.nodes.new('ShaderNodeVectorMath'); scale.operation = 'SCALE'
            tree.links.new(node.outputs[0], scale.inputs[0])
            tree.links.new(controls.outputs[f'warp{(index-1)//2+1}'], scale.inputs['Scale'])
            _offset(tree, texture, scale.outputs['Vector'])

    elif shader == 'special/srf_energy_sword':
        core = _texture(surface, 'color_map')
        node = helper('srf_energy_sword vector [H2AMP]')
        if node is None:
            return
        if core:
            socket, coords = _coordinates(tree, core)
            tree.links.new(coords, node.inputs['color_map_uv'])
            second = _duplicate(tree, core)
            # The second flow phase must not share the first phase's address node.
            for link in list(second.inputs['Vector'].links): tree.links.remove(link)
            tree.links.new(node.outputs['UV1'], second.inputs['Vector'])
            from .shader_address import setup_address
            setup_address(tree, second, core.get('foundry_address_modes', (0, 0)))
            tree.links.new(node.outputs['UV0'], socket)
            mix = tree.nodes.new('ShaderNodeMixRGB')
            # Export the authored color sampler, not a texture in its flow graph.
            mix['foundry_material_texture_input'] = 'Color1'
            tree.links.new(node.outputs['flow_lerp'], mix.inputs[0])
            tree.links.new(core.outputs['Color'], mix.inputs[1]); tree.links.new(second.outputs['Color'], mix.inputs[2])
            tree.links.new(mix.outputs[0], _socket(surface, 'color_map'))
        for name in ('detail', 'fog'):
            texture = _texture(surface, name+'_map')
            if texture:
                _offset(tree, texture, node.outputs[name+'_offset'], before_transform=name=='fog')
