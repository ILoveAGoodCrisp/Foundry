import math
import os
import random
import shutil
import time

import blf
import bmesh
import bpy
import gpu
import numpy as np
from bpy.props import BoolProperty, CollectionProperty, StringProperty
from gpu_extras.batch import batch_for_shader

from ..water import color_ui, water
from . import core, pathchoice, prefs, session, tiff_io, toolrun

LAYER_COLORS = (
    (1.0, 0.25, 0.25, 0.9),
    (0.3, 1.0, 0.3, 0.9),
    (0.35, 0.55, 1.0, 0.9),
    (0.95, 0.95, 0.95, 0.9),
)
UI_REGIONS = {"UI", "TOOLS", "HEADER", "TOOL_HEADER", "ASSET_SHELF", "ASSET_SHELF_HEADER", "FOOTER"}
LAYER_KEYS = {"ONE": 0, "TWO": 1, "THREE": 2, "FOUR": 3}
FLUSH_INTERVAL = 1.0 / 30.0
MAX_FLUSH_INTERVAL = 0.25    # never fewer than 4 refreshes a second while painting
FLUSH_BUDGET = 3.3           # refresh interval = 3.3x the refresh cost (~30% of the time)


WATER_CHANNEL_NAMES = ("Displacement", "Choppiness", "Foam", "Opacity")


MODE_LABELS = {"BLEND": "Blend", "WATER": "Water", "COLOR": "Water Color"}


def settings_of(context, mode="BLEND"):
    if mode == "WATER":
        return context.scene.hwt
    if mode == "COLOR":
        return context.scene.hwc
    return context.scene.hbp


def h2_level(target, s):
    """(alpha level 0-255, level index) for painting a Halo 2 base map with the selected layer, or
    None for a blend map.  Layers past the last detail map paint the last one."""
    levels = session.blend_levels(target)
    if not levels:
        return None
    i = min(int(getattr(s, "layer", 0)), len(levels) - 1)
    return levels[i], i


def _circle_points(cx, cy, r, n=64):
    return [(cx + r * math.cos(2 * math.pi * i / n), cy + r * math.sin(2 * math.pi * i / n), 0.0) for i in range(n + 1)]


KIND_TEXT = {"BLEND": "blend map", "WATER": "global shape texture", "COLOR": "water color texture"}
CREATE_OPS = {"BLEND": "hbp.create_blend_map", "WATER": "hwt.create_shape", "COLOR": "hwc.create"}


def _find_texture(material, kind):
    if kind == "BLEND":
        return session.find_blend_image(material)[0]
    if kind == "WATER":
        return water.find_global_shape(material)[0]
    return water.find_watercolor(material)[0]


def texture_status(context, kind):
    """Does any selected object's material have this kind of texture?

    -> (has_any, material_to_create_on or "", has_shader).  Materials count only when they
    use the matching Foundry node (terrain for blend maps, water for the water textures);
    the active material is preferred for creating."""
    shader = "terrain" if kind == "BLEND" else "water"
    candidates = []
    objs = list(context.selected_objects)
    act = context.active_object
    if act is not None and act not in objs:
        objs.insert(0, act)
    for o in objs:
        if o is None or o.type != "MESH":
            continue
        mats = [sl.material for sl in o.material_slots]
        if o is act and o.active_material is not None:
            mats.insert(0, o.active_material)
        for m in mats:
            if m is None or m in candidates:
                continue
            if session.foundry_group(m, shader) is None and not (kind == "BLEND" and session.h2_blend(m)):
                continue
            candidates.append(m)
    if any(_find_texture(m, kind) is not None for m in candidates):
        return True, "", True
    return False, (candidates[0].name if candidates else ""), bool(candidates)


def _selected_materials(context):
    out = []
    for o in [context.active_object] + list(context.selected_objects):
        if o is not None and o.type == "MESH":
            for sl in o.material_slots:
                if sl.material is not None and sl.material not in out:
                    out.append(sl.material)
    return out


class HBP_OT_need_texture(bpy.types.Operator):
    """This material has no texture of that kind yet: offer to create one"""
    bl_idname = "hbp.need_texture"
    bl_label = "Texture Missing"
    bl_options = {"INTERNAL"}

    kind: StringProperty(default="WATER", options={"HIDDEN", "SKIP_SAVE"})
    material: StringProperty(default="", options={"HIDDEN", "SKIP_SAVE"})

    def invoke(self, context, event):
        what = KIND_TEXT.get(self.kind, "texture")
        try:
            return context.window_manager.invoke_props_dialog(self, width=320, title="No %s yet" % what,
                                                              confirm_text="Create...")
        except TypeError:  # older Blender: no title / confirm_text
            return context.window_manager.invoke_props_dialog(self, width=320)

    def draw(self, context):
        col = self.layout.column(align=True)
        col.label(text="'%s' has no %s yet." % (self.material, KIND_TEXT.get(self.kind, "texture")), icon="ERROR")
        col.label(text="Create one now? You'll pick where to save it.")

    def execute(self, context):
        op = CREATE_OPS.get(self.kind)
        mod, name = op.split(".")
        try:
            getattr(getattr(bpy.ops, mod), name)("INVOKE_DEFAULT", material=self.material)
        except RuntimeError as ex:
            self.report({"ERROR"}, str(ex))
            return {"CANCELLED"}
        return {"FINISHED"}


def prompt_missing(op, context, kind):
    """If no selected material has this texture, ask to create one. -> True when prompted (caller stops)."""
    has, mat, has_shader = texture_status(context, kind)
    if has:
        return False
    if not mat:
        shader = "terrain" if kind == "BLEND" else "water"
        if not has_shader:
            note = next((n for n in (session.unconnected_note(m, shader) for m in _selected_materials(context)) if n), "")
            op.report({"ERROR"}, note or "Select an object whose material uses the Foundry %s shader" % shader)
            return True
        return False
    bpy.ops.hbp.need_texture("INVOKE_DEFAULT", kind=kind, material=mat)
    return True


