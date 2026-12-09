"""Bake converted textures to TIFFs that the Halo shader exporter can read.

RGB inputs are decoded to scene-linear values for both colors and masks.
Packed masks stay linear; color outputs are written as sRGB. Alpha stays raw.
Resampling supports static affine 2D UV mappings only;
unsupported inputs raise instead of leaving a misleading exportable graph.
"""
from pathlib import Path
import re

import bpy
import numpy as np
from .bitmap_tiff import rgba_tiff_bytes
from .. import utils
from ..bitmap_color_space import (DATA, DATA_TIFF_DESCRIPTION, LINEAR_REC709, SRGB, SRGB_IDS,
                                 bitmap_color_space_id, linear_rec709_to_srgb, set_bitmap_color_space)
from ..bitmap_usage import resolve_bitmap_usage, set_image_bitmap_type


def _input(socket):
    return socket.links[0].from_socket if socket.is_linked else socket.default_value


def _linear(rgb):
    return np.where(rgb <= .04045, rgb / 12.92, ((rgb + .055) / 1.055) ** 2.4)


def _to_linear(rgb, image):
    space = bitmap_color_space_id(image)
    if space in {DATA, LINEAR_REC709}:
        return rgb
    if space in SRGB_IDS:
        return _linear(rgb)
    # Imported TIFFs can be assigned ACEScg or another configured working space.
    # Use Blender's OCIO configuration rather than treating those as sRGB/data.
    name = image.colorspace_settings.name
    try:
        import PyOpenColorIO as ocio
    except ImportError as exc:
        raise ValueError(f'Blender OCIO Python support is required to bake {name}') from exc
    config = ocio.Config.CreateFromFile(bpy.data.colorspace.ocio_config_path)
    linear_name = next((cs.getName() for cs in config.getColorSpaces()
                        if cs.getInteropID() == LINEAR_REC709), 'Linear Rec.709')
    result = np.ascontiguousarray(rgb, dtype=np.float32)
    config.getProcessor(name, linear_name).getDefaultCPUProcessor().applyRGB(result)
    return result


def _is_texture_tiling(node):
    return (node.type == 'GROUP' and node.node_tree is not None
            and re.sub(r'\.\d{3,}$', '', node.node_tree.name) == 'Texture Tiling'
            and all(node.inputs.get(name) is not None for name in
                    ('Vector', 'Translate X', 'Translate Y', 'Scale Multiplier', 'Scale X', 'Scale Y')))


def _vector_math_transform(node):
    """Reduce one UV input and constant operands to per-axis scale and offset."""
    operation = node.operation
    inputs = [port for port in node.inputs if port.enabled and port.is_linked]
    if len(inputs) != 1 or inputs[0].type != 'VECTOR':
        raise ValueError('Vector Math needs one UV input and constant operands')
    vector = inputs[0]
    scale = np.ones(2)
    offset = np.zeros(2)
    first, second, third = node.inputs[:3]
    other = second if vector == first else first
    constant = np.array(other.default_value[:2])
    if operation == 'ADD':
        offset = constant
    elif operation == 'SUBTRACT':
        if vector == first:
            offset = -constant
        else:
            scale *= -1
            offset = constant
    elif operation == 'MULTIPLY':
        scale = constant
    elif operation == 'DIVIDE' and vector == first and np.all(constant):
        scale = 1. / constant
    elif operation == 'SCALE':
        scale *= node.inputs['Scale'].default_value
    elif operation == 'MULTIPLY_ADD':
        if vector == third:
            offset = constant * np.array(second.default_value[:2])
        else:
            scale = constant
            offset = np.array(third.default_value[:2])
    else:
        raise ValueError(f'Vector Math {operation} cannot be represented by static UV scale and offset')
    return vector, np.array([[scale[0], 0, offset[0]], [0, scale[1], offset[1]], [0, 0, 1]])


