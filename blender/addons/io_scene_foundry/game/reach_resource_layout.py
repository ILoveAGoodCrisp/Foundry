"""Generate Reach category resources in a disposable Sapien process."""
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path
from shutil import copyfile, rmtree
import time
from uuid import uuid4

from . import game_runtime_patches, reach_remote, sapien_editor
from .reach_remote_patch import Image
from .sapien_pathfinding_build import close
from ..tags import scenario_resource_layout as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_save_history import read_bytes, transaction


def prepare(path, root, action, reads, cancelled, *, executable=None, project=None, progress=None, merge_category=None,
            preserve_main_placements=False):
    if progress is None:
        def progress(_status):
            pass
    with transaction(reads):
        def generate(document, revision, action):
            return split(document, revision, action, executable, project, cancelled, progress)

        if cancelled.is_set():
            raise CancelledError('Resource preparation cancelled.')
        return tags.prepare(path, root, action, generate=generate, merge_category=merge_category,
                            preserve_main_placements=preserve_main_placements)


def split(document, revision, action, executable, project, cancelled, progress):
    image = Image(Path(executable).read_bytes())
    if image.build.sha256 != sapien_editor.SHA256 or image.profile.tool != 'sapien':
        raise ValueError('The resource generator needs the verified Reach Sapien build.')
    from _winapi import CreateJunction

    name = 'foundry_split_' + uuid4().hex
    root = document.tags_root
    folder, working = root / name, project / name
    if folder.resolve() != folder or working.resolve() != working:
        raise ValueError('Invalid private split resource folder.')

    def check(deadline, session):
        if cancelled.is_set():
            raise CancelledError('Resource preparation cancelled.')
        if time.monotonic() >= deadline:
            raise TimeoutError('The private Sapien resource generator timed out.')
        if session.info().state in {'closed', 'exited', 'error'}:
            raise ValueError('The private Sapien resource generator stopped.')

    def generate(private):
        progress('Opening a private Sapien resource generator…')
        relative = private.relative_to(root)
        session = reach_remote.launch([str(executable), str(working / 'tags' / relative)], working, game='reach',
            start_hidden=True, close_with_parent=True, script_compiler=True,
            memory_patches=game_runtime_patches.background_patch_records(executable, 'reach', 'sapien'))
        session.live_view = session.resource_layout_build = True
        commands = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Foundry native split resources')
        try:
            wanted = relative.with_suffix('').as_posix().casefold()
            deadline = time.monotonic() + 180
            while True:
                check(deadline, session)
                if session.info().state == 'connected':
                    try:
                        loaded = session.process.model_context()[0].replace('\\', '/').casefold()
                        if loaded == wanted and sapien_editor.output_control(session) is not None:
                            break
                    except (OSError, ValueError, RuntimeError):
                        pass
                cancelled.wait(.15)
            progress('Generating the scenario’s split resource files…')
            # Split writes its own sidecars. Do not issue native Save, which
            # could rewrite other loaded tags as well as the private scenario.
            task = commands.submit(sapien_editor.editor_command, session, 'SPLIT_RESOURCES', timeout_ms=90000)
            deadline = time.monotonic() + 95
            while not task.done():
                check(deadline, session)
                cancelled.wait(.15)
            task.result()
            check(deadline, session)
            if session.process.model_context()[0].replace('\\', '/').casefold() != wanted:
                raise ValueError('The private resource generator changed scenarios.')
        finally:
            try:
                close(session)
            finally:
                commands.shutdown(wait=True, cancel_futures=True)

    folder.mkdir(exist_ok=False)
    try:
        working.mkdir(exist_ok=False)
        links = []
        try:
            for directory in ('tags', 'bin', 'MCC', 'maps', 'bink', 'fmod'):
                source = root if directory == 'tags' else project / directory
                if source.is_dir():
                    alias = working / directory
                    CreateJunction(str(source), str(alias))
                    links.append(alias)
            for filename in ('project.root', 'steam_appid.txt'):
                if (project / filename).is_file():
                    copyfile(project / filename, working / filename)
            for filename in ('init.txt', 'bonobo_init.txt'):
                (working / filename).write_text('run_game_scripts 0\n', encoding='ascii')
            private = folder / document.system_path.name
            private.write_bytes(read_bytes(document.system_path))
            with read_only_tags(), ScenarioDocument(private, tags_root=root, game='reach', must_exist=True) as input_tag:
                tags.stage_input(input_tag, private)
            generate(private)
            progress('Verifying the generated resources and references…')
            return tags.generated(document, revision, private, action)
        finally:
            if working.resolve() == working:
                for link in links:
                    link.rmdir()
                rmtree(working)
    finally:
        if folder.resolve() == folder:
            rmtree(folder)
