"""Guarded publication of Reach's skies, cloud settings and BSP defaults."""
from itertools import zip_longest
from pathlib import PureWindowsPath
import json
import struct

from ..tags import scenario_skies as tags
from ..tags import scenario_sky_names as sky_names
from ..tags import scenario_lighting_resource_merge as resources
from . import sapien_sync_native as native
from .sapien_sky_native import HEADER, KEY_ROW, REKEY, REPLACE, ROW
from .object_transform import key
from .sapien_authoring import Memory, root_layout
from .sapien_clusters import reference_name, tag_address
from .sapien_edit_status import ReloadRequired
from .sapien_objective_tree import Layout, PendingEdit
from .sapien_palettes import load_tags
from .sapien_spawn_objects import write_reference_names
from .sapien_staging import Arena


SKIES = (0x88, 48)
BSPS = (0x50, 172)
PVS = (0x94, 44)
BSP_PVS_OFFSET, BSP_PVS_STRIDE = 20, 72
SKY_VISIBILITY = ((24, 1), (36, 1), (48, 4))
CLOUD_OFFSET = 16
DEFAULT_OFFSET = 0x52
SCENERY = 0x7363656e
BITMAP = 0x6269746d
NONE = 0xffffffff
REFERENCES = ((0, 'scenery', SCENERY), (28, 'texture', BITMAP))


def compiled_layout(document):
    layout = Layout()
    schema = document.definitions / document.definitions_profile / 'scenario_structure_bsp.json'
    layout.schema = json.loads(schema.read_text(encoding='utf-8'))
    root = layout.schema['blocks'][layout.schema['block']]['struct']
    blocks = {name: (offset, layout.child(spec))
              for name, offset, _, spec in layout.fields(root)
              if name in {'clusters', 'sky owner cluster'}}
    result = []
    for block, field, size in (('clusters', 'scenario sky index', 1), ('sky owner cluster', 'cluster owner', 2)):
        offset, definition = blocks[block]
        member, = (member for name, member, width, _ in layout.fields(definition) if name == field and width == size)
        result.append((offset, layout.schema['structs'][definition]['size'], member))
    return tuple(result)


def changed_bytes(writes, address, previous, desired):
    for start in range(0, len(previous), 64):
        old, new = previous[start:start + 64], desired[start:start + 64]
        if old != new:
            writes.append((address + start, old, new))


