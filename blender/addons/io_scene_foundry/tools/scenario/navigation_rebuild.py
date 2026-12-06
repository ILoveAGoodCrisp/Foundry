"""Build Reach navigation and sample live walkable floors for AI areas."""
from base64 import b64decode, b64encode
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
import json
from math import atan2, cos, sin
from pathlib import Path
from subprocess import CalledProcessError, TimeoutExpired
from threading import Event
from textwrap import wrap
from types import SimpleNamespace
from uuid import uuid4
import zlib

import bpy
from bpy.app.handlers import persistent

from ... import scenario_build_logs, utils
from ...mantini import mantini_spatial_native
from ...tags import scenario_floor_points, scenario_navigation, scenario_pathfinding
from ...tags.scenario_save_history import transaction
from . import jump_hints, navigation_edit, save_history, trigger_volumes, workspaces


@dataclass
class Job:
    scene: object
    path: Path
    revision: str
    cancelled: Event
    future: object
    reads: dict
    live: tuple | None = None
    progress: object = None
    zone_catalog: object = None
    zone_name: str = ''


_executor = _job = None
_status = ('', '', False)
DRAFT = 'foundry_navigation_builds'


def slot(path):
    return sha256(str(path).casefold().encode()).hexdigest()[:32]


def staged(scene, path):
    return scene.get(DRAFT, {}).get(slot(path))


def build_for(scene, path):
    item = staged(scene, path)
    if item is None:
        return None
    stamp, inputs, checks, count, unresolved, area, links, *scope = json.loads(item['metadata'])
    return scenario_pathfinding.Build(stamp, tuple(inputs), tuple(map(tuple, checks)),
                                      zlib.decompress(b64decode(item['data'], validate=True)), count, unresolved,
                                      tuple(area) if area is not None else None, links, scope[0] if scope else 0,
                                      tuple(map(tuple, scope[1])) if len(scope) > 1 else (),
                                      scope[2] if len(scope) > 2 else 0, scope[3] if len(scope) > 3 else False,
                                      scope[4] if len(scope) > 4 else None)


def pack_build(result):
    return result, {
        'metadata': json.dumps((result.stamp, result.inputs, result.dependencies, result.count,
                                result.unresolved, result.area, result.jump_links, result.bsp_mask, result.covered_areas,
                                result.requested_bsp_mask, result.all_bsps, result.rail_links)),
        'data': b64encode(zlib.compress(result.data, level=1)).decode('ascii'),
    }


def accept_saved(scene, path, build):
    if build is None:
        return lambda: None
    key = slot(path)
    before = scene[DRAFT][key].to_dict()
    del scene[DRAFT][key]
    hint_draft = jump_hints.draft_for(scene)
    hint_targets = (hint_draft.rebuild_targets, hint_draft.well_rebuild_targets) if hint_draft else None
    draft = navigation_edit.draft_for(scene)
    pending = (draft.rebuild_targets, draft.rebuild_areas, draft.rebuild_shapes)
    if build.area is None and (build.all_bsps or not build.bsp_mask):
        navigation_edit.set_rebuild_needed(draft, False, source=str(path))
        jump_hints.set_rebuild_needed(scene, path, False)
        jump_hints.set_rebuild_needed(scene, path, False, wells=True)
    elif build.area is not None and not build.unresolved:
        navigation_edit.accept_partial_rebuild(draft, (build.area,), str(path))
    elif build.bsp_mask and not build.unresolved:
        navigation_edit.accept_partial_rebuild(draft, build.covered_areas, str(path), rebuilt_shapes=True)

    def restore():
        scene[DRAFT][key] = before
        draft.rebuild_targets, draft.rebuild_areas, draft.rebuild_shapes = pending
        if hint_draft is not None:
            hint_draft.rebuild_targets, hint_draft.well_rebuild_targets = hint_targets

    return restore


def run_tool(runner, cancelled):
    if cancelled.is_set():
        raise RuntimeError('Rebuild cancelled.')
    process = runner()
    while not cancelled.is_set():
        try:
            process.wait(timeout=.25)
            return
        except TimeoutExpired:
            continue
        except CalledProcessError as exc:
            raise RuntimeError(f'Reach Tool stopped with exit code {exc.returncode}. See Build Logs in Halo Bridge Diagnostics.') from exc
    try:
        process.terminate()
        process.wait(timeout=5)
    except (OSError, CalledProcessError):
        pass
    except TimeoutExpired:
        process.kill()
        try:
            process.wait()
        except CalledProcessError:
            pass
    raise RuntimeError('Rebuild cancelled.')


