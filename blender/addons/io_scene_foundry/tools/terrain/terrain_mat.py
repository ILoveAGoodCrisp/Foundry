"""New terrain materials for Foundry Structure / Instanced Geometry objects.

Two routes, both through Foundry's own code:
  * From an existing .shader_terrain tag: Foundry's shader importer (nwo.import_shader)
    builds the material; we put it on the object.
  * New shader: Foundry's "Add Halo Shader" code path adds the game's terrain node, we set
    its category menus, wire the chosen textures (TIFFs from data, or bitmap tags that
    Foundry's importer extracts) and a new blend map, then Foundry's shader builder writes
    the .shader_terrain tag (importing any TIFFs that don't have bitmap tags yet).
"""

import json
import os
import re
import types
from pathlib import Path

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, StringProperty

from ..texture_paint import prefs, session

ELIGIBLE_MESH_TYPES = {
    "_connected_geometry_mesh_type_structure",   # Structure
    "_connected_geometry_mesh_type_default",     # Instanced Geometry (in scenarios)
    "_connected_geometry_mesh_type_poop",        # Instanced Geometry (older files)
}
SUPPORTED_GAMES = {"halo3": "foundry_h3.", "halo3odst": "foundry_h3odst.", "reach": "foundry_reach."}
MATERIALS = 4
SLOTS = (
    # key, label, Foundry bitmap usage for new TIFFs, colour data?
    ("base_map", "Base", "Diffuse Map", True),
    ("detail_map", "Detail", "Detail Map", True),
    ("bump_map", "Bump", "Bump Map (from Height Map)", False),
    ("detail_bump", "Detail Bump", "Detail Bump Map (from Height Map - fades out)", False),
)
BLEND_USAGE = "Blend Map (linear for terrains)"
ENV_USAGE = "Cube Map (Reflection Map)"
ENV_SLOT = "tex_env"
# Foundry bitmap usage / colour data for a texture input, by its name without the _m_N / .rgb ending
USAGE_BY_INPUT = {
    "base_map": ("Diffuse Map", True), "detail_map": ("Detail Map", True),
    "bump_map": ("Bump Map (from Height Map)", False),
    "detail_bump": ("Detail Bump Map (from Height Map - fades out)", False),
    "environment_map": (ENV_USAGE, True), "blend_map": (BLEND_USAGE, False),
    "self_illum_map": ("Diffuse Map", True), "self_illum_detail_map": ("Detail Map", True),
}
MAX_CATEGORIES = 8


def fmod(name):
    return prefs._foundry_pkg_module(name)


def mesh_type(obj):
    try:
        return str(obj.nwo.mesh_type)
    except Exception:  # noqa: BLE001
        return ""


def eligible(obj):
    return obj is not None and obj.type == "MESH" and mesh_type(obj) in ELIGIBLE_MESH_TYPES


def foundry_game(context=None):
    return prefs.kit(context).foundry_game


H2_GAME = "halo2"


def check(context, new_shader=False):
    """-> '' when a terrain material can be made for the active object, else the reason.
    Halo 2 detail blend shaders can be used from their tags, not made new (new_shader)."""
    obj = context.active_object
    if obj is None or obj.type != "MESH":
        return "Select a mesh"
    if not eligible(obj):
        return "Only for Foundry Structure or Instanced Geometry meshes"
    k = prefs.kit(context)
    if not k:
        return k.error
    if k.foundry_game == H2_GAME:
        pass
    elif k.foundry_game not in SUPPORTED_GAMES:
        return "Terrain shaders are for Halo 2, Halo 3, ODST and Reach projects"
    if fmod("utils") is None:
        return "Foundry isn't installed or enabled"
    return ""


def assign_material(obj, mat):
    """Put the material on the object: on the selected faces in Edit Mode, otherwise on all faces."""
    me = obj.data
    idx = next((i for i, m in enumerate(me.materials) if m == mat), -1)
    if idx < 0:
        me.materials.append(mat)
        idx = len(me.materials) - 1
    if obj.mode == "EDIT":
        import bmesh
        bm = bmesh.from_edit_mesh(me)
        count = 0
        for f in bm.faces:
            if f.select:
                f.material_index = idx
                count += 1
        bmesh.update_edit_mesh(me)
        what = "%d selected face(s)" % count
    else:
        me.polygons.foreach_set("material_index", [idx] * len(me.polygons))
        me.update()
        what = "all faces"
    obj.active_material_index = idx
    return what


# ----------------------------------------------------------------------------
# Foundry's terrain node: which group, which categories, which texture inputs
# ----------------------------------------------------------------------------

_template = {"key": None, "group": None}
_CATS = []            # [(category, [choices])] for the current game's terrain node
_CAT_ITEMS = [[] for _ in range(MAX_CATEGORIES)]


def terrain_group_name(context):
    game = foundry_game(context)
    prefix = SUPPORTED_GAMES.get(game, "foundry_reach.")
    ne = fmod("ui.node_editor")
    if ne is not None and hasattr(ne, "shader_node_items"):
        try:
            names = [i[0] for i in ne.shader_node_items(context, refresh=True)]
            hit = next((n for n in names if n.endswith(".shader_terrain")), None)
            if hit:
                return hit
        except Exception:  # noqa: BLE001
            pass
    return prefix + "shader_terrain"


def template_group(context):
    """The game's terrain node group from Foundry's node library (linked, like Foundry does)."""
    name = terrain_group_name(context)
    game = foundry_game(context)
    key = (game, name)
    g = _template["group"]
    if _template["key"] == key and g is not None:
        try:
            g.name  # still valid
            return g
        except ReferenceError:
            pass
    ne, u = fmod("ui.node_editor"), fmod("utils")
    g = None
    if ne is not None and u is not None and hasattr(ne, "SHADER_LIBRARIES"):
        lib = Path(u.MATERIAL_RESOURCES, ne.SHADER_LIBRARIES[game][0])
        g = bpy.data.node_groups.get((name, str(lib)))
        if g is None and lib.is_file():
            with bpy.data.libraries.load(str(lib), link=True) as (data_from, data_to):
                if name in data_from.node_groups:
                    data_to.node_groups = [name]
            g = data_to.node_groups[0] if data_to.node_groups else None
    if g is None:
        g = bpy.data.node_groups.get(name)
    _template.update(key=key, group=g)
    return g


def _menu_inputs(group):
    out = []
    for item in group.interface.items_tree:
        if getattr(item, "item_type", "") == "SOCKET" and item.in_out == "INPUT" and \
                item.socket_type == "NodeSocketMenu":
            out.append(item)
    return out


