"""Same-map hologram/deployable recovery for the verified Reach executable.

Only the equipment's own salted child reference is followed. Living children
are rebound, never cloned or rewound. Missing children use native constructors;
effect/controller pointers and arbitrary object memory are never transplanted.
"""
from dataclasses import dataclass
import math
import struct

from mantini_core.mantini_action_state import type_mask

HOLOGRAM = 1 << 18
SPAWNER = 1 << 1
# Deployed equipment with scalar lifetime/energy and native-created visuals.
# Projectile, weapon, unit and recursively spawning children are excluded.
DEPLOYED = (1 << 2) | (1 << 6) | (1 << 11)


@dataclass(frozen=True)
class Spawned:
    kind: int = 0  # absent, hologram, deployed equipment, unsupported child
    handle: int = 0
    definition: int = 0
    owner: int = 0
    pose: tuple = (0.,) * 9
    remaining: int = -1
    elapsed: int = 0
    shimmer: float = 0.
    target: tuple = (0.,) * 3
    energy: float = 0.
    used: int = 0
    recharge: int = 0
    active: int = 0
    age: int = 0
    trigger: int = 0
    health: float = 0.
    shield: float = 0.
    type_mask: int = 0
    tick: int = 0
    maximum_health: float = 0.
    maximum_shield: float = 0.

    def encode(self):
        if self.kind not in range(4): raise ValueError('Invalid equipment child kind')
        data = bytearray(0xa0)
        if not self.kind: return bytes(data)
        if (len(self.pose) != 9 or len(self.target) != 3
                or not all(math.isfinite(n) for n in (*self.pose, *self.target, self.shimmer,
                    self.energy, self.health, self.shield, self.maximum_health, self.maximum_shield))
                or not -1 <= self.remaining <= 0x7fffffff or not 0 <= self.elapsed <= 0x7fffffff
                or not 0 <= self.age <= 0x7fffffff or not 0 <= self.recharge <= 0x7fffffff
                or not 0 <= self.energy <= 1 or not 0 <= self.used <= 255 or not 0 <= self.trigger <= 255
                or self.active not in (0, 1) or not 0 <= self.type_mask < 1 << 23):
            raise ValueError('Invalid spawned equipment checkpoint')
        if self.kind in (1, 2) and (not 0 <= self.handle < 0xffffffff or not 0 <= self.definition < 0xffffffff
                or not 0 <= self.owner < 0xffffffff or not 0 < self.maximum_health <= 1e9
                or not 0 <= self.maximum_shield <= 1e9 or not 0 < self.health <= 1000
                or not 0 <= self.shield <= 1000):
            raise ValueError('Invalid spawned equipment identity or vitality')
        struct.pack_into('<4I9fiif3ff5I', data, 0, self.kind, self.handle, self.definition,
                         self.owner, *self.pose, self.remaining, self.elapsed, self.shimmer,
                         *self.target, self.energy, self.used, self.recharge, self.active, self.age, self.trigger)
        struct.pack_into('<ffIIff', data, 0x68, self.health, self.shield, self.type_mask, self.tick,
                         self.maximum_health, self.maximum_shield)
        return bytes(data)

    @classmethod
    def decode(cls, data):
        kind = struct.unpack_from('<I', data)[0]
        if not kind: return cls()
        v = struct.unpack_from('<4I9fiif3ff5I', data)
        result = cls(*v[:4], tuple(v[4:13]), *v[13:16], tuple(v[16:19]), *v[19:],
                     *struct.unpack_from('<ffIIff', data, 0x68))
        result.encode()
        return result


