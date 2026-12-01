"""Reversible light previews and inexpensive native-light approximations."""
from math import pi

import bpy

from . import lighting


HALO_DATA = 'foundry_toggle_halo_light'
BLENDER_DATA = 'foundry_toggle_blender_light'


def halo_node(data):
    """Recognize the connected shader, independently of native range settings."""
    if data.node_tree is None:
        return None
    pending = [node for node in data.node_tree.nodes
               if node.type == 'OUTPUT_LIGHT' and node.is_active_output]
    visited = set()
    while pending:
        node = pending.pop()
        if node in visited:
            continue
        visited.add(node)
        if node.type == 'GROUP' and node.node_tree:
            group = node.node_tree
            name = group.name.rsplit('.', 1)[0] if group.name.rsplit('.', 1)[-1].isdigit() else group.name
            if (name == 'Halo Light' or group.get('foundry_h2_source_group') == 'Halo Light'
                    or group.get('foundry_directional_light')
                    or name in {'Foundry H4 H2AMP Light v1', 'Foundry H4 Light v2'}):
                return node
        pending.extend(link.from_node for socket in node.inputs for link in socket.links)
    return None


def socket_value(socket):
    if socket.is_linked:
        return socket.links[0].from_socket
    value = socket.default_value
    return tuple(value) if socket.type in {'RGBA', 'VECTOR'} else value


def connect(tree, value, socket):
    if isinstance(value, bpy.types.NodeSocket):
        tree.links.new(value, socket)
    else:
        socket.default_value = value[:3] if socket.type == 'VECTOR' and isinstance(value, tuple) else value


def _math(tree, operation, a, b):
    node = tree.nodes.new('ShaderNodeMath')
    node.operation = operation
    connect(tree, a, node.inputs[0])
    connect(tree, b, node.inputs[1])
    return node.outputs[0]


def _reference_distance(data, units):
    # Match artistic lights at the start of their falloff, or halfway through
    # their range when no plateau exists. One world unit is the unbounded case.
    start, end = data.nwo.light_far_attenuation_start, data.nwo.light_far_attenuation_end
    return max(start if 0 < start < end else end * .5 if end > 0 else units, 1e-6)


def directional_group():
    name = 'Foundry Directional Halo Light'
    group = bpy.data.node_groups.get(name)
    if group is not None:
        return group
    group = bpy.data.node_groups.new(name, 'ShaderNodeTree')
    group['foundry_directional_light'] = True
    for name, kind, value in (
        ('Color', 'NodeSocketColor', (1, 1, 1, 1)), ('Strength', 'NodeSocketFloat', 1),
        ('Primary Scale', 'NodeSocketFloat', 1), ('Secondary Scale', 'NodeSocketFloat', 1),
        ('Gobo', 'NodeSocketColor', (1, 1, 1, 1)),
    ):
        group.interface.new_socket(name=name, in_out='INPUT', socket_type=kind).default_value = value
    group.interface.new_socket(name='Emission', in_out='OUTPUT', socket_type='NodeSocketShader')
    inputs = group.nodes.new('NodeGroupInput').outputs
    from .lighting_preview import light_attribute
    strength = light_attribute(group, 'nwo.light_intensity')
    for name in ('Strength', 'Primary Scale', 'Secondary Scale'):
        strength = _math(group, 'MULTIPLY', strength, inputs[name])
    color = group.nodes.new('ShaderNodeVectorMath')
    color.operation = 'MULTIPLY'
    group.links.new(inputs['Color'], color.inputs[0])
    group.links.new(inputs['Gobo'], color.inputs[1])
    emission = group.nodes.new('ShaderNodeEmission')
    group.links.new(color.outputs[0], emission.inputs['Color'])
    group.links.new(strength, emission.inputs['Strength'])
    group.links.new(emission.outputs[0], group.nodes.new('NodeGroupOutput').inputs[0])
    return group


