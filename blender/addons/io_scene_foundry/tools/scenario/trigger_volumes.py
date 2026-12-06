"""Blender editors for world-space and attached Reach trigger volumes."""
from pathlib import Path
import json
from uuid import uuid4
from dataclasses import replace
from functools import lru_cache

import bpy
from mathutils import Matrix, Vector

from ... import utils
from ...coordinate_system import CoordinateSystem, axis_rotation
from ...game.remote_quick import scenario_tag
from ...game.sapien_edit_status import Phase
from ...tags import scenario_volumes as tags
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from ...tags.scenario_volume_templates import Template
from ...tags.scenario_markers import editor_folder_table, folder_chain, folder_options
from . import sectors, sector_preview, trigger_anchors

LEDGER = 'foundry_trigger_draft'
LEDGERS = 'foundry_trigger_drafts'
_saved = {}
_legacy_folders = {}


def changed(self=None, context=None):
    from ..game_view_sapien_triggers import changed as notify
    notify(self, context)


def ledger(scene, path):
    draft = json.loads(scene.get(LEDGERS, '{}')).get(str(path).casefold(), {})
    for collection in scene.collection.children_recursive:
        if collection.get('foundry_trigger_source', '').casefold() == str(path).casefold():
            return collection, draft or json.loads(collection.get(LEDGER, '{}'))
    return None, draft


def store_ledger(scene, path, draft):
    drafts = json.loads(scene.get(LEDGERS, '{}'))
    drafts[str(path).casefold()] = draft
    scene[LEDGERS] = json.dumps(drafts, sort_keys=True)


def saved_ledger(scene, path):
    collection, draft = ledger(scene, path)
    return collection, _saved.get((scene.session_uid, str(path)), draft)


def track(scene, path, baseline, objects):
    collection, draft = ledger(scene, path)
    if not draft: draft = dict(revision=baseline, entries={})
    for ob in objects:
        props = ob.nwo_trigger_box
        if not props.identity:
            props.identity = f'{baseline}:v:{props.index}' if props.index >= 0 else 'new:'+uuid4().hex
        if not props.restriction: draft['entries'][props.identity] = props.index
    store_ledger(scene, path, draft)
    changed()


def deleted(scene, path):
    _, draft = saved_ledger(scene, path)
    present = {ob.nwo_trigger_box.identity for ob in volume_objects(scene, path)}
    return tuple(i for k, i in draft.get('entries', {}).items() if i >= 0 and k not in present)


def accept_saved(scene, path, objects, indices, revision):
    collection, draft = ledger(scene, path)
    if not draft: return lambda: None
    previous = draft
    key = scene.session_uid, str(path)
    prior_saved = _saved.get(key)
    draft = dict(revision=revision, entries={ob.nwo_trigger_box.identity: i for ob, i in zip(objects, indices)})
    store_ledger(scene, path, draft)
    _saved[key] = draft
    changed()
    def restore():
        store_ledger(scene, path, previous)
        if prior_saved is None:_saved.pop(key, None)
        else:_saved[key] = prior_saved
        changed()
    return restore


def live_edit(context, path, objects=None, graph=None):
    """Rebase undo states against the last disk save without losing identities."""
    from ...game.sapien_triggers import Edit
    _, original = ledger(context.scene, path)
    saved = _saved.get((context.scene.session_uid, str(path)))
    draft = saved or original
    if not draft:return None
    if objects is None:objects = [o for o in volume_objects(context.scene, path) if not o.nwo_trigger_box.restriction]
    if not saved:check_baseline(objects, draft['revision'])
    entries = dict(draft['entries'])
    pairs = []
    seen = set()
    for ob in objects:
        props = ob.nwo_trigger_box
        if not props.identity or props.identity in seen:
            raise ValueError('Two Blender objects share a trigger identity. Remove the extra copy and use Duplicate Trigger Volume.')
        seen.add(props.identity)
        entries.setdefault(props.identity, -1)
        from .zone_sets import transition_name
        shape = sample_volume(ob, convention(), graph)
        pairs.append((props.identity, replace(shape, index=entries[props.identity],
            folder=trigger_folder(context.scene, props),
            name=transition_name(context, path, shape.name, uid=props.zone_set_uid))))
    return Edit(draft['revision'], tuple(sorted(entries.items())), tuple(pairs))


def same_authored_volumes(first, second):
    """Compare desired volumes by identity across historical disk row layouts."""
    def volumes(edit):
        return {key: replace(shape, index=-1) for key, shape in edit.volumes}
    return first is not None and second is not None and volumes(first) == volumes(second)


@lru_cache(maxsize=16)
def zone_items(text):
    return [('NONE', 'Choose a zone set', '', 0)] + [(str(i), name, '', i+1) for i, name in enumerate(json.loads(text))]


