"""Event-driven air_hint snapshots, including transform cancel and undo."""
from pathlib import Path
import time


def changed(self=None,context=None):
    from . import game_view
    c=getattr(game_view._live,'sapien_sync',None);s=getattr(c,'air_hints',None)
    if s and not s.sampling and (context is None or context.scene==c.view.scene):s.dirty=True;s.due=time.monotonic()+.15


class Sampler:
    def __init__(self,controller):self.controller=controller;self.restore()
    def restore(self):
        self.dirty=True;self.due=0.;self.sent=self.signature=None;self.error='';self.sampling=False;self.curve_ids=set()
    def tick(self,context):
        from .scenario import air_hints as ui
        d=ui.draft_for(context.scene);c=self.controller
        if not d or not d.baseline or Path(d.source).resolve()!=(c.root/c.source).resolve():self.dirty=False;return
        signature=d.source,d.baseline,ui.flight_navigation(context.scene, d)
        if signature!=self.signature:self.signature=signature;self.dirty=True
        if not self.dirty or time.monotonic()<self.due:return
        if context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators):return
        self.dirty=False;self.sampling=True
        try:
            self.curve_ids={o.data.session_uid for o in d.collection.objects if o.type=='CURVE'} if d.collection else set()
            edit=ui.live_edit(context,d)
        except (ValueError,RuntimeError,ReferenceError) as exc:self.error=str(exc);return
        finally:self.sampling=False
        self.error=''
        if edit!=self.sent:
            self.sent=edit
            return edit
