"""Settings (stored in Foundry's add-on preferences) and the editing kit from the blend file's Foundry project."""

import os
import sys
import time

import bpy

# tools/texture_paint -> the Foundry package (bl_ext.<repo>.io_scene_foundry)
FOUNDRY_PKG = __package__.rsplit(".", 2)[0]

GAMES = (
    ("H2EK", "H2EK", "Halo 2 Editing Kit"),
    ("H3EK", "H3EK", "Halo 3 Editing Kit"),
    ("ODSTEK", "ODSTEK", "Halo 3: ODST Editing Kit"),
    ("HREK", "HREK", "Halo: Reach Editing Kit"),
    ("H4EK", "H4EK", "Halo 4 Editing Kit"),
    ("H2AMPEK", "H2AMPEK", "Halo 2 Anniversary Multiplayer Editing Kit"),
)
GAME_LABELS = {g[0]: g[2] for g in GAMES}

# Foundry project.game -> our kit key
FOUNDRY_GAMES = {"halo2": "H2EK", "halo3": "H3EK", "halo3odst": "ODSTEK", "reach": "HREK", "halo4": "H4EK", "halo2a": "H2AMPEK"}


def draw_preferences(layout, p):
    """The Texture Painting & Water box of Foundry's preferences."""
    layout.prop(p, "texture_import_after_export")
    layout.prop(p, "texture_undo_memory_mb")
    if hasattr(p, "texture_image_editor"):
        layout.prop(p, "texture_image_editor")


def image_editor(context=None):
    """The image editor program chosen in the preferences ('' if none)."""
    p = _addon_prefs(context)
    path = getattr(p, "texture_image_editor", "") if p is not None else ""
    return os.path.normpath(bpy.path.abspath(path)) if path else ""


def set_image_editor(context, path):
    """Remember the image editor (kept with Blender's preferences, like every Foundry setting)."""
    p = _addon_prefs(context)
    if p is not None and hasattr(p, "texture_image_editor"):
        p.texture_image_editor = path


def _addon_prefs(context=None):
    try:
        context = context or bpy.context
        addon = context.preferences.addons.get(FOUNDRY_PKG)
        return addon.preferences if addon else None
    except Exception:  # noqa: BLE001
        return None


# ----------------------------------------------------------------------------
# editing kit from Foundry
# ----------------------------------------------------------------------------

class Kit:
    """What to export to.  Falsy when no usable Foundry project is selected (see .error)."""

    def __init__(self, game="", project="", tool="", data="", import_after_export=True,
                 error="", tags="", foundry_game=""):
        self.tags = tags
        self.foundry_game = foundry_game
        self.game = game
        self.project = project
        self.tool = tool
        self.data = data
        self.import_after_export = import_after_export
        self.error = error

    @property
    def ok(self):
        return bool(self.game) and not self.error

    def __bool__(self):
        return self.ok


# Panels redraw on every mouse move, so lookups that scan sys.modules or touch the disk are cached.
# Modules are re-validated against sys.modules (cheap) so a Foundry reload is picked up at once;
# disk checks expire after a couple of seconds and on file load (see invalidate()).
_pkg = {"name": None}
_disk = {}          # key -> (expires, value)
DISK_TTL = 2.0


def undo_budget_bytes(context=None):
    try:
        p = _addon_prefs(context)
        mb = int(getattr(p, "texture_undo_memory_mb", 1024)) if p else 1024
    except Exception:  # noqa: BLE001
        mb = 1024
    return max(mb, 64) * 1024 * 1024


def invalidate():
    _pkg["name"] = None
    _disk.clear()


def _foundry_pkg_name():
    if FOUNDRY_PKG in sys.modules:
        return FOUNDRY_PKG
    name = _pkg["name"]
    if name is not None and name in sys.modules:
        return name
    _pkg["name"] = None
    for n in list(sys.modules):
        if n == "io_scene_foundry" or n.endswith(".io_scene_foundry"):
            _pkg["name"] = n
            return n
    return None


def _cached_disk(key, fn):
    now = time.monotonic()
    hit = _disk.get(key)
    if hit is not None and hit[0] > now:
        return hit[1]
    value = fn()
    _disk[key] = (now + DISK_TTL, value)
    return value


def _foundry_utils():
    """Foundry's utils module, wherever Blender installed it (bl_ext.<repo>.io_scene_foundry)."""
    name = _foundry_pkg_name()
    u = sys.modules.get(name + ".utils") if name else None
    return u if hasattr(u, "get_project") else None


def _foundry_project(u):
    try:
        return u.get_project(use_external=False)
    except TypeError:  # older Foundry without use_external
        return u.get_project()


def _tool_exe(u, root):
    """Tool or Tool Fast, as picked in Foundry's preferences (Foundry stores "tool_fast" / "tool"
    without .exe and adds it when running).  Falls back to whichever one exists in the kit."""
    if not root:
        return ""
    try:
        kind = str(u.get_tool_type()) if hasattr(u, "get_tool_type") else ""
    except Exception:  # noqa: BLE001
        kind = ""
    kind = os.path.splitext(os.path.basename(kind or "tool_fast"))[0] or "tool_fast"
    return _cached_disk(("tool", root, kind), lambda: _find_tool(root, kind))


