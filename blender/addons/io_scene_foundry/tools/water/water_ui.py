"""Water tool: settings, operators and the 'Water' sidebar tab."""

import os
import time

import bpy
from bpy.props import (BoolProperty, EnumProperty, FloatProperty, IntProperty,
                       PointerProperty, StringProperty)

from ..texture_paint import pathchoice, prefs, session, toolrun
from . import water

CHANNEL_ITEMS = [
    ("0", "Displace", "Red: wave displacement"),
    ("1", "Chop", "Green: wave choppiness"),
    ("2", "Foam", "Blue: foam"),
    ("3", "Opacity", "Alpha: bank alpha (water opacity)"),
]

# brush/blur/stroke properties are copied from the blend painter's settings at registration
BRUSH_KEYS = ("size_mode", "radius_px", "radius_tex", "brush_shape", "falloff", "hardness", "brush_image",
              "brush_channel", "brush_invert", "angle", "angle_jitter", "follow_stroke", "spacing",
              "use_pressure_opacity", "use_pressure_size", "paint_across_seams", "blur_all_channels", "blur_strength", "blur_radius",
              "tool", "smear_strength", "smear_all_channels")

DIST = dict(subtype="DISTANCE", unit="LENGTH")
FLOW_AXIS_ITEMS = [("U", "+X", "Water flows along +X, banks along Y"),
                   ("V", "+Y", "Water flows along +Y, banks along X")]
SHAPE_SIZES = (256, 512, 1024, 2048, 4096)


