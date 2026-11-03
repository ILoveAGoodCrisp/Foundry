"""Explicit, conservative render exclusion. No frame or render handlers."""
from array import array
from collections import Counter
from dataclasses import dataclass
from math import isfinite, sqrt
from time import perf_counter

import bpy
from mathutils import Vector
from .render_occlusion import OcclusionIndex, occluder_objects


BOUNDS_SAFE_PROTECTIONS = {None, 'Excluded collections', 'Objects shared with other scenes',
    'Animated render visibility', 'Instance sources or generators', 'Linked or read-only objects',
    'Potential lighting contributors'}


@dataclass
class Analysis:
    candidates: set
    report: dict


def frustum_planes(camera, scene, depsgraph, margin=0):
    """World-space inward planes, including shift, aspect and near/far clips."""
    render = scene.render
    projection = camera.calc_matrix_camera(depsgraph, x=render.resolution_x, y=render.resolution_y,
                                           scale_x=render.pixel_aspect_x, scale_y=render.pixel_aspect_y)
    matrix = projection @ camera.matrix_world.normalized().inverted()
    extent = 1 + 2 * margin / 100
    planes = [matrix[3] * extent + matrix[0], matrix[3] * extent - matrix[0],
              matrix[3] * extent + matrix[1], matrix[3] * extent - matrix[1],
              matrix[3] + matrix[2], matrix[3] - matrix[2]]
    return [plane / plane.xyz.length for plane in planes]


def world_bounds(evaluated):
    bounds = evaluated.bound_box
    if all(tuple(point) == (-1., -1., -1.) for point in bounds):
        return None
    points = [evaluated.matrix_world @ Vector(point) for point in bounds]
    if not all(isfinite(value) for point in points for value in point):
        return None
    return (Vector(tuple(min(point[i] for point in points) for i in range(3))),
            Vector(tuple(max(point[i] for point in points) for i in range(3))))


def intersects_frustum(bounds, planes):
    low, high = bounds
    # A positive support vertex outside any plane proves the whole box outside.
    # Intersecting boxes are retained even when no box corner is inside the view.
    return all(sum(plane[i] * (high[i] if plane[i] >= 0 else low[i]) for i in range(3)) + plane[3] >= -1e-5
               for plane in planes)


def bounds_distance(bounds, position):
    low, high = bounds
    return sqrt(sum(max(low[i] - position[i], 0., position[i] - high[i]) ** 2 for i in range(3)))


def _triangles(mesh):
    # Blender triangulates an n-gon into n-2 triangles. No temporary mesh or
    # tessellation allocation is needed for this geometry estimate.
    loops = array('i', [0]) * len(mesh.polygons)
    mesh.polygons.foreach_get('loop_total', loops)
    return sum(max(0, count - 2) for count in loops)


def _collection_objects(entries):
    return {ob for entry in entries if entry.collection for ob in entry.collection.all_objects}


def _scope(context, settings):
    if settings.scope == 'SELECTED':
        objects = context.selected_objects
    elif settings.scope == 'COLLECTIONS':
        objects = _collection_objects(settings.collections) & set(context.scene.objects)
    else:
        objects = context.scene.objects
    return sorted((ob for ob in objects if ob.type == 'MESH'), key=lambda ob: ob.name_full)


def _renderable_objects(scene):
    objects, visited = set(), set()
    def visit(collection):
        if collection in visited or collection.hide_render:
            return
        visited.add(collection)
        objects.update(collection.objects)
        for child in collection.children:
            visit(child)
    visit(scene.collection)
    return objects


def _instance_dependencies(scene):
    """Protect prototypes even when a viewport-only branch emits no instances."""
    protected, groups, objects = set(), set(), set()
    def reference(value):
        if isinstance(value, bpy.types.Object):
            if value.type == 'MESH':
                protected.add(value)
            visit_object(value)
        elif isinstance(value, bpy.types.Collection):
            for item in value.all_objects:
                reference(item)
    def visit_group(group):
        if group is None or group in groups:
            return
        groups.add(group)
        for node in group.nodes:
            for socket in node.inputs:
                if hasattr(socket, 'default_value'):
                    reference(socket.default_value)
            if node.type == 'GROUP':
                visit_group(node.node_tree)
    def visit_object(ob):
        if ob in objects:
            return
        objects.add(ob)
        if ob.instance_collection:
            reference(ob.instance_collection)
        for modifier in ob.modifiers:
            if modifier.type == 'NODES':
                visit_group(modifier.node_group)
                try:
                    values = modifier.values()
                except TypeError:  # Groups without inputs may have no ID-property storage.
                    values = ()
                for value in values:
                    reference(value)
    for ob in scene.objects:
        visit_object(ob)
    return protected


