"""Reach cue refresh and bounded receiver snapshots on Sapien's thread."""
from .reach_remote_patch import _Code

MAX_RECEIVERS=64

def commit(base,memory,code,query,data,lifecycle):
    c=_Code(memory+code)
    c.emit(bytes.fromhex('53 56 57 48 83 ec 20'))
    c.rip(b'\x48\x8d\x1d',memory+data)
    c.emit(bytes.fromhex('8b 33 48 83 c3 10 81 fe 00 01 00 00'));c.jump(b'\x0f\x87','failed')
    c.label('next');c.emit(bytes.fromhex('85 f6'));c.jump(b'\x0f\x84','ok')
    # Invalidate only recipients currently navigating to this combat cue.
    # Native setters release reservations and cached movement together;
    # actors, health, assignments and unrelated firing choices survive.
    c.emit(bytes.fromhex('8b 4b 10 ba 04 00 00 00'))
    c.rip(b'\x4c\x8d\x05',memory+data+0x2000);c.call(memory+query)
    c.emit(bytes.fromhex('83 7b 04 02'));c.jump(b'\x0f\x85','ensure')
    c.emit(bytes.fromhex('8b 4b 10 ba 02 00 00 00'))
    c.rip(b'\x4c\x8d\x05',memory+data+0x2000);c.call(memory+query)
    c.emit(bytes.fromhex('48 8b cb'));c.call(memory+lifecycle)
    c.emit(bytes.fromhex('83 f8 01'));c.jump(b'\x0f\x85','done')
    c.jump(b'\xe9','advance')
    c.label('ensure');c.emit(bytes.fromhex('48 8b cb'));c.call(memory+lifecycle)
    c.emit(bytes.fromhex('83 f8 01'));c.jump(b'\x0f\x85','done')
    c.emit(bytes.fromhex('83 7b 04 00'));c.jump(b'\x0f\x85','quick')
    # Full-cue expansion at 250680 clears the generated activation flag.
    # Mirror the editor's update, restoring Blender's authored flag before
    # distribution, so inactive script cues cannot briefly fire on an edit.
    c.emit(bytes.fromhex('8b 4b 0c 8b 53 10 44 8b 03'));c.call(base+0x250680)
    c.emit(bytes.fromhex('b9 72 6e 63 73 8b 53 0c'));c.call(base+0x3d00f0)
    c.emit(bytes.fromhex('48 8d 88 bc 03 00 00 8b 53 10 41 b8 a0 00 00 00'));c.call(base+0x3cd700)
    c.emit(bytes.fromhex('8a 4b 14 88 48 04 8b 4b 10 8b 53 0c'));c.call(base+0x251eb0)
    c.jump(b'\xe9','preview')
    c.label('quick');c.emit(bytes.fromhex('8b 0b 8b 53 0c'));c.call(base+0x253440)
    c.label('preview');c.emit(bytes.fromhex('8b 53 08 85 d2'));c.jump(b'\x0f\x84','advance')
    # Definition indices come from the guarded authored rows, not names.
    c.emit(bytes.fromhex('8b 4b 10 8b 53 08'))
    c.rip(b'\x4c\x8d\x05',memory+data+0x2000);c.call(memory+query)
    c.label('advance');c.emit(bytes.fromhex('48 83 c3 18 ff ce'));c.jump(b'\xe9','next')
    c.label('failed');c.emit(bytes.fromhex('b8 09 00 00 00'));c.jump(b'\xe9','done')
    c.label('ok');c.emit(bytes.fromhex('b8 01 00 00 00'))
    c.label('done');c.emit(bytes.fromhex('48 83 c4 20 5f 5e 5b c3'))
    return c.finish()


