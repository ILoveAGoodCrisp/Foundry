"""Scene-owned Reach airprobe markers in Halo BSP & Clusters."""
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, replace
import json
from pathlib import Path, PureWindowsPath
from textwrap import wrap

import bpy
from bpy.app.handlers import persistent

from ...coordinate_system import CoordinateSystem, placement_matrix
from ...tags import scenario_airprobes as tags
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from ...tags.scenario_save_history import current, transaction
from . import save_history
from .navigation_edit import same_position


COLLECTION = 'foundry_scenario_airprobes'
BASELINE = 'foundry_airprobe_baseline'
ROOT = 'foundry_airprobe_tags_root'


def changed(self=None, context=None):
    from ..game_view_sapien_airprobes import changed as notify
    notify(context.scene if context else bpy.context.scene)


def collection_for(scene, path):
    key = str(Path(path).resolve()).casefold()
    return next((col for col in scene.collection.children_recursive if col.get(COLLECTION, '').casefold() == key), None)


@contextmanager
def source_document(scene, path, root):
    scope = nullcontext() if current() else transaction(save_history.floor_reads(scene, path))
    with scope, read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        yield document


def decode(text):
    return tuple(tags.Point(p['index'], p['name'], tuple(p['position']), p['bsp_mask'], p['lighting']) for p in json.loads(text))


def encode(points):
    return json.dumps([asdict(point) for point in points], separators=(',', ':'))


def make_marker(collection, scene, point, *, location=None):
    coordinates = CoordinateSystem.from_scene(scene.nwo)
    ob = bpy.data.objects.new(point.name or 'Airprobe', None)
    try:
        collection.objects.link(ob)
        ob.empty_display_type = 'SPHERE'
        ob.empty_display_size = coordinates.distance(.12, world_units=True)
        ob.nwo.marker_type = tags.MARKER
        props = ob.nwo_airprobe
        props.index, props.name, props.bsp_mask, props.lighting = point.index, point.name, point.bsp_mask, point.lighting
        ob.location = coordinates.position(point.position, world_units=True) if location is None else location
    except Exception:
        bpy.data.objects.remove(ob, do_unlink=True)
        raise
    return ob


def discard_import(collection):
    # Only used while rolling back a collection created by this operation.
    for ob in list(collection.objects):
        collection.objects.unlink(ob)
        if not ob.users_collection:
            bpy.data.objects.remove(ob)
    bpy.data.collections.remove(collection)


def to_blender(document, scene, parent, *, transform=None):
    if collection_for(scene, document.system_path) is not None:
        return []
    points = tags.read(document)
    collection = bpy.data.collections.new('Airprobes')
    collection[COLLECTION], collection[ROOT], collection[BASELINE] = str(document.system_path), str(document.tags_root), encode(points)
    parent.children.link(collection)
    try:
        return [make_marker(collection, scene, p, location=transform(p.position) if transform else None) for p in points]
    except Exception:
        discard_import(collection)
        raise


def lighting_relative(path, root):
    if not path:
        return ''
    if path.startswith('//'):
        path = bpy.path.abspath(path)
    if Path(path).is_absolute():
        try:
            path = str(Path(path).relative_to(root))
        except ValueError as exc:
            raise ValueError('Choose an airprobe lighting tag in this project.') from exc
    return PureWindowsPath(path).as_posix()


def placement(ob, coordinates, root, world_matrix):
    props = ob.nwo_airprobe
    matrix = placement_matrix(world_matrix, coordinates.to_world_scale, coordinates.to_halo_rotation)
    return tags.Point(props.index, props.name, tags.position(matrix.translation), props.bsp_mask,
                      lighting_relative(props.lighting, root))


def collect(context, collection):
    before = decode(collection[BASELINE])
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    depsgraph = context.evaluated_depsgraph_get()
    root = Path(collection[ROOT])
    objects = sorted((ob for ob in collection.objects if ob.type == 'EMPTY' and ob.nwo.marker_type == tags.MARKER),
                     key=lambda ob: (ob.nwo_airprobe.index < 0, ob.nwo_airprobe.index))
    points = []
    for ob in objects:
        point = placement(ob, coordinates, root, ob.evaluated_get(depsgraph).matrix_world)
        if 0 <= point.index < len(before) and same_position(point.position, before[point.index].position):
            point = replace(point, position=before[point.index].position)
        points.append(point)
    return tags.Edit(before, tuple(points)), objects


def require_local(context, collection, objects):
    shared = any(scene != context.scene and collection.name in scene.collection.children_recursive
                 for scene in bpy.data.scenes)
    if (collection.library or collection.override_library or shared
            or any(ob.library or ob.override_library or len(ob.users_collection) != 1 for ob in objects)):
        raise ValueError('Use a local airprobe collection and local markers before editing.')


def edit_for(context, path):
    collection = collection_for(context.scene, path)
    if collection is None:
        return None
    edit, objects = collect(context, collection)
    if edit.before == edit.after:
        return None
    require_local(context, collection, objects)
    return edit


