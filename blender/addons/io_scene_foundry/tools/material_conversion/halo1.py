"""CE model/environment packing and static transparent surfaces."""
from dataclasses import replace

from ... import utils
from ...bitmap_usage import H1_BASE_ALPHA, H1_BITMAP_PACKING, H1_CUTOUT_BUMP, H1_MULTIPURPOSE
from ...rendering.halo1_preview import CUTOUT_PACKING, ENVIRONMENT_PACKING, PREVIEW_SOURCE
from ...tags.halo1_animation import PLASMA_GROUP
from ..material_bitmap_mapping import _uv_transform, texture_is_uniform, texture_sources
from .model import (LINEAR_SOURCES, MATERIAL_GAMES, MaterialDescription, ConversionPlan, Diagnostic,
                    Expression, TextureSample, UnsupportedMaterial, expression as expr)
from .common import (Inputs, WHITE, BLACK, NORMAL, NEUTRAL_DETAIL, name, mul, mix, channel,
                     lighting_note, new_group, set_value, bind, bake_note, combined_normal, scalar)


OBJECT_CHANGE_COLORS = ('Primary Color', 'Secondary Color', 'Tertiary Color', 'Quaternary Color')


def recognizes(source):
    return source.type == 'GROUP' and source.node_tree is not None and name(source).startswith('foundry_h1.')


def animated_ripples(source):
    """Identify the time-dependent normal built by halo1_transparent_io.setup_ripples."""
    port = source.inputs.get('ripples maps')
    if port is None or not port.is_linked:
        return False
    node = port.links[0].from_node
    return node.type == 'VECT_MATH' and node.operation == 'SCALE' and node.label == 'Encoded ripple normal'


def prepare_permutations(material, builder):
    """Use the imported material permutation for static surface fallback only."""
    from ...constants import FORCED_SHADER_PERMUTATION
    from ..shader_nodes import connected_nodes

    tree = builder.tree
    if not tree.animation_data:
        return
    index = max(0, int(material.get('halo1_shader_permutation', 0)))
    for node in connected_nodes(tree):
        if node.type not in {'TEX_IMAGE', 'TEX_ENVIRONMENT'} or not node.image or node.image.source != 'SEQUENCE':
            continue
        image = node.image
        if image.is_dirty or image.packed_file or not image.get('foundry_source_bitmap_path'):
            continue
        # Only the CE importer's object permutation driver is understood.
        # Leave user animation, counters and other sequence drivers alone.
        curves = [f for f in tree.animation_data.drivers if f.data_path.startswith(node.path_from_id())]
        if len(curves) != 1 or curves[0].data_path != node.image_user.path_from_id('frame_offset'):
            continue
        driver = curves[0].driver
        variables = driver.variables
        count = node.image_user.frame_duration
        expected = f'min(max(floor(v0),0),{count - 1})+1-min(max(floor(frame),0),{count})'
        if (driver.type != 'SCRIPTED' or driver.expression.replace(' ', '') != expected
                or len(variables) != 1 or variables[0].type != 'SINGLE_PROP'
                or variables[0].targets[0].data_path != f'["{FORCED_SHADER_PERMUTATION}"]'):
            continue
        frame = min(index, count - 1)
        if not builder.static_frame(node, frame):
            continue
        builder.diagnostics.append(Diagnostic('ce_permutation',
            f'{image.name} uses static permutation {frame}. Per-object bitmap switching is omitted'))


def model_channels(packed, alpha, xbox):
    """Return auxiliary, illumination, reflection and change in CE PC order."""
    red, illumination, blue = (channel(packed, c) for c in range(3))
    if xbox:
        return alpha, illumination, red, blue
    return red, illumination, blue, alpha


def _model_maps(i, d, base, encode):
    auxiliary, illumination, reflection, change = model_channels(
        i.get('Multipurpose Map', (1., 0., 1., 1.)), i.get('Multipurpose Map Alpha', 0.),
        i.constant('Multipurpose Map Uses OG Xbox Channel Order', False))
    d.specular_mask = reflection
    color = i.get('Primary Change Color', WHITE)
    if _object_color_attribute(color):
        # The single CE input can be driven by any object color. The bitmap
        # channel, not the preview link, selects that color in exported tags.
        slot = OBJECT_CHANGE_COLORS.index(color.node.attribute_name)
        weights = [0.] * 4
        weights[slot] = change
        d.extensions['change_color'] = dict(
            mode='two_change_color' if slot < 2 else 'four_change_color', count=slot + 1,
            mask=expr('COMBINE', *weights[:3]), alpha=weights[3],
            colors=tuple(color if n == slot else WHITE for n in range(4)))
    elif color != WHITE:
        base = mul(base, mix(WHITE, encode(color), change))

    lower = i.get('Animation Color Lower Bound', BLACK)
    upper = i.get('Animation Color Upper Bound', BLACK)
    factor = i.get('Animation Color Bound Factor', 0.)
    function = i.constant('Animation Function', 'one')
    if function == 'zero':
        factor = 0.
    source = i.get('Self-Illumination Color Source', 'none')
    if source in ('a', 'b', 'c', 'd') or _object_color_attribute(source):
        lower, upper = BLACK, WHITE
        d.diagnostics.append(Diagnostic('ce_illumination_color',
            'The self-illumination mask uses white in place of its per-object tint'))
    if isinstance(factor, (float, int)) and isinstance(lower, tuple) and isinstance(upper, tuple):
        tint = tuple(a + (b - a) * factor for a, b in zip(lower, upper))
        if any(tint[:3]) and illumination != 0.:
            d.extensions['emission_mask'] = illumination, tint
            d.emission = mul(illumination, tint)
    else:
        d.emission = mul(illumination, mix(lower, upper, factor))
    if d.emission is not None and function not in {'zero', 'one'}:
        d.diagnostics.append(Diagnostic('ce_animation', 'Model illumination uses the static animation bound factor'))

    mask_name = i.constant('Detail Mask', 'none')
    mask = {'none': 1., 'reflection mask': reflection, 'self-illumination mask': illumination,
            'change-color mask': change, 'multipurpose map alpha': auxiliary}.get(mask_name.removesuffix(' inverse'))
    if mask is None:
        raise UnsupportedMaterial(f'Unknown CE detail mask {mask_name}')
    if mask_name.endswith(' inverse'):
        mask = expr('SUBTRACT', 1., mask)
    return base, mask


