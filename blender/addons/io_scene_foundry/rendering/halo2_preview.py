"""Corrections for newly imported H2 previews; never mutate saved groups.

The resource libraries remain unchanged, including for files linking to them.
Only the import path opts into these copies. MCC photon formulas are preserved.
"""
import bpy
from pathlib import Path
import re


_resources = {}


def import_resource(library, name):
    """New imports use bundled definitions, not same-name saved user groups."""
    from .. import utils
    path = Path(utils.MATERIAL_RESOURCES, library + '.blend')
    if not path.is_file():
        return None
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
    if not link:
        group['foundry_h2_resource_name'] = name
    _resources[key] = group
    return group


def display_rays(tree):
    """Visible radiance belongs on camera, reflection and transmission paths."""
    ray = tree.nodes.new('ShaderNodeLightPath')
    ray.label = 'Visible self illumination'
    a = tree.nodes.new('ShaderNodeMath')
    a.operation = 'MAXIMUM'
    tree.links.new(ray.outputs['Is Camera Ray'], a.inputs[0])
    tree.links.new(ray.outputs['Is Glossy Ray'], a.inputs[1])
    b = tree.nodes.new('ShaderNodeMath')
    b.operation = 'MAXIMUM'
    tree.links.new(a.outputs[0], b.inputs[0])
    tree.links.new(ray.outputs['Is Transmission Ray'], b.inputs[1])
    return b.outputs[0]


def corrected_group(source, copies):
    """Copy affected groups and ancestors, retaining socket IDs and edits."""
    if source in copies:
        return copies[source]
    if source.get('foundry_h2_import_revision') == 1:
        return source
    # Guard against recursive group references, including user-authored ones.
    copies[source] = source
    children = {node.name: corrected_group(node.node_tree, copies)
                for node in source.nodes if node.type == 'GROUP' and node.node_tree}
    illum = source.get('h2_template') == 'illum_detail'
    source_name = source.get('foundry_h2_resource_name', re.sub(r'\.\d{3,}$', '', source.name))
    photon = source_name == 'Halo 2 Emissive'
    changed = any(children[n.name] != n.node_tree for n in source.nodes if n.name in children)
    if not (illum or photon or changed):
        return source
    group = source.copy()
    group.name = source.name + ' [H2 import v2]'
    group['foundry_h2_import_revision'] = 1
    group['foundry_h2_source_group'] = source_name
    for name, child in children.items():
        group.nodes[name].node_tree = child
    if illum:
        emission = group.nodes.get('Source pixel radiance')
        if emission is not None:
            strength = emission.inputs['Strength']
            mask = display_rays(group)
            multiply = group.nodes.new('ShaderNodeMath')
            multiply.operation = 'MULTIPLY'
            multiply.label = 'Self illumination does not illuminate diffuse receivers'
            if strength.is_linked:
                group.links.new(strength.links[0].from_socket, multiply.inputs[0])
            else:
                multiply.inputs[0].default_value = strength.default_value
            group.links.new(mask, multiply.inputs[1])
            group.links.new(multiply.outputs[0], strength)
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
