"""Guarded publication of Reach's skies, cloud settings and BSP defaults."""
from pathlib import PureWindowsPath
import struct

from ..tags import scenario_skies as tags
from ..tags import scenario_lighting_resource_merge as resources
from . import sapien_sync_native as native
from .sapien_sky_native import HEADER, REPLACE, ROW
from .object_transform import key
from .sapien_authoring import Memory, root_layout
from .sapien_clusters import reference_name, tag_address
from .sapien_objective_tree import PendingEdit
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


class SkySettings(Memory):
    def __init__(self, session, source, baseline, palettes=None):
        super().__init__(session)
        if key(source).removesuffix('.scenario') != key(self.expected[1][0]):
            raise PendingEdit('The sky draft belongs to a different scenario.')
        schema = root_layout()
        if (schema[tags.SKIES], schema[tags.BSPS], schema[tags.PVS]) != (SKIES, BSPS, PVS):
            raise PendingEdit('Unverified Reach sky layout.')
        self.accepted = baseline
        self.palettes = palettes
        self.loaded = {}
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
        tags.check_removed(self.document, edit, include_visibility=False)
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

    def stage(self, previous, desired, arena, guards, deadline):
        if self.palettes is None:
            raise PendingEdit('Reopen Sapien Live View to load sky references.')
        addresses, checks = self.block(self.header, SKIES[1], tags.LIMIT)
        guards.extend(checks)
        if len(addresses) != len(previous.skies):
            raise PendingEdit('The live sky palette changed. Reload Live View.')
        if len(desired.skies) < len(previous.skies):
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
        return replacement, before, (REPLACE, self.header, request, len(refresh), 0)

    def apply(self, desired, deadline):
        self.check()
        previous = self.accepted
        if desired == previous:
            return '', ''
        guards, writes = [], []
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
        if replace_references:
            arena = Arena(self)
            try:
                replacement, before, operation = self.stage(previous, desired, arena, guards, deadline)
                native.exchange(self.session, self.expected, [*guards, *arena.guards], writes, deadline,
                                operations=[operation])
                arena.published(replacement, before)
            finally:
                arena.close(deadline)
        elif writes:
            native.exchange(self.session, self.expected, guards, writes, deadline)
        self.accepted = desired
        return 'Sky settings updated in Sapien.', ''