def categories(group):
    """[(category, [choices], default)] in node order, from the group's stored option choices."""
    if group is None:
        return []
    raw = group.get("reach_option_choices") or group.get("h3_option_choices") or "{}"
    bad_raw = group.get("reach_unsupported_options") or group.get("h3_unsupported_options") or "{}"
    try:
        choices, bad = json.loads(raw), json.loads(bad_raw)
    except (TypeError, ValueError):
        choices, bad = {}, {}
    out = []
    for item in _menu_inputs(group):
        opts = [c for c in choices.get(item.name, []) if c not in bad.get(item.name, [])]
        if not opts:
            continue
        default = getattr(item, "default_value", "") or opts[0]
        out.append((item.name, opts, default if default in opts else opts[0]))
    return out[:MAX_CATEGORIES]


def texture_inputs(group, slot, n):
    """(colour input name, alpha input name or None) for e.g. base_map of material n."""
    names = {s.name for s in group.interface.items_tree
             if getattr(s, "item_type", "") == "SOCKET" and s.in_out == "INPUT"}
    base = "%s_m_%d" % (slot, n)
    col = base + ".rgb" if base + ".rgb" in names else (base if base in names else None)
    alpha = base + ".a" if base + ".a" in names else None
    return col, alpha


def material_category(n):
    return "material_%d" % n


# ----------------------------------------------------------------------------
# settings (scene) for the New Terrain Shader window
# ----------------------------------------------------------------------------

_NO_ITEMS = [("NONE", "-", "")]   # module-level: Blender keeps pointers into enum item strings


def _cat_items_fn(i):
    def items(self, context):
        return _CAT_ITEMS[i] or _NO_ITEMS
    return items


SIZES = (256, 512, 1024, 2048, 4096)
RESOLUTIONS = prefs.width_items(SIZES)


class HBP_NewTerrainSettings(bpy.types.PropertyGroup):
    target: StringProperty(options={"HIDDEN"})
    name: StringProperty(name="Name", description="Name of the new material and its .shader_terrain tag")
    shader_folder: StringProperty(
        name="Shader Folder", subtype="DIR_PATH",
        description="Tags folder the .shader_terrain is written to (empty: this asset's shaders folder)")
    write_tag: BoolProperty(name="Write Shader Tag", default=True,
                            description="Write the .shader_terrain tag when the material is created "
                                        "(TIFFs without bitmap tags are imported with Tool first)")
    blend_resolution: EnumProperty(name="Blend Map Width", items=RESOLUTIONS, default="1024")
    blend_resolution_y: EnumProperty(name="Blend Map Height", items=prefs.height_items(SIZES), default="SAME")
    blend_path_mode: EnumProperty(name="Blend Map Path", items=[
        ("DEFAULT", "Default Path", "Save the blend map in the export folder (the one set in the painter, else bitmaps next to the .blend)"),
        ("CUSTOM", "Custom Path", "Save the blend map where you choose"),
    ], default="DEFAULT")
    blend_custom_path: StringProperty(name="Blend Map File", subtype="FILE_PATH", default="",
                                      description="Where to save the new blend map .tif")
    blend_fill: EnumProperty(name="Blend Map Starts As", default="0", items=[
        ("0", "Material 0", "Start fully painted with material_0"),
        ("1", "Material 1", "Start fully painted with material_1"),
        ("2", "Material 2", "Start fully painted with material_2"),
        ("3", "Material 3", "Start fully painted with material_3"),
    ])


# ---- Halo 2: detail blend shaders (one template group from Foundry's h2_nodes library) ----
H2_TEMPLATES = [
    ("tex_bump_three_detail_blend", "Three Detail Blend",
     "Three detail maps, shown where the base map's alpha is 0, 128 and 255, plus a bump map "
     "(05a_deltaapproach's ground)"),
    ("tex_bump_detail_blend", "Two Detail Blend",
     "Two detail maps, shown where the base map's alpha is 0 and 255, plus a bump map"),
    ("tex_bump_detail_blend_detail", "Two Detail Blend + Overlay",
     "Two detail maps blended by the base map's alpha, an overlay detail over both, and a bump map "
     "(coagulation's ground)"),
    ("tex_detail_blend", "Two Detail Blend (No Bump)",
     "Two detail maps blended by the base map's alpha, without a bump map"),
]
# every bitmap parameter those templates have besides base_map (the form keeps one slot each)
H2_PARAMS = ("detail_map_a", "detail_map_b", "detail_map_c", "detail_map", "secondary_detail_map",
             "blend_detail_map_1", "blend_detail_map_2", "overlay_detail_map", "bump_map")
H2_PARAM_LABELS = {"bump_map": "Bump", "overlay_detail_map": "Overlay Detail"}
# Foundry usage for a new TIFF (it maps them to Halo 2's classic usages), colour data?
H2_USAGE = {"bump_map": ("Bump Map (from Height Map)", False)}
H2_DETAIL_USAGE = ("Detail Map", True)

HBP_NewTerrainSettings.__annotations__["h2_template"] = EnumProperty(
    name="Template", items=H2_TEMPLATES, default="tex_bump_three_detail_blend",
    description="Halo 2 shader template: how many detail maps the base map's alpha blends")
HBP_NewTerrainSettings.__annotations__["h2_base_color"] = bpy.props.FloatVectorProperty(
    name="Base Colour", subtype="COLOR_GAMMA", size=3, min=0.0, max=1.0, default=(0.5, 0.5, 0.5),
    description="Starting colour of the new base map. The shader shows 2 x base colour x detail, so 50% "
                "grey leaves the detail maps as they are")
HBP_NewTerrainSettings.__annotations__["h2_base_fill"] = EnumProperty(
    name="Base Map Starts As", default="0", items=[
        ("0", "Detail 1", "Start with alpha 0 everywhere: the first detail map"),
        ("1", "Detail 2", "Start with the second detail map (alpha 128 for three details, 255 for two)"),
        ("2", "Detail 3", "Start with alpha 255: the third detail map (three-detail templates)"),
    ])
for _param in H2_PARAMS:
    HBP_NewTerrainSettings.__annotations__["h2tex_" + _param] = StringProperty(
        name=_param, subtype="FILE_PATH",
        description="A .tif/.tiff in the data folder, or a .bitmap tag in the tags folder")
    for _axis in ("x", "y"):
        HBP_NewTerrainSettings.__annotations__["h2t%s_%s" % (_axis, _param)] = FloatProperty(
            name="Tiling " + _axis.upper(), default=8.0 if _param != "bump_map" else 1.0, min=0.0,
            soft_max=200.0, step=10, precision=2,
            description="How many times the texture repeats across the UV space along %s "
                        "(written as the bitmap's scale %s)" % (_axis.upper(), _axis))

HBP_NewTerrainSettings.__annotations__[ENV_SLOT] = StringProperty(
    name="Environment Map", subtype="FILE_PATH",
    description="Cube map for the per_pixel environment map: a .bitmap tag, or a .tif cross in the data folder")
