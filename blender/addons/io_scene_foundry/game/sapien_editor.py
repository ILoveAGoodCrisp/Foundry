"""Window identities for the verified Reach Sapien editing host."""
import ctypes as C
from ctypes import wintypes as W
from pathlib import Path

from .game_view_capture import windows_api, find_window

SHA256 = 'c3c9521c7f5ee6669807072e97f5298a26b84de84153c11605baff9958fc1718'
FILE_VERSION = '1.903.0.0'


def supported(session):
    image = getattr(getattr(session, 'process', None), 'image', None)
    return image is not None and image.build.sha256 == SHA256 and image.profile.tool == 'sapien'


def children(window):
    _, user = windows_api()
    callback_type = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
    user.GetWindowTextW.argtypes = [W.HWND, W.LPWSTR, C.c_int]
    user.GetClassNameW.argtypes = [W.HWND, W.LPWSTR, C.c_int]
    user.GetParent.argtypes = [W.HWND]
    user.GetParent.restype = W.HWND
    result = []

    @callback_type
    def collect(hwnd, _):
        title, kind, rect = C.create_unicode_buffer(512), C.create_unicode_buffer(256), W.RECT()
        user.GetWindowTextW(hwnd, title, len(title))
        user.GetClassNameW(hwnd, kind, len(kind))
        user.GetClientRect(hwnd, C.byref(rect))
        result.append((hwnd, user.GetParent(hwnd), title.value, kind.value, rect.right, rect.bottom))
        return True

    user.EnumChildWindows.argtypes = [W.HWND, callback_type, W.LPARAM]
    user.EnumChildWindows(window, collect, 0)
    return result


def render_window(session):
    if not supported(session):
        raise ValueError('This Sapien build has no verified Live View profile')
    main = find_window(session.pid, include_hidden=True)
    rows = children(main)
    views = [row for row in rows if row[2] == 'Game window']
    if len(views) != 1:
        raise ValueError('Waiting for Sapien’s game window')
    panes = [row for row in rows if row[1] == views[0][0] and row[4] >= 64 and row[5] >= 64
             and row[3] == 'halo_game_view']
    if len(panes) != 1:
        raise ValueError('Waiting for Sapien’s render surface')
    return panes[0][0]


def command_window(session, command_id):
    if not supported(session) or not getattr(session, 'live_view', False):
        raise ValueError('Editor commands require a verified, Foundry-owned Sapien Live View')
    _, user = windows_api()
    window = find_window(session.pid, include_hidden=True)
    user.GetMenu.argtypes = [W.HWND]
    user.GetMenu.restype = W.HMENU
    user.GetMenuState.argtypes = [W.HMENU, W.UINT, W.UINT]
    user.GetMenuState.restype = W.UINT
    menu = user.GetMenu(window)
    state = user.GetMenuState(menu, command_id, 0) if menu else 0xffffffff
    if state == 0xffffffff or state & 3:
        raise ValueError('Sapien is not ready for that editor command')
    return user, window


def editor_command(session, command, *, timeout_ms=60000):
    """Run an observed editor command on Sapien's UI thread, from a worker.

    This low-level operation modifies Sapien's working document. Callers must
    own the source/save transaction; it is not equivalent to Save Scenario Tag.
    """
    commands = {'COMPILE': 32803, 'SAVE': 57603, 'PATHFINDING_ALL': 32946, 'PATHFINDING_CURRENT': 32947,
                'SPLIT_RESOURCES': 264}
    if command not in commands:
        raise ValueError('Unsupported Sapien editor command')
    if command.startswith('PATHFINDING_') and not getattr(session, 'pathfinding_build', False):
        raise ValueError('Pathfinding generation requires a private build session')
    if command == 'SPLIT_RESOURCES' and not getattr(session, 'resource_layout_build', False):
        raise ValueError('Splitting resources requires a private build session')
    user, window = command_window(session, commands[command])
    if command == 'COMPILE':
        source = Path(session.process.model_context()[0])
        folder = Path(session.project_path) / 'data' / source.parent / 'scripts'
        if not folder.is_dir():
            raise ValueError(f'Create the scenario scripts folder before compiling: {folder}')
        fragment = folder / (source.name + '_fragments.hsc')
        if fragment.exists() and fragment.stat().st_file_attributes & 1:
            raise ValueError('Make the scenario fragment source writable before compiling')
    user.SendMessageTimeoutW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM, W.UINT, W.UINT, C.POINTER(C.c_size_t)]
    user.SendMessageTimeoutW.restype = W.LPARAM
    result = C.c_size_t()
    if not user.SendMessageTimeoutW(window, 0x111, commands[command], 0, 2, timeout_ms, C.byref(result)):
        # A timeout does not cancel a running editor operation. Never retry it.
        raise TimeoutError('Sapien did not acknowledge the command; check its state before continuing')
    return output_text(session)


