"""Viewport input packets for the native Game View player bridge."""
import ctypes as C
from ctypes import wintypes as W
import os,struct
from functools import lru_cache
from . import game_input_native as native
from .scenario_sync_state import model_context

_VK={**{chr(i):i for i in range(65,91)},**{name:ord(str(i)) for i,name in enumerate(
    ('ZERO','ONE','TWO','THREE','FOUR','FIVE','SIX','SEVEN','EIGHT','NINE'))},
    **{f'F{i}':0x6f+i for i in range(1,13)},
    **{f'NUMPAD_{i}':0x60+i for i in range(10)},
    'SPACE':0x20,'TAB':9,'RET':13,'BACK_SPACE':8,'CAPS_LOCK':0x14,
    'LEFT_SHIFT':0xa0,'RIGHT_SHIFT':0xa1,'LEFT_CTRL':0xa2,'RIGHT_CTRL':0xa3,
    'LEFT_ALT':0xa4,'RIGHT_ALT':0xa5,'LEFT_ARROW':0x25,'UP_ARROW':0x26,
    'RIGHT_ARROW':0x27,'DOWN_ARROW':0x28,'INSERT':0x2d,'HOME':0x24,
    'PAGE_UP':0x21,'DEL':0x2e,'END':0x23,'PAGE_DOWN':0x22,
    'ACCENT_GRAVE':0xc0,'MINUS':0xbd,'EQUAL':0xbb,'LEFT_BRACKET':0xdb,
    'RIGHT_BRACKET':0xdd,'BACK_SLASH':0xdc,'SEMI_COLON':0xba,'QUOTE':0xde,
    'COMMA':0xbc,'PERIOD':0xbe,'SLASH':0xbf,'PAUSE':0x13,'PRINT_SCREEN':0x2c,
    'NUMPAD_SLASH':0x6f,'NUMPAD_ASTERIX':0x6a,'NUMPAD_MINUS':0x6d,
    'NUMPAD_PLUS':0x6b,'NUMPAD_PERIOD':0x6e,'NUMPAD_ENTER':0x6c}
KEYS={name:native.KEY_TABLE.index(vk) for name,vk in _VK.items() if vk in native.KEY_TABLE}
BUTTONS={name:native.KEY_COUNT+i for i,name in enumerate(
    ('LEFTMOUSE','RIGHTMOUSE','MIDDLEMOUSE','BUTTON4MOUSE','BUTTON5MOUSE'))}
REASONS={native.EXPIRED:'Controls released because Blender stopped sending input',
    native.CONTEXT_CHANGED:'Controls released because the game connection or map changed',
    native.FOCUS_LOST:'Controls released because Blender lost focus'}
REASONS[6]='Controls released because the game controller device is unsupported; relaunch Live View'


class Releasing(ValueError):pass


def available(session):
    return (session is not None and session.protocol.game in native.SUPPORTED_GAMES
        and session.info().state=='connected' and bool(getattr(session.process,'game_input',None))
        and getattr(session.process,'game_input_version',0)>=2)


def manage_view(session,enabled):
    process=getattr(session,'process',None)
    if getattr(process,'game_input',None) and getattr(process,'game_input_version',0)>=2:
        process.write(process.game_input+native.MANAGED,struct.pack('<I',int(enabled)))


@lru_cache(maxsize=1)
def windows_api():
    kernel=C.WinDLL('kernel32',use_last_error=True);user=C.WinDLL('user32',use_last_error=True)
    kernel.GetTickCount.argtypes=[];kernel.GetTickCount.restype=W.DWORD
    user.GetForegroundWindow.argtypes=[];user.GetForegroundWindow.restype=W.HWND
    user.GetWindowThreadProcessId.argtypes=[W.HWND,C.POINTER(W.DWORD)];user.GetWindowThreadProcessId.restype=W.DWORD
    return kernel,user


def foreground():
    _,user=windows_api();hwnd=user.GetForegroundWindow();owner=W.DWORD()
    user.GetWindowThreadProcessId(hwnd,C.byref(owner))
    if not hwnd or owner.value!=os.getpid():raise ValueError('Activate Blender before starting Play Game')
    return hwnd