def _find_tool(root, kind):
    preferred = os.path.join(root, kind + ".exe")
    if os.path.isfile(preferred):
        return preferred
    for name in ("tool_fast.exe", "tool.exe"):
        alt = os.path.join(root, name)
        if os.path.isfile(alt):
            return alt
    return preferred  # reported as missing in the panel


def kit(context=None):
    p = _addon_prefs(context)
    after = bool(getattr(p, "texture_import_after_export", True))
    u = _foundry_utils()
    if u is None:
        return Kit(import_after_export=after, error="Foundry isn't installed or enabled")
    try:
        proj = _foundry_project(u)
    except Exception as ex:  # noqa: BLE001
        return Kit(import_after_export=after, error="Couldn't read the Foundry project: %s" % ex)
    if proj is None:
        return Kit(import_after_export=after, error="Pick a project in Foundry's Scene Properties")
    name = getattr(proj, "name", "") or getattr(proj, "project_name", "")
    if not getattr(proj, "available", True):
        return Kit(project=name, import_after_export=after, error="Foundry project '%s' isn't available" % name)
    fg = getattr(proj, "game", "") or ("halo4" if getattr(proj, "corinth", False) else "reach")
    game = FOUNDRY_GAMES.get(fg, "")
    root = getattr(proj, "project_path", "") or ""
    data = getattr(proj, "data_directory", "") or (os.path.join(root, "data") if root else "")
    tool = _tool_exe(u, root)
    if not game:
        return Kit(project=name, tool=tool, data=data, import_after_export=after,
                   error="'%s' is a %s project, which these tools don't support" % (name, fg or "unknown"))
    tags = getattr(proj, "tags_directory", "") or (os.path.join(root, "tags") if root else "")
    return Kit(game=game, project=name, tool=os.path.normpath(tool) if tool else "",
               data=os.path.normpath(data) if data else "", import_after_export=after,
               tags=os.path.normpath(tags) if tags else "", foundry_game=fg)


def get(context=None):
    """The current editing kit (from Foundry).  Kept under this name for the callers."""
    return kit(context)


def tool_path(p, game=None):
    return p.tool if p is not None else ""


def data_dir(p, game=None):
    return p.data if p is not None else ""


def draw_kit(layout, context):
    """Header line: which Foundry project / editing kit the tools export to."""
    k = get(context)
    if k.ok:
        layout.label(text="%s  (%s)" % (k.project, k.game), icon="FILE_FOLDER")
        if k.tool and not _cached_disk(("isfile", k.tool), lambda: os.path.isfile(k.tool)):
            layout.label(text="Tool not found: %s" % k.tool, icon="ERROR")
    else:
        layout.label(text=k.error, icon="ERROR")
    return k


# ----------------------------------------------------------------------------
# where exports go: the folder set with the folder button, else <blend folder>/bitmaps
# ----------------------------------------------------------------------------


# folders Foundry's File Split puts the split-off .blends in, one level under the asset folder
SPLIT_FOLDERS = {"layers", "bsps", "regions", "permutations"}


def parent_blend(context=None):
    """The main .blend this one was split from by Foundry's File Split ('' if it wasn't)."""
    context = context or bpy.context
    nwo = getattr(context.scene, "nwo", None)
    if nwo is None or not getattr(nwo, "is_child_asset", False):
        return ""
    rel = (getattr(nwo, "parent_asset", "") or "").strip()
    if not rel:
        return ""
    if os.path.isabs(rel):
        return os.path.normpath(rel)
    p = get(context)
    return os.path.normpath(os.path.join(p.data, rel)) if p.data else ""


def blend_folders(context=None):
    """Folders a bitmaps folder may sit beside: the .blend's own, then (for a .blend split off by
    File Split) the main .blend's, then the asset folder above layers/bsps/regions/permutations."""
    blend = bpy.data.filepath
    if not blend:
        return []
    here = os.path.dirname(blend)
    out = [here]
    parent = parent_blend(context)
    if parent:
        out.append(os.path.dirname(parent))
    if os.path.basename(here).lower() in SPLIT_FOLDERS:
        out.append(os.path.dirname(here))
    seen, folders = set(), []
    for f in out:
        k = os.path.normcase(os.path.normpath(f))
        if k not in seen:
            seen.add(k)
            folders.append(os.path.normpath(f))
    return folders


def bitmaps_root(context=None):
    """The 'bitmaps' folder next to the .blend (or next to the main .blend for one split off by
    File Split), else the folder picked for this file ('' if none)."""
    context = context or bpy.context
    folders = tuple(blend_folders(context))
    hbp = getattr(context.scene, "hbp", None)
    chosen = getattr(hbp, "bitmaps_dir", "") if hbp is not None else ""
    chosen = os.path.normpath(bpy.path.abspath(chosen)) if chosen else ""
    return _cached_disk(("bitmaps", folders, chosen), lambda: _find_bitmaps(folders, chosen))


