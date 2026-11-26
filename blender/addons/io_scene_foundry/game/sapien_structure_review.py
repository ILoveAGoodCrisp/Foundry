"""Verify detached structure builds using two Foundry-owned Sapien sessions."""
from collections import Counter, defaultdict
from concurrent.futures import CancelledError
from dataclasses import dataclass, field, replace
from pathlib import Path
from shutil import copyfile
from struct import unpack_from
from tempfile import TemporaryDirectory
import time

from . import game_runtime_patches, reach_remote, sapien_editor, sapien_pathfinding_build, sapien_zone_build
from .reach_model import quote
from .reach_remote_patch import resolve_tool
from .reach_lightmap_preview import Review as LightmapReview
from .sapien_ai_tree import Node
from .sapien_authoring import Memory, root_layout
from .sapien_decal_baked import Baked
from .sapien_decal_cache import confirm_projections
from .sapien_decals import Decals, semantic
from .sapien_decorator_cache import SourceLoss, lost_source_bindings, rendered_counts, source_bindings
from .sapien_navigation import loaded_floor_bsps, point_order, point_signature
from .sapien_objective_tree import Layout, PendingEdit
from .sapien_pathfinding_build import close, private_resources, scope
from .sapien_structure_bindings import AttachmentIssue, Attachments, FiringAttachments, FloorContacts
from .sapien_wetness import lightmap_binding
from ..tags import scenario_pathfinding, scenario_structure_candidate, scenario_structure_publish, scenario_zone_build
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_ai import block, value
from ..tags.scenario_pathfinding import PATH_DATA
from ..tags.scenario_resources import _copy_field, save_scenario
from ..tags.scenario_save_history import disk_revision
from ..tags.scenario_structure_inspection import dependency_path


GROUND_POINT = 1 << 6
# Reach recalculates open, partial, closed, wall lean and ground flags.
FIRING_RUNTIME_FLAGS = 0x17 | GROUND_POINT


@dataclass(frozen=True, order=True)
class FiringPointBinding:
    zone: int
    zone_name: str
    area: int
    point: int
    bsp: int
    position: tuple[float, float, float] | None = field(default=None, compare=False, repr=False)
    review_detail: str = field(default='', compare=False, repr=False)
    sector: int = field(default=-1, compare=False, repr=False)
    floors: FloorContacts | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class FiringPointReview:
    saved: int
    rebuilt: int
    unverified: tuple[FiringPointBinding, ...]


@dataclass(frozen=True)
class DecalProjectionLoss:
    placement: str
    bsp: int
    zone_sets: tuple[str, ...]
    position: tuple[float, float, float] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class DecalReview:
    zone: str
    bsp_mask: int
    saved: int
    rebuilt: int
    projection_losses: tuple[DecalProjectionLoss, ...]
    unresolved_clusters: tuple[str, ...]
    zone_names: tuple[str, ...]
    firing_points: FiringPointReview
    lightmaps: LightmapReview | None = None
    package: scenario_structure_publish.Package | None = None
    rebound: tuple[tuple[str, int], ...] = ()
    unresolved_attachments: tuple[tuple[str, int], ...] = ()
    attachment_issues: tuple[AttachmentIssue, ...] = ()

    @property
    def unverified(self):
        return tuple(dict.fromkeys(loss.placement for loss in self.projection_losses))


def prepare(source, tags, folder, compiled_seams=None):
    target = folder / source.name
    unresolved_clusters = ()
    with read_only_tags(), ScenarioDocument(source, tags_root=tags, game='reach', must_exist=True) as document:
        resources = private_resources(document, folder)
        if compiled_seams is not None:
            unresolved_clusters = scenario_structure_candidate.relocate(document, compiled_seams, folder, resources)
        document.tag.write_atomic(target)
    return target, unresolved_clusters


def firing_signature(point):
    # Rebuilding navigation refreshes cover and can clear a failed ground attachment.
    signature = point_signature(point)
    return signature[:16] + bytes((signature[16] & ~FIRING_RUNTIME_FLAGS,)) + signature[17:]