def zone_choices(props, context=None):
    from .zone_sets import draft_for
    scene = context.scene if context else bpy.context.scene
    draft = draft_for(scene)
    if draft and draft.baseline and Path(draft.source) == Path(props.source):
        return zone_items(json.dumps([row.name for row in draft.sets]))
    collection, _ = ledger(scene, props.source)
    return zone_items(collection.get('foundry_trigger_zones', '[]') if collection else '[]')


def name_changed(props, context):
    from .zone_sets import draft_for
    draft = draft_for(context.scene) if context and context.scene else None
    zone = tags.behaviour.parse(props.tag_name).zone.casefold()
    props.zone_set_uid = next((row.uid for row in draft.sets if row.name.casefold() == zone), '') if (
        zone and draft and draft.baseline and Path(draft.source) == Path(props.source)) else ''
    changed(props, context)


def selected_zone(props):
    from .zone_sets import transition_name
    name = transition_name(bpy.context, props.source, props.tag_name, uid=props.zone_set_uid)
    current = tags.behaviour.parse(name).zone
    choices = zone_choices(props)[1:]
    # A newly selected transition stays pending until its target is chosen;
    # do not stream an arbitrary zone while the user is still editing it.
    return next((item[1] for item in choices if item[1].casefold() == current.casefold()), '')


def get_behaviour(props):return tags.behaviour.KINDS.index(tags.behaviour.parse(props.tag_name).kind)


def set_behaviour(props, index):
    current = tags.behaviour.parse(props.tag_name)
    kind = tags.behaviour.KINDS[index]
    if kind == current.kind:return
    if kind != 'OTHER':props.tag_name = tags.behaviour.compose(props.tag_name, kind, selected_zone(props), current.teleport)


def get_zone(props):
    zone = selected_zone(props).casefold()
    return next((item[3] for item in zone_choices(props)[1:] if item[1].casefold() == zone), 0)


def set_zone(props, index):
    current = tags.behaviour.parse(props.tag_name)
    choices = zone_choices(props)
    if current.kind in ('PREPARE', 'COMMIT'):
        props.tag_name = tags.behaviour.compose(props.tag_name, current.kind, choices[index][1] if index else '', current.teleport)


def set_teleport(props, enabled):
    current = tags.behaviour.parse(props.tag_name)
    if current.kind in ('PREPARE', 'COMMIT'):
        props.tag_name = tags.behaviour.compose(props.tag_name, current.kind, selected_zone(props) or current.zone, enabled)


def source_path(source):
    root = Path(utils.get_tags_path()).resolve()
    if utils.get_game() != 'reach':
        raise ValueError('Scenario authoring is available for Reach scenarios')
    return (root / scenario_tag(root, source)).resolve(), root


def volume_objects(scene, path):
    source = str(path).casefold()
    return [ob for ob in scene.objects if ob.nwo_trigger_box.source.casefold() == source]


def trigger_folder(scene, props):
    if props.editor_folder:
        return tags.templates.decode_folder(props.editor_folder)
    return _legacy_folders.get((scene.session_uid, props.source, props.identity))


def volume_collection(scene, path):
    for collection in scene.collection.children_recursive:
        if collection.get('foundry_trigger_source', '').casefold() == str(path).casefold():
            return collection
    collection = bpy.data.collections.new(f'Trigger Volumes — {path.stem}')
    collection['foundry_trigger_source'] = str(path)
    scene.collection.children.link(collection)
    return collection


def convention():
    return CoordinateSystem.from_scene(utils.get_scene_props())


def box_matrix(box, coordinates):
    tags.validate(box)
    forward, up = Vector(box.forward), Vector(box.up)
    # Native axes contain small float normalization errors. Keep those out of
    # Blender scale, so importing and saving a large box is a no-op.
    basis = Matrix((forward, up.cross(forward), up)).transposed().normalized()
    centre = Vector(box.position) + basis @ (Vector(box.extents) * .5)
    dimensions = [coordinates.distance(value, world_units=True) for value in box.extents]
    rotation = axis_rotation(coordinates.from_halo_rotation) @ basis.to_4x4()
    return Matrix.Translation(coordinates.position(centre, world_units=True)) @ rotation @ Matrix.Diagonal((*dimensions, 1))


