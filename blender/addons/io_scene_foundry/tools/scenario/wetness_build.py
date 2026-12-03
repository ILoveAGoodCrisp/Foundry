"""Run explicit, cancellable wetness builds and keep their results in Blender history."""
from base64 import b64decode, b64encode
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from functools import lru_cache
import json
from pathlib import Path
from threading import Event
from uuid import uuid4
import zlib

import bpy

from ... import scenario_build_logs, utils
from ...game.patches import ToolPatcher
from ...tags import scenario_wetness as model, scenario_wetness_build as builds
from ...tags.scenario_save_history import disk_revision, revision, transaction
from . import navigation_rebuild, save_history, trigger_volumes


DRAFT = 'foundry_wetness_builds'
_job = _executor = None


@lru_cache(maxsize=4)
def records(raw):
    return json.loads(raw)


@lru_cache(maxsize=2)
def decoded(raw, path):
    item = records(raw).get(str(path))
    if item is None:
        return None
    root = Path(item['root'])
    stamps = tuple((root / name, stamp) for name, stamp in item['checks'])
    expected = dict(stamps)
    assets = tuple(model.Update(root / name, zlib.decompress(b64decode(data)), expected[root / name])
                   for name, data in item['assets'])
    return builds.Build(path, root, item['lightmap'], tuple(builds.Source(**src) for src in item['sources']), stamps, assets)


def build_for(scene, path, root):
    item = decoded(scene.get(DRAFT, '{}'), Path(path))
    if item is not None and item.root != root:
        raise ValueError('Save this build in its original Reach project.')
    return item


def affected(scene, path):
    item = records(scene.get(DRAFT, '{}')).get(str(path))
    return frozenset(src['bsp'] for src in item['sources']) if item is not None else frozenset()


def restoring_lightmap(reads):
    changed = {path for path, data in reads.items()
               if path.suffix.casefold() in {builds.LIGHTMAP, builds.WETNESS} and disk_revision(path) != revision(data)}
    return any(path.suffix.casefold() == builds.LIGHTMAP and '_airprobe_lightmap' not in path.stem for path in changed) or (
        any(path.suffix.casefold() == builds.LIGHTMAP for path in changed)
        and any(path.suffix.casefold() == builds.WETNESS for path in changed))


def stage_in_scene(scene, result):
    previous = json.loads(scene.get(DRAFT, '{}'))
    relative = lambda path: path.relative_to(result.root).as_posix()
    previous[str(result.path)] = dict(
        root=str(result.root), lightmap=result.lightmap, sources=[asdict(src) for src in result.sources],
        checks=[(relative(path), stamp) for path, stamp in result.checks],
        assets=[(relative(item.path), b64encode(zlib.compress(item.data)).decode('ascii')) for item in result.updates],
    )
    scene[DRAFT] = json.dumps(previous, separators=(',', ':'))


def accept_saved(scene, result):
    prior = scene.get(DRAFT, '{}')
    if result is not None:
        rows = json.loads(prior)
        rows.pop(str(result.path), None)
        scene[DRAFT] = json.dumps(rows, separators=(',', ':'))
    def restore():
        if result is not None:
            scene[DRAFT] = prior
    return restore


def has_paint(scene, plan):
    from . import wetness
    selected = {src.bsp for src in plan.sources}
    return any(edit.bsp in selected for edit in wetness.edit_for(scene, plan.path, plan.root))


def prepare(path, root, selection, reads):
    with transaction(reads):
        return builds.schedule(path, root, selection)