def read(c, base):
    """Snapshot the single native child slot, including after parent deactivation."""
    def b(code): c.emit(bytes.fromhex(code))
    def j(code, label): c.jump(bytes.fromhex(code), label)
    b('48 8b 44 24 28 81 bb 58 03 00 00 00 00 04 00')
    j('0f 84', 'spawn_read_hologram')
    b('83 bb 58 03 00 00 02'); j('0f 85', 'spawn_read_done')
    b('8b 88 00 02 00 00 c7 83 60 03 00 00 02 00 00 00'); j('e9', 'spawn_read_lookup')
    c.label('spawn_read_hologram')
    b('8b 88 f8 01 00 00 c7 83 60 03 00 00 01 00 00 00')
    c.label('spawn_read_lookup')
    b('89 8b 64 03 00 00 ba ff ff ff ff'); c.call(base+0xd54f20)
    b('48 85 c0'); j('0f 84', 'spawn_read_absent')
    b('83 78 14 ff'); j('0f 85', 'spawn_read_absent')
    b('f6 80 38 01 00 00 04'); j('0f 85', 'spawn_read_absent')
    b('48 89 83 00 01 00 00 8b 10 89 93 68 03 00 00')
    b('8b 93 84 01 00 00 89 93 6c 03 00 00 c7 83 94 03 00 00 ff ff ff ff')
    b('83 bb 60 03 00 00 01'); j('0f 85', 'spawn_read_deployed')
    b('80 b8 8e 00 00 00 00'); j('0f 85', 'spawn_read_unsupported')
    b('f7 80 c4 01 00 00 00 00 00 08'); j('0f 84', 'spawn_read_absent')
    b('3b 90 84 09 00 00'); j('0f 85', 'spawn_read_absent')
    for src, dst in ((0x98c,0x394),(0x994,0x39c),(0x998,0x3a0),(0x99c,0x3a4),(0x9a0,0x3a8)):
        c.emit(b'\x8b\x90'+struct.pack('<I',src)+b'\x89\x93'+struct.pack('<I',dst))
    j('e9', 'spawn_read_pose')
    c.label('spawn_read_deployed')
    b('80 b8 8e 00 00 00 03'); j('0f 85', 'spawn_read_unsupported')
    b('83 b8 b4 01 00 00 ff'); j('0f 85', 'spawn_read_absent')
    b('8b 10 b9 70 69 71 65'); c.call(base+0xee120)
    type_mask(c, 'spawn_child_read')
    b('89 93 d0 03 00 00')
    c.emit(b'\xf7\xc2'+struct.pack('<I', (~DEPLOYED)&0xffffffff)); j('0f 85', 'spawn_read_unsupported')
    b('48 8b 83 00 01 00 00')
    for src, dst in ((0x1ec,0x3ac),(0x1dc,0x3b4)):
        c.emit(b'\x8b\x90'+struct.pack('<I',src)+b'\x89\x93'+struct.pack('<I',dst))
    b('0f b6 90 c6 01 00 00 89 93 b0 03 00 00 0f b6 90 c7 01 00 00 89 93 c0 03 00 00')
    c.label('spawn_read_pose')
    for i in range(9):
        c.emit(b'\x8b\x50'+bytes([0x44+i*4])+b'\x89\x93'+struct.pack('<I',0x370+i*4))
    b('48 8b 90 0c 01 00 00 48 89 93 d8 03 00 00')
    b('8b 8b 64 03 00 00'); c.call(base+0xda5620)
    b('0f 57 c9 0f 2f c1'); j('0f 86', 'spawn_read_absent')
    b('f3 0f 11 83 c8 03 00 00 8b 8b 64 03 00 00'); c.call(base+0xda56a0)
    b('f3 0f 11 83 cc 03 00 00'); c.call(base+0xbd7b0)
    b('89 83 d4 03 00 00 48 8b 93 00 01 00 00 83 bb 60 03 00 00 01')
    j('0f 85', 'spawn_read_clocks')
    b('2b 82 88 09 00 00 89 83 98 03 00 00'); j('e9', 'spawn_read_done')
    c.label('spawn_read_clocks')
    b('8b c8 2b 8a d4 01 00 00 89 8b bc 03 00 00 83 ba d8 01 00 00 ff')
    j('0f 84', 'spawn_read_done')
    b('2b 82 d8 01 00 00 89 83 98 03 00 00 c7 83 b8 03 00 00 01 00 00 00')
    # A proximity-mine block supplies the deployed shield's finite lifetime.
    b('f7 83 d0 03 00 00 04 00 00 00'); j('0f 84', 'spawn_read_done')
    b('8b 8b 68 03 00 00'); c.call(base+0xd8b840)
    b('48 85 c0'); j('0f 84', 'spawn_read_done')
    b('f3 0f 10 40 24 0f 57 c9 0f 2f c1'); j('0f 86', 'spawn_read_done')
    c.call(base+0xbd1f0)
    b('2b 83 98 03 00 00 33 c9 85 c0 0f 48 c1 89 83 94 03 00 00'); j('e9', 'spawn_read_done')
    c.label('spawn_read_unsupported')
    # No unsupported child data is interpreted as a recoverable layout.
    b('c7 83 60 03 00 00 03 00 00 00'); j('e9', 'spawn_read_done')
    c.label('spawn_read_absent')
    b('c7 83 60 03 00 00 00 00 00 00')
    c.label('spawn_read_done')


