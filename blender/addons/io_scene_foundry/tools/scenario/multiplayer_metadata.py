"""Explicit Forge Catalogue export for a saved multiplayer scenario."""
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import bpy
from bpy_extras.io_utils import ExportHelper

from ... import scenario_build_logs, utils
from ...game import reach_multiplayer_metadata as metadata
from ...game.reach_remote_patch import resolve_tool
from ...tags.scenario_save_history import disk_revision
from . import trigger_volumes


_job = _executor = None


def source(context):
    from .spawn_settings import draft_for

    draft = draft_for(context.scene)
    if not draft or not draft.source:
        raise ValueError('Open a scenario in Halo Mission Editing first.')
    path, root = trigger_volumes.source_path(draft.source)
    project = Path(utils.get_project_path()).resolve()
    if root != Path(draft.root).resolve() or (project / 'tags').resolve() != root:
        raise ValueError('The scenario tags folder must match the active Reach project.')
    return context.scene.session_uid, path, root, project


class NWO_OT_ExportMultiplayerMetadata(bpy.types.Operator, ExportHelper):
    bl_idname = 'nwo.export_scenario_multiplayer_metadata'
    bl_label = 'Export Multiplayer Metadata'
    bl_description = 'Build Excession’s multiplayer object type bitvector from the saved Reach multiplayer scenario'

    filename_ext = '.bin'
    filter_glob: bpy.props.StringProperty(default='*.bin', options={'HIDDEN'})
    cancel_job: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        if self.cancel_job:
            return self.execute(context)
        try:
            self.binding = source(context)
            self.filepath = str(self.binding[3] / metadata.FILENAME)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return ExportHelper.invoke(self, context, event)

    def execute(self, context):
        global _job, _executor
        if self.cancel_job:
            if _job is not None:
                _job.cancelled.set()
            return {'FINISHED'}
        try:
            if _job is not None:
                raise ValueError('A multiplayer metadata export is already running.')
            binding = source(context)
            if binding != getattr(self, 'binding', binding):
                raise ValueError('The scenario changed while choosing the export location.')
            self.binding = binding
            _, path, root, project = binding
            self.destination = Path(self.filepath).resolve()
            if self.destination.suffix.casefold() != '.bin' or not self.destination.parent.is_dir():
                raise ValueError('Choose a .bin file in an existing directory.')
            self.stamp = disk_revision(self.destination)
            self.inputs = metadata.inspect_inputs(path, root)
            executable = resolve_tool(project, 'tag_test')
            self.cancelled = Event()
            self.progress = SimpleNamespace(text='Preparing the multiplayer metadata export…')
            if _executor is None:
                _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Foundry multiplayer metadata')
            self.future = scenario_build_logs.submit(
                _executor, 'Multiplayer Object Types', path, root, self.cancelled, metadata.build,
                executable, project, root, path, self.inputs, self.cancelled,
                scenario_build_logs.progress_callback(self.progress))
            self.timer = context.window_manager.event_timer_add(.2, window=context.window)
            context.window_manager.modal_handler_add(self)
            _job = self
            return {'RUNNING_MODAL'}
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def modal(self, context, event):
        if context.scene.session_uid != self.binding[0] or (event.type == 'ESC' and event.value == 'PRESS'):
            self.cancelled.set()
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        if context.area:
            context.area.tag_redraw()
        if not self.future.done():
            return {'PASS_THROUGH'}
        try:
            data = self.future.result()
            if self.cancelled.is_set():
                raise CancelledError('Multiplayer metadata export cancelled.')
            if source(context) != self.binding:
                raise ValueError('The scenario changed during the export.')
            metadata.publish(self.destination, self.stamp, data, self.inputs)
            count = int.from_bytes(data, 'little').bit_count()
            self.report({'INFO'}, f'Exported {self.destination.name} with {count} multiplayer object types.')
            return {'FINISHED'}
        except CancelledError as exc:
            self.report({'INFO'}, str(exc))
            return {'CANCELLED'}
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        finally:
            self.finish(context)

    def finish(self, context):
        global _job
        if self.timer is not None:
            context.window_manager.event_timer_remove(self.timer)
            self.timer = None
        if _job is self:
            _job = None

    def cancel(self, context):
        if hasattr(self, 'cancelled'):
            self.cancelled.set()
            self.finish(context)


def draw(layout):
    if _job is None:
        layout.operator('nwo.export_scenario_multiplayer_metadata', icon='EXPORT')
        return
    layout.label(text='Cancelling export…' if _job.cancelled.is_set() else _job.progress.text)
    row = layout.row()
    row.enabled = not _job.cancelled.is_set()
    row.operator('nwo.export_scenario_multiplayer_metadata', text='Cancel Export', icon='X').cancel_job = True


def cleanup():
    global _executor, _job
    if _job is not None:
        _job.cancelled.set()
        _job = None
    if _executor is not None:
        _executor.shutdown(wait=False, cancel_futures=True)
        _executor = None
