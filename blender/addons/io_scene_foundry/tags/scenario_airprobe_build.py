"""Stage Reach Tool's airprobe samples alongside the existing surface lightmap."""
from concurrent.futures import CancelledError
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from shutil import rmtree

from . import scenario_airprobes as probes, scenario_wetness as tags
from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_resources import _fingerprint
from .scenario_save_history import disk_revision, revision, transaction
from .scenario_wetness_build import LIGHTMAP, LIGHTMAP_BSP, assign, content_revision


@dataclass(frozen=True)
class BakedProbe:
    name: str
    position: tuple[float, float, float]
    bsp_mask: int
    analytical_light: int
    coefficients: tuple[int, ...]


@dataclass(frozen=True)
class Samples:
    row: int
    source: str
    destination: str
    updates: tuple[tuple[int, tuple[int, ...]], ...]
    baked: tuple[BakedProbe, ...] | None = None


@dataclass(frozen=True)
class Build:
    points: tuple[probes.Point, ...]
    lightmap: str
    destination: str
    checks: tuple[tuple[Path, str | None], ...]
    samples: tuple[Samples, ...]
    unmatched: tuple[str, ...]
    lighting_revision: str = ''
    zone: tuple[str, int] | None = None
    unlit: tuple[int, ...] = ()

    @property
    def automatic(self):
        return any(sample.baked is not None for sample in self.samples)

    @property
    def count(self):
        return sum(len(sample.baked if sample.baked is not None else sample.updates) for sample in self.samples)


def verify(plan):
    for path, stamp in plan.checks:
        if content_revision(path) != stamp:
            raise ValueError(f'{path.name} changed during the airprobe build. Run the build again.')


def baked_rows(tag):
    return tags.block(tag.root(), 'airprobes')


def apply_samples(data, sample):
    fields = baked_rows(data)
    if sample.baked is None:
        updates = sample.updates
    else:
        fields.clear()
        for probe in sample.baked:
            entry = fields[fields.add()]
            position = entry.field('airprobe position')
            position.set(type(position.value)(*probe.position))
            if probe.name:
                entry.field('airprobe name').set(probe.name)
            entry.field('manual bsp flags').set(probe.bsp_mask)
            entry.field('analytical light index').set(probe.analytical_light)
        updates = ((i, probe.coefficients) for i, probe in enumerate(sample.baked))
    for index, values in updates:
        for part, value in zip(fields[index].field('vmf terms').as_array(), values, strict=True):
            part.field('dual vmf coefficient').set(value)


def terms(row):
    return tuple(part.field('dual vmf coefficient').value for part in row.field('vmf terms').as_array())


def identity(row):
    raw = row.raw
    return row.field('airprobe name').value or '', raw[:12] + raw[16:20] + raw[52:]


def read_baked(tag):
    return tuple(BakedProbe(row.field('airprobe name').value or '',
                            tuple(row.field('airprobe position').value.to_array()),
                            row.field('manual bsp flags').value,
                            row.field('analytical light index').value, terms(row)) for row in baked_rows(tag))


def lighting_revision(document):
    top = document.tag.root()
    fields = ('structure bsps', 'structure designs', 'structure seams', 'skies', 'scenery', 'scenery palette',
              'machines', 'machine palette', 'controls', 'control palette', 'crates', 'crate palette',
              'light fixtures', 'light fixture palette', 'light volumes', 'light volumes palette',
              'decals', 'decal palette', 'decorators')
    return sha256(b''.join(_fingerprint(top.field(name)) for name in fields)).hexdigest()


def reserve(root, folder, checks, source, stem, extension):
    base = folder / (stem + extension)
    for number in range(1024):
        target = base if not number else base.with_stem(f'{stem}_{number + 1}')
        full = root / target
        if full.resolve() != full:
            continue
        stamp = content_revision(full)
        if stamp is None or target.as_posix().casefold() == source.casefold():
            checks[full] = stamp
            return target.as_posix()
    raise ValueError('No unused airprobe lightmap output path is available.')


def override_checks(doc, points, checks):
    for name in {point.lighting for point in points if point.lighting}:
        ref = doc.tags_root.joinpath(*probes.lighting_path(name).parts).resolve()
        if content_revision(ref) is None:
            raise ValueError(f'Missing airprobe lighting tag {name}.')
        asset, stamp = tags.bound_tag(doc, name)
        if asset.group_tag != 'nclt':
            raise ValueError(f'{name} is not a Reach cinematic lighting tag.')
        checks[ref] = stamp


