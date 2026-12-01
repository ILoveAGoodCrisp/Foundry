"""Publish the verified Reach scenario playtest requisition block."""
from dataclasses import dataclass
from pathlib import PureWindowsPath
import struct

from ..tags import scenario_requisition_palette as tags
from .object_transform import key
from .sapien_ai_tree import Staging
from .sapien_clusters import reference_name, tag_address
from .sapien_objective_tree import PendingEdit
from .sapien_palettes import load_tags


OFFSET = 0x250
NONE = 0xffffffff
METADATA_OFFSET = 48


@dataclass
class PaletteEdit:
    address: int
    previous: bytes
    current: tuple[bytes, ...]
    after: tuple[tags.Item, ...]
    guards: list
    replace: bool


class RequisitionPalette(Staging):
    def __init__(self, owner, palettes, schema):
        if schema[tags.BLOCK] != (OFFSET, tags.STRIDE):
            raise PendingEdit('Unverified Reach playtest requisition palette layout.')
        self.owner = owner
        self.palettes = palettes
        self.header = owner.root + OFFSET
        self.strings = {'': 0}
        doc = owner.document
        self.codes = {ext: doc.api.parse_group_tag(group) for ext, group in tags.groups(doc).items()}
        self.extensions = {code: ext for ext, code in self.codes.items()}

    def operations(self, operations, deadline):
        return self.owner.operations(operations, deadline)

    def prepare(self, expected, desired, deadline):
        owner = self.owner
        address, count, guards = owner.block_data(self.header, tags.STRIDE, tags.LIMIT)
        if count != len(expected):
            raise PendingEdit('The loaded requisition palette differs from Blender. Reload Live View.')
        self.intern((name for row in (*expected, *desired) for name in (row.name, row.variant)), deadline)
        raw_rows = []
        for index, entry in enumerate(expected):
            at = address + index * tags.STRIDE
            raw = owner.process.read(at, tags.STRIDE)
            guards.extend(((at, raw[:METADATA_OFFSET]), (at + METADATA_OFFSET, raw[METADATA_OFFSET:])))
            if raw[METADATA_OFFSET:] != entry.payload(self.strings):
                raise PendingEdit('The loaded requisition item settings differ from Blender. Reload Live View.')
            for field, path in enumerate(entry.paths):
                self.check_reference(raw[16 * field:16 * (field + 1)], path, guards)
            raw_rows.append(raw)
        if expected == desired:
            return None
        old_paths = {path for row in expected for path in row.paths}
        requested = tuple(dict.fromkeys(path for row in desired for path in row.paths if path and path not in old_paths))
        for path in requested:
            tags.validate_reference(owner.document, path)
        p = self.palettes
        load_tags(owner, p.dependencies, requested, deadline, p.loaded, p.resident)
        replace_rows = tuple(row.paths for row in expected) != tuple(row.paths for row in desired)
        return PaletteEdit(address, guards[0][1], tuple(raw_rows), desired, guards, replace_rows)

    def check_reference(self, raw, expected, guards, *, label='requisition item'):
        group, _, length, datum = struct.unpack('<4I', raw)
        if not expected:
            if not length and datum in (0, NONE):
                return
        else:
            extension = self.extensions.get(group)
            if extension is not None:
                owner = self.owner
                name = reference_name(owner, raw, guards, group=group, label=label) if length else (
                    key(owner.process.dropped_tag_name(datum)) if datum != NONE else '')
                if name and f'{name}.{extension}' == expected:
                    if datum != NONE:
                        _, more = tag_address(owner, datum, expected, tag_group=group, suffix='.' + extension,
                                              label=label)
                        guards.extend(more)
                        self.palettes.loaded[expected] = datum
                    return
        raise PendingEdit(f'A loaded {label} reference differs from Blender. Reload Live View.')

    def stage(self, edit, arena, guards, writes, published, deadline):
        owner = self.owner
        guards.extend(edit.guards)
        if not edit.replace:
            for i, (raw, entry) in enumerate(zip(edit.current, edit.after)):
                old = raw[METADATA_OFFSET:]
                payload = entry.payload(self.strings)
                if payload != old:
                    at = edit.address + i * tags.STRIDE + METADATA_OFFSET
                    writes.append((at, old, payload))
            return
        replacement = arena.allocate(len(edit.after), tags.STRIDE, edit.previous[8:], deadline, limit=tags.LIMIT)
        names = []
        for i, entry in enumerate(edit.after):
            at = replacement.address + i * tags.STRIDE
            arena.write(at + METADATA_OFFSET, entry.payload(self.strings))
            for field, path in enumerate(entry.paths):
                if not path:
                    continue
                tag = PureWindowsPath(path)
                code = self.codes[tag.suffix[1:]]
                datum = self.palettes.loaded.get(path, NONE)
                if datum != NONE:
                    _, more = tag_address(owner, datum, path, tag_group=code, suffix=tag.suffix, label='requisition item')
                    guards.extend(more)
                names.append((at + 16 * field, code, str(tag.with_suffix('')), datum))
        owner.objects.write_names(names, deadline, label='requisition item')
        writes.append((self.header, edit.previous, replacement.header))
        published.append((replacement, edit.previous))
