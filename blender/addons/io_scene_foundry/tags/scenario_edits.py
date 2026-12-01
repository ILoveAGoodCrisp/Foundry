"""Commit supported Reach scenario edits and any affected split tag together."""
from dataclasses import dataclass, replace
from contextlib import ExitStack
import json

from . import scenario_ai, scenario_clusters, scenario_floor_points, scenario_jump_hints, scenario_volumes, scenario_objective_edits, scenario_navigation, scenario_pathfinding
from .scenario import ScenarioDocument
from .scenario_pathfinding import check_bsps
from .scenario_resources import _commit_files
from . import scenario_object_edits, scenario_resources, scenario_ai_edits, scenario_navigation_structure, scenario_objective_structure
from .backend import read_only_tags, TagDocument
from . import scenario_decals, scenario_script_points, scenario_mission, scenario_players, scenario_zone_sets, scenario_designer_zones, scenario_patrols, scenario_air_hints, scenario_cues
from . import scenario_decorator_edits, scenario_flocks, scenario_neuticles, scenario_lights, scenario_cubemaps, scenario_boundaries, scenario_scavenger
from . import scenario_chapter_text, scenario_named_locations, scenario_performances, scenario_spawn_settings, scenario_titles, structure_ceiling_edit
from . import scenario_airprobe_build, scenario_airprobes, scenario_cubemap_build, scenario_skies, scenario_wetness, scenario_wetness_build, scenario_zone_build
from . import scenario_mission_dialogue, scenario_resource_layout, scenario_script_sources, scenario_structure_publish, scenario_trigger_anchors


@dataclass(frozen=True)
class SavedScenarioEdits:
    boxes: tuple
    spawns: tuple
    rollback: tuple
    objectives: object = None
    clusters: scenario_clusters.Saved | None = None
    navigation: scenario_navigation.Saved | None = None
    jump_hints: scenario_jump_hints.Saved | None = None
    objects: tuple = ()
    ai: object = None
    script_points: scenario_script_points.Saved | None = None
    mission: scenario_mission.Saved | None = None
    players: scenario_players.Saved | None = None
    zone_sets: scenario_zone_sets.Saved | None = None
    designer_zones: scenario_designer_zones.Saved | None = None
    patrols: scenario_patrols.Saved | None = None
    air_hints: scenario_air_hints.Saved | None = None
    cues: scenario_cues.Saved | None = None
    decals: scenario_decals.Saved | None = None
    decorators: scenario_decorator_edits.Saved | None = None
    flocks: scenario_flocks.Saved | None = None
    neuticles: scenario_neuticles.Saved | None = None
    lights: scenario_lights.Saved | None = None
    cubemaps: tuple[scenario_cubemaps.Point, ...] | None = None
    boundaries: scenario_boundaries.Settings | None = None
    scavenger: scenario_scavenger.Catalog | None = None
    ceiling_designs: tuple[structure_ceiling_edit.Update, ...] = ()
    titles: scenario_titles.Catalog | None = None
    chapter_text: scenario_chapter_text.Saved | None = None
    performances: tuple | None = None
    locations: tuple[scenario_named_locations.Location, ...] | None = None
    spawn_settings: scenario_spawn_settings.Settings | None = None
    skies: scenario_skies.Catalog | None = None
    wetness: tuple[scenario_wetness.Update, ...] = ()
    zone_build: int = 0
    zone_build_restored: bool = False
    airprobes: tuple[scenario_airprobes.Point, ...] | None = None
    navigation_build: bool = False
    navigation_build_restored: bool = False
    structure_build: bool = False
    structure_restored: bool = False
    resource_layout: bool = False
    resource_layout_restored: bool = False
    script_sources: scenario_script_sources.Saved | None = None
    placement_layout: str | None = None
    mission_dialogue: scenario_mission_dialogue.Reference | None = None


