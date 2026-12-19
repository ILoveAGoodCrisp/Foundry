"""Declared family policies and explicit approximations; never guess from sockets alone."""
from dataclasses import dataclass
from .model import GEN3_GAMES, H3_GAMES, Diagnostic, MaterialDescription, UnsupportedMaterial, expression as expr
from .common import (Inputs, WHITE, BLACK, NORMAL, PREFIXES, name, mul, channel, mix,
                     new_group, lighting_note)


@dataclass(frozen=True)
class FamilyCapability:
    label: str
    native_games: tuple
    fallback: str
    losses: str


MODERN = ('halo3', 'halo3odst', 'reach')
MATERIALS = ('halo4', 'halo2a')

# H3's color texture variant still reads the alpha channel of
# specular_mask_texture. Both masked bump modes can use a single baked
# detail normal. A missing option here must take the usual fallback route.
_H3_TO_ODST = {
    ('specular_mask', 'specular_mask_from_color_texture'): 'specular_mask_from_texture',
    ('bump_mapping', 'detail_masked'): 'detail',
    ('bump_mapping', 'detail_plus_detail_masked'): 'detail',
    ('bump_mapping', 'detail_unorm'): 'detail',
}


FAMILY_CAPABILITIES = {
    'surface': FamilyCapability('Surface', tuple(PREFIXES) + ('halo2',) + MATERIALS, '', ''),
    'glass': FamilyCapability('Glass', ('halo1', 'halo2', 'reach') + MATERIALS, 'surface', 'Refraction, background tint and Fresnel opacity become a static translucent surface'),
    'terrain': FamilyCapability('Terrain', MODERN + MATERIALS, 'surface', 'Layer colours are flattened in UV space; normals use the first layer and height/morph transitions are approximated'),
    'water': FamilyCapability('Water', ('halo1',) + MODERN + MATERIALS, 'surface', 'Waves, depth fade, foam, refraction and water interaction are omitted; static water tint/normal/reflection remain'),
    'decal': FamilyCapability('Decal', MODERN + MATERIALS, 'surface', 'Projection, receiving-surface lighting and multipass composition use a static surface approximation'),
    'skin': FamilyCapability('Skin', MODERN + MATERIALS, 'surface', 'Subsurface scattering, tension and wrinkle response become ordinary surface lighting'),
    'hologram': FamilyCapability('Hologram', MODERN + MATERIALS, 'unlit', 'Screen/depth effects and layered animation become a static emissive surface'),
    'camo': FamilyCapability('Camouflage', ('halo2',) + MODERN + MATERIALS, 'surface', 'Scene refraction and runtime camouflage are omitted; the underlying visible surface is retained'),
    'foliage': FamilyCapability('Foliage', MODERN + MATERIALS, 'surface', 'Wind and specialised translucency are omitted; alpha coverage and the surface remain'),
    'effects': FamilyCapability('Other effect', MATERIALS, '', 'No generic interpretation is declared; a reviewed native template is required'),
}


def family(source):
    group = source.node_tree
    template = name(source).casefold()
    h2 = (group.get('h2_template_path', '') + '/' + group.get('h2_template', '')).casefold()
    identity = template + '/' + h2
    if 'camo' in identity or ('Active Camo amount' in source.inputs and Inputs(source).constant('Active Camo amount', 0.) != 0):
        return 'camo'
    for fragment, result in (('water', 'water'), ('glass', 'glass'), ('terrain', 'terrain'),
                             ('layered_three', 'terrain'), ('decal', 'decal'), ('skin', 'skin'),
                             ('halogram', 'hologram'), ('hologram', 'hologram'), ('cortana', 'hologram'), ('foliage', 'foliage')):
        if fragment in identity:
            return result
    if 'transparent/one_alpha' in h2:
        return 'glass'
    if any(part in identity for part in ('plasma', 'fur', 'energy_sword', 'shield', 'screen', 'meter')):
        return 'effects'
    return 'surface'


