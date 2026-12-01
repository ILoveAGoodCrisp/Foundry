"""Sample undoable scavenger drafts without an idle scan."""
from .scenario import scavenger


class Sampler:
    def __init__(self, controller):
        self.identity = str((controller.root / controller.source).resolve()), str(controller.root.resolve())
        self.original = None
        self.bound = False
        self.restore()

    def restore(self):
        self.dirty, self.error, self.sent = True, '', None

    def tick(self, context, *, placements_changed=False):
        if not self.dirty and not placements_changed:
            return None
        self.dirty = False
        draft = scavenger.draft_for(context.scene)
        if draft and (draft.source, draft.root) == self.identity:
            before = scavenger.tags.decode(draft.baseline)
            if self.original is None:
                self.original = before
            after = scavenger.wanted(draft)
        elif self.original is not None:
            before = after = self.original
        else:
            return None
        if not self.bound and not before and not after:
            return None
        self.bound = True
        edit = before, after
        if edit != self.sent or placements_changed:
            self.sent = edit
            return edit
        return None
