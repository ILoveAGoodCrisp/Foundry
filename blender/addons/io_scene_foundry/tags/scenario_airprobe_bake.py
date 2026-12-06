"""Isolate a Reach lighting farm and keep its generated airprobe tables."""
from concurrent.futures import CancelledError
from dataclasses import replace
from pathlib import Path
from shutil import rmtree

from . import scenario_airprobe_build as builds, scenario_airprobes as probes, scenario_wetness as tags
from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_resources import _references
from .scenario_save_history import read_bytes, revision, transaction
from .scenario_wetness_build import BSP, LIGHTMAP, LIGHTMAP_BSP, assign, content_revision


def bsp_name(index):
    return f'bsp_{index:03}'


def bindings(document, lightmap, *, allow_unwritten=False):
    lm, stamp = tags.bound_tag(document, lightmap)
    result = {}
    for row, binding in enumerate(tags.block(lm.root(), 'lightmap BSP references')):
        name = tags.reference(document, binding, 'lightmap bsp data reference', LIGHTMAP_BSP)
        if not name or (allow_unwritten and not tags.exists(document.tags_root / name)):
            continue
        bsp, bsp_stamp = tags.bound_tag(document, name)
        index = bsp.root().field('bsp reference index').value
        if index in result:
            raise ValueError(f'More than one lightmap row is bound to BSP {index}.')
        result[index] = (row, name, bsp_stamp)
    return result, stamp


def bake(path, root, edit, selected, relative, run, cancelled, reads, progress, *, zone=None):
    scratch = root / relative
    if scratch.parent != root or scratch.resolve() != scratch:
        raise ValueError('Invalid private airprobe bake directory.')

    def check_cancel():
        if cancelled.is_set():
            raise CancelledError('Airprobe bake cancelled.')

    with transaction(reads), read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        check_cancel()
        top = doc.tag.root()
        points = probes.stage(doc, edit) if edit is not None else probes.read(doc)
        lightmap = tags.reference(doc, top, 'new lightmaps', LIGHTMAP)
        if not lightmap:
            raise ValueError('Build the scenario surface lightmap before baking airprobes.')
        previous, stamp = bindings(doc, lightmap)
        unlit = ()
        if zone is None:
            indices = sorted(previous) if selected is None else [selected]
            if not indices or any(index not in previous for index in indices):
                raise ValueError('Choose a BSP with saved surface lightmap data.')
        else:
            name, mask = zone
            members = tuple(i for i in range(mask.bit_length()) if mask & (1 << i))
            indices = [i for i in members if i in previous]
            unlit = tuple(i for i in members if i not in previous)
            if not indices:
                raise ValueError(f'{name} has no BSPs with saved surface lighting.')
            if unlit:
                progress(f'{name} · Skipping {len(unlit)} BSP(s) without saved surface lighting.')
        checks = {path: content_revision(path), (root / lightmap).resolve(): stamp}
        builds.override_checks(doc, points, checks)
        lighting_revision = builds.lighting_revision(doc)
        split_lighting = {'scenario_scenery_resource', 'scenario_devices_resource', 'scenario_decals_resource',
                          'scenario_decorators_resource'}
        for tag_ref, _ in _references(doc):
            if tag_ref.Extension in split_lighting:
                asset = (root / tag_ref.RelativePathWithExtension).resolve()
                checks[asset] = content_revision(asset)
        scratch.mkdir(exist_ok=False)
        try:
            checksums = {}
            # Faux may load and synchronize multiple BSPs even for a selected
            # BSP bake. Give every possible structure output a private path.
            for index, entry in enumerate(tags.block(top, 'structure bsps')):
                check_cancel()
                source = tags.reference(doc, entry, 'structure bsp', BSP)
                if not source:
                    continue
                asset = (root / source).resolve()
                raw = read_bytes(asset)
                checks[asset] = revision(raw)
                tag = doc.api.TagFile.read_from_bytes(raw)
                tag_root = tag.root()
                checksums[index] = tag_root.field('import info checksum').value
                lighting_info = tag_root.field('structure lighting info')
                if lighting_info is not None:
                    name = tags.reference(doc, tag_root, 'structure lighting info', '.scenario_structure_lighting_info')
                    if name:
                        info = (root / name).resolve()
                        checks[info] = content_revision(info)
                clone = relative / (bsp_name(index) + BSP)
                assign(entry.field('structure bsp'), clone)
                (root / clone).write_bytes(raw)
            if any(index not in checksums for index in indices):
                raise ValueError('A requested lightmap BSP has no source structure.')
            for entry in tags.block(top, 'structure designs'):
                name = tags.reference(doc, entry, 'structure design', '.structure_design')
                if name:
                    asset = (root / name).resolve()
                    checks[asset] = content_revision(asset)
            top.field('new lightmaps').set(None)
            private_scenario = scratch / path.name
            doc.tag.write_atomic(private_scenario)
            tables = {}
            overrides = any(point.lighting for point in points)
            for index in indices:
                check_cancel()
                run(index, overrides)
                check_cancel()
                tables[index] = generated_table(doc, private_scenario, relative, index)
            progress('Verifying baked airprobe tables…')
            result = collect(doc, points, lightmap, checks, checksums, previous, tables,
                             selected is None and zone is None, lighting_revision, check_cancel)
            return replace(result, zone=zone, unlit=unlit)
        finally:
            if scratch.resolve() == scratch:
                rmtree(scratch)


