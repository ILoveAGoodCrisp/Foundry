"""Live scenario object transforms and one-way prefab placement updates."""
from dataclasses import dataclass, replace
from functools import lru_cache
import math
from pathlib import Path
import time

import bpy
from bpy.app.handlers import persistent

from ..game import object_transform, prefab_transform
from ..game.scenario_sync_state import Reconnect, RETRY_INTERVAL, error_state
from ..game.game_view_editing import target_key
from .. import utils

SCENARIO_OBJECT = '_connected_geometry_marker_type_scenario_object'
GAME_INSTANCE = '_connected_geometry_marker_type_game_instance'


class NWO_HaloScriptTransformProperties(bpy.types.PropertyGroup):
    wake_physics: bpy.props.BoolProperty(name='Wake Physics on Deselect', default=False, options={'SKIP_SAVE'},
        description='Wake a synced scenario object only after it is deselected in Blender')
    wake_physics_after_transform: bpy.props.BoolProperty(name='Wake Physics After Transform', default=False, options={'SKIP_SAVE'},
        description='Wake moved objects in Sapien once their final Blender transform is applied, even while selected')
    status: bpy.props.StringProperty(options={'SKIP_SAVE'})
    show_sync_details: bpy.props.BoolProperty(name='Object Sync Details', default=False, options={'SKIP_SAVE'})


def matrix_components(matrix):
    """Match marker export units/axes, retaining dimensionless object scale."""
    scale = matrix.to_scale()
    if (not all(math.isfinite(v) for row in matrix for v in row)
            or matrix.determinant() <= 0 or min(scale) <= 0):
        raise ValueError('Object sync requires a finite transform with positive scale')
    if max(scale) - min(scale) > .0001:
        raise ValueError('Object and prefab sync requires uniform scale')
    axes = [matrix.col[i].to_3d().normalized() for i in range(3)]
    if any(abs(axes[a].dot(axes[b])) > .0001 for a, b in ((0,1), (0,2), (1,2))):
        raise ValueError('Object sync cannot represent a sheared transform')
    world = utils.halo_transforms_matrix(matrix, marker=True)
    position, orientation, _ = world.decompose()
    return position, orientation.normalized(), scale.x


def matrix_transform(matrix):
    position, orientation, scale = matrix_components(matrix)
    euler = orientation.to_euler('ZYX')
    return tuple(position), (euler.z, -euler.y, euler.x), scale


def is_prefab(ob):
    return (ob is not None and ob.type == 'EMPTY' and ob.nwo.marker_type == GAME_INSTANCE
            and ob.nwo.marker_game_instance_tag_name.strip().lower().endswith('.prefab'))


def transforming(context):
    return any(getattr(operator, 'bl_idname', '').startswith('TRANSFORM_OT_')
               for window in context.window_manager.windows if window.scene == context.scene
               for operator in window.modal_operators)