class HWT_Settings(bpy.types.PropertyGroup):
    # ---- painting
    layer: EnumProperty(name="Channel", items=CHANNEL_ITEMS, default="0",
                        description="Global shape channel to paint (keys 1-4 while painting)")
    paint_value: IntProperty(name="Value", default=100, min=0, max=100, subtype="PERCENTAGE",
                             description="Value the brush paints toward (0% = none, 100% = full)")
    opacity: IntProperty(name="Strength", default=50, min=0, max=100, subtype="PERCENTAGE",
                         description="How far each stroke moves the channel toward Value")
    show_mask_overlay: BoolProperty(name="Show Marked Faces", default=True,
                                    description="In Edit Mode, tint faces marked for UV0 straightening "
                                                "red")
    keep_backup: BoolProperty(name="Backup Original", default=True,
                              description="Before the first save, copy the original .tif to "
                                          "<name>_original_backup.tif (never overwritten)")
    uncompressed: BoolProperty(
        name="Uncompressed Bitmap", default=False,
        description="Export the global shape as uncompressed 24-bit color + 8-bit alpha instead of "
                    "DXT5, so the channels don't bleed into each other. 4x the size")

    # ---- scene analysis
    interaction_collection: PointerProperty(
        name="Interacts With", type=bpy.types.Collection,
        description="Geometry the water is measured against (terrain, rocks, banks). Empty: every "
                    "visible mesh near the water")
    probe_height: FloatProperty(name="Bank Probe Height", default=1.0, min=0.0, **DIST,
                                description="Depth rays start this far above the water, so banks just "
                                            "above the surface count as zero depth. Keep it below "
                                            "bridges and overhangs")
    vertical_weight: FloatProperty(name="Shoreline Focus", default=4.0, min=1.0, max=20.0,
                                   description="How much more vertical distance counts than horizontal "
                                               "when finding the nearest obstacle. Higher keeps foam "
                                               "and chop on banks and rocks at the surface, not over "
                                               "shallow beds")
    max_depth: FloatProperty(name="Max Depth", default=30.0, min=0.01, **DIST,
                             description="Depth limit; also the depth wherever nothing is found below "
                                         "the water")

    # ---- UV setup
    uv0_tile_size: FloatProperty(name="UV0 Tile Size", default=10.0, min=0.001, **DIST,
                                 description="World size of one UV0 tile when straightening, or when "
                                             "the mesh has no UV0")
    uv0_straighten: EnumProperty(name="Straighten UV0", default="AUTO", items=[
        ("OFF", "Off", "Leave UVs as-is"),
        ("AUTO", "Auto", "Straighten UVs along the chosen flow direction"),
        ("MARKED", "Marked", "Straighten UVs along the chosen flow direction"),
        ("ALL", "All", "Straighten UVs along the chosen flow direction"),
    ], description="Auto: marked faces if any are marked in Edit Mode, otherwise the whole mesh. "
                   "Marked: only marked faces. All: every river-shaped part. Lake-shaped parts are left "
                   "as they are")
    uv0_flow_axis: EnumProperty(name="Flow Along", default="U", items=FLOW_AXIS_ITEMS)
    uv0_flow_axis_h4: EnumProperty(name="Flow Along", default="V", items=FLOW_AXIS_ITEMS,
                                   description="Halo 4 projects: the UV0 direction the water flows in. +Y "
                                               "matches Bungie's rivers and the material's UV edge fades")
    uv0_edge_fade: BoolProperty(name="Edge Fade UVs", default=False,
                                description="Fit UV0 X to 0-1 from bank to bank (0.5 in the middle), so the "
                                            "material's UV edge / refraction fade fades the water at the banks. "
                                            "Set its edge_fade_start_u / edge_fade_end_u between 0 and 1 (e.g. "
                                            "0.6 and 1.0). UV0 Tile Size then only sets the length along Y")
    uv0_horizon: BoolProperty(name="Horizon Fade UVs", default=False,
                              description="Lakes and oceans: replace UV0 with a top-down layout whose X is 0.5 "
                                          "at the centre, so the material's UV edge fade fades the water out "
                                          "toward the horizon along X (like Bungie's ca_gore water). It fades "
                                          "fully at edge_fade_end_u x UV0 Tile Size / 2 from the centre")
    uv0_horizon_center: EnumProperty(name="Centre", default="SELECTION", items=[
        ("SELECTION", "Selection", "Centre of the selected water meshes"),
        ("CURSOR", "3D Cursor", "The 3D cursor: put it in the middle of the play area"),
    ], description="Where UV0 X is 0.5, the point the horizon fade is measured from")
    uv0_flip: BoolProperty(name="Reverse Flow", default=False,
                           description="Flip the flow direction. Straightening runs downstream by "
                                       "default (toward the lower end of the water); with Straighten "
                                       "Off, it means the existing UV0 flows toward -X/-Y")
    uv1_displacement: FloatProperty(name="Displacement (UV1 X)", default=300.0, min=0.0, soft_max=2000.0,
                                    description="Wave displacement scale written to UV1 X (JMS units)")
    uv1_reduce_shallow: BoolProperty(name="Calm Shallow Water", default=False,
                                     description="Fade UV1 X down to 0 where the water is shallow")
    uv1_shallow_depth: FloatProperty(name="Full Waves Depth", default=1.5, min=0.001, **DIST,
                                     description="Depth at which UV1 X reaches the full Displacement")
    uv1_depth_scale: FloatProperty(name="Depth Scale (UV1 Y)", default=1.0, min=0.0, soft_max=10.0,
                                   description="Multiplier on the measured depth written to UV1 Y. "
                                               "Higher makes water turn opaque closer to the bank "
                                               "(bankalpha: depth)")
    shape_uv_keep: BoolProperty(name="Keep Existing If Inside 0-1", default=True,
                                description="Don't re-project global shape UVs that already fit inside "
                                            "0-1")
    shape_uv_shared: BoolProperty(name="Shared Space for Selection", default=True,
                                  description="Project all selected water meshes into one 0-1 space so "
                                              "they can share one texture without overlapping")
    shape_uv_margin: FloatProperty(name="Margin", default=0.01, min=0.0, max=0.25, subtype="FACTOR",
                                   description="Empty border kept around the global shape UVs")

    # ---- Halo 4 wave intensity (vertex color red)
    wi_strength: FloatProperty(name="Strength", default=1.0, min=0.0, max=1.0, subtype="FACTOR",
                               description="Wave intensity in deep open water (red 0 = full waves, 1 = calm)")
    wi_full_depth: FloatProperty(name="Full Depth", default=0.3, min=0.001, **DIST,
                                 description="Depth at which the waves reach full intensity; shallower water "
                                             "and banks are calmer")
    wi_calm: FloatProperty(name="Obstacle Calm", default=0.5, min=0.0, max=1.0, subtype="FACTOR",
                           description="How much the waves calm right next to rocks and banks")
    wi_calm_width: FloatProperty(name="Calm Width", default=1.0, min=0.0, **DIST,
                                 description="Distance from rocks and banks over which the waves recover")
    wi_start: FloatProperty(name="Start Multiplier", default=0.0, min=0.0, max=1.0, subtype="FACTOR",
                            description="Pushes the waves toward full intensity at the river's upstream "
                                        "start, fading out over Start Length. Needs a flow direction "
                                        "(Flow Influence above 0)")
    wi_start_length: FloatProperty(name="Start Length", default=20.0, min=0.001, **DIST,
                                   description="How far down the river the Start Multiplier reaches")

    # ---- generation
    resolution: EnumProperty(name="Width", default="512", items=prefs.width_items(SHAPE_SIZES))
    resolution_y: EnumProperty(name="Height", default="SAME", items=prefs.height_items(SHAPE_SIZES))
    analysis_budget: IntProperty(name="Analysis Samples", default=262144, min=4096, max=4194304,
                                 description="Most texels measured against the scene. Larger textures "
                                             "are measured at a lower resolution and upscaled")
    disp_strength: FloatProperty(name="Displacement Strength", default=1.0, min=0.0, max=1.0, subtype="FACTOR",
                                 description="Displacement (red) in open water")
    disp_full_depth: FloatProperty(name="Full Depth", default=1.5, min=0.001, **DIST,
                                   description="Depth at which displacement reaches full strength")
    disp_calm: FloatProperty(name="Calm Near Obstacles", default=0.5, min=0.0, max=1.0, subtype="FACTOR",
                             description="How much displacement drops right next to rocks and banks")
    calm_width: FloatProperty(name="Calm Width", default=1.0, min=0.0, **DIST,
                              description="Distance from rocks and banks over which displacement "
                                          "recovers")
    disp_start: FloatProperty(name="Start Multiplier", default=0.0, min=0.0, max=1.0, subtype="FACTOR",
                              description="Pushes displacement toward full at the river's upstream "
                                          "start, fading out over Start Length. Needs a flow direction "
                                          "(Flow Influence above 0)")
    disp_start_length: FloatProperty(name="Start Length", default=20.0, min=0.001, **DIST,
                                     description="Distance down the river over which the displacement "
                                                 "boost fades out")
    chop_base: FloatProperty(name="Choppiness Base", default=0.5, min=0.0, max=1.0, subtype="FACTOR",
                             description="Choppiness (green) in open water")
    chop_boost: FloatProperty(name="Choppiness Boost", default=0.5, min=0.0, max=1.0, subtype="FACTOR",
                              description="Extra choppiness next to rocks and banks, and where the flow "
                                          "runs into them")
    chop_start: FloatProperty(name="Start Multiplier", default=0.0, min=0.0, max=1.0, subtype="FACTOR",
                              description="Pushes choppiness toward full at the river's upstream start, "
                                          "fading out over Start Length. Needs a flow direction (Flow "
                                          "Influence above 0)")
    chop_start_length: FloatProperty(name="Start Length", default=20.0, min=0.001, **DIST,
                                     description="Distance down the river over which the choppiness "
                                                 "boost fades out")
    foam_opacity: FloatProperty(name="Foam Opacity", default=1.0, min=0.0, max=1.0, subtype="FACTOR",
                                description="Foam (blue) at its strongest, next to rocks and banks")
    foam_strength: FloatProperty(name="Foam Strength", default=1.5, min=0.0, soft_max=4.0,
                                 description="Multiplies the whole foam channel (clamped to white). "
                                             "Foam reads weaker in game than in Blender, so above 1 is "
                                             "usual")
    foam_width: FloatProperty(name="Foam Width", default=2.0, min=0.0, **DIST,
                              description="How far foam reaches out from rocks and banks")
    foam_bank_fade: FloatProperty(name="Bankalpha Influence Fade", default=0.0, min=0.0, max=1.0,
                                  subtype="FACTOR",
                                  description="How much foam fades out along with the bank alpha. 0: "
                                              "not at all, 1: foam is multiplied by the bank alpha")
    foam_breakup: FloatProperty(name="Foam Breakup", default=0.5, min=0.0, max=1.0, subtype="FACTOR",
                                description="Break the foam into patches with noise")
    foam_breakup_scale: FloatProperty(name="Breakup Size", default=4.0, min=0.01, **DIST,
                                      description="Size of the foam patches")
    foam_shallow: FloatProperty(name="Shallow Foam", default=0.3, min=0.0, max=1.0, subtype="FACTOR",
                                description="Foam over very shallow water, even away from rocks and "
                                            "banks")
    foam_shallow_depth: FloatProperty(name="Shallow Depth", default=0.3, min=0.0, **DIST,
                                      description="Water shallower than this counts as shallow for "
                                                  "Shallow foam")
    opacity_target: EnumProperty(name="Bank Alpha In", default="TAG", items=[
        ("TAG", "Use Tag Setting", "Follow the shader_water tag's bankalpha option: paint = water color alpha, "
                                   "from_shape_texture_alpha = global shape alpha, depth or none = both alphas "
                                   "filled white"),
        ("SHAPE", "Global Shape Alpha", "Bank alpha goes in the global shape's alpha; the water color's alpha is "
                                        "filled white"),
        ("COLOR", "Water Color Alpha", "Bank alpha goes in the water color's alpha; the global shape's alpha is "
                                       "filled white"),
    ], description="Which texture's alpha receives the generated bank alpha")
    opacity_level: FloatProperty(name="Water Opacity", default=1.0, min=0.0, max=1.0, subtype="FACTOR",
                                 description="Bank alpha in deep water")
    opacity_shore_fade: FloatProperty(name="Shore Fade", default=1.0, min=0.0, max=1.0, subtype="FACTOR",
                                      description="How transparent the water gets at the bank. 1: fully "
                                                  "clear at the edge")
    opacity_full_depth: FloatProperty(name="Opaque Depth", default=2.0, min=0.001, **DIST,
                                      description="Depth at which the water reaches full bank alpha")
    flow_influence: FloatProperty(
        name="Flow Influence", default=1.0, min=0.0, max=1.0, subtype="FACTOR",
        description="How much the river flow (from UV0) adds foam and chop where it runs into rocks and "
                    "banks. 0: still water, and the start multipliers turn off")
    gen_r: BoolProperty(name="Displacement (Red)", default=True,
                        description="Generate the displacement (red) channel. Off: Generate leaves it "
                                    "unchanged")
    gen_g: BoolProperty(name="Choppiness (Green)", default=True,
                        description="Generate the choppiness (green) channel. Off: Generate leaves it "
                                    "unchanged")
    gen_b: BoolProperty(name="Foam (Blue)", default=True,
                        description="Generate the foam (blue) channel. Off: Generate leaves it "
                                    "unchanged")
    gen_a: BoolProperty(name="Bank Alpha", default=True,
                        description="Generate the bank alpha. Off: Generate leaves both textures' alpha "
                                    "unchanged")
    preserve_strokes: BoolProperty(
        name="Preserve Painted Strokes", default=True,
        description="Lay strokes painted by hand back over each newly generated texture. Off: Generate "
                    "replaces everything and forgets the strokes")
    smooth_radius: IntProperty(name="Smoothing", default=2, min=0, max=32, subtype="PIXEL",
                               description="Blur the generated texture by this many texels")
    noise_seed: IntProperty(name="Seed", default=0, min=0, description="Seed for the foam breakup noise")

    # ---- physics volumes
    phys_flow: EnumProperty(name="Flow", default="AUTO", items=[
        ("AUTO", "From UV0 Setup", "The UV setup's Flow Along / Reverse Flow; rivers made from curves always "
                                   "flow along +X"),
        ("+U", "+X", "Water flows toward increasing UV0 X"),
        ("-U", "-X", "Water flows toward decreasing UV0 X"),
        ("+V", "+Y", "Water flows toward increasing UV0 Y"),
        ("-V", "-Y", "Water flows toward decreasing UV0 Y"),
    ])
    phys_current: BoolProperty(name="Unmarked Faces Flow", default=True,
                               description="Unmarked faces get a current along the flow. Off: unmarked "
                                           "faces are still water")
    phys_max_volumes: IntProperty(name="Max Volumes", default=16, min=1, soft_max=64,
                                  description="Most volumes per water mesh. The fewest that fit are "
                                              "used, merging further if needed. Overlapping volumes "
                                              "cost performance, so keep it low")
    phys_max_turn: FloatProperty(name="Max Turn per Volume", default=0.5235988, min=0.0349, max=1.5708,
                                 subtype="ANGLE",
                                 description="How far the flow may turn inside one volume (each volume "
                                             "pushes in one direction). Higher: fewer volumes on bends")
    phys_max_false: FloatProperty(name="Max Dry Land", default=0.1, min=0.0, max=1.0, subtype="FACTOR",
                                  description="Share of a volume's footprint that may be dry land or "
                                              "much lower water, which the game would treat as "
                                              "underwater. Higher: fewer, looser volumes")
    phys_velocity: FloatProperty(name="Flow Velocity", default=1.0, min=0.0, max=6.0, subtype="FACTOR",
                                 description="Reach: flow velocity of every volume (Foundry's Water "
                                             "Volume Flow Velocity). Not used by H3/ODST")
    phys_slope_current: BoolProperty(name="Tilt Current Down Drops", default=True,
                                     description="H3/ODST: tilt the current down the slope where the "
                                                 "water drops steeply along the flow")
    phys_slope_min: FloatProperty(name="Drop Steeper Than", default=0.0872665, min=0.0, max=1.4, subtype="ANGLE",
                                  description="Water sloping more than this along the flow counts as a "
                                              "drop")
    phys_length: FloatProperty(name="Fixed Length", default=0.0, min=0.0, **DIST,
                               description="0: automatic, as few volumes as fit. Otherwise each volume "
                                           "is about this long (still at most Max Volumes)")
    phys_bank: FloatProperty(name="Into Banks", default=2.0, min=0.0, **DIST,
                             description="How far volumes reach past the water's edge into the banks, "
                                         "so they meet the terrain with no gap")
    phys_overlap: FloatProperty(name="Overlap", default=1.0, min=0.0, **DIST,
                                description="Extra length at each end so neighbouring volumes overlap "
                                            "(bends add more)")
    phys_max_gap: FloatProperty(name="Max Above Water", default=0.5, min=0.01, **DIST,
                                description="Over a drop, a volume's top (which must stay convex) sits "
                                            "above the lower water; where it would be higher than this, "
                                            "the volume is split")
    phys_top: FloatProperty(name="Above Surface", default=0.01, min=-1.0, soft_max=1.0, **DIST,
                            description="Height of the volume's top above the water surface")
    phys_bed: FloatProperty(name="Below Terrain", default=1.0, min=0.0, **DIST,
                            description="How far the volume's bottom goes below the lowest terrain "
                                        "under it")
    phys_depth: FloatProperty(name="Depth Without Terrain", default=10.0, min=0.01, **DIST,
                              description="Where no terrain is found under a volume, its bottom is this "
                                          "far below the water")
    show_physics_marks: BoolProperty(name="Show Flow Marks", default=True,
                                     description="In Edit Mode, tint faces marked as flow (green), "
                                                 "still (blue) or no physics (orange)")
    phys_wire: BoolProperty(name="Show as Wire", default=False,
                            description="Show the volumes as wireframes so the water stays visible")


