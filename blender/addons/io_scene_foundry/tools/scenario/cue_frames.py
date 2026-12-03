"""Place AI cue markers in the coordinate system of their scenario object node."""
from functools import lru_cache
from pathlib import Path

import bpy
from mathutils import Matrix

from ...tags import scenario_cues as tags
from ...tags.scenario_reference_frames import DRAFT_FRAME
from . import ai_frame_preview, ai_spawn_frames, cues, script_points

HELPER = 'foundry_ai_cue_frame'
IDENTITY = 'foundry_ai_cue_anchor'
NODE_NAME = 'foundry_ai_cue_node_name'


def marker_index(ob):
    p = ob.nwo_cue
    if p.frame != DRAFT_FRAME:
        return p.frame
    if len(p.node_frame) != 32:
        raise ValueError('Restore the cue’s object-node attachment before editing its placement.')
    return tags.draft_selector(tags.scenario_reference_frames.Frame.decode(bytes.fromhex(p.node_frame)))


def set_index(ob, index):
    frame = tags.draft_frame(index)
    ob.nwo_cue.node_frame = frame.pack().hex() if frame else ''
    ob.nwo_cue.frame = DRAFT_FRAME if frame else index


def tag_index(ob, saved_slots):
    if ob.nwo_cue.frame == DRAFT_FRAME and ob.nwo_cue.node_frame in saved_slots:
        return saved_slots[ob.nwo_cue.node_frame]
    return marker_index(ob)


def pending_frames(draft, exclude=None):
    if draft.collection:
        for ob in draft.collection.all_objects:
            if ob != exclude and cues.ROW in ob and ob.nwo_cue.frame == DRAFT_FRAME:
                yield tags.draft_frame(marker_index(ob))


def node_choices(draft, ob=None):
    scene = draft.id_data
    owners = draft.source, draft.tags_root
    others = set(ai_spawn_frames.other_editor_frames(scene, owners, include_cues=False))
    others.update(pending_frames(draft, exclude=ob))
    saved = bindings(draft)
    saved_identities = {entry.frame for entry in saved.values()}
    pending = tuple(sorted(tags.draft_selector(f) for f in others - saved_identities))
    return saved | bindings(draft, pending) if pending else saved


def bindings(draft, indices=None):
    path = Path(draft.source)
    return ai_spawn_frames.saved_frames(draft.id_data, path, Path(draft.tags_root),
                                        ai_frame_preview.source_stamp(draft.id_data, path), indices)


def owned(draft):
    return (draft and draft.collection and draft.collection.users == 2 and draft.collection.is_editable
            and not draft.collection.override_library and draft.id_data.is_editable and not draft.id_data.override_library)


def display(scene, helper, transform):
    # Collapse the preview while the object is absent. A cue at the map origin
    # would be a plausible-looking but incorrect target for viewport edits.
    target = script_points.frame_matrix(scene, transform) if transform else Matrix.Diagonal((0., 0., 0., 1.))
    if any(abs(a-b) > 1e-6 for old, new in zip(helper.matrix_world, target) for a, b in zip(old, new)):
        helper.matrix_world = target


def parent_for(draft, index, entries=None):
    if index < 0:
        return None
    key = str(index) if index >= DRAFT_FRAME else index
    table = cues.decode(draft.baseline).frames
    expected = (tags.draft_frame(index).pack().hex() if index >= DRAFT_FRAME else
                table[index] if table and index < len(table) else '')
    for ob in draft.collection.objects:
        if ob.get(HELPER) == key and (not expected or ob.get(IDENTITY, '') == expected):
            if not cues.editable_marker(draft, ob):
                raise ValueError('The cue anchor helper is shared. Use the original scene’s cue collection.')
            return ob
    binding = (entries if entries is not None else bindings(draft, (index,))).get(index)
    helper = bpy.data.objects.new(binding.owner_name if binding and binding.owner_name else f'Cue Frame {index}', None)
    helper[HELPER] = key
    helper[IDENTITY] = binding.frame.pack().hex() if binding else expected
    if binding and binding.node_name:
        helper[NODE_NAME] = binding.node_name
    helper.nwo.export_this = False
    helper.hide_render = helper.hide_select = True
    helper.lock_location = helper.lock_rotation = helper.lock_scale = (True, True, True)
    helper.empty_display_size = 0.
    draft.collection.objects.link(helper)
    display(draft.id_data, helper, binding.rest if binding else None)
    return helper


