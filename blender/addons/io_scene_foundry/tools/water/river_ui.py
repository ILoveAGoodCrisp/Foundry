"""River From Curve: settings on the curve object, live rebuilds, operators and the panel."""

import time
import types

import bpy
import numpy as np
from bpy.app.handlers import persistent
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty, PointerProperty, StringProperty
from mathutils import Vector
from mathutils.bvhtree import BVHTree

from ..texture_paint import prefs
from . import river, water, water_ui

DIST = dict(subtype="DISTANCE", unit="LENGTH")
CURVE_KEY = "hwt_river_curve"        # on the water mesh object: name of its curve
A_GEN = "hwt_river_gen"              # generated (unedited) positions, object space
A_PARAM = "hwt_river_param"          # (curve parameter, across -1..1)
A_THETA = "hwt_river_theta"          # flow-frame angle per vertex
A_SPLINE = "hwt_river_spline"        # spline index per vertex
FOUNDRY_WATER = "_connected_geometry_mesh_type_water_surface"


# ----------------------------------------------------------------------------
# scheduling (live updates)
# ----------------------------------------------------------------------------

_pending = set()
_pending_uvs = {}
_building = False
_last_change = 0.0


def schedule(name, delay=0.05):
    global _last_change
    _pending.add(name)
    _last_change = time.time()
    if not bpy.app.timers.is_registered(_flush):
        bpy.app.timers.register(_flush, first_interval=delay)


def _flush():
    names = list(_pending)
    _pending.clear()
    for name in names:
        obj = bpy.data.objects.get(name)
        if obj is None or obj.type != "CURVE" or not obj.hwt_river.enabled:
            continue
        ok, _msg = rebuild(obj, context=_ctx())
        if ok and (obj.hwt_river.auto_uvs or obj.hwt_river.physics):
            _pending_uvs[name] = time.time()
    if _pending_uvs and not bpy.app.timers.is_registered(_flush_uvs):
        bpy.app.timers.register(_flush_uvs, first_interval=0.8)
    return None


def _flush_uvs():
    """The slower water UV setup runs once the curve has been still for a moment."""
    if time.time() - _last_change < 0.7:
        return 0.3
    names = list(_pending_uvs)
    _pending_uvs.clear()
    for name in names:
        obj = bpy.data.objects.get(name)
        if obj is not None and obj.type == "CURVE" and obj.hwt_river.target is not None:
            if obj.hwt_river.auto_uvs:
                setup_water_uvs(obj, _ctx())
            if obj.hwt_river.physics:
                river_physics(obj, _ctx())
    return None


def river_physics(curve, context=None):
    """(Re)build the river's water physics volumes. -> notes"""
    global _building
    from . import physics
    tgt = curve.hwt_river.target
    if tgt is None or tgt.mode == "EDIT" or not len(tgt.data.polygons):
        return []
    ctx = _ctx(context)
    _surface_water(tgt)
    s = _RiverPhysics(curve.hwt_river, ctx.scene.hwt)
    _building = True
    try:
        _n, notes = physics.build_volumes(ctx, tgt, s, axis=str(tgt.get(water.RIVER_AXIS_KEY, "+U")))
    except Exception as ex:  # noqa: BLE001
        notes = ["Physics volumes failed: %s" % ex]
    finally:
        _building = False
    rs = curve.hwt_river
    if notes:
        rs.status = "; ".join([p for p in rs.status.split("; ") if "physics volume" not in p] + notes[:1])
    return notes


def _surface_water(tgt):
    """Physics volumes are generated for Surface water only: set the river mesh's Water Type."""
    try:
        if tgt is not None and str(tgt.nwo.water_type) != "SURFACE":
            tgt.nwo.water_type = "SURFACE"
    except Exception:  # noqa: BLE001
        pass


def _physics_toggled(self, _context):
    ob = self.id_data
    if self.physics:
        _surface_water(self.target)
    if isinstance(ob, bpy.types.Object) and self.enabled and self.physics and self.target is not None:
        _pending_uvs[ob.name] = 0.0
        if not bpy.app.timers.is_registered(_flush_uvs):
            bpy.app.timers.register(_flush_uvs, first_interval=0.1)


def _owner_curves(idd):
    if isinstance(idd, bpy.types.Object):
        return [idd] if idd.type == "CURVE" else []
    if isinstance(idd, bpy.types.Curve):
        return [o for o in bpy.data.objects if o.data == idd]
    return []


@persistent
def on_depsgraph(_scene, depsgraph):
    if _building:
        return
    for u in depsgraph.updates:
        idd = getattr(u.id, "original", u.id)
        if not (u.is_updated_geometry or u.is_updated_transform):
            continue
        for ob in _owner_curves(idd):
            rs = ob.hwt_river
            if rs.enabled and rs.live and rs.target is not None:
                schedule(ob.name)


