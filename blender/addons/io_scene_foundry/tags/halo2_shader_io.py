"""Classic H2 template parameter IO from the current node graph."""
from pathlib import Path
import json,math,struct
import bpy
from blam_tags import RealRgbColor, TagFile

SCHEMA=Path(__file__).parent/'definitions/halo2_mcc/shader.json'
ANIMATIONS=json.loads(SCHEMA.read_text())['enums_flags']['type_enum_2']['options']
TEMPLATE_DIRECTORY = Path('shaders/shader_templates')
DEFAULT_TEMPLATE = TEMPLATE_DIRECTORY / 'opaque/tex_bump.shader_template'


def _constant_input(node, names, default):
    if node is not None:
        for name in names:
            socket = node.inputs.get(name)
            if socket is not None:
                if socket.is_linked:
                    source = socket.links[0].from_socket
                    if source.node.type not in {'VALUE', 'RGB'}:
                        return default
                    socket = source
                value = socket.default_value
                if isinstance(default, (int, float)):
                    return value if isinstance(value, (int, float)) else default
                return (value, value, value, 1.) if isinstance(value, (int, float)) else value
    return default


def _basic_template(shader, mapping, emission, opacity):
    """Prefer stock templates whose features can be supplied by this graph."""
    alpha = mapping.get('alpha') is not None
    blended = (shader.blender_material.surface_render_method == 'BLENDED'
               and (alpha or opacity < 1.0))
    candidates = []
    if blended:
        if emission:
            candidates.append('transparent/one_alpha_env_illum')
        candidates.append('transparent/one_alpha_env')
    if alpha:
        if emission:
            candidates.append('opaque/tex_bump_illum_alpha_test')
        candidates.append('opaque/tex_bump_alpha_test')
    if emission:
        candidates.append('opaque/tex_bump_illum')
    for name in candidates:
        path = TEMPLATE_DIRECTORY / (name + '.shader_template')
        if (Path(shader.tags_dir) / path).is_file():
            return path
    return DEFAULT_TEMPLATE


