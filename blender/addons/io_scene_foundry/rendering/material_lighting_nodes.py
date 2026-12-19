"""Build EEVEE 5.3 lighting graphs without changing tag-facing interfaces.

Used by build/rebuild_material_lighting.py to generate the bundled libraries.
All equations are node math, so the resulting libraries need no Python drivers.
"""
from math import pi
import json
import bpy
from .material_lighting import copy_node, menu_branches


VERSION = 1
PREFIX = '.Foundry Lighting '
NATIVE_PREFIX = 'Cycles '


class Graph:
    def __init__(self, tree):
        self.tree = tree

    def node(self, kind, label='', **properties):
        node = self.tree.nodes.new(kind)
        node.label = label
        for key, value in properties.items():
            setattr(node, key, value)
        return node

    def link(self, value, target):
        if isinstance(value, bpy.types.NodeSocket):
            self.tree.links.new(value, target)
        else:
            for link in tuple(target.links):
                self.tree.links.remove(link)
            if target.type in {'RGBA', 'VECTOR'}:
                value = (value, value, value) if isinstance(value, (int, float)) else tuple(value)[:3]
                if target.type == 'RGBA':
                    value = (*value, 1.)
            target.default_value = value

    def math(self, operation, a, b=0., label=''):
        node = self.node('ShaderNodeMath', label, operation=operation)
        self.link(a, node.inputs[0]); self.link(b, node.inputs[1])
        return node.outputs[0]

    def vector(self, operation, a, b=(0., 0., 0.), label=''):
        node = self.node('ShaderNodeVectorMath', label, operation=operation)
        self.link(a, node.inputs[0]); self.link(b, node.inputs[1])
        return node.outputs['Value' if operation in {'DOT_PRODUCT', 'LENGTH', 'DISTANCE'} else 'Vector']

    def scale(self, vector, factor):
        node = self.node('ShaderNodeVectorMath', operation='SCALE')
        self.link(vector, node.inputs[0]); self.link(factor, node.inputs['Scale'])
        return node.outputs[0]

    def mix(self, factor, a, b):
        node = self.node('ShaderNodeMix', data_type='FLOAT', clamp_factor=False)
        self.link(factor, node.inputs[0]); self.link(a, node.inputs[2]); self.link(b, node.inputs[3])
        return node.outputs[0]

    def positive(self, value):
        return self.math('MAXIMUM', value, 0.)

    def saturate(self, value):
        return self.math('MINIMUM', self.positive(value), 1.)

    def attribute(self, name):
        node = self.node('ShaderNodeAttribute', name, attribute_type='LIGHT', attribute_name=name)
        return node.outputs['Factor']

    def accumulate(self, color, channel='Glossy'):
        node = self.node('ShaderNodeLightAccumulation', 'Per-light ' + channel.lower())
        # Color sockets clamp to [0,1]. Keep HDR material coefficients in Light.
        self.link(color, node.inputs[channel + ' Light'])
        node.inputs[channel + ' Color'].default_value = (1., 1., 1., 1.)
        return node.outputs[0]

    def emission(self, color):
        node = self.node('ShaderNodeEmission')
        self.link(color, node.inputs['Color'])
        return node.outputs[0]

    def add(self, a, b):
        node = self.node('ShaderNodeAddShader')
        self.link(a, node.inputs[0]); self.link(b, node.inputs[1])
        return node.outputs[0]


def source(socket):
    return socket.links[0].from_socket if socket.is_linked else socket.default_value


def input_socket(tree, name):
    for node in tree.nodes:
        if node.type == 'GROUP_INPUT' and name in node.outputs:
            return node.outputs[name]
    raise ValueError(f'{tree.name}: missing input {name}')


def socket(tree, name, kind, direction='INPUT', default=None):
    result = tree.interface.new_socket(name=name, in_out=direction, socket_type=kind)
    if default is not None:
        result.default_value = default
    return result