def configure_blender_light(data, ob=None):
    """Replace Halo falloff with native power while retaining input modulation.

    Native inverse-square falloff cannot reproduce a constant artistic light
    at every distance. Match it at a representative distance inside its range.
    """
    from .. import utils
    node = halo_node(data)
    if node is None:
        return
    game = utils.get_game()
    units = 3.048 / utils.get_unit_conversion_factor(bpy.context)
    nwo = data.nwo
    tree = data.node_tree
    runtime = bool(ob.nwo.light_preview_dynamic) if ob is not None else nwo.light_tag_runtime
    h4_baked = game == 'halo4' and node.node_tree.name == 'Foundry H4 Light v2' and not runtime
    inputs = {socket.name: socket_value(socket) for socket in node.inputs if hasattr(socket, 'default_value')}
    kind = nwo.light_source_type if nwo.light_source_type != 'AUTO' else data.type
    model = nwo.light_preview_model
    if model == 'AUTO':
        model = 'H3_BAKED' if game in {'halo3', 'halo3odst'} else 'LEGACY'
    reference = _reference_distance(data, units)
    native_cutoff = nwo.light_far_attenuation_end
    color = inputs.get('Color', inputs.get('Colour', (1, 1, 1, 1)))
    strength = inputs.get('Strength', 1.)
    gobo = inputs.get('Gobo', (1, 1, 1, 1))
    baked_gain = False
    is_h2_runtime = node.node_tree.get('foundry_h2_source_group') == 'Halo Light' and model == 'LEGACY'
    if kind == 'SPOT' and game in {'halo3', 'halo3odst'}:
        # Only a fully spherical frustum can be represented by a point light.
        data.type = 'POINT' if model == 'H3_DYNAMIC' and nwo.light_percent_spherical >= 1 else 'SPOT'
        # Changing type leaves the existing Python wrapper at its old RNA
        # subtype. Refresh it before accessing spotlight-only properties.
        data = data.type_recast()
        if data.type == 'SPOT':
            data.spot_size = max(.001, min(nwo.light_cone_angle, pi))
            data.spot_blend = (1. if model == 'H3_DYNAMIC' else
                               max(0., min(1., 1 - nwo.light_hotspot_angle / data.spot_size)))
    if data.type == 'SUN':
        if game not in {'halo4', 'halo2a'}:
            data.energy = (lighting.h3_baked_energy(nwo.light_intensity, 'SUN', units)
                           if game in {'halo3', 'halo3odst'} and model != 'H3_DYNAMIC'
                           else nwo.light_intensity)
    elif model == 'H2_BAKED':
        reference = min(reference, units)
        data.energy = (4 * pi * units ** 2 * .04 * pi * nwo.light_emitter_radius ** 2 / .95
                       * lighting.h2_half_life(reference, nwo.light_half_life))
        gains = (strength, inputs.get('Primary Scale', 1.), inputs.get('Secondary Scale', 1.))
        if not any(isinstance(value, bpy.types.NodeSocket) for value in (color, gobo, *gains)):
            power = nwo.light_intensity * nwo.light_lightmap_scale
            for value in gains:
                power *= value
            # The original Object Attribute named "color" reads viewport
            # object color before falling back to the light datablock color.
            if ob is None:
                ob = next((item for item in bpy.data.objects if item.type == 'LIGHT' and item.data == data), None)
            attribute_color = tuple(ob.color[:3]) if ob is not None else tuple(data.color)
            decoded = tuple(utils.linear_to_srgb(max(0., a * b * c)) ** 2.2 * power
                            for a, b, c in zip(color, gobo, attribute_color))
            curved = lighting.h2_color_curve(decoded)
            color = tuple(a / b if b > 0 else 0 for a, b in zip(curved, attribute_color)) + (1.,)
            strength, gobo, baked_gain = 1., (1, 1, 1, 1), True
        else:
            data.energy *= nwo.light_intensity * nwo.light_lightmap_scale
    elif game in {'halo3', 'halo3odst'}:
        if model == 'H3_DYNAMIC':
            reference = min(reference, units)
            distance = reference / units
            radius = nwo.light_far_attenuation_end / units
            native_cutoff = (radius if radius > 0 else 5.) * units
            factor = distance ** 2 * lighting.h3_dynamic_attenuation(distance, radius, nwo.light_distance_diffusion)
            data.energy = nwo.light_intensity * 4 * pi * units ** 2 * factor
        else:
            reference = min(reference, units)
            if nwo.light_use_near_attenuation:
                reference = max(reference, nwo.light_near_attenuation_end)
            data.energy = lighting.h3_baked_energy(nwo.light_intensity, kind, units)
            if nwo.light_use_far_attenuation:
                data.energy *= lighting.linear_window(reference, nwo.light_far_attenuation_start,
                                                     nwo.light_far_attenuation_end)
            if nwo.light_use_near_attenuation:
                data.energy *= 1 - lighting.linear_window(reference, nwo.light_near_attenuation_start,
                                                         nwo.light_near_attenuation_end)
    elif is_h2_runtime:
        specular = inputs.get('H2 Specular Contribution', 0.) == 1.
        size_input = node.inputs['H2 Size']
        cutoff = node.inputs['H2 Cutoff'].default_value
        size = (nwo.light_far_attenuation_end / cutoff if size_input.is_linked and cutoff > 0
                else size_input.default_value)
        projection = node.node_tree.get('foundry_h2_projection_type', 0)
        radius = node.inputs['H2 Cutoff' if projection else
                             'H2 Specular Radius' if specular else 'H2 Diffuse Radius'].default_value
        native_cutoff = max(0., radius * size)
        start = nwo.light_far_attenuation_start
        reference = max(start if 0 < start < native_cutoff else native_cutoff * .5, 1e-6)
        color = inputs['H2 Specular' if specular else 'H2 Diffuse']
        strength = inputs['H2 Brightness']
        # Keep the game's brightness clamp and animated brightness input live.
        strength = _math(tree, 'MULTIPLY', strength, 2.)
        strength = _math(tree, 'MAXIMUM', strength, 0.)
        strength = _math(tree, 'MINIMUM', strength, 4.)
        strength = _math(tree, 'MULTIPLY', strength, .25)
        strength = _math(tree, 'MULTIPLY', strength, _math(tree, 'GREATER_THAN', inputs['H2 Size'], 0.))
        data.energy *= reference ** 2 * lighting.linear_window(
            reference, start, native_cutoff) ** 2 if native_cutoff > 0 else 0
    elif game in {'halo4', 'halo2a'} and nwo.light_physically_correct:
        cutoff = (nwo.light_far_attenuation_end if nwo.light_use_authored_attenuation and not h4_baked
                  else (abs(data.energy) / (4 * pi * .05)) ** .5)
        reference = min(units, cutoff * .5)
        native_cutoff = cutoff
        factor = max(0., 1 - reference / max(cutoff, 1e-8))
        if h4_baked:
            factor = min(factor, 128 * (reference / units) ** 2)
        data.energy *= factor
    else:
        exponent = 3 if h4_baked or (game in {'halo4', 'halo2a'} and not nwo.light_screenspace) else 2
        window = lighting.linear_window(reference, nwo.light_far_attenuation_start, nwo.light_far_attenuation_end)
        if game not in {'halo4', 'halo2a'} and nwo.light_far_attenuation_end <= 0:
            window = 1.
        scale = utils.get_import_scale(bpy.context)
        data.energy *= .5 * nwo.light_intensity * reference ** 2 * window ** exponent
        if game in {'halo4', 'halo2a'}:
            data.energy /= scale ** 2
    # Keep the authored range for native engines that support it. Shader
    # recognition, rather than this range flag, distinguishes preview modes.
    data.use_custom_distance = data.type != 'SUN' and nwo.light_use_far_attenuation and native_cutoff > 0
    if data.use_custom_distance:
        data.cutoff_distance = native_cutoff
    data['foundry_light_match_distance'] = reference
    output = next(n for n in tree.nodes if n.type == 'OUTPUT_LIGHT' and n.is_active_output)
    emission = tree.nodes.new('ShaderNodeEmission')
    if isinstance(gobo, bpy.types.NodeSocket) or tuple(gobo)[:3] != (1, 1, 1):
        mix = tree.nodes.new('ShaderNodeVectorMath')
        mix.operation = 'MULTIPLY'
        connect(tree, color, mix.inputs[0])
        connect(tree, gobo, mix.inputs[1])
        color = mix.outputs[0]
    connect(tree, color, emission.inputs['Color'])
    if not is_h2_runtime and not baked_gain:
        for name in ('Primary Scale', 'Secondary Scale'):
            value = inputs.get(name, 1.)
            if isinstance(value, bpy.types.NodeSocket) or value != 1:
                strength = _math(tree, 'MULTIPLY', strength, value)
    connect(tree, strength, emission.inputs['Strength'])
    tree.links.new(emission.outputs[0], output.inputs[0])
    tree.nodes.remove(node)
    # Remove unused readers and falloff helpers, retaining only the input graph.
    keep, pending = set(), [output]
    while pending:
        current = pending.pop()
        if current in keep:
            continue
        keep.add(current)
        pending.extend(link.from_node for socket in current.inputs for link in socket.links)
    for current in tuple(tree.nodes):
        if current not in keep:
            tree.nodes.remove(current)
    utils.arrange(tree)


