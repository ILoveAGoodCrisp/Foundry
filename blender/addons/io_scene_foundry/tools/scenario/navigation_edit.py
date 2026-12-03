"""Use native Blender curves and empties for one Reach AI area at a time."""
import json
from functools import lru_cache
from math import atan2, cos, hypot, isclose, sin, sqrt
from pathlib import Path
import time
from uuid import uuid4

import bpy
from bpy_extras import view3d_utils
from mathutils import Matrix, Vector

from ...coordinate_system import CoordinateSystem, axis_rotation
from ...game.sapien_edit_status import Phase
from ...tags import scenario_navigation as tags
from ...tags.scenario_objective_edits import encode


COLLECTION = 'foundry_ai_navigation'
ROW = 'foundry_ai_navigation_row'
FRAME = 'foundry_ai_navigation_frame'
FRAME_RECORD = 'foundry_ai_navigation_frame_record'
NORMAL = 'foundry_ai_surface_normal'
GENERATED = 'foundry_ai_generated'
OUTLINE = 'outline'
FLAG_GROUPS = ('flags', 'postures')


def prop_name(name):
    return name.replace(' ', '_').replace("'", '')


def generation_prop(name):
    return 'generation_' + prop_name(name)


def generation_baseline(draft):
    baseline = display_data(draft.baseline)
    if 'generation' in baseline:
        return baseline['generation']
    if display_data(draft.changes).get(draft.active, {}).get('create'):
        return tags.GENERATION_DEFAULTS
    from . import save_history
    from ...tags.scenario_save_history import transaction
    path = Path(draft.source).resolve()
    with transaction(save_history.floor_reads(draft.id_data, path)):
        return tags.read_generation(path, draft.tags_root, draft.revision, tuple(map(int, draft.active.split(':'))))


def current_generation(draft):
    baseline = generation_baseline(draft)
    if 'generation' not in display_data(draft.baseline):
        return baseline
    settings = {name: getattr(draft, generation_prop(name)) for name in baseline}
    preset = settings['preset']
    settings['preset'] = baseline['preset'] if preset == 'KEEP' else int(preset)
    return settings


def set_generation(draft, settings):
    for name, setting in settings.items():
        if name == 'preset':
            setting = str(setting) if type(setting) is int and 0 <= setting < len(tags.GENERATION_PRESETS) else 'KEEP'
        setattr(draft, generation_prop(name), setting)


def expand_generation(draft, _context):
    if not draft.show_generation or not draft.active or 'generation' in display_data(draft.baseline):
        return
    try:
        baseline = generation_baseline(draft)
        set_generation(draft, baseline)
        draft.baseline = encode({**display_data(draft.baseline), 'generation': baseline})
        draft.generation_error = ''
    except (OSError, ValueError, RuntimeError) as exc:
        draft.generation_error = str(exc)


def draft_for(scene):
    return getattr(scene, 'nwo_navigation_draft', None)


def rebuild_needed(draft):
    return draft.source in display_data(draft.rebuild_targets)


def set_rebuild_needed(draft, needed, *, source=None, areas=(), shapes=()):
    source = source or draft.source
    targets = set(json.loads(draft.rebuild_targets))
    pending = json.loads(draft.rebuild_areas)
    pending_shapes = json.loads(draft.rebuild_shapes)
    if needed:
        if source not in targets or source in pending:
            pending[source] = sorted(set(pending.get(source, ())) | set(areas))
        targets.add(source)
        if shapes:
            pending_shapes[source] = sorted(set(pending_shapes.get(source, ())) | set(shapes))
    else:
        targets.discard(source)
        pending.pop(source, None)
        pending_shapes.pop(source, None)
    draft.rebuild_targets = encode(sorted(targets))
    draft.rebuild_areas = encode(pending)
    draft.rebuild_shapes = encode(pending_shapes)


def accept_partial_rebuild(draft, covered, source, *, rebuilt_shapes=False):
    pending = json.loads(draft.rebuild_areas)
    if source not in pending:
        return
    shapes = json.loads(draft.rebuild_shapes)
    attached = {f'{zone}:{area}' for zone, area in covered}
    if rebuilt_shapes:
        if source in shapes:
            shapes[source] = sorted(set(shapes[source]) - attached)
            draft.rebuild_shapes = encode(shapes)
    else:
        attached.difference_update(shapes.get(source, ()))
    remaining = set(pending[source]) - attached
    if remaining:
        pending[source] = sorted(remaining)
        draft.rebuild_areas = encode(pending)
    else:
        set_rebuild_needed(draft, False, source=source)


@lru_cache(maxsize=4)
def display_data(encoded):
    return json.loads(encoded)


def close(a, b):
    return isclose(a, b, rel_tol=2e-7, abs_tol=1e-6)


def same_position(a, b):
    return len(a) == len(b) and all(close(x, y) for x, y in zip(a, b))


def curve_positions(ob, matrix=None):
    curve = ob.data
    if (ob.type != 'CURVE' or len(curve.splines) != 1 or ob.modifiers or curve.shape_keys
            or curve.dimensions != '3D' or curve.extrude or curve.offset or curve.bevel_depth
            or curve.bevel_object or curve.taper_object):
        raise ValueError('An AI area outline must be a single 3D Poly curve without modifiers or bevel.')
    spline = curve.splines[0]
    if spline.type != 'POLY' or not spline.use_cyclic_u:
        raise ValueError('Keep the AI area outline as a closed Poly curve.')
    matrix = ob.matrix_world if matrix is None else matrix
    return tuple(matrix @ point.co.to_3d() for point in spline.points)


def frame_matches(helper, reference, record):
    stored = helper.get(FRAME_RECORD)
    return stored == record if stored and record else helper.get(FRAME) == reference


def authored_matrix(ob, reference, collection, record=None):
    parent = ob.parent
    if reference >= 0:
        if (parent is None or not frame_matches(parent, reference, record) or parent.name not in collection.objects
                or parent.parent or ob.matrix_parent_inverse != Matrix.Identity(4)):
            raise ValueError(f'{ob.name}: keep its scenario reference-frame parent.')
        return ob.matrix_basis
    if parent is not None:
        raise ValueError(f'{ob.name}: world-space AI navigation markers must remain unparented.')
    return ob.matrix_world


def uses_world_surface(snapshot):
    return (snapshot.get('manual_reference', -1) == -1 and snapshot.get('outline_reference', -1) == -1
            and not snapshot.get('mixed_outline', False))


def preview_frame_records(draft):
    records = dict(display_data(draft.baseline).get('frames', {}))
    change = display_data(draft.changes).get(draft.active, {})
    for binding in tags.frame_bindings({draft.active: change}):
        if binding['index'] >= 0:
            records[str(binding['index'])] = binding['record']
    return records


def can_place_on_world(draft, *, allow_mixed=False):
    change = display_data(draft.changes).get(draft.active, {})
    base = display_data(draft.baseline)
    if vertices := change.get('outline_vertices'):
        references = {vertex['reference'] for vertex in vertices}
        world = references == {-1} and base.get('manual_reference', -1) in (-1, base.get('outline_reference', -1))
        return world or (allow_mixed and len(references) > 1)
    binding = change.get('outline_frame')
    if binding:
        return binding['index'] == -1
    return uses_world_surface(base) or (allow_mixed and base.get('mixed_outline', False))


