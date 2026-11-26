"""Visibility owned by one live view, with independent parent-exit recovery."""
import ctypes as C
from ctypes import wintypes as W
import mmap
import os
from pathlib import Path
import struct
import subprocess
import time
import uuid
import threading
from functools import wraps

from .game_view_capture import windows_api,find_window

HEADER=struct.Struct('<5IiQ')
MAGIC=0x57474e46


def request_tool_close(pid):
    """Ask the selected tool to close through its normal window procedure."""
    _, user = windows_api()
    try:
        hwnd = find_window(pid, include_minimized=True, include_hidden=True)
    except ValueError as exc:
        raise ValueError('The selected tool has no window to close yet') from exc
    owner = W.DWORD()
    if not user.GetWindowThreadProcessId(hwnd, C.byref(owner)) or owner.value != pid:
        raise ValueError('The selected tool window has closed')
    user.PostMessageW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
    user.PostMessageW.restype = W.BOOL
    if not user.PostMessageW(hwnd, 0x0010, 0, 0):  # WM_CLOSE
        raise C.WinError(C.get_last_error())


def synchronized(method):
    @wraps(method)
    def call(self,*args,**kwargs):
        with self.lock:return method(self,*args,**kwargs)
    return call


class Visibility:
    def __init__(self,process,*,hidden=False,helper_folder=None):
        self.game=process;self.pid=process.pid;self.closed=False
        self.lock=threading.RLock()
        self.mapping=self.event=self.process=None;self.serial=0;self.requested_hidden=False
        self.has_been_revealed = False
        self.kernel,self.user=windows_api()
        self.user.ShowWindowAsync.argtypes=[W.HWND,C.c_int];self.user.ShowWindowAsync.restype=W.BOOL
        folder=Path(helper_folder) if helper_folder else Path(__file__).resolve().parents[1]/'native'
        bits=getattr(getattr(process,'image',None),'bits',64)
        helper=folder/('foundry_game_capture_x86.exe' if bits==32 else 'foundry_game_capture.exe')
        self.helper=helper
        if not helper.is_file():raise FileNotFoundError('Rebuild the Game View capture helpers to enable hidden windows')
        name='Local\\FoundryGameWindow_'+uuid.uuid4().hex
        try:
            self.mapping=mmap.mmap(-1,HEADER.size,tagname=name)
            self.mapping[:]=HEADER.pack(MAGIC,1,0,0,0,0,0)
            self.event=self.kernel.CreateEventW(None,False,False,name+'_event')
            if not self.event:raise C.WinError(C.get_last_error())
            self.process=subprocess.Popen([str(helper),'--window-guard',str(self.pid),str(os.getpid()),name,name+'_event'],
                stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW)
            end=time.monotonic()+2
            while self.state()[5]==0:
                self.check()
                if time.monotonic()>end:raise RuntimeError('The window recovery helper did not start; rebuild Game View helpers')
                time.sleep(.005)
            process._game_view_visibility=self
            if hidden:self.set_hidden(True)
        except Exception:
            self.close();raise

    def state(self):return HEADER.unpack(self.mapping[:])

    def check(self):
        if self.closed or self.process is None or self.process.poll() is not None:
            raise RuntimeError('The TagTest window recovery helper stopped; restart Game View')

    @synchronized
    def request(self,command):
        self.check();self.serial+=1
        self.mapping[8:12]=struct.pack('<I',command)
        self.mapping[12:16]=struct.pack('<I',self.serial)
        self.kernel.SetEvent(self.event)
        end=time.monotonic()+1
        while self.state()[4]!=self.serial:
            self.check()
            if time.monotonic()>end:raise RuntimeError('The TagTest window recovery helper did not respond')
            time.sleep(.005)
        if self.state()[5]<0:raise RuntimeError('The TagTest window request failed')

    @synchronized
    def set_hidden(self,hidden):
        self.request(1 if hidden else 2)
        self.requested_hidden=bool(hidden)
        if not hidden:
            self.has_been_revealed = True

    @synchronized
    def reveal(self):
        self.request(3 if self.requested_hidden else 2)
        self.has_been_revealed = True
        # Foreground activation must wait until the game thread has shown it.
        end=time.monotonic()+1
        dwm=C.WinDLL('dwmapi')
        dwm.DwmGetWindowAttribute.argtypes=[W.HWND,W.DWORD,C.c_void_p,W.DWORD]
        while time.monotonic()<end:
            hwnd=self.state()[6]
            if hwnd and self.user.IsWindowVisible(hwnd):
                value=W.DWORD()
                if dwm.DwmGetWindowAttribute(hwnd,14,C.byref(value),C.sizeof(value))==0 and not value.value&1:return
            time.sleep(.005)
        raise RuntimeError('TagTest did not reveal its window for player control')

    @synchronized
    def close(self):
        if self.closed:return
        try:
            if self.process is not None and self.process.poll() is None:self.request(4)
            else:self.restore()
        except Exception:
            self.restore()
        finally:
            self.closed=True
            if getattr(self.game,'_game_view_visibility',None) is self:self.game._game_view_visibility=None
            if self.process is not None:
                try:self.process.wait(timeout=.5)
                except subprocess.TimeoutExpired:pass # Retain recovery while a newly launched game creates its first window.
            if self.mapping is not None:self.mapping.close();self.mapping=None
            if self.event:self.kernel.CloseHandle(self.event);self.event=None

    def restore(self):
        # Recovery must still work if the helper itself exits unexpectedly.
        try:
            if self.game.poll() is not None:return
            hwnd=self.state()[6] if self.mapping is not None else 0
            owner=W.DWORD()
            if hwnd:self.user.GetWindowThreadProcessId(hwnd,C.byref(owner))
            if owner.value!=self.pid:hwnd=find_window(self.pid,include_hidden=True,include_minimized=True)
            subprocess.run([str(self.helper),'--window-restore',str(self.pid),str(hwnd)],
                stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,timeout=3,check=True)
            self.user.ShowWindowAsync(hwnd,4)
        except (OSError,ValueError,RuntimeError,subprocess.SubprocessError):pass
