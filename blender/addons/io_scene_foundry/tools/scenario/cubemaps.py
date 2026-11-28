"""Cubemap marker import, export and Reach Set Dressing authoring."""
from dataclasses import asdict, replace
import json
from pathlib import Path

import bpy
from bpy.app.handlers import persistent
from mathutils import Matrix

from ... import object_type_defaults
from ...coordinate_system import CoordinateSystem, placement_matrix
from ...game_capabilities import supports
from ...tags import scenario_cubemaps as tags
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from .targets import scenario_targets


COLLECTION = 'foundry_scenario_cubemaps'
BASELINE = 'foundry_cubemap_baseline'


def collection_for(scene, path):
    key = str(Path(path).resolve()).casefold()
    return next((col for col in scene.collection.children_recursive
                 if col.get(COLLECTION, '').casefold() == key), None)


def local_collection(scene, collection):
    return (not collection.library and not collection.override_library and
            all(other == scene or collection.name not in other.collection.children_recursive for other in bpy.data.scenes))


def decode(text):
    return tuple(tags.Point(tuple(p['position']), p['resolution'], p['name'], tuple(p['bsps']),
                            tuple((tuple(pos), index) for pos, index in p['references']))
                 for p in json.loads(text))


def encode(points):
    return json.dumps([asdict(point) for point in points], separators=(',', ':'))


def make_marker(collection, scene, point, index=-1, *, position=None, use_defaults=False):
    name = point.name or (f'Cubemap Point {index + 1}' if index >= 0 else 'Cubemap Point')
    ob = bpy.data.objects.new(name, None)
    collection.objects.link(ob)
    cs = CoordinateSystem.from_scene(scene.nwo)
    ob.empty_display_type = 'CUBE'
    ob.empty_display_size = cs.distance(.15, world_units=True)
    ob.nwo.marker_type = tags.MARKER_TYPE
    ob.nwo.cubemap_point_name = point.name
    if use_defaults:
        object_type_defaults.apply(ob, tags.MARKER_TYPE)
    if not ob.nwo.is_property_set('cubemap_point_resolution'):
        ob.nwo.cubemap_point_resolution = tags.RESOLUTIONS[point.resolution]
    ob.nwo.cubemap_point_bsps = ', '.join(point.bsps)
    if point.references:
        ob.nwo.cubemap_point_references = json.dumps(point.references, separators=(',', ':'))
    ob.nwo.cubemap_point_index = index
    ob.location = cs.position(point.position, world_units=True) if position is None else position
    return ob


def to_blender(document, scene, parent, *, reload=False):
    if not supports(document.game, 'cubemap_points'):
        return []
    collection = collection_for(scene, document.system_path)
    if collection is not None and not reload:
        return []
    points = tags.read(document)
    if collection is None:
        collection = bpy.data.collections.new('Cubemap Points')
        collection[COLLECTION] = str(document.system_path)
        parent.children.link(collection)
    else:
        if not local_collection(scene, collection):
            raise ValueError('Use a local cubemap collection before reloading its points.')
        for ob in tuple(collection.objects):
            if ob.nwo.marker_type == tags.MARKER_TYPE:
                if len(ob.users_collection) == 1 and not ob.library and not ob.override_library:
                    bpy.data.objects.remove(ob, do_unlink=True)
                else:
                    collection.objects.unlink(ob)
    collection[BASELINE] = encode(points)
    return [make_marker(collection, scene, point, index) for index, point in enumerate(points)]


def load(context, path, root, game='reach', *, reload=False):
    loaded = []
    if reload or collection_for(context.scene, path) is None:
        with read_only_tags(), ScenarioDocument(path, tags_root=root, game=game, must_exist=True) as document:
            loaded = to_blender(document, context.scene, context.scene.collection, reload=reload)
    restore_browser(context.scene)
    return loaded


