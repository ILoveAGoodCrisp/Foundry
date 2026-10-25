"""H4/H2AMP light preview, built separately from the legacy resource graph.

The artistic amplitude retains Foundry's Blender-scale calibration. Runtime
windows follow the shipped forward (cubic) and simple/screenspace (squared)
shaders. Newly imported H4 lights use Faux's cubic baked window, squared cone
and near-light clamp. Its missing ComputePhysicalRadius implementation means
the automatic physical radius remains an approximation, as does transport.
Existing graphs are never rebuilt or replaced here.
"""
from math import pi, radians

import bpy

from .lighting import corinth_light_energy, corinth_light_intensity


GROUP_NAME = 'Foundry H4 H2AMP Light v1'
H4_GROUP_NAME = 'Foundry H4 Light v2'
GROUP_NAMES = {GROUP_NAME, H4_GROUP_NAME}


def preview_node(data):
    if data.node_tree:
        return next((n for n in data.node_tree.nodes if n.type == 'GROUP'
                     and n.node_tree and n.node_tree.name in GROUP_NAMES), None)


def node_group(game=None):
    h4 = game == 'halo4'
    name = H4_GROUP_NAME if h4 else GROUP_NAME
    group = bpy.data.node_groups.get(name)
    if group is not None:
        return group
    group = bpy.data.node_groups.new(name, 'ShaderNodeTree')
    # Keep the first five sockets compatible with make_halo_light's function,
    # attachment-scale and gobo connections.
    for name, kind, value in (
        ('Color', 'NodeSocketColor', (1, 1, 1, 1)),
        ('Strength', 'NodeSocketFloat', 1),
        ('Primary Scale', 'NodeSocketFloat', 1),
        ('Secondary Scale', 'NodeSocketFloat', 1),
        ('Gobo', 'NodeSocketColor', (1, 1, 1, 1)),
        ('Intensity', 'NodeSocketFloat', 1),
        ('Physical', 'NodeSocketFloat', 0),
        ('Directional', 'NodeSocketFloat', 0),
        ('Falloff', 'NodeSocketFloat', 0),
        ('Cutoff', 'NodeSocketFloat', 10),
        ('Use Range', 'NodeSocketFloat', 1),
        ('Screenspace', 'NodeSocketFloat', 0),
        ('Indirect Only', 'NodeSocketFloat', 0),
        ('Indirect Amplification', 'NodeSocketFloat', 1),
        ('Scene Scale', 'NodeSocketFloat', 1),
        ('Power', 'NodeSocketFloat', 1),
    ):
        socket = group.interface.new_socket(name=name, in_out='INPUT', socket_type=kind)
        socket.default_value = value
    if h4:
        for name, value in (('Spot', 0), ('Cone Angle', pi / 4), ('Cone Blend', 0)):
            socket = group.interface.new_socket(name=name, in_out='INPUT', socket_type='NodeSocketFloat')
            socket.default_value = value
    group.interface.new_socket(name='Emission', in_out='OUTPUT', socket_type='NodeSocketShader')
    nodes, links = group.nodes, group.links
    inputs = nodes.new('NodeGroupInput')
    output = nodes.new('NodeGroupOutput')
    ray = nodes.new('ShaderNodeLightPath')
    dynamic = nodes.new('ShaderNodeAttribute')
    dynamic.name = 'Instance lighting mode'
    dynamic.attribute_type = 'OBJECT'
    dynamic.attribute_name = 'nwo.light_preview_dynamic'

    def connect(value, socket):
        if isinstance(value, (int, float)):
            socket.default_value = value
        else:
            links.new(value, socket)

    def math(operation, a, b=0, name=None, clamp=False):
        node = nodes.new('ShaderNodeMath')
        node.operation = operation
        node.use_clamp = clamp
        node.label = name or operation
        connect(a, node.inputs[0])
        connect(b, node.inputs[1])
        return node.outputs[0]

    def select(factor, a, b):
        # Float mix preserves the unevaluated branches' units and handles zero.
        node = nodes.new('ShaderNodeMix')
        node.data_type = 'FLOAT'
        connect(factor, node.inputs[0])
        connect(a, node.inputs[2])
        connect(b, node.inputs[3])
        return node.outputs[0]

    p = inputs.outputs
    baked = math('SUBTRACT', 1, dynamic.outputs['Fac'])
    distance = ray.outputs['Ray Length']
    width = math('MAXIMUM', math('SUBTRACT', p['Cutoff'], p['Falloff']), 1e-8)
    window = math('DIVIDE', math('SUBTRACT', p['Cutoff'], distance), width, clamp=True)
    # End <= start is a hard boundary, including a zero-radius light.
    hard = math('LESS_THAN', distance, p['Cutoff'])
    if h4:
        # Faux step(distance, cutoff) includes the boundary; keep runtime v1.
        hard = select(baked, hard, math('SUBTRACT', 1, math('GREATER_THAN', distance, p['Cutoff'])))
    window = select(math('GREATER_THAN', p['Cutoff'], p['Falloff']), hard, window)
    forward = math('MULTIPLY', dynamic.outputs['Fac'], math('SUBTRACT', 1, p['Screenspace']))
    exponent = math('ADD', 2, forward, name='Squared simple / cubic forward')
    if h4:
        exponent = select(baked, exponent, 3)
    artistic = math('POWER', window, exponent)
    artistic = math('MULTIPLY', artistic, math('MULTIPLY', p['Intensity'], .5))
    # Cancel Blender's inverse-square falloff for an artistic light, without
    # making a Max-scale scene brighter than the equivalent metre-scale scene.
    constant = nodes.new('ShaderNodeLightFalloff')
    links.new(artistic, constant.inputs['Strength'])
    artistic = math('DIVIDE', constant.outputs['Constant'], math('MULTIPLY', p['Scene Scale'], p['Scene Scale']))
    # Match calc_attenuation's automatic export range in scene units. Power
    # already scales as scene length squared, so this requires no unit factor.
    automatic_cutoff = math('SQRT', math('DIVIDE', math('ABSOLUTE', p['Power']), 4 * pi * .05))
    cutoff = select(p['Use Range'], automatic_cutoff, p['Cutoff'])
    if h4:
        # Faux ignores the artistic range for physical baked lights. Until its
        # radius helper is available, retain Foundry's automatic approximation.
        cutoff = select(baked, cutoff, automatic_cutoff)
    physical = math('SUBTRACT', 1, math('DIVIDE', distance, math('MAXIMUM', cutoff, 1e-8)), clamp=True)
    if h4:
        # Cycles already supplies 1/d_scene². Multiplying by min(window,
        # 128*d_WU²) caps the attenuation at 128 in Faux world units without
        # changing the existing authoring intensity calibration.
        world_distance = math('DIVIDE', distance, math('MULTIPLY', p['Scene Scale'], 3.048))
        cap = math('MULTIPLY', 128, math('MULTIPLY', world_distance, world_distance))
        physical = select(baked, physical, math('MINIMUM', physical, cap))
    strength = select(p['Physical'], artistic, physical)
    strength = select(p['Directional'], strength, 1)

    if h4:
        # Keep Blender's SPOT carrier, authoring controls, gobos and sampling.
        # Cancel its native smoothstep and replace it with Faux's squared
        # cosine ramp only for baked instances. See Cycles kernel/light/spot.h.
        geometry = nodes.new('ShaderNodeNewGeometry')
        local = nodes.new('ShaderNodeVectorTransform')
        local.vector_type, local.convert_from, local.convert_to = 'VECTOR', 'WORLD', 'OBJECT'
        links.new(geometry.outputs['Incoming'], local.inputs[0])
        normal = nodes.new('ShaderNodeVectorMath')
        normal.operation = 'NORMALIZE'
        links.new(local.outputs[0], normal.inputs[0])
        xyz = nodes.new('ShaderNodeSeparateXYZ')
        links.new(normal.outputs[0], xyz.inputs[0])
        outer = math('COSINE', math('MULTIPLY', p['Cone Angle'], .5))
        inner = math('COSINE', math('MULTIPLY', math('MULTIPLY', p['Cone Angle'], .5),
                                   math('SUBTRACT', 1, p['Cone Blend'])))
        x = math('SUBTRACT', math('MULTIPLY', xyz.outputs['Z'], -1), outer)
        native_width = math('MAXIMUM', math('MULTIPLY', math('SUBTRACT', 1, outer), p['Cone Blend']), 1e-8)
        faux_width = math('MAXIMUM', math('SUBTRACT', inner, outer), 1e-8)
        t = math('DIVIDE', x, native_width, clamp=True)
        # u² / (t²*(3-2t)), with u/t rewritten to avoid 0/0 at the edge.
        ratio = math('DIVIDE', math('MAXIMUM', x, native_width), math('MAXIMUM', x, faux_width))
        correction = math('DIVIDE', math('MULTIPLY', ratio, ratio), math('SUBTRACT', 3, math('MULTIPLY', 2, t)))
        enabled = math('MULTIPLY', math('MULTIPLY', baked, p['Spot']), math('GREATER_THAN', p['Cone Blend'], 0))
        strength = math('MULTIPLY', strength, select(enabled, 1, correction))

    indirect = math('GREATER_THAN', ray.outputs['Ray Depth'], 1)
    indirect_only = math('MULTIPLY', baked, p['Indirect Only'])
    strength = math('MULTIPLY', strength, select(indirect_only, 1, indirect))
    amplification = select(math('MULTIPLY', baked, indirect), 1, p['Indirect Amplification'])
    strength = math('MULTIPLY', strength, amplification)
    for name in ('Strength', 'Primary Scale', 'Secondary Scale'):
        strength = math('MULTIPLY', strength, p[name])
    color = nodes.new('ShaderNodeVectorMath')
    color.operation = 'MULTIPLY'
    color.label = 'RGB gobo modulation'
    links.new(p['Color'], color.inputs[0])
    links.new(p['Gobo'], color.inputs[1])
    emission = nodes.new('ShaderNodeEmission')
    links.new(color.outputs[0], emission.inputs['Color'])
    links.new(strength, emission.inputs['Strength'])
    links.new(emission.outputs[0], output.inputs['Emission'])
    from . import utils
    utils.arrange(group)
    return group


