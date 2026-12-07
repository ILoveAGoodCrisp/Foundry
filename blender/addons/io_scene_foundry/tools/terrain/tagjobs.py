"""Shader tag writing with the bitmap imports done in the background.

New TIFFs need a .bitmap tag before Foundry can write a shader that points at them, and each Tool
import takes a second or two.  Run one after another on Blender's thread that froze the UI for
~1.5 s per texture.  Instead, Foundry's own export_bitmap prepares each tag on the main thread (it
records the work in our batch object instead of running Tool), the Tool runs happen in parallel on
worker threads (Foundry's prepare_tool runners are made for that; its shader farm does the same),
and a timer checks on them, then writes the shader tag on the main thread when they're done.
"""

import os
import time
from concurrent.futures import ThreadPoolExecutor

import bpy

from ..texture_paint import prefs, session, toolrun

status = ""
status_error = False
_job = None
POLL = 0.25


def busy():
    return _job is not None


class _Batch:
    """Stands in for Foundry's BitmapImportBatch: export_bitmap(import_batch=...) creates the tag and
    calls add() instead of running Tool itself."""

    def __init__(self, game):
        self.game = game
        self.entries = []          # (image name, tags-relative .bitmap path)

    def add(self, image, bitmap_path):
        self.entries.append((image.name, str(bitmap_path)))


def _fm(name):
    return prefs._foundry_pkg_module(name)


def _set_status(text, error=False):
    global status, status_error
    status, status_error = text, error
    try:
        session.redraw_views()
    except Exception:  # noqa: BLE001
        pass


def prepare_bitmaps(context, images, errors):
    """Main thread: get a .bitmap tag ready for every data-folder TIFF that has none.
    -> [(image name, absolute tag path, Tool runner)]"""
    from . import terrain_mat as tm
    eb, u, bu = _fm("tools.export_bitmaps"), _fm("utils"), _fm("bitmap_usage")
    if eb is None or u is None or bu is None or not hasattr(u, "prepare_tool"):
        return []
    game = u.get_game()
    k = prefs.kit(context)
    batch = _Batch(game)
    owners = {}                    # batch entry image name (maybe a proxy) -> real image name
    seen = set()
    for img in images:
        if img is None or img.name in seen:
            continue
        seen.add(img.name)
        tag = tm.bitmap_tag_for(context, img)
        if not tag or os.path.isfile(tag):
            continue
        path = session.image_abspath(img)
        proxy = None
        try:
            src = img
            if img.packed_file is not None and os.path.isfile(path):
                # Pixels we uploaded for display make Blender treat the image as packed, and Foundry
                # would then re-save it under <asset>/bitmaps.  The TIFF on disk is current: use a
                # plain copy loaded from it.
                proxy = bpy.data.images.load(path, check_existing=False)
                proxy.colorspace_settings.name = img.colorspace_settings.name
                proxy.alpha_mode = img.alpha_mode
                tm._copy_nwo(img, proxy)
                src = proxy
            n_before = len(batch.entries)
            with u.ExportManager():
                eb.export_bitmap(src, None, import_batch=batch)
            if len(batch.entries) > n_before:
                owners[batch.entries[-1][0]] = img.name
            if proxy is not None and getattr(proxy.nwo, "filepath", ""):
                img.nwo.filepath = proxy.nwo.filepath
        except Exception as ex:  # noqa: BLE001
            errors.append("%s: couldn't prepare its bitmap tag: %s" % (img.name, ex))
        finally:
            if proxy is not None:
                try:
                    bpy.data.images.remove(proxy)
                except Exception:  # noqa: BLE001
                    pass
    jobs = []
    for name, rel in batch.entries:
        no_ext = os.path.splitext(rel)[0]
        try:
            runner = u.prepare_tool(bu.bitmap_import_command(no_ext, game), False, True)
        except Exception as ex:  # noqa: BLE001
            errors.append("%s: %s" % (name, ex))
            continue
        jobs.append((owners.get(name, name), os.path.join(k.tags, rel), runner))
    return jobs


