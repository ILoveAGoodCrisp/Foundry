"""Water tool: settings, operators and the 'Water' sidebar tab."""

import os
import time

import bpy
from bpy.props import (BoolProperty, EnumProperty, FloatProperty, IntProperty,
                       PointerProperty, StringProperty)

from ..texture_paint import pathchoice, prefs, session, toolrun
from . import water

CHANNEL_ITEMS = [
    ("0", "Displace", "Red: how strongly waves displace the mesh"),
    ("1", "Chop", "Green: how choppy the waves are"),
    ("2", "Foam", "Blue: foam mask"),
    ("3", "Opacity", "Alpha: water opacity mask"),
]

# brush/blur/stroke properties are copied from the blend painter's settings at registration
BRUSH_KEYS = ("size_mode", "radius_px", "radius_tex", "brush_shape", "falloff", "hardness", "brush_image",
              "brush_channel", "brush_invert", "angle", "angle_jitter", "follow_stroke", "spacing",
              "use_pressure_opacity", "use_pressure_size", "paint_across_seams", "blur_all_channels", "blur_strength", "blur_radius",
              "tool", "smear_strength", "smear_all_channels")

DIST = dict(subtype="DISTANCE", unit="LENGTH")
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
                                    description="In Edit Mode, tint the faces marked for UV0 straightening red")
    keep_backup: BoolProperty(name="Backup Original", default=True,
                              description="Before the first save, copy the original .tif to <name>_original_backup.tif")
    uncompressed: BoolProperty(
        name="Uncompressed Bitmap", default=False,
        description="Import the global shape as uncompressed 24-bit Color + 8-bit Alpha instead of DXT5. "
                    "DXT5 compresses the color channels together, so displacement, choppiness and foam can "
                    "bleed into each other slightly; uncompressed keeps them exact but is 4x the size. "
                    "Applies on the next Export")

    # ---- scene analysis
    interaction_collection: PointerProperty(
        name="Interacts With", type=bpy.types.Collection,
        description="Geometry the water touches (terrain, rocks, banks). Empty = every visible mesh near the water")
    probe_height: FloatProperty(name="Bank Probe Height", default=1.0, min=0.0, **DIST,
                                description="Depth rays start this far above the water, so banks just above the "
                                            "surface count as zero depth (keep below bridges and overhangs)")
    vertical_weight: FloatProperty(name="Shoreline Focus", default=4.0, min=1.0, max=20.0,
                                   description="How much more vertical distance counts than horizontal when "
                                               "measuring distance to obstacles. Higher keeps foam and chop on "
                                               "banks and rocks that break the surface, not over shallow beds")
    max_depth: FloatProperty(name="Max Depth", default=30.0, min=0.01, **DIST,
                             description="Depth limit, also used where nothing is found below the water")

    # ---- UV setup
    uv0_tile_size: FloatProperty(name="UV0 Tile Size", default=10.0, min=0.001, **DIST,
                                 description="World size of one UV0 unit when straightening (or when the mesh has "
                                             "no UV0). Bungie's Valhalla river uses about 9.8 m")
    uv0_straighten: EnumProperty(name="Straighten UV0", default="AUTO", items=[
        ("OFF", "Off", "Leave UV0 alone"),
        ("AUTO", "Auto", "Marked faces if any are marked (Edit Mode), otherwise the whole mesh"),
        ("MARKED", "Marked", "Only faces marked for straightening in Edit Mode"),
        ("ALL", "All", "Every connected river-shaped part of the mesh"),
    ], description="Lay UV0 out along the river: V follows the flow, U runs bank to bank, with as little "
                   "stretching as possible. Parts that aren't river-shaped (lakes) are left as they were")
    uv0_flow_axis: EnumProperty(name="Flow Along", default="U", items=[
        ("U", "+U", "Water flows along +U, banks along V (how Bungie laid out the Valhalla river)"),
        ("V", "+V", "Water flows along +V, banks along U"),
    ])
    uv0_flip: BoolProperty(name="Reverse Flow", default=False,
                           description="Flip the flow direction. Straightening lays UV0 out downstream by default "
                                       "(from the higher end of the water surface to the lower, or toward lower "
                                       "water nearby) and this lays it out the other way. With Straighten Off, "
                                       "it means the existing UV0 flows toward -U/-V")
    uv1_displacement: FloatProperty(name="Displacement (UV1 X)", default=317.76, min=0.0, soft_max=2000.0,
                                    description="Wave displacement scale stored in UV1 X (JMS units). "
                                                "Bungie's Valhalla water uses 317.76")
    uv1_reduce_shallow: BoolProperty(name="Calm Shallow Water", default=False,
                                     description="Scale UV1 X down toward 0 where the water is shallow")
    uv1_shallow_depth: FloatProperty(name="Full Waves Depth", default=1.5, min=0.001, **DIST,
                                     description="Depth at which UV1 X reaches its full value")
    uv1_depth_scale: FloatProperty(name="Depth Scale (UV1 Y)", default=1.0, min=0.0, soft_max=10.0,
                                   description="Multiplier on the measured depth written to UV1 Y. Higher = "
                                               "water turns opaque closer to the bank (bankalpha: depth)")
    uv2_mode: EnumProperty(name="UV2", default="COPY_UV0", items=[
        ("COPY_UV0", "Copy UV0", "Fill UV2 with a copy of UV0"),
        ("KEEP", "Keep", "Leave an existing UV2 alone (a new one is still filled from UV0)"),
    ])
    shape_uv_keep: BoolProperty(name="Keep Existing If Inside 0-1", default=True,
                                description="Don't re-project global shape UVs that already fit in 0-1")
    shape_uv_shared: BoolProperty(name="Shared Space for Selection", default=True,
                                  description="Project all selected water meshes into one 0-1 space so they can "
                                              "share a texture without overlapping")
    shape_uv_margin: FloatProperty(name="Margin", default=0.01, min=0.0, max=0.25, subtype="FACTOR",
                                   description="Border kept empty around the global shape UVs")

    # ---- generation
    resolution: EnumProperty(name="Width", default="512", items=prefs.width_items(SHAPE_SIZES))
    resolution_y: EnumProperty(name="Height", default="SAME", items=prefs.height_items(SHAPE_SIZES))
    analysis_budget: IntProperty(name="Analysis Samples", default=262144, min=4096, max=4194304,
                                 description="Most texels measured against the scene; larger textures are "
                                             "analysed at a lower resolution and upscaled")
    disp_strength: FloatProperty(name="Displacement Strength", default=1.0, min=0.0, max=1.0, subtype="FACTOR",
                                 description="Red channel in open water")
    disp_full_depth: FloatProperty(name="Full Depth", default=1.5, min=0.001, **DIST,
                                   description="Depth where displacement reaches full strength")
    disp_calm: FloatProperty(name="Calm Near Obstacles", default=0.5, min=0.0, max=1.0, subtype="FACTOR",
                             description="How much displacement drops right next to rocks and banks")
    calm_width: FloatProperty(name="Calm Width", default=1.0, min=0.0, **DIST,
                              description="Distance from obstacles over which displacement recovers")
    chop_base: FloatProperty(name="Choppiness Base", default=0.5, min=0.0, max=1.0, subtype="FACTOR",
                             description="Green channel in open water")
    chop_boost: FloatProperty(name="Choppiness Boost", default=0.5, min=0.0, max=1.0, subtype="FACTOR",
                              description="Extra choppiness added next to obstacles and where the flow hits them")
    foam_opacity: FloatProperty(name="Foam Opacity", default=1.0, min=0.0, max=1.0, subtype="FACTOR",
                                description="Blue channel at its strongest")
    foam_strength: FloatProperty(name="Foam Strength", default=1.5, min=0.0, soft_max=4.0,
                                 description="Multiplies the whole foam channel (clamped to white); "
                                             "in-game foam reads weaker than in Blender, so above 1 is usual")
    foam_width: FloatProperty(name="Foam Width", default=2.0, min=0.0, **DIST,
                              description="How far foam reaches out from rocks and banks")
    foam_bank_fade: FloatProperty(name="Bankalpha Influence Fade", default=0.0, min=0.0, max=1.0,
                                  subtype="FACTOR",
                                  description="How much the foam fades out with the bankalpha (the opacity "
                                              "toward the banks / shallows). 0 = no influence from bankalpha, "
                                              "1 = full influence (foam x bankalpha)")
    foam_breakup: FloatProperty(name="Foam Breakup", default=0.5, min=0.0, max=1.0, subtype="FACTOR",
                                description="Break foam into patches with noise")
    foam_breakup_scale: FloatProperty(name="Breakup Size", default=4.0, min=0.01, **DIST,
                                      description="Size of the foam patches")
    foam_shallow: FloatProperty(name="Shallow Foam", default=0.3, min=0.0, max=1.0, subtype="FACTOR",
                                description="Foam over very shallow water, even away from obstacles")
    foam_shallow_depth: FloatProperty(name="Shallow Depth", default=0.3, min=0.0, **DIST,
                                      description="Depth below which water counts as shallow for foam")
    opacity_target: EnumProperty(name="Opacity In", default="SHAPE", items=[
        ("SHAPE", "Global Shape Alpha", "Put the generated opacity in the global shape texture's alpha; the water "
                                        "color texture's alpha is filled white"),
        ("COLOR", "Water Color Alpha", "Put the generated opacity in the water color texture's alpha; the global "
                                       "shape texture's alpha is filled white"),
    ], description="Which texture's alpha channel receives the generated opacity")
    opacity_level: FloatProperty(name="Water Opacity", default=1.0, min=0.0, max=1.0, subtype="FACTOR",
                                 description="Alpha channel in deep water")
    opacity_shore_fade: FloatProperty(name="Shore Fade", default=1.0, min=0.0, max=1.0, subtype="FACTOR",
                                      description="How transparent the water gets at the bank (1 = clear)")
    opacity_full_depth: FloatProperty(name="Opaque Depth", default=2.0, min=0.001, **DIST,
                                      description="Depth where the water reaches full opacity")
    flow_influence: FloatProperty(
        name="Flow Influence", default=1.0, min=0.0, max=1.0, subtype="FACTOR",
        description="How much the river flow (from UV0) adds foam and chop on the upstream side of obstacles "
                    "when generating the global shape. 0 = still water")
    gen_r: BoolProperty(name="Displacement (Red)", default=True,
                        description="Generate the red channel (wave displacement). Off: Generate leaves it as it is")
    gen_g: BoolProperty(name="Choppiness (Green)", default=True,
                        description="Generate the green channel (choppiness). Off: Generate leaves it as it is")
    gen_b: BoolProperty(name="Foam (Blue)", default=True,
                        description="Generate the blue channel (foam). Off: Generate leaves it as it is")
    gen_a: BoolProperty(name="Opacity (Alpha)", default=True,
                        description="Generate opacity (the global shape alpha, or the water color alpha when "
                                    "opacity goes there). Off: Generate leaves it as it is")
    preserve_strokes: BoolProperty(
        name="Preserve Painted Strokes", default=True,
        description="Keep strokes painted by hand in the global shape (and in the water color alpha when "
                    "opacity goes there): Generate lays them back over the newly generated texture. "
                    "Off: Generate replaces everything and forgets the strokes")
    smooth_radius: IntProperty(name="Smoothing", default=2, min=0, max=32, subtype="PIXEL",
                               description="Blur the generated texture by this many texels")
    noise_seed: IntProperty(name="Seed", default=0, min=0)

    # ---- physics volumes
    phys_flow: EnumProperty(name="Flow", default="AUTO", items=[
        ("AUTO", "From UV0 Setup", "The flow direction the UV setup uses (Flow Along / Reverse Flow); "
                                   "rivers made from curves always flow along +U"),
        ("+U", "+U", "Water flows toward increasing UV0 U"),
        ("-U", "-U", "Water flows toward decreasing UV0 U"),
        ("+V", "+V", "Water flows toward increasing UV0 V"),
        ("-V", "-V", "Water flows toward decreasing UV0 V"),
    ])
    phys_current: BoolProperty(name="Unmarked Faces Flow", default=True,
                               description="Water on faces without a Flow / Still mark pushes objects along the "
                                           "flow (off: unmarked faces are still water, no current)")
    phys_max_volumes: IntProperty(name="Max Volumes", default=16, min=1, soft_max=64,
                                  description="Most volumes per water mesh. The fewest that fit the water are "
                                              "used; if that's more than this, the closest-fitting merges are "
                                              "forced. Overlapping volumes cost performance, so keep it low "
                                              "(Bungie's Valhalla river uses 14)")
    phys_max_turn: FloatProperty(name="Max Turn per Volume", default=0.5235988, min=0.0349, max=1.5708,
                                 subtype="ANGLE",
                                 description="How much the flow may turn within one volume (each volume pushes "
                                             "in one direction). Higher: fewer volumes on bends")
    phys_max_false: FloatProperty(name="Max Dry Land", default=0.1, min=0.0, max=1.0, subtype="FACTOR",
                                  description="Share of a volume's footprint that may be land (or much lower "
                                              "water) below its top, which the game would treat as underwater. "
                                              "Higher: fewer, looser volumes")
    phys_velocity: FloatProperty(name="Flow Velocity", default=1.0, min=0.0, max=6.0, subtype="FACTOR",
                                 description="Reach's flow velocity for every volume (Foundry's Water Volume "
                                             "Flow Velocity). H3/ODST currents are unit vectors")
    phys_slope_current: BoolProperty(name="Tilt Current Down Drops", default=True,
                                     description="H3/ODST: where the water drops steeply along the flow, tilt "
                                                 "the current down the slope (sets the current angle), as "
                                                 "Bungie's volumes do on drops")
    phys_slope_min: FloatProperty(name="Drop Steeper Than", default=0.0872665, min=0.0, max=1.4, subtype="ANGLE",
                                  description="Water sloping more than this along the flow counts as a drop")
    phys_length: FloatProperty(name="Fixed Length", default=0.0, min=0.0, **DIST,
                               description="0 = automatic: as few volumes as fit the water. Otherwise every "
                                           "volume is about this long (still at most Max Volumes)")
    phys_bank: FloatProperty(name="Into Banks", default=2.0, min=0.0, **DIST,
                             description="How far the sides reach past the water's edge, into the banks, so "
                                         "the volume meets the terrain with no gap")
    phys_overlap: FloatProperty(name="Overlap", default=1.0, min=0.0, **DIST,
                                description="Extra length at each end so neighbouring volumes overlap (bends "
                                            "add more on their own)")
    phys_max_gap: FloatProperty(name="Max Above Water", default=0.5, min=0.01, **DIST,
                                description="A volume's top must stay convex, so over a drop it sits above the "
                                            "lower water; where it would be higher than this, the volume is split")
    phys_top: FloatProperty(name="Above Surface", default=0.01, min=-1.0, soft_max=1.0, **DIST,
                            description="Top of the volume above the water surface")
    phys_bed: FloatProperty(name="Below Terrain", default=1.0, min=0.0, **DIST,
                            description="Bottom of the volume below the lowest terrain under it")
    phys_depth: FloatProperty(name="Depth Without Terrain", default=10.0, min=0.01, **DIST,
                              description="Where no terrain is found under a volume, its bottom is this far "
                                          "below the water")
    show_physics_marks: BoolProperty(name="Show Flow Marks", default=True,
                                     description="In Edit Mode, tint faces marked as flowing (green), still "
                                                 "(blue) or no physics (orange) for the physics volumes")
    phys_wire: BoolProperty(name="Show as Wire", default=True,
                            description="Display the volumes as wireframes so the water stays visible")


