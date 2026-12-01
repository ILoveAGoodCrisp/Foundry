"""Bake and verify lightmaps for a privately recompiled Reach scenario."""
from concurrent.futures import CancelledError
from dataclasses import dataclass
from pathlib import PureWindowsPath

from . import lightmap_farm
from ..tags import scenario_wetness as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument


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


def saved_scope(path, tags_root):
    """An existing map defines which BSPs receive baked lighting."""
    with read_only_tags(), ScenarioDocument(path, tags_root=tags_root, game='reach', must_exist=True) as document:
        top = document.tag.root()
        sources = tags.block(top, 'structure bsps')
        lightmap = tags.reference(document, top, 'new lightmaps', '.scenario_lightmap')
        if not lightmap:
            return tuple(i for i, row in enumerate(sources) if document.reference(row, 'structure bsp'))
        indices = []
        for row in tags.block(tags.open_root(document, lightmap), 'lightmap BSP references'):
            ref = tags.reference(document, row, 'lightmap bsp data reference', '.scenario_lightmap_bsp_data')
            if not ref:
                continue
            index = tags.read_value(tags.open_root(document, ref), 'bsp reference index', -1)
            if not 0 <= index < len(sources) or index in indices:
                raise ValueError('The saved lightmap has an invalid or duplicate BSP binding.')
            indices.append(index)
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


def bake(working, path, baseline, tags_root, run, cancelled, progress, *, quality='direct_only'):
    target = str(path.relative_to(tags_root).with_suffix(''))
    indices = saved_scope(baseline, tags_root)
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
            progress(f'{label} for {name}…')
            if isinstance(step, str):
                run(working, lightmap_farm.worker(blob, step, 0, 1))
                run(working, lightmap_farm.merge(blob, step, 1))
            else:
                run(working, step)
    if cancelled.is_set():
        raise CancelledError('Rebuilt lightmap bake cancelled.')
    return inspect(path, tags_root, indices)
