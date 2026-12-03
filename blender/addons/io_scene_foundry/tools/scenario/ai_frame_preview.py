"""Resolve Reach AI spawn frames and convert poses between world and node space."""
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import lru_cache
from math import isclose, isfinite
from types import SimpleNamespace

import bpy
from bpy.app.handlers import persistent
from mathutils import Euler, Matrix, Vector

from ...coordinate_system import CoordinateSystem, placement_matrix
from ...game.object_transform import key
from ...scenario_object_identity import ObjectIdentifier
from ...tags import scenario_reference_frames as frames
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from ...tags.scenario_save_history import current, transaction
from ...tags.scenario_ai_edits import draft_frame
from ...tags.scenario_attachment_markers import Catalog
from ...tags.scenario_node_orientations import read_node_orientations
from . import ai, attachments, node_poses, save_history, script_points


@dataclass(frozen=True)
class Binding:
    frame: frames.Frame
    rest: frames.Transform | None
    owner_name: str = ''
    node_name: str = ''
    moving_surface: bool | None = None


# Only observe imported anchors for scenarios which have requested an offline
# projection. Cache invalidation never scans the scene in a viewport redraw.
_watched = {}
_revisions = {}
_refresh = {}
_history_version = 0


def clear_watch(*, restore=False):
    global _history_version
    _history_version += 1
    _refresh.clear()
    if bpy.app.timers.is_registered(refresh_helpers):
        bpy.app.timers.unregister(refresh_helpers)
    if restore:
        _refresh.update({uid: {path for path, _ in anchors.values()}
                         for uid, anchors in _watched.items() if anchors})
        if _refresh:
            bpy.app.timers.register(refresh_helpers, first_interval=.12)
    _watched.clear()
    _revisions.clear()


def refresh_helpers():
    pending = _refresh.copy()
    _refresh.clear()
    for window in bpy.context.window_manager.windows:
        paths = pending.pop(window.scene.session_uid, ())
        if paths:
            with bpy.context.temp_override(window=window):
                for path in paths:
                    restore_helpers(bpy.context, path)


@persistent
def placement_moved(scene, depsgraph):
    watched = _watched.get(scene.session_uid)
    if not watched:
        return
    from .. import game_view
    if game_view._live is not None and game_view._live.scene == scene:
        return
    for update in depsgraph.updates:
        if not update.is_updated_transform or not isinstance(update.id, bpy.types.Object):
            continue
        ob = update.id.original
        entry = watched.get(ob.session_uid)
        if entry is None:
            continue
        world = tuple(tuple(row) for row in ob.matrix_world)
        if entry[1] == world:
            continue
        watched[ob.session_uid] = (entry[0], world)
        _revisions[scene.session_uid] = _revisions.get(scene.session_uid, 0) + 1
        _refresh.setdefault(scene.session_uid, set()).add(entry[0])
    if _refresh and not bpy.app.timers.is_registered(refresh_helpers):
        bpy.app.timers.register(refresh_helpers, first_interval=.12)


def source_stamp(scene, path):
    stat = path.stat()
    return stat.st_mtime_ns, stat.st_size, save_history.epoch(scene, path), pose_stamp(scene)


@lru_cache(maxsize=4)
def posed_markers(scene, count):
    # Rebuild the roster on membership changes. Only objects carrying a
    # placement pose need to be consulted when drawing a cached overlay.
    return tuple(ob for ob in scene.objects if ob.type == 'EMPTY' and ob.nwo.get(node_poses.POSE))


def pose_stamp(scene):
    try:
        posed = tuple((ob.session_uid, ob.nwo.scenario_object_source_scenario,
                      ob.nwo.scenario_object_identifier, ob.nwo.marker_game_instance_tag_name,
                      ob.nwo.get(node_poses.POSE))
                     for ob in posed_markers(scene, len(scene.objects)))
        return (scene.nwo.scale, scene.nwo.forward_direction, len(scene.objects), _history_version,
                _revisions.get(scene.session_uid, 0), posed)
    except ReferenceError:
        # Replacing a Blender object can keep the scene's object count constant.
        posed_markers.cache_clear()
        return pose_stamp(scene)


