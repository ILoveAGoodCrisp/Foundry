"""Blender graph operations shared by game adapters."""
import bpy

from ...bitmap_usage import set_image_bitmap_type
from ..material_bitmap_mapping import DataTextureBaker, _uv_transform
from .model import Diagnostic, Expression, TextureSample, UnsupportedMaterial


def put(tree, socket, value):
    if hasattr(value, 'is_output'):
        tree.links.new(value, socket)
    else:
        for link in list(socket.links):
            tree.links.remove(link)
        if socket.type == 'RGBA' and isinstance(value, (int, float)):
            value = (value, value, value, 1.)
        socket.default_value = value


def validate_static(source, *, texture_overrides=None, omitted_inputs=()):
    """No conversion may silently freeze a driver, sequence or runtime input."""
    internal_animation = source.node_tree.animation_data if source.type == 'GROUP' else None
    if internal_animation and (internal_animation.action or internal_animation.drivers or internal_animation.nla_tracks):
        raise UnsupportedMaterial('Animated template internals require an explicit animation mapping')
    plasma = None
    if source.inputs.get('Plasma Self-Illumination Activation Level') is not None:
        from .halo1 import plasma_nodes
        plasma = plasma_nodes(source)
    pending = [source]
    seen = set()
    while pending:
        node = pending.pop()
        if texture_overrides:
            node = texture_overrides.get(node, node)
        if node in seen:
            continue
        seen.add(node)
        animation = node.id_data.animation_data
        if animation:
            if animation.action or animation.nla_tracks:
                raise UnsupportedMaterial('Animated materials require an animation mapping; no frame was baked')
            prefix = node.path_from_id()
            if any(driver.data_path.startswith(prefix) for driver in animation.drivers):
                raise UnsupportedMaterial(f'{node.name}: driven inputs require an animation mapping')
        if node.type in {'TEX_IMAGE', 'TEX_ENVIRONMENT'}:
            if node.image is None or node.image.source not in {'FILE', 'GENERATED'}:
                raise UnsupportedMaterial(f'{node.name}: missing, animated or tiled textures are unsupported')
            if node.type == 'TEX_IMAGE':
                if node.projection != 'FLAT':
                    raise UnsupportedMaterial(f'{node.name}: non-flat projection requires a mesh bake')
                _uv_transform(node)  # Export cannot encode rotation/procedural UVs.
            # Cubemap coordinates are view-dependent by definition; the H4
            # writer replaces the H2 reflector with an H4 sampling branch.
            continue
        if node is not source and node.type == 'GROUP':
            if plasma and node in plasma:
                # The CE reader evaluates this pair explicitly, including
                # the map alpha input. Continue validating its dependencies.
                pending.extend(link.from_node for port in node.inputs for link in port.links)
                continue
            original = node.inputs.get(node.get('foundry_material_texture_input', ''))
            if original is not None:
                pending.extend(link.from_node for link in original.links)
                continue
            if not (node.node_tree and node.node_tree.get('foundry_detail_mip_fade')):
                raise UnsupportedMaterial(f'{node.name}: custom or runtime input groups need an explicit mapping')
            for name in ('Original Color', 'Original Alpha'):
                original = node.inputs.get(name)
                if original is not None:
                    pending.extend(link.from_node for link in original.links)
            continue
        pending.extend(link.from_node for port in node.inputs if node != source or port.name not in omitted_inputs
                       for link in port.links)


def _sequence_frame(node, driver):
    """Read the tag importer's linear bitmap-index driver at default object inputs.

    Only the arithmetic emitted for linear mappings is recognized. Never run a
    driver string from a blend file. Time, custom curves and other drivers stay
    subject to ordinary animation validation.
    """
    import ast
    import math
    import re

    count = node.image_user.frame_duration
    pattern = rf'floor\((.+)\)\+1-min\(max\(floor\(frame\),0\),{count}\)'
    match = re.fullmatch(pattern, driver.expression.replace(' ', ''))
    if driver.type != 'SCRIPTED' or not match or node.image_user.frame_start != 1:
        return
    values = {}
    for variable in driver.variables:
        target = variable.targets[0]
        if variable.type != 'SINGLE_PROP' or not re.fullmatch(r'v\d+', variable.name):
            return
        prop = re.fullmatch(r'\["(\w+)"\]', target.data_path)
        if not prop:
            return
        value = target.id.get(prop[1], 0.) if target.id is not None else 0.
        if not isinstance(value, (int, float)):
            return
        values[variable.name] = float(value)

    def number(n):
        match n:
            case ast.Constant(value=v) if isinstance(v, (float, int)):
                return float(v)
            case ast.Name(id=key) if key in values:
                return values[key]
            case ast.UnaryOp(op=ast.USub(), operand=a):
                return -number(a)
            case ast.BinOp(left=a, op=ast.Add(), right=b):
                return number(a) + number(b)
            case ast.BinOp(left=a, op=ast.Sub(), right=b):
                return number(a) - number(b)
            case ast.BinOp(left=a, op=ast.Mult(), right=b):
                return number(a) * number(b)
            case ast.Call(func=ast.Name(id=key), args=[a, b], keywords=[]) if key in {'min', 'max'}:
                return (min if key == 'min' else max)(number(a), number(b))
        raise ValueError

    try:
        return math.floor(number(ast.parse(match[1], mode='eval').body))
    except (ArithmeticError, SyntaxError, ValueError):
        return None


