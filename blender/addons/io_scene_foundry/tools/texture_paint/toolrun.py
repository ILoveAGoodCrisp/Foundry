"""Run Foundry's Tool imports in the background without freezing Blender.

Jobs are Tool runners from Foundry (utils.prepare_tool): they run on worker threads, and when one
finishes its check runs back on the main thread."""

import os
import time
from concurrent.futures import ThreadPoolExecutor

LOG_TEXT = "HBP Tool Log"
LOG_LINES = 200

status = ""        # one-line status for the panel
status_error = False


def data_relative(file_path, data_dir, pathmod=os.path):
    """Path of file_path relative to the editing kit's data folder, using backslashes.

    Returns None when the file is not inside that data folder.
    e.g.  C:/H3EK/data/levels/x/bitmaps/x_blend.tif -> levels\\x\\bitmaps\\x_blend.tif
    """
    if not file_path or not data_dir:
        return None
    data = pathmod.normpath(data_dir)
    f = pathmod.normpath(file_path)
    try:
        rel = pathmod.relpath(pathmod.normcase(f), pathmod.normcase(data))
    except ValueError:  # different drive on Windows
        return None
    if rel == "." or rel.startswith(".."):
        return None
    # relpath of the normcased strings lowercases on Windows; keep the user's casing
    tail = f[len(f) - len(rel):]
    rel = tail if pathmod.normcase(tail) == pathmod.normcase(rel) else rel
    return rel.replace("/", "\\")


_jobs = []          # running: dicts with label, future, on_done, start
_pool = None
_done = 0
_failed = 0
POLL = 0.25


def busy():
    return bool(_jobs)


def enqueue_runner(label, runner, on_done=None):
    """Run a prepared Tool runner on a worker thread.  on_done(exception or None) runs on the main
    thread afterwards and returns '' or an error message."""
    global _pool, status, status_error
    import bpy
    if _pool is None:
        _pool = ThreadPoolExecutor(max_workers=max(1, min(4, (os.cpu_count() or 2) // 2)))
    _jobs.append({"label": label, "future": _pool.submit(runner), "on_done": on_done, "start": time.time()})
    status, status_error = "Tool importing %s ..." % ", ".join(j["label"] for j in _jobs[:3]), False
    if not bpy.app.timers.is_registered(_tick):
        bpy.app.timers.register(_tick, first_interval=0.1)


def stop_timer():
    import bpy
    if bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)


_RED, _YELLOW, _RESET = "\033[91m", "\033[93m", "\033[0m"


def foundry_output():
    """True when Foundry's Output window is capturing Blender's console (it swaps sys.stdout)."""
    import sys
    return bool(getattr(sys.stdout, "_foundry_output_proxy", False))


def log_target():
    """Where _write_log's lines end up, for status messages."""
    return "Foundry Output" if foundry_output() else "Text '%s'" % LOG_TEXT


def _write_log(lines, level="info"):
    """Log to Foundry's Output window (red for errors, yellow for warnings), or to a Blender Text
    when Foundry's output capture isn't running."""
    if foundry_output():
        color = {"error": _RED, "warning": _YELLOW}.get(level, "")
        for line in lines:
            print(color + line + _RESET if color else line)
        return
    import bpy
    txt = bpy.data.texts.get(LOG_TEXT) or bpy.data.texts.new(LOG_TEXT)
    txt.write("\n".join(lines) + "\n\n")
    if len(txt.lines) > LOG_LINES + 50:      # keep the log to its last LOG_LINES lines
        keep = [ln.body for ln in txt.lines][-LOG_LINES:]
        txt.from_string("\n".join(keep))


def _redraw():
    import bpy
    wm = bpy.context.window_manager
    for win in wm.windows:
        for a in win.screen.areas:
            if a.type in {"VIEW_3D", "PROPERTIES"}:   # sidebar and Foundry's Object tab show the status
                a.tag_redraw()


def _tick():
    global status, status_error, _done, _failed
    finished = [j for j in _jobs if j["future"].done()]
    for j in finished:
        _jobs.remove(j)
        ex = j["future"].exception()
        msg = ""
        if j["on_done"] is not None:
            try:
                msg = j["on_done"](ex) or ""
            except Exception as cex:  # noqa: BLE001
                msg = str(cex)
        elif ex is not None:
            msg = str(ex)
        line = "%s: %s (%.1fs)" % (j["label"], msg or "imported", time.time() - j["start"])
        _write_log(["Tool import: " + line], "error" if msg else "info")
        if msg:
            _failed += 1
            status, status_error = "Tool had a problem importing %s (see %s)" % (j["label"], log_target()), True
        else:
            _done += 1
            if not status_error:
                status = "Imported %s" % j["label"]
    if _jobs:
        if not status_error:
            status = "Tool importing %s ..." % ", ".join(j["label"] for j in _jobs[:3])
        if finished:
            _redraw()
        return POLL
    _done = _failed = 0
    _redraw()
    return None
