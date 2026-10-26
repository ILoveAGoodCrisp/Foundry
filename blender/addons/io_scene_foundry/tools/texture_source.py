"""Per-sample texture sources, including migration of old material overrides."""
import json

import bpy


SUPPORTED_GAMES = {'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'}
TEXTURE_NODES = {'TEX_IMAGE', 'TEX_ENVIRONMENT'}
SOURCE_KEY = 'foundry_texture_source'


def is_camera(node):
    return (getattr(node, 'type', None) in TEXTURE_NODES
            and node.get(SOURCE_KEY) == 'GAME_CAMERA')


def set_source(node, camera):
    node[SOURCE_KEY] = 'GAME_CAMERA' if camera else 'BITMAP'


def source_index(node):
    return int(is_camera(node))


def set_source_index(node, value):
    set_source(node, bool(value))
    # Source-compiled shaders can sample one Halo parameter several times.
    # All those samples share one exported source, within this material only.
    tree = node.id_data
    name = node.get('foundry_material_parameter')
    if name and tree.get('foundry_source_instance'):
        for sample in tree.nodes:
            if sample.type in TEXTURE_NODES and sample.get('foundry_material_parameter') == name:
                set_source(sample, bool(value))


def _key(name):
    return ''.join(c for c in name.casefold() if c.isalnum())


def _texture(socket):
    """Find a sample without treating its vector dependencies as textures."""
    pending = [link.from_node for link in socket.links]
    seen = set()
    while pending:
        node = pending.pop(0)
        if node in seen:
            continue
        seen.add(node)
        if node.type in TEXTURE_NODES:
            return node
        pending.extend(link.from_node for port in node.inputs for link in port.links)


def migrate_material(material):
    """Move saved material-wide overrides to their connected texture nodes.

    Unmatched parameters remain as legacy data until they can be represented;
    exporting an old material must never silently lose an existing camera feed.
    """
    nwo = material.nwo
    if not nwo.use_texture_camera or material.node_tree is None or material.library:
        return
    remaining = []
    for name in (s.strip() for s in nwo.texture_camera_parameter.split(',')):
        if name and not assign_camera(material.node_tree, name):
            remaining.append(name)
    nwo.use_texture_camera = bool(remaining)
    if remaining:
        nwo.texture_camera_parameter = ', '.join(remaining)


def assign_camera(tree, name):
    """Bind old overrides to shader sockets or source-compiled texture samples."""
    matched = False
    from .shader_nodes import connected_nodes
    nodes = list(connected_nodes(tree))
    # Source-compiled groups contain their own samples and a group output.
    if tree.get('foundry_source_instance'):
        nodes = list(tree.nodes)
    for node in nodes:
        if node.type in TEXTURE_NODES:
            if node.get('foundry_shader_parameter') == name and SOURCE_KEY in node:
                matched = True
            elif node.get('foundry_material_parameter') == name:
                # A saved node choice takes priority over old material settings.
                if SOURCE_KEY not in node:
                    set_source(node, True)
                matched = True
            continue
        ports = []
        if node.type == 'GROUP' and node.node_tree:
            if node.node_tree.get('foundry_source_instance') and not node.node_tree.library:
                matched = assign_camera(node.node_tree, name) or matched
            bindings = json.loads(node.node_tree.get('reach_parameter_sockets', '{}'))
            aliases = {_key(name), *(_key(p.partition('.')[0].removesuffix('_alpha'))
                                    for p in bindings.get(name, []))}
            ports = [p for p in node.inputs if p.type in {'RGBA', 'VALUE'}
                     and _key(p.name.partition('.')[0].removesuffix('_alpha')) in aliases]
        elif node.type == 'BSDF_PRINCIPLED':
            port_name = {'base_map': 'Base Color', 'color_map': 'Base Color',
                         'self_illum_map': 'Emission Color', 'self_illum': 'Emission Color',
                         'opacity_map': 'Alpha', 'alpha_test_map': 'Alpha'}.get(name)
            if port_name:
                ports = [node.inputs[port_name]]
        if not ports:
            continue
        texture = next((sample for p in ports if (sample := _texture(p)) is not None), None)
        if texture is not None and SOURCE_KEY not in texture:
            shared = any(link.to_socket not in ports for output in texture.outputs for link in output.links)
            if shared:
                # Preserve any preview processing between a shared image and
                # its destinations; unresolved old overrides remain available.
                if any(p.is_linked and p.links[0].from_node != texture for p in ports):
                    continue
                original = texture
                texture = tree.nodes.new(original.bl_idname)
                texture.image = original.image
                for prop in ('interpolation', 'projection', 'projection_blend', 'extension'):
                    if hasattr(original, prop):
                        setattr(texture, prop, getattr(original, prop))
                for prop in original.image_user.bl_rna.properties:
                    if not prop.is_readonly and prop.type in {'BOOLEAN', 'INT', 'FLOAT', 'ENUM'}:
                        setattr(texture.image_user, prop.identifier, getattr(original.image_user, prop.identifier))
                texture.label = name
                texture.location = (original.location.x, original.location.y - 250)
                if original.inputs['Vector'].is_linked:
                    tree.links.new(original.inputs['Vector'].links[0].from_socket, texture.inputs['Vector'])
                for port in ports:
                    if port.is_linked:
                        tree.links.new(texture.outputs[port.links[0].from_socket.name], port)
        if texture is None:
            texture = tree.nodes.new('ShaderNodeTexImage')
            texture.label = name
            texture.location = (node.location.x - 300, node.location.y)
            for port in ports:
                tree.links.new(texture.outputs['Color' if port.type == 'RGBA' else 'Alpha'], port)
        if SOURCE_KEY not in texture:
            set_source(texture, True)
        matched = True
    return matched