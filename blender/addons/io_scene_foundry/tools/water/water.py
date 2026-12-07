"""Water tool: detect Halo water surfaces, analyse the geometry they touch,
lay out their UV maps and generate / create the global shape texture.

What the engine reads (from water.fx / water_shading.fx, and checked against
Bungie's Valhalla water in Foundry):

Halo 3 / ODST water surface
    UV0  texcoord: wave, foam and bump tiling, river flow direction
    UV1  local_info: X = displacement scale (texture space -> geometry, in JMS
         units), Y = water depth below the surface in JMS units (world units
         x 100).  Depth drives shallow-water wave damping, ripple damping and
         "bankalpha = depth" transparency.  Valhalla: X = 317.76 everywhere,
         Y = measured depth (0.61 m -> 20.0, 18.84 m -> 618).
    UV2  must exist (copied from UV0 here)
    UV3  base_tex: global shape texture + watercolor texture, 0..1
Halo: Reach water surface (Reach water.fx / water_shading.fx)
    UV0  texcoord as above
    UV1  base_tex: the only water stream; global shape (through
         global_shape_texture_xform) and watercolor texture, 0..1
    No depth stream: depth fading is done at runtime from the depth buffer
    (water_murkiness), so the painted alpha is the bank fade.

Global shape texture
    R  height scale: wave displacement along the normal (Reach: also ripples)
    G  choppiness scale (sideways displacement)
    B  foam mask (foam = paint / both)
    A  bank alpha: Reach only, with bankalpha = from_shape_texture_alpha (it also
       damps refraction distortion near banks).  H3/ODST never read A; their bank
       alpha comes from UV1 depth (bankalpha = depth) or the watercolor alpha.

Halo 4 water surface (H4 water.material_shader)
    UV0  texcoord: wave / foam tiling, flow, alpha_map; the X edge fades
    No global shape texture.  Wave intensity is per vertex: Foundry exports the
    first color attribute as colorSet1 and Tool stores it as the water scale
    (position.w).  The shader uses waterIntensity = 1 - wscl to scale choppiness
    and ripples and to fade the water, so red 0 = full waves, 1 = calm.  Bungie's
    Valhalla river: red 1 on the bank vertices, 0 in the channel, G = B = 0.
"""

import math
import os

import bpy
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree

from ..texture_paint import core, prefs, session, tiff_io
from . import uvstraighten

WATER_GAMES = ("H3EK", "ODSTEK", "HREK")     # global shape / water color textures
VERTEX_GAMES = ("H4EK",)                       # wave intensity in a vertex color
ALL_GAMES = WATER_GAMES + VERTEX_GAMES
INTENSITY_ATTR = "Color"
CHANNEL_NAMES = ("Displacement", "Choppiness", "Foam", "Opacity")
JMS_PER_WU = 100.0
MASK_ATTR = "hwt_straighten"   # FACE int attribute: 1 = straighten this face's UV0

# Foundry mesh types that are never "real" geometry the water touches
_SKIP_MESH_TYPES = ("water", "portal", "seam", "boundary", "cookie", "fog", "obb", "soft_ceiling",
                    "soft_kill", "streaming", "lightmap_only", "lightmap_region", "lightmap_exclude")


def vertex_game(game):
    """True for games whose water takes its wave intensity from vertex color (Halo 4)."""
    return game in VERTEX_GAMES


def h4_project(context=None):
    """True when the current Foundry project is a Halo 4 one."""
    try:
        p = prefs.get(context or bpy.context)
        return vertex_game(p.game if p else "")
    except Exception:  # noqa: BLE001
        return False


def uv0_axis(s):
    """"U" or "V": the UV0 flow axis setting (Halo 4 projects have their own, +Y by default)."""
    return s.uv0_flow_axis_h4 if h4_project() else s.uv0_flow_axis


def edge_fade_uvs(s):
    """Halo 4 Edge Fade UVs: UV0 X runs 0-1 across the river, centred on 0.5 (needs flow along +Y)."""
    return h4_project() and bool(getattr(s, "uv0_edge_fade", False)) and uv0_axis(s) == "V"


def layout(game):
    if vertex_game(game):
        return {"visual": 0, "count": 1, "names": ("UVMap",)}
    if game == "HREK":
        return {"visual": 0, "shape": 1, "count": 2, "names": ("UVMap", "water_global_shape")}
    return {"visual": 0, "local": 1, "extra": 2, "shape": 3, "count": 4,
            "names": ("UVMap", "water_local_info", "water_extra", "water_global_shape")}


def shape_uv_spec(game):
    return "#%d" % layout(game)["shape"]


# ----------------------------------------------------------------------------
# detection
# ----------------------------------------------------------------------------

def _shader_path(m):
    try:
        return str(m.nwo.shader_path)
    except Exception:  # noqa: BLE001
        return ""


def _mesh_type(o):
    try:
        return str(o.nwo.mesh_type).lower()
    except Exception:  # noqa: BLE001
        return ""


def foundry_group(material, kind):
    return session.foundry_group(material, kind)


def water_group_node(material):
    """The Foundry water shader node in a material, if any."""
    return session.foundry_group(material, "water")


def linked_image(group, wants):
    return session.linked_image(group, wants)


def is_shape_input(name):
    return name.lower().startswith("global_shape_texture")


_MATERIAL_WATER = {}   # .material path -> True when its material shader is a water shader


def _material_shader_is_water(path):
    """Halo 4 .material: does it use a water material shader?  Read once with Foundry's tag API,
    falling back to the material's own name."""
    key = path.lower()
    if key in _MATERIAL_WATER:
        return _MATERIAL_WATER[key]
    result = "water" in os.path.basename(key)
    try:
        from ...tags.shader import MaterialMetadataTag
        try:
            from ...tags.backend import read_only_tags
        except Exception:  # noqa: BLE001
            from contextlib import nullcontext as read_only_tags
        with read_only_tags(), MaterialMetadataTag(path=path) as tag:
            ref = str(tag.reference(tag.tag.root(), "material shader") or "")
        if ref:
            stem = os.path.splitext(os.path.basename(ref.replace("\\", "/")))[0].lower()
            result = "water" in stem
    except Exception:  # noqa: BLE001
        pass
    _MATERIAL_WATER[key] = result
    return result


