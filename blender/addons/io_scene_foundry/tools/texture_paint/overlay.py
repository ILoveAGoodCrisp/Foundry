"""Viewport overlay for marked water faces, in mesh Edit Mode (selected or not):
red = marked for UV0 straightening (Show Marked Faces), green / blue / orange = marked as flowing /
still / no-physics water for the physics volumes (Show Flow Marks).
"""

import bpy
from bpy.app.handlers import persistent

from ..water import water

COLOR = (1.0, 0.08, 0.05, 0.45)
FLOW_COLOR = (0.1, 0.9, 0.25, 0.4)
STILL_COLOR = (0.1, 0.35, 1.0, 0.45)
NONE_COLOR = (1.0, 0.5, 0.05, 0.45)
_handle = None
_shader = None


def _layers(context):
    """-> [(attribute, value or None (= any non-zero), colour)] to draw."""
    s = getattr(context.scene, "hwt", None)
    out = []
    if s is None or bool(getattr(s, "show_mask_overlay", True)):
        out.append((water.MASK_ATTR, None, COLOR))
    if s is None or bool(getattr(s, "show_physics_marks", True)):
        out.append(("hwt_physics", 1, FLOW_COLOR))
        out.append(("hwt_physics", 2, STILL_COLOR))
        out.append(("hwt_physics", 3, NONE_COLOR))
    return out


def enabled(context):
    if context.mode != "EDIT_MESH":
        return False
    return bool(_layers(context))


def marked_tris(obj, bm, local=False, attr=None, value=None):
    """Triangles (flat list of xyz) of the marked faces (attr, default the straighten mask; value
    None = any non-zero), lifted a little off the surface so they don't z-fight.  World space, or
    the object's local space with local=True."""
    lay = bm.faces.layers.int.get(attr or water.MASK_ATTR)
    if lay is None:
        return []
    faces = {f for f in bm.faces if (f[lay] if value is None else f[lay] == value)}
    if not faces:
        return []
    mw = obj.matrix_world
    eps = max(obj.dimensions.length, 1.0) * 2e-4   # world units
    out = []
    if local:
        try:
            sc = mw.to_scale()
            s = max((abs(sc[0]) + abs(sc[1]) + abs(sc[2])) / 3.0, 1e-6)
        except AttributeError:
            s = 1.0
        eps_l = eps / s
        for tri in bm.calc_loop_triangles():
            f = tri[0].face
            if f in faces:
                lift = f.normal * eps_l
                out.extend(loop.vert.co + lift for loop in tri)
        return out
    n3 = mw.to_3x3().inverted_safe().transposed()  # normals in world space
    for tri in bm.calc_loop_triangles():
        f = tri[0].face
        if f not in faces:
            continue
        lift = (n3 @ f.normal).normalized() * eps
        for loop in tri:
            out.append((mw @ loop.vert.co) + lift)
    return out


# Cached GPU batches, one per object in Edit Mode, in the object's local space (moving the
# object needs no rebuild).  Rebuilt only after a geometry change (depsgraph) or when the
# object enters Edit Mode again; viewport orbit / zoom just redraws the cached batches.
_cache = {}            # object name -> (key, batch or None)
_version = [0]         # bumped on every geometry change


def _edit_objects(context):
    objs = getattr(context, "objects_in_mode", None)
    if objs is None:
        objs = [o for o in context.view_layer.objects if o.mode == "EDIT"]
    return [o for o in objs if o.type == "MESH"]


def _batch_for(obj, layers):
    """-> [(colour, batch)] for the object's marked faces (cached until the mesh changes)."""
    import bmesh
    from gpu_extras.batch import batch_for_shader
    key = (obj.data.as_pointer(), _version[0], tuple((a, v) for a, v, _c in layers))
    hit = _cache.get(obj.name)
    if hit is not None and hit[0] == key:
        return hit[1]
    out = []
    if water.is_water_object(obj):
        try:
            bm = bmesh.from_edit_mesh(obj.data)
            for attr, value, colour in layers:
                coords = marked_tris(obj, bm, local=True, attr=attr, value=value)
                if coords:
                    out.append((colour, batch_for_shader(_get_shader(), "TRIS", {"pos": coords})))
        except (ValueError, RuntimeError):
            pass
    _cache[obj.name] = (key, out)
    return out


def _get_shader():
    global _shader
    if _shader is None:
        import gpu
        _shader = gpu.shader.from_builtin("UNIFORM_COLOR")
    return _shader


def _draw():
    context = bpy.context
    try:
        if not enabled(context):
            if _cache:
                _cache.clear()   # left Edit Mode: start fresh next time
            return
        objs = _edit_objects(context)
        layers = _layers(context)
    except (AttributeError, ReferenceError):
        return
    import gpu
    draws = []
    for obj in objs:
        for colour, batch in _batch_for(obj, layers):
            draws.append((obj.matrix_world.copy(), colour, batch))
    if not draws:
        return
    shader = _get_shader()
    gpu.state.blend_set("ALPHA")
    gpu.state.depth_test_set("LESS_EQUAL")
    gpu.state.depth_mask_set(False)
    shader.bind()
    for mw, colour, batch in draws:
        shader.uniform_float("color", colour)
        gpu.matrix.push()
        gpu.matrix.multiply_matrix(mw)
        batch.draw(shader)
        gpu.matrix.pop()
    gpu.state.depth_mask_set(True)
    gpu.state.depth_test_set("NONE")
    gpu.state.blend_set("NONE")


@persistent
def _on_depsgraph(scene, depsgraph):
    if not _cache:
        return
    for u in depsgraph.updates:
        if u.is_updated_geometry and isinstance(u.id, (bpy.types.Object, bpy.types.Mesh)):
            _version[0] += 1
            return


def register():
    global _handle
    if _handle is None:
        _handle = bpy.types.SpaceView3D.draw_handler_add(_draw, (), "WINDOW", "POST_VIEW")
    if _on_depsgraph not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_on_depsgraph)


def unregister():
    global _handle
    if _handle is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_handle, "WINDOW")
        _handle = None
    if _on_depsgraph in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_on_depsgraph)
    _cache.clear()
