

from pathlib import Path

import bpy
from bpy_extras.object_utils import object_data_add
import os

from ..utils import add_auto_smooth, get_scene_props, rotation_diff_from_forward, transform_scene
from ..tools.barebones_model_format import BarebonesModelFormat
from bpy_extras.object_utils import AddObjectHelper

from .. import utils

run_once = False


def scale_model_items(self, context):
    items = []
    scale_models = Path(utils.addon_root(), "resources", "scale_models")

    root_files = sorted((f for f in scale_models.iterdir() if f.is_file()), key=lambda f: f.name)
    for file in root_files:
        if file.suffix.lower() == '.bmf':
            items.append((str(file), utils.formalise_string(file.stem), str(file)))

    for folder in sorted((f for f in scale_models.iterdir() if f.is_dir()), key=lambda f: f.name):
        files = [f for f in folder.iterdir() if f.is_file()]
        if not files:
            continue

        items.append(("", utils.formalise_string(folder.name), ""))

        for file in sorted(files, key=lambda f: f.name):
            if file.suffix.lower() == '.bmf':
                items.append((str(file), utils.formalise_string(file.stem), str(file)))

    return items


def default_scale_model_value(self, value, is_set):
    if is_set:
        return value

    default_path = str(Path(utils.addon_root(), "resources", "scale_models", "Characters", "Spartan 2.bmf"))
    for index, item in enumerate(scale_model_items(self, None)):
        if item[0] == default_path:
            return index
    return value


class NWO_OT_AddScaleModel(bpy.types.Operator, AddObjectHelper):
    bl_idname = "nwo.add_scale_model"
    bl_label = "Add Halo Scale Model"
    bl_description = "Adds a Halo scale model to the scene"
    bl_options = {"REGISTER", "UNDO"}

    model_name: bpy.props.EnumProperty(
        name="Name",
        items=scale_model_items,
        get_transform=default_scale_model_value,
    )

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    def execute(self, context):
        self.add_scale_model(context)
        return {"FINISHED"}
    
    def invoke(self, context, _):
        global run_once
        if not run_once:
            self.model_name = utils.get_prefs().default_scale_model
            
        run_once = True
        
        return self.execute(context)
    
    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.prop(self, "model_name", text="Model")
        layout.separator()
        layout.prop(self, "align")
        layout.prop(self, "location")
        layout.prop(self, "rotation")
    
    def add_scale_model(self, context):
        filepath = self.model_name
        if os.path.exists(filepath):
            self.write_data(context, filepath)
        else:
            print("File not found")
            return {"CANCELLED"}

        return {"FINISHED"}

    def write_data(self, context, filepath):
        name = utils.formalise_string(Path(self.model_name).with_suffix("").name)
        model = BarebonesModelFormat()
        model.from_file(filepath)
        ob = object_data_add(context, model.to_mesh(name), operator=self, name=name)
        ob.nwo.export_this = False
        ob.nwo.scale_model = True
        scale_factor = 1
        scene_nwo = get_scene_props()
        if scene_nwo.scale == 'max':
            scale_factor = 1 / 0.03048
            
        add_auto_smooth(context, ob, apply_mod=True)
        old_loc = ob.location.copy()
        transform_scene(context, scale_factor, rotation_diff_from_forward('x', scene_nwo.forward_direction), 'x', scene_nwo.forward_direction, objects=[ob], actions=[], apply_rotation=True)
        ob.location = old_loc
