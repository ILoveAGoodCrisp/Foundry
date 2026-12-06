"""Save scenario authoring edits and resolve live ground bindings when available."""
from pathlib import Path
from textwrap import wrap
from threading import Event
import time

import bpy
from bpy.app.handlers import persistent

from ... import features, utils
from ...game.sapien_edit_status import Phase
from ...tags import scenario_edits, scenario_floor_points, scenario_navigation, scenario_patrols, scenario_reference_frames
from . import ai, clusters, jump_hints, navigation_edit, navigation_rebuild, objective_draft, trigger_volumes, workspaces, object_edits, ai_authoring
from . import script_points, mission, players, zone_build, zone_sets, designer_zones, patrols, air_hints, cues, decals, decorators, flocks, neuticles, lights
from . import airprobe_build, airprobes, boundaries, ceiling_geometry, cubemap_build, cubemaps, mission_dialogue, named_locations, performances, resource_layout, save_history, scavenger, script_sources, seam_build, skies, spawn_settings, titles, wetness, wetness_build
from . import mission_text, terrain_painter


SPAWN_BINDING = ('scenario_ai_id', 'scenario_ai_native_path', 'scenario_ai_metadata', 'scenario_ai_template',
                 'scenario_ai_tags_root', 'scenario_ai_revision', 'scenario_ai_rotation')
_pending_rollback = None


def live_matches(accepted,edit):
    if accepted==edit:return True
    from ...tags.scenario_save_history import replaying
    # A historical save validates against its historical disk baseline. The
    # live writer has already acknowledged the restored desired state against
    # today's disk baseline; only those equivalent destinations may share its
    # generated bindings. Transport/dirty checks still apply below.
    return bool(replaying() and accepted is not None and
                hasattr(accepted,'after') and accepted.after==edit.after)


def require_sapien_save_connection(context, path):
    from .. import game_view
    view = game_view._live
    controller = getattr(view, 'sapien_sync', None)
    if controller is None or view.scene != context.scene or (controller.root / controller.source).resolve() != path:
        return
    message = 'Reload Sapien or stop Live View before saving this Blender draft.'
    info = view.session.info()
    if controller.failed or view.suspended or info.state != 'connected' or info.connections != view.connections:
        raise ValueError(message)
    from ...game.scenario_sync_state import model_context
    try:
        loaded = model_context(view.session)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError(message) from exc
    if loaded != view.map:
        raise ValueError(message)


