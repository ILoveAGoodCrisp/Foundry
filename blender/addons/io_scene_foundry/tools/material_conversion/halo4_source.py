"""Halo 4 and H2AMP material_shader inputs. H2AMP PBR passes use a separate decoder.

Both node libraries contain exposed samplers and source-compiled groups.
Read the active implementation and its current links, never the old tag values.
"""
from dataclasses import replace

from ...bitmap_color_space import DATA, LINEAR_REC709, bitmap_color_space_id
from ..material_bitmap_mapping import _uv_transform
from ...rendering.material_shader_library import parameter_key, source_shader
from .common import BLACK, WHITE, NORMAL, NEUTRAL_DETAIL, channel, lighting_note, mix, mul
from .material import MaterialInputs, validate_implementation
from .model import Diagnostic, MaterialDescription, TextureSample, UnsupportedMaterial, expression as expr
from .halo3 import _lerp, _saturate


class Inputs(MaterialInputs):
    """Resolve e.g. SpDiGlCm exactly as the tag importer does."""
    def __init__(self, source, static=None, texture_overrides=None):
        super().__init__(source)
        self.static = static
        self.overrides = texture_overrides or {}
        self.ports = {}
        for p in source.inputs:
            # Legacy PCC groups have identically named RGB and alpha sockets.
            key = parameter_key(p.name)
            if key not in self.ports or p.type == 'RGBA':
                self.ports[key] = p
        self.samples = {}
        for node in source.node_tree.nodes:
            if (node.type not in {'TEX_IMAGE', 'TEX_ENVIRONMENT'} or
                    node.get('foundry_preview_only') or node.get('foundry_source_alpha')):
                continue
            # A parallax pass can sample a slot more than once. Match
            # MaterialInputs.texture's first assigned, non-placeholder image.
            key = parameter_key(node.get('foundry_material_parameter', ''))
            current = self.samples.get(key)
            if not current or not current.image or current.image.get('foundry_source_placeholder'):
                self.samples[key] = node
        self.used = set()

    def port(self, *names):
        return next((self.ports[parameter_key(key)] for key in names if parameter_key(key) in self.ports), None)

    def get(self, names, default=0.):
        value = super().get(names, default)
        if self.overrides and getattr(value, 'node', None) in self.overrides:
            return self.overrides[value.node].outputs[value.name]
        return value

    def has_texture(self, name):
        return self.port(name) is not None or parameter_key(name) in self.samples

    def sampler(self, *names):
        return next((n for n in names if self.has_texture(n)), names[0])

    def texture(self, name, default=WHITE, *, alpha=False):
        self.used.add(parameter_key(name))
        if alpha:
            self.used.add(parameter_key(name + '_alpha'))
        port = self.port(name)
        if alpha and port is not None and port.is_linked:
            mask = self.port(name + '_alpha')
            # RGB-only edits should carry the image's alpha. Keep separate
            # links and edited constants, including zero, authoritative.
            if mask is None or not mask.is_linked:
                interface = self.source.node_tree.interface.items_tree
                original = interface.get(mask.name) if mask is not None else None
                if mask is None or (original and mask.default_value == original.default_value):
                    rgb = self.get(name)
                    if getattr(rgb, 'node', None) and rgb.node.type == 'TEX_IMAGE':
                        return rgb.node.outputs['Alpha']
        if port is None:
            node = self.samples.get(parameter_key(name))
            if node and node.type == 'TEX_ENVIRONMENT':
                if not node.image or node.image.get('foundry_source_placeholder'):
                    return default
                if node.image.source not in {'FILE', 'GENERATED'}:
                    raise UnsupportedMaterial(f'{name} needs a static cubemap')
                return TextureSample(node, color_space=node.get('foundry_source_color_space_id', ''))
        try:
            return super().texture(name, default, alpha=alpha)
        except ValueError as exc:
            if (self.static is None or port is not None or
                    not any(reason in str(exc) for reason in ('custom sampling groups', 'internal projection',
                        'sampling needs an explicit mapping', 'cannot be represented by static UV', 'procedural texture transforms'))):
                raise
            projected = ('TEX_IMAGE', 'VECT_TRANSFORM')
            if self.static.template in {'srf_pbr_glass', 'srf_pbr_ice_up_detail_parallax'}:
                projected += ('NEW_GEOMETRY', 'VERTEX_COLOR')
            if 'sampling needs an explicit mapping' in str(exc) and not any(op in str(exc) for op in projected):
                raise
            sample = self.samples.get(parameter_key(name))
            if sample is None or sample.image is None or sample.image.source not in {'FILE', 'GENERATED'}:
                raise
            return self._projected(sample, name, alpha)

    def _projected(self, sample, name, alpha):
        """Use the importer's scale and offset for built-in scrolling coordinates."""
        from .halo3 import _function_value
        from ..material_bitmap_mapping import _is_texture_tiling
        from .material import _uv_source
        transform = next((n for n in sample.id_data.nodes
                          if parameter_key(n.get('foundry_material_transform', '')) == parameter_key(name)), None)
        def value(key):
            socket = transform.inputs[key]
            v = _function_value(socket) if socket.is_linked else socket.default_value
            if v is None:
                raise UnsupportedMaterial(f'{name} needs a custom transform mapping')
            return v
        scale, offset, uv = (1., 1., 1.), (0., 0., 0.), ''
        tiling = transform is not None and _is_texture_tiling(transform)
        if tiling:
            sx, sy = value('Scale X') * value('Scale Multiplier'), value('Scale Y') * value('Scale Multiplier')
            scale = (sx, sy, 1.)
            offset = (value('Translate X'), 1. - sy - value('Translate Y'), 0.)
        elif transform is not None and transform.type == 'MAPPING':
            scale, offset = tuple(value('Scale')), tuple(value('Location'))
        if transform and transform.inputs.get('Vector'):
            origin = _uv_source(transform.inputs['Vector'])
            if origin and origin.node.type == 'UVMAP':
                uv = origin.node.uv_map
        _static(self.static, 'h4_projection', f'{name} uses static mesh UVs and authored scale and offset')
        return TextureSample(sample, 'Alpha' if alpha else 'Color', sample.get('foundry_source_color_space_id', ''),
                             uv, scale, offset, tiling)


