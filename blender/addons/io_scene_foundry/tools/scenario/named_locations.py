"""Closed curve outlines for Reach's named map locations."""
from functools import lru_cache
import json
from math import isclose, pi
from time import monotonic

import bpy
from bpy.app.handlers import persistent
from mathutils import Vector

from ...coordinate_system import CoordinateSystem, axis_rotation
from ...tags import scenario_named_locations as tags
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from . import sector_preview, sectors, workspaces


COLLECTION = 'foundry_named_locations'
ORDER = 'foundry_named_location_order'
BASE = 'foundry_named_location_baseline'


def draft_for(scene):
    return getattr(scene, 'nwo_named_locations', None)


def notify(scene):
    from .. import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    if controller is not None and controller.view.scene == scene:
        sampler = getattr(controller, 'locations', None)
        if sampler is not None:
            sampler.dirty = True
            sampler.due = monotonic() + .15
            sampler.preview = ''


def changed(self, context):
    sector_preview.changed()
    if context is not None:
        notify(context.scene)


def changed_name(self, context):
    self.id_data.name = self.name_key or 'Named Location'
    changed(self, context)


def search_name(self, context, _edit_text):
    draft = draft_for(context.scene) if context else None
    if draft:
        return tuple(dict.fromkeys(row for row in choices(draft.names) if row[0]))
    return ()


@lru_cache(maxsize=12)
def choices(encoded):
    return tuple(tuple(row) for row in json.loads(encoded))


def matching_controller(context):
    from .ai_authoring import live_controller
    controller = live_controller(context)
    draft = draft_for(context.scene)
    if controller and draft and draft.collection and (draft.source, draft.root) == controller.locations.identity:
        return controller


@lru_cache(maxsize=12)
def decode(text):
    return tags.decode(text)


def curves(collection):
    return sorted((ob for ob in collection.objects if ORDER in ob), key=lambda ob: ob[ORDER])


def world_position(coordinates, position):
    return axis_rotation(coordinates.to_halo_rotation).to_3x3() @ position * coordinates.to_world_scale


def select(context, ob):
    for held in context.selected_objects:
        held.select_set(False)
    ob.select_set(True)
    context.view_layer.objects.active = ob


def create(draft, coordinates, row, index):
    center = sum((coordinates.position(p[:3], world_units=True) for p in row.points), Vector()) / len(row.points)
    data = bpy.data.curves.new(row.name or 'Named Location', 'CURVE')
    data.dimensions = '3D'
    data[COLLECTION] = True
    spline = data.splines.new('POLY')
    spline.points.add(len(row.points) - 1)
    spline.use_cyclic_u = True
    for point, position in zip(spline.points, row.points):
        point.co = (*tuple(coordinates.position(position[:3], world_units=True) - center), 1.)
    ob = bpy.data.objects.new(data.name, data)
    draft.collection.objects.link(ob)
    ob.location = center
    ob.display_type = 'WIRE'
    ob.hide_render = True
    ob.lock_rotation = (True, True, False)
    ob.nwo.export_this = False
    ob[ORDER], ob[BASE] = index, tags.encode((row,))
    props = ob.nwo_named_location
    props.name_key = row.name
    props.height = coordinates.distance(row.height, world_units=True)
    props.sink = coordinates.distance(row.sink, world_units=True)
    return ob


def near(a, b):
    return isclose(a, b, rel_tol=3e-7, abs_tol=5e-6)


def sample(ob, coordinates, graph):
    original, = decode(ob[BASE])
    props = ob.nwo_named_location
    positions, scale, _ = sectors.outline_geometry(ob, evaluated=ob.evaluated_get(graph))
    positions = tuple(tuple(world_position(coordinates, p)) for p in positions)
    if len(positions) == len(original.points):
        points = tuple(p if all(near(a, b) for a, b in zip(position, p)) else (*position, *p[3:])
                       for p, position in zip(original.points, positions))
    else:
        points = tuple(next((p for p in original.points if all(near(a, b) for a, b in zip(position, p))),
                            (*position, 0., pi / 2)) for position in positions)
    height, sink = (value * scale * coordinates.to_world_scale
                    for value in (props.height, props.sink))
    return tags.Location(props.name_key, points, original.height if near(height, original.height) else height,
                         original.sink if near(sink, original.sink) else sink)