@save_history.saving
def save_scene(context, source, *, capture_rollback=False, attachment_edit=None, attachments=None, reload_view=False):
    from .. import game_view
    view=game_view._live
    if view and view.scene==context.scene and getattr(view.session,'script_compile_busy',False):
        raise ValueError('Wait for script compilation before saving the scenario tag')
    if context.scene.library is not None or context.scene.override_library is not None:
        raise ValueError('Make the scenario editing scene local before saving its tag.')
    path, root = trigger_volumes.source_path(source)
    require_sapien_save_connection(context, path)
    generated_structure = seam_build.staged_for(context.scene, path)
    prepared_resources = resource_layout.staged_for(context.scene, path)
    trigger_resource_merge = prepared_resources and any(
        file.suffix.casefold() == '.scenario_trigger_volumes_resource' for file in prepared_resources.unlinked_sources)
    source_edit = script_sources.edit_for(context.scene, path, root)
    script_sources.check_saved_text(source_edit, root)
    boxes = [ob for ob in trigger_volumes.volume_objects(context.scene, path)
             if not ob.nwo_trigger_box.restriction]
    removed_boxes = trigger_volumes.deleted(context.scene, path)
    relative = path.relative_to(root)
    spawns = [ob for ob in context.scene.objects if ai.authorable(ob)
              and ob.nwo.get('scenario_ai_revision')
              and Path(ob.nwo['scenario_ai_tags_root']) == root
              and Path(ob.nwo['scenario_ai_source']) == relative]
    hierarchy = ai_authoring.edit_for(context, path, root, include_unchanged=True)
    if hierarchy is not None:
        spawns = [ob for ob in spawns if not ob.nwo.get(ai_authoring.KEY)]
    objective_edit = objective_draft.edit_for(context.scene, path, root)
    from . import ai_task_references
    objective_sources = ai_task_references.sources(context.scene) if objective_edit and hierarchy else None
    cluster_edit = clusters.edit_for(context.scene, path, root)
    navigation = navigation_edit.edit_for(context, path, root)
    bind_saved_firing = None
    if (navigation and attachments is None and (not view or view.scene != context.scene)
            and any(scenario_navigation.firing_changes(navigation.changes))):
        from .saved_floor import firing_attachments
        bind_saved_firing = firing_attachments
    generated_navigation = navigation_rebuild.build_for(context.scene, path)
    hints = jump_hints.edit_for(context, path, root)
    well_draft = jump_hints.draft_for(context.scene)
    well_edit = jump_hints.well_hints.edit_for(well_draft, path, root)
    points = script_points.edit_for(context, path, root)
    mission_edit = mission.edit_for(context, path, root)
    title_edit = titles.edit_for(context, path, root)
    location_edit = named_locations.edit_for(context, path, root)
    spawn_settings_edit = spawn_settings.edit_for(context, path, root)
    sky_edit = skies.edit_for(context, path, root)
    asset_sky_paths = skies.asset_sync_plan(context.scene, path, root, sky_edit)
    wetness_edits = wetness.edit_for(context.scene, path, root)
    generated_wetness = wetness_build.build_for(context.scene, path, root)
    performance_edit = performances.edit_for(context.scene, path, root, include_unchanged=True)
    performance_pending = performance_edit is not None and performance_edit.operations != performances.EMPTY
    player_edit = players.edit_for(context, path, root)
    decal_edit = decals.edit_for(context, path, root)
    decorator_edit = decorators.edit_for(context, path, root)
    neuticle_edit = neuticles.edit_for(context, path, root)
    light_edit = lights.edit_for(context, path, root)
    cubemap_edit = cubemaps.edit_for(context, path)
    generated_cubemaps = cubemap_build.build_for(context.scene, path)
    airprobe_edit = airprobes.edit_for(context, path)
    generated_airprobes = airprobe_build.build_for(context.scene, path)
    boundary_edit = boundaries.edit_for(context.scene, path, root)
    ceiling_designs = ceiling_geometry.edit_for(context, path, root)
    scavenger_edit = scavenger.edit_for(context.scene, path, root)
    dialogue_edit = mission_dialogue.edit_for(context.scene, path, root)
    text_edit = mission_text.edit_for(context.scene, path, root)
    from ...tags.scenario_save_history import current, replaying
    restore_wetness_binding = replaying() and wetness_build.restoring_lightmap(current().reads)
    restore_airprobe_lighting = replaying() and airprobe_build.builds.restoring(current().reads, root)
    restore_cubemap_lighting = replaying() and cubemap_build.tags.restoring(current().reads, root)
    restore_terrain = terrain_painter.restoring_bitmaps(context.scene, root, current().reads) if replaying() else ()
    flock_edit = flocks.edit_for(context, path, root, include_unchanged=bool(boxes or removed_boxes or replaying()))
    patrol_edit = patrols.edit_for(context, path, root)
    patrols_authored = patrol_edit is not None
    from ...tags.scenario_navigation_structure import structural as navigation_structure_changed
    update_flight_areas = navigation and navigation_structure_changed(navigation.changes)
    air_edit = air_hints.edit_for(context, path, root, include_unchanged=bool(update_flight_areas))
    air_bindings = None
    cue_edit=cues.edit_for(context,path,root);cue_bindings=None
    cd=cues.draft_for(context.scene)
    if (not cue_edit and objective_edit and objective_edit.before != objective_edit.after
            and cd and cd.baseline and (cd.source,cd.tags_root)==(str(path),str(root))):
        import json
        if cues.tags.task_links_changed(cues.decode(cd.baseline).rows, json.loads(objective_edit.before), json.loads(objective_edit.after)):
            cue_edit=cues.live_edit(context,cd)
    pd = patrols.draft_for(context.scene)
    hierarchy_changed = hierarchy is not None and hierarchy.before != hierarchy.after
    if not patrol_edit and (objective_edit or hierarchy_changed) and pd and pd.baseline and (pd.source,pd.tags_root)==(str(path),str(root)):
        patrol_edit = patrols.live_edit(context,pd)
    patrol_bindings = None
    bind_saved_patrol = None
    designer_edit = designer_zones.edit_for(context, path, root)
    zone_edit = zone_sets.edit_for(context, path, root)
    generated_zones = zone_build.build_for(context.scene, path)
    if (designer_edit or generated_zones) and zone_edit is None:
        zd = zone_sets.draft_for(context.scene)
        if zd and zd.baseline and (zd.source, zd.tags_root) == (str(path), str(root)):zone_edit = zone_sets.live_edit(context, zd)
    zone_visibility = None
    point_draft = script_points.draft_for(context.scene)
    navigation_frames = navigation and any(binding['index'] >= scenario_reference_frames.MAX_FRAMES
                                           for binding in scenario_navigation.frame_bindings(navigation.changes))
    patrol_frames = patrol_edit and scenario_patrols.used_frames(patrol_edit.after).difference(patrol_edit.before.frames)
    if (mission_edit or player_edit or decal_edit or decorator_edit or neuticle_edit or light_edit or zone_edit
            or designer_edit or boxes or removed_boxes or navigation_frames or patrol_frames) and points is None and point_draft and point_draft.collection and (
            point_draft.source, point_draft.tags_root) == (str(path), str(root)):
        # Marker, profile and trigger renames can change the shared scripts. Carry the
        # unchanged point catalog through this transaction so its revision and
        # undo baseline acknowledge those changes and any shared frame additions.
        points = script_points.live_edit(context, point_draft)
    restore_reference_state = (object_edits.capture_references(context.scene)
                               if capture_rollback and prepared_resources and prepared_resources.object_blocks else None)
    object_changes, object_bindings = object_edits.collect(context, path, root)
    if light_edit is None and any(target == path and edit.devices and edit.devices.before != edit.devices.after
                                  for target, edit in object_changes):
        light_edit = lights.edit_for(context, path, root, include_unchanged=True)
    if flock_edit is None and any(target == path for target, _ in object_changes):
        # Creature placements share the ambient creature palette with flocks.
        flock_edit = flocks.edit_for(context, path, root, include_unchanged=True)
    from .object_authoring import validate_save
    validate_save(context, object_changes)
    controller = ai_authoring.live_controller(context)
    navigation_writer = controller.state.get('navigation') if controller and not controller.failed and (
        controller.root / controller.source).resolve() == path else None
    navigation_acknowledged = (navigation is not None and navigation_writer is not None
        and navigation_writer.source_revision == navigation.revision
        and navigation_writer.accepted == navigation.changes and not controller.navigation.error)
    flock_bindings = None
    if flock_edit and controller and (controller.root/controller.source).resolve() == path:
        from ...game.sapien_flocks import authored as flock_values
        from ...game.object_transform import key as tag_key
        from ...tags import scenario_flocks
        palette_loader = getattr(controller.state.get('placements'), 'palette_loader', None)
        for _, tag in scenario_flocks.palette_changes(flock_edit.before, flock_edit.after):
            if palette_loader is None or tag_key(tag) not in palette_loader.loaded:
                raise ValueError(controller.flocks.error or f'Wait for Sapien to load {tag} before saving the flock palette.')
        binding = controller.state.get('flocks')
        if binding and not controller.flocks.error:
            acknowledged, locations = binding.binding_snapshot
            if flock_values(acknowledged) == flock_values(flock_edit.after):
                flock_bindings = locations
    objectives_acknowledged = False
    sky_acknowledged = False
    wetness_acknowledged = False
    live_wetness = wetness.live_edits(context.scene, path, root) if wetness_edits and not restore_wetness_binding else ()
    if live_wetness and controller and (controller.root / controller.source).resolve() == path:
        sampler = controller.wetness
        wetness_acknowledged = bool(sampler.accepted == live_wetness and not sampler.error and
                                    not sampler.dirty and not controller.failed and not controller.authoring_busy)
        if not wetness_acknowledged:
            raise ValueError(sampler.error or 'Wetness edits are still syncing. Save again when they are ready.')
    if sky_edit and controller and (controller.root / controller.source).resolve() == path:
        binding = controller.state.get('skies')
        sampler = controller.skies
        sky_reindex_pending = sampler.requires_reload(context.scene)
        sky_acknowledged = bool(binding and binding.accepted == sky_edit.after and
                                binding.slots == skies.authored_slots(skies.draft_for(context.scene)) and
                                not sampler.error and not sampler.dirty and not controller.authoring_busy
                                and not sky_reindex_pending)
        if sky_reindex_pending and controller.authoring_busy:
            raise ValueError('Wait for the current Sapien edit before saving the sky order.')
        if not sky_acknowledged and not sky_reindex_pending:
            raise ValueError(sampler.error or 'Sky settings are still syncing. Save again when they are ready.')
    spawn_settings_acknowledged = False
    live_settings = spawn_settings_edit.live() if spawn_settings_edit else None
    environment_changed = spawn_settings.world_references.changed_groups(spawn_settings_edit)
    required_resources_changed = bool(spawn_settings_edit and
                                      spawn_settings_edit.before.required_resources != spawn_settings_edit.after.required_resources)
    map_flags_changed = ((spawn_settings_edit.before.map_flags or 0) ^ (spawn_settings_edit.after.map_flags or 0)
                         if spawn_settings_edit else 0)
    map_flags = spawn_settings.tags.map_flags
    saved_settings_to_reload = ' and '.join(label for label in (
        environment_changed, 'startup map flags' if map_flags_changed & map_flags.STARTUP_MASK else '') if label)
    if live_settings and live_settings.before != live_settings.after and controller and (controller.root / controller.source).resolve() == path:
        binding = controller.state.get('spawn_settings')
        sampler = controller.spawn_settings
        spawn_settings_acknowledged = bool(binding and binding.accepted == live_settings.after
                                           and not sampler.error and not sampler.dirty and not controller.authoring_busy)
        if not spawn_settings_acknowledged:
            raise ValueError(sampler.error or 'Spawn settings are still syncing. Save again when they are ready.')
        if (live_settings.before.default_vehicle_set != live_settings.after.default_vehicle_set
                and binding.vehicle_catalogue_pending(live_settings) and 'multiplayer tags' not in environment_changed):
            saved_settings_to_reload = ' and '.join(filter(None, (saved_settings_to_reload, 'default vehicle set')))
    location_acknowledged = False
    if location_edit and controller and not controller.failed and (controller.root / controller.source).resolve() == path:
        binding = controller.state.get('locations')
        location_acknowledged = bool(binding and binding.accepted == location_edit[1]
                                     and not controller.locations.error and not controller.locations.dirty
                                     and not controller.authoring_busy)
        if not location_acknowledged:
            raise ValueError(controller.locations.error or 'Named location volumes are still syncing. Save again when they are ready.')
    if objective_edit:
        from ...game.sapien_inspection import acknowledged
        try:
            acknowledged(controller, path, objective_draft.snapshot(context.scene))
            objectives_acknowledged = True
        except ValueError:
            pass  # Offline saves and pending drafts still require a live reload.
    if mission_edit and controller and (controller.root/controller.source).resolve() == path.resolve():
        binding = controller.state.get('mission')
        sample = mission.live_edit(context, mission.draft_for(context.scene))
        if (controller.failed or controller.authoring_busy or controller.mission.dirty or not binding
                or not live_matches(binding.accepted, sample) or controller.mission.error):
            raise ValueError(controller.mission.error or 'Mission markers are still syncing. Save again when they are ready.')
    if title_edit and controller and (controller.root/controller.source).resolve() == path.resolve():
        binding = controller.state.get('titles')
        sampler = controller.titles
        if (controller.failed or controller.authoring_busy or sampler.dirty or not binding
                or not live_matches(binding.accepted, title_edit)
                or not titles.same_translation(binding.accepted.chapter, title_edit.chapter) or sampler.error):
            raise ValueError(sampler.error or 'Cutscene titles are still syncing. Save again when they are ready.')
    if decal_edit and controller and (controller.root/controller.source).resolve() == path.resolve():
        binding = controller.state.get('decals')
        sample = decals.live_edit(context, decals.draft_for(context.scene))
        if (controller.failed or controller.authoring_busy or controller.decals.dirty or not binding
                or not live_matches(binding.accepted, sample) or controller.decals.error):
            raise ValueError(controller.decals.error or 'Decals are still syncing. Save again when they are ready.')
    if decorator_edit and controller and (controller.root/controller.source).resolve() == path.resolve():
        binding = controller.state.get('decorators')
        sample = decorators.live_edit(context, decorators.draft_for(context.scene))
        if (controller.failed or controller.authoring_busy or controller.decorators.dirty or not binding
                or not live_matches(binding.accepted, sample) or controller.decorators.error):
            raise ValueError(controller.decorators.error or 'Decorators are still syncing. Save again when they are ready.')
    if neuticle_edit and controller and (controller.root/controller.source).resolve() == path.resolve():
        binding = controller.state.get('neuticles')
        if (controller.failed or controller.authoring_busy or controller.neuticles.dirty or not binding
                or not live_matches(binding.accepted, neuticle_edit) or controller.neuticles.error):
            raise ValueError(controller.neuticles.error or 'Particle emitters are still syncing. Save again when they are ready.')
    if light_edit and controller and (controller.root/controller.source).resolve() == path.resolve():
        binding = controller.state.get('lights')
        if (controller.failed or controller.authoring_busy or controller.lights.dirty or not binding
                or not live_matches(binding.accepted, light_edit) or controller.lights.error):
            raise ValueError(controller.lights.error or 'Light volumes are still syncing. Save again when they are ready.')
    if player_edit and controller and (controller.root/controller.source).resolve() == path.resolve():
        binding = controller.state.get('players')
        sample = players.live_edit(context, players.draft_for(context.scene))
        if (controller.failed or controller.authoring_busy or controller.players.dirty or not binding
                or not live_matches(binding.accepted, sample) or controller.players.error):
            raise ValueError(controller.players.error or 'Player definitions are still syncing. Save again when they are ready.')
    if zone_edit and generated_zones is None and controller and (controller.root/controller.source).resolve() == path.resolve():
        binding = controller.state.get('zone_sets')
        if (controller.failed or controller.authoring_busy or controller.zone_sets.dirty or not binding
                or not live_matches(binding.accepted, zone_edit) or controller.zone_sets.error):
            raise ValueError(controller.zone_sets.error or 'Zone sets are still syncing. Save again when they are ready.')
        sky_binding = controller.state.get('skies')
        if sky_binding is not None:
            sky_draft = skies.draft_for(context.scene)
            if sky_draft and (sky_draft.source, sky_draft.root) == (str(path), str(root)):
                saved = skies.saved_slots(sky_draft)
                target = saved + tuple(slot for slot in skies.authored_slots(sky_draft) if slot not in saved)
                zone_visibility = binding.visibility_for_save(zone_edit, target, sky_binding.initial_slots)
        if zone_visibility is None:
            zone_visibility = dict(binding.generated)
    if cue_edit and (controller or not cues.tags.direct_edits_only(cue_edit)):
        binding=controller.state.get('cues') if controller else None
        if (not controller or (controller.root/controller.source).resolve()!=path.resolve() or controller.failed
                or controller.authoring_busy or controller.cues.dirty or not binding
                or not live_matches(binding.accepted, cue_edit) or controller.cues.error):
            raise ValueError('Connect Sapien Live View and wait for AI cues to finish syncing before saving.')
        cue_bindings=binding.prepared
    if air_edit and air_hints.tags.values(air_hints.tags.inherited(air_edit)) != air_hints.tags.values(air_edit.after):
        binding = controller.state.get('air_hints') if controller else None
        if (not controller or (controller.root/controller.source).resolve() != path.resolve() or controller.failed
                or controller.authoring_busy or controller.air_hints.dirty or not binding
                or not live_matches(binding.accepted, air_edit) or controller.air_hints.error):
            raise ValueError('Connect Sapien Live View and wait for flying AI hints to finish syncing before saving.')
        air_bindings = binding.prepared
    # Compaction can carry untouched patrols through to reindex their links.
    # These rows already have saved sectors; only authored edits need a live
    # binding snapshot.
    if patrols_authored and controller and (controller.root/controller.source).resolve() == path.resolve():
        binding = controller.state.get('patrols')
        if (controller.failed or controller.authoring_busy or controller.patrols.dirty or not binding
                or not live_matches(binding.accepted, patrol_edit) or controller.patrols.error):
            raise ValueError(controller.patrols.error or 'Patrols are still syncing. Save again when they are ready.')
        patrol_bindings = dict(binding.prepared)
    elif patrols_authored:
        from . import patrol_waypoint_frames, script_point_frames
        if script_point_frames.offline(context):
            bind_saved_patrol = patrol_waypoint_frames.save_bindings
    if designer_edit and controller and (controller.root/controller.source).resolve() == path.resolve():
        binding = controller.state.get('designer_zones')
        if (controller.failed or controller.authoring_busy or controller.designer_zones.dirty or not binding
                or not live_matches(binding.accepted, designer_edit) or controller.designer_zones.error):
            raise ValueError(controller.designer_zones.error or 'Designer zones are still syncing. Save again when they are ready.')
    jump_connections = None
    point_bindings = None
    if points and controller and (controller.root/controller.source).resolve() == path.resolve():
        draft = script_points.draft_for(context.scene)
        sample = script_points.live_edit(context, draft)
        binding = controller.state.get('script_points')
        acknowledged = binding and (live_matches(binding.accepted, sample) or (
            replaying() and binding.accepted is not None and script_points.matches_history(binding, sample, draft)))
        if (controller.failed or controller.authoring_busy or controller.script_points.dirty
                or not acknowledged or controller.script_points.error):
            raise ValueError(controller.script_points.error or 'Script points are still syncing. Save again when they are ready.')
        point_bindings = dict(binding.prepared)
    if (hints and controller and (controller.root/controller.source).resolve() == path.resolve()
            and not jump_hints.requires_build(context.scene, hints)):
        binding = controller.state.get('jumps')
        sample = jump_hints.collect(context, jump_hints.draft_for(context.scene))
        if sample is None:
            sample = jump_hints.tags.Edit(jump_hints.draft_for(context.scene).revision, {}, ())
        if controller.failed or not binding or not live_matches(binding.accepted, sample) or not binding.prepared:
            raise ValueError(controller.jumps.error or 'Hint connections are still syncing. Save again when the hint is ready.')
        if not binding.rebuild_required:
            jump_connections = jump_hints.prepared_for_save(context.scene, binding.prepared)
    if hierarchy and controller and 'ai' in controller.state and (controller.root/controller.source).resolve() == path.resolve():
        import json
        controller.state['ai'].palette_loader.validate_ai_save(json.loads(hierarchy.after)['palettes'])
    if attachment_edit is not None and navigation != attachment_edit:
        raise ValueError('AI navigation edits changed during attachment. Save again to check the new positions.')
    if not (replaying() or prepared_resources or source_edit or boxes or removed_boxes or spawns or objective_edit or cluster_edit or navigation or generated_navigation or hints or well_edit or points or mission_edit or player_edit or decal_edit or decorator_edit or flock_edit or zone_edit or generated_zones or designer_edit or patrol_edit or air_edit or cue_edit or object_changes or hierarchy or cubemap_edit or generated_cubemaps or airprobe_edit or generated_airprobes or boundary_edit or scavenger_edit or ceiling_designs or title_edit or location_edit or spawn_settings_edit or sky_edit or wetness_edits or generated_wetness or performance_pending or dialogue_edit or text_edit):
        return f'No editable scenario data for {path.name} in this scene.', None
    if any(ob.library is not None or ob.override_library is not None for ob in (*boxes, *spawns)):
        raise ValueError('Make the linked scenario markers local before saving them to the tag.')

    if any(ob.mode == 'EDIT' for ob in boxes):
        for ob in boxes:
            if ob.mode == 'EDIT':
                ob.update_from_editmode()
        context.view_layer.update()
    graph = context.evaluated_depsgraph_get() if boxes or spawns else None
    trigger_edit = trigger_volumes.live_edit(context, path, boxes, graph) if boxes or removed_boxes else None
    box_revision = trigger_edit.revision if trigger_edit else ''
    if trigger_edit and controller and (controller.root/controller.source).resolve() == path.resolve():
        binding = controller.state.get('triggers')
        accepted = binding.accepted if binding else None
        matches = accepted == trigger_edit or (replaying() and trigger_volumes.same_authored_volumes(accepted, trigger_edit))
        if (controller.failed or controller.authoring_busy or controller.triggers.dirty or not binding
                or not matches or controller.triggers.error):
            raise ValueError(controller.triggers.error or 'Trigger volumes are still syncing. Save again when they are ready.')
    merge_coverage = None
    if prepared_resources and prepared_resources.object_blocks:
        merge_coverage = object_edits.merge_coverage(path, root, prepared_resources.object_blocks, object_bindings)
    result = scenario_edits.save(
        path, root, box_revision=box_revision,
        boxes=tuple(shape for _, shape in trigger_edit.volumes) if trigger_edit else (),
        box_ids=tuple(key for key, _ in trigger_edit.volumes) if trigger_edit else (),
        removed_boxes=removed_boxes,
        spawns=tuple(ai.spawn_edit(ob, context, graph) for ob in spawns),
        objectives=objective_edit,
        clusters=cluster_edit,
        navigation=navigation,
        navigation_build=generated_navigation,
        attachments=attachments,
        bind_saved_firing=bind_saved_firing,
        jump_hints=hints,
        well_hints=well_edit,
        jump_connections=jump_connections,
        script_points=points,
        observed_script_points=script_points.observed_catalog(context.scene, path, root) if points is None else None,
        mission=mission_edit, titles=title_edit, performances=performance_edit, locations=location_edit,
        mission_dialogue=dialogue_edit, mission_text=text_edit,
        spawn_settings=spawn_settings_edit, skies=sky_edit, wetness=wetness_edits, wetness_build=generated_wetness,
        players=player_edit, decals=decal_edit, decorators=decorator_edit, flocks=flock_edit, flock_bindings=flock_bindings,
        neuticles=neuticle_edit, lights=light_edit, cubemaps=cubemap_edit, boundaries=boundary_edit, scavenger=scavenger_edit,
        airprobes=airprobe_edit, airprobe_build=generated_airprobes, cubemap_build=generated_cubemaps,
        ceiling_designs=ceiling_designs,
        zone_sets=zone_edit,
        zone_build=generated_zones,
        designer_zones=designer_edit,
        patrols=patrol_edit, patrol_bindings=patrol_bindings, bind_saved_patrol=bind_saved_patrol,
        air_hints=air_edit, air_hint_bindings=air_bindings,
        cues=cue_edit, cue_bindings=cue_bindings,
        zone_visibility=zone_visibility,
        script_point_bindings=point_bindings,
        objects=object_changes,
        ai=hierarchy,
        ai_task_sources=objective_sources,
        structure_build=generated_structure,
        resource_layout=prepared_resources,
        script_sources=source_edit,
        capture_rollback=capture_rollback,
    )
    indices, stamp, box_count = result.boxes
    restore_triggers = (lambda: None) if trigger_resource_merge or trigger_edit is None else trigger_volumes.accept_saved(
        context.scene, path, boxes, indices, stamp)
    box_bindings = []
    spawn_bindings = []
    placement_layout = result.placement_layout if not (prepared_resources and prepared_resources.object_blocks) else None
    restore_objects = object_edits.accept(context, result.objects, object_bindings, layout_source=path,
                                       placement_layout=placement_layout)
    restore_ai = ai_authoring.accept_saved(context, result.ai)
    from .. import haloscript_dropped_placements
    kept_before = [(item, item.value, item.export_token, item.error) for item in haloscript_dropped_placements.records]
    if any(saved.count for _, saved in result.objects):
        haloscript_dropped_placements.exported([ob for _, rows in object_bindings for ob in rows])
    restore_objectives = objective_draft.accept_saved(context.scene, result.objectives)
    if result.navigation_build or result.navigation_build_restored:
        objective_state = context.scene.nwo_objective_draft
        if objective_state.source == str(path):
            previous_revision = objective_state.revision
            objective_state.revision = result.navigation.revision
            rollback_objectives = restore_objectives

            def restore_objectives():
                objective_state.revision = previous_revision
                rollback_objectives()
    restore_clusters = clusters.accept_saved(context.scene, result.clusters)
    restore_hints = jump_hints.accept_saved(context.scene, result.jump_hints)
    well_rebuild = jump_hints.needs_rebuild(context.scene, path, wells=True)
    restore_wells = jump_hints.accept_wells(context.scene, result.well_hints)
    if result.well_hints:
        jump_hints.set_rebuild_needed(context.scene, path, True, wells=True)
    restore_script_points = script_points.accept_saved(context.scene, result.script_points)
    restore_mission = mission.accept_saved(context.scene, result.mission)
    restore_titles = titles.accept_saved(context.scene, path, root, result.titles, result.chapter_text)
    restore_locations = named_locations.accept_saved(context.scene, result.locations)
    restore_spawn_settings = spawn_settings.accept_saved(context.scene, path, root, result.spawn_settings)
    restore_skies = skies.accept_saved(context.scene, path, root, result.skies, asset_sky_paths)
    restore_wetness_build = wetness_build.accept_saved(context.scene, generated_wetness)
    restore_zone_build = zone_build.accept_saved(context.scene, path, generated_zones)
    restore_wetness = wetness.accept_saved(context.scene, path, result.wetness)
    restore_performances = performances.accept_saved(context.scene, path, root, result.performances)
    restore_players = players.accept_saved(context.scene, result.players)
    restore_decals = decals.accept_saved(context.scene, result.decals)
    restore_decorators = decorators.accept_saved(context.scene, result.decorators)
    restore_flocks = flocks.accept_saved(context.scene, result.flocks)
    restore_neuticles = neuticles.accept_saved(context.scene, result.neuticles)
    restore_lights = lights.accept_saved(context.scene, result.lights)
    restore_cubemaps = cubemaps.accept_saved(context, path, result.cubemaps)
    restore_cubemap_build = cubemap_build.accept_saved(context.scene, path, generated_cubemaps)
    restore_airprobes = airprobes.accept_saved(context, path, result.airprobes)
    restore_airprobe_build = airprobe_build.accept_saved(context.scene, path, generated_airprobes)
    restore_boundaries = boundaries.accept_saved(context.scene, result.boundaries)
    restore_ceiling_designs = ceiling_geometry.accept_saved(context.scene, result.ceiling_designs)
    restore_boundary_catalog = (boundaries.refresh_designs(context.scene, path, root, result.ceiling_designs)
                                if result.ceiling_designs else lambda: None)
    restore_scavenger = scavenger.accept_saved(context.scene, path, root, result.scavenger)
    restore_dialogue = mission_dialogue.accept_saved(context.scene, result.mission_dialogue)
    restore_mission_text = mission_text.accept_saved(context.scene, path, root, result.mission_text)
    restore_zones = zone_sets.accept_saved(context.scene, result.zone_sets)
    restore_patrols = patrols.accept_saved(context.scene, result.patrols)
    restore_air_hints = air_hints.accept_saved(context.scene, result.air_hints)
    restore_cues = cues.accept_saved(context.scene,result.cues)
    restore_designers = designer_zones.accept_saved(context.scene, result.designer_zones)
    zone_names_before = [(ob, ob.nwo_trigger_box.tag_name, ob.nwo_trigger_box.zone_set_uid) for ob in boxes]
    if result.zone_sets:
        changes = zone_sets.tags.renames(zone_edit.before, zone_edit.after)
        for ob, name, _ in zone_names_before:
            # The sampler may already have supplied the renamed spelling.
            b = zone_sets.tags.triggers.parse(name)
            target = changes.get(b.zone.casefold()) if b.kind in ('PREPARE', 'COMMIT') else None
            if target:
                prefix = name[:name.index(':')+1]
                ob.nwo_trigger_box.tag_name = prefix+target+(':'+b.suffix if ':' in name[len(prefix):] else '')
    nav_draft = navigation_edit.draft_for(context.scene)
    restore_navigation = lambda: None
    if nav_draft and Path(nav_draft.source) == path and (result.navigation or (result.jump_hints and result.jump_hints.connections) or (
            result.objectives and objective_edit and nav_draft.revision == objective_edit.revision)):
        revision = result.navigation.revision if result.navigation else (result.jump_hints.navigation_revision
                    if result.jump_hints and result.jump_hints.connections else result.objectives.revision)
        restore_navigation = navigation_edit.accept_saved(context.scene, result.navigation, revision)
    restore_navigation_build = navigation_rebuild.accept_saved(context.scene, path, generated_navigation)
    restore_structure = lambda: None
    restore_resources = lambda: None
    restore_script_sources = script_sources.accept_saved(context.scene, result.script_sources)
    from . import objectives
    restore_browser = (objectives.accept_saved(context, path, result.objectives, result.navigation, saved_ai=result.ai)
                       if hasattr(context.window_manager, 'nwo_objective_browser') else lambda: None)
    if box_count:
        for ob, index in zip(boxes, indices):
            props = ob.nwo_trigger_box
            if capture_rollback:
                box_bindings.append((props, props.index, props.baseline))
            props.index = index
            props.baseline = stamp
    for ob, (point, changed) in zip(spawns, result.spawns):
        if changed:
            if capture_rollback:
                old = {key: ob.nwo[key] for key in SPAWN_BINDING if key in ob.nwo}
                old['scenario_ai_rotation'] = tuple(old['scenario_ai_rotation'])
                spawn_bindings.append((ob, ob.name, old))
            ai.bind_saved_spawn(ob, point, root)

    merge_refresh = None

    def restore_bindings():
        if merge_refresh is not None:
            merge_refresh.restore()
        restore_structure()
        restore_resources()
        restore_script_sources()
        restore_navigation_build()
        restore_triggers()
        restore_objects()
        if restore_reference_state is not None:
            restore_reference_state()
        restore_ai()
        for item, value, export_token, error in kept_before:
            item.close()
            item.value, item.export_token, item.error = value, export_token, error
        restore_objectives()
        restore_clusters()
        if result.well_hints:
            jump_hints.set_rebuild_needed(context.scene, path, well_rebuild, wells=True)
        restore_wells()
        restore_hints()
        restore_script_points()
        restore_mission()
        restore_titles()
        restore_locations()
        restore_spawn_settings()
        restore_skies()
        restore_wetness()
        restore_wetness_build()
        restore_zone_build()
        restore_performances()
        restore_players()
        restore_decals()
        restore_decorators()
        restore_flocks()
        restore_neuticles()
        restore_lights()
        restore_cubemaps()
        restore_cubemap_build()
        restore_airprobes()
        restore_airprobe_build()
        restore_boundary_catalog()
        restore_boundaries()
        restore_ceiling_designs()
        restore_scavenger()
        restore_dialogue()
        restore_mission_text()
        restore_zones()
        restore_designers()
        restore_patrols()
        restore_air_hints()
        restore_cues()
        for ob, name, uid in zone_names_before:
            ob.nwo_trigger_box.tag_name = name
            ob.nwo_trigger_box.zone_set_uid = uid
        restore_navigation()
        restore_browser()
        for props, index, revision in box_bindings:
            props.index = index
            props.baseline = revision
        for ob, name, old in spawn_bindings:
            ob.name = name
            for key in SPAWN_BINDING:
                if key in old:
                    ob.nwo[key] = old[key]
                elif key in ob.nwo:
                    del ob.nwo[key]

    def rollback():
        scenario_edits.restore(result.rollback)
        restore_bindings()

    spawn_count = sum(changed for _, changed in result.spawns)
    objective_count = result.objectives.count if result.objectives else 0
    cluster_count = result.clusters.count if result.clusters else 0
    navigation_count = result.navigation.count if result.navigation else 0
    hint_count = result.jump_hints.count if result.jump_hints else 0
    script_point_count = result.script_points.count if result.script_points else 0
    mission_count = result.mission.count if result.mission else 0
    player_count = result.players.count if result.players else 0
    decal_count = result.decals.count if result.decals else 0
    decorator_count = result.decorators.count if result.decorators else 0
    flock_count = result.flocks.count if result.flocks else 0
    neuticle_count = result.neuticles.count if result.neuticles else 0
    light_count = result.lights.count if result.lights else 0
    zone_count = result.zone_sets.count if result.zone_sets else 0
    patrol_count = result.patrols.count if result.patrols else 0
    air_count = result.air_hints.count if result.air_hints else 0
    cue_count=result.cues.count if result.cues else 0
    designer_count = result.designer_zones.count if result.designer_zones else 0
    object_count = sum(saved.count for _, saved in result.objects)
    device_count = sum(saved.devices.count for _, saved in result.objects if saved.devices)
    ai_count = result.ai.count if result.ai else 0
    performance_count = result.performances[0] if result.performances is not None else 0
    other_than_settings_and_navigation = any((box_count, spawn_count, objective_count, cluster_count, hint_count, result.well_hints,
                         mission_count, player_count, decal_count, decorator_count, flock_count,
                         neuticle_count, light_count, zone_count, designer_count, patrol_count, air_count, cue_count,
                         object_count, ai_count, result.cubemaps is not None, result.boundaries is not None,
                         result.scavenger is not None, result.ceiling_designs, result.titles is not None,
                         result.locations is not None, result.skies is not None,
                         result.wetness, performance_count, restore_wetness_binding, result.zone_build,
                         result.zone_build_restored, generated_airprobes, restore_airprobe_lighting,
                         generated_cubemaps, restore_cubemap_lighting, result.navigation_build,
                         result.navigation_build_restored, result.structure_build, result.structure_restored,
                         result.resource_layout, result.resource_layout_restored, result.script_sources, result.mission_text))
    other_than_navigation_and_points = other_than_settings_and_navigation or result.spawn_settings is not None
    other_changes = bool(other_than_navigation_and_points or navigation_count or script_point_count)
    only_terrain_restore = (restore_terrain and not other_changes and result.airprobes is None
                            and result.mission_dialogue is None and not required_resources_changed
                            and not map_flags_changed and not saved_settings_to_reload)
    only_build_settings = ((required_resources_changed or map_flags_changed & map_flags.BUILD_MASK)
                           and not saved_settings_to_reload and live_settings.before == live_settings.after
                           and not (other_than_settings_and_navigation or navigation_count or script_point_count
                                    or result.airprobes is not None or result.mission_dialogue is not None))
    if not (other_changes or restore_terrain) and result.airprobes is None and result.mission_dialogue is None:
        return f'{path.name} is up to date.', rollback if result.rollback else None
    trigger_label = 'Triggers' if any(ob.nwo_trigger_box.kind == 'SECTOR' for ob in boxes) else 'Boxes'
    message = f'Saved {path.name} · {trigger_label} {box_count} · AI spawns {spawn_count}'
    if object_count > device_count:
        message += f' · Scenario objects {object_count-device_count}'
    if device_count:
        message += f' · Device groups {device_count}'
    if ai_count:
        message += ' · AI placements and squad settings'
    if objective_count:
        message += ' · AI objectives and tasks'
    if cluster_count:
        message += f' · Environment edits {cluster_count}'
    if navigation_count:
        message += f' · AI navigation edits {navigation_count}'
    if result.navigation_build:
        if generated_navigation.area is None:
            message += f' · Rebuilt {generated_navigation.count:,} navigation sectors'
            if generated_navigation.bsp_mask:
                message += f' in {generated_navigation.bsp_mask.bit_count()} BSP(s)'
                if skipped := (generated_navigation.requested_bsp_mask & ~generated_navigation.bsp_mask).bit_count():
                    message += f' · Sapien skipped {skipped} BSP(s)'
            if generated_navigation.jump_links:
                message += f' · Jump and vault links {generated_navigation.jump_links:,}'
            if generated_navigation.rail_links:
                message += f' · Giant rail links {generated_navigation.rail_links:,}'
        else:
            message += f' · Verified firing point bindings {generated_navigation.count:,}'
        if generated_navigation.unresolved:
            message += f' · Points without a verified binding {generated_navigation.unresolved:,}'
    elif result.navigation_build_restored:
        message += ' · Restored AI navigation'
    if result.structure_build:
        message += f' · Published rebuilt structure and {len(generated_structure.assets)} generated tags'
    elif result.structure_restored:
        message += ' · Restored the saved structure build'
    if result.resource_layout:
        if prepared_resources.action == 'CONSOLIDATE':
            message += ' · Consolidated the scenario resource layout'
        elif prepared_resources.action == 'MERGE':
            message += ' · Merged the selected scenario resource'
        else:
            message += f' · Published {len(prepared_resources.assets)} scenario resource files'
    elif result.resource_layout_restored:
        message += ' · Restored the scenario resource layout'
    if result.script_sources:
        message += ' · Saved HaloScript source links'
    if result.well_hints:
        message += f' · Outline hints {len(result.well_hints.rows)}'
    if hint_count:
        message += f' · Navigation hints {hint_count}'
        if result.jump_hints.connections: message += ' and navigation connections'
    if air_count:message += f' · Flying AI hints {air_count}'
    if decal_count:message += f' · Decals {decal_count}'
    if decorator_count:message += f' · Decorators {decorator_count}'
    if flock_count:message += f' · Flock edits {flock_count}'
    if neuticle_count:message += f' · Particle emitter edits {neuticle_count}'
    if light_count:message += f' · Light volume edits {light_count}'
    if result.cubemaps is not None:
        message += f' · Cubemap points {len(result.cubemaps)}'
    if generated_cubemaps is not None:
        message += f' · Cubemap reflection tags {len(generated_cubemaps.bitmaps)}'
        if generated_cubemaps.missing:
            message += f' · Points without captures {len(generated_cubemaps.missing)}'
    elif restore_cubemap_lighting:
        message += ' · Restored cubemap reflections'
    if result.airprobes is not None:
        message += f' · Airprobes {len(result.airprobes)}'
    if generated_airprobes is not None:
        if generated_airprobes.automatic:
            count = len(generated_airprobes.samples)
            message += f' · Baked airprobes for {count} BSP{"s" if count != 1 else ""}'
        else:
            message += f' · Manual lighting for {generated_airprobes.count} baked samples'
        if generated_airprobes.unmatched:
            message += f' · {len(generated_airprobes.unmatched)} probe names still need a lighting bake'
    elif restore_airprobe_lighting:
        message += ' · Restored baked airprobe samples'
    if result.boundaries is not None:
        message += ' · Soft boundaries'
    if result.ceiling_designs:
        message += f' · Ceiling collision in {len(result.ceiling_designs)} design(s)'
    if result.wetness:
        masks = sum(update.path.suffix.casefold() == '.bitmap' for update in result.wetness)
        if masks:
            message += f' · Wetness masks {masks}'
        probes = sum(update.path.suffix.casefold() == '.scenario_wetness_bsp_data' for update in result.wetness)
        if generated_wetness is not None:
            message += f' · Rebuilt wetness for {len(generated_wetness.sources)} BSP(s)'
        elif probes:
            message += f' · Wetness probe tags {probes}'
    if restore_wetness_binding and generated_wetness is None:
        message += ' · Restored wetness binding'
    if scavenger_edit is not None:
        message += f' · Scavenger-hunt links {len(result.scavenger.links)}'
    if result.mission_dialogue is not None:
        message += ' · Mission dialogue'
    if result.mission_text is not None:
        message += ' · Mission objective text'
    if cue_count:message += f' · AI cues {cue_count}'
    if patrol_count:message += f' · Patrol edits {patrol_count}'
    if designer_count:message += f' · Designer zones {designer_count}'
    if zone_count:message += f' · Zone sets {zone_count}'
    if result.zone_build:
        message += f' · Visibility and audibility rebuilt for {result.zone_build} zone set(s)'
    elif result.zone_build_restored:
        message += ' · Restored zone visibility and audibility'
    if player_count:
        message += f' · Player starts and profiles {player_count}'
    if mission_count:
        message += f' · Mission markers {mission_count}'
    if result.titles is not None:
        message += f' · Cutscene titles {len(result.titles.titles)}'
    if result.locations is not None:
        message += f' · Named location volumes {len(result.locations)}'
    if result.skies is not None:
        message += ' · Sky palette and BSP defaults'
    if result.spawn_settings is not None:
        previous, saved = spawn_settings_edit.before, result.spawn_settings
        if environment_changed:
            message += ' · ' + environment_changed.capitalize()
        if required_resources_changed:
            message += ' · Cache resource list'
        if map_flags_changed:
            message += ' · Map flags'
        if previous.world != saved.world:
            message += ' · World settings'
        if previous.identifiers != saved.identifiers:
            message += ' · Map identifiers'
        if previous.campaign_scoring != saved.campaign_scoring:
            message += ' · Campaign scoring'
        if previous.player_representations != saved.player_representations:
            message += ' · Player representations'
        if any(getattr(previous, field) != getattr(saved, field) for field in ('reset_height', 'players', 'objects')):
            message += ' · Multiplayer spawning'
        if previous.requisitions != saved.requisitions:
            message += ' · Playtest requisition palette'
        if previous.forge != saved.forge or previous.default_vehicle_set != saved.default_vehicle_set:
            message += ' · Forge catalogue'
    if performance_count:
        message += f' · Performance edits {performance_count}'
    if result.chapter_text is not None:
        message += ' · Chapter translations'
    if script_point_count:
        message += f' · Script point changes {script_point_count}'
    counts = result.navigation.attachment_counts if result.navigation else None
    if attachments is not None:
        counts = attachments.counts
    if counts:
        resolved, unresolved = counts
        if resolved:
            message += f' · Firing points attached {resolved}'
        if unresolved:
            message += f' · Firing points without a verified sector {unresolved}'
    line_hints_need_rebuild = jump_hints.needs_rebuild(context.scene, path)
    well_hints_need_rebuild = jump_hints.needs_rebuild(context.scene, path, wells=True)
    if line_hints_need_rebuild:
        message += ('. Rebuild AI Navigation before playtesting the saved hints.' if well_hints_need_rebuild
                    else '. Rebuild AI Navigation before previewing navigation hints.')
        reload_view = False
    elif nav_draft and Path(nav_draft.source) == path and navigation_edit.rebuild_needed(nav_draft):
        message += '. Update AI navigation before playtesting.'
    elif not reload_view:
        controller = ai_authoring.live_controller(context)
        synced_ai = False
        if ai_count and controller and not (box_count or spawn_count or objective_count or cluster_count or navigation_count or hint_count):
            # Compare the saved records to this scenario's acknowledged live draft.
            import json
            from ...game.sapien_ai import saved_rows_acknowledged
            binding = controller.state.get('ai')
            saved = json.loads(result.ai.data)
            if binding and (controller.root / controller.source).resolve() == path.resolve():
                from ...game.sapien_ai_palettes import state as project_palettes
                try: projected = project_palettes(saved, binding.loaded_palettes)
                except ValueError: projected = None
                synced_ai = projected is not None and saved_rows_acknowledged(binding, projected)
        live_triggers = (box_count and controller and not controller.failed
                         and (controller.root/controller.source).resolve() == path.resolve()
                         and not (spawn_count or objective_count or cluster_count or navigation_count or hint_count or object_count or ai_count))
        live_objects = (object_count and controller and not controller.failed and 'placements' in controller.state
                        and (controller.root/controller.source).resolve() == path.resolve()
                        and not (box_count or spawn_count or objective_count or cluster_count or navigation_count or hint_count or ai_count))
        live_clusters = (cluster_count and controller and not controller.failed and 'clusters' in controller.state
                         and (controller.root/controller.source).resolve() == path.resolve()
                         and not (box_count or spawn_count or objective_count or navigation_count or hint_count or object_count or ai_count))
        only_boundaries = (result.boundaries is not None and controller and not controller.failed
                           and (controller.root/controller.source).resolve() == path.resolve()
                           and not controller.boundaries.error
                           and not (box_count or spawn_count or objective_count or cluster_count or navigation_count or hint_count
                                    or script_point_count or mission_count or player_count or decal_count or decorator_count
                                    or flock_count or neuticle_count or light_count or zone_count or designer_count
                                    or patrol_count or air_count or cue_count or object_count or ai_count or result.cubemaps is not None))
        only_scavenger = (scavenger_edit is not None and controller and not controller.failed
                          and (controller.root/controller.source).resolve() == path.resolve()
                          and not controller.scavenger.error
                          and not (box_count or spawn_count or objective_count or cluster_count or navigation_count or hint_count
                                   or script_point_count or mission_count or player_count or decal_count or decorator_count
                                   or flock_count or neuticle_count or light_count or zone_count or designer_count
                                   or patrol_count or air_count or cue_count or object_count or ai_count
                                   or result.cubemaps is not None or result.boundaries is not None))
        only_titles = (title_edit is not None and controller and 'titles' in controller.state
                       and not (box_count or spawn_count or objective_count or cluster_count or navigation_count
                                or hint_count or script_point_count or mission_count or player_count or decal_count
                                or decorator_count or flock_count or neuticle_count or light_count or zone_count
                                or designer_count or patrol_count or air_count or cue_count or object_count or ai_count
                                or result.cubemaps is not None or result.boundaries is not None or scavenger_edit))
        only_locations = location_acknowledged and not (
            box_count or spawn_count or objective_count or cluster_count or navigation_count or hint_count
            or script_point_count or mission_count or player_count or decal_count or decorator_count or flock_count
            or neuticle_count or light_count or zone_count or designer_count or patrol_count or air_count or cue_count
            or object_count or ai_count or result.cubemaps is not None or result.boundaries is not None or scavenger_edit
            or result.ceiling_designs or title_edit or performance_count or spawn_settings_edit)
        only_spawn_settings = spawn_settings_acknowledged and not saved_settings_to_reload and not (
            box_count or spawn_count or objective_count or cluster_count or navigation_count or hint_count
            or script_point_count or mission_count or player_count or decal_count or decorator_count or flock_count
            or neuticle_count or light_count or zone_count or designer_count or patrol_count or air_count or cue_count
            or object_count or ai_count or result.cubemaps is not None or result.boundaries is not None or scavenger_edit
            or result.ceiling_designs or title_edit or performance_count or location_edit)
        only_navigation = (navigation_count and navigation_acknowledged and not (
            box_count or spawn_count or objective_count or cluster_count or hint_count or script_point_count
            or mission_count or player_count or decal_count or decorator_count or flock_count or neuticle_count
            or light_count or zone_count or designer_count or patrol_count or air_count or cue_count or object_count
            or ai_count or result.cubemaps is not None or result.boundaries is not None or scavenger_edit
            or performance_count or title_edit or result.ceiling_designs))
        live_jumps = (hint_count and result.jump_hints.connections and controller and not controller.failed
                      and not (box_count or spawn_count or objective_count or cluster_count or navigation_count or object_count or ai_count))
        only_script_points = script_point_count and point_bindings is not None and not (
            box_count or spawn_count or objective_count or cluster_count or navigation_count or hint_count or object_count or ai_count)
        live_navigation_and_points = (navigation_count and script_point_count and navigation_acknowledged
                                      and point_bindings is not None and not other_than_navigation_and_points
                                      and not device_count
                                      and result.airprobes is None and result.mission_dialogue is None)
        only_mission = mission_count and controller and 'mission' in controller.state and not (box_count or spawn_count or objective_count or cluster_count or navigation_count or hint_count or script_point_count or object_count or ai_count)
        only_players = player_count and controller and 'players' in controller.state and not (box_count or spawn_count or objective_count or cluster_count or navigation_count or hint_count or script_point_count or mission_count or object_count or ai_count)
        only_zones = (zone_count or designer_count) and controller and 'zone_sets' in controller.state and not (spawn_count or objective_count or cluster_count or navigation_count or hint_count or script_point_count or mission_count or player_count or object_count or ai_count)
        only_patrols = patrol_count and patrol_bindings is not None and not (spawn_count or objective_count or cluster_count or navigation_count or hint_count or script_point_count or mission_count or player_count or object_count or ai_count or zone_count or designer_count)
        only_air = air_count and air_bindings is not None and not (box_count or spawn_count or objective_count or cluster_count or navigation_count or hint_count or script_point_count or mission_count or player_count or object_count or ai_count or zone_count or designer_count or patrol_count)
        only_objectives = objective_count and objectives_acknowledged and not (box_count or spawn_count or cluster_count or navigation_count or hint_count or script_point_count or mission_count or player_count or decal_count or zone_count or designer_count or patrol_count or air_count or cue_count or object_count or ai_count)
        only_decals = decal_count and controller and 'decals' in controller.state and not (box_count or spawn_count or objective_count or cluster_count or navigation_count or hint_count or script_point_count or mission_count or player_count or zone_count or designer_count or patrol_count or air_count or cue_count or object_count or ai_count)
        only_dressing = (decal_count or decorator_count or neuticle_count or light_count) and controller and not controller.failed and (
            controller.root/controller.source).resolve()==path.resolve() and (not decal_count or 'decals' in controller.state) and (
            not decorator_count or 'decorators' in controller.state) and (not neuticle_count or 'neuticles' in controller.state) and (
            not light_count or 'lights' in controller.state) and not (
            box_count or spawn_count or objective_count or cluster_count or navigation_count or hint_count or script_point_count or mission_count or player_count or zone_count or designer_count or patrol_count or air_count or cue_count or object_count or ai_count)
        if result.ceiling_designs and controller and (controller.root/controller.source).resolve() == path:
            accepted = controller.boundaries.collision_accepted
            collision_live = not controller.failed and all(
                accepted.get(update.path.relative_to(root).as_posix()) == update.baseline
                for update in result.ceiling_designs)
            ceiling_message = ('. Ceiling collision is updated in Sapien.' if collision_live
                               else '. Check Soft Boundaries for Live View status.')
        else:
            ceiling_message = '. Open this scenario in Sapien Live View to preview the built ceiling collision.'
        message += ('. AI navigation and script points are updated in Sapien.' if live_navigation_and_points else
                    '. Check the performance inspector for Live View status.' if performance_count and view else '. Open Sapien Live View to preview.' if performance_count else ceiling_message if result.ceiling_designs else '. Set dressing is updated in Sapien.' if only_dressing else '. Decal projections are updated in Sapien.' if only_decals else '. AI objectives and tasks are updated in Sapien.' if only_objectives else '. AI cues are updated in Sapien.' if cue_count and cue_bindings is not None else '. AI cues saved.' if cue_count else '. Flying AI routes are updated in Sapien; running AI is preserved.' if only_air else '. Patrols are updated in Sapien.' if only_patrols else '. Zone sets are updated in Sapien; use Activate to change the loaded set.' if only_zones else '. Player starts and profiles are updated in Sapien; existing players keep their current equipment.' if only_players else '. Mission markers are updated in Sapien.' if only_mission else '. Script points are updated in Sapien; repeat the command to use the new destination.' if only_script_points else
                    '. Object and AI changes are syncing to Sapien; use Re-place Squad to test loadouts.' if synced_ai and object_count else
                    '. Navigation routes are updated in Sapien; running AI is preserved.' if live_jumps else
                    '. AI navigation is updated in Sapien.' if only_navigation else
                    '. Object changes are syncing to Sapien.' if live_objects else
                    '. Trigger changes are syncing to Sapien.' if live_triggers else
                    '. Environment edits are syncing to Sapien.' if live_clusters else
                    '. Boundary changes are syncing to Sapien.' if only_boundaries else
                    '. Scavenger-hunt links are syncing to Sapien.' if only_scavenger else
                    '. Cutscene titles are updated in Sapien.' if only_titles else
                    '. Named location volumes are updated in Sapien.' if only_locations else
                    '. Scenario settings are updated in Sapien.' if only_spawn_settings else
                    '. Re-place Squad to test the saved spawn settings.' if synced_ai else '. Reload Live View to preview.')
    if result.mission_dialogue is not None and not other_changes and result.airprobes is None and not reload_view:
        dialogue_controller = mission_dialogue.controller_for(context)
        writer = dialogue_controller.state.get('mission_dialogue') if dialogue_controller else None
        if writer and not dialogue_controller.mission_dialogue.error and writer.current == result.mission_dialogue:
            message = message.removesuffix('. Reload Live View to preview.') + '. Mission dialogue is updated in Sapien.'
    if flock_count and not reload_view and view and view.scene == context.scene:
        controller = ai_authoring.live_controller(context)
        writer = controller.state.get('flocks') if controller and (controller.root/controller.source).resolve() == path else None
        saved_volume_indices = dict(zip((key for key, _ in trigger_edit.volumes), indices)) if trigger_edit else {}
        synced = writer and writer.matches_saved(result.flocks.catalog, saved_volume_indices)
        other = (box_count or spawn_count or objective_count or cluster_count or navigation_count or hint_count or
                 script_point_count or mission_count or player_count or decal_count or decorator_count or neuticle_count or light_count or zone_count or
                 designer_count or patrol_count or air_count or cue_count or object_count or ai_count)
        if synced and not other:
            message = message.removesuffix('. Reload Live View to preview.')+'. Flocks are updated in Sapien.'
        elif not synced and not message.endswith('. Reload Live View to preview.'):
            message += ' Reload Live View to preview the saved flock changes.'
    if result.skies is not None and view and view.scene == context.scene and not reload_view:
        if not sky_acknowledged:
            if 'Reload Live View' not in message:
                message += ' Reload Live View to apply the sky changes.'
        else:
            only_sky = not (box_count or spawn_count or objective_count or cluster_count or navigation_count
                            or hint_count or script_point_count or mission_count or player_count or decal_count
                            or decorator_count or flock_count or neuticle_count or light_count or zone_count
                            or designer_count or patrol_count or air_count or cue_count or object_count or ai_count
                            or result.cubemaps is not None or result.boundaries is not None or scavenger_edit
                            or result.ceiling_designs or title_edit or performance_count or location_edit
                            or spawn_settings_edit)
            if only_sky:
                message = message.removesuffix('. Reload Live View to preview.') + '. Sky settings are updated in Sapien.'
    if (generated_wetness is not None or restore_wetness_binding) and view and view.scene == context.scene:
        sampler = wetness.live_sampler(context.scene, path)
        if sampler is not None:
            if generated_wetness is not None:
                sampler.reload_bsps.update(src.bsp for src in generated_wetness.sources)
            if restore_wetness_binding:
                sampler.reload_all = True
        if not reload_view and generated_airprobes is None and not restore_airprobe_lighting:
            message = message.removesuffix('. Reload Live View to preview.') + '. Reload Live View to apply rebuilt wetness.'
    elif result.wetness and view and view.scene == context.scene and not reload_view:
        if wetness_acknowledged:
            only_wetness = not any((box_count, spawn_count, objective_count, cluster_count, navigation_count,
                                    hint_count, script_point_count, mission_count, player_count, decal_count,
                                    decorator_count, flock_count, neuticle_count, light_count, zone_count, designer_count,
                                    patrol_count, air_count, cue_count, object_count, ai_count, result.cubemaps is not None,
                                    result.boundaries is not None, scavenger_edit, result.ceiling_designs, title_edit,
                                    performance_count, location_edit, spawn_settings_edit, sky_edit))
            if only_wetness:
                message = message.removesuffix('. Reload Live View to preview.') + '. Wetness is updated in Sapien.'
        elif 'Reload Live View' not in message:
            message = message.rstrip('.') + '. Reload Live View to apply the painted wetness.'
    if (result.zone_build or result.zone_build_restored) and view and view.scene == context.scene and not reload_view:
        message = message.removesuffix('. Reload Live View to preview.').rstrip('.')
        message += '. Reload Live View to apply visibility. Use Preview Audibility for the loaded set.'
    if (result.navigation_build or result.navigation_build_restored) and not reload_view:
        if navigation_rebuild.matching_view(context, path, root) is not None:
            message = message.removesuffix('. Reload Live View to preview.').rstrip('.')
            message += '. Reload Live View to apply the saved navigation.'
    if result.airprobes is not None and generated_airprobes is None and not restore_airprobe_lighting:
        airprobe_sampler = airprobes.live_sampler(context, path)
        active_controller = getattr(view, 'sapien_sync', None)
        active_writer = active_controller.state.get('airprobes') if airprobe_sampler and active_controller.state else None
        if not other_changes and active_writer and active_writer.current == result.airprobes and not airprobe_sampler.error:
            message = message.removesuffix('. Reload Live View to preview.').rstrip('.') + '. Airprobe definitions are live.'
        message = message.rstrip('.') + '. A lighting build updates baked airprobe samples.'
    if (generated_airprobes is not None or restore_airprobe_lighting) and view and view.scene == context.scene:
        if sampler := wetness.live_sampler(context.scene, path):
            sampler.reload_all = True
        if not reload_view:
            message = message.removesuffix('. Reload Live View to preview.').rstrip('.')
            changes = ('rebuilt wetness and baked airprobe lighting'
                       if generated_wetness is not None or restore_wetness_binding else 'baked airprobe lighting')
            message += f'. Reload Live View to apply {changes}.'
    if (generated_cubemaps is not None or restore_cubemap_lighting) and view and view.scene == context.scene and not reload_view:
        message = message.removesuffix('. Reload Live View to preview.').rstrip('.')
        message += '. Reload Live View to apply cubemap reflections.'
    if result.structure_build or result.structure_restored:
        if (state := clusters.browser(context)) is not None and state.source == str(path):
            clusters.load_browser(context, path, root, reload=True, discard=True)
        if view and view.scene == context.scene and not reload_view and 'Reload Live View' not in message:
            message = message.rstrip('.') + '. Reload Live View to apply the saved structure.'
    if (result.resource_layout or result.resource_layout_restored) and view and view.scene == context.scene and not reload_view:
        message = message.removesuffix('. Reload Live View to preview.').rstrip('.')
        message += '. Reload Live View to apply the saved resource layout.'
    if only_build_settings and not reload_view:
        build_message = ('. The next lighting or cache build will use the saved settings.'
                         if map_flags_changed & map_flags.BUILD_MASK else '. The next cache build will use the saved setting.')
        message = message.removesuffix('. Reload Live View to preview.').rstrip('.') + build_message
    if saved_settings_to_reload and view and view.scene == context.scene and not reload_view:
        message = message.removesuffix('. Reload Live View to preview.').rstrip('.')
        message += f'. Reload Live View to apply the {saved_settings_to_reload}.'
    if result.mission_text is not None and view and view.scene == context.scene and not reload_view:
        message = message.removesuffix('. Reload Live View to preview.').rstrip('.') + '. Reload Live View to use the saved objective text.'
    if (result.well_hints and view and view.scene == context.scene and not well_hints_need_rebuild
            and not reload_view and 'Reload Live View' not in message):
        message += ' Reload Live View to load the saved outline hints.'
    if (prepared_resources and 'sound scenery' in prepared_resources.object_blocks
            and context.scene.nwo_cluster_draft.source == str(path)
            and any(changed for name, _, _, changed in prepared_resources.merged
                    if name in {'acoustic sectors', 'acoustic transitions'})):
        message = message.rstrip('.') + '. Reload Cluster Data to refresh the acoustic editor.'
    if (prepared_resources and 'effect scenery' in prepared_resources.object_blocks
            and (draft := neuticles.draft_for(context.scene)) is not None and draft.source == str(path)
            and any(changed for name, _, _, changed in prepared_resources.merged
                    if name in {neuticles.tags.PALETTE, neuticles.tags.PLACEMENTS})):
        message = message.rstrip('.') + '. Reload Halo Set Dressing to refresh particle emitters.'
    if (prepared_resources and 'creatures' in prepared_resources.object_blocks
            and (draft := flocks.draft_for(context.scene)) is not None and draft.source == str(path)
            and any(changed for name, _, _, changed in prepared_resources.merged if name == 'creature palette')):
        message = message.rstrip('.') + '. Reload Halo Set Dressing to refresh the flock palette.'
    if (prepared_resources and (draft := lights.draft_for(context.scene)) is not None and draft.source == str(path)
            and any(changed for name, _, _, changed in prepared_resources.merged
                    if name in {lights.tags.PLACEMENTS, lights.tags.PALETTE})):
        message = message.rstrip('.') + '. Reload Halo Set Dressing to refresh the lights.'
    if (prepared_resources and (draft := decorators.draft_for(context.scene)) is not None and draft.source == str(path)
            and any(name == 'decorators' and changed for name, _, _, changed in prepared_resources.merged)):
        message = message.rstrip('.') + '. Reload Halo Set Dressing to refresh decorator sources.'
    if (prepared_resources and (draft := mission.draft_for(context.scene)) is not None and draft.source == str(path)
            and any(changed for name, _, _, changed in prepared_resources.merged
                    if name in {mission.tags.BLOCKS['FLAG'], mission.tags.BLOCKS['CAMERA']})):
        message = message.rstrip('.') + '. Reload Halo Mission Editing to refresh the cutscene markers.'
    if prepared_resources and performance_edit is not None and any(
            name == performances.tags.BLOCK and changed for name, _, _, changed in prepared_resources.merged):
        message = message.rstrip('.') + '. Reload Halo Mission Editing to refresh performances.'
    if (prepared_resources and (draft := skies.draft_for(context.scene)) is not None and draft.source == str(path)
            and any(name == skies.tags.SKIES and changed for name, _, _, changed in prepared_resources.merged)):
        message = message.rstrip('.') + '. Reload BSP & Cluster Data to refresh sky settings.'
    if (prepared_resources and cubemaps.collection_for(context.scene, path) is not None and any(
            name == cubemaps.tags.BLOCK and changed for name, _, _, changed in prepared_resources.merged)):
        message = message.rstrip('.') + '. Reload Halo Set Dressing to refresh the cubemap points.'
    if trigger_resource_merge and trigger_volumes.ledger(context.scene, path)[1]:
        message = message.rstrip('.') + '. Reload Trigger Volumes to refresh the Blender shapes.'
    if (trigger_resource_merge and (draft := named_locations.draft_for(context.scene)) is not None
            and draft.source == str(path) and any(
                name == named_locations.tags.BLOCK and changed for name, _, _, changed in prepared_resources.merged)):
        message = message.rstrip('.') + '. Reload Halo Mission Editing to refresh the named locations.'
    if prepared_resources and (prepared_resources.source_updates or any(
            name == 'source files' and changed for name, _, _, changed in prepared_resources.merged)):
        message = message.rstrip('.') + '. Use Compile Scripts to apply source changes.'
    if result.script_sources:
        message = message.removesuffix('. Reload Live View to preview.').rstrip('.')
        message += '. Use Compile Scripts to apply source changes.'
    if merge_coverage is not None:
        from .objects import refresh_scenario_objects
        try:
            refreshed = refresh_scenario_objects(context, scenario_path=path, tags_root=root, game='reach',
                                                 merge=(prepared_resources.candidate, merge_coverage),
                                                 capture_rollback=capture_rollback)
            if capture_rollback:
                _, merge_refresh = refreshed
        except Exception as exc:
            if capture_rollback:
                restore_bindings()
                raise
            message = message.rstrip('.') + f'. Reload placements in Halo Scenario Objects. {exc}'
    if well_hints_need_rebuild and not line_hints_need_rebuild:
        if result.well_hints:
            message = message.removesuffix('. Reload Live View to preview.')
        message = message.rstrip('.') + '. Rebuild AI Navigation before playtesting the saved outline hints.'
    deferred_terrain = None
    if restore_terrain:
        if only_terrain_restore:
            message = f'Saved {path.name}'
        message = message.rstrip('.') + f' · Restored {len(restore_terrain)} terrain blend map(s)'
        terrain_view = navigation_rebuild.matching_view(context, path, root) if not reload_view else None
        if terrain_view is not None and game_view.sapien_session(terrain_view.session):
            wm = context.window_manager
            if capture_rollback:
                # Publish only after Blender confirms its save and no longer needs rollback.
                deferred_terrain = (wm, terrain_view, restore_terrain)
            else:
                message = terrain_painter.refresh_restored(wm, terrain_view, restore_terrain, message)
    if reload_view:
        message = message.rstrip('.')
        try:
            message = reload_after_save(context, path, root, message)
        except (OSError, ValueError, RuntimeError, AttributeError, ReferenceError) as exc:
            message += f'. Live View reload failed. {exc}'
    if result.structure_build:
        restore_structure = seam_build.set_staged(context.scene, path)
    if result.resource_layout:
        restore_resources = resource_layout.set_staged(context.scene, path)

    def finish_save():
        if merge_refresh is not None:
            merge_refresh.finish()
        if deferred_terrain is not None:
            wm, view, bitmaps = deferred_terrain
            wm.nwo_scenario_save_status = terrain_painter.refresh_restored(wm, view, bitmaps, message)

    return message, (save_history.BlendSave(rollback, finish_save) if result.rollback else None)