def sample(context, *, ob=None, selected_only=True, include_dropped=False, matrix=None, game=None):
    game=utils.get_game() if game is None else game
    if ob is None: ob = context.view_layer.objects.active
    if is_prefab(ob) and (not selected_only or ob.select_get()):
        if game not in prefab_transform.GAMES:
            raise ValueError('Prefab transform sync requires Halo 4 or Halo 2AMP')
        if matrix is None:matrix = ob.evaluated_get(context.evaluated_depsgraph_get()).matrix_world.copy()
        position, quaternion, scale = matrix_components(matrix)
        if quaternion.w < 0: quaternion.negate()
        transform = prefab_transform.Transform(ob.name, utils.relative_path(ob.nwo.marker_game_instance_tag_name.strip()),
            tuple(position), (quaternion.x, quaternion.y, quaternion.z, quaternion.w), scale, utils.true_region(ob.nwo))
        transform.validate()
        return transform
    if ob is None or (selected_only and not ob.select_get()) or ob.type != 'EMPTY' or ob.nwo.marker_type != SCENARIO_OBJECT:
        raise ValueError('Select a Scenario Object or prefab to sync')
    if not include_dropped:
        from .haloscript_dropped_placements import owns
        if owns(ob):
            raise ValueError('This scenario object is syncing through its linked drop')
    # Prefer preserved identity where supported, including named placements.
    # Older named markers can still sync without re-importing their IDs.
    identifier, source = None, ''
    if game in object_transform.UID_GAMES:
        identifier = object_transform.ObjectIdentifier.decode(getattr(ob.nwo, 'scenario_object_identifier', ''))
        source = getattr(ob.nwo, 'scenario_object_source_scenario', '')
        if (game == 'halo1' and ob.nwo.scenario_object_unique_name
                and not ob.nwo.get('game_view_use_identifier',False)):
            identifier, source = None, ''
        if identifier is None or not source:
            if not ob.nwo.scenario_object_unique_name:
                raise ValueError('No matching scenario ID: re-import this scenario object to restore its identity')
            identifier, source = None, ''
    elif not ob.nwo.scenario_object_unique_name:
        raise ValueError('Enable Unique Name and export this Scenario Object first')
    if matrix is None:matrix = ob.evaluated_get(context.evaluated_depsgraph_get()).matrix_world.copy()
    position, rotation, scale = matrix_transform(matrix)
    tag = ob.nwo.marker_game_instance_tag_name.strip()
    transform = object_transform.Transform(ob.name, utils.relative_path(tag) if tag else '',
                                          position, rotation, scale, by_uid=identifier is not None,
                                          identifier=identifier, source_scenario=source,
                                          selection_id=getattr(ob, 'as_pointer', lambda: None)())
    transform.validate()
    return transform


@dataclass
class WaitingLink:
    marker: object
    value: object
    baseline: object
    convention: object
    force_write: bool = False
    error: str = 'Waiting to reconnect'
    retry_at: float = 0


@lru_cache(maxsize=8192)
def _saved_address(encoded, source):
    identifier = object_transform.ObjectIdentifier.decode(encoded)
    if identifier is not None and source:
        return ('UID', identifier.key, object_transform.key(source))
    return None


def identity_counts(context):
    """Count addresses without evaluating geometry or sampling scene matrices."""
    counts = {}
    game = utils.get_game()
    uid_game = game in object_transform.UID_GAMES
    for ob in context.view_layer.objects:
        if ob.type != 'EMPTY' or ob.nwo.marker_type != SCENARIO_OBJECT: continue
        props = ob.nwo
        try:
            address = _saved_address(getattr(props, 'scenario_object_identifier', ''),
                                     getattr(props, 'scenario_object_source_scenario', ''))
        except ValueError: continue
        use_saved = (uid_game and address is not None and not (game == 'halo1'
                     and props.scenario_object_unique_name and not props.get('game_view_use_identifier', False)))
        if not use_saved:
            if not props.scenario_object_unique_name:
                continue
            address = ('NAME', ob.name.casefold())
        counts[address] = counts.get(address, 0) + 1
    return counts


def unique_identity(context, value):
    """Reject duplicate addresses even when their tags or Blender names differ."""
    return identity_counts(context).get(target_key(value)[:-1]) == 1