def _settings_changed(self, _context):
    ob = self.id_data
    if isinstance(ob, bpy.types.Object) and self.enabled and self.live:
        schedule(ob.name)


# ----------------------------------------------------------------------------
# reading the curve
# ----------------------------------------------------------------------------

def read_splines(obj):
    mw = np.array(obj.matrix_world)
    rot, loc = mw[:3, :3], mw[:3, 3]

    def w(a):
        return np.asarray(a, dtype=np.float64).reshape(-1, 3) @ rot.T + loc
    out = []
    for sp in obj.data.splines:
        interp = getattr(sp, "radius_interpolation", "LINEAR")
        if sp.type == "BEZIER":
            pts = sp.bezier_points
            n = len(pts)
            co, hl, hr = np.empty(n * 3), np.empty(n * 3), np.empty(n * 3)
            rad, tilt = np.empty(n), np.empty(n)
            pts.foreach_get("co", co)
            pts.foreach_get("handle_left", hl)
            pts.foreach_get("handle_right", hr)
            pts.foreach_get("radius", rad)
            pts.foreach_get("tilt", tilt)
            out.append(dict(type="BEZIER", co=w(co), hl=w(hl), hr=w(hr), radius=rad, tilt=tilt,
                            cyclic=sp.use_cyclic_u, interp=interp))
        else:
            pts = sp.points
            n = len(pts)
            co4, rad, tilt = np.empty(n * 4), np.empty(n), np.empty(n)
            pts.foreach_get("co", co4)
            pts.foreach_get("radius", rad)
            pts.foreach_get("tilt", tilt)
            out.append(dict(type="POLY", co=w(co4.reshape(-1, 4)[:, :3]), radius=rad, tilt=tilt,
                            cyclic=sp.use_cyclic_u, interp=interp))
    return out


def _selected_points(obj):
    pts = []
    if obj is None or obj.type != "CURVE":
        return pts
    for sp in obj.data.splines:
        if sp.type == "BEZIER":
            pts.extend(p for p in sp.bezier_points if p.select_control_point)
        else:
            pts.extend(p for p in sp.points if p.select)
    return pts


# ----------------------------------------------------------------------------
# terrain under the river
# ----------------------------------------------------------------------------

_terrain_cache = {"key": None, "bvh": None, "top": 0.0, "count": 0}


def _terrain_candidates(context, rs, exclude):
    if rs.terrain is not None:
        objs = list(rs.terrain.all_objects)
    else:
        objs = [o for o in context.view_layer.objects if o.visible_get()]
    keep = []
    for o in objs:
        if o.type != "MESH" or o.name in exclude or o.get(CURVE_KEY) or water.is_water_object(o):
            continue
        mt = water._mesh_type(o)
        if any(k in mt for k in water._SKIP_MESH_TYPES):
            continue
        keep.append(o)
    return keep


def terrain_sampler(context, curve, splines, force=False):
    """-> (fn(xy, z_start) -> z, object count) or (None, 0)."""
    rs = curve.hwt_river
    pts = np.concatenate([s["co"] for s in splines])
    pad = rs.width * float(max(np.max(s["radius"]) for s in splines)) + 10.0
    lo, hi = pts[:, :2].min(0) - pad, pts[:, :2].max(0) + pad
    exclude = {curve.name}
    if rs.target is not None:
        exclude.add(rs.target.name)
    objs = []
    for o in _terrain_candidates(context, rs, exclude):
        olo, ohi = water._world_bounds(o)
        if np.any(ohi[:2] < lo) or np.any(olo[:2] > hi):
            continue
        objs.append(o)
    key = tuple((o.name, tuple(np.round(np.array(o.matrix_world).ravel(), 4)), len(o.data.vertices),
                 len(o.data.polygons)) for o in objs)
    if force or key != _terrain_cache["key"]:
        dg = context.evaluated_depsgraph_get()
        verts, tris, off = [], [], 0
        top = -1e30
        for o in objs:
            oe = o.evaluated_get(dg)
            me = oe.to_mesh()
            try:
                me.calc_loop_triangles()
                nv, nt = len(me.vertices), len(me.loop_triangles)
                if nt == 0:
                    continue
                co = np.empty(nv * 3)
                me.vertices.foreach_get("co", co)
                mw = np.array(o.matrix_world)
                co = co.reshape(-1, 3) @ mw[:3, :3].T + mw[:3, 3]
                tv = np.empty(nt * 3, dtype=np.int64)
                me.loop_triangles.foreach_get("vertices", tv)
                verts.append(co)
                tris.append(tv.reshape(-1, 3) + off)
                off += nv
                top = max(top, float(co[:, 2].max()))
            finally:
                oe.to_mesh_clear()
        bvh = None
        if verts:
            bvh = BVHTree.FromPolygons(np.concatenate(verts).tolist(), np.concatenate(tris).tolist(),
                                       all_triangles=True)
        _terrain_cache.update(key=key, bvh=bvh, top=top + 1.0, count=len(verts))
    bvh = _terrain_cache["bvh"]
    if bvh is None:
        return None, 0
    top = _terrain_cache["top"]
    down = Vector((0.0, 0.0, -1.0))

    def fn(xy, zstart):
        out = np.full(len(xy), np.nan)
        for i in range(len(xy)):
            x, y = float(xy[i, 0]), float(xy[i, 1])
            hit = bvh.ray_cast(Vector((x, y, float(zstart[i]))), down)
            if hit[0] is None:  # curve below the ground here: come down from above everything
                hit = bvh.ray_cast(Vector((x, y, top)), down)
            if hit[0] is not None:
                out[i] = hit[0].z
        return out
    return fn, _terrain_cache["count"]


