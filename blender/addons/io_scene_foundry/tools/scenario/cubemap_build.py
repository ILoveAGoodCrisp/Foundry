"""Generate reflection maps into a Blender draft for Save Scenario Tag."""
from concurrent.futures import CancelledError, ThreadPoolExecutor
from dataclasses import asdict
from functools import lru_cache
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import bpy

from ... import scenario_build_logs, utils
from ...game import reach_cubemap_build
from ...game.reach_remote_patch import resolve_tool
from ...tags import scenario_cubemap_build as tags
from ...tool_process import MonitoredToolProcess
from . import cubemaps, navigation_rebuild, save_history, trigger_volumes, zone_sets


DRAFT = 'foundry_cubemap_builds'
_job = _executor = None


@lru_cache(maxsize=2)
def decoded(raw, path):
    item = json.loads(raw).get(str(path))
    if item is None:
        return None
    points = cubemaps.decode(json.dumps(item['points']))
    bitmaps = tuple(tags.Bitmap(b['bsp'], b['source'], b['destination'], tuple(b['points']), b['data'])
                    for b in item['bitmaps'])
    return tags.Build(points, tuple(item['inputs']), tuple((Path(p), stamp) for p, stamp in item['checks']),
                      bitmaps, tuple(item['missing']), tuple(item.get('scope', ())))


def build_for(scene, path):
    return decoded(scene.get(DRAFT, '{}'), path)


def stage_in_scene(scene, path, result):
    item = asdict(result)
    item['checks'] = [(str(path), stamp) for path, stamp in result.checks]
    drafts = json.loads(scene.get(DRAFT, '{}'))
    drafts[str(path)] = item
    scene[DRAFT] = json.dumps(drafts, separators=(',', ':'))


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


def convert(executable, working, scenario, sources, cancelled):
    log = working / 'conversion.log'
    with log.open('wb') as stream:
        command = [str(executable), 'cubemaps', scenario, str(sources)]
        runner = lambda: MonitoredToolProcess(utils._popen_tool, command, working, stdout=stream, stderr=stream)
        navigation_rebuild.run_tool(runner, cancelled)
    return log.read_text(encoding='utf-8', errors='replace')


class NWO_CubemapBuildZone(bpy.types.PropertyGroup):
    pass