def redraw():
    from . import objectives
    objectives.redraw(None, bpy.context)


def floor_view(context, draft):
    view = matching_view(context, Path(draft.source), Path(draft.tags_root))
    if view is None:
        raise ValueError('Open this scenario in Live View to query walkable surfaces.')
    session = view.session
    if getattr(session.process, 'mantini_pose_version', 0) < 12 and getattr(session.process, 'sapien_sync_version', 0) < 4:
        raise ValueError('Relaunch Live View to enable firing-point surface queries.')
    return view


def submit_floor(session, source, operation, cancelled, *, moving=False, layered=False):
    def query(client, deadline):
        from ...game import sapien_sync_native
        sapien = getattr(session.process, 'sapien_sync_version', 0) >= 4
        def snapshot():
            if sapien:
                result = session.info().connections, sapien_sync_native.model_context(session.process)
                if result[1][0].replace('\\', '/').casefold() != source.replace('\\', '/').removesuffix('.scenario').casefold():
                    raise ValueError('The loaded Sapien map differs from the navigation draft')
                return result
            return mantini_spatial_native.map_snapshot(session, source)
        expected = snapshot()
        active_bsps = None
        if sapien and layered:
            from ...game.sapien_navigation import loaded_floor_bsps
            active_bsps = loaded_floor_bsps(session, expected, deadline)

        def cast(origin, distance):
            if cancelled.is_set():
                raise RuntimeError('Floor query cancelled.')
            if sapien:
                from ...game.sapien_navigation import floor_sector
                return floor_sector(session, origin, distance, deadline, expected)
            return mantini_spatial_native.floor_sector(session, client, deadline, origin, distance, expected=expected)

        def trace(origin, vector):
            if cancelled.is_set():
                raise RuntimeError('Floor query cancelled.')
            if sapien:
                from ...game.sapien_navigation import sector_trace
                return sector_trace(session, origin, vector, deadline, expected)
            return mantini_spatial_native.floor_trace(session, client, deadline, origin, vector, expected=expected)

        if moving:
            bind_moving = bind_airborne = None
            if sapien:
                from ...game.sapien_authoring import Memory
                from ...game.sapien_navigation import GroundBindings, airborne_locations
                moving_ground = GroundBindings(Memory(session), deadline)

                def bind_moving(document, request):
                    if cancelled.is_set():
                        raise RuntimeError('Floor query cancelled.')
                    return moving_ground(document, request)

                def bind_airborne(points):
                    return airborne_locations(session, expected, points, deadline, cancelled=cancelled)
            result = operation(cast, bind_moving, bind_airborne)
        elif layered:
            result = operation(cast, trace)
        else:
            result = operation(cast)
        if cancelled.is_set() or snapshot() != expected:
            raise ValueError('The firing-point query was cancelled or the game map changed.')
        if active_bsps is not None and loaded_floor_bsps(session, expected, deadline) != active_bsps:
            raise ValueError('The loaded BSP set changed during generation. Generate the grid again.')
        return result
    return session._submit_operation(query, 120)


def start_job(operator, context, job, message):
    global _job, _status
    operator.job = _job = job
    operator.timer = context.window_manager.event_timer_add(.2, window=context.window)
    context.window_manager.modal_handler_add(operator)
    _status = (str(job.path), message, False)
    redraw()
    return {'RUNNING_MODAL'}


def end_job(operator, context):
    global _job
    if operator.timer is not None:
        context.window_manager.event_timer_remove(operator.timer)
        operator.timer = None
    if _job is operator.job:
        _job = None
    redraw()


def cancel_job(operator, context):
    if hasattr(operator, 'job'):
        operator.job.cancelled.set()
        end_job(operator, context)


