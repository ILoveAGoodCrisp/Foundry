"""Blender quads and two-endpoint lines for Reach jump and climb hints."""
from dataclasses import asdict
from collections import defaultdict, deque
from functools import lru_cache
from pathlib import Path
from uuid import uuid4, uuid5, NAMESPACE_URL

import bmesh
import bpy
from mathutils import Vector

from ...coordinate_system import CoordinateSystem, axis_rotation
from ...game.sapien_edit_status import Phase
from ...tags import scenario_jump_hints as tags
from ...tags.scenario_navigation import NEW_POINT, vector
from ...tags.scenario_objective_edits import encode
from . import navigation_edit, objective_overlay, trigger_volumes, workspaces
from ..game_view_sapien_jump_hints import changed


COLLECTION = 'foundry_ai_jump_hints'
ROW = 'foundry_jump_hint_row'
QUAD = (0, 1, 3, 2)
QUAD_EDGES = {frozenset(pair) for pair in zip(QUAD, (*QUAD[1:], QUAD[0]))}
_overlay = objective_overlay.Overlay()
# Disk saves are not undone by Blender. Retain only baselines written by this
# editor, so an undo across Save can be rebased without accepting outside edits.
_saved = {}
_rebased = {}


def draft_for(scene):
    return getattr(scene, 'nwo_jump_hint_draft', None)


def controls():
    return tags.options('jump_flags')


def selected(context, draft):
    ob = context.active_object
    return ob if ob and draft.collection and ob.name in draft.collection.objects and ob.get(ROW) is not None else None


@lru_cache(maxsize=8)
def bsp_choices(names):
    return tuple((str(i), f'{i} · {name}', '', i) for i, name in enumerate(names))


def bsp_items(self, context):
    draft = draft_for(context.scene) if context and context.scene else None
    return bsp_choices(tuple(navigation_edit.display_data(draft.bsps))) if draft else ()


def sample(ob, coordinates, before):
    if (ob.type != 'MESH' or ob.library or ob.override_library or ob.data.users != 1 or ob.data.shape_keys
            or ob.parent or ob.constraints or ob.modifiers or ob.animation_data or len(ob.users_collection) != 1):
        raise ValueError(f'{ob.name}: use a local, unparented hint mesh.')
    if ob.mode == 'EDIT':
        ob.update_from_editmode()
    mesh = ob.data
    props = ob.nwo_jump_hint
    if props.kind == 'CLIMB':
        if len(mesh.vertices) != 2 or len(mesh.edges) != 1 or len(mesh.polygons):
            raise ValueError(f'{ob.name}: keep two vertices joined by one edge.')
    elif (len(mesh.vertices) != 4 or len(mesh.edges) != 4 or len(mesh.polygons) != 1
            or {frozenset(edge.vertices) for edge in mesh.edges} != QUAD_EDGES):
        raise ValueError(f'{ob.name}: keep the four vertices and single quad face.')
    rotation = axis_rotation(coordinates.to_halo_rotation).to_3x3()
    points = []
    for vertex in mesh.vertices:
        point = tuple(vector((rotation @ (ob.matrix_world @ vertex.co)) * coordinates.to_world_scale))
        if before is not None and navigation_edit.same_position(point, before.points[vertex.index]):
            point = before.points[vertex.index]
        points.append(point)
    climb = props.kind == 'CLIMB'
    return tags.Hint(tuple(points), (int(props.takeoff), int(props.landing)), props.hoist_height if climb else props.height,
                     props.bidirectional, () if climb else tuple(name for name in controls() if getattr(props, navigation_edit.prop_name(name))),
                     props.kind)


def baseline(draft):
    return {key: tags.Hint(tuple(map(tuple, row['points'])), tuple(row['bsps']), row['height'],
                           row['bidirectional'], tuple(row['controls']), row.get('kind', 'JUMP'))
            for key, row in navigation_edit.display_data(draft.baseline).items()}