def generated_table(doc, scenario, relative, index):
    root = doc.tags_root
    with ScenarioDocument(scenario, tags_root=root, game='reach', must_exist=True) as generated:
        output = tags.reference(generated, generated.tag.root(), 'new lightmaps', LIGHTMAP)
        if not output or Path(output).parent != relative or (root / output).resolve() != root / output:
            raise ValueError('Reach Tool did not produce a private scenario lightmap.')
        produced, _ = bindings(generated, output, allow_unwritten=True)
        if index not in produced:
            raise ValueError(f'Reach Tool did not produce lightmap BSP {index}.')
        _, name, _ = produced[index]
        if Path(name).parent != relative or (root / name).resolve() != root / name:
            raise ValueError('Reach Tool produced a BSP binding outside the private bake directory.')
        tag, _ = tags.bound_tag(generated, name)
        return builds.read_baked(tag), tag.root().field('structure BSP import checksum').value


def collect(doc, points, lightmap, checks, checksums, previous, tables, all_bsps, lighting_revision, check_cancel):
    root, path = doc.tags_root, doc.system_path
    folder = path.parent.relative_to(root)
    authored = {(point.name, point.position) for point in points}
    captured = set()
    samples = []
    for index, (table, compiled_checksum) in tables.items():
        check_cancel()
        row, source, stamp = previous[index]
        old, _ = tags.bound_tag(doc, source)
        checksum = 'structure BSP import checksum'
        if compiled_checksum != checksums[index] or old.root().field(checksum).value != checksums[index]:
            raise ValueError(f'BSP {index} does not match its saved surface lighting. Rebuild its surface lightmap first.')
        keys = {(probe.name, probe.position) for probe in table}
        if not keys <= authored:
            raise ValueError(f'BSP {index} contains baked probes absent from this Blender draft.')
        captured.update(keys)
        if table != builds.read_baked(old):
            checks[(root / source).resolve()] = stamp
            local = builds.reserve(root, folder, checks, source, f'{path.stem}_bsp_{row:03}_airprobes', LIGHTMAP_BSP)
            samples.append(builds.Samples(row, source, local, (), table))
    destination = (builds.reserve(root, folder, checks, lightmap, f'{path.stem}_airprobe_lightmap', LIGHTMAP)
                   if samples else lightmap)
    unmatched = {name for name, _ in authored - captured} if all_bsps else set()
    result = builds.Build(points, lightmap, destination, tuple(checks.items()), tuple(samples),
                          tuple(sorted(unmatched)), lighting_revision)
    builds.verify(result)
    return result
