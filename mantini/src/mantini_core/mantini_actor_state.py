"""Bounded actor checkpoints for the verified Reach TagTest native bridge.

Only bounded playback/inventory state is transferred. Equipment effects and
reloads are recreated through the engine. Child handles are validated for reuse;
destroyed object/controller memory is never copied.
"""
from dataclasses import dataclass, replace
import math
import struct

NONE = 0xffffffff
PAYLOAD = 0x200
PAYLOAD_SIZE = 0x200


@dataclass(frozen=True)
class Reload:
    stage: int
    remaining: int
    transfer: int
    transfer_total: int
    notify: int
    firing_delay: int
    cooldown: int

    def values(self):
        values = (self.stage, self.remaining, self.transfer, self.transfer_total, self.notify, self.firing_delay, self.cooldown)
        if not 0 <= self.stage <= 6 or any(not -1 <= n <= 32767 for n in values[1:]):
            raise ValueError('Invalid reload checkpoint')
        return values


@dataclass(frozen=True)
class Weapon:
    definition: int = NONE
    magazines: tuple = ()  # (loaded, reserve), up to two magazines.
    age: float = 0.0
    reloads: tuple = ()


@dataclass(frozen=True)
class Equipment:
    definition: int = NONE
    energy: float = 0.0
    used: int = 0
    recovery_ticks: int = 0
    active: bool = False
    elapsed_ticks: int = 0
    type_mask: int = 0
    held: bool = False  # Only the equipment-use control bit, not other actor input.


@dataclass(frozen=True)
class Vitality:
    maximum_health: float
    maximum_shield: float
    health: float  # Fractions, including overshields.
    shield: float

    def validate(self):
        if (not all(math.isfinite(n) for n in (self.maximum_health, self.maximum_shield, self.health, self.shield))
                or not 0 < self.maximum_health <= 1e9 or not 0 <= self.maximum_shield <= 1e9
                or not 0 < self.health <= 1000 or not 0 <= self.shield <= 1000):
            raise ValueError('Invalid vitality checkpoint')


