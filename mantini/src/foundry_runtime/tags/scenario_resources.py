"""Synchronize existing split tags as part of a scenario save.

The scenario is authoritative for changed blocks. Resource-only, unchanged data
is retained, and each resource gets its own compact name/folder index space.
All documents are prepared before any file is replaced; a failed commit restores
the files already replaced. No missing resource is created implicitly.
"""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path
import os
import tempfile

from foundry_runtime.tags.backend import TagDocument


# Destination spelling -> scenario spelling. All other shared fields use their
# native names. Inspect the resource's own layout, including older serialized
# layouts, instead of relying on the current scenario layout being identical.
ALIASES = {
    'names': 'object names',
    'structure references': 'structure bsps',
    'bsp references': 'structure bsps',
    'scenerys': 'scenery',
    'equipments': 'equipment',
    'sound_scenerys': 'sound scenery',
    'sound_scenery palette': 'sound scenery palette',
    'effect_scenerys': 'effect scenery',
    'effect_scenery palette': 'effect scenery palette',
    'lights': 'light volumes',
    'light palette': 'light volumes palette',
    'light fixture palette': 'light fixtures palette',
    'palette': 'decal palette',
    'flags': 'cutscene flags',
    'camera points': 'cutscene camera points',
    'cluster data': 'scenario cluster data',
    'atmosphere palette': 'atmosphere',
    'structure lighting': 'structure bsp lighting',
    'decorator': 'decorators',
    'script data': 'scripting data',
    'mission dialogue scenes': 'mission scenes',
}

OBJECT_BLOCKS = {
    'scenerys': 'scenery', 'crates': 'crates', 'bipeds': 'bipeds',
    'vehicles': 'vehicles', 'equipments': 'equipment', 'weapons': 'weapons',
    'machines': 'machines', 'controls': 'controls', 'terminals': 'terminals',
    'light fixtures': 'light fixtures', 'sound_scenerys': 'sound scenery',
    'creatures': 'creatures', 'giants': 'giants',
    'effect_scenerys': 'effect scenery', 'lights': 'light volumes',
}

SALT_BLOCKS = {
    'next scenery object id salt': 'scenery', 'next block object id salt': 'crates',
    'next machine id salt': 'machines', 'next control id salt': 'controls',
    'next terminal id salt': 'terminals', 'next light fixture id salt': 'light fixtures',
}

METADATA = {'names', 'object names', 'editor folders'}

# These blocks address each other by index, even when only one block changed.
DEPENDENCIES = (
    {'decals', 'decal palette'},
    {'decorators', 'decorator palette'},
    {'thespian', 'scripting data', 'character palette'},
    {'trigger volumes', 'scenario trigger volumes mopp code', 'named location volumes'},
    {'neuticles', 'neuticle palette'},
    {'scenario cluster data', 'acoustics palette', 'background sound palette',
     'sound environment palette', 'atmosphere', 'atmosphere palette',
     'atmospheric fog palette', 'weather palette', 'camera fx palette',
     'acoustic sectors', 'acoustic transitions'},
)


def _source_name(name, root):
    if root.field(name) is not None and name not in {'flags', 'names'}:
        return name
    if name == 'going away':
        return ('unused scenario environment objects' if
                root.field('unused scenario environment objects') is not None else 'environment objects')
    return ALIASES.get(name, name)


def _walk(struct):
    """Yield leaf fields, including nested block and array contents."""
    for field in struct.fields():
        if field.type_name == 'struct':
            yield from _walk(field.as_struct())
        elif field.type_name in {'block', 'array'}:
            rows = field.as_block() if field.type_name == 'block' else field.as_array()
            for row in rows:
                yield from _walk(row)
        else:
            yield field


def _fingerprint(field):
    digest = sha256()
    layouts = {}

    def dynamic_fields(row):
        key = (row.name, row.size)
        if key not in layouts:
            layouts[key] = [(i, child.clean_name) for i, child in enumerate(row.fields())
                            if child.type_name in {'struct', 'array', 'block', 'data',
                                                   'tag reference', 'string', 'long string',
                                                   'string id', 'old string id', 'pageable resource'}]
        for index, name in layouts[key]:
            yield row.field(name) if name else row.fields()[index]

    def visit(field):
        digest.update(field.type_name.encode())
        if field.type_name == 'struct':
            rows = [field.as_struct()]
        elif field.type_name in {'block', 'array'}:
            rows = field.as_block() if field.type_name == 'block' else field.as_array()
        else:
            digest.update(repr(field.value).encode())
            return
        digest.update(str(len(rows)).encode())
        for row in rows:
            # Preserve unnamed flag bits and internal scalar fields as well.
            digest.update(row.raw)
            # Scalar values are already in raw bytes. Only recurse into values
            # stored outside the row; decorator buffers can contain millions of
            # scalar fields, and walking those in Python makes every save slow.
            for child in dynamic_fields(row):
                visit(child)

    if field is not None:
        visit(field)
    return digest.digest()


