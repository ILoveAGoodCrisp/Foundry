"""Exact-instance pose exchange on the editing kit's existing script thread.

The private mailbox is serviced by a NONE health query on the script thread.
Ordinary health queries keep their native behavior. A request
is published last, consumed once, and checked against the map epoch, full
salted datum, tag and parent before touching the object. No remote thread or
direct writes to live object transforms are used.
"""
from dataclasses import dataclass, replace
import struct

from . import reach_model
from .reach_remote_patch import _Code
from . import engine_collision_native

CODE = 0x2000
MAILBOX = 0x3000
UNWIND = 0x3100
SIZE = 0xc0
OK, MISSING, ATTACHED, MAP_CHANGED, MOVE_FAILED, AMBIGUOUS = range(1, 7)


class PoseError(RuntimeError):
    """An acknowledged object failure; the transport is still healthy."""


@dataclass(frozen=True)
class Profile:
    binding: int
    health: int
    lookup: int
    move: int
    scale: int
    position: int = 0x64
    root_scale: int = 0xa0
    parent: int = 0x24
    tag: int = 8
    call_binding: bool = False
    bits: int = 64
    iterator_init: int = 0
    iterator_next: int = 0
    identifier_equal: int = 0
    identifier: int = 0
    object_pool: int = 0  # H2's verified engine-thread data array, relative to image base.
    collision: engine_collision_native.Profile | None = None


PROFILES = {
    # H4 and H2AMP TagTest. The public direct-orientation command edits the
    # scenario placement and can recreate it; these calls move the live datum.
    'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6':
        Profile(0x29ef84, 0xed34b0, 0xe54060, 0xe516c0, 0xed4ce0,
                iterator_init=0xe469c0, iterator_next=0xe46a50,
                identifier_equal=0xe3a4a0, identifier=0xac),
    'dfb6c46be223bb13bc7daaf294c2063bf240c8200d7c4f59d6f9e7a67a204a47':
        Profile(0x29a744, 0xed2450, 0xe53160, 0xe507c0, 0xed3c80,
                iterator_init=0xe45a90, iterator_next=0xe45b20,
                identifier_equal=0xe39550, identifier=0xac),
    # H3 / ODST: replace only the call in the health script evaluator, leaving
    # the engine health function and all ordinary game callers untouched.
    '59a78f2c96034d7ceb5d710505b2b36813aa141fc81a083e3f952973dbce4602':
        Profile(0x7a7ee4, 0xad7540, 0xa4f030, 0xa4cda0, 0xad84e0,
                0x50, 0x8c, 0x10, 0, True,
                iterator_init=0xa44a40, iterator_next=0xa44ad0,
                identifier_equal=0xa3af00, identifier=0x90),
    '354ec94158aecce3e9d0f6463023ad5fa6d2afe49b390e6067ebc17465c63c2d':
        Profile(0x80c804, 0xb61f60, 0xac91a0, 0xac6e20, 0xb62f10,
                0x50, 0x8c, 0x10, 0, True,
                iterator_init=0xabe410, iterator_next=0xabe4a0,
                identifier_equal=0xab4340, identifier=0x90),
    'd0b71186d3948c48ddd02e2ccb88fa13e77e25a3d8f7fa60922f23a2a0073e36':
        Profile(0x22a28b, 0x4e7ab0, 0x478420, 0x476380, 0x4e8360,
                0x64, 0xa0, 0x14, 0, True, 32, identifier=0xa4, object_pool=0x155013c),
    'c29f416780aec399c2412f708c32ccc10e6d6dae90a39400702e9ed9830ce35a':
        Profile(0x2aaf4b, 0x59b3b0, 0x525b40, 0x523a90, 0x59bc80,
                0x64, 0xa0, 0x14, 0, True, 32, identifier=0xa4, object_pool=0x15f45fc),
}
PROFILES = {digest: replace(p,collision=engine_collision_native.PROFILES[digest]) for digest,p in PROFILES.items()}


def supported(process):
    return bool(getattr(process, '_dropped_pose_mailbox', 0))


def require(session):
    if session.protocol.game == 'halo1':
        from .halo1_objects import require as require_halo1
        return require_halo1(session)
    process = getattr(session, 'process', None)
    if not supported(process):
        raise ValueError('Object transforms need a supported TagTest launched through the updated Foundry')
    if getattr(process, '_dropped_pose_uncertain', False):
        raise ValueError('A linked-marker request did not finish reliably; relaunch TagTest')
    return process