def save(path, tags_root, *, boxes=(), box_revision='', removed_boxes=(), spawns=(), objectives=None, clusters=None, navigation=None, navigation_build=None, airprobes=None, airprobe_build=None, cubemap_build=None,
         attachments=None, jump_hints=None, jump_connections=None, objects=(), ai=None, script_points=None, box_ids=(), mission_dialogue=None,
         script_point_bindings=None, mission=None, players=None, zone_sets=None, zone_visibility=None, designer_zones=None, patrols=None, patrol_bindings=None, air_hints=None, air_hint_bindings=None, cues=None, cue_bindings=None, ai_task_sources=None, decals=None, decorators=None, flocks=None, flock_bindings=None, neuticles=None, lights=None, cubemaps=None, boundaries=None, scavenger=None, ceiling_designs=(), titles=None, performances=None, locations=None, spawn_settings=None, skies=None, wetness=(), wetness_build=None, zone_build=None, structure_build=None, resource_layout=None, script_sources=None, capture_rollback=False):
    path = scenario_volumes.scenario_path(path, tags_root)
    boxes, removed_boxes = tuple(boxes), tuple(removed_boxes)
    fingerprint = scenario_volumes.fingerprint
    stamp = fingerprint(path)
    if attachments is not None and attachments.stamp != stamp:
        raise ValueError('The scenario tag changed during firing-point attachment. Save again to check the updated tag.')
    with read_only_tags(), ExitStack() as stack:
        document = stack.enter_context(ScenarioDocument(path, tags_root=tags_root, game='reach', must_exist=True))
        restored_structure = scenario_structure_publish.restoring(document)
        restored_resources = scenario_resource_layout.restoring(document)
        authored = (document.tag.write_to_bytes() if structure_build is not None or resource_layout is not None
                    or restored_resources or script_sources is not None else None)
        restored_zone_build = scenario_zone_build.restoring(path, document.api)
        restored_navigation_build = scenario_pathfinding.restoring(document)
        performance_stage = (scenario_performances.prepare(document, performances)
                             if performances is not None or ((ai or objects) and len(document.block(document.tag.root(), 'thespian')))
                             else None)
        scavenger_base = scenario_scavenger.catalog(document) if scavenger is not None or objects and scenario_scavenger.rows(document) else None
        cue_baseline=scenario_cues.catalog(document,template_names=cues.before.templates) if cues else None
        patrol_stage, patrol_targets = scenario_patrols.defer_targets(document, patrols)
        saved_patrols = scenario_patrols.stage(document, patrol_stage, bindings=patrol_bindings, defer_frames=True)
        designer_base = scenario_designer_zones.catalog(document, designer_zones.before) if designer_zones else None
        designer_names = tuple('' if r.deleted else r.name for r in designer_zones.after.rows) if designer_zones else None
        building_zones = {row.uid for row in zone_build.zones} if zone_build else ()
        saved_zones = scenario_zone_sets.stage(document, zone_sets, generated=zone_visibility, defer_sources=True,
                                              designer_names=designer_names, building=building_zones,
                                              pending_triggers=(boxes, removed_boxes) if boxes or removed_boxes else None)
        object_revision = scenario_object_edits.revision(document) if objects else ''
        # Trigger compaction remaps the flock selectors along with the rest
        # of the scenario. Stage them in the draft's original index space.
        retained_creatures = ({tag for zone in designer_zones.after.rows if not zone.deleted
                               for kind, tag in zone.members if kind == 'creature'} if designer_zones else ())
        if box_ids and (len(box_ids) != len(boxes) or len(set(box_ids)) != len(box_ids)):
            raise ValueError('Trigger identities changed before saving. Try saving again.')
        saved_flocks = scenario_flocks.stage(document, flocks, flock_bindings,
                                             retain_creatures=retained_creatures, trigger_keys=box_ids)
        object_documents = []
        saved_objects = []
        object_stamps = {}
        resource = None
        resource_stamp = ''
        saved_boxes = ((), box_revision, 0)
        if boxes or removed_boxes:
            resource, resource_stamp = scenario_volumes.trigger_resource(document)
            saved_boxes = scenario_volumes.stage_boxes(document, resource, box_revision, boxes, removed_boxes,
                                                     defer_sources=True, defer_anchors=True)
        if saved_flocks and box_ids:
            scenario_flocks.finish_volume_links(document, flocks.after, dict(zip(box_ids, saved_boxes[0])))
        saved_spawns = scenario_ai.stage_spawns(document, spawns) if spawns else ()
        ai_revision = scenario_objective_edits.revision(document) if navigation else ''
        if navigation:
            scenario_navigation.check_revision(document, navigation.revision, ai_revision)
            scenario_navigation_structure.prepare(document, navigation.changes)
        import json
        ai_state = json.loads(ai.after) if ai else None
        if ai_task_sources is not None:
            from . import scenario_ai_task_refs
            if not ai_state or ai_task_sources != scenario_ai_task_refs.keys(ai_state):
                raise ValueError('The objective selectors and AI draft changed. Try saving again after they finish syncing.')
        ai_counts = {kind:len(values) for kind,values in ai_task_sources.items()} if ai_task_sources is not None else None
        saved_objectives = scenario_objective_edits.stage(document, objectives, baseline_revision=ai_revision,
                                                        defer_area_validation=True, defer_compaction=True, ai_counts=ai_counts)
        scenario_performances.stage_tasks(document, performance_stage, objectives)
        saved_ai = scenario_ai_edits.stage(document, ai)
        if ai_task_sources is not None and saved_objectives:
            from . import scenario_ai_task_refs
            scenario_ai_task_refs.apply(document,json.loads(saved_objectives.data))
        # Script-point drafts use the existing tag indices for their own tail.
        # Navigation resolves pending anchors by identity and may reuse those rows.
        required_frames = scenario_patrols.used_frames(patrol_stage.after) if patrol_stage and script_points else set()
        if navigation and script_points:
            required_frames.update(scenario_navigation.binding_frame(binding) for binding in scenario_navigation.frame_bindings(navigation.changes)
                                   if binding['index'] >= 0)
        saved_script_points = scenario_script_points.stage(document, script_points, script_point_bindings, required_frames=required_frames)
        bind_ground = (lambda _document, request: attachments.ground.get(request)) if attachments is not None else None
        saved_navigation = scenario_navigation.stage(document, navigation, ai_revision, prepared=True, bind_ground=bind_ground)
        if saved_objectives and saved_objectives.count:
            import json
            before, after = json.loads(objectives.before), json.loads(objectives.after)
            if scenario_objective_structure.structural(before, after):
                saved_objectives = scenario_objective_structure.compact(document, after, saved_objectives)
        scenario_objective_edits.validate_area_zones(document, objectives, saved_objectives)
        scenario_objective_edits.behaviour.validate_follow(document, objectives, saved_objectives, ai)
        if saved_navigation and attachments is not None:
            saved_navigation = scenario_floor_points.apply_saved_attachments(document, saved_navigation, attachments)
        if saved_navigation:
            saved_navigation = replace(saved_navigation, ground_status=scenario_navigation.ground_status(document))
        if saved_objectives and saved_navigation:
            saved_objectives = replace(saved_objectives, revision=saved_navigation.revision)
        saved_clusters = scenario_clusters.stage(document, clusters)
        saved_hints = scenario_jump_hints.stage(document, jump_hints)
        saved_air_hints = scenario_air_hints.stage(document, air_hints, air_hint_bindings)
        import json
        objective_change=(json.loads(objectives.before),json.loads(objectives.after)) if objectives else None
        saved_cues=scenario_cues.stage(document,cues,cue_bindings,baseline=cue_baseline,objective_change=objective_change,available=cues.after if cues else None)
        saved_mission = scenario_mission.stage(document, mission)
        saved_titles = scenario_titles.stage(document, titles)
        saved_chapter = (scenario_chapter_text.stage(path, document.tags_root, saved_titles.text, titles.chapter)
                         if titles and titles.chapter is not None else None)
        saved_players = scenario_players.stage(document, players)
        saved_decals = scenario_decals.stage(document, decals)
        saved_decorators = scenario_decorator_edits.stage(document, decorators)
        saved_neuticles = scenario_neuticles.stage(document, neuticles)
        device_slots = None
        if lights:
            for target, edit in objects:
                if edit.devices and scenario_volumes.scenario_path(target, tags_root) == path:
                    device_slots = tuple(-1 if row['deleted'] else i for i, row in enumerate(json.loads(edit.devices.after)))
                    break
        saved_lights = scenario_lights.stage(document, lights, device_slots=device_slots)
        saved_cubemaps = scenario_cubemaps.stage(document, cubemaps)
        saved_airprobes = scenario_airprobes.stage(document, airprobes)
        saved_boundaries = scenario_boundaries.stage(document, boundaries)
        built_designs = structure_ceiling_edit.stage(document, ceiling_designs)
        if wetness_build is not None and any(update.path in dict(wetness_build.checks) for update in built_designs):
            raise ValueError('Save the changed structure design before generating its wetness masks.')
        saved_wetness = scenario_wetness_build.stage(document, wetness_build, wetness)
        lightmap_update = (next(update for update in saved_wetness if update.path.suffix.casefold() == scenario_wetness_build.LIGHTMAP)
                           if wetness_build is not None and airprobe_build is not None and airprobe_build.samples else None)
        saved_airprobe_lighting = scenario_airprobe_build.stage(document, airprobe_build, lightmap_update=lightmap_update)
        if lightmap_update is not None:
            saved_wetness = tuple(update for update in saved_wetness if update is not lightmap_update)
        if saved_zones and saved_zones.count:
            renamed = scenario_zone_sets.finish(document, zone_sets)
            saved_zones = replace(saved_zones, trigger_names=renamed)
            if renamed:
                if resource is None:resource, resource_stamp = scenario_volumes.trigger_resource(document)
                if resource is not None:
                    scenario_resources._copy_field(document.tag.root().field('trigger volumes'), resource.tag.root().field('trigger volumes'))
                saved_boxes = (saved_boxes[0], scenario_volumes.volume_revision(document, resource), saved_boxes[2]+len(renamed))
        if hasattr(document, '_trigger_renames'):
            scenario_volumes.behaviour.stage_names(document, *document._trigger_renames)
        if saved_script_points:
            saved_script_points = replace(saved_script_points, catalog=replace(scenario_script_points.catalog(document), identities=saved_script_points.catalog.identities))
        if saved_hints and jump_connections is not None:
            from . import scenario_jump_connections
            scenario_jump_connections.apply(document, jump_connections)
            saved_hints = replace(saved_hints, connections=True, navigation_revision=scenario_navigation.revision(document),
                                  graph_revision=scenario_jump_connections.revision(document))
        trigger_rebinds = []
        for target, edit in objects:
            target = scenario_volumes.scenario_path(target, tags_root)
            target_stamp = stamp if target == path else fingerprint(target)
            owner = document if target == path else stack.enter_context(ScenarioDocument(target, tags_root=tags_root, game='reach', must_exist=True))
            object_stamps[target] = target_stamp
            result = scenario_object_edits.stage(owner, edit, object_revision if owner is document else None,
                bound_scenery_actions=performance_stage.scenery if owner is document and performance_stage else ())
            saved_objects.append((target, result))
            if result.count:
                object_documents.append(owner)
            if owner is document:
                trigger_rebinds.extend(result.trigger_rebinds)
            elif result.trigger_rebinds:
                scenario_volumes.trigger_resource(owner)
                resolver = scenario_trigger_anchors.Resolver.from_document(owner)
                scenario_trigger_anchors.apply(owner, result.trigger_rebinds, resolver)
        explicit_anchors = getattr(document, '_trigger_anchor_changes', ())
        if trigger_anchors := (*explicit_anchors, *trigger_rebinds):
            if resource is None:
                resource, resource_stamp = scenario_volumes.trigger_resource(document)
            resolver = scenario_trigger_anchors.Resolver.from_document(document)
            # A split tag may use its own name slots. The ordinary split save
            # below reconciles them when the resource was not staged with boxes.
            scenario_trigger_anchors.apply(document, trigger_anchors, resolver,
                                           resource=resource if boxes or removed_boxes else None)
            saved_boxes = (saved_boxes[0], scenario_volumes.volume_revision(document, resource),
                           saved_boxes[2] + len(trigger_rebinds))
        saved_scavenger = scenario_scavenger.stage(document, scavenger_base, scavenger)
        saved_mission_dialogue = scenario_mission_dialogue.stage(document, mission_dialogue)
        saved_locations = scenario_named_locations.stage(document, locations)
        saved_spawn_settings = scenario_spawn_settings.stage(document, spawn_settings)
        saved_skies = scenario_skies.stage(document, skies)
        if airprobe_build is not None and airprobe_build.lighting_revision:
            bake_dependencies = dict(airprobe_build.checks)
            if (scenario_airprobe_build.lighting_revision(document) != airprobe_build.lighting_revision
                    or any(update.path in bake_dependencies for update in built_designs)):
                raise ValueError('The bake used the previous lighting inputs. Discard the bake, save the lighting edits, and bake again.')
        else:
            bake_dependencies = {}
        saved_designers = scenario_designer_zones.stage(document, designer_zones, baseline=designer_base)
        if saved_designers:
            if saved_zones:saved_zones = replace(saved_zones, catalog=scenario_zone_sets.catalog(document, saved_zones.catalog))
            if saved_script_points:saved_script_points = replace(saved_script_points, catalog=replace(scenario_script_points.catalog(document), identities=saved_script_points.catalog.identities))
        if zone_build and built_designs:
            dependencies = {(document.tags_root / name).resolve() for name, _ in zone_build.dependencies}
            if any(update.path.resolve() in dependencies for update in built_designs):
                raise ValueError('Save the structure design changes before rebuilding visibility and audibility.')
        built_zones = scenario_zone_build.stage(document, zone_build, saved_zones.catalog if saved_zones else None)
        cubemap_dependencies = dict(cubemap_build.checks) if cubemap_build is not None else {}
        if any(update.path in cubemap_dependencies for update in (*built_designs, *saved_airprobe_lighting, *saved_wetness)):
            raise ValueError('The capture used the previous lighting assets. Discard it, save the lighting edits, and generate again.')
        saved_cubemap_assets = scenario_cubemap_build.stage(document, cubemap_build)
        if navigation_build and built_designs:
            raise ValueError('Save the structure design changes before rebuilding navigation.')
        built_navigation = scenario_pathfinding.stage(document, navigation_build)
        if built_navigation or restored_navigation_build:
            status = scenario_navigation.ground_status(document)
            if saved_navigation:
                saved_navigation = replace(saved_navigation, ground_status=status)
            else:
                saved_navigation = scenario_navigation.Saved(scenario_navigation.revision(document), {}, False, ground_status=status)
        if saved_ai or saved_navigation or saved_objectives:
            if saved_ai:
                data = scenario_ai_edits.encode(scenario_ai_edits.snapshot(document))
                saved_ai = replace(saved_ai, revision=scenario_ai_edits.revision(document), data=data,
                                   count=saved_ai.count + int(data != saved_ai.data))
            if saved_objectives:
                from .scenario_objectives import read_document
                updated = scenario_objective_edits.encode(scenario_objective_edits.snapshot(document))
                saved_objectives = replace(saved_objectives, revision=scenario_objective_edits.revision(document),
                    data=updated, count=saved_objectives.count + int(updated != saved_objectives.data),
                    catalog=read_document(document) if saved_objectives.count else None)
            if saved_navigation:
                from .scenario_objectives import read_document
                saved_navigation = replace(saved_navigation, revision=scenario_objective_edits.revision(document),
                    catalog=read_document(document) if scenario_navigation_structure.structural(saved_navigation.changes) else None)
        saved_patrols = scenario_patrols.finish_targets(document, saved_patrols, patrol_targets)
        if saved_script_points and saved_patrols and saved_script_points.catalog.frames != saved_patrols.catalog.frames:
            saved_script_points = replace(saved_script_points, catalog=replace(scenario_script_points.catalog(document),
                                                                               identities=saved_script_points.catalog.identities))
        saved_performances = (scenario_performances.finish(document, performance_stage,
                              saved_script_points.catalog.identities if saved_script_points else None)
                              if performance_stage is not None else None)
        # Acknowledge the final document after all families have staged shared
        # metadata, retaining each editor's compact identity mapping.
        if saved_hints:
            saved_hints = replace(saved_hints, catalog=scenario_jump_hints.catalog(document))
        if saved_air_hints:
            saved_air_hints = replace(saved_air_hints, catalog=scenario_air_hints.catalog(document, saved_air_hints.catalog))
        cluster_count = saved_clusters.count if saved_clusters else 0
        rollback = ()
        saved_script_sources = None
        placement_layout = None
        from .scenario_save_history import replaying
        if (replaying() or structure_build is not None or resource_layout is not None or script_sources is not None or saved_boxes[2] or any(changed for _, changed in saved_spawns) or (saved_objectives and saved_objectives.count)
                or cluster_count or saved_navigation or saved_hints or object_documents or (saved_ai and saved_ai.count)
                or (saved_flocks and saved_flocks.count) or (saved_neuticles and saved_neuticles.count) or (saved_lights and saved_lights.count)
                or saved_cubemaps is not None or saved_cubemap_assets or saved_airprobes is not None or saved_airprobe_lighting or saved_boundaries is not None or saved_scavenger is not None or built_designs or saved_wetness or saved_titles is not None
                or (saved_performances is not None and saved_performances[0])
                or saved_mission_dialogue is not None
                or saved_locations is not None
                or saved_spawn_settings is not None or saved_skies is not None or built_zones
                or (saved_script_points and saved_script_points.count) or (saved_mission and saved_mission.count) or (saved_players and saved_players.count) or (saved_decals and saved_decals.count) or (saved_decorators and saved_decorators.count) or (saved_zones and saved_zones.count) or (saved_designers and saved_designers.count) or (saved_patrols and saved_patrols.count) or (saved_air_hints and saved_air_hints.count) or (saved_cues and saved_cues.count)):
            expected = {path: stamp}
            expected.update(object_stamps)
            documents = {owner.system_path: owner for owner in [document, *object_documents]}
            if resource is not None and saved_boxes[2]:
                documents[resource.system_path] = resource
                expected[resource.system_path] = resource_stamp
            if cluster_count and saved_clusters.resource is not None:
                target = saved_clusters.resource
                documents[target.system_path] = target
                expected[target.system_path] = saved_clusters.resource_stamp
            # Keep split placement/palette resources in the same transaction.
            layout_only = ((resource_layout is not None or restored_resources or script_sources is not None)
                           and document.tag.write_to_bytes() == authored)
            if resource_layout is not None and not layout_only:
                raise ValueError('Discard the resource preview, save the pending scenario edits, then prepare the layout again.')
            for owner in [document, *[d for d in object_documents if d is not document]]:
                if owner is document and layout_only:
                    # Preparing the layout already verified every resource. A
                    # historical layout can also link to a read-only stock kit.
                    continue
                baseline = stack.enter_context(ScenarioDocument(owner.system_path, tags_root=tags_root, game='reach', must_exist=True))
                changes = {}
                def changed(name):
                    if name not in changes:
                        changes[name] = scenario_resources._fingerprint(owner.tag.root().field(name)) != scenario_resources._fingerprint(baseline.tag.root().field(name))
                    return changes[name]
                partitioned = {ref.Extension for ref, per_bsp in scenario_resources._references(owner, existing_only=False) if per_bsp}
                for ref, per_bsp in scenario_resources._references(owner):
                    target_path = (owner.tags_root / ref.RelativePathWithExtension).resolve()
                    if (owner is document and cluster_count and saved_clusters.resource is not None
                            and target_path == saved_clusters.resource.system_path):
                        # Cluster staging matches records by BSP and maps the
                        # resource's palette indices. A wholesale second copy
                        # would discard resource-only BSPs and invalidate the
                        # revision returned to the Blender draft/live writer.
                        continue
                    target = documents.get(target_path)
                    if target is None:
                        expected[target_path] = fingerprint(target_path)
                        target = stack.enter_context(TagDocument(ref, tags_root=owner.tags_root, game='reach', must_exist=True))
                    prepared_decorators = bool(owner is document and saved_decorators and saved_decorators.resource
                                               and target_path == saved_decorators.resource[0])
                    if prepared_decorators:
                        if expected[target_path] != saved_decorators.resource[1]:
                            raise ValueError('The linked Decorators resource changed during the save. Reload Halo Set Dressing.')
                    if scenario_resources._sync_resource(owner, target, changed, per_bsp, baseline.tag.root(),
                                                         partitioned=ref.Extension in partitioned,
                                                         prepared_decorators=prepared_decorators):
                        documents[target_path] = target
            if saved_decorators and saved_decorators.resource:
                resource_path, resource_revision = saved_decorators.resource
                if expected.get(resource_path) != resource_revision:
                    raise ValueError('The linked Decorators resource changed during the save. Reload Halo Set Dressing.')
            if attachments is not None:
                check_bsps(attachments.bsp_stamps)
            if built_navigation:
                scenario_pathfinding.checkpoint(document.tags_root, navigation_build.dependencies)
            if any(target != path and target in bake_dependencies for target in documents):
                raise ValueError('The bake used the previous lighting resources. Discard the bake, save the resource edits, and bake again.')
            if any(target != path and target in cubemap_dependencies and
                   target.suffix in {'.scenario_scenery_resource', '.scenario_devices_resource',
                                     '.scenario_decals_resource', '.scenario_decorators_resource'} for target in documents):
                raise ValueError('The capture used the previous scene resources. Discard it, save the resource edits, and generate again.')
            if airprobes is not None:
                scenario_airprobes.check_named_users(document, airprobes, documents)
            if saved_boxes[2]:
                # Resource reconciliation can also copy hidden trigger metadata.
                # Acknowledge the bytes actually being committed, not the earlier
                # pre-reconciliation draft, so the next edit does not look stale.
                saved_boxes = (saved_boxes[0], scenario_volumes.volume_revision(document, resource), saved_boxes[2])
            if saved_flocks:
                saved_flocks = replace(saved_flocks, catalog=scenario_flocks.catalog(document, saved_flocks.catalog))
            if saved_neuticles:
                saved_neuticles = replace(saved_neuticles, catalog=scenario_neuticles.catalog(document, saved_neuticles.catalog))
            if saved_lights:
                saved_lights = replace(saved_lights, catalog=scenario_lights.catalog(document, saved_lights.catalog))
            if saved_clusters and saved_skies:
                # The cluster catalog includes BSP defaults, which sky staging
                # updates after the cluster draft has been validated.
                saved_clusters = replace(saved_clusters, catalog=scenario_clusters.catalog(document, saved_clusters.resource))
            source_files = dict(getattr(document, '_scenario_source_updates', {}))
            source_files = tuple((p, data, stamp) for p, (data, stamp) in source_files.items())
            expected.update((path, stamp) for path, _, stamp in source_files)
            expected.update((design.path, design.stamp) for design in built_designs)
            expected.update((mask.path, mask.stamp) for mask in saved_wetness)
            expected.update((asset.path, asset.stamp) for asset in saved_airprobe_lighting)
            expected.update((asset.path, asset.stamp) for asset in saved_cubemap_assets)
            chapter_files = ()
            if saved_chapter is not None:
                expected[saved_chapter.path] = saved_chapter.stamp
                chapter_files = ((saved_chapter.path, saved_chapter.data),)
            files = ([(target.system_path, target.tag.write_to_bytes()) for target in documents.values()]
                + [(path, data) for path, data, _ in source_files]
                + [(design.path, design.data) for design in built_designs] + list(chapter_files)
                + [(mask.path, mask.data) for mask in saved_wetness]
                + [(asset.path, asset.data) for asset in saved_airprobe_lighting]
                + [(asset.path, asset.data) for asset in saved_cubemap_assets])
            verify = None
            if structure_build is not None:
                if any(target != path for target, _ in files):
                    raise ValueError('Discard the prepared structure, save the pending dependency edits, then build the structure again.')
                scenario, assets = scenario_structure_publish.stage(document, structure_build, authored)
                expected.update(dict.fromkeys(target for target, _ in assets))
                files = [(path, scenario), *assets]
                verify = lambda: scenario_structure_publish.check_dependencies(structure_build)
            if resource_layout is not None:
                if structure_build is not None or any(target != path for target, _ in files):
                    raise ValueError('Discard the resource layout preview, save the pending dependency edits, then prepare the layout again.')
                assets = scenario_resource_layout.stage(document, resource_layout, authored)
                expected.update(dict.fromkeys(target for target, _ in assets))
                expected.update((file, stamp) for file, _, stamp in resource_layout.source_updates)
                files = [(path, document.tag.write_to_bytes()), *assets,
                         *((file, data) for file, data, _ in resource_layout.source_updates)]
                verify = lambda: scenario_resource_layout.verify(resource_layout)
            if script_sources is not None:
                if structure_build is not None:
                    raise ValueError('Publish the prepared structure before editing script-source links.')
                if saved_script_sources := scenario_script_sources.stage(document, script_sources, authored):
                    expected.update((file, stamp) for file, _, stamp in saved_script_sources.files)
                    updated = document.tag.write_to_bytes()
                    files = [(file, updated if file == path else data) for file, data in files]
                    # Put new source files in place before the main scenario references them.
                    files[:0] = [(file, data) for file, data, _ in saved_script_sources.files]
                    verify_resources = verify

                    def verify():
                        if verify_resources is not None:
                            verify_resources()
                        scenario_script_sources.verify(saved_script_sources)
            if resource_layout is not None or restored_resources:
                placement_layout = scenario_resource_layout.object_layout(document)
            rollback = _commit_files(files, expected=expected, capture=capture_rollback, verify=verify)
        return SavedScenarioEdits(saved_boxes, saved_spawns, rollback, saved_objectives, saved_clusters, saved_navigation, saved_hints, tuple(saved_objects), saved_ai, saved_script_points, saved_mission, saved_players, saved_zones, saved_designers, saved_patrols, saved_air_hints, saved_cues, saved_decals, saved_decorators, saved_flocks, saved_neuticles, saved_lights, saved_cubemaps, saved_boundaries, saved_scavenger, built_designs, saved_titles, saved_chapter, saved_performances, saved_locations, saved_spawn_settings, saved_skies, saved_wetness, built_zones, restored_zone_build, saved_airprobes, built_navigation, restored_navigation_build, structure_build is not None, restored_structure, resource_layout is not None, restored_resources, saved_script_sources, placement_layout,
                                  mission_dialogue=saved_mission_dialogue)


def restore(rollback):
    expected = {path: stamp for path, _, stamp in rollback}
    _commit_files(((path, previous) for path, previous, _ in rollback), expected=expected)