def active_changes(context, draft, staged):
    from . import navigation_outline
    before = json.loads(draft.baseline)
    collection = draft.collection
    if collection is None or collection.name not in context.scene.collection.children:
        raise ValueError('The AI area edit collection is missing. Discard the area edit to reopen it.')
    if collection.users > 2:
        raise ValueError('Use a single scene for this AI area edit collection.')
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    if (coordinates.scale, coordinates.forward) != (draft.scale, draft.forward):
        raise ValueError('Restore the scene units and forward axis used to open this AI area.')
    to_halo = axis_rotation(coordinates.to_halo_rotation).to_3x3()

    def halo_position(v):
        return tags.vector((to_halo @ v) * coordinates.to_world_scale)

    def keep_precision(position, previous):
        # Reopening a staged edit goes through Blender's float transforms
        # again. Keep exact tag coordinates where only rounding changed.
        return [b if close(a, b) else a for a, b in zip(position, previous)]

    objects = {}
    for ob in collection.objects:
        key = ob.get(ROW)
        if key is None:
            continue
        if (key in objects or ob.library or ob.override_library or ob.constraints
                or ob.animation_data or len(ob.users_collection) != 1):
            raise ValueError(f'{ob.name}: AI navigation markers must be local and unique.')
        objects[key] = ob
        if ob.mode == 'EDIT':
            ob.update_from_editmode()
    context.view_layer.update()
    removed = set(json.loads(draft.removed))
    # Native Blender Delete is an authored removal, including through undo.
    removed.update(before['points'].keys() - objects.keys())
    existing = {key: point for key, point in before['points'].items() if key not in removed}
    curve = objects.get(OUTLINE)
    vertex_mode = curve is not None and curve.get(navigation_outline.PREVIEW)
    expected = set(existing)
    if before['outline'] or before.get('outline_vertices'):
        expected.add(OUTLINE)
    if vertex_mode:
        expected.update(key for key in objects if navigation_outline.ordinal(key) is not None)
    added = objects.keys() - expected
    if (not removed <= before['points'].keys() or not expected <= objects.keys()
            or any(not tags.NEW_POINT(key) for key in added)):
        raise ValueError('Use Place Firing Point or Delete Selected Firing Points to change the markers.')
    patch = {}
    if removed:
        patch['removed'] = sorted(removed, key=int)
    properties = {name: getattr(draft, prop_name(name)) for name in before['properties']}
    properties = {name: setting for name, setting in properties.items() if
                  (setting != before['properties'][name] if name in tags.AREA_FLAGS
                   else not close(setting, before['properties'][name]))}
    if properties:
        patch['properties'] = properties
    if generation := before.get('generation'):
        settings = current_generation(draft)
        changed = {name: setting for name, setting in settings.items()
                   if (not close(setting, generation[name]) if name in (*tags.GENERATION_ANGLES, *tags.GENERATION_DISTANCES)
                       else setting != generation[name])}
        if changed:
            patch['generation'] = changed
    if vertex_mode:
        vertices = navigation_outline.collect(collection, before, staged, coordinates)
        if vertices is not None:
            patch['outline_vertices'] = vertices
    elif before['outline']:
        ob = curve
        original_reference = before.get('outline_reference', -1)
        binding = staged.get('outline_frame')
        reference = binding['index'] if binding else original_reference
        record = binding['record'] if binding else before.get('frames', {}).get(str(reference))
        positions = curve_positions(ob, authored_matrix(ob, reference, collection, record))
        raw_outline = [halo_position(p) for p in positions]
        previous = staged.get('outline', before['outline'])
        outline = ([keep_precision(p, reference) for p, reference in zip(raw_outline, previous)]
                   if len(raw_outline) == len(previous) else raw_outline)
        if binding or len(outline) != len(before['outline']) or any(not same_position(a, b) for a, b in zip(outline, before['outline'])):
            winding = previous if binding else before['outline']
            tags.validate_outline(before['name'], winding, raw_outline)
            tags.validate_outline(before['name'], winding, outline)
            patch['outline'] = outline
            if original_reference >= 0:
                patch['outline_reference'] = original_reference
            if binding:
                normals = binding['normals']
                if len(outline) != len(normals):
                    known = {tuple(p): normal for p, normal in zip(previous, normals)}
                    normals = [known.get(tuple(p), binding['normals'][0]) for p in outline]
                patch['outline_frame'] = dict(binding, normals=normals)
    points, additions = {}, {}
    for key, ob in objects.items():
        if key == OUTLINE or vertex_mode and navigation_outline.ordinal(key) is not None:
            continue
        if ob.type != 'EMPTY':
            raise ValueError('Firing-point markers must be empties.')
        original = existing.get(key)
        previous = staged.get('points' if original else 'added', {}).get(key, {})
        binding = previous.get('frame')
        frame = original.get('reference', -1) if original else -1
        if binding:
            frame = binding['index']
        record = binding['record'] if binding else before.get('frames', {}).get(str(frame))
        matrix = authored_matrix(ob, frame, collection, record)
        position = halo_position(matrix.translation)
        reference = previous.get('position', original['position'] if original else None)
        if reference is not None:
            position = keep_precision(position, reference)
        basis = matrix.to_3x3()
        facing_axis = to_halo @ basis.col[0]
        if (basis.determinant() <= 0 or facing_axis.xy.length < 1e-6
                or abs(facing_axis.normalized().z) > 1e-4 or basis.col[2].normalized().z < .9999):
            raise ValueError(f'{ob.name}: use a positive scale and rotate around Z only.')
        facing = atan2(facing_axis.y, facing_axis.x)
        if original is None:
            old_facing = previous.get('facing', facing)
            if abs(atan2(sin(facing - old_facing), cos(facing - old_facing))) <= 1e-6:
                facing = old_facing
            additions[key] = dict(position=position, facing=tags.f32(facing), normal=list(ob[NORMAL]),
                flags={name: getattr(ob.nwo_navigation_point, prop_name(name)) for name in tags.POINT_FLAGS},
                postures={name: getattr(ob.nwo_navigation_point, prop_name(name)) for name in tags.POSTURES})
            if binding:
                additions[key]['frame'] = binding
            if ob.get(GENERATED, False):
                additions[key]['generated'] = True
            continue
        old_facing = previous.get('facing', original['facing'])
        delta = facing - old_facing
        if abs(atan2(sin(delta), cos(delta))) <= 1e-6:
            facing = old_facing
        delta = facing - original['facing']
        result = {}
        if binding:
            result['frame'] = binding
        if binding or not same_position(position, original['position']):
            result['position'] = position
        if binding or abs(atan2(sin(delta), cos(delta))) > 1e-6:
            result['facing'] = tags.f32(facing)
        for group in FLAG_GROUPS:
            flags = {name: getattr(ob.nwo_navigation_point, prop_name(name)) for name in original[group]}
            flags = {name: setting for name, setting in flags.items() if setting != original[group][name]}
            if flags:
                result[group] = flags
        if result:
            points[key] = result
    if points:
        patch['points'] = points
    if additions:
        patch['added'] = additions
    return patch


def collect_changes(context, draft):
    changes = json.loads(draft.changes)
    if draft.active:
        change = active_changes(context, draft, changes.get(draft.active, {}))
        change.update({k: v for k, v in changes.get(draft.active, {}).items() if k in {'create', 'name'}})
        if change:
            changes[draft.active] = change
        else:
            changes.pop(draft.active, None)
    return changes


def edit_for(context, path, root):
    draft = draft_for(context.scene)
    if draft is None or not draft.source or Path(draft.source) != path:
        return None
    if Path(draft.tags_root) != root or context.scene.library or context.scene.override_library:
        raise ValueError('Use a local scene in the project that owns these AI navigation edits.')
    changes = collect_changes(context, draft)
    return tags.Edit(draft.revision, changes) if changes else None


def protects(context, path, root, reload=False):
    draft = draft_for(context.scene)
    if not draft or not draft.source or (not reload and Path(draft.source) == path and Path(draft.tags_root) == root):
        return False
    try:
        return bool(collect_changes(context, draft))
    except (ValueError, RuntimeError, AttributeError):
        return True