def preview_inputs(source):
    """The importer duplicates the cube for its alpha preview on reflection UVs."""
    i = Inputs(source)
    ignored = set()
    for p in source.inputs:
        if not p.is_linked or not p.name.casefold().endswith('_alpha'):
            continue
        cube = i.get(p.name[:-6], None)
        sample = p.links[0].from_node
        if (getattr(cube, 'node', None) and cube.node.type == 'TEX_ENVIRONMENT'
                and sample.type == 'TEX_IMAGE' and sample.inputs['Vector'].is_linked):
            origin = sample.inputs['Vector'].links[0].from_node
            if origin.type == 'GROUP' and origin.node_tree and origin.node_tree.get('foundry_cubemap_coordinates'):
                ignored.add(p.name)
    return ignored


def static_inputs(source, builder, values):
    """Freeze only the tag importer's preview controls in SURFACE mode."""
    template = source_shader(source.node_tree)
    if template in {'srf_pbr_covenant', 'special/srf_blinn_detail_satramp'}:
        key = 'rainbow_map' if template == 'srf_pbr_covenant' else 'saturation_ramp'
        port = source.inputs.get(key)
        if port and port.is_linked and port.links[0].from_node.type == 'TEX_IMAGE':
            vector = port.links[0].from_node.inputs['Vector']
            if vector.is_linked:
                group = vector.links[0].from_node
                if group.type == 'GROUP' and group.node_tree and key in group.node_tree.get('foundry_resource_name', ''):
                    values[key] = WHITE
                    builder.diagnostics.append(Diagnostic('h2a_ramp', f'Omitted the view-dependent {key} lookup'))
    if template == 'special/srf_energy_sword':
        core = source.inputs.get('Color Map')
        if core and core.is_linked and core.links[0].from_node.get('foundry_material_texture_input'):
            values[core.name] = Inputs(source).get(core.name)
    if template.startswith('srf_forerunner_lewis_lights'):
        alpha = source.inputs.get('selfillum_map_alpha')
        if alpha and alpha.is_linked and alpha.links[0].from_node.type == 'TEX_IMAGE':
            values['selfillum_map'] = alpha.links[0].from_node.outputs['Color']
    if template.endswith('srf_matcap_normal_uv2'):
        values.update(edge_map=BLACK, edge_map_alpha=0.)
    for p in source.inputs:
        if p.is_linked and p.name in {'Shader time', 'Preview screen width', 'Preview screen height'}:
            if p.links[0].from_node.type == 'VALUE':
                values[p.name] = p.links[0].from_socket.default_value
                builder.diagnostics.append(Diagnostic('h4_preview', f'{p.name} is fixed for static conversion'))


