"""Foundry provenance in supported tools' displayed versions, in memory only."""
from dataclasses import dataclass
import ctypes as C
from ctypes import wintypes as W
import hashlib
from pathlib import Path
import struct

from foundry_runtime.build_metadata import display_date_time, read_build_time
from foundry_runtime.build_version_data import PROFILES

LABEL = b' foundry build\0'


@dataclass(frozen=True)
class VersionPlan:
    size: int
    records: tuple  # (RVA, original bytes, replacement bytes)
    label: tuple | None = None  # (RVA, original RIP-relative LEA)


def prepare(path, game, tool, *, built_at=None):
    if tool not in {'tag_test', 'tag_play', 'sapien', 'sapien_play'}:
        raise ValueError('Foundry build labels apply only to TagTest and Sapien')
    if built_at is None:
        try:
            built_at = read_build_time()
        except (OSError, ValueError, KeyError, TypeError):
            return None  # Incomplete build metadata must not prevent launching.
    if built_at is None:
        return None
    data = Path(path).read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if game == 'reach' and digest not in PROFILES:
        from foundry_runtime.reach_runtime_patches import identify_build
        try:
            digest = identify_build(data).sha256
        except ValueError:
            pass
    p = PROFILES.get(digest)
    if p is None or (p['game'], p['tool']) != (game, tool):
        return None  # Cosmetic provenance never guesses at an unknown image.
    date, time = display_date_time(built_at)
    records = []

    def field(rva, original, replacement):
        old, new = original.encode('ascii') + b'\0', replacement.encode('ascii') + b'\0'
        if len(new) > len(old):
            raise ValueError('Foundry version text exceeds its native field')
        records.append((rva, old, new.ljust(len(old), b'\0')))

    if 'full' in p:
        rva, original = p['full']
        prefix = original.split('untracked version', 1)[0]
        field(rva, original, f'{prefix}foundry build {date} {time}')
    else:
        field(*p['date'], date)
        field(*p['time'], time)
    label = (p['label'][0], bytes.fromhex(p['label'][1])) if 'label' in p else None

    pe = struct.unpack_from('<I', data, 0x3c)[0]
    size = struct.unpack_from('<I', data, pe + 80)[0]
    count = struct.unpack_from('<H', data, pe + 6)[0]
    table = pe + 24 + struct.unpack_from('<H', data, pe + 20)[0]
    sections = [struct.unpack_from('<IIII', data, table + i * 40 + 8) for i in range(count)]
    sites = [(rva, old) for rva, old, _ in records] + ([label] if label else [])
    for rva, expected in sites:
        offset = next((raw + rva - va for _, va, length, raw in sections
                       if va <= rva and rva + len(expected) <= va + length), -1)
        if offset < 0 or data[offset:offset + len(expected)] != expected:
            raise ValueError('Native build version field mismatch')
    return VersionPlan(size, tuple(records), label)


def apply(plan, base, *, read, write, protect, allocate, flush):
    """Checked writes to an owned suspended child; callbacks also allow offline tests."""
    records = list(plan.records)
    sites = [(rva, old) for rva, old, _ in records] + ([plan.label] if plan.label else [])
    for rva, expected in sites:
        if read(base + rva, len(expected)) != expected:
            raise ValueError('Native build version changed in memory')
    if plan.label:
        # Some Sapien play strings have no spare padding. Allocate a separate
        # read-only label instead of overwriting their adjacent format strings.
        start = (base + plan.size + 0xffff) & ~0xffff
        memory = next((result for address in range(start, start + 0x4000000, 0x10000)
                       if (result := allocate(address, 0x1000))), None)
        if memory is None:
            raise OSError('Could not allocate the Foundry build label')
        write(memory, LABEL)
        protect(memory, 0x1000, 2)  # PAGE_READONLY; never executable.
        rva, original = plan.label
        replacement = original[:3] + struct.pack('<i', memory - base - rva - 7)
        records.append((rva, original, replacement))
    for rva, original, replacement in records:
        address = base + rva
        previous = protect(address, len(original), 0x40)
        try:
            write(address, replacement)
        finally:
            protect(address, len(original), previous)
    flush()


def install(handle, base, plan):
    """Called before ResumeThread. The launch owner handles failure cleanup."""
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
            raise OSError('Could not verify native build version')
        return buf.raw

    def write(address, data):
        done = C.c_size_t()
        if not k.WriteProcessMemory(handle, address, data, len(data), C.byref(done)) or done.value != len(data):
            raise OSError('Could not write the Foundry build label')

    def protect(address, count, mode):
        old = W.DWORD()
        if not k.VirtualProtectEx(handle, address, count, mode, C.byref(old)):
            raise C.WinError(C.get_last_error())
        return old.value

    def flush():
        if not k.FlushInstructionCache(handle, None, 0):
            raise C.WinError(C.get_last_error())

    apply(plan, base, read=read, write=write, protect=protect,
          allocate=lambda address, count: k.VirtualAllocEx(handle, address, count, 0x3000, 4), flush=flush)
