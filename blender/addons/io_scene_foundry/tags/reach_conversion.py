"""Keep a tag-backed H3 conversion editable without baking preview defaults."""
import json
from functools import lru_cache
from pathlib import Path
import struct

from .reach_parameters import read_parameters, write_parameters, upgrade_parameters, scalar, function_data, edit_constant
from .reach_upgrade import preserve_texture_options, upgrade_options, UPGRADE_VERSION


def _encode(rows):
    return json.dumps(rows, default=bytes.hex, separators=(',', ':'))


def _decode(text):
    rows = json.loads(text)
    for row in rows:
        for fn in row['functions']:
            fn['data'] = bytes.fromhex(fn['data'])
    return rows


def _input_value(port):
    if port.is_linked:
        link = port.links[0]
        node = link.from_node
        return [node.name, link.from_socket.identifier]
    if port.type in {'RGBA', 'VECTOR'}:
        return list(port.default_value)
    return getattr(port, 'default_value', None)


def _inputs(node):
    return {p.identifier: _input_value(p) for p in node.inputs
            if p.type in {'MENU', 'VALUE', 'INT', 'BOOLEAN', 'RGBA', 'VECTOR'}}


def _textures(node):
    return {n.get('foundry_shader_parameter'): n for n in node.id_data.nodes
            if n.type in {'TEX_IMAGE', 'TEX_ENVIRONMENT'} and n.get('foundry_shader_parameter')}


def _samplers(node):
    from .. import utils
    result = {}
    for key, texture in _textures(node).items():
        mapping, _ = utils.find_mapping_node(texture, node)
        result[key] = [texture.image.name if texture.image else '', getattr(texture, 'extension', ''),
                       texture.get('foundry_bitmap_filter'), _inputs(mapping) if mapping else None]
    return result


def _source_state(method, family, choices, node):
    version = method.field('version')
    return dict(family=family, version=version.value if version else 0,
                slots=[o.fields()[0].value for o in method.field('options').as_block()],
                choices=choices, inputs=_inputs(node), samplers=_samplers(node))


def remember_source(shader, node, family):
    """The group menus omit categories, change order and substitute preview choices."""
    if family not in UPGRADE_VERSION:
        return
    method = shader.render_method.struct
    choices = {name: list(options) for name, options in shader.category_parameters.items()}
    node['foundry_h3_method'] = _encode(_source_state(method, family, choices, node))
    node['foundry_h3_parameters'] = _encode(read_parameters(method))


def source_data(material, node, family):
    if family not in UPGRADE_VERSION:
        return None
    if node.get('foundry_h3_method') and node.get('foundry_h3_parameters'):
        state = json.loads(node['foundry_h3_method'])
        if state['family'] == family:
            return state, _decode(node['foundry_h3_parameters'])
        return None

    # Older .blend files recorded the imported tag and lighting controls but
    # did not yet carry the source rows. Never resolve them against Reach.
    from .imported_templates import foreign_origin, source_root
    origin = foreign_origin(material, 'template_material', 'reach') if material else None
    if not origin or origin['game'] != 'halo3' or Path(origin['path']).suffix.lower() != '.' + family:
        return None
    try:
        root = source_root(origin)
        if (root / origin['path']).is_file():
            return _legacy_source(root, origin['path'], node, family)
    except (OSError, RuntimeError, ValueError) as error:
        from .. import utils
        utils.print_warning(f'Cannot restore the original Halo 3 shader. Using the node graph. {error}')
        return None


def _legacy_source(root, path, node, family):
    from .backend import TagDocument, read_only_tags
    from ..tools.material_conversion.common import Inputs
    from ..tools.material_conversion.modern import lighting_ports
    with read_only_tags(), TagDocument(path, tags_root=root, game='halo3',
                                      must_exist=True, allow_linked_read=True) as tag:
        method = tag.tag.root().field('render_method').as_struct()
        definition = tag.reference(method, 'definition')
        if not definition or not definition.IsTagFileAccessible():
            return None
        with TagDocument(definition, tags_root=root, game='halo3', must_exist=True, allow_linked_read=True) as doc:
            choices = {c.field('category name').value: [o.field('option name').value for o in c.field('options').as_block()]
                       for c in doc.tag.root().field('categories').as_block()}
        state = _source_state(method, family, choices, node)
        rows = read_parameters(method)
    substitutions = json.loads(node.get('foundry_h3_preview_options', '{}'))
    controls = json.loads(node.get('foundry_h3_lighting_controls', '{}'))
    for (category, options), slot in zip(choices.items(), state['slots']):
        port = node.inputs.get(category)
        if port is not None and port.type == 'MENU' and options:
            baseline = options[slot] if 0 <= slot < len(options) else options[0]
            state['inputs'][port.identifier] = substitutions.get(category, (None, baseline))[1]
    inputs = Inputs(node, category='material_model')
    for key, port in lighting_ports(inputs, inputs.get('material_model', '')):
        if key in controls:
            state['inputs'][port.identifier] = controls[key]
    return state, rows


