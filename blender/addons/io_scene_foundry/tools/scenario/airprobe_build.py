"""Stage explicit Reach airprobe builds in Blender's undo history."""
from concurrent.futures import CancelledError, ThreadPoolExecutor
from dataclasses import asdict
from functools import lru_cache
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import bpy

from ... import scenario_build_logs, utils
from ...tags import scenario_airprobe_bake as bake, scenario_airprobe_build as builds
from . import airprobe_farm, airprobes, navigation_rebuild, save_history, trigger_volumes


DRAFT = 'foundry_airprobe_builds'
_job = _executor = None


@lru_cache(maxsize=4)
def records(raw):
    return json.loads(raw)


@lru_cache(maxsize=2)
def decoded(raw, path):
    item = records(raw).get(str(path))
    if item is None:
        return None
    points = airprobes.decode(json.dumps(item['points']))
    samples = []
    for row in item['samples']:
        table = row.get('baked')
        baked = None if table is None else tuple(builds.BakedProbe(
            p['name'], tuple(p['position']), p['bsp_mask'], p['analytical_light'], tuple(p['coefficients'])) for p in table)
        samples.append(builds.Samples(row['row'], row['source'], row['destination'],
                                      tuple((i, tuple(values)) for i, values in row['updates']), baked))
    return builds.Build(points, item['lightmap'], item['destination'],
                        tuple((Path(path), stamp) for path, stamp in item['checks']), tuple(samples),
                        tuple(item['unmatched']), item.get('lighting_revision', ''),
                        tuple(item['zone']) if item.get('zone') is not None else None,
                        tuple(item.get('unlit', ())))


def build_for(scene, path):
    return decoded(scene.get(DRAFT, '{}'), path)


def stage_in_scene(scene, path, result):
    value = asdict(result)
    value['checks'] = [(str(path), stamp) for path, stamp in result.checks]
    items = json.loads(scene.get(DRAFT, '{}'))
    items[str(path)] = value
    scene[DRAFT] = json.dumps(items, separators=(',', ':'))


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


class NWO_AirprobeBakeZone(bpy.types.PropertyGroup):
    pass