def reload_after_save(context, path, root, message):
    from .. import haloscript
    from ...game.reach_model import quote

    view = navigation_rebuild.matching_view(context, path, root)
    if view is None:
        return message + '. Open this scenario in Live View to reload it.'
    session = view.session
    if haloscript._busy(session.pid):
        return message + '. Live View is busy. Reload it when the current command finishes.'
    from .. import game_view, game_view_launch
    if game_view.sapien_session(session):
        replacement = game_view_launch.restart_sapien(context, view, path)
        wm = context.window_manager
        status = message + '. Reloading Sapien Live View…'

        def finish_sapien():
            try:
                if wm.nwo_scenario_save_status != status:
                    return None
                pending = game_view_launch._pending
                if pending is not None and pending.session is replacement:
                    return .15
                current = game_view._live
                if current is not None and current.session is replacement:
                    wm.nwo_scenario_save_status = message + '. Sapien Live View reloaded.'
                else:
                    wm.nwo_scenario_save_status = message + '. Live View reload failed. ' + game_view._status
            except ReferenceError:
                pass
            return None

        bpy.app.timers.register(finish_sapien, first_interval=.15)
        return status
    expected = view.connections, view.map
    expression = f'(game_start {quote(path.relative_to(root).with_suffix("").as_posix())})'

    def reload(client, deadline):
        if (session.info().connections, session.process.model_context()) != expected:
            raise ValueError('The Live View map or connection changed.')
        return client.request(expression, deadline - time.monotonic())

    future = session._submit_operation(reload, 10)
    wm = context.window_manager
    status = message + '. Reloading Live View…'

    def finish():
        try:
            if wm.nwo_scenario_save_status != status:
                return None
            if not future.done():
                return .15
            future.result()
            wm.nwo_scenario_save_status = message + '. Live View reload requested.'
        except ReferenceError:
            pass
        except Exception as exc:
            wm.nwo_scenario_save_status = f'{message}. Live View reload failed. {exc}'
        return None

    bpy.app.timers.register(finish, first_interval=.15)
    return status