def is_water_material(m):
    if m is None:
        return False
    path = _shader_path(m)
    if path.lower().endswith(".shader_water"):
        return True
    if path.lower().endswith(".material") and _material_shader_is_water(path):
        return True
    return water_group_node(m) is not None


def is_water_object(o):
    """A visible water surface (not a physics-only volume)."""
    if o is None or o.type != "MESH":
        return False
    try:
        if o.get("hwt_physics_source") or str(o.nwo.water_type) == "PHYSICS":
            return False
    except Exception:  # noqa: BLE001
        pass
    if "water_surface" in _mesh_type(o):
        return True
    return any(is_water_material(s.material) for s in o.material_slots)


def find_global_shape(material):
    """-> (image, note): the texture plugged into the Foundry water node's global_shape_texture."""
    if material is None or material.node_tree is None:
        return None, "no material"
    group = water_group_node(material)
    if group is None:
        return None, "no Foundry water shader node"
    node, _n = linked_image(group, is_shape_input)
    return (node.image, "") if node else (None, "nothing plugged into global_shape_texture")


def _is_watercolor_input(name):
    n = name.lower().replace(" ", "_")
    return "watercolor" in n.replace("_", "") and "texture" in n


def find_watercolor(material):
    """-> (image, note): the texture plugged into the Foundry water node's watercolor_texture."""
    if material is None or material.node_tree is None:
        return None, "no material"
    group = water_group_node(material)
    if group is None:
        return None, "no Foundry water shader node"
    node, _n = linked_image(group, _is_watercolor_input)
    return (node.image, "") if node else (None, "nothing plugged into watercolor_texture")


def has_watercolor_input(material):
    group = water_group_node(material)
    return group is not None and any(_is_watercolor_input(i.name) for i in group.inputs)


def water_objects(context):
    return [o for o in context.selected_objects if is_water_object(o)]


# ----------------------------------------------------------------------------
# units
# ----------------------------------------------------------------------------

def units_per_wu(context, s=None):
    """Blender units per Halo world unit, from Foundry's scene Scale setting."""
    from ..texture_paint import prefs
    return max(prefs.units_per_wu(context), 1e-6)


# ----------------------------------------------------------------------------
# geometry the water interacts with
# ----------------------------------------------------------------------------

def _world_bounds(obj):
    mw = np.array(obj.matrix_world, dtype=np.float64)
    pts = np.array([tuple(c) for c in obj.bound_box], dtype=np.float64) @ mw[:3, :3].T + mw[:3, 3]
    return pts.min(axis=0), pts.max(axis=0)


class Interaction:
    """BVH of the geometry near the water (terrain, rocks, banks...)."""

    def __init__(self, context, s, waters):
        self.bvh = None
        # Z is stretched inside the BVH so "nearest geometry" favours things at water
        # level (banks, rocks breaking the surface) over the riverbed below.
        self.zs = max(float(getattr(s, "vertical_weight", 4.0)), 1e-3)
        self.object_count = 0
        self.tri_count = 0
        if not waters:
            return
        lo = np.min([_world_bounds(o)[0] for o in waters], axis=0)
        hi = np.max([_world_bounds(o)[1] for o in waters], axis=0)
        pad = max(s.foam_width, s.calm_width, 0.0) * 2.0 + 1.0
        lo = lo - np.array([pad, pad, s.max_depth + s.probe_height])
        hi = hi + np.array([pad, pad, s.probe_height + pad])

        if s.interaction_collection is not None:
            candidates = list(s.interaction_collection.all_objects)
        else:
            candidates = [o for o in context.view_layer.objects if o.visible_get()]
        water_set = {o.name for o in waters}
        dg = context.evaluated_depsgraph_get()
        verts, tris, offset = [], [], 0
        for o in candidates:
            if o.type != "MESH" or o.name in water_set or is_water_object(o):
                continue
            mt = _mesh_type(o)
            if any(k in mt for k in _SKIP_MESH_TYPES):
                continue
            olo, ohi = _world_bounds(o)
            if np.any(ohi < lo) or np.any(olo > hi):
                continue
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
                tris.append(tv.reshape(-1, 3) + offset)
                offset += nv
                self.object_count += 1
            finally:
                oe.to_mesh_clear()
        if verts:
            v = np.concatenate(verts)
            v[:, 2] *= self.zs
            t = np.concatenate(tris)
            self.tri_count = len(t)
            self.bvh = BVHTree.FromPolygons(v.tolist(), t.tolist(), all_triangles=True)

    def measure(self, pts, s, want_near=True):
        """pts [N,3] world -> (depth [N], near [N], toward [N,2]).

        depth:  water depth below each point (scene units, 0 on/under a bank)
        near:   distance to the nearest geometry, with vertical offsets weighted by
                vertical_weight (so a riverbed far below counts as further away)
        toward: horizontal unit direction from the point to that geometry
        """
        n = len(pts)
        depth = np.full(n, float(s.max_depth))
        near = np.full(n, 1e9)
        toward = np.zeros((n, 2))
        if self.bvh is None:
            return depth, near, toward
        k = self.zs
        down = Vector((0.0, 0.0, -1.0))
        up = Vector((0.0, 0.0, 1.0))
        probe = float(s.probe_height)
        reach = (probe + float(s.max_depth)) * k
        up_reach = max(float(s.max_depth), 10.0) * k
        near_max = (max(s.foam_width, s.calm_width) * 3.0 + 1.0) * k
        ray_cast = self.bvh.ray_cast
        find_nearest = self.bvh.find_nearest
        for i in range(n):
            x, y, z = pts[i]
            zk = z * k
            loc, nrm, _idx, _d = ray_cast(Vector((x, y, zk + probe * k)), down, reach)
            if loc is not None:
                # hitting a downward-facing face first means we started inside a solid
                depth[i] = 0.0 if nrm.z < 0 else z - loc.z / k
            else:
                # nothing below: buried under ground (an upward-facing surface above us)?
                loc2, nrm2, _i2, _d2 = ray_cast(Vector((x, y, zk)), up, up_reach)
                if loc2 is not None and nrm2.z > 0:
                    depth[i] = 0.0
            if want_near:
                q, _n, _j, dist = find_nearest(Vector((x, y, zk)), near_max)
                if q is not None:
                    near[i] = dist
                    dx, dy = q.x - x, q.y - y
                    ln = math.hypot(dx, dy)
                    if ln > 1e-9:
                        toward[i] = (dx / ln, dy / ln)
        np.clip(depth, 0.0, float(s.max_depth), out=depth)
        return depth, near, toward


