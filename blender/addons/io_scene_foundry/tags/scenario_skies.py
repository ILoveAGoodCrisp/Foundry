"""Reach scenario-owned sky slots and the default sky of each structure BSP."""
from dataclasses import asdict, dataclass, replace
import json
from math import isfinite
from pathlib import Path, PureWindowsPath
import struct
import warnings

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
    label: str | None = None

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
    order: tuple[int, ...] = ()  # The saved slot at each destination index.


@dataclass(frozen=True)
class ReindexedBsp:
    path: Path
    data: bytes
    stamp: str


@dataclass(frozen=True)
class AssetPaths:
    """The general scenario exporter authors only the scenery reference of each slot."""
    paths: tuple[str, ...]
    expected: Catalog | None = None

    @classmethod
    def from_paths(cls, paths):
        result = []
        for path in paths:
            if not path or str(path).strip() in {'', '.'}:
                result.append('')
                continue
            try:
                result.append(reference_path(str(path), 'scenery').casefold())
            except ValueError:
                warnings.warn(f'Invalid sky tag path: {path!r}; leaving sky slot empty', RuntimeWarning, stacklevel=2)
                result.append('')
        if len(result) > LIMIT:
            raise ValueError(f'Reach supports up to {LIMIT} sky slots.')
        return cls(tuple(result))


@dataclass(frozen=True)
class BspSkyUsage:
    path: str
    default: bool
    active: bool
    explicit_clusters: int
    inherited_clusters: int
    error: str = ''
    owner_cluster: int = -1


@dataclass(frozen=True)
class VisibilitySkyUsage:
    index: int
    zones: tuple[str, ...]
    attached: int
    visible: int
    multi_sky_flags: int


@dataclass(frozen=True)
class SkyUsage:
    index: int
    sky: Sky
    object_name: str
    bsps: tuple[BspSkyUsage, ...]
    visibility: tuple[VisibilitySkyUsage, ...]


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
    names = document.block(root, 'object names')
    skies = tuple(Sky(*(reference(document, row, name) for name, _, _ in TAGS),
                     *(document.value(row, name) for name in (*CLOUD, 'name', 'active on bsps')),
                     label=document.value(names[row.field('name').value], 'name') if 0 <= row.field('name').value < len(names) else None)
                  for row in document.block(root, SKIES))
    bsps = tuple(Bsp(reference(document, row, 'structure bsp'), document.value(row, DEFAULT))
                 for row in document.block(root, BSPS))
    return Catalog(skies, bsps)


def with_saved_labels(catalog, saved):
    # A legacy .blend stores the index but has no copy of the name itself.
    return replace(catalog, skies=tuple(
        replace(row, label=saved.skies[i].label)
        if row.label is None and i < len(saved.skies) and row.name >= 0 and row.name == saved.skies[i].name else row
        for i, row in enumerate(catalog.skies)))


def preflight_rename(document, catalog, index, new_label):
    from . import scenario_sky_names
    saved = read(document)
    if not 0 <= index < min(len(catalog.skies), len(saved.skies)):
        raise ValueError('Select a saved named sky before renaming it.')
    row = catalog.skies[index]
    old = saved.skies[index]
    if row.name != old.name or row.label is not None and row.label != old.label:
        raise ValueError('The saved sky name changed. Reload BSP & Cluster Data.')
    scenario_sky_names.check(document, saved, index, new_label)
    if new_label != old.label:
        scenario_sky_names.script_sources(document, {old.label.casefold(): new_label}, validate_only=True)
    return old.label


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


