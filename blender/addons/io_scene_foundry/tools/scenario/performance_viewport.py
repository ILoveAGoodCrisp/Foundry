"""Spatial preview of a selected Reach performance and its script point assignments."""
from dataclasses import dataclass
from functools import lru_cache
from math import cos, sin
from types import SimpleNamespace

import bpy
from mathutils import Vector

from ...coordinate_system import CoordinateSystem
from ...tags import scenario_performance_points as refs, scenario_reference_frames as frames
from ...tags.scenario_ai import block, value
from ...tags.scenario_script_points import validate_reference
from . import objective_overlay, workspaces


overlay = objective_overlay.Overlay()


@dataclass(frozen=True)
class Point:
    key: str
    category: int
    saved_position: tuple | None
    frame: frames.Frame | None


@dataclass(frozen=True)
class Guide:
    origin: tuple
    facing: tuple
    points: tuple[Point, ...]
    selected_point: bool


def snapshot(editor, path, index):
    records = editor.block(path[:1])
    if not records:
        return None
    row_index = path[1] if len(path) > 1 else index
    root, row = (path[0], row_index), records[row_index]
    raw_facing = value(row, 'template facing')
    position = tuple(value(row, 'position').to_array())
    facing = raw_facing.yaw, raw_facing.pitch
    selected = None
    rows = editor.block(path)
    if len(path) > 1 and rows:
        for field in ('point', 'debug spawn point', 'attach to point'):
            spec = rows[index].field(field)
            if spec is not None and refs.selector(field, spec.type_name):
                selected = editor.point_refs.ref(editor, (*path, index), field)
                if selected is not None:
                    break
    parent = editor.point_refs.ref(editor, root, refs.SET)
    current = editor.point_table.position(parent) if parent else None
    if current is None:
        return Guide(position, facing, (), False)
    slot, _ = current
    chosen = editor.point_table.position(selected) if selected else None
    applied = {ref for _, _, ref in editor.point_refs.uses(editor, row_index) if ref is not None}
    sections = block(editor.doc.tag.root(), 'scripting data')
    sets = block(sections[0], 'point sets') if sections else ()
    table = frames.catalog(editor.doc)
    base = editor.point_refs.base
    saved_set = base.position(parent)
    saved = {}
    if saved_set is not None:
        first = saved_set[0]
        keys = base.ids[first][1]
        duplicate = set()
        for i, pid in enumerate(keys):
            if pid in saved:
                duplicate.add(pid)
            saved[pid] = i
        for pid in duplicate:
            saved.pop(pid)
        stored = block(sets[first], 'points')
        manual = value(sets[first], 'manual reference frame')
    result = []
    for ordinal, pid in enumerate(editor.point_table.ids[slot][1]):
        use = 3 if chosen == (slot, ordinal) else 2 if (parent[0], pid) in applied else 1
        saved_pos = anchor = None
        if pid in saved:
            saved_point = stored[saved[pid]]
            selector = value(saved_point, 'reference frame')
            try:
                validate_reference(table, selector, manual)
            except ValueError:
                pass
            else:
                saved_pos = tuple(value(saved_point, 'position').to_array())
                anchor = table[selector] if selector >= 0 else None
        result.append(Point(f'{slot}:{ordinal}', use, saved_pos, anchor))
    return Guide(position, facing, tuple(result), chosen is not None)


def frame_draft(scene):
    from . import performances
    draft = performances.draft_for(scene)
    if draft and draft.source:
        return SimpleNamespace(id_data=scene, source=draft.source, tags_root=draft.root)


def imported_points(scene, owner):
    from . import script_points
    draft = script_points.draft_for(scene)
    if draft and draft.collection and (draft.source, draft.tags_root) == (owner.source, owner.tags_root):
        return draft


@lru_cache(maxsize=6)
def markers(collection, signature):
    from . import script_points
    found = {}
    for ob in collection.all_objects:
        if key := ob.get(script_points.ROW):
            found[key] = None if key in found else ob
    return found


def point_markers(draft):
    return markers(draft.collection, (draft.layout, draft.created, len(draft.collection.all_objects)))