def wire_geometry(ob, evaluated):
    points, scale, _ = sectors.outline_geometry(ob, evaluated=evaluated)
    props = ob.nwo_named_location
    return sectors.wire_vertices(points, props.height * scale, props.sink * scale)


def edit_for(context, path, root, *, include_unchanged=False):
    draft = draft_for(context.scene)
    if not draft or not draft.collection or (draft.source, draft.root) != (str(path), str(root)):
        return None
    if context.scene.library or draft.collection.users != 2:
        raise ValueError('Named locations need a local scene with its own collection.')
    if (context.mode == 'EDIT_CURVE' and context.object and ORDER in context.object
            and draft.collection.objects.get(context.object.name) == context.object):
        raise ValueError('Finish editing the named location outline before saving.')
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    if (coordinates.scale, coordinates.forward) != (draft.scale, draft.forward):
        raise ValueError('Restore the scene units and forward axis used to open the named location volumes.')
    before = decode(draft.baseline)
    ordered = curves(draft.collection)
    if len({ob[ORDER] for ob in ordered}) != len(ordered):
        raise ValueError('Use Duplicate in the Named Locations panel to assign a new location order.')
    graph = context.evaluated_depsgraph_get()
    after = tags.validate_edit(before, tuple(sample(ob, coordinates, graph) for ob in ordered))
    return (before, after) if before != after or include_unchanged else None


def protects(context, path, root, reload=False):
    draft = draft_for(context.scene)
    if not draft or not draft.collection or not (reload or (draft.source, draft.root) != (str(path), str(root))):
        return False
    try:
        return edit_for(context, draft.source, draft.root) is not None
    except (ValueError, RuntimeError):
        return True


def load(context, path, root, *, reload=False, discard=False):
    draft = draft_for(context.scene)
    identity = str(path), str(root)
    if draft.collection and (draft.source, draft.root) == identity and not reload:
        return
    if not discard and protects(context, path, root, reload):
        raise ValueError('Save named location edits or confirm discarding them before loading another scenario.')
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        rows = tags.read(document)
        try:
            names = json.dumps(tags.name_choices(document))
            names_error = '' if names != '[]' else 'Assign a Location Name Globals tag to resolve names in game.'
        except (ValueError, OSError, AttributeError) as exc:
            names, names_error = '[]', str(exc)
    if draft.collection:
        old, draft.collection = draft.collection, None
        for ob in curves(old):
            if len(ob.users_collection) == 1:
                bpy.data.objects.remove(ob, do_unlink=True)
        if not old.objects and old.users == 1:
            bpy.data.collections.remove(old)
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    draft.collection = bpy.data.collections.new('Named Location Volumes')
    context.scene.collection.children.link(draft.collection)
    draft.collection[COLLECTION] = True
    draft.source, draft.root = identity
    draft.scale, draft.forward = coordinates.scale, coordinates.forward
    draft.baseline = tags.encode(rows)
    draft.names, draft.names_error = names, names_error
    for index, row in enumerate(rows):
        create(draft, coordinates, row, index)
    notify(context.scene)


def accept_saved(scene, rows):
    if rows is None:
        return lambda: None
    draft = draft_for(scene)
    previous = draft.baseline
    draft.baseline = tags.encode(rows)
    notify(scene)

    def rollback():
        draft.baseline = previous
        notify(scene)

    return rollback