def collect(context, draft):
    if draft.collection is None:
        return None
    if draft.collection.users != 2 or context.scene.library or context.scene.override_library:
        raise ValueError('Use a local scene with its own navigation hint collection.')
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    if (coordinates.scale, coordinates.forward) != (draft.scale, draft.forward):
        raise ValueError('Restore the scene units and forward axis used to load the navigation hints.')
    context.view_layer.update()
    before = baseline(draft)
    removed = tuple(navigation_edit.display_data(draft.removed))
    seen, changed = set(), {}
    for ob in draft.collection.objects:
        key = ob.get(ROW)
        if key is None:
            continue
        if not isinstance(key, str) or key in seen or key in removed or (key not in before and not NEW_POINT(key)):
            raise ValueError('Use Add Hint or Delete Selected Hints to change the hint rows.')
        seen.add(key)
        item = sample(ob, coordinates, before.get(key))
        if item != before.get(key):
            changed[key] = item
    removed = tuple(sorted(set(removed) | (set(before)-seen)))
    return tags.Edit(draft.revision, changed, removed) if changed or removed else None


def edit_for(context, path, root):
    draft = draft_for(context.scene)
    if not draft or draft.source != str(path) or draft.tags_root != str(root): return None
    edit = collect(context, draft)
    latest = _saved.get(draft.source)
    _rebased.pop(draft.source, None)
    if not latest or latest.catalog.revision == draft.revision: return edit
    desired = baseline(draft)
    if edit:
        for key in edit.removed: desired.pop(key, None)
        desired.update(edit.changed)
    if list(desired.values()) == list(latest.catalog.hints.values()): return None
    # A disk save is not part of Blender undo. Reuse unchanged rows by value
    # when rebasing, instead of deleting/recreating every shipped hint. Some
    # legacy jump quads cannot pass validation as newly authored geometry.
    existing = defaultdict(deque)
    for key, hint in latest.catalog.hints.items(): existing[hint].append(key)
    aliases = {key: existing[hint].popleft() if existing[hint] else 'new:'+uuid5(NAMESPACE_URL, draft.revision+':'+key).hex
               for key, hint in desired.items()}
    changed = {aliases[key]: hint for key, hint in desired.items() if NEW_POINT(aliases[key])}
    removed = tuple(key for key in latest.catalog.hints if key not in aliases.values())
    if not changed and not removed: return None
    _rebased[draft.source] = aliases
    return tags.Edit(latest.catalog.revision, changed, removed)


def prepared_for_save(scene, prepared):
    draft = draft_for(scene)
    latest = _saved.get(draft.source)
    if latest and latest.catalog.revision != draft.revision and latest.graph_revision:
        return latest.graph_revision, prepared[1]
    return prepared


def protects(context, path, root, reload=False):
    draft = draft_for(context.scene)
    if not draft or not draft.collection or (not reload and draft.source == str(path) and draft.tags_root == str(root)):
        return False
    try:
        return bool(collect(context, draft))
    except (ValueError, RuntimeError):
        return True


def needs_rebuild(scene, source):
    draft = draft_for(scene)
    return draft is not None and str(source) in navigation_edit.display_data(draft.rebuild_targets)


def set_rebuild_needed(scene, source, needed):
    draft = draft_for(scene)
    if draft is not None:
        targets = set(navigation_edit.display_data(draft.rebuild_targets))
        if needed:
            targets.add(str(source))
        else:
            targets.discard(str(source))
        draft.rebuild_targets = encode(sorted(targets))


def set_catalog(draft, catalog):
    draft.revision = catalog.revision
    draft.baseline = encode({key: asdict(hint) for key, hint in catalog.hints.items()})
    draft.bsps = encode(catalog.bsps)
    draft.skipped = catalog.skipped
    draft.removed = '[]'