# ----------------------------------------------------------------------------
# UV layout
# ----------------------------------------------------------------------------

def _mesh_arrays(obj):
    me = obj.data
    nv, nl = len(me.vertices), len(me.loops)
    co = np.empty(nv * 3)
    me.vertices.foreach_get("co", co)
    mw = np.array(obj.matrix_world)
    world = co.reshape(-1, 3) @ mw[:3, :3].T + mw[:3, 3]
    loop_vert = np.empty(nl, dtype=np.int64)
    me.loops.foreach_get("vertex_index", loop_vert)
    return world, loop_vert


def _get_uv(layer, nl):
    a = np.empty(nl * 2)
    layer.uv.foreach_get("vector", a)
    return a.reshape(-1, 2)


def _set_uv(layer, uv):
    layer.uv.foreach_set("vector", np.ascontiguousarray(uv, dtype=np.float64).ravel())


def planar_fit(xy, lo, hi, margin):
    """Top-down projection of world XY into 0..1, uniform scale, centred, with a margin."""
    ext = float(max(hi[0] - lo[0], hi[1] - lo[1], 1e-6))
    off = np.array([(ext - (hi[0] - lo[0])) / 2.0, (ext - (hi[1] - lo[1])) / 2.0])
    return margin + (xy - lo + off) / ext * (1.0 - 2.0 * margin)


def straighten_mask(me):
    """Per-polygon bool array of faces marked for UV0 straightening, or None if never marked."""
    attr = me.attributes.get(MASK_ATTR)
    if attr is None or attr.domain != "FACE":
        return None
    vals = np.zeros(len(me.polygons), dtype=np.int64)
    attr.data.foreach_get("value", vals)
    return vals != 0


def _face_islands(me, sel):
    """Connected groups (through shared edges) of the selected polygon indices."""
    nl = len(me.loops)
    loop_edge = np.empty(nl, dtype=np.int64)
    me.loops.foreach_get("edge_index", loop_edge)
    starts = np.empty(len(me.polygons), dtype=np.int64)
    totals = np.empty(len(me.polygons), dtype=np.int64)
    me.polygons.foreach_get("loop_start", starts)
    me.polygons.foreach_get("loop_total", totals)
    parent = list(range(len(me.polygons)))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    owner = {}
    for pi in np.nonzero(sel)[0].tolist():
        for e in loop_edge[starts[pi]:starts[pi] + totals[pi]].tolist():
            if e in owner:
                ra, rb = find(owner[e]), find(pi)
                if ra != rb:
                    parent[ra] = rb
            else:
                owner[e] = pi
    groups = {}
    for pi in np.nonzero(sel)[0].tolist():
        groups.setdefault(find(pi), []).append(pi)
    return list(groups.values()), starts, totals


def straighten_uv0(obj, s, world, loop_vert, layer0):
    """Straighten UV0 along the river on marked (or all) faces, without seams.

    Works per connected piece of the mesh: inside a piece every vertex ends up
    with exactly one UV (connected faces stay connected in UV0); only separate
    water planes become separate UV islands.  Unmarked faces keep their old
    layout, fitted onto the straightened part where they meet.  Returns notes.
    """
    if hasattr(obj, "get") and obj.get("hwt_river_curve"):
        return ["%s: UV0 comes from its river curve (already straight, no seams)" % obj.name]
    me = obj.data
    npoly = len(me.polygons)
    mask = straighten_mask(me)
    mode = s.uv0_straighten
    if mode == "MARKED" or (mode == "AUTO" and mask is not None and mask.any()):
        sel = mask if mask is not None else np.zeros(npoly, dtype=bool)
        scope = "marked faces"
    else:
        sel = np.ones(npoly, dtype=bool)
        scope = "whole mesh"
    if not sel.any():
        return ["%s: no faces marked for UV0 straightening" % obj.name]
    pieces, starts, totals = _face_islands(me, np.ones(npoly, dtype=bool))
    me.calc_loop_triangles()
    nt = len(me.loop_triangles)
    tv = np.empty(nt * 3, dtype=np.int64)
    tp = np.empty(nt, dtype=np.int64)
    me.loop_triangles.foreach_get("vertices", tv)
    me.loop_triangles.foreach_get("polygon_index", tp)
    tv = tv.reshape(-1, 3)
    nl = len(loop_vert)
    uv0 = _get_uv(layer0, nl)
    # one UV per vertex: average of its corners (also removes any old seams)
    nv = len(world)
    acc = np.zeros((nv, 2))
    cnt = np.zeros(nv)
    np.add.at(acc, loop_vert, uv0)
    np.add.at(cnt, loop_vert, 1.0)
    old_vuv = acc / np.maximum(cnt, 1.0)[:, None]

    notes = []
    changed = False
    axis, unit = uv0_axis(s), edge_fade_uvs(s)
    for piece in pieces:
        piece_mask = np.zeros(npoly, dtype=bool)
        piece_mask[piece] = True
        marked = piece_mask & sel
        if not marked.any():
            continue
        islands, _s, _t = _face_islands(me, marked)
        fixed = np.zeros(nv, dtype=bool)
        fixed_uv = np.zeros((nv, 2))
        hits = np.zeros(nv)
        ok_faces = 0
        for isl in islands:
            isl_mask = np.zeros(npoly, dtype=bool)
            isl_mask[isl] = True
            uv, info = uvstraighten.straighten(world, tv[isl_mask[tp]], tile=s.uv0_tile_size, flip=s.uv0_flip,
                                               axis=axis, context_points=world, across_unit=unit)
            if uv is None:
                notes.append("%s: couldn't straighten %d face(s): %s" % (obj.name, len(isl), info.get("reason", "")))
                continue
            verts = np.unique(tv[isl_mask[tp]])
            fixed_uv[verts] += uv[verts]
            hits[verts] += 1.0
            fixed[verts] = True
            ok_faces += len(isl)
            along, across = ((info["u_scale"], info["v_scale"]) if axis == "U"
                             else (info["v_scale"], info["u_scale"]))
            notes.append("%s: straightened %d faces (%s): %.0f long x %.1f wide, %.2f / %.2f units per UV "
                         "along / across, flows along +%s%s" % (obj.name, len(isl), scope, info["length"],
                                                                info["width"], along, across,
                                                                {"U": "X", "V": "Y"}.get(axis, axis),
                                                                ", X 0-1 bank to bank" if unit else ""))
        if not ok_faces:
            continue
        fixed_uv[fixed] /= hits[fixed][:, None]  # a vertex touching two islands gets their average
        piece_tris = tv[piece_mask[tp]]
        vuv, binfo = uvstraighten.blend_into(world, piece_tris, fixed, fixed_uv, old_vuv)
        loops = np.concatenate([np.arange(starts[pi], starts[pi] + totals[pi]) for pi in piece])
        uv0[loops] = vuv[loop_vert[loops]]
        changed = True
        if len(piece) > ok_faces:
            notes.append("%s: blended the other %d face(s) of that piece in without seams%s, %d folded" % (
                obj.name, len(piece) - ok_faces,
                (" (old layout turned %.0f deg, scaled x%.2f)" % (binfo["rotation"], binfo["scale"]))
                if binfo.get("fitted") else "", binfo["folded"]))
    if changed:
        _set_uv(layer0, uv0)
    return notes


