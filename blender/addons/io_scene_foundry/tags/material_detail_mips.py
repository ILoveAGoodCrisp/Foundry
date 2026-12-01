"""Authored detail sampler roles in H4/H2AMP surface material templates.

The allowlists follow the kit material shader sources, not bitmap usage or a
substring search for 'detail'. In particular, detail_map in energy/Forerunner
effects, skybox detail, water, control maps and emission retain their sampling.
"""
from ..rendering.material_shader_library import parameter_key, shader_key, source_shader


SURFACE_FAMILIES = (
    'srf_blinn', 'srf_phong', 'srf_ca_blinn', 'srf_ca_compact_blinn',
    'srf_ca_dirty', 'srf_ca_organic', 'srf_ca_snow', 'srf_ca_terrain',
    'srf_ca_layered', 'srf_char_blinn', 'srf_char_cov_layered',
    'srf_char_forerunner', 'srf_char_skin', 'srf_char_spartan_armor', 'srf_char_spglrfsi',
    'srf_env_m90_phong', 'srf_fi_blinn_selfillum', 'srf_forerunner_layered',
    'srf_forerunner_two_reflection', 'srf_layered',
    'srf_pbr_ca_plaster', 'srf_pbr_ca_terrain', 'srf_pbr_ice', 'srf_pbr_rock',
    'special/srf_blinn_detail_satramp', 'special/srf_ca_special_blinn_tintable',
    'special/srf_ca_special_highrise_floor', 'special/srf_matcap', 'special/srf_snow',
    'special/srf_special_flath_blend', 'special/srf_special_layered_pepera',
    'special/srf_special_scurve_rock_mossy', 'special/srf_special_temple_forerunner',
    'special/srf_special_lava_rock_dipper', 'special/srf_special_lesperance',
    'special/srf_layered_wade', 'special/srf_pbr_lockout_flood',
    'special/srf_pbr_infected_head', 'special/srf_pbr_ca_terrain',
    'special/dlc/srf_special_breach_hole',
)
DETAIL_ROLES = frozenset({
    'color_detail_map', 'color2_detail_map', 'all_layers_color_detail_map',
    'normal_detail_map', 'normal_detail_2_map', 'normal_detail_01_map',
    'normal_detail_02_map', 'normal2_detail_map', 'normal3_detail_map',
    'detail_color_map', 'detail_normal_map', 'diff_detail_map', 'detailNmMap',
    'layer0_detailNmMap', 'layer0_detailNmMap2', 'layer1_detailNmMap', 'layer2_detailNmMap',
    'up_facing_detail_color_map', 'up_facing_detail_normal_map',
})
# PBR terrain's tiled material layers supply the high-frequency colour/normal
# detail beneath macro maps. Packed combo maps and blend masks are not detail.
TERRAIN_ROLES = frozenset(
    name for layer in range(3) for name in (f'layer{layer}_coMap', f'layer_{layer}_normal_map')
)


def detail_parameters(surface):
    shader = shader_key(source_shader(surface.node_tree))
    if not any(shader == family or shader.startswith(family + '_') for family in SURFACE_FAMILIES):
        return frozenset()
    roles = DETAIL_ROLES
    if shader.startswith(('srf_pbr_ca_terrain', 'special/srf_pbr_ca_terrain')):
        roles |= TERRAIN_ROLES
    return roles


def setup_material_detail_fade(reader, tree, surface, parameters):
    """Select actual bitmap parameters, including every independent UV sample."""
    if reader.game not in {'halo4', 'halo2a'}:
        return
    roles = {parameter_key(name) for name in detail_parameters(surface)}
    if not roles:
        return
    from .detail_mip_fade import setup_detail_samples
    from ..tools.texture_source import is_camera
    eligible = {parameter_key(p.name): p for p in parameters.values()
                if p.type == 0 and parameter_key(p.name) in roles}
    samples = {}
    compiled = bool(surface.node_tree.get('foundry_source_compiled'))
    if compiled:
        tree = surface.node_tree
        for node in tree.nodes:
            name = node.get('foundry_material_parameter', '')
            if (node.type == 'TEX_IMAGE' and parameter_key(name) in eligible
                    and not node.get('foundry_preview_only') and not node.get('foundry_source_alpha')
                    and not is_camera(node)):
                samples[node] = name
    else:
        bindings = {}
        for parameter in eligible.values():
            for label in (parameter.name, parameter.ui_name):
                bindings[parameter_key(label)] = parameter.name
                bindings[parameter_key(label + '_alpha')] = parameter.name
        for port in surface.inputs:
            name = bindings.get(parameter_key(port.name.partition('.')[0]))
            if not name or not port.is_linked:
                continue
            node = port.links[0].from_node
            if node.type == 'TEX_IMAGE' and not is_camera(node):
                samples[node] = name
    setup_detail_samples(reader, tree, surface, samples.items(), raw=compiled)
