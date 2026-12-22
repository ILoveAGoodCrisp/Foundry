"""Texture painting tools: terrain blend map painting (Sapien rules), terrain materials and Halo water setup.
Registered by tools/__init__.py."""

import os

import bpy  # noqa: E402
from bpy.app.handlers import persistent  # noqa: E402
from bpy.props import (BoolProperty, EnumProperty, FloatProperty, IntProperty,
                       PointerProperty, StringProperty)

from . import operators, overlay, prefs, session, toolrun  # noqa: E402
from ..terrain import tagjobs, terrain_edit, terrain_mat  # noqa: E402
from ..water import color_ui, foundry_panel, river_ui, water_ui  # noqa: E402


def _op(layout, idname, **kw):
    """layout.operator() that returns a dummy instead of None if the operator isn't registered."""
    props = layout.operator(idname, **kw)
    return props if props is not None else type("_Missing", (), {})()


LAYER_ITEMS = [
    ("0", "1 · Red", "material_0 (blend map red channel)"),
    ("1", "2 · Green", "material_1 (blend map green channel)"),
    ("2", "3 · Blue", "material_2 (blend map blue channel)"),
    ("3", "4 · Alpha", "material_3 (blend map alpha channel)"),
]


def _brush_changed(self, context):
    session.clear_brush_cache()


def _falloff_changed(self, context):
    if self.falloff == "CUSTOM":
        session.ensure_falloff_curve()


_FALLOFF_ITEMS = [
        ("CONSTANT", "Constant", "Full strength right to the edge (Sapien's hard brush)", "NOCURVE", 0),
        ("SMOOTH", "Smooth", "Smooth S-curve falloff", "SMOOTHCURVE", 1),
        ("SPHERE", "Sphere", "Rounded, stays strong until near the edge", "SPHERECURVE", 2),
        ("ROOT", "Root", "Strong centre, gradual edge", "ROOTCURVE", 3),
        ("SHARP", "Sharp", "Strength concentrated at the centre", "SHARPCURVE", 4),
        ("LINEAR", "Linear", "Straight-line falloff", "LINCURVE", 5),
        ("INVSQUARE", "Inverse Square", "Between Smooth and Sphere", "INVERSESQUARECURVE", 6),
        ("CUSTOM", "Custom", "Draw your own falloff curve", "RNDCURVE", 7),
]


def _fill_falloff_changed(self, context):
    if self.fill_falloff == "CUSTOM":
        session.ensure_falloff_curve()