def _data(i, name, default=WHITE):
    """sample2D reads packed bytes even if the bitmap also has a colour use."""
    value = i.texture(name, default)
    if isinstance(value, TextureSample):
        return replace(value, color_space=DATA)
    if hasattr(value, 'node') and value.node.type == 'TEX_IMAGE':
        node = value.node
        if bitmap_color_space_id(node.image) not in {DATA, LINEAR_REC709}:
            uv, matrix, tiling = _uv_transform(node, include_tiling=True)
            return TextureSample(node, value.name, DATA, uv, (matrix[0, 0], matrix[1, 1], 1.),
                                 (matrix[0, 2], matrix[1, 2], 0.), tiling)
    return value


def _product(a, b):
    if a == 1. or b == 0.:
        return b
    if b == 1. or a == 0.:
        return a
    return expr('MULTIPLY', a, b)


def _luminance(color, weights=(.2126, .7152, .0722)):
    return expr('ADD', _product(channel(color), weights[0]),
                expr('ADD', _product(channel(color, 1), weights[1]), _product(channel(color, 2), weights[2])))


def _change(i, d, base, mask, names):
    from .halo1 import _object_color
    colors = [WHITE] * 4
    runtime = []
    tinted = base
    for slot, key in enumerate(names):
        value = i.get(key, WHITE)
        if _object_color(value):
            colors[slot] = value.node.inputs[7].links[0].from_socket if value.node.type == 'MIX' else value
            runtime.append(slot)
        else:
            colors[slot] = i.constant(key, WHITE)
            tint = mul(colors[slot], _luminance(base) if len(names) == 1 else base)
            tinted = mix(tinted, tint, channel(mask, slot))
    d.extensions['change_color'] = dict(mask=mask, alpha=0., mode='two_change_color', count=len(names),
                                        base=base, runtime_slots=tuple(runtime), colors=tuple(colors), multiply_layers=True)
    return tinted


def _armor(i, d, ctrl, alpha):
    # srf_char_spartan_armor indexes [base, secondary, primary] using
    # floor(2*a + .99). The low bin is the only one tinted by base_color.
    base = expr('LESS_THAN', alpha, .005)
    secondary_or_base = expr('LESS_THAN', alpha, .505)
    mask = expr('COMBINE', expr('SUBTRACT', 1., secondary_or_base),
                expr('SUBTRACT', secondary_or_base, base), 0.)
    diffuse = mul(mix(WHITE, i.get('base_color', WHITE), base), channel(ctrl, 1))
    return _change(i, d, diffuse, mask, (('Primary Change Color', 'tmp_primary_cc'),
                                        ('Secondary Change Color', 'tmp_secondary_cc')))


def _normals(i, d, normal='normal_map'):
    d.normal = i.texture(normal, NORMAL)
    d.normal_convention = i.normal_convention(normal, d.normal)
    detail = i.sampler('normal_detail_map', 'detail_normal_map')
    if i.constant('detail_normals', True) and i.has_texture(detail):
        value = i.texture(detail, NORMAL)
        if value != NORMAL:
            d.extensions['detail_normal'] = value
            d.extensions['detail_normal_convention'] = i.normal_convention(detail, value)


def _diffspec(i, color):
    weight = i.get('diffspec_desaturate')
    if weight:
        color = mix(color, _luminance(color), weight)
    rgb = expr('GAMMA', color, i.get(('diffspec_power', 'diffdpec_power'), 1.))
    return expr('CLAMP_COLOR', expr('ADD_COLOR', mul(rgb, i.get('diffspec_scale', 1.)), i.get('diffspec_offset')))


def _specular(i, d, mask, gloss, rgb, albedo):
    if isinstance(rgb, tuple):
        tint = rgb
    else:
        # Separate scalar strength from hue so a monochrome destination
        # retains the highlight pattern even for pure green or blue texels.
        d.extensions['h4_specular_pair'] = (rgb, mask)
        peak = expr('MAXIMUM', channel(rgb), expr('MAXIMUM', channel(rgb, 1), channel(rgb, 2)))
        mask = _product(mask, peak)
        d.extensions['h3_spec_tint'] = mul(rgb, expr('DIVIDE', 1., expr('MAXIMUM', peak, 1e-8)))
        tint = WHITE
    d.specular_mask = mask
    from .halo1 import _object_color
    spec = WHITE if _object_color(i.get('specular_color', WHITE)) else i.constant('specular_color', WHITE)
    d.specular_color = tuple(a * b for a, b in zip(spec, tint))
    d.glancing_specular_color = i.constant('glancing_specular_color', d.specular_color)
    d.specular_intensity = float(i.constant('specular_intensity', 1.))
    white = i.get(('specular_power_min', 'specular_power_white'), .01)
    black = i.get(('specular_power_max', 'specular_power_black'), .01)
    inverse = _lerp(black, white, gloss)
    d.specular_power = expr('DIVIDE', 1., expr('MAXIMUM', inverse, 1e-5))
    metal = i.get(('specular_mix_albedo', 'specular_albedo_mix'))
    d.extensions['h4_metal'] = metal
    if metal:
        d.extensions['specular_albedo_blend'] = (albedo, metal)


