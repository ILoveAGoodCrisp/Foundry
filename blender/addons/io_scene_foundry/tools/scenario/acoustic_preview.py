"""Cached sector cages, transition rectangles and front/back sample markers."""
import bpy
import gpu
from mathutils import Vector
from gpu_extras.batch import batch_for_shader
from ...coordinate_system import CoordinateSystem
from . import acoustics, sectors

_key=None
_scene=None
_objects=()
_batches=()
_shader=None
_handle=None


def clear():
    global _key,_scene,_objects,_batches
    _key=_scene=None;_objects=_batches=()


def vertices(ob):
    cs=CoordinateSystem.from_scene(bpy.context.scene.nwo)
    value=acoustics.geometry(ob,cs)
    if ob.nwo_acoustic.kind==acoustics.tags.SECTORS:
        points=[cs.position(p,world_units=True) for p in value['points']]
        low=min(p.z for p in points)-cs.distance(value['sink'],world_units=True)
        high=max(p.z for p in points)+cs.distance(value['height'],world_units=True)
        return sectors.wire_vertices([Vector((p.x,p.y,low)) for p in points],high-low,0)
    c,f,u=(Vector(value[n]) for n in acoustics.tags.VECTORS);side=u.cross(f)
    corners=[c+side*x*value['half width']+u*z*value['half height'] for x,z in ((-1,-1),(1,-1),(1,1),(-1,1))]
    lines=[p for a,b in zip(corners,corners[1:]+corners[:1]) for p in (a,b)]
    center=c+u*value['half height']*.5
    for sample in acoustics.tags.sample_points(value):
        sample=Vector(sample);lines.extend((center,sample))
        for axis in (f,side,u):lines.extend((sample-axis*.08,sample+axis*.08))
    return [cs.position(p,world_units=True) for p in lines]


def draw():
    global _key,_scene,_objects,_batches,_shader
    ctx=bpy.context;draft=ctx.scene.nwo_cluster_draft
    if not draft.acoustics_ready or not ctx.space_data.overlay.show_overlays:return
    scene_key=(ctx.scene.as_pointer(),draft.token,len(ctx.scene.objects))
    if scene_key!=_scene:_objects=tuple(acoustics.objects(draft));_scene=scene_key
    visible=tuple(o for o in _objects if o.visible_get(view_layer=ctx.view_layer,viewport=ctx.space_data))
    key=(scene_key,tuple((o.as_pointer(),o.select_get()) for o in visible))
    if key!=_key:
        lines=[[],[],[],[]]
        for ob in visible:
            try:lines[(0 if ob.nwo_acoustic.kind==acoustics.tags.SECTORS else 2)+int(ob.select_get())].extend(vertices(ob))
            except (ValueError,ReferenceError):continue
        if _shader is None:_shader=gpu.shader.from_builtin('POLYLINE_UNIFORM_COLOR')
        _batches=tuple(batch_for_shader(_shader,'LINES',{'pos':p}) if p else None for p in lines);_key=key
    if not any(_batches):return
    depth,mask,blend=gpu.state.depth_test_get(),gpu.state.depth_mask_get(),gpu.state.blend_get()
    try:
        gpu.state.depth_test_set('LESS_EQUAL');gpu.state.depth_mask_set(False);gpu.state.blend_set('ALPHA')
        _shader.bind();_shader.uniform_float('viewportSize',gpu.state.viewport_get()[2:]);_shader.uniform_float('lineWidth',1.5)
        for batch,color in zip(_batches,((.2,.8,.5,.8),(1.,.65,.1,1.),(.6,.4,1.,.8),(1.,.65,.1,1.))):
            if batch:_shader.uniform_float('color',color);batch.draw(_shader)
    finally:
        gpu.state.depth_test_set(depth);gpu.state.depth_mask_set(mask);gpu.state.blend_set(blend)


def register():
    global _handle
    if not bpy.app.background:_handle=bpy.types.SpaceView3D.draw_handler_add(draw,(),'WINDOW','POST_VIEW')

def unregister():
    global _handle
    if _handle is not None:bpy.types.SpaceView3D.draw_handler_remove(_handle,'WINDOW');_handle=None
    clear()
