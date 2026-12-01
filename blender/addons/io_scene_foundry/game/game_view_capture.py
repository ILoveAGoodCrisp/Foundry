"""Latest-frame Windows capture transport, independent of Blender.

One bounded shared buffer and a nonblocking mutex keep the UI off the capture
thread. The helper watches its parent and exits even if Blender crashes.
"""
import ctypes as C
from ctypes import wintypes as W
import mmap
import os
from pathlib import Path
import struct
import subprocess
import uuid

HEADER = struct.Struct('<6I')
MAGIC = 0x56474e46
CAPACITY = 4096 * 4096 * 4


def frame_header(data):
    magic, version, sequence, width, height, size = HEADER.unpack(data)
    if not magic:
        return None
    if magic != MAGIC or version != 1 or not 0 < width <= 4096 or not 0 < height <= 4096 or size != width * height * 4:
        raise ValueError('Invalid game capture frame')
    return sequence, width, height, size


def windows_api():
    if os.name != 'nt':
        raise OSError('Live Game View requires Windows')
    kernel = C.WinDLL('kernel32', use_last_error=True)
    user = C.WinDLL('user32', use_last_error=True)
    for name, args, result in (
        ('CreateMutexW', [C.c_void_p, W.BOOL, W.LPCWSTR], W.HANDLE),
        ('CreateEventW', [C.c_void_p, W.BOOL, W.BOOL, W.LPCWSTR], W.HANDLE),
        ('WaitForSingleObject', [W.HANDLE, W.DWORD], W.DWORD),
        ('ReleaseMutex', [W.HANDLE], W.BOOL), ('SetEvent', [W.HANDLE], W.BOOL),
        ('CloseHandle', [W.HANDLE], W.BOOL),
        ('OpenProcess', [W.DWORD, W.BOOL, W.DWORD], W.HANDLE),
    ):
        fn = getattr(kernel, name); fn.argtypes = args; fn.restype = result
    user.GetWindowThreadProcessId.argtypes = [W.HWND, C.POINTER(W.DWORD)]
    user.GetWindowThreadProcessId.restype = W.DWORD
    user.IsWindowVisible.argtypes = user.IsIconic.argtypes = [W.HWND]
    user.GetClientRect.argtypes = [W.HWND, C.POINTER(W.RECT)]
    return kernel, user


def find_window(pid, *, include_minimized=False, include_hidden=False):
    _, user = windows_api()
    windows = []
    callback_type = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
    @callback_type
    def collect(hwnd, _):
        owner, rect = W.DWORD(), W.RECT()
        user.GetWindowThreadProcessId(hwnd, C.byref(owner))
        if owner.value == pid and (include_hidden or user.IsWindowVisible(hwnd)) and (include_minimized or not user.IsIconic(hwnd)):
            if include_minimized and user.IsIconic(hwnd):
                windows.append((0, hwnd))
            elif user.GetClientRect(hwnd, C.byref(rect)) and rect.right > 0 and rect.bottom > 0:
                windows.append((rect.right * rect.bottom, hwnd))
        return True
    user.EnumWindows.argtypes = [callback_type, W.LPARAM]
    user.EnumWindows(collect, 0)
    if not windows:
        raise ValueError('Open the connected TagTest window and leave it unminimized')
    return max(windows)[1]


