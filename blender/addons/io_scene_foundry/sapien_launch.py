"""Scenario selection in verified, owned, suspended legacy Sapien children.

H1 needs a startup selection hook. H2/H3/ODST have native argument loaders but
pass the raw WinMain tail (including quotes and directory switches) to them.
Only the startup call is redirected; subsequent File > Open remains native.
"""
from dataclasses import dataclass
import ctypes as C
from ctypes import wintypes as W
import hashlib
from pathlib import Path
import struct


@dataclass(frozen=True)
class Profile:
    game: str
    tool: str
    bits: int
    call: int
    target: int


# Whole-file SHA-256 -> profile. All addresses are RVAs, including x86 builds.
PROFILES = {
    '44b1208d8c663d22654072664007e2ddcbe781bd738525ddd164125757dde4c8':
        Profile('halo1', 'sapien', 32, 0x3C417, 0x2C690),
    '9bc9bf6e325b84ba055f744b34c0e1104b0bb34de5d3ad9afe381af0c6549cfe':
        Profile('halo2', 'sapien', 32, 0x5D0D2, 0x4A76E),
    'ada90269ad2952e9c05b1b58ff731fd6674fffff24368f27c64a37a27d5386da':
        Profile('halo2', 'sapien', 32, 0x794A4, 0x61200),
    'd1a233d039551520225dbe3a2d97fa3d676c52a4b706094a2a677577b26cd8d1':
        Profile('halo3', 'sapien', 64, 0x9F70E, 0x86DF0),
    '631e357ed37ca4c5b3aec450679646749619a9aa3ce04d8570abf15e7929cf1d':
        Profile('halo3', 'sapien_play', 64, 0x9BC06, 0x832F0),
    'ecc54b409fd2c35c32d76598b8bdf7119150f2ebac559242daf884fe527d8f1c':
        Profile('halo3odst', 'sapien', 64, 0xABBAE, 0x93350),
    'c05d0d6958ec69e93b3c04f65160ec97a2ae45c72481f4e4d515796f3293cb35':
        Profile('halo3odst', 'sapien_play', 64, 0xA7846, 0x8EFF0),
}


@dataclass(frozen=True)
class ScenarioPlan:
    profile: Profile
    size: int
    scenario_path: str
    path_bytes: bytes
    original: bytes


def _branch(opcode, source, target):
    return opcode + struct.pack('<i', target - source - 5)


def prepare(executable, game, tool, scenario, tags_directory):
    """Return None for unknown builds; reject paths the native loader cannot use.

    The caller keeps the picker/clipboard fallback for either case. Validate
    before starting a child or writing its memory. No third-party PE library is
    needed at runtime.
    """
    if not scenario:
        return None
    data = Path(executable).read_bytes()
    p = PROFILES.get(hashlib.sha256(data).hexdigest())
    if p is None or (p.game, p.tool) != (game, tool):
        return None
    resolved = Path(scenario).resolve()
    tags = Path(tags_directory).absolute()
    resolved_tags = tags.resolve()
    if not resolved.is_file() or resolved.suffix.lower() != '.scenario':
        raise ValueError('The selected scenario file does not exist')
    if not resolved.is_relative_to(resolved_tags):
        raise ValueError('The selected scenario is outside this project\'s tags folder')
    # Preserve the project's tags spelling when it is a directory junction.
    # H3/ODST's loader requires a path beginning with <working directory>\tags.
    path = tags / resolved.relative_to(resolved_tags)
    # The older loaders search for the literal lowercase extension. Windows
    # filesystems accept this spelling even if the file has an uppercase suffix.
    path = path.with_suffix('.scenario')
    try:
        encoded = str(path).encode('ascii')
        tag_name = str(path.relative_to(tags).with_suffix('')).encode('ascii')
    except UnicodeEncodeError as exc:
        # H3/ODST use ANSI shell APIs, while H1/H2 use different conversions.
        # Do not silently substitute characters or guess at their code pages.
        raise ValueError('Automatic scenario opening does not yet support non-ASCII paths in this Sapien build') from exc
    if len(encoded) >= 260 or len(tag_name) >= 256:
        raise ValueError('The scenario path exceeds Sapien\'s native path limit')
    if '.scenario' in str(path.parent):
        raise ValueError('This Sapien build cannot automatically open paths with .scenario in a folder name')

    pe = struct.unpack_from('<I', data, 0x3c)[0]
    size = struct.unpack_from('<I', data, pe + 80)[0]
    count = struct.unpack_from('<H', data, pe + 6)[0]
    table = pe + 24 + struct.unpack_from('<H', data, pe + 20)[0]
    sections = [struct.unpack_from('<IIII', data, table + i * 40 + 8) for i in range(count)]
    original = _branch(b'\xe8', p.call, p.target)
    offset = next((raw + p.call - va for _, va, length, raw in sections
                   if va <= p.call and p.call + len(original) <= va + length), -1)
    if offset < 0 or data[offset:offset + len(original)] != original:
        raise ValueError('Sapien startup instruction mismatch')
    return ScenarioPlan(p, size, str(path), encoded + b'\0', original)