class HBP_Settings(bpy.types.PropertyGroup):
    layer: EnumProperty(name="Layer", items=LAYER_ITEMS, default="0",
                        description="Terrain material layer to paint (keys 1-4 while painting)")
    opacity: IntProperty(name="Opacity", default=50, min=0, max=100, subtype="PERCENTAGE",
                         description="Sapien opacity: each stroke adds this much to the layer and caps "
                                     "the other layers at 100% minus its new value")
    size_mode: EnumProperty(name="Size", items=[
        ("VIEW", "View", "Radius in screen pixels, projected from the view like Blender's texture paint"),
        ("TEXTURE", "Texture", "Radius in texels of the painted texture; always a perfect circle on the texture, like Sapien"),
    ], default="VIEW")
    radius_px: IntProperty(name="Radius", default=50, min=1, max=4000, subtype="PIXEL",
                           description="Brush radius in screen pixels ([ and ] while painting)")
    radius_tex: FloatProperty(name="Radius", default=41.0, min=0.5, max=8192.0, precision=1,
                              description="Brush radius in texels of the painted texture ([ and ] while "
                                          "painting)")

    brush_shape: EnumProperty(name="Brush", items=[
        ("CIRCLE", "Circle", "Round brush. With Constant falloff this is Sapien's hard-edged brush"),
        ("IMAGE", "Image", "Use a custom image as the brush stamp"),
    ], default="CIRCLE", update=_brush_changed)
    falloff: EnumProperty(name="Falloff", default="CONSTANT", update=_falloff_changed, items=_FALLOFF_ITEMS,
                          description="How opacity fades from the brush centre to its edge")
    hardness: FloatProperty(name="Hardness", default=0.0, min=0.0, max=1.0, subtype="FACTOR",
                            update=_brush_changed,
                            description="Part of the radius that stays at full opacity before the falloff starts")
    blur_all_channels: BoolProperty(name="Blur All Channels", default=False,
                                    description="Shift-blur all four channels instead of only the "
                                                "selected one")
    blur_strength: IntProperty(name="Blur Strength", default=50, min=1, max=100, subtype="PERCENTAGE",
                               description="How much each blur dab moves texels toward the blurred "
                                           "result")
    blur_radius: IntProperty(name="Blur Radius", default=2, min=1, max=64, subtype="PIXEL",
                             description="Size of the blur in texels (larger = smoother)")
    bitmaps_dir: StringProperty(name="Bitmaps Folder", default="", subtype="DIR_PATH",
                                description="Export folder, used only when there's no 'bitmaps' folder "
                                            "next to the .blend")
    export_dir_blend: StringProperty(name="Blend Map Export Folder", default="", subtype="DIR_PATH",
                                     description="Folder chosen for exporting blend maps (and Halo 2 base "
                                                 "maps); empty uses the default")
    export_dir_water: StringProperty(name="Water Export Folder", default="", subtype="DIR_PATH",
                                     description="Folder chosen for exporting water textures; empty uses "
                                                 "the bitmaps folder next to the .blend")
    tool: EnumProperty(name="Tool", default="PAINT", items=[
        ("PAINT", "Paint", "Left-drag paints", "BRUSH_DATA", 0),
        ("SMEAR", "Smear", "Left-drag smears the texture along the stroke, like Blender's Smear",
         "BRUSH_SMEAR", 1),
    ], description="What a plain left-drag does. Shift+drag always blurs and Alt+drag always smears")
    smear_strength: IntProperty(name="Smear Strength", default=50, min=1, max=100, subtype="PERCENTAGE",
                                description="How much each smear dab drags texels along the stroke")
    smear_all_channels: BoolProperty(name="Smear All Channels", default=True,
                                     description="Smear all four channels together instead of only the "
                                                 "selected one")
    fill_falloff: EnumProperty(name="Fill Falloff", default="CONSTANT", update=_fill_falloff_changed,
                               items=_FALLOFF_ITEMS,
                               description="How the fill fades in from the border edges of each selected group")
    fill_hardness: FloatProperty(name="Fill Hardness", default=0.0, min=0.0, max=1.0, subtype="FACTOR",
                                 description="Part of the way from the selection border to its centre that "
                                             "stays at full opacity")
    fill_width_mode: EnumProperty(name="Falloff Width", default="RELATIVE", items=[
        ("RELATIVE", "To Centre", "Fade from the border all the way to the middle of each selected group"),
        ("FIXED", "Fixed", "Fade over a fixed distance (in blend map texels) in from the border"),
    ])
    fill_width: FloatProperty(name="Width", default=16.0, min=0.5, max=4096.0, precision=1,
                              description="Falloff distance in blend map texels, measured in from the border")
    brush_image: PointerProperty(name="Brush Image", type=bpy.types.Image, update=_brush_changed,
                                 poll=lambda self, img: session.is_brush_image(img),
                                 description="Image used as the brush stamp (add images with the folder "
                                             "button)")
    brush_channel: EnumProperty(name="Mask From", items=[
        ("AUTO", "Auto", "Use alpha if the image has transparency, otherwise luminance"),
        ("ALPHA", "Alpha", "Use the image's alpha channel"),
        ("LUMINANCE", "Luminance", "Use the image's brightness (white paints, black doesn't)"),
    ], default="AUTO", update=_brush_changed)
    brush_invert: BoolProperty(name="Invert", default=False, update=_brush_changed,
                               description="Invert the brush mask (for black-on-white brush images)")

    angle: FloatProperty(name="Angle", default=0.0, subtype="ANGLE", min=-6.2832, max=6.2832,
                         description="Brush stamp rotation")
    angle_jitter: FloatProperty(name="Random Angle", default=0.0, subtype="ANGLE", min=0.0, max=3.14159,
                                description="Randomly rotate each dab by up to this much")
    follow_stroke: BoolProperty(name="Follow Stroke", default=False,
                                description="Rotate the brush to follow the stroke direction")
    spacing: IntProperty(name="Spacing", default=10, min=1, max=500, subtype="PERCENTAGE",
                         description="Distance between dabs, as a percentage of the brush diameter")
    use_pressure_opacity: BoolProperty(name="Pressure → Opacity", default=False,
                                       description="Tablet pressure scales opacity")
    use_pressure_size: BoolProperty(name="Pressure → Size", default=False,
                                    description="Tablet pressure scales radius")
    paint_across_seams: BoolProperty(
        name="Paint Across UV Seams", default=False,
        description="Strokes continue across UV seams and onto neighbouring objects, as if the surface "
                    "were one piece. Faces turned away from the painted spot are skipped")

    keep_backup: BoolProperty(name="Backup Original", default=True,
                              description="Before the first save, copy the original .tif to "
                                          "<name>_original_backup.tif (never overwritten)")


