"""Attach Reach starting points and formations to scenario object nodes."""
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path
from types import SimpleNamespace

import bpy

from ...tags import scenario_ai_edits as edits
from ...tags.backend import read_only_tags
from ...tags.scenario_attachment_markers import Catalog
from ...tags.scenario_floor_points import placement_surface_nodes
from . import ai, ai_authoring as editor, ai_frame_preview, spawn_formations


@lru_cache(maxsize=4)
def saved_frames(scene, path, root, stamp, indices=None):
    with ai_frame_preview.frame_document(scene, path, root) as document:
        if indices is None:
            indices = range(len(edits.reference_frames.catalog(document)))
        bindings = ai_frame_preview.read(document, [(i, -1) for i in indices], scene=scene)
    return {i: binding for (i, _), binding in bindings.items()}


@lru_cache(maxsize=4)
def draft_indices(data):
    return tuple(sorted({row['frame'] for row, _ in edits.draft_frame_rows(json.loads(data))})) if data else ()


def shared_frames(scene, owners, *, include_cues=True):
    from . import cue_frames, cues, jump_hint_frames, jump_hints, navigation_edit, patrols, script_points
    for other in (script_points.draft_for(scene), patrols.draft_for(scene)):
        if other and (other.source, other.tags_root) == owners and other.frame_layout:
            yield from script_points.decode_frames(other.frame_layout)
    nav = navigation_edit.draft_for(scene)
    if nav and (nav.source, nav.tags_root) == owners and nav.changes:
        for binding in navigation_edit.tags.frame_bindings(navigation_edit.display_data(nav.changes)):
            if binding['index'] >= edits.reference_frames.MAX_FRAMES:
                yield navigation_edit.tags.binding_frame(binding)
    cue_draft = cues.draft_for(scene)
    if include_cues and cue_draft and (cue_draft.source, cue_draft.tags_root) == owners:
        yield from cue_frames.pending_frames(cue_draft)
    hints = jump_hints.draft_for(scene)
    if hints and hints.collection and (hints.source, hints.tags_root) == owners:
        for ob in hints.collection.objects:
            if jump_hint_frames.LOCAL in ob:
                data = jump_hint_frames.sample(ob)
                for index, frame in zip(data.references, jump_hint_frames.records(data)):
                    if index >= edits.reference_frames.DRAFT_FRAME and frame is not None:
                        yield frame
        if hints.wells and hints.well_baseline != hints.wells:
            yield from jump_hints.well_hints.tags.draft_frames(navigation_edit.display_data(hints.wells))
    objectives = getattr(scene, 'nwo_objective_draft', None)
    if objectives and objectives.pending and (objectives.source, objectives.tags_root) == owners:
        for objective in objectives.objectives:
            if objective.deleted:
                continue
            for task in objective.tasks:
                if not task.deleted:
                    for point in json.loads(task.directions) or ():
                        frame = edits.reference_frames.draft_frame(point['frame'])
                        if frame and frame.pack().hex() == point['binding']:
                            yield frame


def other_editor_frames(scene, owners, *, include_cues=True):
    yield from shared_frames(scene, owners, include_cues=include_cues)
    ai = getattr(scene, 'nwo_ai_authoring', None)
    if ai and (ai.source, ai.root) == owners:
        yield from (edits.draft_frame(i) for i in draft_indices(ai.data))


def validate_pending_target(context, state, key, target):
    draft = context.scene.nwo_ai_authoring
    with ai_frame_preview.frame_document(context.scene, Path(draft.source), Path(draft.root)) as document:
        table = edits.reference_frames.catalog(document)
        pending = {frame for row, frame in edits.draft_frame_rows(state) if row['key'] != key}
        pending.update(shared_frames(draft.id_data, (draft.source, draft.root)))
        pending.add(target)
        additions = tuple(sorted(pending.difference(table), key=edits.draft_selector))
        edits.reference_frames.validate_tail(table, table + additions)
        edits.reference_frames.validate_additions(document, table, additions)


