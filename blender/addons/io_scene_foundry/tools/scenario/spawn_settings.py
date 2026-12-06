"""World settings, campaign scoring and multiplayer spawning in Halo Mission Editing."""
from contextlib import nullcontext
from dataclasses import replace
from functools import lru_cache
import json
from pathlib import Path
from time import monotonic
from uuid import uuid4

import bpy

from ...tags import scenario_spawn_curves as curves
from ...tags import scenario_spawn_settings as tags
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from . import (environment_profiles, forge, multiplayer_catalogues, multiplayer_metadata, player_representations, requisition_palette,
               spawn_viewport, workspaces, world_interpolators, world_references, world_sound_effects)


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
    ('TRANSITION', 'Transition', 'Ease between two amplitudes across the falloff range', 5),
    ('EXPONENT', 'Exponent', 'Shape the falloff with a power function', 6),
    ('PERIODIC', 'Periodic', 'Vary the multiplier with a repeating waveform', 7),
    ('IDENTITY', 'Remap Distance', 'Map distance linearly between two output values', 8),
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
    draft = draft_for(self.id_data)
    if draft and (draft.show_influence_guide or draft.show_world_guide):
        spawn_viewport.redraw(self, context)


def vehicle_set_matches(draft, _context, text):
    pattern = text.casefold()
    return [name for name in json.loads(draft.vehicle_set_names or '[]') if pattern in name.casefold()]


@lru_cache(maxsize=16)
def baseline(text):
    return tags.decode(text)


def falloffs(row, context):
    return IMPORTED_FALLOFF if row.has_imported_curve else FALLOFFS


def curve_segments(row):
    if not row.segments:
        return curves.DEFAULT.segments
    segments = []
    start = (0., row.curve_start)
    for i, segment in enumerate(row.segments):
        end = (segment.end[0] if i + 1 < len(row.segments) else 1., segment.end[1])
        handles = () if segment.kind == 'LINEAR' else (tuple(segment.outgoing), tuple(segment.incoming))
        segments.append(curves.Segment(segment.kind, (start, *handles, end),
                                       segment.smooth_left, segment.smooth_right))
        start = end
    return tuple(segments)


def custom_curve(row):
    secondary = curve_segments(row.range_endpoint) if row.curve_ranged else None
    return curves.Curve(curve_segments(row), tuple(row.curve_output), row.curve_clamped, secondary)


def active_curve_endpoint(row):
    return row.range_endpoint if row.curve_ranged and row.graph_slot == 'SECONDARY' else row


def set_curve_segments(row, segments):
    row.segments.clear()
    row.curve_start = segments[0].points[0][1]
    for segment in segments:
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


def set_custom_curve(row, curve):
    set_curve_segments(row, curve.segments)
    if curve.secondary is not None:
        set_curve_segments(row.range_endpoint, curve.secondary)
    row.curve_ranged = curve.secondary is not None
    row.curve_output, row.curve_clamped = curve.output, curve.clamped


def graph_parameters(kind, endpoint):
    low, high = endpoint.graph_amplitude
    if kind == 'TRANSITION':
        return int(endpoint.graph_transition), low, high
    if kind == 'PERIODIC':
        return int(endpoint.graph_wave), endpoint.graph_frequency, endpoint.graph_phase, low, high
    return low, high, endpoint.graph_exponent


def set_graph_parameters(kind, endpoint, parameters):
    if kind == 'TRANSITION':
        index, low, high = parameters
        endpoint.graph_transition = str(index)
    elif kind == 'PERIODIC':
        index, endpoint.graph_frequency, endpoint.graph_phase, low, high = parameters
        endpoint.graph_wave = str(index)
    else:
        low, high, endpoint.graph_exponent = parameters
    endpoint.graph_amplitude = (low, high)


def scalar_graph(row):
    kind = row.falloff
    if kind in {'CONSTANT', 'IDENTITY'}:
        original = curves.decode_graph(bytes.fromhex(row.curve))
        original = original if original and original.kind == kind else None
        if kind == 'IDENTITY':
            # The identity function always evaluates distance. Preserve a saved range flag.
            return curves.ScalarGraph(kind, (), tuple(row.curve_output), row.curve_clamped,
                                      bool(original and original.ranged))
        high = row.graph_range_end if row.graph_ranged else (original.output[1] if original else 0.)
        clamped = row.curve_clamped if row.graph_ranged else bool(original and original.clamped)
        return curves.ScalarGraph(kind, (), (row.multiplier, high), clamped, row.graph_ranged)
    secondary = graph_parameters(kind, row.range_endpoint) if row.graph_ranged else None
    return curves.ScalarGraph(kind, graph_parameters(kind, row), tuple(row.curve_output),
                              row.curve_clamped, row.graph_ranged, secondary)


