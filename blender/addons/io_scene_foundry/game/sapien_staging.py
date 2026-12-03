"""Own detached native block trees until an acknowledged header publication.

Children transfer to their parent only after a complete private header write.
Published roots are rebound to the retired header before destroying anything.
Ambiguous transport/ownership leaves allocations alive until the process exits.
"""
from dataclasses import dataclass

from .sapien_edit_status import PendingEdit


@dataclass
class Allocation:
    slot: int
    address: int
    header: bytes
    owned: bool = True
    retired: bytes | None = None


class Arena:
    CAPACITY=256

    def __init__(self,owner,*,capacity=CAPACITY,prefix_bytes=0):
        self.owner=owner;self.process=owner.process;self.allocations=[];self.guards=[]
        self.capacity=capacity
        self.prefix=(prefix_bytes+15)&~15
        self.closed=False
        self.slots=self.process.k.VirtualAllocEx(self.process.h,None,self.prefix+self.capacity*16,0x3000,4)
        if not self.slots:
            raise PendingEdit('Sapien could not allocate space for the staged tag blocks. Retry the change in Live View.')

    def write(self,address,data):
        try:self.process.write(address,data)
        except Exception:
            self.process.sapien_sync_uncertain=True
            raise

    def allocate(self,count,stride,definition,deadline,*,limit):
        return self.allocate_many(((count,stride,definition,limit),),deadline)[0]

    def clone(self, source, count, stride, definition, deadline, *, limit):
        """Copy a block with native-owned children before resizing it."""
        if not 0 <= count <= limit:
            raise ValueError('Invalid detached tag-block size')
        guard_index = len(self.guards)
        item = self.allocate(0, stride, definition, deadline, limit=limit)
        self.owner.staging.operations([(2, source, item.slot, 0, 0)], deadline)
        self.owner.staging.operations([(1, item.slot, count, 0, 0)], deadline)
        item.address, actual, guards = self.owner.block_data(item.slot, stride, limit)
        item.header = guards[0][1]
        self.guards[guard_index:] = guards
        if actual != count:
            raise PendingEdit('The native allocator returned an incomplete detached block.')
        return item

    def allocate_many(self,requests,deadline,*,headers=None):
        requests=tuple(requests)
        if len(self.allocations)+len(requests)>self.capacity:raise PendingEdit('Too many detached tag blocks in this update.')
        for count,stride,definition,limit in requests:
            if not 0<=count<=limit or stride<=0 or len(definition)!=4:raise ValueError('Invalid detached tag-block allocation')
        if headers is None:
            start=self.slots+self.prefix+len(self.allocations)*16
            headers=range(start,start+len(requests)*16,16)
        else:
            # Some native compilers require block headers in a temporary
            # parent structure. Track only the embedded headers we own.
            headers=tuple(headers)
            occupied=[item.slot for item in self.allocations]
            if len(headers)!=len(requests) or any(not self.slots<=at<=self.slots+self.prefix-12 for at in headers):
                raise ValueError('Invalid embedded detached block headers')
            for at in headers:
                if any(abs(at-other)<12 for other in occupied):raise ValueError('Overlapping detached block headers')
                occupied.append(at)
        items=[];jobs=[]
        for at,(count,_,definition,_) in zip(headers,requests):
            self.write(at,bytes(8)+definition)
            item=Allocation(at,0,bytes(8)+definition);self.allocations.append(item);items.append(item)
            if count:jobs.append((1,at,count,0,0))
        # All slots are registered before the batch. If allocation stops midway,
        # cleanup can destroy the completed slots and the still-empty remainder.
        if jobs:self.owner.staging.operations(jobs,deadline)
        for item,(count,stride,definition,limit) in zip(items,requests):
            item.address,actual,guards=self.owner.block_data(item.slot,stride,limit)
            item.header=self.process.read(item.slot,12);self.guards.extend(guards)
            if actual!=count:raise PendingEdit('The native allocator returned an incomplete detached block.')
        return tuple(items)

    def blob(self,data,definition,deadline):
        # Reach decorator placement rows contain only scalars. Their definition
        # provides large opaque storage without following borrowed children.
        item=self.allocate((len(data)+79)//80,80,definition,deadline,limit=262144)
        if data:self.write(item.address,data+bytes((-len(data))%80))
        return item

    def blobs(self,payloads,definition,deadline):
        payloads=tuple(payloads)
        items=self.allocate_many((((len(data)+79)//80,80,definition,262144) for data in payloads),deadline)
        for item,data in zip(items,payloads):
            if data:self.write(item.address,data+bytes((-len(data))%80))
        return items

    def link(self,address,child):
        if not child.owned or child.retired is not None:raise ValueError('The detached child already has an owner')
        parent=self.process.read(address,12)
        if parent[:8]!=bytes(8) or parent[8:]!=child.header[8:]:
            raise ValueError('Attach children only to an empty block of the same native type')
        self.write(address,child.header)
        child.owned=False

    def published(self,item,retired):
        if not item.owned or len(retired)!=12 or item.header[8:]!=retired[8:]:
            self.process.sapien_sync_uncertain=True
            raise ValueError('Unexpected published tag-block ownership')
        item.retired=retired

    def retire(self,header):
        """Adopt a detached old root after publishing an empty replacement."""
        if len(self.allocations)>=self.capacity or len(header)!=12:
            self.process.sapien_sync_uncertain=True
            raise ValueError('Unexpected retired tag-block header')
        at=self.slots+self.prefix+len(self.allocations)*16
        self.write(at,header)
        self.allocations.append(Allocation(at,0,header))

    def close(self,deadline):
        if self.closed or getattr(self.process,'sapien_sync_uncertain',False):return
        self.closed=True
        try:
            jobs=[]
            for item in self.allocations:
                if not item.owned:continue
                if item.retired is not None:self.write(item.slot,item.retired)
                jobs.append((1,item.slot,0,0,0))
            if jobs:self.owner.staging.operations(jobs,deadline)
            self.process.check(self.process.k.VirtualFreeEx(self.process.h,self.slots,0,0x8000))
            self.slots=0
        except Exception:
            self.process.sapien_sync_uncertain=True
            raise
