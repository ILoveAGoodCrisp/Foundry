"""Command-script destinations as named Outliner collections and empties."""
from dataclasses import asdict, replace
from functools import lru_cache
import json
from math import atan2, pi, remainder, tau
from pathlib import Path

import bpy
from bpy.app.handlers import persistent
from mathutils import Euler, Matrix, Vector

from ...coordinate_system import CoordinateSystem
from ... import import_transform
from ...game.sapien_edit_status import Phase
from ...tags import scenario_script_points as tags
from ...tags.scenario_reference_frames import Frame
from . import navigation_edit, workspaces

COLLECTION = 'foundry_ai_script_points'
ROW = 'foundry_script_point'
SET = 'foundry_script_point_set'
FRAME = 'foundry_script_point_frame'
FACING_ORDER = 'foundry_script_point_facing_order'
_saved = {}


def draft_for(scene):
    return getattr(scene, 'nwo_script_point_draft', None)


def child_collections(collection):
    """Walk direct membership without Blender's recursive cache after Undo."""
    pending = [collection]
    visited = set()
    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        yield current
        pending.extend(reversed(tuple(current.children)))


def collection_objects(collection):
    return tuple(dict.fromkeys(ob for child in child_collections(collection) for ob in child.objects))


def contains_point(collection, ob):
    if ob is None or ROW not in ob:
        return False
    parents = set(ob.users_collection)
    return any(child in parents for child in child_collections(collection))


@lru_cache(maxsize=8)
def decode(encoded):
    return {key: tags.Point(key, row['set_name'], row['name'],
                tags.Pose(tuple(row['pose']['position']), tuple(row['pose']['facing']), row['pose']['bsp']),
                row['restriction'], row.get('reference', -1))
            for key, row in json.loads(encoded).items()}


def set_catalog(draft, catalog):
    draft.revision = catalog.revision
    draft.baseline = json.dumps({key: asdict(p) for key, p in catalog.points.items()})
    draft.bsps = json.dumps(catalog.bsps)
    draft.sets = json.dumps([asdict(s) for s in catalog.sets])
    draft.base_identities = json.dumps(tags.identities(catalog))
    draft.frames = encode_frames(catalog.frames)


def encode_frames(frames):
    return json.dumps([frame.pack().hex() for frame in frames])


def working_frame_layout(draft):
    return draft.frame_layout or draft.frames


@lru_cache(maxsize=8)
def decode_sets(encoded):
    return tuple(tags.PointSet(**dict(s, names=tuple(s['names']))) for s in json.loads(encoded or '[]'))


def definitions(draft):
    if draft.layout:
        from .script_point_editing import decode as layout_catalog
        return layout_catalog(draft.layout, baseline(draft)).sets
    return (*decode_sets(draft.original_sets), *(s for s, _ in created_values(draft.created)))


@lru_cache(maxsize=8)
def created_values(encoded):
    return tuple((tags.PointSet(**dict(c['set'], names=tuple(c['set']['names']))),
                  tuple(tags.Pose(tuple(p['position']), tuple(p['facing']), p['bsp']) for p in c['poses'])) for c in json.loads(encoded))


@lru_cache(maxsize=8)
def displayed_points(encoded, original, created):
    points = dict(decode(encoded))
    for si, (s, poses) in enumerate(created_values(created), len(decode_sets(original))):
        for pi, (name, pose) in enumerate(zip(s.names, poses)):
            key = f'{si}:{pi}'
            points[key] = tags.Point(key, s.name, name, pose)
    return points, sum(bool(p.restriction) for p in points.values())


def baseline(draft):
    ids = tuple((sid, tuple(points)) for sid, points in json.loads(draft.base_identities)) if draft.base_identities else None
    return tags.Catalog(draft.revision, decode(draft.baseline), tuple(json.loads(draft.bsps)), '', decode_sets(draft.sets),
                        ids, decode_frames(draft.frames))


@lru_cache(maxsize=8)
def decode_frames(encoded):
    return tuple(Frame.decode(bytes.fromhex(raw)) for raw in json.loads(encoded))


def changed(self=None, context=None):
    from ..game_view_sapien_script_points import changed as notify
    notify(self, context)


@lru_cache(maxsize=8)
def bsp_options(encoded):
    return (('-1', 'Unassigned', ''), *((str(i), name, '') for i, name in enumerate(json.loads(encoded))))


def bsp_items(self, context):
    draft = draft_for(context.scene) if context else None
    return bsp_options(draft.bsps if draft else '[]')


