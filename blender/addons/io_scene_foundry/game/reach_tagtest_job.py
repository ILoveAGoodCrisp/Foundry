"""Run explicit Reach tool jobs away from the editing session and its outputs."""
from concurrent.futures import CancelledError
from contextlib import contextmanager
from pathlib import Path
from shutil import copyfile, copytree
from tempfile import TemporaryDirectory
from time import monotonic

from . import game_runtime_patches, reach_remote, remote_farm
from .. import scenario_build_logs


@contextmanager
def working_directory(project, root, prefix, *, private_shaders=False):
    from _winapi import CreateJunction

    with TemporaryDirectory(prefix=prefix, dir=project) as temporary:
        working = Path(temporary)
        links = []
        try:
            for folder in ('tags', 'bin', 'MCC', 'maps', 'bink', 'fmod'):
                if folder == 'tags' and private_shaders:
                    continue
                source = root if folder == 'tags' else project / folder
                if source.is_dir():
                    link = working / folder
                    CreateJunction(str(source), str(link))
                    links.append(link)
            if private_shaders:
                tags = working / 'tags'
                tags.mkdir()
                for source in root.iterdir():
                    target = tags / source.name
                    if source.is_dir():
                        if source.name.casefold() == 'shaders':
                            copytree(source, target)
                        else:
                            CreateJunction(str(source), str(target))
                            links.append(target)
                    elif source.is_file():
                        copyfile(source, target)
            for filename in ('project.root', 'steam_appid.txt'):
                source = project / filename
                if source.is_file():
                    copyfile(source, working / filename)
            yield working
        finally:
            try:
                scenario_build_logs.collect_engine_reports(working)
            finally:
                for link in links:
                    link.rmdir()


@contextmanager
def open_scenario(executable, working, scenario, cancelled, *, multiplayer=False, memory_patches=()):
    init = remote_farm.init_text('reach', scenario)
    if multiplayer:
        init = 'game_multiplayer sandbox\n' + init
    for filename in ('init.txt', 'bonobo_init.txt'):
        (working / filename).write_text(init, encoding='ascii')
    if cancelled.is_set():
        raise CancelledError('The TagTest job was cancelled.')
    patches = [*game_runtime_patches.background_patch_records(executable, 'reach', 'tag_test'), *memory_patches]
    session = reach_remote.launch([str(executable)], working, game='reach', start_hidden=True, close_with_parent=True,
                                  memory_patches=patches)
    try:
        deadline = monotonic() + 240
        wanted = scenario.replace('\\', '/').casefold()
        while monotonic() < deadline and not cancelled.is_set():
            info = session.info()
            if info.state in {'closed', 'exited', 'error'}:
                raise RuntimeError('TagTest could not open the scenario. ' + info.detail)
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
                raise CancelledError('The TagTest job was cancelled.')
            raise TimeoutError('TagTest did not finish loading the scenario.')
        yield session
    finally:
        try:
            process = session.process
            if process.h:
                process.terminate()
                process.api.WaitForSingleObject(process.h, 5000)
        finally:
            session.close()
