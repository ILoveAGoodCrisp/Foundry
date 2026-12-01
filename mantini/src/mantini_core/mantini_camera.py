"""Read the primary Reach view's camera class and target without changing it.

The camera_set_target path locates director_globals in the engine thread's
static TLS. Each director is 0x1ac bytes; its camera is embedded at +8. Verified
camera vtables expose a constant mode getter and a target getter at vtable +24.
"""
from dataclasses import dataclass
import struct


@dataclass(frozen=True)
class Profile:
    tls_index: int | None
    director_offset: int
    vtables: tuple
    mode_getters: tuple
    target_getter: int
    checks: tuple


PROFILES = {
    'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8': Profile(
        0x5B8E298, 0x500, (0x1738C30, 0x1738FA8, 0x1739140, 0x1649600),
        (0x516D20, 0x518150, 0x518BB0, 0x253010), 0x511FD0,
        ((0x1DD0CA, '8b0dc8119b05'), (0x1DD0E3, 'ba00050000'), (0x1DD115, '4869cbac010000'))),
    'c3c9521c7f5ee6669807072e97f5298a26b84de84153c11605baff9958fc1718': Profile(
        0x3F472A8, 0x5A8, (0x1A722C0, 0x1A72638, 0x1955320, 0x19DCAC8),
        (0x87F2C0, 0x8806F0, 0x5CEA80, 0x748990), 0x7B1F20,
        ((0x4CE82A, '8b0d788aa703'), (0x4CE843, 'baa8050000'), (0x4CE875, '4869cbac010000'))),
    '450dffe824dde4c9866e4448491b8b41d82995dc93159260a4def07d059e732e': Profile(
        None, 0x1B0, (0x1107800, 0x1107918, 0x11079F0, 0x1066328),
        (0x38A30, 0x483E0, 0x3EE10, 0x14D060), 0x300AC0,
        ((0x14BAEB, 'bfb0010000'), (0x14BAF3, '488b10488b3c17'), (0x14BB0B, '4869c3ac010000'))),
    '1fda21569b38c189ec88124c1a682dcced8fbee11acfd4d2605f46663b26175b': Profile(
        None, 0x1B8, (0x1377E80, 0x1377F98, 0x127D098, 0x12E8D28),
        (0x33A10, 0xC3B90, 0x18BE70, 0x3FD60), 0x5A9290,
        ((0x3AA3D3, 'bfb8010000'), (0x3AA3DB, '488b10488b3c17'), (0x3AA3F3, '4869c3ac010000'))),
}


def _thread_teb(process):
    """Query only the primary thread of the child already owned by Foundry."""
    import ctypes as C
    from ctypes import wintypes as W
    thread_id = getattr(process, 'main_thread_id', None)
    if thread_id is None:
        raise ValueError('Relaunch the tool for camera readback')
    class BasicInfo(C.Structure):
        _fields_ = [('status', C.c_int32), ('teb', C.c_void_p), ('pid', C.c_size_t),
                    ('tid', C.c_size_t), ('affinity', C.c_size_t), ('priority', C.c_int32), ('base_priority', C.c_int32)]
    kernel = C.WinDLL('kernel32', use_last_error=True)
    kernel.OpenThread.argtypes, kernel.OpenThread.restype = [W.DWORD, W.BOOL, W.DWORD], W.HANDLE
    kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [W.HANDLE], W.BOOL
    query = C.WinDLL('ntdll').NtQueryInformationThread
    query.argtypes, query.restype = [W.HANDLE, W.ULONG, C.c_void_p, W.ULONG, C.POINTER(W.ULONG)], C.c_int32
    handle = kernel.OpenThread(0x40, False, thread_id)  # THREAD_QUERY_INFORMATION
    if not handle: raise C.WinError(C.get_last_error())
    try:
        info = BasicInfo()
        status = query(handle, 0, C.byref(info), C.sizeof(info), None)
        if status < 0: raise OSError(f'Camera thread query failed (0x{status & 0xffffffff:08x})')
        if info.pid != process.pid or info.tid != thread_id: raise ValueError('The camera thread no longer belongs to this tool')
        return info.teb
    finally: kernel.CloseHandle(handle)