class HBP_OT_paint(bpy.types.Operator):
    """Paint the blend map of the terrain material under the cursor"""
    bl_idname = "hbp.paint"
    bl_label = "Start Painting"

    mode: StringProperty(default="BLEND", options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def description(cls, context, props):
        if props.mode == "WATER":
            return "Paint the global shape texture of the water material under the cursor"
        if props.mode == "COLOR":
            return "Paint the water color texture of the water material under the cursor"
        return "Paint into the blend map of the material under the cursor (Sapien structure-painter rules)"

    def channel_names(self):
        if self.mode == "COLOR":
            return ("Color",) * 4
        return WATER_CHANNEL_NAMES if self.mode == "WATER" else core.CHANNEL_NAMES

    # ---------------------------------------------------------------- setup
    @classmethod
    def poll(cls, context):
        return (context.area is not None and context.area.type == "VIEW_3D"
                and context.mode != "EDIT_MESH" and not session.modal_running)

    def invoke(self, context, event):
        obj = context.active_object
        if obj is not None and obj.mode == "EDIT":
            self.report({"ERROR"}, "Leave Edit Mode before painting")
            return {"CANCELLED"}
        if self.mode in {"WATER", "COLOR"}:
            p = prefs.get(context)
            if p and p.game not in water.WATER_GAMES:
                self.report({"ERROR"}, "Water textures are for H3EK, ODSTEK and HREK projects (this is %s)" % p.game)
                return {"CANCELLED"}
        if not session.modal_running and prompt_missing(self, context, self.mode):
            return {"CANCELLED"}
        t0 = time.time()
        try:
            self.caches = session.build_caches(context)
        except Exception as ex:  # noqa: BLE001
            self.report({"ERROR"}, "Could not read mesh: %s" % ex)
            return {"CANCELLED"}
        if not self.caches:
            self.report({"ERROR"}, "Select the mesh object(s) to paint on")
            return {"CANCELLED"}
        if not any(c.uvs for c in self.caches):
            self.report({"ERROR"}, "Selected mesh has no UV map")
            return {"CANCELLED"}

        self.area = context.area
        self.window = context.window
        self.painting = False
        self.mouse = None
        self.mouse_region = None
        self.last = None
        self.last_pressure = 1.0
        self.remaining = 0.0
        self.stroke_names = set()
        self.cursor_r = settings_of(context, self.mode).radius_px
        self.last_flush = 0.0
        self.flush_cost = 0.0   # smoothed seconds one display refresh takes (big textures: more)
        self.hover = ""
        self.warned = set()
        self.material_lookup = {}
        self.failed_images = set()
        self.adjust = None
        self.blur = False          # current stroke is a blur stroke
        self.smear = False         # current stroke is a smear stroke
        self.smear_prev = {}       # image name -> texel centre of the previous smear dab
        self.shift_held = False    # for the cursor preview
        self.alt_held = False
        self.start_mode = context.mode
        self.h2 = None             # H2Blend of the material last under the cursor (header text)

        session.push_all(force=True)
        session.modal_running = True
        session.paint_mode = self.mode
        session.mode_request = ""
        self._draw = bpy.types.SpaceView3D.draw_handler_add(self.draw_cursor, (), "WINDOW", "POST_PIXEL")
        self._timer = context.window_manager.event_timer_add(FLUSH_INTERVAL, window=context.window)
        context.window_manager.modal_handler_add(self)
        self.update_header(context)
        n_tris = sum(len(c.tri_verts) for c in self.caches)
        self.report({"INFO"}, "%s painting on %d object(s), %d tris (%.1fs). Esc to stop" % (
            MODE_LABELS.get(self.mode, "Blend"), len(self.caches), n_tris, time.time() - t0))
        return {"RUNNING_MODAL"}

    def finish(self, context):
        if self.painting:
            self.end_stroke()
        session.push_all()
        session.modal_running = False
        session.paint_mode = session.mode_request = ""
        session.status_line = ""
        session.terrain_material_name = ""
        bpy.types.SpaceView3D.draw_handler_remove(self._draw, "WINDOW")
        context.window_manager.event_timer_remove(self._timer)
        try:
            self.area.header_text_set(None)
            self.area.tag_redraw()
        except ReferenceError:
            pass
        for a in context.screen.areas if context.screen else ():
            a.tag_redraw()

    # ---------------------------------------------------------------- helpers
    def region_at(self, event):
        """-> (window region, local coord) under the mouse or (None, None) if over UI."""
        mx, my = event.mouse_x, event.mouse_y
        try:
            regions = self.area.regions
        except ReferenceError:
            return None, None
        for r in regions:
            if r.type in UI_REGIONS and r.width > 1 and r.x <= mx < r.x + r.width and r.y <= my < r.y + r.height:
                return None, None
        for r in regions:
            if r.type == "WINDOW" and r.x <= mx < r.x + r.width and r.y <= my < r.y + r.height:
                return r, (mx - r.x, my - r.y)
        return None, None

    def lookup_material(self, material, s):
        key = material.name if material else None
        res = self.material_lookup.get(key)
        if res is None:
            if self.mode == "WATER":
                img, note = water.find_global_shape(material)
                uv = water.shape_uv_spec(prefs.get(bpy.context).game or "H3EK")
            elif self.mode == "COLOR":
                img, note = water.find_watercolor(material)
                uv = water.shape_uv_spec(prefs.get(bpy.context).game or "H3EK")
            else:
                img, uv, note = session.find_blend_image(material)
            res = (img.name if img else None, uv, note)
            self.material_lookup[key] = res
        return res

    def warn_once(self, msg):
        if msg not in self.warned:
            self.warned.add(msg)
            self.report({"WARNING"}, msg)

    def resolve(self, context, region, coord):
        """Ray-cast and find the paint target -> dict or None."""
        if self.mode == "BLEND":
            session.terrain_material_name = ""
        hit = session.raycast(self.caches, region, region.data, coord)
        if hit is None:
            self.hover = ""
            return None
        cache, tri, loc, _d = hit
        return self.resolve_at(context, region, cache, tri, loc, primary=True)

    def target_for(self, cache, tri):
        """(target, uv spec) for the material on this triangle, or None (seam dabs)."""
        mat = cache.material(tri)
        img_name, uv_name, _note = self.lookup_material(mat, None)
        if img_name is None or img_name in self.failed_images:
            return None
        image = bpy.data.images.get(img_name)
        if image is None:
            return None
        try:
            return session.get_target(image, self.mode), uv_name
        except Exception:  # noqa: BLE001
            self.failed_images.add(img_name)
            return None

    def resolve_at(self, context, region, cache, tri, loc, primary=False):
        mat = cache.material(tri)
        img_name, uv_name, note = self.lookup_material(mat, None)
        if img_name is None:
            if primary:
                unlinked = session.unconnected_note(mat, "terrain" if self.mode == "BLEND" else "water")
                self.hover = unlinked or "%s: no %s" % (mat.name if mat else "no material", {
                    "WATER": "global shape texture", "COLOR": "water color texture"}.get(self.mode, "blend map"))
            return None
        image = bpy.data.images.get(img_name)
        if image is None or img_name in self.failed_images:
            return None
        if note:
            self.warn_once("%s: %s" % (mat.name, note))
        try:
            target = session.get_target(image, self.mode)
        except Exception as ex:  # noqa: BLE001
            self.failed_images.add(img_name)
            self.warn_once("Cannot load %s: %s" % (img_name, ex))
            return None
        if getattr(target, "note", ""):
            self.warn_once(target.note)
        if self.mode == "BLEND" and session.blend_levels(target) and session.h2_default_base(image):
            if primary:
                self.hover = ("%s uses the template's default base map (%s): use Create Copy to paint "
                              "your own" % (mat.name if mat else "?", img_name))
            return None
        frame = session.surface_frame(cache, tri, loc, uv_name, (target.width, target.height), region, region.data,
                                      with_world=True)
        if frame is None:
            return None
        centre, j, wt = frame
        if primary:
            self.hover = "%s → %s" % (mat.name if mat else "?", img_name)
            if self.mode == "BLEND":
                session.terrain_material_name = mat.name
                self.h2 = session.h2_blend(mat) if session.blend_levels(target) else None
        return {"target": target, "centre": centre, "j": j, "wt": wt, "cache": cache, "tri": tri, "loc": loc}

    # ---------------------------------------------------------------- painting
    def dab(self, context, region, coord, pressure, direction):
        s = settings_of(context, self.mode)
        info = self.resolve(context, region, coord)
        if info is None:
            return
        target, centre, j = info["target"], info["centre"], info["j"]

        p_size = pressure if s.use_pressure_size else 1.0
        p_opac = pressure if s.use_pressure_opacity else 1.0
        r_px = s.radius_px * p_size
        r_tex = s.radius_tex * p_size
        angle = s.angle
        if s.follow_stroke and direction is not None:
            angle += math.atan2(direction[1], direction[0])
        if s.angle_jitter > 0:
            angle += random.uniform(-s.angle_jitter, s.angle_jitter)

        m = session.brush_matrix(s, j, r_px, r_tex, angle)
        self.cursor_r = session.screen_radius(s, j, s.radius_px, s.radius_tex)
        self.apply_dab(s, target, centre, m, p_opac, key=target.image_name)

        if getattr(s, "paint_across_seams", False):
            self.seam_dabs(s, region, info, m, r_px, r_tex, angle, p_opac)

    def seam_dabs(self, s, region, info, m, r_px, r_tex, angle, p_opac):
        """Carry the dab over UV seams: the same brush, on every piece of surface it reaches that
        lies elsewhere in the texture (or in another texture)."""
        target, centre = info["target"], info["centre"]
        try:
            brush_to_tex = np.linalg.inv(np.asarray(m, dtype=np.float64))
        except np.linalg.LinAlgError:
            return
        world = np.asarray(info["wt"], dtype=np.float64) @ brush_to_tex   # brush unit -> world (3x2)
        radius = 1.5 * float(max(np.linalg.norm(world[:, 0]), np.linalg.norm(world[:, 1])))  # 1.5: square brushes
        if not radius > 0.0:
            return
        r_tex_primary = 1.0 / math.sqrt(max(abs(np.linalg.det(m)), 1e-12))

        def tol(t):
            return max(1.5, 0.3 * r_tex_primary * t.width / max(target.width, 1))

        extra = session.seam_dabs(self.caches, info["cache"], info["tri"], info["loc"], radius, target, centre,
                                  tol, self.target_for)
        for cache, tri, pt, t2, uv_name, c2 in extra:
            frame = session.surface_frame(cache, tri, pt, uv_name, (t2.width, t2.height), region, region.data)
            if frame is None:
                continue
            _c, j2 = frame
            m2 = session.brush_matrix(s, j2, r_px, r_tex, angle)
            c2 = (float(c2[0]), float(c2[1]))
            self.apply_dab(s, t2, c2, m2, p_opac, key=self._seam_key(t2, c2, m2) if self.smear else None)

    def _seam_key(self, target, centre, m):
        """Smear needs the previous dab of the same piece: the nearest earlier seam spot on this image
        within reach, else a new piece."""
        reach = 2.0 / math.sqrt(max(abs(np.linalg.det(np.asarray(m, dtype=np.float64))), 1e-12))
        best = None
        for k, prev in self.smear_prev.items():
            if isinstance(k, tuple) and k[0] == target.image_name:
                d = math.hypot(centre[0] - prev[0], centre[1] - prev[1])
                if d < reach and (best is None or d < best[0]):
                    best = (d, k)
        return best[1] if best else (target.image_name, len(self.smear_prev))

    def apply_dab(self, s, target, centre, m, p_opac, key=None):
        if target.image_name not in self.stroke_names:
            target.history.begin(target.buf)
            self.stroke_names.add(target.image_name)
        level = h2_level(target, s) if self.mode == "BLEND" else None
        if self.smear:
            rows = self.smear_dab(s, target, centre, m, p_opac, key)
        elif self.blur and level is not None:   # a base map: only its alpha (its RGB is the colour)
            rows = core.blur_dab(target.buf, centre, m, self.value_fn, s.blur_strength * p_opac, 3,
                                 s.blur_radius, chans=[3])
        elif self.blur:
            chans = color_ui.paint_channels(s) if self.mode == "COLOR" else None
            rows = core.blur_dab(target.buf, centre, m, self.value_fn, s.blur_strength * p_opac,
                                 int(getattr(s, "layer", 0)), s.blur_radius, getattr(s, "blur_all_channels", True),
                                 chans=chans)
        elif self.mode == "COLOR":
            rows = core.dab_color(target.buf, centre, m, self.value_fn, s.opacity * p_opac, tuple(s.color), s.blend,
                                  stroke=None if s.accumulate else target.history.stroke_buffers(),
                                  lock_alpha=s.lock_alpha)
        elif self.mode == "WATER":
            rows = core.dab_value(target.buf, centre, m, self.value_fn, s.opacity * p_opac, int(s.layer),
                                  s.paint_value, stroke=target.history.stroke_buffers())
        elif level is not None:
            rows = core.dab_value(target.buf, centre, m, self.value_fn, s.opacity * p_opac, 3,
                                  level[0] * 100.0 / 255.0, stroke=target.history.stroke_buffers())
        else:
            rows = core.dab(target.buf, centre, m, self.value_fn, s.opacity * p_opac, int(s.layer),
                            stroke=target.history.stroke_buffers())
        if rows is not None:
            target.history.touch(rows)
            target.mark_rows(rows)
            target.unsaved = True

    def smear_dab(self, s, target, centre, m, p_opac, key=None):
        """Drag the texture along the stroke: needs the previous dab's spot on the same image
        (per seam piece when painting across seams)."""
        key = target.image_name if key is None else key
        prev = self.smear_prev.get(key)
        self.smear_prev[key] = centre
        if prev is None:
            return None
        delta = (centre[0] - prev[0], centre[1] - prev[1])
        try:
            r_tex = 1.0 / math.sqrt(abs(np.linalg.det(np.asarray(m, dtype=np.float64))))
        except (ZeroDivisionError, ValueError):
            return None
        if math.hypot(*delta) > 2.0 * r_tex or math.hypot(*delta) < 1e-6:
            return None  # jumped to another UV island (or didn't move)
        if self.mode == "COLOR":
            chans = color_ui.paint_channels(s)
        elif self.mode == "BLEND" and session.blend_levels(target):
            chans = [3]
        elif s.smear_all_channels:
            chans = [0, 1, 2, 3]
        else:
            chans = [int(s.layer)]
        return core.smear_dab(target.buf, centre, m, self.value_fn, s.smear_strength * p_opac, delta, chans)

    def begin_stroke(self, context, region, coord, pressure, blur=False, smear=False):
        self.painting = True
        self.blur = blur
        self.smear = smear and not blur
        self.smear_prev = {}
        self.stroke_names = set()
        self.stroke_region = region
        self.stroke_settings = settings_of(context, self.mode)
        self.value_fn = session.make_value_fn(self.stroke_settings)
        self.last = coord
        self.last_pressure = pressure
        self.remaining = self.spacing(context)
        self.dab(context, region, coord, pressure, None)
        self.flush(force=True)

    def spacing(self, context):
        s = settings_of(context, self.mode)
        return max(1.0, s.spacing / 100.0 * 2.0 * max(self.cursor_r, 0.5))

    def stroke_to(self, context, coord, pressure):
        lx, ly = self.last
        dx, dy = coord[0] - lx, coord[1] - ly
        seg = math.hypot(dx, dy)
        if seg <= 0:
            return
        ux, uy = dx / seg, dy / seg
        travelled = 0.0
        p0 = self.last_pressure
        while seg - travelled >= self.remaining:
            travelled += self.remaining
            f = travelled / seg
            pt = (lx + ux * travelled, ly + uy * travelled)
            self.dab(context, self.stroke_region, pt, p0 + (pressure - p0) * f, (ux, uy))
            self.remaining = self.spacing(context)
        self.remaining -= seg - travelled
        self.last = coord
        self.last_pressure = pressure

    def end_stroke(self):
        self.painting = False
        changed = []
        for name in self.stroke_names:
            t = session.targets.get(name)
            if not t:
                continue
            aux = None
            if getattr(t, "kind", "BLEND") in session.MANUAL_KINDS and t.history.in_stroke:
                snap, tmax = t.history.stroke_buffers()
                paint = None
                if self.mode == "WATER" and not self.blur and not self.smear and tmax is not None:
                    st = self.stroke_settings
                    paint = (int(st.layer), int(round(st.paint_value * 2.55)), tmax)
                aux = session.record_manual(t, snap, paint)
            if t.history.end(t.buf):
                changed.append(name)
                t.history.attach(aux)
        session.record_stroke(changed)
        self.stroke_names = set()
        self.flush(force=True)
        self.redraw_all(full=True)   # sidebars / Properties: modified counts, status

    def flush(self, force=False):
        now = time.time()
        # Sending pixels to Blender costs the whole image every time (2048+ maps take tens of ms),
        # so refresh less often on big textures: at most ~30% of the time goes to refreshing and
        # the rest stays free for painting, so strokes keep up with the cursor.
        prev = getattr(self, "flush_cost", 0.0)
        interval = max(FLUSH_INTERVAL, min(MAX_FLUSH_INTERVAL, FLUSH_BUDGET * prev))
        if not force and now - self.last_flush < interval:
            return
        t0 = time.perf_counter()
        pushed = False
        for t in session.targets.values():
            if t.display_dirty:
                t.push()
                pushed = True
        if pushed:
            cost = time.perf_counter() - t0
            self.flush_cost = cost if prev == 0.0 else 0.7 * prev + 0.3 * cost
            self.redraw_all(full=not self.painting)
        self.last_flush = time.time()

    def redraw_all(self, full=True):
        """full: whole 3D Views, Image Editors and Properties editors (sidebars, counters, status).
        Otherwise just the viewports and image canvases, for the pixel pushes during a stroke."""
        scr = bpy.context.screen
        if not scr:
            return
        for a in scr.areas:
            if a.type not in {"VIEW_3D", "IMAGE_EDITOR", "PROPERTIES"}:
                continue
            if full:
                a.tag_redraw()
            elif a.type != "PROPERTIES":
                for r in a.regions:
                    if r.type == "WINDOW":
                        r.tag_redraw()

    # ---------------------------------------------------------------- UI
    def update_header(self, context):
        s = settings_of(context, self.mode)
        size = ("%d px" % s.radius_px) if s.size_mode == "VIEW" else ("%.1f texels" % s.radius_tex)
        if self.mode == "WATER":
            what = "Water Paint  |  %s → %d%% at %d%% strength" % (
                self.channel_names()[int(s.layer)], s.paint_value, s.opacity)
        elif self.mode == "COLOR":
            c = s.color
            what = "Water Color  |  #%02X%02X%02X  %s at %d%%%s" % (
                round(c[0] * 255), round(c[1] * 255), round(c[2] * 255),
                core_blend_label(s.blend), s.opacity, "  (alpha locked)" if s.lock_alpha else "")
        elif self.h2 is not None:
            i = min(int(s.layer), len(self.h2.levels) - 1)
            what = "Terrain Painter (Halo 2)  |  Detail %d (%s, base map alpha %d)  |  Strength %d%%" % (
                i + 1, self.h2.details[i], self.h2.levels[i], s.opacity)
        else:
            what = "Terrain Painter  |  Layer %d (%s)  |  Opacity %d%%" % (
                int(s.layer) + 1, self.channel_names()[int(s.layer)], s.opacity)
        lmb = "LMB smear" if s.tool == "SMEAR" else "LMB paint · Alt+LMB smear"
        keys = ("X swap colours · S sample" if self.mode == "COLOR" else
                "1-%d detail" % len(self.h2.levels) if self.h2 is not None else "1-4 layer")
        txt = what + "  |  Radius %s  |  %s  |  %s · Shift+LMB blur · Ctrl+drag ←→ size, ↑↓ hardness · RMB brush menu · %s · Ctrl+Z undo · Esc exit" % (size, self.hover or "—", lmb, keys)
        session.status_line = self.hover
        if txt != getattr(self, "_header_text", None):     # unchanged text: no header redraw
            self._header_text = txt
            try:
                self.area.header_text_set(txt)
            except ReferenceError:
                pass
        # The sidebar shows the hover line, the material's layers and the brush values: redraw it
        # only when one of those changed (the viewport redraws on its own, see redraw_cursor)
        key = (txt, session.terrain_material_name, getattr(s, "hardness", None), getattr(s, "falloff", None))
        if key != getattr(self, "_sidebar_key", None):
            self._sidebar_key = key
            self.redraw_panels()

    def redraw_panels(self):
        """The 3D View sidebar(s) only (the painter's panels), not the viewport."""
        scr = bpy.context.screen
        for a in scr.areas if scr else ():
            if a.type == "VIEW_3D":
                for r in a.regions:
                    if r.type == "UI":
                        r.tag_redraw()

    def draw_cursor(self):
        ctx = bpy.context
        if self.mouse is None or self.mouse_region is None:
            return
        try:
            if ctx.region is None or ctx.region.as_pointer() != self.mouse_region.as_pointer():
                return
        except ReferenceError:
            return
        s = settings_of(ctx, self.mode)
        x, y = self.mouse
        if self.mode == "COLOR":
            col = (s.color[0], s.color[1], s.color[2], 0.95)
        else:
            col = LAYER_COLORS[int(s.layer)]
        blurring = (self.painting and self.blur) or (not self.painting and self.shift_held)
        smearing = not blurring and ((self.painting and self.smear) or
                                     (not self.painting and (self.alt_held or s.tool == "SMEAR")))
        if blurring and self.mode != "COLOR":
            col = (0.85, 0.85, 0.85, 0.9) if s.blur_all_channels else (col[0], col[1], col[2], 0.55)
        shader = gpu.shader.from_builtin("POLYLINE_UNIFORM_COLOR")
        gpu.state.blend_set("ALPHA")
        shader.bind()
        shader.uniform_float("viewportSize", (ctx.region.width, ctx.region.height))
        shader.uniform_float("lineWidth", 1.5)
        rings = [(self.cursor_r, col)]
        if s.falloff != "CONSTANT" and 0.02 < s.hardness < 0.999:
            rings.append((self.cursor_r * s.hardness, (col[0], col[1], col[2], 0.4)))
        for radius, c in rings:
            batch = batch_for_shader(shader, "LINE_STRIP", {"pos": _circle_points(x, y, radius)})
            shader.uniform_float("color", c)
            batch.draw(shader)
        if (blurring or smearing) and self.adjust is None:
            if self.mode == "COLOR":
                what = "RGB" if s.lock_alpha else "RGBA"
            elif self.h2 is not None:
                what = "base map alpha"
            elif blurring:
                what = "all channels" if s.blur_all_channels else self.channel_names()[int(s.layer)]
            else:
                what = "all channels" if s.smear_all_channels else self.channel_names()[int(s.layer)]
            blf.size(0, 13)
            blf.color(0, 1.0, 1.0, 1.0, 0.9)
            blf.position(0, x + self.cursor_r + 8, y - 6, 0)
            blf.draw(0, "%s (%s)" % ("Blur" if blurring else "Smear", what))
        if self.adjust is not None:
            if self.adjust["axis"] == "Y":
                label = ("Falloff: Constant (hard)" if s.falloff == "CONSTANT"
                         else "Hardness %d%%  (%s)" % (round(s.hardness * 100), s.falloff.title()))
            elif s.size_mode == "VIEW":
                label = "Radius %d px" % s.radius_px
            else:
                label = "Radius %.1f texels" % s.radius_tex
            blf.size(0, 14)
            blf.color(0, 1.0, 1.0, 1.0, 0.95)
            blf.position(0, x + self.cursor_r + 8, y - 6, 0)
            blf.draw(0, label)
        gpu.state.blend_set("NONE")

    # ---------------------------------------------------------------- ctrl-drag adjust
    def begin_adjust(self, s, event, region, coord):
        self.adjust = {
            "anchor": (event.mouse_x, event.mouse_y),
            "radius_px": s.radius_px,
            "radius_tex": s.radius_tex,
            "cursor_r": self.cursor_r,
            "hardness": 1.0 if s.falloff == "CONSTANT" else s.hardness,
            "falloff": s.falloff if s.falloff != "CONSTANT" else "SMOOTH",
            "axis": None,
        }
        self.mouse, self.mouse_region = coord, region

    def drag_adjust(self, context, event):
        s = settings_of(context, self.mode)
        a = self.adjust
        dx = event.mouse_x - a["anchor"][0]
        dy = event.mouse_y - a["anchor"][1]
        if a["axis"] is None:
            if math.hypot(dx, dy) < 6:
                return
            a["axis"] = "X" if abs(dx) >= abs(dy) else "Y"  # lock to the first direction moved
        if a["axis"] == "X":
            f = 2.0 ** (dx / 200.0)
            if s.size_mode == "VIEW":
                s.radius_px = max(1, min(4000, int(round(a["radius_px"] * f))))
                self.cursor_r = s.radius_px
            else:
                s.radius_tex = max(0.5, min(8192.0, a["radius_tex"] * f))
                self.cursor_r = a["cursor_r"] * f
        else:
            h = min(1.0, max(0.0, a["hardness"] + dy / 250.0))
            if h >= 0.999:
                s.falloff = "CONSTANT"  # fully hard = Sapien's brush
            else:
                if s.falloff == "CONSTANT":
                    s.falloff = a["falloff"]
                s.hardness = h
        self.update_header(context)
        self.redraw_cursor()

    def end_adjust(self, context):
        self.adjust = None
        self.update_header(context)
        self.redraw_cursor()

    # ---------------------------------------------------------------- modal
    def modal(self, context, event):
        try:
            self.area.type
        except ReferenceError:
            self.finish(context)
            return {"CANCELLED"}
        if self.area.type != "VIEW_3D":
            self.finish(context)
            return {"CANCELLED"}

        if context.mode != self.start_mode:
            # e.g. Tab into Edit Mode: the mesh can change, so stop painting
            self.finish(context)
            return {"FINISHED"}

        req = session.mode_request
        if req and req != self.mode and not self.painting and self.adjust is None:
            self.switch_mode(context, req)

        s = settings_of(context, self.mode)
        et, ev = event.type, event.value

        if et in {"LEFT_SHIFT", "RIGHT_SHIFT"}:
            self.shift_held = ev == "PRESS"
            self.update_header(context)
            self.redraw_cursor()
            return {"PASS_THROUGH"}

        if et in {"LEFT_ALT", "RIGHT_ALT"}:
            self.alt_held = ev == "PRESS"
            self.redraw_cursor()
            return {"PASS_THROUGH"}

        if et == "TIMER":
            self.flush()
            return {"PASS_THROUGH"}

        if et == "ESC" and ev == "PRESS":
            self.finish(context)
            return {"FINISHED"}

        region, coord = self.region_at(event)

        if et in {"LEFT_CTRL", "RIGHT_CTRL"}:
            if ev == "PRESS" and self.adjust is None and not self.painting and region is not None:
                self.begin_adjust(s, event, region, coord)
                return {"RUNNING_MODAL"}
            if ev == "RELEASE" and self.adjust is not None:
                self.end_adjust(context)
                return {"RUNNING_MODAL"}

        if self.adjust is not None and et in {"MOUSEMOVE", "INBETWEEN_MOUSEMOVE"}:
            if not event.ctrl:  # Ctrl released while Blender didn't have focus
                self.end_adjust(context)
            else:
                self.drag_adjust(context, event)
                return {"RUNNING_MODAL"}

        if et in {"MOUSEMOVE", "INBETWEEN_MOUSEMOVE"}:
            if self.painting:
                if region is not None and region.as_pointer() == self.stroke_region.as_pointer():
                    self.stroke_to(context, coord, event.pressure)
                    self.mouse = coord
                self.flush()
                self.redraw_cursor()
                return {"RUNNING_MODAL"}
            prev_region = self.mouse_region
            self.mouse = coord
            self.mouse_region = region
            if region is not None and et == "MOUSEMOVE":
                info = self.resolve(context, region, coord)
                if info is not None:
                    self.cursor_r = session.screen_radius(s, info["j"], s.radius_px, s.radius_tex)
                self.update_header(context)
            if region is not None or prev_region is not None:
                self.redraw_cursor()
            return {"PASS_THROUGH"}

        if et == "LEFTMOUSE":
            if ev == "PRESS" and region is not None and not event.ctrl:
                self.mouse, self.mouse_region = coord, region
                self.begin_stroke(context, region, coord, event.pressure, blur=event.shift,
                                  smear=event.alt or s.tool == "SMEAR")
                self.update_header(context)
                return {"RUNNING_MODAL"}
            if ev == "RELEASE" and self.painting:
                self.end_stroke()
                return {"RUNNING_MODAL"}
            return {"PASS_THROUGH"}

        if self.painting:
            return {"RUNNING_MODAL"}  # ignore other input mid-stroke
        if region is None:
            return {"PASS_THROUGH"}  # over the sidebar / header: Blender's UI handles it

        if et == "RIGHTMOUSE" and ev == "PRESS" and not (event.ctrl or event.alt or event.shift):
            if self.adjust is not None:
                self.end_adjust(context)
            bpy.ops.wm.call_panel(name={"WATER": "HWT_PT_quick", "COLOR": "HWC_PT_quick"}.get(self.mode, "HBP_PT_quick"),
                                  keep_open=True)
            return {"RUNNING_MODAL"}

        if ev == "PRESS":
            if self.mode == "COLOR" and not (event.ctrl or event.alt or event.shift or event.oskey):
                if et == "X":
                    a, b = tuple(s.color), tuple(s.secondary_color)
                    s.color, s.secondary_color = b, a
                    self.update_header(context)
                    self.redraw_cursor()
                    return {"RUNNING_MODAL"}
                if et == "S":
                    self.sample_color(context, region, coord)
                    return {"RUNNING_MODAL"}
            if et in LAYER_KEYS and self.mode != "COLOR" and not (event.ctrl or event.alt or event.shift):
                s.layer = str(LAYER_KEYS[et])
                self.update_header(context)
                self.redraw_cursor()
                return {"RUNNING_MODAL"}
            if et in {"LEFT_BRACKET", "RIGHT_BRACKET"}:
                f = 1.0 / 1.15 if et == "LEFT_BRACKET" else 1.15
                if s.size_mode == "VIEW":
                    s.radius_px = max(1, int(round(s.radius_px * f + (0.5 if f > 1 else -0.5))))
                else:
                    s.radius_tex = max(0.5, s.radius_tex * f)
                self.cursor_r *= f
                self.update_header(context)
                self.redraw_cursor()
                return {"RUNNING_MODAL"}
            if et == "Z" and (event.ctrl or event.oskey):
                ok = session.redo() if event.shift else session.undo()
                if not ok:
                    self.report({"INFO"}, "Nothing to %s" % ("redo" if event.shift else "undo"))
                self.redraw_all()
                return {"RUNNING_MODAL"}

        # navigation (MMB, wheel, numpad, trackpad, NDOF) and everything else
        return {"PASS_THROUGH"}

    def redraw_cursor(self):
        """The viewport region(s) the cursor is drawn in (now and before), not the whole area: tagging
        the area would redraw the sidebar's panels on every mouse move."""
        regions = [r for r in (getattr(self, "mouse_region", None), getattr(self, "_cursor_region", None))
                   if r is not None]
        self._cursor_region = getattr(self, "mouse_region", None)
        try:
            if not regions:
                self.area.tag_redraw()
                return
            seen = set()
            for r in regions:
                ptr = r.as_pointer()
                if ptr not in seen:
                    seen.add(ptr)
                    r.tag_redraw()
        except ReferenceError:
            try:
                self.area.tag_redraw()
            except ReferenceError:
                pass

    def switch_mode(self, context, mode):
        """Swap what the running painter paints (Paint panel buttons) without stopping it."""
        session.mode_request = ""
        if (mode in {"WATER", "COLOR"}) != (self.mode in {"WATER", "COLOR"}):
            return  # blend <-> water switches go through Esc
        self.mode = mode
        session.paint_mode = mode
        self.material_lookup = {}
        self.failed_images = set()
        self.hover = ""
        self.smear_prev = {}
        self.cursor_r = settings_of(context, mode).radius_px
        self.update_header(context)
        self.redraw_cursor()
        session.redraw_views()

    def sample_color(self, context, region, coord):
        """S: pick the texture's colour under the cursor as the primary colour."""
        info = self.resolve(context, region, coord)
        if info is None:
            return
        buf = info["target"].buf
        h, w = buf.shape[:2]
        x = int(math.floor(info["centre"][0])) % w
        y = int(math.floor(info["centre"][1])) % h
        px = buf[y, x]
        s = settings_of(context, self.mode)
        s.color = (float(px[0]) / 255.0, float(px[1]) / 255.0, float(px[2]) / 255.0)
        self.report({"INFO"}, "Sampled #%02X%02X%02X (alpha %d)" % (px[0], px[1], px[2], px[3]))
        self.update_header(context)
        self.redraw_cursor()


def core_blend_label(mode):
    return next((it[1] for it in core.BLEND_MODES if it and it[0] == mode), mode.title())


def _current_path(img):
    t = session.targets.get(img.name)
    return t.filepath if t else session.image_abspath(img)


def own_folder_path(context, img, mode="BLEND", kit=None):
    """Where a blend map (or Halo 2 base map) that is a .tif in the kit's data folder exports: in place.
    '' otherwise (it goes to the export folder), and always for the water textures."""
    if mode != "BLEND":
        return ""
    p = kit if kit is not None else prefs.get(context)
    cur = _current_path(img)
    if not cur or not p or toolrun.data_relative(cur, prefs.data_dir(p)) is None:
        return ""
    custom = prefs.custom_export_folder(context, mode)
    if custom and not prefs.directly_in(cur, custom):
        return ""       # a folder was chosen with the folder button: it's copied there instead
    return cur if os.path.splitext(cur)[1].lower() in session.TIFF_EXTS else ""


def needs_export_folder(context, mode="BLEND"):
    """Does any texture an export would write need the bitmaps export folder?"""
    kit = prefs.get(context)
    return any(not own_folder_path(context, img, mode, kit) for img in _export_candidates(context, mode))


def _copy_conflicts(context, mode, folder):
    """File names an export would copy over: textures stored outside the export folder whose name is
    already taken there, by a .tif or by a bitmap tag of that name."""
    out = []
    p = prefs.get(context)
    for img in _export_candidates(context, mode):
        cur = _current_path(img)
        if own_folder_path(context, img, mode):
            continue
        if not folder or (cur and prefs.directly_in(cur, folder)):
            continue
        name = os.path.basename(cur) if cur else img.name
        dest = os.path.normpath(os.path.join(folder, name))
        stem, ext = os.path.splitext(dest)
        if ext.lower() not in session.TIFF_EXTS:
            ext = os.path.splitext(cur)[1] if cur and os.path.splitext(cur)[1].lower() in session.TIFF_EXTS else ".tif"
            dest = stem + ext
        if cur and os.path.normcase(cur) == os.path.normcase(dest):
            continue
        if os.path.exists(dest):
            out.append(os.path.basename(dest))
            continue
        # no .tif there, but a bitmap tag of that name (made from a texture since moved or deleted)
        rel = toolrun.data_relative(dest, prefs.data_dir(p)) if p else None
        tags = getattr(p, "tags", "") if p else ""
        if rel and tags:
            tag = os.path.join(tags, os.path.splitext(rel)[0] + ".bitmap")
            if os.path.isfile(tag):
                out.append(os.path.basename(tag))
    return out


def export_clashes(context, mode):
    """_copy_conflicts for the panels: looked up on disk at most every few seconds."""
    folder = prefs.export_folder(context, mode)
    if not folder:
        return []
    imgs = _export_candidates(context, mode)
    key = ("clashes", mode, folder, tuple((i.name, _current_path(i)) for i in imgs),
           prefs.custom_export_folder(context, mode))
    return prefs._cached_disk(key, lambda: _copy_conflicts(context, mode, folder))


def _export_candidates(context, mode="BLEND"):
    """Modified images of this kind, plus every one used by the selected meshes."""
    s = settings_of(context, mode)
    images = {}
    for t in session.unsaved_targets(mode):
        img = t.image
        if img is not None:
            images[img.name] = img
    for o in context.selected_objects:
        if o.type != "MESH":
            continue
        if mode in {"WATER", "COLOR"} and not water.is_water_object(o):
            continue
        for slot in o.material_slots:
            if mode == "WATER":
                img, _note = water.find_global_shape(slot.material)
            elif mode == "COLOR":
                img, _note = water.find_watercolor(slot.material)
            else:
                img, _uv, _note = session.find_blend_image(slot.material)
                if img is not None and img.name in session.h2_levels and session.h2_default_base(img):
                    continue      # the shared default base map: never exported over
            if img is not None:
                images[img.name] = img
    return list(images.values())


# Tag settings for each kind of painted texture.  Tool's defaults for a new bitmap tag are a
# Diffuse Map with an sRGB curve, which suits the water color but not the data textures:
# blend maps and global shapes are read by the shaders as plain numbers, so they need a linear
# curve (source gamma 1.0).
TAG_USAGE = {"BLEND": "Blend Map (linear for terrains)", "WATER": "Diffuse Map", "COLOR": "Diffuse Map"}
DATA_KINDS = {"BLEND", "WATER"}


def _foundry_import(suffix):
    name = prefs._foundry_pkg_name()
    if not name:
        return None
    try:
        import importlib
        return importlib.import_module(name + "." + suffix)
    except Exception:  # noqa: BLE001
        return None


UNCOMPRESSED_FORMAT = "24-bit Color + 8-bit Alpha"


def foundry_export(context, image, path, kind, uncompressed=False):
    """Hand a saved TIFF to Foundry's bitmap exporter (tools.export_bitmaps.export_bitmap): it
    records the data path on the image and writes the .bitmap tag (usage, gamma, curve, format),
    exactly as Foundry's own Export Bitmap does.  Our textures always export with the usage and
    curve their shaders expect: blend maps and global shapes linear, the water color by its colour
    space, unless a usage was picked in Foundry's image settings.  The Tool import itself is
    queued to run in the background (Foundry's Tool runner) and its result is checked with
    Foundry's validate_bitmap_export.  -> '' or an error message."""
    eb = _foundry_import("tools.export_bitmaps")
    u = _foundry_import("utils")
    bu = _foundry_import("bitmap_usage")
    bm = _foundry_import("tags.bitmap")
    if eb is None or u is None or bu is None or not hasattr(eb, "export_bitmap"):
        return "Foundry's bitmap exporter wasn't found"

    class _Batch:   # export_bitmap(import_batch=...) writes the tag and leaves Tool to us
        def __init__(self, game):
            self.game, self.entries = game, []

        def add(self, img, bitmap_path):
            self.entries.append(str(bitmap_path))

    batch = _Batch(u.get_game())
    # A plain copy loaded from the TIFF on disk: the painter uploads pixels for display, which makes
    # Blender treat the image as packed, and Foundry would then re-save it from those pixels.
    proxy = bpy.data.images.load(path, check_existing=False)
    try:
        proxy.alpha_mode = image.alpha_mode
        try:
            from ..terrain.terrain_mat import _copy_nwo
            _copy_nwo(image, proxy)
        except Exception:  # noqa: BLE001
            pass
        h2_base = kind == "BLEND" and image.name in session.h2_levels
        proxy.colorspace_settings.name = ("Non-Color" if kind in DATA_KINDS and not h2_base
                                          else image.colorspace_settings.name)
        p = prefs.get(context)
        proxy.nwo.filepath = toolrun.data_relative(path, p.data) or ""
        proxy.nwo.reexport_tiff = False
        chosen = "default"
        try:
            chosen = bu.image_bitmap_type(image)
        except Exception:  # noqa: BLE001
            pass
        if chosen in {"default", "usage:default"}:
            # a Halo 2 base map is the terrain's colour (+ the detail blend in alpha), not a blend map
            # (Halo 2's usage menu is the classic one: its plain diffuse usage is "usage:default")
            proxy.nwo.bitmap_type = "usage:default" if h2_base else TAG_USAGE.get(kind, "Diffuse Map")
        with u.ExportManager():
            eb.export_bitmap(proxy, None, import_batch=batch)
        if not batch.entries:
            return "Foundry didn't make a bitmap tag for it"
        image.nwo.filepath = proxy.nwo.filepath
    except Exception as ex:  # noqa: BLE001
        return "Foundry couldn't export it: %s" % ex
    finally:
        try:
            bpy.data.images.remove(proxy)
        except Exception:  # noqa: BLE001
            pass

    tag_rel = batch.entries[0]
    if kind == "BLEND" and image.name in session.h2_levels:
        for msg in point_h2_shaders(context, image, tag_rel):
            toolrun._write_log([msg.lstrip("!")], "warning" if msg.startswith("!") else "info")
    if uncompressed and bm is not None:
        try:
            with bm.BitmapTag(path=tag_rel) as tag:
                if len(tag.block_usage_override):
                    tag._set_enum(tag.block_usage_override[0], "bitmap format", UNCOMPRESSED_FORMAT)
        except Exception as ex:  # noqa: BLE001
            return "couldn't set the uncompressed format: %s" % ex
    try:
        runner = u.prepare_tool(bu.bitmap_import_command(os.path.splitext(tag_rel)[0], batch.game), False, True)
    except Exception as ex:  # noqa: BLE001
        return "couldn't start Tool: %s" % ex
    name = image.name
    tag_abs = os.path.join(prefs.get(context).tags or "", tag_rel)

    def check(ex):
        if ex is not None:
            return "Tool failed: %s" % ex
        if not os.path.isfile(tag_abs):
            return "Tool didn't create %s" % os.path.basename(tag_abs)
        img = bpy.data.images.get(name)
        if img is not None and hasattr(eb, "validate_bitmap_export"):
            try:
                eb.validate_bitmap_export(img, tag_rel)
            except Exception as vex:  # noqa: BLE001
                return str(vex)
        return ""

    toolrun.enqueue_runner(os.path.basename(path), runner, check)
    return ""


def point_h2_shaders(context, image, bitmap_rel):
    """After a Halo 2 base map is exported to a (possibly new) bitmap tag, make the .shader tags of
    the materials that use it reference that tag as their base_map, so the painting shows in game.
    Shaders already pointing there are left alone.  -> log lines ("!" first: a warning)."""
    sh = _foundry_import("tags.shader")
    if sh is None or not hasattr(sh, "EmptyShaderTag"):
        return ["!Foundry's tag reader wasn't found, so no shader was pointed at %s" % bitmap_rel]
    bitmap_rel = os.path.splitext(str(bitmap_rel))[0] + ".bitmap"
    want = bitmap_rel.replace("/", "\\").lower()
    out, done = [], set()
    for mat in bpy.data.materials:
        h2 = session.h2_blend(mat)
        if h2 is None:
            continue
        node = session.h2_param_image(mat, h2, "base_map")
        if node is None or node.image != image:
            continue
        rel = (getattr(getattr(mat, "nwo", None), "shader_path", "") or "").strip()
        if not rel:
            out.append("!%s has no shader tag path in Foundry's material properties, so its shader still "
                       "uses the old base map" % mat.name)
            continue
        if not os.path.splitext(rel)[1]:
            rel += ".shader"
        key = rel.replace("/", "\\").lower()
        if key in done:
            continue
        done.add(key)
        try:
            with sh.EmptyShaderTag(path=rel) as tag:
                block = tag.tag.root().field("parameters").as_block()
                row = next((r for r in block if str(r.field("name").value) == "base_map"), None)
                if row is None:
                    row = block[block.add()]
                    row.field("name").set("base_map")
                    row.field("type").set(0)          # bitmap
                    tag.tag_has_changes = True
                ref = tag.reference(row, "bitmap")
                old = (ref.RelativePath + "." + ref.Extension) if ref is not None and ref.RelativePath else ""
                if old.replace("/", "\\").lower() == want:
                    continue
                tag.set_reference(row, "bitmap", bitmap_rel)
            out.append("%s: base_map now uses %s (was %s)" % (os.path.basename(rel), bitmap_rel, old or "the default"))
        except Exception as ex:  # noqa: BLE001
            out.append("!Couldn't point %s at %s: %s" % (os.path.basename(rel), bitmap_rel, ex))
    return out


def _layered_overwrites(context, mode, folder):
    """File names of layered Photoshop TIFFs an export would save over (modified textures saved in
    place; ones copied into the export folder leave their original alone)."""
    out = []
    for img in _export_candidates(context, mode):
        t = session.targets.get(img.name)
        if t is None or not t.unsaved:
            continue
        cur = t.filepath
        if not (own_folder_path(context, img, mode) or (folder and prefs.directly_in(cur, folder))):
            continue
        if cur and os.path.isfile(cur) and tiff_io.has_photoshop_layers(cur):
            out.append(os.path.basename(cur))
    return out


class HBP_OT_export(bpy.types.Operator):
    """Save the modified textures to the export folder, write their bitmap tags and import them with Tool (if Import with Tool after Export is on)"""
    bl_idname = "hbp.export"
    bl_label = "Export"

    mode: StringProperty(default="BLEND", options={"HIDDEN", "SKIP_SAVE"})
    overwrite: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"},
                            description="Replace files already in the export folder")
    conflicts: StringProperty(default="", options={"HIDDEN", "SKIP_SAVE"})
    layered: StringProperty(default="", options={"HIDDEN", "SKIP_SAVE"})
    keep_layers: BoolProperty(
        name="Keep a Layered Copy", default=True, options={"SKIP_SAVE"},
        description="Before saving, copy each layered .tif to <name>_layers.tif next to it, so its "
                    "Photoshop layers aren't lost")

    @classmethod
    def poll(cls, context):
        return session.any_unsaved() or any(o.type == "MESH" for o in context.selected_objects)

    def invoke(self, context, event):
        prefs.invalidate()  # export decisions use a fresh look at the disk
        if not prefs.export_folder(context, self.mode) and needs_export_folder(context, self.mode):
            # a texture outside the data folder and no bitmaps folder next to the .blend: ask where
            # it is, then export (textures already in the data folder export where they are)
            bpy.ops.hbp.pick_bitmaps("INVOKE_DEFAULT", mode=self.mode)
            return {"CANCELLED"}
        folder = prefs.export_folder(context, self.mode)
        clashes = _copy_conflicts(context, self.mode, folder) if not self.overwrite else []
        layered = _layered_overwrites(context, self.mode, folder)
        if clashes or layered:
            # a texture from elsewhere would be copied over a file already in the export folder, or
            # a save would flatten a layered Photoshop TIFF: ask first
            self.conflicts = "\n".join(clashes)
            self.layered = "\n".join(layered)
            self.overwrite = bool(clashes) or self.overwrite
            return context.window_manager.invoke_props_dialog(
                self, width=440, title="Overwrite existing files?" if clashes else "Flatten layered TIFFs?",
                confirm_text="Export")
        return self.execute(context)

    def draw(self, context):
        layout = self.layout
        names = [n for n in self.conflicts.split("\n") if n]
        if names:
            col = layout.column(align=True)
            col.label(text="These files are already in the export folder:", icon="ERROR")
            for n in names[:8]:
                col.label(text="    " + n)
            if len(names) > 8:
                col.label(text="    ...and %d more" % (len(names) - 8))
            col.separator()
            col.label(text="Overwrite them with the textures being exported?")
        layered = [n for n in self.layered.split("\n") if n]
        if layered:
            col = layout.column(align=True)
            col.label(text="These TIFFs have Photoshop layers:", icon="ERROR")
            for n in layered[:8]:
                col.label(text="    " + n)
            if len(layered) > 8:
                col.label(text="    ...and %d more" % (len(layered) - 8))
            col.separator()
            col.label(text="Export saves only the flattened image, so their layers will be lost.")
            layout.prop(self, "keep_layers")

    def execute(self, context):
        s = settings_of(context, self.mode)
        p = prefs.get(context)
        what = {"WATER": "global shape textures", "COLOR": "water color textures"}.get(self.mode, "blend maps")
        if self.mode in {"WATER", "COLOR"} and p and p.game not in water.WATER_GAMES:
            self.report({"ERROR"}, "Water textures are for H3EK, ODSTEK and HREK projects (this is %s)" % p.game)
            return {"CANCELLED"}
        images = _export_candidates(context, self.mode)
        if not images:
            self.report({"WARNING"}, "No %s to export on the selected meshes" % what)
            return {"CANCELLED"}
        own = {img.name: own_folder_path(context, img, self.mode) for img in images}
        folder = ""
        if not all(own.values()):
            folder = prefs.export_folder(context, self.mode, create=True)
            if not folder:
                self.report({"ERROR"}, "No export folder (the chosen one is missing, or there's no bitmaps folder next to the .blend): set one with the folder button")
                return {"CANCELLED"}

        written, files, path_images = [], [], {}
        for img in images:
            # textures that live somewhere else are copied into the export folder (the original
            # stays where it is, so other files using it aren't affected) and use the copy from now on
            cur = _current_path(img)
            dest = own.get(img.name, "")
            if dest:
                pass    # a .tif already in the data folder: export where it is
            elif not prefs.directly_in(cur, folder):
                name = os.path.basename(cur) if cur else img.name
                ok, msg = session.relocate_image(img, os.path.join(folder, name), keep_original=True,
                                                 overwrite=self.overwrite)
                if not ok:
                    self.report({"ERROR"}, "%s: %s (not exported)" % (img.name, msg))
                    continue
                self.report({"INFO"}, "Copied %s into %s" % (name, folder))
            t = session.targets.get(img.name)
            path = t.filepath if t else session.image_abspath(img)
            try:
                if t and t.unsaved:
                    if self.keep_layers and os.path.isfile(path) and tiff_io.has_photoshop_layers(path):
                        stem, ext = os.path.splitext(path)
                        keep = pathchoice.unique_path(stem + "_layers" + ext)
                        shutil.copy2(path, keep)
                        self.report({"INFO"}, "Kept %s's Photoshop layers in %s" % (
                            os.path.basename(path), os.path.basename(keep)))
                    t.save(keep_backup=s.keep_backup)
                    written.append(os.path.basename(path))
                elif not os.path.isfile(path):
                    raise RuntimeError("file not found: %s" % path)
                files.append(path)
                path_images[path] = img
            except Exception as ex:  # noqa: BLE001
                self.report({"ERROR"}, "%s: %s" % (img.name, ex))

        if not p.import_after_export:
            self.report({"INFO"}, "Saved %d %s to %s; Tool import is off in preferences" % (
                len(written), what, folder or "their own folders"))
            return {"FINISHED"}
        if not p:
            self.report({"WARNING"}, "Saved %d %s to %s, but didn't import: %s" % (
                len(written), what, folder or "their own folders", p.error))
            return {"FINISHED"}
        tool = prefs.tool_path(p)
        if not tool or not os.path.isfile(tool):
            self.report({"ERROR"}, "Saved %d file(s), but %s's Tool wasn't found: %s" % (len(written), p.project, tool))
            return {"FINISHED"}
        queued = 0
        for path in files:
            rel = toolrun.data_relative(path, prefs.data_dir(p))
            if rel is None:
                self.report({"ERROR"}, "%s is not inside %s, Tool can't import it"
                            % (os.path.basename(path), prefs.data_dir(p)))
                continue
            err = foundry_export(context, path_images[path], path, self.mode,
                                 uncompressed=self.mode == "WATER" and getattr(s, "uncompressed", False))
            if err:
                self.report({"ERROR"}, "%s: %s" % (os.path.basename(path), err))
                continue
            queued += 1
        self.report({"INFO"}, "Saved %d to %s, importing %d with %s Tool" % (
            len(written), folder or "their own folders", queued, p.game))
        return {"FINISHED"}