class Continuous:
    """Bind each selected placement once, then share dropped-marker readback."""
    def __init__(self, stream, *, wake_physics=False):
        self.stream = stream
        self.wake_physics = wake_physics
        self.links = []
        self.pending = None
        self.status = ''
        self.waiting = {}
        self.resolving = None
        self.reconnect = Reconnect(stream.context, stream.connections) if hasattr(stream, 'context') else None
        self.suspended = False

    def close(self):
        for link in self.links: link.stream.close()
        self.links.clear()
        if self.resolving is not None: self.resolving[2].cancel()
        self.resolving = None
        self.waiting.clear()

    def lose_link(self, link, message):
        try:
            value = link.scenario_value
            if value is None: value = sample(bpy.context, ob=link.marker, selected_only=False)
            # Keep the original addressing: edits to a marker's identity may
            # never turn recovery into a link to a different placement.
            if object_transform.selection_key(value) != link.identity:
                message = 'The Blender marker identity changed; restore it or restart sync'
                value = replace(value, name=link.identity[0], definition=link.identity[1],
                    expected_handle=link.identity[3], by_uid=link.identity[4],
                    identifier=link.identity[5], source_scenario=link.identity[6])
            self.waiting[link.marker.session_uid] = WaitingLink(link.marker, value,
                link.baseline.copy(), link.convention, link.force_write, message)
        except (ValueError, ReferenceError):
            pass  # Deleted markers cannot be recovered.

    def suspend(self, message):
        if self.suspended: return
        self.suspended = True
        self.stream.close()
        if self.resolving is not None: self.resolving[2].cancel()
        self.resolving = None
        for link in self.links:
            link.stream.close()
            self.lose_link(link, message)
        self.links.clear()
        if self.pending is not None:
            marker, value, matrix, convention = self.pending
            try:
                self.waiting[marker.session_uid] = WaitingLink(marker, value, matrix, convention, True, message)
            except ReferenceError: pass
        self.pending = None
        self.stream.future = None
        for item in self.waiting.values(): item.error = message

    def ensure_connection(self):
        if self.reconnect is None: return True
        token = self.reconnect.poll(self.stream.session)
        if token is None or token != (self.stream.context, self.stream.connections) or self.suspended:
            self.suspend(self.reconnect.waiting or 'Waiting to reconnect')
            self.status = self.reconnect.waiting or 'Waiting to reconnect'
            if token is None: return False
            self.stream = object_transform.Sync(self.stream.session, scenario=self.reconnect.scenario)
            if (self.stream.context, self.stream.connections) != token: return False
            self.reconnect.accept(token)
            self.suspended = False
            for item in self.waiting.values(): item.retry_at = 0
        return True

    def recover_tick(self, context, *, blocked=False):
        from . import haloscript_dropped as dropped
        now = time.monotonic()
        if self.resolving is not None:
            uid, item, future = self.resolving
            if not future.done(): return
            self.resolving = None
            try:
                result = future.result()
                if self.waiting.get(uid) is not item: return
                if not isinstance(result, dropped.sync.DropResult): raise ValueError(str(result))
                if context.view_layer.objects.get(item.marker.name) != item.marker:
                    del self.waiting[uid]
                    return
                current = sample(context, ob=item.marker, selected_only=False)
                if target_key(current) != target_key(item.value) or not unique_identity(context, current):
                    raise ValueError('The Blender marker identity changed or is duplicated')
                if dropped.CoordinateSystem.from_scene(utils.get_scene_props()) != item.convention:
                    raise ValueError('Scene units or forward axis changed; restart sync')
                if any(link.stream.target.entry[1] == result.target.entry[1] for link in self.links):
                    raise ValueError('This game object is already linked to another Blender marker')
                stream = dropped.sync.Sync(self.stream.session, result.target)
                matrix = item.marker.evaluated_get(context.evaluated_depsgraph_get()).matrix_world.copy()
                dirty = item.force_write or not dropped.same_matrix(matrix, item.baseline) or transforming(context)
                if not dirty:
                    item.marker.matrix_world = dropped.pose_matrix(result.pose, item.convention)
                    context.view_layer.update()
                    matrix = item.marker.evaluated_get(context.evaluated_depsgraph_get()).matrix_world.copy()
                link = dropped.Link(item.marker, context.scene, context.view_layer, item.convention,
                    stream, matrix, observed=matrix.copy(),
                    identity=object_transform.selection_key(current), force_write=dirty,
                    selected=item.marker.select_get(), scenario_value=current)
                self.links.append(link)
                del self.waiting[uid]
            except (ValueError, RuntimeError, OSError, ReferenceError) as exc:
                item.error = str(exc)
                item.retry_at = now + RETRY_INTERVAL
            return
        if blocked or transforming(context): return
        for uid, item in tuple(self.waiting.items()):
            try:
                if context.view_layer.objects.get(item.marker.name) != item.marker:
                    del self.waiting[uid]
                    continue
                if now < item.retry_at: continue
                item.retry_at = now + RETRY_INTERVAL
                current = sample(context, ob=item.marker, selected_only=False)
                if target_key(current) != target_key(item.value) or not unique_identity(context, current):
                    raise ValueError('The Blender marker identity changed or is duplicated')
                future = self.stream.resolve(current)
                self.resolving = uid, item, future
                return
            except (ValueError, RuntimeError, OSError, ReferenceError) as exc:
                item.error = str(exc)

    def adopt_game_view(self, context, view):
        """Resume existing salted links without re-resolving or teleporting them."""
        from . import haloscript_dropped as dropped
        from ..game.game_view_editing import target_key
        from ..game import reach_model
        convention = dropped.CoordinateSystem.from_scene(utils.get_scene_props())
        objects = {ob.session_uid: ob for ob in context.view_layer.objects}
        for binding in view.edits.bindings.values():
            marker = objects.get(binding.uid)
            if marker is None: continue
            try:
                value = sample(context, ob=marker, selected_only=False)
                if target_key(value) != binding.identity: continue
                if binding.recovering or binding.error or binding.blocked or getattr(view, 'suspended', False):
                    baseline = marker.matrix_world.copy()
                    if binding.applied is not None:
                        applied = binding.applied
                        baseline = dropped.pose_matrix(dropped.sync.Pose(applied.position,
                            *object_transform.basis(*applied.rotation), applied.scale), convention)
                    self.waiting[binding.uid] = WaitingLink(marker, value, baseline, convention,
                        binding.applied is None, binding.blocked or binding.error or 'Waiting to reconnect')
                    continue
                target = reach_model.DroppedObject(binding.definition, (0, binding.handle), view.map, view.connections)
                matrix = marker.evaluated_get(context.evaluated_depsgraph_get()).matrix_world.copy()
                link = dropped.Link(marker, context.scene, context.view_layer, convention,
                    dropped.sync.Sync(self.stream.session, target), matrix, observed=matrix.copy(),
                    identity=object_transform.selection_key(value),
                    force_write=not object_transform.same_pose(replace(value, expected_handle=binding.handle), binding.applied),
                    pending_wake=binding.holding and not binding.released,
                    selected=marker.select_get(), scenario_value=value)
                self.links.append(link)
            except (ValueError, ReferenceError): continue

    def tick(self, context, transform, *, blocked=False):
        from . import haloscript_dropped as dropped
        try:
            if not self.ensure_connection(): return
            self.stream.check()
        except (ValueError, RuntimeError, OSError) as exc:
            if self.reconnect is None: raise
            self.reconnect.pause('Waiting to reconnect')
            self.suspend('Waiting to reconnect')
            for item in self.waiting.values(): item.error = str(exc)
            self.status = f'Waiting to reconnect: {exc}'
            return
        # A pending initial write belongs to its original marker even if the
        # active selection changes. Deletion/retargeting invalidates the reply.
        completed = self.stream.future is not None and self.stream.future.done()
        if completed:
            try: result = self.stream.future.result()
            except (ValueError, RuntimeError, OSError) as exc: result = str(exc)
            self.stream.future = None
            pending, self.pending = self.pending, None
            if isinstance(result, dropped.sync.DropResult) and pending is not None:
                marker, value, matrix, convention = pending
                try:
                    valid = (bool(marker.as_pointer()) and context.scene.objects.get(marker.name) == marker
                             and dropped.CoordinateSystem.from_scene(utils.get_scene_props()) == convention
                             and object_transform.selection_key(sample(context, ob=marker,
                                 selected_only=False)) == object_transform.selection_key(value))
                except (ReferenceError, ValueError): valid = False
                if valid:
                    link = dropped.Link(marker, context.scene, context.view_layer, convention,
                        dropped.sync.Sync(self.stream.session, result.target), matrix,
                        submitted=matrix, writing=True)
                    link.identity = object_transform.selection_key(value)
                    link.scenario_value = value
                    link.accept(result.pose, link.sample(), editing=transforming(context))
                    self.links.append(link)
                self.status = result.message
            else:
                self.status = str(result)
                if pending is not None:
                    marker, value, matrix, convention = pending
                    try:
                        self.waiting[marker.session_uid] = WaitingLink(marker, value, matrix, convention,
                            True, str(result), time.monotonic() + RETRY_INTERVAL)
                    except ReferenceError: pass

        marker = context.view_layer.objects.active
        linked = next((link for link in self.links if link.marker == marker), None)
        if linked is not None and transform is not None and linked.identity != object_transform.selection_key(transform):
            linked.stream.close()
            self.links.remove(linked)
            linked = None
        # Initial scenario resolution and prefab updates share the same worker
        # with existing followers, without accumulating queued exchanges.
        occupied = any(link.future is not None and not link.future.done() for link in self.links)
        self.recover_tick(context, blocked=blocked or occupied or self.stream.future is not None)
        linked = next((link for link in self.links if link.marker == marker), None)
        if (not blocked and not occupied and not (completed and self.links)
                and self.stream.future is None and self.resolving is None and transform is not None and linked is None
                and getattr(marker, 'session_uid', None) not in self.waiting):
            self.stream.selection = object_transform.selection_key(transform)
            scenario_object = isinstance(transform, object_transform.Transform)
            if scenario_object:
                matrix = marker.evaluated_get(context.evaluated_depsgraph_get()).matrix_world.copy()
                convention = dropped.CoordinateSystem.from_scene(utils.get_scene_props())
                self.pending = (marker, transform, matrix, convention)
            self.stream.future = self.stream.submit(transform, link=scenario_object)
        errors = dropped.update_links(self.links, wake_physics=self.wake_physics,
            blocked=lambda pid: blocked or self.stream.future is not None or self.resolving is not None,
            on_error=self.lose_link)
        if errors:
            self.status = 'Recovering object links'
        elif self.links:
            count = len(self.links)
            self.status = f'Syncing {count} scenario object{"s" if count != 1 else ""} in both directions'
            error = next((link.error for link in self.links if link.error), '')
            if error: self.status = error
        if self.waiting:
            self.status = f'{len(self.links)} linked; {len(self.waiting)} waiting to reconnect'


