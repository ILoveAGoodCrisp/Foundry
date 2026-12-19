"""Corrections for newly imported H2 previews; never mutate saved groups.

The bundled templates already contain the display passes. Compatibility copies
retain socket IDs and preserve MCC photon formulas when old groups are imported.
"""
import bpy
import json
from pathlib import Path
import re

from .legacy_radiance import display_rays, restrict_emission


_resources = {}


def import_resource(library, name, *, link=None):
    """New imports use bundled definitions, not same-name saved user groups."""
    from .. import utils
    path = Path(utils.MATERIAL_RESOURCES, library + '.blend')
    if not path.is_file():
        return None
    if link is None:
        link = utils.get_prefs().link_resource_nodes
    key = (str(path), path.stat().st_mtime_ns, name, link)
    group = _resources.get(key)
    if group is not None:
        try:
            if group.name in bpy.data.node_groups:
                return group
        except ReferenceError:
            pass  # A different .blend was opened; discard the expired handle.
    with bpy.data.libraries.load(str(path), link=link) as (source, destination):
        if name not in source.node_groups:
            return None
        destination.node_groups = [name]
    group = destination.node_groups[0]
    if library == 'h2_nodes' and not group.get('foundry_h2_library_revision'):
        passes = json.loads(group.get('h2_source_passes', '[]'))
        group = with_default_self_illumination(group, passes)
        group = with_sphere_specular(group, passes)
        # Share the corrected template across materials, before per-material
        # normal channel and detail texture specializations.
        group = corrected_group(group, {})
    if group.library is None:
        group['foundry_h2_resource_name'] = name
    _resources[key] = group
    return group


def surface_render_method(group):
    """Hard cutouts already compute binary coverage in the template."""
    if (group.get('h2_preview_transparent_placeholder') or group.get('h2_multichannel_revision')
            or group.get('h2_surface_mode', 'opaque') not in {'opaque', 'clip'}):
        return 'BLENDED'
    return 'DITHERED'


def with_default_self_illumination(source, passes, *, in_place=False):
    """Supply the additive pass for templates missing it in the preview library."""
    if not any(entry['layer'] == 'self-illumination' and
               entry['path'].replace('\\', '/').endswith('/default_self_illumination')
               for entry in passes):
        return source
    inputs = {socket.name for socket in source.interface.items_tree
              if socket.item_type == 'SOCKET' and socket.in_out == 'INPUT'}
    if {'self_illum_map.rgb', 'self_illum_color'} & inputs:
        return source

    tree = source if in_place else source.copy()
    if not in_place:
        tree.name = source.name + ' [self illumination]'
    for name, default in (('self_illum_map.rgb', (0.0, 0.0, 0.0, 1.0)),
                          ('self_illum_color', (1.0, 1.0, 1.0, 1.0))):
        tree.interface.new_socket(name=name, in_out='INPUT',
                                  socket_type='NodeSocketColor').default_value = default
    output = next(node for node in tree.nodes if node.type == 'GROUP_OUTPUT' and node.is_active_output)
    surface = output.inputs['Shader']
    base = surface.links[0].from_socket
    parameters = tree.nodes.new('NodeGroupInput')
    parameters.label = 'Self-illumination parameters'
    tint = tree.nodes.new('ShaderNodeGamma')
    tint.label = 'Halo 2 tint to linear'
    tint.inputs['Gamma'].default_value = 2.2
    tree.links.new(parameters.outputs['self_illum_color'], tint.inputs['Color'])
    color = tree.nodes.new('ShaderNodeVectorMath')
    color.operation = 'MULTIPLY'
    color.label = 'Self-illumination texture × tint'
    tree.links.new(parameters.outputs['self_illum_map.rgb'], color.inputs[0])
    tree.links.new(tint.outputs[0], color.inputs[1])
    emission = tree.nodes.new('ShaderNodeEmission')
    emission.label = 'Self illumination'
    tree.links.new(color.outputs[0], emission.inputs['Color'])
    tree.links.new(display_rays(tree), emission.inputs['Strength'])
    combine = tree.nodes.new('ShaderNodeAddShader')
    tree.links.new(base, combine.inputs[0])
    tree.links.new(emission.outputs[0], combine.inputs[1])
    tree.links.new(combine.outputs[0], surface)
    from ..tools.node_layout import layout_nodes
    layout_nodes(tree)
    return tree


