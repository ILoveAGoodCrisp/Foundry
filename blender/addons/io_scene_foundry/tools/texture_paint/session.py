"""Runtime state: loaded blend maps, material detection, mesh ray caches, brushes."""

import math
import os
import re
import shutil

import bpy
import numpy as np
from bpy_extras import view3d_utils
from mathutils import Vector
from mathutils.bvhtree import BVHTree

from . import core, tiff_io

TIFF_EXTS = {".tif", ".tiff"}

# image name -> PaintTarget
targets = {}
# stroke-level undo ordering: list of lists of image names
undo_order = []
redo_order = []
# brush mask cache: key -> float32 array
_brush_cache = {}
# Float display buffers for pushing pixels to Blender, shared by size instead of one per texture:
# (height, width) -> [[owner image name, float32 array], ...] most recently used last.  Two per size
# so water painting (global shape + water color at once) doesn't keep swapping.
_disp_pool = {}
DISPLAY_SLOTS = 2
# is the modal painter running (panel shows state)
modal_running = False
status_line = ""
terrain_material_name = ""  # current blend paint target's material
paint_mode = ""        # mode of the running painter ("BLEND" / "WATER" / "COLOR")
mode_request = ""      # set by the panel to switch the running painter's mode
texture_message = ""   # last rename / move result, shown in the Export & Paths panel


def reset():
    global modal_running, status_line, terrain_material_name, paint_mode, mode_request
    paint_mode = mode_request = ""
    targets.clear()
    _disp_pool.clear()
    undo_order.clear()
    redo_order.clear()
    _brush_cache.clear()
    modal_running = False
    status_line = ""
    terrain_material_name = ""


# ----------------------------------------------------------------------------
# blend map image <-> numpy buffer
# ----------------------------------------------------------------------------

def image_abspath(image):
    if not image.filepath:
        return ""
    return os.path.normpath(bpy.path.abspath(image.filepath, library=image.library))


def configure_image(image, kind="BLEND"):
    """Blend maps and global shapes are data (Non-Color); the water color texture is a
    colour (sRGB).  A Halo 2 base map keeps its colour space: its RGB is the terrain's colour and
    only its alpha is painted.  Alpha is always its own channel, not transparency."""
    if not (kind == "BLEND" and image.name in h2_levels):
        try:
            image.colorspace_settings.name = "sRGB" if kind == "COLOR" else "Non-Color"
        except TypeError:
            pass
    try:
        image.alpha_mode = "CHANNEL_PACKED"
    except TypeError:
        pass


def _sniff(magic):
    if magic.startswith(b"\x89PNG"):
        return "PNG"
    if magic.startswith(b"\xff\xd8"):
        return "JPEG"
    if magic.startswith(b"DDS "):
        return "DDS"
    if magic[:1] == b"\x00" or magic[:1] == b"\x0a":
        return "probably TGA"
    return "unknown"


def _display_buffer(t):
    """-> (float32 display array for target t, True if it holds another texture's pixels)."""
    slots = _disp_pool.setdefault((t.height, t.width), [])
    for i, slot in enumerate(slots):
        if slot[0] == t.image_name:
            slots.append(slots.pop(i))
            return slot[1], False
    if len(slots) < DISPLAY_SLOTS:
        slot = [t.image_name, np.empty((t.height, t.width, 4), dtype=np.float32)]
    else:
        slot = slots.pop(0)
        slot[0] = t.image_name
    slots.append(slot)
    return slot[1], True


def release_display(name):
    for slots in _disp_pool.values():
        for slot in slots:
            if slot[0] == name:
                slot[0] = None   # stays allocated for the next texture of that size


def _read_compressed_fast(path):
    """LZW / PackBits TIFFs (as most image editors save them) decode slowly in Python, so let
    Blender's own TIFF loader read those and take its exact 8-bit values.  -> uint8 [H, W, 4] with
    row 0 = top, like tiff_io.read_tiff_rgba, or None to use the Python reader."""
    h = tiff_io.read_header(path)
    if (h is None or h["compression"] not in tiff_io.SLOW_COMPRESSION or any(b != 8 for b in h["bps"])
            or h["photometric"] not in (1, 2) or 1 in h["extra"]):   # associated (premultiplied) alpha
        return None
    img = None
    try:
        img = bpy.data.images.load(path, check_existing=False)
        img.colorspace_settings.name = "Non-Color"
        img.alpha_mode = "CHANNEL_PACKED"
        w, hh = img.size
        if (w, hh) != (h["width"], h["height"]) or img.is_float:
            return None
        px = np.empty(w * hh * 4, dtype=np.float32)
        img.pixels.foreach_get(px)
    except Exception:  # noqa: BLE001
        return None
    finally:
        if img is not None:
            try:
                bpy.data.images.remove(img)
            except Exception:  # noqa: BLE001
                pass
    rgba = np.round(px.reshape(hh, w, 4) * 255.0).astype(np.uint8)
    if tiff_io.rgba_channels(h) < 4:
        rgba[..., 3] = 0          # no alpha in the file: same as the Python reader
    return np.ascontiguousarray(np.flipud(rgba))


