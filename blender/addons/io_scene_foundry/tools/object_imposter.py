"""Responsive object imposter generation for Reach, Halo 4 and H2AMP."""
from concurrent.futures import CancelledError, Future
from pathlib import Path
import subprocess
import threading
import time

import bpy

from ..game import object_imposter as capture, reach_imposter_shaders, reach_model, reach_remote, reach_tagtest_job, remote_farm
from ..game.object_snapshot_patch import patch_records
from .. import foundry_output, utils
from ..file_browser import tag_file_filter
from ..game.reach_remote_patch import Image, resolve_tool
from . import tag_farm


class ObjectImposterRun:
    def __init__(self, source, *, quality=None):
        self.source, self.game = source, source.game
        if quality is not None and (self.game != 'reach' or quality not in capture.REACH_QUALITIES):
            raise ValueError('Choose Default, High, or Super for a Reach object imposter')
        self.quality = quality
        self.project = Path(utils.get_project_path()).resolve()
        self.key = str(self.project).casefold()
        if self.key in tag_farm._jobs:
            raise RuntimeError('A farm is already running for this project')
        for info in reach_remote.sessions(self.project):
            try:
                if getattr(reach_remote.get_session(info.pid), '_farm_owner', False):
                    raise RuntimeError('Close the previous farm TagTest before starting another capture')
            except ConnectionError:
                pass
        if not (self.project / 'tool.exe').is_file():
            raise FileNotFoundError('This project needs Tool.exe to build imposters')
        executable = None
        if self.game != 'halo2a':
            executable = resolve_tool(self.project, 'tag_test', self.game)
            capture.capture_profile(Image(executable.read_bytes()))
        self.executable = executable
        self.task = 0  # H2AMP's native generator always begins at task0000.
        self.directory = self.project / 'imposter_cache/objects'
        if not self.directory.resolve().is_relative_to(self.project):
            raise ValueError('The imposter cache must stay inside the project')
        self.init = None if self.game == 'reach' else self.project / 'bonobo_init.txt'
        if self.init is not None and self.init.resolve().parent != self.project:
            raise ValueError('The launch script must stay inside the project')
        self.original = self.init.read_bytes() if self.init is not None and self.init.exists() else None
        self._init_pending = False
        self.written = (remote_farm.init_text(self.game, capture.SCENARIO) if executable else
                        'prune_globals 1\nrun_game_scripts 0\n').encode('ascii')
        self.cancelled = threading.Event()
        self.future = Future()
        self.session = None
        self.capture = None
        self.status = 'Preparing object imposter generation'
        self._logs = []
        self.process = None
        self.commands = []
        self.completed_commands = 0
        self.original_output = self._output_stamp()
        tag_farm._jobs[self.key] = self
        try:
            capture.install_scenario(source.tags, self.game)
            capture.clear_capture_cache(self.project)
            relative = (self.directory / f'task{self.task:04d}').relative_to(self.project / 'imposter_cache')
            args = []
            if self.game == 'halo2a':
                listing = self.directory.parent / 'object-imposter-models.txt'
                listing.write_text(source.model_tag.replace('/', '\\') + '\n', encoding='ascii')
                args.append(('Capturing object imposters with Tool',
                             ['imposter_object_generate', str(Path(capture.SCENARIO).with_suffix('')), str(listing)]))
            args += [('Processing object imposters', ['process-imposter', str(relative)]),
                     ('Building the object imposter tag', ['build-object-imposter', str(relative)])]
            for label, command in args:
                # H2AMP deletes objects/ during capture. Keep open log files and
                # the model list outside that directory, with reusable names.
                log = (self.directory.parent / f'object-imposter-{command[0]}.log').open('wb')
                self._logs.append(log)
                runner = utils.prepare_tool(command, True, force_tool=True, log_file=log)
                self.commands.append((label, runner))
            if self.game == 'reach':
                self.shader_log = (self.directory.parent / 'object-imposter-shaders.log').open('wb')
                self._logs.append(self.shader_log)
            else:
                self.init.write_bytes(self.written)
                self._init_pending = True
            if self.game == 'halo4':
                self.session = utils.run_ek_cmd([executable], True, reach_remote=True,
                    background_tool='tag_test', mouse_tool='tag_test',
                    start_mouse_unlocked=utils.get_launcher_props().start_mouse_unlocked,
                    version_tool='tag_test', snapshot_tool='tag_test')
                self.session._farm_owner = self.session._farm_running = True
                self.capture = capture.capture(self.session, source, self.task, self.cancelled, self.progress)
            threading.Thread(target=self._work, name='Foundry object imposters', daemon=True).start()
        except BaseException:
            if self.session is not None:
                # Startup failed after launching our dedicated child. Stop it
                # before restoring its launch script and releasing the cache.
                try: self.session.process.terminate()
                except (OSError, ValueError): pass
            self._restore()
            for log in self._logs: log.close()
            if self.session is not None:
                self.session._farm_running = False
            self.release()
            raise

    def progress(self, message):
        self.status = message
        print(message)

    def _output_stamp(self):
        path = self.source.output
        return (path.stat().st_size, path.stat().st_mtime_ns) if path.is_file() else None

    def _check(self):
        if self.cancelled.is_set():
            raise RuntimeError('Object imposter generation cancelled')

    def _tool(self, command, timeout=1800, *, count=True):
        self._check()
        label, launch = command
        self.progress(label)
        self.process = launch()
        deadline = time.monotonic() + timeout
        try:
            while self.process.poll() is None:
                # Do not kill Tool halfway through writing a tag on Esc.
                if self.cancelled.is_set(): self.status = 'Cancelling after the current Tool step finishes'
                if time.monotonic() >= deadline:
                    self.process.terminate()
                    self.process.wait(timeout=10)
                    raise TimeoutError(f'{label} timed out; see {self.directory.parent}')
                time.sleep(.1)
            if self.process.wait() != 0:
                raise RuntimeError(f'{label} failed; see {self.directory.parent}')
        finally:
            self.process = None
        self._check()
        if count:
            self.completed_commands += 1

    def _capture_reach(self):
        self._check()
        self.progress('Preparing imposter capture')
        templates = reach_imposter_shaders.capture_templates(self.source)
        with reach_tagtest_job.working_directory(self.project, self.source.tags,
                                                  'foundry_object_', private_shaders=bool(templates)) as working:
            def compile_template(definition, stem):
                command = [str(self.project / 'tool.exe'), 'generate-specified-template', 'win', str(definition), stem]

                def launch():
                    return subprocess.Popen(command, cwd=working, stdin=subprocess.DEVNULL,
                                            stdout=self.shader_log, stderr=subprocess.STDOUT,
                                            creationflags=subprocess.CREATE_NO_WINDOW)

                self._tool((f'Compiling Reach capture shaders for {stem}', launch), timeout=180, count=False)

            if templates:
                reach_imposter_shaders.rebuild(working, templates, compile_template)
            self._check()
            self.progress('Opening the Reach TagTest capture')
            (working / 'imposter_cache/objects').mkdir(parents=True)
            patches = patch_records(self.executable, 'reach', 'tag_test')
            scenario = Path(capture.SCENARIO).with_suffix('').as_posix()
            with reach_tagtest_job.open_scenario(self.executable, working, scenario, self.cancelled,
                                                 memory_patches=patches) as session:
                self.capture = capture.capture(session, self.source, self.task, self.cancelled, self.progress)
                files = self.capture.result()
                self._check()
                capture.stage_sources(files, self.directory, self.source.model_tag, self.task)

    def _build_output(self):
        from ..tags.model import ModelDocument

        self._check()
        output = self.source.output
        with capture.build_quality(self.source, self.quality):
            self._tool(self.commands[-1])
            stamp = self._output_stamp()
            if stamp is None or not stamp[0] or stamp == self.original_output:
                raise RuntimeError(f'Tool did not create {output.name}; see {self.directory.parent}')
            if self.quality is None:
                capture.validate_output(self.source)
            else:
                capture.validate_output(self.source, quality=self.quality)
            self._check()
            # Native builds do not always assign the new reference.
            with ModelDocument(self.source.model_tag, tags_root=self.source.tags,
                               game=self.game, must_exist=True) as model:
                model.set_reference(model.tag.root(), 'imposter model', output)
        return output

    def _work(self):
        error = None
        result = None
        try:
            if self.game == 'reach':
                self._capture_reach()
            elif self.session is not None:
                files = self.capture.result()
                self.progress('Capture complete; closing TagTest')
                tag_farm._close_capture_tool(self.session)
                self._check()
                capture.stage_sources(files, self.directory, self.source.model_tag, self.task)
            else:
                with capture.NativeConfigBackup(self.project, self.directory.parent / 'object-imposter-config-backup'):
                    self._tool(self.commands[0])
                    capture.stage_sources(capture.task_sources(self.project, 0, include_reports=False), self.directory,
                                          self.source.model_tag, 0)
            self._restore()  # Tool conversion does not need the farm launch script.
            if self.game == 'halo2a' and self.original is not None:
                # H2AMP Tool can also consume the project script during conversion.
                self._init_pending = True
            self._tool(self.commands[-2])
            capture.validate_processed(self.directory / f'task{self.task:04d}.imposter_metadata')
            output = self._build_output()
            result = {output}
            self.progress(f'Object imposter generated: {output.name}')
        except CancelledError:
            error = RuntimeError('Object imposter generation cancelled')
        except BaseException as exc:
            error = exc
        finally:
            if self.session is not None and self.session.info().state not in {'exited', 'closed'}:
                try:
                    self.progress('Closing the object capture TagTest')
                    tag_farm._close_capture_tool(self.session)
                except Exception:
                    # This is the dedicated child created by this job, never a
                    # user editor. A failed/cancelled capture must not keep writing.
                    try: self.session.process.terminate()
                    except (OSError, ValueError): pass
            try:
                self._restore()
            except OSError as exc:
                error = error or exc
            for log in self._logs: log.close()
            if self.session is not None:
                self.session._farm_running = False
            if error is not None:
                self.future.set_exception(error)
            else:
                self.future.set_result(result)
            if self.cancelled.is_set(): self.release()

    def _restore(self):
        if not self._init_pending:
            return
        try:
            current = self.init.read_bytes()
        except FileNotFoundError:
            current = None  # TagTest and native Tool can consume their launch script.
        if current is None or current == self.written:
            if self.original is None:
                self.init.unlink(missing_ok=True)
            else:
                self.init.write_bytes(self.original)
        self._init_pending = False

    def cancel(self):
        self.cancelled.set()
        self.status = 'Cancelling object imposter generation'
        if self.capture is not None:
            self.capture.cancel()
        if self.future.done(): self.release()

    def release(self):
        if tag_farm._jobs.get(self.key) is self:
            tag_farm._jobs.pop(self.key, None)

    def wait(self, timeout=None):
        try:
            return self.future.result(timeout)
        finally:
            if self.future.done(): self.release()