def modal_job(operator, context, event):
    global _status
    job = operator.job
    if context.scene != job.scene or (event.type == 'ESC' and event.value == 'PRESS'):
        job.cancelled.set()
    if event.type != 'TIMER':
        return {'PASS_THROUGH'}
    if not job.future.done():
        if job.progress is not None and _status[1] != job.progress.text:
            _status = str(job.path), job.progress.text, False
            redraw()
        return {'PASS_THROUGH'}
    try:
        if job.cancelled.is_set():
            _status = (str(job.path), 'Navigation build cancelled.', False)
            return {'CANCELLED'}
        result, packed = job.future.result()
        draft = navigation_edit.draft_for(job.scene)
        if (draft.source != str(job.path) or draft.revision != job.revision
                or job.reads != save_history.floor_reads(job.scene, job.path)
                or navigation_edit.collect_changes(context, draft)):
            raise ValueError('The navigation draft changed during the build. Rebuild again from the saved tag.')
        if job.live is not None:
            view = matching_view(context, job.path, Path(draft.tags_root))
            if view is None or (view, view.map, view.connections) != job.live:
                raise ValueError('Live View changed while checking the firing points. Reattach them again.')
        if job.zone_catalog is not None:
            from . import zone_sets
            current = zone_sets.authored_catalog(job.scene, job.path, Path(draft.tags_root), job.reads)
            if current != job.zone_catalog:
                raise ValueError('The zone sets changed during the build. Rebuild the selected zone set again.')
        if DRAFT not in job.scene:
            job.scene[DRAFT] = {}
        job.scene[DRAFT][slot(job.path)] = packed
        message = (f'Verified {result.count:,} firing point bindings.' if result.area is not None
                   else f'Built {result.count:,} navigation sectors.')
        if result.bsp_mask:
            scope = 'BSP(s)' if result.all_bsps or job.zone_name else 'active BSP(s)'
            message = f'Built {result.count:,} navigation sectors for {result.bsp_mask.bit_count()} {scope}.'
            if job.zone_name:
                message = f'{job.zone_name} · {message}'
            if skipped := (result.requested_bsp_mask & ~result.bsp_mask).bit_count():
                message += f' Sapien skipped {skipped} BSP(s).'
        if result.unresolved:
            message += f' {result.unresolved:,} firing points have no verified binding.'
        message += ' Use Save Scenario Tag to apply.'
        _status = (str(job.path), message, True)
        operator.report({'INFO'}, message)
        return {'FINISHED'}
    except (OSError, RuntimeError, ValueError, ReferenceError) as exc:
        _status = (str(job.path), str(exc), False)
        operator.report({'ERROR'}, str(exc))
        return {'CANCELLED'}
    finally:
        end_job(operator, context)


@persistent
def clear(_=None):
    global _executor, _job, _status
    if _job is not None:
        _job.cancelled.set()
        _job = None
    if _executor is not None:
        _executor.shutdown(wait=False, cancel_futures=True)
        _executor = None
    _status = ('', '', False)


class NWO_NavigationRebuildZone(bpy.types.PropertyGroup):
    pass