# ----------------------------------------------------------------------------
# UI
# ----------------------------------------------------------------------------

def draw_layers(layout, context):
    s = context.scene.hbp
    material = None
    if session.paint_mode == "BLEND" and session.terrain_material_name:
        material = bpy.data.materials.get(session.terrain_material_name)
    obj = context.active_object
    if material is None and obj is not None and obj.type == "MESH":
        material = obj.active_material

    group = session.foundry_group(material, "terrain")
    if group is None:
        h2 = session.h2_blend(material)
        if h2 is not None:
            draw_h2_layers(layout, s, material, h2)
            return
    icons = []
    if group is not None:
        options = terrain_edit.option_values(group)
        for layer, _label, _description in LAYER_ITEMS:
            icon = 0
            if not options.get(f"material_{layer}", "").startswith("off"):
                name = f"base_map_m_{layer}"
                socket = group.inputs.get(f"{name}.rgb") or group.inputs.get(name)
                tex = terrain_edit.image_node_for(socket) if socket is not None else None
                if tex is not None and tex.image is not None:
                    icon = layout.icon(tex.image)
            icons.append(icon)

    if not any(icons):
        layout.row(align=True).prop(s, "layer", expand=True)
        return

    grid = layout.grid_flow(row_major=True, columns=len(LAYER_ITEMS), even_columns=True, align=True)
    for (layer, _label, _description), icon in zip(LAYER_ITEMS, icons):
        col = grid.column(align=True)
        thumbnail = col.row()
        thumbnail.alignment = "CENTER"
        thumbnail.template_icon(icon_value=icon, scale=2.4)
        col.prop_enum(s, "layer", layer)


H2_LEVEL_TEXT = {0: "Black", 128: "Grey", 255: "White"}


def draw_h2_layers(layout, s, material, h2):
    """Halo 2 detail blend: one button per detail map, with its texture, labelled by the base map
    alpha it shows at.  Picking one paints the base map's alpha toward that level."""
    n = len(h2.levels)
    cols = []
    for param, level in zip(h2.details, h2.levels):
        node = session.h2_param_image(material, h2, param)
        icon = 0
        if node is not None and node.image is not None:
            try:
                icon = layout.icon(node.image)
            except Exception:  # noqa: BLE001
                icon = 0
        cols.append((param, level, icon))
    grid = layout.grid_flow(row_major=True, columns=n, even_columns=True, align=True)
    for i, (param, level, icon) in enumerate(cols):
        col = grid.column(align=True)
        thumbnail = col.row()
        thumbnail.alignment = "CENTER"
        if icon:
            thumbnail.template_icon(icon_value=icon, scale=2.4)
        else:
            thumbnail.label(text="", icon="IMAGE_DATA")
        col.prop_enum(s, "layer", str(i), text="%d · %s" % (i + 1, H2_LEVEL_TEXT.get(level, str(level))))
    sub = layout.column(align=True)
    sub.scale_y = 0.75
    i = min(int(s.layer), n - 1)
    sub.label(text="%s: base map alpha %d" % (h2.details[i], h2.levels[i]), icon="INFO")
    if int(s.layer) >= n:
        sub.label(text="Layer %d isn't used by this shader; painting uses %d" % (int(s.layer) + 1, n), icon="ERROR")


