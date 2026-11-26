"""Read-only cinematic discovery and bounded playback over a HaloScript session."""
from dataclasses import dataclass
import math
from pathlib import Path
import re
import time

from .reach_remote_command import encode_expression

CLASSIC_GAMES = frozenset({'halo1', 'halo2'})
SUPPORTED_GAMES = frozenset({'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'})
NATIVE_GAMES = frozenset({'halo4', 'halo2a'})
H3_GAMES = frozenset({'halo3', 'halo3odst'})
UTILITY_COMMANDS = {
    'SHOW_SHOT': ('(cinematic_get_shot)', 'Current scene and shot printed in the tool'),
    'REBUILD_LIGHTING': ('(cinematic_lighting_rebuild_all)', 'Cinematic lighting rebuilt (SH only)'),
}


class CinematicError(RuntimeError):
    pass


def playback_available(session):
    if not getattr(session, 'live_view', False):
        return True
    image = getattr(getattr(session, 'process', None), 'image', None)
    return getattr(getattr(image, 'profile', None), 'tool', None) != 'sapien'


@dataclass(frozen=True)
class SceneInfo:
    index: int
    name: str
    shots: int
    header: str = ''
    footer: str = ''
    tag: str = ''


@dataclass(frozen=True)
class CinematicInfo:
    tag: str
    name: str
    game: str
    scenes: tuple[SceneInfo, ...]
    scenario: str = ''
    cinematic_index: int = -1
    bsp_flags: int = -1
    fade: tuple = (0, 0, 0, 0)


@dataclass(frozen=True)
class PreviewCheckpoint:
    context: tuple
    tick: int


@dataclass
class PlaybackState:
    checkpoint: PreviewCheckpoint | None = None
    resume_speed: float | None = None


def _state(session):
    state = getattr(session, 'cinematic_state', None)
    if state is None:
        state = session.cinematic_state = PlaybackState()
    return state


def _core_slot(session):
    slot = f'foundry_cinematic_{session.pid}'
    # Halo 1 saves under the current profile and takes the extension literally.
    if session.protocol.game == 'halo1':
        return slot + '.bin', None
    return slot, Path(session.project_path, 'core', slot + '.bin')