class Input:
    def __init__(self,session):
        if not available(session):raise ValueError('Play Game requires a supported tool relaunched through Foundry')
        self.session,self.process=session,session.process
        previous=getattr(self.process,'_game_input_owner',None)
        if previous is not None:raise ValueError('This tool already has a player input owner')
        self.address=self.process.game_input
        table=getattr(self.process,'game_input_key_table',native.KEY_TABLE)
        self.keys={name:table.index(vk) for name,vk in _VK.items() if vk in table}
        self.context=model_context(session);self.connections=session.info().connections
        self.kernel,self.user=windows_api()
        self.held=bytearray(native.DEVICE_COUNT);self.presses=bytearray(native.DEVICE_COUNT)
        self.motion=[0,0,0];self.sequence=0;self.started=False;self.closed=False
        self.controller_state=None;self.controller_mode=False

    def begin(self,hwnd):
        self.check_context()
        if not self.context[0] or not self.context[2]:raise ValueError('Load a scenario before starting Play Game')
        self.process.write(self.address,bytes(4))
        if self.read(native.BUSY) or self.read(native.APPLIED):
            raise Releasing('The previous player controls are still releasing')
        self.control=self.read_process(self.process.state)
        if not self.control&0x80000000:raise ConnectionError('The game connection is not active')
        self.hwnd=int(hwnd)&0xffffffff
        # All private state is reset while the native bridge is inactive.
        self.process.write(self.address,struct.pack('<8I',0,self.read(native.MANAGED),self.hwnd,self.control,
            self.context[2]&0xffffffff,self.context[1],self.context[3],0))
        self.process.write(self.address+native.STAGING,bytes(0x1000-native.STAGING))
        self.process.write(self.address+native.LAST_CLOCK,struct.pack('<I',self.kernel.GetTickCount()))
        if self.session.protocol.game=='halo1':
            self.process.write(self.address+native.LAST_GAME_TICK,self.process.read(self.process.state+0x50,4))
        else:
            from .dropped_object_native import CONTEXT
            clock=self.process.read(self.process._model_memory+CONTEXT,16)
            self.process.write(self.address+0x20,struct.pack('<Q',self.context[2]))
            self.process.write(self.address+0x28,clock[:8])
            self.process.write(self.address+native.LAST_GAME_TICK,clock[8:12])
        self.publish(check=False)
        self.process._game_input_owner=self
        self.process.write(self.address,struct.pack('<I',native.ACTIVE))
        self.started=True

    def read_process(self,address):return struct.unpack('<I',self.process.read(address,4))[0]
    def read(self,offset=0):return self.read_process(self.address+offset)

    def check_context(self):
        info=self.session.info()
        if (self.closed or info.state!='connected' or info.connections!=self.connections
                or model_context(self.session)!=self.context):
            raise ConnectionError(REASONS[native.CONTEXT_CHANGED])

    def check(self):
        self.check_context()
        status=self.read()
        if status!=native.ACTIVE:raise RuntimeError(REASONS.get(status,'Player controls were released'))

    def key(self,name,down):
        index=BUTTONS.get(name,self.keys.get(name))
        if index is None:return False
        if down:self.controller_mode=False
        if down and not self.held[index]:self.presses[index]=(self.presses[index]+1)&0xff
        self.held[index]=bool(down)
        return True

    def move(self,dx=0,dy=0,wheel=0):
        if dx or dy or wheel:self.controller_mode=False
        for i,value in enumerate((dx,dy,wheel)):
            self.motion[i]=C.c_int32(self.motion[i]+round(value)).value

    def controller(self,state):
        if state is None:self.controller_mode=False
        elif self.controller_state is None or state!=self.controller_state and state.active():self.controller_mode=True
        self.controller_state=state

    def publish(self,*,check=True):
        if check:self.check()
        self.sequence=(self.sequence+2)&0xfffffffe
        packet=native.PACKET.pack(self.kernel.GetTickCount(),bytes(self.held),bytes(self.presses),*self.motion)
        packet+=native.CONTROLLER_PACKET.pack(int(self.controller_mode),self.controller_state.raw() if self.controller_state else bytes(16))
        self.process.write(self.address+native.SEQUENCE,struct.pack('<I',self.sequence|1))
        self.process.write(self.address+native.PAYLOAD,packet)
        self.process.write(self.address+native.SEQUENCE,struct.pack('<I',self.sequence))

    def close(self):
        if self.closed:return
        self.closed=True
        if getattr(self.process,'_game_input_owner',None) is self:
            try:self.process.write(self.address,bytes(4))
            except (OSError,ValueError,RuntimeError):pass # The watchdog/context guard releases even if the handle closed.
            finally:self.process._game_input_owner=None
        self.held[:]=bytes(len(self.held))