def emit(c, base):
    def b(code): c.emit(bytes.fromhex(code))
    def j(code, label): c.jump(bytes.fromhex(code), label)
    def child(): b('48 8b 83 00 01 00 00')
    def handle(): b('8b 8b 08 01 00 00')

    c.label('spawn_restore')
    b('80 bb 07 02 00 00 03'); j('0f 85', 'action_equipment_unsupported')
    b('83 bb 60 03 00 00 01'); j('0f 84', 'spawn_restore_holo')
    b('83 bb 60 03 00 00 02'); j('0f 85', 'action_equipment_unsupported')
    b('83 fa 02'); j('0f 85', 'action_equipment_unsupported')
    j('e9', 'spawn_restore_lookup')
    c.label('spawn_restore_holo')
    b('81 fa 00 00 04 00'); j('0f 85', 'action_equipment_unsupported')
    c.label('spawn_restore_lookup')
    b('8b 8b 64 03 00 00 89 8b 08 01 00 00 ba ff ff ff ff'); c.call(base+0xd54f20)
    b('48 85 c0'); j('0f 84', 'spawn_create')
    # A still-valid but dead/transferred child must not be resurrected or stolen.
    b('8b 10 3b 93 68 03 00 00'); j('0f 85', 'spawn_failed')
    b('83 78 14 ff'); j('0f 85', 'spawn_failed')
    b('f6 80 38 01 00 00 04'); j('0f 85', 'spawn_expired')
    b('48 89 83 00 01 00 00 83 bb 60 03 00 00 01'); j('0f 85', 'spawn_existing_deployed')
    b('80 b8 8e 00 00 00 00'); j('0f 85', 'spawn_failed')
    b('f7 80 c4 01 00 00 00 00 00 08'); j('0f 84', 'spawn_failed')
    b('8b 90 84 09 00 00 3b 93 6c 03 00 00'); j('0f 85', 'spawn_failed')
    j('e9', 'spawn_existing_slot')
    c.label('spawn_existing_deployed')
    b('80 b8 8e 00 00 00 03'); j('0f 85', 'spawn_failed')
    b('83 b8 b4 01 00 00 ff'); j('0f 85', 'spawn_failed')
    c.label('spawn_existing_slot')
    # The replacement may already have deployed something: never overwrite it.
    b('48 8b 44 24 28 8b 88 00 02 00 00 83 bb 60 03 00 00 01')
    j('0f 85', 'spawn_existing_slot_check')
    b('8b 88 f8 01 00 00')
    c.label('spawn_existing_slot_check')
    b('3b 8b 08 01 00 00'); j('0f 84', 'spawn_link')
    b('ba ff ff ff ff'); c.call(base+0xd54f20)
    b('48 85 c0'); j('0f 85', 'spawn_failed')
    j('e9', 'spawn_link')

    c.label('spawn_create')
    c.call(base+0xbd7b0)
    b('2b 83 d4 03 00 00 89 83 10 01 00 00'); j('0f 88', 'spawn_failed')
    b('83 bb 94 03 00 00 ff'); j('0f 84', 'spawn_create_slot')
    b('3b 83 94 03 00 00'); j('0f 83', 'spawn_expired')
    c.label('spawn_create_slot')
    b('48 8b 44 24 28 8b 88 00 02 00 00 83 bb 60 03 00 00 01')
    j('0f 85', 'spawn_create_slot_check')
    b('8b 88 f8 01 00 00')
    c.label('spawn_create_slot_check')
    b('ba ff ff ff ff'); c.call(base+0xd54f20)
    b('48 85 c0'); j('0f 85', 'spawn_failed')
    # Type-specific constructors rebuild appearance, effects and physics.
    b('8b 54 24 30 33 c9 83 bb 60 03 00 00 01'); j('0f 85', 'spawn_create_deployed')
    c.call(base+0xe64710)
    b('48 8b 44 24 28 8b 88 f8 01 00 00'); j('e9', 'spawn_created')
    c.label('spawn_create_deployed')
    c.call(base+0xe677a0)
    b('48 8b 44 24 28 8b 88 00 02 00 00')
    c.label('spawn_created')
    b('89 8b 08 01 00 00 ba ff ff ff ff'); c.call(base+0xd54f20)
    b('48 85 c0'); j('0f 84', 'spawn_failed')
    b('48 89 83 00 01 00 00 8b 10 3b 93 68 03 00 00'); j('0f 85', 'spawn_created_mismatch')
    b('83 bb 60 03 00 00 01'); j('0f 85', 'spawn_restore_deployed')
    b('80 b8 8e 00 00 00 00'); j('0f 85', 'spawn_created_mismatch')
    b('8b 93 94 03 00 00 2b 93 10 01 00 00 89 90 8c 09 00 00')
    b('8b 93 9c 03 00 00 89 90 94 09 00 00')
    for i in range(3):
        c.emit(b'\x8b\x93'+struct.pack('<I',0x3a0+4*i)+b'\x89\x90'+struct.pack('<I',0x998+4*i))
    c.call(base+0xbd7b0)
    b('2b 83 98 03 00 00 2b 83 10 01 00 00 48 8b 93 00 01 00 00 89 82 88 09 00 00')
    j('e9', 'spawn_restore_pose')
    c.label('spawn_restore_deployed')
    b('80 b8 8e 00 00 00 03'); j('0f 85', 'spawn_created_mismatch')
    b('8b 10 b9 70 69 71 65'); c.call(base+0xee120)
    type_mask(c, 'spawn_child_restore')
    b('3b 93 d0 03 00 00'); j('0f 85', 'spawn_created_mismatch')
    c.emit(b'\xf7\xc2'+struct.pack('<I', (~DEPLOYED)&0xffffffff)); j('0f 85', 'spawn_created_mismatch')
    b('83 bb b8 03 00 00 00'); j('0f 84', 'spawn_deployed_inactive')
    handle(); c.call(base+0xdf9520)
    c.call(base+0xbd7b0)
    b('2b 83 98 03 00 00 2b 83 10 01 00 00 48 8b 93 00 01 00 00 89 82 d8 01 00 00 89 82 08 02 00 00')
    j('e9', 'spawn_deployed_counters')
    c.label('spawn_deployed_inactive')
    handle(); b('33 d2'); c.call(base+0xdfa230)
    c.label('spawn_deployed_counters')
    child()
    for src, dst in ((0x3ac,0x1ec),(0x3b4,0x1dc)):
        c.emit(b'\x8b\x93'+struct.pack('<I',src)+b'\x89\x90'+struct.pack('<I',dst))
    b('8b 93 b0 03 00 00 88 90 c6 01 00 00 8b 93 c0 03 00 00 88 90 c7 01 00 00')
    c.call(base+0xbd7b0)
    b('2b 83 bc 03 00 00 2b 83 10 01 00 00 48 8b 93 00 01 00 00 89 82 d4 01 00 00')
    c.label('spawn_restore_pose')
    handle(); b('48 8d 93 70 03 00 00 4c 8d 83 7c 03 00 00 4c 8d 8b 88 03 00 00')
    c.call(base+0xd52600)
    handle(); b('f3 0f 10 8b d8 03 00 00 f3 0f 10 93 dc 03 00 00'); c.call(base+0xe23e80)
    handle(); b('f3 0f 10 8b c8 03 00 00 45 33 c0'); c.call(base+0xddf6d0)
    handle(); b('f3 0f 10 8b cc 03 00 00'); c.call(base+0xddf940)
    handle(); c.call(base+0xd561c0)
    c.label('spawn_link')
    b('48 8b 54 24 28 8b 8b 08 01 00 00 83 bb 60 03 00 00 01')
    j('0f 85', 'spawn_link_deployed')
    b('89 8a f8 01 00 00'); child()
    b('8b 8b 84 01 00 00 89 88 84 09 00 00'); j('e9', 'spawn_parent_clocks')
    c.label('spawn_link_deployed')
    b('89 8a 00 02 00 00')
    c.label('spawn_parent_clocks')
    b('83 bb 50 03 00 00 00'); j('0f 84', 'action_equipment_counters')
    # Mark activation without replaying its spawning/one-shot hook.
    b('8b 4c 24 30'); c.call(base+0xdf9520)
    j('e9', 'action_equipment_elapsed')
    c.label('spawn_created_mismatch')
    # Only the object just created in this request is eligible for cleanup.
    handle(); c.call(base+0xd44d50)
    c.label('spawn_failed')
    b('81 8b a4 02 00 00 80 00 00 00'); j('e9', 'action_equipment_counters')
    c.label('spawn_expired')
    b('83 8b a4 02 00 00 40'); j('e9', 'action_equipment_counters')
