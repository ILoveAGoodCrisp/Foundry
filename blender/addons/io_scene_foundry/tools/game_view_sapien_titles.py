"""Sample the title draft only on change or after Blender history restores it."""
import time

from .scenario import titles


class Sampler:
    def __init__(self, controller):
        root = controller.root
        self.identity = str((root / controller.source).resolve()), str(root.resolve())
        self.original = None
        self.restore()

    def restore(self):
        self.dirty, self.error, self.sent = True, '', None
        self.due = 0.

    def changed(self):
        self.dirty = True
        self.due = time.monotonic() + .12

    def tick(self, context):
        if not self.dirty or time.monotonic() < self.due:
            return None
        self.dirty = False
        draft = titles.draft_for(context.scene)
        if draft and (draft.source, draft.root) == self.identity:
            before = titles.tags.Catalog.decode(draft.baseline)
            translation = titles.chapter_edit(draft)
            if self.original is None:
                initial_text = titles.chapter.Edit(translation.baseline, ()) if translation is not None else None
                self.original = titles.tags.Edit(before, before, initial_text)
            edit = titles.tags.Edit(before, titles.wanted(draft), translation)
        elif self.original is not None:
            edit = self.original
        else:
            return None
        if edit != self.sent:
            self.sent = edit
            return edit
        return None