class HBP_OT_export_folder(bpy.types.Operator):
    """Choose the folder these textures export to.  Textures from elsewhere are copied into it on the
    next export (the originals stay where they are)"""
    bl_idname = "hbp.export_folder"
    bl_label = "Change Export Folder"
    bl_options = {"REGISTER"}

    directory: StringProperty(subtype="DIR_PATH", options={"SKIP_SAVE"})
    mode: StringProperty(default="BLEND", options={"HIDDEN", "SKIP_SAVE"})
    reset: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def description(cls, context, props):
        if props.reset:
            return "Go back to the default export folder (the bitmaps folder next to the .blend)"
        return cls.__doc__

    def _prop(self):
        return prefs.CUSTOM_FOLDER_PROPS.get(self.mode, "export_dir_water")

    def invoke(self, context, event):
        if self.reset:
            return self.execute(context)
        # start where these textures export now
        start = ""
        for img in _export_candidates(context, self.mode):
            own = own_folder_path(context, img, self.mode)
            if own:
                start = os.path.dirname(own)
                break
        start = start or prefs.export_folder(context, self.mode)
        if not start:
            folders = prefs.blend_folders(context)
            start = folders[-1] if folders else prefs.data_dir(prefs.get(context))
        if start:
            self.directory = start + os.sep
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        prefs.invalidate()
        if self.reset:
            setattr(context.scene.hbp, self._prop(), "")
            session.redraw_views()
            self.report({"INFO"}, "Exports go to the default folder again")
            return {"FINISHED"}
        d = os.path.normpath(bpy.path.abspath(self.directory)) if self.directory else ""
        if not d or not os.path.isdir(d):
            self.report({"ERROR"}, "Pick an existing folder")
            return {"CANCELLED"}
        try:
            value = bpy.path.relpath(d) if bpy.data.filepath else d
        except ValueError:  # other drive than the .blend
            value = d
        setattr(context.scene.hbp, self._prop(), value)
        prefs.invalidate()
        p = prefs.get(context)
        if p and toolrun.data_relative(os.path.join(d, "x.tif"), p.data) is None:
            self.report({"WARNING"}, "%s is outside the %s data folder, so Tool can't import from it" % (d, p.game))
        modes = ("WATER", "COLOR") if self.mode in {"WATER", "COLOR"} else (self.mode,)
        clashes = []
        for m in modes:
            clashes += [n for n in _copy_conflicts(context, m, d) if n not in clashes]
        if clashes:
            self.report({"WARNING"}, "Already in %s: %s. Export will ask before replacing them" % (
                os.path.basename(d), ", ".join(clashes)))
        else:
            self.report({"INFO"}, "Textures now export to %s" % d)
        session.redraw_views()
        return {"FINISHED"}