def sample_box(ob, coordinates, graph=None, *, matrix=None, anchor=None):
    if ob.type != 'EMPTY' or ob.empty_display_type != 'CUBE':
        raise ValueError(f'{ob.name}: trigger volumes must use cube empties')
    evaluated = ob.evaluated_get(graph) if graph is not None else ob
    if matrix is None:
        matrix = evaluated.matrix_world
    axes = matrix.to_3x3()
    if axes.determinant() <= 0 or min(column.length for column in axes.col) < 1e-8:
        raise ValueError(f'{ob.name}: trigger boxes require positive dimensions and an unmirrored transform')
    basis = axes.normalized()
    if any(abs(basis.col[i].dot(basis.col[j])) > 1e-4 for i, j in ((0, 1), (0, 2), (1, 2))):
        raise ValueError(f'{ob.name}: trigger boxes cannot use sheared transforms')
    to_halo = axis_rotation(coordinates.to_halo_rotation).to_3x3()
    rotation = to_halo @ basis
    extents = Vector([column.length * 2 * evaluated.empty_display_size * coordinates.to_world_scale for column in axes.col])
    centre = (to_halo @ matrix.translation) * coordinates.to_world_scale
    origin = centre - rotation @ (extents * .5)
    props = ob.nwo_trigger_box
    box = tags.TriggerBox(props.index, props.tag_name, tuple(origin), tuple(rotation.col[0]), tuple(rotation.col[2]), tuple(extents), anchor)
    tags.validate(box)
    return box


def sample_volume(ob, coordinates, graph=None):
    anchor = trigger_anchors.anchor_of(ob)
    authored_world = None
    if graph is not None and graph.objects.get(ob.name) is None:
        # Excluded collections have no evaluated world transform after undo.
        # Imported world volumes and parentless anchor previews store it in their basis.
        graph = None
        if ob.parent is None and not ob.constraints:
            authored_world = ob.matrix_basis
    evaluated = ob.evaluated_get(graph) if anchor is not None and graph is not None else None
    matrix = trigger_anchors.local_matrix(ob, evaluated, world=authored_world) if anchor is not None else authored_world
    sample = sectors.sample if ob.nwo_trigger_box.kind == 'SECTOR' else sample_box
    shape = sample(ob, coordinates, graph, matrix=matrix, anchor=anchor)
    metadata = ob.nwo_trigger_box.copy_metadata
    return replace(shape, template=Template.decode(metadata)) if metadata else shape


def sector_changed(self, context):
    changed(self, context)
    sector_preview.changed()
    if context is not None and context.window_manager is not None:
        for window in context.window_manager.windows:
            for area in window.screen.areas:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()


def new_box(scene, path, name, index, baseline, matrix, restriction=''):
    ob = bpy.data.objects.new(name or 'Trigger Box', None)
    volume_collection(scene, path).objects.link(ob)
    ob.empty_display_type = 'CUBE'
    ob.empty_display_size = .5
    ob.matrix_world = matrix
    ob.nwo.export_this = False
    props = ob.nwo_trigger_box
    props.source = str(path)
    props.index = index
    props.baseline = baseline
    props.tag_name = name
    props.restriction = restriction
    if restriction:
        ob.lock_location = ob.lock_rotation = ob.lock_scale = (True, True, True)
    return ob


def check_baseline(objects, baseline):
    if any(ob.nwo_trigger_box.baseline != baseline for ob in objects):
        raise ValueError('The scenario changed on disk. Reload Trigger Volumes before saving edits.')


def refresh_picker(context):
    if hasattr(bpy.types.WindowManager, 'nwo_objective_browser'):
        from . import objectives
        objectives.refresh_triggers(context)


def refresh_zones(context, path, root):
    from ...tags.backend import read_only_tags
    from ...tags.scenario import ScenarioDocument
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        volume_collection(context.scene, path)['foundry_trigger_zones'] = json.dumps(tags.behaviour.zones(document))


def import_volumes(context, path, root, *, reload=False):
    refresh_zones(context, path, root)
    boxes, _, baseline, restriction, skipped = tags.read_volumes(path, root, include_anchors=True, include_folders=True)
    existing = volume_objects(context.scene, path)
    legacy = any(not ob.nwo_trigger_box.baseline.startswith('vol1:') for ob in existing)
    accepted = {baseline, tags.fingerprint(path)} if legacy else {baseline}
    if not reload and any(ob.nwo_trigger_box.baseline not in accepted for ob in existing):
        check_baseline(existing, baseline)
    indices = set() if reload else {ob.nwo_trigger_box.index for ob in existing}
    coordinates = convention()
    frames = trigger_anchors.import_frames(context, path, root, [box for box in boxes if box.index not in indices])
    pending = []
    for box in boxes:
        if box.index in indices:
            continue
        binding = frames.get(box.anchor)
        if box.anchor is not None and binding is None:
            skipped += 1
            continue
        if isinstance(box, tags.TriggerSector):
            if len(box.points) < 3:
                skipped += 1
                continue
            reason = restriction
            try:
                tags.validate(box)
            except ValueError as exc:
                reason = reason or str(exc)
            pending.append((box, None, reason, binding))
        else:
            pending.append((box, box_matrix(box, coordinates), restriction, binding))
    if reload:
        for ob in existing:
            bpy.data.objects.remove(ob, do_unlink=True)
        existing = ()
        _saved.pop((context.scene.session_uid, str(path)), None)
        for key in tuple(_legacy_folders):
            if key[:2] == (context.scene.session_uid, str(path)):
                del _legacy_folders[key]
        store_ledger(context.scene, path, dict(revision=baseline, entries={}))
    for box, matrix, reason, binding in pending:
        if isinstance(box, tags.TriggerSector):
            ob = sectors.new(context.scene, volume_collection(context.scene, path), path, box, baseline, coordinates, reason)
        else:
            ob = new_box(context.scene, path, box.name, box.index, baseline, matrix, reason)
        if box.folder is not None:
            ob.nwo_trigger_box.editor_folder = json.dumps(box.folder)
        if binding is not None:
            trigger_anchors.set_binding(ob, box.anchor, ob.matrix_world.copy(), *binding)
    for ob in existing:
        props = ob.nwo_trigger_box
        reason = restriction
        native = next((box for box in boxes if box.index == props.index), None)
        if not props.editor_folder and native is not None and native.folder is not None:
            props.editor_folder = json.dumps(native.folder)
        if isinstance(native, tags.TriggerSector):
            try:
                tags.validate(native)
            except ValueError as exc:
                reason = reason or str(exc)
        if bool(props.restriction) != bool(reason):
            ob.lock_location = ob.lock_scale = (bool(reason),) * 3
            ob.lock_rotation = (True, True, False) if props.kind == 'SECTOR' and not reason else (bool(reason),) * 3
        props.restriction = reason
        props.baseline = baseline
    volume_collection(context.scene, path)
    track(context.scene, path, baseline, volume_objects(context.scene, path))
    context.view_layer.update()
    sector_preview.changed()
    refresh_picker(context)
    return len(pending), skipped, restriction