def sample(context, ob, point):
    if (ob.type != 'EMPTY' or ob.library or ob.override_library or ob.constraints
            or ob.animation_data or len(ob.users_collection) != 1):
        raise ValueError(f'{ob.name}: use a local script-point empty.')
    draft = draft_for(context.scene)
    if point.reference >= 0:
        if (ob.parent is None or ob.parent.get(FRAME) != point.reference
                or draft.collection.objects.get(ob.parent.name) != ob.parent
                or ob.matrix_parent_inverse != Matrix.Identity(4)):
            raise ValueError(f'{ob.name}: restore its reference frame before editing.')
        matrix = ob.matrix_basis
    else:
        if ob.parent:
            raise ValueError(f'{ob.name}: keep unbound script points unparented.')
        matrix = ob.matrix_world
    before = point.pose
    basis = matrix.to_3x3()
    if (basis.determinant() <= 0 or any(abs(col.length-1) > 1e-4 for col in basis.col)
            or any(abs(basis.col[i].dot(basis.col[j])) > 1e-4 for i, j in ((0, 1), (0, 2), (1, 2)))):
        raise ValueError(f'{ob.name}: script points require unit scale without shear.')
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    axes = import_transform.rotation_matrix(context.scene.nwo).to_3x3()
    order = ob.get(FACING_ORDER, 'ZYX')
    orientation = axes.transposed() @ basis @ axes
    rotation = orientation.to_euler(order, Euler((0., -before.facing[1], before.facing[0]), order))
    facing = (rotation.z, -rotation.y)
    if abs(rotation.x) > 1e-4:
        # At a vertical pitch Blender can return heading as roll. Recover
        # the two stored angles and verify that they reproduce the full basis.
        if order == 'XYZ':
            facing = atan2(-orientation[0][1], orientation[1][1]), atan2(orientation[2][0], orientation[2][2])
        elif order == 'ZYX':
            facing = atan2(orientation[1][0], orientation[1][1]), atan2(-orientation[0][2], orientation[2][2])
        restored = Euler((0., -facing[1], facing[0]), order).to_matrix()
        if (abs(abs(facing[1]) - pi / 2) > 1e-4
                or any(abs(a-b) > 1e-5 for row, expected in zip(orientation, restored) for a,b in zip(row, expected))):
            raise ValueError(f'{ob.name}: script points store yaw and pitch; remove roll.')
    position = tuple((axes.transposed() @ matrix.translation)*cs.to_world_scale)
    if navigation_edit.same_position(position, before.position):
        position = before.position
    if all(abs(remainder(a-b, tau)) < 1e-5 for a, b in zip(facing, before.facing)):
        facing = before.facing
    return tags.validated(tags.Pose(position, facing, int(ob.nwo_script_point.bsp)), len(json.loads(draft.bsps)))


def collect(context, draft):
    if not draft or draft.collection is None:
        return None
    if draft.collection.users != 2 or context.scene.library or context.scene.override_library:
        raise ValueError('Use a local scene with its own script-point collection.')
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    if (cs.scale, cs.forward) != (draft.scale, draft.forward):
        raise ValueError('Restore the scene units and forward axis used to load script points.')
    context.view_layer.update()
    if draft.layout:
        from .script_point_editing import collect as collect_layout
        return collect_layout(context, draft)
    before = decode(draft.baseline)
    expected = dict(before)
    sets = definitions(draft) if draft.original_sets else None
    if sets is not None:
        expected = {k: p for k, p in before.items() if int(k.split(':')[0]) < len(decode_sets(draft.original_sets))}
        for si, (s, poses) in enumerate(created_values(draft.created), len(decode_sets(draft.original_sets))):
            for pi, (name, pose) in enumerate(zip(s.names, poses)):
                key = f'{si}:{pi}'
                p = tags.Point(key, s.name, name, pose)
                expected[key] = before[key] if key in before and (before[key].set_name, before[key].name) == (p.set_name, p.name) else p
        children = [c for c in draft.collection.children if SET in c]
        if sorted(c[SET] for c in children) != list(range(len(sets))):
            raise ValueError('Point-set collections changed. Undo the deletion or duplication, or reload script points.')
    seen, edits = set(), {}
    for ob in collection_objects(draft.collection):
        key = ob.get(ROW)
        if key is None:
            continue
        if key not in expected or key in seen or expected[key].restriction:
            raise ValueError('Script point identities changed. Undo the duplication or reload script points.')
        seen.add(key)
        pose = sample(context, ob, expected[key])
        old = before.get(key)
        if old is None or (old.set_name, old.name, old.pose) != (expected[key].set_name, expected[key].name, pose):
            edits[key] = pose
    if seen != {key for key, p in expected.items() if not p.restriction}:
        raise ValueError('An imported script point is missing. Undo its deletion or reload script points.')
    layout = sets if sets is not None and sets != decode_sets(draft.sets) else None
    result = tags.Edit(draft.revision, edits, layout)
    tags.validate(result, baseline(draft))
    return result if edits or layout is not None else None


