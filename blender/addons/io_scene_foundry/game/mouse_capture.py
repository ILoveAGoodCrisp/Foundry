"""Mouse ownership for Foundry's own suspended TagTest launches.

Keep the DirectInput device alive while unlocked, but remove it from the native
poller. Restore it on Ctrl+M, a client-area click, or an explicit focus request. No global hotkeys, polling
thread, remote script, or on-disk executable changes are involved.
"""
from dataclasses import dataclass, replace
import ctypes as C
from ctypes import wintypes as W
import hashlib
import os
from pathlib import Path
import struct

from .mouse_patch_data import PROFILES
from .reach_remote_patch import _Code

CAPTURE_MESSAGE = 'Foundry.TagTest.CaptureMouse.v1'
CAPTURE_ACK = 0x464d4331


@dataclass(frozen=True)
class MousePlan:
    profile: dict
    size: int
    unlocked: bool
    capture_message: int = 0


@dataclass(frozen=True)
class MouseHook:
    memory: int
    capture_message: int


def prepare(path, game, tool, unlocked=True):
    if tool not in {'tag_test', 'tag_play'}:
        raise ValueError('Mouse capture options apply only to TagTest')
    data = Path(path).read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if game == 'reach' and digest not in PROFILES:
        from .reach_runtime_patches import identify_build
        try:
            digest = identify_build(data).sha256
        except ValueError:
            # An unknown build can still use its original input when opted out.
            pass
    p = PROFILES.get(digest)
    if p is None or (p['game'], p['tool']) != (game, tool):
        if not unlocked:
            return None
        raise ValueError('No verified mouse patch for this TagTest build. Turn off Start with Mouse Unlocked to use its original input behaviour')
    pe = struct.unpack_from('<I', data, 0x3c)[0]
    size = struct.unpack_from('<I', data, pe + 80)[0]
    count = struct.unpack_from('<H', data, pe + 6)[0]
    table = pe + 24 + struct.unpack_from('<H', data, pe + 20)[0]
    sections = [struct.unpack_from('<IIII', data, table + i * 40 + 8) for i in range(count)]
    for _, rva, original in p['sites']:
        expected = bytes.fromhex(original)
        offset = next((raw + rva - va for _, va, length, raw in sections if va <= rva < va + length), -1)
        if data[offset:offset + len(expected)] != expected:
            raise ValueError('Mouse capture patch instruction mismatch')
    return MousePlan(p, size, unlocked)


