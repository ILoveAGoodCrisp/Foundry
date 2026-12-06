"""Reach cluster assignments and their matching split resource records."""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from .backend import TagDocument, read_only_tags
from .scenario import ScenarioDocument
from .scenario_resources import _fingerprint, _references
from .scenario_volumes import fingerprint, scenario_path


ASSIGNMENTS = {
    'acoustics': ('Acoustics', 'acoustics palette'),
    'atmospheric properties': ('Atmosphere', 'atmosphere'),
    'camera fx properties': ('Camera FX', 'camera fx palette'),
    'weather properties': ('Weather', 'weather palette'),
}
DEFAULT_ACOUSTICS = 'default acoustic palette'
FIELDS = {**ASSIGNMENTS, DEFAULT_ACOUSTICS: ('Default Acoustics', 'acoustics palette')}
MAIN = 'scenario cluster data'
SPLIT = 'cluster data'


def key(path):
    return str(path).replace('\\', '/').casefold()


def block(row, field):
    value = row.field(field)
    return value.as_block() if value is not None and value.type_name == 'block' else ()


def read_value(row, field, default=None):
    value = row.field(field)
    return default if value is None else value.value


@dataclass(frozen=True)
class Bsp:
    index: int
    path: str
    default_sky: int

    @property
    def name(self):
        return Path(self.path).stem


@dataclass(frozen=True)
class ZoneSet:
    name: str
    bsp_indices: tuple


@dataclass(frozen=True)
class Assignments:
    checksum: int | None
    default_acoustics: int | None
    fields: dict

    def value(self, cluster, field):
        if field == DEFAULT_ACOUSTICS:
            return self.default_acoustics
        return self.fields[field][cluster]


@dataclass(frozen=True)
class Catalog:
    bsps: tuple
    zones: tuple
    skies: tuple
    main: dict
    split: dict | None
    palettes: dict
    split_palettes: dict
    identical_palettes: frozenset
    labels: dict
    revision: str
    restriction: str
    model: str = ''
    palette_maps: dict | None = None
    legacy_revision: str = ''

    def matches_revision(self, revision):
        return revision == self.revision or bool(revision and revision == self.legacy_revision)


@dataclass(frozen=True)
class Change:
    bsp: str
    stamp: str
    cluster: int
    field: str
    value: int

    @property
    def address(self):
        return key(self.bsp), self.cluster, self.field


@dataclass(frozen=True)
class Edit:
    revision: str
    changes: tuple
    model: str = ''


@dataclass(frozen=True)
class Saved:
    catalog: Catalog
    count: int
    resource: object
    resource_stamp: str
    model: str = ''


def assignment_values(data):
    result = {}
    for bsp, row in data.main.items():
        result[bsp, -1, DEFAULT_ACOUSTICS] = row.default_acoustics
        for field, entries in row.fields.items():
            result.update({(bsp, i, field): value for i, value in enumerate(entries)})
    return result


def bsp_bindings(data):
    return tuple((bsp.index, key(bsp.path)) for bsp in data.bsps)


def rebase(edit, before, after, stamps):
    """Undo across our own saves retains the whole authored cluster state.

    The caller supplies known save checkpoints only. Stage still checks the
    current disk revision and compiled BSP stamps before committing anything.
    """
    if not before.matches_revision(edit.revision) or bsp_bindings(before) != bsp_bindings(after) or before.palettes != after.palettes:
        raise ValueError('Cluster presets changed; reload Cluster Data')
    wanted, current = assignment_values(before), assignment_values(after)
    if wanted.keys() != current.keys() or any(before.main[k].checksum != after.main[k].checksum for k in before.main):
        raise ValueError('Compiled clusters changed; reload Cluster Data')
    seen = set()
    for change in edit.changes:
        if change.address not in wanted or change.address in seen:
            raise ValueError('Invalid or duplicate cluster assignment')
        seen.add(change.address)
        if change.value not in dict(choices(before, change.field)):
            raise ValueError('Select a preset from the scenario palette')
        wanted[change.address] = change.value
    changes = []
    for (bsp, cluster, field), value in wanted.items():
        if value == current[bsp, cluster, field]: continue
        stamp = stamps.get(bsp)
        if not stamp: raise ValueError(f'Reload cluster geometry for {Path(bsp).stem} before saving this undo')
        changes.append(Change(bsp, stamp, cluster, field, value))
    return Edit(after.revision, tuple(changes))


