"""Guarded updates to Reach Sapien's loaded scenario airprobe definitions."""
from dataclasses import replace
from pathlib import Path, PureWindowsPath
import struct

from . import sapien_sync_native as native
from .sapien_authoring import Memory, root_layout
from .sapien_clusters import reference_name, tag_address
from .sapien_objective_tree import PendingEdit
from .sapien_palettes import Dependencies, load_tags
from .sapien_script_point_sets import Staging
from .sapien_spawn_objects import write_reference_names
from .sapien_staging import Arena
from .object_transform import key
from ..tags import scenario_airprobes as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_markers import block_definition
from ..tags.scenario_objects import bsp_references


ROW = struct.Struct('<3fIH')
LIMIT = block_definition('reach', tags.BLOCK)['max_count']
REFERENCE_OFFSET = 20
STRIDE = 36
NONE = 0xffffffff


class Airprobes(Memory):
    def __init__(self, session, root, source):
        super().__init__(session)
        native.require_ready(self.process)
        self.path, self.tags_root = Path(root) / source, root
        with read_only_tags():
            self.document = ScenarioDocument(self.path, tags_root=root, game='reach', must_exist=True)
        self.current = tags.read(self.document)
        self.allowed = sum(1 << i for i, ref in enumerate(bsp_references(self.document)) if ref is not None)
        self.dependencies = Dependencies(self.document)
        self.loaded, self.resident = {}, set()
        self.baselines = {self.current}
        if root_layout()[tags.BLOCK] != (0x7c4, 36):
            raise PendingEdit('Unverified Reach airprobe layout.')
        self.header = self.root + 0x7c4
        self.staging = object.__new__(Staging)
        self.staging.owner, self.staging.strings = self, {'': 0}

    def operations(self, jobs, deadline):
        return self.staging.operations(jobs, deadline)

    def live_reference(self, raw, expected, guards):
        group, _, length, datum = struct.unpack('<4I', raw)
        if not expected and not length and datum in (0, NONE):
            return True
        if not expected or group != tags.LIGHTING_GROUP:
            return False
        name = (reference_name(self, raw, guards, group=group, label='airprobe lighting') if length
                else key(self.process.dropped_tag_name(datum)) if datum != NONE else '')
        return name == key(expected).removesuffix(tags.LIGHTING)

    def publish(self, header, desired, guards, deadline):
        paths = tuple(point.lighting for point in desired if point.lighting)
        load_tags(self, self.dependencies, paths, deadline, self.loaded, self.resident)
        for path in dict.fromkeys(paths):
            _, checks = tag_address(self, self.loaded[path], path, tag_group=tags.LIGHTING_GROUP,
                                    suffix=tags.LIGHTING, label='airprobe lighting')
            guards.extend(checks)
        arena = Arena(self, capacity=1)
        try:
            block = arena.allocate(len(desired), STRIDE, header[8:], deadline, limit=LIMIT)
            names = []
            for i, point in enumerate(desired):
                at = block.address + i * STRIDE
                arena.write(at, ROW.pack(*point.position, self.staging.strings[point.name], point.bsp_mask))
                if point.lighting:
                    name = str(PureWindowsPath(point.lighting).with_suffix(''))
                    names.append((at + REFERENCE_OFFSET, tags.LIGHTING_GROUP, name, self.loaded[point.lighting]))
            write_reference_names(self, names, deadline, label='airprobe lighting')
            native.exchange(self.session, self.expected, guards + arena.guards,
                            [(self.header, header, block.header)], deadline)
            arena.published(block, header)
        finally:
            arena.close(deadline)

    def apply(self, edit, deadline, *, live_placements=None):
        self.check()
        previous = self.current
        if edit.before not in self.baselines and edit.before != previous:
            raise PendingEdit('The airprobe baseline differs from the loaded scenario. Reload Live View.')
        if len(edit.after) > LIMIT or any(not -1 <= p.index < len(edit.before) for p in edit.after):
            raise PendingEdit('Invalid airprobe list size or original row.')
        for point in edit.after:
            old_mask = edit.before[point.index].bsp_mask if point.index >= 0 else 0
            if not 0 <= point.bsp_mask <= 0xffff or point.bsp_mask & ~(self.allowed | old_mask):
                raise PendingEdit('An airprobe uses an unassigned BSP slot.')
        desired = tuple(replace(p, index=i, position=tags.position(p.position),
                                lighting=tags.lighting_path(p.lighting).as_posix() if p.lighting else '')
                        for i, p in enumerate(edit.after))
        if desired == previous:
            self.baselines.add(edit.before)
            return ''
        names = {p.name for p in (*previous, *desired)}
        if any(not name.isascii() or len(name) > 127 or '\0' in name for name in names):
            raise PendingEdit('Save Scenario Tag and reload Live View to apply this airprobe name.')
        if {p.name for p in previous} - {p.name for p in desired}:
            with read_only_tags(), ScenarioDocument(self.path, tags_root=self.tags_root, game='reach', must_exist=True) as document:
                tags.check_named_users(document, tags.Edit(previous, desired), {}, live_placements=live_placements)
        self.staging.intern(names, deadline)
        pointers, guards = self.block(self.header, STRIDE, LIMIT)
        if len(pointers) != len(previous):
            raise PendingEdit('Sapien airprobe definitions differ from the loaded tag. Reload Live View.')
        structural = len(previous) != len(desired) or any(a.lighting != b.lighting for a, b in zip(previous, desired))
        writes = []
        for i, (address, old) in enumerate(zip(pointers, previous, strict=True)):
            new = desired[i] if i < len(desired) else None
            if not structural and old == new:
                continue
            raw = self.process.read(address, STRIDE)
            x, y, z, name, mask = ROW.unpack_from(raw)
            if ((x, y, z) != old.position or mask != old.bsp_mask
                    or name != self.staging.strings[old.name] and (old.name or name != NONE)
                    or not self.live_reference(raw[REFERENCE_OFFSET:], old.lighting, guards)):
                raise PendingEdit('Sapien airprobe definitions differ from the loaded tag. Reload Live View.')
            if structural:
                guards.append((address, raw))
            else:
                name_id = name if new.name == old.name else self.staging.strings[new.name]
                writes.append((address, raw[:ROW.size], ROW.pack(*new.position, name_id, new.bsp_mask)))
        if structural:
            self.publish(guards[0][1], desired, guards, deadline)
        else:
            native.exchange(self.session, self.expected, guards, writes, deadline)
        self.current = desired
        self.baselines.add(edit.before)
        return 'Airprobe definitions updated in Sapien.'