def callback(p, base, memory):
    if p.bits == 32:
        return callback_x86(p, base, memory)
    from .dropped_object_native import CONTEXT, UPDATE
    c = _Code(memory + CODE)
    c.emit(bytes.fromhex('53 48 83 ec 50 89 4c 24 48'))
    c.rip(b'\x48\x8d\x1d', memory + MAILBOX)
    c.emit(bytes.fromhex('8b 03 85 c0'))
    c.jump(b'\x0f\x84', 'native')
    c.emit(bytes.fromhex('3b 43 04'))
    c.jump(b'\x0f\x84', 'native')
    # The script evaluator replaces dead object arguments with NONE. Use NONE
    # deliberately as the trigger, and resolve the actual datum from the
    # mailbox, so deletion is acknowledged without retiring other markers.
    c.emit(bytes.fromhex('83 f9 ff'))
    c.jump(b'\x0f\x85', 'native')
    # Refresh the epoch here too: a map may have changed since the last poll.
    c.call(memory + UPDATE)
    c.rip(b'\x48\x83\x3d', memory + CONTEXT, b'\x00')
    c.jump(b'\x0f\x84', 'map_changed')
    c.rip(b'\x8b\x05', memory + CONTEXT + 12)
    c.emit(bytes.fromhex('3b 43 18'))
    c.jump(b'\x0f\x85', 'map_changed')
    c.emit(bytes.fromhex('83 7b 0c 05'))
    c.jump(b'\x0f\x85','not_runtime')
    from .runtime_object_native import CODE as RUNTIME_CODE
    c.call(memory+RUNTIME_CODE)
    c.jump(b'\xe9','publish')
    c.label('not_runtime')
    c.emit(bytes.fromhex('83 7b 0c 04'))
    c.jump(b'\x0f\x84','collision')
    if p.iterator_init:
        c.emit(bytes.fromhex('83 7b 0c 03'))
        c.jump(b'\x0f\x84', 'identifier')
    c.emit(bytes.fromhex('8b 4b 10 ba ff ff ff ff'))
    c.call(base + p.lookup)
    c.emit(bytes.fromhex('48 85 c0'))
    c.jump(b'\x0f\x84', 'missing')
    # Inspection resolves a scenario name to its actual tag without writing.
    # All writes still require the exact tag captured by that read.
    c.emit(bytes.fromhex('83 7b 0c 02'))
    c.jump(b'\x0f\x84', 'parent')
    c.emit(b'\x8b\x50' + bytes([p.tag]) + bytes.fromhex('3b 53 14'))
    c.jump(b'\x0f\x85', 'missing')
    c.label('parent')
    c.emit(b'\x83\x78' + bytes([p.parent]) + b'\xff')
    c.jump(b'\x0f\x85', 'attached')
    c.emit(bytes.fromhex('83 7b 0c 01'))
    c.jump(b'\x0f\x85', 'read')
    # object_set_position_internal(datum, position, forward, up, NULL,
    #                              true, true, false, false), same native path
    # used by teleport, retaining pitch/roll for all object types.
    c.emit(bytes.fromhex('48 c7 44 24 20 00 00 00 00 c6 44 24 28 01 c6 44 24 30 01 c6 44 24 38 00 c6 44 24 40 00'))
    c.emit(bytes.fromhex('8b 4b 10 48 8d 53 20 4c 8d 43 2c 4c 8d 4b 38'))
    c.call(base + p.move)
    c.emit(bytes.fromhex('84 c0'))
    c.jump(b'\x0f\x84', 'move_failed')
    c.emit(bytes.fromhex('8b 4b 10 f3 0f 10 4b 44 45 33 c0'))
    c.call(base + p.scale)
    c.emit(bytes.fromhex('8b 4b 10 ba ff ff ff ff'))
    c.call(base + p.lookup)
    c.emit(bytes.fromhex('48 85 c0'))
    c.jump(b'\x0f\x84', 'missing')
    c.label('read')
    c.emit(b'\x8b\x50' + bytes([p.tag]) + bytes.fromhex('89 53 78'))
    for source, target in [(p.position+i*4, 0x50+i*4) for i in range(9)] + [(p.root_scale, 0x74)]:
        c.emit(b'\x8b\x90' + struct.pack('<I', source))
        c.emit(b'\x89\x53' + bytes([target]))
    c.emit(b'\xb8' + struct.pack('<I', OK))
    c.jump(b'\xe9', 'publish')
    if p.iterator_init:
        # The 32-byte iterator and identifier comparison are verified at H3
        # a7a66d..a7a72b, ODST af97c0..af97cb, H4 e291d7..e292c6
        # and H2AMP e282d7..e283c6.
        # Compare UID, type, source and (for structure) BSP.
        # Resolve the entire set before returning: duplicate IDs are unsafe.
        c.label('identifier')
        c.emit(bytes.fromhex('48 8d 8b 88 00 00 00 33 d2 45 33 c0 45 33 c9 c7 44 24 20 ff ff ff ff'))
        c.call(base + p.iterator_init)
        c.emit(bytes.fromhex('c7 43 7c ff ff ff ff c7 83 a8 00 00 00 00 00 01 00'))
        c.label('identifier_next')
        c.emit(bytes.fromhex('48 8d 8b 88 00 00 00'))
        c.call(base + p.iterator_next)
        c.emit(bytes.fromhex('84 c0'))
        c.jump(b'\x0f\x84', 'identifier_done')
        c.emit(bytes.fromhex('ff 8b a8 00 00 00'))
        c.jump(b'\x0f\x84', 'ambiguous')
        c.emit(bytes.fromhex('48 8b 83 88 00 00 00 48 8d 88') + struct.pack('<I', p.identifier))
        c.emit(bytes.fromhex('48 8d 93 80 00 00 00'))
        c.call(base + p.identifier_equal)
        c.emit(bytes.fromhex('84 c0'))
        c.jump(b'\x0f\x84', 'identifier_next')
        c.emit(bytes.fromhex('83 7b 7c ff'))
        c.jump(b'\x0f\x85', 'ambiguous')
        c.emit(bytes.fromhex('8b 83 a0 00 00 00 89 43 7c 48 8b 83 88 00 00 00'))
        c.emit(b'\x8b\x50' + bytes([p.tag]) + bytes.fromhex('89 53 78'))
        c.jump(b'\xe9', 'identifier_next')
        c.label('identifier_done')
        c.emit(bytes.fromhex('83 7b 7c ff'))
        c.jump(b'\x0f\x84', 'missing')
        c.emit(b'\xb8' + struct.pack('<I', OK))
        c.jump(b'\xe9', 'publish')
    c.label('collision')
    engine_collision_native.emit(c,p.collision,base,memory+MAILBOX+0x20,memory+MAILBOX+0x2c,
                                 memory+MAILBOX+0x10,memory+0x3200,memory+MAILBOX+0x7c,memory+MAILBOX+0x50)
    c.emit(b'\xb8'+struct.pack('<I',OK))
    c.jump(b'\xe9','publish')
    for label, status in [('missing', MISSING), ('attached', ATTACHED), ('map_changed', MAP_CHANGED), ('move_failed', MOVE_FAILED), ('ambiguous', AMBIGUOUS)]:
        c.label(label)
        c.emit(b'\xb8' + struct.pack('<I', status))
        c.jump(b'\xe9', 'publish')
    c.label('publish')
    c.emit(bytes.fromhex('89 43 08 8b 03 89 43 04'))
    c.label('native')
    c.emit(bytes.fromhex('8b 4c 24 48 48 83 c4 50 5b'))
    c.rip(b'\xe9', base + p.health)
    return c.finish()


