"""Build-verified, process-only H2/H3/ODST/Reach/H4/2AMP remote-command activation.

Only the suspended child created here is patched. Connection changes are data
requests consumed by the engine's existing update thread, never remote threads.
Closing this Python object releases handles; it does not terminate the editor.
"""
from dataclasses import dataclass
from pathlib import Path
import ctypes as C
from ctypes import wintypes as W
import os
import hashlib
import struct
import subprocess
import threading

from .reach_runtime_patches import identify_build, patch_records, UnsupportedReachBuild


@dataclass(frozen=True)
class Profile:
    update_call: int
    update: int
    disconnect: int
    endpoint: int
    create: int
    connect: int
    poll: int
    delete: int
    allowlist: int
    allowlist_lea: int
    allowlist_count: int
    read_assert: int
    write_assert: int
    assertion: int
    result_site: int
    play: bool = False
    tool: str = ''
    game: str = 'reach'
    result_offset: int = 0x28
    allowlist_bias: int = 0
    allowlist_prefix: bytes = b''
    framed_branch: int = 0
    parser_shift: int = 0
    parser_offsets: tuple = (0x18, 0x134, 0x13c, 0x140)


PROFILES = {
    'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8': Profile(
        0xAD88F, 0xACCED0, 0xACCDA0, 0x4F989A0,
        0xC61C60, 0xC61290, 0xC614A0, 0xC62110,
        0x19B1D40, 0xC64E57, 0xC64E9F, 0xC62DBA, 0xC63C7B, 0x5E820, 0xACE5DB, tool='tag_test'),
    'c3c9521c7f5ee6669807072e97f5298a26b84de84153c11605baff9958fc1718': Profile(
        0x4084EF, 0xE05DB0, 0xE05C80, 0x5794390,
        0xF61AE0, 0xF61110, 0xF61320, 0xF61F90,
        0x1C8B380, 0xF64CD7, 0xF64D1F, 0xF62C3A, 0xF63AFB, 0x1D1B70, 0xE074BB, tool='sapien'),
    '450dffe824dde4c9866e4448491b8b41d82995dc93159260a4def07d059e732e': Profile(
        0x49091, 0x6B0830, 0x6B043C, 0x41E9C10,
        0x7E35A0, 0x7E47CC, 0x7E498C, 0x7E3740,
        0x1305D20, 0x7E3474, 0x7E34B2, 0x7E3F61, 0x7E412D, 0x2F030, 0x6B1EF5, True, 'tag_play'),
    '1fda21569b38c189ec88124c1a682dcced8fbee11acfd4d2605f46663b26175b': Profile(
        0x332055, 0x930164, 0x92FD70, 0x447CC90,
        0xA24CE8, 0xA25E48, 0xA26008, 0xA24E88,
        0x14F1A80, 0xA24BBC, 0xA24BFA, 0xA25699, 0xA25865, 0x17AF80, 0x931EFD, True, 'sapien_play'),
}

from .corinth_remote_patch_data import PROFILES as _CORINTH_DATA
CORINTH_PROFILES = {digest: Profile(**fields) for digest, fields in _CORINTH_DATA.items()}
from .halo3_remote_patch_data import PROFILES as _HALO3_DATA
HALO3_PROFILES = {digest: Profile(**fields) for digest, fields in _HALO3_DATA.items()}
from .halo2_remote_patch_data import PROFILES as _HALO2_DATA
HALO2_PROFILES = {digest: Profile(**fields) for digest, fields in _HALO2_DATA.items()}
from .odst_remote_patch_data import PROFILES as _ODST_DATA
ODST_PROFILES = {digest: Profile(**fields) for digest, fields in _ODST_DATA.items()}
from .halo1_remote_patch import PROFILES as HALO1_PROFILES
ALL_PROFILES = {**HALO1_PROFILES, **PROFILES, **CORINTH_PROFILES, **HALO3_PROFILES, **HALO2_PROFILES, **ODST_PROFILES}

TOOL_FILES = {
    'tag_test': ('reach_tag_test.exe', 'tag_test.exe'),
    'sapien': ('sapien.exe', 'reach_sapien.exe'),
    'tag_play': ('reach_tag_play.exe', 'tag_play.exe'),
    'sapien_play': ('sapien_play.exe', 'reach_sapien_play.exe'),
}

