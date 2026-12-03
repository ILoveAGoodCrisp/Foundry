"""Per-vertex authoring for Reach AI outlines with moving frame anchors."""
from math import pi

import bpy
from bpy.app.handlers import persistent
from mathutils import Matrix, Vector

from ...coordinate_system import CoordinateSystem, axis_rotation
from ...tags import scenario_navigation as tags
from . import navigation_edit as ui


PREFIX = 'vertex:'
PREVIEW = 'foundry_ai_outline_preview'
REFERENCE = 'foundry_ai_outline_vertex_reference'
RECORD = 'foundry_ai_outline_vertex_record'
BSP = 'foundry_ai_outline_vertex_bsp'


def ordinal(row):
    if isinstance(row, str) and row.startswith(PREFIX) and row[len(PREFIX):].isdecimal():
        return int(row[len(PREFIX):])
    return None


def handles(collection):
    return sorted((ob for ob in collection.objects if ordinal(ob.get(ui.ROW)) is not None),
                  key=lambda ob: ordinal(ob[ui.ROW]))


def preview(collection):
    return next((ob for ob in collection.objects if ob.get(PREVIEW)), None)


def assign(ob, collection, coordinates, vertex):
    reference = vertex['reference']
    record = vertex.get('record', '')
    parent = ui.parent_to_frame(ob, collection, reference, record)
    ob.location = coordinates.position(vertex['position'], world_units=True)
    ob[REFERENCE], ob[RECORD], ob[BSP] = reference, record, vertex['bsp']
    if vertex['normal'] is not None:
        ob[ui.NORMAL] = vertex['normal']
    return parent


def add_handle(collection, coordinates, index, vertex):
    ob = ui.editor_object(collection, f'Outline Vertex {index + 1}', None, f'{PREFIX}{index}')
    ob.empty_display_type = 'SPHERE'
    ob.empty_display_size = coordinates.distance(.12, world_units=True)
    ob.lock_rotation = ob.lock_scale = (True, True, True)
    assign(ob, collection, coordinates, vertex)
    return ob


def make_handles(collection, curve, snapshot, coordinates):
    curve[PREVIEW] = True
    curve.hide_select = True
    curve.parent = None
    curve.matrix_basis = Matrix.Identity(4)
    for index, vertex in enumerate(tags.outline_vertex_data(snapshot)):
        record = vertex.get('record', snapshot['frames'].get(str(vertex['reference']), ''))
        add_handle(collection, coordinates, index, dict(vertex, record=record))


def world_position(ob):
    local = ob.matrix_basis.translation
    return ob.parent.matrix_world @ local if ob.parent else local


def update_curve(context, collection, curve=None):
    if curve is None:
        curve = preview(collection)
    if curve is None or context.view_layer.objects.get(curve.name) != curve:
        return
    vertices = handles(collection)
    visible = len(vertices) >= 3 and all(not ob.hide_get() for ob in vertices)
    if curve.hide_get() == visible:
        curve.hide_set(not visible)
    if not visible:
        return
    positions = [world_position(ob) for ob in vertices]
    spline = curve.data.splines[0]
    if len(spline.points) != len(positions):
        curve.data.splines.clear()
        spline = curve.data.splines.new('POLY')
        spline.points.add(len(positions) - 1)
        spline.use_cyclic_u = True
    origin = sum(positions, Vector()) / len(positions)
    if (curve.location - origin).length > 1e-6:
        curve.location = origin
    for point, position in zip(spline.points, positions):
        local = position - origin
        if (point.co.to_3d() - local).length > 1e-6:
            point.co = (*local, 1.)


def stored_rows(snapshot):
    return [dict(vertex, record=vertex.get('record', snapshot.get('frames', {}).get(str(vertex['reference']), '')))
            for vertex in tags.outline_vertex_data(snapshot)]


def local_vertex(ob, collection, coordinates):
    reference, record = ob[REFERENCE], ob[RECORD]
    matrix = ui.authored_matrix(ob, reference, collection, record)
    to_halo = axis_rotation(coordinates.to_halo_rotation).to_3x3()
    return dict(position=tags.vector((to_halo @ matrix.translation) * coordinates.to_world_scale),
                reference=reference, record=record, normal=list(ob[ui.NORMAL]) if ui.NORMAL in ob else None, bsp=ob[BSP])


def collect(collection, baseline, staged, coordinates):
    vertices = handles(collection)
    original = stored_rows(baseline)
    previous = staged.get('outline_vertices', original)
    references = {v['record']: v['reference'] for v in (*original, *previous) if v['record']}
    authored = []
    for index, ob in enumerate(vertices):
        vertex = local_vertex(ob, collection, coordinates)
        vertex['reference'] = references.get(vertex['record'], vertex['reference'])
        if index < len(previous) and ui.same_position(vertex['position'], previous[index]['position']):
            vertex['position'] = previous[index]['position']
        authored.append(vertex)
    if authored == original:
        return None
    if not 3 <= len(authored) <= tags.MAX_OUTLINE_VERTICES:
        raise ValueError('An AI area outline needs 3–32 vertices.')
    if any(ob.hide_get() for ob in vertices):
        if authored != previous:
            raise ValueError('Load the outline’s frame anchors in Sapien before moving its vertices.')
        return authored
    matrix = axis_rotation(coordinates.to_halo_rotation).to_3x3()
    world = [(matrix @ world_position(ob)) * coordinates.to_world_scale for ob in vertices]
    tags.validate_outline(baseline['name'], (), world)
    return authored


