"""Coalesce Blender airprobe edits before publishing them to Reach."""
import time

from .scenario import airprobes, save_history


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
        self.root = controller.root
        self.baseline = None
        self.epoch = None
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
        if collection is None and self.baseline is None:
            return None
        try:
            epoch = save_history.epoch(context.scene, self.path)
            if collection is not None:
                edit, _ = airprobes.collect(context, collection)
                self.baseline = edit.before
            else:
                # Undoing the first placement probe also removes its imported collection.
                if epoch != self.epoch:
                    with airprobes.source_document(context.scene, self.path, self.root) as doc:
                        self.baseline = airprobes.tags.read(doc)
                edit = airprobes.tags.Edit(self.baseline, self.baseline)
            self.epoch = epoch
        except (OSError, ValueError, RuntimeError, ReferenceError) as exc:
            self.error = f'Airprobes pending: {exc}'
            self.sent = None
            return None
        if edit != self.sent:
            self.sent = edit
            return edit
        return None