REQUISITION_TEAMS = (
    ('BOTH', 'Both Factions', 'Allow both sides to buy', 0),
    ('COVENANT', 'Covenant', 'Allow the defending side to buy', 1),
    ('UNSC', 'UNSC', 'Allow the attacking side to buy', 2),
)


def get_requisition(props):
    return tags.behaviour.parse(props.tag_name).requisition or tags.behaviour.Requisition()


def set_requisition(props, **changes):
    current = tags.behaviour.parse(props.tag_name).requisition
    if current:
        settings = replace(current, **changes)
        if settings != current:
            props.tag_name = tags.behaviour.compose_requisition(tags.behaviour.requisition_label(props.tag_name), settings)


def get_requisition_team(props):
    return next(index for team, _, _, index in REQUISITION_TEAMS if team == get_requisition(props).team)


class NWO_TriggerBoxProperties(bpy.types.PropertyGroup):
    identity: bpy.props.StringProperty(options={'HIDDEN'})
    copy_metadata: bpy.props.StringProperty(options={'HIDDEN'})
    editor_folder: bpy.props.StringProperty(options={'HIDDEN'})
    source: bpy.props.StringProperty(options={'HIDDEN'})
    baseline: bpy.props.StringProperty(options={'HIDDEN'})
    index: bpy.props.IntProperty(default=-1, options={'HIDDEN'})
    restriction: bpy.props.StringProperty(options={'HIDDEN'})
    anchor_id: bpy.props.StringProperty(options={'HIDDEN'})
    anchor_node: bpy.props.StringProperty(options={'HIDDEN'})
    anchor_label: bpy.props.StringProperty(options={'HIDDEN'})
    anchor_frame: bpy.props.FloatVectorProperty(size=16, default=trigger_anchors.IDENTITY, options={'HIDDEN'})
    anchor_local: bpy.props.FloatVectorProperty(size=16, default=trigger_anchors.IDENTITY, options={'HIDDEN'})
    zone_set_uid: bpy.props.StringProperty(options={'HIDDEN'})
    tag_name: bpy.props.StringProperty(name='Volume Name', update=name_changed)
    behaviour: bpy.props.EnumProperty(name='Behaviour', items=tuple((kind, label, description, i) for i, (kind, label, description) in enumerate((
        ('SCRIPT', 'Script Volume', 'No automatic boundary or streaming behaviour'),
        ('KILL', 'Kill — Immediate', 'Kill players inside this volume'),
        ('KILL_SOFT', 'Kill — Countdown', 'Start the return-to-battlefield countdown inside this volume'),
        ('SAFE', 'Safe — Immediate', 'A safe region with an immediate boundary outside the safe volumes'),
        ('SAFE_SOFT', 'Safe — Countdown', 'A safe region with a return countdown outside the safe volumes'),
        ('PREPARE', 'Prepare Zone Set', 'Request loading when players enter. Reach may switch to the target zone set immediately'),
        ('COMMIT', 'Switch Zone Set', 'Commit the target zone set when players enter'),
        ('OTHER', 'Other Named Behaviour', 'Existing location behaviour'),
        ('REQUISITION', 'Requisition Volume', 'Allow eligible players in the volume to purchase from a requisition palette')))),
        get=get_behaviour, set=set_behaviour, update=changed)
    zone_set: bpy.props.EnumProperty(name='Target Zone Set', items=zone_choices, get=get_zone, set=set_zone, update=changed)
    teleport_vehicles: bpy.props.BoolProperty(name='Teleport Vehicles',
        description='Bring occupied vehicles along when Reach teleports players during the zone transition',
        get=lambda self: tags.behaviour.parse(self.tag_name).teleport, set=set_teleport, update=changed)
    requisition_team: bpy.props.EnumProperty(name='Eligible Faction', items=REQUISITION_TEAMS,
        get=get_requisition_team, set=lambda self, index: set_requisition(self, team=REQUISITION_TEAMS[index][0]))
    requisition_weapons: bpy.props.BoolProperty(name='Weapons', get=lambda self: get_requisition(self).weapons,
        set=lambda self, enabled: set_requisition(self, weapons=enabled))
    requisition_equipment: bpy.props.BoolProperty(name='Equipment', get=lambda self: get_requisition(self).equipment,
        set=lambda self, enabled: set_requisition(self, equipment=enabled))
    requisition_vehicles: bpy.props.BoolProperty(name='Vehicles', get=lambda self: get_requisition(self).vehicles,
        set=lambda self, enabled: set_requisition(self, vehicles=enabled))
    kind: bpy.props.EnumProperty(items=(('BOX', 'Box', ''), ('SECTOR', 'Sector', '')), default='BOX', options={'HIDDEN'})
    sector_height: bpy.props.FloatProperty(name='Height Above Points', unit='LENGTH', min=0, default=1,
        description='Ceiling offset above the highest outline point', options=set(), update=sector_changed)
    sector_sink: bpy.props.FloatProperty(name='Depth Below Points', unit='LENGTH', min=0,
        description='Floor offset below the lowest outline point', options=set(), update=sector_changed)
    sector_forward: bpy.props.FloatVectorProperty(default=(1, 0, 0), options={'HIDDEN'})
    sector_up: bpy.props.FloatVectorProperty(default=(0, 0, 1), options={'HIDDEN'})
    sector_heading: bpy.props.FloatProperty(options={'HIDDEN'})


