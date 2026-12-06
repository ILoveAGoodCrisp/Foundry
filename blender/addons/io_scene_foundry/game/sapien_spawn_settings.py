"""Guarded publication of Reach scenario settings in the running editor."""
from dataclasses import dataclass, replace
import struct

from ..tags import scenario_spawn_settings as tags
from . import sapien_sync_native as native
from .object_transform import key
from .sapien_ai_tree import intern_strings
from .sapien_authoring import Memory, root_layout
from .sapien_campaign_scoring import CampaignScoring
from .sapien_chapter_text import pointer as data_pointer
from .sapien_forge import ForgeCatalogue
from .sapien_objective_tree import Layout, PendingEdit
from .sapien_player_representations import FLAG_OFFSET, PlayerRepresentations
from .sapien_requisition_palette import RequisitionPalette
from .sapien_spawn_objects import ObjectInfluences
from .sapien_staging import Arena


HEIGHT = (0x5e4, 4)
WORLD_OFFSET = 0x20
IDENTIFIER_LAYOUT = ((0x0c, '<i'), (0x10, '<i'), (0x14, '<I'), (0x18, '<h'))
IDENTIFIERS = struct.Struct('<iiIh')
VEHICLE_SET_OFFSET = 0x3c
PLAYER_LAYOUT = tuple((0x2f0 + 12 * i, 32) for i in range(len(tags.PLAYERS)))
FALLOFF_OFFSET = 8
FALLOFF_SIZE = 20


def verified_vehicle_set_layout(document):
    # Sapien loads old disk layouts into the current native scenario struct.
    # The serialized offset differs between shipped m70_bonus and m10.
    layout = Layout()
    root = layout.schema['blocks'][layout.schema['block']]['struct']
    field = document.tag.root().field(tags.DEFAULT_VEHICLE_SET)
    return (field is not None and (field.type_name, field.wire_width) == ('string id', 4)
            and any((at, size, spec['type']) == (VEHICLE_SET_OFFSET, 4, 'string_id')
                    for name, at, size, spec in layout.fields(root) if name == tags.DEFAULT_VEHICLE_SET))


@dataclass
class Block:
    header: int
    stride: int
    guards: list
    address: int
    raw: bytes
    value: float | tags.Influence | None