def relocated_firing_signature(point):
    # A zone switch can invalidate the stored structure BSP for an unbound point.
    signature = firing_signature(point)
    return signature[:14] + signature[16:]


def firing_bindings(memory, active):
    """Match Reach's live firing order to authored rows and check sector ranges."""
    process = memory.process
    top = memory.document.tag.root()
    authored = block(top, 'zones')
    if not len(authored):
        return set()
    schema = root_layout()
    layout = Layout()
    zone_offset, zone_size = schema['zones']
    graph_offset, graph_size = schema[PATH_DATA]
    firing_offset, _, firing_spec = next(entry[1:] for entry in layout.fields('zone_block')
                                         if entry[0] == 'firing positions')
    firing_type = layout.child(firing_spec)
    firing_size = layout.schema['structs'][firing_type]['size']
    sector_offset, _, sector_spec = next(entry[1:] for entry in layout.fields('pathfinding_data_block')
                                         if entry[0] == 'sectors')
    sector_size = layout.schema['structs'][layout.child(sector_spec)]['size']
    zones, guards = memory.block(memory.root + zone_offset, zone_size, 128)
    if len(zones) != len(authored):
        raise ValueError('Sapien changed the authored AI zone count during BSP verification.')
    bsp_count = len(block(top, 'structure bsps'))
    if active >> bsp_count:
        raise ValueError('Sapien loaded a BSP outside the authored scenario during placement verification.')
    # Some shipped maps retain additional graph rows. A sector is only
    # usable here when its row still belongs to an authored, loaded BSP.
    graph_limit = max(bsp_count, len(block(top, PATH_DATA)))
    graphs, extra = memory.block(memory.root + graph_offset, graph_size, graph_limit)
    guards.extend(extra)
    sector_counts = {}
    for bsp, graph in enumerate(graphs[:bsp_count]):
        if active & (1 << bsp):
            _, count, extra = memory.block_data(graph + sector_offset, sector_size, 65536)
            guards.extend(extra)
            sector_counts[bsp] = count

    bound = set()
    for zone_index, (zone, address) in enumerate(zip(authored, zones, strict=True)):
        previous = block(zone, 'firing positions')
        if process.read(address, 32).split(b'\0', 1)[0] != zone.raw[:32].split(b'\0', 1)[0]:
            raise ValueError('Sapien changed the authored AI zone order during BSP verification.')
        pointer, count, extra = memory.block_data(address + firing_offset, firing_size, 65536)
        guards.extend(extra)
        if count != len(previous):
            raise ValueError('Sapien changed the authored firing-point count during BSP verification.')
        if not count:
            continue
        payload = process.read(pointer, count * firing_size)
        current = tuple(Node(firing_type, payload[i:i + firing_size]) for i in range(0, len(payload), firing_size))
        ids = point_order(previous, range(count), current, signature=firing_signature,
                          fallback=relocated_firing_signature)
        name = value(zone, 'name')
        for index, point in zip(ids, current, strict=True):
            authored_point = previous[index]
            if not authored_point.field('flags').get_flag('ground point'):
                continue
            area, _, bsp, sector = unpack_from('<4h', point.raw, 20)
            if unpack_from('<H', point.raw, 16)[0] & GROUND_POINT and 0 <= sector < sector_counts.get(bsp, 0):
                x, y, z, frame = unpack_from('<3fh', point.raw)
                bound.add(FiringPointBinding(zone_index, name, area, index, bsp, (x, y, z) if frame == -1 else None,
                                             sector=sector))
    memory.check()
    if any(process.read(address, len(raw)) != raw for address, raw in guards):
        raise ValueError('Sapien changed its navigation blocks during BSP verification.')
    return bound


