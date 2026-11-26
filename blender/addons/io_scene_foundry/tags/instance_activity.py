"""Import defaults for placements proven unused by their parent model."""
from pathlib import PureWindowsPath

SOURCE_INSTANCE = 'foundry_source_instance_name'
GR2_NAME = 'gr2_source_name'


def unused_names(names, permutation_indices, group_selectors):
    names = tuple(names)
    used = {names[index] for index in permutation_indices if 0 <= index < len(names)}
    for selector in group_selectors:
        if selector:
            used.update(name for name in names if selector in name)
    return set(names) - used


def disable_unused_instances(objects, unused, explicitly_selected=None):
    """Only change new imported instances; never re-enable source/user choices."""
    unused = set(unused or ()) - set(explicitly_selected or ())
    changed = 0
    for ob in objects:
        if ob.type != 'MESH' or ob.data.nwo.mesh_type != '_connected_geometry_mesh_type_object_instance':
            continue
        identities = {ob.get(SOURCE_INSTANCE)}
        raw = ob.get(GR2_NAME)
        if raw:
            identities.add(raw)
            for collection in ob.users_collection:
                source = collection.get('gr2_source')
                if source:
                    identities.add(f'{raw}__({PureWindowsPath(source).stem})')
        if identities & unused and ob.nwo.export_this:
            ob.nwo.export_this = False
            changed += 1
    return changed