def _uv_transform(node, *, include_tiling=False):
    """Return mesh-to-texture UVs, optionally retaining Halo tiling provenance.

    The matrix uses Blender coordinates. Texture Tiling's authored V offset
    must be recovered when constructing an exportable destination mapping.
    """
    uses_tiling = False
    visiting = set()

    def walk(socket):
        nonlocal uses_tiling
        if not socket.is_linked:
            if socket.node.type == 'TEX_IMAGE':
                return '', np.eye(3)
            raise ValueError('Unconnected mapping coordinates cannot be resampled')
        link = socket.links[0]
        source = link.from_node
        if source in visiting:
            raise ValueError('Cyclic texture coordinates cannot be resampled')
        visiting.add(source)
        if source.type == 'REROUTE':
            return walk(source.inputs[0])
        if source.type == 'TEX_COORD' and link.from_socket.name == 'UV':
            return '', np.eye(3)
        if source.type == 'UVMAP':
            return source.uv_map, np.eye(3)
        animation = source.id_data.animation_data
        if animation and (animation.action or animation.nla_tracks or any(
                driver.data_path.startswith(source.path_from_id() + '.') for driver in animation.drivers)):
            raise ValueError('Animated texture transforms cannot be resampled')
        if source.type == 'VECT_MATH':
            vector, transform = _vector_math_transform(source)
            uv, matrix = walk(vector)
            return uv, transform @ matrix
        tiling = _is_texture_tiling(source)
        if not tiling and (source.type != 'MAPPING' or source.vector_type != 'POINT'):
            raise ValueError(f'{source.name} cannot be represented by static UV scale and offset')
        if any(s.is_linked for s in source.inputs if s.name != 'Vector'):
            raise ValueError('Animated/procedural texture transforms cannot be resampled')
        if tiling:
            animation = source.node_tree.animation_data
            if animation and (animation.action or animation.drivers or animation.nla_tracks):
                raise ValueError('Animated Texture Tiling internals cannot be resampled')
            if link.from_socket.name != 'Vector':
                raise ValueError('Unsupported Texture Tiling output')
            uv, matrix = walk(source.inputs['Vector'])
            multiplier = source.inputs['Scale Multiplier'].default_value
            sx = source.inputs['Scale X'].default_value * multiplier
            sy = source.inputs['Scale Y'].default_value * multiplier
            tx = source.inputs['Translate X'].default_value
            # Halo's V origin is opposite Blender's. Keep actual Blender UVs
            # while resampling, then recover the authored values for export.
            ty = 1. - sy - source.inputs['Translate Y'].default_value
            uses_tiling = True
            return uv, np.array([[sx, 0, tx], [0, sy, ty], [0, 0, 1]]) @ matrix
        if any(abs(v) > 1e-7 for v in source.inputs['Rotation'].default_value):
            raise ValueError('Rotated texture mapping is not supported by shader export')
        uv, matrix = walk(source.inputs['Vector'])
        scale = source.inputs['Scale'].default_value
        offset = source.inputs['Location'].default_value
        transform = np.array([[scale[0], 0, offset[0]], [0, scale[1], offset[1]], [0, 0, 1]])
        return uv, transform @ matrix
    from ..tags.bitmap_sequence_preview import authored_vector
    uv, matrix = walk(authored_vector(node))
    return (uv, matrix, uses_tiling) if include_tiling else (uv, matrix)


def texture_sources(*signals):
    """Collect texture sockets in input order, including those in baked expressions."""
    sources, visited = {}, set()

    def collect(socket):
        if not hasattr(socket, 'is_output') or socket in visited:
            return
        visited.add(socket)
        if socket.node.type == 'TEX_IMAGE':
            sources.setdefault(socket.node, socket)
            return
        for port in socket.node.inputs:
            if port.is_linked:
                collect(port.links[0].from_socket)

    for signal in signals:
        collect(signal)
    return sources


def texture_is_uniform(node):
    # A constant texture can be baked on any UV set unless its edges are clipped.
    if node.extension == 'CLIP' or node.image is None or len(node.image.pixels) < 4:
        return False
    pixels = np.empty(len(node.image.pixels), dtype=np.float32)
    node.image.pixels.foreach_get(pixels)
    pixels = pixels.reshape(-1, 4)
    return bool(np.all(pixels == pixels[0]))


