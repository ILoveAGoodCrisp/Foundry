"""Publish the authored scavenger link block in Foundry-owned Reach Sapien."""
import struct

from . import sapien_sync_native as native
from .object_transform import key
from .sapien_authoring import Memory, root_layout
from .sapien_objective_tree import PendingEdit
from .sapien_script_point_sets import Staging
from .sapien_staging import Arena
from ..tags import scenario_scavenger as tags
from ..tags.scenario_light_names import LIMIT as NAME_LIMIT


ROW = struct.Struct('<32sh2s')


class Scavenger(Memory):
    def __init__(self, session, source):
        super().__init__(session)
        if key(source).removesuffix('.scenario') != key(self.expected[1][0]):
            raise ValueError('Scavenger links belong to a different scenario.')
        offsets = root_layout()
        offset, stride = offsets[tags.BLOCK]
        names_offset, names_stride = offsets['object names']
        if stride != ROW.size or names_stride != 8:
            raise ValueError('Unverified Reach scavenger link layout.')
        self.header = self.root + offset
        self.names_header = self.root + names_offset
        self.staging = object.__new__(Staging)
        self.staging.owner = self
        _, self.accepted, _ = self.read_rows()

    def read_rows(self):
        address, count, guards = self.block_data(self.header, ROW.size, tags.LIMIT)
        raw = self.process.read(address, count * ROW.size) if count else b''
        if raw:
            guards.append((address, raw))
        return address, tuple(raw[i:i + ROW.size] for i in range(0, len(raw), ROW.size)), guards

    def apply(self, edit, placements, deadline):
        self.check()
        before, after = edit
        address, old, guards = self.read_rows()
        if old != self.accepted:
            raise PendingEdit('The loaded scavenger-hunt links changed. Reload Sapien before editing them.')
        at, count, names_guards = self.block_data(self.names_header, 8, NAME_LIMIT)
        raw_names = self.process.read(at, count * 8) if count else b''
        names = tuple(struct.iter_unpack('<Ihh', raw_names))
        slots = {identity: slot for identity, slot in placements.name_slots.items()
                 if 0 <= slot < count and names[slot][1] >= 0 and names[slot][2] >= 0
                 and identity in placements.model and placements.model[identity].unique_name}
        projected = tags.resolve(after, tuple(name not in (0, 0xffffffff) for name, _, _ in names), slots, before)
        desired = []
        for i, link in enumerate(projected):
            prior_name, _, pad = ROW.unpack(old[i]) if i < len(old) else (b'', -1, bytes(2))
            name = link.name.encode('utf-8')
            if prior_name.split(b'\0', 1)[0] == name:
                name = prior_name
            desired.append(ROW.pack(name, link.slot, pad))
        desired = tuple(desired)
        if old == desired:
            return ''
        guards.extend(names_guards)
        guards.extend((at + slot*8, raw_names[slot*8:(slot+1)*8]) for slot in
                      {link.slot for link in projected if 0 <= link.slot < count})

        if len(old) == len(desired):
            writes = [(address + i*ROW.size, a, b) for i, (a, b) in enumerate(zip(old, desired)) if a != b]
            native.exchange(self.session, self.expected, guards, writes, deadline)
        else:
            previous = self.process.read(self.header, 12)
            arena = Arena(self)
            try:
                staged = arena.allocate(len(desired), ROW.size, previous[8:], deadline, limit=tags.LIMIT)
                if desired:
                    arena.write(staged.address, b''.join(desired))
                native.exchange(self.session, self.expected, guards, [(self.header, previous, staged.header)], deadline)
                arena.published(staged, previous)
            finally:
                arena.close(deadline)
        self.accepted = desired
        return 'Scavenger-hunt links updated in Sapien.'
