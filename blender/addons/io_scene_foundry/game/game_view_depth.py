"""Render-thread frame transport for verified H1 through H4/H2AMP builds."""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import mmap
import os
from pathlib import Path
import struct
import subprocess

from .game_view_capture import CAPACITY, windows_api, find_window

HEADER = struct.Struct('<12I32f4I64x3I')
MAGIC = 0x32444746
VERSION = 8
LIBRARY = 'foundry_game_depth_v8.dll'
VIEWPORT_OFFSET = 264
PROFILES = {
    'fc9e2b6193c6f6d9ff988278b0d39a983747f3fdbdeca7cafadd28f1f0c53e73': ('halo1', 8),
    'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8': ('reach', 1),
    'c3c9521c7f5ee6669807072e97f5298a26b84de84153c11605baff9958fc1718': ('reach', 9),
    'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6': ('halo4', 2),
    'dfb6c46be223bb13bc7daaf294c2063bf240c8200d7c4f59d6f9e7a67a204a47': ('halo2a', 3),
    '59a78f2c96034d7ceb5d710505b2b36813aa141fc81a083e3f952973dbce4602': ('halo3', 4),
    '354ec94158aecce3e9d0f6463023ad5fa6d2afe49b390e6067ebc17465c63c2d': ('halo3odst', 5),
    'd0b71186d3948c48ddd02e2ccb88fa13e77e25a3d8f7fa60922f23a2a0073e36': ('halo2', 6),
    'c29f416780aec399c2412f708c32ccc10e6d6dae90a39400702e9ed9830ce35a': ('halo2', 7),
}


class DepthFrame(tuple):
    """Keep the existing frame layout while carrying its source sample grid."""
    def __new__(cls, values, source_size):
        frame = super().__new__(cls, values)
        frame.source_size = source_size
        return frame


def render_window(session):
    if session.process.image.profile.tool == 'sapien':
        from .sapien_editor import render_window as sapien_window
        return sapien_window(session)
    return find_window(session.pid, include_hidden=True)


