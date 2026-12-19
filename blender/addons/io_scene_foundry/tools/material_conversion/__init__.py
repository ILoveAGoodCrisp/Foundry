"""Shared conversion entry point and game-adapter registry.

Readers describe the current graph; destination writers share numerical rules.
Matching native templates take precedence over static semantic conversion.
"""
from importlib import import_module
import json

from ... import utils
from ..shader_nodes import surface_links
from .model import GAME_PROFILES, GEN3_GAMES, MATERIAL_GAMES, LINEAR_SOURCES, ConversionResult, ConversionPlan, MaterialDescription, Diagnostic, Status, UnsupportedMaterial


REPORT_KEY = 'foundry_material_conversion_report'
ERROR_KEY = 'foundry_material_conversion_error'


def reset_conversion_metadata(material, source=None):
    """Keep reports and native settings in sync when replacing an entire graph."""
    if source is not None:
        from ...tags.shader_materials import copy_shader_materials
        copy_shader_materials(source, material)
    for key in (REPORT_KEY, ERROR_KEY, 'foundry_material_source_game', 'foundry_material_target_game',
                'foundry_material_source_shader_path', 'foundry_material_conversion_notes', 'foundry_h3_render_settings',
                'foundry_source_physics_material'):
        if source is not None and key in source:
            material[key] = source[key]
        elif key in material:
            del material[key]


def surface_nodes(material):
    """Find actual surfaces through known preview wrappers, not arbitrary mixes."""
    if material.node_tree is None:
        return
    pending = [link.from_node for link in surface_links(material.node_tree)]
    seen = set()
    while pending:
        node = pending.pop()
        if node in seen:
            continue
        seen.add(node)
        if node.type == 'REROUTE':
            pending.extend(link.from_node for link in node.inputs[0].links)
        elif node.type == 'GROUP' and node.node_tree and (
                node.node_tree.name in {'Foundry Node', 'Halo 1 Emissive', 'Halo 2 Emissive', 'Halo Emissive', 'Halo Backface', 'Halo Invisible'}
                or node.node_tree.get('foundry_h2_source_group') in {'Foundry Node', 'Halo 2 Emissive'}):
            port = node.inputs.get('Shader')
            if port is not None:
                pending.extend(link.from_node for link in port.links)
        else:
            yield node


def detect_game(material):
    from .halo2 import recognizes
    games = set()
    for node in surface_nodes(material):
        if recognizes(node):
            games.add('halo2')
        elif node.type == 'GROUP' and node.node_tree:
            game = node.node_tree.get('foundry_material_game')
            if game in GAME_PROFILES:
                games.add(game)
            else:
                for prefix, game in (('foundry_h1.', 'halo1'), ('foundry_h3odst.', 'halo3odst'),
                                     ('foundry_h3.', 'halo3'), ('foundry_reach.', 'reach')):
                    if node.node_tree.name.startswith(prefix):
                        games.add(game)
    # Graph identity takes precedence over provenance from an earlier conversion.
    if len(games) == 1:
        return games.pop()
    if not games:
        return material.get('foundry_material_target_game', material.get('foundry_material_source_game', ''))
    return ''


def record_result(material, result):
    material[REPORT_KEY] = json.dumps(result.as_dict())
    if result.status in {Status.UNSUPPORTED, Status.FAILED}:
        material[ERROR_KEY] = '; '.join(d.message for d in result.diagnostics if d.severity == 'error')
    elif result.converted and ERROR_KEY in material:
        del material[ERROR_KEY]
    if result.status == Status.FAILED:
        for diagnostic in result.diagnostics:
            utils.print_warning(f'{material.name}: {diagnostic.message}')
    return result