def callback_x86(p, base, memory):
    from .dropped_object_native import CONTEXT, UPDATE
    from .halo2_remote_patch import _X86
    c = _X86(memory + CODE)
    c.emit(b'\x53\xbb' + struct.pack('<I', memory + MAILBOX))
    c.emit(bytes.fromhex('8b 4c 24 08 8b 03 85 c0'))
    c.jump(b'\x0f\x84', 'native')
    c.emit(bytes.fromhex('3b 43 04'))
    c.jump(b'\x0f\x84', 'native')
    c.emit(bytes.fromhex('83 f9 ff'))
    c.jump(b'\x0f\x85', 'native')
    c.call(memory + UPDATE)
    c.absolute(b'\x83\x3d', memory + CONTEXT, b'\x00')
    c.jump(b'\x0f\x84', 'map_changed')
    c.absolute(b'\xa1', memory + CONTEXT + 12)
    c.emit(bytes.fromhex('3b 43 18'))
    c.jump(b'\x0f\x85', 'map_changed')
    c.emit(bytes.fromhex('83 7b 0c 05'))
    c.jump(b'\x0f\x85','not_runtime')
    from .runtime_object_native import CODE as RUNTIME_CODE
    c.call(memory+RUNTIME_CODE)
    c.jump(b'\xe9','publish')
    c.label('not_runtime')
    c.emit(bytes.fromhex('83 7b 0c 04'))
    c.jump(b'\x0f\x84','collision')
    if p.object_pool:
        c.emit(bytes.fromhex('83 7b 0c 03'))
        c.jump(b'\x0f\x85', 'pose')
        c.jump(b'\xe8', 'identifier')
        c.jump(b'\xe9', 'publish')
        c.label('pose')
    c.emit(bytes.fromhex('6a ff ff 73 10'))
    c.call(base + p.lookup)
    c.emit(bytes.fromhex('83 c4 08 85 c0'))
    c.jump(b'\x0f\x84', 'missing')
    c.emit(bytes.fromhex('83 7b 0c 02'))
    c.jump(b'\x0f\x84', 'parent')
    c.emit(b'\x8b\x50' + bytes([p.tag]) + bytes.fromhex('3b 53 14'))
    c.jump(b'\x0f\x85', 'missing')
    c.label('parent')
    c.emit(b'\x83\x78' + bytes([p.parent]) + b'\xff')
    c.jump(b'\x0f\x85', 'attached')
    c.emit(bytes.fromhex('83 7b 0c 01'))
    c.jump(b'\x0f\x85', 'read')
    c.emit(bytes.fromhex('6a 00 6a 00 6a 01 6a 01 6a 00 8d 43 38 50 8d 43 2c 50 8d 43 20 50 ff 73 10'))
    c.call(base + p.move)
    c.emit(bytes.fromhex('83 c4 24 84 c0'))
    c.jump(b'\x0f\x84', 'move_failed')
    c.emit(bytes.fromhex('6a 00 ff 73 44 ff 73 10'))
    c.call(base + p.scale)
    c.emit(bytes.fromhex('83 c4 0c 6a ff ff 73 10'))
    c.call(base + p.lookup)
    c.emit(bytes.fromhex('83 c4 08 85 c0'))
    c.jump(b'\x0f\x84', 'missing')
    c.label('read')
    c.emit(b'\x8b\x50' + bytes([p.tag]) + bytes.fromhex('89 53 78'))
    for source, target in [(p.position+i*4, 0x50+i*4) for i in range(9)] + [(p.root_scale, 0x74)]:
        c.emit(b'\x8b\x90' + struct.pack('<I', source))
        c.emit(b'\x89\x53' + bytes([target]))
    c.emit(b'\xb8' + struct.pack('<I', OK))
    c.jump(b'\xe9', 'publish')
    c.label('collision')
    engine_collision_native.emit(c,p.collision,base,memory+MAILBOX+0x20,memory+MAILBOX+0x2c,
                                 memory+MAILBOX+0x10,memory+0x3200,memory+MAILBOX+0x7c,memory+MAILBOX+0x50)
    c.emit(b'\xb8'+struct.pack('<I',OK))
    c.jump(b'\xe9','publish')
    for label, status in [('missing', MISSING), ('attached', ATTACHED), ('map_changed', MAP_CHANGED), ('move_failed', MOVE_FAILED)]:
        c.label(label)
        c.emit(b'\xb8' + struct.pack('<I', status))
        c.jump(b'\xe9', 'publish')
    c.label('publish')
    c.emit(bytes.fromhex('89 43 08 8b 03 89 43 04'))
    c.label('native')
    c.emit(b'\x5b')
    c.rip(b'\xe9', base + p.health)
    if p.object_pool:
        identifier_x86(c,p,base)
    return c.finish()


