"""Standalone capabilities and the common H2/H3/ODST map controls.

H3/ODST use authored scenario squads. Reach retains dynamic preview definitions.
"""
import math
import time

from foundry_runtime.reach_model import quote
from foundry_runtime.reach_remote_command import encode_expression
from .settings import GAMES

LIVE_GAMES = frozenset({'halo2', 'halo3', 'halo3odst', 'reach'})
LEGACY_GAMES = LIVE_GAMES - {'reach'}
PREVIEW_REASON = 'Actor spawning and task playback currently require Reach. This game supports map controls; its preview backend has not been ported.'


def description(game):
    name = GAMES.get(game, 'Select a project')
    if game == 'reach':
        return name + ': live preview actors, tasks, vehicles, equipment, performances and 3D picking are available on the verified TagTest build.'
    if game in {'halo3', 'halo3odst'}:
        return (name + ': select a scenario in Map Setup, then select Scenario Squad. Create / Respawn and Run Tasks use ai_place with the authored character, loadout, team and starting locations. The squad must initially be empty.\n\n'
                'Supports multiple actors and named scenario squads, animation sequences/loops, Sleep, Weapon Up, invulnerability, braindead, teams, shields, authored-point teleports, starting profiles and objective/task assignment. Other task targets bind to scenario squads of the same name.\n\n'
                'Movement, vehicles, equipment activation, arbitrary XYZ points, custom scripts, playlists, recovery, Follow Character, full debug readback and live picking still need porting. Unsupported tasks are rejected before spawning. No drop_ai is used. Tags and scenario files are never changed during playback.')
    if game in LEGACY_GAMES:
        detail = ('H2 has no explicit-actor vs_* movement overloads and needs a separate command-script runner.'
                  if game == 'halo2' else 'Its vs_* movement commands are closer to original Mantini, but runtime squad/point creation and cancellable movement still need a game-specific backend.')
        return (name + ': launch TagTest, load/reset maps, pause/speed, free/player camera, AI Ignore Player and live speed readback are available.\n\n'
                + PREVIEW_REASON + '\n\n' + detail + '\n\n'
                'Preset/tag editing remains available. Full camera/debug readback, blend controls, casting, collision picking and follower recovery still require Reach. Live sessions currently use the kit\'s own tags/data folders.')
    return name + ': preset and tag editing only. Live Mantini support has not been enabled.'


def control(session, project, action, *, speed=1., scenario='', **kwargs):
    if session.protocol.game not in LEGACY_GAMES or session.info().state != 'connected':
        raise ValueError('Connect an H2, H3 or ODST TagTest first.')
    if action == 'SPEED':
        if not math.isfinite(speed) or not 0 <= speed <= 10:
            raise ValueError('Game speed must be between 0 and 10')
        expression, message = f'(set game_speed {speed:.9g})', f'Game speed: {speed:g}'
    elif action in {'FREE_CAMERA', 'PLAYER_CAMERA'}:
        # These engines accept director_debug_camera. Reach's camera target
        # signatures differ, so never send its player/object overloads here.
        expression = f'(director_debug_camera {"TRUE" if action == "FREE_CAMERA" else "FALSE"})'
        message = 'Free camera enabled' if action == 'FREE_CAMERA' else 'Player camera restored'
    elif action == 'RESET_MAP':
        expression, message = '(map_reset)', 'Map reset requested'
    elif action == 'LOAD_MAP':
        from .live import scenario_path
        # Halo 2's tag lookup expects engine path separators.
        path = quote(scenario_path(project, scenario)).replace('/', '\\')
        expression = f'(game_start {path})'
        message = 'Map load requested'
    else:
        raise ValueError(PREVIEW_REASON if action in {'FOLLOW', 'STATUS'} else 'This control currently requires Reach.')
    encode_expression(expression, session.protocol)
    def operation(client, deadline):
        result = client.request(expression, max(.01, deadline-time.monotonic()))
        if action == 'SPEED' and (result.type_id != 6 or abs(result.value-speed) > .00001):
            raise ValueError('TagTest did not confirm the requested speed')
        return message
    return session._submit_operation(operation, 5.)


def snapshot(session):
    def operation(client, deadline):
        result = client.request('(begin game_speed)', max(.01, deadline-time.monotonic()))
        if result.type_id != 6 or not math.isfinite(result.value) or not 0 <= result.value <= 10:
            raise ValueError('TagTest did not return a supported game speed')
        return {'speed': result.value, '_camera': 'Speed readback only. Camera and debug-setting readback currently require Reach.'}
    return session._submit_operation(operation, 5.)
