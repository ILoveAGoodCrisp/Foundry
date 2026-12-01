"""Translate a Reach object resource into the scenario's index spaces."""
from collections import defaultdict
from math import isfinite

from .scenario_markers import block_definition, field_name, scenario_schema
from .scenario_object_edits import remap_indices
from .scenario_objects import name_metadata, native_object_type, object_identifier
from .scenario_resources import (CREATURE_PALETTE, LEGACY_SOUND_CLUSTERS, _copy_struct, _fingerprint,
                                 _folder_path, _metadata_fields, append_object_palette)
from . import scenario_acoustics as acoustics, scenario_neuticles as neuticles
from . import scenario_lights as lights, scenario_light_names as light_names
from .scenario_environment_references import FIELDS as ENVIRONMENT_SELECTORS


GROUPS = {
    'SCENERY': ('*cen', (('scenerys', 'scenery', 'scenery palette', 'next scenery object id salt'),
                        ('crates', 'crates', 'crate palette', 'next block object id salt'))),
    'BIPEDS': ('*ipd', (('bipeds', 'bipeds', 'biped palette', 'next object id salt'),)),
    'VEHICLES': ('*ehi', (('vehicles', 'vehicles', 'vehicle palette', 'next object id salt'),)),
    'EQUIPMENT': ('*qip', (('equipments', 'equipment', 'equipment palette', 'next object id salt'),)),
    'WEAPONS': ('*eap', (('weapons', 'weapons', 'weapon palette', 'next object id salt'),)),
    'DEVICES': ('dgr*', (('machines', 'machines', 'machine palette', 'next machine id salt'),
                         ('controls', 'controls', 'control palette', 'next control id salt'),
                         ('terminals', 'terminals', 'terminal palette', 'next terminal id salt'))),
    'SOUND': ('*sce', (('sound_scenerys', 'sound scenery', 'sound scenery palette', 'next object id salt'),)),
    'EFFECTS': ('*fsc', (('effect_scenerys', 'effect scenery', 'effect scenery palette', 'next object id salt'),)),
    'CREATURES': ('*rea', (('creatures', 'creatures', CREATURE_PALETTE, 'next object id salt'),)),
    'LIGHTS': ('*igh', (('lights', lights.PLACEMENTS, lights.PALETTE, 'next object id salt'),)),
}
LOCAL_PALETTES = {'sound scenery palette': 'sound_scenery palette', 'effect scenery palette': 'effect_scenery palette',
                  lights.PALETTE: 'light palette'}
PRESERVE_MAIN_PLACEMENTS = frozenset(GROUPS) - {'LIGHTS'}


