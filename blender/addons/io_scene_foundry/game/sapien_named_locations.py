"""Publish Reach location polygons on the engine thread."""
import struct

from ..tags import scenario_named_locations as tags
from . import sapien_sync_native as native
from .object_transform import key
from .sapien_ai_tree import Staging as AIStaging
from .sapien_authoring import Memory, root_layout
from .sapien_objective_tree import PendingEdit
from .sapien_staging import Arena


VOLUME_OFFSET = 0x2d4


class Staging(AIStaging):
    def __init__(self, owner):
        self.owner, self.strings = owner, {'': 0}

    def operations(self, operations, deadline):
        owner = self.owner
        guard = [(owner.header, owner.process.read(owner.header, 12))]
        return [value for start in range(0, len(operations), 64)
                for value in native.exchange(owner.session, owner.expected, guard, (), deadline,
                                             operations=operations[start:start + 64])]


class NamedLocations(Memory):
    def __init__(self, session, source, baseline, deadline):
        super().__init__(session)
        if key(source).removesuffix('.scenario') != key(self.expected[1][0]):
            raise ValueError('The named location volumes belong to a different scenario.')
        offset, self.stride = root_layout()[tags.BLOCK]
        if (offset, self.stride) != (VOLUME_OFFSET, 24):
            raise ValueError('Unverified Reach named location volume layout.')
        self.header = self.root + offset
        self.staging = Staging(self)
        self.rows, _ = self.read_rows()
        if self.payload(baseline, deadline) != self.values(self.rows):
            raise PendingEdit('The loaded named location volumes differ from the scenario tag. Reload Live View.')
        self.accepted = baseline

    def read_rows(self):
        pointer, count, guards = self.block_data(self.header, self.stride, tags.LIMIT)
        rows = []
        for index in range(count):
            address = pointer + index * self.stride
            raw = self.process.read(address, self.stride)
            at, length, child = self.block_data(address, tags.POINT.size, 32)
            data = self.process.read(at, length * tags.POINT.size) if length else b''
            guards.extend(child)
            guards.append((address + 12, raw[12:]))
            if data:
                guards.append((at, data))
            rows.append((address, raw, at, data))
        return tuple(rows), guards

    @staticmethod
    def values(rows):
        return tuple((raw[12:], data) for _, raw, _, data in rows)

    def payload(self, entries, deadline):
        self.staging.intern((row.name for row in entries), deadline)
        return tuple((tags.METADATA.pack(row.height, row.sink, self.staging.strings[row.name]),
                      b''.join(tags.POINT.pack(*point) for point in row.points)) for row in entries)

    def apply(self, edit, deadline):
        self.check()
        before, after = edit
        after = tags.validate_edit(before, after)
        desired = self.payload(after, deadline)
        current, guards = self.read_rows()
        if current != self.rows:
            raise PendingEdit('Sapien’s location volumes changed independently. Reload Live View before editing them.')
        if desired == self.values(current):
            self.accepted = after
            return ''

        if len(current) == len(desired) and all(len(row[3]) == len(data) for row, (_, data) in zip(current, desired)):
            writes = []
            for (at, raw, point_at, old_points), (metadata, points) in zip(current, desired):
                if raw[12:] != metadata:
                    writes.append((at + 12, raw[12:], metadata))
                for index in range(0, len(points), tags.POINT.size):
                    end = index + tags.POINT.size
                    if old_points[index:end] != points[index:end]:
                        writes.append((point_at + index, old_points[index:end], points[index:end]))
            native.exchange(self.session, self.expected, guards, writes, deadline)
        else:
            self.replace(desired, guards, deadline)
        self.rows, _ = self.read_rows()
        self.accepted = after
        return 'Named location volumes updated in Sapien.'

    def replace(self, desired, guards, deadline):
        previous = self.process.read(self.header, 12)
        arena = Arena(self)
        try:
            staged = arena.allocate(len(desired), self.stride, previous[8:], deadline, limit=tags.LIMIT)
            headers = [staged.address + i * self.stride for i in range(len(desired))]
            points = arena.allocate_many(((len(data) // tags.POINT.size, tags.POINT.size,
                                          self.process.read(at + 8, 4), 32)
                                         for at, (_, data) in zip(headers, desired)), deadline)
            for at, (metadata, data), child in zip(headers, desired, points):
                if data:
                    arena.write(child.address, data)
                arena.link(at, child)
                arena.write(at + 12, metadata)
            native.exchange(self.session, self.expected, [*guards, *arena.guards],
                            [(self.header, previous, staged.header)], deadline)
            arena.published(staged, previous)
        finally:
            arena.close(deadline)


def location_indices(owner, positions, deadline):
    """Query the same engine lookup that resolves a location at a world point."""
    positions = tuple(positions)
    if not 0 < len(positions) <= 32:
        raise ValueError('Select up to 32 positions to inspect at once.')
    owner.check()
    pointer = owner.process.sapien_sync_callback + native.SCRATCH + 0x800
    owner.process.write(pointer, b''.join(struct.pack('<3f', *point) for point in positions))
    at = owner.root + VOLUME_OFFSET
    values = native.exchange(owner.session, owner.expected, [(at, owner.process.read(at, 12))], (), deadline,
                             operations=[(53, pointer + 12 * i, 0, 0, 0) for i in range(len(positions))])
    return tuple(value if value < 0x80000000 else value - 0x100000000 for value in values)
