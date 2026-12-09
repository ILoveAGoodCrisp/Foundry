"""Shared conversion entry point and game-adapter registry.

Readers describe the current graph; destination writers share numerical rules.
Matching native templates take precedence over static semantic conversion.
"""
from importlib import import_module
import json

from ... import utils
from ..shader_nodes import surface_links
from .model import GAME_PROFILES, ConversionResult, ConversionPlan, MaterialDescription, Diagnostic, Status, UnsupportedMaterial


REPORT_KEY = 'foundry_material_conversion_report'
ERROR_KEY = 'foundry_material_conversion_error'


def reset_conversion_metadata(material, source=None):
    """Keep reports and native settings in sync when replacing an entire graph."""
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
                node.node_tree.name in {'Foundry Node', 'Halo 2 Emissive', 'Halo Emissive', 'Halo Backface', 'Halo Invisible'}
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
        material.nwo.prev_shader_path = ''
        material.nwo.material_shader = ''
        material.nwo.uses_blender_nodes = True
        if hasattr(material.nwo, 'set_shader_type') and target_game not in {'halo4', 'halo2a'}:
            kind = 'shader_environment' if target_game == 'halo1' else 'shader'
            if template.startswith('foundry_'):
                kind = template.split('.', 1)[-1]
            material.nwo.set_shader_type('.' + kind, target_game)


def convert_material(material, source_game=None, target_game='halo4', *, project=None, layout=True, fallback='SURFACE'):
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
    tree = material.node_tree
    try:
        sources = list(surface_nodes(material))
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
        target = direct(source, source_game, target_game, builder, project=project)
        is_direct = target is not None
        if is_direct:
            from .common import Inputs, name
            inputs = Inputs(target)
            description = MaterialDescription(source_game, name(source), family=result.family,
                blend_mode=inputs.constant(('blend_mode', 'blend mode'), 'opaque') or target.get('foundry_material_blend_mode', 'alpha_blend' if material.surface_render_method == 'BLENDED' else 'opaque'))
            plan = ConversionPlan(target_game, name(target), description, list(builder.diagnostics), strategy=builder.strategy)
        else:
            if any(socket.is_linked and socket.type != 'SHADER' for socket in source.outputs):
                raise UnsupportedMaterial('This surface has extra outputs that need an explicit target mapping')
            validate_static(source)
            used_fallback = False
            if result.family in {'surface', 'glass', 'foliage', 'hologram'}:
                try:
                    description = reader.read(material, source, source_game=source_game)
                except UnsupportedMaterial:
                    if fallback != 'SURFACE' or result.family == 'surface':
                        raise
                    description = approximate(material, source, source_game, result.family)
                    used_fallback = True
            elif fallback == 'SURFACE':
                description = approximate(material, source, source_game, result.family)
                used_fallback = True
            else:
                rule = FAMILY_CAPABILITIES[result.family]
                raise UnsupportedMaterial(f'{rule.label} has no compatible native template for this pair. {rule.losses}')
            plan = writer.plan(description, project, target_game=target_game)
            if used_fallback:
                plan.strategy = 'static_fallback'
            elif result.family in {'glass', 'foliage', 'hologram'}:
                plan.strategy = 'semantic_family'
                plan.diagnostics.append(Diagnostic('family_mapping', f'{result.family.title()} uses reviewed static surface controls; destination lighting and transparency rules apply'))
            if (description.extensions.get('change_color') and target_game not in {'halo3', 'halo3odst', 'reach'}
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
                plan.diagnostics.append(Diagnostic('preview_output', f'{socket.name} still uses the source group'))
                continue
            destinations.extend((replacement, link.to_socket) for link in socket.links)
    except Exception as exc:
        if builder is not None:
            for node in set(tree.nodes) - original_nodes:
                tree.nodes.remove(node)
            builder.rollback()
        result.status = Status.UNSUPPORTED if isinstance(exc, ValueError) else Status.FAILED
        result.diagnostics.append(Diagnostic('conversion_failed', str(exc), 'error'))
        if fallback == 'SURFACE':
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
        material.surface_render_method = 'BLENDED' if description.blend_mode != 'opaque' else 'DITHERED'
    if not keep_source:
        tree.nodes.remove(source)
    result.template = plan.template
    result.strategy = plan.strategy
    result.diagnostics = plan.diagnostics + [Diagnostic('texture_bake', note) for note in sorted(builder.baker.notes)]
    return finish_conversion(material, result, layout=layout)


def finish_conversion(material, result, *, layout):
    """Commit destination metadata and record any non-fatal preview issues."""
    _finish_metadata(material, result.source_game, result.target_game, result.template)
    try:
        utils.update_foundry_material(material, result.target_game, arrange_nodes=False)
        if layout:
            from ..node_layout import layout_nodes
            layout_nodes(material.node_tree)
    except Exception as exc:
        result.diagnostics.append(Diagnostic('preview_refresh', f'Converted nodes, preview refresh failed: {exc}'))
    result.status = Status.APPROXIMATE if result.diagnostics else Status.CONVERTED
    return record_result(material, result)