# ----------------------------------------------------------------------------
# operators
# ----------------------------------------------------------------------------

def _game(context):
    p = prefs.get(context)
    return p.game if p else "H3EK"


def _check(op, context):
    if _game(context) not in water.ALL_GAMES:
        op.report({"ERROR"}, "The water tool supports H3EK, ODSTEK, HREK and H4EK")
        return None
    if context.mode != "OBJECT":
        op.report({"ERROR"}, "Switch to Object Mode first")
        return None
    objs = water.water_objects(context)
    if not objs:
        op.report({"ERROR"}, "Select one or more water surface meshes (water shader or Foundry water surface)")
        return None
    return objs


def draw_uv_settings(layout, context):
    """The UV setup options, shown in Setup Water UVs' popup."""
    s = context.scene.hwt
    game = _game(context)
    if water.vertex_game(game):
        layout.label(text="Halo 4: UV0 only (wave intensity is a vertex color)")
    elif game == "HREK":
        layout.label(text="Reach: UV0 visual, UV1 global shape (0-1)")
    else:
        layout.label(text="UV0 visual · UV1 disp./depth · UV2 · UV3 shape")
        col = layout.column(align=True)
        col.prop(s, "uv1_displacement")
        col.prop(s, "uv1_depth_scale")
        col.prop(s, "uv1_reduce_shallow")
        if s.uv1_reduce_shallow:
            col.prop(s, "uv1_shallow_depth")
        # depth measurement (UV1 Y); Reach doesn't store depth in its UVs
        col = layout.column(align=True)
        col.label(text="Depth measurement", icon="MOD_DISPLACE")
        col.prop(s, "interaction_collection")
        col.prop(s, "probe_height")
        col.prop(s, "max_depth")
    box = layout.box()
    box.label(text="UV0: river flow", icon="FORCE_WIND")
    horizon = water.vertex_game(game) and s.uv0_horizon
    if water.vertex_game(game):
        row = box.row(align=True)
        row.prop(s, "uv0_horizon")
        sub = row.row(align=True)
        sub.active = s.uv0_horizon
        sub.prop(s, "uv0_horizon_center", text="")
    row = box.row()
    row.active = not horizon
    row.prop(s, "uv0_straighten", expand=True)
    box.prop(s, "uv0_tile_size")
    h4 = water.vertex_game(game)
    row = box.row(align=True)
    row.prop(s, "uv0_flow_axis_h4" if h4 else "uv0_flow_axis", expand=True)
    box.prop(s, "uv0_flip")
    if h4:
        sub = box.row()
        sub.active = s.uv0_flow_axis_h4 == "V" and s.uv0_straighten != "OFF" and not horizon
        sub.prop(s, "uv0_edge_fade")
    box.prop(s, "flow_influence", slider=True)
    if s.uv0_straighten != "OFF":
        box.label(text="Mark faces in Edit Mode to limit it", icon="INFO")
    else:
        box.label(text="Flow Along / Reverse describe the existing UV0", icon="INFO")
    if water.vertex_game(game):
        return
    col = layout.column(align=True)
    col.label(text="Global shape UVs (top-down 0-1)")
    col.prop(s, "shape_uv_keep")
    col.prop(s, "shape_uv_shared")
    col.prop(s, "shape_uv_margin", slider=True)


class HWT_OT_setup_uvs(bpy.types.Operator):
    """Create and fill the UV maps the selected water meshes need: UV0 flow, depth and displacement (H3/ODST), and the global shape UVs"""
    bl_idname = "hwt.setup_uvs"
    bl_label = "Setup Water UVs"
    bl_options = {"REGISTER", "UNDO"}

    def invoke(self, context, event):
        if _check(self, context) is None:
            return {"CANCELLED"}
        return context.window_manager.invoke_props_dialog(self, width=340, title="Setup Water UVs",
                                                          confirm_text="Setup UVs")

    def draw(self, context):
        draw_uv_settings(self.layout, context)

    def execute(self, context):
        objs = _check(self, context)
        if objs is None:
            return {"CANCELLED"}
        s = context.scene.hwt
        t0 = time.time()
        # Reach and Halo 4 store no depth in their UVs, so they need no depth measurement
        uv_depth = _game(context) not in ("HREK",) + water.VERTEX_GAMES
        inter = water.Interaction(context, s, objs if uv_depth else [])
        notes = water.setup_uvs(context, s, _game(context), objs, inter)
        for n in notes:
            self.report({"INFO"}, n)
        if inter.bvh is None and uv_depth:
            self.report({"WARNING"}, "No geometry found near the water: depth set to Max Depth everywhere")
        if not uv_depth:
            self.report({"INFO"}, "Set up UVs on %d water mesh(es) (%.1fs)" % (len(objs), time.time() - t0))
        else:
            self.report({"INFO"}, "Set up UVs on %d water mesh(es) using %d nearby object(s), %d tris (%.1fs)" % (
                len(objs), inter.object_count, inter.tri_count, time.time() - t0))
        return {"FINISHED"}


class HWT_OT_generate(bpy.types.Operator):
    """Generate the global shape from the geometry around the water: depth, banks, rocks and flow"""
    bl_idname = "hwt.generate"
    bl_label = "Generate Global Shape"

    def invoke(self, context, event):
        from ..texture_paint.operators import prompt_missing
        if not session.modal_running and prompt_missing(self, context, "WATER"):
            return {"CANCELLED"}
        return self.execute(context)

    def execute(self, context):
        objs = _check(self, context)
        if objs is None:
            return {"CANCELLED"}
        if water.vertex_game(_game(context)):
            self.report({"ERROR"}, "Halo 4 water has no global shape: use Generate Wave Intensity")
            return {"CANCELLED"}
        if not generated_channels(context.scene.hwt):
            self.report({"ERROR"}, "All channels are turned off: turn on at least one to generate")
            return {"CANCELLED"}
        if session.modal_running:
            self.report({"ERROR"}, "Stop painting first")
            return {"CANCELLED"}
        s = context.scene.hwt
        t0 = time.time()
        wm = context.window_manager
        wm.progress_begin(0, 1)
        try:
            inter = water.Interaction(context, s, objs)
            done, notes = water.generate_shape(context, s, _game(context), objs, inter)
        finally:
            wm.progress_end()
        for n in notes:
            self.report({"WARNING"}, n)
        if not done:
            self.report({"ERROR"}, "Nothing generated")
            return {"CANCELLED"}
        session.redraw_views()
        self.report({"INFO"}, "Generated %s from %d object(s) in %.1fs (undo with the panel's Undo)" % (
            ", ".join(done), inter.object_count, time.time() - t0))
        return {"FINISHED"}


class HWT_OT_generate_intensity(bpy.types.Operator):
    """Write the wave intensity of the selected Halo 4 water into its vertex color red, from the depth, banks, rocks and flow around it"""
    bl_idname = "hwt.generate_intensity"
    bl_label = "Generate Wave Intensity"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        objs = _check(self, context)
        if objs is None:
            return {"CANCELLED"}
        s = context.scene.hwt
        t0 = time.time()
        inter = water.Interaction(context, s, objs)
        done, notes = water.generate_intensity(context, s, objs, inter)
        for n in notes:
            self.report({"WARNING"}, n)
        if not done:
            self.report({"ERROR"}, "Nothing generated")
            return {"CANCELLED"}
        if inter.bvh is None:
            self.report({"WARNING"}, "No geometry found near the water: full waves everywhere")
        self.report({"INFO"}, "Wave intensity for %s from %d object(s) in %.1fs" % (
            ", ".join(done), inter.object_count, time.time() - t0))
        return {"FINISHED"}


def _brush_color_targets(context):
    """Where Vertex Paint's brush color lives (unified settings or the brush), newest Blender first."""
    ts = context.tool_settings
    vp = getattr(ts, "vertex_paint", None)
    out = []
    for ups in (getattr(vp, "unified_paint_settings", None), getattr(ts, "unified_paint_settings", None)):
        if ups is not None and getattr(ups, "use_unified_color", False):
            out.append(ups)
    brush = getattr(vp, "brush", None)
    if brush is not None:
        out.append(brush)
    return out


