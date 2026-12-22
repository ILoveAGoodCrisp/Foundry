"""Where a new texture goes: a small dialog that offers the default path (the export folder) or a
custom one picked in the file browser."""

import os

import bpy
from bpy.props import BoolProperty, EnumProperty

from . import prefs, toolrun

PATH_MODES = [
    ("DEFAULT", "Default Path", "Save it in the export folder (the one set in Export & Paths, else bitmaps next to the .blend)"),
    ("CUSTOM", "Custom Path", "Choose the folder and file name in the file browser"),
]


def unique_path(path):
    """`path`, or `<stem>_1`, `_2`... if a file is already there (the default path never overwrites)."""
    stem, ext = os.path.splitext(path)
    i = 1
    while os.path.exists(path):
        path = "%s_%d%s" % (stem, i, ext)
        i += 1
    return path


def short(path, keep=46):
    return path if len(path) <= keep else "..." + path[-(keep - 3):]


class PathChoice:
    """Mixin for the create-texture operators.  They need `filepath` and call:
    invoke -> self.start(context, default_path)
    draw   -> self.draw_path(layout, context) while asking (self.browse is False)
    execute-> if self.browse_instead(context, **props): return {"FINISHED"}"""

    path_mode: EnumProperty(name="Save To", items=PATH_MODES, default="DEFAULT", options={"SKIP_SAVE"})
    browse: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})

    def start(self, context, default_path):
        if self.browse:   # second step of "Custom Path": the file browser, starting at the default
            if not self.filepath:
                self.filepath = default_path
            context.window_manager.fileselect_add(self)
            return {"RUNNING_MODAL"}
        self.filepath = unique_path(default_path)
        return context.window_manager.invoke_props_dialog(self, width=420, confirm_text="Create")

    def draw_path(self, layout, context):
        row = layout.row(align=True)
        row.prop(self, "path_mode", expand=True)
        box = layout.box()
        col = box.column(align=True)
        if self.path_mode == "DEFAULT":
            col.label(text=os.path.basename(self.filepath), icon="FILE_IMAGE")
            col.label(text=short(os.path.dirname(self.filepath)), icon="FILE_FOLDER")
            p = prefs.get(context)
            if p and toolrun.data_relative(self.filepath, p.data) is None:
                col.label(text="Not inside the %s data folder" % p.game, icon="ERROR")
        else:
            col.label(text="Create opens the file browser to choose", icon="FILEBROWSER")
            col.label(text="the folder and file name")

    def browse_instead(self, context, **props):
        """Custom Path was chosen in the dialog: open this operator again with the file browser."""
        if self.browse or self.path_mode != "CUSTOM":
            return False
        idname = getattr(type(self), "bl_idname", "") or self.bl_idname
        if "." in idname:
            mod, name = idname.split(".", 1)
        else:   # a registered operator instance reports its RNA name, e.g. HWC_OT_create
            mod, name = idname.split("_OT_", 1)
            mod = mod.lower()
        getattr(getattr(bpy.ops, mod), name)("INVOKE_DEFAULT", browse=True, filepath=self.filepath, **props)
        return True
