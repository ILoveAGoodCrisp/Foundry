"""World settings, campaign scoring and multiplayer spawning in Halo Mission Editing."""
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from time import monotonic
from uuid import uuid4

import bpy

from ...tags import scenario_spawn_curves as curves
from ...tags import scenario_spawn_settings as tags
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from . import forge, player_representations, requisition_palette, workspaces


ROLES = tuple((str(i), label, '') for i, (_, label, _) in enumerate(tags.PLAYERS))
OBJECT_KINDS = tuple((str(i), kind.extension.title(), '') for i, kind in enumerate(tags.OBJECTS))
OBJECT_FIELDS = (
    ('Full Weight Range (WU)', 'Falloff Range (WU)', 'Falloff Cone Radius (WU)', 'Weight'),
    ('Pill Radius (WU)', 'Lead Time (s)', 'Minimum Velocity (WU/s)', 'Weight'),
    ('Lead Time (s)', 'Collision Cylinder Radius (WU)', 'Weight'),
    ('Weight',),
)
FALLOFFS = (
    ('DEFAULT', 'Default', 'Use the engine’s default falloff', 0),
    ('LINEAR', 'Linear', 'Reduce the weight from full to zero across the falloff range', 1),
    ('CONSTANT', 'Constant Multiplier', 'Use the same multiplier throughout the falloff range', 2),
    ('CUSTOM', 'Custom Curve', 'Edit the multiplier across the falloff range', 4),
)
IMPORTED_FALLOFF = (*FALLOFFS, ('IMPORTED', 'Imported Curve', 'Use the original function from the tag', 3))
INTERPOLATION = (
    ('LINEAR', 'Linear', 'Straight line between points'),
    ('SPLINE', 'Spline', 'Smooth curve with editable tangents'),
    ('BIASED', 'Biased Spline', 'Spline with distance easing based on handle lengths'),
)


def draft_for(scene):
    return getattr(scene, 'nwo_spawn_settings', None)


def dirty(scene):
    from .. import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    sampler = getattr(controller, 'spawn_settings', None)
    if sampler and controller.view.scene == scene:
        sampler.dirty = True
        sampler.due = monotonic() + .12


def changed(self, context):
    dirty(self.id_data)


@lru_cache(maxsize=16)
def baseline(text):
    return tags.decode(text)


def falloffs(row, context):
    return IMPORTED_FALLOFF if row.has_imported_curve else FALLOFFS


def custom_curve(row):
    if not row.segments:
        return curves.DEFAULT
    segments = []
    start = (0., row.curve_start)
    for i, segment in enumerate(row.segments):
        end = (segment.end[0] if i + 1 < len(row.segments) else 1., segment.end[1])
        handles = () if segment.kind == 'LINEAR' else (tuple(segment.outgoing), tuple(segment.incoming))
        segments.append(curves.Segment(segment.kind, (start, *handles, end),
                                       segment.smooth_left, segment.smooth_right))
        start = end
    return curves.Curve(tuple(segments), tuple(row.curve_output), row.curve_clamped)


def set_custom_curve(row, curve):
    row.segments.clear()
    row.curve_start = curve.segments[0].points[0][1]
    row.curve_output = curve.output
    row.curve_clamped = curve.clamped
    for segment in curve.segments:
        item = row.segments.add()
        start, end = segment.points[0], segment.points[-1]
        item.kind = segment.kind
        item.end = end
        handles = segment.points[1:-1] or tuple(
            tuple(a + t * (b - a) for a, b in zip(start, end)) for t in (1. / 3., 2. / 3.))
        item.outgoing, item.incoming = handles
        item.smooth_left = segment.smooth_left
        item.smooth_right = segment.smooth_right
    row.segment_index = min(row.segment_index, len(row.segments) - 1)


def influence(row):
    if not row.enabled:
        return None
    if row.falloff == 'CUSTOM':
        custom = custom_curve(row)
        original = bytes.fromhex(row.curve)
        curve = original if curves.decode(original) == custom else curves.encode(custom)
    elif row.falloff == 'IMPORTED':
        curve = bytes.fromhex(row.curve)
    else:
        curve = tags.falloff_curve(row.falloff, row.multiplier)
    return tags.Influence(tuple(row.values), curve)