def choices(draft, extra=()):
    if not draft.source or not draft.root:
        return {}
    path = Path(draft.source)
    scene = draft.id_data
    import blam_tags
    try:
        root, stamp = Path(draft.root), ai_frame_preview.source_stamp(scene, path)
        saved = saved_frames(scene, path, root, stamp)
        candidates = set(shared_frames(scene, (draft.source, draft.root))).difference(b.frame for b in saved.values())
        pending = tuple(sorted(set(draft_indices(draft.data)).union(extra, map(edits.draft_selector, candidates))))
        return saved | saved_frames(scene, path, root, stamp, pending) if pending else saved
    except blam_tags.BlamTagsError as exc:
        raise ValueError('The saved scenario reference frames could not be read.') from exc


@lru_cache(maxsize=4)
def anchor_catalog(scene, path, root, stamp):
    with ai_frame_preview.frame_document(scene, path, root) as doc:
        anchors = edits.reference_frames.placement_anchors(doc)
        counts = Counter(entry[3] for entry in anchors.values())
        choices = {name if counts[name] == 1 else f'{name} ({identity.encode()})': (identity, definition)
                   for identity, _, definition, name in anchors.values()}
        surfaces = {}
        for owner, node in placement_surface_nodes(doc, anchors) or ():
            surfaces.setdefault(owner, set()).add(node)
        return dict(sorted(choices.items(), key=lambda entry: entry[0].casefold())), Catalog(doc), surfaces


def anchors(draft):
    import blam_tags
    path = Path(draft.source)
    try:
        root = draft.tags_root if hasattr(draft, 'tags_root') else draft.root
        return anchor_catalog(draft.id_data, path, Path(root), ai_frame_preview.source_stamp(draft.id_data, path))
    except blam_tags.BlamTagsError as exc:
        raise ValueError('The scenario anchor objects could not be read.') from exc


def anchor_nodes(draft, name, *, with_pathfinding=False):
    choices, models, surfaces = anchors(draft)
    if name not in choices:
        raise ValueError('Choose a crate, giant or machine from the anchor search.')
    identity, definition = choices[name]
    with read_only_tags():
        try:
            nodes = models.get(definition)['node_names']
        except (OSError, models.api.BlamTagsError) as exc:
            raise ValueError(f'The model nodes for {name} could not be read.') from exc
    return identity, {f'{index}: {node}': index for index, node in enumerate(nodes)
                      if not with_pathfinding or index in surfaces.get(identity.key, ())}


def object_node(draft, anchor, node_name, axes, with_pathfinding, entries):
    owner, nodes = anchor_nodes(draft, anchor, with_pathfinding=with_pathfinding)
    node = node_name or next(iter(nodes), None)
    if node not in nodes:
        raise ValueError('Choose a node from the anchor’s render model.')
    return edits.reference_frames.for_node(owner, nodes[node], axes, (entry.frame for entry in entries.values()))


NODE_AXES = (('AUTO', 'Automatic', 'Reuse the node’s existing projection when unique, otherwise use X Y Z'),
             *((str(i), ' '.join('XYZ'[a] for a in order), '') for i, order in enumerate(edits.reference_frames.PROJECTIONS)))


def search_anchor(self, context, text):
    try:
        if context is None:
            return ()
        objects, _, surfaces = anchors(self.anchor_draft(context))
        return tuple(name for name, (owner, _) in objects.items() if not self.with_pathfinding or owner.key in surfaces)
    except (OSError, RuntimeError, ValueError):
        return ()


def search_node(self, context, text):
    try:
        return tuple(anchor_nodes(self.anchor_draft(context), self.anchor, with_pathfinding=self.with_pathfinding)[1]) if context else ()
    except (OSError, RuntimeError, ValueError):
        return ()


def frame_items(self, context):
    try:
        entries = choices(context.scene.nwo_ai_authoring)
    except (AttributeError, ImportError, OSError, RuntimeError, ValueError):
        entries = {}
    options = []
    next_number = edits.reference_frames.MAX_FRAMES + 1
    for index, binding in entries.items():
        owner = binding.owner_name or f'Object {binding.frame.object_id.uid:08X}'
        node = binding.node_name or f'Node {binding.frame.node}'
        axes = ''.join('XYZ'[a] for a in binding.frame.projection)
        label = f'{index if index < edits.DRAFT_FRAME else "Unsaved"} · {owner} / {node} · {axes}'
        # RNA stores enum numbers as signed ints. The string identifier carries
        # the complete draft frame; only this dialog needs the temporary number.
        if index >= edits.DRAFT_FRAME:
            options.append((str(index), label, 'Use this object node', next_number))
            next_number += 1
        else:
            options.append((str(index), label, 'Use this object node'))
    prompt = 'Choose a reference frame' if options else 'No reference frames'
    return editor.enum_items([('NONE', prompt, ''), *options])