def layout_nodes(tree, nodes, *, frame=False):
    """Keep generated math readable without moving authored nodes."""
    nodes = set(nodes)
    dependencies = {n: [] for n in nodes}
    for link in tree.links:
        if link.to_node in nodes and link.from_node in nodes:
            dependencies[link.to_node].append(link.from_node)
    ranks = {}

    def rank(node):
        if node not in ranks:
            ranks[node] = 0
            ranks[node] = max((rank(n) + 1 for n in dependencies[node]), default=0)
        return ranks[node]

    parent = None
    if frame:
        x = max((n.location_absolute.x + n.width for n in tree.nodes if n not in nodes), default=0) + 400
        parent = tree.nodes.new('NodeFrame')
        parent.label = 'EEVEE 5.3 — Scene lighting'
        parent.location = x, 0
    rows = {}
    for node in tree.nodes:
        if node not in nodes:
            continue
        column = rank(node)
        row = rows.get(column, 0)
        rows[column] = row + 1
        node.parent = parent
        node.location = column * 260, -row * 240
        node.width = 210


def light_data(g, normal, roughness, mode):
    info = g.node('ShaderNodeLightInfo')
    evaluation = g.node('ShaderNodeLightEvaluation', mode=mode)
    g.link(normal, evaluation.inputs['Normal'])
    if mode == 'GLOSSY':
        g.link(roughness, evaluation.inputs['Roughness'])
    shadow = g.node('ShaderNodeShadowRaycast')
    power = g.math('MULTIPLY', info.outputs['Power'], evaluation.outputs['Mask'])
    radiance = g.vector('MULTIPLY', g.scale(info.outputs['Color'], power), shadow.outputs['Color'])
    return evaluation, radiance


def angular(g, model, normal, view, light, roughness, power, color):
    """Return reflection factor times tint, in Light Info's intensity / PI units."""
    nl = g.vector('DOT_PRODUCT', normal, light)
    nv = g.vector('DOT_PRODUCT', normal, view)
    half = g.vector('NORMALIZE', g.vector('ADD', light, view))
    nh = g.saturate(g.vector('DOT_PRODUCT', normal, half))
    if model == 'PBR_H2AMP':
        # specular_models.fxh, calc_specular_blinnphong_inner_loop. The
        # parameter named "rough" in the materials is the log of the exponent.
        gloss = power
        exponent = g.math('POWER', 2048., gloss)
        alpha = g.math('ADD', g.math('MULTIPLY', gloss, .5), .0001)

        def visibility(cosine):
            cosine = g.saturate(cosine)
            return g.math('DIVIDE', cosine, g.mix(cosine, alpha, 1.))

        visible = g.math('MULTIPLY', visibility(nl), visibility(nv))
        lh = g.saturate(g.vector('DOT_PRODUCT', light, half))
        weight = g.math('POWER', g.math('SUBTRACT', 1., lh), 5.)
        delta = g.vector('SUBTRACT', g.vector('MAXIMUM', color, gloss), color)
        fresnel = g.vector('ADD', color, g.scale(delta, weight))
        # Unlike calc_specular_blinn, this loop uses light intensity directly.
        scale = g.math('MULTIPLY', g.math('ADD', exponent, 2.), pi / 8.)
        lobe = g.math('MULTIPLY', g.math('POWER', nh, exponent), visible)
        return g.scale(fresnel, g.math('MULTIPLY', scale, lobe))
    if model.startswith('COOK'):
        # Halo's Beckmann D and geometric attenuation; roughness is RMS slope,
        # not Blender's perceptual roughness. Source adds epsilon to D's divisor.
        slope = g.math('MAXIMUM', roughness, .05) if model == 'COOK_H3' else g.math('MAXIMUM', g.saturate(roughness), 1e-5)
        m2 = g.math('MULTIPLY', slope, slope)
        nh2 = g.math('MAXIMUM', g.math('MULTIPLY', nh, nh), 1e-8)
        tan2 = g.math('DIVIDE', g.math('SUBTRACT', 1., nh2), nh2)
        exponent = g.math('DIVIDE', g.math('MULTIPLY', tan2, -1.), m2)
        d = g.math('DIVIDE', g.math('EXPONENT', exponent),
                   g.math('ADD', g.math('MULTIPLY', m2, g.math('MULTIPLY', nh2, nh2)), 1e-5))
        hv = g.saturate(g.vector('DOT_PRODUCT', half, view))
        denominator = g.math('ADD', hv, 1e-5) if model == 'COOK_H3' else g.math('MAXIMUM', hv, 1e-8)
        geometry = g.saturate(g.math('DIVIDE', g.math('MULTIPLY', g.math('MULTIPLY', nh, 2.),
                                                      g.math('MINIMUM', nv, nl)), denominator))
        denominator = g.math('ADD', nv, 1e-5 / pi) if model == 'COOK_H3' else g.math('MAXIMUM', nv, 1e-8)
        factor = g.math('DIVIDE', g.math('MULTIPLY', d, geometry), denominator)
        if model == 'COOK_H3':
            # Halo 3 uses dielectric Fresnel evaluated at V.H, per colour
            # channel. The previous native approximation used N.V instead.
            channels = g.node('ShaderNodeSeparateXYZ')
            g.link(color, channels.inputs[0])
            combine = g.node('ShaderNodeCombineXYZ')
            for index, f0 in enumerate(channels.outputs):
                root = g.math('SQRT', g.math('MINIMUM', g.positive(f0), .999))
                eta = g.math('DIVIDE', g.math('ADD', 1., root), g.math('SUBTRACT', 1., root))
                v = g.math('SQRT', g.positive(g.math('SUBTRACT', g.math('ADD',
                    g.math('MULTIPLY', eta, eta), g.math('MULTIPLY', hv, hv)), 1.)))
                plus, minus = g.math('ADD', v, hv), g.math('SUBTRACT', v, hv)
                r = g.math('DIVIDE', g.math('SUBTRACT', g.math('MULTIPLY', hv, plus), 1.),
                           g.math('ADD', g.math('MULTIPLY', hv, minus), 1.))
                fresnel = g.math('MULTIPLY', .5, g.math('MULTIPLY',
                    g.math('DIVIDE', g.math('MULTIPLY', minus, minus),
                           g.math('ADD', g.math('MULTIPLY', plus, plus), 1e-5)),
                    g.math('ADD', 1., g.math('MULTIPLY', r, r))))
                g.link(fresnel, combine.inputs[index])
            color = combine.outputs[0]
        value = g.scale(color, factor)
        if model == 'COOK_H3':
            # H3 bounds the tinted BRDF before multiplying light irradiance.
            geometric = g.node('ShaderNodeNewGeometry').outputs['True Normal']
            cap = g.math('MULTIPLY', g.math('ADD', g.vector('DOT_PRODUCT', geometric, light), 1.), pi)
            value = g.vector('MINIMUM', value, g.vector('ADD', (0., 0., 0.), cap))
        return g.scale(value, g.math('MULTIPLY', g.math('GREATER_THAN', nl, 0.), g.math('GREATER_THAN', nv, 0.)))
    if model == 'BLINN_H4':
        cosine = nh
    else:
        reflected = g.vector('REFLECT', g.scale(view, -1.), normal)
        cosine = g.saturate(g.vector('DOT_PRODUCT', reflected, light))
    power = g.positive(power)
    factor = g.math('POWER', cosine, power)
    if model in {'PHONG_H3', 'PHONG_REACH'}:
        factor = g.math('MULTIPLY', factor, g.math('ADD', power, 1.))
        factor = g.math('MULTIPLY', factor, .5 if model == 'PHONG_H3' else pi)
    return g.scale(color, factor)


