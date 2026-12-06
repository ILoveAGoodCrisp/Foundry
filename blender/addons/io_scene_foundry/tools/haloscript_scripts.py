"""Explicit compile/review/save workflow, independent of Save Scenario Tag."""
from concurrent.futures import Future, CancelledError
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event, Thread
import time

import bpy

from .. import features, utils
from ..game import sapien_scripts, reach_remote
from ..game.reach_remote_patch import resolve_tool
from ..tags import scenario_compilation
from .scenario import save_history

_job = None
_results = {}
_messages = {}


def identity(context, path):return context.scene.session_uid, str(Path(path).resolve())


def has_unsaved_live_output(context, path, session):
    result = _results.get(identity(context, path))
    return bool(result and result.live_session is session and result.applied and not result.saved)


def source(context):
    from . import game_view
    from .scenario.scenario_save import toolbar_source
    from .scenario.trigger_volumes import source_path
    live = game_view._live
    if _job and _job.key[0] == context.scene.session_uid:
        chosen = _job.key[1]
    elif live and live.scene == context.scene and game_view.sapien_session(live.session):
        scenario = live.map[0].replace('\\', '/').removesuffix('.scenario') + '.scenario'
        chosen = str(Path(live.session.project_path, 'tags', scenario))
    else:
        chosen = toolbar_source(context)
    if not chosen:raise ValueError('Choose a scenario in Halo Bridge first')
    return source_path(chosen)


def show_text(context, text, *, line=None):
    from . import game_view

    manager = context.window_manager
    window = context.window
    area = context.area if context.area and context.area.type == 'TEXT_EDITOR' else None
    if area is None:
        area = next((area for area in window.screen.areas if area.type == 'TEXT_EDITOR'), None)
    live = game_view._live
    if area is None and live and live.window == window:
        # Changing the Live View editor type stops capture. Use a floating Text
        # Editor so diagnostics and the full scenario layout can stay open.
        scripts_window = next((item for item in manager.windows
                               if item.scene == context.scene and item.screen.get('foundry_haloscript_window')
                               and len(item.screen.areas) == 1 and item.screen.areas[0].type == 'TEXT_EDITOR'), None)
        if scripts_window is None:
            previous = {item.as_pointer() for item in manager.windows}
            with context.temp_override(window=window, area=live.area, region=live.region):
                bpy.ops.screen.area_dupli('INVOKE_DEFAULT')
            scripts_window = next((item for item in manager.windows if item.as_pointer() not in previous), None)
            if scripts_window is None:
                raise RuntimeError('Could not open a HaloScript Text Editor window')
            scripts_window.screen['foundry_haloscript_window'] = True
        window = scripts_window
        area = window.screen.areas[0]
    if area is None:
        area = max(window.screen.areas, key=lambda area: area.width * area.height)
    area.type = 'TEXT_EDITOR'
    area.spaces.active.text = text
    area.spaces.active.show_region_ui = True
    if line is not None:
        line = max(1, min(line, len(text.lines)))
        text.cursor_set(line - 1)
        region = next(item for item in area.regions if item.type == 'WINDOW')
        with context.temp_override(window=window, area=area, region=region):
            bpy.ops.text.jump(line=line)
    area.tag_redraw()


def clean_editors(context, path, root):
    """Compiler metadata rebasing requires unchanged objective/squad drafts."""
    from .scenario import objective_draft, ai_authoring, script_sources
    if script_sources.edit_for(context.scene, path, root) is not None:
        raise ValueError('Save Scenario Tag to publish script source changes before compiling.')
    edit = objective_draft.edit_for(context.scene, path, root)
    if edit and edit.before != edit.after:
        raise ValueError('Use Save Scenario Tag for objective changes before compiling scripts')
    if ai_authoring.edit_for(context, path, root) is not None:
        raise ValueError('Use Save Scenario Tag for squad/cell changes before compiling scripts')
    history = save_history._histories.get(save_history.key(context.scene, path))
    if history and save_history.epoch(context.scene, path) != history.disk:
        raise ValueError('Use Save Scenario Tag after Undo before compiling or saving compiled scripts')


def dirty_sources(snapshot):
    return [text for text in bpy.data.texts if text.filepath and text.is_dirty and
            Path(bpy.path.abspath(text.filepath)).resolve() in snapshot.inputs]


