"""Attach script points to saved or live object nodes while preserving their world pose."""
from dataclasses import replace
from itertools import chain
from pathlib import Path

import bpy
from mathutils import Matrix

from ...game import sapien_reference_frames as live
from ...tags import scenario_reference_frames as frames, scenario_script_points as tags
from ...tags.scenario_attachment_markers import Catalog
from . import script_points as ui, script_point_editing as editing
from .ai_spawn_frames import NODE_AXES as AXES, other_editor_frames


def controller(context, draft):
    from .. import game_view
    current = getattr(game_view._live, 'sapien_sync', None)
    if (current and not current.failed and current.view.scene == context.scene and draft and draft.collection
            and Path(draft.source).resolve() == (current.root / current.source).resolve()
            and 'script_points' in current.state and 'placements' in current.state):
        return current


def offline(context):
    from .. import game_view
    view = game_view._live
    return view is None or view.scene != context.scene


def saved_bindings(draft, requested):
    from . import ai_frame_preview, ai_spawn_frames
    indices = set()
    for frame in requested:
        try:
            frame.validate_new()
        except ValueError:
            continue
        indices.add(frames.draft_selector(frame))
    if not indices:
        return {}
    path, root = Path(draft.source), Path(draft.tags_root)
    bindings = ai_spawn_frames.saved_frames(draft.id_data, path, root,
                                             ai_frame_preview.source_stamp(draft.id_data, path), tuple(sorted(indices)))
    return {b.frame: b for b in bindings.values() if b.rest is not None}


def saved_poses(draft, requested):
    return {frame: binding.rest for frame, binding in saved_bindings(draft, requested).items()}


def owns_helpers(draft):
    return (draft and draft.collection and draft.collection.is_editable and not draft.collection.override_library
            and draft.collection.users == 2 and draft.id_data.is_editable and not draft.id_data.override_library)


def restore_saved(draft):
    if not owns_helpers(draft):
        return
    helpers = [ob for ob in draft.collection.objects if ui.FRAME in ob and ob.is_editable
               and not ob.override_library and len(ob.users_collection) == 1 and len(ob.users_scene) == 1]
    if not helpers:
        return
    table = ui.decode_frames(ui.working_frame_layout(draft))
    used = {index: table[index] for ob in helpers if 0 <= (index := ob[ui.FRAME]) < len(table)}
    try:
        poses = saved_poses(draft, used.values())
    except (ImportError, OSError, RuntimeError, ValueError):
        poses = {}
    for ob in helpers:
        pose = poses.get(used.get(ob[ui.FRAME]))
        ob.matrix_world = ui.frame_matrix(draft.id_data, pose) if pose else Matrix.Diagonal((0., 0., 0., 1.))


def selected_point(context, draft):
    ob = context.object
    if ob is not None and draft and draft.collection and draft.layout and ob.name in draft.collection.all_objects:
        return ob.get(ui.ROW)


def anchor_choices(current):
    placements = current.state['placements'].model
    result = {}
    for point in placements.values():
        if point.identifier.type not in frames.ANCHOR_TYPES:
            continue
        label = point.name
        if label in result:
            label = f'{label} ({point.identifier.uid:08x})'
        result[label] = point
    return dict(sorted(result.items(), key=lambda item: item[0].casefold()))


def search_anchor(self, context, text):
    if context is None:
        return ()
    draft = ui.draft_for(context.scene)
    current = controller(context, draft)
    try:
        if current:
            return tuple(anchor_choices(current))
        if offline(context):
            from .ai_spawn_frames import anchors
            return tuple(anchors(draft)[0])
    except (OSError, RuntimeError, ValueError):
        pass
    return ()


def search_node(self, context, text):
    current = controller(context, ui.draft_for(context.scene)) if context else None
    anchor = anchor_choices(current).get(self.anchor) if current else None
    try:
        if anchor is not None:
            return tuple(node_choices(current, anchor))
        if context and offline(context):
            from .ai_spawn_frames import anchor_nodes
            return tuple(anchor_nodes(ui.draft_for(context.scene), self.anchor)[1])
    except (OSError, ValueError, RuntimeError):
        pass
    return ()


