"""Stage zone visibility and audibility in the Blender scene."""
from base64 import b64decode, b64encode
from concurrent.futures import CancelledError, ThreadPoolExecutor
from dataclasses import asdict
from functools import lru_cache
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace
import zlib

import bpy

from ... import scenario_build_logs, utils
from ...game import sapien_zone_build
from ...game.reach_remote_patch import resolve_tool
from ...tags import scenario_zone_build as builds
from ...tags.scenario_zone_sets import Zone
from . import save_history, skies, trigger_volumes


DRAFT = 'foundry_zone_visibility_builds'
_job = _executor = None


@lru_cache(maxsize=4)
def records(raw):
    return json.loads(raw)


@lru_cache(maxsize=2)
def decoded(raw, path):
    item = records(raw).get(str(path))
    if item is None:
        return None
    return builds.Build(item['baseline'], tuple(item['inputs']), tuple(map(tuple, item['dependencies'])),
                        tuple(Zone(**row) for row in item['zones']), zlib.decompress(b64decode(item['data'])))


def build_for(scene, path):
    return decoded(scene.get(DRAFT, '{}'), path)


def stage_in_scene(scene, path, result):
    data = asdict(result)
    data['data'] = b64encode(zlib.compress(result.data)).decode('ascii')
    pending = json.loads(scene.get(DRAFT, '{}'))
    pending[str(path)] = data
    scene[DRAFT] = json.dumps(pending, separators=(',', ':'))


def accept_saved(scene, path, result):
    previous = scene.get(DRAFT, '{}')
    if result is not None:
        pending = json.loads(previous)
        pending.pop(str(path), None)
        scene[DRAFT] = json.dumps(pending, separators=(',', ':'))

    def restore():
        if result is not None:
            scene[DRAFT] = previous

    return restore