class NWO_OT_RebuildAINavigation(bpy.types.Operator):
    bl_idname = 'nwo.rebuild_ai_navigation'
    bl_label = 'Rebuild AI Navigation'
    bl_description = 'Build navigation for all BSPs, the active BSPs or a selected zone set'
    bl_options = {'UNDO'}

    scope: bpy.props.EnumProperty(name='Scope', items=(
        ('ALL', 'All BSPs', 'Generate pathfinding for all eligible structure BSPs in the scenario'),
        ('CURRENT', 'Current BSPs', 'Generate pathfinding for the active Reach Sapien zone set'),
        ('ZONE', 'Zone Set', 'Use the selected zone set from the current Blender scenario draft'),
    ), options={'SKIP_SAVE'})
    zone_choice: bpy.props.StringProperty(name='Zone Set', options={'SKIP_SAVE'})
    zone_choices: bpy.props.CollectionProperty(type=NWO_NavigationRebuildZone, options={'SKIP_SAVE'})

    modal = modal_job
    cancel = cancel_job

    @classmethod
    def poll(cls, context):
        from . import objectives
        draft = navigation_edit.draft_for(context.scene)
        return bool(_job is None and context.mode == 'OBJECT' and workspaces.mode(context.workspace) == 'AI'
                    and draft and draft.source and staged(context.scene, draft.source) is None
                    and objectives.browser(context) is not None and not objectives._catalog.has_separate_ai_tags)

    def invoke(self, context, event):
        from . import zone_sets

        self.zone_choices.clear()
        self.zone_error = ''
        try:
            draft = navigation_edit.draft_for(context.scene)
            path, root = trigger_volumes.source_path(draft.source)
            reads = save_history.floor_reads(context.scene, path)
            catalog = zone_sets.authored_catalog(context.scene, path, root, reads)
            self.picker = context.scene.session_uid, path, catalog
            for entry in catalog.sets:
                if entry.name and entry.bsps:
                    self.zone_choices.add().name = entry.name
            zones = zone_sets.draft_for(context.scene)
            active = zone_sets.selected(zones) if zones and zones.source == str(path) else None
            if self.zone_choice not in self.zone_choices:
                if active and active.name in self.zone_choices:
                    self.zone_choice = active.name
                else:
                    self.zone_choice = self.zone_choices[0].name if self.zone_choices else ''
        except (OSError, RuntimeError, ValueError) as exc:
            self.zone_error = str(exc)
        return context.window_manager.invoke_props_dialog(self, width=400)

    def draw(self, context):
        self.layout.prop(self, 'scope', expand=True)
        if self.scope == 'ZONE':
            if self.zone_choices:
                self.layout.prop_search(self, 'zone_choice', self, 'zone_choices')
            else:
                for line in wrap(self.zone_error or 'No named zone sets with structure BSPs.', width=54):
                    self.layout.label(text=line)

    def execute(self, context):
        global _executor
        from ...game import sapien_editor
        from ...game.reach_remote_patch import UnsupportedReachBuild, resolve_tool
        from . import zone_sets

        draft = navigation_edit.draft_for(context.scene)
        try:
            path, root = trigger_volumes.source_path(draft.source)
            if (navigation_edit.collect_changes(context, draft) or context.scene.nwo_objective_draft.pending
                    or jump_hints.edit_for(context, path, root)
                    or jump_hints.well_hints.edit_for(jump_hints.draft_for(context.scene), path, root)):
                raise ValueError('Save Scenario Tag before rebuilding AI navigation.')
            reads = save_history.floor_reads(context.scene, path)
            revision = draft.revision
            project = utils.get_project()
            if project is None or Path(project.project_path, 'tags').resolve() != root:
                raise ValueError('A navigation build needs the active project’s tags directory.')
            project_path = Path(project.project_path).resolve()
            view = selected = zone_edit = catalog = None
            if self.scope == 'CURRENT':
                view = matching_view(context, path, root)
                if view is None or not sapien_editor.supported(view.session):
                    raise ValueError('Open the scenario in Reach Sapien Live View to rebuild its current BSPs.')
            elif self.scope == 'ZONE':
                with save_history.build_snapshot(context.scene, path) as reads:
                    catalog = zone_sets.authored_catalog(context.scene, path, root, reads)
                    zone_edit = zone_sets.edit_for(context, path, root)
                picker = context.scene.session_uid, path, catalog
                if getattr(self, 'picker', picker) != picker:
                    raise ValueError('The scenario or zone sets changed. Open the rebuild again.')
                matches = [(i, entry.bsps) for i, entry in enumerate(catalog.sets)
                           if entry.name.casefold() == self.zone_choice.casefold()]
                if not self.zone_choice or len(matches) != 1 or not matches[0][1]:
                    raise ValueError('Choose a unique zone set with structure BSPs.')
                selected = matches[0]
            try:
                sapien = resolve_tool(project_path, 'sapien', 'reach')
            except UnsupportedReachBuild:
                if view is not None or selected is not None:
                    raise
            else:
                return self.build_sapien(context, path, root, project_path, sapien, revision, reads, view,
                                         selected=selected, zone_edit=zone_edit, catalog=catalog)
            tool = utils.get_tool_type()
            if not Path(project.project_path, f'{tool}.exe').is_file():
                tool = 'tool' if tool == 'tool_fast' else 'tool_fast'
            if not Path(project.project_path, f'{tool}.exe').is_file():
                raise ValueError('Reach Tool was not found in this project.')
            scratch = path.with_name(f'foundry_navigation_{uuid4().hex}.scenario')
            relative = scratch.relative_to(root).with_suffix('')
            runner = utils.prepare_tool(['generate-pathfinding', str(relative)], in_background=True,
                                        force_tool_fast=tool == 'tool_fast', force_tool=tool == 'tool')
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Foundry Reach Navigation')
        cancelled = Event()

        def generate():
            with transaction(reads):
                return pack_build(scenario_pathfinding.prepare(path, root, revision, scratch, lambda: run_tool(runner, cancelled)))

        future = scenario_build_logs.submit(_executor, 'Tool Pathfinding', path, root, cancelled, generate)
        job = Job(context.scene, path, revision, cancelled, future, reads)
        return start_job(self, context, job, 'Reach Tool is rebuilding navigation…')

    def build_sapien(self, context, path, root, project_path, executable, revision, reads, view, *,
                     selected=None, zone_edit=None, catalog=None):
        global _executor
        from ...game import sapien_pathfinding_build
        from .. import game_view

        active_scope = live = None
        message = 'Preparing the private Sapien build…'
        if view is not None:
            session = view.session
            active_scope = session._submit_operation(
                lambda client, deadline: sapien_pathfinding_build.scope(session, client, deadline), timeout=20)
            live = view, view.map, view.connections
            message = 'Checking the active BSPs…'
        cancelled = Event()
        progress = SimpleNamespace(text=message)

        def generate():
            scope = active_scope.result(23) if active_scope is not None else selected
            result = sapien_pathfinding_build.build(executable, project_path, root, path, revision, scope,
                                                    reads, cancelled, scenario_build_logs.progress_callback(progress),
                                                    zone_edit=zone_edit)
            return pack_build(result)

        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Foundry Reach Navigation')
        zone_name = catalog.sets[selected[0]].name if selected is not None else ''
        label = (f'Pathfinding for {zone_name}' if zone_name else
                 'All BSP Pathfinding' if view is None else 'Active BSP Pathfinding')
        future = scenario_build_logs.submit(_executor, label, path, root, cancelled, generate)
        job = Job(context.scene, path, revision, cancelled, future, reads, live, progress,
                  zone_catalog=catalog, zone_name=zone_name)
        capture_view = view or matching_view(context, path, root)
        if capture_view is not None:
            game_view.expect_frame_pause(capture_view.session, job.future, timeout=120.)
        return start_job(self, context, job, progress.text)


