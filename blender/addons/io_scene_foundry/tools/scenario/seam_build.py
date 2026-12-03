"""Compile a detached seam preview while Sapien Live View stays open."""
from concurrent.futures import CancelledError, ThreadPoolExecutor
from functools import partial
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import bpy

from ... import scenario_build_logs, utils
from ...game import reach_lightmap_preview, reach_seam_build
from ...tool_process import MonitoredToolProcess
from . import navigation_rebuild, trigger_volumes


_job = _executor = None
_packages = {}
STAGED = 'foundry_structure_builds'


def staged_for(scene, path):
    token = json.loads(scene.get(STAGED, '{}')).get(str(path))
    return _packages.get(token)


def set_staged(scene, path, package=None):
    previous = scene.get(STAGED, '{}')
    records = json.loads(previous)
    if package is None:
        records.pop(str(path), None)
    else:
        token = uuid4().hex
        _packages[token] = package
        records[str(path)] = token
    scene[STAGED] = json.dumps(records, sort_keys=True)

    def restore():
        scene[STAGED] = previous

    return restore


def run_tool(executable, working, sidecar, cancelled, bsp=None):
    flags = ('farm_seams', '1', 'seam_debug', 'suppress_errors_to_vrml') if bsp is None else ('farm_bsp', '1', 'force', 'draft', bsp)
    arguments = [str(executable), 'import', str(sidecar), *flags]
    return run_logged_tool(arguments, working, f'{bsp or "seams"}.log', cancelled)


def run_logged_tool(arguments, working, filename, cancelled, patches=None):
    log = working / filename
    try:
        with log.open('wb', buffering=0) as stream:
            def launch():
                return MonitoredToolProcess(utils._popen_tool, arguments, working, stdout=stream, stderr=stream,
                                            tool_patches=patches)

            navigation_rebuild.run_tool(launch, cancelled)
    finally:
        output = log.read_text(encoding='utf-8', errors='replace')
        if output:
            print(output, end='', flush=True)
    return output


def run_lightmap_tool(executable, cancelled, patches, working, arguments, *, stop=None):
    filename = arguments[0]
    if filename.startswith('faux_farm_') and len(arguments) == 4:
        filename += f'-{arguments[2]}'
        scenario_build_logs.note(f'{arguments[0]} · worker {int(arguments[2]) + 1} of {arguments[3]}')
    stop = stop or cancelled
    try:
        output = run_logged_tool([str(executable), *arguments], working, f'{filename}.log', stop, patches)
    except (OSError, RuntimeError) as exc:
        if stop.is_set():
            raise CancelledError('Rebuilt lightmap bake cancelled.') from exc
        raise RuntimeError(f'{filename}: {exc}') from exc
    reach_lightmap_preview.check_tool_output(filename, output)


def default_source(state):
    data = Path(utils.get_data_path()).resolve()
    path = Path(state.source).relative_to(state.root)
    return data / path.with_suffix('.sidecar.xml')