def lighting_group(model):
    name = PREFIX + model
    existing = bpy.data.node_groups.get(name)
    if existing is not None:
        return existing
    tree = bpy.data.node_groups.new(name, 'ShaderNodeTree')
    tree['foundry_material_lighting_helper'] = VERSION
    socket(tree, 'Color', 'NodeSocketColor', default=(1., 1., 1., 1.))
    socket(tree, 'Roughness', 'NodeSocketFloat', default=.5)
    normal_socket = socket(tree, 'Normal', 'NodeSocketVector')
    normal_socket.hide_value = True
    socket(tree, 'Power', 'NodeSocketFloat', default=16.)
    socket(tree, 'Multiplier', 'NodeSocketColor', default=(1., 1., 1., 1.))
    socket(tree, 'Shader', 'NodeSocketShader', 'OUTPUT')
    g = Graph(tree)
    ins = g.node('NodeGroupInput').outputs
    out = g.node('NodeGroupOutput')
    normal = ins['Normal']
    ev, radiance = light_data(g, normal, ins['Roughness'], 'GLOSSY')
    view = g.node('ShaderNodeNewGeometry').outputs['Incoming']
    reflected = angular(g, model, normal, view, ev.outputs['Direction'],
                        ins['Roughness'], ins['Power'], ins['Color'])
    reflected = g.vector('MULTIPLY', reflected, ins['Multiplier'])
    sun = g.attribute('is_sun')
    distance2 = g.math('MAXIMUM', g.math('POWER', ev.outputs['Distance'], 2.), 1e-8)
    attenuation = g.mix(sun, g.math('DIVIDE', 1., distance2), 1.)
    direct = g.accumulate(g.vector('MULTIPLY', radiance, g.scale(reflected, attenuation)))
    # This is the analytical (scene-light) lobe. Native diffuse, broad/probe
    # approximations and explicit cubemap branches stay in the parent graph.
    # Light Accumulation cannot be read through Shader to RGB in EEVEE 5.3;
    # adding a native copy here would count direct specular twice.
    g.link(direct, out.inputs['Shader'])
    layout_nodes(tree, tuple(tree.nodes))
    return tree


