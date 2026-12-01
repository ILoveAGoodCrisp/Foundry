"""Read collision and cluster geometry from a native BSP tag."""


def unpack_collision_node(value):
    """Expand Reach's 16-bit plane / two 24-bit child designator."""
    def child(bits):
        if bits == 0xffffff:
            return 0xffffffff
        return (bits & 0x7fffff) | ((bits & 0x800000) << 8)
    return value & 0xffff, child((value >> 16) & 0xffffff), child((value >> 40) & 0xffffff)


def raw_resource_items(document):
    interface_field = document.tag.root().field('resource interface')
    if interface_field is None:
        return []
    interface = interface_field.as_struct()
    if interface is None:
        raise TypeError(f'{document.path}: resource interface is not a struct')
    raw_resources_field = interface.field('raw_resources')
    if raw_resources_field is None:
        return []
    raw_resources = raw_resources_field.as_block()
    if raw_resources is None:
        raise TypeError(f'{document.path}: raw resources is not a block')
    items = []
    for raw_resource in raw_resources:
        raw_items_field = raw_resource.field('raw_items')
        if raw_items_field is None:
            continue
        raw_items = raw_items_field.as_struct()
        if raw_items is None:
            raise TypeError(f'{document.path}: raw resource items is not a struct')
        items.append(raw_items)
    return items


def portal_collision_tree(document):
    """Read portal collision data, including packed nodes and supernode roots.

    Classic tags keep collision inline; later games keep it in resources.
    Keep leaf labels only when the collision and visibility counts match.
    """
    raw_items = [document.tag.root()] if document.game in {'halo1', 'halo2'} else raw_resource_items(document)
    for raw in raw_items:
        for name in ('collision bsp', 'large collision bsp'):
            field = raw.field(name)
            if field is None or field.as_block() is None or not len(field.as_block()):
                continue
            bsp = field.as_block()[0]
            planes = [(p.i, p.j, p.k, p.d) for element in document.block(bsp, 'planes')
                      for p in (document.value(element, 'plane'),)]
            nodes = []
            for node in document.block(bsp, 'bsp3d nodes'):
                if node.field('plane') is not None:
                    nodes.append(tuple(int(document.value(node, field))
                                       for field in ('plane', 'back child', 'front child')))
                elif node.field('node data designator') is not None:
                    nodes.append(unpack_collision_node(int(document.value(node, 'node data designator'))))
                elif document.game == 'halo2' and node.size == 8:
                    # H2's schema exposes its packed 16/24/24-bit node as
                    # skipped bytes. Use the tag's actual byte order.
                    order = 'little' if document.tag.endian == document.api.Endian.Le else 'big'
                    nodes.append(unpack_collision_node(int.from_bytes(node.raw_bytes, order)))
                else:
                    return None
            supernodes = []
            super_field = bsp.field('bsp3d supernodes')
            for node in super_field.as_block() if super_field is not None else ():
                # Wire order: 15 plane values, 16 children, packed axes.
                # Reach's editor labels put "plane dimensions" on the first
                # child and "child index15" on the axes word. Read by layout
                # so those misleading labels cannot change the traversal.
                values = [field.value for field in node.fields()]
                if len(values) != 32:
                    return None
                supernodes.append((tuple(values[:15]), tuple(map(int, values[15:31])),
                                   int(values[31])))
            leaf_field = document.tag.root().field('leaves')
            clusters = [int(document.value(leaf, 'cluster'))
                        for leaf in leaf_field.as_block()] if leaf_field is not None else []
            vertices = [tuple(document.value(vertex, 'point').to_array())
                        for vertex in document.block(bsp, 'vertices')]
            leaf_count = len(document.block(bsp, 'leaves'))
            if not vertices or not planes or not (nodes or supernodes):
                continue
            if len(clusters) != leaf_count:
                clusters = []
            # Reject unrecognised packing or corrupt child indices before
            # any outline expansion can use this tree as a solid proof.
            if any(not 0 <= plane < len(planes) or any(
                    (child & 0xffffffff) != 0xffffffff and
                    ((child & 0x7fffffff) >= leaf_count if child & 0x80000000
                     else (child & 0x3fffffff) >= len(nodes))
                    for child in (back, front)) for plane, back, front in nodes):
                return None
            bounds = [(min(p[i] for p in vertices) - 1, max(p[i] for p in vertices) + 1)
                      for i in range(3)]
            return dict(planes=planes, nodes=nodes, supernodes=supernodes,
                        clusters=clusters, bounds=bounds, vertices=vertices)
    return None