# ----------------------------------------------------------------------------
# building the water mesh
# ----------------------------------------------------------------------------

def _params(rs):
    s = getattr(bpy.context.scene, "hwt", None)
    # Halo 4 lays UV0 out along +Y by default (its UV edge fades work across X)
    axis = water.uv0_axis(s) if (s is not None and water.h4_project()) else "U"
    return river.Params(width=rs.width, offset=rs.offset, height_mode=rs.height_mode, downhill=rs.downhill,
                        smooth=rs.smooth, reverse=rs.reverse, spacing=rs.spacing, across=rs.across,
                        uv_tile=rs.uv_tile, probe=rs.probe, axis=axis,
                        across_unit=bool(s is not None and water.edge_fade_uvs(s)))


COLLECTION_KEY = "hwt_river_collection"


def river_collection(context, curve):
    """Put the curve (and so its water mesh, made next to it) in a collection named after the curve,
    inside the collection the curve was in.  Reused if the curve is already in its river collection."""
    for c in curve.users_collection:
        if c.get(COLLECTION_KEY) == curve.name:
            return c
    parents = [c for c in curve.users_collection] or [context.scene.collection]
    parent = parents[0]
    coll = bpy.data.collections.new(curve.name)
    coll[COLLECTION_KEY] = curve.name
    parent.children.link(coll)
    coll.objects.link(curve)
    for c in parents:
        if curve.name in c.objects:
            c.objects.unlink(curve)
    tgt = curve.hwt_river.target
    if tgt is not None and tgt.name in bpy.data.objects:
        for c in list(tgt.users_collection):
            c.objects.unlink(tgt)
        coll.objects.link(tgt)
    return coll


def _ensure_target(curve):
    rs = curve.hwt_river
    tgt = rs.target
    if tgt is not None and tgt.name in bpy.data.objects and tgt.users_collection:
        return tgt
    me = bpy.data.meshes.new(curve.name + "_water")
    tgt = bpy.data.objects.new(curve.name + "_water", me)
    cols = curve.users_collection or [bpy.context.scene.collection]
    cols[0].objects.link(tgt)
    rs.target = tgt
    return tgt


def _read_attr(me, name, kind, width):
    a = me.attributes.get(name)
    if a is None or a.domain != "POINT":
        return None
    out = np.empty(len(me.vertices) * width, dtype=np.int64 if kind == "value_int" else np.float64)
    a.data.foreach_get("value" if kind.startswith("value") else "vector", out)
    return out.reshape(-1, width) if width > 1 else out


def _write_attr(me, name, dtype, data, key):
    a = me.attributes.get(name)
    if a is not None:
        me.attributes.remove(a)
    a = me.attributes.new(name=name, type=dtype, domain="POINT")
    a.data.foreach_set(key, np.ascontiguousarray(data).ravel())


def edit_state(tgt):
    """-> ('none' | 'kept' | 'changed', old dict or None, number of moved vertices)."""
    me = tgt.data
    nv = len(me.vertices)
    if nv == 0:
        return "none", None, 0
    gen = _read_attr(me, A_GEN, "vector", 3)
    par = _read_attr(me, A_PARAM, "vector", 2)
    th = _read_attr(me, A_THETA, "value", 1)
    sp = _read_attr(me, A_SPLINE, "value_int", 1)
    dims = tgt.get("hwt_river_dims")
    if (gen is None or par is None or th is None or sp is None or dims is None
            or tgt.get("hwt_river_nf") != len(me.polygons) or tgt.get("hwt_river_nv") != nv):
        return "changed", None, 0
    co = np.empty(nv * 3)
    me.vertices.foreach_get("co", co)
    m3 = np.array(tgt.matrix_world)[:3, :3]
    delta = (co.reshape(-1, 3) - gen) @ m3.T
    moved = int((np.linalg.norm(delta, axis=1) > 1e-5).sum())
    dims = [(int(dims[i]), int(dims[i + 1])) for i in range(0, len(dims), 2)]
    old = dict(param=par, spline=sp, dims=dims, comp=river.frame_deltas(delta, th))
    return "kept", old, moved