def unreroute(value):
    while isinstance(value, bpy.types.NodeSocket) and value.node.type == 'REROUTE':
        value = source(value.node.inputs[0])
    return value


def h2amp_pbr(tree, game):
    shader = tree.get('foundry_material_shader', '').rsplit('/', 1)[-1]
    return game == 'halo2a' and (shader == 'srf_pbr' or shader.startswith('srf_pbr_'))


def pbr_tint(g, tint):
    """Keep a shared post-lighting mask (cavity, clearcoat) outside Fresnel."""
    color = unreroute(tint)
    if not isinstance(color, bpy.types.NodeSocket) or color.node.type != 'COMBXYZ':
        return tint, 1.
    channels = [unreroute(source(s)) for s in color.node.inputs]
    if not all(isinstance(c, bpy.types.NodeSocket) and c.node.type == 'MATH'
               and c.node.operation == 'MULTIPLY' for c in channels):
        return tint, 1.
    masks = [unreroute(source(c.node.inputs[1])) for c in channels]
    if masks[0] != masks[1] or masks[0] != masks[2]:
        return tint, 1.
    result = g.node('ShaderNodeCombineXYZ', 'Specular tint before occlusion')
    for channel, socket in zip(channels, result.inputs):
        g.link(source(channel.node.inputs[0]), socket)
    return result.outputs[0], masks[0]


def model_parameters(tree, node, game):
    """Recognise the analytical lobes; leave captured environment branches alone."""
    g = Graph(tree)
    name = tree.name.lower()
    if node.type not in {'BSDF_GLOSSY', 'BSDF_ANISOTROPIC'}:
        return None, None, None
    if game in {'halo4', 'halo2a'}:
        rough = unreroute(source(node.inputs['Roughness']))
        if h2amp_pbr(tree, game) and isinstance(rough, bpy.types.NodeSocket):
            if tree.get('foundry_source_compiled'):
                gloss = rough
            elif (rough.node.type == 'MATH' and rough.node.operation == 'SUBTRACT'
                  and source(rough.node.inputs[0]) == 1.):
                gloss = source(rough.node.inputs[1])
            else:
                return None, None, None
            gloss = g.saturate(gloss)
            # Match the peak width with a native GGX lobe for Cycles. Blender
            # squares perceptual roughness to obtain the microfacet slope.
            exponent = g.math('POWER', 2048., gloss, 'H2AMP Blinn-Phong exponent')
            slope2 = g.math('DIVIDE', 2., g.math('ADD', exponent, 2.))
            native = g.math('POWER', slope2, .25, 'Cycles GGX roughness')
            g.link(native, node.inputs['Roughness'])
            return 'PBR_H2AMP', gloss, native
        if isinstance(rough, bpy.types.NodeSocket) and rough.node.type == 'GROUP' and rough.node.node_tree and rough.node.node_tree.name.startswith('calc_specular_blinn'):
            conversion = rough.node
            gloss = source(conversion.inputs['gloss_map_value'])
            low, high = source(conversion.inputs['outMin']), source(conversion.inputs['outMax'])
            value = g.mix(g.math('SUBTRACT', 1., gloss), low, high)
            power = g.math('DIVIDE', 1., g.math('MAXIMUM', value, 1e-5), 'Halo specular exponent')
            return ('PHONG_H4' if 'phong' in name else 'BLINN_H4'), power, None
    if game == 'reach' and node.name == 'Glossy BSDF':
        if 'two_lobe_phong' in name:
            return 'PHONG_REACH', input_socket(tree, 'point_light_roughness'), None
        if 'cook_torrance' in name:
            rough = unreroute(source(node.inputs['Roughness']))
            if isinstance(rough, bpy.types.NodeSocket) and rough.node.type == 'MATH' and rough.node.operation == 'SQRT':
                return 'COOK_REACH', None, source(rough.node.inputs[0])
    if game == 'halo3':
        if 'two_lobe_phong' in name and node.name == 'Glossy BSDF.003':
            normal = source(node.inputs['Normal'])
            view = g.node('ShaderNodeNewGeometry').outputs['Incoming']
            nv = g.saturate(g.vector('DOT_PRODUCT', normal, view))
            fresnel = g.math('POWER', g.math('SUBTRACT', 1., nv), input_socket(tree, 'fresnel_curve_steepness'))
            power = g.mix(fresnel, input_socket(tree, 'normal_specular_power'), input_socket(tree, 'glancing_specular_power'))
            return 'PHONG_H3', power, None
        if 'cook_torrance' in name and 'rim_fresnel' not in name and node.name == 'Glossy BSDF.001':
            rough = unreroute(source(node.inputs['Roughness']))
            if isinstance(rough, bpy.types.NodeSocket) and rough.node.type == 'MATH' and rough.node.operation == 'SQRT':
                return 'COOK_H3', None, source(rough.node.inputs[0])
    return None, None, None