def _reflection(i, d, mask):
    cube = i.texture('reflection_map', BLACK)
    if not (isinstance(cube, TextureSample) or hasattr(cube, 'is_output')):
        return
    if cube.node.type == 'TEX_IMAGE':
        # Some stock Covenant materials bind a flat diffuse bitmap to a
        # cube parameter. It has no face layout to export.
        d.diagnostics.append(Diagnostic('h4_flat_cube', 'Omitted a 2D bitmap in the reflection cubemap slot'))
        return
    d.reflection = cube
    d.reflection_mask = mask
    d.reflection_color = i.constant('reflection_color', WHITE)
    d.reflection_intensity = i.constant('reflection_intensity', 1.)
    if i.port('fresnel_mask_reflection') is not None:
        weight = i.constant('fresnel_mask_reflection')
        invert = min(1., max(0., i.constant('fresnel_inv', 1.)))
        power = max(0., i.constant('fresnel_power', 3.))
        gain = i.constant('fresnel_intensity', 1.)
        d.extensions['h4_fresnel'] = dict(fresnel_inv=invert, fresnel_power=power,
                                         fresnel_intensity=gain, fresnel_mask_reflection=weight)
        d.extensions['reflection_fresnel_endpoints'] = tuple(
            1. - weight + weight * gain * cosine ** power for cosine in (1. - invert, invert))
    if i.get('diffuse_mask_reflection'):
        d.diagnostics.append(Diagnostic('h4_reflection', 'Cubemap brightness cannot follow scene diffuse lighting'))


def _emission(d, rgb, color, intensity):
    tint = tuple(c * intensity for c in color[:3]) + (1.,)
    if any(tint[:3]):
        d.extensions['emission_rgb'] = (rgb, tint)
        d.emission = mul(rgb, tint)


def _coverage(d, mask):
    # lerp(out * (1-mask), out + emission, amount)
    d.base_color = mul(d.base_color, mask)
    d.specular_mask = _product(d.specular_mask, mask)
    if d.reflection is not None:
        d.reflection_mask = _product(d.reflection_mask, mask)
    for key in ('albedo_layers', 'h4_albedo'):
        d.extensions.pop(key, None)
    if 'change_color' in d.extensions:
        change = d.extensions['change_color']
        change['base'] = mul(change['base'], mask)


def _illumination(i, d, shader, albedo, ctrl, alpha):
    color = i.constant('si_color', BLACK)
    intensity = i.constant('si_intensity', 1.)
    if shader == 'blinn_selfillum':
        # SpGlSi scales blue in both the control and lighting passes.
        _emission(d, mul(WHITE, channel(ctrl, 2)), color, intensity ** 2)
    elif shader == 'char_cov_layered':
        _emission(d, mul(albedo, d.opacity), i.constant('self_illum_color', BLACK), i.constant('self_illum_intensity', 1.))
    elif shader in {'char_cov_selfillum', 'char_eye_glow'}:
        _emission(d, mul(albedo, d.opacity), i.constant('self_illum_color', BLACK), i.constant('self_illum_intensity', 1.))
        _coverage(d, expr('SUBTRACT', 1., d.opacity))
    elif 'selfillum' in shader or shader == 'char_spglrfsi':
        blue = shader.startswith('char_blinn') and 'reflection' not in shader
        mask = channel(ctrl, 2) if blue else alpha
        modulation = i.sampler('selfillum_mod_map', 'selfillum_modulate_map')
        if i.has_texture(modulation):
            mask = _product(mask, channel(i.texture(modulation)))
        amount = min(1., i.constant('si_amount', 1.))
        if amount == 1.:
            d.extensions['h4_modulated_glow'] = (mask, color, intensity)
        _emission(d, mul(albedo, mask), color, intensity * amount)
        if amount != 1.:
            _coverage(d, expr('SUBTRACT', 1., _product(mask, 1. - amount)))