# ----------------------------------------------------------------------------
# operators
# ----------------------------------------------------------------------------

def _game(context):
    p = prefs.get(context)
    return p.game if p else "H3EK"


def _check(op, context):
    if _game(context) not in water.WATER_GAMES:
        op.report({"ERROR"}, "The water tool supports H3EK, ODSTEK and HREK")
        return None
    if context.mode != "OBJECT":
        op.report({"ERROR"}, "Switch to Object Mode first")
        return None
    objs = water.water_objects(context)
    if not objs:
        op.report({"ERROR"}, "Select one or more water surface meshes (water shader or Foundry water surface)")
        return None
    return objs


class HWT_OT_setup_uvs(bpy.types.Operator):
    """Create and fill the UV maps the selected water meshes need (depth, displacement, global shape)"""
    bl_idname = "hwt.setup_uvs"
    bl_label = "Setup Water UVs"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        objs = _check(self, context)
        if objs is None:
            return {"CANCELLED"}
        s = context.scene.hwt
        t0 = time.time()
        inter = water.Interaction(context, s, objs)
        notes = water.setup_uvs(context, s, _game(context), objs, inter)
        for n in notes:
            self.report({"INFO"}, n)
        if inter.bvh is None and _game(context) != "HREK":
            self.report({"WARNING"}, "No geometry found near the water: depth set to Max Depth everywhere")
        self.report({"INFO"}, "Set up UVs on %d water mesh(es) using %d nearby object(s), %d tris (%.1fs)" % (
            len(objs), inter.object_count, inter.tri_count, time.time() - t0))
        return {"FINISHED"}


