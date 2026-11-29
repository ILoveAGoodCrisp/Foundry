"""Blender graph operations shared by game adapters."""
import bpy

from ...bitmap_usage import set_image_bitmap_type
from ..material_bitmap_mapping import DataTextureBaker, _uv_transform
from .model import Expression, TextureSample, UnsupportedMaterial


def put(tree, socket, value):
    if hasattr(value, 'is_output'):
        tree.links.new(value, socket)
    else:
        for link in list(socket.links):
            tree.links.remove(link)
        if socket.type == 'RGBA' and isinstance(value, (int, float)):
            value = (value, value, value, 1.)
        socket.default_value = value


def validate_static(source):
    """No conversion may silently freeze a driver, sequence or runtime input."""
    internal_animation = source.node_tree.animation_data if source.type == 'GROUP' else None
    if internal_animation and (internal_animation.action or internal_animation.drivers or internal_animation.nla_tracks):
        raise UnsupportedMaterial('Animated template internals require an explicit animation mapping')
    pending = [source]
    seen = set()
    while pending:
        node = pending.pop()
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
        pending.extend(link.from_node for port in node.inputs for link in port.links)


class GraphBuilder:
    def __init__(self, tree, data_directory, game='halo4'):
        self.tree = tree
        self.game = game
        self.baker = DataTextureBaker(tree, data_directory, game=game)
        self.images = []
        self.groups = []
        self.diagnostics = []
        self.strategy = 'native'

    def signal(self, value):
        if isinstance(value, TextureSample):
            from ...bitmap_color_space import set_bitmap_color_space
            source = value.node
            node = self.tree.nodes.new(source.bl_idname)
            image = source.image.get('foundry_bitmap_export_source') or source.image
            node.image = image.copy()
            self.images.append(node.image)
            if value.color_space:
                set_bitmap_color_space(node.image, value.color_space)
            node.interpolation = source.interpolation
            node.projection = source.projection
            if node.type == 'TEX_IMAGE':
                node.extension = source.extension
                mapping = self.mapping(value.uv_map, value.scale, value.translation, value.texture_tiling)
                self.tree.links.new(mapping.outputs[0], node.inputs[0])
            return node.outputs[value.channel]
        if not isinstance(value, Expression):
            return value
        if value.operation == 'CHANNEL':
            node = self.tree.nodes.new('ShaderNodeSeparateColor')
            put(self.tree, node.inputs[0], self.signal(value.arguments[0]))
            return node.outputs[value.arguments[1]]
        arguments = [self.signal(arg) for arg in value.arguments]
        if value.operation in {'MULTIPLY_COLOR', 'ADD_COLOR', 'SUBTRACT_COLOR', 'MIX_COLOR'}:
            node = self.tree.nodes.new('ShaderNodeMixRGB')
            node.blend_type = value.operation.removesuffix('_COLOR')
            node.inputs[0].default_value = 1.
            ports = node.inputs[1:]
            if value.operation == 'MIX_COLOR':
                put(self.tree, node.inputs[0], arguments.pop())
        elif value.operation == 'COMBINE':
            node = self.tree.nodes.new('ShaderNodeCombineColor')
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
        node.image = source.image.copy()
        self.images.append(node.image)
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

    def rollback(self):
        for group in self.groups:
            if group.users == 0:
                bpy.data.node_groups.remove(group)
        for image in self.images:
            if image.users == 0:
                bpy.data.images.remove(image)
        self.baker.rollback()