def selected(context, *, require_enabled=False):
    from . import performances
    draft = performances.draft_for(context.scene)
    view = performances._views.get(context.scene.session_uid)
    if (workspaces.mode(context.workspace) == 'MISSION' and draft and view and view.guide is not None
            and (not require_enabled or draft.show_guide)
            and workspaces.editing_source(context.workspace, draft.source) and view.key == performances.key(draft)):
        return frame_draft(context.scene), view.guide


def requested_frames(guide):
    return tuple(dict.fromkeys(p.frame for p in guide.points if p.frame is not None))


def reference_overlay(context):
    from .objectives import ReferenceOverlay
    active = selected(context, require_enabled=True)
    if active:
        owner, guide = active
        if imported_points(context.scene, owner) is None and (needed := requested_frames(guide)):
            return ReferenceOverlay((context.scene.session_uid, 'MISSION', owner.source, guide), owner.source,
                                    (), (), (False,) * 3, spatial_frames=needed)


def positions(context, owner, guide, *, poses=None, imported=None):
    from ..game_view_sapien_script_points import preview_ready
    from . import script_point_frames, script_points
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    if imported is not None:
        objects = point_markers(imported)
        live = not script_point_frames.offline(context)
        visible_frames = {}
        for point in guide.points:
            ob = objects.get(point.key)
            if ob is None:
                continue
            try:
                if ob.name not in imported.collection.all_objects:
                    markers.cache_clear()
                    continue
                frame = ob.parent.get(script_points.FRAME) if ob.parent else None
                if frame is not None:
                    if frame not in visible_frames:
                        visible_frames[frame] = ((not live or preview_ready(context, frame))
                                                 and bool(ob.parent.matrix_world.to_3x3().determinant()))
                    if not visible_frames[frame]:
                        continue
                yield point, tuple(ob.matrix_world.translation)
            except ReferenceError:
                markers.cache_clear()
    else:
        for point in guide.points:
            if point.saved_position is None:
                continue
            position = point.saved_position
            if point.frame is not None:
                if poses is None or point.frame not in poses:
                    continue
                position = poses[point.frame].point(position, to_world=True)
            yield point, tuple(coordinates.position(position, world_units=True))


def lines(guide, coordinates, projected):
    origin = coordinates.position(guide.origin, world_units=True)
    radius = coordinates.distance(.1, world_units=True)
    yaw, pitch = guide.facing
    direction = Vector((cos(pitch)*cos(yaw), cos(pitch)*sin(yaw), sin(pitch)))
    tip = coordinates.position(Vector(guide.origin) + direction*.75, world_units=True)
    side = direction.cross(Vector((0., 0., 1.)))
    if side.length_squared < 1e-6:
        side = direction.cross(Vector((1., 0., 0.)))
    base = Vector(guide.origin) + direction*.55
    side = side.normalized()*.12
    template = [origin, tip, tip, coordinates.position(base+side, world_units=True),
                tip, coordinates.position(base-side, world_units=True)]
    groups = template, [], [], []
    for point, raw in projected:
        location = Vector(raw)
        size = radius * (1.4 if point.category == 3 else 1. if point.category == 2 else .6)
        batch = groups[point.category]
        for axis in range(3):
            a, b = location.copy(), location.copy()
            a[axis] -= size
            b[axis] += size
            batch.extend((a, b))
        if point.category >= 2:
            batch.extend((origin, location))
    return groups


def draw():
    from . import objectives, script_point_frames
    context = bpy.context
    if not context.space_data.overlay.show_overlays or not (active := selected(context, require_enabled=True)):
        return
    owner, guide = active
    imported = imported_points(context.scene, owner)
    poses = None
    if imported is None and (needed := requested_frames(guide)):
        if script_point_frames.offline(context):
            projection = objectives.saved_projection(context, owner, frame_draft, guide, lambda: needed, defer=True)
        else:
            projection = objectives.reference_projection(context, reference_overlay(context))
        if projection:
            poses = projection[1]
    coordinate_system = CoordinateSystem.from_scene(context.scene.nwo)
    projected = tuple(positions(context, owner, guide, poses=poses, imported=imported))
    overlay.draw_geometry((guide, coordinate_system, projected), lambda: lines(guide, coordinate_system, projected),
                          (True,) * 4, ((.34, .76, 1., .95), (.72, .76, .79, .58), (.32, .79, .69, .85),
                                        (1., .71, .24, 1.)), (2.3, 1.4, 1.8, 2.6), xray=False)