def merge(document, resource, category, *, light_groups=None, preserve_main_placements=False):
    _, specs = GROUPS[category]
    main = document.tag.root()
    expected = {'names', 'going away', 'structure references', 'editor folders'}
    if category == 'DEVICES':
        expected.add('device groups')
    if category == 'SOUND':
        expected.update((LEGACY_SOUND_CLUSTERS, acoustics.PALETTE, *acoustics.BLOCKS))
    if category == 'EFFECTS':
        expected.update((neuticles.PALETTE, neuticles.PLACEMENTS))
    expected.update(name for local, _, palette, salt in specs for name in (local, LOCAL_PALETTES.get(palette, palette), salt))
    if {field.clean_name for field in resource.fields() if field.clean_name} != expected:
        raise ValueError('This split object resource has an incompatible Reach layout.')
    if len(document.block(resource, 'going away')):
        raise ValueError('The split object resource contains legacy environment objects.')
    if category == 'LIGHTS':
        return merge_lights(document, main, resource, light_groups)

    changed_fields = ('object names', 'editor folders', 'object_salts',
                      *(field for _, name, palette, _ in specs for field in (name, palette)))
    if category == 'DEVICES':
        changed_fields = (*changed_fields, 'device groups')
    if category == 'SOUND':
        changed_fields = (*changed_fields, *acoustics.BLOCKS)
    if category == 'EFFECTS':
        changed_fields = (*changed_fields, neuticles.PALETTE, neuticles.PLACEMENTS)
    before = {name: measure(main.field(name)) for name in changed_fields}
    bsps = bsp_mapping(document, main, resource)
    metadata = Metadata(document, main, resource)
    groups = merge_device_groups(document, main, resource, metadata) if category == 'DEVICES' else None
    name_updates = {}
    previous_bindings = {}
    ordinal_updates = {}
    main_only_rows = {}
    for local, name, palette, salt in specs:
        original = document.block(main, name)
        stored = document.block(resource, local)
        target_palette = document.block(main, palette)
        source_palette = document.block(resource, LOCAL_PALETTES.get(palette, palette))
        type_index = native_object_type('reach', name)
        name_updates[type_index] = {}
        original_rows = object_indices(original)
        # Copy into the main tag first, then use its snapshots, which retain
        # unnamed bytes and cross-version dynamic payloads.
        old_names = tuple(row.field('name').value for row in original)
        old_rows = tuple(original.snapshot(i) for i in range(len(original))) if preserve_main_placements else ()
        slots = None
        if preserve_main_placements or category == 'CREATURES':
            # Keep selectors into the main palette, including those outside
            # the placement block such as AI loadouts and flock palettes.
            slots = append_object_palette(target_palette, enumerate(source_palette), palette)
        else:
            target_palette.copy_from(source_palette)
        original.copy_from(stored)
        for index, row in enumerate(original):
            remap_bsp_fields(row, bsps)
            identity = object_identifier(row)
            type_slot = row.field('type').value
            if not -1 <= type_slot < len(source_palette):
                raise ValueError(f'The split {name} placement {index + 1} has an invalid palette index.')
            if slots is not None:
                row.field('type').set(slots[type_slot])
            if identity is not None and identity.type != type_index:
                raise ValueError(f'The split {name} placement {index + 1} has an invalid object type.')
            if groups is not None:
                remap_device_group_fields(row, groups, name, index)
        source_indices = object_indices(original)
        if preserve_main_placements and any(len({identity.key for identity in rows}) != len(rows)
                                            for rows in (original_rows, source_indices)):
            raise ValueError(f'The {name} placements contain ambiguous scenario IDs.')
        matched = match_slots(original_rows, source_indices)
        for old, incoming in matched.items():
            metadata.bind(original[incoming].field('name').value, old_names[old])
        order = [matched.get(index) for index in range(len(old_rows))] if preserve_main_placements else list(matched.values())
        retained = set(order)
        order.extend(i for i in range(len(original)) if i not in retained)
        if order != list(range(len(order))):
            snapshots = [old_rows[slot] if index is None else original.snapshot(index)
                         for slot, index in enumerate(order)]
            original.clear()
            for snapshot in snapshots:
                original.paste(len(original), snapshot)
        main_only_rows[name] = {slot for slot, index in enumerate(order) if index is None}
        destination = {index: slot for slot, index in enumerate(order)}
        slots = {index: index if preserve_main_placements else destination.get(matched.get(index), -1)
                 for index in original_rows.values()}
        previous_bindings[type_index] = old_names, slots
        if any(index != after for index, after in slots.items()):
            schema = scenario_schema('reach')
            root_type = schema['blocks'][schema['block']]['struct']
            spec = next(field for field in schema['structs'][root_type]['fields']
                        if field_name(field.get('name')) == name)
            ordinal_updates[spec['definition']] = slots

        max_rows = block_definition('reach', name)['max_count']
        if len(original) > max_rows or len(target_palette) > block_definition('reach', palette)['max_count']:
            raise ValueError(f'The split {name} or its palette exceeds the Reach limit.')
        counter = main.field('object_salts').as_array()[type_index].field('salt')
        counter.set(max(counter.value, resource.field(salt).value))

    for _, name, _, _ in specs:
        type_index = native_object_type('reach', name)
        for index, row in enumerate(document.block(main, name)):
            if index not in main_only_rows[name]:
                for field, kind in _metadata_fields(row):
                    field.set(metadata.name(field.value) if kind == 'name' else metadata.folder(field.value))
            slot = row.field('name').value
            if slot >= 0:
                if slot in name_updates[type_index]:
                    raise ValueError('Two split placements claim the same scenario object name.')
                name_updates[type_index][slot] = index

    if category == 'SOUND':
        merge_acoustics(document, main, resource, metadata, bsps)
    if category == 'EFFECTS':
        original_emitters = neuticles.catalog(document)
        for name in (neuticles.PALETTE, neuticles.PLACEMENTS):
            document.block(main, name).copy_from(document.block(resource, name))
        emitters = neuticles.catalog(document)
        neuticles.validate(neuticles.Edit(original_emitters, emitters), original_emitters)
        original_tags = {entry.uid: entry.path for entry in original_emitters.palette}
        new_tags = {entry.uid: entry.path for entry in emitters.palette}
        old_rows = {row.uid: row for row in original_emitters.rows}
        if any(not new_tags.get(row.palette)
               and (row != old_rows.get(row.uid) or original_tags.get(row.palette) != new_tags.get(row.palette))
               for row in emitters.rows):
            raise ValueError('A new or changed particle emitter uses a palette entry without a tag.')

    for name, rows in (('object names', metadata.names), ('editor folders', metadata.folders)):
        if len(rows) > block_definition('reach', name)['max_count']:
            raise ValueError(f'Merging would exceed the Reach limit for {name}.')

    owners = {slot: (kind, index) for kind, rows in name_updates.items() for slot, index in rows.items()}
    if len(owners) != sum(map(len, name_updates.values())):
        raise ValueError('Two split placement categories claim the same scenario object name.')
    for slot, row in enumerate(metadata.names):
        kind, index = name_metadata(row, 'reach')
        if slot in owners:
            target, ordinal = owners[slot]
            if kind.value >= 0 and kind.value not in name_updates:
                raise ValueError(f'The split resource would reassign the name {row.field("name").value!r}.')
            kind.set(target)
            index.set(ordinal)
        elif kind.value in name_updates:
            old_names, slots = previous_bindings[kind.value]
            if index.value in slots:
                # A second name can address an existing placement without
                # being its primary name. Keep that reference through reindexing.
                moved = slots[index.value] if old_names[index.value] != slot else -1
                index.set(moved)
                if moved == -1:
                    kind.set(-1)
    if ordinal_updates:
        # These selectors bind to placement ordinals rather than object names.
        selectors = []
        if ordinal_updates.keys() & {'scenario_biped_block', 'scenario_vehicle_block'}:
            selectors.append('squads')
        if 'scenario_machine_block' in ordinal_updates:
            selectors.append('ai pathfinding data')
        before.update((name, measure(main.field(name))) for name in selectors)
        remap_indices(document, ordinal_updates)
        changed_fields = (*changed_fields, *selectors)
    return tuple((name, before[name], measure(main.field(name))) for name in changed_fields)


