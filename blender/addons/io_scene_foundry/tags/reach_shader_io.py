"""Reach render methods use native category order and saved socket bindings.

In particular, glass has a wetness category before opacity and custom's simple
albedo is distinct from multiply_map. Reach must not use shared Python enums
to address those native option blocks.
"""
import json
import struct
from .. import utils
from .connected_material import AnimatedParameterType, Function, FunctionEditorMasterType
from .halo3_shader_io import render_method_family, selections
from .shader_preview_limits import engine_only_limit

FAMILIES = frozenset(('shader','shader_cortana','shader_custom','shader_decal',
    'shader_foliage','shader_fur','shader_fur_stencil','shader_glass',
    'shader_halogram','shader_mux','shader_mux_material','shader_screen',
    'shader_skin','shader_terrain','shader_water'))

def canonical(name):
    return {'from_opacity_alpha_and_albedo_alpha':'from_opacity_map_alpha_and_albedo_alpha'}.get(name,name)

def apply_options(shader):
    """Export visible menu selections, without imported option snapshots."""
    selected = {}
    for index, (category, options) in enumerate(shader.category_parameters.items()):
        names = list(options)
        if not names:
            continue
        socket = shader.group_node.inputs.get(category)
        value = canonical(socket.default_value) if socket is not None and socket.type == 'MENU' else None
        choice = next((name for name in names if canonical(name) == value), None)
        if choice is not None:
            while shader.block_options.Elements.Count <= index:
                shader.block_options.AddElement()
            shader.block_options.Elements[index].SelectField('short').SetStringData(str(names.index(choice)))
        else:
            # No authoring control: leave an existing destination value alone.
            raw = shader._option_value_from_index(index)
            choice = names[raw] if 0 <= raw < len(names) else names[0]
        selected[category] = choice
    return selected


def populate(shader,tree,node):
    bindings=json.loads(node.node_tree.get('reach_parameter_sockets','{}'))
    for name,parameter in shader.shader_parameters.items():
        ports=[node.inputs.get(s) for s in bindings.get(name,[])]
        if not ports or ports[0] is None:continue
        if parameter.type==0:
            texture=shader.group_set_image(tree,node,parameter,specified_input=ports[0].name)
            if texture is not None and len(ports)>1 and ports[1] is not None:
                if texture.type=='TEX_ENVIRONMENT':
                    alpha=tree.nodes.new('ShaderNodeTexImage');alpha.image=texture.image
                    tree.links.new(alpha.outputs['Alpha'],ports[1])
                else:tree.links.new(texture.outputs['Alpha'],ports[1])
        else:
            kind=AnimatedParameterType.COLOR if parameter.type in {1,5} else AnimatedParameterType.VALUE
            # RGB defaults are RGBA tuples; ARGB defaults are (RGBA, alpha)
            # pairs. Only the separate alpha socket should use for_alpha.
            # Some option branches expose separate inputs with the same UI
            # name (notably blend_alpha). Every consumer needs the value;
            # inputs.get() alone only populates the first branch.
            value=shader._value_from_parameter(parameter,kind)
            for port in node.inputs:
                if port.name==ports[0].name:
                    shader._setup_input_with_function(port,value,color_no_alpha=parameter.type==1)
            if parameter.type==5 and len(ports)>1 and ports[1] is not None:
                alpha=shader._value_from_parameter(parameter,AnimatedParameterType.ALPHA)
                for port in node.inputs:
                    if port.name==ports[1].name:
                        shader._setup_input_with_function(port,alpha,for_alpha=True)
    populate_specular_curve(shader, node)


def write_converted_specular_curve(shader, socket, tag_type):
    """Supply Reach's angle curve from the separate H3 Cook-Torrance colours."""
    from ..tools.shader_nodes import constant_input

    if shader.blender_material.get('foundry_material_source_game') not in {'halo3', 'halo3odst'}:
        return False
    ports = shader.group_node.inputs
    model = ports.get('material_model')
    if socket.is_linked or model is None or model.default_value not in {'cook_torrance', 'organism'}:
        return False
    name = 'specular_color_by_angle'
    element = shader._Element_from_field_value(shader.block_parameters, 'parameter name', name)
    if element is not None:
        for row in element.SelectField(shader.function_parameters).Elements:
            if row.SelectField('type').Value == AnimatedParameterType.COLOR.value:
                # An existing authored curve takes precedence over the unused white socket.
                return True
    normal = constant_input(ports.get('specular_tint'))
    grazing = constant_input(ports.get('fresnel_color'))
    exponent = constant_input(ports.get('fresnel_curve_steepness'))
    if normal is None or grazing is None or exponent is None:
        return False

    element = shader._setup_parameter(normal, name, tag_type)
    row = element.SelectField(shader.function_parameters).AddElement()
    shader._set_animated_parameter_type(row, AnimatedParameterType.COLOR)
    field = row.SelectField(shader.animated_function)
    # Native clamped two-colour exponent mapping. The header holds the colour
    # slots and exclusion bounds, followed by three identical RGB graphs.
    header = struct.pack('<4B4xf8x2fI', 9, 0x24, 2, 0, 1., .001, .002, 12)
    graph = struct.pack('<3f', 0., 1., exponent)
    field.Value.data_field.set(header + graph * 3 + bytes(12))
    function = field.Value
    function.SetColor(0, shader._GameColor_from_RGB(*normal[:3]))
    function.SetColor(1, shader._GameColor_from_RGB(*grazing[:3]))
    return True