class NWO_OT_BuildZoneVisibility(bpy.types.Operator):
    bl_idname = 'nwo.build_zone_visibility'
    bl_label = 'Build Visibility & Audibility'
    bl_description = 'Generate streaming data for the selected or all zone sets and stage it for Save Scenario Tag'
    bl_options = {'UNDO'}

    scope: bpy.props.EnumProperty(name='Zone Sets', items=(
        ('SELECTED', 'Selected', 'Build the selected zone set'),
        ('ALL', 'All', 'Build every zone set that contains structure BSPs'),
    ), options={'SKIP_SAVE'})
    action: bpy.props.EnumProperty(items=(('BUILD', 'Build', ''), ('CANCEL', 'Cancel', ''), ('DISCARD', 'Discard', '')),
                                   options={'HIDDEN', 'SKIP_SAVE'})
    source: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        from . import zone_sets
        draft = zone_sets.draft_for(context.scene)
        return utils.get_game() == 'reach' and bool(draft and draft.baseline)

    def invoke(self, context, event):
        if self.action == 'BUILD':
            return context.window_manager.invoke_props_dialog(self)
        return self.execute(context)

    def draw(self, context):
        self.layout.prop(self, 'scope', expand=True)

    def execute(self, context):
        global _job, _executor
        from . import clusters, zone_sets

        try:
            draft = zone_sets.draft_for(context.scene)
            path, root = trigger_volumes.source_path(draft.source)
            if self.source and Path(self.source) != path:
                raise ValueError('The scenario changed. Open its visibility build again.')
            if self.action == 'CANCEL':
                if _job is not None and _job.scene == context.scene and _job.path == path:
                    _job.cancelled.set()
                return {'CANCELLED'}
            pending = str(path) in records(context.scene.get(DRAFT, '{}'))
            if self.action == 'DISCARD':
                if not pending:
                    return {'CANCELLED'}
                accept_saved(context.scene, path, True)
                return {'FINISHED'}
            if _job is not None:
                raise ValueError('A visibility and audibility build is already running.')
            if pending:
                raise ValueError('Save Scenario Tag or discard the staged build first.')
            selection = zone_sets.selected(draft)
            if self.scope == 'SELECTED' and not selection:
                raise ValueError('Select a zone set to build.')
            project = Path(utils.get_project_path()).resolve()
            if (project / 'tags').resolve() != root:
                raise ValueError('Sapien must load the same tags folder as the active project.')
            executable = resolve_tool(project, 'sapien')
            self.scene, self.path, self.root = context.scene, path, root
            self.reads = save_history.floor_reads(self.scene, path)
            before = zone_sets.decode(draft.baseline) if self.reads else None
            self.edit = zone_sets.live_edit(context, draft, before=before)
            self.sky_edit = skies.edit_for(context, path, root)
            self.cancelled = Event()
            self.progress = SimpleNamespace(text='Preparing zone sets…')
            if _executor is None:
                _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Foundry zone build')
            self.future = scenario_build_logs.submit(
                _executor, 'Visibility and Audibility', path, root, self.cancelled,
                sapien_zone_build.build, executable, project, root, path, self.edit,
                selection.uid if self.scope == 'SELECTED' else '', self.reads,
                self.cancelled, scenario_build_logs.progress_callback(self.progress), sky_edit=self.sky_edit)
            self.timer = context.window_manager.event_timer_add(.15, window=context.window)
            context.window_manager.modal_handler_add(self)
            _job = self
            clusters.redraw()
            return {'RUNNING_MODAL'}
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def modal(self, context, event):
        from . import clusters, zone_sets

        if (event.type == 'ESC' and event.value == 'PRESS') or context.scene != self.scene:
            self.cancelled.set()
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        clusters.redraw()
        if not self.future.done():
            return {'PASS_THROUGH'}
        try:
            result = self.future.result()
            if self.cancelled.is_set():
                raise CancelledError('Visibility and audibility build cancelled.')
            current_reads = save_history.floor_reads(self.scene, self.path)
            draft = zone_sets.draft_for(self.scene)
            before = zone_sets.decode(draft.baseline) if current_reads else None
            if ((draft.source, draft.tags_root) != (str(self.path), str(self.root)) or self.reads != current_reads
                    or self.edit != zone_sets.live_edit(context, draft, before=before)
                    or self.sky_edit != skies.edit_for(context, self.path, self.root)):
                raise ValueError('The zone sets or skies changed during the build. Build again from the current edits.')
            stage_in_scene(self.scene, self.path, result)
            self.report({'INFO'}, f'Built visibility and audibility for {len(result.zones)} zone set(s). Save Scenario Tag to apply.')
            return {'FINISHED'}
        except CancelledError as exc:
            self.report({'INFO'}, str(exc))
            return {'CANCELLED'}
        except (OSError, ValueError, RuntimeError, ReferenceError) as exc:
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


def draw(layout, context, draft, *, from_skies=False):
    if _job is not None:
        if _job.scene != context.scene or _job.path != Path(draft.source):
            layout.label(text='Another scenario is building visibility and audibility.')
            return
        layout.label(text='Cancelling build…' if _job.cancelled.is_set() else _job.progress.text)
        op = layout.operator('nwo.build_zone_visibility', text='Cancel Build', icon='X')
        op.action, op.source = 'CANCEL', draft.source
    elif draft.source in records(context.scene.get(DRAFT, '{}')):
        layout.label(text='Visibility and audibility staged for save', icon='DOT')
        op = layout.operator('nwo.build_zone_visibility', text='Discard Build', icon='LOOP_BACK')
        op.action, op.source = 'DISCARD', draft.source
    else:
        row = layout.row()
        row.operator_context = 'INVOKE_DEFAULT'
        op = row.operator('nwo.build_zone_visibility', icon='MOD_BUILD')
        op.source = draft.source
        op.scope = 'ALL' if from_skies else 'SELECTED'


def shutdown():
    global _job, _executor
    job, _job = _job, None
    if job is not None:
        job.cancelled.set()
    if _executor is not None:
        _executor.shutdown(wait=False, cancel_futures=True)
        _executor = None
    decoded.cache_clear()
    records.cache_clear()