def lifecycle(base,memory,offset,query,data):
    """Append a generated slot, or empty one after removing its distribution.

    Native tag-block resize preserves existing children, just as Sapien's
    cue creation does. Retired slots keep their runtime datum for undo; their
    name, distributions and payloads are cleared so scripts cannot find them.
    """
    c=_Code(memory+offset)
    c.emit(bytes.fromhex('53 48 83 ec 30 48 8b d9 b9 72 6e 63 73 8b 53 0c'));c.call(base+0x3d00f0)
    c.emit(bytes.fromhex('48 8d 88 bc 03 00 00 8b 53 10 3b 11'));c.jump(b'\x0f\x82','get')
    c.emit(bytes.fromhex('ff c2'));c.call(base+0x3ce100)
    c.emit(bytes.fromhex('84 c0'));c.jump(b'\x0f\x84','failed')
    c.emit(bytes.fromhex('b9 72 6e 63 73 8b 53 0c'));c.call(base+0x3d00f0)
    c.emit(bytes.fromhex('48 8d 88 bc 03 00 00'))
    c.label('get');c.emit(bytes.fromhex('8b 53 10 41 b8 a0 00 00 00'));c.call(base+0x3cd700)
    c.emit(bytes.fromhex('83 7b 04 02'));c.jump(b'\x0f\x84','retire')
    c.emit(bytes.fromhex('8a 53 04 88 50 05 8b 4b 10 ba 05 00 00 00'))
    c.rip(b'\x4c\x8d\x05',memory+data+0x2000);c.call(memory+query)
    c.jump(b'\xe9','done')
    c.label('retire');c.emit(bytes.fromhex('48 89 44 24 20 c7 00 00 00 00 00 c6 40 04 01'))
    for at in range(36,156,12):
        c.emit(bytes.fromhex('48 8b 4c 24 20 48 81 c1')+at.to_bytes(4,'little'));c.call(base+0x3cce70)
    c.label('ok');c.emit(bytes.fromhex('b8 01 00 00 00'));c.jump(b'\xe9','done')
    c.label('failed');c.emit(bytes.fromhex('b8 09 00 00 00'))
    c.label('done');c.emit(bytes.fromhex('48 83 c4 30 5b c3'))
    return c.finish()