def inspect_usage(path, root, index, *, expected=None):
    """Read the saved dependencies of one Reach sky slot."""
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        source = read(document)
        if expected is not None and source != with_saved_labels(expected, source):
            raise ValueError('The saved sky palette or BSP defaults changed. Reload BSP & Cluster Data.')
        if not 0 <= index < len(source.skies):
            raise ValueError('Select a sky slot that has been saved.')
        sky = source.skies[index]
        scenario = document.tag.root()
        names = document.block(scenario, 'object names')
        object_name = document.value(names[sky.name], 'name') if 0 <= sky.name < len(names) else ''
        selectors = {}
        bsps = []
        for slot, bsp in enumerate(source.bsps):
            if bsp.path not in selectors:
                try:
                    if not bsp.path:
                        raise ValueError('Missing BSP reference.')
                    file = dependency_path(document.tags_root, bsp.path)
                    tag = document.api.TagFile.read_from_bytes(read_bytes(file))
                    indices, owners = bsp_bindings(document, tag)
                    selectors[bsp.path] = indices, owners, ''
                except (OSError, RuntimeError, ValueError) as exc:
                    selectors[bsp.path] = (), (), str(exc)
            indices, owners, error = selectors[bsp.path]
            explicit = indices.count(index)
            effective = sum(resolve_bsp_default(value, bsp.default, len(source.skies)) == index for value in indices)
            bsps.append(BspSkyUsage(bsp.path, bsp.default == index, bool(sky.active_bsps & (1 << slot)),
                                    explicit, effective - explicit, error, owners[index] if index < len(owners) else -1))

        zones = {}
        for zone in document.block(scenario, 'zone sets'):
            slot = document.value(zone, 'pvs index')
            if slot >= 0:
                zones.setdefault(slot, []).append(str(document.value(zone, 'name')))
        visibility = []
        for slot, region in enumerate(document.block(scenario, PVS)):
            attached = visible = multi_sky_flags = 0
            for bsp in document.block(region, BSP_PVS):
                attached += sum(row.field('sky index').value == index
                                for row in document.block(bsp, SKY_INDICES[0]))
                visible += sum(row.field('sky index').value == index
                               for row in document.block(bsp, SKY_INDICES[1]))
                multi_sky_flags += sum((row.field('bitvector').value & 0xffffffff).bit_count()
                                       for row in document.block(bsp, SKY_MASK))
            if attached or visible or multi_sky_flags:
                visibility.append(VisibilitySkyUsage(slot, tuple(zones.get(slot, ())), attached, visible, multi_sky_flags))
        return SkyUsage(index, sky, str(object_name or ''), tuple(bsps), tuple(visibility))


def reordered(catalog, order):
    if not order:
        return catalog
    if len(order) != len(catalog.skies) or sorted(order) != list(range(len(order))):
        raise ValueError('The saved sky order changed. Reload BSP & Cluster Data.')
    destination = {source: target for target, source in enumerate(order)}
    return Catalog(tuple(catalog.skies[i] for i in order),
                   tuple(replace(bsp, default=destination.get(bsp.default, bsp.default)) for bsp in catalog.bsps))


def validate(edit):
    old, wanted = reordered(edit.before, edit.order), edit.after
    if edit.order and len(wanted.skies) < len(old.skies):
        raise ValueError('Save the sky order before removing a published slot.')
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
        if row.label is not None and row.label != previous.label:
            from .scenario_sky_names import check_label
            if previous.name != -1 and not previous.label:
                raise ValueError('Reload the saved sky name before changing it.')
            check_label(row.label)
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
    if any(start <= index < stop for index in indices):
        raise ValueError('A removed sky slot is still used by generated sky visibility.')
    # These words accompany cluster visibility. Their bit positions cannot
    # establish that a particular palette slot is unused.
    if start < stop and any(masks):
        raise ValueError('Generated visibility contains multiple-sky flags with unresolved sky assignments. Rebuild visibility before removing a sky.')


def verify_cluster_visibility(attached_count, visible_count, masks):
    """Reach's Cluster Skies diagnostic reads one bit per compiled BSP cluster."""
    if not any(masks):
        return
    expected_words = (attached_count + 31) // 32
    last_word_bits = attached_count % 32
    if (visible_count != attached_count or len(masks) != expected_words
            or (last_word_bits and (masks[-1] & 0xffffffff) >> last_word_bits)):
        raise ValueError('Generated multiple-sky flags do not match the BSP cluster count. Rebuild visibility before changing the sky order.')


def bsp_bindings(document, tag):
    root = tag.root()
    return (tuple(row.field('scenario sky index').value for row in document.block(root, 'clusters')),
            tuple(row.field('cluster owner').value for row in document.block(root, 'sky owner cluster')))