class NWO_OT_CancelAINavigationRebuild(bpy.types.Operator):
    bl_idname = 'nwo.cancel_ai_navigation_rebuild'
    bl_label = 'Cancel Rebuild'

    @classmethod
    def poll(cls, context):
        return _job is not None and not _job.cancelled.is_set()

    def execute(self, context):
        _job.cancelled.set()
        return {'FINISHED'}


class NWO_OT_ReattachAINavigation(bpy.types.Operator):
    bl_idname = 'nwo.reattach_ai_firing_points'
    bl_label = 'Reattach Firing Points'
    bl_description = 'Verify the selected area’s firing points in Live View and stage their bindings for Save Scenario Tag'
    bl_options = {'UNDO'}

    modal = modal_job
    cancel = cancel_job

    @classmethod
    def poll(cls, context):
        if not NWO_OT_RebuildAINavigation.poll(context):
            return False
        _, zone, area = navigation_edit.selection(context)
        return zone is not None and area is not None

    def execute(self, context):
        draft = navigation_edit.draft_for(context.scene)
        _, zone, area = navigation_edit.selection(context)
        key = zone.native_index, area.area
        try:
            path, root = trigger_volumes.source_path(draft.source)
            if navigation_edit.collect_changes(context, draft) or context.scene.nwo_objective_draft.pending:
                raise ValueError('Save Scenario Tag before attaching its firing points.')
            view = floor_view(context, draft)
            session = view.session
            cancelled = Event()
            expected = draft.revision
            reads = save_history.floor_reads(context.scene, path)

            def reattach(cast, _bind_moving, bind_airborne):
                with transaction(reads):
                    return pack_build(scenario_floor_points.reattach(path, root, expected, key, cast, bind_airborne=bind_airborne))

            future = submit_floor(session, path.relative_to(root).as_posix(),
                                  reattach, cancelled, moving=True)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        job = Job(context.scene, path, expected, cancelled, future, reads, (view, view.map, view.connections))
        return start_job(self, context, job, 'Checking firing points in the loaded BSPs…')


class NWO_OT_DiscardAINavigationBuild(bpy.types.Operator):
    bl_idname = 'nwo.discard_ai_navigation_build'
    bl_label = 'Discard Navigation Build'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        draft = navigation_edit.draft_for(context.scene)
        return bool(draft and staged(context.scene, draft.source) is not None)

    def execute(self, context):
        global _status
        path = navigation_edit.draft_for(context.scene).source
        del context.scene[DRAFT][slot(path)]
        _status = ('', '', False)
        redraw()
        return {'FINISHED'}