def _copy_struct(source, destination, exclude=()):
    unnamed = {}
    for field in source.fields():
        if not field.clean_name and field.wire_width:
            unnamed.setdefault(field.type_name, []).append(field)
    ordinals = {}
    source_size = len(source.raw)
    for field in destination.fields():
        if (not field.wire_width and field.type_name not in {'struct', 'array'}
                or field.clean_name in exclude):
            continue
        if field.clean_name:
            original = source.field(field.clean_name)
        else:
            index = ordinals.get(field.type_name, 0)
            ordinals[field.type_name] = index + 1
            candidates = unnamed.get(field.type_name, ())
            original = candidates[index] if index < len(candidates) else None
        # Classic H2 files can predate trailing fields in the current schema.
        if original is not None and original.offset + original.wire_width <= source_size:
            _copy_field(original, field)


def _copy_field(source, destination):
    kind = destination.type_name
    if kind == 'block':
        target = destination.as_block()
        original = source.as_block()
        if original is None:
            target.clear()
            return
        try:
            target.copy_from(original)
        except ValueError:
            # Older cinematic layouts have fixed strings instead of string IDs
            # and omit fields. Copy into their own schema if layouts differ.
            target.clear()
            for row in original:
                _copy_struct(row, target[target.add()])
    elif kind == 'struct':
        _copy_struct(source.as_struct(), destination.as_struct())
    elif kind == 'array':
        for original, target in zip(source.as_array(), destination.as_array()):
            _copy_struct(original, target)
    elif kind in {'byte flags', 'word flags', 'long flags'}:
        source_names = source.options().names
        if source_names == destination.options().names:
            destination.copy_value_from(source)
        else:
            for name in destination.options().names:
                destination.set_flag(name, name in source_names and source.get_flag(name))
    elif kind == source.type_name:
        # Retain raw enum values, including renamed legacy display labels, and
        # unnamed scalar metadata. set(value) interprets enum strings by label.
        destination.copy_value_from(source)
    else:
        destination.set(source.value)


def _references(document, existing_only=True):
    resources = document.tag.root().field('scenario resources')
    if resources is None:
        return

    def walk(struct, per_bsp=False):
        for field in struct.fields():
            if field.type_name == 'tag reference':
                reference = document.reference(struct, field.clean_name)
                if (reference is not None and reference.Extension.startswith('scenario_')
                        and reference.Extension.endswith('_resource')
                        and (not existing_only or document.path_exists(reference))):
                    yield reference, per_bsp
            elif field.type_name == 'block':
                # AI authoring sources are independent partitions, not the
                # category split tags. Never overwrite them with merged AI.
                if field.clean_name == 'ai resources':
                    continue
                for row in field.as_block():
                    yield from walk(row, per_bsp or 'per-bsp' in field.clean_name)

    seen = set()
    for row in resources.as_block():
        for reference, per_bsp in walk(row):
            key = reference.RelativePathWithExtension.casefold()
            if key not in seen:
                seen.add(key)
                yield reference, per_bsp


def _name_reference(field):
    return (field.clean_name in {'parent object', 'object name'} or
            field.clean_name == 'name' and ('block index' in field.type_name
                                            or field.type_name == 'short integer'))


def _metadata_fields(struct):
    size = len(struct.raw)
    for field in struct.fields():
        if field.offset + field.wire_width > size:
            continue
        if field.type_name == 'struct':
            yield from _metadata_fields(field.as_struct())
        elif field.type_name in {'block', 'array'}:
            rows = field.as_block() if field.type_name == 'block' else field.as_array()
            for row in rows:
                yield from _metadata_fields(row)
        elif _name_reference(field):
            yield field, 'name'
        elif (field.clean_name == 'editor folder' or
              # Halo 2's serialized object datum predates the named field.
              not field.clean_name and field.type_name == 'short integer'
              and struct.name == 'scenario_object_datum_struct'):
            yield field, 'folder'


def _folder_path(block, index):
    parts, visited = [], set()
    while index != -1:
        if index in visited or not 0 <= index < len(block):
            raise ValueError(f'Invalid scenario editor folder hierarchy at index {index}')
        visited.add(index)
        row = block[index]
        parts.append(str(row.field('name').value))
        index = int(row.field('parent folder').value)
    return tuple(reversed(parts))


