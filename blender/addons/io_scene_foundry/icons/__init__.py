from pathlib import Path

import bpy
from bpy.app.handlers import persistent
from bpy.utils import previews

icons_dir = Path(__file__).parent.resolve()
icons_light_dir = icons_dir.parent / "icons_light"
preview_collections = {}
foundry_icons = None
icons_active = False
_active_icons_dir = None
_warned_messages = set()
_loading_file = False
_reload_pending = False
_retry_remaining = 0
_MAX_RETRIES = 5


def _warn_once(message):
    if message in _warned_messages:
        return
    _warned_messages.add(message)
    print(f"[Foundry Icons] {message}")


def _theme_icons_dir():
    try:
        addon = bpy.context.preferences.addons.get(__package__.rpartition('.')[0])
        theme = getattr(addon.preferences, 'icon_theme', 'AUTO') if addon else 'AUTO'
        if theme == 'DARK':
            return icons_dir
        if theme == 'LIGHT':
            return icons_light_dir if icons_light_dir.is_dir() else icons_dir
    except AttributeError:
        pass
    try:
        color = bpy.context.preferences.themes[0].user_interface.wcol_regular.inner
        brightness = 0.2126 * color[0] + 0.7152 * color[1] + 0.0722 * color[2]
        if brightness >= 0.5 and icons_light_dir.is_dir():
            return icons_light_dir
    except (AttributeError, IndexError, TypeError):
        pass
    return icons_dir


def _builtin_icon_path(icon_name):
    directory = _active_icons_dir or _theme_icons_dir()
    themed_path = directory / f"{icon_name}.png"
    if themed_path.is_file():
        return themed_path
    return icons_dir / f"{icon_name}.png"


def _is_collection_valid(collection):
    if collection is None:
        return False
    try:
        # Accessing len on stale preview collections raises in some Blender states.
        len(collection)
        return True
    except Exception:
        return False


def _preview_icon_id(collection, key):
    if collection is None:
        return 0
    try:
        if key not in collection:
            return 0
        preview = collection[key]
        # An icon ID only identifies the preview; it does not mean its deferred
        # image load succeeded. Reading icon_size also completes that load before
        # handing the icon to the UI, instead of relying on a background job that
        # can be cancelled when another blend is opened.
        width, height = preview.icon_size
        if width <= 0 or height <= 0:
            return 0
        width, height = preview.image_size
        if width <= 0 or height <= 0:
            return 0
        icon_id = int(preview.icon_id or 0)
        return icon_id if icon_id > 0 else 0
    except Exception:
        return 0


def _remove_collection():
    global foundry_icons, icons_active
    if foundry_icons is not None:
        try:
            previews.remove(foundry_icons)
        except Exception:
            pass
    foundry_icons = None
    icons_active = False
    preview_collections.pop("foundry", None)


def _ensure_collection(recreate=False):
    global foundry_icons, icons_active
    if bpy.app.background or _loading_file or _reload_pending:
        return None

    if recreate:
        _remove_collection()

    if _is_collection_valid(foundry_icons):
        return foundry_icons

    _remove_collection()
    try:
        foundry_icons = previews.new()
        preview_collections["foundry"] = foundry_icons
        icons_active = True
        return foundry_icons
    except Exception as ex:
        foundry_icons = None
        icons_active = False
        _warn_once(f"Failed to create icon preview collection: {ex}")
        return None


def _load_icon_into_collection(icon_id, icon_path):
    collection = _ensure_collection()
    if collection is None:
        return 0

    if not icon_path.exists():
        return 0

    key = str(icon_id)
    image_path = str(icon_path)
    existing_id = _preview_icon_id(collection, key)
    if existing_id:
        return existing_id

    # Blender rejects duplicate keys even when force_reload is True.
    if key in collection:
        try:
            del collection[key]
        except Exception as ex:
            _warn_once(f"Failed to release icon '{key}': {ex}")
            return 0

    try:
        collection.load(key, image_path, "IMAGE", force_reload=True)
        loaded_id = _preview_icon_id(collection, key)
        if loaded_id > 0:
            return loaded_id
    except Exception as ex:
        _warn_once(f"Failed to load icon '{key}' from '{icon_path.name}': {ex}")
        return 0

    _warn_once(f"Failed to load icon '{key}' from '{icon_path.name}': preview has no usable pixels or icon ID")
    return 0


def _load_builtin_icon(icon_name):
    return _load_icon_into_collection(icon_name, _builtin_icon_path(icon_name))


