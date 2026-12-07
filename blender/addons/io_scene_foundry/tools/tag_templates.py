from pathlib import Path
import bpy
import os
from ..tags.model_blender import ModelTag
from ..tags.object_blender import ObjectTag
from .. import utils
from ..tags.imported_templates import foreign_origin, remember_templates, source_root


class NWO_OT_TemplateProject(bpy.types.Operator):
    bl_idname = "nwo.template_project"
    bl_label = "Template Source Project"
    bl_description = "Choose the project and relative tag path for first-export metadata"
    bl_options = {"UNDO"}

    key: bpy.props.StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    project: bpy.props.StringProperty(name="Project", options={"SKIP_SAVE"})
    path: bpy.props.StringProperty(name="Tag", options={"SKIP_SAVE"})

    def invoke(self, context, event):
        scene = utils.get_scene_props()
        self.path = getattr(scene, self.key)
        origin = foreign_origin(scene, self.key, utils.get_game())
        self.project = utils.get_project().name
        if origin:
            self.path = origin["path"]
            self.project = next((p.name for p in utils.get_prefs().projects
                                 if Path(p.tags_directory) == source_root(origin)), "")
        return context.window_manager.invoke_props_dialog(self, width=480)

    def draw(self, context):
        self.layout.prop_search(self, "project", utils.get_prefs(), "projects")
        self.layout.prop(self, "path")

    def execute(self, context):
        scene = utils.get_scene_props()
        project = next((p for p in utils.get_prefs().projects if p.name == self.project), None)
        if not project or not self.key.startswith("template_") or not hasattr(scene, self.key):
            return {"CANCELLED"}
        if not self.path.strip():
            scene[self.key] = ""
            origins = scene.get("template_origins")
            if origins and self.key in origins:
                del origins[self.key]
            return {"FINISHED"}
        root = Path(project.tags_directory).resolve()
        path = (root / self.path.strip().strip('"')).resolve()
        from ..tags.imported_templates import CLASSIC
        kind = path.suffix[1:].lower()
        if project.game == "halo1" and kind == "model":
            kind = "render_model"
        if (not path.is_relative_to(root) or not path.is_file()
                or self.key != "template_" + CLASSIC.get(kind, kind)):
            self.report({"ERROR"}, "Select a matching tag inside the source project")
            return {"CANCELLED"}
        relative = str(path.relative_to(root))
        scene[self.key] = relative
        remember_templates(scene, project, root, {path.suffix: relative})
        return {"FINISHED"}


class NWO_OT_LoadTemplate(bpy.types.Operator):
    bl_idname = "nwo.load_template"
    bl_label = "Load Template"
    bl_description = "Loads a template tag for the given tag type"
    bl_options = {"UNDO"}
    
    tag_type: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return utils.valid_nwo_asset()

    def execute(self, context):
        scene_nwo = utils.get_scene_props()
        if self.tag_type == "":
            return {'CANCELLED'}
        if foreign_origin(scene_nwo, "template_" + self.tag_type, utils.get_game()):
            self.report({"WARNING"}, "Cross-game metadata is applied on first export")
            return {"CANCELLED"}
        tag_ext = "." + self.tag_type
        template_tag_str = getattr(scene_nwo, f"template_{self.tag_type}")
        template_tag_path = Path(utils.relative_path(template_tag_str))
        template_full_path = Path(utils.get_tags_path(), template_tag_path)
        if not template_full_path.exists():
            self.report({'WARNING'}, "Template tag does not exist")
            return {'CANCELLED'}
        
        asset_dir, asset_name = utils.get_asset_info()
        full_asset_dir_path = Path(utils.get_tags_path(), asset_dir)
        if not full_asset_dir_path.exists():
            os.makedirs(full_asset_dir_path, exist_ok=True) 
        tag_path = str(Path(asset_dir, asset_name).with_suffix(tag_ext))
        full_path = Path(utils.get_tags_path(), tag_path)
        utils.copy_file(template_full_path, full_path) 
        if self.tag_type == 'model':
            local_components = set()
            for component in ('render_model', 'collision_model',
                              'model_animation_graph', 'physics_model'):
                if foreign_origin(scene_nwo, "template_" + component, utils.get_game()):
                    continue
                if not scene_nwo.copy_referenced_tags:
                    continue
                template = getattr(scene_nwo, f'template_{component}', '').strip()
                if not template:
                    continue
                source = Path(utils.get_tags_path(), utils.relative_path(template))
                destination = full_path.with_suffix('.' + component)
                if not destination.is_file():
                    if source.is_file():
                        utils.copy_file(source, destination)
                    else:
                        self.report({'WARNING'}, f'Tag template does not exist: {source}')
                local_components.add(component)
            with ModelTag(path=tag_path) as model:
                model.set_asset_paths(preserve_missing=True)
                paths = ["" if foreign_origin(scene_nwo, key, utils.get_game()) else getattr(scene_nwo, key)
                         for key in ("template_render_model", "template_collision_model",
                                     "template_model_animation_graph", "template_physics_model")]
                model.set_model_overrides(*paths, local_components=local_components)
        else:
            with ObjectTag(path=tag_path) as tag:
                tag.set_model_tag_path(str(Path(asset_dir, asset_name).with_suffix(".model")))
        return {"FINISHED"}
    
    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=500)
    
    def draw(self, context):
        layout = self.layout
        layout.label(text=f"This will override the current {self.tag_type} tag with:", icon='ERROR')
        layout.label(text=getattr(utils.get_scene_props(), f"template_{self.tag_type}"))