class NWO_OT_GenerateAINavigationPoints(bpy.types.Operator):
    bl_idname = 'nwo.generate_ai_firing_points'
    bl_label = 'Generate Firing Points'
    bl_description = 'Generate firing points within the active area using its current ground or airborne settings'
    bl_options = {'UNDO'}
    spacing: bpy.props.FloatProperty(name='Spacing', default=1.5, min=.1, max=100, precision=2,
                                    description='Grid spacing in Halo world units')
    replace: bpy.props.BoolProperty(name='Replace Automatic Points', default=False,
                                   description='Replace this area’s automatic points and keep its manual points')

    @classmethod
    def poll(cls, context):
        from . import navigation_frames
        draft = navigation_edit.active_editor(context)
        if not draft or _job is not None:
            return False
        area = navigation_edit.display_data(draft.baseline)
        return bool((area['outline'] or area.get('outline_vertices')) and
                    (navigation_edit.can_place_on_world(draft) or navigation_frames.controller(context, draft)))

    def settings(self, context):
        draft = navigation_edit.active_editor(context)
        path, root = trigger_volumes.source_path(draft.source)
        return draft, path, root, navigation_edit.current_generation(draft)

    def invoke(self, context, event):
        try:
            *_, settings = self.settings(context)
            self.spacing = max(.1, settings['spacing'])
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        from . import navigation_frames
        from ...game.sapien_navigation import GroundBindings, FiringPlacement, airborne_grid, loaded_floor_bsps
        try:
            draft, path, root, settings = self.settings(context)
            spacing = self.spacing if self.properties.is_property_set('spacing') else max(.1, settings['spacing'])
            angle = settings['grid orientation']
            heading = settings['firing point orientation']
            heading = atan2(sin(heading), cos(heading))
            stagger = not settings["don't stagger"]
            clearance = max(0., settings['too close distance'])
            radial = settings['generate radial']
            self.airborne = settings['airborne']
            layered = settings['continue casting']
            layer_clearance = clearance if layered else 0.
            view = floor_view(context, draft)
            session = view.session
            classify = not self.airborne and getattr(session.process, 'sapien_sync_version', 0) >= 59
            cover = None
            if classify and not settings['exclude cover']:
                cover = scenario_floor_points.CoverSettings(settings['min cover length'],
                                                            settings['cover offset distance'], clearance)
            self.connection = view, view.map, view.connections
            self.path, self.root = path, root
            self.before = navigation_edit.collect_changes(context, draft)
            self.revision = draft.revision
            self.baseline = draft.baseline
            baseline = navigation_edit.firing_point_baseline(draft)
            change = self.before.get(draft.active, {})
            area = scenario_navigation.point_snapshot_after(baseline, change,
                                                           {index: index for index in change.get('added', {})})
            outline = area['outline']
            reference = area.get('outline_reference', -1)
            mixed = area.get('mixed_outline', False)
            if not mixed and (not outline or area.get('manual_reference', -1) not in (-1, reference)):
                raise ValueError('Generation needs an outline matching the area’s reference frame.')
            self.frame_indices = {}

            def frame_at(index):
                if index < 0:
                    return None
                record = area['frames'].get(str(index))
                if not record:
                    raise ValueError('An outline reference frame is unresolved. Reopen the area.')
                frame = scenario_navigation.binding_frame({'record': record})
                self.frame_indices.setdefault(frame, index)
                return frame

            def framed(point):
                return tuple(point['position']), frame_at(point.get('reference', -1))

            self.replaced = {index for index, point in area['points'].items() if self.replace and point['generated']}
            retained = [] if settings['ignore existing'] else [point for index, point in area['points'].items()
                                                                if index not in self.replaced]
            sink, extrusion = draft.sink, draft.extrusion

            def lattice(outline, retained):
                samples = scenario_floor_points.sample_grid(outline, spacing, angle, stagger=stagger,
                                                            existing=() if layered else retained, clearance=clearance,
                                                            radial=radial)
                if not samples and not cover:
                    raise ValueError('No grid samples fit between the existing firing points. Reduce the spacing or replace automatic points.')
                bottom = min(p[2] for p in outline) - max(0, sink) - .01
                top = max(p[2] for p in outline) + max(0, extrusion) + .01
                return samples, bottom, top

            cancelled = self.cancelled = Event()
            bsp = area['bsp']
            expected = self.revision
            if self.airborne:
                controller = navigation_frames.controller(context, draft)
                if controller is None:
                    raise ValueError('Open this scenario in Reach Sapien Live View to verify airborne points.')
                writer = controller.state['navigation']
                vertices = (tuple(map(framed, area['outline_vertices'])) if mixed
                            else tuple((tuple(p), frame_at(reference)) for p in outline))
                retained = tuple(map(framed, retained))
                layer_spacing = settings['airborne spacing']
                stagger_layers = settings['airborne stagger']

                def project_air(_client, deadline):
                    def air_lattice(points):
                        return scenario_floor_points.sample_air_grid(points, spacing, layer_spacing, angle, sink, extrusion,
                                                                    stagger=stagger, stagger_layers=stagger_layers, radial=radial)

                    writer.check()
                    result = airborne_grid(writer, deadline, vertices, retained, bsp, heading, air_lattice, clearance, cancelled)
                    writer.check()
                    return result

                self.future = session._submit_operation(project_air, timeout=120)
            elif not mixed and reference == -1 and not classify:
                retained = tuple(p['position'] for p in retained if p.get('reference', -1) == -1)
                grid = lattice(outline, retained)

                def project_world(cast, trace=None):
                    hits = scenario_floor_points.generate(path, root, expected, bsp, *grid, cast, trace=trace,
                                                         retained=retained, clearance=layer_clearance)
                    return tuple(FiringPlacement(hit.position, hit.normal, heading) for hit in hits)

                self.future = submit_floor(session, path.relative_to(root).as_posix(),
                                           project_world, cancelled, layered=layered)
            else:
                world = not mixed and reference == -1
                controller = navigation_frames.controller(context, draft)
                if controller is None and not world:
                    raise ValueError('Open the area’s reference frames in Sapien Live View to generate its firing points.')
                writer = controller.state['navigation'] if controller else None
                if world:
                    vertices = tuple((point, None) for point in outline)
                    retained = tuple(framed(p) for p in retained if p.get('reference', -1) == -1)
                elif mixed:
                    vertices = tuple(map(framed, area['outline_vertices']))
                    references = {-1, *self.frame_indices.values()}
                    retained = tuple(framed(p) for p in retained if p.get('reference', -1) in references)
                else:
                    frame = frame_at(reference)
                    retained = tuple(p['position'] for p in retained if p.get('reference', -1) == reference)
                    grid = lattice(outline, retained)

                def project_grid(owner, document, deadline):
                    owner.check()
                    bindings = GroundBindings(owner, deadline)
                    active_bsps = loaded_floor_bsps(session, owner.expected, deadline) if layered or classify else None
                    if mixed or world:
                        hits = bindings.mixed_grid(document, vertices, retained, bsp, heading, lattice, cancelled,
                                                  layered=layered, clearance=layer_clearance, cover=cover,
                                                  classify=classify, active_bsps=active_bsps)
                    else:
                        hits = bindings.grid(document, frame, *grid, heading, cancelled, layered=layered,
                                            retained=retained, clearance=layer_clearance, cover=cover,
                                            outline=outline, classify=classify, active_bsps=active_bsps)
                    owner.check()
                    if active_bsps is not None and loaded_floor_bsps(session, owner.expected, deadline) != active_bsps:
                        raise ValueError('The loaded BSP set changed during generation. Generate the grid again.')
                    return hits

                def project(_client, deadline):
                    if writer is not None:
                        return project_grid(writer, writer.validation_document, deadline)
                    # World-space collision queries also work when placement
                    # authoring is paused or still binding its scenario rows.
                    from ...game.sapien_authoring import Memory
                    from ...tags.backend import read_only_tags
                    from ...tags.scenario import ScenarioDocument
                    owner = Memory(session)
                    loaded = owner.expected[1][0].replace('\\', '/').casefold()
                    if loaded != path.relative_to(root).with_suffix('').as_posix().casefold():
                        raise ValueError('The loaded Sapien map differs from the navigation draft')
                    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
                        scenario_navigation.check_revision(document, expected, scenario_navigation.revision(document))
                        return project_grid(owner, document, deadline)

                self.future = session._submit_operation(project, timeout=120)
        except (OSError, RuntimeError, ReferenceError, ValueError) as exc:
            self.report({'ERROR'}, str(exc) or 'Restore the active area’s outline.')
            return {'CANCELLED'}
        self.workspace, self.scene, self.active = context.workspace, context.scene, draft.active
        self.collection = draft.collection
        self.workspace.status_text_set('Sampling open air · Esc to cancel' if self.airborne else
                                       'Sampling walkable area surfaces · Esc to cancel')
        self.timer = context.window_manager.event_timer_add(.1, window=context.window)
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        self.cancelled.set()
        self.future.cancel()
        context.window_manager.event_timer_remove(self.timer)
        self.workspace.status_text_set(None)

    def modal(self, context, event):
        if event.type == 'ESC':
            self.cancel(context)
            return {'CANCELLED'}
        if event.type != 'TIMER' or not self.future.done():
            return {'RUNNING_MODAL'}
        try:
            draft = navigation_edit.active_editor(context)
            view = matching_view(context, self.path, self.root)
            if (context.scene != self.scene or context.workspace != self.workspace or not draft
                    or draft.active != self.active or draft.collection != self.collection or draft.revision != self.revision
                    or not view or (view, view.map, view.connections) != self.connection
                    or draft.baseline != self.baseline
                    or navigation_edit.collect_changes(context, draft) != self.before):
                raise ValueError('The AI area changed during generation.')
            hits = self.future.result()
            if not hits:
                raise ValueError('No airborne samples fit in the loaded BSPs.' if self.airborne else
                                 'No walkable structure surfaces matched this area’s grid.')
            obsolete = [ob for ob in draft.collection.objects if ob.get(navigation_edit.ROW) in self.replaced]
            staged = navigation_edit.display_data(draft.changes) if any(hit.frame for hit in hits) else None
            markers = []
            for hit in hits:
                anchor = (self.frame_indices[hit.frame], hit.frame, hit.transform) if hit.frame is not None else None
                markers.append(navigation_edit.place_point(context, draft, hit.position, hit.normal,
                               hit.heading, generated=True, select=False, anchor=anchor, staged=staged,
                               verified_surface=True, ground=hit.ground, flags=hit.flags))
            if staged is not None:
                draft.changes = navigation_edit.encode(staged)
            if obsolete:
                navigation_edit.remove_points(draft, obsolete)
            navigation_edit.select_object(context, markers[0])
            from ..game_view_sapien_navigation import changed
            changed(context=context)
        except (OSError, ValueError, RuntimeError, ReferenceError) as exc:
            self.cancel(context)
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        self.cancel(context)
        kind = 'airborne' if self.airborne else 'ground'
        cover_count = sum(hit.cover_edge for hit in hits)
        message = f'Staged {len(markers)} {kind} firing points'
        if cover_count:
            message += f' including {cover_count} from cover edges'
        self.report({'INFO'}, message + '.')
        return {'FINISHED'}


