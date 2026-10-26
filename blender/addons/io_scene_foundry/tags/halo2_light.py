"""H2 runtime light imports, isolated from saved graphs and MCC bake math.

Bounds, animation composition, brightness clamp and volume dimensions follow
unknown_0bffa0.cpp (c0b00, c0c80, c1a80). Blender's BRDF, squared attenuation
window and point carrier remain approximations of the original GPU shaders.
"""
from math import radians, tan
from zlib import crc32

import bpy

from .. import import_transform, utils
from ..halo2_preview import import_resource
from .bitmap import bitmap_to_image
from .connected_material import Function
from .metadata import enum_index


class Graph:
    def __init__(self, tree):
        self.tree = tree

    def connect(self, value, socket):
        if isinstance(value, bpy.types.NodeSocket):
            self.tree.links.new(value, socket)
        else:
            socket.default_value = value[:3] if socket.type == 'VECTOR' and isinstance(value, tuple) else value

    def math(self, operation, a, b=0, label=''):
        node = self.tree.nodes.new('ShaderNodeMath')
        node.operation = operation
        node.label = label or operation
        self.connect(a, node.inputs[0])
        self.connect(b, node.inputs[1])
        return node.outputs[0]

    def mix(self, factor, a, b, *, color=False, label=''):
        node = self.tree.nodes.new('ShaderNodeMix')
        node.data_type = 'RGBA' if color else 'FLOAT'
        node.clamp_factor = False
        node.clamp_result = False
        node.label = label
        self.connect(factor, node.inputs[0])
        self.connect(a, node.inputs[6 if color else 2])
        self.connect(b, node.inputs[7 if color else 3])
        return node.outputs[2 if color else 0]

    def vector(self, operation, a, b):
        node = self.tree.nodes.new('ShaderNodeVectorMath')
        node.operation = operation
        self.connect(a, node.inputs[0])
        self.connect(b, node.inputs[1])
        return node.outputs[0]

    def attribute(self, name):
        node = self.tree.nodes.new('ShaderNodeAttribute')
        node.attribute_type = 'INSTANCER'
        node.attribute_name = name
        return node.outputs['Fac']

    def setting(self, data, path, value):
        node = self.tree.nodes.new('ShaderNodeValue')
        node.label = path.removeprefix('nwo.').replace('_', ' ')
        node.outputs[0].default_value = value
        driver = node.outputs[0].driver_add('default_value').driver
        driver.type = 'AVERAGE'
        variable = driver.variables.new()
        variable.name = 'setting'
        variable.targets[0].id_type = 'LIGHT'
        variable.targets[0].id = data
        variable.targets[0].data_path = path
        return node.outputs[0]

    def linear_color(self, encoded):
        encoded = self.vector('MAXIMUM', encoded, (0, 0, 0))
        encoded = self.vector('MINIMUM', encoded, (1, 1, 1))
        # Vector Math has no POWER operation; use individual channels.
        split = self.tree.nodes.new('ShaderNodeSeparateXYZ')
        self.connect(encoded, split.inputs[0])
        combine = self.tree.nodes.new('ShaderNodeCombineXYZ')
        for index in range(3):
            self.connect(self.math('POWER', split.outputs[index], 2.2), combine.inputs[index])
        return combine.outputs[0]


def animation_clock(graph, synchronized):
    clock = graph.tree.nodes.new('GeometryNodeInputSceneTime')
    clock.label = 'H2 animation time (seconds)'
    time = clock.outputs['Seconds']
    if not synchronized:
        # Retail derives a stable offset in [0,60) from its datum index. Blender
        # has no retail index. Import assigns a stable phase to each instance,
        # shared by its diffuse light and specular companion.
        attribute = graph.tree.nodes.new('ShaderNodeAttribute')
        attribute.attribute_type = 'OBJECT'
        attribute.attribute_name = 'foundry_h2_animation_phase'
        offset = attribute.outputs['Fac']
        time = graph.math('ADD', time, offset, 'Unsynchronized H2 clock')
    return time