def set_scalar_graph(row, graph):
    row.curve_output, row.curve_clamped = graph.output, graph.clamped
    row.graph_ranged = graph.ranged
    if graph.kind == 'CONSTANT':
        row.multiplier, row.graph_range_end = graph.output
    elif graph.kind in curves.PAIRED_GRAPHS:
        set_graph_parameters(graph.kind, row, graph.parameters)
        if graph.secondary is not None:
            set_graph_parameters(graph.kind, row.range_endpoint, graph.secondary)
    row.range_initialized = graph.ranged
    row.graph_initialized = True


def influence(row):
    if not row.enabled:
        return None
    if row.falloff == 'CUSTOM':
        custom = custom_curve(row)
        original = bytes.fromhex(row.curve)
        curve = curves.encode(custom, original)
    elif row.falloff in curves.FIXED_GRAPHS:
        curve = curves.encode_graph(scalar_graph(row), bytes.fromhex(row.curve))
    elif row.falloff == 'IMPORTED':
        curve = bytes.fromhex(row.curve)
    else:
        curve = tags.falloff_curve(row.falloff, row.multiplier)
    return tags.Influence(tuple(row.values), curve)


def campaign_scoring(draft):
    if not draft.campaign_override:
        return tags.scoring.Scoring()
    return tags.scoring.Scoring(draft.campaign_par_score,
                                tuple((row.time, row.multiplier) for row in draft.campaign_bonuses))


