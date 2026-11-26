"""Sample cubemap markers on the Blender thread for the Sapien worker."""
import time

from .scenario import cubemaps


def changed(scene):
    from . import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    sampler = getattr(controller, 'cubemaps', None)
    if sampler and controller.view.scene == scene:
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
        collection = cubemaps.collection_for(context.scene, self.path)
        if collection is None:
            self.error, self.sent = '', None
            return None
        try:
            before, after, indices, _ = cubemaps.collect(context, collection)
        except (ValueError, RuntimeError, ReferenceError) as exc:
            self.error = f'Cubemap points pending: {exc}'
            self.sent = None
            return None
        edit = before, after, indices
        if edit != self.sent:
            self.sent = edit
            return edit
        return None