def _visibility_animated(ob):
    animation = ob.animation_data
    if animation is None:
        return False
    if any(curve.data_path == 'hide_render' for curve in animation.drivers):
        return True
    actions = {animation.action} if animation.action else set()
    def strips(items):
        for strip in items:
            if strip.action:
                actions.add(strip.action)
            strips(strip.strips)
    for track in animation.nla_tracks:
        strips(track.strips)
    for action in actions:
        if any(curve.data_path == 'hide_render' for curve in getattr(action, 'fcurves', ())):
            return True
        for layer in getattr(action, 'layers', ()):
            for strip in layer.strips:
                for bag in getattr(strip, 'channelbags', ()):
                    if any(curve.data_path == 'hide_render' for curve in bag.fcurves):
                        return True
    return False


def _unsupported(ob, context, shared, material_cache):
    if not ob.is_editable or ob.is_property_readonly('hide_render'):
        return 'Linked or read-only objects'
    if ob in shared:
        return 'Objects shared with other scenes'
    if _visibility_animated(ob):
        return 'Animated render visibility'
    if ob.name not in context.view_layer.objects or not ob.visible_get(view_layer=context.view_layer):
        return 'Unavailable viewport evaluation'
    return _geometry_reason(ob, material_cache)


def _geometry_reason(ob, material_cache):
    if ob.instance_type != 'NONE' or ob.particle_systems:
        return 'Instancers or particle systems'
    for modifier in ob.modifiers:
        if modifier.type == 'NODES':
            return 'Geometry Nodes'
        if modifier.show_render != modifier.show_viewport:
            return 'Different viewport/render modifiers'
        if modifier.type in {'SUBSURF', 'MULTIRES'} and modifier.levels != modifier.render_levels:
            return 'Different viewport/render subdivision'
        if modifier.type == 'SUBSURF' and getattr(ob.cycles, 'use_adaptive_subdivision', False):
            return 'Adaptive subdivision'
    for slot in ob.material_slots:
        material = slot.material
        if material is None:
            continue
        if material not in material_cache:
            tree = material.node_tree
            material_cache[material] = bool(tree and any(n.type == 'OUTPUT_MATERIAL' and n.is_active_output
                and n.inputs['Displacement'].is_linked for n in tree.nodes))
        if material_cache[material]:
            return 'Shader displacement'
    return ''


def _may_emit(tree, seen=None):
    if tree is None:
        return False
    seen = set() if seen is None else seen
    if tree in seen:
        return False
    seen.add(tree)
    for node in tree.nodes:
        if node.type == 'EMISSION':
            return True
        if node.type == 'BSDF_PRINCIPLED':
            strength = node.inputs.get('Emission Strength')
            if strength and (strength.is_linked or strength.default_value > 0):
                return True
        if node.type == 'GROUP' and _may_emit(node.node_tree, seen):
            return True
    return False


def _lighting_contributor(ob, scene, cache):
    if scene.render.engine != 'CYCLES' or any(getattr(ob, name, True) for name in (
            'visible_shadow', 'visible_diffuse', 'visible_glossy', 'visible_transmission', 'visible_volume_scatter')):
        return True
    for slot in ob.material_slots:
        material = slot.material
        if material is not None:
            if material not in cache:
                cache[material] = _may_emit(material.node_tree)
            if cache[material]:
                return True
    return False


def _camera_at(scene, frame, fallback, animation):
    if animation == 'RANGE':
        markers = [marker for marker in scene.timeline_markers if marker.camera]
        if markers:
            earlier = [marker for marker in markers if marker.frame <= frame]
            return (max(earlier, key=lambda marker: marker.frame) if earlier else
                    min(markers, key=lambda marker: marker.frame)).camera
    return fallback