def accept_saved(scene, saved):
    if saved is None:
        return lambda: None
    draft = draft_for(scene)
    old_saved = _saved.get(draft.source)
    _saved[draft.source] = saved
    aliases = _rebased.pop(draft.source, {})
    previous = draft.revision, draft.baseline, draft.removed, draft.rebuild_targets, draft.skipped
    bindings = []
    for ob in draft.collection.objects:
        key = ob.get(ROW)
        native_key = aliases.get(key, key)
        if native_key in saved.indices and saved.indices[native_key] != key:
            bindings.append((ob, key, ob.name))
            ob[ROW] = saved.indices[native_key]
            ob.name = tags.label(ob[ROW], saved.catalog.hints[ob[ROW]])
    set_catalog(draft, saved.catalog)
    set_rebuild_needed(scene, draft.source, not saved.connections)

    def rollback():
        if old_saved is None: _saved.pop(draft.source, None)
        else: _saved[draft.source] = old_saved
        draft.revision, draft.baseline, draft.removed, draft.rebuild_targets, draft.skipped = previous
        for ob, key, name in bindings:
            ob[ROW], ob.name = key, name

    return rollback


def remove_object(ob):
    mesh = ob.data
    bpy.data.objects.remove(ob, do_unlink=True)
    if isinstance(mesh, bpy.types.Mesh) and not mesh.users:
        bpy.data.meshes.remove(mesh)


def clear_editor(scene, draft):
    collection = draft.collection
    draft.collection = None
    if collection and collection.name in scene.collection.children:
        scene.collection.children.unlink(collection)
        if not collection.users:
            for ob in tuple(collection.objects):
                if ob.get(ROW) is not None and ob.users == 1:
                    remove_object(ob)
                elif ob.users == 1:
                    scene.collection.objects.link(ob)
            for child in tuple(collection.children):
                if child.users == 1:
                    scene.collection.children.link(child)
            bpy.data.collections.remove(collection)
    draft.source = draft.tags_root = draft.revision = ''
    draft.baseline, draft.removed = '{}', '[]'
    _overlay.clear()


def reset(context, path, root, reload=False):
    draft = draft_for(context.scene)
    if draft and draft.collection and (reload or draft.source != str(path) or draft.tags_root != str(root)):
        if context.mode != 'OBJECT':
            raise ValueError('Exit Edit Mode before reloading navigation hints.')
        clear_editor(context.scene, draft)


def mesh_object(draft, key, points, hint):
    name = tags.label(key, hint)
    origin = sum(points, Vector()) / len(points)
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata([point - origin for point in points], [(0, 1)] if hint.kind == 'CLIMB' else [], [] if hint.kind == 'CLIMB' else [QUAD])
    mesh.update()
    ob = bpy.data.objects.new(name, mesh)
    draft.collection.objects.link(ob)
    ob[ROW] = key
    ob.location = origin
    ob.display_type = 'WIRE'
    ob.hide_render = True
    ob.nwo.export_this = False
    props = ob.nwo_jump_hint
    props.takeoff, props.landing = map(str, hint.bsps)
    props.kind = hint.kind
    if hint.kind == 'CLIMB': props.hoist_height = hint.height
    else: props.height = hint.height
    props.bidirectional = hint.bidirectional
    for name in controls():
        setattr(props, navigation_edit.prop_name(name), name in hint.controls)
    return ob


def load(context, path, root):
    catalog = tags.read(path, root)
    _saved.pop(str(path), None)
    _rebased.pop(str(path), None)
    if catalog.restriction:
        raise ValueError(catalog.restriction)
    draft = draft_for(context.scene)
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    if draft.collection:
        clear_editor(context.scene, draft)
    draft.source, draft.tags_root = str(path), str(root)
    draft.scale, draft.forward = coordinates.scale, coordinates.forward
    set_catalog(draft, catalog)
    collection = bpy.data.collections.new('AI Navigation Hints')
    collection[COLLECTION] = True
    context.scene.collection.children.link(collection)
    draft.collection = collection
    for key, hint in catalog.hints.items():
        points = tuple(coordinates.position(point, world_units=True) for point in hint.points)
        mesh_object(draft, key, points, hint)
    context.view_layer.update()
    if len(collection.objects):
        navigation_edit.select_object(context, collection.objects[0])