def edit_for(context, path, root, *, include_unchanged=False):
    draft = draft_for(context.scene)
    if not draft or (draft.source, draft.root) != (str(path), str(root)):
        return None
    previous = baseline(draft.baseline)
    height = draft.reset_height if draft.use_reset_height else None
    players = tuple(influence(row) for row in draft.players)
    objects = None
    if previous.objects is not None and len(draft.object_tables) == len(tags.OBJECTS):
        objects = tuple(tuple(tags.ObjectInfluence(row.path, tuple(row.values[:len(kind.fields)])) for row in table.rows)
                        for kind, table in zip(tags.OBJECTS, draft.object_tables))
    requisitions = (tuple(requisition_palette.item_value(row) for row in draft.requisitions)
                    if draft.requisition_ready and previous.requisitions is not None else None)
    catalogue = previous.forge
    if draft.forge.ready and catalogue is not None and catalogue.compatibility is not None:
        catalogue = forge.value(draft.forge)
    world = (tags.World(draft.local_north, draft.sea_level, draft.altitude_cap)
             if previous.world is not None else None)
    campaign = None
    if previous.campaign_scoring is not None:
        campaign = (tags.scoring.Scoring(draft.campaign_par_score, tuple((row.time, row.multiplier)
                    for row in draft.campaign_bonuses)) if draft.campaign_override else tags.scoring.Scoring())
    representations = player_representations.value(draft) if previous.player_representations is not None else None
    after = tags.validate(tags.Edit(previous, tags.Settings(height, players, objects, requisitions, catalogue, world,
                                                          campaign, representations)))
    return tags.Edit(previous, after) if include_unchanged or after != previous else None


def protects(context, path, root, reload):
    draft = draft_for(context.scene)
    if not draft or not draft.source or not (reload or (draft.source, draft.root) != (str(path), str(root))):
        return False
    try:
        return edit_for(context, draft.source, draft.root) is not None
    except (RuntimeError, ValueError):
        return True


def load(context, path, root, *, reload=False, discard=False):
    draft = draft_for(context.scene)
    identity = str(path), str(root)
    current = (draft.source, draft.root) == identity and not reload
    previous = baseline(draft.baseline) if current else None
    load_objects = previous is None or previous.objects is None or len(draft.object_tables) != len(tags.OBJECTS)
    load_requisitions = previous is None or previous.requisitions is None or not draft.requisition_ready
    load_forge = previous is None or previous.forge is None or not draft.forge.ready
    load_forge_compatibility = load_forge or previous.forge.compatibility is None
    load_world = previous is None or previous.world is None
    load_scoring = previous is None or previous.campaign_scoring is None
    load_representations = previous is None or previous.player_representations is None
    if not (load_objects or load_requisitions or load_forge_compatibility or load_world or load_scoring
            or load_representations):
        return
    if not discard and protects(context, path, root, reload):
        raise ValueError('Save scenario settings or confirm discarding the edits before reloading.')
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        settings = tags.read(doc)
        draft.campaign_scenario = doc.scenario_type() == 0 or settings.campaign_scoring.par_score is not None
        try:
            defaults = tags.default_influences(doc)
            draft.defaults_error = ''
        except (OSError, RuntimeError, ValueError, AttributeError) as exc:
            defaults = tags.Settings(None, (None,) * len(tags.PLAYERS))
            draft.defaults_error = f'Could not read global defaults. {exc}'
    draft.object_defaults = tags.encode(defaults)
    if load_objects:
        draft.object_tables.clear()
        for entries in settings.objects:
            table = draft.object_tables.add()
            for entry in entries:
                set_object_influence(table.rows.add(), entry)
            table.index = 0 if entries else -1
    if load_requisitions:
        draft.requisitions.clear()
        for item in settings.requisitions:
            requisition_palette.set_item(draft.requisitions.add(), item)
        draft.requisition_index = 0 if settings.requisitions else -1
        draft.requisition_ready = True
    if load_forge:
        forge.load(draft.forge, settings.forge)
    if load_world:
        draft.local_north, draft.sea_level, draft.altitude_cap = settings.world
    if load_scoring:
        campaign = settings.campaign_scoring
        draft.campaign_override = campaign.par_score is not None
        draft.campaign_par_score = campaign.par_score or 0.
        draft.campaign_bonuses.clear()
        for time, multiplier in campaign.bonuses:
            row = draft.campaign_bonuses.add()
            row.time, row.multiplier = time, multiplier
        draft.campaign_bonus_index = 0 if campaign.bonuses else -1
    if load_representations:
        player_representations.load(draft, settings.player_representations)
    if current:
        catalogue = settings.forge if load_forge else previous.forge
        if load_forge_compatibility:
            catalogue = replace(catalogue, compatibility=settings.forge.compatibility)
        draft.baseline = tags.encode(replace(previous, objects=settings.objects if load_objects else previous.objects,
            requisitions=settings.requisitions if load_requisitions else previous.requisitions,
            forge=catalogue, world=settings.world if load_world else previous.world,
            campaign_scoring=settings.campaign_scoring if load_scoring else previous.campaign_scoring,
            player_representations=(settings.player_representations if load_representations
                                    else previous.player_representations)))
        dirty(context.scene)
        return
    draft.source, draft.root = identity
    draft.baseline = tags.encode(settings)
    draft.use_reset_height = settings.reset_height is not None
    draft.reset_height = settings.reset_height or 0.
    draft.players.clear()
    for override, default in zip(settings.players, defaults.players):
        row = draft.players.add()
        row.enabled = override is not None
        entry = override if override is not None else default
        if entry is not None:
            row.values = entry.values
            row.has_imported_curve = entry.curve is not None
            row.curve = entry.curve.hex() if entry.curve is not None else ''
            row.falloff, row.multiplier = tags.identify_curve(entry.curve)
            if (curve := curves.decode(entry.curve)) is not None:
                set_custom_curve(row, curve)
                row.falloff = 'CUSTOM'
    dirty(context.scene)