@dataclass
class Resources:
    operator: object
    wm: object
    window: object
    scene: object
    stream: object
    timer: object = None
    follow: object = None
    undoing: bool = False
    undo_scene_uid: int = 0


_resources = None
_handoff = None


def resume_game_view(view):
    """Stopping the renderer must not stop previously established object sync."""
    global _handoff
    if view.edits is None or not view.edits.bindings or active() is not None: return
    if view.window not in tuple(bpy.context.window_manager.windows) or view.window.scene != view.scene: return
    from . import haloscript
    with bpy.context.temp_override(window=view.window):
        session = view.session
        if haloscript._selected(bpy.context) is not session: return
        _handoff = view
        try:
            if bpy.ops.nwo.haloscript_transform() != {'RUNNING_MODAL'}:
                raise ValueError(bpy.context.window_manager.nwo_haloscript.transform.status)
        finally: _handoff = None


def close():
    global _resources
    resources, _resources = _resources, None
    if resources is None: return
    if resources.follow is not None: resources.follow.close()
    resources.stream.close()
    if resources.timer is not None:
        try: resources.wm.event_timer_remove(resources.timer)
        except (ReferenceError, RuntimeError, ValueError): pass


def active():
    if _resources is not None:
        r = _resources
        if r.undoing: return r
        try:
            valid = (bool(r.operator.as_pointer()) and r.window in tuple(r.wm.windows)
                     and r.window.scene == r.scene)
        except (ReferenceError, RuntimeError): valid = False
        if not valid: close()
    return _resources