class NWO_OT_SaveScenarioTag(bpy.types.Operator):
    bl_idname = 'nwo.save_scenario_tag'
    bl_label = 'Save Scenario Tag'
    bl_description = 'Save Reach scenario authoring edits, prepared builds and resource layouts'
    # Record the new Blender-side row bindings as a checkpoint. Undo remains
    # a scene operation; disk writes are guarded separately by their revisions.
    bl_options = {'UNDO'}
    scenario: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        self.timer = None
        self.waiting_live = ''
        return self.prepare(context)

    def prepare(self, context):
        try:
            checking_live = bool(self.waiting_live)
            source = self.scenario
            mode = workspaces.mode(context.workspace)
            if not source and mode:
                draft_property = 'nwo_cluster_draft' if mode == 'BSP' else 'nwo_objective_draft'
                draft = getattr(context.scene, draft_property, None)
                source = draft.source if draft is not None else ''
            if not source:
                from ..haloscript_quick import panel_scenario
                try:
                    source = panel_scenario(context.window_manager.nwo_haloscript.quick)
                except (OSError, ValueError, RuntimeError, AttributeError):
                    source = context.scene.nwo_scenario_save_target
                    if not source:
                        raise
            self.path, self.root = trigger_volumes.source_path(source)
            require_sapien_save_connection(context, self.path)
            self.reload_view = features.REACH_SAPIEN_LIVE_VIEW and context.scene.nwo_scenario_reload_live_view
            self.edit = navigation_edit.edit_for(context, self.path, self.root)
            self.view = navigation_rebuild.matching_view(context, self.path, self.root)
            controller = ai_authoring.live_controller(context)
            if controller and (controller.root/controller.source).resolve() == self.path.resolve():
                zones = zone_sets.edit_for(context, self.path, self.root)
                if zones and zone_build.build_for(context.scene, self.path) is None:
                    binding = controller.state.get('zone_sets')
                    matches = binding is not None and live_matches(binding.accepted, zones)
                    readiness = controller.save_readiness('zone_sets', matches)
                    if readiness.actionable:
                        raise ValueError(readiness.message or readiness.phase.value)
                    if readiness.phase != Phase.APPLIED:
                        return self.wait_for_live(context, controller, 'zone_sets', 'zone sets')
                if not self.reload_view and objective_draft.edit_for(context.scene, self.path, self.root):
                    # Allow the live tree's last edit to publish before Save compacts
                    # the Blender indices. Blocked edits retain the save/reload path.
                    readiness = controller.save_readiness('objectives', False)
                    if readiness.phase == Phase.APPLYING:
                        return self.wait_for_live(context, controller, 'objectives', 'AI objectives')
                for kind, editor, label in (('decorators', decorators, 'decorators'), ('decals', decals, 'decals'),
                                            ('neuticles', neuticles, 'particle emitters'), ('lights', lights, 'light volumes'),
                                            ('cues', cues, 'AI cues'), ('air_hints', air_hints, 'flying AI routes'),
                                            ('patrols', patrols, 'patrols'),
                                            ('jumps', jump_hints, 'hint connections'),
                                            ('script_points', script_points, 'script point surfaces'),
                                            ('titles', titles, 'cutscene titles'),
                                            ('locations', named_locations, 'named location volumes'),
                                            ('spawn_settings', spawn_settings, 'scenario settings'),
                                            ('skies', skies, 'sky settings'),
                                            ('wetness', wetness, 'wetness masks'),
                                            ('mission', mission, 'mission markers'),
                                            ('players', players, 'player starts and profiles'),
                                            ('triggers', trigger_volumes, 'trigger volumes')):
                    if kind == 'triggers':
                        sample = editor.live_edit(context, self.path, graph=context.evaluated_depsgraph_get())
                        if sample is None or not (sample.volumes or editor.deleted(context.scene, self.path)):
                            continue
                    elif kind == 'wetness':
                        if wetness_build.restoring_lightmap(save_history.floor_reads(context.scene, self.path)):
                            continue
                        sample = editor.live_edits(context.scene, self.path, self.root)
                        if not sample:
                            continue
                    else:
                        edit = (editor.edit_for(context, self.path, self.root, live_only=True) if kind == 'spawn_settings'
                                else editor.edit_for(context, self.path, self.root))
                        if not edit: continue
                        if kind == 'jumps' and jump_hints.requires_build(context.scene, edit):
                            continue
                        if kind == 'skies' and controller.skies.requires_reload(context.scene):
                            continue
                        draft = editor.draft_for(context.scene)
                        if kind in {'decorators', 'decals', 'cues', 'air_hints', 'script_points', 'mission', 'players'}:
                            sample = editor.live_edit(context, draft)
                        elif kind in {'neuticles', 'lights', 'titles', 'patrols'}:
                            sample = edit
                        elif kind == 'locations':
                            sample = edit[1]
                        elif kind in {'spawn_settings', 'skies'}:
                            sample = edit.after
                        else:
                            sample = editor.collect(context, draft)
                        if kind not in {'locations', 'spawn_settings', 'skies'}:
                            sample = sample or (editor.tags.Edit(draft.revision, {}, ()) if kind == 'jumps'
                                                else editor.tags.Edit(draft.revision, {}))
                    binding = controller.wetness if kind == 'wetness' else controller.state.get(kind)
                    matches = binding and live_matches(binding.accepted, sample)
                    if kind == 'skies' and matches:
                        matches = binding.slots == skies.authored_slots(draft)
                    readiness = controller.save_readiness(kind, bool(matches))
                    if readiness.phase != Phase.APPLIED:
                        if readiness.actionable:
                            raise ValueError(readiness.message or readiness.phase.value)
                        return self.wait_for_live(context, controller, kind, label)
            self.stop_timer(context)
            self.waiting_live = ''
            if (self.edit and self.view is not None
                    and (getattr(self.view.session.process, 'mantini_pose_version', 0) >= 12
                         or getattr(self.view.session.process, 'sapien_sync_version', 0) >= 4)
                    and any(scenario_navigation.firing_changes(self.edit.changes))):
                path, root, edit = self.path, self.root, self.edit
                self.cancelled = Event()
                self.binding = self.view.connections, self.view.map
                history_reads = save_history.floor_reads(context.scene, path)
                def prepare(cast, bind_moving, bind_airborne):
                    from ...tags.scenario_save_history import transaction
                    with transaction(history_reads):
                        return scenario_floor_points.prepare_save(path, root, edit, cast, bind_moving=bind_moving,
                                                                 bind_airborne=bind_airborne)
                self.future = navigation_rebuild.submit_floor(self.view.session, path.relative_to(root).as_posix(),
                    prepare, self.cancelled, moving=True)
                self.timer = context.window_manager.event_timer_add(.1, window=context.window)
                if not checking_live:
                    context.window_manager.modal_handler_add(self)
                context.window_manager.nwo_scenario_save_status = 'Checking firing-point locations… Esc to cancel.'
                return {'RUNNING_MODAL'}
            return self.commit(context)
        except (OSError, ValueError, RuntimeError, AttributeError) as exc:
            return self.failed(context, exc)

    def wait_for_live(self, context, controller, kind, label):
        self.waiting_live = kind
        self.live_controller = controller
        if self.timer is None:
            self.live_deadline = time.monotonic() + 125
            self.timer = context.window_manager.event_timer_add(.1, window=context.window)
            context.window_manager.modal_handler_add(self)
        context.window_manager.nwo_scenario_save_status = f'Checking {label}… Esc to cancel saving.'
        return {'RUNNING_MODAL'}

    def commit(self, context, attachments=None):
        message, _ = save_scene(context, str(self.path), attachment_edit=self.edit,
                                attachments=attachments, reload_view=self.reload_view)
        context.window_manager.nwo_scenario_save_status = message
        self.report({'INFO'}, message)
        return {'FINISHED'}

    def failed(self, context, exc):
        self.stop_timer(context)
        context.window_manager.nwo_scenario_save_status = f'Scenario tag save failed. {exc}'
        self.report({'ERROR'}, str(exc))
        return {'CANCELLED'}

    def cancel(self, context):
        if not self.waiting_live:
            self.cancelled.set()
            self.future.cancel()
        self.stop_timer(context)

    def stop_timer(self, context):
        if self.timer is not None:
            context.window_manager.event_timer_remove(self.timer)
            self.timer = None

    def modal(self, context, event):
        if event.type == 'ESC' and event.value == 'PRESS':
            self.cancel(context)
            context.window_manager.nwo_scenario_save_status = 'Scenario tag save cancelled.'
            return {'CANCELLED'}
        if self.waiting_live:
            if event.type != 'TIMER': return {'RUNNING_MODAL'}
            controller = ai_authoring.live_controller(context)
            error = ('Live View changed while checking the edits. Save again.' if controller is not self.live_controller else
                     'Live edit checking timed out.' if time.monotonic() >= self.live_deadline else
                     'Sapien Live View closed before saving.' if not controller else '')
            if not error:
                readiness = controller.save_readiness(self.waiting_live, False)
                if readiness.actionable and self.waiting_live != 'objectives':
                    error = readiness.message or readiness.phase.value
            if error:
                return self.failed(context, ValueError(error))
            if readiness.phase == Phase.APPLYING: return {'RUNNING_MODAL'}
            return self.prepare(context)
        if event.type != 'TIMER' or not self.future.done():
            return {'RUNNING_MODAL'}
        self.stop_timer(context)
        try:
            attachments = self.future.result()
            view = navigation_rebuild.matching_view(context, self.path, self.root)
            if (view is not self.view
                    or (view.session.info().connections, view.session.process.model_context()) != self.binding):
                raise ValueError('Live View changed during attachment. Save again to check the active map.')
            return self.commit(context, attachments)
        except Exception as exc:
            return self.failed(context, exc)