def set_object_influence(row, entry):
    if not row.uid:
        row.uid = uuid4().hex
    row.path = entry.path
    row.name = Path(entry.path).stem if entry.path else 'Unassigned Tag'
    row.values = (*entry.values, *(0.,) * (4 - len(entry.values)))


def accept_saved(scene, path, root, result):
    draft = draft_for(scene)
    if result is None or not draft or (draft.source, draft.root) != (str(path), str(root)):
        return lambda: None
    previous = draft.baseline
    draft.baseline = tags.encode(result)
    dirty(scene)

    def restore():
        draft.baseline = previous
        dirty(scene)
    return restore


def change_falloff(row, context):
    if row.falloff == 'CUSTOM' and not row.segments:
        set_custom_curve(row, curves.decode(bytes.fromhex(row.curve)) or curves.DEFAULT)
    changed(row, context)


class NWO_SpawnCurveSegment(bpy.types.PropertyGroup):
    kind: bpy.props.EnumProperty(name='Interpolation', items=INTERPOLATION, update=changed)
    end: bpy.props.FloatVectorProperty(size=2, min=0., max=1., update=changed)
    outgoing: bpy.props.FloatVectorProperty(size=2, min=0., max=1., update=changed)
    incoming: bpy.props.FloatVectorProperty(size=2, min=0., max=1., update=changed)
    smooth_left: bpy.props.BoolProperty()
    smooth_right: bpy.props.BoolProperty()


class NWO_SpawnPlayerInfluence(bpy.types.PropertyGroup):
    enabled: bpy.props.BoolProperty(name='Override Global Settings', update=changed)
    values: bpy.props.FloatVectorProperty(size=5, update=changed)
    falloff: bpy.props.EnumProperty(name='Falloff Function', items=falloffs, update=change_falloff)
    multiplier: bpy.props.FloatProperty(name='Multiplier', default=1., min=0., max=1., update=changed)
    has_imported_curve: bpy.props.BoolProperty()
    curve: bpy.props.StringProperty()
    curve_start: bpy.props.FloatProperty(name='Starting Multiplier', default=1., min=0., max=1., update=changed)
    curve_output: bpy.props.FloatVectorProperty(name='Output Range', size=2, default=(0., 1.), update=changed)
    curve_clamped: bpy.props.BoolProperty(name='Clamp Output', default=True, update=changed)
    segments: bpy.props.CollectionProperty(type=NWO_SpawnCurveSegment)
    segment_index: bpy.props.IntProperty(min=0)


