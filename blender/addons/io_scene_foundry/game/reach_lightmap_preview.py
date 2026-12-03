"""Bake and verify lightmaps for a privately recompiled Reach scenario."""
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from contextvars import copy_context
from dataclasses import dataclass
from pathlib import PureWindowsPath
from threading import Event

from . import lightmap_farm
from ..tags import scenario_wetness as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument


SKIPPED_LIGHTMAP_STAGES = {
    'lightmapper failed: this blob has been marked to not cast photons!',
    'lightmapper failed: running radiance estimate exit illuminatio step on a job that was marked it is not needed',
    'lightmapper failed: running final gather on a job that was marked final gather as not needed',
    'lightmapper failed: running final gather merge on a job that was marked it as not needed',
}


def check_tool_output(filename, output):
    """Reach can fail a farm command yet exit successfully."""
    skipped = ''
    succeeded = False
    for line in output.splitlines():
        message = line.strip()
        normalized = message.casefold()
        if normalized.startswith(('error!', 'task failed')):
            raise RuntimeError(f'{filename}: {message}')
        if normalized.startswith('lightmapper failed:'):
            if normalized not in SKIPPED_LIGHTMAP_STAGES:
                raise RuntimeError(f'{filename}: {message}')
            skipped = skipped or message
        if message == 'TASK SUCCEEDED':
            succeeded = True
    # A quality preset can skip an optional stage and still write its partition.
    if skipped and not succeeded:
        raise RuntimeError(f'{filename}: {skipped}')


@dataclass(frozen=True)
class Review:
    reference: str
    bsps: tuple[str, ...]
    textures: int


def private_file(document, folder, path):
    target = (document.tags_root / path).resolve() if path else None
    if target is None or not target.is_relative_to(folder) or not target.is_file():
        raise ValueError(f'Reach Tool did not produce a private lightmap dependency for {path or "the rebuilt BSP"}.')
    return target


def saved_scope(path, tags_root, only_bsp=''):
    """An existing map defines which BSPs receive baked lighting."""
    with read_only_tags(), ScenarioDocument(path, tags_root=tags_root, game='reach', must_exist=True) as document:
        top = document.tag.root()
        sources = tags.block(top, 'structure bsps')
        lightmap = tags.reference(document, top, 'new lightmaps', '.scenario_lightmap')
        if lightmap:
            indices = []
            for row in tags.block(tags.open_root(document, lightmap), 'lightmap BSP references'):
                ref = tags.reference(document, row, 'lightmap bsp data reference', '.scenario_lightmap_bsp_data')
                if not ref:
                    continue
                index = tags.read_value(tags.open_root(document, ref), 'bsp reference index', -1)
                if not 0 <= index < len(sources) or index in indices:
                    raise ValueError('The saved lightmap has an invalid or duplicate BSP binding.')
                indices.append(index)
        else:
            indices = [i for i, row in enumerate(sources) if document.reference(row, 'structure bsp')]
        if only_bsp:
            requested = PureWindowsPath(only_bsp)
            for index in indices:
                source = document.reference(sources[index], 'structure bsp')
                if source and PureWindowsPath(source.RelativePathWithExtension) == requested:
                    return (index,)
            raise ValueError(f'{requested.stem} has no BSP lighting to rebuild in this scenario.')
        return tuple(sorted(indices))