def pose_overrides(scene, path, root, requested=None):
    from . import object_edits
    from .objects import SCENARIO_OBJECT
    cs = CoordinateSystem.from_scene(scene.nwo)
    keys = None if requested is None else {frame.object_id.key for frame in requested}
    result = {}
    watched = _watched.setdefault(scene.session_uid, {})
    for ob in object_edits.markers(scene, root):
        props = ob.nwo
        if not props.scenario_object_source_scenario or root / props.scenario_object_source_scenario != path:
            continue
        try:
            owner = ObjectIdentifier.decode(props.scenario_object_identifier)
        except ValueError:
            continue
        if (not isinstance(owner, ObjectIdentifier) or owner.type not in frames.ANCHOR_TYPES or
                (keys is not None and owner.key not in keys)):
            continue
        matrix = ob.matrix_world.copy()
        watched[ob.session_uid] = (path, tuple(tuple(row) for row in matrix))
        # Save Scenario Tag writes a separate parent relationship for attached
        # placements. Their displayed transform is not an independent placement.
        if owner.key in result or (ob.parent and ob.parent.nwo.marker_type == SCENARIO_OBJECT):
            result[owner.key] = None
            continue
        world = placement_matrix(matrix, cs.to_world_scale, cs.to_halo_rotation, marker=True)
        result[owner.key] = (node_poses.definition(props), node_poses.staged(props), world)
    return result


def pose_changed(context, path):
    posed_markers.cache_clear()
    restore_helpers(context, path)


def restore_helpers(context, path):
    from . import cue_frames, cues, jump_hint_frames, navigation_edit, navigation_frames, script_point_frames
    if path is None or not script_point_frames.offline(context):
        return
    scene = context.scene
    for draft, restore in ((script_points.draft_for(scene), script_point_frames.restore_saved),
                           (cues.draft_for(scene), cue_frames.restore)):
        if draft and draft.source == str(path):
            restore(draft)
    draft = navigation_edit.draft_for(scene)
    if draft and draft.source == str(path):
        navigation_frames.restore_saved(context, draft)
    jump_hint_frames.restore_saved(context, path)


@contextmanager
def frame_document(scene, path, root):
    scope = nullcontext() if current() else transaction(save_history.floor_reads(scene, path))
    with scope, read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        yield doc


def rest_transform(data, row, frame, *, overrides=None, definition=''):
    owner = row.field('object data').as_struct()
    parent = owner.field('parent id').as_struct().field('parent object').value
    if parent != -1 or owner.field('transform flags').get_flag('mirrored'):
        return None
    scale = owner.field('scale').value or 1.
    if not isfinite(scale) or scale <= 0.:
        return None
    if overrides and frame.object_id.key in overrides and overrides[frame.object_id.key] is None:
        return None
    override = (overrides or {}).get(frame.object_id.key)
    p = owner.field('position').value.to_array()
    r = owner.field('rotation').value
    world = Matrix.LocRotScale(Vector(p), Euler((r.roll, -r.pitch, r.yaw), 'ZYX'), Vector.Fill(3, scale))
    pose = read_node_orientations(owner)
    if override:
        reference, staged, authored = override
        if key(reference) != key(definition):
            return None
        if staged is not None:
            pose = staged if staged.node_count else None
        # Preserve tag floats for unchanged imports: Blender can round the
        # unit/axis round trip, especially on a large level.
        if any(not isclose(a, b, rel_tol=1e-7, abs_tol=1e-6)
               for raw, current in zip(world, authored) for a, b in zip(raw, current)):
            lengths = [column.length for column in authored.to_3x3().col]
            if authored.determinant() <= 0 or min(lengths) <= 1e-6 or max(lengths) - min(lengths) > 1e-4:
                return None
            scale, world = lengths[0], authored
    world = world @ attachments.node_matrix(data, frame.node, pose)
    axes = world.to_3x3() * (1. / scale)
    return frames.Transform.from_node(frame, (scale, *(v for axis in axes.col for v in axis), *world.translation))