def code64(plan, base, memory, rtl):
    p = plan.profile
    device, enabled = base + p['device'], base + p['enabled']
    saved = memory + 0x1100
    chunks = {}

    # The only non-leaf wrapper registers its unwind information before calling
    # the native initializer or COM. Preserve all original register arguments.
    c = _Code(memory)
    c.emit(bytes.fromhex('48 83 ec 68 48 89 4c 24 20 48 89 54 24 28 4c 89 44 24 30 4c 89 4c 24 38'))
    c.rip(b'\x48\x8d\x0d', memory + 0x1000)
    c.emit(b'\xba\x01\0\0\0\x49\xb8' + struct.pack('<Q', base))
    c.emit(b'\x48\xb8' + struct.pack('<Q', rtl) + b'\xff\xd0')
    c.emit(bytes.fromhex('48 8b 4c 24 20 48 8b 54 24 28 4c 8b 44 24 30 4c 8b 4c 24 38'))
    c.call(base + p['initialize'])
    c.emit(bytes.fromhex('48 89 44 24 40'))
    if plan.unlocked:
        c.call(memory + 0x200)
    c.emit(bytes.fromhex('48 8b 44 24 40 48 83 c4 68 c3'))
    chunks[0] = c.finish()
    rel = memory - base
    chunks[0x1000] = struct.pack('<III', rel, rel + len(chunks[0]), rel + 0x1030)
    chunks[0x1030] = bytes.fromhex('01 04 01 00 04 c2 00 00')  # UWOP_ALLOC_SMALL, 0x68

    # Unlock is a leaf tail-call to COM Unacquire. Do not Release the device:
    # optimized play builds have eliminated the native re-creation path.
    c = _Code(memory + 0x200)
    c.rip(b'\x48\x8b\x0d', device)
    c.emit(b'\x48\x85\xc9')
    c.jump(b'\x0f\x84', 'return')
    c.rip(b'\x48\x89\x0d', saved)
    c.emit(b'\x31\xc0')
    c.rip(b'\x48\x89\x05', device)
    c.rip(b'\x88\x05', enabled)
    c.emit(bytes.fromhex('48 8b 01 ff 60 40'))
    c.label('return')
    c.emit(b'\xc3')
    chunks[0x200] = c.finish()

    c = _Code(memory + 0x300)
    c.rip(b'\x48\x8b\x05', saved)
    c.emit(b'\x48\x85\xc0')
    c.jump(b'\x0f\x84', 'return')
    c.rip(b'\x48\x89\x05', device)
    c.emit(b'\x31\xc0')
    c.rip(b'\x48\x89\x05', saved)
    c.emit(b'\xb0\x01')
    c.rip(b'\x88\x05', enabled)
    c.label('return')
    c.emit(b'\x31\xc0\xc3')
    chunks[0x300] = c.finish()

    c = _Code(memory + 0x400)
    c.emit(b'\x84\xc9')  # Native debug-key callback: down only, ignore release.
    c.jump(b'\x0f\x84', 'return')
    c.rip(b'\x48\x8b\x05', device)
    c.emit(b'\x48\x85\xc0')
    c.jump(b'\x0f\x84', 'lock')
    c.emit(b'\xe9' + struct.pack('<i', memory + 0x200 - (c.address + len(c.data) + 5)))
    c.label('lock')
    c.emit(b'\xe9' + struct.pack('<i', memory + 0x300 - (c.address + len(c.data) + 5)))
    c.label('return')
    c.emit(b'\xc3')
    chunks[0x400] = c.finish()

    c = _Code(memory + 0x500)
    if plan.capture_message:
        # A dedicated, idempotent request: never simulate a click or toggle an
        # already captured device. Return an acknowledgement to the caller.
        c.emit(b'\x81\xfa' + struct.pack('<I', plan.capture_message))
        c.jump(b'\x0f\x85', 'click')
        c.rip(b'\x48\x8b\x05', saved)
        c.emit(b'\x48\x85\xc0')
        c.jump(b'\x0f\x84', 'captured')
        c.rip(b'\x48\x89\x05', device)
        c.emit(b'\x31\xc0')
        c.rip(b'\x48\x89\x05', saved)
        c.emit(b'\xb0\x01')
        c.rip(b'\x88\x05', enabled)
        c.label('captured')
        c.rip(b'\x48\x8b\x05', device)
        c.emit(b'\x48\x85\xc0')
        c.jump(b'\x0f\x84', 'capture_return')
        c.emit(b'\xb8' + struct.pack('<I', CAPTURE_ACK))
        c.label('capture_return')
        c.emit(b'\xc3')
        c.label('click')
    c.emit(bytes.fromhex('81 fa 01 02 00 00'))  # WM_LBUTTONDOWN, client area only
    c.jump(b'\x0f\x85', 'forward')
    c.rip(b'\x48\x8b\x05', saved)
    c.emit(b'\x48\x85\xc0')
    c.jump(b'\x0f\x84', 'forward')
    c.emit(b'\xe9' + struct.pack('<i', memory + 0x300 - (c.address + len(c.data) + 5)))
    c.label('forward')
    c.rip(b'\xff\x25', base + p['defwindow'])
    chunks[0x500] = c.finish()
    return chunks