class PaintTarget:
    def __init__(self, image, kind="BLEND"):
        self.kind = kind
        self.image_name = image.name
        self.filepath = image_abspath(image)
        self.history = core.History()
        self.unsaved = False
        self._dirty_rows = None

        ext = os.path.splitext(self.filepath)[1].lower()
        rgba = None
        self.note = ""
        if ext in TIFF_EXTS and os.path.isfile(self.filepath):
            with open(self.filepath, "rb") as f:
                magic = f.read(4)
            if magic[:2] in (b"II", b"MM"):
                rgba = _read_compressed_fast(self.filepath)
                if rgba is None:
                    rgba, _info = tiff_io.read_tiff_rgba(self.filepath)
            else:
                # e.g. a PNG renamed to .tif: Blender still reads it by content, so start from
                # Blender's pixels; saving writes a real TIFF in its place.
                self.note = ("'%s' isn't really a TIFF (%s data); it will be saved as a proper TIFF"
                             % (os.path.basename(self.filepath), _sniff(magic)))
        if rgba is not None:
            self.buf = np.ascontiguousarray(np.flipud(rgba))
            self.source = "file"
        else:
            w, h = image.size
            if w == 0 or h == 0:
                raise RuntimeError("Image '%s' has no pixel data (missing file?)" % image.name)
            px = np.empty(w * h * 4, dtype=np.float32)
            image.pixels.foreach_get(px)
            self.buf = np.round(px.reshape(h, w, 4) * 255.0).astype(np.uint8)
            self.source = "blender"

        self.height, self.width = self.buf.shape[:2]
        self.manual = load_manual(image, self.buf.shape) if kind in MANUAL_KINDS else None
        configure_image(image, kind)
        if tuple(image.size) != (self.width, self.height):
            image.scale(self.width, self.height)
        self.push(force=True)

    @property
    def image(self):
        return bpy.data.images.get(self.image_name)

    # display -----------------------------------------------------------
    def mark_rows(self, rows):
        if rows is None or len(rows) == 0:
            return
        r0, r1 = int(rows.min()), int(rows.max()) + 1
        if self._dirty_rows is None:
            self._dirty_rows = [r0, r1]
        else:
            self._dirty_rows[0] = min(self._dirty_rows[0], r0)
            self._dirty_rows[1] = max(self._dirty_rows[1], r1)

    def mark_range(self, r0, r1):
        self.mark_rows(np.array([r0, r1 - 1]))

    @property
    def display_dirty(self):
        return self._dirty_rows is not None

    def push(self, force=False):
        image = self.image
        if image is None:
            return
        if force:
            r0, r1 = 0, self.height
        elif self._dirty_rows is None:
            return
        else:
            r0, r1 = self._dirty_rows
        self._dirty_rows = None
        disp, fresh = _display_buffer(self)
        if fresh:  # the shared buffer showed another texture: convert all of this one
            r0, r1 = 0, self.height
        np.multiply(self.buf[r0:r1], np.float32(1.0 / 255.0), out=disp[r0:r1])
        if tuple(image.size) != (self.width, self.height):
            image.scale(self.width, self.height)
        image.pixels.foreach_set(disp.reshape(-1))
        image.update()

    # file ----------------------------------------------------------------
    def save(self, keep_backup=True):
        path = self.filepath
        if not path:
            raise RuntimeError("'%s' has no file path to save to" % self.image_name)
        if os.path.splitext(path)[1].lower() not in TIFF_EXTS:
            raise RuntimeError("'%s' is not a .tif file, refusing to overwrite" % path)
        if keep_backup and os.path.isfile(path):
            stem, ext = os.path.splitext(path)
            backup = stem + "_original_backup" + ext
            if not os.path.exists(backup):
                shutil.copy2(path, backup)
        # Make sure Blender's copy shows exactly our buffer.
        self.push(force=True)
        # Let Blender save the image first: that is the only way to clear its
        # "modified" flag (so it stops offering to save the image on quit)
        # without reloading, which could display a stale copy of the file.
        image = self.image
        if image is not None:
            try:
                image.save()
            except Exception:  # noqa: BLE001  (packed/odd images: flag just stays set)
                pass
        # ...then overwrite that file with our own writer, so the .tif on disk
        # is always our exact 4-channel output, never Blender's TIFF encoding.
        tmp = path + ".tmp_write"
        tiff_io.write_tiff_rgba(tmp, np.flipud(self.buf))
        os.replace(tmp, path)
        self.unsaved = False
        if image is not None and self.kind in MANUAL_KINDS:
            store_manual(image, self.manual)


# ----------------------------------------------------------------------------
# record of manually painted strokes (water textures), so Generate can keep them
# ----------------------------------------------------------------------------
# Per texel and channel: the value a stroke painted toward (v) and how strongly (w, 0-255).
# Several strokes compose like layers, so re-applying the record over a newly generated base
# gives what painting the same strokes on that base would have given.

MANUAL_KINDS = {"WATER", "COLOR"}
MANUAL_PROP = "hwt_strokes"


def load_manual(image, shape):
    """The record saved with the texture (in the .blend, on the image), or None."""
    data = image.get(MANUAL_PROP) if hasattr(image, "get") else None
    if not data:
        return None
    try:
        import base64, io, zlib
        z = np.load(io.BytesIO(zlib.decompress(base64.b64decode(data))))
        h, w = shape[:2]
        if tuple(z["size"]) != (h, w):
            return None                     # texture was resized: the strokes no longer line up
        r0, r1, c0, c1 = (int(x) for x in z["box"])
        v = np.zeros((h, w, 4), np.uint8)
        wt = np.zeros((h, w, 4), np.uint8)
        v[r0:r1, c0:c1] = z["v"]
        wt[r0:r1, c0:c1] = z["w"]
        return {"v": v, "w": wt}
    except Exception:  # noqa: BLE001
        return None


def store_manual(image, manual):
    """Keep the record on the image (saved with the .blend) along with the saved texture."""
    try:
        if manual is None or not manual["w"].any():
            if MANUAL_PROP in image:
                del image[MANUAL_PROP]
            return
        import base64, io, zlib
        wt = manual["w"]
        rows = np.nonzero(wt.any(axis=(1, 2)))[0]
        cols = np.nonzero(wt.any(axis=(0, 2)))[0]
        r0, r1, c0, c1 = int(rows[0]), int(rows[-1]) + 1, int(cols[0]), int(cols[-1]) + 1
        v = np.where(wt > 0, manual["v"], 0)[r0:r1, c0:c1]
        bio = io.BytesIO()
        np.savez(bio, v=v, w=wt[r0:r1, c0:c1], box=np.array([r0, r1, c0, c1]), size=np.array(wt.shape[:2]))
        image[MANUAL_PROP] = base64.b64encode(zlib.compress(bio.getvalue(), 6)).decode("ascii")
    except Exception:  # noqa: BLE001
        pass


def has_manual(t):
    m = getattr(t, "manual", None)
    return m is not None and bool(m["w"].any())


def _manual_arrays(t):
    if getattr(t, "manual", None) is None or t.manual["w"].shape != t.buf.shape:
        t.manual = {"v": np.zeros(t.buf.shape, np.uint8), "w": np.zeros(t.buf.shape, np.uint8)}
    return t.manual


def _compose(m, r0, r1, c0, c1, v2, w2):
    """Lay strokes (v2, w2 as uint8 crops) over the record. -> aux crops for undo."""
    v, w = m["v"], m["w"]
    vb, wb = v[r0:r1, c0:c1].copy(), w[r0:r1, c0:c1].copy()
    w1, v1 = wb.astype(np.float64) / 255.0, vb.astype(np.float64)
    a2 = w2.astype(np.float64) / 255.0
    wn = 1.0 - (1.0 - w1) * (1.0 - a2)
    with np.errstate(invalid="ignore", divide="ignore"):
        vn = np.where(wn > 0, (v1 * w1 * (1.0 - a2) + v2.astype(np.float64) * a2) / np.maximum(wn, 1e-9), 0.0)
    w[r0:r1, c0:c1] = np.clip(np.round(wn * 255.0), 0, 255).astype(np.uint8)
    v[r0:r1, c0:c1] = np.clip(np.round(vn), 0, 255).astype(np.uint8)
    return [(v, r0, r1, c0, c1, vb, v[r0:r1, c0:c1].copy()),
            (w, r0, r1, c0, c1, wb, w[r0:r1, c0:c1].copy())]