def _driver(socket, data, path, expression='setting'):
    driver = socket.driver_add('default_value').driver
    driver.type = 'SCRIPTED'
    for variable in tuple(driver.variables):
        driver.variables.remove(variable)
    variable = driver.variables.new()
    variable.name = 'setting'
    variable.type = 'SINGLE_PROP'
    variable.targets[0].id_type = 'LIGHT'
    variable.targets[0].id = data
    variable.targets[0].data_path = path
    driver.expression = expression


def sync_controls(data):
    node = preview_node(data)
    h4 = node is not None and node.node_tree.name == H4_GROUP_NAME
    objects = [ob for ob in bpy.data.objects if ob.type == 'LIGHT' and ob.data == data]
    baked = h4 and (any(not ob.nwo.light_preview_dynamic for ob in objects) if objects
                    else not data.nwo.light_tag_runtime)
    # Shadow enable is shared by a Blender datablock. Mixed baked/runtime
    # instances must keep shadows enabled for the baked instances; separate
    # datablocks are needed for an unshadowed runtime instance in that case.
    data.use_shadow = baked or data.nwo.light_shadows
    data.diffuse_factor = 1.0 if baked else float(data.nwo.light_diffuse_contribution)
    data.specular_factor = 1.0 if baked else float(data.nwo.light_specular_contribution)
    if data.type == 'SUN':
        angle = data.nwo.light_jitter_angle
        if baked:
            # Faux's default multisampled sun has a 0.125-degree half-angle.
            angle = 2 * (angle if angle != 0 or not data.nwo.is_sun else radians(.125))
        data.angle = angle
    for ob in objects:
        configure_object(ob)


