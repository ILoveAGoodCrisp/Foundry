"""Publish Reach boundary settings and the registry used by compiled designs."""
from dataclasses import dataclass
import struct

from . import sapien_sync_native as native
from .object_transform import key
from .sapien_authoring import root_layout
from .sapien_live_scripts import CompiledMemory
from .sapien_objective_tree import PendingEdit
from ..tags import scenario_boundaries as tags


LIMIT = 128
ROW = struct.Struct('<HHIh2x')


@dataclass
class RegistryEdit:
    guards: list
    writes: list
    replacement: object
    original: bytes
    enabled: dict


@dataclass(frozen=True)
class BoundaryState:
    enabled: bool | None
    flags: int | None
    thresholds: tuple | None


def preview_slots(rows):
    # Reach tests the first registration for a name, including the empty name.
    slots = {}
    for index, (row, _) in enumerate(rows):
        slots.setdefault(row.name, index)
    return slots


class Registry:
    def __init__(self, owner):
        self.owner = owner
        self.enabled = {}

    def operations(self, operations, deadline):
        owner = self.owner
        address = owner.ceiling_header
        guard = (address, owner.process.read(address, 12))
        return native.exchange(owner.session, owner.expected, (guard,), (), deadline, operations=operations)

    def plan(self, identities, retired, deadline, arena):
        owner = self.owner
        _, raw, guards = owner.ceiling_block()
        original = guards[0][1]
        rows = tuple(ROW.iter_unpack(raw))
        ceilings = tuple(tags.Ceiling(owner.text(name), kind, flags) for flags, _, name, kind in rows)
        keys = tuple(tags.keys(ceilings))
        # Reach marks registrations synthesized from structure designs in word one.
        indices = [index for index, ((name, kind, _), row) in enumerate(zip(keys, rows))
                   if not (row[1] & 1 and (name, kind) in retired)]
        present = {(rows[index][2], rows[index][3]) for index in indices}
        added = [identity for identity in identities.values() if identity not in present]
        if len(indices) == len(rows) and not added:
            return None
        if len(indices) + len(added) > LIMIT:
            raise PendingEdit('This zone set exceeds Reach’s 128 soft-ceiling registrations.')

        address, mask = owner.mask(guards, deadline)
        bits = int.from_bytes(mask, 'little')
        enabled = dict(self.enabled)
        enabled.update({identity: bool(bits & (1 << index)) for index, identity in enumerate(keys)})
        retained = set(indices)
        retired_names = {}
        group_bits = {}
        for index, identity in enumerate(keys):
            group_bits.setdefault(identity[0], enabled[identity])
            if index not in retained:
                retired_names.setdefault(identity[0], enabled[identity])
        new_bits = (1 << LIMIT) - 1
        payload = bytearray()
        for index in indices:
            identity = keys[index]
            if not group_bits.pop(identity[0], enabled[identity]):
                new_bits &= ~(1 << (len(payload) // ROW.size))
            payload.extend(raw[index * ROW.size:(index + 1) * ROW.size])
        for name_id, kind in added:
            name = owner.text(name_id)
            if not group_bits.pop(name, enabled.get((name, kind, 0), retired_names.get(name, True))):
                new_bits &= ~(1 << (len(payload) // ROW.size))
            payload.extend(ROW.pack(tags.design_flags(kind), 1, name_id, kind))

        replacement = arena.allocate(len(payload) // ROW.size, ROW.size, original[8:], deadline, limit=LIMIT)
        if payload:
            arena.write(replacement.address, bytes(payload))
        writes = [(owner.ceiling_header, original, replacement.header)]
        next_mask = new_bits.to_bytes(16, 'little')
        if next_mask != mask:
            writes.append((address, mask, next_mask))
        return RegistryEdit(guards, writes, replacement, original, enabled)


class Boundaries(CompiledMemory):
    def __init__(self, session, source):
        super().__init__(session)
        if key(source).removesuffix('.scenario') != key(self.expected[1][0]):
            raise ValueError('Boundary Settings belong to another scenario.')
        self.load_strings()
        self.layout = root_layout()
        offset, stride = self.layout['soft ceilings']
        if (offset, stride) != (0x25c, ROW.size):
            raise ValueError('Unverified Reach soft-ceiling layout.')
        self.ceiling_header = self.root + offset
        self.staging = Registry(self)
        self.preview_defaults = {}
        self.edited_flags = set()
        self.defaults = {}

    def ceiling_block(self):
        pointer, count, guards = self.block_data(self.ceiling_header, ROW.size, LIMIT)
        raw = self.process.read(pointer, ROW.size * count) if count else b''
        if raw:
            guards.append((pointer, raw))
        return pointer, raw, guards

    def ceiling_rows(self):
        pointer, raw, guards = self.ceiling_block()
        rows = tuple((tags.Ceiling(self.text(name), kind, flags), pointer + index * ROW.size)
                     for index, (flags, _, name, kind) in enumerate(ROW.iter_unpack(raw)))
        return rows, guards

    def mask(self, guards, deadline):
        out = self.process.sapien_sync_callback + native.SCRATCH + 0x600
        native.exchange(self.session, self.expected, guards, (), deadline, operations=[(21, out, 0x7b0, 0, 0)])
        address, = struct.unpack('<Q', self.process.read(out, 8))
        if not 0x10000 <= address < 0x7fffffffffff - 16:
            raise PendingEdit('Wait for Sapien’s soft ceilings to finish loading.')
        raw = self.process.read(address, 16)
        return address, raw

    def surface_block(self):
        offset, stride = self.layout['soft surfaces']
        return self.block_data(self.root + offset, stride, 1)

    def inspect(self, identity, deadline):
        rows, guards = self.ceiling_rows()
        flags = next((row.flags for key, (row, _) in zip(tags.keys(row for row, _ in rows), rows) if key == identity), None)
        enabled = None
        slot = preview_slots(rows).get(identity[0])
        address, count, checked = self.surface_block()
        guards.extend(checked)
        thresholds = None
        if count:
            data = self.process.read(address + 4, 16)
            guards.append((address + 4, data))
            thresholds = struct.unpack('<4f', data)
        if slot is not None:
            address, mask = self.mask(guards, deadline)
            guards.append((address, mask))
            enabled = bool(int.from_bytes(mask, 'little') & (1 << slot))
        native.exchange(self.session, self.expected, guards, (), deadline)
        return BoundaryState(enabled, flags, thresholds)

    def apply(self, edit, deadline):
        before, desired, preview = edit
        rows, guards = self.ceiling_rows()
        indices = dict(zip(tags.keys(row for row, _ in rows), range(len(rows))))
        baseline = dict(zip(tags.keys(before.ceilings), before.ceilings))
        target = dict(zip(tags.keys(desired.ceilings), desired.ceilings))
        slots = preview_slots(rows)
        requested = {}
        for identity, enabled in preview.items():
            requested.setdefault(identity[0], enabled)
        changed = (self.edited_flags & indices.keys()) | {identity for identity, row in target.items()
                                       if identity not in baseline or baseline[identity].flags != row.flags
                                       or identity in indices and (row.flags ^ rows[indices[identity]][0].flags) & 0xf}
        if changed - indices.keys() or requested.keys() - slots.keys():
            raise PendingEdit('The edited ceiling is absent in Sapien’s loaded structure design.')
        writes = []
        for identity in changed:
            row, address = rows[indices[identity]]
            self.defaults.setdefault(identity, baseline[identity].flags if identity in baseline else row.flags)
            wanted = target[identity].flags if identity in target else self.defaults[identity]
            flags = (row.flags & ~0xf) | (wanted & 0xf)
            if flags != row.flags:
                writes.append((address, struct.pack('<H', row.flags), struct.pack('<H', flags)))

        preview_defaults = {name: value for name, value in self.preview_defaults.items() if name in slots}
        if requested or preview_defaults:
            address, raw = self.mask(guards, deadline)
            current = int.from_bytes(raw, 'little')
            next_mask = current
            for name in requested.keys() | preview_defaults.keys():
                bit = 1 << slots[name]
                default = preview_defaults.setdefault(name, bool(current & bit))
                enabled = requested.get(name, default)
                next_mask = next_mask | bit if enabled else next_mask & ~bit
            if next_mask != current:
                writes.append((address, raw, next_mask.to_bytes(16, 'little')))

        address, count, surface_guards = self.surface_block()
        surface_error = ''
        if not count and desired.surfaces is not None:
            surface_error = 'Wait for Sapien’s soft surfaces to finish loading.'
        elif count:
            # Reach creates a zeroed row whenever the saved block is absent.
            # Physics fetches row zero directly, so keep it resident.
            wanted = struct.pack('<4f', *desired.surfaces) if desired.surfaces is not None else bytes(16)
            raw = self.process.read(address + 4, len(wanted))
            if raw != wanted:
                guards.extend(surface_guards)
                writes.append((address + 4, raw, wanted))

        if writes:
            native.exchange(self.session, self.expected, guards, writes, deadline)
        self.preview_defaults = {name: preview_defaults[name] for name in requested}
        self.edited_flags = changed
        return surface_error
