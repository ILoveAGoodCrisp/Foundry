"""Xbox input polling. No focus changes, input injection or device remapping."""
import ctypes as C
from dataclasses import dataclass,replace
from functools import lru_cache
import struct,time

BACK,START=0x20,0x10
TOGGLE=BACK|START


class _Gamepad(C.Structure):
    _fields_=[('buttons',C.c_uint16),('left',C.c_uint8),('right',C.c_uint8),
              ('lx',C.c_int16),('ly',C.c_int16),('rx',C.c_int16),('ry',C.c_int16)]


class _State(C.Structure):
    _fields_=[('packet',C.c_uint32),('pad',_Gamepad)]


@lru_cache(maxsize=1)
def api():
    for name in ('xinput1_4','xinput1_3','xinput9_1_0'):
        try:
            dll=C.WinDLL(name);fn=dll.XInputGetState
            fn.argtypes=[C.c_uint32,C.POINTER(_State)];fn.restype=C.c_uint32
            return fn
        except (OSError,AttributeError):pass
    return None


@dataclass(frozen=True)
class State:
    buttons:int=0
    left:int=0
    right:int=0
    lx:int=0
    ly:int=0
    rx:int=0
    ry:int=0

    def active(self):
        return bool(self.buttons or max(self.left,self.right)>30 or
                    max(abs(self.lx),abs(self.ly))>7849 or max(abs(self.rx),abs(self.ry))>8689)

    def raw(self):
        # The engine's MCC wrapper converts this layout to its native XInput
        # structure, then applies the game's own bindings and stick settings.
        return struct.pack('<H2xBBhhhh2x',self.buttons,self.left,self.right,self.lx,self.ly,self.rx,self.ry)


class Reader:
    def __init__(self):self.index=None;self.scan_at=0.;self.at=0.;self.state=None

    def poll(self,now=None):
        now=time.monotonic() if now is None else now
        if now-self.at<1/120:return self.state
        self.at=now;get=api()
        if get is None:return None
        slots=(self.index,) if self.index is not None else range(4) if now>=self.scan_at else ()
        self.scan_at=now+1
        for index in slots:
            value=_State()
            if get(index,C.byref(value))==0:
                self.index=index;p=value.pad
                self.state=State(p.buttons,p.left,p.right,p.lx,p.ly,p.rx,p.ry)
                return self.state
        self.index=None;self.state=None
        return None


class Chord:
    """Hold View/Back + Menu/Start once; release before another toggle."""
    def __init__(self):self.reset()

    def reset(self):self.ready=False;self.since=None;self.latched=False

    def update(self,state,now):
        if state is None:self.reset();return None,False
        buttons=state.buttons&TOGGLE
        if not buttons:self.ready=True;self.since=None;self.latched=False
        if buttons==TOGGLE and self.ready and not self.latched:
            if self.since is None:self.since=now
            if now-self.since>=.5:
                self.latched=True;return replace(state,buttons=state.buttons&~TOGGLE),True
        elif buttons!=TOGGLE:self.since=None
        if buttons==TOGGLE or self.latched or not self.ready:
            state=replace(state,buttons=state.buttons&~TOGGLE)
        return state,False