def output_control(session):
    """Select only the verified output control, never an unrelated property Edit."""
    if not supported(session):
        raise ValueError('Unsupported Sapien editor')
    rows = children(find_window(session.pid, include_hidden=True))
    windows = [row[0] for row in rows if row[2] == 'Output window']
    # The Reach ATL control implements WM_GETTEXT/WM_SETTEXT, even though it
    # does not identify itself as Edit. Its registered class uses a native RVA.
    base = getattr(session.process, 'base', 0)
    kind = f'ATL:{base + 0x2136dd0:016X}'
    edits = [row[0] for row in rows if row[1] in windows and
             (row[3].casefold() == 'edit' or base and row[3].upper() == kind)]
    if windows and not edits:
        return None
    if len(edits) != 1:
        raise ValueError('Cannot read Sapien’s compiler output')
    return edits[0]


def clear_output(session):
    if not getattr(session, 'live_view', False):
        raise ValueError('Compiler output requires a Foundry-owned Sapien')
    control = output_control(session)
    if control is None:
        raise ValueError('This Sapien output control is not verified')
    _, user = windows_api()
    user.SendMessageTimeoutW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM, W.UINT, W.UINT, C.POINTER(C.c_size_t)]
    user.SendMessageTimeoutW.restype = W.LPARAM
    empty, result = C.create_unicode_buffer(''), C.c_size_t()
    if not user.SendMessageTimeoutW(control, 0x000C, 0, C.addressof(empty), 2, 2000, C.byref(result)):
        raise TimeoutError('Sapien’s compiler output is busy')
    if output_text(session) != '':
        raise ValueError('Sapien did not clear its previous compiler output')


def output_text(session):
    """Read native compiler diagnostics; unknown controls remain unknown."""
    control = output_control(session)
    if control is None:
        return None
    _, user = windows_api()
    user.SendMessageTimeoutW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM, W.UINT, W.UINT, C.POINTER(C.c_size_t)]
    user.SendMessageTimeoutW.restype = W.LPARAM
    length = C.c_size_t()
    if not user.SendMessageTimeoutW(control, 0x000E, 0, 0, 2, 2000, C.byref(length)):
        raise TimeoutError('Sapien’s compiler output is busy')
    if length.value > 4 * 1024 * 1024:
        raise ValueError('Compiler output is too large to read safely')
    text, result = C.create_unicode_buffer(length.value + 1), C.c_size_t()
    if not user.SendMessageTimeoutW(control, 0x000D, len(text), C.addressof(text), 2, 2000, C.byref(result)):
        raise TimeoutError('Sapien’s compiler output is busy')
    return text.value


def pathfinding_progress(session):
    """Read the title of the private builder's owned progress window."""
    _, user = windows_api()
    callback_type = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
    user.EnumWindows.argtypes = [callback_type, W.LPARAM]
    user.GetClassNameW.argtypes = [W.HWND, W.LPWSTR, C.c_int]
    user.GetWindowTextW.argtypes = [W.HWND, W.LPWSTR, C.c_int]
    title = C.create_unicode_buffer(256)

    @callback_type
    def collect(hwnd, _):
        owner = W.DWORD()
        user.GetWindowThreadProcessId(hwnd, C.byref(owner))
        if owner.value != session.pid:
            return True
        kind = C.create_unicode_buffer(48)
        user.GetClassNameW(hwnd, kind, len(kind))
        if kind.value != 'ProgressWindow':
            return True
        user.GetWindowTextW(hwnd, title, len(title))
        return not title.value.startswith('PATHFINDING: ')

    user.EnumWindows(collect, 0)
    return title.value.removeprefix('PATHFINDING: ') if title.value.startswith('PATHFINDING: ') else ''