def _tint(i, color):
    mask = i.texture('tint_map', BLACK)
    if i.port('tint_colorA') is not None:
        # The special tintable variant composites ARGB in order.
        weights = (.299, .587, .114)
        tint = mix(WHITE, i.get('tint_colorA', WHITE), i.texture('tint_map', 1., alpha=True))
        for j, key in enumerate('RGB'):
            tint = mix(tint, i.get('tint_color' + key, WHITE), channel(mask, j))
        amount = _product(_saturate(_luminance(mask, weights)), i.get('tint_desaturate'))
        base = mix(color, _saturate(_luminance(color, weights)), amount)
        return mul(mul(base, tint), i.texture('variation_map'))
    r, g, b = (channel(mask, j) for j in range(3))
    amount = _saturate(expr('ADD', r, expr('ADD', g, b)))
    tint = mul(WHITE, expr('SUBTRACT', 1., amount))
    for key, weight in zip('rgb', (r, g, b)):
        tint = expr('ADD_COLOR', tint, mul(i.get('tint_color' + key, WHITE), weight))
    gray = _luminance(color, (.3, .59, .11))
    return mul(mix(color, gray, _product(amount, i.get('tint_desaturate'))), tint)


def _surface(i, d, shader):
    control = i.sampler('control_map_spdiglcm', 'control_map_spdfgl', 'control_map_spdfglrf',
                        'control_map_glsprfdf', 'control_map_spglsi', 'control_map_spglrfsi',
                        'control_map_spglrf', 'control_map_spglsc', 'control_map_hair', 'control_map_spgltr')
    # Phong's legacy UI calls its RGB specular sampler a character control.
    phong = shader.startswith('phong')
    spec = i.sampler('specular_map', 'control_map_spglrfsi') if phong else 'specular_map'
    packed = i.has_texture(control) and control != spec
    ctrl = i.texture(control) if packed else WHITE
    alpha = i.texture(control, 1., alpha=True) if packed else 1.
    mask, gloss, reflection = (channel(ctrl, j) for j in range(3))
    if not packed:
        gloss = i.texture(spec, 1., alpha=True)
    elif shader.startswith('special_temple_forerunner'):
        # The temple .fx explicitly ignores the gloss channel.
        gloss = 1.
    elif shader.startswith('env_m90_phong'):
        # Green selects how much red goes to the cube instead of direct light.
        reflection = expr('ADD', _product(mask, gloss), i.get('reflection_mask_brighten'))
        mask = _product(mask, expr('SUBTRACT', 1., gloss))
        gloss = 1.
    rgb = i.texture(spec)
    color = i.texture('color_map')
    d.opacity = i.texture('color_map', 1., alpha=True)
    if 'diffspec' in shader:
        rgb = _diffspec(i, color)
    if 'blinn_tintable' in shader and i.has_texture('tint_map'):
        color = _tint(i, color)
        if i.has_texture('alpha_map'):
            d.opacity = i.texture('alpha_map', 1., alpha=True)
    ward_power = None
    if shader in {'ward', 'ward_aniso', 'xsrf_fill_ward'}:
        reflection = i.texture(spec, 1., alpha=True)
        ward_power = expr('DIVIDE', i.get('aniso_power_x', .1), expr('MAXIMUM', channel(rgb, 1), 1.e-5))
        if shader == 'ward_aniso':
            other = expr('DIVIDE', i.get('aniso_power_y', .1), expr('MAXIMUM', channel(rgb, 2), 1.e-5))
            ward_power = expr('SQRT', _product(ward_power, other))
        mask, rgb = channel(rgb), WHITE
        d.diagnostics.append(Diagnostic('h4_ward', 'Ward roughness uses a single highlight lobe'))
    if shader.startswith('char_spartan_armor'):
        color = _armor(i, d, ctrl, alpha)
        gloss = channel(ctrl, 2)
    elif control in {'control_map_spdfgl', 'control_map_spdfglrf'} and packed:
        color = mul(WHITE, channel(ctrl, 1))
        gloss = channel(ctrl, 2)
        # The MP visor's .fx multiplies the reflection by the diffuse
        # mask (G). Despite the parameter name it does not sample A.
        reflection = channel(ctrl, 1)
    elif control == 'control_map_glsprfdf':
        mask, gloss = channel(ctrl, 1), channel(ctrl)
        color = mul(WHITE, alpha)
        if i.has_texture('selfillum_map'):
            alpha = channel(i.texture('selfillum_map'))
    elif shader == 'char_cov_layered':
        weights = i.texture('blend_map', (1., 0., 0., 1.))
        color = mul(color, channel(weights))
        for index, key in enumerate(('color_02_map', 'color_03_map'), 1):
            color = expr('ADD_COLOR', color, mul(i.texture(key), channel(weights, index)))
        rgb = mix(WHITE, rgb, alpha)
        color = mul(color, mix(WHITE, i.get('front_color', WHITE), alpha))
        if i.static:
            _static(d, 'h4_layered', 'Covenant layers use static color weights without view-dependent tint')
    elif shader.startswith('char_cov') or shader == 'char_eye_glow':
        color = mul(color, mix(WHITE, i.get('front_color', WHITE), alpha))
        d.diagnostics.append(Diagnostic('h4_cov', 'Masked iridescence uses the front-facing tint'))
    elif shader == 'glass_rgrg_control_map':
        reflection = mask
    if shader.startswith('char_visor'):
        from .halo1 import _object_color
        if _object_color(i.get('front_color', WHITE)):
            # Slot 2 colors the entire front, slot 3 colors the grazing rim.
            d.extensions['change_color'] = dict(mask=(0., 0., 1., 1.), alpha=0., mode='four_change_color',
                count=4, base=color, runtime_slots=(2,), colors=(WHITE, WHITE, i.get('front_color'), WHITE),
                multiply_layers=True)
        else:
            color = mul(color, i.get('front_color', WHITE))
        d.diagnostics.append(Diagnostic('h4_visor', 'Visor uses the front tint and main specular lobe without view-dependent colour blending'))
    if shader.startswith('char_skin'):
        d.diagnostics.append(Diagnostic('h4_skin', 'Skin keeps the base, specular and gloss maps without tension or scattering'))
    if shader.startswith('foliage'):
        d.family = 'foliage'
        d.diagnostics.append(Diagnostic('h4_foliage', 'The blue transmission mask has no static lighting equivalent'))
    if 'glass' in shader:
        d.family = 'glass'
        d.diagnostics.append(Diagnostic('h4_glass', 'Glass refraction and view-dependent cubemap alpha use destination defaults'))
    if i.has_texture('spec_detail_map') or i.has_texture('specular_detail_map'):
        mask = _product(mask, channel(i.texture(i.sampler('spec_detail_map', 'specular_detail_map'))))
        if shader == 'char_forerunner_andrew':
            reflection = expr('POWER', mask, 1. / max(i.constant('reflection_mask_gamma', 1.), 1.e-5))
    if 'colorchangemap' in shader or i.get('pcc_amount'):
        weight = (channel(i.texture(i.sampler('color_change_map', 'pcc_amount_map')))
                  if 'colorchangemap' in shader else i.get('pcc_amount'))
        color = _change(i, d, color, expr('COMBINE', weight, 0., 0.), ('Primary Change Color',))
    base = mul(color, i.get('albedo_tint', WHITE))
    detail = i.texture('color_detail_map', NEUTRAL_DETAIL)
    albedo = base
    if i.has_texture('color_detail_map'):
        albedo = mul(base, mul(detail, 2. ** 2.2))
        weight = i.get('detail_alpha_mask_specular')
        d.extensions['h4_detail_mask'] = _lerp(1., i.texture('color_detail_map', 1., alpha=True), weight) if weight else 1.
    elif weight := i.get('diffuse_alpha_mask_specular'):
        mask = _product(mask, _lerp(1., d.opacity, weight))
    gain = i.constant(('diffuse_intensity', 'visor_intensity'), 1.)
    d.base_color = mul(albedo, gain)
    d.extensions.update(h4_albedo=(base, detail), h4_diffuse=gain)
    if 'change_color' in d.extensions:
        change = d.extensions['change_color']
        uncolored = mul(change['base'], i.get('albedo_tint', WHITE))
        d.extensions['h4_uncolored'] = uncolored
        if detail != NEUTRAL_DETAIL:
            uncolored = mul(uncolored, mul(detail, 2. ** 2.2))
        change['base'] = mul(uncolored, gain)
    elif detail != NEUTRAL_DETAIL:
        d.extensions['albedo_layers'] = (mul(base, gain), detail)
    _normals(i, d)
    if i.port('specular_intensity') is not None or i.has_texture(spec):
        _specular(i, d, mask, gloss, rgb, albedo)
        if 'h4_detail_mask' in d.extensions:
            d.extensions['h4_spec_without_detail'] = d.specular_mask
            d.specular_mask = _product(_product(d.specular_mask, d.opacity), d.extensions['h4_detail_mask'])
        if ward_power is not None:
            d.specular_power = ward_power
        if shader.startswith('char_hair'):
            d.specular_power = i.constant('specular_power', 200.)
            d.diagnostics.append(Diagnostic('h4_hair', 'Hair uses the primary highlight without strand shift'))
    else:
        d.specular_intensity = 0.
    _reflection(i, d, reflection)
    _illumination(i, d, shader, albedo, ctrl, alpha)
    if shader == 'blinn_twotone_plasma':
        from .halo4_static import plasma
        plasma(i, d)