@save_history.saving
def persist(context, source, *, result):
    """Save compiled fields and record their Blender metadata as an undo checkpoint."""
    from .scenario import objective_draft, ai_authoring, navigation_edit, objectives, performances
    from ..tags import scenario_objectives, scenario_objective_edits, scenario_ai_edits, scenario_performances
    from ..tags.backend import read_only_tags
    from ..tags.scenario import ScenarioDocument
    path, root = result.snapshot.path, result.snapshot.root
    from .scenario.trigger_volumes import source_path
    if source_path(source) != (path, root):raise ValueError('The compilation belongs to another scenario')
    if context.scene.library is not None or context.scene.override_library is not None:
        raise ValueError('Make the scenario editing scene local before saving compiled scripts')
    from . import game_view
    view = game_view._live
    if view and view.scene == context.scene and game_view.sapien_session(view.session):
        from ..game import sapien_sync_native
        expected=(view.session.info().connections,sapien_sync_native.model_context(view.session.process))
        if result.live_session is not view.session or result.live_context!=expected:
            raise ValueError('Compile scripts in this Sapien Live View before saving its compiled output')
    clean_editors(context, path, root)
    if dirty_sources(result.snapshot):raise ValueError('Save edited HaloScript source files, then compile again')
    performance = performances.draft_for(context.scene)
    if performance and (performance.source, performance.root) == (str(path), str(root)):
        with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
            rebase_performance = performance.revision == scenario_performances.revision(document)
    else:
        rebase_performance = False
    rollbacks = []
    try:
        scenario_compilation.save(result.snapshot, result.compiled)
        loaded = scenario_objectives.read(path, root)
        draft = getattr(context.scene, 'nwo_objective_draft', None)
        saved = scenario_objective_edits.Saved(loaded.revision, loaded.draft, 1, catalog=loaded)
        if draft and draft.source and Path(draft.source) == path:
            rollbacks.append(objective_draft.accept_saved(context.scene, saved))
            rollbacks.append(objectives.accept_saved(context, path, saved, None))
        nav = navigation_edit.draft_for(context.scene)
        if nav and nav.source and Path(nav.source) == path:
            rollbacks.append(navigation_edit.accept_saved(context.scene, None, loaded.revision))
        ai = context.scene.nwo_ai_authoring
        rebase_ai = ai.source and Path(ai.source) == path
        if rebase_ai or rebase_performance:
            with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
                if rebase_ai:
                    previous = ai.revision
                    ai.revision = scenario_ai_edits.revision(document)
                    rollbacks.append(lambda: setattr(ai, 'revision', previous))
                if rebase_performance:
                    rollbacks.append(performances.rebase(performance, scenario_performances.revision(document)))
    except BaseException:
        for rollback in reversed(rollbacks):rollback()
        raise
    from .game_view_sapien import changed
    changed(context.scene)
    return f'Saved compiled scripts to {path.name}.'+(' Already applied in Sapien.' if result.applied else ''), None


@dataclass
class Job:
    key: tuple
    cancel: Event
    future: Future
    message: str = 'Preparing compiler…'
    session: object = None


