"""Dirty-only sampling of jump quad edits after Blender transforms settle."""
from pathlib import Path
import json
import time


def changed(_self=None, context=None):
    from . import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    sampler = getattr(controller, 'jumps', None)
    if sampler and not sampler.sampling and (context is None or context.scene == controller.view.scene):
        sampler.dirty = True
        sampler.due = time.monotonic()+.15


class Sampler:
    def __init__(self, controller):
        self.controller = controller
        self.restore()

    def restore(self):
        self.dirty = True
        self.due = 0.
        self.signature = self.sent = None
        self.error = ''
        self.mesh_ids = set()
        self.sampling = False

    def tick(self, context):
        from .scenario import jump_hints as ui
        from ..tags.scenario_jump_hints import Edit
        draft = ui.draft_for(context.scene)
        c = self.controller
        if not draft or not draft.collection or Path(draft.source).resolve() != (c.root/c.source).resolve():
            self.dirty = False
            return
        signature = draft.revision, draft.baseline, draft.removed, len(draft.collection.objects)
        if signature != self.signature: self.signature = signature; self.dirty = True
        if not self.dirty or time.monotonic() < self.due: return
        if context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators): return
        self.dirty = False; self.sampling = True
        try:
            self.mesh_ids = {ob.data.session_uid for ob in draft.collection.objects if ob.type == 'MESH'}
            edit = ui.collect(context, draft) or Edit(draft.revision, {}, ())
        except (ValueError, RuntimeError, ReferenceError) as exc:
            self.error = f'Navigation hints pending: {exc}'
            return
        finally: self.sampling = False
        self.error = ''
        if edit != self.sent:
            self.sent = edit
            return edit


class OutlineSampler:
    def __init__(self, controller):
        self.controller = controller
        self.restore()

    def restore(self):
        self.signature = self.sent = None
        self.error = ''

    def tick(self, context):
        from .scenario import jump_hints, well_hints
        from ..tags.scenario_well_hints import COOKIE, KINDS

        draft = jump_hints.draft_for(context.scene)
        if not draft or not draft.collection or not draft.well_baseline or not draft.wells:
            return None
        signature = draft.source, draft.tags_root, draft.well_baseline, draft.wells, draft.well_frames, draft.includes_cookie_cutters
        if signature == self.signature:
            return None
        self.signature = signature
        controller = self.controller
        if (Path(draft.tags_root).resolve() != controller.root.resolve()
                or Path(draft.source).resolve() != (controller.root / controller.source).resolve()):
            return None
        # Older drafts omit cookie cutters. An absent family is not a deletion.
        enabled = KINDS if draft.includes_cookie_cutters else tuple(kind for kind in KINDS if kind != COOKIE)
        before = json.loads(draft.well_baseline)
        after = json.loads(draft.wells)
        edit = before, after, well_hints.decoded_frames(draft.well_frames), enabled
        if edit != self.sent:
            self.sent = edit
            return edit