def node_choices(current, anchor):
    catalog = Catalog(current.state['placements'].document)
    return {f'{i}: {name}': i for i, name in enumerate(catalog.get(anchor.definition)['node_names'])}


def choose_node_frame(draft, owner, node, axes, layout):
    others = other_editor_frames(draft.id_data, (draft.source, draft.tags_root))
    return frames.for_node(owner, node, axes, chain(layout, others))


class NWO_OT_ScriptPointFrame(bpy.types.Operator):
    bl_idname = 'nwo.edit_script_point_frame'
    bl_label = 'Set Script Point Reference Frame'
    bl_description = 'Keep script points in place while changing the object node they follow'
    bl_options = {'UNDO'}

    detach: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    whole_set: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    source: bpy.props.IntProperty(default=-1, options={'HIDDEN', 'SKIP_SAVE'})
    anchor: bpy.props.StringProperty(name='Anchor Object', search=search_anchor, options={'SKIP_SAVE'})
    node: bpy.props.StringProperty(name='Model Node', search=search_node, options={'SKIP_SAVE'},
                                  description='Leave blank to use the model’s first node')
    axes: bpy.props.EnumProperty(name='Node Axes', items=AXES, default='AUTO', options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        draft = ui.draft_for(context.scene)
        return (context.mode == 'OBJECT' and owns_helpers(draft) and draft.layout and (offline(context) or controller(context, draft) is not None)
                and (selected_point(context, draft) is not None or 0 <= ui.selection(context) < len(ui.definitions(draft))))

    def invoke(self, context, event):
        draft = ui.draft_for(context.scene)
        self.opened = (context.scene.session_uid, draft.collection.session_uid, selected_point(context, draft), ui.selection(context))
        if self.detach:
            return self.execute(context)
        if not search_anchor(self, context, ''):
            self.report({'ERROR'}, 'This scenario has no crates, giants, or machines to use as an anchor.')
            return {'CANCELLED'}
        self.anchor = ''
        self.node = ''
        subject = 'Script Point Set' if self.whole_set else 'Script Point'
        return context.window_manager.invoke_props_dialog(self, title=f'Attach {subject} to Object Node')

    def draw(self, context):
        self.layout.prop(self, 'anchor')
        self.layout.prop(self, 'node')
        self.layout.prop(self, 'axes')
        if offline(context):
            self.layout.label(text='Uses the object node’s saved pose.', icon='INFO')

    def execute(self, context):
        draft = ui.draft_for(context.scene)
        try:
            current = controller(context, draft)
            if current is None and not offline(context):
                raise ValueError('Wait for this scenario’s script points to connect to Sapien.')
            selected = selected_point(context, draft)
            state = (context.scene.session_uid, draft.collection.session_uid, selected, ui.selection(context))
            if getattr(self, 'opened', state) != state:
                raise ValueError('The selected script point or set changed. Choose its anchor again.')
            self.opened = state
            before = editing.current(context, draft)
            si = self.source if self.whole_set and self.source >= 0 else ui.selection(context)
            if not self.whole_set:
                if selected not in before.points:
                    raise ValueError('Select a script point.')
                si = int(selected.split(':')[0])
            if not 0 <= si < len(before.sets):
                raise ValueError('Select a script point set.')
            item = before.sets[si]
            if not self.whole_set and item.frame != -1:
                raise ValueError('This point uses a frame assigned to the entire set.')
            keys = tuple(f'{si}:{pi}' for pi in range(len(item.names))) if self.whole_set else (selected,)
            if any(before.points[key].restriction for key in keys):
                raise ValueError('Every affected point needs a valid world or local pose.')
            previous = {}
            for key in keys:
                reference = before.points[key].reference
                previous[key] = before.frames[reference] if reference >= 0 else None
            if self.detach:
                if not any(previous.values()) and (not self.whole_set or item.frame == -1):
                    return {'CANCELLED'}
                target = None
            else:
                if current is None:
                    from .ai_spawn_frames import anchor_nodes
                    owner, nodes = anchor_nodes(draft, self.anchor)
                else:
                    anchor = anchor_choices(current).get(self.anchor)
                    if anchor is None:
                        raise ValueError('Choose a scenario object from the anchor search.')
                    owner, nodes = anchor.identifier, node_choices(current, anchor)
                choice = self.node or next(iter(nodes), None)
                if choice not in nodes:
                    raise ValueError('Choose a node from the anchor’s render model.')
                target = choose_node_frame(draft, owner, nodes[choice], self.axes, before.frames)
                target.validate_new()
                if not self.whole_set and previous[selected] == target:
                    return {'CANCELLED'}
                if (self.whole_set and item.flags & tags.MANUAL_FRAME and 0 <= item.frame < len(before.frames)
                        and before.frames[item.frame] == target):
                    return {'CANCELLED'}
            requested = tuple(dict.fromkeys(frame for frame in (*previous.values(), target) if frame is not None))
            self._request = (current, draft.collection.session_uid, si, before, previous, target, requested)
            if current is None:
                poses = saved_poses(draft, requested)
                if any(frame not in poses for frame in requested):
                    raise ValueError('The saved object-node pose is unavailable. Open Sapien Live View to resolve the anchor.')
                return self.finish(context, poses)

            writer = current.state['script_points']
            def resolve(_client, deadline):
                writer.check()
                return live.sample(writer.session, writer.expected, requested, deadline, require_anchor=True)

            self._future = current.session._submit_operation(resolve, timeout=8)
            self._timer = context.window_manager.event_timer_add(.08, window=context.window)
            context.window_manager.modal_handler_add(self)
            return {'RUNNING_MODAL'}
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def cancel(self, context):
        future = getattr(self, '_future', None)
        if future is not None:
            future.cancel()
        timer = getattr(self, '_timer', None)
        if timer is not None:
            context.window_manager.event_timer_remove(timer)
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
        except (OSError, ValueError, RuntimeError, ReferenceError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def finish(self, context, snapshots):
        current, collection, si, before, previous, target, requested = self._request
        draft = ui.draft_for(context.scene)
        if (context.mode != 'OBJECT' or not owns_helpers(draft) or controller(context, draft) != current or draft.collection.session_uid != collection
                or self.opened != (context.scene.session_uid, collection, selected_point(context, draft), ui.selection(context))
                or current is not None and editing.current(context, draft) != before):
            raise ValueError('The script-point draft changed while resolving the anchor. Try the edit again.')
        if any(frame not in snapshots for frame in requested):
            raise ValueError('The object node is inactive or this object cannot anchor reference frames in Reach.')
        layout = before.frames
        reference = -1
        preview = None
        if target is not None:
            saved = ui._saved.get(draft.source)
            if saved and len(saved.frames) > len(layout) and saved.frames[:len(layout)] == layout:
                layout = saved.frames
            reference = next((i for i, f in enumerate(layout) if f == target), len(layout))
            if reference == len(layout):
                layout = (*layout, target)
            preview = reference, snapshots[target]
        points = dict(before.points)
        for key, old_frame in previous.items():
            point = points[key]
            pose = point.pose
            if old_frame != target:
                position, facing = frames.reframe(pose.position, pose.facing, snapshots.get(old_frame), snapshots.get(target))
                pose = tags.validated(tags.Pose(position, facing, pose.bsp), len(before.bsps))
            points[key] = replace(point, pose=pose, reference=reference)
        sets = before.sets
        if self.whole_set:
            item = sets[si]
            flags = (item.flags & ~tags.MANUAL_FRAME) | (tags.MANUAL_FRAME if reference >= 0 else 0)
            sets = (*sets[:si], replace(item, frame=reference, flags=flags), *sets[si+1:])
        after = replace(before, sets=sets, points=points, frames=layout)
        editing.commit(context, draft, before, after, si, frame_preview=preview)
        return {'FINISHED'}