def measure(field):
    rows = field.as_array() if field.type_name == 'array' else field.as_block()
    return len(rows), _fingerprint(field)


def light_group_references(document, resource):
    for row in document.block(resource, 'lights'):
        device = row.field('device data').as_struct()
        for name in ('power group', 'position group'):
            yield name, device.field(name).value


def light_group_labels(document, resource, groups):
    """Resolve the slots that the loaded light resource actually uses."""
    slots = {-1: ''}
    table = document.block(groups, 'device groups')
    for name, index in light_group_references(document, resource):
        if index in slots:
            continue
        if not 0 <= index < len(table) or not (group := table[index].field('name').value):
            raise ValueError(f'A split light volume refers to a missing {name}.')
        slots[index] = group.casefold()
    return slots


def light_group_slots(document, main, labels):
    table = document.block(main, 'device groups')
    named = defaultdict(list)
    for i, row in enumerate(table):
        named[row.field('name').value.casefold()].append(i)
    slots = {-1: -1}
    for index, label in labels.items():
        if index < 0:
            continue
        if index < len(table) and table[index].field('name').value.casefold() == label:
            slots[index] = index
        elif len(named[label]) == 1:
            slots[index] = named[label][0]
        else:
            raise ValueError(f'The split light device group {label!r} cannot be matched uniquely.')
    return slots