@dataclass(frozen=True)
class Spawn:
    key: str
    bsp: int
    frame: int
    binding: tuple
    position: tuple
    rotation: tuple
    scene: int
    marker: int
    source: str
    root: str


def selected(context, state, owner_id, marker_id):
    draft = context.scene.nwo_ai_authoring
    if not state or not draft.source or not draft.root:
        raise ValueError('Load AI Placements for this scenario first.')
    owner = editor.active(context) if owner_id else None
    if owner_id and (owner is None or str(owner.session_uid) != owner_id):
        raise ValueError('Select the original squad or cell again.')
    marker = editor.inspected_spawn(context) if owner else context.object
    if (marker is None or not marker.is_editable or len(marker.users_scene) != 1 or context.mode != 'OBJECT'
            or marker_id and str(marker.session_uid) != marker_id or not editor.belongs_to_draft(marker.nwo, draft)):
        raise ValueError('Select an editable starting point or formation in this scenario.')
    key = marker.nwo.get(editor.KEY)
    if marker.nwo.get('scenario_ai_kind') == 'FORMATION':
        _, row = spawn_formations.entry(context, marker, state)
    elif editor.editable_start(marker, draft):
        row = next((p for s in state['squads'] if s['key'] == marker.nwo_ai_point.squad
                    for p in s['points'] if p['key'] == key), None)
    else:
        row = None
    if row is None:
        raise ValueError('The selected spawn is missing from this AI draft.')
    binding = tuple(row.get('pose_frame') or ())
    index = edits.spawn_frame(row)
    if (type(index) is not int or index < -1 or bool(marker.nwo.get('scenario_ai_local_frame')) != (index >= 0)
            or index >= 0 and (len(binding) != 3 or binding[0] != index) or index < 0 and binding):
        raise ValueError('Reload AI Placements to resolve the original spawn frame.')
    bsp = binding[1] if binding else row['fields'].get('structure bsp')
    if bsp is None:
        bsp = json.loads(marker.nwo.get('scenario_ai_metadata', '{}')).get('structure bsp', -1)
    position, rotation = (row['position'], row['rotation']) if binding else ai.sample_spawn(marker, context)
    return marker, row, Spawn(key, bsp, index, binding, tuple(position), tuple(rotation), context.scene.session_uid,
                              marker.session_uid, draft.source, draft.root)


