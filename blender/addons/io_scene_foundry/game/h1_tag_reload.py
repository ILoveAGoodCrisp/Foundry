"""Watch loaded H1 shaders, sound environments and the active structure BSP.

Only the verified MCC build is patched, while suspended. Native work runs at
the outer editor loop, never on the Python watcher thread. The mailbox also
produces snapshots there, so Python does not walk a changing native tag array.
"""
import ctypes as C
from ctypes import wintypes as W
from dataclasses import dataclass
import hashlib
from pathlib import Path, PureWindowsPath
import struct
import threading
import time

SHA256 = '44b1208d8c663d22654072664007e2ddcbe781bd738525ddd164125757dde4c8'
CALL, UPDATE = 0xD8D40, 0xD7D90
TABLE, SCENARIO, SCENARIO_DATA = 0x4CFA98C, 0x5FBEC4, 0x49EE110
FIND, RELOAD = 0x998F0, 0x98170
BSP = int.from_bytes(b'sbsp', 'big')
BSP_INDEX, BSP_DATA = 0x5FBEC8, 0x49EE10C
CURRENT_BSP, DIRTY_ENTRY = 0x2CD50, 0x36B80
SWITCH_BSP = 0xB4480
# Position-independent prologue before the same-index comparison. Only our
# private entry skips that comparison. All ordinary Sapien calls stay intact.
SWITCH_PREFIX = bytes.fromhex('55 8b ec 83 e4 f8 83 ec 1c 53 66 8b d1 c6 44 24 05 00 56 57 66 89 54 24 0e')
EDITOR_TAG, SELECTED_BLOCK = 0x4AD8D78, 0x4AD8D54
CLEAR_SELECTION, REBUILD_BSP = 0x2D5B0, 0x1B800
EDITOR_WINDOWS, NOTIFY_WINDOW = 0x4AD8EE0, 0x49D450
GET_TICK_COUNT = 0x49D184  # verified imported GetTickCount pointer
EXPIRED, REQUEST_LIFETIME_MS = 0xfffffffe, 500
DIRTY, FAILED = 0xfffffffd, 0xffffffff
# Only the shader and sound environment groups use native tag_reload.
GROUPS = {
    int.from_bytes(code.encode('ascii'), 'big'): extension for code, extension in (
        ('senv', 'shader_environment'), ('soso', 'shader_model'),
        ('schi', 'shader_transparent_chicago'), ('scex', 'shader_transparent_chicago_extended'),
        ('sotr', 'shader_transparent_generic'), ('swat', 'shader_transparent_water'),
        ('sgla', 'shader_transparent_glass'), ('smet', 'shader_transparent_meter'),
        ('spla', 'shader_transparent_plasma'), ('snde', 'sound_environment'),
        ('sbsp', 'scenario_structure_bsp'),
    )
}
CONTROL, NAME, RECORDS = 0x1000, 0x1100, 0x2000
RECORD_SIZE, MAX_RECORDS = 268, 4096
ALLOCATION = RECORDS + RECORD_SIZE * MAX_RECORDS
# Commands: 0 idle, 1 snapshot, 2 reload requested, 3 reload in progress.
# Control DWORDs: command, result, epoch, expected epoch, datum, group, count,
# previous table/scenario/data, stride, enabled, result epoch, request time. Command is
# published last; result epoch is latched with the snapshot, unlike live epoch.
_sessions = set()
_sessions_lock = threading.Lock()


def word(value):
    return struct.pack('<I', value)


def branch(opcode, source, target):
    return opcode + struct.pack('<i', target - source - 5)


@dataclass(frozen=True)
class Plan:
    size: int
    tags: Path


def prepare(executable, game, tool, tags):
    if (game, tool) != ('halo1', 'sapien'):
        return None
    data = Path(executable).read_bytes()
    if hashlib.sha256(data).hexdigest() != SHA256:
        return None
    root = Path(tags).resolve()
    if not root.is_dir():
        raise ValueError('H1 tag reload requires an existing tags folder')
    pe = struct.unpack_from('<I', data, 0x3c)[0]
    return Plan(struct.unpack_from('<I', data, pe + 80)[0], root)