def prepare_sequences(builder, code):
    """Resolve imported H2 and H3 sequence drivers without editing the source nodes."""
    from ..shader_nodes import connected_nodes
    animation = builder.tree.animation_data
    if animation:
        for node in connected_nodes(builder.tree):
            if node.type not in {'TEX_IMAGE', 'TEX_ENVIRONMENT'} or not node.image:
                continue
            image = node.image
            if (image.source != 'SEQUENCE' or not image.get('foundry_source_bitmap_path')
                    or image.is_dirty or image.packed_file):
                continue
            curves = [c for c in animation.drivers if c.data_path.startswith(node.path_from_id())]
            if len(curves) != 1 or curves[0].data_path != node.image_user.path_from_id('frame_offset'):
                continue
            index = _sequence_frame(node, curves[0].driver)
            if index is not None and builder.static_frame(node, index):
                builder.diagnostics.append(Diagnostic(code,
                    f'{node.name} uses bitmap index {index}. Runtime bitmap switching is omitted'))


class GraphBuilder:
    def __init__(self, tree, data_directory, game='halo4'):
        self.tree = tree
        self.game = game
        self.baker = DataTextureBaker(tree, data_directory, game=game)
        self.images = []
        self.sample_images = {}
        self.texture_overrides = {}
        self.groups = []
        self.diagnostics = []
        self.strategy = 'native'

    def _copy_image(self, image, color_space=None):
        # ID.copy() can reload the backing file or the generated fill color.
        # Preserve edits before the destination samples or bakes this image.
        result = image.copy()
        self.images.append(result)
        if color_space:
            from ...bitmap_color_space import set_bitmap_color_space
            set_bitmap_color_space(result, color_space)
        if image.source == 'GENERATED' or image.is_dirty:
            import numpy as np
            pixels = np.empty(len(image.pixels), dtype=np.float32)
            image.pixels.foreach_get(pixels)
            if tuple(result.size) != tuple(image.size):
                result.scale(*image.size)
            result.pixels.foreach_set(pixels)
        return result

    def static_frame(self, node, index):
        """Sample one extracted bitmap frame without editing its sequence or driver."""
        from ...tags.bitmap_sequence_preview import _sequence_paths
        paths = _sequence_paths(node.image, node.image_user.frame_duration)
        if not paths or not 0 <= index < len(paths) or not paths[index].is_file():
            return False
        sample = self.tree.nodes.new(node.bl_idname)
        sample.image = self._copy_image(node.image)
        sample.image.source = 'FILE'
        sample.image.filepath = str(paths[index])
        if index and 'foundry_cubemap_source' in sample.image:
            # Resolve the raw cube from the selected equirectangular filename.
            del sample.image['foundry_cubemap_source']
        sample.interpolation = node.interpolation
        sample.projection = node.projection
        if node.type == 'TEX_IMAGE':
            sample.extension = node.extension
            if 'foundry_address_modes' in node:
                sample['foundry_address_modes'] = list(node['foundry_address_modes'])
            if node.inputs['Vector'].is_linked:
                self.tree.links.new(node.inputs['Vector'].links[0].from_socket, sample.inputs['Vector'])
        self.texture_overrides[node] = sample
        return True

    def signal(self, value):
        # Terrain weights and normal components share whole subexpressions.
        # Build each once per graph so the baker can reuse its pixel strips.
        # A fresh cache per signal also respects later sampler overrides.
        return self._signal(value, {})

    def _signal(self, value, memo):
        if not isinstance(value, Expression):
            return self._input_signal(value)
        key = id(value)
        if key not in memo:
            memo[key] = self._expression(value, memo)
        return memo[key]

    def _input_signal(self, value):
        if isinstance(value, TextureSample):
            source = value.node
            node = self.tree.nodes.new(source.bl_idname)
            image = source.image.get('foundry_bitmap_export_source') or source.image
            # A packed control map can feed several channels in several
            # bakes. Share the read-only pixel copy, keeping data and colour
            # interpretations separate.
            key = (image, value.color_space)
            if key not in self.sample_images:
                self.sample_images[key] = self._copy_image(image, value.color_space)
            node.image = self.sample_images[key]
            node.interpolation = source.interpolation
            node.projection = source.projection
            if node.type == 'TEX_IMAGE':
                node.extension = source.extension
                mapping = self.mapping(value.uv_map, value.scale, value.translation, value.texture_tiling)
                self.tree.links.new(mapping.outputs[0], node.inputs[0])
            return node.outputs[value.channel]
        if self.texture_overrides and hasattr(value, 'is_output') and value.node in self.texture_overrides:
            return self.texture_overrides[value.node].outputs[value.name]
        return value

    def _expression(self, value, memo):
        if value.operation == 'CHANNEL':
            node = self.tree.nodes.new('ShaderNodeSeparateColor')
            put(self.tree, node.inputs[0], self._signal(value.arguments[0], memo))
            return node.outputs[value.arguments[1]]
        arguments = [self._signal(arg, memo) for arg in value.arguments]
        if value.operation in {'MULTIPLY_COLOR', 'ADD_COLOR', 'SUBTRACT_COLOR', 'MIX_COLOR'}:
            node = self.tree.nodes.new('ShaderNodeMixRGB')
            node.blend_type = value.operation.removesuffix('_COLOR')
            node.inputs[0].default_value = 1.
            ports = node.inputs[1:]
            if value.operation == 'MIX_COLOR':
                put(self.tree, node.inputs[0], arguments.pop())
        elif value.operation == 'CLAMP_COLOR':
            node = self.tree.nodes.new('ShaderNodeMixRGB')
            node.inputs[0].default_value = 0.
            node.use_clamp = True
            ports = [node.inputs[1]]
        elif value.operation == 'COMBINE':
            node = self.tree.nodes.new('ShaderNodeCombineColor')
            ports = node.inputs
        elif value.operation == 'GAMMA':
            node = self.tree.nodes.new('ShaderNodeGamma')
            ports = node.inputs
        else:
            node = self.tree.nodes.new('ShaderNodeMath')
            node.operation = value.operation
            ports = node.inputs
        for port, argument in zip(ports, arguments):
            put(self.tree, port, argument)
        return node.outputs[0]

    def bitmap(self, value, name, alpha=None, *, color=False, usage='Material Map'):
        value = self.signal(value)
        alpha = self.signal(alpha) if alpha is not None else None
        node = self.baker.bake(value, name, alpha, color=color, resample=True, usage=usage)
        # A chain of static mappings must export as one transform, not just the
        # nearest Mapping node found by the tag writer.
        uv, matrix, tiling = _uv_transform(node, include_tiling=True)
        mapping = self.mapping(uv, (matrix[0, 0], matrix[1, 1], 1.),
                               (matrix[0, 2], matrix[1, 2], 0.), tiling)
        self.tree.links.new(mapping.outputs[0], node.inputs['Vector'])
        if self.game in {'halo3', 'halo3odst', 'reach'} and 'foundry_address_modes' in node:
            from ...tags.shader_address import setup_address
            setup_address(self.tree, node, tuple(node['foundry_address_modes']))
        return node

    def mapping(self, uv, scale, location, tiling=False):
        if tiling:
            from ... import utils
            mapping = self.tree.nodes.new('ShaderNodeGroup')
            mapping.node_tree = utils.add_node_from_resources('shared_nodes', 'Texture Tiling')
            if mapping.node_tree is None:
                raise UnsupportedMaterial('Missing Texture Tiling shader resource')
            mapping.inputs['Scale Multiplier'].default_value = 1.
            mapping.inputs['Scale X'].default_value = scale[0]
            mapping.inputs['Scale Y'].default_value = scale[1]
            mapping.inputs['Translate X'].default_value = location[0]
            mapping.inputs['Translate Y'].default_value = 1. - scale[1] - location[1]
        else:
            mapping = self.tree.nodes.new('ShaderNodeMapping')
            mapping.inputs['Scale'].default_value = scale
            mapping.inputs['Location'].default_value = location
        coord = self.tree.nodes.new('ShaderNodeUVMap')
        coord.uv_map = uv
        self.tree.links.new(coord.outputs[0], mapping.inputs['Vector'])
        return mapping

    def cubemap(self, value):
        value = self.signal(value)
        if not hasattr(value, 'is_output') or value.node.type != 'TEX_ENVIRONMENT':
            # An unconnected black reflection input is a legitimate template
            # default. A procedural environment cannot be exported as a cube.
            if isinstance(value, (tuple, list)) and not any(value[:3]):
                return None
            raise UnsupportedMaterial('Reflection requires a cubemap image or a black constant')
        source = value.node
        node = self.tree.nodes.new('ShaderNodeTexEnvironment')
        node.image = self._copy_image(source.image)
        node.image.name = source.image.name + ' (converted reflection)'
        if hasattr(node.image, 'nwo'):
            node.image.nwo.filepath = ''
            usage = 'default' if self.game in {'halo1', 'halo2'} else 'Cube Map (Reflection Map)'
            set_image_bitmap_type(node.image, usage)
            if self.game in {'halo1', 'halo2'}:
                node.image.nwo.bitmap_shape = 'cube'
        node.projection = source.projection
        node.interpolation = source.interpolation
        coord = self.tree.nodes.new('ShaderNodeTexCoord')
        self.tree.links.new(coord.outputs['Reflection'], node.inputs['Vector'])
        return node

    def discard_unused_images(self):
        for image in self.images:
            if image.users == 0:
                bpy.data.images.remove(image)

    def rollback(self):
        for group in self.groups:
            if group.users == 0:
                bpy.data.node_groups.remove(group)
        self.discard_unused_images()
        self.baker.rollback()
