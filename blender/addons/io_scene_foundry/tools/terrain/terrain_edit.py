"""Terrain Material editor (Terrain Painter sidebar).

Pick a terrain material on the active object and edit it in place: the terrain node's options
(blending / environment_map / material_0-3 / wetness), every texture (swap it for a .tif from data or a
.bitmap tag, adjust its tiling) and every parameter, including the specular set for layers that use
diffuse_plus_specular.  Everything is drawn straight from the material's Foundry terrain node, so
materials imported from tags and ones made by New Terrain Material both work, for Reach, H3 and ODST.
Halo 2 detail blend shaders are edited the same way through Foundry's H2 template node: their
bitmaps (base map, detail maps, bump, overlay) with tiling, and their colour / value parameters.
"""

import json

import os
import re

import bpy
from bpy.props import EnumProperty, StringProperty

from ..texture_paint import prefs, session
from . import terrain_mat as tm

SPECULAR = ("specular_coefficient", "specular_power", "specular_tint", "fresnel_curve_steepness",
            "area_specular_contribution", "analytical_specular_contribution",
            "environment_specular_contribution", "albedo_specular_tint_blend")
TEXTURE_BASES = ("base_map", "detail_map", "bump_map", "detail_bump", "environment_map", "blend_map",
                 "self_illum_map", "self_illum_detail_map", "dynamic_environment_map_0",
                 "dynamic_environment_map_1", "wet_flood_slope_map", "wet_noise_boundary_map")
SECTION_TITLES = {"blending": "Blending", "environment_map": "Environment Map", "wetness": "Wetness",
                  "modifiers": "Modifiers", "": "Other"}


# ----------------------------------------------------------------------------
# reading the terrain node
# ----------------------------------------------------------------------------

def terrain_materials(obj):
    out = []
    if obj is None or obj.type != "MESH":
        return out
    for m in obj.data.materials:
        if m is not None and m not in out and (session.foundry_group(m, "terrain") is not None
                                                or session.h2_blend(m) is not None):
            out.append(m)
    return out


_ITEMS = []   # Blender keeps pointers into the strings a dynamic enum returns: hold on to them


def _mat_items(self, context):
    mats = terrain_materials(self if isinstance(self, bpy.types.Object) else None)
    items = [(m.name, m.name, "Edit %s" % m.name, "MATERIAL", i) for i, m in enumerate(mats)]
    _ITEMS[:] = items or [("", "(no terrain materials)", "", "ERROR", 0)]
    return _ITEMS


def edited_material(context):
    obj = context.active_object
    mats = terrain_materials(obj)
    if not mats:
        return None
    try:
        name = obj.hbp_terrain_mat
    except (AttributeError, TypeError):
        name = ""
    hit = next((m for m in mats if m.name == name), None)
    if hit is None and obj.active_material in mats:
        hit = obj.active_material
    return hit or mats[0]


def texture_base(name):
    """'base_map_m_0.rgb' -> 'base_map_m_0' when it's a texture input, else None."""
    base = name[:-4] if name.endswith(".rgb") else (name[:-2] if name.endswith(".a") else name)
    stem = re.sub(r"_m_\d$", "", base)
    return base if stem in TEXTURE_BASES else None


def usage_for(base):
    stem = re.sub(r"_m_\d$", "", base)
    stem = re.sub(r"_\d$", "", stem) if stem.startswith("dynamic_environment_map") else stem
    if stem.startswith("dynamic_environment_map"):
        stem = "environment_map"
    return tm.USAGE_BY_INPUT.get(stem, ("default", False))


def pretty(name):
    return re.sub(r"_m_\d$", "", name).replace("_", " ")


def _section_key(panel_name):
    n = (panel_name or "").split("—")[0].split(" - ")[0].strip().lower().replace(" ", "_")
    return n


def sections(node):
    """[(key, [(socket, interface item)])] in node order; '... added tag parameters' panels are folded
    into their section (Material 0, Environment Map, Wetness)."""
    group = node.node_tree
    by_id = {s.identifier: s for s in node.inputs}
    order, out = [], {}
    for item in group.interface.items_tree:
        if getattr(item, "item_type", "") != "SOCKET" or item.in_out != "INPUT":
            continue
        sock = by_id.get(item.identifier)
        if sock is None:
            continue
        parent = getattr(item, "parent", None)
        key = _section_key(parent.name if parent is not None else "")
        if item.socket_type == "NodeSocketMenu":
            key = "categories"
        if key not in out:
            out[key] = []
            order.append(key)
        out[key].append((sock, item))
    return [(k, out[k]) for k in order]