def edit_for(context, path, root, *, include_unchanged=False, live_only=False):
    draft = draft_for(context.scene)
    if not draft or (draft.source, draft.root) != (str(path), str(root)):
        return None
    previous = baseline(draft.baseline)
    vehicle_catalogue = None
    if tags.world_references.object_catalogue(previous.environment_tags) is not None and draft.environment_tags_loaded:
        vehicle_catalogue = draft.multiplayer_object_types
    if live_only:
        previous = tags.live_settings(previous)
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
    campaign = campaign_scoring(draft) if previous.campaign_scoring is not None else None
    representations = player_representations.value(draft) if previous.player_representations is not None else None
    identifiers = (tags.MapIdentifiers(draft.campaign_id, draft.map_id, draft.map_name, draft.sound_mission_id)
                   if previous.identifiers is not None else None)
    environment = previous.environment_tags
    if environment is not None and draft.environment_tags_loaded:
        environment = tuple(getattr(draft, name) if saved is not None else None
                            for name, saved in zip(world_references.PROPERTIES, environment))
    profiles = ()
    if not live_only:
        environment, profiles = environment_profiles.apply_links(draft, world_references.PROPERTIES, environment)
    vehicle_set = draft.default_vehicle_set if previous.default_vehicle_set is not None else None
    required = draft.required_resources if previous.required_resources is not None else None
    flags = None
    if previous.map_flags is not None:
        mask = tags.map_flags.LIVE_MASK if live_only else tags.map_flags.MASK
        flags = sum(flag.mask for flag in tags.map_flags.FLAGS if flag.mask & mask and getattr(draft, flag.property))
    after = tags.validate(tags.Edit(previous, tags.Settings(height, players, objects, requisitions, catalogue, world,
                                                          campaign, representations, identifiers, vehicle_set,
                                                          environment, required, flags)))
    return tags.Edit(previous, after, vehicle_catalogue, profiles) if include_unchanged or after != previous else None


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
    load_identifiers = previous is None or previous.identifiers is None
    load_vehicle_set = previous is None or not draft.vehicle_set_loaded
    known_environment = (previous.environment_tags or ()) if previous and draft.environment_tags_loaded else ()
    load_environment = len(known_environment) < len(world_references.PROPERTIES)
    load_required_resources = previous is None or not draft.required_resources_loaded
    load_scenario_type = draft.scenario_type < 0
    load_map_flags = previous is None or not draft.map_flags_loaded
    load_scoring = previous is None or previous.campaign_scoring is None
    load_representations = previous is None or previous.player_representations is None
    if not (load_objects or load_requisitions or load_forge_compatibility or load_world or load_scoring
            or load_representations or load_identifiers or load_vehicle_set or load_environment or load_required_resources
            or load_map_flags or load_scenario_type):
        return
    if not discard and protects(context, path, root, reload):
        raise ValueError('Save scenario settings or confirm discarding the edits before reloading.')
    from . import save_history
    from ...tags.scenario_save_history import current as active_transaction, transaction
    scope = (nullcontext() if active_transaction() else
             transaction(save_history.floor_reads(context.scene, Path(path).resolve())))
    with scope, read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        settings = tags.read(doc)
        if load_vehicle_set or load_environment:
            prop = 'multiplayer_object_types'
            index = world_references.PROPERTIES.index(prop)
            catalogue = getattr(draft, prop) if index < len(known_environment) else settings.environment_tags[index]
            draft.vehicle_set_names = json.dumps(tags.vehicle_set_names(doc, catalogue or ''))
        draft.scenario_type = doc.scenario_type()
        draft.campaign_scenario = draft.scenario_type == 0 or settings.campaign_scoring.par_score is not None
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
    if load_identifiers:
        draft.campaign_id, draft.map_id, draft.map_name, draft.sound_mission_id = settings.identifiers
    if load_vehicle_set:
        draft.default_vehicle_set = settings.default_vehicle_set or ''
        draft.vehicle_set_loaded = True
    if load_environment:
        # Keep the earlier Blender values (including an explicit unlink) and
        # their original conflict checks while adding newly supported fields.
        added = len(known_environment)
        for prop, value in zip(world_references.PROPERTIES[added:], settings.environment_tags[added:]):
            setattr(draft, prop, value or '')
        settings = replace(settings, environment_tags=(*known_environment, *settings.environment_tags[added:]))
        draft.environment_tags_loaded = True
    if load_required_resources:
        draft.required_resources = settings.required_resources or ''
        draft.required_resources_loaded = True
    if load_map_flags:
        for flag in tags.map_flags.FLAGS:
            setattr(draft, flag.property, bool((settings.map_flags or 0) & flag.mask))
        draft.map_flags_loaded = True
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
            identifiers=settings.identifiers if load_identifiers else previous.identifiers,
            default_vehicle_set=settings.default_vehicle_set if load_vehicle_set else previous.default_vehicle_set,
            environment_tags=settings.environment_tags if load_environment else previous.environment_tags,
            required_resources=settings.required_resources if load_required_resources else previous.required_resources,
            map_flags=settings.map_flags if load_map_flags else previous.map_flags,
            campaign_scoring=settings.campaign_scoring if load_scoring else previous.campaign_scoring,
            player_representations=(settings.player_representations if load_representations
                                    else previous.player_representations)))
        dirty(context.scene)
        return
    draft.source, draft.root = identity
    draft.environment_profiles = '{}'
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
            elif row.falloff != 'LINEAR' and (graph := curves.decode_graph(entry.curve)) is not None:
                set_scalar_graph(row, graph)
                row.falloff = graph.kind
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
    previous_profiles = draft.environment_profiles
    previous_refs = {}
    for kind, edit in environment_profiles.drafts(draft).items():
        index = world_references.PROPERTIES.index(kind)
        if result.environment_tags is not None and result.environment_tags[index] == edit.destination:
            previous_refs[kind] = getattr(draft, kind)
    for kind in previous_refs:
        edit = environment_profiles.drafts(draft)[kind]
        setattr(draft, kind, edit.destination)
        environment_profiles.set_edit(draft, kind)
    draft.baseline = tags.encode(result)
    dirty(scene)

    def restore():
        draft.baseline = previous
        draft.environment_profiles = previous_profiles
        for kind, reference in previous_refs.items():
            setattr(draft, kind, reference)
        dirty(scene)
    return restore


def change_falloff(row, context):
    if row.falloff == 'CUSTOM' and not row.segments:
        set_custom_curve(row, curves.decode(bytes.fromhex(row.curve)) or curves.DEFAULT)
    elif row.falloff in curves.FIXED_GRAPHS and not row.graph_initialized:
        graph = curves.decode_graph(bytes.fromhex(row.curve))
        if graph and graph.kind == row.falloff:
            set_scalar_graph(row, graph)
    changed(row, context)


