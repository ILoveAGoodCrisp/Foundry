"""Documented H2+ quick commands and bounded screenshot capture (no Blender API)."""
from dataclasses import dataclass
import math
from pathlib import Path
import struct
import time
import uuid

from .reach_remote_command import PROTOCOLS, encode_expression

GAMES = frozenset({'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'})
LATER = GAMES - {'halo2'}
CORINTH = frozenset({'halo4', 'halo2a'})


@dataclass(frozen=True)
class Command:
    label: str
    group: str
    expression: str
    description: str
    games: frozenset = GAMES


COMMANDS = {
    'TELEPORT': Command('Teleport Player to Camera', 'CAMERA', '(cheat_teleport_to_camera)', 'Move the player to the game camera'),
    'CAMERA_ON': Command('Enable Debug Camera', 'CAMERA', '(director_debug_camera true)', 'Enable the game debug camera'),
    'CAMERA_OFF': Command('Disable Debug Camera', 'CAMERA', '(director_debug_camera false)', 'Leave the game debug camera'),
    'AI': Command('Toggle AI', 'GAMEPLAY', '(ai_enable (not (ai_enabled)))', 'Turn AI on or off using its current engine state'),
    'IGNORE': Command('AI Ignore Players', 'GAMEPLAY', '(ai_disregard (players) true)', 'Make actors disregard the living players'),
    'ACKNOWLEDGE': Command('AI Acknowledge Players', 'GAMEPLAY', '(ai_disregard (players) false)', 'Let actors acknowledge players again'),
    'LIGHTS_ON': Command('Show Dynamic Lights', 'DISPLAY', '(render_lights true)', 'Enable dynamic lighting'),
    'LIGHTS_OFF': Command('Hide Dynamic Lights', 'DISPLAY', '(render_lights false)', 'Disable dynamic lighting'),
    'BREAKABLES': Command('Reset Breakable Surfaces', 'SCENARIO', '(breakable_surfaces_reset)', 'Restore all breakable surfaces for another test'),
    'SAVE': Command('Save Checkpoint', 'SCENARIO', '(game_save)', 'Request a safe checkpoint; the engine may give up after eight seconds'),
    'REVERT': Command('Revert to Checkpoint', 'SCENARIO', '(game_revert)', 'Return to the previous saved checkpoint'),
    'RESTART': Command('Restart Map', 'SCENARIO', '(map_reset)', 'Start the loaded map from the beginning'),
}


def _toggle(key, label, variable, *, master=None, games=GAMES):
    expression = f'(set {variable} (not {variable}))'
    if master:
        expression = f'(begin (set {master} true) {expression})'
    COMMANDS[key] = Command('Toggle ' + label, 'GAMEPLAY' if key in {'DEATHLESS', 'AMMO', 'CLIP'} else 'DISPLAY',
                            expression, 'Toggle ' + label.lower() + ' using its current engine state', games)


for _key, _label, _variable, _master in (
    ('DEATHLESS', 'Deathless Player', 'cheat_deathless_player', None),
    ('AMMO', 'Infinite Ammo', 'cheat_infinite_ammo', None),
    ('CLIP', 'Bottomless Clip', 'cheat_bottomless_clip', None),
    ('COLLISION', 'Object Collision', 'debug_objects_collision_models', 'debug_objects'),
    ('PHYSICS', 'Object Physics', 'debug_objects_physics_models', 'debug_objects'),
    ('TRIGGERS', 'Trigger Volumes', 'debug_trigger_volumes', None),
    ('PATHS', 'AI Paths', 'ai_render_paths', 'ai_render'),
    ('FIRING', 'AI Firing Positions', 'ai_render_firing_positions', 'ai_render'),
):
    _toggle(_key, _label, _variable, master=_master)
_toggle('FIRST_PERSON', 'First-Person Model', 'render_first_person', games=LATER)

