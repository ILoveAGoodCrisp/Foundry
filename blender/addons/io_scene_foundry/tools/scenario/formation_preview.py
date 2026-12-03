"""Preview a squad formation's authored control points at the selected marker."""
from dataclasses import dataclass, field
from functools import lru_cache
from math import cos, isfinite, sin
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import bpy
from bpy.app.handlers import persistent

from ...coordinate_system import CoordinateSystem
from ...tags.backend import TagDocument, read_only_tags
from ...tags.scenario_cues import ai_globals
from ...tags.scenario_structure_inspection import dependency_path
from .objective_overlay import Overlay

if TYPE_CHECKING:
    from .ai_frame_preview import Binding

@dataclass(frozen=True)
class Pattern:
    path: str
    # Each primitive contributes a sequence of authored polar control points.
    primitives: tuple


@dataclass
class SceneIndex:
    root: str
    source: str
    patterns: dict
    by_key: dict
    by_id: dict
    local: dict = field(default_factory=dict)
    owners: dict = field(default_factory=dict)
    pose_stamp: tuple | None = None


@dataclass(frozen=True)
class LocalSpawn:
    index: int
    binding: 'Binding'
    position: tuple
    rotation: tuple


_projects = {}
_scenes = {}
_pending = set()
_overlay = Overlay()
_spawn_origin = Pattern('', (((0., 0., 0.),),))
_handler = None


def read_pattern(path, relative):
    with TagDocument(path, tags_root=path.parent, game='reach', must_exist=True) as document:
        root = document.tag.root()
        name = document.value(root, 'name')
        if not name:
            raise ValueError(f'{relative} has no formation name.')
        primitives = []
        for primitive in document.block(root, 'primitives'):
            points = []
            for point in document.block(primitive, 'points'):
                angle, offset = document.value(point, 'angle'), document.value(point, 'offset')
                if not isfinite(angle) or not isfinite(offset):
                    raise ValueError(f'{relative} contains a non-finite formation point.')
                points.append((offset * cos(angle), offset * sin(angle), 0.))
            primitives.append(tuple(points))
    return name, Pattern(relative, tuple(primitives))


def prepare(tags_root, *, refresh=False):
    key = Path(tags_root)
    if key in _projects and not refresh:
        return _projects[key]
    patterns, errors = {}, []
    try:
        from blam_tags import BlamTagsError
    except ImportError:
        return {}, ('The Reach tag library is unavailable.',)
    read_errors = (OSError, ValueError, RuntimeError, TypeError, BlamTagsError)
    try:
        with read_only_tags(), ai_globals(tags_root) as document:
            refs = set()
            for section in document.block(document.tag.root(), 'data'):
                for row in document.block(section, 'spawn formations'):
                    ref = document.reference(row, 'formation')
                    if ref:
                        refs.add(ref.RelativePathWithExtension)
            for relative in sorted(refs):
                try:
                    path = dependency_path(tags_root, relative)
                    name, pattern = read_pattern(path, relative)
                except read_errors as exc:
                    errors.append(f'{relative}: {exc}')
                    continue
                if name in patterns:
                    patterns[name] = None
                    errors.append(f'Multiple formation tags use the name {name}.')
                else:
                    patterns[name] = pattern
    except read_errors as exc:
        errors.append(str(exc))
    if key not in _projects and len(_projects) >= 4:
        _projects.pop(next(iter(_projects)))
    _projects[key] = patterns, tuple(errors)
    if refresh:
        for uid, entry in tuple(_scenes.items()):
            if Path(entry.root) == key:
                del _scenes[uid]
    _overlay.clear()
    return _projects[key]


def invalidate(scene):
    _scenes.pop(scene.session_uid, None)


@lru_cache(maxsize=8)
def read_bindings(scene, root, source, stamp, pairs):
    from . import ai_frame_preview
    try:
        from blam_tags import BlamTagsError
    except ImportError:
        return {}
    try:
        with ai_frame_preview.frame_document(scene, source, root) as doc:
            return ai_frame_preview.read(doc, pairs, scene=scene)
    except (OSError, ValueError, RuntimeError, BlamTagsError):
        return {}


