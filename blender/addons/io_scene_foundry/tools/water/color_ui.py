"""Water Color painting: settings, operators and the right-click brush menu (panels live in water_ui)."""

import os

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatVectorProperty, IntProperty, StringProperty

from ..texture_paint import core, pathchoice, prefs, session, toolrun
from . import water

COLOR_SIZES = (128, 256, 512, 1024, 2048, 4096)

COLOR_BRUSH_KEYS = ("size_mode", "radius_px", "radius_tex", "brush_shape", "falloff", "hardness", "brush_image",
                    "brush_channel", "brush_invert", "angle", "angle_jitter", "follow_stroke", "spacing",
                    "use_pressure_opacity", "use_pressure_size", "paint_across_seams", "blur_strength", "blur_radius",
                    "tool", "smear_strength")


def _blend_items():
    return [it if it is None else (it[0], it[1], it[2]) for it in core.BLEND_MODES]


class HWC_Settings(bpy.types.PropertyGroup):
    color: FloatVectorProperty(name="Color", subtype="COLOR_GAMMA", size=3, min=0.0, max=1.0,
                               default=(0.16, 0.36, 0.42),
                               description="Primary brush colour (X swaps with the secondary colour)")
    secondary_color: FloatVectorProperty(name="Secondary Color", subtype="COLOR_GAMMA", size=3, min=0.0, max=1.0,
                                         default=(0.0, 0.0, 0.0),
                                         description="Secondary brush colour (X swaps with the primary colour)")
    blend: EnumProperty(name="Blend", items=_blend_items(), default="MIX",
                        description="How the brush colour combines with the texture (Blender's brush blend modes)")
    opacity: IntProperty(name="Strength", default=100, min=0, max=100, subtype="PERCENTAGE",
                         description="How strongly each stroke applies the colour")
    accumulate: BoolProperty(name="Accumulate", default=False,
                             description="Let paint keep building up when you drag over the same spot "
                                         "in one stroke. Off: one stroke never goes past Strength, like "
                                         "Blender")
    lock_alpha: BoolProperty(name="Lock Alpha", default=False,
                             description="Painting, blurring and smearing leave the alpha unchanged "
                                         "(Erase Alpha and Add Alpha still change it)")
    keep_backup: BoolProperty(name="Backup Original", default=True,
                              description="Before the first save, copy the original .tif to "
                                          "<name>_original_backup.tif (never overwritten)")
    resolution: EnumProperty(name="New Texture Width", default="512", items=prefs.width_items(COLOR_SIZES))
    resolution_y: EnumProperty(name="New Texture Height", default="SAME", items=prefs.height_items(COLOR_SIZES))


def copy_brush_props(source_cls):
    """Same brush, falloff, blur, smear and stroke properties as the blend painter."""
    src = source_cls.__annotations__
    for k in COLOR_BRUSH_KEYS:
        HWC_Settings.__annotations__[k] = src[k]


def paint_channels(s):
    """Channels the blur and smear tools touch when painting colour."""
    return [0, 1, 2] if s.lock_alpha else [0, 1, 2, 3]


# ----------------------------------------------------------------------------
# operators
# ----------------------------------------------------------------------------

class HWC_OT_swap_colors(bpy.types.Operator):
    """Swap the primary and secondary colours (X while painting)"""
    bl_idname = "hwc.swap_colors"
    bl_label = "Swap Colors"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        s = context.scene.hwc
        a, b = tuple(s.color), tuple(s.secondary_color)
        s.color, s.secondary_color = b, a
        return {"FINISHED"}


def _safe_name(name):
    keep = "".join(c if c.isalnum() or c in "_-" else "_" for c in name.lower())
    return keep.strip("_") or "water"