def bootstrap(plan, base, memory):
    """Code page followed by a writable page containing path/conversion data."""
    p = plan.profile
    path = memory + 0x1400
    if p.game != 'halo1':
        # Tail-call: retain the native return address and x64 shadow space.
        code = (b'\x48\xb9' + struct.pack('<Q', path) if p.bits == 64
                else b'\xc7\x44\x24\x04' + struct.pack('<I', path))
        return code + _branch(b'\xe9', memory + len(code), base + p.target)

    def word(value):
        return struct.pack('<I', value)

    group, tag = memory + 0x1100, memory + 0x1200
    code = bytearray(b'\x56\x57')  # Preserve ESI and EDI.
    code += b'\x68' + word(tag) + b'\xba' + word(group) + b'\xb9' + word(path)
    code += _branch(b'\xe8', memory + len(code), base + 0x968B0)
    code += b'\x83\xc4\x04\x84\xc0'
    failure1 = len(code)
    code += b'\x0f\x84' + b'\0' * 4
    code += b'\x81\x3d' + word(group) + word(0x73636e72)  # scnr
    failure2 = len(code)
    code += b'\x0f\x85' + b'\0' * 4
    for rva in (0x4AD6E7C, 0x4E72B20):
        code += b'\xbe' + word(tag) + b'\xbf' + word(base + rva)
        code += b'\xb9\x00\x01\x00\x00\xf3\xa4'
    code += b'\xb9' + word(base + 0x4AD6E7C)
    code += _branch(b'\xe8', memory + len(code), base + 0xD8F80)
    code += b'\xc6\x05' + word(base + 0x4AD8D39) + b'\0'
    code += b'\xc7\x05' + word(base + 0x4AD8D40) + b'\0' * 4
    code += b'\xc6\x05' + word(base + 0x4E72B1D) + b'\x01'
    code += b'\x5f\x5e\xc3'
    fallback = len(code)
    code += b'\x5f\x5e\x33\xc9'  # Original startup picker argument: false.
    code += _branch(b'\xe9', memory + len(code), base + p.target)
    for fixup in (failure1, failure2):
        struct.pack_into('<i', code, fixup + 2, fallback - fixup - 6)
    return bytes(code)


def apply(plan, base, *, read, write, protect, allocate, flush):
    """Apply only before the launch owner resumes its newly created child."""
    site = base + plan.profile.call
    if read(site, len(plan.original)) != plan.original:
        raise ValueError('Sapien startup changed in memory')
    start = (base + plan.size + 0xffff) & ~0xffff
    memory = None
    for address in range(start, start + 0x4000000, 0x10000):
        if plan.profile.bits == 32 and address + 0x2000 > 2**32:
            break
        memory = allocate(address, 0x2000)
        if memory:
            break
    if not memory:
        raise OSError('Could not allocate Sapien scenario launch data')
    if (plan.profile.bits == 32 and memory + 0x2000 > 2**32
            or not -(2**31) <= memory - site - 5 < 2**31):
        raise OSError('Sapien scenario launch allocation is out of range')
    code = bootstrap(plan, base, memory)
    if len(code) >= 0x1000 or len(plan.path_bytes) > 260:
        raise ValueError('Sapien scenario launch allocation is too small')
    write(memory, code)
    write(memory + 0x1100, b'\xff' * 4)
    write(memory + 0x1200, b'\0' * 256)
    write(memory + 0x1400, plan.path_bytes)
    protect(memory, 0x1000, 0x20)  # PAGE_EXECUTE_READ; data remains writable.
    previous = protect(site, len(plan.original), 0x40)
    try:
        write(site, _branch(b'\xe8', site, memory))
    finally:
        protect(site, len(plan.original), previous)
    flush()


def install(handle, base, plan):
    """The launch owner terminates this incomplete child on any failure."""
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
            raise OSError('Could not verify Sapien startup')
        return buf.raw

    def write(address, data):
        done = C.c_size_t()
        if not k.WriteProcessMemory(handle, address, data, len(data), C.byref(done)) or done.value != len(data):
            raise OSError('Could not write Sapien scenario launch data')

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
