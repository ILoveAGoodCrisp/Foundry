"""Engine transitions for recovered reloads and attached equipment effects.

Magazine countdowns are scalar state. Effects/controllers are created afresh;
Supported spawned objects are reconciled separately from activation effects.
All addresses/layouts below belong to the hash-verified Reach TagTest build.
"""
import struct

# Equipment definition blocks at 0x28c, stride 12 (d8b580): tracker noise,
# invincibility/armour lock, player/AI trait fields, jet pack and sprint.
SELF_EFFECTS = sum(1 << i for i in (3, 5, 8, 9, 17, 22))
FOLLOWERS = 0x5400  # 32 (actor/vehicle) slots, each (child, parent, map, pad, map address).
FOLLOWER_COUNT = 32
PARENT_CHECK = 0xdfbd21


def register_attachment(c, memory):
    """Record only a successfully placed, explicitly owned preview attachment."""
    c.emit(bytes.fromhex('83 7b 0c 07')); c.jump(bytes.fromhex('0f 85'), 'attachment_registered')
    c.emit(bytes.fromhex('8b 8b 80 01 00 00 83 f9 20'))
    c.jump(bytes.fromhex('0f 83'), 'attachment_registered')
    c.emit(bytes.fromhex('6b c9 18'))
    c.rip(bytes.fromhex('4c 8d 15'), memory+FOLLOWERS)
    c.emit(bytes.fromhex('49 03 ca 8b 83 84 01 00 00 89 01 8b 83 c0 01 00 00 89 41 04'))
    c.emit(bytes.fromhex('8b 43 10 89 41 08 48 8b 43 18 48 89 41 10'))
    c.label('attachment_registered')


def attachment_guard(base, address, memory):
    """Reach's vehicle restriction must distinguish our attachments from seats.

    This branch has the original function's stack frame; installation chains its
    unwind metadata. No calls or stack changes, and only volatile registers are
    modified. EDI is the validated owner handle and RAX its unit datum.
    """
    from foundry_runtime.reach_remote_patch import _Code
    c = _Code(address)
    c.emit(bytes.fromhex('44 8b 58 14 41 83 fb ff'))
    c.jump(bytes.fromhex('0f 84'), 'allowed')
    # e2379c: a real seat remains forbidden, even in a registered parent object.
    c.emit(bytes.fromhex('66 83 b8 36 03 00 00 ff'))
    c.jump(bytes.fromhex('0f 85'), 'blocked')
    c.rip(bytes.fromhex('44 8b 05'), base+0x1e04bf8)
    c.rip(bytes.fromhex('4c 8b 0d'), base+0x3d85130)
    c.rip(bytes.fromhex('4c 8d 15'), memory+FOLLOWERS)
    c.emit(bytes.fromhex('b9 20 00 00 00'))
    c.label('slot')
    for code in ('41 3b 3a', '45 3b 5a 04', '45 3b 42 08', '4d 3b 4a 10'):
        c.emit(bytes.fromhex(code)); c.jump(bytes.fromhex('0f 85'), 'next')
    c.jump(b'\xe9', 'allowed')
    c.label('next')
    c.emit(bytes.fromhex('49 83 c2 18 ff c9')); c.jump(bytes.fromhex('0f 85'), 'slot')
    c.label('blocked'); c.rip(b'\xe9', base+0xdfbd2b)
    c.label('allowed'); c.emit(bytes.fromhex('b0 01')); c.rip(b'\xe9', base+0xdfbd32)
    return c.finish()


def reload_pointer(c, magazine):
    c.emit(bytes.fromhex('8b 8b a0 02 00 00 c1 e1 05 4c 8d 94 0b') + struct.pack('<I', 0x2d0+magazine*16))


def read_reload(c, magazine):
    """RDX is a validated weapon; snapshot the seven scalar magazine fields."""
    reload_pointer(c, magazine)
    for source, target, load, store in (
        (0x2c0, 0, '8b 82', '41 89 42'),        # stage / remaining ticks
        (0x2d0, 4, '48 8b 82', '49 89 42'),    # transfer, original transfer, notification, firing delay
        (0x2d8, 12, '0f b7 82', '66 41 89 42'), # recent-reload cooldown
    ):
        c.emit(bytes.fromhex(load)+struct.pack('<I', source+magazine*26))
        c.emit(bytes.fromhex(store)+bytes([target]))