def capture(session, root, scenario, client, deadline, *, decorators=False, expected_decals=None):
    zone = client.request('(current_zone_set_fully_active)', min(15., deadline - time.monotonic())).value
    live = Decals(session, root, scenario, deadline)
    active = loaded_floor_bsps(session, live.expected, deadline)
    if not active or not 0 <= zone < len(block(live.document.tag.root(), 'zone sets')):
        raise ValueError('Sapien did not load a zone set with structure BSPs.')
    expected = expected_decals.get(zone, set()) if expected_decals is not None else None
    baked = Baked(live, audit=expected is None or bool(expected))
    projected = set()
    pairs = {}
    for row, model in zip(live.current.rows, live.model.rows, strict=True):
        pairs[row.uid] = model.uid
        entries = baked.rows.get(model.uid, ())
        if any(kind == 'ambiguous' for kind, _, _ in entries):
            continue
        projected.update((row.uid, bsp) for kind, _, raw in entries if kind == 'set'
                         for bsp, cluster in zip(raw[4:12:2], raw[5:12:2])
                         if bsp < 16 and cluster < 255 and active & (1 << bsp))
    # Some stock projections store a hit far from their authored source and
    # cannot be matched by position or cluster order. Recover them in the
    # saved cache so they count as requirements for the rebuilt geometry.
    missing = None
    if expected is not None:
        missing = {(pairs[uid], bsp) for uid, bsp in expected - projected if uid in pairs}
    recovered = confirm_projections(live, baked, missing, deadline, active_bsps=active)
    original = {actual: uid for uid, actual in pairs.items()}
    projected.update((original[uid], bsp) for uid, bsp in recovered)
    firing = firing_bindings(live, active)
    decoration = rendered_counts(live, live.document, active) if decorators else {}
    if active != loaded_floor_bsps(session, live.expected, deadline):
        raise ValueError('The loaded BSPs changed during placement verification.')
    name = value(block(live.document.tag.root(), 'zone sets')[zone], 'name')
    return zone, name, active, semantic(live.current)[:2], projected, firing, decoration


def navigation_build_scope(document, name):
    zones = block(document.tag.root(), 'zone sets')
    matches = [(index, zone) for index, zone in enumerate(zones)
               if (value(zone, 'name') or '').casefold() == name.casefold()]
    if len(matches) != 1:
        raise ValueError('Choose a unique saved zone set for the additional navigation build.')
    index, zone = matches[0]
    quote(value(zone, 'name'))
    mask = value(zone, 'bsp zone flags') & 0xffffffff
    available, enabled = scenario_pathfinding.bsp_masks(document)
    if mask & ~available or not mask & enabled:
        raise ValueError('The navigation zone set needs valid BSPs with pathfinding enabled.')
    return index, mask


def rebuild_caches(executable, project, root, path, cancelled, progress, *, extra_scope=None):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        expected = scenario_pathfinding.revision(document)
        _, enabled = scenario_pathfinding.bsp_masks(document)
    if enabled:
        scopes = (None, extra_scope) if extra_scope is not None else (None,)
        for selection in scopes:
            if cancelled.is_set():
                raise CancelledError('BSP validation cancelled.')
            build = sapien_pathfinding_build.build(executable, project, root, path, expected, selection, {}, cancelled,
                                                  progress, startup_timeout=1200)
            with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
                scenario_pathfinding.stage(document, build)
                save_scenario(document, within=path.parent)
                if selection is None and extra_scope is not None:
                    expected = scenario_pathfinding.revision(document)
    if cancelled.is_set():
        raise CancelledError('BSP validation cancelled.')
    build = sapien_zone_build.build(executable, project, root, path, None, '', {}, cancelled, progress)
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        scenario_zone_build.stage(document, build)
        save_scenario(document, within=path.parent)


def bake_lighting(bake, working, path, baseline, root):
    authored = path.read_bytes()
    result = bake(working, path, baseline)
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        scenario = document.api.TagFile.read_from_bytes(authored)
        _copy_field(document.tag.root().field('new lightmaps'), scenario.root().field('new lightmaps'))
        scenario.write_atomic(path)
    return result


