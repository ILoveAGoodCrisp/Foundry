"""Build Reach pathfinding in a disposable, verified Sapien session."""
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path
from shutil import copyfile, rmtree
import re
import time
from uuid import uuid4

from . import game_runtime_patches, reach_remote, sapien_editor, sapien_sync_native
from .reach_model import quote
from .sapien_navigation import loaded_floor_bsps
from .. import scenario_build_logs
from ..tags import scenario_pathfinding as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_ai import block, value
from ..tags.scenario_save_history import read_bytes, transaction
from ..tags.scenario_structure_inspection import dependency_path


FINISHED_BSP = re.compile(rb'took [\d.]+ seconds to generate pathfinding for BSP (\d+)\b')
FINISHED_MASK = b'seconds to generate pathfinding for BSP mask'
FINISHED_ALL = b'seconds to generate pathfinding for all BSPs'


def scope(session, client, deadline):
    expected = session.info().connections, sapien_sync_native.model_context(session.process)
    index = client.request('(current_zone_set_fully_active)', max(.001, deadline-time.monotonic())).value
    mask = loaded_floor_bsps(session, expected, deadline)
    return index, mask


def startup_zone(zones, name):
    name = str(name or '')
    key = name.casefold()
    if not key or sum(str(value(zone, 'name') or '').casefold() == key for zone in zones) != 1:
        return None
    try:
        return quote(name)
    except ValueError:
        return None


def private_resources(document, folder):
    """Redirect the category split files that native Save can write."""
    remapped = {}
    for resource in block(document.tag.root(), 'scenario resources'):
        for split in block(resource, 'new split resources'):
            for field in split.fields():
                if field.type_name != 'tag reference':
                    continue
                reference = document.reference(split, field.clean_name)
                if reference is None:
                    continue
                relative = reference.RelativePathWithExtension
                source = dependency_path(document.tags_root, relative)
                if relative not in remapped:
                    target = folder / f'{len(remapped):03}_{source.name}'
                    remapped[relative] = target
                    try:
                        data = read_bytes(source)
                    except FileNotFoundError:
                        pass
                    else:
                        target.write_bytes(data)
                document.set_reference(split, field.clean_name, remapped[relative])
    return tuple(path for path in remapped.values() if path.is_file())


def debug_log(working):
    return b'\n'.join(path.read_bytes() for path in sorted((working / 'reports').glob('reports_*/ai_debug.txt')))


def close(session):
    process = session.process
    try:
        if process.h:
            api = process.api
            current = api.GetCurrentProcess()
            owner = api.DuplicateHandle(current, process.h, current, 0, False, 2)
            try:
                if api.WaitForSingleObject(owner, 0) == 258:
                    api.TerminateProcess(owner, 0)
                api.WaitForSingleObject(owner, 3000)
            finally:
                api.CloseHandle(owner)
    finally:
        session.close()