def index_scene(scene):
    from . import ai_authoring, spawn_formations
    draft = scene.nwo_ai_authoring
    root = Path(draft.root)
    by_key, by_id, local, owners = {}, {}, {}, {}
    state = ai_authoring.data(SimpleNamespace(scene=scene))
    if state:
        source = Path(draft.source).relative_to(root).as_posix()
        for squad in state['squads']:
            owners.update((row['key'], squad['key']) for family in ('points', 'formations') for row in squad.get(family, ()))
            for row in squad.get('formations', ()):
                name = row['fields']['formation']
                by_key[row['key']] = name
                identity = spawn_formations.native_id(source, squad, row)
                if identity:
                    by_id[identity] = name
        attached = [row for squad in state['squads'] for family in ('points', 'formations')
                    for row in squad.get(family, ()) if row.get('pose_frame')]
        if attached:
            from . import ai_frame_preview
            pairs = tuple(sorted({tuple(row['pose_frame'][:2]) for row in attached}))
            try:
                saved = Path(draft.source)
                bindings = read_bindings(scene, root, saved, ai_frame_preview.source_stamp(scene, saved), pairs)
            except OSError:
                bindings = {}
            for row in attached:
                index, bsp, signature = row['pose_frame']
                binding = bindings.get((index, bsp))
                if binding and binding.frame.pack().hex() == signature:
                    local[row['key']] = LocalSpawn(index, binding, tuple(row['position']), tuple(row['rotation']))
    patterns = prepare(root)[0] if by_key else {}
    from . import ai_frame_preview
    _scenes[scene.session_uid] = SceneIndex(draft.root, draft.source, patterns, by_key, by_id, local, owners,
                                           ai_frame_preview.pose_stamp(scene) if local else None)


def prepare_pending():
    for scene in bpy.data.scenes:
        if scene.session_uid in _pending:
            draft = scene.nwo_ai_authoring
            if draft.root and draft.source and Path(draft.source).is_relative_to(draft.root):
                index_scene(scene)
    _pending.clear()
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type in {'VIEW_3D', 'PROPERTIES'}:
                area.tag_redraw()


def scene_index(scene):
    from . import ai_frame_preview
    draft = scene.nwo_ai_authoring
    entry = _scenes.get(scene.session_uid)
    if (entry is not None and entry.root == draft.root and entry.source == draft.source
            and (entry.pose_stamp is None or entry.pose_stamp == ai_frame_preview.pose_stamp(scene))):
        return entry
    if not draft.root or not draft.source or not Path(draft.source).is_relative_to(draft.root):
        return None
    # Viewport draw only queues work. Loading a legacy draft may need its
    # scenario on disk and project globals are read outside the draw callback.
    _pending.add(scene.session_uid)
    if not bpy.app.timers.is_registered(prepare_pending):
        bpy.app.timers.register(prepare_pending)
    return None


def selected_pattern(scene, ob):
    from . import ai_authoring
    owner = ob.nwo
    if (owner.get('scenario_ai_game') != 'reach' or not owner.get('scenario_ai_tags_root')
            or not ai_authoring.belongs_to_draft(owner, scene.nwo_ai_authoring)):
        return None
    entry = scene_index(scene)
    if entry is None:
        return None
    key = owner.get(ai_authoring.KEY)
    name = entry.by_key.get(key) if key else entry.by_id.get(owner.get('scenario_ai_id'))
    return entry.patterns.get(name)


def pattern_names(context):
    draft = getattr(context.scene, 'nwo_ai_authoring', None) if context else None
    return tuple(sorted(prepare(draft.root)[0], key=str.casefold)) if draft and draft.root else ()


def selected_spawn(context):
    from . import ai_authoring
    owner = ai_authoring.active(context)
    ob = owner.nwo_ai_group.inspected_spawn if owner else None
    if ob is not None and context.scene.objects.get(ob.name) == ob and ai_authoring.belongs_to_draft(ob.nwo, context.scene.nwo_ai_authoring):
        entry = scene_index(context.scene)
        squad = entry.owners.get(ob.nwo.get(ai_authoring.KEY)) if entry else None
        if squad and (owner.get(ai_authoring.KEY) == squad or (
                ob.nwo.get('scenario_ai_kind') == 'SPAWN' and ob.nwo_ai_point.squad == squad
                and owner.get(ai_authoring.KEY) == ob.nwo_ai_point.cell)):
            return ob
    return context.active_object


