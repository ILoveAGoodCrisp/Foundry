"""Guarded publication of the Reach scenario Forge catalogue."""
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
import struct

from ..tags import scenario_forge as tags
from .sapien_ai_tree import Staging
from .sapien_clusters import tag_address
from .sapien_objective_tree import PendingEdit
from .sapien_palettes import load_tags


SETTINGS_OFFSET = 0x2c
OFFSET = 0x228
COMPATIBILITY_OFFSET = 0x234
STRIDES = (20, 28, 24)
CHILD = (8, 4)
NONE = 0xffffffff


@dataclass
class ForgeEdit:
    guards: list = field(default_factory=list)
    writes: list = field(default_factory=list)
    palettes: tuple | None = None
    compatibility: tuple | None = None
    allocations: int = 0


def children(row, depth):
    return (row.entries if depth == 0 else row.variants) if depth < 2 else ()


def shape(palettes):
    return tuple(tuple(tuple(v.path for v in entry.variants) for entry in row.entries) for row in palettes)


class ForgeCatalogue(Staging):
    def __init__(self, owner, schema):
        if (schema[tags.BLOCK] != (OFFSET, STRIDES[0]) or
                schema[tags.COMPATIBILITY] != (COMPATIBILITY_OFFSET, 12)):
            raise PendingEdit('Unverified Reach Forge catalogue layout.')
        self.owner = owner
        self.strings = {'': 0}

    def operations(self, operations, deadline):
        return self.owner.operations(operations, deadline)

    def parts(self, row, depth):
        if depth == 0:
            return ((0, struct.pack('<IB', self.strings[row.name], row.flags)), (6, struct.pack('<h', row.version)))
        if depth == 1:
            return ((0, struct.pack('<I', self.strings[row.name])),
                    (16, struct.pack('<iih', row.maximum, row.price, row.version)))
        return ((0, struct.pack('<I', self.strings[row.display])), (20, struct.pack('<I', self.strings[row.model])))

    def scan(self, header, rows, depth, guards, records):
        o = self.owner
        addresses, checks = o.block(header, STRIDES[depth], tags.LIMITS[depth])
        guards.extend(checks)
        if len(addresses) != len(rows):
            raise PendingEdit('The live Forge catalogue differs from Blender. Reload Live View.')
        for at, row in zip(addresses, rows):
            raw = o.process.read(at, STRIDES[depth])
            guards.append((at, raw))
            if any(raw[offset:offset + len(data)] != data for offset, data in self.parts(row, depth)):
                raise PendingEdit('The live Forge palette settings differ from Blender. Reload Live View.')
            records[depth].append((at, raw))
            if depth < 2:
                self.scan(at + CHILD[depth], children(row, depth), depth + 1, guards, records)
            else:
                o.requisitions.check_reference(raw[4:20], row.path, guards, label='Forge object')

    def prepare(self, before, after, deadline):
        if before == after:
            return None
        o = self.owner
        at = o.root + SETTINGS_OFFSET
        actual = o.process.read(at, tags.METADATA.size)
        if actual != tags.METADATA.pack(*before.origin, before.budget):
            raise PendingEdit('The live Forge origin or budget differs from Blender. Reload Live View.')
        new = tags.METADATA.pack(*after.origin, after.budget)
        edit = ForgeEdit(writes=[(at, actual, new)] if actual != new else [])
        if before.compatibility != after.compatibility or shape(before.palettes) != shape(after.palettes):
            self.verify_compatibility(before.compatibility, edit.guards)
        if before.compatibility != after.compatibility:
            edit.compatibility = after.compatibility
            edit.allocations = 2 if edit.compatibility else 1
        if before.palettes == after.palettes:
            return edit
        def levels(palettes):
            entries = tuple(e for p in palettes for e in p.entries)
            return palettes, entries, tuple(v for e in entries for v in e.variants)
        old, desired = levels(before.palettes), levels(after.palettes)
        names = [row.name for level in (*old[:2], *desired[:2]) for row in level]
        names.extend(name for variant in (*old[2], *desired[2]) for name in (variant.display, variant.model))
        self.intern(names, deadline)
        header = o.root + OFFSET
        records = ([], [], [])
        self.scan(header, before.palettes, 0, edit.guards, records)
        if shape(before.palettes) == shape(after.palettes):
            for depth, (records_at_depth, desired_at_depth) in enumerate(zip(records, desired)):
                for (at, raw), row in zip(records_at_depth, desired_at_depth):
                    for offset, data in self.parts(row, depth):
                        original = raw[offset:offset + len(data)]
                        if original != data:
                            edit.writes.append((at + offset, original, data))
            return edit
        requested = sorted(tags.paths(after) - tags.paths(before))
        for path in requested:
            tags.validate_reference(o.document, path)
        p = o.objects.palettes
        load_tags(o, p.dependencies, requested, deadline, p.loaded, p.resident)
        edit.palettes = after.palettes
        edit.allocations += 1 + len(desired[0]) + len(desired[1])
        return edit

    def verify_compatibility(self, expected, guards):
        o = self.owner
        parents, checks = o.block(o.root + COMPATIBILITY_OFFSET, 12, 1)
        guards.extend(checks)
        if len(parents) != len(expected):
            raise PendingEdit('The live Forge compatibility table changed. Reload Live View.')
        for at, existing in zip(parents, expected):
            rows, checks = o.block(at, tags.CRC_ROW.size, tags.CRC_LIMIT)
            guards.extend(checks)
            if len(rows) != len(existing):
                raise PendingEdit('The live Forge compatibility table changed. Reload Live View.')
            for address, raw in zip(rows, existing):
                if o.process.read(address, tags.CRC_ROW.size) != raw:
                    raise PendingEdit('A live Forge compatibility record changed. Reload Live View.')
                guards.append((address, raw))

    def stage(self, edit, arena, guards, writes, published, deadline):
        guards.extend(edit.guards)
        writes.extend(edit.writes)
        if edit.palettes is not None:
            self.replace(edit.palettes, arena, guards, writes, published, deadline)
        if edit.compatibility is None:
            return
        p = self.owner.process
        header = self.owner.root + COMPATIBILITY_OFFSET
        previous = p.read(header, 12)
        root = arena.allocate(len(edit.compatibility), 12, previous[8:], deadline, limit=1)
        if edit.compatibility:
            records = edit.compatibility[0]
            child = arena.allocate(len(records), tags.CRC_ROW.size, p.read(root.address + 8, 4),
                                   deadline, limit=tags.CRC_LIMIT)
            if records:
                arena.write(child.address, b''.join(records))
            arena.link(root.address, child)
        writes.append((header, previous, root.header))
        published.append((root, previous))

    def replace(self, palettes, arena, guards, writes, published, deadline):
        o = self.owner
        header = o.root + OFFSET
        old = o.process.read(header, 12)
        root = arena.allocate(len(palettes), STRIDES[0], old[8:], deadline, limit=tags.LIMITS[0])
        level = [(root.address + i * STRIDES[0], row) for i, row in enumerate(palettes)]
        names = []
        for depth, stride in enumerate(STRIDES):
            for at, row in level:
                for offset, data in self.parts(row, depth):
                    arena.write(at + offset, data)
                if depth == 2 and row.path:
                    raw = PureWindowsPath(row.path)
                    code = o.requisitions.codes[raw.suffix[1:]]
                    datum = o.objects.palettes.loaded.get(row.path, NONE)
                    if datum != NONE:
                        _, checks = tag_address(o, datum, row.path, tag_group=code, suffix=raw.suffix, label='Forge object')
                        guards.extend(checks)
                    names.append((at + 4, code, str(raw.with_suffix('')), datum))
            if depth == 2:
                break
            location = CHILD[depth]
            nested = [(at + location, children(row, depth)) for at, row in level]
            following_stride = STRIDES[depth + 1]
            allocated = arena.allocate_many(((len(rows), following_stride, o.process.read(at + 8, 4),
                                              tags.LIMITS[depth + 1]) for at, rows in nested), deadline)
            level = []
            for (at, rows), child in zip(nested, allocated):
                arena.link(at, child)
                level.extend((child.address + i * following_stride, row) for i, row in enumerate(rows))
        o.objects.write_names(names, deadline, label='Forge object')
        writes.append((header, old, root.header))
        published.append((root, old))