class HBP_PT_main(bpy.types.Panel):
    bl_label = "Terrain Painter"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Terrain Painter"

    def draw(self, context):
        layout = self.layout
        s = context.scene.hbp
        p = prefs.get(context)
        edit = context.mode == "EDIT_MESH"  # Edit Mode: only layer + face-fill controls

        if edit:
            terrain_mat.draw_button(layout, context)
            layout.label(text="Layer")
            draw_layers(layout, context)
            layout.prop(s, "opacity", slider=True)
            row = layout.row(align=True)
            row.operator("hbp.undo", icon="LOOP_BACK", text="Undo")
            row.operator("hbp.redo", icon="LOOP_FORWARDS", text="Redo")
            unsaved = session.unsaved_targets("BLEND")
            col = layout.column()
            col.alert = bool(unsaved)
            col.operator("hbp.export", icon="EXPORT",
                         text="Export Blend Maps (%d modified)" % len(unsaved) if unsaved else "Export Blend Maps")
            if toolrun.status:
                layout.label(text=toolrun.status, icon="ERROR" if toolrun.status_error else
                             ("SORTTIME" if toolrun.busy() else "CHECKMARK"))
            return

        # editing kit problems only (the kit itself shows in Foundry)
        kit = prefs.get(context)
        if not kit:
            layout.label(text=kit.error, icon="ERROR")

        # new terrain material for Structure / Instanced Geometry
        terrain_mat.draw_button(layout, context)

        # active material has no blend map -> offer to create one
        obj = context.active_object
        mat = obj.active_material if obj and obj.type == "MESH" else None
        if mat is not None and session.foundry_group(mat, "terrain") is not None:
            img, _uv, _note = session.find_blend_image(mat)
            if img is None:
                box = layout.box()
                box.label(text="'%s' has no blend map" % mat.name, icon="INFO")
                _op(box, "hbp.create_blend_map", icon="ADD").material = mat.name

        col = layout.column()
        if session.modal_running:
            box = col.box()
            box.label(text="Painting. Esc or RMB to stop", icon="BRUSH_DATA")
            if session.status_line:
                box.label(text=session.status_line)
        else:
            from .operators import texture_status
            has, _m, _has_shader = texture_status(context, "BLEND")
            col.scale_y = 1.4
            sub = col.column()
            sub.active = has
            sub.operator("hbp.paint", text="Start Terrain Painting", icon="BRUSH_DATA")

        draw_tool(layout, s)
        layout.label(text="Layer")
        draw_layers(layout, context)
        layout.prop(s, "opacity", slider=True)
        row = layout.row(align=True)
        row.prop(s, "size_mode", expand=True)
        layout.prop(s, "radius_px" if s.size_mode == "VIEW" else "radius_tex")

        row = layout.row(align=True)
        row.operator("hbp.undo", icon="LOOP_BACK", text="Undo")
        row.operator("hbp.redo", icon="LOOP_FORWARDS", text="Redo")

        folder = prefs.export_folder(context, "BLEND")
        # where each texture an export would write goes: its own folder when it's a .tif in the data
        # folder, else the bitmaps export folder
        dirs, need_folder = [], False
        for img in operators._export_candidates(context, "BLEND"):
            own = operators.own_folder_path(context, img, "BLEND", p)
            d = os.path.dirname(own) if own else folder
            need_folder = need_folder or not own
            if d and d not in dirs:
                dirs.append(d)
        row = layout.row(align=True)
        if dirs and not (need_folder and not folder):
            more = " (+%d more)" % (len(dirs) - 1) if len(dirs) > 1 else ""
            row.label(text="Exports to %s%s" % (_short(dirs[0]), more), icon="EXPORT")
        elif folder:
            row.label(text="Exports to %s" % _short(folder), icon="EXPORT")
        else:
            row.label(text="No bitmaps folder next to the .blend", icon="ERROR")
            row.operator("hbp.pick_bitmaps", text="Choose...", icon="FILE_FOLDER")
        draw_export_folder_buttons(row, layout, context, ("BLEND",))
        col = layout.column(align=True)
        unsaved = session.unsaved_targets("BLEND")
        col.alert = bool(unsaved)
        col.scale_y = 1.2
        col.operator("hbp.export", icon="EXPORT",
                     text="Export Blend Maps (%d modified)" % len(unsaved) if unsaved else "Export Blend Maps")
        col.alert = False
        col.scale_y = 1.0
        op = col.operator("hbp.revert", icon="FILE_REFRESH")
        if op is not None:
            op.mode = "BLEND"
        if mat is not None and (session.foundry_group(mat, "terrain") is not None or session.h2_blend(mat)):
            bimg = session.find_blend_image(mat)[0]
            if bimg is not None:
                op = col.operator("hbp.copy_texture", icon="DUPLICATE",
                                  text="Create Copy of %s" % bimg.name)
                if op is not None:
                    op.image, op.material, op.kind = bimg.name, mat.name, "BLEND"
                op = col.operator("hbp.open_in_editor", icon="IMAGE")
                if op is not None:
                    op.image = bimg.name
        if toolrun.status:
            layout.label(text=toolrun.status, icon="ERROR" if toolrun.status_error else
                         ("SORTTIME" if toolrun.busy() else "CHECKMARK"))