def placement(ob, cs, world_matrix=None):
    matrix = placement_matrix(ob.matrix_world if world_matrix is None else world_matrix,
                              cs.to_world_scale, cs.to_halo_rotation)
    bsp_names = tuple(part.strip() for part in ob.nwo.cubemap_point_bsps.split(',') if part.strip())
    references = tuple((tuple(point), index) for point, index in json.loads(ob.nwo.cubemap_point_references))
    return tags.Point(tags.float_position(matrix.translation), tags.RESOLUTIONS.index(ob.nwo.cubemap_point_resolution),
                      ob.nwo.cubemap_point_name, bsp_names, references)


def ordering(ob):
    index = ob.nwo.cubemap_point_index
    return index < 0, index


def export_markers(*, context, scenario_path, tags_root, game, object_scope=None):
    if not supports(game, 'cubemap_points'):
        return 0
    from .markers import gather_scenario_markers
    objects = gather_scenario_markers(context, {tags.MARKER_TYPE}, object_scope=object_scope)
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    count = 0
    with scenario_targets(objects, scenario_path=scenario_path, tags_root=tags_root, game=game,
                          include_existing_children=True) as targets:
        for document, markers in targets:
            points = [placement(ob, cs) for ob in sorted(markers, key=ordering)]
            if tuple(points) != tags.read(document):
                tags.write(document, points)
            count += len(points)
    return count


def collect(context, collection):
    """Sample the same marker objects that are visible in the live viewport."""
    from .navigation_edit import same_position
    before = decode(collection[BASELINE])
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    depsgraph = context.evaluated_depsgraph_get()
    objects = sorted((ob for ob in collection.objects
                      if ob.type == 'EMPTY' and ob.nwo.marker_type == tags.MARKER_TYPE
                      and ob.nwo.export_this and not ob.nwo.is_frame), key=ordering)
    indices = []
    points = []
    for ob in objects:
        index = ob.nwo.cubemap_point_index
        point = placement(ob, cs, ob.evaluated_get(depsgraph).matrix_world)
        if 0 <= index < len(before) and same_position(point.position, before[index].position):
            point = replace(point, position=before[index].position)
        indices.append(index)
        points.append(point)
    return before, tuple(points), tuple(indices), objects


def edit_for(context, path):
    collection = collection_for(context.scene, path)
    if collection is None:
        return None
    before, after, _, _ = collect(context, collection)
    if before != after and (not local_collection(context.scene, collection) or
            any(ob.library or ob.override_library or len(ob.users_collection) != 1
                for ob in collection.objects if ob.nwo.marker_type == tags.MARKER_TYPE)):
        raise ValueError('Use a local cubemap collection and local markers before saving.')
    return (before, after) if before != after else None


def protects(context, path):
    try:
        return edit_for(context, path) is not None
    except (ValueError, RuntimeError):
        return True


def accept_saved(context, path, points):
    if points is None:
        return lambda: None
    collection = collection_for(context.scene, path)
    _, _, _, objects = collect(context, collection)
    previous = collection[BASELINE]
    bindings = [(ob, ob.nwo.cubemap_point_index, ob.nwo.cubemap_point_bsps) for ob in objects]
    collection[BASELINE] = encode(points)
    for index, ob in enumerate(objects):
        ob.nwo.cubemap_point_index = index
        ob.nwo.cubemap_point_bsps = ', '.join(points[index].bsps)

    def rollback():
        collection[BASELINE] = previous
        for ob, index, bsps in bindings:
            ob.nwo.cubemap_point_index = index
            ob.nwo.cubemap_point_bsps = bsps
    return rollback


def live_collection(context):
    from .. import game_view
    view = game_view._live
    if view is not None and view.scene == context.scene and view.map[0]:
        path = Path(view.session.project_path, 'tags', view.map[0].removesuffix('.scenario') + '.scenario')
        return collection_for(context.scene, path)
    return None


@persistent
def restore_browser(scene):
    state = getattr(bpy.context.window_manager, 'nwo_cluster_browser', None)
    if state is not None and state.scene == scene and state.source:
        state.cubemap_collection = collection_for(scene, state.source)