class NWO_OT_AISpawnFrame(bpy.types.Operator):
    bl_idname = 'nwo.ai_spawn_frame'
    bl_label = 'Set Spawn Reference Frame'
    bl_description = 'Attach the spawn to an existing frame or choose a new object node, preserving its world pose'
    bl_options = {'UNDO', 'INTERNAL'}
    owner_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    marker_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    detach: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    frame: bpy.props.EnumProperty(name='Reference Frame', items=frame_items, options={'SKIP_SAVE'})
    create: bpy.props.BoolProperty(name='Choose Object Node', options={'SKIP_SAVE'})
    with_pathfinding: bpy.props.BoolProperty(name='Only Nodes with Saved Pathfinding', options={'SKIP_SAVE'},
        description='Limit the object and model node searches to placements with saved moving-surface references')
    anchor: bpy.props.StringProperty(name='Anchor Object', search=search_anchor, options={'SKIP_SAVE'})
    node: bpy.props.StringProperty(name='Model Node', search=search_node, options={'SKIP_SAVE'},
                                  description='Leave blank to use the first model node')
    axes: bpy.props.EnumProperty(name='Node Axes', default='AUTO', options={'SKIP_SAVE'},
        items=NODE_AXES)
    at_cursor: bpy.props.BoolProperty(name='Move to 3D Cursor', options={'SKIP_SAVE'})

    def invoke(self, context, event):
        try:
            _, _, self.original = selected(context, editor.data(context), self.owner_id, self.marker_id)
            if not self.detach:
                entries = choices(context.scene.nwo_ai_authoring)
                self.opened_choices = tuple((i, binding.frame) for i, binding in entries.items())
                if not entries:
                    self.create = True
                if self.original.frame in entries:
                    self.frame = str(self.original.frame)
        except (ImportError, ValueError, OSError, RuntimeError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        if self.detach:
            return self.execute(context)
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        self.layout.prop(self, 'create')
        if self.create:
            self.layout.prop(self, 'with_pathfinding')
            self.layout.prop(self, 'anchor')
            self.layout.prop(self, 'node')
            self.layout.prop(self, 'axes')
        else:
            self.layout.prop(self, 'frame')
        self.layout.prop(self, 'at_cursor')
        if self.create and self.anchor or not self.create and self.frame and self.frame != 'NONE':
            try:
                draft = context.scene.nwo_ai_authoring
                if self.create:
                    index = edits.draft_selector(self.object_node(draft))
                    binding = choices(draft, (index,)).get(index)
                else:
                    binding = choices(draft).get(int(self.frame))
            except (ImportError, OSError, RuntimeError, ValueError):
                binding = None
            if binding and binding.moving_surface is False:
                self.layout.label(text='AI may spawn elsewhere. This node has no saved pathfinding surface.', icon='INFO')

    def anchor_draft(self, context):
        return context.scene.nwo_ai_authoring

    def object_node(self, draft):
        return object_node(draft, self.anchor, self.node, self.axes, self.with_pathfinding, choices(draft))

    def execute(self, context):
        try:
            state = editor.data(context)
            _, _, spawn = selected(context, state, self.owner_id, self.marker_id)
            if getattr(self, 'original', spawn) != spawn:
                raise ValueError('The spawn changed. Reopen its reference frame editor.')
            draft = context.scene.nwo_ai_authoring
            entries = choices(draft)
            if self.detach:
                index = -1
            elif self.create:
                frame = self.object_node(draft)
                index = next((i for i, b in entries.items() if b.frame == frame), edits.draft_selector(frame))
                if index >= edits.DRAFT_FRAME:
                    entries = choices(draft, (index,))
            else:
                if (hasattr(self, 'opened_choices')
                        and tuple((i, binding.frame) for i, binding in entries.items()) != self.opened_choices):
                    raise ValueError('The reference frame list changed. Reopen the picker.')
                index = int(self.frame) if self.frame and self.frame != 'NONE' else None
            if index is None or index >= 0 and index not in entries:
                raise ValueError('Choose an existing scenario frame.')
            if spawn.frame == index and not self.at_cursor:
                return {'FINISHED'}
            source, target = entries.get(spawn.frame), entries.get(index)
            if target and index >= edits.DRAFT_FRAME:
                validate_pending_target(context, state, spawn.key, target.frame)
            if spawn.binding and (not source or source.frame.pack().hex() != spawn.binding[2]):
                raise ValueError('The original frame changed on disk. Reload AI Placements.')
            self._request = spawn, index, source, target
            from .patrols import world
            self._cursor = tuple(world(context, context.scene.cursor.location)) if self.at_cursor else None
            self._live = editor.live_controller(context)
            if self._live is None:
                from .. import game_view
                view = game_view._live
                if view and view.scene == context.scene and getattr(view, 'sapien_sync', None) is not None:
                    raise ValueError('Reconnect Sapien or close Live View to use the saved anchor pose.')
                transforms = {b.frame: b.rest for b in (source, target) if b}
                if None in transforms.values():
                    raise ValueError('Open this scenario in Sapien Live View to resolve the anchor pose.')
                return self.finish_edit(context, transforms)
            controller = self._live
            if (controller.root / controller.source != Path(draft.source) or 'ai' not in controller.state
                    or controller.root != Path(draft.root)):
                raise ValueError('Wait for this scenario’s AI placements to connect to Sapien.')
            frames = tuple(b.frame for b in (source, target) if b)
            def resolve(client, deadline):
                from ...game import sapien_reference_frames as live
                from ...game.sapien_ai import live_spawn_frame
                writer = controller.state['ai']
                writer.check()
                table, _, _ = live.read_table(writer)
                for slot, binding in ((spawn.frame, source), (index, target)):
                    if binding:
                        if slot >= edits.DRAFT_FRAME and binding.frame not in table:
                            if binding is target:
                                edits.reference_frames.validate_tail(table, (*table, binding.frame))
                                edits.reference_frames.validate_additions(writer.document, table, (binding.frame,))
                        else:
                            live_spawn_frame(table, [slot, spawn.bsp, binding.frame.pack().hex()])
                return live.sample(writer.session, writer.expected, frames, deadline, require_anchor=True)
            self._future = controller.session._submit_operation(resolve, timeout=8)
            self._timer = context.window_manager.event_timer_add(.08, window=context.window)
            context.window_manager.modal_handler_add(self)
            return {'RUNNING_MODAL'}
        except (ImportError, OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def cancel(self, context):
        future = getattr(self, '_future', None)
        if future is not None:
            future.cancel()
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
            if editor.live_controller(context) is not self._live:
                raise ValueError('The Sapien session changed before the spawn frame was assigned.')
            return self.finish_edit(context, self._future.result())
        except (OSError, RuntimeError, ValueError, ReferenceError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def finish_edit(self, context, transforms):
        spawn, index, source, target = self._request
        state = deepcopy(editor.data(context))
        marker, row, current = selected(context, state, self.owner_id, self.marker_id)
        if spawn != current:
            raise ValueError('The selected spawn changed. Choose its frame again.')
        draft = context.scene.nwo_ai_authoring
        if not self.detach and self.create and self.object_node(draft) != target.frame:
            raise ValueError('The selected model node changed. Choose its reference frame again.')
        entries = choices(draft, (index,) if index >= edits.DRAFT_FRAME else ())
        for slot, binding in ((spawn.frame, source), (index, target)):
            if binding and (entries.get(slot) != binding or not transforms.get(binding.frame)):
                raise ValueError('The spawn’s anchor is unavailable or has changed.')
        old = transforms[source.frame] if source else None
        new = transforms[target.frame] if target else None
        position, rotation = ai_frame_preview.reframe_pose(spawn.position, spawn.rotation, old, new)
        if self._cursor is not None:
            position = new.point(self._cursor, to_world=False) if new else self._cursor
        row.update(position=list(position), rotation=list(rotation), frame=index)
        if target:
            row['pose_frame'] = [index, spawn.bsp, target.frame.pack().hex()]
        else:
            row.pop('pose_frame', None)
        edits.validate_pose(row)
        encoded = edits.encode(state)
        pose = SimpleNamespace(position=position, rotation=rotation)
        world = ai.spawn_matrix(pose, context.scene.nwo)
        previous_basis = marker.matrix_basis.copy()
        marker.matrix_world = world
        if target is None and (marker.parent or marker.constraints or marker.animation_data):
            context.view_layer.update()
            actual = marker.evaluated_get(context.evaluated_depsgraph_get()).matrix_world
            if any(not edits.equal(tuple(a), tuple(b)) for a, b in zip(actual, world)):
                marker.matrix_basis = previous_basis
                raise ValueError('The marker’s parent, constraints or animation prevent it from taking the detached pose.')
        marker.nwo['scenario_ai_rotation'] = rotation
        if target:
            owner = editor.active(context)
            if not editor.spawn_in_owner(context, owner, marker):
                owner = next((c for c in marker.users_collection if editor.spawn_in_owner(context, c, marker)), None)
            if owner:
                if not self.owner_id and not spawn.binding:
                    editor.activate(context, owner)
                owner.nwo_ai_group.inspected_spawn = marker
        ai.set_frame_visibility(context, marker, target is not None)
        context.scene.nwo_ai_authoring.data = encoded
        return {'FINISHED'}


def draw(layout, marker, inspector):
    row = layout.row(align=True)
    for detach in (False, True) if marker.nwo.get('scenario_ai_local_frame') else (False,):
        op = row.operator('nwo.ai_spawn_frame', text='Detach' if detach else 'Set Reference Frame',
                          icon='UNLINKED' if detach else 'CON_CHILDOF')
        op.owner_id = str(inspector.session_uid) if inspector else ''
        op.marker_id, op.detach = str(marker.session_uid), detach