class NWO_OT_ImportTriggerBoxes(bpy.types.Operator):
    bl_idname = 'nwo.import_trigger_boxes'
    bl_label = 'Import Trigger Volumes'
    bl_description = 'Import Reach trigger boxes as cube empties and sectors as closed poly curves'
    bl_options = {'UNDO'}
    scenario: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    reload: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        if self.reload:
            return context.window_manager.invoke_confirm(
                self, event, title='Reload Trigger Volumes',
                message='Replace the current Blender trigger shapes with the saved scenario.',
                confirm_text='Reload')
        return self.execute(context)

    def execute(self, context):
        try:
            path, root = source_path(self.scenario)
            count, skipped, restriction = import_volumes(context, path, root, reload=self.reload)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        message = f'Imported {count} trigger volumes'
        if skipped:
            message += f' · {skipped} unresolved or unsupported volumes skipped'
        if restriction:
            message += ' · Read-only references'
        self.report({'INFO'}, message)
        return {'FINISHED'}


class _AddTriggerVolume:
    def execute(self, context):
        try:
            path, root = source_path(self.scenario)
            refresh_zones(context, path, root)
            _, names, baseline, restriction, _ = tags.read_volumes(path, root)
            if restriction:
                raise ValueError(restriction)
            existing = volume_objects(context.scene, path)
            saved = _saved.get((context.scene.session_uid, str(path)))
            if not saved or saved['revision'] != baseline:check_baseline(existing, baseline)
            names |= {ob.nwo_trigger_box.tag_name.casefold() for ob in existing}
            index = 1
            while f'trigger_volume_{index:03d}' in names:
                index += 1
            size = convention().distance(1, world_units=True)
            matrix = Matrix.Translation(context.scene.cursor.location) @ Matrix.Diagonal((size, size, size, 1))
            if self.sector:
                coordinates = convention()
                to_halo = axis_rotation(coordinates.to_halo_rotation).to_3x3()
                position = (to_halo @ context.scene.cursor.location) * coordinates.to_world_scale
                points = tuple(tuple(position + Vector(p)) for p in ((-.5, -.5, 0), (.5, -.5, 0), (.5, .5, 0), (-.5, .5, 0)))
                shape = tags.TriggerSector(-1, f'trigger_volume_{index:03d}', tuple(position), (1, 0, 0), (0, 0, 1), points, 1, 0)
                ob = sectors.new(context.scene, volume_collection(context.scene, path), path, shape, baseline, coordinates)
            else:
                ob = new_box(context.scene, path, f'trigger_volume_{index:03d}', -1, baseline, matrix)
            ob.nwo_trigger_box.editor_folder = '[]'
            track(context.scene, path, baseline, [ob])
            context.view_layer.update()
            if ob.name in context.view_layer.objects:
                for selected in context.selected_objects:
                    selected.select_set(False)
                ob.select_set(True)
                context.view_layer.objects.active = ob
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        refresh_picker(context)
        return {'FINISHED'}