def setup_uvs(context, s, game, objs, inter):
    """Create / fill the UV maps each water object needs. Returns a list of notes."""
    lay = layout(game)
    upwu = units_per_wu(context, s)
    jms_per_unit = JMS_PER_WU / upwu
    notes = []

    # shared top-down space so several meshes can share one global shape texture
    all_xy = np.concatenate([_mesh_arrays(o)[0][:, :2] for o in objs])
    lo_all, hi_all = all_xy.min(axis=0), all_xy.max(axis=0)
    horizon = None   # Halo 4 Horizon Fade UVs: the XY where UV0 is (0.5, 0.5)
    if vertex_game(game) and getattr(s, "uv0_horizon", False):
        if s.uv0_horizon_center == "CURSOR":
            horizon = np.array(context.scene.cursor.location)[:2]
        else:
            horizon = (lo_all + hi_all) * 0.5

    for obj in objs:
        me = obj.data
        world, loop_vert = _mesh_arrays(obj)
        nl = len(loop_vert)
        created = []
        while len(me.uv_layers) < lay["count"]:
            idx = len(me.uv_layers)
            me.uv_layers.new(name=lay["names"][idx], do_init=False)
            created.append(idx)
        layers = me.uv_layers
        for l in layers:
            l.active_render = False
        layers[0].active_render = True

        # UV0: keep the artist's flow/tiling UVs; make a simple tiling one if missing
        if 0 in created:
            tile = max(s.uv0_tile_size, 1e-6)
            _set_uv(layers[0], world[loop_vert][:, :2] / tile)
            notes.append("%s: no UV0, made a top-down one (%.3g units per tile)" % (obj.name, tile))
        if horizon is not None:
            tile = max(s.uv0_tile_size, 1e-6)
            _set_uv(layers[0], (world[loop_vert][:, :2] - horizon) / tile + 0.5)
            notes.append("%s: top-down horizon fade UV0, X 0.5 at the %s (%.3g units per tile)" % (
                obj.name, "3D cursor" if s.uv0_horizon_center == "CURSOR" else "selection centre", tile))
        elif s.uv0_straighten != "OFF":
            notes.extend(straighten_uv0(obj, s, world, loop_vert, layers[0]))

        if game != "HREK" and not vertex_game(game):   # H3/ODST: UV1 depth, UV2 copy
            depth, _near, _t = inter.measure(world, s, want_near=False)
            x = np.full(len(world), float(s.uv1_displacement))
            if s.uv1_reduce_shallow:
                x *= core.smoothstep(0.0, max(s.uv1_shallow_depth, 1e-6), depth)
            y = depth * jms_per_unit * s.uv1_depth_scale
            uv1 = np.stack([x, y], axis=1)[loop_vert]
            _set_uv(layers[lay["local"]], uv1)
            _set_uv(layers[lay["extra"]], _get_uv(layers[0], nl))  # UV2 is always a copy of UV0

        if "shape" not in lay:   # Halo 4: UV0 only
            me.update()
            continue
        shape_idx = lay["shape"]
        keep = False
        if shape_idx not in created and s.shape_uv_keep:
            cur = _get_uv(layers[shape_idx], nl)
            keep = bool(len(cur)) and cur.min() >= -1e-4 and cur.max() <= 1.0 + 1e-4
        if keep:
            notes.append("%s: kept existing global shape UVs (already inside 0-1)" % obj.name)
        else:
            if s.shape_uv_shared:
                lo, hi = lo_all, hi_all
            else:
                lo, hi = world[:, :2].min(axis=0), world[:, :2].max(axis=0)
            _set_uv(layers[shape_idx], planar_fit(world[loop_vert][:, :2], lo, hi, s.shape_uv_margin))
        me.update()
    return notes


def check_layout(obj, game):
    """-> (ok, message) about an object's UV maps for this game."""
    lay = layout(game)
    n = len(obj.data.uv_layers)
    if n < lay["count"]:
        return False, "%d of %d UV maps" % (n, lay["count"])
    if vertex_game(game):
        return intensity_status(obj)
    return True, "%d UV maps" % n