def populate_specular_curve(shader, node):
    """Expand Reach's authored Cook-Torrance curve into its shader constants.

    The tag UI stores the two tints and exponent in specular_color_by_angle.
    The renderer uses the hidden specular_tint, fresnel_color and
    fresnel_curve_steepness parameters instead. Reading their option defaults
    loses the authored curve, including curves inherited from a parent shader.
    Change-colour albedo overrides the tints, but still needs this exponent.
    """
    model = node.inputs.get('material_model')
    if model is None or model.default_value not in {'cook_torrance', 'organism'}:
        return
    parameter = shader.shader_parameters.get('specular_color_by_angle')
    if parameter is None:
        return
    curve = shader._value_from_parameter(parameter, AnimatedParameterType.COLOR)
    if not isinstance(curve, Function) or curve.master_type != FunctionEditorMasterType.Exponent:
        return
    if curve.color_count != 2 or not curve.exponents:
        return
    for name, value in (
            ('specular_tint', (*curve.colors[0][:3], 1.0)),
            ('fresnel_color', (*curve.colors[1][:3], 1.0)),
            ('fresnel_curve_steepness', curve.exponents[0])):
        socket = node.inputs.get(name)
        if socket is not None:
            socket.default_value = value

def to_nodes(shader,material):
    selected=selections(shader)
    shader.has_rotating_bitmaps='rotating_bitmaps' in selected.get('misc','')
    shader.shader_parameters={}
    for category,option in selected.items():shader.shader_parameters.update(shader.category_parameters[category][option])
    shader.true_parameters={p.ui_name:p for p in shader.shader_parameters.values()}
    shader.true_parameters.update(shader.shader_parameters)
    family = render_method_family(shader)
    group_name = 'foundry_reach.' + family
    group = utils.add_node_from_resources('reach_nodes', group_name)
    if group is None:
        raise RuntimeError(f'Missing compatible Reach shader group {group_name} in reach_nodes.blend')
    material.use_nodes = True
    tree = material.node_tree
    tree.nodes.clear()
    root = tree.nodes.new('ShaderNodeGroup')
    root.node_tree = group
    if root.node_tree is None:
        raise RuntimeError(f'Blender could not assign Reach shader group {group_name} to {material.name}')
    choices = json.loads(group['reach_option_choices'])
    unsupported=json.loads(root.node_tree.get('reach_unsupported_options','{}'));preview={}
    for category,option in selected.items():
        port=root.inputs.get(category)
        if port is None or port.type!='MENU':continue
        allowed=choices.get(category,[])
        target=next((o for o in allowed if canonical(o)==canonical(option)),None)
        if target is None:continue
        port.default_value=target;preview[category]=target
        # if option in unsupported.get(category,[]) and not engine_only_limit('reach',family,category,option):
        #     utils.print_warning(f'Reach {family}/{category}/{option}: limited preview; source option and parameters are preserved. See group limitations.')
    root['foundry_source_game']='reach'
    populate(shader,tree,root)
    from .reach_sampling import setup_sampling
    setup_sampling(shader,tree,root,selected)
    from .shader_address import finalize_addresses
    finalize_addresses(tree)
    from .detail_mip_fade import setup_detail_fade
    setup_detail_fade(shader,tree,root)
    if family in {'shader_cortana','shader_water','shader_fur_stencil'} or selected.get('blend_mode','opaque')!='opaque' or selected.get('alpha_test','none') not in {'none','off'}:
        material.surface_render_method='BLENDED'
    out=tree.nodes.new('ShaderNodeOutputMaterial');tree.links.new(root.outputs['Shader'],out.inputs['Surface'])
    from .connected_material import add_change_color_attributes
    add_change_color_attributes(shader,tree,root)
    return root
