"""Event-driven patrol snapshots, including transform cancel and undo."""
from pathlib import Path
import time


def changed(self=None,context=None):
    from . import game_view
    c=getattr(game_view._live,'sapien_sync',None);s=getattr(c,'patrols',None)
    if s and not s.sampling and (context is None or context.scene==c.view.scene):s.dirty=True;s.due=time.monotonic()+.15


class Sampler:
    def __init__(self,controller):self.controller=controller;self.restore()
    def restore(self):
        self.dirty=True;self.due=0.;self.sent=self.signature=None;self.action=None;self.error='';self.sampling=False
        self.preview_at = 0.
        self.preview_offset = 0
        self.preview_token = None
        self.preview_frames = {}

    def selected_preview(self, context):
        from .scenario import patrols, workspaces
        draft = patrols.draft_for(context.scene)
        if (not draft or not draft.collection or not draft.baseline or not draft.show_routes or self.error
                or workspaces.mode(context.workspace) != 'AI'
                or Path(draft.source).resolve() != (self.controller.root/self.controller.source).resolve()):
            return None
        row = patrols.selected(draft)
        if row is not None:
            return draft, row, (draft.collection.session_uid, draft.baseline, row.uid, draft.frame_layout)

    def preview_request(self, context, now):
        if now < self.preview_at or 'patrols' not in self.controller.state:
            return None
        self.preview_at = now + .25
        selected = self.selected_preview(context)
        if selected is None:
            return None
        from .scenario import patrols
        from ..game.sapien_reference_frames import MAX_QUERIES
        draft, row, token = selected
        if token != self.preview_token:
            self.preview_token = token
            self.preview_frames.clear()
            self.preview_offset = 0
        frames = patrols.working_frames(draft) or self.controller.state['patrols'].current.frames
        indices = sorted({w.frame for t in row.transitions for w in t.waypoints
                          if w.object is not None and 0 <= w.frame < len(frames)})
        if indices:
            self.preview_offset %= len(indices)
            batch = indices[self.preview_offset:self.preview_offset + MAX_QUERIES]
            self.preview_offset += len(batch)
            queries = tuple((index, frames[index]) for index in batch
                            if 0 <= frames[index].axis < 3 and 0 <= frames[index].node <= 32767)
            if queries:
                return token, queries

    def inspect_preview(self, request, deadline):
        from ..game.sapien_reference_frames import sample
        token, queries = request
        writer = self.controller.state['patrols']
        try:
            transforms = sample(writer.session, writer.expected, (frame for _, frame in queries), deadline)
        except (OSError, ValueError, RuntimeError):
            transforms = {}
        return token, queries, transforms

    def consume_preview(self, context, result):
        token, queries, transforms = result
        selected = self.selected_preview(context)
        if selected is None or token != self.preview_token or token != selected[2]:
            return
        changed = False
        for index, frame in queries:
            previous = self.preview_frames.get(index)
            if frame in transforms:
                self.preview_frames[index] = transforms[frame]
            else:
                self.preview_frames.pop(index, None)
            changed |= previous != self.preview_frames.get(index)
        if changed and context.area is not None:
            context.area.tag_redraw()

    def route_frames(self, draft, row):
        token = draft.collection.session_uid, draft.baseline, row.uid, draft.frame_layout
        return self.preview_frames if not self.error and self.preview_token == token else {}

    def tick(self,context):
        from .scenario import patrols as ui
        d=ui.draft_for(context.scene);c=self.controller
        if not d or not d.baseline or Path(d.source).resolve()!=(c.root/c.source).resolve():self.dirty=False;return
        signature=d.source,d.baseline,d.frame_layout
        if signature!=self.signature:self.signature=signature;self.dirty=True
        if not self.dirty or time.monotonic()<self.due:return
        if context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators):return
        self.dirty=False;self.sampling=True
        try:edit=ui.live_edit(context,d)
        except (ValueError,RuntimeError,ReferenceError) as exc:
            self.action=None
            self.error=str(exc)
            return
        finally:self.sampling=False
        self.error=''
        if edit!=self.sent or self.action:
            self.sent=edit;action,self.action=self.action,None
            return edit,action
