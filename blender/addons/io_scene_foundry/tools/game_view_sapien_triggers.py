"""Sample trigger edits only when dirty, after transforms and outline editing."""
import time


def changed(_self=None, context=None):
    from . import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    if (controller is not None and hasattr(controller, 'triggers') and not controller.triggers.sampling
            and (context is None or context.scene == controller.view.scene)):
        controller.triggers.dirty = True
        controller.triggers.due = time.monotonic()+.15


class Sampler:
    def __init__(self, controller):
        self.controller = controller
        self.restore()

    def restore(self):
        self.dirty = True
        self.due = 0.
        self.signature = self.sent = None
        self.error = ''
        self.migrated = False
        self.sampling = False
        self.curve_ids = set()
        self.preview_objects = ()
        self.preview_frames = {}
        self.preview_at = 0.
        self.preview_offset = 0
        self.preview_revision = getattr(self, 'preview_revision', 0) + 1

    def preview_context(self, context):
        from .scenario import workspaces
        view = self.controller.view
        space = getattr(view, 'space', None)
        return (not self.controller.failed and not self.controller.closed and not view.undoing
                and context.scene == view.scene and space is not None and space.overlay.show_overlays
                and workspaces.mode(context.workspace) == 'TRIGGERS')

    def preview_request(self, context, now):
        if (not self.preview_objects or now < self.preview_at or self.dirty or self.error
                or self.controller.placements.dirty or self.controller.placements.error
                or 'triggers' not in self.controller.state or 'placements' not in self.controller.state
                or not self.preview_context(context)):
            return ()
        from .scenario.trigger_anchors import anchor_of
        self.preview_at = now + .2
        visible = {}
        for ob in self.preview_objects:
            try:
                if ob.visible_get(view_layer=context.view_layer, viewport=self.controller.view.space):
                    if anchor := anchor_of(ob):
                        visible[anchor] = None
            except ReferenceError:
                continue
        if not visible:
            return ()
        choices = tuple(visible)
        self.preview_offset %= len(choices)
        result = (choices[self.preview_offset:] + choices[:self.preview_offset])[:24]
        self.preview_offset += len(result)
        return result

    def inspect_preview(self, requested, deadline):
        state = self.controller.state
        try:
            return requested, state['triggers'].preview_frames(state['placements'], requested, deadline)
        except (OSError, ValueError, RuntimeError):
            return requested, {}

    def consume_preview(self, context, payload):
        if not self.preview_context(context):
            return
        requested, frames = payload
        changed = False
        for anchor in requested:
            previous, observed = self.preview_frames.get(anchor), frames.get(anchor)
            if previous == observed:
                continue
            changed = True
            if observed is None:
                self.preview_frames.pop(anchor, None)
            else:
                self.preview_frames[anchor] = observed
        if changed:
            self.preview_revision += 1
            if context.screen:
                self.controller.view.area.tag_redraw()

    def tick(self, context):
        from .scenario import trigger_volumes as ui
        c = self.controller
        path = (c.root/c.source).resolve()
        collection, draft = ui.ledger(context.scene, path)
        if not draft and not self.migrated:
            self.migrated = True
            objects = ui.volume_objects(context.scene, path)
            if objects:
                baseline = objects[0].nwo_trigger_box.baseline
                ui.track(context.scene, path, baseline, objects)
                collection, draft = ui.ledger(context.scene, path)
        if not draft:
            self.dirty = False
            if self.preview_objects or self.preview_frames:
                self.preview_objects = ()
                self.preview_frames.clear()
                self.preview_revision += 1
            return
        signature = context.scene.get(ui.LEDGERS), len(context.scene.objects)
        if signature != self.signature:
            self.signature = signature
            self.dirty = True
        if not self.dirty or time.monotonic() < self.due: return
        if context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators): return
        objects = [ob for ob in ui.volume_objects(context.scene, path) if not ob.nwo_trigger_box.restriction]
        self.preview_objects = tuple(ob for ob in objects if ob.nwo_trigger_box.anchor_id)
        from .scenario.trigger_anchors import anchor_of
        keys = {anchor_of(ob) for ob in self.preview_objects}
        for key in self.preview_frames.keys() - keys:
            del self.preview_frames[key]
            self.preview_revision += 1
        self.curve_ids = {ob.data.session_uid for ob in objects if ob.type == 'CURVE'}
        self.dirty = False
        self.sampling = True
        try:
            for ob in objects:
                if ob.mode == 'EDIT': ob.update_from_editmode()
            graph = context.evaluated_depsgraph_get()
            edit = ui.live_edit(context, path, objects, graph)
        except (ValueError, RuntimeError, ReferenceError) as exc:
            self.error = f'Trigger volumes pending: {exc}'
            return
        finally:
            self.sampling = False
        if edit == self.sent: return
        previous_error = self.error
        self.error = ''
        if c.status == previous_error: c.status = ''
        self.sent = edit
        return edit
