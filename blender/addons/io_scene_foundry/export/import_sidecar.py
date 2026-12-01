import os
from contextlib import nullcontext
from pathlib import Path

from ..tags.backend import TagDocument, read_only_tags
from ..tags.render_model import RenderModelMetadataTag

from ..tools.asset_types import AssetType
from .. import utils
from ..props.scene import NWO_ScenePropertiesGroup
from ..ui.bar import NWO_HaloExportPropertiesGroup

model_templates = [
    'model',
    'render_model',
    'collision_model',
    'physics_model',
    'model_animation_graph',
    'biped',
    'crate',
    'creature',
    'device_control',
    'device_machine',
    'device_terminal',
    'effect_scenery',
    'equipment',
    'giant',
    'scenery',
    'vehicle',
    'weapon'
]

animation_templates = [
    'model_animation_graph',
]

class SidecarImport:
    def __init__(self, asset_path: str, asset_name: str, asset_type: AssetType, sidecar_path: Path, scene_settings: NWO_ScenePropertiesGroup, export_settings: NWO_HaloExportPropertiesGroup, selected_bsps: list[str], corinth: bool, bsps: set, tags_dir, selected_actors: set, cinematic_scene, active_animation: str, structures: list[str], designs: list[str], no_virtual_scene: bool):
        self.asset_path = asset_path
        self.relative_asset_path = utils.relative_path(asset_path)
        self.asset_name = asset_name
        self.asset_type = asset_type
        self.sidecar_path = sidecar_path
        self.scene_settings = scene_settings
        self.game = utils.get_project(scene_settings.scene_project).game
        self.export_settings = export_settings
        self.selected_bsps = selected_bsps
        self.selected_actors = selected_actors
        self.bsps = bsps
        self.corinth = corinth
        self.lighting_infos = {}
        self.import_failed = False
        self.error = ""
        self.tags_dir = tags_dir
        self.cinematic_scene = cinematic_scene
        self.active_animation = active_animation
        self.structures = structures
        self.designs = designs
        self.no_virtual_scene = no_virtual_scene
    
    def setup_templates(self, template_components=()):
        match self.asset_type:
            case AssetType.MODEL:
                templates = model_templates.copy()
                if self.corinth:
                    templates.append('device_dispenser')
            case AssetType.MULTI_MODEL if self.game in {'reach', 'halo4', 'halo2a'}:
                templates = ['model', 'crate']
            case AssetType.ANIMATION:
                templates = animation_templates.copy()
            case AssetType.SKY if self.game in {'reach', 'halo4', 'halo2a'}:
                templates = ['model', 'scenery']
            case AssetType.DECORATOR_SET if self.game in {'reach', 'halo4', 'halo2a'}:
                templates = ['decorator_set']
            case _:
                return

        for template in templates:
            if (self.asset_type == AssetType.MODEL
                    and template in {'render_model', 'collision_model', 'physics_model', 'model_animation_graph'}
                    and template not in template_components
                    and not self.scene_settings.copy_referenced_tags):
                continue
            self._set_template(template)
        
    def _set_template(self, tag_type: str, frame_event_tag=False):
        animation = tag_type == 'model_animation_graph'
        sky_scenery = self.asset_type == AssetType.SKY and tag_type == 'scenery'
        decorator = self.asset_type == AssetType.DECORATOR_SET and tag_type == 'decorator_set'
        bulk_crate = self.asset_type == AssetType.MULTI_MODEL and tag_type == 'crate'
        if frame_event_tag or animation or tag_type.endswith('model') or sky_scenery or decorator or bulk_crate or getattr(self.scene_settings, 'output_' + tag_type):
            if animation and self.game not in {'halo1', 'halo2', 'halo3', 'halo3odst'}:
                self._set_template("frame_event_list", frame_event_tag=True)
                
            if frame_event_tag:
                template_path = utils.dot_partition(self.scene_settings.template_model_animation_graph) + ".frame_event_list"
            else:
                template_path = getattr(self.scene_settings, 'template_' + tag_type)
                
            if not template_path:
                return
            
            relative_template_path = utils.relative_path(template_path)
            expected_asset_path = Path(self.tags_dir, self.relative_asset_path, f'{self.asset_name}.{tag_type}')
            if expected_asset_path.exists():
                return
            
            asset_folder = expected_asset_path.parent
            if not asset_folder.exists():
                asset_folder.mkdir(parents=True, exist_ok=True)
            full_path = Path(self.tags_dir, relative_template_path)
            if full_path.exists():
                if self.game in {'halo4', 'halo2a'} and self.asset_type == AssetType.MULTI_MODEL:
                    if not self._seed_multi_model_template(tag_type, full_path, expected_asset_path):
                        return
                elif self.game in {'halo4', 'halo2a'} and self.asset_type == AssetType.SKY and tag_type in {'model', 'scenery'}:
                    lighting_field = 'Lighting Info' if tag_type == 'model' else 'Structure Lighting Tag'
                    with read_only_tags(), TagDocument(full_path, tags_root=self.tags_dir, game=self.game, must_exist=True) as source:
                        source.set_reference(source.tag.root(), lighting_field, None)
                        source.tag.write_atomic(expected_asset_path)
                else:
                    utils.copy_file(full_path, expected_asset_path)
                print(f'- Loaded {tag_type} tag template')
            elif not frame_event_tag: # Don't warn about the frame event list since the user doesn't explictly specify this
                utils.print_warning(f'Tried to set up template for {tag_type} tag but given template tag [{full_path}] does not exist')

    def _seed_multi_model_template(self, tag_type, source_path, destination):
        if tag_type == 'model':
            with read_only_tags(), TagDocument(source_path, tags_root=self.tags_dir, game=self.game,
                                               must_exist=True) as source:
                source.set_reference(source.tag.root(), 'Lighting Info', None)
                data = source.tag.write_to_bytes()
        else:
            data = source_path.read_bytes()

        try:
            stream = destination.open('xb')
        except FileExistsError:
            return False
        try:
            with stream:
                stream.write(data)
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
        return True
    
    def save_lighting_infos(self):
        names = (self.asset_name,) if self.asset_type in {AssetType.PREFAB, AssetType.MULTI_PREFAB} else self.bsps
        for name in names:
            path = Path(self.tags_dir, self.relative_asset_path, f'{name}.scenario_structure_lighting_info')
            if path.is_file():
                self.lighting_infos[path] = path.read_bytes()
    
    def restore_lighting_infos(self):
        for file, data in self.lighting_infos.items():
            with open(file, 'w+b') as f:
                f.write(data)
                
    def run(self, empty_region_perms=set(), tool_patches=None):
        # Run two imports if necessary
        # In the first we only build the render model tag
        # In the second we then build the physics and collision tags
        # Two steps are used to allow empty regions and permutations to be added to the render model tag
        # If these empty regions and permutations are not present in the render model, then Tool will fail to compile the collision and physics
        # Empty regions and permutations here simply refers to regions and permutations that have physics or collision representation, but no render
        empty_import_relevant = empty_region_perms and (self.export_settings.export_render or self.export_settings.export_markers or self.export_settings.export_markers)
        
        if empty_import_relevant:
            print("\nImporting Render Geometry & Animation Only\n")
            render_only_failed, render_only_failed_error = utils.run_tool_sidecar(["import", self.sidecar_path, *self._get_import_flags(render_only=True)], self.export_settings.event_level, tool_patches=tool_patches)
            
            with RenderModelMetadataTag(tag_must_exist=True) as render_model:
                render_model.insert_empty_region_perms(empty_region_perms)
            
            if self.export_settings.export_collision or self.export_settings.export_physics:
                print("\nImporting Collision & Physics Geometry Only\n")
                self.import_failed, self.error = utils.run_tool_sidecar(["import", self.sidecar_path, *self._get_import_flags(collision_physics_only=True)], self.export_settings.event_level, tool_patches=tool_patches)
            else:
                self.import_failed = render_only_failed
                self.error = render_only_failed_error
                
            if render_only_failed:
                print("\nImporting Render Geometry Only\nIf at first you don't succeed. Try, try, try again...\n")
                render_only_failed, render_only_failed_error = utils.run_tool_sidecar(["import", self.sidecar_path, *self._get_import_flags(render_only=True, no_animation=True)], self.export_settings.event_level, tool_patches=tool_patches)
                self.import_failed = render_only_failed
                self.error = render_only_failed_error
        else:
            limits = nullcontext()
            is_cinematic = self.asset_type == AssetType.CINEMATIC
            if self.corinth and is_cinematic and not self.export_settings.import_no_pca:
                from .pca import cinematic_pca_compile_limits
                limits = cinematic_pca_compile_limits(Path(utils.get_data_path(), self.sidecar_path), self.tags_dir,
                                                     lambda: not self.import_failed)

            def run_tool_import(path, flags):
                return utils.run_tool_sidecar(
                    ["import", path, *flags], self.export_settings.event_level, tool_patches=tool_patches)

            run_import = run_tool_import
            if self.game == 'halo2a' and is_cinematic:
                from .halo2a_cinematic_animations import compile_actor_graphs

                def run_import(path, flags):
                    return compile_actor_graphs(
                        path, utils.get_data_path(), self.tags_dir, flags, run_tool_import)

            flags = self._get_import_flags()
            with limits as held_clips:
                if held_clips:
                    from .cinematic_pca_hold import compile_with_held_pca_samples
                    data_dir = Path(utils.get_data_path())
                    self.import_failed, self.error = compile_with_held_pca_samples(
                        (data_dir / self.sidecar_path).resolve(), data_dir, self.tags_dir, held_clips, flags, run_import)
                else:
                    self.import_failed, self.error = run_import(self.sidecar_path, flags)
        
    def _get_import_flags(self, render_only=False, collision_physics_only=False, no_animation=False):
        flags = []
        if self.export_settings.import_force:
            flags.append("force")
        if self.export_settings.import_skip_instances:
            flags.append("skip_instances")
        if self.corinth:
            flags.append("preserve_namespaces")
            if self.export_settings.import_lighting:
                flags.append("lighting")
            if self.export_settings.import_meta_only:
                flags.append("meta_only")
            if self.export_settings.import_disable_hulls:
                flags.append("disable_hulls")
            if self.export_settings.import_disable_collision:
                flags.append("no_collision")
            if self.export_settings.import_no_pca:
                flags.append("no_pca")
            if self.export_settings.import_force_animations:
                flags.append("force_errors")
        else:
            if self.asset_type in {AssetType.MODEL, AssetType.SKY, AssetType.MULTI_MODEL}:
                if not self.export_settings.lightmap_structure:
                    flags.append("draft")
                elif not self.export_settings.import_force:
                    flags.append("force")
            elif self.asset_type == AssetType.ANIMATION:
                flags.append("draft")
            if self.export_settings.import_seam_debug:
                flags.append("seam_debug")
            if self.export_settings.import_suppress_errors:
                flags.append("suppress_errors_to_vrml")

        if self.asset_type == AssetType.SCENARIO:
            if self.corinth and self.export_settings.relink_lighting and not self.export_settings.lightmap_structure and Path(self.tags_dir, self.relative_asset_path, f"{self.asset_name}_faux_lightmap.scenario_lightmap").exists():
                flags.append("relink_lighting")
            if self.selected_bsps:
                if not self.no_virtual_scene and (not self.export_settings.export_design or not self.export_settings.export_structure):
                    if self.export_settings.export_design:
                        for design in self.designs:
                            flags.append(design)
                    elif self.export_settings.export_structure:
                        for bsp in self.structures:
                            flags.append(bsp)
                            
                else:
                    for bsp in self.selected_bsps:
                        flags.append(bsp)
                
        # if self.asset_type == AssetType.CINEMATIC:
        #     if self.corinth:
        #         flags.append("-no_qua")
        
        if self.corinth:
            # Reach sucks and import will just always import everything... Long live Halo 4+
            if self.asset_type == AssetType.ANIMATION:
                flags.append("render")
                flags.append("animation")
                if self.export_settings.export_animations == 'ACTIVE':
                    flags.append(self.active_animation)
            elif self.asset_type == AssetType.MODEL:
                if not render_only:
                    if self.export_settings.export_collision:
                        flags.append("collision")
                    if self.export_settings.export_physics:
                        flags.append("physics")
                
                if not collision_physics_only:
                    if self.export_settings.export_render or self.export_settings.export_markers or self.export_settings.export_skeleton:
                        flags.append("render")
                    if not no_animation:
                        if self.export_settings.export_animations == 'ACTIVE':
                            flags.append("animation")
                            flags.append(self.active_animation)
                        elif self.export_settings.export_animations == 'ALL':
                            flags.append("animations")

        return flags
    
    def cull_unused_tags(self, animation_asset=False):
        try:
            tag_path = Path(self.tags_dir, self.relative_asset_path, self.asset_name)
            scenery = tag_path.with_suffix(".scenery")
            model = tag_path.with_suffix(".model")
            render_model = tag_path.with_suffix(".render_model")
            cin_scene = tag_path.with_suffix(".cinematic_scene")
            # remove the unused tags
            if scenery.exists():
                scenery.unlink()
            if cin_scene.exists():
                cin_scene.unlink()
                
            if animation_asset:
                if model.exists():
                    model.unlink()
                if render_model.exists():
                    render_model.unlink()
        except:
            print("Failed to remove unused tags")
            
    def cull_imposter_defs(self):
        try:
            for bsp in self.structures:
                path = Path(self.tags_dir, self.relative_asset_path, bsp).with_suffix(".instance_imposter_definition")
                if path.exists():
                    path.unlink()
        except:
            print("Failed to remove instance_imposter_definition tags")