@persistent
def edited_geometry(scene, depsgraph):
    draft = draft_for(scene)
    if not draft or not draft.collection:
        return
    if any((isinstance(entry.id, bpy.types.Object) and ORDER in entry.id.original)
           or (isinstance(entry.id, bpy.types.Curve) and entry.id.original.get(COLLECTION))
           for entry in depsgraph.updates):
        sector_preview.changed()
        notify(scene)


class NWO_NamedLocation(bpy.types.PropertyGroup):
    name_key: bpy.props.StringProperty(name='Location Name', maxlen=127, search=search_name,
                                      search_options={'SUGGESTION'}, update=changed_name)
    height: bpy.props.FloatProperty(name='Height Above Points', min=0, subtype='DISTANCE', update=changed)
    sink: bpy.props.FloatProperty(name='Depth Below Points', min=0, subtype='DISTANCE', update=changed)


class NWO_NamedLocationDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    root: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty(default='[]')
    names: bpy.props.StringProperty(default='[]')
    names_error: bpy.props.StringProperty()
    scale: bpy.props.StringProperty()
    forward: bpy.props.StringProperty()
    collection: bpy.props.PointerProperty(type=bpy.types.Collection)


class NWO_OT_NamedLocation(bpy.types.Operator):
    bl_idname = 'nwo.named_location'
    bl_label = 'Edit Named Location Volume'
    bl_options = {'UNDO', 'INTERNAL'}
    action: bpy.props.EnumProperty(items=(
        ('ADD', 'Add', ''), ('DUPLICATE', 'Duplicate', ''), ('DELETE', 'Delete', ''),
        ('UP', 'Move Earlier', ''), ('DOWN', 'Move Later', '')))
    name_key: bpy.props.StringProperty(name='Location Name', maxlen=127, search=search_name,
                                      search_options={'SUGGESTION'})

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return context.mode == 'OBJECT' and bool(draft and draft.collection)

    @classmethod
    def description(cls, context, properties):
        return {
            'ADD': 'Add a volume at the 3D cursor',
            'DUPLICATE': 'Duplicate the selected volume',
            'DELETE': 'Delete the selected volume',
            'UP': 'Check this volume earlier when several volumes overlap',
            'DOWN': 'Check this volume later when several volumes overlap',
        }.get(properties.action, cls.bl_label)

    def invoke(self, context, event):
        if self.action == 'ADD':
            if not self.name_key:
                names = search_name(self, context, '')
                self.name_key = names[0][0] if names else ''
            return context.window_manager.invoke_props_dialog(self)
        return self.execute(context)

    def execute(self, context):
        draft = draft_for(context.scene)
        items = curves(draft.collection)
        ob = context.object
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        if self.action != 'ADD' and ob not in items:
            return {'CANCELLED'}
        if self.action in {'ADD', 'DUPLICATE'}:
            if len(items) >= tags.LIMIT:
                self.report({'ERROR'}, 'Reach supports up to 128 named location volumes.')
                return {'CANCELLED'}
            try:
                if self.action == 'ADD':
                    x, y, z = world_position(coordinates, context.scene.cursor.location)
                    points = tuple((x + dx, y + dy, z, 0., pi / 2)
                                   for dx, dy in ((-1., -1.), (1., -1.), (1., 1.), (-1., 1.)))
                    row = tags.checked(tags.Location(self.name_key, points, 1., .25))
                else:
                    row = tags.checked(sample(ob, coordinates, context.evaluated_depsgraph_get()))
            except (ValueError, RuntimeError) as exc:
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
            select(context, create(draft, coordinates, row, max((item[ORDER] for item in items), default=-1) + 1))
        elif self.action == 'DELETE':
            bpy.data.objects.remove(ob, do_unlink=True)
        else:
            index = items.index(ob)
            target = index + (-1 if self.action == 'UP' else 1)
            if not 0 <= target < len(items):
                return {'CANCELLED'}
            other = items[target]
            ob[ORDER], other[ORDER] = other[ORDER], ob[ORDER]
        notify(context.scene)
        return {'FINISHED'}


