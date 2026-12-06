"""Rebuild and verify Reach decorator caches across disposable zone sets."""
from concurrent.futures import CancelledError
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
import time

from . import game_runtime_patches, reach_remote, sapien_decorator_cache
from .reach_model import quote
from .sapien_decorators import Decorators
from .sapien_pathfinding_build import close, private_resources, scope
from .. import scenario_build_logs
from ..tags import scenario_decorator_edits, scenario_resource_layout, scenario_zone_build, scenario_zone_sets
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_decorator_points import asset_signature
from ..tags.scenario_resources import _copy_field
from ..tags.scenario_save_history import disk_revision, transaction


def build_scope(zones, selected):
    if selected is None:
        picks = tuple((i, row.name, row.bsps) for i, row in enumerate(zones.sets) if row.bsps)
        if not picks:
            raise ValueError('The scenario has no zone sets with structure BSPs.')
        return picks

    name, mask = selected
    matches = tuple((i, row.name, row.bsps) for i, row in enumerate(zones.sets) if row.name.casefold() == name.casefold())
    if len(matches) != 1 or matches[0][2] != mask:
        raise ValueError(f'{name}: the selected zone set changed. Open the rebuild again.')
    if not mask:
        raise ValueError(f'{name} has no structure BSPs.')
    return matches


def stage_sources(document, edit, scratch):
    # Stage both sources before launching so the private host loads the same
    # draft even when Reach takes its decorators from the split resource.
    resources = private_resources(document, scratch)
    saved = scenario_decorator_edits.stage(document, edit)
    if saved.resource:
        path, _ = saved.resource
        if path not in resources:
            raise ValueError('The linked decorator source was not copied to the private build.')
        resource, _ = scenario_resource_layout.read_tag(document, path, scenario_decorator_edits.RESOURCE_GROUP)
        _copy_field(document.tag.root().field('decorators'), resource.root().field('decorators'))
        path.write_bytes(resource.write_to_bytes())