class NWO_OT_ScenarioTagSaveOnBlend(bpy.types.Operator):
    bl_idname = 'nwo.scenario_tag_save_on_blend'
    bl_label = 'Save Tag with Blend'
    bl_description = 'Save edits for this scenario tag whenever you save the active Blender scene'
    scenario: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        target = context.scene.nwo_scenario_save_target
        return f'Turn off saving {target} with this Blender scene' if target else cls.bl_description

    def execute(self, context):
        scene = context.scene
        if scene.nwo_scenario_save_target:
            scene.nwo_scenario_save_target = ''
        else:
            try:
                path, _ = trigger_volumes.source_path(self.scenario)
            except (OSError, ValueError, RuntimeError) as exc:
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
            scene.nwo_scenario_save_target = str(path)
        context.window_manager.nwo_scenario_save_status = ''
        return {'FINISHED'}


@persistent
def save_on_blend(filepath):
    global _pending_rollback
    _pending_rollback = None
    context = bpy.context
    scene = context.scene
    if not filepath or scene is None or scene.library is not None or not scene.nwo_scenario_save_target:
        return
    try:
        # Persist any newly assigned row identities in this same blend save.
        message, rollback = save_scene(context, scene.nwo_scenario_save_target, capture_rollback=True)
        if rollback is not None:
            _pending_rollback = (filepath, rollback)
    except (OSError, ValueError, RuntimeError, AttributeError) as exc:
        message = f'Scenario tag save failed. {exc}'
        utils.print_error(message)
    if context.window_manager is not None:
        context.window_manager.nwo_scenario_save_status = message


