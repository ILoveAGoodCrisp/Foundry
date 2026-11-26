"""Run the Reach lightmapper stages in the background for a private airprobe bake."""
from concurrent.futures import CancelledError
from os import cpu_count
from pathlib import Path
from shutil import rmtree
from subprocess import CalledProcessError, TimeoutExpired
from uuid import uuid4

from ... import utils


def prepare(scenario, bsp, quality, project, cancelled, progress):
    job = str(uuid4().int % 2_147_483_646 + 1)
    blob = str(Path('faux') / job)
    parent = (Path(project) / 'faux').resolve()
    work = parent / job
    count = min(8, max(1, (cpu_count() or 2) - 2))

    def tool(*args):
        return utils.prepare_tool(list(args), force_tool_fast=True, in_background=True)

    def task(label, *args):
        return label, (tool(*args),)

    tasks = [task('Preparing BSP lighting data', 'faux_data_sync', scenario, bsp),
             task('Preparing the lighting farm', 'faux_farm_begin', scenario, bsp, 'all', quality, job, 'true')]
    for command, label in (('dillum', 'Direct illumination'), ('pcast', 'Casting photons'),
                           ('radest_extillum', 'Extended illumination'), ('fgather', 'Final gather')):
        native = 'faux_farm_' + command
        tasks.append((label, tuple(tool(native, blob, str(i), str(count)) for i in range(count))))
        tasks.append(task(f'{label} merge', native + '_merge', blob, str(count)))
    tasks.extend((
        task('Saving generated lighting', 'faux_farm_finish', blob),
        task('Resolving analytical lights', 'faux-reorganize-mesh-for-analytical-lights', scenario, bsp),
        task('Packing baked lighting', 'faux-build-vmf-textures-from-quadratic', scenario, bsp, 'true', 'true'),
    ))
    overrides = ('Applying manual overrides',
                 (utils.prepare_tool(['scenario-manually-update-air-probes', scenario, 'false'],
                                     force_tool=True, in_background=True),))

    def run(has_overrides):
        if cancelled.is_set():
            raise CancelledError('Airprobe bake cancelled.')
        if work.resolve() != work or work.parent != parent or work.exists():
            raise ValueError('The private lighting job directory is already in use.')
        parent.mkdir(exist_ok=True)
        work.mkdir(exist_ok=False)
        try:
            for label, runners in (*tasks, overrides) if has_overrides else tasks:
                progress(f'{label}…')
                run_stage(label, runners, cancelled)
        finally:
            if work.is_dir() and work.resolve() == work:
                rmtree(work)

    return run


def run_stage(label, runners, cancelled):
    children = []
    try:
        for launch in runners:
            if cancelled.is_set():
                raise CancelledError('Airprobe bake cancelled.')
            children.append(launch())
        while children:
            if cancelled.is_set():
                raise CancelledError('Airprobe bake cancelled.')
            for child in children[:]:
                status = child.poll()
                if status is not None:
                    children.remove(child)
                    if status:
                        raise RuntimeError(f'{label} failed with Tool exit code {status}. See Foundry Output.')
            cancelled.wait(.25)
    except CalledProcessError as exc:
        raise RuntimeError(f'{label} failed with Tool exit code {exc.returncode}. See Foundry Output.') from exc
    finally:
        for child in children:
            try:
                if child.returncode is None:
                    child.terminate()
            except OSError:
                pass
        for child in children:
            try:
                child.wait(timeout=5)
            except TimeoutExpired:
                try:
                    child.kill()
                    child.wait(timeout=5)
                except (CalledProcessError, OSError):
                    pass
                except TimeoutExpired as exc:
                    raise RuntimeError('Reach Tool did not stop after cancellation.') from exc
            except (CalledProcessError, OSError):
                pass
