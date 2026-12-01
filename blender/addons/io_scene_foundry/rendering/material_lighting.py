"""Blender 5.3 material lighting and renderer-specific material outputs.

Library generation lives in material_lighting_nodes.py. This module only wires
materials explicitly built/edited by Foundry; it is not a file-load handler.
The native closures remain available for Cycles in the same groups, sharing
all texture samples and authored inputs with their EEVEE outputs.
"""
import bpy


VERSION = 1
CYCLES_PREFIX = 'Cycles '
OUTPUT_MARKER = 'foundry_cycles_output'
NODE_MARKER = 'foundry_cycles_branch'


def cycles_socket(socket):
    node = socket.node
    if node.type == 'GROUP' and node.node_tree and node.node_tree.get('foundry_material_lighting'):
        return node.outputs.get(CYCLES_PREFIX + socket.name)


def copy_node(tree, source, *, input_links=True):
    """Copy node settings and input links, keeping image/group data shared."""
    node = tree.nodes.new(source.bl_idname)
    if source.type == 'GROUP':
        node.node_tree = source.node_tree
    if hasattr(source, 'image'):
        node.image = source.image
    for prop in source.bl_rna.properties:
        name = prop.identifier
        if prop.is_readonly or name in {'rna_type', 'name', 'location', 'parent', 'select', 'node_tree'}:
            continue
        if prop.type in {'BOOLEAN', 'INT', 'FLOAT', 'STRING', 'ENUM'}:
            try:
                setattr(node, name, getattr(source, name))
            except (AttributeError, TypeError, ValueError):
                pass
    node.label = source.label
    node.location = source.location
    node.parent = source.parent
    if source.bl_idname == 'GeometryNodeMenuSwitch':
        # Preserve item IDs so saved group defaults keep the same selection.
        # Clearing A/B advances the ID counter. Definitions still cannot be
        # shared by two switches; menu_branches handles the shared selector.
        identifiers = [int(s.identifier.removeprefix('Item_')) for s in source.inputs
                       if s.identifier.startswith('Item_')]
        while len(node.enum_items) <= max(identifiers, default=-1):
            node.enum_items.new('Unused ' + str(len(node.enum_items)))
        order = list(range(len(node.enum_items)))
        for index in reversed(range(len(order))):
            if order[index] not in identifiers:
                node.enum_items.remove(node.enum_items[index])
                order.pop(index)
        for index, (identifier, original) in enumerate(zip(identifiers, source.enum_items)):
            previous = order.index(identifier)
            node.enum_items.move(previous, index)
            order.insert(index, order.pop(previous))
            node.enum_items[index].name = original.name
            node.enum_items[index].description = original.description
    elif source.bl_idname == 'GeometryNodeIndexSwitch':
        node.index_switch_items.clear()
        for _ in source.index_switch_items:
            node.index_switch_items.new()
    if hasattr(source, 'bundle_items'):
        node.bundle_items.clear()
        for item in source.bundle_items:
            new = node.bundle_items.new(item.socket_type, item.name)
            new.structure_type = item.structure_type
    for key in source.keys():
        node[key] = source[key]
    # Dynamic bundle/index socket identifiers may be allocated afresh. Socket
    # order is stable, including hidden inputs, once the node is configured.
    for old, new in zip(source.inputs, node.inputs):
        if hasattr(old, 'default_value') and not (old.type == 'MENU' and not old.default_value):
            new.default_value = old.default_value
        if input_links:
            for link in old.links:
                tree.links.new(link.from_socket, new)
    return node


def animation_channels(tree):
    """Find the node tree's active and NLA animation slots, without other IDs."""
    data = tree.animation_data
    if data is None:
        return
    entries = [(data.action, data.action_slot)]
    for track in data.nla_tracks:
        for strip in track.strips:
            entries.append((strip.action, strip.action_slot))
    seen = set()
    for action, slot in entries:
        if action is None or slot is None:
            continue
        for layer in action.layers:
            for strip in layer.strips:
                bag = strip.channelbag(slot)
                if bag is not None and bag.as_pointer() not in seen:
                    seen.add(bag.as_pointer())
                    yield bag.fcurves


