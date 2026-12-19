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

from .backend import TagDocument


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
PAIRED_PLACEMENT_GROUPS = frozenset({'*cen', '*ipd', '*ehi', '*qip', '*eap'})

SALT_BLOCKS = {
    'next scenery object id salt': 'scenery', 'next block object id salt': 'crates',
    'next machine id salt': 'machines', 'next control id salt': 'controls',
    'next terminal id salt': 'terminals', 'next light fixture id salt': 'light fixtures',
}

METADATA = {'names', 'object names', 'editor folders'}
NEUTICLE_FIELDS = {'neuticles', 'neuticle palette'}
CREATURE_PALETTE = 'creature palette'
CREATURE_SELECTORS = {CREATURE_PALETTE, 'flocks', 'designer zones'}
LIGHT_FIELDS = {'lights': 'light volumes', 'light palette': 'light volumes palette'}
LEGACY_SOUND_CLUSTERS = 'cluster data'

# These blocks address each other by index, even when only one block changed.
DEPENDENCIES = (
    {'decals', 'decal palette'},
    {'decorators', 'decorator palette'},
    {'thespian', 'scripting data', 'character palette'},
    {'trigger volumes', 'scenario trigger volumes mopp code'},
    NEUTICLE_FIELDS,
    {'light volumes', 'light volumes palette'},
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


def _fingerprint(field, *, canonical_block_counts=False):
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
            raw = row.raw
            children = dynamic_fields(row)
            if canonical_block_counts:
                children = tuple(children)
                raw = bytearray(raw)
                for child in children:
                    # Some tag writers leave the inline count stale. The
                    # parsed child block supplies the authoritative count.
                    if child.type_name == 'block' and child.offset + 4 <= len(raw):
                        raw[child.offset:child.offset + 4] = len(child.as_block()).to_bytes(4, 'little')
            digest.update(raw)
            # Scalar values are already in raw bytes. Only recurse into values
            # stored outside the row; decorator buffers can contain millions of
            # scalar fields, and walking those in Python makes every save slow.
            for child in children:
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
    elif (source.type_name == 'int64 integer' and kind == 'long integer'
          and source.clean_name in {
              'field pointer skip', 'child shape vtable', 'child shape pointer',
              'm_data pointer', 'mopp code pointer', 'mopp data skip',
              'collision bsp reference pointer0', 'collision bsp reference pointer1',
          }):
        # Old BSP layouts have 32-bit slots for these runtime Havok
        # pointers. Sapien rebuilds them when loading the shape.
        destination.set(0)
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


def _compact_metadata(document, resource, old, origins, baseline, changed, *, scenario=None, resource_tails=None):
    """Translate both newly copied scenario indices and retained local indices."""
    roots = {'scenario': document.tag.root() if scenario is None else scenario, 'resource': old.root()}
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
        tail = resource_tails.get(name) if resource_tails else None
        for index, row in enumerate(field.as_block()):
            row_origin = 'resource' if tail is not None and index >= tail else origin
            for leaf, kind in _metadata_fields(row):
                if name_field is not None and kind == 'name':
                    add_name(row_origin, int(leaf.value))
                    leaf.set(remaps[row_origin][0][int(leaf.value)])
                elif folder_field is not None and kind == 'folder':
                    add_folder(row_origin, int(leaf.value))
                    leaf.set(remaps[row_origin][1][int(leaf.value)])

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
                from .scenario_objects import name_metadata
                for value in name_metadata(row, document.game):
                    if value is not None:
                        value.set(-1)

    if name_field is not None:
        from .scenario_objects import name_metadata, native_object_type
        owned = set()
        for target_name, source_name in OBJECT_BLOCKS.items():
            field = target_root.field(target_name)
            if field is None or source_name == 'light volumes':
                continue
            for index, row in enumerate(field.as_block()):
                name = row.field('name')
                if name is None or name.value == -1:
                    continue
                if resource_tails:
                    if name.value in owned:
                        raise ValueError(f'{resource.path} would assign one object name to two placements.')
                    owned.add(name.value)
                entry = name_field.as_block()[name.value]
                type_field, index_field = name_metadata(entry, document.game)
                type_field.set(native_object_type(document.game, source_name, row if document.game == 'halo3odst' else None))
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


def _object_palette_key(row):
    ref = row.field('name').value
    return (ref[0], ref[1].replace('\\', '/').casefold()) if ref else None


def append_creature_palette(destination, indexed_rows):
    return append_object_palette(destination, indexed_rows, CREATURE_PALETTE)


def append_object_palette(destination, indexed_rows, palette):
    """Preserve the existing selectors and map a second palette into it."""
    from .scenario_markers import block_definition

    limit = block_definition('reach', palette)['max_count']
    keys = [_object_palette_key(row) for row in destination]
    by_key = {key: i for i, key in reversed(tuple(enumerate(keys)))}
    slots = {-1: -1}
    for i, row in indexed_rows:
        key = _object_palette_key(row)
        if i < len(keys) and keys[i] == key:
            slot = i
        elif key in by_key:
            slot = by_key[key]
        else:
            if len(keys) >= limit:
                raise ValueError(f'The combined {palette} exceeds the Reach limit.')
            slot = destination.add()
            _copy_struct(row, destination[slot])
            by_key[key] = slot
            keys.append(key)
        slots[i] = slot
    return slots


def _retain_linked_placements(document, source, baseline, target, old, fields, copied):
    """Carry linked-only placements and their palette references through a paired save."""
    from .scenario_markers import block_definition
    from .scenario_object_resource_merge import bsp_mapping, remap_bsp_fields
    from .scenario_objects import object_identifier

    def bsp_names(owner, field):
        return tuple(ref.RelativePath.casefold() if (ref := document.reference(row, 'structure bsp')) else None
                     for row in document.block(owner, field))

    def placement_key(row, names):
        identity = object_identifier(row)
        if identity is None:
            return None
        uid, kind, owner, bsp = identity.key
        if owner == 0 and 0 <= bsp < len(names) and names[bsp] is not None:
            bsp = names[bsp]
        return uid, kind, owner, bsp

    saved_bsps, draft_bsps = (bsp_names(owner, 'structure bsps') for owner in (baseline, source))
    linked_bsps = bsp_names(old, 'structure references')
    tails, remap = {}, None
    for local, name, palette, _ in fields:
        destination = document.block(target, local)
        if local not in copied:
            if len(destination) and draft_bsps != linked_bsps:
                if remap is None:
                    remap = bsp_mapping(document, source, old)
                for row in destination:
                    remap_bsp_fields(row, remap)
            continue
        previous, authored = (document.block(owner, name) for owner in (baseline, source))
        original = document.block(old, local)
        known = {placement_key(row, saved_bsps) for row in previous}
        known.update(placement_key(row, draft_bsps) for row in authored)
        retained = []
        for index, row in enumerate(original):
            identity = placement_key(row, linked_bsps)
            if identity is None and row.field('type').value >= 0:
                raise ValueError(f'Assign scenario IDs to the linked {name} before saving their resource.')
            if identity is not None and identity not in known:
                retained.append(index)
        if len(destination) + len(retained) > block_definition('reach', name)['max_count']:
            raise ValueError(f'Keeping the linked {name} would exceed the Reach placement limit.')
        previous_palette = {_object_palette_key(row) for row in document.block(baseline, palette)}
        old_palette = document.block(old, palette)
        used = {original[i].field('type').value for i in retained}
        if any(not -1 <= slot < len(old_palette) for slot in used):
            raise ValueError(f'The linked {name} use an invalid palette slot.')
        retained_palette = ((i, row) for i, row in enumerate(old_palette)
                            if i in used or _object_palette_key(row) not in previous_palette)
        slots = append_object_palette(document.block(target, palette), retained_palette, palette)
        if not retained:
            continue
        if remap is None:
            remap = bsp_mapping(document, source, old)
        tails[local] = len(destination)
        for index in retained:
            row = destination[destination.paste(len(destination), original.snapshot(index))]
            remap_bsp_fields(row, remap)
            slot = row.field('type')
            slot.set(slots[slot.value])
    return tails


def _sync_linked_creatures(document, resource, original, changed, baseline):
    source, target = document.tag.root(), resource.tag.root()
    stored = target.field('creatures')
    placements = stored.as_block()
    old_palette = original.root().field(CREATURE_PALETTE).as_block()
    authored = baseline.field(CREATURE_PALETTE).as_block()
    if 'creatures' in changed:
        # Leave the regular placement writer in charge only when the main
        # tag represents the placement data already stored in the resource.
        same_palette = all(0 <= i < min(len(old_palette), len(authored)) and
                           _object_palette_key(old_palette[i]) == _object_palette_key(authored[i])
                           for row in placements if (i := row.field('type').value) != -1)
        if len(placements) and (not same_palette or _fingerprint(stored) != _fingerprint(baseline.field('creatures'))):
            raise ValueError('Merge the linked Creatures resource before saving changes to its placements.')
        return None
    if 'structure bsps' in changed and len(placements):
        raise ValueError('Merge the linked Creatures resource before changing its BSP references.')
    if CREATURE_SELECTORS & changed:
        destination = target.field(CREATURE_PALETTE).as_block()
        destination.copy_from(source.field(CREATURE_PALETTE).as_block())
        used = {row.field('type').value for row in placements}
        primary = {_object_palette_key(row) for row in authored}
        retained = ((i, row) for i, row in enumerate(old_palette) if i in used or _object_palette_key(row) not in primary)
        slots = append_creature_palette(destination, retained)
        for row in placements:
            field = row.field('type')
            if field.value not in slots:
                raise ValueError('The linked Creatures resource has an invalid placement palette index.')
            field.set(slots[field.value])
    if changed & METADATA:
        _compact_metadata(document, resource, original, {'creatures': 'resource'}, baseline, changed)
    elif not CREATURE_SELECTORS & changed:
        return False
    return resource.tag.write_to_bytes() != original.write_to_bytes()


def _sync_linked_lights(document, resource, original, changed, baseline):
    target = resource.tag.root()
    if changed.intersection(LIGHT_FIELDS.values()):
        stored = {name: _fingerprint(target.field(name)) for name in LIGHT_FIELDS if len(target.field(name).as_block())}
        if any(stamp != _fingerprint(baseline.field(LIGHT_FIELDS[name])) for name, stamp in stored.items()):
            # Foundry stores only used names and folders in the resource. Try
            # that projection before deciding the placement data diverges.
            for local, authored in LIGHT_FIELDS.items():
                _copy_field(baseline.field(authored), target.field(local))
            _compact_metadata(document, resource, original, {'lights': 'scenario'}, baseline, set(), scenario=baseline)
            if any(stamp != _fingerprint(target.field(name)) for name, stamp in stored.items()):
                raise ValueError('Merge the linked Light Volumes resource before saving changes to its lights.')
        return None
    if 'structure bsps' in changed and len(target.field('lights').as_block()):
        raise ValueError('Merge the linked Light Volumes resource before changing its BSP references.')
    if changed & METADATA:
        _compact_metadata(document, resource, original, {'lights': 'resource'}, baseline, changed)
        return resource.tag.write_to_bytes() != original.write_to_bytes()
    return False


def _guard_linked_cutscenes(document, resource, original, changed, baseline):
    from .scenario_cutscene_resource_merge import FIELDS

    target = resource.tag.root()
    for local, primary in FIELDS:
        field = target.field(local)
        if primary not in changed or field is None or not len(field.as_block()):
            continue
        stored = _fingerprint(field)
        old = baseline.field(primary)
        if stored == _fingerprint(old):
            continue
        if local == 'flags':
            # The sidecar keeps a compact editor folder table. Compare the
            # same projection that an ordinary paired save would write.
            _copy_field(old, field)
            _compact_metadata(document, resource, original, {'flags': 'scenario'}, baseline, set(), scenario=baseline)
            if stored == _fingerprint(field):
                continue
        raise ValueError(f'Merge Cutscenes before saving changes to the different split {primary}.')


def _sync_resource(document, resource, is_changed, per_bsp, baseline, partitioned=False, *, prepared_decorators=False):
    source = document.tag.root()
    original = TagDocument(resource.path, tags_root=document.tags_root, game=document.game,
                           definitions=document.definitions, must_exist=True).tag
    target = resource.tag.root()
    mapping = {f.clean_name: _source_name(f.clean_name, source) for f in target.fields()
               if f.clean_name and source.field(_source_name(f.clean_name, source)) is not None}
    ignored = {LEGACY_SOUND_CLUSTERS} if document.game == 'reach' and resource.tag.group_tag == '*sce' else set()
    for name in ignored:
        # Reach uses the main scenario or the separate cluster resource. Keep
        # the old embedded records exactly as stored in the sound resource.
        mapping.pop(name, None)
    object_resource = any(target.field(name) is not None for name in OBJECT_BLOCKS)
    relevant = set(mapping.values())
    if object_resource:
        relevant.add('object_salts')
    if resource.system_path.suffix == '.scenario_cinematics_resource':
        relevant.add('cinematics')
    linked_creatures = (document.game == 'reach' and resource.tag.group_tag == '*rea'
                        and target.field('creatures') is not None and target.field(CREATURE_PALETTE) is not None)
    paired_placements = (document.game == 'reach' and not (per_bsp or partitioned)
                         and resource.tag.group_tag in PAIRED_PLACEMENT_GROUPS)
    if linked_creatures:
        relevant.update(CREATURE_SELECTORS)
    linked_performances = document.game == 'reach' and resource.tag.group_tag == 'prf*' and not (per_bsp or partitioned)
    if linked_performances:
        from . import scenario_performance_resource_merge
        relevant.update(scenario_performance_resource_merge.SHARED)
    changed = {name for name in relevant if is_changed(name)}
    if not changed:
        return False
    if linked_performances:
        return scenario_performance_resource_merge.sync(document, resource, original, changed, baseline)
    if document.game == 'reach' and resource.tag.group_tag in {'sky*', 'cub*', 'sslt'} and not (per_bsp or partitioned):
        from . import scenario_lighting_resource_merge
        return scenario_lighting_resource_merge.sync(document, resource, original, changed, baseline)
    if document.game == 'reach' and resource.tag.group_tag == 'trg*' and not (per_bsp or partitioned):
        from . import scenario_trigger_resource_merge
        scenario_trigger_resource_merge.guard_paired_save(document, baseline, original.root(), changed)
    if document.game == 'reach' and resource.tag.group_tag == 'cin*' and not (per_bsp or partitioned):
        _guard_linked_cutscenes(document, resource, original, changed, baseline)
    if document.game == 'reach' and resource.tag.group_tag == 'dc*s' and 'decorators' in changed:
        if not resource.system_path.is_relative_to(document.tags_root):
            raise ValueError('Prepare a Resource Copy or merge Decorators before saving to another tag folder.')
        if not (prepared_decorators or per_bsp or partitioned):
            field = original.root().field('decorators')
            if field is not None and len(field.as_block()) and _fingerprint(field) != _fingerprint(baseline.field('decorators')):
                raise ValueError('Merge Decorators before replacing its different split source or saved bindings.')
    if linked_creatures:
        preserved = _sync_linked_creatures(document, resource, original, changed, baseline)
        if preserved is not None:
            return preserved
    if document.game == 'reach' and resource.tag.group_tag == '*igh' and all(target.field(name) is not None for name in LIGHT_FIELDS):
        preserved = _sync_linked_lights(document, resource, original, changed, baseline)
        if preserved is not None:
            return preserved
    if ((paired_placements or (document.game == 'reach' and resource.tag.group_tag == 'dgr*'))
            and changed <= METADATA | {'object_salts'}):
        # A name or folder edit elsewhere must leave the linked placement and
        # device group tables in their original namespaces.
        if not changed & METADATA:
            return False
        origins = {name: 'resource' for name in mapping if name not in METADATA}
        _compact_metadata(document, resource, original, origins, baseline, changed)
        return resource.tag.write_to_bytes() != original.write_to_bytes()
    emitter_fields = (NEUTICLE_FIELDS
                      if document.game == 'reach' and resource.tag.group_tag == '*fsc' else set())
    if changed <= emitter_fields:
        # Emitters have their own palette and use no object/BSP/folder indices.
        # Leave linked effect placements and their metadata in their original namespace.
        for name in NEUTICLE_FIELDS:
            _copy_field(source.field(name), target.field(name))
        return resource.tag.write_to_bytes() != original.write_to_bytes()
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

    origins = {f.clean_name: 'resource' for f in target.fields() if f.clean_name not in METADATA | ignored}
    # Placements, palettes, groups and salts form a unit. Replacing any of them
    # must not leave a sibling category addressing an obsolete palette/table.
    object_fields = {name for name in mapping if (
        name in OBJECT_BLOCKS or name in {'device groups', 'going away', 'neuticles'} or
        ('palette' in name and name not in {
            'acoustics palette', 'atmosphere palette', 'camera fx palette', 'weather palette'}))}
    object_fields.difference_update(emitter_fields)
    object_dependencies = {mapping[name] for name in object_fields} | {
        'object names', 'editor folders', 'structure bsps'}
    replace_objects = object_resource and bool(object_dependencies.intersection(changed))
    object_updates = object_fields if replace_objects else set()
    paired_fields = ()
    if paired_placements and replace_objects:
        from .scenario_object_resource_merge import GROUPS
        paired_fields = next(fields for group, fields in GROUPS.values() if group == resource.tag.group_tag)
        if 'structure bsps' not in changed:
            # A Reach scenery resource also holds crates. Copy only the
            # changed placement and palette pairs within the shared file.
            object_updates = {field for local, name, palette, _ in paired_fields
                              if name in changed or palette in changed for field in (local, palette)}
    if (replace_objects and document.game == 'reach' and resource.tag.group_tag == 'dgr*'
            and 'device groups' in object_fields and 'device groups' not in changed):
        authored = tuple(row.field('name').value for row in source.field('device groups').as_block())
        stored = tuple(row.field('name').value for row in target.field('device groups').as_block())
        if authored != stored:
            from .scenario_devices import guard_linked_lights
            guard_linked_lights(document, authored, loaded_groups=original.root())
    replace_structure = ('structure references' in mapping and
                         (replace_objects or bool(changed - METADATA)))
    updates = set(changed)
    for group in DEPENDENCIES:
        if group.intersection(changed):
            updates.update(group.intersection(relevant))
    for name, source_name in mapping.items():
        if name in METADATA:
            continue
        if (source_name in updates or name in object_updates
                or replace_structure and name == 'structure references'
                or 'structure bsps' in changed and 'structure references' in mapping):
            if layer is not None and (name in OBJECT_BLOCKS or name in {'decals', 'decorators'}):
                _copy_layer_field(source.field(source_name), target.field(name), layer)
            else:
                _copy_field(source.field(source_name), target.field(name))
            origins[name] = 'scenario'

    resource_tails = (_retain_linked_placements(document, source, baseline, target, original.root(),
                                                 paired_fields, object_updates) if paired_fields else None)
    salts = source.field('object_salts')
    if linked_creatures and replace_objects:
        primary = {_object_palette_key(row) for row in baseline.field(CREATURE_PALETTE).as_block()}
        palette = target.field(CREATURE_PALETTE).as_block()
        old_palette = original.root().field(CREATURE_PALETTE).as_block()
        append_creature_palette(palette, ((i, row) for i, row in enumerate(old_palette) if _object_palette_key(row) not in primary))
    if salts is not None and object_resource:
        from .scenario_objects import object_type_indices
        salt_fields = []
        for field in target.fields():
            block = SALT_BLOCKS.get(field.clean_name)
            if field.clean_name == 'next object id salt':
                block = next((source_name for name, source_name in OBJECT_BLOCKS.items()
                              if target.field(name) is not None), None)
            if block is not None and block != 'light volumes':
                salt_fields.append((field, block))
        type_indices = object_type_indices(document, {block for _, block in salt_fields})
        for field, block in salt_fields:
            salt = salts.as_array()[type_indices[block]].field('salt').value
            field.set(max(salt, field.value) if paired_placements else salt)

    _compact_metadata(document, resource, original, origins, baseline, changed, resource_tails=resource_tails)
    updated = resource.tag.write_to_bytes() != original.write_to_bytes()
    if (updated and document.game == 'reach' and resource.tag.group_tag == 'cin*'
            and not resource.system_path.is_relative_to(document.tags_root)):
        raise ValueError('Prepare a Resource Copy or merge Cutscenes before saving to another tag folder.')
    return updated


def _stage(path, data):
    from .scenario_save_history import FilePayload
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=path.parent)
    temporary = Path(temporary)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            if isinstance(data, FilePayload):
                data.write_to(stream)
            else:
                stream.write(data)
        return temporary
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _commit(documents):
    _commit_files((document.system_path, document.tag.write_to_bytes()) for document in documents)


