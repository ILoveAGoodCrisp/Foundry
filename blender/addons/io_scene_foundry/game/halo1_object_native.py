"""Object-tag drops on the hash-verified H1 TagTest engine thread.

No remote threads, arbitrary object deletion or executable edits.
The private registry stores full salted datums, and is invalidated on map/time
reset. Requests carry map, connection and expiry guards; completion is never
replayed. Addresses are RVAs in halo1_remote_patch.SHA256 only.
"""
import struct

CODE, BOX, TAGS, TRACKS = 0x2000, 0x3000, 0x4000, 0x10c000
ALLOCATION = 0x11c000
MAX_TAGS, MAX_TRACKS, TAG_SIZE, TRACK_SIZE = 4096, 128, 264, 16
# Version 6 adds disk-tag drops through the stock recursive tag loader.
MAGIC = 0x364f424a
POSE_IN, POSE_OUT = 0x500, 0x540
IDENTITY = 0x600
OBSERVER = 0xa2cff8
STRUCTURE_BSP = 0x52b4e94
CLUSTERS = 0x134
GROUPS = {'bipd': 'biped', 'vehi': 'vehicle', 'weap': 'weapon', 'eqip': 'equipment',
          'scen': 'scenery', 'mach': 'device_machine', 'ctrl': 'device_control',
          'lifi': 'device_light_fixture', 'garb': 'garbage'}
GROUP_IDS = {int.from_bytes(k.encode('ascii'), 'big'): v for k, v in GROUPS.items()}
POSE_GROUP_IDS = {**GROUP_IDS, int.from_bytes(b'ssce', 'big'): 'sound_scenery'}
ERRORS = {4: 'No scenario is loaded', 5: 'The map or connection changed; refresh loaded tags',
          6: 'The tag or tracked object is no longer available; refresh the list',
          7: 'The dropped object list is full; delete an object before dropping another',
          8: 'The object contains a player; leave it before moving or deleting it',
          9: 'The object request expired; no object was created or changed',
          10: 'The game camera is not ready', 11: 'The game could not create this object',
          12: 'Use an unseated, unattached object or its parent vehicle',
          13: 'The Halo 1 scenario placement is ambiguous; sync was not applied',
          14: 'The scenario object is not currently present in the loaded game',
          15: 'Halo 1 could not load this object tag; check its dependencies in the game log'}