def write_basic_shader(shader):
    """Map ordinary Blender materials into H2's template parameter layout."""
    from .connected_material import AnimatedParameterType

    mapping = shader._get_basic_mapping(shader.blender_material, strict=True)
    shader.group_node = mapping.get('mapping_root') or mapping.get('bsdf')
    bsdf = mapping.get('bsdf')
    emission_node = bsdf is not None and bsdf.type == 'EMISSION'
    strength = float(_constant_input(bsdf, ('Strength',) if emission_node else ('Emission Strength',),
                                    mapping.get('emission_strength', 1.0)))
    emission_color = _constant_input(bsdf, ('Color',) if emission_node else ('Emission Color', 'Emission'),
                                     (0., 0., 0., 1.))
    emission = strength > 0 and (mapping.get('self_illum') is not None or any(emission_color[:3]))
    opacity = float(_constant_input(bsdf, ('Alpha',), 1.0))
    template = _basic_template(shader, mapping, emission, opacity)
    template_path = Path(shader.tags_dir) / template
    # Respect the selected kit's actual parameter names and types. If even the
    # default template is absent, still create the requested fallback reference.
    parameter_types = {'base_map': 'bitmap', 'bump_map': 'bitmap'}
    if template_path.is_file():
        definition = TagFile.read_classic(template_path, SCHEMA.with_name('shader_template.json'))
        parameter_types = {
            p.field('name').value: p.field('type').options().current_name
            for category in definition.root().field('categories').as_block()
            for p in category.field('parameters').as_block()
        }
    root = shader.tag.root()
    shader.set_reference(root, 'template', template)
    block = root.field('parameters').as_block()
    # Generic exports own their parameters; dropping obsolete overrides also
    # removes old animations when an input is disconnected or a template changes.
    while len(block):
        block.delete(len(block) - 1)

    def parameter(name, kind):
        if parameter_types.get(name) != kind:
            return None
        p = block[block.add()]
        p.field('name').set(name)
        p.field('type').set(['bitmap', 'value', 'color', 'switch'].index(kind))
        return p

    transforms = {
        AnimatedParameterType.SCALE_UNIFORM: 'bitmap scale uniform',
        AnimatedParameterType.SCALE_X: 'bitmap scale x',
        AnimatedParameterType.SCALE_Y: 'bitmap scale y',
        AnimatedParameterType.TRANSLATION_X: 'bitmap translation x',
        AnimatedParameterType.TRANSLATION_Y: 'bitmap translation y',
    }

    def bitmap(name, node):
        if node is None or node.image is None or parameter_types.get(name) != 'bitmap':
            return
        path = shader._get_bitmap_path(node)
        if not path:
            return
        p = parameter(name, 'bitmap')
        shader.set_reference(p, 'bitmap', path)
        for kind, value in shader._function_parameters_from_node(node, 'bitmap').items():
            if kind in transforms and not shader._animated_parameter_value_is_default(kind, value):
                set_basic_animation(p, transforms[kind], value)

    def constant(name, kind, value):
        p = parameter(name, kind)
        if p is not None:
            p.field('const color' if kind == 'color' else 'const value').set(
                RealRgbColor(*value[:3]) if kind == 'color' else float(value))

    def white_bitmap(name):
        # A constant needs a neutral texture even when the selected template's
        # default is black or null (notably transparent and cutout illumination).
        p = parameter(name, 'bitmap')
        if p is not None:
            shader.set_reference(p, 'bitmap', 'shaders/default_bitmaps/bitmaps/color_white.bitmap')

    diffuse = mapping.get('diffuse')
    tint = mapping.get('albedo_tint')
    if diffuse is None and tint is not None and template.parent.name != 'transparent':
        if (p := parameter('base_map', 'bitmap')) is not None:
            from ..tools.export_bitmaps import export_solid_albedo
            shader.set_reference(p, 'bitmap', export_solid_albedo(tint, shader.bitmap_import_batch))
    else:
        bitmap('base_map', diffuse)
    bitmap('bump_map', mapping.get('normal'))
    bitmap('alpha_test_map', mapping.get('alpha'))
    bitmap('lightmap_alphatest_map', mapping.get('alpha'))
    if template.parent.name == 'transparent':
        blend_map = mapping.get('diffuse') or mapping.get('alpha')
        if blend_map is None:
            white_bitmap('alpha_blend_map')
        else:
            bitmap('alpha_blend_map', blend_map)
        bitmap('specular_map', mapping.get('specular'))
        constant('alpha_blend_opacity', 'value', opacity)
        if tint is not None:
            # The template decodes gamma 2.2 after applying this tint.
            constant('alpha_blend_color', 'color', [max(0., c) ** (1 / 2.2) for c in tint[:3]])
    if emission:
        if mapping.get('self_illum') is None:
            white_bitmap('self_illum_map')
        else:
            bitmap('self_illum_map', mapping.get('self_illum'))
        color = (1., 1., 1.) if mapping.get('self_illum') is not None else emission_color
        radiance = [max(0., channel * strength) for channel in color[:3]]
        if any(channel > 1. for channel in radiance):
            from .. import utils
            utils.print_warning('H2 basic shader export: this template clamps visible self illumination '
                                'to 1; emission above 1 cannot be represented by its color tint')
        # H2 template colors are gamma-2.2 encoded. The source shader decodes
        # after multiplying its encoded texture and tint, unlike Blender.
        constant('self_illum_color', 'color', [c ** (1 / 2.2) for c in radiance])
        constant('emissive_color', 'color', [max(0., c) ** (1 / 2.2) for c in color[:3]])
        # Emission strength is a density; H2 integrates 24 * power * area.
        # Do not divide by patch area a second time.
        constant('emissive_power', 'value', strength / 24)
    shader.tag_has_changes = True