# Native cheat-drop history: 32 (tag datum, object datum) pairs and a ring cursor.
# These are read-only anchors in the same hash-verified 2023 images.
DROPPED_OBJECT_TABLES = {
    'tag_test': 0x4082320, 'sapien': 0x47d1840,
    'tag_play': 0x5502250, 'sapien_play': 0x57f1c10,
}


def resolve_tool(project_path, name, game='reach'):
    """Prefer an exact supported root filename, then the supplied originals folder.

    Selection happens only on an explicit launch. No executable is copied or
    rewritten, and no saved project path is changed. A renamed different tool
    cannot pass selection just because its binary is otherwise supported.
    """
    if game not in {'halo1', 'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'}:
        raise ValueError('HaloScript connections support Halo 1 TagTest, Halo 2, Halo 3, ODST, Reach, Halo 4 and 2AMP')
    prefix = 'halo' if game == 'halo1' else 'atlas' if game == 'halo3odst' else game
    names = TOOL_FILES[name] if game == 'reach' else {
        'tag_test': (f'{prefix}_tag_test.exe', 'tag_test.exe'),
        'tag_play': (f'{prefix}_tag_play.exe', 'tag_play.exe'),
        'sapien': ('sapien.exe', f'{game}_sapien.exe'),
        'sapien_play': ('sapien_play.exe', f'{game}_sapien_play.exe'),
    }[name]
    root = Path(project_path)
    for folder in (root, root / 'original tools'):
        for filename in names:
            path = folder / filename
            if not path.is_file():
                continue
            try:
                data = path.read_bytes()
                digest = identify_build(data).sha256 if game == 'reach' else hashlib.sha256(data).hexdigest()
            except (OSError, ValueError):
                continue
            profile = ALL_PROFILES.get(digest)
            if profile is not None and profile.tool == name and profile.game == game:
                return path.resolve()
    raise UnsupportedReachBuild(
        f'No verified {game} {name} executable in the project folder or its original tools folder')


@dataclass(frozen=True)
class ConnectionBuild:
    sha256: str


class Image:
    def __init__(self, data):
        self.data = data
        digest = hashlib.sha256(data).hexdigest()
        self.build = ConnectionBuild(digest) if digest in ALL_PROFILES and digest not in PROFILES else identify_build(data)
        self.profile = ALL_PROFILES.get(self.build.sha256)
        if self.profile is None:
            raise UnsupportedReachBuild('HaloScript connection requires a verified H1 TagTest, H2, H3, ODST, Reach, H4 or 2AMP tool build')
        pe = struct.unpack_from('<I', data, 0x3c)[0]
        magic = struct.unpack_from('<H', data, pe + 24)[0]
        self.bits = 32 if magic == 0x10b else 64 if magic == 0x20b else 0
        if self.bits != (32 if self.profile.game in {'halo1', 'halo2'} else 64):
            raise ValueError('Unexpected HaloScript tool architecture')
        self.size = struct.unpack_from('<I', data, pe + 80)[0]
        count = struct.unpack_from('<H', data, pe + 6)[0]
        table = pe + 24 + struct.unpack_from('<H', data, pe + 20)[0]
        self.sections = [struct.unpack_from('<IIII', data, table + i * 40 + 8) for i in range(count)]
        self.unwind = []
        if self.bits == 64:
            directory, size = struct.unpack_from('<II', data, pe + 24 + 112 + 3 * 8)
            start = self.offset(directory)
            self.unwind = list(struct.iter_unpack('<III', data[start:start + size]))

    def offset(self, rva):
        for _, virtual, raw_size, raw in self.sections:
            if virtual <= rva < virtual + raw_size:
                return raw + rva - virtual
        raise ValueError('RVA has no file-backed section')

    def rva(self, offset):
        for _, virtual, raw_size, raw in self.sections:
            if raw <= offset < raw + raw_size:
                return virtual + offset - raw
        raise ValueError('File offset has no mapped section')

    def runtime_function(self, rva):
        for begin, end, info in self.unwind:
            if begin <= rva < end:
                return struct.pack('<III', begin, end, info)
        raise ValueError('Original unwind metadata not found')


