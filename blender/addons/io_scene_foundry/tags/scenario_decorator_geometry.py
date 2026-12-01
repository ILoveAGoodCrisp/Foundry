"""Read-only, world-unit decorator preview models. No bitmap extraction to disk."""
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

import numpy as np

from .backend import TagDocument, read_only_tags
from ..bitmap_color_space import LINEAR_REC709,SRGB
from . import scenario_decorator_points as points


@dataclass(frozen=True)
class Geometry:
    name: str
    positions: np.ndarray
    triangles: np.ndarray
    texcoords: np.ndarray
    normals: np.ndarray


@dataclass(frozen=True)
class Asset:
    path: str
    types: tuple
    geometry: tuple
    texture: str
    transparent: bool
    signature: tuple


def reference_path(raw, extension):
    if not raw or not raw[1]:raise ValueError('The decorator has no '+extension+' reference.')
    path=PureWindowsPath(raw[1])
    if path.is_absolute() or path.drive or path.root or '..' in path.parts:
        raise ValueError('Decorator dependencies must be project-relative tags.')
    return path.as_posix()+'.'+extension


def stamp(root, paths):
    result=[]
    for path in paths:
        try:
            stat=(Path(root)/path).stat();result.append((path,stat.st_size,stat.st_mtime_ns))
        except OSError:result.append((path,None,None))
    return tuple(result)


def open_dependency(root,path,document=TagDocument):
    # Project dependencies may intentionally traverse read-only kit junctions.
    # Bind this read-only document to the resolved file's parent; references
    # are still resolved against the original logical project root above.
    relative=PureWindowsPath(path)
    if relative.is_absolute() or relative.drive or relative.root or '..' in relative.parts:
        raise ValueError('Decorator dependencies must be project-relative tags.')
    target=(Path(root)/relative.as_posix()).resolve()
    with read_only_tags():
        return document(target.name,tags_root=target.parent,game='reach',must_exist=True)


def geometry(record, index, bounds, metadata):
    """Read the named instance's subpart and bake only its model basis.

    The control point already includes the rotated model offset. Scale is
    combined and clamped by the instance graph, not baked into these vertices.
    Scene units and axes belong to the control object's transform.
    """
    if not 0<=index<len(record.parts):raise ValueError('Decorator instance has no mesh subpart: '+metadata.name)
    part=record.parts[index];start,count=part.index_start,part.index_count
    if start<0 or count<=0 or count%3 or start+count>len(record.indices):
        raise ValueError('Invalid decorator triangle range: '+metadata.name)
    indices=np.asarray(record.indices[start:start+count],dtype=np.int64)
    if indices.min()<0 or indices.max()>=len(record.positions):
        raise ValueError('Invalid decorator vertex index: '+metadata.name)
    used,remap=np.unique(indices,return_inverse=True)
    first,second=bounds.position_0,bounds.position_1
    low=np.asarray((first[0],first[2],second[1]),dtype=np.float64)
    high=np.asarray((first[1],second[0],second[2]),dtype=np.float64)
    basis=np.asarray(metadata.basis,dtype=np.float64).reshape(3,3).T
    if not np.isfinite(basis).all() or abs(np.linalg.det(basis))<1e-10:
        raise ValueError('Invalid decorator model basis: '+metadata.name)
    positions=(np.asarray(record.positions,dtype=np.float64)[used]*(high-low)+low)@basis.T
    uv=np.asarray(record.texcoords,dtype=np.float64)[used]
    uv=uv*np.asarray((bounds.texcoord_0[1]-bounds.texcoord_0[0],bounds.texcoord_1[1]-bounds.texcoord_1[0]))
    uv+=np.asarray((bounds.texcoord_0[0],bounds.texcoord_1[0]));uv[:,1]=1-uv[:,1]
    normals=np.asarray(record.normals,dtype=np.float64)[used]@np.linalg.inv(basis)
    lengths=np.linalg.norm(normals,axis=1)
    if not np.isfinite(positions).all() or not np.isfinite(uv).all() or not np.isfinite(normals).all():
        raise ValueError('Non-finite decorator model geometry: '+metadata.name)
    if np.any(lengths<1e-10):raise ValueError('Invalid decorator model normals: '+metadata.name)
    normals/=lengths[:,None]
    return Geometry(metadata.name,positions.astype(np.float32),remap.reshape(-1,3).astype(np.int32),
                    uv.astype(np.float32),normals.astype(np.float32))