for _i in range(MAX_CATEGORIES):
    HBP_NewTerrainSettings.__annotations__["cat_%d" % _i] = EnumProperty(name="Option", items=_cat_items_fn(_i))
for _n in range(MATERIALS):
    for _key, _label, _u, _c in SLOTS:
        HBP_NewTerrainSettings.__annotations__["tex_%s_%d" % (_key, _n)] = StringProperty(
            name="%s %d" % (_label, _n), subtype="FILE_PATH",
            description="A .tif/.tiff in the data folder, or a .bitmap tag in the tags folder")
        for _axis in ("x", "y"):
            HBP_NewTerrainSettings.__annotations__["t%s_%s_%d" % (_axis, _key, _n)] = FloatProperty(
                name="Tiling " + _axis.upper(), default=1.0, min=0.0, soft_max=200.0, step=10, precision=2,
                description="How many times the texture repeats across the UV space along %s "
                            "(Foundry writes it as the bitmap's scale %s)" % (_axis.upper(), _axis))


def _prepare(context, obj):
    """Load the template node and fill the category choices; reset the form for a new object."""
    group = template_group(context)
    cats = categories(group)
    _CATS[:] = cats
    for i in range(MAX_CATEGORIES):
        _CAT_ITEMS[i] = [(c, c.replace("_", " "), "") for c in cats[i][1]] if i < len(cats) else []
    s = context.scene.hbp_newmat
    if s.target != obj.name:
        s.target = obj.name
        setattr(s, ENV_SLOT, "")
        s.name = re.sub(r"[^a-z0-9_]+", "_", (obj.name + "_terrain").lower()).strip("_")
        for n in range(MATERIALS):
            for key, _l, _u, _c in SLOTS:
                setattr(s, "tex_%s_%d" % (key, n), "")
                setattr(s, "tx_%s_%d" % (key, n), 1.0)
                setattr(s, "ty_%s_%d" % (key, n), 1.0)
        for i, (_cat, _opts, default) in enumerate(cats):
            try:
                setattr(s, "cat_%d" % i, default)
            except TypeError:
                pass
    return group


def _prepare_h2(context, obj):
    h2_load_templates()
    s = context.scene.hbp_newmat
    if s.target != obj.name:
        s.target = obj.name
        s.name = re.sub(r"[^a-z0-9_]+", "_", (obj.name + "_terrain").lower()).strip("_")
        for param in H2_PARAMS:
            setattr(s, "h2tex_" + param, "")


def chosen_categories(s):
    out = {}
    for i, (cat, opts, default) in enumerate(_CATS):
        v = getattr(s, "cat_%d" % i, "")
        out[cat] = v if v in opts else default
    return out


def shader_tag_relpath(context, s):
    """Tags-relative path of the .shader_terrain to write."""
    u = fmod("utils")
    k = prefs.kit(context)
    name = re.sub(r"[^A-Za-z0-9_]+", "_", s.name.strip()) or "terrain"
    folder = s.shader_folder.strip()
    if folder:
        full = os.path.normpath(bpy.path.abspath(folder))
        if k.tags and prefs.inside(full, k.tags):
            folder = os.path.relpath(full, k.tags)
    else:
        asset = ""
        try:
            asset = u.get_asset_path() if u is not None else ""
        except Exception:  # noqa: BLE001
            asset = ""
        folder = os.path.join(asset or "", "shaders")
    return os.path.join(folder, name + (".shader" if is_h2(context) else ".shader_terrain"))


# ----------------------------------------------------------------------------
# building the material
# ----------------------------------------------------------------------------

def import_bitmap_tag(context, path):
    """A .bitmap tag -> Blender image, through Foundry's importer (extracts a TIFF)."""
    imp, u = fmod("tools.importer"), fmod("utils")
    if imp is None or u is None:
        raise RuntimeError("Foundry's importer isn't available")
    u.set_import_context_from_filepath(Path(path))
    try:
        if hasattr(imp, "clear_path_cache"):
            imp.clear_path_cache()
        importer = imp.NWOImporter(context, [path], ["bitmap"])
        extracted = importer.extract_bitmaps([path], "tiff")
        images = importer.load_bitmaps(extracted, False)
    finally:
        u.clear_external_project()
    if not images:
        raise RuntimeError("Foundry couldn't import %s" % os.path.basename(path))
    return images[0]


def load_texture(context, path, usage, colour):
    path = os.path.normpath(bpy.path.abspath(path))
    if not os.path.isfile(path):
        raise RuntimeError("file not found: %s" % path)
    ext = os.path.splitext(path)[1].lower()
    if ext == ".bitmap":
        return import_bitmap_tag(context, path)
    if ext not in (".tif", ".tiff"):
        raise RuntimeError("%s isn't a .tif/.tiff or .bitmap" % os.path.basename(path))
    img = bpy.data.images.load(path, check_existing=True)
    if not colour:
        try:
            img.colorspace_settings.name = "Non-Color"
        except TypeError:
            pass
    set_usage(img, usage)
    return img


def set_usage(img, usage):
    """Tell Foundry which bitmap usage to import a new TIFF with (it keeps existing tags as they are)."""
    bu = fmod("bitmap_usage")
    try:
        if bu is not None and hasattr(bu, "set_image_bitmap_type"):
            bu.set_image_bitmap_type(img, usage)
    except Exception:  # noqa: BLE001
        pass


def add_terrain_node(context, mat, notes):
    """Foundry's 'Add Halo Shader' (nwo.halo_material_nodes) code path, run for our material."""
    ne = fmod("ui.node_editor")
    name = terrain_group_name(context)
    if bpy.app.version < (5, 0, 0):   # always on (and deprecated) from Blender 5.0
        mat.use_nodes = True
    if ne is None or not hasattr(ne, "NWO_OT_HaloMaterialNodes"):
        raise RuntimeError("Foundry's shader node library isn't available")
    proxy = types.SimpleNamespace(node=name, report=lambda t, m: notes.append(m))
    ctx = types.SimpleNamespace(scene=context.scene, material=mat)
    result = ne.NWO_OT_HaloMaterialNodes.execute(proxy, ctx)
    group = session.foundry_group(mat, "terrain")
    if "FINISHED" not in result or group is None:
        raise RuntimeError("Foundry couldn't add the %s node" % name)
    return group