class NWO_OT_SapienScriptsCompile(bpy.types.Operator):
    bl_idname = 'nwo.sapien_scripts_compile'
    bl_label = 'Compile Scripts'
    bl_description = ('Compile and apply scripts in the running Sapien without closing Live View. '
                      'Restarts script execution; saving the tag and compiled scripts remains separate')

    @classmethod
    def poll(cls, context):return utils.get_game() == 'reach' and _job is None and context.window is not None

    def execute(self, context):
        global _job
        job=None
        try:
            from . import game_view, game_view_launch, haloscript
            if not self.poll(context):raise ValueError('Wait for the current script compilation')
            path, root = source(context)
            clean_editors(context, path, root)
            snapshot = scenario_compilation.snapshot(path, root)
            if dirty_sources(snapshot):raise ValueError('Save edited HaloScript source files before compiling')
            executable = resolve_tool(root.parent, 'sapien', 'reach')
            key = identity(context, path)
            # Validate the compiler before disturbing the current preview.
            from ..game.reach_remote_patch import Image
            from ..game.sapien_editor import SHA256
            if Image(Path(executable).read_bytes()).build.sha256 != SHA256:
                raise ValueError('This Sapien build has no verified compiler support')
            if game_view_launch._pending is not None:raise ValueError('Wait for Live View to finish loading')
            view = game_view._live
            live_session=None
            if view and game_view.sapien_session(view.session):
                if view.scene != context.scene or (view.sapien_sync and view.sapien_sync.future is not None):
                    raise ValueError('Wait for Sapien authoring to finish syncing before compiling')
                if view.sapien_sync and view.sapien_sync.performances.dirty:
                    raise ValueError('Wait for the performance edits to sync before compiling')
                if haloscript._busy(view.session.pid):raise ValueError('Wait for the current Halo Bridge command')
                live_session=view.session
                from . import game_view_play
                if game_view_play.active(view):game_view_play.stop(restore_camera=False)
            # Never replace a normal editor, or an editor owned by another scene.
            for info in reach_remote.sessions(root.parent):
                session = reach_remote.get_session(info.pid)
                if session and session is not live_session and getattr(session.process.image.profile, 'tool', '') == 'sapien' and info.state not in {'closed', 'exited', 'error'}:
                    raise ValueError('Close the other Sapien session before using the script compiler')
            job = Job(key, Event(), Future(),session=live_session)
            _job = job
            _results.pop(key, None)
            _messages[key] = 'Compiling in running Sapien…' if live_session else 'Loading Sapien compiler…'
            self.job, self.scene, self.project = job, context.scene, str(root.parent.resolve())

            def run():
                if not job.future.set_running_or_notify_cancel():return
                try:
                    result = sapien_scripts.compile(snapshot, executable, job.cancel,
                        lambda message: setattr(job, 'message', message))
                    job.future.set_result(result)
                except BaseException as exc:job.future.set_exception(exc)
            if live_session:
                live_session.script_compile_busy=True
                if view.sapien_sync:view.sapien_sync.frame_wait_until=time.monotonic()+92
                def operation(client,deadline):
                    return sapien_scripts.compile_live(snapshot,live_session,job.cancel,client,deadline,
                        lambda message:setattr(job,'message',message))
                job.future=live_session._submit_operation(operation,timeout=90)
                game_view.expect_frame_pause(live_session,job.future,timeout=90)
            else:Thread(target=run, name='Foundry Sapien compiler', daemon=True).start()
            self.timer = context.window_manager.event_timer_add(.15, window=context.window)
            context.window_manager.modal_handler_add(self)
            return {'RUNNING_MODAL'}
        except Exception as exc:
            if job is not None and _job is job:
                job.cancel.set();job.future.cancel();_job=None
                if job.session:
                    job.future.add_done_callback(lambda _:setattr(job.session,'script_compile_busy',False))
            self.report({'ERROR'}, str(exc));return {'CANCELLED'}

    def modal(self, context, event):
        global _job
        if event.type != 'TIMER':return {'PASS_THROUGH'}
        job = self.job
        if not job.future.done():
            _messages[job.key] = job.message
            for window in context.window_manager.windows:
                for area in window.screen.areas:area.tag_redraw()
            return {'RUNNING_MODAL'}
        context.window_manager.event_timer_remove(self.timer)
        if _job is job:_job = None
        if job.session:
            job.session.script_compile_busy=False
            from . import game_view
            view=game_view._live
            if view and view.session is job.session and view.sapien_sync:
                view.sapien_sync.frame_wait_until=time.monotonic()+3
        try:
            result = job.future.result()
            if job.cancel.is_set() and not result.applied:raise CancelledError('Script compilation cancelled; scenario unchanged')
            if result.applied and job.session and view and view.session is job.session and view.sapien_sync:
                if view.sapien_sync.performances.error:
                    view.sapien_sync.performances.restore()
            _results[job.key] = result
            message = ('Compiled and applied · not saved' if result.applied else 'Compiled successfully · not saved') if result.success else f'Compilation failed · {len(result.diagnostics)} diagnostics'+(' · previous scripts restored' if result.live_session else '')
            if result.save_error:message+=' · Save unavailable: '+result.save_error
            _messages[job.key] = message
            self.report({'INFO'} if result.success else {'ERROR'}, message)
            return {'FINISHED'}
        except CancelledError:
            _messages[job.key] = 'Compilation cancelled · scenario unchanged'
            self.report({'INFO'}, _messages[job.key]);return {'CANCELLED'}
        except Exception as exc:
            _messages[job.key] = str(exc);self.report({'ERROR'}, str(exc));return {'CANCELLED'}

    def cancel(self, context):
        self.job.cancel.set()
        context.window_manager.event_timer_remove(self.timer)
        job = self.job
        def retire():
            global _job
            if not job.future.done():return .2
            if _job is job:_job = None
            if job.session:job.session.script_compile_busy=False
            applied=not job.future.cancelled() and job.future.exception() is None and job.future.result().applied
            _messages[job.key] = 'Compiled and applied · not saved' if applied else 'Compilation cancelled · scenario unchanged'
            return None
        bpy.app.timers.register(retire, first_interval=.2, persistent=True)


