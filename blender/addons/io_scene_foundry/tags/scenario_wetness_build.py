"""Isolate explicit Reach wet-mask builds and stage their verified outputs."""
from dataclasses import dataclass, replace
from pathlib import Path, PureWindowsPath
from shutil import rmtree

from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_save_history import current, read_bytes, revision, transaction
from .scenario_volumes import fingerprint, scenario_path
from . import scenario_wetness as tags


LIGHTMAP = '.scenario_lightmap'
BSP = '.scenario_structure_bsp'
LIGHTMAP_BSP = '.scenario_lightmap_bsp_data'
WETNESS = '.scenario_wetness_bsp_data'
BITMAP = '.bitmap'


@dataclass(frozen=True)
class Source:
    index: int
    row: int
    bsp: str
    lightmap: str
    wetness: str
    bitmap: str

    @property
    def scratch_name(self):
        return f'bsp_{self.index:03}'


@dataclass(frozen=True)
class Build:
    path: Path
    root: Path
    lightmap: str
    sources: tuple[Source, ...]
    checks: tuple[tuple[Path, str | None], ...]
    updates: tuple[tags.Update, ...] = ()


def assign(field, relative, group=None):
    field.set((group if group is not None else field.value[0], str(PureWindowsPath(relative).with_suffix(''))))


def content_revision(path):
    path = path.resolve()
    scope = current()
    if scope is not None and path in scope.reads:
        return revision(scope.reads[path])
    try:
        return fingerprint(path)
    except FileNotFoundError:
        return None


def check_inputs(build):
    for path, stamp in build.checks:
        if content_revision(path) != stamp:
            raise ValueError(f'{path.name} changed since wetness generation started. Rebuild Wetness again.')


