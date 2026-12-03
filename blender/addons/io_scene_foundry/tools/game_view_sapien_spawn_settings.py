"""Collect changed Reach scenario settings on the Blender thread."""
from time import monotonic

from .scenario import spawn_settings


class Sampler:
    def __init__(self, controller):
        self.identity = str((controller.root / controller.source).resolve()), str(controller.root.resolve())
        self.original = None
        self.restore()

    def restore(self):
        self.dirty, self.sent, self.error = True, None, ''
        self.due = 0.

    def tick(self, context):
        if not self.dirty or self.due > monotonic():
            return None
        self.dirty = False
        try:
            edit = spawn_settings.edit_for(context, *self.identity, include_unchanged=True, live_only=True)
            if edit is None:
                if self.original is None:
                    return None
                edit = spawn_settings.tags.Edit(self.original, self.original)
            elif self.original is None:
                self.original = edit.before
        except (ReferenceError, RuntimeError, ValueError) as exc:
            self.sent = None
            self.error = str(exc)
            return None
        if edit != self.sent:
            self.sent = edit
            return edit
        return None
