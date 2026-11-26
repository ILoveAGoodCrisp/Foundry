"""Preserve collision-proxy decal support in recompiled structure BSPs."""
from collections import Counter, defaultdict


def definitions(document):
    interface = document.required_field(document.tag.root(), 'resource interface').as_struct()
    if interface is None:
        raise TypeError(f'{document.path} has an invalid resource interface')
    raw = document.block(interface, 'raw_resources')
    if not len(raw):
        return ()
    items = document.required_field(raw[0], 'raw_items').as_struct()
    if items is None:
        raise TypeError(f'{document.path} has invalid raw resource items')
    return document.block(items, 'instanced geometries definitions')


def collision_surface_count(document, definition):
    collision = document.required_field(definition, 'collision info').as_struct()
    if collision is None:
        raise TypeError(f'{document.path} has an invalid collision record')
    return len(document.block(collision, 'surfaces'))


def fill(document, indices=None):
    """Supply a proxy row per collision surface when no mapping is present."""
    count = 0
    for index, definition in enumerate(definitions(document)):
        if indices is not None and index not in indices:
            continue
        surfaces = document.block(definition, 'surfaces')
        if len(surfaces):
            continue
        for _ in range(collision_surface_count(document, definition)):
            surfaces.add()
            count += 1
    return count


def placements(document):
    result = []
    for row in document.block(document.tag.root(), 'instanced geometry instances'):
        name = (document.value(row, 'name') or '').casefold()
        # Reach stores the export permutation in the terminal suffix. Foundry's
        # BSP importer removes it when naming the Blender object.
        base, separator, permutation = name.rpartition('__(')
        if base and separator and permutation.endswith(')'):
            name = base
        result.append((name, document.value(row, 'instance definition')))
    return result


def preserve(previous, rebuilt):
    """Restore proxy eligibility for definitions with the same named users."""
    original = definitions(previous)
    if not len(original):
        return 0
    old_placements, new_placements = placements(previous), placements(rebuilt)
    old_names = Counter(name for name, _ in old_placements)
    new_names = Counter(name for name, _ in new_placements)
    old_by_name = dict(old_placements)
    groups = defaultdict(list)
    for name, index in new_placements:
        groups[index].append(name)
    eligible = {index for index, definition in enumerate(original)
                if (count := collision_surface_count(previous, definition))
                and len(previous.block(definition, 'surfaces')) == count}
    matched = {index for index, names in groups.items()
               if all(name and old_names[name] == new_names[name] == 1 and old_by_name[name] in eligible
                      for name in names)}
    return fill(rebuilt, matched) if matched else 0