@persistent
def before_undo(*_):
    r = active()
    if r is None or r.follow is None: return
    r.undo_scene_uid = r.scene.session_uid
    r.undoing = True
    # Undo replaces Blender's RNA objects. Stop queued writes and retain plain
    # scenario identities/baselines before those object references disappear.
    for link in r.follow.links:
        link.force_write |= bool(link.future is not None and link.writing)
    r.follow.suspend('Restoring transforms after undo')


@persistent
def after_undo(*_):
    r = _resources
    if r is None or not r.undoing: return
    try:
        scene = r.window.scene
        if scene.session_uid != r.undo_scene_uid:
            close()
            return
        r.scene = scene
        objects = {ob.session_uid: ob for ob in r.window.view_layer.objects}
        for uid, item in tuple(r.follow.waiting.items()):
            marker = objects.get(uid)
            if marker is None:
                del r.follow.waiting[uid]
            else:
                item.marker = marker
        # Continuous revalidates the map, source scenario, tag and complete ID
        # before applying the restored pose, retaining edits over stale reads.
        r.undoing = False
    except (ReferenceError, RuntimeError):
        close()


def register_runtime():
    for handlers in (bpy.app.handlers.undo_pre, bpy.app.handlers.redo_pre): handlers.append(before_undo)
    for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post): handlers.append(after_undo)