def merge_lights(document, main, resource, groups):
    changed = ('object names', 'editor folders', lights.PLACEMENTS, lights.PALETTE)
    before = {name: measure(main.field(name)) for name in changed}
    bsps = bsp_mapping(document, main, resource)
    metadata = Metadata(document, main, resource)
    rows = document.block(main, lights.PLACEMENTS)
    palette = document.block(main, lights.PALETTE)
    old_names = {slot for row in rows if (slot := row.field('name').value) >= 0}
    owned = set()
    if groups is None:
        groups = {i: i for i in light_group_labels(document, resource, main)}
    rows.copy_from(document.block(resource, 'lights'))
    palette.copy_from(document.block(resource, LOCAL_PALETTES[lights.PALETTE]))
    if len(rows) > lights.MAX_PLACEMENTS or len(palette) > lights.MAX_PALETTE:
        raise ValueError('The split light volumes or palette exceed the Reach limit.')
    for index, row in enumerate(rows):
        remap_bsp_fields(row, bsps)
        remap_device_group_fields(row, groups, lights.PLACEMENTS, index)
        slot = row.field('type').value
        if not -1 <= slot < len(palette):
            raise ValueError(f'Split light volume {index + 1} has an invalid palette slot.')
        if slot >= 0 and (not (ref := document.reference(palette[slot], 'name')) or ref.Extension != lights.EXTENSION):
            raise ValueError(f'Split light volume {index + 1} needs a .light palette tag.')
        for field, kind in _metadata_fields(row):
            field.set(metadata.name(field.value) if kind == 'name' else metadata.folder(field.value))
        slot = row.field('name').value
        if slot >= 0:
            if slot in owned or any(field.value != -1 for field in name_metadata(metadata.names[slot], 'reach')):
                raise ValueError(f'Split light volume {index + 1} uses a name owned by another placement.')
            owned.add(slot)
    for label, table in (('object names', metadata.names), ('editor folders', metadata.folders)):
        if len(table) > block_definition('reach', label)['max_count']:
            raise ValueError(f'Merging would exceed the Reach limit for {label}.')

    retired = {}
    for slot in old_names - owned:
        if not 0 <= slot < len(metadata.names):
            raise ValueError('A main scenario light has an invalid name slot.')
        row = metadata.names[slot]
        if (label := row.field('name').value) and all(field.value == -1 for field in name_metadata(row, 'reach')):
            retired[slot] = label
    light_names.guard_disk(document, retired)
    if retired:
        from .scenario_script_point_sources import stage_renames
        stage_renames(document, {label.casefold(): None for label in retired.values()},
                     reference_type='object_name', positions={})
        for row in rows:
            if any(field.value in retired for field, kind in _metadata_fields(row) if kind == 'name'):
                raise ValueError('A split light volume still refers to a retired scenario light name.')
        for slot in retired:
            metadata.names[slot].field('name').set('')
    return tuple((name, before[name], measure(main.field(name))) for name in changed)