def scalar(socket):
    if not socket.is_linked:return socket.default_value
    source=socket.links[0].from_socket
    if source.node.type in {'VALUE','RGB'}:return source.default_value
    raise ValueError(f'Cannot export edited procedural input {socket.name}; use a supported constant input')


def constant_input(socket):
    return not socket.is_linked or socket.links[0].from_node.type in {'VALUE', 'RGB'}

def color_animation_source(animation, parameter):
    data = animation.field('function').as_struct().field('data').as_block()
    return {'parameter': parameter,
            'input name': animation.field('input name').value,
            'range name': animation.field('range name').value,
            'time period': animation.field('time period').value,
            'mapping': bytes(row.field('Value').value & 255 for row in data).hex()}


def set_animation(parameter, kind, inputs, mapping):
    block = parameter.field('animation properties').as_block()
    animation = next((row for row in block if row.field('type').options().current_name == kind), None)
    if animation is None:
        animation = block[block.add()]
        animation.field('type').set(ANIMATIONS.index(kind))
    for name, value in zip(('input name', 'range name', 'time period'), inputs):
        animation.field(name).set(value)
    data = animation.field('function').as_struct().field('data').as_block()
    while len(data):
        data.delete(len(data) - 1)
    for byte in mapping:
        data[data.add()].field('Value').set(byte if byte < 128 else byte - 256)


def set_basic_animation(parameter, kind, value):
    mapping = struct.pack('<4B4f', 1, 0, 0, 0, float(value), float(value), 0.0, 0.0)
    set_animation(parameter, kind, ('', '', 0.0), mapping)


def setup_sampler_addresses(tree, group):
    """Apply each pass sampler after animation and before detail mip copies."""
    from .shader_address import setup_address

    modes = json.loads(group.get('h2_bitmap_address_modes', '{}'))
    # Older hand-authored templates predate the sampler metadata. Their
    # default_self_illumination_single_pass, default_transparent_multichannel
    # and prt_simple passes explicitly clamp these textures.
    clamped = {'illum': 'self_illum_map', 'two_alpha_env_multichannel': 'multichannel_map',
               'prt_simple': 'specular_cube_map'}.get(group.get('h2_template'))
    if clamped:
        modes.setdefault(clamped, ('clamp', 'clamp'))
    codes = {'wrap': 0, 'clamp': 1, 'clamp to edge': 1, 'border': 3, 'clamp to border': 3}
    for image in list(tree.nodes):
        if image.type != 'TEX_IMAGE':
            continue
        if image.name == 'foreground_map':
            # Foreground emblem UVs may extend beyond the image.
            setup_address(tree, image, (3, 3))
            continue
        axes = modes.get(image.name)
        if axes and len(axes) == 2 and all(axis in codes for axis in axes):
            setup_address(tree, image, tuple(codes[axis] for axis in axes))


