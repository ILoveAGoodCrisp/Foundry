"""Event-driven sampling of Blender decal drafts and transforms."""
from pathlib import Path
import time


def changed(self=None, context=None, *, scene=None, object_ids=None):
    from . import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    sampler = getattr(controller, 'decals', None)
    scene = scene if scene is not None else getattr(context, 'scene', None)
    if sampler and not sampler.sampling and (scene is None or scene == controller.view.scene):
        ob = getattr(self,'id_data',None)
        if ob is not None and hasattr(ob,'session_uid'): sampler.objects.add(ob.session_uid)
        elif object_ids is not None: sampler.objects.update(object_ids)
        else: sampler.full = True
        sampler.dirty = True; sampler.due = time.monotonic()+.15


class Sampler:
    def __init__(self, controller): self.controller = controller; self.restore()

    def restore(self):
        self.dirty = True; self.due = 0.; self.signature = self.sent = None
        self.error = ''; self.sampling = False
        self.cache = {}; self.objects = set(); self.full = True
        self.next_watch=0.

    def retry(self):
        self.sent = None
        self.full = self.dirty = True
        self.due = 0.

    def watch(self):
        # One generation/busy-count read on the serialized worker, twice a second.
        # There is no object scan, tag parsing or native renderer call at idle.
        now=time.monotonic()
        if self.sent is None or self.dirty or now<self.next_watch:return False
        self.next_watch=now+.5
        return True

    def tick(self, context):
        from .scenario import decals as ui
        draft = ui.draft_for(context.scene); c = self.controller
        if not draft or not draft.collection or Path(draft.source).resolve() != (c.root/c.source).resolve():
            self.dirty = False; return
        signature = draft.revision, draft.baseline, draft.layout, draft.collection.session_uid
        if signature != self.signature: self.signature = signature; self.dirty = True
        if not self.dirty or time.monotonic() < self.due: return
        if context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators): return
        self.dirty = False; self.sampling = True
        try:
            edit = ui.live_edit(context,draft,cache=self.cache,changed=None if self.full else self.objects)
            self.objects.clear(); self.full = False
        except (ValueError, RuntimeError, ReferenceError) as exc:
            self.error = f'Decals pending: {exc}'; return
        finally: self.sampling = False
        if edit != self.sent: self.error = ''; self.sent = edit; return edit