def verify(project, path, root, compiled_seams, cancelled, progress, *, all_zones=False, bake=None, prepare_save=False,
           navigation_zone=''):
    from _winapi import CreateJunction

    if navigation_zone and not prepare_save:
        raise ValueError('Enable Prepare for Save Scenario Tag for the additional navigation build.')
    executable = resolve_tool(project, 'sapien', 'reach')
    patches = game_runtime_patches.background_patch_records(executable, 'reach', 'sapien')
    zones = ()
    baseline_stamp = disk_revision(path)
    dependencies = ()
    extra_scope = None
    if all_zones or prepare_save:
        with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
            zones = tuple((index, value(zone, 'name'), mask) for index, zone in enumerate(block(document.tag.root(), 'zone sets'))
                          if (mask := value(zone, 'bsp zone flags') & 0xffffffff))
            if prepare_save:
                if navigation_zone:
                    extra_scope = navigation_build_scope(document, navigation_zone)
                dependencies = tuple((dependency_path(root, name), stamp)
                                     for name, stamp in scenario_pathfinding.dependencies(document))

    def check(deadline=None):
        if cancelled.is_set():
            raise CancelledError('BSP validation cancelled.')
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError('Sapien did not finish validating the BSPs.')

    def run(working, target, label, lightmaps=None, sample_attachments=None, *, expected_decals=None):
        check()
        relative = target.relative_to(root)
        wanted = relative.with_suffix('').as_posix().casefold()
        progress(f'Opening {label} in private Sapien…')
        session = reach_remote.launch([str(executable), str(working / 'tags' / relative)], working,
            game='reach', start_hidden=True, close_with_parent=True, script_compiler=True, memory_patches=patches)
        session.live_view = True
        try:
            startup, next_status, last_message = time.monotonic() + 1200, 0., None

            def report_pathfinding(phase):
                nonlocal next_status, last_message
                if time.monotonic() < next_status:
                    return
                next_status = time.monotonic() + 1.
                detail = sapien_editor.pathfinding_progress(session)
                if detail and (phase, detail) != last_message:
                    last_message = phase, detail
                    progress(f'{phase} · {detail}')

            while True:
                check(startup)
                info = session.info()
                if info.state in {'closed', 'exited', 'error'}:
                    raise RuntimeError(f'Sapien stopped while loading {label}. {info.detail}')
                if info.state == 'connected' and sapien_editor.supported(session):
                    try:
                        if session.process.model_context()[0].replace('\\', '/').casefold() == wanted:
                            break
                    except (OSError, ValueError, RuntimeError):
                        pass
                report_pathfinding(f'Opening {label}')
                cancelled.wait(.15)

            switching = None

            def inspect(client, deadline):
                nonlocal switching
                if lightmaps is not None:
                    lightmap_binding(Memory(session), lightmaps.reference)
                progress(f'Checking {label} decals and firing points…')
                initial = capture(session, root, relative.as_posix(), client, deadline, decorators=prepare_save,
                                  expected_decals=expected_decals)
                if sample_attachments is not None:
                    sample_attachments(session, initial, deadline)
                samples = [initial]
                for index, name, mask in zones:
                    if index == initial[0]:
                        continue
                    zone_deadline = min(deadline, time.monotonic() + 900.)
                    check(zone_deadline)
                    switching = f'Checking {label} · {name}'
                    progress(f'{switching}…')
                    client.request(f'(switch_zone_set {quote(name)})', max(.1, zone_deadline-time.monotonic()))
                    while scope(session, client, zone_deadline) != (index, mask):
                        check(zone_deadline)
                        cancelled.wait(.15)
                    switching = None
                    result = capture(session, root, relative.as_posix(), client, zone_deadline, decorators=prepare_save,
                                     expected_decals=expected_decals)
                    if result[:3] != (index, name, mask):
                        raise ValueError('Sapien changed zone sets during placement verification.')
                    if sample_attachments is not None:
                        sample_attachments(session, result, zone_deadline)
                    samples.append(result)
                return tuple(sorted(samples, key=lambda item: item[0]))

            timeout = 90. + 900. * len(zones)
            future = session._submit_operation(inspect, timeout=timeout)
            deadline = time.monotonic() + timeout
            while not future.done():
                check(deadline)
                if phase := switching:
                    report_pathfinding(phase)
                cancelled.wait(.1)
            check()
            return future.result()
        finally:
            close(session)

    check()
    with TemporaryDirectory(prefix='foundry_structure_', dir=root) as sandbox, TemporaryDirectory(prefix='foundry_structure_', dir=project) as directory:
        sandbox, working = Path(sandbox), Path(directory)
        links = []
        try:
            for name in ('tags', 'bin', 'MCC', 'maps', 'bink', 'fmod'):
                source = root if name == 'tags' else project / name
                if source.is_dir():
                    destination = working / name
                    CreateJunction(str(source), str(destination))
                    links.append(destination)
            for name in ('project.root', 'steam_appid.txt'):
                if (project / name).is_file():
                    copyfile(project / name, working / name)
            for name in ('init.txt', 'bonobo_init.txt'):
                (working / name).write_text('run_game_scripts 0\n', encoding='ascii')
            baseline, candidate = sandbox / 'saved', sandbox / 'rebuilt'
            baseline.mkdir()
            candidate.mkdir()
            progress('Copying the saved scenario and split resources…')
            saved_path, _ = prepare(path, root, baseline)
            check()
            progress('Preparing rebuilt geometry and cluster assignments…')
            candidate_path, unresolved_clusters = prepare(saved_path, root, candidate, compiled_seams)
            lightmaps = bake_lighting(bake, working, candidate_path, saved_path, root) if bake is not None else None
            if prepare_save:
                rebuild_caches(executable, project, root, candidate_path, cancelled, progress, extra_scope=extra_scope)
            rebound = attachment_issues = ()
            repaired_firing = set()
            decorator_source_losses = defaultdict(dict)
            if prepare_save:
                with (read_only_tags(), ScenarioDocument(candidate_path, tags_root=root, game='reach', must_exist=True) as document,
                      ScenarioDocument(saved_path, tags_root=root, game='reach', must_exist=True) as original):
                    attachments = Attachments(document)
                    firing_attachments = FiringAttachments(document)
                    saved_decorator_sources = {}

                    def sample_saved(session, result, deadline):
                        attachments.remember_script_floors(original, session, result[2], deadline)
                        firing_attachments.remember(session, result[5], result[2], deadline)
                        if any(result[6].values()):
                            try:
                                saved_decorator_sources[result[0]] = source_bindings(Memory(session))[1]
                            except PendingEdit:
                                # A source assignment is optional evidence for the render-count review.
                                pass

                    before = run(working, saved_path, 'saved geometry',
                                 sample_attachments=sample_saved)
                    saved_firing_by_zone = {result[0]: result[5] for result in before}
                    saved_decals = {result[0]: result[4] for result in before}
                    saved_decorator_counts = {result[0]: result[6] for result in before}

                    def sample_decorators(session, result, _deadline):
                        saved = saved_decorator_sources.get(result[0])
                        previous, current = saved_decorator_counts[result[0]], result[6]
                        deficits = {bsp: count - current.get(bsp, 0) for bsp, count in previous.items()
                                    if count > current.get(bsp, 0)}
                        losses = {bsp: SourceLoss(count) for bsp, count in deficits.items()}
                        single_bsp = None
                        if result[2].bit_count() == 1:
                            bsp = result[2].bit_length() - 1
                            if previous.get(bsp, 0) and bsp in current:
                                single_bsp = bsp, previous[bsp], current[bsp]
                        if saved is not None and (deficits or single_bsp is not None):
                            try:
                                losses.update(lost_source_bindings(Memory(session), saved, deficits, root,
                                                                  single_bsp=single_bsp))
                            except PendingEdit:
                                pass
                        for bsp, loss in losses.items():
                            decorator_source_losses[bsp][result[1]] = loss

                    def sample_candidate(session, result, deadline):
                        previous = saved_firing_by_zone.get(result[0])
                        if previous is None:
                            raise ValueError('The private previews activated different zone sets.')
                        attachments.sample(session, result[2], deadline, saved_document=original)
                        firing_attachments.sample(session, previous - result[5], deadline, saved_document=original)
                        sample_decorators(session, result, deadline)

                    after = run(working, candidate_path, 'rebuilt geometry', lightmaps, sample_candidate,
                                expected_decals=saved_decals)
                    rebound, attachment_issues = attachments.finish()
                    repaired_firing = firing_attachments.stage()
                    save_scenario(document, within=candidate_path.parent)
                if repaired_firing:
                    decorator_source_losses.clear()
                    after = run(working, candidate_path, 'repaired firing-point bindings', lightmaps,
                                sample_decorators, expected_decals=saved_decals)
            else:
                before = run(working, saved_path, 'saved geometry')
                saved_decals = {result[0]: result[4] for result in before}
                after = run(working, candidate_path, 'rebuilt geometry', lightmaps, expected_decals=saved_decals)
            saved, rebuilt = set(), set()
            missing = defaultdict(list)
            saved_firing, rebuilt_firing, missing_firing = set(), set(), set()
            mask = 0
            for previous, candidate in zip(before, after, strict=True):
                if previous[:4] != candidate[:4]:
                    raise ValueError('The private previews loaded different zone sets or authored decal placements.')
                mask |= previous[2]
                saved.update(uid for uid, _ in previous[4])
                rebuilt.update(uid for uid, _ in candidate[4])
                for placement in previous[4] - candidate[4]:
                    missing[placement].append(previous[1])
                saved_firing.update((binding.zone, binding.point) for binding in previous[5])
                rebuilt_firing.update((binding.zone, binding.point) for binding in candidate[5])
                missing_firing.update(previous[5] - candidate[5])
            names = tuple(item[1] for item in before)
            zone = names[0] if len(names) == 1 else f'{len(names)} zone sets'
            decal_rows = before[0][3][1]
            loss_rows = sorted((int(uid.partition(':')[2]), bsp, uid) for uid, bsp in missing)
            losses = tuple(DecalProjectionLoss(uid, bsp, tuple(missing[uid, bsp]), decal_rows[index][1])
                           for index, bsp, uid in loss_rows)
            firing = FiringPointReview(len(saved_firing), len(rebuilt_firing), tuple(
                replace(binding, review_detail=firing_attachments.detail(binding),
                        floors=firing_attachments.floors.get(binding)) if prepare_save else binding
                for binding in sorted(missing_firing)))
            if restored := len(repaired_firing - missing_firing):
                rebound = (*rebound, ('firing point', restored))
            attachment_counts = Counter(issue.kind for issue in attachment_issues)
            for bsp, observations in sorted(decorator_source_losses.items()):
                missing_by_placement = defaultdict(list)
                for zone, loss in observations.items():
                    for placement in loss.placements:
                        missing_by_placement[placement].append(zone)
                count = max(max(loss.count for loss in observations.values()), len(missing_by_placement))
                attachment_counts['decorator placements'] += count
                for placement, zones in missing_by_placement.items():
                    name = Path(placement.path).stem or 'Unnamed Set'
                    label = f'{name} · Set {placement.set_index + 1} · Point {placement.row + 1}'
                    detail = 'The source placement lost its BSP binding in ' + ', '.join(zones) + '.'
                    attachment_issues += (AttachmentIssue('decorator placements', label, bsp, placement.position, detail),)
                ambiguous = [f'{zone} ({loss.count - len(loss.placements):,} unlocated)'
                             for zone, loss in observations.items() if loss.count > len(loss.placements)]
                if ambiguous:
                    detail = 'Unlocated source placements in ' + ', '.join(ambiguous) + '.'
                    attachment_issues += (AttachmentIssue('decorator placements', 'Render Cache', bsp, None, detail),)
            unresolved_attachments = tuple(sorted(attachment_counts.items()))
            package = None
            if prepare_save and lightmaps is not None and not (losses or missing_firing or unresolved_clusters or unresolved_attachments):
                check()
                progress('Preparing rebuilt tags for Save Scenario Tag…')
                package = scenario_structure_publish.freeze(path, root, candidate_path, project, baseline_stamp,
                                                            dependencies, private_scope=sandbox)
            return DecalReview(zone, mask, len(saved), len(rebuilt), losses, unresolved_clusters, names, firing, lightmaps, package,
                               rebound, unresolved_attachments, attachment_issues)
        finally:
            from .. import scenario_build_logs

            scenario_build_logs.collect_engine_reports(working)
            for link in links:
                link.rmdir()