def replace_lobe(tree, node, game, parameters=None):
    model, power, roughness = parameters or model_parameters(tree, node, game)
    if model is None:
        return None
    g = Graph(tree)
    replacement = g.node('ShaderNodeGroup', 'EEVEE ' + model, node_tree=lighting_group(model))
    replacement.location = node.location.x + 220, node.location.y
    for name in ('Color', 'Normal', 'Roughness'):
        if name in node.inputs:
            old = node.inputs[name]
            if name != 'Normal' or old.is_linked:
                g.link(source(old), replacement.inputs[name])
            else:
                g.link(g.node('ShaderNodeNewGeometry').outputs['Normal'], replacement.inputs[name])
    if power is not None:
        g.link(power, replacement.inputs['Power'])
    if roughness is not None:
        # Use the source RMS slope, not the native closure's perceptual input.
        g.link(roughness, replacement.inputs['Roughness'])
    color = unreroute(source(node.inputs['Color']))
    if model == 'PBR_H2AMP':
        tint, multiplier = pbr_tint(g, color)
        g.link(tint, replacement.inputs['Color'])
        g.link(multiplier, replacement.inputs['Multiplier'])
    if isinstance(color, bpy.types.NodeSocket) and 'specular preview response' in color.node.label.lower():
        # Legacy preview calibration is not part of the game equation.
        g.link(source(color.node.inputs[6]), replacement.inputs['Color'])
    if model == 'COOK_H3':
        blend = tree.nodes['Mix.001'].outputs[0]
        f0 = g.vector('ADD', g.scale(input_socket(tree, 'albedo.rgb'), blend),
                      g.scale(input_socket(tree, 'fresnel_color'), g.math('SUBTRACT', 1., blend)))
        g.link(f0, replacement.inputs['Color'])
        # Keep masks, material-texture coefficient and variant-specific tint.
        tint = source(tree.nodes['Mix.006'].inputs[7])
        coefficient = source(tree.nodes['Mix.017'].inputs[7])
        g.link(g.vector('MULTIPLY', tint, coefficient), replacement.inputs['Multiplier'])
    return replacement.outputs['Shader']