# ----------------------------------------------------------------------------
# Halo 4 wave intensity (vertex color red = water scale)
# ----------------------------------------------------------------------------

def _color_order(me):
    """Color attributes in the order Foundry exports them (tension / pca_mask aren't vertex colors)."""
    return [a.name for a in me.color_attributes if a.name.lower() not in ("tension", "pca_mask")]


def intensity_status(obj):
    """-> (ok, message) about an object's wave intensity vertex color."""
    me = obj.data
    if me.color_attributes.get(INTENSITY_ATTR) is None:
        return False, "no wave intensity"
    order = _color_order(me)
    if order and order[0] != INTENSITY_ATTR:
        return False, "%s isn't the first color attribute" % INTENSITY_ATTR
    return True, "wave intensity set"


def intensity_attribute(me):
    """The wave intensity color attribute, made (all full waves) if missing. -> (attribute, notes)."""
    notes = []
    attr = me.color_attributes.get(INTENSITY_ATTR)
    if attr is None:
        attr = me.color_attributes.new(INTENSITY_ATTR, "FLOAT_COLOR", "POINT")
        rgba = np.zeros((len(attr.data), 4), dtype=np.float32)
        rgba[:, 3] = 1.0
        attr.data.foreach_set("color", rgba.ravel())
    order = _color_order(me)
    if order and order[0] != INTENSITY_ATTR:
        notes.append("%s: '%s' isn't the first color attribute, so it may not export as colorSet1 "
                     "(remove or apply the ones above it)" % (me.name, INTENSITY_ATTR))
    try:
        me.color_attributes.active_color = attr
        me.color_attributes.render_color_index = [a.name for a in me.color_attributes].index(attr.name)
    except Exception:  # noqa: BLE001
        pass
    return attr, notes


def intensity_params(s):
    """The displacement inputs of core.water_channels, from the wave intensity settings."""
    p = channel_params(s)
    p.update(disp_strength=s.wi_strength, disp_full_depth=s.wi_full_depth, disp_calm=s.wi_calm,
             calm_width=s.wi_calm_width, disp_start=s.wi_start, disp_start_length=s.wi_start_length)
    return p


def _vertex_downstream(obj, s, world, loop_vert):
    """Each vertex's distance down the river from the mesh's upstream start (inf where unknown), or None."""
    me = obj.data
    axis = flow_axis(s, obj)
    if axis == "NONE" or not len(me.uv_layers):
        return None
    me.calc_loop_triangles()
    nt = len(me.loop_triangles)
    if not nt:
        return None
    tl = np.empty(nt * 3, dtype=np.int64)
    me.loop_triangles.foreach_get("loops", tl)
    tl = tl.reshape(-1, 3)
    uv0 = _get_uv(me.uv_layers[0], len(loop_vert))
    nv = len(world)
    ti = np.full(nv, -1, dtype=np.int64)
    corner = np.zeros(nv, dtype=np.int64)
    v = loop_vert[tl].ravel()
    ti[v] = np.repeat(np.arange(nt), 3)
    corner[v] = np.tile(np.arange(3), nt)
    out = np.full(nv, np.inf)
    has = ti >= 0
    if has.any():
        tris = [(world[loop_vert[tl]], None, uv0[tl], axis)]
        out[has] = downstream_distance(tris, ti[has], np.eye(3)[corner[has]])
    return out


def generate_intensity(context, s, objs, inter):
    """Write each Halo 4 water mesh's wave intensity into its vertex color red. -> (done, notes)."""
    params = intensity_params(s)
    done, notes = [], []
    for obj in objs:
        me = obj.data
        n = len(me.vertices)
        if not n:
            continue
        world, loop_vert = _mesh_arrays(obj)
        depth, near, _toward = inter.measure(world, s)
        start = _vertex_downstream(obj, s, world, loop_vert) if params["disp_start"] > 0.0 else None
        zero = np.zeros(n)
        intensity = core.water_channels(depth, near, zero, zero, params, downstream=start)[:, 0]
        wscl = (1.0 - intensity).astype(np.float32)
        attr, attr_notes = intensity_attribute(me)
        notes.extend(attr_notes)
        rgba = np.empty(len(attr.data) * 4, dtype=np.float32)
        attr.data.foreach_get("color", rgba)
        rgba = rgba.reshape(-1, 4)
        rgba[:, 0] = wscl if attr.domain == "POINT" else wscl[loop_vert]
        attr.data.foreach_set("color", rgba.ravel())
        me.update()
        calm = 100.0 * float((wscl > 0.5).mean())
        done.append("%s (%d vertices, %.0f%% mostly calm)" % (obj.name, n, calm))
    return done, notes


# ----------------------------------------------------------------------------
# global shape texture
# ----------------------------------------------------------------------------

def channel_params(s):
    return dict(
        foam_width=s.foam_width, calm_width=s.calm_width,
        disp_strength=s.disp_strength, disp_full_depth=s.disp_full_depth, disp_calm=s.disp_calm,
        chop_base=s.chop_base, chop_boost=s.chop_boost, flow_influence=s.flow_influence,
        disp_start=getattr(s, "disp_start", 0.0), disp_start_length=getattr(s, "disp_start_length", 20.0),
        chop_start=getattr(s, "chop_start", 0.0), chop_start_length=getattr(s, "chop_start_length", 20.0),
        foam_opacity=s.foam_opacity, foam_strength=s.foam_strength, foam_breakup=s.foam_breakup,
        foam_shallow_depth=s.foam_shallow_depth, foam_shallow=s.foam_shallow,
        foam_bank_fade=getattr(s, "foam_bank_fade", 0.0),
        opacity=s.opacity_level, opacity_shore_fade=s.opacity_shore_fade, opacity_full_depth=s.opacity_full_depth,
    )


RIVER_CURVE_KEY = "hwt_river_curve"   # set on River From Curve meshes (their UV0 is already straight)
RIVER_AXIS_KEY = "hwt_river_axis"     # "+U" / "+V": the flow axis a River From Curve mesh was built with