def default_object_path():
    tags = Path(utils.get_tags_path())
    if utils.valid_nwo_asset() and utils.get_scene_props().asset_type == 'model':
        directory, name = utils.get_asset_info()
        scene = utils.get_scene_props()
        if directory and name:
            options = [tags / utils.relative_path(directory) / f'{name}.{kind}'
                       for kind in reach_model.object_types(utils.get_game())
                       if getattr(scene, 'output_' + kind, False)]
            if options:
                return str(next((path for path in options if path.is_file()), options[0]))
            return str(tags / utils.relative_path(directory)) + '\\'
    return str(tags) + '\\'


class NWO_OT_ObjectImposterGenerate(tag_farm.FarmOperator, bpy.types.Operator):
    bl_idname = 'nwo.object_imposter_generate'
    bl_label = 'Generate Object Imposter'
    bl_description = 'Capture and build an imposter for an object tag using the imposter test scenario'
    bl_options = {'INTERNAL'}

    filepath: bpy.props.StringProperty(name='Object Tag', subtype='FILE_PATH', options={'HIDDEN'})
    filter_glob: bpy.props.StringProperty(default=tag_file_filter(*reach_model.OBJECT_TYPES),
                                         options={'HIDDEN', 'SKIP_SAVE'})
    imposter_quality: bpy.props.EnumProperty(
        name='Imposter Quality',
        description='Geometry detail for the Reach imposter build',
        items=(
            ('model', 'Use Model Setting', 'Use the imposter quality currently stored on the model tag'),
            ('default', 'Default', 'Save and build the model’s standard imposter geometry tier'),
            ('high', 'High', 'Save and build a denser imposter geometry tier'),
            ('super', 'Super', 'Save and build the densest imposter geometry tier'),
        ),
        default='model',
        options={'SKIP_SAVE'},
    )
    open_tag_on_completion: bpy.props.BoolProperty(
        name='Open Tag on Completion',
        description='Open the generated imposter model in the tag editor selected in Foundry preferences',
        default=False,
    )

    @classmethod
    def poll(cls, context):
        return utils.current_project_valid() and utils.get_game() in capture.SUPPORTED_GAMES

    def invoke(self, context, event):
        if not utils.require_project(self): return {'CANCELLED'}
        self.filepath = default_object_path()
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        if not utils.require_project(self): return {'CANCELLED'}
        try:
            source = capture.source_for(utils.get_tags_path(), self.filepath, utils.get_game())
            utils.clear_output()
            if utils.get_export_props().show_output: utils.show_output()
            output = foundry_output.OutputOperation("Object Imposter Build")
            return output.run(self._start, context, source, output)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def _start(self, context, source, output):
        foundry_output.operation_stage("Preparing object imposter", 0.05, 0.98)
        quality = self.imposter_quality if source.game == 'reach' and self.imposter_quality != 'model' else None
        run = ObjectImposterRun(source, quality=quality)
        return self.start_capture(context, run, run, output)

    def modal(self, context, event):
        entry = tag_farm._operators.get(id(self))
        if entry is None: return {'CANCELLED'}
        _, run, _, _, output = entry
        if event.type == 'ESC' or (event.type == 'TIMER' and output.cancel_requested()):
            run.cancel()
            return {'RUNNING_MODAL'}
        if event.type != 'TIMER': return {'PASS_THROUGH'}
        if context.area: context.area.header_text_set(run.status + ' — Esc to cancel')
        fraction = 0.05 + 0.9 * run.completed_commands / len(run.commands)
        output.update_status(run.status, fraction=fraction)
        if not run.future.done(): return {'PASS_THROUGH'}
        tag_farm._remove(id(self))
        if context.area: context.area.header_text_set(None)
        return output.run(self._finish_object, context, run, output)

    def _finish_object(self, context, run, output):
        try:
            run.future.result()
            self.report({'INFO'}, f'Object imposter generated: {run.source.output.name}')
            if self.open_tag_on_completion:
                try:
                    if (Path(utils.get_project_path()).resolve() != run.project
                            or Path(utils.get_tags_path()).resolve() != run.source.tags
                            or utils.get_game() != run.game):
                        raise ValueError('The project changed during generation; switch back to open the tag')
                    from .halo_launcher import open_tag_in_editor
                    # Editor launch runs here on Blender's main thread, only
                    # after successful generation. Its failure does not undo
                    # the generated tag or turn the build into a failed job.
                    open_tag_in_editor(run.source.output, context,
                                       lambda level, message: self.report({'WARNING'}, message))
                except (OSError, ValueError, RuntimeError) as exc:
                    self.report({'WARNING'}, f'Imposter generated, but could not open the tag: {exc}')
            return {'FINISHED'}
        except Exception as exc:
            cancelled = run.cancelled.is_set()
            self.report({'WARNING'} if cancelled else {'ERROR'}, str(exc))
            if cancelled:
                output.finish("cancelled")
            return {'CANCELLED'}
        finally:
            run.release()

    def draw(self, context):
        layout = self.layout
        game = utils.get_game()
        if game == 'reach':
            layout.prop(self, 'imposter_quality')
        layout.prop(self, 'open_tag_on_completion')
        layout.separator()
        layout.label(text='H2AMP uses Tool.exe' if game == 'halo2a' else 'Opens TagTest for automatic capture', icon='INFO')
        layout.label(text='Uses the object’s model and builds all its permutations')