class DepthCapture:
    def __init__(self, session, *, helper_folder=None, object_masks=False, loading=False, hwnd=None):
        image = session.process.image
        profile = PROFILES.get(image.build.sha256)
        if (not profile or profile[0] != session.protocol.game
                or image.profile.tool != ('sapien' if profile[1] == 9 else 'tag_test')):
            raise ValueError('Live view requires a verified TagTest build or Reach Sapien')
        self.kernel, self.user = windows_api()
        self.process = session.process
        if getattr(self.process, '_game_depth_loaded', False) and getattr(self.process, '_game_depth_version', 2) != VERSION:
            raise ValueError('Relaunch TagTest through Foundry to enable the updated live view')
        self.hwnd = hwnd if hwnd is not None else render_window(session)
        rect = wintypes.RECT()
        if not self.user.GetClientRect(self.hwnd, ctypes.byref(rect)):
            raise ctypes.WinError(ctypes.get_last_error())
        self.size = rect.right, rect.bottom
        self.mapping = self.mutex = None
        self.shared = None
        self.shared_error = ''
        self.sequence = None
        self.loading = loading
        self.resume_shared = False
        self.viewport_size = None
        self.viewport_candidate = None
        self.viewport_changed_at = 0.0
        folder = Path(helper_folder) if helper_folder else Path(__file__).resolve().parents[1]/'native'
        self.helper_folder = folder
        suffix = '_x86' if session.protocol.game in {'halo1', 'halo2'} else ''
        dll = folder/LIBRARY.replace('.dll', suffix+'.dll')
        loader = folder/('foundry_game_capture'+suffix+'.exe')
        if not dll.is_file(): raise FileNotFoundError('Build the engine depth helper with blender/build_game_view_capture.py')
        name = f'Local\\FoundryGameDepth_{session.pid}'
        try:
            # A native helper retains its mapping until TagTest exits, even if
            # Blender was restarted and its Python process wrapper is new.
            # Reject old helpers before opening the full transport area.
            with mmap.mmap(-1, HEADER.size, tagname=name) as previous:
                magic, version = struct.unpack('<2I', previous[:8])
                if magic == MAGIC and version != VERSION:
                    raise ValueError('Relaunch TagTest through Foundry to enable the updated live view')
            self.mapping = mmap.mmap(-1, HEADER.size+3*CAPACITY, tagname=name)
            self.mutex = self.kernel.CreateMutexW(None,False,name+'_mutex')
            if not self.mutex: raise ctypes.WinError(ctypes.get_last_error())
            if self.kernel.WaitForSingleObject(self.mutex,1000) not in (0,128): raise RuntimeError('Engine depth reader is busy')
            try:
                old=HEADER.unpack(self.mapping[:HEADER.size])
                if old[0]==MAGIC and old[7]:
                    reader = self.kernel.OpenProcess(0x100000, False, old[8])
                    try:
                        if reader and self.kernel.WaitForSingleObject(reader,0)==258:
                            raise RuntimeError('Another live view is reading this TagTest')
                        if not reader and ctypes.get_last_error()!=87:
                            raise RuntimeError('Cannot verify the previous live view reader')
                    finally:
                        if reader: self.kernel.CloseHandle(reader)
                self.mapping[:HEADER.size] = HEADER.pack(MAGIC,VERSION,0,0,0,0,0,1,os.getpid(),0,0,0,*([0.0]*32),int(object_masks),0,0,0,0,0,0)
                self.mapping[252:256] = struct.pack('<I',profile[1])
                self.mapping[248:252] = struct.pack('<I',int(loading))
                self.owned=True
            finally: self.kernel.ReleaseMutex(self.mutex)
            if not getattr(self.process,'_game_depth_loaded',False):
                subprocess.run([str(loader),'--load-depth',str(session.pid),str(dll)],
                               check=True,creationflags=subprocess.CREATE_NO_WINDOW,timeout=15)
                self.process._game_depth_loaded=True
                self.process._game_depth_version=VERSION
        except Exception:
            self.close()
            raise

    def fit_viewport(self, size, now):
        if self.mapping is None or min(size) <= 0:
            return
        target = tuple(min(4096, ((dimension + 63) // 64) * 64) for dimension in size)
        if target == self.viewport_size:
            self.viewport_candidate = None
            return
        if target != self.viewport_candidate:
            self.viewport_candidate = target
            self.viewport_changed_at = now
        if self.viewport_size is not None and now - self.viewport_changed_at < .2:
            return
        struct.pack_into('<I', self.mapping, VIEWPORT_OFFSET, target[0] | (target[1] << 16))
        self.viewport_size = target

    @contextmanager
    def full_resolution(self):
        """Read full-size CPU frames for a still, then restore viewport transport."""
        target, = struct.unpack_from('<I', self.mapping, VIEWPORT_OFFSET)
        shared = self.shared is not None
        if shared:
            self.shared.close()
            self.shared = None
        self.sequence, = struct.unpack_from('<I', self.mapping, 8)
        struct.pack_into('<I', self.mapping, VIEWPORT_OFFSET, 0)
        try:
            yield
        finally:
            if self.mapping is not None:
                struct.pack_into('<I', self.mapping, VIEWPORT_OFFSET, target)
                if shared and not self.loading:
                    self.enable_shared()

    def read(self):
        if self.process.poll() is not None: raise RuntimeError('TagTest closed')
        if self.user.IsIconic(self.hwnd): raise RuntimeError('Restore TagTest and restart Live Game View')
        if self.shared is not None:
            try:
                frame = self.shared.read()
                if frame is not None: self.sequence = self.shared.sequence
                return frame
            except (OSError, RuntimeError, ValueError) as exc:
                self.disable_shared(str(exc))
        lock=self.kernel.WaitForSingleObject(self.mutex,0)
        if lock==258: return None
        if lock not in (0,128): raise RuntimeError('Engine depth transport failed')
        try:
            h=HEADER.unpack(self.mapping[:HEADER.size])
            if not h[2] or h[2]==self.sequence: return None
            _,version,sequence,w,hgt,colour,depth,*_=h
            if version!=VERSION or not 0<w<=4096 or not 0<hgt<=4096: raise ValueError('Invalid engine depth frame')
            if colour not in (28,29,87,91) or depth not in (0,19,20,39,40,44,45):
                raise ValueError(f'Unsupported engine capture formats: colour {colour}, depth {depth}')
            self.sequence=sequence
            # Loading screens have neither a world camera nor scene depth.
            # Never let their pixels reach the editor's picking/camera path.
            if (depth==0)!=self.loading:return None
            source_size = h[-3:-1]
            if not (w <= source_size[0] <= 4096 and hgt <= source_size[1] <= 4096):
                raise ValueError('Invalid source dimensions for the captured frame')
            length=w*hgt*4
            offset = HEADER.size
            pixels=self.mapping[offset:offset+length]
            if depth==0:return w,hgt,pixels,None,colour,0,(),0
            z=self.mapping[offset+CAPACITY:offset+CAPACITY+length]
            frame=w,hgt,pixels,z,colour,depth,h[12:44],h[10]
            if h[45]==1:
                frame=(*frame,self.mapping[offset+2*CAPACITY:offset+2*CAPACITY+length])
            return DepthFrame(frame, source_size) if source_size != (w, hgt) else frame
        finally: self.kernel.ReleaseMutex(self.mutex)

    def loading_mode(self, enabled):
        enabled=bool(enabled)
        if enabled==self.loading:return
        # Loading uses CPU colour frames. Pause the shared-depth reader so it
        # cannot time out or retain a lease on the previous level's GPU frame.
        if enabled and self.shared is not None:
            self.shared.close();self.shared=None
            self.resume_shared=True
        self.loading=enabled
        self.sequence=struct.unpack_from('<I',self.mapping,8)[0]
        self.mapping[248:252]=struct.pack('<I',int(self.loading))
        if not enabled and getattr(self,'resume_shared',False):
            self.resume_shared=False
            self.enable_shared()

    def masks_enabled(self, enabled):
        if enabled and self.shared is not None:
            self.disable_shared('Object masks require the standard frame transport')
        if self.mapping is not None:
            self.mapping[176:180]=struct.pack('<I',int(bool(enabled)))

    def enable_shared(self):
        from .game_view_gpu import SharedCapture
        try: self.shared = SharedCapture(self.process.pid,self.helper_folder)
        except (OSError,RuntimeError,ValueError) as exc: self.shared_error = str(exc)

    def disable_shared(self, reason):
        if self.shared is not None: self.shared.close(); self.shared = None
        self.shared_error = reason
        self.sequence = None

    def close(self):
        if getattr(self, 'shared', None) is not None: self.shared.close(); self.shared = None
        if self.mapping is not None:
            if getattr(self,'owned',False):
                acquired = self.kernel.WaitForSingleObject(self.mutex,1000) in (0,128)
                try: self.mapping[28:32]=struct.pack('<I',0)
                finally:
                    if acquired: self.kernel.ReleaseMutex(self.mutex)
            self.mapping.close();self.mapping=None
        if self.mutex:
            self.kernel.CloseHandle(self.mutex);self.mutex=None
