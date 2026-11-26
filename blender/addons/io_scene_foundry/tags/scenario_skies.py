"""Reach scenario-owned sky slots and the default sky of each structure BSP."""
from dataclasses import asdict, dataclass, replace
import json
from math import isfinite
from pathlib import PureWindowsPath
import struct

from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_players import path as validate_path
from .scenario_save_history import read_bytes, revision
from .scenario_structure_inspection import dependency_path


SKIES = 'skies'
BSPS = 'structure bsps'
LIMIT = 32
DEFAULT = 'default sky'
CLOUD = ('cloud scale', 'cloud speed', 'cloud direction')
PARAMETERS = struct.Struct('<3f')
TAGS = (('sky', 'scenery', 'scen'), ('cloud texture', 'bitmap', 'bitm'))
PVS = 'zone set pvs'
BSP_PVS = 'structure bsp pvs'
SKY_INDICES = ('attached sky indices', 'visible sky indices')
SKY_MASK = 'mutiple skies visible bitvector'  # Spelling in the Reach definition.


@dataclass(frozen=True)
class Sky:
    scenery: str
    texture: str = ''
    scale: float = 0.
    speed: float = 0.
    direction: float = 0.
    name: int = -1
    active_bsps: int = 0

    @property
    def parameters(self):
        return self.scale, self.speed, self.direction


@dataclass(frozen=True)
class Bsp:
    path: str
    default: int


@dataclass(frozen=True)
class Catalog:
    skies: tuple[Sky, ...]
    bsps: tuple[Bsp, ...]


@dataclass(frozen=True)
class Edit:
    before: Catalog
    after: Catalog


def encode(catalog):
    return json.dumps(asdict(catalog), separators=(',', ':'))


def decode(text):
    raw = json.loads(text)
    return Catalog(tuple(Sky(**row) for row in raw['skies']), tuple(Bsp(**row) for row in raw['bsps']))


def reference(document, row, name):
    tag = document.reference(row, name)
    return tag.RelativePathWithExtension.replace('\\', '/').casefold() if tag else ''


def read(document):
    root = document.tag.root()
    skies = tuple(Sky(*(reference(document, row, name) for name, _, _ in TAGS),
                     *(document.value(row, name) for name in (*CLOUD, 'name', 'active on bsps')))
                  for row in document.block(root, SKIES))
    bsps = tuple(Bsp(reference(document, row, 'structure bsp'), document.value(row, DEFAULT))
                 for row in document.block(root, BSPS))
    return Catalog(skies, bsps)


def catalog(path, root):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        return read(document)


def checked_reference(document, value, slot):
    _, extension, group = TAGS[slot]
    relative = reference_path(value, extension)
    tag = document.api.TagFile.read_from_bytes(read_bytes(document.tags_root / relative))
    if tag.group_tag != group:
        raise ValueError(f'Choose a valid .{extension} tag.')
    return relative


def reference_path(value, extension):
    return PureWindowsPath(validate_path(value, extension)).as_posix()


def references_changed(before, after):
    return (tuple((row.scenery, row.texture) for row in before.skies) !=
            tuple((row.scenery, row.texture) for row in after.skies))


def resolve_bsp_default(index, default, count):
    """Reach distinguishes unassigned (-1) from an inherited BSP default."""
    if index == -1 or 0 <= index < count:
        return index
    return default


