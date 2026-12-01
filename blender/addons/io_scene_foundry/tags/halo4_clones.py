"""Recover Halo 4's permutation-wide material substitutions from compiled parts."""
from collections import defaultdict
from dataclasses import dataclass


@dataclass(frozen=True)
class CloneMaterials:
    source: str
    destination: str
    overrides: tuple[tuple[str, str], ...]
    problems: tuple[str, ...]


def _part_materials(parts):
    by_range = {}
    for start, count, material in parts:
        interval = start, count
        if interval in by_range and by_range[interval] != material:
            raise ValueError('multiple materials assigned to the same part range')
        by_range[interval] = material
    return by_range


def collect_clone_materials(regions, mesh_parts, selected=()):
    """Match mesh sections by offset within the same region, then parts by range.

    `mesh_parts` is indexed by compiled mesh index. Each part is an index
    start, index count and normalized material tag path, or None if unbound.
    """
    targets = defaultdict(lambda: defaultdict(set))
    problems = defaultdict(list)
    for region in regions:
        permutations = {perm.name: perm for perm in region.permutations}
        for clone in region.permutations:
            if clone.mesh_index < 0 or not clone.mesh_count or not clone.clone_name:
                continue
            base = permutations.get(clone.clone_name)
            if selected and ((region.name, clone.name) not in selected
                             or (region.name, clone.clone_name) not in selected):
                continue
            key = clone.clone_name, clone.name
            assignments = targets[key]
            if (base is None or base.mesh_index < 0 or base.mesh_count != clone.mesh_count
                    or max(base.mesh_index, clone.mesh_index) + clone.mesh_count > len(mesh_parts)):
                problems[key].append(f'{region.name} has no matching base mesh sections')
                continue
            for offset in range(clone.mesh_count):
                try:
                    source = _part_materials(mesh_parts[base.mesh_index + offset])
                    destination = _part_materials(mesh_parts[clone.mesh_index + offset])
                except ValueError as exc:
                    problems[key].append(f'{region.name}, section {offset + 1}: {exc}')
                    continue
                if source.keys() != destination.keys():
                    problems[key].append(f'{region.name}, section {offset + 1} has different part ranges')
                    continue
                for interval, original in source.items():
                    replacement = destination[interval]
                    if original is not None:
                        # Identity assignments matter. Tool applies a single
                        # replacement everywhere this material occurs.
                        assignments[original].add(replacement)
                    if original != replacement and (original is None or replacement is None):
                        problems[key].append(f'{region.name}, section {offset + 1} has an unbound material change')
    result = []
    for (source, destination), assignments in targets.items():
        key = source, destination
        overrides = []
        for material, replacements in assignments.items():
            if None in replacements:
                continue
            if len(replacements) > 1:
                problems[key].append(f'{material} has conflicting replacements: {", ".join(sorted(replacements))}')
            elif material not in replacements:
                overrides.append((material, next(iter(replacements))))
        result.append(CloneMaterials(source, destination, tuple(overrides), tuple(dict.fromkeys(problems[key]))))
    return result