class SkySettings(Memory):
    def __init__(self, session, source, baseline, palettes=None, *, slots=None):
        super().__init__(session)
        if key(source).removesuffix('.scenario') != key(self.expected[1][0]):
            raise PendingEdit('The sky draft belongs to a different scenario.')
        schema = root_layout()
        if (schema[tags.SKIES], schema[tags.BSPS], schema[tags.PVS]) != (SKIES, BSPS, PVS):
            raise PendingEdit('Unverified Reach sky layout.')
        self.accepted = baseline
        self.slots = tuple(range(len(baseline.skies))) if slots is None else slots
        self.initial_slots = self.slots
        self.adopted_clusters = {}
        self.palettes = palettes
        self.loaded = {}
        self.cluster_selectors = {}
        self.name_slots = {}
        self.staging = self
        self.document = palettes.owner.document if palettes is not None else None
        if self.document is not None:
            resources.check_live(self.document, resources.SKY_GROUP)
        self.header = self.root + SKIES[0]

    def operations(self, jobs, deadline):
        guard = [(self.header, self.process.read(self.header, 12))]
        return [value for start in range(0, len(jobs), 64)
                for value in native.exchange(self.session, self.expected, guard, (), deadline,
                                             operations=jobs[start:start + 64])]

    def check_reference(self, raw, expected, code, guards):
        group, _, length, datum = struct.unpack('<4I', raw)
        if expected:
            suffix = PureWindowsPath(expected).suffix
            name = (reference_name(self, raw, guards, group=code, label='sky') if length
                    else key(self.process.dropped_tag_name(datum)) if group == code and datum != NONE else '')
            if name.removesuffix(suffix) + suffix == expected and group == code:
                return datum
        elif not length and datum in (0, NONE):
            return NONE
        raise PendingEdit('A loaded sky reference changed. Reload Live View.')

    def check_removed(self, edit, guards):
        tags.check_removed(self.document, edit, include_visibility=False, adopted=self.adopted_clusters)
        start, stop = len(edit.after.skies), len(edit.before.skies)
        pvs, checks = self.block(self.root + PVS[0], PVS[1], 49)
        guards.extend(checks)
        for region in pvs:
            bsps, checks = self.block(region + BSP_PVS_OFFSET, BSP_PVS_STRIDE, 16)
            guards.extend(checks)
            for at in bsps:
                attached, visible, multiple = (self.visibility_data(at + offset, width, guards)
                                                for offset, width in SKY_VISIBILITY)
                tags.check_visibility(start, stop, (*attached, *visible),
                                      (mask for mask, in struct.iter_unpack('<I', multiple)))

    def visibility_data(self, header, stride, guards):
        address, count, checks = self.block_data(header, stride, 65536)
        guards.extend(checks)
        if not count:
            return b''
        raw = self.process.read(address, stride * count)
        guards.append((address, raw))
        return raw

    def reindex_visibility(self, remap, guards, writes):
        pvs, checks = self.block(self.root + PVS[0], PVS[1], 49)
        guards.extend(checks)
        table = bytes(remap.get(i, i) for i in range(256))
        for region in pvs:
            bsps, checks = self.block(region + BSP_PVS_OFFSET, BSP_PVS_STRIDE, 16)
            guards.extend(checks)
            for bsp in bsps:
                counts = []
                for offset, stride in SKY_VISIBILITY[:-1]:
                    at, count, checks = self.block_data(bsp + offset, stride, 65536)
                    guards.extend(checks)
                    counts.append(count)
                    if count:
                        raw = self.process.read(at, count)
                        guards.append((at, raw))
                        changed_bytes(writes, at, raw, raw.translate(table))
                offset, width = SKY_VISIBILITY[-1]
                masks = self.visibility_data(bsp + offset, width, guards)
                tags.verify_cluster_visibility(*counts, tuple(word for word, in struct.iter_unpack('<I', masks)))

    def reindex_bsps(self, previous, desired, order, remap, guards, writes):
        from ..tags.scenario_structure_inspection import dependency_path
        if self.document is None:
            raise ReloadRequired('Reopen Sapien Live View to verify the compiled sky indices.')
        (clusters_at, cluster_size, selector_at), (owners_at, owner_size, owner_at) = compiled_layout(self.document)
        addresses, checks = self.block(self.root + BSPS[0], BSPS[1], 16)
        guards.extend(checks)
        if len(addresses) != len(previous.bsps):
            raise PendingEdit('The live BSP list changed. Reload Live View.')
        visited = set()
        for at, old, new in zip(addresses, previous.bsps, desired.bsps):
            raw = self.process.read(at, BSPS[1])
            guards.append((at, raw[:16]))
            label = PureWindowsPath(old.path).name
            if reference_name(self, raw[:16], guards) != key(old.path).removesuffix('.scenario_structure_bsp'):
                raise PendingEdit('The live BSP identity changed. Reload Live View.')
            before = raw[DEFAULT_OFFSET:DEFAULT_OFFSET + 2]
            if before != struct.pack('<h', old.default):
                raise PendingEdit('The live BSP default sky changed. Reload Live View.')
            if old.default != new.default:
                writes.append((at + DEFAULT_OFFSET, before, struct.pack('<h', new.default)))
            else:
                guards.append((at + DEFAULT_OFFSET, before))
            datum, = struct.unpack_from('<I', raw, 12)
            if datum == NONE:
                indices, owners = tags.saved_bindings(self.document, old.path, live_cache=self.cluster_selectors)
                if remap.keys() & indices or any(i < len(owners) and owners[i] != -1 for i in remap):
                    raise ReloadRequired(f'{label} needs a sky remap. Save Scenario Tag and reload Live View to update it.')
                continue
            root, checks = tag_address(self, datum, old.path)
            guards.extend(checks)
            if root in visited:
                continue
            visited.add(root)
            selectors, checks = self.block(root + clusters_at, cluster_size, 256)
            guards.extend(checks)
            owners, checks = self.block(root + owners_at, owner_size, tags.LIMIT)
            guards.extend(checks)
            start = len(writes)
            for address in selectors:
                at = address + selector_at
                raw = self.process.read(at, 1)
                if raw[0] in remap:
                    writes.append((at, raw, bytes((remap[raw[0]],))))
                else:
                    guards.append((at, raw))
            owner_data = [self.process.read(address + owner_at, 2) for address in owners]
            guards.extend((address + owner_at, data) for address, data in zip(owners, owner_data))
            if any(i < len(owners) and owner_data[i] != b'\xff\xff' for i in remap):
                if len(owners) < len(order):
                    raise PendingEdit(f'{label} has an incomplete live sky owner table.')
                for i, origin in enumerate(order):
                    if owner_data[i] != owner_data[origin]:
                        writes.append((owners[i] + owner_at, owner_data[i], owner_data[origin]))
            if len(writes) != start:
                path = self.document.tags_root / old.path
                if path != dependency_path(self.document.tags_root, old.path):
                    raise ReloadRequired(f'{label} is shared. Make a project-local BSP copy before moving its sky indices.')

    def reorder(self, order, deadline):
        previous = self.accepted
        desired = tags.reordered(previous, order)
        remap = {origin: i for i, origin in enumerate(order) if i != origin}
        if not remap:
            return
        addresses, guards = self.block(self.header, SKIES[1], tags.LIMIT)
        if len(addresses) != len(order):
            raise PendingEdit('The live sky palette changed. Reload Live View.')
        rows, jobs = [], []
        for i, (address, sky) in enumerate(zip(addresses, previous.skies)):
            raw = self.process.read(address, SKIES[1])
            if raw[CLOUD_OFFSET:28] != tags.PARAMETERS.pack(*sky.parameters):
                raise PendingEdit('The live cloud settings changed. Reload Live View.')
            scenery = self.check_reference(raw[:16], sky.scenery, SCENERY, guards)
            self.check_reference(raw[28:44], sky.texture, BITMAP, guards)
            selectors = struct.unpack_from('<h', raw, 44)[0]
            if selectors != (self.name_slots.get(i, sky.name) if sky.label else -1):
                raise PendingEdit('A live sky name binding changed. Reload Live View.')
            if i in remap:
                jobs.append(KEY_ROW.pack(i, remap[i], scenery, 0, 0))
            rows.append(raw)
        writes = [(addresses[i], rows[i], rows[order[i]]) for i in remap]
        self.reindex_visibility(remap, guards, writes)
        self.reindex_bsps(previous, desired, order, remap, guards, writes)
        request = self.process.sapien_sync_callback + native.SKY_REQUEST
        keys = b''.join(jobs)
        self.process.write(request, keys)
        guards.append((request, keys))
        native.exchange(self.session, self.expected, guards, writes, deadline,
                        operations=[(REKEY, request, len(jobs), 0, 0)])
        self.name_slots = {remap.get(i, i): slot for i, slot in self.name_slots.items()}
        self.adopted_clusters = {(bsp, remap.get(i, i)): default
                                 for (bsp, i), default in self.adopted_clusters.items()}
        self.accepted = desired

    def stage(self, previous, desired, arena, guards, deadline):
        if self.palettes is None:
            raise PendingEdit('Reopen Sapien Live View to load sky references.')
        addresses, checks = self.block(self.header, SKIES[1], tags.LIMIT)
        guards.extend(checks)
        if len(addresses) != len(previous.skies):
            raise PendingEdit('The live sky palette changed. Reload Live View.')
        adopted = {}
        if len(desired.skies) > len(previous.skies):
            adopted = tags.check_added(self.document, tags.Edit(previous, desired), live_cache=self.cluster_selectors)
        elif len(desired.skies) < len(previous.skies):
            self.check_removed(tags.Edit(previous, desired), guards)
        before = checks[0][1]
        contents, paths = [], {}
        for address, old in zip(addresses, previous.skies):
            raw = self.process.read(address, SKIES[1])
            guards.append((address, raw))
            if raw[CLOUD_OFFSET:28] != tags.PARAMETERS.pack(*old.parameters):
                raise PendingEdit('The live cloud settings changed. Reload Live View.')
            datums = []
            for offset, field, code in REFERENCES:
                datums.append(self.check_reference(raw[offset:offset + 16], getattr(old, field), code, guards))
            contents.append((raw, datums))
        for i, new in enumerate(desired.skies):
            old = previous.skies[i] if i < len(previous.skies) else tags.Sky('')
            for slot, (_, field, _) in enumerate(REFERENCES):
                path = getattr(new, field)
                if path and path != getattr(old, field):
                    paths[path] = slot
        for path, slot in paths.items():
            tags.checked_reference(self.document, path, slot)
        load_tags(self, self.palettes.dependencies, paths, deadline, self.loaded, self.palettes.resident)
        self.check()
        replacement = arena.allocate(len(desired.skies), SKIES[1], before[8:], deadline, limit=tags.LIMIT)
        names, refresh = [], []
        for i, new in enumerate(desired.skies):
            at = replacement.address + i * SKIES[1]
            added = i >= len(contents)
            if added:
                raw, datums = self.process.read(at, SKIES[1]), (NONE, NONE)
                old = tags.Sky('')
            else:
                raw, datums = contents[i]
                old = previous.skies[i]
            staged = bytearray(raw)
            staged[CLOUD_OFFSET:28] = tags.PARAMETERS.pack(*new.parameters)
            if added:
                struct.pack_into('<hH', staged, 44, new.name, new.active_bsps)
            for slot, (offset, field, code) in enumerate(REFERENCES):
                old_path, new_path = getattr(old, field), getattr(new, field)
                if old_path == new_path:
                    continue
                empty = self.process.read(at + offset, 16)
                staged[offset:offset + 16] = empty
                if new_path:
                    path = PureWindowsPath(new_path)
                    datum = self.loaded[new_path]
                    _, checks = tag_address(self, datum, new_path, tag_group=code, suffix=path.suffix, label='sky')
                    guards.extend(checks)
                    names.append((at + offset, code, str(path.with_suffix('')), datum))
                    if slot == 0 and not added:
                        refresh.append((i, datums[slot], datum, NONE))
            arena.write(at, bytes(staged))
        for i in range(len(desired.skies), len(contents)):
            refresh.append((i, contents[i][1][0], NONE, NONE))
        write_reference_names(self, names, deadline, label='sky')
        request = self.process.sapien_sync_callback + native.SKY_REQUEST
        arena.write(request, HEADER.pack(before, replacement.header) + b''.join(ROW.pack(*row) for row in refresh))
        return replacement, before, (REPLACE, self.header, request, len(refresh), 0), adopted

    def apply_draft(self, desired, slots, saved, deadline):
        self.check()
        common = min(len(self.slots), len(slots))
        positions = {slot: i for i, slot in enumerate(self.slots[:common])}
        if set(slots[:common]) != positions.keys():
            raise ReloadRequired('The saved sky identities changed. Reload Live View to rebind the palette.')
        order = tuple(positions[slot] for slot in slots[:common]) + tuple(range(common, len(self.slots)))
        if order != tuple(range(len(self.slots))):
            self.reorder(order, deadline)
            self.slots = tuple(self.slots[i] for i in order)
        disk_positions = {slot: i for i, slot in enumerate(saved)}
        saved_indices = tuple(disk_positions.get(slot, -1) for slot in slots)
        result = self.apply(desired, deadline, saved_indices=saved_indices)
        self.slots = slots
        return result

    def apply(self, desired, deadline, *, saved_indices=None):
        self.check()
        previous = self.accepted
        if self.document is not None and any(row.name >= 0 and row.label is None for row in (*previous.skies, *desired.skies)):
            saved = tags.read(self.document)
            previous, desired = tags.with_saved_labels(previous, saved), tags.with_saved_labels(desired, saved)
        if desired == previous:
            self.accepted = desired
            return '', ''
        guards, writes = [], []
        name_changes = self.name_changes(previous, desired)
        renames = sky_names.changes(previous, desired)
        if renames and not name_changes:
            self.rename_skies(renames, previous, guards, writes, deadline, saved_indices=saved_indices)
        replace_references = tags.references_changed(previous, desired)
        cloud_rows = [(i, old, new) for i, (old, new) in enumerate(zip(previous.skies, desired.skies))
                      if old.parameters != new.parameters]
        bsp_rows = [(i, old, new) for i, (old, new) in enumerate(zip(previous.bsps, desired.bsps))
                    if old.default != new.default]
        if cloud_rows and not replace_references:
            addresses, checks = self.block(self.root + SKIES[0], SKIES[1], tags.LIMIT)
            guards.extend(checks)
            if len(addresses) != len(previous.skies):
                raise PendingEdit('The live sky palette changed. Reload Live View.')
            for index, old, new in cloud_rows:
                at = addresses[index]
                raw = self.process.read(at, SKIES[1])
                guards.append((at, raw))
                if old.scenery and reference_name(self, raw[:16], guards, group=0x7363656e, label='sky') != key(
                        old.scenery).removesuffix('.scenery'):
                    raise PendingEdit('The live sky tag changed. Reload Live View.')
                before = tags.PARAMETERS.pack(*old.parameters)
                if raw[CLOUD_OFFSET:CLOUD_OFFSET + len(before)] != before:
                    raise PendingEdit('The live cloud settings changed. Reload Live View.')
                writes.append((at + CLOUD_OFFSET, before, tags.PARAMETERS.pack(*new.parameters)))
        if bsp_rows:
            addresses, checks = self.block(self.root + BSPS[0], BSPS[1], 16)
            guards.extend(checks)
            if len(addresses) != len(previous.bsps):
                raise PendingEdit('The live BSP list changed. Reload Live View.')
            for index, old, new in bsp_rows:
                at = addresses[index]
                ref = self.process.read(at, 16)
                guards.append((at, ref))
                if reference_name(self, ref, guards) != key(old.path).removesuffix('.scenario_structure_bsp'):
                    raise PendingEdit('The live BSP identity changed. Reload Live View.')
                before = struct.pack('<h', old.default)
                if self.process.read(at + DEFAULT_OFFSET, 2) != before:
                    raise PendingEdit('The live BSP default sky changed. Reload Live View.')
                writes.append((at + DEFAULT_OFFSET, before, struct.pack('<h', new.default)))
        if replace_references or name_changes:
            arena = Arena(self)
            try:
                published = []
                operations = []
                replacement = None
                if replace_references:
                    replacement, before, operation, adopted = self.stage(previous, desired, arena, guards, deadline)
                    published.append((replacement, before))
                    operations.append(operation)
                slots = self.name_slots
                if name_changes:
                    slots, table = self.stage_names(name_changes, previous, arena, guards, writes, deadline,
                                                    palette=replacement, saved_indices=saved_indices)
                    if table:
                        published.append(table)
                native.exchange(self.session, self.expected, [*guards, *arena.guards], writes, deadline,
                                operations=operations)
                for item, prior in published:
                    arena.published(item, prior)
            finally:
                arena.close(deadline)
            self.name_slots = slots
            if replace_references:
                self.adopted_clusters = {k: v for k, v in self.adopted_clusters.items() if k[1] < len(desired.skies)}
                self.adopted_clusters.update(adopted)
        elif writes:
            native.exchange(self.session, self.expected, guards, writes, deadline)
        self.accepted = desired
        return 'Sky settings updated in Sapien.', ''

    def name_changes(self, previous, desired):
        empty = tags.Sky('')
        pairs = zip_longest(previous.skies, desired.skies, fillvalue=empty)
        changes = [(i, old, new) for i, (old, new) in enumerate(pairs) if old.label != new.label]
        return changes if any(i in self.name_slots or old.name < 0 or not new.label for i, old, new in changes) else []

    def stage_names(self, changes, previous, arena, guards, writes, deadline, *, palette=None, saved_indices=None):
        from .sapien_ai_tree import intern_strings
        from .sapien_live_scripts import CompiledMemory
        from .sapien_mission import references
        from ..tags import scenario_light_names as names
        from ..tags.scenario_markers import scenario_schema

        if self.document is None:
            raise PendingEdit('Reopen Sapien Live View to verify the sky names.')
        offset, stride = root_layout()[names.TABLE]
        if stride != 8:
            raise PendingEdit('Unverified Reach object-name layout.')
        header = self.root + offset
        pointer, count, checks = self.block_data(header, stride, names.LIMIT)
        original = checks[0][1]
        guards.extend(checks)
        raw = self.process.read(pointer, count * stride) if count else b''
        if raw:
            guards.append((pointer, raw))
        strings = CompiledMemory(self.session)
        strings.load_strings()
        table = [(strings.text(identifier), kind, slot) for identifier, kind, slot in struct.iter_unpack('<Ihh', raw)]
        skies, checks = self.block(self.header, SKIES[1], tags.LIMIT)
        guards.extend(checks)
        if len(skies) != len(previous.skies):
            raise PendingEdit('The loaded sky palette changed. Reload Live View.')
        selectors = [self.process.read(at + 44, 2) for at in skies]
        guards.extend((at + 44, value) for at, value in zip(skies, selectors))
        active = [struct.unpack('<h', value)[0] for value in selectors]
        slots = self.name_slots.copy()
        placement_slots = set(self.palettes.owner.name_slots.values())
        labels = {}
        retired = {}
        saved = tags.read(self.document)
        desired_count = struct.unpack_from('<I', palette.header)[0] if palette else len(skies)
        for index, old, new in changes:
            native_slot = active[index] if index < len(active) else -1
            if native_slot != (slots.get(index, old.name) if old.label else -1):
                raise PendingEdit('The live sky name index changed. Reopen Sapien.')
            if native_slot >= 0 and (native_slot >= count or native_slot in placement_slots
                                     or active.count(native_slot) != 1 or table[native_slot] != (old.label, -1, -1)):
                raise PendingEdit('Another live placement uses this sky name. Give it a separate name first.')
            if new.label:
                sky_names.check_label(new.label)
                saved_slot = index if saved_indices is None else saved_indices[index]
                if 0 <= saved_slot < len(saved.skies) and saved.skies[saved_slot].name >= 0:
                    sky_names.check(self.document, saved, saved_slot, new.label)
                else:
                    sky_names.check_available(self.document, new.label)
                if any(slot != native_slot and text.casefold() == new.label.casefold()
                       for slot, (text, _, _) in enumerate(table)):
                    raise PendingEdit('The sky name is already used by a live scenario entry.')
                if native_slot < 0:
                    native_slot = slots.get(index, -1)
                    if (not 0 <= native_slot < len(table) or table[native_slot] != names.EMPTY
                            or native_slot in placement_slots or native_slot in active):
                        if len(table) >= names.LIMIT:
                            raise PendingEdit('All 2,048 scenario name slots are reserved.')
                        native_slot = len(table)
                        table.append(names.EMPTY)
                slots[index] = native_slot
                labels[native_slot] = new.label
                table[native_slot] = (new.label, -1, -1)
                wanted = native_slot
            else:
                retired[native_slot] = old.label
                labels[native_slot] = ''
                table[native_slot] = names.EMPTY
                wanted = -1
            if index < desired_count:
                at = (palette.address + index * SKIES[1] if palette else skies[index]) + 44
                prior = self.process.read(at, 2)
                packed = struct.pack('<h', wanted)
                if prior != packed:
                    writes.append((at, prior, packed))

        if retired:
            disk_slots = {row.name: row.label for row in saved.skies if row.label in retired.values()}
            names.guard_disk(self.document, disk_slots, skip_root={'skies'})
            types = {str(i): i for i in names.scripted_name_types(scenario_schema('reach'))}
            mapping = {category: {slot: None for slot in retired} for category in types}
            more, _ = references(self, (), (), mapping=mapping, types=types,
                                 labels={category: 'sky name' for category in types})
            guards.extend(more)

        identifiers = {text: identifier for identifier, text in strings.strings.items()}
        identifiers.setdefault('', 0)
        intern_strings(self.process, identifiers, tuple(label for label in labels.values() if label), self.operations, deadline)
        updated = bytearray(raw + bytes((len(table) - count) * stride))
        for slot, label in labels.items():
            struct.pack_into('<Ihh', updated, slot * stride, identifiers[label] if label else 0, -1, -1)
        if len(table) > count:
            item = arena.allocate(len(table), stride, original[8:], deadline, limit=names.LIMIT)
            arena.write(item.address, bytes(updated))
            writes.append((header, original, item.header))
            return slots, (item, original)
        for slot in labels:
            start = slot * stride
            writes.append((pointer + start, raw[start:start + stride], bytes(updated[start:start + stride])))
        return slots, None

    def rename_skies(self, renames, previous, guards, writes, deadline, *, saved_indices=None):
        from .sapien_ai_tree import intern_strings
        from .sapien_live_scripts import CompiledMemory
        from ..tags import scenario_light_names as names
        if self.document is None:
            raise PendingEdit('Reopen Sapien Live View to verify the sky names.')
        offset, stride = root_layout()[names.TABLE]
        if stride != 8:
            raise PendingEdit('Unverified Reach object-name layout.')
        address, count, checks = self.block_data(self.root + offset, stride, names.LIMIT)
        guards.extend(checks)
        raw = self.process.read(address, count * stride) if count else b''
        if raw:
            guards.append((address, raw))
        strings = CompiledMemory(self.session)
        strings.load_strings()
        table = [(strings.text(identifier), kind, slot) for identifier, kind, slot in struct.iter_unpack('<Ihh', raw)]
        skies, sky_checks = self.block(self.header, SKIES[1], tags.LIMIT)
        guards.extend(sky_checks)
        if len(skies) != len(previous.skies):
            raise PendingEdit('The loaded sky palette changed. Reload Live View.')
        label_offsets = []
        for sky in skies:
            at = sky + 44
            value = self.process.read(at, 2)
            guards.append((at, value))
            label_offsets.append(struct.unpack('<h', value)[0])
        saved = tags.read(self.document)
        targets = {new.label.casefold() for _, _, new in renames}
        if len(targets) != len(renames):
            raise PendingEdit('Each renamed sky needs a distinct scenario name.')
        for i, old, new in renames:
            saved_slot = i if saved_indices is None else saved_indices[i]
            if not 0 <= saved_slot < len(saved.skies) or saved.skies[saved_slot].name != old.name:
                raise PendingEdit('Reload Live View to bind the saved sky name.')
            sky_names.check(self.document, saved, saved_slot, new.label)
            if (label_offsets[i] != old.name or label_offsets.count(old.name) != 1
                    or not 0 <= old.name < count or old.name in self.palettes.owner.name_slots.values()
                    or table[old.name] != (old.label, -1, -1)
                    or any(j != old.name and text.casefold() in {old.label.casefold(), new.label.casefold()}
                           for j, (text, _, _) in enumerate(table))):
                raise PendingEdit('The sky name changed or belongs to another live placement. Recheck the sky in Live View.')
        identifiers = {text: identifier for identifier, text in strings.strings.items()}
        intern_strings(self.process, identifiers, [new.label for _, _, new in renames], self.operations, deadline)
        for _, old, new in renames:
            start = old.name * stride
            writes.append((address + start, raw[start:start + 4], struct.pack('<I', identifiers[new.label])))