@dataclass(frozen=True)
class Inventory:
    definition: int
    weapons: tuple
    equipment: Equipment
    grenades: tuple
    vitality: Vitality | None = None
    selected: int = -1
    actions_known: bool = False
    spawned: object = None  # Bounded same-map equipment child checkpoint (bridge 8).

    def encode(self):
        if len(self.weapons) != 4 or len(self.grenades) != 2: raise ValueError('Invalid inventory checkpoint')
        if self.selected not in (-1, 0, 1, 2, 3): raise ValueError('Invalid selected weapon')
        data = bytearray(PAYLOAD_SIZE)
        struct.pack_into('<I2B', data, 0, self.definition, *self.grenades)
        if any(not 0 <= n <= 127 for n in self.grenades): raise ValueError('Invalid grenade count')
        for i, weapon in enumerate(self.weapons):
            if len(weapon.magazines) > 2 or not math.isfinite(weapon.age) or not 0 <= weapon.age <= 1:
                raise ValueError('Invalid weapon checkpoint')
            at = 0x10 + i*0x20
            struct.pack_into('<IIf', data, at, weapon.definition, len(weapon.magazines), weapon.age)
            for magazine, (loaded, reserve) in enumerate(weapon.magazines):
                if not 0 <= loaded <= 511 or not 0 <= reserve <= 32767-loaded: raise ValueError('Invalid ammunition count')
                struct.pack_into('<2H', data, at+12+magazine*4, loaded, reserve)
            if weapon.reloads and len(weapon.reloads) != len(weapon.magazines): raise ValueError('Invalid reload magazine count')
            for magazine, reload in enumerate(weapon.reloads):
                struct.pack_into('<7h', data, 0xd0+i*0x20+magazine*0x10, *reload.values())
        eq = self.equipment
        if (not math.isfinite(eq.energy) or not 0 <= eq.energy <= 1 or not 0 <= eq.used <= 255
                or not 0 <= eq.recovery_ticks <= 0x7fffffff): raise ValueError('Invalid equipment checkpoint')
        struct.pack_into('<IfII', data, 0x90, eq.definition, eq.energy, eq.used, eq.recovery_ticks)
        if not 0 <= eq.elapsed_ticks <= 0x7fffffff or not 0 <= eq.type_mask < 1 << 23:
            raise ValueError('Invalid active equipment checkpoint')
        struct.pack_into('<IIII', data, 0x150, bool(eq.active), eq.elapsed_ticks, eq.type_mask, bool(eq.held))
        if self.vitality is not None:
            self.vitality.validate()
            struct.pack_into('<bB', data, 6, self.selected, 3 if self.spawned is not None else 2 if self.actions_known else 1)
            v = self.vitality
            struct.pack_into('<4f', data, 0xb0, v.maximum_health, v.maximum_shield, v.health, v.shield)
        if self.spawned is not None: data[0x160:] = self.spawned.encode()
        return bytes(data)

    @classmethod
    def decode(cls, data):
        definition, frag, plasma = struct.unpack_from('<I2B', data)
        actions = data[7] in (2, 3)
        weapons = []
        for i in range(4):
            at = 0x10+i*0x20
            tag, count, age = struct.unpack_from('<IIf', data, at)
            if count > 2: raise ValueError('Unexpected weapon magazine layout')
            reloads = tuple(Reload(*struct.unpack_from('<7h', data, 0xd0+i*0x20+j*0x10)) for j in range(count)) if actions else ()
            weapons.append(Weapon(tag, tuple(struct.unpack_from('<2H', data, at+12+j*4) for j in range(count)), age, reloads))
        extended = data[7] in (1, 2, 3)
        eq = Equipment(*struct.unpack_from('<IfII', data, 0x90))
        if actions:
            active, elapsed, mask, held = struct.unpack_from('<IIII', data, 0x150)
            if active not in (0, 1) or held not in (0, 1): raise ValueError('Invalid equipment activation state')
            eq = replace(eq, active=bool(active), elapsed_ticks=elapsed, type_mask=mask, held=bool(held))
        from mantini_core.mantini_spawn_state import Spawned
        result = cls(definition, tuple(weapons), eq, (frag, plasma),
                     Vitality(*struct.unpack_from('<4f', data, 0xb0)) if extended else None,
                     struct.unpack_from('<b', data, 6)[0] if extended else -1, actions,
                     Spawned.decode(data[0x160:]) if data[7] == 3 else None)
        result.encode()  # Reject corrupt or unsupported values before retaining them.
        return result


@dataclass(frozen=True)
class Animation:
    graph: int
    index: int
    seconds: float
    duration: float
    speed: float

    def encode(self):
        if (self.graph == NONE or not 0 <= self.index < 32768 or
                not all(math.isfinite(n) for n in (self.seconds, self.duration, self.speed)) or
                not 0 <= self.seconds <= self.duration or not 0 < self.duration <= 100000 or not 0 <= self.speed <= 100000):
            raise ValueError('Invalid animation checkpoint')
        return struct.pack('<Iifff', self.graph, self.index, self.seconds, self.duration, self.speed)

    @classmethod
    def decode(cls, data):
        result = cls(*struct.unpack_from('<Iifff', data))
        result.encode()
        return result


def supported(session):
    return getattr(session.process, 'mantini_pose_version', 0) >= 5


def supports_loadout(session):
    return getattr(session.process, 'mantini_pose_version', 0) >= 6


def supports_actions(session):
    return getattr(session.process, 'mantini_pose_version', 0) >= 7


def request(session, client, deadline, operation, handle, checkpoint=None):
    from mantini_core import mantini_spatial_native as native
    if not supported(session): raise ValueError('Animation phase and inventory recovery need TagTest relaunched through updated Foundry')
    if operation >= 17 and not supports_loadout(session): raise ValueError('Health and loadout recovery need TagTest relaunched through updated Foundry')
    if operation >= 19 and not supports_actions(session): raise ValueError('Equipment effects and reload recovery need TagTest relaunched through updated Foundry')
    if type(handle) is not int or not 0 <= handle < NONE: raise ValueError('Preview actor is absent')
    return native._request(session, client, deadline, operation, (0,0,0), (1,0,0), handle=handle,
                           actor_state=checkpoint.encode() if checkpoint is not None else None)


