"""Guarded live Thespian definition authoring and instance inspection."""
from collections import deque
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
from ..tags import scenario_performances as tags, scenario_performance_scenery as scenery
from ..tags.scenario_performance_resource_merge import check_live
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_markers import block_definition


DIRECT_LINE_PROGRESS = ('Immediate (play)', 'Block until all done', 'Block until line done')
SYNC_ACTION_COUNT_OFFSET = 0xdc
SYNC_ACTION_LIMIT = 8
SYNC_ACTION_ENTRY = struct.Struct('<IIhH')


class SceneryReferencePending(PendingEdit):
    pass


class SceneryPlaybackPending(PendingEdit):
    pass


@dataclass(frozen=True)
class Instance:
    handle: int
    definition: int
    source: int
    cast: int
    line: int
    roster: bytes
    sync_actions: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True)
class AssignmentEdits:
    guards: list
    writes: list
    indices: tuple = ()
    replacement: tuple[bytes, ...] | None = None


@dataclass(frozen=True)
class BlockEdit:
    address: int
    header: bytes
    rows: tuple[bytes | trees.Row, ...]
    stride: int
    limit: int
    line: int | None = None


def runtime(owner, deadline, *, guard_lines_of=None, inspect_sync_actions_of=None, scenery_renames=()):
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
        rename_guard = source == 1 and definition in scenery_renames
        if rename_guard or source == 1 and definition == guard_lines_of:
            guards.append((address + 24, raw[24:26]))
        cast, = struct.unpack_from('<H', raw, 26)
        line, = struct.unpack_from('<h', raw, 24)
        if cast > 16:
            raise PendingEdit('The live cast exceeds Reach’s verified actor capacity.')
        roster = process.read(address+28, cast*12) if cast else b''
        actions = ()
        if rename_guard or source == 1 and definition == inspect_sync_actions_of:
            slots = process.read(address + SYNC_ACTION_COUNT_OFFSET, 4 + SYNC_ACTION_LIMIT * SYNC_ACTION_ENTRY.size)
            count, = struct.unpack_from('<H', slots)
            if count > SYNC_ACTION_LIMIT or process.read(address, 28) != raw:
                raise PendingEdit('Sapien’s running performance changed. Inspect it again.')
            actions = tuple((name, action_line) for name, _, action_line, _ in
                            SYNC_ACTION_ENTRY.iter_unpack(slots[4:4 + count * SYNC_ACTION_ENTRY.size]))
            if rename_guard:
                at = address + SYNC_ACTION_COUNT_OFFSET
                guards.extend(((at, slots[:4]), (at + 4, slots[4:52]), (at + 52, slots[52:])))
        instances.append(Instance(salt << 16 | slot, definition, source, cast, line, roster, actions))
    owner.check()
    return tuple(instances), guards