def flow_axis(s, obj=None):
    """The UV0 direction the water flows in, from the UV0 river flow settings: "+U", "-V"... or "NONE"
    with Flow Influence at 0.  Straightening lays UV0 out so the water always runs along +U/+V (Reverse
    Flow flips the layout); with Straighten Off, Reverse Flow means the existing UV0 runs backwards."""
    if float(getattr(s, "flow_influence", 1.0)) <= 0.0:
        return "NONE"
    if obj is not None and callable(getattr(obj, "get", None)) and obj.get(RIVER_CURVE_KEY):
        return str(obj.get(RIVER_AXIS_KEY, "+U"))
    axis = uv0_axis(s)
    if s.uv0_straighten == "OFF" and s.uv0_flip:
        return "-" + axis
    return "+" + axis


def _uv_jacobian(world_tri, uv0_tri):
    """Per-triangle dP/du and dP/dv (N,3,2) from world positions and UV0."""
    e = np.stack([world_tri[:, 1] - world_tri[:, 0], world_tri[:, 2] - world_tri[:, 0]], axis=2)  # N,3,2
    t = np.stack([uv0_tri[:, 1] - uv0_tri[:, 0], uv0_tri[:, 2] - uv0_tri[:, 0]], axis=2)          # N,2,2
    det = t[:, 0, 0] * t[:, 1, 1] - t[:, 0, 1] * t[:, 1, 0]
    ok = np.abs(det) > 1e-12
    inv = np.zeros_like(t)
    inv[ok, 0, 0] = t[ok, 1, 1] / det[ok]
    inv[ok, 0, 1] = -t[ok, 0, 1] / det[ok]
    inv[ok, 1, 0] = -t[ok, 1, 0] / det[ok]
    inv[ok, 1, 1] = t[ok, 0, 0] / det[ok]
    return np.einsum("nij,njk->nik", e, inv)  # N,3,2: columns dP/du, dP/dv


def _flow_dirs(world_tri, uv0_tri, axis):
    """Per-triangle horizontal flow direction from the UV0 gradient (N,2), or None."""
    if axis == "NONE":
        return None
    j = _uv_jacobian(world_tri, uv0_tri)
    col = 1 if axis in ("+V", "-V") else 0
    sign = -1.0 if axis.startswith("-") else 1.0
    f = j[:, :2, col] * sign
    length = np.linalg.norm(f, axis=1, keepdims=True)
    return np.where(length > 1e-12, f / np.maximum(length, 1e-12), 0.0)


def downstream_distance(tris, ti, bary):
    """Distance (scene units) of each sample down the river from its mesh's upstream start, measured
    along UV0's flow direction; inf where a mesh has no flow direction."""
    out = np.full(len(ti), np.inf)
    off = 0
    for world, _shape_uv, uv0, axis in tris:
        n = len(world)
        if axis != "NONE" and n:
            sel = (ti >= off) & (ti < off + n)
            if sel.any():
                col = 1 if axis in ("+V", "-V") else 0
                sign = -1.0 if axis.startswith("-") else 1.0
                coord = sign * uv0[:, :, col]                       # N,3 along the flow
                here = np.einsum("mk,mk->m", bary[sel], coord[ti[sel] - off])
                per_uv = np.linalg.norm(_uv_jacobian(world, uv0)[:, :, col], axis=1)
                per_uv = per_uv[np.isfinite(per_uv) & (per_uv > 0)]
                scale = float(np.median(per_uv)) if len(per_uv) else 0.0
                out[sel] = np.maximum(here - coord.min(), 0.0) * scale
        off += n
    return out


def resize_bilinear(img, w, h):
    sh, sw = img.shape[:2]
    if (sw, sh) == (w, h):
        return img
    fx = (np.arange(w) + 0.5) * sw / w - 0.5
    fy = (np.arange(h) + 0.5) * sh / h - 0.5
    x0 = np.clip(np.floor(fx).astype(int), 0, sw - 1)
    y0 = np.clip(np.floor(fy).astype(int), 0, sh - 1)
    x1 = np.clip(x0 + 1, 0, sw - 1)
    y1 = np.clip(y0 + 1, 0, sh - 1)
    ax = np.clip(fx - x0, 0, 1)[None, :, None]
    ay = np.clip(fy - y0, 0, 1)[:, None, None]
    return (img[y0][:, x0] * (1 - ax) * (1 - ay) + img[y0][:, x1] * ax * (1 - ay)
            + img[y1][:, x0] * (1 - ax) * ay + img[y1][:, x1] * ax * ay)


# bankalpha option -> where Generate puts the bank alpha ("WHITE" = both alphas filled white)
BANKALPHA_TARGET = {"paint": "COLOR", "from_shape_texture_alpha": "SHAPE", "depth": "WHITE", "none": "WHITE"}


def _bankalpha_from_tag(material):
    """The bankalpha option of the material's shader_water tag, read with Foundry's tag API, or None."""
    path = _shader_path(material)
    if not path or not path.lower().endswith(".shader_water"):
        return None
    try:
        from ...tags.shader_converter import ShaderTag
    except Exception:  # noqa: BLE001
        return None
    try:
        from ...tags.backend import read_only_tags
    except Exception:  # noqa: BLE001
        from contextlib import nullcontext as read_only_tags
    try:
        with read_only_tags(), ShaderTag(path=path, hide_prints=True, raise_on_error=False) as shader:
            if not getattr(shader, "valid", False) or shader.block_options is None:
                return None
            shader._get_info(shader.definition.Path)
            categories = list(shader.category_parameters or {})
            if "bankalpha" not in categories:
                return None
            index = categories.index("bankalpha")
            names = list(shader.category_parameters["bankalpha"])
            value = shader._option_value_from_index(index)
            return names[value] if 0 <= value < len(names) else (names[0] if names else None)
    except Exception:  # noqa: BLE001
        return None