class NWO_OT_AddTriggerBox(_AddTriggerVolume, bpy.types.Operator):
    bl_idname = 'nwo.add_trigger_box'
    bl_label = 'Add Box'
    bl_description = 'Create an unsaved trigger box at the 3D cursor'
    bl_options = {'UNDO'}
    scenario: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    sector = False


class NWO_OT_AddTriggerSector(_AddTriggerVolume, bpy.types.Operator):
    bl_idname = 'nwo.add_trigger_sector'
    bl_label = 'Add Sector'
    bl_description = 'Create an unsaved polygon trigger at the 3D cursor. Edit its closed outline in Edit Mode'
    bl_options = {'UNDO'}
    scenario: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    sector = True


def duplicate_collection(context, original, path):
    sources = set(original.users_collection)
    def local(collection):
        return not (collection.library or collection.override_library or any(
            collection == child for scene in bpy.data.scenes if scene != context.scene for child in scene.collection.children_recursive))
    def visible_source(layer):
        collection = layer.collection
        if layer.exclude or layer.hide_viewport or collection.hide_viewport or collection.hide_select:
            return None
        if collection in sources and local(collection):
            return collection
        return next((found for child in layer.children if (found := visible_source(child)) is not None), None)
    preferred = visible_source(context.view_layer.layer_collection)
    if preferred is not None:
        return preferred
    default = volume_collection(context.scene, path)
    return default if local(default) else context.scene.collection


class NWO_OT_TriggerEditorFolder(bpy.types.Operator):
    bl_idname = 'nwo.trigger_editor_folder'
    bl_label = 'Choose Trigger Editor Folder'
    bl_options = {'UNDO'}
    bl_property = 'folder'

    @classmethod
    def poll(cls, context):
        ob = context.object
        return bool(ob and context.mode == 'OBJECT' and ob.nwo_trigger_box.source and not ob.nwo_trigger_box.restriction)

    def items(self, context):
        return folder_options(getattr(self, 'folders', ()))

    folder: bpy.props.EnumProperty(name='Editor Folder', items=items, options={'SKIP_SAVE'})

    def invoke(self, context, event):
        ob = context.object
        props = ob.nwo_trigger_box
        try:
            path, root = source_path(props.source)
            with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
                resource, _ = tags.trigger_resource(doc)
                tags.verify_resource(doc, resource)
                if resource is not None:
                    tags.templates.verify_split_folders(doc, resource)
                self.folders = editor_folder_table(doc)
                if not props.editor_folder:
                    # Remember pre-folder .blend assignments outside Blender's undo stack.
                    # Undoing the first selection can then restore the original after a tag save.
                    _, draft = ledger(context.scene, path)
                    baseline = _saved.get((context.scene.session_uid, str(path)), draft)
                    if baseline.get('revision') != tags.volume_revision(doc, resource):
                        raise ValueError('The trigger volumes changed on disk. Reload them before editing folders.')
                    index = baseline.get('entries', {}).get(props.identity, -1)
                    try:
                        old = (tags.templates.saved_folder(self.folders, doc.block(doc.tag.root(), tags.BLOCK)[index])
                               if index >= 0 else ())
                    except ValueError:
                        old = None
                    if old is not None:
                        _legacy_folders.setdefault((context.scene.session_uid, props.source, props.identity), old)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.owner = context.scene.session_uid, ob.session_uid, props.source, props.identity
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        ob = context.object
        props = ob.nwo_trigger_box
        if getattr(self, 'owner', None) != (context.scene.session_uid, ob.session_uid, props.source, props.identity):
            self.report({'ERROR'}, 'The selected trigger volume changed. Choose its editor folder again.')
            return {'CANCELLED'}
        try:
            props.editor_folder = json.dumps(folder_chain(self.folders, int(self.folder)))
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        changed()
        return {'FINISHED'}