@persistent
def finish_blend_save(filepath):
    global _pending_rollback
    if _pending_rollback is not None and _pending_rollback[0] == filepath:
        _, saved = _pending_rollback
        _pending_rollback = None
        saved.finish()


@persistent
def failed_blend_save(filepath):
    global _pending_rollback
    if _pending_rollback is None or _pending_rollback[0] != filepath:
        return
    _, rollback = _pending_rollback
    _pending_rollback = None
    try:
        rollback()
        message = 'Blend save failed. Scenario tag changes were rolled back.'
    except (OSError, ValueError, RuntimeError) as exc:
        message = f'Blend save failed and the scenario tag rollback failed. {exc}'
    utils.print_error(message)
    if bpy.context.window_manager is not None:
        bpy.context.window_manager.nwo_scenario_save_status = message


def toolbar_source(context):
    """Resolve the editing scenario, including the launcher's remembered map."""
    if utils.get_game() != 'reach':
        return ''
    kind = workspaces.mode(context.workspace)
    if kind:
        name = 'nwo_cluster_draft' if kind == 'BSP' else 'nwo_objective_draft'
        draft = getattr(context.scene, name, None)
        source = (draft.source if draft is not None else '') or context.workspace.get('foundry_objective_source', '')
        if source:
            return source
    from ..haloscript_quick import panel_scenario
    try:
        return panel_scenario(context.window_manager.nwo_haloscript.quick)
    except (OSError, ValueError, RuntimeError, AttributeError):
        pass
    target = context.scene.nwo_scenario_save_target
    if target:
        return target
    from ..game_view_launch import bar_scenario
    return str(bar_scenario() or '')