def identifier_x86(c,p,base):
    """H2's pool walk and equality, as used by object_identifier::find.

    Verified retail RVAs 0x4676f0..0x467898 (beta 0x514b50): body+0xa4
    holds UID/BSP/type/source. Source 0 compares BSP; other sources do not.
    Unlike the native find, inspect every match and reject duplicates. The
    salted handle is revalidated by the native lookup before reading the body.
    """
    c.label('identifier')
    c.emit(bytes.fromhex('56 57 55'))
    c.absolute(b'\x8b\x35',base+p.object_pool)
    c.emit(bytes.fromhex('85 f6'))
    c.jump(b'\x0f\x84','uid_missing')
    c.emit(bytes.fromhex('80 7e 29 00'))
    c.jump(b'\x0f\x84','uid_missing')
    c.emit(bytes.fromhex('83 7e 24 0c'))
    c.jump(b'\x0f\x85','uid_ambiguous')
    c.emit(bytes.fromhex('81 7e 38 00 80 00 00'))
    c.jump(b'\x0f\x87','uid_ambiguous')
    c.emit(bytes.fromhex('c7 43 7c ff ff ff ff 33 ff'))
    c.label('uid_next')
    c.emit(bytes.fromhex('3b 7e 38'))
    c.jump(b'\x0f\x83','uid_done')
    c.emit(bytes.fromhex('6b c7 0c 03 46 44 03 c6 0f b7 28 85 ed'))
    c.jump(b'\x0f\x84','uid_skip')
    c.emit(bytes.fromhex('c1 e5 10 0b ef 6a ff 55'))
    c.call(base+p.lookup)
    c.emit(bytes.fromhex('83 c4 08 85 c0'))
    c.jump(b'\x0f\x84','uid_skip')
    c.emit(b'\x8b\x90'+struct.pack('<I',p.identifier)+bytes.fromhex('3b 93 80 00 00 00'))
    c.jump(b'\x0f\x85','uid_skip')
    c.emit(b'\x0f\xb7\x90'+struct.pack('<I',p.identifier+6)+bytes.fromhex('66 3b 93 86 00 00 00'))
    c.jump(b'\x0f\x85','uid_skip')
    c.emit(bytes.fromhex('80 bb 87 00 00 00 00'))
    c.jump(b'\x0f\x85','uid_match')
    c.emit(b'\x0f\xb7\x90'+struct.pack('<I',p.identifier+4)+bytes.fromhex('66 3b 93 84 00 00 00'))
    c.jump(b'\x0f\x85','uid_skip')
    c.label('uid_match')
    c.emit(bytes.fromhex('83 7b 7c ff'))
    c.jump(b'\x0f\x85','uid_ambiguous')
    c.emit(bytes.fromhex('89 6b 7c'))
    c.emit(b'\x8b\x50'+bytes([p.tag])+bytes.fromhex('89 53 78'))
    c.label('uid_skip')
    c.emit(b'\x47')
    c.jump(b'\xe9','uid_next')
    c.label('uid_done')
    c.emit(bytes.fromhex('83 7b 7c ff'))
    c.jump(b'\x0f\x84','uid_missing')
    c.emit(b'\xb8'+struct.pack('<I',OK))
    c.jump(b'\xe9','uid_return')
    c.label('uid_missing')
    c.emit(b'\xb8'+struct.pack('<I',MISSING))
    c.jump(b'\xe9','uid_return')
    c.label('uid_ambiguous')
    c.emit(b'\xb8'+struct.pack('<I',AMBIGUOUS))
    c.label('uid_return')
    c.emit(bytes.fromhex('5d 5f 5e c3'))


