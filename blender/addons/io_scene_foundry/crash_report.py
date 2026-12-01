"""Attach crash diagnostics to newly created, still-suspended editing-kit children.

The helper owns the Windows debug loop, not Blender's UI thread. It passes
exceptions to the application and survives Blender closing. No executable on
disk is changed. Runtime diagnostic breakpoints are checked against the image.
"""
import ctypes
from ctypes import wintypes
from functools import lru_cache
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile
from uuid import uuid4


# Temporarily disabled; keep the implementation for a future re-enable.
ENABLED = False

_NATIVE = Path(__file__).parent / 'native'
_warned = set()


@lru_cache(maxsize=64)
def _image_plan(path, size, modified):
    """Find instructions that print the engine's fatal diagnostics.

    Match complete strings and their actual references in executable sections.
    These sites run inside the fatal reporter, including its missing-map path.
    They require no private symbols or fixed addresses for a particular build.
    """
    data = Path(path).read_bytes()
    pe = struct.unpack_from('<I', data, 0x3c)[0]
    if data[:2] != b'MZ' or data[pe:pe + 4] != b'PE\0\0':
        raise ValueError('Not a Windows executable')
    machine = struct.unpack_from('<H', data, pe + 4)[0]
    if machine not in (0x14c, 0x8664):
        raise ValueError('Unsupported executable architecture')
    bits = 64 if machine == 0x8664 else 32
    optional = pe + 24
    image_base = struct.unpack_from('<Q' if bits == 64 else '<I', data,
                                    optional + (24 if bits == 64 else 28))[0]
    table = optional + struct.unpack_from('<H', data, pe + 20)[0]
    sections = []
    for i in range(struct.unpack_from('<H', data, pe + 6)[0]):
        entry = table + i * 40
        _, virtual, raw_size, raw = struct.unpack_from('<IIII', data, entry + 8)
        flags = struct.unpack_from('<I', data, entry + 36)[0]
        if raw + raw_size > len(data):
            raise ValueError('Executable section is truncated')
        sections.append((raw, raw_size, virtual, flags))

    def rva(offset):
        return next(virtual + offset - raw for raw, length, virtual, _ in sections
                    if raw <= offset < raw + length)

    # x64 kits share stack-walk diagnostics; x86 kits print fatal assertions
    # directly. Deliberately exclude generic warnings and third-party asserts.
    markers = (rb'(?:crash: )?beginning stack walk ' if bits == 64 else
               rb'### ASSERTION FAILED:|EXCEPTION \(that\x27s all I know!\)|'
               rb'EXCEPTION %s in %s,#%d: %s|EXCEPTION halt|FATAL ERROR!')
    targets = set()
    for match in re.finditer(rb'[\x09\x0a\x0d\x20-\x7e]{8,}\0', data):
        if re.search(markers, match.group()):
            targets.add(rva(match.start()))
    sites = []
    pattern = rb'[\x48\x4c]\x8d[\x05\x0d\x15\x1d\x25\x2d\x35\x3d]....' if bits == 64 else rb'\x68....'
    for raw, length, virtual, flags in sections:
        if not flags & 0x20000000:  # IMAGE_SCN_MEM_EXECUTE
            continue
        for match in re.finditer(b'(?=(' + pattern + b'))', data[raw:raw + length], re.S):
            instruction = match.group(1)
            site = virtual + match.start()
            target = (site + 7 + struct.unpack_from('<i', instruction, 3)[0] if bits == 64
                      else struct.unpack_from('<I', instruction, 1)[0] - image_base)
            if target in targets:
                sites.append((site, instruction.hex()))
    # Refuse an ambiguous image rather than instrumenting an unbounded number
    # of matches. Exceptions remain available even without diagnostic sites.
    return bits, tuple(sites) if len(sites) <= 128 else ()


def image_plan(executable):
    path = Path(executable).resolve()
    stat = path.stat()
    return _image_plan(str(path), stat.st_size, stat.st_mtime_ns)


def _warning(error):
    message = str(error)
    if message not in _warned:
        _warned.add(message)
        print(f'Foundry crash reporting unavailable: {message}')


class Monitor:
    def __init__(self, helper, stop_event, kernel):
        self.helper = helper
        self.stop_event = stop_event
        self.kernel = kernel

    def finish(self):
        """Allow the final report to finish without delaying a UI poll."""
        try:
            self.helper.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass

    def stop(self):
        """Detach on an incomplete launch, restoring diagnostic breakpoints."""
        self.kernel.SetEvent(self.stop_event)
        self.finish()

    def __del__(self):
        # Dropping the Python process wrapper must not detach a running editor.
        # The native helper retains its own stop handle until the child exits.
        if self.stop_event:
            self.kernel.CloseHandle(self.stop_event)
            self.stop_event = None


def start(pid, executable, cwd, output=None):
    """Best-effort diagnostics; failure must not prevent a normal tool launch."""
    if not ENABLED or os.name != 'nt':
        return None
    ready = stop = None
    helper = None
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateEventW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateEventW.restype = wintypes.HANDLE
    kernel.SetEvent.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.WaitForMultipleObjects.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
                                             wintypes.BOOL, wintypes.DWORD)
    kernel.WaitForMultipleObjects.restype = wintypes.DWORD
    try:
        bits, sites = image_plan(executable)
        native = _NATIVE / ('foundry_crash_report_x86.exe' if bits == 32 else 'foundry_crash_report.exe')
        if not native.is_file():
            raise OSError(f'{native.name} is missing; rebuild the Foundry native helpers')
        token = f'Local\\FoundryCrash-{os.getpid()}-{pid}-{uuid4().hex}'
        ready = kernel.CreateEventW(None, True, False, token + '-ready')
        stop = kernel.CreateEventW(None, True, False, token + '-stop')
        if not ready or not stop:
            raise ctypes.WinError(ctypes.get_last_error())
        command = [str(native), '--pid', str(pid), '--ready', token + '-ready',
                   '--stop', token + '-stop', '--image', str(Path(executable).resolve()),
                   '--reports', str(Path(tempfile.gettempdir()) / 'Foundry' / 'crashes')]
        for site, original in sites:
            command.extend(('--site', f'{site:x}:{original}'))
        helper = subprocess.Popen(command, cwd=cwd, stdin=subprocess.DEVNULL,
                                  stdout=output if output is not None else subprocess.DEVNULL,
                                  stderr=subprocess.STDOUT, creationflags=0x08000000,
                                  close_fds=True)
        handles = (wintypes.HANDLE * 2)(ready, int(helper._handle))
        result = kernel.WaitForMultipleObjects(2, handles, False, 5000)
        if result != 0:
            raise OSError('the crash helper could not attach to the new process')
        monitor = Monitor(helper, stop, kernel)
        stop = None  # Ownership transfers only after the attachment succeeds.
        return monitor
    except BaseException as error:
        if stop:
            kernel.SetEvent(stop)
        if helper:
            try:
                helper.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass  # Never kill an attached debugger with live breakpoints.
        if not isinstance(error, Exception):
            raise
        _warning(error)
        return None
    finally:
        for event in (ready, stop):
            if event:
                kernel.CloseHandle(event)
