"""Coalesce navigation edits and share anchor samples with the viewport."""
from dataclasses import dataclass
from pathlib import Path
import time


def changed(_self=None, context=None):
    from . import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    if controller is not None and (context is None or context.scene == controller.view.scene):
        controller.navigation.dirty = True
        controller.navigation.due = time.monotonic()+.15


@dataclass(frozen=True)
class FrameRequest:
    generation: int
    session: tuple
    editor: tuple | None
    editor_frames: tuple
    overlay: tuple | None
    overlay_frames: tuple
    frames: tuple
    grounded: tuple = ()


class Sampler:
    def __init__(self, controller):
        self.controller = controller
        self.dirty = True
        self.due = self.next_scan = 0.
        self.signature = self.sent = None
        self.error = ''
        self.preview_at = 0.
        self.preview_offset = 0
        self.preview_session = None
        self.preview_generation = 0
        self.overlay_key = None
        self.overlay_frames = ()
        self.transforms = {}
        self.projection_owner = object()
        self.projection_revision = 0
        self.moving_surfaces = {}

    def reset_preview(self):
        self.preview_at = 0.
        self.preview_offset = 0
        self.preview_generation += 1
        self.overlay_key = None
        self.overlay_frames = ()
        self.transforms.clear()
        self.projection_revision += 1

    def projection(self, key):
        view = self.controller.view
        if key == self.overlay_key and self.preview_session == (view.map, view.connections) and self.transforms:
            return (self.projection_owner, self.projection_revision), self.transforms

    def preview_request(self, context, now):
        from .scenario import navigation_edit as ui, objectives, workspaces
        from ..game.sapien_reference_frames import MAX_QUERIES
        from ..tags.scenario_reference_frames import Frame
        c = self.controller
        mode = workspaces.mode(context.workspace)
        if mode not in {'AI', 'OBJECTIVES'} or now < self.preview_at or 'navigation' not in c.state:
            return None
        if any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators):
            return None
        self.preview_at = now + .25
        session = c.view.map, c.view.connections
        if self.preview_session != session:
            self.reset_preview()
            self.preview_session = session
            self.preview_at = now + .25
        source = (c.root / c.source).resolve()
        overlay = objectives.reference_overlay(context) if context.space_data.overlay.show_overlays else None
        if overlay is not None and Path(overlay.source).resolve() != source:
            overlay = None
        key = overlay.key if overlay is not None else None
        if self.overlay_key != key:
            self.overlay_key = key
            self.overlay_frames = overlay.frames() if overlay is not None else ()
            self.preview_offset = 0
            self.transforms.clear()
            self.projection_revision += 1

        draft = ui.draft_for(context.scene)
        editor, bindings, grounded = None, [], set()
        if (mode == 'AI' and draft and draft.collection and draft.active and Path(draft.source).resolve() == source):
            editor = draft.collection.session_uid, draft.baseline, draft.changes
            for index, record in ui.preview_frame_records(draft).items():
                frame = Frame.decode(bytes.fromhex(record))
                try:
                    frame.validate()
                except ValueError:
                    continue
                bindings.append((int(index), frame))
            change = ui.display_data(draft.changes).get(draft.active, {})
            changes = change.get('points', {})
            for row, point in ui.display_data(draft.baseline).get('points', {}).items():
                patch = changes.get(row, {})
                if patch.get('flags', {}).get('ground point', point['flags']['ground point']):
                    grounded.add(patch.get('frame', {}).get('index', point.get('reference', -1)))
            for point in change.get('added', {}).values():
                if point.get('frame') and point['flags']['ground point']:
                    grounded.add(point['frame']['index'])
        frames = tuple(dict.fromkeys([frame for _, frame in bindings] + list(self.overlay_frames)))
        if not frames:
            return None
        self.preview_offset %= len(frames)
        batch = frames[self.preview_offset:self.preview_offset + MAX_QUERIES]
        self.preview_offset += len(batch)
        sampled = set(batch)
        return FrameRequest(self.preview_generation, session, editor,
                            tuple((index, frame) for index, frame in bindings if frame in sampled), key,
                            tuple(frame for frame in self.overlay_frames if frame in sampled), batch,
                            tuple(frame for index, frame in bindings if index in grounded and frame in sampled))

    def inspect(self, request, deadline):
        from ..game.sapien_reference_frames import sample
        writer = self.controller.state['navigation']
        try:
            transforms = sample(writer.session, writer.expected, request.frames, deadline)
        except (OSError, ValueError, RuntimeError):
            transforms = {}
        from ..tags.scenario_floor_points import has_moving_surface
        walkable = set()
        for frame in request.grounded:
            if frame not in transforms:
                continue
            key = request.session, frame
            if key not in self.moving_surfaces:
                self.moving_surfaces[key] = has_moving_surface(writer.document, frame)
            if self.moving_surfaces[key]:
                walkable.add(frame)
        return request, transforms, walkable

    def consume_preview(self, context, payload):
        from .scenario import navigation_edit as ui, navigation_outline, objectives, script_points
        request, transforms, walkable = payload
        view = self.controller.view
        if request.generation != self.preview_generation or request.session != (view.map, view.connections):
            return
        if request.overlay_frames and (overlay := objectives.reference_overlay(context)) is not None and overlay.key == request.overlay:
            changed = False
            for frame in request.overlay_frames:
                old, new = self.transforms.get(frame), transforms.get(frame)
                if old == new:
                    continue
                if new is None:
                    self.transforms.pop(frame, None)
                else:
                    self.transforms[frame] = new
                changed = True
            if changed:
                self.projection_revision += 1
                view.area.tag_redraw()
        if request.editor is None or not request.editor_frames:
            return
        draft = ui.draft_for(context.scene)
        if not draft or not draft.collection or (draft.collection.session_uid, draft.baseline, draft.changes) != request.editor:
            return
        by_index = dict(request.editor_frames)
        by_record = {frame.pack().hex(): frame for _, frame in request.editor_frames}
        visible, moving = {}, set()
        for helper in draft.collection.objects:
            index = helper.get(ui.FRAME)
            record = helper.get(ui.FRAME_RECORD)
            definition = by_record.get(record) if record else by_index.get(index)
            if definition is not None:
                transform = transforms.get(definition)
                visible[helper.session_uid] = transform is not None
                if transform is None:
                    continue
                if definition in walkable:
                    moving.add(helper.session_uid)
                matrix = script_points.frame_matrix(context.scene, transform)
                if any(abs(a-b) > 1e-6 for old, new in zip(helper.matrix_world, matrix) for a, b in zip(old, new)):
                    helper.matrix_world = matrix
        ui.frame_visibility(context, draft.collection, visible, moving=moving)
        navigation_outline.update_curve(context, draft.collection)

    def clear_preview(self, context):
        from .scenario import navigation_edit as ui, navigation_outline
        self.reset_preview()
        draft = ui.draft_for(context.scene)
        if draft and draft.collection and draft.active and ui.preview_frame_records(draft):
            ui.frame_visibility(context, draft.collection)
            navigation_outline.update_curve(context, draft.collection)

    def restore(self):
        self.dirty = True
        self.due = self.next_scan = 0.
        self.signature = self.sent = None
        self.error = ''
        self.reset_preview()

    def tick(self, context):
        from .scenario import navigation_edit as ui
        from ..tags.scenario_navigation import Edit
        draft = ui.draft_for(context.scene)
        c = self.controller
        if (not draft or not draft.source or not draft.revision
                or Path(draft.source).resolve() != (c.root/c.source).resolve()
                or Path(draft.tags_root).resolve() != c.root.resolve()):
            self.dirty = False
            return
        now = time.monotonic()
        # Count-only fallback catches ordinary Delete without walking all rows.
        signature = (draft.source, draft.revision, draft.changes, draft.active, draft.baseline, draft.removed,
                     len(draft.collection.objects) if draft.collection else 0)
        if signature != self.signature:
            self.signature = signature
            self.dirty = True
        if not self.dirty or now < self.due: return
        if any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators): return
        self.dirty = False
        try:
            edit = Edit(draft.revision, ui.collect_changes(context, draft))
        except (ValueError, RuntimeError, ReferenceError) as exc:
            self.error = f'Navigation pending: {exc}'
            return
        if edit == self.sent: return
        self.sent = edit
        self.error = ''
        return edit