def install(process, memory):
    p = PROFILES.get(process.image.build.sha256)
    if p is None:
        return
    base = process.base
    engine_collision_native.verify(process,p.collision)
    for rva in (p.lookup, p.move, p.scale, p.health, p.iterator_init, p.iterator_next, p.identifier_equal):
        if not rva:
            continue
        offset = process.image.offset(rva)
        if process.read(base + rva, 16) != process.image.data[offset:offset+16]:
            raise ValueError('Linked-marker native code differs from the verified build')
    code = callback(p, base, memory)
    if len(code) > 0x1000:
        raise ValueError('Linked-marker callback exceeds its reserved space')
    process.write(memory + CODE, code)
    if p.bits == 64:
        # push rbx; sub rsp, 0x50
        process.write(memory + UNWIND, bytes.fromhex('01 05 02 00 05 92 01 30'))
        process._object_unwind_records.append((memory + CODE-base, memory + CODE+len(code)-base, memory + UNWIND-base))
    process.protect(memory + CODE, 0x1000, 0x20)
    process.check(process.k.FlushInstructionCache(process.h, memory + CODE, 0x1000))
    prefix = b'\xe8' if p.call_binding else b'\x4c\x8d\x05'
    size = len(prefix) + 4
    original = prefix + struct.pack('<i', p.health-p.binding-size)
    replacement = prefix + struct.pack('<i', memory + CODE-base-p.binding-size)
    process.patch(base + p.binding, original, replacement)
    process._dropped_pose_mailbox = memory + MAILBOX
    process._dropped_pose_version = 5
    process._dropped_pose_collision = True
    process._dropped_pose_uid = bool(p.iterator_init or p.object_pool)


