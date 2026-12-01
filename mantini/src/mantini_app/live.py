"""Single-owner live workflow. Blocking work stays off Qt's thread.

Only processes launched here are controlled. Commands are serialized, never
replayed after a reconnect, and all actors remain owned by the existing core.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import logging
from pathlib import Path
import time

from foundry_runtime import reach_remote, mouse_capture, game_runtime_patches, object_snapshot_patch
from foundry_runtime.reach_remote_patch import resolve_tool
from mantini_core import remote_mantini as runtime, mantini_live, mantini_tasks as tasks, mantini_spatial
from mantini_core.mantini_spatial import scenario_key
from . import game_support
from . import scenario_playback


@dataclass(frozen=True)
class State:
    pid: int = 0
    connection: str = 'offline'
    status: str = 'Select a project and scenario, then Launch TagTest'
    map_name: str = ''
    ready: bool = False
    busy: bool = False
    running: bool = False
    preview: bool = False
    playback: bool = False  # Capability, separate from a loaded map.
    speed: float = 1.0
    task_index: int = -1
    cycle: int = 0
    error: str = ''
    ai_ignore_player: bool | None = None  # Last confirmed command; None until applied.
    debug_values: tuple = ()
    debug_serial: int = 0
    debug_epoch: int = 0
    debug_status: str = ''
    playlist_index: int = -1
    playlist_count: int = 0
    playlist_cycle: int = 0


def scenario_path(project, value):
    value = str(value).strip().replace('\\', '/')
    if not value:
        raise ValueError('Choose a scenario in Map Setup before launching TagTest.')
    if not value.lower().endswith('.scenario'):
        value += '.scenario'
    relative = runtime.tag_path(project.tags_root, value, 'scenario')
    return relative.removesuffix('.scenario')


def launch_plan(project, scenario):
    if project is None or project.game not in game_support.LIVE_GAMES:
        raise ValueError('Choose an H2, H3, ODST or Reach project for live map controls.')
    root = Path(project.root).resolve()
    # Reach's tools use their kit directories, unlike H2's directory switches.
    # Do not read one set of tags while the engine silently loads another.
    if project.tags_root != (root / 'tags').resolve() or project.data_root != (root / 'data').resolve():
        raise ValueError('Live sessions currently require the editing kit’s own tags and data directories. Custom directories remain available for offline editing.')
    scenario = scenario_path(project, scenario)
    executable = resolve_tool(root, 'tag_test', project.game)
    patches = list(game_runtime_patches.background_patch_records(executable, project.game, 'tag_test'))
    if project.game == 'reach':
        patches.extend(object_snapshot_patch.patch_records(executable, 'reach', 'tag_test'))
    mouse = mouse_capture.prepare(executable, project.game, 'tag_test', unlocked=True)
    return executable, scenario, patches, mouse


class LiveSession:
    def __init__(self, *, ai_ignore_player=True):
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Mantini Live')
        self.state = State()
        self.session = self.project = self.job = None
        self.target_map = ''
        self._poll = None
        self._map_future = self._tick_future = self._follow_future = None
        self._send_load = False
        self._map_deadline = self._map_sent_at = self._next_map_sample = 0
        self._last_map_tick = None
        self._connections = 0
        self._removal_future = self._removed_signature = None
        self._removal_pending = False
        self._preview_attempted = False
        self._performance_map = self._performance_cast = None
        self.ai_ignore_player = bool(ai_ignore_player)
        self._ignore_player_attempted = False
        self._debug_future = None
        self._debug_generation = 0
        self._debug_due = 0
        self._debug_names = ()
        self._auto_debug = True
        self.closed = False
        self.authored = None

    def publish(self, **changes):
        self.state = replace(self.state, **changes)

    def submit(self, action, *args, **kwargs):
        if self.closed:
            raise RuntimeError('Mantini live service has closed')
        return self.executor.submit(self._perform, action, args, kwargs)

    def _perform(self, action, args, kwargs):
        self.publish(busy=True, error='')
        try:
            result = getattr(self, '_' + action)(*args, **kwargs)
            return result
        except Exception as exc:
            logging.exception('Mantini live action: %s', action)
            self.publish(status=str(exc), error=str(exc))
            raise
        finally:
            self.publish(busy=False, running=bool(self.job and not self.job.done))

    def poll(self):
        if not self.closed and (self._poll is None or self._poll.done()):
            self._poll = self.executor.submit(self._update)
        return self.state

    def _launch(self, project, scenario):
        if self.session and self.session.info().state not in {'closed', 'exited', 'error'}:
            raise ValueError('Close this Mantini-owned TagTest before launching another.')
        executable, scenario, patches, mouse = launch_plan(project, scenario)
        self.state = State(busy=True, playback=project.game in {'reach', *scenario_playback.GAMES}, status='Launching verified TagTest…')
        self.authored = None
        self.session = reach_remote.launch([str(executable)], project.root, game=project.game,
            memory_patches=patches, mouse_plan=mouse)
        self.project = project
        self.job = None
        self._connections = 0
        self._begin_map(scenario, send=True)
        self.publish(pid=self.session.pid, connection='connecting', preview=False,
                     status='TagTest launched; waiting for the connection…')
        return self.session.pid

    def _begin_map(self, scenario, *, send):
        self._invalidate_debug(clear=True)
        self._performance_map = self._performance_cast = None
        self.target_map = scenario
        self._send_load = send
        self._map_deadline = time.monotonic() + 180
        self._map_sent_at = self._next_map_sample = 0
        self._last_map_tick = None
        self._map_future = self._tick_future = self._follow_future = None
        self._removal_future = self._removed_signature = None
        self._removal_pending = False
        self._preview_attempted = False
        self._ignore_player_attempted = False
        self.publish(ready=False, task_index=-1, running=False, error='', ai_ignore_player=None)

    def _connected(self):
        if self.session is None or self.session.info().state != 'connected':
            raise ConnectionError('Wait for this app’s TagTest to connect.')

    def _ready(self):
        self._connected()
        if not self.state.ready:
            raise ValueError('Wait for the selected map to finish loading.')
        loaded = mantini_live.loaded_map(self.session)
        if scenario_key(loaded.name) != scenario_key(self.target_map):
            self.publish(ready=False)
            raise ValueError('The loaded map changed. Use Load Map before creating or running a preview.')

    def _wait(self, future, timeout=20):
        return future.result(timeout=timeout)

    def _stop_job(self, remove=False):
        if self.job:
            job, self.job = self.job, None
            self._wait(job.stop(remove=remove), 7)
        elif remove and self.state.playback:
            if self.authored is not None:
                self._wait(self.authored.submit('remove'), 15)
            elif self.project.game == 'reach':
                self._wait(runtime.start(self.session, 'STOP'), 20)

    def _load_map(self, scenario, reset=False):
        self._connected()
        scenario = scenario_path(self.project, scenario)
        if reset and scenario_key(scenario) != scenario_key(self.target_map):
            raise ValueError('Load the selected scenario before resetting it.')
        self._stop_job(remove=True)
        self.authored = None
        self._begin_map(scenario, send=not reset)
        if reset:
            self._map_sent_at = time.monotonic()
            self._map_future = self._game_control('RESET_MAP')
        self.publish(status='Resetting map…' if reset else 'Loading selected map…', preview=False)

    def _require_preview(self):
        if not self.state.playback:
            raise ValueError(game_support.PREVIEW_REASON)

    def _game_control(self, action, **kwargs):
        if self.project.game == 'reach':
            return runtime.control(self.session, action, **kwargs)
        return game_support.control(self.session, self.project, action, **kwargs)

    def _snapshot(self, names=()):
        return (mantini_live.debug_snapshot(self.session, names or self._debug_names)
                if self.project.game == 'reach' else game_support.snapshot(self.session))

    def _make_spec(self, setup, item):
        self._require_preview()
        info = runtime.read_character(self.project.tags_root, setup.get('character', ''), game='reach')
        origin = runtime.Point(**setup.get('origin', {'from_camera': True}))
        destination = runtime.Point(**setup.get('destination', {'x': 3.0}))
        spec = runtime.PreviewSpec(info.character, weapon=setup.get('weapon', ''),
            variant=setup.get('variant', ''), team=setup.get('team', 'default'),
            vehicle=setup.get('vehicle', ''), vehicle_variant=setup.get('vehicle_variant', ''),
            secondary_weapon=setup.get('secondary_weapon', ''), origin=origin, destination=destination,
            count=item.main_count,
            origin_offset=mantini_spatial.profiles(self.project.root).get(scenario_key(self.target_map), (0, 0)))
        if spec.variant and spec.variant not in info.variants:
            raise ValueError('The selected variant is not available on this character. Refresh its tags.')
        return spec, info

    def _check_scenario(self, item):
        # A legacy preset can require authored point sets/objectives. Do not run
        # it against a different map just because another map is connected.
        for value in (item.scenario, item.objective_scenario):
            if value and scenario_key(value) != scenario_key(self.target_map):
                raise ValueError('This job requires a different scenario. Load its map or update Map Setup first: ' + value)

    def _preview(self, setup, item, squad=''):
        self._ready()
        if self.job and not self.job.done:
            raise ValueError('Stop the current tasks before respawning the preview.')
        self._check_scenario(item)
        if self.project.game in scenario_playback.GAMES:
            return self._authored_preview(setup, item, squad=squad)
        self._performance_cast = None
        self.publish(status='Creating preview…')
        spec, info = self._make_spec(setup, item)
        definitions = tuple(s.bind(spec) for s in item.squads)
        requested = (tasks.Task('SPAWN_SQUAD', target=squad),) if squad else ()
        needed = tasks.referenced_squads(replace(item, tasks=requested, squads=definitions), (spec.origin, spec.destination))
        selected = {s.name: s for s in definitions if s.name in needed}
        for name in needed:
            if name not in selected or not selected[name].ready:
                raise ValueError('Configure referenced squad: ' + name)
        spec = replace(spec, squads=tuple(replace(s.spec(), auto_spawn=True) if squad else s.spec() for s in selected.values()))
        self._removed_signature = None
        self._removal_pending = False
        self._preview_attempted = True
        future = runtime.start(self.session, 'CREATE', spec=spec)
        # Once CREATE is queued, the completed job no longer controls cleanup
        # of the replacement preview (including a lost CREATE reply).
        self.job = None
        self.publish(playlist_index=-1, playlist_count=0, playlist_cycle=0)
        text = self._wait(future)
        self._wait(runtime.start(self.session, 'WEAPON_UP', weapon_up=setup.get('weapon_up', True)))
        self.publish(status=text, preview=True, task_index=-1)
        return info

    def _run(self, setup, item):
        self._ready()
        if self.job and not self.job.done:
            raise ValueError('Stop the current tasks before starting a new job.')
        self._check_scenario(item)
        if self.project.game in scenario_playback.GAMES:
            return self._authored_preview(setup, item, run=True)
        self._performance_cast = None
        self.publish(status='Checking task set and character tags…')
        spec, info = self._make_spec(setup, item)
        # Constructor validates dependencies before submitting CREATE.
        self._preview_attempted = True
        self.job = tasks.Job(self.session, spec, info, item, weapon_up=setup.get('weapon_up', True))
        self._removed_signature = None
        self._removal_pending = False
        self.publish(status=self.job.status, running=True, task_index=0, cycle=1, playlist_index=-1, playlist_count=0, playlist_cycle=0)
        return info

    def _authored_preview(self, setup, item, *, squad='', run=False):
        if self.authored is None:
            self.authored = scenario_playback.Preview(self.session, self.project, self.target_map + '.scenario')
        if squad:
            setup = dict(setup, scenario_squad=squad)
        if run:
            self.job = scenario_playback.Job(self.authored, setup, item)
            self.publish(status=self.job.status, running=True, task_index=0, cycle=1)
        else:
            preview_item = replace(item, tasks=(tasks.Task('WAIT'),), loop=False, restart_on_death=False, respawn_each_pass=False)
            _, bindings, _ = scenario_playback.prepare(self.authored, setup, preview_item)
            self._wait(self.authored.submit('spawn', bindings, setup.get('weapon_up', True)), 15)
            self.job = None
            self.publish(status='Preview created from scenario squad', preview=True, task_index=-1)
        self.publish(playlist_index=-1, playlist_count=0, playlist_cycle=0)
        self._preview_attempted = True
        definitions = scenario_playback.catalog(self.project, self.target_map + '.scenario')
        characters = definitions.get(setup.get('scenario_squad', ''), ())
        return runtime.read_character(self.project.tags_root, characters[0], game=self.project.game) if len(characters) == 1 else None

    def _run_playlist(self, project, setup, entries, loop=False):
        from mantini_core import mantini_playlist
        self._ready()
        if self.project.game != 'reach':
            raise ValueError('H3/ODST currently support individual task sets; playlist playback is not yet ported')
        if project != self.project:
            raise ValueError('The playlist belongs to a different project.')
        if self.job and not self.job.done:
            raise ValueError('Stop the current tasks before starting a playlist.')
        mantini_playlist.validate(entries)
        items = tuple(tasks.read(entry.path) for entry in entries)
        for index, item in enumerate(items):
            try:
                self._check_scenario(item)
            except ValueError as exc:
                raise ValueError(f'Playlist entry {index+1} — {item.name}: {exc}') from exc
        self.publish(status='Checking every playlist entry…')
        spec, info = self._make_spec(setup, items[0])
        job = mantini_playlist.Job(self.session, spec, info, entries, loop=loop,
            weapon_up=setup.get('weapon_up', True), task_sets=items, start=False)
        bindings = tuple(dict.fromkeys(binding for prepared in job.prepared for binding in prepared.bindings))
        if bindings:
            self._wait(runtime.check_objectives(self.session, bindings), 7)
        self._ready()
        job.start()
        self.job = job
        self._performance_cast = None
        self._preview_attempted = True
        self._removed_signature = None
        self._removal_pending = False
        self.publish(status=job.status, running=True, task_index=0, cycle=1,
            playlist_index=0, playlist_count=len(items), playlist_cycle=1)
        return info

    def _stop(self, remove=False):
        self._connected()
        if self.authored is not None:
            if self.job:
                self.job.done = True
            text = self._wait(self.authored.submit('remove' if remove else 'stop'), 15)
            self.publish(status=text, running=False, preview=bool(self.authored.owned), task_index=-1)
            return
        self._stop_job(remove=remove)
        if not remove and getattr(getattr(self.session, '_mantini_state', None), 'rig', None):
            self._wait(runtime.start(self.session, 'CANCEL_MOVEMENT'))
            rig = self.session._mantini_state.rig
            if rig.performance_id is not None:
                self._wait(runtime.start(self.session, 'PERFORMANCE_STOP'))
            aliases = dict.fromkeys(m.alias for m in (rig, *rig.children) if m.actor_handle is not None)
            errors = []
            for alias in aliases:
                try:
                    self._wait(runtime.start(self.session, 'TASK', task=tasks.Task('STOP_ANIMATION', target=alias)))
                except Exception as exc:
                    errors.append(f'{alias}: {exc}')
            if errors:
                raise RuntimeError('Tasks stopped; some animation stops could not be confirmed: ' + '; '.join(errors))
        if remove:
            self._removal_pending = True
        self.publish(status='Removal queued; resume simulation if paused' if remove else 'Tasks stopped; preview retained',
                     running=False, task_index=-1)

    def _removal_check(self):
        if self.authored is not None:
            def check(client, deadline):
                return not self.authored.owned, None
            return self.session._submit_operation(check, 5)
        state = getattr(self.session, '_mantini_state', None)
        rig = state.rig if state else None
        members = (rig, *rig.children) if rig else ()
        expressions = tuple(expression for m in members for expression in (
            m.object_expression if m.actor_handle is not None else None,
            m.vehicle_expression if m.vehicle_handle is not None else None) if expression)
        signature = (id(rig), expressions)
        def operation(client, deadline):
            for expression in expressions:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError('Preview removal check timed out')
                result = client.request(f'(object_get_health {expression})', left)
                if result.type_id != 6:
                    raise ValueError('Unexpected response while checking preview removal')
                if result.value >= 0:
                    return False, signature
            return True, signature
        return self.session._submit_operation(operation, 5)

    def _control(self, action, **kwargs):
        if action == 'SPEED':
            self._connected()  # Resume must remain available after a paused reconnect.
        else:
            self._ready()
        self._invalidate_debug()
        if action in {'FOLLOW', 'STATUS'}:
            self._require_preview()
            value = self._wait(runtime.start(self.session, action))
        else:
            value = self._wait(self._game_control(action, **kwargs))
        if action == 'SPEED':
            self.publish(speed=kwargs['speed'])
        self.publish(status=str(value))
        return value

    def _invalidate_debug(self, clear=False):
        self._debug_generation += 1
        if self._debug_future:
            self._debug_future[0].cancel()
        self._debug_future = None
        self._debug_due = 0
        if clear:
            self.publish(debug_values=(), debug_epoch=self.state.debug_epoch + 1,
                         debug_status='Waiting for a loaded map')

    def _debug_options(self, auto, names):
        self._auto_debug = bool(auto)
        self._debug_names = tuple(dict.fromkeys(name for name in names if name))[:256]

    def _accept_debug(self, values):
        self.publish(debug_values=tuple(values.items()), debug_serial=self.state.debug_serial + 1,
                     speed=values.get('speed', self.state.speed), debug_status='Settings refreshed from TagTest' if self.project.game == 'reach' else 'Speed refreshed; other settings require Reach')
        self._debug_due = time.monotonic() + 3
        return values

    def _refresh_debug(self, names=()):
        self._connected()
        loaded = mantini_live.loaded_map(self.session)
        if not loaded.name or scenario_key(loaded.name) != scenario_key(self.target_map):
            raise ValueError('Wait for the selected map to finish loading before refreshing settings.')
        self._invalidate_debug()
        values = self._wait(self._snapshot(names), 12)
        return self._accept_debug(values)

    def _poll_debug(self, now):
        if self._debug_future:
            future, generation, connections = self._debug_future
            if not future.done():
                return
            self._debug_future = None
            if generation != self._debug_generation or connections != self.session.info().connections:
                return
            try:
                self._accept_debug(future.result())
            except Exception as exc:
                # Optional readback must not mark a usable map/preview unready.
                self.publish(debug_status='Readback unavailable: ' + str(exc))
                self._debug_due = now + 5
        if self._auto_debug and now >= self._debug_due:
            # Keep long actor operations ahead of background diagnostics.
            if self.job and not self.job.done and self.job.future and not self.job.future.done():
                return
            try:
                self._debug_future = (self._snapshot(),
                    self._debug_generation, self.session.info().connections)
                self._debug_due = now + 3
            except Exception as exc:
                self.publish(debug_status='Readback unavailable: ' + str(exc))
                self._debug_due = now + 5

    def _blend_input(self, channel, horizontal, vertical, identity):
        self._require_preview()
        self._ready()
        if identity != (self.state.pid, self.state.debug_epoch):
            raise ValueError('The tool or map changed; drag the blend pad again after loading.')
        self._invalidate_debug()
        result = self._wait(mantini_live.blend_input(self.session, channel, horizontal, vertical), 4)
        # HaloScript's begin returns its final set expression: the real-valued
        # vertical input, rather than a void command acknowledgement.
        if result.type_id != 6 or abs(result.value - round(vertical, 2)) > .00001:
            raise ValueError('The tool did not confirm the blend input')
        self._debug_due = time.monotonic() + 3
        return 'Blend input applied'

    def _spatial_context(self, project, scenario, expected=None):
        self._require_preview()
        from mantini_core import mantini_spatial_native as native
        self._ready()
        if project != self.project:
            raise ValueError('The picker and TagTest belong to different projects.')
        stamp = (self.session.pid, self.state.debug_epoch, self.session.info().connections,
                 native.map_snapshot(self.session, scenario))
        if expected is not None and expected != stamp:
            raise ValueError('The game connection or map changed. Capture or pick again.')
        return stamp

    def _capture_spatial(self, project, scenario):
        from foundry_runtime import remote_camera, remote_quick
        stamp = self._spatial_context(project, scenario)
        before = remote_camera.camera_values(self._wait(remote_camera.read(self.session), 7))
        path = self._wait(remote_quick.screenshot(self.session), 32)
        warning = ''
        try:
            after = remote_camera.camera_values(self._wait(remote_camera.read(self.session), 7))
            if max(abs(a-b) for a, b in zip(before, after)) > 1e-5:
                logging.info('Screenshot camera moved: before=%s after=%s', before, after)
                raise ValueError('The camera moved during capture. Hold the view still and capture again for 3D picking.')
        except Exception as exc:
            before, warning = None, str(exc)
        self._spatial_context(project, scenario, stamp)
        return dict(path=str(path), camera=before, stamp=stamp, warning=warning)

    def _pick_spatial(self, project, scenario, *, ray=None, world=None, distance=1000, reference=None, expected=None):
        from mantini_core import mantini_spatial_native as native, mantini_references
        stamp = self._spatial_context(project, scenario, expected)
        if reference is not None:
            hit = self._wait(mantini_references.pick(self.session, reference, ray=ray, world=world,
                distance=distance, expected=stamp[-1]), 7)
            world, local = (hit.world, hit.local) if hit is not None else (None, None)
        elif ray is not None:
            world = self._wait(native.collision(self.session, *ray, distance=distance, expected=stamp[-1]), 7)
            local = None
        else:
            raise ValueError('Choose a collision ray or an object-relative point.')
        self._spatial_context(project, scenario, stamp)
        return dict(world=world, local=local, stamp=stamp)

    def _markers(self, project, scenario, point):
        from mantini_core import mantini_references
        stamp = self._spatial_context(project, scenario)
        names, loaded = self._wait(mantini_references.live_markers(self.session, point), 12)
        self._spatial_context(project, scenario, stamp)
        if loaded != stamp[-1]:
            raise ValueError('The map changed during marker lookup. Read Live again.')
        return names, stamp

    def _performance_load(self, project, request):
        request.verify()
        if self.session is None or self.session.info().state in {'closed', 'exited', 'error'}:
            self._launch(project, request.scenario)
        else:
            if project != self.project:
                raise ValueError('The open performance belongs to a different project.')
            self._load_map(request.scenario)
        self._performance_map = (scenario_key(request.scenario), request.hashes)

    def _performance_stop(self, owner):
        self._connected()
        result = self._wait(runtime.start(self.session, 'PERFORMANCE_STOP', owner=owner))
        self.publish(status=result)

    def _performance(self, action, request):
        self._ready()
        if self.job and not self.job.done:
            raise ValueError('Stop the current task set before controlling a performance.')
        request.verify()
        signature = (scenario_key(request.scenario), request.hashes)
        if signature != self._performance_map or signature[0] != scenario_key(self.target_map):
            raise ValueError('Use Load Saved Scenario in the Performance tab before casting or playing these definitions.')
        if action == 'PREVIEW':
            if request.spec is None:
                raise ValueError('Configure the preview cast first.')
            self.job = None
            self._performance_cast = None
            self._preview_attempted = True
            self._removed_signature = None
            self._removal_pending = False
            result = self._wait(runtime.start(self.session, 'CREATE', spec=request.spec, owner=request.owner, timeout=45), 50)
            self._performance_cast = (request.owner, request.spec)
            self.publish(preview=True)
        elif action == 'PLAY':
            if self._performance_cast != (request.owner, request.spec) or self._removal_pending or not self.state.preview:
                raise ValueError('Create Preview Cast after changing its setup or removing it.')
            result = self._wait(runtime.start(self.session, 'PERFORMANCE_PLAY', owner=request.owner,
                performance=request.performance, scenario_cast=request.squads, timeout=30), 35)
        else:
            from foundry_runtime.reach_model import quote
            if action == 'RECOMPILE':
                expression = '(script_recompile)'
            elif action in {'ACTIVATE', 'STOP_SELECTED'}:
                if not request.performance:
                    raise ValueError('Select a performance.')
                command = 'thespian_performance_activate' if action == 'ACTIVATE' else 'thespian_performance_kill_by_name'
                expression = f'({command} {quote(request.performance)})'
            elif action in {'SPAWN_SQUAD', 'ERASE_SQUAD'}:
                if not request.squad:
                    raise ValueError('Select a scenario squad.')
                expression = f'({"ai_place" if action == "SPAWN_SQUAD" else "ai_erase"} {quote(request.squad)})'
            else:
                raise ValueError('Unknown performance action.')
            self._wait(self.session.submit(expression, timeout=30), 35)
            result = {'RECOMPILE': 'Scenario scripts recompiled', 'ACTIVATE': 'Existing cast activated',
                'STOP_SELECTED': 'Selected performance stopped', 'SPAWN_SQUAD': 'Scenario squad spawned',
                'ERASE_SQUAD': 'Scenario squad erased'}[action]
        self.publish(status=str(result))
        return result

    def _set_ignore_player(self, enabled):
        self.ai_ignore_player = bool(enabled)
        self._ignore_player_attempted = False
        self.publish(ai_ignore_player=None)
        if self.state.ready:
            self._ready()
            self._apply_ignore_player()
            self.publish(status='AI ignores players' if enabled else 'AI acknowledges players')
        else:
            self.publish(status='AI player setting saved; applies when the map is ready')

    def _apply_ignore_player(self):
        # Apply once per load/reconnect, or explicit toggle. A failed/uncertain
        # command is reported, not silently retried every polling tick.
        self._ignore_player_attempted = True
        value = 'true' if self.ai_ignore_player else 'false'
        result = self._wait(self.session.submit(f'(ai_disregard (players) {value})', timeout=5), 6)
        if result.type_id != 4:
            raise ValueError('Unexpected reply to AI Ignore Player')
        self.publish(ai_ignore_player=self.ai_ignore_player)

    def _reconnect(self):
        if not self.session:
            raise ValueError('Launch TagTest first.')
        if self.job and not self.job.done:
            if self.session.info().state == 'connected':
                self._stop_job()
            else:
                self.job.future.cancel()
                self.job.done = True
        self._invalidate_debug(clear=True)
        self.session.reconnect()
        self._ignore_player_attempted = False
        self.publish(ready=False, ai_ignore_player=None, status='Reconnecting; tasks will not resume automatically')

    def _update(self):
        try:
            self._update_session()
        except Exception as exc:
            logging.exception('Mantini live polling')
            self.publish(status=str(exc), error=str(exc), ready=False)

    def _update_session(self):
        if self.session is None:
            return
        info = self.session.info()
        self.publish(connection=info.state)
        if info.state in {'error', 'exited', 'closed'}:
            if self.state.debug_values or self._debug_future:
                self._invalidate_debug(clear=True)
            if self.job:
                self.job.future.cancel()
                self.job.done = True
            self._map_deadline = 0
            self.publish(ready=False, preview=False, running=False, status=info.detail)
            return
        if self.job and not self.job.done:
            self.job.pump()
            current = getattr(self.job, 'current', self.job)
            playlist = hasattr(self.job, 'sets')
            self.publish(status=self.job.status, running=not self.job.done,
                         task_index=min(current.index, len(current.task_set.tasks)-1), cycle=current.cycle,
                         playlist_index=min(self.job.index, len(self.job.sets)-1) if playlist else -1,
                         playlist_count=len(self.job.sets) if playlist else 0,
                         playlist_cycle=self.job.cycle if playlist else 0)
        if info.state != 'connected':
            self.publish(ready=False)
            if self._map_deadline and time.monotonic() > self._map_deadline:
                self._map_deadline = 0
                self._send_load = False
                self.publish(status='TagTest did not become ready. Check its window, then Reconnect or Load Map.', error='Connection timed out')
            return
        if self._connections and info.connections != self._connections:
            self._invalidate_debug(clear=True)
            self._ignore_player_attempted = False
            self.publish(ready=False, ai_ignore_player=None, status='Connection changed; tasks were not replayed. Check the map and Run again.')
        self._connections = info.connections
        now = time.monotonic()
        if self._map_deadline and now > self._map_deadline:
            self._map_deadline = 0
            self._send_load = False
            self.publish(ready=False, status='Map load timed out. Check TagTest’s window, then try Load Map.', error='Map load timed out')
        if self._send_load:
            self._send_load = False  # Exactly one load request, including timeout/reconnect.
            self._map_sent_at = now
            self._map_future = self._game_control('LOAD_MAP', scenario=self.target_map + '.scenario')
            self.publish(status='Loading ' + self.target_map + '…')
        if self._map_future:
            if not self._map_future.done():
                return
            try:
                self._map_future.result()
            except (TimeoutError, ConnectionError, OSError) as exc:
                logging.info('Map transition; waiting for the actual loaded map: %s', exc)
            finally:
                self._map_future = None
        if now < self._next_map_sample:
            return
        self._next_map_sample = now + .5
        try:
            loaded = mantini_live.loaded_map(self.session)
        except (OSError, ValueError):
            self.publish(ready=False)
            return  # Native map data can be briefly inconsistent during load.
        self.publish(map_name=loaded.name)
        matches = scenario_key(loaded.name) == scenario_key(self.target_map) and bool(loaded.name)
        if not matches:
            if self.state.debug_values or self._debug_future:
                self._invalidate_debug(clear=True)
            self._preview_attempted = False
            self._ignore_player_attempted = False
            if self.state.ready or self.job and not self.job.done:
                if self.job:
                    self.job.future.cancel()
                    self.job.done = True
                self.publish(status='Map changed; tasks stopped. Load the selected map before running again.', running=False)
            self.publish(ready=False, preview=False, ai_ignore_player=None)
        if self._tick_future and self._tick_future.done():
            try:
                result = self._tick_future.result()
                tick = int(result.value)
                if matches and tick > 0 and now - self._map_sent_at > 1:
                    if self._last_map_tick is not None and (tick > self._last_map_tick or self.state.ready):
                        if self._map_deadline or not self.state.ready:
                            message = ('Map ready — choose Scenario Squad, then Create / Respawn or Run Tasks'
                                if self.project.game in scenario_playback.GAMES else
                                'Map ready — choose a character, then Create / Respawn or Run Tasks' if self.state.playback else
                                'Map ready — map, camera and speed controls available; actor playback is not yet supported')
                            self.publish(status=message, error='')
                        self.publish(ready=True)
                        self._map_deadline = 0
                    self._last_map_tick = tick
            except (OSError, ValueError, TimeoutError, ConnectionError):
                self.publish(ready=False)
            finally:
                self._tick_future = None
        if matches and self._tick_future is None:
            self._tick_future = self.session.submit('(game_tick_get)', timeout=5)
        if self.state.ready and not self._ignore_player_attempted:
            try:
                self._apply_ignore_player()
            except Exception as exc:
                logging.exception('Could not apply AI Ignore Player')
                self.publish(status='Could not apply AI Ignore Player; toggle it to retry: ' + str(exc), error=str(exc))
        if self._map_deadline and now > self._map_deadline:
            self._map_deadline = 0
            self.publish(ready=False, status='Map load timed out. Check TagTest’s window, then try Load Map.', error='Map load timed out')
        state = getattr(self.session, '_mantini_state', None)
        members = (state.rig, *state.rig.children) if state and state.rig else ()
        signature = (id(state.rig) if state else id(None), tuple(expression for m in members for expression in (
            m.object_expression if m.actor_handle is not None else None,
            m.vehicle_expression if m.vehicle_handle is not None else None) if expression))
        if self._removal_future and self._removal_future.done():
            try:
                gone, expected = self._removal_future.result()
                if gone and signature == expected:
                    self._removed_signature = expected
                    self._removal_pending = False
                    self.publish(status='Preview removed')
            except Exception as exc:
                self.publish(status='Could not confirm removal; use Remove Preview again: ' + str(exc))
                self._removal_pending = False
            self._removal_future = None
        if self._removal_pending and self._removal_future is None:
            self._removal_future = self._removal_check()
        self.publish(preview=self._preview_attempted and signature != self._removed_signature and any(m.actor_handle is not None or m.vehicle_handle is not None
            or m.actor_pending or m.vehicle_pending or m.created and not m.ready for m in members))
        if self.authored is not None:
            self.publish(preview=self.state.ready and bool(self.authored.owned))
        # Following/chasing continues after a job finishes, just as in Blender.
        if self._follow_future and self._follow_future.done():
            try:
                self._follow_future.result()
            except Exception as exc:
                self.publish(status='Live following stopped: ' + str(exc), error=str(exc))
            self._follow_future = None
        rig = runtime.live_rig(self.session)
        if self.state.ready and rig and self._follow_future is None:
            self._follow_future = runtime.start(self.session, 'LIVE', expected_rig=rig, timeout=3)
        if matches and self._last_map_tick is not None:
            self._poll_debug(now)

    def _close_tool(self):
        self._shutdown(terminate=True)

    def _shutdown(self, terminate=False):
        self._invalidate_debug(clear=True)
        session = self.session
        try:
            if session and session.info().state == 'connected':
                try:
                    if self.state.speed == 0:
                        self._wait(self._game_control('SPEED', speed=1))
                    self._stop_job(remove=True)
                    if not terminate:
                        # Deletion completes on the next game tick. Do not leave
                        # the app's paused actors stranded when detaching.
                        until = time.monotonic() + 3
                        while time.monotonic() < until:
                            if self._wait(self._removal_check(), 6)[0]:
                                break
                            time.sleep(.05)
                except Exception:
                    logging.exception('Preview cleanup during close')
            if terminate and session and session.process.h:
                session.process.terminate()  # Only the child this controller launched.
        finally:
            if session:
                session.close()
            self.session = self.project = self.job = None
            self._map_deadline = 0
            self.state = State(status='TagTest closed' if terminate else 'Detached; TagTest left open')

    def finish(self):
        self.closed = True
        self.executor.shutdown(wait=False, cancel_futures=True)
