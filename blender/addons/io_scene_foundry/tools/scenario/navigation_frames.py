"""Create or assign Reach reference frames while keeping navigation geometry in place."""
from contextlib import ExitStack
from functools import lru_cache
from math import pi
from pathlib import Path
from struct import error as StructError

import bpy
from bpy.app.handlers import persistent

from ...coordinate_system import CoordinateSystem, axis_rotation
from ...game import sapien_reference_frames as live
from ...tags import scenario_reference_frames as frames
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from ...tags.scenario_floor_points import SurfaceLookup
from ...tags.scenario_save_history import transaction
from ...tags.scenario_objective_edits import encode
from . import ai_frame_preview, ai_spawn_frames, navigation_edit as ui, navigation_outline, saved_floor, save_history, script_point_frames, script_points


def controller(context, draft):
    from .. import game_view
    current = getattr(game_view._live, 'sapien_sync', None)
    if (current and not current.failed and current.view.scene == context.scene and draft and draft.collection
            and 'navigation' in current.state and 'placements' in current.state
            and Path(draft.source).resolve() == (current.root / current.source).resolve()):
        return current


@lru_cache(maxsize=8)
def catalog(scene, path, root, _stamp):
    with ai_frame_preview.frame_document(scene, path, root) as document:
        return frames.catalog(document)


def frame_choices(draft, current):
    path = Path(draft.source)
    scene = draft.id_data
    if current:
        names = {p.identifier.key: p.name for p in current.state['placements'].model.values() if p.identifier}
    else:
        names = {owner.key: name for name, (owner, _) in ai_spawn_frames.anchors(draft)[0].items()}
    saved = catalog(scene, path, Path(draft.tags_root), ai_frame_preview.source_stamp(scene, path))
    records = dict(enumerate(saved))
    for binding in ui.tags.frame_bindings(ui.display_data(draft.changes)):
        if binding['index'] >= frames.MAX_FRAMES:
            frame = frames.Frame.decode(bytes.fromhex(binding['record']))
            if frame not in saved:
                records[binding['index']] = frame
    seen = set(records.values())
    first = max(frames.MAX_FRAMES, max(records, default=-1) + 1)
    pending = script_point_frames.other_editor_frames(scene, (draft.source, draft.tags_root))
    for frame in sorted(set(pending) - seen, key=frames.draft_selector):
        records[first] = frame
        first += 1
    choices = {}
    for index, frame in records.items():
        if frame.object_id.key in names:
            try:
                axes = ''.join('XYZ'[axis] for axis in frame.projection)
            except ValueError:
                continue
            label = str(index) if index < frames.MAX_FRAMES else 'Unsaved'
            label = f'{label}: {names[frame.object_id.key]} · Node {frame.node} · {axes}'
            if label in choices:
                label += f' ({frame.object_id.uid:08x})'
            choices[label] = index, frame
    return choices


def index_for(target, choices, changes):
    for index, frame in choices.values():
        if frame == target:
            return index
    index = max((b['index'] for b in ui.tags.frame_bindings(changes)), default=-1)
    return max(index + 1, frames.MAX_FRAMES)


def search(self, context, _text):
    if context is None:
        return ()
    draft = ui.draft_for(context.scene)
    current = controller(context, draft)
    try:
        return tuple(frame_choices(draft, current)) if draft and draft.source and (current or script_point_frames.offline(context)) else ()
    except (OSError, RuntimeError, ValueError):
        return ()


def search_object(self, context, _text):
    if context:
        draft = ui.draft_for(context.scene)
        current = controller(context, draft)
        try:
            if current:
                return tuple(script_point_frames.anchor_choices(current))
            if draft and draft.source and script_point_frames.offline(context):
                return tuple(ai_spawn_frames.anchors(draft)[0])
        except (OSError, ValueError, RuntimeError):
            pass
    return ()


def search_node(self, context, _text):
    if not context:
        return ()
    draft = ui.draft_for(context.scene)
    current = controller(context, draft)
    try:
        if current:
            anchor = script_point_frames.anchor_choices(current).get(self.object_anchor)
            return tuple(script_point_frames.node_choices(current, anchor)) if anchor else ()
        if draft and draft.source and script_point_frames.offline(context):
            return tuple(ai_spawn_frames.anchor_nodes(draft, self.object_anchor)[1])
    except (OSError, RuntimeError, ValueError):
        pass
    return ()