class HBP_OT_pick_bitmaps(bpy.types.Operator):
    """Choose the export folder for this .blend (used when there's no 'bitmaps' folder next to it)"""
    bl_idname = "hbp.pick_bitmaps"
    bl_label = "Choose Bitmaps Folder"
    bl_options = {"REGISTER"}

    directory: StringProperty(subtype="DIR_PATH", options={"SKIP_SAVE"})
    mode: StringProperty(default="", options={"HIDDEN", "SKIP_SAVE"},
                         description="Export these textures once the folder is chosen")

    def invoke(self, context, event):
        blend = bpy.data.filepath
        self.report({"INFO"}, ("No 'bitmaps' folder next to %s: choose where bitmaps go" % os.path.basename(blend))
                    if blend else "This .blend isn't saved yet: choose where bitmaps go")
        p = prefs.get(context)
        folders = prefs.blend_folders(context)
        start = folders[-1] if folders else (prefs.data_dir(p) if p else "")
        if start:
            self.directory = start + os.sep
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        prefs.invalidate()
        d = os.path.normpath(bpy.path.abspath(self.directory)) if self.directory else ""
        if not d or not os.path.isdir(d):
            self.report({"ERROR"}, "Pick an existing folder")
            return {"CANCELLED"}
        try:
            context.scene.hbp.bitmaps_dir = bpy.path.relpath(d) if bpy.data.filepath else d
        except ValueError:  # other drive than the .blend
            context.scene.hbp.bitmaps_dir = d
        p = prefs.get(context)
        if p and toolrun.data_relative(os.path.join(d, "x.tif"), p.data) is None:
            self.report({"WARNING"}, "%s is outside the %s data folder, so Tool can't import from it" % (d, p.game))
        session.redraw_views()
        if self.mode:
            return bpy.ops.hbp.export("INVOKE_DEFAULT", mode=self.mode)
        return {"FINISHED"}