@lru_cache(maxsize=32)
def _categories(path, modified):
    from .metadata import RenderMethodDefinitionDocument
    from .backend import read_only_tags
    with read_only_tags(), RenderMethodDefinitionDocument(
            path, tags_root=path.parent.parent, game='reach', must_exist=True) as definition:
        return definition.get_defaults()


def _source_slots(source, state):
    from .halo3_shader_io import canonical
    slots = state['slots']
    for index, (name, options) in enumerate(state['choices'].items()):
        port = source.inputs.get(name)
        if port is None or port.type != 'MENU' or port.default_value == state['inputs'].get(port.identifier):
            continue
        for i, option in enumerate(options):
            if canonical(option) == canonical(port.default_value):
                slots.extend([-1] * (index + 1 - len(slots)))
                slots[index] = i
                break
    return slots


def _set_menus(target, categories, slots, builder):
    from .reach_shader_io import canonical
    from ..tools.material_conversion.model import Diagnostic
    choices = json.loads(target.node_tree['reach_option_choices'])
    selected = {}
    parameters = {}
    for (category, options), slot in zip(categories.items(), slots):
        if not options:
            continue
        choice = list(options)[max(0, slot)]
        selected[category] = choice
        parameters.update(options[choice])
        port = target.inputs.get(category)
        menu = next((v for v in choices.get(category, ()) if canonical(v) == canonical(choice)), None)
        if menu is not None and port is not None and port.type == 'MENU':
            port.default_value = menu
        elif slot > 0:
            builder.diagnostics.append(Diagnostic('native_option',
                f'Reach {category} uses {choice}. The Blender preview has no matching menu item.'))
    return selected, parameters


def _preview(target, parameters, rows, edited):
    """Read active overrides and the destination option defaults, including duplicate tints."""
    from .reach_lighting import reach_lighting_sockets
    bindings = json.loads(target.node_tree.get('reach_parameter_sockets', '{}'))
    values = {}
    for key, parameter in parameters.items():
        if not parameter.type or key in edited:
            continue
        candidates = [r for r in rows if r['parameter name'] == key]
        kind = 'argb color' if parameter.type == 5 else 'color'
        row = next((r for r in candidates if r['parameter type'] == kind), candidates[0] if candidates else None)
        if parameter.type in (1, 5):
            data = function_data(row, 'color')
            color = tuple(c / 255. for c in data[6:3:-1]) + (1.,) if data else parameter.default_color
            value = color
            if key == 'specular_color_by_angle' and len(data) >= 68 and data[:3] == bytes((9, 0x24, 2)):
                values.update(normal_color=color, glancing_color=tuple(c / 255. for c in data[18:15:-1]) + (1.,),
                              exponent=struct.unpack_from('<f', data, 52)[0])
        elif parameter.type == 2:
            value = scalar(row, parameter.default_real)
        else:
            value = row.get('int/bool', 0) if row else parameter.default_int
        values[key] = value
        ports = bindings.get(key, ())
        if not ports:
            continue
        for port in target.inputs:
            if port.is_linked:
                continue
            if port.name == ports[0]:
                if port.type == 'RGBA' and isinstance(value, tuple):
                    port.default_value = value
                elif port.type in {'VALUE', 'INT', 'BOOLEAN'} and not isinstance(value, tuple):
                    port.default_value = {'VALUE': float, 'INT': int, 'BOOLEAN': bool}[port.type](value)
            elif parameter.type == 5 and len(ports) > 1 and port.name == ports[1]:
                data = function_data(row, 'alpha')
                port.default_value = struct.unpack_from('<f', data, 4)[0] if data else parameter.default_real
    if target.inputs.get('material_model'):
        lighting = {k: values[k] for k in ('normal_color', 'glancing_color', 'exponent', 'roughness') if k in values}
        for port, value in reach_lighting_sockets(target, lighting, defaults=False):
            if not port.is_linked and port.type in {'RGBA', 'VALUE'}:
                port.default_value = value
        if 'normal_color' in lighting:
            angle = next(r for r in rows if r['parameter name'] == 'specular_color_by_angle')
            lighting['legacy_exponent'] = struct.unpack_from('<f', function_data(angle, 'color'), 40)[0]
            return lighting