def matching_view(context, path, root):
    from .. import game_view, haloscript
    view = game_view._live
    if (view is None or view.window != context.window or view.scene != context.scene
            or view.session.protocol.game != 'reach' or not view.map or view.suspended):
        return None
    relative = path.relative_to(root).with_suffix('').as_posix().casefold()
    if view.map[0].replace('\\', '/').removesuffix('.scenario').casefold() != relative:
        return None
    try:
        session = view.session
        if Path(session.project_path, 'tags').resolve() == root and haloscript._selected(context) is session:
            info = session.info()
            if info.state == 'connected' and info.connections == view.connections:
                return view
    except (OSError, ValueError):
        pass
    return None


def live_scenario(context, draft):
    path, root = Path(draft.source), Path(draft.tags_root)
    if matching_view(context, path, root) is not None:
        return path.relative_to(root).as_posix()
    return None


def draw(layout, context):
    draft = navigation_edit.draft_for(context.scene)
    box = layout.box()
    if pending := staged(context.scene, draft.source):
        data = json.loads(pending['metadata'])
        mask = data[7] if len(data) > 7 else 0
        if mask:
            box.label(text=f'{data[3]:,} sectors staged for {mask.bit_count()} BSP(s)', icon='DOT')
            skipped = (data[9] & ~mask).bit_count() if len(data) > 9 else 0
            if skipped:
                box.label(text=f'Sapien skipped {skipped} BSP(s)')
        else:
            box.label(text='Navigation staged for Save Scenario Tag', icon='DOT')
        if len(data) > 11 and data[11]:
            box.label(text=f'{data[11]:,} giant rail links generated')
        box.operator('nwo.discard_ai_navigation_build', icon='LOOP_BACK')
        return
    if (navigation_edit.rebuild_needed(draft) or jump_hints.needs_rebuild(context.scene, draft.source)
            or jump_hints.needs_rebuild(context.scene, draft.source, wells=True)):
        box.label(text='Saved edits need navigation updates', icon='INFO')
    row = box.row(align=True)
    row.operator_context = 'INVOKE_DEFAULT'
    row.operator('nwo.rebuild_ai_navigation', icon='FILE_REFRESH')
    if _job and str(_job.path) == draft.source:
        row.operator('nwo.cancel_ai_navigation_rebuild', text='', icon='X')
    box.operator('nwo.reattach_ai_firing_points', icon='LINKED')
    source, message, complete = _status
    if source == draft.source and message and not complete:
        width = max(25, int(context.region.width / (7 * max(1, context.preferences.system.ui_scale))) - 7)
        for line in wrap(message, width):
            box.label(text=line)


classes = (NWO_NavigationRebuildZone, NWO_OT_RebuildAINavigation, NWO_OT_CancelAINavigationRebuild, NWO_OT_ReattachAINavigation,
           NWO_OT_DiscardAINavigationBuild,
           NWO_OT_GenerateAINavigationPoints)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.app.handlers.load_pre.append(clear)
    bpy.app.handlers.exit_pre.append(clear)


def unregister():
    clear()
    bpy.app.handlers.exit_pre.remove(clear)
    bpy.app.handlers.load_pre.remove(clear)
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