def bootstrap(base, memory):
    """x86 dispatcher. Preserve the caller's state, then tail-call its update."""
    c = memory + CONTROL
    code, labels, fixups = bytearray(b'\x9c\x60\xfc'), {}, []

    def emit(data):
        code.extend(data)

    def jump(opcode, label):
        fixups.append((len(code) + len(opcode), label))
        emit(opcode + b'\0' * 4)

    def label(name):
        labels[name] = len(code)

    def call(rva):
        emit(branch(b'\xe8', memory + len(code), base + rva))

    emit(b'\x83\x3d' + word(c + 44) + b'\0')  # enabled
    jump(b'\x0f\x84', 'tail')
    # Track the loaded map even when there is no command. This invalidates
    # pending requests across unload/load, not just across periodic snapshots.
    for rva, offset in ((TABLE, 28), (SCENARIO, 32), (SCENARIO_DATA, 36)):
        emit(b'\xa1' + word(base + rva) + b'\x3b\x05' + word(c + offset))
        jump(b'\x0f\x84', f'same{offset}')
        emit(b'\xa3' + word(c + offset) + b'\xff\x05' + word(c + 8))
        label(f'same{offset}')
    emit(b'\x83\x3d' + word(c) + b'\0')
    jump(b'\x0f\x84', 'tail')
    emit(b'\x83\x3d' + word(c) + b'\x03')  # already executing, including UI callbacks
    jump(b'\x0f\x84', 'tail')
    emit(b'\xc7\x05' + word(c + 4) + word(0xffffffff))
    emit(b'\xc7\x05' + word(c + 24) + word(0))
    emit(b'\xa1' + word(c + 8) + b'\xa3' + word(c + 48))
    emit(b'\x83\x3d' + word(c + 36) + b'\0')
    jump(b'\x0f\x84', 'done')
    emit(b'\x83\x3d' + word(c + 32) + b'\xff')
    jump(b'\x0f\x84', 'done')
    emit(b'\xa1' + word(c + 28) + b'\x85\xc0')
    jump(b'\x0f\x84', 'done')
    emit(b'\x80\x78\x24\0')  # datum array valid
    jump(b'\x0f\x84', 'done')
    emit(b'\x83\x3d' + word(c) + b'\x01')
    jump(b'\x0f\x84', 'snapshot')
    emit(b'\x83\x3d' + word(c) + b'\x02')
    jump(b'\x0f\x85', 'done')
    emit(b'\xa1' + word(c + 8) + b'\x3b\x05' + word(c + 12))
    jump(b'\x0f\x85', 'done')
    emit(b'\xc7\x05' + word(c) + word(3))  # claim the file lease before checking age
    emit(b'\xff\x15' + word(base + GET_TICK_COUNT))
    emit(b'\x2b\x05' + word(c + 52) + b'\x3d' + word(REQUEST_LIFETIME_MS))
    jump(b'\x0f\x86', 'timely')
    emit(b'\xc7\x05' + word(c + 4) + word(EXPIRED))
    jump(b'\xe9', 'done')
    label('timely')
    emit(b'\x8b\x0d' + word(c + 20))
    for group in GROUPS:
        emit(b'\x81\xf9' + word(group))
        jump(b'\x0f\x84', 'find')
    jump(b'\xe9', 'done')
    label('find')
    emit(b'\xba' + word(memory + NAME))
    call(FIND)
    emit(b'\x83\xf8\xff')
    jump(b'\x0f\x84', 'done')
    emit(b'\x3b\x05' + word(c + 16))
    jump(b'\x0f\x85', 'done')
    emit(b'\x81\x3d' + word(c + 20) + word(BSP))
    jump(b'\x0f\x84', 'bsp')
    emit(b'\x8b\x0d' + word(c + 20) + b'\xba' + word(memory + NAME))
    call(RELOAD)
    emit(b'\xa3' + word(c + 4))
    jump(b'\xe9', 'done')

    label('bsp')
    # Recheck the active reference on the editor thread. A normal BSP switch
    # can change it without changing the scenario epoch.
    emit(b'\x0f\xbf\x35' + word(base + BSP_INDEX))  # esi = signed index
    emit(b'\x85\xf6')
    jump(b'\x0f\x88', 'done')
    emit(b'\x8b\x3d' + word(base + BSP_DATA) + b'\x85\xff')
    jump(b'\x0f\x84', 'done')
    call(CURRENT_BSP)
    emit(b'\x3b\x05' + word(c + 16))
    jump(b'\x0f\x85', 'done')
    # Same per-datum dirty flag as File > Switch BSP. Never save over the
    # newly compiled file or silently discard local edits.
    emit(b'\x50\x54')  # local datum, &datum (callee pops pointer)
    call(DIRTY_ENTRY)
    emit(b'\x59\x80\x38\x00')
    jump(b'\x0f\x84', 'clean')
    emit(b'\xc7\x05' + word(c + 4) + word(DIRTY))
    jump(b'\xe9', 'done')
    label('clean')
    # Clear selections pointing into the outgoing BSP before it is freed.
    # These are the four editable blocks checked by the editor at RVA 78DF0.
    for offset in (0x190, 0x1fc, 0x208, 0x1b4):
        emit(b'\x8d\x87' + word(offset) + b'\x3b\x05' + word(base + SELECTED_BLOCK))
        jump(b'\x0f\x84', 'deselect')
    jump(b'\xe9', 'switch')
    label('deselect')
    emit(b'\x6a\xff\x33\xd2\x83\xc9\xff')
    call(CLEAR_SELECTION)
    emit(b'\x83\xc4\x04')
    label('switch')
    emit(b'\x8b\xce')
    jump(b'\xe8', 'same_index')
    emit(b'\x84\xc0')
    jump(b'\x0f\x84', 'done')
    call(CURRENT_BSP)
    emit(b'\x83\xf8\xff')
    jump(b'\x0f\x84', 'done')
    emit(b'\x8b\xf0')  # replacement datum, generally a different salt
    emit(b'\x8b\x0d' + word(c + 16) + b'\x3b\x0d' + word(base + EDITOR_TAG))
    jump(b'\x0f\x85', 'rebuild')
    emit(b'\xa3' + word(base + EDITOR_TAG))
    label('rebuild')
    # Mirror the editor's post-switch rebuild and window notifications.
    # Omit its camera teleport so the current view stays in place.
    call(REBUILD_BSP)
    for index in (0, 1, 3):
        emit(b'\xa1' + word(base + EDITOR_WINDOWS + index * 4) + b'\x85\xc0')
        jump(b'\x0f\x84', f'no_window{index}')
        emit(b'\x6a\x00\x6a\x00\x68' + word(0x7ed) + b'\x50')
        emit(b'\xff\x15' + word(base + NOTIFY_WINDOW))
        label(f'no_window{index}')
    emit(b'\x89\x35' + word(c + 4))
    jump(b'\xe9', 'done')
    label('same_index')
    emit(SWITCH_PREFIX)
    # Resume at the signed index and bounds checks, keeping normal teardown,
    # disk load, collision setup and all map lifecycle callbacks.
    emit(branch(b'\xe9', memory + len(code), base + SWITCH_BSP + 0x26))

    label('snapshot')
    emit(b'\x0f\xb7\x50\x22\x81\xfa' + word(0x124))
    jump(b'\x0f\x82', 'done')
    emit(b'\x81\xfa' + word(0x400))
    jump(b'\x0f\x87', 'done')
    emit(b'\x89\x15' + word(c + 40))
    emit(b'\x0f\xb7\x68\x2e\x81\xfd' + word(0x8000))
    jump(b'\x0f\x87', 'done')
    emit(b'\x8b\x70\x34\x03\xf0\x33\xdb\xbf' + word(memory + RECORDS))
    label('next')
    emit(b'\x3b\xdd')  # index < high water
    jump(b'\x0f\x83', 'snapshot_done')
    emit(b'\x81\x3d' + word(c + 24) + word(MAX_RECORDS))
    jump(b'\x0f\x83', 'snapshot_done')
    emit(b'\x66\x83\x3e\0')
    jump(b'\x0f\x84', 'skip')
    emit(b'\xf6\x46\x02\x0c')  # skip reloading and staging instances
    jump(b'\x0f\x85', 'skip')
    emit(b'\x8b\x86\x04\x01\0\0')
    for group in GROUPS:
        emit(b'\x3d' + word(group))
        jump(b'\x0f\x84', 'active_bsp' if group == BSP else 'copy')
    jump(b'\xe9', 'skip')
    label('active_bsp')
    emit(b'\xa1' + word(base + BSP_DATA) + b'\x85\xc0')
    jump(b'\x0f\x84', 'skip')
    emit(b'\x3b\x86\x1c\x01\0\0')  # tag root == active BSP root
    jump(b'\x0f\x85', 'skip')
    label('copy')
    emit(b'\x56\x0f\xb7\x06\xc1\xe0\x10\x0b\xc3\xab')
    emit(b'\x8b\x86\x04\x01\0\0\xab\x8b\x86\x1c\x01\0\0\xab')
    emit(b'\x83\xc6\x04\xb9\x40\0\0\0\xf3\xa5\x5e')
    emit(b'\xff\x05' + word(c + 24))
    label('skip')
    emit(b'\x43\x03\x35' + word(c + 40))
    jump(b'\xe9', 'next')
    label('snapshot_done')
    emit(b'\xc7\x05' + word(c + 4) + word(0))
    label('done')
    emit(b'\xc7\x05' + word(c) + word(0))  # acknowledgement published last
    label('tail')
    emit(b'\x61\x9d')
    emit(branch(b'\xe9', memory + len(code), base + UPDATE))
    for offset, target in fixups:
        struct.pack_into('<i', code, offset, labels[target] - offset - 4)
    assert len(code) < CONTROL
    return bytes(code)