def default_texture_folder(context, kind):
    """Where Create suggests saving: the export folder (the one set with the folder button, else
    bitmaps next to the .blend), else the .blend's folder, else the project's data folder, else home."""
    folder = prefs.export_folder(context, kind)
    if folder:
        return folder
    folders = prefs.blend_folders(context)
    if folders:
        return folders[-1]
    p = prefs.get(context)
    if p.data and os.path.isdir(p.data):
        return p.data
    return os.path.expanduser("~")


SIZES = (256, 512, 1024, 2048, 4096)
RESOLUTIONS = prefs.width_items(SIZES)


def _safe_name(name):
    keep = "".join(c if c.isalnum() or c in "_-" else "_" for c in name.lower())
    return keep.strip("_") or "terrain"


class HBP_OT_create_blend_map(pathchoice.PathChoice, bpy.types.Operator):
    """Create a blend map .tif for this material and wire it into its terrain node"""
    bl_idname = "hbp.create_blend_map"
    bl_label = "Create Blend Map"
    bl_options = {"REGISTER"}

    material: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    filepath: StringProperty(subtype="FILE_PATH", options={"SKIP_SAVE"})
    filter_glob: StringProperty(default="*.tif;*.tiff", options={"HIDDEN"})
    check_existing: bpy.props.BoolProperty(default=True, options={"HIDDEN"})
    resolution: bpy.props.EnumProperty(name="Width", items=RESOLUTIONS, default="1024")
    resolution_y: bpy.props.EnumProperty(name="Height", items=prefs.height_items(SIZES), default="SAME")
    fill_layer: bpy.props.EnumProperty(name="Fill With", default="0", items=[
        ("0", "Layer 1 (Red)", "Start fully painted with material_0"),
        ("1", "Layer 2 (Green)", "Start fully painted with material_1"),
        ("2", "Layer 3 (Blue)", "Start fully painted with material_2"),
        ("3", "Layer 4 (Alpha)", "Start fully painted with material_3"),
    ])

    def invoke(self, context, event):
        mat = bpy.data.materials.get(self.material)
        if mat is None:
            self.report({"ERROR"}, "Material not found")
            return {"CANCELLED"}
        folder = default_texture_folder(context, "BLEND")
        return self.start(context, os.path.join(folder, _safe_name(mat.name) + "_blend.tif"))

    def draw(self, context):
        layout = self.layout
        if not self.browse:
            self.draw_path(layout, context)
        prefs.draw_size(layout, self)
        layout.prop(self, "fill_layer")
        p = prefs.get(context)
        if self.browse and p and toolrun.data_relative(self.filepath, p.data) is None:
            layout.label(text="Not inside the %s data folder" % p.game, icon="ERROR")

    def execute(self, context):
        mat = bpy.data.materials.get(self.material)
        if mat is None:
            self.report({"ERROR"}, "Material not found")
            return {"CANCELLED"}
        if self.browse_instead(context, material=self.material, resolution=self.resolution,
                               resolution_y=self.resolution_y, fill_layer=self.fill_layer):
            return {"FINISHED"}
        _img, level, msg = make_blend_map(context, mat, self.filepath,
                                          prefs.texture_size(self.resolution, self.resolution_y),
                                          int(self.fill_layer))
        self.report({level}, msg)
        return {"FINISHED"}