def _constant(i, d, shader):
    d.family = 'unlit'
    d.specular_intensity = 0.
    tint = i.get('albedo_tint', WHITE)
    intensity = i.constant('si_intensity', 1.)
    if shader.startswith('char_'):
        d.base_color = mul(tint, intensity)
        return
    color = i.texture('color_map')
    d.opacity = i.texture('color_map', 1., alpha=True)
    if shader == 'constant_change_color':
        color = _change(i, d, color, expr('COMBINE', i.get('pcc_amount', 1.), 0., 0.), ('Primary Change Color',))
    d.base_color = mul(mul(color, tint), i.get('diffuse_intensity', 1.))
    glow = i.texture('selfillum_map')
    if shader == 'constant_scope':
        scope = _data(i, 'scope_map')
        heat = mul(i.get('scope_heat_color', WHITE), _product(channel(scope, 1), i.get('scope_heat_intensity', 1.)))
        edge = mul(i.get('scope_edge_color', WHITE), i.get('scope_edge_intensity', 1.))
        rgb = mul(mul(glow, i.get('si_color', WHITE)), intensity)
        _emission(d, expr('ADD_COLOR', rgb, mix(heat, edge, channel(scope))), WHITE, 1.)
        d.diagnostics.append(Diagnostic('h2a_scope', 'Scope heat and edge masks use the source texels without four-tap filtering'))
        return
    if i.has_texture('intensity_map'):
        intensity_map = i.texture('intensity_map')
        d.base_color = mul(d.base_color, intensity_map)
        glow = mul(glow, intensity_map)
    _emission(d, mul(glow, d.opacity), i.constant('si_color', BLACK), intensity)
    if d.emission is not None:
        d.extensions['h4_unlit_emission'] = (glow, d.extensions['emission_rgb'][1])
    _reflection(i, d, 1.)