class HWT_OT_generate(bpy.types.Operator):
    """Generate the global shape texture from the geometry the water touches (depth, banks, rocks, flow)"""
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


def _safe_name(name):
    keep = "".join(c if c.isalnum() or c in "_-" else "_" for c in name.lower())
    return keep.strip("_") or "water"


CHANNEL_NAMES = {"gen_r": "Displacement (Red)", "gen_g": "Choppiness (Green)", "gen_b": "Foam (Blue)",
                 "gen_a": "Opacity (Alpha)"}


def _channel_header(box, s, key, icon):
    row = box.row(align=True)
    row.prop(s, key, text="")
    row.label(text=CHANNEL_NAMES[key], icon=icon)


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
    """Forget the record of hand-painted strokes on the selected water's textures, so the next Generate
    replaces them (the painted pixels stay until then; undo brings the record back)"""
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


class HWT_OT_select_water(bpy.types.Operator):
    """Select every water surface mesh in the scene"""
    bl_idname = "hwt.select_water"
    bl_label = "Select Water Surfaces"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT"

    def execute(self, context):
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
    return axis if axis != "NONE" else "+" + s.uv0_flow_axis   # still water still needs an along axis


def _physics_sources(context):
    """Selected water surfaces, plus the water behind any selected physics volume."""
    from . import physics
    out = []
    for o in context.selected_objects:
        get = getattr(o, "get", None)
        src = get(physics.SOURCE_KEY) if callable(get) else None
        if src:
            o = bpy.data.objects.get(src)
        if water.is_water_object(o) and o not in out:
            out.append(o)
    return out