def read(document, bindings, *, overrides=None, scene=None):
    """Resolve (frame index, structure BSP) pairs once, outside viewport drawing.

    A valid frame can have a live transform even when its saved model is missing.
    A BSP selector is independent of the frame. -1 is common on shipped local starts.
    """
    if document.game != 'reach':
        return {}
    root = document.tag.root()
    table = frames.catalog(document)
    bsps = document.block(root, 'structure bsps')

    def valid_bsp(index):
        return 0 <= index < len(bsps) and document.reference(bsps[index], 'structure bsp') is not None

    requested = {}
    for index, bsp in bindings:
        if type(index) is not int or type(bsp) is not int:
            continue
        frame = table[index] if 0 <= index < len(table) else draft_frame(index)
        if frame is None:
            continue
        if bsp != -1 and not valid_bsp(bsp):
            continue
        if frame.object_id.source == 0 and not valid_bsp(frame.object_id.origin_bsp):
            continue
        try:
            frame.validate_new()
        except ValueError:
            continue
        requested[index, bsp] = frame
    if not requested:
        return {}

    if scene is not None:
        overrides = pose_overrides(scene, document.system_path, document.tags_root, requested.values())
    models = Catalog(document)
    wanted = {frame.object_id.key for frame in requested.values() if frame.object_id.source == 1}
    placements = frames.placement_anchors(document, wanted)
    from ...tags.scenario_floor_points import moving_surface_nodes
    surfaces = moving_surface_nodes(document, requested.values())
    resolved = {}
    for frame in set(requested.values()):
        owner = placements.get(frame.object_id.key)
        rest = None
        owner_name = node_name = ''
        if owner is not None:
            _, row, definition, owner_name = owner
            try:
                data = models.get(definition)
                if 0 <= frame.node < len(data['node_names']):
                    node_name = data['node_names'][frame.node]
                rest = rest_transform(data, row, frame, overrides=overrides, definition=definition)
            except (OSError, ValueError, RuntimeError, document.api.BlamTagsError):
                pass
        moving_surface = (frame.object_id.key, frame.node) in surfaces if surfaces is not None else None
        resolved[frame] = Binding(frame, rest, owner_name, node_name, moving_surface)
    return {key: resolved[frame] for key, frame in requested.items()}


def world_matrix(scene, position, rotation, transform):
    """Compose local yaw/pitch/roll with a bind or sampled frame, including its axis projection."""
    if transform is None or len(position) != 3 or len(rotation) != 3 or not all(
            isfinite(v) for v in (*position, *rotation)):
        return None
    point = SimpleNamespace(position=position, rotation=rotation)
    return script_points.frame_matrix(scene, transform) @ ai.spawn_matrix(point, scene.nwo)


def saved_anchors(document, requested, *, overrides=None):
    bindings = read(document, [(frames.draft_selector(frame), -1) for frame in requested], overrides=overrides)
    return {binding.frame: binding for binding in bindings.values() if binding.rest is not None}


def reframe_pose(position, rotation, previous, target):
    """Keep the spawn origin, forward and up across Reach's projected node axes."""
    yaw, pitch, roll = rotation
    angles = Euler((roll, -pitch, yaw), 'ZYX')
    basis = angles.to_matrix()
    forward, up = basis.col[0].copy(), basis.col[2].copy()
    for transform, to_world in ((previous, True), (target, False)):
        if transform is None:
            continue
        position = transform.point(position, to_world=to_world)
        sign = 1 if transform.scale > 0. else -1
        forward = Vector(transform.direction(forward, to_world=to_world)) * sign
        up = Vector(transform.direction(up, to_world=to_world)) * sign
    basis = Matrix((forward, up.cross(forward), up)).transposed()
    result = basis.to_euler('ZYX', angles)
    return tuple(position), (result.z, -result.y, result.x)