class NWO_SpawnCurveSegment(bpy.types.PropertyGroup):
    kind: bpy.props.EnumProperty(name='Interpolation', items=INTERPOLATION, update=changed)
    end: bpy.props.FloatVectorProperty(size=2, min=0., max=1., update=changed)
    outgoing: bpy.props.FloatVectorProperty(size=2, min=0., max=1., update=changed)
    incoming: bpy.props.FloatVectorProperty(size=2, min=0., max=1., update=changed)
    smooth_left: bpy.props.BoolProperty()
    smooth_right: bpy.props.BoolProperty()


def change_curve_range(row, context):
    if row.curve_ranged and not row.range_endpoint.segments:
        set_curve_segments(row.range_endpoint, curve_segments(row))
    changed(row, context)


def change_range(row, context):
    if row.graph_ranged and not row.range_initialized:
        if row.falloff in curves.PAIRED_GRAPHS:
            set_graph_parameters(row.falloff, row.range_endpoint, graph_parameters(row.falloff, row))
        elif row.falloff == 'CONSTANT':
            row.graph_range_end = row.multiplier
        row.range_initialized = True
    changed(row, context)


class SpawnGraphParameters:
    graph_amplitude: bpy.props.FloatVectorProperty(name='Amplitude', size=2, default=(1., 0.), update=changed)
    graph_transition: bpy.props.EnumProperty(name='Transition', items=tuple(
        (str(i), name, '') for i, name in enumerate(curves.TRANSITIONS)), default='3', update=changed)
    graph_wave: bpy.props.EnumProperty(name='Waveform', items=tuple(
        (str(i), name, '') for i, name in enumerate(curves.PERIODIC_FUNCTIONS)), default='2', update=changed)
    graph_frequency: bpy.props.FloatProperty(name='Frequency', default=1., update=changed)
    graph_phase: bpy.props.FloatProperty(name='Phase', default=0., update=changed)
    graph_exponent: bpy.props.FloatProperty(name='Exponent', default=2., update=changed)


class SpawnCurvePoints:
    curve_start: bpy.props.FloatProperty(name='Starting Multiplier', default=1., min=0., max=1., update=changed)
    segment_index: bpy.props.IntProperty(min=0)


class NWO_SpawnRangeEndpoint(SpawnGraphParameters, SpawnCurvePoints, bpy.types.PropertyGroup):
    segments: bpy.props.CollectionProperty(type=NWO_SpawnCurveSegment)


class ScalarFalloffParameters:
    falloff: bpy.props.EnumProperty(name='Falloff Function', items=falloffs, update=change_falloff)
    multiplier: bpy.props.FloatProperty(name='Multiplier', default=1., soft_min=0., soft_max=1., update=changed)
    has_imported_curve: bpy.props.BoolProperty()
    curve: bpy.props.StringProperty()
    curve_ranged: bpy.props.BoolProperty(name='Use Range Input', update=change_curve_range,
        description='Blend two custom curves using the range input supplied by the engine')
    curve_output: bpy.props.FloatVectorProperty(name='Output Range', size=2, default=(0., 1.), update=changed)
    curve_clamped: bpy.props.BoolProperty(name='Clamp Output', default=True, update=changed)
    graph_ranged: bpy.props.BoolProperty(name='Use Range Input', update=change_range,
        description='Interpolate between the two endpoints using the range argument supplied by the engine')
    range_initialized: bpy.props.BoolProperty(options={'HIDDEN'})
    graph_range_end: bpy.props.FloatProperty(name='Multiplier at Range 1', default=1., update=changed)
    graph_slot: bpy.props.EnumProperty(name='Range Endpoint', items=(
        ('PRIMARY', 'Range 0', 'Edit the first function'), ('SECONDARY', 'Range 1', 'Edit the second function')))
    graph_initialized: bpy.props.BoolProperty(options={'HIDDEN'})


class NWO_SpawnPlayerInfluence(SpawnGraphParameters, SpawnCurvePoints, ScalarFalloffParameters, bpy.types.PropertyGroup):
    enabled: bpy.props.BoolProperty(name='Override Global Settings', update=changed)
    values: bpy.props.FloatVectorProperty(size=5, update=changed)
    segments: bpy.props.CollectionProperty(type=NWO_SpawnCurveSegment)
    range_endpoint: bpy.props.PointerProperty(type=NWO_SpawnRangeEndpoint)


class NWO_SpawnObjectInfluence(bpy.types.PropertyGroup):
    uid: bpy.props.StringProperty()
    path: bpy.props.StringProperty(update=changed)
    values: bpy.props.FloatVectorProperty(size=4, update=changed)


