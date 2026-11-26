"""Guarded live Thespian definition authoring and instance inspection."""
from dataclasses import dataclass, replace
import struct
import time

from . import sapien_performance_tree as trees, sapien_sync_native as native
from .sapien_authoring import Memory, root_layout
from .sapien_objective_tree import Layout, PendingEdit
from .object_transform import key
from .sapien_palettes import AI_CATEGORIES, Dependencies, Palettes, load_tags, tag_path
from .reach_model import quote
from .sapien_script_point_sets import Staging
from .sapien_staging import Arena
from ..tags import scenario_performances as tags
from ..tags.scenario_performance_resource_merge import check_live
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_markers import block_definition


@dataclass(frozen=True)
class Instance:
    handle: int
    definition: int
    source: int
    cast: int
    line: int
    roster: bytes


def runtime(owner, deadline):
    """Read the performance pool and return an atomic-publication guard."""
    process = owner.process
    scratch = process.sapien_sync_callback + native.SCRATCH + 0x700
    owner.staging.operations([(21, scratch, 0x408, 0, 0)], deadline)
    pool, = struct.unpack('<Q', process.read(scratch, 8))
    if pool < 0x10000:
        raise PendingEdit('The Sapien performance pool is unavailable.')
    header = process.read(pool, 0x60)
    stride, = struct.unpack_from('<Q', header, 0x20)
    capacity, = struct.unpack_from('<I', header, 0x2c)
    high, used = struct.unpack_from('<II', header, 0x44)
    data, bits = struct.unpack_from('<QQ', header, 0x50)
    if (header[:32].split(b'\0', 1)[0] != b'performance' or (stride, capacity) != (0x188, 32)
            or not header[0x31] or not 0 <= used <= high <= capacity or min(data, bits) < 0x10000):
        raise PendingEdit('The loaded performance pool has an unexpected layout.')
    mask = process.read(bits, 4)
    active = int.from_bytes(mask, 'little')
    if active.bit_count() != used or active >> high:
        raise PendingEdit('Sapien’s running performances changed during inspection. Retry the edit.')
    guards = [(pool+0x20, header[0x20:0x32]), (pool+0x40, header[0x40:]), (bits, mask)]
    instances = []
    for slot in range(high):
        if not active & (1 << slot):
            continue
        address = data + slot*stride
        raw = process.read(address, 28)
        salt, definition, source = struct.unpack_from('<H2xIH', raw)
        if not salt or source not in (1, 2):
            raise PendingEdit('An active Sapien performance has an unknown definition type.')
        guards.append((address, raw[:10]))
        cast, = struct.unpack_from('<H', raw, 26)
        line, = struct.unpack_from('<h', raw, 24)
        if cast > 16:
            raise PendingEdit('The live cast exceeds Reach’s verified actor capacity.')
        roster = process.read(address+28, cast*12) if cast else b''
        instances.append(Instance(salt << 16 | slot, definition, source, cast, line, roster))
    owner.check()
    return tuple(instances), guards


