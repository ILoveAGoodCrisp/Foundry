"""Surface queries from one coherent engine depth/camera frame."""
from dataclasses import dataclass
import numpy as np

from . import game_view_geometry as geometry


@dataclass(frozen=True)
class Hit:
    position: tuple
    normal: tuple


class Surfaces:
    def __init__(self, frame):
        self.width, self.height = frame[:2]
        self.source_size = geometry.source_size(frame)
        if min(self.width, self.height) < 3 or frame[3] is None:
            raise ValueError('Wait for a game depth frame')
        if len(frame[3]) != self.width*self.height*4:
            raise ValueError('Invalid game depth frame size')
        _, self.camera, self.inverse = geometry.matrices(frame[6])
        self.z = geometry.depth_values(frame[3], frame[5]).reshape(self.height, self.width)
        self.triangles = None

    def points(self, x, y):
        z = self.z[y, x]
        u, v = geometry.depth_sample_uv(x, y, (self.width, self.height), self.source_size)
        clip = np.stack((2*u-1, 1-2*v, z, np.ones_like(z)), axis=-1)
        world = clip @ self.inverse.T
        valid = np.isfinite(z) & (z > 0) & (z < 1) & (np.abs(world[..., 3]) > 1e-12)
        with np.errstate(divide='ignore', invalid='ignore'):
            world = world[..., :3]/world[..., 3, None]
        valid &= np.isfinite(world).all(axis=-1)
        world = np.where(valid[...,None],world,0)
        valid &= np.sum((world-self.camera[:3, 3]) * -self.camera[:3, 2], axis=-1) > 0
        return world, valid

    def normal(self, a, b, c):
        n = np.cross(b-a, c-a)
        length = np.linalg.norm(n, axis=-1)
        with np.errstate(divide='ignore', invalid='ignore'): n = n/length[..., None]
        n = np.where((np.sum(n*(self.camera[:3,3]-a), axis=-1) < 0)[...,None], -n, n)
        return n, length > 1e-12

    def coherent(self, a, b, c):
        # Do not bridge silhouette edges or gaps between depth layers.
        edges = np.stack((np.linalg.norm(b-a,axis=-1), np.linalg.norm(c-a,axis=-1), np.linalg.norm(c-b,axis=-1)))
        longest,shortest = np.max(edges,axis=0),np.min(edges,axis=0)
        return ((longest < np.maximum(.005, np.linalg.norm(a-self.camera[:3,3],axis=-1)*.15))
                & (longest < np.maximum(.005,shortest*8)))

    def sample(self, uv):
        u, v = uv
        if not np.isfinite(uv).all() or not 0 <= u < 1 or not 0 <= v < 1:
            raise ValueError('Click inside the rendered game image')
        x, y = int(u*self.width), int(v*self.height)
        center, valid = self.points(np.array(x), np.array(y))
        if not valid: raise ValueError('No game surface at this point')
        return x, y, center

    def ray_at(self, uv):
        """Return the origin, unit ray and world point of the sampled depth texel."""
        _, _, point = self.sample(uv)
        origin = self.camera[:3, 3]
        ray = point - origin
        return origin, ray / np.linalg.norm(ray), point

    def at(self, uv):
        x, y, center = self.sample(uv)
        candidates = []
        for dx,dy in ((1,1),(-1,1),(-1,-1),(1,-1)):
            if not 0 <= x+dx < self.width or not 0 <= y+dy < self.height: continue
            b, vb = self.points(np.array(x+dx), np.array(y))
            c, vc = self.points(np.array(x), np.array(y+dy))
            n, vn = self.normal(center,b,c)
            if vb and vc and vn and self.coherent(center,b,c):
                candidates.append((np.linalg.norm(b-center)+np.linalg.norm(c-center), n))
        if not candidates: raise ValueError('Surface edge is too uncertain; click farther inside the surface')
        n = min(candidates,key=lambda row: row[0])[1]
        return Hit(tuple(map(float,center)), tuple(map(float,n)))

    def floor(self, origin, distance=100):
        """Vertical ray against visible, continuous depth triangles only."""
        origin = np.asarray(origin,dtype=float)
        if origin.shape != (3,) or not np.isfinite(origin).all() or not 0 < distance <= 10000:
            raise ValueError('Invalid floor snap distance or position')
        if self.triangles is None:
            step = max(1, int(np.ceil(np.sqrt(self.width*self.height/50000))))
            xs = np.unique(np.r_[np.arange(0,self.width,step),self.width-1])
            ys = np.unique(np.r_[np.arange(0,self.height,step),self.height-1])
            x,y = np.meshgrid(xs,ys)
            points,valid = self.points(x,y)
            a,b,c,d = points[:-1,:-1],points[:-1,1:],points[1:,:-1],points[1:,1:]
            ok = valid[:-1,:-1]&valid[:-1,1:]&valid[1:,:-1]&valid[1:,1:]
            triangles = np.concatenate((np.stack((a,b,c),axis=-2).reshape(-1,3,3),
                                        np.stack((b,d,c),axis=-2).reshape(-1,3,3)))
            mask = np.tile(ok.ravel(),2)
            a,b,c = triangles[:,0],triangles[:,1],triangles[:,2]
            normals, vn = self.normal(a,b,c)
            mask &= vn & (normals[:,2] > .2) & self.coherent(a,b,c)
            self.triangles = triangles[mask],normals[mask]
        triangles,normals = self.triangles
        if not len(triangles): return None
        a,b,c = triangles[:,0],triangles[:,1],triangles[:,2]
        v0,v1,v2 = b[:,:2]-a[:,:2],c[:,:2]-a[:,:2],origin[:2]-a[:,:2]
        cross = lambda p,q: p[:,0]*q[:,1]-p[:,1]*q[:,0]
        den = cross(v0,v1)
        with np.errstate(divide='ignore',invalid='ignore'):
            s,t = cross(v2,v1)/den,cross(v0,v2)/den
        z = a[:,2]+s*(b[:,2]-a[:,2])+t*(c[:,2]-a[:,2])
        mask = (np.abs(den)>1e-12)&(s>=-1e-8)&(t>=-1e-8)&(s+t<=1+1e-8)&(z<=origin[2]+.0001)&(z>=origin[2]-distance)
        indices = np.flatnonzero(mask)
        if not len(indices): return None
        i = indices[np.argmax(z[indices])]
        return Hit((float(origin[0]),float(origin[1]),float(z[i])),tuple(map(float,normals[i])))