def with_sphere_specular(source, passes, *, in_place=False):
    """Restore direct specular for templates built on the Basic H2 group."""
    if not any(entry['layer'] == 'specular' and
               entry['path'].replace('\\', '/').endswith('/default_light_combined_tangentspace_specular_sphere')
               for entry in passes):
        return source
    inputs = {socket.name for socket in source.interface.items_tree
              if socket.item_type == 'SOCKET' and socket.in_out == 'INPUT'}
    if {'specular_color', 'specular_glancing_color'} & inputs:
        return source
    basic = next((node for node in source.nodes if node.type == 'GROUP' and node.node_tree and
                  re.sub(r'\.\d{3,}$', '', node.node_tree.name) == 'Basic H2 shader'), None)
    if basic is None:
        return source
    lighting = (bpy.data.node_groups.get('.H2 source opaque surface') if in_place else
                import_resource('h2_nodes', '.H2 source opaque surface'))
    if lighting is None:
        return source

    tree = source if in_place else source.copy()
    if not in_place:
        tree.name = source.name + ' [specular]'
    for name, default in (('specular_color', (1.0, 1.0, 1.0, 1.0)),
                          ('specular_glancing_color', (0.705882, 0.701961, 0.741176, 1.0))):
        tree.interface.new_socket(name=name, in_out='INPUT',
                                  socket_type='NodeSocketColor').default_value = default
    controls = tree.nodes.new('NodeGroupInput')
    controls.label = 'Specular parameters'
    lobe = tree.nodes.new('ShaderNodeGroup')
    lobe.node_tree = lighting
    lobe.label = 'Halo 2 direct specular'
    # Reuse the view tint, normal reconstruction and glossy lobe. Zero
    # albedo, reflection and illumination leave only direct specular.
    lobe.inputs['base_map.rgb'].default_value = (0.0, 0.0, 0.0, 1.0)
    for name in ('specular_color', 'specular_glancing_color'):
        tree.links.new(controls.outputs[name], lobe.inputs[name])
    mask = tree.nodes.new('ShaderNodeMath')
    mask.operation = 'MULTIPLY'
    mask.label = 'Base times detail alpha'
    base_inputs = tree.nodes[basic.name].inputs
    for destination, name in ((lobe.inputs['bump_map'], 'bump_map'),
                              (mask.inputs[0], 'base_map.a'), (mask.inputs[1], 'detail_map.a')):
        port = base_inputs[name]
        if port.is_linked:
            tree.links.new(port.links[0].from_socket, destination)
        else:
            destination.default_value = port.default_value
    tree.links.new(mask.outputs[0], lobe.inputs['base_map.a'])
    output = next(node for node in tree.nodes if node.type == 'GROUP_OUTPUT' and node.is_active_output)
    surface = output.inputs['Shader']
    combine = tree.nodes.new('ShaderNodeAddShader')
    tree.links.new(surface.links[0].from_socket, combine.inputs[0])
    tree.links.new(lobe.outputs['Shader'], combine.inputs[1])
    tree.links.new(combine.outputs[0], surface)
    from ..tools.node_layout import layout_nodes
    layout_nodes(tree)
    return tree


def pixel_emissions(tree):
    """Only the pixel pass is a display effect. Keep photon and lightmap paths separate."""
    if not tree.get('h2_template'):
        return []
    return [node.name for node in tree.nodes
            if node.type == 'EMISSION' and node.name in {'Source pixel radiance', 'Plasma overlay'}
            and (node.inputs['Color'].is_linked or any(node.inputs['Color'].default_value[:3]))]


def corrected_group(source, copies):
    """Copy affected groups and ancestors, retaining socket IDs and edits."""
    if source in copies:
        return copies[source]
    if source.get('foundry_h2_library_revision') or source.get('foundry_h2_import_revision') == 1:
        return source
    # Guard against recursive group references, including user-authored ones.
    copies[source] = source
    children = {node.name: corrected_group(node.node_tree, copies)
                for node in source.nodes if node.type == 'GROUP' and node.node_tree}
    effects = pixel_emissions(source)
    source_name = source.get('foundry_h2_resource_name', re.sub(r'\.\d{3,}$', '', source.name))
    photon = source_name == 'Halo 2 Emissive'
    changed = any(children[n.name] != n.node_tree for n in source.nodes if n.name in children)
    if not (effects or photon or changed):
        return source
    group = source.copy()
    group.name = source.name + ' [H2 import v2]'
    group['foundry_h2_import_revision'] = 1
    group['foundry_h2_source_group'] = source_name
    for name, child in children.items():
        group.nodes[name].node_tree = child
    for name in effects:
        restrict_emission(group, group.nodes[name])
    if effects:
        from ..tools.node_layout import layout_nodes
        layout_nodes(group)
    if photon:
        # Change only visibility of the bake contribution. Its power, color,
        # area and half-life expressions are deliberately untouched.
        group.links.new(display_rays(group), group.nodes['Mix Shader'].inputs[0])
    copies[source] = group
    return group


def finish_material_import(material):
    """Called after a new H2 material graph has been built from its tag."""
    copies = {}
    for node in material.node_tree.nodes:
        if node.type == 'GROUP' and node.node_tree:
            node.node_tree = corrected_group(node.node_tree, copies)
