"""Publish Reach cinematic lightprobe slots and their live script indices together."""
from pathlib import PureWindowsPath
import struct
import time

from . import sapien_sync_native as native
from .object_transform import key
from .sapien_authoring import root_layout
from .sapien_clusters import reference_name, tag_address
from .sapien_edit_status import PendingEdit
from .sapien_palettes import load_tags, tag_path
from .sapien_script_point_sets import Staging
from .sapien_spawn_objects import write_reference_names
from ..tags import scenario_cinematic_lighting as tags, scenario_mission
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument


OFFSET, STRIDE = 0x788, 20
NONE = 0xffffffff


class CinematicLighting:
    def __init__(self, owner, palettes):
        self.owner, self.palettes = owner, palettes
        self.document = owner.document
        self.header = owner.root + OFFSET
        self.loaded = {}
        self.staging = object.__new__(Staging)
        self.staging.owner, self.staging.strings = owner, {'': 0}

    def script_indices(self, slots):
        if all(i == target for i, target in slots.items()):
            return [], []
        owner = self.owner
        process = owner.process
        addr = process.base + 0x4770ce0
        pointer = process.read(addr, 8)
        pool, = struct.unpack('<Q', pointer)
        header = process.read(pool, 0x58)
        count, = struct.unpack_from('<I', header, 0x44)
        data, = struct.unpack_from('<Q', header, 0x50)
        if struct.unpack_from('<Q', header, 0x20)[0] != 24 or not header[0x31] or count > 65536 or data < 0x10000:
            raise PendingEdit('Unexpected Sapien script table layout.')
        guards = [(addr, pointer), (pool + 0x44, header[0x44:0x48]), (pool + 0x50, header[0x50:0x58])]
        offset, stride = root_layout()['globals']
        globals_, checks = owner.block(owner.root + offset, stride, 65536)
        guards.extend(checks)
        for where in globals_:
            field = process.read(where + 32, 2)
            if int.from_bytes(field, 'little') == tags.TYPE_ID:
                raise PendingEdit('Live cinematic lightprobe globals can retain indices. Update their scripts first.')
            guards.append((where + 32, field))
        writes = []
        raw = process.read(data, count * 24) if count else b''
        for i, node in enumerate(struct.iter_unpack('<4H4I', raw)):
            salt, _, kind, flags, _, _, value, _ = node
            if not salt or kind != tags.TYPE_ID or not flags & 1:
                continue
            if flags & (4 | 16):
                raise PendingEdit('Live cinematic lightprobe variables can retain indices. Update their scripts first.')
            target = scenario_mission.remap(value, slots, f'cinematic lightprobe {value & 0xffff}')
            address = data + i * 24
            guards.append((address, raw[i * 24:(i + 1) * 24]))
            if target != value:
                writes.append((address + 16, struct.pack('<I', value), struct.pack('<I', target)))
        return guards, writes

    def prepare(self, before, desired, client, deadline):
        if desired is None or desired == before:
            return None
        owner = self.owner
        if root_layout().get(tags.BLOCK) != (OFFSET, STRIDE):
            raise PendingEdit('Unverified Reach cinematic lighting layout.')
        if client is None or client.request('(cinematic_in_progress)', max(.001, deadline - time.monotonic())).raw_value:
            raise PendingEdit('Stop the cinematic before editing the lighting palette.')
        with read_only_tags(), ScenarioDocument(self.document.system_path, tags_root=self.document.tags_root,
                                                game='reach', must_exist=True) as document:
            tags.check_tags(document, before, desired)
            tags.check_sources(document, before, desired)
        all_paths = tuple(dict.fromkeys(tag_path(row.path) for row in desired if row.path))
        load_tags(owner, self.palettes.dependencies, all_paths, deadline, self.loaded, self.palettes.resident)
        self.staging.intern({row.name for row in (*before, *desired)}, deadline)
        addresses, guards = owner.block(self.header, STRIDE, tags.LIMIT)
        if len(addresses) != len(before):
            raise PendingEdit('Sapien has a different cinematic lighting palette. Reload Live View.')
        for address, old in zip(addresses, before, strict=True):
            raw = owner.process.read(address, STRIDE)
            name_id, = struct.unpack_from('<I', raw)
            group, _, length, datum = struct.unpack_from('<4I', raw, 4)
            live_path = ''
            if length:
                live_path = reference_name(owner, raw[4:], guards, group=tags.LIGHTING_GROUP,
                                           label='cinematic lighting')
            elif group == tags.LIGHTING_GROUP and datum != NONE:
                live_path = key(owner.process.dropped_tag_name(datum)).removesuffix(tags.LIGHTING)
            if ((name_id != self.staging.strings[old.name] and (name_id != NONE or old.name))
                    or live_path != key(old.path).removesuffix(tags.LIGHTING)):
                raise PendingEdit('Sapien has a different cinematic lighting palette. Reload Live View.')
            guards.append((address, raw))
        script_guards, writes = self.script_indices(tags.slot_mapping(before, desired))
        guards.extend(script_guards)
        for path in all_paths:
            _, checks = tag_address(owner, self.loaded[path], path, tag_group=tags.LIGHTING_GROUP,
                                    suffix=tags.LIGHTING, label='cinematic lighting')
            guards.extend(checks)
        return guards, writes

    def stage(self, prepared, desired, arena, guards, writes, published, deadline):
        checks, patches = prepared
        old = checks[0][1]
        replacement = arena.allocate(len(desired), STRIDE, old[8:], deadline, limit=tags.LIMIT)
        refs = []
        for index, row in enumerate(desired):
            address = replacement.address + index * STRIDE
            arena.write(address, struct.pack('<I', self.staging.strings[row.name]))
            if row.path:
                stem = str(PureWindowsPath(row.path).with_suffix(''))
                refs.append((address + 4, tags.LIGHTING_GROUP, stem, self.loaded[tag_path(row.path)]))
        write_reference_names(self.owner, refs, deadline, label='cinematic lighting')
        guards.extend(checks)
        writes.extend(patches)
        writes.append((self.header, old, replacement.header))
        published.append((replacement, old))