def source_lighting(tree, node):
    """Evaluate source-built directional preview expressions for scene lights.

Only branches depending on preview lighting are copied. Texture samples and
tag parameters are shared, so import/export still sees the authored images.
The zero-light term is evaluated once (emission, cubemaps, ambient), not once
per light. Nonlinear indirect-light interactions remain an approximation.
"""
    g = Graph(tree)
    directions = {'Preview light direction', 'Preview light color', 'Preview ambient light'}
    dependency_cache = {}

    def depends(value):
        if not isinstance(value, bpy.types.NodeSocket):
            return False
        key = value.as_pointer()
        if key in dependency_cache:
            return dependency_cache[key]
        n = value.node
        dependency_cache[key] = False
        result = (n.type == 'GROUP_INPUT' and value.name in directions) or any(
            s.enabled and s.is_linked and depends(s.links[0].from_socket) for s in n.inputs)
        dependency_cache[key] = result
        return result

    color, strength = source(node.inputs['Color']), source(node.inputs['Strength'])
    if not depends(color) and not depends(strength):
        return None

    def evaluate(value, replacements, cache):
        if not depends(value):
            return value
        n = value.node
        if n.type == 'GROUP_INPUT':
            return replacements.get(value.name, value)
        key = n.as_pointer()
        if key not in cache:
            clone = copy_node(tree, n)
            clone.label = 'Scene lighting: ' + (n.label or n.name)
            cache[key] = clone
            for original, target in zip(n.inputs, clone.inputs):
                if original.is_linked and original.enabled:
                    g.link(evaluate(original.links[0].from_socket, replacements, cache), target)
        return next(s for s in cache[key].outputs if s.identifier == value.identifier)

    def expression(replacements):
        cache = {}
        return g.scale(evaluate(color, replacements, cache), evaluate(strength, replacements, cache))

    info = g.node('ShaderNodeLightInfo')
    ev = g.node('ShaderNodeLightEvaluation', mode='DIFFUSE')
    shadow = g.node('ShaderNodeShadowRaycast')
    d2 = g.math('MAXIMUM', g.math('POWER', ev.outputs['Distance'], 2.), 1e-8)
    attenuation = g.mix(g.attribute('is_sun'), g.math('DIVIDE', 1., d2), 1.)
    # The source expressions consume irradiance. Light Info exposes I / PI.
    intensity = g.math('MULTIPLY', g.math('MULTIPLY', info.outputs['Power'], pi),
                       g.math('MULTIPLY', attenuation, ev.outputs['Mask']))
    radiance = g.scale(info.outputs['Color'], intensity)
    replacements = {'Preview light direction': ev.outputs['Direction'],
                    'Preview light color': radiance, 'Preview ambient light': 0.}
    lit = expression(replacements)
    replacements['Preview light color'] = (0., 0., 0.)
    unlit = expression(replacements)
    direct = g.vector('MULTIPLY', g.vector('SUBTRACT', lit, unlit), shadow.outputs['Color'])
    base = expression({'Preview light color': (0., 0., 0.)})
    return g.add(g.accumulate(direct, 'Diffuse'), g.emission(base))


