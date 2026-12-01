"""Explicit, guarded player simulation in the verified Reach Sapien host.

Use the same placement and director helpers as Ctrl+Q, without acquiring the
editor's Windows mouse lock. Blender owns all input. These are preview actions;
they never write a scenario or alter its player starting locations.
"""
import struct
import time

from . import sapien_editor, sapien_sync_native as native, remote_camera, remote_quick
from .reach_remote_patch import _Code

HANDLER = 0x2139b38
VTABLE = 0x17fe930
NONE = 0xffffffff


def supported(session):
    return (sapien_editor.supported(session) and getattr(session, 'live_view', False)
            and getattr(session.process, 'sapien_sync_version', 0) == native.VERSION)


def callback(base, address):
    """0 queries the controlled unit, 1 places/plays, 2 releases to the editor.

    1838b0 is Ctrl+Q's native place-at-camera helper (including replacing a
    previous preview unit); 183810 starts simulation without the OS cursor
    lock. 183a40 returns to the editor while retaining the preview unit.
    """
    c = _Code(address)
    c.emit(bytes.fromhex('53 48 83 ec 50 48 8b da'))
    c.rip(b'\x48\x8d\x05', base + VTABLE)
    c.rip(b'\x48\x39\x05', base + HANDLER)
    c.jump(b'\x0f\x85', 'none')
    c.emit(bytes.fromhex('83 f9 02')); c.jump(b'\x0f\x84', 'release')
    c.emit(bytes.fromhex('83 f9 01')); c.jump(b'\x0f\x84', 'place')
    c.emit(bytes.fromhex('85 c9')); c.jump(b'\x0f\x85', 'none')
    c.jump(b'\xe9', 'query')
    c.label('place')
    c.rip(b'\x48\x8d\x0d', base + HANDLER)
    c.emit(bytes.fromhex('ba 01 00 00 00')); c.call(base + 0x1838b0)
    c.call(base + 0x49acd0)
    c.emit(bytes.fromhex('83 f8 ff')); c.jump(b'\x0f\x84', 'none')
    c.emit(bytes.fromhex('8b c8')); c.call(base + 0x49b430)
    c.emit(bytes.fromhex('83 f8 ff')); c.jump(b'\x0f\x84', 'none')
    c.emit(bytes.fromhex('89 44 24 40 8b c8')); c.call(base + 0x1082370)
    c.emit(bytes.fromhex('89 44 24 44 48 8d 4c 24 30 48 8b d3'))
    c.call(base + 0x432320)
    c.emit(bytes.fromhex('48 8d 44 24 30 48 89 44 24 20 c6 44 24 28 00'))
    c.emit(bytes.fromhex('8b 4c 24 44 48 8b d3 4c 8d 43 0c 4c 8d 4b 18'))
    c.call(base + 0x108c1d0)
    c.emit(bytes.fromhex('8b 4c 24 40 48 8d 53 0c 4c 8b c2'))
    c.call(base + 0x10bf7a0)
    # The input user's desired look is separate from the biped's facing.
    # Match Ctrl+Q's 4a66f0 call so the first input tick keeps this direction.
    c.call(base + 0x49acd0)
    c.emit(bytes.fromhex('8b c8')); c.call(base + 0x49b2b0)
    c.emit(bytes.fromhex('8b c8 48 8d 53 0c')); c.call(base + 0x4a66f0)
    c.rip(b'\x48\x8d\x0d', base + HANDLER)
    c.emit(bytes.fromhex('31 d2')); c.call(base + 0x183810)
    c.emit(bytes.fromhex('8b 44 24 40')); c.jump(b'\xe9', 'done')
    c.label('query'); c.call(base + 0x49acd0)
    c.emit(bytes.fromhex('83 f8 ff')); c.jump(b'\x0f\x84', 'none')
    c.emit(bytes.fromhex('8b c8')); c.call(base + 0x49b430)
    c.jump(b'\xe9', 'done')
    c.label('release')
    c.rip(b'\x48\x8d\x0d', base + HANDLER); c.call(base + 0x183a40)
    c.emit(bytes.fromhex('b8 01 00 00 00')); c.jump(b'\xe9', 'done')
    c.label('none'); c.emit(bytes.fromhex('b8 ff ff ff ff'))
    c.label('done'); c.emit(bytes.fromhex('48 83 c4 50 5b c3'))
    return c.finish()


def command(session, action, expected, deadline, *, camera=None):
    if not supported(session):
        raise ValueError('Relaunch a supported Sapien Live View to place the player')
    if action not in (0, 1, 2):
        raise ValueError('Unknown Sapien player action')
    pose=0
    if action==1:
        if camera is None:raise ValueError('Player placement needs a camera pose')
        values=remote_camera.camera_values(' '.join(map(str,camera)))
        pose=session.process.sapien_sync_callback+native.PLAYER_DATA
        session.process.write(pose,struct.pack('<9f',*values[:9]))
    guard = (session.process.base + HANDLER, struct.pack('<Q', session.process.base + VTABLE))
    result, = native.exchange(session, expected, [guard], (), deadline,
                              operations=((40, action, pose, 0, 0),))
    if result == NONE and action != 0:
        raise ValueError('Sapien could not place/control the player; check the scenario player profile')
    return result


class Player:
    def __init__(self, session):
        if not supported(session):
            raise ValueError('This Sapien build has no verified player-placement support')
        self.session = session
        self.expected = session.info().connections, native.model_context(session.process)
        self.closed = False

    def start(self, camera_text):
        values = remote_camera.camera_values(camera_text)
        expression = remote_quick.gameplay_camera_command(self.session.protocol.game)

        def operation(client, deadline):
            if (self.session.info().connections, native.model_context(self.session.process)) != self.expected:
                raise ValueError('The Sapien scenario or connection changed')
            client.request(expression, timeout=max(.001, deadline-time.monotonic()))
            self.session.process._sapien_player_owner = self
            return command(self.session, 1, self.expected, deadline, camera=values)
        return self.session._submit_operation(operation, timeout=10)

    def close(self):
        if self.closed:
            return
        self.closed = True

        def operation(client, deadline):
            process = self.session.process
            if getattr(process, '_sapien_player_owner', None) is not self:
                return
            try:
                # A new map must never receive a stale leave-player request.
                if (self.session.info().connections, native.model_context(process)) == self.expected:
                    command(self.session, 2, self.expected, deadline)
            finally:
                if getattr(process, '_sapien_player_owner', None) is self:
                    process._sapien_player_owner = None
        return self.session._submit_operation(operation, timeout=5)