def set_parent(ob, parent, local_matrix):
    ob.parent = parent
    ob.matrix_parent_inverse = Matrix.Identity(4)
    ob.matrix_basis = local_matrix


def sample_matrix(draft, ob):
    index = marker_index(ob)
    if index == -1 and ob.parent is None:
        return ob.matrix_world
    helper = ob.parent
    if (index >= 0 and helper and draft.collection.objects.get(helper.name) == helper
            and ob.parent_type == 'OBJECT' and ob.matrix_parent_inverse == Matrix.Identity(4)):
        if index >= DRAFT_FRAME:
            if helper.get(HELPER) == str(index) and helper.get(IDENTITY) == ob.nwo_cue.node_frame:
                return ob.matrix_basis
        elif helper.get(HELPER) == index:
            table = cues.decode(draft.baseline).frames
            if not helper.get(IDENTITY) or table and index < len(table) and table[index] == helper[IDENTITY]:
                return ob.matrix_basis
    raise ValueError(f'Restore the reference frame for {ob.name} before editing its placement.')


def restore(draft):
    if not owned(draft):
        return
    helpers = [ob for ob in draft.collection.objects if HELPER in ob and cues.editable_marker(draft, ob)]
    if helpers:
        try:
            entries = bindings(draft, tuple(sorted({int(ob[HELPER]) for ob in helpers})))
        except (ImportError, OSError, RuntimeError, ValueError):
            entries = {}
        for ob in helpers:
            binding = entries.get(int(ob[HELPER]))
            display(draft.id_data, ob, binding.rest if binding and binding.frame.pack().hex() == ob.get(IDENTITY) else None)


def upgrade(draft):
    if not owned(draft) or not draft.baseline:
        return
    base = cues.decode(draft.baseline)
    if base.frames is None and any(c.frame >= 0 for c in base.rows):
        markers = [ob for ob in draft.collection.all_objects if cues.ROW in ob and ob.nwo_cue.frame >= 0]
        if any(ob.parent or not cues.editable_marker(draft, ob) for ob in markers):
            raise ValueError('Restore the original local cue collection before upgrading its reference frames.')
        entries = bindings(draft, tuple(sorted({ob.nwo_cue.frame for ob in markers})))
        old_baseline = draft.baseline
        helpers = set(draft.collection.objects)
        moved = []
        try:
            cues.load_frame_table(draft)
            for ob in markers:
                local = ob.matrix_basis.copy()
                moved.append((ob, local))
                set_parent(ob, parent_for(draft, ob.nwo_cue.frame, entries), local)
        except Exception:
            for ob, local in moved:
                set_parent(ob, None, local)
            for helper in set(draft.collection.objects) - helpers:
                if HELPER in helper:
                    bpy.data.objects.remove(helper, do_unlink=True)
            draft.baseline = old_baseline
            raise


@lru_cache(maxsize=4)
def enum_items(items):
    return (('-1', 'World Space', 'Detach from the object node'), *items)


def choices(self, context):
    if hasattr(self, 'options'):
        return self.options
    draft = cues.draft_for(context.scene) if context else None
    if not draft or not draft.baseline:
        return enum_items(())
    return frame_items(draft, node_choices(draft))