def schedule(path, root, selection):
    root = Path(root).resolve()
    path = scenario_path(path, root)
    checks, used = {}, set()

    def available(relative):
        full = root / relative
        return full.parent == path.parent and full.resolve() == full and tags.key(relative) not in used

    def reserve(relative, stem, extension, *, reuse=True):
        if not (relative and reuse and available(relative)):
            folder = path.parent.relative_to(root)
            for i in range(1024):
                candidate = (folder / (f'{stem}_{i + 1}{extension}' if i else stem + extension)).as_posix()
                if available(candidate) and content_revision(root / candidate) is None:
                    relative = candidate
                    break
            else:
                raise ValueError('No unused wetness output path is available in the scenario folder.')
        used.add(tags.key(relative))
        checks[root / relative] = content_revision(root / relative)
        return relative

    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        scenario = document.tag.root()
        lightmap = tags.reference(document, scenario, 'new lightmaps', LIGHTMAP)
        if not lightmap:
            raise ValueError('Save a scenario lightmap before building its wetness masks.')
        lm, stamp = tags.bound_tag(document, lightmap)
        checks[path] = content_revision(path)
        checks[root / lightmap] = stamp
        new_lightmap = reserve(lightmap, f'{path.stem}_wetness_lightmap', LIGHTMAP)
        entries = tags.block(lm.root(), 'lightmap BSP references')
        by_index = {}
        wetness_users, bitmap_users, atlases = {}, {}, {}
        for i, row in enumerate(entries):
            wetness = tags.reference(document, row, 'wetness bsp reference', WETNESS)
            if wetness:
                name = tags.key(wetness)
                wetness_users[name] = wetness_users.get(name, 0) + 1
                if name not in atlases and tags.exists(root / wetness):
                    old_tag, old_stamp = tags.bound_tag(document, wetness)
                    checks[root / wetness] = old_stamp
                    atlas = tags.reference(document, old_tag.root(), 'wetness pervertrex texture reference', BITMAP)
                    atlases[name] = atlas
                    if atlas:
                        bitmap_users[tags.key(atlas)] = bitmap_users.get(tags.key(atlas), 0) + 1
            lightmap_bsp = tags.reference(document, row, 'lightmap bsp data reference', LIGHTMAP_BSP)
            if not lightmap_bsp or not tags.exists(root / lightmap_bsp):
                continue
            tag, stamp = tags.bound_tag(document, lightmap_bsp)
            index = tags.read_value(tag.root(), 'bsp reference index', -1)
            if index in by_index:
                raise ValueError('Two lightmap rows claim the same scenario BSP.')
            by_index[index] = (i, lightmap_bsp, stamp, wetness)
        bsp_paths = tuple(tags.reference(document, row, 'structure bsp', BSP) for row in tags.block(scenario, 'structure bsps'))
        selectors = tuple(tags.key(name.strip()) for name in selection.split(',') if name.strip())
        if not selectors:
            raise ValueError('Choose a BSP or All Lit BSPs.')
        indices = set()
        if selectors == ('all',):
            indices.update(index for index in by_index if 0 <= index < len(bsp_paths) and bsp_paths[index])
        else:
            for selector in selectors:
                matches = [i for i, bsp in enumerate(bsp_paths) if bsp and selector in
                           (tags.key(bsp), tags.key(Path(bsp).with_suffix('')), tags.key(Path(bsp).stem))]
                if len(matches) != 1:
                    raise ValueError(f'Choose a unique BSP for {selector}.')
                indices.update(matches)
        if not indices:
            raise ValueError('This scenario has no BSPs with saved lightmap data.')
        sources = []
        for index in sorted(indices):
            if index not in by_index:
                raise ValueError(f'{Path(bsp_paths[index]).stem} has no saved lightmap BSP data.')
            row, lighting, stamp, old_wetness = by_index[index]
            bsp = bsp_paths[index]
            structure, bsp_stamp = tags.bound_tag(document, bsp)
            checks[root / bsp] = bsp_stamp
            checks[root / lighting] = stamp
            info = (tags.reference(document, structure.root(), 'structure lighting info', '.scenario_structure_lighting_info')
                    if structure.root().field('structure lighting info') is not None else '')
            if info:
                checks[root / info] = content_revision(root / info)
            old_bitmap = atlases.get(tags.key(old_wetness), '')
            stem = f'{path.stem}_bsp_{index:03}_wetness'
            reuse = lightmap == new_lightmap and wetness_users.get(tags.key(old_wetness), 0) == 1
            wetness = reserve(old_wetness, stem, WETNESS, reuse=reuse)
            bitmap = reserve(old_bitmap, stem, BITMAP, reuse=reuse and bitmap_users.get(tags.key(old_bitmap), 0) == 1)
            sources.append(Source(index, row, bsp, lighting, wetness, bitmap))
        for row in tags.block(scenario, 'structure designs'):
            design = tags.reference(document, row, 'structure design', '.structure_design')
            if design:
                checks[root / design] = content_revision(root / design)
    return Build(path, root, new_lightmap, tuple(sources), tuple(checks.items()))


