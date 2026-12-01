"""Keep authored XYZ normals intact in classic material previews."""


def preserve_source_normal_channels(material_tree):
    """Specialize only the groups whose normal inputs have recovered source RGB.

    Libraries and other materials keep their compiled/two-channel decode paths.
    Normal Map nodes still handle the DirectX convention and tangent basis.
    """
    source_image = object()
    cache = {}

    def dependencies(socket, seen=None):
        seen = set() if seen is None else seen
        if socket in seen:
            return {None}
        seen = seen | {socket}
        node = socket.node
        if node.type == 'GROUP_INPUT':
            return {socket.name}
        if node.type == 'TEX_IMAGE':
            return {source_image if node.image and node.image.get('foundry_bitmap_source_pixels') else None}
        linked = [link.from_socket for item in node.inputs for link in item.links]
        if not linked:
            return {None}
        return set().union(*(dependencies(item, seen) for item in linked))

    def specialize(tree, source_inputs):
        key = (tree, frozenset(source_inputs))
        if key in cache:
            return cache[key]
        cache[key] = tree
        changes = []
        available = {*source_inputs, source_image}
        for node in tree.nodes:
            if node.type != 'GROUP' or node.node_tree is None:
                continue
            complete = {socket.name for socket in node.inputs if socket.is_linked and
                        dependencies(socket.links[0].from_socket) <= available}
            if 'norm normalize' in node.node_tree.name.casefold():
                if 'Normal' in complete:
                    changes.append((node.name, None))
            else:
                child = specialize(node.node_tree, complete)
                if child != node.node_tree:
                    changes.append((node.name, child))
        if not changes:
            return tree
        result = tree.copy()
        result.use_fake_user = False
        for name, child in changes:
            node = result.nodes[name]
            if child is not None:
                node.node_tree = child
                continue
            source = node.inputs['Normal'].links[0].from_socket
            for link in list(node.outputs[0].links):
                result.links.new(source, link.to_socket)
            result.nodes.remove(node)
        cache[key] = result
        return result

    for node in material_tree.nodes:
        if node.type != 'GROUP' or node.node_tree is None:
            continue
        complete = {socket.name for socket in node.inputs if socket.is_linked and
                    dependencies(socket.links[0].from_socket) == {source_image}}
        node.node_tree = specialize(node.node_tree, complete)