class NWO_SpawnObjectTable(bpy.types.PropertyGroup):
    rows: bpy.props.CollectionProperty(type=NWO_SpawnObjectInfluence)
    index: bpy.props.IntProperty(default=-1)


class NWO_CampaignTimeBonus(bpy.types.PropertyGroup):
    time: bpy.props.FloatProperty(name='Time Limit (min)', soft_min=0., update=changed,
        description='Reach uses the first limit greater than the completion time')
    multiplier: bpy.props.FloatProperty(name='Score Multiplier', soft_min=0., default=1., update=changed)


class NWO_SpawnSettings(bpy.types.PropertyGroup):
    __annotations__ = {
        flag.property: bpy.props.BoolProperty(name=flag.label, description=flag.description, update=changed)
        for flag in tags.map_flags.FLAGS
    }

    map_flags_loaded: bpy.props.BoolProperty(options={'HIDDEN'})
    campaign_id: bpy.props.IntProperty(name='Campaign ID', update=changed)
    map_id: bpy.props.IntProperty(name='Map ID', update=changed)
    map_name: bpy.props.StringProperty(name='Map Name', update=changed,
        description='Scenario name used to associate external resources with this map')
    sound_mission_id: bpy.props.IntProperty(name='Sound Permutation Mission ID', min=-32768, max=32767, update=changed)
    default_vehicle_set: bpy.props.StringProperty(name='Default Vehicle Set', update=changed,
        description='Vehicle remapping used when the game variant selects Map Default',
        search=vehicle_set_matches, search_options={'SUGGESTION'})
    vehicle_set_loaded: bpy.props.BoolProperty(options={'HIDDEN'})
    vehicle_set_names: bpy.props.StringProperty(options={'HIDDEN'})
    environment_tags_loaded: bpy.props.BoolProperty(options={'HIDDEN'})
    interpolators: bpy.props.StringProperty()
    game_performance: bpy.props.StringProperty()
    render_performance: bpy.props.StringProperty()
    required_resources: bpy.props.StringProperty()
    required_resources_loaded: bpy.props.BoolProperty(options={'HIDDEN'})
    screen_effect: bpy.props.StringProperty()
    ambient_occlusion: bpy.props.StringProperty()
    atmosphere: bpy.props.StringProperty()
    environment_profiles: bpy.props.StringProperty(default='{}', options={'HIDDEN'})
    camera_effects: bpy.props.StringProperty()
    sound_effects: bpy.props.StringProperty()
    multiplayer_object_types: bpy.props.StringProperty()
    variant_globals: bpy.props.StringProperty()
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
    show_world_guide: bpy.props.BoolProperty(name='Show World Guides', update=spawn_viewport.redraw)
    world_guide_size: bpy.props.FloatProperty(name='Guide Size (WU)', default=8., min=.1, soft_max=128.,
        update=spawn_viewport.redraw)
    world_guide_in_front: bpy.props.BoolProperty(name='In Front', update=spawn_viewport.redraw)
    campaign_scenario: bpy.props.BoolProperty(options={'HIDDEN'})
    scenario_type: bpy.props.IntProperty(default=-1, options={'HIDDEN'})
    campaign_override: bpy.props.BoolProperty(name='Override Campaign Scoring', update=changed)
    campaign_par_score: bpy.props.FloatProperty(name='Par Score', soft_min=0., update=changed)
    campaign_bonuses: bpy.props.CollectionProperty(type=NWO_CampaignTimeBonus)
    campaign_bonus_index: bpy.props.IntProperty(default=-1)
    campaign_preview_minutes: bpy.props.FloatProperty(name='Completion Time (min)', default=10.,
        min=0., soft_max=120., precision=3)
    campaign_preview_subtotal: bpy.props.IntProperty(name='Score Before Time Bonus', default=1000,
        min=0, soft_max=100000)
    player_override: bpy.props.BoolProperty(options={'HIDDEN'})
    player_slots: bpy.props.CollectionProperty(type=player_representations.NWO_PlayerRepresentation)
    player_slot: bpy.props.EnumProperty(items=tuple((str(i), name, '') for i, name in enumerate(tags.representations.ROLES)))
    use_reset_height: bpy.props.BoolProperty(name='Game Object Reset Height', update=changed)
    reset_height: bpy.props.FloatProperty(name='Height (WU)', update=changed,
        description='World Z below which supported game objects reset. A height of zero disables the check')
    role: bpy.props.EnumProperty(name='Influence Source', items=ROLES, update=spawn_viewport.redraw)
    show_influence_guide: bpy.props.BoolProperty(name='Show Influence Guide',
        description='Draw the authored radii and height offsets around the guide origin', update=spawn_viewport.redraw)
    influence_origin_pinned: bpy.props.BoolProperty(options={'HIDDEN'})
    influence_origin: bpy.props.FloatVectorProperty(size=3, options={'HIDDEN'})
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


