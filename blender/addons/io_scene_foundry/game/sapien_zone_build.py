"""Run Sapien's streaming-cache builders in a private, disposable session."""
from concurrent.futures import CancelledError
from pathlib import Path
from shutil import copyfile, rmtree
import time
from uuid import uuid4

from . import game_runtime_patches, reach_remote
from .sapien_zone_sets import ZoneSets
from .. import scenario_build_logs
from ..tags import scenario_zone_build as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_save_history import transaction


def build(executable, project, root, path, edit, selection, reads, cancel, progress, *, sky_edit=None):
    name = 'foundry_visibility_' + uuid4().hex
    scratch, working = root / name, project / name
    if scratch.resolve() != scratch or scratch.parent != root or working.resolve() != working:
        raise ValueError('Invalid private visibility build directory.')
    target = scratch / path.name
    source = target.relative_to(root).as_posix()
    patches = game_runtime_patches.background_patch_records(executable, 'reach', 'sapien')
    session = None
    work_created = False
    links = []

    def check(deadline=None):
        if cancel.is_set():
            raise CancelledError('Visibility and audibility build cancelled.')
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError('Sapien visibility and audibility build timed out.')

    with transaction(reads), read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        check()
        plan, picks = tags.prepare(document, edit, selection, sky_edit=sky_edit)
        check()
        scratch.mkdir(exist_ok=False)
        try:
            # Sapien allows one editor per working directory. A private
            # project keeps the mutex, init scripts and reports away from Live View.
            from _winapi import CreateJunction

            working.mkdir(exist_ok=False)
            work_created = True
            for folder in ('tags', 'bin', 'MCC', 'maps'):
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
            target.write_bytes(document.tag.write_to_bytes())
            progress('Opening the private Sapien build session…')
            session = reach_remote.launch([str(executable), str(working / 'tags' / source)], working, game='reach',
                                          start_hidden=True, close_with_parent=True, script_compiler=True,
                                          memory_patches=patches)
            session.live_view = True
            wanted = Path(source).with_suffix('').as_posix().casefold()
            startup = time.monotonic() + 180
            while True:
                check(startup)
                info = session.info()
                if info.state in {'exited', 'closed', 'error'}:
                    raise RuntimeError('Sapien could not open the build scenario. ' + info.detail)
                if info.state == 'connected':
                    try:
                        if session.process.model_context()[0].replace('\\', '/').casefold() == wanted:
                            break
                    except (OSError, ValueError):
                        pass  # HaloScript may connect before the scenario loads.
                cancel.wait(.1)

            def generate(client, deadline):
                client.request('(set run_game_scripts false)', min(10, deadline-time.monotonic()))
                enabled = client.request('(set enable_audibility_generation true)', min(10, deadline-time.monotonic()))
                if not enabled.value:
                    raise ValueError('Sapien did not enable audibility generation.')
                writer = ZoneSets(session, root, source, deadline)
                result = []
                for number, (index, entry) in enumerate(picks, 1):
                    check(deadline)
                    progress(f'Building {entry.name} ({number}/{len(picks)})…')
                    status, = writer.staging.operations([(18, index, 0, 0, 0)], deadline)
                    writer.visibility()
                    if not status or writer.active != index or writer.active_mask != entry.bsps:
                        raise ValueError(f'{entry.name}: Sapien did not activate the requested BSPs.')
                    result.append(writer.generated[entry.bsps])
                return result

            timeout = max(180, 60 * len(picks))
            future = session._submit_operation(generate, timeout=timeout)
            deadline = time.monotonic() + timeout
            while not future.done():
                check(deadline)
                cancel.wait(.1)
            progress('Verifying generated visibility and audibility…')
            result = tags.pack(document, plan, future.result())
            tags.checkpoint(document, plan, disk_dependencies=True)
            check()
            return result
        finally:
            try:
                if session:
                    process = session.process
                    try:
                        if process_handle := process.h:
                            api = process.api
                            owner = api.GetCurrentProcess()
                            handle = api.DuplicateHandle(owner, process_handle, owner, 0, False, 2)
                            try:
                                if api.WaitForSingleObject(handle, 0) == 258:
                                    api.TerminateProcess(handle, 0)
                                api.WaitForSingleObject(handle, 3000)
                            finally:
                                api.CloseHandle(handle)
                    finally:
                        session.close()
            finally:
                try:
                    if work_created and working.resolve() == working:
                        scenario_build_logs.collect_engine_reports(working)
                        for link in links:
                            link.rmdir()
                        rmtree(working)
                finally:
                    if scratch.resolve() == scratch:
                        rmtree(scratch)