def _find_bitmaps(folders, chosen):
    for f in folders:
        d = os.path.join(f, "bitmaps")
        if os.path.isdir(d):
            return os.path.normpath(d)
    if chosen and os.path.isdir(chosen):
        return chosen
    return ""


CUSTOM_FOLDER_PROPS = {"BLEND": "export_dir_blend", "WATER": "export_dir_water", "COLOR": "export_dir_water"}


def custom_export_folder(context=None, kind="BLEND"):
    """The export folder chosen with the folder button for this kind of texture ('' if none)."""
    context = context or bpy.context
    hbp = getattr(context.scene, "hbp", None)
    d = getattr(hbp, CUSTOM_FOLDER_PROPS.get(kind, "export_dir_water"), "") if hbp is not None else ""
    return os.path.normpath(bpy.path.abspath(d)) if d else ""


def export_folder(context=None, kind="BLEND", create=False):
    """Exactly the folder chosen with the folder button, else the bitmaps folder next to the .blend
    (or the one picked for this file); '' without either.  No subfolders are added or created."""
    custom = custom_export_folder(context, kind)
    if custom:
        return custom if (not create or os.path.isdir(custom)) else ""
    return bitmaps_root(context)


def directly_in(path, folder):
    """Is `path` a file right in `folder` (not in a subfolder of it)?  Exports use exactly the
    folder that was set, so a texture in a subfolder is copied up into it."""
    if not path or not folder:
        return False
    return os.path.normcase(os.path.dirname(os.path.abspath(path))) == \
        os.path.normcase(os.path.abspath(folder))


def inside(path, folder):
    if not path or not folder:
        return False
    try:
        return os.path.commonpath([os.path.normcase(os.path.abspath(path)),
                                   os.path.normcase(os.path.abspath(folder))]) == \
            os.path.normcase(os.path.abspath(folder))
    except ValueError:  # different drives
        return False


# ----------------------------------------------------------------------------
# scene units from Foundry's scene convention (Scale: Blender / Halo; Forward axis)
# ----------------------------------------------------------------------------

METERS_PER_WU = 3.048
_SCALE_LABELS = {"blender": "Blender Scale", "max": "Halo Scale"}


def _foundry_pkg_module(suffix):
    name = _foundry_pkg_name()
    return sys.modules.get(name + "." + suffix) if name else None


def scene_convention(context=None):
    """-> dict(scale, forward, units_per_wu, label, source) from Foundry's scene settings.

    Uses the scene Foundry treats as the main one and Foundry's own CoordinateSystem, so
    Blender Scale (1 unit = 1 m) gives 3.048 units per world unit and Halo Scale
    (1 unit = 0.03048 m) gives 100.  Up is always Z in Foundry; Forward only turns the scene."""
    context = context or bpy.context
    nwo, source = None, "Foundry"
    u = _foundry_pkg_module("utils")
    if u is not None and hasattr(u, "get_scene_props"):
        try:
            nwo = u.get_scene_props()
        except Exception:  # noqa: BLE001
            nwo = None
    if nwo is None:
        nwo = getattr(context.scene, "nwo", None)
    scale = str(getattr(nwo, "scale", "") or "") if nwo is not None else ""
    forward = str(getattr(nwo, "forward_direction", "") or "") if nwo is not None else ""
    if scale not in _SCALE_LABELS:
        scale, source = "blender", "default (Foundry not found)"
    meters_per_unit = 1.0 if scale == "blender" else 0.03048
    cs = _foundry_pkg_module("coordinate_system")
    if cs is not None and hasattr(cs, "CoordinateSystem"):
        try:
            meters_per_unit = cs.CoordinateSystem(scale, forward or "y-").meters_per_unit
        except Exception:  # noqa: BLE001
            pass
    upwu = METERS_PER_WU / meters_per_unit
    label = "%s, %g units per WU" % (_SCALE_LABELS[scale], round(upwu, 4))
    if forward:
        label += ", forward %s" % (forward[0].upper() if not forward.endswith("-") else "-" + forward[0].upper())
    return dict(scale=scale, forward=forward, units_per_wu=upwu, label=label, source=source)


def units_per_wu(context=None):
    return scene_convention(context)["units_per_wu"]


# ----------------------------------------------------------------------------
# new texture sizes (width x height; height defaults to "same as width")
# ----------------------------------------------------------------------------

def width_items(sizes):
    return [(str(n), str(n), "%d texels wide" % n) for n in sizes]


def height_items(sizes):
    return [("SAME", "Same as Width", "Square texture")] + [(str(n), str(n), "%d texels tall" % n) for n in sizes]


def texture_size(width, height):
    """Enum values -> (width, height) in texels."""
    w = int(width)
    return w, (w if height in ("", "SAME") else int(height))


def draw_size(layout, owner, wprop="resolution", hprop="resolution_y", text="Size"):
    row = layout.row(align=True)
    if text:
        row.label(text=text)
    row.prop(owner, wprop, text="")
    row.label(text="\u00d7")
    row.prop(owner, hprop, text="")