class DataTextureBaker:
    # Bound combined color bakes, not lossless single-image channel extraction.
    max_resampled_size = 4096

    def __init__(self, tree, data_directory, *, game=None):
        self.tree = tree
        self.game = game
        self.directory = Path(data_directory) if data_directory else None
        self.cache = {}
        self.notes = set()
        self.created_files = []
        self.created_images = []

    def rollback(self):
        """Remove only this bake's new assets after its nodes have been removed."""
        for image in self.created_images:
            if image.users == 0:
                bpy.data.images.remove(image)
        for path in self.created_files:
            if self.directory and path.resolve().is_relative_to(self.directory.resolve()):
                path.unlink(missing_ok=True)
        self.created_images.clear()
        self.created_files.clear()
        self.cache.clear()

    def evaluate(self, value, alpha=None, *, color=False, resample=False, reference=None, uv_scale=None):
        sources = list(texture_sources(value, alpha))
        anchor = reference.node if hasattr(reference, 'is_output') and reference.node.type == 'TEX_IMAGE' else None
        if anchor is None:
            anchor = sources[0] if sources else None

        def sampling(node):
            socket = node.inputs['Vector']
            vector = socket.links[0].from_socket.as_pointer() if socket.is_linked else None
            return tuple(node.image.size), vector, node.interpolation, node.extension, node.projection

        for node in sources:
            if node.image is None or node.image.source not in {'FILE', 'GENERATED'}:
                raise ValueError('Animated, tiled or missing texture cannot be baked')
            if min(node.image.size) <= 0:
                raise ValueError('Texture has no pixels')
        uniform = {}
        def is_uniform(node):
            if node not in uniform:
                uniform[node] = texture_is_uniform(node)
            return uniform[node]

        # Constant maps still go through block compression in the editing kits.
        size = tuple(anchor.image.size) if anchor and (uv_scale is None or sources) else (4, 4)
        transforms = {}
        if sources and (uv_scale is not None or any(sampling(node) != sampling(anchor) for node in sources)):
            if not resample:
                raise ValueError('Packed channels use different dimensions or UV sampling')
            if reference is None and uv_scale is None and is_uniform(anchor):
                anchor = next((node for node in sources if not is_uniform(node)), anchor)
                size = tuple(anchor.image.size)
            uv, anchor_matrix = _uv_transform(anchor)
            if uv_scale is not None:
                anchor_matrix = np.diag((*uv_scale, 1.))
            inverse = np.linalg.inv(anchor_matrix)
            desired = np.array(size if uv_scale is None else (4, 4), dtype=float)
            for node in sources:
                source_uv, matrix = _uv_transform(node)
                if node.projection != 'FLAT':
                    raise ValueError('Different UV sets or non-flat projection need a mesh bake')
                if source_uv != uv:
                    if not is_uniform(node):
                        raise ValueError('Different UV sets or non-flat projection need a mesh bake')
                    transforms[node] = np.eye(3)
                    continue
                relative = matrix @ inverse
                transforms[node] = relative
                desired = np.maximum(desired, np.abs(relative[:2, :2]).T @ np.array(node.image.size))
            desired = np.ceil(desired).astype(int)
            size = tuple(np.maximum(1, np.minimum(desired, self.max_resampled_size)))
            if uv_scale is not None and self.game == 'halo1':
                # Tool rejects non-power-of-two texture plates.
                size = tuple(1 << (int(dimension) - 1).bit_length() for dimension in size)
                transforms = {node: matrix for node, matrix in transforms.items()
                              if tuple(node.image.size) != size or not np.allclose(matrix, np.eye(3))}
            if np.any(desired > self.max_resampled_size):
                self.notes.add(f'Combined texture bake limited to {size[0]} x {size[1]} pixels')

        # Read each source once, then evaluate the entire expression in strips.
        # Only source pixels and final channels survive between strips.
        images = {}
        decoded = set()
        width, height = size

        def image_pixels(node, *, convert_rgb):
            image = node.image
            if image not in images:
                pixels = np.empty(len(image.pixels), dtype=np.float32)
                image.pixels.foreach_get(pixels)
                images[image] = pixels.reshape(-1, 4)
            pixels = images[image]
            if convert_rgb and image not in decoded:
                for offset in range(0, len(pixels), 131072):
                    rgb = pixels[offset:offset + 131072, :3]
                    rgb[:] = _to_linear(rgb, image)
                decoded.add(image)
            if node not in transforms:
                return pixels[start * width:end * width]
            matrix = transforms[node]
            sw, sh = image.size
            data = pixels.reshape(sh, sw, 4)

            def fetch(ix, iy):
                if node.extension == 'REPEAT':
                    return data[iy % sh, ix % sw]
                if node.extension == 'MIRROR':
                    ix, iy = ix % (2 * sw), iy % (2 * sh)
                    return data[np.minimum(iy, 2 * sh - 1 - iy), np.minimum(ix, 2 * sw - 1 - ix)]
                result = data[np.clip(iy, 0, sh - 1), np.clip(ix, 0, sw - 1)]
                if node.extension == 'CLIP':
                    result = result * ((ix >= 0) & (ix < sw) & (iy >= 0) & (iy < sh))[:, None]
                return result

            if node.interpolation not in {'Closest', 'Linear'}:
                raise ValueError('Resampling supports Linear and Closest interpolation only')
            u = (np.arange(width) + .5) / width
            v = ((np.arange(start, end) + .5) / height)[:, None]
            x = (matrix[0, 0] * u + matrix[0, 1] * v + matrix[0, 2]).ravel() * sw - .5
            y = (matrix[1, 0] * u + matrix[1, 1] * v + matrix[1, 2]).ravel() * sh - .5
            if node.interpolation == 'Closest':
                return fetch(np.floor(x + .5).astype(int), np.floor(y + .5).astype(int))
            ix, iy = np.floor(x).astype(int), np.floor(y).astype(int)
            fx, fy = (x - ix)[:, None], (y - iy)[:, None]
            return ((fetch(ix, iy) * (1 - fx) + fetch(ix + 1, iy) * fx) * (1 - fy)
                    + (fetch(ix, iy + 1) * (1 - fx) + fetch(ix + 1, iy + 1) * fx) * fy)

        def evaluate(value):
            if not hasattr(value, 'is_output'):
                a = np.asarray(value, dtype=np.float32).reshape(1, -1)
                return a[:, :3] if a.shape[1] == 4 else a
            if value in memo:
                return memo[value]
            node = value.node
            if node.type == 'TEX_IMAGE':
                pixels = image_pixels(node, convert_rgb=value.name != 'Alpha')
                result = pixels[:, 3:4] if value.name == 'Alpha' else pixels[:, :3]
            elif node.type == 'REROUTE':
                result = evaluate(_input(node.inputs[0]))
            elif node.type in {'RGB', 'VALUE'}:
                result = evaluate(value.default_value)
            elif node.type == 'SEPARATE_COLOR' and node.mode == 'RGB':
                rgb = evaluate(_input(node.inputs[0]))
                channel = list(node.outputs).index(value)
                result = rgb[:, channel:channel + 1] if rgb.shape[1] > 1 else rgb
            elif node.type == 'COMBINE_COLOR' and node.mode == 'RGB':
                channels = [evaluate(_input(s)) for s in node.inputs[:3]]
                if any(c.shape[1] != 1 for c in channels):
                    raise ValueError('RGB-to-value conversion requires an explicit channel')
                result = np.concatenate(np.broadcast_arrays(*channels), axis=1)
            elif node.type == 'MATH':
                a, b = (evaluate(_input(s)) for s in node.inputs[:2])
                operations = {'MULTIPLY': np.multiply, 'SUBTRACT': np.subtract, 'ADD': np.add,
                              'MAXIMUM': np.maximum, 'MINIMUM': np.minimum,
                              'DIVIDE': lambda a, b: np.divide(a, b, out=np.zeros_like(a + b), where=b != 0),
                              'POWER': lambda a, b: np.power(np.maximum(a, 0), b),
                              'SQRT': lambda a, b: np.sqrt(np.maximum(a, 0))}
                if node.operation not in operations or a.shape[1] != 1 or b.shape[1] != 1:
                    raise ValueError('Unsupported mask arithmetic')
                result = operations[node.operation](a, b)
                if node.use_clamp:
                    result = np.clip(result, 0, 1)
            elif node.type == 'MIX_RGB':
                factor, a, b = (evaluate(_input(s)) for s in node.inputs)
                factor = np.clip(factor, 0, 1)
                operations = {'MIX': lambda a, b: b, 'MULTIPLY': np.multiply,
                              'ADD': np.add, 'SUBTRACT': np.subtract}
                if node.blend_type not in operations or node.use_alpha:
                    raise ValueError('Unsupported color blend')
                result = a * (1 - factor) + operations[node.blend_type](a, b) * factor
                if node.use_clamp:
                    result = np.clip(result, 0, 1)
            else:
                raise ValueError(f'{node.type} needs a mesh/shader bake')
            memo[value] = result
            return result

        rows = max(1, 131072 // width)
        for start in range(0, height, rows):
            end = min(start + rows, height)
            memo = {}
            rgb = evaluate(value)
            opacity = evaluate(alpha) if alpha is not None else (rgb if rgb.shape[1] == 1 else np.ones((1, 1)))
            if opacity.shape[1] != 1:
                raise ValueError('Packed alpha must be a scalar channel')
            if start == 0:
                if end == height:
                    return rgb, opacity, size, anchor
                colors = np.empty((width * height, rgb.shape[1]), dtype=np.float32)
                alphas = np.empty((width * height, 1), dtype=np.float32)
            colors[start * width:end * width] = rgb
            alphas[start * width:end * width] = opacity
        return colors, alphas, size, anchor

    def bake(self, value, name, alpha=None, *, color=False, resample=False, reference=None, usage='Material Map', uv_scale=None):
        if self.directory is None:
            raise ValueError('Current project has no data directory')
        rgb, opacity, size, anchor = self.evaluate(value, alpha, color=color, resample=resample, reference=reference, uv_scale=uv_scale)
        pixels = np.empty((size[0] * size[1], 4), dtype=np.float32)
        if np.any(rgb > 1) or np.any(rgb < 0):
            self.notes.add(f'{name}: out-of-range texture colors were clamped to the TIFF range')
        pixels[:, :3] = linear_rec709_to_srgb(np.clip(rgb, 0, 1)) if color else rgb
        pixels[:, 3:4] = opacity
        np.clip(pixels, 0, 1, out=pixels)
        if self.game in {'halo1', 'halo2'} and size == (1, 1):
            # Both classic compilers silently discard single-pixel colour plates.
            size = (4, 4)
            pixels = np.repeat(pixels, 16, axis=0)
        name = re.sub(r'[^a-z0-9_]+', '_', name.lower()).strip('_')
        # Preserve the source tagset layout, including across intermediate bakes.
        # A packed bitmap can produce several outputs, so keep their names distinct.
        source_path = ''
        if anchor:
            source_path = anchor.image.get('foundry_source_bitmap_path', '')
            if not source_path and hasattr(anchor.image, 'nwo'):
                source_path = anchor.image.nwo.filepath
        relative = Path(source_path.replace('\\', '/')) if source_path else None
        if relative is not None and (relative.is_absolute() or relative.drive or '..' in relative.parts):
            raise ValueError('Source bitmap path must be relative to its tagset')
        if relative is not None:
            path = self.directory / relative.parent / f'{relative.stem}_{name}.tif'
        else:
            # Generated inputs have no original tagset directory to preserve.
            path = self.directory / f'{name}.tif'
        rgba = np.rint(pixels.reshape(size[1], size[0], 4) * 255).astype(np.uint8)
        description = b'' if color else DATA_TIFF_DESCRIPTION
        encoded = rgba_tiff_bytes(*size, rgba[::-1].tobytes(), description=description)
        # Reuse identical outputs on repeat imports. Only a real on-disk
        # conflict earns a suffix; never overwrite a different authored bitmap.
        base_path = path
        suffix = 2
        while path.exists() and path.read_bytes() != encoded:
            path = base_path.with_stem(f'{base_path.stem}_{suffix}')
            suffix += 1
        key = str(path), anchor.as_pointer() if anchor else None, uv_scale
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_bytes(encoded)
            self.created_files.append(path)
        image = bpy.data.images.load(str(path), check_existing=False)
        self.created_images.append(image)
        set_bitmap_color_space(image, SRGB if color else DATA)
        image.alpha_mode = 'CHANNEL_PACKED'
        if hasattr(image, 'nwo'):
            image.nwo.filepath = str(path.relative_to(self.directory))
            image.nwo.source_name = path.name
            target_usage = resolve_bitmap_usage(name, usage, self.game or utils.get_game(use_external=False))
            set_image_bitmap_type(image, target_usage)
        image['foundry_channel_conversion'] = True
        if relative is not None:
            image['foundry_source_bitmap_path'] = str(relative)
        node = self.tree.nodes.new('ShaderNodeTexImage')
        node.image = image
        if anchor:
            node.interpolation = anchor.interpolation
            node.extension = anchor.extension
            node.projection = anchor.projection
            node.projection_blend = anchor.projection_blend
            if uv_scale is None and anchor.inputs['Vector'].is_linked:
                self.tree.links.new(anchor.inputs['Vector'].links[0].from_socket, node.inputs['Vector'])
        if uv_scale is not None:
            coordinates = self.tree.nodes.new('ShaderNodeUVMap')
            if anchor:
                coordinates.uv_map = _uv_transform(anchor)[0]
            mapping = self.tree.nodes.new('ShaderNodeMapping')
            mapping.inputs['Scale'].default_value = (*uv_scale, 1.)
            self.tree.links.new(coordinates.outputs[0], mapping.inputs['Vector'])
            self.tree.links.new(mapping.outputs[0], node.inputs['Vector'])
            node.extension = 'REPEAT'
        self.cache[key] = node
        return node