def frame_items(draft, entries):
    table = cues.decode(draft.baseline).frames
    options = []
    for i, binding in entries.items():
        if table is not None and i < len(table) and binding.frame.pack().hex() != table[i]:
            continue
        owner = binding.owner_name or f'Object {binding.frame.object_id.uid:08X}'
        node = binding.node_name or f'Node {binding.frame.node}'
        axes = ''.join('XYZ'[axis] for axis in binding.frame.projection)
        slot = str(i) if i < DRAFT_FRAME else 'Unsaved'
        options.append((str(i), f'{owner} / {node} · {axes} ({slot})', 'Keep the cue at its current world pose'))
    return enum_items(tuple(options))


class NWO_OT_CueFrame(bpy.types.Operator):
    bl_idname = 'nwo.cue_reference_frame'
    bl_label = 'Set Cue Reference Frame'
    bl_description = 'Keep the cue’s world pose while attaching it to a scenario object node or returning it to world space'
    bl_options = {'UNDO', 'INTERNAL'}
    bl_property = 'frame'
    frame: bpy.props.EnumProperty(items=choices, options={'SKIP_SAVE'})
    create: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    with_pathfinding: bpy.props.BoolProperty(name='Only Nodes with Saved Pathfinding', options={'SKIP_SAVE'})
    anchor: bpy.props.StringProperty(name='Anchor Object', search=ai_spawn_frames.search_anchor, options={'SKIP_SAVE'})
    node: bpy.props.StringProperty(name='Model Node', search=ai_spawn_frames.search_node, options={'SKIP_SAVE'},
                                  description='Leave blank to use the first model node')
    axes: bpy.props.EnumProperty(name='Node Axes', items=ai_spawn_frames.NODE_AXES, default='AUTO', options={'SKIP_SAVE'})

    def anchor_draft(self, context):
        return cues.draft_for(context.scene)

    def draw(self, context):
        self.layout.prop(self, 'with_pathfinding')
        self.layout.prop(self, 'anchor')
        self.layout.prop(self, 'node')
        self.layout.prop(self, 'axes')

    def selection(self, context):
        draft = cues.draft_for(context.scene)
        ob = cues.selected(context, draft)
        if context.mode != 'OBJECT' or ob is None or not cues.editable_marker(draft, ob):
            raise ValueError('Select an editable AI cue in this scene.')
        context.view_layer.update()
        matrix = sample_matrix(draft, ob)
        return draft, ob, (ob.session_uid, draft.source, draft.tags_root, marker_index(ob), tuple(tuple(r) for r in matrix))

    def invoke(self, context, event):
        try:
            draft, _, self.original = self.selection(context)
            if self.create:
                return context.window_manager.invoke_props_dialog(self)
            entries = node_choices(draft)
            self.opened_frames = {index: binding.frame for index, binding in entries.items()}
            self.options = frame_items(draft, entries)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        from .cue_preview import controller
        try:
            draft, ob, current = self.selection(context)
            if getattr(self, 'original', current) != current:
                raise ValueError('The selected cue changed. Open the reference frame picker again.')
            self.original = current
            old = marker_index(ob)
            if self.create:
                entries = node_choices(draft, ob)
                frame = ai_spawn_frames.object_node(draft, self.anchor, self.node, self.axes, self.with_pathfinding, entries)
                new = next((i for i, b in entries.items() if b.frame == frame), tags.draft_selector(frame))
                if new >= DRAFT_FRAME:
                    with ai_frame_preview.frame_document(draft.id_data, Path(draft.source), Path(draft.tags_root)) as document:
                        pending = {index for index in entries if index >= DRAFT_FRAME}
                        table = tags.scenario_reference_frames.catalog(document)
                        additions = tuple(f for i in sorted(pending | {new}) if (f := tags.draft_frame(i)) not in table)
                        tags.scenario_reference_frames.validate_tail(table, table + additions)
                        tags.scenario_reference_frames.validate_additions(document, table, additions)
            else:
                new = int(self.frame)
            self.target_index = new
            if old == new:
                return {'FINISHED'}
            table = cues.load_frame_table(draft, new if new < DRAFT_FRAME else -1)
            entries = bindings(draft, tuple(sorted({old, new} - {-1})))
            if (new >= 0 and hasattr(self, 'opened_frames')
                    and (new not in entries or entries[new].frame != self.opened_frames.get(new))):
                raise ValueError('The selected object node changed. Open the reference frame picker again.')
            self.request = tuple((i, tags.frame_identity(table, i, table.frames)) for i in (old, new) if i >= 0)
            if any(i not in entries or entries[i].frame != frame for i, frame in self.request):
                raise ValueError('The saved cue reference frame has changed. Reload AI Placements.')
            from .. import game_view
            self.live = controller(context)
            if self.live is None:
                if getattr(game_view._live, 'sapien_sync', None) and game_view._live.scene == context.scene:
                    raise ValueError('Reconnect to the scenario or stop Live View to use its saved anchor pose.')
                return self.finish(context, {e.frame: e.rest for e in entries.values()})
            writer = self.live.state.get('cues')
            if not writer or Path(draft.source) != self.live.root / self.live.source:
                raise ValueError('Wait for this scenario’s cues to connect to Sapien.')
            from ...game.sapien_cues import sample_frames
            request = self.request
            self.future = self.live.session._submit_operation(lambda client, deadline: sample_frames(writer, request, deadline), timeout=6)
            self.timer = context.window_manager.event_timer_add(.06, window=context.window)
            context.window_manager.modal_handler_add(self)
            return {'RUNNING_MODAL'}
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def cancel(self, context):
        future = getattr(self, 'future', None)
        if future is not None:
            future.cancel()
        timer = getattr(self, 'timer', None)
        if timer is not None:
            context.window_manager.event_timer_remove(timer)
            self.timer = None

    def modal(self, context, event):
        if event.type == 'ESC':
            self.cancel(context)
            return {'CANCELLED'}
        if event.type != 'TIMER' or not self.future.done():
            return {'PASS_THROUGH'}
        self.cancel(context)
        try:
            from .cue_preview import controller
            if controller(context) is not self.live:
                raise ValueError('The Sapien session changed. Choose the cue frame again.')
            return self.finish(context, self.future.result())
        except (OSError, ReferenceError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def finish(self, context, transforms):
        draft, ob, current = self.selection(context)
        if current != self.original:
            raise ValueError('The selected cue changed. Choose its frame again.')
        if any(not transforms.get(frame) for _, frame in self.request):
            raise ValueError('The cue’s anchor pose is unavailable.')
        entries = bindings(draft, tuple(i for i, _ in self.request))
        if any(i not in entries or entries[i].frame != frame for i, frame in self.request):
            raise ValueError('The saved reference frame changed. Choose the cue frame again.')
        anchors = {i: transforms[frame] for i, frame in self.request}
        old, new = marker_index(ob), self.target_index
        row = next(c for c in cues.snapshot(context, draft).rows if c.uid == ob[cues.ROW])
        position, rotation = ai_frame_preview.reframe_pose(row.position, (*row.facing, row.roll), anchors.get(old), anchors.get(new))
        # A world-space empty has single-precision coordinates. On returning
        # to its saved node, retain the exact local offset if both positions
        # produce the very same coordinates on the source empty.
        prior = next((c for c in cues.decode(draft.baseline).rows if c.uid == row.uid), None)
        if prior and prior.frame == new:
            previous_position = prior.position
            if new >= 0:
                previous_position = anchors[new].point(previous_position, to_world=True)
            if old >= 0:
                previous_position = anchors[old].point(previous_position, to_world=False)
            expected = cues.marker_matrix(context.scene, previous_position, (0., 0., 0.)).translation
            if tuple(expected) == tuple(ob.matrix_basis.translation):
                position = prior.position
        parent = parent_for(draft, new)
        if parent:
            display(context.scene, parent, anchors[new])
        set_parent(ob, parent, cues.marker_matrix(context.scene, position, rotation))
        set_index(ob, new)
        cues.changed(context=context)
        return {'FINISHED'}
