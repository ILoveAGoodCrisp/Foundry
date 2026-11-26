"""Review Reach scenario resource files before Save Scenario Tag publishes them."""
from concurrent.futures import CancelledError, ThreadPoolExecutor
import json
from pathlib import Path
from threading import Event
from uuid import uuid4

import bpy

from ... import utils
from ...game import reach_resource_layout
from ...game.reach_remote_patch import resolve_tool
from ...tags.scenario_object_resource_merge import PRESERVE_MAIN_PLACEMENTS
from . import save_history, trigger_volumes


STAGED = 'foundry_scenario_resource_layouts'
_packages = {}
_job = None


def staged_for(scene, path):
    return _packages.get(json.loads(scene.get(STAGED, '{}')).get(str(path)))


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


class NWO_OT_ScenarioResourceLayout(bpy.types.Operator):
    bl_idname = 'nwo.scenario_resource_layout'
    bl_label = 'Prepare Scenario Resources'
    bl_options = {'UNDO'}

    scenario: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    action: bpy.props.EnumProperty(items=(
        ('SPLIT', 'Prepare Split Resources', 'Generate Reach resource files for a standalone scenario'),
        ('RELOCATE', 'Prepare Resource Copy', 'Copy the existing split resources into a new local folder and update their references'),
        ('CONSOLIDATE', 'Prepare Consolidation', 'Keep all data in the main tag after verifying it can reproduce the split resources'),
        ('MERGE', 'Prepare Resource Merge', 'Use a linked category resource as the source for the main scenario'),
        ('DISCARD', 'Discard Preview', 'Discard the prepared resource file changes'),
    ), options={'HIDDEN', 'SKIP_SAVE'})
    merge_category: bpy.props.EnumProperty(name='Category', items=(
        ('COMMENTS', 'Comments', 'Scenario comments'),
        ('DECALS', 'Decals', 'Decal palette and placements'),
        ('DECORATORS', 'Decorators', 'Merge decorator sets, source points, brush palettes and saved BSP bindings'),
        ('CUTSCENES', 'Cutscenes', 'Merge cinematic tags, cutscene flags, camera points and recorded animations'),
        ('PERFORMANCES', 'Performances', 'Merge Thespian performances and their character assignments'),
        ('TRIGGERS', 'Trigger Volumes', 'Merge box and sector triggers, volume attachments and named locations'),
        ('SKIES', 'Skies', 'Merge sky references, names and cloud settings'),
        ('CUBEMAPS', 'Cubemaps', 'Merge cubemap points and their BSP assignments'),
        ('STRUCTURE_LIGHTING', 'Structure Lighting Link', 'Remove the empty Reach structure-lighting resource link'),
        ('DUMPLINGS', 'Atmosphere and Weather Dumplings', 'Atmosphere and weather dumpling blocks'),
        ('CLUSTERS', 'Clusters and Environment Presets', 'Cluster assignments for this scenario’s BSPs, with their linked environment palettes'),
        ('SCENERY', 'Scenery and Crates', 'Merge scenery and crate placements and their palettes'),
        ('BIPEDS', 'Bipeds', 'Merge biped placements and their palette'),
        ('VEHICLES', 'Vehicles', 'Merge vehicle placements and their palette'),
        ('EQUIPMENT', 'Equipment', 'Merge equipment placements and their palette'),
        ('WEAPONS', 'Weapons', 'Merge weapon placements and their palette'),
        ('DEVICES', 'Devices and Device Groups', 'Merge machines, controls, terminals and their device group assignments'),
        ('SOUND', 'Sound Scenery and Acoustics', 'Merge sound scenery placements, acoustic sectors and transitions'),
        ('EFFECTS', 'Effect Scenery and Particle Emitters', 'Merge effect scenery placements and scenario particle emitters'),
        ('CREATURES', 'Creatures', 'Merge creature placements and preserve the creature tags used by flocks and designer zones'),
        ('LIGHTS', 'Light Volumes', 'Merge light volumes and their palette, including linked devices when needed to preserve group assignments'),
    ), options={'SKIP_SAVE'})
    preserve_main_placements: bpy.props.BoolProperty(
        name='Keep Main-Only Placements',
        description='Keep objects found only in the main scenario. The linked resource still updates matching object IDs',
        options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.action == 'SPLIT':
            return 'Prepare native Reach category resources from the saved scenario in a private session'
        if properties.action == 'RELOCATE':
            return 'Copy this scenario’s current resources into a new local folder'
        if properties.action == 'CONSOLIDATE':
            return 'Prepare a standalone scenario after verifying it can reproduce the split resource data'
        if properties.action == 'MERGE':
            return 'Review merging a linked resource category into the main scenario'
        return 'Discard the prepared resource layout'

    @classmethod
    def poll(cls, context):
        return (context.window is not None and context.scene.library is None
                and context.scene.override_library is None and _job is None)

    def invoke(self, context, event):
        if self.action == 'MERGE':
            return context.window_manager.invoke_props_dialog(self, title='Prepare Resource Merge')
        return self.execute(context)

    def draw(self, context):
        self.layout.prop(self, 'merge_category')
        if self.merge_category in PRESERVE_MAIN_PLACEMENTS:
            self.layout.prop(self, 'preserve_main_placements')

    def execute(self, context):
        global _job
        try:
            self.path, root = trigger_volumes.source_path(self.scenario)
            if self.action == 'DISCARD':
                set_staged(context.scene, self.path)
                return {'FINISHED'}
            if not self.path.is_file():
                raise ValueError('Choose a saved Reach scenario first.')
            reads = save_history.floor_reads(context.scene, self.path)
            project = executable = None
            if self.action in {'SPLIT', 'CONSOLIDATE'}:
                project = Path(utils.get_project_path()).resolve()
                if (project / 'tags').resolve() != root:
                    raise ValueError('The scenario must use the active Reach project’s tags directory.')
                executable = resolve_tool(project, 'sapien', 'reach')
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

        self.scene = context.scene
        self.area = context.area
        self.cancelled = Event()
        self.status = 'Preparing the resource layout…'
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Foundry scenario resources')
        keep_main = (self.action == 'MERGE' and self.merge_category in PRESERVE_MAIN_PLACEMENTS
                     and self.preserve_main_placements)
        self.future = self.executor.submit(reach_resource_layout.prepare, self.path, root, self.action, reads,
                                           self.cancelled, project=project, executable=executable, progress=self.progress,
                                           merge_category=self.merge_category, preserve_main_placements=keep_main)
        self.timer = context.window_manager.event_timer_add(.2, window=context.window)
        _job = self
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def progress(self, status):
        self.status = status

    def finish(self, context):
        global _job
        if self.timer is not None:
            context.window_manager.event_timer_remove(self.timer)
            self.timer = None
        self.executor.shutdown(wait=False, cancel_futures=True)
        if _job is self:
            _job = None
        if context.area:
            context.area.tag_redraw()

    def modal(self, context, event):
        if context.scene != self.scene or (event.type == 'ESC' and event.value == 'PRESS'):
            self.cancelled.set()
            self.status = 'Cancelling resource preparation…'
            if event.type == 'ESC':
                return {'RUNNING_MODAL'}
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        if self.area:
            try:
                self.area.tag_redraw()
            except ReferenceError:
                self.area = None
        if not self.future.done():
            return {'PASS_THROUGH'}
        self.finish(context)
        if self.cancelled.is_set() or context.scene != self.scene:
            return {'CANCELLED'}
        try:
            package = self.future.result()
            set_staged(self.scene, self.path, package)
        except CancelledError:
            return {'CANCELLED'}
        except (OSError, ValueError, RuntimeError, ReferenceError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        count = len(package.touched)
        self.report({'INFO'}, f'Prepared resource changes to {count} file(s). Review the preview, then Save Scenario Tag.')
        return {'FINISHED'}

    def cancel(self, context):
        self.cancelled.set()
        self.finish(context)


class NWO_OT_ScenarioResourceFiles(bpy.types.Operator):
    bl_idname = 'nwo.scenario_resource_files'
    bl_label = 'Review Resource Files'

    scenario: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        path, _ = trigger_volumes.source_path(self.scenario)
        self.package = staged_for(context.scene, path)
        if self.package is None:
            return {'CANCELLED'}
        return context.window_manager.invoke_popup(self, width=640)

    def draw(self, context):
        self.layout.label(text=f'Update {self.package.source.name}', icon='SCENE_DATA')
        if self.package.action == 'CONSOLIDATE':
            self.layout.label(text='Move the scenario to a standalone layout')
        elif self.package.action == 'MERGE':
            if self.package.preserve_main_placements:
                self.layout.label(text='Keep main-only placements and their palette slots')
            for source in self.package.unlinked_sources:
                self.layout.label(text=f'Merge {source.name} and remove its link', icon='LINKED')
                if source.suffix.casefold() == '.scenario_structure_lighting_resource':
                    self.layout.label(text='Lighting data is stored in the scenario and BSP tags', icon='INFO')
            for file, _, _ in self.package.source_updates:
                self.layout.label(text=f'Update script references in {file.name}', icon='TEXT')
            for name, previous, incoming, changed in self.package.merged:
                detail = f'{incoming:,} matching rows'
                if changed:
                    detail = (f'{previous:,} → {incoming:,} rows' if self.package.preserve_main_placements
                              else f'Replace {previous:,} rows with {incoming:,}')
                self.layout.label(text=f'{name.replace("_", " ").capitalize()} · {detail}')
            if self.package.foreign_bsps:
                box = self.layout.box()
                box.label(text='BSP records kept in the source resource')
                for bsp in self.package.foreign_bsps:
                    box.label(text=bsp, icon='FILE')
        else:
            self.layout.label(text=f'Add {len(self.package.assets)} resource files')
        for source, count in self.package.archived_sound_clusters:
            self.layout.label(text=f'Legacy sound cluster records kept in {source.name} ({count:,})', icon='INFO')
        for source, count in self.package.archived_performance_points:
            self.layout.label(text=f'Legacy performance point sets kept in {source.name} ({count:,})', icon='INFO')
        for path, _ in self.package.assets:
            self.layout.label(text=path.relative_to(self.package.source.parent).as_posix(), icon='FILE')

    def execute(self, context):
        return {'FINISHED'}


def draw(layout, context, source):
    if not source:
        return
    try:
        path, _ = trigger_volumes.source_path(source)
    except (OSError, ValueError, RuntimeError):
        return
    box = layout.box()
    box.label(text='Scenario Resources', icon='FILE_FOLDER')
    if _job is not None:
        box.label(text=_job.status, icon='TIME')
    elif package := staged_for(context.scene, path):
        box.operator('nwo.scenario_resource_files', text='Review Resource Changes', icon='FILE_TEXT').scenario = source
        operator = box.operator('nwo.scenario_resource_layout', text='Discard Preview', icon='X')
        operator.scenario, operator.action = source, 'DISCARD'
        box.label(text='Publish with Save Scenario Tag', icon='INFO')
    else:
        for action, label in (('SPLIT', 'Prepare Split Resources'), ('RELOCATE', 'Prepare Resource Copy'),
                              ('CONSOLIDATE', 'Prepare Consolidation'), ('MERGE', 'Prepare Resource Merge')):
            operator = box.operator('nwo.scenario_resource_layout', text=label)
            operator.scenario, operator.action = source, action


classes = (NWO_OT_ScenarioResourceLayout, NWO_OT_ScenarioResourceFiles)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    if _job is not None:
        _job.cancel(bpy.context)
    _packages.clear()
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
