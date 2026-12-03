"""Coalesce player-start drags; sample only after an authored change."""
from pathlib import Path
import time


def changed(self=None, context=None, *, scene=None):
    from . import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    sampler = getattr(controller, 'players', None)
    scene = scene if scene is not None else getattr(context, 'scene', None)
    if sampler and not sampler.sampling and (scene is None or scene == controller.view.scene):
        sampler.dirty = True
        sampler.due = time.monotonic()+.15


class Sampler:
    def __init__(self, controller):
        self.controller = controller
        self.restore()

    def restore(self):
        self.signature = None
        self.sampling = False
        self.retry()

    def retry(self):
        self.dirty = True
        self.due = 0.
        self.sent = None
        self.error = ''

    def tick(self, context):
        from .scenario import players as ui
        draft = ui.draft_for(context.scene)
        c = self.controller
        if not draft or not draft.collection or Path(draft.source).resolve() != (c.root/c.source).resolve():
            self.dirty = False
            return
        signature = draft.revision, draft.baseline, draft.layout, draft.collection.session_uid
        if signature != self.signature:
            self.signature = signature; self.dirty = True
        if not self.dirty or time.monotonic() < self.due: return
        if context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') or op.bl_idname in {
                'VIEW3D_OT_fly', 'VIEW3D_OT_walk', 'VIEW3D_OT_navigate'} for op in context.window.modal_operators): return
        self.dirty = False; self.sampling = True
        try:
            edit = ui.live_edit(context, draft)
        except (ValueError, RuntimeError, ReferenceError) as exc:
            self.error = f'Player definitions pending: {exc}'
            return
        finally:
            self.sampling = False
        if edit != self.sent:
            self.error = ''
            self.sent = edit
            return edit