class NWO_SpawnObjectInfluence(bpy.types.PropertyGroup):
    uid: bpy.props.StringProperty()
    path: bpy.props.StringProperty(update=changed)
    values: bpy.props.FloatVectorProperty(size=4, update=changed)


class NWO_SpawnObjectTable(bpy.types.PropertyGroup):
    rows: bpy.props.CollectionProperty(type=NWO_SpawnObjectInfluence)
    index: bpy.props.IntProperty(default=-1)


class NWO_CampaignTimeBonus(bpy.types.PropertyGroup):
    time: bpy.props.FloatProperty(name='Time Threshold', soft_min=0., update=changed,
        description='The completion timer must be below this threshold to earn the bonus')
    multiplier: bpy.props.FloatProperty(name='Score Multiplier', soft_min=0., default=1., update=changed)


class NWO_SpawnSettings(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    root: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty()
    defaults_error: bpy.props.StringProperty()
    local_north: bpy.props.FloatProperty(name='Local North', subtype='ANGLE', update=changed,
        description='Compass north relative to the Halo world axes')
    sea_level: bpy.props.FloatProperty(name='Local Sea Level (WU)', update=changed,
        description='World Z used as the aircraft altitude reference')
    altitude_cap: bpy.props.FloatProperty(name='Altitude Cap (WU)', update=changed,
        description='Reference altitude used to scale the aircraft HUD altitude gauge')
    campaign_scenario: bpy.props.BoolProperty(options={'HIDDEN'})
    campaign_override: bpy.props.BoolProperty(name='Override Campaign Scoring', update=changed)
    campaign_par_score: bpy.props.FloatProperty(name='Par Score', soft_min=0., update=changed)
    campaign_bonuses: bpy.props.CollectionProperty(type=NWO_CampaignTimeBonus)
    campaign_bonus_index: bpy.props.IntProperty(default=-1)
    player_override: bpy.props.BoolProperty(options={'HIDDEN'})
    player_slots: bpy.props.CollectionProperty(type=player_representations.NWO_PlayerRepresentation)
    player_slot: bpy.props.EnumProperty(items=tuple((str(i), name, '') for i, name in enumerate(tags.representations.ROLES)))
    use_reset_height: bpy.props.BoolProperty(name='Game Object Reset Height', update=changed)
    reset_height: bpy.props.FloatProperty(name='Height (WU)', update=changed,
        description='World Z below which supported game objects reset. A height of zero disables the check')
    role: bpy.props.EnumProperty(name='Influence Source', items=ROLES)
    players: bpy.props.CollectionProperty(type=NWO_SpawnPlayerInfluence)
    object_kind: bpy.props.EnumProperty(name='Tag Type', items=OBJECT_KINDS)
    object_tables: bpy.props.CollectionProperty(type=NWO_SpawnObjectTable)
    object_defaults: bpy.props.StringProperty()
    requisitions: bpy.props.CollectionProperty(type=requisition_palette.NWO_RequisitionItem)
    requisition_index: bpy.props.IntProperty(default=-1)
    requisition_ready: bpy.props.BoolProperty(options={'HIDDEN'})
    forge: bpy.props.PointerProperty(type=forge.NWO_ForgeSettings)


def selected(table):
    return table.rows[table.index] if 0 <= table.index < len(table.rows) else None


class NWO_OT_SpawnInfluenceTag(bpy.types.Operator):
    bl_idname = 'nwo.spawn_influence_tag'
    bl_label = 'Choose Spawn Influence Tag'
    bl_options = {'UNDO', 'INTERNAL'}
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(default='*.weapon', options={'HIDDEN', 'SKIP_SAVE'})
    source: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    kind: bpy.props.IntProperty(default=-1, min=-1, max=len(tags.OBJECTS) - 1, options={'HIDDEN', 'SKIP_SAVE'})
    uid: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    replace_tag: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return bool(draft and len(draft.object_tables) == len(tags.OBJECTS))

    def invoke(self, context, event):
        draft = draft_for(context.scene)
        self.source = draft.source
        self.kind = int(draft.object_kind)
        table = draft.object_tables[self.kind]
        entry = selected(table) if self.replace_tag else None
        if self.replace_tag and entry is None:
            return {'CANCELLED'}
        self.uid = entry.uid if entry else ''
        self.filter_glob = f'*.{tags.OBJECTS[self.kind].extension}'
        self.filepath = str(Path(draft.root) / entry.path) if entry and entry.path else draft.root + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        draft = draft_for(context.scene)
        try:
            if self.source and self.source != draft.source:
                raise ValueError('The scenario changed while the tag picker was open.')
            index = self.kind if self.kind >= 0 else int(draft.object_kind)
            kind, table = tags.OBJECTS[index], draft.object_tables[index]
            row_index = next((i for i, row in enumerate(table.rows) if row.uid == self.uid), -1) if self.uid else table.index
            if self.replace_tag:
                if not 0 <= row_index < len(table.rows):
                    raise ValueError('Select the spawn influence again.')
            elif len(table.rows) >= kind.limit:
                raise ValueError(f'The {kind.extension} influence table is full.')
            root = Path(draft.root)
            relative = Path(self.filepath).absolute().relative_to(root).as_posix()
            path = tags.validate_reference(root, relative, kind)
            if any(row.path == path and (not self.replace_tag or i != row_index) for i, row in enumerate(table.rows)):
                raise ValueError(f'That {kind.extension} already has a spawn influence override.')
            if self.replace_tag:
                row = table.rows[row_index]
                entry = tags.ObjectInfluence(path, tuple(row.values[:len(kind.fields)]))
            else:
                defaults = baseline(draft.object_defaults).objects[index]
                entry = next((row for row in defaults if row.path == path),
                             tags.ObjectInfluence(path, (0.,) * len(kind.fields)))
                row_index = len(table.rows)
                row = table.rows.add()
            set_object_influence(row, entry)
            table.index = row_index
            dirty(context.scene)
            return {'FINISHED'}
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class NWO_OT_EditSpawnInfluence(bpy.types.Operator):
    bl_idname = 'nwo.edit_spawn_influence'
    bl_label = 'Edit Spawn Influence'
    bl_options = {'UNDO', 'INTERNAL'}
    action: bpy.props.EnumProperty(items=(('REMOVE', 'Remove Override', ''),
                                         ('UP', 'Move Up', ''), ('DOWN', 'Move Down', ''),
                                         ('RETRY', 'Retry Spawn Settings', '')))

    @classmethod
    def poll(cls, context):
        return NWO_OT_SpawnInfluenceTag.poll(context)

    def execute(self, context):
        draft = draft_for(context.scene)
        if self.action == 'RETRY':
            from .ai_authoring import live_controller
            controller = live_controller(context)
            if not controller or controller.spawn_settings.identity != (draft.source, draft.root):
                return {'CANCELLED'}
            controller.spawn_settings.restore()
            return {'FINISHED'}
        table = draft.object_tables[int(draft.object_kind)]
        if selected(table) is None:
            return {'CANCELLED'}
        if self.action == 'REMOVE':
            table.rows.remove(table.index)
            table.index = min(table.index, len(table.rows) - 1)
        else:
            target = table.index + (1 if self.action == 'DOWN' else -1)
            if not 0 <= target < len(table.rows):
                return {'CANCELLED'}
            table.rows.move(table.index, target)
            table.index = target
        dirty(context.scene)
        return {'FINISHED'}


class NWO_OT_EditSpawnCurve(bpy.types.Operator):
    bl_idname = 'nwo.edit_spawn_curve'
    bl_label = 'Edit Spawn Falloff Curve'
    bl_options = {'UNDO', 'INTERNAL'}
    action: bpy.props.EnumProperty(items=(
        ('SPLIT', 'Add Point', 'Split the selected segment into two straight segments'),
        ('MERGE', 'Remove Point', 'Replace the two segments at the selected end point with a straight segment'),
    ))

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        if not draft or len(draft.players) != len(tags.PLAYERS):
            return False
        row = draft.players[int(draft.role)]
        return row.enabled and row.falloff == 'CUSTOM'

    def execute(self, context):
        draft = draft_for(context.scene)
        row = draft.players[int(draft.role)]
        curve = custom_curve(row)
        segments = list(curve.segments)
        index = row.segment_index
        try:
            if not 0 <= index < len(segments):
                raise ValueError('Select a curve segment.')
            first = segments[index]
            start, end = first.points[0], first.points[-1]
            if self.action == 'SPLIT':
                if len(segments) == curves.LIMIT:
                    raise ValueError('The curve already has four segments.')
                midpoint = tuple((a + b) / 2. for a, b in zip(start, end))
                segments[index:index + 1] = (curves.Segment('LINEAR', (start, midpoint)),
                                             curves.Segment('LINEAR', (midpoint, end)))
            else:
                if index + 1 == len(segments):
                    raise ValueError('Select a segment ending at an interior point.')
                end = segments[index + 1].points[-1]
                segments[index:index + 2] = (curves.Segment('LINEAR', (start, end)),)
            if index:
                segments[index - 1] = replace(segments[index - 1], smooth_right=False)
            following = index + (2 if self.action == 'SPLIT' else 1)
            if following < len(segments):
                segments[following] = replace(segments[following], smooth_left=False)
            result = replace(curve, segments=tuple(segments))
            curves.validate(result)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        set_custom_curve(row, result)
        return {'FINISHED'}


class NWO_UL_SpawnCurveSegments(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        kind = item.bl_rna.properties['kind'].enum_items[item.kind].name
        layout.label(text=f'{index + 1}. {kind}')


class NWO_OT_EditCampaignTimeBonus(bpy.types.Operator):
    bl_idname = 'nwo.edit_campaign_time_bonus'
    bl_label = 'Edit Campaign Time Bonus'
    bl_options = {'UNDO', 'INTERNAL'}

    action: bpy.props.EnumProperty(items=(('ADD', 'Add', ''), ('DELETE', 'Delete', ''),
                                         ('UP', 'Move Up', ''), ('DOWN', 'Move Down', '')))

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return bool(draft and draft.source and draft.campaign_scenario and draft.campaign_override)

    def execute(self, context):
        draft = draft_for(context.scene)
        rows, index = draft.campaign_bonuses, draft.campaign_bonus_index
        if self.action == 'ADD':
            if len(rows) >= tags.scoring.MAX_BONUSES:
                self.report({'ERROR'}, f'Reach supports up to {tags.scoring.MAX_BONUSES} time bonuses.')
                return {'CANCELLED'}
            time = rows[-1].time + 5. if len(rows) else 10.
            rows.add().time = time
            draft.campaign_bonus_index = len(rows) - 1
        elif not 0 <= index < len(rows):
            return {'CANCELLED'}
        elif self.action == 'DELETE':
            rows.remove(index)
            draft.campaign_bonus_index = min(index, len(rows) - 1)
        else:
            target = index + (-1 if self.action == 'UP' else 1)
            if not 0 <= target < len(rows):
                return {'CANCELLED'}
            rows.move(index, target)
            draft.campaign_bonus_index = target
        dirty(context.scene)
        return {'FINISHED'}


class NWO_UL_CampaignTimeBonuses(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        if self.layout_type == 'GRID':
            layout.label(text='', icon='TIME')
            return
        layout.label(text=f'Under {item.time:g}', icon='TIME')
        layout.label(text=f'{item.multiplier:g}×')


class NWO_PT_CampaignScoring(bpy.types.Panel):
    bl_label = 'Campaign Scoring'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return bool(workspaces.mode(context.workspace) == 'MISSION' and draft and draft.source
                    and draft.campaign_scenario and baseline(draft.baseline).campaign_scoring is not None)

    def draw(self, context):
        draft = draft_for(context.scene)
        layout = self.layout
        layout.prop(draft, 'campaign_override')
        if draft.campaign_override:
            layout.prop(draft, 'campaign_par_score')
            layout.label(text='Completion Time Bonuses')
            row = layout.row()
            row.template_list('NWO_UL_CampaignTimeBonuses', '', draft, 'campaign_bonuses', draft,
                              'campaign_bonus_index', rows=3)
            buttons = row.column(align=True)
            buttons.operator('nwo.edit_campaign_time_bonus', icon='ADD', text='').action = 'ADD'
            buttons.operator('nwo.edit_campaign_time_bonus', icon='REMOVE', text='').action = 'DELETE'
            buttons.separator()
            buttons.operator('nwo.edit_campaign_time_bonus', icon='TRIA_UP', text='').action = 'UP'
            buttons.operator('nwo.edit_campaign_time_bonus', icon='TRIA_DOWN', text='').action = 'DOWN'
            if 0 <= draft.campaign_bonus_index < len(draft.campaign_bonuses):
                bonus = draft.campaign_bonuses[draft.campaign_bonus_index]
                layout.prop(bonus, 'time')
                layout.prop(bonus, 'multiplier')
        from .ai_authoring import live_controller
        controller = live_controller(context)
        sampler = controller.spawn_settings if controller else None
        if sampler and sampler.identity == (draft.source, draft.root) and sampler.error:
            layout.label(text=sampler.error, icon='ERROR')
            layout.operator('nwo.edit_spawn_influence', text='Retry Scenario Settings',
                            icon='FILE_REFRESH').action = 'RETRY'


class NWO_PT_WorldSettings(bpy.types.Panel):
    bl_label = 'World Settings'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return bool(workspaces.mode(context.workspace) == 'MISSION' and draft and draft.source
                    and baseline(draft.baseline).world is not None)

    def draw(self, context):
        draft = draft_for(context.scene)
        for name in ('local_north', 'sea_level', 'altitude_cap'):
            self.layout.prop(draft, name)
        from .ai_authoring import live_controller
        controller = live_controller(context)
        sampler = controller.spawn_settings if controller else None
        if sampler and sampler.identity == (draft.source, draft.root) and sampler.error:
            self.layout.label(text=sampler.error, icon='ERROR')
            self.layout.operator('nwo.edit_spawn_influence', text='Retry Scenario Settings',
                                 icon='FILE_REFRESH').action = 'RETRY'


class NWO_PT_SpawnSettings(bpy.types.Panel):
    bl_label = 'Multiplayer Spawning'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return workspaces.mode(context.workspace) == 'MISSION'

    def draw(self, context):
        draft = draft_for(context.scene)
        if not draft or not draft.source:
            return
        layout = self.layout
        box = layout.box()
        box.prop(draft, 'use_reset_height')
        if draft.use_reset_height:
            box.prop(draft, 'reset_height')
        box = layout.box()
        box.prop(draft, 'role')
        influence = draft.players[int(draft.role)]
        box.prop(influence, 'enabled')
        curve_error = ''
        if influence.enabled:
            fields = box.column()
            for index, text in enumerate(('Full Weight Radius (WU)', 'Falloff Radius (WU)', 'Upper Height (WU)',
                                          'Lower Height (WU)', 'Weight')):
                fields.prop(influence, 'values', text=text, index=index)
            fields.prop(influence, 'falloff')
            if influence.falloff == 'CONSTANT':
                fields.prop(influence, 'multiplier')
            elif influence.falloff == 'CUSTOM':
                curve_error = self.draw_curve(box, influence)
        elif draft.defaults_error:
            box.label(text=draft.defaults_error, icon='INFO')
        if len(draft.object_tables) == len(tags.OBJECTS):
            self.draw_objects(layout.box(), draft)
        from .ai_authoring import live_controller
        controller = live_controller(context)
        if controller and controller.spawn_settings.identity == (draft.source, draft.root):
            error = controller.spawn_settings.error
            if error and error != curve_error:
                layout.label(text=error, icon='ERROR')
                layout.operator('nwo.edit_spawn_influence', text='Retry Spawn Settings', icon='FILE_REFRESH').action = 'RETRY'

    @staticmethod
    def draw_curve(box, influence):
        box.prop(influence, 'curve_clamped')
        output = box.row(align=True)
        output.prop(influence, 'curve_output', index=0, text='Output at 0')
        output.prop(influence, 'curve_output', index=1, text='Output at 1')
        box.prop(influence, 'curve_start')
        index = influence.segment_index
        count = len(influence.segments)
        rows = box.row()
        rows.template_list('NWO_UL_SpawnCurveSegments', 'spawn_curve', influence, 'segments',
                           influence, 'segment_index', rows=max(2, count))
        controls = rows.column(align=True)
        add = controls.row()
        add.enabled = 0 <= index < count < curves.LIMIT
        add.operator('nwo.edit_spawn_curve', text='', icon='ADD').action = 'SPLIT'
        remove = controls.row()
        remove.enabled = 0 <= index < count - 1
        remove.operator('nwo.edit_spawn_curve', text='', icon='REMOVE').action = 'MERGE'
        if 0 <= index < count:
            segment = influence.segments[index]
            box.prop(segment, 'kind')
            endpoint = box.row(align=True)
            if index + 1 < count:
                endpoint.prop(segment, 'end', index=0, text='End Distance')
            endpoint.prop(segment, 'end', index=1, text='End Multiplier')
            if segment.kind != 'LINEAR':
                for name, label in (('outgoing', 'Start Handle'), ('incoming', 'End Handle')):
                    box.label(text=label)
                    handle = box.row(align=True)
                    handle.prop(segment, name, index=0, text='Distance')
                    handle.prop(segment, name, index=1, text='Multiplier')
        try:
            curves.validate(custom_curve(influence))
        except ValueError as exc:
            error = str(exc)
            box.label(text=error, icon='ERROR')
            return error
        return ''

    @staticmethod
    def draw_objects(box, draft):
        box.prop(draft, 'object_kind')
        index = int(draft.object_kind)
        table = draft.object_tables[index]
        selected_row = selected(table)
        rows = box.row()
        rows.template_list('UI_UL_list', 'spawn_object_influences', table, 'rows', table, 'index', rows=4)
        controls = rows.column(align=True)
        controls.operator('nwo.spawn_influence_tag', text='', icon='ADD').replace_tag = False
        edit = controls.column(align=True)
        edit.enabled = selected_row is not None
        edit.operator('nwo.edit_spawn_influence', text='', icon='REMOVE').action = 'REMOVE'
        edit.operator('nwo.edit_spawn_influence', text='', icon='TRIA_UP').action = 'UP'
        edit.operator('nwo.edit_spawn_influence', text='', icon='TRIA_DOWN').action = 'DOWN'
        if selected_row is not None:
            box.label(text=selected_row.path or 'Unassigned Tag')
            box.operator('nwo.spawn_influence_tag', text='Replace Tag', icon='FILEBROWSER').replace_tag = True
            for i, label in enumerate(OBJECT_FIELDS[index]):
                box.prop(selected_row, 'values', index=i, text=label)


CLASSES = (NWO_SpawnCurveSegment, NWO_SpawnPlayerInfluence, NWO_SpawnObjectInfluence, NWO_SpawnObjectTable,
           *requisition_palette.CLASSES, *forge.CLASSES, *player_representations.CLASSES,
           NWO_CampaignTimeBonus,
           NWO_SpawnSettings, NWO_OT_SpawnInfluenceTag, NWO_OT_EditSpawnInfluence, NWO_OT_EditSpawnCurve,
           NWO_UL_SpawnCurveSegments, NWO_OT_EditCampaignTimeBonus, NWO_UL_CampaignTimeBonuses,
           NWO_PT_CampaignScoring,
           NWO_PT_WorldSettings, NWO_PT_SpawnSettings, requisition_palette.NWO_PT_RequisitionPalette,
           forge.NWO_PT_ForgeCatalogue)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_spawn_settings = bpy.props.PointerProperty(type=NWO_SpawnSettings)


def unregister():
    del bpy.types.Scene.nwo_spawn_settings
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
    baseline.cache_clear()
