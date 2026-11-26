"""Editable Blender meshes and explicit collision builds for Reach ceilings."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from uuid import uuid4

import bpy
from bpy.app.handlers import persistent
from mathutils import Vector

from ... import scenario_build_logs, utils
from ...coordinate_system import CoordinateSystem, axis_rotation
from ...export import ceiling_design
from ...tags import structure_ceiling_edit as tags
from ...tags.backend import TagDocument, read_only_tags
from ...tags.scenario import ScenarioDocument
from . import navigation_rebuild, workspaces
from .objective_overlay import Overlay


COLLECTION = 'foundry_ceiling_design'
MESH_TYPE = '_connected_geometry_mesh_type_boundary_surface'
KINDS = ('SOFT_CEILING', 'SOFT_KILL', 'SLIP_SURFACE')
_executor = _job = None
_built = {}
_status = ''
_outline = Overlay()
_outline_owner = None


@dataclass
class Job:
    future: object
    cancelled: Event


class NWO_CeilingDesignChoice(bpy.types.PropertyGroup):
    path: bpy.props.StringProperty()


class NWO_CeilingGeometryDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    root: bpy.props.StringProperty()
    path: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty()
    saved_source: bpy.props.StringProperty()
    scale: bpy.props.StringProperty()
    forward: bpy.props.StringProperty()
    collection: bpy.props.PointerProperty(type=bpy.types.Collection)


def choices(draft):
    with read_only_tags(), ScenarioDocument(draft.source, tags_root=draft.root, game='reach', must_exist=True) as doc:
        designs = tags.targets(doc)
    draft.designs.clear()
    for path in designs:
        item = draft.designs.add()
        item.name = path.relative_to(Path(draft.root)).as_posix()
        item.path = str(path)
    if draft.design not in draft.designs:
        draft.design = next((item.name for item in draft.designs if 'ceiling' in Path(item.path).stem),
                            draft.designs[0].name if draft.designs else '')


def chosen(scene):
    state = scene.nwo_boundary_draft
    target = state.designs.get(state.design)
    if target is None:
        return state, None, None
    path = Path(target.path)
    entry = next((entry for entry in scene.nwo_ceiling_geometry
                  if (entry.source, entry.root, entry.path) == (state.source, state.root, str(path))), None)
    return state, path, entry


def mesh_object(entry, row, coordinates):
    label = row.name or 'Unnamed Ceiling'
    mesh = bpy.data.meshes.new(label)
    positions, faces, indices = [], [], {}
    for triangle in row.triangles:
        face = []
        for point in triangle:
            if point not in indices:
                indices[point] = len(positions)
                positions.append(coordinates.position(point, world_units=True))
            face.append(indices[point])
        faces.append(tuple(face))
    mesh.from_pydata(positions, [], faces)
    mesh.update()
    mesh.nwo.mesh_type = MESH_TYPE
    mesh.nwo.boundary_surface_type = KINDS[row.kind]
    ob = bpy.data.objects.new(label, mesh)
    ob.nwo.export_this = False
    ob.nwo_ceiling_name = row.name
    ob.display_type = 'WIRE'
    ob.show_wire = True
    ob.hide_render = True
    entry.collection.objects.link(ob)
    return ob


def select(context, ob):
    for selected in context.selected_objects:
        selected.select_set(False)
    ob.select_set(True)
    context.view_layer.objects.active = ob


def sample(context, entry):
    collection = entry.collection
    if collection is None or collection not in tuple(context.scene.collection.children) or collection.users > 2:
        raise ValueError('Keep the editable ceiling collection local to this scene.')
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    if (cs.scale, cs.forward) != (entry.scale, entry.forward):
        raise ValueError('Restore the scene units and forward axis used to import the ceilings.')
    rotate = axis_rotation(cs.to_halo_rotation).to_3x3()
    graph = context.evaluated_depsgraph_get()
    result = []
    for ob in collection.objects:
        if ob.type != 'MESH' or ob.data.nwo.mesh_type != MESH_TYPE or ob.library or ob.override_library:
            raise ValueError(f'{ob.name}: only local boundary-surface meshes belong in this collection.')
        if ob.mode == 'EDIT':
            ob.update_from_editmode()
        evaluated = ob.evaluated_get(graph)
        mesh = evaluated.to_mesh()
        try:
            mesh.calc_loop_triangles()
            matrix = evaluated.matrix_world
            points = [tuple((rotate @ (matrix @ v.co)) * cs.to_world_scale) for v in mesh.vertices]
            meshes = mesh.loop_triangles
            triangles = tuple(tuple(points[index] for index in face.vertices) for face in meshes)
            result.append(tags.Ceiling(ob.nwo_ceiling_name, KINDS.index(ob.data.nwo.boundary_surface_type), triangles))
        finally:
            evaluated.to_mesh_clear()
    values = tuple(result)
    tags.validate_source(values)
    return values


def import_geometry(context, draft, path):
    with read_only_tags(), TagDocument(path, tags_root=draft.root, game='reach', must_exist=True) as document:
        rows = tags.read(document)
        baseline = tags.signature(document)
    tags.validate_source(rows)
    scene = context.scene
    entry = scene.nwo_ceiling_geometry.add()
    entry.source, entry.root, entry.path = draft.source, draft.root, str(path)
    cs = CoordinateSystem.from_scene(scene.nwo)
    entry.scale, entry.forward = cs.scale, cs.forward
    entry.baseline = baseline
    collection = bpy.data.collections.new(f'Ceiling Meshes — {path.stem}')
    collection[COLLECTION] = str(path)
    entry.collection = collection
    scene.collection.children.link(collection)
    objects = [mesh_object(entry, row, cs) for row in rows]
    context.view_layer.update()
    entry.saved_source = tags.source_hash(sample(context, entry))
    if objects:
        select(context, objects[0])
    workspaces._visibility.clear()
    return entry


def edit_for(context, source, root):
    updates = []
    for entry in getattr(context.scene, 'nwo_ceiling_geometry', ()):
        if (entry.source, entry.root) != (str(source), str(root)):
            continue
        digest = tags.source_hash(sample(context, entry))
        if digest == entry.saved_source:
            continue
        build = _built.get((Path(entry.path), entry.baseline, digest))
        if build is None:
            raise ValueError(f'{Path(entry.path).name}: build ceiling collision for the current mesh edits before saving.')
        updates.append(build)
    return tuple(updates)


def live_drafts(context, source, root, tracked, reads):
    entries = {Path(entry.path): entry for entry in context.scene.nwo_ceiling_geometry
               if (entry.source, entry.root) == (str(source), str(root))}
    tracked.update(path for path, _, _ in _built if path in entries)
    tracked.update(entries.keys() & reads.keys())
    drafts = []
    for path in sorted(tracked):
        entry = entries.get(path)
        baseline = entry.baseline if entry else ''
        built = None
        if entry and any(filename == path and revision == baseline for filename, revision, _ in _built):
            digest = tags.source_hash(sample(context, entry))
            if digest != entry.saved_source:
                built = _built.get((path, baseline, digest))
        drafts.append(tags.CollisionDraft(path, baseline, built))
    return tuple(drafts)


def live_sampler(scene=None):
    from .. import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    if controller and (scene is None or controller.view.scene == scene):
        return controller.boundaries
    return None


def live_changed(scene=None):
    if sampler := live_sampler(scene):
        sampler.collision_changed()


def accept_saved(scene, updates):
    previous = []
    for update in updates:
        for entry in scene.nwo_ceiling_geometry:
            if entry.path == str(update.path):
                previous.append((entry, entry.baseline, entry.saved_source))
                entry.baseline, entry.saved_source = update.baseline, update.source_digest
    if previous:
        live_changed(scene)

    def restore():
        for entry, baseline, digest in previous:
            entry.baseline, entry.saved_source = baseline, digest
        if previous:
            live_changed(scene)

    return restore


def finish():
    global _job, _status
    if _job is None:
        return None
    if not _job.future.done():
        return .1
    job, _job = _job, None
    try:
        built = job.future.result()
        if job.cancelled.is_set():
            _status = 'Ceiling collision build cancelled.'
        else:
            _built[(built.path, built.baseline, built.source_digest)] = built
            _status = 'Ceiling collision built. Save Scenario Tag to write it.'
            live_changed()
    except (OSError, ValueError, RuntimeError) as exc:
        _status = str(exc)
    navigation_rebuild.redraw()
    return None


def build(context, entry):
    global _executor, _job, _status
    surfaces = sample(context, entry)
    path, root = Path(entry.path), Path(entry.root)
    if tags.source_hash(surfaces) == entry.saved_source:
        _status = 'Ceiling collision is up to date.'
        return
    if Path(utils.get_tags_path()).resolve() != root:
        raise ValueError('Select the project that owns this ceiling design.')
    relative = Path('foundry_ceiling_build_' + uuid4().hex)
    data_root = Path(utils.get_data_path()).resolve()
    runner = utils.prepare_tool(ceiling_design.command(relative), in_background=True)
    from .boundaries import refresh_draft_geometry
    catalog = {path: surfaces}
    for other in context.scene.nwo_ceiling_geometry:
        if other.path == entry.path or (other.source, other.root) != (entry.source, entry.root):
            continue
        try:
            catalog[Path(other.path)] = sample(context, other)
        except ValueError:
            # A different design may still be in the middle of a mesh edit.
            # Keep its saved outline until that design can be sampled again.
            continue
    refresh_draft_geometry(context.scene, entry.source, entry.root, catalog)
    cancelled = Event()
    if _executor is None:
        _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Foundry ceiling collision')
    future = scenario_build_logs.submit(
        _executor, 'Ceiling Collision', Path(entry.source), root, cancelled,
        ceiling_design.compile_design, path, entry.baseline, surfaces, relative, data_root, root,
        lambda: navigation_rebuild.run_tool(runner, cancelled))
    _job = Job(future, cancelled)
    _status = 'Building ceiling collision…'
    if not bpy.app.timers.is_registered(finish):
        bpy.app.timers.register(finish, first_interval=.1)


class NWO_OT_CeilingGeometry(bpy.types.Operator):
    bl_idname = 'nwo.ceiling_geometry'
    bl_label = 'Edit Ceiling Geometry'
    bl_options = {'UNDO', 'INTERNAL'}

    action: bpy.props.EnumProperty(items=tuple((key, key.title(), '') for key in ('EDIT', 'ADD', 'BUILD', 'CANCEL')))

    @classmethod
    def poll(cls, context):
        return workspaces.mode(context.workspace) == 'BSP' and context.scene.nwo_boundary_draft.source

    def execute(self, context):
        try:
            state, path, entry = chosen(context.scene)
            if path is None:
                raise ValueError('Choose a structure design.')
            if self.action == 'CANCEL':
                if _job:
                    _job.cancelled.set()
                return {'FINISHED'}
            if _job is not None:
                raise ValueError('Wait for the current ceiling collision build.')
            if self.action in {'EDIT', 'ADD'} and context.mode != 'OBJECT':
                raise ValueError('Use Object Mode to load or add a ceiling mesh.')
            if self.action == 'EDIT':
                if entry is None:
                    import_geometry(context, state, path)
            elif self.action == 'ADD':
                entry = entry or import_geometry(context, state, path)
                cs = CoordinateSystem.from_scene(context.scene.nwo)
                center = axis_rotation(cs.to_halo_rotation).to_3x3() @ context.scene.cursor.location * cs.to_world_scale
                corners = tuple(tuple(center + Vector(offset)) for offset in
                                ((-1, -1, 0), (-1, 1, 0), (1, 1, 0), (1, -1, 0)))
                from .script_points import unique_name
                name = unique_name('soft_ceiling', (ob.nwo_ceiling_name for ob in entry.collection.objects))
                ob = mesh_object(entry, tags.Ceiling(name, 0, (corners[:3], (corners[0], corners[2], corners[3]))), cs)
                context.view_layer.update()
                select(context, ob)
            elif self.action == 'BUILD' and entry is not None:
                build(context, entry)
            else:
                return {'CANCELLED'}
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def draw(layout, context):
    state, _, entry = chosen(context.scene)
    if not state.designs:
        return
    box = layout.box()
    box.prop_search(state, 'design', state, 'designs', text='Structure Design')
    row = box.row(align=True)
    if entry is None:
        row.operator('nwo.ceiling_geometry', text='Edit Ceiling Geometry', icon='MESH_PLANE').action = 'EDIT'
    else:
        row.operator('nwo.ceiling_geometry', text='Add Ceiling', icon='ADD').action = 'ADD'
        if _job is not None:
            row.operator('nwo.ceiling_geometry', text='Cancel Build', icon='CANCEL').action = 'CANCEL'
        else:
            row.operator('nwo.ceiling_geometry', text='Build Ceiling Collision', icon='MOD_PHYSICS').action = 'BUILD'
    ob = context.object
    if ob and ob.type == 'MESH' and entry and entry.collection and ob.name in entry.collection.objects:
        box.prop(ob, 'nwo_ceiling_name')
        box.prop(ob.data.nwo, 'boundary_surface_type')
    sampler = live_sampler(context.scene)
    if sampler and sampler.collision_error:
        box.label(text=sampler.collision_error, icon='ERROR')
    elif _status:
        status = _status
        if (_status.startswith('Ceiling collision built') and sampler and entry
                and sampler.accepted_serial == sampler.serial
                and Path(entry.path).relative_to(Path(entry.root)).as_posix() in sampler.collision_accepted):
            status = 'Ceiling collision is live. Save Scenario Tag to write it.'
        box.label(text=status, icon='INFO')


@persistent
def invalidate_overlay(scene, graph):
    if _outline_owner is not None and any(
            update.id.session_uid in _outline_owner for update in graph.updates):
        _outline.key = None


def draw_overlay(context, *, xray):
    global _outline_owner
    ob = context.object
    _, _, entry = chosen(context.scene)
    if not (ob and ob.type == 'MESH' and ob.visible_get() and entry and entry.collection
            and ob.name in entry.collection.objects):
        _outline_owner = None
        return False
    _outline_owner = ob.session_uid, ob.data.session_uid
    matrix = ob.matrix_world
    key = _outline_owner, tuple(value for row in matrix for value in row), ob.mode

    def points():
        if ob.mode == 'EDIT':
            import bmesh
            mesh = bmesh.from_edit_mesh(ob.data)
            return ([matrix @ vert.co for edge in mesh.edges for vert in edge.verts],)
        mesh = ob.data
        return ([matrix @ mesh.vertices[i].co for edge in mesh.edges for i in edge.vertices],)

    _outline.draw_geometry(key, points, (True,), ((.96, .58, .22, .95),), (2.2,), xray=xray)
    return True


@persistent
def close_before_loading(*_):
    global _outline_owner, _status
    if _job is not None:
        _job.cancelled.set()
    _outline_owner, _status = None, ''
    _outline.clear()


classes = (NWO_CeilingDesignChoice, NWO_CeilingGeometryDraft, NWO_OT_CeilingGeometry)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_ceiling_geometry = bpy.props.CollectionProperty(type=NWO_CeilingGeometryDraft)
    bpy.types.Object.nwo_ceiling_name = bpy.props.StringProperty(name='Boundary Name')
    bpy.app.handlers.depsgraph_update_post.append(invalidate_overlay)
    bpy.app.handlers.load_pre.append(close_before_loading)


def unregister():
    global _executor, _job
    if _job is not None:
        _job.cancelled.set()
        _job = None
    if bpy.app.timers.is_registered(finish):
        bpy.app.timers.unregister(finish)
    if _executor is not None:
        _executor.shutdown(wait=False, cancel_futures=True)
        _executor = None
    _built.clear()
    bpy.app.handlers.load_pre.remove(close_before_loading)
    bpy.app.handlers.depsgraph_update_post.remove(invalidate_overlay)
    _outline.clear()
    del bpy.types.Object.nwo_ceiling_name
    del bpy.types.Scene.nwo_ceiling_geometry
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