def direction_vertices(points, both):
    if len(points) == 2:
        start, end = points
        direction = end-start
        side = direction.cross(Vector((0., 0., 1.)))
        if side.length_squared < 1e-10: return (), (), (start, end)
        side.normalize(); side *= direction.length*.08
        tail = end-direction*.2
        return (start-side, start+side), (end-side, end+side), (start, end, end, tail+side, end, tail-side)
    start, end = (points[0] + points[1]) / 2, (points[2] + points[3]) / 2
    direction = end - start
    side = direction.cross(points[1] - points[0]).cross(direction)
    lines = [start, end]
    if side.length_squared > 1e-10:
        width = min(direction.length * .14, (points[1] - points[0]).length * .22)
        side.normalize()
        side *= width
        tail = end - direction * .22
        lines.extend((end, tail + side, end, tail - side))
        if both:
            tail = start + direction * .22
            lines.extend((start, tail + side, start, tail - side))
    return points[:2], points[2:], lines


def draw_overlay(context):
    draft = draft_for(context.scene)
    ob = selected(context, draft) if draft and draft.show_direction else None
    if not ob or ob.type != 'MESH' or not ob.visible_get(viewport=context.space_data):
        return
    if ob.mode == 'EDIT':
        verts = bmesh.from_edit_mesh(ob.data).verts
        if len(verts) != (2 if ob.nwo_jump_hint.kind == 'CLIMB' else 4):
            return
        verts.ensure_lookup_table()
    else:
        verts = ob.data.vertices
        if len(verts) != (2 if ob.nwo_jump_hint.kind == 'CLIMB' else 4):
            return
    points = tuple(ob.matrix_world @ verts[i].co for i in range(len(verts)))
    both = ob.nwo_jump_hint.bidirectional
    key = tuple(tuple(point) for point in points), both
    _overlay.draw_geometry(key, lambda: direction_vertices(points, both), (True, True, True),
                           ((.12, .72, 1., 1.), (.18, 1., .48, 1.), (1., .68, .18, 1.)), (3.5, 3.5, 2.5))


class NWO_JumpHintDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    tags_root: bpy.props.StringProperty()
    revision: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty(default='{}')
    bsps: bpy.props.StringProperty(default='[]')
    removed: bpy.props.StringProperty(default='[]')
    rebuild_targets: bpy.props.StringProperty(default='[]')
    collection: bpy.props.PointerProperty(type=bpy.types.Collection)
    scale: bpy.props.StringProperty()
    forward: bpy.props.StringProperty()
    skipped: bpy.props.IntProperty()
    show_direction: bpy.props.BoolProperty(name='Show Hint Direction', default=True)


class NWO_JumpHint(bpy.types.PropertyGroup):
    __annotations__ = {navigation_edit.prop_name(name): bpy.props.BoolProperty(name=name.title(), update=changed) for name in controls()}
    takeoff: bpy.props.EnumProperty(name='Takeoff BSP', items=bsp_items, update=changed)
    landing: bpy.props.EnumProperty(name='Landing BSP', items=bsp_items, update=changed)
    height: bpy.props.EnumProperty(name='Jump Height', items=tuple((name, name.title() if name != 'NONE' else 'Automatic', '')
        for name in tags.options('global_ai_jump_height_enum')), update=changed)
    bidirectional: bpy.props.BoolProperty(name='Bidirectional', update=changed)
    kind: bpy.props.EnumProperty(items=(('JUMP', 'Jump', ''), ('CLIMB', 'Climb', '')), update=changed)
    hoist_height: bpy.props.EnumProperty(name='Hoist Height',
        description='AI characters must support this hoist class in their movement hints; Automatic uses Reach’s height ranges',
        items=tuple((name, name.title() if name != 'none' else 'Automatic', '')
        for name in tags.options('forced_hoist_height_enum')), update=changed)


