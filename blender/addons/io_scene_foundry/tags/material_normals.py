"""Decode each H4/H2A normal sample before the template blends it.

Templates consume OpenGL-encoded tangent normals, often for several purposes
(surface, reflection and coordinate offsets). A final-node convention cannot
represent mixed inputs. Decode each sample with a native Normal Map node in
WORLD space: this exposes signed components without applying a mesh UV basis.
Re-encode those components for the template's existing tangent-space blending.
Its final tangent Normal Map node still applies the actual surface/UV basis.
There are no image edits or manual green inversions; UV-less projections work.
"""
import bpy
from pathlib import Path

from ..rendering.material_shader_library import parameter_key

REVISION = 1


def normal_sample_group(convention):
    name = f'Foundry {convention} normal sample v{REVISION}'
    existing = bpy.data.node_groups.get(name)
    if existing is not None and existing.get('foundry_normal_sample') == REVISION:
        return existing
    tree = bpy.data.node_groups.new(name, 'ShaderNodeTree')
    tree['foundry_normal_sample'] = REVISION
    tree.interface.new_socket(name='Color', in_out='INPUT', socket_type='NodeSocketColor')
    tree.interface.new_socket(name='Color', in_out='OUTPUT', socket_type='NodeSocketColor')
    source = tree.nodes.new('NodeGroupInput')
    target = tree.nodes.new('NodeGroupOutput')

    # Halo's two-channel formats and legacy cached images need Z reconstructed.
    separate = tree.nodes.new('ShaderNodeSeparateXYZ')
    tree.links.new(source.outputs['Color'], separate.inputs[0])
    def math(operation, *values):
        node = tree.nodes.new('ShaderNodeMath'); node.operation = operation
        for socket, value in zip(node.inputs, values):
            if isinstance(value, (int, float)): socket.default_value = value
            else: tree.links.new(value, socket)
        return node.outputs[0]
    x = math('MULTIPLY_ADD', separate.outputs[0], 2, -1)
    y = math('MULTIPLY_ADD', separate.outputs[1], 2, -1)
    squared = math('MULTIPLY_ADD', x, x, math('MULTIPLY', y, y))
    z = math('SQRT', math('MAXIMUM', math('SUBTRACT', 1, squared), 0))
    encoded = tree.nodes.new('ShaderNodeCombineXYZ')
    tree.links.new(separate.outputs[0], encoded.inputs[0])
    tree.links.new(separate.outputs[1], encoded.inputs[1])
    tree.links.new(math('MULTIPLY_ADD', z, .5, .5), encoded.inputs[2])
    normal = tree.nodes.new('ShaderNodeNormalMap')
    normal.name = 'Decode bitmap convention'; normal.convention = convention
    normal.space = 'WORLD'
    tree.links.new(encoded.outputs[0], normal.inputs['Color'])
    encode = tree.nodes.new('ShaderNodeVectorMath'); encode.operation = 'MULTIPLY_ADD'
    encode.inputs[1].default_value = (.5, .5, .5)
    encode.inputs[2].default_value = (.5, .5, .5)
    tree.links.new(normal.outputs['Normal'], encode.inputs[0])
    tree.links.new(encode.outputs[0], target.inputs['Color'])
    # Keep the generated helper inspectable in the node editor.
    depths = {}
    rows = {}
    for node in tree.nodes:
        depth = max((depths.get(link.from_node, 0) + 1
                     for socket in node.inputs for link in socket.links), default=0)
        depths[node] = depth
    depths[target] = depths[encode] + 1
    for node in tree.nodes:
        depth = depths[node]
        row = rows.get(depth, 0); rows[depth] = row + 1
        node.location = (depth * 210, -row * 220)
    return tree


def parameter_conventions(reader, parameters):
    """Resolve overrides and shader defaults exactly as material image import does."""
    from .bitmap import BitmapTag
    result = {}
    for parameter in parameters.values():
        if parameter.type != 0:
            continue
        path = parameter.default_bitmap
        for element in reader.block_parameters.Elements:
            if element.Fields[0].GetStringData() == parameter.name:
                path = element.SelectField('bitmap').Path or path
                break
        if path is None or not Path(path.Filename).is_file():
            continue
        with BitmapTag(path=path) as bitmap:
            if bitmap.used_as_normal_map():
                result[parameter.name] = bitmap.normal_type().name
    return result


def adapt_socket(tree, source, destinations, convention, parameter):
    destinations = list(destinations)
    if not destinations:
        return
    adapter = tree.nodes.new('ShaderNodeGroup')
    adapter.node_tree = normal_sample_group(convention)
    adapter.label = f'{parameter}: {convention}'
    adapter['foundry_material_texture_input'] = 'Color'
    adapter.location = (source.node.location.x + 220, source.node.location.y)
    tree.links.new(source, adapter.inputs['Color'])
    for socket in destinations:
        tree.links.new(adapter.outputs['Color'], socket)
    return adapter


def setup_material_normals(reader, tree, surface, parameters, conventions=None):
    """Apply to local samples, never mutate a shared template or bitmap image."""
    if conventions is None:
        conventions = parameter_conventions(reader, parameters)
    if surface.node_tree.get('foundry_source_compiled'):
        tree = surface.node_tree
        for node in list(tree.nodes):
            name = node.get('foundry_material_parameter')
            if (node.type != 'TEX_IMAGE' or name not in conventions
                    or node.get('foundry_source_alpha') or node.get('foundry_preview_only')):
                continue
            color = node.outputs['Color']
            destinations = []
            for link in list(color.links):
                consumer = link.to_node
                if consumer.type == 'GROUP' and consumer.node_tree.get('foundry_normal_sample'):
                    consumer.node_tree = normal_sample_group(conventions[name])
                    consumer.label = f'{name}: {conventions[name]}'
                else:
                    destinations.append(link.to_socket)
            adapt_socket(tree, color, destinations, conventions[name], name)
    else:
        bindings = {parameter_key(label): p.name for p in parameters.values()
                    for label in (p.name, p.ui_name) if p.name in conventions}
        for socket in surface.inputs:
            name = bindings.get(parameter_key(socket.name.partition('.')[0]))
            if name is None or not socket.is_linked or socket.type not in {'RGBA', 'VECTOR'}:
                continue
            source = socket.links[0].from_socket
            if source.node.type == 'GROUP' and source.node.node_tree.get('foundry_normal_sample'):
                source.node.node_tree = normal_sample_group(conventions[name])
                source.node.label = f'{name}: {conventions[name]}'
                continue
            adapt_socket(tree, source, [socket], conventions[name], name)