def open_resource(document):
    matches = [(ref, per_bsp) for ref, per_bsp in _references(document, existing_only=False)
               if ref.Extension == 'scenario_cluster_data_resource']
    if not matches:
        return None, ''
    if len(matches) != 1 or matches[0][1]:
        raise ValueError('This scenario partitions cluster data across resources.')
    ref = matches[0][0]
    path = (document.tags_root / ref.RelativePathWithExtension).resolve()
    if not path.is_relative_to(document.tags_root):
        raise ValueError('The cluster resource must be inside the project tags folder.')
    stamp = fingerprint(path)
    resource = TagDocument(ref, tags_root=document.tags_root, game='reach', must_exist=True)
    if fingerprint(path) != stamp:
        raise ValueError('The cluster resource changed while reading. Try again.')
    return resource, stamp


def indexed_rows(document, block_name):
    rows = {}
    duplicates = set()
    for row in block(document.tag.root(), block_name):
        ref = document.reference(row, 'bsp')
        if ref is None:
            continue
        address = key(ref.RelativePathWithExtension)
        if address in rows:
            duplicates.add(address)
        rows[address] = row
    # An ambiguous record is never available for editing by index.
    return {address: row for address, row in rows.items() if address not in duplicates}


def assignments(rows):
    return {address: Assignments(read_value(row, 'bsp checksum'), read_value(row, DEFAULT_ACOUSTICS),
                {field: tuple(read_value(entry, 'type') for entry in block(row, field)) for field in ASSIGNMENTS})
            for address, row in rows.items()}


def palettes(root, *, split=False):
    return {palette: tuple(read_value(row, 'name', '') or '' for row in block(root, palette_field(palette, split)))
            for _, palette in ASSIGNMENTS.values()}


def palette_field(palette, split):
    return 'atmosphere palette' if split and palette == 'atmosphere' else palette


def palette_labels(root):
    result = {}
    for _, palette in ASSIGNMENTS.values():
        names = []
        for index, row in enumerate(block(root, palette)):
            name = read_value(row, 'name', '')
            reference = read_value(row, 'atmosphere') or read_value(row, 'cluster camera_fx tag')
            if not name and isinstance(reference, tuple) and reference[1]:
                name = Path(reference[1].replace('\\', '/')).stem
            names.append(f'{name or "Preset"} [{index}]')
        result[palette] = tuple(names)
    return result


def revision(document, resource):
    from .scenario_environment_references import FIELDS as reference_blocks
    digest, legacy = sha256(), sha256()
    for doc, fields in ((document, ('structure bsps', MAIN, *(v[1] for v in ASSIGNMENTS.values()), *reference_blocks)),
                        (resource, (SPLIT, 'acoustics palette', 'atmosphere palette', 'camera fx palette', 'weather palette'))):
        if doc is None:
            continue
        path = key(doc.path).encode()
        digest.update(path)
        legacy.update(path)
        root = doc.tag.root()
        for name in fields:
            field = root.field(name)
            if field is not None:
                fingerprint = _fingerprint(field)
                legacy.update(fingerprint)
                if name == 'structure bsps':
                    # Cluster addresses depend on which BSP occupies each slot.
                    # BSP default skies are authored by a separate editor.
                    for row in field.as_block():
                        digest.update(_fingerprint(row.field('structure bsp')))
                else:
                    digest.update(fingerprint)
    return digest.hexdigest(), legacy.hexdigest()