# These vary by game or require a user-supplied value.
SPECIAL = {
    'HUD_ON': ('Show HUD', 'DISPLAY', 'Show the player HUD', GAMES),
    'HUD_OFF': ('Hide HUD', 'DISPLAY', 'Hide the player HUD', GAMES),
    'INSTANCE_COLLISION': ('Toggle Instance Collision', 'DISPLAY', 'Show collision for instanced geometry', GAMES),
    'INSTANCE_NAMES': ('Toggle Instance Names', 'DISPLAY', 'Show instanced geometry names', GAMES),
    'WIREFRAME': ('Toggle Wireframe', 'DISPLAY', 'Toggle the game wireframe renderer', frozenset({'halo2'}) | CORINTH),
    'SPEED': ('Apply Game Speed', '', 'Set simulation speed; zero pauses and one is normal speed', GAMES),
    'GRAVITY': ('Apply Gravity', '', 'Set gravity relative to normal Halo gravity', GAMES),
    'BOOKMARK_SAVE': ('Save Camera Bookmark', 'CAMERA', 'Save the game camera in the selected bookmark slot', GAMES),
    'BOOKMARK_LOAD': ('Restore Camera Bookmark', 'CAMERA', 'Restore the game camera from the selected bookmark slot', GAMES),
    'SWITCH': ('Switch BSP / Zone Set', 'SCENARIO', 'Switch to a BSP or zone set from a scenario tag', GAMES),
    'SCREENSHOT': ('Take Screenshot', '', 'Save a screenshot, optionally importing an image reference into Blender', GAMES),
}
ACTION_ITEMS = tuple((key, entry.label, entry.description) for key, entry in COMMANDS.items()) + tuple(
    (key, value[0], value[2]) for key, value in SPECIAL.items())


def available(game, action):
    return game in (COMMANDS[action].games if action in COMMANDS else SPECIAL.get(action, ('', '', '', ()))[3])


def command(game, action, *, factor=1.0, slot='1', pid=0, destination=''):
    if not available(game, action):
        raise ValueError('This quick command is not available for the selected game')
    if action in COMMANDS:
        expression = COMMANDS[action].expression
    elif action in {'SPEED', 'GRAVITY'}:
        if not math.isfinite(factor) or factor < 0 or (action == 'SPEED' and factor > 10):
            raise ValueError('Use a finite, nonnegative factor (game speed: 0 to 10)')
        expression = f'(set game_speed {factor:.9g})' if action == 'SPEED' else f'(physics_set_gravity {factor:.9g})'
    elif action.startswith('HUD_'):
        function = 'show_hud' if game == 'halo2' else 'hud_show' if game in CORINTH else 'chud_show'
        expression = f'({function} {"true" if action == "HUD_ON" else "false"})'
    elif action.startswith('INSTANCE_'):
        variable = 'debug_instanced_geometry_' + ('names' if action == 'INSTANCE_NAMES' else 'collision_geometry')
        expression = f'(set {variable} (not {variable}))'
        if game not in CORINTH:
            expression = f'(begin (set debug_instanced_geometry true) {expression})'
    elif action == 'WIREFRAME':
        expression = '(set rasterizer_wireframe (not rasterizer_wireframe))' if game == 'halo2' else '(toggle_wireframe)'
    elif action.startswith('BOOKMARK_'):
        if slot not in {'1', '2', '3'} or type(pid) is not int or pid <= 0:
            raise ValueError('Choose a camera bookmark slot and a launched tool')
        verb = 'save' if action == 'BOOKMARK_SAVE' else 'load'
        expression = f'(debug_camera_{verb}_name "foundry_bookmark_{pid}_{slot}")'
    elif action == 'SWITCH':
        # Destinations are validated against the selected tag again by the UI.
        if game == 'halo2':
            if not destination.isdecimal() or not 0 <= int(destination) <= 32767:
                raise ValueError('Choose a valid BSP index')
            expression = f'(switch_bsp {int(destination)})'
        else:
            if not destination or any(c in destination for c in '\\"\r\n\0'):
                raise ValueError('Choose a zone set with a valid script name')
            expression = f'(switch_zone_set "{destination}")'
    else:
        raise ValueError('Use screenshot capture for this action')
    encode_expression(expression, PROTOCOLS[game])
    return expression


def read_destinations(tags_root, source, game):
    """Read actual BSP indices or zone-set names without saving any tags."""
    from .tags.backend import TagDocument, read_only_tags
    root = Path(tags_root).resolve()
    path = (root / source.strip().strip('"')).resolve()
    if not path.is_relative_to(root) or path.suffix.lower() != '.scenario' or not path.is_file():
        raise ValueError('Choose an existing .scenario tag inside the current project tags folder')
    with read_only_tags(), TagDocument(path, tags_root=root, game=game, must_exist=True) as doc:
        result = []
        block = 'structure bsps' if game == 'halo2' else 'zone sets'
        for index, row in enumerate(doc.block(doc.tag.root(), block)):
            if game == 'halo2':
                reference = doc.reference(row, 'structure bsp')
                if reference is not None:
                    result.append((str(index), f'{index}: {reference.ShortName}'))
            else:
                name = str(doc.value(row, 'name'))
                if name:
                    result.append((name, name))
        return tuple(result)