def write_shader(context, mat, rel, notes, errors):
    """Main thread: Foundry writes the .shader_terrain from the material's nodes."""
    u, sb = _fm("utils"), _fm("tools.shader_builder")
    if u is None or sb is None:
        errors.append("Foundry's shader writer isn't available")
        return False
    try:
        mat.nwo.uses_blender_nodes = True
        mat.nwo.shader_path = rel
        with u.ExportManager():
            sb.build_shader(mat, bool(u.is_corinth(context)),
                            report=lambda t, m: errors.append(m) if "ERROR" in t else notes.append(m))
        return True
    except Exception as ex:  # noqa: BLE001
        errors.append("Foundry couldn't write the shader tag: %s" % ex)
        return False


def start(context, mat, rel, images):
    """Import missing bitmaps in the background, then write mat's shader tag.  -> message for the
    operator's report (the rest shows in the panel as it happens)."""
    global _job
    if _job is not None:
        return "", "Bitmaps for %s are still importing; try again when that's done" % _job["material"]
    errors = []
    jobs = prepare_bitmaps(context, images, errors)
    if not jobs:
        notes = []
        ok = write_shader(context, mat, rel, notes, errors)
        _finish_status(mat.name, rel, 0, ok, errors)
        return ("Wrote %s" % rel if ok else ""), "; ".join(errors)
    workers = max(1, min(len(jobs), 8, (os.cpu_count() or 2) // 2))
    pool = ThreadPoolExecutor(max_workers=workers)
    futures = [(name, tag, pool.submit(runner)) for name, tag, runner in jobs]
    _job = {"material": mat.name, "rel": rel, "futures": futures, "pool": pool, "errors": errors,
            "t0": time.monotonic()}
    _set_status("%s: importing %d bitmap(s) with Tool (0 done)" % (mat.name, len(futures)))
    if not bpy.app.timers.is_registered(_tick):
        bpy.app.timers.register(_tick, first_interval=POLL)
    return ("Importing %d new bitmap(s) with Tool in the background; %s is written when they finish"
            % (len(futures), os.path.basename(rel))), "; ".join(errors)


def _tick():
    global _job
    job = _job
    if job is None:
        return None
    futures = job["futures"]
    done = sum(1 for _n, _t, f in futures if f.done())
    if done < len(futures):
        _set_status("%s: importing %d bitmap(s) with Tool (%d done)" % (job["material"], len(futures), done))
        return POLL
    _job = None
    job["pool"].shutdown(wait=False)
    errors = job["errors"]
    eb = _fm("tools.export_bitmaps")
    made = 0
    for name, tag, f in futures:
        ex = f.exception()
        if ex is not None:
            errors.append("%s: Tool failed: %s" % (name, ex))
        elif not os.path.isfile(tag):
            errors.append("Tool didn't create %s" % os.path.basename(tag))
        else:
            img = bpy.data.images.get(name)
            if eb is not None and hasattr(eb, "validate_bitmap_export") and img is not None:
                try:
                    eb.validate_bitmap_export(img, tag)
                except Exception as vex:  # noqa: BLE001
                    errors.append("%s: %s" % (name, vex))
                    continue
            made += 1
    mat = bpy.data.materials.get(job["material"])
    ok = False
    if mat is None:
        errors.append("%s was deleted before its bitmaps finished; no shader tag written" % job["material"])
    else:
        ok = write_shader(bpy.context, mat, job["rel"], [], errors)
    _finish_status(job["material"], job["rel"], made, ok, errors, time.monotonic() - job["t0"])
    return None


def _finish_status(mat_name, rel, made, ok, errors, secs=None):
    extra = " (%d bitmap(s) imported%s)" % (made, ", %.1fs" % secs if secs else "") if made else ""
    if ok and not errors:
        _set_status("%s: wrote %s%s" % (mat_name, os.path.basename(rel), extra))
    elif ok:
        _set_status("%s: wrote %s with %d problem(s) (see Text '%s')" % (
            mat_name, os.path.basename(rel), len(errors), toolrun.LOG_TEXT), error=True)
    else:
        _set_status("%s: shader tag not written (see Text '%s')" % (mat_name, toolrun.LOG_TEXT), error=True)
    if errors:
        try:
            toolrun._write_log(["Shader tag for %s" % mat_name] + ["  " + e for e in errors])
        except Exception:  # noqa: BLE001
            pass


def draw_status(layout):
    if status:
        layout.label(text=status, icon="ERROR" if status_error else ("SORTTIME" if busy() else "CHECKMARK"))


def stop():
    """Add-on unregister / file load: stop polling (running Tool processes finish on their own)."""
    global _job
    if bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)
    if _job is not None:
        _job["pool"].shutdown(wait=False)
        _job = None
