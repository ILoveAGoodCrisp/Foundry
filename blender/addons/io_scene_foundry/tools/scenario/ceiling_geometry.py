"""Editable Blender meshes and explicit collision builds for Reach ceilings."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from math import atan2, degrees, hypot
from pathlib import Path
from threading import Event
from uuid import uuid4

import bpy
from bpy.app.handlers import persistent
from mathutils import Vector
from mathutils.geometry import closest_point_on_tri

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
_last_cursor = None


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


def select(context, ob, others=()):
    for selected in context.selected_objects:
        selected.select_set(False)
    ob.select_set(True)
    for other in others:
        other.select_set(True)
    context.view_layer.objects.active = ob


def new_boundary_name(scene, state, kind):
    from .script_points import unique_name

    names = {row.boundary for row in state.ceilings}
    for entry in scene.nwo_ceiling_geometry:
        if (entry.source, entry.root) == (state.source, state.root) and entry.collection:
            names.update(ob.nwo_ceiling_name for ob in entry.collection.objects)
    return unique_name(kind.lower(), names)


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


def import_geometry(context, draft, path, *, select_first=True, boundary=None):
    with read_only_tags(), TagDocument(path, tags_root=draft.root, game='reach', must_exist=True) as document:
        rows = tags.read(document)
        baseline = tags.signature(document)
    if boundary is not None and not any((row.name, row.kind) == boundary for row in rows):
        raise ValueError('Choose the structure design that contains this boundary.')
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
    if select_first and objects:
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

    action: bpy.props.EnumProperty(items=tuple((key, key.title(), '')
        for key in ('EDIT', 'ADD', 'BUILD', 'CANCEL', 'SELECT')))

    @classmethod
    def description(cls, context, properties):
        return {
            'EDIT': 'Load the chosen structure design as editable boundary meshes',
            'ADD': 'Create an acceleration ceiling at the 3D cursor',
            'BUILD': 'Build collision for the current boundary meshes',
            'CANCEL': 'Cancel the current collision build',
            'SELECT': 'Open the chosen structure design and select the listed boundary meshes',
        }.get(properties.action, cls.bl_label)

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
            if self.action in {'EDIT', 'ADD', 'SELECT'} and context.mode != 'OBJECT':
                raise ValueError('Use Object Mode to load, add or select boundary meshes.')
            if self.action == 'EDIT':
                if entry is None:
                    import_geometry(context, state, path)
            elif self.action == 'ADD':
                entry = entry or import_geometry(context, state, path)
                cs = CoordinateSystem.from_scene(context.scene.nwo)
                center = axis_rotation(cs.to_halo_rotation).to_3x3() @ context.scene.cursor.location * cs.to_world_scale
                corners = tuple(tuple(center + Vector(offset)) for offset in
                                ((-1, -1, 0), (-1, 1, 0), (1, 1, 0), (1, -1, 0)))
                name = new_boundary_name(context.scene, state, 'SOFT_CEILING')
                ob = mesh_object(entry, tags.Ceiling(name, 0, (corners[:3], (corners[0], corners[2], corners[3]))), cs)
                context.view_layer.update()
                select(context, ob)
            elif self.action == 'BUILD' and entry is not None:
                build(context, entry)
            elif self.action == 'SELECT' and 0 <= state.index < len(state.ceilings):
                row = state.ceilings[state.index]
                if entry is None:
                    entry = import_geometry(context, state, path, select_first=False, boundary=(row.boundary, row.kind))
                if entry.collection is None:
                    raise ValueError('Load the editable ceiling collection to select boundary meshes.')
                selectable = set(context.selectable_objects)
                matches = [ob for ob in entry.collection.objects
                           if ob in selectable and ob.type == 'MESH' and ob.nwo_ceiling_name == row.boundary
                           and row.kind in range(len(KINDS)) and ob.data.nwo.boundary_surface_type == KINDS[row.kind]]
                if not matches:
                    raise ValueError('No selectable mesh matches this boundary in the chosen structure design.')
                active = context.view_layer.objects.active
                select(context, active if active in matches else matches[0], matches)
            else:
                return {'CANCELLED'}
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def selected_face_triangles(context, coordinates, reverse, offset=0.0):
    rotate = axis_rotation(coordinates.to_halo_rotation).to_3x3()
    triangles = []
    graph = context.evaluated_depsgraph_get()
    for ob in context.objects_in_mode:
        if ob.type != 'MESH':
            continue
        ob.update_from_editmode()
        mesh = ob.data
        mesh.calc_loop_triangles()
        matrix = ob.evaluated_get(graph).matrix_world
        mirrored = matrix.to_3x3().determinant() < 0
        positions, faces = {}, []
        for face in mesh.loop_triangles:
            polygon = mesh.polygons[face.polygon_index]
            if not polygon.select or polygon.hide:
                continue
            indices = tuple(face.vertices)
            for index in indices:
                if index not in positions:
                    position = matrix @ mesh.vertices[index].co
                    positions[index] = (rotate @ position) * coordinates.to_world_scale
            faces.append(indices[::-1] if mirrored else indices)
        if offset:
            normals = defaultdict(Vector)
            for indices in faces:
                a, b, c = (positions[i] for i in indices)
                normal = (b - a).cross(c - a)
                for index in indices:
                    normals[index] += normal
            for index, point in positions.items():
                normal = normals[index]
                if not normal.length_squared:
                    raise ValueError('Cannot offset the selected faces at a vertex with no consistent normal.')
                positions[index] = point + normal.normalized() * offset
        for indices in faces:
            triangles.append(tuple(tuple(positions[i]) for i in (reversed(indices) if reverse else indices)))
    return tuple(triangles)


class NWO_OT_CeilingFromFaces(bpy.types.Operator):
    bl_idname = 'nwo.ceiling_from_faces'
    bl_label = 'Boundary from Selected Faces'
    bl_description = 'Copy selected edit-mesh faces into the chosen structure design as an independent boundary'
    bl_options = {'UNDO'}

    kind: bpy.props.EnumProperty(name='Boundary Type', items=(
        ('SOFT_CEILING', 'Acceleration Ceiling', ''), ('SOFT_KILL', 'Soft Kill', ''),
        ('SLIP_SURFACE', 'Slip Surface', '')))
    reverse: bpy.props.BoolProperty(name='Reverse Face Direction',
        description='Point the boundary faces opposite the source face normals')
    offset: bpy.props.FloatProperty(name='Offset from Source (WU)', precision=3, soft_min=-1.0, soft_max=1.0,
        description='Move the new boundary along the source face normals in Halo world units')

    @classmethod
    def poll(cls, context):
        if workspaces.mode(context.workspace) != 'BSP' or context.mode != 'EDIT_MESH':
            cls.poll_message_set('Select mesh faces in Edit Mode in Halo BSP & Clusters.')
            return False
        return chosen(context.scene)[1] is not None and _job is None

    def invoke(self, context, event):
        state, path, _ = chosen(context.scene)
        self.destination = state.source, state.root, path
        return context.window_manager.invoke_props_dialog(self, confirm_text='Create Boundary')

    def execute(self, context):
        state, path, entry = chosen(context.scene)
        try:
            destination = (state.source, state.root, path)
            if path is None or getattr(self, 'destination', destination) != destination:
                raise ValueError('The selected structure design changed. Choose the boundary again.')
            cs = CoordinateSystem.from_scene(context.scene.nwo)
            triangles = selected_face_triangles(context, cs, self.reverse, self.offset)
            if not triangles:
                raise ValueError('Select one or more visible mesh faces to copy.')
            surface = tags.Ceiling(self.kind.lower(), KINDS.index(self.kind), triangles)
            tags.validate_source((surface,))
            if entry:
                if (entry.scale, entry.forward) != (cs.scale, cs.forward):
                    raise ValueError('Restore the scene units and forward axis used to import the ceilings.')
                if (not entry.collection or entry.collection.library or entry.collection.override_library
                        or entry.collection not in tuple(context.scene.collection.children) or entry.collection.users > 2):
                    raise ValueError('Keep the editable ceiling collection local to this scene.')
            else:
                entry = import_geometry(context, state, path, select_first=False)
            name = new_boundary_name(context.scene, state, self.kind)
            if bpy.ops.object.mode_set(mode='OBJECT') != {'FINISHED'}:
                raise ValueError('Blender could not leave mesh Edit Mode to select the new boundary.')
            boundary = mesh_object(entry, tags.Ceiling(name, surface.kind, surface.triangles), cs)
            context.view_layer.update()
            if boundary in context.selectable_objects:
                select(context, boundary)
        except (ValueError, RuntimeError, OSError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, f'Created {name} from {len(triangles)} triangles. Build Ceiling Collision to preview it.')
        return {'FINISHED'}


@dataclass(frozen=True)
class SlipContact:
    name: str
    face: int
    point: Vector
    distance: float
    normal_offset: float
    slope: float


def slip_contact(surfaces, position):
    """Measure against the finite design triangles, in Reach world units."""
    best = None
    for surface in surfaces:
        if surface.kind != KINDS.index('SLIP_SURFACE'):
            continue
        for index, triangle in enumerate(surface.triangles):
            a, b, c = map(Vector, triangle)
            normal = (b - a).cross(c - a)
            if not normal.length_squared:
                continue
            point = closest_point_on_tri(position, a, b, c)
            delta = position - point
            distance = delta.length
            if best is None or distance < best.distance:
                normal.normalize()
                slope = degrees(atan2(hypot(normal.x, normal.y), abs(normal.z)))
                best = SlipContact(surface.name, index, point, distance, delta.dot(normal), slope)
    if best is None:
        raise ValueError('This structure design has no slip-surface triangles to measure.')
    return best


def inspect_slip(context):
    draft, path, entry = chosen(context.scene)
    if path is None:
        raise ValueError('Choose a structure design to inspect.')
    if entry is None:
        with read_only_tags(), TagDocument(path, tags_root=draft.root, game='reach', must_exist=True) as design:
            surfaces = tags.read(design)
    else:
        surfaces = sample(context, entry)
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    position = axis_rotation(coordinates.to_halo_rotation).to_3x3() @ context.scene.cursor.location * coordinates.to_world_scale
    return (draft.source, draft.root, path), slip_contact(surfaces, position)


def can_restore_cursor(scene):
    return _last_cursor is not None and (scene.session_uid, tuple(scene.cursor.location)) == _last_cursor[:2]


class NWO_OT_InspectSlipSurface(bpy.types.Operator):
    bl_idname = 'nwo.inspect_slip_surface'
    bl_label = 'Inspect Slip Surface at Cursor'
    bl_description = 'Measure the nearest slip-surface triangle in the selected design and optionally snap the 3D cursor to it'

    snap: bpy.props.BoolProperty(name='Move Cursor to Nearest Point', options={'SKIP_SAVE'})
    restore: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return workspaces.mode(context.workspace) == 'BSP' and chosen(context.scene)[1] is not None

    def invoke(self, context, event):
        if self.restore:
            return self.execute(context)
        try:
            self.destination, self.contact = inspect_slip(context)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self, width=420, confirm_text='Done')

    def draw(self, context):
        from ...tags.scenario_boundaries import Settings, SURFACES
        from .boundaries import surface_override

        hit = self.contact
        layout = self.layout
        layout.label(text=f'{hit.name or "Unnamed Slip Surface"} · Triangle {hit.face + 1}')
        layout.label(text=f'Distance from cursor: {hit.distance:.4f} WU')
        layout.label(text=f'Offset along face normal: {hit.normal_offset:+.4f} WU')
        layout.label(text=f'Slope from horizontal: {hit.slope:.1f}°')
        draft, path, _ = chosen(context.scene)
        if (draft.source, draft.root, path) == self.destination and draft.baseline:
            box = layout.box()
            box.label(text='Scenario Soft-Surface Thresholds')
            try:
                saved = Settings.decode(draft.baseline).surfaces
                pending = surface_override(draft, saved)
            except ValueError as exc:
                box.label(text=str(exc), icon='ERROR')
            else:
                if pending is None:
                    box.label(text='Uses engine defaults')
                for index, (_, label, _) in enumerate(SURFACES):
                    current = pending[index] if pending else None
                    previous = saved[index] if saved else None
                    if current is None and previous is None:
                        continue
                    row = box.split(factor=.5)
                    row.label(text=label)
                    value = f'{current:.4g}' if current is not None else 'Default'
                    if current != previous:
                        baseline = f'{previous:.4g}' if previous is not None else 'default'
                        value += f'  ·  Saved {baseline}'
                    row.label(text=value)
        layout.prop(self, 'snap')

    def execute(self, context):
        global _last_cursor
        scene = context.scene
        if self.restore:
            if not can_restore_cursor(scene):
                return {'CANCELLED'}
            scene.cursor.location = _last_cursor[2]
            _last_cursor = None
            return {'FINISHED'}
        if not self.snap:
            return {'FINISHED'}
        try:
            destination, hit = inspect_slip(context)
            if destination != getattr(self, 'destination', destination):
                raise ValueError('The structure design changed. Inspect the new selection.')
            coordinates = CoordinateSystem.from_scene(scene.nwo)
            original = tuple(scene.cursor.location)
            scene.cursor.location = coordinates.position(hit.point, world_units=True)
            snapped = tuple(scene.cursor.location)
            if original != snapped:
                _last_cursor = scene.session_uid, snapped, original
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def draw(layout, context):
    state, path, entry = chosen(context.scene)
    if not state.designs:
        return
    box = layout.box()
    box.prop_search(state, 'design', state, 'designs', text='Structure Design')
    inspect = box.row()
    inspect.operator_context = 'INVOKE_DEFAULT'
    inspect.operator('nwo.inspect_slip_surface', icon='DRIVER_DISTANCE')
    if can_restore_cursor(context.scene):
        box.operator('nwo.inspect_slip_surface', text='Restore Cursor Position', icon='LOOP_BACK').restore = True
    if context.mode == 'EDIT_MESH':
        faces = box.row()
        faces.operator_context = 'INVOKE_DEFAULT'
        faces.operator('nwo.ceiling_from_faces', icon='FACESEL')
    row = box.row(align=True)
    row.enabled = path is not None
    if entry is None:
        row.operator('nwo.ceiling_geometry', text='Edit Ceiling Geometry', icon='MESH_PLANE').action = 'EDIT'
    else:
        row.operator('nwo.ceiling_geometry', text='Add Ceiling', icon='ADD').action = 'ADD'
        if _job is not None:
            row.operator('nwo.ceiling_geometry', text='Cancel Build', icon='CANCEL').action = 'CANCEL'
        else:
            row.operator('nwo.ceiling_geometry', text='Build Ceiling Collision', icon='MOD_PHYSICS').action = 'BUILD'
    if 0 <= state.index < len(state.ceilings):
        lookup = box.row()
        lookup.enabled = path is not None and context.mode == 'OBJECT' and _job is None
        lookup.operator('nwo.ceiling_geometry', text='Select Boundary Meshes' if entry else 'Edit Selected Boundary',
                        icon='RESTRICT_SELECT_OFF').action = 'SELECT'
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


def visible_edit_mesh(context):
    ob = context.object
    _, _, entry = chosen(context.scene)
    if (ob and ob.type == 'MESH' and ob.visible_get() and entry and entry.collection
            and ob.name in entry.collection.objects):
        return ob
    return None


def draw_overlay(context, *, xray):
    global _outline_owner
    ob = visible_edit_mesh(context)
    if ob is None:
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
    global _outline_owner, _status, _last_cursor
    if _job is not None:
        _job.cancelled.set()
    _outline_owner, _status, _last_cursor = None, '', None
    _outline.clear()


classes = (NWO_CeilingDesignChoice, NWO_CeilingGeometryDraft, NWO_OT_CeilingGeometry, NWO_OT_CeilingFromFaces,
           NWO_OT_InspectSlipSurface)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_ceiling_geometry = bpy.props.CollectionProperty(type=NWO_CeilingGeometryDraft)
    bpy.types.Object.nwo_ceiling_name = bpy.props.StringProperty(name='Boundary Name')
    bpy.app.handlers.depsgraph_update_post.append(invalidate_overlay)
    bpy.app.handlers.load_pre.append(close_before_loading)


def unregister():
    global _executor, _job, _last_cursor
    _last_cursor = None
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