def record_manual(t, before, paint=None):
    """After a manual edit of a water texture: add what changed to its record of strokes.
    before: the buffer before the edit.  paint: (channel, value 0-255, weight HxW uint8) when the
    edit painted one channel toward a value (exact); anything else (blur, smear, color painting,
    fills) is kept as the new values at full strength.  -> aux for History.attach, or None."""
    if getattr(t, "kind", "BLEND") not in MANUAL_KINDS or before is None or before.shape != t.buf.shape:
        return None
    diff = before != t.buf
    wfull = None
    if paint is not None:
        ch, _val, wmap = paint
        wfull = np.zeros(t.buf.shape, np.uint8)
        wfull[..., ch] = wmap
    touched = diff.any(axis=2) if wfull is None else (diff.any(axis=2) | (wfull[..., paint[0]] > 0))
    rows = np.nonzero(touched.any(axis=1))[0]
    if rows.size == 0:
        return None
    cols = np.nonzero(touched.any(axis=0))[0]
    r0, r1, c0, c1 = int(rows[0]), int(rows[-1]) + 1, int(cols[0]), int(cols[-1]) + 1
    after = t.buf[r0:r1, c0:c1]
    d = diff[r0:r1, c0:c1]
    v2 = np.where(d, after, 0).astype(np.uint8)
    w2 = np.where(d, 255, 0).astype(np.uint8)
    if paint is not None:
        ch, val, _w = paint
        pw = wfull[r0:r1, c0:c1, ch]
        on = pw > 0
        v2[..., ch] = np.where(on, val, v2[..., ch])
        w2[..., ch] = np.where(on, pw, w2[..., ch])
    if not w2.any():
        return None
    return _compose(_manual_arrays(t), r0, r1, c0, c1, v2, w2)


def apply_manual(t, out, channels):
    """Lay the recorded strokes over a newly generated uint8 image (same size), in place."""
    if not has_manual(t) or t.manual["w"].shape != out.shape:
        return out
    for c in channels:
        a = t.manual["w"][..., c].astype(np.float64) / 255.0
        if not a.any():
            continue
        out[..., c] = np.clip(np.round(out[..., c] * (1.0 - a) + t.manual["v"][..., c] * a), 0, 255).astype(np.uint8)
    return out


def clear_manual(t, channels=(0, 1, 2, 3)):
    """Forget the recorded strokes in these channels. -> aux for History.attach, or None."""
    if not has_manual(t):
        return None
    m = t.manual
    sel = np.zeros(m["w"].shape, bool)
    sel[..., list(channels)] = m["w"][..., list(channels)] > 0
    rows = np.nonzero(sel.any(axis=(1, 2)))[0]
    if rows.size == 0:
        return None
    cols = np.nonzero(sel.any(axis=(0, 2)))[0]
    r0, r1, c0, c1 = int(rows[0]), int(rows[-1]) + 1, int(cols[0]), int(cols[-1]) + 1
    aux = []
    for key in ("v", "w"):
        arr = m[key]
        b = arr[r0:r1, c0:c1].copy()
        blk = arr[r0:r1, c0:c1]
        blk[sel[r0:r1, c0:c1]] = 0
        aux.append((arr, r0, r1, c0, c1, b, blk.copy()))
    return aux


def get_target(image, kind="BLEND"):
    """kind: "BLEND" (terrain blend map), "WATER" (global shape) or "COLOR" (water color texture)."""
    t = targets.get(image.name)
    if t is None:
        t = PaintTarget(image, kind)
        targets[image.name] = t
    elif t.kind != kind:
        t.kind = kind
        configure_image(image, kind)
    return t


def unsaved_targets(kind):
    return [t for t in targets.values() if t.unsaved and getattr(t, "kind", "BLEND") == kind]


def push_all(force=False):
    for t in targets.values():
        t.push(force=force)


def any_unsaved(kind=None):
    return any(t.unsaved for t in targets.values() if kind is None or getattr(t, "kind", "BLEND") == kind)


# ----------------------------------------------------------------------------
# undo / redo across images (one entry per stroke)
# ----------------------------------------------------------------------------

def record_stroke(names):
    if names:
        undo_order.append(list(names))
        redo_order.clear()
        for t in targets.values():
            t.history.redo.clear()
        if len(undo_order) > 64:
            undo_order.pop(0)
        trim_history()


def _entry_bytes(e):
    return e[4].nbytes + e[5].nbytes + sum(a[5].nbytes + a[6].nbytes for a in (e[6] if len(e) > 6 else ()))


def history_bytes():
    return sum(_entry_bytes(e) for t in targets.values() for e in t.history.undo + t.history.redo)


def trim_history(budget=None):
    """Keep each image's undo entries in step with the stroke order, and drop the oldest strokes
    while all undo data together is over the memory budget (Preferences > Undo Memory)."""
    from . import prefs
    budget = prefs.undo_budget_bytes() if budget is None else budget
    counts = {}
    for names in undo_order:
        for n in names:
            counts[n] = counts.get(n, 0) + 1
    for name, t in targets.items():
        extra = len(t.history.undo) - counts.get(name, 0)
        if extra > 0:
            del t.history.undo[:extra]   # entries no stroke in the order points at any more
    total = history_bytes()
    while total > budget and len(undo_order) > 1:
        for n in undo_order.pop(0):
            t = targets.get(n)
            if t is not None and t.history.undo:
                total -= _entry_bytes(t.history.undo.pop(0))
    return total


def redraw_views():
    wm = bpy.context.window_manager
    for win in wm.windows:
        for a in win.screen.areas:
            if a.type in {"VIEW_3D", "IMAGE_EDITOR"}:
                a.tag_redraw()


def undo():
    if not undo_order:
        return False
    names = undo_order.pop()
    for n in names:
        t = targets.get(n)
        if t:
            rng = t.history.step_undo(t.buf)
            if rng:
                t.mark_range(*rng)
                t.unsaved = True
                t.push()
    redo_order.append(names)
    redraw_views()
    return True