class ScreenshotError(RuntimeError):
    pass


def _tiff_complete(path):
    """Check directory and pixel extents so a stalled partial write is not imported."""
    with path.open('rb') as stream:
        size = path.stat().st_size
        header = stream.read(8)
        if len(header) != 8 or header[:4] not in (b'II*\0', b'MM\0*'):
            return False
        order = '<' if header[:2] == b'II' else '>'
        offset = struct.unpack(order + 'I', header[4:])[0]
        visited = set()
        while offset:
            if offset in visited or len(visited) >= 16 or offset + 2 > size:
                return False
            visited.add(offset)
            stream.seek(offset)
            count = struct.unpack(order + 'H', stream.read(2))[0]
            if count > 4096 or offset + 2 + count * 12 + 4 > size:
                return False
            entries = stream.read(count * 12)
            next_offset = struct.unpack(order + 'I', stream.read(4))[0]
            pixels = {}
            for index in range(count):
                entry = entries[index * 12:(index + 1) * 12]
                tag, kind, length, value = struct.unpack(order + 'HHII', entry)
                unit = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}.get(kind)
                if unit is None:
                    return False
                total = unit * length
                if total > 4 and value + total > size:
                    return False
                if tag not in {273, 279, 324, 325}:
                    continue
                if kind not in {3, 4} or not 0 < length <= 65536:
                    return False
                if total <= 4:
                    data = entry[8:8 + total]
                else:
                    stream.seek(value)
                    data = stream.read(total)
                pixels[tag] = struct.unpack(order + ('H' if kind == 3 else 'I') * length, data)
            offsets, counts = (pixels.get(273), pixels.get(279)) if 273 in pixels else (pixels.get(324), pixels.get(325))
            if not offsets or not counts or len(offsets) != len(counts):
                return False
            if any(start <= 0 or length <= 0 or start + length > size for start, length in zip(offsets, counts)):
                return False
            offset = next_offset
        return bool(visited)


def screenshot(session, timeout=30.0):
    if session.protocol.game not in GAMES:
        raise ValueError('Screenshots require a supported H2+ connection')
    root = Path(session.project_path).resolve()
    name = f'foundry_screenshot_{session.pid}_{uuid.uuid4().hex}'
    expression = f'(screenshot "{name}")'
    encode_expression(expression, session.protocol)
    # Native kits save in the working directory or its screenshots directory.
    paths = tuple(folder / (name + extension) for folder in (root, root / 'screenshots')
                  for extension in ('.tif', '.tiff'))

    def candidates():
        return [p for p in paths if p.is_file() and not p.is_symlink()
                and p.resolve().parent in {root, root / 'screenshots'}]

    def operation(client, deadline):
        if any(p.exists() for p in paths):
            raise ScreenshotError('Screenshot filename already exists; try again')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ScreenshotError('Screenshot request expired before it was sent')
        client.request(expression, remaining)
        previous, stable_since = None, time.monotonic()
        while time.monotonic() < deadline:
            if client.socket.fileno() < 0:
                raise ConnectionError('Disconnected while waiting for the screenshot')
            found = candidates()
            if len(found) > 1:
                raise ScreenshotError('The tool produced multiple screenshot files')
            try:
                path = found[0] if found else None
                stat = path.stat() if path else None
                current = (path, stat.st_size, stat.st_mtime_ns) if stat and stat.st_size > 8 else None
                if current is not None and current == previous:
                    if time.monotonic() - stable_since >= 0.5:
                        # Rendering/writing may finish after the script reply.
                        if _tiff_complete(path):
                            return path
                else:
                    previous, stable_since = current, time.monotonic()
            except (OSError, struct.error):
                previous, stable_since = None, time.monotonic()
            time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        raise ScreenshotError('No completed screenshot was produced; check the selected tool console')

    # Preserve captures, including late files after timeouts. UUIDs prevent reuse.
    return session._submit_operation(operation, timeout)