def compile_samples(path, root, edit, relative, run, cancelled, reads, progress):
    scratch = root / relative
    if scratch.parent != root or scratch.resolve() != scratch:
        raise ValueError('Invalid private airprobe build directory.')

    def check_cancel():
        if cancelled.is_set():
            raise CancelledError('Manual airprobe lighting cancelled.')

    with transaction(reads), read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        check_cancel()
        top = doc.tag.root()
        points = probes.stage(doc, edit) if edit is not None else probes.read(doc)
        lightmap = tags.reference(doc, top, 'new lightmaps', LIGHTMAP)
        if not lightmap:
            raise ValueError('Build the scenario lightmap before applying manual airprobe lighting.')
        names = {point.name for point in points if point.lighting}
        if not names:
            raise ValueError('Assign a manual lighting tag to an airprobe first.')
        checks = {path: content_revision(path)}
        override_checks(doc, points, checks)
        lm, stamp = tags.bound_tag(doc, lightmap)
        checks[(root / lightmap).resolve()] = stamp
        bindings = tags.block(lm.root(), 'lightmap BSP references')
        if not len(bindings):
            raise ValueError('The scenario lightmap has no baked airprobe data.')
        found = set()
        original = {}
        temporary = relative / path.name
        scratch_lm = relative / ('lightmap' + LIGHTMAP)
        scratch.mkdir(exist_ok=False)
        try:
            for i, binding in enumerate(bindings):
                check_cancel()
                source = tags.reference(doc, binding, 'lightmap bsp data reference', LIGHTMAP_BSP)
                field = binding.field('lightmap bsp data reference')
                field_group = field.value[0] if source else None
                field.set(None)
                binding.field('wetness bsp reference').set(None)
                if not source:
                    continue
                data, stamp = tags.bound_tag(doc, source)
                rows = baked_rows(data)
                keys = tuple(identity(row) for row in rows)
                matches = {key[0] for key in keys} & names
                if not matches:
                    continue
                found.update(matches)
                checks[(root / source).resolve()] = stamp
                before = tuple(terms(row) for row in rows)
                clone = relative / (f'bsp_{i:03}' + LIGHTMAP_BSP)
                assign(field, clone, field_group)
                data.write_atomic(root / clone)
                original[i] = (source, clone, keys, before)
            if not found:
                raise ValueError('No baked sample matches the manual airprobe names. Build the scenario lighting first.')
            assign(top.field('new lightmaps'), scratch_lm)
            doc.tag.write_atomic(root / temporary)
            lm.write_atomic(root / scratch_lm)
            progress('Applying manual lighting with Reach Tool…')
            run()
            check_cancel()
            progress('Verifying baked airprobe samples…')
            folder = path.parent.relative_to(root)

            samples = []
            for i, (source, clone, keys, before) in original.items():
                check_cancel()
                data, _ = tags.bound_tag(doc, clone.as_posix())
                rows = baked_rows(data)
                if tuple(identity(row) for row in rows) != keys:
                    raise ValueError('Reach Tool changed the baked airprobe layout. The build was discarded.')
                changes = []
                for index, (key, old, row) in enumerate(zip(keys, before, rows, strict=True)):
                    new = terms(row)
                    if old == new:
                        continue
                    if key[0] not in names:
                        raise ValueError('Reach Tool changed an unrelated airprobe. The build was discarded.')
                    changes.append((index, new))
                if changes:
                    output = reserve(root, folder, checks, source, f'{path.stem}_bsp_{i:03}_airprobes', LIGHTMAP_BSP)
                    samples.append(Samples(i, source, output, tuple(changes)))
            destination = (reserve(root, folder, checks, lightmap, f'{path.stem}_airprobe_lightmap', LIGHTMAP)
                           if samples else lightmap)
            result = Build(points, lightmap, destination, tuple(checks.items()), tuple(samples), tuple(sorted(names - found)))
            verify(result)
            return result
        finally:
            if scratch.resolve() == scratch:
                rmtree(scratch)


def stage(document, plan, *, lightmap_update=None):
    if plan is None or not plan.samples:
        return ()
    verify(plan)
    if plan.zone is not None:
        from . import scenario_zone_sets
        name, mask = plan.zone
        matches = [row.bsps for row in scenario_zone_sets.catalog(document).sets if row.name == name]
        if matches != [mask]:
            raise ValueError(f'{name}: the BSP membership changed. Bake the zone set again.')
    scenario = document.tag.root()
    expected_lightmap = (lightmap_update.path.relative_to(document.tags_root).as_posix()
                         if lightmap_update is not None else plan.lightmap)
    if probes.read(document) != plan.points or tags.reference(document, scenario, 'new lightmaps', LIGHTMAP) != expected_lightmap:
        raise ValueError('Airprobe definitions or lightmap bindings changed. Run the build again.')
    if lightmap_update is None:
        lm, _ = tags.bound_tag(document, plan.lightmap)
    else:
        # Wetness changes the parent binding independently. Preserve those
        # links while applying the baked airprobe changes to its BSP rows.
        lm = document.api.TagFile.read_from_bytes(lightmap_update.data)
    rows = tags.block(lm.root(), 'lightmap BSP references')
    outputs = []
    checks = dict(plan.checks)

    def output(relative, tag, extension):
        path = document.tags_root / relative
        if (path.parent != document.system_path.parent or path.resolve() != path or path.suffix != extension
                or path not in checks):
            raise ValueError('A staged airprobe output is outside the scenario folder.')
        outputs.append(tags.Update(path, tag.write_to_bytes(), checks[path]))

    for sample in plan.samples:
        row = rows[sample.row]
        if tags.reference(document, row, 'lightmap bsp data reference', LIGHTMAP_BSP) != sample.source:
            raise ValueError('A baked BSP binding changed. Run the build again.')
        data, _ = tags.bound_tag(document, sample.source)
        apply_samples(data, sample)
        output(sample.destination, data, LIGHTMAP_BSP)
        assign(row.field('lightmap bsp data reference'), sample.destination)
    if plan.destination != expected_lightmap:
        assign(scenario.field('new lightmaps'), plan.destination)
    if (lightmap_update is not None or plan.destination != plan.lightmap
            or any(sample.destination != sample.source for sample in plan.samples)):
        output(plan.destination, lm, LIGHTMAP)
    return tuple(outputs)


def restoring(reads, root):
    return any(path.suffix == LIGHTMAP_BSP and path.is_relative_to(root)
               and '_airprobes' in path.stem and disk_revision(path) != revision(data)
               for path, data in reads.items())