class HWT_OT_physics_generate(bpy.types.Operator):
    """Build water physics volumes for the selected water: convex boxes following the flow, reaching into
the banks and below the terrain, each with its current set along the flow (replaces earlier ones)"""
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

    def execute(self, context):
        from . import physics, river_ui
        s = context.scene.hwt
        total = 0
        for o in _physics_sources(context):
            axis = "+U" if (o.get(river_ui.CURVE_KEY) and s.phys_flow == "AUTO") else physics_axis(s)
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
        n = sum(physics.remove_volumes(o.name) for o in _physics_sources(context))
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
    elif p.game not in water.WATER_GAMES:
        layout.label(text="Water textures are for H3EK, ODSTEK and HREK projects", icon="ERROR")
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
            if game in water.WATER_GAMES:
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
    bl_label = "1. UV Setup"
    bl_parent_id = "HWT_PT_main"

    def draw(self, context):
        layout = self.layout
        s = context.scene.hwt
        game = _game(context)
        if game == "HREK":
            layout.label(text="Reach: UV0 visual, UV1 global shape (0-1)")
        else:
            layout.label(text="UV0 visual · UV1 disp./depth · UV2 · UV3 shape")
            col = layout.column(align=True)
            col.prop(s, "uv1_displacement")
            col.prop(s, "uv1_depth_scale")
            col.prop(s, "uv1_reduce_shallow")
            if s.uv1_reduce_shallow:
                col.prop(s, "uv1_shallow_depth")
            layout.prop(s, "uv2_mode")
        box = layout.box()
        box.label(text="UV0: river flow", icon="FORCE_WIND")
        box.row().prop(s, "uv0_straighten", expand=True)
        box.prop(s, "uv0_tile_size")
        row = box.row(align=True)
        row.prop(s, "uv0_flow_axis", expand=True)
        box.prop(s, "uv0_flip")
        box.prop(s, "flow_influence", slider=True)
        if s.uv0_straighten != "OFF":
            box.label(text="Mark faces in Edit Mode to limit it", icon="INFO")
        else:
            box.label(text="Flow Along / Reverse describe the existing UV0", icon="INFO")
        col = layout.column(align=True)
        col.label(text="Global shape UVs (top-down 0-1)")
        col.prop(s, "shape_uv_keep")
        col.prop(s, "shape_uv_shared")
        col.prop(s, "shape_uv_margin", slider=True)
        col = layout.column()
        col.scale_y = 1.3
        col.operator("hwt.setup_uvs", icon="UV")