def remove_editor(scene, draft):
    collection = draft.collection
    draft.collection = None
    if collection is not None and collection.name in scene.collection.children:
        def owned(ob):
            return ROW in ob or FRAME in ob
        if collection.users == 1 and (collection.children or any(not owned(ob) for ob in collection.objects)):
            # Keep unrelated objects and collections if the user put them here.
            for ob in tuple(collection.objects):
                if not owned(ob) and ob.name not in scene.collection.objects:
                    scene.collection.objects.link(ob)
            for child in tuple(collection.children):
                if child.name not in scene.collection.children:
                    scene.collection.children.link(child)
        # A duplicated scene can share the collection. Remove only this link.
        scene.collection.children.unlink(collection)
        if not collection.users:
            for ob in tuple(collection.objects):
                collection.objects.unlink(ob)
                if owned(ob) and not ob.users:
                    data = ob.data
                    bpy.data.objects.remove(ob)
                    if isinstance(data, bpy.types.Curve) and not data.users:
                        bpy.data.curves.remove(data)
            bpy.data.collections.remove(collection)
    draft.active = draft.baseline = ''
    draft.removed = '[]'


def reset(context, path, root, revision, *, discard):
    draft = draft_for(context.scene)
    if discard or draft.source != str(path) or draft.tags_root != str(root):
        if draft.active and context.mode != 'OBJECT':
            raise ValueError('Exit Edit Mode before reloading the scenario.')
        remove_editor(context.scene, draft)
        draft.changes = '{}'
        draft.selection = ''
    draft.source, draft.tags_root, draft.revision = str(path), str(root), revision


def accept_saved(scene, saved, revision):
    from . import navigation_outline
    draft = draft_for(scene)
    if not draft or not revision or not draft.source:
        return lambda: None
    previous = (draft.revision, draft.changes, draft.baseline, draft.removed,
                draft.rebuild_targets, draft.rebuild_areas, draft.rebuild_shapes, draft.active, draft.selection)
    bindings = []
    frame_helpers = []
    vertex_references = []
    draft.revision = revision
    if saved:
        if draft.active:
            indices = saved.point_indices.get(int(draft.active.split(':')[0]), {})
            change = saved.changes.get(draft.active, {})
            draft.baseline = encode(tags.point_snapshot_after(json.loads(draft.baseline), change, indices, saved.frame_indices))
            if 'name' in change:
                baseline = json.loads(draft.baseline)
                baseline['name'] = change['name']
                draft.baseline = encode(baseline)
            draft.removed = '[]'
            for ob in draft.collection.objects:
                reference = ob.get(FRAME)
                if reference in saved.frame_indices:
                    frame_helpers.append((ob, reference, ob.name))
                    ob[FRAME] = target = saved.frame_indices[reference]
                    ob.name = f'Navigation Reference Frame {target}'
                reference = ob.get(navigation_outline.REFERENCE)
                if reference in saved.frame_indices:
                    vertex_references.append((ob, reference))
                    ob[navigation_outline.REFERENCE] = saved.frame_indices[reference]
                key = ob.get(ROW)
                if key in indices and indices[key] != key:
                    bindings.append((ob, key, ob.name))
                    ob[ROW] = indices[key]
                    if tags.NEW_POINT(key) or ob.name == f'Firing Point {key}':
                        ob.name = f'Firing Point {indices[key]}'
            from ...tags.scenario_navigation_structure import remap_key
            draft.active = remap_key(draft.active, saved.zone_indices, saved.area_indices) or ''
        draft.changes = '{}'
        from ...tags.scenario_navigation_structure import remap_key
        if draft.selection:
            draft.selection = remap_key(draft.selection, saved.zone_indices, saved.area_indices) or ''
        for prop in ('rebuild_areas', 'rebuild_shapes'):
            pending = json.loads(getattr(draft, prop))
            if draft.source in pending:
                pending[draft.source] = sorted({mapped for key in pending[draft.source]
                    if (mapped := remap_key(key, saved.zone_indices, saved.area_indices)) is not None})
                setattr(draft, prop, encode(pending))
        if (draft.source in json.loads(draft.rebuild_areas) and not json.loads(draft.rebuild_areas)[draft.source]
                and not saved.geometry_changed):
            set_rebuild_needed(draft, False)
        if saved.geometry_changed:
            shapes = tags.shape_changes(saved.changes)
            areas = saved.pending_areas
            if areas is None:
                areas = shapes | {key for key, _ in tags.firing_changes(saved.changes)}
            areas = {mapped for key in areas if (mapped := remap_key(key, saved.zone_indices, saved.area_indices)) is not None}
            shapes = {mapped for key in shapes if (mapped := remap_key(key, saved.zone_indices, saved.area_indices)) is not None}
            set_rebuild_needed(draft, True, areas=areas, shapes=shapes)

    def rollback():
        (draft.revision, draft.changes, draft.baseline, draft.removed,
         draft.rebuild_targets, draft.rebuild_areas, draft.rebuild_shapes, draft.active, draft.selection) = previous
        for ob, key, name in bindings:
            ob[ROW], ob.name = key, name
        for ob, reference, name in frame_helpers:
            ob[FRAME], ob.name = reference, name
        for ob, reference in vertex_references:
            ob[navigation_outline.REFERENCE] = reference

    return rollback


def editor_object(collection, name, data, key):
    ob = bpy.data.objects.new(name, data)
    collection.objects.link(ob)
    ob[ROW] = key
    ob.hide_render = True
    ob.nwo.export_this = False
    return ob


def parent_to_frame(ob, collection, reference, record=None):
    if reference < 0:
        ob.parent = None
        ob.hide_set(False)
        return None
    parent = next((helper for helper in collection.objects if FRAME in helper and frame_matches(helper, reference, record)), None)
    if parent is None:
        parent = bpy.data.objects.new(f'Navigation Reference Frame {reference}', None)
        collection.objects.link(parent)
        parent[FRAME] = reference
        parent.nwo.export_this = False
        parent.hide_render = parent.hide_select = True
        parent.empty_display_size = 0.
    if record:
        parent[FRAME_RECORD] = record
    ob.parent = parent
    ob.matrix_parent_inverse = Matrix.Identity(4)
    ob.hide_set(True)
    return parent


def frame_visibility(context, collection, visible=None, *, moving=()):
    for ob in collection.objects:
        parent = ob.parent
        if not parent or FRAME not in parent or context.view_layer.objects.get(ob.name) != ob:
            continue
        state = False if visible is None else visible.get(parent.session_uid)
        if state is not None and ob.hide_get() == state:
            ob.hide_set(not state)
        if state is not None and is_firing_point(ob.get(ROW)) and ob.nwo_navigation_point.ground_point:
            locked = (parent.session_uid not in moving,) * 3
            if tuple(ob.lock_location) != locked:
                ob.lock_location = locked


def place_existing_point(ob, collection, coordinates, point, record=None):
    reference = point.get('reference', -1)
    parent = parent_to_frame(ob, collection, reference, record)
    ob.location = coordinates.position(point['position'], world_units=True)
    ob.rotation_euler.z = point['facing'] + coordinates.from_halo_rotation
    ob.lock_location = (reference >= 0 and point['flags']['ground point'],) * 3
    return parent


def point_object(collection, coordinates, key, point, marker_size, record=None):
    name = 'New Firing Point' if tags.NEW_POINT(key) else f'Firing Point {key}'
    ob = editor_object(collection, name, None, key)
    ob.empty_display_type = 'ARROWS'
    ob.empty_display_size = coordinates.distance(marker_size, world_units=True)
    ob.lock_rotation = (True, True, False)
    ob.lock_scale = (True, True, True)
    place_existing_point(ob, collection, coordinates, point, record)
    if point.get('normal') is not None:
        ob[NORMAL] = point['normal']
    if point.get('generated', False):
        ob[GENERATED] = True
    for group in FLAG_GROUPS:
        for name, enabled in point[group].items():
            setattr(ob.nwo_navigation_point, prop_name(name), enabled)
    return ob