def menu_branches(tree, node, changes, *, original='native'):
    """Share one enum definition between two integer-indexed shader switches.

Two independent Menu Switch definitions cannot share a Menu socket, even
with identical item IDs. Keep the authored selector and use its integer
result to select each renderer's shader (or bundle).
"""
    kind = node.data_type
    choices = []
    for index, input in enumerate(list(node.inputs)[1:len(node.enum_items) + 1], 1):
        value = input.links[0].from_socket if input.is_linked else getattr(input, 'default_value', None)
        choices.append(changes.get(index, (value, value)))
    targets = [link.to_socket for link in node.outputs[0].links]
    # Menu switches also expose a boolean output for each choice. These can
    # control glass composition, culling, etc. independently of the main
    # shader/bundle output and must survive retiring the original switch.
    choice_targets = [(output.identifier, link.to_socket)
                      for output in list(node.outputs)[1:] for link in output.links]
    # Isolate the integer selector before wiring it. Changing the original
    # output type in place invalidates downstream reroute sockets mid-update.
    selector = copy_node(tree, node, input_links=False)
    selector.name = node.name + ' Selector'
    selector.data_type = 'INT'
    for index, input in enumerate(list(selector.inputs)[1:len(selector.enum_items) + 1]):
        input.default_value = index
    control = node.inputs[0].links[0].from_socket if node.inputs[0].is_linked else None
    for link in tuple(node.inputs[0].links):
        tree.links.remove(link)
    if control is not None:
        tree.links.new(control, selector.inputs[0])
    selector_outputs = {output.identifier: output for output in selector.outputs}
    for identifier, target in choice_targets:
        tree.links.new(selector_outputs[identifier], target)
    switches = []
    for branch, label in enumerate(('EEVEE', 'Cycles')):
        switch = tree.nodes.new('GeometryNodeIndexSwitch')
        switch.data_type = kind
        switch.index_switch_items.clear()
        for _ in choices:
            switch.index_switch_items.new()
        switch.label = label + ': ' + (node.label or node.name)
        switch.parent = node.parent
        switch.location = node.location.x + 250, node.location.y - branch * 250
        tree.links.new(selector.outputs[0], switch.inputs[0])
        for index, pair in enumerate(choices, 1):
            value = pair[branch]
            if isinstance(value, bpy.types.NodeSocket):
                tree.links.new(value, switch.inputs[index])
            elif value is not None:
                switch.inputs[index].default_value = value
        switches.append(switch)
    for target in targets:
        tree.links.new(switches[1 if original == 'native' else 0].outputs[0], target)
    node['foundry_retired_lighting_menu'] = True
    return switches


def all_action_curves(action):
    return [curve for layer in action.layers for strip in layer.strips
            for bag in strip.channelbags for curve in bag.fcurves]