CURVE_ACTIONS = (
    ('SPLIT', 'Insert Point on Curve', 'Keep the shape of a linear or ordinary spline segment'),
    ('SPLIT_LINEAR', 'Split into Straight Segments', 'Replace this segment with two straight segments'),
    ('MERGE', 'Remove Point', 'Replace the two segments at the selected end point with a straight segment'),
    ('MERGE_TANGENTS', 'Join with End Tangents', 'Remove the shared point and keep the slopes at the outer ends'),
)


def edit_segment(row, action, *, extended_handles=False):
    endpoint = active_curve_endpoint(row)
    segments = list(curve_segments(endpoint))
    index = endpoint.segment_index
    if not 0 <= index < len(segments):
        raise ValueError('Select a curve segment.')
    first = segments[index]
    inserting = action in {'SPLIT', 'SPLIT_LINEAR'}
    straightening = action == 'SPLIT_LINEAR' or (inserting and first.kind == 'BIASED')
    if inserting:
        if len(segments) == curves.LIMIT:
            raise ValueError('The curve already has four segments.')
        segments[index:index + 1] = curves.split_segment(first, straighten=straightening)
    else:
        if index + 1 == len(segments):
            raise ValueError('Select a segment ending at an interior point.')
        second = segments[index + 1]
        joined = (curves.join_with_end_tangents(first, second) if action == 'MERGE_TANGENTS'
                  else curves.Segment('LINEAR', (first.points[0], second.points[-1])))
        segments[index:index + 2] = (joined,)
    if straightening or action == 'MERGE':
        if index:
            segments[index - 1] = replace(segments[index - 1], smooth_right=False)
        following = index + (2 if inserting else 1)
        if following < len(segments):
            segments[following] = replace(segments[following], smooth_left=False)
    curves.validate_segments(segments, extended_handles=extended_handles)
    set_curve_segments(endpoint, segments)


class NWO_OT_EditSpawnCurve(bpy.types.Operator):
    bl_idname = 'nwo.edit_spawn_curve'
    bl_label = 'Edit Spawn Falloff Curve'
    bl_options = {'UNDO', 'INTERNAL'}
    action: bpy.props.EnumProperty(items=CURVE_ACTIONS)

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        if not draft or len(draft.players) != len(tags.PLAYERS):
            return False
        row = draft.players[int(draft.role)]
        return row.enabled and row.falloff == 'CUSTOM'

    def execute(self, context):
        draft = draft_for(context.scene)
        try:
            edit_segment(draft.players[int(draft.role)], self.action)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_MT_SplitSpawnSpline(bpy.types.Menu):
    bl_idname = 'NWO_MT_split_spawn_spline'
    bl_label = 'Split Spawn Spline'

    def draw(self, context):
        for action, label in (('SPLIT', 'Insert Point on Spline'), ('SPLIT_LINEAR', 'Split into Straight Segments')):
            self.layout.operator('nwo.edit_spawn_curve', text=label).action = action


class NWO_MT_JoinSpawnSpline(bpy.types.Menu):
    bl_idname = 'NWO_MT_join_spawn_spline'
    bl_label = 'Remove Spawn Curve Point'

    def draw(self, context):
        for action, label in (('MERGE_TANGENTS', 'Join with End Tangents'), ('MERGE', 'Join with Straight Segment')):
            self.layout.operator('nwo.edit_spawn_curve', text=label).action = action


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
        layout.label(text=f'Under {item.time:g} min', icon='TIME')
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
            self.draw_completion_preview(layout, context, draft)
        from .ai_authoring import live_controller
        controller = live_controller(context)
        sampler = controller.spawn_settings if controller else None
        if sampler and sampler.identity == (draft.source, draft.root) and sampler.error:
            layout.label(text=sampler.error, icon='ERROR')
            layout.operator('nwo.edit_spawn_influence', text='Retry Scenario Settings',
                            icon='FILE_REFRESH').action = 'RETRY'

    @staticmethod
    def draw_completion_preview(layout, context, draft):
        header, body = layout.panel('foundry_campaign_completion_preview', default_closed=True)
        header.label(text='Completion Score Preview')
        if body is None:
            return
        body.prop(draft, 'campaign_preview_minutes')
        body.prop(draft, 'campaign_preview_subtotal')
        insertion = context.scene.nwo_halo_launcher.insertion_point_index
        try:
            result = tags.scoring.preview_completion(campaign_scoring(draft), draft.campaign_preview_minutes,
                                                     draft.campaign_preview_subtotal, insertion_point=insertion)
        except ValueError as exc:
            body.label(text=str(exc), icon='ERROR')
            return
        if insertion > 0:
            body.label(text=f'No time bonus at insertion point {insertion}', icon='INFO')
        elif result.threshold is not None:
            body.label(text=f'{result.multiplier:g}× time bonus under {result.threshold:g} min', icon='TIME')
        else:
            body.label(text='No qualifying time bonus', icon='TIME')
        body.label(text=f'Projected Score  {result.score:,}')