def _bankalpha_from_node(material):
    """The bankalpha menu on the material's Foundry water node, or None."""
    node = water_group_node(material)
    sock = node.inputs.get("bankalpha") if node is not None else None
    if sock is not None and getattr(sock, "type", "") == "MENU":
        try:
            return str(sock.default_value)
        except Exception:  # noqa: BLE001
            return None
    return None


def bankalpha_option(material):
    """-> (option name or None, where it came from) for a water material: its shader_water tag first,
    then the bankalpha menu of its Foundry water node."""
    option = _bankalpha_from_tag(material)
    if option:
        return option, "tag"
    option = _bankalpha_from_node(material)
    if option:
        return option, "material node"
    return None, "not found"


def generate_shape(context, s, game, objs, inter, progress=None):
    """Fill each water material's global shape texture from the scene. -> (done, notes)."""
    lay = layout(game)
    notes = []
    target_mode = getattr(s, "opacity_target", "SHAPE")
    jobs = {}  # image name -> {"image", "tris": [(world[N,3,3], shape_uv[N,3,2], uv0[N,3,2])]}
    for obj in objs:
        me = obj.data
        if len(me.uv_layers) < lay["count"]:
            notes.append("%s: run Setup Water UVs first" % obj.name)
            continue
        world, loop_vert = _mesh_arrays(obj)
        me.calc_loop_triangles()
        nt = len(me.loop_triangles)
        tl = np.empty(nt * 3, dtype=np.int64)
        tp = np.empty(nt, dtype=np.int64)
        me.loop_triangles.foreach_get("loops", tl)
        me.loop_triangles.foreach_get("polygon_index", tp)
        tl = tl.reshape(-1, 3)
        pm = np.zeros(len(me.polygons), dtype=np.int64)
        me.polygons.foreach_get("material_index", pm)
        tri_mat = pm[tp]
        nl = len(loop_vert)
        shape_uv = _get_uv(me.uv_layers[lay["shape"]], nl)
        uv0 = _get_uv(me.uv_layers[0], nl)
        for mi, slot in enumerate(obj.material_slots):
            img, _note = find_global_shape(slot.material)
            wc_img = None
            if img is not None:
                wc_img, _n = find_watercolor(slot.material)
            if img is None:
                if is_water_material(slot.material):
                    notes.append("%s: no global shape texture (use Create)" % slot.material.name)
                continue
            sel = tri_mat == mi
            if not sel.any():
                continue
            loops = tl[sel]
            job = jobs.setdefault(img.name, {"image": img, "tris": [], "colors": {}, "materials": set()})
            job["tris"].append((world[loop_vert[loops]], shape_uv[loops], uv0[loops], flow_axis(s, obj)))
            job["materials"].add(slot.material.name)
            job.setdefault("material", slot.material)
            if wc_img is not None:
                job["colors"][wc_img.name] = wc_img

    done = []
    params = channel_params(s)
    chans = [c for c, k in enumerate(("gen_r", "gen_g", "gen_b", "gen_a")) if getattr(s, k, True)]
    if not chans:
        return done, notes + ["All channels are turned off"]
    for name, job in jobs.items():
        target = session.get_target(job["image"], "WATER")
        W, H = target.width, target.height
        world_tri = np.concatenate([t[0] for t in job["tris"]])
        uv_tri = np.concatenate([t[1] for t in job["tris"]])
        uv0_tri = np.concatenate([t[2] for t in job["tris"]])

        # analyse on a grid no finer than the texture, capped for speed
        aw, ah = W, H
        while aw * ah > s.analysis_budget and aw > 64 and ah > 64:
            aw //= 2
            ah //= 2
        ys, xs, ti, bary = core.raster_triangles(uv_tri * np.array([aw, ah]), aw, ah)
        if len(ys) == 0:
            notes.append("%s: water faces don't cover the 0-1 global shape UV area" % name)
            continue
        pts = np.einsum("mk,mkj->mj", bary, world_tri[ti])
        if progress:
            progress("Measuring %d points for %s" % (len(pts), name))
        depth, near, toward = inter.measure(pts, s)

        impact = np.zeros(len(pts))
        parts = [_flow_dirs(t[0], t[2], t[3]) for t in job["tris"]]
        flow = None
        if any(f is not None for f in parts):
            flow = np.concatenate([f if f is not None else np.zeros((len(t[0]), 2))
                                   for f, t in zip(parts, job["tris"])])
        if flow is not None:
            facing = np.clip((flow[ti] * toward).sum(axis=1), 0.0, 1.0)  # flowing toward the obstacle
            reach = 1.0 - core.smoothstep(0.0, max(s.foam_width * 2.0, 1e-6), near)
            impact = facing * reach
        noise = core.value_noise(pts[:, 0], pts[:, 1], s.foam_breakup_scale, seed=s.noise_seed)

        start = None
        if params["disp_start"] > 0.0 or params["chop_start"] > 0.0:
            start = downstream_distance(job["tris"], ti, bary)
        vals = core.water_channels(depth, near, impact, noise, params, downstream=start)
        grid = np.zeros((ah, aw, 4))
        mask = np.zeros((ah, aw), dtype=bool)
        grid[ys, xs] = vals
        mask[ys, xs] = True
        # bleed a few texels past the faces (filtering at the edges), then black everywhere else
        grid, used = core.dilate(grid, mask, iterations=max(4, int(8 * aw / 512)), fill=0.0, return_mask=True)
        if s.smooth_radius > 0:
            grid = core.blur_image(grid, s.smooth_radius * aw / W)
            grid[~used] = 0.0
        used_a = used
        alpha_a = grid[..., 3].copy()  # opacity at analysis size, for the water color texture
        grid = resize_bilinear(grid, W, H)
        used = resize_bilinear(used[..., None].astype(np.float64), W, H)[..., 0] > 0.5
        grid[~used] = 0.0

        # opacity goes in one texture's alpha; the other texture's alpha is filled white
        colors = list(job["colors"].values())
        if 3 not in chans:
            colors = []          # opacity not generated: leave every alpha as it is
        where = target_mode
        tag_note = ""
        if where == "TAG" and 3 in chans:
            option, source = bankalpha_option(job["material"])
            if option:
                where = BANKALPHA_TARGET.get(option, "WHITE")
                tag_note = "; bankalpha %s (from %s)" % (option, source)
            else:
                where = "SHAPE"
                notes.append("%s: couldn't read bankalpha from its shader_water tag; bank alpha went in the "
                             "global shape alpha" % job["material"].name)
        opacity_in_color = where == "COLOR" and bool(colors)
        if where == "COLOR" and not colors and 3 in chans:
            notes.append("%s: no water color texture (Create one at the top of the Water tab); bank alpha stayed "
                         "in the global shape alpha" % ", ".join(sorted(job["materials"])))
        out = np.clip(np.round(grid * 255.0), 0, 255).astype(np.uint8)
        if opacity_in_color or (where == "WHITE" and 3 in chans):
            out[..., 3] = 255
        for c in range(4):
            if c not in chans:
                out[..., c] = target.buf[..., c]      # channel turned off: untouched
        keep = getattr(s, "preserve_strokes", False)
        kept = []
        if keep and session.has_manual(target):
            session.apply_manual(target, out, chans)
            kept.append(name)
        changed = []
        target.history.begin(target.buf)
        target.buf[...] = out
        target.history.touch(np.arange(H))
        aux = None if keep else session.clear_manual(target, chans)
        if target.history.end(target.buf):
            changed.append(name)
            target.history.attach(aux)
        elif aux:   # nothing changed on screen, but the forgotten strokes still need an undo step
            target.history.undo.append((0, 0, 0, 0, target.buf[0:0, 0:0].copy(), target.buf[0:0, 0:0].copy(), aux))
            changed.append(name)
        target.unsaved = True
        target.push(force=True)

        extra = ""
        for wc in colors:
            try:
                ct = session.get_target(wc, "COLOR")
            except Exception as ex:  # noqa: BLE001
                notes.append("%s: can't load water color texture: %s" % (wc.name, ex))
                continue
            if opacity_in_color:
                a = resize_bilinear(alpha_a[..., None], ct.width, ct.height)[..., 0]
                u = resize_bilinear(used_a[..., None].astype(np.float64), ct.width, ct.height)[..., 0] > 0.5
                a = np.clip(np.round(np.where(u, a, 0.0) * 255.0), 0, 255).astype(np.uint8)
            else:
                a = 255
            new = ct.buf.copy()
            new[..., 3] = a
            caux = None
            if keep and session.has_manual(ct):
                session.apply_manual(ct, new, (3,))
                kept.append(wc.name)
            elif not keep:
                caux = session.clear_manual(ct, (3,))
            ct.history.begin(ct.buf)
            ct.buf[...] = new
            ct.history.touch(np.arange(ct.height))
            if ct.history.end(ct.buf):
                changed.append(wc.name)
                ct.unsaved = True
                ct.history.attach(caux)
            elif caux:
                ct.history.undo.append((0, 0, 0, 0, ct.buf[0:0, 0:0].copy(), ct.buf[0:0, 0:0].copy(), caux))
                changed.append(wc.name)
            ct.push(force=True)
            extra = "; opacity in %s alpha" % wc.name if opacity_in_color else "; %s alpha set to white" % wc.name
        if changed:
            session.record_stroke(changed)  # one undo step for both textures
        cover = 100.0 * len(ys) / (aw * ah)
        extra += tag_note
        if where == "WHITE":
            extra += "; alphas filled white"
        if len(chans) < 4:
            extra += "; generated %s only" % "".join("RGBA"[c] for c in chans)
        if kept:
            extra += "; kept painted strokes in %s" % ", ".join(kept)
        done.append("%s (%dx%d, analysed %dx%d, %.0f%% covered%s)" % (name, W, H, aw, ah, cover, extra))
    return done, notes