def add_tiling(tree, tex, sx, sy):
    """Foundry's 'Texture Tiling' node (UV Map -> tiling -> image), which its shader writer reads as the
    bitmap's scale x / y.  Falls back to a Mapping node, which Foundry also reads."""
    u = fmod("utils")
    tile = None
    try:
        grp = u.add_node_from_resources("shared_nodes", "Texture Tiling") if u is not None else None
    except Exception:  # noqa: BLE001
        grp = None
    if grp is not None:
        tile = tree.nodes.new("ShaderNodeGroup")
        tile.node_tree = grp
        for name, v in (("Scale Multiplier", 1.0), ("Scale X", sx), ("Scale Y", sy)):
            sock = tile.inputs.get(name)
            if sock is not None:
                sock.default_value = v
        vec_in = tile.inputs.get("Vector") or tile.inputs[-1]
    else:
        tile = tree.nodes.new("ShaderNodeMapping")
        tile.inputs["Scale"].default_value = (sx, sy, 1.0)
        vec_in = tile.inputs["Vector"]
    tile.label = "Tiling"
    x, y = tex.location.x, tex.location.y
    tile.location = (x - 220.0, y)
    old = tex.inputs["Vector"].links[0].from_socket if getattr(tex.inputs["Vector"], "links", None) else None
    if old is None:
        uv = tree.nodes.new("ShaderNodeUVMap")
        uv.location = (x - 420.0, y)
        old = uv.outputs[0]
    tree.links.new(old, vec_in)
    tree.links.new(tile.outputs[0], tex.inputs["Vector"])
    return tile


def unique_path(path):
    stem, ext = os.path.splitext(path)
    i = 1
    while os.path.exists(path):
        path = "%s_%d%s" % (stem, i, ext)
        i += 1
    return path


def build(context, s, obj):
    """Create the material from the form. -> (material, notes, errors)."""
    if is_h2(context):
        return build_h2(context, s, obj)
    notes, errors = [], []
    group_tpl = template_group(context)
    mat = bpy.data.materials.new(s.name.strip() or obj.name + "_terrain")
    node = add_terrain_node(context, mat, notes)
    tree = mat.node_tree

    for cat, value in chosen_categories(s).items():
        sock = node.inputs.get(cat)
        if sock is not None and sock.type == "MENU":
            try:
                sock.default_value = value
            except (TypeError, ValueError) as ex:
                errors.append("%s = %s: %s" % (cat, value, ex))

    x0 = node.location.x - 420.0
    y = node.location.y + 200.0
    wired = 0
    images = []
    for n in range(MATERIALS):
        for key, label, usage, colour in SLOTS:
            path = getattr(s, "tex_%s_%d" % (key, n), "").strip()
            if not path:
                continue
            col_in, alpha_in = texture_inputs(group_tpl or node.node_tree, key, n)
            if col_in is None:
                errors.append("%s %d: this terrain node has no %s input" % (label, n, key))
                continue
            try:
                img = load_texture(context, path, usage, colour)
            except Exception as ex:  # noqa: BLE001
                errors.append("%s %d: %s" % (label, n, ex))
                continue
            tex = tree.nodes.new("ShaderNodeTexImage")
            tex.image = img
            tex.label = "%s m_%d" % (key, n)
            tex.location = (x0, y)
            y -= 280.0
            add_tiling(tree, tex, getattr(s, "tx_%s_%d" % (key, n), 1.0), getattr(s, "ty_%s_%d" % (key, n), 1.0))
            tree.links.new(tex.outputs["Color"], node.inputs[col_in])
            if alpha_in and node.inputs.get(alpha_in) is not None:
                tree.links.new(tex.outputs["Alpha"], node.inputs[alpha_in])
            images.append(img)
            wired += 1
    env_path = getattr(s, ENV_SLOT, "").strip()
    if env_path and chosen_categories(s).get("environment_map") == "per_pixel":
        col_in = node.inputs.get("environment_map.rgb")
        if col_in is None:
            errors.append("this terrain node has no environment_map texture input")
        else:
            try:
                img = load_texture(context, env_path, ENV_USAGE, True)
                tex = tree.nodes.new("ShaderNodeTexImage")
                tex.image = img
                tex.label = "environment_map"
                tex.location = (x0, y)
                tree.links.new(tex.outputs["Color"], col_in)
                a_in = node.inputs.get("environment_map.a")
                if a_in is not None:
                    tree.links.new(tex.outputs["Alpha"], a_in)
                images.append(img)
                wired += 1
            except Exception as ex:  # noqa: BLE001
                errors.append("environment map: %s" % ex)
    notes.append("wired %d texture(s)" % wired)

    # blend map: new .tif in the export folder, plugged into blend_map.rgb / .a
    from ..texture_paint.operators import default_texture_folder, make_blend_map, _safe_name
    custom = bpy.path.abspath(s.blend_custom_path) if s.blend_path_mode == "CUSTOM" else ""
    if custom:
        if custom.endswith(("/", "\\")) or os.path.isdir(custom):   # a folder: default file name in it
            custom = os.path.join(custom, _safe_name(mat.name) + "_blend.tif")
        path = os.path.normpath(custom)
        if os.path.splitext(path)[1].lower() not in session.TIFF_EXTS:
            path += ".tif"
        path = unique_path(path)          # never overwrite an existing texture
    else:
        folder = default_texture_folder(context, "BLEND")
        path = unique_path(os.path.join(folder, _safe_name(mat.name) + "_blend.tif"))
    img, _lvl, msg = make_blend_map(context, mat, path, prefs.texture_size(s.blend_resolution, s.blend_resolution_y),
                                    int(s.blend_fill))
    set_usage(img, BLEND_USAGE)
    images.append(img)
    notes.append(msg)

    u = fmod("utils")
    try:
        if u is not None and hasattr(u, "arrange"):
            u.arrange(tree)
    except Exception:  # noqa: BLE001
        pass

    notes.append("assigned to %s of %s" % (assign_material(obj, mat), obj.name))

    if s.write_tag:
        from . import tagjobs
        note, err = tagjobs.start(context, mat, shader_tag_relpath(context, s), images)
        if note:
            notes.append(note)
        if err:
            errors.append(err)
    return mat, notes, errors


# ----------------------------------------------------------------------------
# Halo 2 detail blend shaders
# ----------------------------------------------------------------------------

def is_h2(context=None):
    return foundry_game(context) == H2_GAME


_h2_groups = {}


def h2_template_group(name):
    """Foundry's node group for an H2 shader template (as its shader importer loads it), or None."""
    g = _h2_groups.get(name)
    if g is not None:
        try:
            g.name
            return g
        except ReferenceError:
            pass
    hp = fmod("rendering.halo2_preview")
    if hp is None:     # Foundry imports it on its first H2 shader import
        name_pkg = prefs._foundry_pkg_name()
        try:
            import importlib
            hp = importlib.import_module(name_pkg + ".rendering.halo2_preview") if name_pkg else None
        except Exception:  # noqa: BLE001
            hp = None
    g = None
    if hp is not None and hasattr(hp, "import_resource"):
        try:
            g = hp.import_resource("h2_nodes", name)
        except Exception:  # noqa: BLE001
            g = None
    if g is not None:
        _h2_groups[name] = g
    return g


def h2_metadata(group):
    try:
        return json.loads(group.get("h2_parameter_metadata", "{}")) if group is not None else {}
    except (TypeError, ValueError):
        return {}


