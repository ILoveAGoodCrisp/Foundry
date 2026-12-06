"""Bounded Blender sampling for the Reach Sapien authoring worker.

Authored choices stay in Blender; attachment preview poses are derived. RNA is sampled on the main thread; native
reads/transactions and tag validation run on the existing serialized worker.
"""
from collections import Counter
from concurrent.futures import CancelledError
from pathlib import Path
import json
import time

from ..game import sapien_authoring as authoring
from ..game.object_transform import key, same_pose
from ..game.sapien_edit_status import Phase, Readiness, ReloadRequired, Status, issue
from ..scenario_object_identity import ObjectIdentifier
from ..tags import scenario_mission_dialogue as dialogue_tags, scenario_performances as performance_tags


LIGHT_GROUPS_PENDING = 'Finish syncing device groups before applying light assignments.'

# Feature name, diagnostics label and result key on the serialized worker.
FEATURES = {
    'placements': ('Scenario objects', 'placement_error'),
    'transforms': ('Object transforms', 'transform_error'),
    'ai': ('AI placements', 'ai_error'),
    'squad_action': ('Squad playtest', 'action_error'),
    'objectives': ('AI objectives', 'objective_error'),
    'navigation': ('AI navigation', 'navigation_error'),
    'jumps': ('Jump and climb hints', 'jump_error'),
    'outline_hints': ('Outline hints', 'outline_error'),
    'air_hints': ('Flight and spline hints', 'air_error'),
    'patrols': ('AI patrols', 'patrol_error'),
    'cues': ('AI cues', 'cue_error'),
    'triggers': ('Trigger volumes', 'trigger_error'),
    'clusters': ('Clusters and acoustics', 'cluster_error'),
    'zone_sets': ('Zone sets', 'zone_set_error'),
    'designer_zones': ('Designer zones', 'designer_error'),
    'script_points': ('Script points', 'script_point_error'),
    'mission': ('Mission markers', 'mission_error'),
    'mission_dialogue': ('Mission dialogue', 'mission_dialogue_error'),
    'titles': ('Cutscene titles', 'title_error'),
    'performances': ('Performances', 'performance_error'),
    'players': ('Player starts and profiles', 'player_error'),
    'locations': ('Named locations', 'location_error'),
    'spawn_settings': ('Spawn settings', 'spawn_settings_error'),
    'scavenger': ('Scavenger placements', 'scavenger_error'),
    'decals': ('Decals', 'decal_error'),
    'decorators': ('Decorators', 'decorator_error'),
    'flocks': ('Flocks', 'flock_error'),
    'neuticles': ('Particle emitters', 'neuticle_error'),
    'lights': ('Light volumes', 'light_error'),
    'cubemaps': ('Cubemaps', 'cubemap_error'),
    'airprobes': ('Airprobes', 'airprobe_error'),
    'skies': ('Skies', 'sky_error'),
    'wetness': ('Wetness', 'wetness_error'),
    'boundaries': ('Soft surface settings', 'boundary_error'),
    'ceilings': ('Ceiling collision', 'ceiling_error'),
}


def marker_identity(ob):
    try:
        identifier = ObjectIdentifier.decode(ob.nwo.scenario_object_identifier)
        return identifier.key if identifier else ('missing', ob.session_uid)
    except ValueError:
        return 'invalid', ob.session_uid  # Sampling reports the invalid ID.


def changed(scene=None):
    from . import game_view
    view = game_view._live
    controller = getattr(view, 'sapien_sync', None)
    if controller is not None and (scene is None or scene == view.scene):
        controller.dirty = True