def _core_info(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_mtime_ns, info.st_size


def _save_core(request, slot, path, deadline):
    previous = _core_info(path) if path is not None else None
    # Saving inside the playback expression also saves its running thread.
    saved = request(f'(core_save_name "{slot}")')
    if path is None:
        if saved.value is not True:
            raise CinematicError('Halo 1 could not save the cinematic preview checkpoint')
        return
    while time.monotonic() < deadline:
        stamp = _core_info(path)
        if stamp is not None and stamp != previous and stamp[1] > 0:
            return
        time.sleep(.05)
    raise CinematicError('The tool could not save the cinematic preview checkpoint')


def _require_core(path):
    if path is not None and not path.is_file():
        raise CinematicError('The cinematic preview checkpoint is missing')


def start_classic_preview(session, scenario, entry=None):
    """Save a dedicated core before launching the preview, or restore it on Stop."""
    slot, core = _core_slot(session)
    expected_map = Path(scenario).with_suffix('').as_posix().replace('/', '\\').casefold()
    if entry is not None:
        entry = _identifier(entry)

    def context():
        current = session.process.model_context()
        if current[0].replace('/', '\\').casefold() != expected_map:
            raise CinematicError('Load the linked scenario before using cinematic playback controls')
        return current

    def operation(client, deadline):
        def request(expression, *, wait=True):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CinematicError('Cinematic operation timed out')
            return client.request(expression, remaining, wait_for_completion=wait)

        current = context()
        checkpoint = getattr(session, 'classic_checkpoint', None)
        if entry is None:
            if checkpoint != current:
                raise CinematicError('Play a cinematic preview on this map before using Stop')
            _require_core(core)
            request(f'(core_load_name "{slot}")')
            session.classic_checkpoint = None
            return 'Cinematic preview checkpoint restored'

        if checkpoint == current and request('(camera_time)').value > 0:
            raise CinematicError('Stop the current cinematic preview before starting another')
        session.classic_checkpoint = None
        _save_core(request, slot, core, deadline)
        if context() != current:
            raise CinematicError('The linked scenario changed while saving the cinematic preview checkpoint')
        session.classic_checkpoint = current
        request(f'({entry})', wait=False)
        return 'Cinematic playback requested'

    return session._submit_operation(operation, 30)


def refresh_classic_tag_tests(project_path, tags_root, game, scenario, revision_script, revision):
    from . import reach_remote
    from .halo3_remote_command import ScriptExecutionError
    from .reach_model import quote
    from .remote_quick import loaded_scenario

    timeout = 100.0
    map_name = quote(Path(scenario).with_suffix('').as_posix()).replace('/', '\\')
    reload_command = f'({"map_name" if game == "halo1" else "game_start"} {map_name})'
    revision_command = f'({_identifier(revision_script)})'

    def matches(session):
        try:
            return loaded_scenario(tags_root, session).casefold() == scenario.casefold()
        except (OSError, ValueError):
            return False

    def queue(session):
        token = object()
        session.classic_refresh_token = token

        def operation(client, deadline):
            def current():
                return session.classic_refresh_token is token

            def updated():
                try:
                    reply = client.request(revision_command, max(.001, deadline - time.monotonic()))
                except ScriptExecutionError:
                    return False
                return reply.type_id == 8 and reply.value == revision

            if not current() or not matches(session) or updated():
                return False
            if not current() or not matches(session):
                return False
            # Map Reset reuses the loaded tags and script source. Reload the
            # linked scenario from disk so the engine compiles the new export.
            session.classic_checkpoint = None
            client.request(reload_command, max(.001, deadline - time.monotonic()))
            while current() and time.monotonic() < deadline:
                if matches(session) and updated():
                    return True
                time.sleep(.15)
            if current():
                raise CinematicError('Tag Test did not load the cinematic export')
            return False

        future = session._submit_latest_operation(('cinematic_export_refresh', scenario.casefold()), operation, timeout)
        session.classic_refresh = future

        def finished(result):
            if result.cancelled() or session.classic_refresh_token is not token:
                return
            try:
                if result.result():
                    print(f'--- Tag Test ({session.pid}) reloaded {scenario} with the updated cinematic data')
            except Exception as error:
                print(f'Warning: Tag Test ({session.pid}) did not refresh {scenario}: {error}')

        future.add_done_callback(finished)
        if session.live_view:
            from ..tools.game_view import expect_frame_pause
            expect_frame_pause(session, future, timeout=timeout)

    for info in reach_remote.sessions(project_path):
        if info.game != game or info.state != 'connected':
            continue
        try:
            session = reach_remote.get_session(info.pid, project_path=project_path)
            if session.process.image.profile.tool == 'tag_test' and matches(session):
                queue(session)
        except (OSError, RuntimeError, ValueError) as error:
            print(f'Warning: Could not queue the Tag Test refresh: {error}')


def _identifier(name):
    if not re.fullmatch(r'[A-Za-z0-9_!.:+\-]+', name):
        raise CinematicError(f'Unsupported cinematic script name: {name!r}')
    return name


def cinematic_tag(tags_root, source):
    root = Path(tags_root).resolve()
    full = (root / str(source).strip().strip('"')).resolve()
    if not full.is_relative_to(root) or full.suffix.lower() != '.cinematic':
        raise CinematicError('Choose a .cinematic tag inside this project tags folder')
    if not full.is_file():
        raise CinematicError(f'Export or select an existing cinematic tag: {full.name}')
    return full.relative_to(root).as_posix()


def read_info(tags_root, source, game):
    from ..tags.backend import TagDocument, read_only_tags
    from ..tags.cinematic_import import CinematicImportDocument
    if game not in SUPPORTED_GAMES:
        raise CinematicError('Cinematic tag playback requires Halo 3 or later')
    tag = cinematic_tag(tags_root, source)

    def script(doc, root, name):
        field = root.field(name)
        if field is None:
            return ''
        data = doc.value(field.as_struct(), 'script')
        return bytes(data).decode('utf-8-sig').rstrip('\0').strip()

    with read_only_tags(), CinematicImportDocument(tag, tags_root=tags_root, game=game, must_exist=True) as doc:
        root = doc.tag.root()
        name = _identifier(doc.value(root, 'name') or Path(tag).stem)
        scenes = []
        for index, row in enumerate(doc.block(root, 'scenes')):
            ref = doc.reference(row, 'scene')
            if ref is None:
                raise CinematicError(f'Scene {index + 1} has no cinematic scene tag')
            with TagDocument(ref, tags_root=tags_root, game=game, must_exist=True) as scene:
                scene_root = scene.tag.root()
                scene_name = _identifier(scene.value(scene_root, 'name') or ref.ShortName)
                count = len(scene.block(scene_root, 'shots'))
                scenes.append(SceneInfo(index, scene_name, count,
                    script(scene, scene_root, 'header') if game == 'reach' else '',
                    script(scene, scene_root, 'footer') if game == 'reach' else '',
                    ref.RelativePathWithExtension))
        settings = doc.required_field(root, 'scenario and zone set').as_struct()
        scenario = doc.reference(settings, 'scenario')
        if scenario is not None and not doc.path_exists(scenario):
            # Retail cinematics can reference an omitted *_empty_cinematic scenario.
            # Reuse import's lookup, which requires the replacement to list this cinematic.
            environment = doc.resolve_environment(scenario, doc.value(settings, 'zone set'))
            if environment.scenario:
                scenario = doc.reference_from_path(environment.scenario)
        scenario_path = scenario.RelativePathWithExtension if scenario else ''
        cinematic_index = -1
        if game in H3_GAMES:
            if not scenario or not doc.path_exists(scenario):
                raise CinematicError('Link this cinematic to an existing scenario before playing it')
            with CinematicImportDocument(scenario, tags_root=tags_root, game=game, must_exist=True) as scnr:
                indices = scnr.cinematic_indices(doc.path)
                if not indices:
                    raise CinematicError('The cinematic is not in its scenario cinematic list')
                cinematic_index = indices[0]
        flags, fade = -1, (0, 0, 0, 0)
        if game in NATIVE_GAMES:
            playback = doc.required_field(root, 'cinematic playback').as_struct()
            value = playback.field('bsp zone flags')
            flags = int(value.value) if value is not None else -1
            flags &= 0xffffffff
            if flags >= 0x80000000:
                flags -= 0x100000000
        if game in H3_GAMES:
            color = doc.value(root, 'fade in color')
            fade = (color.red, color.green, color.blue, int(doc.value(root, 'fade in time')))
            if not all(math.isfinite(v) for v in fade):
                raise CinematicError('The cinematic fade contains invalid values')
        return CinematicInfo(tag, name, game, tuple(scenes), scenario_path, cinematic_index, flags, fade)


def selection(info, checked):
    """Map checked scene indices to one-based shots; an empty tuple means all."""
    rows = []
    for scene in info.scenes:
        if scene.index not in checked:
            continue
        shots = tuple(sorted(set(checked[scene.index])))
        if any(type(n) is not int or not 1 <= n <= scene.shots for n in shots):
            raise CinematicError('A selected shot no longer exists; refresh the cinematic')
        rows.append((scene, shots))
    if len(rows) != len(checked):
        raise CinematicError('A selected scene no longer exists; refresh the cinematic')
    if not rows:
        raise CinematicError('Check at least one scene or shot to play')
    return rows


def _h3_cleanup(cinematic_index):
    return ('(begin (cinematic_lights_destroy) '
        '(cinematic_clips_destroy) (cinematic_destroy) (cinematic_stop) '
        f'(camera_control off) (render_exposure_fade_out 0) (cinematic_zone_deactivate {cinematic_index}) '
        '(fade_in 0 0 0 0) (cinematic_show_letterbox_immediate 0))')


def play_command(info, *, checked=None, loop=False):
    name, game = _identifier(info.name), info.game
    rows = selection(info, checked) if checked is not None else None
    if game in NATIVE_GAMES:
        if rows and (len(rows) > 32 or any(scene.shots > 64 for scene, _ in rows)):
            raise CinematicError('Play Checked supports up to 32 scenes with 64 shots each; use Play Cinematic for this tag')
        tokens = [] if rows is None else [len(rows)]
        for scene, shots in rows or ():
            # The native parser builds a 64-bit mask from zero-based indices.
            # Spell out whole scenes too: the stepping path tests the mask,
            # unlike normal playback where an empty mask also means all shots.
            indices = tuple(n - 1 for n in shots) if shots else tuple(range(scene.shots))
            tokens.extend((scene.index, len(indices), *indices))
        spec = ' '.join(str(n) for n in tokens)
        return f'(cinematic_debug_play "{name}" "{spec}" {str(bool(loop)).lower()} {info.bsp_flags})'
    if game in H3_GAMES:
        if info.cinematic_index < 0:
            raise CinematicError('The cinematic must be linked to its scenario')
        if rows is None:
            body = f'({name}_debug)'
        else:
            r, g, b, ticks = info.fade
            if game == 'halo3odst':
                # ODST added begin/end wrappers and dropped the ! from shot names.
                body = f'(begin_{name}_debug) '
            else:
                body = (f'(cinematic_zone_activate_for_debugging {info.cinematic_index}) (sleep 1) '
                    '(camera_control on) (cinematic_start) (set cinematic_letterbox_style 2) '
                    '(cinematic_show_letterbox_immediate 1) (camera_set_cinematic) '
                    f'(cinematic_set (cinematic_tag_reference_get_cinematic {info.cinematic_index})) ')
            body += f'(fade_in {r:g} {g:g} {b:g} {ticks}) '
            prefix = '!' if game == 'halo3' else ''
            for scene, shots in rows:
                scene_name = _identifier(scene.name)
                body += (' '.join(f'({prefix}{scene_name}_sh{n})' for n in shots) if shots else f'(!{scene_name})') + ' '
            body += (f'(cinematic_lights_destroy) (cinematic_clips_destroy) (end_{name}_debug)'
                     if game == 'halo3odst' else _h3_cleanup(info.cinematic_index))
        body += ' (fade_in 0 0 0 0) (cinematic_show_letterbox_immediate 0)'
    elif game == 'reach':
        if rows is None:
            body = f'({name}_debug)'
        else:
            parts = [f'(begin_{name}_debug)']
            for scene, shots in rows:
                scene_name = _identifier(scene.name)
                if not shots:
                    parts.append(f'(!{scene_name})')
                    continue
                parts.append(f'(cinematic_scripting_create_scene {scene.index})')
                if 1 in shots and scene.header:
                    parts.append(scene.header)
                parts.extend(f'({scene_name}_sh{n})' for n in shots)
                if scene.shots in shots and scene.footer:
                    parts.append(scene.footer)
                parts.append(f'(cinematic_scripting_destroy_scene {scene.index})')
            parts.append(f'(end_{name}_debug)')
            # A trailing semicolon comment in a tag script must not swallow
            # the next generated command.
            body = '\n'.join(parts)
    else:
        raise CinematicError('Cinematic tag playback requires Halo 3 or later')
    # Run even a single pass in the native managed loop thread. The request
    # returns immediately so Stop/Pause remain available throughout playback.
    if not loop:
        body += ' (sleep_forever)'
    if '{' in body or '}' in body:
        raise CinematicError('This scene script contains braces that cannot be sent in a loop expression')
    if game in H3_GAMES:
        return f'(loop_it "(begin {body})")'
    # Reach Bonobo uses brace-delimited HS strings for embedded script text,
    # whose header/footer scripts may themselves contain quoted strings.
    return f'(loop_it {{(begin {body})}})'


def start(session, action, info=None, *, checked=None, loop=False, prune=False, reset=False,
          game_camera=False, before_play=None):
    if not playback_available(session):
        raise CinematicError('Cinematic controls are unavailable in Sapien Live View.')
    game = session.protocol.game
    if game not in SUPPORTED_GAMES or (info is not None and info.game != game):
        raise CinematicError('Select a cinematic from the connected tool project')
    if action not in {'PLAY', 'CHECKED', 'STOP', 'PAUSE', 'STEP'} | UTILITY_COMMANDS.keys():
        raise CinematicError('Unknown cinematic action')
    playing = action in {'PLAY', 'CHECKED'}
    resetting = playing and reset
    if playing and info is None:
        raise CinematicError('Select a cinematic first')
    if action == 'STEP' and game not in NATIVE_GAMES:
        raise CinematicError('Cinematic frame stepping requires Halo 4 or 2AMP')
    command = play_command(info, checked=checked if action == 'CHECKED' else None, loop=loop) if playing else None
    state = _state(session)

    def validate(expression):
        if expression:
            try:
                encode_expression(expression, session.protocol)
            except (ValueError, UnicodeError) as exc:
                raise CinematicError('This playback selection is too large or contains unsupported text; select fewer shots') from exc

    validate(command)
    # The caller owns Blender camera writers. Release those on the calling
    # thread after local validation, before the worker can start playback.
    if playing and game_camera and before_play is not None:
        before_play()

    def operation(client, deadline):
        def request(expression):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CinematicError('Cinematic operation timed out; no commands will be replayed')
            return client.request(expression, remaining)

        def speed():
            result = request('game_speed')
            if result.type_id != 6 or not isinstance(result.value, (int, float)) or not math.isfinite(result.value) or result.value < 0:
                raise CinematicError('The tool returned an invalid game speed')
            return result.value

        def ticks():
            result = request('(game_tick_get)')
            if result.type_id != 8 or type(result.value) is not int or result.value < 0:
                raise CinematicError('The tool returned an invalid simulation tick')
            return result.value

        def reload_map(expression, current, failure, *, minimum_tick=1):
            before = ticks() if not current[3] else None
            request(expression)
            # HaloScript acknowledges these commands before the engine reloads.
            while time.monotonic() < deadline:
                try:
                    loaded = session.process.model_context()
                except (OSError, RuntimeError, ValueError):
                    pass  # The map tables may temporarily be unavailable.
                else:
                    if loaded[0] != current[0]:
                        raise CinematicError('The loaded scenario changed during the cinematic preview operation')
                    if loaded != current or before is not None:
                        tick = ticks()
                        # Some engines publish the new map epoch before restoring
                        # its simulation clock from the core.
                        if tick >= minimum_tick and (loaded != current or tick < before):
                            return loaded
                time.sleep(.05)
            raise CinematicError(failure)

        def check_cinematic():
            check = request(f'(cinematic_check_scenario_pruning "{info.name}")')
            if check.type_id != 8 or type(check.value) is not int or check.value not in range(4):
                raise CinematicError('The tool returned an unexpected cinematic readiness result')
            errors = {1: 'Enable game scripting and relaunch the scenario',
                      2: 'The scenario cinematics were pruned; relaunch without pruning',
                      3: 'The cinematic is not attached to the loaded scenario'}
            if check.value in errors:
                raise CinematicError(errors[check.value])

        def resume_owned_pause():
            if state.resume_speed is not None:
                if speed() == 0:
                    request(f'(set game_speed {state.resume_speed:.9g})')
                state.resume_speed = None

        if action in UTILITY_COMMANDS:
            expression, message = UTILITY_COMMANDS[action]
            request(expression)
            return message
        if action == 'PAUSE':
            if game in NATIVE_GAMES:
                request('(cinematic_pause)')
                return 'Cinematic pause/resume command completed'
            previous = speed()
            if previous > 0:
                state.resume_speed = previous  # Retain even if the reply is lost.
                request('(set game_speed 0)')
                return 'Paused simulation for cinematic preview'
            request(f'(set game_speed {state.resume_speed or 1.0:.9g})')
            state.resume_speed = None
            return 'Resumed simulation'
        if action == 'STEP':
            request('(cinematic_step_one_frame)')
            return 'Cinematic step command completed'
        slot, core = _core_slot(session)
        current = session.process.model_context()
        if state.checkpoint is not None and state.checkpoint.context != current:
            state.checkpoint = None
            state.resume_speed = None
        if action == 'STOP' and state.checkpoint is None:
            raise CinematicError('Play a cinematic preview on this map before using Stop')
        if playing and game in H3_GAMES and info.scenario:
            expected = Path(info.scenario.replace('\\', '/')).with_suffix('').as_posix()
            if current[0].replace('\\', '/').casefold() != expected.casefold():
                raise CinematicError('Load the linked scenario before playing this cinematic')
        if state.checkpoint is not None:
            _require_core(core)
        resume_owned_pause()
        if state.checkpoint is not None:
            if game not in NATIVE_GAMES:
                # The loop scheduler survives a core load and can start its script again.
                request('(loop_clear)')
            current = reload_map(f'(core_load_name "{slot}")', current,
                                 'The tool did not restore the cinematic preview checkpoint',
                                 minimum_tick=state.checkpoint.tick)
            state.checkpoint = None
            if action == 'STOP':
                return 'Cinematic preview checkpoint restored'
        if resetting:
            current = reload_map('(map_reset)', current, 'Could not confirm the map reset before preview playback')
        if game in NATIVE_GAMES:
            check_cinematic()
        saved_tick = ticks()
        _save_core(request, slot, core, deadline)
        if session.process.model_context() != current:
            raise CinematicError('The linked scenario changed while saving the cinematic preview checkpoint')
        state.checkpoint = PreviewCheckpoint(current, saved_tick)
        if game in NATIVE_GAMES:
            request(f'(set prune_cinematic_header_footer_scripts {str(bool(prune)).lower()})')
        if game_camera:
            request('(director_debug_camera false)')
        result = request(command)
        if game in NATIVE_GAMES:
            if result.type_id != 5:
                raise CinematicError('The tool returned an unexpected playback result; check its console before retrying')
            if not result.value:
                raise CinematicError('The tool could not start this cinematic; check its console')
        return 'Cinematic playback requested' if not loop else 'Looping cinematic playback requested'

    return session._submit_operation(operation, 45.0 if resetting else 30.0)
