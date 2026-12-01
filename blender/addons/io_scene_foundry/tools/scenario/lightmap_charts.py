"""Preview and apply conservative lightmap chart-group assignments."""

from collections import defaultdict
from dataclasses import dataclass, field

import bpy
from bpy.app.handlers import persistent
import gpu
from gpu_extras.batch import batch_for_shader
import numpy as np

from ... import face_attributes, utils
from ...constants import face_prop_game_supported
from ...coordinate_system import CoordinateSystem
from .lightmap_chart_geometry import EXCLUDED, INHERIT, MAX_GROUP, shared_edges, suggest_groups


CHART_GROUP = 'lightmap_chart_group'
STRUCTURE = '_connected_geometry_mesh_type_structure'
INSTANCE = '_connected_geometry_mesh_type_default'
WATER_SURFACE = '_connected_geometry_mesh_type_water_surface'
UNLIT_FACE_MODES = {'collision_only', 'sphere_collision_only', 'shadow_only', 'lightmap_only'}


@dataclass
class MeshGeometry:
    object: bpy.types.Object
    owner: bpy.types.Object
    positions: np.ndarray
    corners: np.ndarray
    loop_counts: np.ndarray
    normals: np.ndarray
    areas: np.ndarray
    groups: np.ndarray
    reversed_winding: bool