def option_values(node):
    vals = {}
    for s in node.inputs:
        if s.type == "MENU":
            try:
                vals[s.name] = str(s.default_value)
            except Exception:  # noqa: BLE001
                vals[s.name] = ""
    return vals


def visible(sock):
    return bool(getattr(sock, "is_icon_visible", True))


def show_in_section(key, sock, opts):
    """Should this input be shown, given the node's options?"""
    name = sock.name
    if key.startswith("material_"):
        state = opts.get(key, "")
        if state.startswith("off"):
            return False
        stem = re.sub(r"_m_\d(\.(rgb|a))?$", "", name)
        if stem in SPECULAR:
            return state.startswith("diffuse_plus_specular")
        if stem.startswith("self_illum"):
            return "self_illum" in state
        if stem == "diffuse_coefficient" or texture_base(name):
            return True
        return visible(sock)
    if key == "blending":
        state = opts.get("blending", "morph")
        if name.startswith("blend_map") or name == "global_albedo_tint":
            return True
        if name.startswith(("dynamic_material", "transition_")):
            return state == "dynamic_morph"
        if name.startswith(("blend_target", "blend_max", "blend_amount", "blend_increase")):
            return state == "distance_blend_base"
        return visible(sock)
    if key == "wetness":
        return opts.get("wetness", "proof") != "proof" and visible(sock)
    if key == "environment_map":
        state = opts.get("environment_map", "none")
        if state == "none":
            return False
        if texture_base(name):
            return state == "per_pixel"
        return True
    return visible(sock)


def image_node_for(sock, depth=3):
    """The Image Texture node feeding an input (looks a few nodes upstream)."""
    if not sock.is_linked:
        return None
    node = session.linked_from(sock)
    for _ in range(depth):
        if node.type == "TEX_IMAGE":
            return node
        nxt = next((i for i in node.inputs if i.is_linked), None)
        if nxt is None:
            return None
        node = session.linked_from(nxt)
    return node if node.type == "TEX_IMAGE" else None


def tiling_node(tex):
    vec = tex.inputs.get("Vector")
    if vec is None or not vec.is_linked:
        return None
    n = session.linked_from(vec)
    if n.type == "MAPPING" or (n.type == "GROUP" and n.inputs.get("Scale X") is not None):
        return n
    return None


def _find_node(mat, name):
    return mat.node_tree.nodes.get(name) if mat and mat.node_tree else None


# ----------------------------------------------------------------------------
# operators
# ----------------------------------------------------------------------------

class _NodeTarget:
    material: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    node: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    socket: StringProperty(options={"HIDDEN", "SKIP_SAVE"})   # input identifier

    def target(self):
        mat = bpy.data.materials.get(self.material)
        node = _find_node(mat, self.node)
        sock = next((s for s in node.inputs if s.identifier == self.socket), None) if node else None
        return mat, node, sock


class HBP_OT_terrain_set_option(_NodeTarget, bpy.types.Operator):
    """Set this terrain option"""
    bl_idname = "hbp.terrain_set_option"
    bl_label = "Set Terrain Option"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}

    value: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        _mat, _node, sock = self.target()
        if sock is None:
            return {"CANCELLED"}
        try:
            sock.default_value = self.value
        except (TypeError, ValueError) as ex:
            self.report({"ERROR"}, str(ex))
            return {"CANCELLED"}
        session.redraw_views()
        return {"FINISHED"}


class HBP_MT_terrain_option(bpy.types.Menu):
    bl_label = "Terrain Option"
    bl_idname = "HBP_MT_terrain_option"

    def draw(self, context):
        sock = getattr(context, "hbp_option_socket", None)
        if sock is None:
            return
        node = sock.node
        mat = sock.id_data
        mat = next((m for m in bpy.data.materials if m.node_tree == mat), None)
        cats = {c: o for c, o, _d in tm.categories(node.node_tree)}
        current = str(sock.default_value)
        for value in cats.get(sock.name, []):
            op = self.layout.operator("hbp.terrain_set_option", text=_pretty_option(value),
                                      icon="CHECKBOX_HLT" if value == current else "CHECKBOX_DEHLT")
            op.material, op.node, op.socket, op.value = mat.name if mat else "", node.name, sock.identifier, value