def redo():
    if not redo_order:
        return False
    names = redo_order.pop()
    for n in names:
        t = targets.get(n)
        if t:
            rng = t.history.step_redo(t.buf)
            if rng:
                t.mark_range(*rng)
                t.unsaved = True
                t.push()
    undo_order.append(names)
    redraw_views()
    return True


# ----------------------------------------------------------------------------
# find the blend map in a material
# ----------------------------------------------------------------------------

_FOUNDRY_RE = re.compile(r"^foundry_[a-z0-9]+\.shader_([a-z_]+)$")
_PROBE = {"water": "global_shape_texture", "terrain": "blend_map"}


def material_output(tree):
    """The Material Output that counts, by Foundry's rule: the active one aimed at All / EEVEE
    (not Foundry's separate Cycles output), else the first such output."""
    outs = [n for n in tree.nodes if n.type == "OUTPUT_MATERIAL"]

    def cycles_only(n):
        get = getattr(n, "get", None)
        return bool(get("foundry_cycles_output")) if callable(get) else False

    main = [n for n in outs if getattr(n, "target", "ALL") in {"ALL", "EEVEE"} and not cycles_only(n)]
    return (next((n for n in main if getattr(n, "is_active_output", False)), None) or (main[0] if main else None)
            or next((n for n in outs if getattr(n, "is_active_output", False)), None))


def _node_key(node):
    """Stable identity for a node.  Python wrappers of Blender nodes are made fresh on every
    access, so id() of one can be reused by an unrelated wrapper (or differ for the same node);
    the C pointer is what identifies the node."""
    ptr = getattr(node, "as_pointer", None)
    if callable(ptr):
        try:
            return ptr()
        except (TypeError, ReferenceError):
            pass
    return id(node)


def live_nodes(tree):
    """Nodes that feed the material output, in the tree's order (following links upstream; muted
    links don't count).  Old node chains kept around in the same material are left out."""
    out = material_output(tree) if tree is not None else None
    if out is None:
        return []
    # One pass over the tree's links: Blender's NodeSocket.links scans every link of the tree on
    # each call, so asking each socket was O(sockets x links) and made the panels slow to draw.
    upstream = None
    links = getattr(tree, "links", None)
    if links is not None:
        try:
            upstream = {}
            for link in links:
                if getattr(link, "is_muted", False) or not getattr(link, "is_valid", True):
                    continue
                upstream.setdefault(_node_key(link.to_node), []).append(link.from_node)
        except TypeError:
            upstream = None
    seen, stack = {_node_key(out)}, [out]
    while stack:
        node = stack.pop()
        if upstream is not None:
            sources = upstream.get(_node_key(node), ())
        else:   # trees without a links list (tests): ask the sockets
            sources = []
            try:
                socks = list(getattr(node, "inputs", ()))
            except TypeError:
                continue
            for sock in socks:
                if not sock.is_linked:
                    continue
                for link in sock.links:
                    if getattr(link, "is_muted", False) or not getattr(link, "is_valid", True):
                        continue
                    sources.append(link.from_node)
        for src in sources:
            key = _node_key(src)
            if key not in seen:
                seen.add(key)
                stack.append(src)
    return [n for n in tree.nodes if _node_key(n) in seen]


# foundry_group() results per material, so the panels don't walk every node tree on each redraw.
# Cleared whenever anything changes (depsgraph update, undo/redo, file load: see clear_caches).
_group_cache = {}


_link_cache = {}


def clear_caches(*_args):
    _group_cache.clear()
    _link_cache.clear()
    _h2_cache.clear()


def linked_from(sock):
    """The node feeding an input socket (first link), or None.  Uses one map per node tree instead
    of NodeSocket.links, which scans every link of the tree on each call."""
    if not getattr(sock, "is_linked", False):
        return None
    tree = getattr(sock, "id_data", None)
    ptr = getattr(sock, "as_pointer", None)
    links = getattr(tree, "links", None)
    if links is None or not callable(ptr):
        return sock.links[0].from_node
    try:
        key = (tree.as_pointer(), len(tree.nodes), len(links))
    except (TypeError, AttributeError):
        return sock.links[0].from_node
    m = _link_cache.get(key)
    if m is None:
        if len(_link_cache) > 256:
            _link_cache.clear()
        m = {}
        for link in links:
            m.setdefault(link.to_socket.as_pointer(), link.from_node)
        _link_cache[key] = m
    node = m.get(ptr())
    return node if node is not None else sock.links[0].from_node


def foundry_group(material, kind, connected=True):
    """Cached _foundry_group (see there)."""
    if material is None or getattr(material, "node_tree", None) is None:
        return None
    ptr = getattr(material, "as_pointer", None)
    if not callable(ptr):
        return _foundry_group(material, kind, connected)
    tree = material.node_tree
    try:   # node/link counts: a cheap guard against edits made since the last depsgraph update
        key = (ptr(), kind, connected, len(tree.nodes), len(tree.links))
    except TypeError:
        return _foundry_group(material, kind, connected)
    hit = _group_cache.get(key)
    if hit is not None:
        name = hit[0]
        if name is None:
            return None
        node = material.node_tree.nodes.get(name)
        if node is not None:
            return node
    node = _foundry_group(material, kind, connected)
    if len(_group_cache) > 4096:
        _group_cache.clear()
    _group_cache[key] = (node.name if node is not None else None,)
    return node


def _foundry_group(material, kind, connected=True):
    """The Foundry shader node in a material: kind "water" (foundry_h3/foundry_reach.shader_water)
    or "terrain" (foundry_h3/foundry_reach.shader_terrain).  Only a node whose chain reaches the
    material output counts (connected=False: any node, for messages).  Blender's .001 suffixes are
    ignored; other groups with similar names (e.g. "... - cubemap reflector") are not matched.  A
    group that has the shader's texture inputs is used if no node has the exact name."""
    if material is None or getattr(material, "node_tree", None) is None:
        # (Material.use_nodes is always on since Blender 5.0 and reading it warns: don't touch it)
        return None
    probe = _PROBE[kind]
    nodes = live_nodes(material.node_tree) if connected else material.node_tree.nodes
    fallback = None
    for n in nodes:
        if n.type != "GROUP" or n.node_tree is None:
            continue
        name = re.sub(r"\.\d{3}$", "", n.node_tree.name.lower())
        m = _FOUNDRY_RE.match(name)
        if m and m.group(1) == kind:
            return n
        if fallback is None and any(i.name.lower().startswith(probe) for i in n.inputs):
            fallback = n
    return fallback