class WindowSize:
    """Temporary borderless render size, including sizes larger than a monitor."""
    def __init__(self, hwnd, pid):
        self.hwnd, self.pid = hwnd, pid
        _, self.user = windows_api()
        class Placement(C.Structure):
            _fields_ = [('length', W.UINT), ('flags', W.UINT), ('showCmd', W.UINT),
                        ('minPosition', W.POINT), ('maxPosition', W.POINT), ('normalPosition', W.RECT)]
        for name, args, result in (
            ('GetWindowLongW', [W.HWND, C.c_int], W.LONG),
            ('SetWindowLongW', [W.HWND, C.c_int, W.LONG], W.LONG),
            ('GetWindowPlacement', [W.HWND, C.POINTER(Placement)], W.BOOL),
            ('SetWindowPlacement', [W.HWND, C.POINTER(Placement)], W.BOOL),
            ('SetWindowPos', [W.HWND, W.HWND, C.c_int, C.c_int, C.c_int, C.c_int, W.UINT], W.BOOL),
        ):
            fn = getattr(self.user, name); fn.argtypes = args; fn.restype = result
        self.placement = Placement()
        self.placement.length = C.sizeof(Placement)
        if not self.same_window() or not self.user.GetWindowPlacement(hwnd, C.byref(self.placement)):
            raise OSError('Cannot read the TagTest window placement')
        self.style = self.user.GetWindowLongW(hwnd, -16)
        self.exstyle = self.user.GetWindowLongW(hwnd, -20)
        self.changed = False

    def same_window(self):
        owner = W.DWORD()
        self.user.GetWindowThreadProcessId(self.hwnd, C.byref(owner))
        return owner.value == self.pid

    def size(self):
        rect = W.RECT()
        if not self.same_window() or not self.user.GetClientRect(self.hwnd, C.byref(rect)):
            raise OSError('The TagTest window closed')
        return rect.right, rect.bottom

    def resize(self, width, height):
        if not self.same_window(): raise OSError('The TagTest window changed')
        if not 64 <= width <= 4096 or not 64 <= height <= 4096:
            raise ValueError('Choose a render size between 64 and 4096 pixels per side')
        self.changed = True
        # A normal resizable window is constrained by the monitor work area.
        # Borderless permits an actual 1440p/4K buffer, not a stretched capture.
        visible = self.user.GetWindowLongW(self.hwnd, -16) & 0x10000000
        self.user.SetWindowLongW(self.hwnd, -16, (self.style & ~0x11cf0000) | 0x80000000 | visible)
        self.user.SetWindowLongW(self.hwnd, -20, self.exstyle & ~0x00020300)
        if not self.user.SetWindowPos(self.hwnd, None, 0, 0, width, height, 0x0036):
            raise C.WinError(C.get_last_error())
        return self.size()

    def restore(self):
        if self.changed and self.same_window():
            visible = self.user.GetWindowLongW(self.hwnd, -16) & 0x10000000
            self.user.SetWindowLongW(self.hwnd, -16, (self.style & ~0x10000000) | visible)
            self.user.SetWindowLongW(self.hwnd, -20, self.exstyle)
            self.user.SetWindowPos(self.hwnd, None, 0, 0, 0, 0, 0x0037)
            placement = type(self.placement).from_buffer_copy(self.placement)
            if not visible:
                # GetWindowPlacement reports SHOWNORMAL for a hidden window.
                placement.showCmd = 0
            elif placement.showCmd == 1:
                placement.showCmd = 4  # SHOWNOACTIVATE
            if not self.user.SetWindowPlacement(self.hwnd, C.byref(placement)):
                raise C.WinError(C.get_last_error())
        self.changed = False


class Capture:
    def __init__(self, pid, *, hwnd=None):
        self.kernel, self.user = windows_api()
        self.mapping = self.mutex = self.stop = self.process = None
        self.sequence = None
        helper = Path(__file__).resolve().parents[1] / 'native/foundry_game_capture.exe'
        if not helper.is_file():
            raise FileNotFoundError('Game capture helper is missing; build it with blender/build_game_view_capture.py')
        self.hwnd = hwnd or find_window(pid)
        owner = W.DWORD()
        self.user.GetWindowThreadProcessId(self.hwnd, C.byref(owner))
        if owner.value != pid:
            raise ValueError('The game window belongs to a different process')
        name = 'Local\\FoundryGameView_' + uuid.uuid4().hex
        try:
            self.mapping = mmap.mmap(-1, HEADER.size + CAPACITY, tagname=name)
            self.mutex = self.kernel.CreateMutexW(None, False, name + '_mutex')
            self.stop = self.kernel.CreateEventW(None, True, False, name + '_stop')
            if not self.mutex or not self.stop:
                raise C.WinError(C.get_last_error())
            self.process = subprocess.Popen([str(helper), str(self.hwnd), str(pid), name,
                name + '_mutex', name + '_stop', str(os.getpid())],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW)
        except Exception:
            self.close()
            raise

    def read(self):
        if self.process is None:
            raise RuntimeError('Game capture is closed')
        if self.process.poll() is not None:
            error = self.process.stderr.read().decode('utf-8', errors='replace').strip()
            raise RuntimeError(error or 'The game capture window closed')
        if self.user.IsIconic(self.hwnd):
            raise RuntimeError('TagTest was minimized; restore its window and restart Live Game View')
        result = self.kernel.WaitForSingleObject(self.mutex, 0)
        if result == 258: return None
        if result not in (0, 128): raise C.WinError(C.get_last_error())
        try:
            header = frame_header(self.mapping[:HEADER.size])
            if header is None or header[0] == self.sequence: return None
            sequence, width, height, size = header
            pixels = self.mapping[HEADER.size:HEADER.size + size]
            self.sequence = sequence
            return width, height, pixels
        finally:
            self.kernel.ReleaseMutex(self.mutex)

    def close(self):
        if self.stop: self.kernel.SetEvent(self.stop)
        if self.process is not None:
            try: self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                self.process.wait(timeout=2)
            self.process.stderr.close()
            self.process = None
        if self.mapping is not None:
            self.mapping.close()
            self.mapping = None
        for attr in ('mutex', 'stop'):
            handle = getattr(self, attr)
            if handle: self.kernel.CloseHandle(handle)
            setattr(self, attr, None)