class NWO_OT_SapienScriptsCancel(bpy.types.Operator):
    bl_idname = 'nwo.sapien_scripts_cancel'
    bl_label = 'Cancel Compilation'
    def execute(self, context):
        if _job and not _job.future.done():_job.cancel.set();_job.message = 'Cancelling compilation…'
        return {'FINISHED'}


class NWO_OT_SapienScriptsSave(bpy.types.Operator):
    bl_idname = 'nwo.sapien_scripts_save'
    bl_label = 'Save Compiled Scripts'
    bl_description = 'Save only verified compiler output to the scenario tag; never compile or save Blender authoring changes'
    bl_options = {'UNDO'}

    def execute(self, context):
        try:
            path, root = source(context)
            result = _results.get(identity(context, path))
            if _job or not result or result.compiled is None or result.saved:raise ValueError('Compile this saved scenario successfully first')
            message, _ = persist(context, str(path), result=result)
            result.saved = True
            _messages[identity(context, path)] = message
            self.report({'INFO'}, message)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc));return {'CANCELLED'}


class NWO_OT_SapienScriptOpen(bpy.types.Operator):
    bl_idname = 'nwo.sapien_script_open'
    bl_label = 'Open HaloScript Source'
    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    line: bpy.props.IntProperty(default=1, min=1)
    generated: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    stored_tag: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        try:
            scenario, root = source(context)
            if self.generated:
                result = _results.get(identity(context, scenario))
                if not result or self.generated not in result.generated:raise ValueError('Compile again to inspect that generated source')
                text = bpy.data.texts.new(self.generated + ' · compiler preview')
                text.write(result.generated[self.generated].rstrip(b'\0').decode('utf-8', errors='replace'))
            elif self.stored_tag:
                from blam_tags import TagFile
                from ..tags import scenario_script_sources as links
                path, _ = links.paths(root, self.stored_tag)
                raw = links.tag_source(TagFile.read(path), path.name)
                text = bpy.data.texts.new(path.stem + ' · saved source tag')
                text.write(raw.decode('utf-8', errors='replace'))
            else:
                path = Path(self.filepath).resolve()
                data_root = (root.parent / 'data').resolve()
                if path.suffix.lower() != '.hsc' or not path.is_relative_to(data_root) or not data_root.is_relative_to(root.parent):
                    raise ValueError('Choose a local HaloScript file to edit, or use View Stored Text for a linked tag.')
                text = next((t for t in bpy.data.texts if t.filepath and Path(bpy.path.abspath(t.filepath)).resolve() == path), None)
                text = text or bpy.data.texts.load(str(path))
            show_text(context, text, line=self.line)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc));return {'CANCELLED'}


class NWO_MT_SapienScriptSources(bpy.types.Menu):
    bl_label = 'HaloScript Sources'
    def draw(self, context):
        try:
            path, root = source(context)
            snap = scenario_compilation.snapshot(path, root)
            for file in sorted({**snap.resources, **snap.sources}, key=lambda p: p.name.casefold()):
                op = self.layout.operator('nwo.sapien_script_open', text=file.name, icon='TEXT')
                op.filepath = str(file)
        except Exception as exc:self.layout.label(text=str(exc), icon='ERROR')


def script_export_session(context):
    from . import game_view
    from ..game.sapien_script_names import available
    live = game_view._live
    if live and live.scene == context.scene and available(live.session):
        return live.session