class NWO_OT_CompileSeamPreview(bpy.types.Operator):
    bl_idname = 'nwo.compile_seam_preview'
    bl_label = 'Compile Seam Preview'
    bl_description = 'Compile a Reach scenario sidecar in isolation and compare it with the saved structure tags'
    bl_options = {'UNDO'}

    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(default='*.sidecar.xml', options={'HIDDEN', 'SKIP_SAVE'})
    build_bsps: bpy.props.BoolProperty(name='Build Matching BSPs', options={'HIDDEN', 'SKIP_SAVE'})
    verify_bsps: bpy.props.BoolProperty(name='Check Decals and Firing Points',
        description='Compare decal projections and firing-point sectors in private Sapien sessions', options={'SKIP_SAVE'})
    verify_all_zones: bpy.props.BoolProperty(name='Check All Zone Sets',
        description='Check each authored zone set that has structure BSPs. Large maps may take several minutes',
        options={'SKIP_SAVE'})
    bake_lightmaps: bpy.props.BoolProperty(name='Bake Rebuilt Lightmaps',
        description='Bake the BSPs with saved lightmaps in an isolated Tool session. Bake all BSPs for a new map', options={'SKIP_SAVE'})
    lightmap_bsp: bpy.props.StringProperty(name='Lighting Preview BSP',
        description='Choose one BSP to preview its rebuilt lighting. Leave empty to bake all lit BSPs', options={'SKIP_SAVE'})
    prepare_save: bpy.props.BoolProperty(name='Prepare for Save Scenario Tag',
        description='Build lighting, navigation, visibility and audibility in isolation. Verify every zone set before staging',
        options={'SKIP_SAVE'})
    navigation_zone: bpy.props.StringProperty(name='Additional Navigation Zone Set',
        description='Run a second navigation build for a saved zone set after building all BSPs. Leave empty for a single pass',
        options={'SKIP_SAVE'})
    action: bpy.props.EnumProperty(items=(('BUILD', 'Compile', ''), ('CANCEL', 'Cancel', ''), ('DISCARD', 'Discard', '')),
                                   options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        from . import clusters
        state = clusters.browser(context)
        return utils.get_game() == 'reach' and bool(state and state.source)

    def invoke(self, context, event):
        from . import clusters
        if self.action != 'BUILD':
            return self.execute(context)
        default = default_source(clusters.browser(context))
        if default.is_file():
            self.filepath = str(default)
            return context.window_manager.invoke_props_dialog(self) if self.build_bsps else self.execute(context)
        self.filepath = str(default if default.parent.is_dir() else Path(utils.get_data_path()))
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def draw(self, context):
        from . import clusters

        if self.build_bsps:
            self.layout.prop(self, 'prepare_save')
            if self.prepare_save:
                if (state := clusters.browser(context)) is not None and state.zones:
                    self.layout.prop_search(self, 'navigation_zone', state, 'zones')
            else:
                self.layout.prop(self, 'verify_bsps')
                if self.verify_bsps:
                    self.layout.prop(self, 'verify_all_zones')
                    self.layout.prop(self, 'bake_lightmaps')
                    if self.bake_lightmaps and (state := clusters.browser(context)) is not None and state.bsps:
                        self.layout.prop_search(self, 'lightmap_bsp', state, 'bsps')
            if (self.prepare_save or self.verify_bsps and self.bake_lightmaps) and (
                    settings := getattr(context.scene, 'nwo_export', None)) is not None:
                self.layout.prop(settings, 'lightmap_quality')
                self.layout.prop(settings, 'lightmap_threads')

    def execute(self, context):
        global _job, _executor
        from . import clusters, structure_inspection

        if self.action == 'CANCEL':
            if _job is not None:
                _job.cancelled.set()
            return {'CANCELLED'}
        state = clusters.browser(context)
        if self.action == 'DISCARD':
            set_staged(context.scene, Path(state.source))
            structure_inspection.set_seam_preview(state, None)
            return {'FINISHED'}
        try:
            if _job is not None:
                raise ValueError('A seam build is already running.')
            self.path, self.root = trigger_volumes.source_path(state.source)
            project = Path(utils.get_project_path()).resolve()
            tool = project / 'tool_fast.exe'
            if not tool.is_file():
                tool = project / 'tool.exe'
            if not tool.is_file():
                raise OSError('Reach Tool is required to compile seams.')
            source = Path(self.filepath) if self.filepath else default_source(state)
            data = utils.get_data_path()
            self.scene = context.scene
            self.cancelled = Event()
            self.progress = SimpleNamespace(text='Reading the scenario sidecar…')
            if _executor is None:
                _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Foundry seam build')
            cancelled, progress = self.cancelled, self.progress
            report_progress = scenario_build_logs.progress_callback(progress)
            verifier = None
            if self.build_bsps and (self.verify_bsps or self.prepare_save):
                from ...game.sapien_structure_review import navigation_build_scope, verify

                navigation_zone = ''
                if self.prepare_save and self.navigation_zone:
                    from ...tags.backend import read_only_tags
                    from ...tags.scenario import ScenarioDocument

                    choice = clusters.zone_set(state, self.navigation_zone)
                    navigation_zone = choice.name if choice is not None else self.navigation_zone
                    with read_only_tags(), ScenarioDocument(self.path, tags_root=self.root, game='reach', must_exist=True) as document:
                        navigation_build_scope(document, navigation_zone)
                bake = None
                if self.bake_lightmaps or self.prepare_save:
                    from ...game.patches import ToolPatcher

                    patches = ToolPatcher(tool).reach_lightmap_color(return_patches=True) if tool.name == 'tool_fast.exe' else None
                    settings = getattr(context.scene, 'nwo_export', None)
                    quality = getattr(settings, 'lightmap_quality', '') or 'direct_only'
                    workers = getattr(settings, 'lightmap_threads', 1)
                    only_bsp = ''
                    if self.lightmap_bsp and not self.prepare_save:
                        selected = clusters.selected_bsp(state, self.lightmap_bsp)
                        if selected is None:
                            raise ValueError('Choose a lighting preview BSP from the current scenario.')
                        only_bsp = selected.path
                    runner = partial(run_lightmap_tool, tool, cancelled, patches)
                    bake = lambda working, path, baseline: reach_lightmap_preview.bake(
                        working, path, baseline, self.root, runner, cancelled, report_progress,
                        quality=quality, workers=workers, only_bsp=only_bsp)
                verifier = partial(verify, project, self.path, self.root, cancelled=cancelled,
                                   progress=report_progress, all_zones=self.verify_all_zones, bake=bake,
                                   prepare_save=self.prepare_save, navigation_zone=navigation_zone)
            allow_proxy_decals = getattr(getattr(context.scene, 'nwo_export', None), 'allow_proxy_decals', False)
            label = 'Structure and Lightmaps' if self.bake_lightmaps or self.prepare_save else 'Structure and Seams'
            self.future = scenario_build_logs.submit(
                _executor, label, self.path, self.root, cancelled,
                reach_seam_build.build, project, source, self.path, self.root,
                lambda work, sidecar, bsp=None: run_tool(tool, work, sidecar, cancelled, bsp),
                cancelled, report_progress, data=data, build_bsps=self.build_bsps,
                allow_proxy_decals=allow_proxy_decals, verify=verifier)
            self.timer = context.window_manager.event_timer_add(.15, window=context.window)
            context.window_manager.modal_handler_add(self)
            _job = self
            clusters.redraw()
            return {'RUNNING_MODAL'}
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def modal(self, context, event):
        from . import clusters, structure_inspection
        state = clusters.browser(context)
        if (context.scene != self.scene or state is None or state.source != str(self.path)
                or (event.type == 'ESC' and event.value == 'PRESS')):
            self.cancelled.set()
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        clusters.redraw()
        if not self.future.done():
            return {'PASS_THROUGH'}
        try:
            if self.cancelled.is_set():
                raise CancelledError('Seam compilation cancelled.')
            result = self.future.result()
            structure_inspection.set_seam_preview(state, result)
            scope = f' across {len(result.bsps)} BSPs' if result.bsps else ''
            self.report({'INFO'}, f'Compiled {len(result.topology.seams)} seams{scope} for preview.')
            if review := result.decal_review:
                if review.package is not None:
                    set_staged(self.scene, self.path, review.package)
                    self.report({'INFO'}, 'Rebuilt structure ready for Save Scenario Tag.')
                elif self.prepare_save:
                    self.report({'WARNING'}, 'Review the unresolved placements and assignments before saving the rebuilt structure.')
                for loss in review.projection_losses:
                    row = int(loss.placement.partition(':')[2]) + 1
                    zones = ', '.join(loss.zone_sets)
                    print(f'Decal placement {row} lost its BSP {loss.bsp + 1} projection in {zones}.', flush=True)
                for binding in review.firing_points.unverified:
                    area = f'area {binding.area + 1}' if binding.area >= 0 else 'unassigned area'
                    zone = binding.zone_name or f'zone {binding.zone + 1}'
                    message = f'Firing point {binding.point + 1} in {zone}, {area}, lost its BSP {binding.bsp + 1} binding.'
                    print(f'{message} {binding.review_detail}'.rstrip(), flush=True)
                for issue in review.attachment_issues:
                    scope = f' in BSP {issue.bsp + 1}' if issue.bsp >= 0 else ''
                    print(f'{issue.kind.capitalize()} · {issue.label}{scope}. {issue.detail}', flush=True)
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


def draw(layout, state, preview):
    if _job is not None:
        layout.label(text='Cancelling…' if _job.cancelled.is_set() else _job.progress.text)
        layout.operator('nwo.compile_seam_preview', text='Cancel Compile', icon='X').action = 'CANCEL'
        return
    if preview is not None:
        row = layout.row(align=True)
        row.prop(state, 'seam_preview', toggle=True)
        row.operator('nwo.compile_seam_preview', text='', icon='X').action = 'DISCARD'
        layout.label(text=f'{len(preview.topology.seams)} compiled · {preview.saved_count} saved')
        if preview.bsps and state.seam_preview:
            changed = sum(item.checksum_changed for item in preview.bsps)
            layout.label(text=f'{len(preview.bsps)} BSPs compiled · {changed} geometry checksums changed')
            from . import clusters
            bsp = clusters.selected_bsp(state, state.seam_bsp)
            if bsp is not None:
                item = preview.bsps[bsp.index]
                layout.label(text=f'Clusters {item.cluster_count[0]} → {item.cluster_count[1]}')
                layout.label(text=f'Instances {item.instance_count[0]:,} → {item.instance_count[1]:,}')
                sources = item.cluster_sources
                if sources is not None:
                    layout.label(text=f'{sum(i >= 0 for i in sources)} clusters matched to saved settings')
            if result := preview.decal_review:
                layout.label(text=f'{result.zone} · Matched decals {result.saved} → {result.rebuilt}')
                if result.unverified:
                    layout.label(text=f'{len(result.unverified)} decal placements need review', icon='INFO')
                firing = result.firing_points
                layout.label(text=f'Bound ground firing points {firing.saved} → {firing.rebuilt}')
                if firing.unverified:
                    layout.label(text=f'{len(firing.unverified)} firing-point bindings need review', icon='INFO')
                if result.unresolved_clusters:
                    layout.label(text=f'{len(result.unresolved_clusters)} BSPs have stale cluster records', icon='INFO')
                if lightmaps := result.lightmaps:
                    label = lightmaps.bsps[0] if len(lightmaps.bsps) == 1 else f'{len(lightmaps.bsps)} BSPs'
                    layout.label(text=f'Lightmaps verified for {label}')
                for kind, count in result.unresolved_attachments:
                    layout.label(text=f'{kind.capitalize()} bindings needing review · {count}', icon='INFO')
    if staged_for(state.scene, Path(state.source)) is not None:
        layout.label(text='Rebuilt structure ready for Save Scenario Tag', icon='CHECKMARK')
        if preview is None:
            layout.operator('nwo.compile_seam_preview', text='Discard Prepared Structure', icon='X').action = 'DISCARD'
    row = layout.row()
    row.operator_context = 'INVOKE_DEFAULT'
    row.operator('nwo.compile_seam_preview', icon='MOD_BUILD')
    row.operator('nwo.compile_seam_preview', text='Compile BSPs and Seams', icon='MESH_DATA').build_bsps = True


def shutdown():
    global _job, _executor
    if _job is not None:
        _job.cancelled.set()
        _job = None
    if _executor is not None:
        _executor.shutdown(wait=False, cancel_futures=True)
        _executor = None
    _packages.clear()