def code(base, memory):
    from .halo2_remote_patch import _X86
    c = _X86(memory + CODE)
    b, s, tracks, tags = memory + BOX, memory + 0x1000, memory + TRACKS, memory + TAGS
    placement, iterator = b + 0x300, b + 0x400
    def call(rva, *args):
        for arg in reversed(args): c.push(arg)
        c.call(base + rva)
        if args: c.emit(b'\x83\xc4' + bytes([len(args)*4]))
    def error(status):
        c.label('error' + str(status))
        c.integer(b, status)
        c.jump(b'\xe9', 'done')
    def imm(reg, value): c.emit(bytes([reg]) + struct.pack('<I', value))

    c.emit(bytes.fromhex('9c 60 fc'))
    c.absolute(b'\xff\x05', b + 44)  # Registry/snapshot sequence.
    c.absolute(b'\xa1', s + 0x48)
    c.absolute(b'\x3b\x05', b + 40)
    c.jump(b'\x0f\x84', 'context_ok')
    c.absolute(b'\xa3', b + 40)
    imm(0xbf, tracks)
    imm(0xb9, MAX_TRACKS * TRACK_SIZE // 4)
    c.emit(bytes.fromhex('31 c0 f3 ab'))
    c.integer(b + 52, 0)
    c.label('context_ok')
    c.absolute(b'\x83\x3d', b, b'\x01')
    c.jump(b'\x0f\x85', 'done')
    c.integer(b, 2)
    c.absolute(b'\xa1', s)
    c.absolute(b'\x3b\x05', b + 12)
    c.jump(b'\x0f\x85', 'error5')
    c.absolute(b'\x3b\x05', s + 4)
    c.jump(b'\x0f\x85', 'error5')
    c.emit(b'\x85\xc0')
    c.jump(b'\x0f\x89', 'error5')  # Disabled connection (high bit clear).
    c.absolute(b'\xa1', s + 0x48)
    c.absolute(b'\x3b\x05', b + 8)
    c.jump(b'\x0f\x85', 'error5')
    c.absolute(b'\x83\x3d', s + 0x40, b'\x00')
    c.jump(b'\x0f\x84', 'error4')
    c.absolute(b'\xff\x15', base + 0x6261c8)  # GetTickCount, same clock as host.
    c.absolute(b'\x2b\x05', b + 16)
    c.emit(b'\x85\xc0')
    c.jump(b'\x0f\x89', 'error9')

    # Reap vanished objects before any operation. Never use an asserting datum
    # getter until datum_try_get has verified the complete salt + index.
    imm(0xbe, tracks)
    c.label('reap')
    c.emit(b'\x83\x3e\x00')
    c.jump(b'\x0f\x84', 'reap_next')
    c.jump(b'\xe8', 'validate')
    c.emit(b'\x85\xc0')
    c.jump(b'\x0f\x85', 'reap_next')
    c.emit(bytes.fromhex('c7 06 00 00 00 00'))
    c.label('reap_next')
    c.emit(b'\x83\xc6\x10')
    c.emit(b'\x81\xfe' + struct.pack('<I', tracks + MAX_TRACKS * TRACK_SIZE))
    c.jump(b'\x0f\x82', 'reap')
    for op, label in ((1, 'list'), (2, 'drop'), (3, 'delete'),
                      (4, 'pose'), (5, 'pose'), (6, 'pose'), (7, 'identity'), (8,'collision'), (9, 'drop'), (10,'runtime')):
        c.absolute(b'\x83\x3d', b + 4, bytes([op]))
        c.jump(b'\x0f\x84', label)
    c.jump(b'\xe9', 'error6')

    c.label('runtime')
    from .runtime_object_native import H1_CODE
    c.call(memory+H1_CODE)
    c.jump(b'\xe9','list')

    c.label('list')
    c.integer(b + 52, 0)
    call(0x4aec40, iterator, int.from_bytes(b'obje', 'big'))
    imm(0xbf, tags)
    c.label('next_tag')
    call(0x4aec60, iterator)
    c.emit(b'\x83\xf8\xff')
    c.jump(b'\x0f\x84', 'success')
    c.emit(b'\x89\xc3\x50')
    c.call(base + 0x4adf40)
    c.emit(b'\x83\xc4\x04\x89\xc5')
    for group in GROUP_IDS:
        c.emit(b'\x3d' + struct.pack('<I', group))
        c.jump(b'\x0f\x84', 'object_tag')
    c.jump(b'\xe9', 'next_tag')
    c.label('object_tag')
    c.absolute(b'\x81\x3d', b + 52, struct.pack('<I', MAX_TAGS))
    c.jump(b'\x0f\x83', 'success')
    c.emit(bytes.fromhex('89 1f 89 6f 04 53'))
    c.call(base + 0x4adf60)
    c.emit(bytes.fromhex('83 c4 04 89 c6 83 c7 08'))
    imm(0xb9, 64)
    c.emit(bytes.fromhex('f3 a5 c6 47 ff 00'))
    c.absolute(b'\xff\x05', b + 52)
    c.jump(b'\xe9', 'next_tag')

    c.label('drop')
    # A selected datum must still resolve from the same name and actual group.
    c.absolute(b'\xa1', b + 24)
    for group in GROUP_IDS:
        c.emit(b'\x3d' + struct.pack('<I', group))
        c.jump(b'\x0f\x84', 'drop_group_ok')
    c.jump(b'\xe9', 'error6')
    c.label('drop_group_ok')
    imm(0xbe, tracks)
    c.label('free_slot')
    c.emit(b'\x83\x3e\x00')
    c.jump(b'\x0f\x84', 'create')
    c.emit(b'\x83\xc6\x10\x81\xfe' + struct.pack('<I', tracks + MAX_TRACKS * TRACK_SIZE))
    c.jump(b'\x0f\x82', 'free_slot')
    c.jump(b'\xe9', 'error7')
    c.label('create')
    # The same output-user-zero observer used by debug_camera_save_simple.
    # Match observer_get (RVA 0x1057e0): +0x10 is a CLUSTER index,
    # checked against the active structure BSP returned by RVA 0x4703e0.
    # The scenario at s+0x40 is a different tag; its +0x134 is not this count.
    c.absolute(b'\x0f\xbf\x05', base + OBSERVER + 0x10)
    c.emit(b'\x83\xf8\xff')  # -1 is valid outside a cluster.
    c.jump(b'\x0f\x8c', 'error10')
    c.absolute(b'\x8b\x15', base + STRUCTURE_BSP)
    c.emit(b'\x85\xd2')
    c.jump(b'\x0f\x84', 'error10')
    c.emit(b'\x3b\x82' + struct.pack('<I', CLUSTERS))
    c.jump(b'\x0f\x8d', 'error10')
    c.push(b + 0x100)
    c.absolute(b'\xff\x35', b + 24)
    c.call(base + 0x4ab440)  # tag_loaded(group, name).
    c.emit(b'\x83\xc4\x08\x83\xf8\xff')
    c.jump(b'\x0f\x84', 'drop_not_loaded')
    c.absolute(b'\x83\x3d', b + 4, b'\x09')
    c.jump(b'\x0f\x84', 'drop_tag_ok')
    c.absolute(b'\x3b\x05', b + 20)
    c.jump(b'\x0f\x85', 'error6')
    c.jump(b'\xe9', 'drop_tag_ok')
    c.label('drop_not_loaded')
    c.absolute(b'\x83\x3d', b + 4, b'\x09')
    c.jump(b'\x0f\x85', 'error6')
    # The stock tag_load(group, name, flags=0) recursively loads references
    # and runs the group's postprocess callbacks. Use the real object group,
    # not the abstract 'obje' group. Existing loaded tags are never reloaded.
    c.push(0)
    c.push(b + 0x100)
    c.absolute(b'\xff\x35', b + 24)
    c.call(base + 0x4aecb0)
    c.emit(bytes.fromhex('83 c4 0c 83 f8 ff'))
    c.jump(b'\x0f\x84', 'error15')
    c.label('drop_tag_ok')
    c.emit(b'\x89\xc3')
    # Loading can take time (and may pump tool messages). Recheck ownership,
    # map and expiry before the irreversible object creation.
    c.absolute(b'\xa1', s)
    c.absolute(b'\x3b\x05', b + 12)
    c.jump(b'\x0f\x85', 'error5')
    c.absolute(b'\x3b\x05', s + 4)
    c.jump(b'\x0f\x85', 'error5')
    c.absolute(b'\xa1', s + 0x48)
    c.absolute(b'\x3b\x05', b + 8)
    c.jump(b'\x0f\x85', 'error5')
    c.absolute(b'\xff\x15', base + 0x6261c8)
    c.absolute(b'\x2b\x05', b + 16)
    c.emit(b'\x85\xc0')
    c.jump(b'\x0f\x89', 'error9')
    c.emit(bytes.fromhex('6a 00 6a ff 53'))
    c.push(placement)
    c.call(base + 0x405740)
    c.emit(b'\x83\xc4\x10')
    for axis in range(3):
        # Balanced x87 operations leave the caller's floating point state alone.
        c.absolute(b'\xd9\x05', base + OBSERVER + 0x20 + axis*4)  # forward
        c.absolute(b'\xd8\x0d', b + 32)  # distance
        c.absolute(b'\xd8\x05', base + OBSERVER + axis*4)
        c.absolute(b'\xd9\x1d', placement + 0x1c + axis*4)
    # Keep drops upright with constructor defaults, like the cheat spawners.
    call(0x404a00, placement)
    c.emit(b'\x83\xf8\xff')
    c.jump(b'\x0f\x84', 'error11')
    c.emit(b'\x89\x46\x04\x89\x5e\x08')
    c.absolute(b'\xa1', b + 24)
    c.emit(b'\x89\x46\x0c')
    c.absolute(b'\xff\x05', b + 64)
    c.absolute(b'\xa1', b + 64)
    c.emit(b'\x89\x06')
    c.absolute(b'\xa3', b + 72)
    c.absolute(b'\x83\x3d', b + 4, b'\x09')
    c.jump(b'\x0f\x84', 'list')  # Include newly loaded definitions in the snapshot.
    c.jump(b'\xe9', 'success')

    from . import engine_collision_native as collision
    c.label('collision')
    collision.emit(c,collision.H1,base,b+0x700,b+0x70c,b+28,b+0x800,b+72,b+0x718)
    c.jump(b'\xe9','success')
    identifier_code(c, base, b, s)
    c.label('pose')
    # The full salted handle, expected tag path and (once bound) tag datum
    # must all agree. Resolve on this engine thread, never by a remote write.
    c.absolute(b'\xff\x35', b + 28)
    c.absolute(b'\xff\x35', base + 0x5159c60)
    c.call(base + 0x3c3730)
    c.emit(bytes.fromhex('83 c4 08 85 c0'))
    c.jump(b'\x0f\x84', 'error6')
    c.emit(b'\xff\x70\x08')
    c.absolute(b'\xff\x35', base + 0x5159cc0)
    c.call(base + 0x3c7bd0)
    c.emit(bytes.fromhex('83 c4 08 89 c7'))  # EDI body, EBX handle.
    c.absolute(b'\x8b\x1d', b + 28)
    c.push(b + 0x100)
    c.absolute(b'\xff\x35', b + 24)
    c.call(base + 0x4ab440)
    c.emit(bytes.fromhex('83 c4 08 83 f8 ff'))
    c.jump(b'\x0f\x84', 'error6')
    c.emit(b'\x3b\x07')
    c.jump(b'\x0f\x85', 'error6')
    c.absolute(b'\x83\x3d', b + 20, b'\x00')  # Zero means initial inspection.
    c.jump(b'\x0f\x84', 'pose_tag_ok')
    c.absolute(b'\x3b\x05', b + 20)
    c.jump(b'\x0f\x85', 'error6')
    c.label('pose_tag_ok')
    c.absolute(b'\xa3', b + 36)
    c.emit(bytes.fromhex('83 bf d8 00 00 00 ff'))
    c.jump(b'\x0f\x85', 'error12')
    c.absolute(b'\x83\x3d', b + 4, b'\x04')
    c.jump(b'\x0f\x84', 'pose_read')
    c.absolute(b'\x83\x3d', b + 4, b'\x07')
    c.jump(b'\x0f\x84', 'pose_read')
    c.emit(b'\x53')
    c.call(base + 0x404560)
    c.emit(bytes.fromhex('83 c4 04 84 c0'))
    c.jump(b'\x0f\x85', 'error8')
    c.absolute(b'\x83\x3d', b + 4, b'\x06')
    c.jump(b'\x0f\x84', 'pose_wake')
    # Same reset and position/orientation calls as object_teleport. Scale is
    # object_set_scale(handle, value, 0). Its root scale lives at body+0x6c.
    c.emit(b'\x53')
    c.call(base + 0x406840)
    c.emit(b'\x83\xc4\x04')
    c.push(b + POSE_IN + 24)
    c.push(b + POSE_IN + 12)
    c.push(b + POSE_IN)
    c.emit(b'\x53')
    c.call(base + 0x406ba0)
    c.emit(bytes.fromhex('83 c4 10 6a 00'))
    c.absolute(b'\xff\x35', b + POSE_IN + 36)
    c.emit(b'\x53')
    c.call(base + 0x409820)
    c.emit(bytes.fromhex('83 c4 0c 6a 01 53'))
    c.call(base + 0x4069b0)  # object_set_at_rest(handle, true).
    c.emit(b'\x83\xc4\x08')
    c.jump(b'\xe9', 'pose_read')
    c.label('pose_wake')
    # Native velocity changes wake physics through this same false branch.
    c.emit(bytes.fromhex('6a 00 53'))
    c.call(base + 0x4069b0)
    c.emit(b'\x83\xc4\x08')
    c.label('pose_read')
    # Position/forward/up are NOT contiguous: velocity occupies +0x24.
    for i, offset in enumerate((*range(0x18, 0x24, 4), *range(0x30, 0x48, 4), 0x6c)):
        c.emit(b'\x8b\x47' + bytes([offset]))
        c.absolute(b'\xa3', b + POSE_OUT + 4*i)
    c.jump(b'\xe9', 'success')

    c.label('delete')
    imm(0xbe, tracks)
    c.absolute(b'\xa1', b + 28)
    c.emit(b'\x85\xc0')
    c.jump(b'\x0f\x84', 'error6')
    c.label('find_owned')
    c.emit(b'\x3b\x06')
    c.jump(b'\x0f\x84', 'destroy')
    c.emit(b'\x83\xc6\x10\x81\xfe' + struct.pack('<I', tracks + MAX_TRACKS * TRACK_SIZE))
    c.jump(b'\x0f\x82', 'find_owned')
    c.jump(b'\xe9', 'error6')
    c.label('destroy')
    c.emit(b'\xff\x76\x04')
    c.call(base + 0x404560)  # Same player/child-player protection as object_destroy.
    c.emit(b'\x83\xc4\x04\x84\xc0')
    c.jump(b'\x0f\x85', 'error8')
    c.emit(b'\xff\x76\x04')
    c.call(base + 0x401e80)
    c.emit(bytes.fromhex('83 c4 04 c7 06 00 00 00 00'))
    c.label('success')
    c.integer(b, 3)
    c.jump(b'\xe9', 'done')
    for status in ERRORS: error(status)
    c.label('done')
    c.absolute(b'\xff\x05', b + 44)
    c.emit(bytes.fromhex('61 9d c3'))

    c.label('validate')  # ESI registry record; return body or zero.
    c.emit(b'\xff\x76\x04')
    c.absolute(b'\xff\x35', base + 0x5159c60)
    c.call(base + 0x3c3730)
    c.emit(b'\x83\xc4\x08\x85\xc0')
    c.jump(b'\x0f\x84', 'validated')
    c.emit(b'\xff\x70\x08')
    c.absolute(b'\xff\x35', base + 0x5159cc0)
    c.call(base + 0x3c7bd0)
    c.emit(bytes.fromhex('83 c4 08 8b 08 3b 4e 08'))
    c.jump(b'\x0f\x84', 'validated')
    c.emit(b'\x31\xc0')
    c.label('validated')
    c.emit(b'\xc3')
    result = c.finish()
    if len(result) > 0x1000: raise ValueError('H1 object bridge exceeds code allocation')
    return result


def identifier_code(c, base, b, state):
    """Read-only lookup in the merged scenario, then the live object pool.

    H1 stores placement index + 1 at object+0xc4 (zero for non-scenario
    objects). Verified producers: RVAs 0x3fe98e, 0x3fec47, 0x404ab6;
    object_new copies it at 0x404f45. Type is object+0x70/header+3.
    Child scenarios are merged, so match the authored tag/pose first rather
    than assuming a child row's index is the merged runtime index.
    """
    def call(rva, *args):
        for arg in reversed(args): c.push(arg)
        c.call(base + rva)
        if args: c.emit(b'\x83\xc4' + bytes([4*len(args)]))
    c.label('identity')
    c.absolute(b'\xa1', b + IDENTITY + 4)
    for type_ in (0, 1, 2, 3, 6, 7, 8, 9, 11):
        c.emit(b'\x83\xf8' + bytes([type_]))
        c.jump(b'\x0f\x84', 'identity_type_ok')
    c.jump(b'\xe9', 'error6')
    c.label('identity_type_ok')
    c.push(b + 0x100)
    c.absolute(b'\xff\x35', b + 24)
    c.call(base + 0x4ab440)  # tag_loaded, never tag_load.
    c.emit(bytes.fromhex('83 c4 08 83 f8 ff'))
    c.jump(b'\x0f\x84', 'error14')
    c.absolute(b'\xa3', b + 36)
    c.push(b + 0x640)  # native placement stride out
    c.absolute(b'\xff\x35', b + IDENTITY + 4)
    c.absolute(b'\xff\x35', state + 0x40)
    c.call(base + 0x3fece0)
    c.emit(bytes.fromhex('83 c4 0c 89 c5'))  # EBP placement block
    c.absolute(b'\xff\x35', b + IDENTITY + 4)
    c.absolute(b'\xff\x35', state + 0x40)
    c.call(base + 0x3fed70)
    c.emit(bytes.fromhex('83 c4 08 89 c3 31 ff'))  # EBX palette, EDI row index
    c.emit(bytes.fromhex('81 7d 00 00 80 00 00'))
    c.jump(b'\x0f\x83', 'error13')
    c.integer(b + 60, 0)
    c.integer(b + 56, 0xffffffff)
    c.label('identity_row')
    c.emit(bytes.fromhex('3b 7d 00'))
    c.jump(b'\x0f\x83', 'identity_rows_done')
    c.absolute(b'\xff\x35', b + 0x640)
    c.emit(bytes.fromhex('57 55'))
    c.call(base + 0x4ac950)
    c.emit(bytes.fromhex('83 c4 0c 89 c6'))  # ESI authored placement
    for i in range(6):
        c.emit(b'\x8b\x46' + bytes([8 + i*4]))
        c.absolute(b'\x3b\x05', b + IDENTITY + 8 + i*4)
        c.jump(b'\x0f\x85', 'identity_next_row')
    c.emit(bytes.fromhex('0f bf 06 85 c0'))
    c.jump(b'\x0f\x88', 'identity_next_row')
    c.emit(bytes.fromhex('3b 03'))
    c.jump(b'\x0f\x83', 'identity_next_row')
    c.emit(bytes.fromhex('6a 30 50 53'))
    c.call(base + 0x4ac950)
    c.emit(bytes.fromhex('83 c4 0c 8b 40 0c'))
    c.absolute(b'\x3b\x05', b + 36)
    c.jump(b'\x0f\x85', 'identity_next_row')
    c.absolute(b'\x83\x3d', b + 60, b'\x00')
    c.jump(b'\x0f\x85', 'error13')
    c.emit(bytes.fromhex('8d 47 01'))
    c.absolute(b'\xa3', b + 60)
    c.label('identity_next_row')
    c.emit(b'\x47')
    c.jump(b'\xe9', 'identity_row')
    c.label('identity_rows_done')
    c.absolute(b'\x83\x3d', b + 60, b'\x00')
    c.jump(b'\x0f\x84', 'error14')
    # Walk allocated headers on the engine thread. Layout is the same as
    # datum_try_get (RVA 0x3c3730); preserve the complete salt, never an index.
    c.absolute(b'\x8b\x2d', base + 0x5159c60)
    c.emit(bytes.fromhex('85 ed'))
    c.jump(b'\x0f\x84', 'error14')
    c.emit(bytes.fromhex('66 83 7d 20 00'))
    c.jump(b'\x0f\x8e', 'error14')
    c.emit(bytes.fromhex('66 83 7d 22 0c'))
    c.jump(b'\x0f\x82', 'error13')
    c.emit(bytes.fromhex('31 f6'))
    c.label('identity_object')
    c.emit(bytes.fromhex('0f b7 45 22 0f af c6 03 45 34 03 c5 89 c7 0f b7 1f 85 db'))
    c.jump(b'\x0f\x84', 'identity_next_object')
    c.emit(bytes.fromhex('0f b6 47 03'))
    c.absolute(b'\x3b\x05', b + IDENTITY + 4)
    c.jump(b'\x0f\x85', 'identity_next_object')
    c.emit(bytes.fromhex('c1 e3 10 0b de ff 77 08'))
    c.absolute(b'\xff\x35', base + 0x5159cc0)
    c.call(base + 0x3c7bd0)
    c.emit(bytes.fromhex('83 c4 08 8b 88 c4 00 00 00'))
    c.absolute(b'\x3b\x0d', b + 60)
    c.jump(b'\x0f\x85', 'identity_next_object')
    c.emit(bytes.fromhex('8b 08'))
    c.absolute(b'\x3b\x0d', b + 36)
    c.jump(b'\x0f\x85', 'identity_next_object')
    c.absolute(b'\x83\x3d', b + 56, b'\xff')
    c.jump(b'\x0f\x85', 'error13')
    c.absolute(b'\x89\x1d', b + 56)
    c.label('identity_next_object')
    c.emit(bytes.fromhex('46 0f b7 45 20 3b f0'))
    c.jump(b'\x0f\x82', 'identity_object')
    c.absolute(b'\xa1', b + 56)
    c.emit(bytes.fromhex('83 f8 ff'))
    c.jump(b'\x0f\x84', 'error14')
    c.absolute(b'\xa3', b + 28)
    c.jump(b'\xe9', 'pose')  # Revalidate full salt/tag/parent and read, never write.


def install(process, memory):
    from .halo1_remote_patch import SHA256
    if process.image.build.sha256 != SHA256:
        raise ValueError('H1 object bridge requires the verified TagTest build')
    from . import engine_collision_native
    engine_collision_native.verify(process,engine_collision_native.H1)
    from . import runtime_object_native
    runtime_object_native.install(process,memory)
    body = code(process.base, memory)
    if len(body) > BOX - CODE:
        raise ValueError('H1 object bridge exceeds its code region')
    process.write(memory + CODE, body)
    process.write(memory + BOX + 76, struct.pack('<I', MAGIC))
    process.protect(memory + CODE, 0x1000, 0x20)
    process.check(process.k.FlushInstructionCache(process.h, memory + CODE, 0x1000))
    process.h1_objects = memory + BOX