def edit_for(context, path, root):
    draft = draft_for(context.scene)
    if not draft or not draft.collection or (draft.source, draft.tags_root) != (str(path), str(root)):
        return None
    edit = collect(context, draft)
    saved = _saved.get(draft.source)
    if not saved or saved.revision == draft.revision:
        return edit
    # Blender undo can restore a pre-save draft. Disk saves are outside undo.
    desired = tags.desired(edit or tags.Edit(draft.revision, {}), baseline(draft))
    if getattr(draft, 'layout', ''):
        from .script_point_editing import edit as layout_edit
        result = layout_edit(saved, desired)
        return result if result.changed or result.sets is not None or result.frame_layout is not None else None
    changes = {key: p.pose for key, p in desired.points.items() if key not in saved.points or p != saved.points[key]}
    # Older blends stored only point poses. An undo to that format must never
    # interpret missing set metadata as a request to remove the saved sets.
    sets = desired.sets if draft.original_sets and desired.sets != saved.sets else None
    return tags.Edit(saved.revision, changes, sets) if changes or sets is not None else None


def observed_catalog(scene, path, root):
    draft = draft_for(scene)
    if not draft or not draft.collection or (draft.source, draft.tags_root) != (str(path), str(root)):
        return None
    return _saved.get(draft.source) or baseline(draft)


def live_edit(context, draft):
    """Use the latest acknowledged disk baseline, including after Live View restarts."""
    edit = edit_for(context, draft.source, draft.tags_root)
    saved = _saved.get(draft.source)
    base = saved or baseline(draft)
    ids = tags.identities(base) if draft.original_sets or saved else None
    return replace(edit or tags.Edit(base.revision, {}, base_identities=ids), base_frames=base.frames)


def matches_history(writer, edit, draft):
    # Disk history can stage this pose against an older revision. Compare
    # the resolved authored points and frames before reusing live bindings.
    base = _saved.get(draft.source) or baseline(draft)
    target = tags.desired(edit, base)
    current = writer.current_catalog
    return (tags.same_used_frames(target, current) and target.sets == current.sets
            and tags.identities(target) == tags.identities(current) and target.points == current.points)


def accept_saved(scene, saved):
    if saved is None:
        return lambda: None
    draft = draft_for(scene)
    old_saved = _saved.get(draft.source)
    previous = draft.revision, draft.baseline, draft.bsps, draft.sets, draft.base_identities, draft.frames, draft.frame_layout
    _saved[draft.source] = saved.catalog
    set_catalog(draft, saved.catalog)
    # The saved table may also include frames added by another scenario editor.
    draft.frame_layout = ''
    def rollback():
        if old_saved is None: _saved.pop(draft.source, None)
        else: _saved[draft.source] = old_saved
        draft.revision, draft.baseline, draft.bsps, draft.sets, draft.base_identities, draft.frames, draft.frame_layout = previous
    return rollback


def clear_editor(scene, draft):
    collection = draft.collection
    draft.collection = None
    if collection:
        # Keep anything the user added or linked elsewhere; only remove our markers.
        for ob in collection_objects(collection):
            if ROW in ob and len(ob.users_collection) == 1 and not ob.library:
                bpy.data.objects.remove(ob, do_unlink=True)
        for ob in tuple(collection.objects):
            if FRAME in ob and not ob.children and len(ob.users_collection) == 1 and not ob.library:
                bpy.data.objects.remove(ob, do_unlink=True)
        for child in reversed(tuple(child_collections(collection))[1:]):
            if child.get(COLLECTION) and not collection_objects(child) and child.users == 1:
                bpy.data.collections.remove(child)
        if not collection.objects and not collection.children and collection.users == 1:
            bpy.data.collections.remove(collection)
    draft.source = draft.tags_root = draft.revision = ''
    draft.baseline = '{}'
    draft.frames = '[]'
    draft.frame_layout = ''
    draft.sets = draft.original_sets = ''
    draft.created = '[]'
    draft.layout = draft.base_identities = ''
    draft.active_set = '-1'