def _opaque_alpha(alpha, texture_overrides):
    if isinstance(alpha, (int, float)):
        return alpha >= 1.
    if not hasattr(alpha, 'is_output') or alpha.name != 'Alpha' or alpha.node.type != 'TEX_IMAGE':
        return False
    node = texture_overrides.get(alpha.node, alpha.node) if texture_overrides else alpha.node
    if (node.extension == 'CLIP' or not node.image or node.image.source not in {'FILE', 'GENERATED'}
            or not len(node.image.pixels)):
        return False
    import numpy as np
    pixels = np.empty(len(node.image.pixels), dtype=np.float32)
    node.image.pixels.foreach_get(pixels)
    return bool(np.all(pixels[3::4] >= 1.))


def _bump_mask(rgb, d):
    # CE can tint highlights with an RGB bitmap. The shared destination
    # mask is scalar. Equal channels survive the reduction unchanged.
    d.diagnostics.append(Diagnostic('ce_bump_mask', 'Bump RGB is averaged into a scalar specular and reflection mask'))
    return expr('DIVIDE', expr('ADD', expr('ADD', channel(rgb), channel(rgb, 1)), channel(rgb, 2)), 3.)


def _environment_mask(i, d, alpha):
    source = i.source
    bump_is_mask = i.constant('Bump Map Is Specular Mask', False)
    packing = source.get(ENVIRONMENT_PACKING) or source.node_tree.get(ENVIRONMENT_PACKING)
    if bump_is_mask and (packing or source.node_tree.get(PREVIEW_SOURCE) or source.get('foundry_source_game') == 'halo1'):
        # Older Foundry conversions packed a normal and specular alpha together.
        return i.get('Bump Map Alpha', alpha)
    if d.alpha_test:
        d.opacity = i.get('Bump Map Alpha', alpha)
    primary = i.get('Primary Detail Map Alpha', 1.)
    secondary = i.get('Secondary Detail Map Alpha', 1.)
    blend = i.constant('Blend Type', 'normal')
    mask = alpha
    if blend in {'normal', 'blended'}:
        factor = secondary if blend == 'normal' else alpha
        mask = expr('ADD', secondary, expr('MULTIPLY', expr('SUBTRACT', primary, secondary), factor))
        if blend == 'normal':
            mask = expr('MULTIPLY', alpha, mask)
    mask = expr('MULTIPLY', mask, i.get('Micro Detail Map Alpha', 1.))
    if bump_is_mask:
        d.normal = NORMAL
        mask = expr('MULTIPLY', mask, _bump_mask(i.get('Bump Map', WHITE), d))
    return mask


def plasma_nodes(source):
    """Recognize only the waveform pair created by the CE environment importer."""
    port = source.inputs.get('Plasma Self-Illumination Activation Level')
    if port is None or not port.is_linked:
        return None
    pulse = port.links[0].from_node
    if pulse.type != 'GROUP' or not pulse.node_tree or name(pulse) != PLASMA_GROUP:
        return None
    animation = pulse.inputs['Animation']
    if animation.is_linked:
        wave = animation.links[0].from_node
        if (wave.type == 'GROUP' and wave.node_tree and name(wave) == 'foundry_h1.tag_animation'
                and wave.name == source.get('h1_plasma_animation_node')):
            return pulse, wave


def _plasma_activation(pulse, wave):
    # Same thresholded pulse as halo1_animation.build_plasma_group. For
    # nonnegative samples the selected intermediate is 0.5 - |wave - alpha|.
    value = 0. if Inputs(wave).constant('Animation Function') == 'zero' else 1.
    alpha = Inputs(pulse).get('Map Alpha')
    distance = expr('MAXIMUM', expr('SUBTRACT', value, alpha), expr('SUBTRACT', alpha, value))
    delta = expr('SUBTRACT', .5, distance)
    scaled = expr('MINIMUM', 1., expr('MULTIPLY', 4., expr('MULTIPLY', delta, delta)))
    biased = expr('SUBTRACT', expr('MULTIPLY', 2., expr('POWER', scaled, 2.)), 1.)
    return expr('POWER', expr('MAXIMUM', 0., biased), 2.)


def _environment_emission(i, d):
    masks = i.get('Self-Illumination Map', WHITE)
    plasma = plasma_nodes(i.source)
    for index, layer in enumerate(('Primary', 'Secondary', 'Plasma')):
        off, on = i.get(layer + ' Off Color', BLACK), i.get(layer + ' On Color', BLACK)
        if off == BLACK and on == BLACK:
            continue
        activation = i.get(layer + ' Self-Illumination Activation Level', 0.)
        function = i.constant(layer + ' Animation Function', 'one')
        if function == 'zero':
            activation = 0.
        elif function != 'one':
            d.diagnostics.append(Diagnostic('ce_animation', f'{layer} illumination uses a static activation level'))
        if layer == 'Plasma':
            if plasma:
                activation = _plasma_activation(*plasma)
            tint = expr('ADD_COLOR', off, mul(on, activation))
        else:
            tint = mix(off, on, activation)
        emission = mul(tint, channel(masks, index))
        d.emission = emission if d.emission is None else expr('ADD_COLOR', d.emission, emission)


