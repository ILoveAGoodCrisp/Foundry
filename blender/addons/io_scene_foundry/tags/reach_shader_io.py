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
    """Keep unset and hidden upgrade slots until their visible menu is edited."""
    node = shader.group_node
    state = json.loads(node.get('foundry_reach_method', '{}'))
    if state.get('family') != render_method_family(shader) or not node.get('foundry_reach_parameters'):
        state = {}
    shader.reach_upgrade = state
    if state:
        while shader.block_options.Elements.Count > len(shader.category_parameters):
            shader.block_options.RemoveElement(shader.block_options.Elements.Count - 1)
    selected = {}
    for index, (category, options) in enumerate(shader.category_parameters.items()):
        names = list(options)
        if not names:
            continue
        socket = shader.group_node.inputs.get(category)
        value = canonical(socket.default_value) if socket is not None and socket.type == 'MENU' else None
        choice = next((name for name in names if canonical(name) == value), None)
        slot = state.get('slots', {}).get(category)
        if slot is not None and (socket is None or socket.default_value == state['inputs'].get(socket.identifier)):
            if not 0 <= slot < len(names):
                slot = -1
            choice = names[max(0, slot)]
        else:
            slot = names.index(choice) if choice is not None else None
        if slot is not None:
            while shader.block_options.Elements.Count <= index:
                shader.block_options.AddElement()
            shader.block_options.Elements[index].SelectField('short').SetStringData(str(slot))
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


def read_h3_lighting(render_method):
    """Keep explicit overrides, including dormant Phong values used by Reach's upgrader."""
    from .reach_lighting import LIGHTING_PARAMETERS
    values = {}
    for parameter in render_method.field('parameters').as_block():
        name = parameter.field('parameter name').value
        if name not in LIGHTING_PARAMETERS:
            continue
        if parameter.field('parameter type').value == 'real':
            values[name] = parameter.field('real').value
            if name == 'fresnel_curve_steepness':
                values['legacy_exponent'] = values[name]
        for row in parameter.field('animated parameters').as_block():
            data = row.field('function').as_struct().field('data').value
            if len(data) < 8:
                continue
            kind = row.field('type').value
            if kind == 'color':
                values[name] = [channel / 255. for channel in data[6:3:-1]]
            elif kind == 'value':
                values[name] = struct.unpack_from('<f', data, 4)[0]
    return values


def _angle_bytes(normal, grazing, exponent, legacy_exponent=None):
    # Reach upgrades the H3 scalar and its authored function into separate
    # records. The angle editor uses the middle record, even if the first is zero.
    if legacy_exponent is None:
        legacy_exponent = exponent
    def color(rgb):
        return bytes(max(0, min(255, round(c * 255))) for c in reversed(rgb[:3])) + bytes(1)
    header = struct.pack('<4B4sf4x4s8xI', 9, 0x24, 2, 0, color(normal), 1., color(grazing), 12)
    return header + b''.join(struct.pack('<3f', 0., 1., e) for e in (legacy_exponent, exponent, 5.)) + bytes(12)


def _converted_angle(node, lighting, defaults):
    from ..tools.shader_nodes import constant_input

    phong = node.inputs['material_model'].default_value == 'two_lobe_phong'
    normal_key, grazing_key = (('normal_specular_tint', 'glancing_specular_tint')
                               if phong else ('specular_tint', 'fresnel_color'))
    implicit = 'normal_color' not in lighting

    def current(original, *names):
        # Both the preview controls and the hidden engine constants can be edited.
        for name in names:
            value = constant_input(node.inputs.get(name))
            if value is None:
                continue
            if isinstance(original, (tuple, list)):
                value = tuple(value[:3])
                changed = any(abs(a-b) > 1e-6 for a, b in zip(value, original))
            else:
                changed = abs(value-original) > 1e-6
            if changed:
                return value
        return original

    white = (1., 1., 1.)
    normal = lighting.get('normal_color', defaults.get(normal_key, white))
    grazing = lighting.get('glancing_color', defaults.get(grazing_key, white))
    exponent = lighting.get('exponent', defaults.get('fresnel_curve_steepness', 5.))
    values = (current(normal, normal_key, 'normal_specular_color', 'specular_color_by_angle'),
              current(grazing, grazing_key, 'glancing_specular_color'),
              current(exponent, 'specular_color_exponent', 'fresnel_curve_steepness'))
    if implicit and values == (normal, grazing, exponent):
        return None
    legacy = lighting.get('legacy_exponent') if values[2] == exponent else None
    return _angle_bytes(*values, legacy_exponent=legacy)


