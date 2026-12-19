"""Shared signal semantics and exportable target bindings for every adapter."""
import re
from pathlib import Path

from ... import utils
from .model import Diagnostic, Expression, GAME_PROFILES, UnsupportedMaterial, expression as expr
from .graph import put

WHITE = (1., 1., 1., 1.)
BLACK = (0., 0., 0., 1.)
NORMAL = (.5, .5, 1., 1.)
NEUTRAL_DETAIL = (.5 ** 2.2,) * 3 + (1.,)
SPECULAR_TINTS = ('normal_specular_color', 'normal_specular_tint', 'specular_tint',
                  'specular_color', 'specular_color_by_angle')
GLANCING_SPECULAR_TINTS = ('glancing_specular_color', 'glancing_specular_tint', 'specular_glancing_color', 'fresnel_color')
PREFIXES = {'halo1': 'foundry_h1.', 'halo3': 'foundry_h3.',
            'halo3odst': 'foundry_h3odst.', 'reach': 'foundry_reach.'}


def name(source):
    group = source.node_tree
    return re.sub(r'\.\d{3,}$', '', group.get('foundry_material_shader', group.name))


def mul(a, b):
    return expr('MULTIPLY_COLOR', a, b)


def channel(value, index=0):
    if isinstance(value, (tuple, list)):
        return value[index]
    if isinstance(value, (int, float)):
        return value
    return expr('CHANNEL', value, index)


def mix(a, b, factor):
    return expr('MIX_COLOR', a, b, factor)


def signal(socket):
    seen = set()
    while socket.is_linked:
        output = socket.links[0].from_socket
        node = output.node
        if node in seen:
            raise UnsupportedMaterial('Cyclic material input')
        seen.add(node)
        if node.type == 'REROUTE':
            socket = node.inputs[0]
        elif node.type == 'GROUP' and node.node_tree and node.node_tree.get('foundry_detail_mip_fade'):
            socket = node.inputs['Original Alpha' if 'alpha' in output.name.lower() else 'Original Color']
        elif node.get('foundry_material_texture_input'):
            socket = node.inputs[node['foundry_material_texture_input']]
        else:
            return output
    value = socket.default_value
    return tuple(value) if socket.type in {'RGBA', 'VECTOR'} else value


class Inputs:
    def __init__(self, source, *, category=None):
        self.source = source
        self.preferred = set()
        selector = source.inputs.get(category) if category else None
        if selector is not None and not selector.is_linked:
            selected = f'{category} - {selector.default_value}'.casefold()
            # The modern resources expose several lighting models at once.
            # Match the selected implementation, as the native exporter does,
            # rather than reading an inactive duplicate with the same name.
            for node in source.node_tree.nodes:
                if node.type != 'GROUP' or node.node_tree is None:
                    continue
                implementation = name(node).casefold().lstrip('.')
                implementation = implementation.removeprefix('odst ').removeprefix('h3 ').removeprefix('reach ')
                if implementation != selected:
                    continue
                pending = [link for socket in node.inputs for link in socket.links]
                seen = set()
                while pending:
                    link = pending.pop()
                    upstream = link.from_node
                    if upstream.type == 'GROUP_INPUT':
                        self.preferred.add(link.from_socket.identifier)
                    elif upstream.type == 'REROUTE' and upstream not in seen:
                        seen.add(upstream)
                        pending.extend(upstream.inputs[0].links)

    def port(self, *names):
        for key in names:
            sockets = [s for s in self.source.inputs if s.name == key and s.identifier in self.preferred]
            if sockets:
                return next((s for s in sockets if s.is_linked), sockets[0])
        for key in names:
            sockets = [s for s in self.source.inputs if s.name == key]
            if sockets:
                # Imports populate duplicate controls together. Prefer an
                # authored connection when only one occurrence was edited.
                return next((s for s in sockets if s.is_linked), sockets[0])

    def get(self, names, default=0.):
        socket = self.port(*(names if isinstance(names, tuple) else (names,)))
        return signal(socket) if socket is not None else default

    def constant(self, names, default=0.):
        value = self.get(names, default)
        if hasattr(value, 'is_output'):
            if value.node.type not in {'VALUE', 'RGB'}:
                raise UnsupportedMaterial(f'{names}: this control needs a constant value or a dedicated animation mapping')
            value = value.default_value
        return tuple(value) if not isinstance(value, (str, bool, float, int)) else value

    def linked(self, *names):
        port = self.port(*names)
        return port is not None and port.is_linked

    def bitmap_alpha(self, key):
        """Prefer explicit mask edits, then the image associated with an RGB-only link."""
        port = self.port(key + '.a')
        if port is not None and (port.is_linked or port.default_value != 1.):
            return signal(port)
        rgb = self.get(key + '.rgb', None)
        if getattr(rgb, 'node', None) and rgb.node.type == 'TEX_IMAGE':
            return rgb.node.outputs['Alpha']
        return 1.