@dataclass
class ChartPlan:
    assignments: dict = field(default_factory=dict)
    lines: dict = field(default_factory=dict)
    analysed: int = 0
    skipped: int = 0

    @property
    def seam_count(self):
        return sum(len(points) // 2 for points in self.lines.values())


def _read(collection, name, width=1, dtype=np.int32):
    shape = len(collection) if width == 1 else (len(collection), width)
    array = np.empty(shape, dtype=dtype)
    collection.foreach_get(name, array.ravel())
    return array


def _placements(context):
    """Visit direct meshes and editable collection-instance definitions."""
    from ...export.pointcloud import is_decorator_geometry

    collections, memberships = utils.export_collection_scope(context.scene)
    preview_sources = utils.decorator_preview_sources()
    graph = context.evaluated_depsgraph_get()
    visible_objects = set()

    def scope(ob):
        return collections.get(memberships.get(ob))

    def exportable(ob, owner):
        root = ob
        while root.parent is not None:
            root = root.parent
        return (ob.nwo.export_this and root.nwo.export_this and utils.valid_export_object_type(root)
                and not owner.nwo.marker_instance
                and not getattr(scope(owner), 'non_export', False)
                and (root == ob or not getattr(scope(root), 'non_export', False)))

    for inst in graph.object_instances:
        evaluated = inst.instance_object if inst.is_instance else inst.object
        if evaluated is None or evaluated.type != 'MESH':
            continue
        ob = evaluated.original
        if ob.type != 'MESH':
            continue
        if not inst.is_instance:
            visible_objects.add(ob)
        owner = inst.parent.original if inst.is_instance and inst.parent is not None else ob
        if (exportable(ob, owner) and not is_decorator_geometry(inst, preview_sources)
                and (inst.is_instance or not utils.uses_array_mod(evaluated))):
            yield ob, evaluated.data, np.asarray(inst.matrix_world, dtype=np.float64).copy(), owner, scope(owner)

    # Export temporarily unhides objects in the view layer. A preview can
    # include those meshes without editing their visibility.
    for ob in context.view_layer.objects:
        if ob in visible_objects:
            continue
        if (ob.type == 'MESH' and ob not in preview_sources and not utils.is_decorator_cloud(ob)
                and not utils.uses_array_mod(ob) and exportable(ob, ob)):
            evaluated = ob.evaluated_get(graph)
            mesh = evaluated.data if evaluated.is_evaluated or not any(m.show_viewport for m in ob.modifiers) else None
            yield ob, mesh, np.asarray(evaluated.matrix_world, dtype=np.float64), ob, scope(ob)


def _face_groups(ob, mesh, game):
    from ...export.export_info import FaceMode, FaceType, LightmapType

    count = len(mesh.polygons)
    groups = np.full(count, INHERIT, dtype=np.int8)
    excluded = np.zeros(count, dtype=bool)
    no_lightmap = np.zeros(count, dtype=bool)
    face_mode = np.zeros(count, dtype=np.int8)
    lightmap_type = np.zeros(count, dtype=np.int8)

    def apply_property(prop, mask):
        if prop.type == CHART_GROUP:
            groups[mask] = prop.lightmap_chart_group
        elif prop.type == 'no_lightmap':
            no_lightmap[mask] = prop.no_lightmap
        elif prop.type == 'lightmap_type':
            lightmap_type[mask] = LightmapType[prop.lightmap_type].value
        elif prop.type == 'face_mode' and face_prop_game_supported('face_mode', game, prop.face_mode):
            face_mode[mask] = FaceMode[prop.face_mode].value

    property_types = {CHART_GROUP, 'no_lightmap', 'lightmap_type', 'face_mode'}
    material_indices = _read(mesh.polygons, 'material_index')
    for i, slot in enumerate(ob.material_slots):
        material = slot.material
        if material is None:
            continue
        if material.name.startswith('+') and material.nwo.SpecialMaterial:
            excluded |= material_indices == i
        elif material.nwo.material_props_allowed and material.nwo.material_props:
            props = [p for p in material.nwo.material_props if p.type in property_types]
            if props:
                mask = material_indices == i
                for prop in props:
                    apply_property(prop, mask)

    for prop in ob.data.nwo.face_props:
        if prop.type in property_types:
            mask = face_attributes.mask(mesh, prop)
            if prop.type == CHART_GROUP and mesh != ob.data:
                mask |= face_attributes.mask(ob.data, prop)
            apply_property(prop, mask)

    for name, output in (('bungie_no_lightmap', no_lightmap), ('bungie_face_mode', face_mode),
                         ('bungie_lightmap_type', lightmap_type)):
        attribute = mesh.attributes.get(name)
        if attribute is not None:
            output[:] = face_attributes.read_attribute(attribute, count)
    face_type = mesh.attributes.get('bungie_face_type')
    if face_type is not None:
        excluded |= face_attributes.read_attribute(face_type, count) != FaceType.normal.value
    excluded |= no_lightmap | (lightmap_type != LightmapType.per_pixel.value)
    excluded |= np.isin(face_mode, [FaceMode[mode].value for mode in UNLIT_FACE_MODES])
    groups[excluded] = EXCLUDED
    return groups


def _geometry(ob, mesh, matrix, owner, game, world_scale, automatic_lighting):
    from ...export.lighting_policy import AUTOMATIC_LIGHTING_RADIUS_WU

    source = ob.data
    if (mesh is None or not ob.is_editable or not source.is_editable or source.is_editmode
            or len(mesh.vertices) != len(source.vertices) or len(mesh.polygons) != len(source.polygons)
            or len(mesh.loops) != len(source.loops)):
        return None
    corners = _read(mesh.loops, 'vertex_index')
    loop_counts = _read(mesh.polygons, 'loop_total')
    if mesh != source and (not np.array_equal(corners, _read(source.loops, 'vertex_index'))
                           or not np.array_equal(loop_counts, _read(source.polygons, 'loop_total'))):
        return None

    linear = matrix[:3, :3]
    local_positions = _read(mesh.vertices, 'co', 3, np.float32)
    positions = local_positions @ linear.T
    if automatic_lighting:
        radius_squared = np.max(np.einsum('ij,ij->i', positions, positions), initial=0.) * world_scale**2
        if radius_squared < AUTOMATIC_LIGHTING_RADIUS_WU**2:
            return False

    determinant = np.linalg.det(linear)
    if not np.isfinite(positions).all() or not np.isfinite(matrix).all() or abs(determinant) < 1e-12:
        return None
    normals = _read(mesh.polygons, 'normal', 3, np.float32) @ np.linalg.inv(linear)
    normal_lengths = np.linalg.norm(normals, axis=1)
    normals /= np.where(normal_lengths > 0, normal_lengths, 1)[:, None]
    areas = _read(mesh.polygons, 'area', dtype=np.float32) * abs(determinant) * normal_lengths
    groups = _face_groups(ob, mesh, game)
    if mesh.attributes.get('bungie_lightmap_chart_group') is not None:
        # Raw Granny annotations override Foundry face properties on export.
        raw = face_attributes.read_attribute(mesh.attributes['bungie_lightmap_chart_group'], len(groups))
        groups[groups != EXCLUDED] = np.clip(raw, 0, MAX_GROUP)[groups != EXCLUDED]
    groups[(areas <= 0) | ~np.isfinite(areas)] = EXCLUDED
    return MeshGeometry(ob, owner, positions + matrix[:3, 3], corners, loop_counts, normals, areas,
                        groups, determinant < 0)


def _plan_domain(meshes, plan, weld_step):
    positions = np.concatenate([mesh.positions for mesh in meshes])
    if not len(positions):
        return
    _, vertices = np.unique(np.rint(positions / weld_step).astype(np.int64), axis=0, return_inverse=True)
    vertex_starts = np.cumsum([0, *(len(mesh.positions) for mesh in meshes)])
    face_starts = np.cumsum([0, *(len(mesh.groups) for mesh in meshes)])
    corners = np.concatenate([mesh.corners + start for mesh, start in zip(meshes, vertex_starts)])
    loop_counts = np.concatenate([mesh.loop_counts for mesh in meshes])
    faces = np.repeat(np.arange(len(loop_counts), dtype=np.intp), loop_counts)
    ends = np.cumsum(loop_counts)
    following = np.arange(1, len(corners) + 1)
    following[ends - 1] = ends - loop_counts
    reversed_faces = np.repeat([mesh.reversed_winding for mesh in meshes], np.diff(face_starts))
    reverse = reversed_faces[faces]
    starts = np.where(reverse, following, np.arange(len(corners)))
    ends = np.where(reverse, np.arange(len(corners)), following)
    left, right = shared_edges(vertices, faces, corners[starts], corners[ends])
    start, end = positions[corners[starts[left]]], positions[corners[ends[left]]]
    suggestions, cuts = suggest_groups(
        np.concatenate([mesh.groups for mesh in meshes]),
        np.concatenate([mesh.areas for mesh in meshes]),
        np.concatenate([mesh.normals for mesh in meshes]),
        np.column_stack((faces[left], faces[right])), end - start,
    )
    for mesh, begin, end_face in zip(meshes, face_starts, face_starts[1:]):
        values = suggestions[begin:end_face]
        if values.any():
            plan.assignments[mesh.object] = values.copy()
    owners = np.searchsorted(face_starts[1:], faces[left[cuts]], side='right')
    for index in np.unique(owners):
        edges = cuts[owners == index]
        plan.lines[meshes[index].owner].append(np.stack((start[edges], end[edges]), axis=1).reshape(-1, 3))


def propose(context, game):
    scene = context.scene.nwo
    scale = CoordinateSystem.from_scene(scene)
    default_bsp = scene.regions_table[0].name if scene.regions_table else 'default'
    default_perm = scene.permutations_table[0].name if scene.permutations_table else 'default'
    bsp_names = {entry.name for entry in scene.regions_table}
    permutations = {entry.name for entry in scene.permutations_table}
    domains = defaultdict(list)
    analysed = set()
    skipped = set()

    for ob, mesh, matrix, owner, collection in _placements(context):
        if ob in analysed or not len(ob.data.polygons):
            continue
        mesh_type = ob.data.nwo.mesh_type or INSTANCE
        if mesh_type not in {STRUCTURE, INSTANCE, WATER_SURFACE}:
            continue
        structure = mesh_type == STRUCTURE and game == 'reach'
        instance = not structure and mesh_type != WATER_SURFACE
        if structure and ob != owner:
            skipped.add(ob)
            continue
        if instance and (mesh_type == STRUCTURE and not ob.nwo.proxy_instance
                         or ob.nwo.poop_lighting not in {'per_pixel', 'automatic'}):
            continue
        automatic = instance and ob.nwo.poop_lighting == 'automatic'
        try:
            geometry = _geometry(ob, mesh, matrix, owner, game, scale.to_world_scale, automatic)
        except ValueError:
            skipped.add(ob)
            continue
        if geometry is False:
            continue
        if geometry is None:
            skipped.add(ob)
            continue

        if structure:
            bsp = getattr(collection, 'region', None) or ob.nwo.region_name
            perm = getattr(collection, 'permutation', None) or ob.nwo.permutation_name
            domain = (bsp if bsp in bsp_names else default_bsp, perm if perm in permutations else default_perm)
        else:
            domain = ob
        domains[domain].append(geometry)
        analysed.add(ob)

    plan = ChartPlan(lines=defaultdict(list), analysed=len(analysed), skipped=len(skipped - analysed))
    for meshes in domains.values():
        _plan_domain(meshes, plan, 0.0001 / scale.meters_per_unit)
    plan.lines = {ob: np.concatenate(lines) for ob, lines in plan.lines.items()}
    return plan


def apply_plan(plan):
    variants = defaultdict(list)
    for ob, groups in plan.assignments.items():
        variants[ob.data, groups.tobytes()].append(ob)
    for (source, _), objects in variants.items():
        groups = plan.assignments[objects[0]]
        mesh = source.copy() if source.users - int(source.use_fake_user) > len(objects) else source
        for group in np.unique(groups[groups > 0]):
            prop = next((p for p in mesh.nwo.face_props
                         if p.type == CHART_GROUP and p.lightmap_chart_group == int(group)), None)
            mask = groups == group
            if prop is None:
                prop = utils.add_face_prop(mesh, CHART_GROUP, mask)
                prop.lightmap_chart_group = int(group)
            else:
                face_attributes.set_mask(mesh, prop, mask | face_attributes.mask(mesh, prop))
        if mesh != source:
            for ob in objects:
                ob.data = mesh


_preview = None
_batches = None
_shader = None
_draw_handle = None


def _scene_key(context):
    return context.scene.as_pointer(), context.view_layer.name


def _current_plan(context):
    return _preview[1] if _preview and _preview[0] == _scene_key(context) else None


def _redraw():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type in {'VIEW_3D', 'PROPERTIES'}:
                area.tag_redraw()


@persistent
def clear_preview(*_):
    global _preview, _batches, _shader, _draw_handle
    if _draw_handle is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_draw_handle, 'WINDOW')
        _draw_handle = None
    _preview = _batches = _shader = None


