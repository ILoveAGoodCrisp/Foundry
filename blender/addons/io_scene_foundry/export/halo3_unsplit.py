"""Consolidate template-backed H3/ODST scenario category authoring."""
from ..exceptions import ExportCancelled
from ..tags.backend import TagDocument, read_only_tags
from ..tags.scenario_resources import (
    _references, _source_name, _copy_field, _copy_struct, _fingerprint,
    _metadata_fields, _folder_path, SALT_BLOCKS,
)


# These describe the split's own tables or obsolete compiled lighting. Their
# payload is already represented by the scenario's global tables and BSPs.
RESOURCE_METADATA = {'names', 'object names', 'editor folders', 'structure references',
                     'bsp references', 'layer identifier', 'structure lighting'}


def _merge_metadata(document, resource, fields):
    """Append local names/folders and remap only newly transferred payload."""
    root, source = document.tag.root(), resource.tag.root()
    names = document.block(root, 'object names')
    folders = document.block(root, 'editor folders')
    source_names = source.field('names') or source.field('object names')
    source_folders = source.field('editor folders')
    source_names = source_names.as_block() if source_names is not None else ()
    source_folders = source_folders.as_block() if source_folders is not None else ()
    name_lookup = {row.field('name').value: i for i,row in enumerate(names)}
    folder_lookup = {_folder_path(folders, i): i for i in range(len(folders))}
    name_map, folder_map = {-1:-1}, {-1:-1}
    def name(index):
        if index not in name_map:
            if not 0 <= index < len(source_names):
                raise ExportCancelled(f'{resource.path}: invalid resource object-name index {index}')
            row = source_names[index]
            text = row.field('name').value
            if text not in name_lookup:
                target = names[names.add()]
                _copy_struct(row, target)
                from ..tags.scenario_objects import name_metadata
                for field in name_metadata(target, document.game):
                    if field is not None:
                        field.set(-1)
                name_lookup[text] = len(names)-1
            name_map[index] = name_lookup[text]
        return name_map[index]
    def folder(index):
        if index == 0 and not len(source_folders):
            return -1
        if index not in folder_map:
            path = _folder_path(source_folders, index)
            if path not in folder_lookup:
                row = source_folders[index]
                parent = folder(int(row.field('parent folder').value))
                target = folders[folders.add()]
                _copy_struct(row, target)
                target.field('parent folder').set(parent)
                folder_lookup[path] = len(folders)-1
            folder_map[index] = folder_lookup[path]
        return folder_map[index]
    for target in fields:
        for row in target.as_block():
            for field,kind in _metadata_fields(row):
                field.set(name(int(field.value)) if kind=='name' else folder(int(field.value)))


