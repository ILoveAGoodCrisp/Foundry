"""Apply authored Reach player slots to the scenario and the session's effective globals."""
from dataclasses import dataclass, replace
from pathlib import PureWindowsPath
import struct

from . import sapien_play
from .object_transform import key
from .sapien_authoring import root_layout
from .sapien_clusters import reference_name, tag_address
from .sapien_edit_status import PendingEdit
from .sapien_palettes import load_tags, tag_path
from .sapien_script_point_sets import Staging
from .sapien_spawn_objects import write_reference_names
from ..tags import scenario_player_representations as tags


SCENARIO, GLOBALS, STRIDE = 0x794, 0x474, 108
FLAG_OFFSET, OVERRIDE_FLAG = 2, 0x80
REFERENCE_OFFSETS = (4, 20, 36, 52, 72, 88)
VARIANT, PLAYER_INFO = 68, 104
NONE = 0xffffffff


@dataclass(frozen=True)
class Table:
    header: int
    addresses: tuple
    rows: tuple
    values: tuple
    guards: list


class PlayerRepresentations:
    def __init__(self, owner, palettes):
        self.owner = owner
        self.palettes = palettes
        self.document = owner.document
        self.loaded = {}
        self.live_effective = self.default_effective = None
        self.staging = object.__new__(Staging)
        self.staging.owner, self.staging.strings = owner, {'': 0}

    def table(self, header, expected, *, allow_unloaded=False):
        owner = self.owner
        addresses, guards = owner.block(header, STRIDE, len(tags.ROLES))
        if len(addresses) != len(expected):
            raise PendingEdit('The live player representation count differs from the tag. Reload Live View.')
        rows, values = [], []
        for index, (address, row) in enumerate(zip(addresses, expected, strict=True)):
            raw = owner.process.read(address, STRIDE)
            variant, = struct.unpack_from('<I', raw, VARIANT)
            info, = struct.unpack_from('<i', raw, PLAYER_INFO)
            if (bool(raw[0] & 1) != row.health_packs or info != row.player_info
                    or variant != self.staging.strings[row.variant] and (row.variant or variant != NONE)):
                raise PendingEdit('The live player representation values differ from the tag. Reload Live View.')
            references = []
            for offset, path, (_, label, groups) in zip(REFERENCE_OFFSETS, row.references, tags.REFERENCES, strict=True):
                group, _, length, datum = struct.unpack_from('<4I', raw, offset)
                if not length and datum in (NONE, 0) and (not path or allow_unloaded and index > 0):
                    references.append('')
                    continue
                suffix = PureWindowsPath(path).suffix
                code = owner.document.api.parse_group_tag(groups[suffix]) if suffix in groups else 0
                name = (reference_name(owner, raw[offset:offset + 16], guards, group=code, label=label)
                        if length else key(owner.process.dropped_tag_name(datum)) if datum != NONE else '')
                if not path or group != code or name != key(path).removesuffix(suffix):
                    raise PendingEdit(f'{tags.ROLES[index]} {label} differs in Sapien. '
                                      f'Expected {path or "no tag"}, found {name or "no tag"}. Reload Live View.')
                references.append(path)
            guards.append((address, raw))
            rows.append(raw)
            values.append(replace(row, references=tuple(references)))
        return Table(header, tuple(addresses), tuple(rows), tuple(values), guards)

    def prepare(self, old, desired, deadline):
        if desired is None or desired == old:
            return None
        owner = self.owner
        if root_layout().get(tags.BLOCK) != (SCENARIO, STRIDE):
            raise PendingEdit('Unverified Reach player representation layout.')
        defaults, info = tags.defaults(self.document.tags_root)
        tags.check_tags(self.document, old, desired, info)
        inherited = self.default_effective if self.default_effective is not None else defaults
        current = self.live_effective if self.live_effective is not None else old.rows if old.enabled else inherited
        declared = old.rows if old.enabled else defaults
        next_declared = desired.rows if desired.enabled else defaults
        all_rows = (*old.rows, *desired.rows, *current, *inherited)
        self.staging.intern({row.variant for row in all_rows}, deadline)
        flag_addr = owner.root + FLAG_OFFSET
        raw = owner.process.read(flag_addr, 2)
        flags, = struct.unpack('<H', raw)
        if bool(flags & OVERRIDE_FLAG) != old.enabled:
            raise PendingEdit('Sapien has a different Override Globals setting. Reload Live View.')
        outgoing = flags | OVERRIDE_FLAG if desired.enabled else flags & ~OVERRIDE_FLAG
        writes = [(flag_addr, raw, struct.pack('<H', outgoing))] if flags != outgoing else []
        checks = [(flag_addr, raw)]
        targets = []
        new_live = self.live_effective
        if desired.rows != old.rows:
            targets.append((self.table(owner.root + SCENARIO, old.rows), desired.rows, False, False))
        if declared != next_declared or old.enabled != desired.enabled:
            global_path = tag_path(tags.GLOBALS)
            load_tags(owner, self.palettes.dependencies, (global_path,), deadline, self.loaded, self.palettes.resident)
            address, guards = tag_address(owner, self.loaded[global_path], global_path, tag_group=0x6d617467,
                                          suffix='.globals', label='player globals')
            checks.extend(guards)
            table = self.table(address + GLOBALS, current, allow_unloaded=self.live_effective is None)
            if self.live_effective is None and not old.enabled:
                inherited = table.values
            effective = (self.effective_rows(desired.rows, declared, table.values, defaults, inherited)
                         if desired.enabled else inherited)
            same_count = len(table.values) == len(effective)
            if not same_count and sapien_play.command(owner.session, 0, owner.expected, deadline) != NONE:
                raise PendingEdit('Remove the preview player before resizing the active player representation list.')
            if effective != table.values:
                targets.append((table, effective, same_count, True))
            else:
                checks.extend(table.guards)
            new_live = effective
        paths = tuple(dict.fromkeys(tag_path(path) for _, rows, _, effective in targets if effective
                                    for row in rows for path in row.references if path))
        load_tags(owner, self.palettes.dependencies, paths, deadline, self.loaded, self.palettes.resident)
        for path in paths:
            suffix = PureWindowsPath(path).suffix
            group = next(groups[suffix] for _, _, groups in tags.REFERENCES if suffix in groups)
            _, guards = tag_address(owner, self.loaded[path], path, tag_group=owner.document.api.parse_group_tag(group),
                                    suffix=suffix, label='player representation')
            checks.extend(guards)
        return checks, writes, targets, new_live, inherited

    @staticmethod
    def effective_rows(desired, previous, loaded, defaults, inherited):
        result = []
        for index, row in enumerate(desired):
            paths = list(row.references)
            for slot, path in enumerate(paths):
                if index < len(defaults) and index < len(inherited) and path == defaults[index].references[slot]:
                    paths[slot] = inherited[index].references[slot]
                elif index < len(previous) and index < len(loaded) and path == previous[index].references[slot]:
                    paths[slot] = loaded[index].references[slot]
            result.append(replace(row, references=tuple(paths)))
        return tuple(result)

    def stage(self, prepared, arena, guards, writes, published, swaps, deadline):
        checks, updates, targets, _, _ = prepared
        guards.extend(checks)
        writes.extend(updates)
        owner = self.owner
        for table, rows, same_count, effective in targets:
            guards.extend(table.guards)
            original = table.guards[0][1]
            replacement = arena.allocate(len(rows), STRIDE, original[8:], deadline, limit=len(tags.ROLES))
            names = []
            for index, row in enumerate(rows):
                at = replacement.address + index * STRIDE
                flags = (table.rows[index][0] & ~1 if index < len(table.rows) else 0) | row.health_packs
                padding = table.rows[index][1:4] if index < len(table.rows) else bytes(3)
                arena.write(at, bytes((flags,)) + padding)
                arena.write(at + VARIANT, struct.pack('<I', self.staging.strings[row.variant]))
                arena.write(at + PLAYER_INFO, struct.pack('<i', row.player_info))
                for offset, path, (_, _, groups) in zip(REFERENCE_OFFSETS, row.references, tags.REFERENCES, strict=True):
                    if path:
                        file = PureWindowsPath(path)
                        group = owner.document.api.parse_group_tag(groups[file.suffix])
                        datum = self.loaded[tag_path(path)] if effective else self.loaded.get(tag_path(path), NONE)
                        names.append((at + offset, group, str(file.with_suffix('')), datum))
            write_reference_names(owner, names, deadline, label='player representation')
            if same_count:
                # The current player can retain the address of its effective slot.
                # Keep those row addresses and retire their displaced references after publication.
                for index, (address, previous) in enumerate(zip(table.addresses, table.rows, strict=True)):
                    at = replacement.address + index * STRIDE
                    fresh = owner.process.read(at, STRIDE)
                    for start in range(0, STRIDE, 64):
                        old, new = previous[start:start + 64], fresh[start:start + 64]
                        if old != new:
                            writes.append((address + start, old, new))
                    swaps.append((at, previous))
            else:
                writes.append((table.header, original, replacement.header))
                published.append((replacement, original))

    def accept(self, prepared):
        _, _, _, self.live_effective, self.default_effective = prepared