def _compact_metadata(document, resource, old, origins, baseline, changed):
    """Translate both newly copied scenario indices and retained local indices."""
    roots = {'scenario': document.tag.root(), 'resource': old.root()}
    target_root = resource.tag.root()
    name_field = target_root.field('names') or target_root.field('object names')
    folder_field = target_root.field('editor folders')
    if name_field is None and folder_field is None:
        return
    tables = {}
    for origin, root in roots.items():
        names = root.field('object names') or root.field('names')
        folders = root.field('editor folders')
        tables[origin] = ((names.as_block() or ()) if names is not None else (),
                          (folders.as_block() or ()) if folders is not None else ())
    names, folders = {}, {}
    remaps = {origin: ({-1: -1}, {-1: -1}) for origin in roots}
    renamed_names, renamed_folders = {}, {}
    if 'object names' in changed:
        field = baseline.field('object names')
        if field is not None:
            renamed_names = {str(row.field('name').value): i for i, row in enumerate(field.as_block())
                             if i < len(tables['scenario'][0])}
    if 'editor folders' in changed:
        field = baseline.field('editor folders')
        if field is not None:
            renamed_folders = {_folder_path(field.as_block(), i): i for i in range(len(field.as_block()))
                               if i < len(tables['scenario'][1])}

    def add_name(origin, index):
        mapping = remaps[origin][0]
        if index in mapping:
            return
        rows = tables[origin][0]
        if not 0 <= index < len(rows):
            raise ValueError(f'{resource.path}: invalid object name index {index}')
        key = str(rows[index].field('name').value)
        entry = (origin, index)
        if origin == 'resource' and key in renamed_names:
            entry = ('scenario', renamed_names[key])
            key = str(tables['scenario'][0][entry[1]].field('name').value)
        if not key:
            mapping[index] = -1
            return
        if key not in names:
            names[key] = entry
        mapping[index] = list(names).index(key)

    def add_folder(origin, index):
        mapping = remaps[origin][1]
        if index in mapping:
            return
        rows = tables[origin][1]
        # Native defaults in older tags may use zero for an absent folder table.
        if index == 0 and not len(rows):
            mapping[index] = -1
            return
        key = _folder_path(rows, index)
        if origin == 'resource' and key in renamed_folders:
            source_index = renamed_folders[key]
            add_folder('scenario', source_index)
            mapping[index] = remaps['scenario'][1][source_index]
            return
        parent = int(rows[index].field('parent folder').value)
        add_folder(origin, parent)
        if key not in folders:
            folders[key] = (origin, index)
        mapping[index] = list(folders).index(key)

    # Each top-level payload knows which table its indices currently address.
    for name, origin in origins.items():
        field = target_root.field(name)
        if field is None or field.type_name != 'block' or name in METADATA:
            continue
        for row in field.as_block():
            for leaf, kind in _metadata_fields(row):
                if name_field is not None and kind == 'name':
                    add_name(origin, int(leaf.value))
                    leaf.set(remaps[origin][0][int(leaf.value)])
                elif folder_field is not None and kind == 'folder':
                    add_folder(origin, int(leaf.value))
                    leaf.set(remaps[origin][1][int(leaf.value)])

    for field, entries, table_index in ((name_field, names, 0), (folder_field, folders, 1)):
        if field is None:
            continue
        block = field.as_block()
        block.clear()
        for origin, index in entries.values():
            original_rows = tables[origin][table_index]
            try:
                row_index = block.paste(len(block), original_rows.snapshot(index))
                row = block[row_index]
            except ValueError:
                row = block[block.add()]
                _copy_struct(original_rows[index], row)
            if table_index == 1:
                parent = int(tables[origin][1][index].field('parent folder').value)
                row.field('parent folder').set(remaps[origin][1][parent])
            else:
                # Names of parents in other resources are external references.
                # Only placements actually in this resource get local metadata.
                from foundry_runtime.tags.scenario_objects import name_metadata
                for value in name_metadata(row, document.game):
                    if value is not None:
                        value.set(-1)

    if name_field is not None:
        from foundry_runtime.tags.scenario_objects import name_metadata, native_object_type
        for target_name, source_name in OBJECT_BLOCKS.items():
            field = target_root.field(target_name)
            if field is None or source_name == 'light volumes':
                continue
            for index, row in enumerate(field.as_block()):
                name = row.field('name')
                if name is None or name.value == -1:
                    continue
                entry = name_field.as_block()[name.value]
                type_field, index_field = name_metadata(entry, document.game)
                type_field.set(native_object_type(document.game, source_name))
                index_field.set(index)