def code32(plan, base, memory):
    p = plan.profile
    device, saved = base + p['device'], memory + 0x1100
    secondary = base + p['secondary'] if p['secondary'] else 0
    chunks = {}

    def word(value):
        return struct.pack('<I', value)

    def branch(c, opcode, target):
        c.emit(opcode + struct.pack('<i', target - c.address - len(c.data) - 5))

    c = _Code(memory)
    branch(c, b'\xe8', base + p['initialize'])
    if plan.unlocked:
        c.emit(b'\x50')  # Preserve the native initializer's return value.
        branch(c, b'\xe8', memory + 0x200)
        c.emit(b'\x58')
    c.emit(b'\xc3')
    chunks[0] = c.finish()

    c = _Code(memory + 0x200)
    c.emit(b'\x8b\x0d' + word(device) + b'\x85\xc9')
    c.jump(b'\x0f\x84', 'return')
    c.emit(b'\x89\x0d' + word(saved) + b'\x31\xc0')
    c.emit(b'\xa3' + word(device))
    if secondary:
        # H2's cursor helper belongs to the same mouse. Keep it alive too, but
        # hide it from the poller until the user gives input back to the game.
        c.emit(b'\xa1' + word(secondary) + b'\xa3' + word(saved + 4))
        c.emit(b'\x31\xc0\xa3' + word(secondary))
    c.emit(bytes.fromhex('8b 01 51 ff 50 20'))  # COM Unacquire(this), stdcall
    c.label('return')
    c.emit(b'\xc3')
    chunks[0x200] = c.finish()

    c = _Code(memory + 0x300)
    c.emit(b'\xa1' + word(saved) + b'\x85\xc0')
    c.jump(b'\x0f\x84', 'return')
    c.emit(b'\xa3' + word(device) + b'\x31\xc0\xa3' + word(saved))
    if secondary:
        c.emit(b'\xa1' + word(saved + 4) + b'\xa3' + word(secondary))
        c.emit(b'\x31\xc0\xa3' + word(saved + 4))
    c.label('return')
    c.emit(b'\x31\xc0\xc3')
    chunks[0x300] = c.finish()

    c = _Code(memory + 0x400)
    c.emit(bytes.fromhex('80 7c 24 04 00'))  # Native cdecl callback(bool down)
    c.jump(b'\x0f\x84', 'return')
    c.emit(b'\xa1' + word(device) + b'\x85\xc0')
    c.jump(b'\x0f\x84', 'lock')
    branch(c, b'\xe9', memory + 0x200)
    c.label('lock')
    branch(c, b'\xe9', memory + 0x300)
    c.label('return')
    c.emit(b'\xc3')
    chunks[0x400] = c.finish()

    c = _Code(memory + 0x500)
    if p.get('foreground'):
        # H1 handles WM_SETCURSOR before DefWindowProc. Preserve native
        # captured gameplay and non-client resize cursors, but always show
        # the arrow over an inactive or explicitly unlocked client area.
        c.emit(bytes.fromhex('83 7c 24 08 20'))
        c.jump(b'\x0f\x85', 'capture')
        c.emit(bytes.fromhex('66 83 7c 24 10 01'))
        c.jump(b'\x0f\x85', 'capture')
        c.emit(b'\xff\x15' + word(base + p['foreground']))
        c.emit(bytes.fromhex('3b 44 24 04'))
        c.jump(b'\x0f\x85', 'arrow')
        c.emit(b'\x83\x3d' + word(device) + b'\x00')
        c.jump(b'\x0f\x85', 'forward')
        c.label('arrow')
        c.emit(bytes.fromhex('68 00 7f 00 00 6a 00'))  # IDC_ARROW, system cursor.
        c.emit(b'\xff\x15' + word(base + p['load_cursor']))
        c.emit(b'\x50\xff\x15' + word(base + p['set_cursor']))
        c.emit(bytes.fromhex('b8 01 00 00 00 c2 10 00'))
        c.label('capture')
    if plan.capture_message:
        c.emit(b'\x81\x7c\x24\x08' + word(plan.capture_message))
        c.jump(b'\x0f\x85', 'click')
        c.emit(b'\xa1' + word(saved) + b'\x85\xc0')
        c.jump(b'\x0f\x84', 'captured')
        c.emit(b'\xa3' + word(device) + b'\x31\xc0\xa3' + word(saved))
        if secondary:
            c.emit(b'\xa1' + word(saved + 4) + b'\xa3' + word(secondary))
            c.emit(b'\x31\xc0\xa3' + word(saved + 4))
        c.label('captured')
        c.emit(b'\xa1' + word(device) + b'\x85\xc0')
        c.jump(b'\x0f\x84', 'capture_return')
        c.emit(b'\xb8' + word(CAPTURE_ACK))
        c.label('capture_return')
        c.emit(b'\xc2\x10\x00')
        c.label('click')
    c.emit(bytes.fromhex('81 7c 24 08 01 02 00 00'))
    c.jump(b'\x0f\x85', 'key')
    c.emit(b'\xa1' + word(saved) + b'\x85\xc0')
    c.jump(b'\x0f\x84', 'forward')
    branch(c, b'\xe8', memory + 0x300)
    c.emit(b'\xc2\x10\x00')  # DefWindowProc has four stdcall arguments.
    c.label('key')
    if p['key_state']:
        # CE has no native Ctrl+M callback. Handle the first WM_KEYDOWN only;
        # WM_SYSKEYDOWN, key repeat and M without Ctrl keep their native path.
        c.emit(bytes.fromhex('81 7c 24 08 00 01 00 00'))
        c.jump(b'\x0f\x85', 'forward')
        c.emit(bytes.fromhex('83 7c 24 0c 4d'))
        c.jump(b'\x0f\x85', 'forward')
        c.emit(bytes.fromhex('f7 44 24 10 00 00 00 40'))
        c.jump(b'\x0f\x85', 'forward')
        c.emit(b'\x6a\x11\xff\x15' + word(base + p['key_state']))
        c.emit(bytes.fromhex('66 a9 00 80'))
        c.jump(b'\x0f\x84', 'forward')
        c.emit(b'\x6a\x01')
        branch(c, b'\xe8', memory + 0x400)
        c.emit(bytes.fromhex('83 c4 04 31 c0 c2 10 00'))
    c.label('forward')
    entry = next(((rva, original) for name, rva, original in p.get('sites', ())
                  if name == 'window_entry'), None)
    if entry:
        # H1 consumes WM_SETCURSOR and H2 consumes WM_LBUTTONDOWN before
        # reaching DefWindowProc.
        # Forward all other messages (including clicks while already captured)
        # through the original WndProc, with its arguments and stack untouched.
        rva, original = entry
        prologue = bytes.fromhex(original)
        if p.get('window_entry_call'):
            # H1's overwritten prologue includes a relative CALL. Replay it
            # against the relocated image, never copy its old displacement.
            c.emit(prologue[:3])
            branch(c, b'\xe8', base + p['window_entry_call'])
        else:
            c.emit(prologue)
        branch(c, b'\xe9', base + rva + len(prologue))
    else:
        c.emit(b'\xff\x25' + word(base + p['defwindow']))
    chunks[0x500] = c.finish()
    return chunks