def read(material, source, *, source_game='halo1', texture_overrides=None):
    i = Inputs(source)
    family = name(source).split('.', 1)[-1]
    if family == 'shader_transparent_glass':
        d = MaterialDescription('halo1', name(source), family='glass', blend_mode='alpha_blend')
        d.base_color = mul(mul(i.get('diffuse map', WHITE), i.get('diffuse detail map', NEUTRAL_DETAIL)), 2. ** 2.2)
        d.two_sided = bool(i.constant('two sided', False))
        d.alpha_test = bool(i.constant('alpha tested', False))
        d.opacity = expr('MULTIPLY', i.get('diffuse map alpha', .5), i.get('diffuse detail map alpha', 1.))
        if i.constant('bump map is specular mask', False):
            d.specular_mask = d.reflection_mask = _bump_mask(i.get('bump map', WHITE), d)
        else:
            d.normal = i.get('bump map', NORMAL)
        d.specular_color = i.constant('perpendicular tint color', WHITE)
        d.glancing_specular_color = i.constant('parallel tint color', d.specular_color)
        if i.linked('reflection map'):
            d.reflection = i.get('reflection map')
        d.reflection_color = d.specular_color
        d.reflection_intensity = float(i.constant('perpendicular brightness', 1.))
        lighting_note(d)
        return d
    if family not in {'shader_model', 'shader_environment'}:
        raise UnsupportedMaterial(f'CE {family} needs a specialised mapping')
    model = family == 'shader_model'
    d = MaterialDescription('halo1', name(source), two_sided=bool(i.constant('Two-Sided', False)))
    # Legacy shaders mix sampled detail and change color in encoded space.
    # Only RGB crosses this boundary. Masks, alpha and normals stay raw.
    encoded = source.node_tree.get('h1_legacy_rgb_arithmetic')
    def encode(value):
        return expr('GAMMA', value, 1. / 2.2) if encoded else value

    base = encode(i.get('Base Map', WHITE))
    alpha = i.get('Base Map Alpha', 1.)
    d.alpha_test = not i.constant('Not Alpha-Tested', True) if model else bool(i.constant('Alpha Tested', False))
    d.opacity = alpha
    d.blend_mode = 'alpha_blend' if i.constant('Alpha-Blended Decal', False) else 'opaque'
    if d.blend_mode == 'alpha_blend':
        d.alpha_test = False
    d.normal = i.get('Bump Map', NORMAL) if i.constant('Bump Strength', 0.) else NORMAL
    d.specular_color = i.constant(('Perpendicular Tint Color', 'Perpendicular Color'), WHITE)
    d.glancing_specular_color = i.constant(('Parallel Tint Color', 'Parallel Color'), d.specular_color)
    d.specular_intensity = float(i.constant('Brightness', 1. if model else 0.))
    if model:
        base, mask = _model_maps(i, d, base, encode)
        details = [(encode(i.get('Detail Map', NEUTRAL_DETAIL)), i.constant('Detail Function', 'double/biased multiply'), mask)]
        if i.constant('Detail After Reflections', False) and i.linked('Detail Map') and i.linked('Reflection Cube Map'):
            d.diagnostics.append(Diagnostic('ce_detail', 'Detail is baked into albedo before the cubemap reflection'))
    else:
        d.specular_mask = _environment_mask(i, d, alpha)
        detail = encode(i.get('Primary Detail Map', NEUTRAL_DETAIL if encoded else (.5, .5, .5, 1.)))
        if i.linked('Secondary Detail Map'):
            weight = i.get('Secondary Detail Map Alpha', 1.) if i.constant('Blend Type', 'normal') == 'normal' else alpha
            detail = mix(encode(i.get('Secondary Detail Map')), detail, weight)
        details = [(detail, i.constant('Detail Map Function', 'double/biased multiply'), 1.)]
        if i.linked('Micro Detail Map'):
            details.append((encode(i.get('Micro Detail Map')), i.constant('Micro Detail Map Function', 'double/biased multiply'), 1.))
        _environment_emission(i, d)
    for stage, (detail, mode, mask) in enumerate(details):
        if mode == 'double/biased multiply':
            composed = mul(mul(base, detail), 2. if encoded or not model else 2. ** 2.2)
        elif mode == 'multiply':
            composed = mul(base, detail)
        elif mode == 'double/biased add':
            # The environment's micro stage swaps the texture/register inputs.
            texture, register = (detail, base) if stage else (base, detail)
            composed = expr('SUBTRACT_COLOR', expr('ADD_COLOR', texture, mul(register, 2.)), 1.)
        else:
            raise UnsupportedMaterial(f'CE detail function {mode} has no mapping')
        base = composed if mask == 1. else mix(base, composed, mask)
    if encoded:
        base = expr('GAMMA', base, 2.2)
    d.base_color = base
    change = d.extensions.get('change_color')
    if change:
        change['base'] = base
    if d.emission is not None and (model or not (source.get(ENVIRONMENT_PACKING) or source.node_tree.get(PREVIEW_SOURCE))):
        # Native CE glow modulates the textured surface. Converted environment
        # groups explicitly bypass this stage because their glow is pre-baked.
        if encoded and not model:
            d.emission = expr('GAMMA', d.emission, 2.2)
        d.extensions['emission_from_base'] = d.emission
        d.emission = mul(base, d.emission)
    if i.linked('Reflection Cube Map'):
        d.reflection = i.get('Reflection Cube Map')
        d.reflection_mask = d.specular_mask
        d.reflection_color = d.specular_color
        d.reflection_intensity = float(i.constant('Perpendicular Brightness', 1.))
    if (model and d.alpha_test and (change or (d.emission is not None and d.reflection is not None))
            and _opaque_alpha(alpha, texture_overrides)):
        # Many stock model tags leave testing enabled with fully opaque
        # coverage. A clip template would needlessly displace other maps.
        d.alpha_test = False
        d.diagnostics.append(Diagnostic('ce_opaque', 'Fully opaque base alpha needs no cutout pass', 'info'))
    lighting_note(d)
    return d


def _black_albedo(value):
    """A constant black factor suppresses CE glow even when source alpha is nonzero."""
    if isinstance(value, Expression) and value.operation == 'MULTIPLY_COLOR':
        return any(_black_albedo(v) for v in value.arguments)
    if isinstance(value, tuple):
        return not any(value[:3])
    return isinstance(value, (int, float)) and value == 0.


def _uv_sets(signal):
    """Inspect UVs before building nodes or copying compiled material images."""
    if isinstance(signal, TextureSample):
        return {signal.uv_map}
    if isinstance(signal, Expression):
        return set().union(*(_uv_sets(arg) for arg in signal.arguments))
    return {_uv_transform(node)[0] for node in texture_sources(signal)}