def catalog(document, resource, restriction=''):
    from . import scenario_environment as environment
    root = document.tag.root()
    rows = block(root, 'structure bsps')
    bsps = tuple(Bsp(i, ref.RelativePathWithExtension.replace('\\', '/'), read_value(row, 'default sky', -1))
                 for i, row in enumerate(rows) if (ref := document.reference(row, 'structure bsp')) is not None)
    zones = tuple(ZoneSet(read_value(row, 'name') or f'Zone Set {i}',
                          tuple(bsp.index for bsp in bsps if read_value(row, 'bsp zone flags', 0) & (1 << bsp.index)))
                  for i, row in enumerate(block(root, 'zone sets')))
    skies = tuple((ref.RelativePathWithExtension if (ref := document.reference(row, 'sky')) else '')
                  for row in block(root, 'skies'))
    identical = set()
    if resource:
        split_root = resource.tag.root()
        for _, palette in ASSIGNMENTS.values():
            a, b = root.field(palette), split_root.field(palette_field(palette, True))
            if a is not None and b is not None and _fingerprint(a) == _fingerprint(b):
                identical.add(palette)
    model=environment.snapshot(document)
    maps={}
    if resource:
        other=environment.snapshot(resource,split=True)
        for palette,rows in model['palettes'].items():
            entries=other['palettes'][palette]
            if [r['fields'] for r in rows] == [r['fields'] for r in entries[:len(rows)]]:
                maps[palette]=tuple(range(len(rows)))
                continue
            matches=[]
            for row in rows:
                indices=[i for i,r in enumerate(entries) if r['fields']==row['fields']]
                matches.append(indices[0] if len(indices)==1 else -1)
            maps[palette]=tuple(matches)
    current, legacy = revision(document, resource)
    return Catalog(bsps, zones, skies, assignments(indexed_rows(document, MAIN)),
                   assignments(indexed_rows(resource, SPLIT)) if resource else None,
                   palettes(root), palettes(resource.tag.root(), split=True) if resource else {},
                   frozenset(identical), palette_labels(root), current, restriction,
                   environment.encode(model), maps, legacy)


def read(path, tags_root):
    path = scenario_path(path, tags_root)
    with read_only_tags(), ScenarioDocument(path, tags_root=tags_root, game='reach', must_exist=True) as document:
        try:
            resource, _ = open_resource(document)
        except (OSError, ValueError, RuntimeError) as exc:
            return catalog(document, None, f'Cluster resource unavailable. {exc}')
        return catalog(document, resource)


def palette_index(data, palette, index):
    if index == -1:
        return -1
    main = data.palettes[palette]
    if not 0 <= index < len(main):
        raise ValueError('The scenario assignment references a missing preset.')
    if palette in data.identical_palettes:
        return index  # Identical stored palettes may contain unnamed presets.
    mapped=(data.palette_maps or {}).get(palette,())
    if index<len(mapped) and mapped[index]>=0:return mapped[index]
    name = main[index].casefold()
    matches = [i for i, item in enumerate(data.split_palettes[palette]) if item.casefold() == name]
    if not name or len(matches) != 1 or sum(item.casefold() == name for item in main) != 1:
        raise ValueError(f'Preset {main[index]!r} cannot be matched uniquely in the cluster resource.')
    return matches[0]


def read_assignment(data, bsp_path, cluster_count, cluster, field):
    """Return the authored value and a reason when it cannot be edited safely."""
    if field not in FIELDS:
        raise ValueError('Invalid cluster assignment field.')
    valid_cluster = cluster == -1 if field == DEFAULT_ACOUSTICS else 0 <= cluster < cluster_count
    if not valid_cluster:
        raise ValueError('Invalid cluster assignment address.')
    address = key(bsp_path)
    main = data.main.get(address)
    if main is None:
        return None, 'No unique cluster data record for this BSP.'
    if field != DEFAULT_ACOUSTICS and len(main.fields[field]) != cluster_count:
        return None, 'This assignment block does not match the compiled clusters.'
    value = main.value(cluster, field)
    if value is None or main.checksum is None:
        return value, 'The tag does not store this assignment in a supported layout.'
    _, palette = FIELDS[field]
    if not -1 <= value < len(data.palettes[palette]):
        return value, 'The saved preset index is out of range.'
    if data.restriction:
        return value, data.restriction
    if data.split is not None:
        other = data.split.get(address)
        if other is None or main.checksum != other.checksum:
            return value, 'The split resource has no matching BSP checksum.'
        if field != DEFAULT_ACOUSTICS and len(other.fields[field]) != cluster_count:
            return value, 'The split assignment block does not match the compiled clusters.'
        try:
            expected = palette_index(data, palette, value)
        except ValueError as exc:
            return value, str(exc)
        if expected != other.value(cluster, field):
            return value, 'The scenario and split resource disagree on this assignment.'
    return value, ''