def stage_reindex(document, edit, read_dependencies):
    """Translate the compiled selectors without changing other BSP payloads."""
    order = edit.order
    destination = {source: target for target, source in enumerate(order) if source != target}
    sky_fields = []
    for region in document.block(document.tag.root(), PVS):
        for entry in document.block(region, BSP_PVS):
            attached, visible = (document.block(entry, name) for name in SKY_INDICES)
            masks = tuple(row.field('bitvector').value for row in document.block(entry, SKY_MASK))
            verify_cluster_visibility(len(attached), len(visible), masks)
            sky_fields.extend(row.field('sky index') for rows in (attached, visible) for row in rows)
    outputs = []
    for relative in dict.fromkeys(bsp.path for bsp in edit.before.bsps):
        if not relative:
            raise ValueError('A scenario BSP reference is missing. Its sky indices cannot be moved.')
        path = document.tags_root / relative
        source = dependency_path(document.tags_root, relative)
        raw = read_bytes(source)
        fingerprint = revision(raw)
        if read_dependencies is not None:
            read_dependencies.append((path, source, fingerprint))
        tag = document.api.TagFile.read_from_bytes(raw)
        indices, owners = bsp_bindings(document, tag)
        move_owners = any(i < len(owners) and owners[i] != -1 for i in destination)
        if not move_owners and not any(index in destination for index in indices):
            continue
        if path != source or not source.is_relative_to(document.tags_root):
            raise ValueError(f'{path.name} is shared. Make a project-local BSP copy before moving its sky indices.')
        root = tag.root()
        for row, index in zip(document.block(root, 'clusters'), indices):
            if index in destination:
                row.field('scenario sky index').set(destination[index])
        if move_owners:
            table = document.block(root, 'sky owner cluster')
            if len(table) < len(order):
                raise ValueError(f'{path.name} has an incomplete sky owner table.')
            for target, origin in enumerate(order):
                if owners[origin] != owners[target]:
                    table[target].field('cluster owner').set(owners[origin])
        outputs.append(ReindexedBsp(path, tag.write_to_bytes(), fingerprint))
    for field in sky_fields:
        if field.value in destination:
            field.set(destination[field.value])
    return outputs


def saved_bindings(document, path, *, live_cache=None, read_dependencies=None):
    if not path:
        raise ValueError('A scenario BSP reference is missing. Its sky slots cannot be checked.')
    source = dependency_path(document.tags_root, path)
    def file_stamp():
        info = source.stat()
        return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    try:
        if live_cache is not None:
            stamp = file_stamp()
            cached = live_cache.get(source)
            if read_dependencies is None and cached is not None and stamp == cached[0]:
                return cached[1]
        data = read_bytes(source)
        tag = document.api.TagFile.read_from_bytes(data)
        indices, owners = bsp_bindings(document, tag)
        result = frozenset(indices), owners
        if live_cache is not None and file_stamp() != stamp:
            raise ValueError(f'{PureWindowsPath(path).name} changed while checking its sky slots. Retry the sky edit.')
    except OSError as exc:
        raise ValueError(f'Cannot verify sky slots in {PureWindowsPath(path).name}: {exc}') from exc
    if read_dependencies is not None:
        read_dependencies.append((document.tags_root / path, source, revision(data)))
    if live_cache is not None:
        live_cache[source] = stamp, result
    return result


def cluster_selectors(document, path, *, live_cache=None, read_dependencies=None):
    return saved_bindings(document, path, live_cache=live_cache, read_dependencies=read_dependencies)[0]


def check_added(document, edit, *, live_cache=None, read_dependencies=None):
    before, after = edit.before, edit.after
    start, stop = len(before.skies), len(after.skies)
    if not 0 < start < stop:
        return {}
    selectors, adopted = {}, {}
    for slot, (old, new) in enumerate(zip(before.bsps, after.bsps)):
        if not 0 <= old.default < start or not before.skies[old.default].scenery:
            continue
        if old.path not in selectors:
            selectors[old.path] = cluster_selectors(document, old.path, live_cache=live_cache, read_dependencies=read_dependencies)
        for index in sorted(selectors[old.path]):
            if start <= index < stop and index != new.default:
                bsp = PureWindowsPath(old.path).stem
                raise ValueError(f'{bsp} has a compiled cluster that would switch from BSP default {old.default} to new sky slot {index}. '
                                 f'To use slot {index} there, choose it as the BSP default. Otherwise rebuild the BSP sky assignment.')
            if start <= index < stop:
                adopted[slot, index] = old, before.skies[old.default].scenery
    return adopted


def check_removed(document, edit, *, include_visibility=True, read_dependencies=None, adopted=None):
    """Audit all saved consumers of the trimmed suffix before discarding it."""
    start, stop = len(edit.after.skies), len(edit.before.skies)
    if start >= stop:
        return
    if any(row.name >= 0 for row in edit.before.skies[start:]):
        raise ValueError('Named sky slots require checking their script references before removal.')
    for index, row in enumerate(edit.before.skies[start:], start):
        if row.active_bsps:
            raise ValueError(f'Sky slot {index} is marked active on a BSP. Rebuild its assignment before removing it.')
    if include_visibility:
        root = document.tag.root()
        for region in document.block(root, PVS):
            for data in document.block(region, BSP_PVS):
                check_visibility(start, stop, (row.field('sky index').value
                    for field in SKY_INDICES for row in document.block(data, field)),
                    (row.field('bitvector').value for row in document.block(data, SKY_MASK)))
    for path in dict.fromkeys(bsp.path for bsp in edit.before.bsps):
        indices, owners = saved_bindings(document, path, read_dependencies=read_dependencies)
        for index in range(start, min(stop, len(owners))):
            if owners[index] >= 0:
                raise ValueError(f'{PureWindowsPath(path).stem} assigns cluster {owners[index]} as the owner of sky slot {index}. Rebuild the BSP before removing it.')
        for index in indices:
            if start <= index < stop:
                # Undoing an explicitly adopted slot can return the original
                # cluster to this session's verified BSP default. Keep all PVS
                # and named-sky checks, including for these appended slots.
                if adopted:
                    def restoring(i, before):
                        after = edit.after.bsps[i]
                        return (before.default == index and 0 <= after.default < start
                                and adopted.get((i, index)) == (after, edit.after.skies[after.default].scenery))
                    if all(restoring(i, b) for i, b in enumerate(edit.before.bsps) if b.path == path):
                        continue
                raise ValueError(f'{PureWindowsPath(path).stem} still uses sky slot {index} in its compiled clusters.')