class _Code:
    """Small x64 emitter; all branch labels are resolved before installation."""
    def __init__(self, address):
        self.address = address
        self.data = bytearray()
        self.labels = {}
        self.fixups = []

    def emit(self, code):
        self.data.extend(code)

    def rip(self, opcode, address, tail=b''):
        end = self.address + len(self.data) + len(opcode) + 4 + len(tail)
        self.emit(opcode + struct.pack('<i', address - end) + tail)

    def call(self, address):
        self.emit(b'\x48\xb8' + struct.pack('<Q', address) + b'\xff\xd0')

    def label(self, name):
        self.labels[name] = len(self.data)

    def jump(self, opcode, label):
        self.emit(opcode)
        self.fixups.append((len(self.data), label))
        self.emit(bytes(4))

    def finish(self):
        for at, label in self.fixups:
            struct.pack_into('<i', self.data, at, self.labels[label] - at - 4)
        return bytes(self.data)


def bootstrap(profile, base, memory, register_unwind, *, unwind_table=0x1100, unwind_count=2,
              owned_endpoint=None, model_update=0, editor_update=0):
    """Poll an async connect on the engine thread, then run the original update.

    Control DWORD: bit 31 enables connection, low bits are a request generation.
    A new generation disposes both active and pending endpoints, discards partial
    packet state, and starts at most one connection. Python throttles retries.
    An optional owned_endpoint address tracks the connected endpoint for H3's
    outgoing-packet guard; other games leave this tracking disabled.
    """
    p, state = profile, memory + 0x1000
    c = _Code(memory)
    c.emit(b'\x48\x83\xec\x28')
    c.rip(b'\x80\x3d', state + 8, b'\x00')
    c.jump(b'\x0f\x85', 'registered')
    c.rip(b'\x48\x8d\x0d', memory + unwind_table)
    c.emit(b'\xba' + struct.pack('<I', unwind_count) + b'\x49\xb8' + struct.pack('<Q', base))
    c.call(register_unwind)
    c.rip(b'\xc6\x05', state + 8, b'\x02')  # Failed unless registration succeeds.
    c.emit(b'\x84\xc0')
    c.jump(b'\x0f\x84', 'update')
    c.rip(b'\xc6\x05', state + 8, b'\x01')
    c.label('registered')
    c.rip(b'\x80\x3d', state + 8, b'\x01')
    c.jump(b'\x0f\x85', 'update')
    c.rip(b'\x8b\x05', state)
    c.rip(b'\x3b\x05', state + 4)
    c.jump(b'\x0f\x84', 'poll')
    c.rip(b'\x89\x05', state + 4)
    c.call(base + p.disconnect)
    c.rip(b'\x48\x8b\x0d', state + 16)
    c.emit(b'\x48\x85\xc9')
    c.jump(b'\x0f\x84', 'reset')
    c.call(base + p.delete)
    c.label('reset')
    c.emit(b'\x33\xc0')
    c.rip(b'\x48\x89\x05', state + 16)
    if owned_endpoint is not None:
        c.rip(b'\x48\x89\x05', owned_endpoint)
    # Same parser counters cleared by native initialization, without re-registering
    # subsystems or wiping the large payload buffers on each reconnect.
    for opcode, offset in zip((b'\x89\x05', b'\x48\x89\x05', b'\x89\x05', b'\x66\x89\x05'),
                              p.parser_offsets):
        c.rip(opcode, base + p.endpoint + p.parser_shift + offset)
    c.rip(b'\xf7\x05', state + 4, struct.pack('<I', 0x80000000))
    c.jump(b'\x0f\x84', 'update')
    c.emit(b'\xb9\x02\x00\x00\x00')
    c.rip(b'\x48\x8d\x15', memory + 0x1500)
    c.call(base + p.create)
    c.rip(b'\x48\x89\x05', state + 16)
    c.emit(b'\x48\x85\xc0')
    c.jump(b'\x0f\x84', 'update')
    c.emit(b'\x48\x8b\xc8')
    c.rip(b'\x48\x8d\x15', memory + 0x1200)
    c.call(base + p.connect)
    c.emit(b'\x84\xc0')
    c.jump(b'\x0f\x84', 'failed')
    c.label('poll')
    c.rip(b'\x48\x8b\x0d', state + 16)
    c.emit(b'\x48\x85\xc9')
    c.jump(b'\x0f\x84', 'update')
    c.rip(b'\x48\x8d\x15', state + 24)
    c.call(base + p.poll)
    c.emit(b'\x84\xc0')
    c.jump(b'\x0f\x84', 'failed')
    c.rip(b'\x80\x3d', state + 24, b'\x00')
    c.jump(b'\x0f\x84', 'update')
    c.rip(b'\x48\x8b\x05', state + 16)
    if owned_endpoint is not None:
        c.rip(b'\x48\x89\x05', owned_endpoint)
    c.rip(b'\x48\x89\x05', base + p.endpoint)
    c.jump(b'\xe9', 'clear_pending')
    c.label('failed')
    c.rip(b'\x48\x8b\x0d', state + 16)
    c.call(base + p.delete)
    c.label('clear_pending')
    c.emit(b'\x33\xc0')
    c.rip(b'\x48\x89\x05', state + 16)
    c.label('update')
    if model_update:
        c.call(model_update)
    if editor_update:
        c.call(editor_update)
    c.call(base + p.update)
    c.emit(b'\x48\x83\xc4\x28\xc3')
    code = c.finish()
    if len(code) >= 0x800:
        raise ValueError('Bootstrap overlaps result trampoline')
    return code