def protects(context, path, root, reload=False):
    draft = draft_for(context.scene)
    if not draft or not draft.collection or (not reload and (draft.source, draft.tags_root) == (str(path), str(root))):
        return False
    try: return bool(collect(context, draft))
    except (ValueError, RuntimeError): return True


def reset(context, path, root, reload=False):
    draft = draft_for(context.scene)
    if draft and draft.collection and (reload or (draft.source, draft.tags_root) != (str(path), str(root))):
        clear_editor(context.scene, draft)


def load(context, path, root):
    catalog = tags.read(path, root)
    if catalog.restriction:
        raise ValueError(catalog.restriction)
    draft = draft_for(context.scene)
    if draft.collection:
        clear_editor(context.scene, draft)
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    draft.source, draft.tags_root = str(path), str(root)
    draft.scale, draft.forward = cs.scale, cs.forward
    set_catalog(draft, catalog)
    draft.original_sets = draft.sets
    draft.created = '[]'
    from .script_point_editing import encode
    draft.layout = encode(catalog)
    _saved.pop(draft.source, None)
    parent = bpy.data.collections.new(f'Script Points — {path.stem}')
    parent[COLLECTION] = draft.source
    context.scene.collection.children.link(parent)
    draft.collection = parent
    groups = {i: add_collection(draft, i, s.name) for i, s in enumerate(catalog.sets)}
    for item in catalog.sets:
        if item.frame != -1:
            try:
                tags.validate_reference(catalog.frames, item.frame, item.frame)
            except ValueError:
                continue
            frame_helper(draft, item.frame)
    for key, point in catalog.points.items():
        if not point.restriction: add_marker(context, groups[int(key.split(':')[0])], point)
    from . import script_point_frames
    if script_point_frames.offline(context):
        script_point_frames.restore_saved(draft)
    context.view_layer.update()
    workspaces._visibility.clear()
    changed(context=context)
    from . import performances
    performances.points_changed(context.scene)


def add_collection(draft, index, name):
    child = bpy.data.collections.new(name)
    child[COLLECTION], child[SET] = draft.source, index
    draft.collection.children.link(child)
    return child


def open_use(context, path, root, set_name, point_name):
    """Select a named reference in the current draft without reloading edits."""
    from . import script_point_editing

    draft = draft_for(context.scene)
    identity = str(path), str(root)
    if not draft.collection or (draft.source, draft.tags_root) != identity:
        if protects(context, path, root, reload=False):
            raise ValueError('Save the script-point edits before opening another scenario.')
        load(context, path, root)
        draft = draft_for(context.scene)
    catalog = script_point_editing.current(context, draft)
    sets = [i for i, item in enumerate(catalog.sets) if item.name.casefold() == set_name.casefold()]
    if len(sets) != 1:
        raise ValueError('The script point set was renamed or removed in Blender. Inspect its current frame uses again.')
    index, = sets
    if point_name:
        keys = [key for key, point in catalog.points.items() if key.startswith(f'{index}:')
                and point.name.casefold() == point_name.casefold()]
        if len(keys) != 1:
            raise ValueError('The script point was renamed or removed in Blender. Inspect its current frame uses again.')
        key, = keys
    else:
        key = f'{index}:0'
    draft.active_set = str(index)
    return next((ob for ob in collection_objects(draft.collection) if ob.get(ROW) == key), None)


def frame_helper(draft, reference):
    for helper in draft.collection.objects:
        if helper.get(FRAME) == reference:
            if (not helper.is_editable or helper.override_library or len(helper.users_scene) != 1
                    or len(helper.users_collection) != 1):
                raise ValueError('Use the script points’ original, local reference-frame helper.')
            return helper
    helper = bpy.data.objects.new(f'Reference Frame {reference}', None)
    helper[FRAME] = reference
    helper.nwo.export_this = False
    helper.hide_render = helper.hide_select = True
    helper.empty_display_size = 0.
    draft.collection.objects.link(helper)
    helper.matrix_world = Matrix.Diagonal((0., 0., 0., 1.))
    return helper


def frame_matrix(scene, frame):
    matrix = (Matrix(frame.axes).transposed() * frame.scale).to_4x4()
    matrix.translation = Vector(frame.origin) * 100
    return import_transform.marker_matrix(matrix, scene.nwo)


