"""Publish edited location outlines after Blender finishes edits."""
from time import monotonic

from .scenario import named_locations


class Sampler:
    def __init__(self, controller):
        self.identity = str((controller.root / controller.source).resolve()), str(controller.root.resolve())
        self.original = None
        self.bound = False
        self.restore()

    def restore(self):
        self.dirty, self.due = True, 0.
        self.error, self.sent, self.shape = '', None, None
        self.preview = ''

    def tick(self, context):
        draft = named_locations.draft_for(context.scene)
        matches = draft and draft.collection and (draft.source, draft.root) == self.identity
        shape = (draft.collection.session_uid, len(draft.collection.objects)) if matches else None
        if shape != self.shape:
            self.dirty = True
            self.preview = ''
            self.shape = shape
        if not self.dirty or self.due > monotonic() or context.mode != 'OBJECT':
            return None
        if context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators):
            return None
        self.dirty = False
        try:
            if matches:
                edit = named_locations.edit_for(context, *self.identity, include_unchanged=True)
                if self.original is None:
                    self.original = edit[0]
            elif self.original is not None:
                edit = self.original, self.original
            else:
                return None
        except (OSError, RuntimeError, ValueError, ReferenceError) as exc:
            self.error = str(exc)
            self.sent = None
            return None
        if edit != self.sent and (self.bound or edit[0] or edit[1]):
            self.bound = True
            self.sent = edit
            return edit
        return None