def dependencies(root,path):
    """Inspect only the small dependency headers; never scan placement clouds."""
    path=points.tag_path(path)
    with open_dependency(root,path) as doc:
        source=doc.tag.root();field=source.field('render model') or source.field('Base')
        model=reference_path(field.value if field else None,'render_model')
        texture=source.field('texture');texture=reference_path(texture.value,'bitmap') if texture and texture.value and texture.value[1] else ''
    return path,model,texture,stamp(root,tuple(p for p in (path,model,texture) if p))


def load(root,path):
    # The metadata adapter bypasses BlenderTag's active-project constructor.
    # All dependency resolution stays bound to the imported scenario's root.
    from .render_model import RenderModelMetadataTag
    class Model(RenderModelMetadataTag):
        def __init__(self,path,**kwargs):
            self.corinth=False
            TagDocument.__init__(self,path,**kwargs)
    path,model_path,texture,signature=dependencies(root,path)
    types=points.read_types(root,path)
    if not types or len(types)>256 or not any(t.valid for t in types):
        raise ValueError('This decorator set has no valid model types.')
    with open_dependency(root,model_path,Model) as model:
        index=model.instance_mesh_index();meshes=model.render_meshes();bounds=model.compression_bounds()
        if not bounds or not 0<=index<len(meshes):raise ValueError('Decorator render model has no instance geometry.')
        names={}
        for placement in model.instance_placements():names.setdefault(placement.name,[]).append(placement.index)
        result=[]
        for item in types:
            matches=names.get(item.name,())
            result.append(geometry(meshes[index],matches[0],bounds[0],item) if item.valid and len(matches)==1 else None)
    with open_dependency(root,path) as doc:
        shader=doc.tag.root().field('render shader')
        transparent=bool(shader and shader.options() and shader.options().current in {0,1,5,6})
    if stamp(root,[p for p,_,_ in signature])!=signature:
        raise ValueError('Decorator dependencies changed while loading. Refresh Geometry Preview.')
    return Asset(path,types,tuple(result),texture,transparent,signature)


def texture_pixels(root,path):
    """Decode an in-memory preview; never create TIFFs under the data folder."""
    from .bitmap import BitmapTag
    class Bitmap(BitmapTag):
        def __init__(self,path,**kwargs):
            TagDocument.__init__(self,path,**kwargs)
            self._read_fields()
    with open_dependency(root,path,Bitmap) as bitmap:
        if bitmap.is_cubemap:raise ValueError('A decorator preview needs a 2D bitmap.')
        space=LINEAR_REC709 if len(bitmap.block_bitmaps) and bitmap.curve_index()==3 else SRGB
        source=bitmap.source_bitmap_frames
        if source:
            width,height,rgba=source[0]
        else:
            width,height,rgba=bitmap._uncompressed_rgba_tiff(bitmap.tag.bitmap_tiff(0))
            if bitmap.get_gamma_name()=='xrgb':
                rgba=bitmap._convert_xrgb_rgba_to_srgb(rgba,bitmap.get_gamma_value())
        if not 0<width<=16384 or not 0<height<=16384 or width*height>16777216:
            raise ValueError('Decorator preview bitmap exceeds the 16-megapixel limit.')
        pixels=np.frombuffer(rgba,dtype=np.uint8).reshape(height,width,4)
        return width,height,np.ascontiguousarray(pixels[::-1],dtype=np.float32)/255.,space
