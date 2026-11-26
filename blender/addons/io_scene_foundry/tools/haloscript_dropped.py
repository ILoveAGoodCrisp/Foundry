"""Blender markers linked to exact, transient HaloScript drop instances."""
from dataclasses import dataclass
from pathlib import Path
import textwrap
import time

import bpy
from bpy.app.handlers import persistent
from mathutils import Matrix, Vector

from .. import utils
from ..coordinate_system import CoordinateSystem, placement_matrix
from ..game import dropped_object_sync as sync
from . import haloscript_transform
from . import haloscript_dropped_placements as placements

INTERVAL = 1 / 30
_links = []
_status = ''
_undoing = False
_undo_links = []


def pose_matrix(pose, convention):
    pose.validate()
    forward, up = Vector(pose.forward).normalized(), Vector(pose.up).normalized()
    left = up.cross(forward).normalized()
    matrix = Matrix((forward, left, forward.cross(left))).transposed().to_4x4()
    matrix = matrix @ Matrix.Scale(pose.scale, 4)
    matrix.translation = pose.position
    return placement_matrix(matrix, 1 / convention.to_world_scale,
                            convention.from_halo_rotation, marker=True)


def matrix_pose(matrix, convention):
    # Reuse the existing checks for scale, shear and finite evaluated matrices.
    haloscript_transform.matrix_components(matrix)
    world = placement_matrix(matrix, convention.to_world_scale,
                             convention.to_halo_rotation, marker=True)
    pose = sync.Pose(tuple(world.translation), tuple(world.col[0].to_3d().normalized()),
                     tuple(world.col[2].to_3d().normalized()), matrix.to_scale().x)
    pose.validate()
    return pose


def same_matrix(a, b):
    return all(abs(x-y) <= 1e-5 for ra, rb in zip(a, b) for x, y in zip(ra, rb))


def transforming(scene):
    return any(operator.bl_idname.startswith('TRANSFORM_OT_')
               for window in bpy.context.window_manager.windows if window.scene == scene
               for operator in window.modal_operators)


@dataclass(eq=False)
class Link:
    marker: object
    scene: object
    view_layer: object
    convention: object
    stream: object
    baseline: object
    submitted: object = None
    future: object = None
    error: str = ''
    writing: bool = False
    variant: str = ''
    permutations: tuple = ()
    observed: object = None
    revision: int = 0
    changed_at: float = 0.
    editing: bool = False
    pending_wake: bool = False
    waking: bool = False
    wake_enabled: bool = False
    selected: bool = True
    identity: object = None  # Scenario addressing used to establish this link.
    force_write: bool = False  # A handed-off edit has not yet been acknowledged.
    scenario_value: object = None  # Original scenario address, retained for reconnects.

    def observe(self, matrix, editing, now):
        if self.observed is not None and (not same_matrix(matrix, self.observed) or editing and not self.editing):
            self.revision += 1
            self.changed_at = now
        self.observed = matrix.copy()
        self.editing = editing

    def sample(self):
        if (not self.marker.as_pointer() or self.scene.objects.get(self.marker.name) != self.marker
                or self.view_layer.objects.get(self.marker.name) != self.marker):
            raise ValueError('The linked marker was removed')
        self.stream.check()
        return self.marker.evaluated_get(self.view_layer.depsgraph).matrix_world.copy()

    def finish(self, matrix, *, editing=False):
        result = self.future.result()
        self.future = None
        if self.waking:
            self.waking = False
            if result:
                self.pending_wake = False
            return
        self.accept(result, matrix, editing=editing)

    def accept(self, pose, matrix, *, editing=False):
        """Accept an acknowledged exchange without replacing newer edits."""
        if self.writing:
            self.baseline = self.submitted
            self.pending_wake = True
            self.force_write = False
        # A slow readback must never overwrite a newer Blender edit.
        if not editing and same_matrix(matrix, self.submitted):
            desired = pose_matrix(pose, self.convention)
            if not same_matrix(matrix, desired):
                self.marker.matrix_world = desired
                self.view_layer.update()
            self.baseline = self.sample()
        # Game readback is not a new Blender edit and must not schedule a wake.
        self.observed = self.sample()