@dataclass(frozen=True)
class Tag:
    epoch: int
    datum: int
    group: int
    name: str

    def file(self, root):
        name = PureWindowsPath(self.name)
        if (self.group not in GROUPS or not self.name or len(self.name.encode('ascii')) >= 256
                or ':' in self.name or '\0' in self.name or name.drive or name.root
                or any(part in ('.', '..') for part in name.parts)):
            raise ValueError('Invalid native tag name')
        path = root.joinpath(*name.parts).with_name(name.name + '.' + GROUPS[self.group])
        # Resolve junctions before watching; never follow a tag out of this kit.
        if not path.resolve().is_relative_to(root):
            raise ValueError('Native tag is outside the project tags folder')
        return path


def signature(path):
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size, stat.st_ino
    except OSError:
        return None


def fingerprint(path, group):
    """Reject incomplete headers and files that changed during the read."""
    before = signature(path)
    limit = (256 if group == BSP else 16) * 1024 * 1024
    if before is None or not 68 <= before[1] <= limit:
        return None
    try:
        with path.open('rb') as stream:
            header = stream.read(64)
            if (header[36:40] != group.to_bytes(4, 'big') or header[60:64] != b'blam'
                    or header[44:48] != b'\0\0\0\x40'):
                return None
            digest = hashlib.sha256(header)
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
            if stream.tell() != before[1] or signature(path) != before:
                return None
    except OSError:
        return None
    return digest.digest()