def local_spawn(scene, ob):
    from . import ai_authoring
    if (ob is None or not ob.nwo.get('scenario_ai_local_frame')
            or not ai_authoring.belongs_to_draft(ob.nwo, scene.nwo_ai_authoring)):
        return None
    entry = scene_index(scene)
    return entry.local.get(ob.nwo.get(ai_authoring.KEY)) if entry else None


def preview_anchor(context, ob, pose):
    from .. import game_view
    if pose is None:
        return None, 'Reference frame unavailable'
    live = getattr(game_view._live, 'sapien_sync', None)
    scene = context.scene
    draft = scene.nwo_ai_authoring
    if (live is not None and live.view.scene == scene and Path(draft.source) == live.root / live.source):
        token = (scene.session_uid, ob.session_uid, pose.index, pose.binding.frame)
        transform = live.ai.preview_transform if live.ai.preview_token == token else None
        status = 'Projected from live anchor' if transform else 'Waiting for the live anchor'
    else:
        transform = pose.binding.rest
        status = 'Projected from saved anchor' if transform else 'Saved anchor pose unavailable'
    return transform, status


def preview_pose(context, ob):
    from . import ai_frame_preview
    pose = local_spawn(context.scene, ob)
    transform, status = preview_anchor(context, ob, pose)
    return (ai_frame_preview.world_matrix(context.scene, pose.position, pose.rotation, transform)
            if transform else None), status


def draw_frame_status(layout, context, ob):
    pose = local_spawn(context.scene, ob)
    transform, status = preview_anchor(context, ob, pose)
    if pose:
        binding = pose.binding
        owner = binding.owner_name or f'Reference frame {pose.index}'
        node = binding.node_name or f'Node {binding.frame.node}'
        layout.label(text=f'{owner} / {node}', icon='CON_CHILDOF')
        if binding.moving_surface is False:
            layout.label(text='No saved pathfinding surface on this node', icon='INFO')
    layout.label(text=status if context.scene.nwo_show_formation_pattern else 'Spawn preview hidden', icon='ORIENTATION_LOCAL')
    if ob.nwo.get('scenario_ai_kind') == 'SPAWN':
        layout.prop(context.scene, 'nwo_show_formation_pattern', text='Show Spawn Preview')
    return transform is not None


class NWO_OT_RefreshFormationPatterns(bpy.types.Operator):
    bl_idname = 'nwo.refresh_formation_patterns'
    bl_label = 'Refresh Formation Patterns'
    bl_description = 'Read the formation definitions referenced by the project AI globals'

    def execute(self, context):
        from . import ai_spawn_frames
        root = context.scene.nwo_ai_authoring.root
        if not root:
            return {'CANCELLED'}
        patterns, errors = prepare(root, refresh=True)
        read_bindings.cache_clear()
        ai_spawn_frames.saved_frames.cache_clear()
        ai_spawn_frames.anchor_catalog.cache_clear()
        if errors:
            self.report({'WARNING'}, errors[0])
        else:
            self.report({'INFO'}, f'Loaded {len(patterns)} formation patterns.')
        for area in context.screen.areas:
            if area.type in {'VIEW_3D', 'PROPERTIES'}:
                area.tag_redraw()
        return {'FINISHED'}


def draw(layout, context, ob, name):
    index = scene_index(context.scene)
    patterns = index.patterns if index is not None else None
    row = layout.row(align=True)
    toggle = row.row(align=True)
    toggle.enabled = bool(patterns and patterns.get(name))
    toggle.prop(context.scene, 'nwo_show_formation_pattern')
    row.operator('nwo.refresh_formation_patterns', text='', icon='FILE_REFRESH')
    if name and patterns is not None and patterns.get(name) is None:
        message = ('Multiple definitions use this pattern name.' if name in patterns
                   else 'Pattern unavailable in project AI globals.')
        layout.label(text=message, icon='INFO')


def geometry(pattern, matrix, coordinates):
    points, directions = [], []
    def world(xyz):
        return matrix @ coordinates.position(xyz, world_units=True)
    for primitive in pattern.primitives:
        for x, y, z in primitive:
            for dx, dy in ((.09, 0.), (0., .09)):
                points.extend((world((x - dx, y - dy, z)), world((x + dx, y + dy, z))))
        for a, b in zip(primitive, primitive[1:]):
            directions.extend((world(a), world(b)))
    # Show the formation's forward axis even for a single leader at the origin.
    tip = world((.5, 0., 0.))
    directions.extend((world((0., 0., 0.)), tip, world((.34, .1, 0.)), tip, world((.34, -.1, 0.)), tip))
    return points, directions