def build(executable, project, root, path, edit, zone_edit, reads, cancelled, progress, *, selected=None):
    """Build the Blender snapshot without streaming or saving in the user's session."""
    from _winapi import CreateJunction

    def check(deadline=None):
        if cancelled.is_set():
            raise CancelledError('Decorator cache rebuild cancelled.')
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError('Sapien did not finish rebuilding the decorator caches.')

    baseline = disk_revision(path)
    with (TemporaryDirectory(prefix='foundry_decorator_', dir=root) as scratch_dir,
          TemporaryDirectory(prefix='foundry_decorator_', dir=project) as working_dir):
        scratch, working = Path(scratch_dir), Path(working_dir)
        target = scratch / path.name
        source = target.relative_to(root).as_posix()
        wanted = target.relative_to(root).with_suffix('').as_posix().casefold()
        with transaction(reads), read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
            check()
            if not edit.after.present:
                raise ValueError('The scenario has no decorator source group.')
            staged = scenario_zone_sets.stage(document, zone_edit, allow_unbuilt=True, defer_sources=True)
            zones = staged.catalog if staged else scenario_zone_sets.catalog(document)
            picks = build_scope(zones, selected)
            dependencies = dict(scenario_zone_build.dependencies(document))
            if reads:
                private_names = {name for _, _, name in scenario_resource_layout.references(document)}
                for name, expected in dependencies.items():
                    dependency = (root / name).resolve()
                    if dependency not in reads:
                        continue
                    disk = scenario_zone_build.stamp(dependency, disk_only=True)
                    if disk != expected and name not in private_names:
                        raise ValueError(f'Save the restored {dependency.name} before rebuilding decorator caches.')
                    # The private split files use the historical read bytes.
                    # Watch the actual project files for concurrent changes.
                    dependencies[name] = disk
            paths = {row.path for model in (edit.before, edit.after) for row in model.sets if row.path and row.rows}
            assets = {name: asset_signature(root, name) for name in paths}
            stage_sources(document, edit, scratch)
            check()
            target.write_bytes(document.tag.write_to_bytes())

        links = []
        session = None
        try:
            for folder in ('tags', 'bin', 'MCC', 'maps', 'bink', 'fmod'):
                original = root if folder == 'tags' else project / folder
                if original.is_dir():
                    link = working / folder
                    CreateJunction(str(original), str(link))
                    links.append(link)
            for filename in ('project.root', 'steam_appid.txt'):
                if (project / filename).is_file():
                    copyfile(project / filename, working / filename)
            for filename in ('init.txt', 'bonobo_init.txt'):
                (working / filename).write_text('run_game_scripts 0\n', encoding='ascii')
            check()
            progress('Opening a private Sapien session…')
            patches = game_runtime_patches.background_patch_records(executable, 'reach', 'sapien')
            session = reach_remote.launch([str(executable), str(working / 'tags' / source)], working,
                game='reach', start_hidden=True, close_with_parent=True, script_compiler=True, memory_patches=patches)
            session.live_view = True
            startup = time.monotonic() + 240
            while True:
                check(startup)
                info = session.info()
                if info.state in {'exited', 'closed', 'error'}:
                    raise RuntimeError(f'Sapien stopped while opening the decorator build. {info.detail}')
                if info.state == 'connected':
                    try:
                        if session.process.model_context()[0].replace('\\', '/').casefold() == wanted:
                            break
                    except (OSError, ValueError, RuntimeError):
                        pass
                cancelled.wait(.15)

            def regenerate(client, deadline):
                check(deadline)
                client.request('(set run_game_scripts false)', min(10, deadline - time.monotonic()))
                writer = Decorators(session, root, source, deadline)
                # The private tag already contains the Blender draft. Use its
                # loaded identity map for each explicit cache rebuild.
                loaded = scenario_decorator_edits.Edit(writer.current, writer.current)
                writer.apply(loaded, deadline, check_cancel=lambda: check(deadline))
                result = []
                for number, (index, name, mask) in enumerate(picks, 1):
                    zone_deadline = min(deadline, time.monotonic() + 180)
                    check(zone_deadline)
                    progress(f'Rebuilding {name} ({number}/{len(picks)})…')
                    if scope(session, client, zone_deadline) != (index, mask):
                        client.request(f'(switch_zone_set {quote(name)})', min(15, zone_deadline - time.monotonic()))
                        while scope(session, client, zone_deadline) != (index, mask):
                            check(zone_deadline)
                            cancelled.wait(.15)
                    counts = writer.regenerate(loaded, zone_deadline, cancelled, expected_mask=mask)
                    if (scope(session, client, zone_deadline) != (index, mask)
                            or counts != sapien_decorator_cache.rendered_counts(writer, writer.document, mask)):
                        raise ValueError(f'{name}: Sapien did not retain the rebuilt decorator cache.')
                    result.append((name, counts))
                return tuple(result)

            timeout = 120 + 180 * len(picks)
            future = session._submit_operation(regenerate, timeout=timeout)
            deadline = time.monotonic() + timeout
            while not future.done():
                check(deadline)
                cancelled.wait(.1)
            result = future.result()
            if disk_revision(path) != baseline:
                raise ValueError('The scenario tag changed during the build. Rebuild the current version.')
            for name, expected in dependencies.items():
                check()
                if scenario_zone_build.stamp(root / name, disk_only=True) != expected:
                    raise ValueError(f'{Path(name).name} changed during the decorator rebuild.')
            for name, expected in assets.items():
                check()
                if asset_signature(root, name) != expected:
                    raise ValueError(f'{Path(name).name} or its render model changed during the decorator rebuild.')
            check()
            for name, counts in result:
                scenario_build_logs.note(f'{name}: {sum(counts.values()):,} instances across {len(counts)} BSPs')
            return result
        finally:
            try:
                if session is not None:
                    close(session)
            finally:
                scenario_build_logs.collect_engine_reports(working)
                for link in links:
                    link.rmdir()
