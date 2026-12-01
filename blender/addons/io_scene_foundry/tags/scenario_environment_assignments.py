"""Detached, all-or-nothing environment assignment plans."""
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

from . import scenario_clusters as clusters
from . import scenario_environment as environment
from . import scenario_cluster_reconcile as reconcile
from . import scenario_environment_references as references


@dataclass(frozen=True)
class Batch:
    records: dict
    assignments: int
    reconciled: int
    signatures: dict
    references: dict | None = None
    removed: tuple | None = None


def preset_index(model, palette, key):
    if palette not in environment.PALETTES:
        raise ValueError('Choose an environment category')
    index = next((i for i, row in enumerate(model['palettes'][palette]) if row['key'] == key), None)
    if index is None:
        raise ValueError('The environment preset changed; open the action again')
    return index


def uses(model, palette, key):
    """Authored references, plus acoustic clusters inheriting a BSP default."""
    index = preset_index(model, palette, key)
    field = next(f for f, (_, p) in clusters.ASSIGNMENTS.items() if p == palette)
    result = []
    for bsp, record in model['clusters'].items():
        inherited = palette == 'acoustics palette' and record['default'] == index
        if inherited:
            result.append((bsp, -1, clusters.DEFAULT_ACOUSTICS, False))
        for i, value in enumerate(record['fields'][field]):
            if value == index or inherited and value == -1:
                result.append((bsp, i, field, value == -1))
    return tuple(result)


def plan(model, targets, geometry, palette, preset, *, replace=False,
         replacement='', as_default=False, include_defaults=True, reconcile_stale=False, include_local=False):
    """Validate every target before returning a candidate for Blender's undo state.

    targets maps BSP names to explicit compiled cluster indices, or None for
    every cluster in that BSP. No tag or Blender state is mutated here.
    """
    environment.validate(model)
    selected = preset_index(model, palette, preset)
    value = preset_index(model, palette, replacement) if replace and replacement else -1 if replace else selected
    field = next(f for f, (_, p) in clusters.ASSIGNMENTS.items() if p == palette)
    if as_default and (replace or palette != 'acoustics palette'):
        raise ValueError('Only acoustics can be assigned as a BSP default')
    if not targets:
        raise ValueError('This scope contains no BSPs')
    records = {}
    assignments = reconciled_count = 0
    for bsp, selected_clusters in targets.items():
        if bsp not in model['clusters'] or bsp not in geometry:
            raise ValueError(f'No unique cluster data for {Path(bsp).stem}')
        previous = model['clusters'][bsp]
        compiled = geometry[bsp]
        if previous['stamp'] and previous['stamp'] != compiled['stamp']:
            raise ValueError(f'{Path(bsp).stem} changed since these edits; reload its cluster data')
        count = len(compiled['centroids'])
        stale = (previous['checksum'] != compiled['checksum'] or len(previous['centroids']) != count
                 or any(len(values) != count for values in previous['fields'].values()))
        if stale:
            if not reconcile_stale:
                raise ValueError(f'{Path(bsp).stem} has outdated cluster metadata. Enable Reconcile Outdated Records.')
            try:
                record, _ = reconcile.reconcile(previous, compiled)
            except ValueError as exc:
                raise ValueError(f'{Path(bsp).stem}: {exc}') from exc
            reconciled_count += 1
        else:
            record = deepcopy(previous)
        indices = tuple(range(count)) if selected_clusters is None else tuple(selected_clusters)
        if len(set(indices)) != len(indices) or any(type(i) is not int or not 0 <= i < count for i in indices):
            raise ValueError('The selected cluster is no longer available')
        if not as_default:
            for i in indices:
                old = record['fields'][field][i]
                if (not replace or old == selected) and old != value:
                    record['fields'][field][i] = value
                    assignments += 1
        # A cluster-only replacement does not silently change the whole BSP.
        if as_default or replace and palette == 'acoustics palette' and include_defaults and selected_clusters is None:
            if (not replace or record['default'] == selected) and record['default'] != value:
                record['default'] = value
                assignments += 1
        if environment.authored_record(record) != environment.authored_record(previous):
            record['stamp'] = compiled['stamp']
            records[bsp] = record
    local = None
    if include_local and replace and 'references' in model:
        local = deepcopy(model['references'])
        for block, i, field in references.uses(model, palette, selected):
            if local[block][i][field] != value:
                local[block][i][field] = value
                assignments += 1
        if local == model['references']:
            local = None
    candidate = dict(model, clusters={**model['clusters'], **records})
    if local is not None: candidate['references'] = local
    environment.validate(candidate)
    return Batch(records, assignments, reconciled_count, {}, local)


def prepare(root, model, targets, palette, preset, **options):
    """Worker entry: inspect compiled metadata without decoding render meshes."""
    geometry, signatures = {}, {}
    for bsp in targets:
        geometry[bsp] = reconcile.compiled(root, bsp)
        stat = (Path(root) / bsp).stat()
        signatures[bsp] = (stat.st_size, stat.st_mtime_ns)
    result = plan(model, targets, geometry, palette, preset, **options)
    for bsp in targets:
        if clusters.fingerprint(Path(root) / bsp) != geometry[bsp]['stamp']:
            raise ValueError('A compiled BSP changed during validation; retry the action')
    return Batch(result.records, result.assignments, result.reconciled, signatures, result.references)