class HWT_PT_generate(_ObjectModeOnly, _WaterPanel, bpy.types.Panel):
    bl_label = "2. Generate Global Shape"
    bl_parent_id = "HWT_PT_main"

    def draw(self, context):
        layout = self.layout
        s = context.scene.hwt

        box = layout.box()
        _channel_header(box, s, "gen_r", "MOD_WAVE")
        col = box.column(align=True)
        col.active = s.gen_r
        col.prop(s, "disp_strength", slider=True)
        col.prop(s, "disp_full_depth")
        col.prop(s, "disp_calm", slider=True)
        col.prop(s, "calm_width")

        box = layout.box()
        _channel_header(box, s, "gen_g", "FORCE_TURBULENCE")
        col = box.column(align=True)
        col.active = s.gen_g
        col.prop(s, "chop_base", slider=True)
        col.prop(s, "chop_boost", slider=True)

        box = layout.box()
        _channel_header(box, s, "gen_b", "MATFLUID")
        col = box.column(align=True)
        col.active = s.gen_b
        col.prop(s, "foam_opacity", slider=True)
        col.prop(s, "foam_strength")
        col.prop(s, "foam_width")
        col.prop(s, "foam_breakup", slider=True)
        col.prop(s, "foam_breakup_scale")
        col.prop(s, "foam_shallow", slider=True)
        col.prop(s, "foam_shallow_depth")
        col.prop(s, "foam_bank_fade", slider=True)

        box = layout.box()
        _channel_header(box, s, "gen_a", "MOD_OPACITY")
        box = box.column()
        box.active = s.gen_a
        box.prop(s, "opacity_target", text="")
        hint = box.column(align=True)
        hint.scale_y = 0.7
        if s.opacity_target == "COLOR":
            hint.label(text="Global shape alpha will be filled white", icon="INFO")
        elif _game(context) == "HREK":
            hint.label(text="Used when the shader's bankalpha is", icon="INFO")
            hint.label(text="   from_shape_texture_alpha")
        else:
            hint.label(text="H3/ODST shaders don't read this channel;", icon="INFO")
            hint.label(text="   bank opacity comes from UV1 depth")
        col = box.column(align=True)
        col.prop(s, "opacity_level", slider=True)
        col.prop(s, "opacity_shore_fade", slider=True)
        col.prop(s, "opacity_full_depth")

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
    """Folder for new water textures: bitmaps/water next to the .blend (made if needed)."""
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
    description="The texture's file name (without .tif). Changing it renames the file on disk; "
                "Tool will import it as a bitmap with the new name on the next export")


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