def draw_toolbar(layout, context, icons_only):
    if utils.get_game() != 'reach' or not hasattr(context.scene, 'nwo_scenario_save_target'):
        return False
    from .. import game_view
    view = game_view._live
    if (view is None or view.window != context.window or view.scene != context.scene
            or game_view.gameplay_preview(view.session)):
        return False
    source = toolbar_source(context)
    row = layout.row(align=True)
    save = row.row(align=True)
    save.enabled = bool(source)
    save.operator('nwo.save_scenario_tag', text='' if icons_only else 'Save Scenario Tag', icon='FILE_TICK').scenario = source
    options = row.row(align=True)
    options.ui_units_x = 1
    options.popover(panel='NWO_PT_ScenarioTagSaveSettings', text='')
    return True


def draw_options(layout, context, source):
    target = context.scene.nwo_scenario_save_target
    if features.REACH_SAPIEN_LIVE_VIEW:
        layout.prop(context.scene, 'nwo_scenario_reload_live_view')
    row = layout.row()
    row.enabled = bool(source or target)
    row.operator('nwo.scenario_tag_save_on_blend',
                 icon='CHECKBOX_HLT' if target else 'CHECKBOX_DEHLT').scenario = source
    if target:
        layout.label(text=Path(target).name)
    status = context.window_manager.nwo_scenario_save_status
    if status:
        width = max(24, int(context.region.width / (7 * max(1, context.preferences.system.ui_scale))) - 7)
        for line in wrap(status, width):
            layout.label(text=line, icon='ERROR' if 'failed' in status else 'NONE')


