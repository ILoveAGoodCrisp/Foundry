"""Send authored palette placement edits after a transform or undo."""
from pathlib import Path
import time


def changed(*, scene):
    from . import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    sampler = getattr(controller, 'neuticles', None)
    if sampler and not sampler.sampling and controller.view.scene == scene:
        sampler.changed()


class Sampler:
    def __init__(self, controller, editor=None, label='Particle emitters'):
        if editor is None:
            from .scenario import neuticles as editor
        self.controller = controller
        self.editor = editor
        self.label = label
        self.sampling = False
        self.restore()

    def restore(self):
        self.sent = None
        self.error = ''
        self.dirty = True
        self.due = 0.

    def retry(self):
        self.sent = None
        self.dirty = True
        self.due = 0.

    def changed(self):
        self.dirty = True
        self.due = time.monotonic() + .12

    def tick(self, context):
        if not self.dirty or time.monotonic() < self.due:
            return None
        if context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators):
            return None
        draft = self.editor.draft_for(context.scene)
        c = self.controller
        self.dirty = False
        if not draft or not draft.collection or Path(draft.source) != c.root / c.source:
            self.error = ''
            self.sent = None
            return None
        try:
            self.sampling = True
            edit = self.editor.collect(context, draft)
        except (OSError, ValueError, RuntimeError, ReferenceError) as exc:
            self.error = f'{self.label} pending: {exc}'
            self.sent = None
            return None
        finally:
            self.sampling = False
        if edit != self.sent:
            self.sent = edit
            return edit
        return None