def inspect(path, tags_root, indices):
    folder = path.parent
    with read_only_tags(), ScenarioDocument(path, tags_root=tags_root, game='reach', must_exist=True) as document:
        top = document.tag.root()
        name = tags.reference(document, top, 'new lightmaps', '.scenario_lightmap')
        private_file(document, folder, name)
        data = tags.open_root(document, name)
        lit = {}
        textures = set()
        for entry in tags.block(data, 'lightmap BSP references'):
            ref = tags.reference(document, entry, 'lightmap bsp data reference', '.scenario_lightmap_bsp_data')
            if not ref:
                continue
            private_file(document, folder, ref)
            lighting = tags.open_root(document, ref)
            index = tags.read_value(lighting, 'bsp reference index', -1)
            if index in lit:
                raise ValueError('Reach Tool returned two lightmap records for the same BSP.')
            lit[index] = lighting
            for field in ('light direction texture reference', 'light intensity texture reference'):
                texture = tags.reference(document, lighting, field, '.bitmap')
                if texture:
                    textures.add(private_file(document, folder, texture))
        sources = tags.block(top, 'structure bsps')
        if set(lit) != set(indices):
            raise ValueError('Reach Tool did not return the requested BSP lightmap bindings.')
        names = []
        for index in indices:
            reference = tags.reference(document, sources[index], 'structure bsp', '.scenario_structure_bsp')
            source = private_file(document, folder, reference)
            structure = tags.open_root(document, reference)
            lighting = lit.get(index)
            expected = tags.read_value(structure, 'import info checksum')
            if lighting is None or expected is None or tags.read_value(lighting, 'structure BSP import checksum') != expected:
                raise ValueError(f'{source.stem} has no lightmap for the rebuilt geometry.')
            names.append(source.stem)
        return Review(name, tuple(names), len(textures))


class StageCancellation:
    """Stop sibling Tool processes on failure without marking the whole build as user-cancelled."""

    def __init__(self, cancelled):
        self.cancelled = cancelled
        self.failed = Event()

    def is_set(self):
        return self.cancelled.is_set() or self.failed.is_set()


def farm_stage(working, blob, step, workers, run, cancelled, progress=None):
    if workers == 1:
        run(working, lightmap_farm.worker(blob, step, 0, 1))
    else:
        stop = StageCancellation(cancelled)
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix='Reach lightmap') as pool:
            try:
                jobs = []
                for index in range(workers):
                    if stop.is_set():
                        raise CancelledError('Rebuilt lightmap bake cancelled.')
                    args = lightmap_farm.worker(blob, step, index, workers)
                    # Each process writes to the parent scenario build's diagnostics.
                    jobs.append(pool.submit(copy_context().run, run, working, args, stop=stop))
                for completed, job in enumerate(as_completed(jobs), 1):
                    job.result()
                    if progress is not None:
                        progress(completed)
            except BaseException:
                stop.failed.set()
                raise
    if cancelled.is_set():
        raise CancelledError('Rebuilt lightmap bake cancelled.')
    run(working, lightmap_farm.merge(blob, step, workers))


def bake(working, path, baseline, tags_root, run, cancelled, progress, *, quality='direct_only', workers=1, only_bsp=''):
    if workers < 1:
        raise ValueError('Lightmap builds require at least one worker.')
    target = str(path.relative_to(tags_root).with_suffix(''))
    indices = saved_scope(baseline, tags_root, only_bsp)
    if not indices:
        raise ValueError('The saved scenario has no BSP lightmap bindings to rebuild.')
    with read_only_tags(), ScenarioDocument(path, tags_root=tags_root, game='reach', must_exist=True) as document:
        sources = tags.block(document.tag.root(), 'structure bsps')
        names = tuple(document.reference(sources[index], 'structure bsp').ShortName for index in indices)
    for index, name in enumerate(names, 1):
        job = str(index)  # The working directory and its faux jobs are unique to this build.
        blob = str(PureWindowsPath('faux', job))
        for label, step in lightmap_farm.steps(target, name, quality, '', job, reach=True):
            if cancelled.is_set():
                raise CancelledError('Rebuilt lightmap bake cancelled.')
            stage_label = f'BSP {index} of {len(names)} · {label} for {name}'
            if isinstance(step, str):
                def partition_progress(done):
                    progress(f'{stage_label} · {done}/{workers} workers finished')

                progress(f'{stage_label} · {workers} workers' if workers > 1 else stage_label)
                farm_stage(working, blob, step, workers, run, cancelled, partition_progress)
            else:
                progress(stage_label)
                run(working, step)
    if cancelled.is_set():
        raise CancelledError('Rebuilt lightmap bake cancelled.')
    return inspect(path, tags_root, indices)
