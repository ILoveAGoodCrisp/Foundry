"""Task progress is captured on the engine thread, never from a stale host read."""
import struct
from .sapien_objective_tree import PendingEdit
from . import sapien_sync_native as native


def transaction(tree, planned, deadline):
    o=tree.owner;p=o.process;slot=p.sapien_sync_callback+native.SCRATCH+0x700
    tree.operations([(21,slot,0x3f0,0,0),(21,slot+8,0x3f8,0,0)],deadline)
    pool,tasks=struct.unpack('<QQ',p.read(slot,16));header=p.read(pool,0x58)
    old=len(tree.slots.counts)
    if (not header[0x31] or struct.unpack_from('<Q',header,0x20)[0]!=24
            or struct.unpack_from('<II',header,0x44)!=(old,old) or tasks<0x10000):
        raise PendingEdit('Sapien objective runtime changed outside Blender; reload Live View')
    data=struct.unpack_from('<Q',header,0x50)[0]
    guards=[(pool+0x20,header[0x20:0x28]),(pool+0x31,header[0x31:0x32]),(pool+0x40,header[0x40:0x58])]
    bases=[]
    for i in range(old):
        raw=p.read(data+i*24+2,2);base=struct.unpack('<H',raw)[0]
        if base+tree.slots.counts[i]>3200:raise PendingEdit('Invalid live objective task range')
        bases.append(base);guards.append((data+i*24+2,raw))
    before=tree.slots.names();after=planned.names();rows=[];new_bases=[];base=0
    for i,n in enumerate(planned.counts):
        new_bases.append(base)
        for j in range(n):
            keep=(i<old and j<tree.slots.counts[i] and before[i]['name'] and after[i]['name']
                  and before[i]['tasks'][j] and after[i]['tasks'][j])
            rows.append((i,j,bases[i]+j if keep else -1,base+j))
        base+=n
    return (old,new_bases,rows,planned.retired(tree.slots)),guards
