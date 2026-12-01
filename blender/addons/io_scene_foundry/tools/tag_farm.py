"""Shared launch/lifecycle and responsive Blender UI for automatic farms."""
from concurrent.futures import Future
import ctypes
from ctypes import wintypes
from pathlib import Path
import threading
import time

import bpy

from ..game import farm_validation, reach_remote, remote_farm
from .. import utils
from ..game.reach_remote_patch import Image, resolve_tool

_jobs = {}  # One source-cache owner per project, including after UI cancellation.
_operators = {}  # Resources must outlive a modal operator's Blender RNA.


def farm_warning(warnings, name, stage, error):
    message = f'{name} — {stage}: {error}'
    if message not in warnings:
        warnings.append(message)
        utils.print_warning(message)


def validated_bsps(scenario, warnings, selected=None):
    valid = []
    for bsp in farm_validation.validate_bsps(scenario, utils.get_tags_path(), utils.get_game(), selected):
        if bsp.error:
            farm_warning(warnings, bsp.name, 'skipped', bsp.error)
        else:
            valid.append((bsp.index, bsp.name))
    return tuple(valid)


def scenario_path(filepath):
    root = Path(utils.get_tags_path()).resolve()
    path = Path(filepath)
    path = (path if path.is_absolute() else root / path).resolve()
    if path.suffix.lower() != '.scenario' or not path.is_file():
        raise ValueError('Choose an existing scenario tag')
    try:
        return str(path.relative_to(root))
    except ValueError:
        raise ValueError('Choose a scenario inside the current project tags folder') from None


def bsp_choices(path):
    from ..tags.backend import read_only_tags
    from ..tags.scenario import ScenarioMetadataTag
    with read_only_tags(), ScenarioMetadataTag(path=path) as scenario:
        _, rows, _ = scenario._blocks()
        # Preserve real indices, including gaps from unresolved references.
        return [(i, ref.ShortName) for i, row in enumerate(rows)
                if (ref := scenario.reference(row, 'structure bsp')) is not None]


def _close_capture_tool(session):
    """Request a normal close of just the dedicated farm process."""
    user = ctypes.WinDLL('user32', use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]

    @callback_type
    def close(hwnd, unused):
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == session.pid:
            user.PostMessageW(hwnd, 0x10, 0, 0)  # WM_CLOSE; never another editor.
        return True

    user.EnumWindows(close, 0)
    deadline = time.monotonic() + 30
    while session.info().state != 'exited':
        if session.info().state in {'closed', 'error'} or time.monotonic() >= deadline:
            raise RuntimeError('Capture finished, but TagTest did not close. Source files were kept; conversion stopped')
        time.sleep(.1)


