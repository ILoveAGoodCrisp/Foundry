"""Batch instance snapshot conversion without depending on Blender's API."""
from contextlib import contextmanager
from dataclasses import dataclass
import heapq
import math
import os
from pathlib import Path
import re
import shutil
import tempfile


STAGING_PREFIX = '.foundry_instances_'


@dataclass(frozen=True)
class Snapshot:
    path: Path
    bsp: Path
    weight: int

    @property
    def image(self):
        return self.path.with_suffix('.tif')

    @property
    def atlas(self):
        return self.path.with_name(self.path.stem + '_atlas.tif')

    @property
    def metadata(self):
        return self.bsp / self.path.with_suffix('.imposter_metadata').name


@dataclass(frozen=True)
class Batch:
    directory: Path
    sources: tuple[Snapshot, ...]


def snapshots(cache, generated=None):
    """Use the capture manifest, or discover instance sources in an old cache."""
    cache = Path(cache).resolve()
    paths = generated if generated is not None else cache.rglob('*.oss')
    result, destinations = [], set()
    for path in sorted(set(map(Path, paths))):
        path = path.resolve()
        if not path.is_relative_to(cache) or len(path.relative_to(cache).parts) < 2:
            raise ValueError(f'Instance snapshot must be in a BSP cache directory: {path}')
        relative = path.relative_to(cache)
        # An interrupted conversion's staging files are never new input.
        if relative.parts[0].startswith(STAGING_PREFIX) and generated is None:
            continue
        with path.open(encoding='utf-8', errors='replace') as source:
            header = source.read(4096)
        if not re.search(r'^snapshot_type\s+instance\s*$', header, re.M):
            if generated is None:
                continue  # Object Imposter shares the cache root.
            raise ValueError(f'Not an instance snapshot: {path.name}')
        image = path.with_suffix('.tif')
        if not image.is_file() or not image.stat().st_size:
            raise ValueError(f'Instance snapshot is missing its image: {image}')
        if not image.resolve().is_relative_to(cache):
            raise ValueError(f'Instance image must stay inside the imposter cache: {image}')
        snapshot = Snapshot(path, cache / relative.parts[0], image.stat().st_size)
        if snapshot.metadata in destinations:
            raise ValueError(f'Duplicate instance snapshot name in {snapshot.bsp.name}: {path.stem}')
        destinations.add(snapshot.metadata)
        result.append(snapshot)
    return tuple(result)


def plan_batches(sources, workers, *, native_parallel=False):
    """Keep parallelism, amortize startup, and spread large captures across jobs."""
    if not sources:
        return ()
    size = min(32, math.ceil(len(sources) / max(1, workers)))
    by_bsp = {}
    for source in sources:
        by_bsp.setdefault(source.bsp, []).append(source)
    if native_parallel:
        # H2AMP's plural command launches a CPU-sized set of helper processes.
        # Give it a whole BSP and run BSPs sequentially, avoiding nested pools.
        return tuple(tuple(group) for group in by_bsp.values())
    batches = []
    for group in by_bsp.values():
        count = math.ceil(len(group) / size)
        buckets = [[] for _ in range(count)]
        weights = [(0, i) for i in range(count)]
        heapq.heapify(weights)
        for source in sorted(group, key=lambda item: (-item.weight, str(item.path))):
            weight, i = heapq.heappop(weights)
            buckets[i].append(source)
            heapq.heappush(weights, (weight + source.weight, i))
        batches.extend(tuple(bucket) for bucket in buckets)
    return tuple(sorted(batches, key=lambda batch: -sum(source.weight for source in batch)))


@contextmanager
def stage_batches(cache, sources, workers, *, native_parallel=False):
    """Tool's plural command processes a whole directory, so isolate exact inputs.

    Only read-only inputs are hard-linked. Native metadata/atlas outputs are new
    files; originals remain intact until every batch has finished successfully.
    """
    cache = Path(cache).resolve()
    with tempfile.TemporaryDirectory(prefix=STAGING_PREFIX, dir=cache) as temporary:
        root = Path(temporary)
        batches = []
        for i, group in enumerate(plan_batches(sources, workers, native_parallel=native_parallel)):
            directory = root / f'{i:04}'
            directory.mkdir()
            for source in group:
                for path in (source.path, source.image):
                    target = directory / path.name
                    try:
                        os.link(path, target)
                    except OSError:
                        shutil.copyfile(path, target)
            batches.append(Batch(directory, group))
        yield tuple(batches)


def validate_batch(batch):
    # Tool can return exit code zero after printing TASK FAILED. Fresh, complete
    # output files are required; old metadata can never mask a failed conversion.
    for source in batch.sources:
        for name in (source.metadata.name, source.atlas.name):
            output = batch.directory / name
            if not output.is_file() or not output.stat().st_size:
                raise RuntimeError(f'Tool did not generate {name} for {source.bsp.name}')
        with (batch.directory / source.metadata.name).open(encoding='utf-8', errors='replace') as stream:
            header = stream.read(4096)
        if not re.search(r'^is_object\s+0\s*$', header, re.M):
            raise RuntimeError(f'Tool produced invalid instance metadata: {source.metadata.name}')


def publish_batches(cache, batches):
    """Restore the native atlas layout and collect only this run's metadata."""
    cache = Path(cache).resolve()
    moves, expected = [], {}
    for batch in batches:
        validate_batch(batch)
        for source in batch.sources:
            expected.setdefault(source.bsp, set()).add(source.metadata)
            for target in (source.metadata, source.atlas):
                if not target.resolve().is_relative_to(cache):
                    raise ValueError(f'Imposter output must stay inside the cache: {target}')
                moves.append((batch.directory / target.name, target))
    # A fresh capture can have fewer instances than the previous one. Do not
    # feed obsolete root metadata back into build-instance-imposter.
    obsolete = [path for bsp, keep in expected.items()
                for path in bsp.glob('*.imposter_metadata') if path not in keep]
    for path in obsolete:
        if not path.resolve().is_relative_to(cache):
            raise ValueError(f'Imposter metadata must stay inside the cache: {path}')
    for source, target in moves:
        source.replace(target)
    for path in obsolete:
        path.unlink()
    return tuple(sorted(expected))