def direct(source, source_game, target_game, builder, *, project=None, material=None, h3_mode='PRESERVE', allow_static=False):
    """Keep native implementations when their authored controls really match."""
    from ..material_game_mapping import _equivalent_material_group, Mapping
    authored = {}
    if source_game == 'halo3odst':
        from .modern import authored_options
        authored = authored_options(source)
        # The H3 shader library predates screen shaders. Neither destination
        # exposes an ODST black-shader group, so let the surface reader run.
        template = name(source)
        if template == 'foundry_h3odst.shader_black' or (
                template == 'foundry_h3odst.shader_screen' and target_game == 'halo3'):
            return None
        if (template == 'foundry_h3odst.shader_decal'
                and authored.get('albedo', source.inputs['albedo'].default_value) == 'emblem_change_color'):
            # H3's Blender template lacks these samplers. Reach's emblem
            # uses different runtime data. Flatten the two ODST maps.
            return None
    if source_game in H3_GAMES and target_game == 'reach':
        from .modern import transfer_to_reach
        suffix = name(source).split('.', 1)[-1]
        from ...tags.reach_conversion import source_data
        original = source_data(material, source, suffix) if source_game == 'halo3' else None
        # The stock Reach kit omits Cortana's render method options.
        if suffix == 'shader_cortana' and original is None:
            suffix = 'shader'
        target = new_group(builder, target_game, PREFIXES[target_game] + suffix)
        transfer_to_reach(source, target, builder, project, original, h3_mode=h3_mode)
        return target
    animation = source.id_data.animation_data
    if animation and (animation.action or animation.nla_tracks or any(
            d.data_path.startswith(source.path_from_id()) for d in animation.drivers)):
        return None  # Socket animation must be remapped, not copied as a value.
    if source_game in MATERIALS and target_game in MATERIALS:
        if source_game == 'halo2a' and target_game == 'halo4' and allow_static:
            from .halo4 import color_warp
            target = color_warp(source, builder, project)
            if target is not None:
                return target
        return _equivalent_material_group(builder.tree, source, source_game, target_game,
                                          set(), builder.baker, builder.groups, project=project)
    if source_game == 'reach' and target_game in H3_GAMES:
        from .reach_to_h3 import native
        return native(source, target_game, builder, allow_static=allow_static)
    # H3 and ODST share parameter semantics, including water, skin and terrain.
    if source_game in H3_GAMES and target_game in H3_GAMES:
        suffix = name(source).split('.', 1)[-1]
        target = new_group(builder, target_game, PREFIXES[target_game] + suffix)
        siblings = {source_game, target_game} == H3_GAMES
        if siblings or family(source) in {'water', 'terrain', 'decal', 'skin', 'hologram', 'foliage'}:
            from .graph import put
            from ...rendering.material_shader_library import parameter_key
            notes = set()
            to_odst = source_game == 'halo3' and target_game == 'halo3odst'
            overrides = {(key, source.inputs[key].default_value): value for key, value in authored.items()}
            copied = Mapping(builder.tree, source, target, notes, builder.baker).matching_inputs(
                menu_overrides=_H3_TO_ODST if to_odst else overrides)
            if any("='' is unavailable" not in note for note in notes):
                builder.tree.nodes.remove(target)
                return None  # Never change an unsupported render-method option.
            defaults = {s.identifier: s for s in source.node_tree.interface.items_tree if s.item_type == 'SOCKET'}
            # ODST exposes the warp controls twice. H3 uses the dedicated
            # texture-coordinate group already wired into the sampled layers.
            if source_game == 'halo3odst' and suffix == 'shader_halogram':
                from ...tags.halo3_shader_io import warp_node
                if warp_node(source) is not None:
                    copied.update(s.identifier for s in source.inputs if s.name in {
                        'warp_map.rgb', 'warp_map.a', 'warp_amount_x', 'warp_amount_y'})
            def key(socket):
                text = socket.name
                if 'bump' in text or 'normal' in text:
                    text = text.removesuffix('.rgb')
                for ordinal in ('primary', 'secondary', 'tertiary', 'quaternary'):
                    if parameter_key(text) == ordinal + 'color':
                        text = ordinal + '_change_color'
                return parameter_key(text), socket.type
            for socket in source.inputs:
                if socket.identifier in copied:
                    continue
                if to_odst and socket.name in {'bump_detail_coefficient', 'bump_detail_masked_coefficient',
                                               'bump_detail_mask_map', 'bump_detail_masked_map', 'invert_mask'}:
                    continue  # Handled after confirming the rest of the native template matches.
                if socket.type == 'MENU' and not socket.default_value:
                    continue  # The source resource has no control for this option.
                destination = next((s for s in target.inputs if key(s) == key(socket)), None)
                if siblings and destination is None:
                    from .modern import reach_socket
                    destination = reach_socket(target, socket)
                    if socket.name in {'misc', 'render_pass', 'warp'} and destination is None:
                        target['foundry_h3_' + socket.name] = authored.get(socket.name, socket.default_value)
                        continue
                    # Some groups expose only one channel of a shared sampler.
                    # The linked sibling carries the same image and transform.
                    if destination is None and socket.name.endswith(('.rgb', '.a')):
                        base, channel = socket.name.rsplit('.', 1)
                        other = source.inputs.get(base + ('.a' if channel == 'rgb' else '.rgb'))
                        if other is not None and reach_socket(target, other) is not None and (other.is_linked or not socket.is_linked):
                            continue
                if destination is not None:
                    from .common import signal
                    # ODST has paired bitmap inputs such as bump_map.rgb as
                    # well as an exact bump_map socket. Never replace a linked
                    # exact match with an inactive alias's default.
                    if siblings and (destination.is_linked or (not socket.is_linked
                            and source.inputs.get(destination.name) is not None)):
                        continue
                    put(builder.tree, destination, signal(socket))
                    continue
                # H3 terrain illumination was removed from later variants.
                # A disabled layer is safe; an authored one needs explicit fallback.
                if socket.name.startswith('self_illum_') and '_m_' in socket.name:
                    index = socket.name.rsplit('_m_', 1)[-1].split('.')[0]
                    if Inputs(source).constant('self_illum_intensity_m_' + index, 0.) == 0.:
                        continue
                    builder.tree.nodes.remove(target)
                    return None
                default = defaults.get(socket.identifier)
                value = getattr(socket, 'default_value', None)
                original = getattr(default, 'default_value', None)
                if socket.type in {'RGBA', 'VECTOR'}:
                    value, original = tuple(value), tuple(original) if original is not None else None
                if socket.is_linked or value != original:
                    builder.tree.nodes.remove(target)
                    return None
                notes.add(socket.name)
            if siblings:
                # A source may expose only alpha while the destination writes
                # the bitmap from its RGB socket (or vice versa).
                from .common import signal
                for port in target.inputs:
                    if port.is_linked or not port.name.endswith(('.rgb', '.a')):
                        continue
                    base, channel = port.name.rsplit('.', 1)
                    other = source.inputs.get(base + ('.a' if channel == 'rgb' else '.rgb')) or source.inputs.get(base)
                    if other is None or not other.is_linked:
                        continue
                    sample = signal(other)
                    if getattr(sample, 'node', None) and sample.node.type == 'TEX_IMAGE':
                        builder.tree.links.new(sample.node.outputs['Color' if channel == 'rgb' else 'Alpha'], port)
                if source.get('h3_dependent_textures'):
                    target['h3_dependent_textures'] = source['h3_dependent_textures']
                from .modern import transfer_h3_bitmaps
                if to_odst:
                    from ...tags.halo3_shader_io import transfer_hidden_options
                    transfer_hidden_options(source, target)
                transfer_h3_bitmaps(source, target, builder)
                return target
            builder.strategy = 'native_family'
            builder.diagnostics.append(Diagnostic('native_family',
                f'{family(source).title()} keeps the destination native family and shared controls; game-specific lighting and runtime behaviour use destination defaults'))
            if notes:
                builder.diagnostics.append(Diagnostic('native_defaults', 'Unavailable controls were at their resource defaults: ' + ', '.join(sorted(notes))))
            return target
        builder.tree.nodes.remove(target)
    return None