def uses_first_load_fresnel(mode):
    return mode in {'PRESERVE', 'DIRECT'}


def _fresnel(rows, builder, first_load):
    """Reach recompiles the editor exponent into the runtime record on reopen."""
    from ..tools.material_conversion.model import Diagnostic
    angle = next((r for r in rows if r['parameter name'] == 'specular_color_by_angle'), None)
    data = function_data(angle, 'color')
    if len(data) != 80 or data[:3] != bytes((9, 0x24, 2)) or data[40:44] == data[52:56]:
        return
    raw, saved = struct.unpack_from('<f8xf', data, 40)
    if data[4:8] == data[16:20]:
        # Reach folds equal endpoints into a constant on reload. Changing the
        # exponent cannot affect this tint and Tool can report its default.
        message = 'Reach can reset the Fresnel exponent on reload because both specular tints are identical.'
    elif first_load:
        fn = next(f for f in angle['functions'] if f['type'] == 'color')
        fn['data'] = data[:52] + data[40:44] + data[56:]
        message = f'Using the first-load Fresnel exponent of {raw:g}. Reach normally saves {saved:g}.'
    else:
        message = (f'Reach saves a Fresnel exponent of {saved:g}. Set specular_color_exponent to {raw:g} '
                   'to match the first load of the Halo 3 tag.')
    builder.diagnostics.append(Diagnostic('reach_fresnel', message, 'info'))


def convert(source, target, project, builder, original_data, *, mode='PRESERVE', cook_texture=False):
    from ..tools.material_conversion.model import Diagnostic
    if original_data is None or not getattr(project, 'tags_directory', None):
        return False
    state, rows = original_data
    family = state['family']
    path = Path(project.tags_directory, 'shaders', family.removeprefix('shader_') + '.render_method_definition')
    if not path.is_file():
        return False
    categories = _categories(path, path.stat().st_mtime_ns)
    version = state['version']
    original = _source_slots(source, state)
    slots = upgrade_options(family, original, [len(options) for options in categories.values()], version=version)
    if mode == 'PRESERVE':
        if cook_texture and 'cook_torrance' in categories.get('material_model', {}):
            # H3 PBR and rim Fresnel slots are outside Reach's option list.
            # Select the compatible material sampler before deriving lighting.
            slots[list(categories).index('material_model')] = list(categories['material_model']).index('cook_torrance')
        for key, native, choice in preserve_texture_options(family, state['choices'], original, categories, slots):
            if family == 'shader_terrain':
                builder.diagnostics.append(Diagnostic('reach_terrain_illumination',
                    f'Reach terrain uses {choice} for {key}. This layer cannot display Halo 3 self-illumination.'))
                continue
            if family == 'shader_halogram' and choice == 'self_illum_times_diffuse':
                # Holograms use the same green-channel bypass but always use
                # the authored tint. Ignore any inactive change-color override.
                edit_constant(rows, 'primary_change_color_blend', 0.)
            builder.diagnostics.append(Diagnostic('reach_texture',
                f'Kept the Halo 3 texture input for {key} using {choice}. Reach selects {native} automatically.', 'info'))
    selected, parameters = _set_menus(target, categories, slots, builder)
    edited = {name for name, value in _samplers(source).items() if state['samplers'].get(name) != value}
    for port in source.inputs:
        if port.type == 'MENU' or port.identifier not in state['inputs']:
            continue
        value = _input_value(port)
        if value == state['inputs'][port.identifier]:
            continue
        key = port.name.partition('.')[0]
        if port.is_linked or not edit_constant(rows, key, value):
            edited.add(key)
    upgrade_parameters(family, rows, selected.get('material_model'), version=version,
                       single_lobe=family == 'shader' and len(original) > 4 and original[4] == 7)
    if 'specular_color_by_angle' in parameters:
        _fresnel(rows, builder, uses_first_load_fresnel(mode))
    angle = _preview(target, parameters, rows, edited)
    if family == 'shader_cortana':
        builder.diagnostics.append(Diagnostic('cortana_surface',
            'The stock Reach kit lacks some Cortana shader options. Check the compiled template before use.'))
    if family == 'shader_water':
        from .reach_water import setup_wave_sampler
        wave = builder.tree.nodes.get('Water wave UV')
        if wave is not None and wave.type == 'UVMAP':
            setup_wave_sampler(builder.tree, target, wave.outputs['UV'])
    target['foundry_reach_parameters'] = _encode(rows)
    target['foundry_reach_method'] = _encode(dict(family=family, slots=dict(zip(categories, slots)),
                                                  inputs=_inputs(target), edited=sorted(edited),
                                                  samplers=_samplers(target), angle=angle))
    return True