def draw_overlay():
    from . import workspaces

    context = bpy.context
    if (workspaces.mode(context.workspace) != 'PLACEMENTS' or not context.scene.nwo_show_formation_pattern
            or not context.space_data.overlay.show_overlays):
        return
    ob = selected_spawn(context)
    if ob is None:
        return
    source = Path(ob.nwo.get('scenario_ai_tags_root', ''), ob.nwo.get('scenario_ai_source', ''))
    if not workspaces.editing_source(context.workspace, source, children=True):
        return
    local = ob.nwo.get('scenario_ai_local_frame')
    if not local and (ob.nwo.get('scenario_ai_kind') != 'FORMATION'
                      or not ob.visible_get(view_layer=context.view_layer, viewport=context.space_data)):
        return
    matrix = preview_pose(context, ob)[0] if local else ob.matrix_world
    if matrix is None:
        return
    pattern = selected_pattern(context.scene, ob) if ob.nwo.get('scenario_ai_kind') == 'FORMATION' else None
    if not pattern and not local:
        return
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    key = (id(pattern), coordinates, tuple(v for row in matrix for v in row))
    _overlay.draw_geometry(key, lambda: geometry(pattern or _spawn_origin, matrix, coordinates), (True, True),
                           ((1., .77, .24, 1.), (.3, .8, .8, .9)), (2.6, 1.5), xray=False)


@persistent
def clear(*_):
    from . import ai_frame_preview, ai_spawn_frames
    ai_frame_preview.clear_watch()
    if bpy.app.timers.is_registered(prepare_pending):
        bpy.app.timers.unregister(prepare_pending)
    _pending.clear()
    _scenes.clear()
    _projects.clear()
    read_bindings.cache_clear()
    ai_spawn_frames.anchor_catalog.cache_clear()
    ai_spawn_frames.saved_frames.cache_clear()
    ai_spawn_frames.draft_indices.cache_clear()
    ai_frame_preview.posed_markers.cache_clear()
    _overlay.clear()


@persistent
def history_changed(*_):
    from . import ai_frame_preview
    ai_frame_preview.clear_watch(restore=True)
    ai_frame_preview.posed_markers.cache_clear()
    _scenes.clear()
    _overlay.clear()


@persistent
def opened(*_):
    # A saved workspace can open with an active formation and Show Pattern
    # already enabled. It does not go through the scenario-import operator.
    for window in bpy.context.window_manager.windows:
        scene = window.scene
        if scene and scene.nwo_show_formation_pattern and scene.nwo_ai_authoring.source:
            scene_index(scene)


def register():
    global _handler
    from . import ai_frame_preview
    bpy.utils.register_class(NWO_OT_RefreshFormationPatterns)
    bpy.types.Scene.nwo_show_formation_pattern = bpy.props.BoolProperty(
        name='Show Pattern', description='Draw the authored spawn pose or formation pattern at its reference frame', default=True)
    bpy.app.handlers.load_pre.append(clear)
    bpy.app.handlers.load_post.append(opened)
    bpy.app.handlers.undo_post.append(history_changed)
    bpy.app.handlers.redo_post.append(history_changed)
    bpy.app.handlers.depsgraph_update_post.append(ai_frame_preview.placement_moved)
    if not bpy.app.background:
        _handler = bpy.types.SpaceView3D.draw_handler_add(draw_overlay, (), 'WINDOW', 'POST_VIEW')


def unregister():
    global _handler
    from . import ai_frame_preview
    if _handler is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_handler, 'WINDOW')
        _handler = None
    bpy.app.handlers.load_pre.remove(clear)
    bpy.app.handlers.load_post.remove(opened)
    bpy.app.handlers.undo_post.remove(history_changed)
    bpy.app.handlers.redo_post.remove(history_changed)
    bpy.app.handlers.depsgraph_update_post.remove(ai_frame_preview.placement_moved)
    del bpy.types.Scene.nwo_show_formation_pattern
    bpy.utils.unregister_class(NWO_OT_RefreshFormationPatterns)
    clear()