def _finish_metadata(material, source_game, target_game, template=''):
    material['foundry_material_source_game'] = source_game
    material['foundry_material_target_game'] = target_game
    if hasattr(material, 'nwo'):
        if material.nwo.shader_path:
            material['foundry_material_source_shader_path'] = material.nwo.shader_path
        # Avoid the shader-path update callback reimporting the foreign tag.
        material.nwo['shader_path'] = ''
        if 'shader_material_defaults' in material.nwo:
            del material.nwo['shader_material_defaults']
        material.nwo.prev_shader_path = ''
        material.nwo.material_shader = ''
        material.nwo.uses_blender_nodes = True
        if hasattr(material.nwo, 'set_shader_type') and target_game not in {'halo4', 'halo2a'}:
            kind = 'shader_environment' if target_game == 'halo1' else 'shader'
            if template.startswith('foundry_'):
                kind = template.split('.', 1)[-1]
            material.nwo.set_shader_type('.' + kind, target_game)


def convert_material(material, source_game=None, target_game='halo4', *, project=None, layout=True,
                     fallback='SURFACE', h3_mode='PRESERVE'):
    source_game = source_game or detect_game(material)
    result = ConversionResult(source_game, target_game)
    if material.library is not None or not material.is_editable:
        result.status = Status.UNSUPPORTED
        result.diagnostics.append(Diagnostic('linked_material', 'Make the linked material local before converting', 'error'))
        return result  # Never mutate a linked datablock, even its report.
    if target_game not in GAME_PROFILES:
        result.status = Status.UNSUPPORTED
        result.diagnostics.append(Diagnostic('unknown_game', 'The destination game could not be identified', 'error'))
        return record_result(material, result)
    if source_game == target_game:
        return result
    if fallback not in {'KEEP', 'SURFACE'}:
        result.status = Status.UNSUPPORTED
        result.diagnostics.append(Diagnostic('fallback_policy', 'Unknown specialised-material fallback policy', 'error'))
        return record_result(material, result)
    source_profile = GAME_PROFILES.get(source_game)
    target_profile = GAME_PROFILES[target_game]
    project = project or utils.get_project(use_external=False)

    builder = None
    preserve_compiled = False
    tree = material.node_tree
    try:
        sources = list(surface_nodes(material))
        # A generic surface cannot reconstruct private material samplers or a
        # modified shader implementation. Keep the graph on mapping errors.
        preserve_compiled = source_game in MATERIAL_GAMES and any(
            s.type == 'GROUP' and s.node_tree and s.node_tree.get('foundry_source_compiled') for s in sources)
        reader = import_module('.' + source_profile.reader, __name__) if source_profile else None
        if len(sources) != 1 or reader is None or not reader.recognizes(sources[0]):
            from ..material_game_mapping import convert_preview
            return convert_preview(material, source_game, target_game, project, layout=layout)
        writer = import_module('.' + target_profile.writer, __name__)
        source = sources[0]
        from .families import family, direct, approximate, FAMILY_CAPABILITIES
        result.family = family(source)
        from .graph import GraphBuilder, validate_static
        original_nodes = set(tree.nodes)
        builder = GraphBuilder(tree, project.data_directory if project else None, target_game)
        target = direct(source, source_game, target_game, builder, project=project, material=material,
                        h3_mode=h3_mode, allow_static=fallback == 'SURFACE')
        is_direct = target is not None
        if is_direct:
            from .common import Inputs, name
            inputs = Inputs(target)
            blend = inputs.constant(('blend_mode', 'blend mode'), '')
            if (not blend or blend == target.get('foundry_preview_blend_mode')
                    or (source.node_tree.get('foundry_source_compiled') and blend == 'opaque'
                        and 'foundry_material_blend_mode' not in source and material.surface_render_method == 'BLENDED')):
                blend = target.get('foundry_material_blend_mode', 'alpha_blend' if material.surface_render_method == 'BLENDED' else 'opaque')
            description = MaterialDescription(source_game, name(source), family=result.family, blend_mode=blend)
            plan = ConversionPlan(target_game, name(target), description, list(builder.diagnostics), strategy=builder.strategy)
        else:
            keep_displacement = (source_game in MATERIAL_GAMES and fallback == 'SURFACE'
                                 and source.node_tree.get('foundry_source_instance'))
            if any(socket.is_linked and socket.type != 'SHADER'
                   and not (keep_displacement and socket.name == 'Displacement') for socket in source.outputs):
                raise UnsupportedMaterial('This surface has extra outputs that need an explicit target mapping')
            reader_options = {}
            omitted_inputs = ()
            read_source = source
            if source_game == 'halo1' and fallback == 'SURFACE':
                if result.family in {'surface', 'glass'}:
                    reader.prepare_permutations(material, builder)
                    reader_options['texture_overrides'] = builder.texture_overrides
                elif result.family == 'water' and reader.animated_ripples(source):
                    omitted_inputs = ('ripples maps',)
            elif source_game == 'halo2' and fallback == 'SURFACE':
                static_values = reader.prepare_static_inputs(source, builder)
                reader_options['static_values'] = static_values
                omitted_inputs = static_values.keys()
            elif source_game in LINEAR_SOURCES and fallback == 'SURFACE':
                from . import halo3
                read_source = halo3.static_inputs(source, builder)
            if source_game in MATERIAL_GAMES:
                from . import halo4_source
                reader_options['allow_static'] = fallback == 'SURFACE'
                reader_options['texture_overrides'] = builder.texture_overrides
                omitted_inputs = halo4_source.preview_inputs(read_source)
            validate_static(read_source, texture_overrides=builder.texture_overrides, omitted_inputs=omitted_inputs)
            used_fallback = False
            if source_game in MATERIAL_GAMES or result.family in {'surface', 'glass', 'foliage', 'hologram'}:
                try:
                    description = reader.read(material, read_source, source_game=source_game, **reader_options)
                except UnsupportedMaterial:
                    if fallback != 'SURFACE' or source_game in MATERIAL_GAMES or result.family == 'surface':
                        raise
                    description = approximate(material, read_source, source_game, result.family)
                    used_fallback = True
            elif fallback == 'SURFACE':
                description = approximate(material, read_source, source_game, result.family)
                used_fallback = True
            else:
                rule = FAMILY_CAPABILITIES[result.family]
                raise UnsupportedMaterial(f'{rule.label} has no compatible native template for this pair. {rule.losses}')
            if source_game == 'halo2':
                reader.resolve_bitmap_controls(description, builder)
            elif source_game in MATERIAL_GAMES:
                halo4_source.resolve_bitmap_controls(description, builder, allow_static=fallback == 'SURFACE')
                used_fallback = description.extensions.get('h4_static', False)
            elif source_game in GEN3_GAMES:
                from . import halo3
                halo3.resolve_bitmap_controls(description, builder)
            description.diagnostics.extend(builder.diagnostics)
            plan = writer.plan(description, project, target_game=target_game)
            if used_fallback or read_source != source or builder.texture_overrides or reader_options.get('static_values'):
                plan.strategy = 'static_fallback'
            elif result.family in {'glass', 'foliage', 'hologram'}:
                plan.strategy = 'semantic_family'
                plan.diagnostics.append(Diagnostic('family_mapping', f'{result.family.title()} uses reviewed static surface controls; destination lighting and transparency rules apply'))
            if (source_game not in LINEAR_SOURCES and source_game not in {'halo1', 'halo2'} and description.extensions.get('change_color')
                    and target_game not in {'halo3', 'halo3odst', 'reach'}
                    and plan.template != 'foundry_h1.shader_model'):
                plan.diagnostics.append(Diagnostic('change_color', 'Static change colours are baked; runtime colour controls require a compatible destination family'))
            target = writer.write(plan, builder)
        target.location = source.location
        output = next(s for s in target.outputs if s.type == 'SHADER')
        # All conversion and file work has succeeded before touching source links.
        destinations = []
        keep_source = False
        for socket in source.outputs:
            if not socket.is_linked:
                continue
            replacement = output if socket.type == 'SHADER' else None
            if is_direct:
                replacement = next((s for s in target.outputs
                                    if s.name == socket.name and s.type == socket.type), replacement)
            if replacement is None:
                # Keep auxiliary preview links alive when the new template only exposes a surface.
                keep_source = True
                plan.diagnostics.append(Diagnostic('preview_output', f'{socket.name} still uses the source group for preview only'))
                continue
            destinations.extend((replacement, link.to_socket) for link in socket.links)
    except Exception as exc:
        if builder is not None:
            for node in set(tree.nodes) - original_nodes:
                tree.nodes.remove(node)
            builder.rollback()
        result.status = Status.UNSUPPORTED if isinstance(exc, ValueError) else Status.FAILED
        result.diagnostics.append(Diagnostic('conversion_failed', str(exc), 'error'))
        if fallback == 'SURFACE' and not preserve_compiled:
            from .fallback import build_fallback
            try:
                return build_fallback(material, source_game, target_game, project, str(exc), layout=layout)
            except Exception as error:
                result.status = Status.FAILED
                result.diagnostics.append(Diagnostic('fallback_failed', str(error), 'error'))
        return record_result(material, result)

    for output, destination in destinations:
        tree.links.new(output, destination)
    if is_direct and source_game in {'halo3', 'halo3odst'} and target_game == 'reach':
        from .modern import remap_animation
        try:
            remap_animation(source, target)
        except (AttributeError, KeyError, RuntimeError, TypeError, ValueError) as error:
            keep_source = True
            plan.diagnostics.append(Diagnostic('animation', f'Could not transfer all socket animation: {error}'))
    else:
        material.surface_render_method = 'BLENDED' if plan.description.blend_mode != 'opaque' else 'DITHERED'
    if not keep_source:
        tree.nodes.remove(source)
    if source_game in GEN3_GAMES or (source_game in {'halo1', 'halo2', 'halo4', 'halo2a'} and not is_direct):
        # Discard the temporary channel math and permutation samplers, but
        # leave pre-existing user nodes, source images and drivers untouched.
        from ..shader_nodes import connected_nodes
        for node in set(tree.nodes) - original_nodes - set(connected_nodes(tree)):
            tree.nodes.remove(node)
        builder.discard_unused_images()
    result.template = plan.template
    result.strategy = plan.strategy
    result.diagnostics = plan.diagnostics + [Diagnostic('texture_bake', note) for note in sorted(builder.baker.notes)]
    return finish_conversion(material, result, project=project, layout=layout)