def rebuild(curve, discard=False, context=None, force_terrain=False):
    """Regenerate the curve's water mesh, keeping hand edits. -> (ok, message)."""
    global _building
    context = context or bpy.context
    rs = curve.hwt_river
    if not rs.enabled:
        return False, "Not a river curve"
    tgt = rs.target
    if tgt is not None and tgt.mode == "EDIT":
        rs.status = "Paused: the water mesh is in Edit Mode"
        return False, rs.status
    splines = read_splines(curve)
    if not any(len(s["co"]) >= 2 for s in splines):
        rs.status = "The curve needs at least 2 points"
        return False, rs.status
    p = _params(rs)
    terrain, nterr = (None, 0)
    if rs.height_mode != "CURVE":
        terrain, nterr = terrain_sampler(context, curve, splines, force=force_terrain)
    out = river.build(splines, p, terrain)
    if out is None:
        rs.status = "Nothing to build"
        return False, rs.status

    _building = True
    try:
        tgt = _ensure_target(curve)
        old, moved = None, 0
        if not discard:
            state, old, moved = edit_state(tgt)
            if state == "changed":
                rs.status = ("Paused: faces were added or removed by hand; "
                             "Rebuild with Discard Edits, or Detach to keep it")
                return False, rs.status
        delta = river.transfer_edits(old, out) if (old is not None and moved) else 0.0
        mi = np.linalg.inv(np.array(tgt.matrix_world))
        gen_local = out["verts"] @ mi[:3, :3].T + mi[:3, 3]
        final_local = (out["verts"] + delta) @ mi[:3, :3].T + mi[:3, 3]

        me = tgt.data
        me.clear_geometry()
        me.from_pydata(final_local.tolist(), [], out["faces"].tolist())
        # materials are the user's to add: the mesh keeps whatever slots it has
        uvl = me.uv_layers.get("UVMap") or me.uv_layers.new(name="UVMap")
        lv = np.empty(len(me.loops), dtype=np.int64)
        me.loops.foreach_get("vertex_index", lv)
        uvl.uv.foreach_set("vector", out["uv"][lv].ravel())
        _write_attr(me, A_GEN, "FLOAT_VECTOR", gen_local, "vector")
        _write_attr(me, A_PARAM, "FLOAT2", out["param"], "vector")
        _write_attr(me, A_THETA, "FLOAT", out["theta"], "value")
        _write_attr(me, A_SPLINE, "INT", out["spline"], "value")
        me.update()
        tgt[CURVE_KEY] = curve.name
        tgt[water.RIVER_AXIS_KEY] = "+" + p.axis
        tgt["hwt_river_nv"] = len(me.vertices)
        tgt["hwt_river_nf"] = len(me.polygons)
        tgt["hwt_river_dims"] = [int(x) for d in out["dims"] for x in d]
        if FOUNDRY_WATER not in water._mesh_type(tgt):
            # Foundry keeps the mesh type on the mesh data (Object.nwo.mesh_type only reads it)
            try:
                tgt.data.nwo.mesh_type = FOUNDRY_WATER
            except Exception:  # noqa: BLE001
                try:
                    tgt.nwo.mesh_type = FOUNDRY_WATER
                except Exception:  # noqa: BLE001  (Foundry not installed or different enum)
                    pass
    finally:
        _building = False

    rows = sum(d[0] for d in out["dims"])
    parts = ["%d rows x %d across, %d verts" % (rows, max(1, int(rs.across)), len(out["verts"]))]
    if moved:
        parts.append("kept %d hand-moved vertices" % moved)
    if rs.height_mode != "CURVE":
        parts.append("terrain: %d objects" % nterr if terrain else "no terrain found, using curve height")
        if out["misses"]:
            parts.append("%d rows had no ground below" % out["misses"])
    if out["folds"]:
        parts.append("%d faces folded on tight bends (widen the bend or narrow the river)" % out["folds"])
    parts.extend(out["notes"])
    rs.status = "; ".join(parts)
    return True, rs.status


def _ctx(context=None):
    c = context or bpy.context
    scene = c.scene
    vl = getattr(c, "view_layer", None) or scene.view_layers[0]
    return types.SimpleNamespace(scene=scene, view_layer=vl, preferences=c.preferences,
                                 evaluated_depsgraph_get=c.evaluated_depsgraph_get)