def draw_export_folder_buttons(row, layout, context, modes):
    """The folder button (and reset button, once a folder is chosen) at the end of an "Exports to"
    row, plus a warning line naming files the export would replace in that folder."""
    mode = modes[0]
    op = row.operator("hbp.export_folder", text="", icon="FILE_FOLDER")
    if op is not None:
        op.mode = mode
    if prefs.custom_export_folder(context, mode):
        op = row.operator("hbp.export_folder", text="", icon="X")
        if op is not None:
            op.mode, op.reset = mode, True
    clashes = []
    for m in modes:
        clashes += [n for n in operators.export_clashes(context, m) if n not in clashes]
    if clashes:
        warn = layout.row()
        warn.alert = True
        shown = ", ".join(clashes[:3]) + (" +%d more" % (len(clashes) - 3) if len(clashes) > 3 else "")
        warn.label(text="Already in this folder: %s" % shown, icon="ERROR")


def _short(path, keep=40):
    return path if len(path) <= keep else "..." + path[-(keep - 3):]


def draw_falloff(layout, s, prop="falloff", hard_prop="hardness"):
    layout.prop(s, prop)
    kind = getattr(s, prop)
    if kind != "CONSTANT":
        layout.prop(s, hard_prop, slider=True)
        if kind == "CUSTOM":
            node = session.falloff_curve_node()
            if node is None:
                layout.operator("hbp.init_falloff_curve", icon="ADD")
            else:
                layout.label(text="Left = edge, right = centre")
                layout.template_curve_mapping(node, "mapping")


def draw_brush_settings(layout, s, preview_scale=5.0):
    layout.row().prop(s, "brush_shape", expand=True)
    if s.brush_shape == "IMAGE":
        row = layout.row(align=True)
        row.template_ID(s, "brush_image")
        row.operator("hbp.add_brushes", text="", icon="FILE_FOLDER")
        if s.brush_image is not None:
            try:
                icon = s.brush_image.preview_ensure().icon_id
                layout.template_icon(icon_value=icon, scale=preview_scale)
            except Exception:  # noqa: BLE001
                pass
            row = layout.row(align=True)
            row.prop(s, "brush_channel", text="")
            row.prop(s, "brush_invert", toggle=True)
            row.operator("hbp.refresh_brushes", text="", icon="FILE_REFRESH")
        else:
            layout.label(text="Load brush images with the folder button", icon="INFO")
    draw_falloff(layout, s)
    layout.prop(s, "angle")
    layout.prop(s, "angle_jitter")
    layout.prop(s, "follow_stroke")


def draw_blur_settings(layout, s):
    layout.prop(s, "blur_all_channels")
    layout.prop(s, "blur_strength", slider=True)
    layout.prop(s, "blur_radius")


def draw_smear_settings(layout, s, channels=True):
    if channels:
        layout.prop(s, "smear_all_channels")
    layout.prop(s, "smear_strength", slider=True)


def draw_tool(layout, s):
    layout.row(align=True).prop(s, "tool", expand=True)


def draw_stroke_settings(layout, s):
    layout.prop(s, "spacing", slider=True)
    layout.prop(s, "use_pressure_opacity")
    layout.prop(s, "use_pressure_size")
    layout.prop(s, "paint_across_seams")


class HBP_PT_brush(bpy.types.Panel):
    bl_label = "Brush"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Terrain Painter"
    bl_parent_id = "HBP_PT_main"

    @classmethod
    def poll(cls, context):
        return context.mode != "EDIT_MESH"

    def draw(self, context):
        draw_brush_settings(self.layout, context.scene.hbp)