def _write_angle(shader, data):
    node = shader.group_node
    name = 'specular_color_by_angle'
    element = shader._Element_from_field_value(shader.block_parameters, 'parameter name', name)
    row = None
    if element is not None:
        rows = element.SelectField(shader.function_parameters)
        row = shader._Element_from_field_value(rows, 'type', AnimatedParameterType.COLOR.value)
        if row is not None:
            previous = row.SelectField(shader.animated_function).Value.data_field.value
            # A fresh conversion supplies its own curve. On later builds,
            # retain independent edits made to the destination tag.
            written = node.get('foundry_written_angle')
            if written and previous.hex() != written:
                return
    element = shader._setup_parameter(None, name, 'color')
    if row is None:
        row = element.SelectField(shader.function_parameters).AddElement()
        shader._set_animated_parameter_type(row, AnimatedParameterType.COLOR)
    row.SelectField(shader.animated_function).Value.data_field.set(data)
    node['foundry_written_angle'] = data.hex()
    shader.tag_has_changes = True


def write_converted_lighting_parameter(shader, name, socket, defaults):
    """Handle derived and inherited fields before the ordinary socket writer."""
    node = shader.group_node
    if socket.is_linked or not node.get('foundry_reach_lighting'):
        return False
    if name == 'specular_color_by_angle':
        data = _converted_angle(node, json.loads(node['foundry_reach_lighting']), defaults)
        if data is not None:
            _write_angle(shader, data)
            return True
    if name not in defaults:
        return False
    value = socket.default_value
    default = defaults[name]
    if (list(value) if isinstance(default, list) else value) != default:
        return False
    # A literal roughness, even zero, changes how Reach derives Phong powers.
    shader._Element_remove_if_needed(shader.block_parameters, 'parameter name', name)
    return True


def finish_converted_lighting(shader):
    """These values are already in Reach units. Prevent another H3 upgrade on load."""
    node = shader.group_node
    if not node.get('foundry_reach_lighting') or render_method_family(shader) != 'shader':
        return
    lighting = json.loads(node['foundry_reach_lighting'])
    version = shader.render_method.SelectField('version')
    if version is not None and version.Data < 9:
        version.Data = 9
    # Reach also consults parameters outside the selected option, for example
    # roughness on diffuse surfaces and glancing roughness on Phong surfaces.
    # Keep these dormant values without replacing edits on active sockets.
    for name, value in lighting.items():
        if name in shader.shader_parameters or name in {'normal_color', 'glancing_color', 'exponent', 'legacy_exponent'}:
            continue
        kind = 'color' if isinstance(value, list) else 'real'
        element = shader._setup_parameter(value, name, kind)
        shader._setup_function_parameters(value, element, kind)


def populate_specular_curve(shader, node):
    """Expand the editor angle curve into the controls used by the Reach preview."""
    model = node.inputs.get('material_model')
    if model is None or model.default_value not in {'two_lobe_phong', 'cook_torrance', 'organism'}:
        return
    parameter = shader.shader_parameters.get('specular_color_by_angle')
    if parameter is None:
        return
    curve = shader._value_from_parameter(parameter, AnimatedParameterType.COLOR)
    if not isinstance(curve, Function) or curve.master_type != FunctionEditorMasterType.Exponent:
        return
    if curve.color_count != 2 or not curve.exponents:
        return
    exponent = curve.exponents[0]
    # On upgraded H3 tags the first exponent can still be zero. Reach's
    # angle editor reads the middle record of the three RGB graphs.
    if hasattr(curve.editor, 'to_bytes'):
        data = curve.editor.to_bytes()
        if len(data) >= 68 and data[:3] == bytes((9, 0x24, 2)) and struct.unpack_from('<I', data, 28)[0] == 12:
            exponent = struct.unpack_from('<f', data, 52)[0]
    from .reach_lighting import reach_lighting_sockets
    values = dict(normal_color=curve.colors[0], glancing_color=curve.colors[1], exponent=exponent)
    for socket, value in reach_lighting_sockets(node, values, defaults=False):
        if not socket.is_linked:
            socket.default_value = value


def to_nodes(shader,material):
    selected=selections(shader)
    shader.has_rotating_bitmaps='rotating_bitmaps' in selected.get('misc','')
    shader.shader_parameters={}
    for category,option in selected.items():shader.shader_parameters.update(shader.category_parameters[category][option])
    family = render_method_family(shader)
    if family == 'shader_decal':
        from .halo3_odst_io import normalise_parameters
        shader.shader_parameters = normalise_parameters(shader.shader_parameters, family)
    shader.true_parameters={p.ui_name:p for p in shader.shader_parameters.values()}
    shader.true_parameters.update(shader.shader_parameters)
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