class HWC_OT_create(pathchoice.PathChoice, bpy.types.Operator):
    """Create a water color .tif for this water material and wire it into the water shader"""
    bl_idname = "hwc.create"
    bl_label = "Create Water Color Texture"
    bl_options = {"REGISTER"}

    material: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    filepath: StringProperty(subtype="FILE_PATH", options={"SKIP_SAVE"})
    filter_glob: StringProperty(default="*.tif;*.tiff", options={"HIDDEN"})
    check_existing: BoolProperty(default=True, options={"HIDDEN"})
    resolution: EnumProperty(name="Width", default="512", items=prefs.width_items(COLOR_SIZES))
    resolution_y: EnumProperty(name="Height", default="SAME", items=prefs.height_items(COLOR_SIZES))

    def invoke(self, context, event):
        mat = bpy.data.materials.get(self.material)
        if mat is None:
            self.report({"ERROR"}, "Material not found")
            return {"CANCELLED"}
        if not self.browse:
            self.resolution = context.scene.hwc.resolution
            self.resolution_y = context.scene.hwc.resolution_y
        from .water_ui import texture_folder
        folder = texture_folder(context, mat)
        return self.start(context, os.path.join(folder, _safe_name(mat.name) + "_watercolor.tif"))

    def draw(self, context):
        layout = self.layout
        if not self.browse:
            self.draw_path(layout, context)
        prefs.draw_size(layout, self)
        layout.label(text="Filled with the primary colour, opaque")
        p = prefs.get(context)
        if self.browse and p and toolrun.data_relative(self.filepath, p.data) is None:
            layout.label(text="Not inside the %s data folder" % p.game, icon="ERROR")

    def execute(self, context):
        mat = bpy.data.materials.get(self.material)
        if mat is None or mat.node_tree is None:
            self.report({"ERROR"}, "Material not found")
            return {"CANCELLED"}
        if self.browse_instead(context, material=self.material, resolution=self.resolution,
                               resolution_y=self.resolution_y):
            return {"FINISHED"}
        path = os.path.normpath(bpy.path.abspath(self.filepath))
        stem, ext = os.path.splitext(path)
        path = stem + (ext if ext.lower() in session.TIFF_EXTS else ".tif")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        p = prefs.get(context)
        game = p.game if p else "H3EK"
        uv_name = None
        obj = context.active_object
        if obj is not None and obj.type == "MESH" and game in water.WATER_GAMES:
            idx = water.layout(game)["shape"]
            if idx < len(obj.data.uv_layers):
                uv_name = obj.data.uv_layers[idx].name
        c = context.scene.hwc.color
        fill = (round(c[0] * 255), round(c[1] * 255), round(c[2] * 255), 255)
        img, linked = water.create_color_image(mat, path, prefs.texture_size(self.resolution, self.resolution_y),
                                               fill, uv_name)
        session.redraw_views()
        msg = "Created %s" % os.path.basename(path)
        msg += (" and connected it to the water shader" if linked
                else " (connect the 'Water Color' node to the shader yourself)")
        self.report({"INFO"}, msg)
        if p and toolrun.data_relative(path, p.data) is None:
            self.report({"WARNING"}, "It is outside the %s data folder, so Tool can't import it" % p.game)
        return {"FINISHED"}


# ----------------------------------------------------------------------------
# panels
# ----------------------------------------------------------------------------

def _ui():
    from ..texture_paint.ui import draw_brush_settings, draw_stroke_settings, draw_tool
    return draw_brush_settings, draw_stroke_settings, draw_tool


def draw_colors(layout, s):
    row = layout.row(align=True)
    row.prop(s, "color", text="")
    row.prop(s, "secondary_color", text="")
    row.operator("hwc.swap_colors", text="", icon="ARROW_LEFTRIGHT")
    layout.prop(s, "blend")
    layout.prop(s, "opacity", slider=True)


def draw_color_blur(layout, s):
    layout.prop(s, "blur_strength", slider=True)
    layout.prop(s, "blur_radius")


def draw_color_smear(layout, s):
    layout.prop(s, "smear_strength", slider=True)


class HWC_PT_quick(bpy.types.Panel):
    """Right-click menu while painting water color"""
    bl_label = "Color Brush"
    bl_space_type = "VIEW_3D"
    bl_region_type = "HEADER"
    bl_ui_units_x = 13

    def draw(self, context):
        layout = self.layout
        s = context.scene.hwc
        brush, stroke, tool = _ui()
        layout.label(text="Color Brush", icon="BRUSH_DATA")
        tool(layout, s)
        draw_colors(layout, s)
        row = layout.row(align=True)
        row.prop(s, "size_mode", expand=True)
        layout.prop(s, "radius_px" if s.size_mode == "VIEW" else "radius_tex")
        row = layout.row(align=True)
        row.prop(s, "accumulate", toggle=True)
        row.prop(s, "lock_alpha", toggle=True)
        layout.separator()
        brush(layout, s, preview_scale=4.0)
        layout.separator()
        layout.label(text="Blur (Shift + LMB)")
        draw_color_blur(layout, s)
        layout.separator()
        layout.label(text="Smear (Alt + LMB)")
        draw_color_smear(layout, s)
        layout.separator()
        layout.label(text="Stroke")
        stroke(layout, s)


operator_classes = (HWC_OT_swap_colors, HWC_OT_create)
panel_classes = (HWC_PT_quick,)