def validate_file(path, group, digest):
    """Parse the complete classic tag before allowing Sapien to consume it.

    Uses Foundry's existing tag reader, without Blender state or tag writes.
    A valid header alone does not rule out an interrupted body/block save.
    """
    from blam_tags import BlamTagsError, TagFile
    schema = Path(__file__).resolve().parents[1] / 'tags/definitions/haloce_mcc' / (GROUPS[group] + '.json')
    try:
        TagFile.read_classic(path, schema)
    except (OSError, ValueError, RuntimeError, BlamTagsError):
        return False
    return fingerprint(path, group) == digest


@dataclass
class WatchedFile:
    path: Path
    stamp: object
    digest: object
    changed_at: float
    pending: bool = False


class Changes:
    """Debounce each loaded tag independently; incomplete headers stay pending."""
    def __init__(self, root, settle=0.75):
        self.root, self.settle, self.files = root, settle, {}

    def poll(self, tags, now):
        self.files = {tag: value for tag, value in self.files.items() if tag in tags}
        ready = []
        for tag in tags:
            try:
                path = tag.file(self.root)
            except (ValueError, UnicodeError, OSError):
                continue
            stamp = signature(path)
            watched = self.files.get(tag)
            if watched is None:
                digest = fingerprint(path, tag.group)
                self.files[tag] = WatchedFile(path, stamp, digest, now, digest is None)
            elif stamp != watched.stamp:
                watched.stamp, watched.changed_at = stamp, now
                watched.pending = True
            elif watched.pending and stamp is not None and now - watched.changed_at >= self.settle:
                digest = fingerprint(path, tag.group)
                if digest is not None and digest != watched.digest:
                    ready.append((tag, digest))
                elif digest is not None:
                    watched.pending = False
        return ready

    def completed(self, tag, digest, replacement=None):
        if tag in self.files:
            watched = self.files.pop(tag)
            watched.digest = digest
            watched.pending = False
            # Keep the accepted stamp across the datum change. A second save
            # before the next snapshot must not become the new baseline.
            self.files[replacement or tag] = watched