def unconnected_note(material, kind):
    """'' or why a material's Foundry node doesn't count (it isn't wired to the output)."""
    if material is None or foundry_group(material, kind) is not None:
        return ""
    if foundry_group(material, kind, connected=False) is not None:
        return "%s: its Foundry %s node isn't connected to the Material Output" % (material.name, kind)
    return ""


def linked_image(group, wants):
    """-> (image node, input name): first input of `group` accepted by wants(name) that is fed
    (through reroutes) by an Image Texture node with an image."""
    if group is None:
        return None, ""
    for i in group.inputs:
        if not wants(i.name) or not i.is_linked:
            continue
        src = i.links[0].from_node
        while src.type == "REROUTE" and src.inputs[0].is_linked:
            src = src.inputs[0].links[0].from_node
        if src.type == "TEX_IMAGE" and src.image:
            return src, i.name
    return None, ""


def is_blend_input(name):
    return name.lower().startswith("blend_map")


def _follow_vector_input(node, depth=0):
    """Return (uv_map_name or None, used_mapping) feeding an image node's Vector."""
    if node is None or depth > 8:
        return None, False
    sock = node.inputs.get("Vector") if node.type != "REROUTE" else node.inputs[0]
    if sock is None or not sock.is_linked:
        return None, False
    src = sock.links[0].from_node
    if src.type == "UVMAP":
        return (src.uv_map or None), False
    if src.type in {"MAPPING", "REROUTE", "VECT_TRANSFORM"}:
        uv, _ = _follow_vector_input(src, depth + 1)
        return uv, src.type == "MAPPING"
    return None, False


def find_blend_image(material):
    """The blend map plugged into the Foundry terrain node's blend_map input, or for a Halo 2 detail
    blend shader its base map (whose alpha is painted).
    -> (image, uv_map_name or None, note) or (None, None, reason)."""
    if material is None:
        return None, None, "no material"
    group = foundry_group(material, "terrain")
    if group is None:
        h2 = h2_blend(material)
        if h2 is not None:
            return h2_base_image(material, h2)
        return None, None, "no Foundry terrain shader node"
    node, _name = linked_image(group, is_blend_input)
    if node is None:
        return None, None, "nothing plugged into blend_map"
    uv, mapped = _follow_vector_input(node)
    note = "Mapping node ignored (painting uses raw UVs)" if mapped else ""
    return node.image, uv, note


# ----------------------------------------------------------------------------
# Halo 2 detail blend shaders
# ----------------------------------------------------------------------------
# H2 terrain shaders have no blend map.  They blend two or three tiling detail maps by the base
# map's alpha (shaders/shader_passes/texture_mapping/*detail_blend*, lightmap_tex_three_detail_blend):
#   two details:   detail = lerp(d1, d2, a)
#   three details: detail = lerp(lerp(a_map, b_map, sat(2a)), c_map, sat(2a - 1))
#   colour = 2 * base.rgb * detail
# so a layer is an alpha level: 0 / 255 for two maps, 0 / 128 / 255 for three.  Foundry imports
# these shaders as a group named after the template, with inputs "<parameter>.rgb" / ".a".

H2_THREE = ("detail_map_a", "detail_map_b", "detail_map_c")
H2_PAIRS = (("blend_detail_map_1", "blend_detail_map_2"), ("detail_map", "secondary_detail_map"))
H2_LEVELS = {2: (0, 255), 3: (0, 128, 255)}

# image name -> alpha levels, for every base map found through an H2 detail blend shader.  Painting
# looks the levels up here; a name also keeps configure_image() off the image's colour space.
h2_levels = {}


class H2Blend:
    """A Halo 2 detail blend shader node: which detail maps it blends and at what alpha levels."""

    def __init__(self, node, template, details):
        self.node_name = node.name
        self.template = template
        self.details = details                  # parameter names, in alpha order
        self.levels = H2_LEVELS[len(details)]


def _h2_template(tree):
    """The shader template a Foundry H2 group stands for ("tex_bump_three_detail_blend")."""
    get = getattr(tree, "get", None)
    raw = ""
    if callable(get):
        raw = get("h2_template_path") or get("foundry_h2_resource_name") or ""
    raw = str(raw or getattr(tree, "name", ""))
    name = raw.replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"\.shader_template$", "", name)
    name = re.sub(r"\s*\[.*\]$", "", name)          # "... [self illumination]" copies
    return re.sub(r"\.\d{3}$", "", name).lower()


def _input_params(node):
    out = set()
    for i in node.inputs:
        name = i.name
        for suffix in (".rgb", ".a", ".alpha"):
            if name.endswith(suffix):
                name = name[:-len(suffix)]
                break
        out.add(name)
    return out


def h2_details(template, params):
    """Detail map parameter names, in alpha order (0 first), or None if this isn't a detail blend."""
    if "base_map" not in params:
        return None
    if all(n in params for n in H2_THREE):
        return H2_THREE
    if all(n in params for n in H2_PAIRS[0]):
        return H2_PAIRS[0]
    # detail_map + secondary_detail_map are also in templates that overlay them (tex_bump,
    # tex_bump_detail_overlay): only the detail blend templates mix them by the base map's alpha
    if "detail_blend" in template and all(n in params for n in H2_PAIRS[1]):
        return H2_PAIRS[1]
    return None


_h2_cache = {}


def h2_blend(material):
    """The Halo 2 detail blend shader node in a material (it must reach the material output),
    or None.  Cached per material like foundry_group()."""
    tree = getattr(material, "node_tree", None) if material is not None else None
    if tree is None:
        return None
    ptr = getattr(material, "as_pointer", None)
    key = None
    if callable(ptr):
        try:
            key = (ptr(), len(tree.nodes), len(tree.links))
        except TypeError:
            key = None
    if key is not None and key in _h2_cache:
        hit = _h2_cache[key]
        if hit is None or tree.nodes.get(hit.node_name) is not None:
            return hit
    found = None
    for n in live_nodes(tree):
        if n.type != "GROUP" or n.node_tree is None:
            continue
        template = _h2_template(n.node_tree)
        details = h2_details(template, _input_params(n))
        if details is not None:
            found = H2Blend(n, template, details)
            break
    if key is not None:
        if len(_h2_cache) > 4096:
            _h2_cache.clear()
        _h2_cache[key] = found
    return found


def h2_node(material, h2):
    return material.node_tree.nodes.get(h2.node_name) if h2 is not None else None