def _runtime_branch(light_node, kind, gel, specular_mask):
    """Replace only the dynamic menu branch in a private Halo Light copy."""
    original = light_node.node_tree
    tree = original.copy()
    tree.name = 'Halo Light [H2 import v2]'
    tree['foundry_h2_source_group'] = 'Halo Light'
    tree['foundry_h2_import_revision'] = 1
    light_node.node_tree = tree
    ports = (
        ('H2 Diffuse', 'NodeSocketColor', (1, 1, 1, 1)),
        ('H2 Specular', 'NodeSocketColor', (1, 1, 1, 1)),
        ('H2 Brightness', 'NodeSocketFloat', 1),
        ('H2 Size', 'NodeSocketFloat', 1),
        ('H2 Diffuse Radius', 'NodeSocketFloat', 1),
        ('H2 Specular Radius', 'NodeSocketFloat', 1),
        ('H2 Falloff', 'NodeSocketFloat', 0),
        ('H2 Cutoff', 'NodeSocketFloat', 1),
        ('H2 Near Width', 'NodeSocketFloat', 0),
        ('H2 Aspect', 'NodeSocketFloat', 1),
        ('H2 Slope', 'NodeSocketFloat', 0),
        ('H2 Specular Contribution', 'NodeSocketFloat', 0),
        ('H2 Runtime Enabled', 'NodeSocketFloat', 1),
    )
    for name, socket_type, value in ports:
        port = tree.interface.new_socket(name=name, in_out='INPUT', socket_type=socket_type)
        port.default_value = value
    graph = Graph(tree)
    inputs = tree.nodes.new('NodeGroupInput').outputs
    ray = tree.nodes.new('ShaderNodeLightPath').outputs
    # NEE evaluates light shaders as shadow rays, even for a glossy receiver.
    # Native light contribution factors on two co-located lights do the split.
    specular = inputs['H2 Specular Contribution']
    color = graph.mix(specular, inputs['H2 Diffuse'], inputs['H2 Specular'], color=True,
                      label='Separate diffuse and specular colors')
    size = inputs['H2 Size']
    radius = graph.mix(specular, inputs['H2 Diffuse Radius'], inputs['H2 Specular Radius'])
    end = graph.math('MULTIPLY', radius if kind == 0 else inputs['H2 Cutoff'], size)
    start = graph.math('MULTIPLY', inputs['H2 Falloff'], size)
    # Preserve the established radial ramp: its GPU polynomial is not verified.
    attenuation = tree.nodes.new('ShaderNodeGroup')
    attenuation.node_tree = import_resource('shared_nodes', 'Attenuation')
    attenuation.label = 'Approximate squared runtime attenuation'
    graph.connect(start, attenuation.inputs['Light Falloff'])
    graph.connect(end, attenuation.inputs['Light Cutoff'])
    attenuation.inputs['Falloff Speed'].default_value = 2
    runtime = graph.math('MULTIPLY', inputs['H2 Brightness'], 2, 'Retail brightness x2')
    runtime = graph.math('MINIMUM', graph.math('MAXIMUM', runtime, 0), 4, 'Retail clamp [0,4]')
    # Preview calibration is separate from the runtime clamp. Preserve the old
    # amplitude below saturation (brightness * .5), not an absolute power claim.
    runtime = graph.math('MULTIPLY', runtime, .25, 'Relative Blender preview calibration')
    runtime = graph.math('MULTIPLY', runtime, graph.math('GREATER_THAN', size, 0))
    # The legacy helper interprets zero cutoff as unbounded. H2's zero radius
    # instead disables that contribution, independently for diffuse/specular.
    runtime = graph.math('MULTIPLY', runtime, graph.math('GREATER_THAN', end, 0))
    graph.connect(runtime, attenuation.inputs['Strength'])
    strength = attenuation.outputs[0]
    coord = tree.nodes.new('ShaderNodeTexCoord')
    axis = tree.nodes.new('ShaderNodeSeparateXYZ')
    graph.connect(coord.outputs['Normal'], axis.inputs[0])
    distance = ray['Ray Length']
    z = graph.math('MULTIPLY', graph.math('MULTIPLY', axis.outputs['Z'], -1), distance)
    x = graph.math('MULTIPLY', axis.outputs['X'], distance)
    y = graph.math('MULTIPLY', axis.outputs['Y'], distance)
    if kind:
        # Width is the full near-plane width; size scales axial distances only.
        # This reproduces the finite footprint using a point carrier. Parallel
        # orthogonal rays and the displaced projective origin remain approximate.
        half_width = graph.math('MULTIPLY', inputs['H2 Near Width'], .5)
        if kind == 2:
            half_width = graph.math('ADD', half_width, graph.math('MULTIPLY', z, inputs['H2 Slope']))
        half_height = graph.math('MULTIPLY', half_width, inputs['H2 Aspect'])
        mask = graph.math('MULTIPLY', graph.math('GREATER_THAN', z, 0), graph.math('LESS_THAN', z, end))
        for position, extent in ((x, half_width), (y, half_height)):
            mask = graph.math('MULTIPLY', mask, graph.math('LESS_THAN', graph.math('ABSOLUTE', position), extent))
        strength = graph.math('MULTIPLY', strength, mask, 'Finite rectangular H2 volume')
    if gel is not None:
        texture = tree.nodes.new('ShaderNodeTexImage')
        texture.image = gel
        texture.label = 'H2 gel RGB and alpha'
        if kind:
            uv = tree.nodes.new('ShaderNodeCombineXYZ')
            for index, position, extent in ((0, x, half_width), (1, y, half_height)):
                normalized = graph.math('DIVIDE', position, graph.math('MULTIPLY', extent, 2))
                graph.connect(graph.math('ADD', normalized, .5), uv.inputs[index])
            graph.connect(uv.outputs[0], texture.inputs['Vector'])
        # Explicit modes retain alpha and color separately. 'default' is left
        # unmasked for specular until the original shader permutation is known.
        specular_gel = (texture.outputs['Alpha'] if specular_mask == 2 else
                        texture.outputs['Color'] if specular_mask == 3 else (1, 1, 1, 1))
        gel_color = graph.mix(specular, texture.outputs['Color'], specular_gel, color=True)
        color = graph.vector('MULTIPLY', color, gel_color)
    emission = tree.nodes.new('ShaderNodeEmission')
    emission.label = 'H2 runtime (Cycles preview)'
    graph.connect(color, emission.inputs['Color'])
    graph.connect(strength, emission.inputs['Strength'])
    graph.connect(emission.outputs[0], tree.nodes['Lighting model'].inputs['Halo 1 / Halo 2 Dynamic'])
    hide_companion = graph.math('MULTIPLY', specular, graph.math('SUBTRACT', 1, inputs['H2 Runtime Enabled']))
    mix = tree.nodes.new('ShaderNodeMixShader')
    graph.connect(hide_companion, mix.inputs[0])
    graph.connect(tree.nodes['Lighting model'].outputs[0], mix.inputs[1])
    graph.connect(mix.outputs[0], tree.nodes['Lighting Output'].inputs[0])
    return light_node