def prepare_export(shader, state):
    """Seed new tags once. Only changed controls should go through the socket writer."""
    node = shader.group_node
    method = shader.render_method.struct
    changed = {p.name for p in node.inputs if p.identifier in state['inputs']
               and _input_value(p) != state['inputs'][p.identifier]}
    bindings = json.loads(node.node_tree.get('reach_parameter_sockets', '{}'))
    edited = {name for name, sockets in bindings.items() if changed.intersection(sockets)}
    edited.update(state['edited'])
    edited.update(name for name, value in _samplers(node).items() if state['samplers'].get(name) != value)
    if changed.intersection({'normal_specular_color', 'glancing_specular_color', 'specular_color_exponent',
                             'specular_color_by_angle', 'specular_tint', 'fresnel_color', 'fresnel_curve_steepness',
                             'normal_specular_tint', 'glancing_specular_tint'}):
        edited.add('specular_color_by_angle')
    destination = str(shader.system_path)
    previous = json.loads(node.get('foundry_reach_written', '{}'))
    seed = shader.tag_is_new or previous.get('path') != destination
    reverted = set(previous.get('edited', ())) - edited
    if seed:
        # The first build may be replacing a previously converted shader.
        write_parameters(method, _decode(node['foundry_reach_parameters']))
        method.field('version').set(UPGRADE_VERSION[state['family']])
        if method.field('sort layer').value == 'invalid':
            method.field('sort layer').set('normal')
    elif reverted:
        # Restore the precise original rows when the user undoes an edit.
        # Keep edits to independent parameters in the destination tag.
        current = read_parameters(method)
        rows = [r for r in current if r['parameter name'] not in reverted]
        for index, row in enumerate(_decode(node['foundry_reach_parameters'])):
            if row['parameter name'] in reverted:
                rows.insert(index, row)
        write_parameters(method, rows)
    if (seed or 'specular_color_by_angle' in reverted) and 'foundry_written_angle' in node:
        del node['foundry_written_angle']
    written = _encode(dict(path=destination, edited=sorted(edited)))
    if 'specular_color_by_angle' in edited and state['angle']:
        from .reach_shader_io import _converted_angle, _write_angle
        _write_angle(shader, _converted_angle(node, state['angle'], {}))
        edited.remove('specular_color_by_angle')

    # Continue to export linked images to the destination project. Updating a
    # reference alone must leave its flags, filter, UV functions and order intact.
    from ..tools.texture_source import is_camera
    textures = _textures(node)
    for row in method.field('parameters').as_block():
        name = row.field('parameter name').value
        texture = textures.get(name)
        if name in edited or texture is None or row.field('parameter type').value != 'bitmap':
            continue
        if is_camera(texture):
            shader._camera_node_parameters.add(name)
        elif row.field('bitmap').value and texture.image:
            existing = Path(shader.tags_dir, row.field('bitmap').value[1] + '.bitmap')
            if existing.is_file() and not getattr(shader, 'update_bitmaps', False) and not texture.image.is_dirty:
                continue
            path = shader._get_bitmap_path(texture)
            if path:
                shader.set_reference(row, 'bitmap', path)
    return edited, written