def capabilities(source_game, target_game):
    """Serializable coverage, distinguishing engine families from available routes."""
    from .model import GAME_PROFILES
    if source_game not in GAME_PROFILES or target_game not in GAME_PROFILES:
        return {}
    result = {}
    for key, rule in FAMILY_CAPABILITIES.items():
        native_pair = ((source_game in MODERN and target_game in MODERN) or
                       (source_game in MATERIALS and target_game in MATERIALS))
        result[key] = {'label': rule.label, 'common_adapter': key == 'surface',
                       'native_template_route': native_pair,
                       'requires_compatible_controls': native_pair,
                       'destination_engine_has_family': target_game in rule.native_games,
                       'static_fallback': bool(rule.fallback), 'fallback_losses': rule.losses}
    return result


def approximate(material, source, source_game, feature):
    """A user-selected static fallback with named losses, not a silent downgrade."""
    if name(source) in {'foundry_h3odst.shader_screen', 'foundry_reach.shader_screen'}:
        from .halo3_odst import screen
        d = MaterialDescription(source_game, name(source), family='unlit', specular_intensity=0.)
        screen(Inputs(source), d)
        return d
    if source_game == 'reach' and feature == 'effects':
        from . import reach
        return reach.fur(source)
    rule = FAMILY_CAPABILITIES[feature]
    if not rule.fallback:
        raise UnsupportedMaterial(f'{rule.label}: {rule.losses}')
    from . import modern, halo1, halo2, material as material_reader
    if source_game in MATERIALS:
        material_reader.validate_implementation(source, source_game)
    i = material_reader.MaterialInputs(source) if source_game in MATERIALS else Inputs(source)
    d = MaterialDescription(source_game, name(source), family=rule.fallback)
    if source_game == 'reach' and feature == 'terrain':
        from . import reach
        reach.terrain(i, d)
        lighting_note(d)
        return d
    if source_game in GEN3_GAMES and feature in {'terrain', 'water', 'decal'}:
        from . import halo3
        {'terrain': halo3.terrain, 'water': halo3.water, 'decal': halo3.decal}[feature](i, d)
    elif feature == 'terrain':
        d.base_color = BLACK
        if source_game in MATERIALS and 'layered_three' in name(source):
            weights = i.texture('blend_map', WHITE)
            for index, key in enumerate('rgb'):
                color = mul(i.texture(key + '_color'), i.get(key + '_color_tint', WHITE))
                d.base_color = expr('ADD_COLOR', d.base_color, mul(color, channel(weights, index)))
            d.normal = i.texture('r_normal', NORMAL)
            d.normal_convention = 'OPENGL'
        else:
            raise UnsupportedMaterial('This terrain packing needs a reviewed layer reader; no layer has been silently discarded')
    elif feature == 'water' and source_game == 'halo2':
        halo2.water(i, d)
    elif feature == 'water' and source_game == 'halo1':
        # CE multiplies the transmitted background by RGB. Approximate the
        # reflected fraction once through blend coverage. The midpoint of
        # the visible N·E range maps to 0.75 in CE's unsigned view factor.
        def water_view(key, default):
            parallel = i.constant('parallel ' + key, default)
            perpendicular = i.constant('perpendicular ' + key, default)
            if isinstance(parallel, tuple):
                return tuple(.25 * a + .75 * b for a, b in zip(parallel, perpendicular))
            return .25 * parallel + .75 * perpendicular

        d.blend_mode = 'alpha_blend'
        d.base_color = i.get('base map', WHITE) if i.constant('base map color modulates background') else BLACK
        if i.constant('base map alpha modulates reflection'):
            d.opacity = expr('MULTIPLY', i.get('base map alpha', 1.), water_view('brightness', 1.))
        if i.linked('reflection map'):
            d.reflection = i.get('reflection map')
            d.reflection_color = water_view('tint color', WHITE)
        if not halo1.animated_ripples(source):
            d.normal = i.get('ripples maps', NORMAL)
        d.diagnostics.append(Diagnostic('ce_water',
            'Water uses opacity and reflection tint at a fixed 60° view angle. Background modulation becomes surface color and animated ripples are omitted'))
    elif feature == 'water':
        d.base_color = i.get(('water_color_pure', 'water_color', 'water color', 'albedo_tint'), (.05, .12, .15, 1.))
        d.opacity = i.get(('opacity', 'water_opacity'), .5)
        d.blend_mode = 'alpha_blend'
        d.normal = i.get(('bump_map.rgb', 'bump_map', 'normal_map'), NORMAL)
        if source_game in MATERIALS:
            # Internal samples are not exposed as group inputs.
            d.normal = i.texture('normal_map', NORMAL)
            d.normal_convention = 'OPENGL'
        if i.linked('environment_map.rgb', 'reflection_map', 'Reflection Map'):
            d.reflection = i.get(('environment_map.rgb', 'reflection_map', 'Reflection Map'))
    elif feature == 'glass' and source_game == 'halo1':
        d.base_color = i.get('diffuse map', WHITE)
        d.opacity = i.get('diffuse map alpha', .5)
        d.normal = i.get('bump map', NORMAL)
        d.blend_mode = 'alpha_blend'
        if i.linked('reflection map'):
            d.reflection = i.get('reflection map')
    elif feature == 'glass' and source_game == 'halo2':
        d.base_color = mul(i.get('alpha_blend_map.rgb', WHITE), i.get('alpha_blend_color', WHITE))
        d.opacity = expr('MULTIPLY', i.get('alpha_blend_map.a', 1.), i.get('alpha_blend_opacity', 1.))
        d.blend_mode = 'alpha_blend'
        if i.linked('environment_map.rgb'):
            d.reflection = i.get('environment_map.rgb')
        if i.port('self_illum_map.rgb') is not None:
            d.emission = mul(i.get('self_illum_map.rgb', BLACK), i.get('self_illum_color', WHITE))
    elif feature == 'camo':
        # The fallback is explicitly the visible base surface. Never bake the
        # scene colour or frame-dependent refraction into a permanent bitmap.
        d.base_color = i.get(('base_map.rgb', 'color_map', 'Base Map'), WHITE)
        d.normal = i.get(('bump_map', 'normal_map', 'Bump Map'), NORMAL)
        if source_game in MATERIALS:
            d.base_color = i.texture('color_map')
            d.normal = i.texture('normal_map', NORMAL)
            d.normal_convention = 'OPENGL'
    else:
        try:
            reader = modern if source_game in MODERN else material_reader if source_game in MATERIALS else halo2 if source_game == 'halo2' else halo1
            d = reader.read(material, source, source_game=source_game)
        except UnsupportedMaterial:
            # Only explicitly known families get this fallback; arbitrary
            # effect templates are refused above even when they have base_map.
            d.base_color = i.get(('base_map.rgb', 'color_map', 'Base Map'), WHITE)
            d.opacity = i.get(('base_map.a', 'color_map_alpha', 'Base Map Alpha'), 1.)
            d.normal = i.get(('bump_map', 'bump_map.rgb', 'normal_map', 'Bump Map'), NORMAL)
            if source_game in MATERIALS:
                d.base_color = i.texture('color_map')
                d.opacity = i.texture('color_map', 1., alpha=True)
                d.normal = i.texture('normal_map', NORMAL)
                d.normal_convention = 'OPENGL'
        if feature == 'hologram':
            d.family = 'unlit'
            d.emission = d.emission if d.emission is not None else mul(i.get(('self_illum_map.rgb', 'selfillum_map'), d.base_color), i.get(('self_illum_color', 'si_color'), WHITE))
            d.blend_mode = 'additive'
        else:
            d.family = 'surface'
        if feature in {'glass', 'decal'}:
            d.blend_mode = 'alpha_blend'
        if feature == 'foliage':
            d.alpha_test = True
    d.diagnostics.append(Diagnostic('family_fallback', rule.label + ': ' + rule.losses))
    lighting_note(d)
    return d
