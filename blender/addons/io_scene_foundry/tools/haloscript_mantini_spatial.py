"""Mantini origin profiles and an interactive screenshot picker in the 3D View."""
from pathlib import Path
from dataclasses import dataclass
import json
import uuid

import bpy

from . import mantini_help

from ..mantini import mantini_spatial as spatial
from ..game import remote_camera, remote_quick
from .. import utils

_captures = {}
_active = set()
_tag_items = []


def props(context): return context.window_manager.nwo_mantini.spatial


def scope(context):
    from . import haloscript_mantini as ui
    project = ui._project()
    return str(Path(project.project_path).resolve()), spatial.scenario_key(props(context).scenario)


def sync(context):
    p = props(context)
    project, scenario = scope(context)
    key = json.dumps((project.casefold(), scenario))
    if p.scope != key:
        value = spatial.profiles(project).get(scenario, (0, 0))
        p.offset = value
        p.scope = key
        p.capture_id = ''
        p.camera = ''
        p.calibration_id = ''
        p.status = ''
        for anchor in p.anchors: anchor.placed = False
        refresh_profiles(context, project, scenario)
    while len(p.anchors) < 4:
        p.anchors.add().name = 'ABCD'[len(p.anchors)-1]
    return project, scenario


def offset(context):
    sync(context)
    return spatial.xy(tuple(props(context).offset))


def refresh_profiles(context, project=None, scenario=None):
    if project is None: project, scenario = scope(context)
    p = props(context)
    selected = p.saved[p.saved_index].identifier if 0 <= p.saved_index < len(p.saved) else ''
    p.saved.clear()
    for identifier, name in spatial.list_calibrations(project, scenario):
        item = p.saved.add()
        item.name, item.identifier = name, identifier
    p.saved_index = next((i for i, item in enumerate(p.saved) if item.identifier == (p.calibration_id or selected)), 0)


