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
            kind = template.split('.', 1)[-1] if template.startswith('foundry_') else 'shader'
            material.nwo.set_shader_type('.' + kind, target_game)


def convert_material(material, source_game=None, target_game='halo4', *, project=None, layout=True, fallback='KEEP'):
    source_game = source_game or detect_game(material)
    result = ConversionResult(source_game, target_game)
    if material.library is not None:
        result.status = Status.UNSUPPORTED
        result.diagnostics.append(Diagnostic('linked_material', 'Make the linked material local before converting', 'error'))
        return result  # Never mutate a linked datablock, even its report.
    if not source_game or source_game not in GAME_PROFILES or target_game not in GAME_PROFILES:
        result.status = Status.UNSUPPORTED
        result.diagnostics.append(Diagnostic('unknown_game', 'The source or destination game could not be identified', 'error'))
        return record_result(material, result)
    if source_game == target_game:
        return result
    if fallback not in {'KEEP', 'SURFACE'}:
        result.status = Status.UNSUPPORTED
        result.diagnostics.append(Diagnostic('fallback_policy', 'Unknown specialised-material fallback policy', 'error'))
        return record_result(material, result)
    source_profile, target_profile = GAME_PROFILES[source_game], GAME_PROFILES[target_game]

    builder = None
    tree = material.node_tree
    original_nodes = set(tree.nodes) if tree else set()
    try:
        sources = list(surface_nodes(material))
        reader = import_module('.' + source_profile.reader, __name__)
        writer = import_module('.' + target_profile.writer, __name__)
        if len(sources) != 1 or not reader.recognizes(sources[0]):
            raise UnsupportedMaterial('Convert one supported surface at a time; mixed/custom surface graphs are not supported')
        source = sources[0]
        from .families import family, direct, approximate, FAMILY_CAPABILITIES
        result.family = family(source)
        from .graph import GraphBuilder, validate_static
        project = project or utils.get_project(use_external=False)
        builder = GraphBuilder(tree, project.data_directory if project else None, target_game)
        target = direct(source, source_game, target_game, builder, project=project)
        is_direct = target is not None
        if is_direct:
            from .common import Inputs, name
            inputs = Inputs(target)
            description = MaterialDescription(source_game, name(source), family=result.family,
                blend_mode=inputs.constant(('blend_mode', 'blend mode'), 'opaque') or target.get('foundry_material_blend_mode', 'alpha_blend' if material.surface_render_method == 'BLENDED' else 'opaque'))
            plan = ConversionPlan(target_game, name(target), description, list(builder.diagnostics), strategy=builder.strategy)
            for socket in source.outputs:
                if socket.is_linked and not any(s.name == socket.name and s.type == socket.type for s in target.outputs):
                    raise UnsupportedMaterial(f'The target template lacks the linked {socket.name} output')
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
                raise UnsupportedMaterial(f'{rule.label} has no compatible native template for this pair. '
                    + ('Choose Approximate Static Surface to continue: ' if rule.fallback else '') + rule.losses)
            plan = writer.plan(description, project, target_game=target_game)
            if used_fallback:
                plan.strategy = 'static_fallback'
            elif result.family in {'glass', 'foliage', 'hologram'}:
                plan.strategy = 'semantic_family'
                plan.diagnostics.append(Diagnostic('family_mapping', f'{result.family.title()} uses reviewed static surface controls; destination lighting and transparency rules apply'))
            if description.extensions.get('change_color') and target_game not in {'halo3', 'halo3odst', 'reach'}:
                plan.diagnostics.append(Diagnostic('change_color', 'Static change colours are baked; runtime colour controls require a compatible destination family'))
            target = writer.write(plan, builder)
        target.location = source.location
        output = next(s for s in target.outputs if s.type == 'SHADER')
        # All conversion and file work has succeeded before touching source links.
        destinations = [(next(s for s in target.outputs if s.name == socket.name and s.type == socket.type)
                         if is_direct else output, link.to_socket) for socket in source.outputs for link in socket.links]
    except Exception as exc:
        if tree:
            for node in list(tree.nodes):
                if node not in original_nodes:
                    tree.nodes.remove(node)
        if builder:
            builder.rollback()
        result.status = Status.UNSUPPORTED if isinstance(exc, (UnsupportedMaterial, ValueError)) else Status.FAILED
        result.diagnostics.append(Diagnostic('conversion_failed', str(exc), 'error'))
        return record_result(material, result)

    for output, destination in destinations:
        tree.links.new(output, destination)
    tree.nodes.remove(source)
    material.surface_render_method = 'BLENDED' if description.blend_mode != 'opaque' else 'DITHERED'
    _finish_metadata(material, source_game, target_game, plan.template)
    result.template = plan.template
    result.strategy = plan.strategy
    result.diagnostics = plan.diagnostics + [Diagnostic('texture_bake', note) for note in sorted(builder.baker.notes)]
    result.status = Status.APPROXIMATE if result.diagnostics else Status.CONVERTED
    # Preview decoration/layout failure must not masquerade as conversion failure
    # after a successful commit. Target nodes and tags remain usable.
    try:
        utils.update_foundry_material(material, target_game, arrange_nodes=False)
        if layout:
            from ..node_layout import layout_nodes
            layout_nodes(tree)
    except Exception as exc:
        result.status = Status.APPROXIMATE
        result.diagnostics.append(Diagnostic('preview_refresh', f'Converted nodes; preview refresh failed: {exc}'))
    return record_result(material, result)