class Memory:
    """One duplicated process handle owned exclusively by the watcher."""
    def __init__(self, handle):
        self.k = C.WinDLL('kernel32', use_last_error=True)
        signatures = (
            ('GetCurrentProcess', [], W.HANDLE),
            ('GetTickCount', [], W.DWORD),
            ('CreateFileW', [W.LPCWSTR, W.DWORD, W.DWORD, C.c_void_p, W.DWORD, W.DWORD, W.HANDLE], W.HANDLE),
            ('DuplicateHandle', [W.HANDLE, W.HANDLE, W.HANDLE, C.POINTER(W.HANDLE), W.DWORD, W.BOOL, W.DWORD], W.BOOL),
            ('CloseHandle', [W.HANDLE], W.BOOL),
            ('WaitForSingleObject', [W.HANDLE, W.DWORD], W.DWORD),
            ('ReadProcessMemory', [W.HANDLE, C.c_void_p, C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)], W.BOOL),
            ('WriteProcessMemory', [W.HANDLE, C.c_void_p, C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)], W.BOOL),
            ('VirtualAllocEx', [W.HANDLE, C.c_void_p, C.c_size_t, W.DWORD, W.DWORD], C.c_void_p),
            ('VirtualProtectEx', [W.HANDLE, C.c_void_p, C.c_size_t, W.DWORD, C.POINTER(W.DWORD)], W.BOOL),
            ('FlushInstructionCache', [W.HANDLE, C.c_void_p, C.c_size_t], W.BOOL),
        )
        for name, args, result in signatures:
            fn = getattr(self.k, name)
            fn.argtypes, fn.restype = args, result
        current, duplicate = self.k.GetCurrentProcess(), W.HANDLE()
        if not self.k.DuplicateHandle(current, handle, current, C.byref(duplicate), 0, False, 2):
            raise C.WinError(C.get_last_error())
        self.handle = duplicate.value

    def read(self, address, size):
        data, count = C.create_string_buffer(size), C.c_size_t()
        if not self.k.ReadProcessMemory(self.handle, address, data, size, C.byref(count)) or count.value != size:
            raise C.WinError(C.get_last_error())
        return data.raw

    def write(self, address, data):
        count = C.c_size_t()
        if not self.k.WriteProcessMemory(self.handle, address, data, len(data), C.byref(count)) or count.value != len(data):
            raise C.WinError(C.get_last_error())

    def protect(self, address, size, mode):
        old = W.DWORD()
        if not self.k.VirtualProtectEx(self.handle, address, size, mode, C.byref(old)):
            raise C.WinError(C.get_last_error())
        return old.value

    def alive(self):
        return self.k.WaitForSingleObject(self.handle, 0) == 258

    def lock_file(self, path):
        # Let both validators and the native loader read; exclude writers and
        # rename replacements until the reload completes or its request expires.
        handle = self.k.CreateFileW(str(path), 0x80000000, 1, None, 3, 0x80, None)
        if handle == C.c_void_p(-1).value:
            raise C.WinError(C.get_last_error())
        return FileLease(self.k, handle)

    def close(self):
        if self.handle is not None:
            self.k.CloseHandle(self.handle)
            self.handle = None