def preview_node(data):
    if data.node_tree is None:
        return None
    return next((n for n in data.node_tree.nodes if n.type == 'GROUP' and n.node_tree
                 and n.node_tree.get('foundry_h2_source_group') == 'Halo Light'), None)


def sync_specular(data):
    """Explicit preview-setting edits keep the imported pair in agreement."""
    specular = data.get('foundry_h2_specular_light')
    if specular is None:
        return
    runtime = data.nwo.light_preview_model in {'AUTO', 'LEGACY'}
    data.specular_factor = 0. if runtime else float(data.nwo.light_specular_contribution)
    node, companion_node = preview_node(data), preview_node(specular)
    if node is None or companion_node is None:
        return
    companion_node.inputs['Engine'].default_value = node.inputs['Engine'].default_value
    companion_node.inputs['H2 Runtime Enabled'].default_value = float(runtime)


def configure_object(ob, collection):
    """Called only when importing a new H2 light instance, never on file load."""
    if preview_node(ob.data) is None:
        return None
    phase = (crc32(ob.name.encode('utf8')) % 1800) / 30.
    ob['foundry_h2_animation_phase'] = phase
    specular = ob.data.get('foundry_h2_specular_light')
    if specular is None:
        return None
    companion = bpy.data.objects.new(ob.name + ' (specular preview)', specular)
    collection.objects.link(companion)
    companion.parent = ob
    companion.nwo.export_this = False
    companion['foundry_h2_animation_phase'] = phase
    companion['foundry_h2_preview_companion'] = True
    for prop in ('hide_render', 'hide_viewport'):
        driver = companion.driver_add(prop).driver
        driver.type = 'AVERAGE'
        variable = driver.variables.new()
        variable.name = 'hidden'
        variable.targets[0].id = ob
        variable.targets[0].data_path = prop
    return companion


def remove_specular(data):
    """Clean up our helpers when the user explicitly converts the light."""
    specular = data.get('foundry_h2_specular_light')
    if specular is None:
        return
    for ob in tuple(bpy.data.objects):
        if (ob.data == specular and ob.get('foundry_h2_preview_companion')
                and ob.parent is not None and ob.parent.data == data):
            bpy.data.objects.remove(ob, do_unlink=True)
    del data['foundry_h2_specular_light']
    data.specular_factor = float(data.nwo.light_specular_contribution)