@persistent
def refresh(scene, depsgraph):
    draft = ui.draft_for(scene)
    context = bpy.context
    if not draft or not draft.active or not draft.collection or context.scene != scene or not context.view_layer:
        return
    if any(isinstance(update.id, bpy.types.Object) and ordinal(update.id.original.get(ui.ROW)) is not None
           or update.id.original == draft.collection for update in depsgraph.updates):
        update_curve(context, draft.collection)


def renumber(vertices):
    for index, ob in enumerate(vertices):
        ob[ui.ROW] = f'{PREFIX}{index}'
        ob.name = f'Outline Vertex {index + 1}'


class NWO_OT_AINavigationOutlineVertices(bpy.types.Operator):
    bl_idname = 'nwo.edit_ai_outline_vertices'
    bl_label = 'Edit Outline Vertices'
    bl_description = 'Move vertices individually and give each its own reference frame'
    bl_options = {'UNDO'}

    action: bpy.props.EnumProperty(items=(('EDIT', 'Edit Vertices Individually', ''),
                                         ('INSERT', 'Insert Vertex After Selection', ''),
                                         ('DELETE', 'Delete Selected Vertices', '')), options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        draft = ui.active_editor(context)
        return bool(draft and any(ob.get(ui.ROW) == ui.OUTLINE for ob in draft.collection.objects))

    def execute(self, context):
        draft = ui.active_editor(context)
        collection = draft.collection
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        try:
            changes = ui.collect_changes(context, draft)
            baseline = ui.display_data(draft.baseline)
            if self.action == 'EDIT':
                if preview(collection) is not None:
                    return {'CANCELLED'}
                curve = next(ob for ob in collection.objects if ob.get(ui.ROW) == ui.OUTLINE)
                change = changes.get(draft.active, {})
                snapshot = tags.point_snapshot_after(baseline, change, {key: key for key in change.get('added', {})})
                make_handles(collection, curve, snapshot, coordinates)
                if 'outline' in change:
                    change['outline_vertices'] = stored_rows(snapshot)
                    for key in ('outline', 'outline_reference', 'outline_frame'):
                        change.pop(key, None)
                draft.changes = ui.encode(changes)
                from . import navigation_frames, script_point_frames
                if script_point_frames.offline(context):
                    navigation_frames.restore_saved(context, draft)
                current = next((v for v in handles(collection) if not v.hide_get()), None)
            else:
                vertices = handles(collection)
                current = context.active_object
                if current not in vertices:
                    raise ValueError('Select an outline vertex first.')
                index = vertices.index(current)
                if self.action == 'INSERT':
                    if len(vertices) >= tags.MAX_OUTLINE_VERTICES:
                        raise ValueError('Reach supports up to 32 vertices in an AI area outline.')
                    following = vertices[(index + 1) % len(vertices)]
                    if current.hide_get() or following.hide_get():
                        raise ValueError('Load both vertex anchors before inserting on their edge.')
                    first, second = (local_vertex(v, collection, coordinates) for v in (current, following))
                    if first['record'] == second['record']:
                        vertex = dict(first, position=[(a+b)*.5 for a, b in zip(first['position'], second['position'])])
                    else:
                        world = (world_position(current) + world_position(following)) * .5
                        to_halo = axis_rotation(coordinates.to_halo_rotation).to_3x3()
                        vertex = dict(first, position=tags.vector((to_halo @ world) * coordinates.to_world_scale),
                                      reference=-1, record='', normal=[0., pi / 2], bsp=baseline.get('bsp', first['bsp']))
                    current = add_handle(collection, coordinates, len(vertices), vertex)
                    vertices.insert(index + 1, current)
                    if current.parent is not None:
                        current.hide_set(False)
                else:
                    removed = set(context.selected_objects) & set(vertices)
                    keep = [ob for ob in vertices if ob not in removed]
                    if len(keep) < 3:
                        raise ValueError('Keep at least three outline vertices.')
                    for ob in removed:
                        bpy.data.objects.remove(ob, do_unlink=True)
                    vertices = keep
                    current = vertices[min(index, len(vertices) - 1)]
                renumber(vertices)
            if current is not None and not current.hide_get():
                ui.select_object(context, current)
            context.view_layer.update()
            update_curve(context, collection)
        except (KeyError, ValueError, RuntimeError, ReferenceError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def draw(layout, context, draft):
    if not draft.collection:
        return
    if preview(draft.collection) is None:
        if any(ob.get(ui.ROW) == ui.OUTLINE for ob in draft.collection.objects):
            layout.operator('nwo.edit_ai_outline_vertices', text='Edit Vertices Individually', icon='EMPTY_DATA').action = 'EDIT'
    else:
        row = layout.row(align=True)
        row.enabled = ordinal(context.active_object.get(ui.ROW) if context.active_object else None) is not None
        row.operator('nwo.edit_ai_outline_vertices', text='Insert After', icon='ADD').action = 'INSERT'
        row.operator('nwo.edit_ai_outline_vertices', text='Delete Selected', icon='REMOVE').action = 'DELETE'


def register():
    bpy.utils.register_class(NWO_OT_AINavigationOutlineVertices)
    bpy.app.handlers.depsgraph_update_post.append(refresh)


def unregister():
    if refresh in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(refresh)
    bpy.utils.unregister_class(NWO_OT_AINavigationOutlineVertices)