def setup_water_uvs(curve, context=None):
    """Run the water tool's UV setup (UV1 depth, UV2, global shape UVs) on the river mesh."""
    global _building
    tgt = curve.hwt_river.target
    if tgt is None or tgt.mode == "EDIT" or not len(tgt.data.polygons):
        return None
    ctx = _ctx(context)
    p = prefs.get(ctx)
    game = p.game if p else "H3EK"
    if game not in water.ALL_GAMES:
        return None
    s = ctx.scene.hwt
    _building = True
    try:
        uv_depth = game not in ("HREK",) + water.VERTEX_GAMES   # only H3/ODST store depth in UVs
        inter = water.Interaction(ctx, s, [tgt] if uv_depth else [])
        notes = water.setup_uvs(ctx, s, game, [tgt], inter)
    finally:
        _building = False
    return notes


# ----------------------------------------------------------------------------
# settings
# ----------------------------------------------------------------------------

def _get_pw(self):
    pts = _selected_points(self.id_data)
    return float(np.mean([p.radius for p in pts])) * self.width if pts else 0.0


def _set_pw(self, v):
    for p in _selected_points(self.id_data):
        p.radius = max(v / max(self.width, 1e-6), 0.0)
    _settings_changed(self, None)


def _get_po(self):
    pts = _selected_points(self.id_data)
    return float(np.mean([p.tilt for p in pts])) + self.offset if pts else 0.0


def _set_po(self, v):
    for p in _selected_points(self.id_data):
        p.tilt = v - self.offset
    _settings_changed(self, None)


def _mesh_poll(_self, obj):
    return obj.type == "MESH"


class HWT_RiverSettings(bpy.types.PropertyGroup):
    enabled: BoolProperty(name="River Curve", default=False)
    target: PointerProperty(name="Water Mesh", type=bpy.types.Object, poll=_mesh_poll,
                            description="Mesh object the river is built into (made automatically)")
    live: BoolProperty(name="Live Update", default=True, update=_settings_changed,
                       description="Rebuild the water mesh whenever the curve or these settings change")
    physics: BoolProperty(name="Physics Volumes", default=False, update=_physics_toggled,
                          description="Build physics volumes along the river, rebuilt when the curve "
                                      "settles. Turning it on sets the river mesh's Water Type to "
                                      "Surface")
    auto_uvs: BoolProperty(name="Update Water UVs", default=True,
                           description="Run Setup Water UVs on the river mesh after the curve stops "
                                       "changing")
    width: FloatProperty(name="Width", default=10.0, min=0.01, update=_settings_changed, **DIST,
                         description="River width; each curve point's radius multiplies it (Alt+S)")
    offset: FloatProperty(name="Offset", default=0.3, update=_settings_changed, **DIST,
                          description="Water height above the terrain (above the curve in Curve Height "
                                      "mode). Each point can add its own offset")
    height_mode: EnumProperty(name="Height From", default="LOWEST", update=_settings_changed, items=[
        ("LOWEST", "Riverbed", "Lowest terrain across the middle of the river, plus offset"),
        ("CENTRE", "Centre", "Terrain right under the curve, plus offset"),
        ("CURVE", "Curve Height", "The curve's own height, plus offset (terrain ignored)"),
    ])
    downhill: BoolProperty(name="Flow Downhill Only", default=True, update=_settings_changed,
                           description="Never let the water surface rise in the flow direction")
    smooth: FloatProperty(name="Smooth Height", default=6.0, min=0.0, update=_settings_changed, **DIST,
                          description="Average the water height over this distance along the river")
    reverse: BoolProperty(name="Reverse Flow", default=False, update=_settings_changed,
                          description="Water flows toward the curve's first point instead of its last")
    spacing: FloatProperty(name="Row Spacing", default=2.0, min=0.05, update=_settings_changed, **DIST,
                           description="Distance between rows of vertices along the river")
    across: IntProperty(name="Faces Across", default=8, min=1, max=256, update=_settings_changed,
                        description="Number of faces across the river")
    uv_tile: FloatProperty(name="UV0 Tile", default=10.0, min=0.01, update=_settings_changed, **DIST,
                           description="Scene units per UV0 tile (UV0 runs along +X downstream)")
    probe: FloatProperty(name="Ray Start", default=10.0, min=0.0, update=_settings_changed, **DIST,
                         description="Look for the terrain starting this far above the curve, so "
                                     "overhangs and bridges are ignored")
    terrain: PointerProperty(name="Terrain", type=bpy.types.Collection, update=_settings_changed,
                             description="Only use objects in this collection as terrain. Empty: all "
                                         "visible meshes that aren't water")
    material: PointerProperty(name="Material", type=bpy.types.Material,
                              description="Unused: add a material to the river mesh yourself")
    status: StringProperty(name="Status", default="")
    point_width: FloatProperty(name="Point Width", get=_get_pw, set=_set_pw, min=0.0, **DIST,
                               description="Width at the selected curve points (sets their radius)")
    point_offset: FloatProperty(name="Point Offset", get=_get_po, set=_set_po, **DIST,
                                description="Water offset at the selected curve points (stored in their tilt)")