class NWO_OT_LoadJumpHints(bpy.types.Operator):
    bl_idname = 'nwo.load_jump_hints'
    bl_label = 'Load Navigation Hints'
    bl_description = 'Load Reach jump quads and climb lines for editing and Save Scenario Tag'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        from . import objectives
        return context.mode == 'OBJECT' and workspaces.mode(context.workspace) == 'AI' and objectives.browser(context) is not None

    def invoke(self, context, event):
        draft = draft_for(context.scene)
        if draft.collection and protects(context, draft.source, draft.tags_root, reload=True):
            return context.window_manager.invoke_confirm(self, event, title='Reload Navigation Hints?',
                message='Reload the saved jump and climb hints and discard their edits.', confirm_text='Reload')
        return self.execute(context)

    def execute(self, context):
        from . import objectives
        try:
            path, root = trigger_volumes.source_path(objectives.browser(context).source)
            load(context, path, root)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_AddJumpHint(bpy.types.Operator):
    bl_idname = 'nwo.add_jump_hint'
    bl_label = 'Add Jump Hint at Cursor'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return (NWO_OT_LoadJumpHints.poll(context) and draft.collection is not None
                and draft.collection.users == 2 and draft.bsps != '[]')

    def execute(self, context):
        draft = draft_for(context.scene)
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        active = selected(context, draft)
        bsp = int(active.nwo_jump_hint.takeoff) if active else 0
        cursor = context.scene.cursor.location
        points = tuple(cursor + coordinates.position((x, y, 0.), world_units=True)
                       for x, y in ((-.5, -.35), (-.5, .35), (.5, -.35), (.5, .35)))
        hint = tags.Hint((), (bsp, bsp), 'NONE', False)
        ob = mesh_object(draft, f'new:{uuid4().hex}', points, hint)
        context.view_layer.update()
        navigation_edit.select_object(context, ob)
        return {'FINISHED'}


class NWO_OT_DeleteJumpHints(bpy.types.Operator):
    bl_idname = 'nwo.delete_jump_hints'
    bl_label = 'Delete Selected Hints'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return (NWO_OT_AddJumpHint.poll(context) and any(ob.get(ROW) is not None
                and ob.name in draft.collection.objects for ob in context.selected_objects))

    def execute(self, context):
        draft = draft_for(context.scene)
        removed = set(navigation_edit.display_data(draft.removed))
        objects = [ob for ob in context.selected_objects if ob.get(ROW) is not None and ob.name in draft.collection.objects]
        if any(len(ob.users_collection) != 1 or ob.library or ob.override_library for ob in objects):
            self.report({'ERROR'}, 'Make the selected navigation hints local before deleting them.')
            return {'CANCELLED'}
        for ob in objects:
            if not NEW_POINT(ob[ROW]):
                removed.add(ob[ROW])
            remove_object(ob)
        draft.removed = encode(sorted(removed))
        return {'FINISHED'}


class NWO_OT_AddClimbHint(bpy.types.Operator):
    bl_idname = 'nwo.add_climb_hint'
    bl_label = 'Add Climb Hint at Cursor'
    bl_description = 'Create a line from a lower start to an upper landing; Reach AI traversal is experimental'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return NWO_OT_AddJumpHint.poll(context)

    def execute(self, context):
        draft = draft_for(context.scene)
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        active = selected(context, draft)
        bsp = int(active.nwo_jump_hint.takeoff) if active else 0
        points = tuple(context.scene.cursor.location + coordinates.position(point, world_units=True)
                       for point in ((0., 0., 0.), (.6, 0., .6)))
        ob = mesh_object(draft, f'new:{uuid4().hex}', points, tags.Hint((), (bsp, bsp), 'none', False, (), 'CLIMB'))
        context.view_layer.update()
        navigation_edit.select_object(context, ob)
        return {'FINISHED'}