def _image_upstream(sock, depth=6):
    """The Image Texture node feeding an input, through reroutes and Foundry's detail mip-fade
    wrappers ("Original Color")."""
    node = linked_from(sock) if getattr(sock, "is_linked", False) else None
    for _ in range(depth):
        if node is None:
            return None
        if node.type == "TEX_IMAGE":
            return node if node.image is not None else None
        if node.type == "REROUTE":
            nxt = node.inputs[0]
        elif node.type == "GROUP":
            get = getattr(node.node_tree, "get", None) if node.node_tree is not None else None
            if not (callable(get) and get("foundry_detail_mip_fade")):
                return None
            nxt = node.inputs.get("Original Color")
        else:
            return None
        node = linked_from(nxt) if nxt is not None and nxt.is_linked else None
    return None


def h2_param_image(material, h2, param):
    """The image node of one of the shader's bitmap parameters (base_map, detail_map_a, ...)."""
    group = h2_node(material, h2)
    if group is None:
        return None
    for suffix in (".a", ".rgb", ".alpha", ""):
        sock = group.inputs.get(param + suffix)
        if sock is not None and sock.is_linked:
            node = _image_upstream(sock)
            if node is not None:
                return node
    node = material.node_tree.nodes.get(param)        # Foundry names image nodes by parameter
    if node is not None and node.type == "TEX_IMAGE" and node.image is not None:
        return node
    return None


def h2_base_image(material, h2):
    """-> (image, uv_map_name or None, note) like find_blend_image, for the base map."""
    node = h2_param_image(material, h2, "base_map")
    if node is None:
        return None, None, "%s has no base map (its alpha picks the detail maps)" % h2.template
    h2_levels[node.image.name] = h2.levels
    uv, mapped = _follow_vector_input(node)
    note = "the base map is tiled; painting uses raw UVs" if mapped else ""
    return node.image, uv, note


def h2_default_base(image):
    """Is this the template's default base map (shaders\\default_bitmaps\\...gray_50_percent)?  It's
    shared by every shader that doesn't set a base map, so it isn't painted in place."""
    if image is None:
        return False
    get = getattr(image, "get", None)
    src = str(get("foundry_source_bitmap_path", "") or "") if callable(get) else ""
    text = (src + " " + image_abspath(image)).replace("/", "\\").lower()
    return "default_bitmaps\\" in text


def blend_levels(target):
    """Alpha levels when a target is a Halo 2 base map (paint its alpha toward a level), else None
    (a blend map: a layer is a channel)."""
    return h2_levels.get(getattr(target, "image_name", "")) if target is not None else None


# ----------------------------------------------------------------------------
# mesh ray-cast cache
# ----------------------------------------------------------------------------

class MeshCache:
    def __init__(self, obj, depsgraph):
        self.obj_name = obj.name
        oe = obj.evaluated_get(depsgraph)
        me = oe.to_mesh()
        try:
            me.calc_loop_triangles()
            nv = len(me.vertices)
            co = np.empty(nv * 3, dtype=np.float64)
            me.vertices.foreach_get("co", co)
            co = co.reshape(-1, 3)
            mw = np.array(obj.matrix_world, dtype=np.float64)
            self.co = co @ mw[:3, :3].T + mw[:3, 3]

            nt = len(me.loop_triangles)
            tv = np.empty(nt * 3, dtype=np.int32)
            tl = np.empty(nt * 3, dtype=np.int32)
            tp = np.empty(nt, dtype=np.int32)
            me.loop_triangles.foreach_get("vertices", tv)
            me.loop_triangles.foreach_get("loops", tl)
            me.loop_triangles.foreach_get("polygon_index", tp)
            self.tri_verts = tv.reshape(-1, 3)
            self.tri_loops = tl.reshape(-1, 3)

            pm = np.zeros(len(me.polygons), dtype=np.int32)
            if len(me.polygons):
                me.polygons.foreach_get("material_index", pm)
            self.tri_mat = pm[tp] if nt else np.zeros(0, np.int32)

            nl = len(me.loops)
            self.uvs = {}
            self.uv_order = [layer.name for layer in me.uv_layers]
            self.default_uv = None
            for layer in me.uv_layers:
                arr = np.empty(nl * 2, dtype=np.float64)
                layer.uv.foreach_get("vector", arr)
                self.uvs[layer.name] = arr.reshape(-1, 2)
                if layer.active_render:
                    self.default_uv = layer.name
            if self.default_uv is None and me.uv_layers:
                self.default_uv = me.uv_layers[0].name

            self.bvh = BVHTree.FromPolygons(self.co.tolist(), self.tri_verts.tolist(), all_triangles=True)
        finally:
            oe.to_mesh_clear()
        self.material_names = [s.material.name if s.material else None for s in obj.material_slots]

    def material(self, tri):
        if not self.material_names:
            return None
        idx = int(self.tri_mat[tri])
        idx = min(max(idx, 0), len(self.material_names) - 1)
        name = self.material_names[idx]
        return bpy.data.materials.get(name) if name else None


def build_caches(context):
    objs = [o for o in context.selected_objects if o.type == "MESH"]
    if not objs and context.active_object and context.active_object.type == "MESH":
        objs = [context.active_object]
    dg = context.evaluated_depsgraph_get()
    return [MeshCache(o, dg) for o in objs]


def raycast(caches, region, rv3d, coord):
    origin = view3d_utils.region_2d_to_origin_3d(region, rv3d, coord)
    direction = view3d_utils.region_2d_to_vector_3d(region, rv3d, coord)
    best = None
    for c in caches:
        loc, _n, idx, dist = c.bvh.ray_cast(origin, direction)
        if loc is not None and (best is None or dist < best[3]):
            best = (c, idx, loc, dist)
    return best


def uv_layer_name(cache, uv_name):
    """A material's UV spec -> the UV map's name on this mesh ('#3' = UV map by index)."""
    if uv_name and uv_name.startswith("#"):
        idx = int(uv_name[1:])
        return cache.uv_order[idx] if idx < len(cache.uv_order) else None
    return uv_name or cache.default_uv