def configure_material(material):
    """Give a newly authored material matching EEVEE and Cycles outputs.

Only the shader-combining nodes above changed groups are copied. Textures,
animation, alpha, displacement and all tag-facing group inputs stay shared.
Re-running after a material edit replaces only our generated branch.
"""
    tree = material.node_tree
    if tree is None:
        return False
    outputs = [n for n in tree.nodes if n.type == 'OUTPUT_MATERIAL' and not n.get(OUTPUT_MARKER)]
    output = next((n for n in outputs if n.is_active_output and n.target in {'ALL', 'EEVEE'}), None)
    if output is None:
        return False
    surface = output.inputs['Surface']
    if not surface.is_linked:
        return False

    # A user-authored Cycles output takes precedence over generated wiring.
    if any(n.type == 'OUTPUT_MATERIAL' and n.target == 'CYCLES' and not n.get(OUTPUT_MARKER)
           for n in tree.nodes):
        return False
    for node in tuple(tree.nodes):
        if node.get(NODE_MARKER):
            if tree.animation_data:
                prefix = node.path_from_id() + '.'
                for curves in (*animation_channels(tree), tree.animation_data.drivers):
                    for curve in tuple(curves):
                        if curve.data_path.startswith(prefix):
                            curves.remove(curve)
            tree.nodes.remove(node)
    cache = {}

    def native(socket):
        key = socket.as_pointer()
        if key in cache:
            return cache[key]
        alternate = cycles_socket(socket)
        if alternate is not None:
            cache[key] = alternate
            return alternate
        node = socket.node
        changes = []
        for index, input in enumerate(node.inputs):
            if input.type in {'SHADER', 'BUNDLE'} and input.is_linked:
                source = input.links[0].from_socket
                replacement = native(source)
                if replacement != source:
                    changes.append((index, replacement))
        if not changes:
            cache[key] = socket
            return socket
        if node.bl_idname == 'GeometryNodeMenuSwitch':
            pairs = {index: (node.inputs[index].links[0].from_socket, source)
                     for index, source in changes}
            _, clone = menu_branches(tree, node, pairs, original='eevee')
            clone[NODE_MARKER] = True
            cache[key] = clone.outputs[0]
            return cache[key]
        clone = copy_node(tree, node)
        clone[NODE_MARKER] = True
        clone.label = 'Cycles: ' + (node.label or node.name)
        clone.location.y -= 250
        # Preserve animation authored directly on a shader combiner. Linked
        # controls already share their upstream source. Copying the curves
        # avoids same-node-tree property drivers, which cause dependency cycles.
        if tree.animation_data:
            prefix, replacement = node.path_from_id() + '.', clone.path_from_id() + '.'
            for curves in animation_channels(tree):
                selected = {c for c in curves if c.data_path.startswith(prefix)}
                if not selected:
                    continue
                action = next(iter(selected)).id_data
                temporary = action.copy()
                try:
                    for source_curve, copied in zip(all_action_curves(action), all_action_curves(temporary)):
                        if source_curve in selected:
                            copied.data_path = replacement + source_curve.data_path[len(prefix):]
                            curves.new_from_fcurve(copied)
                finally:
                    bpy.data.actions.remove(temporary)
            for curve in tuple(tree.animation_data.drivers):
                if curve.data_path.startswith(prefix):
                    copied = tree.animation_data.drivers.from_existing(src_driver=curve)
                    copied.data_path = replacement + curve.data_path[len(prefix):]
        for index, source in changes:
            tree.links.new(source, clone.inputs[index])
        result = clone.outputs[list(node.outputs).index(socket)]
        cache[key] = result
        return result

    source = surface.links[0].from_socket
    result = native(source)
    changed = result != source
    for node in tuple(tree.nodes):
        if node.get('foundry_retired_lighting_menu'):
            tree.nodes.remove(node)
    generated = next((n for n in tree.nodes if n.get(OUTPUT_MARKER)), None)
    if not changed:
        if generated is not None:
            tree.nodes.remove(generated)
            output.target = 'ALL'
        return False
    output.target = 'EEVEE'
    if generated is None:
        generated = tree.nodes.new('ShaderNodeOutputMaterial')
        generated[OUTPUT_MARKER] = True
    generated.target = 'CYCLES'
    generated.label = 'Cycles'
    generated.location = output.location.x, output.location.y - 220
    tree.links.new(result, generated.inputs['Surface'])
    for name in ('Volume', 'Displacement', 'Thickness'):
        original, target = output.inputs.get(name), generated.inputs.get(name)
        if original is None or target is None:
            continue
        for link in tuple(target.links):
            tree.links.remove(link)
        if original.is_linked:
            tree.links.new(original.links[0].from_socket, target)
        elif hasattr(original, 'default_value'):
            target.default_value = original.default_value
    return True