def import_geometry(context, marker, permutations):
    from .importer import import_game_instance_geometry
    return import_game_instance_geometry(context, marker, permutations=permutations)


def create(context, session, result, *, geometry=None):
    global _status
    stream = sync.Sync(session, result.target)
    if geometry is None:
        geometry = context.window_manager.nwo_haloscript.model.import_geometry
    convention = CoordinateSystem.from_scene(utils.get_scene_props())
    marker = bpy.data.objects.new(Path(result.target.tag).stem + ' (Live)', None)
    selected, active_object = tuple(context.selected_objects), context.view_layer.objects.active
    try:
        context.scene.collection.objects.link(marker)
        marker.empty_display_type = 'ARROWS'
        marker.empty_display_size = convention.distance(.25, world_units=True)
        marker.show_in_front = True
        marker.nwo.marker_type = haloscript_transform.GAME_INSTANCE
        marker.nwo.marker_game_instance_tag_name = result.target.tag
        marker.nwo.marker_game_instance_tag_variant_name = result.variant
        # A live preview must not silently become a permanent exported placement.
        marker.nwo.export_this = False
        marker.nwo['live_drop_geometry'] = geometry
        marker.matrix_world = pose_matrix(result.pose, convention)
        if geometry:
            import_geometry(context, marker, result.permutations)
        for ob in context.selected_objects:
            ob.select_set(False)
        marker.select_set(True)
        context.view_layer.objects.active = marker
        context.view_layer.update()
        link = Link(marker, context.scene, context.view_layer, convention, stream,
                    marker.matrix_world.copy(), variant=result.variant, permutations=result.permutations,
                    observed=marker.matrix_world.copy())
        if not bpy.app.timers.is_registered(tick):
            bpy.app.timers.register(tick, first_interval=INTERVAL)
        _links.append(link)
    except Exception:
        stream.close()
        bpy.data.objects.remove(marker, do_unlink=True)
        for ob in selected:
            ob.select_set(True)
        context.view_layer.objects.active = active_object
        raise
    _status = 'Linked markers sync in both directions'
    return marker


def refresh_appearance(context, session, result):
    """Refresh only markers bound to the instance whose appearance command succeeded."""
    updated = 0
    for link in tuple(_links):
        if link.stream.session is not session or link.stream.target != result.target:
            continue
        link.sample()  # Reject removed markers and expired map/connection bindings.
        marker = link.marker
        if sync.object_transform.key(marker.nwo.marker_game_instance_tag_name) != sync.object_transform.key(result.target.tag):
            raise ValueError('The linked marker references a different object tag')
        # Keep the last acknowledged game appearance even if the mesh import
        # fails, so a later partial edit still includes earlier region changes.
        if result.variant is not None:
            link.variant, link.permutations = result.variant, ()
        else:
            permutations = dict(link.permutations)
            permutations.update(result.permutations)
            link.permutations = tuple(sorted(permutations.items()))
        placements.appearance_changed(link)
        with context.temp_override(scene=link.scene, view_layer=link.view_layer):
            selected, active_object = tuple(context.selected_objects), link.view_layer.objects.active
            previous_variant = marker.nwo.marker_game_instance_tag_variant_name
            try:
                marker.nwo.marker_game_instance_tag_variant_name = link.variant
                if marker.nwo.get('live_drop_geometry', True):
                    import_geometry(context, marker, link.permutations)
                link.view_layer.update()
            except Exception:
                marker.nwo.marker_game_instance_tag_variant_name = previous_variant
                raise
            finally:
                # Import helpers select their result. An asynchronous refresh
                # must not take selection away from the user's current object.
                for ob in context.selected_objects:
                    ob.select_set(False)
                for ob in selected:
                    ob.select_set(True)
                link.view_layer.objects.active = active_object
        updated += 1
    return updated