def select_object(context, ob):
    for selected in context.selected_objects:
        selected.select_set(False)
    ob.select_set(True)
    context.view_layer.objects.active = ob


def active_editor(context):
    from . import workspaces
    draft = draft_for(context.scene)
    if (context.mode == 'OBJECT' and workspaces.mode(context.workspace) == 'AI'
            and draft and draft.active and draft.collection and draft.collection.users == 2):
        return draft
    return None


def place_point(context, draft, position, normal, heading, *, generated=False, select=True, anchor=None, staged=None,
                verified_surface=False, ground=True, flags=None):
    if ground and anchor is None and not can_place_on_world(draft, allow_mixed=verified_surface):
        raise ValueError('Ground point placement requires a world-space AI area.')
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    if (coordinates.scale, coordinates.forward) != (draft.scale, draft.forward):
        raise ValueError('Restore the scene units and forward axis used to open this AI area.')
    if ground and anchor is None and normal[2] < .2:
        raise ValueError('Choose a floor surface for the firing point.')
    nx, ny, nz = normal
    enabled = (('open', 'ground point') if ground else ()) if flags is None else flags
    point = dict(position=tags.vector(position), facing=tags.f32(heading),
                 normal=[tags.f32(atan2(ny, nx)), tags.f32(atan2(nz, hypot(nx, ny)))],
                 flags={name: name in enabled for name in tags.POINT_FLAGS},
                 postures={name: False for name in tags.POSTURES}, generated=generated)
    point_key = f'new:{uuid4().hex}'
    if anchor is None:
        ob = point_object(draft.collection, coordinates, point_key, point, .25)
    else:
        from .script_points import frame_matrix
        index, frame, transform = anchor
        record = frame.pack().hex()
        ob = point_object(draft.collection, coordinates, point_key, dict(point, reference=index), .25, record)
        ob.parent.matrix_world = frame_matrix(context.scene, transform)
        ob.hide_set(False)
        ob.lock_location = (False, False, False)
        changes = json.loads(draft.changes) if staged is None else staged
        changes.setdefault(draft.active, {}).setdefault('added', {})[point_key] = dict(
            point, frame={'index': index, 'record': record})
        if staged is None:
            draft.changes = encode(changes)
    if select:
        select_object(context, ob)
    return ob


def cursor_anchor(context, draft):
    ob = context.active_object
    if (ob and ob.parent and FRAME in ob.parent and draft.collection.objects.get(ob.name) == ob
            and draft.collection.objects.get(ob.parent.name) == ob.parent):
        return ob.parent