class NWO_MantiniCalibration(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty()
    identifier: bpy.props.StringProperty()


class NWO_MantiniAnchor(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty()
    screen: bpy.props.FloatVectorProperty(description='Normalized screenshot position, measured from the top-left', name='Image UV', size=2, min=0, max=1)
    world: bpy.props.FloatVectorProperty(description='Absolute game XY for this calibration anchor on the shared World Z plane; spread the four anchors across the usable surface', name='World XY', size=2)
    placed: bpy.props.BoolProperty(default=False)


class NWO_MantiniSpatial(bpy.types.PropertyGroup):
    show: bpy.props.BoolProperty(description='Expand map origins, screenshot calibration and point picking', name='Origin & Screenshot Points')
    scenario: bpy.props.StringProperty(name='Origin Scenario', description='Map profile used for this setup; save its origin before switching profiles')
    offset: bpy.props.FloatVectorProperty(name='Map Origin XY', size=2, description='Added to manual runtime points and squad starts, in game units')
    scope: bpy.props.StringProperty(options={'SKIP_SAVE'})
    image_path: bpy.props.StringProperty(description='Screenshot used for point picking. Use Load Screenshot to decode a different image and reset its calibration', name='Screenshot', subtype='FILE_PATH', options={'SKIP_SAVE'})
    image_name: bpy.props.StringProperty(options={'SKIP_SAVE'})
    capture_id: bpy.props.StringProperty(options={'SKIP_SAVE'})
    anchors: bpy.props.CollectionProperty(type=NWO_MantiniAnchor, options={'SKIP_SAVE'})
    anchor_index: bpy.props.IntProperty(description='Selected one of four calibration anchors. Set its world XY, then mark the matching location in the screenshot', name='Anchor', min=0, max=3)
    screen: bpy.props.FloatVectorProperty(name='Screen XY', size=2, min=0, max=1, options={'SKIP_SAVE'})
    status: bpy.props.StringProperty(options={'SKIP_SAVE'})
    saved: bpy.props.CollectionProperty(type=NWO_MantiniCalibration, options={'SKIP_SAVE'})
    saved_index: bpy.props.IntProperty(min=0, options={'SKIP_SAVE'})
    calibration_id: bpy.props.StringProperty(options={'SKIP_SAVE'})
    calibration_name: bpy.props.StringProperty(description='Name for the saved screenshot and calibration profile', name='Calibration Name', default='Map view')
    camera: bpy.props.StringProperty(description='Camera mode to apply in TagTest. Follow Character uses the first User Squad actor; Other Camera is readback only', options={'SKIP_SAVE'})
    image_hash: bpy.props.StringProperty(options={'SKIP_SAVE'})
    pick_mode: bpy.props.EnumProperty(description='How screenshot clicks become game positions. Four Anchors uses a calibrated level plane; other modes require Capture + Camera', name='Screenshot Placement', items=(
        ('CALIBRATED', 'Four Anchors', 'Use four known XY coordinates on a level surface'),
        ('ENGINE', 'Game Collision', 'Pick the loaded TagTest map directly without imported Blender geometry'),
        ('SURFACE', 'Blender Geometry', 'Cast the recorded game camera ray against visible Blender meshes'),
        ('HEIGHT', 'Height Plane', 'Intersect the recorded game camera ray with an absolute game Z plane')))
    height: bpy.props.FloatProperty(name='World Z', min=-100000, max=100000,
        description='Absolute game height of the level surface or height plane')
    pick_collection: bpy.props.PointerProperty(name='Geometry', type=bpy.types.Collection,
        description='Limit surface picking to this collection; empty uses visible meshes')
    viewport_mode: bpy.props.EnumProperty(description='How viewport clicks become game positions. Game Collision uses live TagTest; Blender Geometry needs aligned visible meshes; Height Plane uses World Z', name='Viewport Placement', items=(
        ('ENGINE', 'Game Collision', 'Pick the loaded TagTest map directly without imported Blender geometry'),
        ('SURFACE', 'Blender Geometry', 'Pick visible meshes in the 3D View'),
        ('HEIGHT', 'Height Plane', 'Pick the absolute game height plane in the 3D View')))
    ray_distance: bpy.props.FloatProperty(name='Ray Distance', default=1000, min=.1, max=10000,
        description='Maximum engine collision distance in game units')


def load_image(context, path):
    if _active: raise ValueError('Finish the open screenshot picker before replacing its image')
    sync(context)
    fingerprint = spatial.image_digest(path)
    image = bpy.data.images.load(str(Path(path).resolve()), check_existing=False)
    if not all(image.size):
        bpy.data.images.remove(image)
        raise ValueError('Blender could not decode this screenshot')
    p = props(context)
    previous = bpy.data.images.get(p.image_name)
    image.name = 'Mantini Screenshot'
    image['foundry_mantini_capture'] = True
    p.image_name, p.image_path, p.capture_id = image.name, str(Path(path).resolve()), uuid.uuid4().hex
    p.image_hash, p.camera, p.calibration_id = fingerprint, '', ''
    p.pick_mode, p.height = 'CALIBRATED', 0
    for anchor in p.anchors: anchor.placed = False
    if previous is not None and previous.get('foundry_mantini_capture') and not previous.users:
        bpy.data.images.remove(previous)
    p.status = 'Screenshot ready. Calibration was reset for this image.'


def busy(pid):
    return pid in _captures or any(getattr(getattr(picker, 'session', None), 'pid', None) == pid for picker in _active)


@dataclass
class Capture:
    session: object
    future: object
    key: tuple
    connections: int
    stage: str = 'IMAGE'
    image_id: str = ''
    camera: tuple = ()
    path: object = None


def tick(context, selected):
    redraw = bool(_captures)
    for pid, capture in tuple(_captures.items()):
        session, future, key, connections = capture.session, capture.future, capture.key, capture.connections
        if not future.done(): continue
        try:
            if (selected is not session or scope(context) != key or session.info().connections != connections
                    or props(context).capture_id != capture.image_id):
                _captures.pop(pid)
                continue
            result = future.result()
            if capture.stage == 'BEFORE':
                capture.camera = remote_camera.camera_values(result)
                capture.stage, capture.future = 'IMAGE', remote_quick.screenshot(session)
                continue
            if capture.stage == 'IMAGE' and capture.camera:
                capture.path = result
                capture.stage, capture.future = 'AFTER', remote_camera.read(session)
                continue
            path = capture.path if capture.stage == 'AFTER' else result
            load_image(context, path)
            if capture.stage == 'AFTER':
                after = remote_camera.camera_values(result)
                if max(abs(a-b) for a, b in zip(after, capture.camera)) > 1e-5:
                    props(context).status = 'Screenshot loaded without a camera: the camera moved during capture. Hold the view still and capture again.'
                else:
                    props(context).camera = json.dumps(capture.camera)
                    from ..mantini import mantini_spatial_native as native
                    try: native.require(session); mode = 'ENGINE'
                    except ValueError: mode = 'SURFACE'
                    props(context).pick_mode = mode
                    props(context).status = 'Screenshot and camera recorded. Choose Game Collision, Blender Geometry or a height plane.'
            _captures.pop(pid)
        except Exception as exc:
            _captures.pop(pid)
            if selected is session:
                if capture.stage == 'AFTER' and capture.path:
                    try: load_image(context, capture.path)
                    except Exception: pass
                props(context).status = str(exc)
    return redraw


def clear():
    for capture in _captures.values(): capture.future.cancel()
    _captures.clear()
    for picker in tuple(_active): picker.finish()


class NWO_OT_MantiniSpatialAction(bpy.types.Operator):
    bl_idname = 'nwo.mantini_spatial_action'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Mantini Map Coordinates'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=[(a, a.title(), '') for a in (
        'SAVE', 'LOAD', 'ZERO', 'CAPTURE', 'CAPTURE_3D', 'ANCHOR_POINT', 'SAVE_CALIBRATION', 'COPY_CALIBRATION', 'LOAD_CALIBRATION', 'REFRESH_CALIBRATIONS')])

    def execute(self, context):
        try:
            project, scenario = sync(context)
            p = props(context)
            if self.action == 'SAVE':
                spatial.save_origin(project, scenario, tuple(p.offset))
                p.status = 'Map origin saved.'
            elif self.action == 'LOAD':
                p.offset = spatial.profiles(project).get(scenario, (0, 0))
                p.status = 'Map origin loaded.'
            elif self.action == 'ZERO': p.offset = (0, 0)
            elif self.action == 'REFRESH_CALIBRATIONS': refresh_profiles(context)
            elif self.action in {'SAVE_CALIBRATION', 'COPY_CALIBRATION'}:
                if _active: raise ValueError('Finish picking before saving calibration')
                image = bpy.data.images.get(p.image_name)
                if not p.capture_id or image is None: raise ValueError('Capture or load a screenshot first')
                if image.is_dirty or spatial.image_digest(p.image_path) != p.image_hash:
                    raise ValueError('The screenshot has changed; load it again and recalibrate')
                p.calibration_id = spatial.save_calibration(project, scenario, p.calibration_name, p.image_path, tuple(image.size),
                    [dict(screen=list(a.screen), world=list(a.world), placed=a.placed) for a in p.anchors],
                    camera=json.loads(p.camera) if p.camera else None, height=p.height, mode=p.pick_mode,
                    distance=p.ray_distance,
                    identifier=p.calibration_id if self.action == 'SAVE_CALIBRATION' else '')
                refresh_profiles(context)
                p.status = 'Calibration and screenshot saved in the project Mantini folder.'
            elif self.action == 'LOAD_CALIBRATION':
                if not 0 <= p.saved_index < len(p.saved): raise ValueError('Select a saved calibration')
                identifier = p.saved[p.saved_index].identifier
                data, path = spatial.read_calibration(project, identifier, scenario)
                load_image(context, path)
                image = bpy.data.images.get(p.image_name)
                if list(image.size) != data['size']: raise ValueError('Saved screenshot dimensions no longer match')
                for anchor, values in zip(p.anchors, data['anchors']):
                    anchor.screen, anchor.world, anchor.placed = values['screen'], values['world'], values['placed']
                p.calibration_id, p.calibration_name = identifier, data['name']
                p.camera = json.dumps(data['camera']) if data['camera'] is not None else ''
                p.height, p.pick_mode = data['height'], data['mode']
                p.ray_distance = data.get('distance', 1000)
                p.status = 'Saved screenshot calibration loaded.'
            elif self.action == 'ANCHOR_POINT':
                main = context.window_manager.nwo_mantini
                if not 0 <= main.point_index < len(main.task_points): raise ValueError('Select a Task Point first')
                point = main.task_points[main.point_index]
                if point.from_camera: raise ValueError('Camera points have no captured coordinates until runtime')
                if not point.ready: raise ValueError('Position and confirm the Task Point before using it as a calibration anchor')
                if any(a.placed for i, a in enumerate(p.anchors) if i != p.anchor_index) and abs(p.height-point.z) > .001:
                    raise ValueError('Calibration anchors must share the same world Z height')
                delta = (0, 0) if point.use_scenario else p.offset
                p.anchors[p.anchor_index].world = (point.x + delta[0], point.y + delta[1])
                p.height = point.z
            else:
                from . import haloscript_mantini as ui, haloscript
                session = ui._session(context)
                if haloscript._busy(session.pid): raise ValueError('Wait for the current operation before capturing')
                if _active: raise ValueError('Finish picking before capturing another screenshot')
                is_3d = self.action == 'CAPTURE_3D'
                future = remote_camera.read(session) if is_3d else remote_quick.screenshot(session)
                _captures[session.pid] = Capture(session, future, (project, scenario), session.info().connections,
                                                'BEFORE' if is_3d else 'IMAGE', p.capture_id)
                p.status = 'Waiting for the screenshot…'
        except Exception as exc:
            props(context).status = str(exc)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniSpatialFile(bpy.types.Operator):
    bl_idname = 'nwo.mantini_spatial_file'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Choose Mantini Screenshot or Scenario'
    bl_options = {'INTERNAL'}
    scenario: bpy.props.BoolProperty()
    filepath: bpy.props.StringProperty(description='File to load or save for this operation', subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(options={'HIDDEN'})
    project: bpy.props.StringProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        self.project, _ = scope(context)
        self.filter_glob = '*.scenario' if self.scenario else '*.tif;*.tiff;*.png;*.jpg;*.jpeg;*.bmp'
        self.filepath = str(Path(self.project) / ('tags' if self.scenario else 'screenshots')) + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            if self.project and self.project != scope(context)[0]: raise ValueError('Project changed; reopen the picker')
            if self.scenario:
                from ..mantini.remote_mantini import tag_path
                props(context).scenario = tag_path(Path(scope(context)[0]) / 'tags', self.filepath, 'scenario')
                sync(context)
            else: load_image(context, self.filepath)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniOriginSearch(bpy.types.Operator):
    bl_idname = 'nwo.mantini_origin_search'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Search Origin Scenarios'
    bl_property = 'scenario'
    bl_options = {'INTERNAL'}
    project: bpy.props.StringProperty(options={'HIDDEN'})
    scenario: bpy.props.EnumProperty(items=lambda self, context: _tag_items)

    def invoke(self, context, event):
        global _tag_items
        from .get_tag_list import walk_tags_dir
        self.project, _ = scope(context)
        _tag_items = [(p, p, '') for p in walk_tags_dir(str(Path(self.project) / 'tags'), ('.scenario',))]
        context.window_manager.invoke_search_popup(self)
        return {'FINISHED'}

    def execute(self, context):
        if self.project != scope(context)[0]:
            self.report({'ERROR'}, 'Project changed; reopen the search')
            return {'CANCELLED'}
        props(context).scenario = self.scenario
        sync(context)
        return {'FINISHED'}


def target_row(context, target):
    main = context.window_manager.nwo_mantini
    if target == 'PERFORMANCE':
        from . import haloscript_performances as editor
        editor.document(context)
        p = editor.props(context)
        if json.loads(p.path)[-1] != 'points': raise ValueError('Select a scenario point in Performances first')
        row = next((f for f in p.fields if f.name.casefold() == 'position' and f.kind == 'VECTOR' and f.components == 3), None)
        if row is None: raise ValueError('Select a scenario point with a position')
        return row
    if target in {'ORIGIN', 'DESTINATION'}: return getattr(main, target.lower())
    rows, index = (main.task_points, main.point_index) if target == 'TASK' else (main.squads, main.squad_index)
    if not 0 <= index < len(rows): raise ValueError('Select a point or squad first')
    row = rows[index]
    if target == 'TASK' and row.use_scenario: raise ValueError('An authored map point is edited in Performances; select a manual Task Point')
    return row


def target_identity(context, target):
    row = target_row(context, target)
    if target == 'PERFORMANCE':
        from . import haloscript_performances as editor
        doc = editor.document(context)
        return row.as_pointer(), doc.key, doc.revision, row.path, row.index, tuple(row.vector)
    return row.as_pointer(), tuple(getattr(row, k, None) for k in ('name', 'x', 'y', 'z', 'yaw', 'pitch', 'roll', 'from_camera', 'use_scenario', 'use_xyz', 'space', 'object_name', 'marker', 'actor_index', 'follow'))


def relative_point(context, target):
    if target in {'SCREEN', 'ANCHOR', 'PERFORMANCE'}: return None
    row = target_row(context, target)
    if row.space == 'WORLD': return None
    from ..mantini.remote_mantini import Point
    point = Point(space=row.space, object_name=row.object_name, marker=row.marker, actor_index=row.actor_index, follow=row.follow)
    point.validate()
    return point


def set_target(context, target, world, origin_offset, *, local=None):
    world = spatial.xyz(world)
    row = target_row(context, target)
    if target == 'PERFORMANCE':
        from . import haloscript_performances as editor
        editor.document(context).set(json.loads(row.path), row.index, row.name, 'VECTOR', world)
        editor.refresh(context)
        return 'Scenario point positioned in the draft. Save Scenario and reload the game map to use it.'
    if row.space != 'WORLD':
        if local is None: raise ValueError('Capture the live reference frame before applying a relative pick')
        value = spatial.xyz(local)
    else: value = spatial.xyz((world[0]-origin_offset[0], world[1]-origin_offset[1], world[2]))
    row.x, row.y, row.z = value
    row.from_camera = False
    row.use_xyz = True
    if target == 'TASK': row.ready = True
    return ('Relative XYZ selected from the live reference frame.' if local is not None else 'Exact XYZ selected.') + ' Create / Respawn or Run Tasks to use this position.'


def engine_begin(picker, context):
    from ..mantini import mantini_spatial_native as native
    from . import haloscript_mantini as ui, haloscript
    session = ui._session(context)
    if haloscript._busy(session.pid): raise ValueError('Wait for the current game operation before picking')
    scenario = scope(context)[1]
    if picker.target == 'PERFORMANCE':
        from . import haloscript_performances as editor
        scenario = editor.document(context).scenario
    picker.engine_map = native.map_snapshot(session, scenario)
    picker.session, picker.connections = session, session.info().connections
    picker.distance = props(context).ray_distance
    picker.pending = None
    picker.relative_value = None
    picker.window_manager = context.window_manager
    picker.timer = context.window_manager.event_timer_add(.1, window=context.window)


def engine_validate(picker, context):
    from . import haloscript
    if (haloscript._selected(context) is not picker.session or picker.session.info().state != 'connected'
            or picker.session.info().connections != picker.connections):
        raise ValueError('Game connection changed; reopen the picker')


def engine_query(picker, context, ray):
    from ..mantini import mantini_spatial_native as native
    engine_validate(picker, context)
    if picker.relative_point is not None:
        from ..mantini import mantini_references as references
        picker.pending = references.pick(picker.session, picker.relative_point, ray=ray, distance=picker.distance, expected=picker.engine_map)
    else: picker.pending = native.collision(picker.session, *ray, distance=picker.distance, expected=picker.engine_map)
    picker.message = 'Picking collision in the loaded game map…'


def relative_query(picker, context, world):
    from ..mantini import mantini_references as references
    engine_validate(picker, context)
    picker.pending = references.pick(picker.session, picker.relative_point, world=world, expected=picker.engine_map)
    picker.message = 'Converting the selected point into the live reference frame…'


def engine_result(picker, context):
    engine_validate(picker, context)
    if picker.pending is None or not picker.pending.done(): return False, None
    future, picker.pending = picker.pending, None
    point = future.result()
    from ..mantini.mantini_references import Pick
    picker.relative_value = point.local if isinstance(point, Pick) else None
    if isinstance(point, Pick): point = point.world
    # A result may have sat in the UI queue across a map reload.
    from ..mantini import mantini_spatial_native as native
    if native.map_snapshot(picker.session) != picker.engine_map: raise ValueError('The game map changed; reopen the picker')
    return True, point


def engine_finish(picker):
    pending = getattr(picker, 'pending', None)
    if pending is not None: pending.cancel()
    if getattr(picker, 'timer', None) is not None:
        picker.window_manager.event_timer_remove(picker.timer)
        picker.timer = None


class Geometry:
    """Snapshot evaluated visible meshes, including instances, in game coordinates."""
    def __init__(self, context):
        from mathutils.bvhtree import BVHTree
        depsgraph = context.evaluated_depsgraph_get()
        collection = props(context).pick_collection
        allowed = {o.as_pointer() for o in collection.all_objects} if collection else None
        self.rows, trees = [], {}
        for instance in depsgraph.object_instances:
            obj = instance.object
            if obj.type != 'MESH': continue
            original = obj.original
            visible = instance.parent.original if instance.is_instance and instance.parent else original
            if not visible.visible_get(view_layer=context.view_layer): continue
            if allowed is not None and original.as_pointer() not in allowed: continue
            key = obj.as_pointer()
            if key not in trees: trees[key] = BVHTree.FromObject(obj, depsgraph)
            matrix = utils.halo_transform_matrix(instance.matrix_world)
            try: inverse = matrix.inverted()
            except ValueError: continue  # Zero-scale objects cannot be picked.
            self.rows.append((trees[key], matrix, inverse))
        if not self.rows: raise ValueError('Import matching map geometry or choose a visible mesh collection first')

    def hit(self, origin, direction):
        from mathutils import Vector
        origin, direction = Vector(origin), Vector(direction).normalized()
        result, nearest = None, 100000
        for tree, matrix, inverse in self.rows:
            local_direction = (inverse.to_3x3() @ direction).normalized()
            location, _, _, _ = tree.ray_cast(inverse @ origin, local_direction)
            if location is None: continue
            position = matrix @ location
            distance = (position-origin).dot(direction)
            if 0 <= distance <= nearest: result, nearest = position, distance
        if result is None: raise ValueError('No visible Blender surface at this point')
        return spatial.xyz(tuple(result))


TARGETS = [(k, label, '') for k, label in (
    ('SCREEN', 'Screen Coordinates'), ('ANCHOR', 'Calibration Anchor'), ('ORIGIN', 'Start Point'),
    ('DESTINATION', 'Destination'), ('TASK', 'Task Point'), ('SQUAD', 'Squad Start'), ('PERFORMANCE', 'Scenario Point'))]


class NWO_OT_MantiniScreenshotPick(bpy.types.Operator):
    bl_idname = 'nwo.mantini_screenshot_pick'
    bl_label = 'Pick Point in Screenshot'
    bl_description = 'Click or drag in the screenshot, Enter to accept, Esc to cancel'
    bl_options = {'INTERNAL'}
    target: bpy.props.EnumProperty(items=TARGETS)

    def invoke(self, context, event):
        try:
            if context.area is None or context.area.type != 'VIEW_3D': raise ValueError('Open the picker from a 3D View')
            from . import haloscript_mantini_live
            if haloscript_mantini_live._pad is not None: raise ValueError('Close the blend pad first')
            if _active: raise ValueError('Finish the open screenshot picker first')
            sync(context)
            p = props(context)
            image = bpy.data.images.get(p.image_name)
            if not p.capture_id or image is None or str(Path(image.filepath).resolve()) != p.image_path:
                raise ValueError('Capture or load a screenshot first')
            if image.is_dirty or spatial.image_digest(p.image_path) != p.image_hash:
                raise ValueError('Screenshot changed; load it again and recalibrate')
            self.key, self.capture = scope(context), p.capture_id
            self.anchor = p.anchor_index
            self.screen = tuple(p.screen)
            self.chosen, self.dragging, self.message = False, False, ''
            self.mapping = tuple((tuple(a.screen), tuple(a.world), a.placed) for a in p.anchors)
            self.mode, self.height, self.camera = p.pick_mode, p.height, p.camera
            self.geometry = None
            self.relative_value = None
            self.relative_point = relative_point(context, self.target)
            if self.target not in {'SCREEN', 'ANCHOR'}:
                if self.mode == 'CALIBRATED':
                    if not all(a.placed for a in p.anchors): raise ValueError('Pick all four calibration anchors first')
                    spatial.calibration([a[0] for a in self.mapping], [a[1] for a in self.mapping])
                elif not self.camera: raise ValueError('Use Capture + Camera for 3D screenshot placement')
                if self.mode == 'SURFACE': self.geometry = Geometry(context)
                if self.mode == 'ENGINE' or self.relative_point is not None: engine_begin(self, context)
                self.identity = target_identity(context, self.target)
                if self.target == 'PERFORMANCE':
                    from . import haloscript_performances as editor
                    if spatial.scenario_key(editor.document(context).scenario) != self.key[1]:
                        raise ValueError('Load a screenshot profile for the scenario being edited')
            self.offset = tuple(p.offset)
            self.area = context.area
            self.region = next(r for r in self.area.regions if r.type == 'WINDOW')
            self.image = image
            import gpu
            self.texture = gpu.texture.from_image(image)
            self.shader = gpu.shader.from_builtin('IMAGE')
            self.color_shader = gpu.shader.from_builtin('UNIFORM_COLOR')
            self.handler = bpy.types.SpaceView3D.draw_handler_add(self.draw_overlay, (), 'WINDOW', 'POST_PIXEL')
            _active.add(self)
            context.window_manager.modal_handler_add(self)
            self.area.tag_redraw()
            return {'RUNNING_MODAL'}
        except Exception as exc:
            self.finish()
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def finish(self):
        engine_finish(self)
        if getattr(self, 'handler', None) is not None:
            bpy.types.SpaceView3D.draw_handler_remove(self.handler, 'WINDOW')
            self.handler = None
        _active.discard(self)
        self.texture = None
        self.geometry = None
        try: self.area.tag_redraw()
        except (ReferenceError, AttributeError): pass

    def cancel(self, context): self.finish()

    def modal(self, context, event):
        try:
            p = props(context)
            if self not in _active: return {'CANCELLED'}
            if scope(context) != self.key or p.capture_id != self.capture or context.area != self.area:
                self.finish()
                return {'CANCELLED'}
            if event.type in {'ESC', 'RIGHTMOUSE'} and event.value == 'PRESS':
                self.finish()
                return {'CANCELLED'}
            if event.type == 'TIMER' and (self.mode == 'ENGINE' or self.relative_point is not None) and self.target not in {'SCREEN', 'ANCHOR'}:
                done, point = engine_result(self, context)
                if done:
                    if point is None: self.message = 'No game collision along this ray. Pick another point or increase Ray Distance.'
                    elif tuple(self.screen) != self.query_screen: self.message = 'Screen point changed; press Enter to pick the new location.'
                    else:
                        self.check_target(context)
                        p.status = set_target(context, self.target, point, self.offset, local=self.relative_value)
                        p.screen = self.screen
                        self.finish()
                        return {'FINISHED'}
                    self.area.tag_redraw()
                return {'RUNNING_MODAL'}
            if event.type == 'LEFTMOUSE': self.dragging = event.value == 'PRESS'
            if event.type == 'LEFTMOUSE' or event.type == 'MOUSEMOVE' and self.dragging:
                rect = spatial.image_rect(self.region.width, self.region.height, *self.image.size)
                point = spatial.screen_point(rect, event.mouse_x-self.region.x, event.mouse_y-self.region.y)
                if point is not None: self.screen, self.chosen, self.message = point, True, ''
                self.area.tag_redraw()
            if event.type in {'RET', 'NUMPAD_ENTER'} and event.value == 'PRESS':
                if not self.chosen:
                    self.message = 'Click a point in the image first.'
                else:
                    if self.target == 'ANCHOR': p.anchors[self.anchor].screen, p.anchors[self.anchor].placed = self.screen, True
                    elif self.target != 'SCREEN':
                        self.check_target(context)
                        if self.mode == 'ENGINE':
                            if self.pending is None:
                                self.query_screen = tuple(self.screen)
                                engine_query(self, context, spatial.camera_ray(json.loads(self.camera), tuple(self.image.size), self.screen))
                            self.area.tag_redraw()
                            return {'RUNNING_MODAL'}
                        try: world = self.world_point()
                        except ValueError as exc:
                            self.message = str(exc)
                            self.area.tag_redraw()
                            return {'RUNNING_MODAL'}
                        if self.relative_point is not None:
                            if self.pending is None:
                                self.query_screen = tuple(self.screen)
                                relative_query(self, context, world)
                            self.area.tag_redraw()
                            return {'RUNNING_MODAL'}
                        p.status = set_target(context, self.target, world, self.offset)
                    p.screen = self.screen
                    if self.target in {'SCREEN', 'ANCHOR'}: p.status = 'Screenshot point selected.'
                    self.finish()
                    return {'FINISHED'}
                self.area.tag_redraw()
            return {'RUNNING_MODAL'}
        except Exception as exc:
            self.finish()
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def world_point(self):
        if self.mode == 'ENGINE': raise ValueError('Press Enter to pick collision in the loaded game map')
        if self.mode == 'CALIBRATED':
            return (*spatial.project_point([a[0] for a in self.mapping], [a[1] for a in self.mapping], self.screen), self.height)
        ray = spatial.camera_ray(json.loads(self.camera), tuple(self.image.size), self.screen)
        return self.geometry.hit(*ray) if self.mode == 'SURFACE' else spatial.plane_hit(*ray, self.height)

    def check_target(self, context):
        p = props(context)
        if target_identity(context, self.target) != self.identity or tuple(p.offset) != self.offset:
            raise ValueError('Point or origin changed; reopen the picker')
        if (tuple((tuple(a.screen), tuple(a.world), a.placed) for a in p.anchors) != self.mapping
                or (p.pick_mode, p.height, p.camera) != (self.mode, self.height, self.camera)):
            raise ValueError('Calibration changed; reopen the picker')

    def draw_overlay(self):
        if bpy.context.area != self.area or self not in _active: return
        import blf
        import gpu
        from gpu_extras.batch import batch_for_shader
        w, h = self.region.width, self.region.height
        x, y, iw, ih = spatial.image_rect(w, h, *self.image.size)
        gpu.state.blend_set('ALPHA')
        try:
            self.color_shader.bind()
            self.color_shader.uniform_float('color', (0.025, 0.025, 0.025, 0.98))
            batch_for_shader(self.color_shader, 'TRI_FAN', {'pos': [(0,0,0),(w,0,0),(w,h,0),(0,h,0)]}).draw(self.color_shader)
            self.shader.bind()
            self.shader.uniform_sampler('image', self.texture)
            batch_for_shader(self.shader, 'TRI_FAN', {'pos': [(x,y),(x+iw,y),(x+iw,y+ih),(x,y+ih)],
                'texCoord': [(0,0),(1,0),(1,1),(0,1)]}).draw(self.shader)
            def label(px, py, text, color=(1,1,1,1)):
                blf.position(0, px, py, 0); blf.size(0, 14); blf.color(0, *color); blf.draw(0, text)
            def cross(point, name, color):
                px, py = x+point[0]*iw, y+(1-point[1])*ih
                self.color_shader.bind(); self.color_shader.uniform_float('color', color)
                batch_for_shader(self.color_shader, 'LINES', {'pos': [(px-8,py,0),(px+8,py,0),(px,py-8,0),(px,py+8,0)]}).draw(self.color_shader)
                label(px+10, py+7, name, color)
            for index, (point, _, placed) in enumerate(self.mapping):
                if placed: cross(point, 'ABCD'[index], (0.3,1,0.4,1))
            if self.chosen: cross(self.screen, '+', (1,0.7,0.1,1))
            title = 'Anchor ' + 'ABCD'[self.anchor] if self.target == 'ANCHOR' else self.target.title()
            label(24, h-28, f'Mantini — {title} — click/drag, Enter to accept, Esc to cancel')
            label(24, 34, f'Screen X {self.screen[0]:.5f}   Y {self.screen[1]:.5f}   (top-left origin)')
            if self.message: label(24, 12, self.message, (1,0.55,0.3,1))
            elif self.chosen and self.target not in {'SCREEN', 'ANCHOR'}:
                try:
                    world = self.world_point()
                    label(24, 12, 'World XYZ: ' + '  '.join(f'{v:.4f}' for v in world))
                except ValueError as exc: label(24, 12, str(exc), (1,.55,.3,1))
        finally: gpu.state.blend_set('NONE')


class NWO_OT_MantiniViewportPick(bpy.types.Operator):
    bl_idname = 'nwo.mantini_viewport_pick'
    bl_label = 'Pick 3D Point in Viewport'
    bl_description = 'Click a surface in the 3D View; middle mouse and wheel navigate, Esc cancels'
    bl_options = {'INTERNAL'}
    target: bpy.props.EnumProperty(items=TARGETS[2:])

    def invoke(self, context, event):
        try:
            from . import haloscript_mantini_live
            if context.area is None or context.area.type != 'VIEW_3D': raise ValueError('Pick from a 3D View')
            if _active or haloscript_mantini_live._pad is not None: raise ValueError('Close the open Mantini picker first')
            self.key = sync(context)
            p = props(context)
            self.identity = target_identity(context, self.target)
            self.offset, self.mode, self.height = tuple(p.offset), p.viewport_mode, p.height
            self.geometry = Geometry(context) if self.mode == 'SURFACE' else None
            self.relative_value = None
            self.relative_point = relative_point(context, self.target)
            if self.mode == 'ENGINE' or self.relative_point is not None: engine_begin(self, context)
            self.area = context.area
            self.region = next(r for r in self.area.regions if r.type == 'WINDOW')
            self.view = self.area.spaces.active.region_3d
            self.message = ('Click to pick the loaded game map. Middle mouse / wheel navigate; Esc cancels.' if self.mode == 'ENGINE'
                            else 'Move over a surface and click to place. Middle mouse / wheel navigate; Esc cancels.')
            self.position = None
            self.handler = bpy.types.SpaceView3D.draw_handler_add(self.draw_overlay, (), 'WINDOW', 'POST_PIXEL')
            _active.add(self)
            context.window_manager.modal_handler_add(self)
            self.area.tag_redraw()
            return {'RUNNING_MODAL'}
        except Exception as exc:
            self.finish()
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def finish(self):
        engine_finish(self)
        if getattr(self, 'handler', None) is not None:
            bpy.types.SpaceView3D.draw_handler_remove(self.handler, 'WINDOW')
            self.handler = None
        self.geometry = None
        _active.discard(self)
        try: self.area.tag_redraw()
        except (ReferenceError, AttributeError): pass

    def cancel(self, context): self.finish()

    def ray(self, event):
        from bpy_extras import view3d_utils
        from mathutils import Matrix
        xy = event.mouse_x-self.region.x, event.mouse_y-self.region.y
        if not 0 <= xy[0] < self.region.width or not 0 <= xy[1] < self.region.height:
            raise ValueError('Move into the 3D View to pick')
        conversion = utils.halo_transform_matrix(Matrix.Identity(4)).to_3x3()
        # Keep an orthographic ray centered around the view, within the engine's
        # bounded query length instead of starting at Blender's distant clip plane.
        clamp = self.distance*.5/conversion.col[0].length if self.mode == 'ENGINE' else 100000
        origin = view3d_utils.region_2d_to_origin_3d(self.region, self.view, xy, clamp=clamp)
        direction = view3d_utils.region_2d_to_vector_3d(self.region, self.view, xy)
        # The same Foundry scale/forward-axis conversion used for imported geometry.
        origin = utils.halo_transform_matrix(Matrix.Translation(origin)).translation
        direction = conversion @ direction
        direction.normalize()
        return origin, direction

    def point(self, event):
        origin, direction = self.ray(event)
        if self.mode == 'HEIGHT': return spatial.plane_hit(origin, direction, self.height)
        return self.geometry.hit(origin, direction)

    def modal(self, context, event):
        try:
            if self not in _active: return {'CANCELLED'}
            if context.area != self.area or scope(context) != self.key:
                self.finish(); return {'CANCELLED'}
            if event.type in {'ESC', 'RIGHTMOUSE'} and event.value == 'PRESS':
                self.finish(); return {'CANCELLED'}
            if self.mode == 'ENGINE' or self.relative_point is not None:
                if event.type == 'TIMER':
                    done, point = engine_result(self, context)
                    if done:
                        if point is None: self.message = 'No game collision along this ray. Pick another point or increase Ray Distance.'
                        else:
                            self.accept(context, point, converted=True)
                            return {'FINISHED'}
                        self.area.tag_redraw()
                    return {'RUNNING_MODAL'}
            if self.mode == 'ENGINE':
                if event.type == 'LEFTMOUSE' and event.value == 'PRESS':
                    if self.pending is None:
                        try: ray = self.ray(event)
                        except ValueError as exc: self.message = str(exc)
                        else: engine_query(self, context, ray)
                    self.area.tag_redraw()
                    return {'RUNNING_MODAL'}
                if event.type == 'MOUSEMOVE': return {'PASS_THROUGH'}
            if event.type == 'MOUSEMOVE' or event.type == 'LEFTMOUSE' and event.value == 'PRESS':
                try:
                    self.position = self.point(event)
                    self.message = 'World XYZ: ' + '  '.join(f'{v:.4f}' for v in self.position) + ' — click to place'
                except ValueError as exc:
                    self.position, self.message = None, str(exc)
                self.area.tag_redraw()
                if event.type == 'LEFTMOUSE' and self.position is not None:
                    return {'FINISHED'} if self.accept(context, self.position) else {'RUNNING_MODAL'}
                return {'RUNNING_MODAL'}
            if event.type in {'MIDDLEMOUSE', 'WHEELUPMOUSE', 'WHEELDOWNMOUSE', 'TRACKPADPAN', 'TRACKPADZOOM'}:
                return {'PASS_THROUGH'}
            return {'RUNNING_MODAL'}
        except Exception as exc:
            self.finish()
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def accept(self, context, point, *, converted=False):
        if target_identity(context, self.target) != self.identity or tuple(props(context).offset) != self.offset:
            raise ValueError('Point or origin changed; reopen the picker')
        if self.relative_point is not None and not converted:
            if self.pending is None: relative_query(self, context, point)
            return False
        props(context).status = set_target(context, self.target, point, self.offset, local=getattr(self, 'relative_value', None))
        self.finish()
        return True

    def draw_overlay(self):
        if bpy.context.area != self.area or self not in _active: return
        import blf
        blf.position(0, 24, self.region.height-32, 0)
        blf.size(0, 14); blf.color(0, 1, .8, .3, 1)
        blf.draw(0, 'Mantini — ' + self.message)
        if self.position is not None:
            import gpu
            from gpu_extras.batch import batch_for_shader
            from bpy_extras import view3d_utils
            from mathutils import Matrix
            location = utils.blender_transform_matrix(Matrix.Translation(self.position)).translation
            xy = view3d_utils.location_3d_to_region_2d(self.region, self.view, location)
            if xy is not None:
                x, y = xy
                shader = gpu.shader.from_builtin('UNIFORM_COLOR')
                shader.bind(); shader.uniform_float('color', (1, .8, .3, 1))
                batch_for_shader(shader, 'LINES', {'pos': [(x-8,y),(x+8,y),(x,y-8),(x,y+8)]}).draw(shader)


def pick_button(layout, target, text='Pick from Screenshot'):
    layout.operator('nwo.mantini_screenshot_pick', text=text, icon='EYEDROPPER').target = target


def viewport_button(layout, target, text='Pick in 3D View'):
    layout.operator('nwo.mantini_viewport_pick', text=text, icon='VIEW3D').target = target


def draw(layout, context, connected):
    p = props(context)
    layout.prop(p, 'show', icon='TRIA_DOWN' if p.show else 'TRIA_RIGHT', emboss=False)
    if not p.show: return
    box = layout.box()
    row = box.row(align=True)
    row.prop(p, 'scenario')
    row.operator('nwo.mantini_origin_search', text='', icon='VIEWZOOM')
    row.operator('nwo.mantini_spatial_file', text='', icon='FILE_FOLDER').scenario = True
    box.prop(p, 'offset')
    row = box.row(align=True)
    for action, label in (('SAVE','Save Map Origin'), ('LOAD','Reload'), ('ZERO','Zero')):
        row.operator('nwo.mantini_spatial_action', text=label).action = action
    box.prop(p, 'pick_collection')
    box.prop(p, 'viewport_mode')
    if p.viewport_mode == 'ENGINE' or p.pick_mode == 'ENGINE': box.prop(p, 'ray_distance')
    if p.viewport_mode == 'HEIGHT': box.prop(p, 'height')
    row = box.row(align=True)
    viewport_button(row, 'ORIGIN', 'Start'); viewport_button(row, 'DESTINATION', 'Destination')
    row = box.row(align=True)
    viewport_button(row, 'TASK', 'Task Point'); viewport_button(row, 'SQUAD', 'Squad Start')
    viewport_button(box, 'PERFORMANCE', 'Selected Scenario Point')
    box.label(text='Saved Screenshot Calibrations')
    box.operator('nwo.mantini_spatial_action', text='Refresh Saved Calibrations', icon='FILE_REFRESH').action = 'REFRESH_CALIBRATIONS'
    if p.saved:
        box.template_list('UI_UL_list', 'mantini_calibrations', p, 'saved', p, 'saved_index', rows=3)
        box.operator('nwo.mantini_spatial_action', text='Load Saved Calibration', icon='IMPORT').action = 'LOAD_CALIBRATION'
    row = box.row(align=True)
    capture = row.row(align=True); capture.enabled = connected
    capture.operator('nwo.mantini_spatial_action', text='Capture Screenshot', icon='RENDER_STILL').action = 'CAPTURE'
    row.operator('nwo.mantini_spatial_file', text='Load Image', icon='FILE_FOLDER').scenario = False
    capture = box.row(); capture.enabled = connected
    capture.operator('nwo.mantini_spatial_action', text='Capture + Camera for 3D Picking', icon='CAMERA_DATA').action = 'CAPTURE_3D'
    if p.capture_id:
        box.label(text=Path(p.image_path).name)
        pick_button(box, 'SCREEN', 'Pick Screen Coordinates')
        box.prop(p, 'screen')
        box.prop(p, 'pick_mode')
        if p.pick_mode == 'CALIBRATED':
            box.template_list('UI_UL_list', 'mantini_anchors', p, 'anchors', p, 'anchor_index', rows=4)
            if p.anchors:
                anchor = p.anchors[p.anchor_index]
                box.prop(anchor, 'world', text='Anchor ' + anchor.name + ' World XY')
                box.operator('nwo.mantini_spatial_action', text='Use Selected Task Point XY').action = 'ANCHOR_POINT'
                pick_button(box, 'ANCHOR', 'Pick Anchor ' + anchor.name + (' (Set)' if anchor.placed else ''))
            box.label(text=f'{sum(a.placed for a in p.anchors)}/4 anchors set; pick inside their boundary.')
        elif not p.camera: box.label(text='Capture + Camera is required for this mode.', icon='INFO')
        if p.pick_mode in {'CALIBRATED', 'HEIGHT'}: box.prop(p, 'height')
        row = box.row(align=True)
        pick_button(row, 'ORIGIN', 'Start'); pick_button(row, 'DESTINATION', 'Destination')
        row = box.row(align=True)
        pick_button(row, 'TASK', 'Task Point'); pick_button(row, 'SQUAD', 'Squad Start')
        pick_button(box, 'PERFORMANCE', 'Selected Scenario Point')
        box.prop(p, 'calibration_name')
        row = box.row(align=True)
        row.operator('nwo.mantini_spatial_action', text='Save Calibration', icon='FILE_TICK').action = 'SAVE_CALIBRATION'
        row.operator('nwo.mantini_spatial_action', text='Save New').action = 'COPY_CALIBRATION'
    if p.status:
        import textwrap
        for line in textwrap.wrap(p.status, 52): box.label(text=line)


property_classes = (NWO_MantiniCalibration, NWO_MantiniAnchor, NWO_MantiniSpatial)
operator_classes = (NWO_OT_MantiniSpatialAction, NWO_OT_MantiniSpatialFile, NWO_OT_MantiniOriginSearch, NWO_OT_MantiniScreenshotPick, NWO_OT_MantiniViewportPick)
