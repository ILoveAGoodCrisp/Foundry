"""Sample boundary settings and compiled edits when their scene state changes."""
from dataclasses import dataclass
from pathlib import Path

from .scenario import boundaries, ceiling_geometry, save_history


@dataclass(frozen=True)
class CollisionRequest:
    serial: int
    drafts: tuple
    reads: dict


class Sampler:
    def __init__(self, controller):
        self.identity = str(controller.root.resolve()), str((controller.root / controller.source).resolve())
        self.initial = None
        self.tracked = set()
        self.serial = 0
        self.restore()

    def restore(self):
        self.dirty, self.sent, self.settings_error = True, None, ''
        self.collision_error = ''
        self.collision_accepted = {}
        self.accepted_serial = None
        self.collision_changed()

    def collision_changed(self):
        self.serial += 1
        self.collision_dirty = True

    @property
    def error(self):
        return self.collision_error or self.settings_error

    def collision(self, context):
        if not self.collision_dirty:
            return None
        self.collision_dirty = False
        if not context.scene.nwo_ceiling_geometry and not self.tracked:
            return None
        root, path = map(Path, self.identity)
        try:
            reads = save_history.floor_reads(context.scene, path)
            drafts = ceiling_geometry.live_drafts(context, path, root, self.tracked, reads)
            relevant = {path, *(draft.path for draft in drafts)}
            if drafts:
                return CollisionRequest(self.serial, drafts,
                                        {file: data for file, data in reads.items() if file in relevant})
        except (OSError, ReferenceError, RuntimeError, ValueError) as exc:
            self.collision_error = f'Ceiling collision pending. {exc}'
        return None

    def tick(self, context):
        if not self.dirty:
            return None
        self.dirty = False
        draft = getattr(context.scene, 'nwo_boundary_draft', None)
        if draft and draft.baseline and (draft.root, draft.source) == self.identity:
            before, after = boundaries.read_draft(draft)
            preview = boundaries.preview_settings(draft)
            if self.initial is None:
                self.initial = before
        elif self.initial is not None:
            before = after = self.initial
            preview = {}
        else:
            return None
        edit = before, after, preview
        if edit != self.sent:
            self.sent = edit
            return edit
        return None