def retryable(context, feature):
    from .ai_authoring import live_controller
    controller = live_controller(context)
    if controller is None or controller.authoring_busy:
        return None
    result = controller.readiness.features.get(feature)
    return controller if result and result.phase in {Phase.PENDING, Phase.CONFLICT} else None


class NWO_OT_RetryHintSync(bpy.types.Operator):
    bl_idname = 'nwo.retry_hint_sync'
    bl_label = 'Retry Hint Sync'
    bl_description = 'Apply the current Blender hint draft to Sapien again'
    bl_options = {'INTERNAL'}
    feature: bpy.props.EnumProperty(items=(('jumps','Jump and Climb Hints',''),('air_hints','Flying AI Hints','')),
                                    options={'HIDDEN','SKIP_SAVE'})

    def execute(self, context):
        controller = retryable(context,self.feature)
        if controller is None:
            return {'CANCELLED'}
        getattr(controller,self.feature).restore()
        return {'FINISHED'}


def draw(layout, context):
    draft = draft_for(context.scene)
    row = layout.row()
    row.operator_context = 'INVOKE_DEFAULT'
    row.operator('nwo.load_jump_hints', text='Reload Hints' if draft.collection else 'Load Jump & Climb Hints', icon='FILE_REFRESH')
    if not draft.collection:
        return
    row = layout.row(align=True)
    row.operator('nwo.add_jump_hint', text='Jump', icon='ADD')
    row.operator('nwo.add_climb_hint', text='Climb', icon='ADD')
    row.operator('nwo.delete_jump_hints', text='', icon='TRASH')
    if retryable(context,'jumps'):
        layout.operator('nwo.retry_hint_sync', icon='FILE_REFRESH').feature = 'jumps'
    layout.prop(draft, 'show_direction')
    if draft.skipped:
        layout.label(text=f'{draft.skipped} attached or unresolved hints', icon='INFO')
    if needs_rebuild(context.scene, draft.source):
        layout.label(text='Saved hints need a navigation rebuild', icon='INFO')
    ob = selected(context, draft)
    if ob is None:
        return
    climb = ob.nwo_jump_hint.kind == 'CLIMB'
    layout.label(text=ob.name, icon='EDGESEL' if climb else 'MESH_PLANE')
    if context.mode == 'OBJECT':
        layout.operator('object.editmode_toggle', text='Edit Endpoints' if climb else 'Edit Quad', icon='EDITMODE_HLT')
    layout.prop(ob.nwo_jump_hint, 'takeoff', text='Start BSP' if climb else 'Takeoff BSP')
    layout.prop(ob.nwo_jump_hint, 'landing', text='End BSP' if climb else 'Landing BSP')
    if climb:
        layout.prop(ob.nwo_jump_hint, 'hoist_height')
        layout.label(text='Blue: start · Green: upper landing')
        layout.label(text='Reach traversal is unverified', icon='INFO')
        return
    for name in ('height', 'bidirectional'): layout.prop(ob.nwo_jump_hint, name)
    grid = layout.grid_flow(columns=2, align=True)
    for name in controls():
        grid.prop(ob.nwo_jump_hint, navigation_edit.prop_name(name))


classes = (NWO_JumpHintDraft, NWO_JumpHint, NWO_OT_LoadJumpHints, NWO_OT_AddJumpHint, NWO_OT_AddClimbHint,
           NWO_OT_DeleteJumpHints, NWO_OT_RetryHintSync)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_jump_hint_draft = bpy.props.PointerProperty(type=NWO_JumpHintDraft)
    bpy.types.Object.nwo_jump_hint = bpy.props.PointerProperty(type=NWO_JumpHint)


def unregister():
    del bpy.types.Object.nwo_jump_hint
    del bpy.types.Scene.nwo_jump_hint_draft
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    _overlay.clear()