def place_marker(context, ob, point):
    pose = point.pose
    yaw, pitch = pose.facing
    # Script-point facing is a direction (azimuth/elevation), not an object
    # placement Euler. Apply elevation first, then turn it around world Z.
    matrix = import_transform.marker_matrix(Matrix.LocRotScale(Vector(pose.position) * 100,
        Euler((0., -pitch, yaw), 'XYZ'), Vector.Fill(3, 1)), context.scene.nwo)
    ob[FACING_ORDER] = 'XYZ'
    ob.rotation_mode = 'XYZ'
    if point.reference >= 0:
        ob.parent = frame_helper(draft_for(context.scene), point.reference)
        ob.matrix_parent_inverse = Matrix.Identity(4)
        ob.matrix_basis = matrix
    else:
        ob.parent = None
        ob.matrix_world = matrix
    ob.nwo_script_point.bsp = str(pose.bsp)


def add_marker(context, collection, point):
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    ob = bpy.data.objects.new(point.name, None)
    collection.objects.link(ob)
    ob[ROW] = point.key
    ob.nwo.export_this = False
    ob.empty_display_type = 'ARROWS'
    ob.empty_display_size = cs.distance(.15, world_units=True)
    ob.lock_scale = (True, True, True)
    ob.lock_rotation = (cs.forward.startswith('x'), cs.forward.startswith('y'), False)
    place_marker(context, ob, point)
    ob.hide_render = True
    return ob


def selection(context):
    draft = draft_for(context.scene)
    ob = context.object
    if draft.collection and contains_point(draft.collection, ob):
        return int(ob[ROW].split(':')[0])
    collection = context.collection
    if collection and collection.get(COLLECTION) == draft.source and SET in collection: return collection[SET]
    return int(draft.active_set or '-1')


@lru_cache(maxsize=8)
def set_options(original, created):
    sets = (*decode_sets(original), *(s for s, _ in created_values(created)))
    return (('-1', 'Select Point Set', ''), *((str(i), s.name, '') for i, s in enumerate(sets)))


@lru_cache(maxsize=8)
def layout_options(encoded):
    return (('-1', 'Select Point Set', ''), *((str(i), row['set']['name'], '') for i, row in enumerate(json.loads(encoded))))


def set_items(self, context):
    if self.layout:
        return layout_options(self.layout)
    return set_options(self.original_sets, self.created)


def select_set(self, context):
    if not context or not self.collection: return
    index = int(self.active_set or '-1')
    def find(layer):
        if layer.collection.get(COLLECTION) == self.source and layer.collection.get(SET) == index: return layer
        for child in layer.children:
            match = find(child)
            if match: return match
    layer = find(context.view_layer.layer_collection)
    if layer: context.view_layer.active_layer_collection = layer
    for ob in context.selected_objects: ob.select_set(False)
    ob = next((o for o in collection_objects(self.collection) if o.get(ROW, '').split(':')[0] == self.active_set), None)
    context.view_layer.objects.active = ob
    if ob: ob.select_set(True)


def unique_name(name, names):
    name = name[:31]
    taken = {n.casefold() for n in names}
    candidate, index = name, 1
    while candidate.casefold() in taken:
        suffix = f'_{index}'; candidate = name[:31-len(suffix)]+suffix; index += 1
    return candidate


def cursor_pose(context, bsp, anchor_matrix=None):
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    axes = import_transform.rotation_matrix(context.scene.nwo).to_3x3()
    position = context.scene.cursor.location
    if anchor_matrix is not None:
        position = anchor_matrix.inverted() @ position
    return tags.validated(tags.Pose(tuple((axes.transposed() @ position)*cs.to_world_scale), (0., 0.), bsp),
                          len(json.loads(draft_for(context.scene).bsps)))


def new_set_bsp_items(self, context):
    return (('-2', 'From Selection', 'Use the selected point or set BSP'), *bsp_items(self, context))


