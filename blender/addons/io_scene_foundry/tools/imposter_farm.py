

import bpy
import os
from ..game import farm_validation, instance_imposter
from .. import foundry_output, utils
from contextlib import ExitStack
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
import multiprocessing

from .tag_farm import FarmOperator, FarmRun, bsp_choices, farm_warning, scenario_path, validated_bsps

class ImposterFarm:
    def __init__(self, scenario_path) -> None:
        self.scenario_path = scenario_path
        self.scenario_path_no_ext = str(Path(scenario_path).with_suffix(""))
        self.project_dir = Path(utils.get_project_path()).resolve()
        self.imposter_cache_dir = Path(self.project_dir, "imposter_cache")
        self.generated_sources = None
        self.valid_bsps = None
        self.warnings = []
        self.completed_bsps = []
        
    def start_capture(self, clear_imposter_cache=False, bsps=None):
        if bsps is None:
            bsps = bsp_choices(self.scenario_path)
        if not bsps:
            raise ValueError("Select at least one BSP")
        run = FarmRun(self.scenario_path, 'imposter', self.imposter_cache_dir,
                      bsps=tuple(bsps), clear=clear_imposter_cache, warnings=self.warnings)
        self.valid_bsps = run.bsps
        return run

    def launch_game(self, clear_imposter_cache=False, bsps=None):
        self.generated_sources = self.start_capture(clear_imposter_cache, bsps).wait()

    def warning(self, name, stage, error):
        farm_warning(self.warnings, name, stage, error)

    def _close_staging(self, context, name):
        try:
            context.__exit__(None, None, None)
        except Exception as exc:
            self.warning(name, 'temporary file cleanup failed', exc)

    def process_imposter(self):
        if not self.imposter_cache_dir.exists():
            return f"No imposter_cache files found at {str(Path(self.project_dir, 'imposter_cache'))}"
        
        if self.valid_bsps is None:
            self.valid_bsps = validated_bsps(self.scenario_path, self.warnings)
        names = dict(self.valid_bsps)
        self.completed_bsps.clear()
        raw_sources = self.generated_sources
        if self.generated_sources is None:
            raw_sources = (p for folder in self.imposter_cache_dir.glob('bsp*') if folder.is_dir()
                           for p in folder.rglob('*.oss'))
        grouped = {}
        for path in raw_sources:
            try:
                index = farm_validation.source_bsp(path, self.imposter_cache_dir)
                if index in names:
                    grouped.setdefault(index, []).append(path)
            except ValueError as exc:
                self.warning(Path(path).name, 'source skipped', exc)
        sources_by_bsp = {}
        for index, name in names.items():
            if index not in grouped:
                if self.generated_sources is None:
                    self.warning(name, 'processing skipped', 'No instance source files found in the cache')
                continue
            try:
                sources = instance_imposter.snapshots(self.imposter_cache_dir, grouped[index])
                if sources:
                    sources_by_bsp[index] = sources
            except Exception as exc:
                self.warning(name, 'processing failed', exc)
        total = sum(map(len, sources_by_bsp.values()))
        if not total:
            return "No valid imposter source files to process. " + '; '.join(self.warnings)
        foundry_output.operation_stage("Processing imposters", 0.05, 0.75)
        cpu_count = multiprocessing.cpu_count()
        h2amp= utils.get_game() == 'halo2a'
        native_parallel = h2amp and total > cpu_count
        workers = 1 if native_parallel else min(cpu_count, total)
        completed, failed = 0, set()
        bsp_dirs = []
        with ExitStack() as staging:
            batches_by_bsp = {}
            for index, sources in sources_by_bsp.items():
                try:
                    context = instance_imposter.stage_batches(
                        self.imposter_cache_dir, sources, workers, native_parallel=native_parallel)
                    batches_by_bsp[index] = context.__enter__()
                    staging.callback(self._close_staging, context, names[index])
                except Exception as exc:
                    self.warning(names[index], 'processing failed', exc)
                    failed.add(index)
            # Capture project/settings on Blender's main thread. Each worker
            # reuses Tool's native converter for a batch, instead of launching
            # another Tool process for every individual instance.
            process_jobs = []
            for index, batches in batches_by_bsp.items():
                try:
                    for batch in batches:
                        path = batch.directory.relative_to(self.imposter_cache_dir)
                        command = 'process-imposters'
                        if h2amp and not native_parallel:
                            # Small H2AMP jobs do not justify its native helper pool.
                            command = 'process-imposter'
                            path /= batch.sources[0].path.stem
                        process_jobs.append((index, batch, utils.prepare_tool([command, str(path)], null_output=True)))
                except Exception as exc:
                    self.warning(names[index], 'processing failed', exc)
                    failed.add(index)
            process_jobs = [job for job in process_jobs if job[0] not in failed]
            print(f"Processing {total} snapshots in {len(process_jobs)} batches")
            utils.update_job_count("--- Processing Imposters", "", 0, total)
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = {executor.submit(job): (index, batch) for index, batch, job in process_jobs}
                for future in as_completed(futures):
                    index, batch = futures[future]
                    if index in failed:
                        continue
                    try:
                        future.result()
                        instance_imposter.validate_batch(batch)
                        completed += len(batch.sources)
                        utils.update_job_count("--- Processing Imposters", "", completed, total)
                    except Exception as exc:
                        self.warning(names[index], 'processing failed', exc)
                        failed.add(index)
                        for other, (other_index, _) in futures.items():
                            if other_index == index:
                                other.cancel()
            # Never publish a partially converted BSP. Other BSPs remain
            # independent, including metadata collection and final tag builds.
            for index, batches in batches_by_bsp.items():
                if index in failed:
                    continue
                try:
                    directories = instance_imposter.publish_batches(self.imposter_cache_dir, batches)
                    bsp_dirs.extend((index, path) for path in directories)
                except Exception as exc:
                    self.warning(names[index], 'metadata collection failed', exc)

        total = len(bsp_dirs)
        completed = 0
        if not total:
            return 'No BSP imposters were generated. ' + '; '.join(self.warnings)
        build_jobs = []
        for index, path in bsp_dirs:
            try:
                build_jobs.append((index, utils.prepare_tool(["build-instance-imposter", path.name], null_output=True)))
            except Exception as exc:
                self.warning(names[index], 'tag build failed', exc)

        foundry_output.operation_stage("Building instance imposter definition tags", 0.75, 0.98)
        utils.update_job_count("--- Building Instance Imposter Definition Tags", "", 0, total)
        with ThreadPoolExecutor(max_workers=min(cpu_count, total)) as executor:
            futures = {executor.submit(job): index for index, job in build_jobs}
            
            for future in as_completed(futures):
                index = futures[future]
                try:
                    future.result()
                    self.completed_bsps.append(index)
                except Exception as exc:
                    self.warning(names[index], 'tag build failed', exc)
                completed += 1
                utils.update_job_count("--- Building Instance Imposter Definition Tags", "", completed, total)
            
        return "" if self.completed_bsps else 'No BSP imposters were generated. ' + '; '.join(self.warnings)