def analyse(context, settings):
    start = perf_counter()
    scene = context.scene
    camera = scene.camera
    if camera is None or camera.type != 'CAMERA':
        raise ValueError('Set an active scene camera first')
    if not settings.frustum and not settings.distance and not settings.occlusion:
        raise ValueError('Enable frustum, distance or occlusion culling')
    if settings.occlusion and scene.render.engine not in {'CYCLES', 'BLENDER_EEVEE', 'BLENDER_EEVEE_NEXT'}:
        raise ValueError('Occlusion culling supports Cycles and Eevee materials')
    if settings.occlusion and [layer for layer in scene.view_layers if layer.use] != [context.view_layer]:
        raise ValueError('Occlusion culling needs the current view layer to be the only enabled render view layer')
    if scene.render.use_multiview:
        raise ValueError('Multiview rendering is not supported by Render Culling')
    if getattr(scene.render, 'use_motion_blur', False):
        raise ValueError('Disable motion blur before culling; shutter-time motion bounds are not supported')
    # Flush pending collection links/visibility edits once before consulting
    # view-layer membership. The per-frame requests below reuse a clean graph.
    context.view_layer.update()
    objects = _scope(context, settings)
    scope = set(objects)
    # Percentage reduction uses the scene's evaluated mesh inventory, even for
    # selected-object scopes. Otherwise selecting one mesh misleadingly yields 100%.
    inventory = [ob for ob in scene.objects if ob.type == 'MESH']
    instance_sources = _instance_dependencies(scene)
    excluded = _collection_objects(settings.exclusions)
    shared = {ob for other in bpy.data.scenes if other != scene for ob in other.objects if ob.type == 'MESH'}
    renderable = _renderable_objects(scene)
    originals = {entry.object: entry.hide_render for entry in settings.records if entry.object}
    protected, material_cache, static_triangles = {}, {}, {}
    already_hidden = set()
    for ob in inventory:
        if originals.get(ob, ob.hide_render) or ob not in renderable:
            already_hidden.add(ob)
        reason = ('Excluded collections' if ob in excluded else _unsupported(ob, context, shared, material_cache))
        if not reason and ob in instance_sources:
            reason = 'Instance sources or generators'
        if reason:
            protected[ob] = reason
    saved_frame, saved_subframe = scene.frame_current, scene.frame_subframe
    frames = range(scene.frame_start, scene.frame_end + 1) if settings.animation == 'RANGE' else (saved_frame,)
    kept, in_frustum, evaluated_objects, triangle_counts = set(), set(), set(), {}
    has_instances = False
    occlusion_hits, occlusion_sources = set(), set()
    occlusion_triangles = occlusion_limited_queries = 0
    occlusion_limited_geometry = False
    occluder_filter = _collection_objects(settings.occluders) if any(e.collection for e in settings.occluders) else None
    try:
        for frame in frames:
            subframe = 0. if settings.animation == 'RANGE' else saved_subframe
            if scene.frame_current != frame or scene.frame_subframe != subframe:
                scene.frame_set(frame, subframe=subframe)
            depsgraph = context.evaluated_depsgraph_get()
            current_camera = _camera_at(scene, frame, camera, settings.animation).evaluated_get(depsgraph)
            if (settings.frustum or settings.occlusion) and current_camera.data.type not in {'PERSP', 'ORTHO'}:
                raise ValueError('Frustum and occlusion culling need a perspective or orthographic camera; use distance only for panoramas')
            if (settings.frustum or settings.occlusion) and current_camera.data.dof.use_dof:
                raise ValueError('Disable camera depth of field or use distance only; lens blur can reveal otherwise hidden geometry')
            planes = (frustum_planes(current_camera, scene, depsgraph, settings.margin)
                      if current_camera.data.type in {'PERSP', 'ORTHO'} else None)
            position = current_camera.matrix_world.translation
            # Hiding a prototype can hide every instance, including instances
            # inside the view. Neither prototypes nor generators are culled.
            for instance in depsgraph.object_instances:
                if instance.is_instance:
                    has_instances = True
                    for item in (instance.object, instance.parent):
                        if item is not None and item.original.type == 'MESH':
                            protected[item.original] = 'Instance sources or generators'
            frame_triangles, emission_cache = {}, {}
            frame_retained = []
            for ob in inventory:
                # Unsafe render/viewport geometry cannot yield useful bounds.
                if protected.get(ob) not in BOUNDS_SAFE_PROTECTIONS:
                    continue
                if ob.name not in context.view_layer.objects:
                    protected[ob] = 'Unavailable viewport evaluation'
                    continue
                evaluated = ob.evaluated_get(depsgraph)
                reason = _geometry_reason(evaluated, material_cache)
                if reason:
                    protected[ob] = reason
                    continue
                bounds = world_bounds(evaluated)
                if bounds is None or len(evaluated.data.polygons) == 0:
                    protected[ob] = 'Empty or unavailable bounds'
                    continue
                evaluated_objects.add(ob)
                cache = frame_triangles if ob.modifiers or ob.data.shape_keys else static_triangles
                mesh_key = evaluated.data.as_pointer() if cache is frame_triangles else ob.data.as_pointer()
                if mesh_key not in cache:
                    cache[mesh_key] = _triangles(evaluated.data)
                triangle_counts[ob] = max(triangle_counts.get(ob, 0), cache[mesh_key])
                inside = intersects_frustum(bounds, planes) if planes else True
                if inside:
                    in_frustum.add(ob)
                far = settings.distance and bounds_distance(bounds, position) > settings.max_distance + 1e-5
                if (not settings.frustum or inside) and not far:
                    if settings.occlusion:
                        frame_retained.append((ob, evaluated, bounds))
                    else:
                        kept.add(ob)
                if settings.preserve_lighting and _lighting_contributor(evaluated, scene, emission_cache):
                    protected.setdefault(ob, 'Potential lighting contributors')
            if settings.occlusion:
                # Work front to back. Culled objects never become occluders, so
                # removing a hidden mesh cannot expose another culled mesh.
                # Retained blockers enter the animation-wide union as usual.
                targets = scope - set(protected) - already_hidden
                if not any(ob in targets for ob, _, _ in frame_retained):
                    kept.update(ob for ob, _, _ in frame_retained)
                    continue
                index = OcclusionIndex(current_camera, scene, depsgraph, settings.occlusion_budget, settings.margin)
                allowed = occluder_objects(context) - already_hidden - instance_sources
                if occluder_filter is not None:
                    allowed &= occluder_filter
                ordered = [(index.camera_bound(bounds), ob, evaluated) for ob, evaluated, bounds in frame_retained]
                ordered.sort(key=lambda item: (item[0][1], item[1].name_full))
                for bound, ob, evaluated in ordered:
                    if ob in targets and index.occluded(bound):
                        occlusion_hits.add(ob)
                        continue
                    kept.add(ob)
                    if (ob in allowed and not _visibility_animated(ob) and
                            not originals.get(ob, evaluated.hide_render) and
                            ob.visible_get(view_layer=context.view_layer)):
                        index.add(evaluated, context.view_layer.material_override)
                occlusion_sources.update(index.sources)
                occlusion_triangles = max(occlusion_triangles, len(index.triangles))
                occlusion_limited_queries += index.limited_queries
                occlusion_limited_geometry |= index.limited_geometry
    finally:
        if scene.frame_current != saved_frame or scene.frame_subframe != saved_subframe:
            scene.frame_set(saved_frame, subframe=saved_subframe)
        scene.camera = camera
    candidates = (evaluated_objects - kept - set(protected) - already_hidden) & scope
    visible = evaluated_objects - already_hidden
    total_triangles = sum(triangle_counts.get(ob, 0) for ob in visible)
    culled_triangles = sum(triangle_counts[ob] for ob in candidates)
    return Analysis(candidates, dict(
        scoped=len(objects), evaluated=len(evaluated_objects & scope), inside=len(in_frustum & scope), eligible=len(candidates),
        triangles=culled_triangles, total_triangles=total_triangles,
        reduction=100 * culled_triangles / total_triangles if total_triangles else 0.,
        hidden=len(already_hidden & scope), protected=dict(Counter(protected[ob] for ob in objects if ob in protected)),
        complete_geometry=(not has_instances and not (set(inventory) - evaluated_objects - already_hidden)
                           and all(protected.get(ob) in BOUNDS_SAFE_PROTECTIONS for ob in visible)),
        frames=len(frames), first=frames[0], last=frames[-1], seconds=round(perf_counter() - start, 3),
        camera=camera.name, animation=settings.animation, frustum_available=camera.data.type in {'PERSP', 'ORTHO'},
        occlusion=settings.occlusion, occluded=len(candidates & occlusion_hits), occluders=len(occlusion_sources),
        occlusion_triangles=occlusion_triangles, occlusion_limited_queries=occlusion_limited_queries,
        occlusion_limited_geometry=occlusion_limited_geometry))


def apply(context, settings):
    """Recalculate, then replace this tool's prior cull set in one transaction."""
    result = analyse(context, settings)
    records = {entry.object: entry.hide_render for entry in settings.records if entry.object}
    affected = set(records) | result.candidates
    before = {ob: ob.hide_render for ob in affected if ob.is_editable}
    try:
        for ob, hidden in records.items():
            if ob.is_editable:
                ob.hide_render = hidden
        for ob in result.candidates:
            records.setdefault(ob, ob.hide_render)
            ob.hide_render = True
    except Exception:
        for ob, hidden in before.items():
            ob.hide_render = hidden
        raise
    settings.records.clear()
    # Keep inaccessible records so they can be restored if made editable again.
    for ob, hidden in records.items():
        if ob in result.candidates or not ob.is_editable:
            entry = settings.records.add()
            entry.object, entry.hide_render = ob, hidden
    return result


def restore(settings):
    count, skipped = 0, 0
    for index in reversed(range(len(settings.records))):
        entry = settings.records[index]
        ob = entry.object
        if ob is not None:
            if not ob.is_editable or ob.is_property_readonly('hide_render'):
                skipped += 1
                continue
            ob.hide_render = entry.hide_render
            count += 1
        settings.records.remove(index)
    return count, skipped