class SpawnSettings(Memory):
    def __init__(self, session, source, palettes):
        super().__init__(session)
        if key(source).removesuffix('.scenario') != key(self.expected[1][0]):
            raise PendingEdit('The spawn settings belong to a different scenario.')
        schema = root_layout()
        layouts = (schema[tags.SPAWN_DATA], *(schema[name] for name, _, _ in tags.PLAYERS))
        if layouts != (HEIGHT, *PLAYER_LAYOUT):
            raise PendingEdit('Unverified Reach spawn settings layout.')
        if tuple(schema[name] for name in tags.WORLD_FIELDS) != tuple((WORLD_OFFSET + 4 * i, 4) for i in range(3)):
            raise PendingEdit('Unverified Reach world settings layout.')
        if any(schema[name] != (offset, struct.calcsize(fmt))
               for name, (offset, fmt) in zip(tags.IDENTIFIER_FIELDS, IDENTIFIER_LAYOUT)):
            raise PendingEdit('Unverified Reach map identifier layout.')
        self.layouts = layouts
        self.staging = self
        self.parked = {}
        self.objects = ObjectInfluences(self, palettes, schema)
        self.document = self.objects.document
        # A Blender undo checkpoint can predate the tag loaded by a new host.
        loaded = tags.read(self.document)
        self.vehicle_catalogue = tags.world_references.object_catalogue(loaded.environment_tags)
        baseline = tags.live_settings(loaded)
        self.accepted = baseline
        self.original_objects = self.current_objects = baseline.objects
        self.requisitions = RequisitionPalette(self, palettes, schema)
        self.original_requisitions = self.current_requisitions = baseline.requisitions
        self.forge = ForgeCatalogue(self, schema)
        self.original_forge = self.current_forge = baseline.forge
        self.original_world = self.current_world = baseline.world
        self.original_identifiers = self.current_identifiers = baseline.identifiers
        self.original_vehicle_set = self.current_vehicle_set = baseline.default_vehicle_set
        self.vehicle_set_verified = verified_vehicle_set_layout(self.document)
        self.identifier_strings = {'': 0}
        self.scoring = CampaignScoring(self, schema)
        self.original_scoring = self.current_scoring = baseline.campaign_scoring
        self.player_representations = PlayerRepresentations(self, palettes)
        self.original_representations = self.current_representations = baseline.player_representations
        self.original_map_flags = self.current_map_flags = baseline.map_flags

    def operations(self, jobs, deadline):
        at = self.root + HEIGHT[0]
        guard = [(at, self.process.read(at, 12))]
        return [result for start in range(0, len(jobs), 64)
                for result in native.exchange(self.session, self.expected, guard, (), deadline,
                                              operations=jobs[start:start + 64])]

    def read(self):
        blocks = []
        for offset, stride in self.layouts:
            header = self.root + offset
            address, count, guards = self.block_data(header, stride, 1)
            raw = self.process.read(address, stride) if count else b''
            value = None
            if raw:
                guards.append((address, raw))
                if offset == HEIGHT[0]:
                    value, = struct.unpack('<f', raw)
                else:
                    curve, size, extra = self.block_data(address + FALLOFF_OFFSET, FALLOFF_SIZE, 1)
                    guards.extend(extra)
                    data = None
                    if size:
                        data_header = self.process.read(curve, FALLOFF_SIZE)
                        byte_count, = struct.unpack_from('<I', data_header)
                        if byte_count > tags.MAX_CURVE_BYTES:
                            raise PendingEdit('The loaded spawn falloff function is too large to edit.')
                        guards.append((curve, data_header))
                        data = b''
                        if byte_count:
                            at = data_pointer(self, data_header, byte_count, guards, label='spawn falloff function')
                            data = self.process.read(at, byte_count)
                            guards.append((at, data))
                    value = tags.Influence(struct.unpack('<2f12x3f', raw), data)
            blocks.append(Block(header, stride, guards, address, raw, value))
        return blocks

    def identifier_write(self, previous, desired, deadline):
        if previous == desired:
            return None
        intern_strings(self.process, self.identifier_strings, (previous.name, desired.name), self.operations, deadline)
        address = self.root + IDENTIFIER_LAYOUT[0][0]
        raw = self.process.read(address, IDENTIFIERS.size)
        before = (previous.campaign, previous.map_id, self.identifier_strings[previous.name], previous.sound_mission)
        for field, expected, actual in zip(tags.IDENTIFIER_FIELDS, before, IDENTIFIERS.unpack(raw)):
            if expected != actual:
                raise PendingEdit(f'The loaded {field} differs from Blender. Reload Live View.')
        return address, raw, IDENTIFIERS.pack(desired.campaign, desired.map_id,
                                              self.identifier_strings[desired.name], desired.sound_mission)

    def vehicle_set_write(self, previous, desired, deadline):
        if previous == desired:
            return None
        if previous is None or desired is None or not self.vehicle_set_verified:
            raise PendingEdit('Unverified Reach default vehicle set layout. Reload the scenario.')
        intern_strings(self.process, self.identifier_strings, (previous,), self.operations, deadline)
        address = self.root + VEHICLE_SET_OFFSET
        before = self.process.read(address, 4)
        if before != struct.pack('<I', self.identifier_strings[previous]):
            raise PendingEdit('The loaded default vehicle set differs from Blender. Reload Live View.')
        intern_strings(self.process, self.identifier_strings, (desired,), self.operations, deadline)
        return address, before, struct.pack('<I', self.identifier_strings[desired])

    def vehicle_catalogue_pending(self, edit):
        return edit.vehicle_catalogue is not None and edit.vehicle_catalogue != self.vehicle_catalogue

    def map_flag_write(self, previous, desired):
        if previous == desired:
            return None
        from ..tags.scenario_markers import scenario_schema
        options = scenario_schema('reach')['enums_flags']['scenario_flags']['options']
        mask = tags.map_flags.LIVE_MASK
        if (previous is None or desired is None or root_layout().get('flags') != (FLAG_OFFSET, 2)
                or not tags.map_flags.supported(options, mask)):
            raise PendingEdit('Unverified Reach map flag layout. Reload Live View.')
        address = self.root + FLAG_OFFSET
        raw = self.process.read(address, 2)
        flags, = struct.unpack('<H', raw)
        if flags & mask != previous:
            raise PendingEdit('Sapien has different live map flags. Reload Live View.')
        return address, raw, struct.pack('<H', (flags & ~mask) | desired)

    @staticmethod
    def stage_map_flags(writes, edit):
        if edit is None:
            return
        address, original, updated = edit
        for i, (at, before, after) in enumerate(writes):
            if at != address:
                continue
            if before != original or len(after) != len(original):
                raise PendingEdit('The map flags changed while staging player settings. Retry the edit.')
            # Override Globals shares the word with gameplay and display flags.
            mask = tags.map_flags.LIVE_MASK
            flags = (int.from_bytes(after, 'little') & ~mask) | (int.from_bytes(updated, 'little') & mask)
            writes[i] = address, original, struct.pack('<H', flags)
            return
        writes.append(edit)

    def apply(self, edit, deadline, *, client=None):
        self.check()
        edit = edit.live()
        desired = tags.validate(edit)
        blocks = self.read()
        current = replace(self.accepted, reset_height=blocks[0].value, players=tuple(item.value for item in blocks[1:]))
        if current != self.accepted:
            raise PendingEdit('The loaded spawn settings differ from the Blender baseline. Reload Live View.')
        original_objects = self.original_objects if self.original_objects is not None else edit.before.objects
        target_objects = desired.objects if desired.objects is not None else original_objects
        object_changes = []
        if target_objects is not None:
            tables = tuple(self.objects.read())
            expected_objects = self.current_objects if self.current_objects is not None else original_objects
            if tuple(table.rows for table in tables) != expected_objects:
                raise PendingEdit('The loaded object spawn influences differ from Blender. Reload Live View.')
            object_changes = self.objects.prepare(tables, target_objects, deadline)
        original_requisitions = (self.original_requisitions if self.original_requisitions is not None
                                 else edit.before.requisitions)
        target_requisitions = desired.requisitions if desired.requisitions is not None else original_requisitions
        requisition_edit = None
        if target_requisitions is not None:
            expected = self.current_requisitions if self.current_requisitions is not None else original_requisitions
            requisition_edit = self.requisitions.prepare(expected, target_requisitions, deadline)
        original_forge = self.original_forge if self.original_forge is not None else edit.before.forge
        target_forge = desired.forge if desired.forge is not None else original_forge
        current_forge = self.current_forge if self.current_forge is not None else original_forge
        forge_edit = self.forge.prepare(current_forge, target_forge, deadline)
        original_world = self.original_world if self.original_world is not None else edit.before.world
        target_world = desired.world if desired.world is not None else original_world
        expected_world = self.current_world if self.current_world is not None else original_world
        original_ids = self.original_identifiers or edit.before.identifiers
        target_ids = desired.identifiers or original_ids
        identifier_write = self.identifier_write(self.current_identifiers or original_ids, target_ids, deadline)
        original_set = self.original_vehicle_set if self.original_vehicle_set is not None else edit.before.default_vehicle_set
        target_set = desired.default_vehicle_set if desired.default_vehicle_set is not None else original_set
        current_set = self.current_vehicle_set if self.current_vehicle_set is not None else original_set
        defer_vehicle_set = self.vehicle_catalogue_pending(edit) and target_set != current_set
        if defer_vehicle_set:
            target_set = current_set
        vehicle_set_write = self.vehicle_set_write(current_set, target_set, deadline)
        world_write = None
        if target_world is not None:
            at = self.root + WORLD_OFFSET
            raw = self.process.read(at, tags.WORLD.size)
            if raw != tags.WORLD.pack(*expected_world):
                raise PendingEdit('The loaded world settings differ from Blender. Reload Live View.')
            if target_world != expected_world:
                world_write = at, raw, tags.WORLD.pack(*target_world)
        original_scoring = self.original_scoring if self.original_scoring is not None else edit.before.campaign_scoring
        target_scoring = desired.campaign_scoring if desired.campaign_scoring is not None else original_scoring
        expected_scoring = self.current_scoring if self.current_scoring is not None else original_scoring
        scoring_edit = self.scoring.prepare(expected_scoring, target_scoring)
        original_players = (self.original_representations if self.original_representations is not None
                            else edit.before.player_representations)
        target_players = desired.player_representations if desired.player_representations is not None else original_players
        expected_players = self.current_representations if self.current_representations is not None else original_players
        representation_edit = self.player_representations.prepare(expected_players, target_players, deadline)
        original_flags = self.original_map_flags if self.original_map_flags is not None else edit.before.map_flags
        expected_flags = self.current_map_flags if self.current_map_flags is not None else original_flags
        target_flags = desired.map_flags if desired.map_flags is not None else original_flags
        flag_write = self.map_flag_write(expected_flags, target_flags)
        if (current == desired and not object_changes and not requisition_edit and not forge_edit
                and not world_write and not identifier_write and not vehicle_set_write and not flag_write
                and scoring_edit is None and representation_edit is None):
            self.original_objects, self.current_objects = original_objects, target_objects
            self.original_requisitions, self.current_requisitions = original_requisitions, target_requisitions
            self.original_forge, self.current_forge = original_forge, target_forge
            self.original_world, self.current_world = original_world, target_world
            self.original_identifiers, self.current_identifiers = original_ids, target_ids
            self.original_vehicle_set, self.current_vehicle_set = original_set, target_set
            self.original_scoring, self.current_scoring = original_scoring, target_scoring
            self.original_representations, self.current_representations = original_players, target_players
            self.original_map_flags, self.current_map_flags = original_flags, target_flags
            return ''
        guards = [entry for block in blocks for entry in block.guards]
        edits = [(block, value) for block, value in zip(blocks, (desired.reset_height, *desired.players))
                 if block.value != value]
        writes, published, swaps, parked = [], [], [], self.parked.copy()
        if identifier_write is not None:
            writes.append(identifier_write)
        if vehicle_set_write is not None:
            writes.append(vehicle_set_write)
        if world_write is not None:
            writes.append(world_write)
        arena = (Arena(self, capacity=max(Arena.CAPACITY, forge_edit.allocations + 64))
                 if forge_edit and forge_edit.allocations else None)
        try:
            for block, value in edits:
                if block.stride == HEIGHT[1] and block.value is not None and value is not None:
                    writes.append((block.address, block.raw, self.pack(value, block.raw)))
                    continue
                previous = block.guards[0][1]
                if block.stride != HEIGHT[1]:
                    # Active influence records keep a pointer to the block at row+8.
                    # Park a disabled row, then reuse its address when re-enabled.
                    if value is None:
                        parked[block.header] = block
                        writes.append((block.header, previous, bytes(8) + previous[8:]))
                        continue
                    row = block if block.address else parked.pop(block.header, None)
                    if row is not None:
                        if row is not block:
                            guards.extend(row.guards[1:])
                            writes.append((block.header, previous, row.guards[0][1]))
                        if value.curve != row.value.curve and arena is None:
                            arena = Arena(self)
                        self.patch_influence(row, value, writes, published, deadline, arena)
                        continue
                if arena is None:
                    arena = Arena(self)
                replacement = arena.allocate(int(value is not None), block.stride, previous[8:], deadline, limit=1)
                if value is not None:
                    if isinstance(value, tags.Influence) and value.curve is not None:
                        self.write_curve(arena, replacement.address + FALLOFF_OFFSET, value.curve, deadline)
                    staged = self.process.read(replacement.address, block.stride)
                    arena.write(replacement.address, self.pack(value, staged))
                writes.append((block.header, previous, replacement.header))
                published.append((replacement, previous))
            if object_changes:
                if arena is None and any(edit.replace for edit in object_changes):
                    arena = Arena(self)
                self.objects.stage(object_changes, arena, guards, writes, published, deadline)
            if requisition_edit is not None:
                if arena is None and requisition_edit.replace:
                    arena = Arena(self)
                self.requisitions.stage(requisition_edit, arena, guards, writes, published, deadline)
            if forge_edit is not None:
                self.forge.stage(forge_edit, arena, guards, writes, published, deadline)
            if scoring_edit is not None:
                if arena is None:
                    arena = Arena(self)
                self.scoring.stage(scoring_edit, target_scoring, arena, guards, writes, published, deadline)
            if representation_edit is not None:
                if arena is None:
                    arena = Arena(self)
                self.player_representations.stage(representation_edit, arena, guards, writes, published, swaps, deadline)
            self.stage_map_flags(writes, flag_write)
            if writes:
                native.exchange(self.session, self.expected, [*guards, *(arena.guards if arena else ())], writes, deadline)
            for replacement, previous in published:
                arena.published(replacement, previous)
            for address, previous in swaps:
                arena.write(address, previous)
            if representation_edit is not None:
                self.player_representations.accept(representation_edit)
        finally:
            if arena is not None:
                arena.close(deadline)
        self.parked = parked
        self.original_objects, self.current_objects = original_objects, target_objects
        self.original_requisitions, self.current_requisitions = original_requisitions, target_requisitions
        self.original_forge, self.current_forge = original_forge, target_forge
        self.original_world, self.current_world = original_world, target_world
        self.original_identifiers, self.current_identifiers = original_ids, target_ids
        self.original_vehicle_set, self.current_vehicle_set = original_set, target_set
        self.original_scoring, self.current_scoring = original_scoring, target_scoring
        self.original_representations, self.current_representations = original_players, target_players
        self.original_map_flags, self.current_map_flags = original_flags, target_flags
        self.accepted = desired
        return ('Default Vehicle Set will apply after the multiplayer tags are saved and reloaded.'
                if defer_vehicle_set else 'Scenario settings updated in Sapien.')

    def patch_influence(self, row, value, writes, published, deadline, arena):
        raw = self.pack(value, row.raw)
        for start, end in ((0, 8), (20, 32)):
            if row.raw[start:end] != raw[start:end]:
                writes.append((row.address + start, row.raw[start:end], raw[start:end]))
        if row.value.curve == value.curve:
            return
        previous = row.raw[8:20]
        replacement = self.stage_curve(arena, previous[8:], value.curve, deadline)
        writes.append((row.address + FALLOFF_OFFSET, previous, replacement.header))
        published.append((replacement, previous))

    @staticmethod
    def pack(value, old):
        if not isinstance(value, tags.Influence):
            return struct.pack('<f', value)
        return struct.pack('<2f', *value.values[:2]) + old[8:20] + struct.pack('<3f', *value.values[2:])

    def write_curve(self, arena, header, payload, deadline):
        child = self.stage_curve(arena, self.process.read(header + 8, 4), payload, deadline)
        arena.link(header, child)

    def stage_curve(self, arena, definition, payload, deadline):
        child = arena.allocate(int(payload is not None), FALLOFF_SIZE, definition, deadline, limit=1)
        if not payload:
            return child
        if self.operations([(41, 1, child.address, len(payload), 0)], deadline) != [1]:
            raise PendingEdit('Sapien could not allocate the spawn falloff curve.')
        raw = self.process.read(child.address, FALLOFF_SIZE)
        if int.from_bytes(raw[:4], 'little') != len(payload):
            raise PendingEdit('Sapien allocated an unexpected spawn falloff size.')
        address = data_pointer(self, raw, len(payload), arena.guards, label='spawn falloff function')
        arena.write(address, payload)
        return child