class NWO_OT_CreateScriptPointSet(bpy.types.Operator):
    bl_idname = 'nwo.create_script_point_set'
    bl_label = 'New Script Point Set'
    bl_description = 'Append a point set without changing existing script indices'
    bl_options = {'REGISTER', 'UNDO'}
    name: bpy.props.StringProperty(name='Name', default='points', maxlen=31)
    duplicate: bpy.props.BoolProperty(options={'HIDDEN'}, default=False)
    source: bpy.props.IntProperty(options={'HIDDEN'}, default=-1)
    bsp: bpy.props.EnumProperty(name='BSP', items=new_set_bsp_items)

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return context.mode == 'OBJECT' and draft and draft.collection and bool(draft.original_sets) and workspaces.mode(context.workspace) in {'AI', 'MISSION'}

    def invoke(self, context, event):
        draft = draft_for(context.scene); sets = definitions(draft)
        if self.duplicate and self.source < 0: self.source = selection(context)
        name = sets[self.source].name+'_copy' if self.duplicate and 0 <= self.source < len(sets) else 'points'
        self.name = unique_name(name, (s.name for s in sets))
        return context.window_manager.invoke_props_dialog(self, title='Duplicate Point Set' if self.duplicate else 'New Point Set')

    def draw(self, context):
        self.layout.prop(self, 'name')
        if not self.duplicate: self.layout.prop(self, 'bsp')

    def execute(self, context):
        draft = draft_for(context.scene)
        try:
            current = tags.desired(collect(context, draft) or tags.Edit(draft.revision, {}), baseline(draft))
            si = len(current.sets)
            tags.valid_name(self.name)
            if si >= tags.MAX_SETS: raise ValueError('Reach supports at most 200 point sets.')
            if self.name.casefold() in {s.name.casefold() for s in current.sets}: raise ValueError('A point set with that name already exists.')
            references = None
            if self.duplicate:
                index = self.source if self.source >= 0 else selection(context)
                if not 0 <= index < si: raise ValueError('Select a point set to duplicate.')
                source = current.sets[index]
                original = [current.points[f'{index}:{pi}'] for pi in range(len(source.names))]
                if any(p.restriction for p in original): raise ValueError('Resolve the reference frames before duplicating this point set.')
                item = replace(source, name=self.name)
                poses = [p.pose for p in original]
                references = [p.reference for p in original]
            else:
                bsp = int(self.bsp)
                if bsp == -2:
                    selected = current.points.get(context.object.get(ROW)) if context.object else None
                    index = selection(context)
                    bsp = (selected.pose.bsp if selected else current.sets[index].bsp if 0 <= index < si else
                           next((p.pose.bsp for p in current.points.values() if p.pose.bsp >= 0), 0 if current.bsps else -1))
                item = tags.PointSet(self.name, ('p0',), bsp)
                poses = [cursor_pose(context, bsp)]
            from .script_point_editing import append
            append(context, draft, item, poses, references)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc)); return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_AddScriptPoint(bpy.types.Operator):
    bl_idname = 'nwo.add_script_point'
    bl_label = 'Add Script Point'
    bl_description = 'Append a point at the 3D cursor in the selected point set'
    bl_options = {'REGISTER', 'UNDO'}
    source: bpy.props.IntProperty(options={'HIDDEN'}, default=-1)

    @classmethod
    def poll(cls, context): return NWO_OT_CreateScriptPointSet.poll(context)

    def execute(self, context):
        draft = draft_for(context.scene)
        try:
            from . import script_point_editing as editing
            from uuid import uuid4
            before = editing.current(context, draft)
            entries = json.loads(editing.encode(before))
            si = self.source if self.source >= 0 else selection(context)
            if not 0 <= si < len(entries): raise ValueError('Select a point set.')
            item = entries[si]; pi = len(item['ids'])
            if pi >= tags.MAX_POINTS: raise ValueError('Reach supports at most 32 points per set.')
            reference = item['set']['frame']
            anchor_matrix = preview = None
            if reference >= 0:
                from ..game_view_sapien_script_points import preview_ready
                from . import script_point_frames
                if script_point_frames.offline(context):
                    target = before.frames[reference]
                    transform = script_point_frames.saved_poses(draft, (target,)).get(target)
                    if transform is None:
                        raise ValueError('The saved anchor pose is unavailable. Open Sapien Live View to place a point at the cursor.')
                    anchor_matrix, preview = frame_matrix(context.scene, transform), (reference, transform)
                else:
                    parent = next((helper for helper in draft.collection.objects if helper.get(FRAME) == reference), None)
                    if parent is None or not preview_ready(context, reference):
                        raise ValueError('Wait for Sapien to resolve the reference frame before placing a point at the cursor.')
                    anchor_matrix = parent.matrix_world
            name = unique_name(f'p{pi}', item['set']['names'])
            pose = cursor_pose(context, item['set']['bsp'], anchor_matrix)
            item['set']['names'].append(name); item['poses'].append(asdict(pose))
            item['ids'].append(uuid4().hex); item['restrictions'].append('')
            item['references'].append(reference)
            editing.commit(context, draft, before, editing.decode(json.dumps(entries), before), si, frame_preview=preview)
        except (ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc)); return {'CANCELLED'}
        return {'FINISHED'}


