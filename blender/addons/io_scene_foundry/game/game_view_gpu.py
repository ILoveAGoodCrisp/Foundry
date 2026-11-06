"""Optional colour/depth sharing through the public OpenGL framebuffer API."""
import ctypes as C
import mmap
import os
from pathlib import Path
import struct
import time

MAGIC=0x47504746
SIZE=560


class Slot(C.Structure):
    _fields_=[('state',C.c_int32),('sequence',C.c_uint32),('width',C.c_uint32),
        ('height',C.c_uint32),('colour_format',C.c_uint32),('depth_format',C.c_uint32),
        ('draws',C.c_uint32),('reserved',C.c_uint32),('colour_handle',C.c_uint64),
        ('depth_handle',C.c_uint64),('camera',C.c_float*32)]


class Pixels:
    """Marker for a leased GPU frame; contains no CPU pixel array."""
    def __init__(self, capture, sequence):
        self.capture,self.sequence=capture,sequence

    def copy(self):
        if not self.capture.reader or self.capture.sequence!=self.sequence:
            raise RuntimeError('The shared GPU frame expired')
        if not self.capture.lib.foundry_gpu_copy(self.capture.reader):
            raise RuntimeError(self.capture.error())


class SharedCapture:
    def __init__(self,pid,folder=None):
        self.mapping=self.reader=None
        self.sequence=None
        self.started=time.monotonic()
        folder=Path(folder) if folder else Path(__file__).resolve().parents[1]/'native'
        self.lib=C.CDLL(str(folder/'foundry_game_gpu.dll'))
        for name,args,result in (
            ('foundry_gpu_open',[C.c_uint32],C.c_void_p),
            ('foundry_gpu_latest',[C.c_void_p,C.POINTER(Slot)],C.c_int),
            ('foundry_gpu_copy',[C.c_void_p],C.c_int),
            ('foundry_gpu_close',[C.c_void_p],None),
            ('foundry_gpu_error',[],C.c_char_p),
        ):
            fn=getattr(self.lib,name);fn.argtypes,fn.restype=args,result
        try:
            self.mapping=mmap.mmap(-1,SIZE,tagname=f'Local\\FoundryGameGPU_{pid}')
            magic,version=struct.unpack_from('<2I',self.mapping)
            if magic not in (0,MAGIC) or (magic==MAGIC and version!=1):
                raise RuntimeError('Relaunch TagTest to update GPU sharing')
            # DepthCapture owns the exclusive reader lease. Preserve pending
            # producer slots on restart; zeroing them could permit reuse while
            # the game's previous GPU commands are still writing the texture.
            self.mapping[12:16]=bytes(4)
            self.mapping[:12]=struct.pack('<3I',MAGIC,1,os.getpid())
            self.mapping[16:20]=bytes(4)
            for i in range(3):
                offset=32+i*C.sizeof(Slot)
                if struct.unpack_from('<i',self.mapping,offset)[0] in (2,3):
                    # Completed frames and the previous reader's lease may
                    # belong to another level. Keep in-flight producer slots.
                    self.mapping[offset:offset+4]=bytes(4)
            self.mapping[12:16]=struct.pack('<I',1)
            self.reader=self.lib.foundry_gpu_open(pid)
            if not self.reader:raise RuntimeError(self.error())
        except Exception:
            self.close();raise

    def error(self):
        return self.lib.foundry_gpu_error().decode('utf8','replace')

    def read(self):
        slot=Slot()
        result=self.lib.foundry_gpu_latest(self.reader,C.byref(slot))
        if result<0:raise RuntimeError(self.error())
        if not result:
            if self.sequence is None and time.monotonic()-self.started>5:
                raise RuntimeError('The game did not provide shared GPU frames')
            return None
        if not 0<slot.width<=4096 or not 0<slot.height<=4096:
            raise ValueError('Invalid shared game frame')
        self.sequence=slot.sequence
        return (slot.width,slot.height,Pixels(self,self.sequence),None,slot.colour_format,
                slot.depth_format,tuple(slot.camera),slot.draws)

    def close(self):
        if self.mapping is not None:self.mapping[12:16]=bytes(4)
        if self.reader:self.lib.foundry_gpu_close(self.reader);self.reader=None
        if self.mapping is not None:self.mapping.close();self.mapping=None