def choices(data, field):
    palette = FIELDS[field][1]
    names = data.palettes[palette]
    yield -1, 'BSP Default' if field == 'acoustics' else 'No Override'
    for index in range(len(names)):
        if data.split is not None:
            try:
                palette_index(data, palette, index)
            except ValueError:
                continue
        yield index, data.labels[palette][index]


def compiled_counts(document, changes, *, verify_checksum=False):
    from .scenario_cluster_reconcile import bsp_read_path
    counts = {}
    records = indexed_rows(document, MAIN)
    for edit in changes:
        address = key(edit.bsp)
        if address in counts:
            if counts[address][1] != edit.stamp:
                raise ValueError('Cluster edits use different revisions of the same BSP.')
            continue
        path = bsp_read_path(document.tags_root, edit.bsp)
        root = document.tags_root if path.is_relative_to(document.tags_root) else path.parent
        if fingerprint(path) != edit.stamp:
            raise ValueError(f'{path.name} changed on disk. Reload the cluster data before editing it.')
        with read_only_tags(), TagDocument(path, tags_root=root, game='reach', must_exist=True) as bsp:
            counts[address] = len(bsp.block(bsp.tag.root(), 'clusters')), edit.stamp
            expected = read_value(records[address], 'bsp checksum') if address in records else None
            # Disk saves retain Sapien's normal load-time remapping. In-place
            # live writes additionally require an exact compiled namespace.
            if verify_checksum and (expected is None or read_value(bsp.tag.root(), 'import info checksum') != expected):
                raise ValueError(f'{path.name}: cluster records have an older BSP checksum; rebuild the cluster data before live editing.')
        if bsp_read_path(document.tags_root, edit.bsp) != path or fingerprint(path) != edit.stamp:
            raise ValueError(f'{path.name} changed while validating the edits.')
    return counts


def stage(document, edit):
    if edit is not None and edit.model:
        from . import scenario_environment as environment
        return environment.stage(document, edit)
    if edit is None or not edit.changes:
        return None
    resource, resource_stamp = open_resource(document)
    data = catalog(document, resource)
    if not data.matches_revision(edit.revision):
        raise ValueError('Cluster settings or presets changed on disk. Reload Cluster Data before saving.')
    addresses = {key(bsp.path) for bsp in data.bsps}
    if any(key(change.bsp) not in addresses for change in edit.changes):
        raise ValueError('An edited BSP is no longer referenced by this scenario.')
    counts = compiled_counts(document, edit.changes)
    main = indexed_rows(document, MAIN)
    split = indexed_rows(resource, SPLIT) if resource else None
    targets = []
    seen = set()
    changed = set()
    for change in edit.changes:
        address, index, field = change.address
        if change.address in seen:
            raise ValueError('The draft contains duplicate edits to the same cluster assignment.')
        seen.add(change.address)
        current, restriction = read_assignment(data, change.bsp, counts[address][0], index, field)
        if restriction:
            raise ValueError(f'{Path(change.bsp).stem}: {restriction}')
        palette = FIELDS[field][1]
        if not -1 <= change.value < len(data.palettes[palette]):
            raise ValueError('Select a preset from the scenario palette.')
        if change.value == current:
            continue
        changed.add(change.address)
        targets.append((assignment_field(main[address], index, field), change.value))
        if split is not None:
            mapped = palette_index(data, palette, change.value)
            targets.append((assignment_field(split[address], index, field), mapped))
    for field, value in targets:
        field.set(value)
    return Saved(catalog(document, resource) if changed else data, len(changed), resource, resource_stamp)


def assignment_field(row, cluster, field):
    return row.field(field) if field == DEFAULT_ACOUSTICS else block(row, field)[cluster].field('type')