def make_blend_map(context, mat, filepath, size, fill_layer=0):
    """Write a new blend map .tif, load it, add an image node to `mat` and plug it into the Foundry
    terrain node's blend_map.rgb / blend_map.a.  -> (image, report level, message)."""
    path = os.path.normpath(bpy.path.abspath(filepath))
    stem, ext = os.path.splitext(path)
    path = stem + (ext if ext.lower() in session.TIFF_EXTS else ".tif")
    os.makedirs(os.path.dirname(path), exist_ok=True)

    w, h = (int(size), int(size)) if isinstance(size, (int, str)) else (int(size[0]), int(size[1]))
    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    rgba[..., int(fill_layer)] = 255
    tiff_io.write_tiff_rgba(path, rgba)

    img = next((i for i in bpy.data.images if session.image_abspath(i) == path), None)
    if img is None:
        img = bpy.data.images.load(path, check_existing=False)
    session.configure_image(img)
    session.targets.pop(img.name, None)
    session.release_display(img.name)
    session.get_target(img)  # read the new file ourselves and display it

    tree = mat.node_tree
    if tree is None and bpy.app.version < (5, 0, 0):   # node trees always exist from Blender 5.0
        mat.use_nodes = True
        tree = mat.node_tree
    node = tree.nodes.new("ShaderNodeTexImage")
    node.image = img
    node.label = "Blend Map"
    node.name = "HBP Blend Map"
    xs = [nd.location.x for nd in tree.nodes if nd is not node]
    node.location = ((min(xs) if xs else 0.0) - 350.0, 300.0)

    # plug it into the Foundry terrain node's blend_map.rgb / blend_map.a
    linked = False
    group = session.foundry_group(mat, "terrain")
    if group is not None:
        for i in group.inputs:
            if session.is_blend_input(i.name) and not i.is_linked:
                tree.links.new(node.outputs["Alpha" if i.name.lower().endswith(".a") else "Color"], i)
                linked = True
    session.redraw_views()

    p = prefs.get(context)
    msg = "Created %s" % os.path.basename(path)
    if linked:
        msg += " and connected it to %s's terrain shader" % mat.name
    elif group is None:
        msg += " (%s has no Foundry terrain shader node to connect it to)" % mat.name
    else:
        msg += " (blend_map is already connected to something else; connect the 'Blend Map' node yourself)"
    if p and toolrun.data_relative(path, p.data) is None:
        return img, "WARNING", msg + ", but it is outside the %s data folder, so Tool can't import it" % p.game
    return img, "INFO", msg