def _set_preview(context, plan):
    global _preview, _draw_handle
    clear_preview()
    _preview = _scene_key(context), plan
    if plan.lines and not bpy.app.background:
        _draw_handle = bpy.types.SpaceView3D.draw_handler_add(_draw, (), 'WINDOW', 'POST_VIEW')
    _redraw()


def _draw():
    global _batches, _shader
    context = bpy.context
    plan = _current_plan(context)
    if plan is None or not context.space_data.overlay.show_overlays:
        return
    if _batches is None:
        _shader = gpu.shader.from_builtin('POLYLINE_UNIFORM_COLOR')
        _batches = {ob: batch_for_shader(_shader, 'LINES', {'pos': points.astype(np.float32)})
                    for ob, points in plan.lines.items()}
    depth, mask = gpu.state.depth_test_get(), gpu.state.depth_mask_get()
    try:
        gpu.state.depth_test_set('LESS_EQUAL')
        gpu.state.depth_mask_set(False)
        _shader.bind()
        _shader.uniform_float('viewportSize', gpu.state.viewport_get()[2:])
        _shader.uniform_float('lineWidth', 3.0)
        _shader.uniform_float('color', (1.0, 0.62, 0.12, 1.0))
        for ob, batch in _batches.items():
            try:
                if ob.visible_get(view_layer=context.view_layer, viewport=context.space_data):
                    batch.draw(_shader)
            except ReferenceError:
                continue
    finally:
        gpu.state.depth_test_set(depth)
        gpu.state.depth_mask_set(mask)