class NWO_PT_NamedLocations(bpy.types.Panel):
    bl_label = 'Named Location Volumes'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return workspaces.mode(context.workspace) == 'MISSION'

    def draw(self, context):
        draft = draft_for(context.scene)
        if not draft or not draft.collection:
            return
        layout = self.layout
        layout.operator('nwo.named_location', text='Add Named Location', icon='ADD').action = 'ADD'
        if draft.names_error:
            layout.label(text=draft.names_error, icon='INFO')
        ob = context.object
        if ob is not None and ORDER in ob and draft.collection.objects.get(ob.name) == ob:
            props = ob.nwo_named_location
            layout.prop(props, 'name_key')
            if choices(draft.names) and not any(name == props.name_key for name, _ in choices(draft.names)):
                layout.label(text='Name is missing from the current globals tag.', icon='INFO')
            row = layout.row(align=True)
            row.prop(props, 'height')
            row.prop(props, 'sink')
            editing = context.mode == 'EDIT_CURVE'
            layout.operator('object.mode_set', text='Finish Outline' if editing else 'Edit Outline',
                            icon='EDITMODE_HLT').mode = 'OBJECT' if editing else 'EDIT'
            row = layout.row(align=True)
            for action, icon in (('DUPLICATE', 'DUPLICATE'), ('DELETE', 'TRASH'),
                                 ('UP', 'TRIA_UP'), ('DOWN', 'TRIA_DOWN')):
                row.operator('nwo.named_location', icon=icon, text='').action = action
        controller = matching_controller(context)
        if controller is not None:
            layout.operator('nwo.named_location_at_cursor', icon='PIVOT_CURSOR')
            sampler = controller.locations
            if sampler.error:
                layout.label(text=sampler.error, icon='ERROR')
            elif sampler.preview:
                layout.label(text=sampler.preview)


class NWO_OT_NamedLocationAtCursor(bpy.types.Operator):
    bl_idname = 'nwo.named_location_at_cursor'
    bl_label = 'Check Location at Cursor'
    bl_description = 'Check which named location Reach returns at the 3D cursor'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        controller = matching_controller(context)
        return bool(controller and 'placements' in controller.state and controller.future is None
                    and not controller.locations.dirty and not controller.locations.error and context.mode == 'OBJECT')

    def execute(self, context):
        from ...game.sapien_named_locations import location_indices
        controller = matching_controller(context)
        sampler = controller.locations
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        position = tuple(world_position(coordinates, context.scene.cursor.location))
        labels = choices(draft_for(context.scene).names)
        snapshot = sampler.sent

        def query(_client, deadline):
            binding = controller.state.get('locations') or controller.state['placements']
            index, = location_indices(binding, (position,), deadline)
            text = 'No named location at cursor'
            if 0 <= index < len(labels) and labels[index][0]:
                text = labels[index][1] or labels[index][0]
            elif index >= 0:
                text = f'Location index {index}'
            return {'location_preview': (snapshot, text)}

        controller.submit(query, timeout=8)
        return {'FINISHED'}


CLASSES = (NWO_NamedLocation, NWO_NamedLocationDraft, NWO_OT_NamedLocation, NWO_OT_NamedLocationAtCursor,
           NWO_PT_NamedLocations)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Object.nwo_named_location = bpy.props.PointerProperty(type=NWO_NamedLocation)
    bpy.types.Scene.nwo_named_locations = bpy.props.PointerProperty(type=NWO_NamedLocationDraft)
    bpy.app.handlers.depsgraph_update_post.append(edited_geometry)


def unregister():
    bpy.app.handlers.depsgraph_update_post.remove(edited_geometry)
    del bpy.types.Scene.nwo_named_locations
    del bpy.types.Object.nwo_named_location
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
    decode.cache_clear()
    choices.cache_clear()