def restore_saved(context, draft):
    if not draft.active or not script_point_frames.owns_helpers(draft):
        return
    helpers = [ob for ob in draft.collection.objects if ui.FRAME in ob and ob.is_editable
               and not ob.override_library and len(ob.users_collection) == 1 and len(ob.users_scene) == 1]
    if not helpers:
        return
    records = ui.preview_frame_records(draft)
    bindings = {}
    for ob in helpers:
        record = ob.get(ui.FRAME_RECORD) or records.get(str(ob[ui.FRAME]))
        if record:
            try:
                bindings[ob] = frames.Frame.decode(bytes.fromhex(record))
            except (ValueError, StructError):
                pass
    try:
        anchors = script_point_frames.saved_bindings(draft, bindings.values())
    except (ImportError, OSError, RuntimeError, ValueError):
        anchors = {}
    visible = {}
    moving = set()
    for ob in helpers:
        anchor = anchors.get(bindings.get(ob))
        visible[ob.session_uid] = anchor is not None
        if anchor is not None:
            ob.matrix_world = script_points.frame_matrix(context.scene, anchor.rest)
            if anchor.moving_surface:
                moving.add(ob.session_uid)
    context.view_layer.update()
    ui.frame_visibility(context, draft.collection, visible, moving=moving)
    navigation_outline.update_curve(context, draft.collection)


@persistent
def restore_loaded_frames(_):
    context = bpy.context
    if context.scene and context.view_layer and script_point_frames.offline(context):
        draft = ui.draft_for(context.scene)
        if draft:
            restore_saved(context, draft)


def selected(context, draft):
    ob = context.active_object
    if not ob or not draft or not draft.collection or ob.name not in draft.collection.objects:
        return None, None
    row = ob.get(ui.ROW)
    if (row == ui.OUTLINE and not ob.get(navigation_outline.PREVIEW)
            or navigation_outline.ordinal(row) is not None
            or ui.is_firing_point(row)):
        return ob, row
    return None, None


def current_reference(snapshot, row):
    if row == ui.OUTLINE:
        reference = snapshot.get('outline_reference', -1)
        if not snapshot['outline'] or snapshot['manual_reference'] not in (-1, reference):
            raise ValueError('Choose an outline with one shared reference frame.')
        return reference
    return snapshot['points'][row].get('reference', -1)


def rebase(position, normal, old, new):
    if normal is None:
        raise ValueError('Repair the navigation surface normal before changing its reference frame.')
    xyz, angles = frames.reframe(position, normal, old, new)
    return ui.tags.vector(xyz), [ui.tags.f32(angle) for angle in angles]


def rebase_point(point, old, new, destination=None):
    position, normal = rebase(point['position'], point['normal'], old, new)
    if destination is not None:
        position = ui.tags.vector(new.point(destination, to_world=False) if new else destination)
    _, (yaw, pitch) = frames.reframe(point['position'], (point['facing'], 0.), old, new)
    if abs(pitch) > 1e-4:
        raise ValueError('Choose a frame whose XY plane can represent the firing point’s facing.')
    return position, normal, ui.tags.f32(yaw)


def verify_saved_ground(path, root, reads, request, poses, zone, point, overrides=None):
    with transaction(reads), read_only_tags(), ExitStack() as stack:
        document = stack.enter_context(ScenarioDocument(path, tags_root=root, game='reach', must_exist=True))
        target = getattr(request, 'frame', None)
        if target and point.isdecimal():
            zone_row = ui.tags.at(ui.tags.block(document.tag.root(), 'zones'), zone)
            previous = ui.tags.at(ui.tags.block(zone_row, 'firing positions'), int(point))
            request = ui.tags.moving_ground_request(document, previous, target, request.position, request.area_bsp)
        anchors = ai_frame_preview.saved_anchors(document, (target,), overrides=overrides) if target else {}
        if saved_floor.firing_binding(SurfaceLookup(document, stack), request, anchors) is None:
            raise ValueError('This firing point needs a walkable surface at its destination.')
    return poses