class FileLease:
    def __init__(self, kernel, handle):
        self.kernel, self.handle = kernel, handle

    def close(self):
        if self.handle is not None:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


class Session:
    def __init__(self, api, memory, tags):
        self.api, self.memory = api, memory
        self.changes = Changes(tags)
        self.stopped = threading.Event()
        self.thread = None
        self.reloads = 0

    def request(self, command, tag=None, lease=None):
        c = self.memory + CONTROL
        if self.api.read(c, 4) != word(0):
            raise RuntimeError('H1 tag reload mailbox is busy')
        if tag is not None:
            name = tag.name.encode('ascii')
            if len(name) >= 256 or b'\0' in name or tag.group not in GROUPS:
                raise ValueError('Invalid H1 reload request')
            self.api.write(self.memory + NAME, name + b'\0')
            self.api.write(c + 12, struct.pack('<III', tag.epoch, tag.datum, tag.group))
        sent = self.api.k.GetTickCount()
        self.api.write(c + 52, word(sent))
        self.api.write(c, word(command))
        # A modal dialog or unfocused native editor can stop the outer loop.
        # Leave the request alone until acknowledged; never overwrite it.
        while not self.stopped.wait(0.002 if lease is not None else 0.025):
            if not self.api.alive():
                raise InterruptedError
            expired = ((self.api.k.GetTickCount() - sent) & 0xffffffff) > REQUEST_LIFETIME_MS
            result = struct.unpack('<13I', self.api.read(c, 52))
            if result[0] == 0:
                return result
            # Check age before reading the claim. A claimed request may still
            # be reading a large BSP. An unclaimed one will fail the age check.
            if lease is not None and expired and result[0] != 3:
                lease.close()
                lease = None
        # Disable pending commands before releasing any file lease on stop.
        if self.api.alive():
            self.api.write(c + 44, word(0))
        raise InterruptedError

    def snapshot(self):
        result = self.request(1)
        if result[1] != 0:
            return []
        count = result[6]
        if count > MAX_RECORDS:
            raise ValueError('Invalid H1 loaded-tag snapshot')
        data = self.api.read(self.memory + RECORDS, count * RECORD_SIZE) if count else b''
        tags = []
        for offset in range(0, len(data), RECORD_SIZE):
            datum, group, _ = struct.unpack_from('<III', data, offset)
            raw = data[offset + 12:offset + RECORD_SIZE]
            if b'\0' not in raw or group not in GROUPS:
                continue
            try:
                tags.append(Tag(result[12], datum, group, raw.split(b'\0', 1)[0].decode('ascii')))
            except UnicodeError:
                continue
        return tags

    def run(self):
        try:
            while not self.stopped.is_set() and self.api.alive():
                tags = self.snapshot()
                for tag, digest in self.changes.poll(tags, time.monotonic()):
                    path = self.changes.files[tag].path
                    try:
                        lease = self.api.lock_file(path)
                    except OSError:
                        # A writer still has the file open. Try next poll.
                        continue
                    try:
                        if not validate_file(path, tag.group, digest):
                            # Retry after the next write, not every polling tick.
                            self.changes.files[tag].pending = False
                            continue
                        result = self.request(2, tag, lease)
                    finally:
                        lease.close()
                    datum = result[1]
                    if datum == EXPIRED:
                        self.changes.files[tag].changed_at = time.monotonic()
                    elif datum == DIRTY:
                        # Wait for another write, even a byte-identical rebuild.
                        self.changes.completed(tag, None)
                        print(f'Foundry: Skipped BSP reload for {tag.name}. Sapien has unsaved BSP edits. '
                              'Resolve those edits before rebuilding the BSP.')
                    elif datum != FAILED and (tag.group == BSP or datum == tag.datum):
                        self.changes.completed(tag, digest, Tag(tag.epoch, datum, tag.group, tag.name))
                        self.reloads += 1
                    else:
                        # Do not repeatedly feed the same rejected file to the
                        # native loader. A new save will produce a new digest.
                        self.changes.completed(tag, digest)
                        print(f'Foundry: H1 Sapien could not reload {tag.name}')
                self.stopped.wait(0.25)
        except InterruptedError:
            pass
        except (OSError, ValueError, RuntimeError, ImportError) as error:
            if self.api.alive() and not self.stopped.is_set():
                print(f'Foundry: H1 tag watching stopped: {error}')
        finally:
            # Keep the code allocation: Sapien still calls this harmless hook.
            # Its lifetime belongs to the child process, not to Blender.
            try:
                if self.api.alive():
                    self.api.write(self.memory + CONTROL + 44, word(0))
            except OSError:
                pass
            self.api.close()
            with _sessions_lock:
                _sessions.discard(self)

    def start(self):
        self.thread = threading.Thread(target=self.run, name='Foundry H1 tag reload', daemon=True)
        with _sessions_lock:
            _sessions.add(self)
        try:
            self.thread.start()
        except BaseException:
            with _sessions_lock:
                _sessions.discard(self)
            self.api.close()
            raise

    def stop(self):
        self.stopped.set()
        if self.thread is None:
            self.api.close()


