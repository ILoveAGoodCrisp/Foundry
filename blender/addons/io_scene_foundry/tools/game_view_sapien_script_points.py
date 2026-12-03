"""Coalesce script-point drags; sample only after an authored change."""
from pathlib import Path
import time


def changed(self=None, context=None):
    from . import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    sampler = getattr(controller, 'script_points', None)
    if sampler and not sampler.sampling and (context is None or context.scene == controller.view.scene):
        sampler.dirty = True
        sampler.due = time.monotonic()+.15


def preview_ready(context, index):
    from . import game_view
    from .scenario import script_points as ui
    controller = getattr(game_view._live, 'sapien_sync', None)
    if not controller or controller.failed or controller.view.scene != context.scene:
        return False
    draft = ui.draft_for(context.scene)
    return (draft is not None and draft.collection is not None
            and controller.script_points.preview_binding == (draft.collection.session_uid, ui.working_frame_layout(draft))
            and index in controller.script_points.previewed)


class Sampler:
    def __init__(self, controller):
        self.controller = controller
        self.restore()

    def restore(self):
        self.dirty = True
        self.due = 0.
        self.signature = self.sent = None
        self.error = ''
        self.sampling = False
        self.preview_at = 0.
        self.preview_offset = 0
        self.preview_binding = None
        self.previewed = set()

    def preview_request(self, context, now):
        from .scenario import script_points as ui, workspaces
        from ..game.sapien_reference_frames import MAX_QUERIES
        if now < self.preview_at or workspaces.mode(context.workspace) not in {'AI', 'MISSION'}:
            return None
        draft = ui.draft_for(context.scene)
        writer = self.controller.state.get('script_points')
        if (not draft or not draft.collection or not draft.collection.objects or ui.working_frame_layout(draft) == '[]'
                or writer is None or self.error):
            return None
        self.preview_at = now + .25
        if context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators):
            return None
        encoded = ui.working_frame_layout(draft)
        frames = ui.decode_frames(encoded)
        if (frames != writer.current_catalog.frames[:len(frames)] or Path(draft.source).resolve()
                != (self.controller.root / self.controller.source).resolve()):
            self.previewed.clear()
            return None
        used = {point.reference for point in writer.current_catalog.points.values() if not point.restriction}
        used.update(item.frame for item in writer.current_catalog.sets)
        indices = sorted({index for ob in draft.collection.objects if (index := ob.get(ui.FRAME)) is not None
                          and index in used and 0 <= index < len(frames)})
        if not indices:
            return None
        self.preview_offset %= len(indices)
        batch = indices[self.preview_offset:self.preview_offset + MAX_QUERIES]
        self.preview_offset += len(batch)
        return draft.collection.session_uid, encoded, tuple((index, frames[index]) for index in batch)

    def consume_preview(self, context, payload):
        from .scenario import script_points as ui
        from .scenario.script_point_frames import owns_helpers
        from mathutils import Matrix
        uid, encoded, requests, transforms = payload
        draft = ui.draft_for(context.scene)
        if (not owns_helpers(draft) or draft.collection.session_uid != uid or ui.working_frame_layout(draft) != encoded
                or context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators)):
            return
        if self.preview_binding != (uid, encoded):
            self.preview_binding = uid, encoded
            self.previewed.clear()
        self.previewed.difference_update(index for index, _ in requests)
        by_index = {index: transforms.get(frame) for index, frame in requests}
        for ob in draft.collection.objects:
            index = ob.get(ui.FRAME)
            if (index not in by_index or not ob.is_editable or ob.override_library
                    or len(ob.users_collection) != 1 or len(ob.users_scene) != 1):
                continue
            frame = by_index[index]
            if frame is not None:
                self.previewed.add(index)
            target = ui.frame_matrix(context.scene, frame) if frame is not None else Matrix.Diagonal((0., 0., 0., 1.))
            if any(abs(a-b) > 1e-6 for old, new in zip(ob.matrix_world, target) for a, b in zip(old, new)):
                ob.matrix_world = target

    def inspect(self, request, deadline):
        from ..game.sapien_reference_frames import sample
        writer = self.controller.state['script_points']
        try:
            transforms = sample(writer.session, writer.expected, (frame for _, frame in request[2]), deadline)
        except (OSError, ValueError, RuntimeError):
            transforms = {}
        return (*request, transforms)

    def tick(self, context):
        from .scenario import script_points as ui
        draft = ui.draft_for(context.scene)
        c = self.controller
        if not draft or not draft.collection or Path(draft.source).resolve() != (c.root/c.source).resolve():
            self.dirty = False
            return
        signature = (draft.revision, draft.baseline, draft.created, draft.layout, draft.base_identities,
                     draft.collection.session_uid, draft.frame_layout)
        if signature != self.signature:
            self.signature = signature; self.dirty = True
        if not self.dirty or time.monotonic() < self.due: return
        if context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators): return
        self.dirty = False; self.sampling = True
        try:
            edit = ui.live_edit(context, draft)
        except (ValueError, RuntimeError, ReferenceError) as exc:
            self.error = f'Script points pending: {exc}'
            return
        finally:
            self.sampling = False
        self.error = ''
        if edit != self.sent:
            self.sent = edit
            return edit
