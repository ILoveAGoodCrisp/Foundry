"""Keep particle variant identity and order independent of object names."""


def register_variants(scene, objects):
    """Append new objects in the supplied order; copied objects get new entries."""
    known = {entry.object for entry in scene.particle_variants if entry.object is not None}
    for ob in objects:
        if ob.type != 'MESH' or ob in known:
            continue
        entry = scene.particle_variants.add()
        entry.name = f'variant_{len(scene.particle_variants):06d}'
        entry.object = ob
        known.add(ob)


def export_groups(scene, nodes):
    """Group evaluated geometry by its source object, in persistent scene order."""
    grouped = {}
    for node in nodes:
        ob = getattr(node.ob, 'ob', node.ob)
        grouped.setdefault(ob, []).append(node)
    # Imports register source order before saving. Previously unregistered
    # authoring objects get a deterministic initial order, then keep it.
    register_variants(scene, sorted(grouped, key=lambda ob: ob.name))
    result = []
    for entry in scene.particle_variants:
        geometry = grouped.pop(entry.object, None)
        if geometry is not None:
            result.append((entry.name, geometry))
    return result