def install(handle, base, plan):
    """Install before resuming; launch owner terminates child on any failure."""
    api = Memory(handle)
    try:
        site = base + CALL
        original = branch(b'\xe8', site, base + UPDATE)
        if api.read(site, 5) != original:
            raise ValueError('H1 Sapien update instruction mismatch')
        switch = SWITCH_PREFIX + b'\x66\x3b\x15' + word(base + BSP_INDEX) + bytes.fromhex('0f 84 25 03 00 00')
        if api.read(base + SWITCH_BSP, len(switch)) != switch:
            raise ValueError('H1 Sapien BSP switch instruction mismatch')
        start = (base + plan.size + 0xffff) & ~0xffff
        memory = None
        for address in range(start, min(start + 0x4000000, 2**32 - ALLOCATION), 0x10000):
            memory = api.k.VirtualAllocEx(api.handle, address, ALLOCATION, 0x3000, 4)
            if memory:
                break
        if not memory:
            raise OSError('Could not allocate H1 tag reload mailbox')
        api.write(memory, bootstrap(base, memory))
        api.write(memory + CONTROL + 44, word(1))
        api.protect(memory, CONTROL, 0x20)
        old = api.protect(site, 5, 0x40)
        try:
            api.write(site, branch(b'\xe8', site, memory))
        finally:
            api.protect(site, 5, old)
        if not api.k.FlushInstructionCache(api.handle, None, 0):
            raise C.WinError(C.get_last_error())
        return Session(api, memory, plan.tags)
    except BaseException:
        api.close()
        raise


def stop_all():
    with _sessions_lock:
        sessions = tuple(_sessions)
    for session in sessions:
        session.stop()