def inventory(session, client, deadline, handle): return request(session, client, deadline, 13, handle)
def restore_inventory(session, client, deadline, handle, state): return request(session, client, deadline, 14, handle, state)
def animation(session, client, deadline, handle): return request(session, client, deadline, 15, handle)
def seek_animation(session, client, deadline, handle, state): return request(session, client, deadline, 16, handle, state)


@dataclass(frozen=True)
class Loadout:
    state: Inventory

    def encode(self):
        self.state.encode()
        weapons = ordered_weapons(self.state)
        # Native starting-equipment structure: three weapon records plus a
        # separate fourth record. The engine creates/picks up all items itself.
        data = bytearray(PAYLOAD_SIZE)
        struct.pack_into('<I5I', data, 0, self.state.definition,
                         *(w.definition for w in weapons), self.state.equipment.definition)
        for i, weapon in enumerate(weapons):
            struct.pack_into('<Iii', data, 0x28+i*12 if i < 3 else 0x58, weapon.definition, -1, -1)
        struct.pack_into('<II', data, 0x4c, self.state.equipment.definition, NONE)
        return bytes(data)


def ordered_weapons(state):
    order = ([state.selected] if state.selected >= 0 else []) + [i for i in range(4) if i != state.selected]
    weapons = [state.weapons[i] for i in order if state.weapons[i].definition != NONE]
    return tuple(weapons + [Weapon()] * (4-len(weapons)))


def recover_loadout(session, client, deadline, handle, state):
    """Recreate changed items, then map saved scalar state to the engine's slots."""
    current = inventory(session, client, deadline, handle)
    if current is None or current.definition != state.definition: raise ValueError('Recovered actor changed before loadout restoration')
    expected = tuple(w.definition for w in state.weapons)
    actual = tuple(w.definition for w in current.weapons)
    rebuilt = (expected != actual or state.equipment.definition != current.equipment.definition
               or state.selected != current.selected)
    missing = False
    if rebuilt:
        if not request(session, client, deadline, 17, handle, Loadout(state)):
            return state, 'Saved loadout is no longer available; kept the replacement loadout.'
        current = inventory(session, client, deadline, handle)
        if current is None: raise ValueError('Recovered actor disappeared while restoring its loadout')
        # Native pickup chooses free slots. Match duplicate definitions in the
        # same order they were created, never assign one item's ammo to another.
        pending = [w for w in ordered_weapons(state) if w.definition != NONE]
        weapons = []
        for item in current.weapons:
            match = next((i for i, w in enumerate(pending) if w.definition == item.definition), None)
            if match is None:
                weapons.append(Weapon())
                missing |= item.definition != NONE
            else: weapons.append(pending.pop(match))
        missing |= bool(pending) or current.equipment.definition != state.equipment.definition
        state = replace(state, weapons=tuple(weapons), selected=current.selected)
    notice = 'The engine could not recreate every saved inventory item.' if missing else ''
    return state, notice


def restore_vitality(session, client, deadline, handle, state):
    if state.vitality is None: return True
    return request(session, client, deadline, 18, handle, state)


def restore_actions(session, client, deadline, handle, state):
    if not state.actions_known or not supports_actions(session): return ''
    skipped = request(session, client, deadline, 19, handle, state)
    if skipped is None: raise ValueError('Recovered actor changed before its active actions could be restored')
    notices = []
    if skipped & 15: notices.append('A saved reload could not resume on its replacement weapon.')
    if skipped & 16: notices.append('The engine could not reactivate the saved equipment effect.')
    if skipped & 32: notices.append('The saved equipment uses an unsupported effect or spawned-object type; activate it again manually.')
    if skipped & 64: notices.append('The deployed equipment expired while its actor was absent.')
    if skipped & 128: notices.append('A deployed equipment object could not be recovered safely.')
    if state.spawned is not None and state.spawned.kind and getattr(session.process, 'mantini_pose_version', 0) < 8:
        notices.append('Relaunch TagTest through updated Foundry to recover spawned equipment objects.')
    return ' '.join(notices)