def create_for_placement(context, path, root, ob, field, name):
    from . import workspaces

    if not name.strip():
        raise ValueError('Enter a name to assign this airprobe to the placement.')
    scene = context.scene
    world = ob.evaluated_get(context.evaluated_depsgraph_get()).matrix_world.copy()
    coordinates = CoordinateSystem.from_scene(scene.nwo)
    local = placement_matrix(world, coordinates.to_world_scale, coordinates.to_halo_rotation)
    point = tags.Point(-1, name, tags.position(local.translation))
    collection = collection_for(scene, path)
    importing = collection is None
    with source_document(scene, path, root) as doc:
        if collection is None:
            points = tags.read(doc)
            edit = tags.Edit(points, points)
        else:
            if Path(collection[ROOT]) != root:
                raise ValueError('The airprobe markers belong to a different project.')
            edit, markers = collect(context, collection)
            require_local(context, collection, markers)
        if any(p.name.casefold() == name.casefold() for p in edit.after):
            raise ValueError('An airprobe already uses this name. Choose it from the picker or enter a new name.')
        tags.validate(doc, tags.Edit(edit.before, (*edit.after, point)))
        if collection is None:
            to_blender(doc, scene, scene.collection)
            collection = collection_for(scene, path)
    probe = None
    try:
        probe = make_marker(collection, scene, point, location=world.translation)
        setattr(ob.nwo, field, name)
    except Exception:
        if importing:
            discard_import(collection)
        elif probe is not None:
            bpy.data.objects.remove(probe, do_unlink=True)
        raise
    state = context.window_manager.nwo_cluster_browser
    if state.scene == scene and Path(state.source) == path:
        state.airprobe_collection = collection
    workspaces.visibility_changed(None, context)
    changed(context=context)


def accept_saved(context, path, result):
    if result is None:
        return lambda: None
    collection = collection_for(context.scene, path)
    _, objects = collect(context, collection)
    prior = collection[BASELINE]
    bindings = [(ob, ob.nwo_airprobe.index, ob.nwo_airprobe.lighting) for ob in objects]
    collection[BASELINE] = encode(result)
    for point, ob in zip(result, objects, strict=True):
        ob.nwo_airprobe.index, ob.nwo_airprobe.lighting = point.index, point.lighting
    changed(context=context)

    def restore():
        collection[BASELINE] = prior
        for ob, index, lighting in bindings:
            ob.nwo_airprobe.index, ob.nwo_airprobe.lighting = index, lighting
        changed(context=context)

    return restore


def selected(context, collection):
    ob = context.object
    return ob if ob and ob.nwo.marker_type == tags.MARKER and ob.name in collection.objects else None


@persistent
def restore_browser(scene):
    state = getattr(bpy.context.window_manager, 'nwo_cluster_browser', None)
    if state is not None and state.scene == scene and state.source:
        state.airprobe_collection = collection_for(scene, state.source)


def draw_controls(layout, context, state, collection):
    from . import airprobe_build
    airprobe_build.draw(layout, context, state.source)
    if collection is None:
        layout.operator('nwo.airprobe_edit', text='Edit Airprobes', icon='GREASEPENCIL').action = 'LOAD'
        return
    row = layout.row(align=True)
    row.operator('nwo.airprobe_edit', text='Add at Cursor', icon='ADD').action = 'ADD'
    selection = row.row(align=True)
    selection.enabled = selected(context, collection) is not None
    selection.operator('nwo.airprobe_edit', text='', icon='DUPLICATE').action = 'DUPLICATE'
    selection.operator('nwo.airprobe_edit', text='', icon='TRASH').action = 'DELETE'
    layout.prop_search(state, 'airprobe_object', collection, 'objects', text='Select Airprobe')


def draw_properties(layout, context, state, collection):
    from . import clusters
    ob = selected(context, collection)
    if ob is None:
        layout.label(text='Select an airprobe to edit its settings.')
        return
    props = ob.nwo_airprobe
    layout.prop(props, 'name')
    layout.prop(props, 'lighting')
    box = layout.box()
    box.label(text='Manual BSPs' if props.bsp_mask else 'Automatic BSP Assignment')
    for item in state.bsps:
        bsp = clusters.selected_bsp(state, item.name)
        enabled = bool(props.bsp_mask & (1 << bsp.index))
        op = box.operator('nwo.airprobe_edit', text=bsp.name, icon='CHECKBOX_HLT' if enabled else 'CHECKBOX_DEHLT')
        op.action, op.slot = 'BSP', bsp.index
    sampler = live_sampler(context, state.source)
    if sampler and sampler.error:
        for line in wrap(sampler.error, 55):
            layout.label(text=line, icon='INFO')
        layout.operator('nwo.retry_airprobe_sync', icon='FILE_REFRESH')