class HWT_PT_paint(_ObjectModeOnly, _WaterPanel, bpy.types.Panel):
    bl_label = "3. Paint"
    bl_parent_id = "HWT_PT_main"

    def draw(self, context):
        layout = self.layout
        if session.modal_running and session.paint_mode not in {"WATER", "COLOR"}:
            layout.label(text="Blend painting is running (Esc first)", icon="INFO")
            return
        if not session.modal_running:
            for mode in ("WATER", "COLOR"):
                missing_warning(layout, context, mode)
            row = layout.row(align=True)
            row.scale_y = 1.5
            for mode, label, icon in (("WATER", "Global Shape", "MOD_OCEAN"), ("COLOR", "Water Color", "COLOR")):
                sub = row.row(align=True)
                sub.active = texture_ready(context, mode)
                op = sub.operator("hbp.paint", text=label, icon=icon)
                if op is not None:
                    op.mode = mode
            hint = layout.column(align=True)
            hint.scale_y = 0.7
            hint.label(text="Pick what to paint; its brush settings", icon="INFO")
            hint.label(text="   show here while painting")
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
    bl_label = "4. Export & Paths"
    bl_parent_id = "HWT_PT_main"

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
        for kind, img, mat in texs:
            t = session.targets.get(img.name)
            box = layout.box()
            col = box.column(align=True)
            row = col.row(align=True)
            row.label(text="%s  (%s)%s" % (KIND_LABELS[kind], mat, "  modified" if t and t.unsaved else ""),
                      icon="MOD_OCEAN" if kind == "WATER" else "COLOR")
            sub = row.row(align=True)
            sub.enabled = bool(t and t.unsaved) and not session.modal_running
            op = sub.operator("hbp.revert", text="", icon="FILE_REFRESH")
            if op is not None:
                op.image = img.name
            sub = row.row(align=True)
            sub.enabled = not session.modal_running
            op = sub.operator("hbp.copy_texture", text="", icon="DUPLICATE")
            if op is not None:
                op.image, op.material, op.kind = img.name, mat, kind
            row = col.row(align=True)
            row.enabled = not session.modal_running
            row.prop(img, "hwt_file_name", text="")
            path = session.image_abspath(img)
            row = col.row(align=True)
            row.label(text=_short_dir(path) or "(not saved yet)", icon="FILE_FOLDER")
            if folder and path and not prefs.inside(path, folder):
                hint = col.row()
                hint.scale_y = 0.7
                hint.label(text="Export saves a copy in bitmaps/water", icon="INFO")
        if session.texture_message:
            layout.label(text=session.texture_message, icon="INFO")

        col = layout.column(align=True)
        col.scale_y = 1.2
        for kind in ("WATER", "COLOR"):
            unsaved = session.unsaved_targets(kind)
            row = col.row(align=True)
            row.alert = bool(unsaved)
            op = row.operator("hbp.export", icon="EXPORT", text="Export %s%s" % (
                KIND_LABELS[kind], " (%d modified)" % len(unsaved) if unsaved else ""))
            if op is not None:
                op.mode = kind
        row = layout.row(align=True)
        for kind in ("WATER", "COLOR"):
            op = row.operator("hbp.revert", text="Revert %s" % KIND_LABELS[kind], icon="FILE_REFRESH")
            if op is not None:
                op.mode = kind

        if toolrun.status:
            layout.label(text=toolrun.status, icon="ERROR" if toolrun.status_error else
                         ("SORTTIME" if toolrun.busy() else "CHECKMARK"))


