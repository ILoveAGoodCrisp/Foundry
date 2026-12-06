"""Reach scenario soft-ceiling overrides and soft-surface thresholds."""
from collections import defaultdict
from dataclasses import dataclass
import json
from math import isfinite
import struct

from .backend import TagDocument, read_only_tags
from .scenario import ScenarioDocument


KINDS = ('Acceleration', 'Soft Kill', 'Slip Surface')
FLAGS = ('Ignore Bipeds', 'Ignore Vehicles', 'Ignore Camera', 'Ignore Huge Vehicles')
SURFACES = (('class biped', 'Bipeds', .2), ('class dead biped', 'Dead Bipeds', .09),
            ('class crates + vehicles', 'Crates and Vehicles', .2), ('class debris', 'Debris', .04))


@dataclass(frozen=True)
class Ceiling:
    name: str
    kind: int
    flags: int


@dataclass(frozen=True)
class Settings:
    ceilings: tuple[Ceiling, ...]
    surfaces: tuple[float, ...] | None

    def encode(self):
        return json.dumps(([(row.name, row.kind, row.flags) for row in self.ceilings], self.surfaces))

    @classmethod
    def decode(cls, data):
        ceilings, surfaces = json.loads(data)
        return cls(tuple(Ceiling(*row) for row in ceilings), None if surfaces is None else tuple(surfaces))


class Outlines(dict):
    """Scenario boundary groups with the original source of each triangle."""

    def __init__(self, sources):
        self.sources = tuple(sources)
        grouped = defaultdict(list)
        for _, identity, triangles in self.sources:
            grouped[identity].extend(triangles)
        super().__init__((identity, tuple(triangles)) for identity, triangles in grouped.items())


def keys(ceilings):
    """The ordinal distinguishes duplicate authored name/type pairs."""
    counts = defaultdict(int)
    for row in ceilings:
        identity = row.name, row.kind
        yield *identity, counts[identity]
        counts[identity] += 1


def design_flags(kind):
    # Reach's scenario postprocess ignores vehicles for synthesized soft kills.
    return 2 if kind == 1 else 0


def surface_values(values, previous=None):
    if len(values) != len(SURFACES) or any(not isfinite(v) for v in values):
        raise ValueError('Invalid Reach soft-surface thresholds.')
    authored_limits = tuple(item[2] for item in SURFACES)
    limits = struct.unpack('<4f', struct.pack('<4f', *authored_limits))
    for index, (value, limit, (field, label, authored)) in enumerate(zip(values, limits, SURFACES)):
        if previous is not None and value == previous[index]:
            continue
        if not 0 <= value <= max(limit, authored):
            raise ValueError(f'{label}: enter a soft-surface threshold between 0 and {authored:g}.')
    return struct.unpack('<4f', struct.pack('<4f', *values))


def read(document):
    root = document.tag.root()
    ceilings = tuple(Ceiling(str(document.value(row, 'name') or ''),
                             document.required_field(row, 'type').options().current,
                             struct.unpack_from('<H', row.raw)[0])
                     for row in document.block(root, 'soft ceilings'))
    surfaces = document.block(root, 'soft surfaces')
    if len(surfaces) > 1:
        raise ValueError('The scenario has more than one soft-surface settings row.')
    return Settings(ceilings, tuple(document.value(surfaces[0], key) for key, _, _ in SURFACES) if len(surfaces) else None)


def catalog(path, root, *, design_updates=(), draft_surfaces=None):
    """Collect compiled outline triangles by the name/type the design provides."""
    from .scenario_structure_inspection import dependency_path
    from .structure_ceiling_edit import design_references

    generated = {update.path: update.data for update in design_updates}
    sources = []
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        settings = read(document)
        seen = set()
        for ref in design_references(document):
            file = dependency_path(document.tags_root, ref.RelativePathWithExtension)
            if file in seen or not file.is_file():
                continue
            seen.add(file)
            if draft_surfaces is not None and file in draft_surfaces:
                for surface in draft_surfaces[file]:
                    sources.append((file, (surface.name, surface.kind), surface.triangles))
                continue
            with TagDocument(file, tags_root=file.parent, game='reach', must_exist=True) as design:
                if (data := generated.get(file)) is not None:
                    design._tag = design.api.TagFile.read_from_bytes(data)
                physics = design.required_field(design.tag.root(), 'physics').as_struct()
                for item in design.block(physics, 'soft ceilings block'):
                    identity = (str(design.value(item, 'name') or ''), design.required_field(item, 'type').options().current)
                    triangles = tuple(tuple(tuple(design.value(tri, f'vertex{i}').to_array()) for i in range(3))
                                      for tri in design.block(item, 'soft ceiling triangles'))
                    sources.append((file, identity, triangles))
    return settings, Outlines(sources)


def stage(document, edit):
    if edit is None:
        return None
    if document.game != 'reach':
        raise ValueError('These boundary settings require a Reach scenario.')
    before, after = edit
    current = read(document)
    if current == after:
        return current
    if current != before:
        raise ValueError('Soft-boundary settings changed on disk. Reload Boundary Settings before saving.')
    before_keys, after_keys = tuple(keys(before.ceilings)), tuple(keys(after.ceilings))
    if (len(after.ceilings) > 128 or before_keys != after_keys[:len(before_keys)]
            or any(not 0 <= row.flags <= 0xffff for row in after.ceilings)):
        raise ValueError('Invalid soft-ceiling override. Keep the authored name, type and row order.')
    surfaces = after.surfaces
    if surfaces is not None and surfaces != before.surfaces:
        surfaces = surface_values(surfaces, before.surfaces)
    root = document.tag.root()
    rows = document.block(root, 'soft ceilings')
    for index, desired in enumerate(after.ceilings):
        old_flags = before.ceilings[index].flags if index < len(before.ceilings) else 0
        if (old_flags ^ desired.flags) & ~0xf:
            raise ValueError('Only named Reach soft-ceiling flags can be edited.')
        if index >= len(rows):
            if not desired.name or not 0 <= desired.kind < len(KINDS):
                raise ValueError('New soft-ceiling overrides require a named design boundary.')
            row = rows[rows.add()]
            document.required_field(row, 'name').set(desired.name)
            document.required_field(row, 'type').set(desired.kind)
        else:
            row = rows[index]
        if old_flags != desired.flags:
            field = document.required_field(row, 'flags')
            for bit, name in enumerate(FLAGS):
                if (old_flags ^ desired.flags) & (1 << bit):
                    field.set_flag(name.casefold(), bool(desired.flags & (1 << bit)))
    if surfaces != before.surfaces:
        block = document.block(root, 'soft surfaces')
        if surfaces is None:
            block.clear()
        else:
            row = block[0] if len(block) else block[block.add()]
            for index, ((field, _, _), threshold) in enumerate(zip(SURFACES, surfaces)):
                if before.surfaces is None or before.surfaces[index] != threshold:
                    document.required_field(row, field).set(threshold)
    return read(document)
