"""Cached trigger cages in normal and live view, with Blender visibility respected."""
import bpy
import gpu
from bpy.app.handlers import persistent
from gpu_extras.batch import batch_for_shader
from mathutils import Vector

from . import sectors


_revision = 0
_scene = None
_objects = ()
_key = None
_batch = None
_live_batch = None
_shader = None
_handle = None


def changed(*_):
    global _revision
    _revision += 1


@persistent
def update(scene, graph):
    if any(isinstance(item.id, (bpy.types.Curve, bpy.types.Collection))
           or (isinstance(item.id, bpy.types.Object) and (item.id.nwo_trigger_box.kind == 'SECTOR'
                                                         or item.id.nwo_trigger_box.anchor_id)) for item in graph.updates):
        changed()


@persistent
def clear(*_):
    global _scene, _objects, _key, _batch, _live_batch, _shader
    _scene, _objects, _key, _batch, _live_batch, _shader = None, (), None, None, None, None
    changed()


def anchored_lines(ob, evaluated, frame):
    from . import trigger_anchors
    local = trigger_anchors.local_matrix(ob, evaluated)
    if ob.nwo_trigger_box.kind == 'SECTOR':
        points, height, sink, _ = sectors.geometry(ob, evaluated=evaluated, matrix=local)
        return tuple(frame @ vertex for vertex in sectors.wire_vertices(points, height, sink))
    if evaluated.type != 'EMPTY' or evaluated.empty_display_type != 'CUBE':
        return ()
    size = evaluated.empty_display_size
    world = frame @ local
    corners = tuple(world @ Vector(tuple(size if i & (1 << axis) else -size for axis in range(3))) for i in range(8))
    return tuple(corners[i ^ offset] for bit in (1, 2, 4) for i in range(8) if not i & bit for offset in (0, bit))


def draw():
    global _scene, _objects, _key, _batch, _live_batch, _shader
    from . import named_locations, trigger_anchors, script_points
    from .. import game_view
    context = bpy.context
    if not context.space_data.overlay.show_overlays:
        return
    scene_key = context.scene.as_pointer(), len(context.scene.objects), _revision
    if scene_key != _scene:
        _objects = tuple(ob for ob in context.scene.objects if ob.nwo_trigger_box.source
                         and (ob.nwo_trigger_box.kind == 'SECTOR' or ob.nwo_trigger_box.anchor_id))
        draft = named_locations.draft_for(context.scene)
        if draft and draft.collection:
            _objects += tuple(ob for ob in draft.collection.objects if named_locations.ORDER in ob)
        _scene = scene_key
    visible = tuple(ob for ob in _objects if ob.visible_get(view_layer=context.view_layer, viewport=context.space_data))
    view = game_view._live
    controller = getattr(view, 'sapien_sync', None)
    sampler = (controller.triggers if controller and view.space == context.space_data
               and controller.triggers.preview_context(context) else None)
    playback = (id(sampler), sampler.preview_revision) if sampler else None
    key = scene_key, tuple(ob.as_pointer() for ob in visible), playback
    if key != _key:
        lines, live_lines = [], []
        managed = set(sampler.preview_objects) if sampler else set()
        graph = context.evaluated_depsgraph_get()
        for ob in visible:
            try:
                evaluated = ob.evaluated_get(graph)
                anchor = trigger_anchors.anchor_of(ob)
                native = sampler.preview_frames.get(anchor) if ob in managed else None
                if named_locations.ORDER in ob:
                    lines.extend(named_locations.wire_geometry(ob, evaluated))
                elif native is not None:
                    live_lines.extend(anchored_lines(ob, evaluated, script_points.frame_matrix(context.scene, native)))
                elif ob.nwo_trigger_box.kind == 'SECTOR':
                    if anchor is None:
                        points, height, sink, _ = sectors.geometry(ob, evaluated=evaluated)
                        lines.extend(sectors.wire_vertices(points, height, sink))
                    else:
                        lines.extend(anchored_lines(ob, evaluated, trigger_anchors.frame_of(ob, evaluated)))
            except (ValueError, ReferenceError):
                continue
        if _shader is None:
            _shader = gpu.shader.from_builtin('POLYLINE_UNIFORM_COLOR')
        _batch = batch_for_shader(_shader, 'LINES', {'pos': lines}) if lines else None
        _live_batch = batch_for_shader(_shader, 'LINES', {'pos': live_lines}) if live_lines else None
        _key = key
    if _batch is None and _live_batch is None:
        return
    depth, mask, blend = gpu.state.depth_test_get(), gpu.state.depth_mask_get(), gpu.state.blend_get()
    try:
        gpu.state.depth_test_set('LESS_EQUAL')
        gpu.state.depth_mask_set(False)
        gpu.state.blend_set('ALPHA')
        _shader.bind()
        _shader.uniform_float('viewportSize', gpu.state.viewport_get()[2:])
        _shader.uniform_float('lineWidth', 1.6)
        for batch, color in ((_batch, (0.95, 0.55, 0.18, 0.9)), (_live_batch, (0.38, 0.77, 1., 0.95))):
            if batch is not None:
                _shader.uniform_float('color', color)
                batch.draw(_shader)
    finally:
        gpu.state.depth_test_set(depth)
        gpu.state.depth_mask_set(mask)
        gpu.state.blend_set(blend)


def register():
    global _handle
    for handlers in (bpy.app.handlers.load_pre, bpy.app.handlers.undo_post, bpy.app.handlers.redo_post, bpy.app.handlers.exit_pre):
        handlers.append(clear)
    bpy.app.handlers.depsgraph_update_post.append(update)
    if not bpy.app.background:
        _handle = bpy.types.SpaceView3D.draw_handler_add(draw, (), 'WINDOW', 'POST_VIEW')


def unregister():
    global _handle
    if _handle is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_handle, 'WINDOW')
        _handle = None
    for handlers in (bpy.app.handlers.load_pre, bpy.app.handlers.undo_post, bpy.app.handlers.redo_post, bpy.app.handlers.exit_pre):
        handlers.remove(clear)
    bpy.app.handlers.depsgraph_update_post.remove(update)
    clear()