def validate(edit):
    old, wanted = edit.before, edit.after
    if len(wanted.skies) > LIMIT:
        raise ValueError(f'Reach supports up to {LIMIT} sky slots.')
    if tuple(b.path for b in old.bsps) != tuple(b.path for b in wanted.bsps):
        raise ValueError('The scenario BSP list changed. Reload BSP & Cluster Data.')
    result = []
    for index, row in enumerate(wanted.skies):
        previous = old.skies[index] if index < len(old.skies) else Sky('')
        if row == previous and index < len(old.skies):
            result.append(row)
            continue
        if (row.name, row.active_bsps) != (previous.name, previous.active_bsps):
            raise ValueError('The sky slot metadata changed. Reload BSP & Cluster Data.')
        if not row.scenery:
            raise ValueError('Choose a scenery tag for each new or replaced sky.')
        try:
            cloud = PARAMETERS.unpack(PARAMETERS.pack(*row.parameters))
        except (OverflowError, struct.error) as exc:
            raise ValueError('Enter finite cloud settings.') from exc
        if not all(map(isfinite, cloud)):
            raise ValueError('Enter finite cloud settings.')
        scenery = row.scenery if row.scenery == previous.scenery else reference_path(row.scenery, 'scenery')
        texture = row.texture
        if texture and texture != previous.texture:
            texture = reference_path(texture, 'bitmap')
        result.append(replace(row, scenery=scenery, texture=texture, scale=cloud[0], speed=cloud[1],
                              direction=cloud[2]))
    for before, after in zip(old.bsps, wanted.bsps):
        if len(result) <= after.default < len(old.skies):
            raise ValueError('Assign a different BSP default before removing its sky slot.')
        if after.default == before.default:
            continue
        if not (-1 <= after.default < len(result)) or (after.default >= 0 and not result[after.default].scenery):
            raise ValueError('Choose an existing sky or None for the BSP default.')
    return Catalog(tuple(result), wanted.bsps)


def check_visibility(start, stop, indices, masks):
    removed = ((1 << stop) - 1) ^ ((1 << start) - 1)
    if any(start <= index < stop for index in indices) or any(mask & removed for mask in masks):
        raise ValueError('A removed sky slot is still used by generated sky visibility.')


def check_removed(document, edit, *, include_visibility=True, read_dependencies=None):
    """Audit all saved consumers of the trimmed suffix before discarding it."""
    start, stop = len(edit.after.skies), len(edit.before.skies)
    if start >= stop:
        return
    if any(row.name >= 0 for row in edit.before.skies[start:]):
        raise ValueError('Named sky slots require checking their script references before removal.')
    if include_visibility:
        root = document.tag.root()
        for region in document.block(root, PVS):
            for data in document.block(region, BSP_PVS):
                check_visibility(start, stop, (row.field('sky index').value
                    for field in SKY_INDICES for row in document.block(data, field)),
                    (row.field('bitvector').value for row in document.block(data, SKY_MASK)))
    for path in dict.fromkeys(bsp.path for bsp in edit.before.bsps):
        if not path:
            raise ValueError('A scenario BSP reference is missing. Its sky slots cannot be checked.')
        source = dependency_path(document.tags_root, path)
        data = read_bytes(source)
        if read_dependencies is not None:
            read_dependencies.append((document.tags_root / path, source, revision(data)))
        tag = document.api.TagFile.read_from_bytes(data)
        for cluster in document.block(tag.root(), 'clusters'):
            index = cluster.field('scenario sky index').value
            if start <= index < stop:
                raise ValueError(f'{PureWindowsPath(path).stem} still uses sky slot {index} in its compiled clusters.')


def stage(document, edit):
    if edit is None:
        return None
    if read(document) != edit.before:
        raise ValueError('The saved sky palette or BSP defaults changed. Reload BSP & Cluster Data.')
    after = validate(edit)
    if after == edit.before:
        return None
    check_removed(document, Edit(edit.before, after))
    root = document.tag.root()
    skies = document.block(root, SKIES)
    for index, row in enumerate(after.skies):
        previous = edit.before.skies[index] if index < len(edit.before.skies) else Sky('')
        if row == previous:
            continue
        target = skies[index] if index < len(skies) else skies[skies.add()]
        for slot, (name, _, group) in enumerate(TAGS):
            old, new = (previous.scenery, row.scenery) if slot == 0 else (previous.texture, row.texture)
            if old != new:
                path = PureWindowsPath(checked_reference(document, new, slot)) if new else None
                target.field(name).set((document.api.parse_group_tag(group), str(path.with_suffix(''))) if path else None)
        for name, previous_value, value in zip(CLOUD, previous.parameters, row.parameters):
            if previous_value != value:
                target.field(name).set(value)
        if index >= len(edit.before.skies):
            target.field('name').set(-1)
    for index in range(len(skies) - 1, len(after.skies) - 1, -1):
        skies.delete(index)
    bsps = document.block(root, BSPS)
    for index, (before, wanted) in enumerate(zip(edit.before.bsps, after.bsps)):
        if before.default != wanted.default:
            bsps[index].field(DEFAULT).set(wanted.default)
    return read(document)