class NWO_ScriptPointDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    tags_root: bpy.props.StringProperty()
    revision: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty(default='{}')
    bsps: bpy.props.StringProperty(default='[]')
    frames: bpy.props.StringProperty(default='[]')
    frame_layout: bpy.props.StringProperty(default='')
    scale: bpy.props.StringProperty()
    forward: bpy.props.StringProperty()
    collection: bpy.props.PointerProperty(type=bpy.types.Collection)
    sets: bpy.props.StringProperty(default='')
    original_sets: bpy.props.StringProperty(default='')
    created: bpy.props.StringProperty(default='[]')
    layout: bpy.props.StringProperty(default='')
    base_identities: bpy.props.StringProperty(default='')
    active_set: bpy.props.EnumProperty(name='Point Set', items=set_items, update=select_set)


class NWO_ScriptPoint(bpy.types.PropertyGroup):
    bsp: bpy.props.EnumProperty(name='BSP', items=bsp_items, update=changed)


class NWO_OT_LoadScriptPoints(bpy.types.Operator):
    bl_idname = 'nwo.load_script_points'
    bl_label = 'Load Script Points'
    bl_description = 'Edit command-script point sets, names, positions, facing and BSP with protected script references'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        from . import objectives
        return context.mode == 'OBJECT' and workspaces.mode(context.workspace) in {'AI', 'MISSION'} and objectives.browser(context) is not None

    def invoke(self, context, event):
        draft = draft_for(context.scene)
        if draft.collection and protects(context, draft.source, draft.tags_root, reload=True):
            return context.window_manager.invoke_confirm(self, event, title='Reload Script Points?',
                message='Discard script point edits and read the saved tag.', confirm_text='Reload')
        return self.execute(context)

    def execute(self, context):
        from . import objectives, trigger_volumes
        try:
            path, root = trigger_volumes.source_path(objectives.browser(context).source)
            load(context, path, root)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc)); return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_RetryScriptPointSync(bpy.types.Operator):
    bl_idname = 'nwo.retry_script_point_sync'
    bl_label = 'Retry Script Point Sync'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        from .ai_authoring import live_controller
        controller = live_controller(context)
        result = controller.readiness.features.get('script_points') if controller else None
        return bool(result and result.phase in {Phase.PENDING, Phase.CONFLICT} and controller.future is None)

    def execute(self, context):
        from .ai_authoring import live_controller
        live_controller(context).script_points.restore()
        return {'FINISHED'}


