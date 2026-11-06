"""Authored object identity, separate from a salted live object handle."""
from dataclasses import dataclass
import struct
import math


@dataclass(frozen=True)
class ObjectIdentifier:
    uid: int
    origin_bsp: int
    type: int
    source: int

    def pack(self):
        if (type(self.uid) is not int or not 0 <= self.uid < 0xffffffff
                or not -1 <= self.origin_bsp < 32768 or not 0 <= self.type < 128
                or not 0 <= self.source < 128):
            raise ValueError('Invalid scenario object identifier')
        return struct.pack('<IhBB', self.uid, self.origin_bsp, self.type, self.source)

    @property
    def key(self):
        # H2/H3/ODST/Reach/H4/H2AMP c_object_identifier equality includes BSP only for structure
        # objects (source 0); editor placements retain their identity across BSPs.
        return self.uid, self.type, self.source, self.origin_bsp if self.source == 0 else -1

    def encode(self):
        return self.pack().hex()

    @classmethod
    def decode(cls, value):
        if not value:
            return None
        try:
            if isinstance(value, str) and value.startswith('h1:'):
                index, type_, *pose = struct.unpack('<II6f', bytes.fromhex(value[3:]))
                result = Halo1PlacementIdentifier(index, type_, tuple(pose))
                result.pack()
                return result
            result = cls(*struct.unpack('<IhBB', bytes.fromhex(value)))
            result.pack()
            return result
        except (ValueError, TypeError, struct.error) as exc:
            raise ValueError('Invalid saved scenario object ID; refresh the scenario objects') from exc


@dataclass(frozen=True)
class Halo1PlacementIdentifier:
    """H1 has no authored UID: retain its row and original authored transform.

    The source scenario is stored alongside this value. The authored pose is a
    stale-row guard and locates the row in the engine's merged scenario; it is
    never compared to a moving runtime object's position.
    """
    index: int
    type: int
    pose: tuple

    @property
    def uid(self):
        return self.index

    def pack(self):
        if (type(self.index) is not int or not 0 <= self.index < 32768
                or type(self.type) is not int or self.type not in (0, 1, 2, 3, 6, 7, 8, 9, 11)
                or len(self.pose) != 6 or any(not math.isfinite(v) or abs(v) > 100000 for v in self.pose)):
            raise ValueError('Invalid Halo 1 scenario placement identity')
        return struct.pack('<II6f', self.index, self.type, *self.pose)

    @property
    def key(self):
        return 'halo1', self.pack()

    def encode(self):
        return 'h1:' + self.pack().hex()