def update_links(links, *, wake_physics, blocked, on_error=None):
    """Shared two-way loop for dropped markers and scenario placements."""
    from ..game import reach_object_batch as batch
    errors = []
    batches = {}
    # At most one outstanding exchange per tool, shared fairly among its links.
    occupied = {link.stream.session.pid for link in links
                if (link.future is not None and not link.future.done())
                or (getattr(link.stream, 'batch_future', None) is not None and not link.stream.batch_future.done())}
    for link in tuple(links):
        try:
            with bpy.context.temp_override(scene=link.scene, view_layer=link.view_layer):
                if CoordinateSystem.from_scene(utils.get_scene_props()) != link.convention:
                    raise ValueError('Scene units or forward axis changed; restart sync')
                matrix = link.sample()
                editing = transforming(link.scene)
                now = time.monotonic()
                link.observe(matrix, editing, now)
                link.wake_enabled = wake_physics
                link.selected = link.marker.select_get(view_layer=link.view_layer)
                if link.future is not None:
                    if not link.future.done():
                        continue
                    link.finish(matrix, editing=editing)
                    matrix = link.sample()
                pid = link.stream.session.pid
                if pid in occupied or blocked(pid):
                    continue
                wake_enabled = link.wake_enabled
                if not wake_enabled:
                    link.pending_wake = False
                changed = link.force_write or not same_matrix(matrix, link.baseline)
                if wake_enabled and link.pending_wake and not changed and not link.selected:
                    if pid in batches: continue  # Finish this batch before a release.
                    revision = link.revision
                    link.waking = True
                    link.future = link.stream.wake(lambda link=link, revision=revision:
                        link.wake_enabled and link.revision == revision and not link.selected)
                    occupied.add(pid)
                    links.remove(link)
                    links.append(link)
                    continue
                # Keep holding an acknowledged Blender pose until release;
                # subsequent game motion is read back without another wake.
                writing = changed or wake_enabled and link.pending_wake
                try:
                    pose = matrix_pose(matrix, link.convention) if writing else None
                    if pose is not None and batch.available(link.stream.session): batch.position(pose.position)
                except ValueError as exc:
                    link.error = str(exc)
                    continue  # Resume when the user fixes a nonuniform scale/shear.
                link.error = ''
                link.submitted = matrix
                link.writing = writing
                if batch.available(link.stream.session):
                    pending = batches.setdefault(pid, [])
                    pending.append((link, pose))
                    if len(pending) == batch.MAX_OBJECTS: occupied.add(pid)
                else:
                    link.future = link.stream.exchange(pose)
                    occupied.add(pid)
                links.remove(link)
                links.append(link)
        except Exception as exc:
            link.stream.close()
            links.remove(link)
            if on_error is not None: on_error(link, str(exc))
            errors.append(str(exc))
    for entries in batches.values():
        try:
            futures = sync.exchange_many([(link.stream, pose) for link, pose in entries])
            for (link, _), future in zip(entries, futures): link.future = future
        except Exception as exc:
            for link, _ in entries:
                link.stream.close()
                if link in links: links.remove(link)
                if on_error is not None: on_error(link, str(exc))
            errors.append(str(exc))
    return errors


def tick():
    global _status
    from . import haloscript
    if _undoing:
        return INTERVAL
    placements.tick(bpy.context, _links, blocked=haloscript._busy)
    errors = update_links(_links, wake_physics=bpy.context.window_manager.nwo_haloscript.model.wake_physics,
                          blocked=haloscript._busy)
    if errors:
        _status = f'Marker sync stopped: {errors[-1]}'
    return INTERVAL if _links or placements.records else None


@persistent
def clear(_=None):
    global _status, _undoing
    for link in _links:
        link.stream.close()
    _links.clear()
    placements.clear()
    _undo_links.clear()
    _undoing = False
    if bpy.app.timers.is_registered(tick):
        bpy.app.timers.unregister(tick)
    _status = ''


@persistent
def before_undo(*_):
    global _undoing
    _undoing = True
    _undo_links.clear()
    links = list(_links)
    links.extend(item.link for item in placements.records if item.link not in links)
    for link in links:
        try:
            _undo_links.append((link, link.marker.session_uid, link.scene.session_uid, link.view_layer.name,
                                link.stream.session, link.stream.target))
            link.force_write |= bool(link.future is not None and link.writing)
            link.stream.close()
            link.future = None
        except ReferenceError: pass
    for item in placements.records: item.close()


