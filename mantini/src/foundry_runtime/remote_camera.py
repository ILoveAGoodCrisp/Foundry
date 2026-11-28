"""Camera transfers over a tool's existing HaloScript session; no Blender API.

The native save function supplies camera data through a uniquely named file.
Never reuse the legacy debug-menu file or accept another request's output.
"""
import math
from pathlib import Path
import struct
import time
import uuid

from foundry_runtime.reach_remote_command import PROTOCOLS, encode_expression

NAMED_GAMES = frozenset({'halo2', 'halo3', 'halo3odst'})
SIMPLE_GAMES = frozenset({'halo1', 'reach', 'halo4', 'halo2a'})

# Native command 2 serializes an observer result, omitting its padding bytes.
# (encoded data size, encoded forward-vector offset). The receiver uses only
# position, forward, up and FOV; all other observer fields are zero. H2 has a
# smaller observer, H3 includes its short/byte fields, and ODST+ omit padding.
_CAMERA_LAYOUTS = {
    'halo2': (84, 32), 'halo3': (112, 40), 'halo3odst': (110, 38),
    'reach': (111, 38), 'halo4': (123, 38), 'halo2a': (123, 38),
}


class CameraTransferError(RuntimeError):
    pass


def camera_values(text):
    try:
        values = tuple(float(v) for v in text.lstrip('\ufeff').split())
    except ValueError as exc:
        raise CameraTransferError('The camera contains invalid numbers') from exc
    if len(values) != 10 or not all(math.isfinite(v) for v in values):
        raise CameraTransferError('The camera needs ten finite position, facing, up and FOV values')
    forward, up = values[3:6], values[6:9]
    if not 0 < values[9] < math.pi:
        raise CameraTransferError('The camera field of view must be between 0 and 180 degrees')
    cross = (forward[1] * up[2] - forward[2] * up[1],
             forward[2] * up[0] - forward[0] * up[2],
             forward[0] * up[1] - forward[1] * up[0])
    if (abs(sum(v * v for v in forward) - 1) > 0.001
            or abs(sum(v * v for v in up) - 1) > 0.001
            or abs(sum(a * b for a, b in zip(forward, up))) > 0.001
            or sum(v * v for v in cross) < 1e-12):
        raise CameraTransferError('The camera needs perpendicular unit facing and up vectors')
    return values


def _game(session):
    game = session.protocol.game
    if game not in NAMED_GAMES | SIMPLE_GAMES:
        raise CameraTransferError('Camera Sync requires a supported HaloScript connection')
    return game


def write(session, text, timeout=5.0):
    game = _game(session)
    values = camera_values(text)
    # Reformat parsed numbers so camera text can never inject script syntax.
    # H2's debug director is a separate render-camera override; the native
    # pose setter updates the normal director. Disable that override in H2.
    # Later games need their debug director enabled to leave first person.
    debug = 'false' if game == 'halo2' else 'true'
    command = f'(begin (director_debug_camera {debug}) (debug_camera_load_text "' + ' '.join(f'{v:.9g}' for v in values) + '"))'
    if game == 'halo1':
        # Release campaign/cinematic camera control before taking a free camera.
        pose = encode_camera(text, game)[:-1].decode('ascii')
        command = f'(begin (camera_control false) (debug_camera_load_text "{pose}"))'
    encode_expression(command, PROTOCOLS[game])
    return session.submit(command, timeout=timeout)


def encode_camera(text, game):
    """Encode native camera command 2, which produces no HaloScript reply."""
    values = camera_values(text)
    if game == 'halo1':
        try:
            struct.pack('<10f', *values)
        except (OverflowError, struct.error) as exc:
            raise CameraTransferError('The camera values exceed the game float range') from exc
        return (' '.join(f'{v:.9g}' for v in values)).encode('ascii') + b'\0'
    size, forward_offset = _CAMERA_LAYOUTS[game]
    data = bytearray(size)
    try:
        struct.pack_into('>3f', data, 0, *values[:3])
        struct.pack_into('>7f', data, forward_offset, *values[3:])
    except (OverflowError, struct.error) as exc:
        raise CameraTransferError('The camera values exceed the game float range') from exc
    packet = b'\x01' + data + b'\x02'
    return f'>RCN{len(packet)}:0/'.encode('ascii') + packet


def write_continuous(session, text, timeout=0.1):
    """Replace the unsent pose; timeout bounds sending, not game execution."""
    return session._submit_camera(encode_camera(text, _game(session)), timeout)


def read(session, timeout=5.0):
    game = _game(session)
    root = Path(session.project_path).resolve()
    name = f'foundry_camera_{session.pid}_{uuid.uuid4().hex}'
    function = 'debug_camera_save_name' if game in NAMED_GAMES else 'debug_camera_save_simple_name'
    command = f'({function} "{name}")'
    encode_expression(command, PROTOCOLS[game])

    def candidates():
        paths = {root / f'{name}.txt', root / f'camera_{name}.txt'}
        if game in NAMED_GAMES:
            paths.update(root.glob(f'{name}_*.txt'))
            paths.update(root.glob(f'camera_{name}_*.txt'))
        return [p for p in paths if p.is_file() and not p.is_symlink() and p.resolve().parent == root]

    def operation(client, deadline):
        # UUID collisions must never authorize replacing an existing file.
        if candidates():
            raise CameraTransferError('Camera transfer filename already exists; try again')
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CameraTransferError('Camera sync expired before it was sent; try again')
            client.request(command, remaining)
            while time.monotonic() < deadline:
                if client.closed:
                    raise ConnectionError('Disconnected while reading the game camera')
                paths = candidates()
                if len(paths) > 1:
                    raise CameraTransferError('The tool produced more than one camera snapshot')
                if paths:
                    # Completion normally follows fclose. Never fall back to an
                    # old file if the native command failed to produce a camera.
                    try:
                        with paths[0].open('r', encoding='utf-8-sig') as stream:
                            text = stream.read(4097)
                    except (OSError, UnicodeError) as exc:
                        raise CameraTransferError(f'Cannot read the camera snapshot: {exc}') from exc
                    if len(text) > 4096:
                        raise CameraTransferError('The camera snapshot is too large')
                    camera_values(text)
                    return text
                time.sleep(min(0.02, max(0, deadline - time.monotonic())))
            raise CameraTransferError('No camera snapshot was produced; load a scenario and check the tool console')
        finally:
            # Only this operation's unpredictable filenames are eligible. A late
            # file after a timeout is left alone and cannot match a later request.
            for path in candidates():
                try:
                    path.unlink()
                except OSError:
                    pass

    return session._submit_operation(operation, timeout)