def _pretty_option(v):
    return re.sub(r"_\(.*\)$", "", v).replace("_", " ")


class HBP_OT_terrain_set_texture(_NodeTarget, bpy.types.Operator):
    """Swap this texture: a .tif/.tiff from the data folder, or a .bitmap tag from the tags folder"""
    bl_idname = "hbp.terrain_set_texture"
    bl_label = "Change Texture"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}

    source: EnumProperty(items=[("DATA", "Data", ""), ("TAGS", "Tags", "")], options={"HIDDEN", "SKIP_SAVE"})
    filepath: StringProperty(subtype="FILE_PATH", options={"SKIP_SAVE"})
    filter_glob: StringProperty(default="*.tif;*.tiff;*.bitmap", options={"HIDDEN"})

    @classmethod
    def description(cls, context, props):
        return ("Swap for a .tif/.tiff from the data folder" if props.source == "DATA"
                else "Swap for a .bitmap tag from the tags folder (Foundry imports it)")

    def invoke(self, context, event):
        k = prefs.kit(context)
        root = k.data if self.source == "DATA" else k.tags
        _mat, _node, sock = self.target()
        start = root
        tex = image_node_for(sock) if sock is not None else None
        if tex is not None and tex.image is not None:
            d = os.path.dirname(session.image_abspath(tex.image) or "")
            if self.source == "DATA" and d and prefs.inside(d, k.data):
                start = d
            elif self.source == "TAGS" and d and k.data and prefs.inside(d, k.data):
                cand = os.path.join(k.tags, os.path.relpath(d, k.data))
                if os.path.isdir(cand):
                    start = cand
        self.filter_glob = "*.tif;*.tiff" if self.source == "DATA" else "*.bitmap"
        self.filepath = (start or "") + os.sep
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        mat, node, sock = self.target()
        if sock is None:
            self.report({"ERROR"}, "That terrain input is gone")
            return {"CANCELLED"}
        if session.h2_blend(mat) is not None:
            return self.execute_h2(context, mat, node, sock)
        base = texture_base(sock.name) or sock.name
        usage, colour = usage_for(base)
        try:
            img = tm.load_texture(context, self.filepath, usage, colour)
        except Exception as ex:  # noqa: BLE001
            self.report({"ERROR"}, str(ex))
            return {"CANCELLED"}
        tree = mat.node_tree
        tex = image_node_for(sock)
        if tex is None:
            tex = tree.nodes.new("ShaderNodeTexImage")
            tex.label = base
            tex.location = (node.location.x - 420.0, node.location.y)
            tree.links.new(tex.outputs["Color"], sock)
            a = node.inputs.get(base + ".a") if sock.name.endswith(".rgb") or sock.name == base else None
            if a is not None and not a.is_linked:
                tree.links.new(tex.outputs["Alpha"], a)
            if not base.startswith(("environment_map", "dynamic_environment_map", "blend_map")):
                tm.add_tiling(tree, tex, 1.0, 1.0)
        tex.image = img
        self.report({"INFO"}, "%s now uses %s" % (base, img.name))
        session.redraw_views()
        return {"FINISHED"}


    def execute_h2(self, context, mat, node, sock):
        """Halo 2: the image node of parameter `param` (Foundry names it after the parameter)."""
        param = h2_param(sock.name)
        if param == "base_map":
            usage, colour = "usage:default", True
        else:
            usage, colour = tm.H2_USAGE.get(param, tm.H2_DETAIL_USAGE)
        try:
            img = tm.load_texture(context, self.filepath, usage, colour)
        except Exception as ex:  # noqa: BLE001
            self.report({"ERROR"}, str(ex))
            return {"CANCELLED"}
        tree = mat.node_tree
        h2 = session.h2_blend(mat)
        tex = session.h2_param_image(mat, h2, param)
        if tex is None:
            tex = tree.nodes.new("ShaderNodeTexImage")
            tex.name = tex.label = param
            tex.location = (node.location.x - 700.0, node.location.y)
            if param != "base_map":
                tm.h2_tiling(tree, tex, param, 1.0, 1.0)
        # Foundry's detail mip-fade preview samples the old bitmap's own mips: plug the image straight
        # into the shader node instead (its export reads the image either way)
        for suffix, output in (("", "Color"), (".rgb", "Color"), (".a", "Alpha"), (".alpha", "Alpha")):
            target = node.inputs.get(param + suffix)
            if target is not None:
                tree.links.new(tex.outputs[output], target)
        tex.image = img
        if param == "base_map":
            session.find_blend_image(mat)       # registers the new base map for painting
        self.report({"INFO"}, "%s now uses %s" % (param, img.name))
        session.redraw_views()
        return {"FINISHED"}