class Performances(Memory):
    def __init__(self, session, before, deadline, *, root, source, palettes=None):
        super().__init__(session)
        native.require_ready(self.process)
        offset, self.stride = root_layout()[tags.BLOCK]
        self.layout = Layout()
        spec = block_definition('reach', tags.BLOCK)
        self.definition, self.limit = spec['struct'], spec['max_count']
        fields = tuple((at, size) for name, at, size, _ in self.layout.fields(self.definition)
                       if name in tags.POSE_FIELDS)
        if (offset, self.stride, fields) != (0x7e8, 96, ((44, 12), (56, 8), (64, 4), (68, 4), (72, 4))):
            raise PendingEdit('Unverified Reach performance layout.')
        self.header = self.root + offset
        self.staging = object.__new__(Staging)
        self.staging.owner, self.staging.strings = self, {'': 0}
        with read_only_tags(), ScenarioDocument(root/source, tags_root=root, game='reach', must_exist=True) as document:
            check_live(document)
            self.document = document
            self.dependencies = Dependencies(document)
            self.palettes = palettes or Palettes(self)
        self.sound_datums, self.sound_resident = {}, set()
        self.slots = {row.name.casefold(): i for i, row in enumerate(before)}
        self.current = list(before)
        self.owned_preview = None
        self.bind()
        self.staging.intern((row.name for row in before), deadline)
        if len(self.raw) != len(before) or any(
                self.raw[i][:4] != struct.pack('<I', self.staging.strings[row.name]) or self.raw[i][44:76] != row.pose
                for i, row in enumerate(before)):
            raise PendingEdit('Loaded performance names or positions differ from Blender. Reload Live View.')

    def bind(self):
        self.addresses, self.guards = self.block(self.header, self.stride, self.limit)
        self.raw = [self.process.read(address, self.stride) for address in self.addresses]

    @property
    def poses(self):
        return tuple(row[44:76] for row in self.raw)

    def check_rows(self):
        self.check()
        addresses, guards = self.block(self.header, self.stride, self.limit)
        if addresses != self.addresses or guards != self.guards or any(
                self.process.read(address, self.stride) != row for address, row in zip(addresses, self.raw)):
            raise PendingEdit('Loaded performance definitions changed outside Blender. Reload Live View.')

    def stop(self, handle, deadline):
        instances, guards = runtime(self, deadline)
        if not any(instance.handle == handle for instance in instances):
            return False
        native.exchange(self.session, self.expected, [*self.guards, *guards], [], deadline,
                        operations=[(49, handle, 0, 0, 0)])
        return True

    def playback(self, action, selected, client, deadline):
        if action == 'STOP':
            if self.owned_preview is None:
                return 'No Blender preview is running.'
            stopped = self.stop(self.owned_preview, deadline)
            self.owned_preview = None
            return 'Performance preview stopped.' if stopped else 'The performance preview already ended.'
        self.check_rows()
        slot = self.slots.get(selected.name.casefold())
        if slot is None or self.current[slot] is None:
            raise PendingEdit('The selected performance has not synced to Sapien.')
        instances, _ = runtime(self, deadline)
        playing = tuple(i for i in instances if i.source == 1 and i.definition == slot)
        if action == 'INSPECT':
            if not playing:
                return f'{selected.name} is idle.'
            return '\n'.join(f'{selected.name} · {i.cast} cast · ' + (f'line {i.line+1}' if i.line >= 0 else 'waiting') for i in playing)
        if self.current[slot] != selected:
            raise PendingEdit('Wait for the edited performance to finish syncing before previewing.')
        if playing or any(i.handle == self.owned_preview for i in instances):
            raise PendingEdit('Finish or stop the current performance preview first.')
        client.request(f'(thespian_performance_test {quote(selected.name)})', max(.01, deadline-time.monotonic()))
        active, _ = runtime(self, deadline)
        known = {i.handle for i in instances}
        new = [i for i in active if i.source == 1 and i.definition == slot and i.handle not in known]
        if len(new) == 1:
            self.owned_preview = new[0].handle
            return f'Previewing {selected.name} · {new[0].cast} cast.'
        return f'Preview requested for {selected.name}. Inspect playback for its current state.'

    def guard_children(self, address, definition, raw):
        guards = []
        for _, at, _, spec in self.layout.fields(definition):
            if spec['type'] != 'block':
                continue
            child = self.layout.child(spec)
            stride = self.layout.schema['structs'][child]['size']
            limit = self.layout.schema['blocks'][spec['definition']]['max_count']
            data, count, more = self.block_data(address+at, stride, limit)
            if self.process.read(address+at, 12) != raw[at:at+12]:
                raise PendingEdit('A performance’s child records changed while preparing the edit.')
            guards.extend(more)
            if count:
                payload = self.process.read(data, count*stride)
                guards.append((data, payload))
                for i in range(count):
                    guards.extend(self.guard_children(data+i*stride, child, payload[i*stride:(i+1)*stride]))
        return guards

    def guard_script_names(self, identifier):
        """Protect live compiled string-ID operands before hiding a name."""
        process = self.process
        slot = process.base + 0x4770ce0
        pointer = process.read(slot, 8)
        pool, = struct.unpack('<Q', pointer)
        if pool < 0x10000:
            raise PendingEdit('Sapien’s script syntax is unavailable.')
        header = process.read(pool, 0x58)
        count, = struct.unpack_from('<I', header, 0x44)
        data, = struct.unpack_from('<Q', header, 0x50)
        if struct.unpack_from('<Q', header, 0x20)[0] != 24 or not header[0x31] or count > 65536 or data < 0x10000:
            raise PendingEdit('Sapien’s script syntax has an unexpected layout.')
        payload = process.read(data, count*24) if count else b''
        for offset in range(0, len(payload), 24):
            salt, kind, flags = struct.unpack_from('<H2xHH', payload, offset)
            if salt and kind == 11 and flags & 1 and not flags & 20 and payload[offset+16:offset+20] == identifier:
                raise PendingEdit('A running script table still references this performance name. Update the source and use Compile Scripts.')
        # The pool may contain transient command rows. Pin the table shape and
        # name-bearing records for the frame in which the name is retired.
        guards = [(slot, pointer), (pool+0x44, header[0x44:0x58])]
        if payload:
            guards.append((data, payload))
        return guards

    def extend(self, count, deadline):
        # Native instances refer to a slot. Only replace the root allocation
        # when the pool is empty so any cached rows or callbacks are quiescent.
        current = len(self.raw)
        old = self.process.read(self.header, 12)
        if current+count > self.limit:
            raise PendingEdit('Performance slots are full. Save Scenario Tag and reload to compact deleted slots.')
        existing = list(self.guards)
        for address, raw in zip(self.addresses, self.raw):
            existing.append((address, raw))
            existing.extend(self.guard_children(address, self.definition, raw))
        arena = Arena(self)
        try:
            item = arena.allocate(0, self.stride, old[8:], deadline, limit=self.limit)
            if current:
                self.staging.operations([(2, self.header, item.slot, 0, 0)], deadline)
            self.staging.operations([(1, item.slot, current+count, 0, 0)], deadline)
            addresses, extra = self.block(item.slot, self.stride, self.limit)
            for address in addresses[current:]:
                row = bytearray(self.process.read(address, self.stride))
                self.empty(row)
                arena.write(address, bytes(row))
            instances, guards = runtime(self, deadline)
            if instances:
                raise PendingEdit('Finish the running performances before adding new definitions.')
            fresh = self.process.read(item.slot, 12)
            native.exchange(self.session, self.expected, [*existing, *guards, *extra], [(self.header, old, fresh)], deadline)
            item.header = fresh
            arena.published(item, old)
            self.current.extend([None]*count)
            self.bind()
        finally:
            arena.close(deadline)

    @staticmethod
    def empty(raw):
        # Hide deleted slots from name lookup and automatic placement.
        struct.pack_into('<IIIHhh', raw, 0, 0, 0, 0, 1, -1, -1)
        struct.pack_into('<Ii', raw, 76, 0, -1)

    def publish(self, index, desired, deadline):
        address, old = self.addresses[index], self.raw[index]
        instances, _ = runtime(self, deadline)
        if any(inst.source == 1 and inst.definition == index for inst in instances):
            raise PendingEdit('Finish the running instance before changing its performance records.')
        old_children = self.guard_children(address, self.definition, old)
        record = desired.tree if desired else None
        records = tuple(trees.walk(record)) if record else ()
        if desired is not None and record is None:
            raise PendingEdit('Open the performance inspector again to stage its complete tree.')
        trees.verify_names(self, records, deadline)
        requests = [(AI_CATEGORIES[kind], target) for row in records for _, kind, target in row.selectors
                    if kind in AI_CATEGORIES and target]
        paths = tuple(tag_path(path) for row in records for _, path in row.assets if path)
        load_tags(self, self.dependencies, paths, deadline, self.sound_datums, self.sound_resident)
        additions = self.palettes.prepare(requests, deadline)
        palette = self.palettes.stage(additions, deadline)
        arena = None
        try:
            capacity = 1 + sum(bool(children) for row in records for _, _, children in row.children)
            arena = Arena(self, capacity=capacity)
            token = self.process.read(self.header+8, 4)
            item = arena.allocate(1, self.stride, token, deadline, limit=self.limit)
            bindings = trees.Bindings(self, palette)
            if record:
                trees.fill(self, item.address, record, arena, bindings, deadline)
            changed = bytearray(self.process.read(item.address, self.stride))
            if record is None:
                self.empty(changed)
            else:
                sid, = struct.unpack_from('<I', changed, 76)
                template = next((struct.unpack_from('<i', row, 80)[0] for row in self.raw
                                 if sid and struct.unpack_from('<I', row, 76)[0] == sid), -1)
                if sid and template < 0:
                    raise PendingEdit('Save and reload to resolve this performance template.')
                struct.pack_into('<i', changed, 80, template)
            instances, guards = runtime(self, deadline)
            if any(inst.source == 1 and inst.definition == index for inst in instances):
                raise PendingEdit('Finish the running instance before changing its performance records.')
            if record is None and old[:4] != bytes(4):
                guards.extend(self.guard_script_names(old[:4]))
            for category, path in requests:
                available = self.palettes.available[category][1].get(key(path))
                if available:
                    bindings.guards.extend(available[2])
            changed = bytes(changed)
            replacement = [(address+at, old[at:at+64], changed[at:at+64]) for at in range(0, self.stride, 64)]
            native.exchange(self.session, self.expected,
                            [*self.guards, *guards, *old_children, *bindings.guards, *palette.guards, *arena.guards],
                            [*palette.writes, *replacement], deadline)
            # The live slot owns the new child headers. Dispose the old child
            # headers by moving them under the detached allocation.
            arena.write(item.address, old)
            palette.committed()
            self.raw[index] = changed
            self.current[index] = desired
            self.forget_retired_assignments(index)
        finally:
            if arena is not None:
                arena.close(deadline)
            palette.close(deadline)

    def forget_retired_assignments(self, index, rows=None):
        objective_writer = getattr(self.session, 'sapien_authoring_state', {}).get('objectives')
        if objective_writer is not None:
            retired = objective_writer.tree.retired_performance_assignments
            for target in tuple(retired):
                if target[0] == index and (rows is None or target[1] in rows):
                    del retired[target]

    def sync_assignments(self, index, before, after, deadline):
        if (before.tree is None or after.tree is None or before.pose != after.pose
                or trees.reference_structure_digest(before.tree, include_assignments=False)
                != trees.reference_structure_digest(after.tree, include_assignments=False)):
            return False
        from .sapien_performance_assignments import UNASSIGNED
        records = next((children for offset, _, children in after.tree.children if offset == 84), ())
        trees.verify_names(self, records, deadline)
        bindings = trees.Bindings(self, None)
        desired = []
        for row in records:
            raw = bytearray(row.raw)
            for offset, kind, target in row.selectors:
                struct.pack_into('<h', raw, offset, bindings.resolve(kind, target))
            desired.append(bytes(raw))
        address = self.addresses[index]
        addresses, guards = self.block(address + 84, 4, 8)
        current = [self.process.read(address, 4) for address in addresses]
        if [raw for raw in current if raw != UNASSIGNED] == [raw for raw in desired if raw != UNASSIGNED]:
            return True
        if len(current) != len(desired):
            return False
        changes = [i for i, (old, new) in enumerate(zip(current, desired)) if old != new]
        writes = [(addresses[i], current[i], desired[i]) for i in changes]
        native.exchange(self.session, self.expected, [*self.guards, (address, self.raw[index]), *guards, *bindings.guards],
                        writes, deadline)
        self.forget_retired_assignments(index, changes)
        return True

    def apply(self, preview, deadline):
        self.check_rows()
        desired = {row.name.casefold(): row for row in preview.after}
        writes = []
        for name, index in self.slots.items():
            old, new = self.current[index], desired.get(name)
            if old is not None and new is not None and old.pose != new.pose:
                writes.append((index, old.pose, new.pose))
        if writes:
            native.exchange(self.session, self.expected,
                            [*self.guards, *((address, raw[:4]) for address, raw in zip(self.addresses, self.raw))],
                            [(self.addresses[index]+44, old, new) for index, old, new in writes], deadline)
            for index, _, new in writes:
                self.current[index] = replace(self.current[index], pose=new)
                self.raw[index] = self.raw[index][:44] + new + self.raw[index][76:]
        pending = []
        additions = tuple(name for name in desired if name not in self.slots)
        if additions:
            first = len(self.raw)
            instances, _ = runtime(self, deadline)
            if instances:
                pending.append('Finish the running performances before adding new definitions.')
            else:
                self.extend(len(additions), deadline)
                self.slots.update((name, first+i) for i, name in enumerate(additions))
        for name, index in self.slots.items():
            old, new = self.current[index], desired.get(name)
            if old == new or (old is not None and new is not None and old.reference_structure is not None
                               and old.reference_structure == new.reference_structure and old.pose == new.pose):
                self.current[index] = new
                continue
            try:
                if old is not None and new is not None and self.sync_assignments(index, old, new, deadline):
                    self.current[index] = new
                else:
                    self.publish(index, new, deadline)
            except PendingEdit as exc:
                pending.append(f'{(new or old).name}: {exc}')
        return '\n'.join(pending)