class NWO_OT_SapienExportScriptNames(bpy.types.Operator):
    bl_idname = 'nwo.sapien_export_script_names'
    bl_label = 'Export Script Names'
    bl_description = 'Export the current Sapien script names and scenario symbols for a text editor'

    format: bpy.props.EnumProperty(items=(('PREDITOR', 'PReditor', ''), ('ULTRAEDIT', 'UltraEdit', '')),
                                    options={'HIDDEN', 'SKIP_SAVE'})
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    check_existing: bpy.props.BoolProperty(default=True, options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return script_export_session(context) is not None

    def invoke(self, context, event):
        from ..game.sapien_script_names import FORMATS
        filename = FORMATS[self.format][1]
        self.filter_glob = '*' + Path(filename).suffix
        self.filepath = str(Path(script_export_session(context).project_path) / filename)
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def check(self, context):
        from ..game.sapien_script_names import FORMATS
        suffix = Path(FORMATS[self.format][1]).suffix
        path = bpy.path.ensure_ext(self.filepath, suffix) if self.filepath else ''
        if path != self.filepath:
            self.filepath = path
            return True
        return False

    def execute(self, context):
        from ..game import sapien_script_names
        from ..tags.scenario_save_history import disk_revision
        if not self.filepath or not (session := script_export_session(context)):
            return {'CANCELLED'}
        if getattr(session, 'script_compile_busy', False):
            self.report({'ERROR'}, 'Wait for the Sapien compiler before exporting script names')
            return {'CANCELLED'}
        suffix = Path(sapien_script_names.FORMATS[self.format][1]).suffix
        self.selected_path = Path(bpy.path.ensure_ext(bpy.path.abspath(self.filepath), suffix))
        try:
            if self.selected_path.is_symlink():
                raise ValueError('Choose a regular file for the script-name export')
            self.destination = self.selected_path.resolve()
            self.destination_stamp = disk_revision(self.destination)
        except (OSError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.session, self.cancelled, export_format = session, Event(), self.format
        cancelled = self.cancelled
        self.future = session._submit_operation(
            lambda client, deadline: sapien_script_names.export(session, export_format, cancelled, deadline), timeout=20)
        self.timer = context.window_manager.event_timer_add(.1, window=context.window)
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        from ..tags.scenario_save_history import disk_revision
        if event.type == 'ESC' or script_export_session(context) is not self.session:
            self.cancelled.set()
        if event.type != 'TIMER' or not self.future.done():
            return {'PASS_THROUGH'}
        context.window_manager.event_timer_remove(self.timer)
        self.timer = None
        temporary = None
        try:
            data = self.future.result()
            if self.cancelled.is_set():
                return {'CANCELLED'}
            with NamedTemporaryFile(dir=self.destination.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(data)
            if self.selected_path.resolve() != self.destination or disk_revision(self.destination) != self.destination_stamp:
                raise ValueError('The selected export file changed before it could be written. Choose the destination again.')
            temporary.replace(self.destination)
            self.report({'INFO'}, f'Exported script names to {self.destination.name}')
            return {'FINISHED'}
        except CancelledError:
            return {'CANCELLED'}
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def cancel(self, context):
        if hasattr(self, 'cancelled'):
            self.cancelled.set()
        if getattr(self, 'timer', None) is not None:
            context.window_manager.event_timer_remove(self.timer)
            self.timer = None


class NWO_MT_SapienScriptNames(bpy.types.Menu):
    bl_label = 'Export Script Names'

    def draw(self, context):
        row = self.layout.column()
        row.operator_context = 'INVOKE_DEFAULT'
        for key, label in (('PREDITOR', 'PReditor'), ('ULTRAEDIT', 'UltraEdit')):
            row.operator('nwo.sapien_export_script_names', text=label).format = key


def draw(layout, context):
    if utils.get_game() != 'reach':return
    box = layout.box();box.label(text='Sapien Script Compiler', icon='CONSOLE')
    from . import game_view
    live=game_view._live
    running=bool(live and live.scene==context.scene and game_view.sapien_session(live.session))
    box.label(text='Live View stays open · script execution restarts' if running else 'Compile saved scenario · saving is separate')
    row = box.row(align=True)
    row.menu('NWO_MT_SapienScriptSources', text='Sources', icon='TEXT')
    if script_export_session(context) is not None:
        row.menu('NWO_MT_SapienScriptNames', text='Export Names', icon='EXPORT')
    if (context.area and context.area.type == 'TEXT_EDITOR' and context.area.spaces.active.text
            and context.area.spaces.active.text.filepath.lower().endswith('.hsc')):
        row.operator('text.save', text='Save Source', icon='FILE_TICK')
    row = box.column(align=True)
    row.enabled = _job is None
    row.operator('nwo.sapien_scripts_compile', text='Compile & Apply' if running else 'Compile Scripts', icon='FILE_REFRESH')
    try:
        path, _ = source(context)
        key = identity(context, path)
        result = _results.get(key)
        save = row.row(align=True);save.enabled = bool(result and result.compiled is not None and not result.saved)
        save.operator('nwo.sapien_scripts_save', text='Save Compiled Scripts', icon='FILE_TICK')
        if _job:box.operator('nwo.sapien_scripts_cancel', icon='CANCEL')
        default = ('Uses current Sapien edits and saved source files · Save Scenario Tag is separate' if running
                   else 'Uses saved scenario and source files · Save Scenario Tag is separate')
        message = _messages.get(key, default)
        from textwrap import wrap
        width = max(28, int(context.region.width/7)) if context.region else 55
        for line in wrap(message, width):box.label(text=line)
        if result:
            for diagnostic in result.diagnostics[:12]:
                row = box.row()
                if diagnostic.path or diagnostic.generated:
                    label = diagnostic.generated or Path(diagnostic.path).name
                    op = row.operator('nwo.sapien_script_open', text=f'{label}:{diagnostic.line}', icon='ERROR')
                    op.filepath, op.line = diagnostic.path, diagnostic.line
                    op.generated = diagnostic.generated
                else:row.label(text='Compiler', icon='ERROR' if diagnostic.severity == 'ERROR' else 'INFO')
                for line in wrap(diagnostic.message, width):box.label(text=line)
            if len(result.diagnostics)>12:box.label(text=f'{len(result.diagnostics)-12} more · Show Compiler Log')
            box.operator('nwo.sapien_scripts_log', text='Show Compiler Log', icon='TEXT')
        if context.area and context.area.type == 'VIEW_3D' and result and result.saved and not running:
            if features.LIVE_VIEW and features.REACH_SAPIEN_LIVE_VIEW:
                op = box.operator('nwo.game_view_launch', text='Open Compiled Scenario in Sapien', icon='PLAY')
                op.filepath, op.host = str(path), 'SAPIEN'
            else:
                op = box.operator('nwo.launch_sapien', text='Open Compiled Scenario in Sapien', icon='PLAY')
                op.filepath = str(path)
    except Exception as exc:box.label(text=str(exc), icon='INFO')


class NWO_OT_SapienScriptsLog(bpy.types.Operator):
    bl_idname = 'nwo.sapien_scripts_log'
    bl_label = 'Show Compiler Log'
    def execute(self, context):
        try:
            path, _ = source(context);result = _results.get(identity(context, path))
            if result is None:raise ValueError('Compile this scenario first')
            text = bpy.data.texts.get('Sapien Compiler Log') or bpy.data.texts.new('Sapien Compiler Log')
            text.clear();text.write(str(path)+'\n'+_messages.get(identity(context,path),'')+'\n\n'+(result.output or 'No compiler diagnostics.\n'))
            show_text(context, text)
            return {'FINISHED'}
        except Exception as exc:self.report({'ERROR'}, str(exc));return {'CANCELLED'}


class NWO_PT_SapienScripts(bpy.types.Panel):
    bl_label = 'HaloScript'
    bl_space_type = 'TEXT_EDITOR'
    bl_region_type = 'UI'
    bl_category = 'Halo Scripts'
    @classmethod
    def poll(cls, context):return utils.get_game() == 'reach'
    def draw(self, context):draw(self.layout, context)


classes = (NWO_OT_SapienScriptsCompile, NWO_OT_SapienScriptsCancel, NWO_OT_SapienScriptsSave,
           NWO_OT_SapienScriptOpen, NWO_MT_SapienScriptSources, NWO_OT_SapienScriptsLog, NWO_PT_SapienScripts,
           NWO_OT_SapienExportScriptNames, NWO_MT_SapienScriptNames)


def clear():
    global _job
    if _job:
        job=_job;job.cancel.set()
        if job.session:job.future.add_done_callback(lambda _:setattr(job.session,'script_compile_busy',False))
    _job = None;_results.clear();_messages.clear()