def h2_param(name):
    for suffix in (".rgb", ".a", ".alpha"):
        if name.endswith(suffix):
            return name[:-len(suffix)]
    return name


class HBP_OT_terrain_add_tiling(_NodeTarget, bpy.types.Operator):
    """Add a Texture Tiling node in front of this texture"""
    bl_idname = "hbp.terrain_add_tiling"
    bl_label = "Add Tiling"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}

    def execute(self, context):
        mat, _node, sock = self.target()
        h2 = session.h2_blend(mat) if mat is not None else None
        if h2 is not None and sock is not None:
            tex = session.h2_param_image(mat, h2, h2_param(sock.name))
            if tex is None:
                return {"CANCELLED"}
            tm.h2_tiling(mat.node_tree, tex, h2_param(sock.name), 1.0, 1.0)
            return {"FINISHED"}
        tex = image_node_for(sock) if sock is not None else None
        if tex is None:
            return {"CANCELLED"}
        tm.add_tiling(mat.node_tree, tex, 1.0, 1.0)
        return {"FINISHED"}


class HBP_OT_terrain_write_tag(bpy.types.Operator):
    """Write this material's .shader_terrain tag from its nodes (new TIFFs get bitmap tags first)"""
    bl_idname = "hbp.terrain_write_tag"
    bl_label = "Write Shader Tag"
    bl_options = {"REGISTER"}

    material: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        from . import tagjobs
        if tagjobs.busy():
            cls.poll_message_set("Bitmaps are still importing for another shader")
            return False
        return True

    def execute(self, context):
        mat = bpy.data.materials.get(self.material)
        u, sb = tm.fmod("utils"), tm.fmod("tools.shader_builder")
        if mat is None or u is None or sb is None:
            self.report({"ERROR"}, "Foundry's shader writer isn't available")
            return {"CANCELLED"}
        ext = ".shader" if session.h2_blend(mat) is not None else ".shader_terrain"
        rel = (mat.nwo.shader_path or "").strip()
        if rel and not os.path.splitext(rel)[1]:
            rel += ext
        if not rel.lower().endswith(ext):
            asset = ""
            try:
                asset = u.get_asset_path() or ""
            except Exception:  # noqa: BLE001
                pass
            rel = os.path.join(asset, "shaders", re.sub(r"[^A-Za-z0-9_]+", "_", mat.name) + ext)
        images = [n.image for n in session.live_nodes(mat.node_tree) if n.type == "TEX_IMAGE" and n.image is not None]
        from . import tagjobs
        note, err = tagjobs.start(context, mat, rel, images)
        if err:
            self.report({"WARNING"}, err)
        if note:
            self.report({"INFO"}, note)
        return {"FINISHED"} if note else {"CANCELLED"}


# ----------------------------------------------------------------------------
# panel
# ----------------------------------------------------------------------------

def _texture_row(layout, mat, node, sock):
    base = texture_base(sock.name)
    tex = image_node_for(sock)
    col = layout.column(align=True)
    r = col.row(align=True)
    r.label(text=pretty(base))
    if tex is not None and tex.image is not None:
        r.label(text=tex.image.name, icon="IMAGE_DATA")
    elif sock.is_linked:
        r.label(text="(from nodes)", icon="NODE")
    else:
        r.label(text="-", icon="BLANK1")
    for source, icon in (("DATA", "FILE_IMAGE"), ("TAGS", "FILE_BLANK")):
        op = r.operator("hbp.terrain_set_texture", text="", icon=icon)
        op.material, op.node, op.socket, op.source = mat.name, node.name, sock.identifier, source
    if tex is None or base.startswith(("environment_map", "dynamic_environment_map", "blend_map")):
        return
    tile = tiling_node(tex)
    t = col.row(align=True)
    if tile is None:
        op = t.operator("hbp.terrain_add_tiling", text="Add Tiling", icon="ADD")
        op.material, op.node, op.socket = mat.name, node.name, sock.identifier
    elif tile.type == "MAPPING":
        t.prop(tile.inputs["Scale"], "default_value", index=0, text="Tiling X")
        t.prop(tile.inputs["Scale"], "default_value", index=1, text="Y")
    else:
        t.prop(tile.inputs["Scale X"], "default_value", text="Tiling X")
        t.prop(tile.inputs["Scale Y"], "default_value", text="Y")
    col.separator(factor=0.4)