def _materialize_empty_fields(document):
    """Recover resource-only categories without replacing authored main data.

    A saved main scenario is the authority for populated categories. Missing
    categories may come from splits in a fresh template; existing destinations
    never enter this path, so intentional empty categories stay empty.
    """
    root = document.tag.root()
    # Keep the original emptiness decision across per-BSP partitions.
    empty = {field.clean_name for field in root.fields()
             if field.type_name == 'block' and not len(field.as_block())}
    for reference, _ in _references(document):
        with read_only_tags(), TagDocument(reference, tags_root=document.tags_root,
                game=document.game, must_exist=True) as resource:
            resource_root = resource.tag.root()
            candidates = []
            for field in resource_root.fields():
                name = _source_name(field.clean_name, root)
                if (field.clean_name not in RESOURCE_METADATA and field.type_name == 'block'
                        and len(field.as_block()) and root.field(name) is None):
                    raise ExportCancelled(f'{reference.ShortName}: cannot retain resource-only {name} in this scenario layout')
                if (field.clean_name in RESOURCE_METADATA or name not in empty
                        or field.type_name != 'block' or not len(field.as_block())):
                    continue
                target = root.field(name)
                if target is not None and target.type_name == 'block':
                    candidates.append((field, target))
            if not candidates:
                continue
            # Resource-only indexed authoring is safe to transfer when its
            # other local dependency tables are identical or absent in main.
            # Refuse an unresolvable index space before writing any output.
            copied_names = {target.clean_name for _, target in candidates}
            for field in resource_root.fields():
                name = _source_name(field.clean_name, root)
                target = root.field(name)
                if (field.clean_name in RESOURCE_METADATA or name in copied_names
                        or field.type_name != 'block' or target is None
                        or not len(field.as_block()) or not len(target.as_block())):
                    continue
                if _fingerprint(field) != _fingerprint(target):
                    raise ExportCancelled(
                        f'{reference.ShortName}: resource-only {", ".join(sorted(copied_names))} '
                        f'uses a different {name} table; save a merged scenario before exporting')
            # Native placement and decal BSP indices address this resource's
            # table. A different ordering needs a real index conversion.
            bsp_field = resource_root.field('structure references') or resource_root.field('bsp references')
            if bsp_field is not None and len(bsp_field.as_block()):
                def paths(owner, rows):
                    result = []
                    for row in rows:
                        ref = next((owner.reference(row, f.clean_name) for f in row.fields()
                                    if f.type_name == 'tag reference' and owner.reference(row, f.clean_name)
                                    and owner.reference(row, f.clean_name).Extension == 'scenario_structure_bsp'), None)
                        result.append(ref.RelativePathWithExtension.casefold() if ref else None)
                    return result
                if paths(resource, bsp_field.as_block()) != paths(document, document.block(root, 'structure bsps')):
                    raise ExportCancelled(
                        f'{reference.ShortName}: resource-only authoring uses local BSP indices; '
                        'save a merged scenario before exporting')
            for field, target in candidates:
                block = target.as_block()
                offset = len(block)
                if offset:
                    raise ExportCancelled(
                        f'{reference.ShortName}: resource-only authoring spans multiple partitions; '
                        'save a merged scenario before exporting')
                if not offset:
                    _copy_field(field, target)
            _merge_metadata(document, resource, [target for _,target in candidates])
            # Main uses scenario spelling, e.g. scenery rather than scenerys.
            from ..tags.scenario_objects import object_types, name_metadata, native_object_type
            salts = root.field('object_salts')
            if salts is not None:
                for field in resource_root.fields():
                    block_name = SALT_BLOCKS.get(field.clean_name)
                    if block_name in copied_names:
                        salt = salts.as_array()[native_object_type(document.game, block_name)].field('salt')
                        # Keep an advanced main allocator, including wrapped
                        # signed storage, when recovering resource-only rows.
                        if (int(field.value) & 0xffff) > (int(salt.value) & 0xffff):
                            salt.set(field.value)
            names = document.block(root, 'object names')
            for block_name, *_ in object_types(document.game):
                if block_name not in copied_names:
                    continue
                for index, row in enumerate(document.block(root, block_name)):
                    name = row.field('name')
                    if name is not None and 0 <= int(name.value) < len(names):
                        kind, placement = name_metadata(names[name.value], document.game)
                        if placement.value != -1:
                            raise ExportCancelled(f'{reference.ShortName}: resource object name conflicts with existing scenario authoring')
                        kind.set(native_object_type(document.game, block_name))
                        placement.set(index)


def unsplit_scenario(document, *, fresh=False):
    """Keep scripts/AI configuration while detaching category split tags."""
    resources = document.tag.root().field('scenario resources')
    if resources is None:
        return
    if fresh:
        _materialize_empty_fields(document)
    for row in resources.as_block():
        split = row.field('new split resources')
        if split is not None:
            split.as_block().clear()
        flags = row.field('flags')
        if flags is not None and "don't reset split resource paths" in flags.options().names:
            flags.set_flag("don't reset split resource paths", False)
    document.tag_has_changes = True