def process_image_base(query, handle, read, bits):
    """Find the correct child PEB from 64-bit Python, including WOW64 children."""
    returned = W.ULONG()
    if bits == 32:
        peb = C.c_void_p()
        if query(handle, 26, C.byref(peb), C.sizeof(peb), C.byref(returned)) != 0 or not peb.value:
            raise OSError('Cannot locate the suspended 32-bit tool image')
        return struct.unpack('<I', read(peb.value + 8, 4))[0]
    info = (C.c_void_p * 6)()
    if query(handle, 0, C.byref(info), C.sizeof(info), C.byref(returned)) != 0:
        raise OSError('Cannot locate the suspended tool image')
    return struct.unpack('<Q', read(info[1] + 0x10, 8))[0]


class ReachProcess:
    def __init__(self, command, cwd, port, *, image=None, memory_patches=(), mouse_plan=None, version_plan=None, sapien_plan=None, start_hidden=False, close_with_parent=False):
        if os.name != 'nt' or C.sizeof(C.c_void_p) != 8:
            raise OSError('HaloScript connections require 64-bit Windows Python')
        import _winapi
        self.api = _winapi
        self.h = self.thread = None
        self.mouse_capture = None
        self.crash_monitor = None
        self._game_view_visibility = None
        self._release_parent_lifetime = None
        self._control_lock = threading.Lock()
        self._generation = 1
        self._request_id = 0
        self.exe = Path(command[0]).resolve()
        self.image = image or Image(self.exe.read_bytes())
        if not 1 <= port <= 65535 and not (port == 0 and self.image.profile.game == 'halo1'):
            raise ValueError('Invalid localhost port')
        self.k = C.WinDLL('kernel32', use_last_error=True)
        for name, args, result in (
            ('ReadProcessMemory', [W.HANDLE, C.c_void_p, C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)], W.BOOL),
            ('WriteProcessMemory', [W.HANDLE, C.c_void_p, C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)], W.BOOL),
            ('VirtualAllocEx', [W.HANDLE, C.c_void_p, C.c_size_t, W.DWORD, W.DWORD], C.c_void_p),
            ('VirtualFreeEx', [W.HANDLE, C.c_void_p, C.c_size_t, W.DWORD], W.BOOL),
            ('VirtualProtectEx', [W.HANDLE, C.c_void_p, C.c_size_t, W.DWORD, C.POINTER(W.DWORD)], W.BOOL),
            ('FlushInstructionCache', [W.HANDLE, C.c_void_p, C.c_size_t], W.BOOL),
            ('ResumeThread', [W.HANDLE], W.DWORD),
        ):
            fn = getattr(self.k, name)
            fn.argtypes, fn.restype = args, result
        startup = subprocess.STARTUPINFO()
        if start_hidden:
            startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startup.wShowWindow = 0
        self.h, self.thread, self.pid, self.main_thread_id = _winapi.CreateProcess(
            str(self.exe), subprocess.list2cmdline([str(self.exe), *map(str, command[1:])]),
            None, None, False, 4 | 0x08000000, None, str(cwd), startup)
        try:
            if close_with_parent:
                from .game_view_lifetime import bind
                self._release_parent_lifetime = bind(self.h)
            query = C.WinDLL('ntdll').NtQueryInformationProcess
            query.argtypes = [W.HANDLE, W.ULONG, C.c_void_p, W.ULONG, C.POINTER(W.ULONG)]
            query.restype = C.c_long
            self.base = process_image_base(query, self.h, self.read, self.image.bits)
            from . import dropped_object_native
            dropped_object_native.install(self)
            from . import reach_unit_seats
            reach_unit_seats.install(self)
            self.install(port)
            from . import camera_sync_native
            camera_sync_native.install(self)
            from . import game_input_native
            game_input_native.install(self)
            for offset, replacement, original in memory_patches:
                self.patch(self.base + self.image.rva(offset), original, replacement)
            if mouse_plan is not None:
                from .mouse_capture import install
                self.mouse_capture = install(self.h, self.base, mouse_plan)
            if version_plan is not None:
                from .build_version import install
                install(self.h, self.base, version_plan)
            if sapien_plan is not None:
                from .sapien_launch import install
                install(self.h, self.base, sapien_plan)
            if start_hidden:
                if self.image.profile.tool == 'tag_test':
                    from .game_runtime_patches import keep_tagtest_window_hidden
                    keep_tagtest_window_hidden(self)
                from .game_view_window import Visibility
                Visibility(self, hidden=True)
            from .. import crash_report, foundry_output
            self.crash_monitor = crash_report.start(self.pid, self.exe, cwd, foundry_output.child_stream())
            if self.k.ResumeThread(self.thread) == 0xffffffff:
                raise C.WinError(C.get_last_error())
            _winapi.CloseHandle(self.thread)
            self.thread = None
        except BaseException:
            if self.crash_monitor is not None:
                self.crash_monitor.stop()
            self.terminate()
            self.close()
            raise

    @staticmethod
    def check(result):
        if not result:
            raise C.WinError(C.get_last_error())

    def read(self, address, size):
        buf, count = C.create_string_buffer(size), C.c_size_t()
        self.check(self.k.ReadProcessMemory(self.h, address, buf, size, C.byref(count)))
        if count.value != size:
            raise OSError('Incomplete process read')
        return buf.raw

    def write(self, address, data):
        count = C.c_size_t()
        self.check(self.k.WriteProcessMemory(self.h, address, data, len(data), C.byref(count)))
        if count.value != len(data):
            raise OSError('Incomplete process write')

    def protect(self, address, size, mode):
        old = W.DWORD()
        self.check(self.k.VirtualProtectEx(self.h, address, size, mode, C.byref(old)))
        return old.value

    def patch(self, address, original, replacement):
        if len(original) != len(replacement) or self.read(address, len(original)) != original:
            raise ValueError(f'HaloScript patch context mismatch at {address:#x}')
        old = self.protect(address, len(original), 0x40)
        try:
            self.write(address, replacement)
        finally:
            self.protect(address, len(original), old)
        self.check(self.k.FlushInstructionCache(self.h, address, len(original)))

    def install(self, port):
        p, base = self.image.profile, self.base
        from ..mantini import mantini_native
        from . import debug_camera_native, animation_capture_native, reach_object_batch
        from .halo1_object_native import ALLOCATION as H1_OBJECT_ALLOCATION
        movement_callback = mantini_native.supported(self.image)
        camera_callback = debug_camera_native.supported(self.image)
        capture_callback = animation_capture_native.supported(self.image)
        start = (base + self.image.size + 0xffff) & ~0xffff
        memory = None
        for address in range(start, start + 0x4000000, 0x10000):
            size = H1_OBJECT_ALLOCATION if p.game == 'halo1' else reach_object_batch.ALLOCATION if movement_callback else 0x7000 if capture_callback else 0x3000 if camera_callback else 0x2000
            memory = self.k.VirtualAllocEx(self.h, address, size, 0x3000, 4)
            if memory:
                break
        if not memory:
            raise OSError('Cannot allocate HaloScript connection bootstrap')
        self.state = memory + 0x1000
        if p.game == 'halo1':
            from .halo1_remote_patch import install
            install(self, memory)
            return
        if p.game == 'halo2':
            if memory + 0x2000 > 1 << 32:
                raise OSError('H2 HaloScript allocation is outside the 32-bit address space')
            from .halo2_remote_patch import install
            install(self, port, memory)
            return
        rtl = C.cast(C.WinDLL('ntdll').RtlAddFunctionTable, C.c_void_p).value
        if self.read(rtl, 32) != C.string_at(rtl, 32):
            raise OSError('System DLL mapping differs in child process')
        if p.game in {'halo3', 'halo3odst'}:
            from .halo3_remote_patch import install
            install(self, port, memory, rtl)
            return
        from . import object_imposter_native
        snapshot_callback = object_imposter_native.supported(self.image)
        extra_callbacks = snapshot_callback or movement_callback or camera_callback
        unwind_count = 6 if movement_callback else 4 if snapshot_callback else 2
        own_unwind_count = unwind_count + int(camera_callback) + int(capture_callback)
        from . import sapien_sync_native
        sapien_sync_native.install(self)
        extra_records = getattr(self, '_object_unwind_records', ())
        code = bootstrap(p, base, memory, rtl, unwind_table=0x1a00,
                         unwind_count=own_unwind_count + len(extra_records) + int(movement_callback),
                         model_update=getattr(self, '_object_update_callback', 0),
                         editor_update=getattr(self, 'sapien_sync_callback', 0))
        self.write(memory, code)
        rel = memory - base
        bootstrap_unwind = 0x1160 if extra_callbacks else 0x1120
        reply_unwind = 0x1170 if extra_callbacks else 0x1140
        self.write(memory + 0x1100, struct.pack('<III', rel, rel + len(code), rel + bootstrap_unwind))
        self.write(memory + bootstrap_unwind, bytes.fromhex('01 04 01 00 04 42 00 00'))
        self.write(self.state, struct.pack('<I', 0x80000001))
        self.write(memory + 0x1200, struct.pack('<I12xHH4x', 0x7f000001, port, 4))
        self.write(memory + 0x1500, b'foundry_remote\0')
        if p.allowlist:
            self.write(memory + 0x1300, self.read(base + p.allowlist, 37 * 8)
                       + bytes.fromhex('7f 00 00 01 ff ff ff ff'))
            lea = p.allowlist_prefix or (b'\x48\x8d\x15' if p.play else b'\x48\x8d\x05')
            self.patch(base + p.allowlist_lea,
                       lea + struct.pack('<i', p.allowlist + p.allowlist_bias - p.allowlist_lea - 7),
                       lea + struct.pack('<i', memory + 0x1300 + p.allowlist_bias - base - p.allowlist_lea - 7))
            self.patch(base + p.allowlist_count, b'\x25', b'\x26')
        for site in (p.read_assert, p.write_assert):
            self.patch(base + site, b'\xe8' + struct.pack('<i', p.assertion - site - 5), b'\x90' * 5)
        original = b'\x89\x4c\x24' + bytes([p.result_offset + 4]) + b'\x83\xfa\x0b'
        result = b'\x89\x54\x24' + bytes([p.result_offset]) + original
        result += b'\xe9' + struct.pack('<i', base + p.result_site + 7 - memory - 0x800 - len(result) - 5)
        self.write(memory + 0x800, result)
        self.write(memory + 0x110c, struct.pack('<III', rel + 0x800, rel + 0x800 + len(result), rel + reply_unwind))
        self.write(memory + reply_unwind, b'\x21\x00\x00\x00' + self.image.runtime_function(p.result_site))
        self.patch(base + p.result_site, original,
                   b'\xe9' + struct.pack('<i', memory + 0x800 - base - p.result_site - 5) + b'\x90\x90')
        if p.framed_branch:
            # 2AMP's raw-text autodetection misclassifies a split initial >RCN.
            # This Foundry-owned connection always uses the native framed parser.
            offset = self.image.offset(p.framed_branch)
            original = self.image.data[offset:offset + 6]
            if original[:2] != b'\x0f\x85':
                raise ValueError('Unexpected remote-command parser branch')
            self.patch(base + p.framed_branch, original, b'\x90\xe9' + original[2:])
        if p.game == 'reach':
            for offset, replacement, original in patch_records(self.image.data):
                self.patch(base + self.image.rva(offset), original, replacement)
        if snapshot_callback:
            object_imposter_native.install(self, memory)
        if movement_callback:
            mantini_native.install(self, memory)
            reach_object_batch.install(self, memory)
            from ..mantini import mantini_spatial_native
            mantini_spatial_native.install(self, memory)
        if camera_callback:
            debug_camera_native.install(self, memory, unwind_slot=unwind_count)
        if capture_callback:
            animation_capture_native.install(self, memory, unwind_slot=unwind_count + int(camera_callback))
        records = list(struct.iter_unpack('<III', self.read(memory + 0x1100, own_unwind_count * 12)))
        records.extend(extra_records)
        if movement_callback:
            records.append(self.reach_object_batch_unwind)
        records.sort()
        self.write(memory + 0x1a00, b''.join(struct.pack('<III', *record) for record in records))
        self.protect(memory, 0x1000, 0x20)
        self.check(self.k.FlushInstructionCache(self.h, memory, 0x1000))
        self.patch(base + p.update_call, b'\xe8' + struct.pack('<i', p.update - p.update_call - 5),
                   b'\xe8' + struct.pack('<i', memory - base - p.update_call - 5))

    def connect(self, enabled=True):
        with self._control_lock:
            self._generation = (self._generation + 1) & 0x7fffffff
            control = self._generation | (0x80000000 if enabled else 0)
            self.write(self.state, struct.pack('<I', control))

    def registration_failed(self):
        return self.read(self.state + 8, 1) == b'\x02'

    def next_request_id(self):
        # Retained across socket reconnects; only the session worker calls this.
        self._request_id += 1
        if self._request_id >= 1 << 64:
            raise RuntimeError('HaloScript request IDs exhausted; relaunch the tool')
        return self._request_id

    def script_reply(self, *, accept_started=False):
        from .halo3_remote_command import read_reply
        return read_reply(self.read, self.state + 0x800, accept_started=accept_started)

    def dropped_objects(self):
        if self.image.profile.game != 'reach':
            from .dropped_object_native import history
            return history(self)
        address = self.base + DROPPED_OBJECT_TABLES[self.image.profile.tool]
        previous = self.read(address, 260)
        for _ in range(4):
            current = self.read(address, 260)
            if current == previous:
                cursor = struct.unpack_from('<I', current, 256)[0]
                if cursor >= 32:
                    raise RuntimeError('Invalid dropped-object history')
                return tuple(struct.iter_unpack('<II', current[:256])), cursor
            previous = current
        raise RuntimeError('Dropped-object history is changing; try again')

    def bind_script_object(self, request_id, datum, epoch=None):
        from .dropped_object_native import arm_binding
        arm_binding(self, request_id, datum, epoch)

    def clear_script_object(self):
        from .dropped_object_native import clear_binding
        clear_binding(self)

    def model_context(self):
        if self.image.profile.game == 'halo1':
            from .halo1_remote_patch import model_context
            return model_context(self)
        from types import SimpleNamespace
        from .scenario_live import loaded_map
        from .dropped_object_native import CONTEXT
        game = self.image.profile.game
        loaded = loaded_map(SimpleNamespace(process=self, protocol=SimpleNamespace(game=game)))
        if not loaded.name or not loaded.address:
            raise RuntimeError('No scenario is loaded')
        memory = getattr(self, '_model_memory', None)
        epoch = struct.unpack('<I', self.read(memory + CONTEXT + 12, 4))[0] if memory is not None else 0
        return loaded.name, loaded.datum, loaded.address, epoch

    def dropped_tag_name(self, datum):
        from types import SimpleNamespace
        from .scenario_live import loaded_map
        return loaded_map(SimpleNamespace(process=self, protocol=SimpleNamespace(game=self.image.profile.game)),
                          tag_datum=datum).name

    def poll(self):
        code = self.api.GetExitCodeProcess(self.h)
        return None if code == 259 else code

    def terminate(self):
        """Owned-child cleanup/replacement only; never ordinary disconnect."""
        if self.h and self.poll() is None:
            self.api.TerminateProcess(self.h, 1)

    def release_parent_lifetime(self):
        if self._release_parent_lifetime is not None:
            self._release_parent_lifetime()
            self._release_parent_lifetime = None

    def close(self):
        if getattr(self,'_game_view_visibility',None) is not None:self._game_view_visibility.close()
        for name in ('thread', 'h'):
            handle = getattr(self, name, None)
            if handle:
                self.api.CloseHandle(handle)
                setattr(self, name, None)