def unregister_runtime():
    close()
    for handlers in (bpy.app.handlers.undo_pre, bpy.app.handlers.redo_pre):
        if before_undo in handlers: handlers.remove(before_undo)
    for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
        if after_undo in handlers: handlers.remove(after_undo)


def recover_missing_ids(context, stream):
    """Recover the scene once on start, before sampling or moving any object."""
    session = stream.session
    game = session.protocol.game
    if game not in object_transform.UID_GAMES:
        return 0
    missing = any(ob.type == 'EMPTY' and ob.nwo.marker_type == SCENARIO_OBJECT
                  and (not ob.nwo.scenario_object_identifier or not ob.nwo.scenario_object_source_scenario)
                  for ob in context.scene.objects)
    if not missing:
        return 0
    if utils.get_game() != game:
        raise ValueError('Select the same game in Blender and the connected tool')
    tags_root = Path(session.project_path) / 'tags'
    if Path(utils.get_tags_path()).resolve() != tags_root.resolve():
        raise ValueError('Select the same project in Blender and the connected tool')
    stream.check()
    if not stream.context[0]:
        raise ValueError('Load a scenario in the tool before syncing objects')
    from .scenario.objects import recover_scenario_object_ids
    recovered, _ = recover_scenario_object_ids(context, scenario_path=stream.context[0],
        tags_root=tags_root, game=game, validate=stream.check)
    return len(recovered)