def convert_tree(tree, game, *, extra_lobes=None):
    """Add EEVEE branches while keeping native closures on parallel outputs.

    An incremental library migration can provide specific native nodes and
    their model parameters without converting previously separated branches.
    """
    # Some PBR templates already have an EEVEE-only subsurface or ice branch.
    # Upgrade just the shared glossy lobe and preserve their native output.
    upgrade = bool(extra_lobes) or (h2amp_pbr(tree, game) and tree.get('foundry_material_lighting')
                                    and not tree.get('foundry_pbr_lighting'))
    if (tree.get('foundry_material_lighting') and not upgrade) or tree.get('foundry_material_lighting_helper'):
        return 0
    nodes = tuple(tree.nodes)
    original_pointers = {n.as_pointer() for n in nodes}
    # Do not build unreachable lobes or replace BSDFs intentionally sampled
    # through Shader to RGB; the latter cannot consume Light Accumulation.
    # Socket.links scans the entire tree. A single snapshot also keeps native
    # connections intact as new EEVEE branches are attached during traversal.
    incoming = {link.to_socket.as_pointer(): link.from_socket for link in tree.links}
    pending = [incoming[s.as_pointer()].node for node in nodes if node.type == 'GROUP_OUTPUT'
               for s in node.inputs if s.type == 'SHADER' and s.as_pointer() in incoming]
    reachable = set()
    while pending:
        node = pending.pop()
        if node in reachable:
            continue
        reachable.add(node)
        pending.extend(incoming[s.as_pointer()].node for s in node.inputs
                       if s.type in {'SHADER', 'BUNDLE'} and s.as_pointer() in incoming)
    replacements = {}
    for node in nodes:
        if node not in reachable:
            continue
        if extra_lobes:
            if node not in extra_lobes:
                continue
            replacement = replace_lobe(tree, node, game, extra_lobes[node])
        elif node.type in {'BSDF_DIFFUSE', 'BSDF_TRANSLUCENT', 'BSDF_GLOSSY', 'BSDF_ANISOTROPIC'}:
            replacement = replace_lobe(tree, node, game)
        elif not upgrade and node.type == 'EMISSION' and tree.get('foundry_source_compiled'):
            replacement = source_lighting(tree, node)
        else:
            continue
        if replacement is not None:
            replacements[node.outputs[0].as_pointer()] = (replacement, node.outputs[0])
    cache = dict(replacements)

    def branches(value):
        key = value.as_pointer()
        if key in cache:
            return cache[key]
        node = value.node
        if node.type == 'GROUP' and node.node_tree and node.node_tree.get('foundry_material_lighting'):
            native = node.outputs.get(NATIVE_PREFIX + value.name)
            if native is not None:
                cache[key] = (value, native)
                return cache[key]
        changes = []
        for index, input in enumerate(node.inputs):
            original = incoming.get(input.as_pointer())
            if original is not None and input.type in {'SHADER', 'BUNDLE'}:
                eevee, native = branches(original)
                if eevee != native:
                    changes.append((index, eevee, native))
        if not changes:
            cache[key] = value, value
            return cache[key]
        if node.bl_idname == 'GeometryNodeMenuSwitch':
            eevee, native = menu_branches(tree, node, {i: (e, n) for i, e, n in changes})
            cache[key] = eevee.outputs[0], native.outputs[0]
            return cache[key]
        clone = copy_node(tree, node)
        clone.label = 'EEVEE: ' + (node.label or node.name)
        clone.location.y -= 200
        for index, eevee, native in changes:
            tree.links.new(eevee, clone.inputs[index])
            tree.links.new(native, node.inputs[index])
        result = clone.outputs[list(node.outputs).index(value)]
        cache[key] = result, value
        return cache[key]

    changed = False
    outputs = [n for n in nodes if n.type == 'GROUP_OUTPUT']
    for output in outputs:
        for target in tuple(output.inputs):
            original = incoming.get(target.as_pointer())
            if target.type != 'SHADER' or original is None or target.name.startswith(NATIVE_PREFIX):
                continue
            eevee, native = branches(original)
            if eevee == native:
                continue
            name = NATIVE_PREFIX + target.name
            if name not in output.inputs:
                socket(tree, name, 'NodeSocketShader', 'OUTPUT')
            if not upgrade or not output.inputs[name].is_linked:
                tree.links.new(native, output.inputs[name])
            tree.links.new(eevee, target)
            changed = True
    if changed:
        for node in nodes:
            if node.get('foundry_retired_lighting_menu'):
                tree.nodes.remove(node)
        tree['foundry_material_lighting'] = VERSION
        if h2amp_pbr(tree, game):
            tree['foundry_pbr_lighting'] = VERSION
        tree['foundry_material_lighting_note'] = (
            'EEVEE: source analytical lobes evaluated per scene light. Existing diffuse, broad/probe '
            'approximations and cubemap branches are retained. Cycles outputs retain native closures. '
            'Analytical lobes do not sample the World. Halo PRT/VMF and screen-space effects are not reconstructed.')
        if tree.get('foundry_source_compiled') and replacements:
            limitations = json.loads(tree.get('foundry_source_limitations', '[]'))
            previous = 'Custom diffuse/subsurface kernel evaluated with editable preview light; VMF probes and shadows are omitted'
            tree['foundry_source_limitations'] = json.dumps([
                'EEVEE custom diffuse/subsurface kernel uses scene lights and shadows; VMF probes remain omitted. '
                'Cycles uses the editable preview light.' if item == previous else item for item in limitations])
            for item in tree.interface.items_tree:
                if item.item_type == 'SOCKET' and item.in_out == 'INPUT' and item.name in {'Preview light direction', 'Preview light color'}:
                    item.description = 'Cycles preview light. EEVEE evaluates the scene lights instead.'
        layout_nodes(tree, [n for n in tree.nodes if n.as_pointer() not in original_pointers], frame=True)
    return max(1, len(replacements)) if changed else 0


def convert_library(groups, game):
    game = 'halo3' if game == 'halo3odst' else game
    visited = set()
    count = 0

    def visit(tree):
        nonlocal count
        if tree in visited or tree.bl_idname != 'ShaderNodeTree' or not tree.is_editable:
            return
        visited.add(tree)
        for node in tuple(tree.nodes):
            if node.type == 'GROUP' and node.node_tree:
                visit(node.node_tree)
        count += convert_tree(tree, game)
    for tree in groups:
        visit(tree)
    return count
