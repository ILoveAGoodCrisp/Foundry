"""H3 scrolling_projected vertex UVs and texture_from_misc colour sampling.

Projection follows the shader's object-centred acos(dot(direction, plane))/pi
coordinates, stored on vertices so poses and scene-unit changes retain them.
Reference: HaloShaderGenerator/halo_online_shaders/misc_attr_animation.fx.
"""
import numpy as np

UV_NAME = 'MCC Visor Projection'


def projected_coordinates(positions, values):
    center = np.array([values['object_center_' + axis] for axis in 'xyz'])
    direction = np.asarray(positions, dtype=np.float64) - center
    direction /= np.maximum(np.linalg.norm(direction, axis=1, keepdims=True), 1e-12)
    result = []
    for axis in 'uv':
        plane = [values[f'plane_{axis}_{component}'] for component in 'xyz']
        value = np.arccos(np.clip(direction @ plane, -1., 1.)) / np.pi
        result.append(value * values['scale_' + axis] + values['translate_' + axis])
    return np.stack((result[0], 1. - result[1]), axis=1)


def prepare_uv(ob, slot_index, path):
    from .shader_converter import ShaderTag
    from .connected_material import AnimatedParameterType, Function
    from .backend import read_only_tags
    with read_only_tags(), ShaderTag(path=path) as shader:
        shader._get_info(shader.definition.Path)
        parameters = shader.category_parameters['misc_attr_animation']['scrolling_projected']
        values = {}
        for name, parameter in parameters.items():
            if name.startswith(('object_center_', 'plane_', 'scale_', 'translate_')):
                value = shader._value_from_parameter(parameter, AnimatedParameterType.VALUE)
                values[name] = value.clamp_min if isinstance(value, Function) else value
    if ob.data.users > 1:
        ob.data = ob.data.copy()
    mesh = ob.data
    positions = np.empty(len(mesh.vertices) * 3, dtype=np.float64)
    mesh.vertices.foreach_get('co', positions)
    # Tag render meshes are decoded into legacy authoring units (100/WU).
    coordinates = projected_coordinates(positions.reshape(-1, 3) / 100., values)
    active = mesh.uv_layers.active_index
    render = next((uv.name for uv in mesh.uv_layers if uv.active_render), None)
    layer = mesh.uv_layers.get(UV_NAME) or mesh.uv_layers.new(name=UV_NAME)
    # Existing base/normal maps continue to use the original texture UVs.
    mesh.uv_layers.active_index = active
    if render:
        mesh.uv_layers[render].active_render = True
    for face in mesh.polygons:
        if face.material_index == slot_index:
            for loop in face.loop_indices:
                layer.data[loop].uv = coordinates[mesh.loops[loop].vertex_index]


def setup(shader, tree, group, selected):
    if selected.get('albedo') != 'texture_from_misc' or selected.get('misc_attr_animation') != 'scrolling_projected':
        return
    from .connected_material import AnimatedParameterType
    from .scene_time import scene_time_node
    parameter = shader.true_parameters.get('color_texture')
    if parameter is None:
        return
    texture = shader.group_set_image(tree, group, parameter, specified_input='albedo_color')
    if texture is None:
        return
    # This option multiplies the base RGBA by the separately projected sample.
    base, alpha = group.inputs['base_map.rgb'], group.inputs['base_map.a']
    color = tree.nodes.new('ShaderNodeMixRGB')
    color.blend_type = 'MULTIPLY'
    color.label = 'H3 projected visor × base map'
    color.inputs[0].default_value = 1.
    color.inputs[1].default_value = base.default_value
    if base.is_linked:
        tree.links.new(base.links[0].from_socket, color.inputs[1])
    tree.links.new(texture.outputs['Color'], color.inputs[2])
    group.inputs['albedo'].default_value = 'constant_color'
    group['foundry_mcc_albedo'] = 'texture_from_misc'
    tree.links.new(color.outputs[0], group.inputs['albedo_color'])
    product = tree.nodes.new('ShaderNodeMath')
    product.operation = 'MULTIPLY'
    product.inputs[0].default_value = alpha.default_value
    if alpha.is_linked:
        tree.links.new(alpha.links[0].from_socket, product.inputs[0])
    tree.links.new(texture.outputs['Alpha'], product.inputs[1])
    tree.links.new(product.outputs[0], group.inputs['albedo_color_alpha'])
    uv = tree.nodes.new('ShaderNodeUVMap')
    uv.uv_map = UV_NAME
    scroll = tree.nodes.new('ShaderNodeCombineXYZ')
    seconds = scene_time_node(tree).outputs['Seconds']
    for index, axis in enumerate('uv'):
        parameter = shader.true_parameters.get('speed_' + axis)
        if parameter is None:
            continue
        speed = tree.nodes.new('ShaderNodeMath')
        speed.operation = 'MULTIPLY'
        speed.label = 'H3 visor speed ' + axis
        shader._setup_input_with_function(speed.inputs[0], shader._value_from_parameter(parameter, AnimatedParameterType.VALUE))
        if axis == 'u':
            tree.links.new(seconds, speed.inputs[1])
        else:
            negate = tree.nodes.new('ShaderNodeMath')
            negate.operation = 'MULTIPLY'
            negate.inputs[1].default_value = -1.
            tree.links.new(seconds, negate.inputs[0])
            tree.links.new(negate.outputs[0], speed.inputs[1])
        tree.links.new(speed.outputs[0], scroll.inputs[index])
    add = tree.nodes.new('ShaderNodeVectorMath')
    add.operation = 'ADD'
    tree.links.new(uv.outputs['UV'], add.inputs[0])
    tree.links.new(scroll.outputs[0], add.inputs[1])
    tree.links.new(add.outputs[0], texture.inputs['Vector'])