class NWO_OT_PlaceAINavigationPoint(bpy.types.Operator):
    bl_idname = 'nwo.place_ai_navigation_point'
    bl_label = 'Place Firing Point'
    bl_description = 'Add a firing point on a walkable surface in the area you are editing'
    bl_options = {'UNDO'}

    from_cursor: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.from_cursor:
            return 'Snap the 3D cursor to a walkable floor. Offline, select an attached marker to use its model node'
        return cls.bl_description

    @classmethod
    def poll(cls, context):
        from .navigation_frames import controller
        from .script_point_frames import offline
        draft = active_editor(context)
        return bool(draft and (can_place_on_world(draft) or controller(context, draft)
                               or offline(context) and (cursor_anchor(context, draft) or can_place_on_world(draft, allow_mixed=True))))

    def invoke(self, context, _event):
        from .. import game_view, game_view_placement
        from . import navigation_frames, script_point_frames, workspaces
        self.area = workspaces.main_view(context.screen)
        if self.area is None:
            return {'CANCELLED'}
        self.region = next((r for r in self.area.regions if r.type == 'WINDOW'), None)
        if self.region is None:
            return {'CANCELLED'}
        self.window, self.workspace, self.scene = context.window, context.workspace, context.scene
        draft = active_editor(context)
        self.active, self.collection = draft.active, draft.collection
        self.view = self.future = self.timer = None
        self.sapien = None
        self.verifying = False
        self.saved_cursor = self.from_cursor and script_point_frames.offline(context)
        view = game_view._live
        if view is not None and view.window == self.window and view.area == self.area:
            self.sapien = navigation_frames.controller(context, draft)
            try:
                if not self.from_cursor:
                    if self.sapien is None:
                        with context.temp_override(area=self.area, region=self.region):
                            view = game_view_placement.live(context)
                    elif view.undoing or view.suspended or not view.depth or view.frame is None or view.loading_screen:
                        raise ValueError('Wait for a game depth frame before placing a firing point.')
                source = Path(draft.source).relative_to(draft.tags_root).as_posix().removesuffix('.scenario')
                if view.map[0].replace('\\', '/').removesuffix('.scenario').casefold() != source.casefold():
                    raise ValueError('Load the area’s scenario in Live View before placing a firing point.')
                if getattr(view, 'placing', False):
                    raise ValueError('Finish the current surface placement first.')
            except (ValueError, RuntimeError, OSError) as exc:
                self.report({'WARNING'}, str(exc))
                return {'CANCELLED'}
            self.view = view
            self.token = view.map, view.connections
        if self.saved_cursor and not cursor_anchor(context, draft) and not can_place_on_world(draft, allow_mixed=True):
            self.report({'WARNING'}, 'Select an attached area marker to place on its saved model node.')
            return {'CANCELLED'}
        if not self.saved_cursor and (self.from_cursor or not can_place_on_world(draft)) and self.sapien is None:
            self.report({'WARNING'}, 'Open this scenario in Sapien Live View to place a moving firing point.')
            return {'CANCELLED'}
        if self.view:
            self.view.placing = True
        if self.from_cursor:
            try:
                with context.temp_override(area=self.area, region=self.region):
                    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
                    axes = axis_rotation(coordinates.to_halo_rotation).to_3x3()
                    self.heading = self.view_heading(context, axes)
                    position = (axes @ context.scene.cursor.location) * coordinates.to_world_scale
                    if self.saved_cursor:
                        self.query_saved(context, draft, position)
                    else:
                        self.query(draft, position)
                self.timer = context.window_manager.event_timer_add(.04, window=self.window)
                context.workspace.status_text_set('Checking the firing point surface · Esc to cancel')
            except (ValueError, RuntimeError, OSError, ReferenceError) as exc:
                self.finish(context)
                self.report({'WARNING'}, str(exc))
                return {'CANCELLED'}
        else:
            context.workspace.status_text_set('Click a floor to add a firing point · Esc to cancel')
        context.window.cursor_modal_set('CROSSHAIR')
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    @staticmethod
    def view_heading(context, axes):
        direction = axes @ (context.region_data.view_rotation @ Vector((0, 0, -1)))
        return atan2(direction.y, direction.x) if direction.xy.length > 1e-4 else 0.

    def query(self, draft, position):
        from ...game.sapien_navigation import GroundBindings
        writer = self.sapien.state['navigation']
        bsp = display_data(draft.baseline)['bsp'] if can_place_on_world(draft, allow_mixed=True) else None
        self.request = draft.baseline, draft.changes
        position, heading = tuple(map(float, position)), self.heading

        def verify(_client, deadline):
            writer.check()
            return GroundBindings(writer, deadline).placement(writer.validation_document, position, heading, world_bsp=bsp)

        self.future = self.sapien.session._submit_operation(verify, timeout=8)
        self.verifying = True
        self.started = time.monotonic()

    def query_saved(self, context, draft, position):
        from . import ai_frame_preview, saved_floor, save_history
        parent = cursor_anchor(context, draft)
        self.saved_parent = parent.session_uid if parent else None
        frame = None
        if parent:
            record = parent.get(FRAME_RECORD) or preview_frame_records(draft).get(str(parent[FRAME]))
            if not record:
                raise ValueError('The selected marker’s reference frame is unresolved.')
            frame = tags.frames.Frame.decode(bytes.fromhex(record))
        path = Path(draft.source)
        self.saved_stamp = ai_frame_preview.source_stamp(context.scene, path)
        self.request = draft.baseline, draft.changes
        self.future = saved_floor.submit(saved_floor.cursor_placement, path, Path(draft.tags_root),
            save_history.floor_reads(context.scene, path), frame, tuple(position), self.heading, display_data(draft.baseline)['bsp'],
            ai_frame_preview.pose_overrides(context.scene, path, Path(draft.tags_root), (frame,)) if frame is not None else None)
        self.verifying = True
        self.started = time.monotonic()

    def apply_query(self, context, draft):
        from ..game_view_sapien_navigation import changed
        from .navigation_frames import controller, index_for, frame_choices
        if controller(context, draft) is not self.sapien or self.request != (draft.baseline, draft.changes):
            raise ValueError('The area edit changed during surface verification.')
        if self.saved_cursor:
            from . import ai_frame_preview, script_point_frames
            parent = cursor_anchor(context, draft)
            if (not script_point_frames.offline(context) or self.saved_parent != (parent.session_uid if parent else None)
                    or self.saved_stamp != ai_frame_preview.source_stamp(context.scene, Path(draft.source))):
                raise ValueError('The selected frame or scenario changed. Place the point again.')
        hit = self.future.result()
        if hit is None:
            raise ValueError('Choose a walkable surface with a verified navigation sector.')
        anchor = None
        if hit.frame is not None:
            choices = frame_choices(draft, self.sapien)
            index = index_for(hit.frame, choices, display_data(draft.changes))
            anchor = index, hit.frame, hit.transform
        place_point(context, draft, hit.position, hit.normal, hit.heading, anchor=anchor, verified_surface=True)
        changed(context=context)

    def finish(self, context):
        if self.future is not None:
            self.future.cancel()
        if self.timer is not None:
            context.window_manager.event_timer_remove(self.timer)
            self.timer = None
        if self.view is not None:
            self.view.placing = False
        try:
            self.window.cursor_modal_restore()
            self.workspace.status_text_set(None)
        except (ReferenceError, RuntimeError):
            pass

    def modal(self, context, event):
        from .. import game_view, game_view_placement
        from ...game.game_view_surfaces import Surfaces
        try:
            if event.type in {'ESC', 'RIGHTMOUSE', 'WINDOW_DEACTIVATE'}:
                self.finish(context)
                return {'CANCELLED'}
            draft = active_editor(context)
            if (context.window != self.window or context.workspace != self.workspace or context.scene != self.scene
                    or not draft or draft.active != self.active or draft.collection != self.collection
                    or self.area not in context.screen.areas[:]):
                raise ValueError('The area edit changed during placement.')
            if self.view and (game_view._live is not self.view or (self.view.map, self.view.connections) != self.token):
                raise ValueError('Live View changed during placement.')
            with context.temp_override(area=self.area, region=self.region):
                coordinates = CoordinateSystem.from_scene(context.scene.nwo)
                to_halo = axis_rotation(coordinates.to_halo_rotation).to_3x3()
                if event.type == 'LEFTMOUSE' and event.value == 'PRESS' and self.future is None:
                    self.position = event.mouse_x - self.region.x, event.mouse_y - self.region.y
                    x, y = self.position
                    if not (0 <= x < self.region.width and 0 <= y < self.region.height):
                        return {'RUNNING_MODAL'}
                    self.heading = self.view_heading(context, to_halo)
                    if not self.view:
                        origin = view3d_utils.region_2d_to_origin_3d(self.region, context.region_data, self.position)
                        ray = view3d_utils.region_2d_to_vector_3d(self.region, context.region_data, self.position)
                        hit, point, normal, _, _, _ = context.scene.ray_cast(context.evaluated_depsgraph_get(), origin, ray)
                        if not hit:
                            raise ValueError('No Blender surface under the cursor.')
                        place_point(context, draft, (to_halo @ point) * coordinates.to_world_scale, to_halo @ normal, self.heading)
                        self.finish(context)
                        return {'FINISHED'}
                    self.future = game_view_placement.depth_frame(self.view)
                    self.started = time.monotonic()
                    self.timer = context.window_manager.event_timer_add(.04, window=self.window)
                if self.future is not None:
                    if self.future.done():
                        if self.verifying:
                            self.apply_query(context, draft)
                            self.finish(context)
                            return {'FINISHED'}
                        frame, stamp = self.future.result()
                        if time.monotonic() - stamp > .5:
                            raise ValueError('The game depth frame expired. Try placing the point again.')
                        hit = Surfaces(frame).at(game_view_placement.surface_uv(context, frame, self.position))
                        if self.sapien is not None:
                            self.query(draft, hit.position)
                            return {'RUNNING_MODAL'}
                        place_point(context, draft, tuple(map(float, hit.position)), Vector(hit.normal), self.heading)
                        self.finish(context)
                        return {'FINISHED'}
                    if not self.saved_cursor and time.monotonic() - self.started > (8 if self.verifying else 5):
                        raise ValueError('The game surface query timed out.')
            return {'RUNNING_MODAL'} if self.future is not None else {'PASS_THROUGH'}
        except (ValueError, RuntimeError, OSError, ReferenceError) as exc:
            self.finish(context)
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}

    def cancel(self, context):
        self.finish(context)


class NWO_OT_CopyFiringPointSettings(bpy.types.Operator):
    bl_idname = 'nwo.copy_firing_point_settings'
    bl_label = 'Copy Firing Point Settings'
    bl_description = 'Copy settings from the active firing point to other selected points in this area, preserving their placement and ground bindings'
    bl_options = {'UNDO'}

    settings: bpy.props.EnumProperty(items=(
        ('ALL', 'Cover and Posture', 'Copy cover and posture flags'),
        ('COVER', 'Cover Only', 'Copy cover flags'),
        ('POSTURE', 'Posture Only', 'Copy posture flags')))

    @classmethod
    def poll(cls, context):
        draft = active_editor(context)
        ob = context.active_object
        return bool(draft and ob and ob.type == 'EMPTY' and is_firing_point(ob.get(ROW))
                    and ob.name in draft.collection.objects and ob.select_get())

    def execute(self, context):
        draft = active_editor(context)
        source = context.active_object
        targets = [ob for ob in context.selected_objects if ob != source and ob.type == 'EMPTY'
                   and ob.name in draft.collection.objects and is_firing_point(ob.get(ROW))]
        if not targets:
            self.report({'INFO'}, 'Select another firing point in the area, with the source point active.')
            return {'CANCELLED'}
        for ob in targets:
            if (ob.library or ob.override_library or ob.constraints or ob.animation_data
                    or len(ob.users_collection) != 1 or len(ob.users_scene) != 1):
                self.report({'ERROR'}, f'{ob.name} must be a local, unshared firing point without constraints or animation.')
                return {'CANCELLED'}
        fields = []
        if self.settings in {'COVER', 'ALL'}:
            fields.extend(name for name in tags.POINT_FLAGS if name != 'ground point')
        if self.settings in {'POSTURE', 'ALL'}:
            fields.extend(tags.POSTURES)
        values = {prop_name(name): getattr(source.nwo_navigation_point, prop_name(name)) for name in fields}
        count = 0
        for ob in targets:
            props = ob.nwo_navigation_point
            changes = {name: value for name, value in values.items() if getattr(props, name) != value}
            for name, value in changes.items():
                setattr(props, name, value)
            if changes:
                count += 1
        if not count:
            self.report({'INFO'}, 'Selected firing points already have these settings.')
            return {'CANCELLED'}
        self.report({'INFO'}, f'Updated {count} firing point{"s" if count != 1 else ""}.')
        return {'FINISHED'}