def live_sampler(context, path):
    from .. import game_view
    view = game_view._live
    controller = getattr(view, 'sapien_sync', None)
    sampler = getattr(controller, 'airprobes', None)
    if sampler and view.scene == context.scene and sampler.path == Path(path):
        return sampler


def select_from_browser(state, context):
    collection = state.airprobe_collection
    ob = collection.objects.get(state.airprobe_object) if collection else None
    if ob is not None and ob.name in context.view_layer.objects:
        for current in context.selected_objects:
            current.select_set(False)
        ob.select_set(True)
        context.view_layer.objects.active = ob


class NWO_AirprobeProperties(bpy.types.PropertyGroup):
    index: bpy.props.IntProperty(default=-1)
    name: bpy.props.StringProperty(name='Probe Name', update=changed)
    bsp_mask: bpy.props.IntProperty(min=0, max=0xffff, update=changed)
    lighting: bpy.props.StringProperty(name='Manual Lighting', subtype='FILE_PATH', update=changed,
        description='Cinematic lighting tag used as the manual lighting reference for this probe')


class NWO_OT_AirprobeEdit(bpy.types.Operator):
    bl_idname = 'nwo.airprobe_edit'
    bl_label = 'Edit Airprobe'
    bl_options = {'UNDO'}
    action: bpy.props.EnumProperty(items=(('LOAD', 'Edit Airprobes', ''), ('ADD', 'Add at Cursor', ''),
                                          ('DUPLICATE', 'Duplicate', ''), ('DELETE', 'Delete', ''), ('BSP', 'Toggle BSP', '')))
    slot: bpy.props.IntProperty(min=0, max=15)

    def execute(self, context):
        from . import clusters, workspaces
        state = clusters.browser(context)
        if state is None or state.view != 'PROBES' or state.probe_kind != 'AIRPROBES':
            return {'CANCELLED'}
        collection = collection_for(context.scene, state.source)
        try:
            if self.action == 'LOAD':
                with source_document(context.scene, Path(state.source), state.root) as document:
                    to_blender(document, context.scene, context.scene.collection)
                state.airprobe_collection = collection_for(context.scene, state.source)
                workspaces.visibility_changed(None, context)
            elif collection is None:
                return {'CANCELLED'}
            elif self.action == 'ADD':
                ob = make_marker(collection, context.scene, tags.Point(-1, '', (0., 0., 0.)), location=context.scene.cursor.location)
                self.select(context, state, ob)
            else:
                ob = selected(context, collection)
                if ob is None:
                    return {'CANCELLED'}
                if self.action == 'DELETE':
                    collection.objects.unlink(ob)
                    if not ob.users_collection:
                        bpy.data.objects.remove(ob, do_unlink=True)
                elif self.action == 'DUPLICATE':
                    new = ob.copy()
                    collection.objects.link(new)
                    new.nwo_airprobe.index = -1
                    self.select(context, state, new)
                else:
                    ob.nwo_airprobe.bsp_mask ^= 1 << self.slot
            changed(context=context)
            return {'FINISHED'}
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    @staticmethod
    def select(context, state, ob):
        context.view_layer.update()
        state.airprobe_object = ob.name
        select_from_browser(state, context)


class NWO_OT_RetryAirprobeSync(bpy.types.Operator):
    bl_idname = 'nwo.retry_airprobe_sync'
    bl_label = 'Retry Airprobe Sync'

    def execute(self, context):
        from . import clusters
        state = clusters.browser(context)
        sampler = live_sampler(context, state.source) if state else None
        if sampler is None:
            return {'CANCELLED'}
        sampler.sent = None
        changed(context=context)
        return {'FINISHED'}


def register():
    from . import airprobe_build
    bpy.utils.register_class(NWO_AirprobeProperties)
    bpy.utils.register_class(NWO_OT_AirprobeEdit)
    bpy.utils.register_class(NWO_OT_RetryAirprobeSync)
    bpy.utils.register_class(airprobe_build.NWO_AirprobeBakeZone)
    bpy.utils.register_class(airprobe_build.NWO_OT_ApplyManualAirprobeLighting)
    bpy.types.Object.nwo_airprobe = bpy.props.PointerProperty(type=NWO_AirprobeProperties)
    bpy.app.handlers.undo_post.append(restore_browser)
    bpy.app.handlers.redo_post.append(restore_browser)


def unregister():
    from . import airprobe_build
    airprobe_build.shutdown()
    bpy.app.handlers.redo_post.remove(restore_browser)
    bpy.app.handlers.undo_post.remove(restore_browser)
    del bpy.types.Object.nwo_airprobe
    bpy.utils.unregister_class(airprobe_build.NWO_OT_ApplyManualAirprobeLighting)
    bpy.utils.unregister_class(airprobe_build.NWO_AirprobeBakeZone)
    bpy.utils.unregister_class(NWO_OT_RetryAirprobeSync)
    bpy.utils.unregister_class(NWO_OT_AirprobeEdit)
    bpy.utils.unregister_class(NWO_AirprobeProperties)
