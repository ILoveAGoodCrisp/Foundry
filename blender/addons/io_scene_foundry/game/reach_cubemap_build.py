"""Capture Reach cubemaps in an independent TagTest working directory."""
from concurrent.futures import CancelledError
from pathlib import Path
from shutil import copyfile, rmtree
from time import monotonic
from uuid import uuid4

from . import game_runtime_patches, reach_remote, remote_farm
from .. import scenario_build_logs
from ..tags import scenario_cubemap_build as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_save_history import transaction


def build(executable, project, root, path, edit, reads, convert, cancelled, progress):
    key = 'foundry_cubemaps_' + uuid4().hex[:16]
    relative = Path(key)
    scratch, working = root / relative, project / relative
    if scratch.resolve() != scratch or working.resolve() != working or scratch.parent != root or working.parent != project:
        raise ValueError('Invalid private cubemap capture directory.')

    def check():
        if cancelled.is_set():
            raise CancelledError('Cubemap generation cancelled.')

    from _winapi import CreateJunction

    with transaction(reads), read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        check()
        progress('Preparing the cubemap capture…')
        plan = tags.prepare(doc, edit)
        check()
        target = scratch / path.name
        scenario = str(target.relative_to(root).with_suffix(''))
        capture = working / 'cubemaps'
        links = []
        work_created = False
        scratch.mkdir(exist_ok=False)
        try:
            working.mkdir(exist_ok=False)
            work_created = True
            for folder in ('tags', 'bin', 'MCC', 'maps', 'bink', 'fmod'):
                source = root if folder == 'tags' else project / folder
                if source.is_dir():
                    link = working / folder
                    CreateJunction(str(source), str(link))
                    links.append(link)
            for filename in ('project.root', 'steam_appid.txt'):
                source = project / filename
                if source.is_file():
                    copyfile(source, working / filename)
            init = remote_farm.init_text('reach', scenario)
            for filename in ('init.txt', 'bonobo_init.txt'):
                (working / filename).write_text(init, encoding='ascii')
            target.write_bytes(doc.tag.write_to_bytes())
            files = capture_sources(executable, working, capture, scenario, cancelled, progress)
            check()
            with ScenarioDocument(target, tags_root=root, game='reach', must_exist=True) as private:
                # Capture used the existing reflections. Redirect every binding
                # before Tool conversion, including BSPs with no new faces.
                temporary = tags.scratch_bindings(private, relative)
                manifest = tags.source_manifest(capture, files, len(plan.points), temporary)
                private.tag.write_atomic(target)
            progress('Converting captured cubemap faces…')
            output = convert(working, scenario, capture)
            check()
            return tags.collect(doc, plan, temporary, manifest, output)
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


def capture_sources(executable, working, directory, scenario, cancelled, progress):
    patches = game_runtime_patches.background_patch_records(executable, 'reach', 'tag_test')
    session = reach_remote.launch([str(executable)], working, game='reach', start_hidden=True, close_with_parent=True,
                                  memory_patches=patches)
    try:
        progress('Opening the private TagTest capture…')
        deadline = monotonic() + 240
        wanted = Path(scenario).as_posix().casefold()
        while monotonic() < deadline and not cancelled.is_set():
            info = session.info()
            if info.state in {'closed', 'exited', 'error'}:
                raise RuntimeError('TagTest could not open the capture scenario. ' + info.detail)
            if info.state == 'connected':
                try:
                    name = session.process.model_context()[0].replace('\\', '/').casefold()
                    if name.removesuffix('.scenario') == wanted:
                        break
                except (OSError, ValueError):
                    pass
            cancelled.wait(.15)
        else:
            if cancelled.is_set():
                raise CancelledError('Cubemap generation cancelled.')
            raise TimeoutError('The cubemap capture scenario did not finish loading.')
        future = remote_farm.capture(session, 'cubemap', directory, (), cancelled, progress)
        while not future.done() and not cancelled.is_set():
            cancelled.wait(.15)
        if cancelled.is_set():
            raise CancelledError('Cubemap generation cancelled.')
        return future.result()
    finally:
        try:
            process = session.process
            if process.h:
                process.terminate()
                process.api.WaitForSingleObject(process.h, 5000)
        finally:
            session.close()