def require_option(inputs, key, allowed):
    value = inputs.constant(key, '')
    if value and value not in allowed:
        raise UnsupportedMaterial(f'{key}={value}: this option needs a specialised mapping')
    return value


def lighting_note(description):
    description.diagnostics.append(Diagnostic('lighting_model',
        'Lighting and reflection response use destination-game equivalents; compare the result under the target game lighting'))


def new_group(builder, game, template):
    resource = utils.add_node_from_resources(GAME_PROFILES[game].library, template)
    if resource is None:
        raise UnsupportedMaterial(f'Missing {GAME_PROFILES[game].name} shader resource: {template}')
    target = builder.tree.nodes.new('ShaderNodeGroup')
    target.node_tree = resource
    target['foundry_source_game'] = game
    return target


def set_value(builder, target, key, value, *, required=False):
    sockets = [s for s in target.inputs if s.name == key]
    if not sockets:
        if required:
            raise UnsupportedMaterial(f'{target.node_tree.name} lacks {key}')
        return
    for socket in sockets:
        if socket.type == 'MENU' and value == socket.default_value:
            continue
        put(builder.tree, socket, value)


def bind(builder, target, key, value, alpha=None, *, color=False, usage='Material Map', alpha_name=None):
    texture = builder.bitmap(value, key, alpha, color=color, usage=usage)
    set_value(builder, target, key, texture.outputs['Color'], required=True)
    if alpha_name:
        set_value(builder, target, alpha_name, texture.outputs['Alpha'], required=True)
    return texture


def scalar(builder, value, plan, label):
    if isinstance(value, (int, float)):
        return float(value)
    pixels, _, _, _ = builder.baker.evaluate(builder.signal(value), resample=True)
    if pixels.max() - pixels.min() > 1e-6:
        plan.diagnostics.append(Diagnostic('constant_parameter', f'{label} uses its texture average because this target control is constant'))
    return float(pixels.mean())


def bake_note(plan):
    plan.diagnostics.append(Diagnostic('static_texture_bake',
        'Composed textures are baked to 8-bit TIFFs; source texture files are preserved. Texture mip behaviour is regenerated for the destination'))


def combined_normal(description, plan):
    """Static fallback for destinations with only one tangent-space normal map."""
    detail = description.extensions.get('detail_normal')
    if detail is None:
        return description.normal
    if description.extensions.get('detail_normal_convention', description.normal_convention) != description.normal_convention:
        detail = expr('COMBINE', channel(detail), expr('SUBTRACT', 1., channel(detail, 1)), channel(detail, 2))
    base = [expr('SUBTRACT', expr('MULTIPLY', channel(description.normal, c), 2.), 1.) for c in range(3)]
    xy = [expr('SUBTRACT', expr('MULTIPLY', channel(detail, c), 2.), 1.) for c in (0, 1)]
    signed = [expr('ADD', base[0], xy[0]), expr('ADD', base[1], xy[1]), base[2]]
    length = expr('SQRT', expr('ADD', expr('ADD', expr('MULTIPLY', signed[0], signed[0]),
                                       expr('MULTIPLY', signed[1], signed[1])), expr('MULTIPLY', signed[2], signed[2])))
    plan.diagnostics.append(Diagnostic('detail_normal_bake',
        'The destination has no separate detail-normal input in this template. Base and detail normals use a static UV-space blend; independent distance fade is lost'))
    return expr('COMBINE', *(expr('ADD', .5, expr('MULTIPLY', .5,
                            expr('DIVIDE', value, expr('MAXIMUM', length, 1e-8)))) for value in signed))


def check_tag(project, relative):
    root = getattr(project, 'tags_directory', None)
    if root and not (Path(root) / relative).is_file():
        raise UnsupportedMaterial(f'The destination kit is missing {relative}')