def editor_collection(context):
    from . import objectives, workspaces

    if workspaces.mode(context.workspace) == 'DRESSING':
        browser = objectives.browser(context)
        if browser is not None:
            return collection_for(context.scene, browser.source)
    state = getattr(context.window_manager, 'nwo_cluster_browser', None)
    if (state is not None and state.scene == context.scene and state.view == 'PROBES'
            and state.probe_kind == 'CUBEMAPS'):
        return state.cubemap_collection
    return live_collection(context)


def selected(context, collection):
    ob = context.object
    return ob if ob and collection and ob.name in collection.objects and ob.nwo.marker_type == tags.MARKER_TYPE else None


def select(context, ob):
    for previous in context.selected_objects:
        previous.select_set(False)
    ob.select_set(True)
    context.view_layer.objects.active = ob


def select_from_browser(state, context):
    collection = state.cubemap_collection
    ob = collection.objects.get(state.cubemap_object) if collection else None
    if ob is not None and ob.name in context.view_layer.objects:
        select(context, ob)


def draw_controls(layout, context, state):
    from . import cubemap_build
    cubemap_build.draw(layout, context, state.source)
    collection = state.cubemap_collection
    if collection is None:
        layout.operator('nwo.edit_scenario_cubemaps', icon='GREASEPENCIL')
        return
    row = layout.row(align=True)
    row.operator('nwo.add_cubemap_point', text='Add at Cursor', icon='ADD')
    if selected(context, collection) is not None:
        row.operator('nwo.frame_bsp_inspection', text='', icon='VIEWZOOM')
        row.operator('nwo.edit_scenario_cubemaps', text='', icon='TRASH').remove = True
    layout.prop_search(state, 'cubemap_object', collection, 'objects', text='Select Cubemap')


def draw_properties(layout, nwo, game):
    if game in tags.NAMED_GAMES:
        layout.prop(nwo, 'cubemap_point_name')
    layout.prop(nwo, 'cubemap_point_resolution')
    if game in tags.NAMED_GAMES:
        layout.prop(nwo, 'cubemap_point_bsps')


def draw(layout, context):
    collection = editor_collection(context)
    row = layout.row(align=True)
    row.enabled = collection is not None
    row.operator('nwo.add_cubemap_point', text='Add at Cursor', icon='ADD')
    remove = row.row(align=True)
    remove.enabled = selected(context, collection) is not None
    remove.operator('nwo.edit_scenario_cubemaps', text='Delete Selected', icon='TRASH').remove = True


class NWO_OT_AddCubemapPoint(bpy.types.Operator):
    bl_idname = 'nwo.add_cubemap_point'
    bl_label = 'Add Cubemap Point'
    bl_description = 'Place a cubemap marker at the 3D cursor'
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return editor_collection(context) is not None

    def execute(self, context):
        collection = editor_collection(context)
        ob = make_marker(collection, context.scene, tags.Point((0., 0., 0.)),
                         position=context.scene.cursor.location, use_defaults=True)
        context.view_layer.update()
        select(context, ob)
        return {'FINISHED'}


class NWO_OT_EditScenarioCubemaps(bpy.types.Operator):
    bl_idname = 'nwo.edit_scenario_cubemaps'
    bl_label = 'Edit Cubemap Points'
    bl_options = {'UNDO'}

    remove: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        from . import clusters, workspaces
        dressing = workspaces.mode(context.workspace) == 'DRESSING'
        state = None if dressing else clusters.browser(context)
        if not dressing and (state is None or state.view != 'PROBES' or state.probe_kind != 'CUBEMAPS'):
            return {'CANCELLED'}
        try:
            if self.remove:
                collection = editor_collection(context)
                ob = selected(context, collection)
                if ob is None:
                    return {'CANCELLED'}
                if not local_collection(context.scene, collection):
                    raise ValueError('Use a local cubemap collection before removing points.')
                collection.objects.unlink(ob)
                if not ob.users_collection and not ob.library and not ob.override_library:
                    bpy.data.objects.remove(ob, do_unlink=True)
            elif state is not None:
                load(context, state.source, state.root)
            else:
                return {'CANCELLED'}
            workspaces.visibility_changed(None, context)
            clusters.redraw()
            return {'FINISHED'}
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