class NWO_OT_ApplyManualAirprobeLighting(bpy.types.Operator):
    bl_idname = 'nwo.apply_manual_airprobe_lighting'
    bl_label = 'Apply Manual Lighting'
    bl_description = ('Use Reach Tool to update baked samples matching the manual airprobe names. '
                      'Stage the result for Save Scenario Tag')
    bl_options = {'UNDO'}

    action: bpy.props.EnumProperty(items=(('BUILD', 'Apply Manual Lighting', ''), ('AUTO', 'Bake Airprobes', ''),
                                          ('CANCEL', 'Cancel', ''), ('DISCARD', 'Discard', '')),
                                   options={'HIDDEN', 'SKIP_SAVE'})
    scope: bpy.props.EnumProperty(name='BSPs', items=(
        ('SELECTED', 'Selected BSP', 'Bake the selected BSP'),
        ('ZONE', 'Zone Set', 'Bake the lit BSPs in the selected zone set'),
        ('ALL', 'All Lit BSPs', 'Bake every BSP with saved surface lighting')), options={'SKIP_SAVE'})
    bsp: bpy.props.StringProperty(name='BSP', options={'SKIP_SAVE'})
    zone_name: bpy.props.StringProperty(name='Zone Set', options={'SKIP_SAVE'})
    zone_choices: bpy.props.CollectionProperty(type=NWO_AirprobeBakeZone, options={'SKIP_SAVE'})
    quality: bpy.props.EnumProperty(name='Quality', items=(
        ('draft', 'Draft', 'Draft direct lighting'),
        ('direct_only', 'Direct Only', 'Direct lighting without bounced light'),
        ('low', 'Low', 'Low quality with bounced light'),
        ('medium', 'Medium', 'Medium quality with bounced light'),
        ('high', 'High', 'High quality with bounced light'),
        ('super_slow', 'Super Slow', 'Highest quality with bounced light')), options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.action == 'AUTO':
            return 'Bake the current airprobe positions using saved scenario lighting and stage them for Save Scenario Tag'
        if properties.action == 'CANCEL':
            return 'Stop the current airprobe build'
        if properties.action == 'DISCARD':
            return 'Discard the result staged for Save Scenario Tag'
        return cls.bl_description

    @classmethod
    def poll(cls, context):
        from . import clusters
        state = clusters.browser(context)
        return utils.get_game() == 'reach' and bool(state and state.source)

    def invoke(self, context, event):
        if self.action == 'AUTO':
            from . import clusters, zone_sets
            state = clusters.browser(context)
            self.bsp = state.bsp
            self.zone_choices.clear()
            self.zone_error = ''
            try:
                path, root = trigger_volumes.source_path(state.source)
                reads = save_history.floor_reads(context.scene, path)
                catalog = zone_sets.authored_catalog(context.scene, path, root, reads)
                self.picker = (context.scene.session_uid, path, catalog)
                for entry in catalog.sets:
                    if entry.name and entry.bsps:
                        self.zone_choices.add().name = entry.name
                draft = zone_sets.draft_for(context.scene)
                active = zone_sets.selected(draft) if draft and draft.source == str(path) else None
                if self.zone_name not in self.zone_choices:
                    if active and active.name in self.zone_choices:
                        self.zone_name = active.name
                    else:
                        self.zone_name = self.zone_choices[0].name if self.zone_choices else ''
            except (OSError, RuntimeError, ValueError) as exc:
                self.zone_error = str(exc)
            return context.window_manager.invoke_props_dialog(self, width=400, title='Bake Airprobes', confirm_text='Bake')
        return self.execute(context)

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
        self.layout.prop(self, 'quality')
        self.layout.label(text='Baked airprobes are staged for Save Scenario Tag.')

    def execute(self, context):
        global _job, _executor
        from . import clusters, zone_sets

        if self.action == 'CANCEL':
            if _job is not None:
                _job.cancelled.set()
            return {'CANCELLED'}
        try:
            state = clusters.browser(context)
            if state is None or not state.source or utils.get_game() != 'reach':
                return {'CANCELLED'}
            path, root = trigger_volumes.source_path(state.source)
            pending = build_for(context.scene, path)
            if self.action == 'DISCARD':
                if pending is None:
                    return {'CANCELLED'}
                accept_saved(context.scene, path, pending)
                return {'FINISHED'}
            if _job is not None or pending is not None:
                raise ValueError('Finish or discard the current airprobe build first.')
            self.scene, self.path, self.root = context.scene, path, root
            self.reads = save_history.floor_reads(self.scene, path)
            self.edit = airprobes.edit_for(context, path)
            self.zone = None
            self.cancelled = Event()
            self.progress = SimpleNamespace(text='Preparing baked airprobe samples…')
            relative = Path('foundry_airprobe_build_' + uuid4().hex)
            target = str(relative / path.stem)
            if _executor is None:
                _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Foundry airprobe build')
            cancelled, progress = self.cancelled, self.progress
            report_progress = scenario_build_logs.progress_callback(progress)
            if self.action == 'AUTO':
                selected = None
                if self.scope == 'SELECTED':
                    bsp = clusters.selected_bsp(state, self.bsp or state.bsp)
                    if bsp is None:
                        raise ValueError('Select a BSP to bake.')
                    selected = bsp.index
                elif self.scope == 'ZONE':
                    catalog = zone_sets.authored_catalog(self.scene, path, root, self.reads)
                    picker = self.scene.session_uid, path, catalog
                    if getattr(self, 'picker', picker) != picker:
                        raise ValueError('The scenario or zone sets changed. Open Bake Airprobes again.')
                    matches = [entry for entry in catalog.sets if entry.name.casefold() == self.zone_name.casefold()]
                    if not self.zone_name or len(matches) != 1 or not matches[0].bsps:
                        raise ValueError('Choose a unique zone set with structure BSPs.')
                    self.zone = matches[0].name, matches[0].bsps
                indices = (selected,) if selected is not None else tuple(clusters.selected_bsp(state, row.name).index
                                                                          for row in state.bsps)
                if self.zone is not None:
                    indices = tuple(index for index in indices if self.zone[1] & (1 << index))
                project = utils.get_project_path()
                runners = {
                    index: airprobe_farm.prepare(target, bake.bsp_name(index), self.quality, project, cancelled,
                                                 lambda message, index=index: report_progress(f'BSP {index} · {message}'))
                    for index in indices
                }

                def run(index, overrides):
                    if index not in runners:
                        raise ValueError(f'BSP {index} is absent from the current scenario browser. Reload Cluster Data.')
                    runners[index](overrides)

                self.future = scenario_build_logs.submit(
                    _executor, 'Airprobe Bake', path, root, cancelled,
                    bake.bake, path, root, self.edit, selected, relative, run, cancelled, self.reads, report_progress,
                    zone=self.zone)
            else:
                runner = utils.prepare_tool(['scenario-manually-update-air-probes', target, 'false'],
                                            force_tool=True, in_background=True)
                self.future = scenario_build_logs.submit(
                    _executor, 'Manual Airprobes', path, root, cancelled,
                    builds.compile_samples, path, root, self.edit, relative,
                    lambda: navigation_rebuild.run_tool(runner, cancelled), cancelled, self.reads, report_progress)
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
                raise CancelledError('Airprobe build cancelled.')
            if (Path(utils.get_tags_path()).resolve() != self.root
                    or self.reads != save_history.floor_reads(self.scene, self.path)
                    or self.edit != airprobes.edit_for(context, self.path)):
                raise ValueError('The airprobe definitions changed during the build. Run the build again.')
            if self.zone is not None:
                name, mask = self.zone
                catalog = zone_sets.authored_catalog(self.scene, self.path, self.root, self.reads)
                if [entry.bsps for entry in catalog.sets if entry.name == name] != [mask]:
                    raise ValueError(f'{name}: the BSP membership changed. Bake the zone set again.')
            skipped = f' Skipped {len(result.unlit)} BSP(s) without saved surface lighting.' if result.unlit else ''
            if not result.samples:
                remaining = f' {len(result.unmatched)} probe names still need a lighting bake.' if result.unmatched else ''
                self.report({'INFO'}, 'The baked airprobe tables are already up to date.' + remaining + skipped)
                return {'CANCELLED'}
            stage_in_scene(self.scene, self.path, result)
            if result.automatic:
                count = len(result.samples)
                message = f'Airprobe bake staged for {count} BSP{"s" if count != 1 else ""}. Use Save Scenario Tag to apply.'
            else:
                message = f'Manual lighting staged for {result.count} baked samples. Use Save Scenario Tag to apply.'
            self.report({'INFO'}, message + skipped)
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


def draw(layout, context, path):
    if _job is not None:
        layout.label(text='Cancelling…' if _job.cancelled.is_set() else _job.progress.text)
        layout.operator('nwo.apply_manual_airprobe_lighting', text='Cancel Build', icon='X').action = 'CANCEL'
        return
    plan = build_for(context.scene, path)
    if plan is None:
        column = layout.column(align=True)
        column.operator_context = 'INVOKE_DEFAULT'
        column.operator('nwo.apply_manual_airprobe_lighting', text='Bake Airprobes', icon='MOD_BUILD').action = 'AUTO'
        column.operator('nwo.apply_manual_airprobe_lighting', icon='LIGHT').action = 'BUILD'
        return
    layout.label(text='Baked airprobes staged for save' if plan.automatic else 'Manual lighting staged for save', icon='DOT')
    if plan.unlit:
        layout.label(text=f'{len(plan.unlit)} BSP(s) skipped without saved surface lighting', icon='INFO')
    if plan.unmatched:
        layout.label(text=f'{len(plan.unmatched)} probe names need an initial lighting bake.', icon='INFO')
    layout.operator('nwo.apply_manual_airprobe_lighting', text='Discard Build', icon='LOOP_BACK').action = 'DISCARD'


def shutdown():
    global _job, _executor
    if _job is not None:
        _job.cancelled.set()
        _job = None
    if _executor is not None:
        _executor.shutdown(wait=False, cancel_futures=True)
        _executor = None
    decoded.cache_clear()
    records.cache_clear()