def placement_renames(owner, desired, deadline):
    """Join scenery references to the object-name and placement transaction."""
    changes = scenery.changes(scenery.placements(owner.model), scenery.placements(desired))
    if not changes:
        return (), ()
    from .sapien_live_scripts import CompiledMemory

    offset, stride = root_layout()[tags.BLOCK]
    if (offset, stride) != (0x7e8, 96):
        raise PendingEdit('Unverified Reach performance layout.')
    definitions, guards = owner.block(owner.root + offset, stride, tags.capacity((tags.BLOCK,)))
    if not definitions:
        return (), guards

    memory = None
    process = owner.process
    pending, affected, queued = [], {}, set()
    for index, definition in enumerate(definitions):
        lines, more = owner.block(definition + trees.LINE_BLOCK, 100, tags.capacity((tags.BLOCK, 'Lines')))
        guards.extend(more)
        for line_index, line in enumerate(lines):
            actions, more = owner.block(line + trees.SCENERY_ACTION_BLOCK, 32,
                                         tags.capacity((tags.BLOCK, 'Lines', scenery.ACTION_BLOCK)))
            guards.extend(more)
            for action in actions:
                old = process.read(action, 4)
                guards.append((action, old))
                identifier, = struct.unpack('<I', old)
                if identifier in (0, 0xffffffff):
                    continue
                if memory is None:
                    memory = CompiledMemory(owner.session)
                    memory.load_strings()
                name = memory.text(identifier).casefold()
                if name not in changes:
                    continue
                label = memory.text(struct.unpack('<I', process.read(definition, 4))[0])
                try:
                    new = scenery.target_name(changes[name], label)
                except ValueError as exc:
                    raise SceneryReferencePending(str(exc)) from exc
                pending.append((action, old, new))
                affected.setdefault(index, set()).add(line_index)
                progress = process.read(line + 12, 4)
                guards.append((line + 12, progress))
                if struct.unpack('<I', progress)[0] >= len(DIRECT_LINE_PROGRESS):
                    queued.add(index)
    if not pending:
        return (), guards

    owner.staging.intern((new for _, _, new in pending), deadline)
    cast, more = runtime(owner, deadline, scenery_renames=affected)
    guards.extend(more)
    for instance in cast:
        if instance.source != 1 or instance.definition not in affected:
            continue
        lines = affected[instance.definition]
        if instance.definition in queued or instance.line in lines or any(line in lines for _, line in instance.sync_actions):
            raise SceneryPlaybackPending('Wait for the running scenery action to finish before renaming its placement.')
    return [(at, old, struct.pack('<I', owner.staging.strings[new])) for at, old, new in pending], guards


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
        lines_at, lines = next((at, self.layout.schema['blocks'][field['definition']])
                               for name, at, _, field in self.layout.fields(self.definition) if name == 'Lines')
        self.line_stride = self.layout.schema['structs'][lines['struct']]['size']
        self.line_limit = lines['max_count']
        line_fields = {name: (at, size, field) for name, at, size, field in self.layout.fields(lines['struct'])}
        waits = tuple(line_fields[name][:2] for name in tags.SLEEP_FIELDS)
        progress_at, progress_size, progress = line_fields['Line progress type']
        progress_modes = self.layout.schema['enums_flags'][progress['definition']]['options']
        if ((lines_at, self.line_stride, waits) != (trees.LINE_BLOCK, 100, ((8, 2), (10, 2)))
                or (progress_at, progress_size) != (12, 4)
                or tuple(progress_modes[:len(DIRECT_LINE_PROGRESS)]) != DIRECT_LINE_PROGRESS):
            raise PendingEdit('Unverified Reach performance line layout.')
        self.line_actions = {}
        participant = self.layout.schema['blocks'][trees.PARTICIPANT_DEFINITION]
        if (self.layout.schema['structs'][participant['struct']]['size'], participant['max_count']) != (4, 16):
            raise PendingEdit('Unverified Reach performance participant layout.')
        for name, expected in trees.LIVE_LINE_ACTIONS.items():
            at, _, field = line_fields[name]
            action = self.layout.schema['blocks'][field['definition']]
            stride = self.layout.schema['structs'][action['struct']]['size']
            definition = action['struct']
            fields = self.layout.fields(definition)
            children = tuple((offset, spec['definition']) for _, offset, _, spec in fields if spec['type'] == 'block')
            participants = ((trees.PARTICIPANT_BLOCKS[at], trees.PARTICIPANT_DEFINITION),) if at in trees.PARTICIPANT_BLOCKS else ()
            references = tuple((offset, size) for _, offset, size, spec in fields if spec['type'] == 'tag_reference')
            if ((at, stride) != expected or children != participants
                    or references != (((0, 16),) if at == trees.SOUND_BLOCK else ())):
                raise PendingEdit('Unverified Reach performance action layout.')
            self.line_actions[at] = stride, action['max_count'], definition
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
        self.retired_blocks = []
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
        self.collect_blocks(deadline)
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
        instances, _ = runtime(self, deadline, inspect_sync_actions_of=slot if action == 'INSPECT' else None)
        playing = tuple(i for i in instances if i.source == 1 and i.definition == slot)
        if action == 'INSPECT':
            if not playing:
                return f'{selected.name} is idle.'
            definition = self.current[slot].tree
            lines = self.lines(definition) if definition is not None else ()
            names = {identifier: name for name, identifier in self.staging.strings.items()}
            status = []
            for instance in playing:
                line = 'waiting'
                if instance.line >= 0:
                    line = f'line {instance.line + 1}'
                    if instance.line < len(lines) and (name := dict(lines[instance.line].strings).get(0)):
                        line += f' · {name}'
                status.append(f'{selected.name} · {instance.cast} cast · {line}')
                for identifier, action_line in instance.sync_actions:
                    name = names.get(identifier)
                    label = f'Line {action_line + 1} sync action' if action_line >= 0 else 'Sync action'
                    status.append(label + (f' · {name}' if name else ''))
            return '\n'.join(status)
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
            raise PendingEdit('The loaded scenario has reached its performance slot limit.')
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
            staged = self.process.read(item.address, self.stride)
            changed = bytearray(staged)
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
            # Exchange both owners before releasing either tree. The staged
            # allocation can then retire the previous live child headers.
            replacement = []
            for at in range(0, self.stride, 64):
                segment = slice(at, at + 64)
                replacement.extend(((address + at, old[segment], changed[segment]),
                                    (item.address + at, staged[segment], old[segment])))
            native.exchange(self.session, self.expected,
                            [*self.guards, *guards, *old_children, *bindings.guards, *palette.guards, *arena.guards],
                            [*palette.writes, *replacement], deadline)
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

    def assignment_edits(self, address, after, deadline):
        from .sapien_performance_assignments import UNASSIGNED
        records = next((children for offset, _, children in after.children if offset == 84), ())
        trees.verify_names(self, records, deadline)
        bindings = trees.Bindings(self, None)
        desired = []
        for row in records:
            raw = bytearray(row.raw)
            for offset, kind, target in row.selectors:
                struct.pack_into('<h', raw, offset, bindings.resolve(kind, target))
            desired.append(bytes(raw))
        addresses, guards = self.block(address + 84, 4, 8)
        current = [self.process.read(address, 4) for address in addresses]
        if [raw for raw in current if raw != UNASSIGNED] == [raw for raw in desired if raw != UNASSIGNED]:
            return AssignmentEdits([], [])
        guards.extend(bindings.guards)
        if len(current) != len(desired):
            guards.extend(zip(addresses, current))
            return AssignmentEdits(guards, [], replacement=tuple(desired))
        changes = tuple(i for i, (old, new) in enumerate(zip(current, desired)) if old != new)
        writes = [(addresses[i], current[i], desired[i]) for i in changes]
        return AssignmentEdits(guards, writes, changes)

    def collect_blocks(self, deadline):
        if not self.retired_blocks:
            return
        instances, _ = runtime(self, deadline)
        running = {(inst.handle, inst.definition) for inst in instances if inst.source == 1}
        for entry in self.retired_blocks[:]:
            handles, arena = entry
            if handles.isdisjoint(running):
                arena.close(deadline)
                self.retired_blocks.remove(entry)

    def publish_blocks(self, index, edits, guards, writes, deadline):
        changed_lines = {edit.line for edit in edits if edit.line is not None}
        trees_to_stage = [child for edit in edits for row in edit.rows if isinstance(row, trees.Row)
                          for child in trees.walk(row)]
        paths = tuple(tag_path(path) for row in trees_to_stage for _, path in row.assets if path)
        if paths:
            load_tags(self, self.dependencies, paths, deadline, self.sound_datums, self.sound_resident)
        nested = sum(bool(rows) for row in trees_to_stage for _, _, rows in row.children)
        arena = Arena(self, capacity=len(edits) + nested)
        try:
            items = arena.allocate_many(((len(edit.rows), edit.stride, edit.header[8:], edit.limit)
                                         for edit in edits), deadline)
            pending = []
            for edit, item in zip(edits, items):
                if edit.rows:
                    if isinstance(edit.rows[0], bytes):
                        arena.write(item.address, b''.join(edit.rows))
                    else:
                        pending.extend((item.address + i * edit.stride, row) for i, row in enumerate(edit.rows))
                writes.extend(((edit.address, edit.header, item.header), (item.slot, item.header, edit.header)))
            trees.fill_rows(self, pending, arena, None, deadline)
            instances, running_guards = runtime(self, deadline, guard_lines_of=index if changed_lines else None)
            cast = [inst for inst in instances if inst.source == 1 and inst.definition == index]
            if any(inst.line in changed_lines for inst in cast):
                raise PendingEdit('Wait for the running performance to leave the edited line.')
            # Keep displaced storage alive for casts that could still hold it.
            native.exchange(self.session, self.expected, [*guards, *running_guards, *arena.guards],
                            writes, deadline)
            if cast and any(edit.header[:4] != bytes(4) for edit in edits):
                self.retired_blocks.append(({(inst.handle, index) for inst in cast}, arena))
                arena = None
            for edit, item in zip(edits, items):
                if edit.line is None:
                    self.raw[index] = self.raw[index][:84] + item.header
                    self.forget_retired_assignments(index)
        finally:
            if arena is not None:
                arena.close(deadline)

    @staticmethod
    def lines(tree):
        return next((rows for offset, _, rows in tree.children if offset == trees.LINE_BLOCK), ())

    def line_prefix(self, record):
        return struct.pack('<I', self.staging.strings[dict(record.strings)[0]]) + record.raw[4:16]

    def line_action_edits(self, address, before, after, deadline):
        def actions(line):
            return {at: rows for at, _, rows in line.children if at in self.line_actions}

        old_lines = self.lines(before)
        changes = []
        for index, (old, new) in enumerate(zip(old_lines, self.lines(after), strict=True)):
            previous, current = actions(old), actions(new)
            for at in self.line_actions:
                rows = current.get(at, ())
                if rows != previous.get(at, ()):
                    changes.append((index, old, at, rows))
        if not changes:
            return [], []
        # Queued lines may prefetch their action records. Use the established
        # idle-definition path for those modes.
        if any(struct.unpack_from('<I', old.raw, 12)[0] >= len(DIRECT_LINE_PROGRESS) for _, old, _, _ in changes):
            return None
        records = [old for _, old, _, _ in changes]
        records.extend(child for _, _, _, rows in changes for row in rows for child in trees.walk(row))
        trees.verify_names(self, records, deadline)
        lines, guards = self.block(address + trees.LINE_BLOCK, self.line_stride, self.line_limit)
        if len(lines) != len(old_lines):
            raise PendingEdit('Sapien’s performance lines changed. Reload Live View before editing their actions.')
        bindings = trees.Bindings(self, None)
        edits = []
        for index, old, offset, rows in changes:
            line = lines[index]
            expected = self.line_prefix(old)
            if self.process.read(line, len(expected)) != expected:
                raise PendingEdit('A performance line changed in Sapien. Reload Live View before editing its actions.')
            header_at = line + offset
            stride, limit, definition = self.line_actions[offset]
            live, block_guards = self.block(header_at, stride, limit)
            current = tuple(self.process.read(at, stride) for at in live)
            desired = tuple(trees.resolve_row(self, row, bindings) if row.assets or row.children
                            else bytes(trees.scalar_values(self, row, bindings)) for row in rows)
            if current != desired:
                guards.extend([(line, expected), *block_guards, *zip(live, current)])
                if offset in trees.PARTICIPANT_BLOCKS:
                    for at, raw in zip(live, current):
                        guards.extend(self.guard_children(at, definition, raw))
                edits.append(BlockEdit(header_at, block_guards[0][1], desired, stride, limit, line=index))
        return edits, [*guards, *bindings.guards]

    def wait_edits(self, address, before, after, deadline):
        wait = trees.LINE_WAIT
        old_lines, new_lines = self.lines(before), self.lines(after)
        edits = [
            (index, old, new.raw[wait])
            for index, (old, new) in enumerate(zip(old_lines, new_lines, strict=True))
            if old.raw[wait] != new.raw[wait]
        ]
        if not edits:
            return [], []
        trees.verify_names(self, tuple(old for _, old, _ in edits), deadline)
        lines, guards = self.block(address + trees.LINE_BLOCK, self.line_stride, self.line_limit)
        if len(lines) != len(old_lines):
            raise PendingEdit('Sapien’s performance lines changed. Reload Live View before editing their waits.')
        writes = []
        for index, old, desired in edits:
            line = lines[index]
            expected = self.line_prefix(old)
            if self.process.read(line, len(expected)) != expected:
                raise PendingEdit('A performance line changed in Sapien. Reload Live View before editing its wait.')
            guards.append((line, expected))
            writes.append((line + wait.start, expected[wait], desired))
        return guards, writes

    def sync_fixed_records(self, index, before, after, deadline):
        options = dict(include_assignments=False, include_waits=False, include_line_actions=False)
        if (before.tree is None or after.tree is None or before.pose != after.pose
                or trees.reference_structure_digest(before.tree, **options) != trees.reference_structure_digest(after.tree, **options)):
            return False
        address = self.addresses[index]
        actions = self.line_action_edits(address, before.tree, after.tree, deadline)
        if actions is None:
            return False
        child_edits, action_guards = actions
        assignments = self.assignment_edits(address, after.tree, deadline)
        wait_guards, wait_writes = self.wait_edits(address, before.tree, after.tree, deadline)
        guards = [*self.guards, (address, self.raw[index]), *assignments.guards, *wait_guards, *action_guards]
        writes = [*assignments.writes, *wait_writes]
        if assignments.replacement is not None:
            child_edits.append(BlockEdit(address + 84, self.raw[index][84:96], assignments.replacement, 4, 8))
        if child_edits:
            self.publish_blocks(index, child_edits, guards, writes, deadline)
        elif writes:
            # Reach chooses a wait on line entry. Keep that running timer,
            # the cast and every child allocation intact when editing ranges.
            native.exchange(self.session, self.expected, guards, writes, deadline)
        if assignments.indices:
            self.forget_retired_assignments(index, assignments.indices)
        return True

    def add_definitions(self, desired, deadline):
        additions = [(name, row) for name, row in desired.items() if name not in self.slots]
        if not additions:
            return []

        names = {index: name for name, index in self.slots.items()}
        free = deque(index for index, row in enumerate(self.current)
                     if row is None and names.get(index) not in desired)
        pending = []
        shortage = len(additions) - len(free)
        growth_error = ''
        if shortage > 0:
            first = len(self.raw)
            count = min(shortage, self.limit - first)
            if count:
                try:
                    instances, _ = runtime(self, deadline)
                    if instances:
                        raise PendingEdit('Finish the running performances before adding new slots.')
                    self.extend(count, deadline)
                except PendingEdit as exc:
                    growth_error = str(exc)
                else:
                    free.extend(range(first, first + count))
            if shortage > count and not growth_error:
                growth_error = 'The loaded scenario has reached its performance slot limit.'

        for name, definition in additions:
            if not free:
                pending.append(f'{definition.name}: {growth_error}')
                continue
            index = free[0]
            try:
                self.publish(index, definition, deadline)
            except PendingEdit as exc:
                pending.append(f'{definition.name}: {exc}')
                continue
            free.popleft()
            if index in names:
                del self.slots[names[index]]
            self.slots[name] = index
        return pending

    def apply(self, preview, deadline):
        self.check_rows()
        self.collect_blocks(deadline)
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
        # Apply retirements first so this draft can replace an unused slot
        # even if another performance keeps the root allocation live.
        for name, index in self.slots.items():
            old, new = self.current[index], desired.get(name)
            if old == new or (old is not None and new is not None and old.reference_structure is not None
                               and old.reference_structure == new.reference_structure and old.pose == new.pose):
                self.current[index] = new
                continue
            try:
                if old is not None and new is not None and self.sync_fixed_records(index, old, new, deadline):
                    self.current[index] = new
                else:
                    self.publish(index, new, deadline)
            except PendingEdit as exc:
                pending.append(f'{(new or old).name}: {exc}')
        pending.extend(self.add_definitions(desired, deadline))
        return '\n'.join(pending)
