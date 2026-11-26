"""Event-driven designer-zone edits; no per-frame tag reads or geometry scans."""
from pathlib import Path
import time


def changed(self=None, context=None):
    from . import game_view
    c = getattr(game_view._live, 'sapien_sync', None)
    sampler = getattr(c, 'designer_zones', None)
    if sampler and (context is None or context.scene == c.view.scene):
        sampler.dirty = True;sampler.due = time.monotonic()+.15
        # A new/renamed designer zone changes the zone-set membership namespace.
        c.zone_sets.dirty = True;c.zone_sets.sent = None;c.zone_sets.due = sampler.due


class Sampler:
    def __init__(self, controller):
        self.controller = controller;self.restore(undo=False)

    def restore(self, undo=True):
        self.dirty = True;self.due = 0.;self.sent = self.signature = None
        self.error = '';self.action = None;self.undo = undo
        self.blocked=False;self.retry_action=None;self.retry_undo=False

    def acknowledged(self,error,blocked):
        self.error=error
        if blocked is not None:self.blocked=blocked
        if error:
            if getattr(self,'submitted_action',None):self.retry_action=self.submitted_action
            self.retry_undo|=getattr(self,'submitted_undo',False)
        else:self.retry_action=None;self.retry_undo=False

    def dependencies_changed(self):
        if not self.error or not self.blocked:return
        self.dirty=True;self.due=0.;self.sent=None
        self.action,self.retry_action=self.retry_action,None
        self.undo|=self.retry_undo;self.retry_undo=False

    def tick(self, context):
        from .scenario import designer_zones as ui
        d = ui.draft_for(context.scene);c = self.controller
        if not d or not d.baseline or Path(d.source).resolve() != (c.root/c.source).resolve():
            self.dirty = False;return
        signature = d.source, d.baseline
        if signature != self.signature:self.signature = signature;self.dirty = True
        if not self.dirty or time.monotonic() < self.due:return
        self.dirty = False
        try:edit = ui.live_edit(context, d)
        except (ValueError, RuntimeError, ReferenceError) as exc:self.error = str(exc);return
        if edit != self.sent or self.action or self.undo:
            self.sent = edit;action, self.action = self.action, None;undo, self.undo = self.undo, False
            self.submitted_action,self.submitted_undo=action,undo
            self.error = ''
            return edit, action, undo