def compile_masks(build, relative, run, cancelled, reads):
    scratch = build.root / relative
    if scratch.parent != build.root or scratch.resolve() != scratch:
        raise ValueError('Invalid private wetness build directory.')
    with transaction(reads), read_only_tags(), ScenarioDocument(build.path, tags_root=build.root, game='reach',
                                                              must_exist=True) as document:
        check_inputs(build)
        if cancelled.is_set():
            raise RuntimeError('Wetness build cancelled.')
        scratch.mkdir(exist_ok=False)
        try:
            top = document.tag.root()
            original = tags.reference(document, top, 'new lightmaps', LIGHTMAP)
            temporary_lightmap = relative / ('lightmap' + LIGHTMAP)
            temporary_scenario = relative / build.path.name
            lightmap, _ = tags.bound_tag(document, original)
            scenario = document.api.TagFile.read_from_bytes(document.tag.write_to_bytes())
            assign(scenario.root().field('new lightmaps'), temporary_lightmap)
            scratch_rows = tags.block(scenario.root(), 'structure bsps')
            rows = tags.block(lightmap.root(), 'lightmap BSP references')
            for src in build.sources:
                structure = relative / (src.scratch_name + BSP)
                lighting = relative / (src.scratch_name + LIGHTMAP_BSP)
                assign(scratch_rows[src.index].field('structure bsp'), structure)
                assign(rows[src.row].field('lightmap bsp data reference'), lighting)
                rows[src.row].field('wetness bsp reference').set(None)
                (build.root / structure).write_bytes(read_bytes(build.root / src.bsp))
                (build.root / lighting).write_bytes(read_bytes(build.root / src.lightmap))
            scenario.write_atomic(build.root / temporary_scenario)
            lightmap.write_atomic(build.root / temporary_lightmap)
            for src in build.sources:
                run(src.scratch_name)
                mask = relative / (src.scratch_name + WETNESS)
                assign(rows[src.row].field('wetness bsp reference'), mask, 0x7765746e)
            if cancelled.is_set():
                raise RuntimeError('Wetness build cancelled.')
            lightmap.write_atomic(build.root / temporary_lightmap)
            target_lightmap, _ = tags.bound_tag(document, original)
            targets = tags.block(target_lightmap.root(), 'lightmap BSP references')
            output = {}
            with ScenarioDocument(temporary_scenario, tags_root=build.root, game='reach', must_exist=True) as cloned:
                for src in build.sources:
                    mask, _, _, _, bitmap = tags.read_bound(cloned, (relative / (src.scratch_name + BSP)).as_posix())
                    if Path(mask.data).parent != relative or Path(mask.bitmap).parent != relative:
                        raise ValueError('Reach Tool produced a wetness reference outside the private build directory.')
                    generated, _ = tags.bound_tag(cloned, mask.data)
                    assign(generated.root().field('wetness pervertrex texture reference'), src.bitmap)
                    assign(targets[src.row].field('wetness bsp reference'), src.wetness, 0x7765746e)
                    output[build.root / src.wetness] = generated.write_to_bytes()
                    output[build.root / src.bitmap] = bitmap.write_to_bytes()
            output[build.root / build.lightmap] = target_lightmap.write_to_bytes()
            check_inputs(build)
            expected = dict(build.checks)
            return replace(build, updates=tuple(tags.Update(path, data, expected[path]) for path, data in output.items()))
        finally:
            if scratch.resolve() == scratch:
                rmtree(scratch)


def stage(document, build, edits):
    if build is None:
        return tags.stage(document, edits)
    if document.system_path != build.path or document.tags_root != build.root or not build.updates:
        raise ValueError('The staged wetness build belongs to another scenario or project.')
    targets = {build.root / build.lightmap, *(build.root / name for src in build.sources for name in (src.wetness, src.bitmap))}
    if ({update.path for update in build.updates} != targets
            or any(path.parent != build.path.parent or path.resolve() != path for path in targets)):
        raise ValueError('A staged wetness output is outside this scenario folder.')
    check_inputs(build)
    assign(document.tag.root().field('new lightmaps'), build.lightmap)
    result = {update.path: update for update in build.updates}
    if edits:
        existing = current()
        reads = dict(existing.reads) if existing is not None else {}
        reads.update((item.path, item.data) for item in result.values())
        with transaction(reads):
            for update in tags.stage(document, edits):
                before = result.get(update.path)
                result[update.path] = replace(update, stamp=before.stamp) if before is not None else update
    return tuple(result.values())


def preview_reads(build, reads):
    if build is None:
        return reads
    assets = {update.path: update.data for update in build.updates}
    with transaction(reads), read_only_tags(), ScenarioDocument(build.path, tags_root=build.root, game='reach', must_exist=True) as doc:
        root = doc.tag.root()
        if tags.reference(doc, root, 'new lightmaps', LIGHTMAP) != build.lightmap:
            assign(root.field('new lightmaps'), build.lightmap)
            assets[build.path] = doc.tag.write_to_bytes()
    return {**reads, **assets}
