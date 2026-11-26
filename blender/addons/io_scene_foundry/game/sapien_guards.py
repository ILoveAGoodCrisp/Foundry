"""Pin complete large-array baselines until the engine acknowledges a commit."""
import struct

from .sapien_edit_status import PendingEdit

MAX_RANGE = 16*1024*1024
MAX_SNAPSHOT = 64*1024*1024


class Plan:
    def __init__(self,process,guards,writes):
        from .sapien_sync_native import MAX_ROWS,pack_guards
        self.process=process;self.address=0
        guards=list(guards);writes=list(writes)
        if len(guards)+len(writes)>MAX_ROWS or any(len(raw)>64 for _,raw in guards):
            guards=pack_guards(guards,size=MAX_RANGE)
        self.rows=[(at,old,None) for at,old in guards]+writes
        self.size=sum(len(old) for _,old,new in self.rows if new is None and len(old)>64)
        if self.size>MAX_SNAPSHOT:raise ValueError('Sapien guarded-array snapshot exceeds its bounded allocation')
        if not 0<len(self.rows)<=MAX_ROWS:raise ValueError('Sapien authoring transaction is too large')
        for at,old,new in self.rows:
            if (not 0x10000<=at<=0x7fffffffffff-len(old) or not 0<len(old)<=(MAX_RANGE if new is None else 64)
                    or new is not None and len(new)!=len(old)):
                raise ValueError('Invalid Sapien authoring field')

    def allocate(self):
        if not self.size:return
        p=self.process
        self.address=p.k.VirtualAllocEx(p.h,None,self.size,0x3000,4)
        if not self.address:
            raise PendingEdit('Sapien could not allocate the guarded edit snapshot. Retry the change in Live View.')
        payload=b''.join(old for _,old,new in self.rows if new is None and len(old)>64)
        p.write(self.address,payload)

    def encode(self,data,offset,stride):
        pointer=self.address
        for i,(at,old,new) in enumerate(self.rows):
            slot=offset+i*stride
            if len(old)>64:
                struct.pack_into('<QIIQ',data,slot,at,0x80000000|len(old),0,pointer)
                pointer+=len(old)
            else:
                struct.pack_into('<QII',data,slot,at,len(old),int(new is not None))
                data[slot+16:slot+16+len(old)]=old
                if new is not None:data[slot+80:slot+80+len(new)]=new

    def close(self):
        p=self.process
        # After a timeout the callback may still be reading this snapshot.
        # Its private allocation lives until the owned process exits.
        if self.address and not getattr(p,'sapien_sync_uncertain',False):
            try:p.check(p.k.VirtualFreeEx(p.h,self.address,0,0x8000))
            except Exception:
                # The native commit may already have been acknowledged. Do
                # not let callers treat a cleanup error as a rejected edit.
                p.sapien_sync_uncertain=True
                raise
            self.address=0
