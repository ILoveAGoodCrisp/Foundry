"""Semantic hint identities across compact tag saves and Blender history."""
from copy import deepcopy
from hashlib import sha256
import struct
from uuid import uuid4

from ..tags import scenario_air_hints as tags
from .sapien_objective_tree import PendingEdit


def token(catalog):
    return sha256(tags.encode(catalog).encode()).hexdigest()


def persisted(value):
    """Compare saved float32 fields without treating serialization as an edit."""
    if isinstance(value,float): return struct.unpack('<f',struct.pack('<f',value))[0]
    if isinstance(value,(tuple,list)): return tuple(persisted(v) for v in value)
    if isinstance(value,dict): return {k:persisted(v) for k,v in value.items()}
    return value


class Identities:
    def __init__(self,catalog):
        self.current=catalog
        self.keys=[uuid4().hex for _ in catalog.rows]
        self.spaces={token(catalog):dict(zip((h.uid for h in catalog.rows),self.keys))}

    def plan(self,before,after):
        result=deepcopy(self);source=token(before)
        if source not in result.spaces:
            if persisted(tags.values(before))!=persisted(tags.values(self.current)):
                raise PendingEdit('The saved hint namespace differs from the acknowledged draft; reload Live View.')
            result.spaces[source]=dict(zip((h.uid for h in before.rows),self.keys))
        space=result.spaces[source]
        result.keys=[space.setdefault(h.uid,uuid4().hex) for h in after.rows]
        old=[key for key,h in zip(self.keys,self.current.rows) if h.kind=='SPLINE']
        new=[key for key,h in zip(result.keys,after.rows) if h.kind=='SPLINE']
        mapping=tuple(new.index(key) if key in new else -1 for key in old)
        result.current=after
        return result,(len(new),mapping)