# ----------------------------------------------------------------------------
# operators
# ----------------------------------------------------------------------------

def _active_curve(context):
    o = context.active_object
    if o is None:
        return None
    if o.type == "CURVE":
        return o
    name = o.get(CURVE_KEY)
    c = bpy.data.objects.get(name) if name else None
    return c if c is not None and c.type == "CURVE" else None


def _report_build(op, ok, msg):
    op.report({"INFO"} if ok else {"WARNING"}, msg)


class HWT_OT_river_make(bpy.types.Operator):
    """Build a water mesh along the active curve that follows it as you edit"""
    bl_idname = "hwt.river_make"
    bl_label = "Make River From Curve"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        o = context.active_object
        return o is not None and o.type == "CURVE"

    def execute(self, context):
        curve = context.active_object
        rs = curve.hwt_river
        rs.enabled = True
        river_collection(context, curve)
        try:   # the curve only guides the mesh: Foundry would export it as faceless geometry
            curve.nwo.export_this = False
        except Exception:  # noqa: BLE001
            pass
        ok, msg = rebuild(curve, discard=True, context=context, force_terrain=True)
        if ok and rs.target is not None and not any(sl.material for sl in rs.target.material_slots):
            self.report({"INFO"}, "Add a water material to %s to use the water generator" % rs.target.name)
        _report_build(self, ok, msg)
        if ok and rs.auto_uvs:
            setup_water_uvs(curve, context)
        if ok and rs.physics:
            for n in river_physics(curve, context):
                self.report({"INFO"}, n)
        return {"FINISHED"}


class HWT_OT_river_add(bpy.types.Operator):
    """Add a new river curve at the 3D cursor and build its water mesh"""
    bl_idname = "hwt.river_add"
    bl_label = "Add River Curve"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        loc = context.scene.cursor.location.copy()
        bpy.ops.curve.primitive_bezier_curve_add(location=loc, radius=20.0)
        curve = context.active_object
        curve.name = "River"
        curve.data.dimensions = "3D"
        return bpy.ops.hwt.river_make()


class HWT_OT_river_rebuild(bpy.types.Operator):
    """Rebuild the river mesh now"""
    bl_idname = "hwt.river_rebuild"
    bl_label = "Rebuild River"
    bl_options = {"REGISTER", "UNDO"}

    discard: BoolProperty(name="Discard Edits", default=False, options={"SKIP_SAVE"},
                          description="Throw away hand edits to the water mesh and rebuild from scratch")

    @classmethod
    def poll(cls, context):
        c = _active_curve(context)
        return c is not None and c.hwt_river.enabled

    def invoke(self, context, event):
        if self.discard:
            return context.window_manager.invoke_confirm(self, event)
        return self.execute(context)

    def execute(self, context):
        curve = _active_curve(context)
        ok, msg = rebuild(curve, discard=self.discard, context=context, force_terrain=True)
        _report_build(self, ok, msg)
        if ok and curve.hwt_river.auto_uvs:
            for n in setup_water_uvs(curve, context) or []:
                self.report({"INFO"}, n)
        if ok and curve.hwt_river.physics:
            for n in river_physics(curve, context):
                self.report({"INFO"}, n)
        return {"FINISHED"} if ok else {"CANCELLED"}


class HWT_OT_river_physics(bpy.types.Operator):
    """Rebuild this river's water physics volumes now"""
    bl_idname = "hwt.river_physics"
    bl_label = "Rebuild Physics Volumes"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        c = _active_curve(context)
        return c is not None and c.hwt_river.enabled and c.hwt_river.target is not None

    def execute(self, context):
        notes = river_physics(_active_curve(context), context)
        for n in notes:
            self.report({"INFO"}, n)
        return {"FINISHED"} if notes else {"CANCELLED"}


class HWT_OT_river_detach(bpy.types.Operator):
    """Stop the water mesh following its curve; it becomes an ordinary mesh you can edit freely"""
    bl_idname = "hwt.river_detach"
    bl_label = "Detach Water Mesh"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        c = _active_curve(context)
        return c is not None and c.hwt_river.target is not None

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        curve = _active_curve(context)
        tgt = curve.hwt_river.target
        me = tgt.data
        for n in (A_GEN, A_PARAM, A_THETA, A_SPLINE):
            a = me.attributes.get(n)
            if a is not None:
                me.attributes.remove(a)
        for k in (CURVE_KEY, "hwt_river_nv", "hwt_river_nf", "hwt_river_dims"):
            if k in tgt:
                del tgt[k]
        curve.hwt_river.target = None
        curve.hwt_river.enabled = False
        curve.hwt_river.status = ""
        self.report({"INFO"}, "%s no longer follows %s" % (tgt.name, curve.name))
        return {"FINISHED"}


