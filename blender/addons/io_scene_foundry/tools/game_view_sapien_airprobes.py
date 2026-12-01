"""Coalesce Blender airprobe edits before publishing them to Reach."""
import time

from .scenario import airprobes


def changed(scene):
    from . import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    sampler = getattr(controller, 'airprobes', None)
    if sampler is not None and controller.view.scene == scene:
        sampler.dirty = True
        sampler.due = time.monotonic() + .12


class Sampler:
    def __init__(self, controller):
        self.path = (controller.root / controller.source).resolve()
        self.restore()

    def restore(self):
        self.dirty, self.due = True, 0.
        self.sent, self.error = None, ''

    def tick(self, context):
        if not self.dirty or time.monotonic() < self.due:
            return None
        if context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators):
            return None
        self.dirty = False
        collection = airprobes.collection_for(context.scene, self.path)
        if collection is None:
            self.error, self.sent = '', None
            return None
        try:
            edit, _ = airprobes.collect(context, collection)
        except (ValueError, RuntimeError, ReferenceError) as exc:
            self.error = f'Airprobes pending: {exc}'
            self.sent = None
            return None
        if edit != self.sent:
            self.sent = edit
            return edit
        return None