class NWO_OT_DuplicateTriggerVolume(bpy.types.Operator):
    bl_idname = 'nwo.duplicate_trigger_volume'
    bl_label = 'Duplicate Trigger Volume'
    bl_description = 'Copy the selected trigger at its current position with an independent shape and scenario identity'
    bl_options = {'UNDO'}
    scenario: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        ob = context.object
        return bool(ob and context.mode == 'OBJECT' and ob.nwo_trigger_box.source and not ob.nwo_trigger_box.restriction)

    def execute(self, context):
        from .zone_sets import transition_name
        original = context.object
        props = original.nwo_trigger_box
        try:
            path, root = source_path(self.scenario or props.source)
            if Path(props.source) != path:
                raise ValueError('Select a trigger volume belonging to this scenario.')
            shapes = volume_objects(context.scene, path)
            edit = live_edit(context, path, [ob for ob in shapes if not ob.nwo_trigger_box.restriction],
                             context.evaluated_depsgraph_get())
            if edit is None or props.identity not in dict(edit.volumes):
                raise ValueError('Import the trigger volumes before duplicating this shape.')
            index = dict(edit.entries)[props.identity]
            names = {shape.name.casefold() for _, shape in edit.volumes}
            with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
                resource, _ = tags.trigger_resource(document)
                tags.verify_resource(document, resource)
                if resource is not None:
                    from ...tags.scenario_trigger_resource_merge import guard_paired_save
                    guard_paired_save(document, document.tag.root(), resource.tag.root(), {tags.BLOCK})
                    tags.templates.verify_split_folders(document, resource)
                baseline = tags.volume_revision(document, resource)
                if baseline != edit.revision:
                    raise ValueError('The trigger volumes changed on disk. Reload them before duplicating.')
                rows = document.block(document.tag.root(), tags.BLOCK)
                pending, removed = edit.pending_changes()
                if len(rows) - len(removed) + sum(s.index == -1 for s in pending) >= tags.block_definition('reach', tags.BLOCK)['max_count']:
                    raise ValueError('The scenario has reached its trigger volume limit.')
                names.update(document.value(row, 'name').casefold() for row in rows)
                template = (Template(tags.templates.capture(document, index),
                                     tags.templates.capture(resource, index) if resource else None)
                            if index >= 0 else Template.decode(props.copy_metadata))
            target_name = transition_name(context, path, props.tag_name, uid=props.zone_set_uid)
            name = tags.behaviour.duplicate_name(target_name, names, [item[1] for item in zone_choices(props, context)[1:]])
        except (ValueError, OSError, RuntimeError, KeyError, IndexError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

        duplicate = original.copy()
        curve = None
        try:
            if props.kind == 'SECTOR':
                curve = original.data.copy()
                duplicate.data = curve
                curve.name = name
            duplicate.name = name
            copy = duplicate.nwo_trigger_box
            copy.index, copy.identity, copy.baseline = -1, 'new:' + uuid4().hex, baseline
            copy.copy_metadata = template.encode() if template else ''
            if not copy.editor_folder:
                copy.editor_folder = json.dumps(template.main.folder if template else ())
            copy.tag_name = name
            if props.zone_set_uid:
                copy.zone_set_uid = props.zone_set_uid
            duplicate_collection(context, original, path).objects.link(duplicate)
            track(context.scene, path, baseline, (duplicate,))
        except (ValueError, RuntimeError) as exc:
            bpy.data.objects.remove(duplicate, do_unlink=True)
            if curve is not None and not curve.users:
                bpy.data.curves.remove(curve)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        context.view_layer.update()
        if duplicate in (context.selectable_objects or ()):
            duplicate.select_set(True)
            context.view_layer.objects.active = duplicate
            for ob in context.selected_objects:
                if ob != duplicate:
                    ob.select_set(False)
        sector_preview.changed()
        refresh_picker(context)
        return {'FINISHED'}


class NWO_OT_ApplyTriggerBoxes(bpy.types.Operator):
    bl_idname = 'nwo.apply_trigger_boxes'
    bl_label = 'Apply Boxes'
    bl_description = 'Save all trigger box edits for this scenario to the tag on disk'
    bl_options = {'INTERNAL'}
    scenario: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        return bpy.ops.nwo.save_scenario_tag(scenario=self.scenario)


class NWO_OT_RetryTriggerSync(bpy.types.Operator):
    bl_idname = 'nwo.retry_trigger_sync'
    bl_label = 'Retry Trigger Volume Sync'
    bl_description = 'Apply the current Blender trigger draft to Sapien again'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        from .ai_authoring import live_controller
        controller = live_controller(context)
        if controller is None or controller.future is not None or controller.state.get('trigger_bind_error'):
            return False
        result = controller.readiness.features.get('triggers')
        return bool(result and result.phase in {Phase.PENDING, Phase.CONFLICT})

    def execute(self, context):
        from .ai_authoring import live_controller
        controller = live_controller(context)
        controller.triggers.restore()
        zones = controller.zone_sets
        if zones.error:
            zones.sent = None
            zones.dirty = True
            zones.due = 0.
            zones.action = zones.retry_action
            zones.undo |= zones.retry_undo
        return {'FINISHED'}


class NWO_PT_TriggerBox(bpy.types.Panel):
    bl_idname = 'NWO_PT_TriggerBox'
    bl_label = 'Halo Trigger Volume'
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = 'object'

    @classmethod
    def poll(cls, context):
        return context.object is not None and bool(context.object.nwo_trigger_box.source)

    def draw(self, context):
        draw_properties(self.layout, context, context.object)


def draw_properties(layout, context, ob, *, save=True):
    props = ob.nwo_trigger_box
    layout.label(text=Path(props.source).name)
    row = layout.row()
    row.enabled = not props.restriction
    row.prop(props, 'tag_name')
    if props.restriction:
        layout.label(text='Read-only reference', icon='LOCKED')
        layout.label(text=props.restriction)
        return
    folder = trigger_folder(context.scene, props)
    label = '/'.join(row[1] for _, row in folder) if folder else 'No Editor Folder'
    if folder is None and props.index >= 0:
        label = 'Choose Editor Folder'
    row = layout.row()
    row.operator_context = 'INVOKE_DEFAULT'
    row.operator('nwo.trigger_editor_folder', text=label, icon='FILE_FOLDER')
    behaviour = layout.box()
    behaviour.label(text='Behaviour', icon='MOD_PHYSICS')
    behaviour.prop(props, 'behaviour', text='')
    kind = tags.behaviour.parse(props.tag_name).kind
    if kind in ('PREPARE', 'COMMIT'):
        behaviour.prop(props, 'zone_set')
        behaviour.prop(props, 'teleport_vehicles')
    elif kind == 'REQUISITION':
        behaviour.prop(props, 'requisition_team')
        row = behaviour.row(align=True)
        for category in tags.behaviour.PURCHASES:
            row.prop(props, f'requisition_{category}', toggle=True)
    elif kind.startswith('SAFE'):
        behaviour.label(text='Players must stay inside a safe volume.', icon='INFO')
    if kind.endswith('_SOFT'):behaviour.label(text='Uses the game’s return countdown.')
    shape = layout.box()
    shape.label(text='Shape', icon='CUBE')
    transforms = shape.column()
    transforms.enabled = ob.mode == 'OBJECT'
    transforms.prop(ob, 'location')
    rotation_property = {'QUATERNION': 'rotation_quaternion', 'AXIS_ANGLE': 'rotation_axis_angle'}
    if props.kind == 'SECTOR' and ob.rotation_mode not in rotation_property:
        transforms.prop(ob, 'rotation_euler', index=2, text='Heading')
    else:
        transforms.prop(ob, rotation_property.get(ob.rotation_mode, 'rotation_euler'))
    transforms.prop(ob, 'scale')
    if props.kind == 'SECTOR':
        shape.prop(props, 'sector_height')
        shape.prop(props, 'sector_sink')
        shape.label(text='Edit outline in Edit Mode · 3–32 points')
    trigger_anchors.draw(shape, ob)
    from .ai_authoring import live_controller
    controller = live_controller(context)
    if controller and hasattr(controller, 'triggers') and controller.triggers.error:
        from textwrap import wrap
        for line in wrap(controller.triggers.error, width=48): layout.label(text=line, icon='INFO')
    if NWO_OT_RetryTriggerSync.poll(context):
        layout.operator('nwo.retry_trigger_sync', icon='FILE_REFRESH')
    if save:
        layout.operator('nwo.duplicate_trigger_volume', icon='DUPLICATE').scenario = props.source
        layout.operator('nwo.save_scenario_tag', icon='FILE_TICK').scenario = props.source


def draw(layout, context, source, game):
    if game != 'reach':
        return
    box = layout.box()
    box.label(text='Trigger Volumes')
    row = box.row(align=True)
    row.enabled = bool(source)
    row.operator('nwo.import_trigger_boxes', icon='IMPORT').scenario = source
    reload = row.operator('nwo.import_trigger_boxes', text='Reload', icon='FILE_REFRESH')
    reload.scenario, reload.reload = source, True
    row = box.row(align=True)
    row.enabled = bool(source)
    ob = context.view_layer.objects.active
    props = ob.nwo_trigger_box if ob is not None else None
    row.operator('nwo.add_trigger_box', icon='ADD').scenario = source
    row.operator('nwo.add_trigger_sector', icon='ADD').scenario = source
    box.operator('nwo.duplicate_trigger_volume', icon='DUPLICATE').scenario = source
    if NWO_OT_RetryTriggerSync.poll(context):
        box.operator('nwo.retry_trigger_sync', icon='FILE_REFRESH')
    if props and props.source:
        box.label(text=props.tag_name, icon='CUBE')
        if props.restriction:
            box.label(text='Read-only reference', icon='LOCKED')


classes = (NWO_TriggerBoxProperties, NWO_OT_ImportTriggerBoxes, NWO_OT_AddTriggerBox, NWO_OT_AddTriggerSector,
           NWO_OT_DuplicateTriggerVolume, NWO_OT_TriggerEditorFolder, NWO_OT_ApplyTriggerBoxes, NWO_OT_RetryTriggerSync,
           trigger_anchors.NWO_OT_TriggerAnchor, NWO_PT_TriggerBox)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Object.nwo_trigger_box = bpy.props.PointerProperty(type=NWO_TriggerBoxProperties)
    sector_preview.register()


def unregister():
    _saved.clear()
    _legacy_folders.clear()
    zone_items.cache_clear()
    sector_preview.unregister()
    del bpy.types.Object.nwo_trigger_box
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
