"""Static, padded atlases for Halo 3's small emissive bitmap sequences."""
from hashlib import sha256
from math import isqrt
from pathlib import Path

import bpy
import numpy as np


ATLAS = 'foundry_bitmap_sequence_atlas'
ATLAS_LAYOUT = 'foundry_bitmap_sequence_layout'
ATLAS_UV = 'foundry_bitmap_sequence_uv'
EXPORT_SOURCE = 'foundry_bitmap_export_source'
FRAME = 'Frame Index'
PADDING_MODES = {'EXTEND': 'edge', 'REPEAT': 'wrap', 'MIRROR': 'symmetric'}


def authored_vector(texture):
    vector = texture.inputs['Vector']
    if vector.is_linked:
        node = vector.links[0].from_node
        if node.type == 'GROUP' and node.node_tree and node.node_tree.get(ATLAS_UV):
            return node.inputs['Vector']
    return vector


def sequence_driver_curves(tree):
    if tree.animation_data is None:
        return []
    atlas_paths = {node.inputs[FRAME].path_from_id('default_value')
                   for node in tree.nodes if node.type == 'GROUP' and node.node_tree
                   and node.node_tree.get(ATLAS_UV)}
    return [curve for curve in tree.animation_data.drivers
            if curve.data_path.endswith('.image_user.frame_offset')
            or curve.data_path.startswith('["_foundry_driver_')
            or curve.data_path in atlas_paths]


def _sequence_paths(image, count):
    path = Path(bpy.path.abspath(image.filepath, library=image.library))
    prefix, separator, number = path.stem.rpartition('_')
    if not separator or not number.isascii() or not number.isdecimal() or int(number) != 1:
        return []
    return [path.with_name(f'{prefix}_{index:0{len(number)}d}{path.suffix}')
            for index in range(1, count + 1)]


def _atlas_layout(width, height, count):
    # Use aligned cells with gutters so filtering near UV boundaries reads
    # the same edge texels as the original sampler, without neighboring frames.
    cell_w = 1 << (width + 7).bit_length()
    cell_h = 1 << (height + 7).bit_length()
    columns = isqrt(count - 1) + 1
    rows = (count + columns - 1) // columns
    left, bottom = (cell_w - width) // 2, (cell_h - height) // 2
    return width, height, cell_w, cell_h, columns, rows, left, bottom