def classic_surface(d, notes):
    """Adapt H4 and H2A unlit colors and adjustable clip tests to CE and H2."""
    if d.source_game not in MATERIAL_GAMES:
        return d
    d = replace(d, extensions=d.extensions.copy())
    ext = d.extensions
    if 'detail_normal' in ext and len(_uv_sets(d.normal) | _uv_sets(ext['detail_normal'])) > 1:
        ext.pop('detail_normal')
        notes.append(Diagnostic('h4_normal_uv',
            'Kept the base normal. Combining normals on different UV sets requires a mesh bake'))
    if ('h4_spec_without_detail' in ext and 'h4_albedo' in ext
            and len(set().union(*map(_uv_sets, ext['h4_albedo']))) > 1):
        # The detail shader multiplies its highlight by both alpha channels. Keep the
        # original color alpha here before any clip-threshold adjustment.
        d.specular_mask = expr('MULTIPLY', ext['h4_spec_without_detail'], d.opacity)
        ext['classic_detail_mask'] = ext['h4_detail_mask']
        notes.append(Diagnostic('h4_detail_uv',
            'The preview keeps separate detail UVs. Classic shaders use base UVs in game and need a mesh bake for a different layout'))
    if d.family == 'unlit':
        # The constant shader adds unlit diffuse and self-illumination.
        # The classic unlit passes read a single RGB texture.
        d.emission = d.base_color if d.emission is None else expr('ADD_COLOR', d.base_color, d.emission)
        ext.pop('emission_rgb', None)  # The original tint scales only self-illumination.
    if not d.alpha_test or d.blend_mode == 'additive':
        return d
    gate = expr('SUBTRACT', 1., expr('LESS_THAN', d.opacity, d.alpha_threshold))
    if d.blend_mode != 'opaque':
        notes.append(Diagnostic('clip_blend', 'Combined the cutout and continuous opacity in the base alpha'))
        return replace(d, alpha_test=False, opacity=expr('MULTIPLY', d.opacity, gate))
    if abs(d.alpha_threshold - .5) > 1e-5:
        notes.append(Diagnostic('alpha_threshold', 'Baked the source clip threshold into the cutout mask'))
        return replace(d, opacity=gate, alpha_threshold=.5)
    return d


def classic_masks(plan, builder, *, detail_alpha=False):
    """Only some H2 templates multiply base and detail alpha at runtime."""
    d = plan.description
    factor = d.extensions.get('classic_detail_mask', 1.)
    if factor == 1. or detail_alpha:
        return d.specular_mask, factor
    gain = scalar(builder, factor, plan, 'Secondary UV detail specular gain')
    return expr('MULTIPLY', d.specular_mask, gain), 1.


def plan(description, project=None, *, target_game='halo1'):
    notes = list(description.diagnostics)
    description = classic_surface(description, notes)
    linear_source = description.source_game in LINEAR_SOURCES
    if 'reach_cutout' in description.extensions:
        description = replace(description, alpha_test=False)
        notes.append(Diagnostic('clip_blend', 'CE combines the cutout and continuous opacity in the base alpha'))
    additive_material = description.source_game in MATERIAL_GAMES and description.blend_mode == 'additive'
    if (linear_source and description.family == 'surface' and description.reflection is None
            and (additive_material or (description.emission is not None and description.specular_intensity == 0.))
            and not description.extensions.get('change_color', {}).get('runtime_slots')):
        if description.blend_mode == 'additive':
            # A model's alpha blend can hide a whole additive surface when
            # its base alpha stores an unrelated specular mask. Keep the
            # independently sampled RGB terms in a Chicago additive pass.
            emission = description.emission
            if emission is None:
                emission = description.base_color
                notes.append(Diagnostic('ce_additive', 'CE approximates additive diffuse color with fixed unit lighting'))
            elif not _black_albedo(description.base_color):
                emission = expr('ADD_COLOR', description.base_color, emission)
                notes.append(Diagnostic('ce_additive', 'CE combines emission with diffuse color under fixed unit lighting'))
            if description.specular_intensity:
                notes.append(Diagnostic('ce_additive_specular', 'The CE additive pass omits tangent normals and specular lighting'))
            description = replace(description, family='unlit', emission=emission)
        elif not description.alpha_test and _black_albedo(description.base_color):
            # A CE model's multipurpose G multiplies that black base.
            description = replace(description, family='unlit')
    needs_model = additive_material and (description.reflection is not None
                                         or description.extensions.get('change_color', {}).get('runtime_slots'))
    if (not needs_model and (linear_source or description.source_game == 'halo2') and description.family == 'unlit'
            and description.blend_mode == 'additive' and description.emission is not None):
        return ConversionPlan('halo1', 'foundry_h1.shader_transparent_chicago', description, notes)
    if additive_material:
        # The model/glass fallback needs explicit coverage. Additive color
        # ignores arbitrary alpha values outside the source clip test.
        coverage = (expr('SUBTRACT', 1., expr('LESS_THAN', description.opacity, description.alpha_threshold))
                    if description.alpha_test else 1.)
        description = replace(description, opacity=coverage, alpha_threshold=.5)
    template = 'foundry_h1.shader_model' if description.blend_mode != 'opaque' else 'foundry_h1.shader_environment'
    change = description.extensions.get('change_color')
    if linear_source and change and not change.get('runtime_slots'):
        # The fixed colors are in the base image. Keep the environment
        # shader's normal map when there is no object color left to bind.
        change = None
    if change and 'change_color' in change['mode'] and utils.get_scene_props().asset_type != 'scenario':
        template = 'foundry_h1.shader_model'
    elif (linear_source or description.source_game == 'halo2') and change and change.get('runtime_slots'):
        notes.append(Diagnostic('ce_change_color',
            'CE scenario environment shaders have no object change color. Fixed tints remain in the base map'))
    if description.family == 'glass' and description.emission is None:
        template = 'foundry_h1.shader_transparent_glass'
    if description.blend_mode not in {'opaque', 'alpha_blend'}:
        notes.append(Diagnostic('ce_blending', 'CE model conversion approximates this blend mode with alpha blending'))
    notes.append(Diagnostic('ce_lighting', 'CE specular sharpness and Fresnel use its fixed model/environment shader response'))
    return ConversionPlan('halo1', template, description, notes)


def _object_color_attribute(socket):
    return (hasattr(socket, 'is_output') and socket.name == 'Color' and socket.node.type == 'ATTRIBUTE'
            and socket.node.attribute_type == 'INSTANCER' and socket.node.attribute_name in OBJECT_CHANGE_COLORS)


