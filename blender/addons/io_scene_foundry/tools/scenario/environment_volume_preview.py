"""Cached inner/outer volume cages, respecting each viewport's visibility."""
import bpy
import gpu
from mathutils import Vector
from gpu_extras.batch import batch_for_shader
from . import environment_volumes as volumes, sectors

_key=None
_objects=()
_scene=None
_batches=()
_shader=None
_handle=None

def clear():
    global _key,_scene,_objects,_batches
    _key=_scene=None;_objects=_batches=()

def draw():
    global _key,_scene,_objects,_batches,_shader
    ctx=bpy.context;draft=ctx.scene.nwo_cluster_draft
    if not draft.volumes_ready or not ctx.space_data.overlay.show_overlays:return
    scene_key=(ctx.scene.as_pointer(),draft.token,len(ctx.scene.objects))
    if scene_key!=_scene:
        _objects=tuple(volumes.objects(draft));_scene=scene_key
    visible=tuple(o for o in _objects if o.visible_get(view_layer=ctx.view_layer,viewport=ctx.space_data))
    key=(scene_key,tuple(o.as_pointer() for o in visible))
    if key!=_key:
        lines=[[],[]]
        for ob in visible:
            try:
                rings,height,sink=volumes.geometry(ob)
                all_points=[p for ring in rings for p in ring]
                lo=min(p.z for p in all_points)-sink;hi=max(p.z for p in all_points)+height
                for i,points in enumerate(rings):lines[i].extend(sectors.wire_vertices([Vector((p.x,p.y,lo)) for p in points],hi-lo,0))
            except (ValueError,ReferenceError):continue
        if _shader is None:_shader=gpu.shader.from_builtin('POLYLINE_UNIFORM_COLOR')
        _batches=tuple(batch_for_shader(_shader,'LINES',{'pos':p}) if p else None for p in lines);_key=key
    if not any(_batches):return
    depth,mask,blend=gpu.state.depth_test_get(),gpu.state.depth_mask_get(),gpu.state.blend_get()
    try:
        gpu.state.depth_test_set('LESS_EQUAL');gpu.state.depth_mask_set(False);gpu.state.blend_set('ALPHA')
        _shader.bind();_shader.uniform_float('viewportSize',gpu.state.viewport_get()[2:]);_shader.uniform_float('lineWidth',1.5)
        for batch,color in zip(_batches,((.25,.75,1.,.85),(.25,.75,1.,.35))):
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