def finish_import(shader, material, group):
    """Add editable transforms and their parameter bindings."""
    tree = material.node_tree
    root = shader.tag.root()
    parameters = {str(row.field('name').value).casefold(): row for row in root.field('parameters').as_block()}
    center = (0.5, 0.5, 0.0)
    for image in list(tree.nodes):
        if image.type != 'TEX_IMAGE':
            continue
        name = image.name
        parameter = parameters.get(name)
        vector_input = image.inputs['Vector']
        upstream = vector_input.links[0].from_node if vector_input.is_linked else None
        scale = upstream if upstream is not None and upstream.type == 'MAPPING' else None
        scale_node = tree.nodes.get(name + ' animated scale')
        if scale_node:
            scale_node['h2_animation_controls'] = json.dumps({
                axis: {'parameter': name, 'kind': 'bitmap scale ' + axis.lower()} for axis in ('X', 'Y')})
        elif scale is not None:
            scale['h2_static_scale'] = json.dumps({'parameter': name})
        if parameter is None:
            continue
        translations = {axis: shader._halo2_parameter_function(parameter, 'bitmap translation ' + axis.lower())
                        for axis in ('X', 'Y')}
        rotation = shader._halo2_parameter_function(parameter, 'bitmap rotation angle')
        if rotation is None and not any(translations.values()):
            continue

        vector = vector_input.links[0].from_socket if vector_input.is_linked else None
        if vector is None:
            coordinates = tree.nodes.new('ShaderNodeTexCoord')
            vector = coordinates.outputs['Generated' if shader.generated_uvs else 'UV']

        if rotation is not None:
            angle = tree.nodes.new('ShaderNodeMath')
            angle.name = name + ' rotation turns'
            angle.operation = 'MULTIPLY'
            # Blender UVs flip Halo's V axis, reversing the angle.
            angle.inputs[1].default_value = -math.tau
            shader._setup_input_with_function(angle.inputs[0], rotation, uses_time=True)
            angle['h2_animation_controls'] = json.dumps({
                '0': {'parameter': name, 'kind': 'bitmap rotation angle'}})
            rotate = tree.nodes.new('ShaderNodeVectorRotate')
            rotate.rotation_type = 'Z_AXIS'
            tree.links.new(angle.outputs[0], rotate.inputs['Angle'])
            if scale is not None:
                # Halo rotates then scales about the centre of the image.
                subtract = tree.nodes.new('ShaderNodeVectorMath')
                subtract.operation = 'SUBTRACT'
                subtract.inputs[1].default_value = center
                tree.links.new(scale.inputs['Vector'].links[0].from_socket, subtract.inputs[0])
                tree.links.new(subtract.outputs[0], rotate.inputs['Vector'])
                tree.links.new(rotate.outputs[0], scale.inputs['Vector'])
                add = tree.nodes.new('ShaderNodeVectorMath')
                add.operation = 'ADD'
                add.inputs[1].default_value = center
                tree.links.new(scale.outputs[0], add.inputs[0])
                vector = add.outputs[0]
            else:
                rotate.inputs['Center'].default_value = center
                tree.links.new(vector, rotate.inputs['Vector'])
                vector = rotate.outputs[0]

        if any(translations.values()):
            translation = tree.nodes.new('ShaderNodeCombineXYZ')
            translation.name = name + ' translation'
            bindings = {}
            for axis, function in translations.items():
                if function is not None:
                    shader._setup_input_with_function(translation.inputs[axis], function, uses_time=True)
                    bindings[axis] = {'parameter': name, 'kind': 'bitmap translation ' + axis.lower()}
            translation['h2_animation_controls'] = json.dumps(bindings)
            flip = tree.nodes.new('ShaderNodeVectorMath')
            flip.operation = 'MULTIPLY'
            flip.inputs[1].default_value = (1.0, -1.0, 1.0)
            tree.links.new(translation.outputs[0], flip.inputs[0])
            pan = tree.nodes.new('ShaderNodeVectorMath')
            pan.operation = 'ADD'
            tree.links.new(vector, pan.inputs[0])
            tree.links.new(flip.outputs[0], pan.inputs[1])
            vector = pan.outputs[0]
        tree.links.new(vector, vector_input)