def build(executable, project, root, path, revision, selection, reads, cancelled, progress, *, startup_timeout=1200,
          zone_edit=None):
    from _winapi import CreateJunction
    from .reach_remote_patch import Image

    image = Image(Path(executable).read_bytes())
    if image.build.sha256 != sapien_editor.SHA256 or image.profile.tool != 'sapien':
        raise ValueError('This pathfinding command requires a verified Reach Sapien executable.')
    name = 'foundry_pathfinding_' + uuid4().hex
    temporary, working = root / name, project / name
    if temporary.resolve() != temporary or working.resolve() != working:
        raise ValueError('Invalid private pathfinding build folder.')
    scenario = temporary / path.name
    relative = scenario.relative_to(root)
    all_bsps = selection is None
    zone_index, requested = (None, 0) if all_bsps else selection
    if not all_bsps and (type(zone_index) is not int or zone_index < 0 or requested <= 0):
        raise ValueError('Wait for a zone set with structure BSPs to become active.')

    def check(deadline=None, session=None):
        if cancelled.is_set():
            raise CancelledError('Pathfinding build cancelled.')
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError('Sapien pathfinding build timed out.')
        if session is not None and session.info().state in {'closed', 'exited', 'error'}:
            raise ValueError('The private Sapien session stopped while building pathfinding.')

    def run():
        check()
        startup = None
        with read_only_tags(), ScenarioDocument(scenario, tags_root=root, game='reach', must_exist=True) as doc:
            # Native all-BSP generation can produce different sectors with a different startup zone.
            if not all_bsps:
                zones = block(doc.tag.root(), 'zone sets')
                if zone_index >= len(zones) or value(zones[zone_index], 'bsp zone flags') & 0xffffffff != requested:
                    raise ValueError('The requested zone set differs from the build inputs. Check the zone set and rebuild.')
                zone_name = value(zones[zone_index], 'name')
                startup = startup_zone(zones, zone_name)
            private_resources(doc, temporary)
            doc.tag.write_atomic(scenario)
        init = 'run_game_scripts 0\n'
        if startup is not None:
            init += f'game_initial_zone_set {startup}\n'
        for name in ('init.txt', 'bonobo_init.txt'):
            (working / name).write_text(init, encoding='ascii')
        progress('Opening the private Sapien build session…')
        session = reach_remote.launch([str(executable), str(working / 'tags' / relative)], working, game='reach',
            start_hidden=True, close_with_parent=True, script_compiler=True,
            memory_patches=game_runtime_patches.background_patch_records(executable, 'reach', 'sapien'))
        session.live_view = session.pathfinding_build = True
        commands = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Foundry native pathfinding')
        try:
            ready = time.monotonic() + startup_timeout
            wanted = relative.with_suffix('').as_posix().casefold()
            next_update, last_update = 0., None

            def report_pathfinding(phase):
                nonlocal next_update, last_update
                now = time.monotonic()
                if now < next_update:
                    return
                next_update = now + 1.
                message = sapien_editor.pathfinding_progress(session)
                if message and (phase, message) != last_update:
                    last_update = phase, message
                    progress(f'{phase} · {message}')

            while True:
                check(ready, session)
                if session.info().state == 'connected':
                    try:
                        loaded = session.process.model_context()[0].replace('\\', '/').casefold()
                        if loaded == wanted and sapien_editor.output_control(session) is not None:
                            break
                    except (OSError, ValueError):
                        pass
                report_pathfinding('Opening the private Sapien build session')
                cancelled.wait(.15)

            def activate(client, deadline):
                client.request('(set run_game_scripts false)', min(10., deadline-time.monotonic()))
                if not all_bsps and scope(session, client, deadline) != selection:
                    client.request(f'(switch_zone_set {quote(zone_name)})', min(90., deadline-time.monotonic()))
                    while scope(session, client, deadline) != selection:
                        check(deadline, session)
                        cancelled.wait(.2)

            def wait_for(future, deadline, *, watch_build=False):
                while not future.done():
                    check(deadline, session)
                    if watch_build:
                        report_pathfinding('Building pathfinding')
                    cancelled.wait(.15)
                check(deadline, session)
                return future.result()

            wait_for(session._submit_operation(activate, timeout=150), time.monotonic()+150)
            before = len(debug_log(working))
            progress('Building pathfinding for all BSPs…' if all_bsps else f'Building pathfinding for {zone_name}…')
            timeout = 900 * enabled.bit_count()
            command = 'PATHFINDING_ALL' if all_bsps else 'PATHFINDING_CURRENT'
            task = commands.submit(sapien_editor.editor_command, session, command, timeout_ms=timeout*1000)
            wait_for(task, time.monotonic()+timeout, watch_build=True)
            log = debug_log(working)[before:]
            rebuilt = {int(index) for index in FINISHED_BSP.findall(log)}
            planned = {i for i in range(enabled.bit_length()) if tags.in_scope(i, enabled)}
            if rebuilt != planned or (FINISHED_ALL if all_bsps else FINISHED_MASK) not in log:
                raise ValueError('Sapien did not report a completed rebuild for every eligible BSP.')
            if all_bsps:
                if session.process.model_context()[0].replace('\\', '/').casefold() != wanted:
                    raise ValueError('The private editor changed scenarios during generation.')
            elif wait_for(session._submit_operation(lambda client, deadline: scope(session, client, deadline), timeout=15),
                          time.monotonic()+15) != selection:
                raise ValueError('The private editor changed zone set during generation.')
            progress('Verifying the generated navigation…')
            task = commands.submit(sapien_editor.editor_command, session, 'SAVE', timeout_ms=90000)
            wait_for(task, time.monotonic()+90)
            return enabled
        finally:
            try:
                close(session)
            finally:
                commands.shutdown(wait=True, cancel_futures=True)

    links = []
    with transaction(reads):
        with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
            available, enabled = tags.bsp_masks(doc)
        requested = available if all_bsps else requested
        if requested & ~available:
            raise ValueError('The active zone set includes an unknown BSP. Reload Live View.')
        enabled &= requested
        if not enabled:
            raise ValueError('This build scope has no BSPs with pathfinding enabled.')
        check()
        temporary.mkdir(exist_ok=False)
        try:
            working.mkdir(exist_ok=False)
            try:
                for directory in ('tags', 'bin', 'MCC', 'maps', 'bink', 'fmod'):
                    source = root if directory == 'tags' else project / directory
                    if source.is_dir():
                        alias = working / directory
                        CreateJunction(str(source), str(alias))
                        links.append(alias)
                for name in ('project.root', 'steam_appid.txt'):
                    if (project / name).is_file():
                        copyfile(project / name, working / name)
                return tags.prepare(path, root, revision, scenario, run, bsp_mask=requested, all_bsps=all_bsps,
                                    zone_edit=zone_edit)
            finally:
                if working.resolve() == working:
                    scenario_build_logs.collect_engine_reports(working)
                    for link in links:
                        link.rmdir()
                    rmtree(working)
        finally:
            if temporary.resolve() == temporary:
                rmtree(temporary)
