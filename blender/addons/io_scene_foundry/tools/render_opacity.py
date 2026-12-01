"""Read-only camera opacity proofs, including Foundry's Halo shader graphs.

Follow the active menu branches and visibility gates, not shader names or tag
paths. Unsupported/texture-dependent opacity stays unknown. Face attributes and
backfacing are supplied by the evaluated occluder triangle, never guessed from
material-wide defaults.
"""
from math import isfinite
from dataclasses import dataclass
from struct import pack, unpack


FACE_ATTRIBUTES = ('foundry_two_sided', 'foundry_invisible', 'foundry_lightmap_only')
MAX_STEPS = 4096
MAX_DEPTH = 192


def _socket(sockets, source):
    return next((item for item in sockets if item.identifier == source.identifier), None)


def _number(value):
    return isinstance(value, (int, float)) and isfinite(value)


def _shader_float(value):
    # Shader math uses single precision. Python double-precision cancellation
    # can turn a transparent alpha expression into an apparent constant one.
    try:
        value = unpack('f', pack('f', value))[0]
    except (OverflowError, ValueError):
        return None
    return value if isfinite(value) else None


@dataclass
class _Bundle:
    node: object
    stack: tuple


class OpacityGraph:
    def __init__(self, backfacing=None, attributes=None):
        self.backfacing = backfacing
        self.attributes = attributes or {}
        self.cache = {}
        self.steps = 0

    def read(self, socket, stack=(), depth=0, shader=False):
        if socket is None or depth > MAX_DEPTH or self.steps >= MAX_STEPS:
            return None
        key = (socket.as_pointer(), tuple(n.as_pointer() for n in stack), shader)
        if key in self.cache:
            return self.cache[key]
        self.steps += 1
        self.cache[key] = None  # Cyclic graphs fail closed.
        result = self._read(socket, stack, depth, shader)
        self.cache[key] = result
        return result

    def _read(self, socket, stack, depth, shader):
        def read(item, opaque=False, context=stack):
            return self.read(item, context, depth + 1, opaque)
        if not socket.is_output:
            if socket.is_linked:
                link = socket.links[0]
                return read(link.from_socket, shader) if link.is_valid and not link.is_muted else None
            if shader:
                # Empty shader sockets are black closures, and Blender converts
                # numeric/colour shader inputs to emission. Neither transmits.
                return socket.type in {'SHADER', 'RGBA', 'VALUE', 'VECTOR'}
            value = getattr(socket, 'default_value', None)
            return value if isinstance(value, str) or _number(value) else None
        node = socket.node
        if node.mute:
            return None
        if shader and socket.type in {'RGBA', 'VALUE', 'VECTOR'}:
            return True  # Implicit conversion to emission, including Halo self illumination.
        if node.type == 'REROUTE':
            return read(node.inputs[0], shader)
        if node.type == 'GROUP' and node.node_tree:
            output = next((n for n in node.node_tree.nodes if n.type == 'GROUP_OUTPUT' and n.is_active_output), None)
            return read(_socket(output.inputs, socket), shader, stack + (node,)) if output else None
        if node.type == 'GROUP_INPUT' and stack:
            return read(_socket(stack[-1].inputs, socket), shader, stack[:-1])
        if node.bl_idname == 'GeometryNodeMenuSwitch':
            choice = read(node.inputs[0])
            names = [item.name for item in node.enum_definition.enum_items]
            if choice not in names:
                return None
            # Newer libraries also expose one boolean output per menu item.
            if socket != node.outputs[0]:
                return float(choice == socket.name) if socket.type == 'BOOLEAN' else None
            return read(node.inputs[names.index(choice) + 1], shader)
        if node.bl_idname == 'NodeCombineBundle':
            return _Bundle(node, stack)
        if node.bl_idname == 'NodeSeparateBundle':
            bundle = read(node.inputs[0])
            if isinstance(bundle, _Bundle):
                return read(bundle.node.inputs.get(socket.name), shader, bundle.stack)
            return None
        if shader:
            if node.type in {'BSDF_DIFFUSE', 'BSDF_GLOSSY', 'BSDF_ANISOTROPIC', 'EMISSION'}:
                return True
            if node.type == 'BSDF_PRINCIPLED':
                return read(node.inputs.get('Alpha')) == 1 and read(node.inputs.get('Transmission Weight')) == 0
            if node.type == 'MIX_SHADER':
                factor = read(node.inputs[0])
                if _number(factor):
                    if factor <= 0:
                        return read(node.inputs[1], True)
                    if factor >= 1:
                        return read(node.inputs[2], True)
                return read(node.inputs[1], True) is True and read(node.inputs[2], True) is True
            if node.type == 'ADD_SHADER':
                return all(read(item, True) is True for item in node.inputs)
            return False
        if node.type == 'VALUE':
            value = socket.default_value
            return value if _number(value) else None
        if node.type == 'LIGHT_PATH':
            if socket.name == 'Is Camera Ray':
                return 1.
            if socket.name in {'Is Shadow Ray', 'Is Diffuse Ray', 'Is Glossy Ray', 'Is Singular Ray',
                               'Is Reflection Ray', 'Is Transmission Ray'}:
                return 0.
        if node.type == 'NEW_GEOMETRY' and socket.name == 'Backfacing':
            return None if self.backfacing is None else float(self.backfacing)
        if node.type == 'ATTRIBUTE' and node.attribute_type == 'GEOMETRY' and socket.name in {'Fac', 'Factor'}:
            return self.attributes.get(node.attribute_name)
        if node.type == 'MATH':
            values = [read(item) for item in node.inputs if item.enabled]
            if not all(_number(v) for v in values):
                return None
            a = values[0]
            b = values[1] if len(values) > 1 else 0
            operations = {
                'ADD': lambda: a + b, 'SUBTRACT': lambda: a - b, 'MULTIPLY': lambda: a * b,
                'MINIMUM': lambda: min(a, b), 'MAXIMUM': lambda: max(a, b),
                'LESS_THAN': lambda: float(a < b), 'GREATER_THAN': lambda: float(a > b),
                'ABSOLUTE': lambda: abs(a),
            }
            operation = operations.get(node.operation)
            if operation:
                result = _shader_float(operation())
                if _number(result):
                    return min(1., max(0., result)) if node.use_clamp else result
        if node.type == 'MIX' and node.data_type == 'FLOAT':
            factor = read(node.inputs[0])
            if _number(factor):
                if node.clamp_factor:
                    factor = min(1., max(0., factor))
                if factor == 0:
                    return read(node.inputs[2])
                if factor == 1:
                    return read(node.inputs[3])
            a, b = read(node.inputs[2]), read(node.inputs[3])
            # Interior interpolation can be fused/rounded differently between
            # render devices. Only equal branches provide an exact proof.
            if a is not None and a == b:
                return a
        return None


def opaque_material(material, engine, *, backfacing=None, attributes=None):
    if material is None:
        return True
    if not material.use_nodes or material.node_tree is None:
        return False
    output = material.node_tree.get_output_node('CYCLES' if engine == 'CYCLES' else 'EEVEE')
    if output is None or output.inputs['Displacement'].is_linked or output.inputs['Volume'].is_linked:
        return False
    return OpacityGraph(backfacing, attributes).read(output.inputs['Surface'], shader=True) is True
