"""Read H4/H2AMP material parameters, including internal samples."""
from ...rendering.material_shader_library import parameter_key, source_shader
from .model import TextureSample, UnsupportedMaterial
from .common import Inputs, WHITE
from ..material_bitmap_mapping import _is_texture_tiling, _uv_transform


def _uv_source(port):
    """Follow reroutes and the compiler's float2 -> (u, v, 0) packing."""
    def upstream(socket):
        seen = set()
        while socket.is_linked:
            value = socket.links[0].from_socket
            if value.node.type != 'REROUTE':
                return value
            if value.node in seen:
                break
            seen.add(value.node)
            socket = value.node.inputs[0]

    value = upstream(port)
    if value is not None and value.node.type == 'COMBXYZ':
        x, y, z = value.node.inputs
        u, v = upstream(x), upstream(y)
        if (u is not None and v is not None and u.node == v.node and u.node.type == 'SEPXYZ'
                and u.name == 'X' and v.name == 'Y' and not z.is_linked and z.default_value == 0.):
            return upstream(u.node.inputs[0])
    return value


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
                    origin = _uv_source(vector)
                    if origin is not None and origin.node.type == 'UVMAP':
                        uv = origin.node.uv_map
                    elif origin is None or origin.node.type != 'TEX_COORD' or origin.name != 'UV':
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


def read(material, source, *, source_game='halo4', allow_static=False, texture_overrides=None):
    from . import halo4_source
    return halo4_source.read(source, source_game=source_game, allow_static=allow_static, texture_overrides=texture_overrides)