class HBP_OT_fill_faces(bpy.types.Operator):
    """Fill the selected faces with the active layer, fading in from the border of each selected group"""
    bl_idname = "hbp.fill_faces"
    bl_label = "Fill Selected Faces"

    @classmethod
    def poll(cls, context):
        return context.mode == "EDIT_MESH" and not session.modal_running

    def execute(self, context):
        s = context.scene.hbp
        lut = session.falloff_lut() if s.fill_falloff == "CUSTOM" else None
        jobs = {}      # image name -> (target, [(polygons, border segments), ...])
        skipped = set()
        n_faces = 0
        n_islands = 0
        for obj in context.objects_in_mode_unique_data:
            if obj.type != "MESH":
                continue
            me = obj.data
            bm = bmesh.from_edit_mesh(me)
            bm.faces.ensure_lookup_table()
            default_uv = next((l.name for l in me.uv_layers if l.active_render), None)
            mats = [slot.material for slot in obj.material_slots]
            lookup = {}

            def face_target(f):
                mi = min(max(f.material_index, 0), len(mats) - 1) if mats else -1
                mat = mats[mi] if mi >= 0 else None
                key = mat.name if mat else None
                if key not in lookup:
                    img, uv_name, _note = session.find_blend_image(mat)
                    layer = None
                    if img is not None:
                        layer = bm.loops.layers.uv.get(uv_name or default_uv or "") or bm.loops.layers.uv.active
                    lookup[key] = (img, layer, key or "no material")
                return lookup[key]

            # connected groups of selected faces (connected through shared edges)
            selected = [f for f in bm.faces if f.select]
            seen = set()
            for start in selected:
                if start.index in seen:
                    continue
                island = []
                stack = [start]
                seen.add(start.index)
                while stack:
                    f = stack.pop()
                    island.append(f)
                    for e in f.edges:
                        for nf in e.link_faces:
                            if nf.select and nf.index not in seen:
                                seen.add(nf.index)
                                stack.append(nf)
                n_islands += 1

                # border edges: not shared with another selected face
                per_target = {}
                border = []  # (face, loop) pairs on the border
                for f in island:
                    for lp in f.loops:
                        if sum(1 for lf in lp.edge.link_faces if lf.select) < 2:
                            border.append(lp)
                for f in island:
                    img, layer, label = face_target(f)
                    if img is None or layer is None:
                        skipped.add(label)
                        continue
                    per_target.setdefault((img.name, layer.name), (img, layer, []))[2].append(f)

                for (img_name, _ln), (img, layer, faces) in per_target.items():
                    try:
                        target = session.get_target(img)
                    except Exception as ex:  # noqa: BLE001
                        self.report({"ERROR"}, "Cannot load %s: %s" % (img.name, ex))
                        return {"CANCELLED"}
                    W, H = target.width, target.height
                    polys = [np.array([(lp[layer].uv.x * W, lp[layer].uv.y * H) for lp in f.loops])
                             for f in faces]
                    segs = np.array([(lp[layer].uv.x * W, lp[layer].uv.y * H,
                                      lp.link_loop_next[layer].uv.x * W, lp.link_loop_next[layer].uv.y * H)
                                     for lp in border], dtype=np.float64).reshape(-1, 4)
                    jobs.setdefault(img_name, (target, []))[1].append((polys, segs))
                    n_faces += len(faces)

        if not jobs:
            self.report({"WARNING"}, "No selected faces with a blend map" +
                        (" (no blend map on: %s)" % ", ".join(sorted(skipped)) if skipped else ""))
            return {"CANCELLED"}

        changed = []
        for name, (target, islands) in jobs.items():
            level = h2_level(target, s)
            if level is not None and session.h2_default_base(target.image):
                self.report({"WARNING"}, "%s is the template's default base map: use Create Copy to paint "
                                         "your own" % name)
                continue
            target.history.begin(target.buf)
            rows = core.fill_islands(target.buf, islands, s.opacity, 3 if level else int(s.layer), s.fill_falloff,
                                     s.fill_hardness, lut, s.fill_width_mode, s.fill_width,
                                     value=level[0] if level else None)
            target.history.touch(rows)
            aux = session.record_manual(target, target.history.stroke_buffers()[0])
            if target.history.end(target.buf):
                changed.append(name)
                target.history.attach(aux)
                target.mark_rows(rows)
                target.unsaved = True
                target.push()
        session.record_stroke(changed)
        session.redraw_views()
        msg = "Filled %d face(s) in %d group(s) with layer %d at %d%%" % (
            n_faces, n_islands, int(s.layer) + 1, s.opacity)
        if skipped:
            msg += "; skipped faces without a blend map (%s)" % ", ".join(sorted(skipped))
        self.report({"INFO"}, msg)
        return {"FINISHED"}


class HBP_OT_init_falloff(bpy.types.Operator):
    """Create the custom falloff curve so it can be edited"""
    bl_idname = "hbp.init_falloff_curve"
    bl_label = "Create Falloff Curve"
    bl_options = {"INTERNAL"}

    def execute(self, context):
        session.ensure_falloff_curve()
        return {"FINISHED"}


class HBP_OT_undo(bpy.types.Operator):
    """Undo the last paint stroke"""
    bl_idname = "hbp.undo"
    bl_label = "Undo Stroke"

    @classmethod
    def poll(cls, context):
        return bool(session.undo_order)

    def execute(self, context):
        session.undo()
        return {"FINISHED"}


class HBP_OT_redo(bpy.types.Operator):
    """Redo the last undone paint stroke"""
    bl_idname = "hbp.redo"
    bl_label = "Redo Stroke"

    @classmethod
    def poll(cls, context):
        return bool(session.redo_order)

    def execute(self, context):
        session.redo()
        return {"FINISHED"}