class NWO_OT_AINavigationFrame(bpy.types.Operator):
    bl_idname = 'nwo.edit_ai_navigation_frame'
    bl_label = 'Set Navigation Reference Frame'
    bl_description = 'Choose an anchor while keeping the selected navigation item in place. Grounded points require a walkable destination surface'
    bl_options = {'UNDO'}

    detach: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    place_at_cursor: bpy.props.BoolProperty(name='Place at 3D Cursor', options={'SKIP_SAVE'},
        description='Use the cursor as the destination while keeping the firing point’s current world heading')
    create: bpy.props.BoolProperty(name='Choose Object Node', options={'SKIP_SAVE'})
    anchor: bpy.props.StringProperty(name='Scenario Reference Frame', search=search, options={'SKIP_SAVE'})
    object_anchor: bpy.props.StringProperty(name='Anchor Object', search=search_object, options={'SKIP_SAVE'})
    node: bpy.props.StringProperty(name='Model Node', search=search_node, options={'SKIP_SAVE'},
                                  description='Leave blank to use the first model node')
    axes: bpy.props.EnumProperty(name='Node Axes', items=script_point_frames.AXES, default='AUTO', options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        draft = ui.active_editor(context)
        ob, row = selected(context, draft)
        if ob is None or not script_point_frames.owns_helpers(draft):
            return False
        if controller(context, draft):
            return True
        return script_point_frames.offline(context)

    def invoke(self, context, _event):
        draft = ui.draft_for(context.scene)
        ob, row = selected(context, draft)
        self.opened = (draft.collection.session_uid, draft.active, ob.session_uid, row)
        if self.detach:
            ob, row = selected(context, draft)
            if ob is not None and ui.is_firing_point(row) and ob.nwo_navigation_point.ground_point:
                return context.window_manager.invoke_props_dialog(self, title='Detach Grounded Firing Point')
            return self.execute(context)
        try:
            current = controller(context, draft)
            if not search_object(self, context, ''):
                raise ValueError('This scenario has no crate, giant or machine anchors for a reference frame.')
            self.create = not frame_choices(draft, current)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.anchor = ''
        self.object_anchor = ''
        self.node = ''
        return context.window_manager.invoke_props_dialog(self, title='Attach Navigation to a Reference Frame')

    def draw(self, context):
        if not self.detach:
            self.layout.prop(self, 'create')
            if self.create:
                self.layout.prop(self, 'object_anchor')
                self.layout.prop(self, 'node')
                self.layout.prop(self, 'axes')
            else:
                self.layout.prop(self, 'anchor')
        ob, row = selected(context, ui.active_editor(context))
        if ob is not None and ui.is_firing_point(row) and ob.nwo_navigation_point.ground_point:
            self.layout.prop(self, 'place_at_cursor')
        if script_point_frames.offline(context):
            self.layout.label(text='Uses the object node’s saved pose.', icon='INFO')

    def target(self, draft, current, changes):
        if self.detach:
            return -1, None
        choices = frame_choices(draft, current)
        if not self.create:
            choice = choices.get(self.anchor)
            if choice is None:
                raise ValueError('Choose an existing frame from the reference frame search.')
            return choice
        if current:
            anchor = script_point_frames.anchor_choices(current).get(self.object_anchor)
            if anchor is None:
                raise ValueError('Choose a scenario object from the anchor search.')
            owner, nodes = anchor.identifier, script_point_frames.node_choices(current, anchor)
        else:
            owner, nodes = ai_spawn_frames.anchor_nodes(draft, self.object_anchor)
        node = self.node or next(iter(nodes), None)
        if node not in nodes:
            raise ValueError('Choose a node from the anchor’s render model.')
        target = frames.for_node(owner, nodes[node], self.axes, (frame for _, frame in choices.values()))
        return index_for(target, choices, changes), target

    def execute(self, context):
        draft = ui.active_editor(context)
        try:
            current = controller(context, draft)
            ob, row = selected(context, draft)
            if ob is None or current is None and not script_point_frames.offline(context):
                raise ValueError('Select an area outline, vertex or firing point in the connected scenario.')
            state = (draft.collection.session_uid, draft.active, ob.session_uid, row)
            if getattr(self, 'opened', state) != state:
                raise ValueError('The selected area or navigation item changed. Choose its frame again.')
            before = ui.collect_changes(context, draft)
            base = ui.display_data(draft.baseline)
            if 'outline_normals' not in base:
                base = ui.area_baseline(draft, draft.active)
            change = before.get(draft.active, {})
            snapshot = ui.tags.point_snapshot_after(base, change, {key: key for key in change.get('added', {})})
            vertex_index = None
            if navigation_outline.ordinal(row) is not None:
                vertex_index = navigation_outline.handles(draft.collection).index(ob)
                previous = navigation_outline.stored_rows(snapshot)[vertex_index]['reference']
            else:
                previous = current_reference(snapshot, row)
            if previous >= 0 and str(previous) not in snapshot['frames']:
                raise ValueError('The selected item uses an unresolved reference frame.')
            old_frame = frames.Frame.decode(bytes.fromhex(snapshot['frames'][str(previous)])) if previous >= 0 else None
            index, target = self.target(draft, current, before)
            if target is not None:
                target.validate_new()
            if old_frame == target:
                return {'CANCELLED'}
            requests = tuple(f for f in (old_frame, target) if f is not None)
            point = snapshot['points'].get(row)
            destination = None
            if self.place_at_cursor:
                if point is None or not point['flags']['ground point']:
                    raise ValueError('Cursor placement requires a grounded firing point.')
                coordinates = CoordinateSystem.from_scene(context.scene.nwo)
                axes = axis_rotation(coordinates.to_halo_rotation).to_3x3()
                destination = tuple((axes @ context.scene.cursor.location) * coordinates.to_world_scale)

            self._request = (current, draft.collection.session_uid, ob.session_uid, row, vertex_index,
                             before, snapshot, old_frame, index, target, destination)
            self._stamp = None

            def ground_request(resolved):
                position, _, _ = rebase_point(point, resolved.get(old_frame), resolved.get(target), destination)
                return (ui.tags.MovingGroundPoint(target, tuple(position), -1, -1, area_bsp=snapshot['bsp']) if target
                        else ui.tags.WorldGroundPoint(tuple(position), snapshot['bsp']))

            if current is None:
                if index >= frames.MAX_FRAMES:
                    with ai_frame_preview.frame_document(draft.id_data, Path(draft.source), Path(draft.tags_root)) as doc:
                        saved = frames.catalog(doc)
                        pending = set(script_point_frames.other_editor_frames(draft.id_data, (draft.source, draft.tags_root)))
                        additions = tuple(sorted((pending | {target}) - set(saved), key=frames.draft_selector))
                        frames.validate_tail(saved, saved + additions)
                        frames.validate_additions(doc, saved, additions)
                resolved = script_point_frames.saved_poses(draft, requests)
                if any(frame not in resolved for frame in requests):
                    raise ValueError('Open Sapien Live View to resolve this object node’s pose.')
                if point and point['flags']['ground point']:
                    path = Path(draft.source)
                    self._stamp = ai_frame_preview.source_stamp(context.scene, path)
                    self._future = saved_floor.submit(verify_saved_ground, path, Path(draft.tags_root),
                        save_history.floor_reads(context.scene, path), ground_request(resolved), resolved,
                        int(draft.active.split(':')[0]), row,
                        ai_frame_preview.pose_overrides(context.scene, path, Path(draft.tags_root), requests))
                    self._timer = context.window_manager.event_timer_add(.08, window=context.window)
                    context.window_manager.modal_handler_add(self)
                    return {'RUNNING_MODAL'}
                return self.finish(context, resolved)

            writer = current.state['navigation']
            def resolve(_client, deadline):
                writer.check()
                if index >= frames.MAX_FRAMES:
                    table, _, _ = live.read_table(writer)
                    if len(table) >= frames.MAX_FRAMES and target not in table:
                        raise ValueError('Live reference frame slots are full. Save the scenario tag and reload Live View.')
                    if target not in table:
                        frames.validate_additions(writer.validation_document, table, (target,))
                resolved = live.sample(writer.session, writer.expected, requests, deadline, require_anchor=True)
                if any(frame not in resolved for frame in requests):
                    raise ValueError('The reference-frame object or model node is inactive in Sapien.')
                if point is not None and point['flags']['ground point']:
                    from ...game.sapien_navigation import GroundBindings
                    if GroundBindings(writer, deadline)(writer.validation_document, ground_request(resolved)) is None:
                        raise ValueError('This firing point needs a walkable surface in the destination frame.')
                return resolved

            self._future = current.session._submit_operation(resolve, timeout=8)
            self._timer = context.window_manager.event_timer_add(.08, window=context.window)
            context.window_manager.modal_handler_add(self)
        except (OSError, RuntimeError, ValueError, KeyError, ReferenceError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        if getattr(self, '_future', None) is not None:
            self._future.cancel()
        if getattr(self, '_timer', None) is not None:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None

    def modal(self, context, event):
        if event.type == 'ESC':
            self.cancel(context)
            return {'CANCELLED'}
        if event.type != 'TIMER' or not self._future.done():
            return {'PASS_THROUGH'}
        self.cancel(context)
        try:
            return self.finish(context, self._future.result())
        except (OSError, RuntimeError, ValueError, KeyError, ReferenceError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def finish(self, context, resolved):
        current, collection, selected_uid, row, vertex_index, before, snapshot, old_frame, index, target, destination = self._request
        draft = ui.active_editor(context)
        ob, selected_row = selected(context, draft)
        if (controller(context, draft) != current or not ob or ob.session_uid != selected_uid or selected_row != row
                or draft.collection.session_uid != collection or ui.collect_changes(context, draft) != before
                or self._stamp is not None and (not script_point_frames.offline(context)
                    or ai_frame_preview.source_stamp(context.scene, Path(draft.source)) != self._stamp)):
            raise ValueError('The area edit changed while resolving the reference frame. Try the edit again.')
        old, new = resolved.get(old_frame), resolved.get(target)
        binding = {'index': index, 'record': target.pack().hex() if target else ''}
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        change = before.setdefault(draft.active, {})
        if vertex_index is not None:
            vertices = navigation_outline.stored_rows(snapshot)
            vertex = vertices[vertex_index]
            position, normal = rebase(vertex['position'], vertex['normal'], old, new)
            vertices[vertex_index] = dict(vertex, position=position, normal=normal,
                                          reference=index, record=binding['record'])
            change['outline_vertices'] = vertices
            parent = navigation_outline.assign(ob, draft.collection, coordinates, vertices[vertex_index])
        elif row == ui.OUTLINE:
            normals = snapshot.get('outline_normals', [])
            if len(normals) != len(snapshot['outline']):
                original = ui.area_baseline(draft, draft.active)
                by_vertex = {tuple(p): n for p, n in zip(original['outline'], original.get('outline_normals', []))}
                normals = [by_vertex.get(tuple(p), [0., pi / 2]) for p in snapshot['outline']]
            vertices, converted = map(list, zip(*(rebase(p, n, old, new) for p, n in zip(snapshot['outline'], normals))))
            ui.tags.validate_outline(snapshot['name'], (), vertices)
            change.update(outline=vertices, outline_frame=dict(binding, normals=converted),
                          outline_reference=ui.display_data(draft.baseline).get('outline_reference', -1))
            parent = ui.place_outline(ob, draft.collection, coordinates, vertices, index, binding['record'])
        else:
            point = snapshot['points'][row]
            position, normal, facing = rebase_point(point, old, new, destination)
            if row in change.get('added', {}):
                addition = change['added'][row]
                addition.update(position=position, facing=facing, normal=normal)
                if target:
                    addition['frame'] = binding
                else:
                    addition.pop('frame', None)
                ob[ui.NORMAL] = normal
            else:
                change.setdefault('points', {}).setdefault(row, {}).update(position=position, facing=facing,
                    frame=dict(binding, normal=normal))
            parent = ui.place_existing_point(ob, draft.collection, coordinates,
                dict(point, position=position, facing=facing, reference=index), binding['record'])
        draft.changes = encode(before)
        if parent is not None:
            parent.matrix_world = script_points.frame_matrix(context.scene, new)
            ob.hide_set(False)
            if current is None and ui.is_firing_point(row) and ob.nwo_navigation_point.ground_point:
                ob.lock_location = (False,) * 3
        if vertex_index is not None:
            navigation_outline.update_curve(context, draft.collection)
        ui.select_object(context, ob)
        from ..game_view_sapien_navigation import changed
        changed(context=context)
        return {'FINISHED'}


def draw(layout, context):
    draft = ui.active_editor(context)
    ob, _ = selected(context, draft)
    if ob is None:
        return
    row = layout.row(align=True)
    label = 'Set Vertex Frame' if navigation_outline.ordinal(ob.get(ui.ROW)) is not None else 'Set Reference Frame'
    row.operator('nwo.edit_ai_navigation_frame', text=label, icon='LINKED')
    if ob.parent and ui.FRAME in ob.parent:
        row.operator('nwo.edit_ai_navigation_frame', text='Detach', icon='UNLINKED').detach = True