class HWT_OT_paint_intensity(bpy.types.Operator):
    """Paint the wave intensity vertex color in Vertex Paint mode"""
    bl_idname = "hwt.paint_intensity"
    bl_label = "Paint Wave Intensity"
    bl_options = {"REGISTER", "UNDO"}

    color: EnumProperty(items=[("NONE", "Keep Brush Color", ""),
                               ("CALM", "Calm", "Paint red: calm water (banks, still pools)"),
                               ("WAVES", "Full Waves", "Paint black: full waves")],
                        default="NONE", options={"SKIP_SAVE"})

    @classmethod
    def description(cls, context, props):
        if props.color == "CALM":
            return "Set the brush to red: calm water (banks, still pools)"
        if props.color == "WAVES":
            return "Set the brush to black: full waves"
        return ("Paint the selected Halo 4 water's wave intensity in Vertex Paint mode: "
                "red calms the water, black gives full waves")

    @classmethod
    def poll(cls, context):
        return water.is_water_object(context.active_object)

    def execute(self, context):
        ob = context.active_object
        _attr, notes = water.intensity_attribute(ob.data)
        for n in notes:
            self.report({"WARNING"}, n)
        if context.mode != "PAINT_VERTEX":
            if context.mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")
            ob.select_set(True)
            bpy.ops.object.mode_set(mode="VERTEX_PAINT")
            _show_intensity(context)
        if self.color != "NONE":
            rgb = (1.0, 0.0, 0.0) if self.color == "CALM" else (0.0, 0.0, 0.0)
            ok = False
            for target in _brush_color_targets(context):
                try:
                    target.color = rgb
                    ok = True
                    break
                except Exception:  # noqa: BLE001
                    continue
            if not ok:
                self.report({"WARNING"}, "Couldn't set the brush color: set it to %s yourself" % (
                    "red" if self.color == "CALM" else "black"))
        return {"FINISHED"}


_saved_shading = {}   # 3D view area pointer -> (shading type, solid color type), restored by Done Painting


def _view3d_spaces(context):
    for window in context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == "VIEW_3D":
                yield area, area.spaces.active


def _show_intensity(context):
    """Solid shading coloured by the active color attribute, remembering each 3D view's shading."""
    _saved_shading.clear()
    for area, space in _view3d_spaces(context):
        shading = space.shading
        _saved_shading[area.as_pointer()] = (shading.type, shading.color_type)
        try:
            shading.type = "SOLID"
            shading.color_type = "VERTEX"   # "Attribute" in the UI
        except Exception:  # noqa: BLE001
            pass
        area.tag_redraw()


def _restore_shading(context):
    for area, space in _view3d_spaces(context):
        saved = _saved_shading.get(area.as_pointer())
        if saved is None:
            continue
        try:
            space.shading.color_type = saved[1]
            space.shading.type = saved[0]
        except Exception:  # noqa: BLE001
            pass
        area.tag_redraw()
    _saved_shading.clear()


class HWT_OT_paint_intensity_done(bpy.types.Operator):
    """Leave Vertex Paint and put the viewport shading back the way it was"""
    bl_idname = "hwt.paint_intensity_done"
    bl_label = "Done Painting"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        _restore_shading(context)
        return {"FINISHED"}


def _safe_name(name):
    keep = "".join(c if c.isalnum() or c in "_-" else "_" for c in name.lower())
    return keep.strip("_") or "water"


CHANNEL_NAMES = {"gen_r": "Displacement (Red)", "gen_g": "Choppiness (Green)", "gen_b": "Foam (Blue)",
                 "gen_a": "Bank Alpha"}


def _channel_header(box, s, key, icon):
    row = box.row(align=True)
    row.prop(s, key, text="")
    row.label(text=CHANNEL_NAMES[key], icon=icon)


def _channel_box(parent, s, key, icon, align=True):
    """One channel's box (toggle + name), returning the column for its settings."""
    box = parent.box()
    _channel_header(box, s, key, icon)
    col = box.column(align=align)
    col.active = getattr(s, key)
    return col


def generated_channels(s):
    """Channels Generate writes, from the per-channel toggles (0 R, 1 G, 2 B, 3 A)."""
    return [c for c, k in enumerate(("gen_r", "gen_g", "gen_b", "gen_a")) if getattr(s, k, True)]


def _stroke_targets(context):
    """Loaded water textures of the selected water objects that have recorded hand-painted strokes."""
    out = []
    seen = set()
    for ob in getattr(context, "selected_objects", None) or ():
        for slot in getattr(ob, "material_slots", ()):
            m = slot.material
            if m is None or m.name in seen:
                continue
            seen.add(m.name)
            for img in (water.find_global_shape(m)[0], water.find_watercolor(m)[0]):
                t = session.targets.get(img.name) if img is not None else None
                if t is not None and session.has_manual(t):
                    out.append(t)
    return out


class HWT_OT_clear_strokes(bpy.types.Operator):
    """Forget the record of hand-painted strokes on the selected water's textures, so the next Generate replaces them. The pixels stay until then"""
    bl_idname = "hwt.clear_strokes"
    bl_label = "Forget Painted Strokes"

    def execute(self, context):
        ts = _stroke_targets(context)
        if not ts:
            self.report({"INFO"}, "No painted strokes recorded")
            return {"CANCELLED"}
        names = []
        for t in ts:
            aux = session.clear_manual(t)
            if aux:
                empty = t.buf[0:0, 0:0].copy()
                t.history.undo.append((0, 0, 0, 0, empty, empty.copy(), aux))
                names.append(t.image_name)
                if not t.unsaved and t.image is not None:   # keep the saved record in step
                    session.store_manual(t.image, t.manual)
        session.record_stroke(names)
        self.report({"INFO"}, "Forgot painted strokes on %s" % ", ".join(names))
        return {"FINISHED"}


class HWT_OT_create_shape(pathchoice.PathChoice, bpy.types.Operator):
    """Create a global shape .tif for this water material and wire it into the water shader"""
    bl_idname = "hwt.create_shape"
    bl_label = "Create Global Shape Texture"
    bl_options = {"REGISTER"}

    material: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    filepath: StringProperty(subtype="FILE_PATH", options={"SKIP_SAVE"})
    filter_glob: StringProperty(default="*.tif;*.tiff", options={"HIDDEN"})
    check_existing: BoolProperty(default=True, options={"HIDDEN"})
    resolution: EnumProperty(name="Width", default="512", items=prefs.width_items(SHAPE_SIZES))
    resolution_y: EnumProperty(name="Height", default="SAME", items=prefs.height_items(SHAPE_SIZES))

    def invoke(self, context, event):
        mat = bpy.data.materials.get(self.material)
        if mat is None:
            self.report({"ERROR"}, "Material not found")
            return {"CANCELLED"}
        if not self.browse:
            self.resolution = context.scene.hwt.resolution
            self.resolution_y = context.scene.hwt.resolution_y
        folder = texture_folder(context, mat)
        return self.start(context, os.path.join(folder, _safe_name(mat.name) + "_global_shape.tif"))

    def draw(self, context):
        layout = self.layout
        if not self.browse:
            self.draw_path(layout, context)
        prefs.draw_size(layout, self)
        layout.label(text="Starts neutral: full waves, no foam, opaque")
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
        game = _game(context)
        shape_name = None
        obj = context.active_object
        if obj is not None and obj.type == "MESH":
            idx = water.layout(game)["shape"] if game in water.WATER_GAMES else None
            if idx is not None and idx < len(obj.data.uv_layers):
                shape_name = obj.data.uv_layers[idx].name
        size = prefs.texture_size(self.resolution, self.resolution_y)
        img, linked = water.create_shape_image(mat, path, size, (255, 255, 0, 255), shape_name)
        session.redraw_views()
        msg = "Created %s" % os.path.basename(path)
        msg += " and connected it to the water shader" if linked else " (connect the 'Global Shape' node yourself)"
        if shape_name is None:
            msg += "; run Setup Water UVs so it has UVs to use"
        self.report({"INFO"}, msg)
        p = prefs.get(context)
        if p and toolrun.data_relative(path, p.data) is None:
            self.report({"WARNING"}, "It is outside the %s data folder, so Tool can't import it" % p.game)
        return {"FINISHED"}