class NWO_PT_WorldSettings(bpy.types.Panel):
    bl_label = 'World Settings'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return bool(workspaces.mode(context.workspace) == 'MISSION' and draft and draft.source and draft.baseline
                    and baseline(draft.baseline).world is not None)

    def draw(self, context):
        draft = draft_for(context.scene)
        saved = baseline(draft.baseline)
        spawn_viewport.draw_world_controls(self.layout, draft)
        if saved.identifiers is not None:
            header, body = self.layout.panel('foundry_scenario_identifiers', default_closed=True)
            header.label(text='Map Identifiers')
            if body:
                for name in ('campaign_id', 'map_id', 'map_name', 'sound_mission_id'):
                    body.prop(draft, name)
        if saved.map_flags is not None:
            header, body = self.layout.panel('foundry_scenario_map_flags', default_closed=True)
            header.label(text='Map Flags')
            if body:
                for timing, title in (('LIVE', 'Live Preview'), ('STARTUP', 'On Map Load'), ('BUILD', 'Build Options')):
                    section = body.column()
                    section.label(text=title)
                    for flag in tags.map_flags.FLAGS:
                        if flag.timing == timing:
                            section.prop(draft, flag.property)
        if draft.environment_tags_loaded:
            world_references.draw(self.layout, draft)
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
                fields.prop(influence, 'graph_ranged')
                fields.prop(influence, 'multiplier', text='Multiplier at Range 0' if influence.graph_ranged else 'Multiplier')
                if influence.graph_ranged:
                    fields.prop(influence, 'graph_range_end')
                    fields.prop(influence, 'curve_clamped')
            elif influence.falloff == 'IDENTITY':
                self.draw_output(fields, influence)
            elif influence.falloff == 'CUSTOM':
                curve_error = self.draw_curve(box, influence)
            elif influence.falloff in curves.PAIRED_GRAPHS:
                fields.prop(influence, 'graph_ranged')
                endpoint = influence
                if influence.graph_ranged:
                    fields.prop(influence, 'graph_slot', expand=True)
                    if influence.graph_slot == 'SECONDARY':
                        endpoint = influence.range_endpoint
                if influence.falloff == 'TRANSITION':
                    fields.prop(endpoint, 'graph_transition')
                elif influence.falloff == 'EXPONENT':
                    fields.prop(endpoint, 'graph_exponent')
                else:
                    fields.prop(endpoint, 'graph_wave')
                    fields.prop(endpoint, 'graph_frequency')
                    fields.prop(endpoint, 'graph_phase')
                amplitude = fields.row(align=True)
                amplitude.prop(endpoint, 'graph_amplitude', index=0, text='Amplitude Min')
                amplitude.prop(endpoint, 'graph_amplitude', index=1, text='Max')
                self.draw_output(fields, influence)
            if not curve_error:
                from . import spawn_curve_preview
                spawn_curve_preview.draw(layout, influence)
        elif draft.defaults_error:
            box.label(text=draft.defaults_error, icon='INFO')
        spawn_viewport.draw_controls(layout, context, draft)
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
    def draw_output(box, influence):
        box.prop(influence, 'curve_clamped')
        output = box.row(align=True)
        output.prop(influence, 'curve_output', index=0, text='Output at 0')
        output.prop(influence, 'curve_output', index=1, text='Output at 1')

    @classmethod
    def draw_curve(cls, box, influence, *, operator='nwo.edit_spawn_curve', menus=True, extended_handles=False):
        cls.draw_output(box, influence)
        box.prop(influence, 'curve_ranged')
        if influence.curve_ranged:
            box.prop(influence, 'graph_slot', expand=True)
        endpoint = active_curve_endpoint(influence)
        box.prop(endpoint, 'curve_start')
        index = endpoint.segment_index
        count = len(endpoint.segments)
        rows = box.row()
        rows.template_list('NWO_UL_SpawnCurveSegments', 'spawn_curve', endpoint, 'segments',
                           endpoint, 'segment_index', rows=max(2, count))
        controls = rows.column(align=True)
        add = controls.row()
        add.enabled = 0 <= index < count < curves.LIMIT
        kind = endpoint.segments[index].kind if 0 <= index < count else 'LINEAR'
        if kind == 'SPLINE' and menus:
            add.menu('NWO_MT_split_spawn_spline', text='', icon='ADD')
        else:
            add.operator(operator, text='', icon='ADD').action = 'SPLIT_LINEAR' if kind == 'BIASED' else 'SPLIT'
        remove = controls.row()
        remove.enabled = 0 <= index < count - 1
        pair = {kind, endpoint.segments[index + 1].kind} if 0 <= index < count - 1 else set()
        if 'SPLINE' in pair and 'BIASED' not in pair and menus:
            remove.menu('NWO_MT_join_spawn_spline', text='', icon='REMOVE')
        else:
            action = 'MERGE_TANGENTS' if 'SPLINE' in pair and 'BIASED' not in pair else 'MERGE'
            remove.operator(operator, text='', icon='REMOVE').action = action
        if 0 <= index < count:
            segment = endpoint.segments[index]
            box.prop(segment, 'kind')
            end = box.row(align=True)
            if index + 1 < count:
                end.prop(segment, 'end', index=0, text='End Distance')
            end.prop(segment, 'end', index=1, text='End Multiplier')
            if segment.kind != 'LINEAR':
                for name, label in (('outgoing', 'Start Handle'), ('incoming', 'End Handle')):
                    box.label(text=label)
                    handle = box.row(align=True)
                    handle.prop(segment, name, index=0, text='Distance')
                    handle.prop(segment, name, index=1, text='Multiplier')
        try:
            curves.validate(custom_curve(influence), extended_handles=extended_handles)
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