def type_mask(c, prefix):
    """RAX's definition pointer -> EDX bitset, using only volatile registers."""
    c.emit(bytes.fromhex('33 d2 45 33 c0 41 b9 01 00 00 00 48 8d 88 8c 02 00 00'))
    c.label(prefix+'_type')
    c.emit(bytes.fromhex('83 39 00')); c.jump(bytes.fromhex('0f 84'), prefix+'_type_next')
    c.emit(bytes.fromhex('44 09 ca'))
    c.label(prefix+'_type_next')
    c.emit(bytes.fromhex('48 83 c1 0c 41 d1 e1 41 ff c0 41 83 f8 17'))
    c.jump(bytes.fromhex('0f 82'), prefix+'_type')


def read_equipment(c, base):
    """RAX is validated owned equipment. Read its scalar activation state."""
    c.emit(bytes.fromhex('48 89 44 24 28 8b 10 b9 70 69 71 65')); c.call(base+0xee120)
    type_mask(c, 'equipment_read')
    c.emit(bytes.fromhex('89 93 58 03 00 00 48 8b 44 24 28 83 b8 d8 01 00 00 ff'))
    c.jump(bytes.fromhex('0f 84'), 'equipment_read_done')
    c.call(base+0xbd7b0)
    c.emit(bytes.fromhex('48 8b 54 24 28 2b 82 d8 01 00 00 33 c9 85 c0 0f 48 c1'))
    c.emit(bytes.fromhex('89 83 54 03 00 00 c7 83 50 03 00 00 01 00 00 00'))
    c.emit(bytes.fromhex('48 8b 44 24 20 0f b6 80 d9 01 00 00 83 e0 01 89 83 5c 03 00 00'))
    c.label('equipment_read_done')