class NWO_PT_ScenarioTagSaveSettings(bpy.types.Panel):
    bl_label = 'Save Scenario Tag'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'HEADER'
    bl_ui_units_x = 22

    def draw(self, context):
        source = toolbar_source(context)
        if source:
            self.layout.label(text=Path(source).name, icon='SCENE_DATA')
        draw_options(self.layout, context, source)
        resource_layout.draw(self.layout, context, source)


classes = (NWO_OT_SaveScenarioTag, NWO_OT_ScenarioTagSaveOnBlend, NWO_PT_ScenarioTagSaveSettings)


def register():
    resource_layout.register()
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_scenario_save_target = bpy.props.StringProperty(options={'HIDDEN'})
    bpy.types.Scene.nwo_scenario_reload_live_view = bpy.props.BoolProperty(
        name='Reload Live View After Save', default=False,
        description='Reload this scenario in Live View when Save Scenario Tag writes changes')
    bpy.types.WindowManager.nwo_scenario_save_status = bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    bpy.app.handlers.save_pre.append(save_on_blend)
    bpy.app.handlers.save_post.append(finish_blend_save)
    bpy.app.handlers.save_post_fail.append(failed_blend_save)


def unregister():
    bpy.app.handlers.save_post_fail.remove(failed_blend_save)
    bpy.app.handlers.save_post.remove(finish_blend_save)
    bpy.app.handlers.save_pre.remove(save_on_blend)
    del bpy.types.WindowManager.nwo_scenario_save_status
    del bpy.types.Scene.nwo_scenario_reload_live_view
    del bpy.types.Scene.nwo_scenario_save_target
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    resource_layout.unregister()