class HWT_PT_texture_settings(_WaterPanel, bpy.types.Panel):
    bl_label = "Texture Settings"
    bl_parent_id = "HWT_PT_export"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        s, c = context.scene.hwt, context.scene.hwc
        for label, st in (("Global Shape", s), ("Water Color", c)):
            box = layout.box()
            box.label(text=label)
            prefs.draw_size(box, st, text="New Texture")
            box.prop(st, "keep_backup")
            if st is s:
                box.prop(s, "uncompressed")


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
    bl_label = "5. Physics Volumes"
    bl_parent_id = "HWT_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        from . import physics
        layout = self.layout
        s = context.scene.hwt
        srcs = _physics_sources(context)
        if not srcs:
            layout.label(text="Select a water surface (or one of its volumes)", icon="INFO")
        for o in srcs[:4]:
            n = sum(1 for v in getattr(bpy.data, "objects", ())
                    if callable(getattr(v, "get", None)) and v.get(physics.SOURCE_KEY) == o.name)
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
        draw_physics_settings(body, s)
        row = body.row(align=True)
        row.scale_y = 1.3
        row.operator("hwt.physics_generate", icon="MOD_FLUIDSIM")
        row.operator("hwt.physics_remove", text="", icon="TRASH")


operator_classes = (HWT_OT_clear_strokes, HWT_OT_physics_generate, HWT_OT_physics_mark, HWT_OT_physics_remove, HWT_OT_setup_uvs, HWT_OT_generate, HWT_OT_create_shape, HWT_OT_straighten_mask,
                    HWT_OT_select_water, HWT_OT_paint_switch)
# The water generator's sections.  They aren't registered as sidebar panels: Foundry's Object tab
# draws them for Water mesh objects (foundry_panel.draw_section).  Only the right-click brush
# popover is a real panel.
embedded_panels = (HWT_PT_main, HWT_PT_mask, HWT_PT_setup, HWT_PT_generate, HWT_PT_scene, HWT_PT_paint,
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