def emit(c, base, memory):
    def b(code): c.emit(bytes.fromhex(code))
    def branch(code, label): c.jump(bytes.fromhex(code), label)
    def weapon_record(): b('8b 8b a0 02 00 00 c1 e1 05 4c 8d 94 0b 10 02 00 00')

    c.label('attachment_release')
    c.rip(bytes.fromhex('4c 8d 15'), memory+FOLLOWERS)
    b('b9 20 00 00 00 8b 83 84 01 00 00')
    c.label('attachment_release_slot')
    b('41 3b 02'); branch('0f 85', 'attachment_release_next')
    b('41 c7 02 ff ff ff ff')
    c.label('attachment_release_next')
    b('49 83 c2 18 ff c9'); branch('0f 85', 'attachment_release_slot')
    b('b8 08 00 00 00'); branch('e9', 'publish')

    c.label('actions_restore')
    b('8b 10 3b 93 00 02 00 00'); branch('0f 85', 'miss')
    b('48 89 44 24 20 c7 83 a4 02 00 00 00 00 00 00 c7 83 a0 02 00 00 00 00 00 00')
    c.call(base+0x1b6700)  # Same physics-write scope as native console evaluation.
    c.label('action_weapon')
    weapon_record()
    b('41 83 3a ff'); branch('0f 84', 'action_weapon_next')
    b('8b 8b a0 02 00 00 48 8b 44 24 20 8b 8c 88 50 03 00 00 89 4c 24 30 ba 04 00 00 00')
    c.call(base+0xd54f20)
    b('48 85 c0'); branch('0f 84', 'action_weapon_miss')
    b('8b 90 b4 01 00 00 3b 93 84 01 00 00'); branch('0f 85', 'action_weapon_miss')
    b('48 89 44 24 28 8b 10'); weapon_record()
    b('41 3b 12'); branch('0f 85', 'action_weapon_miss')
    b('b9 70 61 65 77'); c.call(base+0xee120)
    weapon_record()
    b('8b 80 f0 03 00 00 41 3b 42 04'); branch('0f 85', 'action_weapon_miss')
    b('83 f8 02'); branch('0f 87', 'action_weapon_miss')
    for magazine in range(2):
        weapon_record()
        c.emit(bytes.fromhex('41 83 7a 04')+bytes([magazine])); branch('0f 86', f'action_magazine_done_{magazine}')
        reload_pointer(c, magazine)
        b('45 0f bf 02')
        b('8b 4c 24 30'); c.emit(b'\xba'+struct.pack('<I',magazine))
        c.call(base+0xdf1670)  # Rebuild the reload stage and its engine animation notifications.
        reload_pointer(c, magazine)
        b('48 8b 54 24 28')
        # Keep the sampled transfer marker, including -1 after ammo insertion,
        # so resuming after the insertion point cannot grant ammunition twice.
        for target, source, load, store in (
            (0x2c0, 0, '41 8b 42', '89 82'),
            (0x2d0, 4, '49 8b 42', '48 89 82'),
            (0x2d8, 12, '41 0f b7 42', '66 89 82'),
        ):
            c.emit(bytes.fromhex(load)+bytes([source]))
            c.emit(bytes.fromhex(store)+struct.pack('<I',target+magazine*26))
        c.label(f'action_magazine_done_{magazine}')
    # A weapon can be dormant after pickup. Let the regular weapon updater
    # advance the restored timers, even when the owning AI is braindead.
    b('8b 4c 24 30'); c.call(base+0xd561c0)
    branch('e9', 'action_weapon_next')
    c.label('action_weapon_miss')
    b('8b 8b a0 02 00 00 b8 01 00 00 00 d3 e0 09 83 a4 02 00 00')
    c.label('action_weapon_next')
    b('ff 83 a0 02 00 00 83 bb a0 02 00 00 04'); branch('0f 82', 'action_weapon')
    b('83 bb 60 03 00 00 00'); branch('0f 85', 'action_equipment_lookup')
    b('83 bb 50 03 00 00 00'); branch('0f 84', 'actions_done')
    c.label('action_equipment_lookup')
    b('48 8b 44 24 20 8b 88 74 03 00 00 89 4c 24 30 ba 08 00 00 00')
    c.call(base+0xd54f20)
    b('48 85 c0'); branch('0f 84', 'action_equipment_miss')
    b('8b 90 b4 01 00 00 3b 93 84 01 00 00'); branch('0f 85', 'action_equipment_miss')
    b('8b 10 3b 93 90 02 00 00'); branch('0f 85', 'action_equipment_miss')
    b('48 89 44 24 28 b9 70 69 71 65'); c.call(base+0xee120)
    type_mask(c, 'equipment_restore')
    b('3b 93 58 03 00 00'); branch('0f 85', 'action_equipment_unsupported')
    b('83 bb 60 03 00 00 00'); branch('0f 85', 'spawn_restore')
    b('85 d2'); branch('0f 84', 'action_equipment_unsupported')
    c.emit(b'\xf7\xc2'+struct.pack('<I', (~SELF_EFFECTS)&0xffffffff))
    branch('0f 85', 'action_equipment_unsupported')
    b('48 8b 44 24 28 83 b8 d8 01 00 00 ff'); branch('0f 85', 'action_equipment_elapsed')
    # Starting costs/charge availability are paid by the original actor already.
    # Temporarily allow activation, then put back the saved counters on success
    # or failure. Never transplant effect, child-object or controller handles.
    b('c7 80 ec 01 00 00 00 00 80 3f 8b 93 98 02 00 00 85 d2')
    branch('0f 84', 'action_equipment_charge')
    b('ff ca')
    c.label('action_equipment_charge')
    b('88 90 c6 01 00 00 8b 4c 24 30'); c.call(base+0xdf9240)
    b('84 c0'); branch('0f 84', 'action_equipment_failed')
    b('48 8b 44 24 28 83 b8 d8 01 00 00 ff'); branch('0f 84', 'action_equipment_failed')
    c.label('action_equipment_elapsed')
    c.call(base+0xbd7b0)
    b('2b 83 54 03 00 00 48 8b 54 24 28 89 82 d8 01 00 00 83 ba 08 02 00 00 ff')
    branch('0f 84', 'action_equipment_input')
    b('89 82 08 02 00 00')
    c.label('action_equipment_input')
    # unit_update deactivates equipment immediately if its use bit is absent.
    # Carry only that sampled bit into the replacement; subsequent AI/player
    # input still owns it. No task, attack, movement or other control is replayed.
    b('48 8b 54 24 20 80 a2 d9 01 00 00 fe 8b 83 5c 03 00 00 08 82 d9 01 00 00')
    branch('e9', 'action_equipment_counters')
    c.label('action_equipment_failed')
    b('83 8b a4 02 00 00 10')
    c.label('action_equipment_counters')
    b('48 8b 44 24 28 8b 93 94 02 00 00 89 90 ec 01 00 00')
    b('8b 93 98 02 00 00 88 90 c6 01 00 00 8b 93 9c 02 00 00 89 90 dc 01 00 00')
    b('8b 4c 24 30'); c.call(base+0xd561c0)
    branch('e9', 'actions_done')
    c.label('action_equipment_miss')
    b('83 8b a4 02 00 00 10'); branch('e9', 'actions_done')
    c.label('action_equipment_unsupported')
    b('83 8b a4 02 00 00 20')
    c.label('actions_done')
    c.call(base+0x1b67f0)
    branch('e9', 'object_read')
    from mantini_core.mantini_spawn_state import emit as emit_spawned
    emit_spawned(c, base)
