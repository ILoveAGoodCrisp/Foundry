"""Classic framebuffer passes are visible radiance, separate from bake lights."""


def display_rays(tree):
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


def restrict_emission(tree, emission):
    """Retain the pass strength on display rays without lighting diffuse receivers."""
    strength = emission.inputs['Strength']
    mask = display_rays(tree)
    if strength.is_linked or strength.default_value != 1.0:
        multiply = tree.nodes.new('ShaderNodeMath')
        multiply.operation = 'MULTIPLY'
        multiply.label = 'Visible pass strength'
        if strength.is_linked:
            tree.links.new(strength.links[0].from_socket, multiply.inputs[0])
        else:
            multiply.inputs[0].default_value = strength.default_value
        tree.links.new(mask, multiply.inputs[1])
        mask = multiply.outputs[0]
    tree.links.new(mask, strength)