CLASSES = (NWO_SpawnCurveSegment, NWO_SpawnRangeEndpoint, NWO_SpawnPlayerInfluence, NWO_SpawnObjectInfluence, NWO_SpawnObjectTable,
           *requisition_palette.CLASSES, *forge.CLASSES, *player_representations.CLASSES,
           NWO_CampaignTimeBonus, world_references.NWO_OT_ScenarioEnvironmentTag,
           world_references.NWO_OT_InspectEnvironmentProfile, world_references.NWO_OT_InspectPerformanceThrottles,
           world_references.NWO_OT_InspectCacheResources,
           *world_interpolators.CLASSES, *world_sound_effects.CLASSES, *multiplayer_catalogues.classes,
           *environment_profiles.classes,
           multiplayer_metadata.NWO_OT_ExportMultiplayerMetadata,
           NWO_SpawnSettings, NWO_OT_SpawnInfluenceTag, NWO_OT_EditSpawnInfluence, NWO_OT_EditSpawnCurve,
           NWO_MT_SplitSpawnSpline, NWO_MT_JoinSpawnSpline, NWO_UL_SpawnCurveSegments,
           NWO_OT_EditCampaignTimeBonus, NWO_UL_CampaignTimeBonuses,
           NWO_PT_CampaignScoring,
           NWO_PT_WorldSettings, NWO_PT_SpawnSettings, requisition_palette.NWO_PT_RequisitionPalette,
           forge.NWO_PT_ForgeCatalogue)


def register():
    from . import screen_falloffs
    for cls in (*CLASSES, *screen_falloffs.classes):
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_spawn_settings = bpy.props.PointerProperty(type=NWO_SpawnSettings)
    spawn_viewport.register()


def unregister():
    from . import screen_falloffs, spawn_curve_preview
    multiplayer_metadata.cleanup()
    spawn_curve_preview.clear()
    spawn_viewport.unregister()
    del bpy.types.Scene.nwo_spawn_settings
    for cls in reversed((*CLASSES, *screen_falloffs.classes)):
        bpy.utils.unregister_class(cls)
    baseline.cache_clear()
