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
    started = set()      # Halo 1/2 Tool imports a whole folder: run it once per folder
    for name, rel in batch.entries:
        no_ext = os.path.splitext(rel)[0]
        command = bu.bitmap_import_command(no_ext, game)
        key = tuple(str(c) for c in command)
        if key in started:
            runner = _no_op
        else:
            try:
                runner = u.prepare_tool(command, False, True)
            except Exception as ex:  # noqa: BLE001
                errors.append("%s: %s" % (name, ex))
                continue
            started.add(key)
        jobs.append((owners.get(name, name), os.path.join(k.tags, rel), runner))
    return jobs


def _no_op():
    """Stands in for a Tool run another job already covers (its folder's import); its tag is
    checked with the rest once every run has finished."""
    return None


def write_shader(context, mat, rel, notes, errors, warnings):
    """Main thread: Foundry writes the .shader_terrain from the material's nodes."""
    u, sb = _fm("utils"), _fm("tools.shader_builder")
    if u is None or sb is None:
        errors.append("Foundry's shader writer isn't available")
        return False
    try:
        mat.nwo.uses_blender_nodes = True
        mat.nwo.shader_path = rel
        corinth = bool(u.is_corinth(context))
        with u.ExportManager():
            sb.build_shader(mat, corinth,
                            report=lambda t, m: (errors if "ERROR" in t else
                                                 warnings if "WARNING" in t else notes).append(m))
        game = u.get_game() if hasattr(u, "get_game") else ""
        if game == "halo2":
            h2_drop_unset_bitmaps(rel, notes, warnings)
        elif not corinth and game != "halo1":
            prune_parameters(rel, notes, errors, warnings)
        return True
    except Exception as ex:  # noqa: BLE001
        errors.append("Foundry couldn't write the shader tag: %s" % ex)
        return False


# Engine constant c_render_method::k_maximum_parameters (64 in Halo 3, ODST, Reach and Halo 4). Tool, Sapien
# and the game reject a shader whose parameter block is larger, so it can't be raised from the tag side.
MAX_PARAMETERS = 64


def _template_names(api, path):
    """Every string id in a compiled render_method_template. The template only lists the parameters
    its shader code reads, so this is a superset of what the shader needs and never too small."""
    names = set()

    def walk(struct, depth=0):
        if struct is None or depth > 16:
            return
        for field in struct.fields():
            kind = field.type_name
            if kind == "string id":
                if field.value:
                    names.add(str(field.value))
            elif kind == "struct":
                walk(field.as_struct(), depth + 1)
            elif kind in ("block", "array"):
                rows = field.as_block() if kind == "block" else field.as_array()
                for row in rows if rows is not None else ():
                    walk(row, depth + 1)

    walk(api.TagFile.read(str(path)).root())
    return names


def _render_method(root):
    """render_method is a struct in Reach shader tags and a one-row block in some older layouts."""
    field = root.field("render_method")
    struct = field.as_struct()
    if struct is not None:
        return struct
    block = field.as_block()
    return block[0]


def _locked(ex):
    """The tag is open in another program (Windows sharing violation, os error 32)."""
    return getattr(ex, "winerror", None) == 32 or "os error 32" in str(ex)


def _prune_once(sc, rel, notes, errors, warnings):
    name = os.path.basename(rel)
    with sc.ShaderTag(path=rel) as shader:
        template = shader._template_path(from_options=True)
        params = _render_method(shader.tag.root()).field("parameters").as_block()
        count = len(params)
        if template is None or not template.is_file():
            if count > MAX_PARAMETERS:
                errors.append("%s has %d parameters (the engine allows %d) and its template isn't built, "
                              "so unused ones couldn't be found" % (name, count, MAX_PARAMETERS))
            else:
                warnings.append("%s's template isn't built yet, so unused parameters weren't checked" % name)
            return count
        used = _template_names(shader.api, template)
        if not used:
            warnings.append("Couldn't read parameter names from %s, so unused parameters weren't checked"
                            % template.name)
            return count
        drop = [i for i, row in enumerate(params)
                if str(row.field("parameter name").value or "") not in used]
        for i in reversed(drop):
            params.delete(i)
        if drop:
            shader.tag_has_changes = True
            notes.append("Removed %d parameter(s) render method template %s doesn't use" % (len(drop), template.stem))
        count = len(params)
    return count