def _object_color(socket):
    if _object_color_attribute(socket):
        return True
    if not hasattr(socket, 'is_output') or socket.node.type != 'MIX':
        return False
    node = socket.node
    if node.data_type != 'RGBA' or node.blend_type != 'MIX':
        return False
    # The Halo 2 importer uses attribute alpha to select white for uncolored objects.
    factor, default, color = node.inputs[0], node.inputs[6], node.inputs[7]
    if not factor.is_linked or default.is_linked or tuple(default.default_value) != WHITE or not color.is_linked:
        return False
    weight, tint = factor.links[0].from_socket, color.links[0].from_socket
    return _object_color_attribute(tint) and weight.node == tint.node and weight.name == 'Alpha'


def _model_change_color(description, plan, builder):
    change = description.extensions.get('change_color')
    if not change:
        return description.base_color, 0., None
    mask = channel(change['mask'])
    if (description.source_game in LINEAR_SOURCES or description.source_game == 'halo2') and 'runtime_slots' in change:
        # The reader has already baked the constant tints. CE can bind
        # any one of the four object attributes, including B, C or D.
        slots = change['runtime_slots']
        if not slots:
            return description.base_color, mask, None
        if len(slots) > 1:
            # Imported groups can wire every attribute even if only one
            # of the corresponding regions has nonzero coverage.
            rgb, alpha, *_ = builder.baker.evaluate(builder.signal(change['mask']),
                                                    builder.signal(change['alpha']), resample=True)
            active = [slot for slot in slots if (alpha if slot == 3 else rgb[:, slot]).max() > 0.]
            if active:
                slots = active
        slot = slots[0]
        if len(slots) > 1:
            omitted = ', '.join(OBJECT_CHANGE_COLORS[n] for n in slots[1:])
            plan.diagnostics.append(Diagnostic('ce_change_color',
                f'CE models support one object tint. Retained {OBJECT_CHANGE_COLORS[slot]} and omitted {omitted}'))
        mask = change['alpha'] if slot == 3 else channel(change['mask'], slot)
        return description.base_color, mask, change['colors'][slot]
    if 'change_color' not in change['mode'] or not _object_color(change['colors'][0]):
        # A constant tint has no native tag control. Keep its appearance in the base map.
        plan.diagnostics.append(Diagnostic('ce_change_color',
            'The primary mask is stored in multipurpose alpha and the fixed change colors are baked into the base map'))
        return description.base_color, mask, None
    primary, *other_colors = change['colors']
    count = change.get('count', 2 if change['mode'] == 'two_change_color' else 4)
    other_colors = other_colors[:count - 1]
    if other_colors:
        plan.diagnostics.append(Diagnostic('ce_change_color',
            'CE uses one runtime change-color source. Other runtime colors are omitted and static tints are baked'))
    tint = WHITE
    for index, color in enumerate(other_colors, 1):
        if _object_color(color):
            continue
        weight = change['alpha'] if index == 3 else channel(change['mask'], index)
        if change.get('multiply_layers'):
            tint = mul(tint, mix(WHITE, color, weight))
        else:
            tint = mix(tint, color, weight)
            mask = expr('MULTIPLY', mask, expr('SUBTRACT', 1., weight))
    return mul(change['base'], tint), mask, primary


def bake_aligned_maps(baker, base, base_alpha, packed, packed_alpha, *, cutout=False):
    """Bake both maps on the UV scale the CE tag can actually express."""
    sources = texture_sources(base, base_alpha, packed, packed_alpha)
    anchor = next(iter(sources), None)
    scale = (1., 1.)
    if anchor is not None:
        mappings = {node: _uv_transform(node) for node in sources}
        if len({uv for uv, _ in mappings.values()}) > 1:
            anchor = next((node for node in mappings if not texture_is_uniform(node)), anchor)
        # Retain the base tiling when every source repeats within that tile.
        # Otherwise bake the full UV tile so a slower mask cannot repeat too early.
        preferred = (1., 1.) if cutout else tuple(abs(float(v)) or 1. for v in mappings[anchor][1].diagonal()[:2])
        periods = [(matrix.diagonal()[:2], node.extension) for node, (_, matrix) in mappings.items()
                   if node == anchor or not texture_is_uniform(node)]
        scales = []
        for axis, tiling in enumerate(preferred):
            repeats = [abs(uv[axis]) / (2. if wrap == 'MIRROR' else 1.) for uv, wrap in periods]
            if any(abs(value / tiling - round(value / tiling)) > 1e-6 for value in repeats):
                tiling = 1.
            if (any(abs(value / tiling - round(value / tiling)) > 1e-6 for value in repeats)
                    or any(wrap not in {'REPEAT', 'MIRROR'} for _, wrap in periods)):
                baker.notes.add('CE repeating textures approximate source UV sampling outside the baked tile')
            scales.append(tiling)
        scale = tuple(scales)
    reference = sources.get(anchor)
    base_map = baker.bake(base, 'Base Map', base_alpha, color=True, usage='Diffuse Map', resample=True,
                          reference=reference, uv_scale=scale)
    base_map.image[H1_BITMAP_PACKING] = H1_BASE_ALPHA
    name, usage, packing = ('Bump Map Cutout', 'vector map', H1_CUTOUT_BUMP) if cutout else (
        'Multipurpose Map', 'Material Map', H1_MULTIPURPOSE)
    packed_map = baker.bake(packed, name, packed_alpha, usage=usage, resample=True,
                            reference=reference, uv_scale=scale)
    packed_map.image[H1_BITMAP_PACKING] = packing
    return base_map, packed_map