def write_shader(shader):
    group=shader.group_node
    if group is None or not group.node_tree.get('h2_template'):
        return write_basic_shader(shader)
    metadata=json.loads(group.node_tree.get('h2_parameter_metadata','{}'))
    template=group.node_tree.get('h2_template_path')
    if 'h2_parameter_metadata' not in group.node_tree or not template:
        raise ValueError('This H2 group has no reviewed parameter-export metadata yet')
    root=shader.tag.root();shader.set_reference(root,'template',template+'.shader_template')
    block=root.field('parameters').as_block()
    # Adding template defaults invalidates existing native element handles.
    # Keep indices and resolve a fresh row for every write.
    by_name={p.field('name').value:i for i,p in enumerate(block)}
    def ensure(name):
        if name not in by_name:
            by_name[name]=block.add()
            p=block[by_name[name]];p.field('name').set(name);p.field('type').set(['bitmap','value','color','switch'].index(metadata[name]['type']))
        return block[by_name[name]]
    for name,m in metadata.items():
        s=group.inputs.get(name) or group.inputs.get(name+'.rgb')
        if s is None:continue
        if m['type']=='bitmap':
            from .detail_mip_fade import original_texture
            p=ensure(name);pending=[l.from_node for l in s.links];seen=set();texture=original_texture(s)
            while pending and texture is None:
                n=pending.pop()
                if n in seen:continue
                seen.add(n)
                if n.type in {'TEX_IMAGE','TEX_ENVIRONMENT'}:texture=n;break
                pending.extend(l.from_node for x in n.inputs for l in x.links)
            if texture is None or texture.image is None:p.field('bitmap').set(None)
            else:shader.set_reference(p,'bitmap',shader._get_bitmap_path(texture))
        else:
            if not constant_input(s):
                node = s.links[0].from_node
                animation = json.loads(node.get('h2_color_animation', '{}'))
                if (m['type'] != 'color' or animation.get('parameter') != name or
                        node.type != 'GROUP' or not node.node_tree.get('foundry_shader_function')):
                    raise ValueError(f'{name}: exporting this procedural H2 input is unsupported; use a constant input')
                # The generated graph previews the original tag mapping. Keep
                # its encoded palette and function data when writing the tag.
                parameter = ensure(name)
                parameter.field('const color').set(RealRgbColor(*s.default_value[:3]))
                set_animation(parameter, 'color',
                              (animation['input name'], animation['range name'], animation['time period']),
                              bytes.fromhex(animation['mapping']))
                continue
            value=scalar(s);p=ensure(name)
            if m['type']=='color':p.field('const color').set(RealRgbColor(*value[:3]))
            else:p.field('const value').set(float(value))
            animations=p.field('animation properties').as_block()
            for j in range(len(animations)-1,-1,-1):
                if animations[j].field('type').options().current_name in {'value','color'}:animations.delete(j)
    for n in shader.blender_material.node_tree.nodes:
        for port,b in json.loads(n.get('h2_animation_controls','{}')).items():
            s=n.inputs[int(port) if port.isdigit() else port]
            if constant_input(s):
                set_basic_animation(ensure(b['parameter']),b['kind'],scalar(s))
            else:
                raise ValueError(f'{b["parameter"]}: exporting this procedural H2 transform is unsupported; use a constant input')
        if n.get('h2_static_scale'):
            b=json.loads(n['h2_static_scale']);s=n.inputs['Scale']
            values=scalar(s)
            for j,axis in enumerate('xy'):set_basic_animation(ensure(b['parameter']),'bitmap scale '+axis,values[j])
        if n.get('h2_static_transform'):
            binding = json.loads(n['h2_static_transform'])
            if n.type == 'GROUP' and n.inputs.get('Scale Multiplier') is not None:
                multiplier = scalar(n.inputs['Scale Multiplier'])
                for axis in ('X', 'Y'):
                    set_basic_animation(ensure(binding['parameter']), 'bitmap scale ' + axis.lower(),
                                        scalar(n.inputs['Scale ' + axis]) * multiplier)
                    set_basic_animation(ensure(binding['parameter']), 'bitmap translation ' + axis.lower(),
                                        scalar(n.inputs['Translate ' + axis]))
                continue
            for socket_name, kind in (('Scale', 'scale'), ('Location', 'translation')):
                values = scalar(n.inputs[socket_name])
                for index, axis in enumerate('xy'):
                    value = values[index]
                    if binding.get('blender_uv') and kind == 'translation' and axis == 'y':
                        # A converted Mapping node stores Blender coordinates.
                        # Use the same V origin as the Texture Tiling path above.
                        value = 1. - scalar(n.inputs['Scale'])[1] - value
                    set_basic_animation(ensure(binding['parameter']), 'bitmap ' + kind + ' ' + axis, value)
    shader.tag_has_changes=True