def stage_asset_paths(document, asset, *, read_dependencies=None):
    saved = read(document)
    if asset.expected is not None and saved != asset.expected:
        raise ValueError('The scenario sky palette changed during export. Review the sky list and export again.')
    previous = tuple(sky.scenery for sky in saved.skies)
    if previous == asset.paths:
        return None
    skies = tuple(replace(saved.skies[i], scenery=path) if i < len(previous) else Sky(path)
                  for i, path in enumerate(asset.paths))
    desired = Edit(saved, replace(saved, skies=skies))
    if any(len(skies) <= bsp.default < len(previous) for bsp in saved.bsps):
        raise ValueError('Change the BSP default before removing its sky slot.')
    check_added(document, desired, read_dependencies=read_dependencies)
    check_removed(document, desired, read_dependencies=read_dependencies)
    root = document.tag.root()
    rows = document.block(root, SKIES)
    names = document.block(root, 'object names')
    for i, path in enumerate(asset.paths):
        created = i >= len(rows)
        if not created and previous[i] == path:
            continue
        row = rows[rows.add()] if created else rows[i]
        ref = (document.api.parse_group_tag('scen'), str(PureWindowsPath(path).with_suffix(''))) if path else None
        row.field('sky').set(ref)
        if not path:
            # An empty asset slot drops its binding but keeps the shared name table intact.
            row.field('name').set(-1)
        elif created:
            name = names.add()
            names[name].field('name').set(PureWindowsPath(path).stem)
            rows[i].field('name').set(name)
    for i in range(len(rows) - 1, len(skies) - 1, -1):
        rows.delete(i)
    return read(document)


def stage(document, edit, *, read_dependencies=None, reindexed_bsps=None):
    if edit is None:
        return None
    if isinstance(edit, AssetPaths):
        return stage_asset_paths(document, edit, read_dependencies=read_dependencies)
    if edit.order and reindexed_bsps is None:
        raise ValueError('Save Scenario Tag must publish the reordered sky palette and its compiled BSPs before this operation.')
    saved = read(document)
    previous = with_saved_labels(edit.before, saved)
    ordered = reordered(saved, edit.order)
    edit = Edit(previous, with_saved_labels(edit.after, ordered), edit.order)
    if saved != edit.before:
        raise ValueError('The saved sky palette or BSP defaults changed. Reload BSP & Cluster Data.')
    after = validate(edit)
    if after == edit.before and not edit.order:
        return None
    checked = Edit(ordered, after)
    check_added(document, checked, read_dependencies=read_dependencies)
    check_removed(document, checked, read_dependencies=read_dependencies)
    root = document.tag.root()
    from . import scenario_sky_names
    skies = document.block(root, SKIES)
    if edit.order:
        reindexed_bsps.extend(stage_reindex(document, edit, read_dependencies))
    new_names = scenario_sky_names.stage(document, ordered, after)
    if edit.order:
        rows = [skies.snapshot(index) for index in edit.order]
        skies.clear()
        for row in rows:
            skies.paste(len(skies), row)
    for index, row in enumerate(after.skies):
        previous = ordered.skies[index] if index < len(ordered.skies) else Sky('')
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
        if index in new_names or index >= len(edit.before.skies):
            target.field('name').set(new_names.get(index, -1))
    for index in range(len(skies) - 1, len(after.skies) - 1, -1):
        skies.delete(index)
    bsps = document.block(root, BSPS)
    for index, (before, wanted) in enumerate(zip(edit.before.bsps, after.bsps)):
        if before.default != wanted.default:
            bsps[index].field(DEFAULT).set(wanted.default)
    return read(document)
