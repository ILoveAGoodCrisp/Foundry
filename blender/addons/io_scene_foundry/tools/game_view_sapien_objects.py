"""Coalesce placement property/structure edits without per-frame tag IO."""
import json
import time
from types import SimpleNamespace


LAYOUT_PENDING = 'Object placements pending: reopen Sapien Live View to match the Blender resource layout'


def changed(_self=None, context=None):
    from . import game_view
    c = getattr(game_view._live, 'sapien_sync', None)
    if c is not None and hasattr(c, 'placements') and (context is None or context.scene == c.view.scene):
        c.placements.dirty = True
        c.placements.due = time.monotonic()+.15


class Sampler:
    def __init__(self, controller):
        self.controller = controller
        self.path = str((controller.root/controller.source).resolve()).casefold()
        self.owners = {}
        self.restore()

    def restore(self):
        self.dirty = True
        self.due = 0.
        self.signature = self.sent = None
        self.rejected = None
        self.rejection = ''
        self.error = ''
        self.retry_at = 0.
        self.layout_pending = False
        self.weapon_tags = None

    def acknowledged(self, error):
        self.rejected = self.sent if error else None
        self.rejection = self.error = error

    def submit(self, edit):
        # A repeated dependency-graph notification is not a successful retry.
        # Keep the worker's error attached to its exact draft until an edited
        # draft or explicit retry is acknowledged, so the retry action remains.
        previous = self.error
        self.error = self.rejection if edit == self.rejected else ''
        if self.controller.status == previous: self.controller.status = self.error
        if edit != self.sent:
            self.sent = edit
            return edit

    def tick(self, context):
        from .scenario import object_edits as ui, objects
        from .scenario import devices
        from ..game.object_transform import key
        from ..tags.scenario_object_edits import Edit
        c = self.controller; writer = c.state.get('placements')
        if writer is None: return
        scene = c.view.scene
        now = time.monotonic()
        if getattr(self.error, 'waits_for_scenery_playback', False) and now >= self.retry_at:
            self.sent = None
            self.dirty = True
            self.retry_at = now + 2.
        signature = len(scene.objects), scene.get(ui.LEDGER)
        path = self.path
        if signature != self.signature:
            self.signature = signature
            self.dirty = True
            try:
                state = json.loads(signature[1] or '{}').get(path, {})
            except (ValueError, TypeError, AttributeError):
                self.layout_pending = True
                self.error = 'Object placements pending: reload the Blender placement references'
                self.dirty = False
                return
            self.layout_pending = not writer.matches_layout(state.get('layout'), state.get('revision'))
            if self.layout_pending:
                self.error = LAYOUT_PENDING
        if not self.dirty or now < self.due: return
        if context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators): return
        self.dirty = False
        try:
            markers = [ob for ob in ui.markers(scene, c.root) if key(ob.nwo.scenario_object_source_scenario) == key(c.source)
                       or not ob.nwo.scenario_object_source_scenario and not ob.nwo.scenario_child_scenario]
            ledger = json.loads(signature[1] or '{}')
            if path not in ledger:
                ledger[path] = dict(revision=writer.initial_revision, baseline=[], layout=writer.resource_layout, project_scoped=True)
            state = ledger[path]
            ui.check_baseline_project(scene, c.root / c.source, c.root, state, markers)
            if (not self.layout_pending and not markers and not state['baseline']
                    and writer.accepted is None and writer.devices.matches_authored):
                # An empty editor can follow a freshly loaded tag revision.
                # Reusing its obsolete ledger would queue edits from the old
                # resource layout, even though the scene owns no placements.
                draft = devices.matching(scene, c.root/c.source)
                if draft is None or devices.tags.encode(devices.rows(draft)) == draft.baseline:
                    state['revision'] = writer.initial_revision
                    state['layout'] = writer.resource_layout
                    if draft is not None and draft.revision != writer.devices.initial_revision:
                        devices.load_snapshot(draft, c.root/c.source, c.root, writer.devices.initial_rows,
                                              writer.devices.initial_revision)
            self.layout_pending = not writer.matches_layout(state.get('layout'), state['revision'])
            if self.layout_pending:
                self.error = LAYOUT_PENDING
                self.sent = None
                c.attachments.candidates = ()
                return
            if state['revision'] == writer.initial_revision:
                # Adopt the current signature after checking a legacy .blend.
                state['layout'] = writer.resource_layout
            known = set(writer.slots)
            baseline = set(state['baseline'])
            groups = {}
            for ob in markers:
                identity = ob.nwo.scenario_object_identifier
                if identity: groups.setdefault(identity, []).append(ob)
            # Fork duplicates only when the original was already observed.
            # Opening an ambiguous .blend never silently picks an owner.
            for identity, copies in groups.items():
                if len(copies) <= 1: continue
                owner = self.owners.get(identity)
                if not any(ob.session_uid == owner for ob in copies):
                    raise ValueError('Duplicate scenario IDs; use Duplicate Placement or reset the copied marker ID')
                for ob in copies:
                    if ob.session_uid != owner: ui.new_identity(context, ob, c.source)
            from .scenario import attachments
            attachments.prepare(context, markers)
            c.attachments.candidates = tuple(ob for ob in markers if attachments.attached(ob))
            points = []; graph = context.evaluated_depsgraph_get()
            for ob in markers:
                if ob.library or ob.override_library: raise ValueError('Make scenario markers local before live editing')
                if not ob.nwo.scenario_object_identifier: ui.new_identity(context, ob, c.source)
                identity = ob.nwo.scenario_object_identifier
                if identity in known and not ob.get(ui.NEW): baseline.add(identity)
                self.owners[identity] = ob.session_uid
                matrix = ob.evaluated_get(graph).matrix_world.copy()
                axes = matrix.to_3x3().normalized()
                if any(abs(axes.col[i].dot(axes.col[j])) > 1e-4 for i, j in ((0, 1), (0, 2), (1, 2))):
                    raise ValueError(f'{ob.name}: scenario placements cannot store shear')
                evaluated = SimpleNamespace(name=ob.name, nwo=ob.nwo, matrix_world=matrix,
                    parent=ob.parent.evaluated_get(graph) if ob.parent else None)
                points.append(objects.object_placement(evaluated, 'reach', SimpleNamespace(structure_names=writer.structure_names)))
            state['baseline'] = sorted(baseline)
            encoded = json.dumps(ledger)
            if scene.get(ui.LEDGER) != encoded: scene[ui.LEDGER] = encoded
            edit = Edit(state['revision'], tuple(state['baseline']), tuple(points),
                        tuple(ob.nwo.scenario_object_identifier for ob in markers if ob.get(ui.NEW)),
                        devices.edit_for(scene, c.root/c.source))
            weapon_tags = frozenset(point.definition for point in points if point.block == 'weapons')
            if self.weapon_tags != weapon_tags:
                self.weapon_tags = weapon_tags
                from .scenario import cues
                cues.palette_changed(context, c.root / c.source, c.root)
        except (ValueError, RuntimeError, ReferenceError, OSError) as exc:
            self.error = f'Object placements pending: {exc}'
            return
        return self.submit(edit)