_h2_form_cache = {}     # template -> (slots, levels): the form's panel only reads these


def h2_load_templates():
    """Load Foundry's groups for the form's templates and remember their slots.  Loading a library
    isn't allowed while a panel draws, so operators call this (opening the form, creating)."""
    for name, _label, _desc in H2_TEMPLATES:
        if name not in _h2_form_cache and h2_template_group(name) is not None:
            _h2_form_cache[name] = (h2_slots(name), h2_levels_for(name))


def h2_form_info(template):
    """(slots, levels) for the form's panel, or None until h2_load_templates() has run."""
    return _h2_form_cache.get(template)


def h2_slots(template, group=None):
    """The template's bitmap parameters the form offers (not base_map, which is made new), details
    first in base-map-alpha order.  -> [(parameter, label)]"""
    meta = h2_metadata(group if group is not None else h2_template_group(template))
    bitmaps = [n for n, m in meta.items() if m.get("type") == "bitmap" and n in H2_PARAMS]
    details = session.h2_details(template, set(meta) | {"base_map"}) or ()
    out = []
    for i, n in enumerate(details):
        if n in bitmaps:
            out.append((n, "Detail %d" % (i + 1)))
    for n in bitmaps:
        if n not in details:
            out.append((n, H2_PARAM_LABELS.get(n, n.replace("_", " ").title())))
    return out


def h2_levels_for(template, group=None):
    meta = h2_metadata(group if group is not None else h2_template_group(template))
    details = session.h2_details(template, set(meta) | {"base_map"}) or ()
    return session.H2_LEVELS.get(len(details), (0, 255))


def make_h2_base_map(context, s, mat, path, size, level):
    """New base map .tif: the chosen colour in RGB and the starting detail's alpha level.  -> image"""
    import numpy as np
    from ..texture_paint import tiff_io
    w, h = (int(size), int(size)) if isinstance(size, (int, str)) else (int(size[0]), int(size[1]))
    rgba = np.empty((h, w, 4), dtype=np.uint8)
    rgba[..., :3] = [int(round(c * 255)) for c in s.h2_base_color]
    rgba[..., 3] = int(level)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tiff_io.write_tiff_rgba(path, rgba)
    img = bpy.data.images.load(path, check_existing=False)
    try:
        img.colorspace_settings.name = "sRGB"
        img.alpha_mode = "CHANNEL_PACKED"
    except TypeError:
        pass
    set_usage(img, "usage:default")     # Halo 2's plain colour usage (DXT5 keeps the alpha)
    return img


def h2_tiling(tree, tex, param, sx, sy):
    """A Mapping node that Foundry's H2 shader writer reads as the parameter's bitmap scale."""
    m = tree.nodes.new("ShaderNodeMapping")
    m.inputs["Scale"].default_value = (sx, sy, 1.0)
    m.label = "Tiling"
    m["h2_static_transform"] = json.dumps({"parameter": param})
    uv = tree.nodes.new("ShaderNodeUVMap")
    x, y = tex.location.x, tex.location.y
    m.location = (x - 220.0, y)
    uv.location = (x - 420.0, y)
    tree.links.new(uv.outputs[0], m.inputs["Vector"])
    tree.links.new(m.outputs[0], tex.inputs["Vector"])
    return m


def build_h2(context, s, obj):
    """Create a Halo 2 detail blend material from the form. -> (material, notes, errors)."""
    notes, errors = [], []
    template = s.h2_template
    group_tree = h2_template_group(template)
    if group_tree is None:
        raise RuntimeError("Foundry's node group for %s wasn't found" % template)
    mat = bpy.data.materials.new(s.name.strip() or obj.name + "_terrain")
    if bpy.app.version < (5, 0, 0):
        mat.use_nodes = True
    tree = mat.node_tree
    for n in list(tree.nodes):
        tree.nodes.remove(n)
    out = tree.nodes.new("ShaderNodeOutputMaterial")
    out.location = (400.0, 0.0)
    node = tree.nodes.new("ShaderNodeGroup")
    node.node_tree = group_tree
    node.location = (0.0, 0.0)
    shader_out = node.outputs.get("Shader") or node.outputs[0]
    tree.links.new(shader_out, out.inputs["Surface"])
    if node.inputs.get("Active Camo amount") is not None:
        node.inputs["Active Camo amount"].default_value = 0.0

    def plug(tex, param):
        for suffix, output in (("", "Color"), (".rgb", "Color"), (".a", "Alpha"), (".alpha", "Alpha")):
            sock = node.inputs.get(param + suffix)
            if sock is not None:
                tree.links.new(tex.outputs[output], sock)

    images = []
    x0, y = -700.0, 300.0
    wired = 0
    for param, label in h2_slots(template):
        path = getattr(s, "h2tex_" + param, "").strip()
        if not path:
            continue            # the template's default bitmap is used
        usage, colour = H2_USAGE.get(param, H2_DETAIL_USAGE)
        try:
            img = load_texture(context, path, usage, colour)
        except Exception as ex:  # noqa: BLE001
            errors.append("%s: %s" % (label, ex))
            continue
        tex = tree.nodes.new("ShaderNodeTexImage")
        tex.image = img
        tex.name = tex.label = param          # Foundry names H2 image nodes by parameter
        tex.location = (x0, y)
        y -= 300.0
        h2_tiling(tree, tex, param, getattr(s, "h2tx_" + param, 1.0), getattr(s, "h2ty_" + param, 1.0))
        plug(tex, param)
        images.append(img)
        wired += 1
    notes.append("wired %d texture(s)" % wired)

    # base map: new .tif (colour + starting detail level in alpha)
    from ..texture_paint.operators import default_texture_folder, _safe_name
    levels = h2_levels_for(template)
    level = levels[min(int(s.h2_base_fill), len(levels) - 1)]
    custom = bpy.path.abspath(s.blend_custom_path) if s.blend_path_mode == "CUSTOM" else ""
    if custom:
        if custom.endswith(("/", "\\")) or os.path.isdir(custom):
            custom = os.path.join(custom, _safe_name(mat.name) + "_base.tif")
        path = os.path.normpath(custom)
        if os.path.splitext(path)[1].lower() not in session.TIFF_EXTS:
            path += ".tif"
        path = unique_path(path)
    else:
        path = unique_path(os.path.join(default_texture_folder(context, "BLEND"), _safe_name(mat.name) + "_base.tif"))
    try:
        base = make_h2_base_map(context, s, mat, path, prefs.texture_size(s.blend_resolution, s.blend_resolution_y),
                                level)
    except Exception as ex:  # noqa: BLE001
        raise RuntimeError("couldn't write the base map: %s" % ex)
    tex = tree.nodes.new("ShaderNodeTexImage")
    tex.image = base
    tex.name = tex.label = "base_map"
    tex.location = (x0, 600.0)
    plug(tex, "base_map")
    session.h2_levels[base.name] = levels
    images.append(base)
    notes.append("created %s" % os.path.basename(path))
    k = prefs.kit(context)
    if k.data and not prefs.inside(path, k.data):
        errors.append("%s is outside the %s data folder, so Tool can't import it" % (os.path.basename(path), k.game))

    notes.append("assigned to %s of %s" % (assign_material(obj, mat), obj.name))
    if s.write_tag:
        from . import tagjobs
        note, err = tagjobs.start(context, mat, shader_tag_relpath(context, s), images)
        if note:
            notes.append(note)
        if err:
            errors.append(err)
    return mat, notes, errors