def _convert_classic_emission(material, result):
    """Keep baked emission on the material, independent of visible self-illumination."""
    from ...rendering.lighting import convert_emissive_power

    nwo = getattr(material, 'nwo', None)
    if not hasattr(nwo, 'material_props') or material.get('foundry_material_target_game') == result.target_game:
        return
    emission = next((p for p in nwo.material_props if p.type == 'emissive'), None)
    if emission is not None:
        emission.material_lighting_emissive_power = convert_emissive_power(
            emission.material_lighting_emissive_power, emission.material_lighting_emissive_color,
            result.source_game, result.target_game)
        if result.source_game == 'halo2' and emission.material_lighting_emissive_half_life > 0:
            result.diagnostics.append(Diagnostic('emissive_half_life',
                'Halo 2 half-life is retained in Material Attributes. The destination uses its own attenuation.'))
    if result.target_game == 'halo2':
        from .halo2 import set_lightmap_emission
        for node in surface_nodes(material):
            set_lightmap_emission(node, emission)


def finish_conversion(material, result, *, project, layout):
    """Commit destination metadata and record any non-fatal preview issues."""
    # Only change lighting units once the surface (including any fallback) has succeeded.
    if result.source_game in {'halo1', 'halo2'}:
        _convert_classic_emission(material, result)
    if hasattr(material, 'nwo'):
        from .global_materials import convert_global_materials
        convert_global_materials(material, result, project)
    _finish_metadata(material, result.source_game, result.target_game, result.template)
    try:
        utils.update_foundry_material(material, result.target_game, arrange_nodes=False)
        if layout:
            from ..node_layout import layout_nodes
            layout_nodes(material.node_tree)
    except Exception as exc:
        result.diagnostics.append(Diagnostic('preview_refresh', f'Converted nodes, preview refresh failed: {exc}'))
    result.status = Status.APPROXIMATE if any(d.severity != 'info' for d in result.diagnostics) else Status.CONVERTED
    return record_result(material, result)