class NWO_OT_DeleteAINavigationPoints(bpy.types.Operator):
    bl_idname = 'nwo.delete_ai_navigation_points'
    bl_label = 'Delete Selected Firing Points'
    bl_description = 'Stage removal of selected firing points from the area you are editing'
    bl_options = {'UNDO'}

    @staticmethod
    def markers(context, draft):
        return [ob for ob in context.selected_objects
                if ob.type == 'EMPTY' and is_firing_point(ob.get(ROW)) and ob.name in draft.collection.objects
                and len(ob.users_collection) == 1]

    @classmethod
    def poll(cls, context):
        draft = active_editor(context)
        return bool(draft and cls.markers(context, draft))

    def execute(self, context):
        draft = active_editor(context)
        remove_points(draft, self.markers(context, draft))
        return {'FINISHED'}


class NWO_OT_ClearAINavigationPoints(bpy.types.Operator):
    bl_idname = 'nwo.clear_ai_navigation_points'
    bl_label = 'Clear Firing Points'
    bl_description = 'Remove the chosen class of firing points from the active area'
    bl_options = {'UNDO'}

    kind: bpy.props.EnumProperty(items=(('AUTOMATIC', 'Clear Automatic Points', 'Remove points made by generation'),
                                       ('MANUAL', 'Clear Manual Points', 'Remove manually placed firing points')))

    @classmethod
    def poll(cls, context):
        return active_editor(context) is not None

    def execute(self, context):
        draft = active_editor(context)
        try:
            points = firing_point_baseline(draft)['points']
            collect_changes(context, draft)
            automatic = self.kind == 'AUTOMATIC'
            markers = [ob for ob in draft.collection.objects if is_firing_point(ob.get(ROW))
                       and bool(points.get(ob[ROW], {}).get('generated', ob.get(GENERATED, False))) == automatic]
        except (OSError, ValueError, RuntimeError, ReferenceError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        if not markers:
            return {'CANCELLED'}
        remove_points(draft, markers)
        self.report({'INFO'}, f'Staged removal of {len(markers)} firing points.')
        return {'FINISHED'}


def remove_points(draft, markers):
    removed = set(json.loads(draft.removed))
    before = display_data(draft.baseline)['points']
    for ob in markers:
        if ob[ROW] in before:
            removed.add(ob[ROW])
        bpy.data.objects.remove(ob, do_unlink=True)
    draft.removed = encode(sorted(removed, key=int))


def is_firing_point(row):
    return isinstance(row, str) and (row.isdecimal() or tags.NEW_POINT(row))


def area_baseline(draft, key):
    created = json.loads(draft.changes).get(key, {}).get('create')
    return created or tags.read_area(draft.source, draft.tags_root, draft.revision, *map(int, key.split(':')))


def firing_point_baseline(draft):
    baseline = display_data(draft.baseline)
    if any('generated' not in point for point in baseline['points'].values()):
        return area_baseline(draft, draft.active)
    return baseline


def place_outline(ob, collection, coordinates, positions, reference, record=None):
    positions = [coordinates.position(p, world_units=True) for p in positions]
    origin = sum(positions, Vector()) / len(positions)
    parent = parent_to_frame(ob, collection, reference, record)
    ob.matrix_basis = Matrix.Translation(origin)
    for point, position in zip(ob.data.splines[0].points, positions):
        point.co = (*tuple(position - origin), 1)
    return parent


def open_area(context, key, baseline):
    from . import navigation_frames, navigation_outline, script_point_frames
    draft = draft_for(context.scene)
    if draft.collection and draft.collection.users > 2:
        raise ValueError('Use a single scene for this AI area edit collection.')
    changes = collect_changes(context, draft)
    change = changes.get(key, {})
    snapshot = tags.point_snapshot_after(baseline, change, {index: index for index in change.get('added', {})})
    encoded_baseline, encoded_changes = encode(baseline), encode(changes)
    remove_editor(context.scene, draft)
    collection = bpy.data.collections.new(f'AI Area Edit · {baseline["name"]}')
    collection[COLLECTION] = True
    context.scene.collection.children.link(collection)
    draft.collection = collection
    draft.active, draft.baseline, draft.changes = key, encoded_baseline, encoded_changes
    draft.removed = encode(change.get('removed', []))
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    draft.scale, draft.forward = coordinates.scale, coordinates.forward
    for name, setting in snapshot['properties'].items():
        setattr(draft, prop_name(name), setting)
    if settings := snapshot.get('generation'):
        set_generation(draft, settings)
    elif draft.show_generation:
        expand_generation(draft, context)

    objects = []
    halo_positions = snapshot['outline'] or [p['position'] for p in snapshot['points'].values() if p.get('reference', -1) == -1]
    extent = max((max(p[i] for p in halo_positions) - min(p[i] for p in halo_positions)
                  for i in range(3)), default=0.) if halo_positions else 0.
    marker_size = min(.85, max(.15, .035 * extent / sqrt(max(1, len(snapshot['points'])))))
    vertex_data = snapshot.get('outline_vertices', ())
    if snapshot['outline'] or vertex_data:
        curve = bpy.data.curves.new(snapshot['name'], 'CURVE')
        curve.dimensions = '3D'
        spline = curve.splines.new('POLY')
        spline.use_cyclic_u = True
        spline.points.add(len(vertex_data or snapshot['outline']) - 1)
        ob = editor_object(collection, f'{snapshot["name"]} · Outline', curve, OUTLINE)
        ob.lock_rotation = (True, True, False)
        ob.display_type = 'WIRE'
        if vertex_data:
            navigation_outline.make_handles(collection, ob, snapshot, coordinates)
            objects.extend(navigation_outline.handles(collection))
            context.view_layer.update()
            navigation_outline.update_curve(context, collection, ob)
        else:
            reference = snapshot.get('outline_reference', -1)
            place_outline(ob, collection, coordinates, snapshot['outline'], reference, snapshot['frames'].get(str(reference)))
            objects.append(ob)
    for index, point in snapshot['points'].items():
        if index not in change.get('removed', ()):
            record = snapshot['frames'].get(str(point.get('reference', -1)))
            objects.append(point_object(collection, coordinates, index, point, marker_size, record))
    if script_point_frames.offline(context):
        navigation_frames.restore_saved(context, draft)
    if first := next((ob for ob in objects if not ob.hide_get()), None):
        select_object(context, first)


def selection(context):
    from . import objectives
    state = objectives.browser(context)
    if state is None or state.navigation_scope != 'ZONE':
        return state, None, None
    zone = state.zones.get(state.zone_choice)
    area = state.navigation_areas.get(state.navigation_area) if zone is not None else None
    return state, zone, area


class NWO_OT_EditAINavigationArea(bpy.types.Operator):
    bl_idname = 'nwo.edit_ai_navigation_area'
    bl_label = 'Edit Selected Area'
    bl_description = 'Show this area’s editable outline and firing points in Blender'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        from . import objectives, workspaces
        _, _, area = selection(context)
        return (context.mode == 'OBJECT' and workspaces.mode(context.workspace) == 'AI'
                and area is not None and not objectives._catalog.has_separate_ai_tags
                and draft_for(context.scene).active != f'{area.zone}:{area.area}')

    def execute(self, context):
        _, zone, area = selection(context)
        draft = draft_for(context.scene)
        try:
            baseline = area_baseline(draft, f'{area.zone}:{area.area}')
            open_area(context, f'{area.zone}:{area.area}', baseline)
        except (OSError, ValueError, RuntimeError, AttributeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_FinishAINavigationArea(bpy.types.Operator):
    bl_idname = 'nwo.finish_ai_navigation_area'
    bl_label = 'Finish Area Edit'
    bl_description = 'Keep the edits in the scene and return the area to the lightweight overlay'
    bl_options = {'UNDO'}
    discard: bpy.props.BoolProperty(default=False, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and bool(draft_for(context.scene).active)

    def invoke(self, context, event):
        if self.discard:
            return context.window_manager.invoke_confirm(self, event, title='Discard Area Edit?',
                message='This area will return to the version saved in the scenario tag.', confirm_text='Discard Area Edit')
        return self.execute(context)

    def execute(self, context):
        draft = draft_for(context.scene)
        try:
            if self.discard:
                changes = json.loads(draft.changes)
                previous = changes.pop(draft.active, {})
                retained = {k: v for k, v in previous.items() if k in {'create', 'name'}}
                if retained:
                    changes[draft.active] = retained
            else:
                changes = collect_changes(context, draft)
            draft.changes = encode(changes)
            remove_editor(context.scene, draft)
        except (ValueError, RuntimeError, AttributeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_ToggleAIGiantsZone(bpy.types.Operator):
    bl_idname = 'nwo.toggle_ai_giants_zone'
    bl_label = 'Giants Zone'
    bl_description = 'Toggle the Giants Zone flag for the selected Reach AI zone'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        from . import objectives, workspaces
        _, zone, _ = selection(context)
        return (context.mode == 'OBJECT' and workspaces.mode(context.workspace) == 'AI' and zone is not None
                and not objectives._catalog.has_separate_ai_tags)

    def execute(self, context):
        from . import objectives
        _, zone, _ = selection(context)
        index = zone.native_index
        original = objectives._catalog.zones[index].giants if index < len(objectives._catalog.zones) else False
        draft = draft_for(context.scene)
        changes = json.loads(draft.changes)
        key = str(index)
        change = changes.setdefault(key, {})
        if tags.ZONE_FLAG in change:
            del change[tags.ZONE_FLAG]
        else:
            change[tags.ZONE_FLAG] = not original
        if not change:
            changes.pop(key)
        draft.changes = encode(changes)
        return {'FINISHED'}


def ground_changed(point, context):
    from . import objectives
    objectives.active_points_changed()
    from ..game_view_sapien_navigation import changed
    changed(point, context)


class NWO_AINavigationPoint(bpy.types.PropertyGroup):
    __annotations__ = {
        prop_name(name): bpy.props.BoolProperty(name=name.replace('_', ' ').title(),
                                                update=ground_changed)
        for name in (*tags.POINT_FLAGS, *tags.POSTURES)
    }


def generation_properties(update):
    presets = [(str(i), name, '') for i, name in enumerate(tags.GENERATION_PRESETS)]
    presets.append(('KEEP', 'Stored Preset', 'Keep the value read from the scenario'))
    fields = {'generation_preset': bpy.props.EnumProperty(name='Preset', items=presets, update=update,
              description='Reach preset saved with this area. Apply Preset loads its values into the settings below')}
    for name in tags.GENERATION_ANGLES:
        fields[generation_prop(name)] = bpy.props.FloatProperty(name=name.title(), subtype='ANGLE', update=update)
    for name in tags.GENERATION_DISTANCES:
        label = {'spacing': 'Grid Spacing', 'min cover length': 'Minimum Cover Length'}.get(name, name.title())
        description = {
            'airborne spacing': 'Vertical spacing between airborne layers in Halo world units',
            'cover spacing': 'Stored with the area. Reach generates cover samples from the ends of navigation edges',
        }.get(name, 'Halo world units')
        fields[generation_prop(name)] = bpy.props.FloatProperty(name=label, soft_min=0, precision=3,
            default=tags.GENERATION_DEFAULTS[name], description=description, update=update)
    for name in tags.GENERATION_FLAGS:
        label = name.capitalize() if "'" in name else name.title()
        description = {
            'continue casting': 'Sample walkable surfaces at multiple heights in each grid column',
            'exclude cover': 'Skip cover samples along compiled navigation edges in Sapien Live View',
        }.get(name, '')
        fields[generation_prop(name)] = bpy.props.BoolProperty(name=label, description=description, update=update)
    return fields


class NWO_AINavigationDraft(bpy.types.PropertyGroup):
    from ..game_view_sapien_navigation import changed
    source: bpy.props.StringProperty()
    tags_root: bpy.props.StringProperty()
    revision: bpy.props.StringProperty(update=changed)
    active: bpy.props.StringProperty()
    selection: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty()
    changes: bpy.props.StringProperty(default='{}', update=changed)
    removed: bpy.props.StringProperty(default='[]', update=changed)
    rebuild_targets: bpy.props.StringProperty(default='[]')
    rebuild_areas: bpy.props.StringProperty(default='{}')
    rebuild_shapes: bpy.props.StringProperty(default='{}')
    collection: bpy.props.PointerProperty(type=bpy.types.Collection)
    scale: bpy.props.StringProperty()
    forward: bpy.props.StringProperty()
    vehicle_area: bpy.props.BoolProperty(name='Vehicle Area', update=changed)
    turret_deployment_area: bpy.props.BoolProperty(name='Turret Deployment Area', update=changed)
    extrusion: bpy.props.FloatProperty(name='Extrusion', soft_min=0, precision=4, description='Height above the area in Halo world units', update=changed)
    sink: bpy.props.FloatProperty(name='Sink', soft_min=0, precision=4, description='Depth below the area in Halo world units', update=changed)
    show_generation: bpy.props.BoolProperty(name='Generation Properties', update=expand_generation)
    generation_error: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    __annotations__.update(generation_properties(changed))


class NWO_OT_ApplyAIGenerationPreset(bpy.types.Operator):
    bl_idname = 'nwo.apply_ai_generation_preset'
    bl_label = 'Apply Preset'
    bl_description = 'Apply the selected Reach preset’s spacing and flags to this area'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        draft = active_editor(context)
        return bool(draft and draft.generation_preset != 'KEEP' and 'generation' in display_data(draft.baseline))

    def execute(self, context):
        draft = active_editor(context)
        settings, vehicle = tags.generation_preset(int(draft.generation_preset))
        set_generation(draft, settings)
        draft.vehicle_area = vehicle
        draft.turret_deployment_area = False
        return {'FINISHED'}


def draw_generation(layout, draft, active):
    box = layout.box()
    box.prop(draft, 'show_generation', emboss=False, icon='TRIA_DOWN' if draft.show_generation else 'TRIA_RIGHT')
    if not draft.show_generation:
        return
    if 'generation' not in active:
        if draft.generation_error:
            box.label(text=draft.generation_error, icon='ERROR')
        return
    row = box.row(align=True)
    row.prop(draft, 'generation_preset')
    row.operator('nwo.apply_ai_generation_preset', icon='CHECKMARK')
    for name in ('spacing', *tags.GENERATION_ANGLES, 'too close distance'):
        box.prop(draft, generation_prop(name))
    for name in ('ignore existing', 'generate radial', "don't stagger", 'continue casting'):
        box.prop(draft, generation_prop(name))
    cover = box.column(align=True)
    cover.label(text='Cover')
    for name in ('exclude cover', 'min cover length', 'cover spacing', 'cover offset distance'):
        cover.prop(draft, generation_prop(name))
    air = box.column(align=True)
    air.label(text='Airborne')
    for name in ('airborne', 'airborne spacing', 'airborne stagger'):
        air.prop(draft, generation_prop(name))


class NWO_OT_RetryAINavigationSync(bpy.types.Operator):
    bl_idname = 'nwo.retry_ai_navigation_sync'
    bl_label = 'Retry AI Navigation Sync'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        from .ai_authoring import live_controller
        controller = live_controller(context)
        result = controller.readiness.features.get('navigation') if controller else None
        return bool(result and result.phase in {Phase.PENDING, Phase.CONFLICT} and controller.future is None)

    def execute(self, context):
        from .ai_authoring import live_controller
        live_controller(context).navigation.restore()
        return {'FINISHED'}


def draw(layout, context, catalog):
    from . import navigation_outline
    _, zone, area = selection(context)
    if catalog.has_separate_ai_tags:
        layout.label(text='Separate AI tags · reference only', icon='LOCKED')
        return
    draft = draft_for(context.scene)
    from .. import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    if controller is not None:
        message = controller.navigation.error or (controller.status if controller.failed else '')
        if message:
            from textwrap import wrap
            notice = layout.box()
            notice.alert = True
            for line in wrap(message, 44): notice.label(text=line)
            if NWO_OT_RetryAINavigationSync.poll(context):
                layout.operator('nwo.retry_ai_navigation_sync', icon='FILE_REFRESH')
        elif 'navigation structure' in controller.status:
            layout.label(text='AI reset · Place a squad to test again', icon='INFO')
    from . import navigation_authoring
    navigation_authoring.draw(layout, context)
    changes = display_data(draft.changes)
    if zone is not None:
        index = zone.native_index
        enabled = changes.get(str(index), {}).get(tags.ZONE_FLAG, catalog.zones[index].giants if index < len(catalog.zones) else False)
        box = layout.box()
        box.label(text='Zone Settings', icon='GROUP')
        box.operator('nwo.toggle_ai_giants_zone', icon='CHECKBOX_HLT' if enabled else 'CHECKBOX_DEHLT')
    if area is not None and draft.active != f'{area.zone}:{area.area}':
        layout.operator('nwo.edit_ai_navigation_area', icon='EDITMODE_HLT')
    if draft.active:
        active = display_data(draft.baseline)
        box = layout.box()
        name = changes.get(draft.active, {}).get('name', active['name'])
        box.label(text=f'Editing {name}', icon='EDITMODE_HLT')
        for name in (*tags.AREA_FLAGS, *tags.AREA_VALUES):
            box.prop(draft, prop_name(name))
        draw_generation(box, draft, active)
        if active['outline'] and draft.collection and navigation_outline.preview(draft.collection) is None:
            box.label(text='Edit the closed curve in Edit Mode.')
            box.label(text='Subdivide or delete vertices · 3–32 points.')
        navigation_outline.draw(box, context, draft)
        if any(FRAME in ob.parent and ob.hide_get() for ob in draft.collection.objects if ob.parent):
            box.label(text='Attached geometry needs its anchor in Sapien Live View.', icon='LINKED')
        row = box.row(align=True)
        row.operator('nwo.finish_ai_navigation_area', icon='CHECKMARK')
        row.operator('nwo.finish_ai_navigation_area', text='', icon='X').discard = True
        from . import navigation_frames, script_point_frames
        placement = box.row(align=True)
        placement.operator_context = 'INVOKE_DEFAULT'
        connected = navigation_frames.controller(context, draft) is not None
        pick = placement.row(align=True)
        pick.enabled = connected or can_place_on_world(draft)
        pick.operator('nwo.place_ai_navigation_point', icon='ADD')
        cursor = placement.row(align=True)
        parent = cursor_anchor(context, draft)
        cursor.enabled = connected or script_point_frames.offline(context) and (parent is not None or can_place_on_world(draft, allow_mixed=True))
        label = 'At Cursor on Node' if parent and not connected else 'At Cursor'
        cursor.operator('nwo.place_ai_navigation_point', text=label, icon='PIVOT_CURSOR').from_cursor = True
        deletion = box.row(align=True)
        deletion.operator('nwo.delete_ai_navigation_points', icon='TRASH')
        deletion.operator_menu_enum('nwo.clear_ai_navigation_points', 'kind', text='', icon='DOWNARROW_HLT')
        label = 'Generate Firing Points'
        if 'generation' in active:
            label = 'Generate Airborne Firing Points' if draft.generation_airborne else 'Generate Ground Firing Points'
        box.operator('nwo.generate_ai_firing_points', text=label, icon='PARTICLES')
        navigation_frames.draw(box, context)
        ob = context.active_object
        if ob and ob.type == 'EMPTY' and draft.collection and ob.name in draft.collection.objects and is_firing_point(ob.get(ROW)):
            point = layout.box()
            point.label(text=ob.name, icon='EMPTY_AXIS')
            if ob.rotation_mode == 'XYZ':
                point.prop(ob, 'rotation_euler', index=2, text='Heading (Z)')
            point.label(text='The +X arrow points forward.')
            if ob.parent and FRAME in ob.parent:
                point.label(text=f'Reference Frame {ob.parent[FRAME]}', icon='LINKED')
                if ob.nwo_navigation_point.ground_point and all(ob.lock_location):
                    point.label(text='Moving points need their anchor and compiled navigation.', icon='LOCKED')
            for title, names in (('Cover', tags.POINT_FLAGS), ('Posture', tags.POSTURES)):
                point.label(text=title)
                grid = point.grid_flow(columns=2, align=True)
                for name in names:
                    if name == 'ground point' and ob.parent and FRAME in ob.parent:
                        row = grid.row()
                        row.enabled = False
                        row.prop(ob.nwo_navigation_point, prop_name(name))
                    else:
                        grid.prop(ob.nwo_navigation_point, prop_name(name))
            point.operator_menu_enum('nwo.copy_firing_point_settings', 'settings', text='Copy to Selected', icon='COPYDOWN')
    elif not area:
        layout.label(text='Choose an area to edit its outline and firing points.')
    if changes:
        layout.label(text=f'Staged navigation edits: {len(changes)}', icon='DOT')


classes = (NWO_AINavigationPoint, NWO_AINavigationDraft, NWO_OT_EditAINavigationArea,
           NWO_OT_FinishAINavigationArea, NWO_OT_ToggleAIGiantsZone, NWO_OT_ApplyAIGenerationPreset,
           NWO_OT_PlaceAINavigationPoint, NWO_OT_CopyFiringPointSettings, NWO_OT_DeleteAINavigationPoints, NWO_OT_ClearAINavigationPoints,
           NWO_OT_RetryAINavigationSync)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_navigation_draft = bpy.props.PointerProperty(type=NWO_AINavigationDraft)
    bpy.types.Object.nwo_navigation_point = bpy.props.PointerProperty(type=NWO_AINavigationPoint)
    from . import navigation_authoring, navigation_outline
    navigation_authoring.register()
    navigation_outline.register()
    from .navigation_frames import NWO_OT_AINavigationFrame, restore_loaded_frames
    bpy.utils.register_class(NWO_OT_AINavigationFrame)
    bpy.app.handlers.load_post.append(restore_loaded_frames)


def unregister():
    from . import navigation_outline
    navigation_outline.unregister()
    from .navigation_frames import NWO_OT_AINavigationFrame, restore_loaded_frames
    bpy.app.handlers.load_post.remove(restore_loaded_frames)
    bpy.utils.unregister_class(NWO_OT_AINavigationFrame)
    from . import navigation_authoring
    navigation_authoring.unregister()
    del bpy.types.Object.nwo_navigation_point
    del bpy.types.Scene.nwo_navigation_draft
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