def bitmap_tag_for(context, img):
    """Tags path of the .bitmap a data-folder TIFF imports to ('' if the TIFF isn't in data)."""
    k = prefs.kit(context)
    path = session.image_abspath(img)
    if not path or not k.data or not prefs.inside(path, k.data):
        return ""
    return os.path.join(k.tags, os.path.relpath(os.path.splitext(path)[0], k.data) + ".bitmap")


def _copy_nwo(a, b):
    """Copy Foundry's per-image settings (bitmap usage etc.) from image a to image b."""
    na, nb = getattr(a, "nwo", None), getattr(b, "nwo", None)
    if na is None or nb is None:
        return
    for p in na.bl_rna.properties:
        if p.identifier == "rna_type" or p.is_readonly or p.type in {"POINTER", "COLLECTION"}:
            continue
        try:
            setattr(nb, p.identifier, getattr(na, p.identifier))
        except Exception:  # noqa: BLE001
            pass


# ----------------------------------------------------------------------------
# operators
# ----------------------------------------------------------------------------

class HBP_OT_terrain_from_tag(bpy.types.Operator):
    """Import a terrain shader tag (.shader_terrain, or a Halo 2 detail blend .shader) as a material and put it on the active object"""
    bl_idname = "hbp.terrain_from_tag"
    bl_label = "Use Shader Terrain Tag"
    bl_options = {"REGISTER", "UNDO"}

    filepath: StringProperty(subtype="FILE_PATH", options={"SKIP_SAVE"})
    # Blender copies each glob pattern into a 16-byte buffer, so "*.shader_terrain" (16 chars) gets cut
    # to "*.shader_terrai" and matches nothing.  "*.shader_terr*" fits and only matches terrain shaders.
    filter_glob: StringProperty(default="*.shader_terr*", options={"HIDDEN"})

    @classmethod
    def poll(cls, context):
        reason = check(context)
        if reason:
            cls.poll_message_set(reason)
        return not reason

    def invoke(self, context, event):
        k = prefs.kit(context)
        start = k.tags
        u = fmod("utils")
        try:
            asset = u.get_asset_path() if u is not None else ""
            if asset and os.path.isdir(os.path.join(k.tags, asset, "shaders")):
                start = os.path.join(k.tags, asset, "shaders")
        except Exception:  # noqa: BLE001
            pass
        self.filepath = start + os.sep
        if k.foundry_game == H2_GAME:
            self.filter_glob = "*.shader"
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        obj = context.active_object
        path = os.path.normpath(bpy.path.abspath(self.filepath))
        k = prefs.kit(context)
        ext = ".shader" if k.foundry_game == H2_GAME else ".shader_terrain"
        if os.path.splitext(path)[1].lower() != ext or not os.path.isfile(path):
            self.report({"ERROR"}, "Pick a %s tag" % ext)
            return {"CANCELLED"}
        if k.tags and not prefs.inside(path, k.tags):
            self.report({"ERROR"}, "That tag isn't in %s's tags folder" % k.project)
            return {"CANCELLED"}
        before = set(bpy.data.materials)
        try:
            result = bpy.ops.nwo.import_shader("EXEC_DEFAULT", filepath=path, use_mips=True,
                                               build_materials_for_project=True)
        except (RuntimeError, AttributeError) as ex:
            self.report({"ERROR"}, "Foundry's shader importer failed: %s" % ex)
            return {"CANCELLED"}
        new = [m for m in bpy.data.materials if m not in before]
        if "FINISHED" not in result or not new:
            self.report({"ERROR"}, "Foundry didn't import %s" % os.path.basename(path))
            return {"CANCELLED"}
        mat = new[-1]
        where = assign_material(obj, mat)
        if k.foundry_game == H2_GAME:
            h2 = session.h2_blend(mat)
            extra = (" (a %d-detail blend)" % len(h2.details) if h2 is not None else
                     " (but it isn't a detail blend shader, so there's nothing to paint)")
        else:
            has_blend = session.find_blend_image(mat)[0] is not None
            extra = "" if has_blend else " (it has no blend map yet: Create one in Terrain Painter)"
        self.report({"INFO"}, "Imported %s and assigned it to %s of %s%s" % (mat.name, where, obj.name, extra))
        session.redraw_views()
        return {"FINISHED"}


class HBP_OT_terrain_new_shader(bpy.types.Operator):
    """Open the form for a new terrain material and .shader_terrain tag: textures, terrain options and a blend map"""
    bl_idname = "hbp.terrain_new_shader"
    bl_label = "New Terrain Shader"

    @classmethod
    def poll(cls, context):
        reason = check(context, new_shader=True)
        if reason:
            cls.poll_message_set(reason)
        return not reason

    def invoke(self, context, event):
        return self.execute(context)

    def execute(self, context):
        if is_h2(context):
            _prepare_h2(context, context.active_object)
            space = context.space_data
            if space is not None and space.type == "VIEW_3D":
                space.show_region_ui = True
            session.redraw_views()
            return {"FINISHED"}
        group = _prepare(context, context.active_object)
        if group is None:
            context.scene.hbp_newmat.target = ""
            self.report({"ERROR"}, "Couldn't load Foundry's terrain shader node for %s" % foundry_game(context))
            return {"CANCELLED"}
        space = context.space_data
        if space is not None and space.type == "VIEW_3D":
            space.show_region_ui = True
        session.redraw_views()
        return {"FINISHED"}


def pending(context):
    """The object a New Terrain Shader form is open for, or None."""
    s = getattr(context.scene, "hbp_newmat", None)
    return bpy.data.objects.get(s.target) if s is not None and s.target else None


class HBP_OT_terrain_cancel(bpy.types.Operator):
    """Close the New Terrain Shader form without making anything"""
    bl_idname = "hbp.terrain_cancel"
    bl_label = "Cancel"
    bl_options = {"INTERNAL"}

    def execute(self, context):
        context.scene.hbp_newmat.target = ""
        session.redraw_views()
        return {"FINISHED"}