class HBP_PT_stroke(bpy.types.Panel):
    bl_label = "Stroke"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Terrain Painter"
    bl_parent_id = "HBP_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, context):
        return context.mode != "EDIT_MESH"

    def draw(self, context):
        draw_stroke_settings(self.layout, context.scene.hbp)


class HBP_PT_blur(bpy.types.Panel):
    bl_label = "Blur (Shift + LMB)"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Terrain Painter"
    bl_parent_id = "HBP_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, context):
        return context.mode != "EDIT_MESH"

    def draw(self, context):
        draw_blur_settings(self.layout, context.scene.hbp)


class HBP_PT_smear(bpy.types.Panel):
    bl_label = "Smear (Alt + LMB)"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Terrain Painter"
    bl_parent_id = "HBP_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, context):
        return context.mode != "EDIT_MESH"

    def draw(self, context):
        draw_smear_settings(self.layout, context.scene.hbp)


class HBP_PT_quick(bpy.types.Panel):
    """Right-click brush menu shown while painting (header-region panels only appear as popups)"""
    bl_label = "Terrain Brush"
    bl_space_type = "VIEW_3D"
    bl_region_type = "HEADER"
    bl_ui_units_x = 13

    def draw(self, context):
        layout = self.layout
        s = context.scene.hbp
        layout.label(text="Terrain Brush", icon="BRUSH_DATA")
        draw_tool(layout, s)
        draw_layers(layout, context)
        layout.prop(s, "opacity", slider=True)
        row = layout.row(align=True)
        row.prop(s, "size_mode", expand=True)
        layout.prop(s, "radius_px" if s.size_mode == "VIEW" else "radius_tex")
        layout.separator()
        draw_brush_settings(layout, s, preview_scale=4.0)
        layout.separator()
        layout.label(text="Blur (Shift + LMB)")
        draw_blur_settings(layout, s)
        layout.separator()
        layout.label(text="Smear (Alt + LMB)")
        draw_smear_settings(layout, s)
        layout.separator()
        layout.label(text="Stroke")
        draw_stroke_settings(layout, s)


class HBP_PT_fill(bpy.types.Panel):
    bl_label = "Fill Faces"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Terrain Painter"
    bl_parent_id = "HBP_PT_main"

    @classmethod
    def poll(cls, context):
        return context.mode == "EDIT_MESH"

    def draw(self, context):
        layout = self.layout
        s = context.scene.hbp
        obj = context.active_object
        h2 = session.h2_blend(obj.active_material) if obj is not None and obj.type == "MESH" else None
        if h2 is not None:
            i = min(int(s.layer), len(h2.levels) - 1)
            layout.label(text="Fills toward %s (alpha %d) at %d%% (set above)" % (
                h2.details[i], h2.levels[i], s.opacity))
        else:
            layout.label(text="Fills with layer %s at %d%% (set above)" % (
                dict((k, n) for k, n, _d in LAYER_ITEMS)[s.layer], s.opacity))
        layout.prop(s, "fill_falloff")
        if s.fill_falloff != "CONSTANT":
            layout.row().prop(s, "fill_width_mode", expand=True)
            if s.fill_width_mode == "FIXED":
                layout.prop(s, "fill_width")
            else:
                layout.prop(s, "fill_hardness", slider=True)
            if s.fill_falloff == "CUSTOM":
                node = session.falloff_curve_node()
                if node is None:
                    layout.operator("hbp.init_falloff_curve", icon="ADD")
                else:
                    layout.label(text="Left = border, right = inside")
                    layout.template_curve_mapping(node, "mapping")
        col = layout.column()
        col.scale_y = 1.3
        col.operator("hbp.fill_faces", icon="SNAP_FACE")