def load_all_icons(force_reload=False):
    """Load and validate the UI previews, returning whether all icons are ready."""
    global _active_icons_dir, _reload_pending, _retry_remaining
    if bpy.app.background or _loading_file:
        return False

    if force_reload:
        _reload_pending = False
        _retry_remaining = _MAX_RETRIES

    directory = _theme_icons_dir()
    recreate = force_reload or directory != _active_icons_dir
    _active_icons_dir = directory
    collection = _ensure_collection(recreate=recreate)
    if collection is None:
        return False

    names = {path.stem for path in icons_dir.glob("*.png")}
    if directory != icons_dir:
        names.update(path.stem for path in directory.glob("*.png"))
    complete = bool(names)
    for name in sorted(names):
        if not _load_builtin_icon(name):
            complete = False
    if complete:
        _retry_remaining = 0
    return complete


def _tag_redraw():
    window_manager = getattr(bpy.context, "window_manager", None)
    if window_manager is None:
        return
    for window in window_manager.windows:
        if window.screen:
            for area in window.screen.areas:
                area.tag_redraw()


def _check_theme():
    global _reload_pending, _retry_remaining
    if _loading_file:
        return 0.25
    try:
        # File-load handlers run before Blender has finished initializing editors.
        # Keep the work queued until a UI window is available on the event loop.
        window_manager = getattr(bpy.context, "window_manager", None)
        if window_manager is None or not window_manager.windows:
            return 0.25
        if _theme_icons_dir() != _active_icons_dir and not _retry_remaining:
            _reload_pending = True
        if _reload_pending:
            _reload_pending = False
            load_all_icons(force_reload=True)
            _tag_redraw()
        elif _retry_remaining:
            _retry_remaining -= 1
            load_all_icons()
            _tag_redraw()
    except Exception as ex:
        # A temporary context/redraw failure must not unregister this timer.
        _warn_once(f"Could not refresh icons: {ex}")
    return 0.25 if _retry_remaining or _reload_pending else 1.0


def _start_timer():
    if not bpy.app.timers.is_registered(_check_theme):
        bpy.app.timers.register(_check_theme, first_interval=0.1, persistent=True)


@persistent
def _before_load(_dummy):
    global _loading_file
    # Do not create previews while Blender is tearing down the previous file.
    _loading_file = True


@persistent
def _reload_icons(_dummy):
    global _loading_file, _reload_pending
    _loading_file = False
    _reload_pending = True
    _start_timer()


def get_icon_id(id):
    if not id:
        return 0

    key = str(id)
    collection = _ensure_collection()
    if collection is None:
        return 0

    existing_id = _preview_icon_id(collection, key)
    if existing_id:
        return existing_id

    return _load_builtin_icon(key)


def get_icon_id_in_directory(thumnail_path):
    if not thumnail_path:
        return 0

    thumbnail_path = Path(thumnail_path)
    if not thumbnail_path.exists():
        return 0

    collection = _ensure_collection()
    if collection is None:
        return 0

    try:
        key = str(thumbnail_path.resolve())
    except Exception:
        key = str(thumbnail_path)

    return _load_icon_into_collection(key, thumbnail_path)


def register():
    global _loading_file
    if bpy.app.background:
        return

    _loading_file = False
    load_all_icons(force_reload=True)
    for handlers, callback in (
        (bpy.app.handlers.load_pre, _before_load),
        (bpy.app.handlers.load_post, _reload_icons),
        (bpy.app.handlers.load_post_fail, _reload_icons),
    ):
        if callback not in handlers:
            handlers.append(callback)
    _start_timer()


def unregister():
    global foundry_icons, icons_active, _active_icons_dir
    global _loading_file, _reload_pending, _retry_remaining
    if bpy.app.timers.is_registered(_check_theme):
        bpy.app.timers.unregister(_check_theme)
    for handlers, callback in (
        (bpy.app.handlers.load_pre, _before_load),
        (bpy.app.handlers.load_post, _reload_icons),
        (bpy.app.handlers.load_post_fail, _reload_icons),
    ):
        if callback in handlers:
            handlers.remove(callback)

    for icon in list(preview_collections.values()):
        try:
            previews.remove(icon)
        except Exception:
            pass

    preview_collections.clear()
    foundry_icons = None
    icons_active = False
    _active_icons_dir = None
    _loading_file = False
    _reload_pending = False
    _retry_remaining = 0
    _warned_messages.clear()