def exchange(session, client, deadline, target, pose=None):
    if session.protocol.game == 'halo1':
        from .halo1_object_sync import exchange as exchange_halo1
        return exchange_halo1(session, client, deadline, target, pose)
    result = _exchange(session, client, deadline, target, int(pose is not None), pose)
    values = struct.unpack_from('<10f', result, 0x50)
    return values[:3], values[3:6], values[6:9], values[9]


def inspect(session, client, deadline, handle, context):
    """Read a named object's tag on the game thread before authorizing a move."""
    require_inspection(session)
    target = reach_model.DroppedObject('', (0xffffffff, handle), context)
    result = _exchange(session, client, deadline, target, 2)
    return struct.unpack_from('<I', result, 0x78)[0]


def require_inspection(session):
    process = require(session)
    if session.protocol.game == 'halo1': return
    if getattr(process, '_dropped_pose_version', 0) < 2:
        raise ValueError('Relaunch TagTest through the updated Foundry to enable scenario object sync')


def require_identifier(session):
    process = require(session)
    if getattr(process, '_dropped_pose_version', 0) < 3 or not getattr(process, '_dropped_pose_uid', False):
        raise ValueError('Scenario ID sync requires a supported TagTest relaunched through the updated Foundry')


def object_by_identifier(session, client, deadline, identifier, context):
    require_identifier(session)
    target = reach_model.DroppedObject('', (0xffffffff, 0xffffffff), context)
    result = _exchange(session, client, deadline, target, 3, identifier=identifier)
    if struct.unpack_from('<I', result, 8)[0] == MISSING:
        return None
    tag, handle = struct.unpack_from('<II', result, 0x78)
    return handle, tag


def _exchange(session, client, deadline, target, operation, pose=None, *, identifier=None, ray=None):
    process = require(session)
    token = getattr(process, '_dropped_pose_token', 0) + 1
    if token >= 0x7fffffff:
        raise ValueError('Linked-marker request IDs exhausted; relaunch TagTest')
    process._dropped_pose_token = token
    data = bytearray(SIZE)
    struct.pack_into('<7I', data, 0, 0, 0, 0, operation, target.entry[1], target.entry[0], target.context[3])
    if identifier is not None:
        data[0x80:0x88] = identifier.pack()
    if pose is not None:
        pose.validate()
        struct.pack_into('<10f', data, 0x20, *pose.position, *pose.forward, *pose.up, pose.scale)
    if ray is not None:
        struct.pack_into('<6f',data,0x20,*ray[0],*ray[1])
    address = process._dropped_pose_mailbox
    try:
        process.write(address, bytes(data))
        process.write(address, struct.pack('<I', token))
        reach_model._request(client, deadline, '(object_get_health NONE)')
        result = process.read(address, SIZE)
        if struct.unpack_from('<II', result) != (token, token):
            raise RuntimeError('The game did not acknowledge this linked-marker request')
    except Exception:
        # Do not reuse a mailbox a delayed command could still consume.
        process._dropped_pose_uncertain = True
        raise
    status = struct.unpack_from('<I', result, 8)[0]
    if status != OK and not (operation == 3 and status == MISSING):
        raise PoseError({MISSING: 'The object no longer exists',
                          ATTACHED: 'Use an unseated, unattached object or its parent vehicle',
                          MAP_CHANGED: 'The loaded map changed; restart sync or drop a new linked marker',
                          MOVE_FAILED: 'The game could not move the object',
                          AMBIGUOUS: 'More than one live object has this scenario identifier; sync was not applied'}.get(status, 'Invalid object-transform result'))
    return result
