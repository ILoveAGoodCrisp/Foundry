"""Stage the tag-keyed Reach spawn override tables as one guarded edit."""
from dataclasses import dataclass
from pathlib import PureWindowsPath
import struct

from ..tags import scenario_spawn_settings as tags
from . import sapien_sync_native as native
from .object_transform import key
from .sapien_clusters import reference_name, tag_address
from .sapien_objective_tree import PendingEdit
from .sapien_palettes import load_tags


OFFSETS = (0x32c, 0x338, 0x344, 0x350)
NONE = 0xffffffff


def write_reference_names(owner, names, deadline, *, label):
    base = owner.process.sapien_sync_callback + native.SCRATCH + 0x800
    for start in range(0, len(names), 6):
        jobs = []
        for index, (row, code, name, datum) in enumerate(names[start:start + 6]):
            data = name.encode('ascii') + b'\0'
            if len(data) > 256:
                raise PendingEdit(f'A saved {label} tag name is too long for Live View.')
            address = base + index * 0x100
            owner.process.write(address, data)
            jobs.append((9, row, code, address, datum))
        owner.operations(jobs, deadline)


@dataclass
class Table:
    header: int
    address: int
    rows: tuple[tags.ObjectInfluence, ...]
    raw: tuple[bytes, ...]
    guards: list


@dataclass
class TableEdit:
    kind: tags.ObjectKind
    code: int
    table: Table
    rows: tuple[tags.ObjectInfluence, ...]
    replace: bool


class ObjectInfluences:
    def __init__(self, owner, palettes, schema):
        self.owner = owner
        self.palettes = palettes
        self.document = palettes.owner.document
        self.group_codes = tuple(self.document.api.parse_group_tag(kind.group) for kind in tags.OBJECTS)
        if tuple(schema[kind.block] for kind in tags.OBJECTS) != tuple(zip(OFFSETS, (k.stride for k in tags.OBJECTS))):
            raise PendingEdit('Unverified Reach object influence table layout.')

    def read(self):
        owner = self.owner
        for kind, offset, code in zip(tags.OBJECTS, OFFSETS, self.group_codes):
            header = owner.root + offset
            address, count, guards = owner.block_data(header, kind.stride, kind.limit)
            rows, raw_rows = [], []
            for index in range(count):
                at = address + index * kind.stride
                raw = owner.process.read(at, kind.stride)
                guards.append((at, raw))
                raw_rows.append(raw)
                group, _, length, datum = struct.unpack_from('<4I', raw)
                path = ''
                if length:
                    name = reference_name(owner, raw[:16], guards, group=code, label=f'{kind.extension} influence')
                    path = name + '.' + kind.extension
                elif datum != NONE and group == code:
                    path = key(owner.process.dropped_tag_name(datum)) + '.' + kind.extension
                if datum != NONE:
                    if not path:
                        raise PendingEdit(f'Unexpected {kind.extension} influence reference.')
                    _, more = tag_address(owner, datum, path, tag_group=code,
                                          suffix='.' + kind.extension, label=f'{kind.extension} influence')
                    guards.extend(more)
                    self.palettes.loaded[path] = datum
                rows.append(tags.ObjectInfluence(path, struct.unpack_from(f'<{len(kind.fields)}f', raw, 16)))
            yield Table(header, address, tuple(rows), tuple(raw_rows), guards)

    def prepare(self, tables, desired, deadline):
        changed, requested = [], []
        for kind, code, table, rows in zip(tags.OBJECTS, self.group_codes, tables, desired):
            if table.rows == rows:
                continue
            previous = tuple(row.path for row in table.rows)
            paths = tuple(row.path for row in rows)
            changed.append(TableEdit(kind, code, table, rows, previous != paths))
            requested.extend(path for path in paths if path and path not in previous)
        p = self.palettes
        load_tags(self.owner, p.dependencies, requested, deadline, p.loaded, p.resident)
        return changed

    def stage(self, changes, arena, guards, writes, published, deadline):
        names = []
        for change in changes:
            kind, code, table, rows = change.kind, change.code, change.table, change.rows
            guards.extend(table.guards)
            if not change.replace:
                for index, (old, row) in enumerate(zip(table.raw, rows)):
                    values = struct.pack(f'<{len(kind.fields)}f', *row.values)
                    if old[16:] != values:
                        writes.append((table.address + index * kind.stride + 16, old[16:], values))
                continue
            previous = table.guards[0][1]
            replacement = arena.allocate(len(rows), kind.stride, previous[8:], deadline, limit=kind.limit)
            for index, row in enumerate(rows):
                at = replacement.address + index * kind.stride
                arena.write(at + 16, struct.pack(f'<{len(kind.fields)}f', *row.values))
                if row.path:
                    datum = self.palettes.loaded.get(row.path, NONE)
                    if datum != NONE:
                        _, more = tag_address(self.owner, datum, row.path, tag_group=code,
                                              suffix='.' + kind.extension, label=f'{kind.extension} influence')
                        guards.extend(more)
                    names.append((at, code, str(PureWindowsPath(row.path).with_suffix('')), datum))
            writes.append((table.header, previous, replacement.header))
            published.append((replacement, previous))
        self.write_names(names, deadline)

    def write_names(self, names, deadline, *, label='spawn influence'):
        write_reference_names(self.owner, names, deadline, label=label)
