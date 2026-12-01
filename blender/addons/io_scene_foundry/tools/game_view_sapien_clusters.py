"""Event-driven cluster sampling; no scene or BSP scan during idle frames."""
import time


def changed(_self=None, context=None):
    from . import game_view
    c = getattr(game_view._live, 'sapien_sync', None)
    if c is not None and hasattr(c, 'clusters') and (context is None or context.scene == c.view.scene):
        c.clusters.dirty = True
        c.clusters.due = time.monotonic()+.15


class Sampler:
    def __init__(self, controller):
        self.controller = controller
        self.restore()

    def restore(self):
        self.dirty, self.due = True, 0.
        self.sent = None
        self.error = ''

    def tick(self, context):
        if not self.dirty or time.monotonic() < self.due: return
        if context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators):return
        from .scenario.clusters import edit_for
        c = self.controller
        self.dirty = False
        try: edit = edit_for(context.scene, c.root/c.source, c.root)
        except (ValueError, ReferenceError) as exc:
            self.error = f'Clusters pending: {exc}'
            return
        if edit is None:
            # Undo may remove the browser/draft that introduced the edits.
            # Restore this session's baseline instead of leaving stale edits.
            from ..tags.scenario_clusters import Edit
            data = c.state['clusters'].initial
            edit = Edit(data.revision, (), data.model)
        previous, self.error = self.error, ''
        if c.status == previous: c.status = ''
        if edit != self.sent:
            self.sent = edit
            return edit