def merge_acoustics(document, main, resource, metadata, bsps):
    slots = acoustics.preset_slots(acoustics.preset_names(resource), acoustics.preset_names(main))
    sections = document.block(resource, acoustics.SECTORS)
    for block in acoustics.BLOCKS:
        target = document.block(main, block)
        target.copy_from(document.block(resource, block))
        if len(target) > block_definition('reach', block)['max_count']:
            raise ValueError(f'The split {block} exceed the Reach row limit.')
        for row in target:
            folder = row.field('editor folder')
            folder.set(metadata.folder(folder.value))
            for name in ENVIRONMENT_SELECTORS[block]:
                field = row.field(name)
                if field.value not in slots:
                    raise ValueError(f'A split {block} row refers to an invalid acoustic preset.')
                field.set(slots[field.value])
            if block == acoustics.SECTORS:
                continue
            for side in range(2):
                loc = row.field(f'location {side}').as_struct()
                sector = loc.field('sector index').value
                cluster = loc.field('cluster reference').as_struct()
                bsp, index = cluster.field('bsp index'), cluster.field('cluster index').value
                if (not -1 <= sector < len(sections) or bsp.value not in bsps
                        or (bsp.value == -1) != (index == -1) or (sector >= 0 and bsp.value != -1)):
                    raise ValueError('A split acoustic transition has an invalid sector or BSP sample binding.')
                bsp.set(bsps[bsp.value])
    for block, shapes in acoustics.snapshot_rows(main).items():
        for shape in shapes:
            acoustics.validate_shape(block, shape)


def merge_device_groups(document, main, resource, metadata):
    target = document.block(main, 'device groups')
    local = document.block(resource, 'device groups')
    names = defaultdict(list)
    for index, row in enumerate(target):
        name = row.field('name').value
        if name:
            names[name.casefold()].append(index)

    slots = {-1: -1}
    seen = set()
    for index, row in enumerate(local):
        name = row.field('name').value
        if not name:
            continue  # Empty entries represent retired group slots.
        key = name.casefold()
        if key in seen or len(names[key]) > 1:
            raise ValueError(f'The device group {name!r} cannot be matched uniquely.')
        seen.add(key)
        initial = row.field('initial value').value
        if not isfinite(initial) or not 0 <= initial <= 1:
            raise ValueError(f'Device group {name!r} needs an initial value between 0 and 1.')
        # Main slots are append-only. HaloScript stores their numeric indices,
        # and other split categories can still refer to the same group table.
        match = names[key]
        slot = match[0] if match else target.add()
        if len(target) > block_definition('reach', 'device groups')['max_count']:
            raise ValueError('Merging would exceed the Reach device group limit.')
        original_name = target[slot].field('name').value
        _copy_struct(row, target[slot])
        if match:
            target[slot].field('name').set(original_name)
        target[slot].field('editor folder').set(metadata.folder(row.field('editor folder').value))
        slots[index] = slot
    return slots


def remap_device_group_fields(row, slots, category, index):
    device = row.field('device data').as_struct()
    for name in ('power group', 'position group'):
        field = device.field(name)
        if field.value not in slots:
            raise ValueError(f'The split {category} placement {index + 1} has an invalid {name}.')
        field.set(slots[field.value])


def object_indices(rows):
    indices = {}
    for index, row in enumerate(rows):
        key = object_identifier(row)
        if key is None or key in indices:
            raise ValueError('The object placements need unique, assigned scenario IDs before merging.')
        indices[key] = index
    return indices


def match_slots(previous, incoming):
    exact = {index: incoming[identity] for identity, index in previous.items() if identity in incoming}
    unmatched = defaultdict(list)
    for identity, index in incoming.items():
        if identity not in previous:
            unmatched[identity.key].append(index)
    old = defaultdict(list)
    for identity, index in previous.items():
        if index not in exact:
            old[identity.key].append(index)
    for identity, candidates in old.items():
        if len(candidates) == 1 and len(unmatched[identity]) == 1:
            exact[candidates[0]] = unmatched[identity][0]
    return dict(sorted(exact.items()))