class HBP_PT_detect(bpy.types.Panel):
    bl_label = "Blend Maps"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Terrain Painter"
    bl_parent_id = "HBP_PT_main"

    @classmethod
    def poll(cls, context):
        return context.mode != "EDIT_MESH"

    def draw(self, context):
        layout = self.layout
        s = context.scene.hbp
        layout.prop(s, "keep_backup")
        objs = [o for o in context.selected_objects if o.type == "MESH"]
        if not objs:
            layout.label(text="Select the mesh(es) to paint", icon="ERROR")
            return
        seen = set()
        box = layout.box()
        p = prefs.get(context)      # once per redraw, not per material
        for o in objs[:8]:
            for slot in o.material_slots:
                m = slot.material
                if m is None or m.name in seen:
                    continue
                h2 = session.h2_blend(m) if session.foundry_group(m, "terrain") is None else None
                if session.foundry_group(m, "terrain") is None and h2 is None:
                    if session.unconnected_note(m, "terrain"):   # a terrain material, wired wrong
                        seen.add(m.name)
                        box.column(align=True).label(
                            text="%s (terrain node not connected to the output)" % m.name, icon="UNLINKED")
                    continue                                       # not a terrain material: not listed
                seen.add(m.name)
                r = box.column(align=True)
                img, uv, note = session.find_blend_image(m)
                if img is None:
                    row = r.row(align=True)
                    row.label(text=m.name, icon="MATERIAL")
                    if h2 is not None:
                        r.label(text="   " + note, icon="ERROR")
                    else:
                        _op(row, "hbp.create_blend_map", text="Create", icon="ADD").material = m.name
                    continue
                t = session.targets.get(img.name)
                r.label(text=m.name, icon="MATERIAL")
                if h2 is not None:
                    r.label(text="   Halo 2 %d-detail blend (%s): paints the base map's alpha"
                                 % (len(h2.details), h2.template))
                    if session.h2_default_base(img):
                        r.label(text="   Template default base map: Create Copy to paint it", icon="ERROR")
                rel = toolrun.data_relative(session.image_abspath(img), p.data) if p else None
                if p and rel is None:
                    r.label(text="   Outside the %s data folder" % p.game, icon="ERROR")
                path = os.path.basename(img.filepath) or img.name
                r.label(text="   %s%s" % (path, "  (modified)" if t and t.unsaved else ""), icon="IMAGE_DATA")
                if uv:
                    r.label(text="   UV: %s" % uv)
                if note:
                    r.label(text="   " + note, icon="ERROR")
        if not seen:
            box.label(text="Selected meshes have no terrain materials", icon="INFO")


# ----------------------------------------------------------------------------
# registration
# ----------------------------------------------------------------------------

@persistent
def _on_load(_dummy):
    session.reset()
    prefs.invalidate()
    tagjobs.stop()


water_ui.copy_brush_props(HBP_Settings)
color_ui.copy_brush_props(HBP_Settings)

classes = ((HBP_Settings, water_ui.HWT_Settings, color_ui.HWC_Settings) + operators.classes
           + water_ui.operator_classes + color_ui.operator_classes
           + (HBP_PT_main, HBP_PT_fill, HBP_PT_brush, HBP_PT_blur, HBP_PT_smear, HBP_PT_stroke, HBP_PT_detect,
              HBP_PT_quick)
           + water_ui.panel_classes + color_ui.panel_classes + river_ui.classes + terrain_mat.classes + terrain_edit.classes)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.hbp = PointerProperty(type=HBP_Settings)
    bpy.types.Scene.hwt = PointerProperty(type=water_ui.HWT_Settings)
    bpy.types.Scene.hwc = PointerProperty(type=color_ui.HWC_Settings)
    bpy.types.Image.hwt_file_name = water_ui.IMAGE_NAME_PROP
    river_ui.register()
    overlay.register()
    terrain_mat.register()
    terrain_edit.register()
    foundry_panel.register()
    bpy.app.handlers.load_pre.append(_on_load)
    for h in (bpy.app.handlers.depsgraph_update_post, bpy.app.handlers.undo_post, bpy.app.handlers.redo_post,
              bpy.app.handlers.load_post):
        if session.clear_caches not in h:
            h.append(session.clear_caches)


def unregister():
    if _on_load in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(_on_load)
    for h in (bpy.app.handlers.depsgraph_update_post, bpy.app.handlers.undo_post, bpy.app.handlers.redo_post,
              bpy.app.handlers.load_post):
        if session.clear_caches in h:
            h.remove(session.clear_caches)
    del bpy.types.Scene.hbp
    del bpy.types.Scene.hwt
    del bpy.types.Scene.hwc
    del bpy.types.Image.hwt_file_name
    river_ui.unregister()
    overlay.unregister()
    tagjobs.stop()
    terrain_edit.unregister()
    foundry_panel.unregister()
    terrain_mat.unregister()
    toolrun.stop_timer()
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
    session.reset()