def _bind_ce_map(builder, target, key, value, alpha=1., *, color=False, usage='Material Map', alpha_name=None):
    """Bake transforms which the native CE tag cannot store."""
    rgb, opacity = builder.signal(value), builder.signal(alpha)
    sources = texture_sources(rgb, opacity)
    # Environment detail, bump and illumination maps expose a single
    # uniform scale. Model detail has U and V scales. The environment
    # base and transparent maps use UV0.
    allow_scale = key in {'Bump Map', 'Self-Illumination Map', 'Primary Detail Map', 'Detail Map'}
    common_scale = None
    for node in sources:
        _, matrix = _uv_transform(node)
        sx, sy = matrix[0, 0], matrix[1, 1]
        if any(n & (n - 1) for n in node.image.size):
            break
        if texture_is_uniform(node):
            continue
        if (node.extension != 'REPEAT' or matrix[0, 2] or matrix[1, 2] or min(sx, sy) <= 0.
                or (sx != sy and key != 'Detail Map') or (not allow_scale and sx != 1.)
                or (common_scale is not None and common_scale != (sx, sy))):
            break
        common_scale = sx, sy
    else:
        return bind(builder, target, key, rgb, opacity, color=color, usage=usage, alpha_name=alpha_name)
    if any(node.extension != 'REPEAT' or any(abs(s - round(s)) > 1e-6 for s in _uv_transform(node)[1].diagonal()[:2])
           for node in sources):
        builder.baker.notes.add('CE repeating textures approximate source UV sampling outside the baked tile')
    texture = builder.baker.bake(rgb, key, opacity, color=color, usage=usage, resample=True, uv_scale=(1., 1.))
    set_value(builder, target, key, texture.outputs['Color'], required=True)
    if alpha_name:
        set_value(builder, target, alpha_name, texture.outputs['Alpha'], required=True)
    return texture


def _ce_illumination(plan, builder, base):
    """CE multiplies decoded illumination by diffuse. Compensate independent glow."""
    d = plan.description
    if d.family == 'unlit' or d.extensions.get('h3_from_diffuse'):
        plan.diagnostics.append(Diagnostic('ce_unlit',
            'Glow uses the emissive color as the CE base map. Surface lighting can add to the glow'))
        return WHITE
    emission = builder.signal(d.emission)
    albedo = builder.signal(base)
    channels = []
    for index in range(3):
        diffuse = expr('MINIMUM', 1., channel(albedo, index))
        ratio = expr('DIVIDE', channel(emission, index), diffuse)
        channels.append(expr('POWER', ratio, 1. / 2.2))
    plan.diagnostics.append(Diagnostic('ce_illumination',
        'CE modulates glow by the base texture. Independent glow above the diffuse color is limited by each base channel'))
    return expr('COMBINE', *channels)


