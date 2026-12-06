"""Changed-cloud sampling and a lightweight decorator streaming watch."""
from concurrent.futures import CancelledError
from pathlib import Path
from threading import Event
import time

from ..game.sapien_edit_status import Phase
from .game_view_sapien_decals import Sampler as Base


BRUSH_PAUSE = 1.25


def changed(self=None, context=None, *, scene=None, object_ids=None, authored=False, brush_stroke=False):
    from . import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    sampler = getattr(controller, 'decorators', None)
    scene = scene if scene is not None else getattr(context, 'scene', None)
    if not sampler or sampler.sampling or (scene is not None and scene != controller.view.scene):
        return
    if object_ids is None:
        sampler.full = True
    else:
        sampler.objects.update(object_ids)
    now = time.monotonic()
    sampler.dirty = True
    sampler.due = now + .2
    sampler.cancel_rebuild()
    if authored:
        sampler.cancel_sync()
        settings = getattr(scene, 'nwo_decorator_brush', None)
        if brush_stroke and getattr(settings, 'live_updates', 'STROKE') == 'PAUSE':
            sampler.queued_strokes += 1
            sampler.brush_due = now + BRUSH_PAUSE
        else:
            sampler.queued_strokes = 0


class Sampler(Base):
    def __init__(self, controller):
        self.sync_cancel = None
        self.rebuild_cancel = None
        self.rebuild_edit = None
        self.rebuild_warning = ''
        super().__init__(controller)

    def restore(self):
        self.cancel_sync()
        self.cancel_rebuild()
        self.rebuild_warning = ''
        self.queued_strokes = 0
        self.brush_due = 0.
        super().restore()

    def flush_strokes(self):
        if self.queued_strokes:
            self.queued_strokes = 0
            self.brush_due = 0.
            self.due = 0.

    def begin_sync(self):
        cancelled = self.sync_cancel = Event()

        def check_cancel():
            if cancelled.is_set():
                raise CancelledError('A newer Blender decorator draft is waiting.')

        return check_cancel

    def cancel_sync(self):
        if self.sync_cancel is not None:
            self.sync_cancel.set()

    def begin_stroke(self):
        # The shared Sapien worker also serves the brush's surface queries.
        # Retire an unfinished build before its next guarded native call.
        self.cancel_sync()
        if self.rebuild_edit is None:
            self.cancel_rebuild()

    def painting(self):
        from .scenario.decorator_brush import stroke_in_progress

        return stroke_in_progress(self.controller.view)

    def sync_superseded(self):
        # Resample even if the latest draft equals the cancelled request.
        self.sent = None
        self.dirty = True

    def can_rebuild(self):
        controller = self.controller
        entry = controller.readiness.features.get('decorators')
        return (self.rebuild_cancel is None and self.sent is not None and self.sent.after.present and not self.painting()
                and not self.dirty and not self.error and not controller.authoring_busy
                and not getattr(controller.session, 'script_compile_busy', False)
                and entry is not None and entry.phase == Phase.APPLIED
                and not getattr(controller.state.get('decorators'), 'held_resource', False))

    def queue_rebuild(self):
        self.rebuild_warning = ''
        self.rebuild_cancel = Event()
        self.rebuild_edit = self.sent

    def cancel_rebuild(self):
        if self.rebuild_cancel is not None:
            self.rebuild_cancel.set()

    def submit_rebuild(self):
        if self.rebuild_edit is None or self.painting():
            return False
        controller = self.controller
        cancelled, edit = self.rebuild_cancel, self.rebuild_edit
        self.rebuild_edit = None
        if cancelled.is_set() or self.dirty or self.sent != edit:
            self.finish_rebuild(('Decorator cache rebuild cancelled.', ''))
            return False

        def build(client, deadline):
            from .. import scenario_build_logs
            from ..game.sapien_edit_status import PendingEdit, ReloadRequired, UnsupportedEdit
            from ..game.sapien_sync_native import DataChanged
            try:
                writer = controller.state['decorators']
                with scenario_build_logs.record('Active Decorator Cache', controller.root / controller.source, controller.root):
                    counts = writer.regenerate(edit, deadline, cancelled)
                    scope = 'active BSP' if len(counts) == 1 else 'active BSPs'
                    message = f'Rebuilt decorator caches for {len(counts)} {scope} ({sum(counts.values()):,} rendered instances).'
                    scenario_build_logs.note(message)
            except CancelledError as exc:
                return {'decorator_rebuild': (str(exc), '')}
            except (ReloadRequired, UnsupportedEdit):
                raise
            except (PendingEdit, DataChanged) as exc:
                return {'decorator_rebuild': ('', str(exc))}
            return {'decorator_rebuild': (message, '')}

        controller.submit(build, timeout=120)
        return True

    def finish_rebuild(self, result):
        self.rebuild_cancel = None
        message, self.rebuild_warning = result
        self.controller.status = message or self.rebuild_warning

    def watch(self):
        held = getattr(self.controller.state.get('decorators'), 'held_resource', False)
        return not held and not self.painting() and (not self.error or getattr(self.error,'retry_after_streaming',False)) and super().watch()

    def tick(self,context):
        from .scenario import decorators as ui
        draft=ui.draft_for(context.scene);c=self.controller
        if not draft or not draft.collection or Path(draft.source).resolve()!=(c.root/c.source).resolve():
            self.cancel_rebuild()
            self.queued_strokes = 0
            self.dirty=False;return
        # The packed baseline can be several megabytes. RNA copies strings on
        # access; do not fetch it for the idle 20 Hz readiness check.
        signature=draft.revision,draft.layout_stamp,draft.collection.session_uid
        if signature!=self.signature:
            if self.signature and self.signature[-1] != draft.collection.session_uid:
                self.queued_strokes = 0
            self.signature=signature;self.dirty=True
            self.cancel_rebuild()
        if not self.dirty:
            return
        now = time.monotonic()
        if now < self.due:
            return
        if self.painting() or (self.queued_strokes and now < self.brush_due):
            return
        if context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') or op.bl_idname=='NWO_OT_duplicate_scenario_decorator_move' for op in context.window.modal_operators):return
        self.queued_strokes = 0
        self.dirty=False;self.sampling=True
        try:
            edit=ui.live_edit(context,draft,cache=self.cache,changed=None if self.full else self.objects)
            self.objects.clear();self.full=False
        except (OSError,ValueError,RuntimeError,ReferenceError) as exc:
            self.error=f'Decorators pending: {exc}';self.due=time.monotonic()+1.;return
        finally:self.sampling=False
        self.error=''
        if edit!=self.sent:self.sent=edit;return edit