def _make_specular(data):
    if not data.nwo.light_specular_contribution:
        return
    specular = data.copy()
    specular.name = data.name + ' (specular preview)'
    specular.diffuse_factor = 0.
    specular.volume_factor = 0.
    specular.transmission_factor = 0.
    preview_node(specular).inputs['H2 Specular Contribution'].default_value = 1.
    # Copies may remap self-referencing drivers. Both contributions must follow
    # the primary light's controls, not drift apart when the user edits them.
    for curve in specular.node_tree.animation_data.drivers:
        for variable in curve.driver.variables:
            for target in variable.targets:
                if target.id == specular:
                    target.id = data
    for setting, source in (('energy', 'energy'), ('use_shadow', 'use_shadow'),
                            ('specular_factor', 'nwo.light_specular_contribution')):
        driver = specular.driver_add(setting).driver
        driver.type = 'AVERAGE'
        variable = driver.variables.new()
        variable.name = 'setting'
        variable.targets[0].id_type = 'LIGHT'
        variable.targets[0].id = data
        variable.targets[0].data_path = source
    data['foundry_h2_specular_light'] = specular
    sync_specular(data)


def to_blender(shader, primary_scale='', secondary_scale='', attachment=None):
    root = shader.tag.root()
    value = lambda name: shader.value(root, name)
    rgb = lambda color: (color.red, color.green, color.blue, 1.)
    kind = enum_index(value('type'), ('sphere', 'orthogonal', 'projective'))
    flags = shader.required_field(root, 'flags')
    brightness, size = value('brightness bounds'), value('size modifer')
    gel_path = shader.reference(root, 'gel map')
    gel = bitmap_to_image(gel_path.Filename).image if shader.path_exists(gel_path) else None
    aspect = max(0., value('height stretch'))
    if gel is not None and gel.size[0] > 0:
        aspect *= gel.size[1] / gel.size[0]
    radius, specular_radius = max(0., value('radius')), max(0., value('specular radius'))
    max_size = max(0., size.lower, size.upper)
    start, end = max(0., value('falloff distance')), max(0., value('cutoff distance'))
    if kind == 0:
        end = max(radius, specular_radius)
    data = bpy.data.lights.new(shader.tag_path.ShortName, type='POINT')
    data.nwo.light_preview_model = 'LEGACY'
    data.nwo.light_tag_runtime = True
    data.nwo.light_intensity = max(0., brightness.upper)
    data.nwo.light_emitter_radius = radius * max_size
    data.nwo.light_source_type = 'SPOT' if kind else 'POINT'
    data.nwo.light_far_attenuation_start = import_transform.distance(start * max_size)
    data.nwo.light_far_attenuation_end = import_transform.distance(end * max_size)
    data.nwo.light_shadows = not flags.get_flag('no shadow')
    data.use_shadow = data.nwo.light_shadows
    data.nwo.light_specular_contribution = not flags.get_flag('no specular')
    data.specular_factor = float(data.nwo.light_specular_contribution)
    data.shadow_soft_size = 0
    half_life = root.field('lightmap half-life') or root.field('lightmap half life')
    lightmap_scale = root.field('lightmap light scale')
    data.nwo.light_half_life = import_transform.distance(float(half_life.value)) if half_life is not None else 0.
    data.nwo.light_lightmap_scale = (float(lightmap_scale.value) or 1.) if lightmap_scale is not None else 1.
    light = utils.make_halo_light(data, game=shader.game,
                                 group_override=import_resource('shared_nodes', 'Halo Light'))
    mask = enum_index(value('specular mask'), ('default', 'none (no mask)', 'gel alpha', 'gel color'))
    light = _runtime_branch(light, kind, gel, mask)
    # Keep the original bake branch and its input conventions. Only the new
    # runtime ports receive the independently evaluated diffuse/specular data.
    light.inputs['Color'].default_value = tuple(utils.srgb_to_linear(c) for c in rgb(value('diffuse upper bound'))[:3]) + (1.,)
    for name, setting in {
        'H2 Diffuse Radius': import_transform.distance(radius),
        'H2 Specular Radius': import_transform.distance(specular_radius),
        'H2 Falloff': import_transform.distance(start),
        'H2 Cutoff': import_transform.distance(end),
        'H2 Near Width': import_transform.distance(max(0., value('near width'))),
        'H2 Aspect': aspect,
        'H2 Slope': max(0., tan(radians(value('field of view')) * .5)) if kind == 2 else 0.,
    }.items():
        light.inputs[name].default_value = setting
    graph = Graph(data.node_tree)
    # Keep Foundry's existing authoring controls live. Radius edits scale both
    # sphere contributions proportionally, as runtime placement overrides do.
    far = graph.setting(data, 'nwo.light_far_attenuation_end', data.nwo.light_far_attenuation_end)
    near = graph.setting(data, 'nwo.light_far_attenuation_start', data.nwo.light_far_attenuation_start)
    unscale = 1 / max_size if max_size > 0 else 1.
    graph.connect(graph.math('MULTIPLY', near, unscale), light.inputs['H2 Falloff'])
    graph.connect(graph.math('MULTIPLY', far, unscale), light.inputs['H2 Cutoff'])
    if kind == 0 and end > 0:
        graph.connect(graph.math('MULTIPLY', far, radius / end * unscale), light.inputs['H2 Diffuse Radius'])
        graph.connect(graph.math('MULTIPLY', far, specular_radius / end * unscale), light.inputs['H2 Specular Radius'])
    fraction = graph.attribute(primary_scale) if primary_scale else 1.
    upper = (graph.setting(data, 'nwo.light_intensity', brightness.upper)
             if brightness.upper >= 0 else brightness.upper)
    base = graph.mix(fraction, brightness.lower, upper, label='H2 brightness bounds') if primary_scale else upper
    extent = graph.mix(fraction, size.lower, size.upper, label='H2 size bounds')
    graph.connect(extent, light.inputs['H2 Size'])
    hsv = shader.required_field(root, 'interpolation flags').get_flag('blend in hsv')

    def bounds(prefix):
        lower, upper = rgb(value(prefix + ' lower bound')), rgb(value(prefix + ' upper bound'))
        if not primary_scale:
            return upper
        if hsv:
            ramp = data.node_tree.nodes.new('ShaderNodeValToRGB')
            ramp.color_ramp.color_mode = 'HSV'
            ramp.color_ramp.elements[0].color = lower
            ramp.color_ramp.elements[1].color = upper
            graph.connect(fraction, ramp.inputs[0])
            return ramp.outputs['Color']
        return graph.mix(fraction, lower, upper, color=True, label='H2 ' + prefix + ' bounds')

    diffuse, specular = bounds('diffuse'), bounds('specular')
    # H2 has two fields called flags. Select animation flags by their catalog.
    synchronized = next((enabled for field in root.fields() if field.options() is not None
                         for _, name, enabled in field.options().flags if name == 'synchronized'), False)
    clock = None
    for name in ('brightness animation', 'color animation'):
        block = shader.block(root, name)
        if not len(block):
            continue
        function = Function()
        try:
            function._read_native_mapping(shader, block[0], 'function')
        except ValueError as exc:
            utils.print_warning(f'{data.name}: cannot preview {name}: {exc}; using base bounds')
            continue
        if clock is None:
            clock = animation_clock(graph, synchronized)
        range_socket = fraction if isinstance(fraction, bpy.types.NodeSocket) else None
        function.range = 'one' if range_socket is None else ''
        output = function.to_blend_nodes(tree=data.node_tree, input_socket=clock, range_socket=range_socket)
        if name == 'brightness animation' and not function.is_color:
            base = graph.math('MULTIPLY', base, output, 'Base brightness x animation')
        elif name == 'color animation' and function.is_color:
            diffuse = graph.vector('MULTIPLY', diffuse, output)
        else:
            utils.print_warning(f'{data.name}: unsupported {name} mapping type; using base bounds')
    graph.connect(base, light.inputs['H2 Brightness'])
    graph.connect(graph.linear_color(diffuse), light.inputs['H2 Diffuse'])
    graph.connect(graph.linear_color(specular), light.inputs['H2 Specular'])
    if kind:
        utils.print_warning(f'{data.name}: H2 projection footprint is previewed; light direction and shadows use a point approximation')
    if gel is not None and mask == 0:
        utils.print_warning(f'{data.name}: default H2 specular gel permutation is unverified; preview uses no specular mask')
    if len(shader.block(root, 'gel animation')):
        utils.print_warning(f'{data.name}: animated H2 gels are not previewed; using the static gel')
    if attachment is not None:
        attachment.function_names.update(name for name in (primary_scale, secondary_scale) if name)
    utils.arrange(data.node_tree)
    _make_specular(data)
    return data