def _commit_files(files, *, expected=None, capture=False, file_backed=None, verify=None):
    from .scenario_save_history import FilePayload, current, disk_revision, file_bytes, revision
    history = current()
    if history is not None:
        files, expected = history.plan(files, expected)
        file_backed = history.file_backed
    file_backed = file_backed or {}
    staged, replaced = [], []
    payloads = {}
    rollback = []
    try:
        for path, data in files:
            tracked = file_backed.get(path)
            on_disk = isinstance(data, FilePayload) or tracked is not None
            previous = None if on_disk else file_bytes(path)
            actual = disk_revision(path) if on_disk else revision(previous)
            if expected is not None and actual != expected[path]:
                raise ValueError(f'{path.name} changed on disk during the save.')
            if on_disk and actual is not None:
                if tracked is not None and tracked.digest == actual and disk_revision(tracked.path) == actual:
                    previous = tracked
                else:
                    storage = (tracked or data).path.parent.parent
                    previous = FilePayload.capture(path, storage)
                    if previous.digest != actual:
                        raise ValueError(f'{path.name} changed while saving its previous version.')
            script_input = path.suffix.casefold() in {'.hsc', '.scenario_hs_source_file'}
            priority = (1 if data is None and (on_disk or script_input)
                        else -1 if isinstance(data, FilePayload) or script_input else 0)
            staged.append((path, _stage(path, data) if data is not None else None, previous, actual, priority))
            if history is not None:payloads[path] = data
            if capture:
                rollback.append((path, previous, revision(data)))
        if any(priority for _, _, _, _, priority in staged):
            # Publish generated tags before their references and retire them afterwards.
            staged.sort(key=lambda item: item[-1])
            for path, _, _, actual, _ in staged:
                if disk_revision(path) != actual:
                    raise ValueError(f'{path.name} changed on disk during the save.')
        if verify is not None:
            verify()
        for path, temporary, previous, _, _ in staged:
            if temporary is None:
                path.unlink(missing_ok=True)
            else:
                os.replace(temporary, path)
            replaced.append((path, previous))
        if history is not None:
            history.committed.update((path,(previous,payloads[path])) for path,previous in replaced)
            for path, source in history.acknowledged_sources.items():
                history.committed.setdefault(path, (source, source))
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
        for _, temporary, _, _, _ in staged:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return tuple(rollback)


def save_scenario(document, *, within=None):
    """Save the main scenario and affected existing resources together."""
    references = [(reference, per_bsp) for reference, per_bsp in _references(document)
                  if within is None or (document.tags_root / reference.RelativePathWithExtension).resolve().is_relative_to(within)]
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