class HWT_OT_river_select(bpy.types.Operator):
    """Select the river curve or its water mesh"""
    bl_idname = "hwt.river_select"
    bl_label = "Select"
    bl_options = {"REGISTER", "UNDO"}

    which: EnumProperty(items=[("CURVE", "Curve", ""), ("MESH", "Water Mesh", "")])

    def execute(self, context):
        curve = _active_curve(context)
        if curve is None:
            return {"CANCELLED"}
        ob = curve if self.which == "CURVE" else curve.hwt_river.target
        if ob is None:
            return {"CANCELLED"}
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        for o in context.selected_objects:
            o.select_set(False)
        ob.select_set(True)
        context.view_layer.objects.active = ob
        return {"FINISHED"}


class HWT_OT_river_reset_points(bpy.types.Operator):
    """Reset width and offset on the selected curve points (all points if none are selected)"""
    bl_idname = "hwt.river_reset_points"
    bl_label = "Reset Points"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        o = context.active_object
        return o is not None and o.type == "CURVE"

    def execute(self, context):
        curve = context.active_object
        pts = _selected_points(curve)
        if not pts:
            for sp in curve.data.splines:
                pts.extend(sp.bezier_points if sp.type == "BEZIER" else sp.points)
        for p in pts:
            p.radius = 1.0
            p.tilt = 0.0
        schedule(curve.name)
        return {"FINISHED"}


# ----------------------------------------------------------------------------
# panel
# ----------------------------------------------------------------------------

def draw_object_section(layout, context, ob):
    """River From Curve in Foundry's Object tab (ui/panel/__init__.py draw_object_properties) for
    curves and river meshes: each river's settings live on its own curve, so switching between
    curves switches between their settings."""
    rs = getattr(ob, "hwt_river", None)
    is_river = (ob.type == "CURVE" and rs is not None and rs.enabled) or (ob.type == "MESH" and ob.get(CURVE_KEY))
    if not is_river:
        try:
            from ... import utils
            if not utils.poll_ui(("scenario",)):
                return
        except Exception:  # noqa: BLE001
            return
    box = layout.box()
    box.label(text="River From Curve", icon="MOD_OCEAN")
    draw_river(box.column(), context)


class HWT_OT_river_tool(bpy.types.Operator):
    """Turn the active curve into a river, or add a new river curve at the 3D cursor; change curve settings in Object Properties"""
    bl_idname = "hwt.river_tool"
    bl_label = "River From Curve"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        o = context.active_object
        if o is not None and o.type == "CURVE" and not o.hwt_river.enabled:
            result = bpy.ops.hwt.river_make()
        else:
            result = bpy.ops.hwt.river_add()
        if "FINISHED" in result:
            _show_foundry_object_tab(context)
        return result


def _show_foundry_object_tab(context):
    """Switch Foundry's sidebar to its Object tab (as its own tab buttons do), where the river's
    settings are."""
    try:
        from ... import utils
        from ...ui.panel import PANELS_PROPS
        nwo = utils.get_scene_props()
        nwo.object_properties_active = True
        nwo.object_properties_expanded = True
        for p in PANELS_PROPS:
            if p != "object_properties" and not getattr(nwo, p + "_pinned", False):
                setattr(nwo, p + "_active", False)
    except Exception:  # noqa: BLE001
        return
    for area in context.screen.areas if context.screen else ():
        area.tag_redraw()


def add_menu_item(self, context):
    """Add > Curve > Halo River (next to Blender's curves, like Foundry's Halo Scale Model under Mesh).
    Scenario assets only, like Foundry's Decorator Cloud."""
    try:
        from ... import utils
        if not utils.poll_ui(("scenario",)):
            return
    except Exception:  # noqa: BLE001
        return
    self.layout.operator("hwt.river_add", text="Halo River", icon="MOD_OCEAN")