def prune_parameters(rel, notes, errors, warnings):
    """Main thread, after Foundry writes the shader: drop parameters its template doesn't read.

    Foundry edits an existing tag in place and keeps parameters left from earlier saves or other
    option sets, so a tag can pass the engine's 64 limit and Sapien then skips the shader. Only
    names the compiled template never mentions are removed, so nothing that renders is lost.
    A tag another program has open (the Tag Editor, say) is retried briefly.
    """
    sc = _fm("tags.shader_converter")
    if sc is None:
        warnings.append("Foundry's shader reader isn't available, so unused parameters weren't checked")
        return
    name = os.path.basename(rel)
    for attempt in range(5):
        try:
            count = _prune_once(sc, rel, notes, errors, warnings)
            break
        except Exception as ex:  # noqa: BLE001
            if _locked(ex) and attempt < 4:
                time.sleep(0.25)
                continue
            if _locked(ex):
                warnings.append("Couldn't check %s's parameters: another program (Tag Editor?) has it open. "
                                "Save again once it's closed" % name)
            else:
                warnings.append("Couldn't check %s's parameters: %s" % (name, ex))
            return
    if count > MAX_PARAMETERS:
        errors.append("%s still has %d parameters; the engine allows %d, so Sapien will skip it"
                      % (name, count, MAX_PARAMETERS))


def h2_drop_unset_bitmaps(rel, notes, warnings):
    """Halo 2: Foundry's writer adds a row for every bitmap parameter of the template, with no bitmap
    where the material has no texture for it.  Shipped shaders store only the parameters they set,
    and an empty row is left to chance, so drop those rows: the template's default bitmap applies."""
    sh = _fm("tags.shader")
    if sh is None or not hasattr(sh, "EmptyShaderTag"):
        return
    try:
        with sh.EmptyShaderTag(path=rel) as tag:
            block = tag.tag.root().field("parameters").as_block()
            drop = []
            for i, row in enumerate(block):
                try:
                    kind = row.field("type").options().current_name
                except Exception:  # noqa: BLE001
                    kind = ""
                if kind == "bitmap" and tag.reference(row, "bitmap") is None:
                    drop.append(i)
            for i in reversed(drop):
                block.delete(i)
            if drop:
                tag.tag_has_changes = True
                notes.append("left %d unset bitmap parameter(s) to the template's defaults" % len(drop))
    except Exception as ex:  # noqa: BLE001
        warnings.append("Couldn't tidy %s's unset bitmap parameters: %s" % (os.path.basename(rel), ex))


def start(context, mat, rel, images):
    """Import missing bitmaps in the background, then write mat's shader tag.  -> message for the
    operator's report (the rest shows in the panel as it happens)."""
    global _job
    if _job is not None:
        return "", "Bitmaps for %s are still importing; try again when that's done" % _job["material"]
    errors = []
    jobs = prepare_bitmaps(context, images, errors)
    if not jobs:
        notes, warnings = [], []
        ok = write_shader(context, mat, rel, notes, errors, warnings)
        _finish_status(mat.name, rel, 0, ok, errors, notes=notes, warnings=warnings)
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
    notes, warnings = [], []
    mat = bpy.data.materials.get(job["material"])
    ok = False
    if mat is None:
        errors.append("%s was deleted before its bitmaps finished; no shader tag written" % job["material"])
    else:
        ok = write_shader(bpy.context, mat, job["rel"], notes, errors, warnings)
    _finish_status(job["material"], job["rel"], made, ok, errors, time.monotonic() - job["t0"], notes, warnings)
    return None


def _finish_status(mat_name, rel, made, ok, errors, secs=None, notes=(), warnings=()):
    extra = " (%d bitmap(s) imported%s)" % (made, ", %.1fs" % secs if secs else "") if made else ""
    tag = os.path.basename(rel)
    if not ok:
        _set_status("%s: shader tag not written (see %s)" % (mat_name, toolrun.log_target()), error=True)
    elif errors:
        _set_status("%s: wrote %s with %d problem(s) (see %s)" % (
            mat_name, tag, len(errors), toolrun.log_target()), error=True)
    elif warnings:
        _set_status("%s: wrote %s with %d warning(s) (see %s)" % (
            mat_name, tag, len(warnings), toolrun.log_target()))
    else:
        _set_status("%s: wrote %s%s" % (mat_name, tag, extra))
    try:
        if notes:
            toolrun._write_log(["Shader tag for %s: %s" % (mat_name, n) for n in notes])
        if warnings:
            toolrun._write_log(["Shader tag for %s: warning: %s" % (mat_name, w) for w in warnings], "warning")
        if errors:
            toolrun._write_log(["Shader tag for %s %s:" % (mat_name, "failed" if not ok else "has problems")]
                               + ["  " + e for e in errors], "error")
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