@persistent
def after_undo(*_):
    global _undoing
    for link, uid, scene_uid, layer_name, session, target in _undo_links:
        try:
            scene = next((scene for scene in bpy.data.scenes if scene.session_uid == scene_uid), None)
            layer = scene.view_layers.get(layer_name) if scene else None
            marker = next((ob for ob in layer.objects if ob.session_uid == uid), None) if layer else None
            if marker is None: raise ValueError('The linked marker was removed')
            link.marker, link.scene, link.view_layer = marker, scene, layer
            link.stream = sync.Sync(session, target)
            link.observed = None
        except (ValueError, RuntimeError, OSError, ReferenceError):
            if link in _links: _links.remove(link)
    _undo_links.clear()
    _undoing = False


class NWO_OT_HaloScriptUnlinkMarkers(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_unlink_markers'
    bl_label = 'Stop Linked Marker Sync'
    bl_description = 'Stop syncing markers for the selected tool, keeping the Blender markers and game objects'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        global _status
        from . import haloscript
        try:
            session = haloscript._selected(context)
        except (OSError, ValueError):
            return {'CANCELLED'}
        for link in tuple(_links):
            if link.stream.session is session:
                link.stream.close()
                _links.remove(link)
        placements.clear(session)
        _status = 'Linked marker sync stopped'
        return {'FINISHED'}


def draw(layout, context, session, busy=False):
    row = layout.row()
    reason = ''
    try:
        if session is None:
            raise ValueError('Linked markers require a supported Foundry-connected TagTest')
        sync.supported(session)
    except (OSError, ValueError, RuntimeError) as exc:
        reason = str(exc)
    row.enabled = not busy and (not reason or context.window_manager.nwo_haloscript.model.import_marker)
    row.prop(context.window_manager.nwo_haloscript.model, 'import_marker')
    row = layout.row()
    row.enabled = context.window_manager.nwo_haloscript.model.import_marker and not busy
    row.prop(context.window_manager.nwo_haloscript.model, 'import_geometry')
    row = layout.row()
    row.enabled = (context.window_manager.nwo_haloscript.model.import_marker
                   or any(link.stream.session is session for link in _links))
    row.prop(context.window_manager.nwo_haloscript.model, 'wake_physics')
    if reason:
        for line in textwrap.wrap(reason, 32):
            layout.label(text=line)
    draw_status(layout, context, session)


def draw_status(layout, context, session, *, boxed=False):
    owned = list(_links)
    owned.extend(item.link for item in placements.records if item.link not in owned)
    count = sum(link.stream.session is session for link in owned)
    if not count and not _status and not placements.records:
        return
    if boxed:
        layout = layout.box()
        layout.label(text='Linked Marker Transforms', icon='OBJECT_ORIGIN')
    if count:
        if boxed:
            selected = context.view_layer.objects.active
            if any(link.marker == selected and link.stream.session is session for link in _links):
                layout.label(text=selected.name)
            layout.label(text='Position, rotation and scale sync both ways')
        layout.operator('nwo.haloscript_unlink_markers', text=f'Stop Marker Sync ({count})', icon='PAUSE')
    for link in _links:
        if link.stream.session is session and link.error:
            for line in textwrap.wrap(f'{link.marker.name}: {link.error}', 55):
                layout.label(text=line)
    if _status:
        for line in textwrap.wrap(_status, 55):
            layout.label(text=line)
    placements.draw(layout, context, session)


def register():
    bpy.app.handlers.load_pre.append(clear)
    for handlers in (bpy.app.handlers.undo_pre, bpy.app.handlers.redo_pre): handlers.append(before_undo)
    for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post): handlers.append(after_undo)


def unregister():
    clear()
    if clear in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(clear)
    for handlers in (bpy.app.handlers.undo_pre, bpy.app.handlers.redo_pre):
        if before_undo in handlers: handlers.remove(before_undo)
    for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
        if after_undo in handlers: handlers.remove(after_undo)


operator_classes = (NWO_OT_HaloScriptUnlinkMarkers, *placements.operator_classes)
