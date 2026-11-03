"""Keep terrain colour blending without copying the Halo lighting shaders."""


class UnsupportedTerrain(ValueError):
    pass


def _socket(sockets, source):
    return next((item for item in sockets if item.identifier == source.identifier), None)


def _value(socket):
    value = socket.default_value
    return tuple(value) if hasattr(value, '__len__') and not isinstance(value, str) else value


def _assign(socket, value):
    if hasattr(value, 'node'):
        socket.id_data.links.new(value, socket)
    else:
        # Blender links convert scalar/colour/vector types implicitly. Constants
        # crossing group interfaces need the equivalent conversion here.
        default = socket.default_value
        if isinstance(value, (tuple, list)) and isinstance(default, (float, int)):
            value = sum(value[:3]) / 3
        elif isinstance(value, (float, int)) and hasattr(default, '__len__'):
            value = (value,) * min(3, len(default)) + ((1.,) if len(default) == 4 else ())
        elif isinstance(value, (tuple, list)) and hasattr(default, '__len__'):
            value = tuple(value[:len(default)]) + ((1.,) if len(default) > len(value) else ())
        socket.default_value = value


class ColourGraph:
    """Copy only upstream colour/UV nodes, inlining groups and freezing drivers."""

    def __init__(self, tree):
        self.tree = tree
        self.nodes = {}
        self.pending = set()

    def input(self, socket, context=()):
        if socket.is_linked:
            return self.output(socket.links[0].from_socket, context)
        if not hasattr(socket, 'default_value'):
            raise UnsupportedTerrain('Input has no colour value')
        return _value(socket)

    def output(self, socket, context=()):
        node = socket.node
        if node.type == 'GROUP_INPUT':
            if not context:
                raise UnsupportedTerrain('Unbound group input')
            return self.input(_socket(context[-1].inputs, socket), context[:-1])
        if node.type == 'REROUTE':
            return self.input(node.inputs[0], context)
        if node.mute:
            link = next((link for link in node.internal_links if link.to_socket == socket), None)
            if link:
                return self.input(link.from_socket, context)
        if node.type == 'GROUP' and node.node_tree:
            output = next((n for n in node.node_tree.nodes if n.type == 'GROUP_OUTPUT' and n.is_active_output), None)
            target = _socket(output.inputs, socket) if output else None
            if target is None or len(context) > 16:
                raise UnsupportedTerrain('Unsupported terrain group')
            return self.input(target, (*context, node))
        if node.bl_idname == 'GeometryNodeMenuSwitch':
            choice = self.input(node.inputs[0], context)
            names = [item.name for item in node.enum_definition.enum_items]
            if choice not in names:
                raise UnsupportedTerrain('Animated terrain menu')
            return self.input(node.inputs[names.index(choice) + 1], context)
        if not node.bl_idname.startswith('ShaderNode') or any(s.type == 'SHADER' for s in node.outputs):
            raise UnsupportedTerrain('Terrain colour uses a shader or unsupported node')
        if node.type in {'NORMAL_MAP', 'BUMP', 'SCRIPT', 'LIGHT_PATH', 'CURVE_RGB', 'CURVE_VEC'}:
            raise UnsupportedTerrain('Terrain colour depends on an expensive shading branch')

        key = (*context, node)
        if key in self.pending or len(self.nodes) >= 256:
            raise UnsupportedTerrain('Terrain colour graph is cyclic or too large')
        if key not in self.nodes:
            self.pending.add(key)
            clone = self.tree.nodes.new(node.bl_idname)
            self.nodes[key] = clone
            clone.label = node.label or node.name
            clone.location = (-260 * (len(context) + 1), -100 * len(self.nodes))
            # These change socket layouts, sampling, UVs or colour math. No
            # animation data or drivers are copied from the source node tree.
            for name in ('operation', 'data_type', 'blend_type', 'factor_mode', 'clamp_factor',
                         'clamp_result', 'clamp_type', 'use_clamp', 'use_alpha', 'vector_type', 'interpolation', 'projection',
                         'projection_blend', 'extension', 'attribute_type', 'attribute_name',
                         'uv_map', 'layer_name', 'from_instancer', 'mode', 'convert_from', 'convert_to',
                         'wave_type', 'wave_profile', 'bands_direction', 'rings_direction',
                         'noise_dimensions', 'normalize', 'voronoi_dimensions', 'distance',
                         'feature', 'gradient_type', 'invert', 'image', 'object'):
                if hasattr(node, name):
                    setattr(clone, name, getattr(node, name))
            if node.type == 'TEX_IMAGE':
                for name in ('frame_duration', 'frame_start', 'frame_offset', 'use_cyclic', 'use_auto_refresh', 'tile'):
                    setattr(clone.image_user, name, getattr(node.image_user, name))
            if node.type == 'VALTORGB':
                source, target = node.color_ramp, clone.color_ramp
                target.color_mode, target.hue_interpolation = source.color_mode, source.hue_interpolation
                target.interpolation = source.interpolation
                while len(target.elements) > 1:
                    target.elements.remove(target.elements[-1])
                for index, element in enumerate(source.elements):
                    dest = target.elements[0] if index == 0 else target.elements.new(element.position)
                    dest.position, dest.color = element.position, element.color
            for source in node.inputs:
                target = _socket(clone.inputs, source)
                if target is not None and source.enabled and not source.is_unavailable:
                    _assign(target, self.input(source, context))
            for source, target in zip(node.outputs, clone.outputs):
                if hasattr(source, 'default_value') and not source.is_unavailable:
                    target.default_value = source.default_value
            self.pending.remove(key)
        return _socket(self.nodes[key].outputs, socket)