@dataclass(frozen=True)
class Camera:
    mode: int
    target: int
    address: int


def read(session):
    process = session.process
    profile = PROFILES.get(process.image.build.sha256)
    if profile is None: raise ValueError('Camera readback is unavailable for this build')
    base = process.base
    def data(address, size):
        if not isinstance(address, int) or not 0x10000 <= address <= 0x00007FFFFFFFFFFF-size:
            raise ValueError('Camera data is not ready')
        return process.read(address, size)
    def pointer(address): return struct.unpack('<Q', data(address, 8))[0]
    if getattr(process, '_mantini_camera_profile', None) != profile:
        checks = [*profile.checks, (profile.target_getter, '8b4108c3')]
        for mode, getter in enumerate(profile.mode_getters):
            checks.append((getter, '33c0c3' if mode == 0 else 'b8' + struct.pack('<I', mode).hex() + 'c3'))
        for offset, expected in checks:
            value = bytes.fromhex(expected)
            if data(base+offset, len(value)) != value: raise ValueError('Camera lookup differs from the verified build')
        for vtable, getter in zip(profile.vtables, profile.mode_getters):
            if pointer(base+vtable) != base+getter or pointer(base+vtable+24) != base+profile.target_getter:
                raise ValueError('Camera vtable differs from the verified build')
        process._mantini_camera_profile = profile
    index = struct.unpack('<I', data(base+profile.tls_index, 4))[0] if profile.tls_index is not None else 0
    if index >= 1088: raise ValueError('Invalid camera TLS index')
    teb = _thread_teb(process)
    def location():
        tls = pointer(pointer(teb+0x58) + index*8)
        return tls, pointer(tls+profile.director_offset)
    initial = tls, director = location()
    camera = director+8
    raw = data(camera, 12)
    vtable, target = struct.unpack('<QI', raw)
    try: mode = profile.vtables.index(vtable-base)
    except ValueError:
        if not base <= vtable < base+process.image.size: raise ValueError('No camera is active in the primary view')
        mode = -1  # Cinematic/editor/custom camera; never pretend it is Player.
    if location() != initial or data(camera, 12) != raw: raise ValueError('Camera changed during refresh')
    return Camera(mode, target, camera)


def settings(session, query):
    camera = read(session)
    rig = getattr(getattr(session, '_mantini_state', None), 'rig', None)
    main = tuple(m for m in (rig, *rig.children) if m.alias == 'User Squad') if rig is not None else ()
    matched = next((i for i, m in enumerate(main, 1) if m.actor_handle == camera.target), None)
    mode = 'OTHER_CAMERA'
    label = 'Other camera in the primary view'
    if camera.mode == 2:
        mode, label = 'FREE_CAMERA', 'Free Cam'
    elif camera.mode in (0, 1, 3) and camera.target != 0xffffffff:
        if matched:
            from foundry_runtime.reach_model import quote
            if query(f'(> (mantini_get_runtime_squad_cell_count {quote(main[matched-1].name)}) 0)', 5):
                mode, label = 'FOLLOW', f'Following User Squad actor {matched}'
        else:
            target = camera.target - (1 << 32) if camera.target & 0x80000000 else camera.target
            if query(f'(= (player_get 0) {target})', 5): mode, label = 'PLAYER_CAMERA', 'Player Camera'
            else: label = 'Camera follows another object'
    if read(session) != camera: raise ValueError('Camera changed during refresh')
    # Respawning must not restore a follow camera the user has left in-game.
    session._mantini_follow = mode == 'FOLLOW' and matched == 1
    return {'camera': mode, '_camera': label}