class HBP_OT_terrain_pick_texture(bpy.types.Operator):
    """Choose a texture: a .tif/.tiff from the data folder, or a .bitmap tag from the tags folder"""
    bl_idname = "hbp.terrain_pick_texture"
    bl_label = "Choose Texture"
    bl_options = {"INTERNAL"}

    slot: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    source: EnumProperty(items=[("DATA", "Data", ""), ("TAGS", "Tags", "")], options={"HIDDEN", "SKIP_SAVE"})
    filepath: StringProperty(subtype="FILE_PATH", options={"SKIP_SAVE"})
    filter_glob: StringProperty(default="*.tif;*.tiff;*.bitmap", options={"HIDDEN"})

    @classmethod
    def description(cls, context, props):
        return ("Choose a .tif/.tiff from the data folder" if props.source == "DATA"
                else "Choose a .bitmap tag from the tags folder (Foundry imports it)")

    def invoke(self, context, event):
        k = prefs.kit(context)
        current = getattr(context.scene.hbp_newmat, self.slot, "")
        start = os.path.dirname(bpy.path.abspath(current)) if current else ""
        root = k.data if self.source == "DATA" else k.tags
        if not start or not prefs.inside(start, root):
            start = root
        self.filter_glob = "*.tif;*.tiff" if self.source == "DATA" else "*.bitmap"
        self.filepath = (start or "") + os.sep
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        path = os.path.normpath(bpy.path.abspath(self.filepath))
        if os.path.splitext(path)[1].lower() not in (".tif", ".tiff", ".bitmap"):
            self.report({"ERROR"}, "Pick a .tif/.tiff or .bitmap")
        else:
            k = prefs.kit(context)
            root = k.tags if path.lower().endswith(".bitmap") else k.data
            if root and not prefs.inside(path, root):
                self.report({"WARNING"}, "%s isn't inside %s" % (os.path.basename(path), root))
            setattr(context.scene.hbp_newmat, self.slot, path)
        session.redraw_views()
        return {"FINISHED"}


class HBP_OT_terrain_clear_texture(bpy.types.Operator):
    """Remove this texture from the form"""
    bl_idname = "hbp.terrain_clear_texture"
    bl_label = "Clear"
    bl_options = {"INTERNAL"}

    slot: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        setattr(context.scene.hbp_newmat, self.slot, "")
        return {"FINISHED"}


class HBP_OT_terrain_create(bpy.types.Operator):
    """Create the terrain material and its blend map, and write its .shader_terrain tag if Write Shader Tag is on"""
    bl_idname = "hbp.terrain_create"
    bl_label = "Create Terrain Material"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        obj = pending(context)
        if obj is None or not eligible(obj):
            cls.poll_message_set("The object this form was opened for is gone or no longer Structure/Instanced Geometry")
            return False
        if not context.scene.hbp_newmat.name.strip():
            cls.poll_message_set("Give the shader a name")
            return False
        from . import tagjobs
        if tagjobs.busy() and context.scene.hbp_newmat.write_tag:
            cls.poll_message_set("Bitmaps for the last shader are still importing")
            return False
        return bool(prefs.kit(context)) and fmod("utils") is not None

    def execute(self, context):
        s = context.scene.hbp_newmat
        obj = bpy.data.objects.get(s.target) or context.active_object
        if not eligible(obj):
            self.report({"ERROR"}, "%s isn't a Structure or Instanced Geometry mesh" % getattr(obj, "name", "?"))
            return {"CANCELLED"}
        try:
            mat, notes, errors = build(context, s, obj)
        except Exception as ex:  # noqa: BLE001
            self.report({"ERROR"}, "Couldn't create the terrain material: %s" % ex)
            return {"CANCELLED"}
        for e in errors:
            self.report({"WARNING"}, e)
        self.report({"INFO"}, "Created %s: %s" % (mat.name, "; ".join(notes)))
        s.target = ""  # next time starts fresh
        session.redraw_views()
        return {"FINISHED"}


# ----------------------------------------------------------------------------
# UI
# ----------------------------------------------------------------------------

class HBP_MT_new_terrain(bpy.types.Menu):
    bl_label = "New Terrain Material"
    bl_idname = "HBP_MT_new_terrain"

    def draw(self, context):
        layout = self.layout
        layout.operator("hbp.terrain_from_tag", text="From Existing Shader Tag...", icon="FILEBROWSER")
        layout.operator("hbp.terrain_new_shader", text="Create New Shader...", icon="ADD")


def draw_button(layout, context):
    """Terrain Painter panel entry: the New Terrain Material menu for Structure / Instanced Geometry
    meshes, or the New Terrain Shader form while one is being set up (it stays open in the sidebar)."""
    from . import tagjobs
    tagjobs.draw_status(layout)
    if pending(context) is not None:
        draw_form(layout, context)
        return
    obj = context.active_object
    if not eligible(obj):
        return
    reason = check(context)
    row = layout.row()
    row.enabled = not reason
    row.menu("HBP_MT_new_terrain", text="New Terrain Material", icon="ADD")
    if reason:
        layout.label(text=reason, icon="INFO")