class NWO_ImposterBSP(bpy.types.PropertyGroup):
    bsp_index: bpy.props.IntProperty()
    selected: bpy.props.BoolProperty(name="Generate", default=True)


class NWO_OT_InstanceImposterGenerate(FarmOperator, bpy.types.Operator):
    bl_idname = "nwo.instance_imposter_generate"
    bl_label = "Instance Imposter Farm"
    bl_description = "Generates imposter models for all instance geometry in a level"
    bl_options = {"INTERNAL"}

    bsps: bpy.props.CollectionProperty(type=NWO_ImposterBSP, options={"SKIP_SAVE"})
        
    filepath: bpy.props.StringProperty(
        name='Scenario Filepath',
        subtype='FILE_PATH',
        description="Path to the scenario tag to generate a imposters for",
        options={"HIDDEN"},
    )
    
    filter_glob: bpy.props.StringProperty(
        default="*.scenario",
        options={"HIDDEN", "SKIP_SAVE"},
    )
    
    launch_game: bpy.props.BoolProperty(
        name="Generate Imposter Source Files",
        description="Launch TagTest, capture the checked BSPs automatically, then build their imposters",
        default=True,
    )
    
    clear_imposter_cache: bpy.props.BoolProperty(
        name="Clear Imposter Cache",
        description="Deletes the existing imposter_cache before loading the game",
        default=True,
    )

    @classmethod
    def poll(cls, context):
        return utils.current_project_valid() and utils.supports_game_feature('imposter_farm')

    def execute(self, context):
        if not utils.require_game_feature(self, 'imposter_farm'):
            return {'CANCELLED'}
        if not utils.require_project(self):
            return {'CANCELLED'}
        try:
            path = scenario_path(self.filepath)
            self._load_bsps()
            if self.launch_game and self._bsp_error:
                raise ValueError(self._bsp_error)
            selected = [(item.bsp_index, item.name) for item in self.bsps if item.selected]
            if self.launch_game and not selected:
                raise ValueError("Select at least one BSP")
            if self.launch_game and not set(selected).issubset(bsp_choices(path)):
                raise ValueError("The scenario BSPs changed. Choose the scenario again before generating")
            farm = ImposterFarm(path)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        utils.clear_output()
        scene_nwo_export = utils.get_export_props()
        if scene_nwo_export.show_output:
            utils.show_output()  # open Foundry Output so users can see progress
            print(f"►►► IMPOSTER FARM ◄◄◄")
        output = foundry_output.OutputOperation("Imposter Farm")
        return output.run(self._run_farm, context, farm, selected, output)

    def _run_farm(self, context, farm, selected, output):
        self._farm = farm
        if self.launch_game:
            try:
                foundry_output.operation_stage("Capturing imposters", 0.05, 0.65)
                run = farm.start_capture(self.clear_imposter_cache, selected)
                return self.start_capture(context, farm, run, output)
            except (OSError, ValueError, RuntimeError) as exc:
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
        try:
            return self.finish_farm()
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def finish_farm(self):
        start = 0.65 if self.launch_game else 0.0
        with foundry_output.operation_range(start, 1.0):
            message = self._farm.process_imposter()
        if message:
            self.report({'WARNING'}, message)
            utils.print_warning("\n Imposter farm cancelled")
            return {"CANCELLED"}
        count = len(self._farm.completed_bsps)
        self.report_completion(f'Imposters generated for {count} BSP' + ('s' if count != 1 else ''))
        return {"FINISHED"}
    
    def invoke(self, context, event):
        if not utils.require_project(self):
            return {'CANCELLED'}
        tags_dir = utils.get_tags_path() + os.sep
        self.filepath = tags_dir
        if utils.valid_nwo_asset() and utils.get_scene_props().asset_type == "scenario":
            asset_path, asset_name = utils.get_asset_info()
            if asset_path and asset_name:
                self.filepath = str(Path(tags_dir, asset_path, asset_name).with_suffix(".scenario"))
            
        self._load_bsps()
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}
    
    def _load_bsps(self):
        key = (str(Path(utils.get_tags_path()).resolve()), self.filepath)
        if getattr(self, '_bsp_source', None) == key:
            return False
        self.bsps.clear()
        self._bsp_error = ''
        try:
            path = scenario_path(self.filepath)
            for index, name in bsp_choices(path):
                item = self.bsps.add()
                item.name, item.bsp_index, item.selected = name, index, True
        except (OSError, ValueError, RuntimeError) as exc:
            self._bsp_error = str(exc)
        self._bsp_source = key
        return True

    def check(self, context):
        return self._load_bsps()

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "launch_game")
        if self.launch_game:
            layout.prop(self, "clear_imposter_cache")
            box = layout.box()
            box.label(text="BSPs to Generate")
            if self.bsps:
                for item in self.bsps:
                    box.prop(item, 'selected', text=item.name)
                box.label(text="Requires lightmapped BSPs", icon='INFO')
            else:
                box.label(text="Choose a scenario to list its BSPs", icon='INFO')
