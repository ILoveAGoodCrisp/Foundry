"""Preview the channel packing used by converted Halo 1 environment shaders."""
import bpy

from ..tools.shader_nodes import connected_nodes


PREVIEW_SOURCE = 'foundry_h2_to_h1_environment_source'  # Saved preview groups already use this key.
ENVIRONMENT_PACKING = 'foundry_h1_environment_packing'
ENVIRONMENT = 'foundry_h1.shader_environment'
CUTOUT_PACKING = 'bump_alpha_cutout'


def update_converted_environment(tree):
    for node in connected_nodes(tree):
        if node.type != 'GROUP' or node.node_tree is None:
            continue
        source = node.node_tree
        if not source.get('h1_minimal_revision') or source.get(PREVIEW_SOURCE):
            continue
        name, _, suffix = source.name.rpartition('.')
        if (name if suffix.isdecimal() else source.name) != ENVIRONMENT:
            continue
        packing = node.get(ENVIRONMENT_PACKING)
        if not packing:
            # Older conversions used the same image for normal RGB and specular alpha.
            bump = node.inputs.get('Bump Map')
            alpha = node.inputs.get('Bump Map Alpha')
            mask = node.inputs.get('Bump Map Is Specular Mask')
            if (node.get('foundry_source_game') != 'halo1' or mask is None or mask.is_linked or not mask.default_value
                    or bump is None or not bump.is_linked or alpha is None or not alpha.is_linked):
                continue
            rgb_link, alpha_link = bump.links[0], alpha.links[0]
            if (rgb_link.from_node != alpha_link.from_node or rgb_link.from_node.type != 'TEX_IMAGE'
                    or rgb_link.from_socket.name != 'Color' or alpha_link.from_socket.name != 'Alpha'):
                continue
        cutout = packing == CUTOUT_PACKING
        preview = next((group for group in bpy.data.node_groups if group.get(PREVIEW_SOURCE) == source
                        and (group.get(ENVIRONMENT_PACKING) == CUTOUT_PACKING) == cutout), None)
        if preview is None:
            preview = _environment_preview(source, cutout)
        if preview is not None:
            node.node_tree = preview


def _environment_preview(source, cutout):
    # This resource revision exposes the native tag interface. Specialize its
    # internal preview so socket identifiers, bitmap links and tag values survive.
    required = ('Group Input', 'Math.003', 'Bump', 'Bump RGB mask',
                'Texture Specular Mask', 'Texture modulated self illumination')
    if any(source.nodes.get(name) is None for name in required):
        return None
    preview = source.copy()
    if preview.name == ENVIRONMENT:
        # A local copy of a linked group can start with the same unsuffixed name.
        preview.name = ENVIRONMENT + '.001'
    preview.use_fake_user = False
    if cutout:
        # The native group already tests bump alpha and uses base alpha for specular.
        preview[ENVIRONMENT_PACKING] = CUTOUT_PACKING
    else:
        _preview_bump_specular_alpha(preview)

    # The converted glow already contains its tint and brightness. The native
    # environment preview would multiply that glow by the diffuse map again.
    glow = preview.nodes['Texture modulated self illumination'].inputs[7]
    for link in tuple(glow.links):
        preview.links.remove(link)
    glow.default_value = (1.0, 1.0, 1.0, 1.0)
    preview[PREVIEW_SOURCE] = source
    return preview


def _preview_bump_specular_alpha(preview):
    # Earlier cutout conversions stored coverage in base alpha.
    nodes, links = preview.nodes, preview.links
    inputs = nodes['Group Input'].outputs
    links.new(inputs['Base Map Alpha'], nodes['Math.003'].inputs[0])
    links.new(inputs['Bump Strength'], nodes['Bump'].inputs['Strength'])
    rgb_mask = nodes['Bump RGB mask'].inputs[0]
    for link in tuple(rgb_mask.links):
        links.remove(link)
    rgb_mask.default_value = 0.0

    mask = nodes['Texture Specular Mask'].outputs[0]
    packed = nodes.new('ShaderNodeMix')
    packed.data_type = 'FLOAT'
    packed.label = 'Use converted bump alpha for specular'
    packed.parent = mask.node.parent
    packed.location = mask.node.location.x + 180, mask.node.location.y
    for link in tuple(mask.links):
        links.new(packed.outputs[0], link.to_socket)
    links.new(inputs['Bump Map Is Specular Mask'], packed.inputs[0])
    links.new(mask, packed.inputs[2])
    links.new(inputs['Bump Map Alpha'], packed.inputs[3])