class NWO_OT_BuildScenarioCubemaps(bpy.types.Operator):
    bl_idname = 'nwo.build_scenario_cubemaps'
    bl_label = 'Generate Cubemaps'
    bl_description = 'Capture the current cubemap points in a private TagTest session and stage them for Save Scenario Tag'
    bl_options = {'UNDO'}

    action: bpy.props.EnumProperty(items=(('BUILD', 'Generate', ''), ('CANCEL', 'Cancel', ''), ('DISCARD', 'Discard', '')),
                                   options={'HIDDEN', 'SKIP_SAVE'})
    scope: bpy.props.EnumProperty(name='Apply To', items=(
        ('ALL', 'All BSPs', 'Convert and stage reflections for all captured BSPs'),
        ('SELECTED', 'Selected BSP', 'Convert and stage reflections for one BSP'),
        ('ZONE', 'Zone Set', 'Convert and stage reflections for the BSPs in a zone set')), options={'SKIP_SAVE'})
    bsp: bpy.props.StringProperty(name='BSP', options={'SKIP_SAVE'})
    zone_name: bpy.props.StringProperty(name='Zone Set', options={'SKIP_SAVE'})
    zone_choices: bpy.props.CollectionProperty(type=NWO_CubemapBuildZone, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        from . import clusters
        state = clusters.browser(context)
        return utils.get_game() == 'reach' and bool(state and state.source)

    def invoke(self, context, event):
        if self.action != 'BUILD':
            return self.execute(context)
        from . import clusters
        state = clusters.browser(context)
        self.bsp = self.bsp or state.bsp
        self.zone_error = ''
        self.zone_choices.clear()
        try:
            path, root = trigger_volumes.source_path(state.source)
            reads = save_history.floor_reads(context.scene, path)
            catalog = zone_sets.authored_catalog(context.scene, path, root, reads)
            self.picker = context.scene.session_uid, path, catalog
            for entry in catalog.sets:
                if entry.name and entry.bsps:
                    self.zone_choices.add().name = entry.name
            if self.zone_name not in self.zone_choices:
                current = clusters.zone_set(state)
                self.zone_name = (current.name if current and current.name in self.zone_choices else
                                  self.zone_choices[0].name if self.zone_choices else '')
        except (OSError, RuntimeError, ValueError) as exc:
            self.zone_error = str(exc)
        return context.window_manager.invoke_props_dialog(self, width=390, title='Generate Cubemaps', confirm_text='Generate')

    def draw(self, context):
        from . import clusters
        self.layout.prop(self, 'scope', expand=True)
        if self.scope == 'SELECTED':
            self.layout.prop_search(self, 'bsp', clusters.browser(context), 'bsps')
        elif self.scope == 'ZONE':
            if self.zone_choices:
                self.layout.prop_search(self, 'zone_name', self, 'zone_choices')
            else:
                self.layout.label(text=self.zone_error or 'No named zone sets with structure BSPs.')
        if self.scope != 'ALL':
            self.layout.label(text='Reach captures all BSPs before conversion.')

    def execute(self, context):
        global _job, _executor
        from . import clusters

        if self.action == 'CANCEL':
            if _job is not None:
                _job.cancelled.set()
            return {'CANCELLED'}
        try:
            state = clusters.browser(context)
            path, root = trigger_volumes.source_path(state.source)
            if self.action == 'DISCARD':
                pending = build_for(context.scene, path)
                if pending is None:
                    return {'CANCELLED'}
                accept_saved(context.scene, path, pending)
                return {'FINISHED'}
            if _job is not None or build_for(context.scene, path) is not None:
                raise ValueError('Finish or discard the current cubemap build first.')
            project = Path(utils.get_project_path()).resolve()
            tag_test = resolve_tool(project, 'tag_test', 'reach')
            tool = project / 'tool.exe'
            if not tool.is_file():
                raise OSError('Reach Tool is required to convert cubemap faces.')
            self.scene, self.path, self.root = context.scene, path, root
            self.reads = save_history.floor_reads(self.scene, path)
            self.edit = cubemaps.edit_for(context, path)
            self.zone_edit = None
            scope = ()
            if self.scope == 'SELECTED':
                bsp = clusters.selected_bsp(state, self.bsp or state.bsp)
                if bsp is None:
                    raise ValueError('Select a BSP to generate reflections for.')
                scope = (bsp.index,)
            elif self.scope == 'ZONE':
                catalog = zone_sets.authored_catalog(self.scene, path, root, self.reads)
                picker = self.scene.session_uid, path, catalog
                if getattr(self, 'picker', picker) != picker:
                    raise ValueError('The scenario or zone sets changed. Open Generate Cubemaps again.')
                matches = [entry for entry in catalog.sets if entry.name.casefold() == self.zone_name.casefold()]
                if not self.zone_name or len(matches) != 1 or not matches[0].bsps:
                    raise ValueError('Choose a unique zone set with structure BSPs.')
                mask = matches[0].bsps
                scope = tuple(i for i in range(mask.bit_length()) if mask & (1 << i))
                self.zone_edit = zone_sets.edit_for(context, path, root)
            self.cancelled = Event()
            self.progress = SimpleNamespace(text='Preparing the cubemap capture…')
            if _executor is None:
                _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Foundry cubemap build')
            cancel, progress = self.cancelled, self.progress
            self.future = scenario_build_logs.submit(
                _executor, 'Cubemaps', path, root, cancel,
                reach_cubemap_build.build, tag_test, project, root, path, self.edit,
                self.reads, lambda cwd, scenario, files: convert(tool, cwd, scenario, files, cancel),
                cancel, scenario_build_logs.progress_callback(progress), scope=scope, zone_edit=self.zone_edit)
            self.timer = context.window_manager.event_timer_add(.2, window=context.window)
            context.window_manager.modal_handler_add(self)
            _job = self
            clusters.redraw()
            return {'RUNNING_MODAL'}
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def modal(self, context, event):
        from . import clusters
        if context.scene != self.scene or (event.type == 'ESC' and event.value == 'PRESS'):
            self.cancelled.set()
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        clusters.redraw()
        if not self.future.done():
            return {'PASS_THROUGH'}
        try:
            result = self.future.result()
            if self.cancelled.is_set():
                raise CancelledError('Cubemap generation cancelled.')
            if (Path(utils.get_tags_path()).resolve() != self.root
                    or self.reads != save_history.floor_reads(self.scene, self.path)
                    or self.edit != cubemaps.edit_for(context, self.path)
                    or (self.scope == 'ZONE' and self.zone_edit != zone_sets.edit_for(context, self.path, self.root))):
                raise ValueError('The cubemap draft changed during capture. Generate Cubemaps again.')
            stage_in_scene(self.scene, self.path, result)
            count = len(result.bitmaps)
            self.report({'INFO'}, f'Cubemap reflections staged for {count} BSP{"s" if count != 1 else ""}. '
                                  'Use Save Scenario Tag to apply.')
            return {'FINISHED'}
        except CancelledError as exc:
            self.report({'INFO'}, str(exc))
            return {'CANCELLED'}
        except (OSError, ValueError, RuntimeError, ReferenceError) as exc:
            self.report({'INFO'} if self.cancelled.is_set() else {'ERROR'}, str(exc))
            return {'CANCELLED'}
        finally:
            self.finish(context)

    def finish(self, context):
        global _job
        from . import clusters
        if self.timer is not None:
            context.window_manager.event_timer_remove(self.timer)
            self.timer = None
        if _job is self:
            _job = None
        clusters.redraw()

    def cancel(self, context):
        if hasattr(self, 'cancelled'):
            self.cancelled.set()
            self.finish(context)


def draw(layout, context, source):
    if _job is not None:
        layout.label(text='Cancelling…' if _job.cancelled.is_set() else _job.progress.text)
        layout.operator('nwo.build_scenario_cubemaps', text='Cancel Capture', icon='X').action = 'CANCEL'
        return
    plan = build_for(context.scene, source)
    if plan is None:
        row = layout.row()
        row.operator_context = 'INVOKE_DEFAULT'
        row.operator('nwo.build_scenario_cubemaps', icon='MOD_BUILD')
        return
    count = len(plan.bitmaps)
    layout.label(text=f'Reflections staged for {count} BSP{"s" if count != 1 else ""}', icon='DOT')
    if plan.missing:
        layout.label(text=f'Points without captures · {len(plan.missing)}', icon='INFO')
    layout.operator('nwo.build_scenario_cubemaps', text='Discard Capture', icon='LOOP_BACK').action = 'DISCARD'


def shutdown():
    global _job, _executor
    if _job is not None:
        _job.cancelled.set()
        _job = None
    if _executor is not None:
        _executor.shutdown(wait=False, cancel_futures=True)
        _executor = None
    decoded.cache_clear()