def emit(c, base, memory):
    """Append engine-thread operations; RBX is the existing private mailbox."""
    # Verified layout evidence: d78c90 (unit weapon slots), d771b0 (equipment),
    # e23500 (grenades), df3f40 (magazines), dee760 (weapon depletion), dfb9c0
    # (charges used), dfc190/dfc3d8 (equipment energy and recharge countdown).
    # e12770 reads seconds/duration; e032d0 seeks the current animation without
    # replacing its loop flag. d511e0 restores its playback rate.
    # e23c80/e23cb9 verify maximum vitality fields; da5620/da56a0 read
    # normalized damage sections. d66c70/d66f90 are the native starting-loadout
    # path used by unit_add_equipment, including item creation and pickup.
    def b(code): c.emit(bytes.fromhex(code))
    def branch(code, label): c.jump(bytes.fromhex(code), label)
    def lookup(mask):
        b('8b 8b 84 01 00 00'); c.emit(b'\xba'+struct.pack('<I', mask)); c.call(base+0xd54f20)
        b('48 85 c0'); branch('0f 84', 'miss')

    c.label('actor_state')
    lookup(0x1003)
    b('83 7b 0c 13'); branch('0f 84', 'actions_restore')
    b('83 7b 0c 11'); branch('0f 84', 'loadout_restore')
    b('83 7b 0c 12'); branch('0f 84', 'vitality_restore')
    b('48 89 44 24 20 83 7b 0c 0f'); branch('0f 83', 'animation_state')
    # Exact object definition guard before any inventory writes.
    b('8b 10 83 7b 0c 0e'); branch('0f 85', 'inventory_read_header')
    b('3b 93 00 02 00 00'); branch('0f 85', 'miss')
    b('0f b7 93 04 02 00 00 66 89 90 7e 03 00 00'); branch('e9', 'inventory_slots')
    c.label('inventory_read_header')
    b('89 93 00 02 00 00 0f b7 90 7e 03 00 00 66 89 93 04 02 00 00')
    # Read current weapon selection and maximum vitality from the unit, but
    # current fractions through the engine's damage-section accessors.
    b('8a 90 4a 03 00 00 88 93 06 02 00 00 c6 83 07 02 00 00 03')
    b('48 8b 90 0c 01 00 00 48 89 93 b0 02 00 00')
    b('8b 8b 84 01 00 00'); c.call(base+0xda5620)
    b('0f 57 c9 0f 2f c1'); branch('0f 86', 'miss')  # Keep last living checkpoint.
    b('f3 0f 11 83 b8 02 00 00 8b 8b 84 01 00 00'); c.call(base+0xda56a0)
    b('f3 0f 11 83 bc 02 00 00')
    c.label('inventory_slots')
    # Slot and mismatch bitmask are private scratch, never live game pointers.
    b('c7 83 a0 02 00 00 00 00 00 00 c7 83 a4 02 00 00 00 00 00 00')
    c.label('inventory_slot')
    b('8b 93 a0 02 00 00 48 8b 44 24 20 8b 8c 90 50 03 00 00 89 4c 24 30 ba 04 00 00 00')
    c.call(base+0xd54f20)
    # R10 points only into the mailbox and is recomputed after engine calls.
    def slot(): b('44 8b 93 a0 02 00 00 41 c1 e2 05 4e 8d 94 13 10 02 00 00')
    slot()
    b('48 85 c0'); branch('0f 84', 'inventory_empty')
    b('8b 90 b4 01 00 00 3b 93 84 01 00 00'); branch('0f 85', 'inventory_empty')
    b('48 89 44 24 28 8b 10 83 7b 0c 0e'); branch('0f 85', 'weapon_read')
    b('41 3b 12'); branch('0f 85', 'inventory_mismatch')
    branch('e9', 'weapon_definition')
    c.label('weapon_read')
    b('41 89 12 8b 90 e4 01 00 00 41 89 52 08 8b 10')
    c.label('weapon_definition')
    b('b9 70 61 65 77'); c.call(base+0xee120)
    slot()
    b('8b 80 f0 03 00 00 83 f8 02'); branch('0f 87', 'miss')
    b('83 7b 0c 0e'); branch('0f 85', 'weapon_count_read')
    b('41 3b 42 04'); branch('0f 85', 'inventory_mismatch')
    # No barrel/reload/controller state is transplanted; only age and magazines.
    b('48 8b 54 24 28 41 8b 4a 08 89 8a e4 01 00 00'); branch('e9', 'weapon_magazines')
    c.label('weapon_count_read')
    b('41 89 42 04')
    c.label('weapon_magazines')
    # Unrolled two bounded native magazine setters preserve engine capacity rules.
    for i in range(2):
        label=f'magazine_done_{i}'
        slot()
        c.emit(bytes.fromhex('41 83 7a 04')+bytes([i])); branch('0f 86', label)
        b('83 7b 0c 0e'); branch('0f 85', f'magazine_read_{i}')
        b('8b 4c 24 30'); c.emit(b'\xba'+struct.pack('<I',i))
        c.emit(bytes.fromhex('45 0f b7 42')+bytes([12+i*4]))
        c.emit(bytes.fromhex('45 0f b7 4a')+bytes([14+i*4])); b('45 03 c8')
        c.call(base+0xdf3f40); branch('e9',label)
        c.label(f'magazine_read_{i}')
        b('48 8b 54 24 28')
        for source,target in ((0x2ca+i*0x1a,12+i*4),(0x2c6+i*0x1a,14+i*4)):
            c.emit(bytes.fromhex('0f b7 82')+struct.pack('<I',source))
            c.emit(bytes.fromhex('66 41 89 42')+bytes([target]))
        from mantini_core.mantini_action_state import read_reload
        read_reload(c, i)
        c.label(label)
    branch('e9', 'inventory_next')
    c.label('inventory_empty')
    b('83 7b 0c 0e'); branch('0f 84', 'inventory_empty_restore')
    b('41 c7 02 ff ff ff ff'); branch('e9', 'inventory_next')
    c.label('inventory_empty_restore')
    b('41 83 3a ff'); branch('0f 84', 'inventory_next')
    c.label('inventory_mismatch')
    b('8b 8b a0 02 00 00 b8 01 00 00 00 d3 e0 09 83 a4 02 00 00')
    c.label('inventory_next')
    b('ff 83 a0 02 00 00 83 bb a0 02 00 00 04'); branch('0f 82', 'inventory_slot')
    b('48 8b 44 24 20 8b 88 74 03 00 00 ba 08 00 00 00'); c.call(base+0xd54f20)
    b('48 85 c0'); branch('0f 84', 'equipment_empty')
    b('8b 90 b4 01 00 00 3b 93 84 01 00 00'); branch('0f 85', 'equipment_empty')
    b('8b 10 83 7b 0c 0e'); branch('0f 84', 'equipment_restore')
    b('89 93 90 02 00 00 8b 90 ec 01 00 00 89 93 94 02 00 00')
    b('0f b6 90 c6 01 00 00 89 93 98 02 00 00 8b 90 dc 01 00 00 89 93 9c 02 00 00')
    from mantini_core.mantini_action_state import read_equipment, emit as emit_actions
    read_equipment(c, base)
    from mantini_core.mantini_spawn_state import read as read_spawned
    read_spawned(c, base)
    branch('e9', 'object_read')
    c.label('equipment_restore')
    b('3b 93 90 02 00 00'); branch('0f 85', 'equipment_mismatch')
    b('8b 93 94 02 00 00 89 90 ec 01 00 00 8b 93 98 02 00 00 88 90 c6 01 00 00')
    b('8b 93 9c 02 00 00 89 90 dc 01 00 00'); branch('e9', 'object_read')
    c.label('equipment_empty')
    b('83 7b 0c 0e'); branch('0f 84', 'equipment_empty_restore')
    b('c7 83 90 02 00 00 ff ff ff ff'); branch('e9', 'object_read')
    c.label('equipment_empty_restore')
    b('83 bb 90 02 00 00 ff'); branch('0f 84', 'object_read')
    c.label('equipment_mismatch')
    b('83 8b a4 02 00 00 10'); branch('e9', 'object_read')

    c.label('animation_state')
    b('66 83 b8 8e 01 00 00 ff'); branch('0f 84', 'miss')
    b('8b 8b 84 01 00 00'); c.call(base+0xe12c60)
    b('3d e8 00 00 00'); branch('0f 85', 'miss')
    b('48 8b 44 24 20 48 8d 90 8c 01 00 00 8b 8b 84 01 00 00'); c.call(base+0xd49690)
    b('8b 10 0f bf 48 0a 83 7b 0c 10'); branch('0f 84', 'animation_seek')
    b('89 93 00 02 00 00 89 8b 04 02 00 00 8b 40 20 89 83 10 02 00 00')
    b('8b 8b 84 01 00 00 48 8d 93 0c 02 00 00'); c.call(base+0xe12770)
    b('f3 0f 11 83 08 02 00 00'); branch('e9', 'object_read')
    c.label('animation_seek')
    b('3b 93 00 02 00 00'); branch('0f 85', 'miss')
    b('3b 8b 04 02 00 00'); branch('0f 85', 'miss')
    b('8b 8b 84 01 00 00 f3 0f 10 8b 08 02 00 00 45 33 c0'); c.call(base+0xe032d0)
    b('84 c0'); branch('0f 84', 'miss')
    b('8b 8b 84 01 00 00 f3 0f 10 8b 10 02 00 00'); c.call(base+0xd511e0)
    branch('e9', 'object_read')

    c.label('vitality_restore')
    b('8b 10 3b 93 00 02 00 00'); branch('0f 85', 'miss')
    c.call(base+0x1b6700)
    b('8b 8b 84 01 00 00 f3 0f 10 8b b0 02 00 00 f3 0f 10 93 b4 02 00 00')
    c.call(base+0xe23e80)  # Native maximum-vitality setter.
    b('8b 8b 84 01 00 00 f3 0f 10 8b b8 02 00 00 45 33 c0'); c.call(base+0xddf6d0)
    b('8b 8b 84 01 00 00 f3 0f 10 8b bc 02 00 00'); c.call(base+0xddf940)
    c.call(base+0x1b67f0)
    branch('e9', 'object_read')
    emit_actions(c, base, memory)

    c.label('loadout_restore')
    b('8b 10 3b 93 00 02 00 00'); branch('0f 85', 'miss')
    b('c7 83 a0 02 00 00 00 00 00 00')
    c.label('loadout_validate')
    b('8b 83 a0 02 00 00 8b 94 83 04 02 00 00 83 fa ff'); branch('0f 84', 'loadout_next')
    # Nullable, salted tag lookup before the inventory reset. Reject unloaded
    # definitions and wrong groups before calling native starting equipment.
    c.rip(bytes.fromhex('48 8b 0d'), base+0x3f45c20)
    b('48 85 c9'); branch('0f 84', 'miss')
    b('80 79 31 00'); branch('0f 84', 'miss')
    b('0f b7 c2 3b 41 2c'); branch('0f 83', 'miss')
    b('8b c2 c1 e8 10 85 c0'); branch('0f 84', 'miss')
    c.call(base+0x84790)
    b('48 85 c0'); branch('0f 84', 'miss')
    b('f6 40 1c 98'); branch('0f 85', 'miss')
    b('b9 70 61 65 77 83 bb a0 02 00 00 04'); branch('0f 85', 'loadout_group')
    b('b9 70 69 71 65')
    c.label('loadout_group')
    b('39 48 10'); branch('0f 85', 'miss')
    c.label('loadout_next')
    b('ff 83 a0 02 00 00 83 bb a0 02 00 00 05'); branch('0f 82', 'loadout_validate')
    # The console evaluator normally owns this physics-write scope. Our private
    # dispatch must acquire it too before destroying or creating equipment.
    c.call(base+0x1b6700)
    b('8b 8b 84 01 00 00 ba 01 00 00 00 45 33 c0 4c 8d 8b 20 02 00 00')
    c.call(base+0xd66c70)
    b('8b 8b 84 01 00 00 33 d2 45 33 c0 4c 8d 8b 58 02 00 00')
    c.call(base+0xd66f90)
    c.call(base+0x1b67f0)
    branch('e9', 'object_read')