def draw_form(layout, context):
    if is_h2(context):
        draw_h2_form(layout, context)
        return
    s = context.scene.hbp_newmat
    outer = layout.box()
    head = outer.row()
    head.label(text="New Terrain Shader: %s" % s.target, icon="MATERIAL")
    head.operator("hbp.terrain_cancel", text="", icon="X", emboss=False)
    if not _CATS:  # add-on reloaded / file reopened since the form was opened
        outer.label(text="Terrain options need reloading", icon="INFO")
        outer.operator("hbp.terrain_new_shader", text="Reload Options", icon="FILE_REFRESH")
        return
    col = outer.column(align=True)
    col.prop(s, "name")
    col.prop(s, "shader_folder", text="Folder")
    hint = col.row()
    hint.scale_y = 0.7
    hint.label(text=shader_tag_relpath(context, s), icon="FILE")

    box = outer.box()
    box.label(text="Terrain Options", icon="NODE")
    grid = box.column(align=True)
    for i, (cat, _opts, _d) in enumerate(_CATS):
        r = grid.row(align=True)
        r.label(text=cat.replace("_", " "))
        r.prop(s, "cat_%d" % i, text="")

    chosen = chosen_categories(s)
    if chosen.get("environment_map") == "per_pixel":
        env = getattr(s, ENV_SLOT)
        r = box.row(align=True)
        r.label(text="Env Map")
        r.label(text=os.path.basename(env) if env else "-", icon="IMAGE_DATA" if env else "BLANK1")
        op = r.operator("hbp.terrain_pick_texture", text="", icon="FILE_IMAGE")
        op.slot, op.source = ENV_SLOT, "DATA"
        op = r.operator("hbp.terrain_pick_texture", text="", icon="FILE_BLANK")
        op.slot, op.source = ENV_SLOT, "TAGS"
        if env:
            r.operator("hbp.terrain_clear_texture", text="", icon="X").slot = ENV_SLOT
    for n in range(MATERIALS):
        state = chosen.get(material_category(n), "")
        box = outer.box()
        head = box.row()
        head.label(text="material_%d" % n, icon="TEXTURE")
        head.label(text=state.replace("_", " ") if state else "")
        body = box.column(align=True)
        body.active = not state.startswith("off")
        for key, label, _u, _c in SLOTS:
            slot = "tex_%s_%d" % (key, n)
            path = getattr(s, slot)
            r = body.row(align=True)
            r.label(text=label)
            r.label(text=os.path.basename(path) if path else "-", icon="IMAGE_DATA" if path else "BLANK1")
            op = r.operator("hbp.terrain_pick_texture", text="", icon="FILE_IMAGE")
            op.slot, op.source = slot, "DATA"
            op = r.operator("hbp.terrain_pick_texture", text="", icon="FILE_BLANK")
            op.slot, op.source = slot, "TAGS"
            if path:
                r.operator("hbp.terrain_clear_texture", text="", icon="X").slot = slot
                t = body.row(align=True)
                t.prop(s, "tx_%s_%d" % (key, n), text="Tiling X")
                t.prop(s, "ty_%s_%d" % (key, n), text="Y")
                body.separator(factor=0.5)

    box = outer.box()
    box.label(text="Blend Map", icon="IMAGE_RGB_ALPHA")
    box.row(align=True).prop(s, "blend_path_mode", expand=True)
    if s.blend_path_mode == "CUSTOM":
        box.prop(s, "blend_custom_path", text="")
        if not s.blend_custom_path:
            box.label(text="Choose a file, or it goes to the default path", icon="INFO")
    else:
        from ..texture_paint.pathchoice import short
        folder = prefs.export_folder(context, "BLEND")
        box.label(text="In %s" % short(folder) if folder else "In the .blend's folder (no bitmaps folder yet)",
                  icon="FILE_FOLDER")
    prefs.draw_size(box, s, "blend_resolution", "blend_resolution_y")
    box.prop(s, "blend_fill", text="Starts As")
    outer.prop(s, "write_tag")
    row = outer.row(align=True)
    row.scale_y = 1.4
    row.operator("hbp.terrain_create", icon="CHECKMARK")
    row.operator("hbp.terrain_cancel", text="", icon="X")
    hint = outer.column(align=True)
    hint.scale_y = 0.7
    hint.label(text="Image icon: .tif from data", icon="FILE_IMAGE")
    hint.label(text="Page icon: .bitmap tag from tags", icon="FILE_BLANK")


def _texture_row(body, s, slot, label):
    path = getattr(s, slot)
    r = body.row(align=True)
    r.label(text=label)
    r.label(text=os.path.basename(path) if path else "-", icon="IMAGE_DATA" if path else "BLANK1")
    op = r.operator("hbp.terrain_pick_texture", text="", icon="FILE_IMAGE")
    op.slot, op.source = slot, "DATA"
    op = r.operator("hbp.terrain_pick_texture", text="", icon="FILE_BLANK")
    op.slot, op.source = slot, "TAGS"
    if path:
        r.operator("hbp.terrain_clear_texture", text="", icon="X").slot = slot
    return bool(path)


def draw_h2_form(layout, context):
    s = context.scene.hbp_newmat
    outer = layout.box()
    head = outer.row()
    head.label(text="New Halo 2 Shader: %s" % s.target, icon="MATERIAL")
    head.operator("hbp.terrain_cancel", text="", icon="X", emboss=False)
    col = outer.column(align=True)
    col.prop(s, "name")
    col.prop(s, "shader_folder", text="Folder")
    hint = col.row()
    hint.scale_y = 0.7
    hint.label(text=shader_tag_relpath(context, s), icon="FILE")
    outer.prop(s, "h2_template", text="")

    info = h2_form_info(s.h2_template)
    box = outer.box()
    box.label(text="Textures", icon="TEXTURE")
    if info is None:   # add-on reloaded / file reopened since the form was opened
        box.label(text="Template slots need loading", icon="INFO")
        box.operator("hbp.terrain_new_shader", text="Load Templates", icon="FILE_REFRESH")
        slots, levels = [], (0, 255)
    else:
        slots, levels = info
        if not slots:
            box.label(text="Foundry's node group for this template wasn't found", icon="ERROR")
    body = box.column(align=True)
    for i, (param, label) in enumerate(slots):
        text = label
        if label.startswith("Detail ") and i < len(levels):
            text = "%s (alpha %d)" % (label, levels[i])
        if _texture_row(body, s, "h2tex_" + param, text):
            t = body.row(align=True)
            t.prop(s, "h2tx_" + param, text="Tiling X")
            t.prop(s, "h2ty_" + param, text="Y")
            body.separator(factor=0.5)
    note = box.row()
    note.scale_y = 0.7
    note.label(text="Empty slots use the template's default bitmap", icon="INFO")

    box = outer.box()
    box.label(text="Base Map", icon="IMAGE_RGB_ALPHA")
    box.row(align=True).prop(s, "blend_path_mode", expand=True)
    if s.blend_path_mode == "CUSTOM":
        box.prop(s, "blend_custom_path", text="")
        if not s.blend_custom_path:
            box.label(text="Choose a file, or it goes to the default path", icon="INFO")
    else:
        from ..texture_paint.pathchoice import short
        folder = prefs.export_folder(context, "BLEND")
        box.label(text="In %s" % short(folder) if folder else "In the .blend's folder (no bitmaps folder yet)",
                  icon="FILE_FOLDER")
    prefs.draw_size(box, s, "blend_resolution", "blend_resolution_y")
    box.prop(s, "h2_base_color")
    r = box.row(align=True)
    r.label(text="Starts As")
    for i in range(len(levels)):
        r.prop_enum(s, "h2_base_fill", str(i))
    outer.prop(s, "write_tag")
    row = outer.row(align=True)
    row.scale_y = 1.4
    row.operator("hbp.terrain_create", icon="CHECKMARK")
    row.operator("hbp.terrain_cancel", text="", icon="X")
    hint = outer.column(align=True)
    hint.scale_y = 0.7
    hint.label(text="Image icon: .tif from data", icon="FILE_IMAGE")
    hint.label(text="Page icon: .bitmap tag from tags", icon="FILE_BLANK")


classes = (HBP_NewTerrainSettings, HBP_OT_terrain_from_tag, HBP_OT_terrain_new_shader, HBP_OT_terrain_cancel,
           HBP_OT_terrain_pick_texture, HBP_OT_terrain_clear_texture, HBP_OT_terrain_create, HBP_MT_new_terrain)


def register():
    bpy.types.Scene.hbp_newmat = bpy.props.PointerProperty(type=HBP_NewTerrainSettings)


def unregister():
    del bpy.types.Scene.hbp_newmat