def _param_row(layout, sock):
    r = layout.row(align=True)
    if sock.is_linked:
        r.label(text=pretty(sock.name))
        r.label(text="driven by nodes", icon="NODE")
    elif hasattr(sock, "default_value"):
        r.prop(sock, "default_value", text=pretty(sock.name))


def _h2_tiling(tex):
    """Where an H2 texture's tiling is set -> ((x socket, y socket) or None, animated).
    A Mapping node's Scale, or for shaders imported from tags (whose scale is stored as a constant
    function) the X / Y of the Combine XYZ feeding it, which Foundry writes back as the scale."""
    vec = tex.inputs.get("Vector")
    n = session.linked_from(vec) if vec is not None and vec.is_linked else None
    seen = 0
    while n is not None and seen < 6:
        seen += 1
        if n.type == "MAPPING":
            sc = n.inputs.get("Scale")
            if sc is None:
                return None, False
            if not sc.is_linked:
                return (sc, sc), False
            src = session.linked_from(sc)
            if src is not None and src.type == "COMBXYZ":
                x, y = src.inputs.get("X"), src.inputs.get("Y")
                if x is not None and y is not None and not x.is_linked and not y.is_linked:
                    return (x, y), False
            return None, True
        nxt = next((i for i in n.inputs if i.is_linked and i.type == "VECTOR"), None)
        n = session.linked_from(nxt) if nxt is not None else None
    return None, False


H2_SKIP = {"Active Camo amount", "Primary Color", "Secondary Color", "Tertiary Color", "Quaternary Color"}


def draw_h2_material(layout, mat, h2):
    node = session.h2_node(mat, h2)
    meta = {}
    try:
        meta = json.loads(node.node_tree.get("h2_parameter_metadata", "{}"))
    except (TypeError, ValueError, AttributeError):
        pass
    r = layout.row()
    r.scale_y = 0.7
    r.label(text="Halo 2 · %s" % h2.template, icon="NODE")

    bitmaps = [n for n, m in meta.items() if m.get("type") == "bitmap"]
    order = ["base_map"] + list(h2.details) + sorted(n for n in bitmaps if n not in h2.details and n != "base_map")
    hdr, body = layout.panel("hbp_tm_h2_textures", default_closed=False)
    hdr.label(text="Textures", icon="TEXTURE")
    if body:
        for param in order:
            sock = node.inputs.get(param + ".rgb") or node.inputs.get(param)
            if sock is None:
                continue
            label = param.replace("_", " ")
            if param in h2.details:
                label += "  (alpha %d)" % h2.levels[h2.details.index(param)]
            tex = session.h2_param_image(mat, h2, param)
            col = body.column(align=True)
            row = col.row(align=True)
            row.label(text=label)
            row.label(text=tex.image.name if tex is not None else "- (template default)",
                      icon="IMAGE_DATA" if tex is not None else "BLANK1")
            for source, icon in (("DATA", "FILE_IMAGE"), ("TAGS", "FILE_BLANK")):
                op = row.operator("hbp.terrain_set_texture", text="", icon=icon)
                op.material, op.node, op.socket, op.source = mat.name, node.name, sock.identifier, source
            if tex is not None and param != "base_map":
                tile, animated = _h2_tiling(tex)
                t = col.row(align=True)
                if animated:
                    t.label(text="Tiling is animated (edit it in the node editor)", icon="NODE")
                elif tile is None:
                    op = t.operator("hbp.terrain_add_tiling", text="Add Tiling", icon="ADD")
                    op.material, op.node, op.socket = mat.name, node.name, sock.identifier
                elif tile[0] is tile[1] or tile[0] == tile[1]:     # a Mapping node's Scale vector
                    t.prop(tile[0], "default_value", index=0, text="Tiling X")
                    t.prop(tile[0], "default_value", index=1, text="Y")
                else:
                    t.prop(tile[0], "default_value", text="Tiling X")
                    t.prop(tile[1], "default_value", text="Y")
            col.separator(factor=0.4)

    params = [s for s in node.inputs
              if s.name not in H2_SKIP and meta.get(s.name, {}).get("type") in {"value", "color"}]
    if params:
        hdr, body = layout.panel("hbp_tm_h2_params", default_closed=False)
        hdr.label(text="Parameters", icon="PROPERTIES")
        if body:
            for s in params:
                _param_row(body, s)