def _static(d, code, message):
    d.extensions['h4_static'] = True
    d.diagnostics.append(Diagnostic(code, message))


def read(source, *, source_game='halo4', allow_static=False, texture_overrides=None):
    template = source_shader(source.node_tree)
    validate_implementation(source, source_game)
    d = MaterialDescription(source_game, template)
    i = Inputs(source, d if allow_static else None, texture_overrides)
    d.two_sided = bool(i.constant('material is two-sided', False))
    mode = i.constant('blend mode', '')
    if not mode or mode == source.get('foundry_preview_blend_mode'):
        mode = source.get('foundry_material_blend_mode', 'alpha_blend' if 'glass' in template else 'opaque')
    d.blend_mode = mode
    shader = template.removeprefix('special/').removeprefix('dlc/').removeprefix('srf_').removeprefix('fi_')
    d.alpha_test = 'clip' in shader.split('_')
    threshold = 254.5 / 255 if shader == 'constant_clip' else 240 / 255 if shader == 'char_blinn_clip' else .5
    d.alpha_threshold = i.constant('clip_threshold', threshold)
    if shader == 'decals/emblem' or template in {
            'explicit_shaders/postprocess/final_composite_hologram',
            'explicit_shaders/effects/hologram_composite', 'explicit_shaders/copy/displacement_motion_blur'}:
        raise UnsupportedMaterial(f'{template} requires a native shader for runtime emblem or scene-buffer data')
    if source_game == 'halo2a' and (shader.startswith('pbr') or shader == 'ca_skybox_pbr'):
        from . import halo2a_source
        halo2a_source.surface(i, d, shader)
    elif shader == 'char_eye':
        from .halo4_static import eye
        eye(i, d)
    elif shader.startswith(('constant', 'char_constant', 'char_selfillum')) and shader != 'constant_meter':
        _constant(i, d, shader)
    elif shader.startswith(('blinn', 'phong', 'lambert', 'ward', 'ca_blinn', 'foliage', 'glass',
                            'char_blinn', 'char_glass', 'char_visor', 'char_forerunner', 'char_spartan_armor',
                            'char_cov', 'char_skin', 'char_hair', 'char_spglrfsi', 'char_eye_glow')):
        _surface(i, d, shader)
    elif allow_static:
        from .halo4_static import surface
        surface(i, d, shader)
    else:
        raise UnsupportedMaterial(f'{template} needs a specialised mapping')
    if 'vertalpha' in shader or 'vertex' in shader or 'scroll' in shader:
        d.diagnostics.append(Diagnostic('h4_dynamic', 'Vertex modulation and scrolling are held at static defaults'))
    unused = {p.name for p in source.inputs if p.is_linked and parameter_key(p.name) not in i.used
              and not p.name.endswith('_alpha') and p.links[0].from_node.type in {'TEX_IMAGE', 'TEX_ENVIRONMENT'}}
    unused.update(n.get('foundry_material_parameter') for key, n in i.samples.items()
                  if key and key not in i.used and n.image and not n.image.get('foundry_source_placeholder'))
    if unused:
        d.diagnostics.append(Diagnostic('h4_unused_maps', 'Unused or unsupported samplers include ' + ', '.join(sorted(unused))))
    lighting_note(d)
    return d