def configure_object(ob):
    """Cycles uses object visibility for contribution from light shaders."""
    node = preview_node(ob.data)
    baked = node is not None and node.node_tree.name == H4_GROUP_NAME and not ob.nwo.light_preview_dynamic
    ob.visible_diffuse = baked or ob.data.nwo.light_diffuse_contribution
    ob.visible_glossy = baked or ob.data.nwo.light_specular_contribution


def update_instance(ob):
    """An explicit mode edit updates new H4 previews, never older saved graphs."""
    if ob.type == 'LIGHT':
        node = preview_node(ob.data)
        if node is not None and node.node_tree.name == H4_GROUP_NAME:
            sync_controls(ob.data)


def _configure_h4_cone(data, node):
    spot_enum = data.bl_rna.properties['type'].enum_items['SPOT'].value
    node.inputs['Spot'].default_value = float(data.type == 'SPOT')
    _driver(node.inputs['Spot'], data, 'type', f'setting == {spot_enum}')
    for name, path in (('Cone Angle', 'h4_preview_cone_angle'), ('Cone Blend', 'h4_preview_cone_blend')):
        node.inputs[name].default_value = getattr(data.nwo, path)
        _driver(node.inputs[name], data, 'nwo.' + path)


def configure(data, node):
    from . import utils
    nwo = data.nwo
    scale = utils.get_import_scale(bpy.context)
    physical = nwo.light_physically_correct
    directional = data.type == 'SUN'
    data.use_custom_distance = not (physical or directional)
    if data.use_custom_distance:
        data.cutoff_distance = nwo.light_far_attenuation_end
    # Physical/directional energy remains editable in Blender's Power UI;
    # artistic energy is a carrier, with authored intensity in the graph.
    data.energy = corinth_light_energy(nwo.light_intensity if physical or directional else 1,
                                      data.type, scale, physical)
    node.inputs['Scene Scale'].default_value = scale
    for name, path in (
        ('Intensity', 'light_intensity'), ('Physical', 'light_physically_correct'),
        ('Falloff', 'light_far_attenuation_start'), ('Cutoff', 'light_far_attenuation_end'),
        ('Use Range', 'light_use_authored_attenuation'), ('Screenspace', 'light_screenspace'),
        ('Indirect Only', 'light_indirect_only'), ('Indirect Amplification', 'light_amplification_factor'),
    ):
        node.inputs[name].default_value = float(getattr(nwo, path))
        _driver(node.inputs[name], data, 'nwo.' + path)
    sun_enum = data.bl_rna.properties['type'].enum_items['SUN'].value
    node.inputs['Directional'].default_value = float(directional)
    _driver(node.inputs['Directional'], data, 'type', f'setting == {sun_enum}')
    if node.node_tree.name == H4_GROUP_NAME:
        _configure_h4_cone(data, node)
    node.inputs['Power'].default_value = data.energy
    _driver(node.inputs['Power'], data, 'energy')
    node['physical'] = physical
    sync_controls(data)


def update_mode(data):
    """Keep authored intensity when switching an existing preview's mode."""
    from . import utils
    node = preview_node(data)
    if node is None:
        return
    if node.get('physical', False) or data.type == 'SUN':
        data.nwo.light_intensity = corinth_light_intensity(
            data.energy, data.type, utils.get_import_scale(bpy.context), node.get('physical', False))
    elif data.use_custom_distance:
        data.nwo.light_use_authored_attenuation = True
    configure(data, node)