class NWO_OT_HaloScriptTransform(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_transform'
    bl_label = 'Sync Object or Prefab'
    bl_description = 'Sync scenario objects both ways. Prefab transforms go from Blender to the game'
    bl_options = {'INTERNAL'}

    @classmethod
    def description(cls, context, properties):
        if active() is not None:
            return 'Stop syncing scenario objects and prefabs'
        from . import haloscript,game_view
        try:session=haloscript._selected(context)
        except (OSError,ValueError):session=None
        if game_view.sapien_session(session):
            return 'Scenario object edits sync automatically in Sapien Live View; recheck imported scenario identities'
        game = utils.get_game()
        if game == 'reach' or game in object_transform.NATIVE_POSE_GAMES:
            return cls.bl_description + '\nRequires TagTest launched from Foundry'
        return cls.bl_description

    def execute(self, context):
        global _resources
        props = context.window_manager.nwo_haloscript.transform
        if active():
            close()
            props.status = 'Object sync stopped'
            return {'FINISHED'}
        from . import haloscript, haloscript_quick, game_view
        try:
            session = haloscript._selected(context)
            if game_view.gameplay_preview(session):
                raise ValueError('TagTest Live View is gameplay-only in this build')
            controller=game_view.sapien_object_sync(session)
            if controller is not None:
                from types import SimpleNamespace
                def check():
                    if controller.failed:raise ValueError(controller.status or 'Sapien live authoring is paused; reload Live View')
                    view=controller.view
                    if (view.scene!=context.scene or session.info().state!='connected'
                            or session.info().connections!=view.connections
                            or game_view._live is not view):
                        raise ValueError('The Sapien scenario or connection changed; reconnect Live View')
                    from ..game.scenario_sync_state import model_context
                    if model_context(session)!=view.map:raise ValueError('The Sapien scenario changed; reconnect Live View')
                check()
                recover_missing_ids(context,SimpleNamespace(session=session,context=controller.view.map,check=check))
                controller.next_scan=0.
                controller.placements.restore()
                controller.changed_objects.update(ob.session_uid for ob in context.selected_objects)
                props.status=''
                return {'FINISHED'}
            if game_view.object_sync_running(session):
                props.status = ''
                return {'FINISHED'}
            if game_view.sapien_session(session):
                raise ValueError('Start Sapien Live View to sync scenario object edits')
            if _handoff is None and haloscript._busy(session.pid):
                raise ValueError('Finish the current command before syncing objects')
            stream = (_handoff.stream if _handoff is not None and getattr(_handoff, 'suspended', False)
                      else object_transform.Sync(session, scenario=haloscript_quick.default_scenario()))
            _resources = Resources(self, context.window_manager, context.window, context.scene, stream)
            recovered = 0 if _handoff is not None else recover_missing_ids(context, stream)
            # Sync may start while no eligible object is selected.
            message = ''
            try: transform = sample(context)
            except ValueError as exc:
                transform = None
                message = str(exc)
            _resources.follow = Continuous(stream, wake_physics=props.wake_physics)
            if _handoff is not None:
                _resources.follow.adopt_game_view(context, _handoff)
                if not _resources.follow.links and not _resources.follow.waiting:
                    raise ValueError('No valid Game View object links remain')
                if getattr(_handoff, 'suspended', False): _resources.follow.suspend('Waiting to reconnect')
            _resources.follow.tick(context, transform)
            _resources.stream = _resources.follow.stream
            props.status = message or 'Syncing selected objects and prefabs'
            if recovered:
                props.status = f'Recovered {recovered} scenario IDs; {props.status}'
            _resources.timer = context.window_manager.event_timer_add(object_transform.INTERVAL, window=context.window)
            context.window_manager.modal_handler_add(self)
            return {'RUNNING_MODAL'}
        except Exception as exc:
            close()
            props.status = str(exc)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def modal(self, context, event):
        r = active()
        if r is None or r.operator is not self: return {'CANCELLED'}
        if r.undoing: return {'PASS_THROUGH'}
        if event.type != 'TIMER': return {'PASS_THROUGH'}
        from . import haloscript, haloscript_quick
        props = r.wm.nwo_haloscript.transform
        try:
            with context.temp_override(window=r.window):
                if haloscript._selected(context) is not r.stream.session:
                    raise ValueError('The selected tool changed; restart object sync')
                scenario = haloscript_quick.default_scenario()
                if scenario and object_transform.key(scenario).removesuffix('.scenario') != object_transform.key(r.stream.context[0]):
                    raise ValueError('The Blender scenario changed; restart object sync')
                try:
                    transform, message = sample(context), ''
                except ValueError as exc:
                    transform, message = None, str(exc)
                r.follow.tick(context, transform, blocked=haloscript._busy(r.stream.session.pid))
                r.stream = r.follow.stream
                props.status = r.follow.status or message or 'Syncing selected objects and prefabs'
            return {'PASS_THROUGH'}
        except Exception as exc:
            close()
            props.status = str(exc)
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}

    def cancel(self, context):
        if _resources is not None and _resources.operator is self: close()