def draw_material(layout, context, mat):
    node = session.foundry_group(mat, "terrain")
    if node is None:
        h2 = session.h2_blend(mat)
        if h2 is not None:
            draw_h2_material(layout, mat, h2)
            return
        layout.label(text="%s has no Foundry terrain node" % mat.name, icon="ERROR")
        return
    opts = option_values(node)
    secs = sections(node)
    allowed = {c: o for c, o, _d in tm.categories(node.node_tree)}

    # options
    hdr, body = layout.panel("hbp_tm_options", default_closed=False)
    hdr.label(text="Options", icon="NODE")
    if body:
        for sock, _item in dict(secs).get("categories", []):
            r = body.row(align=True)
            r.label(text=sock.name.replace("_", " "))
            r.context_pointer_set("hbp_option_socket", sock)
            choices = allowed.get(sock.name, [])
            r.enabled = bool(choices)
            r.menu("HBP_MT_terrain_option", text=_pretty_option(opts.get(sock.name, "")))

    for key, items in secs:
        if key == "categories":
            continue
        shown = [(s, i) for s, i in items if not s.name.endswith(".a") or not texture_base(s.name)]
        shown = [(s, i) for s, i in shown if show_in_section(key, s, opts)]
        if not shown and not key.startswith(("material_", "environment_map")):
            continue  # e.g. Wetness when the shader is wetness-proof
        title = SECTION_TITLES.get(key) or key.replace("_", " ")
        if key.startswith("material_"):
            title = "%s  (%s)" % (key, _pretty_option(opts.get(key, "")))
        hdr, body = layout.panel("hbp_tm_" + (key or "other"), default_closed=key != "material_0")
        hdr.label(text=title, icon="TEXTURE" if key.startswith("material_") else "PROPERTIES")
        if not body:
            continue
        if not shown:
            body.label(text="Nothing to set with these options", icon="INFO")
            continue
        texs = [s for s, _i in shown if texture_base(s.name)]
        params = [s for s, _i in shown if not texture_base(s.name)]
        for s in texs:
            _texture_row(body, mat, node, s)
        if texs and params:
            body.separator()
        spec_started = False
        for s in params:
            if not spec_started and re.sub(r"_m_\d$", "", s.name) in SPECULAR:
                body.label(text="Specular", icon="SHADING_RENDERED")
                spec_started = True
            _param_row(body, s)


class HBP_PT_terrain_material(bpy.types.Panel):
    bl_label = "Terrain Material"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Terrain Painter"
    bl_parent_id = "HBP_PT_main"

    @classmethod
    def poll(cls, context):
        return bool(terrain_materials(context.active_object)) and not session.modal_running

    def draw(self, context):
        layout = self.layout
        obj = context.active_object
        mat = edited_material(context)
        layout.prop(obj, "hbp_terrain_mat", text="")
        if mat is None:
            return
        path = (mat.nwo.shader_path or "").strip() if hasattr(mat, "nwo") else ""
        r = layout.row()
        r.scale_y = 0.7
        r.label(text=path or "No shader tag yet", icon="FILE" if path else "INFO")
        draw_material(layout, context, mat)
        layout.separator()
        from . import tagjobs
        tagjobs.draw_status(layout)
        row = layout.row()
        row.scale_y = 1.3
        row.enabled = bool(prefs.kit(context))
        row.operator("hbp.terrain_write_tag", text="Write Shader Tag" if not path else "Update Shader Tag",
                     icon="EXPORT").material = mat.name


classes = (HBP_OT_terrain_set_option, HBP_MT_terrain_option, HBP_OT_terrain_set_texture, HBP_OT_terrain_add_tiling,
           HBP_OT_terrain_write_tag, HBP_PT_terrain_material)


def register():
    bpy.types.Object.hbp_terrain_mat = EnumProperty(name="Terrain Material", items=_mat_items,
                                                    description="Terrain material on this object to edit")


def unregister():
    del bpy.types.Object.hbp_terrain_mat