class FarmRun:
    def __init__(self, scenario, kind, directory, *, bsps=None, clear=False, warnings=None):
        self.project = str(Path(utils.get_project_path()).resolve())
        self.game = utils.get_game()
        self.key = self.project.casefold()
        if self.key in _jobs:
            raise RuntimeError('A farm is already running for this project')
        self.warnings = warnings if warnings is not None else []
        self.bsps = (validated_bsps(scenario, self.warnings, bsps)
                     if kind == 'imposter' else tuple(bsps or ()))
        if kind == 'imposter' and not self.bsps:
            raise ValueError('No BSPs have valid lightmaps. ' + '; '.join(self.warnings))
        for info in reach_remote.sessions(self.project):
            try:
                previous = reach_remote.get_session(info.pid)
            except ConnectionError:
                continue
            if getattr(previous, '_farm_owner', False):
                raise RuntimeError('Close the previous farm TagTest before starting another capture')
        directory = Path(directory)
        expected = Path(self.project, 'cubemaps' if kind == 'cubemap' else 'imposter_cache')
        if directory.resolve() != expected.absolute() or directory.is_symlink():
            raise ValueError('The capture cache must be inside this project')
        executable = resolve_tool(self.project, 'tag_test', self.game)
        remote_farm.profile_for(Image(executable.read_bytes()), kind)
        from ..game.game_runtime_patches import background_patch_records
        background_patch_records(executable, self.game, 'tag_test')
        from ..game.mouse_capture import prepare
        unlocked = utils.get_launcher_props().start_mouse_unlocked
        prepare(executable, self.game, 'tag_test', unlocked)
        text = remote_farm.init_text(self.game, scenario).encode('ascii')
        self.init = Path(self.project, 'init.txt' if self.game in {'halo3', 'halo3odst'} else 'bonobo_init.txt')
        self.original = self.init.read_bytes() if self.init.exists() else None
        self.written = text
        self.cancelled = threading.Event()
        self.future = Future()
        self.status = 'Launching TagTest and connecting'
        self.session = None
        _jobs[self.key] = self
        try:
            self.init.write_bytes(text)
            if clear and Path(directory).exists():
                utils.clear_directory(directory)
                if directory.exists() and any(directory.rglob('*')):
                    raise OSError('Could not clear the source cache; close tools using those files')
            self.session = utils.run_ek_cmd([executable], True, reach_remote=True,
                                            background_tool='tag_test', mouse_tool='tag_test',
                                            start_mouse_unlocked=unlocked, version_tool='tag_test',
                                            snapshot_tool='tag_test')
            self.session._farm_running = True
            self.session._farm_owner = True
            capture_options = {'warning': self.warning} if kind == 'imposter' else {}
            self.capture = remote_farm.capture(self.session, kind, directory, self.bsps,
                                               self.cancelled, self.progress, **capture_options)
            threading.Thread(target=self._wait, name='Foundry farm', daemon=True).start()
        except Exception:
            if self.session is not None:
                self.session._farm_running = False
            self._restore()
            _jobs.pop(self.key, None)
            raise

    def progress(self, message):
        self.status = message
        print(message)

    def warning(self, name, stage, message):
        farm_warning(self.warnings, name, stage, message)

    def _restore(self):
        # Do not overwrite a subsequent launch or the user's edits.
        if self.init.exists() and self.init.read_bytes() == self.written:
            if self.original is None:
                self.init.unlink()
            else:
                self.init.write_bytes(self.original)

    def _wait(self):
        try:
            result = self.capture.result()
            if self.cancelled.is_set():
                raise RuntimeError('Farm cancelled; TagTest was left open')
            self.progress('Capture complete; closing the farm TagTest')
            _close_capture_tool(self.session)
        except Exception as exc:
            error = exc
        else:
            error = None
        try:
            self._restore()
        except OSError as exc:
            error = error or exc
        finally:
            self.session._farm_running = False
            if self.cancelled.is_set():
                _jobs.pop(self.key, None)
        if error:
            self.future.set_exception(error)
        else:
            self.future.set_result(result)

    def cancel(self):
        self.cancelled.set()
        self.capture.cancel()
        if self.future.done():
            self.release()

    def release(self):
        if _jobs.get(self.key) is self:
            _jobs.pop(self.key, None)

    def wait(self):
        """Synchronous cache-builder API; UI operators use the modal path."""
        try:
            return self.future.result()
        finally:
            self.release()


def _remove(key, *, cancel=False):
    entry = _operators.pop(key, None)
    if not entry:
        return
    _, run, wm, timer, output = entry
    if cancel:
        output.finish("cancelled")
        run.cancel()
    try:
        wm.event_timer_remove(timer)
    except (ReferenceError, RuntimeError, ValueError):
        pass


def _prune():
    for key, (operator, *_rest) in tuple(_operators.items()):
        try:
            valid = bool(operator.as_pointer())
        except ReferenceError:
            valid = False
        if not valid:
            _remove(key, cancel=True)
    return .5 if _operators else None


def shutdown():
    for key in tuple(_operators):
        _remove(key, cancel=True)
    for run in tuple(_jobs.values()):
        run.cancel()


class FarmOperator:
    def report_completion(self, text):
        warnings = self._farm.warnings
        if warnings:
            self.report({'WARNING'}, text + ' with warnings: ' + '; '.join(warnings))
        else:
            self.report({'INFO'}, text)

    def start_capture(self, context, farm, run, output):
        self._farm = farm
        timer = context.window_manager.event_timer_add(.2, window=context.window)
        _operators[id(self)] = (self, run, context.window_manager, timer, output)
        context.window_manager.modal_handler_add(self)
        if not bpy.app.timers.is_registered(_prune):
            bpy.app.timers.register(_prune, first_interval=.5)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        entry = _operators.get(id(self))
        if entry is None:
            return {'CANCELLED'}
        _, run, _, _, output = entry
        if event.type == 'ESC' or (event.type == 'TIMER' and output.cancel_requested()):
            self.cancel(context)
            self.report({'INFO'}, 'Farm cancelled; TagTest was left open')
            return {'CANCELLED'}
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        if context.area:
            context.area.header_text_set(run.status + ' — Esc to cancel')
        output.update_status(run.status)
        if not run.future.done():
            return {'PASS_THROUGH'}
        _remove(id(self))
        if context.area:
            context.area.header_text_set(None)
        return output.run(self._finish_capture, run)

    def _finish_capture(self, run):
        try:
            self._farm.generated_sources = run.future.result()
            if (str(Path(utils.get_project_path()).resolve()).casefold() != run.key
                    or utils.get_game() != run.game):
                raise RuntimeError('The project changed. Source files were kept; conversion stopped')
            return self.finish_farm()
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        finally:
            run.release()

    def cancel(self, context):
        _remove(id(self), cancel=True)
        if context.area:
            context.area.header_text_set(None)