def write(plan, builder):
    d = plan.description
    target = new_group(builder, 'halo1', plan.template)
    model = plan.template.endswith('shader_model')
    glass = plan.template.endswith('shader_transparent_glass')
    linear_source = d.source_game in LINEAR_SOURCES
    native_packing = linear_source or d.source_game == 'halo2'
    emissive_base = native_packing and d.emission is not None and (
        d.family == 'unlit' or d.extensions.get('h3_from_diffuse'))
    layers = d.extensions.get('albedo_layers') if linear_source and not emissive_base else None
    bitmap = _bind_ce_map if native_packing else bind
    reflection = builder.cubemap(d.reflection) if d.reflection is not None else None
    face_tint, edge_tint, face_gain, edge_gain = _reflection_settings(d, reflection is not None, model or glass)
    bake_note(plan)
    def set(key, value):
        set_value(builder, target, key, value)
    if plan.template.endswith('shader_transparent_chicago'):
        # A single additive stage preserves black as a transparent pixel.
        # The map0 enable switch and RGB input share a display name.
        set('framebuffer blend function', 'add')
        set('two sided', d.two_sided)
        rgb = next(s for s in target.inputs if s.name == 'map0' and s.type == 'RGBA')
        emission = d.emission
        if linear_source and d.alpha_test:
            # The additive stage ignores map alpha. Rejected fragments must
            # contribute zero RGB, including along the edges of a cutout.
            coverage = expr('SUBTRACT', 1., expr('LESS_THAN', d.opacity, d.alpha_threshold))
            emission = mul(emission, coverage)
        texture = builder.baker.bake(builder.signal(emission), 'map0', 1., color=True,
                                     usage='Diffuse Map', resample=True, uv_scale=(1., 1.))
        builder.tree.links.new(texture.outputs['Color'], rgb)
        set('map0 alpha', texture.outputs['Alpha'])
        return target
    if glass:
        diffuse = bitmap(builder, target, 'diffuse map', d.base_color, d.opacity, color=True, usage='Diffuse Map', alpha_name='diffuse map alpha')
        if native_packing:
            diffuse.image[H1_BITMAP_PACKING] = H1_BASE_ALPHA
        bind(builder, target, 'diffuse detail map', NEUTRAL_DETAIL, 1., color=True, usage='Detail Map', alpha_name='diffuse detail map alpha')
        glass_mask = (reflection is not None and (d.reflection_mask is not None or d.specular_mask != 1.)
                      if linear_source else 'specular_mask_rgb' in d.extensions or d.reflection_mask is not None)
        if native_packing and glass_mask:
            # H2 one_alpha_env and CE glass both multiply the cubemap by
            # RGB. Vector compression would destroy these independent masks.
            mask = d.extensions.get('specular_mask_rgb', d.specular_mask)
            if linear_source:
                mask = expr('POWER', d.reflection_mask if d.reflection_mask is not None else mask, 1. / 2.2)
                plan.diagnostics.append(Diagnostic('ce_glass_mask',
                    'CE glass uses the bump slot for the reflection mask and omits the tangent normal'))
            bitmap(builder, target, 'bump map', mask)
            set('bump map is specular mask', True)
            set('reflection type', 'flat cube map')
        else:
            normal = combined_normal(d, plan)
            if d.normal_convention == 'OPENGL':
                normal = expr('COMBINE', channel(normal), expr('SUBTRACT', 1., channel(normal, 1)), channel(normal, 2))
            bitmap(builder, target, 'bump map', normal, usage='ZBrush Bump Map (from Bump Map)')
        set('two sided', d.two_sided)
        set('alpha tested', d.alpha_test)
        set('perpendicular tint color', face_tint)
        set('parallel tint color', edge_tint)
        set('perpendicular brightness', face_gain)
        set('parallel brightness', edge_gain)
        if reflection is not None:
            set('reflection map', reflection.outputs[0])
        plan.diagnostics.append(Diagnostic('ce_glass', 'CE glass uses destination background-tint and Fresnel behaviour'))
        return target
    if linear_source and d.emission is not None and not emissive_base:
        # A window can be entirely emissive where its diffuse map
        # is black. CE multiplies glow by diffuse, so no mask alone can
        # restore those channels. Lift only channels that round to sRGB 0.
        base = builder.signal(d.base_color)
        black = .5 / (255. * 12.92)
        dark = expr('COMBINE', *(expr('LESS_THAN', channel(base, n), black) for n in range(3)))
        hidden = builder.signal(mul(dark, d.emission))
        if builder.baker.evaluate(hidden, resample=True)[0].max() > black:
            d = replace(d, base_color=expr('ADD_COLOR', base, hidden))
            layers = None
            plan.diagnostics.append(Diagnostic('ce_glow_base',
                'CE folds detail and glow on black channels into the base map. Surface lighting can brighten those pixels'))
    set('Alpha Tested', d.alpha_test)
    set('Not Alpha-Tested', not d.alpha_test)
    set('Alpha-Blended Decal', d.blend_mode != 'opaque')
    set('Two-Sided', d.two_sided)
    if model:
        set('Perpendicular Tint Color', face_tint)
        set('Parallel Tint Color', edge_tint)
        reflection_mask = d.reflection_mask if reflection is not None and d.reflection_mask is not None else d.specular_mask
        if linear_source and reflection is not None:
            # CE applies the mask to the encoded cube, then decodes the product.
            reflection_mask = expr('POWER', reflection_mask, 1. / 2.2)
        base, change_mask, object_color = _model_change_color(d, plan, builder)
        if emissive_base:
            base = d.emission
        base_map_color, detail = layers if layers is not None else (base, NEUTRAL_DETAIL)
        bitmap(builder, target, 'Detail Map', detail, 1., color=True, usage='Detail Map', alpha_name='Detail Map Alpha')
        emission = d.emission if d.emission is not None else BLACK
        if native_packing and d.emission is not None:
            emission = _ce_illumination(plan, builder, base)
        elif object_color is not None and 'emission_from_base' in d.extensions:
            emission = mul(base, d.extensions['emission_from_base'])
        emission = builder.signal(emission)
        pixels, _, _, _ = builder.baker.evaluate(emission, resample=True)
        tint = pixels.clip(0., 1.).mean(axis=0)
        if len(tint) == 1:
            tint = tint.repeat(3)
        peak = max(float(tint.max()), 1e-8)
        set('Animation Color Upper Bound', tuple(float(c / peak) for c in tint) + (1.,))
        set('Animation Color Bound Factor', 1.)
        mask = expr('MAXIMUM', expr('MAXIMUM', channel(emission), channel(emission, 1)), channel(emission, 2))
        base_map, multipurpose = bake_aligned_maps(builder.baker, builder.signal(base_map_color), builder.signal(d.opacity),
            builder.signal(expr('COMBINE', 1., mask, reflection_mask)), builder.signal(change_mask))
        set('Base Map', base_map.outputs['Color'])
        set('Base Map Alpha', base_map.outputs['Alpha'])
        set('Multipurpose Map', multipurpose.outputs['Color'])
        set('Multipurpose Map Alpha', multipurpose.outputs['Alpha'])
        set('Multipurpose Map Uses OG Xbox Channel Order', False)
        if object_color is not None:
            set('Primary Change Color', object_color)
        if d.emission is not None:
            plan.diagnostics.append(Diagnostic('ce_emission', 'CE model emission uses one mask and an average tint; spatial emission hue is approximated'))
        plan.diagnostics.append(Diagnostic('ce_model_normal', 'CE model shaders do not provide a tangent-space bump-map input'))
    else:
        brightness, perpendicular, parallel = _environment_specular(
            plan, builder, (face_tint, edge_tint) if reflection is not None else None)
        specular_mask, _ = classic_masks(plan, builder)
        reflection_mask = d.reflection_mask
        if brightness and 'h2a_roughness' in d.extensions:
            # The default PBR dielectric coefficient (.04 ** 2.2) rounds
            # to zero in CE's linear 8-bit base alpha. Keep the variation
            # in the bitmap and move its gain into the tag's float field.
            signal = builder.signal(specular_mask)
            if reflection_mask is specular_mask:
                reflection_mask = signal
            specular_mask = signal
            peak = float(builder.baker.evaluate(signal, resample=True)[0].max())
            if 0. < peak < 1. / 255.:
                specular_mask = expr('MULTIPLY', signal, 1. / peak)
                brightness *= peak
        set('Brightness', brightness)
        set('Perpendicular Color', perpendicular)
        set('Parallel Color', parallel)
        if linear_source and reflection is not None and brightness == 0.:
            mask = reflection_mask if reflection_mask is not None else specular_mask
            specular_mask = expr('POWER', mask, 1. / 2.2)
        elif reflection is not None and reflection_mask is not None and reflection_mask is not specular_mask:
            if brightness == 0.:
                specular_mask = reflection_mask
            else:
                try:
                    # CE modulates the encoded cubemap but the linear direct
                    # highlight. Compare both cube contributions in linear RGB.
                    direct_mask = expr('POWER', specular_mask, 2.2) if linear_source else specular_mask
                    direct = scalar(builder, direct_mask, plan, 'Direct specular mask')
                    cube = scalar(builder, reflection_mask, plan, 'Cubemap mask')
                except ValueError as exc:
                    plan.diagnostics.append(Diagnostic('ce_reflection_mask', f'Used the direct mask for the cubemap. {exc}'))
                else:
                    if direct <= 0.:
                        set('Brightness', 0.)
                        set('Perpendicular Color', face_tint)
                        set('Parallel Color', edge_tint)
                        specular_mask = expr('POWER', reflection_mask, 1. / 2.2) if linear_source else reflection_mask
                    else:
                        # CE shares one mask. Preserve direct detail and reduce the cube's average gain.
                        ratio = max(0., cube / direct)
                        attenuation = ratio ** (1. / 2.2) if linear_source else min(1., ratio)
                        face_gain = min(1., face_gain * attenuation)
                        edge_gain = min(1., edge_gain * attenuation)
                        plan.diagnostics.append(Diagnostic('ce_reflection_mask',
                            'CE shares one mask for direct highlights and cubemaps. Cubemap brightness approximates its average coverage'))
        neutral = NEUTRAL_DETAIL if target.node_tree.get('h1_legacy_rgb_arithmetic') else (.5, .5, .5, 1.)
        base = d.emission if emissive_base else d.base_color
        base_map_color, detail = layers if layers is not None else (base, neutral)
        bitmap(builder, target, 'Primary Detail Map', detail, 1., color=True, usage='Detail Map', alpha_name='Primary Detail Map Alpha')
        normal = combined_normal(d, plan)
        if d.normal_convention == 'OPENGL':
            normal = expr('COMBINE', channel(normal), expr('SUBTRACT', 1., channel(normal, 1)), channel(normal, 2))
        if d.alpha_test:
            base_map, bump_map = bake_aligned_maps(builder.baker, builder.signal(base_map_color), builder.signal(specular_mask),
                builder.signal(normal), builder.signal(d.opacity), cutout=True)
            set('Base Map', base_map.outputs['Color'])
            set('Base Map Alpha', base_map.outputs['Alpha'])
            set('Bump Map', bump_map.outputs['Color'])
            set('Bump Map Alpha', bump_map.outputs['Alpha'])
        elif native_packing:
            # Native CE uses the base alpha for specular. Setting the bump
            # mask flag would disable the normal and read its RGB as a tint.
            base_map = bitmap(builder, target, 'Base Map', base_map_color, specular_mask, color=True, usage='Diffuse Map', alpha_name='Base Map Alpha')
            base_map.image[H1_BITMAP_PACKING] = H1_BASE_ALPHA
            bitmap(builder, target, 'Bump Map', normal, usage='vector map', alpha_name='Bump Map Alpha')
        else:
            bind(builder, target, 'Base Map', d.base_color, specular_mask, color=True, usage='Diffuse Map', alpha_name='Base Map Alpha')
            bind(builder, target, 'Bump Map', normal, specular_mask, usage='vector map', alpha_name='Bump Map Alpha')
        set('Bump Strength', 1.)
        set('Bump Map Is Specular Mask', not (native_packing or d.alpha_test))
        if not native_packing:
            target[ENVIRONMENT_PACKING] = CUTOUT_PACKING if d.alpha_test else True
        if d.emission is not None:
            illumination = _ce_illumination(plan, builder, base) if native_packing else d.emission
            bitmap(builder, target, 'Self-Illumination Map', illumination, color=False)
            for index, layer in enumerate(('Primary', 'Secondary', 'Plasma')):
                set(layer + ' Off Color', BLACK)
                set(layer + ' On Color', tuple(float(c == index) for c in range(3)) + (1.,))
                set(layer + ' Self-Illumination Activation Level', 1.)
    if reflection is not None:
        set('Reflection Cube Map', reflection.outputs[0])
    set('Perpendicular Brightness', face_gain)
    set('Parallel Brightness', edge_gain)
    return target