def _cache_key(data, ob):
    # These properties change the original shader per object, even when light
    # datablocks are shared. Their native approximations need separate copies.
    return (data, tuple(ob.color) if data.nwo.light_preview_model == 'H2_BAKED' else None,
            bool(ob.nwo.light_preview_dynamic))


def switch_lights(objects, halo):
    """Cache both complete datablocks on objects so switching also survives save."""
    from .. import utils
    objects = list(objects)
    primary = [ob for ob in objects if ob.type == 'LIGHT' and not ob.get('foundry_h2_preview_companion')
               and not ob.get('foundry_area_light_source_object')]
    primary_set, helpers = set(primary), []
    target_key, source_key = (HALO_DATA, BLENDER_DATA) if halo else (BLENDER_DATA, HALO_DATA)
    targets = {}
    # Reuse alternates when another selected/scene object shares the source.
    for ob in bpy.data.objects:
        if ob.type == 'LIGHT':
            if ob.get('foundry_h2_preview_companion') and ob.parent in primary_set:
                helpers.append(ob)
            source, target = ob.get(source_key), ob.get(target_key)
            if isinstance(source, bpy.types.Light) and isinstance(target, bpy.types.Light):
                targets[_cache_key(source, ob)] = target
    converted, skipped = 0, 0
    for ob in primary + helpers:
        if not ob.is_editable:
            skipped += int(ob in primary_set)
            continue
        source = ob.data
        if (halo_node(source) is not None) == halo:
            continue
        key = _cache_key(source, ob)
        target = targets.get(key)
        if target is None:
            target = source.copy()
            target.name = source.name + (' (Halo)' if halo else ' (Blender)')
            if halo:
                if target.type == 'AREA':
                    radius = target.size * .5
                    target.type = 'POINT'
                    target = target.type_recast()
                    target.shadow_soft_size = radius
                utils.make_halo_light(target, intensity_from_power=True)
            else:
                utils.make_blender_light(target, ob=ob)
                # Paired H2 helpers are converted along with their primary.
                if source.get('foundry_h2_specular_light') is not None:
                    target.specular_factor = source.specular_factor
            if (halo_node(target) is not None) != halo:
                bpy.data.lights.remove(target)
                skipped += int(ob in primary_set)
                continue
            targets[key] = target
        ob[source_key] = source
        ob[target_key] = target
        ob.data = target
        converted += int(ob in primary_set)
    return converted, skipped