def surface_frame(cache, tri, loc, uv_name, size, region, rv3d, with_world=False):
    """-> (texel centre (x, y), J) where J maps a texel offset to a screen-pixel offset.
    with_world=True adds W, the world offset per texel offset (3x2)."""
    name = uv_layer_name(cache, uv_name)
    if name is None:
        return None
    uvs = cache.uvs.get(name)
    if uvs is None:
        return None
    a, b, c = cache.co[cache.tri_verts[tri]]
    ua, ub, uc = uvs[cache.tri_loops[tri]]
    p = np.array(loc, dtype=np.float64)
    e = np.stack([b - a, c - a], axis=1)  # 3x2
    w, *_ = np.linalg.lstsq(e, p - a, rcond=None)
    uv = ua + w[0] * (ub - ua) + w[1] * (uc - ua)
    sz = np.array(size, dtype=np.float64)
    dt = np.stack([(ub - ua) * sz, (uc - ua) * sz], axis=1)  # 2x2 texel edges
    if abs(np.linalg.det(dt)) < 1e-12:
        return None
    wt = e @ np.linalg.inv(dt)  # world offset per texel offset (3x2)
    s0 = view3d_utils.location_3d_to_region_2d(region, rv3d, Vector(p))
    sx = view3d_utils.location_3d_to_region_2d(region, rv3d, Vector(p + wt[:, 0]))
    sy = view3d_utils.location_3d_to_region_2d(region, rv3d, Vector(p + wt[:, 1]))
    if s0 is None or sx is None or sy is None:
        return None
    j = np.array([[sx.x - s0.x, sy.x - s0.x], [sx.y - s0.y, sy.y - s0.y]])
    centre = (uv[0] * sz[0], uv[1] * sz[1])
    if with_world:
        return centre, j, wt
    return centre, j


def _tri_normal(cache, tri):
    a, b, c = cache.co[cache.tri_verts[tri]]
    n = np.cross(b - a, c - a)
    ln = np.linalg.norm(n)
    return n / ln if ln > 0 else None


def seam_dabs(caches, hit_cache, hit_tri, loc, radius, primary_target, primary_centre, tol_fn, target_for):
    """Where else one dab lands when it should paint across UV seams.

    Every triangle (of any painted mesh) within `radius` (world) of the brush centre `loc` is
    checked: the brush centre is carried into that triangle's UV space (its UV map extended past
    the triangle).  If that lands on the primary dab's spot in the same texture, the primary dab
    already covers it (same UV island, or UVs that continue across objects).  Otherwise the
    triangle is across a seam and gets its own dab there; one per spot (nearest triangle).
    Triangles facing away from the hit are skipped, so thin walls don't paint through.

    target_for(cache, tri) -> (target, uv_name) or None;  tol_fn(target) -> texels.
    -> [(cache, tri, nearest point (3,), target, uv_name, texel centre (2,))]
    """
    p = np.asarray(loc, dtype=np.float64)
    n0 = _tri_normal(hit_cache, hit_tri)
    found = []
    for c in caches:
        res = c.bvh.find_nearest_range(Vector(p), float(radius))
        if not res:
            continue
        idx = np.array([r[2] for r in res], dtype=np.int64)
        pts = np.array([tuple(r[0]) for r in res], dtype=np.float64)
        dist = np.array([r[3] for r in res], dtype=np.float64)
        tv = c.tri_verts[idx]
        A, B, C = c.co[tv[:, 0]], c.co[tv[:, 1]], c.co[tv[:, 2]]
        if n0 is not None:
            facing = np.cross(B - A, C - A) @ n0 > 0.0
            idx, pts, dist, A, B, C = idx[facing], pts[facing], dist[facing], A[facing], B[facing], C[facing]
        if idx.size == 0:
            continue
        mats = c.tri_mat[idx] if len(c.tri_mat) else np.zeros(idx.size, np.int32)
        for mi in np.unique(mats):
            sel = mats == mi
            tu = target_for(c, int(idx[sel][0]))
            if tu is None:
                continue
            target, uv_name = tu
            name = uv_layer_name(c, uv_name)
            uvs = c.uvs.get(name) if name else None
            if uvs is None:
                continue
            k_idx, k_pts, k_dist = idx[sel], pts[sel], dist[sel]
            kA, kB, kC = A[sel], B[sel], C[sel]
            luv = uvs[c.tri_loops[k_idx]]                      # (k, 3, 2)
            size = np.array([target.width, target.height], dtype=np.float64)
            E = np.stack([kB - kA, kC - kA], axis=2)           # (k, 3, 2) world edges
            DT = np.stack([(luv[:, 1] - luv[:, 0]) * size, (luv[:, 2] - luv[:, 0]) * size], axis=2)  # (k, 2, 2)
            G = np.einsum("kij,kil->kjl", E, E)
            ok = (np.abs(np.linalg.det(G)) > 1e-18) & (np.abs(np.linalg.det(DT)) > 1e-9)
            if not ok.any():
                continue
            k_idx, k_pts, k_dist, kA, E, DT, G, luv = (x[ok] for x in (k_idx, k_pts, k_dist, kA, E, DT, G, luv))
            w = np.linalg.solve(G, np.einsum("kij,ki->kj", E, k_pts - kA)[..., None])[..., 0]   # barycentric
            tex = luv[:, 0] * size + np.einsum("kij,kj->ki", DT, w)                            # texel at point
            WT = E @ np.linalg.inv(DT)                                                         # world per texel
            P = np.linalg.solve(np.einsum("kij,kil->kjl", WT, WT), np.transpose(WT, (0, 2, 1)))  # texel per world
            centre = tex + np.einsum("kij,kj->ki", P, p - k_pts)
            for i in range(k_idx.size):
                found.append((k_dist[i], c, int(k_idx[i]), k_pts[i], target, uv_name, centre[i]))
    found.sort(key=lambda f: f[0])
    kept = []
    pc = np.asarray(primary_centre, dtype=np.float64)

    def apart(a, b, target):  # texel distance; footprints wrap at the texture edges, so does this
        size = np.array([target.width, target.height], dtype=np.float64)
        d = a - b
        d -= size * np.round(d / size)
        return float(np.hypot(*d))

    for _d, c, tri, pt, target, uv_name, centre in found:
        tol = tol_fn(target)
        if target is primary_target and apart(centre, pc, target) < tol:
            continue  # continuous with the primary dab: already painted
        if any(t is target and apart(centre, kc, target) < tol for _c, _t, _p, t, _u, kc in kept):
            continue  # same spot as a dab we already have
        kept.append((c, tri, pt, target, uv_name, centre))
    return kept


# ----------------------------------------------------------------------------
# brushes
# ----------------------------------------------------------------------------

def is_brush_image(image):
    return bool(image.get("hbp_brush", False))


def brush_mask(image, channel_mode, invert):
    key = (image.name, image.size[0], image.size[1], channel_mode, invert)
    m = _brush_cache.get(key)
    if m is None:
        w, h = image.size
        if w == 0 or h == 0:
            return None
        px = np.empty(w * h * 4, dtype=np.float32)
        image.pixels.foreach_get(px)
        m = core.brush_mask_from_rgba(px.reshape(h, w, 4), channel_mode, invert)
        _brush_cache[key] = m
    return m