def draw_river(layout, context):
    """The River From Curve tool for the active curve (or its river mesh)."""
    o = context.active_object
    curve = _active_curve(context)
    if o is not None and o.type == "MESH" and curve is not None:
        box = layout.box()
        box.label(text="Built from curve '%s'" % curve.name, icon="CURVE_BEZCURVE")
        box.operator("hwt.river_select", text="Select Curve", icon="RESTRICT_SELECT_OFF").which = "CURVE"
        col = box.column(align=True)
        col.scale_y = 0.75
        col.label(text="Moving vertices by hand is kept when the")
        col.label(text="curve changes. Adding or deleting geometry")
        col.label(text="pauses updates (Detach to keep it).")
        return
    if curve is None:
        layout.label(text="Select a curve to build a river along", icon="INFO")
        layout.operator("hwt.river_add", icon="CURVE_BEZCURVE")
        return
    rs = curve.hwt_river
    if not rs.enabled:
        layout.operator("hwt.river_make", icon="MOD_OCEAN")
        return

    row = layout.row(align=True)
    row.prop(rs, "target", text="")
    row.operator("hwt.river_select", text="", icon="RESTRICT_SELECT_OFF").which = "MESH"
    row = layout.row(align=True)
    row.prop(rs, "live", toggle=True, icon="FILE_REFRESH")
    row.prop(rs, "auto_uvs", toggle=True, icon="UV")
    row.prop(rs, "physics", toggle=True, icon="MOD_FLUIDSIM")
    row = layout.row(align=True)
    row.operator("hwt.river_rebuild", text="Rebuild", icon="FILE_REFRESH")
    op = row.operator("hwt.river_rebuild", text="Discard Edits", icon="TRASH")
    op.discard = True
    if rs.status:
        col = layout.column(align=True)
        col.scale_y = 0.75
        for chunk in rs.status.split("; "):
            col.label(text=chunk, icon="ERROR" if chunk.startswith("Paused") or "folded" in chunk else "DOT")

    if context.mode == "EDIT_CURVE":
        box = layout.box()
        box.label(text="Selected Points", icon="CURVE_PATH")
        if _selected_points(curve):
            col = box.column(align=True)
            col.prop(rs, "point_width")
            col.prop(rs, "point_offset")
        else:
            box.label(text="Select curve points to set their width / offset")
        box.operator("hwt.river_reset_points", icon="LOOP_BACK")
        hint = box.column(align=True)
        hint.scale_y = 0.75
        hint.label(text="Alt+S scales width at the selected points")

    box = layout.box()
    box.label(text="Shape", icon="MOD_OCEAN")
    col = box.column(align=True)
    col.prop(rs, "width")
    col.prop(rs, "offset")
    box.prop(rs, "height_mode")
    col = box.column(align=True)
    col.prop(rs, "smooth")
    col.prop(rs, "downhill")
    col.prop(rs, "reverse")

    box = layout.box()
    box.label(text="Mesh", icon="MESH_GRID")
    col = box.column(align=True)
    col.prop(rs, "spacing")
    col.prop(rs, "across")
    col.prop(rs, "uv_tile")

    box = layout.box()
    box.label(text="Terrain", icon="MOD_DISPLACE")
    box.prop(rs, "terrain")
    box.prop(rs, "probe")

    if rs.physics:
        from . import physics, water_ui
        box = layout.box()
        box.label(text="Physics Volumes", icon="MOD_FLUIDSIM")
        body = box
        if rs.target is not None and physics.blocks_generation(rs.target):
            warn = box.column(align=True)
            warn.alert = True
            warn.label(text="Change Water Type to Surface", icon="ERROR")
            warn.label(text="for automatic physics generation")
            body = box.column()
            body.enabled = False
        water_ui.draw_physics_settings(body, rs, river=True)
        body.operator("hwt.river_physics", text="Rebuild Physics Volumes", icon="FILE_REFRESH")
    layout.operator("hwt.river_detach", icon="UNLINKED")


# Each river keeps its own physics volume settings: the same properties as the water generator's
# (scene) physics settings, copied onto HWT_RiverSettings before it's registered.
for _k, _v in water_ui.HWT_Settings.__annotations__.items():
    if _k.startswith("phys_") and _k != "phys_flow":
        HWT_RiverSettings.__annotations__[_k] = (_v.function(**_v.keywords)
                                                 if hasattr(_v, "function") and hasattr(_v, "keywords") else _v)


class _RiverPhysics:
    """Physics settings for one river: its own phys_* values and its Terrain collection; anything
    else comes from the scene's water settings."""

    def __init__(self, rs, scene_settings):
        self._rs, self._scene = rs, scene_settings

    def __getattr__(self, name):
        if name == "interaction_collection":
            return self._rs.terrain
        if name.startswith("phys_") and hasattr(self._rs, name):
            return getattr(self._rs, name)
        return getattr(self._scene, name)


classes = (HWT_RiverSettings, HWT_OT_river_tool, HWT_OT_river_make, HWT_OT_river_add, HWT_OT_river_rebuild, HWT_OT_river_physics,
           HWT_OT_river_detach,
           HWT_OT_river_select, HWT_OT_river_reset_points)


def register():
    bpy.types.Object.hwt_river = PointerProperty(type=HWT_RiverSettings)
    bpy.types.VIEW3D_MT_curve_add.append(add_menu_item)
    if on_depsgraph not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(on_depsgraph)


def unregister():
    bpy.types.VIEW3D_MT_curve_add.remove(add_menu_item)
    if on_depsgraph in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(on_depsgraph)
    for t in (_flush, _flush_uvs):
        if bpy.app.timers.is_registered(t):
            bpy.app.timers.unregister(t)
    del bpy.types.Object.hwt_river
