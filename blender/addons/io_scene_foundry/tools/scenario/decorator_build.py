"""Detached decorator cache rebuilds from the Halo Set Dressing workspace."""
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import bpy

from ... import scenario_build_logs, utils
from ...game import sapien_decorator_build
from ...game.reach_remote_patch import resolve_tool
from . import decorators, save_history, trigger_volumes, zone_sets


_job = _executor = None


class NWO_DecoratorRebuildZone(bpy.types.PropertyGroup):
    pass


class NWO_OT_BuildAllDecoratorCaches(bpy.types.Operator):
    bl_idname = 'nwo.build_all_decorator_caches'
    bl_label = 'Rebuild All Zone Sets'
    bl_description = 'Rebuild and verify decorator render caches in a separate Sapien session'
    bl_options = {'INTERNAL'}

    cancel_build: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    selected_only: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    zone_choice: bpy.props.StringProperty(name='Zone Set', options={'SKIP_SAVE'})
    choices: bpy.props.CollectionProperty(type=NWO_DecoratorRebuildZone, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        draft = decorators.draft_for(context.scene)
        return bool(context.window and draft and draft.collection and draft.source and utils.get_game() == 'reach')

    def invoke(self, context, _event):
        if self.cancel_build or not self.selected_only:
            return self.execute(context)
        try:
            draft = decorators.draft_for(context.scene)
            path, root = trigger_volumes.source_path(draft.source)
            reads = save_history.floor_reads(context.scene, path)
            catalog = zone_sets.authored_catalog(context.scene, path, root, reads)
            self.picker = (context.scene.session_uid, path, catalog)
            self.choices.clear()
            for name in dict.fromkeys(row.name for row in catalog.sets if row.bsps and row.name):
                self.choices.add().name = name
            if not self.choices:
                raise ValueError('The scenario has no named zone sets with structure BSPs.')
            draft = zone_sets.draft_for(context.scene)
            active = zone_sets.selected(draft) if draft and draft.source == str(path) else None
            default_name = active.name if active and active.name in self.choices else self.choices[0].name
            self.zone_choice = default_name
            return context.window_manager.invoke_props_dialog(self, width=370, title='Rebuild Zone Set',
                                                               confirm_text='Rebuild')
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def draw(self, _context):
        self.layout.prop_search(self, 'zone_choice', self, 'choices')

    def execute(self, context):
        global _job, _executor
        if self.cancel_build:
            if _job is not None:
                _job.cancelled.set()
            return {'FINISHED'}
        try:
            if _job is not None:
                raise ValueError('A decorator rebuild is already running.')
            draft = decorators.draft_for(context.scene)
            self.path, root = trigger_volumes.source_path(draft.source)
            project = Path(utils.get_project_path()).resolve()
            if (project / 'tags').resolve() != root:
                raise ValueError('Sapien must load the same tags folder as the active project.')
            executable = resolve_tool(project, 'sapien')
            self.scene, self.root = context.scene, root
            with save_history.build_snapshot(self.scene, self.path) as self.reads:
                self.edit = decorators.live_edit(context, draft)
                self.zones = zone_sets.edit_for(context, self.path, root)
            selected = None
            if self.selected_only:
                catalog = zone_sets.authored_catalog(self.scene, self.path, root, self.reads)
                stamp = self.scene.session_uid, self.path, catalog
                if getattr(self, 'picker', stamp) != stamp:
                    raise ValueError('The scenario or zone-set draft changed. Open the rebuild again.')
                candidates = [entry for entry in catalog.sets if entry.name.casefold() == self.zone_choice.casefold()]
                if not self.zone_choice or len(candidates) != 1 or not candidates[0].bsps:
                    raise ValueError('Choose a unique zone set with structure BSPs.')
                selected = (candidates[0].name, candidates[0].bsps)
            self.cancelled = Event()
            self.progress = SimpleNamespace(text='Preparing the decorator draft…')
            if _executor is None:
                _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Foundry decorator build')
            self.future = scenario_build_logs.submit(
                _executor, 'Decorator Cache', self.path, root, self.cancelled, sapien_decorator_build.build,
                executable, project, root, self.path, self.edit, self.zones, self.reads, self.cancelled,
                scenario_build_logs.progress_callback(self.progress), selected=selected)
            self.timer = context.window_manager.event_timer_add(.2, window=context.window)
            context.window_manager.modal_handler_add(self)
            _job = self
            return {'RUNNING_MODAL'}
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def modal(self, context, event):
        if context.scene != self.scene or (event.type == 'ESC' and event.value == 'PRESS'):
            self.cancelled.set()
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        if context.screen:
            for area in context.screen.areas:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()
        if not self.future.done():
            return {'PASS_THROUGH'}
        try:
            result = self.future.result()
            if self.cancelled.is_set():
                raise CancelledError('Decorator cache rebuild cancelled.')
            draft = decorators.draft_for(self.scene)
            with save_history.build_snapshot(self.scene, self.path) as reads:
                if (not draft or str(self.path) != draft.source or self.reads != reads
                        or self.edit != decorators.live_edit(context, draft)
                        or self.zones != zone_sets.edit_for(context, self.path, self.root)):
                    raise ValueError('The Blender draft changed during the build. Rebuild the current version.')
            if self.selected_only:
                self.report({'INFO'}, f'Verified rebuilt decorator caches in {result[0][0]}.')
            else:
                self.report({'INFO'}, f'Verified rebuilt decorator caches in {len(result)} zone sets.')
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


def draw(layout):
    if _job is None:
        layout.operator('nwo.build_all_decorator_caches', text='Rebuild Zone Set…', icon='MOD_BUILD').selected_only = True
        layout.operator('nwo.build_all_decorator_caches', icon='MOD_BUILD').selected_only = False
        return
    cancelling = _job.cancelled.is_set()
    layout.label(text='Cancelling rebuild…' if cancelling else _job.progress.text)
    row = layout.row()
    row.enabled = not cancelling
    row.operator('nwo.build_all_decorator_caches', text='Cancel Zone Set Rebuild', icon='X').cancel_build = True


def register():
    bpy.utils.register_class(NWO_DecoratorRebuildZone)
    bpy.utils.register_class(NWO_OT_BuildAllDecoratorCaches)


def unregister():
    global _job, _executor
    if _job is not None:
        _job.cancelled.set()
        _job = None
    if _executor is not None:
        _executor.shutdown(wait=False, cancel_futures=True)
        _executor = None
    bpy.utils.unregister_class(NWO_OT_BuildAllDecoratorCaches)
    bpy.utils.unregister_class(NWO_DecoratorRebuildZone)