def _atlas(image, count, extension):
    if image.is_dirty or image.packed_file or not 2 <= count <= 128:
        return None
    paths = _sequence_paths(image, count)
    if not paths:
        return None
    color_space = image.colorspace_settings.name
    try:
        stamps = [(str(path), stat.st_size, stat.st_mtime_ns)
                  for path in paths for stat in [path.stat()]]
        key = (stamps, extension, color_space, image.alpha_mode,
               image.get('foundry_source_bitmap_path'), image.nwo.filepath)
        name = 'Foundry Bitmap Frames ' + sha256(repr(key).encode()).hexdigest()[:20]
        atlas = bpy.data.images.get(name)
        if atlas is not None and atlas.get(ATLAS):
            return atlas, tuple(atlas[ATLAS_LAYOUT])

        for index, path in enumerate(paths):
            still = bpy.data.images.load(str(path), check_existing=False)
            try:
                still.colorspace_settings.name = color_space
                still.alpha_mode = image.alpha_mode
                if still.channels != 4 or still.is_float:
                    return None
                if index == 0:
                    # A newly loaded Blender sequence has no image size
                    # until an ImageUser evaluates its first frame.
                    width, height = still.size
                    if not width or not height:
                        return None
                    layout = _atlas_layout(width, height, count)
                    _, _, cell_w, cell_h, columns, rows, left, bottom = layout
                    atlas_w, atlas_h = cell_w * columns, cell_h * rows
                    if max(atlas_w, atlas_h) > 4096 or atlas_w * atlas_h > 4_194_304:
                        return None
                    pixels = np.zeros((atlas_h, atlas_w, 4), dtype=np.float32)
                    frame = np.empty((height, width, 4), dtype=np.float32)
                    padding = ((bottom, cell_h - height - bottom),
                               (left, cell_w - width - left), (0, 0))
                elif tuple(still.size) != (width, height):
                    return None
                still.pixels.foreach_get(frame.ravel())
                x, y = (index % columns) * cell_w, (index // columns) * cell_h
                pixels[y:y + cell_h, x:x + cell_w] = np.pad(frame, padding, mode=PADDING_MODES[extension])
            finally:
                bpy.data.images.remove(still)
    except (OSError, RuntimeError, ValueError):
        # Keep the original sequence when a source frame cannot be read.
        return None

    atlas = bpy.data.images.new(name, width=atlas_w, height=atlas_h, alpha=True)
    try:
        atlas.colorspace_settings.name = color_space
        atlas.alpha_mode = image.alpha_mode
        atlas.pixels.foreach_set(pixels.ravel())
        atlas.pack()
        atlas.nwo.export = False
        atlas[EXPORT_SOURCE] = image
        atlas[ATLAS] = count
        atlas[ATLAS_LAYOUT] = layout
    except (RuntimeError, ValueError):
        bpy.data.images.remove(atlas)
        return None
    return atlas, layout


def _uv_group(layout, extension):
    width, height, cell_w, cell_h, columns, rows, left, bottom = layout
    name = 'Foundry Bitmap Frame UVs ' + sha256(repr((layout, extension)).encode()).hexdigest()[:16]
    group = bpy.data.node_groups.get(name)
    if group is not None and group.get(ATLAS_UV):
        return group
    group = bpy.data.node_groups.new(name, 'ShaderNodeTree')
    group[ATLAS_UV] = True
    group.interface.new_socket('Vector', in_out='INPUT', socket_type='NodeSocketVector')
    group.interface.new_socket(FRAME, in_out='INPUT', socket_type='NodeSocketFloat')
    group.interface.new_socket('Vector', in_out='OUTPUT', socket_type='NodeSocketVector')
    source = group.nodes.new('NodeGroupInput')
    output = group.nodes.new('NodeGroupOutput')

    def math(operation, a, b=0., c=0.):
        node = group.nodes.new('ShaderNodeMath')
        node.operation = operation
        for socket, value in zip(node.inputs, (a, b, c)):
            if isinstance(value, bpy.types.NodeSocket):
                group.links.new(value, socket)
            else:
                socket.default_value = value
        return node.outputs[0]

    split = group.nodes.new('ShaderNodeSeparateXYZ')
    group.links.new(source.outputs['Vector'], split.inputs[0])
    frame = source.outputs[FRAME]
    column = math('FLOORED_MODULO', frame, columns)
    row = math('FLOOR', math('DIVIDE', frame, columns))
    combine = group.nodes.new('ShaderNodeCombineXYZ')
    for axis, size, cell, tiles, padding, tile in ((0, width, cell_w, columns, left, column),
                                                   (1, height, cell_h, rows, bottom, row)):
        uv = split.outputs[axis]
        if extension == 'EXTEND':
            uv = math('MINIMUM', math('MAXIMUM', uv, 0.), 1.)
        elif extension == 'REPEAT':
            uv = math('FRACT', uv)
        else:
            uv = math('PINGPONG', uv, 1.)
        coordinate = math('MULTIPLY_ADD', uv, size / cell, padding / cell)
        group.links.new(math('DIVIDE', math('ADD', tile, coordinate), tiles), combine.inputs[axis])
    group.links.new(combine.outputs[0], output.inputs['Vector'])
    from ..tools.node_layout import layout_nodes
    layout_nodes(group)
    return group


def reload_material_atlases(material):
    """Refresh packed frame pixels after the source images are reloaded."""
    if not material.is_editable or material.node_tree is None:
        return
    for texture in material.node_tree.nodes:
        image = getattr(texture, 'image', None)
        if image is None or not image.get(ATLAS) or texture.extension not in PADDING_MODES:
            continue
        vector = authored_vector(texture)
        if vector.node == texture:
            continue
        result = _atlas(image[EXPORT_SOURCE], image[ATLAS], texture.extension)
        if result is not None and result[0] != image:
            texture.image, layout = result
            vector.node.node_tree = _uv_group(layout, texture.extension)


def optimize_material_sequences(material):
    """Replace Foundry's driven Halo 3 display sequences without rebuilding the material."""
    tree = material.node_tree
    if not material.is_editable or tree is None or tree.animation_data is None:
        return 0
    animation = tree.animation_data
    if animation.action or animation.nla_tracks:
        return 0
    ports = {port for node in tree.nodes if node.type == 'GROUP'
             and node.get('foundry_source_game') in {'halo3', 'halo3odst'}
             for port in node.inputs if port.name in {'self_illum_map.rgb', 'self_illum_map.a'}}
    drivers = animation.drivers
    converted = 0
    for texture in list(tree.nodes):
        if (texture.type != 'TEX_IMAGE' or texture.projection != 'FLAT'
                or texture.extension not in PADDING_MODES
                or texture.get('foundry_texture_source') != 'BITMAP'
                or texture.get('foundry_shader_parameter') != 'self_illum_map'):
            continue
        destinations = {link.to_socket for socket in texture.outputs for link in socket.links}
        image = texture.image
        if not destinations or destinations - ports or image is None or image.source != 'SEQUENCE':
            continue
        user = texture.image_user
        count = user.frame_duration
        path = user.path_from_id('frame_offset')
        curve = drivers.find(path)
        if count < 2 or curve is None or curve.mute or user.frame_start != 1 or user.use_cyclic:
            continue
        # Foundry's sequence driver adds this offset to counter Blender's
        # own timeline-based frame selection. The atlas uses the index itself.
        # Leave custom drivers and dependent samples on the sequence path.
        expression = curve.driver.expression
        adjustment = f' + 1 - min(max(floor(frame), 0), {count})'
        if not expression.endswith(adjustment) or not curve.driver.is_simple_expression or any(
                target.id == tree and target.data_path == path
                for other in drivers for variable in other.driver.variables for target in variable.targets):
            continue
        result = _atlas(image, count, texture.extension)
        if result is None:
            continue
        atlas, layout = result
        uv = tree.nodes.new('ShaderNodeGroup')
        uv.node_tree = _uv_group(layout, texture.extension)
        uv.label = 'Bitmap frame UVs'
        uv.location = texture.location.x - 220, texture.location.y

        vector = texture.inputs['Vector']
        if vector.is_linked:
            coordinates = vector.links[0].from_socket
        else:
            texcoord = tree.nodes.new('ShaderNodeTexCoord')
            texcoord.location = uv.location.x - 200, uv.location.y
            coordinates = texcoord.outputs['UV']
        tree.links.new(coordinates, uv.inputs['Vector'])
        tree.links.new(uv.outputs['Vector'], vector)

        new_curve = drivers.from_existing(src_driver=curve)
        new_curve.data_path = uv.inputs[FRAME].path_from_id('default_value')
        new_curve.driver.expression = expression.removesuffix(adjustment)
        drivers.remove(curve)
        texture.image = atlas
        user.use_auto_refresh = False
        converted += 1

    if converted:
        tree.update_tag()
    return converted