def _supported(context):
    return (context.scene.nwo.asset_type == 'scenario'
            and face_prop_game_supported(CHART_GROUP, _game(context)))


def _game(context):
    return utils.get_game(context.scene.nwo.scene_project, use_external=False)


class NWO_OT_SuggestLightmapChartGroups(bpy.types.Operator):
    bl_idname = 'nwo.suggest_lightmap_chart_groups'
    bl_label = 'Suggest Lightmap Chart Groups'
    bl_description = 'Preview new lightmap chart seams for the scenario'

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and _supported(context)

    def execute(self, context):
        plan = propose(context, _game(context))
        _set_preview(context, plan)
        self.report({'INFO'}, f'{plan.seam_count:,} suggested seams across {plan.analysed:,} analysed meshes')
        return {'FINISHED'}


class NWO_OT_ApplyLightmapChartGroups(bpy.types.Operator):
    bl_idname = 'nwo.apply_lightmap_chart_groups'
    bl_label = 'Apply Chart Groups'
    bl_description = 'Write the previewed chart groups as Foundry face properties'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        plan = _current_plan(context)
        return context.mode == 'OBJECT' and _supported(context) and bool(plan and plan.assignments)

    def execute(self, context):
        previous = _current_plan(context)
        plan = propose(context, _game(context))
        if (previous is None or previous.assignments.keys() != plan.assignments.keys()
                or any(not np.array_equal(values, previous.assignments[ob])
                       for ob, values in plan.assignments.items())
                or previous.lines.keys() != plan.lines.keys()
                or any(not np.array_equal(lines, previous.lines[ob]) for ob, lines in plan.lines.items())):
            _set_preview(context, plan)
            self.report({'WARNING'}, 'The scenario changed. Review the updated seam preview before applying')
            return {'CANCELLED'}
        apply_plan(plan)
        clear_preview()
        _redraw()
        self.report({'INFO'}, f'Applied chart groups to {len(plan.assignments):,} meshes')
        return {'FINISHED'}