def clear_brush_cache():
    _brush_cache.clear()


FALLOFF_GROUP = "HBP Brush Falloff"


def falloff_curve_node():
    """The Float Curve node holding the custom falloff curve, or None."""
    ng = bpy.data.node_groups.get(FALLOFF_GROUP)
    if ng is None:
        return None
    for n in ng.nodes:
        if n.bl_idname == "ShaderNodeFloatCurve":
            return n
    return None


def ensure_falloff_curve():
    """Create the custom falloff curve storage (call from an operator or update callback)."""
    node = falloff_curve_node()
    if node is not None:
        return node
    ng = bpy.data.node_groups.get(FALLOFF_GROUP) or bpy.data.node_groups.new(FALLOFF_GROUP, "ShaderNodeTree")
    ng.use_fake_user = True
    node = ng.nodes.new("ShaderNodeFloatCurve")
    curve = node.mapping.curves[0]
    # start from a smooth-ish S curve: rim (left) = 0, centre (right) = 1
    curve.points[0].location = (0.0, 0.0)
    curve.points[-1].location = (1.0, 1.0)
    curve.points.new(0.5, 0.5)
    for pt in curve.points:
        pt.handle_type = "AUTO"
    node.mapping.update()
    return node


def falloff_lut(samples=256):
    node = falloff_curve_node()
    if node is None:
        return None
    mapping = node.mapping
    mapping.initialize()
    curve = mapping.curves[0]
    return np.array([mapping.evaluate(curve, i / (samples - 1)) for i in range(samples)], dtype=np.float64)


def make_value_fn(settings):
    kind = settings.falloff
    hard = settings.hardness
    lut = falloff_lut() if kind == "CUSTOM" else None
    if settings.brush_shape == "IMAGE" and settings.brush_image is not None:
        m = brush_mask(settings.brush_image, settings.brush_channel, settings.brush_invert)
        if m is not None:
            h, w = m.shape
            if w >= h:
                ax, ay = 1.0, w / h
            else:
                ax, ay = h / w, 1.0
            if kind == "CONSTANT":
                return lambda bx, by: core.image_value(m, bx * ax, by * ay)
            return lambda bx, by: core.image_value(m, bx * ax, by * ay) * core.falloff(
                np.sqrt(bx * bx + by * by), kind, hard, lut)
    return lambda bx, by: core.circle_value(bx, by, hard, kind, lut)


def brush_matrix(settings, j, radius_px, radius_tex, angle):
    rot = core.rotation(-angle)
    if settings.size_mode == "VIEW":
        return rot @ j / max(radius_px, 0.5)
    return rot / max(radius_tex, 0.5)


def screen_radius(settings, j, radius_px, radius_tex):
    if settings.size_mode == "VIEW" or j is None:
        return radius_px
    return radius_tex * math.sqrt(abs(np.linalg.det(j)))


# ----------------------------------------------------------------------------
# per-texture revert, rename and move
# ----------------------------------------------------------------------------

def _forget_names(names):
    """Drop images from the undo / redo order (their history goes with them)."""
    for order in (undo_order, redo_order):
        keep = []
        for entry in order:
            rest = [n for n in entry if n not in names]
            if rest:
                keep.append(rest)
        order[:] = keep


def revert_targets(names):
    """Throw away unsaved changes for these images and re-read them from disk. -> errors."""
    names = set(names)
    errors = []
    reload = []
    for n in names:
        t = targets.pop(n, None)
        release_display(n)
        if t is not None and t.image is not None:
            reload.append((t.image, t.kind))
    _forget_names(names)
    for img, kind in reload:
        try:
            get_target(img, kind)
        except Exception as ex:  # noqa: BLE001
            errors.append("%s: %s" % (img.name, ex))
    redraw_views()
    return errors


def _rename_key(old, new):
    if old == new:
        return
    if old in h2_levels:
        h2_levels[new] = h2_levels.pop(old)
    t = targets.pop(old, None)
    release_display(old)
    if t is not None:
        t.image_name = new
        targets[new] = t
    for order in (undo_order, redo_order):
        for entry in order:
            entry[:] = [new if n == old else n for n in entry]


def relocate_image(image, new_path, keep_original=False, overwrite=False):
    """Rename / move a texture's file on disk and point the image at it.

    Unsaved paint stays in the painter and is shown again; a file that doesn't
    exist yet just gets its future path.  The image keeps the new file name.
    -> (ok, message)
    """
    new_path = os.path.normpath(bpy.path.abspath(new_path))
    old_path = image_abspath(image)
    stem, ext = os.path.splitext(new_path)
    if ext.lower() not in TIFF_EXTS:
        new_path = stem + (os.path.splitext(old_path)[1] if os.path.splitext(old_path)[1].lower() in TIFF_EXTS
                           else ".tif")
    if old_path and os.path.normcase(old_path) == os.path.normcase(new_path):
        return True, ""
    if os.path.exists(new_path) and not overwrite:
        return False, "%s already exists" % new_path
    folder = os.path.dirname(new_path)
    try:
        os.makedirs(folder, exist_ok=True)
        if old_path and os.path.isfile(old_path) and keep_original:
            shutil.copy2(old_path, new_path)
        elif old_path and os.path.isfile(old_path):
            if os.path.exists(new_path):
                os.replace(old_path, new_path)
            else:
                shutil.move(old_path, new_path)
            ob = os.path.splitext(old_path)[0] + "_original_backup" + os.path.splitext(old_path)[1]
            if os.path.isfile(ob):  # keep the backup next to its texture
                nb = os.path.splitext(new_path)[0] + "_original_backup" + os.path.splitext(new_path)[1]
                if not os.path.exists(nb):
                    shutil.move(ob, nb)
    except OSError as ex:
        return False, "Couldn't move %s: %s" % (os.path.basename(old_path or image.name), ex)
    was_relative = image.filepath.startswith("//")
    old_name = image.name
    t = targets.get(old_name)
    try:
        image.filepath = bpy.path.relpath(new_path) if (was_relative and bpy.data.filepath) else new_path
    except ValueError:  # different drive than the .blend
        image.filepath = new_path
    image.name = os.path.basename(new_path)
    _rename_key(old_name, image.name)
    if t is not None:
        t.filepath = new_path
        configure_image(image, t.kind)
        t.push(force=True)  # Blender may have reloaded the file; show the painter's buffer again
    redraw_views()
    return True, "%s -> %s" % (os.path.basename(old_path or old_name), new_path)