def draw(layout, context):
    draft = draft_for(context.scene)
    layout.operator_context = 'INVOKE_DEFAULT'
    layout.operator('nwo.load_script_points', text='Reload Script Points' if draft.collection else 'Load Script Points', icon='FILE_REFRESH')
    if not draft.collection:
        return
    if NWO_OT_RetryScriptPointSync.poll(context):
        layout.operator('nwo.retry_script_point_sync', icon='FILE_REFRESH')
    if draft.original_sets:
        index = selection(context)
        sets = definitions(draft)
        has_set = 0 <= index < len(sets)
        row = layout.row(align=True)
        row.operator('nwo.create_script_point_set', text='New Set', icon='ADD')
        duplicate = row.row(align=True); duplicate.enabled = has_set
        op = duplicate.operator('nwo.create_script_point_set', text='Duplicate Set', icon='DUPLICATE'); op.duplicate = True; op.source = index
        layout.prop(draft, 'active_set')
        row = layout.row(); row.enabled = has_set
        row.operator('nwo.add_script_point', icon='ADD').source = index
        if draft.layout:
            row = layout.row(align=True); row.enabled = has_set
            for action, label, icon in (('RENAME', 'Rename Set', 'GREASEPENCIL'), ('DELETE', 'Delete Set', 'TRASH')):
                op = row.operator('nwo.edit_script_point', text=label, icon=icon)
                op.action = action; op.whole_set = True; op.source = index
            if has_set:
                row = layout.row(align=True)
                framed = sets[index].frame >= 0
                op = row.operator('nwo.edit_script_point_frame',
                                  text='Change Set Anchor' if framed else 'Attach Set to Object', icon='LINKED')
                op.whole_set = True; op.source = index
                if framed:
                    op = row.operator('nwo.edit_script_point_frame', text='Detach Set', icon='UNLINKED')
                    op.whole_set = op.detach = True; op.source = index
    else:
        layout.label(text='Reload Script Points to enable set creation', icon='INFO')
    if draft.layout:
        from .script_point_editing import decode as layout_catalog
        points = layout_catalog(draft.layout, baseline(draft)).points
        skipped = sum(bool(p.restriction) for p in points.values())
    else:
        points, skipped = displayed_points(draft.baseline, draft.original_sets, draft.created)
    if skipped:
        layout.label(text=f'{skipped} unresolved points omitted', icon='INFO')
    ob = context.object
    key = ob.get(ROW) if contains_point(draft.collection, ob) else None
    if key not in points:
        layout.label(text='Select a script point in the Outliner')
        return
    point = points[key]
    layout.label(text=point.set_name, icon='OUTLINER_COLLECTION')
    layout.label(text=point.name, icon='EMPTY_AXIS')
    if draft.layout:
        row = layout.row(align=True)
        for action, label, icon in (('RENAME', 'Rename Point', 'GREASEPENCIL'), ('DELETE', 'Delete Point', 'TRASH')):
            op = row.operator('nwo.edit_script_point', text=label, icon=icon); op.action = action
            op.source, op.point = map(int, key.split(':'))
        set_index = int(key.split(':')[0])
        if definitions(draft)[set_index].frame == -1:
            row = layout.row(align=True)
            row.operator('nwo.edit_script_point_frame', text='Change Anchor' if point.reference >= 0 else 'Attach to Object', icon='LINKED')
            if point.reference >= 0:
                row.operator('nwo.edit_script_point_frame', text='Detach Frame', icon='UNLINKED').detach = True
    if point.reference >= 0:
        from ..game_view_sapien_script_points import preview_ready
        from .script_point_frames import offline
        layout.label(text=f'Reference Frame {point.reference}', icon='LINKED')
        if offline(context):
            ready = ob.parent and abs(ob.parent.matrix_world.to_3x3().determinant()) > 1e-12
            layout.label(text='Saved anchor pose' if ready else 'Saved anchor pose unavailable', icon='INFO')
        elif not preview_ready(context, point.reference):
            layout.label(text='Live frame preview unavailable', icon='INFO')
        layout.prop(ob, 'location', text='Local Position')
    else:
        layout.prop(ob.nwo_script_point, 'bsp')
        layout.prop(ob, 'location')
    order = ob.get(FACING_ORDER, 'ZYX')
    if ob.rotation_mode == order:
        layout.prop(ob, 'rotation_euler', index=2, text='Heading')
        layout.prop(ob, 'rotation_euler', index=1 if draft.forward.startswith('x') else 0, text='Elevation')
    else:
        layout.label(text=f'Use {order} Euler rotation to edit facing here', icon='INFO')
    layout.label(text='Save Scenario Tag saves sets and points')


from .script_point_editing import NWO_OT_EditScriptPoint
from .script_point_frames import NWO_OT_ScriptPointFrame

classes = (NWO_OT_EditScriptPoint, NWO_OT_ScriptPointFrame, NWO_ScriptPointDraft, NWO_ScriptPoint,
           NWO_OT_LoadScriptPoints, NWO_OT_RetryScriptPointSync, NWO_OT_CreateScriptPointSet, NWO_OT_AddScriptPoint)


@persistent
def restore_saved_frames(_):
    from .script_point_frames import restore_saved
    _saved.clear()
    for scene in bpy.data.scenes:
        restore_saved(draft_for(scene))


def register():
    for cls in classes: bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_script_point_draft = bpy.props.PointerProperty(type=NWO_ScriptPointDraft)
    bpy.types.Object.nwo_script_point = bpy.props.PointerProperty(type=NWO_ScriptPoint)
    bpy.app.handlers.load_post.append(restore_saved_frames)


def unregister():
    bpy.app.handlers.load_post.remove(restore_saved_frames)
    del bpy.types.Object.nwo_script_point
    del bpy.types.Scene.nwo_script_point_draft
    for cls in reversed(classes): bpy.utils.unregister_class(cls)
    _saved.clear()
    decode.cache_clear()
    decode_sets.cache_clear()
    decode_frames.cache_clear()
    created_values.cache_clear()
    displayed_points.cache_clear()
    set_options.cache_clear()
    layout_options.cache_clear()
    bsp_options.cache_clear()
    from .script_point_editing import decoded_layout
    decoded_layout.cache_clear()