def query(base,memory,offset):
    """ECX definition index, EDX inspect/activate/remove/invalidate/ensure.

    R8 points to a bounded 1568-byte output buffer. Ensuring a cue only
    allocates its datum; distribution happens after its definition is ready.

    Cue pool TLS 400: datum +4 definition, +8 distribution. Distribution
    pool TLS 478: +4 first receiver. Receiver TLS 480: +4 actor, +10 next.
    These links are used by native removal at 32c530. No runtime scan/poll
    outside an edit or explicit inspection request. Action 4 uses native
    setters only for actors whose selected firing point is this exact cue.
    """
    c=_Code(memory+offset)
    c.emit(bytes.fromhex('53 56 57 41 54 41 55 48 83 ec 60 8b f1 4c 89 c7 89 54 24 4c'))
    c.emit(bytes.fromhex('c7 07 ff ff ff ff c7 47 04 ff ff ff ff 48 c7 47 08 00 00 00 00'))
    c.emit(bytes.fromhex('65 48 8b 04 25 58 00 00 00'))
    c.rip(b'\x8b\x15',base+0x3f472a8)
    c.emit(bytes.fromhex('48 8b 1c d0 48 8b 83 e8 03 00 00 48 85 c0'));c.jump(b'\x0f\x84','done')
    c.emit(bytes.fromhex('80 78 01 00'));c.jump(b'\x0f\x84','done')
    c.emit(bytes.fromhex('48 8b 93 00 04 00 00 48 8d 4c 24 20'));c.call(base+0x1eefd0)
    c.label('cue');c.emit(bytes.fromhex('48 8d 4c 24 20'));c.call(base+0x1ef020)
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','missing')
    c.emit(bytes.fromhex('39 70 04'));c.jump(b'\x0f\x85','cue')
    c.emit(bytes.fromhex('49 89 c4 8b 4c 24 28 89 0f 8b 54 24 4c 83 fa 01'));c.jump(b'\x0f\x85','remove')
    c.emit(bytes.fromhex('41 83 7c 24 08 ff'));c.jump(b'\x0f\x85','snapshot')
    c.call(base+0x251610);c.jump(b'\xe9','snapshot')
    c.label('remove');c.emit(bytes.fromhex('83 fa 02'));c.jump(b'\x0f\x85','snapshot')
    c.emit(bytes.fromhex('41 8b 4c 24 08 83 f9 ff'));c.jump(b'\x0f\x84','snapshot')
    c.call(base+0x32c4d0);c.emit(bytes.fromhex('41 c7 44 24 08 ff ff ff ff'))
    c.label('snapshot');c.emit(bytes.fromhex('c7 47 0c 01 00 00 00 41 8b 54 24 08 89 57 04 83 fa ff'));c.jump(b'\x0f\x84','done')
    c.emit(bytes.fromhex('48 8b 8b 78 04 00 00'));c.call(base+0x1f07b0)
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','invalid')
    c.emit(bytes.fromhex('8b 50 04 45 33 ed 45 33 e4'))
    c.label('receiver');c.emit(bytes.fromhex('83 fa ff'));c.jump(b'\x0f\x84','done')
    # Bound traversal even when stale actor/unit links produce no output.
    c.emit(bytes.fromhex('41 ff c4 41 81 fc 00 04 00 00'));c.jump(b'\x0f\x87','truncated')
    c.emit(bytes.fromhex('48 8b 8b 80 04 00 00'));c.call(base+0x1f07b0)
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','invalid')
    c.emit(bytes.fromhex('8b 50 10 89 54 24 54 8b 50 04 89 54 24 50 48 8b 8b 18 04 00 00'));c.call(base+0x1f07b0)
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','invalid')
    c.emit(bytes.fromhex('48 89 44 24 58 83 7c 24 4c 04'));c.jump(b'\x0f\x85','unit')
    # actor_firing_position_set(actor, NONE), only when its current firing
    # reference is this combat cue (high word 0x40cc, low word definition).
    c.emit(bytes.fromhex('8b 90 20 06 00 00 8b ca c1 e9 10 81 f9 cc 40 00 00'));c.jump(b'\x0f\x85','notify_actor')
    c.emit(bytes.fromhex('0f b7 ca 3b ce'));c.jump(b'\x0f\x85','notify_actor')
    c.emit(bytes.fromhex('8b 4c 24 50 ba ff ff ff ff'));c.call(base+0x2b6160)
    # Clear the old steering goal and firing-choice caches together, then
    # recompute movement mode and mark the path dirty. Clearing only the
    # firing reference leaves patrols parked at their previous destination.
    # No actor initialization, squad reassignment or task-entry scripts.
    c.emit(bytes.fromhex('8b 4c 24 50'));c.call(base+0x37c220)
    c.emit(bytes.fromhex('8b 4c 24 50'));c.call(base+0x334850)
    c.emit(bytes.fromhex('8b 4c 24 50'));c.call(base+0x27fc70)
    c.emit(bytes.fromhex('8b 4c 24 50 33 d2'));c.call(base+0x37e2e0)
    c.label('notify_actor');c.emit(bytes.fromhex('48 8b 44 24 58'))
    c.label('unit');c.emit(bytes.fromhex('8b 48 1c ba ff ff ff ff'));c.call(base+0x108e870)
    c.emit(bytes.fromhex('48 85 c0'));c.jump(b'\x0f\x84','next_receiver')
    c.emit(bytes.fromhex('41 83 fd 40'));c.jump(b'\x0f\x82','record')
    c.emit(bytes.fromhex('83 4f 0c 02'));c.jump(b'\xe9','next_receiver')
    c.label('record')
    c.emit(bytes.fromhex('4b 8d 54 6d 00 48 c1 e2 03 48 8d 54 17 20 8b 4c 24 50 89 0a 48 8b 4c 24 58'))
    c.emit(bytes.fromhex('44 8b 41 1c 44 89 42 04 44 8b 41 3c 44 89 42 08 48 8b 48 44 48 89 4a 0c 8b 48 4c 89 4a 14 41 ff c5 44 89 6f 08'))
    c.label('next_receiver');c.emit(bytes.fromhex('8b 54 24 54'));c.jump(b'\xe9','receiver')
    c.label('invalid');c.emit(bytes.fromhex('83 4f 0c 04'));c.jump(b'\xe9','done')
    c.label('truncated');c.emit(bytes.fromhex('83 4f 0c 02'))
    c.jump(b'\xe9','done')
    c.label('missing');c.emit(bytes.fromhex('83 7c 24 4c 05'));c.jump(b'\x0f\x85','done')
    c.emit(bytes.fromhex('8b ce'));c.call(base+0x251540)
    c.emit(bytes.fromhex('89 07 83 f8 ff'));c.jump(b'\x0f\x84','allocation_failed')
    c.emit(bytes.fromhex('c7 47 0c 01 00 00 00'))
    c.label('done');c.emit(bytes.fromhex('b8 01 00 00 00 48 83 c4 60 41 5d 41 5c 5f 5e 5b c3'))
    c.label('allocation_failed');c.emit(bytes.fromhex('b8 09 00 00 00 48 83 c4 60 41 5d 41 5c 5f 5e 5b c3'))
    return c.finish()