def terrain_source(material):
    """Find terrain on the connected surface, including inside custom groups."""
    tree = material.node_tree
    if tree is None:
        return None
    output = next((n for n in tree.nodes if n.type == 'OUTPUT_MATERIAL' and n.is_active_output), None)
    if output is None:
        return None
    pending = [(link.from_node, ()) for link in output.inputs['Surface'].links]
    visited = set()
    while pending:
        node, context = pending.pop()
        key = (*context, node)
        if key in visited or len(context) > 16:
            continue
        visited.add(key)
        if node.type == 'GROUP' and node.node_tree:
            name = node.node_tree.name.lower()
            is_surface = (node.inputs.get('base_map_m_0.rgb') is not None or
                          any(n.type in {'BSDF_DIFFUSE', 'BSDF_PRINCIPLED'} for n in node.node_tree.nodes))
            if 'terrain' in name and 'reflector' not in name and is_surface:
                return node, context
            group_output = next((n for n in node.node_tree.nodes if n.type == 'GROUP_OUTPUT' and n.is_active_output), None)
            if group_output:
                pending.extend((link.from_node, (*context, node)) for socket in group_output.inputs
                               if socket.type == 'SHADER' for link in socket.links)
        pending.extend((link.from_node, context) for socket in node.inputs if socket.type == 'SHADER'
                       for link in socket.links)
    return None


def _math(tree, operation, left, right):
    node = tree.nodes.new('ShaderNodeMath')
    node.operation = operation
    _assign(node.inputs[0], left)
    _assign(node.inputs[1], right)
    return node.outputs[0]


def _halo_layers(graph, node, context):
    """Approximate H3/ODST/Reach morphs with normalised active RGBA weights.

    Base-map colour and its original UV chain are retained. Detail, dynamic
    height transitions, wetness, normals and specular textures are omitted.
    """
    tree = graph.tree
    separate = tree.nodes.new('ShaderNodeSeparateColor')
    _assign(separate.inputs['Color'], graph.input(node.inputs['blend_map.rgb'], context))
    channels = [*separate.outputs, graph.input(node.inputs['blend_map.a'], context)]
    layers = []
    for index in range(4):
        option = node.inputs.get(f'material_{index}')
        if option is not None and str(graph.input(option, context)).startswith('off'):
            continue
        # Older imported files use explicit per-layer enable switches.
        enabled = node.inputs.get(f'Enable material_{index}')
        enabled_value = graph.input(enabled, context) if enabled is not None else 1.
        if isinstance(enabled_value, (float, int)) and enabled_value <= 0:
            continue
        base = node.inputs.get(f'base_map_m_{index}.rgb')
        if base is not None:
            weight = _math(tree, 'MAXIMUM', channels[index], 0.)
            if hasattr(enabled_value, 'node'):
                weight = _math(tree, 'MULTIPLY', weight, enabled_value)
            layers.append((graph.input(base, context), weight))
    if not layers:
        return (.8, .8, .8, 1.)
    colour, total = layers[0]
    for next_colour, weight in layers[1:]:
        total = _math(tree, 'ADD', total, weight)
        factor = _math(tree, 'DIVIDE', weight, total)
        mix = tree.nodes.new('ShaderNodeMixRGB')
        mix.label = 'Terrain base colour blend'
        _assign(mix.inputs[0], factor)
        _assign(mix.inputs[1], colour)
        _assign(mix.inputs[2], next_colour)
        colour = mix.outputs[0]
    return colour


def connect_terrain(material, source, bsdf):
    """Build a compact base-colour branch; fail without editing the source."""
    node, context = source
    tree = material.node_tree
    original_nodes = set(tree.nodes)
    graph = ColourGraph(tree)
    try:
        if node.inputs.get('blend_map.rgb') and node.inputs.get('base_map_m_0.rgb'):
            colour = _halo_layers(graph, node, context)
        else:
            # H4 terrain resources expose a diffuse colour network. Inline just
            # that path, without their normals, culling or reflection shaders.
            diffuse = next((n for n in node.node_tree.nodes if n.type in {'BSDF_DIFFUSE', 'BSDF_PRINCIPLED'}), None)
            if diffuse is None:
                raise UnsupportedTerrain('No terrain base colour found')
            colour = graph.input(diffuse.inputs['Base Color' if diffuse.type == 'BSDF_PRINCIPLED' else 'Color'],
                                 (*context, node))
        _assign(bsdf.inputs['Base Color'], colour)
    except (AttributeError, KeyError, RuntimeError, TypeError, ValueError) as error:
        for added in set(tree.nodes) - original_nodes:
            tree.nodes.remove(added)
        return str(error)
    # Give the small, flattened graph readable left-to-right columns.
    nodes = [n for n in tree.nodes if n not in original_nodes]
    depths = {}
    def depth(node):
        if node not in depths:
            depths[node] = 1 + max((depth(link.to_node) for socket in node.outputs for link in socket.links
                                   if link.to_node not in original_nodes), default=0)
        return depths[node]
    rows = {}
    for added in nodes:
        column = depth(added)
        row = rows.get(column, 0)
        added.location = (-240 * column, -220 * row)
        rows[column] = row + 1
    return ''