def _layer_index(document, resource, per_bsp):
    layer = resource.tag.root().field('layer identifier')
    if layer is None:
        raise ValueError(f'{resource.path}: per-BSP resource is missing its layer identifier')
    reference = resource.reference(layer.as_struct(), 'bsp layer reference')
    if reference is None:
        if per_bsp:
            raise ValueError(f'{resource.path}: per-BSP resource has no BSP layer reference')
        return -1
    matches = []
    for index, row in enumerate(document.block(document.tag.root(), 'structure bsps')):
        bsp = document.reference(row, 'structure bsp')
        if bsp is not None and bsp.RelativePath.casefold() == reference.RelativePath.casefold():
            matches.append(index)
    if len(matches) != 1:
        raise ValueError(f'{resource.path}: per-BSP layer must match exactly one scenario BSP')
    return matches[0]


def _copy_layer_placements(source, destination, layer):
    """Select by scenario BSP index before compacting resource-local metadata."""
    selected = []
    for index, row in enumerate(source):
        data = row.field('object data')
        owner = data.as_struct() if data is not None else row
        binding = owner.field('editing bound to bsp') or owner.field('editor bound to bsp')
        if binding is None or binding.value is None:
            raise ValueError(f'{row.path}: cannot determine per-BSP placement ownership')
        if int(binding.value) == layer:
            selected.append(index)
    destination.clear()
    if not selected:
        return
    try:
        destination.copy_from(source)
    except ValueError:
        # Serialized older layouts may require a field conversion. Only
        # convert the selected rows, not every placement in the scenario.
        for index in selected:
            try:
                destination.paste(len(destination), source.snapshot(index))
            except ValueError:
                _copy_struct(source[index], destination[destination.add()])
    else:
        if len(selected) != len(source):
            # Cross-document snapshots can reject matching layouts with
            # different schema identities. Bulk copy first, then use local
            # snapshots to retain unnamed bits without scalar-by-scalar edits.
            snapshots = [destination.snapshot(index) for index in selected]
            destination.clear()
            for snapshot in snapshots:
                destination.paste(len(destination), snapshot)


def _copy_layer_field(source, destination, layer):
    if destination.clean_name != 'decorators':
        _copy_layer_placements(source.as_block(), destination.as_block(), layer)
        return
    # Decorators nest their placements inside sets. Copy the brush/palette and
    # set definitions, selecting placements without duplicating huge buffers.
    target = destination.as_block()
    target.clear()
    for row in source.as_block():
        output = target[target.add()]
        _copy_struct(row, output, exclude={'sets'})
        sets = output.field('sets').as_block()
        for source_set in row.field('sets').as_block():
            target_set = sets[sets.add()]
            _copy_struct(source_set, target_set, exclude={'placements'})
            _copy_layer_placements(source_set.field('placements').as_block(),
                                   target_set.field('placements').as_block(), layer)