class Controller:
    def __init__(self, view):
        self.view = view
        self.session = view.session
        self.future = None
        self.readiness = Readiness()
        self.dirty = True
        self.baseline = None
        self.next_tick = self.next_scan = 0.
        self.changed_objects = set()
        self.samples = {}
        self.markers = {}
        self.marker_uids = {}
        self.placement_signature = {}
        self.duplicates = set()
        self.physics_moves = {}
        self.physics_dragging = self.restoring_poses = False
        self.closed = self.failed = False
        self.status = ''
        self.objective_error = ''
        self.root = Path(self.session.project_path) / 'tags'
        self.source = view.map[0].replace('\\', '/') + '.scenario'
        from .game_view_sapien_ai import Sampler
        self.ai = Sampler(self)
        from .game_view_sapien_navigation import Sampler as NavigationSampler
        self.navigation = NavigationSampler(self)
        from .game_view_sapien_jump_hints import OutlineSampler, Sampler as JumpSampler
        self.jumps = JumpSampler(self)
        self.outline_hints = OutlineSampler(self)
        from .game_view_sapien_script_points import Sampler as ScriptPointSampler
        self.script_points = ScriptPointSampler(self)
        from .game_view_sapien_mission import Sampler as MissionSampler
        self.mission = MissionSampler(self)
        from .game_view_sapien_mission_dialogue import Sampler as MissionDialogueSampler
        self.mission_dialogue = MissionDialogueSampler(self)
        from .game_view_sapien_titles import Sampler as TitleSampler
        self.titles = TitleSampler(self)
        from .game_view_sapien_performances import Sampler as PerformanceSampler
        self.performances = PerformanceSampler(self)
        from .game_view_sapien_players import Sampler as PlayerSampler
        self.players = PlayerSampler(self)
        from .game_view_sapien_decals import Sampler as DecalSampler
        self.decals = DecalSampler(self)
        from .game_view_sapien_decorators import Sampler as DecoratorSampler
        self.decorators = DecoratorSampler(self)
        from .game_view_sapien_flocks import Sampler as FlockSampler
        self.flocks = FlockSampler(self)
        from .game_view_sapien_neuticles import Sampler as NeuticleSampler
        self.neuticles = NeuticleSampler(self)
        from .scenario import lights
        self.lights = NeuticleSampler(self, lights, 'Light volumes')
        from .game_view_sapien_cubemaps import Sampler as CubemapSampler
        self.cubemaps = CubemapSampler(self)
        from .game_view_sapien_airprobes import Sampler as AirprobeSampler
        self.airprobes = AirprobeSampler(self)
        from .game_view_sapien_boundaries import Sampler as BoundarySampler
        self.boundaries = BoundarySampler(self)
        from .game_view_sapien_scavenger import Sampler as ScavengerSampler
        self.scavenger = ScavengerSampler(self)
        from .game_view_sapien_named_locations import Sampler as LocationSampler
        self.locations = LocationSampler(self)
        from .game_view_sapien_spawn_settings import Sampler as SpawnSettingsSampler
        self.spawn_settings = SpawnSettingsSampler(self)
        from .scenario.skies import Sampler as SkySampler
        self.skies = SkySampler(self)
        from .game_view_sapien_wetness import Sampler as WetnessSampler
        self.wetness = WetnessSampler(self)
        from .game_view_sapien_zone_sets import Sampler as ZoneSetSampler
        self.zone_sets = ZoneSetSampler(self)
        from .game_view_sapien_designer_zones import Sampler as DesignerSampler
        self.designer_zones = DesignerSampler(self)
        from .game_view_sapien_patrols import Sampler as PatrolSampler
        self.patrols = PatrolSampler(self)
        from .game_view_sapien_air_hints import Sampler as AirSampler
        self.air_hints = AirSampler(self)
        from .game_view_sapien_cues import Sampler as CueSampler
        self.cues = CueSampler(self)
        from .game_view_sapien_triggers import Sampler as TriggerSampler
        self.triggers = TriggerSampler(self)
        from .game_view_sapien_clusters import Sampler as ClusterSampler
        self.clusters = ClusterSampler(self)
        from .game_view_sapien_objects import Sampler as ObjectSampler
        self.placements = ObjectSampler(self)
        from .scenario.attachments import Preview
        self.attachments = Preview(self)
        # Preserve acknowledged baselines across viewport/workspace changes.
        self.state = getattr(self.session, 'sapien_authoring_state', None)
        if self.state is None:
            self.state = self.session.sapien_authoring_state = {}
        state, session, root, source = self.state, self.session, self.root, self.source
        def bind(client, deadline):
            if 'objects' not in state: state['objects'] = authoring.Objects(session, root, source)
            state['objects'].check()
            # Capture the loaded tag's baseline before subsequent saves or
            # delayed opening of the objective browser can change disk data.
            if 'objectives' not in state: state['objectives'] = authoring.Objectives(session, root, source)
            state['objectives'].check()
            if 'interpolator_reference' not in state:
                from ..tags import scenario_interpolators, scenario_world_references
                path = scenario_world_references.read_reference(state['objectives'].document, 'interpolators')
                state['interpolator_reference'] = path, scenario_interpolators.file_stamp(root, path)
            if 'sound_effect_reference' not in state:
                from ..tags import scenario_sound_effects, scenario_world_references
                document = state['objectives'].document
                try:
                    path = scenario_world_references.read_reference(document, 'sound effect collection') or scenario_sound_effects.project_default(document)
                    state['sound_effect_reference'] = path, scenario_sound_effects.stamp(root, path)
                except (OSError, ValueError):
                    state['sound_effect_reference'] = '', None
            from ..game.sapien_objects import Placements as ObjectPlacements
            if 'placements' not in state: state['placements'] = ObjectPlacements(session, root, source, state['objectives'], state['objects'])
            state['placements'].check()
            from ..game.sapien_ai import Placements
            if 'ai' not in state: state['ai'] = Placements(session, root, source, state['objectives'])
            state['ai'].check()
            from ..game.sapien_navigation import Navigation
            if 'navigation' not in state: state['navigation'] = Navigation(session, root, source, state['objectives'])
            state['navigation'].check()
            from ..game.sapien_cues import Cues
            if 'cues' not in state:state['cues']=Cues(session,root,source,deadline)
            from ..game.sapien_triggers import Triggers
            try:
                if 'triggers' not in state:
                    state['triggers'] = Triggers(session, root, source, state['objectives'], deadline)
                state['triggers'].check()
            except (OSError, ValueError) as exc:
                state['trigger_bind_error'] = issue(exc, 'Trigger volumes pending: ')
            else:
                state.pop('trigger_bind_error', None)
            from ..game.sapien_clusters import Clusters
            if 'clusters' not in state: state['clusters'] = Clusters(session, root, source, state['objectives'])
            state['clusters'].check()
            return {'trigger_bind_error': state.get('trigger_bind_error', '')}
        # The first bind reads all authored placement and navigation rows.
        # Larger scenarios can take longer than a single edit transaction.
        self.submit(bind, timeout=60)

    def submit(self, operation, *, timeout, features=(), preview=False):
        # Native resource loading runs on Sapien's editor thread and may stop
        # producing frames. Keep its last frame until the operation's deadline,
        # with a short allowance for the renderer to resume afterwards.
        self.frame_wait_until = time.monotonic() + timeout + 2.
        self.job_features = tuple(features)
        self.job_generation = self.readiness.begin(self.job_features)
        self.job_is_preview = preview
        try:
            self.future = self.session._submit_operation(operation, timeout=timeout)
        except ConnectionError as exc:
            self.fail(exc)

    def fail(self, exc):
        self.failed = True
        connected = self.session.info().state == 'connected'
        if (connected and getattr(self.session.process, 'sapien_sync_uncertain', False)
                and not isinstance(exc, (ConnectionError, TimeoutError, ReloadRequired))):
            exc = ReloadRequired(f'Relaunch Sapien Live View to recover the interrupted edit. {exc}')
        self.readiness.fail(exc, connected=connected)
        self.status = f'Live authoring paused: {exc}'

    @property
    def authoring_busy(self):
        """Preview reads can overlap a save of an acknowledged Blender draft."""
        return self.future is not None and not self.job_is_preview

    def save_readiness(self, feature, matches):
        if feature == 'objectives':
            return self.readiness.for_save(busy=self.authoring_busy, settled=not self.dirty,
                                           matches=matches, error=self.objective_error)
        sampler = getattr(self, feature)
        return self.readiness.for_save(busy=self.authoring_busy,
                                       settled=not sampler.dirty, matches=matches, error=sampler.error)

    def issues(self):
        """A cached diagnostic snapshot. UI drawing performs no game queries."""
        return tuple((name, entry) for name, entry in self.readiness.features.items() if entry.actionable)

    def restore_previews(self, context):
        try:
            self.attachments.restore(context, self.view.scene)
            if context.scene == self.view.scene and context.view_layer:
                self.navigation.clear_preview(context)
                from .scenario import cue_frames, cues
                cue_frames.restore(cues.draft_for(context.scene))
                from .scenario import script_point_frames, script_points
                script_point_frames.restore_saved(script_points.draft_for(context.scene))
        except ReferenceError:
            pass  # Blender may have disposed the old scene during a file load.

    def close(self):
        self.closed = True
        self.decorators.cancel_sync()
        self.decorators.cancel_rebuild()
        if self.future is not None: self.future.cancel()
        import bpy
        self.restore_previews(bpy.context)
        if writer := self.state.get('performances'):
            try:
                self.session._submit_operation(lambda client, deadline: writer.playback('STOP', None, client, deadline), timeout=8)
            except ConnectionError:
                pass

    def restore(self):
        self.readiness.invalidate()
        self.objective_error = ''
        if not self.failed:
            self.status = ''
        self.dirty = True
        self.next_scan = self.next_tick = 0.
        self.samples.clear()
        self.markers = {}
        self.marker_uids = {}
        self.physics_moves = {}
        self.restoring_poses = True
        self.ai.restore()
        self.navigation.restore()
        self.jumps.restore()
        self.outline_hints.restore()
        self.script_points.restore()
        self.mission.restore()
        self.titles.restore()
        self.mission_dialogue.restore()
        self.performances.restore()
        self.players.restore()
        self.decals.restore()
        self.decorators.restore()
        self.flocks.restore()
        self.neuticles.restore()
        self.lights.restore()
        self.cubemaps.restore()
        self.airprobes.restore()
        self.boundaries.restore()
        self.scavenger.restore()
        self.locations.restore()
        self.spawn_settings.restore()
        self.skies.restore()
        self.wetness.restore()
        self.zone_sets.restore()
        self.designer_zones.restore()
        self.patrols.restore()
        self.air_hints.restore()
        self.cues.restore()
        self.triggers.restore()
        self.clusters.restore()
        self.placements.restore()
        import bpy
        self.attachments.restore(bpy.context, self.view.scene)

    def tick(self, context):
        if self.closed or self.failed: return
        wake_physics = context.window_manager.nwo_haloscript.transform.wake_physics_after_transform
        self.physics_dragging = False
        if wake_physics:
            from .haloscript_transform import transforming
            self.physics_dragging = transforming(context)
        if not wake_physics and self.physics_moves:
            self.physics_moves = {}
        if getattr(self.session,'script_compile_busy',False):return
        if self.future is not None:
            if not self.future.done(): return
            future, self.future = self.future, None
            self.frame_wait_until = min(self.frame_wait_until, time.monotonic() + 2.)
            try:
                result = future.result()
                if getattr(self.session.process, 'sapien_sync_uncertain', False):
                    from ..game.sapien_sync_native import require_ready
                    require_ready(self.session.process)
                if isinstance(result, dict) and 'decorator_rebuild' in result:
                    self.decorators.finish_rebuild(result['decorator_rebuild'])
                    if context.screen:
                        for area in context.screen.areas:area.tag_redraw()
                if isinstance(result, dict) and 'trigger_bind_error' in result:
                    self.readiness.connection = Status(Phase.READY)
                    self.status = self.triggers.error = result['trigger_bind_error']
                    if self.triggers.error:
                        self.readiness.block('triggers', self.triggers.error)
                errors = ({name: result.get(FEATURES[name][1]) for name in self.job_features}
                          if isinstance(result, dict) else {})
                if 'ceilings' in errors and result.get('ceiling_serial') != self.boundaries.serial:
                    errors['ceilings'] = 'Waiting for the latest ceiling collision edit.'
                if not self.readiness.finish(self.job_generation, self.job_features, errors):
                    return
                if isinstance(result, dict) and 'status' in result:
                    self.status = result['status']
                    if result.get('objective_error') is not None:self.objective_error=result['objective_error']
                    if result.get('ai_submitted'):
                        self.ai.acknowledged(result['ai_ids'], result['ai_error'], result['action_error'])
                    if result.get('actor_frame') is not None:
                        self.ai.frame_actors(context, *result['actor_frame'])
                    if result.get('retry_ai'):self.ai.dependencies_changed()
                    self.navigation.error = result.get('navigation_error', '')
                    self.jumps.error = result.get('jump_error', '')
                    self.outline_hints.error = result.get('outline_error', '')
                    self.script_points.error = result.get('script_point_error', '')
                    self.mission.error = result.get('mission_error', '')
                    self.titles.error = result.get('title_error', '')
                    self.mission_dialogue.error = result.get('mission_dialogue_error', '')
                    self.performances.error = result.get('performance_error', '')
                    if result.get('retry_dialogue'):
                        self.mission_dialogue.sent = None
                        self.mission_dialogue.dirty = True
                    if result.get('retry_performance_dialogue'):
                        self.performances.sent = None
                        self.performances.dirty = True
                    self.players.error = result.get('player_error', '')
                    self.decals.error = result.get('decal_error', '')
                    self.decorators.error = result.get('decorator_error', '')
                    if result.get('decorator_superseded'):
                        self.decorators.sync_superseded()
                        self.readiness.features['decorators'] = Status(Phase.APPLYING)
                    self.flocks.error = result.get('flock_error', '')
                    self.neuticles.error = result.get('neuticle_error', '')
                    self.lights.error = result.get('light_error', '')
                    self.cubemaps.error = result.get('cubemap_error', '')
                    self.airprobes.error = result.get('airprobe_error', '')
                    if result.get('retry_airprobes'):
                        self.airprobes.sent = None
                        self.airprobes.dirty = True
                    self.boundaries.settings_error = result.get('boundary_error', '')
                    if result.get('ceiling_serial') == self.boundaries.serial:
                        self.boundaries.collision_error = result['ceiling_error']
                        self.boundaries.collision_accepted = result['ceiling_accepted']
                        self.boundaries.accepted_serial = result['ceiling_serial']
                    self.scavenger.error = result.get('scavenger_error', '')
                    self.locations.error = result.get('location_error', '')
                    self.spawn_settings.error = result.get('spawn_settings_error', '')
                    self.skies.error = result.get('sky_error', '')
                    self.wetness.acknowledge(result.get('wetness_request'), result.get('wetness_error', ''))
                    self.zone_sets.acknowledged(result.get('zone_set_error',''),result.get('zone_blocked'))
                    self.designer_zones.acknowledged(result.get('designer_error',''),result.get('designer_blocked'))
                    if result.get('retry_designers'):self.designer_zones.dependencies_changed()
                    if result.get('retry_zones'):self.zone_sets.dependencies_changed()
                    self.patrols.error = result.get('patrol_error', '')
                    self.air_hints.error = result.get('air_error', '')
                    self.cues.error = result.get('cue_error', '')
                    if result.get('retry_cues'):
                        self.cues.sent = None
                        self.cues.dirty = True
                    if result.get('retry_objectives'):self.dirty=True
                    self.triggers.error = result.get('trigger_error', '')
                    if result.get('retry_flocks') and self.flocks.error:
                        self.flocks.retry()
                    if result.get('retry_triggers'):
                        self.triggers.sent = None
                        self.triggers.dirty = True
                    self.clusters.error = result.get('cluster_error', '')
                    self.placements.acknowledged(result.get('placement_error', ''))
                    if result.get('retry_placements'):
                        self.placements.sent = None
                        self.placements.dirty = True
                    if result.get('structure'):
                        self.ai.signature=None; self.ai.next_scan=0.
                elif result is not None and not isinstance(result, dict):
                    self.status = result
                if isinstance(result, dict) and 'attachment_preview' in result:
                    self.attachments.consume(context, result['attachment_preview'])
                if isinstance(result, dict) and 'script_frame_preview' in result:
                    self.script_points.consume_preview(context, result['script_frame_preview'])
                if isinstance(result, dict) and 'navigation_frame_preview' in result:
                    self.navigation.consume_preview(context, result['navigation_frame_preview'])
                if isinstance(result, dict) and 'boundary_marker_preview' in result:
                    from .scenario import multiplayer_placements
                    multiplayer_placements.consume_preview(context, self, result['boundary_marker_preview'])
                if isinstance(result, dict) and 'trigger_frame_preview' in result:
                    self.triggers.consume_preview(context, result['trigger_frame_preview'])
                if isinstance(result, dict) and 'patrol_frame_preview' in result:
                    self.patrols.consume_preview(context, result['patrol_frame_preview'])
                if isinstance(result, dict) and 'spawn_frame_preview' in result:
                    self.ai.consume_preview(context, result['spawn_frame_preview'])
                if isinstance(result, dict) and 'cue_inspection' in result:
                    self.cues.preview.consume(result['cue_inspection'])
                    if context.screen:
                        for area in context.screen.areas:area.tag_redraw()
                if isinstance(result, dict) and 'cue_frames' in result:
                    self.cues.consume_frames(context, result['cue_frames'])
                if isinstance(result, dict) and 'location_preview' in result:
                    snapshot, text = result['location_preview']
                    if snapshot == self.locations.sent and not self.locations.dirty:
                        self.locations.preview = text
                if isinstance(result,dict) and 'decal_refresh' in result:
                    self.decals.error=result.get('decal_error','')
                    if self.decals.error or result['decal_refresh']:self.status=self.decals.error or result['decal_refresh']
                if isinstance(result,dict) and 'decorator_refresh' in result:
                    self.decorators.error=result.get('decorator_error','')
                    if self.decorators.error or result['decorator_refresh']:self.status=self.decorators.error or result['decorator_refresh']
            except Exception as exc:
                self.fail(exc)
                return
        now = time.monotonic()
        if now < self.next_tick: return
        self.next_tick = now + .05
        scene = self.view.scene
        navigation = self.navigation.tick(context)
        # Save compacts zone indices in all RNA drafts together. The navigation
        # sampler coalesces drags; do not let objective/squad snapshots adopt
        # the new indices before it has adopted their namespace on the worker.
        if navigation is None and self.navigation.dirty:
            if self.navigation.error:
                self.readiness.block('navigation', self.navigation.error)
            return
        triggers = self.triggers.tick(context)
        jumps = self.jumps.tick(context)
        outline_hints = self.outline_hints.tick(context)
        script_points = self.script_points.tick(context)
        mission = self.mission.tick(context)
        mission_dialogue = self.mission_dialogue.tick(context)
        titles = self.titles.tick(context)
        performances = self.performances.tick(context) if not self.script_points.dirty else None
        players = self.players.tick(context)
        decals = self.decals.tick(context)
        decorators = self.decorators.tick(context)
        flocks = self.flocks.tick(context)
        neuticles = self.neuticles.tick(context)
        cubemaps = self.cubemaps.tick(context)
        airprobes = self.airprobes.tick(context)
        boundaries = self.boundaries.tick(context)
        ceiling_collision = self.boundaries.collision(context)
        if ceiling_collision is not None and boundaries is None:
            boundaries = self.boundaries.sent
        zone_sets = self.zone_sets.tick(context)
        if zone_sets is None and triggers is not None and self.zone_sets.dirty:
            # Sample a pending zone draft before publishing any transition
            # names that may already refer to that draft.
            self.triggers.dirty = True
            self.triggers.sent = triggers = None
        changed_transition_targets = False
        if zone_sets is not None:
            from ..tags.scenario_zone_sets import renames
            edit, action, undo = zone_sets
            writer = self.state.get('zone_sets')
            loaded = writer.current if writer is not None and writer.accepted is not None else edit.before
            changed_transition_targets = bool(renames(loaded, edit.after))
            if changed_transition_targets and self.triggers.dirty:
                self.zone_sets.dirty = True
                self.zone_sets.sent = zone_sets = None
                self.zone_sets.action = action
                self.zone_sets.undo |= undo
                changed_transition_targets = False
            elif changed_transition_targets and triggers is None and not self.triggers.error:
                triggers = self.triggers.sent
        designer_zones = self.designer_zones.tick(context)
        patrols = self.patrols.tick(context)
        air_hints = self.air_hints.tick(context)
        cues = self.cues.tick(context)
        clusters = self.clusters.tick(context)
        placements = self.placements.tick(context)
        lights = scavenger = None
        if not self.placements.layout_pending:
            lights = self.lights.tick(context)
            scavenger = self.scavenger.tick(context, placements_changed=placements is not None)
        locations = self.locations.tick(context)
        spawn_settings = self.spawn_settings.tick(context)
        skies = self.skies.tick(context)
        wetness = self.wetness.tick(context)
        if lights is not None and self.placements.dirty:
            self.lights.retry()
            lights = None
        if lights is None and placements is not None and self.lights.error.endswith(LIGHT_GROUPS_PENDING):
            lights = self.lights.sent
        ai_updates, ai_catalog, replace_squad = self.ai.tick(context)
        if navigation is not None: self.dirty = True
        sampling_errors = {
            'ai': next(iter(self.ai.errors.values()), self.ai.last_error),
            'objectives': self.objective_error,
            'boundaries': self.boundaries.settings_error,
            'ceilings': self.boundaries.collision_error,
        }
        for name in FEATURES:
            if name not in sampling_errors:
                sampling_errors[name] = getattr(getattr(self, name, None), 'error', '')
            if error := sampling_errors[name]:
                self.readiness.block(name, error)
        if error := next((value for value in sampling_errors.values() if value), ''):
            self.status = error
        draft = getattr(scene, 'nwo_objective_draft', None)
        objective = None
        objective_sources = None
        objective_ai_validation = None
        if draft and draft.source and draft.baseline:
            signature = draft.source, draft.tags_root, draft.baseline
            if self.baseline != signature:
                self.baseline = signature
                self.dirty = True
            if self.dirty:
                source = Path(draft.source).resolve()
                if source == (self.root / self.source).resolve() and Path(draft.tags_root).resolve() == self.root.resolve():
                    from .scenario import objective_draft, ai_task_references
                    objective = json.loads(draft.baseline), objective_draft.snapshot(scene)
                    objective_sources = ai_task_references.sources(scene)
                    objective_ai_validation = ai_task_references.validation(scene)
                self.dirty = False
        else:
            # Undo can remove an imported editor's RNA draft. With no
            # objective snapshot to publish, its resample flag is idle; it
            # must not leave unrelated authoring/saves waiting forever.
            self.baseline=None;self.dirty=False
        performance_authority = performances
        if objective is not None and performance_authority is None:
            from .scenario.performances import preview_for
            performance_authority = preview_for(scene, self.performances.identity)
        from .haloscript_transform import SCENARIO_OBJECT, sample, transforming
        if now >= self.next_scan:
            self.next_scan = now + 1.
            from .scenario import object_edits
            markers = [o for o in object_edits.markers(scene, self.root)
                       if key(o.nwo.scenario_object_source_scenario) == key(self.source)]
            marker_ids = {o.session_uid: marker_identity(o) for o in markers}
            identities = Counter(marker_ids.values())
            previous_uids = self.markers.keys()
            self.markers = {o.session_uid: o for o in markers}
            self.marker_uids = {identity: uid for uid, identity in marker_ids.items()}
            signature = {o.session_uid: (o.name, o.nwo.scenario_object_type, o.nwo.marker_game_instance_tag_name,
                         o.nwo.scenario_object_unique_name, o.nwo.scenario_editor_folder,
                         o.parent.session_uid if o.parent else 0, o.nwo.scenario_object_identifier,
                         o.nwo.scenario_object_source_scenario) for o in markers}
            previous_signature = self.placement_signature
            if signature != previous_signature:
                self.placement_signature = signature
                self.placements.dirty = True
                self.changed_objects.update(uid for uid, fields in signature.items() if previous_signature.get(uid) != fields)
            duplicates = {uid for uid, identity in marker_ids.items() if identities[identity] > 1}
            self.changed_objects.update(self.duplicates ^ duplicates)
            self.duplicates = duplicates
            # Depsgraph updates already queue pose changes. Resampling every
            # unchanged marker on this membership scan kept large maps busy.
            self.changed_objects.update(self.markers.keys() - previous_uids)
            self.changed_objects.intersection_update(self.markers)
            self.samples = {uid: value for uid, value in self.samples.items() if uid in self.markers}
        transforms, errors, edited_ids = [], [], set()
        began = time.perf_counter()
        # Publish coalesced properties before the fast path when idle. During
        # a drag, existing IDs/tags may stream their pose while structural edits
        # wait for confirmation. The native pose writer rejects a changed tag,
        # missing ID or attachment; it cannot move a replacement by accident.
        dragging=self.physics_dragging if wake_physics else transforming(context)
        selected={ob.session_uid for ob in context.selected_objects} if dragging or wake_physics else set()
        placement_writer = self.state['placements']
        held_categories = placement_writer.held_categories
        while (self.changed_objects and not self.placements.layout_pending and (not self.placements.dirty or dragging)
               and len(transforms) < 4 and time.perf_counter() - began < .002):
            priority=self.changed_objects & selected
            uid=next(iter(priority)) if priority else next(iter(self.changed_objects))
            self.changed_objects.remove(uid)
            ob = getattr(self, 'markers', {}).get(uid)
            if ob is None: continue
            try:
                if uid in self.duplicates: raise ValueError('Duplicate Blender markers share this scenario ID')
                if ob.nwo.scenario_object_type in held_categories:
                    continue
                if ob.parent and ob.parent.type == 'EMPTY' and ob.parent.nwo.marker_type == SCENARIO_OBJECT:
                    continue  # The placement writer owns attached local transforms.
                matrix = ob.matrix_world.copy()
                point = placement_writer.model.get(ob.nwo.scenario_object_identifier)
                mirrored = matrix.is_negative
                if mirrored != bool(point and point.mirrored):
                    # A handedness change needs the authored transform flag and
                    # a replacement instance. The fast pose channel sends a
                    # proper orientation and a positive scalar.
                    self.placements.dirty = True
                    continue
                if mirrored:
                    from mathutils import Matrix
                    matrix = matrix @ Matrix.Scale(-1., 4)
                value = sample(context, ob=ob, selected_only=False, matrix=matrix, game='reach')
                previous = self.samples.get(uid)
                if not same_pose(value, previous):
                    transforms.append(value)
                    self.samples[uid] = value
                    # An initial import can normalize stock placements. Wake
                    # only objects with a Blender edit after their first sample.
                    if (wake_physics and previous is not None and value.identifier is not None
                            and value.identifier == previous.identifier):
                        edited_ids.add(value.identifier.key)
            except (ValueError, ReferenceError) as exc: errors.append(str(exc))
        if errors:
            self.status = errors[0]
            self.readiness.block('transforms', errors[0])
        # Undo and redo reapply authoritative poses without starting simulation.
        if self.restoring_poses and not (self.placements.dirty or self.changed_objects or transforms or placements is not None):
            self.restoring_poses = False
        physics_moves = self.physics_moves if wake_physics and not self.restoring_poses else None
        if physics_moves:
            edited_ids.update(physics_moves)
        releases = ()
        if physics_moves and not dragging and not self.placements.dirty and not self.placements.error:
            releases = tuple(identity for identity in physics_moves if self.marker_uids.get(identity) not in self.changed_objects)[:4]
        preview_ids = () if self.placements.layout_pending else self.attachments.sample(context, now)
        if patrols is None and self.patrols.error and (objective is not None or ai_catalog is not None or navigation is not None):
            # A newly created target or repaired walkable area can make an
            # unchanged patrol draft valid. Retry after that edit completes.
            self.patrols.sent=None;self.patrols.dirty=True
        if air_hints is None and self.air_hints.error and navigation is not None:
            self.air_hints.sent=None;self.air_hints.dirty=True
        if cues is None and self.cues.error and objective is not None:
            self.cues.sent=None;self.cues.dirty=True
        samples = {
            'wetness': wetness, 'skies': skies, 'spawn_settings': spawn_settings, 'locations': locations,
            'cues': cues, 'objectives': objective, 'transforms': transforms or None, 'ai': ai_catalog,
            'squad_action': replace_squad, 'navigation': navigation, 'jumps': jumps, 'outline_hints': outline_hints,
            'script_points': script_points,
            'mission': mission, 'players': players, 'decals': decals, 'decorators': decorators, 'flocks': flocks,
            'neuticles': neuticles, 'lights': lights, 'cubemaps': cubemaps, 'airprobes': airprobes,
            'boundaries': boundaries, 'ceilings': ceiling_collision, 'scavenger': scavenger, 'zone_sets': zone_sets,
            'designer_zones': designer_zones, 'patrols': patrols, 'air_hints': air_hints, 'triggers': triggers,
            'placements': placements, 'clusters': clusters, 'titles': titles, 'performances': performances,
            'mission_dialogue': mission_dialogue,
        }
        requested = tuple(name for name, sample in samples.items() if sample is not None)
        from .scenario import multiplayer_placements
        boundary_marker = multiplayer_placements.preview_request(context, self, now)

        def with_boundary_preview(result, deadline):
            # Continuous object edits still need to refresh the selected marker.
            if boundary_marker and deadline - time.monotonic() > .1:
                result['boundary_marker_preview'] = multiplayer_placements.preview_center(
                    self.state.get('placements'), boundary_marker, deadline)
            return result

        if not requested and not releases:
            if self.decorators.submit_rebuild():
                return
            cue_request=self.cues.preview.poll(context)
            cue_frames = self.cues.frame_request(context, now)
            decal_watch=('decals' in self.state or not self.decals.error) and self.decals.watch()
            watch_edit=self.decals.sent if decal_watch else None
            watch_error=self.decals.error if decal_watch else ''
            decorator_watch=self.decorators.watch()
            decorator_watch_edit=self.decorators.sent if decorator_watch else None
            frame_request = self.script_points.preview_request(context, now)
            navigation_frames = self.navigation.preview_request(context, now)
            trigger_frames = self.triggers.preview_request(context, now)
            patrol_frames = self.patrols.preview_request(context, now)
            spawn_frame = self.ai.preview_request(context, now)
            if (preview_ids or cue_request or cue_frames or decal_watch or decorator_watch or frame_request
                    or navigation_frames or trigger_frames or patrol_frames or spawn_frame or boundary_marker):
                from ..game.sapien_attachments import preview
                from .game_view_sapien_cues import inspect_request
                check_decorator_watch = self.decorators.begin_sync() if decorator_watch else None
                def inspect(client,deadline):
                    result={}
                    if preview_ids:result['attachment_preview']=preview(self.state['placements'],preview_ids,deadline)
                    if cue_request:result['cue_inspection']=inspect_request(self.state,cue_request,deadline)
                    if cue_frames:result['cue_frames']=self.cues.inspect_frames(cue_frames,deadline)
                    if frame_request:result['script_frame_preview']=self.script_points.inspect(frame_request,deadline)
                    if navigation_frames:result['navigation_frame_preview']=self.navigation.inspect(navigation_frames,deadline)
                    if trigger_frames:result['trigger_frame_preview']=self.triggers.inspect_preview(trigger_frames,deadline)
                    if patrol_frames:result['patrol_frame_preview']=self.patrols.inspect_preview(patrol_frames,deadline)
                    if spawn_frame:result['spawn_frame_preview']=self.ai.inspect_preview(spawn_frame,deadline)
                    if decal_watch:
                        from ..game.sapien_decals import Decals
                        from ..game.sapien_objective_tree import PendingEdit
                        from ..game.sapien_sync_native import DataChanged
                        try:
                            if 'decals' not in self.state:
                                self.state['decals'] = Decals(self.session, self.root, self.source, deadline)
                            message, error = self.state['decals'].watch(watch_edit, watch_error, deadline)
                            result.update(decal_refresh=message, decal_error=error)
                        except (PendingEdit, DataChanged) as exc:
                            result.update(decal_refresh='', decal_error=issue(exc, 'Decals pending: '))
                    if decorator_watch:
                        from ..game.sapien_decorators import Decorators, edit_issue
                        from ..game.sapien_objective_tree import PendingEdit
                        from ..game.sapien_sync_native import DataChanged
                        try:
                            check_decorator_watch()
                            if 'decorators' not in self.state:self.state['decorators']=Decorators(self.session,self.root,self.source,deadline)
                            result['decorator_refresh']=self.state['decorators'].apply(
                                decorator_watch_edit, deadline, check_cancel=check_decorator_watch)
                        except CancelledError:
                            # The streaming generation still needs a check after painting.
                            pass
                        except (PendingEdit, DataChanged) as exc:result.update(decorator_refresh='',decorator_error=edit_issue(exc))
                    return with_boundary_preview(result, deadline)
                checked = tuple(name for name, active in (('decals', decal_watch), ('decorators', decorator_watch)) if active)
                self.submit(inspect, timeout=120 if checked else 2, features=checked,
                            preview=not checked and (not cue_request or not cue_request[2]))
            return
        state, session, root, source = self.state, self.session, self.root, self.source
        pending_navigation = self.navigation.error
        pending_jumps = self.jumps.error
        pending_outlines = self.outline_hints.error
        pending_script_points = self.script_points.error
        pending_mission = self.mission.error
        pending_titles = self.titles.error
        pending_mission_dialogue = self.mission_dialogue.error
        pending_performances = self.performances.error
        pending_players = self.players.error
        pending_decals = self.decals.error
        pending_decorators = self.decorators.error
        pending_flocks = self.flocks.error
        pending_neuticles = self.neuticles.error
        pending_lights = self.lights.error
        pending_cubemaps = self.cubemaps.error
        pending_airprobes = self.airprobes.error
        pending_boundaries = self.boundaries.settings_error
        pending_scavenger = self.scavenger.error
        pending_locations = self.locations.error
        pending_spawn_settings = self.spawn_settings.error
        pending_sky = self.skies.error
        pending_zone_sets = self.zone_sets.error
        pending_designers = self.designer_zones.error
        pending_patrols = self.patrols.error
        pending_air = self.air_hints.error
        pending_cues = self.cues.error
        pending_triggers = self.triggers.error
        pending_clusters = self.clusters.error
        pending_placements = self.placements.error
        pending_ai = self.ai.last_error
        pending_objective = self.objective_error
        check_decorator_cancel = self.decorators.begin_sync() if decorators is not None else None
        def apply(client, deadline):
            statuses = []
            ai_error = pending_ai if ai_catalog is None else ''
            ai_baseline_error = False
            objective_error = pending_objective
            objective_ready = False
            action_error = ''
            actor_frame = None
            structure = False
            navigation_error = pending_navigation if navigation is None else ''
            jump_error = pending_jumps if jumps is None else ''
            outline_error = pending_outlines if outline_hints is None else ''
            script_point_error = pending_script_points if script_points is None else ''
            mission_error = pending_mission if mission is None else ''
            title_error = pending_titles if titles is None else ''
            mission_dialogue_error = pending_mission_dialogue if mission_dialogue is None else ''
            performance_error = pending_performances if performances is None else ''
            player_error = pending_players if players is None else ''
            decal_error = pending_decals if decals is None else ''
            decorator_error = pending_decorators if decorators is None else ''
            decorator_superseded = False
            flock_error = pending_flocks if flocks is None else ''
            neuticle_error = pending_neuticles if neuticles is None else ''
            light_error = pending_lights if lights is None else ''
            cubemap_error = pending_cubemaps if cubemaps is None else ''
            airprobe_error = pending_airprobes if airprobes is None else ''
            boundary_error = pending_boundaries
            ceiling_error, ceiling_accepted = '', {}
            scavenger_error = pending_scavenger
            location_error = pending_locations if locations is None else ''
            spawn_settings_error = pending_spawn_settings if spawn_settings is None else ''
            sky_error = pending_sky if skies is None else ''
            wetness_error = ''
            zone_set_error = pending_zone_sets if zone_sets is None else ''
            designer_error = pending_designers if designer_zones is None else ''
            designer_blocked=zone_blocked=None
            patrol_error = pending_patrols if patrols is None else ''
            air_error = pending_air if air_hints is None else ''
            cue_error = pending_cues if cues is None else ''
            trigger_error = state.get('trigger_bind_error', pending_triggers if triggers is None else '')
            cluster_error = pending_clusters if clusters is None else ''
            placement_error = pending_placements if placements is None else ''
            groups = state['placements'].devices if placements is not None or lights is not None else None
            previous_groups = groups.projection if groups is not None else ()
            if placements is not None:
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                from ..game.sapien_triggers import AnchorPending
                from ..game.sapien_performances import SceneryReferencePending, SceneryPlaybackPending
                from ..game.sapien_reference_frames import PlacementAnchorPending
                try: statuses.append(state['placements'].apply(placements, deadline, physics_moves=physics_moves, edited_ids=edited_ids))
                except (PendingEdit, DataChanged) as exc:
                    placement_error = issue(exc, 'Object placements pending: ')
                    placement_error.waits_for_trigger = isinstance(exc, AnchorPending)
                    placement_error.waits_for_frame = isinstance(exc, PlacementAnchorPending)
                    if placement_error.waits_for_frame:
                        placement_error.reference_anchor = exc.identifier.encode()
                    placement_error.waits_for_performance = isinstance(exc, SceneryReferencePending)
                    placement_error.waits_for_scenery_playback = isinstance(exc, SceneryPlaybackPending)
            if scavenger is not None:
                from ..game.sapien_scavenger import Scavenger
                from ..game.sapien_objective_tree import PendingEdit
                try:
                    if 'scavenger' not in state:
                        state['scavenger'] = Scavenger(session, source)
                    statuses.append(state['scavenger'].apply(scavenger, state['placements'], deadline))
                    scavenger_error = ''
                except (ValueError, PendingEdit) as exc:
                    scavenger_error = issue(exc, 'Scavenger links pending: ')
            if locations is not None:
                from ..game.sapien_named_locations import NamedLocations
                from ..game.sapien_objective_tree import PendingEdit
                try:
                    if 'locations' not in state:
                        state['locations'] = NamedLocations(session, source, locations[0], deadline)
                    statuses.append(state['locations'].apply(locations, deadline))
                except (ValueError, PendingEdit) as exc:
                    location_error = issue(exc, 'Named location edits pending: ')
            if spawn_settings is not None:
                from ..game.sapien_spawn_settings import SpawnSettings
                try:
                    if 'spawn_settings' not in state:
                        state['spawn_settings'] = SpawnSettings(session, source, state['placements'].palette_loader)
                    statuses.append(state['spawn_settings'].apply(spawn_settings, deadline, client=client))
                except ValueError as exc:
                    spawn_settings_error = issue(exc, 'Scenario settings pending: ')
            if wetness is not None:
                from ..game.sapien_wetness import Wetness
                try:
                    if 'wetness' not in state:
                        state['wetness'] = Wetness(session, root, source)
                    statuses.append(state['wetness'].apply(client, wetness.bsps, wetness.edits, wetness.reads, deadline))
                except (OSError, ValueError, RuntimeError) as exc:
                    wetness_error = issue(exc, 'Wetness edits pending: ')
            if skies is not None:
                from ..game.sapien_skies import SkySettings
                try:
                    desired_sky, baseline_sky, slots, baseline_slots, saved_slots = skies
                    if 'skies' not in state:
                        state['skies'] = SkySettings(session, source, baseline_sky, state['placements'].palette_loader,
                                                     slots=baseline_slots)
                    message, sky_error = state['skies'].apply_draft(desired_sky, slots, saved_slots, deadline)
                    statuses.append(message)
                except (OSError, RuntimeError, ValueError) as exc:
                    sky_error = issue(exc, 'Sky settings pending. ')
            if clusters is not None:
                from ..game.sapien_objective_tree import PendingEdit
                try: statuses.append(state['clusters'].apply(clusters, deadline))
                except PendingEdit as exc: cluster_error = issue(exc, 'Clusters pending: ')
            if navigation is not None:
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                try: statuses.append(state['navigation'].apply(navigation, client, deadline))
                except (PendingEdit, DataChanged) as exc: navigation_error = issue(exc, 'Navigation pending: ')
            if jumps is not None:
                from ..game.sapien_jump_hints import JumpHints
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                try:
                    if 'jumps' not in state: state['jumps'] = JumpHints(session, state['objectives'])
                    statuses.append(state['jumps'].apply(jumps, deadline))
                except (PendingEdit, DataChanged) as exc: jump_error = issue(exc, 'Navigation hints pending: ')
            if outline_hints is not None:
                from ..game.sapien_outline_hints import OutlineHints
                from ..game.sapien_sync_native import DataChanged
                try:
                    if 'outline_hints' not in state:
                        state['outline_hints'] = OutlineHints(session, state['objectives'])
                    statuses.append(state['outline_hints'].apply(outline_hints, deadline))
                except (OSError, ValueError, OverflowError, DataChanged) as exc:
                    outline_error = issue(exc, 'Outline hints pending: ')
            if ai_catalog is not None:
                from ..game.sapien_objective_tree import PendingEdit
                try: state['ai'].adopt_baseline(ai_catalog['baseline'])
                except PendingEdit as exc:
                    ai_error = issue(exc, 'AI placement pending: ')
                    ai_baseline_error = True
            if decals is not None:
                from ..game.sapien_decals import Decals
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                try:
                    if 'decals' not in state: state['decals'] = Decals(session, root, source, deadline)
                    statuses.append(state['decals'].apply(decals, deadline))
                except (PendingEdit, DataChanged) as exc: decal_error = issue(exc, 'Decals pending: ')
            if decorators is not None:
                from ..game.sapien_decorators import Decorators, edit_issue
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                try:
                    check_decorator_cancel()
                    if 'decorators' not in state:state['decorators']=Decorators(session,root,source,deadline)
                    statuses.append(state['decorators'].apply(decorators, deadline, check_cancel=check_decorator_cancel))
                except CancelledError:
                    decorator_superseded = True
                except (PendingEdit, DataChanged) as exc:decorator_error=edit_issue(exc)
            if neuticles is not None:
                from ..game.sapien_neuticles import Neuticles
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                try:
                    if 'neuticles' not in state:
                        state['neuticles'] = Neuticles(session, root, source)
                    statuses.append(state['neuticles'].apply(neuticles, deadline))
                except (PendingEdit, DataChanged) as exc:
                    neuticle_error = issue(exc, 'Particle emitters pending: ')
            device_slots = groups.projection if groups is not None else ()
            if lights is not None or previous_groups != device_slots:
                from ..game.sapien_lights import Lights
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                try:
                    if lights is not None and placement_error and any(
                            max(row.power_group, row.position_group) >= 0 for row in lights.after.rows):
                        raise PendingEdit(LIGHT_GROUPS_PENDING)
                    if 'lights' not in state:
                        state['lights'] = Lights(session, root, source)
                    statuses.append(state['lights'].apply(lights, deadline, device_slots=device_slots))
                except (PendingEdit, DataChanged) as exc:
                    light_error = issue(exc, 'Light volumes pending: ')
            if cubemaps is not None:
                from ..game.sapien_cubemaps import Cubemaps
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                try:
                    if 'cubemaps' not in state:
                        state['cubemaps'] = Cubemaps(session, root, source)
                    statuses.append(state['cubemaps'].apply(cubemaps, deadline))
                except (ValueError, PendingEdit, DataChanged) as exc:
                    cubemap_error = issue(exc, 'Cubemap points pending: ')
            if airprobes is not None:
                from ..game.sapien_airprobes import Airprobes
                from ..game.sapien_sync_native import DataChanged
                from ..tags.scenario_airprobes import AirprobeInUse
                try:
                    if 'airprobes' not in state:
                        state['airprobes'] = Airprobes(session, root, source)
                    live_placements = getattr(state.get('placements'), 'model', None)
                    statuses.append(state['airprobes'].apply(airprobes, deadline, live_placements=live_placements))
                except (ValueError, DataChanged) as exc:
                    airprobe_error = issue(exc)
                    airprobe_error.waits_for_placement = isinstance(exc, AirprobeInUse)
            if ceiling_collision is not None:
                from ..game.sapien_boundaries import Boundaries
                from ..game.sapien_ceiling_collision import Collision
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                try:
                    if 'boundaries' not in state:
                        state['boundaries'] = Boundaries(session, source)
                    if 'ceiling_collision' not in state:
                        state['ceiling_collision'] = Collision(state['boundaries'], root, source)
                    overrides = {(row.name, row.kind) for row in boundaries[1].ceilings} if boundaries else ()
                    ceiling_accepted = state['ceiling_collision'].apply(
                        ceiling_collision.drafts, ceiling_collision.reads, deadline,
                        overrides=overrides,
                        current=lambda: ceiling_collision.serial == self.boundaries.serial and not self.closed)
                    if ceiling_accepted:
                        statuses.append('Ceiling collision is live.')
                except (OSError, ValueError, PendingEdit, DataChanged) as exc:
                    ceiling_error = issue(exc, 'Ceiling collision pending. ')
            if boundaries is not None and (ceiling_collision is None or ceiling_collision.serial == self.boundaries.serial):
                from ..game.sapien_boundaries import Boundaries
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                try:
                    if 'boundaries' not in state:
                        state['boundaries'] = Boundaries(session, source)
                    boundary_error = state['boundaries'].apply(boundaries, deadline)
                except (ValueError, PendingEdit, DataChanged) as exc:
                    boundary_error = issue(exc, 'Soft boundaries pending: ')
            elif boundaries is not None:
                boundary_error = 'Waiting for the latest ceiling collision edit.'
            if players is not None:
                from ..game.sapien_players import Players
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                try:
                    if 'players' not in state: state['players'] = Players(session, root, source, deadline)
                    statuses.append(state['players'].apply(players, deadline))
                except (PendingEdit, DataChanged) as exc:
                    if getattr(session.process, 'sapien_sync_uncertain', False):
                        raise
                    player_error = issue(exc, 'Player definitions pending: ')
            if mission is not None:
                from ..game.sapien_mission import Mission
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                try:
                    if 'mission' not in state: state['mission'] = Mission(session, root, source, deadline)
                    statuses.append(state['mission'].apply(mission, deadline))
                except (PendingEdit, DataChanged) as exc: mission_error = issue(exc, 'Mission markers pending: ')
            if titles is not None:
                from ..game.sapien_titles import Titles
                from ..game.sapien_objective_tree import PendingEdit
                try:
                    if 'titles' not in state:
                        state['titles'] = Titles(session, root, source, deadline)
                    statuses.append(state['titles'].apply(titles, deadline))
                except (ValueError, PendingEdit) as exc:
                    title_error = issue(exc, 'Cutscene titles pending: ')
            if mission_dialogue is not None:
                from ..game.sapien_mission_dialogue import MissionDialogue
                try:
                    if 'mission_dialogue' not in state:
                        state['mission_dialogue'] = MissionDialogue(session, root, source)
                    casts = state.get('performances')
                    uses = performance_tags.dialogue_uses(casts.current) if casts is not None else None
                    statuses.append(state['mission_dialogue'].apply(mission_dialogue, deadline, performance_uses=uses))
                except (OSError, ValueError) as exc:
                    mission_dialogue_error = issue(exc, 'Mission dialogue pending: ')
                    mission_dialogue_error.waits_for_performance = isinstance(exc, dialogue_tags.MissingPerformanceLine)
            if script_points is not None:
                from ..game.sapien_script_points import ScriptPoints
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                try:
                    if 'script_points' not in state: state['script_points'] = ScriptPoints(session, root, source)
                    statuses.append(state['script_points'].apply(script_points, deadline))
                except (PendingEdit, DataChanged) as exc: script_point_error = issue(exc, 'Script points pending: ')
            if objective is not None and not ai_baseline_error and not navigation_error:
                from ..game.sapien_edit_status import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                objective_error = ''
                baseline, desired = objective
                if 'objectives' not in state: state['objectives'] = authoring.Objectives(session, root, source, baseline)
                if objective_sources is not None:
                    state['ai'].source_keys = {kind:list(values) for kind,values in objective_sources.items()}
                    state['ai'].task_reference_draft = objective_ai_validation
                writer = state['objectives']
                try:
                    objective_status = writer.apply(desired, deadline, baseline=baseline, performance_preview=performance_authority)
                except (PendingEdit, DataChanged) as exc:
                    objective_error = issue(exc, 'Objectives pending: ')
                else:
                    statuses.append(objective_status)
                    objective_ready = (writer.accepted == desired and (objective_sources is None or
                        writer.ai_reference_source == objective_sources and
                        getattr(writer,'ai_reference_validation',None) == objective_ai_validation))
                    if not objective_ready:
                        objective_error = issue(objective_status or 'Finish the objective draft before assigning AI.', 'Objectives pending: ')
                if replace_squad is not None and state['objectives'].accepted != desired:
                    action_error = 'AI placement pending: sync objective edits before re-placing a squad'
            elif objective is not None:
                objective_error = 'Finish pending AI placement and navigation edits before applying objectives.'
            if performances is not None:
                from ..game.sapien_performances import Performances
                try:
                    if 'performances' not in state:
                        palette = getattr(state.get('placements'), 'palette_loader', None)
                        state['performances'] = Performances(session, performances.before, deadline,
                                                            root=root, source=source, palettes=palette)
                    writer = state['performances']
                    added = performance_tags.dialogue_uses(performances.after) - performance_tags.dialogue_uses(writer.current)
                    if added:
                        if 'mission_dialogue' not in state:
                            from ..game.sapien_mission_dialogue import MissionDialogue
                            state['mission_dialogue'] = MissionDialogue(session, root, source)
                        dialogue_tags.require_performance_lines(added, state['mission_dialogue'].names)
                    performance_error = writer.apply(performances, deadline)
                except (OSError, ValueError) as exc:
                    performance_error = issue(exc)
                    performance_error.waits_for_dialogue = isinstance(exc, dialogue_tags.MissingPerformanceLine)
            if ai_catalog is not None and not ai_error:
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                try:
                    if navigation_error:raise PendingEdit('Finish pending AI navigation edits before changing AI definitions.')
                    if objective_error:raise PendingEdit('Finish pending objective references before changing AI assignments.')
                    if 'structure' in ai_catalog:
                        statuses.append(state['ai'].apply_structure(ai_catalog['structure'],ai_catalog['baseline'],deadline))
                        structure = True
                    else: state['ai'].apply(ai_updates, ai_catalog, deadline)
                except (PendingEdit, DataChanged) as exc:
                    ai_error = issue(exc, 'AI placement pending: ')
            from ..game.sapien_dependencies import ZoneOrder, zone_order
            from ..game.sapien_objective_tree import PendingEdit
            from ..game.sapien_sync_native import DataChanged
            dw = state.get('designer_zones')
            order = zone_order(designer_zones[0] if designer_zones else None, zone_sets[0] if zone_sets else None,
                               dw.current if dw else None)
            joint_triggers = changed_transition_targets and triggers is not None and not state.get('trigger_bind_error')

            def apply_zones(designer_update=None):
                nonlocal zone_set_error, zone_blocked, trigger_error
                from ..game.sapien_zone_sets import ZoneSets
                try:
                    if 'zone_sets' not in state:
                        def sky_slots():
                            writer = state.get('skies')
                            return writer.slots if writer is not None else None
                        state['zone_sets'] = ZoneSets(session, root, source, deadline, state.get('triggers'), sky_slots=sky_slots)
                    edit, action, undo = zone_sets
                    if state.get('trigger_bind_error') and edit:
                        desired = {row.uid: row.name for row in edit.after.sets}
                        if any(desired.get(row.uid) != row.name for row in edit.before.sets):
                            raise PendingEdit('Resolve the pending triggers and reload Live View before renaming or removing zone sets.')
                    zone_blocked = bool(designer_error) and order == ZoneOrder.DESIGNERS_FIRST
                    if zone_blocked:raise PendingEdit('Apply pending designer-zone changes first.')
                    if changed_transition_targets and trigger_error and not joint_triggers:
                        raise PendingEdit('Resolve the pending trigger edits before changing their zone sets.')
                    dw = state.get('designer_zones')
                    catalog = designer_zones[0].after if order != ZoneOrder.DESIGNERS_FIRST else dw.current if dw else None
                    names = tuple('' if r.deleted else r.name for r in catalog.rows) if catalog is not None else None
                    statuses.append(state['zone_sets'].apply(edit, deadline, action=action, client=client, undo=undo,
                        designer_names=names, designer_update=designer_update,
                        trigger_edit=triggers if joint_triggers else None, placements=state.get('placements')))
                    if dw:dw.query(deadline)
                except (PendingEdit, DataChanged) as exc:
                    zone_set_error = issue(exc, 'Zone sets pending: ')
                    if joint_triggers:
                        from ..game.sapien_triggers import AnchorPending
                        trigger_error = issue(exc, 'Trigger volumes pending: ')
                        trigger_error.waits_for_placement = isinstance(exc, AnchorPending)
                    if designer_update is not None:
                        raise

            if order == ZoneOrder.ZONES_FIRST:apply_zones()
            if designer_zones is not None:
                from ..game.sapien_designer_zones import DesignerZones
                try:
                    designer_blocked = bool(placement_error or ai_error or order == ZoneOrder.ZONES_FIRST and zone_set_error)
                    if designer_blocked:raise PendingEdit('Finish pending object/AI palette edits before assigning designer-zone contents.')
                    if 'designer_zones' not in state:state['designer_zones'] = DesignerZones(session, root, source, state['placements'], deadline)
                    edit, action, undo = designer_zones
                    statuses.append(state['designer_zones'].apply(edit, client, deadline, action=action, undo=undo,
                        zone_edit=zone_sets[0] if zone_sets else None,
                        pending_triggers=triggers.pending_changes() if joint_triggers else None,
                        publish_zones=apply_zones if order == ZoneOrder.JOINT else None))
                except (PendingEdit, DataChanged) as exc:
                    designer_error = issue(exc, 'Designer zones pending: ')
                    if order == ZoneOrder.JOINT and not zone_set_error:
                        zone_set_error = issue(exc, 'Zone sets pending: ')
                        zone_blocked = True
            if zone_sets is not None and order == ZoneOrder.DESIGNERS_FIRST:apply_zones()
            if joint_triggers and zone_set_error and not trigger_error:
                trigger_error = issue(zone_set_error, 'Trigger volumes pending: ')
            if triggers is not None and not joint_triggers and not state.get('trigger_bind_error'):
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                from ..game.sapien_triggers import AnchorPending
                try: statuses.append(state['triggers'].apply(triggers, deadline, placements=state.get('placements')))
                except (PendingEdit, DataChanged) as exc:
                    trigger_error = issue(exc, 'Trigger volumes pending: ')
                    trigger_error.waits_for_placement = isinstance(exc, AnchorPending)
            if flocks is not None:
                from ..game.sapien_flocks import Flocks
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                try:
                    if state.get('trigger_bind_error'):
                        from ..tags.scenario_flocks import trigger_references
                        if trigger_references(flocks.before) != trigger_references(flocks.after):
                            raise PendingEdit('Resolve the pending triggers and reload Live View before changing flock volume assignments.')
                    if 'flocks' not in state:state['flocks'] = Flocks(session, root, source, flocks.before)
                    statuses.append(state['flocks'].apply(flocks, deadline, client=client))
                except (PendingEdit, DataChanged) as exc:flock_error = issue(exc, 'Flocks pending: ')
            if air_hints is not None:
                from ..game.sapien_air_hints import AirHints
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                try:
                    if navigation_error: raise PendingEdit('Finish pending AI area edits before updating flying routes.')
                    if 'air_hints' not in state: state['air_hints'] = AirHints(session, root, source)
                    statuses.append(state['air_hints'].apply(air_hints, deadline))
                except (PendingEdit, DataChanged) as exc: air_error = issue(exc, 'Flying AI hints pending: ')
            if cues is not None:
                from ..game.sapien_cues import Cues
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                try:
                    if 'cues' not in state:state['cues']=Cues(session,root,source,deadline)
                    statuses.append(state['cues'].apply(cues,deadline))
                except (PendingEdit, DataChanged) as exc:cue_error=issue(exc, 'AI cues pending: ')
            if patrols is not None:
                from ..game.sapien_patrols import Patrols
                from ..game.sapien_objective_tree import PendingEdit
                from ..game.sapien_sync_native import DataChanged
                try:
                    if ai_error or navigation_error or air_error:raise PendingEdit('Finish pending AI edits before updating patrols.')
                    if 'patrols' not in state:state['patrols'] = Patrols(session, root, source, deadline)
                    edit, action = patrols
                    statuses.append(state['patrols'].apply(edit, client, deadline, action=action))
                except (PendingEdit, DataChanged) as exc:patrol_error = issue(exc, 'Patrols pending: ')
            cue_writer=state.get('cues')
            if cue_writer and cues is None and any(e is not None for e in (objective,ai_catalog,navigation,air_hints,zone_sets,designer_zones)):
                cue_writer.prepare(cue_writer.accepted.after if cue_writer.accepted else cue_writer.current,deadline)
            # Route compilation refreshes navigation caches. Place the requested
            # squad only after all navigation writers have completed their changes.
            if replace_squad is not None and ai_catalog is not None and not ai_error and not action_error and not navigation_error:
                if cue_error or air_error or patrol_error:
                    action_error = 'Finish pending route edits before re-placing a squad.'
                else:
                    from ..game.sapien_objective_tree import PendingEdit
                    try:
                        answer = state['ai'].action(client, deadline, replace_squad)
                        if replace_squad['mode'] == 'FRAME':
                            actor_frame = replace_squad, answer
                        else:
                            statuses.append(answer)
                    except PendingEdit as exc: action_error = issue(exc, 'AI placement pending: ')
            if replace_squad is not None and not action_error and (ai_catalog is None or ai_error or navigation_error):
                action_error = ai_error or navigation_error or 'Wait for AI placement data before placing the squad.'
            transform_error = errors[0] if errors else placement_error if transforms else ''
            for value in transforms:
                if placement_error: break
                wake = physics_moves if value.identifier and value.identifier.key in edited_ids else None
                try: state['objects'].apply(value, deadline, physics_moves=wake)
                except ValueError as exc:
                    # Inactive zone-set objects can remain staged until reload.
                    # Transport/identity conflicts stop the writer, never pull
                    # Sapien's value over a Blender edit.
                    if not any(s in str(exc) for s in ('no active object', 'new, attached or missing', 'Object tag changed')): raise
                    if not transform_error:
                        transform_error = issue(exc, f'{value.name}: ')
            if not placement_error:
                for identity in releases:
                    def allowed():
                        uid = self.marker_uids.get(identity)
                        return (self.physics_moves is physics_moves and not self.physics_dragging and not self.closed
                                and not self.view.undoing and not self.placements.dirty and uid not in self.changed_objects)
                    pending = physics_moves.get(identity)
                    if pending and allowed():
                        _, value, handle = pending
                        if state['objects'].wake(client, deadline, value, handle, allowed=allowed):
                            physics_moves.pop(identity, None)
            status = decorator_error or decal_error or flock_error or neuticle_error or light_error or cubemap_error or airprobe_error or boundary_error or ceiling_error or objective_error or cue_error or air_error or patrol_error or designer_error or zone_set_error or placement_error or trigger_error or cluster_error or jump_error or outline_error or script_point_error or mission_error or title_error or location_error or spawn_settings_error or sky_error or wetness_error or player_error or navigation_error or ai_error or action_error or next((s for s in statuses if s), '')
            attachment_preview = {}
            if preview_ids and not placement_error:
                from ..game.sapien_attachments import preview
                attachment_preview = preview(state['placements'], preview_ids, deadline)
            result = dict(status=mission_dialogue_error or status or transform_error, actor_frame=actor_frame,
                        mission_dialogue_error=mission_dialogue_error, ai_ids=tuple(ai_updates), ai_error=ai_error, action_error=action_error,
                        retry_dialogue=performances is not None and not performance_error and getattr(mission_dialogue_error, 'waits_for_performance', False),
                        retry_performance_dialogue=mission_dialogue is not None and not mission_dialogue_error and getattr(performance_error, 'waits_for_dialogue', False),
                        transform_error=transform_error,
                        objective_error=objective_error if objective is not None else None,
                        ai_submitted=ai_catalog is not None, navigation_error=navigation_error, jump_error=jump_error,
                        outline_error=outline_error, trigger_error=trigger_error, cluster_error=cluster_error,
                        placement_error=placement_error, structure=structure,
                        retry_flocks=triggers is not None and not trigger_error and flocks is None,
                        retry_airprobes=airprobes is None and placements is not None and not placement_error
                                        and getattr(airprobe_error, 'waits_for_placement', False),
                        retry_triggers=triggers is None and placements is not None and not placement_error
                                       and getattr(trigger_error, 'waits_for_placement', False),
                        retry_placements=(triggers is not None and not trigger_error
                                          and getattr(placement_error, 'waits_for_trigger', False)
                                          or performances is not None and not performance_error
                                          and getattr(placement_error, 'waits_for_performance', False)
                                          or getattr(placement_error, 'waits_for_frame', False)
                                          and any(edit is not None and not error for edit, error in (
                                              (script_points, script_point_error), (ai_catalog, ai_error),
                                              (objective, objective_error), (navigation, navigation_error),
                                              (jumps, jump_error), (cues, cue_error), (patrols, patrol_error),
                                              (outline_hints, outline_error)))),
                        cubemap_error=cubemap_error, airprobe_error=airprobe_error, boundary_error=boundary_error, scavenger_error=scavenger_error, location_error=location_error, spawn_settings_error=spawn_settings_error, sky_error=sky_error, title_error=title_error, performance_error=performance_error,
                        ceiling_serial=ceiling_collision.serial if ceiling_collision else None,
                        ceiling_error=ceiling_error, ceiling_accepted=ceiling_accepted,
                        wetness_request=wetness, wetness_error=wetness_error,
                        decorator_superseded=decorator_superseded,
                        decorator_error=decorator_error, decal_error=decal_error, flock_error=flock_error, neuticle_error=neuticle_error, light_error=light_error, script_point_error=script_point_error, mission_error=mission_error, player_error=player_error, zone_set_error=zone_set_error, designer_error=designer_error, patrol_error=patrol_error, air_error=air_error, cue_error=cue_error,
                        retry_objectives=bool(cues is not None and not cue_error and objective is not None
                                              and getattr(objective_error, 'phase', Phase.PENDING) == Phase.PENDING
                                              and state['objectives'].accepted!=objective[1]),
                        retry_ai=bool(ai_error and getattr(ai_error, 'phase', Phase.PENDING) == Phase.PENDING
                                      and (objective_ready or navigation is not None and not navigation_error)),
                        designer_blocked=designer_blocked,zone_blocked=zone_blocked,
                        retry_cues=bool(cue_error and (ai_catalog is not None and not ai_error or placements is not None and not placement_error)),
                        retry_designers=bool(designer_error and (ai_catalog is not None and not ai_error or placements is not None and not placement_error)),
                        retry_zones=bool(zone_set_error and designer_zones is not None and not designer_error),attachment_preview=attachment_preview)
            return with_boundary_preview(result, deadline)
        long_jobs = {'objectives', 'cues', 'air_hints', 'patrols', 'designer_zones', 'zone_sets', 'navigation', 'jumps', 'outline_hints',
                     'placements', 'ai', 'players', 'decals', 'decorators', 'lights', 'airprobes', 'performances',
                     'skies', 'wetness', 'ceilings'}
        medium_jobs = {'clusters', 'script_points', 'mission', 'mission_dialogue', 'flocks', 'titles', 'locations', 'spawn_settings'}
        if long_jobs.intersection(requested):
            timeout = 120
        elif triggers is not None:
            timeout = 45
        elif medium_jobs.intersection(requested):
            timeout = 30
        else:
            timeout = 10 if replace_squad is not None else 5
        self.submit(apply, timeout=timeout, features=requested)