def original_memory_bytes(profile, name, original, base):
    if profile['bits'] == 32 and name in {'window', 'window_2'}:
        # PE relocations adjust x86's absolute import operand before entry.
        return b'\xff\x15' + struct.pack('<I', base + profile['defwindow'])
    return bytes.fromhex(original)


def site_patch(name, address, memory, original):
    targets = {'initialize': 0, 'toggle': 0x400, 'window': 0x500, 'window_2': 0x500,
               'window_entry': 0x500}
    opcode = b'\xe9' if name in {'toggle', 'window_entry'} else b'\xe8'
    data = opcode + struct.pack('<i', memory + targets[name] - address - 5)
    return data + b'\x90' * (len(bytes.fromhex(original)) - len(data))


def install(handle, base, plan):
    """Install before ResumeThread; the caller owns failure cleanup of its child."""
    user = C.WinDLL('user32', use_last_error=True)
    user.RegisterWindowMessageW.argtypes = [W.LPCWSTR]
    user.RegisterWindowMessageW.restype = W.UINT
    message = user.RegisterWindowMessageW(CAPTURE_MESSAGE)
    if not message: raise C.WinError(C.get_last_error())
    plan = replace(plan, capture_message=message)
    k = C.WinDLL('kernel32', use_last_error=True)
    for name, args, result in (
        ('VirtualAllocEx', [W.HANDLE, C.c_void_p, C.c_size_t, W.DWORD, W.DWORD], C.c_void_p),
        ('ReadProcessMemory', [W.HANDLE, C.c_void_p, C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)], W.BOOL),
        ('WriteProcessMemory', [W.HANDLE, C.c_void_p, C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)], W.BOOL),
        ('VirtualProtectEx', [W.HANDLE, C.c_void_p, C.c_size_t, W.DWORD, C.POINTER(W.DWORD)], W.BOOL),
        ('FlushInstructionCache', [W.HANDLE, C.c_void_p, C.c_size_t], W.BOOL),
    ):
        fn = getattr(k, name)
        fn.argtypes, fn.restype = args, result

    def read(address, count):
        buf, done = C.create_string_buffer(count), C.c_size_t()
        if not k.ReadProcessMemory(handle, address, buf, count, C.byref(done)) or done.value != count:
            raise OSError('Could not verify TagTest mouse memory')
        return buf.raw

    def write(address, data):
        done = C.c_size_t()
        if not k.WriteProcessMemory(handle, address, data, len(data), C.byref(done)) or done.value != len(data):
            raise OSError('Could not install TagTest mouse handling')

    def protect(address, count, mode):
        old = W.DWORD()
        if not k.VirtualProtectEx(handle, address, count, mode, C.byref(old)):
            raise C.WinError(C.get_last_error())
        return old.value

    for name, rva, original in plan.profile['sites']:
        expected = original_memory_bytes(plan.profile, name, original, base)
        if read(base + rva, len(expected)) != expected:
            raise ValueError('TagTest mouse instructions changed in memory')
    start = (base + plan.size + 0xffff) & ~0xffff
    memory = next((result for address in range(start, start + 0x4000000, 0x10000)
                   if (result := k.VirtualAllocEx(handle, address, 0x2000, 0x3000, 4))), None)
    if memory is None:
        raise OSError('Could not allocate TagTest mouse handling')
    if plan.profile['bits'] == 64:
        rtl = C.cast(C.WinDLL('ntdll').RtlAddFunctionTable, C.c_void_p).value
        if read(rtl, 32) != C.string_at(rtl, 32):
            raise OSError('System DLL mapping differs in TagTest')
        chunks = code64(plan, base, memory, rtl)
    else:
        chunks = code32(plan, base, memory)
    for offset, data in chunks.items():
        write(memory + offset, data)
    protect(memory, 0x1000, 0x20)
    for name, rva, original in plan.profile['sites']:
        address = base + rva
        data = site_patch(name, address, memory, original)
        old = protect(address, len(data), 0x40)
        try:
            write(address, data)
        finally:
            protect(address, len(data), old)
    if not k.FlushInstructionCache(handle, None, 0):
        raise C.WinError(C.get_last_error())
    return MouseHook(memory, message)