def _sync_resource(document, resource, is_changed, per_bsp, baseline, partitioned=False):
    source = document.tag.root()
    original = TagDocument(resource.path, tags_root=document.tags_root, game=document.game,
                           definitions=document.definitions, must_exist=True).tag
    target = resource.tag.root()
    mapping = {f.clean_name: _source_name(f.clean_name, source) for f in target.fields()
               if f.clean_name and source.field(_source_name(f.clean_name, source)) is not None}
    object_resource = any(target.field(name) is not None for name in OBJECT_BLOCKS)
    relevant = set(mapping.values())
    if object_resource:
        relevant.add('object_salts')
    if resource.system_path.suffix == '.scenario_cinematics_resource':
        relevant.add('cinematics')
    changed = {name for name in relevant if is_changed(name)}
    if not changed:
        return False
    layer = _layer_index(document, resource, per_bsp) if partitioned or per_bsp else None

    # Some stock H2 resources omit the trailing editor-folder table entirely.
    # Materialize the current classic root while retaining its existing data.
    if document.game == 'halo2' and len(target.raw) < target.size:
        schema = document.definitions / document.definitions_profile / (resource.system_path.suffix[1:] + '.json')
        upgraded = resource.api.TagFile.new_classic(schema, document.game)
        _copy_struct(target, upgraded.root())
        resource._tag = upgraded
        target = resource.tag.root()

    # The old H3/ODST cinematic layout predates the cinematics block.
    if (resource.system_path.suffix == '.scenario_cinematics_resource'
            and 'cinematics' in changed and target.field('cinematics') is None):
        schema = document.definitions / document.definitions_profile / 'scenario_cinematics_resource.json'
        upgraded = resource.api.TagFile.new(schema)
        _copy_struct(target, upgraded.root())
        resource._tag = upgraded
        target = resource.tag.root()
        mapping['cinematics'] = 'cinematics'

    origins = {f.clean_name: 'resource' for f in target.fields() if f.clean_name not in METADATA}
    # Placements, palettes, groups and salts form a unit. Replacing any of them
    # must not leave a sibling category addressing an obsolete palette/table.
    object_fields = {name for name in mapping if (
        name in OBJECT_BLOCKS or name in {'device groups', 'going away', 'neuticles'} or
        ('palette' in name and name not in {
            'acoustics palette', 'atmosphere palette', 'camera fx palette', 'weather palette'}))}
    object_dependencies = {mapping[name] for name in object_fields} | {
        'object names', 'editor folders', 'structure bsps'}
    replace_objects = object_resource and bool(object_dependencies.intersection(changed))
    replace_structure = ('structure references' in mapping and
                         (replace_objects or bool(changed - METADATA)))
    updates = set(changed)
    for group in DEPENDENCIES:
        if group.intersection(changed):
            updates.update(group.intersection(relevant))
    for name, source_name in mapping.items():
        if name in METADATA:
            continue
        if (source_name in updates or replace_objects and name in object_fields
                or replace_structure and name == 'structure references'
                or 'structure bsps' in changed and 'structure references' in mapping):
            if layer is not None and (name in OBJECT_BLOCKS or name in {'decals', 'decorators'}):
                _copy_layer_field(source.field(source_name), target.field(name), layer)
            else:
                _copy_field(source.field(source_name), target.field(name))
            origins[name] = 'scenario'

    salts = source.field('object_salts')
    if salts is not None and object_resource:
        from foundry_runtime.tags.scenario_objects import native_object_type
        for field in target.fields():
            block = SALT_BLOCKS.get(field.clean_name)
            if field.clean_name == 'next object id salt':
                block = next((source_name for name, source_name in OBJECT_BLOCKS.items()
                              if target.field(name) is not None), None)
            if block is not None and block != 'light volumes':
                index = native_object_type(document.game, block)
                field.set(salts.as_array()[index].field('salt').value)

    _compact_metadata(document, resource, original, origins, baseline, changed)
    return resource.tag.write_to_bytes() != original.write_to_bytes()


def _stage(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=path.parent)
    temporary = Path(temporary)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(data)
        return temporary
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _commit(documents):
    staged, replaced = [], []
    try:
        for document in documents:
            path = document.system_path
            previous = path.read_bytes() if path.exists() else None
            staged.append((path, _stage(path, document.tag.write_to_bytes()), previous))
        for path, temporary, previous in staged:
            os.replace(temporary, path)
            replaced.append((path, previous))
    except BaseException:
        for path, previous in reversed(replaced):
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                restore = _stage(path, previous)
                try:
                    os.replace(restore, path)
                finally:
                    restore.unlink(missing_ok=True)
        raise
    finally:
        for _, temporary, _ in staged:
            temporary.unlink(missing_ok=True)


def save_scenario(document):
    """Save the main scenario and affected existing resources together."""
    references = list(_references(document))
    partitioned = {reference.Extension for reference, per_bsp in _references(document, existing_only=False)
                   if per_bsp}
    if not references:
        document.system_path.parent.mkdir(parents=True, exist_ok=True)
        document.tag.write_atomic(document.system_path)
        return
    # Read the last saved scenario to distinguish edits from resource-only data.
    # New scenarios compare against an empty native scenario of the same game.
    baseline = TagDocument(document.path, tags_root=document.tags_root, game=document.game,
                           definitions=document.definitions)
    changes = {}

    def is_changed(name):
        if name not in changes:
            changes[name] = (_fingerprint(document.tag.root().field(name)) !=
                             _fingerprint(baseline.tag.root().field(name)))
        return changes[name]
    resources = []
    try:
        for reference, per_bsp in references:
            resource = TagDocument(reference, tags_root=document.tags_root, game=document.game,
                                   definitions=document.definitions, must_exist=True)
            resources.append(resource)
            resource.tag_has_changes = _sync_resource(
                document, resource, is_changed, per_bsp, baseline.tag.root(),
                partitioned=reference.Extension in partitioned)
        _commit([resource for resource in resources if resource.tag_has_changes] + [document])
    finally:
        baseline._tag = None
        for resource in resources:
            resource._tag = None
            resource.valid = False