def draw(layout, context, session=None, busy=False):
    from . import haloscript_dropped, game_view
    if game_view.gameplay_preview(session):
        return
    haloscript_dropped.draw_status(layout, context, session, boxed=True)
    game = session.protocol.game if session is not None else utils.get_game()
    if game not in object_transform.GAMES:
        layout.label(text='Live object transforms require a supported Halo editing kit')
        return
    props = context.window_manager.nwo_haloscript.transform
    box = layout.box()
    box.label(text='Objects & Prefabs' if game in prefab_transform.GAMES else 'Scenario Objects', icon='OBJECT_ORIGIN')
    box = box.column(align=True)
    ob = context.view_layer.objects.active
    prefab = is_prefab(ob)
    scenario_object = ob is not None and ob.type == 'EMPTY' and ob.nwo.marker_type == SCENARIO_OBJECT
    if prefab or scenario_object:
        box.label(text=ob.name)
    else:
        box.label(text='Select a Scenario Object or prefab' if game in prefab_transform.GAMES else 'Select a Scenario Object')
    controller=game_view.sapien_object_sync(session)
    if controller is not None:
        box.label(text='Sapien authoring paused' if controller.failed else 'Syncing in Sapien Live View',
                  icon='ERROR' if controller.failed else 'LINKED')
        if controller.failed:
            import textwrap
            for line in textwrap.wrap(controller.status,width=45):box.label(text=line)
        else:
            box.prop(props, 'wake_physics_after_transform')
            row=box.row();row.enabled=not busy
            row.operator('nwo.haloscript_transform',text='Recheck Object Sync',icon='FILE_REFRESH')
        return
    if game_view.object_sync_running(session):
        box.label(text='Syncing in Live View', icon='LINKED')
        box.prop(props, 'wake_physics')
        return
    running = active() is not None
    settings = box.column(align=True)
    settings.enabled = not running
    if not prefab:
        settings.prop(props, 'wake_physics')
        if scenario_object and not ob.nwo.scenario_object_unique_name:
            if game in object_transform.NAMED_ONLY_GAMES:
                box.label(text='Placement needs a unique name', icon='INFO')
            elif game in object_transform.UID_GAMES and not (ob.nwo.scenario_object_identifier and ob.nwo.scenario_object_source_scenario):
                box.label(text='Missing ID. Sync will look it up', icon='INFO')
    row = box.row()
    row.enabled = running or session is not None and session.info().state == 'connected' and not busy
    row.operator('nwo.haloscript_transform', text='Stop Object Sync' if running else 'Start Object Sync',
                 icon='PAUSE' if running else 'PLAY')


def sync_status(context, session):
    """Runtime-only rows; no status or game handles are saved into the blend."""
    from . import game_view
    rows = {}
    view = game_view._live
    if view is not None and view.session is session and view.edits is not None:
        for uid, binding in view.edits.bindings.items():
            rows[uid] = (binding.name, binding.state, binding.blocked or binding.error)
        if view.binding_future is not None:
            for item in view.binding_matrices:
                rows.setdefault(item.uid, (item.name, 'Linking', 'Reading the current game pose'))
        rows.update(getattr(view, 'selection_errors', {}))
    resources = active()
    if resources is not None and resources.stream.session is session and resources.follow is not None:
        follow = resources.follow
        if follow.pending is not None:
            marker = follow.pending[0]
            try: rows[marker.session_uid] = (marker.name, 'Linking', '')
            except ReferenceError: pass
        for link in follow.links:
            try:
                rows[link.marker.session_uid] = (link.marker.name,
                    error_state(link.error) if link.error else 'Linked', link.error)
            except ReferenceError: continue
        for uid, item in follow.waiting.items():
            try: rows[uid] = (item.marker.name, error_state(item.error), item.error)
            except ReferenceError: continue
    return rows


def draw_sync_status(layout, context, session):
    import textwrap
    rows = sync_status(context, session)
    if not rows: return
    states = ('Linked', 'Linking', 'Missing in game', 'Waiting to reconnect', 'Sync blocked')
    icons = ('LINKED', 'TIME', 'HIDE_ON', 'TIME', 'ERROR')
    counts = {state: sum(row[1] == state for row in rows.values()) for state in states}
    box = layout.box()
    box.label(text='Object Sync', icon='LINKED')
    for state, icon in zip(states, icons):
        if counts[state]: box.label(text=f'{state}: {counts[state]}', icon=icon)
    marker = context.view_layer.objects.active
    current = rows.get(marker.session_uid) if marker is not None else None
    if current is not None:
        box.label(text=f'{current[0]}: {current[1]}')
        for line in textwrap.wrap(current[2], width=45): box.label(text=line)
    props = context.window_manager.nwo_haloscript.transform
    box.prop(props, 'show_sync_details', icon='TRIA_DOWN' if props.show_sync_details else 'TRIA_RIGHT', emboss=False)
    if props.show_sync_details:
        for name, state, detail in sorted(rows.values(), key=lambda row: (row[1] == 'Linked', row[0].casefold())):
            column = box.column(align=True)
            column.label(text=f'{name}: {state}', icon=icons[states.index(state)])
            if detail and (current is None or name != current[0]):
                for line in textwrap.wrap(detail, width=45): column.label(text=line)


property_classes = (NWO_HaloScriptTransformProperties,)
operator_classes = (NWO_OT_HaloScriptTransform,)