def resolve_bitmap_controls(d, builder, *, allow_static=False):
    if allow_static and d.extensions.get('h4_static'):
        builder.baker.approximate_uv_sets = True
    if 'h4_palette' in d.extensions:
        from .halo3_odst import _lookup
        table, index, color, intensity = d.extensions.pop('h4_palette')
        rgb, _ = _lookup(builder, table, index, 0.)
        d.base_color = mul(mul(rgb, color), intensity)
    if 'sword_palette' in d.extensions:
        from .halo3_odst import _lookup
        table, index, row, tint, overlay, mask = d.extensions.pop('sword_palette')
        rgb, _ = _lookup(builder, table, index, row)
        d.base_color = mul(expr('ADD_COLOR', mul(rgb, tint), overlay), mask)
    if builder.game == 'halo2' and d.emission is not None and 'h4_modulated_glow' in d.extensions:
        # Multiplying a colored base by a tint can turn every channel
        # except one off. Fit the resulting RGB to H2's emission bitmap.
        d.extensions.pop('emission_rgb', None)
    if builder.game in {'halo1', 'halo2', 'reach'} and 'h3_spec_tint' in d.extensions:
        # Zero-strength texels have no hue. Counting them as black would
        # attenuate the highlight twice on constant-tint destinations.
        tint = d.extensions.pop('h3_spec_tint')
        pixels = builder.baker.evaluate(builder.signal(tint), resample=True)[0]
        count = max(1, int((pixels.max(axis=1) > 0.).sum()))
        mean = pixels.sum(axis=0, dtype='float64') / count
        for attr in ('specular_color', 'glancing_specular_color'):
            setattr(d, attr, tuple(float(c * t) for c, t in zip(getattr(d, attr), mean)) + (1.,))
        d.diagnostics.append(Diagnostic('h4_specular_tint', 'Highlights use the mean tint of non-black specular texels'))
    if builder.game in {'halo4', 'halo2a'}:
        return
    modes = {'opaque', 'alpha_blend', 'additive'}
    if builder.game not in {'halo1', 'halo2'}:
        modes.update({'multiply', 'pre_multiplied_alpha'})
    if d.blend_mode not in modes:
        if not allow_static:
            raise UnsupportedMaterial(f'{d.blend_mode} needs a static blend approximation')
        mode = 'additive' if d.blend_mode in {'add_src_times_srcalpha', 'maximum'} else 'alpha_blend'
        if d.blend_mode == 'inv_alpha_blend':
            d.opacity = expr('SUBTRACT', 1., d.opacity)
        if d.blend_mode == 'add_src_times_srcalpha':
            _coverage(d, d.opacity)
            if d.emission is not None:
                d.emission = mul(d.emission, d.opacity)
                d.extensions.pop('h4_unlit_emission', None)
                d.extensions.pop('emission_rgb', None)
        _static(d, 'h4_blend', f'{d.blend_mode} uses {mode}. Background compositing may differ')
        d.blend_mode = mode