class HBP_OT_copy_texture(bpy.types.Operator):
    """Save a copy of this texture (including any unsaved painting) to a new path you choose"""
    bl_idname = "hbp.copy_texture"
    bl_label = "Create Copy"
    bl_options = {"REGISTER"}

    image: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    material: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    kind: StringProperty(default="BLEND", options={"HIDDEN", "SKIP_SAVE"})
    filepath: StringProperty(subtype="FILE_PATH", options={"SKIP_SAVE"})
    filter_glob: StringProperty(default="*.tif;*.tiff", options={"HIDDEN"})
    check_existing: bpy.props.BoolProperty(default=True, options={"HIDDEN"})
    use_copy: bpy.props.BoolProperty(
        name="Use the Copy", default=True, options={"SKIP_SAVE"},
        description="Switch the material to the copy, so painting and Export use the new file. The "
                    "original file isn't changed")

    def invoke(self, context, event):
        img = bpy.data.images.get(self.image)
        if img is None:
            self.report({"ERROR"}, "Texture not found")
            return {"CANCELLED"}
        t = session.targets.get(img.name)
        src = t.filepath if t else session.image_abspath(img)
        folder = os.path.dirname(src) if src else default_texture_folder(context, self.kind)
        stem = os.path.splitext(os.path.basename(src))[0] if src else _safe_name(img.name)
        self.filepath = pathchoice.unique_path(os.path.join(folder, stem + "_copy.tif"))
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def draw(self, context):
        layout = self.layout
        layout.label(text="Copy of %s" % self.image, icon="DUPLICATE")
        layout.prop(self, "use_copy")
        if self.use_copy:
            col = layout.column(align=True)
            col.scale_y = 0.8
            col.label(text="in %s" % (self.material or "every material using it"))
        p = prefs.get(context)
        if p and toolrun.data_relative(self.filepath, p.data) is None:
            layout.label(text="Not inside the %s data folder" % p.game, icon="ERROR")

    def execute(self, context):
        img = bpy.data.images.get(self.image)
        if img is None:
            self.report({"ERROR"}, "Texture not found")
            return {"CANCELLED"}
        path = os.path.normpath(bpy.path.abspath(self.filepath))
        stem, ext = os.path.splitext(path)
        path = stem + (ext if ext.lower() in session.TIFF_EXTS else ".tif")
        t = session.targets.get(img.name)
        src = t.filepath if t else session.image_abspath(img)
        if src and os.path.normcase(os.path.normpath(src)) == os.path.normcase(path):
            self.report({"ERROR"}, "Choose a different file than the original")
            return {"CANCELLED"}
        if any(session.image_abspath(i) and os.path.normcase(session.image_abspath(i)) == os.path.normcase(path)
               for i in bpy.data.images):
            self.report({"ERROR"}, "%s is already used by another texture in this file" % os.path.basename(path))
            return {"CANCELLED"}
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if t is not None:          # the painter's pixels, unsaved strokes included
                tiff_io.write_tiff_rgba(path, np.flipud(t.buf))
            elif src and os.path.isfile(src):
                import shutil
                shutil.copy2(src, path)
            else:
                raise RuntimeError("the original file wasn't found")
        except Exception as ex:  # noqa: BLE001
            self.report({"ERROR"}, "Couldn't write the copy: %s" % ex)
            return {"CANCELLED"}

        msg = "Saved a copy to %s" % path
        if self.use_copy:
            kind = t.kind if t is not None else self.kind
            new = bpy.data.images.load(path, check_existing=False)
            if img.name in session.h2_levels:     # a Halo 2 base map: the copy is one too (keeps sRGB)
                session.h2_levels[new.name] = session.h2_levels[img.name]
                try:
                    new.colorspace_settings.name = img.colorspace_settings.name
                except TypeError:
                    pass
            session.configure_image(new, kind)
            try:
                from ..terrain.terrain_mat import _copy_nwo
                _copy_nwo(img, new)
                p = prefs.get(context)
                rel = toolrun.data_relative(path, p.data) if p else None
                new.nwo.filepath = rel or ""
            except Exception:  # noqa: BLE001
                pass
            mats = [bpy.data.materials.get(self.material)] if self.material else list(bpy.data.materials)
            swapped = 0
            for m in mats:
                tree = getattr(m, "node_tree", None) if m is not None else None
                if tree is None:
                    continue
                for n in tree.nodes:
                    if n.type == "TEX_IMAGE" and n.image == img:
                        n.image = new
                        swapped += 1
            if swapped:
                nt = session.get_target(new, kind)
                if t is not None and session.has_manual(t):      # the copy keeps the stroke record
                    nt.manual = {k: a.copy() for k, a in t.manual.items()}
                    session.store_manual(new, nt.manual)
                if img.users == 0 and t is not None:
                    # nothing uses the original any more: its strokes live on in the copy
                    session.targets.pop(img.name, None)
                    session.release_display(img.name)
                    try:
                        img.reload()
                    except Exception:  # noqa: BLE001
                        pass
                msg += " and switched %s to it" % (self.material or "the materials")
            else:
                bpy.data.images.remove(new)
                msg += " (no image node to switch to it was found)"
        session.redraw_views()
        p = prefs.get(context)
        if p and toolrun.data_relative(path, p.data) is None:
            self.report({"WARNING"}, msg + "; it is outside the %s data folder, so Tool can't import it" % p.game)
        else:
            self.report({"INFO"}, msg)
        return {"FINISHED"}


class HBP_OT_revert(bpy.types.Operator):
    """Discard unsaved paint changes and reload the textures from disk"""
    bl_idname = "hbp.revert"
    bl_label = "Revert to File"

    mode: bpy.props.EnumProperty(name="What", default="ALL", options={"SKIP_SAVE"}, items=[
        ("ALL", "Everything", ""), ("BLEND", "Blend Maps", ""), ("WATER", "Global Shapes", ""),
        ("COLOR", "Water Color", "")])
    image: StringProperty(name="Image", default="", options={"SKIP_SAVE"},
                          description="Only this texture (empty: every texture of the chosen kind)")

    @classmethod
    def description(cls, context, props):
        if props.image:
            return "Discard unsaved changes to %s and reload it from disk" % props.image
        what = {"BLEND": "blend maps", "WATER": "global shape textures", "COLOR": "water color textures"}
        return "Discard unsaved changes to all %s and reload them from disk" % what.get(props.mode, "textures")

    @classmethod
    def poll(cls, context):
        return bool(session.targets) and not session.modal_running

    def _names(self):
        if self.image:
            return [self.image] if self.image in session.targets else []
        return [n for n, t in session.targets.items()
                if self.mode == "ALL" or getattr(t, "kind", "BLEND") == self.mode]

    def invoke(self, context, event):
        if not self._names():
            self.report({"INFO"}, "Nothing to revert")
            return {"CANCELLED"}
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        names = self._names()
        # re-read the files with our own reader and display that, instead of
        # relying on Blender's reload (which can show a stale copy)
        for f in session.revert_targets(names):
            self.report({"ERROR"}, f)
        self.report({"INFO"}, "Reverted %d texture(s)" % len(names))
        return {"FINISHED"}


IMAGE_EXTS = {".png", ".tga", ".tif", ".tiff", ".jpg", ".jpeg", ".bmp", ".exr", ".webp"}


def _load_brush(path):
    img = bpy.data.images.load(path, check_existing=True)
    img["hbp_brush"] = True
    img.use_fake_user = True
    try:
        img.preview_ensure()
    except Exception:  # noqa: BLE001
        pass
    return img


class HBP_OT_add_brushes(bpy.types.Operator):
    """Load one or more images to use as brush stamps"""
    bl_idname = "hbp.add_brushes"
    bl_label = "Add Brush Images"

    filter_image: bpy.props.BoolProperty(default=True, options={"HIDDEN", "SKIP_SAVE"})
    filter_folder: bpy.props.BoolProperty(default=True, options={"HIDDEN", "SKIP_SAVE"})
    directory: StringProperty(subtype="DIR_PATH")
    files: CollectionProperty(type=bpy.types.OperatorFileListElement)

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        paths = [os.path.join(self.directory, f.name) for f in self.files if f.name]
        if not paths:
            # no file picked: load every image in the folder
            try:
                paths = [os.path.join(self.directory, n) for n in sorted(os.listdir(self.directory))
                         if os.path.splitext(n)[1].lower() in IMAGE_EXTS]
            except OSError:
                paths = []
        loaded = []
        for p in paths:
            if os.path.splitext(p)[1].lower() in IMAGE_EXTS and os.path.isfile(p):
                try:
                    loaded.append(_load_brush(p))
                except Exception as ex:  # noqa: BLE001
                    self.report({"WARNING"}, "%s: %s" % (os.path.basename(p), ex))
        if not loaded:
            self.report({"WARNING"}, "No brush images loaded")
            return {"CANCELLED"}
        s = context.scene.hbp
        s.brush_image = loaded[0]
        s.brush_shape = "IMAGE"
        session.clear_brush_cache()
        self.report({"INFO"}, "Loaded %d brush image(s)" % len(loaded))
        return {"FINISHED"}


class HBP_OT_refresh(bpy.types.Operator):
    """Reload the brush images (use after editing one outside Blender)"""
    bl_idname = "hbp.refresh_brushes"
    bl_label = "Refresh Brushes"

    def execute(self, context):
        session.clear_brush_cache()
        return {"FINISHED"}


def _launch_editor(exe, path):
    """Start the image editor on `path`, detached from Blender.  -> '' or an error message."""
    import subprocess
    import sys
    try:
        if sys.platform == "darwin" and exe.lower().endswith(".app"):
            subprocess.Popen(["open", "-a", exe, path])
        else:
            flags = 0
            if sys.platform == "win32":
                flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            subprocess.Popen([exe, path], close_fds=True, creationflags=flags,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as ex:
        return str(ex)
    return ""


class HBP_OT_open_in_editor(bpy.types.Operator):
    """Open this texture's file in your image editor (set in Foundry's preferences; you're asked for
    it the first time).  After saving it there, use Revert to File to load the changes here"""
    bl_idname = "hbp.open_in_editor"
    bl_label = "Open in Image Editor"
    bl_options = {"REGISTER"}

    image: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    filepath: StringProperty(subtype="FILE_PATH", options={"SKIP_SAVE"})
    filter_glob: StringProperty(default="*.exe;*.app", options={"HIDDEN"})

    def _texture(self):
        img = bpy.data.images.get(self.image)
        if img is None:
            return None, ""
        t = session.targets.get(img.name)
        return img, (t.filepath if t else session.image_abspath(img))

    def invoke(self, context, event):
        exe = prefs.image_editor(context)
        if exe and os.path.exists(exe):
            return self.execute(context)
        # no editor yet (or it moved): ask for it once, then remember it in the preferences
        self.filepath = (os.path.dirname(exe) + os.sep) if exe else ""
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def draw(self, context):
        self.layout.label(text="Choose your image editor's program", icon="IMAGE")

    def execute(self, context):
        if self.filepath:
            chosen = os.path.normpath(bpy.path.abspath(self.filepath))
            if not os.path.exists(chosen):
                self.report({"ERROR"}, "%s wasn't found" % chosen)
                return {"CANCELLED"}
            prefs.set_image_editor(context, chosen)
        exe = prefs.image_editor(context)
        if not exe or not os.path.exists(exe):
            self.report({"ERROR"}, "No image editor set (Foundry preferences → Texture Painting)")
            return {"CANCELLED"}
        img, path = self._texture()
        if img is None or not path or not os.path.isfile(path):
            self.report({"ERROR"}, "%s has no file on disk to open" % (self.image or "This texture"))
            return {"CANCELLED"}
        err = _launch_editor(exe, path)
        if err:
            self.report({"ERROR"}, "Couldn't start %s: %s" % (os.path.basename(exe), err))
            return {"CANCELLED"}
        t = session.targets.get(img.name)
        if t is not None and t.unsaved:
            self.report({"WARNING"}, "Opened %s in %s; its unsaved painting isn't in the file yet (Export "
                                     "saves it)" % (os.path.basename(path), os.path.basename(exe)))
        else:
            self.report({"INFO"}, "Opened %s in %s. After saving there, Revert to File loads the changes" % (
                os.path.basename(path), os.path.basename(exe)))
        return {"FINISHED"}


classes = (HBP_OT_need_texture, HBP_OT_pick_bitmaps, HBP_OT_export_folder, HBP_OT_open_in_editor,
    HBP_OT_paint,
    HBP_OT_export,
    HBP_OT_create_blend_map,
    HBP_OT_init_falloff,
    HBP_OT_fill_faces,
    HBP_OT_undo,
    HBP_OT_redo,
    HBP_OT_revert,
    HBP_OT_copy_texture,
    HBP_OT_add_brushes,
    HBP_OT_refresh,
)