def create_shape_image(material, path, size, fill, uv_layer_name=None):
    """Write a new global shape .tif, load it and wire it into the material."""
    return _create_wired_image(material, path, size, fill, uv_layer_name, "WATER")


def create_color_image(material, path, size, fill, uv_layer_name=None):
    """Write a new water color .tif, load it and wire it into the material."""
    return _create_wired_image(material, path, size, fill, uv_layer_name, "COLOR")


def _create_wired_image(material, path, size, fill, uv_layer_name, kind):
    if kind == "COLOR":
        label, node_name = "Water Color", "HWT Water Color"
        wants = _is_watercolor_input
        y = -650.0
    else:
        label, node_name = "Global Shape", "HWT Global Shape"
        wants = is_shape_input
        y = -300.0
    w, h = (int(size), int(size)) if isinstance(size, (int, str)) else (int(size[0]), int(size[1]))
    rgba = np.empty((h, w, 4), dtype=np.uint8)
    rgba[...] = np.array(fill, dtype=np.uint8)
    tiff_io.write_tiff_rgba(path, rgba)
    img = next((i for i in bpy.data.images if session.image_abspath(i) == os.path.normpath(path)), None)
    if img is None:
        img = bpy.data.images.load(path, check_existing=False)
    session.configure_image(img, kind)
    session.targets.pop(img.name, None)
    session.release_display(img.name)

    tree = material.node_tree
    node = tree.nodes.new("ShaderNodeTexImage")
    node.image = img
    node.label = label
    node.name = node_name
    xs = [nd.location.x for nd in tree.nodes if nd is not node]
    node.location = ((min(xs) if xs else 0.0) - 350.0, y)
    if uv_layer_name:
        uvn = tree.nodes.new("ShaderNodeUVMap")
        uvn.uv_map = uv_layer_name
        uvn.location = (node.location.x - 220.0, node.location.y)
        tree.links.new(uvn.outputs["UV"], node.inputs["Vector"])
    linked = False
    group = water_group_node(material)
    if group is not None:
        for i in group.inputs:
            n = i.name.lower()
            if wants(i.name) and not i.is_linked:
                tree.links.new(node.outputs["Alpha" if n.endswith(".a") or n.endswith("alpha") else "Color"], i)
                linked = True
    session.get_target(img, kind)
    return img, linked
