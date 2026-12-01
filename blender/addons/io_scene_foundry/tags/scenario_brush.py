"""Deterministic, bounded surface strokes shared by set-dressing tools."""
from dataclasses import dataclass
from collections import defaultdict
from itertools import product
from math import cos, dist, floor, isfinite, sin, sqrt
from random import Random

MAX_STROKE = 4096


def surface_rotation(normal, angle=0.):
    if len(normal) != 3 or not all(isfinite(v) for v in (*normal, angle)):
        raise ValueError('A surface stroke needs a finite surface normal.')
    length = sqrt(sum(v*v for v in normal))
    if length < 1e-6: raise ValueError('A surface stroke needs a nonzero surface normal.')
    x,y,z = (v/length for v in normal)
    if z < -.999999: qx,qy,qw = 1.,0.,0.
    else:
        s = sqrt(2*(1+z)); qx,qy,qw = -y/s,x/s,s*.5
    c,s = cos(angle*.5),sin(angle*.5)
    return qx*c+qy*s,qy*c-qx*s,qw*s,qw*c


@dataclass(frozen=True)
class Sample:
    position: tuple
    normal: tuple
    rotation: tuple
    scale: float


class Stroke:
    def __init__(self, spacing=.5, seed=0, angle=0., angle_jitter=0., scale=1., scale_jitter=0.):
        if (not all(isfinite(v) for v in (spacing, angle, angle_jitter, scale, scale_jitter))
                or spacing <= 0 or scale <= 0 or not 0 <= scale_jitter < 1 or angle_jitter < 0):
            raise ValueError('Use positive brush spacing and scale, with bounded variation.')
        self.spacing,self.angle,self.angle_jitter,self.scale,self.scale_jitter = spacing,angle,angle_jitter,scale,scale_jitter
        self.random = Random(seed); self.samples = []

    @property
    def full(self):return len(self.samples)>=MAX_STROKE

    def add(self, position, normal):
        if len(position) != 3 or not all(isfinite(v) and abs(v) < 1e8 for v in position):
            raise ValueError('Invalid brush surface position.')
        # Do not interpolate through empty space, between depth layers or
        # across a silhouette. The caller supplies real surface samples only.
        if self.full or self.samples and dist(self.samples[-1].position, position) < self.spacing:
            return False
        angle = self.angle+self.random.uniform(-self.angle_jitter,self.angle_jitter)
        scale = self.scale*(1+self.random.uniform(-self.scale_jitter,self.scale_jitter))
        rotation = surface_rotation(normal, angle)
        length = sqrt(sum(v*v for v in normal)); unit = tuple(v/length for v in normal)
        self.samples.append(Sample(tuple(position), unit, rotation, scale)); return True


def erased(position, normal, samples, radius):
    if not isfinite(radius) or radius <= 0: raise ValueError('Use a positive erase radius.')
    for sample in samples:
        delta = tuple(a-b for a,b in zip(position,sample.position))
        if (sum(v*v for v in delta) <= radius*radius
                and abs(sum(a*b for a,b in zip(delta,sample.normal))) <= max(.02,radius*.2)
                and sum(a*b for a,b in zip(normal,sample.normal)) > .5): return True
    return False


class Eraser:
    """Query a long stroke without checking every sample for every placement."""
    def __init__(self,samples,radius):
        if not isfinite(radius) or radius<=0:raise ValueError('Use a positive erase radius.')
        self.radius=radius;self.cells=defaultdict(list)
        for sample in samples:self.cells[self.cell(sample.position)].append(sample)

    def cell(self,p):return tuple(floor(v/self.radius) for v in p)

    def contains(self,position,normal):
        cell=self.cell(position)
        for delta in product((-1,0,1),repeat=3):
            samples=self.cells.get(tuple(v+d for v,d in zip(cell,delta)),())
            if erased(position,normal,samples,self.radius):return True
        return False
