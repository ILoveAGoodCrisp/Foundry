"""Event-driven cue snapshots, including transform cancel and undo."""
from pathlib import Path
import time


def changed(self=None,context=None):
    from . import game_view
    c=getattr(game_view._live,'sapien_sync',None);s=getattr(c,'cues',None)
    if s and not s.sampling and (context is None or context.scene==c.view.scene):s.dirty=True;s.due=time.monotonic()+.15


class Sampler:
    def __init__(self,controller):self.controller=controller;self.preview=Preview(controller);self.restore()
    def restore(self):
        self.dirty=True;self.due=0.;self.sent=self.signature=None;self.error='';self.sampling=False
        self.preview.clear()
    def tick(self,context):
        from .scenario import cues as ui
        d=ui.draft_for(context.scene);c=self.controller
        if not d or not d.baseline or Path(d.source).resolve()!=(c.root/c.source).resolve():self.dirty=False;return
        signature=d.source,d.baseline
        if signature!=self.signature:self.signature=signature;self.dirty=True
        if not self.dirty or time.monotonic()<self.due:return
        if context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators):return
        self.dirty=False;self.sampling=True
        try:
            edit=ui.live_edit(context,d)
        except (ValueError,RuntimeError,ReferenceError) as exc:self.error=str(exc);return
        finally:self.sampling=False
        self.error=''
        if edit!=self.sent:
            self.sent=edit
            return edit


class Preview:
    """Opt-in snapshots, serialized behind authoring on the existing worker."""
    def __init__(self,controller):
        self.controller=controller;self.epoch=0;self.clear()
    def clear(self):
        self.epoch+=1;self.uid=None;self.pending=None;self.snapshot=None;self.received=0.;self.due=0.
    def poll(self,context):
        if not self.pending and not self.snapshot and not context.window_manager.nwo_cue_inspect:return
        from .scenario import cues as ui
        c=self.controller;d=ui.draft_for(context.scene);ob=ui.selected(context)
        uid=ob.get(ui.ROW) if (ob and context.scene==c.view.scene and d and
            Path(d.source).resolve()==(c.root/c.source).resolve() and
            ob.visible_get(view_layer=context.view_layer,viewport=c.view.space)) else None
        if uid!=self.uid:
            pending=self.pending;self.clear();self.uid=uid
            if pending and pending[0]==uid:self.pending=pending
        if not uid or c.cues.dirty or c.cues.error or c.cues.sent is None:return
        if context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators):return
        now=time.monotonic()
        if not self.pending and (not context.window_manager.nwo_cue_inspect or now<self.due):return
        action=self.pending[1] if self.pending else 0
        self.pending=None;self.due=now+.5
        return self.epoch,uid,action,c.cues.sent
    def consume(self,result):
        epoch,data=result
        if epoch!=self.epoch or data['uid']!=self.uid:return
        self.snapshot=data;self.received=time.monotonic()


def inspect_request(state,request,deadline):
    from ..game.sapien_objective_tree import PendingEdit
    epoch,uid,action,edit=request
    try:
        writer=state.get('cues')
        if not writer or writer.accepted!=edit:raise PendingEdit('Wait for this cue to finish syncing.')
        data=writer.inspect(uid,deadline,action)
    except PendingEdit as exc:data=dict(uid=uid,error=str(exc))
    return epoch,data
