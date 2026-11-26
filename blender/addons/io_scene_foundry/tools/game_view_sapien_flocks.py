"""Sample authored flock changes after a property edit or completed drag."""
from pathlib import Path
import time


def changed(self=None, context=None, *, scene=None):
    from . import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    sampler = getattr(controller, 'flocks', None)
    scene = scene if scene is not None else getattr(context, 'scene', None)
    if sampler and not sampler.sampling and (scene is None or controller.view.scene == scene):
        sampler.dirty = True
        sampler.due = time.monotonic()+.12


class Sampler:
    def __init__(self, controller):
        self.controller = controller
        self.restore()

    def restore(self):
        self.dirty = True
        self.due = 0.
        self.signature = self.sent = self.runtime = None
        self.error = ''
        self.sampling = False

    def retry(self):
        self.sent = None
        self.dirty = True
        self.due = 0.

    def tick(self, context):
        from .scenario import flocks
        draft = flocks.draft_for(context.scene)
        c = self.controller
        if not draft or not draft.collection or Path(draft.source) != c.root/c.source:
            self.dirty = False
            self.signature = self.sent = self.runtime = None
            self.error = ''
            return None
        signature = draft.baseline, draft.collection.session_uid
        if self.signature != signature:
            self.signature, self.dirty = signature, True
        if not self.dirty or time.monotonic() < self.due:
            return None
        if context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators):
            return None
        self.dirty = False
        self.sampling = True
        try:
            edit = flocks.collect(context, draft)
        except (OSError, ValueError, RuntimeError, ReferenceError) as exc:
            self.error = f'Flocks pending: {exc}'
            return None
        finally:
            self.sampling = False
        if edit != self.sent:
            self.sent = edit
            self.runtime = None
            return edit
        return None