class HWT_OT_straighten_mask(bpy.types.Operator):
    """Mark or unmark the selected faces for UV0 straightening"""
    bl_idname = "hwt.straighten_mask"
    bl_label = "UV0 Straighten Mask"
    bl_options = {"REGISTER", "UNDO"}

    action: EnumProperty(items=[
        ("MARK", "Mark Selected", "Straighten UV0 on the selected faces"),
        ("CLEAR", "Unmark Selected", "Don't straighten UV0 on the selected faces"),
        ("SELECT", "Select Marked", "Select the faces marked for straightening"),
        ("CLEAR_ALL", "Clear All", "Remove every mark on the mesh"),
    ], options={"SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return context.mode == "EDIT_MESH"

    def execute(self, context):
        import bmesh
        total = 0
        for obj in context.objects_in_mode_unique_data:
            if obj.type != "MESH":
                continue
            me = obj.data
            bm = bmesh.from_edit_mesh(me)
            lay = bm.faces.layers.int.get(water.MASK_ATTR) or bm.faces.layers.int.new(water.MASK_ATTR)
            if self.action == "SELECT":
                for f in bm.faces:
                    f.select_set(False)
            for f in bm.faces:
                if self.action == "MARK" and f.select:
                    f[lay] = 1
                    total += 1
                elif self.action == "CLEAR" and f.select:
                    f[lay] = 0
                    total += 1
                elif self.action == "CLEAR_ALL":
                    f[lay] = 0
                elif self.action == "SELECT" and f[lay]:
                    f.select_set(True)
                    total += 1
            bm.select_flush_mode()
            bmesh.update_edit_mesh(me)
        from ..texture_paint import overlay
        overlay._version[0] += 1   # marks changed: rebuild the red overlay
        verb = {"MARK": "Marked", "CLEAR": "Unmarked", "SELECT": "Selected", "CLEAR_ALL": "Cleared marks on"}[self.action]
        self.report({"INFO"}, "%s %s face(s)" % (verb, total if self.action != "CLEAR_ALL" else "all"))
        return {"FINISHED"}


def _volume_source(context):
    """The water surface an auto-generated physics volume (the active object) was made from, or None."""
    from . import physics
    ob = getattr(context, "object", None)
    src = physics.volume_source(ob) if callable(getattr(ob, "get", None)) else None
    return src if src is not None and src.name in context.view_layer.objects else None


class HWT_OT_select_water(bpy.types.Operator):
    """Select the water surface the active physics volume was generated from, or every water surface in the scene"""
    bl_idname = "hwt.select_water"
    bl_label = "Select Water Surfaces"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT"

    @classmethod
    def description(cls, context, props):
        if _volume_source(context) is not None:
            return "Select the water surface this physics volume was generated from"
        return "Select every water surface mesh in the scene"

    def execute(self, context):
        src = _volume_source(context)
        if src is not None:
            for o in context.selected_objects:
                o.select_set(False)
            src.hide_set(False)
            src.select_set(True)
            context.view_layer.objects.active = src
            self.report({"INFO"}, "Selected %s" % src.name)
            return {"FINISHED"}
        found = [o for o in context.view_layer.objects if o.visible_get() and water.is_water_object(o)]
        if not found:
            self.report({"WARNING"}, "No water surfaces found")
            return {"CANCELLED"}
        for o in context.selected_objects:
            o.select_set(False)
        for o in found:
            o.select_set(True)
        context.view_layer.objects.active = found[0]
        self.report({"INFO"}, "Selected %d water surface(s)" % len(found))
        return {"FINISHED"}


# ----------------------------------------------------------------------------
# physics volumes
# ----------------------------------------------------------------------------

def physics_axis(s):
    if s.phys_flow != "AUTO":
        return s.phys_flow
    axis = water.flow_axis(s)
    return axis if axis != "NONE" else "+" + water.uv0_axis(s)   # still water still needs an along axis


def _physics_sources(context):
    """Selected water surfaces, plus the water behind any selected physics volume."""
    from . import physics
    out = []
    for o in context.selected_objects:
        get = getattr(o, "get", None)
        if callable(get) and get(physics.SOURCE_KEY):
            o = physics.volume_source(o)
        if water.is_water_object(o) and o not in out:
            out.append(o)
    return out


class HWT_OT_physics_generate(bpy.types.Operator):
    """Build physics volumes for the selected water: boxes along the flow that push objects downstream. Replaces earlier ones"""
    bl_idname = "hwt.physics_generate"
    bl_label = "Generate Physics Volumes"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        from . import physics
        srcs = _physics_sources(context)
        if not srcs:
            return False
        if any(physics.blocks_generation(o) for o in srcs):
            cls.poll_message_set(physics.TYPE_WARNING)
            return False
        return context.mode == "OBJECT"

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=340, title="Generate Physics Volumes",
                                                          confirm_text="Generate")

    def draw(self, context):
        draw_physics_settings(self.layout, context.scene.hwt)

    def execute(self, context):
        from . import physics, river_ui
        s = context.scene.hwt
        total = 0
        for o in _physics_sources(context):
            axis = (str(o.get(water.RIVER_AXIS_KEY, "+U")) if (o.get(river_ui.CURVE_KEY) and s.phys_flow == "AUTO")
                    else physics_axis(s))
            n, notes = physics.build_volumes(context, o, s, axis=axis)
            total += n
            for msg in notes:
                self.report({"INFO"}, msg)
        return {"FINISHED"} if total else {"CANCELLED"}


class HWT_OT_physics_mark(bpy.types.Operator):
    """Mark the selected water faces as flowing or still water for the physics volumes"""
    bl_idname = "hwt.physics_mark"
    bl_label = "Physics Flow Marks"
    bl_options = {"REGISTER", "UNDO"}

    action: EnumProperty(items=[
        ("FLOW", "Mark Flow", "The selected faces get volumes with a current along the flow"),
        ("STILL", "Mark Still", "The selected faces get still-water volumes (no current)"),
        ("NONE", "Mark No Physics", "The selected faces get no physics volume (volumes keep off them)"),
        ("SELECT_NONE", "Select No Physics", "Select the faces marked as no physics"),
        ("CLEAR", "Unmark", "The selected faces follow Unmarked Faces Flow"),
        ("SELECT_FLOW", "Select Flow", "Select the faces marked as flowing"),
        ("SELECT_STILL", "Select Still", "Select the faces marked as still water"),
        ("CLEAR_ALL", "Clear All", "Remove every flow / still mark on the mesh"),
    ], options={"SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return context.mode == "EDIT_MESH"

    @classmethod
    def description(cls, context, props):
        return {"FLOW": "Mark the selected faces as flowing water",
                "STILL": "Mark the selected faces as still water (no current)",
                "NONE": "Mark the selected faces as no physics: no volume covers them",
                "SELECT_NONE": "Select the faces marked as no physics",
                "CLEAR": "Unmark the selected faces (they follow Unmarked Faces Flow)",
                "SELECT_FLOW": "Select the faces marked as flowing",
                "SELECT_STILL": "Select the faces marked as still water",
                "CLEAR_ALL": "Remove every flow / still mark on the mesh"}.get(props.action, cls.__doc__)

    def execute(self, context):
        import bmesh
        from ..texture_paint import overlay
        from . import physics
        value = {"FLOW": 1, "STILL": 2, "NONE": 3, "CLEAR": 0}.get(self.action)
        want = {"SELECT_FLOW": 1, "SELECT_STILL": 2, "SELECT_NONE": 3}.get(self.action)
        total = 0
        for obj in context.objects_in_mode_unique_data:
            if obj.type != "MESH":
                continue
            me = obj.data
            bm = bmesh.from_edit_mesh(me)
            lay = bm.faces.layers.int.get(physics.MARK_ATTR) or bm.faces.layers.int.new(physics.MARK_ATTR)
            if want is not None:
                for f in bm.faces:
                    f.select_set(False)
            for f in bm.faces:
                if value is not None and f.select:
                    f[lay] = value
                    total += 1
                elif self.action == "CLEAR_ALL":
                    f[lay] = 0
                elif want is not None and f[lay] == want:
                    f.select_set(True)
                    total += 1
            bm.select_flush_mode()
            bmesh.update_edit_mesh(me)
        overlay._version[0] += 1
        self.report({"INFO"}, {"FLOW": "Marked %d face(s) as flowing", "STILL": "Marked %d face(s) as still",
                               "NONE": "Marked %d face(s) as no physics",
                               "SELECT_NONE": "Selected %d no-physics face(s)",
                               "CLEAR": "Unmarked %d face(s)", "SELECT_FLOW": "Selected %d flowing face(s)",
                               "SELECT_STILL": "Selected %d still face(s)",
                               "CLEAR_ALL": "Cleared flow marks%.0s"}[self.action] % total)
        return {"FINISHED"}


class HWT_OT_physics_remove(bpy.types.Operator):
    """Delete the physics volumes made for the selected water"""
    bl_idname = "hwt.physics_remove"
    bl_label = "Remove Physics Volumes"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and bool(_physics_sources(context))

    def execute(self, context):
        from . import physics
        n = sum(physics.remove_volumes(o) for o in _physics_sources(context))
        self.report({"INFO"}, "Removed %d physics volume(s)" % n)
        return {"FINISHED"}


def draw_physics_settings(layout, s, river=False):
    col = layout.column(align=True)
    col.prop(s, "phys_max_volumes")
    col.prop(s, "phys_max_turn")
    col.prop(s, "phys_max_false", slider=True)
    col = layout.column(align=True)
    col.prop(s, "phys_current")
    sub = col.column(align=True)
    if not river:
        sub.prop(s, "phys_flow")
    sub.prop(s, "phys_velocity", slider=True)
    sub.prop(s, "phys_slope_current")
    row = sub.row()
    row.active = s.phys_slope_current
    row.prop(s, "phys_slope_min")
    col = layout.column(align=True)
    col.prop(s, "phys_length")
    col.prop(s, "phys_overlap")
    col.prop(s, "phys_bank")
    col = layout.column(align=True)
    col.prop(s, "phys_top")
    col.prop(s, "phys_max_gap")
    col.prop(s, "phys_bed")
    col.prop(s, "phys_depth")
    if not river:   # rivers use their own Terrain setting
        layout.prop(s, "interaction_collection", text="Terrain")
    layout.prop(s, "phys_wire")


# ----------------------------------------------------------------------------
# panels
# ----------------------------------------------------------------------------

MATERIAL_WARNING = "Active object does not have a water material set! Add one to use the generator tools."


def has_water_material(context):
    """False when the active object is a mesh with no water material (the tools then grey out)."""
    ob = getattr(context, "object", None)
    if ob is None or getattr(ob, "type", "") != "MESH":
        return True
    return any(water.is_water_material(slot.material) for slot in getattr(ob, "material_slots", ()))


def draw_material_warning(layout):
    box = layout.box()
    box.alert = True
    col = box.column(align=True)
    col.label(text="Active object does not have a water material set!", icon="ERROR")
    col.label(text="Add one to use the generator tools.")


def _tool_header(layout, context):
    """Problems with the editing kit (the kit itself shows in Foundry)."""
    p = prefs.get(context)
    if not p:
        layout.label(text=p.error, icon="ERROR")
    elif p.game not in water.ALL_GAMES:
        layout.label(text="The water tool is for H3EK, ODSTEK, HREK and H4EK projects", icon="ERROR")
    return p


class _WaterPanel:
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Water"


class HWT_PT_main(_WaterPanel, bpy.types.Panel):
    bl_label = "Halo Water"

    def draw(self, context):
        layout = self.layout
        s = context.scene.hwt
        p = _tool_header(layout, context)
        game = p.game or "H3EK"
        if not has_water_material(context):
            draw_material_warning(layout)
            layout = layout.column()
            layout.enabled = False
        objs = water.water_objects(context)
        box = layout.box()
        if not objs:
            box.label(text="Select water surface mesh(es)", icon="INFO")
            box.operator("hwt.select_water", icon="RESTRICT_SELECT_OFF")
            return
        seen = set()
        for o in objs[:6]:
            col = box.column(align=True)
            if game in water.ALL_GAMES:
                ok, msg = water.check_layout(o, game)
                col.label(text="%s  (%s)" % (o.name, msg), icon="CHECKMARK" if ok else "ERROR")
            else:
                col.label(text=o.name, icon="MOD_OCEAN")
            for slot in o.material_slots:
                m = slot.material
                if m is None or m.name in seen or not water.is_water_material(m):
                    continue
                seen.add(m.name)
                col.label(text="   " + m.name, icon="MATERIAL")
                if water.vertex_game(game):
                    continue    # Halo 4 water has no generated textures
                for kind, img in material_textures(context, m):
                    label = KIND_LABELS[kind]
                    if img is None:
                        row = col.row(align=True)
                        row.label(text="      no %s" % label.lower())
                        op = row.operator("hwt.create_shape" if kind == "WATER" else "hwc.create",
                                          text="Create", icon="ADD")
                        if op is not None:
                            op.material = m.name
                    else:
                        t = session.targets.get(img.name)
                        col.label(text="      %s: %s%s" % (label, os.path.basename(img.filepath) or img.name,
                                                           "  (modified)" if t and t.unsaved else ""),
                                  icon="IMAGE_DATA")
        if len(objs) > 6:
            box.label(text="... and %d more" % (len(objs) - 6))


class HWT_PT_mask(_WaterPanel, bpy.types.Panel):
    bl_label = "UV0 Straighten Mask"
    bl_parent_id = "HWT_PT_main"

    @classmethod
    def poll(cls, context):
        return context.mode == "EDIT_MESH"

    def draw(self, context):
        layout = self.layout
        layout.label(text="Faces to straighten UV0 on:")
        col = layout.column(align=True)
        for action, icon in (("MARK", "ADD"), ("CLEAR", "REMOVE"), ("SELECT", "RESTRICT_SELECT_OFF"),
                             ("CLEAR_ALL", "X")):
            op = col.operator("hwt.straighten_mask", text=dict(
                MARK="Mark Selected", CLEAR="Unmark Selected", SELECT="Select Marked", CLEAR_ALL="Clear All")[action],
                icon=icon)
            if op is not None:
                op.action = action
        layout.prop(context.scene.hwt, "show_mask_overlay", icon="OVERLAY")
        layout.label(text="Back in Object Mode, Setup Water UVs", icon="INFO")
        layout.label(text="   straightens only the marked faces")


class _ObjectModeOnly:
    @classmethod
    def poll(cls, context):
        return context.mode != "EDIT_MESH"


class HWT_PT_setup(_ObjectModeOnly, _WaterPanel, bpy.types.Panel):
    bl_label = "UV Setup"
    bl_parent_id = "HWT_PT_main"

    def draw(self, context):
        col = self.layout.column()
        col.scale_y = 1.3
        col.operator("hwt.setup_uvs", icon="UV")


class HWT_PT_generate(_ObjectModeOnly, _WaterPanel, bpy.types.Panel):
    bl_label = "Generate Global Shape"
    bl_parent_id = "HWT_PT_main"

    @classmethod
    def poll(cls, context):
        return context.mode != "EDIT_MESH" and not water.vertex_game(_game(context))

    def draw(self, context):
        layout = self.layout
        s = context.scene.hwt

        # channels in two columns: displacement | choppiness, foam | opacity
        top = layout.split(factor=0.5)
        col = _channel_box(top, s, "gen_r", "MOD_WAVE")
        col.prop(s, "disp_strength", text="Strength", slider=True)
        col.prop(s, "disp_full_depth", text="Full Depth")
        col.prop(s, "disp_calm", text="Obstacle Calm", slider=True)
        col.prop(s, "calm_width", text="Calm Width")
        col.separator()
        col.prop(s, "disp_start", text="Start Multiplier", slider=True)
        sub = col.column(align=True)
        sub.active = s.disp_start > 0.0
        sub.prop(s, "disp_start_length", text="Start Length")

        col = _channel_box(top, s, "gen_g", "FORCE_TURBULENCE")
        col.prop(s, "chop_base", text="Base", slider=True)
        col.prop(s, "chop_boost", text="Boost", slider=True)
        col.separator()
        col.prop(s, "chop_start", text="Start Multiplier", slider=True)
        sub = col.column(align=True)
        sub.active = s.chop_start > 0.0
        sub.prop(s, "chop_start_length", text="Start Length")

        bottom = layout.split(factor=0.5)
        col = _channel_box(bottom, s, "gen_b", "MATFLUID")
        col.prop(s, "foam_opacity", text="Opacity", slider=True)
        col.prop(s, "foam_strength", text="Strength")
        col.prop(s, "foam_width", text="Width")
        col.prop(s, "foam_breakup", text="Breakup", slider=True)
        col.prop(s, "foam_breakup_scale", text="Breakup Size")
        col.prop(s, "foam_shallow", text="Shallow", slider=True)
        col.prop(s, "foam_shallow_depth", text="Shallow Depth")
        col.prop(s, "foam_bank_fade", text="Bank Fade", slider=True)

        col = _channel_box(bottom, s, "gen_a", "MOD_OPACITY", align=False)
        col.prop(s, "opacity_target", text="")
        sub = col.column(align=True)
        sub.prop(s, "opacity_level", text="Opacity", slider=True)
        sub.prop(s, "opacity_shore_fade", text="Shore Fade", slider=True)
        sub.prop(s, "opacity_full_depth", text="Opaque Depth")

        missing_warning(layout, context, "WATER")
        row = layout.row(align=True)
        row.prop(s, "preserve_strokes")
        sub = row.row(align=True)
        sub.enabled = bool(_stroke_targets(context))
        sub.operator("hwt.clear_strokes", text="", icon="TRASH")
        col = layout.column()
        col.scale_y = 1.3
        col.active = texture_ready(context, "WATER") and bool(generated_channels(s))
        col.operator("hwt.generate", icon="SHADERFX")
        if not generated_channels(s):
            layout.label(text="Turn on at least one channel", icon="ERROR")


class HWT_PT_intensity(_ObjectModeOnly, _WaterPanel, bpy.types.Panel):
    bl_label = "Generate Wave Intensity"
    bl_parent_id = "HWT_PT_main"

    @classmethod
    def poll(cls, context):
        return context.mode != "EDIT_MESH" and water.vertex_game(_game(context))

    def draw(self, context):
        layout = self.layout
        s = context.scene.hwt
        box = layout.box()
        box.label(text="Wave Intensity (vertex color red)", icon="MOD_WAVE")
        col = box.column(align=True)
        col.prop(s, "wi_strength", slider=True)
        col.prop(s, "wi_full_depth")
        col.prop(s, "wi_calm", slider=True)
        col.prop(s, "wi_calm_width")
        col.separator()
        col.prop(s, "wi_start", slider=True)
        sub = col.column(align=True)
        sub.active = s.wi_start > 0.0
        sub.prop(s, "wi_start_length")
        col = layout.column()
        col.scale_y = 1.3
        col.operator("hwt.generate_intensity", icon="SHADERFX")


class HWT_PT_scene(_WaterPanel, bpy.types.Panel):
    bl_label = "Scene & Quality"
    bl_parent_id = "HWT_PT_generate"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        s = context.scene.hwt
        layout.prop(s, "interaction_collection")
        conv = prefs.scene_convention(context)
        col = layout.column(align=True)
        col.label(text="Units: %s" % conv["label"], icon="EMPTY_ARROWS")
        if conv["source"] != "Foundry":
            col.label(text="   Foundry not found: assuming Blender Scale", icon="ERROR")
        layout.prop(s, "probe_height")
        layout.prop(s, "max_depth")
        layout.prop(s, "vertical_weight")
        layout.prop(s, "smooth_radius")
        layout.prop(s, "analysis_budget")
        layout.prop(s, "noise_seed")


class HWT_PT_intensity_scene(_WaterPanel, bpy.types.Panel):
    bl_label = "Scene"
    bl_parent_id = "HWT_PT_intensity"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        s = context.scene.hwt
        layout.prop(s, "interaction_collection")
        conv = prefs.scene_convention(context)
        col = layout.column(align=True)
        col.label(text="Units: %s" % conv["label"], icon="EMPTY_ARROWS")
        if conv["source"] != "Foundry":
            col.label(text="   Foundry not found: assuming Blender Scale", icon="ERROR")
        layout.prop(s, "probe_height")
        layout.prop(s, "max_depth")
        layout.prop(s, "vertical_weight")


def _helpers():
    from ..texture_paint.ui import draw_blur_settings, draw_brush_settings, draw_stroke_settings
    return draw_brush_settings, draw_blur_settings, draw_stroke_settings


def _smear_helpers():
    from ..texture_paint.ui import draw_smear_settings, draw_tool
    return draw_smear_settings, draw_tool


KIND_LABELS = {"WATER": "Global Shape", "COLOR": "Water Color"}


def texture_ready(context, kind):
    from ..texture_paint.operators import texture_status
    return texture_status(context, kind)[0]


def missing_warning(layout, context, kind):
    """Same note the Export & Paths panel shows when a texture doesn't exist yet."""
    from ..texture_paint.operators import KIND_TEXT, texture_status
    has, _mat, has_shader = texture_status(context, kind)
    if not has and has_shader:
        layout.label(text="No %s yet (Create it above)" % KIND_TEXT[kind], icon="INFO")


def material_textures(context, material):
    """-> [("WATER", image or None), ("COLOR", image or None)] for a water material."""
    shape, _n = water.find_global_shape(material)
    color, _n = water.find_watercolor(material)
    return [("WATER", shape), ("COLOR", color)]


def scene_textures(context):
    """Textures of the selected water objects -> [(kind, image, material name)], each image once."""
    out, seen = [], set()
    for o in water.water_objects(context):
        for slot in o.material_slots:
            m = slot.material
            if m is None or not water.is_water_material(m):
                continue
            for kind, img in material_textures(context, m):
                if img is not None and img.name not in seen:
                    seen.add(img.name)
                    out.append((kind, img, m.name))
    return out


def texture_folder(context, material=None, kind="WATER"):
    """Folder for new water textures: the water export folder."""
    from ..texture_paint.operators import default_texture_folder
    return default_texture_folder(context, kind)


# --- image name box (Export & Paths) -----------------------------------------

def _get_file_name(self):
    path = session.image_abspath(self)
    return os.path.splitext(os.path.basename(path) if path else self.name)[0]


def _set_file_name(self, value):
    stem = os.path.basename(value.strip().replace("\\", "/"))
    root, ext = os.path.splitext(stem)
    if ext.lower() in session.TIFF_EXTS:
        stem = root
    stem = "".join(c for c in stem if c not in '<>:"/\\|?*').strip()
    if not stem or stem == _get_file_name(self):
        return
    old = session.image_abspath(self)
    ext = os.path.splitext(old)[1] if old and os.path.splitext(old)[1].lower() in session.TIFF_EXTS else ".tif"
    folder = os.path.dirname(old) if old else texture_folder(bpy.context)
    ok, msg = session.relocate_image(self, os.path.join(folder, stem + ext))
    session.texture_message = ("Renamed " + msg) if ok else msg


IMAGE_NAME_PROP = StringProperty(
    name="File Name", get=_get_file_name, set=_set_file_name,
    description="The texture's file name, without .tif. Changing it renames the file on disk; the next "
                "Export imports it under the new name")


# --- operators ----------------------------------------------------------------

class HWT_OT_paint_switch(bpy.types.Operator):
    """Switch the running painter to the other water texture"""
    bl_idname = "hwt.paint_switch"
    bl_label = "Switch Paint Mode"

    mode: StringProperty(default="WATER", options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def description(cls, context, props):
        return "Paint the %s instead" % KIND_LABELS.get(props.mode, "texture").lower()

    def execute(self, context):
        if not session.modal_running:
            return {"CANCELLED"}
        session.mode_request = self.mode
        session.redraw_views()
        return {"FINISHED"}


# --- panels -------------------------------------------------------------------

def _painting_water():
    return session.modal_running and session.paint_mode in {"WATER", "COLOR"}


def draw_shape_paint(layout, s):
    _smear_helpers()[1](layout, s)
    row = layout.row(align=True)
    row.prop(s, "layer", expand=True)
    layout.prop(s, "paint_value", slider=True)
    layout.prop(s, "opacity", slider=True)
    row = layout.row(align=True)
    row.prop(s, "size_mode", expand=True)
    layout.prop(s, "radius_px" if s.size_mode == "VIEW" else "radius_tex")


def draw_color_paint(layout, s):
    from . import color_ui
    _smear_helpers()[1](layout, s)
    color_ui.draw_colors(layout, s)
    row = layout.row(align=True)
    row.prop(s, "size_mode", expand=True)
    layout.prop(s, "radius_px" if s.size_mode == "VIEW" else "radius_tex")
    row = layout.row(align=True)
    row.prop(s, "accumulate", toggle=True)
    row.prop(s, "lock_alpha", toggle=True)
    hint = layout.column(align=True)
    hint.scale_y = 0.7
    hint.label(text="X swap colours · S sample texture colour", icon="INFO")


def draw_intensity_paint(layout, context):
    """Halo 4: paint the wave intensity with Blender's Vertex Paint."""
    if context.mode != "PAINT_VERTEX":
        col = layout.column()
        col.scale_y = 1.5
        col.operator("hwt.paint_intensity", icon="VPAINT_HLT")
        return
    box = layout.box()
    box.label(text="Painting wave intensity (red)", icon="BRUSH_DATA")
    row = box.row(align=True)
    for color, label, icon in (("CALM", "Calm (Red)", "MOD_SMOOTH"),
                               ("WAVES", "Full Waves (Black)", "MOD_WAVE")):
        op = row.operator("hwt.paint_intensity", text=label, icon=icon)
        if op is not None:
            op.color = color
    layout.operator("hwt.paint_intensity_done", icon="CHECKMARK")


class HWT_PT_paint(_ObjectModeOnly, _WaterPanel, bpy.types.Panel):
    bl_label = "Paint"
    bl_parent_id = "HWT_PT_main"

    def draw(self, context):
        layout = self.layout
        if water.vertex_game(_game(context)):
            draw_intensity_paint(layout, context)
            return
        if session.modal_running and session.paint_mode not in {"WATER", "COLOR"}:
            layout.label(text="Blend painting is running (Esc first)", icon="INFO")
            return
        if not session.modal_running:
            for mode in ("WATER", "COLOR"):
                missing_warning(layout, context, mode)
            row = layout.row(align=True)
            row.scale_y = 1.5
            for mode, label, icon in (("WATER", "Paint Global Shape", "MOD_OCEAN"),
                                      ("COLOR", "Paint Water Color", "COLOR")):
                sub = row.row(align=True)
                sub.active = texture_ready(context, mode)
                op = sub.operator("hbp.paint", text=label, icon=icon)
                if op is not None:
                    op.mode = mode
            return

        mode = session.paint_mode
        box = layout.box()
        box.label(text="Painting %s. Esc to stop" % KIND_LABELS[mode], icon="BRUSH_DATA")
        if session.status_line:
            box.label(text=session.status_line)
        other = "COLOR" if mode == "WATER" else "WATER"
        op = box.operator("hwt.paint_switch", text="Switch to %s" % KIND_LABELS[other],
                          icon="COLOR" if other == "COLOR" else "MOD_OCEAN")
        if op is not None:
            op.mode = other
        if mode == "WATER":
            draw_shape_paint(layout, context.scene.hwt)
        else:
            draw_color_paint(layout, context.scene.hwc)
        row = layout.row(align=True)
        row.operator("hbp.undo", icon="LOOP_BACK", text="Undo")
        row.operator("hbp.redo", icon="LOOP_FORWARDS", text="Redo")


class _PaintSub(_WaterPanel):
    bl_parent_id = "HWT_PT_paint"
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, context):
        return context.mode != "EDIT_MESH" and _painting_water()

    @staticmethod
    def settings(context):
        return context.scene.hwc if session.paint_mode == "COLOR" else context.scene.hwt


class HWT_PT_brush(_PaintSub, bpy.types.Panel):
    bl_label = "Brush"

    def draw(self, context):
        _helpers()[0](self.layout, self.settings(context))


class HWT_PT_blur(_PaintSub, bpy.types.Panel):
    bl_label = "Blur (Shift + LMB)"

    def draw(self, context):
        if session.paint_mode == "COLOR":
            from . import color_ui
            color_ui.draw_color_blur(self.layout, context.scene.hwc)
        else:
            _helpers()[1](self.layout, context.scene.hwt)


class HWT_PT_smear(_PaintSub, bpy.types.Panel):
    bl_label = "Smear (Alt + LMB)"

    def draw(self, context):
        if session.paint_mode == "COLOR":
            from . import color_ui
            color_ui.draw_color_smear(self.layout, context.scene.hwc)
        else:
            _smear_helpers()[0](self.layout, context.scene.hwt)


class HWT_PT_stroke(_PaintSub, bpy.types.Panel):
    bl_label = "Stroke"

    def draw(self, context):
        _helpers()[2](self.layout, self.settings(context))


def _short_path(p, keep=38):
    return p if len(p) <= keep else "..." + p[-(keep - 3):]


def _short_dir(path, keep=38):
    d = os.path.dirname(path) if path else ""
    return d if len(d) <= keep else "..." + d[-(keep - 3):]


class HWT_PT_export(_ObjectModeOnly, _WaterPanel, bpy.types.Panel):
    bl_label = "Export & Paths"
    bl_parent_id = "HWT_PT_main"

    @classmethod
    def poll(cls, context):
        return context.mode != "EDIT_MESH" and not water.vertex_game(_game(context))

    def draw(self, context):
        layout = self.layout
        s = context.scene.hwt
        texs = scene_textures(context)
        if not texs:
            layout.label(text="No textures yet (Create them above)", icon="INFO")
        folder = prefs.export_folder(context, "WATER")
        row = layout.row(align=True)
        if folder:
            row.label(text="Exports to %s" % _short_path(folder, 44), icon="EXPORT")
        else:
            row.alert = True
            row.label(text="No bitmaps folder next to the .blend", icon="ERROR")
            row.operator("hbp.pick_bitmaps", text="Choose...", icon="FILE_FOLDER")
        from ..texture_paint.ui import draw_export_folder_buttons
        draw_export_folder_buttons(row, layout, context, ("WATER", "COLOR"))
        # one group per texture kind, side by side: Export above its Revert
        groups = layout.split(factor=0.5)
        for kind in ("WATER", "COLOR"):
            unsaved = session.unsaved_targets(kind)
            col = groups.column(align=True)
            row = col.row(align=True)
            row.scale_y = 1.2
            row.alert = bool(unsaved)
            op = row.operator("hbp.export", icon="EXPORT", text="Export %s%s" % (
                KIND_LABELS[kind], " (%d)" % len(unsaved) if unsaved else ""))
            if op is not None:
                op.mode = kind
            op = col.operator("hbp.revert", text="Revert %s" % KIND_LABELS[kind], icon="FILE_REFRESH")
            if op is not None:
                op.mode = kind

        if toolrun.status:
            layout.label(text=toolrun.status, icon="ERROR" if toolrun.status_error else
                         ("SORTTIME" if toolrun.busy() else "CHECKMARK"))


def _draw_texture_name(layout, img, mat, kind, folder):
    """A water texture's name, file name and folder, with Create Copy."""
    t = session.targets.get(img.name)
    col = layout.box().column(align=True)
    row = col.row(align=True)
    row.label(text="%s%s" % (mat, "  (modified)" if t and t.unsaved else ""), icon="MATERIAL")
    sub = row.row(align=True)
    sub.enabled = not session.modal_running
    op = sub.operator("hbp.copy_texture", text="", icon="DUPLICATE")
    if op is not None:
        op.image, op.material, op.kind = img.name, mat, kind
    row = col.row(align=True)
    row.enabled = not session.modal_running
    row.prop(img, "hwt_file_name", text="")
    path = session.image_abspath(img)
    col.label(text=_short_dir(path) or "(not saved yet)", icon="FILE_FOLDER")
    if folder and path and not prefs.directly_in(path, folder):
        hint = col.row()
        hint.scale_y = 0.7
        hint.label(text="Export saves a copy in %s" % os.path.basename(os.path.normpath(folder)), icon="INFO")


class HWT_PT_texture_settings(_WaterPanel, bpy.types.Panel):
    bl_label = "Texture Settings"
    bl_parent_id = "HWT_PT_export"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        s, c = context.scene.hwt, context.scene.hwc
        texs = scene_textures(context)
        folder = prefs.export_folder(context, "WATER")
        for kind, st in (("WATER", s), ("COLOR", c)):
            box = layout.box()
            box.label(text=KIND_LABELS[kind], icon="MOD_OCEAN" if kind == "WATER" else "COLOR")
            for k, img, mat in texs:
                if k == kind:
                    _draw_texture_name(box, img, mat, kind, folder)
            prefs.draw_size(box, st, text="New Texture")
            box.prop(st, "keep_backup")
            if st is s:
                box.prop(s, "uncompressed")
        if session.texture_message:
            layout.label(text=session.texture_message, icon="INFO")


class HWT_PT_quick(bpy.types.Panel):
    """Right-click menu while painting the global shape"""
    bl_label = "Water Brush"
    bl_space_type = "VIEW_3D"
    bl_region_type = "HEADER"
    bl_ui_units_x = 13

    def draw(self, context):
        layout = self.layout
        s = context.scene.hwt
        brush, blur, stroke = _helpers()
        layout.label(text="Water Brush", icon="BRUSH_DATA")
        _smear_helpers()[1](layout, s)
        row = layout.row(align=True)
        row.prop(s, "layer", expand=True)
        layout.prop(s, "paint_value", slider=True)
        layout.prop(s, "opacity", slider=True)
        row = layout.row(align=True)
        row.prop(s, "size_mode", expand=True)
        layout.prop(s, "radius_px" if s.size_mode == "VIEW" else "radius_tex")
        layout.separator()
        brush(layout, s)
        layout.separator()
        layout.label(text="Blur (Shift + LMB)")
        blur(layout, s)
        layout.separator()
        layout.label(text="Smear (Alt + LMB)")
        _smear_helpers()[0](layout, s)
        layout.separator()
        layout.label(text="Stroke")
        stroke(layout, s)


class HWT_PT_physics_marks(_WaterPanel, bpy.types.Panel):
    bl_label = "Physics Flow Marks"
    bl_parent_id = "HWT_PT_main"

    @classmethod
    def poll(cls, context):
        return context.mode == "EDIT_MESH"

    def draw(self, context):
        layout = self.layout
        layout.label(text="Physics volumes on the selected faces:")
        col = layout.column(align=True)
        for pair in ((("FLOW", "Flow", "FORCE_WIND"), ("STILL", "Still", "MOD_FLUIDSIM")),
                     (("NONE", "No Physics", "CANCEL"), ("CLEAR", "Unmark", "REMOVE"))):
            row = col.row(align=True)
            for action, text, icon in pair:
                row.operator("hwt.physics_mark", text=text, icon=icon).action = action
        col = layout.column(align=True)
        for pair in ((("SELECT_FLOW", "Select Flow"), ("SELECT_STILL", "Select Still")),
                     (("SELECT_NONE", "Select No Physics"), ("CLEAR_ALL", "Clear All"))):
            row = col.row(align=True)
            for action, text in pair:
                row.operator("hwt.physics_mark", text=text).action = action
        layout.prop(context.scene.hwt, "show_physics_marks", icon="OVERLAY")
        col = layout.column(align=True)
        col.scale_y = 0.75
        col.label(text="Green flow, blue still, orange no physics.", icon="INFO")
        col.label(text="Unmarked faces follow Unmarked Faces Flow.")
        col.label(text="Flowing and still water never share a volume.")


class HWT_PT_physics(_ObjectModeOnly, _WaterPanel, bpy.types.Panel):
    bl_label = "Physics Volumes"
    bl_parent_id = "HWT_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        from . import physics
        layout = self.layout
        s = context.scene.hwt
        srcs = _physics_sources(context)
        if not srcs:
            layout.label(text="Select a water surface (or one of its volumes)", icon="INFO")
        scan = physics.all_volumes() if srcs else ([], {})     # one pass over the file's objects
        for o in srcs[:4]:
            n = len(physics.volumes_of(o, scan))
            layout.label(text="%s: %s" % (o.name, ("%d volume(s)" % n) if n else "no volumes yet"),
                         icon="MOD_FLUIDSIM")
        blocked = [o for o in srcs if physics.blocks_generation(o)]
        body = layout
        if blocked:
            box = layout.box()
            box.alert = True
            col = box.column(align=True)
            col.label(text="Change Water Type to Surface", icon="ERROR")
            col.label(text="for automatic physics generation")
            if len(srcs) > 1:
                box.label(text="Water Type is Both or Physics on: %s" % ", ".join(o.name for o in blocked[:3]))
            body = layout.column()
            body.enabled = False
        row = body.row(align=True)
        row.scale_y = 1.3
        row.operator("hwt.physics_generate", icon="MOD_FLUIDSIM")
        row.operator("hwt.physics_remove", text="", icon="TRASH")


operator_classes = (HWT_OT_generate_intensity, HWT_OT_paint_intensity, HWT_OT_paint_intensity_done, HWT_OT_clear_strokes, HWT_OT_physics_generate, HWT_OT_physics_mark, HWT_OT_physics_remove, HWT_OT_setup_uvs, HWT_OT_generate, HWT_OT_create_shape, HWT_OT_straighten_mask,
                    HWT_OT_select_water, HWT_OT_paint_switch)
# The water generator's sections.  They aren't registered as sidebar panels: Foundry's Object tab
# draws them for Water mesh objects (foundry_panel.draw_section).  Only the right-click brush
# popover is a real panel.
embedded_panels = (HWT_PT_main, HWT_PT_mask, HWT_PT_setup, HWT_PT_generate, HWT_PT_scene, HWT_PT_intensity,
                   HWT_PT_intensity_scene, HWT_PT_paint,
                   HWT_PT_brush, HWT_PT_blur, HWT_PT_smear, HWT_PT_stroke, HWT_PT_export, HWT_PT_texture_settings,
                   HWT_PT_physics, HWT_PT_physics_marks)
panel_classes = (HWT_PT_quick,)


def copy_brush_props(source_cls):
    """Give the water settings the same brush/blur/stroke properties as the blend painter."""
    src = source_cls.__annotations__
    for k in BRUSH_KEYS:
        HWT_Settings.__annotations__[k] = src[k]


def _needs_material(draw):
    def wrapped(self, context):
        if not has_water_material(context):
            self.layout.enabled = False
        return draw(self, context)
    wrapped.__name__ = draw.__name__
    return wrapped


for _cls in embedded_panels:
    if _cls is not HWT_PT_main:
        _cls.draw = _needs_material(_cls.draw)