def bsp_mapping(document, main, resource):
    result = {-1: -1}
    targets = defaultdict(list)
    for index, row in enumerate(document.block(main, 'structure bsps')):
        if ref := document.reference(row, 'structure bsp'):
            targets[ref.RelativePath.casefold()].append(index)
    for index, row in enumerate(document.block(resource, 'structure references')):
        ref = document.reference(row, 'structure bsp')
        matches = targets[ref.RelativePath.casefold()] if ref else ()
        if len(matches) != 1:
            raise ValueError('A split object BSP reference does not match a unique scenario BSP.')
        result[index] = matches[0]
    if len(set(result.values())) != len(result):
        raise ValueError('The split object resource has duplicate BSP references.')
    return result


def remap_bsp_fields(row, bsps):
    data = row.field('object data').as_struct()
    origin = data.field('object id').as_struct().field('origin bsp index')
    if origin.value not in bsps:
        raise ValueError('A split object ID refers to an unknown BSP.')
    origin.set(bsps[origin.value])
    for name in ('manual bsp flags', 'can attach to bsp flags'):
        field = data.field(name)
        mask = field.value & 0xffff
        if mask >> (len(bsps) - 1):
            raise ValueError(f'A split object has invalid {name}.')
        field.set(sum(1 << target for index, target in bsps.items() if index >= 0 and mask & (1 << index)))


class Metadata:
    def __init__(self, document, main, resource, *, source_names='names'):
        self.names = document.block(main, 'object names') if main.field('object names') is not None else ()
        self.source_names = document.block(resource, source_names) if resource.field(source_names) is not None else ()
        self.folders = document.block(main, 'editor folders')
        self.source_folders = document.block(resource, 'editor folders') if resource.field('editor folders') is not None else ()
        self.named = defaultdict(list)
        for i, row in enumerate(self.names):
            self.named[row.field('name').value.casefold()].append(i)
        self.paths = defaultdict(list)
        for i in range(len(self.folders)):
            self.paths[tuple(name.casefold() for name in _folder_path(self.folders, i))].append(i)
        self.name_slots = {-1: -1}
        self.folder_slots = {-1: -1}

    def bind(self, index, old):
        if index == -1 or old == -1:
            return
        if not 0 <= index < len(self.source_names) or not 0 <= old < len(self.names):
            raise ValueError('A split placement has an invalid name index.')
        label = self.source_names[index].field('name').value
        if not label:
            return
        previous = self.names[old].field('name').value
        if any(slot != old for slot in self.named[label.casefold()]):
            raise ValueError(f'The split placement name {label!r} already exists elsewhere in the scenario.')
        if self.name_slots.get(index, old) != old:
            raise ValueError('The split placements disagree about a shared name index.')
        if label != previous:
            self.named[previous.casefold()].remove(old)
            self.names[old].field('name').set(label)
            self.named[label.casefold()].append(old)
        self.name_slots[index] = old

    def name(self, index):
        if index in self.name_slots:
            return self.name_slots[index]
        if not 0 <= index < len(self.source_names):
            raise ValueError('A split placement has an invalid name index.')
        source = self.source_names[index]
        label = source.field('name').value
        if not label:
            return -1
        matches = self.named[label.casefold()]
        if len(matches) > 1:
            raise ValueError(f'The split object name {label!r} matches multiple scenario names.')
        if not matches:
            slot = self.names.add()
            _copy_struct(source, self.names[slot])
            for field in name_metadata(self.names[slot], 'reach'):
                field.set(-1)
            matches.append(slot)
        self.name_slots[index] = matches[0]
        return matches[0]

    def folder(self, index):
        if index in self.folder_slots:
            return self.folder_slots[index]
        path = tuple(name.casefold() for name in _folder_path(self.source_folders, index))
        matches = self.paths[path]
        if len(matches) > 1:
            raise ValueError(f'The split folder {" / ".join(path)} matches multiple scenario folders.')
        if not matches:
            source = self.source_folders[index]
            parent = self.folder(source.field('parent folder').value)
            slot = self.folders.add()
            _copy_struct(source, self.folders[slot])
            self.folders[slot].field('parent folder').set(parent)
            matches.append(slot)
        self.folder_slots[index] = matches[0]
        return matches[0]