class NWO_OT_ClearLightmapChartPreview(bpy.types.Operator):
    bl_idname = 'nwo.clear_lightmap_chart_preview'
    bl_label = 'Clear Preview'
    bl_description = 'Hide suggested lightmap chart seams'

    @classmethod
    def poll(cls, context):
        return _current_plan(context) is not None

    def execute(self, context):
        clear_preview()
        _redraw()
        return {'FINISHED'}


def draw_panel(layout, context):
    if not _supported(context):
        return
    layout.operator(NWO_OT_SuggestLightmapChartGroups.bl_idname, icon='UV')
    if (plan := _current_plan(context)) is None:
        return
    layout.label(text=f'{plan.seam_count:,} seams suggested · {plan.analysed:,} meshes analysed')
    if plan.skipped:
        layout.label(text=f'{plan.skipped:,} meshes could not be analysed', icon='INFO')
    row = layout.row(align=True)
    row.operator(NWO_OT_ApplyLightmapChartGroups.bl_idname)
    row.operator(NWO_OT_ClearLightmapChartPreview.bl_idname, text='', icon='X')


classes = (NWO_OT_SuggestLightmapChartGroups, NWO_OT_ApplyLightmapChartGroups, NWO_OT_ClearLightmapChartPreview)
_clear_handlers = (bpy.app.handlers.load_pre, bpy.app.handlers.undo_post, bpy.app.handlers.redo_post)


def register():
    for handlers in _clear_handlers:
        handlers.append(clear_preview)


def unregister():
    clear_preview()
    for handlers in _clear_handlers:
        handlers.remove(clear_preview)