def focus_supported(session):
    return (session is not None and session.info().state == 'connected'
            and 'tag_test' in session.executable.lower()
            and getattr(session.process, 'mouse_capture', None) is not None)


class FocusRequest:
    """One explicit UI handoff to the selected, Foundry-launched TagTest."""
    def __init__(self, session):
        from .game_view_capture import find_window, windows_api
        if not focus_supported(session):
            raise ValueError('Relaunch TagTest through Foundry to enable Focus TagTest')
        self.session = session
        self.connections = session.info().connections
        self.context = session.process.model_context()
        self.hook = session.process.mouse_capture
        _, self.user = windows_api()
        for name, args, result in (
            ('GetForegroundWindow', [], W.HWND),
            ('SetForegroundWindow', [W.HWND], W.BOOL),
            ('ShowWindow', [W.HWND, C.c_int], W.BOOL),
            ('ClientToScreen', [W.HWND, C.POINTER(W.POINT)], W.BOOL),
            ('SetCursorPos', [C.c_int, C.c_int], W.BOOL),
            ('SendMessageTimeoutW', [W.HWND, W.UINT, W.WPARAM, W.LPARAM, W.UINT,
                                     W.UINT, C.POINTER(C.c_size_t)], C.c_ssize_t),
        ):
            fn = getattr(self.user, name); fn.argtypes, fn.restype = args, result
        self.hwnd = find_window(session.pid, include_minimized=True, include_hidden=True)
        self.origin = self.user.GetForegroundWindow()
        if self.owner(self.origin) != os.getpid():
            raise ValueError('Click Focus TagTest from the active Blender window')

    def owner(self, hwnd):
        pid = W.DWORD()
        self.user.GetWindowThreadProcessId(hwnd, C.byref(pid))
        return pid.value

    def send(self, message):
        reply = C.c_size_t()
        # SMTO_BLOCK | SMTO_ABORTIFHUNG | SMTO_ERRORONEXIT. Bounded waits avoid
        # tying Blender's input queue to an unresponsive game window.
        if not self.user.SendMessageTimeoutW(self.hwnd, message, 0, 0, 0x23, 250, C.byref(reply)):
            raise OSError('TagTest is not responding; try Focus TagTest again')
        return reply.value

    def focus(self):
        session = self.session
        if (session.info().state != 'connected' or session.info().connections != self.connections
                or session.process.model_context() != self.context or session.process.poll() is not None
                or self.owner(self.hwnd) != session.pid):
            raise ValueError('The game changed; click Focus TagTest again')
        if self.user.GetForegroundWindow() != self.origin:
            raise ValueError('Window focus changed; click Focus TagTest again')
        visibility = getattr(session.process, '_game_view_visibility', None)
        if visibility is not None:
            visibility.reveal()
            if self.user.GetForegroundWindow() != self.origin:
                raise ValueError('Window focus changed; click Focus TagTest again')
        if self.user.IsIconic(self.hwnd): self.user.ShowWindow(self.hwnd, 9)  # SW_RESTORE
        if not self.user.SetForegroundWindow(self.hwnd):
            raise OSError('Windows could not focus TagTest; click Focus TagTest again')
        self.send(0)  # WM_NULL waits for the foreground activation to complete.
        if self.user.GetForegroundWindow() != self.hwnd:
            raise OSError('TagTest did not receive focus; click Focus TagTest again')
        rect = W.RECT()
        if not self.user.GetClientRect(self.hwnd, C.byref(rect)):
            raise OSError('The TagTest window closed')
        point = W.POINT((rect.left + rect.right)//2, (rect.top + rect.bottom)//2)
        if not self.user.ClientToScreen(self.hwnd, C.byref(point)) or not self.user.SetCursorPos(point.x, point.y):
            raise OSError('Could not move the mouse into TagTest')
        if self.send(self.hook.capture_message) != CAPTURE_ACK:
            raise ValueError('TagTest could not capture the mouse; relaunch it through Foundry')