class NWO_OT_GenerateWetnessData(bpy.types.Operator):
    bl_idname = 'nwo.generate_wetness_data'
    bl_label = 'Build Wetness'
    bl_description = 'Generate a wetness mask and stage it for Save Scenario Tag'
    bl_options = {'UNDO'}

    filepath: bpy.props.StringProperty(name='Scenario', subtype='FILE_PATH', options={'HIDDEN', 'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(default='*.scenario', options={'HIDDEN', 'SKIP_SAVE'})
    bsps: bpy.props.StringProperty(name='BSPs', default='all', description='BSP name, comma-separated names, or all lit BSPs')
    action: bpy.props.EnumProperty(items=(('BUILD', 'Build', ''), ('CANCEL', 'Cancel', ''), ('DISCARD', 'Discard', '')),
                                   options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return utils.current_project_valid() and utils.supports_game_feature('wetness')

    def execute(self, context):
        global _job, _executor
        from . import wetness, clusters
        try:
            if self.action == 'CANCEL':
                if _job is not None:
                    _job.cancelled.set()
                return {'CANCELLED'}  # No separate undo step for requesting cancellation.
            if not utils.require_game_feature(self, 'wetness'):
                return {'CANCELLED'}
            path, root = trigger_volumes.source_path(self.filepath)
            if self.action == 'DISCARD':
                if not affected(context.scene, path):
                    return {'CANCELLED'}
                plan = build_for(context.scene, path, root)
                selected = {src.bsp for src in plan.sources}
                drafts = wetness.drafts(context.scene)
                draft = drafts.get(str(path), {})
                masks = draft.get('masks', {})
                for bsp in selected:
                    masks.pop(bsp, None)
                if not masks:
                    drafts.pop(str(path), None)
                context.scene[wetness.DRAFT] = json.dumps(drafts, separators=(',', ':'))
                accept_saved(context.scene, plan)
                wetness.notify_live(context.scene, path)
                wetness.refresh()
                clusters.redraw()
                return {'FINISHED'}
            if _job is not None:
                raise ValueError('A wetness build is already running.')
            if affected(context.scene, path):
                raise ValueError('Save Scenario Tag or discard the staged build before generating another.')
            self.scene, self.path, self.root = context.scene, path, root
            self.reads = save_history.floor_reads(context.scene, path)
            self.cancelled, self.plan = Event(), None
            self.relative = Path('foundry_wetness_build_' + uuid4().hex)
            if _executor is None:
                _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Foundry wetness build')
            self.future = _executor.submit(prepare, path, root, self.bsps, self.reads)
            self.timer = context.window_manager.event_timer_add(.15, window=context.window)
            context.window_manager.modal_handler_add(self)
            _job = self
            clusters.redraw()
            return {'RUNNING_MODAL'}
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def modal(self, context, event):
        if event.type == 'ESC' and event.value == 'PRESS':
            self.cancelled.set()
            return {'RUNNING_MODAL'}
        if event.type != 'TIMER' or not self.future.done():
            return {'PASS_THROUGH'}
        from . import airprobe_build, clusters, wetness
        try:
            result = self.future.result()
            if self.cancelled.is_set() or self.scene != context.scene:
                raise RuntimeError('Wetness build cancelled.')
            if has_paint(self.scene, result):
                raise ValueError('Save or discard wetness edits on the selected BSPs before building their masks.')
            if self.plan is None:
                self.plan = result
                self.airprobe_bake = airprobe_build.build_for(self.scene, self.path)
                if Path(utils.get_tags_path()).resolve() != self.root:
                    raise ValueError('The active project changed. Select the project that owns this scenario and build again.')
                tool = ToolPatcher(Path(utils.get_project_path(), 'tool.exe'))
                patches = tool.reach_wetness_data(return_patches=True)
                scenario = str(self.relative / self.path.stem)
                runners = {src.scratch_name: utils.prepare_tool(['wet-mask-generate', scenario, src.scratch_name],
                                                                force_tool=True, in_background=True, tool_patches=patches)
                           for src in result.sources}
                cancel = self.cancelled
                self.future = scenario_build_logs.submit(
                    _executor, 'Wetness Masks', self.path, self.root, cancel,
                    builds.compile_masks, result, self.relative,
                    lambda name: navigation_rebuild.run_tool(runners[name], cancel), cancel, self.reads, self.airprobe_bake)
                return {'RUNNING_MODAL'}
            if self.airprobe_bake != airprobe_build.build_for(self.scene, self.path):
                raise ValueError('The airprobe bake changed during wetness generation. Run Build Wetness again.')
            if self.reads != save_history.floor_reads(self.scene, self.path):
                raise ValueError('The saved baseline changed during the wetness build. Build again from the current state.')
            with transaction(self.reads):
                builds.check_inputs(result)
            stage_in_scene(self.scene, result)
            wetness.notify_live(self.scene, self.path)
            wetness.refresh()
            self.report({'INFO'}, f'Wetness built for {len(result.sources)} BSP(s). Save Scenario Tag to apply it.')
            self.finish(context)
            return {'FINISHED'}
        except (OSError, ValueError, RuntimeError, ReferenceError, KeyError) as exc:
            self.report({'INFO'} if self.cancelled.is_set() else {'ERROR'}, str(exc))
            self.finish(context)
            return {'CANCELLED'}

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

    def invoke(self, context, event):
        if self.action != 'BUILD':
            return self.execute(context)
        if self.filepath:
            return context.window_manager.invoke_props_dialog(self)
        self.filepath = utils.get_tags_path()
        if utils.valid_nwo_asset() and utils.get_scene_props().asset_type == 'scenario':
            folder, name = utils.get_asset_info()
            if folder and name:
                self.filepath = str(Path(self.filepath, folder, name).with_suffix('.scenario'))
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def draw(self, context):
        self.layout.prop(self, 'bsps')
        self.layout.label(text='Stages new masks for Save Scenario Tag.')


def draw(layout, state, bsp):
    if _job is not None:
        row = layout.row(align=True)
        row.label(text='Building wetness…' if _job.plan else 'Preparing wetness build…')
        row.operator('nwo.generate_wetness_data', text='Cancel', icon='X').action = 'CANCEL'
    elif affected(state.scene, state.source):
        row = layout.row(align=True)
        row.label(text='Wetness build staged', icon='DOT')
        op = row.operator('nwo.generate_wetness_data', text='Discard Build and Its Edits', icon='LOOP_BACK')
        op.action, op.filepath = 'DISCARD', state.source
    elif bsp is not None:
        row = layout.row()
        row.operator_context = 'INVOKE_DEFAULT'
        op = row.operator('nwo.generate_wetness_data', icon='MOD_BUILD')
        op.filepath, op.bsps = state.source, bsp.path


def shutdown():
    global _executor, _job
    job, _job = _job, None
    if job is not None:
        job.cancelled.set()
    if _executor is not None:
        _executor.shutdown(wait=False, cancel_futures=True)
        _executor = None
    decoded.cache_clear()
    records.cache_clear()