def _reflection_settings(description, has_reflection, encoded):
    if not has_reflection:
        return BLACK, BLACK, 0., 0.
    d = description
    glancing_tint = d.glancing_reflection_color or d.reflection_color
    glancing_gain = d.glancing_reflection_intensity
    if glancing_gain is None:
        glancing_gain = d.reflection_intensity
    coefficient = max(0., d.extensions.get('cubemap_specular_coefficient', 1.))
    fresnel = d.extensions.get('reflection_fresnel_endpoints', (1., 1.))
    # The Halo 2 reader linearizes these legacy inputs. CE model/glass applies
    # its own gamma decode after the cubemap has been tinted and attenuated.
    if d.source_game in LINEAR_SOURCES:
        exponent = 1. / 2.2
    else:
        exponent = 1. / d.extensions.get('reflection_gamma', 1.) if encoded else 1.
    facing, grazing = (tuple(max(0., c) ** exponent for c in tint[:3]) + (1.,)
                       for tint in (d.reflection_color, glancing_tint))
    facing_gain, grazing_gain = (min(1., max(0., value * coefficient * weight) ** exponent)
                                 for value, weight in zip((d.reflection_intensity, glancing_gain), fresnel))
    return facing, grazing, facing_gain, grazing_gain


def _environment_specular(plan, builder, reflection_tints):
    d = plan.description
    brightness = 0. if d.family == 'unlit' else max(0., d.specular_intensity)
    lighting = d.extensions.get('specular_lighting')
    if brightness and lighting:
        # CE has one direct specular control for the source's two lighting lobes.
        try:
            brightness *= sum(max(0., scalar(builder, lighting[key], plan, label)) for key, label in
                              (('point', 'Point specular contribution'), ('wide', 'Area specular contribution'))
                              if key in lighting)
        except ValueError as exc:
            plan.diagnostics.append(Diagnostic('ce_specular_lighting',
                f'Used the global specular coefficient because the source lighting contributions could not be baked. {exc}'))

    perpendicular, parallel = classic_specular_tints(plan, builder, brightness)
    if brightness <= 0. or (perpendicular == BLACK and parallel == BLACK):
        face, edge = reflection_tints or (BLACK, BLACK)
        return 0., face, edge
    if reflection_tints is not None and (perpendicular, parallel) != reflection_tints:
        plan.diagnostics.append(Diagnostic('ce_shared_specular_tint',
            'The environment shader shares its tints with the cubemap. The source direct specular tints take precedence'))
    return min(1., brightness), perpendicular, parallel


def classic_specular_tints(plan, builder, brightness):
    """CE and H2 have two constant specular tints and a scalar mask."""
    d = plan.description
    gamma = d.extensions.get('specular_tint_gamma', 1.)
    perpendicular, parallel = (tuple(max(0., float(c)) ** gamma for c in tint[:3]) + (1.,)
                               for tint in (d.specular_color, d.glancing_specular_color))
    blend = d.extensions.get('specular_albedo_blend')
    if brightness and blend:
        code = 'ce_specular_albedo' if plan.target_game == 'halo1' else 'h2_specular_albedo'
        albedo, amount = blend
        try:
            tints = [builder.baker.evaluate(builder.signal(mix(tint, albedo, amount)), resample=True)[0]
                     for tint in (perpendicular, parallel)]
        except ValueError as exc:
            plan.diagnostics.append(Diagnostic(code, f'Used the constant specular tints. {exc}'))
        else:
            perpendicular, parallel = (tuple(float(c) for c in pixels.mean(axis=0)) + (1.,) for pixels in tints)
            if any(len(pixels) > 1 for pixels in tints):
                plan.diagnostics.append(Diagnostic(code, 'Used an average of the albedo-tinted highlights'))
    return perpendicular, parallel
